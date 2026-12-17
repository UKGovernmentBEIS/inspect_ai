"""Tests for eval checkpoints dir path computation and retention."""

from __future__ import annotations

import importlib
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import anyio
import pytest

import inspect_ai._eval.task.run as task_run_module
from inspect_ai import (
    Task,
    TaskSource,
    enqueue_task,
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
from inspect_ai.event import InfoEvent
from inspect_ai.log import EvalLog, list_eval_logs, read_eval_log_async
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
    prior_eval_checkpoints_dir,
)
from inspect_ai.util._checkpoint.config import CheckpointDisabled


def _local(parent: str, name: str) -> str:
    """The plain local path ``eval_checkpoints_dir`` gives on this platform."""
    return os.path.join(os.path.abspath(parent), name)


def test_eval_checkpoints_dir_strips_eval_suffix() -> None:
    assert eval_checkpoints_dir("/logs/foo.eval", None) == _local(
        "/logs", "foo.checkpoints"
    )


def test_eval_checkpoints_dir_strips_recovered_suffix() -> None:
    assert eval_checkpoints_dir("/logs/foo-recovered.eval", None) == _local(
        "/logs", "foo.checkpoints"
    )


def test_eval_checkpoints_dir_passthrough_when_no_eval_suffix() -> None:
    assert eval_checkpoints_dir("/logs/raw_name", None) == _local(
        "/logs", "raw_name.checkpoints"
    )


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
    assert eval_checkpoints_dir("/logs/foo.eval", "/scratch/ckpts") == _local(
        "/scratch/ckpts", "foo.checkpoints"
    )


def test_eval_checkpoints_dir_with_recovered_override_root() -> None:
    assert eval_checkpoints_dir("/logs/foo-recovered.eval", "/scratch/ckpts") == _local(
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
    assert eval_checkpoints_dir("/logs/foo.eval", "/scratch/ckpts/") == _local(
        "/scratch/ckpts", "foo.checkpoints"
    )


@pytest.mark.parametrize(
    "spelling", ["plain", "relative", "home", "file_uri", "local_uri"]
)
@pytest.mark.parametrize("via", ["log_dir", "override"])
def test_local_checkpoints_location_resolves_to_one_plain_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str, via: str
) -> None:
    """Each spelling of a local location gives the same plain absolute path.

    A ``file://`` URI's directory is decoded; the log name and the sample
    dir name are used literally.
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
    assert eval_dir == os.path.join(plain, "xA.checkpoints")
    assert sample_checkpoints_dir(eval_dir, "%2e%2e%2fv", 1) == (
        f"{eval_dir}/%2e%2e%2fv__1"
    )


@pytest.mark.parametrize("uri", [False, True], ids=["path", "uri"])
def test_log_at_a_filesystem_root_keeps_its_companion_there(uri: bool) -> None:
    """A log at a filesystem root (a drive root on Windows) gets its companion there."""
    root = Path(os.path.abspath(os.sep))
    log = (root / "x.eval").as_uri() if uri else str(root / "x.eval")
    assert eval_checkpoints_dir(log, None) == os.path.join(root, "x.checkpoints")


@pytest.mark.parametrize("location", ["file:/logs", "local:logs"])
def test_other_local_uri_spellings_are_refused(location: str) -> None:
    """A ``file:`` or ``local:`` spelling without ``//`` is refused, not made relative."""
    with pytest.raises(ValueError, match="Unsupported local URI"):
        eval_checkpoints_dir(f"{location}/x.eval", None)
    with pytest.raises(ValueError, match="Unsupported local URI"):
        eval_checkpoints_dir("/logs/x.eval", location)


@pytest.mark.parametrize("host", ["server", "server:445"])
def test_file_uri_with_a_host_is_refused(host: str) -> None:
    """A ``file://`` URI naming a host is refused rather than losing the host."""
    with pytest.raises(ValueError, match="a host"):
        eval_checkpoints_dir(f"file://{host}/share/x.eval", None)
    with pytest.raises(ValueError, match="a host"):
        eval_checkpoints_dir("/logs/x.eval", f"file://{host}/share")


