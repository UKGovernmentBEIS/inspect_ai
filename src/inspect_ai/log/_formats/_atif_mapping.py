"""Mapping of an eval log to Agent Trajectory Interchange Format (ATIF) v1.8 files."""

import base64
import hashlib
import posixpath
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from importlib.metadata import version as package_version
from logging import getLogger
from typing import Any, Literal
from urllib.parse import urlparse

from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.constants import PKG_NAME
from inspect_ai._util.content import Content, ContentImage, ContentText
from inspect_ai._util.registry import registry_unqualified_name
from inspect_ai.event._compaction import CompactionEvent, compaction_failed
from inspect_ai.event._event import Event
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._step import StepEvent
from inspect_ai.event._timeline import (
    TimelineEvent,
    TimelineSpan,
    _call_failed,
    _Inputs,
    _is_warmup_call,
    _may_be_turn,
    timeline_build,
)
from inspect_ai.event._tool import ToolEvent
from inspect_ai.event._tree import EventTreeNode, EventTreeSpan, event_tree
from inspect_ai.log._file import read_eval_log_async
from inspect_ai.log._log import EvalLog, EvalSample
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._model import MEDIA_PLACEHOLDERS
from inspect_ai.tool._tool import ToolResult
from inspect_ai.tool._tool_info import ToolInfo

from . import _atif_types as atif
from ._common import (
    UnsupportedLogStatus,
    check_writable,
    log_samples,
)
from ._reasoning import readable_reasoning

logger = getLogger(__name__)

ATIF_SCHEMA_VERSION: Literal["ATIF-v1.8"] = "ATIF-v1.8"

_SAFE_UUID = re.compile(r"[A-Za-z0-9_-]+")

_ATIF_STATUSES = ("success", "error", "cancelled")


async def convert_atif(log: str, log_dir: str, overwrite: bool) -> list[str]:
    """Write a log's ATIF files into `log_dir` (see `write_atif()`)."""
    header = await read_eval_log_async(log, header_only=True)
    _check_status(header, log)
    written: list[str] = []
    images_written: set[str] = set()
    async with AsyncFilesystem() as fs:
        async for sample in log_samples(log, fs):
            uuid = _check_uuid(sample.uuid, sample.id, sample.epoch, log)
            images: dict[str, bytes] = {}
            trajectory = sample_trajectory(sample, header, images)
            if trajectory is None:
                logger.warning(
                    f"Sample {sample.id} (epoch {sample.epoch}) of log {log} "
                    "gives no ATIF step: it gets no trajectory file."
                )
                continue
            for name, data in images.items():
                path = f"{log_dir}/{name}"
                if path in images_written:
                    continue
                await check_writable(fs, [path], overwrite)
                await fs.write_file(path, data)
                images_written.add(path)
                written.append(path)
            path = f"{log_dir}/{uuid}.json"
            await check_writable(fs, [path], overwrite)
            await fs.write_file(
                path,
                trajectory.model_dump_json(exclude_none=True, indent=2).encode(),
            )
            written.append(path)
    return written


def _check_status(header: EvalLog, log: str) -> None:
    if header.status not in _ATIF_STATUSES:
        raise UnsupportedLogStatus(
            f"Log {log} has status '{header.status}': ATIF converts only "
            "'success', 'error' and 'cancelled' logs."
        )


def _check_uuid(uuid: str | None, id: int | str, epoch: int, log: str) -> str:
    if uuid is None:
        raise ValueError(
            f"Sample {id} (epoch {epoch}) of log {log} has no uuid (logs "
            "written before Inspect 0.3.70), which ATIF file names need."
        )
    if not _SAFE_UUID.fullmatch(uuid):
        raise ValueError(
            f"Sample {id} (epoch {epoch}) of log {log} has uuid '{uuid}', "
            "which cannot be used as an ATIF file name."
        )
    return uuid


# Trajectories -----------------------------------------------------------------


