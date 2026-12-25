import dataclasses
import json
from collections.abc import Mapping, MutableMapping
from logging import getLogger
from typing import (
    Any,
    Callable,
    Final,
    Iterator,
    Literal,
    NamedTuple,
    Sequence,
    overload,
)

from pydantic import BaseModel, JsonValue
from typing_extensions import NotRequired, TypedDict

from inspect_ai._util.constants import BASE_64_DATA_REMOVED
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentData,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
)
from inspect_ai._util.hash import content_key
from inspect_ai._util.json import JsonChange, exceeds_max_depth, to_json_safe
from inspect_ai._util.lineage import PrefixLineages
from inspect_ai._util.url import is_data_uri
from inspect_ai.dataset._dataset import Sample
from inspect_ai.event._pool import (
    _CALL_MESSAGE_KEYS,
    CallMessageKey,
    _build_call_index,
    _build_msg_index,
    condense_model_event_calls,
    condense_model_event_inputs,
    resolve_model_event_calls,
    resolve_model_event_inputs,
)
from inspect_ai.event._validate import (
    _chat_message_list_adapter,
    validate_chat_messages,
    validate_events_json,
)
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageBase,
    logged_json,
)
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.tool._tool import ToolResult
from inspect_ai.tool._tool_call import ToolCall
from inspect_ai.tool._tool_info import ToolInfo

from ..event._communication import CommunicationEvent
from ..event._event import (
    Event,
)
from ..event._info import InfoEvent
from ..event._message import MessageEvent
from ..event._model import ModelEvent
from ..event._sample_init import SampleInitEvent
from ..event._state import StateEvent
from ..event._store import StoreEvent
from ..event._subtask import SubtaskEvent
from ..event._swarm import SwarmEvent
from ..event._tool import ToolEvent
from ._log import EvalSample, EvalSampleSummary, EventsData

logger = getLogger(__name__)


ATTACHMENT_PROTOCOL = "attachment://"

CONTENT_PROTOCOL = "tc://"
"""Legacy prefix for attachment references, read as ``attachment://``."""


def _has_ref_prefix(text: str) -> bool:
    """Whether readers would take ``text`` as an attachment reference."""
    return text.startswith((ATTACHMENT_PROTOCOL, CONTENT_PROTOCOL))


MAX_SAMPLE_DUMP_DEPTH = 250
"""Nesting depth at which a condensed sample is checked for serializability.

Not a rejection threshold: exceeding it only triggers the explicit
serialization check in `condense_sample` (see there). Set just below
pydantic-core's hard JSON serialization limit (it writes 254 nested containers
but fails at 255) and above `MAX_JSON_VALUE_DEPTH` (240) plus the nesting a
walked value's position within the sample typically adds, so ordinary samples
rarely pay for the check (and when a deep-but-writable sample does trip it,
the serialization check — not this threshold — decides acceptance).
"""


class SampleSerializationError(ValueError):
    """Sample content cannot be serialized to the eval log.

    Raised by `condense_sample` when a sample's content defeats the log
    writer's serializer (e.g. nested beyond pydantic-core's depth limit).
    A `ValueError` subclass so callers handling condensation failures
    generically keep working; `log_sample` catches this type specifically
    so recorder/flush I/O errors are never mistaken for it.
    """


class WalkContext(TypedDict):
    message_cache: dict[str, tuple[ChatMessage, ChatMessage]]
    """Cache of walked messages keyed by message id.

    Each value is ``(pre_walk_message, walked_result)``: lookups verify
    against the *pre-walk* message (by identity first, then equality)
    because the walked result has rewritten content and never compares
    equal to an incoming un-walked message.

    The entry holds the live pre-walk object, so a message mutated in
    place after being walked identity-hits and resolves to its stale
    first-walked form (consistent with ``event/_pool_index.py``).
    Staleness needs a mutation to land between two walks sharing one
    context, so the rule for callers is that a context must not outlive
    the walk that built it: build it, walk, drop it, with nothing else
    running in between. The two contexts that do outlive a single walk
    are safe for their own reasons — log recovery walks only messages it
    deserialized itself, and ``Transcript``'s per-sample context reaches
    ``CallWalkCache.condense`` only, which walks the JSON call payload
    and never a ``ChatMessage``, so its message cache stays empty.

    Entries are only valid for one content function — never share a
    context across walks with different content functions.
    """

    only_core: bool

    resolve_completion: NotRequired[bool]
    """Resolve a ``ModelOutput.completion`` derived from the first choice's text.

    Logs written before 0.3.123 did not store ``completion``, so the
    ``ModelOutput`` validator copies it from the first choice's text, which
    in a condensed log is an ``attachment://`` reference. When set,
    ``walk_model_output`` replaces a completion equal to that pre-walk text
    with the walked text. Any other completion is stored raw text and is
    left as written. Only the resolvers set it: condensing must not turn a
    stored completion into a reference.
    """

    call_message_cache: NotRequired[dict[int, tuple[JsonValue, JsonValue]]]
    """Walked model-call wire messages keyed by ``id`` of the pre-walk value.

    Each value is ``(pre_walk_value, walked_result)``; a hit requires the
    identical object. Logged calls share wire-message objects across events
    (see ``CallMessageInterner``), so walking every event's call costs one
    walk per distinct message. Same lifetime rule as ``message_cache``.
    """

    call_fn: NotRequired[Callable[[str], str]]
    """Content function for ``ModelEvent.call`` payloads (``walk_model_event``).

    Set where calls are in a different state from the other fields: a
    sample resolved with "core" (or produced by a run), and the events a
    transcript gives the subscribers that keep their own attachment store,
    hold condensed calls and raw values elsewhere. When absent, calls go
    through ``content_fn``.
    """

    media_fn: NotRequired[Callable[[str], str]]
    """Content function for media in tool results (``walk_tool_result``).

    Condensation sets it to the message media policy (every data URI
    pooled or removed, other values inline) so a result image is treated
    exactly like the same image in the tool message, while ``content_fn``
    keeps pooling the event's text. When absent, media go through
    ``content_fn``: resolution needs no distinction, and the sample buffer
    applies its one policy to messages and events alike.
    """


def attachment_refs_from_value(value: JsonValue) -> set[str]:
    """Collect ``attachment://`` refs from a parsed-JSON (or dumped) value.

    JSON containers are a subset of the object graphs
    :func:`attachment_refs_from_object` walks, so this is that walk under a
    narrower parameter type — one traversal to keep in sync, not two.
    """
    return attachment_refs_from_object(value)


def attachment_refs_from_object(
    value: object,
    message_refs: Callable[["ChatMessageBase"], frozenset[str] | None] | None = None,
) -> set[str]:
    """Collect ``attachment://`` refs by walking a live object graph.

    Equivalent to ``attachment_refs_from_value(obj.model_dump(mode="python"))``
    without materializing the dump — for a ``ModelEvent`` the dump deep-copies
    the entire conversation on every call, which made per-update refcounting
    O(conversation) on the event loop.

    Unlike the dump-based path, cyclic values (reachable via ``metadata`` or
    ``SubtaskEvent.result``) terminate cleanly instead of raising
    ``RecursionError``: container nodes are visited once by identity.

    Args:
        value: Root object (typically an ``Event``).
        message_refs: Optional hook consulted for every ``ChatMessageBase``
            encountered. Returning a ``frozenset`` supplies that message's
            refs without traversing it (memoization); returning ``None``
            falls through to inline scanning.

    Returns:
        Referenced attachment hashes (``attachment://`` prefix stripped).
    """
    refs: set[str] = set()
    prefix_len = len(ATTACHMENT_PROTOCOL)
    seen: set[int] = set()  # container nodes visited once, by identity
    stack: list[object] = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            if v.startswith(ATTACHMENT_PROTOCOL):
                refs.add(v[prefix_len:])
            continue
        if id(v) in seen:
            continue
        seen.add(id(v))
        if isinstance(v, BaseModel):
            if message_refs is not None and isinstance(v, ChatMessageBase):
                cached = message_refs(v)
                if cached is not None:
                    refs.update(cached)
                    continue
            # __dict__ plus __pydantic_extra__ (extra="allow" models, e.g.
            # CheckpointEvent); __pydantic_private__ is excluded from dumps
            # too, so correctly never reached here
            stack.extend(v.__dict__.values())
            extra = v.__pydantic_extra__
            if extra:
                stack.extend(extra.values())
        elif isinstance(v, dict):
            stack.extend(v.values())  # keys are never scanned, matching the dump path
        elif isinstance(v, (list, tuple, set, frozenset)):
            stack.extend(v)
        elif dataclasses.is_dataclass(v) and not isinstance(v, type):
            # e.g. ToolCall - a pydantic dataclass, not a BaseModel
            stack.extend(getattr(v, f.name) for f in dataclasses.fields(v))
    return refs