@pytest.mark.parametrize("char", ["%", "#", "?", "\\"])
@pytest.mark.parametrize("where", ["path", "file_uri", "remote_log"])
def test_log_name_with_uri_character_or_backslash_is_refused(
    char: str, where: str
) -> None:
    """A log name holding ``%``, ``#``, ``?`` or a backslash cannot be checkpointed.

    Refused for a local log (with a remote checkpoints dir too), and for a
    remote log whose checkpoints dir is local. The name is never decoded.
    """
    if char == "\\" and where == "path" and os.name == "nt":
        pytest.skip("a backslash separates path components on Windows")
    name = f"x{char}41.eval"
    with pytest.raises(ValueError, match="checkpointing does not support"):
        if where == "path":
            eval_checkpoints_dir(f"/logs/{name}", None)
        elif where == "file_uri":
            eval_checkpoints_dir(f"file:///logs/{name}", "s3://bucket/ckpts")
        else:
            eval_checkpoints_dir(f"s3://bucket/logs/{name}", "/ckpts")


def test_remote_log_name_is_kept_under_a_remote_location() -> None:
    """Only a local checkpoints dir restricts the log name."""
    assert (
        eval_checkpoints_dir("s3://bucket/logs/x%41.eval", None)
        == "s3://bucket/logs/x%41.checkpoints"
    )


@pytest.mark.parametrize("char", ["?", "#"])
def test_file_uri_location_with_query_or_fragment_is_refused(char: str) -> None:
    """An unescaped ``?`` or ``#`` in a ``file://`` location is refused, not dropped.

    The escaped form keeps the character in the directory name.
    """
    with pytest.raises(ValueError, match="query or fragment"):
        eval_checkpoints_dir("/logs/x.eval", f"file:///ckpts{char}a")
    escaped = "%3F" if char == "?" else "%23"
    assert eval_checkpoints_dir("/logs/x.eval", f"file:///ckpts{escaped}a") == (
        _local(os.path.abspath(f"/ckpts{char}a"), "x.checkpoints")
    )


@pytest.mark.parametrize(
    "log, override",
    [
        ("s3://bucket/logs/x#1.eval", None),
        ("s3://bucket/logs/x?1.eval", "s3://bucket/ckpts"),
        ("s3://bucket/logs/x.eval", "s3://bucket/ckpts#a"),
        ("/logs/x.eval", "s3://bucket/ckpts?a"),
    ],
)
def test_s3_checkpoints_dir_with_query_or_fragment_is_refused(
    log: str, override: str | None
) -> None:
    """S3 object keys drop everything from ``?`` or ``#``, so such a dir is refused."""
    with pytest.raises(ValueError, match="S3 object keys"):
        eval_checkpoints_dir(log, override)


_ON = CheckpointConfig()


@pytest.mark.parametrize("uri", ["file://server/logs/x.json", "file://C:/logs/x.json"])
def test_prior_json_log_uri_with_a_host_is_refused(uri: str) -> None:
    """A prior JSON log's ``file://`` authority is checked before its path is used."""
    if os.name == "nt" and "C:" in uri:
        pytest.skip("a drive authority is accepted on Windows")
    refused = prior_eval_checkpoints_dir(uri, _ON, None)
    assert isinstance(refused, ValueError) and "a host" in str(refused)


@pytest.mark.parametrize("present", ["decoded", "literal", "both"])
def test_prior_json_log_checkpoints_are_found_beside_its_file(
    tmp_path: Path, present: str
) -> None:
    """A prior JSON log's checkpoints are found beside the file that holds it.

    The writer stores the log at the decoded path, the reader opens the
    path as written; a location naming two files is refused.
    """
    decoded = tmp_path / "logs a" / "x.json"
    literal = tmp_path / "logs%20a" / "x.json"
    if present in ("decoded", "both"):
        decoded.parent.mkdir()
        decoded.write_text("{}")
    if present in ("literal", "both"):
        literal.parent.mkdir()
        literal.write_text("{}")
    uri = decoded.as_uri()
    assert "%20" in uri
    found = prior_eval_checkpoints_dir(uri, _ON, None)
    if present == "both":
        assert isinstance(found, ValueError) and "names two files" in str(found)
    else:
        parent = decoded.parent if present == "decoded" else literal.parent
        assert found == str(parent / "x.json.checkpoints")


