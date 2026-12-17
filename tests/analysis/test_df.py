import gc
import io
import json
import tempfile
import weakref
from pathlib import Path
from typing import Any, Callable

import pandas as pd
import pytest
from pydantic import JsonValue
from test_helpers.mm3_collision import OTHER_USER_TURN, USER_TURN

from inspect_ai import Epochs, eval
from inspect_ai._eval.task.task import Task
from inspect_ai._util.hash import mm3_hash
from inspect_ai.analysis import (
    EvalColumn,
    EvalInfo,
    EvalModel,
    EvalResults,
    EvalScores,
    EventInfo,
    EventTiming,
    MessageColumns,
    ModelEventColumns,
    SampleSummary,
    evals_df,
    events_df,
    messages_df,
    samples_df,
)
from inspect_ai.analysis._dataframe import extract
from inspect_ai.analysis._dataframe.evals.columns import EvalTask
from inspect_ai.analysis._dataframe.extract import (
    message_as_str,
    message_render_cache,
    messages_as_str,
    score_details,
)
from inspect_ai.analysis._dataframe.samples.columns import SampleScores
from inspect_ai.analysis._dataframe.util import resolve_logs
from inspect_ai.dataset import Sample
from inspect_ai.event import ModelEvent
from inspect_ai.log import (
    EvalLog,
    MetadataEdit,
    ProvenanceData,
    TagsEdit,
    edit_eval_log,
    list_eval_logs,
    read_eval_log,
    write_eval_log,
)
from inspect_ai.model import (
    ChatMessage,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model import requested_model
from inspect_ai.scorer import Score, Scorer, Target, accuracy, mean, scorer
from inspect_ai.solver import Generate, TaskState, generate, solver, use_tools
from inspect_ai.tool import Tool, tool

LOGS_DIR = Path(__file__).parent / "test_logs"
SECURITY_GUIDE_LOG = LOGS_DIR / "2025-05-12T20-28-26-04-00_security-guide.json"


def test_evals_df():
    df = evals_df(LOGS_DIR)
    assert len(df) == 4


def test_evals_df_total_samples_falls_back_to_header():
    """total_samples survives a missing results block via the header count (#5814)."""
    log = read_eval_log(str(SECURITY_GUIDE_LOG))
    log.results = None
    log.total_samples = 20
    df = evals_df([log])
    assert df.iloc[0]["total_samples"] == 20


def _dict_judge(
    name: str, key: str = "quality", *, extra_metric: bool = False
) -> Callable[[float], Scorer]:
    @scorer(
        name=name, metrics={key: [mean(), accuracy()] if extra_metric else [mean()]}
    )
    def judge(value: float) -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value={key: value * state.epoch})

        return score

    return judge


