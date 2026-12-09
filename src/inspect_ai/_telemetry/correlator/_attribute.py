"""Attribution of Tetragon process events to registered execs and samples.

Section numbers refer to the agent telemetry research notes.
"""

import re
from typing import Iterable, Literal, NamedTuple, Sequence

from ._registry import ExecInfo, Registry, find_container
from ._tetragon import Event, Process

DEFAULT_CLOCK_TOLERANCE = 1_000_000_000
"""Nanoseconds allowed around an exec's registered window (6.6 rule 4). The VM's clock
was measured 7–200 ms ahead of macOS's."""

RootMissingReason = Literal["no_root_event", "container_unknown", "no_candidate"]
"""Why no root was accepted for an exec:

- `no_root_event`: the PID is known, and no exec event has it, the marker, the
  container and a parent outside the container (6.7).
- `container_unknown`: no PID, and no container to apply 6.6 rule 2 to.
- `no_candidate`: no PID, and no exec event passes 6.6 rules 1–4.
"""


class RootMissing(NamedTuple):
    exec: ExecInfo
    reason: RootMissingReason


class Roots(NamedTuple):
    accepted: dict[str, Event]
    """Accepted root exec events by marker."""
    by_pid: set[str]
    """Markers whose root was accepted by PID (6.7) rather than by 6.6 rules 1–5."""
    missing: list[RootMissing]


def accept_roots(
    events: Iterable[Event],
    registry: Registry,
    *,
    clock_offset: int = 0,
    clock_tolerance: int = DEFAULT_CLOCK_TOLERANCE,
) -> Roots:
    """Choose the root process of each registered exec.

    With a known host PID (Engine API path), the root is the earliest exec event
    with that PID and the exec's marker, in its container, whose parent is outside
    the container (6.7). Without one (CLI path), it's the earliest exec event, by
    `start_time`, that satisfies 6.6 rules 1–4. A forger can copy a marker and get
    a container runtime as its parent, but can't get the PID, so with a PID a
    missing root event leaves the exec without a root.

    Args:
        events: Tetragon events.
        registry: Registered execs.
        clock_offset: Nanoseconds to add to registration times to get Tetragon's clock.
        clock_tolerance: Nanoseconds allowed around the registered window.
    """
    by_marker: dict[str, list[Event]] = {}
    for event in events:
        if event.kind == "process_exec" and event.process.marker is not None:
            by_marker.setdefault(event.process.marker, []).append(event)

    accepted: dict[str, Event] = {}
    by_pid: set[str] = set()
    missing: list[RootMissing] = []
    for marker, info in registry.execs.items():
        execs = sorted(by_marker.get(marker, []), key=_start_order)
        if info.pid is not None:
            root = next((e for e in execs if _matches_pid(e, info)), None)
            reason: RootMissingReason = "no_root_event"
        elif info.container_id is None:
            root = None
            reason = "container_unknown"
        else:
            low = info.registered + clock_offset - clock_tolerance
            high = (
                info.finished + clock_offset + clock_tolerance
                if info.finished is not None
                else None
            )
            root = next(
                (e for e in execs if _passes_rules_1_to_4(e, info, low, high)), None
            )
            reason = "no_candidate"
        if root is None:
            missing.append(RootMissing(info, reason))
        else:
            accepted[marker] = root
            if info.pid is not None:
                by_pid.add(marker)
    return Roots(accepted, by_pid, missing)


Attribution = Literal[
    "root", "descendant", "sample_only", "forged_marker", "unattributed"
]
"""How an event's process is attributed:

- `root`: the accepted root of a registered exec.
- `descendant`: linked to a root through `parent_exec_id`.
- `sample_only`: in a known container with no linked root, such as an orphan
  reparented to the container's PID 1, an unmarked exec, or the container's init.
  A marker it carries is only a hint.
- `forged_marker`: carries a registered exec's marker without being its root or
  a descendant of it. Either it's a descendant of another exec's root, or it looks
  like a root (a parent outside the container, or another container) when that
  exec's real root is known or has a known PID.
- `unattributed`: not in a known container.
"""


class ProcessAttribution(NamedTuple):
    attribution: Attribution
    sample_uuid: str | None
    exec: ExecInfo | None
    """The exec whose root the process is, or descends from."""


