"""Tests for eval checkpoints dir path computation and retention."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal

import anyio
import pytest

import inspect_ai._eval.task.run as task_run_module
from inspect_ai import Task, eval_async, eval_retry_async, eval_set, task
from inspect_ai._control.cancel import drain_task
from inspect_ai._control.eval_state import get_eval_state
from inspect_ai.dataset import Sample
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
    checkpoints dir, and the sample resumes there.
    """
    checkpoints_location = tmp_path / "checkpoints"
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")

    def run() -> bool:
        success, _ = eval_set(
            _checkpoint_record_attempt_task(
                str(checkpoints_location), str(attempts_file), "error"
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
    assert [
        line for line in attempts_file.read_text().splitlines() if line[0] == "2"
    ] == ["2 initial", "2 resume"]
    # the re-run's own checkpoints dir was deleted after it succeeded
    assert sorted(checkpoints_location.glob("*.checkpoints")) == first_dirs