def _eval_score_columns(
    tmp_path: Path, scorers: list[Scorer], epochs: Epochs | None = None
) -> dict[str, float]:
    eval(
        Task(dataset=[Sample(input="a")], scorer=scorers, epochs=epochs),
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path),
    )
    df = evals_df(tmp_path, columns=EvalScores, quiet=True)
    return {
        column: df[column].iloc[0]
        for column in df
        if isinstance(column, str) and column.startswith("score_")
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_evals_df_scores_with_shared_dict_key(tmp_path: Path, reverse: bool) -> None:
    scorers = [_dict_judge("strict_judge")(0.0), _dict_judge("lenient_judge")(1.0)]
    if reverse:
        scorers.reverse()

    assert _eval_score_columns(tmp_path, scorers) == {
        "score_strict_judge_quality_mean": 0.0,
        "score_lenient_judge_quality_mean": 1.0,
    }


def test_evals_df_scores_with_repeated_dict_scorer(tmp_path: Path) -> None:
    judge = _dict_judge("judge")

    assert _eval_score_columns(tmp_path, [judge(0.0), judge(1.0)]) == {
        "score_judge_quality_mean": 0.0,
        "score_judge1_quality_mean": 1.0,
    }


@pytest.mark.parametrize("multiple_scorers", [False, True])
def test_evals_df_scores_without_collisions_keep_names(
    tmp_path: Path, multiple_scorers: bool
) -> None:
    scorers = [_dict_judge("judge")(0.0)]
    expected = {"score_quality_mean": 0.0}
    if multiple_scorers:
        scorers.append(_dict_judge("other_judge", "helpfulness")(1.0))
        expected["score_helpfulness_mean"] = 1.0

    assert _eval_score_columns(tmp_path, scorers) == expected


def test_evals_df_scores_with_shared_dict_key_and_reducers(tmp_path: Path) -> None:
    scorers = [
        _dict_judge("strict_judge", extra_metric=True)(0.0),
        _dict_judge("lenient_judge")(1.0),
    ]

    assert _eval_score_columns(tmp_path, scorers, Epochs(2, ["mean", "max"])) == {
        "score_strict_judge_quality_mean_mean": 0.0,
        "score_strict_judge_quality_max_mean": 0.0,
        "score_lenient_judge_quality_mean_mean": 1.5,
        "score_lenient_judge_quality_max_mean": 2.0,
        "score_quality_mean_accuracy": 0.0,
        "score_quality_max_accuracy": 0.0,
    }


def test_evals_df_scores_with_reducers():
    """Ensure per-reducer score metrics get distinct columns.

    When the same scorer appears with multiple reducers (e.g. epochs with
    epochs_reducer=["mean","max"]), each reducer's metrics must get distinct
    columns rather than the last one silently overwriting the first.
    """
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalMetric,
        EvalResults,
        EvalScore,
        EvalSpec,
    )

    log = EvalLog(
        status="success",
        eval=EvalSpec(
            created="2024-01-01T00:00:00+00:00",
            task="t",
            dataset=EvalDataset(),
            model="test/model",
            config=EvalConfig(epochs=4, epochs_reducer=["mean", "max"]),
        ),
        results=EvalResults(
            scores=[
                EvalScore(
                    name="match",
                    scorer="match",
                    reducer="mean",
                    metrics={"accuracy": EvalMetric(name="accuracy", value=0.50)},
                ),
                EvalScore(
                    name="match",
                    scorer="match",
                    reducer="max",
                    metrics={"accuracy": EvalMetric(name="accuracy", value=0.90)},
                ),
            ]
        ),
    )

    df = evals_df([log], quiet=True)
    assert "score_match_mean_accuracy" in df.columns
    assert "score_match_max_accuracy" in df.columns
    assert df.iloc[0]["score_match_mean_accuracy"] == 0.50
    assert df.iloc[0]["score_match_max_accuracy"] == 0.90


def test_evals_df_single_reducer_preserves_column_name():
    """A single explicit reducer must NOT rename score columns.

    Disambiguation only kicks in when multiple scores share a name; logs with
    a single reducer keep `score_<name>_<metric>` so existing data frames are
    not silently broken.
    """
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalMetric,
        EvalResults,
        EvalScore,
        EvalSpec,
    )

    log = EvalLog(
        status="success",
        eval=EvalSpec(
            created="2024-01-01T00:00:00+00:00",
            task="t",
            dataset=EvalDataset(),
            model="test/model",
            config=EvalConfig(epochs=4, epochs_reducer=["mean"]),
        ),
        results=EvalResults(
            scores=[
                EvalScore(
                    name="match",
                    scorer="match",
                    reducer="mean",
                    metrics={"accuracy": EvalMetric(name="accuracy", value=0.75)},
                ),
            ]
        ),
    )

    df = evals_df([log], quiet=True)
    assert "score_match_accuracy" in df.columns
    assert "score_match_mean_accuracy" not in df.columns
    assert df.iloc[0]["score_match_accuracy"] == 0.75


