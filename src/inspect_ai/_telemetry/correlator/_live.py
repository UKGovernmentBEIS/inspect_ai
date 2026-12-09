"""Live attribution of Tetragon events while samples run.

`LiveCorrelator` keeps each sample's events and registrations and runs the
offline attribution (`correlate()`) over them again whenever something
changes, so both modes apply the same rules. What differs is when records are
emitted:

- An event whose process is linked to a registered exec (`root`, `descendant`,
  `forged_marker`) is emitted as soon as it's attributed.
- Other events wait in a holding area for `hold` seconds, since a link can
  arrive later: a parent's exec event after its child's, or an exec's PID after
  its root's event. They're then emitted as they stand (`sample_only`), or
  dropped if their container is still unknown.
- If a later link changes an emitted event's attribution, a correction record
  is emitted.
- A process span is emitted once the process has exited, or been replaced by
  `execve`, and its exec event has been emitted.
- An exec's root is declared missing when the exec has finished, its PID is
  known, and no root event has arrived `root_grace` seconds later.
- A sample's state is kept until `sample_grace` seconds after Inspect reports
  its end, or `max_sample_age` seconds after it was first seen.
"""

import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, NamedTuple, Protocol

from .._registrations import ExecFinished, ExecRegistration, ExecStarted
from ._attribute import ProcessAttribution, RootMissing, correlate
from ._records import event_record, root_missing_record
from ._registry import Container, ExecInfo, Registry, exec_info
from ._tetragon import Event, Process

DEFAULT_HOLD = 5.0
DEFAULT_ROOT_GRACE = 3.0
DEFAULT_SAMPLE_GRACE = 10.0
DEFAULT_MAX_SAMPLE_AGE = 24 * 3600.0

LINKED = ("root", "descendant", "forged_marker")
"""Attributions that tie a process to a registered exec."""


class EventOutput(NamedTuple):
    """An enriched event record, or a correction of one emitted earlier."""

    record: dict[str, Any]
    """As written by the offline command, plus correction fields when correcting."""
    event: Event
    attribution: ProcessAttribution
    corrects: ProcessAttribution | None
    """The attribution emitted earlier, when this is a correction."""


class ProcessSpan(NamedTuple):
    """An attributed process, from its start until it exited or was replaced."""

    sample_uuid: str
    process: Process
    attribution: ProcessAttribution
    start: int
    """Nanoseconds since the epoch, by Tetragon's clock."""
    end: int
    ended_by: Literal["exit", "execve", "sample_end"]
    exec_event: Event | None
    """`None` for a process that forked without `execve`, known from its exit."""
    exit_event: Event | None
    clone_parent: bool
    """Whether the process called `clone` with `CLONE_PARENT`."""


class RootMissingOutput(NamedTuple):
    record: dict[str, Any]
    missing: RootMissing


class RecordSink(Protocol):
    """Receives the live correlator's output."""

    def event(self, output: EventOutput) -> None: ...

    def process_span(self, span: ProcessSpan) -> None: ...

    def root_missing(self, output: RootMissingOutput) -> None: ...

    def close(self) -> None:
        """Called once, when the correlator closes."""
        ...


@dataclass
class _ExecRecords:
    registration: ExecRegistration
    started: ExecStarted | None = None
    finished: ExecFinished | None = None
    finished_at: float | None = None
    """When `exec_finished` arrived, by the correlator's clock."""

    def info(self) -> ExecInfo:
        return exec_info(self.registration, self.started, self.finished)


@dataclass
class _Sample:
    uuid: str
    created_at: float
    ended_at: float | None = None
    markers: set[str] = field(default_factory=set)
    containers: set[str] = field(default_factory=set)
    events: list[Event] = field(default_factory=list)
    arrivals: list[float] = field(default_factory=list)
    emitted: dict[int, ProcessAttribution] = field(default_factory=dict)
    """Attributions emitted so far, by index in `events`."""
    spans_done: set[str] = field(default_factory=set)
    """Exec IDs whose process span has been emitted."""
    missing_reported: set[str] = field(default_factory=set)
    dirty: bool = False
    wake_at: float | None = None
    """When held events or a missing root next need a look."""


