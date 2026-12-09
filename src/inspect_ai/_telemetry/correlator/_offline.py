"""Offline correlation of a Tetragon export with an exec registrations file."""

import json
from collections import Counter
from typing import NamedTuple, TextIO, get_args

from inspect_ai._util.file import file

from ._attribute import (
    DEFAULT_CLOCK_TOLERANCE,
    Attribution,
    Correlation,
    correlate,
)
from ._records import correlation_records
from ._registry import (
    Registry,
    build_registry,
    read_container_labels,
    read_registrations,
)
from ._tetragon import EVENT_KINDS, parse_events

ATTRIBUTIONS: tuple[Attribution, ...] = get_args(Attribution)


class OffsetBounds(NamedTuple):
    """Bounds on Tetragon's clock minus the registrations' clock, in nanoseconds."""

    low: int
    high: int


def run_offline(
    *,
    tetragon: str,
    registrations: str,
    labels: str | None,
    output: TextIO,
    summary: TextIO,
    clock_offset: int = 0,
    clock_tolerance: int = DEFAULT_CLOCK_TOLERANCE,
) -> Correlation:
    """Write enriched records as JSON lines, and a summary table.

    Args:
        tetragon: Tetragon's JSON export.
        registrations: Exec registrations JSONL.
        labels: `docker inspect` output for the sample containers, if any.
        output: Where the records go.
        summary: Where the summary goes.
        clock_offset: Nanoseconds to add to registration times to get Tetragon's clock.
        clock_tolerance: Nanoseconds allowed around an exec's registered window.

    Raises:
        ValueError: The registrations or labels are invalid.
    """
    with file(tetragon, "r") as f:
        parsed = parse_events(f)
    with file(registrations, "r") as f:
        records = read_registrations(f)
    container_labels = []
    if labels is not None:
        with file(labels, "r") as f:
            container_labels = read_container_labels(f.read())
    registry = build_registry(records, container_labels)
    correlation = correlate(
        parsed.events,
        registry,
        clock_offset=clock_offset,
        clock_tolerance=clock_tolerance,
    )
    for record in correlation_records(correlation):
        output.write(json.dumps(record) + "\n")
    summary.write(summary_text(correlation, registry, parsed.skipped))
    return correlation


def clock_offset_bounds(
    correlation: Correlation, registry: Registry
) -> OffsetBounds | None:
    """Bound the clock offset using roots accepted by PID, which don't depend on clocks.

    A root starts between its exec's registration and finish, so the offset is
    at least `start - finished` and at most `start - registered` for each root.
    `low > high` means the offset changed during the run.
    """
    lows: list[int] = []
    highs: list[int] = []
    for marker in correlation.roots.by_pid:
        info = registry.execs[marker]
        start = correlation.roots.accepted[marker].process.start_time
        if start is None or info.finished is None:
            continue
        lows.append(start - info.finished)
        highs.append(start - info.registered)
    if not lows:
        return None
    return OffsetBounds(max(lows), min(highs))


def summary_text(
    correlation: Correlation, registry: Registry, skipped: Counter[str]
) -> str:
    """Return a table of attributions by event type, and notes on the execs."""
    counts: Counter[tuple[str, str]] = Counter(
        (a.attribution, e.kind)
        for e, a in zip(correlation.events, correlation.attributions, strict=True)
    )
    columns = [kind.removeprefix("process_") for kind in EVENT_KINDS]
    lines = [f"{'attribution':<14}" + "".join(f"{c:>8}" for c in columns + ["total"])]
    for attribution in ATTRIBUTIONS:
        row = [counts[(attribution, kind)] for kind in EVENT_KINDS]
        lines.append(
            f"{attribution:<14}" + "".join(f"{n:>8}" for n in row + [sum(row)])
        )
    totals = [sum(counts[(a, kind)] for a in ATTRIBUTIONS) for kind in EVENT_KINDS]
    lines.append(f"{'total':<14}" + "".join(f"{n:>8}" for n in totals + [sum(totals)]))

    roots = correlation.roots
    lines.append("")
    lines.append(
        f"Execs: {len(registry.execs)} registered, {len(roots.accepted)} roots accepted "
        f"({len(roots.by_pid)} by PID, {len(roots.accepted) - len(roots.by_pid)} by "
        f"rules 6.6), {len(roots.missing)} without a root"
    )
    for missing in roots.missing:
        lines.append(f"  no root: {missing.exec.marker} ({missing.reason})")
    clone_parent = sum(e.clone_parent for e in correlation.events)
    lines.append(f"CLONE_PARENT attempts: {clone_parent}")
    bounds = clock_offset_bounds(correlation, registry)
    if bounds is not None:
        note = " (inconsistent: the offset changed)" if bounds.low > bounds.high else ""
        lines.append(
            "Clock offset, Tetragon minus registrations: "
            f"{bounds.low / 1e6:.1f} to {bounds.high / 1e6:.1f} ms{note}"
        )
    if registry.finished_without_registration:
        lines.append(
            "exec_finished records without a registration: "
            f"{registry.finished_without_registration}"
        )
    if skipped:
        lines.append(
            "Skipped lines: "
            + ", ".join(f"{reason} {n}" for reason, n in sorted(skipped.items()))
        )
    return "\n".join(lines) + "\n"
