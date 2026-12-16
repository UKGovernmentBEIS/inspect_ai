from contextlib import contextmanager
from typing import Awaitable, Callable, Iterator, Literal

import anyio
import pytest
from test_helpers.limits import priced_models

from inspect_ai._eval.eval import eval
from inspect_ai._eval.task.task import Task
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai.agent import Agent, AgentState, agent, run
from inspect_ai.dataset._dataset import Sample
from inspect_ai.event._sample_limit import SampleLimitEvent
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.model import ChatMessageUser, ModelOutput, get_model
from inspect_ai.model._model_output import ModelUsage
from inspect_ai.solver._solver import Generate, solver
from inspect_ai.solver._task_state import TaskState
from inspect_ai.util._limit import (
    Limit,
    LimitExceededError,
    _combine_limit_errors,
    _CostLimit,
    _TokenLimit,
    _tree_root,
    _TurnLimit,
    apply_limits,
    check_limits,
    check_limits_at_exit,
    check_message_limit,
    check_token_limit,
    combined_limit_error,
    cost_limit,
    cost_limit_tree,
    entered_inside,
    first_or_combined_limit,
    limit_scope_marker,
    message_limit,
    record_model_cost,
    record_model_usage,
    record_turn,
    sample_limits,
    suspend_token_limit,
    time_limit,
    token_limit,
    token_limit_tree,
    turn_limit,
    working_limit,
)
from inspect_ai.util._sandbox.service import find_control_flow


def test_can_use_deprecated_sample_limit_exceeded_error() -> None:
    # SampleLimitExceededError is deprecated in favour of LimitExceededError.
    from inspect_ai.solver import SampleLimitExceededError  # type: ignore

    try:
        with token_limit(1):
            record_model_usage(ModelUsage(total_tokens=10))
            check_token_limit()
        pytest.fail("Expected SampleLimitExceededError")
    except SampleLimitExceededError as exc_info:
        assert exc_info.__class__ == LimitExceededError
        assert exc_info.type == "token"


@pytest.mark.parametrize(
    "value, expected",
    [
        # ints do not have decimal places
        (1, "1"),
        # floats have 2 decimal places
        (1.2345, "1.23"),
        # Thousand separators for both ints and floats
        (200_000, "200,000"),
        (200_000.0, "200,000.00"),
        # Negative numbers
        (-3, "-3"),
        (-3.4567, "-3.46"),
    ],
)
def test_limit_exceeded_error_string_format(value: int | float, expected: str) -> None:
    error = LimitExceededError(type="token", value=value, limit=value)

    assert error.limit_str == expected
    assert error.value_str == expected


def test_apply_limits_empty() -> None:
    with apply_limits([]) as limit_scope:
        pass

    assert limit_scope.limit_error is None


def test_apply_limits_catch_errors_true() -> None:
    limit = token_limit(10)
    with apply_limits([limit], catch_errors=True) as limit_scope:
        record_model_usage(ModelUsage(total_tokens=11))
        check_token_limit()

    assert limit_scope.limit_error is not None
    assert limit_scope.limit_error.source is limit


def test_apply_limits_catch_errors_false() -> None:
    with pytest.raises(LimitExceededError) as exc_info:
        with apply_limits([token_limit(10)], catch_errors=False) as limit_scope:
            record_model_usage(ModelUsage(total_tokens=11))
            check_token_limit()

    # Despite not catching the error, we still have a reference to it.
    assert limit_scope.limit_error is exc_info.value


def test_apply_limits_not_checked_once_closed() -> None:
    with apply_limits([token_limit(10), message_limit(10)]) as limit_scope:
        pass

    # Check that the limits no longer apply.
    record_model_usage(ModelUsage(total_tokens=11))
    check_token_limit()
    check_message_limit(11, raise_for_equal=False)

    assert limit_scope.limit_error is None


def test_apply_limits_not_exceeded() -> None:
    with apply_limits([token_limit(10)]) as limit_scope:
        pass

    assert limit_scope.limit_error is None


def test_apply_limits_parent_exceeded() -> None:
    with apply_limits([token_limit(10)], catch_errors=True) as parent_scope:
        with apply_limits([token_limit(100)], catch_errors=True) as child_scope:
            record_model_usage(ModelUsage(total_tokens=11))
            check_token_limit()

    assert parent_scope.limit_error is not None
    assert child_scope.limit_error is None