def condense_events(
    events: Sequence[Event],
) -> tuple[list[Event], EventsData]:
    """De-duplicate repeated content in a sequence of events.

    Extracts repeated ModelEvent inputs and calls into shared pools,
    replacing inline content with pool index references.

    Args:
        events: Events to condense.

    Returns:
        Tuple of (condensed events, events data containing message and call pools).
    """
    condensed_events, _, new_msgs = condense_model_event_inputs(events, 0, {})
    message_pool: list[ChatMessage] = [msg for _, msg in new_msgs]
    condensed_events, _, new_calls = condense_model_event_calls(condensed_events, 0, {})
    call_pool: list[JsonValue] = [call_msg for _, call_msg in new_calls]
    return condensed_events, EventsData(messages=message_pool, calls=call_pool)


def expand_events(
    events: Sequence[Event] | str,
    data: EventsData | str,
) -> list[Event]:
    """Reverse :func:`condense_events` — restore pooled content into events.

    Args:
        events: Condensed events (with pool index references), or a JSON-serialized
            ``list[Event]``.
        data: Events data returned by :func:`condense_events`, or a JSON-serialized
            ``EventsData``.

    Returns:
        Events with full message inputs and call request messages restored.
    """
    if isinstance(events, str):
        events = validate_events_json(events)
    if isinstance(data, str):
        raw = json.loads(data)
        data = EventsData(
            messages=validate_chat_messages(raw.get("messages", [])),
            calls=raw.get("calls", []),
        )
    result = resolve_model_event_inputs(list(events), data["messages"])
    result = resolve_model_event_calls(result, data["calls"])
    return result


def is_log_serializable(sample: EvalSample) -> bool:
    """Whether every log writer can actually serialize this sample.

    Uses the recorders' own serialization, probed at the deepest position a
    writer places the sample: the `.eval` recorder writes it at the JSON root,
    but the `.json` recorder writes the whole `EvalLog`, nesting each sample
    two containers deeper (`EvalLog` -> `samples` list -> sample). The two
    wrapper lists reproduce that nesting, so a sample accepted here cannot
    fail later at flush time in either format.
    """
    try:
        to_json_safe([[sample]], indent=None)
        return True
    except Exception:
        return False


def condense_sample(sample: EvalSample, log_images: bool = True) -> EvalSample:
    """Reduce the storage size of the eval sample.

    Reduce size by:
    1. De-duplicating larger content fields (especially important for images
       but also for message repeated over and over in the event stream)
    2. Removing base64 encoded images if log_images is True

    The de-duplication of content fields can be reversed by calling
    `resolve_attachments()`. Removal of base64 encoded images is a
    one-way operation.

    The sample's attachment state (see `EvalSample`) says which strings
    that begin with `attachment://` or `tc://` are references. In a sample
    that holds references (the default, as read from a log without resolving
    attachments), one that names an attachment is kept as a reference. In a
    sample resolved with "core" (or just produced by a run), strings outside
    `ModelEvent.call` are all literal text; in one resolved with "full",
    every string is. Each literal string with those prefixes is stored as an
    attachment of its own, so it reads back as written.

    Args:
       sample (EvalSample): Eval sample to condense.
       log_images (bool): Should base64 images be logged for this sample.

    Returns:
       EvalSample: Eval sample in condensed form.
    """
    state = attachment_state(sample)
    existing_attachments = dict(sample.attachments)
    attachments = dict(existing_attachments)
    rewritten_attachments: set[str] = set()
    existing_keys = {value: hash for hash, value in existing_attachments.items()}
    events_policy = events_attachment_fn(
        attachments, log_images, escape_refs=True, existing_keys=existing_keys
    )
    messages_policy = messages_attachment_fn(
        attachments, log_images, escape_refs=True, existing_keys=existing_keys
    )
    condensed_fn = existing_attachments_content_fn(
        existing_attachments.get, rewritten_attachments, events_policy, keep_pooled=True
    )
    call_fn = events_policy if state == "full" else condensed_fn
    events_fn = condensed_fn if state == "condensed" else events_policy
    messages_fn = (
        existing_attachments_content_fn(
            existing_attachments.get,
            rewritten_attachments,
            messages_policy,
            keep_pooled=True,
        )
        if state == "condensed"
        else messages_policy
    )
    # The events and messages walks rewrite content differently (events_fn
    # pools long text as attachments; messages_fn leaves it inline), so they
    # must not share a message cache: sample.messages contains the same
    # objects/ids as event inputs and a shared cache would return
    # event-walked results during the messages walk.
    events_context = WalkContext(
        message_cache={},
        only_core=False,
        media_fn=messages_fn,
        call_message_cache={},
        call_fn=call_fn,
    )
    messages_context = WalkContext(message_cache={}, only_core=False)
    condensed_events = walk_events(sample.events, events_fn, events_context)
    retry_events_context = WalkContext(
        message_cache={},
        only_core=False,
        media_fn=messages_fn,
        call_message_cache={},
        call_fn=call_fn,
    )
    condensed_error_retries = (
        [
            retry.model_copy(
                update={
                    "events": walk_events(
                        retry.events,
                        events_fn,
                        retry_events_context,
                    )
                    if retry.events is not None
                    else None
                }
            )
            for retry in sample.error_retries
        ]
        if sample.error_retries is not None
        else None
    )

    # condense events
    existing = sample.events_data
    existing_context = WalkContext(message_cache={}, only_core=False)
    existing_msgs = (
        [
            walk_chat_message(message, events_fn, existing_context)
            for message in existing["messages"]
        ]
        if existing
        else []
    )
    existing_calls = (
        [walk_json_value(call, call_fn, existing_context) for call in existing["calls"]]
        if existing
        else []
    )

    msg_index = _build_msg_index(existing_msgs)
    condensed_events, _, new_msgs = condense_model_event_inputs(
        condensed_events, len(existing_msgs), msg_index
    )
    message_pool: list[ChatMessage] = [
        *existing_msgs,
        *(msg for _, msg in new_msgs),
    ]

    call_index = _build_call_index(existing_calls)
    condensed_events, _, new_calls = condense_model_event_calls(
        condensed_events, len(existing_calls), call_index
    )
    call_pool: list[JsonValue] = [
        *existing_calls,
        *(call_msg for _, call_msg in new_calls),
    ]
    events_data = EventsData(messages=message_pool, calls=call_pool)

    condensed_sample = sample.model_copy(
        update={
            "input": walk_input(sample.input, messages_fn, messages_context),
            "messages": walk_chat_messages(
                sample.messages, messages_fn, messages_context
            ),
            "events": condensed_events,
            "error_retries": condensed_error_retries,
            "attachments": attachments,
            "events_data": events_data,
        }
    )
    # Rewrites can disagree across fields that share one attachment. Determine
    # liveness only after every field is condensed so no surviving reference is
    # orphaned; the full dump is the correctness cost of that final GC pass.
    dumped_sample = condensed_sample.model_dump(mode="python", exclude={"attachments"})

    # Refuse to produce a sample the log writer cannot serialize. pydantic-core
    # enforces a hard recursion limit when writing JSON, and content nested
    # beyond it (e.g. in un-walked `Any`-typed fields like store or metadata)
    # is not rejected by the python-mode dump above — it would instead detonate
    # later, when the recorder serializes the buffered sample at flush time,
    # outside the sample-logging path that can degrade gracefully (see
    # `log_sample` in _eval/task/run.py, which handles this error by logging a
    # stripped record). Failing here keeps the failure attributable to one
    # sample. The depth test only selects candidates: rejection is confirmed by
    # the writers' own serialization, so content every log format can in fact
    # write is never rejected (offline paths — convert, recover, log rewrite —
    # call this on already-logged samples and must not start failing on them).
    if exceeds_max_depth(
        dumped_sample, MAX_SAMPLE_DUMP_DEPTH
    ) and not is_log_serializable(condensed_sample):
        raise SampleSerializationError(
            f"Sample content (id: {sample.id}, epoch: {sample.epoch}) is nested "
            "too deeply to be serialized to the eval log."
        )

    referenced_attachments = attachment_refs_from_value(dumped_sample)
    return _with_attachment_state(
        condensed_sample.model_copy(
            update={
                "attachments": {
                    hash: value
                    for hash, value in attachments.items()
                    if hash not in rewritten_attachments
                    or hash in referenced_attachments
                }
            }
        ),
        "condensed",
    )