def sample_trajectory(
    sample: EvalSample, header: EvalLog, images: dict[str, bytes]
) -> atif.Trajectory | None:
    """The ATIF trajectory of one sample and epoch, or None if it has no step.

    Images held inline in the sample are added to `images` (by path relative
    to the trajectory file).
    """
    version = header.eval.packages.get(PKG_NAME) or package_version(PKG_NAME)
    events = _without_scorer_steps(sample.events)
    root = timeline_build(events).root
    saved = {message.id for message in sample.messages if message.id}
    root.content.extend(_unwrapped_events(events, root, saved))
    built = _SpanBuilder(
        root,
        _Context(
            version=version,
            images=images,
            positions={id(event): index for index, event in enumerate(events)},
            saved=saved,
            alternatives=_alternatives(event_tree(events), _calls(root, saved)),
        ),
    )
    steps = built.steps()
    if not steps:
        return None
    return atif.Trajectory(
        schema_version=ATIF_SCHEMA_VERSION,
        session_id=sample.uuid,
        trajectory_id=sample.uuid,
        agent=atif.Agent(
            name=_agent_name(header),
            version=version,
            model_name=header.eval.model,
            tool_definitions=_tool_definitions(built.tools),
        ),
        steps=steps,
        subagent_trajectories=built.subagents or None,
        extra={
            "sample_id": sample.id,
            "epoch": sample.epoch,
            "eval_id": header.eval.eval_id,
            "scores": {
                name: score.value for name, score in (sample.scores or {}).items()
            },
            "error": sample.error.message if sample.error else None,
            "limit": sample.limit.model_dump(exclude_none=True)
            if sample.limit
            else None,
        },
    )


def _unwrapped_events(
    events: list[Event], root: TimelineSpan, saved: set[str]
) -> list[TimelineEvent]:
    """The solver's own events that the timeline leaves out.

    When the solvers hold a single agent, the timeline makes that agent the
    root and leaves out the events of the solver spans around it, such as a
    solver's own model calls before and after it runs the agent. They belong
    to the root. A model call the timeline would take for a utility call (by
    its origin, or as a cache warmup) is left out unless its answer is in the
    conversation (`saved`), as in `_flatten()`.

    Agent and tool spans are not searched. A tool span's events stay lost, so
    an `as_tool()` agent that the solver's own calls run has no subagent
    trajectory; its `ToolEvent`, which sits beside the span, keeps the result.
    """
    inputs = _Inputs(events, None)
    solvers = next(
        (
            item
            for item in event_tree(events)
            if isinstance(item, EventTreeSpan) and item.name == "solvers"
        ),
        None,
    )
    if solvers is None:
        return []
    kept = {id(event) for event in _timeline_events(root)}
    return [
        TimelineEvent(event=event)
        for event in _own_events(solvers.children)
        if id(event) not in kept
        and (
            isinstance(event, ToolEvent | CompactionEvent)
            or (
                isinstance(event, ModelEvent)
                and (
                    (_may_be_turn(event, inputs) and not _is_warmup_call(event, inputs))
                    or _answer_saved(event, saved)
                )
            )
        )
    ]


def _answer_saved(event: ModelEvent, saved: set[str]) -> bool:
    return bool(event.output.choices) and event.output.message.id in saved


def _serving_model(event: ModelEvent) -> str:
    """The model that served a call: the requested model unless the response names another.

    An Anthropic refusal fallback names its model in `output.fallback`. When
    the requested name is a route or a deployment (`_ROUTES`), the output's
    model is the one that served the call. The name keeps the requested
    provider (and service) prefix. A direct call keeps the requested name,
    even when the output names a dated snapshot of it.
    """
    provider = event.model.partition("/")[0]
    if event.output.fallback is not None:
        served = event.output.fallback.fallback_model
        return f"{provider}/{served}" if served else event.model
    route = next(
        (m for pattern in _ROUTES if (m := pattern.fullmatch(event.model))), None
    )
    reported = event.output.model
    if route is None or not reported or reported == route["name"]:
        return event.model
    return f"{route['prefix']}{reported}"