def test_file_uri_with_localhost_or_drive_authority_is_accepted() -> None:
    """``file://localhost/`` names the local machine, like ``file:///``.

    On Windows a drive may stand as the host (``file://C:/logs``).
    """
    root = Path(os.path.abspath(os.sep))
    log = root / "logs" / "x.eval"
    expected = os.path.join(root / "logs", "x.checkpoints")
    localhost_uri = "file://localhost" + log.as_uri().removeprefix("file://")
    assert eval_checkpoints_dir(localhost_uri, None) == expected
    assert eval_checkpoints_dir(log.as_uri(), None) == expected
    if os.name == "nt":
        assert (
            eval_checkpoints_dir("file://C:/logs/x.eval", None)
            == "C:\\logs\\x.checkpoints"
        )


def test_file_uri_with_drive_authority_is_refused_on_posix() -> None:
    """Outside Windows a drive-like host is a host, so the URI is refused."""
    if os.name == "nt":
        pytest.skip("a drive is a valid file URI host on Windows")
    with pytest.raises(ValueError, match="a host"):
        eval_checkpoints_dir("file://C:/logs/x.eval", None)


def test_remote_log_names_keep_distinct_companions() -> None:
    """Two stored remote names give two checkpoints dirs and two staging dirs."""
    from inspect_ai.util._checkpoint._layout.staging_dir import _eval_staging_dir

    if os.name == "nt":
        pytest.skip("a backslash separates path components on Windows")
    first, second = "s3://bucket/logs/a\\b.eval", "s3://bucket/logs/a/b.eval"
    assert eval_checkpoints_dir(first, None) == "s3://bucket/logs/a\\b.checkpoints"
    assert eval_checkpoints_dir(second, None) == "s3://bucket/logs/a/b.checkpoints"
    assert _eval_staging_dir(first) != _eval_staging_dir(second)


def test_lexical_parent_segment_is_normalized() -> None:
    """A ``..`` in a local location is collapsed before the join."""
    assert eval_checkpoints_dir("/logs/sub/../x.eval", None) == _local(
        "/logs", "x.checkpoints"
    )
    assert eval_checkpoints_dir("/logs/x.eval", "/scratch/a/../ckpts") == _local(
        "/scratch/ckpts", "x.checkpoints"
    )


def test_remote_log_name_must_be_one_local_component() -> None:
    """A remote log's name joined onto a local override must stay one entry."""
    import ntpath
    import posixpath

    from inspect_ai._util.log_layout import is_single_component

    assert not is_single_component("C:x.checkpoints", ntpath)
    assert not is_single_component("a\\b.checkpoints", ntpath)
    assert is_single_component("x.checkpoints", ntpath)
    assert is_single_component("C:x.checkpoints", posixpath)
    if os.name == "nt":
        with pytest.raises(ValueError, match="single local path component"):
            eval_checkpoints_dir("s3://bucket/C:x.eval", "C:\\ckpts")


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


@pytest.mark.parametrize("location", ["plain", "home"])
def test_eval_set_rerun_resumes_from_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    """Re-running an eval set resumes a failed sample from its checkpoint.

    The re-run writes a new log, copies the prior checkpoints into a new
    checkpoints dir, and the sample resumes there with its stored state.
    A ``~`` location resolves under the home dir for all of it, deletion
    included.
    """
    monkeypatch.chdir(tmp_path)
    if location == "home":
        checkpoints_location = _move_home(tmp_path, monkeypatch) / "checkpoints"
        override = "~/checkpoints"
    else:
        checkpoints_location = tmp_path / "checkpoints"
        override = str(checkpoints_location)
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
    assert not (tmp_path / "~").exists()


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