def test_evals_df_scores_with_mixed_score_views():
    """Mixed score views keep legacy columns when metric keys don't collide."""
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalMetric,
        EvalResults,
        EvalScore,
        EvalSpec,
    )

    log = EvalLog(
        status="success",
        eval=EvalSpec(
            created="2024-01-01T00:00:00+00:00",
            task="t",
            dataset=EvalDataset(),
            model="test/model",
            config=EvalConfig(epochs=2),
        ),
        results=EvalResults(
            scores=[
                EvalScore(
                    name="match",
                    scorer="match",
                    reducer="mean",
                    metrics={"accuracy": EvalMetric(name="accuracy", value=0.50)},
                ),
                EvalScore(
                    name="match",
                    scorer="match",
                    reducer=None,
                    metrics={"C": EvalMetric(name="C", value=0.50)},
                ),
            ]
        ),
    )

    df = evals_df([log], quiet=True)
    assert "score_match_accuracy" in df.columns
    assert "score_match_mean_accuracy" not in df.columns
    assert "score_match_C" in df.columns
    assert df.iloc[0]["score_match_accuracy"] == 0.50
    assert df.iloc[0]["score_match_C"] == 0.50


def test_evals_df_scores_with_mixed_score_view_metric_collision():
    """Reducer suffixes are still used when metric columns would collide."""
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalMetric,
        EvalResults,
        EvalScore,
        EvalSpec,
    )

    log = EvalLog(
        status="success",
        eval=EvalSpec(
            created="2024-01-01T00:00:00+00:00",
            task="t",
            dataset=EvalDataset(),
            model="test/model",
            config=EvalConfig(epochs=2),
        ),
        results=EvalResults(
            scores=[
                EvalScore(
                    name="match",
                    scorer="match",
                    reducer="mean",
                    metrics={"accuracy": EvalMetric(name="accuracy", value=0.50)},
                ),
                EvalScore(
                    name="match",
                    scorer="match",
                    reducer=None,
                    metrics={"accuracy": EvalMetric(name="accuracy", value=0.75)},
                ),
            ]
        ),
    )

    df = evals_df([log], quiet=True)
    assert "score_match_mean_accuracy" in df.columns
    assert "score_match_accuracy" in df.columns
    assert df.iloc[0]["score_match_mean_accuracy"] == 0.50
    assert df.iloc[0]["score_match_accuracy"] == 0.75


def test_evals_df_headline_metric_uses_metric_key():
    """Headline metric names should stay stable for expanded metric outputs."""
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalMetric,
        EvalResults,
        EvalScore,
        EvalSpec,
    )

    log = EvalLog(
        status="success",
        eval=EvalSpec(
            created="2024-01-01T00:00:00+00:00",
            task="t",
            dataset=EvalDataset(),
            model="test/model",
            config=EvalConfig(),
        ),
        results=EvalResults(
            scores=[
                EvalScore(
                    name="one",
                    scorer="dict_scorer",
                    metrics={
                        "nested_dict_metric_key1": EvalMetric(
                            name="key1",
                            group="nested_dict_metric",
                            value=0.25,
                        ),
                        "nested_dict_metric_key2": EvalMetric(
                            name="key2",
                            group="nested_dict_metric",
                            value=0.75,
                        ),
                    },
                ),
            ]
        ),
    )

    df = evals_df([log], quiet=True)
    assert df.iloc[0]["score_headline_metric"] == "nested_dict_metric_key1"
    assert df.iloc[0]["score_headline_value"] == 0.25
    assert df.iloc[0]["score_one_nested_dict_metric_key1"] == 0.25


def test_evals_df_columns():
    df = evals_df(LOGS_DIR, columns=EvalInfo + EvalModel + EvalResults + EvalTask)
    assert (
        len(df.columns)
        == 1 + len(EvalInfo) + len(EvalModel) + len(EvalResults) + len(EvalTask) - 1
    )
    assert "eval_id" in df.columns
    assert "task_display_name" in df.columns


def test_evals_df_strict():
    df, errors = evals_df(LOGS_DIR, strict=False)
    assert len(df) == 4
    assert len(errors) == 0


