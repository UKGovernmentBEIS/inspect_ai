import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from test_helpers.buffer import simulate_crashed_buffer_db

from inspect_ai import (
    Task,
    TaskEndedError,
    TaskSource,
    enqueue_task,
    eval,
    eval_set,
    samples_from_handle,
    task,
    task_with,
)
from inspect_ai._control.eval_state import get_eval_states
from inspect_ai._eval.eval_set_manifest import (
    INSPECT_EVAL_SET_CAPTURE,
    EvalSetCapture,
)
from inspect_ai._eval.eval_set_overrides import (
    INSPECT_EVAL_SET_OVERRIDES,
    EvalSetOverrides,
)
from inspect_ai._eval.eval_set_pruning import is_placeholder, reset_pruning
from inspect_ai._eval.eval_set_selection import (
    EVAL_SET_SELECTION_VERSION,
    INSPECT_EVAL_SET_SELECTION,
    EvalSetSelection,
    EvalSetSelectionTask,
    read_eval_set_selection,
)
from inspect_ai._eval.evalset import task_identifier
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import local_path
from inspect_ai._util.json import to_json_str_safe
from inspect_ai.dataset import Sample
from inspect_ai.event import SampleInitEvent
from inspect_ai.log import (
    EvalLog,
    ProvenanceData,
    list_eval_logs,
    read_eval_log,
    zero_samples,
)
from inspect_ai.log._log import EvalSampleSummary
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.eval import LogStart
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.model._cache import CachePolicy
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.scorer import (
    Metric,
    SampleScore,
    Score,
    Scorer,
    Target,
    exact,
    includes,
    metric,
    scorer,
)
from inspect_ai.scorer._metrics import accuracy
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver
from inspect_ai.util._checkpoint import CheckpointConfig
from inspect_ai.util._checkpoint._triggers.types import TokenInterval

MODELS = ["mockllm/model", "mockllm/model2"]


@task
def selection_task_one() -> Task:
    return Task(
        dataset=[Sample(input="1+1", target="2"), Sample(input="2+2", target="4")],
        solver=[generate()],
        scorer=exact(),
    )


@task
def selection_task_two() -> Task:
    return Task(
        dataset=[Sample(input="hello", target="hello")],
        solver=[generate()],
        scorer=exact(),
    )


def enumerate_eval_set(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    tasks: list[Task] | None = None,
    **kwargs: Any,
) -> EvalSetCapture:
    """Enumerate the eval set under capture mode (how a runner learns identifiers)."""
    manifest_path = tmp_path / "manifest.json"
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    try:
        with pytest.raises(SystemExit):
            eval_set(
                tasks=[selection_task_one(), selection_task_two()]
                if tasks is None
                else tasks,
                model=MODELS,
                log_dir=str(tmp_path / "capture-logs"),
                display="plain",
                **kwargs,
            )
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    return EvalSetCapture.model_validate_json(manifest_path.read_bytes())


def run_selection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    selection: EvalSetSelection,
    log_dir: Path,
    *,
    tasks: list[Task] | TaskSource | None = None,
    name: str = "selection",
    **kwargs: Any,
) -> tuple[bool, list[EvalLog]]:
    """Run a worker over `selection` (how a runner executes one task)."""
    selection_path = tmp_path / f"{name}.json"
    selection_path.write_text(selection.model_dump_json())
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        return eval_set(
            tasks=[selection_task_one(), selection_task_two()]
            if tasks is None
            else tasks,
            model=MODELS,
            log_dir=str(log_dir),
            display="plain",
            **kwargs,
        )
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)


def selection_for(
    identifier: str, eval_set_id: str = "worker-test"
) -> EvalSetSelection:
    return EvalSetSelection(
        version=EVAL_SET_SELECTION_VERSION,
        eval_set_id=eval_set_id,
        tasks=[EvalSetSelectionTask(identifier=identifier)],
    )


def test_eval_set_selection_runs_only_selected_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    assert len(capture.tasks) == 4
    selected = next(
        t
        for t in capture.tasks
        if t.name == "selection_task_two" and t.model == "mockllm/model2"
    )

    log_dir = tmp_path / "logs"
    success, logs = run_selection(
        monkeypatch, tmp_path, selection_for(selected.identifier), log_dir
    )

    assert success
    assert len(logs) == 1
    assert logs[0].eval.task == "selection_task_two"
    assert logs[0].eval.model == "mockllm/model2"
    # the eval set has four tasks; the worker ran exactly one
    assert len(list_eval_logs(str(log_dir))) == 1


@task
def selection_zero_task() -> Task:
    return Task(
        dataset=[
            Sample(id="a", input="hi", target="Default output from mockllm/model"),
            Sample(id="b", input="hi", target="Default output from mockllm/model"),
        ],
        solver=[generate()],
        scorer=includes(),
    )


