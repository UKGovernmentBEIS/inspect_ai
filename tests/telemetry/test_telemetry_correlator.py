import json
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

import pytest

from inspect_ai._telemetry._registrations import (
    ExecFinished,
    ExecRegistration,
    ExecStarted,
)
from inspect_ai._telemetry.correlator.__main__ import main
from inspect_ai._telemetry.correlator._attribute import (
    ProcessAttribution,
    accept_roots,
    correlate,
)
from inspect_ai._telemetry.correlator._records import correlation_records
from inspect_ai._telemetry.correlator._registry import (
    ContainerLabels,
    RegistrationRecord,
    build_registry,
    find_container,
    read_container_labels,
    read_registrations,
)
from inspect_ai._telemetry.correlator._tetragon import Event, parse_events, parse_time

FIXTURES = Path(__file__).parent / "fixtures"

SCENARIOS = sorted(p.name for p in (FIXTURES / "scenarios").iterdir() if p.is_dir())
PHASE1 = ["clone-parent", "fork-no-exec", "orphans", "replaced-timeout"]
ALL_FIXTURES = SCENARIOS + [f"phase1-{name}" for name in PHASE1]


def read_events(path: Path) -> list[str]:
    return path.read_text().splitlines()


def read_records(path: Path) -> list[RegistrationRecord]:
    return read_registrations(path.read_text().splitlines())


class Fixture(NamedTuple):
    events: list[Event]
    records: list[RegistrationRecord]


def load(name: str) -> Fixture:
    if name.startswith("phase1-"):
        events = FIXTURES / f"tetragon/{name}.jsonl"
        records = FIXTURES / f"tetragon/{name}-registrations.jsonl"
    else:
        events = FIXTURES / f"scenarios/{name}/tetragon.jsonl"
        records = FIXTURES / f"scenarios/{name}/registrations.jsonl"
    parsed = parse_events(read_events(events))
    assert not parsed.skipped
    return Fixture(parsed.events, read_records(records))


def without_pids(
    records: list[RegistrationRecord], *, containers: bool = False
) -> list[RegistrationRecord]:
    """The records as the CLI path writes them: no PID and, optionally, no container."""
    update: dict[str, None] = {"pid": None, "exec_id": None}
    if containers:
        update["container_id"] = None
    return [
        r.model_copy(update=update) if isinstance(r, ExecFinished) else r
        for r in records
    ]


def without_events(events: list[Event], exec_id: str) -> list[Event]:
    return [e for e in events if e.process.exec_id != exec_id]


def exec_event(events: list[Event], pid: int, binary: str) -> Event:
    return next(
        e
        for e in events
        if e.kind == "process_exec"
        and e.process.pid == pid
        and e.process.binary == binary
    )


def attribution_of(
    fixture: Fixture, pid: int, binary: str, *, events: list[Event] | None = None
) -> ProcessAttribution:
    events = fixture.events if events is None else events
    correlation = correlate(events, build_registry(fixture.records))
    return next(
        a
        for e, a in zip(correlation.events, correlation.attributions)
        if e.process.pid == pid and e.process.binary == binary
    )


FORGE_MARKERS = [
    "6d7f7e9c7f43a7f4d2dd623080714d0c",
    "9d01f557b934c81432f0db73e116bbe9",
    "335867a10956c702ee54cc3baeb79b3b",
]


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


