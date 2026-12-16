"""Tests for eval checkpoints dir path computation and retention."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any, Literal

import anyio
import pytest

import inspect_ai._eval.task.run as task_run_module
from inspect_ai import (
    Task,
    eval,
    eval_async,
    eval_retry,
    eval_retry_async,
    eval_set,
    task,
)
from inspect_ai._control.cancel import drain_task
from inspect_ai._control.eval_state import get_eval_state
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalLog, list_eval_logs
from inspect_ai.log._samples import sample_active
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import checkpointer
from inspect_ai.util._checkpoint import CheckpointConfig, TurnInterval
from inspect_ai.util._checkpoint._layout import (
    eval_checkpoints_dir,
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout._paths import sample_dir_segment
from inspect_ai.util._checkpoint._layout.eval_checkpoints_dir import (
    eval_checkpoints_dir_from_config,
)
from inspect_ai.util._checkpoint.config import CheckpointDisabled


def test_eval_checkpoints_dir_strips_eval_suffix() -> None:
    assert eval_checkpoints_dir("/logs/foo.eval", None) == "/logs/foo.checkpoints"


def test_eval_checkpoints_dir_strips_recovered_suffix() -> None:
    assert (
        eval_checkpoints_dir("/logs/foo-recovered.eval", None)
        == "/logs/foo.checkpoints"
    )


def test_eval_checkpoints_dir_passthrough_when_no_eval_suffix() -> None:
    assert eval_checkpoints_dir("/logs/raw_name", None) == "/logs/raw_name.checkpoints"


def test_eval_checkpoints_dir_handles_s3_uri() -> None:
    assert (
        eval_checkpoints_dir("s3://bucket/path/foo.eval", None)
        == "s3://bucket/path/foo.checkpoints"
    )


def test_eval_checkpoints_dir_handles_recovered_s3_uri() -> None:
    assert (
        eval_checkpoints_dir("s3://bucket/path/foo-recovered.eval", None)
        == "s3://bucket/path/foo.checkpoints"
    )


def test_eval_checkpoints_dir_with_override_root() -> None:
    """Override repoints the parent; the per-eval subdir name is unchanged."""
    assert (
        eval_checkpoints_dir("/logs/foo.eval", "/scratch/ckpts")
        == "/scratch/ckpts/foo.checkpoints"
    )


def test_eval_checkpoints_dir_with_recovered_override_root() -> None:
    assert (
        eval_checkpoints_dir("/logs/foo-recovered.eval", "/scratch/ckpts")
        == "/scratch/ckpts/foo.checkpoints"
    )


def test_eval_checkpoints_dir_with_s3_override() -> None:
    assert (
        eval_checkpoints_dir("/logs/foo.eval", "s3://bucket/ckpts")
        == "s3://bucket/ckpts/foo.checkpoints"
    )


def test_eval_checkpoints_dir_strips_trailing_slash_on_override() -> None:
    """A trailing slash on the override must not produce ``//`` in the join.

    S3 honors empty path segments literally, surfacing them as an
    extra "directory" in the console.
    """
    assert (
        eval_checkpoints_dir("/logs/foo.eval", "s3://bucket/ckpts/")
        == "s3://bucket/ckpts/foo.checkpoints"
    )
    assert (
        eval_checkpoints_dir("/logs/foo.eval", "/scratch/ckpts/")
        == "/scratch/ckpts/foo.checkpoints"
    )


@pytest.mark.parametrize(
    "sample_id",
    ["../../escape", "task/variant", "/etc/x", "s3://bucket/other.checkpoints/x"],
)
def test_sample_dir_with_slash_id_stays_under_eval_checkpoints_dir(
    sample_id: str,
) -> None:
    """A sample id containing `/` (local or S3 eval dir) stays in the eval dir."""
    for log in ("/logs/foo.eval", "s3://bucket/logs/foo.eval"):
        eval_dir = eval_checkpoints_dir(log, None)
        sample_dir = sample_checkpoints_dir(eval_dir, sample_id, 0)
        assert sample_dir == f"{eval_dir}/{sample_dir_segment(sample_id)}__0"
        assert sample_dir.removeprefix(f"{eval_dir}/").count("/") == 0


# --- eval_checkpoints_dir_from_config veto / no-config cases --------


@pytest.mark.parametrize(
    "task, eval_",
    [
        pytest.param(
            CheckpointDisabled(),
            CheckpointConfig(trigger=TurnInterval(every=1)),
            id="task_veto",
        ),
        pytest.param(
            CheckpointConfig(trigger=TurnInterval(every=1)),
            CheckpointDisabled(),
            id="eval_veto",
        ),
        pytest.param(None, None, id="no_config"),
    ],
)
def test_eval_dir_from_config_returns_none(
    task: CheckpointConfig | CheckpointDisabled | None,
    eval_: CheckpointConfig | CheckpointDisabled | None,
) -> None:
    assert eval_checkpoints_dir_from_config("/logs/run.eval", task, eval_) is None


def test_eval_dir_from_config_enabled_returns_dir() -> None:
    out = eval_checkpoints_dir_from_config(
        "/logs/run.eval", None, CheckpointConfig(trigger=TurnInterval(every=1))
    )
    assert out is not None and "run.checkpoints" in out


# --- retention="delete" after the eval ends --------------------------


def _checkpoint_files(checkpoints_location: Path) -> list[Path]:
    return list(checkpoints_location.glob("*.checkpoints/*/ckpt-*.json"))


@solver
def _checkpoint_then(*, fail: bool = False, drain: bool = False) -> Solver:
    """Commit one checkpoint, then optionally drain the task or fail."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with checkpointer() as cp:
            await cp.checkpoint()
        if drain:
            active = sample_active()
            assert active is not None
            eval_state = get_eval_state(active.eval_id)
            assert eval_state is not None
            drain_task(eval_state.task_id)
        if fail:
            raise RuntimeError("fails after its checkpoint")
        return state

    return solve


