"""Tests for eval checkpoints dir path computation and retention."""

from __future__ import annotations

import importlib
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch
from uuid import uuid4

import anyio
import pytest

import inspect_ai._eval.task.run as task_run_module
from inspect_ai import (
    Task,
    eval_async,
    eval_retry_async,
    eval_set,
    task,
)
from inspect_ai._control.cancel import drain_task
from inspect_ai._control.eval_state import get_eval_state
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import local_path
from inspect_ai._util.log_layout import check_checkpoint_path
from inspect_ai.dataset import Sample
from inspect_ai.event import InfoEvent
from inspect_ai.log import (
    EvalLog,
    list_eval_logs,
    read_eval_log_async,
    write_eval_log_async,
)
from inspect_ai.log._samples import sample_active
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import checkpointer
from inspect_ai.util._checkpoint import CheckpointConfig, TurnInterval
from inspect_ai.util._checkpoint._layout import (
    delete_sample_checkpoints_dir,
    eval_checkpoints_dir,
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout._paths import sample_dir_segment
from inspect_ai.util._checkpoint._layout.eval_checkpoints_dir import (
    eval_checkpoints_dir_from_config,
)
from inspect_ai.util._checkpoint.config import CheckpointDisabled


def _local(parent: str, name: str) -> Path:
    """The plain local path ``eval_checkpoints_dir`` gives on this platform."""
    return Path(os.path.abspath(parent), name)


def _ckpt(log_location: str, override: str | None, base_dir: str | None = None) -> Path:
    """A local ``eval_checkpoints_dir`` result, compared as a path (separators vary)."""
    return Path(eval_checkpoints_dir(log_location, override, base_dir))


def test_eval_checkpoints_dir_strips_eval_suffix() -> None:
    assert _ckpt("/logs/foo.eval", None) == _local("/logs", "foo.checkpoints")


def test_eval_checkpoints_dir_strips_recovered_suffix() -> None:
    assert _ckpt("/logs/foo-recovered.eval", None) == _local("/logs", "foo.checkpoints")


def test_eval_checkpoints_dir_passthrough_when_no_eval_suffix() -> None:
    assert _ckpt("/logs/raw_name", None) == _local("/logs", "raw_name.checkpoints")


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
    assert _ckpt("/logs/foo.eval", "/scratch/ckpts") == _local(
        "/scratch/ckpts", "foo.checkpoints"
    )


def test_eval_checkpoints_dir_with_recovered_override_root() -> None:
    assert _ckpt("/logs/foo-recovered.eval", "/scratch/ckpts") == _local(
        "/scratch/ckpts", "foo.checkpoints"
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
    assert _ckpt("/logs/foo.eval", "/scratch/ckpts/") == _local(
        "/scratch/ckpts", "foo.checkpoints"
    )


@pytest.mark.parametrize(
    "spelling", ["plain", "relative", "home", "file_uri", "local_uri"]
)
@pytest.mark.parametrize("via", ["log_dir", "override"])
def test_local_checkpoints_location_resolves_to_one_plain_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str, via: str
) -> None:
    """Plain, relative and ``file://`` spellings give the same plain path.

    A ``file://`` URI is decoded with ``local_path``; the sample dir name is
    used literally. ``~`` and ``local://`` are returned as main derives them.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(home)
    plain = home / "a b%41"

    def spelled(path: Path) -> str:
        rel = path.relative_to(home).as_posix()
        return {
            "plain": str(path),
            "relative": rel,
            "home": f"~/{rel}",
            "file_uri": path.as_uri(),
            "local_uri": f"local://{path.as_posix()}",
        }[spelling]

    def checkpoints_dir(log_name: str) -> str:
        if via == "log_dir":
            return eval_checkpoints_dir(spelled(plain / log_name), None)
        return eval_checkpoints_dir(str(tmp_path / "logs" / log_name), spelled(plain))

    eval_dir = checkpoints_dir("xA.eval")
    if spelling in ("home", "local_uri"):
        assert eval_dir == f"{spelled(plain)}/xA.checkpoints"
    else:
        assert Path(eval_dir) == plain / "xA.checkpoints"
    assert sample_checkpoints_dir(eval_dir, "%2e%2e%2fv", 1) == (
        f"{eval_dir}/%2e%2e%2fv__1"
    )


def test_relative_location_resolves_against_the_given_base_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative location resolves against ``base_dir``, not the current directory."""
    monkeypatch.chdir(tmp_path)
    base = tmp_path / "launch"
    assert _ckpt("logs/x.eval", None, str(base)) == base / "logs" / "x.checkpoints"
    assert _ckpt("/logs/x.eval", "ckpts", str(base)) == base / "ckpts" / "x.checkpoints"


def test_checkpoints_dir_holding_double_colon_is_refused(tmp_path: Path) -> None:
    """A local checkpoints dir holding ``::`` (a chained URL to fsspec) is refused.

    That includes a relative location resolved under a ``::`` directory.
    The dir is derived as usual; the run refuses it before using storage.
    """
    for path in [
        eval_checkpoints_dir("/logs/x.eval", "ckpts", str(tmp_path / "a::b")),
        eval_checkpoints_dir(str(tmp_path / "a::b" / "x.eval"), None),
    ]:
        with pytest.raises(ValueError, match="holds '::'"):
            check_checkpoint_path(path, "Checkpoints dir")


@pytest.mark.skipif(os.name == "nt", reason="POSIX file names are bytes")
def test_undecodable_escapes_in_a_file_uri_log_name_stay_distinct() -> None:
    """Under a ``file://`` override, ``%FE`` and ``%FF`` keep distinct names.

    The name is decoded to the filesystem's bytes, not with replacement
    characters.
    """
    root = Path(os.path.abspath(os.sep)).as_uri()
    fe = _ckpt(f"{root}logs/a%FE.eval", "file:///ckpts")
    ff = _ckpt(f"{root}logs/a%FF.eval", "file:///ckpts")
    assert fe != ff
    assert os.fsencode(fe.name) == b"a\xfe.checkpoints"
    assert os.fsencode(ff.name) == b"a\xff.checkpoints"


@pytest.mark.parametrize("name", ["Q#1", "pct%41", "a?b"])
def test_log_name_with_uri_characters_is_used_as_written(
    tmp_path: Path, name: str
) -> None:
    """A local log name holding ``%``, ``#`` or ``?`` names its checkpoints dir as is."""
    assert _ckpt(str(tmp_path / f"{name}.eval"), None) == (
        tmp_path / f"{name}.checkpoints"
    )


def test_file_uri_location_is_decoded_with_local_path() -> None:
    """A ``file://`` log is decoded with ``local_path``, as the startup copy was.

    A listing name keeps ``%41`` as written, so it is decoded too: such a
    name splits across two dirs, as it did before.
    """
    base = Path(os.path.abspath(os.sep)) / "logs"
    assert _ckpt((base / "my log.eval").as_uri(), None) == base / "my log.checkpoints"
    assert _ckpt(f"file://{base.as_posix()}/pct%41.eval", None) == (
        base / "pctA.checkpoints"
    )


@pytest.mark.parametrize(
    "override",
    ["/ckpts", "file:///ckpts", "s3://bucket/ckpts"],
    ids=["local", "file_uri", "s3"],
)
def test_file_uri_log_name_is_decoded_only_under_a_file_uri_override(
    override: str,
) -> None:
    """Under a ``file://`` override, a ``file://`` log's name is percent-decoded.

    That is the name the startup copy used on main. A plain path or S3
    override keeps the name as written, as main does.
    """
    log = (Path(os.path.abspath(os.sep)) / "logs" / "a b.eval").as_uri()
    decoded = {
        "a%2Fb": "b",
        "x%3Fy%23z": "x?y#z",
        "a%20b": "a b",
        "a%41": "aA",
        "aA": "aA",
    }
    for name, local_name in decoded.items():
        location = log.replace("a%20b.eval", f"{name}.eval")
        if override.startswith("s3://"):
            assert eval_checkpoints_dir(location, override) == (
                f"{override}/{name}.checkpoints"
            )
        elif override == "/ckpts":
            assert _ckpt(location, override) == _local("/ckpts", f"{name}.checkpoints")
        else:
            assert _ckpt(location, override) == _local(
                "/ckpts", f"{local_name}.checkpoints"
            )


@pytest.mark.parametrize("override", ["/ckpts", "file:///ckpts"])
def test_raw_hash_in_file_uri_log_dir_keeps_log_names_distinct(override: str) -> None:
    """Under an override, a raw ``#`` or ``?`` in a ``file://`` log's dir does not cut its name.

    Two logs in that dir get their own checkpoints dirs.
    """
    root = Path(os.path.abspath(os.sep)).as_uri()
    for raw in ["#", "?"]:
        x = _ckpt(f"{root}logs/a{raw}b/x.eval", override)
        y = _ckpt(f"{root}logs/a{raw}b/y.eval", override)
        assert x == _local("/ckpts", "x.checkpoints")
        assert y == _local("/ckpts", "y.checkpoints")


def test_relative_location_naming_a_filesystem_is_not_joined(tmp_path: Path) -> None:
    """A relative location with a ``name:`` prefix is returned as main derives it."""
    assert eval_checkpoints_dir("/logs/x.eval", "mem:ckpts", str(tmp_path)) == (
        "mem:ckpts/x.checkpoints"
    )


def test_log_at_a_filesystem_root_keeps_its_companion_there() -> None:
    """A log at a filesystem root (a drive root on Windows) gets its companion there."""
    root = Path(os.path.abspath(os.sep))
    assert _ckpt(str(root / "x.eval"), None) == root / "x.checkpoints"


def test_remote_log_name_is_kept_under_a_remote_location() -> None:
    """Only a local checkpoints dir restricts the log name."""
    assert (
        eval_checkpoints_dir("s3://bucket/logs/x%41.eval", None)
        == "s3://bucket/logs/x%41.checkpoints"
    )


_ON = CheckpointConfig()


def test_file_uri_with_localhost_or_drive_authority_is_accepted() -> None:
    """``file://localhost/`` names the local machine, like ``file:///``.

    On Windows a drive may stand as the host (``file://C:/logs``).
    """
    root = Path(os.path.abspath(os.sep))
    log = root / "logs" / "x.eval"
    expected = root / "logs" / "x.checkpoints"
    localhost_uri = "file://localhost" + log.as_uri().removeprefix("file://")
    assert _ckpt(localhost_uri, None) == expected
    assert _ckpt(log.as_uri(), None) == expected
    if os.name == "nt":
        assert (
            eval_checkpoints_dir("file://C:/logs/x.eval", None)
            == "C:\\logs\\x.checkpoints"
        )


@pytest.mark.parametrize("prefix", ["file://C:", "file:///C:"])
def test_windows_listed_file_uri_keeps_its_drive(prefix: str) -> None:
    """A Windows listing name, with the drive as host or after ``///``, keeps it."""
    if os.name != "nt":
        pytest.skip("drive paths are Windows only")
    assert (
        eval_checkpoints_dir(f"{prefix}/logs/a b/x.json", None)
        == "C:\\logs\\a b\\x.json.checkpoints"
    )


def test_backslash_log_name_maps_as_on_main() -> None:
    """A POSIX log name holding a backslash keeps the companion main wrote.

    Main split such a name at the backslash, so its checkpoints dir is the
    one a run on main left behind.
    """
    if os.name == "nt":
        pytest.skip("a backslash separates path components on Windows")
    assert eval_checkpoints_dir("/logs/a\\b.eval", None) == "/logs/a/b.checkpoints"
    assert (
        eval_checkpoints_dir("s3://bucket/logs/a\\b.eval", None)
        == "s3://bucket/logs/a/b.checkpoints"
    )


def test_is_single_component_follows_the_given_path_rules() -> None:
    """A name with a separator or a drive is not one component."""
    import ntpath
    import posixpath

    from inspect_ai._util.log_layout import is_single_component

    assert not is_single_component("C:x.checkpoints", ntpath)
    assert not is_single_component("a\\b.checkpoints", ntpath)
    assert is_single_component("x.checkpoints", ntpath)
    assert is_single_component("C:x.checkpoints", posixpath)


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


def test_eval_set_rerun_resumes_from_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-running an eval set resumes a failed sample from its checkpoint.

    The re-run writes a new log, copies the prior checkpoints into a new
    checkpoints dir, and the sample resumes there with its stored state.
    A relative location resolves under the working directory for all of
    it, deletion included.
    """
    monkeypatch.chdir(tmp_path)
    checkpoints_location = tmp_path / "checkpoints"
    override = "checkpoints"
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")

    def run() -> bool:
        success, _ = eval_set(
            _checkpoint_store_task(str(attempts_file), ["1", "2"], ["2"], override),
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


def _move_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the home dir at ``tmp_path / "home"``, keeping the restic binary cache."""
    from inspect_ai._util.appdirs import inspect_cache_dir

    bin_dir = inspect_cache_dir("bin")
    monkeypatch.setattr(
        "inspect_ai.util._restic.resolver.inspect_cache_dir",
        lambda *_, **__: bin_dir,
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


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


def test_eval_set_task_retry_resumes_from_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An automatic eval-set task retry resumes the failed sample from its checkpoint.

    The first attempt's solver changed the working directory; the retry
    still resolves the relative location against the original one.
    """
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    attempts_file = tmp_path / "attempts.txt"
    success, _ = eval_set(
        _chdir_task(str(attempts_file), str(elsewhere)),
        log_dir=str(tmp_path / "logs"),
        model="mockllm/model",
        retry_attempts=1,
        retry_immediate=True,
        retry_wait=0.01,
    )
    assert success
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert list((tmp_path / "ckpts").glob("*.checkpoints/s__1/ckpt-00001.json"))
    assert not (elsewhere / "ckpts").exists()


async def test_same_log_retry_with_home_log_dir_restores_from_the_written_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``retry_on_error`` retry with a ``~`` log dir restores beside the written log."""
    home = _move_home(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir="~/logs",
        retry_on_error=1,
    )
    assert log.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    written = Path(log.location)
    assert written.parent == tmp_path / "~" / "logs"
    assert not (written.parent / f"{written.stem}.checkpoints").exists()
    assert not (home / "logs").exists()


@solver
def _chdir_then_store(attempts_file: str, cwd: str) -> Solver:
    """Change the working directory, then run ``_checkpoint_store_then_fail``."""
    inner = _checkpoint_store_then_fail(attempts_file, ["s"])

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        os.chdir(cwd)
        return await inner(state, generate)

    return solve


@task
def _chdir_task(attempts_file: str, cwd: str) -> Task:
    return Task(
        dataset=[Sample(id="s", input="x", target="x")],
        solver=_chdir_then_store(attempts_file, cwd),
        checkpoint=CheckpointConfig(checkpoints_location="ckpts"),
    )


async def test_relative_location_under_double_colon_dir_fails_before_the_solver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative location resolved under a ``::`` working dir fails the task.

    The error is in the log, and no sample's solver runs.
    """
    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    launch = tmp_path / "a::b"
    launch.mkdir()
    monkeypatch.chdir(launch)
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], [], "ckpts"),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert log.status == "error"
    assert log.error is not None and "holds '::'" in log.error.message
    assert not attempts_file.exists()


async def test_preview_with_a_double_colon_location_returns_as_on_main(
    tmp_path: Path,
) -> None:
    """A preview (``run_samples=False``) with a ``::`` location returns its usual log.

    It uses no checkpoint storage, so the ``::`` refusal does not apply.
    """
    (log,) = await eval_async(
        _checkpoint_store_task(
            str(tmp_path / "attempts.txt"), ["s"], [], str(tmp_path / "a::b")
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        run_samples=False,
    )
    assert log.status == "started"
    assert log.error is None


async def test_relative_location_stays_put_when_a_solver_changes_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative checkpoints location resolves once, at task start.

    A solver that changes the working directory does not move where its
    sample checkpoints, resumes or is deleted after success.
    """
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    attempts_file = tmp_path / "attempts.txt"
    deleted: list[str] = []
    real_retention = task_run_module._apply_checkpoint_retention

    async def retention(eval_dir: str, *args: Any) -> None:
        assert list(Path(eval_dir).glob("s__1/ckpt-00001.json"))
        deleted.append(eval_dir)
        await real_retention(eval_dir, *args)

    monkeypatch.setattr(task_run_module, "_apply_checkpoint_retention", retention)
    (log,) = await eval_async(
        Task(
            dataset=[Sample(id="s", input="x", target="x")],
            solver=_chdir_then_store(str(attempts_file), str(elsewhere)),
            checkpoint=CheckpointConfig(checkpoints_location="ckpts"),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        retry_on_error=1,
    )
    assert log.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert len(deleted) == 1 and Path(deleted[0]).parent == tmp_path / "ckpts"
    assert list((tmp_path / "ckpts").iterdir()) == []
    assert not (elsewhere / "ckpts").exists()


async def test_requeue_resumes_from_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sample requeued in a live eval resumes from its checkpoint in the same log.

    With a relative location the requeue's lookup, the resume and the
    deletion after success all use the dir under the working directory.
    """
    from inspect_ai._control.eval_state import get_eval_states
    from inspect_ai._control.requeue import requeue_sample

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "checkpoints"
    override = "checkpoints"
    global _RELEASE
    _RELEASE = anyio.Event()
    attempts_file = tmp_path / "attempts.txt"
    logs = []
    async with anyio.create_task_group() as tg:

        async def run_eval() -> None:
            logs.extend(
                await eval_async(
                    _checkpoint_store_task(
                        str(attempts_file), ["s", "waiter"], ["s"], override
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
        assert list(root.glob("*.checkpoints/s__1/ckpt-00001.json"))
        accepted = await requeue_sample(states[0].eval_id, "s", 1)
        assert accepted is not None and accepted["ok"] is True, accepted
        assert accepted["changed"] is True
        assert accepted["status"] == "error"
        assert accepted["resume_from_checkpoint"] is True
        # the eval waits for the accepted requeue
        _RELEASE.set()

    (log,) = logs
    assert log.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    # deleted after the success (retention "delete")
    assert root.is_dir() and not list(root.iterdir())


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
        lambda subdir, create=True: cache / (subdir or ""),
    )
    outside = tmp_path / "outside"
    (outside / "s__1").mkdir(parents=True)
    (outside / "s__1" / "kept").write_text("kept")

    if staging == "linked":
        try:
            (tmp_path / "probe").symlink_to(outside, target_is_directory=True)
        except OSError as ex:
            pytest.skip(f"cannot create symbolic links here: {ex}")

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
            eval_staging.symlink_to(outside, target_is_directory=True)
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


@task
def _three_checkpoints_task(
    attempts_file: str, sample_id: str, checkpoints_location: str | None
) -> Task:
    return Task(
        dataset=[Sample(id=sample_id, input="x", target="x")],
        solver=_three_checkpoints_then_fail(attempts_file),
        checkpoint=CheckpointConfig(
            checkpoints_location=checkpoints_location, retention="retain"
        ),
    )


async def test_escaped_file_uri_location_resumes_after_several_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An eval retry resumes from the startup copy with an escaped ``file://`` location.

    Checkpoint files and restic data share the decoded path, the copy finds
    the committed checkpoints, numbering continues, and a sample id with URI
    characters stays literal. The retry runs from another working directory.
    Other spellings of a location are covered by
    ``test_local_checkpoints_location_resolves_to_one_plain_path``.
    """
    for cwd in ("one", "two"):
        (tmp_path / cwd).mkdir()
    monkeypatch.chdir(tmp_path / "one")
    plain = tmp_path / "a b%41"
    override = plain.as_uri()
    log_dir = str(tmp_path / "logs")
    sample_id = "50%#x" if os.name == "nt" else "50%#x?y"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _three_checkpoints_task(str(attempts_file), sample_id, override),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"

    monkeypatch.chdir(tmp_path / "two")
    (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "error"
    assert _attempt_lines(attempts_file, sample_id) == [
        f"{sample_id} initial None",
        f"{sample_id} resume stored-3",
    ]
    sample_dirs = {
        eval_dir.name: eval_dir / f"{sample_id}__1"
        for eval_dir in plain.iterdir()
        if eval_dir.name.endswith(".checkpoints")
    }
    assert len(sample_dirs) == 2
    retry_dir = sample_dirs[f"{Path(retried.location).stem}.checkpoints"]
    assert sorted(p.name for p in retry_dir.glob("ckpt-*.json")) == [
        f"ckpt-0000{n}.json" for n in range(1, 5)
    ]
    assert (retry_dir / "restic" / "host").is_dir()
    assert not any(
        "%20" in p.name or "%25" in p.name or p.name == "~" for p in tmp_path.rglob("*")
    )


async def test_home_log_dir_checkpoints_follow_the_written_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a ``~`` log dir, every checkpoint step uses the dir beside the written log.

    The log recorder writes under a ``~`` dir in the working directory. The
    checkpointer, the startup copy, the resume and the deletion after a
    successful retry all use the companion beside that log, not the home dir.
    """
    home = _move_home(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir="~/logs",
    )
    assert log.status == "error"
    written = Path(log.location)
    assert written.parent == tmp_path / "~" / "logs"
    first = written.parent / f"{written.stem}.checkpoints"
    assert list(first.glob("s__1/ckpt-*.json"))

    (retried,) = await eval_retry_async(log, log_dir="~/logs")
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    retried_path = Path(retried.location)
    assert retried_path.parent == written.parent
    assert not (retried_path.parent / f"{retried_path.stem}.checkpoints").exists()
    assert first.is_dir()
    assert not (home / "logs").exists()


def test_listed_file_uri_log_resumes(tmp_path: Path) -> None:
    """An eval-set re-run resumes from a log the listing names as a ``file://`` URI.

    The URI keeps the ``%`` in the log dir unescaped; decoding leaves it as
    written, so the prior checkpoints are found beside the log.
    """
    log_dir = str(tmp_path / "logs 50% x")
    attempts_file = tmp_path / "attempts.txt"

    def run() -> bool:
        success, _ = eval_set(
            _checkpoint_store_task(str(attempts_file), ["1", "2"], ["2"]),
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=0,
            max_samples=1,
        )
        return success

    assert not run()
    (info,) = list_eval_logs(log_dir)
    assert info.name.startswith("file://") and "50% x" in info.name
    assert run()
    assert _attempt_lines(attempts_file, "2") == [
        "2 initial None",
        "2 resume stored-2",
    ]


async def test_listed_json_log_with_a_file_uri_override_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listed ``file://`` JSON log resumes from a ``file://`` checkpoints location.

    The listing keeps ``%41`` in the log dir as written; the copy source is
    the override's dir, with the log's name as listed.
    """
    log_dir = str(tmp_path / "logs %41")
    ckpts = (tmp_path / "ck dir").as_uri()
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], ckpts),
        model="mockllm/model",
        log_dir=log_dir,
        log_format="json",
    )
    assert log.status == "error"
    (info,) = list_eval_logs(log_dir)
    written = Path(log.location)
    sources: list[str] = []
    from inspect_ai.util._checkpoint._resume_copy import (
        copy_resume_payloads as real_copy,
    )

    async def record_copy(source_eval_dir: str, destination_eval_dir: str) -> None:
        sources.append(source_eval_dir)
        await real_copy(
            source_eval_dir=source_eval_dir, destination_eval_dir=destination_eval_dir
        )

    monkeypatch.setattr(task_run_module, "copy_resume_payloads", record_copy)
    (retried,) = await eval_retry_async(info, log_dir=log_dir)
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert [Path(source) for source in sources] == [
        tmp_path / "ck dir" / f"{written.name}.checkpoints"
    ]


async def test_listed_json_log_with_an_override_resumes(tmp_path: Path) -> None:
    """A listed ``file://`` JSON log resumes from an explicit checkpoints location.

    The listing keeps ``%41`` in the log dir as written. The override, not
    the log dir, is the parent, so the prior checkpoints are found there.
    """
    log_dir = str(tmp_path / "logs %41")
    ckpts = str(tmp_path / "ckpts")
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], ckpts),
        model="mockllm/model",
        log_dir=log_dir,
        log_format="json",
    )
    assert log.status == "error"
    (info,) = list_eval_logs(log_dir)
    assert "logs %41" in info.name

    (retried,) = await eval_retry_async(info, log_dir=log_dir)
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