def test_apply_limits_child_exceeded() -> None:
    with apply_limits([token_limit(100)], catch_errors=True) as parent_scope:
        with apply_limits([token_limit(10)], catch_errors=True) as child_scope:
            record_model_usage(ModelUsage(total_tokens=11))
            check_token_limit()

    assert parent_scope.limit_error is None
    assert child_scope.limit_error is not None


def test_apply_limits_handles_error_without_source() -> None:
    with pytest.raises(LimitExceededError):
        with apply_limits([token_limit(10), message_limit(10)]) as limit_scope:
            raise LimitExceededError(type="token", value=11, limit=10)

    assert limit_scope.limit_error is None


@pytest.mark.anyio
async def test_apply_limits_handles_time_limit() -> None:
    # Verifying that apply_limits() catches LimitExceededError even when it is raised
    # by the closing of its ExitStack.
    # Unlike other limits, the time_limit() uses anyio to cancel the scope within the
    # context manager, meaning the LimitExceededError is only raised when exiting the
    # limit context manager (as a result of a CancelledError).
    with apply_limits([time_limit(0.1)], catch_errors=True) as limit_scope:
        await anyio.sleep(0.5)

    assert limit_scope.limit_error is not None


@pytest.mark.anyio
async def test_apply_limits_handles_working_limit() -> None:
    limit = working_limit(0.1)
    with apply_limits([limit], catch_errors=True) as limit_scope:
        await anyio.sleep(0.5)

    assert limit_scope.limit_error is not None
    assert limit_scope.limit_error.type == "working"
    assert limit_scope.limit_error.source is limit


def test_get_sample_limits_when_no_sample_running() -> None:
    with pytest.raises(RuntimeError):
        sample_limits()


def test_get_sample_limits_within_eval() -> None:
    @solver
    def test_solver():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            record_model_usage(ModelUsage(total_tokens=40))
            limits = sample_limits()
            assert limits.message.limit == 10
            assert limits.token.limit == 100
            assert limits.token.remaining == 60
            assert limits.token.usage == 40
            assert limits.time.limit == 1_000
            assert limits.time.usage > 0
            assert limits.working.limit == 10_000
            assert limits.working.usage > 0
            assert limits.cost.limit is None

            # Verify that we still get the sample level limits when a scoped limit is active
            with token_limit(1):
                assert sample_limits().token.limit == 100

            return state

        return solve

    task = Task(
        dataset=[Sample(input="Say Hello")],
        solver=test_solver(),
        message_limit=10,
        token_limit=100,
        time_limit=1_000,
        working_limit=10_000,
    )

    log = eval(task, model="mockllm/model")[0]

    # Assertion failures in the solver will manifest as a failed eval.
    assert log.status == "success"


def _limit_events(transcript: Transcript) -> list[tuple[str, float | None]]:
    return sorted(
        (event.type, event.limit)
        for event in transcript.events
        if isinstance(event, SampleLimitEvent)
    )


def _error(
    limit: Limit, type: Literal["token", "cost", "message", "time"] = "token"
) -> LimitExceededError:
    return LimitExceededError(type, value=2, limit=1, source=limit)


@pytest.mark.parametrize("outer", ["cost", "token"])
def test_one_check_raises_every_limit_reached_earliest_entered_first(
    outer: str,
) -> None:
    transcript = Transcript()
    init_transcript(transcript)
    with (
        cost_limit(1.0) if outer == "cost" else token_limit(5) as first,
        token_limit(5) if outer == "cost" else cost_limit(1.0) as second,
    ):
        record_model_usage(ModelUsage(total_tokens=10))
        record_model_cost(2.0)
        with pytest.raises(LimitExceededError) as exc_info:
            check_limits()

    error = exc_info.value
    assert [limit.source for limit in error.limits] == [first, second]
    primary = error.limits[0]
    assert (error.type, error.value, error.limit, error.message, error.source) == (
        primary.type,
        primary.value,
        primary.limit,
        primary.message,
        primary.source,
    )
    assert error.type == outer
    # each limit that raised has its own event
    assert _limit_events(transcript) == [("cost", 1.0), ("token", 5)]


def test_one_limit_reached_raises_its_own_error() -> None:
    with cost_limit(1.0), token_limit(5) as token:
        record_model_usage(ModelUsage(total_tokens=10))
        with pytest.raises(LimitExceededError) as exc_info:
            check_limits()

    assert exc_info.value.source is token
    assert exc_info.value.limits == [exc_info.value]


