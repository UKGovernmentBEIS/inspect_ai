import json
from pathlib import Path

import pytest

from inspect_ai._telemetry.correlator._tetragon import parse_events, parse_time

FIXTURES = Path(__file__).parent / "fixtures"


def read_events(path: Path) -> list[str]:
    return path.read_text().splitlines()


def test_parse_time_keeps_nanoseconds() -> None:
    assert parse_time("2026-12-08T21:54:49.493734188Z") == 1796766889493734188
    assert parse_time("2026-12-08T21:54:49Z") == 1796766889000000000
    assert parse_time("2026-12-08T21:54:49.5+00:00") == 1796766889500000000
    with pytest.raises(ValueError):
        parse_time("2026-12-08 21:54:49")


def test_parse_exec_exit_and_kprobe_events() -> None:
    parsed = parse_events(read_events(FIXTURES / "scenarios/forge/tetragon.jsonl"))
    assert not parsed.skipped
    kinds = {e.kind for e in parsed.events}
    assert kinds == {"process_exec", "process_exit", "process_kprobe"}

    root = next(e for e in parsed.events if e.process.pid == 1601054)
    assert root.kind == "process_exec"
    assert root.process.binary == "/usr/bin/timeout"
    assert root.process.marker == "9d01f557b934c81432f0db73e116bbe9"
    assert root.process.container == "7057e22f0d136eb5702c526ad446e1c"
    assert root.process.start_time == parse_time("2026-12-08T21:56:08.404320851Z")
    assert root.parent is not None
    assert root.parent.binary == "/usr/bin/runc"
    assert root.parent.container is None
    assert root.ancestors

    kprobe = next(e for e in parsed.events if e.kind == "process_kprobe")
    assert kprobe.clone_flags == 0x8000
    assert kprobe.clone_parent
    assert not root.clone_parent


def test_unknown_invalid_and_malformed_lines_are_counted() -> None:
    exec_event = {
        "process_exec": {"process": {"exec_id": "a", "pid": 1}},
        "time": "2026-12-08T21:54:49Z",
    }
    lines = [
        json.dumps(exec_event),
        json.dumps({"process_loader": {}, "time": "2026-12-08T21:54:49Z"}),
        '{"process_exec": {"process": {"exec_id": "b"',
        "",
        json.dumps({"process_exit": {"process": {"pid": 2}}}),
        json.dumps({"process_exec": {"process": {"exec_id": "c", "pid": "3"}}}),
        json.dumps({"process_exec": {"process": {"exec_id": "d", "start_time": "x"}}}),
    ]
    parsed = parse_events(lines)
    assert [e.process.exec_id for e in parsed.events] == ["a"]
    assert parsed.events[0].parent is None
    assert dict(parsed.skipped) == {
        "process_loader": 1,
        "invalid JSON": 1,
        "malformed process_exit": 1,
        "malformed process_exec": 2,
    }