AttachmentState = Literal["condensed", "core", "full"]
"""How far a sample's attachment references have been resolved (see `EvalSample`)."""


def attachment_state(sample: EvalSample) -> AttachmentState:
    """How far the sample's attachment references have been resolved."""
    return sample._attachment_state


def mark_attachments_resolved(
    sample: EvalSample, state: Literal["core", "full"]
) -> EvalSample:
    """Mark a sample whose fields hold raw values as resolved, in place.

    For a sample built from raw values rather than read from a log: one
    produced by a run is "core", since the transcript condensed its
    `ModelEvent.call` payloads while it ran.

    Returns:
       The sample.
    """
    return _with_attachment_state(sample, state)


def _with_attachment_state(sample: EvalSample, state: AttachmentState) -> EvalSample:
    sample._attachment_state = state
    return sample


def _escape_refs_fn(attachments: MutableMapping[str, str]) -> Callable[[str], str]:
    """Content function storing each string with a reference prefix as an attachment."""
    create_attachment = attachment_fn(attachments)

    def fn(text: str) -> str:
        return create_attachment(text) if _has_ref_prefix(text) else text

    return fn


def escape_literal_refs(sample: EvalSample) -> EvalSample:
    """Store a resolved sample's literal reference text as attachments of its own.

    For a sample written without condensing (the JSON recorder). Readers
    take a string that begins with `attachment://` or `tc://` as a
    reference, so each such literal string becomes a reference to an
    attachment holding it, and reads back as written. Which strings are
    literal follows the sample's attachment state (see `condense_sample`):
    none in a sample that holds references, which is returned as it is.
    Other content stays as it is.

    Args:
       sample: Sample to write.

    Returns:
       The sample with its literal reference text stored as attachments.
    """
    state = attachment_state(sample)
    if state == "condensed":
        return sample
    attachments = dict(sample.attachments)
    content_fn = _escape_refs_fn(attachments)

    def context() -> WalkContext:
        return WalkContext(message_cache={}, only_core=state == "core")

    return _with_attachment_state(
        sample.model_copy(
            update={
                "input": walk_input(sample.input, content_fn, context()),
                "messages": walk_chat_messages(sample.messages, content_fn, context()),
                "events": walk_events(sample.events, content_fn, context()),
                "error_retries": [
                    retry.model_copy(
                        update={
                            "events": walk_events(retry.events, content_fn, context())
                        }
                    )
                    if retry.events is not None
                    else retry
                    for retry in sample.error_retries
                ]
                if sample.error_retries is not None
                else None,
                "attachments": attachments,
            }
        ),
        "condensed",
    )


def escape_literal_input_refs(
    input: str | list[ChatMessage], attachments: MutableMapping[str, str]
) -> str | list[ChatMessage]:
    """Store literal reference text in a raw message-list input as attachments.

    For a raw input written with condensed messages (a recovered sample's
    input taken from its buffered summary), which `condense_sample` would
    otherwise take as references when a literal names one of the sample's
    attachments. A string input is returned as it is, as condensing leaves it.

    Args:
       input: Raw sample input.
       attachments: The sample's attachments, which the literals are added to.

    Returns:
       The input with its literal reference text stored as attachments.
    """
    return walk_input(
        input,
        _escape_refs_fn(attachments),
        WalkContext(message_cache={}, only_core=True),
    )


def escape_literal_event_refs(
    events: Sequence[Event], attachments: MutableMapping[str, str]
) -> list[Event]:
    """Store literal reference text in raw events outside model calls as attachments.

    For new events merged into a sample that holds references (scorer events
    added by `score()`), which `condense_sample` would otherwise take as
    references when a literal names one of the sample's attachments.

    Args:
       events: Raw events.
       attachments: The sample's attachments, which the literals are added to.

    Returns:
       The events with their literal reference text stored as attachments.
    """
    return walk_events(
        list(events),
        _escape_refs_fn(attachments),
        WalkContext(message_cache={}, only_core=True),
    )


def condensed_sample_summary(sample: EvalSample) -> EvalSampleSummary:
    """Summary of a sample, with literal reference text in its input restored.

    For recorders, which summarize the condensed samples they write.
    Condensing stores literal `attachment://` and `tc://` text as an
    attachment of its own, and summaries carry no attachments, so the
    literal is put back: in a sample that holds references, a reference
    whose attachment holds prefixed text is such a literal; other references
    stay as they are. A resolved sample's input is already literal.

    Args:
       sample: Sample to summarize.

    Returns:
       Summary of the sample.
    """
    attachments = sample.attachments
    if (
        attachment_state(sample) != "condensed"
        or isinstance(sample.input, str)
        or not any(_has_ref_prefix(value) for value in attachments.values())
    ):
        return sample.summary()

    def content_fn(text: str) -> str:
        if text.startswith(ATTACHMENT_PROTOCOL):
            value = attachments.get(text.removeprefix(ATTACHMENT_PROTOCOL))
            if value is not None and _has_ref_prefix(value):
                return value
        return text

    input = walk_input(
        sample.input, content_fn, WalkContext(message_cache={}, only_core=True)
    )
    return sample.model_copy(update={"input": input}).summary()


def resolved_sample_summary(sample: EvalSample) -> EvalSampleSummary:
    """Summary of a sample, with the attachment references in its input resolved.

    For the sample buffer, which keeps its own attachment store and takes
    raw values. A resolved sample's input is raw already.

    Args:
       sample: Sample to summarize.

    Returns:
       Summary of the sample, with raw input.
    """
    if attachment_state(sample) != "condensed" or not sample.attachments:
        return sample.summary()
    input = walk_input(
        sample.input,
        resolve_attachment_fn(sample.attachments),
        WalkContext(message_cache={}, only_core=True),
    )
    return sample.model_copy(update={"input": input}).summary()


def condense_event(
    event: Event,
    attachments: MutableMapping[str, str],
    log_images: bool = True,
    context: WalkContext | None = None,
    *,
    escape_refs: bool = False,
    call_fn: Callable[[str], str] | None = None,
) -> Event:
    """Condense one event into attachments.

    Args:
        event: Event to condense.
        attachments: Attachment map extracted content is written to.
        log_images: Keep base64 images (otherwise they are removed).
        context: Walk context whose message cache is reused.
        escape_refs: Store literal reference text as an attachment of its
            own (see `events_attachment_fn`). Only for raw values.
        call_fn: Content function for `ModelEvent.call`, for a call in a
            different state from the other fields (see `WalkContext`).
    """
    event_fn = events_attachment_fn(attachments, log_images, escape_refs=escape_refs)
    media_fn = messages_attachment_fn(attachments, log_images, escape_refs=escape_refs)
    context = WalkContext(
        message_cache=context["message_cache"] if context else {},
        only_core=False,
        media_fn=media_fn,
    )
    if call_fn is not None:
        context["call_fn"] = call_fn
    return walk_event(event, event_fn, context)