_ROUTES = [
    # a prompt router reports the model it invoked
    re.compile(r"(?P<prefix>bedrock/)(?P<name>.+)"),
    # routers (openrouter/auto) and fallback lists; `:free` names a variant
    re.compile(r"(?P<prefix>openrouter/)(?P<name>[^:]+)(:.*)?"),
    re.compile(r"(?P<prefix>fireworks/)(?P<name>.*/routers/.+)"),
    # a deployment name need not name the model it serves
    re.compile(r"(?P<prefix>(openai|anthropic)/azure/)(?P<name>.+)"),
    re.compile(r"(?P<prefix>azureai/)(?P<name>.+)"),
]


def _alternatives(
    tree: Sequence[EventTreeNode], calls: Iterator[ModelEvent]
) -> set[int]:
    """The events, by `id()`, of turns that a branch tried as an alternative.

    An event belongs to the nearest agent span around it (or to the solvers).
    A branch between them makes it an alternative when that agent has model
    calls outside branches that can give steps (`calls`, see `_calls()`),
    which are its conversation. Otherwise the branch
    is the conversation, as for a forked background subagent, which opens its
    span before the branch. Agents run inside a branch keep their turns.

    The spans of the log decide this because the timeline unrolls a branch
    inside a solver span into the agent.
    """
    owned = list(_owned(tree, None, False))
    turns = {id(call) for call in calls}
    conversations = {
        owner for event, owner, branched in owned if id(event) in turns and not branched
    }
    return {
        id(event)
        for event, owner, branched in owned
        if branched and owner in conversations
    }


def _calls(span: TimelineSpan, saved: set[str]) -> Iterator[ModelEvent]:
    """The model calls of a span and its agents that can give agent steps.

    These are the calls `_SpanBuilder` turns into steps, before it leaves
    out the turns a branch tried: no scorer calls, cache warmups or other
    utility calls. A failed call gives no answer, so it is not counted: a
    solver that catches it and retries in a branch keeps the retry's answer.
    """
    for item in _flatten([*span.content, *span.branches], saved):
        if isinstance(item, TimelineSpan):
            yield from _calls(item, saved)
        elif (
            isinstance(item.event, ModelEvent)
            and _is_agent_call(item.event)
            and item.event.error is None
        ):
            yield item.event


def _owned(
    items: Sequence[EventTreeNode], owner: str | None, branched: bool
) -> Iterator[tuple[Event, str | None, bool]]:
    """Each event, its nearest agent span and whether a branch lies between."""
    for item in items:
        if not isinstance(item, EventTreeSpan):
            yield item, owner, branched
        elif item.type == "agent":
            yield from _owned(item.children, item.id, False)
        else:
            yield from _owned(item.children, owner, branched or item.type == "branch")


def _own_events(items: Sequence[EventTreeNode]) -> Iterator[Event]:
    for item in items:
        if not isinstance(item, EventTreeSpan):
            yield item
        elif item.type not in ("agent", "tool"):
            yield from _own_events(item.children)


def _timeline_events(span: TimelineSpan) -> Iterator[Event]:
    for item in [*span.content, *span.branches]:
        if isinstance(item, TimelineSpan):
            yield from _timeline_events(item)
        else:
            yield item.event


def _without_scorer_steps(events: list[Event]) -> list[Event]:
    """`events` without scorer step regions.

    A log written before span events (such as Inspect 0.3.90) brackets each
    scorer with `StepEvent`s of type `scorer` instead of a scorer span.
    """
    kept: list[Event] = []
    scoring = False
    for event in events:
        if isinstance(event, StepEvent) and event.type == "scorer":
            scoring = event.action == "begin"
        elif not scoring:
            kept.append(event)
    return kept