def test_eval_set_selection_empty_attempt_log_can_zero_samples(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A worker runs the selected task with `empty_attempt()`, and `zero_samples()` accepts its log."""
    capture = enumerate_eval_set(monkeypatch, tmp_path, tasks=[selection_zero_task()])
    identifier = next(t.identifier for t in capture.tasks if t.model == "mockllm/model")

    def run(selection: EvalSetSelection, name: str) -> EvalLog:
        success, logs = run_selection(
            monkeypatch,
            tmp_path,
            selection,
            tmp_path / name,
            tasks=[selection_zero_task()],
            name=name,
        )
        assert success
        assert len(logs) == 1
        return read_eval_log(logs[0].location)

    log = run(selection_for(identifier), "logs")
    empty = run(
        EvalSetSelection(
            version=EVAL_SET_SELECTION_VERSION,
            eval_set_id="worker-test",
            tasks=[EvalSetSelectionTask(identifier=identifier)],
            empty_attempt=True,
        ),
        "empty",
    )

    assert log.eval.solver is None
    assert empty.eval.solver == "inspect_ai/empty_attempt"
    assert empty.eval.task == log.eval.task

    zero_samples(log, empty, ["a"], ProvenanceData(author="runner", reason="zeroed"))

    scores = {s.id: (s.scores or {})["includes"].value for s in log.samples or []}
    assert scores == {"a": "I", "b": "C"}


def test_selection_empty_attempt_cannot_resume(tmp_path: Path) -> None:
    """An empty attempt's log never matches the task's identifier, so resuming one is refused when the selection is read."""
    path = tmp_path / "selection.json"
    path.write_text(
        json.dumps(
            {
                "version": EVAL_SET_SELECTION_VERSION,
                "eval_set_id": "probe",
                "tasks": [{"identifier": "a", "resume": "logs/a.eval"}],
                "empty_attempt": True,
            }
        )
    )
    with pytest.raises(PrerequisiteError, match="cannot resume"):
        read_eval_set_selection(str(path))


@solver
def enqueue_selection_child() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        enqueue_task(selection_task_two())
        return state

    return solve


@task
def selection_enqueuing_task() -> Task:
    return Task(
        dataset=[Sample(input="hello", target="hello")],
        solver=[enqueue_selection_child()],
        scorer=exact(),
    )


def faceted_selection(capture: EvalSetCapture, model: str) -> EvalSetSelection:
    """A selection of the captured task on `model`, with its pruning facets."""
    selected = next(t for t in capture.tasks if t.model == model)
    assert selected.registry_name is not None and selected.args_hash is not None
    return EvalSetSelection(
        version=EVAL_SET_SELECTION_VERSION,
        eval_set_id="worker-test",
        tasks=[
            EvalSetSelectionTask(
                identifier=selected.identifier,
                registry_name=selected.registry_name,
                args_hash=selected.args_hash,
            )
        ],
    )


def test_eval_set_selection_enqueued_task_uses_creator_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A task added by a selected task (without a model) runs on its model.

    The selection carries the capture's pruning facets, as runners send them,
    so the `@task` call the solver makes must build the real child rather than
    a pruned placeholder.
    """
    reset_pruning()
    capture = enumerate_eval_set(
        monkeypatch, tmp_path, tasks=[selection_enqueuing_task()]
    )
    selection = faceted_selection(capture, "mockllm/model2")

    try:
        success, logs = run_selection(
            monkeypatch,
            tmp_path,
            selection,
            tmp_path / "logs",
            tasks=[selection_enqueuing_task()],
        )
    finally:
        reset_pruning()

    added = [log for log in logs if log.eval.task == "selection_task_two"]
    assert [log.eval.model for log in added] == ["mockllm/model2"]
    assert success
    added_log = read_eval_log(added[0].location)
    assert added_log.samples is not None
    sample = added_log.samples[0]
    assert sample.error is None
    # the child's own sample and scorer ran, not a placeholder's
    assert sample.input == "hello"
    assert sample.scores is not None and list(sample.scores) == ["exact"]
    # generate() returned model output (the none model raises instead)
    assert sample.output.completion == "Default output from mockllm/model"


PREBUILT: dict[str, Task] = {}
"""A task built before the selection was resolved, for the solver below to add."""


@solver
def enqueue_prebuilt_child() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        enqueue_task(PREBUILT["child"])
        return state

    return solve


@task
def selection_prebuilt_enqueuing_task() -> Task:
    return Task(
        dataset=[Sample(input="hello", target="hello")],
        solver=[enqueue_prebuilt_child()],
    )


def test_eval_set_selection_refuses_enqueued_placeholder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A child pruned before the selection was resolved fails the enqueue call."""
    reset_pruning()
    capture = enumerate_eval_set(
        monkeypatch, tmp_path, tasks=[selection_prebuilt_enqueuing_task()]
    )
    selection = faceted_selection(capture, "mockllm/model2")
    selection_path = tmp_path / "selection.json"
    selection_path.write_text(selection.model_dump_json())

    try:
        # built while the worker's selection is set, outside any task
        monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
        PREBUILT["child"] = selection_task_two()
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)
        assert is_placeholder(PREBUILT["child"])

        _, logs = run_selection(
            monkeypatch,
            tmp_path,
            selection,
            tmp_path / "logs",
            tasks=[selection_prebuilt_enqueuing_task()],
        )
    finally:
        PREBUILT.clear()
        reset_pruning()

    assert [log.eval.task for log in logs] == ["selection_prebuilt_enqueuing_task"]
    parent_log = read_eval_log(logs[0].location)
    assert parent_log.samples is not None
    error = parent_log.samples[0].error
    assert error is not None and "selection pruning" in error.message


def test_eval_set_selection_stamps_eval_set_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    log_dir = tmp_path / "logs"
    _, logs = run_selection(
        monkeypatch,
        tmp_path,
        selection_for(capture.tasks[0].identifier, eval_set_id="runner-assigned-id"),
        log_dir,
    )
    assert logs[0].eval.eval_set_id == "runner-assigned-id"


def test_eval_set_selection_writes_no_eval_set_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A worker touches nothing in the log directory but its own log.

    This is what lets many workers share one flat directory: the runner is the
    sole writer of the eval-set metadata, and no worker prunes or rewrites
    another's log.
    """
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    # a sibling worker's log, already in place
    sibling = log_dir / "2024-01-01T00-00-00+00-00_sibling_abcdefghijklmnop.eval"
    sibling.write_bytes(b"not a real log, but it must survive untouched")

    run_selection(
        monkeypatch, tmp_path, selection_for(capture.tasks[0].identifier), log_dir
    )

    assert sibling.read_bytes() == b"not a real log, but it must survive untouched"
    for metadata in (".eval-set-id", "eval-set.json", "logs.json"):
        assert not (log_dir / metadata).exists(), metadata
    # exactly one new file (this worker's log)
    assert len(list(log_dir.iterdir())) == 2


def test_eval_set_selection_concurrent_workers(tmp_path: Path) -> None:
    """Two workers selecting different tasks into one flat directory both succeed.

    This is the concurrency property the whole selection protocol exists for,
    so it runs real processes rather than in-process eval sets.
    """
    definition = tmp_path / "definition.py"
    definition.write_text(
        textwrap.dedent(
            """
            from inspect_ai import Task, eval_set, task
            from inspect_ai.dataset import Sample
            from inspect_ai.scorer import exact
            from inspect_ai.solver import generate


            @task
            def alpha() -> Task:
                return Task(
                    dataset=[Sample(input="1+1", target="2")],
                    solver=[generate()],
                    scorer=exact(),
                )


            @task
            def beta() -> Task:
                return Task(
                    dataset=[Sample(input="hello", target="hello")],
                    solver=[generate()],
                    scorer=exact(),
                )


            eval_set(
                tasks=[alpha(), beta()],
                model="mockllm/model",
                log_dir="logs",
            )
            """
        )
    )

    # enumerate, exactly as a runner would
    manifest_path = tmp_path / "manifest.json"
    capture_result = subprocess.run(
        [sys.executable, str(definition)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
        env={
            **os.environ,
            INSPECT_EVAL_SET_CAPTURE: str(manifest_path),
            "INSPECT_DISPLAY": "plain",
        },
    )
    assert capture_result.returncode == 0, capture_result.stderr
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    assert {t.name for t in capture.tasks} == {"alpha", "beta"}

    # launch one worker per task, both writing into the same flat directory
    # (the definition's own log_dir, relative to the working directory)
    log_dir = tmp_path / "logs"
    workers: list[subprocess.Popen[str]] = []
    for capture_task in capture.tasks:
        selection_path = tmp_path / f"selection-{capture_task.name}.json"
        selection_path.write_text(
            selection_for(
                capture_task.identifier, eval_set_id="concurrent"
            ).model_dump_json()
        )
        workers.append(
            subprocess.Popen(
                [sys.executable, str(definition)],
                cwd=tmp_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={
                    **os.environ,
                    INSPECT_EVAL_SET_SELECTION: str(selection_path),
                    "INSPECT_DISPLAY": "plain",
                },
            )
        )

    for worker in workers:
        _, stderr = worker.communicate(timeout=300)
        assert worker.returncode == 0, stderr

    logs = list_eval_logs(str(log_dir))
    assert len(logs) == 2
    headers = [read_eval_log(log.name, header_only=True) for log in logs]
    assert {header.eval.task for header in headers} == {"alpha", "beta"}
    assert all(header.status == "success" for header in headers)
    assert all(header.eval.eval_set_id == "concurrent" for header in headers)
    # neither worker wrote eval-set metadata
    assert {path.name for path in log_dir.iterdir()} == {
        log.name.split("/")[-1] for log in logs
    }


def test_eval_set_selection_resume_reuses_completed_samples(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Resuming a failed log reuses its completed samples instead of re-running them."""
    solved: list[str] = []

    @solver
    def fail_second_sample_first_attempt() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            solved.append(str(state.sample_id))
            if state.sample_id == "two" and solved.count("two") == 1:
                raise ValueError("first attempt fails")
            return state

        return solve

    @scorer(metrics=[accuracy()])
    def always_correct() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return score

    def resumable_tasks() -> list[Task]:
        return [
            Task(
                dataset=[Sample(id="one", input="one"), Sample(id="two", input="two")],
                solver=fail_second_sample_first_attempt(),
                scorer=always_correct(),
                name="resumable",
            )
        ]

    manifest_path = tmp_path / "manifest.json"
    log_dir = tmp_path / "logs"
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    try:
        with pytest.raises(SystemExit):
            eval_set(
                tasks=resumable_tasks(),
                model="mockllm/model",
                log_dir=str(log_dir),
                display="plain",
            )
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    identifier = capture.tasks[0].identifier

    def run(selection: EvalSetSelection, name: str) -> tuple[bool, list[EvalLog]]:
        selection_path = tmp_path / f"{name}.json"
        selection_path.write_text(selection.model_dump_json())
        monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
        try:
            return eval_set(
                tasks=resumable_tasks(),
                model="mockllm/model",
                log_dir=str(log_dir),
                display="plain",
                max_samples=1,
            )
        finally:
            monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)

    # first worker: sample "two" errors. the task still completes (worker mode
    # forces fail_on_error=False) and performs no task-level retry of its own --
    # both are the runner's decisions to make from the log.
    success, logs = run(selection_for(identifier), "first")
    assert success
    assert logs[0].status == "success"
    assert solved.count("one") == 1
    assert solved.count("two") == 1
    # the residue the runner adjudicates: completed < total
    assert logs[0].results is not None
    assert logs[0].results.total_samples == 2
    assert logs[0].results.completed_samples == 1
    prior_location = logs[0].location

    # second worker resumes that log: sample "one" is reused (its solver is not
    # called again) and only the errored sample "two" runs
    success, logs = run(
        EvalSetSelection(
            version=EVAL_SET_SELECTION_VERSION,
            eval_set_id="worker-test",
            tasks=[EvalSetSelectionTask(identifier=identifier, resume=prior_location)],
        ),
        "second",
    )
    assert success
    assert solved.count("one") == 1
    assert solved.count("two") == 2
    assert logs[0].results is not None
    assert logs[0].results.completed_samples == 2


def test_eval_set_selection_forces_fail_on_error_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A definition demanding fail-fast still completes: completion is the runner's call.

    `fail_on_error=True` (the default) would mark the log `error` on the first
    sample error. Worker mode overrides it so the errored sample becomes an
    entry in the runner's adjudication queue rather than a failed task. This is
    the default, `completion="runner"`.
    """

    @solver
    def fail_one_sample() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "bad":
                raise ValueError("this sample always errors")
            return state

        return solve

    @scorer(metrics=[accuracy()])
    def always_correct() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return score

    def tasks() -> list[Task]:
        return [
            Task(
                dataset=[Sample(id="ok", input="ok"), Sample(id="bad", input="bad")],
                solver=fail_one_sample(),
                scorer=always_correct(),
                name="fail_fast",
            )
        ]

    manifest_path = tmp_path / "manifest.json"
    log_dir = tmp_path / "logs"
    kwargs: dict[str, Any] = dict(
        model="mockllm/model",
        log_dir=str(log_dir),
        display="plain",
        fail_on_error=True,
        continue_on_fail=False,
    )

    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    try:
        with pytest.raises(SystemExit):
            eval_set(tasks=tasks(), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())

    # the manifest records what the definition asked for, so a runner can see
    # what is being honoured and what is being overridden
    assert capture.options["fail_on_error"] is True
    assert capture.options["continue_on_fail"] is False
    assert capture.options["retry_on_error"] is None
    assert capture.options["scanners"] is False

    selection_path = tmp_path / "selection.json"
    selection_path.write_text(
        selection_for(capture.tasks[0].identifier).model_dump_json()
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        success, logs = eval_set(tasks=tasks(), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)

    assert success
    assert logs[0].status == "success"
    assert logs[0].results is not None
    assert logs[0].results.total_samples == 2
    assert logs[0].results.completed_samples == 1


def run_with_completion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    task: Callable[[], Task],
    *,
    completion: Literal["runner", "definition"] = "definition",
    resume: str | None = None,
    **kwargs: Any,
) -> tuple[bool, list[EvalLog]]:
    """Capture a one-task eval set, then run its task as a worker with `completion`, resuming from `resume` if given."""
    manifest_path = tmp_path / "manifest.json"
    eval_set_kwargs: dict[str, Any] = dict(
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="plain",
        **kwargs,
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    try:
        with pytest.raises(SystemExit):
            eval_set(tasks=[task()], **eval_set_kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())

    selection = EvalSetSelection(
        version=EVAL_SET_SELECTION_VERSION,
        eval_set_id="worker-test",
        tasks=[
            EvalSetSelectionTask(identifier=capture.tasks[0].identifier, resume=resume)
        ],
        completion=completion,
    )
    selection_path = tmp_path / "selection.json"
    selection_path.write_text(selection.model_dump_json())
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        return eval_set(tasks=[task()], **eval_set_kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)


@pytest.mark.parametrize("completion", ["definition", "runner"])
def test_eval_set_selection_resume_of_a_complete_log(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    completion: Literal["runner", "definition"],
) -> None:
    """Under `completion="definition"` a resumed log `eval_set()` counts complete is kept, as `eval_set()` keeps it.

    Its tolerated sample error does not rerun and no log is added; under
    `completion="runner"` the resume runs, rerunning the errored sample.
    """
    calls: list[str] = []

    @solver
    def fail_bad() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            calls.append(str(state.sample_id))
            if state.sample_id == "bad":
                raise ValueError("bad")
            return state

        return solve

    def tolerant() -> Task:
        return Task(
            dataset=[Sample(id="ok", input="ok"), Sample(id="bad", input="bad")],
            solver=fail_bad(),
            scorer=exact(),
            name="tolerant",
        )

    def eval_files(log_dir: Path) -> list[str]:
        return sorted(path.name for path in log_dir.glob("*.eval"))

    log_dir = tmp_path / "logs"
    kwargs: dict[str, Any] = dict(fail_on_error=0.9)
    _, [log] = eval_set(
        tasks=[tolerant()],
        model="mockllm/model",
        log_dir=str(log_dir),
        display="plain",
        **kwargs,
    )
    assert log.status == "success"
    stock_dir = tmp_path / "stock"
    shutil.copytree(log_dir, stock_dir)
    calls.clear()
    eval_set(
        tasks=[tolerant()],
        model="mockllm/model",
        log_dir=str(stock_dir),
        display="plain",
        **kwargs,
    )
    stock = (calls.copy(), eval_files(stock_dir))
    calls.clear()

    run_with_completion(
        monkeypatch,
        tmp_path,
        tolerant,
        completion=completion,
        resume=log.location,
        **kwargs,
    )

    if completion == "definition":
        assert (calls, eval_files(log_dir)) == stock == ([], [Path(log.location).name])
    else:
        assert calls == ["bad"]


@solver
def always_fails(attempts: list[str]) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        attempts.append(str(state.sample_id))
        raise ValueError("always fails")

    return solve


@pytest.mark.parametrize("retry_immediate", [True, False], ids=["immediate", "batch"])
def test_eval_set_selection_definition_completion_attempts_match_eval_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, retry_immediate: bool
) -> None:
    """A failing task gets as many attempts under `completion="definition"` as under `eval_set()`."""
    attempts: list[str] = []

    def failing() -> Task:
        return Task(
            dataset=[Sample(id="bad", input="bad")],
            solver=always_fails(attempts),
            scorer=exact(),
            name="failing",
        )

    kwargs: dict[str, Any] = dict(
        retry_attempts=2, retry_immediate=retry_immediate, retry_wait=0.01
    )
    success, _ = eval_set(
        tasks=[failing()],
        model="mockllm/model",
        log_dir=str(tmp_path / "stock"),
        display="plain",
        **kwargs,
    )
    assert not success
    stock_attempts = len(attempts)
    attempts.clear()

    success, _ = run_with_completion(
        monkeypatch, _mkdir(tmp_path / "selection"), failing, **kwargs
    )

    assert not success
    assert len(attempts) == stock_attempts


def test_eval_set_selection_runner_completion_does_no_task_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Under `completion="runner"` a task that errors is not retried, whatever retry budget the definition sets."""

    @metric
    def failing_metric() -> Metric:
        def compute(scores: list[SampleScore]) -> float:
            raise ValueError("metric fails")

        return compute

    @scorer(metrics=[failing_metric()])
    def unscorable() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return score

    def errors() -> Task:
        return Task(
            dataset=[Sample(id="a", input="a")], scorer=unscorable(), name="errors"
        )

    success, _ = run_with_completion(
        monkeypatch,
        tmp_path,
        errors,
        completion="runner",
        retry_attempts=2,
        retry_immediate=True,
    )

    assert not success
    assert len(list((tmp_path / "logs").glob("*.eval"))) == 1


@solver
def record_generate(calls: list[str]) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        calls.append(str(state.sample_id))
        return await generate(state)

    return solve


def crash_log(task: Task, log_dir: Path, **kwargs: Any) -> SampleBufferDatabase:
    """Leave a crashed (`started`) log of a two-sample `task`, run with `kwargs`, in `log_dir`.

    Sample 1 completed and sample 2 was in progress at the crash, both only in
    the sample buffer, which the caller cleans up.
    """
    started_log = eval(
        task, model="mockllm/model", log_dir=str(log_dir), run_samples=False, **kwargs
    )[0]
    with zipfile.ZipFile(local_path(started_log.location), "w") as zf:
        zf.writestr(
            "_journal/start.json",
            to_json_str_safe(
                LogStart(
                    version=started_log.version,
                    eval=started_log.eval,
                    plan=started_log.plan,
                )
            ),
        )
    buffer = SampleBufferDatabase(started_log.location)
    now = "2026-01-01T00:00:00+00:00"
    completed = EvalSampleSummary(
        id=1,
        epoch=1,
        input="Say hello",
        target="hello",
        scores={"accuracy": Score(value="C", answer="hello")},
        started_at=now,
        completed_at=now,
    )
    in_progress = EvalSampleSummary(
        id=2, epoch=1, input="Say hello", target="hello", started_at=now
    )
    for summary in (completed, in_progress):
        buffer.start_sample(summary)
        buffer.log_events(
            [
                SampleEvent(
                    id=summary.id,
                    epoch=1,
                    event=SampleInitEvent(
                        sample=Sample(id=summary.id, input="Say hello"), state={}
                    ),
                )
            ]
        )
    buffer.complete_sample(completed, sample_metadata=None)
    simulate_crashed_buffer_db(buffer)
    return buffer


@pytest.mark.parametrize(
    "completion,incomplete_max,reruns",
    [
        ("definition", None, False),
        ("runner", None, True),
        # more samples were in progress than allowed: recovery falls back to retry
        ("definition", 0, True),
    ],
)
def test_eval_set_selection_resume_of_a_crashed_log_applies_incomplete_action(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    completion: Literal["runner", "definition"],
    incomplete_max: int | None,
    reruns: bool,
) -> None:
    """Under `completion="definition"` a resumed crashed log is recovered as `eval_set()` recovers it.

    With `incomplete_action="error"` that resolves the sample in progress at
    the crash, so nothing reruns unless `incomplete_max` is exceeded; under
    `completion="runner"` it reruns.
    """
    calls: list[str] = []

    def crashed() -> Task:
        return Task(
            dataset=[
                Sample(id=1, input="Say hello", target="hello"),
                Sample(id=2, input="Say hello", target="hello"),
            ],
            solver=record_generate(calls),
            name="crashed",
        )

    kwargs: dict[str, Any] = dict(
        model="mockllm/model",
        display="plain",
        retry_attempts=1,
        incomplete_action="error",
        incomplete_max=incomplete_max,
    )
    buffers: list[SampleBufferDatabase] = []
    try:
        stock_dir = tmp_path / "stock"
        buffers.append(crash_log(crashed(), stock_dir))
        stock_success, stock_logs = eval_set(
            tasks=[crashed()], log_dir=str(stock_dir), **kwargs
        )
        stock_calls = calls.copy()
        calls.clear()

        selection_dir = tmp_path / "selection"
        buffers.append(crash_log(crashed(), selection_dir))
        manifest_path = tmp_path / "manifest.json"
        monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
        try:
            with pytest.raises(SystemExit):
                eval_set(tasks=[crashed()], log_dir=str(selection_dir), **kwargs)
        finally:
            monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
        [captured] = EvalSetCapture.model_validate_json(
            manifest_path.read_bytes()
        ).tasks
        # capture never recovers a log, whatever incomplete_action says
        assert captured.complete is False
        selection = EvalSetSelection(
            version=EVAL_SET_SELECTION_VERSION,
            eval_set_id="worker-test",
            tasks=[
                EvalSetSelectionTask(
                    identifier=captured.identifier, resume=captured.log
                )
            ],
            completion=completion,
        )
        selection_path = tmp_path / "selection.json"
        selection_path.write_text(selection.model_dump_json())
        monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
        try:
            success, logs = eval_set(
                tasks=[crashed()], log_dir=str(selection_dir), **kwargs
            )
        finally:
            monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)
    finally:
        for buffer in buffers:
            buffer.cleanup()

    outcome = (success, [log.status for log in logs], calls)
    expected = (True, ["success"], ["2"] if reruns else [])
    if completion == "definition":
        stock = (stock_success, [log.status for log in stock_logs], stock_calls)
        assert outcome == stock == expected
    else:
        assert outcome == expected


def test_eval_set_selection_resume_of_a_log_of_another_shuffle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Under a `limit`, `completion="definition"` leaves a `resume` log of another sample shuffle alone and runs the task fresh, as `eval_set()` does.

    The log is crashed, so recovering it would write beside it.
    """
    calls: list[str] = []

    def crashed() -> Task:
        return Task(
            dataset=[
                Sample(id=1, input="Say hello", target="hello"),
                Sample(id=2, input="Say hello", target="hello"),
            ],
            solver=record_generate(calls),
            name="crashed",
        )

    # shuffle 1 selects sample 2 and shuffle 5 selects sample 1
    kwargs: dict[str, Any] = dict(limit=1, sample_shuffle=5, incomplete_action="error")
    log_dir = tmp_path / "logs"
    buffer = crash_log(crashed(), log_dir, limit=1, sample_shuffle=1)
    try:
        [old] = log_dir.glob("*.eval")
        old_bytes = old.read_bytes()
        stock_dir = tmp_path / "stock"
        shutil.copytree(log_dir, stock_dir)
        eval_set(
            tasks=[crashed()],
            model="mockllm/model",
            log_dir=str(stock_dir),
            display="plain",
            **kwargs,
        )
        stock_calls = calls.copy()
        calls.clear()

        _, [result] = run_with_completion(
            monkeypatch, tmp_path, crashed, resume=str(old), **kwargs
        )
    finally:
        buffer.cleanup()

    assert calls == stock_calls == ["1"]
    assert {path.name for path in log_dir.glob("*.eval")} == {
        old.name,
        Path(result.location).name,
    }
    assert old.read_bytes() == old_bytes


def _acp_probe_tasks(
    observed: list[bool], discovered: list[tuple[int, str]] | None = None
) -> list[Task]:
    """One sample that records whether ACP is the live human channel."""

    @solver
    def observe_acp() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            from inspect_ai.agent._acp.discovery import list_discovered_evals
            from inspect_ai.agent._acp.server import acp_server_accepting_clients

            observed.append(acp_server_accepting_clients())
            if discovered is not None:
                discovered.extend(
                    (e.pid, str(e.target.socket_path)) for e in list_discovered_evals()
                )
            return state

        return solve

    @scorer(metrics=[accuracy()])
    def always_correct() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return score

    return [
        Task(
            dataset=[Sample(id="one", input="one")],
            solver=observe_acp(),
            scorer=always_correct(),
            name="acp_probe",
        )
    ]


@pytest.fixture
def short_acp_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the ACP discovery dir at /tmp so AF_UNIX paths fit in 104 bytes.

    pytest's `tmp_path` is buried under `/private/var/folders/...` on macOS,
    which is over the limit before the socket name is appended.
    """
    import shutil
    import tempfile

    dirpath = Path(tempfile.mkdtemp(prefix="acp_", dir="/tmp"))
    monkeypatch.setattr(
        "inspect_ai.agent._acp.discovery.inspect_data_dir",
        lambda subdir: _mkdir(dirpath / (subdir or "")),
    )
    try:
        yield dirpath
    finally:
        shutil.rmtree(dirpath, ignore_errors=True)


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="AF_UNIX sockets not available."
)
def test_eval_set_selection_binds_an_acp_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, short_acp_dir: Path
) -> None:
    """A selection-mode worker is reachable over ACP without being asked.

    Detached, the human-input chain is ACP -> Textual panel -> console, and a
    worker has neither of the last two. Binding the server is what turns
    `approver: human` and `ask_user()` from an errored sample in a successful
    log into a sample that parks for someone to attach to.
    """
    observed: list[bool] = []
    discovered: list[tuple[int, str]] = []

    kwargs: dict[str, Any] = dict(
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="plain",
    )
    manifest_path = tmp_path / "manifest.json"
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    try:
        with pytest.raises(SystemExit):
            eval_set(tasks=_acp_probe_tasks([]), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    # nothing bound during the enumeration pass -- it never runs a sample
    assert observed == []

    selection_path = tmp_path / "selection.json"
    selection_path.write_text(
        selection_for(capture.tasks[0].identifier).model_dump_json()
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        success, logs = eval_set(tasks=_acp_probe_tasks(observed, discovered), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)

    assert success
    assert logs[0].status == "success"
    # the routing shims commit to ACP rather than falling through to a panel
    # and a console that are not there
    assert observed == [True]
    # and the socket is discoverable from the pid, which is all an external
    # runner knows about the worker it spawned
    expected = (short_acp_dir / "acp" / f"{os.getpid()}.sock").resolve()
    assert discovered == [(os.getpid(), str(expected))]


def test_eval_set_selection_fails_on_an_unbindable_acp_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A worker that cannot bind its ACP server fails at startup.

    Worker mode is detached: ACP *is* the human channel, and the panel and
    console the routing would otherwise fall through to are a display that
    does not exist and a closed stdin. So a path that cannot be bound (here,
    one past the `sun_path` limit) is not a lost surface with a fallback
    behind it -- it is a worker that would run until something asked for a
    person and then error a sample, which is worth refusing up front.
    """
    too_long = tmp_path / ("d" * 120)
    monkeypatch.setattr(
        "inspect_ai.agent._acp.discovery.inspect_data_dir",
        lambda subdir: _mkdir(too_long / (subdir or "")),
    )

    observed: list[bool] = []
    kwargs: dict[str, Any] = dict(
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="plain",
    )
    manifest_path = tmp_path / "manifest.json"
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    try:
        with pytest.raises(SystemExit):
            eval_set(tasks=_acp_probe_tasks([]), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())

    selection_path = tmp_path / "selection.json"
    selection_path.write_text(
        selection_for(capture.tasks[0].identifier).model_dump_json()
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        with pytest.raises(OSError, match="path too long"):
            eval_set(tasks=_acp_probe_tasks(observed), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)

    # it failed before running a sample rather than while pretending to work
    assert observed == []


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def test_eval_set_selection_honors_retry_on_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`retry_on_error` stays under the definition author's control."""
    attempts: list[str] = []

    @solver
    def fail_twice() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            attempts.append(str(state.sample_id))
            if len(attempts) <= 2:
                raise ValueError("transient")
            return state

        return solve

    @scorer(metrics=[accuracy()])
    def always_correct() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value="C")

        return score

    def tasks() -> list[Task]:
        return [
            Task(
                dataset=[Sample(id="one", input="one")],
                solver=fail_twice(),
                scorer=always_correct(),
                name="retrying",
            )
        ]

    manifest_path = tmp_path / "manifest.json"
    kwargs: dict[str, Any] = dict(
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="plain",
        retry_on_error=3,
    )

    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    try:
        with pytest.raises(SystemExit):
            eval_set(tasks=tasks(), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    assert capture.options["retry_on_error"] == 3

    selection_path = tmp_path / "selection.json"
    selection_path.write_text(
        selection_for(capture.tasks[0].identifier).model_dump_json()
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        success, logs = eval_set(tasks=tasks(), **kwargs)
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)

    # two failures then a success: the definition's three sample attempts ran
    assert success
    assert len(attempts) == 3
    assert logs[0].results is not None
    assert logs[0].results.completed_samples == 1


def test_eval_set_selection_log_dir_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A selection's `log_dir` redirects the worker, leaving the definition's untouched."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = capture.tasks[0]

    definition_log_dir = tmp_path / "definition-logs"
    override_log_dir = tmp_path / "scratch" / "smoke"
    selection = selection_for(selected.identifier)
    selection.overrides = EvalSetOverrides(log_dir=str(override_log_dir))

    success, logs = run_selection(monkeypatch, tmp_path, selection, definition_log_dir)

    assert success
    # the override directory is created and receives the log...
    assert len(list_eval_logs(str(override_log_dir))) == 1
    assert logs[0].location.startswith(str(override_log_dir))
    # ...and the definition's own log directory is left entirely alone, which is
    # the property a rehearsal run depends on
    assert not definition_log_dir.exists()
    # identifiers are unaffected by the redirect: the task the runner asked for
    # is the task that ran, even though it was enumerated against another dir
    assert logs[0].eval.task == selected.name


def test_eval_set_selection_max_samples_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A selection's `max_samples` overrides the definition's sample concurrency."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = capture.tasks[0]

    selection = selection_for(selected.identifier)
    selection.overrides = EvalSetOverrides(max_samples=3)

    success, logs = run_selection(
        monkeypatch,
        tmp_path,
        selection,
        tmp_path / "logs",
        max_samples=11,
    )

    assert success
    assert logs[0].eval.config.max_samples == 3


def test_eval_set_selection_run_wide_overrides_reach_a_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The run-wide document reaches a worker, and the worker's own container wins.

    The two halves of the split: what is true of the run is said once, where
    capture sees it too, and what differs between workers is said in the
    selection. A worker that names its own `max_samples` still inherits the
    run's `max_sandboxes`.
    """
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = capture.tasks[0]

    overrides_path = tmp_path / "overrides.json"
    overrides_path.write_text(
        json.dumps({"max_samples": 2, "max_sandboxes": 5}), encoding="utf-8"
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_OVERRIDES, str(overrides_path))

    selection = selection_for(selected.identifier)
    selection.overrides = EvalSetOverrides(max_samples=3)

    success, logs = run_selection(monkeypatch, tmp_path, selection, tmp_path / "logs")

    assert success
    assert logs[0].eval.config.max_samples == 3
    assert logs[0].eval.config.max_sandboxes == 5


@pytest.mark.parametrize("from_worker", [False, True], ids=["run-wide", "worker"])
def test_eval_set_selection_cache_override_that_never_expires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, from_worker: bool
) -> None:
    """A cache override with a null `expiry` reaches the run as never expiring.

    `CachePolicy` defaults `expiry` to "1W", so the explicit null is the whole
    instruction; dropping it as an empty value turns it into the default.
    """
    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path / "cache"))
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = capture.tasks[0]

    never_expires = {"cache": {"expiry": None}}
    run_wide: dict[str, Any] = {"timeout": 60}
    if not from_worker:
        run_wide |= never_expires
    overrides_path = tmp_path / "overrides.json"
    overrides_path.write_text(
        json.dumps({"generate_config": run_wide}), encoding="utf-8"
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_OVERRIDES, str(overrides_path))

    selection = selection_for(selected.identifier)
    if from_worker:
        selection.overrides = EvalSetOverrides.model_validate(
            {"generate_config": never_expires}
        )

    success, logs = run_selection(monkeypatch, tmp_path, selection, tmp_path / "logs")

    assert success
    assert logs[0].plan.config.cache == CachePolicy(expiry=None)
    assert logs[0].plan.config.timeout == 60


def test_eval_set_selection_limit_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A selection's `limit` truncates the worker's dataset without moving its identity.

    The property a rehearsal rests on, and the reason `limit` is allowed to be
    an override at all: `task_identifier` hashes a task's *execution* limits and
    not its dataset slice, so a worker running one sample of a task still
    matches the manifest row enumerated for all of them.
    """
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    # this one has two samples, so a limit of one is visible in the result
    selected = next(t for t in capture.tasks if t.name == "selection_task_one")

    selection = selection_for(selected.identifier)
    selection.overrides = EvalSetOverrides(limit=1)

    success, logs = run_selection(monkeypatch, tmp_path, selection, tmp_path / "logs")

    assert success
    assert logs[0].results is not None
    assert logs[0].results.completed_samples == 1
    assert task_identifier(logs[0], None) == selected.identifier


def test_eval_set_selection_limit_override_as_a_range(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A `(start, stop)` limit is a slice, and survives the JSON round trip as one."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = next(t for t in capture.tasks if t.name == "selection_task_one")

    selection = selection_for(selected.identifier)
    selection.overrides = EvalSetOverrides(limit=(1, 2))

    success, logs = run_selection(monkeypatch, tmp_path, selection, tmp_path / "logs")

    assert success
    assert logs[0].results is not None
    assert logs[0].results.completed_samples == 1
    # the second sample rather than the first, which is what makes it a slice
    # (the returned logs are headers, so the samples come from a full read)
    full = read_eval_log(logs[0].location)
    assert full.samples is not None
    assert [sample.input for sample in full.samples] == ["2+2"]
    assert task_identifier(logs[0], None) == selected.identifier


def test_eval_set_selection_max_sandboxes_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A selection's `max_sandboxes` reaches the worker's config."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = capture.tasks[0]

    selection = selection_for(selected.identifier)
    selection.overrides = EvalSetOverrides(max_sandboxes=2)

    success, logs = run_selection(monkeypatch, tmp_path, selection, tmp_path / "logs")

    assert success
    assert logs[0].eval.config.max_sandboxes == 2


def test_eval_set_selection_max_tasks_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A selection's `max_tasks` reaches the worker and outranks the definition.

    The override a runner giving one worker several tasks cannot do without.
    Every other field left unset falls back to what the definition passed;
    `max_tasks` does not, because `eval_set()` fills its own default in below
    the selection branch — so a worker with no override gets `eval()`'s rule
    rather than anyone's decision.
    """
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = [t for t in capture.tasks if t.model == "mockllm/model"]
    assert len(selected) == 2

    selection = EvalSetSelection(
        version=EVAL_SET_SELECTION_VERSION,
        eval_set_id="worker-test",
        tasks=[EvalSetSelectionTask(identifier=t.identifier) for t in selected],
        overrides=EvalSetOverrides(max_tasks=2),
    )

    success, logs = run_selection(
        monkeypatch, tmp_path, selection, tmp_path / "logs", max_tasks=1
    )

    assert success
    assert len(logs) == 2
    assert [log.eval.config.max_tasks for log in logs] == [2, 2]


def test_eval_set_capture_records_what_a_runner_may_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The manifest carries the definition's values for every override.

    Without them a runner that sets one per worker cannot see what it is
    replacing, so a definition's explicit choice is silently overwritten by the
    runner's default.
    """
    capture = enumerate_eval_set(
        monkeypatch, tmp_path, max_samples=9, max_sandboxes=4, limit=3, max_tasks=2
    )

    assert capture.options["max_samples"] == 9
    assert capture.options["max_sandboxes"] == 4
    assert capture.options["limit"] == 3
    assert capture.options["max_tasks"] == 2


def test_eval_set_selection_overrides_default_to_the_definition(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Omitting the container, or a field in it, keeps whatever the definition chose."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selected = capture.tasks[0]

    log_dir = tmp_path / "logs"
    selection = selection_for(selected.identifier)
    assert selection.overrides is None

    success, logs = run_selection(
        monkeypatch, tmp_path, selection, log_dir, max_samples=7
    )

    assert success
    assert logs[0].location.startswith(str(log_dir))
    assert logs[0].eval.config.max_samples == 7

    # and a container present but silent about a field is the same answer, which
    # is the case a runner setting only `log_dir` actually writes
    selection.overrides = EvalSetOverrides(log_dir=str(log_dir))
    success, logs = run_selection(
        monkeypatch, tmp_path, selection, log_dir, max_samples=7, name="partial"
    )

    assert success
    assert logs[0].eval.config.max_samples == 7


@pytest.mark.parametrize(
    "field,value,match",
    [
        ("log_dir", "   ", "empty 'log_dir'"),
        ("max_samples", 0, "max_samples=0"),
        ("max_samples", -1, "max_samples=-1"),
        ("max_sandboxes", 0, "max_sandboxes=0"),
        ("max_tasks", 0, "max_tasks=0"),
        ("limit", 0, "limit=0"),
        ("limit", -1, "limit=-1"),
        # a range is a Python slice, so an unordered one selects nothing and an
        # empty one is the same mistake `limit=0` is
        ("limit", (5, 2), r"limit=\(5, 2\)"),
        ("limit", (3, 3), r"limit=\(3, 3\)"),
        ("limit", (-1, 4), r"limit=\(-1, 4\)"),
    ],
)
def test_eval_set_selection_invalid_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    field: str,
    value: object,
    match: str,
) -> None:
    """A nonsense override is a runner bug, reported rather than silently applied."""
    selection = selection_for("unused@unused#unused/unused/unused")
    selection.overrides = EvalSetOverrides.model_validate({field: value})
    with pytest.raises(PrerequisiteError, match=match):
        run_selection(monkeypatch, tmp_path, selection, tmp_path / "logs")


@pytest.mark.parametrize("declared", [1, 2])
def test_eval_set_selection_overrides_require_their_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, declared: int
) -> None:
    """An older document may not use the v3 container, though one model parses both.

    The declared version is what an older inspect gates on, so honouring it here
    while that inspect rejects it as an unknown field would make the same
    document behave two different ways. It matters most for `limit`: ignored, it
    means a worker asked for two samples runs the whole dataset.
    """
    selection_path = tmp_path / "selection.json"
    selection_path.write_text(
        json.dumps(
            {
                "version": declared,
                "eval_set_id": "worker-test",
                "tasks": [{"identifier": "whatever"}],
                "overrides": {"limit": 2},
            }
        )
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        with pytest.raises(
            PrerequisiteError, match=f"version {declared} but sets overrides"
        ):
            eval_set(
                tasks=[selection_task_one()],
                model=MODELS,
                log_dir=str(tmp_path / "logs"),
                display="plain",
            )
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)


def test_eval_set_selection_v1_document_still_readable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A v1 document that uses no later fields keeps working."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    selection_path = tmp_path / "selection.json"
    selection_path.write_text(
        json.dumps(
            {
                "version": 1,
                "eval_set_id": "worker-test",
                "tasks": [{"identifier": capture.tasks[0].identifier}],
            }
        )
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        success, logs = eval_set(
            tasks=[selection_task_one(), selection_task_two()],
            model=MODELS,
            log_dir=str(tmp_path / "logs"),
            display="plain",
        )
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)
    assert success
    assert logs[0].eval.eval_set_id == "worker-test"


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_samples", True),
        ("max_samples", "3"),
        ("max_samples", 3.0),
        ("max_sandboxes", True),
        ("max_tasks", True),
        # a `limit` read leniently is the worst of these: `true` as 1 pins
        # concurrency, but a dropped or coerced limit runs five thousand samples
        # where two were asked for
        ("limit", True),
        ("limit", "3"),
        ("limit", 3.0),
        ("limit", [1, "5"]),
        ("limit", [1, 2, 3]),
    ],
)
def test_eval_set_selection_override_ints_are_strict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, field: str, value: object
) -> None:
    """Lax coercion would read `true` as 1, silently pinning what it touches."""
    selection_path = tmp_path / "selection.json"
    selection_path.write_text(
        json.dumps(
            {
                "version": EVAL_SET_SELECTION_VERSION,
                "eval_set_id": "worker-test",
                "tasks": [{"identifier": "whatever"}],
                "overrides": {field: value},
            }
        )
    )
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    try:
        with pytest.raises(PrerequisiteError, match="Unable to read"):
            eval_set(
                tasks=[selection_task_one()],
                model=MODELS,
                log_dir=str(tmp_path / "logs"),
                display="plain",
            )
    finally:
        monkeypatch.delenv(INSPECT_EVAL_SET_SELECTION)


def test_eval_set_selection_unknown_identifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(PrerequisiteError, match="does not match any of the 4 tasks"):
        run_selection(
            monkeypatch,
            tmp_path,
            selection_for("nope@nope#nope/nope/nope"),
            tmp_path / "logs",
        )


def test_eval_set_selection_resume_log_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A resume log belonging to a different task is rejected rather than reused."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    log_dir = tmp_path / "logs"
    identifiers = {t.name: t.identifier for t in capture.tasks if t.model == MODELS[0]}

    _, logs = run_selection(
        monkeypatch, tmp_path, selection_for(identifiers["selection_task_one"]), log_dir
    )
    assert logs[0].location

    with pytest.raises(PrerequisiteError, match="belongs to a different task"):
        run_selection(
            monkeypatch,
            tmp_path,
            EvalSetSelection(
                version=EVAL_SET_SELECTION_VERSION,
                eval_set_id="worker-test",
                tasks=[
                    EvalSetSelectionTask(
                        identifier=identifiers["selection_task_two"],
                        resume=logs[0].location,
                    )
                ],
            ),
            log_dir,
            name="mismatch",
        )


def test_eval_set_selection_resume_log_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    with pytest.raises(PrerequisiteError, match="does not exist"):
        run_selection(
            monkeypatch,
            tmp_path,
            EvalSetSelection(
                version=EVAL_SET_SELECTION_VERSION,
                eval_set_id="worker-test",
                tasks=[
                    EvalSetSelectionTask(
                        identifier=capture.tasks[0].identifier,
                        resume=str(tmp_path / "absent.eval"),
                    )
                ],
            ),
            tmp_path / "logs",
        )


def test_eval_set_selection_matches_every_task_before_opening_a_resume_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unmatched entry is refused before any `resume` log is opened, so the second pass after early pruning cannot repeat a recovery."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    with pytest.raises(PrerequisiteError, match="does not match any"):
        run_selection(
            monkeypatch,
            tmp_path,
            EvalSetSelection(
                version=EVAL_SET_SELECTION_VERSION,
                eval_set_id="worker-test",
                tasks=[
                    EvalSetSelectionTask(
                        identifier=capture.tasks[0].identifier,
                        resume=str(tmp_path / "absent.eval"),
                    ),
                    EvalSetSelectionTask(identifier="nope@nope#nope/nope/nope"),
                ],
            ),
            tmp_path / "logs",
        )


@pytest.mark.parametrize(
    "content,error_match",
    [
        ("{not json", "Unable to read the eval set selection"),
        (json.dumps({"version": 1}), "Unable to read the eval set selection"),
        (
            json.dumps(
                {"version": 99, "eval_set_id": "x", "tasks": [{"identifier": "y"}]}
            ),
            "schema version 99",
        ),
        (json.dumps({"version": 1, "eval_set_id": "x", "tasks": []}), "names no tasks"),
        (
            json.dumps(
                {
                    "version": 1,
                    "eval_set_id": "x",
                    "tasks": [{"identifier": "y"}, {"identifier": "y"}],
                }
            ),
            "names the same task more than once: y",
        ),
        # a misspelled optional field must fail rather than be dropped: read as
        # `resume=None`, this selection would silently rerun completed samples
        (
            json.dumps(
                {
                    "version": 1,
                    "eval_set_id": "x",
                    "tasks": [{"identifier": "y", "resuem": "prior.eval"}],
                }
            ),
            "resuem",
        ),
        (
            json.dumps(
                {
                    "version": 1,
                    "eval_set_id": "x",
                    "runner_notes": "unknown",
                    "tasks": [{"identifier": "y"}],
                }
            ),
            "runner_notes",
        ),
        # a version this inspect doesn't understand is reported as a version
        # mismatch even when the newer schema's fields are what fail validation
        (
            json.dumps(
                {
                    "version": 99,
                    "eval_set_id": "x",
                    "tasks": [{"identifier": "y", "field_from_v99": True}],
                }
            ),
            "schema version 99",
        ),
    ],
)
def test_eval_set_selection_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str, error_match: str
) -> None:
    selection_path = tmp_path / "selection.json"
    selection_path.write_text(content)
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(selection_path))
    with pytest.raises(PrerequisiteError, match=error_match):
        eval_set(
            tasks=[selection_task_one()],
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            display="plain",
        )


