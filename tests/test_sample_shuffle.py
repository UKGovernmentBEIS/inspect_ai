import os
from pathlib import Path

import pytest
from test_helpers.tasks import popularity

from inspect_ai import Task, eval, eval_retry, eval_set, task
from inspect_ai._eval.loader import (
    restore_shuffled_selection,
    shuffle_requested,
    shuffle_seed,
)
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalConfig, EvalDataset, EvalLog, EvalSpec, read_eval_log
from inspect_ai.solver import solver


def test_sample_shuffle():
    check_sample_shuffle()


def test_sample_shuffle_limit():
    check_sample_shuffle(limit=20)


def test_sample_shuffle_no_id():
    with pytest.raises(ValueError):
        check_sample_shuffle(sample_id=[1, 2, 3, 4, 5])


def test_sample_no_shuffle():
    ids = range(100, 200)
    dataset = [Sample(id=id, input=f"Do you like the id '{id}'?") for id in ids]
    log1 = eval(Task(dataset=dataset), model="mockllm/model", limit=20)[0]
    log2 = eval(Task(dataset=dataset), model="mockllm/model", limit=20)[0]
    check_samples_equal(log1, log2)


def check_sample_shuffle(**kwargs):
    log1 = eval(popularity(), model="mockllm/model", sample_shuffle=42, **kwargs)[0]
    log2 = eval(popularity(), model="mockllm/model", sample_shuffle=42, **kwargs)[0]
    check_samples_equal(log1, log2)


def check_samples_equal(log1: EvalLog, log2: EvalLog) -> None:
    assert log1.samples and log2.samples
    assert [sample.input for sample in log1.samples] == [
        sample.input for sample in log2.samples
    ]


# `0` is a seed like any other int, and `False` means "no shuffle". The two
# compare equal in Python, so eval() and eval_retry() must resolve them the
# same way or a retry reruns a different set of samples. See issue #6203.


def test_shuffle_requested_semantics():
    assert shuffle_requested(None) is False
    assert shuffle_requested(False) is False
    assert shuffle_requested(True) is True
    assert shuffle_requested(0) is True
    assert shuffle_requested(42) is True


def test_shuffle_seed_semantics():
    assert shuffle_seed(True) is None
    assert shuffle_seed(0) == 0
    assert shuffle_seed(42) == 42


def test_sample_shuffle_seed_zero_shuffles():
    dataset = [Sample(id=id, input=f"q{id}") for id in range(100, 200)]
    plain = eval(Task(dataset=dataset), model="mockllm/model", limit=20)[0]
    seeded = eval(
        Task(dataset=dataset), model="mockllm/model", sample_shuffle=0, limit=20
    )[0]
    assert plain.samples and seeded.samples
    assert [s.id for s in plain.samples] != [s.id for s in seeded.samples]


def test_sample_shuffle_seed_zero_is_deterministic():
    dataset = [Sample(id=id, input=f"q{id}") for id in range(100, 200)]
    log1 = eval(
        Task(dataset=dataset), model="mockllm/model", sample_shuffle=0, limit=20
    )[0]
    log2 = eval(
        Task(dataset=dataset), model="mockllm/model", sample_shuffle=0, limit=20
    )[0]
    check_samples_equal(log1, log2)


def test_sample_shuffle_false_does_not_shuffle():
    dataset = [Sample(id=id, input=f"q{id}") for id in range(100, 200)]
    plain = eval(Task(dataset=dataset), model="mockllm/model", limit=20)[0]
    explicit = eval(
        Task(dataset=dataset), model="mockllm/model", sample_shuffle=False, limit=20
    )[0]
    check_samples_equal(plain, explicit)


@solver
def _fail_on_sample_11():
    async def solve(state, generate):
        if os.environ.get("INSPECT_TEST_FAIL") == "1" and state.sample_id == 11:
            raise RuntimeError("transient failure")
        return state

    return solve


@task
def shuffle_retry_task():
    return Task(
        dataset=[Sample(id=id, input=f"q{id}") for id in range(1, 21)],
        solver=_fail_on_sample_11(),
    )


def test_eval_retry_reruns_same_samples_with_seed_zero(tmp_path: Path):
    """A retry must rerun the samples the original ran, not a fresh selection."""
    task_spec = f"{__file__}@shuffle_retry_task"

    os.environ["INSPECT_TEST_FAIL"] = "1"
    try:
        original = eval(
            task_spec,
            model="mockllm/model",
            sample_shuffle=0,
            limit=4,
            log_dir=str(tmp_path),
            display="none",
        )[0]
    finally:
        os.environ.pop("INSPECT_TEST_FAIL", None)

    retried = eval_retry(original, log_dir=str(tmp_path), display="none")[0]

    assert original.status == "error"
    assert original.samples and retried.samples
    assert sorted(s.id for s in original.samples) == sorted(
        s.id for s in retried.samples
    )


# An unseeded shuffle (`sample_shuffle=True`) draws a new order every time the
# task is resolved, so a retry that applied `limit` to a fresh shuffle ran a
# different subset from the original. A retry must run the original selection,
# reusing its completed samples and rerunning its errored ones. See #6865.


@solver
def _fail_every_other_sample():
    # fail by call order rather than by id, so every random subset has both
    # errored and completed samples
    calls = 0

    async def solve(state, generate):
        nonlocal calls
        calls += 1
        if os.environ.get("INSPECT_TEST_FAIL") == "1" and calls % 2 == 1:
            raise RuntimeError("transient failure")
        # eval_retry() and eval_set() load this module afresh, so record the
        # samples that ran in a file the test can read
        solved = os.environ.get("INSPECT_TEST_SOLVED")
        if solved:
            with open(solved, "a") as f:
                f.write(f"{state.sample_id}\n")
        return state

    return solve