def attribute(
    events: Sequence[Event], registry: Registry, roots: Roots
) -> list[ProcessAttribution]:
    """Attribute each event's process, by lineage from accepted roots (6.10).

    Lineage follows `parent_exec_id`, never PIDs. The links come from all
    processes in the events, including parents, ancestors and exit events of
    processes that forked without `execve`, so a dropped event in the middle
    of a chain doesn't break it.

    Args:
        events: Tetragon events.
        registry: Registered execs and known containers.
        roots: Roots accepted by `accept_roots()`.

    Returns:
        One attribution per event, in the same order.
    """
    root_markers = {e.process.exec_id: m for m, e in roots.accepted.items()}
    parents: dict[str, str] = {}
    for event in events:
        for process in (event.process, event.parent, *event.ancestors):
            if process is not None and process.parent_exec_id is not None:
                parents.setdefault(process.exec_id, process.parent_exec_id)

    def lineage_root(exec_id: str) -> str | None:
        seen: set[str] = set()
        current = parents.get(exec_id)
        while current is not None and current not in seen:
            marker = root_markers.get(current)
            if marker is not None:
                return marker
            seen.add(current)
            current = parents.get(current)
        return None

    def claims_root(event: Event, claimed: ExecInfo) -> bool:
        # A real root can only be told apart when it was found or its PID is known.
        if claimed.marker not in roots.accepted and claimed.pid is None:
            return False
        return parent_outside_container(event) or (
            claimed.container_id is not None
            and not in_container(event.process, claimed.container_id)
        )

    def classify(event: Event) -> ProcessAttribution:
        process = event.process
        claimed = registry.execs.get(process.marker) if process.marker else None
        marker = root_markers.get(process.exec_id) or lineage_root(process.exec_id)
        if marker is not None:
            info = registry.execs[marker]
            if process.exec_id in root_markers:
                kind: Attribution = "root"
            elif claimed is not None and claimed.marker != marker:
                kind = "forged_marker"
            else:
                kind = "descendant"
            return ProcessAttribution(kind, info.sample_uuid, info)
        container = find_container(registry, process.container)
        if container is None:
            return ProcessAttribution("unattributed", None, None)
        if claimed is not None and claims_root(event, claimed):
            return ProcessAttribution("forged_marker", container.sample_uuid, None)
        return ProcessAttribution("sample_only", container.sample_uuid, None)

    # Classify each process once, from its exec event when there is one.
    by_exec_id: dict[str, Event] = {}
    for event in events:
        known = by_exec_id.get(event.process.exec_id)
        if known is None or (
            known.kind != "process_exec" and event.kind == "process_exec"
        ):
            by_exec_id[event.process.exec_id] = event
    attributions = {id: classify(event) for id, event in by_exec_id.items()}
    return [attributions[event.process.exec_id] for event in events]


class Correlation(NamedTuple):
    events: list[Event]
    attributions: list[ProcessAttribution]
    """One per event."""
    roots: Roots


def correlate(
    events: Sequence[Event],
    registry: Registry,
    *,
    clock_offset: int = 0,
    clock_tolerance: int = DEFAULT_CLOCK_TOLERANCE,
) -> Correlation:
    """Accept roots and attribute all events.

    Args:
        events: Tetragon events.
        registry: Registered execs and known containers.
        clock_offset: Nanoseconds to add to registration times to get Tetragon's clock.
        clock_tolerance: Nanoseconds allowed around the registered window.
    """
    roots = accept_roots(
        events, registry, clock_offset=clock_offset, clock_tolerance=clock_tolerance
    )
    return Correlation(list(events), attribute(events, registry, roots), roots)


def parent_outside_container(event: Event) -> bool:
    """Whether the event's parent is known and outside any container (6.6 rule 3)."""
    return (
        event.parent is not None
        and event.parent.container is None
        and event.parent.binary is not None
    )


def in_container(process: Process, container_id: str | None) -> bool:
    """Whether a process is in a container, matching Tetragon's truncated ID as a prefix."""
    return (
        container_id is not None
        and process.container is not None
        and container_id.startswith(process.container)
    )


def _matches_pid(event: Event, info: ExecInfo) -> bool:
    # The parent check excludes later execs in the same PID; the PID itself rules out forgeries.
    return (
        event.process.pid == info.pid
        and (
            info.container_id is None or in_container(event.process, info.container_id)
        )
        and parent_outside_container(event)
    )


def _passes_rules_1_to_4(
    event: Event, info: ExecInfo, low: int, high: int | None
) -> bool:
    start = event.process.start_time
    return (
        in_container(event.process, info.container_id)
        and parent_outside_container(event)
        and event.parent is not None
        and _is_runtime(event.parent.binary)
        and start is not None
        and start >= low
        and (high is None or start <= high)
    )


# runc, containerd's shim, and runc's copy of itself, which runs as /proc/self/fd/<n>.
_RUNTIME_BINARY = re.compile(r"(.*/)?(runc|containerd-shim[^/]*)|/proc/self/fd/\d+")


def _is_runtime(binary: str | None) -> bool:
    return binary is not None and _RUNTIME_BINARY.fullmatch(binary) is not None


def _start_order(event: Event) -> tuple[bool, int]:
    start = event.process.start_time
    return (start is None, start or 0)
