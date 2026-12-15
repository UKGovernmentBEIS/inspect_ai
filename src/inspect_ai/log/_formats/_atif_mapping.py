"""Mapping of an eval log to Agent Trajectory Interchange Format (ATIF) v1.8 files."""

import base64
import hashlib
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib.metadata import version as package_version
from logging import getLogger
from typing import Any, Literal, NamedTuple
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
    timeline_build,
)
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log._file import read_eval_log_async
from inspect_ai.log._log import EvalLog, EvalSample
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.tool._tool import ToolResult
from inspect_ai.tool._tool_info import ToolInfo

from . import _atif_types as atif
from ._common import (
    UnsupportedLogStatus,
    log_samples,
    write_output,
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
                await write_output(fs, path, data, overwrite)
                images_written.add(path)
                written.append(path)
            path = f"{log_dir}/{uuid}.json"
            await write_output(
                fs,
                path,
                trajectory.model_dump_json(exclude_none=True, indent=2).encode(),
                overwrite,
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
    built = _SpanBuilder(
        timeline_build(_without_scorer_steps(sample.events)).root, version, images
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


@dataclass
class _Draft:
    """A step under construction."""

    fields: dict[str, Any]
    results: list[atif.ObservationResult] = field(default_factory=list)


class _CallKey(NamedTuple):
    """An open tool call: the id of its proposing message, and the call id."""

    message_id: str | None
    call_id: str


class _SpanBuilder:
    """The steps and subagents of one agent span of a timeline."""

    def __init__(
        self, span: TimelineSpan, version: str, images: dict[str, bytes]
    ) -> None:
        self.version = version
        self.images = images
        self.items = _flatten(span.content)
        self.tools: dict[str, ToolInfo] = {}
        self.subagents: list[atif.Trajectory] = []
        self.subagent_ids: set[str] = set()
        for item in self.items:
            if isinstance(item, TimelineSpan):
                trajectory = self._subagent(item)
                if trajectory is not None:
                    self.subagents.append(trajectory)
                    self.subagent_ids.add(item.id)

    def _subagent(self, span: TimelineSpan) -> atif.Trajectory | None:
        built = _SpanBuilder(span, self.version, self.images)
        steps = built.steps()
        if not steps:
            return None
        return atif.Trajectory(
            schema_version=ATIF_SCHEMA_VERSION,
            trajectory_id=span.id,
            agent=atif.Agent(
                name=span.name,
                version=self.version,
                tool_definitions=_tool_definitions(built.tools),
            ),
            steps=steps,
            subagent_trajectories=built.subagents or None,
        )

    def steps(self) -> list[atif.Step]:
        drafts: list[_Draft] = []
        seen: set[str] = set()
        open_calls: dict[_CallKey, _Draft] = {}
        for index, item in enumerate(self.items):
            if isinstance(item, TimelineSpan):
                ref = (
                    [atif.SubagentTrajectoryRef(trajectory_id=item.id)]
                    if item.id in self.subagent_ids
                    else None
                )
                if ref is not None and not item.tool_invoked:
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
                content = (
                    event.error.message if event.error is not None else event.result
                )
                self._join(
                    open_calls, event.id, event.call_message_id, content, subagent_ref
                )
            elif isinstance(event, CompactionEvent) and not compaction_failed(event):
                later = next(
                    (
                        later.event
                        for later in self.items[index + 1 :]
                        if isinstance(later, TimelineEvent)
                        and isinstance(later.event, ModelEvent)
                        and _is_agent_call(later.event)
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
        open_calls: dict[_CallKey, _Draft],
    ) -> None:
        self._join_bridged(event.input, open_calls)
        drafts.extend(_input_steps(event.input, seen, self.images))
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
                "model_name": event.model,
                "message": _content(message.content, self.images),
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
        for call_id in call_ids:
            _open_call(open_calls, message.id, call_id, draft)

    def _join_bridged(
        self, messages: list[ChatMessage], open_calls: dict[_CallKey, _Draft]
    ) -> None:
        """Add the results of calls with no `ToolEvent` from a later call's input.

        An open call's result is the last tool message with its id. A tool
        message does not name the proposing message, so it joins the latest
        open call with its id.
        """
        replies = {
            message.tool_call_id: message
            for message in messages
            if isinstance(message, ChatMessageTool) and message.tool_call_id
        }
        for call_id, reply in replies.items():
            draft = _take_call(open_calls, call_id, None)
            if draft is None:
                continue
            draft.results.append(
                atif.ObservationResult(
                    source_call_id=call_id,
                    content=_content(reply.content, self.images),
                )
            )

    def _join(
        self,
        open_calls: dict[_CallKey, _Draft],
        call_id: str,
        message_id: str | None,
        content: ToolResult | None,
        ref: list[atif.SubagentTrajectoryRef] | None,
    ) -> None:
        """Add a tool call's result to the step that proposed it (see `_take_call()`)."""
        draft = _take_call(open_calls, call_id, message_id)
        if draft is None:
            return
        draft.results.append(
            atif.ObservationResult(
                source_call_id=call_id,
                content=_content(content, self.images) if content is not None else None,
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
                    content=_content(message.content, self.images),
                    extra={"role": message.role},
                )
                for message in later.input
            ]
            seen.update(_message_key(message) for message in later.input)
        elif later is not None and event.type == "trim":
            context["boundary"] = "truncate"
        fields["extra"] = {"context_management": context}
        return _Draft(fields, results=results)


def _open_call(
    open_calls: dict[_CallKey, _Draft],
    message_id: str | None,
    call_id: str,
    draft: _Draft,
) -> None:
    """Record a proposed call as open.

    Call ids are the ids the agent received, and a provider can reuse one. A
    proposal whose message has no id replaces the open calls with its call id.
    """
    if message_id is None:
        for key in [key for key in open_calls if key.call_id == call_id]:
            del open_calls[key]
    key = _CallKey(message_id, call_id)
    open_calls.pop(key, None)
    open_calls[key] = draft


def _take_call(
    open_calls: dict[_CallKey, _Draft], call_id: str, message_id: str | None
) -> _Draft | None:
    """Close the open call a result answers.

    The call that `message_id` (the result's proposing message) proposed with
    `call_id` when the log records it. Else the latest open call with `call_id`,
    and the earlier ones with it are closed too, since a reused id names one
    open call at a time.
    """
    key = _CallKey(message_id, call_id)
    if message_id is not None and key in open_calls:
        return open_calls.pop(key)
    matching = [key for key in open_calls if key.call_id == call_id]
    for key in matching[:-1]:
        del open_calls[key]
    return open_calls.pop(matching[-1]) if matching else None


def _flatten(
    content: Sequence[TimelineEvent | TimelineSpan],
) -> list[TimelineEvent | TimelineSpan]:
    """The agent's own items in order.

    Utility spans, init and scoring spans and branches give no steps. Other
    spans that are not agent spans are flattened into the agent.
    """
    items: list[TimelineEvent | TimelineSpan] = []
    for item in content:
        if isinstance(item, TimelineSpan):
            if item.utility or item.span_type in ("init", "scorers", "branch"):
                continue
            if item.span_type == "agent":
                items.append(item)
            else:
                items.extend(_flatten(item.content))
            continue
        items.append(item)
    return items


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
        cost_usd=usage.total_cost,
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