async def test_listed_json_log_with_a_literal_escape_in_its_name_resumes(
    tmp_path: Path,
) -> None:
    """A listed JSON log whose name holds a literal ``%41`` resumes under a plain override.

    As on main, the name is kept as written, so the checkpoints are found
    at ``...pct%41.json.checkpoints``, not ``...pctA.json.checkpoints``.
    """
    log_dir = tmp_path / "logs"
    ckpts = tmp_path / "ckpts"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], str(ckpts)),
        model="mockllm/model",
        log_dir=str(log_dir),
        log_format="json",
    )
    assert log.status == "error"
    written = Path(log.location)
    name = f"{written.stem}-pct%41.json"
    written.rename(written.with_name(name))
    (ckpts / f"{written.name}.checkpoints").rename(ckpts / f"{name}.checkpoints")
    (info,) = list_eval_logs(str(log_dir))
    assert info.name.endswith(f"/{name}")

    (retried,) = await eval_retry_async(info, log_dir=str(log_dir))
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


async def test_loaded_log_with_an_escaped_name_resumes_under_an_override(
    tmp_path: Path,
) -> None:
    """A loaded log whose ``file://`` name is escaped resumes from its override.

    The log's name is taken from the decoded location, as main's startup
    copy did, so the prior checkpoints are found under the override.
    """
    log_dir = str(tmp_path / "logs")
    ck = tmp_path / "ck"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], ck.as_uri()),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    written = Path(log.location)
    renamed = written.rename(written.with_name("my log.eval"))
    (ck / f"{written.stem}.checkpoints").rename(ck / "my log.checkpoints")
    loaded = await read_eval_log_async(str(renamed))
    loaded.location = renamed.as_uri()
    assert loaded.location.endswith("my%20log.eval")

    (retried,) = await eval_retry_async(loaded, log_dir=log_dir)
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


