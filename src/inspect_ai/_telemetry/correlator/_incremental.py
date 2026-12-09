"""Attribution of a growing list of events, updated as events and registrations arrive.

`IncrementalAttribution` gives the same attributions as `correlate()` over the
same events and registry, using the same rules (`choose_root()`, `classify()`).
It keeps the indexes those rules read and, on each change, reclassifies only
the processes whose inputs changed:

- a new event: its process, if it becomes the event the process is
  classified from;
- a new parent link: the process and its descendants;
- a new or different root for a marker: the old and new roots' descendants,
  and the processes that carry the marker;
- a registration, start or finish of an exec: its root is chosen again, and
  the processes that carry its marker or are attributed to it are reclassified;
- a new container: the processes whose truncated container ID it matches.

So the cost of an update grows with what changed, not with the history.
"""

from typing import NamedTuple

from ._attribute import (
    DEFAULT_CLOCK_TOLERANCE,
    ProcessAttribution,
    choose_root,
    classify,
    is_root_candidate,
    represents,
    start_order,
)
from ._registry import Container, ExecInfo, Registry
from ._tetragon import Event


class Changes(NamedTuple):
    exec_ids: set[str]
    """Processes whose attribution changed."""
    roots: set[str]
    """Markers whose accepted root changed."""


class IncrementalAttribution:
    """Attributions of events as they arrive, equal to `correlate()`'s after each `update()`."""

    def __init__(self, *, clock_tolerance: int = DEFAULT_CLOCK_TOLERANCE) -> None:
        self._clock_tolerance = clock_tolerance
        self.events: list[Event] = []
        self.indices: dict[str, list[int]] = {}
        """Indices of each process's events, by exec ID."""
        self.accepted: dict[str, Event] = {}
        """Accepted root exec events by marker."""
        self._execs: dict[str, ExecInfo] = {}
        self._containers: dict[str, Container] = {}
        self._registry = Registry(self._execs, self._containers, 0)
        self._root_markers: dict[str, str] = {}
        self._parents: dict[str, str] = {}
        self._children: dict[str, set[str]] = {}
        self._first: dict[str, int] = {}
        """Index of the event each process is classified from, by exec ID."""
        self._candidates: dict[str, list[Event]] = {}
        """Exec events by the marker they carry, in arrival order."""
        self._carriers: dict[str, set[str]] = {}
        """Exec IDs of processes by the marker they carry."""
        self._by_prefix: dict[str, set[str]] = {}
        """Exec IDs by Tetragon's truncated container ID."""
        self._attributions: dict[str, ProcessAttribution] = {}
        self._attributed: dict[str, set[str]] = {}
        """Exec IDs by the marker of the exec they're attributed to."""
        self._stale: set[str] = set()
        self._relinked: set[str] = set()
        """Processes whose descendants need reclassifying."""
        self._stale_roots: set[str] = set()
        self._changed_roots: set[str] = set()

    @property
    def execs(self) -> dict[str, ExecInfo]:
        return self._execs

    def attribution(self, index: int) -> ProcessAttribution:
        """The attribution of the event at `index`, as of the last `update()`."""
        return self._attributions[self.events[index].process.exec_id]

    def add_event(self, event: Event) -> int:
        """Add an event; returns its index."""
        index = len(self.events)
        self.events.append(event)
        process = event.process
        exec_id = process.exec_id
        self.indices.setdefault(exec_id, []).append(index)
        first = self._first.get(exec_id)
        if represents(self.events[first] if first is not None else None, event):
            self._first[exec_id] = index
            self._stale.add(exec_id)
        if process.marker is not None:
            self._carriers.setdefault(process.marker, set()).add(exec_id)
        if process.container is not None:
            self._by_prefix.setdefault(process.container, set()).add(exec_id)
        for linked in (process, event.parent, *event.ancestors):
            if (
                linked is not None
                and linked.parent_exec_id is not None
                and linked.exec_id not in self._parents
            ):
                self._parents[linked.exec_id] = linked.parent_exec_id
                self._children.setdefault(linked.parent_exec_id, set()).add(
                    linked.exec_id
                )
                self._relinked.add(linked.exec_id)
        if event.kind == "process_exec" and process.marker is not None:
            marker = process.marker
            self._candidates.setdefault(marker, []).append(event)
            info = self._execs.get(marker)
            if info is not None and marker not in self._stale_roots:
                # Equivalent to `choose_root()` over all candidates: an earlier
                # candidate that ties keeps its place.
                current = self.accepted.get(marker)
                if self._is_candidate(event, info) and (
                    current is None or start_order(event) < start_order(current)
                ):
                    self._set_root(marker, event)
        return index

    def set_exec(self, info: ExecInfo) -> None:
        """Add or replace a registered exec."""
        if self._execs.get(info.marker) == info:
            return
        self._execs[info.marker] = info
        self._stale_roots.add(info.marker)
        self._stale.update(self._carriers.get(info.marker, ()))
        self._stale.update(self._attributed.get(info.marker, ()))

    def add_container(self, container_id: str, sample_uuid: str | None) -> None:
        """Add a container that belongs to the sample."""
        self._containers[container_id] = Container(container_id, sample_uuid)
        for prefix, exec_ids in self._by_prefix.items():
            if container_id.startswith(prefix):
                self._stale.update(exec_ids)

    def update(self) -> Changes:
        """Reclassify what the changes since the last update affect."""
        for marker in self._stale_roots:
            root = choose_root(
                self._candidates.get(marker, []),
                self._execs[marker],
                clock_tolerance=self._clock_tolerance,
            )
            if root is not self.accepted.get(marker):
                self._set_root(marker, root)
        self._stale_roots.clear()

        pending = list(self._relinked)
        self._relinked.clear()
        seen: set[str] = set()
        while pending:
            exec_id = pending.pop()
            if exec_id not in seen:
                seen.add(exec_id)
                self._stale.add(exec_id)
                pending.extend(self._children.get(exec_id, ()))

        changed: set[str] = set()
        for exec_id in self._stale:
            first = self._first.get(exec_id)
            if first is None:
                continue
            attribution = classify(
                self.events[first],
                self._registry,
                self.accepted,
                self._root_markers,
                self._parents,
            )
            previous = self._attributions.get(exec_id)
            if attribution != previous:
                self._attributions[exec_id] = attribution
                if previous is not None and previous.exec is not None:
                    self._attributed[previous.exec.marker].discard(exec_id)
                if attribution.exec is not None:
                    self._attributed.setdefault(attribution.exec.marker, set()).add(
                        exec_id
                    )
                changed.add(exec_id)
        self._stale.clear()
        roots, self._changed_roots = self._changed_roots, set()
        return Changes(changed, roots)

    def _is_candidate(self, event: Event, info: ExecInfo) -> bool:
        return is_root_candidate(event, info, clock_tolerance=self._clock_tolerance)

    def _set_root(self, marker: str, root: Event | None) -> None:
        previous = self.accepted.pop(marker, None)
        if previous is not None:
            del self._root_markers[previous.process.exec_id]
            self._relinked.add(previous.process.exec_id)
        if root is not None:
            self.accepted[marker] = root
            self._root_markers[root.process.exec_id] = marker
            self._relinked.add(root.process.exec_id)
        self._stale.update(self._carriers.get(marker, ()))
        self._changed_roots.add(marker)