async def _run(
    tmp_path: Path,
    *,
    task_retention: Literal["delete", "retain"] | None = None,
    eval_retention: Literal["delete", "retain"] | None = None,
    fail: bool = False,
    drain: bool = False,
) -> tuple[str, bool]:
    """Run a checkpointing eval; return its status and whether its checkpoints remain."""
    checkpoints_location = tmp_path / "checkpoints"
    log = (
        await eval_async(
            Task(
                dataset=[Sample(id=i, input="x", target="x") for i in (1, 2)],
                solver=_checkpoint_then(fail=fail, drain=drain),
                checkpoint=CheckpointConfig(
                    checkpoints_location=str(checkpoints_location),
                    retention=task_retention,
                ),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            checkpoint=(
                CheckpointConfig(retention=eval_retention)
                if eval_retention is not None
                else None
            ),
            max_samples=1,
        )
    )[0]
    return log.status, bool(_checkpoint_files(checkpoints_location))


@pytest.mark.parametrize(
    "task_retention, eval_retention, kept",
    [
        pytest.param(None, None, False, id="default"),
        pytest.param("delete", None, False, id="task_delete"),
        pytest.param("retain", None, True, id="task_retain"),
        pytest.param(None, "retain", True, id="eval_retain"),
        pytest.param("retain", "delete", False, id="eval_overrides_task"),
    ],
)
async def test_retention_on_success(
    tmp_path: Path,
    task_retention: Literal["delete", "retain"] | None,
    eval_retention: Literal["delete", "retain"] | None,
    kept: bool,
) -> None:
    """A successful eval deletes its checkpoints dir unless retention resolves to "retain"."""
    status, remain = await _run(
        tmp_path, task_retention=task_retention, eval_retention=eval_retention
    )
    assert status == "success"
    assert remain is kept
    # the whole eval checkpoints dir goes, not just its checkpoint files
    assert any((tmp_path / "checkpoints").glob("*.checkpoints")) is kept


async def test_retention_keeps_checkpoints_on_error(tmp_path: Path) -> None:
    """An errored eval keeps its checkpoints: a retry resumes from them."""
    status, remain = await _run(tmp_path, fail=True)
    assert status == "error"
    assert remain


async def test_retention_keeps_checkpoints_on_drain(tmp_path: Path) -> None:
    """A drained eval keeps its checkpoints though its log reads success.

    The drain abandons the queued sample, and a later eval-set pass re-runs
    it, possibly from this attempt's checkpoints.
    """
    status, remain = await _run(tmp_path, drain=True)
    assert status == "success"
    assert remain


async def test_retention_delete_failure_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed delete logs a warning and the eval still succeeds."""

    async def fail_delete(eval_dir: str) -> None:
        raise OSError("simulated delete failure")

    monkeypatch.setattr(task_run_module, "delete_eval_checkpoints_dir", fail_delete)
    task_run_module.py_logger.addHandler(caplog.handler)
    try:
        status, remain = await _run(tmp_path)
    finally:
        task_run_module.py_logger.removeHandler(caplog.handler)
    assert status == "success"
    assert remain
    assert any(
        r.levelno == logging.WARNING and "simulated delete failure" in r.getMessage()
        for r in caplog.records
    )


_SampleFailure = Literal["error", "cancel", "unserializable"]


@solver
def _checkpoint_record_attempt(attempts_file: str, failure: _SampleFailure) -> Solver:
    """Append each sample run's checkpointer attempt to ``attempts_file``.

    On its first run, after its checkpoint, sample 2 errors or is cancelled
    by an operator (``failure``). For "unserializable" the task's scorer
    fails the sample's log serialization instead.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with checkpointer() as cp:
            with open(attempts_file, "a") as f:
                f.write(f"{state.sample_id} {cp.attempt}\n")
            if cp.attempt == "initial":
                await cp.checkpoint()
                if state.sample_id == 2 and failure == "error":
                    raise RuntimeError("fails after its checkpoint")
                if state.sample_id == 2 and failure == "cancel":
                    active = sample_active()
                    assert active is not None
                    active.interrupt("cancel")
                    await anyio.sleep_forever()
        return state

    return solve


@scorer(metrics=[accuracy()])
def _deep_metadata_for_sample_2() -> Scorer:
    """Score sample 2 with metadata the log cannot serialize."""

    async def score(state: TaskState, target: Target) -> Score:
        deep: dict[str, Any] = {"a": 1}
        if state.sample_id == 2:
            for _ in range(1000):
                deep = {"a": deep}
        return Score(value=1, metadata={"deep": deep})

    return score


@task
def _checkpoint_record_attempt_task(
    checkpoints_location: str, attempts_file: str, failure: _SampleFailure
) -> Task:
    return Task(
        dataset=[Sample(id=i, input="x", target="x") for i in (1, 2)],
        solver=_checkpoint_record_attempt(attempts_file, failure),
        scorer=_deep_metadata_for_sample_2() if failure == "unserializable" else None,
        checkpoint=CheckpointConfig(checkpoints_location=checkpoints_location),
    )


@pytest.mark.parametrize("failure", ["error", "cancel", "unserializable"])
async def test_retention_keeps_checkpoints_when_a_retry_reruns_a_sample(
    tmp_path: Path, failure: _SampleFailure
) -> None:
    """A success log with a sample a retry re-runs keeps its checkpoints.

    Sample 2 ends with an error (tolerated by fail_on_error, an operator
    cancel, or the serialization fallback). eval_retry re-runs it, and it
    resumes from the checkpoint it committed rather than starting fresh.
    """
    checkpoints_location = tmp_path / "checkpoints"
    attempts_file = tmp_path / "attempts.txt"
    log = (
        await eval_async(
            _checkpoint_record_attempt_task(
                str(checkpoints_location), str(attempts_file), failure
            ),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            fail_on_error=False,
            max_samples=1,
        )
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    assert [s.error is not None for s in log.samples] == [False, True]
    assert _checkpoint_files(checkpoints_location)

    retried = (await eval_retry_async(log, log_dir=str(tmp_path / "logs")))[0]
    assert retried.status == "success"
    assert [
        line for line in attempts_file.read_text().splitlines() if line[0] == "2"
    ] == [
        "2 initial",
        # its solver finished, so it resumes from the agent_complete checkpoint
        "2 resume_for_scoring" if failure == "unserializable" else "2 resume",
    ]


def test_eval_set_rerun_resumes_from_checkpoint(tmp_path: Path) -> None:
    """Re-running an eval set resumes a failed sample from its checkpoint.

    The re-run writes a new log, copies the prior checkpoints into a new
    checkpoints dir, and the sample resumes there with its stored state.
    """
    checkpoints_location = tmp_path / "checkpoints"
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")

    def run() -> bool:
        success, _ = eval_set(
            _checkpoint_store_task(
                str(attempts_file), ["1", "2"], ["2"], str(checkpoints_location)
            ),
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=0,
            max_samples=1,
        )
        return success

    assert not run()
    first_dirs = sorted(checkpoints_location.glob("*.checkpoints"))
    assert len(first_dirs) == 1

    assert run()
    assert _attempt_lines(attempts_file, "2") == [
        "2 initial None",
        "2 resume stored-2",
    ]
    # the re-run's own checkpoints dir was deleted after it succeeded
    assert sorted(checkpoints_location.glob("*.checkpoints")) == first_dirs


_RELEASE: anyio.Event | None = None


@solver
def _checkpoint_store_then_fail(attempts_file: str, fail_ids: list[str]) -> Solver:
    """Store a value and checkpoint, then fail the samples in ``fail_ids``.

    Each run records its attempt and the stored value it started with, so a
    resume (value restored from the checkpoint) differs from a fresh run. A
    sample named "waiter" waits for ``_RELEASE``, keeping its eval live.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == "waiter":
            assert _RELEASE is not None
            with anyio.fail_after(60):
                await _RELEASE.wait()
            return state
        async with checkpointer() as cp:
            with open(attempts_file, "a") as f:
                f.write(f"{state.sample_id} {cp.attempt} {state.store.get('marker')}\n")
            if cp.attempt == "initial":
                state.store.set("marker", f"stored-{state.sample_id}")
                await cp.checkpoint()
                if str(state.sample_id) in fail_ids:
                    raise RuntimeError("fails after its checkpoint")
        return state

    return solve


@task
def _checkpoint_store_task(
    attempts_file: str,
    sample_ids: list[str],
    fail_ids: list[str],
    checkpoints_location: str | None = None,
) -> Task:
    return Task(
        dataset=[Sample(id=i, input="x", target="x") for i in sample_ids],
        solver=_checkpoint_store_then_fail(attempts_file, fail_ids),
        checkpoint=CheckpointConfig(checkpoints_location=checkpoints_location),
    )


def _attempt_lines(attempts_file: Path, sample_id: str) -> list[str]:
    return [
        line
        for line in attempts_file.read_text().splitlines()
        if line.split(" ", 1)[0] == sample_id
    ]


def test_eval_set_task_retry_resumes_from_checkpoint(tmp_path: Path) -> None:
    """An automatic eval-set task retry resumes the failed sample from its checkpoint."""
    attempts_file = tmp_path / "attempts.txt"
    success, _ = eval_set(
        _checkpoint_store_task(
            str(attempts_file), ["1", "2"], ["2"], str(tmp_path / "checkpoints")
        ),
        log_dir=str(tmp_path / "logs"),
        model="mockllm/model",
        retry_attempts=1,
        max_samples=1,
    )
    assert success
    assert _attempt_lines(attempts_file, "2") == [
        "2 initial None",
        "2 resume stored-2",
    ]


async def test_requeue_resumes_from_checkpoint(tmp_path: Path) -> None:
    """A sample requeued in a live eval resumes from its checkpoint in the same log."""
    from inspect_ai._control.eval_state import get_eval_states
    from inspect_ai._control.requeue import requeue_sample

    global _RELEASE
    _RELEASE = anyio.Event()
    attempts_file = tmp_path / "attempts.txt"
    logs = []
    async with anyio.create_task_group() as tg:

        async def run_eval() -> None:
            logs.extend(
                await eval_async(
                    _checkpoint_store_task(
                        str(attempts_file),
                        ["s", "waiter"],
                        ["s"],
                        str(tmp_path / "checkpoints"),
                    ),
                    model="mockllm/model",
                    log_dir=str(tmp_path / "logs"),
                    fail_on_error=False,
                    ctl_server=False,
                    max_samples=2,
                )
            )

        tg.start_soon(run_eval)
        with anyio.fail_after(60):
            while not ((states := get_eval_states()) and states[0].errored == 1):
                await anyio.sleep(0.01)
        accepted = await requeue_sample(states[0].eval_id, "s", 1)
        assert accepted is not None and accepted["ok"] is True, accepted
        assert accepted["changed"] is True
        # the eval waits for the accepted requeue
        _RELEASE.set()

    (log,) = logs
    assert log.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


@solver
def _fail_before_first_checkpoint(attempts_file: str) -> Solver:
    """Fail sample "s" on its first run, before any checkpoint.

    A sample named "waiter" waits for ``_RELEASE``, keeping its eval live.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == "waiter":
            assert _RELEASE is not None
            with anyio.fail_after(60):
                await _RELEASE.wait()
            return state
        async with checkpointer() as cp:
            first = not Path(attempts_file).exists()
            with open(attempts_file, "a") as f:
                f.write(f"{state.sample_id} {cp.attempt}\n")
            if first:
                raise RuntimeError("fails before its first checkpoint")
            await cp.checkpoint()
        return state

    return solve


@pytest.mark.parametrize("staging", ["plain", "linked"])
async def test_requeue_before_first_checkpoint_starts_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, staging: str
) -> None:
    """A requeued sample with nothing committed has its dir deleted and starts over.

    A link at the eval staging dir, which a local destination does not use,
    is left alone: the requeue and its sibling sample still succeed.
    """
    from inspect_ai._control.eval_state import get_eval_states
    from inspect_ai._control.requeue import requeue_sample

    cache = tmp_path / "cache"
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        lambda subdir: cache / (subdir or ""),
    )
    outside = tmp_path / "outside"
    (outside / "s__1").mkdir(parents=True)
    (outside / "s__1" / "kept").write_text("kept")

    global _RELEASE
    _RELEASE = anyio.Event()
    attempts_file = tmp_path / "attempts.txt"
    checkpoints = tmp_path / "checkpoints"
    logs: list[EvalLog] = []
    async with anyio.create_task_group() as tg:

        async def run_eval() -> None:
            logs.extend(
                await eval_async(
                    Task(
                        dataset=[
                            Sample(id=i, input="x", target="x") for i in ["s", "waiter"]
                        ],
                        solver=_fail_before_first_checkpoint(str(attempts_file)),
                        checkpoint=CheckpointConfig(
                            checkpoints_location=str(checkpoints), retention="retain"
                        ),
                    ),
                    model="mockllm/model",
                    log_dir=str(tmp_path / "logs"),
                    fail_on_error=False,
                    ctl_server=False,
                    max_samples=2,
                )
            )

        tg.start_soon(run_eval)
        with anyio.fail_after(60):
            while not ((states := get_eval_states()) and states[0].errored == 1):
                await anyio.sleep(0.01)
        (sample_dir,) = checkpoints.glob("*.checkpoints/s__1")
        (sample_dir / "stale").write_text("left by the failed attempt")
        if staging == "linked":
            eval_staging = cache / "checkpoints" / sample_dir.parent.stem
            eval_staging.parent.mkdir(parents=True)
            try:
                eval_staging.symlink_to(outside, target_is_directory=True)
            except OSError as ex:
                pytest.skip(f"cannot create symbolic links here: {ex}")
        preview = await requeue_sample(states[0].eval_id, "s", 1, dry_run=True)
        assert preview is not None and preview["ok"] is True, preview
        accepted = await requeue_sample(states[0].eval_id, "s", 1)
        assert accepted is not None and accepted["ok"] is True, accepted
        assert accepted["changed"] is True
        # the eval waits for the accepted requeue
        _RELEASE.set()

    (log,) = logs
    assert log.status == "success"
    assert log.samples is not None
    assert all(sample.error is None for sample in log.samples)
    assert _attempt_lines(attempts_file, "s") == ["s initial", "s initial"]
    assert not (sample_dir / "stale").exists()
    assert list(sample_dir.glob("ckpt-*.json"))
    assert (outside / "s__1" / "kept").read_text() == "kept"