@pytest.mark.skipif(os.name == "nt", reason="'\\' is a separator on Windows")
async def test_log_name_holding_a_backslash_resumes_its_own_checkpoints(
    tmp_path: Path,
) -> None:
    """A POSIX log whose name holds a backslash resumes from its own checkpoints.

    Under a ``file://`` override, the decoded name stays one name, so a
    retry does not restore another log's state from ``b.checkpoints``.
    """
    log_dir = str(tmp_path / "logs")
    ck = tmp_path / "ck"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], ck.as_uri()),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    written = Path(log.location)
    renamed = written.rename(written.with_name("a\\b.eval"))
    (ck / f"{written.stem}.checkpoints").rename(ck / "a\\b.checkpoints")
    (ck / "b.checkpoints").mkdir()
    loaded = await read_eval_log_async(str(renamed))
    loaded.location = renamed.as_uri()
    assert loaded.location.endswith("a%5Cb.eval")

    (retried,) = await eval_retry_async(loaded, log_dir=log_dir)
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert list((ck / "b.checkpoints").iterdir()) == []


async def test_returned_json_log_in_an_escaped_file_uri_dir_resumes(
    tmp_path: Path,
) -> None:
    """A JSON log the eval returned resumes when its ``file://`` log dir is escaped.

    The writer stored the log, and its checkpoints, at the decoded path.
    """
    plain = tmp_path / "logs a"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir=plain.as_uri(),
        log_format="json",
    )
    assert log.status == "error" and "%20" in log.location
    (retried,) = await eval_retry_async(log, log_dir=plain.as_uri(), log_format="json")
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