@pytest.mark.parametrize(
    "reader,columns",
    [
        (samples_df, SampleSummary),
        (messages_df, MessageColumns),
        (events_df, EventInfo),
    ],
)
def test_sample_readers_strict_eval_column(reader, columns):
    missing = EvalColumn("experiment", path="metadata.experiment", required=True)
    columns = columns + [missing]

    df, errors = reader(SECURITY_GUIDE_LOG, columns=columns, strict=False)
    assert len(df) > 0
    assert df["experiment"].isna().all()
    assert [error.column for error in errors] == ["experiment"]

    with pytest.raises(ValueError, match="experiment"):
        reader(SECURITY_GUIDE_LOG, columns=columns, strict=True)


def test_evals_df_filter():
    logs = list_eval_logs(
        LOGS_DIR.as_posix(), filter=lambda log: log.status == "success"
    )
    df = evals_df(logs)
    assert len(df) == 2

    def task_filter(log: EvalLog) -> bool:
        return log.eval.task == "popularity"

    logs = list_eval_logs(LOGS_DIR.as_posix(), filter=task_filter)
    df = evals_df(logs)
    assert len(df) == 1


def test_samples_df():
    df = samples_df(LOGS_DIR)
    assert len(df) == 7


def test_samples_df_columns():
    df = samples_df(LOGS_DIR, columns=SampleSummary)
    assert "eval_id" in df.columns
    assert "sample_id" in df.columns
    assert "log" in df.columns


def test_samples_df_includes_turn_and_token_limit_usage_columns():
    df = samples_df(LOGS_DIR, columns=SampleSummary)
    assert "turn_count" in df.columns
    assert "token_limit_usage" in df.columns


def test_evals_df_includes_token_limit_type_column():
    from inspect_ai.analysis._dataframe.evals.columns import EvalConfiguration

    df = evals_df(LOGS_DIR, columns=EvalConfiguration)
    assert "token_limit" in df.columns
    assert "token_limit_type" in df.columns


def test_evals_df_sentinel_column(tmp_path: Path) -> None:
    from inspect_ai.log import SentinelConfig

    [plain] = eval(Task(), model="mockllm/model", log_dir=str(tmp_path / "plain"))
    with_sentinel = plain.model_copy(deep=True)
    with_sentinel.eval.config.sentinel = SentinelConfig.model_validate(
        [{"name": "d4_rule", "params": {"reason": "no"}}]
    )
    write_eval_log(with_sentinel, str(tmp_path / "sentinel" / "log.eval"))

    df = evals_df(tmp_path / "sentinel")
    assert "d4_rule" in df["sentinel"].iloc[0]
    df = evals_df(tmp_path / "plain")
    assert "sentinel" in df.columns
    assert df["sentinel"].isna().all()


def test_evals_df_model_args_column(tmp_path: Path) -> None:
    model = get_model(
        "mockllm/model", base_url="http://example.invalid/v1", custom_arg=123
    )
    eval(Task(), model=model, log_dir=str(tmp_path))

    df = evals_df(tmp_path)
    assert df["model_base_url"].to_list() == ["http://example.invalid/v1"]
    assert df["model_args"].to_list() == ['{"custom_arg": 123}']


def test_messages_df():
    df = messages_df(LOGS_DIR)
    assert len(df) == 34


def test_messages_df_columns():
    df = messages_df(LOGS_DIR, columns=EvalModel + MessageColumns)
    assert len(df.columns) == 1 + 1 + 1 + 1 + len(EvalModel) + len(MessageColumns)
    assert "eval_id" in df.columns
    assert "sample_id" in df.columns
    assert "message_id" in df.columns
    assert "log" in df.columns


def test_messages_df_filter():
    df = messages_df(LOGS_DIR, filter=lambda m: m.role == "assistant")
    assert len(df) == 14


