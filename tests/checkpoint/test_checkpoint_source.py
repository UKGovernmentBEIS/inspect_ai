"""Unit tests for `CheckpointSource` and how it merges across layers."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from pathlib import Path

from inspect_ai.util import CheckpointSource
from inspect_ai.util._checkpoint import CheckpointConfig, CheckpointSampleConfig
from inspect_ai.util._checkpoint._layout.eval_checkpoints_dir import (
    checkpoint_source_from_config,
)
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.schemas import Checkpoint, SnapshotDetails
from inspect_ai.util._checkpoint._resume_copy import copy_source_payload
from inspect_ai.util._checkpoint.checkpointer_noop import _NoopCheckpointer
from inspect_ai.util._checkpoint.config import (
    CheckpointDisabled,
    merge_checkpoint_configs,
)
from inspect_ai.util._checkpoint.resume import resolve_resume_checkpoint


def _checkpoint_json(checkpoint_id: int) -> str:
    return Checkpoint(
        checkpoint_id=checkpoint_id,
        trigger="turn",
        turn=checkpoint_id,
        created_at=datetime(2026, 5, 17, 18, 0, tzinfo=timezone.utc),
        duration_ms=10,
        size_bytes=100,
        host=SnapshotDetails(snapshot_id="s", size_bytes=100, duration_ms=10),
        sandboxes={},
    ).model_dump_json()


def test_source_merge_eval_wins_over_task():
    a = CheckpointSource(log="a.eval", sample_id=1)
    b = CheckpointSource(log="b.eval", sample_id=1)
    merged = merge_checkpoint_configs(
        CheckpointConfig(source=a), None, CheckpointConfig(source=b)
    )
    assert merged is not None and merged.source == b


def test_source_absent_by_default():
    merged = merge_checkpoint_configs(CheckpointConfig(), None, None)
    assert merged is not None and merged.source is None


def test_sample_layer_cannot_set_source():
    assert "source" not in {f.name for f in dataclasses.fields(CheckpointSampleConfig)}


def test_source_from_config_survives_a_veto():
    src = CheckpointSource(log="a.eval", sample_id=1)
    assert (
        checkpoint_source_from_config(
            CheckpointDisabled(), CheckpointConfig(source=src)
        )
        == src
    )
    assert checkpoint_source_from_config(None, CheckpointConfig(source=src)) == src
    assert checkpoint_source_from_config(None, None) is None


def test_source_from_config_eval_wins_over_task():
    a = CheckpointSource(log="a.eval", sample_id=1)
    b = CheckpointSource(log="b.eval", sample_id=1)
    assert (
        checkpoint_source_from_config(
            CheckpointConfig(source=a), CheckpointConfig(source=b)
        )
        == b
    )
    assert (
        checkpoint_source_from_config(CheckpointConfig(source=a), CheckpointConfig())
        == a
    )


async def _seed(tmp_path: Path) -> str:
    """Seed sample s1 epoch 1 from a source cut at checkpoint 3; return the eval dir."""
    sample_dir = tmp_path / "logs" / "src.checkpoints" / "s1__1"
    sample_dir.mkdir(parents=True)
    for n in range(1, 6):
        (sample_dir / f"ckpt-{n:05d}.json").write_text(_checkpoint_json(n))
    dest = str(tmp_path / "new.checkpoints")
    await copy_source_payload(
        source=CheckpointSource(
            log=str(tmp_path / "logs" / "src.eval"),
            sample_id="s1",
            epoch=1,
            checkpoint_id=3,
        ),
        destination_eval_dir=dest,
        epochs=[1],
    )
    return dest


async def test_origin_is_source_right_after_seeding(tmp_path: Path) -> None:
    dest = await _seed(tmp_path)
    resume = await resolve_resume_checkpoint(dest, "s1", 1)
    assert resume is not None and resume.origin == "source"


async def test_origin_is_retry_once_a_checkpoint_follows(tmp_path: Path) -> None:
    dest = await _seed(tmp_path)
    d = Path(sample_checkpoints_dir(dest, "s1", 1))
    (d / "ckpt-00004.json").write_text(_checkpoint_json(4))
    resume = await resolve_resume_checkpoint(dest, "s1", 1)
    assert resume is not None and resume.origin == "retry"


async def test_origin_is_retry_without_a_record(tmp_path: Path) -> None:
    dest = await _seed(tmp_path)
    (Path(sample_checkpoints_dir(dest, "s1", 1)) / "source.json").unlink()
    resume = await resolve_resume_checkpoint(dest, "s1", 1)
    assert resume is not None and resume.origin == "retry"


async def test_noop_checkpointer_has_no_origin() -> None:
    cp = _NoopCheckpointer()
    assert cp.resume_origin is None
    assert cp.was_entered is False
    async with cp:
        assert cp.was_entered is True
    assert cp.was_entered is True
