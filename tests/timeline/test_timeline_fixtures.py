"""Fixture-driven tests for timeline_build().

Each JSON file in fixtures/events/ defines a flat event stream plus the
expected timeline structure. The same fixtures drive the TypeScript
implementation (ts-mono's fixtureTimeline.test.ts), keeping the Python and
TypeScript timeline builders consistent without duplicating test logic.

Fixture format: {"description": ..., "events": [...], "expected": {...}}
with expected sections "init", "agent", and "scoring" (see the assertion
helpers below for the supported expectation fields). A fixture whose events
record no origin also runs with every model call recorded as "agent", which
timeline_build treats alike. Continuity applies only in replay's log driver
(``_timeline_build(continuity=True)``); a fixture whose tree it changes gives
the driver's tree as "expected_continuity".
"""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from inspect_ai.event import Event, Timeline, timeline_build
from inspect_ai.event._timeline import TimelineEvent, TimelineSpan

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "events"

_events_adapter = TypeAdapter(list[Event])


def _fixture_names() -> list[str]:
    return sorted(f.stem for f in FIXTURES_DIR.glob("*.json"))


def _load_fixture(name: str) -> dict[str, Any]:
    with open(FIXTURES_DIR / f"{name}.json") as f:
        data: dict[str, Any] = json.load(f)
        return data


# =============================================================================
# Assertion helpers (mirror ts-mono fixtureTimeline.test.ts)
# =============================================================================


def _direct_event_uuids(span: TimelineSpan) -> list[str]:
    return [
        item.event.uuid
        for item in span.content
        if isinstance(item, TimelineEvent) and item.event.uuid is not None
    ]


def _child_spans(span: TimelineSpan) -> list[TimelineSpan]:
    return [item for item in span.content if isinstance(item, TimelineSpan)]


def _all_event_uuids(span: TimelineSpan) -> list[str]:
    uuids: list[str] = []
    for item in span.content:
        if isinstance(item, TimelineEvent):
            if item.event.uuid is not None:
                uuids.append(item.event.uuid)
        else:
            uuids.extend(_all_event_uuids(item))
    return uuids


def _assert_span_matches(actual: TimelineSpan | None, expected: dict[str, Any]) -> None:
    assert actual is not None
    assert actual.id == expected["id"]
    assert actual.name == expected["name"]

    if "event_uuids" in expected:
        assert _direct_event_uuids(actual) == expected["event_uuids"]

    if "nested_uuids" in expected:
        assert _all_event_uuids(actual) == expected["nested_uuids"]

    if "total_tokens" in expected:
        assert actual.total_tokens() == expected["total_tokens"]

    if "utility" in expected:
        assert actual.utility == expected["utility"]

    if "agent_result" in expected:
        assert actual.agent_result == expected["agent_result"]

    if "children" in expected:
        children = _child_spans(actual)
        assert len(children) == len(expected["children"]), (
            f"Expected {len(expected['children'])} child spans of "
            f"'{actual.name}', got {[c.name for c in children]}"
        )
        for child, expected_child in zip(children, expected["children"]):
            _assert_span_matches(child, expected_child)

    if "branches" in expected:
        _assert_branches_match(actual, expected["branches"])


def _assert_branches_match(
    actual: TimelineSpan, expected_branches: list[dict[str, Any]]
) -> None:
    assert len(actual.branches) == len(expected_branches), (
        f"Expected {len(expected_branches)} branches of '{actual.name}', "
        f"got {len(actual.branches)}"
    )
    for branch, expected in zip(actual.branches, expected_branches):
        assert branch.branched_from == expected["branched_from"]
        if "event_uuids" in expected:
            assert _direct_event_uuids(branch) == expected["event_uuids"]
        if "children" in expected:
            children = _child_spans(branch)
            assert len(children) == len(expected["children"])
            for child, expected_child in zip(children, expected["children"]):
                _assert_span_matches(child, expected_child)
        if "branches" in expected:
            _assert_branches_match(branch, expected["branches"])


def _assert_section_matches(
    root: TimelineSpan, span_type: str, expected: dict[str, Any] | None
) -> None:
    sections = [
        item
        for item in root.content
        if isinstance(item, TimelineSpan) and item.span_type == span_type
    ]
    if expected is None:
        assert len(sections) == 0, f"Expected no '{span_type}' section"
        return
    assert len(sections) == 1
    if "event_uuids" in expected:
        assert _direct_event_uuids(sections[0]) == expected["event_uuids"]


def _assert_timeline_matches(timeline: Timeline, expected: dict[str, Any]) -> None:
    root = timeline.root

    _assert_section_matches(root, "init", expected["init"])
    _assert_section_matches(root, "scorers", expected["scoring"])

    expected_agent = expected["agent"]
    if expected_agent is None:
        return

    assert root.id == expected_agent["id"]
    assert root.name == expected_agent["name"]

    if "event_uuids" in expected_agent:
        assert _direct_event_uuids(root) == expected_agent["event_uuids"]

    if "utility" in expected_agent:
        assert root.utility == expected_agent["utility"]

    if "children" in expected_agent:
        children = [
            item
            for item in _child_spans(root)
            if item.span_type not in ("init", "scorers")
        ]
        assert len(children) == len(expected_agent["children"]), (
            f"Expected {len(expected_agent['children'])} child spans of root, "
            f"got {[c.name for c in children]}"
        )
        for child, expected_child in zip(children, expected_agent["children"]):
            _assert_span_matches(child, expected_child)

    if "branches" in expected_agent:
        _assert_branches_match(root, expected_agent["branches"])


# =============================================================================
# Tests
# =============================================================================