async def test_eval_log_by_escaped_uri_resumes_beside_a_literal_copy(
    tmp_path: Path,
) -> None:
    """An ``.eval`` log retried by its escaped URI resumes from its own checkpoints.

    The ``.eval`` reader decodes the URI, and so does the checkpoints dir,
    even when a copy of the log sits at the URI's literal spelling.
    """
    plain = tmp_path / "logs a"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir=str(plain),
    )
    assert log.status == "error"
    written = Path(log.location)
    (tmp_path / "logs%20a").mkdir()
    shutil.copy(written, tmp_path / "logs%20a" / written.name)

    (retried,) = await eval_retry_async(written.as_uri(), log_dir=str(plain))
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


async def test_parent_relative_locations_checkpoint_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``../logs`` log dir and a ``../ckpts`` checkpoints location work through retry.

    As on main, the checkpoints go under ``ckpts`` beside the working
    directory and a retry resumes from them.
    """
    wd = tmp_path / "wd"
    wd.mkdir()
    monkeypatch.chdir(wd)
    ckpts = tmp_path / "ckpts"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], "../ckpts"),
        model="mockllm/model",
        log_dir="../logs",
    )
    assert log.status == "error"
    assert Path(local_path(log.location)).parent == tmp_path / "logs"
    (first,) = ckpts.glob("*.checkpoints")
    assert list(first.glob("s__1/ckpt-*.json"))

    (retried,) = await eval_retry_async(log, log_dir="../logs")
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert sorted(ckpts.glob("*.checkpoints")) == [first]
    assert not list(wd.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="a local: dir name is POSIX only")
async def test_local_uri_location_checkpoints_as_on_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh eval with a ``local://`` checkpoints location writes its checkpoint.

    As on main, the native side reads the location as a relative path, so
    a ``local:`` dir appears in the working directory.
    """
    monkeypatch.chdir(tmp_path)
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(
            str(attempts_file), ["s"], ["s"], f"local://{tmp_path.as_posix()}/ck"
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert log.status == "error"
    assert log.error is not None and "fails after its checkpoint" in log.error.message
    assert list((tmp_path / "ck").glob("*.checkpoints/s__1/ckpt-00001.json"))


async def test_file_uri_log_dir_keeps_a_uri_like_sample_id_literal(
    tmp_path: Path,
) -> None:
    """Through retry, a ``file://`` log dir keeps a sample id like ``%41`` literal.

    The sample commits and resumes at ``%41__1`` under the log dir, the
    retry's own dir is deleted after it succeeds, and nothing is written
    under a decoded ``A__1``.
    """
    plain = tmp_path / "logs"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["%41"], ["%41"]),
        model="mockllm/model",
        log_dir=plain.as_uri(),
    )
    assert log.status == "error"
    (first,) = plain.glob("*.checkpoints")
    assert list(first.glob("%41__1/ckpt-00001.json"))

    (retried,) = await eval_retry_async(log, log_dir=plain.as_uri())
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "%41") == [
        "%41 initial None",
        "%41 resume stored-%41",
    ]
    assert sorted(p.name for p in plain.glob("*.checkpoints")) == [first.name]
    assert not list(tmp_path.rglob("A__1"))