@pytest.mark.parametrize("parallel", [False, 2])
def test_messages_df_keeps_shared_input_messages(
    tmp_path: Path, parallel: bool | int
) -> None:
    task = Task(dataset=[Sample(input=[ChatMessageUser(content="Say hi.")])], epochs=2)
    eval(task, model="mockllm/model", log_dir=str(tmp_path))
    df = messages_df(str(tmp_path), parallel=parallel)
    assert df.groupby("sample_id").size().tolist() == [2, 2]


def test_events_df():
    df = events_df(LOGS_DIR)
    assert len(df) == 124


def test_events_df_columns():
    df = events_df(LOGS_DIR, columns=EvalModel + EventInfo + EventTiming)
    assert len(df.columns) == 1 + 1 + 1 + 1 + len(EvalModel) + len(EventInfo) + len(
        EventTiming
    )
    assert "eval_id" in df.columns
    assert "sample_id" in df.columns
    assert "event_id" in df.columns
    assert "log" in df.columns


def test_events_df_filter():
    df = events_df(LOGS_DIR, filter=lambda e: e.event == "tool")
    assert len(df) == 4


def test_events_df_model_event_requested_model(tmp_path: Path):
    @solver
    def bridged_then_direct():
        async def solve(state: TaskState, generate: Generate):
            model = get_model()
            with requested_model("gpt-4o-mini"):
                await model.generate("bridged")
            await model.generate("direct")
            return state

        return solve

    task = Task(dataset=[Sample(input="Say hello.")], solver=bridged_then_direct())
    log = eval(task, model="mockllm/model", log_dir=str(tmp_path))[0]

    df = events_df(
        log,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
    )
    assert df["model_event_model"].tolist() == ["mockllm/model", "mockllm/model"]
    requested = df["model_event_requested_model"]
    assert requested.iloc[0] == "gpt-4o-mini"
    assert pd.isna(requested.iloc[1])

    # logs written before the field have no value
    old = events_df(
        LOGS_DIR, columns=ModelEventColumns, filter=lambda e: e.event == "model"
    )
    assert len(old) > 0
    assert old["model_event_requested_model"].isna().all()


def test_eval_df_display_name():
    with tempfile.TemporaryDirectory() as log_dir:
        eval(Task(display_name="My Task"), model="mockllm/model", log_dir=log_dir)
        df = evals_df(log_dir)
        assert df["task_display_name"].to_list() == ["My Task"]
        eval(Task(name="my_task"), model="mockllm/model", log_dir=log_dir)
        df = evals_df(log_dir)
        assert df["task_display_name"].to_list().sort() == ["My Task", "my_task"].sort()


def test_df_description_columns():
    with tempfile.TemporaryDirectory() as log_dir:
        eval(
            Task(
                dataset=[
                    Sample(id=1, input="x", description="Say x."),
                    Sample(id=2, input="y"),
                ],
                description="Say the input.",
            ),
            model="mockllm/model",
            log_dir=log_dir,
        )
        assert evals_df(log_dir)["task_description"].to_list() == ["Say the input."]
        for full in [False, True]:
            df = samples_df(log_dir, full=full).sort_values("id")
            descriptions = df["description"].to_list()
            assert descriptions[0] == "Say x."
            assert pd.isna(descriptions[1])

    # logs written before descriptions existed read as missing
    assert evals_df(LOGS_DIR)["task_description"].isna().all()
    assert samples_df(LOGS_DIR)["description"].isna().all()


def test_samples_df_with_sample_scores():
    """Test that SampleSummary + SampleScores combination works correctly."""
    df = samples_df(LOGS_DIR, columns=SampleSummary + SampleScores)

    assert "eval_id" in df.columns
    assert "sample_id" in df.columns
    assert "input" in df.columns
    assert "target" in df.columns

    # Check that score columns are present
    score_columns = [col for col in df.columns if col.startswith("score_")]
    assert len(score_columns) > 0