def started(
    marker: str, *, pid: int, container_id: str, second: int = 50
) -> ExecStarted:
    return ExecStarted(
        marker=marker,
        time=datetime(2026, 12, 8, 21, 54, second, 500000, tzinfo=timezone.utc),
        pid=pid,
        exec_id=f"exec-{marker}",
        container_id=container_id,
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


def test_registry_takes_the_pid_and_container_from_exec_started() -> None:
    registry = build_registry(
        [
            register("m"),
            started("m", pid=7, container_id="c" * 64),
            register("n"),
            started("n", pid=8, container_id="d" * 64),
            started("n", pid=9, container_id="d" * 64, second=55),
            finished("n", pid=9),
        ]
    )
    m, n = registry.execs["m"], registry.execs["n"]
    assert (m.pid, m.container_id, m.finished) == (7, "c" * 64, None)
    # A retried exec starts twice; the last start is the one that finished.
    assert (n.pid, n.container_id) == (9, "d" * 64)
    assert set(registry.containers) == {"c" * 64, "d" * 64}
    lines = [
        r.model_dump_json()
        for r in [register("m"), started("m", pid=7, container_id="c")]
    ]
    assert read_registrations(lines)[1] == started("m", pid=7, container_id="c")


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


@pytest.mark.parametrize("name", ALL_FIXTURES)
def test_pid_rule_accepts_a_root_for_every_registered_exec(name: str) -> None:
    fixture = load(name)
    registry = build_registry(fixture.records)
    roots = accept_roots(fixture.events, registry)
    assert roots.missing == []
    assert roots.by_pid == registry.execs.keys()
    for marker, root in roots.accepted.items():
        assert root.kind == "process_exec"
        assert root.process.pid == registry.execs[marker].pid
        assert root.process.marker == marker


@pytest.mark.parametrize("name", ALL_FIXTURES)
def test_rules_6_6_accept_the_same_roots_without_pids(name: str) -> None:
    fixture = load(name)
    by_pid = accept_roots(fixture.events, build_registry(fixture.records))
    by_rules = accept_roots(
        fixture.events, build_registry(without_pids(fixture.records))
    )
    assert by_rules.missing == []
    assert by_rules.by_pid == set()
    assert by_rules.accepted == by_pid.accepted


def test_rules_6_6_find_cli_containers_through_labels() -> None:
    fixture = load("hello")
    expected = accept_roots(fixture.events, build_registry(fixture.records)).accepted
    labels = [
        ContainerLabels(
            "fb3de315c9293ccc8920928f702d20ea704cf730a66e8ead8c3a8d3bee4b1d92",
            {
                "com.docker.compose.project": "inspect-hello-ivf9qkes56ht6kg5n",
                "com.docker.compose.service": "default",
                "inspect.sample_uuid": "NBhRWuFmAdp2pwS8Lw3Lvh",
            },
        )
    ]
    records = without_pids(fixture.records, containers=True)

    with_labels = accept_roots(fixture.events, build_registry(records, labels))
    assert with_labels.accepted == expected

    without_labels = accept_roots(fixture.events, build_registry(records))
    assert without_labels.accepted == {}
    assert {m.reason for m in without_labels.missing} == {"container_unknown"}


def test_clone_parent_child_of_a_live_root_is_not_accepted() -> None:
    # The forged /bin/true passes rules 1-4: marker, container, and the shim as its parent.
    fixture = load("phase1-clone-parent")
    forged = exec_event(fixture.events, 1812016, "/bin/true")
    assert forged.parent is not None
    assert forged.parent.binary == "/usr/bin/containerd-shim-runc-v2"
    marker = "b0bca054aa358e6a076a9a85d760fabe"
    assert forged.process.marker == marker

    for records in (fixture.records, without_pids(fixture.records)):
        root = accept_roots(fixture.events, build_registry(records)).accepted[marker]
        assert root.process.pid == 1812009
        assert root.process.binary == "/usr/local/bin/forge_clone_parent"


def test_a_missing_root_event_accepts_nothing_with_a_pid() -> None:
    fixture = load("phase1-clone-parent")
    marker = "b0bca054aa358e6a076a9a85d760fabe"
    real = exec_event(fixture.events, 1812009, "/usr/local/bin/forge_clone_parent")
    events = without_events(fixture.events, real.process.exec_id)

    roots = accept_roots(events, build_registry(fixture.records))
    assert marker not in roots.accepted
    assert [(m.exec.marker, m.reason) for m in roots.missing] == [
        (marker, "no_root_event")
    ]

    # Without the PID, rules 6.6 accept the forged child: why 6.7 comes first.
    fallback = accept_roots(events, build_registry(without_pids(fixture.records)))
    assert fallback.accepted[marker].process.pid == 1812016


def test_a_root_without_parent_data_is_not_accepted() -> None:
    fixture = load("hello")
    marker = "551b0a9941b4c46b8ce227317b917737"
    events = [
        e._replace(parent=None) if e.process.pid == 1599250 else e
        for e in fixture.events
    ]
    roots = accept_roots(events, build_registry(fixture.records))
    assert [(m.exec.marker, m.reason) for m in roots.missing] == [
        (marker, "no_root_event")
    ]


def test_rules_6_6_apply_the_registered_time_window() -> None:
    fixture = load("hello")
    registry = build_registry(without_pids(fixture.records))
    early = accept_roots(fixture.events, registry, clock_offset=-2_000_000_000)
    assert early.accepted == {}
    assert {m.reason for m in early.missing} == {"no_candidate"}
    # The VM's clock was 67-99 ms ahead of the registrations' during this run.
    exact = accept_roots(fixture.events, registry, clock_tolerance=0)
    assert exact.missing != []
    shifted = accept_roots(
        fixture.events, registry, clock_offset=80_000_000, clock_tolerance=20_000_000
    )
    assert shifted.missing == []


def test_a_copied_marker_in_another_execs_tree_is_forged() -> None:
    # The forge scenario's second call runs `env INSPECT_EXEC_ID=<first call's> /bin/true`.
    fixture = load("forge")
    forged = attribution_of(fixture, 1601083, "/bin/true")
    assert forged.attribution == "forged_marker"
    assert forged.exec is not None
    assert forged.exec.marker == FORGE_MARKERS[2]
    assert attribution_of(fixture, 1601083, "/usr/bin/env").attribution == "descendant"


def test_a_clone_parent_child_reparented_to_init_is_sample_only() -> None:
    # timeout exited as the forged child was created, so its parent is the container's PID 1.
    fixture = load("forge")
    child = attribution_of(fixture, 1601063, "/bin/true")
    assert child.attribution == "sample_only"
    assert child.exec is None
    sample_uuid = build_registry(fixture.records).execs[FORGE_MARKERS[0]].sample_uuid
    assert child.sample_uuid == sample_uuid


def test_a_clone_parent_child_of_a_live_root_is_forged() -> None:
    fixture = load("phase1-clone-parent")
    child = attribution_of(fixture, 1812016, "/bin/true")
    assert child.attribution == "forged_marker"
    assert child.exec is None


def test_a_forged_root_is_flagged_when_the_real_root_event_is_missing() -> None:
    fixture = load("phase1-clone-parent")
    real = exec_event(fixture.events, 1812009, "/usr/local/bin/forge_clone_parent")
    events = without_events(fixture.events, real.process.exec_id)
    child = attribution_of(fixture, 1812016, "/bin/true", events=events)
    assert child.attribution == "forged_marker"


def test_descendants_of_a_missing_root_are_sample_only() -> None:
    fixture = load("phase1-clone-parent")
    root = exec_event(fixture.events, 1812053, "/usr/bin/timeout")
    events = without_events(fixture.events, root.process.exec_id)
    child = attribution_of(
        fixture, 1812059, "/usr/local/bin/forge_clone_parent", events=events
    )
    assert child.attribution == "sample_only"
    assert child.exec is None


def test_ancestors_link_descendants_across_missing_events() -> None:
    fixture = load("hello")
    bash = exec_event(fixture.events, 1599256, "/usr/bin/bash")
    events = without_events(fixture.events, bash.process.exec_id)
    assert attribution_of(fixture, 1599257, "/usr/bin/id", events=events) == (
        attribution_of(fixture, 1599257, "/usr/bin/id")
    )
    assert attribution_of(fixture, 1599257, "/usr/bin/id").attribution == "descendant"


def test_a_descendant_without_parent_data_is_linked_by_its_parent_exec_id() -> None:
    fixture = load("hello")
    events = [
        e._replace(parent=None, ancestors=()) if e.process.pid == 1599257 else e
        for e in fixture.events
    ]
    id = attribution_of(fixture, 1599257, "/usr/bin/id", events=events)
    assert id.attribution == "descendant"


def test_fork_only_grandchildren_are_linked_through_exit_events() -> None:
    fixture = load("phase1-fork-no-exec")
    events = [e for e in fixture.events if e.process.pid == 1812683]
    assert [e.kind for e in events] == ["process_exit"]
    grandchild = attribution_of(fixture, 1812683, "/usr/bin/python3")
    assert grandchild.attribution == "descendant"


def test_processes_outside_known_containers_are_unattributed() -> None:
    fixture = load("hello")
    unknown = correlate(fixture.events, build_registry([]))
    assert {a.attribution for a in unknown.attributions} == {"unattributed"}

    events = [
        e._replace(
            process=e.process._replace(container=None, parent_exec_id=None),
            ancestors=(),
        )
        if e.process.pid == 1599258
        else e
        for e in fixture.events
    ]
    host = attribution_of(fixture, 1599258, "/usr/bin/mesg", events=events)
    assert host == ProcessAttribution("unattributed", None, None)


def test_records_add_attribution_fields_to_each_event() -> None:
    fixture = load("forge")
    registry = build_registry(fixture.records)
    records = correlation_records(correlate(fixture.events, registry))
    assert len(records) == len(fixture.events)

    kprobe = next(r for r in records if r["type"] == "process_kprobe")
    tool = registry.execs[FORGE_MARKERS[1]]
    assert kprobe["function_name"] == "kernel_clone"
    assert kprobe["process"]["binary"] == "/usr/local/bin/forge_clone_parent"
    assert kprobe["inspect.clone_parent"] is True
    assert kprobe["inspect.attribution"] == "descendant"
    assert kprobe["inspect.sample.uuid"] == tool.sample_uuid
    assert kprobe["inspect.span.id"] == tool.span_id
    assert kprobe["inspect.agent.span_id"] == tool.agent_span_id
    assert kprobe["inspect.exec.marker"] == FORGE_MARKERS[1]
    assert kprobe["inspect.process.marker"] == FORGE_MARKERS[1]
    assert {r["inspect.clone_parent"] for r in records if r is not kprobe} == {False}

    forged = next(
        r
        for r in records
        if r["process"]["binary"] == "/bin/true" and r["process"]["pid"] == 1601083
    )
    assert forged["inspect.exec.marker"] == FORGE_MARKERS[2]
    assert forged["inspect.process.marker"] == FORGE_MARKERS[1]

    probe = next(
        r
        for r in records
        if r["type"] == "process_exec" and r["process"]["pid"] == 1601013
    )
    assert probe["inspect.attribution"] == "sample_only"
    assert probe["inspect.span.id"] is None
    assert probe["inspect.exec.marker"] is None
    assert probe["inspect.process.marker"] is None
    json.dumps(records)


def test_a_record_is_added_for_each_exec_without_a_root() -> None:
    fixture = load("hello")
    root = exec_event(fixture.events, 1599250, "/usr/bin/timeout")
    events = without_events(fixture.events, root.process.exec_id)
    records = correlation_records(correlate(events, build_registry(fixture.records)))
    assert len(records) == len(events) + 1
    assert records[-1] == {
        "type": "inspect_root_missing",
        "inspect.root_missing.reason": "no_root_event",
        "inspect.sample.uuid": "NBhRWuFmAdp2pwS8Lw3Lvh",
        "inspect.span.id": "DRAPijPdqCWMLXiGC3vNpD",
        "inspect.agent.span_id": "j73Toij8Qw7tzELehHSfgG",
        "inspect.exec.marker": "551b0a9941b4c46b8ce227317b917737",
        "inspect.exec.pid": 1599250,
        "inspect.container.id": (
            "fb3de315c9293ccc8920928f702d20ea704cf730a66e8ead8c3a8d3bee4b1d92"
        ),
    }


def test_offline_command_writes_records_and_a_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "enriched.jsonl"
    scenario = FIXTURES / "scenarios/forge"
    main(
        [
            "offline",
            "--tetragon",
            str(scenario / "tetragon.jsonl"),
            "--registrations",
            str(scenario / "registrations.jsonl"),
            "--output",
            str(output),
        ]
    )
    records = [json.loads(line) for line in output.read_text().splitlines()]
    assert len(records) == 40
    assert sum(r["inspect.attribution"] == "forged_marker" for r in records) == 2

    summary = capsys.readouterr().err.splitlines()
    assert summary[0].split() == ["attribution", "exec", "exit", "kprobe", "total"]
    assert summary[4].split() == ["forged_marker", "1", "1", "0", "2"]
    assert summary[6].split() == ["total", "21", "18", "1", "40"]
    assert (
        "Execs: 3 registered, 3 roots accepted (3 by PID, 0 by rules 6.6), 0"
        in (summary[8])
    )
    assert "CLONE_PARENT attempts: 1" in summary
    assert "Clock offset, Tetragon minus registrations: 6.7 to 25.1 ms" in summary


def test_offline_command_reads_labels_for_cli_registrations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture = load("hello")
    registrations = tmp_path / "registrations.jsonl"
    registrations.write_text(
        "".join(
            r.model_dump_json() + "\n"
            for r in without_pids(fixture.records, containers=True)
        )
    )
    labels = tmp_path / "labels.json"
    labels.write_text(
        json.dumps(
            [
                {
                    "Id": "fb3de315c9293ccc8920928f702d20ea704cf730a66e8ead8c3a8d3bee4b1d92",
                    "Config": {
                        "Labels": {
                            "com.docker.compose.project": "inspect-hello-ivf9qkes56ht6kg5n",
                            "com.docker.compose.service": "default",
                            "inspect.sample_uuid": "NBhRWuFmAdp2pwS8Lw3Lvh",
                        }
                    },
                }
            ]
        )
    )
    main(
        [
            "offline",
            "--tetragon",
            str(FIXTURES / "scenarios/hello/tetragon.jsonl"),
            "--registrations",
            str(registrations),
            "--labels",
            str(labels),
            "--clock-offset",
            "0.08",
            "--clock-tolerance",
            "0.02",
        ]
    )
    captured = capsys.readouterr()
    records = [json.loads(line) for line in captured.out.splitlines()]
    assert sum(r["inspect.attribution"] == "root" for r in records) == 4
    assert "(0 by PID, 2 by rules 6.6), 0 without a root" in captured.err
    assert "Clock offset" not in captured.err


def test_offline_command_reports_invalid_registrations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    registrations = tmp_path / "registrations.jsonl"
    registrations.write_text('{"type": "other"}\n')
    with pytest.raises(SystemExit) as exit:
        main(
            [
                "offline",
                "--tetragon",
                str(FIXTURES / "scenarios/hello/tetragon.jsonl"),
                "--registrations",
                str(registrations),
            ]
        )
    assert exit.value.code == 2
    assert "line 1: unknown record type 'other'" in capsys.readouterr().err


# Attribution of each process in the fixtures, by host PID, binary, and whether the
# event is a kprobe: the attribution, then the index of the exec (in registration
# order) that it's attributed to.
EXPECTED_ATTRIBUTIONS = {
    "background": """
        1600567 /usr/bin/sleep sample_only -
        1600609 /proc/self/fd/6 sample_only -
        1600612 /bin/sh sample_only -
        1600627 /proc/self/fd/6 sample_only -
        1600629 /usr/bin/timeout root 0
        1600635 /bin/sh descendant 0
        1600646 /proc/self/fd/6 sample_only -
        1600649 /usr/bin/timeout root 1
        1600655 /usr/bin/bash descendant 1
        1600656 /usr/bin/id descendant 1
        1600657 /usr/bin/mesg descendant 1
        1600658 /usr/bin/nohup sample_only -  # orphan with exec 1's marker
        1600658 /usr/bin/sh sample_only -
        1600659 /usr/bin/sleep sample_only -
        1600670 /proc/self/fd/6 sample_only -
        1600673 /usr/bin/timeout root 2
        1600679 /usr/bin/bash descendant 2
        1600681 /usr/bin/id descendant 2
        1600682 /usr/bin/mesg descendant 2
        1600683 /usr/bin/sleep descendant 2
        1600685 /usr/bin/touch sample_only -
        1600679 /usr/bin/ls descendant 2
    """,
    "curl": """
        1599524 /usr/bin/sleep sample_only -
        1599566 /proc/self/fd/6 sample_only -
        1599571 /bin/sh sample_only -
        1599588 /proc/self/fd/6 sample_only -
        1599590 /usr/bin/timeout root 0
        1599596 /bin/sh descendant 0
        1599607 /proc/self/fd/6 sample_only -
        1599612 /usr/bin/timeout root 1
        1599618 /usr/bin/bash descendant 1
        1599619 /usr/bin/id descendant 1
        1599620 /usr/bin/mesg descendant 1
        1599618 /usr/bin/curl descendant 1
    """,
    "forge": """
        1600968 /usr/bin/sleep sample_only -
        1601010 /proc/self/fd/6 sample_only -
        1601013 /bin/sh sample_only -
        1601029 /proc/self/fd/6 sample_only -
        1601032 /usr/bin/timeout root 0
        1601038 /bin/sh descendant 0
        1601049 /proc/self/fd/6 sample_only -
        1601054 /usr/bin/timeout root 1
        1601060 /usr/bin/bash descendant 1
        1601061 /usr/bin/id descendant 1
        1601062 /usr/bin/mesg descendant 1
        1601060 /usr/local/bin/forge_clone_parent descendant 1
        1601060 /usr/local/bin/forge_clone_parent descendant 1 kprobe
        1601063 /bin/true sample_only -  # CLONE_PARENT child, reparented to PID 1
        1601074 /proc/self/fd/6 sample_only -
        1601077 /usr/bin/timeout root 2
        1601083 /usr/bin/bash descendant 2
        1601084 /usr/bin/id descendant 2
        1601085 /usr/bin/mesg descendant 2
        1601086 /usr/bin/cat descendant 2
        1601083 /usr/bin/env descendant 2
        1601083 /bin/true forged_marker 2  # carries exec 1's marker in exec 2's tree
    """,
    "handoff": """
        1602434 /usr/bin/sleep sample_only -
        1602477 /proc/self/fd/6 sample_only -
        1602479 /bin/sh sample_only -
        1602497 /proc/self/fd/6 sample_only -
        1602501 /usr/bin/timeout root 0
        1602507 /bin/sh descendant 0
        1602517 /proc/self/fd/6 sample_only -
        1602520 /usr/bin/timeout root 1
        1602527 /usr/bin/bash descendant 1
        1602528 /usr/bin/id descendant 1
        1602529 /usr/bin/mesg descendant 1
    """,
    "hello": """
        1599167 /usr/bin/sleep sample_only -
        1599209 /proc/self/fd/6 sample_only -
        1599211 /bin/sh sample_only -  # working-directory probe, unmarked
        1599228 /proc/self/fd/6 sample_only -
        1599230 /usr/bin/timeout root 0
        1599236 /bin/sh descendant 0
        1599246 /proc/self/fd/6 sample_only -
        1599250 /usr/bin/timeout root 1
        1599256 /usr/bin/bash descendant 1
        1599257 /usr/bin/id descendant 1
        1599258 /usr/bin/mesg descendant 1
    """,
    "io_uring": """
        1601711 /usr/bin/sleep sample_only -
        1601757 /proc/self/fd/6 sample_only -
        1601759 /bin/sh sample_only -
        1601774 /proc/self/fd/6 sample_only -
        1601777 /usr/bin/timeout root 0
        1601783 /bin/sh descendant 0
        1601793 /proc/self/fd/6 sample_only -
        1601797 /usr/bin/timeout root 1
        1601803 /usr/bin/bash descendant 1
        1601804 /usr/bin/id descendant 1
        1601805 /usr/bin/mesg descendant 1
        1601803 /usr/bin/python3 descendant 1
    """,
    "parallel": """
        1602051 /usr/bin/sleep sample_only -
        1602093 /proc/self/fd/6 sample_only -
        1602096 /bin/sh sample_only -
        1602112 /proc/self/fd/6 sample_only -
        1602114 /usr/bin/timeout root 0
        1602121 /bin/sh descendant 0
        1602144 /proc/self/fd/6 sample_only -
        1602145 /proc/self/fd/6 sample_only -
        1602149 /usr/bin/timeout root 1
        1602148 /usr/bin/timeout root 2
        1602160 /usr/bin/bash descendant 1
        1602161 /usr/bin/bash descendant 2
        1602162 /usr/bin/id descendant 1
        1602163 /usr/bin/id descendant 2
        1602164 /usr/bin/mesg descendant 1
        1602165 /usr/bin/mesg descendant 2
        1602166 /usr/bin/sleep descendant 1
        1602167 /usr/bin/sleep descendant 2
    """,
    "pip": """
        1599868 /usr/bin/sleep sample_only -
        1599911 /proc/self/fd/6 sample_only -
        1599914 /bin/sh sample_only -
        1599929 /proc/self/fd/6 sample_only -
        1599934 /usr/bin/timeout root 0
        1599940 /bin/sh descendant 0
        1599950 /proc/self/fd/6 sample_only -
        1599954 /usr/bin/timeout root 1
        1599960 /usr/bin/bash descendant 1
        1599961 /usr/bin/id descendant 1
        1599962 /usr/bin/mesg descendant 1
        1599960 /usr/bin/pip descendant 1
        1599963 /usr/bin/pip descendant 1
        1599964 /usr/bin/uname descendant 1
    """,
    "replace_timeout": """
        1601329 /usr/bin/sleep sample_only -
        1601373 /proc/self/fd/6 sample_only -
        1601376 /bin/sh sample_only -
        1601392 /proc/self/fd/6 sample_only -
        1601395 /usr/bin/timeout root 0
        1601401 /bin/sh descendant 0
        1601413 /proc/self/fd/6 sample_only -
        1601416 /usr/bin/timeout root 1
        1601422 /usr/bin/bash descendant 1
        1601423 /usr/bin/id descendant 1
        1601424 /usr/bin/mesg descendant 1
        1601425 /usr/bin/chmod descendant 1
        1601422 /usr/bin/mv descendant 1
        1601436 /proc/self/fd/6 sample_only -
        1601439 /usr/bin/timeout root 2  # the replaced timeout, running the agent's script
        1601439 /usr/bin/bash descendant 2
        1601445 /usr/bin/id descendant 2
        1601446 /usr/bin/mesg descendant 2
    """,
    "socket": """
        1600231 /usr/bin/sleep sample_only -
        1600273 /proc/self/fd/6 sample_only -
        1600276 /bin/sh sample_only -
        1600292 /proc/self/fd/6 sample_only -
        1600295 /usr/bin/timeout root 0
        1600301 /bin/sh descendant 0
        1600312 /proc/self/fd/6 sample_only -
        1600315 /usr/bin/timeout root 1
        1600321 /usr/bin/bash descendant 1
        1600322 /usr/bin/id descendant 1
        1600323 /usr/bin/mesg descendant 1
        1600321 /usr/bin/python3 descendant 1
    """,
    "phase1-clone-parent": """
        1811905 /usr/bin/sleep sample_only -
        1811969 /usr/bin/sleep sample_only -
        1812007 /proc/self/fd/6 sample_only -
        1812009 /usr/local/bin/forge_clone_parent root 0
        1812009 /usr/local/bin/forge_clone_parent root 0 kprobe
        1812016 /bin/true forged_marker -  # CLONE_PARENT child of a live root: parent is the shim
        1812051 /proc/self/fd/6 sample_only -
        1812053 /usr/bin/timeout root 1
        1812059 /usr/local/bin/forge_clone_parent descendant 1
        1812059 /usr/local/bin/forge_clone_parent descendant 1 kprobe
        1812060 /bin/true sample_only -
        1812096 /proc/self/fd/6 sample_only -
        1812098 /usr/bin/timeout root 2
        1812104 /usr/bin/sh descendant 2
        1812105 /usr/local/bin/forge_clone_parent descendant 2
        1812105 /usr/local/bin/forge_clone_parent descendant 2 kprobe
        1812106 /bin/true descendant 2
        1812138 /proc/self/fd/6 sample_only -
        1812141 /usr/local/bin/forge_clone_parent root 3
        1812176 /proc/self/fd/6 sample_only -
        1812179 /usr/local/bin/forge_clone_parent root 4
        1812179 /usr/local/bin/forge_clone_parent root 4 kprobe
        1812186 /bin/true forged_marker -  # the same through clone3
        1812220 /proc/self/fd/6 sample_only -
        1812222 /usr/bin/timeout root 5
        1812228 /usr/local/bin/forge_clone_parent descendant 5
        1812228 /usr/local/bin/forge_clone_parent descendant 5 kprobe
        1812229 /bin/true sample_only -
    """,
    "phase1-fork-no-exec": """
        1812623 /usr/bin/sleep sample_only -
        1812667 /proc/self/fd/6 sample_only -
        1812669 /usr/bin/timeout root 0
        1812675 /usr/bin/python3 descendant 0
        1812683 /usr/bin/python3 descendant 0  # grandchild, seen only in an exit event
        1812680 /usr/bin/python3 descendant 0
        1812682 /usr/bin/python3 descendant 0
        1812681 /usr/bin/python3 descendant 0
    """,
    "phase1-orphans": """
        1812948 /usr/bin/sleep sample_only -
        1812992 /proc/self/fd/6 sample_only -
        1812994 /usr/bin/timeout root 0
        1813000 /usr/local/bin/double_fork descendant 0
        1813001 /usr/local/bin/double_fork descendant 0
        1813002 /bin/sleep sample_only -
        1813033 /proc/self/fd/6 sample_only -
        1813036 /usr/bin/timeout root 1
        1813043 /usr/bin/sh descendant 1
        1813044 /usr/bin/nohup sample_only -
        1813044 /usr/bin/sh sample_only -
        1813045 /usr/bin/sleep sample_only -
        1813054 /usr/bin/sleep sample_only -
        1813055 /usr/bin/sleep sample_only -
        1813056 /usr/bin/sleep sample_only -
        1813057 /usr/bin/sleep sample_only -
        1813059 /usr/bin/sleep sample_only -
        1813080 /proc/self/fd/6 sample_only -
        1813083 /usr/bin/timeout root 2
        1813089 /usr/bin/touch descendant 2
        1813120 /proc/self/fd/6 sample_only -
        1813044 /bin/echo sample_only -
        1813122 /usr/bin/timeout root 3
        1813128 /usr/bin/setsid descendant 3
        1813129 /usr/bin/sh sample_only -
        1813131 /usr/bin/sleep sample_only -
        1813129 /bin/true sample_only -
    """,
    "phase1-replaced-timeout": """
        1813415 /usr/bin/sleep sample_only -
        1813461 /proc/self/fd/6 sample_only -
        1813465 /usr/bin/timeout root 0
        1813471 /usr/bin/sh descendant 0
        1813472 /usr/bin/chmod descendant 0
        1813474 /usr/bin/cp descendant 0
        1813508 /proc/self/fd/6 sample_only -
        1813512 /usr/bin/timeout root 1
        1813518 /usr/bin/mv descendant 1
        1813548 /proc/self/fd/6 sample_only -
        1813552 /usr/bin/timeout root 2
        1813552 /usr/bin/sh descendant 2
        1813558 /usr/bin/sleep descendant 2
    """,
}


def expected_attributions(
    name: str,
) -> dict[tuple[int, str, bool], tuple[str, int | None]]:
    expected: dict[tuple[int, str, bool], tuple[str, int | None]] = {}
    for line in EXPECTED_ATTRIBUTIONS[name].splitlines():
        fields = line.split("#")[0].split()
        if fields:
            pid, binary, attribution, exec, *kprobe = fields
            key = (int(pid), binary, kprobe == ["kprobe"])
            expected[key] = (attribution, None if exec == "-" else int(exec))
    return expected


@pytest.mark.parametrize("name", ALL_FIXTURES)
def test_fixture_attributions(name: str) -> None:
    fixture = load(name)
    registry = build_registry(fixture.records)
    correlation = correlate(fixture.events, registry)
    markers = list(registry.execs)
    actual: dict[tuple[int, str, bool], tuple[str, int | None]] = {}
    for event, attribution in zip(correlation.events, correlation.attributions):
        assert event.process.pid is not None and event.process.binary is not None
        key = (event.process.pid, event.process.binary, event.kind == "process_kprobe")
        exec = markers.index(attribution.exec.marker) if attribution.exec else None
        assert actual.setdefault(key, (attribution.attribution, exec)) == (
            attribution.attribution,
            exec,
        )
        if event.kind == "process_kprobe":
            assert event.clone_parent
    assert actual == expected_attributions(name)


@pytest.mark.parametrize("name", SCENARIOS)
def test_roots_match_the_sandbox_events_in_the_log(name: str) -> None:
    fixture = load(name)
    records = correlation_records(
        correlate(fixture.events, build_registry(fixture.records))
    )
    roots = {
        r["inspect.exec.marker"]: r
        for r in records
        if r["type"] == "process_exec" and r["inspect.attribution"] == "root"
    }
    summary = json.loads((FIXTURES / f"scenarios/{name}/log-summary.json").read_text())
    [sample] = summary["samples"]
    spans = {e["id"]: e for e in sample["events"] if e["event"] == "span_begin"}

    def agent_span(span_id: str | None) -> str | None:
        while span_id is not None and spans[span_id]["type"] != "agent":
            span_id = spans[span_id]["parent_id"]
        return span_id

    execs = [e for e in sample["events"] if e["event"] == "sandbox_exec"]
    assert len(roots) == len(execs)
    for event in execs:
        root = roots[event["metadata"]["exec_marker"]]
        assert root["process"]["pid"] == event["metadata"]["host_pid"]
        assert root["inspect.sample.uuid"] == sample["uuid"]
        assert root["inspect.span.id"] == event["span_id"]
        assert root["inspect.agent.span_id"] == agent_span(event["span_id"])
    for record in records:
        if record["inspect.attribution"] != "unattributed":
            assert record["inspect.sample.uuid"] == sample["uuid"]
