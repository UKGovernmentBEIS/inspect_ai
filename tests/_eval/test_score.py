import contextlib
import functools
import pathlib
import zipfile
from typing import Any, AsyncIterator, Iterator

import anyio
import pydantic
import pytest
from test_helpers.utils import skip_if_no_openai

from inspect_ai import Task, eval_async, score
from inspect_ai._eval.score import (
    ScoreAction,
    _get_updated_events,
    _get_updated_scores,
    _score_name,
    named_scorers_from_log_header,
    resolve_scorers,
    score_async,
    score_names_from_log_header,
)
from inspect_ai._sentinel._sidecar._task import MONITOR_STATE_COPY
from inspect_ai.dataset import Sample
from inspect_ai.event._event import Event
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._input import InputEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._sample_init import SampleInitEvent
from inspect_ai.event._sandbox import SandboxEvent
from inspect_ai.event._score import ScoreEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.event._tree import EventTreeSpan, event_sequence, event_tree
from inspect_ai.log import (
    EvalLog,
    EvalSample,
    Transcript,
    recompute_metrics,
    write_eval_log_async,
)
from inspect_ai.log._edit import ProvenanceData
from inspect_ai.log._file import read_eval_log, read_eval_log_async
from inspect_ai.log._score import edit_score
from inspect_ai.log._transcript import init_transcript
from inspect_ai.model import ChatCompletionChoice, GenerateConfig, ModelOutput
from inspect_ai.model._chat_message import (
    ChatMessageAssistant,
    ChatMessageUser,
)
from inspect_ai.scorer import accuracy, exact, includes, match, mean, scorer_with, std
from inspect_ai.scorer._metric import SampleScore, Score, ScoreEdit
from inspect_ai.scorer._scorer import Scorer, scorer
from inspect_ai.scorer._target import Target
from inspect_ai.solver._task_state import TaskState
from inspect_ai.util._span import span
from inspect_ai.util._store import store_from_events


class UpdatedScoresTestCase(pydantic.BaseModel):
    action: ScoreAction
    existing_scores: dict[str, Score]
    new_scores: dict[str, SampleScore]
    expected_scores: dict[str, Score]


@pytest.mark.parametrize(
    "test_case",
    [
        pytest.param(
            UpdatedScoresTestCase(
                action="append",
                existing_scores={"old-scorer": Score(value=0.1)},
                new_scores={
                    "old-scorer": SampleScore(score=Score(value=0.2)),
                    "new-scorer": SampleScore(score=Score(value=0.5)),
                },
                expected_scores={
                    "old-scorer": Score(value=0.1),
                    "old-scorer-1": Score(value=0.2),
                    "new-scorer": Score(value=0.5),
                },
            ),
            id="append",
        ),
        pytest.param(
            UpdatedScoresTestCase(
                action="overwrite",
                existing_scores={"old-scorer": Score(value=0.1)},
                new_scores={
                    "old-scorer": SampleScore(score=Score(value=0.2)),
                    "new-scorer": SampleScore(score=Score(value=0.5)),
                },
                expected_scores={
                    "old-scorer": Score(value=0.2),
                    "new-scorer": Score(value=0.5),
                },
            ),
            id="overwrite",
        ),
    ],
)
def test_get_updated_scores(test_case: UpdatedScoresTestCase):
    sample = EvalSample(
        id="1",
        scores=test_case.existing_scores,
        epoch=1,
        input="input",
        target="target",
    )

    updated_scores = _get_updated_scores(
        sample,
        test_case.new_scores,
        action=test_case.action,
    )

    assert updated_scores == test_case.expected_scores


class UpdatedEventsTestCase(pydantic.BaseModel):
    action: ScoreAction
    existing_scores: list[tuple[str, Score]]
    new_scores: list[tuple[str, Score]]
    expected_scores: list[tuple[str, Score]]
    expected_new_scorer_span: bool