@pytest.mark.parametrize("fixture_name", _fixture_names())
def test_timeline_fixture(fixture_name: str) -> None:
    fixture = _load_fixture(fixture_name)
    events = _events_adapter.validate_python(fixture["events"])
    timeline = timeline_build(events)
    _assert_timeline_matches(timeline, fixture["expected"])


def _without_origin(events: list[dict[str, Any]]) -> bool:
    return all(
        "origin" not in event and _without_origin(event.get("events") or [])
        for event in events
    )


def _recorded_as_agent(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            **event,
            **({"origin": "agent"} if event["event"] == "model" else {}),
            **(
                {"events": _recorded_as_agent(event["events"])}
                if event.get("events")
                else {}
            ),
        }
        for event in events
    ]


@pytest.mark.parametrize(
    "fixture_name",
    [
        name
        for name in _fixture_names()
        if _without_origin(_load_fixture(name)["events"])
    ],
)
def test_timeline_fixture_with_every_call_recorded_as_agent(fixture_name: str) -> None:
    # timeline_build gives a call recorded as "agent" the rules it gives one
    # with no origin
    fixture = _load_fixture(fixture_name)
    events = _events_adapter.validate_python(_recorded_as_agent(fixture["events"]))
    timeline = timeline_build(events)
    _assert_timeline_matches(timeline, fixture["expected"])


@pytest.mark.parametrize("fixture_name", _fixture_names())
def test_timeline_fixture_with_continuity(fixture_name: str) -> None:
    # the timeline replay's log driver builds to infer turns
    from inspect_ai.event._timeline import _timeline_build

    fixture = _load_fixture(fixture_name)
    events = _events_adapter.validate_python(fixture["events"])
    timeline = _timeline_build(events, continuity=True)
    _assert_timeline_matches(
        timeline, fixture.get("expected_continuity", fixture["expected"])
    )


def _utility_uuids(span: TimelineSpan) -> list[str]:
    uuids: list[str] = []
    for item in span.content:
        if isinstance(item, TimelineSpan):
            if item.utility:
                uuids.extend(_all_event_uuids(item))
            else:
                uuids.extend(_utility_uuids(item))
    for branch in span.branches:
        uuids.extend(_utility_uuids(branch))
    return uuids


@pytest.mark.parametrize("fixture_name", _fixture_names())
def test_timeline_fixture_reads_pooled_inputs_as_expanded_ones(
    fixture_name: str,
) -> None:
    # the log driver builds the timeline over model inputs stored as ranges
    # of the message pool, which continuity looks up by range
    from inspect_ai.event._pool import condense_model_event_inputs
    from inspect_ai.event._timeline import _timeline_build

    events = _events_adapter.validate_python(_load_fixture(fixture_name)["events"])
    condensed, _, entries = condense_model_event_inputs(events, 0, {})
    pool = [message for _, message in entries]
    expanded = _timeline_build(events, continuity=True).root
    pooled = _timeline_build(condensed, message_pool=pool, continuity=True).root
    assert _utility_uuids(pooled) == _utility_uuids(expanded)


def test_an_agent_result_only_a_utility_call_holds_is_found_with_pooled_inputs() -> (
    None
):
    # the log's own form: the result is looked up in the message pool
    from inspect_ai.event._pool import condense_model_event_inputs
    from inspect_ai.event._timeline import _timeline_build

    fixture = _load_fixture("helper_call_holds_agent_result")
    events = _events_adapter.validate_python(fixture["events"])
    condensed, _, entries = condense_model_event_inputs(events, 0, {})
    pool = [message for _, message in entries]
    timeline = _timeline_build(condensed, message_pool=pool)
    _assert_timeline_matches(timeline, fixture["expected"])


def test_an_agent_span_named_like_a_utility_wrapper_is_not_one() -> None:
    # a span of the log with the wrapper's name and id prefix, holding one
    # call under another system prompt, is a utility agent but not the
    # wrapper the timeline makes for a utility call of its parent
    from inspect_ai.event._timeline import is_utility_wrapper

    fixture = _load_fixture("utility_requests_stay_in_the_agent")
    events: list[dict[str, Any]] = fixture["events"]
    answer = next(e for e in events if e.get("uuid") == "m3")
    system = {"role": "system", "content": "You are a helper."}
    helper = {
        **answer,
        "uuid": "h1",
        "span_id": "utility-helper",
        "input": [system, {"role": "user", "content": "Help."}],
    }
    warm_up = {
        **answer,
        "uuid": "w1",
        "input": [{"role": "user", "content": "warmup"}],
        "config": {"max_tokens": 1},
    }
    end = next(i for i, e in enumerate(events) if e.get("uuid") == "se-bridge")
    events[end:end] = [
        {
            "event": "span_begin",
            "id": "utility-helper",
            "name": "utility",
            "type": "agent",
            "parent_id": "bridge",
            "timestamp": "2026-01-01T00:00:10Z",
            "uuid": "sb-helper",
        },
        helper,
        warm_up,
        {
            "event": "span_end",
            "id": "utility-helper",
            "timestamp": "2026-01-01T00:00:10Z",
            "uuid": "se-helper",
        },
    ]
    root = timeline_build(_events_adapter.validate_python(events)).root

    def spans(span: TimelineSpan) -> list[TimelineSpan]:
        children = _child_spans(span)
        return children + [s for child in children for s in spans(child)]

    utility = {span.id: span for span in spans(root) if span.utility}
    assert sorted(utility) == ["utility-helper", "utility-w1"]
    assert is_utility_wrapper(utility["utility-w1"])
    assert not is_utility_wrapper(utility["utility-helper"])