def test_samples_df_message_count():
    """Test that message_count column is available in samples dataframe."""
    df = samples_df(LOGS_DIR, columns=SampleSummary)

    assert "message_count" in df.columns
    assert all(pd.isna(df["message_count"]) | (df["message_count"] >= 0))
    assert any(df["message_count"] > 0)


@pytest.mark.parametrize("strict", [True, False])
def test_samples_df_int_beyond_int64(tmp_path: Path, strict: bool) -> None:
    """A column holding an int beyond int64 becomes exact strings."""
    # pyarrow overflows on "first"; the leading None makes pandas read "big" as float64
    metadata: list[dict[str, JsonValue]] = [
        {"big": None, "first": 2**70},
        {"big": 2**70},
        {"big": 2**64 - 1},
        {"big": -(2**63) - 1},
        {"big": 1},
        {},
    ]
    eval(
        Task(dataset=[Sample(input="hi", metadata=m) for m in metadata]),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )

    if strict:
        df = samples_df(tmp_path, strict=True)
    else:
        df, errors = samples_df(tmp_path, strict=False)
        assert errors == []

    df = df.sort_values("id")
    assert df["metadata_first"].to_list()[0] == str(2**70)
    values = df["metadata_big"].to_list()
    assert pd.isna(values[0])
    assert values[1:5] == [str(2**70), str(2**64 - 1), str(-(2**63) - 1), "1"]
    assert pd.isna(values[5])


def test_samples_df_unscored_nan_in_int_beyond_int64_column(tmp_path: Path) -> None:
    """A NaN (unscored) value stays null when the column becomes strings."""
    values: dict[str | int, float | int] = {1: float("nan"), 2: 2**63, 3: 1}

    @scorer(metrics=[])
    def big_score() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=values[state.sample_id])

        return score

    eval(
        Task(dataset=[Sample(input="hi") for _ in values], scorer=big_score()),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )

    scores = samples_df(tmp_path).sort_values("id")["score_big_score"]
    assert pd.isna(scores.iloc[0])
    assert scores.to_list()[1:] == [str(2**63), "1"]
    assert scores.count() == 2


def test_samples_df_eval_log():
    log = read_eval_log(str(SECURITY_GUIDE_LOG))
    df = samples_df(log)
    assert len(df) == 3


@pytest.mark.parametrize("reader", [samples_df, messages_df, events_df])
def test_sample_readers_do_not_reread_location_from_stream_content(
    reader: Callable[..., Any],
) -> None:
    """A header read from a stream has no location for a reader to re-read."""
    with open(SECURITY_GUIDE_LOG, "rb") as f:
        content = {**json.load(f), "location": str(SECURITY_GUIDE_LOG)}
    log = read_eval_log(io.BytesIO(json.dumps(content).encode()), header_only=True)

    assert log.location == ""
    with pytest.raises(ValueError, match="No recorder for location"):
        reader(log)


def test_samples_df_multiple_eval_logs():
    logs = list_eval_logs(str(LOGS_DIR))
    logs = [read_eval_log(log) for log in logs]
    df = samples_df(logs)
    assert len(df) == 7


def test_evals_df_eval_log():
    log = read_eval_log(str(SECURITY_GUIDE_LOG))
    df = evals_df(log)
    assert len(df) == 1


def test_evals_df_multiple_eval_logs():
    logs = list_eval_logs(str(LOGS_DIR))
    logs = [read_eval_log(log) for log in logs]
    df = evals_df(logs)
    assert len(df) == 4


def test_dataframes_resolve_eval_log_attachments(tmp_path: Path):
    text = " ".join(["attachment content"] * 100)
    log = eval(
        Task(dataset=[Sample(input=text)]),
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path),
    )[0]

    assert log.samples is not None
    assert log.samples[0].attachments

    path_content = messages_df(log.location, quiet=True)["content"].iloc[0]
    object_content = messages_df(log, quiet=True)["content"].iloc[0]
    assert object_content == path_content
    assert "attachment://" not in object_content

    path_input = events_df(
        log.location,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
        quiet=True,
    )["model_event_input"].iloc[0]
    object_input = events_df(
        log,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
        quiet=True,
    )["model_event_input"].iloc[0]
    assert object_input == path_input
    assert "attachment://" not in object_input

    path_call = events_df(
        log.location,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
        quiet=True,
    )["model_event_call"].iloc[0]
    object_call = events_df(
        log,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
        quiet=True,
    )["model_event_call"].iloc[0]
    assert object_call == path_call
    assert "attachment://" not in object_call