def test_turn_limit_outer_to_a_token_limit_comes_first() -> None:
    with turn_limit(1) as turns, token_limit(5) as tokens:
        record_model_usage(ModelUsage(total_tokens=10))
        record_turn()
        record_turn()
        with pytest.raises(LimitExceededError) as exc_info:
            check_limits()

    assert [limit.source for limit in exc_info.value.limits] == [turns, tokens]
    assert exc_info.value.type == "turn"


def test_record_turn_records_without_checking() -> None:
    with turn_limit(0) as limit:
        record_turn()
        assert limit.usage == 1
        with pytest.raises(LimitExceededError):
            check_limits()


def test_check_before_a_call_raises_reached_limits() -> None:
    with token_limit(5) as tokens, turn_limit(1) as turns:
        record_model_usage(ModelUsage(total_tokens=5))
        record_turn()
        # at the budget: not exceeded after a call
        check_limits()
        # but refused before one
        with pytest.raises(LimitExceededError) as exc_info:
            check_limits(raise_for_equal=True)

    assert [limit.source for limit in exc_info.value.limits] == [tokens, turns]
    assert all(
        limit.message.startswith(("Token limit reached", "Turn limit reached"))
        for limit in exc_info.value.limits
    )


def test_check_skips_suspended_kinds() -> None:
    with cost_limit(1.0) as cost, token_limit(5):
        record_model_usage(ModelUsage(total_tokens=10))
        record_model_cost(2.0)
        with suspend_token_limit(), pytest.raises(LimitExceededError) as exc_info:
            check_limits()

    assert exc_info.value.limits == [exc_info.value]
    assert exc_info.value.source is cost


def test_sample_token_and_cost_limits_keep_entry_order() -> None:
    @solver
    def one_call():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            return await generate(state)

        return solve

    output = ModelOutput.from_content("mockllm/model", "hello")
    output.usage = ModelUsage(input_tokens=1, output_tokens=1, total_tokens=2)
    # $1 per million tokens: the call's 2 tokens cost $0.000002
    with priced_models({"model": 1.0}):
        log = eval(
            Task(
                dataset=[Sample(input="Say hello")],
                solver=one_call(),
                token_limit=1,
                cost_limit=0.000001,
            ),
            model=get_model("mockllm/model", custom_outputs=[output]),
        )[0]

    assert log.samples
    sample = log.samples[0]
    assert sample.limit is not None and sample.limit.type == "token"
    events = [e.type for e in sample.events if isinstance(e, SampleLimitEvent)]
    assert sorted(events) == ["cost", "token"]


async def test_combined_error_flattens_dedupes_and_orders_by_entry() -> None:
    with (
        message_limit(10) as message,
        token_limit(5) as token,
        time_limit(None) as time,
    ):
        pass
    message_error = _error(message, "message")
    token_error = _error(token)
    time_error = _error(time, "time")
    custom_error = LimitExceededError("custom", value=1, limit=1)
    combined_member = combined_limit_error(
        ExceptionGroup("member", [custom_error, message_error])
    )
    assert combined_member is not None
    group = ExceptionGroup(
        "group",
        [
            time_error,
            ExceptionGroup("nested", [token_error, RuntimeError("boom")]),
            combined_member,
            # the same limit again
            _error(token),
        ],
    )

    combined = combined_limit_error(group)

    assert combined is not None
    # entry order whatever the kind, then the limits with no entry number
    # in the order they arrived; each limit once
    assert combined.limits == [message_error, token_error, time_error, custom_error]
    assert combined.type == "message" and combined.source is message
    # the members' histories stay reachable
    assert combined.__cause__ is group


def test_combined_error_of_no_limits_one_limit_or_a_limit_error() -> None:
    with token_limit(5) as token, cost_limit(1.0) as cost_limit_node:
        pass
    error = _error(token)

    assert combined_limit_error(ExceptionGroup("g", [RuntimeError("boom")])) is None
    assert combined_limit_error(error) is error
    combined = combined_limit_error(
        ExceptionGroup("g", [error, _error(cost_limit_node, "cost")])
    )
    assert combined is not None
    # a combined error is returned unchanged
    assert combined_limit_error(combined) is combined
    group = ExceptionGroup("g", [error, ValueError()])
    single = combined_limit_error(group)
    assert single is not None
    assert single.limits == [error]
    assert (single.type, single.value, single.limit, single.source) == (
        "token",
        2,
        1,
        token,
    )
    assert single.__cause__ is group


