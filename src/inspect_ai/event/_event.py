from typing import Annotated, TypeAlias, Union

from pydantic import Field

from inspect_ai.event._score_edit import ScoreEditEvent

from ._anchor import AnchorEvent
from ._approval import ApprovalEvent
from ._branch import BranchEvent
from ._checkpoint import CheckpointEvent
from ._communication import CommunicationEvent
from ._compaction import CompactionEvent
from ._error import ErrorEvent
from ._info import InfoEvent
from ._input import InputEvent
from ._interrupt import InterruptEvent
from ._logger import LoggerEvent
from ._message import MessageEvent
from ._model import ModelEvent
from ._review import ReviewEvent
from ._sample_init import SampleInitEvent
from ._sample_limit import SampleLimitEvent
from ._sandbox import SandboxEvent
from ._score import ScoreEvent
from ._sentinel import SentinelEvent
from ._span import SpanBeginEvent, SpanEndEvent
from ._state import StateEvent
from ._step import StepEvent
from ._store import StoreEvent
from ._subtask import SubtaskEvent
from ._swarm import SwarmEvent
from ._tool import ToolEvent

Event: TypeAlias = Union[
    SampleInitEvent,
    SampleLimitEvent,
    SandboxEvent,
    StateEvent,
    StoreEvent,
    ModelEvent,
    ToolEvent,
    MessageEvent,
    AnchorEvent,
    ApprovalEvent,
    ReviewEvent,
    SentinelEvent,
    CommunicationEvent,
    SwarmEvent,
    BranchEvent,
    CheckpointEvent,
    CompactionEvent,
    InputEvent,
    InterruptEvent,
    ScoreEvent,
    ScoreEditEvent,
    ErrorEvent,
    LoggerEvent,
    InfoEvent,
    SpanBeginEvent,
    SpanEndEvent,
    StepEvent,
    SubtaskEvent,
]
"""Event in a transcript.

When validating events from JSON or dicts (i.e. reading logs), validate against
:data:`DiscriminatedEvent` below rather than this bare alias — it carries the
pydantic discriminator that turns validation into a single keyed lookup. This
plain alias is deliberately left un-annotated so ``get_args(Event)`` and other
type introspection keep working (wrapping the public alias is what forced the
revert of #2714)."""


DiscriminatedEvent: TypeAlias = Annotated[Event, Field(discriminator="event")]
"""`Event` tagged with a pydantic discriminator for fast validation.

Every member carries a unique ``event`` Literal, so validating against this
alias is a single keyed lookup instead of pydantic trying all 28 union
members in turn (and re-running each candidate's validators — including the
timestamp ``BeforeValidator`` — on every rejected branch).

Use this in the ``list[Event]`` fields that are validated when reading logs.
The plain :data:`Event` alias above is deliberately left un-annotated so
``get_args(Event)`` and other type introspection keep working; wrapping the
public alias itself is what forced the revert of #2714. Serialization is
unaffected — the ``event`` tag is already emitted by every member."""