def events_attachment_fn(
    attachments: MutableMapping[str, str],
    log_images: bool = True,
    escape_refs: bool = False,
    existing_keys: Mapping[str, str] | None = None,
) -> Callable[[str], str]:
    """Content function for events: strip images when requested and pool text over 100 characters.

    Args:
        attachments: Attachment map extracted content is written to.
        log_images: Keep base64 images (otherwise they are removed).
        escape_refs: Store a string that begins with `attachment://` or
            `tc://` as an attachment of its own, so it reads back as written.
            Only for raw values: a reference already in the input would be
            stored as literal text.
        existing_keys: As for `attachment_fn`.
    """
    create_attachment = attachment_fn(attachments, existing_keys)

    def fn(text: str) -> str:
        if not log_images and is_data_uri(text):
            return BASE_64_DATA_REMOVED
        elif len(text) > 100 or (escape_refs and _has_ref_prefix(text)):
            return create_attachment(text)
        else:
            return text

    return fn


def messages_attachment_fn(
    attachments: MutableMapping[str, str],
    log_images: bool = True,
    escape_refs: bool = False,
    existing_keys: Mapping[str, str] | None = None,
) -> Callable[[str], str]:
    """Content function for messages: pool or strip images, keep text inline.

    Args:
        attachments: Attachment map extracted content is written to.
        log_images: Pool base64 images as attachments (otherwise they are
            removed).
        escape_refs: As for `events_attachment_fn`.
        existing_keys: As for `attachment_fn`.
    """
    create_attachment = attachment_fn(attachments, existing_keys)

    def fn(text: str) -> str:
        if is_data_uri(text):
            if log_images:
                return create_attachment(text)
            else:
                return BASE_64_DATA_REMOVED
        elif escape_refs and _has_ref_prefix(text):
            return create_attachment(text)
        else:
            return text

    return fn


def existing_attachments_content_fn(
    existing: Callable[[str], str | None],
    rewritten_attachments: set[str],
    content_fn: Callable[[str], str],
    keep_missing: bool = False,
    keep_pooled: bool = False,
) -> Callable[[str], str]:
    """Apply a content policy to values referenced by existing attachments.

    A string that begins with `attachment://` and names an existing
    attachment (one `existing` returns a value for) is taken as a reference,
    and the policy is applied to the attachment's value. A legacy `tc://`
    reference to one of them is kept as it is. Every other string goes
    through the policy as it is.

    Args:
        existing: Value of an existing attachment, None when there is none.
        rewritten_attachments: Hashes of the references the policy rewrote.
        content_fn: The content policy.
        keep_missing: Keep a string that begins with `attachment://` or
            `tc://` as it is when it names no existing attachment. For
            content in which every such string is a reference (a model call
            a transcript condensed).
        keep_pooled: Keep a reference as it is when the policy keeps its
            value as an attachment. For a policy that writes to a map holding
            the existing attachments, where one value can have several keys.
    """

    def fn(text: str) -> str:
        if text.startswith(ATTACHMENT_PROTOCOL):
            hash = text.removeprefix(ATTACHMENT_PROTOCOL)
            value = existing(hash)
            if value is not None:
                rewritten = content_fn(value)
                if keep_pooled and rewritten.startswith(ATTACHMENT_PROTOCOL):
                    return text
                if rewritten != text:
                    rewritten_attachments.add(hash)
                return rewritten
            if keep_missing:
                return text
        elif text.startswith(CONTENT_PROTOCOL):
            if (
                keep_missing
                or existing(text.removeprefix(CONTENT_PROTOCOL)) is not None
            ):
                return text
        return content_fn(text)

    return fn


class AttachmentKeyConflictError(ValueError):
    """An attachment key is already stored with different content."""


def attachment_fn(
    attachments: MutableMapping[str, str],
    existing_keys: Mapping[str, str] | None = None,
) -> Callable[[str], str]:
    """Content function storing each string as an attachment.

    Args:
        attachments: Attachment map the content is written to.
        existing_keys: Keys of existing attachments by their content. Content
            already stored keeps its key, which in older logs is not a
            `content_key`.

    Raises:
        AttachmentKeyConflictError: The key is already stored in
            `attachments` with different content (possible when the map
            holds keys made by an earlier Inspect version).
    """

    def create_attachment(text: str) -> str:
        hash = (existing_keys or {}).get(text) or content_key(text)
        stored = attachments.get(hash)
        if stored is not None and stored != text:
            raise AttachmentKeyConflictError(
                f"Attachment key {hash} is already stored with different content."
            )
        attachments[hash] = text
        return f"{ATTACHMENT_PROTOCOL}{hash}"

    return create_attachment


def resolve_attachment_fn(attachments: Mapping[str, str]) -> Callable[[str], str]:
    """Content function that swaps `attachment://` refs for their content.

    Refs missing from `attachments` are left as they are.
    """

    def content_fn(text: str) -> str:
        # migrate previous flavor of content reference
        if text.startswith(CONTENT_PROTOCOL):
            text = text.replace(CONTENT_PROTOCOL, ATTACHMENT_PROTOCOL, 1)
        if text.startswith(ATTACHMENT_PROTOCOL):
            return attachments.get(text.replace(ATTACHMENT_PROTOCOL, "", 1), text)
        else:
            return text

    return content_fn


class _CreatedAttachment(NamedTuple):
    """An attachment produced while walking one message."""

    hash: str
    content: str


def _recording_attachment_fn(
    inner: Callable[[str], str], created: list[_CreatedAttachment]
) -> Callable[[str], str]:
    """Wrap a content fn, recording (hash, content) for attachments it creates."""

    def fn(text: str) -> str:
        result = inner(text)
        if result is not text and result.startswith(ATTACHMENT_PROTOCOL):
            created.append(_CreatedAttachment(result[len(ATTACHMENT_PROTOCOL) :], text))
        return result

    return fn


_CALL_WALK_SLOTS: Final = 8
"""Retained request lineages per `CallWalkCache` (see `PrefixLineages`).

Each generate stream produces one lineage per turn (the raw request; the
transcript does not condense a call twice), so 8 cover ~8 interleaved
streams with distinct request prefixes.
"""


_CALL_WALK_MAX_IDLE: Final = 4 * _CALL_WALK_SLOTS
"""Prefix scans a lineage may go unmatched before it is dropped."""


def _unescape_fn(created: Sequence[_CreatedAttachment]) -> Callable[[str], str] | None:
    """Content function putting back the literal reference text among ``created``.

    None when ``created`` holds no such literal. A long string that begins
    with a reference prefix is put back too; consumers pool it again under
    the same hash.
    """
    escapes = {
        attachment.hash: attachment.content
        for attachment in created
        if _has_ref_prefix(attachment.content)
    }
    if not escapes:
        return None

    def fn(text: str) -> str:
        if text.startswith(ATTACHMENT_PROTOCOL):
            return escapes.get(text.removeprefix(ATTACHMENT_PROTOCOL), text)
        return text

    return fn


def _unescape_context() -> WalkContext:
    return WalkContext(message_cache={}, only_core=False)


class CondensedJson(NamedTuple):
    """A JSON object from a model call, condensed as `CallWalkCache` condenses calls."""

    condensed: dict[str, JsonValue]
    unescaped: dict[str, JsonValue]
    """``condensed`` with its literal reference text put back (``condensed`` itself when it has none)."""


def _condense_json_dict(
    value: dict[str, JsonValue],
    event_fn: Callable[[str], str],
    context: WalkContext,
) -> CondensedJson:
    created: list[_CreatedAttachment] = []
    condensed = walk_json_dict(
        value, _recording_attachment_fn(event_fn, created), context
    )
    unescape = _unescape_fn(created)
    return CondensedJson(
        condensed,
        condensed
        if unescape is None
        else walk_json_dict(condensed, unescape, _unescape_context()),
    )


