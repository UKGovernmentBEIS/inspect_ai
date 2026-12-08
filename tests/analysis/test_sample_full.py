import json
from pathlib import Path

import pytest

from inspect_ai import Task, eval
from inspect_ai._util.version import has_required_version
from inspect_ai.analysis._dataframe.columns import parse
from inspect_ai.analysis._dataframe.samples.columns import (
    SampleColumn,
    SampleSummary,
)
from inspect_ai.analysis._dataframe.samples.extract import sample_path_reads_metadata
from inspect_ai.analysis._dataframe.samples.table import samples_df
from inspect_ai.dataset import Sample

LOGS_DIR = Path(__file__).parent / "test_logs"

POPULARITY_LOG = LOGS_DIR / "2025-05-12T20-28-13-04-00_popularity.json"


def test_sample_not_full():
    df = samples_df(POPULARITY_LOG)
    assert "metadata_label_confidence" in df.columns
    assert "metadata_nested" in df.columns


def test_sample_metadata_full():
    df = samples_df(
        POPULARITY_LOG,
        columns=SampleSummary
        + [SampleColumn("metadata_*", path="metadata", full=True)],
    )
    assert "metadata_label_confidence" in df.columns
    assert "metadata_nested" in df.columns


def test_sample_param_full():
    df = samples_df(POPULARITY_LOG, columns=SampleSummary, full=True)
    assert "metadata_label_confidence" in df.columns
    assert "metadata_nested" in df.columns


def test_sample_full_inferred_from_path() -> None:
    assert SampleColumn("completion", path="output.completion")._full
    assert not SampleColumn("id", path="id")._full
    assert not SampleColumn("id", path=parse("id"))._full
    # jsonpath-ng < 1.9 renders parsed paths with parentheses, so the
    # full-sample prefix match misses them
    assert SampleColumn(
        "completion", path=parse("output.completion")
    )._full == has_required_version("jsonpath-ng", "1.9.0")


@pytest.mark.parametrize(
    "column,value_column",
    [
        (SampleColumn("long_text", path="metadata.long_text"), "long_text"),
        (SampleColumn("long_text", path=parse("metadata.long_text")), "long_text"),
        (SampleColumn("long_text", path="['metadata']['long_text']"), "long_text"),
        (
            SampleColumn("long_text", path=parse("['metadata']['long_text']")),
            "long_text",
        ),
        (SampleColumn("all_metadata", path="metadata"), "all_metadata"),
        (SampleColumn("metadata_*", path="['metadata']"), "metadata_long_text"),
    ],
)
def test_sample_param_full_reads_custom_metadata_columns(
    tmp_path: Path, column: SampleColumn, value_column: str
) -> None:
    long_text = "x" * 2000
    log = eval(
        Task(dataset=[Sample(input="hi", metadata={"long_text": long_text})]),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )[0]

    # reading parses and caches the column's path, so check a second read too
    for _ in range(2):
        df = samples_df(log.location, columns=[column], full=True)
        value = df[value_column].iloc[0]
        if value_column == "all_metadata":
            value = json.loads(value)["long_text"]
        assert value == long_text


def test_sample_path_reads_metadata() -> None:
    assert sample_path_reads_metadata("metadata")
    assert sample_path_reads_metadata("metadata.long_text")
    assert sample_path_reads_metadata("metadata['long text']")
    assert sample_path_reads_metadata(parse("metadata.long_text"))
    assert sample_path_reads_metadata("(metadata).long_text")
    assert not sample_path_reads_metadata("metadata_extra")
    assert not sample_path_reads_metadata("output.completion")
    assert not sample_path_reads_metadata(None)