@pytest.mark.parametrize("location", ["plain", "home"])
def test_eval_set_task_retry_resumes_from_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    """An automatic eval-set task retry resumes the failed sample from its checkpoint.

    The retry reads the first attempt's tree, and its own tree is deleted
    after it succeeds. A ``~`` location resolves under the home dir.
    """
    monkeypatch.chdir(tmp_path)
    if location == "home":
        checkpoints_location = _move_home(tmp_path, monkeypatch) / "checkpoints"
        override = "~/checkpoints"
    else:
        checkpoints_location = tmp_path / "checkpoints"
        override = str(checkpoints_location)
    attempts_file = tmp_path / "attempts.txt"
    success, _ = eval_set(
        _checkpoint_store_task(str(attempts_file), ["1", "2"], ["2"], override),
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
    (first,) = checkpoints_location.glob("*.checkpoints")
    assert list(first.glob("2__1/ckpt-00001.json"))
    assert not (tmp_path / "~").exists()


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


@task
def _chdir_task(attempts_file: str, cwd: str) -> Task:
    return Task(
        dataset=[Sample(id="s", input="x", target="x")],
        solver=_chdir_then_store(attempts_file, cwd),
        checkpoint=CheckpointConfig(checkpoints_location="ckpts"),
    )


@pytest.mark.parametrize("immediate", [True, False], ids=["immediate", "batch"])
def test_relative_location_is_kept_for_an_automatic_task_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, immediate: bool
) -> None:
    """An eval-set task retry uses the location resolved when the set started.

    The first attempt's solver changed the working directory; the retry, in
    the same eval or in the eval set's next pass, still resumes from the
    checkpoint under the original one.
    """
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    attempts_file = tmp_path / "attempts.txt"
    success, _ = eval_set(
        _chdir_task(str(attempts_file), str(elsewhere)),
        log_dir=str(tmp_path / "logs"),
        model="mockllm/model",
        # with batch retries, the first pass counts as an attempt
        retry_attempts=1 if immediate else 2,
        retry_immediate=immediate,
        retry_wait=0.01,
    )
    assert success
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert list((tmp_path / "ckpts").glob("*.checkpoints/s__1/ckpt-00001.json"))
    assert not (elsewhere / "ckpts").exists()


@task
def _enqueued_child(attempts_file: str) -> Task:
    return Task(
        dataset=[Sample(id="c", input="x", target="x")],
        solver=_checkpoint_store_then_fail(attempts_file, []),
        checkpoint=CheckpointConfig(checkpoints_location="ckpts", retention="retain"),
    )