@pytest.mark.parametrize(
    "test_case",
    [
        pytest.param(
            UpdatedEventsTestCase(
                action="append",
                existing_scores=[
                    ("old-scorer", Score(value=0.1)),
                ],
                new_scores=[
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_scores=[
                    ("old-scorer", Score(value=0.1)),
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_new_scorer_span=False,
            ),
            id="append",
        ),
        pytest.param(
            UpdatedEventsTestCase(
                action="append",
                existing_scores=[],
                new_scores=[
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_scores=[
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_new_scorer_span=True,
            ),
            id="append-empty",
        ),
        pytest.param(
            UpdatedEventsTestCase(
                action="overwrite",
                existing_scores=[
                    ("old-scorer", Score(value=0.1)),
                ],
                new_scores=[
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_scores=[
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_new_scorer_span=True,
            ),
            id="overwrite",
        ),
        pytest.param(
            UpdatedEventsTestCase(
                action="overwrite",
                existing_scores=[],
                new_scores=[
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_scores=[
                    ("old-scorer", Score(value=0.2)),
                    ("new-scorer", Score(value=0.5)),
                ],
                expected_new_scorer_span=True,
            ),
            id="overwrite-empty",
        ),
    ],
)
async def test_get_updated_events(test_case: UpdatedEventsTestCase):
    base_events: list[Event] = [
        SampleInitEvent(
            sample=Sample(id="1", input="input", target="target"), state={}
        ),
        InputEvent(input="input", input_ansi="input_ansi"),
        ModelEvent(
            model="model",
            role="role",
            input=[ChatMessageUser(role="user", content="input")],
            output=ModelOutput(
                choices=[
                    ChatCompletionChoice(
                        message=ChatMessageAssistant(
                            role="assistant",
                            content="output",
                        )
                    )
                ]
            ),
            tools=[],
            tool_choice="none",
            config=GenerateConfig(),
        ),
    ]

    existing_events = [*base_events]
    expected_events = [*base_events]
    new_events: list[Event] = []
    events: list[Event]
    transcript: Transcript = Transcript()

    for events, scores in (
        (existing_events, test_case.existing_scores),
        (expected_events, test_case.expected_scores),
        (new_events, test_case.new_scores),
    ):
        if not scores:
            continue
        transcript = Transcript()
        init_transcript(transcript)
        async with span(name="scorers"):
            for scorer_name, score in scores:
                async with span(scorer_name, type="scorer"):
                    transcript._event(
                        ScoreEvent(
                            score=score,
                            target="target",
                        )
                    )
        events.extend(transcript.events)

    sample = EvalSample(
        id="1",
        events=existing_events,
        epoch=1,
        input="input",
        target="target",
    )

    updated_events = _get_updated_events(sample, new_events, action=test_case.action)

    assert len(updated_events) == len(expected_events)
    assert updated_events[: len(base_events)] == base_events
    for updated_event, expected_event in zip(
        updated_events[len(base_events) :], expected_events[len(base_events) :]
    ):
        included_fields = {
            "intermediate",
            "name",
            "score",
            "target",
            "type",
        }
        assert isinstance(updated_event, expected_event.__class__)
        assert updated_event.model_dump(
            include=included_fields
        ) == expected_event.model_dump(include=included_fields)

    existing_scorers_span, updated_scorers_span = (
        next(
            (
                event
                for event in events[::-1]
                if event.event == "span_begin" and event.name == "scorers"
            ),
            None,
        )
        for events in (existing_events, updated_events)
    )

    assert (existing_scorers_span is None) is not bool(test_case.existing_scores)
    assert updated_scorers_span is not None
    assert (
        existing_scorers_span == updated_scorers_span
    ) is not test_case.expected_new_scorer_span


@pytest.mark.parametrize("action", ["append", "overwrite"])
def test_get_updated_events_preserves_interleaved_order(action: ScoreAction) -> None:
    """Rescoring must not reorder unrelated events whose recorded order differs from span-tree flattening."""
    react_begin = SpanBeginEvent(
        id="react-span",
        parent_id=None,
        type="agent",
        name="react",
        span_id="react-span",
    )
    tool_begin = SpanBeginEvent(
        id="tool-span",
        parent_id="react-span",
        type="tool",
        name="python",
        span_id="tool-span",
    )
    # Recorded inside tool-span's boundaries, but belonging to parent react-span
    tool_ev = ToolEvent(
        id="call-1", function="python", arguments={}, span_id="react-span"
    )
    sandbox_ev = SandboxEvent(action="exec", cmd="python3.13", span_id="tool-span")
    tool_end = SpanEndEvent(id="tool-span", span_id="tool-span")
    react_end = SpanEndEvent(id="react-span", span_id="react-span")

    old_scorers_begin = SpanBeginEvent(
        id="old-scorers",
        parent_id=None,
        type="scorers",
        name="scorers",
        span_id="old-scorers",
    )
    old_scorer_begin = SpanBeginEvent(
        id="old-scorer",
        parent_id="old-scorers",
        type="scorer",
        name="old",
        span_id="old-scorer",
    )
    old_score = ScoreEvent(score=Score(value=0.1), target="t", span_id="old-scorer")
    old_scorer_end = SpanEndEvent(id="old-scorer", span_id="old-scorer")
    old_scorers_end = SpanEndEvent(id="old-scorers", span_id="old-scorers")
    trailing = InfoEvent(source="after", data="keep", span_id=None)

    prefix: list[Event] = [
        react_begin,
        tool_begin,
        tool_ev,
        sandbox_ev,
        tool_end,
        react_end,
    ]
    old_scorer_block: list[Event] = [
        old_scorers_begin,
        old_scorer_begin,
        old_score,
        old_scorer_end,
        old_scorers_end,
    ]
    existing_events: list[Event] = [*prefix, *old_scorer_block, trailing]

    # Confirm the tree/flatten round-trip would have reordered this transcript.
    assert list(event_sequence(event_tree(existing_events))) != existing_events

    new_scorers_begin = SpanBeginEvent(
        id="new-scorers",
        parent_id=None,
        type="scorers",
        name="scorers",
        span_id="new-scorers",
    )
    new_scorer_begin = SpanBeginEvent(
        id="new-scorer",
        parent_id="new-scorers",
        type="scorer",
        name="new",
        span_id="new-scorer",
    )
    new_score = ScoreEvent(score=Score(value=0.9), target="t", span_id="new-scorer")
    new_scorer_end = SpanEndEvent(id="new-scorer", span_id="new-scorer")
    new_scorers_end = SpanEndEvent(id="new-scorers", span_id="new-scorers")
    new_events: list[Event] = [
        new_scorers_begin,
        new_scorer_begin,
        new_score,
        new_scorer_end,
        new_scorers_end,
    ]

    sample = EvalSample(id="1", epoch=1, input="in", target="t", events=existing_events)
    updated = _get_updated_events(sample, new_events, action=action)

    if action == "append":
        assert updated == [
            *prefix,
            old_scorers_begin,
            old_scorer_begin,
            old_score,
            old_scorer_end,
            new_scorer_begin.model_copy(update={"parent_id": "old-scorers"}),
            new_score,
            new_scorer_end,
            old_scorers_end,
            trailing,
        ]
    else:
        assert updated == [*prefix, *new_events, trailing]
    # the appended events are copies; new_events is left as it was
    assert new_scorer_begin.parent_id == "new-scorers"


@pytest.mark.parametrize("action", ["append", "overwrite"])
def test_get_updated_events_preserves_interleaved_in_scorers_and_new_events(
    action: ScoreAction,
) -> None:
    """Unrelated events interleaved with old scorers and interleaved events inside new_events keep their order."""
    old_scorers_begin = SpanBeginEvent(
        id="old-scorers",
        parent_id=None,
        type="scorers",
        name="scorers",
        span_id="old-scorers",
    )
    old_score = ScoreEvent(score=Score(value=0.1), target="t", span_id="old-scorers")
    unrelated_mid = InfoEvent(source="mid", data="unrelated", span_id=None)
    old_scorers_end = SpanEndEvent(id="old-scorers", span_id="old-scorers")
    existing_events: list[Event] = [
        old_scorers_begin,
        old_score,
        unrelated_mid,
        old_scorers_end,
    ]

    new_scorers_begin = SpanBeginEvent(
        id="new-scorers",
        parent_id=None,
        type="scorers",
        name="scorers",
        span_id="new-scorers",
    )
    new_scorer_begin = SpanBeginEvent(
        id="new-scorer",
        parent_id="new-scorers",
        type="scorer",
        name="tool-scorer",
        span_id="new-scorer",
    )
    scorer_tool_begin = SpanBeginEvent(
        id="scorer-tool",
        parent_id="new-scorer",
        type="tool",
        name="check",
        span_id="scorer-tool",
    )
    scorer_tool_ev = ToolEvent(
        id="call-2", function="check", arguments={}, span_id="new-scorer"
    )
    scorer_sandbox_ev = SandboxEvent(
        action="exec", cmd="echo ok", span_id="scorer-tool"
    )
    scorer_tool_end = SpanEndEvent(id="scorer-tool", span_id="scorer-tool")
    new_score = ScoreEvent(score=Score(value=1.0), target="t", span_id="new-scorer")
    new_scorer_end = SpanEndEvent(id="new-scorer", span_id="new-scorer")
    new_scorers_end = SpanEndEvent(id="new-scorers", span_id="new-scorers")
    new_inner: list[Event] = [
        new_scorer_begin,
        scorer_tool_begin,
        scorer_tool_ev,
        scorer_sandbox_ev,
        scorer_tool_end,
        new_score,
        new_scorer_end,
    ]
    new_events: list[Event] = [new_scorers_begin, *new_inner, new_scorers_end]

    assert list(event_sequence(event_tree(existing_events))) != existing_events
    assert list(event_sequence(event_tree(new_events))) != new_events

    sample = EvalSample(id="1", epoch=1, input="in", target="t", events=existing_events)
    updated = _get_updated_events(sample, new_events, action=action)

    if action == "append":
        assert updated == [
            old_scorers_begin,
            old_score,
            unrelated_mid,
            # only the direct child of the dropped wrapper is reparented
            new_scorer_begin.model_copy(update={"parent_id": "old-scorers"}),
            *new_inner[1:],
            old_scorers_end,
        ]
    else:
        assert updated == [*new_events, unrelated_mid]


@pytest.mark.parametrize("action", ["append", "overwrite"])
@pytest.mark.parametrize("children_kind", ["empty", "nested"])
def test_get_updated_events_unclosed_scorers_span(
    action: ScoreAction, children_kind: str
) -> None:
    """An unclosed scorers span (empty or with nested child span) updates in place before trailing events."""
    old_scorers_begin = SpanBeginEvent(
        id="old-scorers",
        parent_id=None,
        type="scorers",
        name="scorers",
        span_id="old-scorers",
    )
    old_children: list[Event]
    if children_kind == "empty":
        old_children = []
    else:
        old_child_begin = SpanBeginEvent(
            id="old-scorer",
            parent_id="old-scorers",
            type="scorer",
            name="old",
            span_id="old-scorer",
        )
        old_score = ScoreEvent(score=Score(value=0.1), target="t", span_id="old-scorer")
        old_child_end = SpanEndEvent(id="old-scorer", span_id="old-scorer")
        old_children = [old_child_begin, old_score, old_child_end]
    trailing = InfoEvent(source="after", data="keep", span_id=None)
    existing_events: list[Event] = [old_scorers_begin, *old_children, trailing]

    new_scorers_begin = SpanBeginEvent(
        id="new-scorers",
        parent_id=None,
        type="scorers",
        name="scorers",
        span_id="new-scorers",
    )
    new_score = ScoreEvent(score=Score(value=0.8), target="t", span_id="new-scorers")
    new_scorers_end = SpanEndEvent(id="new-scorers", span_id="new-scorers")
    new_events: list[Event] = [new_scorers_begin, new_score, new_scorers_end]

    sample = EvalSample(id="1", epoch=1, input="in", target="t", events=existing_events)
    updated = _get_updated_events(sample, new_events, action=action)

    if action == "append":
        assert updated == [
            old_scorers_begin,
            *old_children,
            new_score.model_copy(update={"span_id": "old-scorers"}),
            trailing,
        ]
        # the appended event is a copy; new_events is left as it was
        assert new_score.span_id == "new-scorers"
    else:
        assert updated == [*new_events, trailing]


@pytest.mark.parametrize("action", ["append", "overwrite"])
def test_get_updated_events_nested_and_multiple_scorers_spans(
    action: ScoreAction,
) -> None:
    """Only the final scorers span is modified, including when nested inside an outer span."""
    outer_begin = SpanBeginEvent(
        id="outer", parent_id=None, type="wrapper", name="outer", span_id="outer"
    )
    first_scorers_begin = SpanBeginEvent(
        id="scorers-1",
        parent_id="outer",
        type="scorers",
        name="scorers",
        span_id="scorers-1",
    )
    first_score = ScoreEvent(score=Score(value=0.2), target="t", span_id="scorers-1")
    first_scorers_end = SpanEndEvent(id="scorers-1", span_id="scorers-1")
    middle = InfoEvent(source="mid", data="between", span_id="outer")
    final_scorers_begin = SpanBeginEvent(
        id="scorers-2",
        parent_id="outer",
        type="scorers",
        name="scorers",
        span_id="scorers-2",
    )
    final_score = ScoreEvent(score=Score(value=0.4), target="t", span_id="scorers-2")
    final_scorers_end = SpanEndEvent(id="scorers-2", span_id="scorers-2")
    outer_end = SpanEndEvent(id="outer", span_id="outer")

    prefix: list[Event] = [
        outer_begin,
        first_scorers_begin,
        first_score,
        first_scorers_end,
        middle,
    ]
    existing_events: list[Event] = [
        *prefix,
        final_scorers_begin,
        final_score,
        final_scorers_end,
        outer_end,
    ]

    new_scorers_begin = SpanBeginEvent(
        id="scorers-new",
        parent_id=None,
        type="scorers",
        name="scorers",
        span_id="scorers-new",
    )
    new_score = ScoreEvent(score=Score(value=0.9), target="t", span_id="scorers-new")
    new_scorers_end = SpanEndEvent(id="scorers-new", span_id="scorers-new")
    new_events: list[Event] = [new_scorers_begin, new_score, new_scorers_end]

    sample = EvalSample(id="1", epoch=1, input="in", target="t", events=existing_events)
    updated = _get_updated_events(sample, new_events, action=action)

    final_children: list[Event]
    if action == "append":
        final_children = [
            final_score,
            new_score.model_copy(update={"span_id": "scorers-2"}),
        ]
        assert updated == [
            *prefix,
            final_scorers_begin,
            *final_children,
            final_scorers_end,
            outer_end,
        ]
    else:
        final_children = [new_score]
        assert updated == [
            *prefix,
            new_scorers_begin.model_copy(update={"parent_id": "outer"}),
            *final_children,
            new_scorers_end,
            outer_end,
        ]
        # the replacement begin is a copy; new_events is left as it was
        assert new_scorers_begin.parent_id is None

    # both scorers spans stay inside `outer`, with nothing left at the root
    (outer,) = event_tree(updated)
    assert isinstance(outer, EventTreeSpan)
    scorers_spans = [c for c in outer.children if isinstance(c, EventTreeSpan)]
    assert [s.id for s in scorers_spans] == [
        "scorers-1",
        "scorers-2" if action == "append" else "scorers-new",
    ]
    assert scorers_spans[-1].children == final_children


@pytest.mark.parametrize("closed", [True, False])
def test_get_updated_events_consecutive_appends_preserve_chronological_order(
    closed: bool,
) -> None:
    """Two consecutive append rescores stay in chronological order inside the original scorers span, closed or not."""
    old_begin = SpanBeginEvent(
        id="s0", parent_id=None, type="scorers", name="scorers", span_id="s0"
    )
    old_score = ScoreEvent(score=Score(value=0.1), target="t", span_id="s0")
    old_end = SpanEndEvent(id="s0", span_id="s0")

    a1_begin = SpanBeginEvent(
        id="s1", parent_id=None, type="scorers", name="scorers", span_id="s1"
    )
    a1_score = ScoreEvent(score=Score(value=0.5), target="t", span_id="s1")
    a1_end = SpanEndEvent(id="s1", span_id="s1")

    a2_begin = SpanBeginEvent(
        id="s2", parent_id=None, type="scorers", name="scorers", span_id="s2"
    )
    a2_score = ScoreEvent(score=Score(value=0.9), target="t", span_id="s2")
    a2_end = SpanEndEvent(id="s2", span_id="s2")
    trailing = InfoEvent(source="after", data="keep", span_id=None)

    old_end_events: list[Event] = [old_end] if closed else []
    sample = EvalSample(
        id="1",
        epoch=1,
        input="in",
        target="t",
        events=[old_begin, old_score, *old_end_events, trailing],
    )
    after_first = _get_updated_events(
        sample, [a1_begin, a1_score, a1_end], action="append"
    )
    sample_after_first = sample.model_copy(update={"events": after_first})
    after_second = _get_updated_events(
        sample_after_first, [a2_begin, a2_score, a2_end], action="append"
    )
    assert after_second == [
        old_begin,
        old_score,
        a1_score.model_copy(update={"span_id": "s0"}),
        a2_score.model_copy(update={"span_id": "s0"}),
        *old_end_events,
        trailing,
    ]


def test_get_updated_events_append_empty_and_missing_wrapper() -> None:
    """Appending empty new_events is a no-op; missing scorers wrapper raises ValueError."""
    old_begin = SpanBeginEvent(
        id="s0", parent_id=None, type="scorers", name="scorers", span_id="s0"
    )
    old_end = SpanEndEvent(id="s0", span_id="s0")
    sample = EvalSample(
        id="1", epoch=1, input="in", target="t", events=[old_begin, old_end]
    )
    assert _get_updated_events(sample, [], action="append") == [old_begin, old_end]
    with pytest.raises(ValueError, match="scorers"):
        _get_updated_events(
            sample,
            [InfoEvent(source="bad", data="no-span", span_id=None)],
            action="append",
        )


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["append", "overwrite"])
async def test_score_preserves_interleaved_event_order(
    action: ScoreAction, tmp_path: pathlib.Path
) -> None:
    """End-to-end eval_async with a real tool call followed by score_async preserves pre-scorer order."""
    from inspect_ai.model import get_model
    from inspect_ai.solver import generate, use_tools
    from inspect_ai.tool import tool

    @tool
    def ping() -> Any:
        async def execute(label: str) -> str:
            """Return pong with a nested event inside the tool span.

            Args:
                label: Label to echo.
            """
            from inspect_ai.log._transcript import transcript

            transcript().info(f"inside-{label}")
            return f"pong:{label}"

        return execute

    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="ping",
                tool_arguments={"label": "ok"},
            ),
            ModelOutput.from_content(model="mockllm/model", content="a"),
        ],
    )
    task = Task(
        dataset=[Sample(id="1", input="q", target="a")],
        solver=[use_tools(ping()), generate()],
        scorer=exact(),
    )
    (log,) = await eval_async(
        task, model=model, log_samples=True, log_dir=str(tmp_path)
    )
    assert log.samples is not None
    orig_events = list(log.samples[0].events)

    # Confirm the real tool execution produced an event order that span-tree flattening would alter.
    assert list(event_sequence(event_tree(orig_events))) != orig_events

    orig_scorers_idx = next(
        i
        for i, ev in enumerate(orig_events)
        if isinstance(ev, SpanBeginEvent)
        and ev.type == "scorers"
        and ev.name == "scorers"
    )
    orig_scorers_span = orig_events[orig_scorers_idx]
    assert isinstance(orig_scorers_span, SpanBeginEvent)
    pre_scorer_events = orig_events[:orig_scorers_idx]

    scored = await score_async(
        log=log, scorers=[match()], action=action, model="mockllm/model"
    )
    assert scored.samples is not None
    scored_events = scored.samples[0].events

    # Every pre-scorer event must remain untouched in exact recorded order.
    assert [e.uuid for e in scored_events[:orig_scorers_idx]] == [
        e.uuid for e in pre_scorer_events
    ]

    tail = scored_events[orig_scorers_idx:]
    tail_scores = [e for e in tail if isinstance(e, ScoreEvent)]
    if action == "append":
        assert isinstance(tail[0], SpanBeginEvent)
        assert tail[0].id == orig_scorers_span.id
        assert isinstance(tail[-1], SpanEndEvent)
        assert tail[-1].id == orig_scorers_span.id
        assert [s.scorer for s in tail_scores] == ["exact", "match"]
    else:
        assert isinstance(tail[0], SpanBeginEvent)
        assert tail[0].type == "scorers" and tail[0].name == "scorers"
        assert tail[0].id != orig_scorers_span.id
        assert isinstance(tail[-1], SpanEndEvent)
        assert tail[-1].id == tail[0].id
        assert [s.scorer for s in tail_scores] == ["match"]


async def _exact_scored_log(log_dir: pathlib.Path) -> EvalLog:
    """A one-sample log scored by `exact()`."""
    from inspect_ai.model import get_model
    from inspect_ai.solver import generate

    model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content(model="mockllm/model", content="a")],
    )
    task = Task(
        dataset=[Sample(id="1", input="q", target="a")],
        solver=[generate()],
        scorer=exact(),
    )
    (log,) = await eval_async(task, model=model, log_samples=True, log_dir=str(log_dir))
    return log


@pytest.mark.anyio
async def test_score_append_twice_keeps_store_written_by_rescoring_scorers(
    tmp_path: pathlib.Path,
) -> None:
    """Store keys written by rescoring scorers are rebuilt from the events after two appends."""

    @scorer(metrics=[accuracy()])
    def writes_first() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            state.store.set("first", 1)
            return Score(value=1)

        return score

    @scorer(metrics=[accuracy()])
    def writes_second() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            state.store.set("second", 2)
            return Score(value=1)

        return score

    log = await _exact_scored_log(tmp_path)
    once = await score_async(
        log=log, scorers=[writes_first()], action="append", model="mockllm/model"
    )
    assert once.samples is not None
    assert store_from_events(once.samples[0].events).get("first") == 1

    twice = await score_async(
        log=once, scorers=[writes_second()], action="append", model="mockllm/model"
    )
    assert twice.samples is not None
    rebuilt = store_from_events(twice.samples[0].events)
    assert (rebuilt.get("first"), rebuilt.get("second")) == (1, 2)


@pytest.mark.anyio
async def test_score_overwrite_after_append_removes_the_appended_scores(
    tmp_path: pathlib.Path,
) -> None:
    """An overwrite after an append replaces the appended scores with the rest of the scorers span."""
    log = await _exact_scored_log(tmp_path)
    appended = await score_async(
        log=log, scorers=[match()], action="append", model="mockllm/model"
    )
    overwritten = await score_async(
        log=appended, scorers=[includes()], action="overwrite", model="mockllm/model"
    )
    assert overwritten.samples is not None
    events = overwritten.samples[0].events
    assert [e.scorer for e in events if isinstance(e, ScoreEvent)] == ["includes"]


LOGS_DIR = pathlib.Path(__file__).parents[1] / "scorer/logs"
LOG_SCORED = (
    LOGS_DIR / "2025-02-11T15-18-04-05-00_popularity_mj7khqpMM4GBCfVQozKgzB.eval"
)
LOG_UNSCORED = (
    LOGS_DIR / "2025-02-11T15-17-00-05-00_popularity_dPiJifoWeEQBrfWsAopzWr.eval"
)


@scorer(metrics=[accuracy()])
def adds_to_state() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        state.scores = (state.scores or {}) | {"adds_to_state": Score(value=0.5)}
        return Score(value=0.5)

    return score


@pytest.mark.parametrize(
    ("log_file", "action", "scorers_unresolved", "expected_scores", "expected_error"),
    [
        pytest.param(
            LOG_UNSCORED,
            None,
            [("match", dict[str, Any]())],
            {"match": {"num_metrics": 2}},
            None,
            id="unscored",
        ),
        pytest.param(
            LOG_UNSCORED,
            "overwrite",
            [("match", dict[str, Any]())],
            {"match": {"num_metrics": 2}},
            None,
            id="unscored-overwrite",
        ),
        pytest.param(
            LOG_UNSCORED,
            "append",
            [("f1", {"stop_words": ["roasted"]})],
            {"f1": {"num_metrics": 2, "stop_words": ["roasted"]}},
            None,
            id="unscored-append",
        ),
        pytest.param(
            LOG_SCORED,
            "append",
            [("f1", {"stop_words": ["woah"]})],
            {
                "match": {"num_metrics": 2},
                "f1": {"num_metrics": 2, "stop_words": ["woah"]},
            },
            None,
            id="scored-append",
        ),
        pytest.param(
            LOG_SCORED,
            "overwrite",
            [("f1", {"stop_words": ["clowns"]})],
            {"f1": {"num_metrics": 2, "stop_words": ["clowns"]}},
            None,
            id="scored-overwrite",
        ),
        pytest.param(
            LOG_SCORED,
            "append",
            [("f1", dict[str, Any]()), ("includes", dict[str, Any]())],
            {
                "match": {"num_metrics": 2},
                "f1": {"num_metrics": 2},
                "includes": {"num_metrics": 2},
            },
            None,
            id="multiple-scorers",
        ),
        pytest.param(
            LOG_SCORED,
            "append",
            [("adds_to_state", dict[str, Any]())],
            None,
            pytest.raises(RuntimeError, match="modified state.scores"),
            id="scored-append-with-state-score",
        ),
    ],
)
@pytest.mark.anyio
@skip_if_no_openai
async def test_score(
    log_file: pathlib.Path,
    action: ScoreAction | None,
    scorers_unresolved: list[tuple[str, dict[str, Any]]],
    expected_scores: dict[str, dict[str, int]] | None,
    expected_error: contextlib.AbstractContextManager[Any] | None,
):
    unscored_log = await read_eval_log_async(log_file)
    assert unscored_log.samples is not None
    assert len(unscored_log.samples) > 0

    mock_scorers: list[Scorer] = []
    seen_scores: dict[tuple[int | str, str], dict[str, Score]] = {}
    for scorer_unresolved in scorers_unresolved:
        for scorer_fn in resolve_scorers(
            unscored_log, scorer_unresolved[0], scorer_unresolved[1]
        ):

            @functools.wraps(scorer_fn)
            async def scorer_wrapped(
                state: TaskState,
                target: Target,
                scorer_name: str = scorer_unresolved[0],
                scorer_fn: Scorer = scorer_fn,
            ) -> Score | None:
                seen_scores[state.sample_id, scorer_name] = (state.scores or {}).copy()
                return await scorer_fn(state, target)

            mock_scorers.append(scorer_wrapped)

    with (
        expected_error if expected_error is not None else contextlib.nullcontext()
    ) as exc_info:
        scored_log = await score_async(
            log=unscored_log, scorers=mock_scorers, action=action
        )

    if exc_info is not None:
        return

    assert scored_log.results is not None
    scores = {score.name: score for score in scored_log.results.scores}
    assert [*scores] == [*(expected_scores or {})]
    for score_name, expected_score in (expected_scores or {}).items():
        assert len(scores[score_name].metrics.items()) == expected_score["num_metrics"]
        if expected_stop_words := expected_score.get("stop_words"):
            assert scores[score_name].params["stop_words"] == expected_stop_words

    scored_samples = {sample.id: sample for sample in scored_log.samples or []}
    assert len(scored_samples) == len(unscored_log.samples)
    for unscored_sample in unscored_log.samples:
        scored_sample = scored_samples[unscored_sample.id]
        assert scored_sample.scores is not None
        for idx_scorer, (scorer_name, _) in enumerate(scorers_unresolved):
            scores_passed_to_scorer = seen_scores[unscored_sample.id, scorer_name]
            expected_scores_passed_to_scorer = (
                (unscored_sample.scores or {}) if action == "append" else {}
            )
            if idx_scorer > 0:
                expected_scores_passed_to_scorer.update(
                    {
                        scorer_name: scored_sample.scores[scorer_name]
                        for scorer_name, _ in scorers_unresolved[:idx_scorer]
                    }
                )
            assert scores_passed_to_scorer == expected_scores_passed_to_scorer


@skip_if_no_openai
def test_score_append_with_unavailable_metrics():
    """Test that score_async(action="append") works with unavailable metrics.

    Regression test for https://github.com/UKGovernmentBEIS/inspect_ai/issues/3238.
    When the original eval's metrics come from external packages that are not
    installed, append should still succeed because it doesn't recreate them.
    """
    from inspect_ai.log._log import EvalMetricDefinition

    log = read_eval_log(LOG_SCORED)

    # Inject a metric that would fail registry_create (simulating an external package)
    log.eval.metrics = [
        EvalMetricDefinition(name="fake_package/nonexistent_metric"),
    ]

    # Resolve an f1 scorer to append
    f1_scorers = resolve_scorers(log, "f1", {})

    # This should succeed — append should not try to recreate original metrics
    scored_log = score(log=log, scorers=f1_scorers, action="append")

    assert scored_log.results is not None
    scores = {score.name: score for score in scored_log.results.scores}
    # Original "match" scores should be preserved from log.results.scores
    assert "match" in scores
    # New "f1" scores should be appended
    assert "f1" in scores


def test_score_append_preserves_existing_reductions():
    """score(action="append") must keep pre-existing scorers' reductions.

    Regression test for https://github.com/UKGovernmentBEIS/inspect_ai/issues/4764.
    The reductions computed during an append pass only cover the scorers run in
    that pass, so they must be appended to log.reductions rather than replacing
    it -- otherwise every pre-existing scorer's reductions are silently dropped
    even though results.scores still retains their entries.
    """
    log = read_eval_log(LOG_SCORED)

    # The fixture already carries a reduction for its original "match" scorer.
    original_reducers = [r.scorer for r in (log.reductions or [])]
    assert "match" in original_reducers

    f1_scorers = resolve_scorers(log, "f1", {})
    # f1 never calls a model, so name mockllm to keep this running without an
    # API key (score() otherwise resolves the header model and would raise).
    scored_log = score(
        log=log, scorers=f1_scorers, action="append", model="mockllm/model"
    )

    reducers = [r.scorer for r in (scored_log.reductions or [])]
    # Original reduction preserved and the new scorer's reduction appended.
    assert "match" in reducers
    assert "f1" in reducers


@pytest.mark.anyio
async def test_score_preserves_model_usage_in_score_event():
    """Test that model_usage from sample is correctly captured in ScoreEvent when re-scoring."""
    from inspect_ai._eval.score import _run_score_task
    from inspect_ai.log import EvalLog
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalPlanStep,
        EvalSpec,
    )
    from inspect_ai.model._model import ModelUsage

    # Create a sample with model_usage set
    sample_model_usage = {
        "openai/gpt-4": ModelUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
        )
    }
    sample = EvalSample(
        id="test-1",
        epoch=1,
        input="What is 2+2?",
        target="4",
        messages=[ChatMessageUser(role="user", content="What is 2+2?")],
        output=ModelOutput(
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(role="assistant", content="4")
                )
            ]
        ),
        model_usage=sample_model_usage,
    )

    # Create minimal log header
    log_header = EvalLog(
        version=2,
        status="success",
        eval=EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="test_task",
            task_id="test",
            run_id="test-run",
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
        ),
        plan=EvalPlan(
            name="test",
            steps=[EvalPlanStep(solver="generate")],
            config=GenerateConfig(),
        ),
    )

    # Simple scorer that returns a score
    @scorer(metrics=[accuracy()])
    def simple_scorer(threshold: float = 0.5) -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=1.0 if state.output.completion == target.text else 0.0)

        return score

    # Run the scoring
    from inspect_ai.model._model import get_model

    results, _ = await _run_score_task(
        log_header=log_header,
        sample=sample,
        scorers=[simple_scorer(threshold=0.75)],
        model=get_model("mockllm/model"),
        model_roles={},
        action="append",
    )

    # Check that the ScoreEvent in the sample's events has the correct model_usage
    score_events = [e for e in sample.events if isinstance(e, ScoreEvent)]
    assert len(score_events) == 1
    assert score_events[0].model_usage == sample_model_usage
    assert score_events[0].scorer == "simple_scorer"
    assert score_events[0].scorer_args == {"threshold": 0.75}


