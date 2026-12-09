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

    # Wildcard, slice, and filter selectors on full-only fields
    assert SampleColumn("msg_contents", path="messages[*].content")._full
    assert SampleColumn("msg_contents", path="$.messages[*].content")._full
    assert SampleColumn("msg_contents", path=parse("$.messages[*].content"))._full
    assert SampleColumn("msg_slice", path="messages[0:2].content")._full
    assert SampleColumn("msg_slice", path="$.messages[0:2].content")._full
    assert SampleColumn("msg_slice", path=parse("messages[0:2].content"))._full
    assert SampleColumn(
        "msg_filter", path='messages[?(@.role == "assistant")].content'
    )._full
    assert SampleColumn(
        "msg_filter", path='$.messages[?(@.role == "assistant")].content'
    )._full
    assert SampleColumn(
        "msg_filter", path=parse('$.messages[?(@.role == "assistant")].content')
    )._full
    assert SampleColumn("output_all", path="output.*")._full
    assert SampleColumn("output_all", path="$.output.*")._full

    assert not SampleColumn("id", path="id")._full
    assert not SampleColumn("id", path=parse("id"))._full
    assert not SampleColumn("id", path="$.id")._full
    assert not SampleColumn("meta", path="$.metadata.foo")._full
    assert not SampleColumn("meta_all", path="metadata[*]")._full
    assert not SampleColumn("scores_pos", path="scores[?(@.value > 0)]")._full
    assert not SampleColumn("input_slice", path="$.input[0:1]")._full
    assert not SampleColumn("error", path="error")._full
    assert not SampleColumn("limit", path="limit")._full
    assert not SampleColumn("meta_rec", path="metadata..foo")._full
    assert not SampleColumn("meta_rec_root", path="$.metadata..foo")._full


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
            SampleColumn("msg_wildcard", path="$.messages[*].content"),
            SampleColumn("msg_slice", path=parse("messages[0:2].content")),
            SampleColumn(
                "msg_filter",
                path='$.messages[?(@.role == "assistant")].content',
            ),
            SampleColumn(
                "msg_filter_parsed",
                path=parse('messages[?(@.role == "assistant")].content'),
            ),
        ],
    )
    assert df["completion"].iloc[0] == "Default output from mockllm/model"
    assert df["invalidated_by"].isna().iloc[0]
    assert df["msg_wildcard"].iloc[0] == "Say hello"
    assert df["msg_slice"].iloc[0] == "Say hello"
    assert df["msg_filter"].iloc[0] == "Default output from mockllm/model"
    assert df["msg_filter_parsed"].iloc[0] == "Default output from mockllm/model"