@solver
def _chdir_then_enqueue(attempts_file: str, cwd: str) -> Solver:
    """Change the working directory, then add ``_enqueued_child`` to the eval."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        os.chdir(cwd)
        enqueue_task(_enqueued_child(attempts_file))
        return state

    return solve


async def test_relative_location_of_a_task_added_later_uses_the_launch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task added while the eval runs resolves its relative location at launch.

    It is added after a solver changed directory, and still checkpoints
    under the directory the eval started in.
    """
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    attempts_file = tmp_path / "attempts.txt"
    await eval_async(
        Task(
            dataset=[Sample(id="p", input="x", target="x")],
            solver=_chdir_then_enqueue(str(attempts_file), str(elsewhere)),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert _attempt_lines(attempts_file, "c") == ["c initial None"]
    assert list((tmp_path / "ckpts").glob("*.checkpoints/c__1/ckpt-00001.json"))
    assert not (elsewhere / "ckpts").exists()


async def test_retry_of_several_logs_uses_one_launch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ``eval_retry()`` of several logs resolves relative locations once.

    The first retried task's solver changes directory; the next one still
    resumes from its checkpoint under the directory the retry started in.
    """
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    logs = await eval_async(
        [_chdir_task(str(attempts_file), str(elsewhere)) for _ in range(2)],
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert [log.status for log in logs] == ["error", "error"]
    os.chdir(tmp_path)
    retried = await eval_retry_async(logs, log_dir=log_dir)
    assert [log.status for log in retried] == ["success", "success"]
    assert sorted(_attempt_lines(attempts_file, "s")) == [
        "s initial None",
        "s initial None",
        "s resume stored-s",
        "s resume stored-s",
    ]
    assert not (elsewhere / "ckpts").exists()


@solver
def _chdir_only(cwd: str) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        os.chdir(cwd)
        return state

    return solve


async def test_relative_location_of_a_task_source_batch_uses_the_launch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later ``TaskSource`` batch resolves its relative location at launch.

    The first batch's solver changed directory; the next batch still
    checkpoints under the directory the eval started in.
    """
    monkeypatch.chdir(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    attempts_file = tmp_path / "attempts.txt"
    batches = [[_enqueued_child(str(attempts_file))]]

    async def next_tasks() -> list[Task] | None:
        return batches.pop() if batches else None

    source = TaskSource.from_tasks(
        [
            Task(
                dataset=[Sample(id="p", input="x", target="x")],
                solver=_chdir_only(str(elsewhere)),
            )
        ],
        next_tasks=next_tasks,
    )
    await eval_async(source, model="mockllm/model", log_dir=str(tmp_path / "logs"))
    assert _attempt_lines(attempts_file, "c") == ["c initial None"]
    assert list((tmp_path / "ckpts").glob("*.checkpoints/c__1/ckpt-00001.json"))
    assert not (elsewhere / "ckpts").exists()


@pytest.mark.parametrize("location", ["plain", "home"])
async def test_requeue_resumes_from_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    """A sample requeued in a live eval resumes from its checkpoint in the same log.

    With a ``~`` location the requeue's lookup, the resume and the deletion
    after success all use the dir under the home dir.
    """
    from inspect_ai._control.eval_state import get_eval_states
    from inspect_ai._control.requeue import requeue_sample

    monkeypatch.chdir(tmp_path)
    if location == "home":
        root = _move_home(tmp_path, monkeypatch) / "checkpoints"
        override = "~/checkpoints"
    else:
        root = tmp_path / "checkpoints"
        override = str(root)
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
    assert not (tmp_path / "~").exists()


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "submit"])
async def test_requeue_of_a_sample_with_an_unusable_name_is_rejected(
    tmp_path: Path, dry_run: bool
) -> None:
    """A live requeue of a ``::`` sample is rejected and schedules nothing."""
    from inspect_ai._control.eval_state import get_eval_states
    from inspect_ai._control.requeue import requeue_sample

    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    global _RELEASE
    _RELEASE = anyio.Event()
    attempts_file = tmp_path / "attempts.txt"
    logs = []
    async with anyio.create_task_group() as tg:

        async def run_eval() -> None:
            logs.extend(
                await eval_async(
                    _checkpoint_store_task(str(attempts_file), ["a::b", "waiter"], []),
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
        result = await requeue_sample(states[0].eval_id, "a::b", 1, dry_run=dry_run)
        assert result is not None and result["ok"] is False, result
        assert "cannot be requeued" in result["error"]
        assert "holds '::'" in result["error"]
        _RELEASE.set()

    (log,) = logs
    assert log.samples is not None
    sample = next(s for s in log.samples if s.id == "a::b")
    assert sample.error is not None and "holds '::'" in sample.error.message
    assert not sample.error_retries
    assert not attempts_file.exists() or not _attempt_lines(attempts_file, "a::b")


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


@pytest.mark.parametrize("spelling", ["home", "local_uri", "file_uri", "file_uri_log"])
async def test_local_location_spellings_keep_a_sample_in_one_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """An eval retry resumes from the startup copy for each spelling of a location.

    Checkpoint files and restic data share the plain path, the copy finds the
    committed checkpoints, numbering continues, and a sample id with URI
    characters stays literal. The retry runs from another working directory.
    ``file_uri_log`` retries a log whose location is a percent-escaped URI.
    """
    home = _move_home(tmp_path, monkeypatch)
    for cwd in ("one", "two"):
        (tmp_path / cwd).mkdir()
    monkeypatch.chdir(tmp_path / "one")
    plain = home / "a b%41"
    override = {
        "home": "~/a b%41",
        "local_uri": f"local://{plain.as_posix()}",
        "file_uri": plain.as_uri(),
        "file_uri_log": None,
    }[spelling]
    log_dir = str(plain if spelling == "file_uri_log" else tmp_path / "logs")
    sample_id = "50%#x" if os.name == "nt" else "50%#x?y"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _three_checkpoints_task(str(attempts_file), sample_id, override),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    if spelling == "file_uri_log":
        log = log.model_copy(update={"location": Path(log.location).as_uri()})
        assert "%20" in log.location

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


async def test_checkpoints_dir_holding_double_colon_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative checkpoints location under a ``::`` working directory is refused.

    fsspec would read ``::`` in the resolved path as a chained URL, so the
    eval fails at start with an error naming it instead of writing
    checkpoints elsewhere.
    """
    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    cwd = tmp_path / "a::b"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], [], "ckpts"),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert log.status == "error"
    assert log.error is not None and "holds '::'" in log.error.message
    assert not attempts_file.exists()
    assert list(cwd.iterdir()) == []


async def test_escaped_file_uri_log_dir_puts_checkpoints_under_the_decoded_path(
    tmp_path: Path,
) -> None:
    """An eval with a percent-escaped ``file://`` log dir checkpoints under the decoded path."""
    plain = tmp_path / "logs a"
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
        model="mockllm/model",
        log_dir=plain.as_uri(),
    )
    assert log.status == "error"
    assert "%20" in plain.as_uri()
    assert len(list(plain.glob("*.checkpoints/s__1/ckpt-00001.json"))) == 1
    assert not any(
        p.name.endswith(".checkpoints") and "%20" in str(p) for p in tmp_path.rglob("*")
    )


async def test_retry_does_not_resume_from_a_tree_at_the_literal_uri_path(
    tmp_path: Path,
) -> None:
    """An escaped ``file://`` location is read only at its decoded path.

    A tree at the literal (undecoded) path, where earlier versions wrote
    sample files, is not resumed from: the retry runs fresh and leaves that
    tree alone.
    """
    decoded = tmp_path / "ckpts a"
    literal = tmp_path / "ckpts%20a"
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], ["s"], decoded.as_uri()),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "error"
    decoded.rename(literal)
    (legacy,) = literal.glob("*.checkpoints/s__1/ckpt-00001.json")

    (retried,) = await eval_retry_async(log, log_dir=log_dir)
    assert retried.status == "error"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s initial None"]
    assert list(literal.glob("*.checkpoints/s__1/ckpt-*.json")) == [legacy]
    assert list(decoded.glob("*.checkpoints/s__1/ckpt-00001.json"))


