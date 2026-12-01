"""Unit tests for `CheckpointSource` and how it merges across layers."""

from __future__ import annotations

import dataclasses

from inspect_ai.util import CheckpointSource
from inspect_ai.util._checkpoint import CheckpointConfig, CheckpointSampleConfig
from inspect_ai.util._checkpoint._layout.eval_checkpoints_dir import (
    checkpoint_source_from_config,
)
from inspect_ai.util._checkpoint.config import (
    CheckpointDisabled,
    merge_checkpoint_configs,
)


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