def test_eval_set_selection_missing_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(tmp_path / "absent.json"))
    with pytest.raises(
        PrerequisiteError, match="Unable to read the eval set selection"
    ):
        eval_set(
            tasks=[selection_task_one()],
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            display="plain",
        )


def test_eval_set_selection_task_source_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(PrerequisiteError, match="TaskSource"):
        run_selection(
            monkeypatch,
            tmp_path,
            selection_for("anything"),
            tmp_path / "logs",
            tasks=TaskSource(),
        )


def test_eval_set_selection_parks_for_keep_alive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`ctl_server="keep"` parks a worker, exactly as it does an eval set.

    Selection mode returns before the eval-set park; the inner `eval()` runs
    with an eval_set_id so it doesn't park either. Without a park of its own a
    worker would silently exit instead of keeping its control surface up. A spy
    stands in for the (blocking) park.
    """
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    captured: dict[str, object] = {}

    async def spy(eval_set_id: str, log_dir: str) -> None:
        captured["eval_set_id"] = eval_set_id
        captured["states"] = [s.task for s in get_eval_states()]

    monkeypatch.setattr("inspect_ai._eval.evalset._keep_alive_park", spy)

    success, _ = run_selection(
        monkeypatch,
        tmp_path,
        selection_for(capture.tasks[0].identifier, eval_set_id="parked-set"),
        tmp_path / "logs",
        ctl_server="keep",
    )

    assert success
    assert captured.get("eval_set_id") == "parked-set", "keep-alive park not entered"
    # the run's eval states are still registered at park time (they're what
    # `inspect ctl task list` shows through the lingering window)
    assert captured["states"] == ["selection_task_one"]


def test_eval_set_selection_clears_run_registries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A worker clears the process-scoped registries at its run boundary.

    The inner `eval()` leaves this to its caller when an eval_set_id is set, so
    a worker that returned without cleaning up would leak EvalStates (and
    config / limit overrides) into whatever the process does next.
    """
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    run_selection(
        monkeypatch,
        tmp_path,
        selection_for(capture.tasks[0].identifier),
        tmp_path / "logs",
    )
    assert get_eval_states() == []