@pytest.mark.parametrize("caller", ["eval_retry", "eval_set"])
def test_listed_file_uri_log_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """A log that ``list_eval_logs()`` names as a ``file://`` URI resumes.

    The URI keeps the ``%`` in the log dir unescaped. fsspec reads it
    literally, so the checkpoint link checks and directories must too.
    """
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
        assert run()
    else:
        (log,) = eval(
            checkpoint_task(), model="mockllm/model", log_dir=log_dir, max_samples=1
        )
        assert log.status == "error"
        (info,) = list_eval_logs(log_dir)
        assert info.name.startswith("file://") and "50% x" in info.name
        (retried,) = eval_retry(info, log_dir=log_dir)
        assert retried.status == "success"
    assert _attempt_lines(attempts_file, "2") == [
        "2 initial None",
        "2 resume stored-2",
    ]


@pytest.mark.parametrize("caller", ["eval_retry", "eval_set"])
def test_listed_json_log_resumes_from_a_dir_whose_name_looks_escaped(
    tmp_path: Path, caller: str
) -> None:
    """A JSON log in a directory named like an escape (``%41``) resumes.

    The listing and the JSON reader take that directory name literally, so
    the prior attempt's checkpoints are found beside the log, not under a
    decoded ``A``.
    """
    log_dir = str(tmp_path / "logs %41")
    attempts_file = tmp_path / "attempts.txt"

    def checkpoint_task() -> Task:
        return _checkpoint_store_task(str(attempts_file), ["s"], ["s"])

    if caller == "eval_set":

        def run() -> bool:
            success, _ = eval_set(
                checkpoint_task(),
                log_dir=log_dir,
                model="mockllm/model",
                retry_attempts=0,
                log_format="json",
            )
            return success

        assert not run()
        assert run()
    else:
        (log,) = eval(
            checkpoint_task(), model="mockllm/model", log_dir=log_dir, log_format="json"
        )
        assert log.status == "error"
        (info,) = list_eval_logs(log_dir)
        assert "logs %41" in info.name
        (retried,) = eval_retry(info, log_dir=log_dir, log_format="json")
        assert retried.status == "success"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert not (tmp_path / "logs A").exists()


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


def _only_sample_id(log: EvalLog) -> str:
    ids = log.eval.dataset.sample_ids
    assert ids is not None and len(ids) == 1
    return str(ids[0])