@pytest.mark.anyio
async def test_score_model_roles_override():
    """score_async() model_roles overrides merge over roles reconstructed from the log."""
    from inspect_ai.log import EvalLog
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalPlanStep,
        EvalSpec,
    )
    from inspect_ai.model._model import get_model
    from inspect_ai.model._model_config import ModelConfig

    @scorer(metrics=[accuracy()])
    def judge_model_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            judge = get_model(role="judge")
            return Score(value=1.0, answer=str(judge))

        return score

    sample = EvalSample(
        id="test-1",
        epoch=1,
        input="q",
        target="a",
        messages=[ChatMessageUser(role="user", content="q")],
        output=ModelOutput(
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(role="assistant", content="a")
                )
            ]
        ),
    )

    log = EvalLog(
        version=2,
        status="success",
        eval=EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="test_task",
            task_id="test",
            run_id="test-run",
            dataset=EvalDataset(),
            model="mockllm/model",
            model_roles={"judge": ModelConfig(model="mockllm/log-judge")},
            config=EvalConfig(),
        ),
        plan=EvalPlan(
            name="test",
            steps=[EvalPlanStep(solver="generate")],
            config=GenerateConfig(),
        ),
        samples=[sample],
    )

    # no override -> judge role resolved from log header
    scored = await score_async(
        log=log, scorers=[judge_model_scorer()], action="overwrite"
    )
    assert scored.samples is not None
    assert scored.samples[0].scores is not None
    assert scored.samples[0].scores["judge_model_scorer"].answer == "mockllm/log-judge"

    # override -> caller-supplied judge wins over the log-derived one
    override = get_model("mockllm/override-judge")
    scored = await score_async(
        log=log,
        scorers=[judge_model_scorer()],
        model_roles={"judge": override},
        action="overwrite",
    )
    assert scored.samples is not None
    assert scored.samples[0].scores is not None
    assert (
        scored.samples[0].scores["judge_model_scorer"].answer
        == "mockllm/override-judge"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["overwrite", "append"])
async def test_score_preserves_logged_samples(action: ScoreAction) -> None:
    """Rescoring must carry EvalResults.logged_samples into the rebuilt results.

    The eval-set run-vs-reuse check classifies a drained (or gracefully
    cancelled) log by this count; a rescore that dropped it would make the
    log read complete and the abandoned remainder would silently never re-run.
    """
    from inspect_ai.log import EvalLog
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalPlanStep,
        EvalResults,
        EvalSpec,
    )

    @scorer(metrics=[accuracy()])
    def constant_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=1.0)

        return score

    sample = EvalSample(
        id="test-1",
        epoch=1,
        input="q",
        target="a",
        messages=[ChatMessageUser(role="user", content="q")],
        output=ModelOutput(
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(role="assistant", content="a")
                )
            ]
        ),
    )

    # a drained log: three planned, one resolved
    log = EvalLog(
        version=2,
        status="success",
        eval=EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="test_task",
            task_id="test",
            run_id="test-run",
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
        ),
        plan=EvalPlan(
            name="test",
            steps=[EvalPlanStep(solver="generate")],
            config=GenerateConfig(),
        ),
        results=EvalResults(total_samples=3, completed_samples=1, logged_samples=1),
        samples=[sample],
    )

    scored = await score_async(log=log, scorers=[constant_scorer()], action=action)
    assert scored.results is not None
    assert scored.results.logged_samples == 1


@pytest.mark.anyio
async def test_score_resolves_attachments_for_scorer_state_and_transcript() -> None:
    from inspect_ai._eval.score import _run_score_task
    from inspect_ai.log import EvalLog
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalPlanStep,
        EvalSpec,
    )
    from inspect_ai.log._transcript import transcript
    from inspect_ai.model._model import get_model

    input_ref = "attachment://input-ref"
    message_ref = "attachment://message-ref"
    event_ref = "attachment://event-ref"

    sample = EvalSample(
        id="test-1",
        epoch=1,
        input=[ChatMessageUser(content=input_ref)],
        target="target",
        messages=[ChatMessageUser(content=message_ref)],
        output=ModelOutput(
            choices=[ChatCompletionChoice(message=ChatMessageAssistant(content="done"))]
        ),
        events=[
            ModelEvent(
                model="mockllm/model",
                role="assistant",
                input=[ChatMessageUser(content=event_ref)],
                output=ModelOutput(
                    choices=[
                        ChatCompletionChoice(
                            message=ChatMessageAssistant(content="done")
                        )
                    ]
                ),
                tools=[],
                tool_choice="none",
                config=GenerateConfig(),
            )
        ],
        attachments={
            "input-ref": "resolved input",
            "message-ref": "resolved message",
            "event-ref": "resolved event",
        },
    )
    log_header = EvalLog(
        version=2,
        status="success",
        eval=EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="t",
            task_id="t",
            run_id="r",
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
        ),
        plan=EvalPlan(
            name="t", steps=[EvalPlanStep(solver="generate")], config=GenerateConfig()
        ),
    )

    seen: dict[str, str] = {}

    @scorer(metrics=[accuracy()])
    def attachment_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            assert isinstance(state.input, list)
            seen["input"] = state.input[0].text
            seen["messages"] = state.messages[0].text

            model_events = [
                event for event in transcript().events if isinstance(event, ModelEvent)
            ]
            seen["transcript"] = model_events[0].input[0].text
            return Score(value=1.0)

        return score

    await _run_score_task(
        log_header=log_header,
        sample=sample,
        scorers=[attachment_scorer()],
        model=get_model("mockllm/model"),
        model_roles={},
        action="append",
    )

    assert seen == {
        "input": "resolved input",
        "messages": "resolved message",
        "transcript": "resolved event",
    }

    assert isinstance(sample.input, list)
    assert sample.input[0].content == input_ref
    assert sample.messages[0].content == message_ref
    assert isinstance(sample.events[0], ModelEvent)
    assert sample.events[0].input[0].content == event_ref
    assert sample.attachments == {
        "input-ref": "resolved input",
        "message-ref": "resolved message",
        "event-ref": "resolved event",
    }