def condense_call_response(
    response: dict[str, JsonValue], attachments: MutableMapping[str, str]
) -> CondensedJson:
    """Condense a raw model-call response as `CallWalkCache` condenses calls."""
    return _condense_json_dict(
        response,
        events_attachment_fn(attachments, escape_refs=True),
        _unescape_context(),
    )


class _WalkedCallMessage(NamedTuple):
    """One cached wire message: its walked form plus what walking created.

    ``attachments`` records what walking this message created, so prefix
    reuse can re-assert content that bounded-mode refcounting has since
    pruned from the caller's attachment map.
    """

    walked: JsonValue
    attachments: list[_CreatedAttachment]
    unescaped: JsonValue
    """``walked`` with its literal reference text put back (``walked`` itself when it has none)."""


class CondensedCall(NamedTuple):
    """A model call condensed by `CallWalkCache`."""

    call: ModelCall
    """The call, with long text pooled and literal reference text stored as attachments."""

    unescaped: ModelCall
    """``call`` with its literal reference text put back inline.

    The form transcript subscribers without an attachment store of their
    own are given when the call is notified again, so they see a literal as
    written. ``call`` itself when it holds no literal.
    """


class CallWalkCache:
    """Prefix cache for condensing model-call payloads into attachment refs.

    Prefix-cached equivalent of :func:`walk_model_call` with the events
    policy, which also stores literal text that begins with `attachment://`
    or `tc://` as an attachment of its own, so it reads back as written.
    Consecutive calls from one generate stream share their conversation
    prefix, so only the divergent tail (plus non-message request fields and
    the response, which change per notification) is walked. Requests are
    matched against recent ones (see `PrefixLineages`); logged requests
    share message objects across calls (see `CallMessageInterner`), so
    matching is mostly identity checks.

    Calls must hold raw values: a condensed call's references would be
    stored as literal text.

    Walked messages are shared by every condensed call that reuses them,
    and lineages retain the requests' own message objects, so neither
    requests nor condensed calls may be mutated in place.
    """

    def __init__(self) -> None:
        self._lineages: PrefixLineages[CallMessageKey, _WalkedCallMessage] = (
            PrefixLineages(_CALL_WALK_SLOTS, _CALL_WALK_MAX_IDLE)
        )

    def condense(
        self,
        call: ModelCall,
        attachments: MutableMapping[str, str],
        context: WalkContext,
    ) -> CondensedCall:
        """Condense a model call's payload into attachment references.

        Prefix messages reused from a cached lineage have their attachment
        content re-asserted into ``attachments`` — bounded-mode refcounting
        may have pruned it while the prefix text lives on in the
        conversation.

        Args:
            call: Model call to condense, holding raw values.
            attachments: Attachment map extracted content is written to.
            context: Walk context (shared message cache); ``only_core``
                leaves the call untouched, as in :func:`walk_model_call`.

        Returns:
            The condensed call.
        """
        if context.get("only_core") is True:
            return CondensedCall(call, call)

        event_fn = events_attachment_fn(attachments, escape_refs=True)
        msg_key = next((k for k in _CALL_MESSAGE_KEYS if k in call.request), None)
        msgs = call.request.get(msg_key) if msg_key is not None else None
        if msg_key is None or not isinstance(msgs, list) or not msgs:
            created: list[_CreatedAttachment] = []
            condensed = walk_model_call(
                call, _recording_attachment_fn(event_fn, created), context
            )
            unescape = _unescape_fn(created)
            return CondensedCall(
                condensed,
                condensed
                if unescape is None
                else walk_model_call(condensed, unescape, _unescape_context()),
            )

        match = self._lineages.match(msg_key, msgs)
        entries = match.entries
        for entry in entries:
            for created_attachment in entry.attachments:
                attachments[created_attachment.hash] = created_attachment.content

        for msg in msgs[match.length :]:
            created_attachments: list[_CreatedAttachment] = []
            walked = walk_json_value(
                msg, _recording_attachment_fn(event_fn, created_attachments), context
            )
            unescape = _unescape_fn(created_attachments)
            entries.append(
                _WalkedCallMessage(
                    walked,
                    created_attachments,
                    walked
                    if unescape is None
                    else walk_json_value(walked, unescape, _unescape_context()),
                )
            )

        self._lineages.record(match, list(msgs), entries)

        rest = _condense_json_dict(
            {k: v for k, v in call.request.items() if k != msg_key}, event_fn, context
        )
        response = (
            _condense_json_dict(call.response, event_fn, context)
            if call.response
            else None
        )

        def condensed_call(
            messages: list[JsonValue],
            rest: dict[str, JsonValue],
            response: dict[str, JsonValue] | None,
        ) -> ModelCall:
            request: dict[str, JsonValue] = dict(rest)
            request[msg_key] = messages
            return call.model_copy(update={"request": request, "response": response})

        condensed = condensed_call(
            [entry.walked for entry in entries],
            rest.condensed,
            response.condensed if response is not None else None,
        )
        if (
            rest.unescaped is rest.condensed
            and (response is None or response.unescaped is response.condensed)
            and all(entry.unescaped is entry.walked for entry in entries)
        ):
            return CondensedCall(condensed, condensed)
        return CondensedCall(
            condensed,
            condensed_call(
                [entry.unescaped for entry in entries],
                rest.unescaped,
                response.unescaped if response is not None else None,
            ),
        )


def resolve_sample_attachments(
    sample: EvalSample,
    resolve_attachments: bool | Literal["full", "core"] = "core",
) -> EvalSample:
    """Resolve content attachments (typically images) in sample.

    Take 'attachment://*` references and resolve them to their
    underlying content, then remove the 'attachments' entries that are no
    longer referenced. "core" leaves `ModelEvent.call` condensed, so the
    attachments its references still point at are retained; "full" resolves
    everything and clears the field.

    The returned sample is marked as resolved (see `EvalSample`). A sample
    already resolved that far is returned as it is; for one resolved with
    "core", "full" resolves only its model calls.

    Args:
       sample (EvalSample): Eval sample with attachments.
       resolve_attachments: Should attachments be resolved. "core" means only resolving attachments in the core fields.

    Returns:
       EvalSample: Sample with attachment content resolved.
    """
    if resolve_attachments is False:
        return sample
    level: Literal["core", "full"] = "core" if resolve_attachments == "core" else "full"
    state = attachment_state(sample)
    if state == "full" or state == level:
        return sample
    if state == "core":
        return _resolve_core_sample_calls(sample)

    content_fn = resolve_attachment_fn(sample.attachments)
    context = WalkContext(
        message_cache={},
        only_core=level == "core",
        resolve_completion=True,
    )

    # Resolve pools before events — pool messages may contain attachment:// refs
    ed = sample.events_data
    msg_pool = ed["messages"] if ed else []
    call_pool = ed["calls"] if ed else []

    resolved_pool: list[ChatMessage] = [
        walk_chat_message(v, content_fn, context) for v in msg_pool
    ]
    resolved_call_pool: list[JsonValue] = (
        call_pool
        if context.get("only_core")
        else [walk_json_value(v, content_fn, context) for v in call_pool]
    )

    resolved_events = walk_events(sample.events, content_fn, context)
    resolved_events = resolve_model_event_inputs(resolved_events, resolved_pool)
    resolved_events = resolve_model_event_calls(resolved_events, resolved_call_pool)
    retry_events_context = WalkContext(
        message_cache={},
        only_core=resolve_attachments == "core",
        resolve_completion=True,
    )
    resolved_error_retries = (
        [
            retry.model_copy(
                update={
                    "events": walk_events(
                        retry.events,
                        content_fn,
                        retry_events_context,
                    )
                    if retry.events is not None
                    else None
                }
            )
            for retry in sample.error_retries
        ]
        if sample.error_retries is not None
        else None
    )

    resolved_sample = sample.model_copy(
        update={
            "input": walk_input(sample.input, content_fn, context),
            "messages": walk_chat_messages(sample.messages, content_fn, context),
            "events": resolved_events,
            "error_retries": resolved_error_retries,
            "attachments": {},
            "events_data": None,
        }
    )

    _with_attachment_state(resolved_sample, level)

    # "full" resolves every reference, so nothing can still point at the map.
    if level == "full" or not sample.attachments:
        return resolved_sample

    # "core" leaves ModelEvent.call condensed, so its attachment:// refs
    # survive into the resolved sample. Retain what they point at (the same
    # liveness pass condense_sample runs) or they become unresolvable.
    referenced_attachments = _sample_attachment_refs(resolved_sample)
    if not referenced_attachments:
        return resolved_sample
    return resolved_sample.model_copy(
        update={
            "attachments": {
                hash: value
                for hash, value in sample.attachments.items()
                if hash in referenced_attachments
            }
        }
    )


