from pathlib import Path

from inspect_ai import Task, eval
from inspect_ai.analysis._dataframe.columns import parse
from inspect_ai.analysis._dataframe.samples.columns import (
    SampleColumn,
    SampleSummary,
)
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
    assert SampleColumn("completion", path=parse("output.completion"))._full
    assert SampleColumn("completion", path="$.output.completion")._full
    assert SampleColumn("completion", path="$['output']['completion']")._full
    assert SampleColumn("content", path="$.messages[0].content")._full
    assert SampleColumn("invalidated_by", path="invalidation.author")._full
    assert SampleColumn("invalidated_by", path="$.invalidation.author")._full
    assert SampleColumn("timelines", path="timelines")._full
    assert SampleColumn("events_data", path="events_data")._full
    assert SampleColumn("error_tb", path="error.traceback")._full
    assert SampleColumn("limit_type", path="limit.type")._full
    assert SampleColumn("choices", path="choices")._full
    assert SampleColumn("choices", path="$.choices")._full

    assert not SampleColumn("id", path="id")._full
    assert not SampleColumn("id", path=parse("id"))._full
    assert not SampleColumn("id", path="$.id")._full
    assert not SampleColumn("meta", path="$.metadata.foo")._full
    assert not SampleColumn("error", path="error")._full
    assert not SampleColumn("limit", path="limit")._full


def test_sample_full_inferred_e2e(tmp_path: Path) -> None:
    logs = eval(
        Task(dataset=[Sample(input="Say hello", target="hello")]),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )
    log_path = logs[0].location

    df = samples_df(
        log_path,
        columns=[
            SampleColumn("completion", path="$.output.completion"),
            SampleColumn("invalidated_by", path="invalidation.author"),
        ],
    )
    assert df["completion"].iloc[0] == "Default output from mockllm/model"
    assert df["invalidated_by"].isna().iloc[0]