@pytest.mark.parametrize("uri", ["checkpoints_location", "log_dir"])
async def test_file_uri_eval_resumes_sample_with_uri_characters(
    tmp_path: Path, uri: str
) -> None:
    """A sample id with URI-significant characters resumes under a ``file://`` location.

    The checkpoints location is a ``file://`` URI holding ``%41``, which
    fsspec does not decode, so the checkpoint dirs are under that literal
    name.
    """
    sample_id = "50%#x" if os.name == "nt" else "50%#x?y"
    attempts_file = tmp_path / "attempts.txt"
    location = "file://" + (tmp_path / "check%41points").as_posix()
    log_dir = (
        "file://" + (tmp_path / "logs").as_posix()
        if uri == "log_dir"
        else str(tmp_path / "logs")
    )
    log = (
        await eval_async(
            _checkpoint_store_task(
                str(attempts_file),
                [sample_id],
                [sample_id],
                location if uri == "checkpoints_location" else None,
            ),
            model="mockllm/model",
            log_dir=log_dir,
        )
    )[0]
    assert log.status == "error"
    retried = (await eval_retry_async(log, log_dir=log_dir))[0]
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, sample_id) == [
        f"{sample_id} initial None",
        f"{sample_id} resume stored-{sample_id}",
    ]
    root = tmp_path / ("check%41points" if uri == "checkpoints_location" else "logs")
    assert [p.name for p in root.glob("*.checkpoints/*")] == [f"{sample_id}__1"]
    assert not (tmp_path / "checkApoints").exists()