def _resolve_core_sample_calls(sample: EvalSample) -> EvalSample:
    """Resolve the model calls of a sample resolved with "core".

    Its other fields hold raw values already, and resolving them again would
    take literal reference text in them as references.
    """
    resolved = sample.model_copy(
        update={
            "events": resolve_event_calls(sample.events, sample.attachments),
            "error_retries": [
                retry.model_copy(
                    update={
                        "events": resolve_event_calls(retry.events, sample.attachments)
                    }
                )
                if retry.events is not None
                else retry
                for retry in sample.error_retries
            ]
            if sample.error_retries is not None
            else None,
            "attachments": {},
        }
    )
    return _with_attachment_state(resolved, "full")


def resolve_event_calls(
    events: list[Event], attachments: Mapping[str, str]
) -> list[Event]:
    """Resolve the `ModelEvent.call` payloads of events, leaving other fields as they are.

    For events whose other fields hold raw values already (a run's
    transcript condenses only the calls).
    """
    return _walk_event_calls(events, resolve_attachment_fn(attachments))


def condense_event_calls(
    events: list[Event], attachments: MutableMapping[str, str]
) -> list[Event]:
    """Condense raw `ModelEvent.call` payloads of events into attachments.

    Applies the policy the transcript applies while a sample runs (see
    `CallWalkCache`): long text is pooled and literal reference text stored
    as an attachment of its own. Other fields are left as they are.
    """
    return _walk_event_calls(
        events, events_attachment_fn(attachments, escape_refs=True)
    )


def _walk_event_calls(
    events: list[Event], call_fn: Callable[[str], str]
) -> list[Event]:
    def unchanged(text: str) -> str:
        return text

    return walk_events(
        events,
        unchanged,
        WalkContext(message_cache={}, only_core=False, call_fn=call_fn),
    )


def _sample_attachment_refs(sample: EvalSample) -> set[str]:
    """Collect refs from the sample's dump, dumping each shared message once.

    Expanded pools share input and call request messages across model
    events, so dumping them in place repeats them once per event.
    """
    messages: dict[int, ChatMessage] = {}
    call_messages: dict[int, JsonValue] = {}

    def without_shared(events: list[Event]) -> list[Event]:
        stripped: list[Event] = []
        for event in events:
            if isinstance(event, ModelEvent):
                messages.update((id(m), m) for m in event.input)
                update: dict[str, object] = {"input": []}
                if event.call is not None:
                    request = event.call.request
                    key = next((k for k in _CALL_MESSAGE_KEYS if k in request), None)
                    msgs = request.get(key) if key is not None else None
                    if isinstance(msgs, list):
                        call_messages.update((id(m), m) for m in msgs)
                        update["call"] = event.call.model_copy(
                            update={
                                "request": {
                                    k: v for k, v in request.items() if k != key
                                }
                            }
                        )
                event = event.model_copy(update=update)
            elif isinstance(event, (SubtaskEvent, ToolEvent)):
                event = event.model_copy(
                    update={"events": without_shared(event.events)}
                )
            stripped.append(event)
        return stripped

    stripped_sample = sample.model_copy(
        update={
            "events": without_shared(sample.events),
            "error_retries": [
                retry.model_copy(update={"events": without_shared(retry.events)})
                if retry.events is not None
                else retry
                for retry in sample.error_retries
            ]
            if sample.error_retries is not None
            else None,
        }
    )
    return (
        attachment_refs_from_value(
            stripped_sample.model_dump(mode="python", exclude={"attachments"})
        )
        | attachment_refs_from_value(
            _chat_message_list_adapter.dump_python(
                list(messages.values()), mode="python"
            )
        )
        | attachment_refs_from_value(list(call_messages.values()))
    )


def resolve_events_attachments(
    events: list[Event],
    attachments: Mapping[str, str],
    resolve_attachments: bool | Literal["full", "core"] = "core",
) -> list[Event]:
    """Resolve ``attachment://`` references in a list of events.

    The events must already have their message / call *pools* resolved
    (the buffer history provider does this via
    ``materialize_pooled_events``); this only swaps ``attachment://<hash>``
    content references back to their underlying values from
    ``attachments``.

    Args:
       events: Events (pool-resolved) that may carry ``attachment://`` refs.
       attachments: Mapping of attachment hash -> underlying content.
       resolve_attachments: Which fields to resolve. ``"core"`` (default)
           leaves ``ModelEvent.call`` condensed — matching resident
           in-memory events, whose model-call payloads stay condensed
           after ``Transcript._process_event``. ``"full"`` / ``True``
           also resolves the model call. ``False`` is a no-op.

    Returns:
       Events with attachment content resolved (a new list; inputs are
       not mutated). Returns ``events`` unchanged when
       ``resolve_attachments`` is ``False``.
    """
    if resolve_attachments is False:
        return events

    content_fn = resolve_attachment_fn(attachments)
    context = WalkContext(
        message_cache={},
        only_core=resolve_attachments == "core",
        resolve_completion=True,
    )
    return walk_events(events, content_fn, context)


def walk_events(
    events: list[Event], content_fn: Callable[[str], str], context: WalkContext
) -> list[Event]:
    return [walk_event(event, content_fn, context) for event in events]


def walk_event(
    event: Event, content_fn: Callable[[str], str], context: WalkContext
) -> Event:
    if isinstance(event, SampleInitEvent):
        return walk_sample_init_event(event, content_fn, context)
    elif isinstance(event, ModelEvent):
        return walk_model_event(event, content_fn, context)
    elif isinstance(event, StateEvent):
        return walk_state_event(event, content_fn, context)
    elif isinstance(event, StoreEvent):
        return walk_store_event(event, content_fn, context)
    elif isinstance(event, SubtaskEvent):
        return walk_subtask_event(event, content_fn, context)
    elif isinstance(event, ToolEvent):
        return walk_tool_event(event, content_fn, context)
    elif isinstance(event, MessageEvent):
        return walk_message_event(event, content_fn, context)
    elif isinstance(event, InfoEvent):
        return walk_info_event(event, content_fn, context)
    elif isinstance(event, CommunicationEvent):
        return walk_communication_event(event, content_fn, context)
    elif isinstance(event, SwarmEvent):
        return walk_swarm_event(event, content_fn, context)
    else:
        return event


def walk_subtask_event(
    event: SubtaskEvent, content_fn: Callable[[str], str], context: WalkContext
) -> SubtaskEvent:
    return event.model_copy(
        update=dict(events=walk_nested_events(event.events, content_fn, context))
    )


def walk_tool_event(
    event: ToolEvent,
    content_fn: Callable[[str], str],
    context: WalkContext,
    *,
    walk_result: bool = True,
) -> ToolEvent:
    return event.model_copy(
        update=dict(
            arguments=walk_json_dict(event.arguments, content_fn, context),
            result=walk_tool_result(event.result, context.get("media_fn", content_fn))
            if walk_result
            else event.result,
            events=walk_nested_events(event.events, content_fn, context),
        )
    )


def walk_nested_events(
    events: list[Event], content_fn: Callable[[str], str], context: WalkContext
) -> list[Event]:
    """Walk the deprecated nested ``events`` of a tool or subtask event.

    Nested events are typed ``list[Any]`` and reload from a log as plain
    dicts, which ``walk_event`` leaves untouched, so a reference written
    into a nested tool result could never be resolved on read. The results
    of nested tool events therefore stay inline.
    """
    return [
        walk_tool_event(event, content_fn, context, walk_result=False)
        if isinstance(event, ToolEvent)
        else walk_event(event, content_fn, context)
        for event in events
    ]