def _agent_name(header: EvalLog) -> str:
    if header.eval.solver:
        return registry_unqualified_name(header.eval.solver)
    from inspect_ai._eval.task.run import eval_plan_agent_name

    return eval_plan_agent_name(header.plan) or PKG_NAME


@dataclass(frozen=True)
class _Context:
    """What the spans of one sample's timeline share."""

    version: str
    images: dict[str, bytes]
    """Images held inline in the sample, by path relative to the trajectory file."""
    positions: dict[int, int]
    """The position in the transcript of each event, by `id()`."""
    saved: set[str]
    """The ids of the messages of the sample's conversation."""
    alternatives: set[int]
    """The events of turns a branch tried, by `id()` (see `_alternatives()`)."""


@dataclass
class _Draft:
    """A step under construction."""

    fields: dict[str, Any]
    results: list[atif.ObservationResult] = field(default_factory=list)


class _SpanBuilder:
    """The steps and subagents of one agent span of a timeline."""

    def __init__(self, span: TimelineSpan, context: _Context) -> None:
        self.context = context
        self.items = sorted(
            (
                item
                for item in _flatten([*span.content, *span.branches], context.saved)
                if not (
                    isinstance(item, TimelineEvent)
                    and id(item.event) in context.alternatives
                )
            ),
            key=lambda item: _position(item, context.positions),
        )
        self.tools: dict[str, ToolInfo] = {}
        self.subagents: list[atif.Trajectory] = []
        self.subagent_ids: set[str] = set()
        # agents that a tool ran: the tool's result references them (a forked
        # deepagent subagent runs in a branch, so the timeline does not mark
        # it `tool_invoked`)
        self.tool_agents = {
            item.event.agent_span_id
            for item in self.items
            if isinstance(item, TimelineEvent)
            and isinstance(item.event, ToolEvent)
            and item.event.agent_span_id is not None
        }
        for item in self.items:
            if isinstance(item, TimelineSpan):
                trajectory = self._subagent(item)
                if trajectory is not None:
                    self.subagents.append(trajectory)
                    self.subagent_ids.add(item.id)

    def _subagent(self, span: TimelineSpan) -> atif.Trajectory | None:
        built = _SpanBuilder(span, self.context)
        steps = built.steps()
        if not steps:
            return None
        return atif.Trajectory(
            schema_version=ATIF_SCHEMA_VERSION,
            trajectory_id=span.id,
            agent=atif.Agent(
                name=span.name,
                version=self.context.version,
                tool_definitions=_tool_definitions(built.tools),
            ),
            steps=steps,
            subagent_trajectories=built.subagents or None,
        )

    def steps(self) -> list[atif.Step]:
        drafts: list[_Draft] = []
        seen: set[str] = set()
        open_calls: dict[str, _Draft] = {}
        for index, item in enumerate(self.items):
            if isinstance(item, TimelineSpan):
                ref = (
                    [atif.SubagentTrajectoryRef(trajectory_id=item.id)]
                    if item.id in self.subagent_ids
                    else None
                )
                if (
                    ref is not None
                    and not item.tool_invoked
                    and item.id not in self.tool_agents
                ):
                    drafts.append(
                        _Draft(
                            {"source": "agent", "message": "", "llm_call_count": 0},
                            results=[
                                atif.ObservationResult(
                                    content=item.agent_result,
                                    subagent_trajectory_ref=ref,
                                )
                            ],
                        )
                    )
                continue
            event = item.event
            if isinstance(event, ModelEvent) and _is_agent_call(event):
                self._turn(event, drafts, seen, open_calls)
            elif isinstance(event, ToolEvent):
                subagent_ref = (
                    [atif.SubagentTrajectoryRef(trajectory_id=event.agent_span_id)]
                    if event.agent_span_id in self.subagent_ids
                    else None
                )
                content = _with_error(
                    _content(event.result, self.context.images),
                    event.error.message if event.error is not None else None,
                )
                self._join(open_calls, event.id, content, subagent_ref)
            elif isinstance(event, CompactionEvent) and not compaction_failed(event):
                later = next(
                    (
                        later.event
                        for later in self.items[index + 1 :]
                        if isinstance(later, TimelineEvent)
                        and isinstance(later.event, ModelEvent)
                        and _is_agent_call(later.event)
                        and later.event.role == event.role
                    ),
                    None,
                )
                drafts.append(self._compaction(event, later, seen))

        return _to_steps(drafts)

    def _turn(
        self,
        event: ModelEvent,
        drafts: list[_Draft],
        seen: set[str],
        open_calls: dict[str, _Draft],
    ) -> None:
        messages = _restore_tool_media(event.input)
        self._join_bridged(messages, open_calls)
        drafts.extend(_input_steps(messages, seen, self.context.images))
        if _call_failed(event) or not event.output.choices:
            return

        message = event.output.message
        agent_ids = event.agent_tool_call_ids or []
        call_ids = [
            agent_ids[i] if i < len(agent_ids) else call.id
            for i, call in enumerate(message.tool_calls or [])
        ]
        for tool in event.tools:
            self.tools[tool.name] = tool
        draft = _Draft(
            {
                "source": "agent",
                "timestamp": event.timestamp.isoformat(),
                "model_name": _serving_model(event),
                "message": _content(message.content, self.context.images),
                "reasoning_content": readable_reasoning(message),
                "reasoning_effort": event.config.reasoning_effort,
                "tool_calls": [
                    atif.ToolCall(
                        tool_call_id=call_id,
                        function_name=call.function,
                        arguments=call.arguments,
                    )
                    for call, call_id in zip(message.tool_calls or [], call_ids)
                ]
                or None,
                "metrics": _metrics(event),
            }
        )
        drafts.append(draft)
        open_calls.update({call_id: draft for call_id in call_ids})

    def _join_bridged(
        self, messages: list[ChatMessage], open_calls: dict[str, _Draft]
    ) -> None:
        """Add the results of calls with no `ToolEvent` from a later call's input.

        An open call's result is the last tool message with its id.
        """
        replies = {
            message.tool_call_id: message
            for message in messages
            if isinstance(message, ChatMessageTool)
            and message.tool_call_id in open_calls
        }
        for call_id, reply in replies.items():
            open_calls.pop(call_id).results.append(
                atif.ObservationResult(
                    source_call_id=call_id,
                    content=_with_error(
                        _content(reply.content, self.context.images),
                        reply.error.message if reply.error is not None else None,
                    ),
                )
            )

    def _join(
        self,
        open_calls: dict[str, _Draft],
        call_id: str,
        content: str | list[atif.ContentPart] | None,
        ref: list[atif.SubagentTrajectoryRef] | None,
    ) -> None:
        """Add a tool call's result to the step that last proposed its id.

        Call ids are the ids the agent received. A call id names one open call
        at a time, so a reused id joins the latest call that has it.
        """
        draft = open_calls.pop(call_id, None)
        if draft is None:
            return
        draft.results.append(
            atif.ObservationResult(
                source_call_id=call_id,
                content=content,
                subagent_trajectory_ref=ref,
            )
        )

    def _compaction(
        self, event: CompactionEvent, later: ModelEvent | None, seen: set[str]
    ) -> _Draft:
        summary = event.type == "summary"
        context: dict[str, Any] = {"type": "compaction" if summary else "pruning"}
        fields: dict[str, Any] = {
            "source": "system",
            "timestamp": event.timestamp.isoformat(),
            "message": f"Context {event.type} compaction"
            + (f" ({event.source})" if event.source else ""),
        }
        results: list[atif.ObservationResult] = []
        if later is not None and summary:
            context["boundary"] = "replace"
            results = [
                atif.ObservationResult(
                    content=_content(message.content, self.context.images),
                    extra={"role": message.role},
                )
                for message in later.input
            ]
            seen.update(_message_key(message) for message in later.input)
        elif later is not None and event.type == "trim":
            context["boundary"] = "truncate"
        fields["extra"] = {"context_management": context}
        return _Draft(fields, results=results)