@pytest.mark.parametrize("reducer", [combined_limit_error, first_or_combined_limit])
@pytest.mark.parametrize("history", ["group", "duplicate"])
def test_reducing_to_one_limit_keeps_a_termination_in_the_history(
    reducer: Callable[[BaseException], BaseException | None], history: str
) -> None:
    with token_limit(1) as token:
        pass
    first = _error(token)
    termination = TerminateSampleError("stop")
    if history == "group":
        # the termination is the group wrapper's context, not a leaf's
        group = ExceptionGroup("limits", [first])
        group.__context__ = termination
    else:
        # it is the cause of a second error from the same limit, which the
        # reduction drops
        second = _error(token)
        second.__cause__ = termination
        group = ExceptionGroup("limits", [first, second])
    assert find_control_flow(group) is termination

    reduced = reducer(group)

    assert isinstance(reduced, LimitExceededError)
    assert reduced.limits == [first]
    assert find_control_flow(reduced) is termination


def test_a_combined_error_keeps_a_members_history() -> None:
    with token_limit(5) as token, cost_limit(1.0) as cost:
        pass
    # a member raised from a termination, combined after its handler returned
    try:
        try:
            raise TerminateSampleError("stop")
        except TerminateSampleError as termination:
            raise _error(token) from termination
    except LimitExceededError as ex:
        raised_from = ex

    combined = LimitExceededError(
        "token", value=2, limit=1, source=token, limits=[raised_from, _error(cost)]
    )

    assert isinstance(find_control_flow(combined), TerminateSampleError)


def test_a_combined_error_keeps_a_combined_members_own_history() -> None:
    with token_limit(5) as token, cost_limit(1.0) as cost:
        pass
    member = _error(token)
    nested = LimitExceededError(
        "token", value=2, limit=1, source=token, limits=[member]
    )
    nested.__context__ = TerminateSampleError("stop")
    cost_error = _error(cost)

    combined = LimitExceededError(
        "token", value=2, limit=1, source=token, limits=[nested, cost_error]
    )

    assert combined.limits == [member, cost_error]
    assert isinstance(find_control_flow(combined), TerminateSampleError)


def test_combining_keeps_a_dropped_duplicates_history() -> None:
    with token_limit(5) as token:
        pass
    first = _error(token)
    # a second error from the same limit, which the combination drops
    duplicate = _error(token)
    duplicate.__cause__ = TerminateSampleError("stop")

    combined = _combine_limit_errors([first, duplicate])

    assert combined is not None
    assert combined.limits == [first]
    assert isinstance(find_control_flow(combined), TerminateSampleError)
    # one error alone is returned as it is
    assert _combine_limit_errors([first]) is first


def test_entry_numbers_survive_exit() -> None:
    with token_limit(5) as first:
        pass
    with message_limit(5) as second:
        pass

    combined = combined_limit_error(
        ExceptionGroup("g", [_error(second, "message"), _error(first)])
    )

    assert combined is not None
    assert [limit.source for limit in combined.limits] == [first, second]


def test_first_or_combined_limit_reduces_a_group() -> None:
    with cost_limit(1.0) as outer, token_limit(5) as inner:
        pass
    outer_error = _error(outer, "cost")
    inner_error = _error(inner)
    leading = RuntimeError("boom")

    # a leading non-limit error decides
    assert (
        first_or_combined_limit(ExceptionGroup("g", [leading, inner_error])) is leading
    )
    # a leading limit brings every limit in the group
    reduced = first_or_combined_limit(
        ExceptionGroup("g", [ExceptionGroup("n", [inner_error]), outer_error])
    )
    assert isinstance(reduced, LimitExceededError)
    assert reduced.limits == [outer_error, inner_error]
    # an error that is not a group is unchanged
    assert first_or_combined_limit(inner_error) is inner_error


async def test_limits_record_the_scopes_they_were_entered_inside() -> None:
    def every_kind() -> list[Limit]:
        return [
            token_limit(1),
            cost_limit(1),
            message_limit(1),
            turn_limit(1),
            time_limit(None),
            working_limit(None),
        ]

    entered: dict[str, list[Limit]] = {}
    markers: dict[str, object] = {}

    async def enter(name: str) -> None:
        with limit_scope_marker() as marker:
            markers[name] = marker
            limits = every_kind()
            for limit in limits:
                with limit:
                    pass
            entered[name] = limits

    with limit_scope_marker() as outer:
        async with anyio.create_task_group() as tg:
            tg.start_soon(enter, "a")
            tg.start_soon(enter, "b")

    for name, sibling in (("a", "b"), ("b", "a")):
        for limit in entered[name]:
            assert entered_inside(limit, markers[name])
            assert entered_inside(limit, outer)
            assert not entered_inside(limit, markers[sibling])


