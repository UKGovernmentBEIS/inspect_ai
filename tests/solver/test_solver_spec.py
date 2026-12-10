import os
from pathlib import Path
from random import random

import pytest
from test_helpers.utils import ensure_test_package_installed

from inspect_ai import Task, eval, eval_retry, task
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.dataset import Sample
from inspect_ai.log._log import EvalLog
from inspect_ai.solver import (
    Generate,
    SolverSpec,
    TaskState,
    generate,
    solver,
)
from inspect_ai.solver._chain import chain
from inspect_ai.solver._solver import Solver


@solver
def the_solver(rate=1.0):
    @solver
    def failing_solver(rate=1.0):
        async def solve(state: TaskState, generate: Generate):
            if random() <= rate:
                raise ValueError("Eval failed!")
            return state

        return solve

    return chain(failing_solver(rate), generate())


@task
def the_task(solver: Solver = generate()):
    return Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        solver=solver,
    )


def test_solver_spec():
    solver_file = f"{os.path.relpath(__file__)}"

    def check_solver_spec(solver_spec: str):
        log = eval(
            f"{solver_file}@the_task",
            solver=SolverSpec(solver_spec, {"rate": 1.0}, {"rate": 1.0}),
            model="mockllm/model",
        )[0]
        check_solver(log, solver_spec)

    check_solver_spec("the_solver")
    check_solver_spec(solver_file)
    check_solver_spec(f"{solver_file}@the_solver")


def test_solver_extension():
    ensure_test_package_installed()
    log = eval(
        the_task(), solver=SolverSpec("inspect_package/cot"), model="mockllm/model"
    )[0]
    assert log.eval.solver == "inspect_package/cot"
    assert log.plan.steps[0].solver == "chain_of_thought"


def test_solver_retry():
    log = eval(the_task(), solver=the_solver(1.0), model="mockllm/model")[0]
    check_solver(log)

    log = eval_retry(log)[0]
    check_solver(log)


def check_solver(log: EvalLog, solver_name="the_solver"):
    assert log.eval.solver == solver_name
    assert log.eval.solver_args == {"rate": 1.0}
    assert log.eval.solver_args_passed == {"rate": 1.0}
    assert log.plan.steps[0].params["rate"] == 1.0


AGENT_FILE = os.path.relpath(
    os.path.join(os.path.dirname(__file__), "agent_solver_file.py")
)
UNDECORATED_FILE = os.path.relpath(
    os.path.join(os.path.dirname(__file__), "undecorated_agent_solver.py")
)


def test_agent_file_retry(tmp_path: Path) -> None:
    marker = str(tmp_path / "marker")
    spec = f"{AGENT_FILE}@flaky_agent"
    log = eval(
        the_task(),
        solver=SolverSpec(spec, {"marker": marker}, {"marker": marker}),
        model="mockllm/model",
    )[0]
    assert log.status == "error"
    assert log.eval.solver == spec

    log = eval_retry(log)[0]
    assert log.status == "success"
    assert log.eval.solver == spec
    assert log.eval.solver_args_passed == {"marker": marker}


@pytest.mark.parametrize(
    "function,args",
    [
        ("touch", {"marker": "{marker}"}),
        ("_private_agent", {"marker": "{marker}"}),
        ("plain_agent", {"marker": "{marker}"}),
        ("copy_agent", {"src": __file__, "dst": "{marker}"}),
    ],
)
def test_retry_refuses_undecorated_function(
    tmp_path: Path, function: str, args: dict[str, str]
) -> None:
    first_marker = str(tmp_path / "first")
    spec = f"{AGENT_FILE}@flaky_agent"
    log = eval(
        the_task(),
        solver=SolverSpec(spec, {"marker": first_marker}, {"marker": first_marker}),
        model="mockllm/model",
    )[0]
    assert log.status == "error"

    marker = tmp_path / "called"
    args = {k: v.format(marker=marker) for k, v in args.items()}
    log.eval.solver = f"{AGENT_FILE}@{function}"
    log.eval.solver_args = args
    log.eval.solver_args_passed = args

    with pytest.raises(PrerequisiteError, match="is not a @solver or @agent function"):
        eval_retry(log)
    assert not marker.exists()


def test_solver_file_without_solver_or_agent_is_refused(tmp_path: Path) -> None:
    marker = tmp_path / "called"
    args = {"marker": str(marker)}
    with pytest.raises(
        PrerequisiteError, match="does not contain any @solver or @agent"
    ):
        eval(
            the_task(),
            solver=SolverSpec(UNDECORATED_FILE, args, args),
            model="mockllm/model",
        )
    assert not marker.exists()