def _flatten(
    content: Sequence[TimelineEvent | TimelineSpan], saved: set[str]
) -> list[TimelineEvent | TimelineSpan]:
    """The agent's own items.

    Init and scoring spans give no steps. A utility span gives
    only the model calls whose answer is in the conversation (`saved`): the
    timeline takes a real answer under `max_tokens=1` for a cache warmup.
    Other spans that are not agent spans, branches included, are flattened
    into the agent (see `_alternatives()` for the turns a branch tried).
    """
    items: list[TimelineEvent | TimelineSpan] = []
    for item in content:
        if not isinstance(item, TimelineSpan):
            items.append(item)
        elif item.utility:
            items.extend(
                TimelineEvent(event=event)
                for event in _timeline_events(item)
                if isinstance(event, ModelEvent) and _answer_saved(event, saved)
            )
        elif item.span_type in ("init", "scorers"):
            continue
        elif item.span_type == "agent":
            items.append(item)
        else:
            items.extend(_flatten([*item.content, *item.branches], saved))
    return items


def _position(item: TimelineEvent | TimelineSpan, positions: dict[int, int]) -> int:
    """An item's position in the transcript (a span's is its first event's).

    The timeline does not keep transcript order: it puts a solver's events
    before the agents it runs.
    """
    if isinstance(item, TimelineEvent):
        return positions.get(id(item.event), len(positions))
    return min(
        (_position(child, positions) for child in item.content),
        default=len(positions),
    )