async def test_score_restores_sample_timelines() -> None:
    """Re-scoring should expose stored ``sample.timelines`` to scorers.

    During a live eval, solvers populate ``transcript().timelines`` via
    ``add_timeline()``; those timelines are persisted to ``sample.timelines``.
    When re-scoring a completed log, ``_run_score_task`` rebuilds the
    transcript from ``sample.events`` — this verifies it also restores
    ``sample.timelines`` so timeline-dependent scorers (e.g.
    ``inspect_scout.@scanner(timeline=True)``) work on re-score.
    """
    from inspect_ai._eval.score import _run_score_task
    from inspect_ai.event import Timeline, TimelineSpan
    from inspect_ai.log import EvalLog
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalPlanStep,
        EvalSpec,
    )
    from inspect_ai.log._transcript import transcript
    from inspect_ai.model._model import get_model

    stored = Timeline(
        name="target", description="", root=TimelineSpan(id="root-span", name="root")
    )
    sample = EvalSample(
        id="test-1",
        epoch=1,
        input="x",
        target="y",
        messages=[ChatMessageUser(role="user", content="x")],
        output=ModelOutput(
            choices=[ChatCompletionChoice(message=ChatMessageAssistant(content="y"))]
        ),
        timelines=[stored],
    )
    log_header = EvalLog(
        version=2,
        status="success",
        eval=EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="t",
            task_id="t",
            run_id="r",
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
        ),
        plan=EvalPlan(
            name="t", steps=[EvalPlanStep(solver="generate")], config=GenerateConfig()
        ),
    )

    seen: list[str] = []

    @scorer(metrics=[accuracy()])
    def timeline_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            seen.extend(tl.name for tl in transcript().timelines)
            return Score(value=1.0)

        return score

    await _run_score_task(
        log_header=log_header,
        sample=sample,
        scorers=[timeline_scorer()],
        model=get_model("mockllm/model"),
        model_roles={},
        action="append",
    )
    assert seen == ["target"]


def test_scorer_from_spec_resolves_registered_scanner() -> None:
    """``--scorer pkg/name`` must resolve ``@scanner`` objects, not just ``@scorer``.

    Scanners live under the ``scanner`` registry type. The ``file.py@name`` path of
    ``scorer_from_spec`` already checks both types (wrapping scanners via
    ``inspect_scout.as_scorer``); the registry-name path has to do the same so that
    e.g. ``inspect score log.eval --scorer inspect_petri/audit_judge`` works.
    """
    pytest.importorskip("inspect_scout")
    from inspect_scout import Result, Transcript, scanner

    from inspect_ai._eval.loader import scorer_from_spec
    from inspect_ai._util.registry import registry_info
    from inspect_ai.scorer._scorer import ScorerSpec

    @scanner(messages="all")
    def registry_only_scanner(threshold: int = 1) -> Any:
        async def scan(transcript: Transcript) -> Result:
            return Result(value=threshold)

        return scan

    resolved = scorer_from_spec(
        ScorerSpec(scorer="registry_only_scanner"), task_path=None, threshold=3
    )
    assert registry_info(resolved).type == "scorer"
    assert registry_info(resolved).name.endswith("registry_only_scanner")


def test_scorer_from_spec_unknown_name_is_prerequisite_error() -> None:
    """An unknown registry name should surface the guidance error, not a raw LookupError."""
    from inspect_ai._eval.loader import scorer_from_spec
    from inspect_ai._util.error import PrerequisiteError
    from inspect_ai.scorer._scorer import ScorerSpec

    with pytest.raises(PrerequisiteError, match="couldn't be loaded"):
        scorer_from_spec(ScorerSpec(scorer="no_such_scorer_anywhere"), task_path=None)


def test_scorer_from_spec_preserves_scorer_name_argument() -> None:
    from inspect_ai._eval.loader import scorer_from_spec
    from inspect_ai.scorer._scorer import ScorerSpec

    received_names: list[str] = []

    @scorer(metrics=[accuracy()])
    def scorer_with_name_argument(scorer_name: str) -> Scorer:
        received_names.append(scorer_name)

        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=1)

        return score

    resolved = scorer_from_spec(
        ScorerSpec(scorer="scorer_with_name_argument"),
        task_path=None,
        scorer_name="custom",
    )
    assert callable(resolved)
    assert received_names == ["custom"]


# --- scorer names from the log -------------------------------------------------

FILE_SCORER = "recorded_file_scorer"


@pytest.fixture
def imports(tmp_path: pathlib.Path) -> pathlib.Path:
    """File the marker modules append to when imported."""
    return tmp_path / "imports.txt"


def _imported(imports: pathlib.Path) -> list[str]:
    return imports.read_text().splitlines() if imports.exists() else []


@pytest.fixture
def scorer_file(
    tmp_path: pathlib.Path, imports: pathlib.Path
) -> Iterator[pathlib.Path]:
    """A task file that records its import and defines FILE_SCORER."""
    from inspect_ai._util.registry import _registry, registry_key

    path = tmp_path / "scorer_task.py"
    path.write_text(
        f"with open({str(imports)!r}, 'a') as f:\n    f.write(__file__ + '\\n')\n"
        + f"""
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import TaskState


@scorer(metrics=[accuracy()])
def {FILE_SCORER}() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score
"""
    )
    yield path
    _registry.pop(registry_key("scorer", FILE_SCORER), None)


def _scorer_log(
    name: str,
    task_file: pathlib.Path | str | None = None,
    options: dict[str, Any] | None = None,
    legacy: bool = False,
) -> EvalLog:
    """Log naming one scorer, in `eval.scorers` or (legacy) only in `results.scores`."""
    from datetime import datetime, timezone

    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalResults,
        EvalScore,
        EvalScorer,
        EvalSpec,
    )

    return EvalLog(
        eval=EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="scorer_task",
            task_file=str(task_file) if task_file else None,
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
            scorers=None if legacy else [EvalScorer(name=name, options=options)],
        ),
        results=EvalResults(
            scores=[EvalScore(name=name, scorer=name, params=options or {})]
        )
        if legacy
        else None,
    )