def test_apply_limits_marks_the_limits_entered_inside_it() -> None:
    own = token_limit(10)
    with apply_limits([own]) as scope:
        assert scope._marker is not None
        with cost_limit(1) as inside:
            pass
    with cost_limit(1) as outside:
        pass

    assert entered_inside(own, scope._marker)
    assert entered_inside(inside, scope._marker)
    assert not entered_inside(outside, scope._marker)


def test_per_kind_views_are_unchanged() -> None:
    with token_limit(10) as outer, cost_limit(1), token_limit(5) as inner:
        assert token_limit_tree.get() is inner
        assert _tree_root(token_limit_tree) is outer
        assert inner.parent is outer
        assert isinstance(cost_limit_tree.get(), Limit)


_ReachedNode = _TokenLimit | _CostLimit | _TurnLimit

# token node kinds: (limit type, the usage field it meters)
_TOKEN_KINDS = {
    "token_all": ("all", "total_tokens"),
    "token_output": ("output", "output_tokens"),
    "token_formula": ("input + output", "input_tokens"),
}


@contextmanager
def _reached_node(
    kind: str, usage: Literal["below", "at", "over"], limited: bool = True
) -> Iterator[_ReachedNode]:
    """Enter a node of `kind` with usage below, at or over its budget of 5 (or $1)."""
    amount = {"below": 4, "at": 5, "over": 6}[usage]
    node: _ReachedNode
    if kind == "cost":
        node = _CostLimit(1.0 if limited else None)
    elif kind == "turn":
        node = _TurnLimit(5 if limited else None)
    else:
        node = _TokenLimit(5 if limited else None, type=_TOKEN_KINDS[kind][0])
    with node:
        if isinstance(node, _CostLimit):
            node.record(amount / 5)
        elif isinstance(node, _TurnLimit):
            for _ in range(amount):
                node.record()
        else:
            node.record(ModelUsage.model_validate({_TOKEN_KINDS[kind][1]: amount}))
        yield node


_REACHED_KINDS = [*_TOKEN_KINDS, "cost", "turn"]


@pytest.mark.parametrize("kind", _REACHED_KINDS)
@pytest.mark.parametrize(
    "usage,raise_for_equal,reached",
    [
        ("below", False, False),
        ("below", True, False),
        ("at", False, False),
        ("at", True, True),
        ("over", False, True),
        ("over", True, True),
    ],
)
def test_reached_returns_the_error_check_self_raises_without_an_event(
    kind: str,
    usage: Literal["below", "at", "over"],
    raise_for_equal: bool,
    reached: bool,
) -> None:
    transcript = Transcript()
    init_transcript(transcript)
    with _reached_node(kind, usage) as node:
        error = node._reached(raise_for_equal)
        assert _limit_events(transcript) == []

        if not reached:
            assert error is None
            node._check_self(raise_for_equal)
            assert _limit_events(transcript) == []
            return

        assert error is not None
        with pytest.raises(LimitExceededError) as exc_info:
            node._check_self(raise_for_equal)
    raised = exc_info.value
    assert (error.type, error.value, error.limit, error.message, error.source) == (
        raised.type,
        raised.value,
        raised.limit,
        raised.message,
        raised.source,
    )
    assert error.source is node
    assert error.type == kind.split("_")[0]
    # `_check_self()` still logs exactly one event for its raise
    events = [e for e in transcript.events if isinstance(e, SampleLimitEvent)]
    assert [(e.type, e.limit, e.message) for e in events] == [
        (raised.type, raised.limit, raised.message)
    ]


@pytest.mark.parametrize("kind", _REACHED_KINDS)
@pytest.mark.parametrize("raise_for_equal", [False, True])
def test_reached_returns_none_without_a_limit(kind: str, raise_for_equal: bool) -> None:
    with _reached_node(kind, "over", limited=False) as node:
        assert node._reached(raise_for_equal) is None