def test_eval_set_capture_and_selection_are_exclusive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(tmp_path / "manifest.json"))
    monkeypatch.setenv(INSPECT_EVAL_SET_SELECTION, str(tmp_path / "selection.json"))
    with pytest.raises(PrerequisiteError, match="cannot both be set"):
        eval_set(
            tasks=[selection_task_one()],
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            display="plain",
        )


# Golden values for the selection schema. These must NOT be changed for an
# existing version -- an external runner writes these files. If the schema
# changes, bump EVAL_SET_SELECTION_VERSION and update accordingly.
_EXPECTED_SELECTION_FIELDS: dict[int, dict[str, set[str]]] = {
    1: {
        "selection": {"version", "eval_set_id", "tasks"},
        "task": {"identifier", "resume"},
    },
    # v2 added the optional operational overrides `log_dir` and `max_samples`.
    # Additive though they are, the models forbid extra fields, so a v1 reader
    # would reject a document carrying them as an unknown-field error rather
    # than the version gate's actionable "upgrade inspect" -- which is exactly
    # why adding a field bumps the version here. v1 documents remain readable:
    # both overrides default to None, meaning "keep the definition's value".
    2: {
        "selection": {"version", "eval_set_id", "tasks", "log_dir", "max_samples"},
        "task": {"identifier", "resume"},
    },
    # v3 moved the overrides into a container of their own and added `limit` and
    # `max_sandboxes`. A clean break rather than a migration: nothing is
    # shipped, the runner writing these documents is the only one there is, and
    # no deployment reads v1 or v2 -- so the two fields moved rather than being
    # kept as accepted legacy, with no dual shape to carry. What the container
    # fixes is that `version`, `eval_set_id`, and `tasks` are the protocol while
    # the rest are knobs, and at v3 there are four of them.
    3: {
        "selection": {"version", "eval_set_id", "tasks", "overrides"},
        "task": {"identifier", "resume"},
        "overrides": {"log_dir", "max_samples", "limit", "max_sandboxes"},
    },
    # v4 added `max_tasks`, for a runner that gives one worker several tasks.
    # It is the one override whose absence is not neutral: every other field
    # left unset keeps what the definition passed, but `eval_set()` fills
    # `max_tasks` in below the selection branch, so an unset one falls through
    # to `eval()`'s own rule (one task at a time for a single model, the model
    # count for several) rather than to anything the definition chose.
    4: {
        "selection": {"version", "eval_set_id", "tasks", "overrides"},
        "task": {"identifier", "resume"},
        "overrides": {
            "log_dir",
            "max_samples",
            "limit",
            "max_sandboxes",
            "max_tasks",
        },
    },
    # v5 added the first fields to a *task* entry since v1, and they are the
    # first that are neither protocol nor knob: `registry_name` and `args_hash`
    # are an optimization hint, letting a worker skip constructing the tasks it
    # was not selected to run rather than paying for every dataset in the eval
    # set to find its own. `identifier` remains the only field that decides
    # anything -- these may be absent, and could be wrong, without changing
    # what runs (see eval_set_pruning.py).
    5: {
        "selection": {"version", "eval_set_id", "tasks", "overrides"},
        "task": {"identifier", "resume", "registry_name", "args_hash"},
        "overrides": {
            "log_dir",
            "max_samples",
            "limit",
            "max_sandboxes",
            "max_tasks",
        },
    },
    # v6 stopped curating the override set and derived it. The rule -- an
    # eval-set argument is overridable iff `task_identifier()` ignores it -- was
    # already computed by evalset.py, so the five fields above were an arbitrary
    # subset of a principled line rather than a line of their own. The container
    # also moved to `eval_set_overrides.py`, because a run-wide document now
    # carries the same shape and capture honours it; see
    # `test_eval_set_overrides.py`, which fails by name when an `eval_set()`
    # parameter lands in neither half of the partition.
    6: {
        "selection": {"version", "eval_set_id", "tasks", "overrides"},
        "task": {"identifier", "resume", "registry_name", "args_hash"},
        "overrides": {
            "approval",
            "checkpoint",
            "debug_errors",
            "display",
            "epochs",
            "generate_config",
            "limit",
            "log_buffer",
            "log_dir",
            "log_format",
            "log_images",
            "log_level",
            "log_level_transcript",
            "log_model_api",
            "log_realtime",
            "log_refusals",
            "log_samples",
            "log_shared",
            "max_dataset_memory",
            "max_samples",
            "max_sandboxes",
            "max_subprocesses",
            "max_tasks",
            "metadata",
            "model_base_url",
            "model_cost_config",
            "notification",
            "retry_on_error",
            "review",
            "sample_id",
            "sample_shuffle",
            "sandbox",
            "sandbox_cleanup",
            "sandbox_prebuilt",
            "score",
            "score_display",
            "score_on_error",
            "sentinel",
            "tags",
            "trace",
        },
    },
}

