"""Registered execs and sample containers, from exec registrations and container labels."""

import json
from datetime import datetime, timezone
from typing import Iterable, Mapping, NamedTuple

from .._labels import SAMPLE_UUID_LABEL
from .._registrations import ExecFinished, ExecRegistration

COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"


class ExecInfo(NamedTuple):
    """A registered exec, joined with its `exec_finished` record when there is one."""

    marker: str
    sample_uuid: str | None
    span_id: str | None
    agent_span_id: str | None
    registered: int
    """Registration time in nanoseconds since the epoch, by Inspect's clock."""
    finished: int | None
    pid: int | None
    """Host PID of the exec's first process (Engine API path only)."""
    container_id: str | None
    """Full container ID, from `exec_finished` or from labels by Compose project and service."""


class Container(NamedTuple):
    container_id: str
    sample_uuid: str | None


class ContainerLabels(NamedTuple):
    container_id: str
    labels: Mapping[str, str]


class Registry(NamedTuple):
    execs: dict[str, ExecInfo]
    """Registered execs by marker."""
    containers: dict[str, Container]
    """Containers known from registrations or labels, by full ID."""
    finished_without_registration: int
    """`exec_finished` records whose marker has no `register` record."""


def build_registry(
    records: Iterable[ExecRegistration | ExecFinished],
    labels: Iterable[ContainerLabels] = (),
) -> Registry:
    """Join registrations with their `exec_finished` records and map containers to samples.

    Args:
        records: Registration records, in any order.
        labels: Labels of sample containers, e.g. from `docker inspect`. They map
            containers to samples and, for execs whose `exec_finished` record has no
            container ID (the CLI path), the Compose project and service to a container.

    Raises:
        ValueError: A marker is registered twice or finished twice, or two sources
            give a container different samples.
    """
    registered: dict[str, ExecRegistration] = {}
    finished: dict[str, ExecFinished] = {}
    for record in records:
        if record.marker in (
            registered if isinstance(record, ExecRegistration) else finished
        ):
            raise ValueError(f"Marker {record.marker} has two {record.type} records")
        if isinstance(record, ExecRegistration):
            registered[record.marker] = record
        else:
            finished[record.marker] = record

    labels = list(labels)
    by_service: dict[tuple[str, str], list[str]] = {}
    for item in labels:
        project = item.labels.get(COMPOSE_PROJECT_LABEL)
        service = item.labels.get(COMPOSE_SERVICE_LABEL)
        if project is not None and service is not None:
            by_service.setdefault((project, service), []).append(item.container_id)

    containers: dict[str, Container] = {}

    def add_container(container_id: str, sample_uuid: str | None) -> None:
        known = containers.get(container_id)
        if known is not None and sample_uuid is None:
            return
        if (
            known is not None
            and known.sample_uuid is not None
            and known.sample_uuid != sample_uuid
        ):
            raise ValueError(
                f"Container {container_id} belongs to samples {known.sample_uuid} "
                f"and {sample_uuid}"
            )
        containers[container_id] = Container(container_id, sample_uuid)

    for item in labels:
        add_container(item.container_id, item.labels.get(SAMPLE_UUID_LABEL))

    execs: dict[str, ExecInfo] = {}
    for marker, reg in registered.items():
        fin = finished.get(marker)
        container_id = fin.container_id if fin is not None else None
        if container_id is None and reg.project is not None and reg.service is not None:
            matches = by_service.get((reg.project, reg.service), [])
            # Several replicas leave the container unknown.
            container_id = matches[0] if len(matches) == 1 else None
        if container_id is not None:
            add_container(container_id, reg.sample_uuid)
        execs[marker] = ExecInfo(
            marker=marker,
            sample_uuid=reg.sample_uuid,
            span_id=reg.span_id,
            agent_span_id=reg.agent_span_id,
            registered=datetime_ns(reg.time),
            finished=datetime_ns(fin.time) if fin is not None else None,
            pid=fin.pid if fin is not None else None,
            container_id=container_id,
        )

    return Registry(
        execs=execs,
        containers=containers,
        finished_without_registration=len(finished.keys() - registered.keys()),
    )


def find_container(registry: Registry, docker: str | None) -> Container | None:
    """Return the known container whose ID starts with a Tetragon event's `docker` value.

    Tetragon truncates the ID, so it's matched as a prefix. An ambiguous prefix
    matches nothing.

    Args:
        registry: Known containers.
        docker: `process.docker` from the event.
    """
    if not docker:
        return None
    exact = registry.containers.get(docker)
    if exact is not None:
        return exact
    matches = [c for id, c in registry.containers.items() if id.startswith(docker)]
    return matches[0] if len(matches) == 1 else None


def read_registrations(lines: Iterable[str]) -> list[ExecRegistration | ExecFinished]:
    """Parse a registrations JSONL file.

    Args:
        lines: The file's lines. Blank lines are ignored.

    Raises:
        ValueError: A line isn't a valid registration record.
    """
    records: list[ExecRegistration | ExecFinished] = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            kind = obj.get("type") if isinstance(obj, dict) else None
            if kind == "register":
                records.append(ExecRegistration.model_validate(obj))
            elif kind == "exec_finished":
                records.append(ExecFinished.model_validate(obj))
            else:
                raise ValueError(f"unknown record type {kind!r}")
        except ValueError as ex:
            raise ValueError(f"Registrations line {number}: {ex}") from ex
    return records


def read_container_labels(text: str) -> list[ContainerLabels]:
    """Parse the output of `docker inspect` for one or more containers.

    Args:
        text: A JSON array of container objects with `Id` and `Config.Labels`.

    Raises:
        ValueError: The text isn't in that form.
    """
    containers = json.loads(text)
    if not isinstance(containers, list):
        raise ValueError("Expected a JSON array from docker inspect")
    result: list[ContainerLabels] = []
    for container in containers:
        container_id = container.get("Id") if isinstance(container, dict) else None
        if not isinstance(container_id, str):
            raise ValueError("Container without an Id in docker inspect output")
        labels = (container.get("Config") or {}).get("Labels") or {}
        if not isinstance(labels, dict):
            raise ValueError(f"Container {container_id} has invalid labels")
        result.append(ContainerLabels(container_id, labels))
    return result


def datetime_ns(value: datetime) -> int:
    """Return an aware datetime as nanoseconds since the epoch, without float rounding."""
    delta = value.astimezone(timezone.utc) - _EPOCH
    return (
        delta.days * 86_400 + delta.seconds
    ) * 1_000_000_000 + delta.microseconds * 1000


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