@pytest.mark.parametrize("kind", _REACHED_KINDS)
def test_check_self_raises_the_budget_a_subscriber_sets_during_its_event(
    kind: str,
) -> None:
    transcript = Transcript()
    init_transcript(transcript)
    with _reached_node(kind, "over") as node:
        original = node.limit
        retuned = 2.0 if isinstance(node, _CostLimit) else 10

        def retune(event: object) -> None:
            if not isinstance(event, SampleLimitEvent):
                return
            if isinstance(node, _CostLimit):
                node.limit = 2.0
            else:
                node.limit = 10

        transcript._subscribe(retune)
        probe = node._reached()
        assert probe is not None
        with pytest.raises(LimitExceededError) as exc_info:
            node._check_self()

    events = [e for e in transcript.events if isinstance(e, SampleLimitEvent)]
    assert [(e.limit, e.message) for e in events] == [(original, probe.message)]
    assert exc_info.value.limit == retuned
    assert exc_info.value.message == probe.message


@pytest.mark.parametrize("cleared", ["token", "cost", "turn"])
def test_check_fails_when_a_subscriber_clears_a_budget_during_its_event(
    cleared: str,
) -> None:
    transcript = Transcript()
    init_transcript(transcript)
    with (
        token_limit(5) as tokens,
        cost_limit(1.0) as cost,
        turn_limit(1) as turns,
    ):
        nodes = {"token": tokens, "cost": cost, "turn": turns}

        def clear(event: object) -> None:
            node = nodes[cleared]
            assert isinstance(node, (_TokenLimit, _CostLimit, _TurnLimit))
            if isinstance(event, SampleLimitEvent) and event.type == cleared:
                node.limit = None

        transcript._subscribe(clear)
        record_model_usage(ModelUsage(total_tokens=10))
        record_model_cost(2.0)
        record_turn()
        record_turn()
        with pytest.raises(TypeError):
            check_limits()

    # the check stops at the cleared limit: later kinds log no event
    events = [e.type for e in transcript.events if isinstance(e, SampleLimitEvent)]
    kinds = list(nodes)
    assert events == kinds[: kinds.index(cleared) + 1]


def test_reached_raises_a_formula_evaluation_error_without_an_event() -> None:
    transcript = Transcript()
    init_transcript(transcript)
    with _TokenLimit(10, type="output / (input - input)") as node:
        node.record(ModelUsage(input_tokens=5, output_tokens=5))
        with pytest.raises(ValueError):
            node._reached()
        with pytest.raises(ValueError):
            node._check_self()

    assert _limit_events(transcript) == []


def test_exit_check_raises_the_owners_exceeded_limits() -> None:
    with token_limit(5):
        record_model_usage(ModelUsage(total_tokens=10))
        with (
            token_limit(5) as token,
            cost_limit(1.0) as cost,
            turn_limit(1) as turns,
            message_limit(1) as message,
        ):
            record_model_usage(ModelUsage(total_tokens=6))
            record_model_cost(1.0)
            record_turn()
            record_turn()
            own: list[Limit] = [token, cost, turns, message]
            with pytest.raises(LimitExceededError) as exc_info:
                check_limits_at_exit(own)

            # suspended kinds are skipped
            with suspend_token_limit(), pytest.raises(LimitExceededError) as suspended:
                check_limits_at_exit(own)

    # the cost limit is at its budget, not past it; the outer token limit is
    # not the owner's
    assert [limit.source for limit in exc_info.value.limits] == [token, turns]
    assert suspended.value.source is turns


async def test_exit_check_skips_time_and_working_limits() -> None:
    with time_limit(60) as time, working_limit(60) as working, token_limit(10) as token:
        record_model_usage(ModelUsage(total_tokens=10))
        check_limits_at_exit([time, working, token])


def _agent_running(body: Callable[[AgentState], Awaitable[None]]) -> Agent:
    @agent(name="limited")
    def limited() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            await body(state)
            return state

        return execute

    return limited()


def _spend_tokens(tokens: int) -> None:
    record_model_usage(ModelUsage(total_tokens=tokens))
    check_limits()


async def _spend_in_a_task_group(tokens: int) -> None:
    async def spend() -> None:
        _spend_tokens(tokens)

    async with anyio.create_task_group() as tg:
        tg.start_soon(spend)


async def test_run_returns_its_limit_raised_in_a_task_group() -> None:
    own = token_limit(10)

    async def body(state: AgentState) -> None:
        await _spend_in_a_task_group(11)

    _, error = await run(_agent_running(body), "hi", limits=[own])

    assert error is not None
    assert error.source is own


