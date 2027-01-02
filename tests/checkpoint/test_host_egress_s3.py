"""Roundtrip test for host egress against a moto-backed S3 sample checkpoints dir.

Exercises the real ``AsyncFilesystem`` S3 path end-to-end: restic-style
files written into a local staging dir, host egress ships them to
``s3://test-bucket/...``, then we read them back via
``AsyncFilesystem`` and verify shape + content.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

import anyio
import pytest

from inspect_ai import Task, eval_async
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import CheckpointConfig, checkpointer
from inspect_ai.util._checkpoint._host_egress import MANIFEST_FILENAME, host_egress
from inspect_ai.util._checkpoint._layout.schemas import Checkpoint, SnapshotDetails
from inspect_ai.util._checkpoint._resume_copy import copy_payload_files
from inspect_ai.util._restic import (
    init_repo,
    list_changed_files,
    resolve_restic,
    restore_repo,
    run_backup,
)

S3_BUCKET = "s3://test-bucket"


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