# v7 added `scanners` to the selection itself: runner-injected scanner specs,
# merged with the definition's own before per-sample dispatch. A selection
# field rather than an override because the semantics are merge, not replace —
# no definition value is displaced — and because it may make a worker scan in
# a definition that declares no scanners at all. Arrived with record-only
# scanning (workers dispatch and buffer; the runner owns the scan directory's
# lifecycle), which is also when selection mode stopped rejecting `scanner`.
_EXPECTED_SELECTION_FIELDS[7] = {
    "selection": {"version", "eval_set_id", "tasks", "overrides", "scanners"},
    "task": _EXPECTED_SELECTION_FIELDS[6]["task"],
    "overrides": _EXPECTED_SELECTION_FIELDS[6]["overrides"],
}

# v8 added `empty_attempt`: run the selected tasks with the `empty_attempt()`
# solver, for the log `zero_samples()` copies verdicts from. A selection field
# rather than an override because the solver is part of task identity: tasks
# are matched with the definition's solver and only the run uses this one.
_EXPECTED_SELECTION_FIELDS[8] = {
    "selection": _EXPECTED_SELECTION_FIELDS[7]["selection"] | {"empty_attempt"},
    "task": _EXPECTED_SELECTION_FIELDS[7]["task"],
    "overrides": _EXPECTED_SELECTION_FIELDS[7]["overrides"],
}

