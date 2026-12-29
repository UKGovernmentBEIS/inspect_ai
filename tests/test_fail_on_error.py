from random import random
from typing import Callable

import pytest

from inspect_ai import Task, eval, eval_retry, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import includes
from inspect_ai.solver import Generate, TaskState, generate, solver


@solver
def failing_solver(fail: Callable[[TaskState], bool] = lambda state: True):
    async def solve(state: TaskState, generate: Generate):
        if fail(state):
            raise ValueError("Eval failed!")

        return state

    return solve


def create_failing_task(
    samples: int,
    fail_on_error: bool | float | None,
    continue_on_fail: bool | None = None,
    fail: Callable[[TaskState], bool] = lambda s: True,
):
    dataset: list[Sample] = []
    for i in range(0, samples):
        dataset.append(Sample(input="Say hello.", target="Hello"))

    return Task(
        dataset=dataset,
        solver=[failing_solver(fail), generate()],
        fail_on_error=fail_on_error,
        continue_on_fail=continue_on_fail,
    )


def eval_failing_task(
    samples: int,
    fail_on_error: bool | float | None,
    continue_on_fail: bool | None = None,
    fail: Callable[[TaskState], bool] = lambda s: True,
):
    task = create_failing_task(samples, fail_on_error, continue_on_fail, fail)
    return eval(task, model="mockllm/model")[0]


def test_fail_on_error():
    log = eval_failing_task(1, True)
    assert log.status == "error"


@pytest.mark.parametrize("fail_on_error", [0, 0.0])
def test_fail_on_error_zero(fail_on_error: float) -> None:
    assert eval_failing_task(3, fail_on_error, fail=lambda s: False).status == "success"
    log = eval_failing_task(3, fail_on_error, fail=lambda s: s.sample_id == 2)
    assert log.status == "error"


def test_no_fail_on_error():
    log = eval_failing_task(1, False)
    assert log.status == "success"


def test_continue_on_fail():
    log = eval_failing_task(
        2, True, continue_on_fail=True, fail=lambda state: state.sample_id == 1
    )
    assert log.status == "error"
    assert log.results.completed_samples == 1


def test_fail_on_num_errors():
    log = eval_failing_task(
        samples=10, fail_on_error=4, fail=lambda state: state.sample_id < 5
    )
    assert log.status == "error"
    log = eval_failing_task(
        samples=10, fail_on_error=4, fail=lambda state: state.sample_id < 3
    )
    assert log.results.completed_samples == 8
    assert log.status == "success"


def test_fail_on_num_errors_continue_on_fail():
    log = eval_failing_task(
        samples=10,
        fail_on_error=4,
        continue_on_fail=True,
        fail=lambda state: state.sample_id < 5,
    )
    assert log.results.completed_samples == 6
    assert log.status == "error"
    log = eval_failing_task(
        samples=10,
        fail_on_error=4,
        continue_on_fail=True,
        fail=lambda state: state.sample_id < 3,
    )
    assert log.results.completed_samples == 8
    assert log.status == "success"


def test_fail_on_pct_errors():
    log = eval_failing_task(
        samples=10, fail_on_error=0.35, fail=lambda state: state.sample_id < 5
    )
    assert log.status == "error"
    log = eval_failing_task(
        samples=10, fail_on_error=0.7, fail=lambda state: state.sample_id < 7
    )
    assert log.results.completed_samples == 4
    assert log.status == "success"


def test_fail_on_pct_errors_continue_on_fail():
    log = eval_failing_task(
        samples=10,
        fail_on_error=0.35,
        continue_on_fail=True,
        fail=lambda state: state.sample_id < 5,
    )
    assert log.results.completed_samples == 6
    assert log.status == "error"
    log = eval_failing_task(
        samples=10,
        fail_on_error=0.7,
        continue_on_fail=True,
        fail=lambda state: state.sample_id < 7,
    )
    assert log.results.completed_samples == 4
    assert log.status == "success"


def test_fail_on_pct_errors_with_epochs():
    # 2 samples * 10 epochs = 20 sample-runs total. Sample 1 fails in every
    # epoch (10 errors = 50%) which is below the 60% threshold (12 errors).
    # Regression: the mid-run threshold was previously computed against
    # len(task.dataset) (=2) instead of len(sliced) * epochs (=20), so the
    # eval aborted after the 2nd error.
    task = Task(
        dataset=[Sample(input="hi", target="hi") for _ in range(2)],
        solver=[failing_solver(lambda state: state.sample_id == 1), generate()],
        epochs=10,
        fail_on_error=0.6,
    )
    log = eval(task, model="mockllm/model")[0]
    assert log.status == "success"
    assert log.results.completed_samples == 10


def test_fail_on_pct_errors_with_limit():
    # 10-sample dataset sliced to 4 via --limit, only sample 1 fails
    # (1 error / 4 runs = 25%) which is below the 50% threshold.
    task = create_failing_task(
        samples=10, fail_on_error=0.5, fail=lambda state: state.sample_id == 1
    )
    log = eval(task, model="mockllm/model", limit=4)[0]
    assert log.status == "success"
    assert log.results.completed_samples == 3


def test_fail_on_error_override():
    task = create_failing_task(
        samples=10, fail_on_error=0.7, fail=lambda state: state.sample_id < 7
    )
    log = eval(task, fail_on_error=0.6, model="mockllm/model")[0]
    assert log.status == "error"


def test_continue_on_fail_override():
    task = create_failing_task(
        samples=10, fail_on_error=True, fail=lambda state: state.sample_id < 7
    )
    log = eval(task, continue_on_fail=True, model="mockllm/model")[0]
    assert log.results.completed_samples == 4
    assert log.status == "error"


@task
def fail_on_error_failing_task():
    return Task(
        dataset=[
            Sample(input="Say hello", target="hello"),
            Sample(input="Say hello", target="hello"),
            Sample(input="Say hello", target="hello"),
        ],
        solver=[failing_solver(lambda _s: random() > 0.33), generate()],
        fail_on_error=False,
        scorer=includes(),
    )


def test_fail_on_error_retry():
    # run eval with a solver that fails 2/3 times
    log = eval(fail_on_error_failing_task, model="mockllm/model")[0]

    # note the task id so we can be certain it remains the same
    task_id = log.eval.task_id

    # retry until we succeed (confirming the task_id is stable)
    while not log.results or (
        log.results.completed_samples < log.results.total_samples
    ):
        log = eval_retry(log)[0]
        assert log.eval.task_id == task_id


@task
def always_fails():
    return Task(
        solver=[failing_solver(), generate()],
    )


def test_fail_on_error_retry_override():
    # fail the first time
    log = eval(always_fails(), model="mockllm/model")[0]
    assert log.status == "error"

    # try again with fail_on_error = False
    log = eval_retry(log, fail_on_error=False)[0]
    assert log.status == "success"