def _link_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")


async def test_retry_refuses_link_in_prior_checkpoints_before_the_solver(
    tmp_path: Path,
) -> None:
    """A link in the prior attempt's checkpoints fails the retry's task.

    The startup copy refuses it, so no sample runs and the link's target
    is untouched.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    written = Path(log.location)
    _link_or_skip(
        written.parent / f"{written.stem}.checkpoints" / "s__1" / "linked", outside
    )

    (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "error"
    assert retried.error is not None
    assert "checkpoint startup copy failed" in retried.error.message
    assert "it is a link" in retried.error.message
    assert _attempt_lines(attempts_file, "s") == ["s initial None"]
    assert sorted(p.name for p in outside.iterdir()) == ["keep"]


async def test_startup_copy_error_leaves_out_the_prior_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed startup copy does not quote the prior log's location.

    A location URL can carry a password, which must not reach the log.
    """
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir=log_dir,
    )
    prior = f"memory://user:pw-placeholder@host/{uuid4().hex}/prior.eval"
    await write_eval_log_async(log, prior)
    loaded = await read_eval_log_async(prior)

    async def failing_copy(source_eval_dir: str, destination_eval_dir: str) -> None:
        raise RuntimeError("copy refused")

    monkeypatch.setattr(task_run_module, "copy_resume_payloads", failing_copy)
    with caplog.at_level(logging.DEBUG):
        (retried,) = await eval_retry_async(loaded, log_dir=log_dir)
    assert retried.status == "error" and retried.error is not None
    assert "checkpoint startup copy failed" in retried.error.message
    assert "copy refused" in retried.error.message
    assert "pw-placeholder" not in retried.error.message
    assert "pw-placeholder" not in retried.error.traceback
    assert "pw-placeholder" not in caplog.text


