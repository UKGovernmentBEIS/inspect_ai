"""Messages between Inspect and the live correlator child process.

Each message is one JSON object on its own line. Inspect writes to the child's
stdin and reads its stdout; the child's logs go to stderr.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .._registrations import ExecFinished, ExecRegistration, ExecStarted


class ContainerKnown(BaseModel):
    """A container that belongs to a sample, re-sent after a restart."""

    type: Literal["container"] = "container"
    container_id: str
    sample_uuid: str


class SampleStarted(BaseModel):
    type: Literal["sample_start"] = "sample_start"
    sample_uuid: str


class SampleEnded(BaseModel):
    """The sample has ended; its state can be discarded after a grace period."""

    type: Literal["sample_end"] = "sample_end"
    sample_uuid: str


class HeartbeatRequest(BaseModel):
    type: Literal["heartbeat_request"] = "heartbeat_request"
    seq: int


class Shutdown(BaseModel):
    """Flush and exit."""

    type: Literal["shutdown"] = "shutdown"


ParentMessage = Annotated[
    ExecRegistration
    | ExecStarted
    | ExecFinished
    | ContainerKnown
    | SampleStarted
    | SampleEnded
    | HeartbeatRequest
    | Shutdown,
    Field(discriminator="type"),
]
"""A message from Inspect to the child."""


class Ready(BaseModel):
    """The child is reading Tetragon's events."""

    type: Literal["ready"] = "ready"


class Heartbeat(BaseModel):
    """Answers the `HeartbeatRequest` with the same `seq`, with the worker's progress.

    It is sent by the child's stdin reader as soon as the request is read, so
    it doesn't wait behind queued events.
    """

    type: Literal["heartbeat"] = "heartbeat"
    seq: int
    processed: int = 0
    """Items the worker has taken off the queue and handled: events and messages."""
    last_event_ns: int | None = None
    """Tetragon's timestamp of the latest event the worker has processed."""
    queue_depth: int = 0
    """Items waiting for the worker."""


class SampleFinalized(BaseModel):
    """The child has emitted all it will for the sample, and discarded its state."""

    type: Literal["sample_finalized"] = "sample_finalized"
    sample_uuid: str


class Stats(BaseModel):
    """Counters since the child started."""

    type: Literal["stats"] = "stats"
    counts: dict[str, int]


ChildMessage = Annotated[
    Ready | Heartbeat | SampleFinalized | Stats, Field(discriminator="type")
]
"""A message from the child to Inspect."""

_parent_messages: TypeAdapter[ParentMessage] = TypeAdapter(ParentMessage)
_child_messages: TypeAdapter[ChildMessage] = TypeAdapter(ChildMessage)


def encode(message: BaseModel) -> str:
    """Return a message as one line of JSON, ending in a newline."""
    return message.model_dump_json() + "\n"


def decode_parent_message(line: str) -> ParentMessage:
    """Parse a line from Inspect.

    Raises:
        ValueError: The line isn't a valid message.
    """
    try:
        return _parent_messages.validate_json(line)
    except ValidationError as ex:
        raise ValueError(f"Invalid message from Inspect: {line[:200]!r}") from ex


def decode_child_message(line: str) -> ChildMessage | None:
    """Parse a line from the child, or return `None` if it isn't a valid message.

    A child killed mid-write can leave a partial line, so invalid lines are
    discarded rather than raised.
    """
    try:
        return _child_messages.validate_json(line)
    except ValidationError:
        return None
