"""Enriched output records: one per Tetragon event, plus one per exec without a root."""

from typing import Any

from ._attribute import Correlation, ProcessAttribution, RootMissing
from ._tetragon import Event

ROOT_MISSING_TYPE = "inspect_root_missing"


def event_record(event: Event, attribution: ProcessAttribution) -> dict[str, Any]:
    """Return a Tetragon event with its attribution added.

    The event's type becomes `type`, and its body's fields (`process`, `parent`
    and so on) move to the top level. A field is `None` when it isn't known.

    Args:
        event: The event.
        attribution: Its process's attribution.
    """
    record: dict[str, Any] = {"type": event.kind}
    record.update((k, v) for k, v in event.raw.items() if k != event.kind)
    record.update(event.raw[event.kind])
    exec = attribution.exec
    record.update(
        {
            "inspect.attribution": attribution.attribution,
            "inspect.sample.uuid": attribution.sample_uuid,
            "inspect.span.id": exec.span_id if exec else None,
            "inspect.agent.span_id": exec.agent_span_id if exec else None,
            "inspect.exec.marker": exec.marker if exec else None,
            # The marker in the process's own environment, which may be forged.
            "inspect.process.marker": event.process.marker,
            "inspect.clone_parent": event.clone_parent,
        }
    )
    return record


def root_missing_record(missing: RootMissing) -> dict[str, Any]:
    """Return a record for a registered exec whose root process wasn't accepted.

    Args:
        missing: The exec and the reason.
    """
    exec = missing.exec
    return {
        "type": ROOT_MISSING_TYPE,
        "inspect.root_missing.reason": missing.reason,
        "inspect.sample.uuid": exec.sample_uuid,
        "inspect.span.id": exec.span_id,
        "inspect.agent.span_id": exec.agent_span_id,
        "inspect.exec.marker": exec.marker,
        "inspect.exec.pid": exec.pid,
        "inspect.container.id": exec.container_id,
    }


def correlation_records(correlation: Correlation) -> list[dict[str, Any]]:
    """Return the event records in input order, then the root-missing records."""
    return [
        event_record(event, attribution)
        for event, attribution in zip(
            correlation.events, correlation.attributions, strict=True
        )
    ] + [root_missing_record(m) for m in correlation.roots.missing]