@solver
def _fail_first_run(attempts_file: str) -> Solver:
    """Fail a sample's first run before any checkpoint; later runs succeed."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        first = not Path(attempts_file).exists()
        with open(attempts_file, "a") as f:
            f.write(f"{state.sample_id} run\n")
        if first:
            raise RuntimeError("fails before any checkpoint")
        async with checkpointer():
            pass
        return state

    return solve


@task
def _fail_first_run_task(attempts_file: str) -> Task:
    return Task(
        dataset=[Sample(id="s", input="x", target="x")],
        solver=_fail_first_run(attempts_file),
        checkpoint=CheckpointConfig(),
    )


async def test_retry_refuses_link_at_fresh_sample_dir_before_the_solver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link where a retried sample's fresh dir is cleared fails the task.

    The sample has no checkpoint to resume, so its dir is cleared before
    it runs; a link there is refused, the solver does not run, and the
    link's target is untouched.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _fail_first_run_task(str(attempts_file)), model="mockllm/model", log_dir=log_dir
    )
    assert log.status == "error"

    async def delete_after_planting_link(
        eval_dir: str, *args: Any, **kwargs: Any
    ) -> None:
        sample_dir = Path(eval_dir) / "s__1"
        sample_dir.parent.mkdir(parents=True, exist_ok=True)
        _link_or_skip(sample_dir, outside)
        await delete_sample_checkpoints_dir(eval_dir, *args, **kwargs)

    monkeypatch.setattr(
        task_run_module, "delete_sample_checkpoints_dir", delete_after_planting_link
    )
    (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "error"
    assert retried.error is not None and "Refusing to" in retried.error.message
    assert _attempt_lines(attempts_file, "s") == ["s run"]
    assert sorted(p.name for p in outside.iterdir()) == ["keep"]


async def test_retry_refusal_in_one_task_leaves_its_sibling_resuming(
    tmp_path: Path,
) -> None:
    """A link in one task's prior checkpoints fails only that task's retry.

    The sibling task in the same retry copies its own checkpoints and
    resumes; the failed task's solver does not run again.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    logs = await eval_async(
        [
            _checkpoint_store_task(str(attempts_file), ["a"], ["a"]),
            _checkpoint_store_task(str(attempts_file), ["b"], ["b"]),
        ],
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert [log.status for log in logs] == ["error", "error"]
    log_a = next(log for log in logs if log.eval.dataset.sample_ids == ["a"])
    log_b = next(log for log in logs if log.eval.dataset.sample_ids == ["b"])
    planted = Path(eval_checkpoints_dir(log_a.location, None)) / "a__1" / "planted"
    _link_or_skip(planted, outside)

    retried = await eval_retry_async([log_a, log_b], log_dir=log_dir)
    by_sample = {
        log.eval.dataset.sample_ids and log.eval.dataset.sample_ids[0]: log
        for log in retried
    }
    assert by_sample["a"].status == "error"
    assert by_sample["a"].error is not None
    assert "it is a link" in by_sample["a"].error.message
    assert by_sample["b"].status == "success"
    assert _attempt_lines(attempts_file, "a") == ["a initial None"]
    assert _attempt_lines(attempts_file, "b") == ["b initial None", "b resume stored-b"]
    assert sorted(p.name for p in outside.iterdir()) == ["kept"]