def _printed(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out


def _record(path: pathlib.Path, scorer: str) -> str:
    return (
        f"Imported task file {path.absolute().as_posix()} "
        f"(recorded in the log) to load scorer '{scorer}'."
    )


@pytest.mark.parametrize("legacy", [False, True], ids=["eval_scorers", "results"])
@pytest.mark.parametrize("form", ["at", "path"])
def test_recorded_scorer_name_is_not_imported_as_a_path(
    scorer_file: pathlib.Path, imports: pathlib.Path, form: str, legacy: bool
) -> None:
    from inspect_ai._util.error import PrerequisiteError

    name = f"{scorer_file}@{FILE_SCORER}" if form == "at" else str(scorer_file)
    with pytest.raises(PrerequisiteError, match="couldn't be loaded"):
        resolve_scorers(_scorer_log(name, legacy=legacy))
    assert _imported(imports) == []


@pytest.mark.parametrize("source", ["recorded", "bare_scorer_option"])
def test_unregistered_scorer_loads_from_recorded_task_file(
    scorer_file: pathlib.Path,
    imports: pathlib.Path,
    source: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    fresh_display: None,
) -> None:
    from inspect_ai._util.registry import registry_info
    from inspect_ai.util._display import init_display_type

    # the CLI chooses the display at startup
    init_display_type("plain")
    # the log records the task file relative to the working directory
    monkeypatch.chdir(scorer_file.parent)
    if source == "recorded":
        log = _scorer_log(FILE_SCORER, task_file=scorer_file.name)
        scorer_arg = None
    else:
        log = _scorer_log("match", task_file=scorer_file.name)
        scorer_arg = FILE_SCORER

    with caplog.at_level("INFO", logger="inspect_ai._eval.loader"):
        scorers = resolve_scorers(log, scorer_arg)

    assert registry_info(scorers[0]).name == FILE_SCORER
    assert len(_imported(imports)) == 1
    record = _record(pathlib.Path.cwd() / scorer_file.name, FILE_SCORER)
    assert record in _printed(capsys)
    assert record in caplog.text


@scorer(metrics=[accuracy()])
def value_error_scorer(mode: str = "ok") -> Scorer:
    if mode != "ok":
        raise ValueError(f"invalid mode {mode}")

    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score


def test_registered_scorer_rejecting_options_falls_back_to_task_file(
    scorer_file: pathlib.Path,
    imports: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    fresh_display: None,
) -> None:
    from inspect_ai._util.error import PrerequisiteError
    from inspect_ai.util._display import init_display_type

    init_display_type("plain")
    log = _scorer_log("value_error_scorer", scorer_file, options={"mode": "bad"})
    with pytest.raises(PrerequisiteError, match="in the file"):
        resolve_scorers(log)
    assert len(_imported(imports)) == 1
    assert _record(scorer_file, "value_error_scorer") in _printed(capsys)


def test_scorer_option_file_spec_still_loads_that_file(
    scorer_file: pathlib.Path, imports: pathlib.Path
) -> None:
    from inspect_ai._util.registry import registry_info

    scorers = resolve_scorers(_scorer_log("match"), f"{scorer_file}@{FILE_SCORER}")
    assert registry_info(scorers[0]).name == FILE_SCORER
    assert len(_imported(imports)) == 1


received_names: list[str] = []


@scorer(metrics=[accuracy()])
def name_option_scorer(name: str) -> Scorer:
    received_names.append(name)

    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score


def test_recorded_scorer_option_called_name_reaches_factory() -> None:
    received_names.clear()
    resolve_scorers(_scorer_log("name_option_scorer", options={"name": "custom"}))
    assert received_names == ["custom"]


LOG_BASE_URL = "https://scoring.invalid/v1"


@pytest.fixture
def base_url_log(tmp_path: pathlib.Path) -> pathlib.Path:
    from inspect_ai import Task
    from inspect_ai import eval as inspect_eval
    from inspect_ai.log import write_eval_log
    from inspect_ai.scorer import match

    log = inspect_eval(
        Task(dataset=[Sample(input="a", target="a")], scorer=match()),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )[0]
    log.eval.model_base_url = LOG_BASE_URL
    path = tmp_path / "base_url.eval"
    write_eval_log(log, str(path))
    return path


def test_score_command_prints_log_model_base_url(
    base_url_log: pathlib.Path, tmp_path: pathlib.Path, fresh_display: None
) -> None:
    from click.testing import CliRunner

    from inspect_ai._cli.score import score_command

    output = tmp_path / "scored.eval"
    args = [str(base_url_log), "--scorer", "match", "--action", "append"]
    result = CliRunner().invoke(score_command, [*args, "--output-file", str(output)])
    assert result.exit_code == 0, result.output
    record = f"Scoring model mockllm/model from the log, base URL {LOG_BASE_URL}."
    assert record in result.output

    result = CliRunner().invoke(
        score_command,
        [
            *args,
            "--model",
            "mockllm/model",
            "--output-file",
            str(output),
            "--overwrite",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Scoring model" not in result.output


@pytest.mark.parametrize("display", [None, "none"])
async def test_fallback_record_leaves_the_scoring_display_to_the_caller(
    base_url_log: pathlib.Path,
    scorer_file: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    display: Any,
    fresh_display: None,
) -> None:
    from inspect_ai._display.core.active import active_display
    from inspect_ai.util._display import display_type, display_type_initialized

    with caplog.at_level("INFO", logger="inspect_ai._eval.loader"):
        scorers = resolve_scorers(_scorer_log(FILE_SCORER, task_file=scorer_file))
    assert _record(scorer_file, FILE_SCORER) in caplog.text
    # nothing printed, so no display was chosen or created
    assert not display_type_initialized() and active_display() is None

    await score_async(
        await read_eval_log_async(base_url_log),
        scorers,
        action="append",
        display=display,
    )
    assert display_type() == (display or "plain")


def _prompting_log(
    base_url_log: pathlib.Path, scorer_file: pathlib.Path, trigger: str
) -> pathlib.Path:
    """A scored log whose rescoring prints a record of the given kind."""
    from inspect_ai.log import write_eval_log
    from inspect_ai.log._log import EvalScorer

    log = read_eval_log(base_url_log)
    if trigger == "fallback":
        log.eval.model_base_url = None
        log.eval.task_file = str(scorer_file)
        log.eval.scorers = [EvalScorer(name=FILE_SCORER)]
    path = base_url_log.parent / f"{trigger}.eval"
    write_eval_log(log, str(path))
    return path


@pytest.mark.parametrize("trigger", ["base_url", "fallback"])
def test_score_command_prompts_stay_visible_with_display_none(
    base_url_log: pathlib.Path,
    scorer_file: pathlib.Path,
    trigger: str,
    fresh_display: None,
) -> None:
    from click.testing import CliRunner

    from inspect_ai._cli.score import score_command

    log_file = _prompting_log(base_url_log, scorer_file, trigger)
    args = [str(log_file), "--display", "none"]
    if trigger == "base_url":
        args += ["--scorer", "match"]
    # append to the scores, create a new file, accept the suggested name
    result = CliRunner().invoke(score_command, args, input="append\ncreate\n\n")
    assert result.exit_code == 0, result.output

    output = result.output
    assert "Overwrite existing scores or append as additional scores?" in output
    assert f"Overwrite {log_file} or create new file?" in output
    assert "Output file name?" in output
    assert "Scoring model" not in output and "Imported task file" not in output


def test_score_logs_log_model_base_url(
    base_url_log: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    from inspect_ai.scorer import match

    log = read_eval_log(base_url_log)
    with caplog.at_level("INFO", logger="inspect_ai._eval.score"):
        score(log, match(), action="append")
    assert f"base URL {LOG_BASE_URL}" in caplog.text


def test_log_model_record_redacts_url_credentials(scorer_file: pathlib.Path) -> None:
    from inspect_ai._eval.score import log_model_record

    # a log written before base URL credentials were redacted
    log = _scorer_log("name", task_file=scorer_file)
    log.eval.model_base_url = "https://user:SECRET@scoring.invalid/v1?api-key=SECRET"

    assert log_model_record(log) == (
        "Scoring model mockllm/model from the log, "
        "base URL https://<redacted>@scoring.invalid/v1?api-key=<redacted>."
    )


def test_records_escape_control_characters_from_the_log(
    scorer_file: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    from inspect_ai._eval.score import log_model_record
    from inspect_ai._util.error import PrerequisiteError

    # a carriage return and an erase-line sequence could overwrite the record
    control = "\r\x1b[2K"
    log = _scorer_log(f"evil{control}name", task_file=scorer_file)
    log.eval.model_base_url = f"https://scoring.invalid/{control}v1"

    assert log_model_record(log) == (
        "Scoring model mockllm/model from the log, "
        "base URL https://scoring.invalid/\\r\\x1b[2Kv1."
    )
    with caplog.at_level("INFO", logger="inspect_ai._eval.loader"):
        with pytest.raises(PrerequisiteError):
            resolve_scorers(log)
    assert _record(scorer_file, "evil\\r\\x1b[2Kname") in caplog.text
    assert control not in caplog.text


def test_score_command_help_says_trusted_logs_only() -> None:
    from click.testing import CliRunner

    from inspect_ai._cli.score import score_command

    result = CliRunner().invoke(score_command, ["--help"])
    help_text = " ".join(result.output.split())
    assert "Only run it on logs you trust." in help_text
    assert "the log's metrics are rebuilt without importing its task file" in help_text


def _named_scorers() -> dict[str, Scorer]:
    """Two `match` scorers under caller-chosen names."""
    return {
        "accuracy_strict": match(location="end"),
        "accuracy_loose": match(location="begin"),
    }


def _score_with_named_scorers() -> EvalLog:
    """`LOG_SCORED` rescored by `_named_scorers()`."""
    # match never calls a model, so name mockllm to keep this running without an
    # API key (score() otherwise resolves the header model and would raise).
    return score(
        log=read_eval_log(LOG_SCORED),
        scorers=_named_scorers(),
        model="mockllm/model",
    )


async def _score_async_with_named_scorers() -> EvalLog:
    """`LOG_SCORED` rescored by `_named_scorers()` through `score_async()`."""
    return await score_async(
        await read_eval_log_async(LOG_SCORED),
        _named_scorers(),
        model="mockllm/model",
    )


def _score_entries(log: EvalLog) -> list[dict[str, Any]]:
    """Name, scorer, params, reducer, metrics and metadata of each result entry."""
    assert log.results is not None
    return [
        entry.model_dump(
            include={"name", "scorer", "params", "reducer", "metrics", "metadata"}
        )
        for entry in log.results.scores
    ]


def _reductions(log: EvalLog) -> list[dict[str, Any]]:
    """Each sample reduction, with its score name and reduced values."""
    assert log.reductions is not None
    return [reduction.model_dump() for reduction in log.reductions]


def _sample_score_keys(log: EvalLog) -> list[list[str]]:
    """Score names on each sample."""
    assert log.samples is not None
    keys: list[list[str]] = []
    for sample in log.samples:
        assert sample.scores is not None
        keys.append(list(sample.scores))
    return keys


def test_score_dict_uses_keys_as_score_names() -> None:
    """Dict keys name the scores, next to existing scores of the same scorer."""
    expected = ["match", "accuracy_strict", "accuracy_loose"]

    log = read_eval_log(LOG_SCORED)
    scorers = {
        "accuracy_strict": match(location="end"),
        "accuracy_loose": match(location="begin"),
    }

    # match never calls a model, so name mockllm to keep this running without an
    # API key (score() otherwise resolves the header model and would raise).
    scored_log = score(log=log, scorers=scorers, model="mockllm/model")

    assert scored_log.samples is not None
    for sample in scored_log.samples:
        assert sample.scores is not None
        assert list(sample.scores) == expected

    assert scored_log.results is not None
    assert [(s.name, s.scorer) for s in scored_log.results.scores] == [
        (name, name) for name in expected
    ]

    assert scored_log.eval.scorers is not None
    header = scored_log.eval.scorers
    assert [s.name for s in header] == ["match"] * len(expected)
    assert [s.score_name for s in header] == [None, *expected[1:]]
    assert not any(s.metadata for s in header)


async def test_score_dict_names_survive_recompute_metrics() -> None:
    """Recomputing metrics keeps the score names a dict of scorers gave."""
    scored = await _score_async_with_named_scorers()
    entries = _score_entries(scored)
    reductions = _reductions(scored)
    keys = _sample_score_keys(scored)

    recompute_metrics(scored)

    assert _score_entries(scored) == entries
    assert _reductions(scored) == reductions
    assert _sample_score_keys(scored) == keys


async def test_score_dict_names_survive_rescoring_from_log() -> None:
    """Rescoring a log with scorers rebuilt from its header keeps the score names."""
    scored = await _score_async_with_named_scorers()
    rebuilt = named_scorers_from_log_header(scored, resolve_scorers(scored))
    rescored = await score_async(
        scored, rebuilt, action="overwrite", model="mockllm/model"
    )
    assert [entry["name"] for entry in _score_entries(rescored)] == [
        "match",
        "accuracy_strict",
        "accuracy_loose",
    ]


async def test_score_dict_name_already_in_log_is_error() -> None:
    """A dict key naming a score already in the log is an error when appending."""
    with pytest.raises(ValueError, match="already in the log: match"):
        await score_async(
            log=await read_eval_log_async(LOG_SCORED),
            scorers={"match": match(location="begin")},
            model="mockllm/model",
            action="append",
        )


async def test_score_dict_empty_name_is_error() -> None:
    """An empty dict key is an error."""
    with pytest.raises(ValueError, match="must be non-empty strings: ''"):
        await score_async(
            log=await read_eval_log_async(LOG_SCORED),
            scorers={"": match(location="begin")},
            model="mockllm/model",
        )


@pytest.mark.parametrize("extension", ["eval", "json"])
async def test_score_dict_names_round_trip_through_log_file(
    tmp_path: pathlib.Path, extension: str
) -> None:
    """Score names are written to and read from the header's `score_name`."""
    scored = await _score_async_with_named_scorers()
    location = tmp_path / f"scored.{extension}"
    await write_eval_log_async(scored, location)

    header = await read_eval_log_async(location, header_only=True)
    reloaded = await read_eval_log_async(location)
    recompute_metrics(reloaded)

    assert header.eval.scorers is not None
    assert [s.score_name for s in header.eval.scorers] == [
        None,
        "accuracy_strict",
        "accuracy_loose",
    ]
    assert _score_entries(reloaded) == _score_entries(scored)
    assert _reductions(reloaded) == _reductions(scored)


def _log_file_text(location: pathlib.Path) -> str:
    """Text of a `.json` log, or of every member of an `.eval` log."""
    if location.suffix == ".json":
        return location.read_text()
    with zipfile.ZipFile(location) as log_zip:
        return "".join(log_zip.read(name).decode() for name in log_zip.namelist())


@pytest.mark.parametrize("extension", ["eval", "json"])
async def test_score_list_writes_no_score_name(
    tmp_path: pathlib.Path, extension: str
) -> None:
    """A log scored without a dict is written without `score_name`, as before."""
    scored = await score_async(
        await read_eval_log_async(LOG_SCORED),
        [match(location="begin")],
        model="mockllm/model",
    )
    location = tmp_path / f"scored.{extension}"
    await write_eval_log_async(scored, location)

    assert "score_name" not in _log_file_text(location)


@pytest.mark.parametrize(
    ("recorded", "error"),
    [
        ("accuracy_strict", "duplicate score names: accuracy_strict"),
        ("", "Invalid score name recorded for scorer 'match': ''"),
    ],
)
def test_score_dict_invalid_recorded_name_is_error(recorded: str, error: str) -> None:
    """An invalid name recorded in the log header is an error on recompute."""
    scored = _score_with_named_scorers()
    assert scored.eval.scorers is not None
    scored.eval.scorers[2].score_name = recorded

    with pytest.raises(ValueError, match=error):
        recompute_metrics(scored)


async def test_score_dict_name_of_existing_scorer_is_error() -> None:
    """A dict key naming an existing scorer whose scores have other names is an error."""

    @scorer(metrics={"helpful": [accuracy()], "harmless": [accuracy()]})
    def rubric() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value={"helpful": 1, "harmless": 0})

        return score

    log = await score_async(
        await read_eval_log_async(LOG_SCORED), [rubric()], model="mockllm/model"
    )
    assert log.results is not None
    assert {"helpful", "harmless"} <= {s.name for s in log.results.scores}

    with pytest.raises(ValueError, match="already in the log: rubric"):
        await score_async(
            log,
            {"rubric": match(location="begin")},
            model="mockllm/model",
            action="append",
        )


async def test_score_list_appended_to_named_log_records_its_names() -> None:
    """Scorers appended as a list to a log that records names record theirs too."""
    scored = await _score_async_with_named_scorers()
    assert scored.samples is not None
    for sample in scored.samples:
        assert sample.scores is not None
        # a score a solver set without a scorer takes the next generated name
        sample.scores["match1"] = Score(value="C")

    appended = await score_async(scored, [match()], model="mockllm/model")

    assert score_names_from_log_header(appended) == [
        "match",
        "accuracy_strict",
        "accuracy_loose",
        "match2",
    ]


@scorer(metrics=[accuracy()])
def _first_sample_only() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score | None:
        return Score(value=1) if state.sample_id == 1 else None

    return score


async def test_score_list_appended_to_named_log_uses_one_name_per_scorer(
    tmp_path: pathlib.Path,
) -> None:
    """A scorer appended to a log that records names gets one name on every sample."""
    task = Task(
        dataset=[
            Sample(input="a", target="a", id=1),
            Sample(input="b", target="b", id=2),
        ],
        scorer=exact(),
    )
    logs = await eval_async(task, model="mockllm/model", log_dir=str(tmp_path))
    named = await score_async(logs[0], {"match": _first_sample_only()})

    appended = await score_async(named, [match()])

    assert appended.samples is not None
    assert [sorted(sample.scores or {}) for sample in appended.samples] == [
        ["exact", "match", "match1"],
        ["exact", "match1"],
    ]


async def test_score_dict_name_with_no_scores_in_log_is_error() -> None:
    """A dict key naming a recorded scorer that produced no scores is an error."""

    @scorer(metrics=[])
    def never_scores() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score | None:
            return None

        return score

    log = await score_async(
        await read_eval_log_async(LOG_SCORED),
        {"silent": never_scores()},
        model="mockllm/model",
    )
    assert log.results is not None
    assert "silent" not in {eval_score.name for eval_score in log.results.scores}

    with pytest.raises(ValueError, match="already in the log: silent"):
        await score_async(
            log, {"silent": match()}, model="mockllm/model", action="append"
        )


async def _unscored_log(tmp_path: pathlib.Path) -> EvalLog:
    """A two-sample log of a `match()` task evaluated without scoring."""
    task = Task(
        dataset=[
            Sample(input="a", target="a", id=1),
            Sample(input="b", target="b", id=2),
        ],
        scorer=match(),
    )
    (unscored,) = await eval_async(
        task, model="mockllm/model", log_dir=str(tmp_path), score=False
    )
    return unscored


async def test_score_dict_name_of_unscored_header_scorer_is_allowed(
    tmp_path: pathlib.Path,
) -> None:
    """A dict key naming a header scorer that produced no scores is free when appending."""
    scored = await score_async(await _unscored_log(tmp_path), {"match": match()})

    assert _sample_score_keys(scored) == [["match"], ["match"]]
    assert [(entry["name"], entry["scorer"]) for entry in _score_entries(scored)] == [
        ("match", "match")
    ]


@pytest.mark.parametrize("score_name", ["match", "strict"])
async def test_score_dict_on_unscored_log_survives_recompute_metrics(
    tmp_path: pathlib.Path, score_name: str
) -> None:
    """Recomputing a log a dict scored after `--no-score` keeps its results and headline."""
    scored = await score_async(await _unscored_log(tmp_path), {score_name: match()})
    assert scored.results is not None
    entries = _score_entries(scored)
    reductions = _reductions(scored)
    headline = scored.results.headline

    recompute_metrics(scored)

    assert _score_entries(scored) == entries
    assert _reductions(scored) == reductions
    assert scored.results.headline == headline
    assert score_names_from_log_header(scored) == [score_name]


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("task_scorer", [match(), {"strict": match()}])
async def test_score_dict_appended_to_unscored_log_replaces_its_planned_scorers(
    tmp_path: pathlib.Path, task_scorer: Any, streamed: bool
) -> None:
    """A distinct name appended after `--no-score` is the headline, named task or not."""
    task = Task(
        dataset=[Sample(input="a", target="a", id=1)],
        scorer=task_scorer,
    )
    (unscored,) = await eval_async(
        task, model="mockllm/model", log_dir=str(tmp_path), score=False
    )
    samples = unscored.samples
    assert samples is not None

    @contextlib.asynccontextmanager
    async def read_sample(index: int) -> AsyncIterator[EvalSample]:
        yield samples[index]

    if streamed:
        scored = await score_async(
            unscored.model_copy(update={"samples": None}),
            {"loose": match(location="any")},
            samples=read_sample,
        )
        scored.samples = samples
    else:
        scored = await score_async(unscored, {"loose": match(location="any")})
    recompute_metrics(scored)

    assert scored.results is not None
    assert [entry["name"] for entry in _score_entries(scored)] == ["loose"]
    assert scored.results.headline is not None
    assert scored.results.headline.score == "loose"
    assert score_names_from_log_header(scored) == ["loose"]


@scorer(metrics=[])
def _scores_nothing() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score | None:
        return None

    return score


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("written_by", ["score", "eval"])
async def test_score_dict_appended_to_json_log_keeps_named_scorer_that_left_nothing(
    tmp_path: pathlib.Path, written_by: str, streamed: bool
) -> None:
    """A named scorer that ran and left no scores keeps its header entry in a JSON log.

    A JSON log drops empty reductions, so it looks like a log from a run without
    scoring except in its samples' events.
    """
    samples_in = [Sample(input="a", target="a", id=1)]
    if written_by == "eval":
        (tagged,) = await eval_async(
            Task(dataset=samples_in, scorer={"tag": _scores_nothing()}),
            model="mockllm/model",
            log_dir=str(tmp_path),
            log_format="json",
        )
    else:
        (unscored,) = await eval_async(
            Task(dataset=samples_in, scorer=match()),
            model="mockllm/model",
            log_dir=str(tmp_path),
            log_format="json",
            score=False,
        )
        tagged = await score_async(unscored, {"tag": _scores_nothing()})
    path = str(tmp_path / "tagged.json")
    await write_eval_log_async(tagged, path)
    samples = (await read_eval_log_async(path)).samples
    assert samples is not None
    assert not any(sample.scores for sample in samples)

    @contextlib.asynccontextmanager
    async def read_sample(index: int) -> AsyncIterator[EvalSample]:
        yield samples[index]

    if streamed:
        header = await read_eval_log_async(path, header_only=True)
        scored = await score_async(header, {"extra": match()}, samples=read_sample)
    else:
        scored = await score_async(await read_eval_log_async(path), {"extra": match()})

    assert scored.eval.scorers is not None
    assert [(s.name, s.score_name) for s in scored.eval.scorers] == [
        ("_scores_nothing", "tag"),
        ("match", "extra"),
    ]


@scorer(metrics=[std()])
def _point_seven() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=0.7)

    return score


@scorer(metrics=[accuracy()])
def _raises() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        raise RuntimeError("scorer failed")

    return score


async def test_score_appended_after_partial_failure_keeps_named_score_definition(
    tmp_path: pathlib.Path,
) -> None:
    """A named score left on a sample by a failed run keeps its scorer and metrics."""
    task = Task(
        dataset=[Sample(input="a", target="a", id=1)],
        scorer={"kept": _point_seven(), "boom": _raises()},
    )
    (failed,) = await eval_async(
        task, model="mockllm/model", log_dir=str(tmp_path), fail_on_error=True
    )
    assert failed.results is None
    assert _sample_score_keys(failed) == [["kept"]]

    scored = await score_async(failed, {"extra": match()})
    assert [(s.name, s.score_name) for s in scored.eval.scorers or []] == [
        ("_point_seven", "kept"),
        ("match", "extra"),
    ]

    recompute_metrics(scored)

    metrics = {
        entry["name"]: list(entry["metrics"]) for entry in _score_entries(scored)
    }
    assert metrics == {"kept": ["std"], "extra": ["accuracy", "stderr"]}


@pytest.mark.parametrize("score_name", ["match", "strict"])
async def test_score_dict_streamed_onto_unscored_log_survives_reload_and_recompute(
    tmp_path: pathlib.Path, score_name: str
) -> None:
    """A dict streamed onto a log with no scores, reloaded and recomputed, matches the loaded case."""
    unscored = await _unscored_log(tmp_path)
    loaded = await score_async(unscored, {score_name: match()})
    samples = unscored.samples
    assert samples is not None

    @contextlib.asynccontextmanager
    async def read_sample(index: int) -> AsyncIterator[EvalSample]:
        yield samples[index]

    streamed = await score_async(
        unscored.model_copy(update={"samples": None}),
        {score_name: match()},
        samples=read_sample,
    )
    streamed.samples = samples
    location = tmp_path / "streamed.eval"
    await write_eval_log_async(streamed, location)
    reloaded = await read_eval_log_async(location)
    recompute_metrics(reloaded)

    assert loaded.results is not None
    assert reloaded.results is not None
    assert _score_entries(reloaded) == _score_entries(loaded)
    assert _reductions(reloaded) == _reductions(loaded)
    assert reloaded.results.headline == loaded.results.headline
    assert score_names_from_log_header(reloaded) == [score_name]


@pytest.mark.parametrize("streamed", [False, True])
async def test_score_empty_dict_on_unscored_log_keeps_header(
    tmp_path: pathlib.Path, streamed: bool
) -> None:
    """An empty dict appended to a log with no scores keeps its header, as an empty list does."""
    unscored = await _unscored_log(tmp_path)
    samples = unscored.samples
    assert samples is not None

    @contextlib.asynccontextmanager
    async def read_sample(index: int) -> AsyncIterator[EvalSample]:
        yield samples[index]

    async def append(scorers: dict[str, Scorer] | list[Scorer]) -> EvalLog:
        if streamed:
            return await score_async(
                unscored.model_copy(update={"samples": None}),
                scorers,
                samples=read_sample,
            )
        return await score_async(unscored, scorers)

    from_dict = await append({})
    from_list = await append([])

    assert unscored.eval.scorers is not None
    assert from_dict.eval.scorers == unscored.eval.scorers
    assert from_list.eval.scorers == unscored.eval.scorers


@scorer(metrics=[])
def _unaggregated_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value="C")

    return score


@pytest.mark.parametrize("streamed", [False, True])
async def test_score_dict_keeps_header_scorer_with_sample_scores_only(
    tmp_path: pathlib.Path, streamed: bool
) -> None:
    """A scorer without metrics keeps its header entry when a dict is appended.

    Such a scorer scores only samples. Recomputing metrics afterwards leaves the
    results, reductions and headline as scoring left them.
    """
    task = Task(
        dataset=[
            Sample(input="a", target="a", id=1),
            Sample(input="b", target="b", id=2),
        ],
        scorer=_unaggregated_scorer(),
    )
    (log,) = await eval_async(task, model="mockllm/model", log_dir=str(tmp_path))
    assert log.results is not None
    assert log.results.scores == []
    samples = log.samples
    assert samples is not None

    @contextlib.asynccontextmanager
    async def read_sample(index: int) -> AsyncIterator[EvalSample]:
        yield samples[index]

    scored = (
        await score_async(
            log.model_copy(update={"samples": None}),
            {"strict": match()},
            samples=read_sample,
        )
        if streamed
        else await score_async(log, {"strict": match()})
    )

    assert scored.eval.scorers is not None
    assert [(s.name, _score_name(s)) for s in scored.eval.scorers] == [
        ("_unaggregated_scorer", None),
        ("match", "strict"),
    ]

    if streamed:
        scored.samples = samples
    assert scored.results is not None
    entries = _score_entries(scored)
    reductions = _reductions(scored)
    headline = scored.results.headline

    recompute_metrics(scored)

    assert _score_entries(scored) == entries
    assert _reductions(scored) == reductions
    assert scored.results.headline == headline


@scorer(metrics=[accuracy()])
def _counting_scorer(scored_samples: list[int | str]) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        scored_samples.append(state.sample_id)
        return Score(value=1)

    return score


@pytest.mark.parametrize(
    "factory_annotation",
    [" -> Scorer", ""],
    ids=["annotated_factory", "unannotated_factory"],
)
@pytest.mark.parametrize(
    "load_mode", ["recorded_task_file", "file_at_name", "bare_file"]
)
async def test_scorer_without_inner_return_annotation_loads_from_file(
    tmp_path: pathlib.Path,
    factory_annotation: str,
    load_mode: str,
) -> None:
    from inspect_ai._util.registry import _registry, registry_info, registry_key
    from inspect_ai.model import ModelName

    suffix = f"{'ann' if factory_annotation else 'plain'}_{load_mode}"
    scorer_name = f"unannotated_inner_scorer_{suffix}"
    scorer_path = tmp_path / f"{scorer_name}.py"
    scorer_path.write_text(
        f"""
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import TaskState


@scorer(metrics=[accuracy()])
def {scorer_name}(){factory_annotation}:
    async def score(state: TaskState, target: Target):
        found = target.text.lower() in state.output.completion.lower()
        return Score(value=CORRECT if found else INCORRECT)

    return score
"""
    )

    try:
        if load_mode == "recorded_task_file":
            log = _scorer_log(scorer_name, task_file=scorer_path)
            scorer_arg = None
        elif load_mode == "file_at_name":
            log = _scorer_log("match")
            scorer_arg = f"{scorer_path}@{scorer_name}"
        else:
            log = _scorer_log("match")
            scorer_arg = str(scorer_path)

        scorers = resolve_scorers(log, scorer_arg)
        assert len(scorers) == 1
        assert registry_info(scorers[0]).name == scorer_name

        sample = EvalSample(
            id=1,
            epoch=1,
            input="Say hello",
            target="mockllm",
            output=ModelOutput.from_content(
                "mockllm/model", "Default output from mockllm/model"
            ),
        )
        score_result = await scorers[0](
            TaskState(
                model=ModelName("mockllm/model"),
                sample_id=sample.id,
                epoch=sample.epoch,
                input=sample.input,
                messages=[],
                output=sample.output,
            ),
            Target("mockllm"),
        )
        assert score_result is not None
        assert score_result.value == "C"
    finally:
        _registry.pop(registry_key("scorer", scorer_name), None)


def test_score_command_accepts_scorer_without_inner_return_annotation(
    tmp_path: pathlib.Path,
    fresh_display: None,
) -> None:
    from click.testing import CliRunner

    from inspect_ai import eval as inspect_eval
    from inspect_ai._cli.score import score_command
    from inspect_ai._util.registry import _registry, registry_key

    scorer_name = "mentions_target_unannotated"
    task_file = tmp_path / "repro_unannotated_scorer.py"
    task_file.write_text(
        f"""
from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import TaskState, generate


@scorer(metrics=[accuracy()])
def {scorer_name}() -> Scorer:
    async def score(state: TaskState, target: Target):
        found = target.text.lower() in state.output.completion.lower()
        return Score(value=CORRECT if found else INCORRECT)

    return score


@task
def repro():
    return Task(
        dataset=[Sample(input="Say hello", target="mockllm")],
        solver=generate(),
        scorer={scorer_name}(),
    )
"""
    )

    try:
        logs = inspect_eval(
            str(task_file),
            model="mockllm/model",
            score=False,
            log_dir=str(tmp_path / "logs"),
        )
        assert len(logs) == 1
        log_path = logs[0].location
        assert log_path is not None

        # Simulate a fresh `inspect score` process where the task module is not yet imported.
        _registry.pop(registry_key("scorer", scorer_name), None)

        result = CliRunner().invoke(
            score_command,
            [log_path, "--action", "append", "--overwrite"],
        )
        assert result.exit_code == 0, result.output

        rescored = read_eval_log(log_path)
        assert rescored.samples is not None
        assert rescored.samples[0].scores is not None
        assert rescored.samples[0].scores[scorer_name].value == "C"
    finally:
        _registry.pop(registry_key("scorer", scorer_name), None)


@pytest.mark.parametrize("as_dict", [True, False])
async def test_score_invalid_recorded_name_fails_before_scoring(as_dict: bool) -> None:
    """An invalid name recorded in the header fails an append before any scoring."""
    scored = await _score_async_with_named_scorers()
    assert scored.eval.scorers is not None
    scored.eval.scorers[2].score_name = ""
    scored_samples: list[int | str] = []
    counting = _counting_scorer(scored_samples)

    with pytest.raises(ValueError, match="Invalid score name recorded"):
        await score_async(
            scored,
            {"counted": counting} if as_dict else [counting],
            model="mockllm/model",
        )
    assert scored_samples == []


async def test_score_dict_names_with_no_samples() -> None:
    """With no samples to score, results still use the dict keys as score names."""
    log = await read_eval_log_async(LOG_SCORED)
    log.samples = []

    scored = await score_async(log, _named_scorers(), model="mockllm/model")

    assert scored.results is not None
    assert [eval_score.name for eval_score in scored.results.scores][-2:] == [
        "accuracy_strict",
        "accuracy_loose",
    ]


async def test_score_dict_names_when_sentinel_monitor_state_is_missing() -> None:
    """Samples left unscored for missing sentinel monitor state keep the dict keys as names."""
    log = await read_eval_log_async(LOG_SCORED)
    assert log.samples is not None
    for sample in log.samples:
        sample.store[MONITOR_STATE_COPY] = {
            "copied": False,
            "reason": "the sentinel sidecar holds nothing for the sample",
            "withheld": False,
        }
    keys = _sample_score_keys(log)

    scored = await score_async(log, _named_scorers(), model="mockllm/model")

    assert scored.results is not None
    assert [eval_score.name for eval_score in scored.results.scores][-2:] == [
        "accuracy_strict",
        "accuracy_loose",
    ]
    assert _sample_score_keys(scored) == keys


async def test_score_dict_append_keeps_named_header_scorer_without_scores(
    tmp_path: pathlib.Path,
) -> None:
    """A header scorer recorded under a name stays when it left no scores and another dict is appended."""
    unscored = await _unscored_log(tmp_path)
    assert unscored.samples is not None
    for sample in unscored.samples:
        sample.store[MONITOR_STATE_COPY] = {
            "copied": False,
            "reason": "the sentinel sidecar holds nothing for the sample",
            "withheld": False,
        }
    tagged = await score_async(unscored, {"tag": _unaggregated_scorer()})
    assert tagged.samples is not None
    assert tagged.results is not None and tagged.results.scores == []
    assert not any(sample.scores for sample in tagged.samples)
    for sample in tagged.samples:
        del sample.store[MONITOR_STATE_COPY]

    scored = await score_async(tagged, {"strict": match()})

    assert scored.eval.scorers is not None
    assert [(s.name, s.score_name) for s in scored.eval.scorers] == [
        ("_unaggregated_scorer", "tag"),
        ("match", "strict"),
    ]
    assert scored.results is not None
    entries = _score_entries(scored)
    headline = scored.results.headline

    recompute_metrics(scored)

    assert [entry["name"] for entry in entries] == ["strict"]
    assert _score_entries(scored) == entries
    assert scored.results.headline == headline


async def test_score_dict_overwrite_replaces_header_with_invalid_recorded_name(
    tmp_path: pathlib.Path,
) -> None:
    """An overwrite replaces a header whose recorded name is invalid, without failing part way."""
    unscored = await _unscored_log(tmp_path)
    assert unscored.eval.scorers is not None
    unscored.eval.scorers[0].score_name = ""

    scored = await score_async(
        unscored, {"strict": match()}, action="overwrite", copy=False
    )

    assert scored.eval.scorers is not None
    assert [(s.name, s.score_name) for s in scored.eval.scorers] == [
        ("match", "strict")
    ]
    assert _sample_score_keys(scored) == [["strict"], ["strict"]]


@pytest.mark.parametrize("recorded", ["", "accuracy_strict"])
async def test_edit_score_invalid_recorded_name_leaves_log_unchanged(
    recorded: str,
) -> None:
    """An invalid recorded score name fails `edit_score()` before it edits anything."""
    scored = await _score_async_with_named_scorers()
    assert scored.eval.scorers is not None and scored.samples is not None
    scored.eval.scorers[2].score_name = recorded
    before = scored.model_dump_json()

    with pytest.raises(ValueError, match="score name"):
        edit_score(
            scored,
            scored.samples[0].id,
            "accuracy_strict",
            ScoreEdit(value="I", provenance=ProvenanceData(author="test")),
        )

    assert scored.model_dump_json() == before


async def test_score_streamed_sample_name_conflict_fails_before_its_scorers() -> None:
    """A chosen name already on a streamed sample is an error before its scorers run."""
    scored = await _score_async_with_named_scorers()
    samples = scored.samples
    assert samples is not None
    for sample in samples:
        assert sample.scores is not None
        # on the samples only: not in the header or the results
        sample.scores["_counting_scorer"] = Score(value="C")
    header = scored.model_copy(update={"samples": None})

    @contextlib.asynccontextmanager
    async def read_sample(index: int) -> AsyncIterator[EvalSample]:
        yield samples[index]

    scored_samples: list[int | str] = []
    with pytest.raises(ValueError, match="already on sample"):
        await score_async(
            header,
            [_counting_scorer(scored_samples)],
            model="mockllm/model",
            samples=read_sample,
        )
    assert scored_samples == []


@scorer(metrics=[accuracy()])
def _blocking_scorer(started: anyio.Event, cancelled: list[int | str]) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        started.set()
        try:
            await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            cancelled.append(state.sample_id)
            raise
        return Score(value=1)

    return score


async def test_score_streamed_name_conflict_cancels_running_scorers() -> None:
    """A streamed name conflict cancels scorers running on other samples; readers close."""
    scored = await _score_async_with_named_scorers()
    samples = scored.samples
    assert samples is not None and samples[1].scores is not None
    # on the second sample only, so other samples' scorers are already running
    samples[1].scores["_blocking_scorer"] = Score(value="C")
    header = scored.model_copy(update={"samples": None})

    started = anyio.Event()
    opened: list[int] = []
    closed: list[int] = []

    @contextlib.asynccontextmanager
    async def read_sample(index: int) -> AsyncIterator[EvalSample]:
        if index == 1:
            await started.wait()
        opened.append(index)
        try:
            yield samples[index]
        finally:
            closed.append(index)

    cancelled: list[int | str] = []
    with anyio.fail_after(30), pytest.raises(ValueError, match="already on sample"):
        await score_async(
            header,
            [_blocking_scorer(started, cancelled)],
            model="mockllm/model",
            samples=read_sample,
        )
    assert cancelled
    assert samples[1].id not in cancelled
    assert 1 in opened
    assert sorted(closed) == sorted(opened)


@scorer(metrics=[accuracy()])
def _model_calling_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        from inspect_ai.model import get_model

        return Score(value=(await get_model().generate("Grade")).completion)

    return score


def test_score_log_with_redacted_credentials(tmp_path: pathlib.Path) -> None:
    from inspect_ai import Task, eval
    from inspect_ai._util.error import PrerequisiteError
    from inspect_ai.model import get_model
    from inspect_ai.scorer import match
    from inspect_ai.tool._tool_info import REDACTED

    log = eval(
        Task(dataset=[Sample(input="Say hello", target="hello")], scorer=match()),
        model=get_model(
            "mockllm/model",
            config=GenerateConfig(extra_headers={"Authorization": "Bearer secret"}),
            default_headers={"X-Api-Key": "secret"},
        ),
        log_dir=str(tmp_path),
    )[0]
    log = read_eval_log(log.location)
    assert log.eval.model_args == {"default_headers": {"X-Api-Key": REDACTED}}

    # a scorer that does not call the model does not need its credentials
    scored = score(log, match(), action="append")
    assert scored.status == "success"

    # one that calls it is refused, until it is given a model that has them
    with pytest.raises(PrerequisiteError) as ex:
        score(log, _model_calling_scorer(), action="append")
    message = str(ex.value.message)
    assert "extra_headers.Authorization" in message
    assert "model_args.default_headers.X-Api-Key" in message
    assert "secret" not in message

    scored = score(
        log, _model_calling_scorer(), action="append", model=get_model("mockllm/model")
    )
    assert scored.status == "success"


def test_score_records_grader_model_usage(tmp_path: pathlib.Path) -> None:
    from inspect_ai import Task, eval
    from inspect_ai.model import Model, ModelUsage, get_model
    from inspect_ai.scorer import model_graded_qa

    def make_grader(model_name: str = "mockllm/grader") -> Model:
        out = ModelOutput.from_content(model_name, "GRADE: C")
        out.usage = ModelUsage(input_tokens=60, output_tokens=40, total_tokens=100)
        return get_model(model_name, custom_outputs=[out] * 4)

    dataset = [
        Sample(input="2+2?", target="4"),
        Sample(input="3+3?", target="6"),
    ]
    plain = eval(
        Task(dataset=dataset),
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path),
    )[0]
    original_sample_tokens = [
        s.model_usage["mockllm/model"].total_tokens for s in plain.samples or []
    ]
    original_stats_tokens = plain.stats.model_usage["mockllm/model"].total_tokens

    rescored = score(
        plain,
        model_graded_qa(model=make_grader("mockllm/grader")),
        display="none",
    )
    assert rescored.samples is not None
    for i, s in enumerate(rescored.samples):
        assert s.model_usage["mockllm/model"].total_tokens == original_sample_tokens[i]
        assert s.model_usage["mockllm/grader"].total_tokens == 100
        score_events = [e for e in s.events if isinstance(e, ScoreEvent)]
        assert len(score_events) == 1
        assert score_events[0].model_usage is not None
        assert (
            score_events[0].model_usage["mockllm/model"].total_tokens
            == original_sample_tokens[i]
        )
        assert score_events[0].model_usage["mockllm/grader"].total_tokens == 100

    assert (
        rescored.stats.model_usage["mockllm/model"].total_tokens
        == original_stats_tokens
    )
    assert rescored.stats.model_usage["mockllm/grader"].total_tokens == 200

    # Rescoring with the same model name accumulates onto existing usage
    rescored_same = score(
        plain,
        model_graded_qa(model=make_grader("mockllm/model")),
        display="none",
    )
    assert rescored_same.samples is not None
    for i, s in enumerate(rescored_same.samples):
        assert (
            s.model_usage["mockllm/model"].total_tokens
            == original_sample_tokens[i] + 100
        )
    assert (
        rescored_same.stats.model_usage["mockllm/model"].total_tokens
        == original_stats_tokens + 200
    )


def test_score_records_grader_role_usage(tmp_path: pathlib.Path) -> None:
    from inspect_ai import Task, eval
    from inspect_ai.model import ModelUsage, get_model

    @scorer(metrics=[accuracy()])
    def role_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            await get_model(role="grader").generate("Grade this")
            return Score(value=1.0)

        return score

    out = ModelOutput.from_content("mockllm/grader", "ok")
    out.usage = ModelUsage(input_tokens=30, output_tokens=20, total_tokens=50)
    grader = get_model("mockllm/grader", custom_outputs=[out] * 2)

    plain = eval(
        Task(dataset=[Sample(input="2+2?", target="4")]),
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path),
    )[0]

    rescored = score(
        plain,
        role_scorer(),
        model_roles={"grader": grader},
        display="none",
    )
    assert rescored.samples is not None
    sample = rescored.samples[0]
    assert sample.role_usage["grader"].total_tokens == 50
    assert sample.model_usage["mockllm/grader"].total_tokens == 50
    score_events = [e for e in sample.events if isinstance(e, ScoreEvent)]
    assert len(score_events) == 1
    assert score_events[0].role_usage is not None
    assert score_events[0].role_usage["grader"].total_tokens == 50
    assert rescored.stats.role_usage["grader"].total_tokens == 50