@task
def shuffle_subset_retry_task():
    return Task(
        dataset=[Sample(id=id, input=f"q{id}") for id in range(1, 51)],
        solver=_fail_every_other_sample(),
    )


SUBSET_TASK = f"{__file__}@shuffle_subset_retry_task"


def _sample_ids(log: EvalLog) -> list[int | str]:
    assert log.samples
    return sorted(sample.id for sample in log.samples)


def _errored_ids(log: EvalLog) -> list[int | str]:
    assert log.samples
    return sorted(sample.id for sample in log.samples if sample.error)


def _record_solved(monkeypatch: pytest.MonkeyPatch, solved: Path) -> None:
    """Record the ids of samples the solver completes from here on in `solved`."""
    solved.write_text("")
    monkeypatch.setenv("INSPECT_TEST_SOLVED", str(solved))


def _solved_ids(solved: Path) -> list[int]:
    return sorted(int(line) for line in solved.read_text().split())


@pytest.mark.parametrize("sample_shuffle", [True, 7])
@pytest.mark.parametrize("limit", [5, (3, 8)])
def test_eval_retry_reruns_original_shuffled_subset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sample_shuffle: bool | int,
    limit: int | tuple[int, int],
):
    monkeypatch.setenv("INSPECT_TEST_FAIL", "1")
    original = eval(
        SUBSET_TASK,
        model="mockllm/model",
        sample_shuffle=sample_shuffle,
        limit=limit,
        fail_on_error=False,
        log_dir=str(tmp_path),
        display="none",
    )[0]
    errored = _errored_ids(original)
    assert 0 < len(errored) < len(_sample_ids(original))

    monkeypatch.setenv("INSPECT_TEST_FAIL", "0")
    solved = tmp_path / "solved.txt"
    _record_solved(monkeypatch, solved)
    retried = eval_retry(original, log_dir=str(tmp_path), display="none")[0]

    assert retried.status == "success"
    assert _sample_ids(retried) == _sample_ids(original)
    assert retried.eval.dataset.sample_ids == original.eval.dataset.sample_ids
    # completed samples are reused and only the errored ones run again
    assert _solved_ids(solved) == errored


@pytest.mark.parametrize("sample_shuffle", [True, 7])
def test_eval_set_rerun_reruns_original_shuffled_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_shuffle: bool | int
):
    def run_eval_set() -> EvalLog:
        _, logs = eval_set(
            SUBSET_TASK,
            log_dir=str(tmp_path),
            model="mockllm/model",
            sample_shuffle=sample_shuffle,
            limit=5,
            retry_attempts=0,
            display="none",
        )
        return read_eval_log(logs[0].location)

    monkeypatch.setenv("INSPECT_TEST_FAIL", "1")
    original = run_eval_set()
    assert original.status == "error"

    monkeypatch.setenv("INSPECT_TEST_FAIL", "0")
    solved = tmp_path / "solved.txt"
    _record_solved(monkeypatch, solved)
    rerun = run_eval_set()

    assert rerun.status == "success"
    assert original.eval.dataset.sample_ids is not None
    assert _sample_ids(rerun) == sorted(original.eval.dataset.sample_ids)
    # samples the original completed are reused, so only the rest run again
    completed = set(_sample_ids(original)) - set(_errored_ids(original))
    assert _solved_ids(solved) == sorted(
        set(original.eval.dataset.sample_ids) - completed
    )


def _shuffled_previous_log(
    sample_ids: list[int], limit: int | tuple[int, int]
) -> EvalLog:
    return EvalLog(
        eval=EvalSpec(
            created="2026-01-01T00:00:00+00:00",
            task="shuffled",
            dataset=EvalDataset(samples=10, sample_ids=sample_ids, shuffled=True),
            model="mockllm/model",
            config=EvalConfig(limit=limit, sample_shuffle=True),
        )
    )


def _shuffled_task(ids: list[int]) -> Task:
    task = Task(dataset=[Sample(id=id, input=f"q{id}") for id in ids])
    task.dataset.shuffle()
    return task


def test_restore_shuffled_selection_places_logged_ids_in_limit_range():
    task = _shuffled_task(list(range(1, 11)))
    restore_shuffled_selection(task, _shuffled_previous_log([9, 2, 5], (2, 5)))
    ids = [sample.id for sample in task.dataset]
    assert ids[2:5] == [9, 2, 5]
    assert sorted(ids) == list(range(1, 11))


@pytest.mark.parametrize(
    "dataset_ids,logged_ids,limit",
    [
        # a logged id is no longer in the dataset
        (list(range(1, 11)), [3, 42], 2),
        # the dataset shrank below the start of the logged limit range
        (list(range(1, 6)), [4, 5], (4, 6)),
    ],
)
def test_restore_shuffled_selection_warns_and_leaves_order_when_dataset_changed(
    caplog: pytest.LogCaptureFixture,
    dataset_ids: list[int],
    logged_ids: list[int],
    limit: int | tuple[int, int],
):
    task = _shuffled_task(dataset_ids)
    before = [sample.id for sample in task.dataset]
    restore_shuffled_selection(task, _shuffled_previous_log(logged_ids, limit))
    assert [sample.id for sample in task.dataset] == before
    assert "dataset has changed since that run" in caplog.text