# v9 added `completion`: "definition" keeps the definition's own completion
# policy, "runner" (the default) the behaviour without the field.
_EXPECTED_SELECTION_FIELDS[9] = {
    "selection": _EXPECTED_SELECTION_FIELDS[8]["selection"] | {"completion"},
    "task": _EXPECTED_SELECTION_FIELDS[8]["task"],
    "overrides": _EXPECTED_SELECTION_FIELDS[8]["overrides"],
}


def test_eval_set_selection_schema_stability() -> None:
    assert EVAL_SET_SELECTION_VERSION in _EXPECTED_SELECTION_FIELDS
    expected = _EXPECTED_SELECTION_FIELDS[EVAL_SET_SELECTION_VERSION]
    assert set(EvalSetSelection.model_fields.keys()) == expected["selection"]
    assert set(EvalSetSelectionTask.model_fields.keys()) == expected["task"]
    assert set(EvalSetOverrides.model_fields.keys()) == expected["overrides"]
    # the field sets above are the whole format: loosening this would let a
    # runner's typo through as a silently dropped field
    assert EvalSetSelection.model_config.get("extra") == "forbid"
    assert EvalSetSelectionTask.model_config.get("extra") == "forbid"
    assert EvalSetOverrides.model_config.get("extra") == "forbid"
    # and no override may participate in task identity, which is what stops one
    # desynchronizing a worker from the capture manifest. `time_limit` is the
    # field this rules out, so its absence is the assertion worth making --
    # `test_eval_set_overrides.py` makes the general one, over the whole of
    # `eval_set()`'s signature
    assert "time_limit" not in EvalSetOverrides.model_fields