_MediaContent = ContentImage | ContentAudio | ContentVideo | ContentDocument


def walk_tool_result(
    result: ToolResult, content_fn: Callable[[str], str]
) -> ToolResult:
    """Apply ``content_fn`` to the media in a tool result.

    Only media (image, audio, video, document) is walked, through the same
    ``walk_media_content`` as message content and with the media content
    function from ``WalkContext`` when condensing, so a result image is pooled
    or removed exactly as the same image in a message. Text (a ``str`` result
    or ``ContentText``) stays inline: the same text is already inline in the
    tool message the model sees next, so pooling it would add an attachment
    without removing a copy.
    """
    if isinstance(result, list):
        return [
            walk_media_content(content, content_fn)
            if isinstance(content, _MediaContent)
            else content
            for content in result
        ]
    elif isinstance(result, _MediaContent):
        return walk_media_content(result, content_fn)
    else:
        return result


def walk_media_content(
    content: _MediaContent, content_fn: Callable[[str], str]
) -> _MediaContent:
    """Apply ``content_fn`` to the source field of a media content block."""
    if isinstance(content, ContentImage):
        return content.model_copy(update=dict(image=content_fn(content.image)))
    elif isinstance(content, ContentAudio):
        return content.model_copy(update=dict(audio=content_fn(content.audio)))
    elif isinstance(content, ContentVideo):
        return content.model_copy(update=dict(video=content_fn(content.video)))
    else:
        return content.model_copy(update=dict(document=content_fn(content.document)))


def walk_message_event(
    event: MessageEvent, content_fn: Callable[[str], str], context: WalkContext
) -> MessageEvent:
    return event.model_copy(
        update=dict(message=walk_chat_message(event.message, content_fn, context))
    )


def walk_info_event(
    event: InfoEvent, content_fn: Callable[[str], str], context: WalkContext
) -> InfoEvent:
    return event.model_copy(
        update=dict(data=walk_json_value(event.data, content_fn, context))
    )


def walk_communication_event(
    event: CommunicationEvent, content_fn: Callable[[str], str], context: WalkContext
) -> CommunicationEvent:
    send = event.send
    if send is not None:
        record = send.record
        if record.content is not None:
            record = record.model_copy(update=dict(content=content_fn(record.content)))
        rejected = send.rejected
        if rejected is not None:
            rejected = rejected.model_copy(
                update=dict(reason=content_fn(rejected.reason))
            )
        send = send.model_copy(update=dict(record=record, rejected=rejected))
    return event.model_copy(
        update=dict(
            send=send,
            data=walk_json_dict(event.data, content_fn, context),
        )
    )


def walk_swarm_event(
    event: SwarmEvent, content_fn: Callable[[str], str], context: WalkContext
) -> SwarmEvent:
    return event.model_copy(
        update=dict(data=walk_json_dict(event.data, content_fn, context))
    )


def walk_sample_init_event(
    event: SampleInitEvent, content_fn: Callable[[str], str], context: WalkContext
) -> SampleInitEvent:
    return event.model_copy(
        update=dict(
            sample=walk_sample(event.sample, content_fn, context),
            state=walk_json_value(event.state, content_fn, context),
        )
    )


def walk_sample(
    sample: Sample, content_fn: Callable[[str], str], context: WalkContext
) -> Sample:
    if isinstance(sample.input, str):
        return sample.model_copy(
            update=dict(input=walk_json_value(sample.input, content_fn, context))
        )
    else:
        return sample.model_copy(
            update=dict(input=walk_chat_messages(sample.input, content_fn, context))
        )


def walk_model_event(
    event: ModelEvent, content_fn: Callable[[str], str], context: WalkContext
) -> ModelEvent:
    return event.model_copy(
        update=dict(
            tools=walk_tools(event.tools, content_fn, context),
            input=walk_chat_messages(event.input, content_fn, context),
            output=walk_model_output(event.output, content_fn, context),
            call=walk_model_call(
                event.call, context.get("call_fn", content_fn), context
            ),
        ),
    )


def walk_model_output(
    output: ModelOutput, content_fn: Callable[[str], str], context: WalkContext
) -> ModelOutput:
    choices = [
        choice.model_copy(
            update=dict(message=walk_chat_message(choice.message, content_fn, context))
        )
        for choice in output.choices
    ]
    update: dict[str, Any] = dict(choices=choices)
    if (
        context.get("resolve_completion") is True
        and choices
        and output.completion == output.choices[0].message.text
    ):
        update["completion"] = choices[0].message.text
    return output.model_copy(update=update)


@overload
def walk_model_call(
    call: ModelCall, content_fn: Callable[[str], str], context: WalkContext
) -> ModelCall: ...


@overload
def walk_model_call(
    call: None, content_fn: Callable[[str], str], context: WalkContext
) -> None: ...


@overload
def walk_model_call(
    call: ModelCall | None, content_fn: Callable[[str], str], context: WalkContext
) -> ModelCall | None: ...


def walk_model_call(
    call: ModelCall | None, content_fn: Callable[[str], str], context: WalkContext
) -> ModelCall | None:
    if context.get("only_core") is True:
        return call
    if call:
        return call.model_copy(
            update={
                "request": _walk_call_request(call.request, content_fn, context),
                "response": walk_json_dict(call.response, content_fn, context)
                if call.response
                else None,
            }
        )
    else:
        return None


def _walk_call_request(
    request: dict[str, JsonValue],
    content_fn: Callable[[str], str],
    context: WalkContext,
) -> dict[str, JsonValue]:
    cache = context.get("call_message_cache")
    msg_key = next((k for k in _CALL_MESSAGE_KEYS if k in request), None)
    msgs = request.get(msg_key) if msg_key is not None else None
    if cache is None or msg_key is None or not isinstance(msgs, list):
        return walk_json_dict(request, content_fn, context)

    walked_msgs: list[JsonValue] | None = None
    for i, msg in enumerate(msgs):
        hit = cache.get(id(msg))
        if hit is not None and hit[0] is msg:
            walked = hit[1]
        else:
            walked = walk_json_value(msg, content_fn, context, depth=2)
            cache[id(msg)] = (msg, walked)
        if walked is not msg:
            if walked_msgs is None:
                walked_msgs = list(msgs)
            walked_msgs[i] = walked
    rest = {k: v for k, v in request.items() if k != msg_key}
    walked_rest = walk_json_dict(rest, content_fn, context)
    if walked_msgs is None and walked_rest is rest:
        return request
    new_msgs = walked_msgs if walked_msgs is not None else msgs
    return {k: new_msgs if k == msg_key else walked_rest[k] for k in request}


def walk_state_event(
    event: StateEvent, content_fn: Callable[[str], str], context: WalkContext
) -> StateEvent:
    event = event.model_copy(
        update=dict(
            changes=[
                walk_state_json_change(change, content_fn, context)
                for change in event.changes
            ]
        )
    )
    return event


def walk_store_event(
    event: StoreEvent, content_fn: Callable[[str], str], context: WalkContext
) -> StoreEvent:
    event = event.model_copy(
        update=dict(
            changes=[
                walk_state_json_change(change, content_fn, context)
                for change in event.changes
            ]
        )
    )
    return event


def walk_state_json_change(
    change: JsonChange, content_fn: Callable[[str], str], context: WalkContext
) -> JsonChange:
    return change.model_copy(
        update=dict(value=walk_json_value(change.value, content_fn, context))
    )