def _is_agent_call(event: ModelEvent) -> bool:
    """A model call of the agent's own, which gives its new input steps.

    A bridged call its agent marked as utility is not, unless it issued tool
    calls (as the viewer shows it).
    """
    return not event.utility or (
        bool(event.output.choices) and bool(event.output.message.tool_calls)
    )


def _message_key(message: ChatMessage) -> str:
    return message.id or f"{message.role}:{message.text}"


def _restore_tool_media(messages: list[ChatMessage]) -> list[ChatMessage]:
    """`messages` with the tool media that a provider moved to a user message put back.

    A provider that takes no media in tool results replaces each image or
    document with a placeholder and moves it, in order, to a user message
    with `tool_call_id` after the results (see
    `tool_result_media_as_user_message()`). Merging consecutive user messages
    can add the user's own content after it. Each item goes back in place of
    its placeholder, and the user message keeps the rest, if any.
    """
    restored = list(messages)
    for index, message in enumerate(messages):
        if not (
            isinstance(message, ChatMessageUser)
            and message.tool_call_id
            and isinstance(message.content, list)
        ):
            continue
        media = list(message.content)
        start = index
        while start > 0 and isinstance(messages[start - 1], ChatMessageTool):
            start -= 1
        for position in range(start, index):
            tool = restored[position]
            assert isinstance(tool, ChatMessageTool)
            if tool.tool_call_id not in message.tool_call_id or not isinstance(
                tool.content, list
            ):
                continue
            content: list[Content] = []
            for part in tool.content:
                media_type = (
                    _MEDIA_TYPES.get(part.text)
                    if isinstance(part, ContentText)
                    else None
                )
                if (
                    media_type is not None
                    and media
                    and isinstance(media[0], media_type)
                ):
                    content.append(media.pop(0))
                else:
                    content.append(part)
            restored[position] = tool.model_copy(update={"content": content})
        restored[index] = message.model_copy(update={"content": media})
    return [
        message
        for message in restored
        if not (isinstance(message, ChatMessageUser) and message.content == [])
    ]


_MEDIA_TYPES = {placeholder: kind for kind, placeholder in MEDIA_PLACEHOLDERS.items()}