@pytest.mark.parametrize("other", ["enclosing_cost", "sample_message", "sourceless"])
async def test_run_passes_a_group_with_a_limit_it_does_not_cover(other: str) -> None:
    own = token_limit(10)
    with cost_limit(1.0) as outer_cost, message_limit(2) as outer_message:
        pass
    other_error = {
        "enclosing_cost": _error(outer_cost, "cost"),
        "sample_message": _error(outer_message, "message"),
        "sourceless": LimitExceededError("custom", value=1, limit=1),
    }[other]
    group = ExceptionGroup("g", [_error(own), other_error])

    async def body(state: AgentState) -> None:
        raise group

    with pytest.raises(ExceptionGroup) as exc_info:
        await run(_agent_running(body), "hi", limits=[own])

    assert exc_info.value is group


async def test_run_catches_its_limit_with_one_entered_inside_it() -> None:
    own_token = token_limit(10)
    own_cost = cost_limit(1.0)
    inner: list[Limit] = []

    async def body(state: AgentState) -> None:
        with cost_limit(0.5) as inner_cost:
            inner.append(inner_cost)
            raise ExceptionGroup("g", [_error(own_token), _error(inner_cost, "cost")])

    _, error = await run(_agent_running(body), "hi", limits=[own_token, own_cost])

    assert error is not None
    assert [limit.source for limit in error.limits] == [own_token, inner[0]]


@pytest.mark.parametrize("kind", ["token", "cost"])
async def test_run_returns_a_limit_entered_inside_it(kind: str) -> None:
    inner: list[Limit] = []

    async def body(state: AgentState) -> None:
        with token_limit(1) if kind == "token" else cost_limit(1.0) as limit:
            inner.append(limit)
            record_model_usage(ModelUsage(total_tokens=2))
            record_model_cost(2.0)
            check_limits()

    _, error = await run(_agent_running(body), "hi", limits=[token_limit(10)])

    assert error is not None
    assert error.source is inner[0]


async def test_run_returns_the_combined_error_of_one_call() -> None:
    own = token_limit(10)
    inner: list[Limit] = []

    async def body(state: AgentState) -> None:
        with cost_limit(1.0) as inner_cost:
            inner.append(inner_cost)
            record_model_usage(ModelUsage(total_tokens=11))
            record_model_cost(2.0)
            check_limits()

    _, error = await run(_agent_running(body), "hi", limits=[own])

    assert error is not None
    assert error.source is own
    assert [limit.source for limit in error.limits] == [own, inner[0]]


@pytest.mark.parametrize("kind", ["time", "working"])
async def test_run_returns_a_time_or_working_limit_entered_inside_it(
    kind: str,
) -> None:
    inner: list[Limit] = []

    async def body(state: AgentState) -> None:
        if kind == "time":
            with time_limit(0.01) as limit:
                inner.append(limit)
                await anyio.sleep(1)
        else:
            with working_limit(60) as limit:
                inner.append(limit)
                raise LimitExceededError("working", value=61, limit=60, source=limit)

    _, error = await run(_agent_running(body), "hi", limits=[token_limit(10)])

    assert error is not None
    assert error.type == kind
    assert error.source is inner[0]


@pytest.mark.parametrize("limits", ["time", "empty", "none"])
@pytest.mark.parametrize("where", ["own_task", "child_task"])
async def test_run_catches_a_limit_entered_in_the_agent_unless_limits_is_none(
    limits: str, where: str
) -> None:
    run_limits: list[Limit] | None = (
        [time_limit(60)] if limits == "time" else [] if limits == "empty" else None
    )

    async def enter_and_spend() -> None:
        with token_limit(1):
            _spend_tokens(2)

    async def body(state: AgentState) -> None:
        if where == "own_task":
            await enter_and_spend()
        else:
            async with anyio.create_task_group() as tg:
                tg.start_soon(enter_and_spend)

    if run_limits is None:
        with pytest.raises((LimitExceededError, ExceptionGroup)):
            await run(_agent_running(body), "hi")
    else:
        _, error = await run(_agent_running(body), "hi", limits=run_limits)
        assert error is not None and error.type == "token"


async def test_run_passes_a_sibling_tasks_limit() -> None:
    sibling_errors: list[LimitExceededError] = []

    async def sibling() -> None:
        with token_limit(1):
            try:
                _spend_tokens(2)
            except LimitExceededError as ex:
                sibling_errors.append(ex)

    async def body(state: AgentState) -> None:
        raise sibling_errors[0]

    with token_limit(100):
        async with anyio.create_task_group() as tg:
            tg.start_soon(sibling)
        with pytest.raises(LimitExceededError) as exc_info:
            await run(_agent_running(body), "hi", limits=[])

    assert exc_info.value is sibling_errors[0]