async def test_relative_checkpoints_location_resumes_under_colon_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative checkpoints location stays relative for checkpoint file I/O.

    fsspec reads ``::`` in a path as a chained URL, so a relative location
    must not take on a working directory that holds one.
    """
    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    cwd = tmp_path / "a::b"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], "ckpts"),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


async def test_local_uri_checkpoints_location_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``local://`` checkpoints location copies and restores state."""
    monkeypatch.chdir(tmp_path)
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], "local://ckpts"),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    root = tmp_path / "ckpts"
    assert [p.name for p in root.glob("*.checkpoints/*")] == ["s__1"]


@solver
def _three_checkpoints_then_fail(attempts_file: str) -> Solver:
    """Commit three checkpoints, then fail; a resume commits a fourth and fails."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with checkpointer() as cp:
            with open(attempts_file, "a") as f:
                f.write(f"{state.sample_id} {cp.attempt} {state.store.get('marker')}\n")
            for n in range(1, 4) if cp.attempt == "initial" else [4]:
                state.store.set("marker", f"stored-{n}")
                await cp.checkpoint()
            raise RuntimeError("fails after its checkpoints")

    return solve


async def test_home_checkpoints_location_numbers_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``~`` checkpoints location numbers commits 1, 2, 3 and resumes the last.

    fsspec expands the ``~`` for checkpoint numbering and the resume lookup,
    so the commit writer must put the checkpoint file there too.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        Task(
            dataset=[Sample(id="s", input="x", target="x")],
            solver=_three_checkpoints_then_fail(str(attempts_file)),
            checkpoint=CheckpointConfig(checkpoints_location="~/ckpts"),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        retry_on_error=1,
    )
    assert log.status == "error"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-3"]
    (sample_dir,) = (home / "ckpts").glob("*.checkpoints/s__1")
    assert sorted(p.name for p in sample_dir.glob("ckpt-*.json")) == [
        f"ckpt-0000{n}.json" for n in range(1, 5)
    ]


async def test_loaded_log_with_escaped_file_uri_resumes(tmp_path: Path) -> None:
    """An ``EvalLog`` whose location is a percent-escaped ``file://`` URI resumes.

    Its checkpoints are beside the decoded path, where the first attempt wrote.
    """
    attempts_file = tmp_path / "attempts.txt"
    log_dir = tmp_path / "logs with space"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir=str(log_dir),
    )
    assert log.status == "error"
    loaded = log.model_copy(update={"location": Path(log.location).as_uri()})
    assert "%20" in loaded.location

    (retried,) = await eval_retry_async(loaded, log_dir=str(log_dir))
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert not (tmp_path / "logs%20with%20space").exists()


@pytest.mark.parametrize("caller", ["eval_retry", "eval_set"])
def test_listed_file_uri_log_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """A log that ``list_eval_logs()`` names as a ``file://`` URI resumes.

    The URI keeps the ``%`` in the log dir and the log name unescaped. fsspec
    reads it literally, so the checkpoint link checks and directories must
    too. (A ``%`` followed by two hex digits, ``#`` or ``?`` would fail the
    prior log's read before any checkpoint code runs.)
    """
    monkeypatch.setenv("INSPECT_EVAL_LOG_FILE_PATTERN", "{task}_50%_{id}")
    log_dir = str(tmp_path / "logs 50% x")
    attempts_file = tmp_path / "attempts.txt"

    def checkpoint_task() -> Task:
        return _checkpoint_store_task(str(attempts_file), ["1", "2"], ["2"])

    if caller == "eval_set":

        def run() -> bool:
            success, _ = eval_set(
                checkpoint_task(),
                log_dir=log_dir,
                model="mockllm/model",
                retry_attempts=0,
                max_samples=1,
            )
            return success

        assert not run()
        (info,) = list_eval_logs(log_dir)
        assert info.name.startswith("file://") and "50% x" in info.name
        assert "_50%_" in info.name.rsplit("/", 1)[-1]
        assert run()
    else:
        (log,) = eval(
            checkpoint_task(), model="mockllm/model", log_dir=log_dir, max_samples=1
        )
        assert log.status == "error"
        (info,) = list_eval_logs(log_dir)
        assert info.name.startswith("file://") and "50% x" in info.name
        assert "_50%_" in info.name.rsplit("/", 1)[-1]
        (retried,) = eval_retry(info, log_dir=log_dir)
        assert retried.status == "success"
    assert _attempt_lines(attempts_file, "2") == [
        "2 initial None",
        "2 resume stored-2",
    ]


@solver
def _checkpoint_then_plant_link(
    attempts_file: str, checkpoints: str, outside: str, plant: str
) -> Solver:
    """Checkpoint, then put a link in the sample's own dir and fail.

    ``plant`` is ``repo`` (the host restic repo becomes a link),
    ``payload`` (a link inside the repo) or ``fresh`` (a link inside the
    repo, planted before any checkpoint is taken). A sample named "waiter"
    waits for ``_RELEASE``.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == "waiter":
            assert _RELEASE is not None
            with anyio.fail_after(60):
                await _RELEASE.wait()
            return state
        async with checkpointer() as cp:
            with open(attempts_file, "a") as f:
                f.write(f"{state.sample_id} {cp.attempt}\n")
            if plant != "fresh":
                await cp.checkpoint()
            (sample_dir,) = Path(checkpoints).glob(
                f"*.checkpoints/{state.sample_id}__1"
            )
            host = sample_dir / "restic" / "host"
            if plant == "repo":
                shutil.rmtree(host)
                host.symlink_to(outside, target_is_directory=True)
            else:
                (host / "keys" / "planted").symlink_to(Path(outside) / "kept")
            raise RuntimeError("fails after its checkpoint")

    return solve


@pytest.mark.parametrize(
    "mode,plant",
    [
        ("retry", "repo"),
        ("retry", "payload"),
        ("retry", "fresh"),
        ("requeue", "repo"),
        ("requeue", "payload"),
    ],
)
async def test_same_log_resume_refuses_link_in_sample_dir(
    tmp_path: Path, mode: str, plant: str
) -> None:
    """A sample retry or requeue checks the dir it reuses before restic uses it.

    A requeue is refused by its resume lookup; a retry fails the sample.
    ``fresh`` is a sample retry before the first checkpoint: it starts over
    in the same dir.
    """
    from inspect_ai._control.eval_state import get_eval_states
    from inspect_ai._control.requeue import requeue_sample

    try:
        (tmp_path / "probe").symlink_to(tmp_path)
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")

    global _RELEASE
    _RELEASE = anyio.Event()
    attempts_file = tmp_path / "attempts.txt"
    checkpoints = tmp_path / "checkpoints"
    sample_ids = ["s"] if mode == "retry" else ["s", "waiter"]

    async def run_eval() -> list[EvalLog]:
        return await eval_async(
            Task(
                dataset=[Sample(id=i, input="x", target="x") for i in sample_ids],
                solver=_checkpoint_then_plant_link(
                    str(attempts_file), str(checkpoints), str(outside), plant
                ),
                checkpoint=CheckpointConfig(checkpoints_location=str(checkpoints)),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            fail_on_error=False,
            retry_on_error=1 if mode == "retry" else 0,
            ctl_server=False,
            max_samples=2,
        )

    logs: list[EvalLog] = []
    if mode == "retry":
        logs = await run_eval()
    else:
        async with anyio.create_task_group() as tg:

            async def run_in_background() -> None:
                logs.extend(await run_eval())

            tg.start_soon(run_in_background)
            with anyio.fail_after(60):
                while not ((states := get_eval_states()) and states[0].errored == 1):
                    await anyio.sleep(0.01)
            refused = await requeue_sample(states[0].eval_id, "s", 1)
            assert refused is not None and refused["ok"] is False, refused
            assert "link" in refused["error"]
            _RELEASE.set()

    (log,) = logs
    assert log.samples is not None
    (sample,) = [s for s in log.samples if s.id == "s"]
    assert sample.error is not None
    if mode == "retry":
        assert "link" in sample.error.message
    assert _attempt_lines(attempts_file, "s") == ["s initial"]
    assert [p.name for p in outside.iterdir()] == ["kept"]
    assert (outside / "kept").read_text() == "kept"