async def test_eval_checkpoints_location_wins_over_the_task_through_retry(
    tmp_path: Path,
) -> None:
    """An eval-level checkpoints location is used over the task's in every step.

    The first run writes there, the retry copies from there and resumes,
    and retention deletes the retry's own dir there; the task's location
    is never created.
    """
    task_ckpts = tmp_path / "task-ckpts"
    eval_ckpts = tmp_path / "eval-ckpts"
    eval_checkpoint = CheckpointConfig(checkpoints_location=str(eval_ckpts))
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], str(task_ckpts)),
        model="mockllm/model",
        log_dir=log_dir,
        checkpoint=eval_checkpoint,
    )
    assert log.status == "error"
    (first,) = eval_ckpts.glob("*.checkpoints")
    assert list(first.glob("s__1/ckpt-*.json"))

    (retried,) = await eval_retry_async(
        log, log_dir=log_dir, checkpoint=eval_checkpoint
    )
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert sorted(eval_ckpts.glob("*.checkpoints")) == [first]
    assert not task_ckpts.exists()


async def test_retry_refuses_link_at_resume_lookup_before_the_solver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link found by a retried sample's resume lookup fails the task.

    The lookup refuses the link, the solver does not run, and the link's
    target is untouched.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _fail_first_run_task(str(attempts_file)), model="mockllm/model", log_dir=log_dir
    )
    assert log.status == "error"
    from inspect_ai.util._checkpoint.resume import (
        resolve_resume_checkpoint as real_lookup,
    )

    async def lookup_after_planting_link(eval_dir: str, *args: Any) -> Any:
        sample_dir = Path(eval_dir) / "s__1"
        sample_dir.parent.mkdir(parents=True, exist_ok=True)
        _link_or_skip(sample_dir, outside)
        return await real_lookup(eval_dir, *args)

    monkeypatch.setattr(
        task_run_module, "resolve_resume_checkpoint", lookup_after_planting_link
    )
    (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "error"
    assert retried.error is not None and "Refusing to" in retried.error.message
    assert _attempt_lines(attempts_file, "s") == ["s run"]
    assert sorted(p.name for p in outside.iterdir()) == ["keep"]


@solver
def _link_into_staging_context_between_fires(staging: str, outside: str) -> Solver:
    """Checkpoint, plant a link in the staging ``context/``, then checkpoint again."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with checkpointer() as cp:
            await cp.checkpoint()
            (context_dir,) = Path(staging).glob("*/s__1/context")
            _link_or_skip(context_dir / "linked", Path(outside))
            await cp.checkpoint()
        return state

    return solve


async def test_s3_checkpoint_refuses_link_in_staging_context_at_next_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_s3: None
) -> None:
    """With an S3 destination, a link in local staging ``context/`` fails the next fire.

    The first checkpoint reaches S3; the second is refused before it is
    numbered or shipped, failing the sample at the failure limit, and the
    link's target is untouched.
    """
    from boto3 import client

    staging = tmp_path / "staging"
    staging.mkdir()
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        lambda *_, **__: staging,
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (log,) = await eval_async(
        Task(
            dataset=[Sample(id="s", input="x", target="x")],
            solver=_link_into_staging_context_between_fires(str(staging), str(outside)),
            checkpoint=CheckpointConfig(
                checkpoints_location="s3://test-bucket/ckpts",
                retention="retain",
                max_consecutive_failures=1,
            ),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert log.status == "error"
    assert log.samples is not None
    (sample,) = log.samples
    assert sample.error is not None and "it is a link" in sample.error.traceback
    listed = client("s3").list_objects_v2(Bucket="test-bucket", Prefix="ckpts/")
    names = [obj["Key"].rsplit("/", 1)[-1] for obj in listed.get("Contents", [])]
    assert [n for n in names if n.startswith("ckpt-")] == ["ckpt-00001.json"]
    assert sorted(p.name for p in outside.iterdir()) == ["keep"]


async def test_s3_prefix_holding_double_colon_checkpoints_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_s3: None
) -> None:
    """An S3 checkpoints location holding ``::`` is not refused, as on main.

    The ``::`` refusal is for local paths; S3 takes the prefix as a key.
    """
    staging = tmp_path / "staging"
    staging.mkdir()
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        lambda *_, **__: staging,
    )
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(
            str(attempts_file), ["s"], ["s"], "s3://test-bucket/group::project"
        ),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    assert log.error is not None and "holds '::'" not in log.error.message

    async with AsyncFilesystem():
        (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]


async def test_retry_of_a_log_without_location_does_not_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prior log with no location (read from bytes) has no companion to copy.

    A checkpoints dir at the address an empty location would resolve to
    (the working directory taken as the log) is not used, and the startup
    copy never runs.
    """
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    written = Path(log.location)
    shutil.copytree(
        written.parent / f"{written.stem}.checkpoints",
        tmp_path / f"{cwd.name}.checkpoints",
    )

    copied: list[str] = []

    async def record_copy(source_eval_dir: str, destination_eval_dir: str) -> None:
        copied.append(source_eval_dir)

    monkeypatch.setattr(task_run_module, "copy_resume_payloads", record_copy)
    (retried,) = await eval_retry_async(
        log.model_copy(update={"location": ""}), log_dir=log_dir
    )
    # started fresh, so it fails again after its first checkpoint
    assert retried.status == "error"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s initial None"]
    assert copied == []


async def test_sample_id_holding_double_colon_checkpoints_under_a_hashed_dir(
    tmp_path: Path,
) -> None:
    """A sample id holding ``::`` checkpoints and resumes under a hashed dir name."""
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["a::b"], ["a::b"]),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        retry_on_error=1,
    )
    assert log.status == "success"
    assert _attempt_lines(attempts_file, "a::b") == [
        "a::b initial None",
        "a::b resume stored-a::b",
    ]
    assert "::" not in sample_dir_segment("a::b")