async def test_score_accumulates_sample_model_fallbacks(
    tmp_path: pathlib.Path,
) -> None:
    """Rescoring keeps the sample's fallbacks and adds the grader's."""
    from inspect_ai.model import ModelFallback, get_model
    from inspect_ai.solver import Generate, Solver, solver

    def with_fallback(primary: str, backup: str, content: str) -> ModelOutput:
        output = ModelOutput.from_content(backup, content)
        output.fallback = ModelFallback(model=primary, fallback_model=backup)
        return output

    solver_model = get_model(
        "mockllm/solver",
        memoize=False,
        custom_outputs=[
            with_fallback("solver/primary", "solver/backup", "draft"),
            with_fallback("shared/primary", "shared/backup", "revision"),
            with_fallback("shared/primary", "shared/backup", "final"),
        ],
    )
    grader_model = get_model(
        "mockllm/grader",
        memoize=False,
        custom_outputs=[with_fallback("shared/primary", "shared/backup", "GRADE: C")],
    )

    @solver
    def three_turn_solver() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await get_model().generate("first")
            await get_model().generate("second")
            state.output = await get_model().generate("third")
            return state

        return solve

    @scorer(metrics=[accuracy()])
    def fallback_grader() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            result = await grader_model.generate("Grade")
            return Score(value=1.0 if "C" in result.completion else 0.0)

        return score

    plain = (
        await eval_async(
            Task(
                dataset=[Sample(id="s1", input="2+2?", target="4")],
                solver=three_turn_solver(),
            ),
            model=solver_model,
            log_dir=str(tmp_path),
        )
    )[0]
    assert plain.samples is not None
    expected_initial = [
        ModelFallback(model="solver/primary", fallback_model="solver/backup", count=1),
        ModelFallback(model="shared/primary", fallback_model="shared/backup", count=2),
    ]
    assert plain.samples[0].model_fallbacks == expected_initial

    rescored = await score_async(
        log=plain,
        scorers=[fallback_grader()],
        action="overwrite",
        display="none",
    )

    assert plain.samples[0].model_fallbacks == expected_initial
    assert rescored.samples is not None
    assert rescored.samples[0].model_fallbacks == [
        ModelFallback(model="solver/primary", fallback_model="solver/backup", count=1),
        ModelFallback(model="shared/primary", fallback_model="shared/backup", count=3),
    ]


