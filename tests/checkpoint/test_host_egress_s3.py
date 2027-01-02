"""Roundtrip test for host egress against a moto-backed S3 sample checkpoints dir.

Exercises the real ``AsyncFilesystem`` S3 path end-to-end: restic-style
files written into a local staging dir, host egress ships them to
``s3://test-bucket/...``, then we read them back via
``AsyncFilesystem`` and verify shape + content.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, BinaryIO

import anyio
import pytest

from inspect_ai import Task, eval_async
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.log import EvalLog
from inspect_ai.model import ModelOutput
from inspect_ai.scorer import Score, Scorer, Target, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import CheckpointConfig, checkpointer
from inspect_ai.util._checkpoint._host_egress import MANIFEST_FILENAME, host_egress
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    write_checkpoint_file,
)
from inspect_ai.util._checkpoint._layout.schemas import Checkpoint, SnapshotDetails
from inspect_ai.util._checkpoint._resume_copy import copy_payload_files
from inspect_ai.util._restic import (
    ResticBackupSummary,
    init_repo,
    list_changed_files,
    resolve_restic,
    restic_env,
    restore_repo,
    run_backup,
)

S3_BUCKET = "s3://test-bucket"
_IMPL = "inspect_ai.util._checkpoint.checkpointer_impl"


def _write(p: Path, content: bytes = b"x") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)


def _checkpoint_bytes(checkpoint_id: int) -> bytes:
    return (
        Checkpoint(
            checkpoint_id=checkpoint_id,
            trigger="turn",
            turn=checkpoint_id,
            created_at=datetime(2026, 5, 17, 18, 0, tzinfo=timezone.utc),
            duration_ms=10,
            size_bytes=100 + checkpoint_id,
            host=SnapshotDetails(
                snapshot_id=f"snap-{checkpoint_id}",
                size_bytes=100 + checkpoint_id,
                duration_ms=10,
            ),
            sandboxes={},
        )
        .model_dump_json()
        .encode()
    )


async def test_host_egress_roundtrip_to_s3(tmp_path: Path, mock_s3: None) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "context").mkdir()
    # Restic-shape contents that span all tier buckets.
    _write(staging / "restic" / "host" / "config", b"host-config")
    _write(staging / "restic" / "host" / "keys" / "key01", b"host-key")
    _write(staging / "restic" / "host" / "data" / "ab" / "cdef", b"pack-data")
    _write(staging / "restic" / "host" / "index" / "11", b"idx")
    _write(staging / "restic" / "host" / "snapshots" / "22", b"snap")
    _write(staging / "restic" / "sandboxes" / "default" / "config", b"sb-config")
    _write(
        staging / "restic" / "sandboxes" / "default" / "data" / "ab" / "cd",
        b"sb-pack",
    )
    _write(staging / "restic" / "restic-config.json", b'{"restic_password":"pwd"}')
    _write(staging / "ckpt-00001.json", _checkpoint_bytes(1))
    # Should be excluded:
    _write(staging / "context" / "events.json", b"events")

    dest = f"{S3_BUCKET}/egress-roundtrip/eval.checkpoints/s__0"

    async with AsyncFilesystem() as fs:
        await host_egress(staging_dir=str(staging), destination_dir=dest)

        assert await fs.read_file(f"{dest}/restic/host/config") == b"host-config"
        assert await fs.read_file(f"{dest}/restic/host/keys/key01") == b"host-key"
        assert await fs.read_file(f"{dest}/restic/host/data/ab/cdef") == b"pack-data"
        assert await fs.read_file(f"{dest}/restic/host/index/11") == b"idx"
        assert await fs.read_file(f"{dest}/restic/host/snapshots/22") == b"snap"
        assert (
            await fs.read_file(f"{dest}/restic/sandboxes/default/config")
            == b"sb-config"
        )
        assert (
            await fs.read_file(f"{dest}/restic/sandboxes/default/data/ab/cd")
            == b"sb-pack"
        )
        assert (
            await fs.read_file(f"{dest}/restic/restic-config.json")
            == b'{"restic_password":"pwd"}'
        )
        assert await fs.read_file(f"{dest}/ckpt-00001.json") == _checkpoint_bytes(1)

        # Context subdir must not have been shipped.
        assert not await fs.exists(f"{dest}/context/events.json")
        assert not await fs.exists(f"{dest}/context")

    manifest = (staging / MANIFEST_FILENAME).read_text().splitlines()
    assert "context/events.json" not in manifest
    assert "ckpt-00001.json" in manifest


async def test_host_egress_second_cycle_only_ships_new(
    tmp_path: Path, mock_s3: None
) -> None:
    """Second egress on the same staging dir ships only newly-added files."""
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "context").mkdir()
    _write(staging / "restic" / "host" / "config", b"v1")
    _write(staging / "ckpt-00001.json", _checkpoint_bytes(1))
    dest = f"{S3_BUCKET}/egress-second/eval.checkpoints/s__0"

    async with AsyncFilesystem() as fs:
        await host_egress(staging_dir=str(staging), destination_dir=dest)

        # Sneak a marker into S3 at a path that already exists to prove
        # the second egress doesn't re-PUT it.
        await fs.write_file(f"{dest}/restic/host/config", b"untouched-after-egress")

        _write(staging / "restic" / "host" / "data" / "ab" / "cd", b"pack")
        _write(staging / "ckpt-00002.json", _checkpoint_bytes(2))
        await host_egress(staging_dir=str(staging), destination_dir=dest)

        assert (
            await fs.read_file(f"{dest}/restic/host/config")
            == b"untouched-after-egress"
        )
        assert await fs.read_file(f"{dest}/restic/host/data/ab/cd") == b"pack"
        assert await fs.read_file(f"{dest}/ckpt-00002.json") == _checkpoint_bytes(2)


async def test_resume_pruned_checkpoints(
    tmp_path: Path, mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        lambda subdir: tmp_path / subdir,
    )
    turns: list[int] = []
    pruned: list[int] = []

    @solver
    def checkpoint_then_retry() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            async with checkpointer() as cp:
                turn = cp.track("turn", lambda: turn, 0)
                turns.append(turn)
                for _ in range(2):
                    turn += 1
                    await cp.checkpoint()
                    (manifest,) = (tmp_path / "checkpoints").rglob(MANIFEST_FILENAME)
                    pruned.append(
                        sum(
                            rel.startswith("restic/host/data/")
                            and not (manifest.parent / rel).exists()
                            for rel in manifest.read_text().splitlines()
                        )
                    )
                if turn == 2:
                    raise RuntimeError("retry after two checkpoints")
            return state

        return solve

    task = Task(
        solver=checkpoint_then_retry(),
        checkpoint=CheckpointConfig(checkpoints_location=f"{S3_BUCKET}/resume"),
    )
    (log,) = await eval_async(
        task, model="mockllm/model", retry_on_error=1, log_dir=str(tmp_path / "logs")
    )
    assert log.status == "success"
    assert turns == [0, 2]
    assert pruned[0] > 0 and pruned[1] > pruned[0]
    assert pruned[2] > 0 and pruned[3] > pruned[2]


class _TornWriter:
    """A binary file whose write stops with an error after 10 bytes."""

    def __init__(self, f: IO[bytes]) -> None:
        self._f = f

    def __enter__(self) -> _TornWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        self._f.close()

    def write(self, data: bytes) -> int:
        self._f.write(data[:10])
        self._f.flush()
        raise OSError("checkpoint file write interrupted")

    def __getattr__(self, name: str) -> object:
        return getattr(self._f, name)


def _torn_file(filename: str, mode: str) -> _TornWriter:
    return _TornWriter(open(filename, mode))


_real_fdopen = os.fdopen


def _torn_fdopen(fd: int, mode: str) -> _TornWriter:
    return _TornWriter(_real_fdopen(fd, mode))


async def _resume_after_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: dict[int, str],
    *,
    fires: int = 4,
    retry: bool = True,
    max_consecutive_failures: int | None = None,
    checkpoints_location: str = f"{S3_BUCKET}/failed",
) -> tuple[EvalLog, list[int]]:
    """Run fires 1..``fires`` on moto S3, failing those in ``failures``.

    Failure kinds: ``index`` fails a restic index upload (data packs are
    already at the destination), ``checkpoint`` fails the checkpoint file
    upload, ``lost`` uploads the checkpoint file and then raises,
    ``cancel`` cancels the fire during an index upload, and ``write`` fails
    the local checkpoint file write (after the host backup), ``written``
    raises after the whole local checkpoint file is written, and ``torn``
    stops the local checkpoint file write after 10 bytes. With
    ``retry``, the sample then raises and `retry_on_error` resumes it.
    Returns the log and the tracked fire number at each attempt's start.
    """
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        lambda subdir: tmp_path / subdir,
    )
    failure: str | None = None
    scope = anyio.CancelScope()
    upload = AsyncFilesystem.write_file_streaming

    async def flaky_upload(
        self: AsyncFilesystem, filename: str, source: BinaryIO
    ) -> str | None:
        pattern = "/ckpt-" if failure in ("checkpoint", "lost") else "/index/"
        if failure in ("index", "checkpoint", "lost", "cancel") and pattern in filename:
            if failure == "lost":
                await upload(self, filename, source)
            if failure == "cancel":
                scope.cancel()
                await anyio.lowlevel.checkpoint()
            raise OSError(f"{filename} upload failed")
        return await upload(self, filename, source)

    async def flaky_write(
        *, sample_checkpoints_dir: str, checkpoint: Checkpoint
    ) -> str:
        if failure == "write":
            raise OSError("checkpoint file write failed")
        with monkeypatch.context() as m:
            if failure == "torn":
                m.setattr("inspect_ai._util.asyncfiles.file", _torn_file)
                m.setattr(os, "fdopen", _torn_fdopen)
            path = await write_checkpoint_file(
                sample_checkpoints_dir=sample_checkpoints_dir, checkpoint=checkpoint
            )
        if failure == "written":
            raise OSError("checkpoint file close failed")
        return path

    monkeypatch.setattr(AsyncFilesystem, "write_file_streaming", flaky_upload)
    monkeypatch.setattr(f"{_IMPL}.write_checkpoint_file", flaky_write)
    resumed: list[int] = []

    @solver
    def checkpoint_then_retry() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            nonlocal failure, scope
            async with checkpointer() as cp:
                fire = cp.track("fire", lambda: fire, 0)
                resumed.append(fire)
                if fire == 0:
                    while fire < fires:
                        fire += 1
                        failure = failures.get(fire)
                        with anyio.CancelScope() as scope:
                            await cp.checkpoint()
                        failure = None
                    if retry:
                        raise RuntimeError("retry after the checkpoints")
            return state

        return solve

    task = Task(
        solver=checkpoint_then_retry(),
        checkpoint=CheckpointConfig(
            checkpoints_location=checkpoints_location,
            retention="retain",
            max_consecutive_failures=max_consecutive_failures,
        ),
    )
    (log,) = await eval_async(
        task, model="mockllm/model", retry_on_error=1, log_dir=str(tmp_path / "logs")
    )
    return log, resumed


@pytest.mark.parametrize(
    "failures,resumed_at",
    [
        pytest.param({2: "index"}, 4, id="upload-leaves-files"),
        pytest.param({2: "checkpoint"}, 4, id="checkpoint-file-upload"),
        pytest.param({2: "cancel"}, 4, id="cancelled-upload"),
        pytest.param({4: "index"}, 3, id="last-before-resume"),
        pytest.param({2: "index", 3: "index"}, 4, id="two-in-a-row"),
        # fire 3's checkpoint is complete at the destination, though its
        # upload raised; fire 4 reuses id 3 and fails at its checkpoint file
        pytest.param(
            {3: "lost", 4: "checkpoint"}, 3, id="lost-reply-then-failed-retry"
        ),
    ],
)
async def test_resume_after_failed_checkpoint_upload(
    tmp_path: Path,
    mock_s3: None,
    monkeypatch: pytest.MonkeyPatch,
    failures: dict[int, str],
    resumed_at: int,
) -> None:
    """A tolerated upload failure leaves the sample resumable.

    The sample resumes from the latest checkpoint that is complete at the
    destination, with a transcript that passes resume validation.
    """
    log, resumed = await _resume_after_failures(tmp_path, monkeypatch, failures)
    assert log.status == "success", log.error
    assert resumed == [0, resumed_at]


async def test_torn_rewrite_keeps_complete_local_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A torn rewrite of an uncommitted checkpoint file keeps the complete one.

    Fire 2's file is complete but its write raised, so fire 3 reuses id 2
    and its write stops after 10 bytes. The resume restores fire 2.
    """
    log, resumed = await _resume_after_failures(
        tmp_path,
        monkeypatch,
        {2: "written", 3: "torn"},
        fires=3,
        checkpoints_location=str(tmp_path / "checkpoints"),
    )
    assert log.status == "success", log.error
    assert resumed == [0, 2]