# --- the override container's contents are gated one by one ------------------


def test_every_override_field_has_a_version() -> None:
    """Derived rather than listed, so a field added upstream is gated anyway.

    The named entries are the historical ones; everything else arrived with the
    identity-neutral expansion in version 6. If a future field needs a version
    of its own, it goes in the dict — and this fails only if the dict names a
    field the container does not have, which is the drift worth catching.
    """
    from inspect_ai._eval.eval_set_selection import _OVERRIDE_FIELD_INTRODUCED

    unknown = set(_OVERRIDE_FIELD_INTRODUCED) - set(EvalSetOverrides.model_fields)
    assert unknown == set(), sorted(unknown)


VERSIONED: list[tuple[str, int, dict[str, Any], bool]] = [
    ("a version 6 field under version 5", 5, {"metadata": {"a": 1}}, False),
    ("a version 6 field under version 6", 6, {"metadata": {"a": 1}}, True),
    ("a version 4 field under version 5", 5, {"max_tasks": 2}, True),
    ("a version 4 field under version 3", 3, {"max_tasks": 2}, False),
    ("a version 3 field under version 3", 3, {"log_dir": "/logs"}, True),
    ("the container itself under version 2", 2, {"log_dir": "/logs"}, False),
]


@pytest.mark.parametrize(
    ("version", "overrides", "accepted"),
    [(version, overrides, ok) for _, version, overrides, ok in VERSIONED],
    ids=[case for case, _, _, _ in VERSIONED],
)
def test_an_override_newer_than_the_declared_version_is_refused(
    version: int, overrides: dict[str, Any], accepted: bool, tmp_path: Path
) -> None:
    """Gating the container alone left the check dishonest about its own rule.

    An older inspect forbids extras, so it fails on an unknown override rather
    than ignoring one — the outcome is safe either way. What was not safe is
    *where* it fails: a document declaring version 5 and setting `metadata` was
    accepted here and rejected there, so the split surfaced in the one
    deployment still running an older inspect rather than on the machine that
    wrote the document.
    """
    path = tmp_path / "selection.json"
    path.write_text(
        json.dumps(
            {
                "version": version,
                "eval_set_id": "probe",
                "tasks": [{"identifier": "a"}],
                "overrides": overrides,
            }
        )
    )

    if accepted:
        assert read_eval_set_selection(str(path)) is not None
    else:
        with pytest.raises(PrerequisiteError, match="schema version"):
            read_eval_set_selection(str(path))