def test_score_preserves_generate_config_precedence(tmp_path: pathlib.Path) -> None:
    from inspect_ai import Task, eval
    from inspect_ai.event import ModelEvent
    from inspect_ai.model import get_model

    @scorer(metrics=[accuracy()])
    def self_judge() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            await get_model().generate("Grade this answer.")
            return Score(value=1.0)

        return score

    def scorer_model_configs(log: EvalLog) -> list[GenerateConfig]:
        assert log.samples is not None
        events = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
        return [e.config for e in events]

    log = eval(
        Task(
            dataset=[Sample(input="2+2?", target="4")],
            scorer=self_judge(),
            config=GenerateConfig(temperature=0.0),
        ),
        model=get_model(
            "mockllm/model",
            config=GenerateConfig(temperature=0.9, top_p=0.5),
        ),
        display="none",
        log_dir=str(tmp_path),
    )[0]

    eval_configs = scorer_model_configs(log)
    assert len(eval_configs) == 2
    assert eval_configs[1].temperature == 0.0
    assert eval_configs[1].top_p == 0.5

    rescored = score(log, self_judge(), action="overwrite", display="none")
    rescore_configs = scorer_model_configs(rescored)
    assert len(rescore_configs) == 2
    assert rescore_configs[1].temperature == 0.0
    assert rescore_configs[1].top_p == 0.5

    override = score(
        log,
        self_judge(),
        action="overwrite",
        model=get_model("mockllm/model", config=GenerateConfig(temperature=0.4)),
        display="none",
    )
    override_configs = scorer_model_configs(override)
    assert len(override_configs) == 2
    assert override_configs[1].temperature == 0.4


async def _dict_scored_log(tmp_path: pathlib.Path, *, score: bool = True) -> EvalLog:
    """A two-sample log of a task whose scorers were passed as a dict."""
    task = Task(
        dataset=[
            Sample(input="a", target="a", id=1),
            Sample(input="b", target="b", id=2),
        ],
        scorer={"strict": match(location="end"), "loose": match(location="any")},
    )
    (log,) = await eval_async(
        task, model="mockllm/model", log_dir=str(tmp_path), score=score
    )
    return log


def _header_score_name_pairs(log: EvalLog) -> list[tuple[str, str | None]]:
    """Scorer name and recorded score name of each header scorer."""
    return [(s.name, s.score_name) for s in log.eval.scorers or []]