async def test_retry_of_a_log_with_an_unsupported_name_fails_only_that_task(
    tmp_path: Path,
) -> None:
    """A retried log whose name checkpointing refuses fails only its own task.

    The other log in the same retry still resumes from its checkpoint.
    """
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    logs = await eval_async(
        [
            _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
            _checkpoint_store_task(str(attempts_file), ["t"], ["t"]),
        ],
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert [log.status for log in logs] == ["error", "error"]
    by_sample = {_only_sample_id(log): Path(log.location) for log in logs}
    renamed = by_sample["t"].with_name(f"{by_sample['t'].stem}%41.eval")
    by_sample["t"].rename(renamed)

    retried = await eval_retry_async(
        [str(by_sample["s"]), str(renamed)], log_dir=log_dir
    )
    statuses = {_only_sample_id(log): log for log in retried}
    assert statuses["s"].status == "success"
    refused = statuses["t"]
    assert refused.status == "error" and refused.error is not None
    assert "checkpointing does not support" in refused.error.message
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert _attempt_lines(attempts_file, "t") == ["t initial None"]


def test_eval_set_retry_of_a_log_with_an_unsupported_name_fails_only_that_task(
    tmp_path: Path,
) -> None:
    """In an eval set, a prior log whose name is refused fails only its own task.

    That task never enters its solver; the other task resumes from its
    checkpoint. JSON logs, since the ``.eval`` reader cannot open a listed
    log named with ``%``.
    """
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")

    def run() -> tuple[bool, list[EvalLog]]:
        return eval_set(
            [
                _checkpoint_store_task(str(attempts_file), ["s"], ["s"]),
                _checkpoint_store_task(str(attempts_file), ["t"], ["t"]),
            ],
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=0,
            log_format="json",
        )

    success, logs = run()
    assert not success
    (t_log,) = [Path(log.location) for log in logs if _only_sample_id(log) == "t"]
    t_log.rename(t_log.with_name(f"{t_log.stem}%41.json"))

    success, logs = run()
    assert not success
    by_sample = {_only_sample_id(log): log for log in logs}
    assert by_sample["s"].status == "success"
    refused = by_sample["t"]
    assert refused.status == "error" and refused.error is not None
    assert "checkpointing does not support" in refused.error.message
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert _attempt_lines(attempts_file, "t") == ["t initial None"]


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


@pytest.mark.parametrize("log_format", ["eval", "json"])
async def test_log_name_with_percent_is_refused_before_checkpoint_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log_format: Literal["eval", "json"]
) -> None:
    """A log named with ``%`` fails the task before any checkpoint I/O.

    The solver never runs and no checkpoints dir is created.
    """
    monkeypatch.setenv("INSPECT_EVAL_LOG_FILE_PATTERN", "{task}_%41_{id}")
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["s"], []),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        log_format=log_format,
    )
    assert log.status == "error"
    assert log.error is not None
    assert "checkpointing does not support" in log.error.message
    assert "_%41_" in Path(log.location).name
    assert not attempts_file.exists()
    assert not [p for p in tmp_path.rglob("*") if p.name.endswith(".checkpoints")]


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


async def test_s3_eval_refuses_unusable_staging_dir_before_checkpoint_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_s3: None
) -> None:
    """An S3 eval whose staging dir would be misread fails at task start.

    The solver never runs, nothing reaches S3 and the cache dir is not
    created.
    """
    from boto3 import client

    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    cache = tmp_path / "a::b"
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        lambda *_, **__: cache,
    )
    attempts_file = tmp_path / "attempts.txt"
    prefix = f"{tmp_path.name}/ckpts"
    (log,) = await eval_async(
        _checkpoint_store_task(
            str(attempts_file), ["s"], [], f"s3://test-bucket/{prefix}"
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert log.status == "error" and log.error is not None
    assert "holds '::'" in log.error.message
    assert not attempts_file.exists()
    listed = client("s3").list_objects_v2(Bucket="test-bucket", Prefix=f"{prefix}/")
    assert listed["KeyCount"] == 0
    assert not cache.exists()


async def test_retry_of_a_log_without_location_does_not_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prior log with no location (read from bytes) has no companion to copy.

    A checkpoints dir at the address an empty location would resolve to
    (the working directory taken as the log) is not used.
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

    (retried,) = await eval_retry_async(
        log.model_copy(update={"location": ""}), log_dir=log_dir
    )
    # started fresh, so it fails again after its first checkpoint
    assert retried.status == "error"
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s initial None"]


async def test_sample_id_holding_double_colon_is_refused(tmp_path: Path) -> None:
    """A sample whose checkpoint dir name would hold ``::`` fails with a clear error."""
    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    attempts_file = tmp_path / "attempts.txt"
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["a::b"], []),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )
    assert log.status == "error"
    assert log.samples is not None
    (sample,) = log.samples
    assert sample.error is not None and "holds '::'" in sample.error.message
    assert not attempts_file.exists()
    assert not list((tmp_path / "logs").rglob("ckpt-*.json"))