class LiveCorrelator:
    """Attributes Tetragon events to samples and tool calls as they arrive."""

    def __init__(
        self,
        sink: RecordSink,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock_ns: Callable[[], int] = time.time_ns,
        hold: float = DEFAULT_HOLD,
        root_grace: float = DEFAULT_ROOT_GRACE,
        sample_grace: float = DEFAULT_SAMPLE_GRACE,
        max_sample_age: float = DEFAULT_MAX_SAMPLE_AGE,
    ) -> None:
        """Create a correlator.

        Args:
            sink: Receives records, spans and missing roots.
            clock: Seconds, for the holding area and grace periods.
            wall_clock_ns: Nanoseconds since the epoch, to end spans of processes
                still running when their sample's state is discarded.
            hold: Seconds an event without a link waits for one.
            root_grace: Seconds after an exec finishes before its root is
                declared missing.
            sample_grace: Seconds after a sample ends before its state is discarded.
            max_sample_age: Seconds after a sample is first seen before its state
                is discarded, whether or not it has ended.
        """
        self._sink = sink
        self._clock = clock
        self._wall_clock_ns = wall_clock_ns
        self._hold = hold
        self._root_grace = root_grace
        self._sample_grace = sample_grace
        self._max_sample_age = max_sample_age
        self._execs: dict[str, _ExecRecords] = {}
        self._samples: dict[str, _Sample] = {}
        self._containers: dict[str, str] = {}
        """Sample UUID by full container ID."""
        self._prefixes: dict[str, str | None] = {}
        """Full container ID by Tetragon's truncated ID; `None` when ambiguous."""
        self._pending: list[tuple[float, Event]] = []
        """Events in containers not yet known, with their arrival times."""
        self.counts: Counter[str] = Counter()

    # Input from Inspect.

    def register(self, record: ExecRegistration) -> None:
        if record.sample_uuid is None:
            self.counts["registrations_outside_samples"] += 1
            return
        self._execs[record.marker] = _ExecRecords(record)
        sample = self._sample(record.sample_uuid)
        sample.markers.add(record.marker)
        sample.dirty = True

    def exec_started(self, record: ExecStarted) -> None:
        known = self._execs.get(record.marker)
        if known is None:
            self.counts["unregistered_execs"] += 1
            return
        known.started = record
        self._add_container(record.container_id, known.registration.sample_uuid)
        self._mark_dirty(known)

    def exec_finished(self, record: ExecFinished) -> None:
        known = self._execs.get(record.marker)
        if known is None:
            self.counts["unregistered_execs"] += 1
            return
        known.finished = record
        known.finished_at = self._clock()
        if record.container_id is not None:
            self._add_container(record.container_id, known.registration.sample_uuid)
        self._mark_dirty(known)

    def container(self, container_id: str, sample_uuid: str) -> None:
        self._add_container(container_id, sample_uuid)

    def sample_started(self, sample_uuid: str) -> None:
        self._sample(sample_uuid)

    def sample_ended(self, sample_uuid: str) -> None:
        sample = self._samples.get(sample_uuid)
        if sample is not None and sample.ended_at is None:
            sample.ended_at = self._clock()

    # Input from Tetragon.

    def event(self, event: Event) -> None:
        """Add a Tetragon event. Events outside any container are dropped."""
        self.counts["events"] += 1
        prefix = event.process.container
        if prefix is None:
            self.counts["host_events"] += 1
            return
        sample = self._sample_for(prefix)
        if sample is None:
            self._pending.append((self._clock(), event))
        else:
            self._add_event(sample, event)

    # Output.

    def tick(self) -> None:
        """Emit what is ready, and discard expired state. Call regularly."""
        now = self._clock()
        expired = [e for t, e in self._pending if now - t >= self._hold]
        if expired:
            self.counts["unknown_container_events"] += len(expired)
            self._pending = [(t, e) for t, e in self._pending if now - t < self._hold]
        for sample in list(self._samples.values()):
            finish = (
                sample.ended_at is not None
                and now - sample.ended_at >= self._sample_grace
            ) or now - sample.created_at >= self._max_sample_age
            if (
                finish
                or sample.dirty
                or (sample.wake_at is not None and now >= sample.wake_at)
            ):
                self._process(sample, now, finish)
            if finish:
                if sample.ended_at is None:
                    self.counts["samples_expired"] += 1
                self._discard(sample)

    def close(self) -> None:
        """Emit everything held and discard all state, as at the end of a run."""
        now = self._clock()
        for sample in list(self._samples.values()):
            self._process(sample, now, finish=True)
            self._discard(sample)
        self.counts["unknown_container_events"] += len(self._pending)
        self._pending = []
        self._sink.close()

    @property
    def held_events(self) -> int:
        """Events waiting for a link or a container."""
        held = sum(len(s.events) - len(s.emitted) for s in self._samples.values())
        return held + len(self._pending)

    # Internals.

    def _sample(self, sample_uuid: str) -> _Sample:
        sample = self._samples.get(sample_uuid)
        if sample is None:
            sample = _Sample(sample_uuid, created_at=self._clock())
            self._samples[sample_uuid] = sample
        return sample

    def _mark_dirty(self, known: _ExecRecords) -> None:
        sample_uuid = known.registration.sample_uuid
        if sample_uuid is not None and sample_uuid in self._samples:
            self._samples[sample_uuid].dirty = True

    def _add_container(self, container_id: str, sample_uuid: str | None) -> None:
        if sample_uuid is None or self._containers.get(container_id) == sample_uuid:
            return
        self._containers[container_id] = sample_uuid
        self._prefixes.clear()
        sample = self._sample(sample_uuid)
        sample.containers.add(container_id)
        adopted = [
            e
            for _, e in self._pending
            if e.process.container is not None
            and container_id.startswith(e.process.container)
        ]
        if adopted:
            self._pending = [
                (t, e) for t, e in self._pending if not any(e is a for a in adopted)
            ]
            for event in adopted:
                self._add_event(sample, event)

    def _sample_for(self, prefix: str) -> _Sample | None:
        if prefix not in self._prefixes:
            matches = [c for c in self._containers if c.startswith(prefix)]
            self._prefixes[prefix] = matches[0] if len(matches) == 1 else None
        container_id = self._prefixes[prefix]
        if container_id is None:
            return None
        return self._samples.get(self._containers[container_id])

    def _add_event(self, sample: _Sample, event: Event) -> None:
        sample.events.append(event)
        sample.arrivals.append(self._clock())
        sample.dirty = True

    def _registry(self, sample: _Sample) -> Registry:
        return Registry(
            execs={m: self._execs[m].info() for m in sample.markers},
            containers={c: Container(c, sample.uuid) for c in sample.containers},
            finished_without_registration=0,
        )

    def _process(self, sample: _Sample, now: float, finish: bool) -> None:
        sample.dirty = False
        sample.wake_at = None
        correlation = correlate(sample.events, self._registry(sample))

        def wake(at: float) -> None:
            sample.wake_at = at if sample.wake_at is None else min(sample.wake_at, at)

        for index, (event, attribution) in enumerate(
            zip(sample.events, correlation.attributions, strict=True)
        ):
            previous = sample.emitted.get(index)
            if previous is None:
                held_until = sample.arrivals[index] + self._hold
                if attribution.attribution in LINKED or finish or now >= held_until:
                    self._emit_event(sample, index, event, attribution, None)
                else:
                    wake(held_until)
            elif _key(previous) != _key(attribution):
                self.counts["corrections"] += 1
                self._emit_event(sample, index, event, attribution, previous)

        self._emit_spans(sample, correlation.attributions, finish)

        for missing in correlation.roots.missing:
            marker = missing.exec.marker
            known = self._execs[marker]
            # Only an exec whose process started (known PID) can lack a root event.
            if (
                missing.reason != "no_root_event"
                or marker in sample.missing_reported
                or (known.finished_at is None and not finish)
            ):
                continue
            due = (known.finished_at or now) + self._root_grace
            if finish or now >= due:
                sample.missing_reported.add(marker)
                self.counts["roots_missing"] += 1
                self._sink.root_missing(
                    RootMissingOutput(root_missing_record(missing), missing)
                )
            else:
                wake(due)

    def _emit_event(
        self,
        sample: _Sample,
        index: int,
        event: Event,
        attribution: ProcessAttribution,
        corrects: ProcessAttribution | None,
    ) -> None:
        sample.emitted[index] = attribution
        record = event_record(event, attribution)
        if corrects is not None:
            record["inspect.correction"] = True
            record["inspect.previous_attribution"] = corrects.attribution
            record["inspect.previous_exec_marker"] = (
                corrects.exec.marker if corrects.exec else None
            )
        self.counts[f"records_{attribution.attribution}"] += 1
        self._sink.event(EventOutput(record, event, attribution, corrects))

    def _emit_spans(
        self,
        sample: _Sample,
        attributions: list[ProcessAttribution],
        finish: bool,
    ) -> None:
        execs: dict[str, int] = {}
        exits: dict[str, int] = {}
        replaced: dict[str, Event] = {}
        clone_parent: set[str] = set()
        for index, event in enumerate(sample.events):
            exec_id = event.process.exec_id
            if event.kind == "process_exec":
                execs.setdefault(exec_id, index)
                parent_id = event.process.parent_exec_id
                parent = sample.events[execs[parent_id]] if parent_id in execs else None
                # `execve` without a fork keeps the PID, and links to the replaced exec.
                if (
                    parent_id is not None
                    and parent is not None
                    and parent.process.pid == event.process.pid
                ):
                    replaced.setdefault(parent_id, event)
            elif event.kind == "process_exit":
                exits.setdefault(exec_id, index)
            elif event.clone_parent:
                clone_parent.add(exec_id)

        for exec_id in {*execs, *exits} - sample.spans_done:
            first = execs.get(exec_id, exits.get(exec_id))
            assert first is not None
            if first not in sample.emitted:
                continue
            attribution = attributions[first]
            exec_event = sample.events[execs[exec_id]] if exec_id in execs else None
            exit_event = sample.events[exits[exec_id]] if exec_id in exits else None
            process = (exec_event or exit_event or sample.events[first]).process
            ended_by: Literal["exit", "execve", "sample_end"]
            if exit_event is not None and exit_event.time is not None:
                end, ended_by = exit_event.time, "exit"
            elif exec_id in replaced and replaced[exec_id].process.start_time:
                end, ended_by = replaced[exec_id].process.start_time or 0, "execve"
            elif finish:
                end, ended_by = self._wall_clock_ns(), "sample_end"
            else:
                continue
            start = process.start_time
            if start is None or attribution.attribution == "unattributed":
                sample.spans_done.add(exec_id)
                continue
            sample.spans_done.add(exec_id)
            self.counts["process_spans"] += 1
            self._sink.process_span(
                ProcessSpan(
                    sample_uuid=sample.uuid,
                    process=process,
                    attribution=attribution,
                    start=start,
                    # Exit times can precede the start by up to about 100 ms.
                    end=max(end, start),
                    ended_by=ended_by,
                    exec_event=exec_event,
                    exit_event=exit_event,
                    clone_parent=exec_id in clone_parent,
                )
            )

    def _discard(self, sample: _Sample) -> None:
        del self._samples[sample.uuid]
        for marker in sample.markers:
            self._execs.pop(marker, None)
        for container_id in sample.containers:
            self._containers.pop(container_id, None)
        self._prefixes.clear()
        self.counts["samples_discarded"] += 1


def _key(attribution: ProcessAttribution) -> tuple[str, str | None]:
    exec = attribution.exec
    return (attribution.attribution, exec.marker if exec is not None else None)