@pytest.mark.parametrize("scored", [True, False], ids=["scored", "unscored"])
async def test_score_keeps_score_names_of_dict_scored_eval(
    tmp_path: pathlib.Path, scored: bool
) -> None:
    """Scorers rebuilt from a dict-scored eval's header are rescored under its names."""
    log = await _dict_scored_log(tmp_path, score=scored)
    assert _header_score_name_pairs(log) == [("match", "strict"), ("match", "loose")]

    rebuilt = named_scorers_from_log_header(log, resolve_scorers(log))
    assert isinstance(rebuilt, dict)
    assert list(rebuilt) == ["strict", "loose"]

    rescored = await score_async(log, rebuilt, action="overwrite")
    assert _sample_score_keys(rescored) == [["strict", "loose"]] * 2
    assert [entry["name"] for entry in _score_entries(rescored)] == ["strict", "loose"]
    assert [r["scorer"] for r in _reductions(rescored)] == ["strict", "loose"]
    assert _header_score_name_pairs(rescored) == [
        ("match", "strict"),
        ("match", "loose"),
    ]


async def test_score_appends_to_dict_scored_eval(tmp_path: pathlib.Path) -> None:
    """Appended scorers can't take a dict-scored eval's names; a list gets its own."""
    log = await _dict_scored_log(tmp_path)

    with pytest.raises(ValueError, match="already in the log: strict"):
        await score_async(log, {"strict": match()}, action="append")

    appended = await score_async(log, [match()], action="append")
    assert _sample_score_keys(appended) == [["strict", "loose", "match"]] * 2
    assert [entry["name"] for entry in _score_entries(appended)] == [
        "strict",
        "loose",
        "match",
    ]
    assert _header_score_name_pairs(appended) == [
        ("match", "strict"),
        ("match", "loose"),
        ("match", "match"),
    ]


@pytest.mark.parametrize("extension", ["eval", "json"])
async def test_score_scorer_with_names_round_trip_and_rescore(
    tmp_path: pathlib.Path, extension: str
) -> None:
    """`scorer_with()` names work in `score_async()`, round-trip logs, and rescore."""
    log = await read_eval_log_async(LOG_SCORED)
    scored = await score_async(
        log,
        [
            scorer_with(match(location="end"), "accuracy_strict"),
            scorer_with(match(location="begin"), "accuracy_loose"),
        ],
        model="mockllm/model",
    )
    expected = ["match", "accuracy_strict", "accuracy_loose"]
    assert _sample_score_keys(scored) == [expected] * len(scored.samples or [])
    assert _header_score_name_pairs(scored) == [
        ("match", None),
        ("match", "accuracy_strict"),
        ("match", "accuracy_loose"),
    ]

    location = tmp_path / f"scorer_with.{extension}"
    await write_eval_log_async(scored, location)
    reloaded = await read_eval_log_async(location)
    recompute_metrics(reloaded)
    assert [entry["name"] for entry in _score_entries(reloaded)] == expected

    rebuilt = named_scorers_from_log_header(reloaded, resolve_scorers(reloaded))
    assert isinstance(rebuilt, dict)
    assert list(rebuilt) == expected
    rescored = await score_async(
        reloaded, rebuilt, action="overwrite", model="mockllm/model"
    )
    assert [entry["name"] for entry in _score_entries(rescored)] == expected


async def test_score_scorer_with_mixed_append_conflict_and_overwrite() -> None:
    """`scorer_with()` validates append conflicts, handles mixed lists, and supports overwrite."""
    log = await read_eval_log_async(LOG_SCORED)

    with pytest.raises(ValueError, match="already in the log: match"):
        await score_async(
            log,
            [scorer_with(match(location="begin"), "match")],
            model="mockllm/model",
            action="append",
        )

    with pytest.raises(ValueError, match="Duplicate score names: dup"):
        await score_async(
            log,
            [
                scorer_with(match(location="end"), "dup"),
                scorer_with(includes(), "dup"),
            ],
            model="mockllm/model",
        )

    mixed = await score_async(
        log,
        [match(location="end"), scorer_with(match(location="begin"), "loose")],
        model="mockllm/model",
        action="append",
    )
    assert [entry["name"] for entry in _score_entries(mixed)] == [
        "match",
        "match1",
        "loose",
    ]
    recompute_metrics(mixed)
    assert [entry["name"] for entry in _score_entries(mixed)] == [
        "match",
        "match1",
        "loose",
    ]

    overwritten = await score_async(
        log,
        scorer_with(match(location="begin"), "match"),
        model="mockllm/model",
        action="overwrite",
    )
    assert [entry["name"] for entry in _score_entries(overwritten)] == ["match"]
    assert _header_score_name_pairs(overwritten) == [("match", "match")]


@pytest.mark.parametrize("scored", [True, False], ids=["scored", "unscored"])
async def test_score_scorer_with_metrics_survive_resolve_and_rescore(
    tmp_path: pathlib.Path, scored: bool
) -> None:
    """`resolve_scorers()` preserves `scorer_with()` metric overrides (including empty) on rescore."""
    task = Task(
        dataset=[
            Sample(input="a", target="a", id=1),
            Sample(input="b", target="b", id=2),
        ],
        scorer=[
            scorer_with(match(location="end"), "strict_mean", metrics=[mean()]),
            scorer_with(match(location="any"), "loose_empty", metrics=[]),
        ],
    )
    (log,) = await eval_async(
        task, model="mockllm/model", log_dir=str(tmp_path), score=scored
    )
    assert log.eval.metrics is None
    assert _header_score_name_pairs(log) == [
        ("match", "strict_mean"),
        ("match", "loose_empty"),
    ]

    location = tmp_path / f"scorer_with_metrics_{scored}.eval"
    await write_eval_log_async(log, location)
    reloaded = await read_eval_log_async(location)

    rebuilt = named_scorers_from_log_header(reloaded, resolve_scorers(reloaded))
    assert isinstance(rebuilt, dict)
    assert list(rebuilt) == ["strict_mean", "loose_empty"]

    rescored = await score_async(reloaded, rebuilt, action="overwrite")
    assert _sample_score_keys(rescored) == [["strict_mean", "loose_empty"]] * 2
    assert [(s["name"], list(s["metrics"])) for s in _score_entries(rescored)] == [
        ("strict_mean", ["mean"]),
    ]
    assert rescored.eval.scorers is not None
    assert [s.score_name for s in rescored.eval.scorers] == [
        "strict_mean",
        "loose_empty",
    ]
    assert rescored.eval.scorers[1].metrics == []

    recompute_metrics(rescored)
    assert [(s["name"], list(s["metrics"])) for s in _score_entries(rescored)] == [
        ("strict_mean", ["mean"]),
    ]


async def test_resolve_scorers_loads_custom_task_file_metric_for_scorer_with(
    tmp_path: pathlib.Path,
) -> None:
    """`resolve_scorers()` imports the task file once when a recorded scorer metric isn't registered."""
    from inspect_ai._util.registry import _registry, registry_key

    metric_name = "scorer_with_rescore_custom_metric"
    task_file = tmp_path / "custom_scorer_with_metric_task.py"
    task_file.write_text(
        f"""
from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import Metric, SampleScore, match, metric, scorer_with


@metric
def {metric_name}() -> Metric:
    def compute(scores: list[SampleScore]) -> float:
        return 0.75

    return compute


@task
def custom_scorer_with_metric_task() -> Task:
    return Task(
        dataset=[Sample(input="a", target="a", id=1)],
        scorer=scorer_with(match(), "custom_m", metrics=[{metric_name}()]),
    )
""",
        encoding="utf-8",
    )

    try:
        (log,) = await eval_async(
            task_file.as_posix(),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )
        assert log.results is not None
        assert log.results.scores[0].metrics[metric_name].value == 0.75

        _registry.pop(registry_key("metric", metric_name), None)
        rebuilt = named_scorers_from_log_header(log, resolve_scorers(log))
        rescored = await score_async(log, rebuilt, action="overwrite")
        assert rescored.results is not None
        assert rescored.results.scores[0].name == "custom_m"
        assert rescored.results.scores[0].metrics[metric_name].value == 0.75
    finally:
        _registry.pop(registry_key("metric", metric_name), None)


def test_resolve_scorers_hf_does_not_trust_recorded_metrics_or_import_task_file(
    tmp_path: pathlib.Path,
) -> None:
    """HF `eval.yaml` scorers never import `task_file` or rebuild untrusted metric options."""
    from inspect_ai._eval.task.hf import HF_SCORER_METADATA
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalMetricDefinition,
        EvalScorer,
        EvalSpec,
    )

    marker = tmp_path / "imported.txt"
    task_file = tmp_path / "hostile_task.py"
    task_file.write_text(
        f"from pathlib import Path\nPath({marker.as_posix()!r}).write_text('ran')\n",
        encoding="utf-8",
    )

    log = EvalLog(
        eval=EvalSpec(
            created="2026-05-21T00:00:00+00:00",
            task="hf/example",
            task_file=task_file.as_posix(),
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
            scorers=[
                EvalScorer(
                    name="match",
                    options={},
                    metadata={HF_SCORER_METADATA: True},
                    metrics=[
                        EvalMetricDefinition(
                            name="accuracy",
                            options={
                                "to_float": {
                                    "type": "solver",
                                    "name": "generate",
                                    "params": {},
                                }
                            },
                        )
                    ],
                )
            ],
        )
    )

    rebuilt = resolve_scorers(log)
    assert len(rebuilt) == 1
    assert not marker.exists()


def test_resolve_scorers_canonical_metric_equality_skips_rewrap() -> None:
    """Unqualified default metric names with `options=None` match defaults without re-wrapping."""
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalMetricDefinition,
        EvalScorer,
        EvalSpec,
    )
    from inspect_ai.scorer._scorer_with import scorer_metrics_override

    log = EvalLog(
        eval=EvalSpec(
            created="2026-05-21T00:00:00+00:00",
            task="canon_test",
            dataset=EvalDataset(),
            model="mockllm/model",
            config=EvalConfig(),
            scorers=[
                EvalScorer(
                    name="match",
                    options={},
                    metrics=[
                        EvalMetricDefinition(name="accuracy"),
                        EvalMetricDefinition(name="stderr"),
                    ],
                )
            ],
        )
    )
    rebuilt = resolve_scorers(log)
    assert len(rebuilt) == 1
    assert scorer_metrics_override(rebuilt[0]) is None


@scorer(metrics=[accuracy()])
def cli_dynamic_scorer(tag: str = "v1") -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value="C")

    return scorer_with(score, name=f"cli_dynamic:{tag}")


async def test_score_cli_scorer_with_overwrite_append_and_metric_override(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI `inspect score` preserves `scorer_with()` on overwrite, appends dynamic factories, and respects `--metric`."""
    from inspect_ai._cli import score as score_cli
    from inspect_ai.log._log import EvalMetricDefinition

    monkeypatch.setattr(score_cli, "print_results", lambda *args, **kwargs: None)

    # 1. Dynamic @scorer factory: overwrite preserves name, append generates non-colliding name
    (dyn_log,) = await eval_async(
        Task(
            dataset=[Sample(input="a", target="a", id=1)],
            scorer=cli_dynamic_scorer("v1"),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )
    dyn_in = tmp_path / "dyn_in.eval"
    await write_eval_log_async(dyn_log, dyn_in)

    dyn_overwrite = tmp_path / "dyn_overwrite.eval"
    await score_cli.score(
        log_dir=str(tmp_path),
        log_file=dyn_in.as_posix(),
        scorer=None,
        s=(),
        metric=None,
        overwrite=True,
        action="overwrite",
        log_level=None,
        output_file=dyn_overwrite.as_posix(),
        model="mockllm/model",
    )
    overwritten = await read_eval_log_async(dyn_overwrite)
    assert [s["name"] for s in _score_entries(overwritten)] == ["cli_dynamic:v1"]

    dyn_append = tmp_path / "dyn_append.eval"
    await score_cli.score(
        log_dir=str(tmp_path),
        log_file=dyn_in.as_posix(),
        scorer=None,
        s=(),
        metric=None,
        overwrite=True,
        action="append",
        log_level=None,
        output_file=dyn_append.as_posix(),
        model="mockllm/model",
    )
    appended = await read_eval_log_async(dyn_append)
    assert [s["name"] for s in _score_entries(appended)] == [
        "cli_dynamic:v1",
        "cli_dynamic_scorer",
    ]

    # 2. Unavailable recorded scorer metric: `--metric` override and `--action append` still succeed
    (unavail_log,) = await eval_async(
        Task(
            dataset=[Sample(input="a", target="a", id=1)],
            scorer=scorer_with(match(), "strict", metrics=[mean()]),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )
    assert unavail_log.eval.scorers is not None
    unavail_log.eval.scorers[0].metrics = [
        EvalMetricDefinition(name="missing_pkg/nonexistent_metric")
    ]
    unavail_in = tmp_path / "unavail_in.eval"
    await write_eval_log_async(unavail_log, unavail_in)

    override_out = tmp_path / "override_out.eval"
    await score_cli.score(
        log_dir=str(tmp_path),
        log_file=unavail_in.as_posix(),
        scorer=None,
        s=(),
        metric=("accuracy",),
        overwrite=True,
        action="overwrite",
        log_level=None,
        output_file=override_out.as_posix(),
        model="mockllm/model",
    )
    overridden = await read_eval_log_async(override_out)
    assert [(s["name"], list(s["metrics"])) for s in _score_entries(overridden)] == [
        ("strict", ["accuracy"])
    ]

    append_out = tmp_path / "append_out.eval"
    await score_cli.score(
        log_dir=str(tmp_path),
        log_file=unavail_in.as_posix(),
        scorer=None,
        s=(),
        metric=None,
        overwrite=True,
        action="append",
        log_level=None,
        output_file=append_out.as_posix(),
        model="mockllm/model",
    )
    appended_unavail = await read_eval_log_async(append_out)
    assert [s["name"] for s in _score_entries(appended_unavail)] == ["strict", "match"]
