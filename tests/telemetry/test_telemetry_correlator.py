import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from inspect_ai._telemetry._registrations import ExecFinished, ExecRegistration
from inspect_ai._telemetry.correlator._registry import (
    ContainerLabels,
    build_registry,
    find_container,
    read_container_labels,
    read_registrations,
)
from inspect_ai._telemetry.correlator._tetragon import parse_events, parse_time

FIXTURES = Path(__file__).parent / "fixtures"


def read_events(path: Path) -> list[str]:
    return path.read_text().splitlines()


def read_records(path: Path) -> list[ExecRegistration | ExecFinished]:
    return read_registrations(path.read_text().splitlines())


def register(
    marker: str, *, sample_uuid: str | None = "sample", project: str | None = None
) -> ExecRegistration:
    return ExecRegistration(
        marker=marker,
        time=datetime(2026, 12, 8, 21, 54, 50, 246102, tzinfo=timezone.utc),
        sample_uuid=sample_uuid,
        eval_id=None,
        run_id=None,
        epoch=1,
        span_id=f"span-{marker}",
        agent_span_id=None,
        sandbox="docker",
        project=project,
        service="default" if project else None,
        exec_path="cli",
    )


def finished(
    marker: str, *, pid: int | None = None, container_id: str | None = None
) -> ExecFinished:
    return ExecFinished(
        marker=marker,
        time=datetime(2026, 12, 8, 21, 54, 51, tzinfo=timezone.utc),
        exit_code=0,
        pid=pid,
        exec_id=None,
        container_id=container_id,
        error=None,
    )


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


def test_registry_joins_registrations_by_marker() -> None:
    registry = build_registry(
        read_records(FIXTURES / "scenarios/hello/registrations.jsonl")
    )
    tool = registry.execs["551b0a9941b4c46b8ce227317b917737"]
    assert tool.sample_uuid == "NBhRWuFmAdp2pwS8Lw3Lvh"
    assert tool.span_id == "DRAPijPdqCWMLXiGC3vNpD"
    assert tool.agent_span_id == "j73Toij8Qw7tzELehHSfgG"
    assert tool.pid == 1599250
    assert tool.registered == parse_time("2026-12-08T21:54:50.739106Z")
    assert tool.finished == parse_time("2026-12-08T21:54:50.771283Z")
    container = find_container(registry, "fb3de315c9293ccc8920928f702d20e")
    assert container is not None
    assert container.sample_uuid == "NBhRWuFmAdp2pwS8Lw3Lvh"
    assert container.container_id == tool.container_id
    assert find_container(registry, "0123456789abcdef") is None
    assert find_container(registry, None) is None


def test_registry_finds_cli_containers_by_compose_labels() -> None:
    labels = read_container_labels(
        json.dumps(
            [
                {
                    "Id": "c1" * 32,
                    "Config": {
                        "Labels": {
                            "com.docker.compose.project": "p1",
                            "com.docker.compose.service": "default",
                            "inspect.sample_uuid": "sample",
                        }
                    },
                },
                {"Id": "c2" * 32, "Config": {"Labels": None}},
            ]
        )
    )
    registry = build_registry(
        [register("m1", project="p1"), finished("m1"), register("m2", project="p2")],
        labels,
    )
    assert registry.execs["m1"].container_id == "c1" * 32
    assert registry.execs["m1"].pid is None
    assert registry.execs["m2"].container_id is None
    assert registry.execs["m2"].finished is None
    unlabeled = find_container(registry, "c2c2")
    assert unlabeled is not None and unlabeled.sample_uuid is None


def test_registry_rejects_duplicate_markers_and_conflicting_samples() -> None:
    with pytest.raises(ValueError, match="two register records"):
        build_registry([register("m"), register("m")])
    with pytest.raises(ValueError, match="two exec_finished records"):
        build_registry([finished("m"), finished("m")])
    with pytest.raises(ValueError, match="belongs to samples"):
        build_registry(
            [register("m"), finished("m", container_id="c" * 64)],
            [ContainerLabels("c" * 64, {"inspect.sample_uuid": "other"})],
        )


def test_registry_counts_finished_records_without_registration() -> None:
    registry = build_registry([finished("m", pid=1)])
    assert registry.execs == {}
    assert registry.finished_without_registration == 1


def test_ambiguous_container_prefix_matches_nothing() -> None:
    registry = build_registry(
        [],
        [ContainerLabels("ab" + "0" * 62, {}), ContainerLabels("ab" + "1" * 62, {})],
    )
    assert find_container(registry, "ab") is None


def test_invalid_registration_lines_raise_with_the_line_number() -> None:
    with pytest.raises(ValueError, match="line 2: unknown record type 'other'"):
        read_registrations(["", '{"type": "other"}'])
    with pytest.raises(ValueError, match="line 1"):
        read_registrations(['{"type": "register", "marker": "m"}'])