@pytest.mark.parametrize(
    ("version", "accepted"),
    [(6, False), (7, True)],
    ids=["scanners under version 6", "scanners under version 7"],
)
def test_selection_scanners_are_gated_at_version_7(
    version: int, accepted: bool, tmp_path: Path
) -> None:
    """`scanners` is a selection field, so it gets the same on-the-writer's-machine gate the overrides container does."""
    path = tmp_path / "selection.json"
    path.write_text(
        json.dumps(
            {
                "version": version,
                "eval_set_id": "probe",
                "tasks": [{"identifier": "a"}],
                "scanners": {"probe_scanner": {"name": "probe_scanner"}},
            }
        )
    )

    if accepted:
        assert read_eval_set_selection(str(path)) is not None
    else:
        with pytest.raises(PrerequisiteError, match="schema version"):
            read_eval_set_selection(str(path))


@pytest.mark.parametrize(
    ("version", "accepted"),
    [(7, False), (8, True)],
    ids=["empty_attempt under version 7", "empty_attempt under version 8"],
)
def test_selection_empty_attempt_is_gated_at_version_8(
    version: int, accepted: bool, tmp_path: Path
) -> None:
    path = tmp_path / "selection.json"
    path.write_text(
        json.dumps(
            {
                "version": version,
                "eval_set_id": "probe",
                "tasks": [{"identifier": "a"}],
                "empty_attempt": True,
            }
        )
    )

    if accepted:
        assert read_eval_set_selection(str(path)).empty_attempt is True
    else:
        with pytest.raises(PrerequisiteError, match="schema version"):
            read_eval_set_selection(str(path))


def test_selection_completion_is_gated_at_version_9(tmp_path: Path) -> None:
    """`completion` is refused under an older version, which an older inspect would refuse as an unknown field."""
    path = tmp_path / "selection.json"
    path.write_text(
        json.dumps(
            {
                "version": 8,
                "eval_set_id": "probe",
                "tasks": [{"identifier": "a"}],
                "completion": "runner",
            }
        )
    )

    with pytest.raises(PrerequisiteError, match="schema version 8 but sets completion"):
        read_eval_set_selection(str(path))


def test_selection_dumped_for_an_older_version_reads_back(tmp_path: Path) -> None:
    """A writer pinned to an older version can dump the whole model: every newer field is null."""
    path = tmp_path / "selection.json"
    path.write_text(
        EvalSetSelection(
            version=6, eval_set_id="probe", tasks=[EvalSetSelectionTask(identifier="a")]
        ).model_dump_json()
    )

    assert read_eval_set_selection(str(path)).version == 6


def test_selection_with_empty_scanners_mapping_is_refused(tmp_path: Path) -> None:
    """An empty mapping says "inject scanners" and names none — a runner bug, reported rather than read as no injection."""
    path = tmp_path / "selection.json"
    path.write_text(
        json.dumps(
            {
                "version": EVAL_SET_SELECTION_VERSION,
                "eval_set_id": "probe",
                "tasks": [{"identifier": "a"}],
                "scanners": {},
            }
        )
    )
    with pytest.raises(PrerequisiteError, match="empty mapping"):
        read_eval_set_selection(str(path))


def test_a_whole_selection_survives_being_written_and_read_back(
    tmp_path: Path,
) -> None:
    """The document a worker is handed is one a runner wrote with `model_dump_json()`.

    So the round trip is the contract, not an incidental property — and it was
    broken two ways at once: a `token` checkpoint trigger came back as `turn`,
    and the nulls a full dump writes for every unset generate-config member
    came back in `model_fields_set` and failed the identity check.
    """
    selection = EvalSetSelection(
        version=EVAL_SET_SELECTION_VERSION,
        eval_set_id="probe",
        tasks=[EvalSetSelectionTask(identifier="a")],
        overrides=EvalSetOverrides(
            limit=5,
            generate_config=GenerateConfig(max_connections=4),
            checkpoint=CheckpointConfig(trigger=TokenInterval(every=500_000)),
        ),
    )
    path = tmp_path / "selection.json"
    path.write_text(selection.model_dump_json())

    back = read_eval_set_selection(str(path))

    assert back == selection
    assert back.overrides is not None and selection.overrides is not None
    assert back.overrides.checkpoint == selection.overrides.checkpoint


@solver
def selection_rollout_solver() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.metadata.get("raise"):
            raise ValueError("rollout failed")
        return state

    return solve


@task
def selection_rollout() -> Task:
    CONSTRUCTED_ROLLOUTS.append(1)
    # its own fail_on_error wins over the worker's forced False
    return Task(
        dataset=samples_from_handle(),
        solver=[selection_rollout_solver()],
        fail_on_error=True,
    )


CONSTRUCTED_ROLLOUTS: list[int] = []


@solver
def feed_selection_rollout() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        # the first rollout task fails on its first sample; the creator
        # replaces it
        [failing] = enqueue_task(selection_rollout())
        run = await failing.enqueue_sample(Sample(input="x", metadata={"raise": True}))
        assert run.error is not None
        try:
            await failing.enqueue_sample(Sample(input="y"))
        except TaskEndedError:
            pass
        [fresh] = enqueue_task(selection_rollout())
        async with fresh:
            run = await fresh.enqueue_sample(Sample(input="z"))
        state.metadata["fed_run"] = str(run.id)
        return state

    return solve


@task
def selection_feeding_task() -> Task:
    return Task(dataset=[Sample(input="hello")], solver=[feed_selection_rollout()])


def test_eval_set_selection_creator_feeds_a_rollout_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A selected creator builds, adds and feeds a task the worker did not select."""
    reset_pruning()
    CONSTRUCTED_ROLLOUTS.clear()
    tasks = [selection_feeding_task(), selection_task_two()]
    capture = enumerate_eval_set(monkeypatch, tmp_path, tasks=tasks)
    selection = faceted_selection(
        EvalSetCapture(
            **(
                capture.model_dump()
                | {
                    "tasks": [
                        t
                        for t in capture.tasks
                        if t.registry_name is not None
                        and t.registry_name.endswith("selection_feeding_task")
                    ]
                }
            )
        ),
        "mockllm/model",
    )
    CONSTRUCTED_ROLLOUTS.clear()
    try:
        success, logs = run_selection(
            monkeypatch,
            tmp_path,
            selection,
            tmp_path / "logs",
            tasks=[selection_feeding_task(), selection_task_two()],
        )
    finally:
        reset_pruning()

    # the factory body ran for both rollout tasks: they were not pruned
    assert len(CONSTRUCTED_ROLLOUTS) == 2
    rollouts = [log for log in logs if log.eval.task == "selection_rollout"]
    assert sorted(log.status for log in rollouts) == ["error", "success"]
    assert all(log.eval.model == "mockllm/model" for log in rollouts)
    creator = [log for log in logs if log.eval.task == "selection_feeding_task"]
    assert [log.status for log in creator] == ["success"]
    # the worker's own task list was still pruned at resolution
    assert not any(log.eval.task == "selection_task_two" for log in logs)
    # the failed rollout does not decide the worker's result
    assert success


@solver
def feed_selection_task_one() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        [handle] = enqueue_task(
            task_with(selection_task_one(), dataset=samples_from_handle())
        )
        async with handle:
            await handle.enqueue_sample(Sample(input="1+1", target="2"))
        return state

    return solve


def test_eval_set_selection_refuses_a_fed_log_as_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fed task's log is another task's log, even for its factory's identifier."""
    capture = enumerate_eval_set(monkeypatch, tmp_path)
    identifier = next(
        t.identifier
        for t in capture.tasks
        if t.name == "selection_task_one" and t.model == MODELS[0]
    )

    # run A adds selection_task_one fed through its handle
    logs = eval(
        Task(dataset=[Sample(input="x")], solver=[feed_selection_task_one()]),
        model=MODELS[0],
        log_dir=str(tmp_path / "run-a"),
        display="none",
    )
    [fed] = [log for log in logs if log.eval.task == "selection_task_one"]
    assert fed.eval.dataset.name == "samples_from_handle" and fed.location

    with pytest.raises(PrerequisiteError, match="belongs to a different task"):
        run_selection(
            monkeypatch,
            tmp_path,
            EvalSetSelection(
                version=EVAL_SET_SELECTION_VERSION,
                eval_set_id="worker-test",
                tasks=[
                    EvalSetSelectionTask(identifier=identifier, resume=fed.location)
                ],
            ),
            tmp_path / "logs",
            name="fed-resume",
        )
