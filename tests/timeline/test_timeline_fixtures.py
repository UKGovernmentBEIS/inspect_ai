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
from typing import Any, NamedTuple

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

    fixture = _load_fixture("utility_request_holds_agent_result")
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

    fixture = _load_fixture("origin_utility_server_tool_use_stays_turn")
    events: list[dict[str, Any]] = fixture["events"]
    helper = {
        **next(e for e in events if e.get("uuid") == "m3"),
        "uuid": "h1",
        "span_id": "utility-helper",
        "input": [
            {"role": "system", "content": "You are a helper."},
            {"role": "user", "content": "Help."},
        ],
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
    assert sorted(utility) == ["utility-helper", "utility-origin-u2"]
    assert is_utility_wrapper(utility["utility-origin-u2"])
    assert not is_utility_wrapper(utility["utility-helper"])


# =============================================================================
# Recording a call as "utility" changes nothing but the wrapper around it
# =============================================================================


def _model_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for event in events:
        if event["event"] == "model":
            found.append(event)
        found.extend(_model_events(event.get("events") or []))
    return found


class _Variant(NamedTuple):
    """The same events with some model calls recorded as "agent" and as "utility"."""

    name: str
    as_agent: list[dict[str, Any]]
    as_utility: list[dict[str, Any]]


def _origin_variants(fixture_name: str, unrecorded: bool = False) -> list[_Variant]:
    """A fixture's events with some of its agent calls recorded as "utility", beside the same events with those calls recorded as "agent".

    The variants take every agent call, every agent call that makes no tool call, and each agent call alone. A fixture that records no origin is read with every call recorded as "agent", which `timeline_build` treats alike; with `unrecorded`, only the calls a variant takes record one, as in a log whose other calls predate `origin`.
    """
    import copy

    raw: list[dict[str, Any]] = _load_fixture(fixture_name)["events"]
    without_origin = _without_origin(raw)
    base = copy.deepcopy(
        _recorded_as_agent(raw) if without_origin and not unrecorded else raw
    )
    for event in _model_events(base):
        if event.get("origin") == "utility":
            event["origin"] = "agent"
    calls = _model_events(base)
    agent = [
        index
        for index, event in enumerate(calls)
        if event.get("origin", "agent" if without_origin else None) == "agent"
    ]

    def recorded(indexes: list[int], origin: str) -> list[dict[str, Any]]:
        events = copy.deepcopy(base)
        taken = _model_events(events)
        for index in indexes:
            taken[index]["origin"] = origin
        return events

    def variant(name: str, indexes: list[int]) -> _Variant:
        return _Variant(name, recorded(indexes, "agent"), recorded(indexes, "utility"))

    def calls_tools(event: dict[str, Any]) -> bool:
        return any(
            choice["message"].get("tool_calls")
            for choice in (event.get("output") or {}).get("choices") or []
        )

    return [
        variant("every call", agent),
        variant(
            "every call without tool calls",
            [i for i in agent if not calls_tools(calls[i])],
        ),
        *(variant(f"call {calls[i].get('uuid', i)}", [i]) for i in agent),
    ]


def _span_facts(span: TimelineSpan) -> dict[str, Any]:
    return span.model_dump(exclude={"content", "branches"})


def _tree(span: TimelineSpan, unwrap: bool) -> Any:
    """A span's tree, events by uuid; with `unwrap`, each call a wrapper for its "utility" origin holds is in the wrapper's place."""
    from inspect_ai.event._timeline import is_origin_utility_wrapper

    content: list[Any] = []
    for item in span.content:
        if isinstance(item, TimelineEvent):
            content.append(item.event.uuid)
        elif unwrap and is_origin_utility_wrapper(item):
            content.extend(_direct_event_uuids(item))
        else:
            content.append(_tree(item, unwrap))
    return (
        _span_facts(span),
        content,
        [_tree(branch, unwrap) for branch in span.branches],
    )


def _scan_levels(span: TimelineSpan, level: int = 0) -> dict[str, int]:
    """Each scannable span's level, as Inspect Scout's `llm_scanner(depth=)` and Inspect Sentinel's `as_scanner(depth=)` count them: a span that is not utility and holds a model event of its own counts a level."""
    from inspect_ai.event import ModelEvent

    levels: dict[str, int] = {}
    if not span.utility and any(
        isinstance(item, TimelineEvent) and isinstance(item.event, ModelEvent)
        for item in span.content
    ):
        level += 1
        levels[span.id] = level
    for item in span.content:
        if isinstance(item, TimelineSpan):
            levels.update(_scan_levels(item, level))
    for branch in span.branches:
        levels.update(_scan_levels(branch, 0))
    return levels


def _recorded_spans_holding_calls(span: TimelineSpan) -> dict[str, set[str | None]]:
    """For each span of the tree, the recorded spans whose model calls it holds as its own events."""
    from inspect_ai.event import ModelEvent

    held: dict[str, set[str | None]] = {
        span.id: {
            item.event.span_id
            for item in span.content
            if isinstance(item, TimelineEvent) and isinstance(item.event, ModelEvent)
        }
    }
    for item in span.content:
        if isinstance(item, TimelineSpan):
            held.update(_recorded_spans_holding_calls(item))
    for branch in span.branches:
        held.update(_recorded_spans_holding_calls(branch))
    return held


def _calls_read(span: TimelineSpan) -> dict[str, Any]:
    """For each span of the tree a scan reads, the conversation Inspect Scout reads from it and the model calls it takes it from."""
    messages = pytest.importorskip("inspect_scout._transcript.messages")
    read: dict[str, Any] = {}
    for found in _all_spans(span).values():
        if not found.utility:
            conversation = messages.span_conversation(found)
            read[found.id] = (
                [event.uuid for event in conversation.model_events],
                [(message.role, message.text) for message in conversation.messages],
            )
    return read


def test_a_scan_reads_what_a_trim_dropped_when_a_utility_request_follows_it() -> None:
    messages = pytest.importorskip("inspect_scout._transcript.messages")
    fixture = _load_fixture("origin_utility_after_trim_stays_turn")
    events = _events_adapter.validate_python(fixture["events"])
    conversation = messages.span_conversation(timeline_build(events).root)
    assert [event.uuid for event in conversation.model_events] == ["m1", "m2"]
    assert "First, note the code word is heron." in [
        message.text for message in conversation.messages
    ]


@pytest.mark.parametrize(
    "build", ["public", "continuity", "continuity, other calls unrecorded"]
)
@pytest.mark.parametrize("fixture_name", _fixture_names())
def test_recording_calls_as_utility_changes_only_their_wrappers(
    fixture_name: str, build: str
) -> None:
    # a bridged agent classifies its own requests, so the classification must
    # not reach past the call it is on: every other span and event of the
    # tree, the levels depth-limited scans count, the calls a scan reads each
    # span's conversation from, and each call's replay conversation with the
    # timeline stored are those of the same events recorded as "agent"
    from inspect_ai._sentinel._replay import _timeline_conversations
    from inspect_ai.event._timeline import _timeline_build, is_origin_utility_wrapper

    continuity = build != "public"
    for name, agent, utility in _origin_variants(
        fixture_name, unrecorded=build.endswith("unrecorded")
    ):
        base_events = _events_adapter.validate_python(agent)
        as_agent = _timeline_build(base_events, continuity=continuity)
        events = _events_adapter.validate_python(utility)
        timeline = _timeline_build(events, continuity=continuity)
        assert _tree(timeline.root, unwrap=True) == _tree(
            as_agent.root, unwrap=False
        ), name
        wrappers = {
            span_id
            for span_id, facts in _all_spans(timeline.root).items()
            if is_origin_utility_wrapper(facts)
        }
        levels = _scan_levels(timeline.root)
        assert levels == _scan_levels(as_agent.root), name
        held = _recorded_spans_holding_calls(timeline.root)
        assert {
            span_id: spans for span_id, spans in held.items() if span_id not in wrappers
        } == _recorded_spans_holding_calls(as_agent.root), name
        assert _calls_read(timeline.root) == _calls_read(as_agent.root), name
        assert _timeline_conversations(timeline, events) == _timeline_conversations(
            as_agent, base_events
        ), name


def _all_spans(span: TimelineSpan) -> dict[str, TimelineSpan]:
    spans = {span.id: span}
    for item in span.content:
        if isinstance(item, TimelineSpan):
            spans.update(_all_spans(item))
    for branch in span.branches:
        spans.update(_all_spans(branch))
    return spans


def test_recording_calls_as_utility_wraps_them_in_the_fixtures() -> None:
    # the invariant above is not met by wrapping nothing: across the fixtures,
    # calls recorded as "utility" are wrapped, and ones that act are not
    from inspect_ai.event import ModelEvent
    from inspect_ai.event._timeline import _acts, is_origin_utility_wrapper

    wrapped = unwrapped_acting = 0
    for fixture_name in _fixture_names():
        for variant in _origin_variants(fixture_name):
            events = _events_adapter.validate_python(variant.as_utility)
            spans = _all_spans(timeline_build(events).root).values()
            for span in spans:
                if is_origin_utility_wrapper(span):
                    wrapped += 1
                    continue
                for item in span.content:
                    if (
                        isinstance(item, TimelineEvent)
                        and isinstance(item.event, ModelEvent)
                        and item.event.origin == "utility"
                        and _acts(item.event)
                    ):
                        unwrapped_acting += 1
    assert wrapped > 100
    assert unwrapped_acting > 100
