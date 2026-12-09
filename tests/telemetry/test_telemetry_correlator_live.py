"""The live correlator: its protocol with Inspect and its incremental attribution."""

from datetime import datetime, timezone

import pytest
from pydantic import BaseModel

from inspect_ai._telemetry._registrations import ExecRegistration, ExecStarted
from inspect_ai._telemetry.correlator._protocol import (
    ContainerKnown,
    Heartbeat,
    HeartbeatRequest,
    Ready,
    SampleEnded,
    SampleStarted,
    Shutdown,
    Stats,
    decode_child_message,
    decode_parent_message,
    encode,
)

TIME = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)


def registration(
    marker: str, sample_uuid: str = "s1", span_id: str = "tool"
) -> ExecRegistration:
    return ExecRegistration(
        marker=marker,
        time=TIME,
        sample_uuid=sample_uuid,
        eval_id="e",
        run_id="r",
        epoch=1,
        span_id=span_id,
        agent_span_id="agent",
        sandbox="docker",
        project="p",
        service="default",
        exec_path="api",
    )


@pytest.mark.parametrize(
    "message",
    [
        registration("m"),
        ExecStarted(marker="m", time=TIME, pid=7, exec_id="x", container_id="c" * 64),
        ContainerKnown(container_id="c" * 64, sample_uuid="s1"),
        SampleStarted(sample_uuid="s1"),
        SampleEnded(sample_uuid="s1"),
        HeartbeatRequest(seq=3),
        Shutdown(),
    ],
)
def test_parent_messages_round_trip(message: BaseModel) -> None:
    line = encode(message)
    assert line.endswith("\n") and line.count("\n") == 1
    assert decode_parent_message(line) == message


def test_invalid_parent_messages_raise() -> None:
    with pytest.raises(ValueError, match="Invalid message"):
        decode_parent_message('{"type": "nope"}')


def test_child_messages_round_trip_and_partial_lines_are_discarded() -> None:
    for message in [Ready(), Heartbeat(seq=2), Stats(counts={"events": 4})]:
        assert decode_child_message(encode(message)) == message
    line = encode(Stats(counts={"events": 4}))
    assert decode_child_message(line[: len(line) // 2]) is None
    assert decode_child_message("not json") is None
    assert decode_child_message('{"type": "register"}') is None