def test_messages_df_eval_log():
    log = read_eval_log(str(SECURITY_GUIDE_LOG))
    df = messages_df(log)
    assert len(df) == 15


def test_messages_df_multiple_eval_logs():
    logs = list_eval_logs(str(LOGS_DIR))
    logs = [read_eval_log(log) for log in logs]
    df = messages_df(logs)
    assert len(df) == 34


def test_events_df_eval_log():
    log = read_eval_log(str(SECURITY_GUIDE_LOG))
    df = events_df(log)
    assert len(df) == 42


def test_events_df_multiple_eval_logs():
    logs = list_eval_logs(str(LOGS_DIR))
    logs = [read_eval_log(log) for log in logs]
    df = events_df(logs)
    assert len(df) == 124


def test_evals_df_reflects_edited_tags_and_metadata(tmp_path: Path):
    log_dir = str(tmp_path)
    eval(
        Task(tags=["original"], metadata={"key": "original"}),
        model="mockllm/model",
        log_dir=log_dir,
    )
    log_info = list_eval_logs(log_dir)[0]
    log = read_eval_log(log_info)
    log = edit_eval_log(
        log,
        [
            TagsEdit(tags_add=["added"], tags_remove=["original"]),
            MetadataEdit(metadata_set={"key": "edited"}),
        ],
        ProvenanceData(author="test"),
    )
    write_eval_log(log, log.location)

    df = evals_df(log_dir)
    assert df["tags"].to_list() == ["added"]
    assert df["metadata"].to_list() == ['{"key": "edited"}']


def test_score_details_includes_reason() -> None:
    scores: JsonValue = {
        "match": {
            "value": "I",
            "answer": "foo",
            "reason": "invalid_response_format",
        },
        "other": {"value": "C"},
    }
    details = score_details(scores)
    assert details["match"] == "I"
    assert details["match_reason"] == "invalid_response_format"
    assert details["match_answer"] == "foo"
    # None-safety: absent reason produces no column entry
    assert "other_reason" not in details


def test_resolve_logs_directory_leaves_out_excluded_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    filename = "2026-01-01T00-00-00_task_id.eval"
    for subdir in ["", "artifacts/sample"]:
        (tmp_path / subdir).mkdir(parents=True, exist_ok=True)
        (tmp_path / subdir / filename).touch()
    monkeypatch.setenv("INSPECT_LOG_EXCLUDE_DIRS", "artifacts")

    listed = [log.name for log in list_eval_logs(str(tmp_path))]
    assert len(listed) == 1
    assert resolve_logs(str(tmp_path)) == listed