MAX_JSON_VALUE_DEPTH = 240
"""Maximum container nesting depth walked (and preserved) in JSON values.

Deeper content is replaced with `JSON_VALUE_MAX_DEPTH_EXCEEDED`: the walk
recurses per nesting level (unbounded depth would exhaust the interpreter
stack), and pydantic-core refuses to serialize structures nested beyond a
hard limit of ~255, which would otherwise crash sample logging. Set as close
to that limit as the nesting a value's position within its sample adds
(events/messages wrapper containers, well under 10 levels) allows, so values
that serialize today keep round-tripping; it also leaves ample headroom over
`MAX_TOOL_CALL_ARGUMENTS_DEPTH` (100), so depth-bounded tool arguments are
never truncated here.
"""

JSON_VALUE_MAX_DEPTH_EXCEEDED = "<max nesting depth exceeded>"
"""Marker substituted for JSON content nested beyond `MAX_JSON_VALUE_DEPTH`."""


def walk_json_value(
    value: JsonValue,
    content_fn: Callable[[str], str],
    context: WalkContext,
    depth: int = 0,
    *,
    keep_too_deep: bool = False,
) -> JsonValue:
    """Apply ``content_fn`` to the strings in a JSON value.

    Content nested beyond `MAX_JSON_VALUE_DEPTH` is replaced with
    `JSON_VALUE_MAX_DEPTH_EXCEEDED`, or, with ``keep_too_deep``, kept and
    walked without recursion: a pass over data already in a log must not
    truncate it.
    """
    if isinstance(value, str):
        return content_fn(value)
    elif isinstance(value, (list, dict)):
        if depth >= MAX_JSON_VALUE_DEPTH:
            return (
                _walk_json_iteratively(value, content_fn)
                if keep_too_deep
                else JSON_VALUE_MAX_DEPTH_EXCEEDED
            )
        elif isinstance(value, list):
            return walk_json_list(
                value, content_fn, context, depth, keep_too_deep=keep_too_deep
            )
        else:
            return walk_json_dict(
                value, content_fn, context, depth, keep_too_deep=keep_too_deep
            )
    else:
        return value


@dataclasses.dataclass
class _JsonFrame:
    value: list[JsonValue] | dict[str, JsonValue]
    items: Iterator[tuple[Any, JsonValue]]
    key: Any
    """This container's key or index in its parent."""
    walked: list[JsonValue] | dict[str, JsonValue] | None = None

    def set(self, key: Any, walked: JsonValue) -> None:
        if self.walked is None:
            self.walked = (
                list(self.value) if isinstance(self.value, list) else self.value.copy()
            )
        self.walked[key] = walked


def _json_frame(value: list[JsonValue] | dict[str, JsonValue], key: Any) -> _JsonFrame:
    items = enumerate(value) if isinstance(value, list) else iter(value.items())
    return _JsonFrame(value, items, key)


def _walk_json_iteratively(
    value: list[JsonValue] | dict[str, JsonValue], content_fn: Callable[[str], str]
) -> JsonValue:
    """`walk_json_value` with an explicit stack, for content of any depth.

    Containers are copied only where ``content_fn`` changes a string below
    them, as in the recursive walk.
    """
    stack = [_json_frame(value, None)]
    while True:
        frame = stack[-1]
        for key, child in frame.items:
            if isinstance(child, (list, dict)):
                stack.append(_json_frame(child, key))
                break
            if isinstance(child, str):
                walked = content_fn(child)
                if walked is not child:
                    frame.set(key, walked)
        else:
            stack.pop()
            done = frame.walked if frame.walked is not None else frame.value
            if not stack:
                return done
            if frame.walked is not None:
                stack[-1].set(frame.key, done)


def walk_json_list(
    value: list[JsonValue],
    content_fn: Callable[[str], str],
    context: WalkContext,
    depth: int = 0,
    *,
    keep_too_deep: bool = False,
) -> list[JsonValue]:
    walked_list: list[JsonValue] | None = None

    for i, v in enumerate(value):
        walked = walk_json_value(
            v, content_fn, context, depth + 1, keep_too_deep=keep_too_deep
        )
        if walked is not v:
            if walked_list is None:
                walked_list = list(value)
            walked_list[i] = walked

    return walked_list if walked_list is not None else value


def walk_json_dict(
    value: dict[str, JsonValue],
    content_fn: Callable[[str], str],
    context: WalkContext,
    depth: int = 0,
    *,
    keep_too_deep: bool = False,
) -> dict[str, JsonValue]:
    walked_dict: dict[str, JsonValue] | None = None

    for k, v in value.items():
        walked = walk_json_value(
            v, content_fn, context, depth + 1, keep_too_deep=keep_too_deep
        )
        if walked is not v:
            if walked_dict is None:
                walked_dict = value.copy()
            walked_dict[k] = walked

    return walked_dict if walked_dict is not None else value


def walk_input(
    input: str | list[ChatMessage],
    content_fn: Callable[[str], str],
    context: WalkContext,
) -> str | list[ChatMessage]:
    if isinstance(input, str):
        return input
    else:
        return walk_chat_messages(input, content_fn, context)


def walk_chat_messages(
    messages: list[ChatMessage],
    content_fn: Callable[[str], str],
    context: WalkContext,
) -> list[ChatMessage]:
    return [walk_chat_message(message, content_fn, context) for message in messages]


def walk_chat_message(
    message: ChatMessage, content_fn: Callable[[str], str], context: WalkContext
) -> ChatMessage:
    cache = context.get("message_cache")
    if cache is not None and message.id is not None:
        hit = cache.get(message.id)
        if hit is not None:
            pre_walk, walked = hit
            if pre_walk is message:
                return walked
            # snapshots give one id several versions, some == but logged
            # differently (True and 1), so compare what the log writes; a
            # match re-keys the entry so later sightings hit by identity
            logged = logged_json(message)
            if logged is not None and logged == logged_json(pre_walk):
                cache[message.id] = (message, walked)
                return walked
    if isinstance(message.content, str):
        res = message.model_copy(update=dict(content=content_fn(message.content)))
    else:
        res = message.model_copy(
            update=dict(
                tool_calls=[
                    walk_tool_call(tool_call, content_fn, context)
                    for tool_call in message.tool_calls
                ]
                if isinstance(message, ChatMessageAssistant) and message.tool_calls
                else None,
                content=[
                    walk_content(content, content_fn, context)
                    for content in message.content
                ],
            )
        )
    if cache is not None and message.id is not None:
        cache[message.id] = (message, res)
    return res


def walk_content(
    content: Content, content_fn: Callable[[str], str], context: WalkContext
) -> Content:
    if isinstance(content, ContentText):
        return content.model_copy(update=dict(text=content_fn(content.text)))
    elif isinstance(content, _MediaContent):
        return walk_media_content(content, content_fn)
    elif isinstance(content, ContentReasoning):
        return content.model_copy(update=dict(reasoning=content_fn(content.reasoning)))
    elif isinstance(content, ContentToolUse):
        return content.model_copy(
            update=dict(
                arguments=walk_json_value(content.arguments, content_fn, context),
                result=walk_json_value(content.result, content_fn, context),
                error=content_fn(content.error) if content.error else content.error,
            )
        )
    elif isinstance(content, ContentData):
        return content.model_copy(
            update=dict(data=walk_json_value(content.data, content_fn, context))
        )


def walk_tools(
    tools: list[ToolInfo], content_fn: Callable[[str], str], context: WalkContext
) -> list[ToolInfo]:
    return [
        tool.model_copy(
            update=dict(
                description=content_fn(tool.description),
            )
        )
        for tool in tools
    ]


def walk_tool_call(
    tool_call: ToolCall, content_fn: Callable[[str], str], context: WalkContext
) -> ToolCall:
    return ToolCall(
        id=tool_call.id,
        function=tool_call.function,
        arguments=walk_json_dict(tool_call.arguments, content_fn, context),
        parse_error=tool_call.parse_error,
        view=tool_call.view.model_copy(
            update=dict(
                # ToolCallContent.content is a non-optional str (default ""),
                # so preserve an empty content as "" — nulling it here breaks
                # readback validation (e.g. title-only lifecycle-tool views).
                content=content_fn(tool_call.view.content)
                if tool_call.view.content
                else tool_call.view.content,
            )
        )
        if tool_call.view
        else None,
        type=tool_call.type,
    )
