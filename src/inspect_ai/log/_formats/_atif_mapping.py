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
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._timeline import (
    TimelineEvent,
    TimelineSpan,
    timeline_build,
)
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log._file import is_log_file
from inspect_ai.log._log import EvalLog, EvalSample
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.tool._tool import ToolResult
from inspect_ai.tool._tool_info import ToolInfo

from . import _atif_types as atif
from ._common import (
    UnsupportedLogStatus,
    check_writable,
    open_log_samples,
    write_file,
)
from ._reasoning import readable_reasoning

logger = getLogger(__name__)

ATIF_SCHEMA_VERSION: Literal["ATIF-v1.8"] = "ATIF-v1.8"

_SAFE_UUID = re.compile(r"[A-Za-z0-9_-]+")

_ATIF_STATUSES = ("success", "error", "cancelled")


async def convert_atif(log: str, log_dir: str, overwrite: bool) -> list[str]:
    """Write a log's ATIF files into `log_dir` (see `write_atif()`)."""
    written: list[str] = []
    async with open_log_samples(log, _check_status) as log_samples:
        header = log_samples.header
        async with AsyncFilesystem() as fs:
            images_written: set[str] = set()
            async for sample in log_samples.samples():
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
                    await write_file(fs, path, data)
                    images_written.add(path)
                    written.append(path)
                path = f"{log_dir}/{uuid}.json"
                await check_writable(fs, [path], overwrite)
                await write_file(
                    fs,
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
    if not _SAFE_UUID.fullmatch(uuid) or is_log_file(f"{uuid}.json", [".json"]):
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
    built = _SpanBuilder(timeline_build(sample.events).root, version, images)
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


def _agent_name(header: EvalLog) -> str:
    if header.eval.solver:
        return registry_unqualified_name(header.eval.solver)
    from inspect_ai._eval.task.run import eval_plan_agent_name

    return eval_plan_agent_name(header.plan) or PKG_NAME


class _CallIds(NamedTuple):
    """The ids of a tool call."""

    model: str
    """The id the model gave."""

    agent: str
    """The id the agent received."""


@dataclass
class _Draft:
    """A step under construction."""

    fields: dict[str, Any]
    calls: list[_CallIds] = field(default_factory=list)
    """The ids of each tool call."""
    message_id: str | None = None
    """The id of the assistant message that proposed the calls."""
    results: list[atif.ObservationResult] = field(default_factory=list)


_NESTED_TOOL_AGENT_PREFIX = "tool-agent-"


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
        pending: dict[str, _Draft] = {}
        for index, item in enumerate(self.items):
            if isinstance(item, TimelineSpan):
                ref = (
                    [atif.SubagentTrajectoryRef(trajectory_id=item.id)]
                    if item.id in self.subagent_ids
                    else None
                )
                if item.id.startswith(_NESTED_TOOL_AGENT_PREFIX):
                    # the span replaces the call's ToolEvent: join its result
                    # even when the agent gave no trajectory
                    call_id = item.id[len(_NESTED_TOOL_AGENT_PREFIX) :]
                    self._join(drafts, pending, call_id, item.agent_result, ref)
                elif ref is not None and not item.tool_invoked:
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
                self._turn(event, drafts, seen, pending)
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
                    drafts,
                    pending,
                    event.id,
                    content,
                    subagent_ref,
                    event.call_message_id,
                )
            elif isinstance(event, CompactionEvent) and not compaction_failed(event):
                later = next(
                    (
                        later.event
                        for later in self.items[index + 1 :]
                        if isinstance(later, TimelineEvent)
                        and isinstance(later.event, ModelEvent)
                        and _is_turn(later.event)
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
        pending: dict[str, _Draft],
    ) -> None:
        self._join_bridged(event.input, pending)
        drafts.extend(_input_steps(event.input, seen, self.images))
        if not event.output.choices:
            return

        message = event.output.message
        agent_ids = event.agent_tool_call_ids or []
        calls = [
            _CallIds(call.id, agent_ids[i] if i < len(agent_ids) else call.id)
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
                        tool_call_id=ids.agent,
                        function_name=call.function,
                        arguments=call.arguments,
                    )
                    for call, ids in zip(message.tool_calls or [], calls)
                ]
                or None,
                "metrics": _metrics(event),
            },
            calls=calls,
            message_id=message.id,
        )
        drafts.append(draft)
        pending.update({ids.agent: draft for ids in calls})

    def _join_bridged(
        self, messages: list[ChatMessage], pending: dict[str, _Draft]
    ) -> None:
        """Add the results of calls with no `ToolEvent` from a later call's input.

        A call's result is the tool message with its id after the message that
        proposed it (anywhere in the input when that message is not in it). More
        than one such tool message is ambiguous and gives no result.
        """
        proposed = {
            message.id: index
            for index, message in enumerate(messages)
            if isinstance(message, ChatMessageAssistant) and message.id
        }
        for call_id, draft in list(pending.items()):
            start = proposed.get(draft.message_id or "", -1) + 1
            replies = [
                message
                for message in messages[start:]
                if isinstance(message, ChatMessageTool)
                and message.tool_call_id == call_id
            ]
            if not replies:
                continue
            del pending[call_id]
            if len(replies) == 1:
                draft.results.append(
                    atif.ObservationResult(
                        source_call_id=call_id,
                        content=_content(replies[0].content, self.images),
                    )
                )

    def _join(
        self,
        drafts: list[_Draft],
        pending: dict[str, _Draft],
        call_id: str,
        content: ToolResult | None,
        ref: list[atif.SubagentTrajectoryRef] | None,
        message_id: str | None = None,
    ) -> None:
        """Add a tool call's result to the step that proposed the call.

        A result joins its call by the call id (as the model gave it or as the
        agent received it), on the step whose message is `message_id` when one
        is, else on the latest step whose calls have that id. A step where more
        than one call has the id is ambiguous and gives no result.
        """
        proposing = [d for d in drafts if any(call_id in ids for ids in d.calls)]
        if not proposing:
            return
        draft = next(
            (
                d
                for d in reversed(proposing)
                if message_id and d.message_id == message_id
            ),
            proposing[-1],
        )
        matches = [ids.agent for ids in draft.calls if call_id in ids]
        for agent_id in matches:
            if pending.get(agent_id) is draft:
                del pending[agent_id]
        if len(matches) != 1:
            return
        draft.results.append(
            atif.ObservationResult(
                source_call_id=matches[0],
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


def _is_turn(event: Any) -> bool:
    """A model call that gives an agent step."""
    return (
        isinstance(event, ModelEvent)
        and _is_agent_call(event)
        and bool(event.output.choices)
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