async def test_run_returns_its_limit_swallowed_in_the_agent() -> None:
    own = token_limit(10)

    async def body(state: AgentState) -> None:
        try:
            _spend_tokens(11)
        except LimitExceededError:
            pass
        state.messages.append(ChatMessageUser(content="after"))

    state, error = await run(_agent_running(body), "hi", limits=[own])

    # found by the exit check; the agent's state is returned
    assert error is not None and error.source is own
    assert state.messages[-1].text == "after"


async def test_run_keeps_an_error_raised_after_a_swallowed_limit() -> None:
    async def body(state: AgentState) -> None:
        try:
            _spend_tokens(11)
        except LimitExceededError:
            pass
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await run(_agent_running(body), "hi", limits=[token_limit(10)])


async def test_run_leaves_an_enclosing_limit_swallowed_in_the_agent() -> None:
    async def body(state: AgentState) -> None:
        try:
            _spend_tokens(11)
        except LimitExceededError:
            pass

    with token_limit(10) as sample:
        _, error = await run(_agent_running(body), "hi", limits=[token_limit(100)])
        assert error is None
        # the caller's next call is refused with it
        with pytest.raises(LimitExceededError) as exc_info:
            check_limits(raise_for_equal=True)

    assert exc_info.value.source is sample


def test_plain_block_refuses_the_next_call_and_has_no_exit_check() -> None:
    with token_limit(10) as limit:
        try:
            _spend_tokens(11)
        except LimitExceededError:
            pass
        with pytest.raises(LimitExceededError) as exc_info:
            check_limits(raise_for_equal=True)
        assert exc_info.value.source is limit
    # the block's close raised nothing


@pytest.mark.parametrize("other", ["time", "working"])
async def test_apply_limits_exit_check_skips_its_time_and_working_limits(
    other: str,
) -> None:
    other_limit = time_limit(60) if other == "time" else working_limit(60)
    with apply_limits([other_limit, token_limit(10)], catch_errors=True) as scope:
        record_model_usage(ModelUsage(total_tokens=10))

    assert scope.limit_error is None


def test_apply_limits_exit_check_raises_unless_catching() -> None:
    own = token_limit(10)
    with pytest.raises(LimitExceededError) as exc_info:
        with apply_limits([own]) as scope:
            record_model_usage(ModelUsage(total_tokens=11))

    assert exc_info.value.source is own
    assert scope.limit_error is exc_info.value


async def test_run_passes_a_group_of_its_limit_and_an_unexpected_error() -> None:
    own = token_limit(10)
    group = ExceptionGroup(
        "g", [ExceptionGroup("nested", [_error(own), ValueError("boom")])]
    )

    async def body(state: AgentState) -> None:
        raise group

    with pytest.raises(ExceptionGroup) as exc_info:
        await run(_agent_running(body), "hi", limits=[own])

    assert exc_info.value is group


@pytest.mark.parametrize("other", ["enclosing_cost", "sourceless"])
async def test_run_passes_a_combined_error_with_a_limit_it_does_not_cover(
    other: str,
) -> None:
    own = token_limit(10)
    with cost_limit(1.0) as outer_cost:
        pass
    other_error = (
        _error(outer_cost, "cost")
        if other == "enclosing_cost"
        else LimitExceededError("custom", value=1, limit=1)
    )

    combined = _combine_limit_errors([_error(own), other_error])
    assert combined is not None and len(combined.limits) == 2
    raised: LimitExceededError = combined

    async def body(state: AgentState) -> None:
        raise raised

    with pytest.raises(LimitExceededError) as exc_info:
        await run(_agent_running(body), "hi", limits=[own])

    assert exc_info.value is combined


async def test_run_returns_its_cost_limit_swallowed_in_the_agent() -> None:
    own = cost_limit(1.0)

    async def body(state: AgentState) -> None:
        record_model_cost(2.0)
        try:
            check_limits()
        except LimitExceededError:
            pass

    _, error = await run(_agent_running(body), "hi", limits=[own])

    assert error is not None and error.source is own


def test_apply_limits_exit_check_raises_a_swallowed_cost_limit() -> None:
    own = cost_limit(1.0)
    with pytest.raises(LimitExceededError) as exc_info:
        with apply_limits([own]) as scope:
            record_model_cost(2.0)
            try:
                check_limits()
            except LimitExceededError:
                pass

    assert exc_info.value.source is own
    assert scope.limit_error is exc_info.value