async def test_retry_with_a_double_colon_sample_still_resumes_its_siblings(
    tmp_path: Path,
) -> None:
    """On a retry, a ``::`` sample id fails only its own sample.

    Its sibling still resumes from its checkpoint.
    """
    if os.name == "nt":
        pytest.skip("':' is not allowed in Windows file names")
    attempts_file = tmp_path / "attempts.txt"
    log_dir = str(tmp_path / "logs")
    (log,) = await eval_async(
        _checkpoint_store_task(str(attempts_file), ["a::b", "s"], ["s"]),
        model="mockllm/model",
        log_dir=log_dir,
        fail_on_error=False,
    )
    (retried,) = await eval_retry_async(log, log_dir=log_dir, fail_on_error=False)
    assert _attempt_lines(attempts_file, "s") == ["s initial None", "s resume stored-s"]
    assert retried.samples is not None
    errors = {str(s.id): s.error for s in retried.samples}
    assert errors["s"] is None
    error = errors["a::b"]
    assert error is not None and "holds '::'" in error.message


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
    checkpoints: str, outside: str, then: str
) -> Solver:
    """Checkpoint, put a link in the sample's host repo, then fire or open a scope.

    ``then`` is ``fire`` (a second checkpoint) or ``scope`` (a checkpoint
    span opened without firing). The sample records ``continued`` in its
    store when it gets past that step.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        async with checkpointer() as cp:
            await cp.checkpoint()
            (sample_dir,) = Path(checkpoints).glob("*.checkpoints/s__1")
            (sample_dir / "restic" / "host" / "keys" / "planted").symlink_to(
                Path(outside) / "kept"
            )
            _METADATA_READS.append("planted")
            if then == "fire":
                await cp.checkpoint()
            else:
                async with cp.span_session():
                    pass
            state.store.set("continued", True)
        return state

    return solve


@pytest.mark.parametrize("then", ["fire_strict", "fire_tolerated", "scope"])
async def test_checkpoint_refuses_link_put_in_place_after_the_last_one(
    tmp_path: Path, then: str
) -> None:
    """A checkpoint, or a checkpoint span, checks the tree before reading or writing it.

    ``fire_strict``: the second checkpoint fails and fails the sample.
    ``fire_tolerated``: with the default failure policy it is recorded and
    the sample continues. ``scope``: opening a span fails the sample before
    it reads checkpoint files. Nothing more is committed and the link's
    target is unchanged.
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
                    str(checkpoints), str(outside), then.split("_")[0]
                ),
                checkpoint=CheckpointConfig(
                    checkpoints_location=str(checkpoints),
                    retention="retain",
                    max_consecutive_failures=0 if then == "fire_strict" else None,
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
        if then == "fire_strict":
            assert len(failed) == 1 and "it is a link" in failed[0]
        else:
            assert failed == []
            assert sample.error is not None
            assert "it is a link" in sample.error.message
    # checkpoint files were read before the link, never after it
    assert _METADATA_READS.index("planted") > 0
    assert _METADATA_READS[-1] == "planted"
    (sample_dir,) = checkpoints.glob("*.checkpoints/s__1")
    assert [p.name for p in sample_dir.glob("ckpt-*.json")] == ["ckpt-00001.json"]
    assert (outside / "kept").read_text() == "kept"
    assert [p.name for p in outside.iterdir()] == ["kept"]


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