async def test_a_committed_fire_does_not_rescan_for_the_next_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tree is checked once when the scope opens and once per fire.

    After a commit the next span's id is known, so reopening it reads
    nothing.
    """
    impl = importlib.import_module("inspect_ai.util._checkpoint.checkpointer_impl")
    checks: list[str] = []
    real_check = impl.check_checkpoint_tree

    def check(root: str) -> None:
        checks.append(root)
        real_check(root)

    monkeypatch.setattr(impl, "check_checkpoint_tree", check)
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _three_checkpoints_task(str(attempts_file), "s", str(tmp_path / "ckpts")),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert log.status == "error"
    assert len(list((tmp_path / "ckpts").glob("*.checkpoints/s__1/ckpt-*.json"))) == 3
    assert len(checks) == 1 + 3


_METADATA_READS: list[str] = []


@solver
def _plant_link_between_checkpoints(
    checkpoints: str, outside: str, then: str, at: str = "repo"
) -> Solver:
    """Checkpoint, put a link in the sample dir, then fire or open a scope.

    ``at`` is ``repo`` (inside the host repo), ``commit`` (at the next
    checkpoint file's name), or ``sample`` or ``eval`` (the sample or eval
    checkpoints dir moved under ``outside`` and replaced by a link to it). ``then`` is ``fire`` (a second checkpoint) or
    ``scope`` (a checkpoint span opened without firing). The sample
    records ``continued`` in its store when it gets past that step.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with checkpointer() as cp:
            await cp.checkpoint()
            (sample_dir,) = Path(checkpoints).glob("*.checkpoints/s__1")
            if at in ("sample", "eval"):
                root = sample_dir if at == "sample" else sample_dir.parent
                moved = Path(outside) / "moved"
                root.rename(moved)
                root.symlink_to(moved, target_is_directory=True)
            else:
                link = (
                    sample_dir / "ckpt-00002.json"
                    if at == "commit"
                    else sample_dir / "restic" / "host" / "keys" / "planted"
                )
                link.symlink_to(Path(outside) / "kept")
            _METADATA_READS.append("planted")
            if then == "fire":
                await cp.checkpoint()
            else:
                async with cp.span_session():
                    pass
            state.store.set("continued", True)
        return state

    return solve


@pytest.mark.parametrize(
    "then",
    [
        "fire_strict",
        "fire_tolerated",
        "scope",
        "fire_strict_commit",
        "fire_strict_sample",
        "fire_strict_eval",
    ],
)
async def test_checkpoint_refuses_link_put_in_place_after_the_last_one(
    tmp_path: Path, then: str
) -> None:
    """A checkpoint, or a checkpoint span, checks the tree before reading or writing it.

    ``fire_strict``: the second checkpoint fails and fails the sample.
    ``fire_tolerated``: with the default failure policy it is recorded and
    the sample continues. ``scope``: opening a span fails the sample before
    it reads checkpoint files. ``fire_strict_commit``: as ``fire_strict``,
    with the link at the next checkpoint file's name; ``fire_strict_sample``
    and ``fire_strict_eval``, with the sample or eval checkpoints dir
    replaced by a link. Nothing more is committed and the link's target is
    unchanged.
    """
    try:
        (tmp_path / "probe").symlink_to(tmp_path)
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")
    checkpoints = tmp_path / "checkpoints"
    _METADATA_READS.clear()
    layout = importlib.import_module(
        "inspect_ai.util._checkpoint._layout.sample_checkpoints_dir"
    )

    real_list = layout._list_checkpoint_ids

    async def list_ids(sample_dir: str) -> list[int]:
        _METADATA_READS.append(sample_dir)
        return await real_list(sample_dir)

    with patch.object(layout, "_list_checkpoint_ids", list_ids):
        (log,) = await eval_async(
            Task(
                dataset=[Sample(id="s", input="x", target="x")],
                solver=_plant_link_between_checkpoints(
                    str(checkpoints),
                    str(outside),
                    then.split("_")[0],
                    next(
                        (
                            at
                            for at in ("commit", "sample", "eval")
                            if then.endswith(f"_{at}")
                        ),
                        "repo",
                    ),
                ),
                checkpoint=CheckpointConfig(
                    checkpoints_location=str(checkpoints),
                    retention="retain",
                    max_consecutive_failures=0
                    if then.startswith("fire_strict")
                    else None,
                ),
            ),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
        )
    log = await read_eval_log_async(log.location, resolve_attachments=True)
    assert log.samples is not None
    (sample,) = log.samples
    failed = [
        str(event.data["error"])
        for event in sample.events
        if isinstance(event, InfoEvent)
        and isinstance(event.data, dict)
        and event.data.get("event") == "checkpoint_failed"
    ]
    if then == "fire_tolerated":
        assert log.status == "success"
        assert sample.store.get("continued") is True
        # the second checkpoint, and any later one, is refused
        assert failed and all("it is a link" in error for error in failed)
    else:
        assert log.status == "error"
        assert sample.store.get("continued") is None
        if then.startswith("fire_strict"):
            assert len(failed) == 1 and "it is a link" in failed[0]
        else:
            assert failed == []
            assert sample.error is not None
            assert "it is a link" in sample.error.message
    # checkpoint files were read before the link, never after it
    assert _METADATA_READS.index("planted") > 0
    assert _METADATA_READS[-1] == "planted"
    (sample_dir,) = checkpoints.glob("*.checkpoints/s__1")
    committed = [p.name for p in sample_dir.glob("ckpt-*.json") if not p.is_symlink()]
    assert committed == ["ckpt-00001.json"]
    assert (outside / "kept").read_text() == "kept"
    assert sorted(p.name for p in outside.iterdir()) == (
        ["kept", "moved"] if then.endswith(("_sample", "_eval")) else ["kept"]
    )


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
    """A sample retry or requeue checks its sample dir before restic uses it.

    A requeue is refused by its resume lookup; a retry fails the sample.
    ``fresh`` is a sample retry before the first checkpoint: its resume
    lookup refuses the link before the dir would be cleared and recreated.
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
