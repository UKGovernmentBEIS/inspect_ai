# does get_model actually use the default task generate config?
# does it successfully override?

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.event._subtask import SubtaskEvent
from inspect_ai.model import ModelOutput
from inspect_ai.scorer import match
from inspect_ai.solver import Generate, TaskState, generate, solver
from inspect_ai.util._store import store
from inspect_ai.util._subtask import subtask


@subtask
async def times_two(input: int) -> int:
    assert store().get("x", 0) == 0
    store().set("x", 84)
    return input * 2


def test_subtask():
    @solver
    def subtask_solver():
        async def solve(state: TaskState, generate: Generate):
            state.store.set("x", 42)
            # call twice so times_two can verify that state is reset
            result = await times_two(int(state.input_text))
            result = await times_two(int(state.input_text))
            state.output = ModelOutput.from_content(state.model.name, str(result))
            return state

        return solve

    task = Task(
        dataset=[
            Sample(input="1", target="2"),
        ],
        solver=[generate(), subtask_solver()],
        scorer=match(),
    )

    log = eval(task, model="mockllm/model")[0]
    assert log.samples[0].store.get("x") == 42
    assert log.samples[0].output.completion == "2"


@subtask
async def total(*values: int) -> int:
    return sum(values)


@subtask
async def add(*values: int, k: int = 0) -> int:
    return sum(values) + k


@subtask
async def pair(a: int, b: int) -> int:
    return a + b


def _subtask_event(log, name):
    events = [
        event
        for event in log.samples[0].events
        if isinstance(event, SubtaskEvent) and event.name == name
    ]
    assert len(events) == 1
    return events[0]


def test_subtask_fixed_arity_logs_positional_args():
    @solver
    def pair_solver():
        async def solve(state: TaskState, generate: Generate):
            state.store.set("result", await pair(1, 2))
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="x")], solver=[pair_solver()]),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert log.samples[0].store.get("result") == 3
    assert _subtask_event(log, "pair").input == {"a": 1, "b": 2}


def test_subtask_varargs():
    @solver
    def total_solver():
        async def solve(state: TaskState, generate: Generate):
            state.store.set("result", await total(1, 2))
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="x")], solver=[total_solver()]),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert log.samples[0].store.get("result") == 3
    assert _subtask_event(log, "total").input == {"values": [1, 2]}


def test_subtask_varargs_keyword_only_param():
    @solver
    def add_solver():
        async def solve(state: TaskState, generate: Generate):
            state.store.set("result", await add(1, 2))
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="x")], solver=[add_solver()]),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert log.samples[0].store.get("result") == 3
    assert _subtask_event(log, "add").input == {"values": [1, 2]}


def test_subtask_too_many_positional_args():
    @solver
    def pair_error_solver():
        async def solve(state: TaskState, generate: Generate):
            state.store.set("result", await pair(1, 2, 3))
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="x")], solver=[pair_error_solver()]),
        model="mockllm/model",
    )[0]
    assert log.status == "error"
    assert log.error is not None
    assert "too many positional arguments" in log.error.message
