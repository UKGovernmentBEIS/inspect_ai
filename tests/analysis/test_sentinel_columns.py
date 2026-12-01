"""The data frames' columns for what a sentinel did, over a log that holds it."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from inspect_ai import Task, eval
from inspect_ai.analysis import (
    EvalSentinelStats,
    EventTiming,
    SampleColumn,
    SampleSentinelStats,
    SentinelEventColumns,
    evals_df,
    events_df,
    samples_df,
)
from inspect_ai.dataset import Sample
from inspect_ai.event import SentinelEvent
from inspect_ai.event._sentinel import SentinelRemote, SentinelRemoteHumanReview
from inspect_ai.log import read_eval_log, write_eval_log
from inspect_ai.log._sentinel_stats import (
    SentinelRemoteStats,
    SentinelStats,
    SentinelStepCounts,
    eval_sentinel_stats,
)

OLD_LOGS = Path(__file__).parent / "test_logs"

STARTED = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)
ENDED = datetime(2026, 12, 1, 9, 0, 2, tzinfo=timezone.utc)

COMPLETE = SentinelStats(
    steps={"tool_call": SentinelStepCounts(total=3, judged=2, unjudged={"error": 1})},
    actions={"reject": 1, "proceed": 1},
    remote=SentinelRemoteStats(
        proxy_url="http://proxy.test", version=1, release="whole", model_calls=4
    ),
)
WITHHELD = SentinelStats(
    complete=False,
    incomplete_reason="the sidecar withholds its results",
    remote=SentinelRemoteStats(
        proxy_url="http://proxy.test",
        version=1,
        release="whole",
        results_withheld=True,
    ),
)

EVENTS = [
    # a monitor inside Inspect, timed
    SentinelEvent(
        factory="risk",
        path="root/risk",
        function="judge",
        step_id="call_1",
        execution_id="exec_1",
        conversation="main",
        stage="tool_call",
        kind="observation",
        status="reported",
        suspicion=0.5,
        timestamp=STARTED,
        completed=ENDED,
        working_time=1.5,
    ),
    # a sidecar's decision, on a question it asked a person
    SentinelEvent(
        factory="human",
        path="",
        function="tool_call",
        step_id="call_1",
        conversation="main",
        stage="tool_call",
        kind="decision",
        status="reported",
        action="reject",
        remote=SentinelRemote(
            proxy_url="http://proxy.test",
            request_id="irid-1",
            request_received=STARTED,
            reply_received=ENDED,
            trimmed=True,
            human_reviews=[
                SentinelRemoteHumanReview(
                    id="q1", decision="reject", resolution="answered"
                )
            ],
        ),
    ),
    # one with scores for several dimensions
    SentinelEvent(
        factory="dims",
        path="root/dims",
        function="judge",
        step_id="gen_1",
        conversation="main",
        stage="model_output",
        kind="observation",
        status="reported",
        suspicion={"harm": 0.2, "deceit": 0.9},
    ),
    # a step that wasn't judged
    SentinelEvent(
        factory="",
        path="",
        step_id="gen_1",
        conversation="main",
        stage="model_output",
        kind="observation",
        status="unjudged",
        reason="judging_timeout",
    ),
]


@pytest.fixture(scope="module", params=["eval", "json"])
def log(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> str:
    """A log with sentinel events and stats, as an eval under a sentinel writes it."""
    dir = str(tmp_path_factory.mktemp("logs"))
    [ran] = eval(
        Task(dataset=[Sample(input="Hi."), Sample(input="Hello.")]),
        model="mockllm/model",
        log_dir=dir,
        log_format=request.param,
        display="none",
    )
    ran = read_eval_log(ran.location)
    assert ran.samples is not None
    first, second = ran.samples
    first.events = [*first.events, *EVENTS]
    first.sentinel_stats = {"root": COMPLETE}
    second.sentinel_stats = {"root": WITHHELD}
    ran.stats.sentinel_stats = eval_sentinel_stats(
        sample.sentinel_stats for sample in ran.samples
    )
    write_eval_log(ran, ran.location)
    return ran.location


def _events(log: str) -> "pd.DataFrame":
    return events_df(
        log,
        columns=EventTiming + SentinelEventColumns,
        filter=lambda e: e.event == "sentinel",
    )


def test_events_df_reads_a_sentinel_events_fields_and_times(log: str) -> None:
    df = _events(log)

    assert len(df) == 4
    monitor, decision, _, unjudged = (row for _, row in df.iterrows())
    assert monitor["sentinel_event_factory"] == "risk"
    assert monitor["sentinel_event_path"] == "root/risk"
    assert monitor["sentinel_event_function"] == "judge"
    assert monitor["sentinel_event_conversation"] == "main"
    assert monitor["sentinel_event_step_id"] == "call_1"
    assert monitor["sentinel_event_execution_id"] == "exec_1"
    assert monitor["sentinel_event_stage"] == "tool_call"
    assert monitor["sentinel_event_kind"] == "observation"
    assert monitor["completed"] - monitor["timestamp"] == ENDED - STARTED
    assert monitor["working_time"] == 1.5
    assert pd.isna(monitor["sentinel_event_action"])
    assert pd.isna(monitor["sentinel_event_remote_proxy_url"])
    assert decision["sentinel_event_action"] == "reject"
    assert pd.isna(decision["completed"])
    assert (
        unjudged["sentinel_event_status"],
        unjudged["sentinel_event_reason"],
    ) == ("unjudged", "judging_timeout")


def test_events_df_reads_a_sentinel_events_remote_fields(log: str) -> None:
    remote = _events(log).iloc[1]

    assert remote["sentinel_event_remote_proxy_url"] == "http://proxy.test"
    assert remote["sentinel_event_remote_request_id"] == "irid-1"
    assert remote["sentinel_event_remote_request_received"] == STARTED
    assert remote["sentinel_event_remote_reply_received"] == ENDED
    assert bool(remote["sentinel_event_remote_trimmed"]) is True
    [review] = json.loads(remote["sentinel_event_remote_human_reviews"])
    assert (review["id"], review["resolution"]) == ("q1", "answered")


def test_events_df_reads_suspicion(log: str) -> None:
    # text where a report has several, as any column of mixed types
    suspicion = _events(log)["sentinel_event_suspicion"]
    assert float(suspicion.iloc[0]) == 0.5
    assert pd.isna(suspicion.iloc[1])
    assert json.loads(suspicion.iloc[2]) == {"harm": 0.2, "deceit": 0.9}

    # and a number where each has one
    single = events_df(
        log,
        columns=SentinelEventColumns,
        filter=lambda e: (
            isinstance(e, SentinelEvent) and not isinstance(e.suspicion, dict)
        ),
    )["sentinel_event_suspicion"]
    assert single.iloc[0] == 0.5


def test_samples_df_reads_sentinel_stats_without_the_sample(
    log: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.analysis._dataframe.samples import table

    def loads(*args: object, **kwargs: object) -> None:
        raise AssertionError("A sample was loaded.")

    # what a column of the full sample is read with
    full = SampleColumn("messages", path="messages")
    with monkeypatch.context() as patched:
        patched.setattr(table, "read_eval_log_async", loads)
        with pytest.raises(AssertionError, match="A sample was loaded"):
            samples_df(log, columns=[full])

        df = samples_df(log, columns=SampleSentinelStats)

    complete, withheld = (json.loads(stats) for stats in df["sentinel_stats"])
    assert complete["root"]["complete"] is True
    assert complete["root"]["steps"]["tool_call"] == {
        "total": 3,
        "judged": 2,
        "unjudged": {"error": 1},
    }
    assert complete["root"]["remote"]["model_calls"] == 4
    # withheld isn't zero
    assert withheld["root"]["complete"] is False
    assert withheld["root"].get("steps") is None
    assert withheld["root"]["remote"]["results_withheld"] is True


def test_evals_df_reads_the_evals_sentinel_stats(log: str) -> None:
    [stats] = evals_df(log, columns=EvalSentinelStats)["sentinel_stats"]

    root = json.loads(stats)["root"]
    assert (root["samples"], root["incomplete_samples"]) == (1, 1)
    assert root["actions"] == {"reject": 1, "proceed": 1}
    assert root["model_calls"] == 4


def test_a_log_from_before_the_fields_is_read_with_them_empty() -> None:
    assert (
        samples_df(OLD_LOGS, columns=SampleSentinelStats)["sentinel_stats"].isna().all()
    )
    assert evals_df(OLD_LOGS, columns=EvalSentinelStats)["sentinel_stats"].isna().all()
    events = events_df(OLD_LOGS, columns=SentinelEventColumns)
    assert len(events) > 0
    assert events["sentinel_event_step_id"].isna().all()