def test_dataframe_functions_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log_dir = str(tmp_path)
    monkeypatch.setenv("INSPECT_LOG_DIR", log_dir)
    eval(
        Task(),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert len(resolve_logs(None)) > 0

    assert resolve_logs([]) == []
    assert resolve_logs(()) == []
    assert len(evals_df([])) == 0
    assert len(samples_df([])) == 0
    assert len(messages_df([])) == 0
    assert len(events_df([])) == 0


def _tool_loop_log(log_dir: Path, turns: int) -> EvalLog:
    @tool
    def lookup() -> Tool:
        async def execute(query: str) -> str:
            """Look up a value.

            Args:
                query: Value to look up.
            """
            return f"result for {query}"

        return execute

    outputs = [
        ModelOutput.for_tool_call("mockllm/model", "lookup", {"query": f"q{i}"})
        for i in range(turns)
    ] + [ModelOutput.from_content("mockllm/model", "done")]
    task = Task(
        dataset=[Sample(input="start")], solver=[use_tools(lookup()), generate()]
    )
    model = get_model("mockllm/model", custom_outputs=outputs)
    return eval(task, model=model, log_dir=str(log_dir))[0]


def _model_event_inputs(log: EvalLog) -> list[list[ChatMessage]]:
    samples = read_eval_log(log.location).samples
    assert samples is not None
    return [e.input for e in samples[0].events if isinstance(e, ModelEvent)]


def test_events_df_model_event_input_matches_per_message_render(tmp_path: Path):
    log = _tool_loop_log(tmp_path, turns=5)
    df = events_df(
        log.location,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
    )
    expected = [
        "\n\n".join(message_as_str(m) for m in messages)
        for messages in _model_event_inputs(log)
    ]
    assert df["model_event_input"].tolist() == expected


def test_events_df_renders_each_input_message_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log = _tool_loop_log(tmp_path, turns=5)
    distinct = {m.id for messages in _model_event_inputs(log) for m in messages}

    renders = 0

    def counting_message_as_str(message: ChatMessage) -> str:
        nonlocal renders
        renders += 1
        return message_as_str(message)

    monkeypatch.setattr(extract, "message_as_str", counting_message_as_str)
    events_df(
        log.location,
        columns=EventInfo + ModelEventColumns,
        filter=lambda e: e.event == "model",
    )
    assert renders == len(distinct), (
        "expected one render per distinct message; reading the log should share "
        "message objects across model event inputs"
    )


def test_message_render_cache_keeps_rendered_messages_alive():
    # a freed message would let a new message reuse its object id
    message = ChatMessageUser(content="first")
    ref = weakref.ref(message)
    with message_render_cache():
        assert messages_as_str([message]) == "user:\nfirst\n"
        del message
        gc.collect()
        assert ref() is not None
    gc.collect()
    assert ref() is None


def test_message_render_cache_distinguishes_messages_sharing_an_id():
    first = ChatMessageUser(id="shared", content="first")
    second = ChatMessageUser(id="shared", content="second")
    with message_render_cache():
        assert messages_as_str([first]) == "user:\nfirst\n"
        assert messages_as_str([second]) == "user:\nsecond\n"


def test_message_render_cache_does_not_outlive_its_scope():
    message = ChatMessageUser(content="before")
    with message_render_cache():
        assert messages_as_str([message]) == "user:\nbefore\n"
    message.content = "after"
    with message_render_cache():
        assert messages_as_str([message]) == "user:\nafter\n"


def test_messages_without_ids_are_told_apart_by_their_text() -> None:
    """Messages without an id (older logs) are the same only when their text is."""
    from inspect_ai.analysis._dataframe.samples.table import (
        sample_messages_from_events,
    )

    messages: list[ChatMessage] = [
        ChatMessageUser(content=text).model_copy(update={"id": None})
        for text in [USER_TURN, OTHER_USER_TURN, USER_TURN]
    ]
    assert mm3_hash(extract.message_as_str(messages[0])) == mm3_hash(
        extract.message_as_str(messages[1])
    )
    event = ModelEvent(
        model="mockllm/model",
        input=messages,
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(),
    )

    listed = sample_messages_from_events([event], None)

    assert [m.text for m in listed] == [USER_TURN, OTHER_USER_TURN]


def test_message_id_equal_to_another_messages_text_is_kept() -> None:
    """A message whose id equals the text of a message without an id is listed too."""
    from inspect_ai.analysis._dataframe.samples.table import (
        sample_messages_from_events,
    )

    without_id = ChatMessageUser(content="hello").model_copy(update={"id": None})
    with_id = ChatMessageUser(content="other", id=extract.message_as_str(without_id))
    event = ModelEvent(
        model="mockllm/model",
        input=[without_id, with_id],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(),
    )

    listed = sample_messages_from_events([event], None)

    assert [m.text for m in listed] == ["hello", "other"]