def _input_steps(
    messages: list[ChatMessage], seen: set[str], images: dict[str, bytes]
) -> list[_Draft]:
    """Steps for the system and user messages not seen before in this trajectory."""
    drafts: list[_Draft] = []
    for message in messages:
        if not isinstance(message, ChatMessageSystem | ChatMessageUser):
            continue
        key = _message_key(message)
        if key in seen:
            continue
        seen.add(key)
        drafts.append(
            _Draft(
                {"source": message.role, "message": _content(message.content, images)}
            )
        )
    return drafts


def _to_steps(drafts: list[_Draft]) -> list[atif.Step]:
    return [
        atif.Step(
            step_id=number,
            **draft.fields,
            observation=atif.Observation(results=draft.results)
            if draft.results
            else None,
        )
        for number, draft in enumerate(drafts, start=1)
    ]


def _metrics(event: ModelEvent) -> atif.Metrics | None:
    usage = event.output.usage
    if usage is None:
        return None
    cache_read = usage.input_tokens_cache_read or 0
    return atif.Metrics(
        prompt_tokens=usage.input_tokens
        + cache_read
        + (usage.input_tokens_cache_write or 0),
        completion_tokens=usage.output_tokens,
        cached_tokens=cache_read,
        # a cache read returns the stored output without a provider call
        cost_usd=None if event.cache == "read" else usage.total_cost,
    )


def _tool_definitions(tools: dict[str, ToolInfo]) -> list[dict[str, Any]] | None:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters.model_dump(exclude_none=True),
            },
        }
        for tool in tools.values()
    ] or None


# Content ----------------------------------------------------------------------

ImageMediaType = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]

_URL_EXTENSIONS: dict[str, ImageMediaType] = {
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}
_FILE_EXTENSIONS: dict[ImageMediaType, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}
_DATA_URL = re.compile(r"^data:(image/[a-z]+);base64,(.*)$", re.S)


def _content(
    content: str | Sequence[Content] | ToolResult,
    images: dict[str, bytes],
) -> str | list[atif.ContentPart]:
    """Message or result content as an ATIF string or content parts.

    Text and images are kept (an image held inline is added to `images`; an
    image URL with a JPEG, PNG, GIF or WebP extension is referenced by its
    URL). Other content is dropped. Text-only content is one string.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, int | float | bool):
        return str(content)
    parts: list[atif.ContentPart] = []
    for item in content if isinstance(content, list) else [content]:
        if isinstance(item, ContentText):
            parts.append(atif.ContentPart(type="text", text=item.text))
        elif isinstance(item, ContentImage):
            source = _image_source(item.image, images)
            if source is not None:
                parts.append(atif.ContentPart(type="image", source=source))
    if all(part.type == "text" for part in parts):
        return "\n".join(part.text or "" for part in parts)
    return parts


def _with_error(
    output: str | list[atif.ContentPart], error: str | None
) -> str | list[atif.ContentPart]:
    """A tool result: its output, then the error diagnostic.

    A tool that fails, such as on a timeout, can return partial output with
    its error. The result keeps both.
    """
    if not error:
        return output
    if not output:
        return error
    if isinstance(output, str):
        return f"{output}\n\n{error}"
    return [*output, atif.ContentPart(type="text", text=error)]


def _image_source(image: str, images: dict[str, bytes]) -> atif.ImageSource | None:
    data_url = _DATA_URL.match(image)
    if data_url is not None:
        media_type = next((t for t in _FILE_EXTENSIONS if t == data_url.group(1)), None)
        if media_type is None:
            return None
        data = base64.b64decode(data_url.group(2))
        path = (
            f"images/{hashlib.sha256(data).hexdigest()}.{_FILE_EXTENSIONS[media_type]}"
        )
        images[path] = data
        return atif.ImageSource(media_type=media_type, path=path)
    if image.startswith(("http://", "https://")):
        extension = posixpath.splitext(urlparse(image).path)[1].lstrip(".").lower()
        if extension in _URL_EXTENSIONS:
            return atif.ImageSource(media_type=_URL_EXTENSIONS[extension], path=image)
    return None