async def test_scoring_resume_never_scores_a_replaced_checkpoint(
    tmp_path: Path, mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scoring resume never scores a manual checkpoint as the final answer.

    A manual fire's checkpoint file upload is cancelled, and `agent_complete`
    commits under its id. The scorer fails, so the retry picks a scoring
    resume. The cancelled upload then lands before hydration copies the
    files, replacing the `agent_complete` checkpoint.
    """
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        lambda subdir: tmp_path / subdir,
    )
    upload = AsyncFilesystem.write_file_streaming
    held: dict[str, bytes] = {}
    hold = False

    async def held_upload(
        self: AsyncFilesystem, filename: str, source: BinaryIO
    ) -> str | None:
        if hold and "/ckpt-" in filename:
            held[filename] = source.read()
            raise OSError(f"{filename} upload cancelled")
        return await upload(self, filename, source)

    copy = copy_payload_files

    async def late_upload_then_copy(source_dir: str, staging_dir: str) -> list[str]:
        async with AsyncFilesystem() as fs:
            for filename, content in held.items():
                await fs.write_file(filename, content)
        held.clear()
        return await copy(source_dir, staging_dir)

    monkeypatch.setattr(AsyncFilesystem, "write_file_streaming", held_upload)
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint.hydrate.copy_payload_files",
        late_upload_then_copy,
    )

    @solver
    def answer_with_manual_checkpoint() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            nonlocal hold
            async with checkpointer() as cp:
                answer = cp.track("answer", lambda: answer, "none")
                if cp.attempt == "initial":
                    answer = "intermediate"
                    hold = True
                    await cp.checkpoint()
                    hold = False
                if cp.attempt != "resume_for_scoring":
                    answer = "final"
            state.output = ModelOutput.from_content("mockllm/model", answer)
            return state

        return solve

    scored: list[str] = []

    @scorer(metrics=[])
    def record_answer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            scored.append(state.output.completion)
            if len(scored) == 1:
                raise RuntimeError("scorer failed")
            return Score(value=state.output.completion)

        return score

    task = Task(
        solver=answer_with_manual_checkpoint(),
        scorer=record_answer(),
        checkpoint=CheckpointConfig(
            checkpoints_location=f"{S3_BUCKET}/replaced", retention="retain"
        ),
    )
    (log,) = await eval_async(
        task, model="mockllm/model", retry_on_error=2, log_dir=str(tmp_path / "logs")
    )
    assert scored == ["final", "final"]
    assert log.status == "success", log.error
    assert log.samples is not None
    retries = log.samples[0].error_retries or []
    assert "does not match the 'resume_for_scoring' attempt" in retries[-1].message


@pytest.mark.parametrize("failure", ["index", "lost"])
async def test_failed_upload_needs_no_delete(
    tmp_path: Path, mock_s3: None, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Checkpointing after a failed upload needs no delete permission."""

    async def denied(self: AsyncFilesystem, filename: str) -> None:
        raise PermissionError(f"{filename}: s3:DeleteObject denied")

    monkeypatch.setattr(AsyncFilesystem, "delete_file", denied)
    log, resumed = await _resume_after_failures(
        tmp_path, monkeypatch, {2: failure}, retry=False, max_consecutive_failures=1
    )
    assert log.status == "success", log.error
    assert resumed == [0]


@pytest.mark.parametrize(
    "failures",
    [
        pytest.param({2: "write"}, id="failed-write"),
        pytest.param({2: "index"}, id="failed-upload"),
    ],
)
async def test_resume_restores_committed_host_snapshot(
    tmp_path: Path,
    mock_s3: None,
    monkeypatch: pytest.MonkeyPatch,
    failures: dict[int, str],
) -> None:
    """Resume restores the host snapshot the checkpoint file names.

    Fire 2 fails after its host backup, and fire 3 reuses id 2, so two
    host snapshots carry tag `ckpt-00002`. Fire 3's is backdated (a clock
    step back), so it is not restic's newest.
    """
    backups = 0

    async def backup_backdating_third(
        restic: Path, repo: str, password: str, source: str, tag: str
    ) -> ResticBackupSummary:
        nonlocal backups
        backups += 1
        if backups != 3:
            return await run_backup(restic, repo, password, source, tag)
        proc = await anyio.run_process(
            [str(restic), "-r", repo, "backup", os.path.abspath(source)]
            + ["--tag", tag, "--time", "2020-01-01 00:00:00", "--json", "--quiet"],
            env=restic_env(password),
            check=True,
        )
        return ResticBackupSummary.from_stdout(proc.stdout.decode())

    monkeypatch.setattr(f"{_IMPL}.run_backup", backup_backdating_third)
    log, resumed = await _resume_after_failures(
        tmp_path, monkeypatch, failures, fires=3
    )
    assert log.status == "success", log.error
    assert resumed == [0, 3]


async def test_prune_after_upload_retry(
    tmp_path: Path, mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "staging"
    repo = staging / "restic/sandboxes/default"
    source = tmp_path / "source"
    _write(source / "unchanged", b"keep")
    _write(staging / "restic/restic-config.json", b'{"restic_password":"pwd"}')
    restic = await resolve_restic()
    await init_repo(restic, str(repo), "pwd")
    await run_backup(restic, str(repo), "pwd", str(source), "first")
    packs = {p: p.read_bytes() for p in repo.glob("data/*/*")}
    dest = f"{S3_BUCKET}/retry"

    async with AsyncFilesystem() as fs:
        write = fs.write_file_streaming

        async def fail_index(filename: str, source: BinaryIO) -> str | None:
            if "/index/" in filename:
                raise OSError("index upload failed")
            return await write(filename, source)

        with monkeypatch.context() as patch:
            patch.setattr(fs, "write_file_streaming", fail_index)
            with pytest.raises(OSError, match="index upload failed"):
                await host_egress(staging_dir=str(staging), destination_dir=dest)
        assert all(p.read_bytes() == content for p, content in packs.items())
        await host_egress(staging_dir=str(staging), destination_dir=dest)
        for p, content in packs.items():
            assert (
                await fs.read_file(f"{dest}/{p.relative_to(staging).as_posix()}")
                == content
            )
        assert sum(not p.exists() for p in packs) == 1
        _write(source / "added", b"new content")
        summary = await run_backup(restic, str(repo), "pwd", str(source), "second")
        await host_egress(staging_dir=str(staging), destination_dir=dest)
        files, extra = await list_changed_files(
            restic, str(repo), "pwd", summary.snapshot_id, 10
        )
        assert [Path(f).name for f in files] == ["added"]
        assert extra == 0

        downloaded = tmp_path / "downloaded"
        await copy_payload_files(dest, str(downloaded))
        target = tmp_path / "restored"
        await restore_repo(
            restic,
            str(downloaded / repo.relative_to(staging)),
            "pwd",
            str(target),
            snapshot_id=summary.snapshot_id,
            max_files=100,
            max_bytes=1024,
        )
        assert (target / "unchanged").read_bytes() == b"keep"
        assert (target / "added").read_bytes() == b"new content"


async def test_cancelled_prune_records_nothing_shipped(
    tmp_path: Path, mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An egress cancelled after its uploads leaves its files to re-ship."""
    staging = tmp_path / "staging"
    _write(staging / "restic" / "host" / "data" / "ab" / "cd", b"pack")
    _write(staging / "ckpt-00001.json", _checkpoint_bytes(1))

    with anyio.CancelScope() as scope:

        async def cancel_prune(*args: object) -> None:
            scope.cancel()
            await anyio.lowlevel.checkpoint()

        monkeypatch.setattr(
            "inspect_ai.util._checkpoint._host_egress._prune_uploaded_packs",
            cancel_prune,
        )
        async with AsyncFilesystem():
            await host_egress(
                staging_dir=str(staging), destination_dir=f"{S3_BUCKET}/cancelled"
            )
    assert scope.cancelled_caught
    assert not (staging / MANIFEST_FILENAME).exists()


async def test_prune_only_confirmed_data(
    tmp_path: Path, mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / "staging"
    _write(staging / "restic/restic-config.json", b'{"restic_password":"pwd"}')
    host = staging / "restic/host"
    sandbox = staging / "restic/sandboxes/default"
    _write(host / "index" / ("1" * 64))
    _write(sandbox / "index" / ("2" * 64))
    types = [["data"], ["tree", "data"], [], ["unknown"]]
    packs = [
        {"id": key * 64, "blobs": [{"type": t} for t in entries]}
        for key, entries in zip("abcd", types, strict=True)
    ]
    for key in "abcde":
        _write(host / "data" / (key * 2) / (key * 64))
    _write(sandbox / "data/aa" / ("a" * 64))

    async def cat_index(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        if args[-1] == "2" * 64:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(
            args, 0, json.dumps({"packs": packs}).encode()
        )

    monkeypatch.setattr("anyio.run_process", cat_index)
    async with AsyncFilesystem():
        await host_egress(
            staging_dir=str(staging), destination_dir=f"{S3_BUCKET}/mixed"
        )
    assert (sandbox / "data/aa" / ("a" * 64)).exists()
    assert {p.name for p in host.glob("data/*/*")} == {key * 64 for key in "bcde"}


async def test_overlapping_remote_checkpoint_ids(tmp_path: Path, mock_s3: None) -> None:
    started = anyio.Event()
    release = anyio.Event()
    manual_done = anyio.Event()

    async def pause_checkpoint(state: TaskState) -> None:
        if not started.is_set():
            started.set()
            await release.wait()
        else:
            await manual_done.wait()

    @solver
    def overlap() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            with anyio.fail_after(30):
                async with anyio.create_task_group() as group:
                    async with checkpointer() as cp:

                        async def manual() -> None:
                            await cp.checkpoint()
                            manual_done.set()

                        group.start_soon(manual)
                        await started.wait()
                        release.set()
            return state

        return solve

    task = Task(
        solver=overlap(),
        on_checkpoint=pause_checkpoint,
        checkpoint=CheckpointConfig(
            checkpoints_location=f"{S3_BUCKET}/overlap",
            max_consecutive_failures=0,
        ),
    )
    (log,) = await eval_async(
        task, model="mockllm/model", log_dir=str(tmp_path / "logs")
    )
    assert log.status == "success", log.error
    async with AsyncFilesystem() as fs:
        keys = await fs.list_s3_keys(f"{S3_BUCKET}/overlap")
        triggers = [
            Checkpoint.model_validate_json(await fs.read_file(key)).trigger
            for key in sorted(keys)
            if "/ckpt-" in key
        ]
    assert triggers == ["manual", "agent_complete"]
