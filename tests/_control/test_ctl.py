"""Unit tests for the `inspect ctl` CLI.

Covers target resolution (id + name matching), the noun-group command
surface (implied `list`, strict verb boundary), the agent output contract
(envelopes, unconditional task_id, mutation results, cursor validation),
and rendering helpers.
"""

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import click
import httpx
import pytest
from test_helpers.trace import action_record, write_trace_log
from test_helpers.utils import skip_if_trio

from _control.conftest import cli_runner
from inspect_ai._cli.ctl import ctl_command
from inspect_ai._cli.ctl._config import _ConfigResult
from inspect_ai._cli.ctl._failure import _CtlFailure
from inspect_ai._cli.ctl._fetch import (
    _FetchedSummaries,
    _resolve_target_eval,
    _SamplesPage,
)
from inspect_ai._cli.ctl._http import _failure_prefix, _resolve_target_server
from inspect_ai._cli.ctl._knobs import _KNOB_SCOPE
from inspect_ai._cli.ctl._model import _format_backoff, _print_throughput_table
from inspect_ai._cli.ctl._render import (
    _SHORT_ID_LEN,
    _command_hint,
    _echo_error,
    _print_errored_samples_footer,
    _print_events,
    _print_human_table,
    _print_keep_alive_footer,
    _print_messages,
    _print_sample_detail,
    _print_samples_table,
    _render_table,
    _sanitize_control,
    _sanitize_keep_sgr,
    _sanitize_line,
    _truncate,
)
from inspect_ai._cli.ctl._sample import _REQUEUE_ROUTE_MISSING
from inspect_ai._control.discovery import DiscoveredControlServer
from inspect_ai._control.views import ProcessConfigView, TaskConfigView


def _summary(task_id: str, task: str) -> dict[str, str]:
    return {"task_id": task_id, "task": task, "eval_id": f"eval_{task_id}"}


def test_name_match_is_anchored_at_start_or_after_slash() -> None:
    # `gpqa` matches the leaf of inspect_evals/gpqa_diamond, but not the
    # mid-name `failing_gpqa_diamond`.
    summaries = [
        _summary("aaa111", "inspect_evals/gpqa_diamond"),
        _summary("bbb222", "failing_gpqa_diamond"),
    ]
    assert _resolve_target_eval(summaries, "gpqa")["task_id"] == "aaa111"


def test_name_match_at_start_of_name() -> None:
    summaries = [
        _summary("aaa111", "inspect_evals/gpqa_diamond"),
        _summary("bbb222", "failing_gpqa_diamond"),
    ]
    assert _resolve_target_eval(summaries, "failing")["task_id"] == "bbb222"


def test_task_id_takes_precedence_over_name() -> None:
    # `gpqa` is a prefix of task_id "gpqaID" → resolve by id, not by the
    # name match on the other entry.
    summaries = [
        _summary("gpqaID", "something_else"),
        _summary("zzz999", "gpqa_diamond"),
    ]
    assert _resolve_target_eval(summaries, "gpqa")["task_id"] == "gpqaID"


def test_exact_name_preferred_over_prefix() -> None:
    summaries = [_summary("aaa111", "gpqa"), _summary("bbb222", "gpqa_diamond")]
    assert _resolve_target_eval(summaries, "gpqa")["task_id"] == "aaa111"


def test_ambiguous_name_exits(capsys: pytest.CaptureFixture[str]) -> None:
    # Same task against two models → two ids, same name → ambiguous.
    summaries = [
        _summary("aaa111", "inspect_evals/gpqa_diamond"),
        _summary("bbb222", "inspect_evals/gpqa_diamond"),
    ]
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_eval(summaries, "gpqa")
    err = capsys.readouterr().err
    assert "matches multiple tasks" in err
    assert "aaa111" in err and "bbb222" in err


def test_no_match_exits(capsys: pytest.CaptureFixture[str]) -> None:
    summaries = [_summary("aaa111", "inspect_evals/gpqa_diamond")]
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_eval(summaries, "nope")
    assert "No running task matching 'nope'" in capsys.readouterr().err


def _model_summary(task_id: str, task: str, model: str) -> dict[str, str]:
    return {**_summary(task_id, task), "model": model}


def test_model_narrows_ambiguous_name() -> None:
    # The headline scenario: one task × two models — the name matches both
    # rows, and --model narrows to the row running that model.
    summaries = [
        _model_summary("aaa111", "my_task", "openai/gpt-5"),
        _model_summary("bbb222", "my_task", "anthropic/claude-fable-5"),
    ]
    resolved = _resolve_target_eval(summaries, "my_task", model="openai/gpt-5")
    assert resolved["task_id"] == "aaa111"


def test_model_match_is_anchored_and_exact_wins() -> None:
    # `gpt-5` matches the leaf of openai/gpt-5; the exact leaf match wins over
    # the prefix match on openai/gpt-5-mini (the `ctl config --model` rule).
    summaries = [
        _model_summary("aaa111", "my_task", "openai/gpt-5-mini"),
        _model_summary("bbb222", "my_task", "openai/gpt-5"),
    ]
    resolved = _resolve_target_eval(summaries, "my_task", model="gpt-5")
    assert resolved["task_id"] == "bbb222"


def test_model_matching_nothing_exits(capsys: pytest.CaptureFixture[str]) -> None:
    summaries = [_model_summary("aaa111", "my_task", "openai/gpt-5")]
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_eval(summaries, "my_task", model="mistral")
    assert (
        "No running task matching 'my_task' with model matching 'mistral'"
        in capsys.readouterr().err
    )


def test_model_prefix_match_survives_unrelated_exact_match() -> None:
    # Model filtering happens within the selector's matches, so an unrelated
    # task running the exact-named model can't veto the prefix match
    # (`gpt-5` → openai/gpt-5-mini) on the task the selector picked.
    summaries = [
        _model_summary("aaa111", "my_task", "openai/gpt-5-mini"),
        _model_summary("bbb222", "other_task", "openai/gpt-5"),
    ]
    resolved = _resolve_target_eval(summaries, "aaa111", model="gpt-5")
    assert resolved["task_id"] == "aaa111"


def test_model_does_not_reroute_exact_name_match(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The flip side of filtering within the selector's matches: --model can't
    # re-route an exact name match to a prefix-named sibling running the
    # model — the selector means the same rows with or without --model.
    summaries = [
        _model_summary("aaa111", "my_task", "openai/gpt-5"),
        _model_summary("bbb222", "my_task_v2", "anthropic/claude-fable-5"),
    ]
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_eval(summaries, "my_task", model="claude-fable-5")
    assert (
        "No running task matching 'my_task' with model matching 'claude-fable-5'"
        in capsys.readouterr().err
    )


def test_model_narrowed_no_name_match_qualifies_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summaries = [_model_summary("aaa111", "my_task", "openai/gpt-5")]
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_eval(summaries, "other_task", model="gpt-5")
    assert (
        "No running task matching 'other_task' with model matching 'gpt-5'"
        in capsys.readouterr().err
    )


def test_model_still_ambiguous_qualifies_candidate_table(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # name + --model still ambiguous → the same candidate-table error,
    # qualified with the model.
    summaries = [
        _model_summary("aaa111", "my_task", "openai/gpt-5"),
        _model_summary("bbb222", "my_task", "openai/gpt-5"),
    ]
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_eval(summaries, "my_task", model="gpt-5")
    err = capsys.readouterr().err
    assert "matches multiple tasks with model matching 'gpt-5'" in err
    assert "aaa111" in err and "bbb222" in err


def _task_row(task_id: str, task: str, **extra: Any) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "task": task,
        "samples": {"total": 2, "completed": 1, "in_flight": 1},
        "started_at": 1000.0,
        **extra,
    }


def test_tasks_table_shows_model_and_solver_columns(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summaries = [
        _task_row("aaa111", "t1", model="openai/gpt-5", solver="react"),
        _task_row("bbb222", "t2", model="mockllm/model", solver="generate"),
    ]
    _print_human_table(summaries)
    lines = capsys.readouterr().out.splitlines()
    assert "model" in lines[0] and "solver" in lines[0]
    row = next(ln for ln in lines if ln.startswith("aaa111"))
    assert "openai/gpt-5" in row and "react" in row


def test_tasks_table_shows_queued_and_finished_tasks_with_no_samples(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # a task that has not started, and one that ended without starting
    empty = {"total": 0, "completed": 0, "in_flight": 0, "queued": 0}
    # an earlier eval set round's counts, kept on a task queued again
    earlier = {"total": 1, "completed": 0, "errored": 1, "in_flight": 0, "queued": 0}
    _print_human_table(
        [
            _task_row("aaa111", "t1", status="queued", samples=empty),
            _task_row("bbb222", "t2", status="completed", samples=empty),
            _task_row("ccc333", "t3", status="queued", samples=earlier),
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    assert "queued" in next(ln for ln in lines if ln.startswith("aaa111"))
    assert "0/0 (finished)" in next(ln for ln in lines if ln.startswith("bbb222"))
    retried = next(ln for ln in lines if ln.startswith("ccc333"))
    assert "queued" in retried and "complete" not in retried


def test_tasks_table_shows_zero_attempts_for_a_queued_task_beside_a_retried_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    empty = {"total": 0, "completed": 0, "in_flight": 0, "queued": 0}
    _print_human_table(
        [
            _task_row("aaa111", "t1", attempts=2),
            _task_row("bbb222", "t2", status="queued", samples=empty, attempts=0),
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    column = lines[0].index("attempts")
    rows = [ln for ln in lines if ln.startswith(("aaa111", "bbb222"))]
    cells = {ln[:6]: ln[column:].split()[0] for ln in rows}
    assert cells == {"aaa111": "2", "bbb222": "0"}


def test_tasks_table_hides_solver_column_when_absent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An older server may omit `solver` entirely — drop the column rather
    # than render it all-blank.
    _print_human_table([_task_row("aaa111", "t1", model="openai/gpt-5")])
    header = capsys.readouterr().out.splitlines()[0]
    assert "model" in header
    assert "solver" not in header


def test_tasks_table_shows_refusal_and_retry_columns_only_when_nonzero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Zero is the usual value for both, so a standing pair of 0 columns is clutter.

    Same rule as `errors` / `attempts`: the column earns its width by having
    something to report. The `--json` row always carries both keys.
    """
    _print_human_table([_task_row("aaa111", "t1", refusals=0, http_retries=0)])
    header = capsys.readouterr().out.splitlines()[0]
    assert "refusals" not in header and "http_retries" not in header

    _print_human_table(
        [
            _task_row("aaa111", "t1", refusals=2, http_retries=0),
            _task_row("bbb222", "t2", refusals=0, http_retries=9),
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    assert "refusals" in lines[0] and "http_retries" in lines[0]
    assert "2" in next(ln for ln in lines if ln.startswith("aaa111"))
    assert "9" in next(ln for ln in lines if ln.startswith("bbb222"))


def test_tasks_table_survives_a_server_that_omits_the_counters(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An older server reports neither key; that must read as "nothing to show"."""
    _print_human_table([_task_row("aaa111", "t1", model="openai/gpt-5")])
    header = capsys.readouterr().out.splitlines()[0]
    assert "refusals" not in header and "http_retries" not in header


def test_tasks_table_leaves_an_unreported_count_blank_not_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """In a mixed-version fleet, `0` would assert "none happened" about an unknown.

    Observed live: rows from an older server sat at `0` beside a task that had in
    fact retried many times. Blank is the honest cell, matching how the samples
    table renders an unknown turn count.
    """
    _print_human_table(
        [
            _task_row("aaa111", "t1", http_retries=7),  # this server reports
            _task_row("bbb222", "t2"),  # this one does not
            _task_row("ccc333", "t3", http_retries=0),  # reports, and it is zero
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    header = lines[0]
    assert "http_retries" in header
    # Slice by the header's own column offset. Splitting on whitespace cannot work
    # here: the cell under test is EMPTY on one row, so a split would silently
    # return a neighbouring column's token and the assertion would pass for the
    # wrong reason (the `samples` cell contains spaces too).
    start = header.index("http_retries")
    width = len("http_retries")

    def cell(prefix: str) -> str:
        row = next(ln for ln in lines if ln.startswith(prefix))
        return row[start : start + width].strip()

    assert cell("aaa111") == "7"
    assert cell("bbb222") == "", "an unreported count must not read as zero"
    assert cell("ccc333") == "0"


def test_tasks_table_shows_tok_s_only_when_reported_nonzero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Same only-when-something-to-report rule as `refusals`/`http_retries`.

    Blank (not 0) for a row whose server doesn't report the key, matching
    `_format_count`'s convention for the other counters.
    """
    _print_human_table([_task_row("aaa111", "t1", tokens_per_second=None)])
    header = capsys.readouterr().out.splitlines()[0]
    assert "tok/s" not in header

    _print_human_table(
        [
            _task_row("aaa111", "t1", tokens_per_second=41.7),
            _task_row("bbb222", "t2"),  # older server: key absent
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    header = lines[0]
    assert "tok/s" in header
    assert "41.7" in next(ln for ln in lines if ln.startswith("aaa111"))
    start = header.index("tok/s")
    unreported = next(ln for ln in lines if ln.startswith("bbb222"))
    assert unreported[start : start + len("tok/s")].strip() == ""


def test_throughput_table_renders_rates_and_backoff(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _print_throughput_table(
        [
            {
                "model": "anthropic/claude-sonnet-5",
                "output_tokens_per_second": 41.7,
                "requests_per_minute": 12.0,
                "retries_per_minute": 33.0,
                "backoff_ratio": 11.2,
                "retry_waits_active": 14,
                "cumulative": {"retry_wait_seconds": 14220.0},
            },
            {
                "model": "openai/gpt-5",
                "output_tokens_per_second": 310.25,
                "requests_per_minute": 45.0,
                "retries_per_minute": 0.0,
                "backoff_ratio": 0.0,
                "retry_waits_active": 0,
                "cumulative": {"retry_wait_seconds": 0},
            },
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    header = lines[0]
    for column in ("model", "out tok/min", "req/min", "retries/min", "in backoff"):
        assert column in header
    throttled = next(ln for ln in lines if ln.startswith("anthropic/"))
    assert "2.5k" in throttled and "14" in throttled and "3h 57m" in throttled
    healthy = next(ln for ln in lines if ln.startswith("openai/"))
    assert "18.6k" in healthy and healthy.rstrip().endswith("-")


def test_throughput_table_renders_input_and_cache_rates(
    capsys: pytest.CaptureFixture[str],
) -> None:
    base = {
        "output_tokens_per_second": 41.7,
        "requests_per_minute": 12.0,
        "retries_per_minute": 0.0,
        "retry_waits_active": 0,
        "cumulative": {"retry_wait_seconds": 0},
    }
    _print_throughput_table(
        [
            {
                **base,
                "model": "anthropic/claude-sonnet-5",
                "output_tokens_per_minute": 2502.0,
                "input_tokens_per_minute": 182340.0,
                "cache_read_tokens_per_minute": 1523000.0,
                "cache_write_tokens_per_minute": 45210.0,
            },
            {
                **base,
                "model": "openai/gpt-5",
                "output_tokens_per_minute": 2502.0,
                "input_tokens_per_minute": 950.4,
                "cache_read_tokens_per_minute": 0.0,
                "cache_write_tokens_per_minute": 0.0,
            },
            # older server: the new keys are absent
            {**base, "model": "google/gemini-3-pro"},
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    header = lines[0]
    assert len(header) < 120
    rows = {ln.split()[0]: ln for ln in lines[2:]}

    def cell(row: str, column: str) -> str:
        start = header.index(column)
        return row[start : start + len(column)].strip()

    claude = rows["anthropic/claude-sonnet-5"]
    assert cell(claude, "out tok/min") == "2.5k"
    assert cell(claude, "in tok/min") == "182.3k"
    assert cell(claude, "cache rd/wr/min") == "1.5M/45.2k"
    gpt = rows["openai/gpt-5"]
    assert cell(gpt, "in tok/min") == "950"
    assert cell(gpt, "cache rd/wr/min") == "0/0"
    older = rows["google/gemini-3-pro"]
    assert cell(older, "in tok/min") == ""
    assert cell(older, "cache rd/wr/min") == ""
    assert cell(older, "out tok/min") == "2.5k"


def test_throughput_table_output_tokens_per_minute_fallback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    base = {
        "requests_per_minute": 1.0,
        "retries_per_minute": 0.0,
        "retry_waits_active": 0,
        "cumulative": {},
    }
    _print_throughput_table(
        [
            # the per-minute field wins when present
            {
                **base,
                "model": "new/m",
                "output_tokens_per_minute": 9000.0,
                "output_tokens_per_second": 1.0,
            },
            # older server: derived from the per-second rate
            {**base, "model": "older/m", "output_tokens_per_second": 20.5},
            # neither reported: blank, not 0
            {**base, "model": "none/m"},
        ]
    )
    lines = capsys.readouterr().out.splitlines()
    header = lines[0]
    assert "out tok/s" not in header
    start = header.index("out tok/min")
    rows = {ln.split()[0]: ln for ln in lines[2:]}

    def cell(name: str) -> str:
        return rows[name][start : start + len("out tok/min")].strip()

    assert cell("new/m") == "9.0k"
    assert cell("older/m") == "1.2k"
    assert cell("none/m") == ""


def test_throughput_table_fits_120_columns_with_long_model_names(
    capsys: pytest.CaptureFixture[str],
) -> None:
    long_names = [
        "anthropic/claude-sonnet-5-5-20260928",
        "bedrock/us.anthropic.claude-sonnet-5-5-20260928-v1:0",
        "hf/meta-llama/Llama-3.3-70B-Instruct",
    ]
    rates = {
        "output_tokens_per_second": 12345.6,
        "output_tokens_per_minute": 740736.0,
        "input_tokens_per_minute": 182340.0,
        "cache_read_tokens_per_minute": 1523000.0,
        "cache_write_tokens_per_minute": 45210.0,
        "requests_per_minute": 1234.5,
        "retries_per_minute": 333.0,
        "retry_waits_active": 14,
        "cumulative": {"retry_wait_seconds": 14220.0},
    }
    _print_throughput_table(
        [{**rates, "model": name} for name in ["openai/gpt-5", *long_names]]
    )
    lines = capsys.readouterr().out.splitlines()
    assert all(len(line) <= 120 for line in lines)
    header = lines[0]
    start = header.index("in tok/min")
    # a short name keeps its cell
    short = next(ln for ln in lines if ln.startswith("openai/gpt-5 "))
    assert short[start:].startswith("182.3k")
    # a long name is printed whole on its own line, its rates on the next
    for name in long_names:
        index = lines.index(name)
        row = lines[index + 1]
        assert row[:start].split() == ["740.7k"]
        assert row[start:].split() == [
            "182.3k",
            "1.5M/45.2k",
            "1,234.5",
            "333.0",
            "14",
            "3h",
            "57m",
        ]


def test_render_table_without_max_width_keeps_long_first_cell(
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = "x" * 150
    _render_table(("name", "value"), [(name, "1")])
    lines = capsys.readouterr().out.splitlines()
    assert lines[2].rstrip() == f"{name}  1"


def test_format_backoff() -> None:
    assert _format_backoff(None) == "-"
    assert _format_backoff(0) == "-"
    assert _format_backoff(45) == "45s"
    assert _format_backoff(312) == "5m 12s"
    assert _format_backoff(14220) == "3h 57m"


def _sample(
    sample_id: int, status: str, scores: dict[str, object]
) -> dict[str, object]:
    return {
        "sample_id": sample_id,
        "epoch": 1,
        "status": status,
        "total_time": 1.0,
        "total_tokens": 0,
        "message_count": 1,
        "scores": scores,
    }


def test_score_column_shown_for_single_scorer(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [
        _sample(1, "completed", {"match": "C"}),
        _sample(2, "running", {}),  # not scored yet → blank cell
    ]
    _print_samples_table(samples)
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "score" in lines[0]  # header row has the column
    # The completed sample shows its score; the running one is blank.
    completed_row = next(ln for ln in lines if ln.startswith("1 "))
    assert "C" in completed_row


def test_status_marks_pending_interrupt(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A live row's pending cancel resolution is visible in the status cell.

    An initializing sample renders `queued`, so without the marker a deferred
    `sample cancel` would leave no poller-visible evidence it was accepted
    (design/ctl/initializing-sample-cancel.md). Rows without the field (older
    servers, terminal rows) render the bare status.
    """
    samples = [
        {**_sample(1, "queued", {}), "interrupt": "cancel"},
        {**_sample(2, "running", {}), "interrupt": None},
        _sample(3, "completed", {}),
    ]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    assert "queued (cancel requested)" in next(
        ln for ln in lines if ln.startswith("1 ")
    )
    assert "requested" not in next(ln for ln in lines if ln.startswith("2 "))
    assert "requested" not in next(ln for ln in lines if ln.startswith("3 "))

    _print_sample_detail({**_sample(1, "queued", {}), "interrupt": "score"}, False)
    assert "queued (score requested)" in capsys.readouterr().out


def test_score_column_hidden_for_multiple_scorers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [_sample(1, "completed", {"match": "C", "f1": 0.5})]
    _print_samples_table(samples)
    assert "score" not in capsys.readouterr().out.splitlines()[0]


def test_score_column_hidden_when_no_scores(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [_sample(1, "running", {})]
    _print_samples_table(samples)
    assert "score" not in capsys.readouterr().out.splitlines()[0]


def test_idle_column_shown_and_populated_for_running(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import time

    now = time.time()
    samples = [
        {**_sample(1, "running", {}), "last_activity_at": now - 3661},
        {**_sample(2, "completed", {}), "last_activity_at": now - 10},
    ]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    assert "idle" in lines[0]  # column shown because a sample is running
    running_row = next(ln for ln in lines if ln.startswith("1 "))
    assert "1:01:0" in running_row  # ~3661s of idle on the running sample
    # idle is a running-only signal; the completed row carries no idle duration
    completed_row = next(ln for ln in lines if ln.startswith("2 "))
    assert "1:01:0" not in completed_row


def test_idle_column_hidden_when_nothing_running(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [{**_sample(1, "completed", {}), "last_activity_at": 100.0}]
    _print_samples_table(samples)
    assert "idle" not in capsys.readouterr().out.splitlines()[0]


def _activity(a_type: str, started_ago: float, **extra: Any) -> dict[str, Any]:
    import time

    return {
        "type": a_type,
        "count": 1,
        "started_at": time.time() - started_ago,
        "detail": "openai/gpt-5-nano",
        "retries": None,
        "deadline": None,
        "tokens": None,
        "last_progress_at": None,
        **extra,
    }


def test_activity_column_shown_and_rendered_for_generating(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [
        {**_sample(1, "running", {}), "activity": _activity("model", 432)},
        {**_sample(2, "completed", {})},  # no activity → blank cell
    ]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    assert "activity" in lines[0]
    running_row = next(ln for ln in lines if ln.startswith("1 "))
    # ~432s elapsed (prefix match tolerates the second ticking over mid-test)
    assert "generating 7:1" in running_row
    completed_row = next(ln for ln in lines if ln.startswith("2 "))
    assert "generating" not in completed_row


def test_activity_column_hidden_when_no_activity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # a running sample with nothing pending (activity null) keeps the
    # common case uncluttered — the column only appears when informative
    samples = [{**_sample(1, "running", {}), "activity": None}]
    _print_samples_table(samples)
    assert "activity" not in capsys.readouterr().out.splitlines()[0]


def test_activity_cell_renders_tool_and_multi_tool() -> None:
    import time

    from inspect_ai._cli.ctl._render import _format_activity

    # sample `now` after building so elapsed rounds to the intended value
    bash = _activity("tool", 41, detail="bash")
    tools = _activity("tool", 70, detail="bash", count=2)
    now = time.time()
    assert _format_activity(bash, now) == "bash 0:41"
    assert _format_activity(tools, now) == "2 tools 1:10"


def test_activity_cell_renders_retries_and_tokens() -> None:
    import time

    from inspect_ai._cli.ctl._render import _format_activity

    # sample `now` after building so elapsed rounds to the intended value
    retried = _activity("model", 151, retries=2)
    one_retry = _activity("model", 151, retries=1)
    streamed = _activity("model", 151, tokens=1234)
    now = time.time()
    assert _format_activity(retried, now) == "generating 2:31 (2 retries)"
    assert _format_activity(one_retry, now) == "generating 2:31 (1 retry)"
    # layer-2 streamed tokens render when a newer server reports them
    assert _format_activity(streamed, now) == "generating 2:31 · 1.2k tok"


def test_activity_cell_renders_retry_wait() -> None:
    import time

    from inspect_ai._cli.ctl._render import _format_activity

    now = time.time()
    wait = _activity("retry_wait", 10, deadline=now + 45)
    assert _format_activity(wait, now) == "retrying in 0:45"
    # `count` is the attempt that just failed — rendered as "after attempt N"
    # so it can't be misread as the upcoming attempt
    later_attempt = _activity("retry_wait", 10, deadline=now + 45, count=3)
    assert _format_activity(later_attempt, now) == "retrying in 0:45 (after attempt 3)"
    # deadline passed (next attempt imminent) → no misleading countdown
    overdue = _activity("retry_wait", 60, deadline=now - 5)
    assert _format_activity(overdue, now) == "retrying"


def test_activity_cell_renders_pending_human_interaction() -> None:
    import time

    from inspect_ai._cli.ctl._render import _format_activity

    # sample `now` after building so elapsed rounds to the intended value
    approval = _activity("approval", 372, detail="bash")
    two = _activity("approval", 372, detail="bash", count=2)
    question = _activity("question", 123, detail="")
    now = time.time()
    # the gated tool call names the approval; a question has no subject
    assert _format_activity(approval, now) == "approval: bash 6:12"
    assert _format_activity(two, now) == "2 approvals 6:12"
    assert _format_activity(question, now) == "question 2:03"


def test_activity_cell_degrades_for_unknown_type_and_null() -> None:
    import time

    from inspect_ai._cli.ctl._render import _format_activity

    now = time.time()
    assert _format_activity(None, now) == ""
    # a future activity type from a newer server shows its name, not blank
    assert _format_activity(_activity("compacting", 5), now).startswith("compacting")


def test_sample_detail_includes_activity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import time

    from inspect_ai._cli.ctl._render import _print_sample_detail

    detail = {
        "sample_id": "recABC",
        "epoch": 1,
        "status": "running",
        "activity": {
            "type": "model",
            "count": 1,
            "started_at": time.time() - 151,
            "detail": "openai/gpt-5-nano",
            "retries": None,
            "deadline": None,
            "tokens": None,
            "last_progress_at": None,
        },
        "error": None,
        "error_retries": [],
    }
    _print_sample_detail(detail, show_traceback=False)
    header = capsys.readouterr().out.splitlines()[0]
    # ~151s elapsed (prefix match tolerates the second ticking over mid-test)
    assert "generating 2:3" in header


def test_event_summary_renders_pending_model_and_tool() -> None:
    import time

    from inspect_ai._cli.ctl._render import _event_summary

    started = time.time() - 151
    pending_model = {
        "event": "model",
        "model": "openai/gpt-5-nano",
        "pending": True,
        "timestamp": started,
        # the pending event's placeholder output must not leak into the
        # summary as a finished-looking row
        "tokens": 0,
        "stop_reason": "stop",
    }
    # prefix matches tolerate the second ticking over mid-test (~151s elapsed)
    assert _event_summary(pending_model).startswith(
        "openai/gpt-5-nano · generating 2:3"
    )

    pending_tool = {
        "event": "tool",
        "function": "bash",
        "arguments": "ls /data",
        "pending": True,
        "timestamp": started,
    }
    assert _event_summary(pending_tool).startswith("bash(ls /data) · running 2:3")

    completed_model = {
        "event": "model",
        "model": "openai/gpt-5-nano",
        "pending": None,
        "timestamp": started,
        "tokens": 1840,
        "stop_reason": "stop",
    }
    assert _event_summary(completed_model) == "openai/gpt-5-nano · 1840 tok · stop"


def test_turns_column_always_shown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [{**_sample(1, "running", {}), "turn_count": 7}]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    assert "turns" in lines[0]
    row = next(ln for ln in lines if ln.startswith("1 "))
    assert "7" in row  # turn count rendered alongside messages


def test_turns_column_blank_when_unknown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # pending rows and samples logged before turn counting existed carry
    # turn_count=None: render blank, not a misleading 0
    samples = [
        {**_sample(1, "completed", {}), "turn_count": 4},
        _sample(2, "completed", {}),  # no turn_count key -> unknown
    ]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    row1 = next(ln for ln in lines if ln.startswith("1 "))
    row2 = next(ln for ln in lines if ln.startswith("2 "))
    assert row1.split()[-1] == "4"
    # the unknown row has an empty trailing turns cell (one fewer field)
    assert len(row2.split()) == len(row1.split()) - 1


def test_token_limit_columns_shown_when_configured(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [
        {
            **_sample(1, "running", {}),
            "token_limit_usage": 1234,
            "token_limit_total": 5678,
            "token_limit_type": "output",
        },
        _sample(2, "running", {}),  # no configured limit → blank cells
    ]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    assert "limit usage" in lines[0]
    assert "limit total" in lines[0]
    row1 = next(ln for ln in lines if ln.startswith("1 "))
    assert "1234" in row1 and "5678" in row1
    # the sample without a configured limit leaves both cells blank
    row2 = next(ln for ln in lines if ln.startswith("2 "))
    assert "5678" not in row2


def test_token_limit_columns_shown_for_all_type(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # For an "all" limit we still report the pair (usage tracks total tokens),
    # for consistency with computed limits.
    samples = [
        {
            **_sample(1, "running", {}),
            "token_limit_usage": 900,
            "token_limit_total": 9999,
            "token_limit_type": "all",
        }
    ]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    assert "limit usage" in lines[0] and "limit total" in lines[0]
    row = next(ln for ln in lines if ln.startswith("1 "))
    assert "9999" in row


def test_token_limit_columns_hidden_when_no_limit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [_sample(1, "running", {})]  # no token_limit_total anywhere
    _print_samples_table(samples)
    header = capsys.readouterr().out.splitlines()[0]
    assert "limit usage" not in header and "limit total" not in header


def test_sorted_samples_orders_running_queued_terminal_pending() -> None:
    """The cap keeps the head of this order, so every status's rank matters.

    Queued rows must sort between running and terminal by explicit rank —
    not by a started_at tiebreak a terminal row without a start time
    could tie with.
    """
    from inspect_ai._control.state import _sorted_samples

    rows: list[dict[str, Any]] = [
        {"status": "pending", "started_at": None},
        {"status": "completed", "started_at": 100.0},
        {"status": "cancelled", "started_at": None},
        {"status": "running", "started_at": 200.0},
        {"status": "queued", "started_at": None},
        {"status": "error", "started_at": 50.0},
    ]
    ordered = [r["status"] for r in _sorted_samples(rows)]
    assert ordered == [
        "running",
        "queued",
        "cancelled",  # terminal without a start time still sorts after queued
        "error",
        "completed",
        "pending",
    ]


def test_retries_column_shown_when_a_sample_retried(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [
        {**_sample(1, "completed", {}), "retries": 2},
        {**_sample(2, "completed", {}), "retries": 0},  # no retries → blank cell
    ]
    _print_samples_table(samples)
    lines = capsys.readouterr().out.splitlines()
    assert "retries" in lines[0]  # header row has the column
    retried_row = next(ln for ln in lines if ln.startswith("1 "))
    assert "2" in retried_row


def test_retries_column_hidden_when_no_retries(
    capsys: pytest.CaptureFixture[str],
) -> None:
    samples = [{**_sample(1, "completed", {}), "retries": 0}]
    _print_samples_table(samples)
    assert "retries" not in capsys.readouterr().out.splitlines()[0]


def test_sample_detail_shows_prior_attempts_message_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from inspect_ai._cli.ctl._render import _print_sample_detail

    detail = {
        "sample_id": "recABC",
        "epoch": 1,
        "status": "completed",
        "retries": 2,
        "error": None,
        "error_retries": [
            {"message": "RuntimeError('boom 1')", "traceback_ansi": "TB-ONE"},
            {"message": "RuntimeError('boom 2')", "traceback_ansi": "TB-TWO"},
        ],
        "scores": {},
    }
    _print_sample_detail(detail, show_traceback=False)
    out = capsys.readouterr().out
    assert "prior attempts" in out
    assert "attempt 1: RuntimeError('boom 1')" in out
    assert "attempt 2: RuntimeError('boom 2')" in out
    # message-only by default — no traceback bodies
    assert "TB-ONE" not in out and "TB-TWO" not in out


def test_sample_detail_traceback_flag_expands(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from inspect_ai._cli.ctl._render import _print_sample_detail

    detail = {
        "sample_id": 1,
        "epoch": 1,
        "status": "error",
        "retries": 0,
        "error": {"message": "ValueError('nope')", "traceback_ansi": "TRACE-BODY"},
        "error_retries": [],
        "scores": {},
    }
    _print_sample_detail(detail, show_traceback=True)
    out = capsys.readouterr().out
    assert "final error" in out
    assert "ValueError('nope')" in out
    assert "TRACE-BODY" in out


def test_sample_detail_no_errors(capsys: pytest.CaptureFixture[str]) -> None:
    from inspect_ai._cli.ctl._render import _print_sample_detail

    detail = {
        "sample_id": 1,
        "epoch": 1,
        "status": "completed",
        "retries": 0,
        "error": None,
        "error_retries": [],
        "scores": {},
    }
    _print_sample_detail(detail, show_traceback=False)
    assert "(no errors)" in capsys.readouterr().out


def test_sample_detail_withheld_error_renders_marker(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A withheld error renders as an explicit marker, not a blank line.

    A metadata-only detail (no --content) carries each error as an empty dict.
    """
    from inspect_ai._cli.ctl._render import _print_sample_detail

    detail = {
        "sample_id": 1,
        "epoch": 1,
        "status": "error",
        "retries": 1,
        "error": {},
        "error_retries": [{}],
        "scores": {},
    }
    _print_sample_detail(detail, show_traceback=False)
    out = capsys.readouterr().out
    assert "final error" in out and "prior attempts" in out
    assert out.count("withheld — pass --content") == 2


def test_errors_table_lists_retried_and_errored(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from inspect_ai._cli.ctl._render import _print_errors_table

    samples = [
        {
            "sample_id": "recABC",
            "epoch": 1,
            "status": "completed",
            "retries": 1,
            "error": None,
        },
        {
            "sample_id": 2,
            "epoch": 1,
            "status": "error",
            "retries": 0,
            "error": "TimeoutError('slow')",
        },
    ]
    _print_errors_table(samples)
    out = capsys.readouterr().out
    assert "recABC" in out
    assert "TimeoutError('slow')" in out
    assert "retries" in out.splitlines()[0]


def test_print_events_table_and_footer(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from inspect_ai._cli.ctl._render import _print_events

    page = {
        "events": [
            {
                "event": "model",
                "timestamp": 1000.0,
                "model": "openai/gpt",
                "tokens": 42,
                "stop_reason": "stop",
                "completion": "hello",
            },
            {
                "event": "tool",
                "timestamp": 1001.0,
                "function": "bash",
                "arguments": "ls",
                "result": "files",
            },
            {"event": "error", "timestamp": 1002.0, "error": "boom"},
            {
                "event": "info",
                "timestamp": 1003.0,
                "source": "my-solver",
                "data": "phase 1 complete",
            },
        ],
        "next": "CURSORX",
        "done": False,
    }
    _print_events(page, content=True, full=False)
    out = capsys.readouterr().out
    assert "event" in out.splitlines()[0]  # table header
    # per-type summaries
    assert "openai/gpt" in out and "bash" in out and "boom" in out
    assert "my-solver" in out and "phase 1 complete" in out
    # footer: count, "more" (not done), and the resume cursor
    assert "4 events" in out
    assert "more" in out
    assert "next: CURSORX" in out
    # a content read carries no metadata-only pointer
    assert "metadata only" not in out


def test_print_events_metadata_rows_and_footer_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Metadata-only rows render structural fields and error presence.

    The footer points at the --content opt-in.
    """
    from inspect_ai._cli.ctl._render import _print_events

    page = {
        "events": [
            {
                "event": "model",
                "timestamp": 1000.0,
                "model": "openai/gpt",
                "tokens": 42,
                "stop_reason": "stop",
                "has_error": False,
            },
            {
                "event": "tool",
                "timestamp": 1001.0,
                "function": "bash",
                "has_error": True,
            },
        ],
        "next": "CURSORX",
        "done": False,
    }
    _print_events(page, content=False, full=False)
    out = capsys.readouterr().out
    assert "openai/gpt" in out and "42 tok" in out
    assert "bash() → error" in out
    assert "metadata only (pass --content for text)" in out


def test_print_events_footer_response_keyed_on_old_server(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No "metadata only" hint under content a pre-v6 server returned anyway.

    A pre-v6 server ignores the unknown ``content`` query param and returns
    the old content-bearing projection; the footer keys on the response, so
    it must not caption the text printed right above it as withheld.
    """
    from inspect_ai._cli.ctl._render import _print_events

    page = {
        "events": [
            {
                "event": "model",
                "timestamp": 1000.0,
                "model": "openai/gpt",
                "tokens": 42,
                "stop_reason": "stop",
                "completion": "hello",
                "error": None,
            }
        ],
        "next": None,
        "done": True,
    }
    _print_events(page, content=False, full=False)
    out = capsys.readouterr().out
    assert "hello" in out
    assert "metadata only" not in out


def test_print_events_empty_and_done(capsys: pytest.CaptureFixture[str]) -> None:
    from inspect_ai._cli.ctl._render import _print_events

    _print_events({"events": [], "next": "X", "done": True}, content=True, full=False)
    out = capsys.readouterr().out
    assert "(no events)" in out
    assert "done" in out
    assert "next:" not in out  # a done stream offers no resume cursor


def test_print_events_full_pretty_prints_raw(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full mode emits raw JSON: nested fields the summary table can't render."""
    from inspect_ai._cli.ctl._render import _print_events

    page = {
        "events": [
            {
                "event": "model",
                # raw model_dump timestamps are ISO strings, not unix floats
                "timestamp": "2026-07-14T19:10:05+00:00",
                "model": "openai/gpt",
                "output": {"usage": {"total_tokens": 42}, "completion": "hello"},
            }
        ],
        "next": "CURSORX",
        "done": False,
    }
    _print_events(page, content=False, full=True)
    out = capsys.readouterr().out
    # nested raw fields survive (the compact table would have dropped them)
    assert '"total_tokens": 42' in out
    assert '"completion": "hello"' in out
    assert "2026-07-14T19:10:05+00:00" in out
    # the cursor footer still supports polling loops
    assert "1 event" in out
    assert "more" in out
    assert "next: CURSORX" in out


def test_keep_alive_footer_on_when_all_tasks_keep_alive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summaries = [{"keep_alive": True}, {"keep_alive": True}]
    _print_keep_alive_footer(summaries)
    assert "keep-alive: on" in capsys.readouterr().out


def test_keep_alive_footer_off_hints_keep_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summaries = [{"keep_alive": False}, {"keep_alive": False}]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "keep-alive: off" in out
    # off everywhere → hint at the command that turns it on
    assert "inspect ctl process keep" in out


def test_keep_alive_footer_off_when_field_absent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An older server may omit keep_alive entirely — treated as off.
    _print_keep_alive_footer([{}, {}])
    assert "keep-alive: off" in capsys.readouterr().out


def test_keep_alive_footer_mixed_reports_counts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summaries = [{"keep_alive": True}, {"keep_alive": False}, {"keep_alive": False}]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "keep-alive: mixed" in out
    assert "1/3 on" in out


def test_errored_samples_footer_points_at_triage_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # sums latest-attempt errors across rows (rows without any count as 0)
    summaries: list[dict[str, Any]] = [
        {"samples": {"errored": 2}},
        {"samples": {"errored": 1}},
        {"samples": {}},
    ]
    _print_errored_samples_footer(summaries)
    out = capsys.readouterr().out
    assert "3 samples errored" in out
    assert "inspect ctl sample errors" in out


def test_errored_samples_footer_singular(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _print_errored_samples_footer([{"samples": {"errored": 1}}])
    assert "1 sample errored" in capsys.readouterr().out


def test_errored_samples_footer_absent_without_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An older server may omit `samples` entirely — treated as no errors.
    _print_errored_samples_footer([{"samples": {"errored": 0}}, {}])
    assert capsys.readouterr().out == ""


def test_footer_reports_paused_tasks(capsys: pytest.CaptureFixture[str]) -> None:
    summaries: list[dict[str, Any]] = [
        {"keep_alive": True, "paused": "task", "quiesced": True},
        {"keep_alive": True, "paused": None},
    ]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "paused: 1/2 tasks (1 quiesced)" in out
    # held only by the task latch → advertise only the command that resumes it
    assert "inspect ctl task resume" in out
    assert "inspect ctl model resume" not in out
    assert "inspect ctl process resume" not in out
    # keep-alive on → the run parks rather than exiting, no contradiction
    assert "never finishes" not in out


def test_footer_flags_process_paused_with_exit_when_done(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A process-paused run with keep-alive off never reaches its exit."""
    summaries: list[dict[str, Any]] = [
        {"keep_alive": False, "paused": "process", "quiesced": False}
    ]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "paused: 1/1 task" in out
    assert "never finishes" in out


def test_footer_flags_task_paused_with_exit_when_done(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A task-level pause with keep-alive off also never reaches its exit."""
    summaries: list[dict[str, Any]] = [
        {"keep_alive": False, "paused": "task", "quiesced": False}
    ]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "paused: 1/1 task" in out
    assert "never finishes" in out


def test_footer_silent_when_nothing_paused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # older servers omit the field entirely — treated as not paused
    _print_keep_alive_footer([{"keep_alive": True}])
    out = capsys.readouterr().out
    assert "paused" not in out


def test_footer_reports_model_paused_sources(
    capsys: pytest.CaptureFixture[str],
) -> None:
    summaries: list[dict[str, Any]] = [
        {
            "keep_alive": True,
            "paused": ["model"],
            "quiesced": False,
            "paused_models": ["mockllm/model"],
        },
        {"keep_alive": True, "paused": None, "paused_models": ["mockllm/model"]},
    ]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "paused: 1/2 tasks" in out
    # held only by the model latch → advertise only the command that resumes it
    assert "inspect ctl model resume" in out
    assert "inspect ctl task resume" not in out
    assert "inspect ctl process resume" not in out
    assert "paused models: mockllm/model" in out


def test_footer_reports_latched_model_with_no_paused_rows(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A latched model whose tasks are all still queued has no paused row.

    An unstarted task has no summary, so the per-row `paused` sources can't
    surface the latch — the process-level `paused_models` stamp is what
    keeps it from holding work invisibly.
    """
    summaries: list[dict[str, Any]] = [
        {"keep_alive": True, "paused": None, "paused_models": ["mockllm/model"]}
    ]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "paused models: mockllm/model" in out
    assert "inspect ctl model resume" in out


def test_footer_reports_each_holding_latch_when_mixed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two tasks held by different latches → advertise both resume commands.

    The footer's resume hints are the union of the latches actually holding a
    paused task, in fixed task → model → process order.
    """
    summaries: list[dict[str, Any]] = [
        {"keep_alive": True, "paused": ["task"]},
        {"keep_alive": True, "paused": ["model"], "paused_models": ["mockllm/model"]},
    ]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "paused: 2/2 tasks" in out
    assert "inspect ctl task resume" in out
    assert "inspect ctl model resume" in out
    assert "inspect ctl process resume" not in out


def test_footer_composes_quiesced_and_held_details(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The paused-footer detail combines the quiesced and held counts.

    Held samples are summed across ALL rows, not just paused ones: a hard
    model pause holds other tasks' grader/role calls to that model without
    stamping a latch source on their rows.
    """
    summaries: list[dict[str, Any]] = [
        {"keep_alive": True, "paused": ["task"], "quiesced": True},
        {"keep_alive": True, "paused": ["task"], "paused_now": ["task"], "held": 2},
        {"keep_alive": True, "paused": None, "held": 1},
    ]
    _print_keep_alive_footer(summaries)
    out = capsys.readouterr().out
    assert "paused: 2/3 tasks (1 quiesced, 3 held)" in out


def test_footer_warns_on_held_samples_with_no_paused_rows(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Held samples with no paused row still print the don't-kill-yet warning.

    A hard model pause whose primary tasks have no rows yet leaves the held
    samples as the only visible trace — the footer must not stay silent.
    """
    _print_keep_alive_footer([{"keep_alive": True, "held": 2}])
    out = capsys.readouterr().out
    assert "held: 2 samples held at the next model call" in out
    assert "forfeits in-sample progress" in out
    # singular form
    _print_keep_alive_footer([{"keep_alive": True, "held": 1}])
    assert "held: 1 sample held" in capsys.readouterr().out


def test_format_paused_renders_source_lists() -> None:
    from inspect_ai._cli.ctl._render import _format_paused

    assert _format_paused({"paused": ["task", "model"]}) == "task+model"
    assert _format_paused({"paused": ["model"], "quiesced": True}) == "model (quiesced)"
    # legacy servers (<= 0.3.250) send a string, with "both" for task+process
    assert _format_paused({"paused": "both"}) == "task+process"
    assert _format_paused({"paused": "task"}) == "task"
    assert _format_paused({"paused": None}) == ""


def test_format_paused_marks_hard_sources_and_held_counts() -> None:
    from inspect_ai._cli.ctl._render import _format_paused

    # only the hard-holding latch gets the (now) marker
    assert (
        _format_paused({"paused": ["task", "model"], "paused_now": ["model"]})
        == "task+model(now)"
    )
    # a hard pause issued while nothing was in flight quiesces immediately
    assert (
        _format_paused({"paused": ["task"], "paused_now": ["task"], "quiesced": True})
        == "task(now) (quiesced)"
    )
    # a nonzero held count replaces the quiesced marker (a held sample is
    # still dispatched, so the two can't co-occur)
    assert (
        _format_paused({"paused": ["task"], "paused_now": ["task"], "held": 2})
        == "task(now) (2 held)"
    )
    # held with no latch sources of its own: another task's `model pause
    # --now` holds this task's grader/role calls to that model
    assert _format_paused({"paused": None, "held": 3}) == "(3 held)"


def test_format_process_paused_marks_hard_pause() -> None:
    from inspect_ai._cli.ctl._process import _format_process_paused

    assert _format_process_paused(None, False) == "?"
    assert _format_process_paused(False, False) == "no"
    assert _format_process_paused(True, False) == "yes"
    assert _format_process_paused(True, True) == "yes (now)"


class _FakeServer:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.socket_path = f"/tmp/{pid}.sock"


def test_resolve_target_server_defaults_to_sole_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_FakeServer(7)]
    )
    assert _resolve_target_server(None).pid == 7


def test_resolve_target_server_matches_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = [_FakeServer(7), _FakeServer(8)]
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: servers
    )
    assert _resolve_target_server(8).pid == 8


def test_resolve_target_server_ambiguous_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    servers = [_FakeServer(7), _FakeServer(8)]
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: servers
    )
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_server(None)
    err = capsys.readouterr().err
    assert "Multiple inspect processes" in err
    assert "7" in err and "8" in err


def test_resolve_target_server_unknown_pid_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_FakeServer(7)]
    )
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_server(99)
    assert "No running inspect process with pid 99" in capsys.readouterr().err


def test_resolve_target_server_none_running_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [])
    with pytest.raises(click.exceptions.Exit):
        _resolve_target_server(None)
    assert "No running inspect processes found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        ["task", "list"],
        ["process", "list"],
        ["process", "release"],
        ["process", "anomalies"],
    ],
)
def test_ctl_without_unix_sockets_says_why_nothing_is_listed(
    monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [])
    monkeypatch.setattr("inspect_ai._control.discovery.has_unix_sockets", lambda: False)

    result = cli_runner().invoke(ctl_command, command)

    output = " ".join(result.output.split())
    assert "not available on native Windows" in output
    assert "--ctl-server=keep" not in output


# --- read timeout / retry behavior (issue #14) -----------------------------


def _stub_httpx(
    monkeypatch: pytest.MonkeyPatch,
    sequence: list[object] | dict[str, list[object]],
) -> dict[str, int]:
    """Replace httpx in ctl so each ``client.get`` consumes one ``sequence`` item.

    Each item is either an ``Exception`` to raise (e.g. a ``TimeoutException``),
    a payload to return from ``response.json()``, or a ``(status_code, payload)``
    tuple for a non-200 response. A ``str`` payload is a raw response body:
    ``json()`` parses it, so plain text raises as it would from real httpx.
    Returns a dict whose ``"gets"`` entry counts how many requests were
    attempted.

    Both the sync and async clients are stubbed: reads go out over the async
    client, while a non-idempotent mutation still takes the sync path.

    Pass a **dict keyed by socket path** whenever more than one target is read
    concurrently — each target then draws from its own queue, so the test does
    not depend on the order the task group happens to start its reads in
    (asyncio schedules them FIFO; trio deliberately randomizes). A bare list is
    one shared queue, fine for a single target's successive attempts.
    """
    counter = {"gets": 0, "posts": 0, "patches": 0}
    shared = None if isinstance(sequence, dict) else list(sequence)
    by_socket = (
        {socket: list(items) for socket, items in sequence.items()}
        if isinstance(sequence, dict)
        else {}
    )

    class _Resp:
        def __init__(self, payload: object, status_code: int = 200) -> None:
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self) -> None:
            # faithful to httpx: a 4xx/5xx raises HTTPStatusError carrying a
            # response whose status_code callers can inspect
            if self.status_code >= 400:
                import httpx

                request = httpx.Request("GET", "http://localhost/stub")
                response = httpx.Response(self.status_code, request=request)
                raise httpx.HTTPStatusError(
                    f"{self.status_code}", request=request, response=response
                )

        def json(self) -> object:
            # faithful to httpx: a str payload is a raw body to be parsed, so
            # plain text (e.g. uvicorn's connection-limit rejection) raises
            # JSONDecodeError (a ValueError) just as a real response would
            if isinstance(self._payload, str):
                return json.loads(self._payload)
            return self._payload

    count_key = {"get": "gets", "post": "posts", "patch": "patches"}

    class _Transport:
        """Stands in for httpx's transport, carrying the uds through to _next."""

        def __init__(self, uds: str | None = None, **kwargs: object) -> None:
            self.uds = uds

    def _next(kind: str, uds: str | None) -> _Resp:
        counter[kind] += 1
        item = (shared if shared is not None else by_socket[str(uds)]).pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            status, payload = item
            return _Resp(payload, status)
        return _Resp(item)

    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.uds = getattr(kwargs.get("transport"), "uds", None)

        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def get(self, path: str, params: object = None) -> _Resp:
            return _next("gets", self.uds)

        def post(self, path: str, params: object = None) -> _Resp:
            return _next("posts", self.uds)

        def patch(self, path: str, params: object = None) -> _Resp:
            return _next("patches", self.uds)

        def request(self, method: str, path: str, params: object = None) -> _Resp:
            return _next(count_key[method], self.uds)

    class _AsyncClient:
        # only `request` — the async path is reads and idempotent mutations,
        # which all go through it; the one-shot mutation takes the sync client
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.uds = getattr(kwargs.get("transport"), "uds", None)

        async def __aenter__(self) -> "_AsyncClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def request(self, method: str, path: str, params: object = None) -> _Resp:
            return _next(count_key[method], self.uds)

    monkeypatch.setattr("inspect_ai._cli.ctl._http.httpx.Client", _Client)
    monkeypatch.setattr("inspect_ai._cli.ctl._http.httpx.HTTPTransport", _Transport)
    monkeypatch.setattr("inspect_ai._cli.ctl._http.httpx.AsyncClient", _AsyncClient)
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.httpx.AsyncHTTPTransport", _Transport
    )
    return counter


async def _await_sibling(event: anyio.Event, who: str) -> None:
    """Park until a sibling read completes, failing loudly if none ever does.

    The barrier the concurrency tests are built on: it can only be crossed
    with more than one read in flight, so a fan-out that went back to reading
    one target at a time trips the deadline with a message that says so,
    rather than hanging the suite or surfacing a bare TimeoutError. Two
    seconds is generous — a concurrent fan-out crosses it in one scheduling
    pass, and nothing here waits on real I/O.
    """
    try:
        with anyio.fail_after(2):
            await event.wait()
    except TimeoutError:
        raise AssertionError(
            f"{who} was still the only read in flight after 2s — the fan-out "
            "is issuing its reads one at a time"
        ) from None


def _disc(pid: int) -> "DiscoveredControlServer":
    from pathlib import Path

    return DiscoveredControlServer(
        pid=pid, socket_path=Path(f"/tmp/{pid}.sock"), started_at=0.0
    )


async def test_get_with_retry_retries_timeout_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read that times out twice, then succeeds, returns the payload.

    Each timeout prints a status to stderr; the eventual success is returned.
    """
    import httpx

    from inspect_ai._cli.ctl._http import _get_with_retry_async

    counter = _stub_httpx(
        monkeypatch,
        [httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"), [{"task_id": "a"}]],
    )
    result = await _get_with_retry_async("/tmp/x.sock", "/tasks", what="Reading tasks")
    assert result == [{"task_id": "a"}]
    assert counter["gets"] == 3
    err = capsys.readouterr().err
    assert err.count("retrying") == 2
    assert "attempt 1/8" in err and "attempt 2/8" in err


async def test_get_with_retry_exhausts_and_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Eight consecutive timeouts exhaust the retries → error + failure status."""
    import httpx

    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS, _get_with_retry_async

    counter = _stub_httpx(monkeypatch, [httpx.ReadTimeout("slow")] * _REQUEST_ATTEMPTS)
    with pytest.raises(click.exceptions.Exit) as exc_info:
        await _get_with_retry_async(
            "/tmp/x.sock", "/tasks", what="Reading tasks", pid=7
        )
    assert exc_info.value.exit_code == 1
    assert counter["gets"] == _REQUEST_ATTEMPTS
    err = capsys.readouterr().err
    assert f"gave up after {_REQUEST_ATTEMPTS} attempts" in err
    # the terminal busy narration teaches the escalation path, scoped to the
    # target process when the caller knows it
    assert "inspect ctl process anomalies 7" in err


def test_config_read_retries_timeout_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A config read (GET) retries a busy process on timeout, like other reads."""
    import httpx

    from inspect_ai._cli.ctl._config import _exec_limits

    # deliberately partial (this exercises transport retry, not shape)
    view: dict[str, Any] = {"max_samples": {"adjustable": False}, "buffer": None}
    counter = _stub_httpx(
        monkeypatch,
        [httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow"), view],
    )
    result = _exec_limits(
        "/tmp/x.sock",
        "t1",
        max_samples=None,
        max_sandboxes=None,
        max_connections=None,
        model=None,
        dry_run=False,
    )
    assert result.view == view
    assert result.mutated is False
    assert counter["gets"] == 3
    assert counter["patches"] == 0
    assert "retrying" in capsys.readouterr().err


def test_config_set_does_not_retry_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A config update (PATCH) is single-shot — a mutation must not be retried."""
    import httpx

    from inspect_ai._cli.ctl._config import _exec_limits

    counter = _stub_httpx(monkeypatch, [httpx.ReadTimeout("slow")])
    with pytest.raises(click.exceptions.Exit) as exc_info:
        _exec_limits(
            "/tmp/x.sock",
            "t1",
            max_samples=None,
            max_sandboxes=None,
            max_connections=None,
            model=None,
            log_buffer=3,
            dry_run=False,
        )
    assert exc_info.value.exit_code == 1
    assert counter["patches"] == 1  # tried once, no retry
    assert "Failed to update config" in capsys.readouterr().err


async def test_get_with_retry_busy_raises_without_terminal_echo(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A degradable read raises _ServerBusy on exhaustion — no 'gave up' echo.

    The raising caller owns the terminal narration (its skip/omit message);
    a helper-printed 'gave up … busy; try again shortly' right before it
    would double-narrate. Only the shared per-attempt retry lines print.
    """
    import httpx

    from inspect_ai._cli.ctl._http import _get_with_retry_async, _ServerBusy

    counter = _stub_httpx(monkeypatch, [httpx.ReadTimeout("slow")] * 2)
    with pytest.raises(_ServerBusy):
        await _get_with_retry_async(
            "/tmp/x.sock",
            "/tasks",
            what="Reading tasks",
            raise_on_busy=True,
            attempts=2,
        )
    assert counter["gets"] == 2
    err = capsys.readouterr().err
    # the final attempt doesn't promise a retry that never comes
    assert err.count("retrying") == 1
    assert "attempt 2/2" in err
    assert "gave up" not in err


async def test_get_with_retry_retries_503_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 503 — the server's connection-limit backstop — retries like a timeout.

    The server rejects over-cap connections with an instant 503 (uvicorn
    ``limit_concurrency``): the process is alive but saturated, so the read
    must narrate-and-retry (busy semantics) rather than fail as unreachable.
    """
    from inspect_ai._cli.ctl import _http
    from inspect_ai._cli.ctl._http import _get_with_retry_async

    monkeypatch.setattr(_http, "_REJECTED_RETRY_DELAY", 0)
    counter = _stub_httpx(
        monkeypatch, [(503, "Service Unavailable"), [{"task_id": "a"}]]
    )
    result = await _get_with_retry_async("/tmp/x.sock", "/tasks", what="Reading tasks")
    assert result == [{"task_id": "a"}]
    assert counter["gets"] == 2
    err = capsys.readouterr().err
    assert "concurrent-connection limit" in err
    assert "retrying" in err


async def test_get_with_retry_503_exhausts_with_rejection_wording(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """All-503 exhaustion reports the connection-limit cause, not the timeout one."""
    from inspect_ai._cli.ctl import _http
    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS, _get_with_retry_async

    monkeypatch.setattr(_http, "_REJECTED_RETRY_DELAY", 0)
    counter = _stub_httpx(
        monkeypatch, [(503, "Service Unavailable")] * _REQUEST_ATTEMPTS
    )
    with pytest.raises(click.exceptions.Exit) as exc_info:
        await _get_with_retry_async(
            "/tmp/x.sock", "/tasks", what="Reading tasks", pid=7
        )
    assert exc_info.value.exit_code == 1
    assert counter["gets"] == _REQUEST_ATTEMPTS
    err = capsys.readouterr().err
    assert f"gave up after {_REQUEST_ATTEMPTS} attempts" in err
    assert "concurrent-connection limit" in err
    # a rejection answers instantly — the terminal line must not claim the
    # attempts each waited out the timeout
    assert "15s each" not in err
    assert "inspect ctl process anomalies 7" in err


async def test_get_with_retry_503_raises_busy_with_rejection_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under raise_on_busy an all-503 read raises _ServerBusy with the cause."""
    from inspect_ai._cli.ctl import _http
    from inspect_ai._cli.ctl._http import _get_with_retry_async, _ServerBusy

    monkeypatch.setattr(_http, "_REJECTED_RETRY_DELAY", 0)
    counter = _stub_httpx(monkeypatch, [(503, "Service Unavailable")] * 2)
    with pytest.raises(_ServerBusy) as exc_info:
        await _get_with_retry_async(
            "/tmp/x.sock",
            "/tasks",
            what="Reading tasks",
            raise_on_busy=True,
            attempts=2,
        )
    assert counter["gets"] == 2
    assert exc_info.value.busy_cause == _http._REJECTED_PROBLEM
    assert "concurrent-connection limit" in str(exc_info.value)


async def test_get_with_retry_mixed_exhaustion_names_both_causes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mixed timeout/503 exhaustion must not claim a single false cause.

    Attempts that hit both failure kinds used to be worded from the final
    attempt alone — e.g. seven instant rejections then a timeout claimed
    every attempt waited out the 15s timeout. The terminal error must name
    both counts.
    """
    import httpx

    from inspect_ai._cli.ctl import _http
    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS, _get_with_retry_async

    monkeypatch.setattr(_http, "_REJECTED_RETRY_DELAY", 0)
    _stub_httpx(
        monkeypatch,
        [httpx.ReadTimeout("slow")]
        + [(503, "Service Unavailable")] * (_REQUEST_ATTEMPTS - 1),
    )
    with pytest.raises(click.exceptions.Exit):
        await _get_with_retry_async("/tmp/x.sock", "/tasks", what="Reading tasks")
    err = capsys.readouterr().err
    assert (
        f"1 timed out and {_REQUEST_ATTEMPTS - 1} hit the server's "
        "concurrent-connection limit" in err
    )


@pytest.mark.parametrize(
    "body",
    [{"error": "component not ready"}, {"detail": "component not ready"}],
    ids=["error-convention", "fastapi-http-exception"],
)
async def test_get_with_retry_passes_handler_503_through(
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, str],
) -> None:
    """A 503 carrying any JSON dict body is a handler's, not the cap's.

    No control endpoint returns 503 today, but uvicorn's connection-limit
    rejection is always plain text — so a JSON dict body, whether the
    server's ``{"error": ...}`` convention or FastAPI's stock
    ``{"detail": ...}`` from ``HTTPException``, must reach the caller
    (here: non-2xx → unreachable) rather than be consumed and retried as
    a capacity rejection.
    """
    from inspect_ai._cli.ctl._http import _get_with_retry_async, _ServerUnreachable

    counter = _stub_httpx(monkeypatch, [(503, body)])
    with pytest.raises(_ServerUnreachable):
        await _get_with_retry_async("/tmp/x.sock", "/tasks", what="Reading tasks")
    assert counter["gets"] == 1  # not retried as a capacity rejection


def test_busy_narrator_dedups_per_attempt_and_problem(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A shared narrator collapses same-cause repeats but not differing causes.

    503 rejections pace differently from timeouts, so a fast-rejected target
    reaching an attempt number first must not silence a slower sibling's
    timeout narration for the same attempt (and vice versa).
    """
    from inspect_ai._cli.ctl._http import _REJECTED_PROBLEM, _BusyNarrator

    narrator = _BusyNarrator("Reading tasks from 2 processes")
    narrator.narrate(1, 8, _REJECTED_PROBLEM)  # fast-rejected target
    narrator.narrate(1, 8)  # slower timing-out sibling, same attempt number
    narrator.narrate(1, 8, _REJECTED_PROBLEM)  # repeat: collapsed
    narrator.narrate(1, 8)  # repeat: collapsed
    err = capsys.readouterr().err
    assert err.count("concurrent-connection limit") == 1
    assert err.count("no response after") == 1


def test_mutation_503_fails_busy_without_retry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A single-shot mutation hitting the connection-limit 503 exits as busy.

    The rejection happens before any handler runs, so the mutation was not
    applied; the failure must say "try again shortly" (busy) rather than
    surface a bare HTTP 503, and must still not auto-retry (the retry
    decision stays with the caller, as for every non-idempotent mutation).
    """
    from inspect_ai._cli.ctl._config import _exec_limits
    from inspect_ai._cli.ctl._failure import _CtlFailure

    counter = _stub_httpx(monkeypatch, [(503, "Service Unavailable")])
    with pytest.raises(_CtlFailure) as exc_info:
        _exec_limits(
            "/tmp/x.sock",
            "t1",
            max_samples=None,
            max_sandboxes=None,
            max_connections=None,
            model=None,
            log_buffer=3,
            dry_run=False,
        )
    assert exc_info.value.exit_code == 1
    assert exc_info.value.kind == "busy"
    assert counter["patches"] == 1  # tried once, no retry
    err = capsys.readouterr().err
    assert "concurrent-connection limit" in err
    assert "try again shortly" in err


def test_fetch_summaries_busy_server_skipped_when_degradable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With raise_on_busy, a wedged process is skipped and live ones still list.

    The unscoped sample fan-out's summaries stage: one busy sibling process
    (on the degraded attempt budget) must not kill the whole listing.
    """
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_summaries
    from inspect_ai._cli.ctl._http import _DEGRADED_READ_ATTEMPTS

    _stub_httpx(
        monkeypatch,
        {
            "/tmp/7.sock": [httpx.ReadTimeout("slow")] * _DEGRADED_READ_ATTEMPTS,
            "/tmp/8.sock": [[{"task_id": "live"}]],
        },
    )
    fetched = _fetch_summaries([_disc(7), _disc(8)], raise_on_busy=True)
    assert [s["task_id"] for s in fetched.summaries] == ["live"]
    assert fetched.busy_pids == [7]
    err = capsys.readouterr().err
    assert "Skipping pid 7" in err
    assert "try again shortly" in err
    # the skip note teaches the escalation that works against a busy process
    assert "inspect ctl process anomalies 7" in err


def test_fetch_summaries_sole_server_rides_full_budget(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sole busy server gets the full budget — there is no fan-out to protect.

    A stall longer than the degraded budget still resolves in one invocation,
    keeping the full-budget payload reads behind it reachable.
    """
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_summaries
    from inspect_ai._cli.ctl._http import _DEGRADED_READ_ATTEMPTS

    stalls = _DEGRADED_READ_ATTEMPTS + 1
    _stub_httpx(
        monkeypatch,
        [httpx.ReadTimeout("slow")] * stalls + [[{"task_id": "live"}]],
    )
    fetched = _fetch_summaries([_disc(7)], raise_on_busy=True)
    assert [s["task_id"] for s in fetched.summaries] == ["live"]
    assert fetched.busy_pids == []
    assert "retrying" in capsys.readouterr().err


def test_fetch_summaries_exact_id_match_short_circuits_fan_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exact full-task_id match stops the fan-out at the server holding it."""
    from inspect_ai._cli.ctl._fetch import _fetch_summaries

    counter = _stub_httpx(monkeypatch, [[{"task_id": "aaa111"}]])
    fetched = _fetch_summaries(
        [_disc(7), _disc(8)], raise_on_busy=True, stop_on_task_id="aaa111"
    )
    assert [s["task_id"] for s in fetched.summaries] == ["aaa111"]
    assert counter["gets"] == 1  # pid 8 never contacted


def test_fetch_summaries_prefix_query_contacts_every_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prefix (non-exact) query never stops early — ambiguity needs all servers.

    It reads them one at a time all the same: any ``stop_on_task_id`` takes the
    serial branch, since whether a query is an exact id is only knowable from
    the rows. That costs a scoped read the concurrency an unscoped one gets.
    """
    from inspect_ai._cli.ctl._fetch import _fetch_summaries

    counter = _stub_httpx(
        monkeypatch, [[{"task_id": "aaa111"}], [{"task_id": "aaa222"}]]
    )
    fetched = _fetch_summaries(
        [_disc(7), _disc(8)], raise_on_busy=True, stop_on_task_id="aaa"
    )
    assert [s["task_id"] for s in fetched.summaries] == ["aaa111", "aaa222"]
    assert counter["gets"] == 2


def test_fetch_summaries_duplicate_id_resolves_to_newest_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The duplicate-id corner (old kept-alive attempt, newer retry) resolves newest.

    Only the newest server's payload is stubbed: contacting the older
    sibling would exhaust the sequence and fail loudly.
    """
    from inspect_ai._cli.ctl._fetch import _fetch_summaries

    counter = _stub_httpx(monkeypatch, [[{"task_id": "aaa111", "task": "t1"}]])
    fetched = _fetch_summaries(
        [_disc(8), _disc(7)], raise_on_busy=True, stop_on_task_id="aaa111"
    )
    assert counter["gets"] == 1
    resolved = _resolve_target_eval(fetched.summaries, "aaa111")
    assert resolved["pid"] == 8


def test_list_discovered_servers_sorts_newest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery lists servers newest-first — the exact-id short-circuit relies on it."""
    from inspect_ai._control import discovery

    entries = [
        {"pid": 1, "socket_path": "/tmp/1.sock", "started_at": 100.0},
        {"pid": 3, "socket_path": "/tmp/3.sock", "started_at": 300.0},
        {"pid": 2, "socket_path": "/tmp/2.sock", "started_at": 200.0},
    ]
    monkeypatch.setattr(discovery, "list_alive_discovery_entries", lambda d: entries)
    assert [s.pid for s in discovery.list_discovered_servers()] == [3, 2, 1]


def test_events_poll_with_full_task_id_skips_sibling_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sample events` with a full task_id never contacts sibling processes.

    Two servers discovered, match on the first: the whole invocation is
    exactly two requests (its /tasks + the events read) — a third would
    exhaust the stub sequence and fail loudly.
    """
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_disc(8), _disc(7)],
    )
    counter = _stub_httpx(
        monkeypatch,
        [
            [{"task_id": "aaa111", "task": "t1", "eval_id": "eval_a"}],
            {"events": [], "next": None, "done": True},
        ],
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert counter["gets"] == 2
    payload = json.loads(result.stdout)
    assert payload["task_id"] == "aaa111"


def test_sample_detail_read_retries_busy_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The authoritative detail read rides the narrated busy-retry policy."""
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_sample_detail

    counter = _stub_httpx(
        monkeypatch,
        [httpx.ReadTimeout("slow"), {"sample_id": "s1", "epoch": 1}],
    )
    detail = _fetch_sample_detail("/tmp/x.sock", "eval_a", "s1", 1)
    assert detail == {"sample_id": "s1", "epoch": 1}
    assert counter["gets"] == 2
    assert "retrying" in capsys.readouterr().err


def test_sample_events_read_retries_busy_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The authoritative events read rides the narrated busy-retry policy."""
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_sample_events

    counter = _stub_httpx(
        monkeypatch,
        [httpx.ReadTimeout("slow"), {"events": [], "next": None, "done": True}],
    )
    page = _fetch_sample_events(
        "/tmp/x.sock",
        "eval_a",
        "s1",
        1,
        cursor=None,
        tail=5,
        limit=None,
        types=None,
        content=False,
        full=False,
        since_time=None,
        until=None,
    )
    assert page == {"events": [], "next": None, "done": True}
    assert counter["gets"] == 2
    assert "retrying" in capsys.readouterr().err


async def test_get_with_retry_does_not_retry_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-timeout transport error (server gone) is not retried."""
    import httpx

    from inspect_ai._cli.ctl._http import _get_with_retry_async, _ServerUnreachable

    counter = _stub_httpx(monkeypatch, [httpx.ConnectError("refused")])
    with pytest.raises(_ServerUnreachable):
        await _get_with_retry_async("/tmp/x.sock", "/tasks", what="Reading tasks")
    assert counter["gets"] == 1  # tried once, no retry


def test_fetch_summaries_skips_gone_server_but_aggregates_live_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreachable server is skipped (with a visible warning); a live one is kept.

    Decorating each kept row with its pid/socket_path is preserved, and the
    skip is surfaced on stderr (naming the pid and the cause) rather than
    silently swallowed.
    """
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_summaries

    # server 7 refuses (gone); server 8 returns one task.
    _stub_httpx(
        monkeypatch,
        {
            "/tmp/7.sock": [httpx.ConnectError("refused")],
            "/tmp/8.sock": [[{"task_id": "live"}]],
        },
    )
    summaries = _fetch_summaries([_disc(7), _disc(8)]).summaries
    assert [s["task_id"] for s in summaries] == ["live"]
    assert summaries[0]["pid"] == 8
    assert summaries[0]["socket_path"] == "/tmp/8.sock"
    # the skipped server is surfaced, not swallowed
    err = capsys.readouterr().err
    assert "Skipping pid 7" in err


def test_fetch_summaries_unreachable_server_does_not_cancel_in_flight_siblings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One read failing mid-fan-out leaves its suspended siblings alone.

    The reason each read captures its own `_ServerUnreachable` instead of
    raising: raised, it would reach the task group and cancel every sibling
    still awaiting a response. Here pid 8's read is parked when pid 7's fails,
    so it is genuinely in the cancellation window — the schedule the
    warn-and-skip tests above never reach, because their stubs finish before a
    sibling starts.
    """
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_summaries
    from inspect_ai._cli.ctl._http import _ServerUnreachable

    state: dict[str, Any] = {}

    async def fake_get(socket_path: Any, path: str, **kwargs: Any) -> Any:
        if not state:
            state["released"] = anyio.Event()
        pid = int(Path(str(socket_path)).stem)
        if pid == 7:
            raise _ServerUnreachable() from httpx.ConnectError("refused")
        if pid == 8:
            await _await_sibling(state["released"], "the read for pid 8")
            return [{"task_id": "parked"}]
        state["released"].set()
        return [{"task_id": "late"}]

    monkeypatch.setattr("inspect_ai._cli.ctl._http._get_with_retry_async", fake_get)
    summaries = _fetch_summaries([_disc(7), _disc(8), _disc(9)]).summaries
    assert [s["task_id"] for s in summaries] == ["parked", "late"]
    assert "Skipping pid 7" in capsys.readouterr().err


def test_fetch_summaries_reads_servers_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unscoped fan-out issues its per-server reads together.

    Each fake read parks until the *next* server's read has completed, so the
    fetch only returns if they are all in flight at once, and they complete in
    the reverse of discovery order — which the rows must not inherit.
    """
    from inspect_ai._cli.ctl._fetch import _fetch_summaries

    pids = [7, 8, 9]
    state: dict[str, Any] = {}

    async def fake_get(socket_path: Any, path: str, **kwargs: Any) -> Any:
        if not state:
            # created up front, by whichever read runs first: a read parks on
            # its successor's event, which must therefore already exist
            state["done"] = [anyio.Event() for _ in pids]
        index = pids.index(int(Path(str(socket_path)).stem))
        if index + 1 < len(pids):
            await _await_sibling(
                state["done"][index + 1], f"the read for pid {pids[index]}"
            )
        state["done"][index].set()
        return [{"task_id": f"task{pids[index]}"}]

    monkeypatch.setattr("inspect_ai._cli.ctl._http._get_with_retry_async", fake_get)
    summaries = _fetch_summaries([_disc(pid) for pid in pids]).summaries
    assert [s["task_id"] for s in summaries] == ["task7", "task8", "task9"]
    assert [s["pid"] for s in summaries] == pids


def test_fetch_summaries_unresponsive_server_exits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that keeps timing out fails the command (not silently dropped)."""
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_summaries
    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS

    _stub_httpx(monkeypatch, [httpx.ReadTimeout("slow")] * _REQUEST_ATTEMPTS)
    with pytest.raises(click.exceptions.Exit):
        _fetch_summaries([_disc(7)])
    assert "gave up" in capsys.readouterr().err


def test_fetch_summaries_all_busy_narrates_once_per_invocation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every process wedged narrates per attempt and fails once — not per process.

    Both halves of the busy narration are per-invocation, because the reads
    are concurrent: they stall in lockstep and reach their deadline together,
    so per-target narration would answer a wedged eval set with a retry line
    per process per attempt and then a "gave up" block per process.
    """
    import httpx

    from inspect_ai._cli.ctl._fetch import _fetch_summaries
    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS

    _stub_httpx(
        monkeypatch,
        {
            f"/tmp/{pid}.sock": [httpx.ReadTimeout("slow")] * _REQUEST_ATTEMPTS
            for pid in (7, 8, 9)
        },
    )
    with pytest.raises(click.exceptions.Exit):
        _fetch_summaries([_disc(7), _disc(8), _disc(9)])
    err = capsys.readouterr().err
    assert err.count("the eval may be busy") == _REQUEST_ATTEMPTS
    assert "Reading tasks from 3 processes: no response" in err
    assert err.count("gave up") == 1
    # deterministic: the first busy server in discovery order, not whichever
    # task the scheduler happened to finish first
    assert "Reading tasks from pid 7: gave up" in err
    assert err.count("inspect ctl process anomalies") == 1
    assert "inspect ctl process anomalies 7" in err


# --- noun-group surface + agent output contract -----------------------------


class _DiscServer:
    """Discovery entry double (pid / socket_path / started_at / api_version).

    Defaults to the current `CONTROL_API_VERSION` — the hermetic tests model
    a current server unless a test explicitly exercises version skew (the
    strict floor, the provenance gate) by passing an older `api_version`.
    """

    def __init__(self, pid: int, api_version: int | None = None) -> None:
        from inspect_ai._control import CONTROL_API_VERSION

        self.pid = pid
        self.socket_path = f"/tmp/{pid}.sock"
        self.started_at = 100.0
        self.api_version = (
            api_version if api_version is not None else CONTROL_API_VERSION
        )


def _full_summary(
    task_id: str, task: str, *, pid: int = 7, status: str = "running"
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "task": task,
        "eval_id": f"eval_{task_id}",
        "socket_path": f"/tmp/{pid}.sock",
        "pid": pid,
        "status": status,
        "samples": {},
        "started_at": 100.0,
        "keep_alive": False,
    }


def _sample_row(sample_id: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "sample_id": sample_id,
        "epoch": 1,
        "status": "completed",
        "total_time": 1.0,
        "total_tokens": 5,
        "message_count": 1,
        "scores": {},
        "error": None,
        "retries": 0,
    }
    row.update(overrides)
    return row


def _patch_surface(
    monkeypatch: pytest.MonkeyPatch,
    summaries: list[dict[str, Any]],
    samples_by_eval: dict[str, list[dict[str, Any]]] | None = None,
    servers: list[Any] | None = None,
    busy_pids: list[int] | None = None,
) -> None:
    """Stub discovery + the HTTP reads so CLI commands run hermetically."""
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: servers if servers is not None else [_DiscServer(7)],
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_summaries",
        lambda s, **kwargs: _FetchedSummaries(summaries, busy_pids or []),
    )
    if samples_by_eval is not None:
        # Mirrors the real server: `sample_filter="errors"` returns only
        # errored/retried rows (the CLI keeps no client-side fallback).
        async def fake_fetch_samples(
            socket_path: Any,
            eval_id: str,
            active_since: float | None = None,
            *,
            sample_filter: str | None = None,
            **kwargs: Any,
        ) -> _SamplesPage:
            samples = samples_by_eval.get(eval_id, [])
            if sample_filter == "errors":
                samples = [s for s in samples if s["error"] or (s["retries"] or 0) > 0]
            return _SamplesPage(as_of=123.0, samples=samples)

        monkeypatch.setattr(
            "inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_fetch_samples
        )


def test_bare_task_noun_implies_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ctl task --json` (no verb) runs `list` — with the mirrored option."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    result = cli_runner().invoke(ctl_command, ["task", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "as_of" in payload
    assert payload["tasks"][0]["task_id"] == "aaa111"


def test_task_list_explicit_matches_bare(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    runner = cli_runner()
    bare = runner.invoke(ctl_command, ["task", "--json"]).output
    explicit = runner.invoke(ctl_command, ["task", "list", "--json"]).output
    assert json.loads(bare)["tasks"] == json.loads(explicit)["tasks"]


def test_task_list_human_footer_flags_errored_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["samples"] = {"total": 4, "completed": 4, "errored": 2}
    _patch_surface(monkeypatch, [summary])
    result = cli_runner().invoke(ctl_command, ["task", "list"])
    assert result.exit_code == 0, result.output
    assert "2 samples errored — see `inspect ctl sample errors`" in result.stdout


def test_task_list_json_carries_no_footer_hints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Errored rows must not grow hints in ``--json`` (the agent contract).

    The whole of stdout must parse as the envelope — a footer line
    anywhere would break that — and the counts the footer would restate
    are already in the rows.
    """
    summary = _full_summary("aaa111", "t1")
    summary["samples"] = {"total": 4, "completed": 4, "errored": 2}
    _patch_surface(monkeypatch, [summary])
    result = cli_runner().invoke(ctl_command, ["task", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["tasks"][0]["samples"]["errored"] == 2


def test_removed_flat_aliases_fail_as_unknown_commands() -> None:
    """The pre-reorg flat spellings are gone and must not creep back."""
    runner = cli_runner()
    for name in [
        "tasks",
        "samples",
        "errors",
        "events",
        "limits",
        "flush",
        "buffer",
        "keep",
        "release",
    ]:
        result = runner.invoke(ctl_command, [name])
        assert result.exit_code != 0, name
        assert f"No such command '{name}'" in result.stderr, name


def test_sample_selector_in_verb_slot_teaches() -> None:
    """The implied-list default never fires past a positional; the error teaches."""
    result = cli_runner().invoke(ctl_command, ["sample", "my-task"])
    assert result.exit_code != 0
    assert "sample list my-task" in result.stderr
    # ...and points the old `ctl sample TASK SID` invocation at `sample show`
    assert "sample show my-task" in result.stderr


def test_bare_sample_noun_empty_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ctl sample --json` with nothing running emits an empty envelope."""
    _patch_surface(monkeypatch, [], samples_by_eval={})
    result = cli_runner().invoke(ctl_command, ["sample", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["samples"] == []
    assert "as_of" in payload


def test_sample_list_unscoped_spans_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """No TASK = unfiltered across tasks; every row carries task identity."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
        samples_by_eval={
            "eval_aaa111": [_sample_row("s1")],
            "eval_bbb222": [_sample_row("s2")],
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["as_of"] == 123.0  # server-provided, not client-minted
    assert [(r["task_id"], r["sample_id"]) for r in payload["samples"]] == [
        ("aaa111", "s1"),
        ("bbb222", "s2"),
    ]


def test_sample_list_scoped_rows_still_carry_task_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """task_id is unconditional — present even when rows are from one task."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={"eval_aaa111": [_sample_row("s1")]},
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "aaa111", "--json"])
    payload = json.loads(result.stdout)
    assert payload["samples"][0]["task_id"] == "aaa111"
    assert payload["samples"][0]["task"] == "t1"


def test_sample_errors_unscoped_filters_across_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
        samples_by_eval={
            "eval_aaa111": [_sample_row("ok"), _sample_row("bad", error="boom")],
            "eval_bbb222": [_sample_row("retried", retries=2)],
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "errors", "--json"])
    payload = json.loads(result.stdout)
    assert [(r["task_id"], r["sample_id"]) for r in payload["samples"]] == [
        ("aaa111", "bad"),
        ("bbb222", "retried"),
    ]


def test_sample_errors_requests_server_side_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sample errors` asks the server to filter and trusts the result.

    The request carries `sample_filter="errors"` and the returned rows are
    displayed as-is — there is no client-side fallback filter.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    seen: dict[str, Any] = {}

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        *,
        sample_filter: str | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        seen["sample_filter"] = sample_filter
        return _SamplesPage(
            as_of=123.0,
            samples=[_sample_row("bad", error="boom")],
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)
    result = cli_runner().invoke(ctl_command, ["sample", "errors", "--json"])
    assert result.exit_code == 0, result.output
    assert seen["sample_filter"] == "errors"
    payload = json.loads(result.stdout)
    assert [r["sample_id"] for r in payload["samples"]] == ["bad"]


def test_sample_list_does_not_request_errors_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    seen: dict[str, Any] = {}

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        *,
        sample_filter: str | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        seen["sample_filter"] = sample_filter
        return _SamplesPage(as_of=123.0, samples=[_sample_row("s1")])

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert seen["sample_filter"] is None


def test_fetch_samples_sends_filter_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wire param is `filter=errors`, and only when requested."""
    from inspect_ai._cli.ctl._fetch import _fetch_samples

    seen: dict[str, Any] = {}

    async def fake_get(
        socket_path: Any, path: str, *, params: Any = None, **kwargs: Any
    ) -> Any:
        seen["params"] = params
        return {"as_of": 1.0, "samples": []}

    monkeypatch.setattr("inspect_ai._cli.ctl._http._get_with_retry_async", fake_get)
    _fetch_samples("/tmp/x.sock", "e1", sample_filter="errors")
    assert seen["params"] == {"filter": "errors"}
    _fetch_samples("/tmp/x.sock", "e1")
    assert seen["params"] == {}


def _capture_fetch_kwargs(
    monkeypatch: pytest.MonkeyPatch,
    page: _SamplesPage | None = None,
) -> list[dict[str, Any]]:
    """Stub the samples read, recording each call's cap/filter kwargs."""
    calls: list[dict[str, Any]] = []
    result = page if page is not None else _SamplesPage(as_of=123.0, samples=[])

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        calls.append(dict(kwargs))
        return result

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)
    return calls


def test_sample_list_forwards_cap_and_filter_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--limit` / `--status` ride the request; the default sends neither."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)

    cli_runner().invoke(
        ctl_command,
        ["sample", "list", "--limit", "5", "--status", "running,error", "--json"],
    )
    assert calls[-1]["limit"] == 5
    # the filter rides in its parsed (normalized) form, not the raw flag value
    assert calls[-1]["status"] == "error,running"
    assert calls[-1]["all_samples"] is False

    cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert calls[-1]["limit"] is None  # server default cap applies
    assert calls[-1]["all_samples"] is False


def test_sample_list_attempt_budget_splits_scoped_from_fan_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scoped read rides the full budget; the fan-out takes the degraded one.

    A scoped read fails the command when its eval stays busy, so it's worth
    waiting out; an unscoped one warn-and-skips, where one wedged eval must
    not hold up the rest.
    """
    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)

    cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert calls[-1]["attempts"] is None  # the degradable default

    cli_runner().invoke(ctl_command, ["sample", "list", "aaa111", "--json"])
    assert calls[-1]["attempts"] == _REQUEST_ATTEMPTS


def test_sample_list_all_requests_full_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--all", "--json"])
    assert result.exit_code == 0, result.output
    assert calls[-1]["all_samples"] is True


def test_sample_list_all_and_limit_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--all` and `--limit` contradict; error rather than pick silently."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)
    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "--all", "--limit", "5", "--json"]
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.stderr
    assert calls == []  # failed before any request


def test_sample_list_unknown_status_teaches_vocabulary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `--status` typo fails fast with the valid statuses, before any read."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)
    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "--status", "compleeted", "--json"]
    )
    assert result.exit_code != 0
    assert "compleeted" in result.stderr
    assert "pending" in result.stderr  # names the vocabulary
    assert calls == []


def test_sample_list_empty_status_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty `--status` member set errors rather than dropping every row."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)
    for empty in ("", ","):
        result = cli_runner().invoke(
            ctl_command, ["sample", "list", "--status", empty, "--json"]
        )
        assert result.exit_code != 0, empty
        assert "at least one status" in result.stderr
    assert calls == []


def test_sample_list_mirrored_cap_flags_on_bare_noun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ctl sample --limit N --status S` (no verb) behaves like `list`."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)
    result = cli_runner().invoke(
        ctl_command, ["sample", "--limit", "7", "--status", "running", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert calls[-1]["limit"] == 7
    assert calls[-1]["status"] == "running"


def test_sample_list_envelope_aggregates_counts_and_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `--json` envelope sums per-eval histograms and ORs `truncated`."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
    )
    pages = {
        "eval_aaa111": _SamplesPage(
            as_of=123.0,
            samples=[_sample_row("s1", status="running")],
            counts={"running": 1, "completed": 200},
            truncated=True,
        ),
        "eval_bbb222": _SamplesPage(
            as_of=124.0,
            samples=[_sample_row("s2")],
            counts={"completed": 1},
            truncated=False,
        ),
    }

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        return pages[eval_id]

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["truncated"] is True
    assert payload["counts"]["running"] == 1
    assert payload["counts"]["completed"] == 201
    assert payload["counts"]["error"] == 0  # stable keys, zero when empty
    assert len(payload["samples"]) == 2


def test_sample_list_counts_derived_for_older_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A histogram-less envelope (older server) derives counts from its rows.

    On such a server the rows are the full listing, so the derived histogram
    is accurate — and the envelope keeps its shape for agents either way.
    """
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="running"),
                _sample_row("s2"),
                _sample_row("s3", status="error", error="boom"),
            ]
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    payload = json.loads(result.stdout)
    assert payload["counts"]["running"] == 1
    assert payload["counts"]["completed"] == 1
    assert payload["counts"]["error"] == 1
    assert payload["truncated"] is False


def test_sample_list_filters_and_caps_for_older_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older server ignores `status`/`limit`; the CLI applies them itself.

    A histogram-less envelope signals a server that dropped the new query
    params and returned the full listing — presenting those rows under the
    requested flags would fake a filtered/capped read, so the filter and cap
    run client-side (with `truncated` derived from the cap) and the counts
    stay whole-listing.
    """
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="running"),
                _sample_row("s2"),
                _sample_row("s3"),
                _sample_row("s4", status="error", error="boom"),
            ]
        },
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "--status", "completed", "--json"]
    )
    payload = json.loads(result.stdout)
    assert [r["sample_id"] for r in payload["samples"]] == ["s2", "s3"]
    assert payload["counts"]["running"] == 1  # counts stay whole-listing
    assert payload["truncated"] is False

    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "--limit", "2", "--json"]
    )
    payload = json.loads(result.stdout)
    assert [r["sample_id"] for r in payload["samples"]] == ["s1", "s2"]
    assert payload["truncated"] is True

    result = cli_runner().invoke(ctl_command, ["sample", "list", "--all", "--json"])
    payload = json.loads(result.stdout)
    assert len(payload["samples"]) == 4
    assert payload["truncated"] is False


def test_sample_list_human_truncation_footer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A capped human listing says so — no silent truncation."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _capture_fetch_kwargs(
        monkeypatch,
        page=_SamplesPage(
            as_of=123.0,
            samples=[_sample_row("s1", status="running")],
            counts={"running": 1, "completed": 250},
            truncated=True,
        ),
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list"])
    assert result.exit_code == 0, result.output
    assert "showing 1 of 251 samples" in result.output
    assert "--all" in result.output
    assert "--status to filter" in result.output


def test_sample_list_truncation_footer_with_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The footer's totals honor an active filter.

    `counts` is the whole-task histogram, so a `--status`-narrowed footer
    must not claim `--all` would return the whole-task total — it reports
    the matching total from the histogram instead (and drops the redundant
    `--status` hint). A delta poll's matching total is unknowable
    client-side, so that footer claims no matching total at all.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _capture_fetch_kwargs(
        monkeypatch,
        page=_SamplesPage(
            as_of=123.0,
            samples=[_sample_row("s1", status="error", error="boom")],
            counts={"running": 3, "completed": 240, "error": 8},
            truncated=True,
        ),
    )

    result = cli_runner().invoke(ctl_command, ["sample", "list", "--status", "error"])
    assert result.exit_code == 0, result.output
    assert "showing 1 of 8 matching samples (251 total" in result.output
    assert "--all" in result.output
    assert "--status to filter" not in result.output

    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "--active-since", "99"]
    )
    assert result.exit_code == 0, result.output
    assert "showing first 1 matching sample (251 total" in result.output
    assert "--status to filter" in result.output


def test_sample_list_long_idle_points_at_process_anomalies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running sample idle in the tens of minutes teaches the escalation.

    The idle column shows the stall but not why (a single in-flight action
    emits no transcript event until it returns); the footer points at the
    trace read that shows the why, naming the hosting pid.
    """
    import time

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row(
                    "s1", status="running", last_activity_at=time.time() - 27 * 60
                )
            ]
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list"])
    assert result.exit_code == 0, result.output
    assert "idle 27:0" in result.output
    assert "`inspect ctl process anomalies 7`" in result.output


def test_sample_list_short_idle_no_pointer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An idle below the threshold is normal operation — no escalation noise."""
    import time

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="running", last_activity_at=time.time() - 120)
            ]
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list"])
    assert result.exit_code == 0, result.output
    assert "process anomalies" not in result.output


def test_sample_list_idle_pointer_omitted_on_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The escalation hint is human-only — no prose inside the envelope."""
    import time

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row(
                    "s1", status="running", last_activity_at=time.time() - 27 * 60
                )
            ]
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [r["sample_id"] for r in payload["samples"]] == ["s1"]
    assert "process anomalies" not in result.stdout


def test_sample_list_idle_pointer_spans_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stalls across several processes suggest the bare verb, which reads them all."""
    import time

    stale = time.time() - 30 * 60
    _patch_surface(
        monkeypatch,
        [
            _full_summary("aaa111", "t1", pid=7),
            _full_summary("bbb222", "t2", pid=9),
        ],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="running", last_activity_at=stale)
            ],
            "eval_bbb222": [
                _sample_row("s2", status="running", last_activity_at=stale)
            ],
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list"])
    assert result.exit_code == 0, result.output
    assert (
        "`inspect ctl process anomalies` shows each running process's" in result.output
    )


def test_sample_list_idle_pointer_duplicate_task_id_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task_id read from several processes degrades to the bare verb.

    The duplicate-id corner: an old kept-alive attempt shares its task_id
    with the newer process retrying it, and rows carry only the task_id —
    the footer must suggest the verb that reads every process rather than
    risk naming the attempt that has nothing in flight.
    """
    import time

    stale = time.time() - 30 * 60
    newer = _full_summary("aaa111", "t1", pid=9)
    newer["eval_id"] = "eval_new"
    older = _full_summary("aaa111", "t1", pid=7)
    older["eval_id"] = "eval_old"
    _patch_surface(
        monkeypatch,
        [newer, older],  # discovery is newest-first
        samples_by_eval={
            "eval_new": [_sample_row("s1", status="running", last_activity_at=stale)],
            "eval_old": [
                _sample_row("s1", status="error", error="boom", last_activity_at=stale)
            ],
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list"])
    assert result.exit_code == 0, result.output
    assert (
        "`inspect ctl process anomalies` shows each running process's" in result.output
    )


def test_sample_list_scoped_busy_points_at_process_anomalies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scoped busy failure names the verb that works against a busy pid.

    Stderr only: the --json envelope message stays hint-free (agents branch
    on `kind` and learn the verb from --help).
    """
    from inspect_ai._cli.ctl._http import _ServerBusy

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _patch_samples_unreachable_for(
        monkeypatch,
        "eval_aaa111",
        exc=_ServerBusy("no response after 8 attempts — the eval's event loop is busy"),
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "aaa111"])
    assert result.exit_code == 1
    assert "inspect ctl process anomalies 7" in result.stderr

    result = cli_runner().invoke(ctl_command, ["sample", "list", "aaa111", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert "anomalies" not in error["message"]
    assert "inspect ctl process anomalies 7" in result.stderr


def test_sample_list_empty_filtered_listing_says_no_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty filtered listing must not claim nothing started.

    `--status error` on a healthy eval returns zero rows while samples are
    running — "(no samples started yet)" would be a false claim, so the
    empty message reports the miss against the whole-task histogram. An
    empty `--active-since` delta likewise scopes its claim to the window.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _capture_fetch_kwargs(
        monkeypatch,
        page=_SamplesPage(
            as_of=123.0,
            samples=[],
            counts={"running": 3, "completed": 248, "error": 0},
            truncated=False,
        ),
    )

    result = cli_runner().invoke(ctl_command, ["sample", "list", "--status", "error"])
    assert result.exit_code == 0, result.output
    assert "(no matching samples: 0 of 251)" in result.output
    assert "no samples started yet" not in result.output

    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "--active-since", "99"]
    )
    assert result.exit_code == 0, result.output
    assert "(no samples active since the given timestamp)" in result.output
    assert "no samples started yet" not in result.output


def test_sample_errors_requests_full_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The triage view sees every row — the cap must not hide errors."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)
    result = cli_runner().invoke(ctl_command, ["sample", "errors", "--json"])
    assert result.exit_code == 0, result.output
    assert calls[-1]["all_samples"] is True


def test_sample_show_row_lookup_requests_full_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`show`'s supplemental row lookup must not lose its row to the cap."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    calls = _capture_fetch_kwargs(monkeypatch)
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_detail",
        lambda *a, **k: {"sample_id": "s1", "epoch": 1, "status": "completed"},
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "show", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert calls[-1]["all_samples"] is True


def _patch_samples_unreachable_for(
    monkeypatch: pytest.MonkeyPatch,
    gone_eval_id: str,
    exc: Exception | None = None,
) -> None:
    """Stub the samples read so one eval's read fails.

    ``exc`` is the error raised for that eval (default: a connection-refused
    ``_ServerUnreachable``; pass a ``_ServerBusy`` to simulate retry
    exhaustion).
    """
    import httpx

    from inspect_ai._cli.ctl._http import _ServerUnreachable

    if exc is None:
        exc = _ServerUnreachable()
        exc.__cause__ = httpx.ConnectError("refused")
    failure = exc

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        if eval_id == gone_eval_id:
            raise failure
        return _SamplesPage(as_of=123.0, samples=[_sample_row("s2")])

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)


def test_sample_list_unscoped_skips_unreachable_eval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fan-out spanning tasks warns-and-skips one gone eval, keeps the rest."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
    )
    _patch_samples_unreachable_for(monkeypatch, "eval_aaa111")
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [(r["task_id"], r["sample_id"]) for r in payload["samples"]] == [
        ("bbb222", "s2")
    ]
    # the skipped eval is surfaced on stderr, not swallowed
    assert "Skipping eval eval_aaa111" in result.stderr


def test_sample_list_unscoped_single_eval_unreachable_still_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unscoped tolerance keys on intent, not target count.

    With exactly one eval running, an unscoped read still warns-and-skips
    (exit 0, JSON envelope) when that eval exits between discovery and the
    read.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _patch_samples_unreachable_for(monkeypatch, "eval_aaa111")
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["samples"] == []
    assert "Skipping eval eval_aaa111" in result.stderr


def test_sample_list_human_skipped_target_says_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The human output makes no positive claim about samples it never read."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _patch_samples_unreachable_for(monkeypatch, "eval_aaa111")
    result = cli_runner().invoke(ctl_command, ["sample", "list"])
    assert result.exit_code == 0, result.output
    assert "(samples unavailable)" in result.output
    assert "no samples started yet" not in result.output
    assert "Skipping eval eval_aaa111" in result.stderr


def test_sample_errors_human_skipped_target_says_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sample errors` likewise avoids '(no errors or retries)' when unread."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _patch_samples_unreachable_for(monkeypatch, "eval_aaa111")
    result = cli_runner().invoke(ctl_command, ["sample", "errors"])
    assert result.exit_code == 0, result.output
    assert "(samples unavailable)" in result.output
    assert "no errors or retries" not in result.output
    assert "Skipping eval eval_aaa111" in result.stderr


def test_sample_errors_footer_points_at_content_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The human errors view notes withheld messages (rows with `error: None`)."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [_sample_row("bad", status="error", retries=1, error=None)]
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "errors"])
    assert result.exit_code == 0, result.output
    assert "error messages withheld — pass --content to include them" in result.output


def test_sample_errors_footer_response_keyed_on_old_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No "withheld" footer under error text a pre-v6 server returned anyway.

    The stubbed read ignores ``content`` and returns the row's error message
    — exactly what a pre-v6 server does with the unknown query param — so
    the footer must not caption the message printed right above it.
    """
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [_sample_row("bad", status="error", error="boom")]
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "errors"])
    assert result.exit_code == 0, result.output
    assert "boom" in result.output
    assert "withheld" not in result.output


def test_sample_list_scoped_unreachable_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single targeted read keeps the hard failure — nothing else to show."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
    )
    _patch_samples_unreachable_for(monkeypatch, "eval_aaa111")
    result = cli_runner().invoke(ctl_command, ["sample", "list", "aaa111", "--json"])
    assert result.exit_code == 1
    assert "Failed to read samples for eval eval_aaa111" in result.stderr


def test_sample_show_reports_detail_summary_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`show` reports the summary fields the detail read itself carries."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    detail = {
        "sample_id": "s1",
        "epoch": 1,
        "status": "error",
        "total_time": 1.0,
        "total_tokens": 42,
        "message_count": 3,
        "retries": 0,
        "error": {"message": "boom"},
        "error_retries": [],
        "scores": {},
    }
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_detail", lambda *a, **k: detail
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "show", "aaa111", "s1", "--json"]
    )
    payload = json.loads(result.stdout)
    assert payload["task_id"] == "aaa111"
    assert payload["total_tokens"] == 42
    assert payload["message_count"] == 3
    assert payload["error"] == {"message": "boom"}
    assert payload["status"] == "error"
    assert (payload["sample_id"], payload["epoch"]) == ("s1", 1)  # echoed


def test_sample_show_is_a_single_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """`show` never fetches the eval's sample listing.

    A current server's detail response carries the summary fields itself
    (message_count marks it), so the former O(dataset) supplemental listing
    read (and the torn view a retry between the two reads produced) is gone.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])

    def fail_fetch(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("sample show should not fetch the samples listing")

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples", fail_fetch)
    detail = {
        "sample_id": "s1",
        "epoch": 1,
        "status": "completed",
        "total_tokens": 7,
        "message_count": 2,
        "retries": 0,
        "error": None,
        "error_retries": [],
        "scores": {},
    }
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_detail", lambda *a, **k: detail
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "show", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["total_tokens"] == 7


def _old_server_detail() -> dict[str, Any]:
    """A detail response from a server that predates the summary fields.

    No ``message_count`` (or other summary) keys — the marker `show` uses
    to decide the listing fallback is needed.
    """
    return {
        "sample_id": "s1",
        "epoch": 1,
        "status": "error",
        "retries": 1,
        "error": {"message": "boom"},
        "error_retries": [],
        "scores": {},
    }


def test_sample_show_old_server_falls_back_to_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Against an old server, `show` folds in the sample's listing row.

    An old server's detail response has no summary fields at all; the CLI
    detects their absence and restores the two-read flow so timing / tokens
    / messages aren't silently dropped — with the detail's own fields still
    winning on overlap.
    """
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="completed", retries=0, total_tokens=42)
            ]
        },
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_detail",
        lambda *a, **k: _old_server_detail(),
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "show", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    # summary fields come from the listing row...
    assert payload["total_tokens"] == 42
    assert payload["message_count"] == 1
    # ...while the detail stays authoritative on overlap
    assert payload["status"] == "error"
    assert payload["retries"] == 1
    assert payload["error"] == {"message": "boom"}


@pytest.mark.parametrize("busy", [False, True], ids=["unreachable", "busy"])
def test_sample_show_old_server_fallback_unreachable_degrades(
    monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    """A failed fallback listing read degrades with a caveat, not an error.

    The detail already in hand answers the question; the old server exiting
    — or staying busy through the listing read's retries (_ServerBusy, which
    adds the "try again shortly" + anomalies-escalation hint — no earlier
    skip note has taught it on this path) — costs only the summary fields,
    surfaced on stderr, with stdout still valid JSON.
    """
    from inspect_ai._cli.ctl._http import _ServerBusy

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _patch_samples_unreachable_for(
        monkeypatch,
        "eval_aaa111",
        exc=_ServerBusy("no response after 2 attempts — the eval's event loop is busy")
        if busy
        else None,
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_detail",
        lambda *a, **k: _old_server_detail(),
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "show", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert "Could not read the samples listing" in result.stderr
    assert ("try again shortly" in result.stderr) == busy
    assert ("inspect ctl process anomalies 7" in result.stderr) == busy
    payload = json.loads(result.stdout)
    assert payload["error"] == {"message": "boom"}
    assert "message_count" not in payload


def test_sample_show_busy_detail_read_points_at_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The detail read's retry exhaustion scopes the escalation to the pid.

    The resolved target names the hosting process, so the pointer suggests
    reading that process's trace rather than scanning every running one.
    """
    import httpx

    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [httpx.ReadTimeout("slow")] * _REQUEST_ATTEMPTS)
    result = cli_runner().invoke(ctl_command, ["sample", "show", "aaa111", "s1"])
    assert result.exit_code == 1
    assert "gave up" in result.stderr
    assert "inspect ctl process anomalies 7" in result.stderr


def test_config_busy_read_points_at_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A directive's retry exhaustion scopes the escalation to the resolved pid.

    The `_DirectiveScope` commands (config here) resolve one target process,
    so the pointer names it rather than suggesting a scan of every process.
    """
    import httpx

    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [httpx.ReadTimeout("slow")] * _REQUEST_ATTEMPTS)
    result = cli_runner().invoke(ctl_command, ["config"])
    assert result.exit_code == 1
    assert "gave up" in result.stderr
    assert "inspect ctl process anomalies 7" in result.stderr


def _stub_limits(
    monkeypatch: pytest.MonkeyPatch,
    buffer: dict[str, Any] | None = None,
) -> None:
    """Stub the server config view for `ctl config` (minimal adjustable knobs)."""

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        # derive from the canonical knob table so a future knob can't be
        # missed here (which would misreport its sets as mutated=False)
        knobs = _KNOB_SCOPE.keys()
        # typed as the real envelope so shape drift fails mypy
        view: TaskConfigView = {
            "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
            "max_sandboxes": [],
            "adaptive": [],
            "buffer": buffer,
            "requested": None,
            "warnings": [],
            "dry_run": False,
        }
        return _ConfigResult(
            view=view,
            mutated=any(kwargs.get(k) is not None for k in knobs),
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)


def test_config_view_tolerates_missing_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A view of a task with no live buffer (reused log) warns — exit 0."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_limits(monkeypatch, buffer=None)
    result = cli_runner().invoke(ctl_command, ["config", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "log_buffer" not in payload["knobs"]
    assert any("log_buffer" in w for w in payload["warnings"])

    human = cli_runner().invoke(ctl_command, ["config"])
    assert human.exit_code == 0
    assert "! log_buffer/log_shared are not adjustable" in human.output


def test_config_set_buffer_knob_errors_when_no_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit --log-buffer with no live buffer errors.

    And when a limits knob was set alongside it, the error says that set
    still landed.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_limits(monkeypatch, buffer=None)
    result = cli_runner().invoke(ctl_command, ["config", "--log-buffer", "2"])
    assert result.exit_code == 1
    assert "has no sample buffer" in result.stderr
    assert "still applied" not in result.stderr  # no limits knob was set

    both = cli_runner().invoke(
        ctl_command, ["config", "--log-buffer", "2", "--max-samples", "5"]
    )
    assert both.exit_code == 1
    assert "still applied" in both.stderr


def test_config_set_buffer_error_does_not_claim_unapplied_knobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A limits knob the server rejected is not claimed as 'still applied'.

    And the server's not-adjustable warnings are surfaced on the error path
    rather than swallowed by the exit.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._config._exec_limits",
        lambda *a, **k: _ConfigResult(
            view={
                "max_samples": {"adjustable": False, "tracks_adaptive": True},
                "max_sandboxes": [],
                "adaptive": [],
                "buffer": None,
                "requested": {"max_samples": 5, "log_buffer": 2},
                "warnings": [
                    "max_samples is not adjustable for this task (it uses adaptive "
                    "connection concurrency, or ran no samples in this process).",
                    "log_buffer/log_shared are not adjustable for this task (no "
                    "live sample buffer — e.g. a reused log, or a superseded "
                    "retry attempt).",
                ],
                "dry_run": False,
            },
            mutated=True,
        ),
    )
    result = cli_runner().invoke(
        ctl_command, ["config", "--log-buffer", "2", "--max-samples", "5"]
    )
    assert result.exit_code == 1
    assert "has no sample buffer" in result.stderr
    assert "still applied" not in result.stderr
    assert "! max_samples is not adjustable" in result.stderr
    # the buffer warning restates the headline error and is not repeated
    assert "! log_buffer" not in result.stderr


def test_config_buffer_error_max_connections_applied_only_when_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--max-connections is claimed applied unless an older server rejected it.

    A current server stores a retune with no matching controller; an older
    one rejects it, warning that nothing is adjustable or (with ``--model``)
    that no controller matches.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    mismatch = (
        "no adaptive connection controller matches model 'claude' "
        "(active: openai/gpt-4)."
    )
    stored = (
        "max_connections is stored; it applies to adaptive controllers "
        "created later (no adaptive controller matches now)."
    )

    def stub_warning(*warnings: str) -> None:
        monkeypatch.setattr(
            "inspect_ai._cli.ctl._config._exec_limits",
            lambda *a, **k: _ConfigResult(
                view={
                    "max_samples": {"adjustable": False, "tracks_adaptive": False},
                    "max_sandboxes": [],
                    "adaptive": [],
                    "buffer": None,
                    "requested": {"max_connections": 5, "log_buffer": 2},
                    "warnings": list(warnings),
                    "dry_run": False,
                },
                mutated=True,
            ),
        )

    args = ["config", "--log-buffer", "2", "--max-connections", "5"]
    stub_warning(
        "max_connections is not adjustable (this process isn't using "
        "adaptive connections)."
    )
    result = cli_runner().invoke(ctl_command, args)
    assert result.exit_code == 1
    assert "still applied" not in result.stderr

    stub_warning(stored)
    result = cli_runner().invoke(ctl_command, args)
    assert result.exit_code == 1
    assert "(--max-connections) were still applied" in result.stderr

    model_args = [*args, "--model", "claude"]
    stub_warning(mismatch)  # older server, live controllers, none matching
    result = cli_runner().invoke(ctl_command, model_args)
    assert result.exit_code == 1
    assert "still applied" not in result.stderr

    stub_warning(mismatch, stored)  # current server stores it
    result = cli_runner().invoke(ctl_command, model_args)
    assert result.exit_code == 1
    assert "(--max-connections) were still applied" in result.stderr


def test_config_buffer_error_static_clear_not_claimed_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 'clear' the server only warned about is not claimed as applied.

    A static-limiter task reports max_samples adjustable, but a 'clear'
    against it warns without applying (nothing is pinned) — the no-live-buffer
    error's "still applied" tail must not name it. A clear against an
    adaptive (tracks_adaptive) view did land, and is named.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])

    def stub_view(max_samples_view: Any, warnings: list[str]) -> None:
        monkeypatch.setattr(
            "inspect_ai._cli.ctl._config._exec_limits",
            lambda *a, **k: _ConfigResult(
                view={
                    "max_samples": max_samples_view,
                    "max_sandboxes": [],
                    "adaptive": [],
                    "buffer": None,
                    "requested": {"max_samples": "clear", "log_buffer": 2},
                    "warnings": warnings,
                    "dry_run": False,
                },
                mutated=True,
            ),
        )

    stub_view(
        {"limit": 20, "in_use": 0, "adjustable": True},
        [
            "max_samples is a fixed setpoint for this task (pass an integer "
            "to change it; 'clear' only unpins a task using adaptive "
            "connections)."
        ],
    )
    result = cli_runner().invoke(
        ctl_command, ["config", "--log-buffer", "2", "--max-samples", "clear"]
    )
    assert result.exit_code == 1
    assert "has no sample buffer" in result.stderr
    assert "still applied" not in result.stderr
    assert "! max_samples is a fixed setpoint" in result.stderr

    stub_view(
        {
            "limit": 15,
            "in_use": 0,
            "adjustable": True,
            "tracks_adaptive": True,
            "override": None,
        },
        [],
    )
    result = cli_runner().invoke(
        ctl_command, ["config", "--log-buffer", "2", "--max-samples", "clear"]
    )
    assert result.exit_code == 1
    assert "(--max-samples) were still applied" in result.stderr


def test_config_key_retune_sent_and_rendered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `--key` retune is sent as the `(name, limit)` pair and rendered."""
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    sent: dict[str, Any] = {}

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        sent.update(kwargs)
        return _ConfigResult(
            view={
                "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                "max_sandboxes": [],
                "adaptive": [],
                "concurrency": [
                    {"name": "my_api", "limit": 2, "in_use": 0, "adjustable": True}
                ],
                "buffer": {"log_buffer": 10, "pending": 0, "log_shared": None},
                "requested": {"concurrency:my_api": 2},
                "warnings": [],
                "dry_run": False,
            },
            mutated=True,
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)
    result = cli_runner().invoke(
        ctl_command, ["config", "--key", "my_api", "2", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert sent["key"] == ("my_api", 2)
    payload = json.loads(result.stdout)
    assert payload["applied"] is True
    assert payload["knobs"]["concurrency"]["keys"][0]["name"] == "my_api"


def test_config_task_knob_with_only_orphan_task_says_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A just-starting attempt (no task id yet) gets retry guidance.

    Not the impossible 'pass a task id to choose one' over a table whose id
    cell is blank.
    """
    _patch_surface(monkeypatch, [_full_summary("", "t1", status="running")])
    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "3"])
    assert result.exit_code == 1
    assert "hasn't finished registering yet" in result.stderr
    assert "retry in a moment" in result.stderr
    assert "pass a task id" not in result.stderr


def test_config_task_knob_with_only_pre_task_id_logs_says_unaddressable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("", "t1", status="completed")])
    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "3"])
    assert result.exit_code == 1
    assert "predate task ids" in result.stderr
    assert "pass a task id" not in result.stderr


def test_config_help_scope_tags_derive_from_knob_table() -> None:
    """Every knob's --help entry carries the scope from _KNOB_SCOPE.

    The help tags, the JSON "scope" fields, and the human render labels all
    derive from that one table; this pins the help side (the JSON side is
    pinned by test_compose_config_labels_every_knob_with_scope).
    """
    out = cli_runner().invoke(ctl_command, ["config", "--help"]).output
    options = out[out.index("Options:") :]  # the docstring also names flags
    for knob, scope in _KNOB_SCOPE.items():
        flag = "--" + knob.replace("_", "-")
        start = options.index(flag)
        assert f"[{scope}]" in options[start : start + 120], knob


def test_client_gate_versions_do_not_outrun_version_constant() -> None:
    """The client-side gates' min-versions must not exceed the constant.

    A `_PROVENANCE_SINCE` of N+1 while `CONTROL_API_VERSION` is still N would
    make the CLI silently drop the defaulted author against every server —
    including current ones; a too-high `_STRICT_SINCE` would refuse every
    knob mutation the same way.
    """
    from inspect_ai._cli.ctl._knobs import _PROVENANCE_SINCE, _STRICT_SINCE
    from inspect_ai._control import CONTROL_API_VERSION

    assert _STRICT_SINCE <= CONTROL_API_VERSION
    assert _PROVENANCE_SINCE <= CONTROL_API_VERSION


def test_mutation_envelope_help_sketches_actual_keys() -> None:
    """The shared --help sketch names exactly `_mutation_envelope`'s keys.

    Every mutation verb's --json help shows `_MUTATION_ENVELOPE_HELP` so a
    scripted consumer can orient the first parse from --help alone; this
    pins the sketch to the envelope builder so the two can't drift.
    """
    from inspect_ai._cli.ctl._group import _MUTATION_ENVELOPE_HELP
    from inspect_ai._cli.ctl._mutate import _mutation_envelope

    envelope = _mutation_envelope(
        {"task_id": "aaa111"}, {"ok": True, "changed": True}, dry_run=False
    )
    assert "{" + ", ".join(envelope.keys()) + "}" in _MUTATION_ENVELOPE_HELP


def test_config_help_sketches_compose_config_keys() -> None:
    """`config --help`'s --json sketch names exactly `_compose_config`'s keys."""
    from inspect_ai._cli.ctl._config import _compose_config, config_command
    from inspect_ai._cli.ctl._mutate import _DirectiveScope

    scope = _DirectiveScope(
        socket_path="sock", pid=1, task_id=None, task=None, header="", siblings=0
    )
    empty_view: ProcessConfigView = {
        "dry_run": False,
        "max_sandboxes": [],
        "adaptive": [],
        "requested": None,
        "warnings": [],
    }
    view = _compose_config(scope, empty_view, dry_run=False, set_values=False, notes=[])
    option = next(
        p
        for p in config_command.params
        if isinstance(p, click.Option) and p.name == "as_json"
    )
    assert "{" + ", ".join(view.keys()) + "}" in (option.help or "")


def test_every_json_option_help_sketches_payload_keys() -> None:
    """Every visible ctl command's --json help sketches the payload shape.

    The agent output contract: a scripted consumer should learn each
    command's --json top-level keys from --help, not by parsing a payload
    and failing. A brace in the help is the sketch's marker.
    """

    def visible_commands(
        group: click.Group, prefix: str = ""
    ) -> Iterator[tuple[str, click.Command]]:
        for name, cmd in group.commands.items():
            if cmd.hidden:
                continue
            yield f"{prefix}{name}", cmd
            if isinstance(cmd, click.Group):
                yield from visible_commands(cmd, f"{prefix}{name} ")

    for path, cmd in visible_commands(ctl_command):
        json_options = [
            p for p in cmd.params if isinstance(p, click.Option) and p.name == "as_json"
        ]
        if isinstance(cmd, click.Group) and (
            "list" not in cmd.commands
            or any(
                isinstance(p, click.Argument) and p.required
                for p in cmd.commands["list"].params
            )
        ):
            # a group without a bare-noun list default (e.g. `model`, or
            # `sample agent`, whose list needs a sample) carries no mirrored
            # --json of its own; groups with one must mirror it
            continue
        assert json_options, f"`{path}` has no --json option"
        help_text = json_options[0].help or ""
        assert help_text.startswith("Output as JSON ("), path
        assert "{" in help_text, f"`{path}` --json help has no payload sketch"


def _json_help_sketch_keys(*path: str) -> list[str]:
    """The key list inside a command's --json help `{...}` payload sketch."""
    cmd: click.Command = ctl_command
    for name in path:
        assert isinstance(cmd, click.Group)
        cmd = cmd.commands[name]
    option = next(
        p for p in cmd.params if isinstance(p, click.Option) and p.name == "as_json"
    )
    match = re.search(r"\{([^}]*)\}", option.help or "")
    assert match is not None, f"`{' '.join(path)}` --json help has no payload sketch"
    return [key.strip() for key in match.group(1).split(",")]


def _assert_payload_matches_sketch(payload: dict[str, Any], *path: str) -> None:
    """Assert a --json payload's top-level keys match the command's help sketch.

    An exact ordered match, except when the sketch elides keys with `...` (a
    flat object whose middle rides on the server response): there the keys
    before the `...` must lead the payload in order, and every other sketched
    key must be present (their order isn't guaranteed — a key the server's
    row already carries keeps the row's position on dict merge).
    """
    sketch = _json_help_sketch_keys(*path)
    actual = list(payload.keys())
    label = " ".join(path)
    if "..." in sketch:
        cut = sketch.index("...")
        assert actual[:cut] == sketch[:cut], (
            f"`{label}` payload does not lead with the sketched keys: "
            f"{actual} vs sketch {sketch}"
        )
        missing = set(sketch[cut + 1 :]) - set(actual)
        assert not missing, f"`{label}` payload is missing sketched keys {missing}"
    else:
        assert actual == sketch, (
            f"`{label}` payload keys {actual} != help sketch {sketch}"
        )


def test_task_list_json_payload_matches_help_sketch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    result = cli_runner().invoke(ctl_command, ["task", "list", "--json"])
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "task", "list")


def test_sample_listing_json_payload_matches_help_sketch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sample list` and `sample errors` share the listing envelope sketch."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        samples_by_eval={
            "eval_aaa111": [_sample_row("s1"), _sample_row("bad", error="boom")]
        },
    )
    runner = cli_runner()
    for verb in ("list", "errors"):
        result = runner.invoke(ctl_command, ["sample", verb, "--json"])
        assert result.exit_code == 0, result.output
        _assert_payload_matches_sketch(json.loads(result.stdout), "sample", verb)


def test_sample_show_json_payload_matches_help_sketch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flat show object leads with the sketch's identity keys.

    The payload's middle is the server's detail response (elided as `...` in
    the sketch); the stubbed detail mirrors the terminal-path response shape
    (``message_count`` included, so no fallback listing fetch fires — the
    detail's own keys are pinned by the server-side tests).
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    detail = {
        "sample_id": "s1",
        "epoch": 1,
        "status": "completed",
        "total_time": 1.0,
        "total_tokens": 5,
        "message_count": 1,
        "retries": 0,
        "error": None,
        "error_retries": [],
        "scores": {},
    }
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_detail", lambda *a, **k: dict(detail)
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "show", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "sample", "show")


def test_sample_events_json_payload_matches_help_sketch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both the served page and the no-evals empty page keep the sketched shape."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_events",
        lambda *a, **k: {"events": [], "next": None, "done": True},
    )
    runner = cli_runner()
    result = runner.invoke(ctl_command, ["sample", "events", "aaa111", "s1", "--json"])
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "sample", "events")

    _patch_surface(monkeypatch, [])
    result = runner.invoke(ctl_command, ["sample", "events", "aaa111", "s1", "--json"])
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "sample", "events")


def test_sample_messages_json_payload_matches_help_sketch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both the served page and the no-evals empty page keep the sketched shape."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_messages",
        lambda *a, **k: {"as_of": 1.0, "status": "running", "count": 0, "messages": []},
    )
    runner = cli_runner()
    result = runner.invoke(
        ctl_command, ["sample", "messages", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "sample", "messages")

    _patch_surface(monkeypatch, [])
    result = runner.invoke(
        ctl_command, ["sample", "messages", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "sample", "messages")


def test_sample_store_json_payload_matches_help_sketch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both the served page and the no-evals empty page keep the sketched shape."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_store",
        lambda *a, **k: {"as_of": 1.0, "status": "running", "count": 0, "store": {}},
    )
    runner = cli_runner()
    result = runner.invoke(ctl_command, ["sample", "store", "aaa111", "s1", "--json"])
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "sample", "store")

    _patch_surface(monkeypatch, [])
    result = runner.invoke(ctl_command, ["sample", "store", "aaa111", "s1", "--json"])
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "sample", "store")


def test_process_list_json_payload_matches_help_sketch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    result = cli_runner().invoke(ctl_command, ["process", "list", "--json"])
    assert result.exit_code == 0, result.output
    _assert_payload_matches_sketch(json.loads(result.stdout), "process", "list")


def test_config_provenance_sent_with_mutations_on_current_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config mutation carries a defaulted author (and any --reason).

    The author is resolved client-side (git identity / OS user); a pure read
    sends no provenance (there is nothing to record).
    """
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    sent: dict[str, Any] = {}

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        sent.clear()
        sent.update(kwargs)
        return _ConfigResult(
            view={
                "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                "max_sandboxes": [],
                "adaptive": [],
                "buffer": None,
                "requested": {"max_samples": 3},
                "warnings": [],
                "dry_run": False,
            },
            mutated=True,
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)

    result = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--reason", "ramp up"]
    )
    assert result.exit_code == 0, result.output
    assert isinstance(sent["author"], str) and sent["author"]
    assert sent["reason"] == "ramp up"

    # an explicit --author wins over the default
    result = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--author", "alice"]
    )
    assert result.exit_code == 0, result.output
    assert sent["author"] == "alice"
    assert sent["reason"] is None

    # a pure read resolves no provenance
    result = cli_runner().invoke(ctl_command, ["config"])
    assert result.exit_code == 0, result.output
    assert sent["author"] is None
    assert sent["reason"] is None


def test_config_provenance_gated_on_older_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provenance params gate on the server version (see _PROVENANCE_SINCE).

    An older strict server 400s the whole mutation on the unknown params, so
    an explicit --author/--reason hard-errors before sending, while the
    *defaulted* author (which the user never typed) is silently dropped and
    the mutation proceeds without it.
    """
    from inspect_ai._cli.ctl._knobs import _PROVENANCE_SINCE

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=_PROVENANCE_SINCE - 1)],
    )
    sent: dict[str, Any] = {}

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        sent.clear()
        sent.update(kwargs)
        return _ConfigResult(
            view={
                "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                "max_sandboxes": [],
                "adaptive": [],
                "buffer": None,
                "requested": {"max_samples": 3},
                "warnings": [],
                "dry_run": False,
            },
            mutated=True,
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)

    result = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--reason", "why"]
    )
    assert result.exit_code == 1
    assert "--reason not supported" in result.stderr
    assert "pid 7 is running an older inspect" in result.stderr
    assert not sent  # the mutation was never sent

    result = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--author", "alice"]
    )
    assert result.exit_code == 1
    assert "--author not supported" in result.stderr

    # the defaulted author is dropped rather than failing the retune
    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "3"])
    assert result.exit_code == 0, result.output
    assert sent["author"] is None
    assert sent["reason"] is None


def test_config_provenance_requires_set_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit --author/--reason on a pure read hard-errors pre-send.

    A read records nothing, so the provenance would be silently dropped —
    e.g. a user who types `--reason` but forgets the knob. Erroring (like
    --log-buffer with nothing to apply to) makes the mistake visible.
    """
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    sent: dict[str, Any] = {}

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        sent.clear()
        sent.update(kwargs)
        return _ConfigResult(
            view={
                "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                "max_sandboxes": [],
                "adaptive": [],
                "buffer": None,
                "requested": {},
                "warnings": [],
                "dry_run": False,
            },
            mutated=False,
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)

    result = cli_runner().invoke(
        ctl_command, ["config", "--reason", "provider incident"]
    )
    assert result.exit_code == 1
    assert "--reason" in result.stderr
    assert "no set option" in result.stderr
    assert not sent  # the read was never sent

    result = cli_runner().invoke(
        ctl_command, ["config", "--author", "alice", "--reason", "why"]
    )
    assert result.exit_code == 1
    assert "--author / --reason" in result.stderr
    assert not sent


def test_config_provenance_rides_key_only_retune(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key-only retune is a recorded mutation and carries provenance.

    `--key` changes are recorded in the eval log like any other knob
    (as `config="concurrency"` changes), so an explicit --reason goes
    through and a defaulted author is resolved client-side.
    """
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    sent: dict[str, Any] = {}

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        sent.update(kwargs)
        return _ConfigResult(
            view={
                "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                "max_sandboxes": [],
                "adaptive": [],
                "concurrency": [
                    {"name": "my_api", "limit": 2, "in_use": 0, "adjustable": True}
                ],
                "buffer": None,
                "requested": {"concurrency:my_api": 2},
                "warnings": [],
                "dry_run": False,
            },
            mutated=True,
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)

    result = cli_runner().invoke(
        ctl_command,
        ["config", "--key", "my_api", "2", "--reason", "provider incident"],
    )
    assert result.exit_code == 0, result.output
    assert sent["key"] == ("my_api", 2)
    assert sent["reason"] == "provider incident"
    assert isinstance(sent["author"], str) and sent["author"]


def test_config_knobs_floored_on_pre_strict_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Knob mutations gate only on the strict floor, never per knob.

    The per-knob pre-flight version gate (`_KNOB_SINCE`) was retired with
    issue #67: a strict process (`_control/strict.py`, version >=
    `_STRICT_SINCE`) rejects a knob it doesn't know with a 400 — atomically,
    before anything is applied — and the CLI surfaces that error. A
    pre-strict process would instead silently partial-apply, so any knob
    mutation against one is refused outright before the PATCH is sent (dry
    runs included — a dry-run PATCH on a tolerant server reports a
    success-shaped view that omits the unknown knobs). Pins both sides of
    the floor: refusal below `_STRICT_SINCE` (even a knob a tolerant server
    could honor — the floor is deliberately tableless), the PATCH at exactly
    `_STRICT_SINCE`.
    """
    from inspect_ai._cli.ctl._knobs import _STRICT_SINCE

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=_STRICT_SINCE - 1)],
    )

    def _no_patch(*args: Any, **kwargs: Any) -> _ConfigResult:
        raise AssertionError("the mutation must not be sent")

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", _no_patch)

    # max_samples predates version reporting — a tolerant server would honor
    # it — but the tableless floor refuses the mutation anyway
    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "3"])
    assert result.exit_code == 1
    assert "--max-samples" in result.stderr
    assert "pid 7 is running an older inspect" in result.stderr
    assert "No changes were applied" in result.stderr

    dry = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--dry-run"]
    )
    assert dry.exit_code == 1
    assert "--max-samples" in dry.stderr

    # process-scoped knobs (no task selector) hit the same floor
    result = cli_runner().invoke(ctl_command, ["config", "--max-subprocesses", "2"])
    assert result.exit_code == 1
    assert "--max-subprocesses" in result.stderr

    # a process with no advertised version (pre-version-reporting discovery
    # file) is version 0 — refused
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=0)],
    )
    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "3"])
    assert result.exit_code == 1

    # at exactly the floor the PATCH goes through — the server is strict, so
    # unknown-knob skew is its job from here on
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=_STRICT_SINCE)],
    )
    _stub_limits(
        monkeypatch, buffer={"log_buffer": 10, "pending": 0, "log_shared": None}
    )
    result = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["applied"] is True

    result = cli_runner().invoke(
        ctl_command, ["config", "--max-subprocesses", "2", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["applied"] is True


def test_config_retry_overrides_accept_clear_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`clear` parses as a knob value (a mutation) and bad spellings fail early."""
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    _stub_limits(
        monkeypatch, buffer={"log_buffer": 10, "pending": 0, "log_shared": None}
    )
    result = cli_runner().invoke(
        ctl_command, ["config", "--max-retries", "clear", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["applied"] is True

    # neither an integer nor 'clear' → click usage error, no request made
    result = cli_runner().invoke(ctl_command, ["config", "--max-retries", "unset"])
    assert result.exit_code == 2
    assert "is not an integer or 'clear'" in result.stderr

    result = cli_runner().invoke(ctl_command, ["config", "--timeout=-5"])
    assert result.exit_code == 2
    assert "negative" in result.stderr
    # override knobs: 'clear' really does restore launch config
    assert "restore launch config" in result.stderr

    # over the shared value bound -> click usage error, no request made
    from inspect_ai.model._generate_overrides import MAX_GENERATE_CONFIG_OVERRIDE

    result = cli_runner().invoke(
        ctl_command,
        ["config", "--attempt-timeout", str(MAX_GENERATE_CONFIG_OVERRIDE + 1)],
    )
    assert result.exit_code == 2
    assert "maximum override value" in result.stderr


def test_config_max_samples_accepts_clear_and_rejects_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--max-samples is int-or-'clear' with a min of 1 and no upper bound."""
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    _stub_limits(
        monkeypatch, buffer={"log_buffer": 10, "pending": 0, "log_shared": None}
    )
    # 'clear' parses and is a mutation (the adaptive unpin)
    result = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "clear", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["applied"] is True

    # 0 keeps failing client-side, as the IntRange(min=1) it replaced did
    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "0"])
    assert result.exit_code == 2
    assert "less than 1" in result.stderr

    result = cli_runner().invoke(ctl_command, ["config", "--max-samples=-5"])
    assert result.exit_code == 2
    assert "negative" in result.stderr
    # not the override knobs' "restore launch config": for this knob 'clear'
    # only unpins an adaptive task (a static task rejects it outright)
    assert "resume adaptive tracking" in result.stderr

    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "lots"])
    assert result.exit_code == 2
    assert "is not an integer or 'clear'" in result.stderr

    # no upper bound: the override knobs' shared ceiling does not apply
    from inspect_ai.model._generate_overrides import MAX_GENERATE_CONFIG_OVERRIDE

    result = cli_runner().invoke(
        ctl_command,
        ["config", "--max-samples", str(MAX_GENERATE_CONFIG_OVERRIDE + 1), "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["applied"] is True


def test_config_max_tasks_wiring_and_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--max-tasks` sends the value (or `clear`) and enforces the CLI floor of 1."""
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    sent: dict[str, Any] = {}

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        sent.update(kwargs)
        return _ConfigResult(
            view={
                "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                "max_tasks": {
                    "limit": 25,
                    "launch": 10,
                    "override": 25,
                    "in_flight": 10,
                    "pending": 30,
                    "adjustable": True,
                },
                "max_sandboxes": [],
                "adaptive": [],
                "buffer": {"log_buffer": 10, "pending": 0, "log_shared": None},
                "requested": {"max_tasks": 25},
                "warnings": [],
                "dry_run": False,
            },
            mutated=True,
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)
    result = cli_runner().invoke(ctl_command, ["config", "--max-tasks", "25", "--json"])
    assert result.exit_code == 0, result.output
    assert sent["max_tasks"] == 25
    payload = json.loads(result.stdout)
    assert payload["applied"] is True
    assert payload["knobs"]["max_tasks"] == {
        "scope": "process",
        "limit": 25,
        "launch": 10,
        "override": 25,
        "in_flight": 10,
        "pending": 30,
        "adjustable": True,
    }

    # the human rendering carries the counters and the launch value
    human = cli_runner().invoke(
        ctl_command, ["config", "--max-tasks", "25", "--no-terse"]
    )
    assert human.exit_code == 0, human.output
    assert "max tasks [process]" in human.output
    assert "25 (10 in flight, 30 pending) (override; launch: 10)" in human.output

    result = cli_runner().invoke(
        ctl_command, ["config", "--max-tasks", "clear", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert sent["max_tasks"] == "clear"

    # 0 is a disguised pause — rejected client-side (`process pause` is the
    # real spelling), like the server's floor
    result = cli_runner().invoke(ctl_command, ["config", "--max-tasks", "0"])
    assert result.exit_code == 2
    assert "less than 1" in result.stderr

    result = cli_runner().invoke(ctl_command, ["config", "--max-tasks", "soon"])
    assert result.exit_code == 2
    assert "is not an integer or 'clear'" in result.stderr


def test_config_max_tasks_renders_no_dispatcher_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no live dispatcher the human view says the set still applies later."""
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )

    def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
        return _ConfigResult(
            view={
                "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                "max_tasks": {
                    "limit": 25,
                    "launch": None,
                    "override": 25,
                    "in_flight": None,
                    "pending": None,
                    "adjustable": True,
                },
                "max_sandboxes": [],
                "adaptive": [],
                "buffer": {"log_buffer": 10, "pending": 0, "log_shared": None},
                "requested": {"max_tasks": 25},
                "warnings": [],
                "dry_run": False,
            },
            mutated=True,
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", fake_limits)
    human = cli_runner().invoke(
        ctl_command, ["config", "--max-tasks", "25", "--no-terse"]
    )
    assert human.exit_code == 0, human.output
    assert "25 (override)" in human.output
    assert "no task dispatcher is live" in human.output
    assert "applies to task dispatch later in this run" in human.output


def test_config_max_tasks_dry_run_clear_arrow_tracks_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry-run `clear` renders an arrow only when an override is in effect."""
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )

    def make_fake_limits(override: int | None) -> Any:
        def fake_limits(*args: Any, **kwargs: Any) -> _ConfigResult:
            return _ConfigResult(
                view={
                    "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
                    "max_tasks": {
                        "limit": override if override is not None else 10,
                        "launch": 10,
                        "override": override,
                        "in_flight": 4,
                        "pending": 6,
                        "adjustable": True,
                    },
                    "max_sandboxes": [],
                    "adaptive": [],
                    "buffer": {"log_buffer": 10, "pending": 0, "log_shared": None},
                    "requested": {"max_tasks": "clear"},
                    "warnings": [],
                    "dry_run": True,
                },
                mutated=True,
            )

        return fake_limits

    # no override in effect: `clear` is a no-op, so no arrow (matches the
    # retry knobs' rendering of the same case)
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._config._exec_limits", make_fake_limits(None)
    )
    human = cli_runner().invoke(
        ctl_command, ["config", "--max-tasks", "clear", "--dry-run", "--no-terse"]
    )
    assert human.exit_code == 0, human.output
    assert "10 (4 in flight, 6 pending)" in human.output
    assert "→" not in human.output

    # override in effect: the arrow shows the reversion to launch config
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._config._exec_limits", make_fake_limits(25)
    )
    human = cli_runner().invoke(
        ctl_command, ["config", "--max-tasks", "clear", "--dry-run", "--no-terse"]
    )
    assert human.exit_code == 0, human.output
    assert (
        "25 → launch config (4 in flight, 6 pending) (override; launch: 10)"
        in human.output
    )


def test_discovery_api_version_parsed_with_bootstrap_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`api_version` rides the discovery file; a file predating it is version 0.

    The missing-field default is the one-time bootstrap for processes
    launched before version reporting existed — the CLI gate treats them as
    understanding only since-0 knobs.
    """
    import inspect_ai._control.discovery as discovery
    import inspect_ai._util.process as process

    monkeypatch.setattr(discovery, "inspect_data_dir", lambda subdir=None: tmp_path)
    monkeypatch.setattr(process, "pid_alive", lambda pid: True)
    (tmp_path / "1.json").write_text(
        json.dumps(
            {
                "pid": 1,
                "socket_path": "/tmp/1.sock",
                "started_at": 1.0,
                "api_version": 3,
            }
        )
    )
    (tmp_path / "2.json").write_text(
        json.dumps({"pid": 2, "socket_path": "/tmp/2.sock", "started_at": 2.0})
    )
    servers = {s.pid: s for s in discovery.list_discovered_servers()}
    assert servers[1].api_version == 3
    assert servers[2].api_version == 0


def test_config_log_shared_rejects_below_one() -> None:
    """--log-shared validates up front like --log-buffer (IntRange min=1)."""
    result = cli_runner().invoke(ctl_command, ["config", "--log-shared", "0"])
    assert result.exit_code == 2
    assert "--log-shared" in result.stderr


def test_process_release_json_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http._request_json",
        lambda *a, **k: {"ok": True, "keep_alive": False, "changed": True},
    )
    result = cli_runner().invoke(ctl_command, ["process", "release", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["target"] == {"pid": 7}
    assert payload["applied"] is True and payload["dry_run"] is False
    assert payload["detail"] == {"keep_alive": False, "changed": True}


def test_process_keep_reports_idempotent_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http._request_json",
        lambda *a, **k: {"ok": True, "keep_alive": True, "changed": False},
    )
    result = cli_runner().invoke(ctl_command, ["process", "keep"])
    assert result.exit_code == 0
    assert "already on" in result.output


def test_process_keep_pid_is_positional(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[str] = []

    def record(socket_path: str, path: str, **kwargs: Any) -> dict[str, Any]:
        posted.append(str(socket_path))
        return {"ok": True}

    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_DiscServer(7), _DiscServer(8)],
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", record)
    result = cli_runner().invoke(ctl_command, ["process", "keep", "8"])
    assert result.exit_code == 0, result.output
    assert posted == ["/tmp/8.sock"]


def test_process_list_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2", pid=8)],
        servers=[_DiscServer(7), _DiscServer(8)],
    )
    result = cli_runner().invoke(ctl_command, ["process", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "as_of" in payload
    rows = payload["processes"]
    assert [r["pid"] for r in rows] == [7, 8]
    assert rows[0]["keep_alive"] is False
    assert rows[0]["tasks"] == [
        {"task_id": "aaa111", "task": "t1", "status": "running"}
    ]
    assert rows[1]["tasks"][0]["task_id"] == "bbb222"


def test_events_unseeded_defaults_to_recent_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first events page is never empty: unseeded reads take a tail."""
    captured: dict[str, Any] = {}

    def fake_events(
        socket_path: Any, eval_id: str, sample_id: str, epoch: int, **kwargs: Any
    ) -> dict[str, Any]:
        captured.clear()
        captured.update(kwargs)
        return {"events": [], "next": None, "done": True}

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_sample_events", fake_events)
    runner = cli_runner()

    result = runner.invoke(ctl_command, ["sample", "events", "aaa111", "s1", "--json"])
    assert result.exit_code == 0, result.output
    assert captured["tail"] == 20

    # a cursor (or a wall-clock window) disables the default tail
    from inspect_ai._control.events import encode_cursor

    runner.invoke(
        ctl_command,
        ["sample", "events", "aaa111", "s1", "--cursor", encode_cursor("n", 3)],
    )
    assert captured["tail"] is None and captured["cursor"] == encode_cursor("n", 3)

    runner.invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--since-time", "5.0"]
    )
    assert captured["tail"] is None and captured["since_time"] == 5.0

    # --until alone is also an explicit window: the server applies the tail
    # slice before the wall-clock filter, so a defaulted tail would reduce a
    # past window to an empty page
    runner.invoke(ctl_command, ["sample", "events", "aaa111", "s1", "--until", "5.0"])
    assert captured["tail"] is None and captured["until"] == 5.0

    # the resolved identifiers are echoed on the page
    result = runner.invoke(ctl_command, ["sample", "events", "aaa111", "s1", "--json"])
    payload = json.loads(result.stdout)
    assert payload["task_id"] == "aaa111"
    assert (payload["sample_id"], payload["epoch"]) == ("s1", 1)


def test_events_type_all_normalized_to_star(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--type all` is the blessed shell-safe spelling of `--type '*'`.

    Normalized client-side to the `*` wire value so it also works against a
    running server that predates the synonym; a comma list member normalizes
    the same way, and other members pass through untouched.
    """
    captured: dict[str, Any] = {}

    def fake_events(
        socket_path: Any, eval_id: str, sample_id: str, epoch: int, **kwargs: Any
    ) -> dict[str, Any]:
        captured.clear()
        captured.update(kwargs)
        return {"events": [], "next": None, "done": True}

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_sample_events", fake_events)
    runner = cli_runner()

    result = runner.invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--type", "all"]
    )
    assert result.exit_code == 0, result.output
    assert captured["types"] == "*"

    runner.invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--type", "model, all"]
    )
    assert captured["types"] == "model,*"

    # non-magic members pass through untouched (`*` stays a quiet synonym)
    runner.invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--type", "model,tool"]
    )
    assert captured["types"] == "model,tool"

    runner.invoke(ctl_command, ["sample", "events", "aaa111", "s1", "--type", "*"])
    assert captured["types"] == "*"


def test_events_from_start_reads_full_backlog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--from-start` seeds the window at event 0 (no default tail)."""
    captured: dict[str, Any] = {}

    def fake_events(
        socket_path: Any, eval_id: str, sample_id: str, epoch: int, **kwargs: Any
    ) -> dict[str, Any]:
        captured.clear()
        captured.update(kwargs)
        return {"events": [], "next": None, "done": True}

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_sample_events", fake_events)
    runner = cli_runner()

    result = runner.invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--from-start", "--json"]
    )
    assert result.exit_code == 0, result.output
    # no window params on the wire — an unseeded, tail-less read starts at 0
    assert captured["tail"] is None and captured["cursor"] is None
    assert captured["since_time"] is None

    # --until is allowed: bound a from-the-start read by wall clock
    result = runner.invoke(
        ctl_command,
        ["sample", "events", "aaa111", "s1", "--from-start", "--until", "5.0"],
    )
    assert result.exit_code == 0, result.output
    assert captured["tail"] is None and captured["until"] == 5.0


def test_events_from_start_conflicts_with_window_seeds() -> None:
    """`--from-start` rejects --cursor / --tail / --since-time."""
    from inspect_ai._control.events import encode_cursor

    runner = cli_runner()
    for extra in (
        ["--cursor", encode_cursor("n", 3)],
        ["--tail", "5"],
        ["--since-time", "5.0"],
    ):
        result = runner.invoke(
            ctl_command, ["sample", "events", "t", "s1", "--from-start", *extra]
        )
        assert result.exit_code == 1
        assert "--from-start" in result.stderr and extra[0] in result.stderr


def test_events_limit_rides_wire_and_combines_with_seeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--limit` is a page size: passed through, combinable with any seed."""
    captured: dict[str, Any] = {}

    def fake_events(
        socket_path: Any, eval_id: str, sample_id: str, epoch: int, **kwargs: Any
    ) -> dict[str, Any]:
        captured.clear()
        captured.update(kwargs)
        return {"events": [], "next": None, "done": True}

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_sample_events", fake_events)
    runner = cli_runner()

    result = runner.invoke(
        ctl_command,
        ["sample", "events", "aaa111", "s1", "--from-start", "--limit", "15"],
    )
    assert result.exit_code == 0, result.output
    assert captured["limit"] == 15

    # --limit is not a window seed: the unseeded default tail still applies
    result = runner.invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--limit", "15"]
    )
    assert result.exit_code == 0, result.output
    assert captured["limit"] == 15 and captured["tail"] == 20

    # omitted → not on the wire (server default applies)
    runner.invoke(ctl_command, ["sample", "events", "aaa111", "s1"])
    assert captured["limit"] is None

    result = runner.invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--limit", "0"]
    )
    assert result.exit_code == 1
    assert "--limit" in result.stderr


def test_events_json_no_servers_echoes_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The no-running-evals empty page keeps the identifier echo shape."""
    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [])
    result = cli_runner().invoke(
        ctl_command, ["sample", "events", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["task_id"] is None
    assert (payload["sample_id"], payload["epoch"]) == ("s1", 1)
    assert payload["events"] == [] and payload["next"] is None and payload["done"]


def test_print_messages_table_and_footer(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from inspect_ai._cli.ctl._render import _print_messages

    page = {
        "status": "running",
        "count": 5,
        "messages": [
            {"index": 3, "role": "user", "content": "what is the weather?"},
            {
                "index": 4,
                "role": "assistant",
                "content": "let me check",
                "tool_calls": [{"function": "search", "arguments": "weather"}],
            },
        ],
    }
    _print_messages(page, content=True, full=False)
    out = capsys.readouterr().out
    assert "role" in out.splitlines()[0]  # table header
    assert "what is the weather?" in out and "search" in out
    # footer: shown-of-total, the --all hint (a tail was shown), and status
    assert "2 of 5 messages" in out
    assert "--all" in out
    assert "running" in out
    # a content read carries no metadata-only pointer
    assert "metadata only" not in out


def test_print_messages_metadata_rows_and_footer_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Metadata-only rows render roles / function names / error presence.

    The footer points at the --content opt-in.
    """
    from inspect_ai._cli.ctl._render import _print_messages

    page = {
        "status": "running",
        "count": 3,
        "messages": [
            {"index": 0, "role": "user"},
            {
                "index": 1,
                "role": "assistant",
                "tool_calls": [{"id": "c1", "function": "search"}],
            },
            {"index": 2, "role": "tool", "function": "search", "has_error": True},
        ],
    }
    _print_messages(page, content=False, full=False)
    out = capsys.readouterr().out
    assert "search" in out and "error" in out
    assert "metadata only (pass --content for text)" in out


def test_print_messages_footer_response_keyed_on_old_server(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No "metadata only" hint under content a pre-v6 server returned anyway.

    Pre-v6 message projections carry ``content`` on every message; its
    presence means the server ignored the metadata-only request.
    """
    from inspect_ai._cli.ctl._render import _print_messages

    page = {
        "status": "running",
        "count": 1,
        "messages": [{"index": 0, "role": "user", "content": "hi there"}],
    }
    _print_messages(page, content=False, full=False)
    out = capsys.readouterr().out
    assert "hi there" in out
    assert "metadata only" not in out


def test_print_messages_empty(capsys: pytest.CaptureFixture[str]) -> None:
    from inspect_ai._cli.ctl._render import _print_messages

    _print_messages(
        {"status": "completed", "count": 0, "messages": []}, content=True, full=False
    )
    out = capsys.readouterr().out
    assert "(no messages)" in out
    # nothing withheld, so no --all hint
    assert "--all" not in out


def test_messages_unseeded_defaults_to_recent_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first messages page is a recent tail, not the whole conversation."""
    captured: dict[str, Any] = {}

    def fake_messages(
        socket_path: Any, eval_id: str, sample_id: str, epoch: int, **kwargs: Any
    ) -> dict[str, Any]:
        captured.clear()
        captured.update(kwargs)
        return {"as_of": 1.0, "status": "running", "count": 0, "messages": []}

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_sample_messages", fake_messages
    )
    runner = cli_runner()

    result = runner.invoke(
        ctl_command, ["sample", "messages", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert captured["tail"] == 20

    # --all disables the default tail (whole conversation)
    runner.invoke(ctl_command, ["sample", "messages", "aaa111", "s1", "--all"])
    assert captured["tail"] is None

    # an explicit --tail overrides the default
    runner.invoke(ctl_command, ["sample", "messages", "aaa111", "s1", "--tail", "3"])
    assert captured["tail"] == 3

    # the resolved identifiers are echoed on the page
    result = runner.invoke(
        ctl_command, ["sample", "messages", "aaa111", "s1", "--json"]
    )
    payload = json.loads(result.stdout)
    assert payload["task_id"] == "aaa111"
    assert (payload["sample_id"], payload["epoch"]) == ("s1", 1)


def test_messages_all_and_tail_are_mutually_exclusive() -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "messages", "t", "s1", "--all", "--tail", "5"]
    )
    assert result.exit_code != 0
    assert "mutually exclusive" in result.stderr


def test_messages_json_no_servers_echoes_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The no-running-evals empty page keeps the identifier echo shape."""
    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [])
    result = cli_runner().invoke(
        ctl_command, ["sample", "messages", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["task_id"] is None
    assert (payload["sample_id"], payload["epoch"]) == ("s1", 1)
    assert payload["messages"] == [] and payload["count"] == 0
    # the envelope shape stays uniform: as_of is present (None — no server
    # stamped a read time)
    assert "as_of" in payload and payload["as_of"] is None


def test_messages_rejects_non_positive_tail() -> None:
    """--tail must be >= 1; a negative/zero window is a usage error."""
    for value in ("-3", "0"):
        result = cli_runner().invoke(
            ctl_command, ["sample", "messages", "t", "s1", "--tail", value]
        )
        assert result.exit_code != 0
        assert "--tail" in result.stderr


def test_messages_missing_route_names_version_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A router 404 (no `error` body) means the server predates the endpoint."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [(404, {"detail": "Not Found"})])
    result = cli_runner().invoke(ctl_command, ["sample", "messages", "aaa111", "s1"])
    assert result.exit_code == 1
    assert "older inspect without the sample messages endpoint" in result.stderr
    assert "not yet been written" not in result.stderr


def test_store_key_flags_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeatable --key (and --content/--full) reach the fetch; identifiers echo."""
    captured: dict[str, Any] = {}

    def fake_store(
        socket_path: Any, eval_id: str, sample_id: str, epoch: int, **kwargs: Any
    ) -> dict[str, Any]:
        captured.clear()
        captured.update(kwargs)
        return {"as_of": 1.0, "status": "running", "count": 0, "store": {}}

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_sample_store", fake_store)
    runner = cli_runner()

    result = runner.invoke(
        ctl_command,
        [
            "sample",
            "store",
            "aaa111",
            "s1",
            "--key",
            "phase",
            "--key",
            "AgentState:*",
            "--content",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured["keys"] == ("phase", "AgentState:*")
    assert captured["content"] is True and captured["full"] is False

    # an unfiltered read sends no key selection
    result = runner.invoke(
        ctl_command, ["sample", "store", "aaa111", "s1", "--full", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert captured["keys"] == ()
    assert captured["full"] is True

    # the resolved identifiers are echoed on the page
    payload = json.loads(result.stdout)
    assert payload["task_id"] == "aaa111"
    assert (payload["sample_id"], payload["epoch"]) == ("s1", 1)


def test_store_json_no_servers_echoes_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The no-running-evals empty page keeps the identifier echo shape."""
    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [])
    runner = cli_runner()
    result = runner.invoke(ctl_command, ["sample", "store", "aaa111", "s1", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["task_id"] is None
    assert (payload["sample_id"], payload["epoch"]) == ("s1", 1)
    assert payload["store"] == {} and payload["count"] == 0
    # the envelope shape stays uniform: as_of is present (None — no server
    # stamped a read time), and `missing` appears only when keys were given
    assert "as_of" in payload and payload["as_of"] is None
    assert "missing" not in payload

    result = runner.invoke(
        ctl_command, ["sample", "store", "aaa111", "s1", "--key", "k", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["missing"] == []


def test_store_missing_route_names_version_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A router 404 (no `error` body) means the server predates the endpoint."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [(404, {"detail": "Not Found"})])
    result = cli_runner().invoke(ctl_command, ["sample", "store", "aaa111", "s1"])
    assert result.exit_code == 1
    assert "older inspect without the sample store endpoint" in result.stderr
    assert "not yet been written" not in result.stderr


def test_print_store_table_footer_and_missing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from inspect_ai._cli.ctl._render import _print_store

    page = {
        "status": "running",
        "count": 5,
        "store": {
            "phase": {"type": "string", "size": 8, "len": 6, "value": "search"},
            "attempts": {"type": "number", "size": 1, "value": "2"},
        },
        "missing": ["gone"],
    }
    _print_store(page, content=True, full=False)
    out = capsys.readouterr().out
    header = out.splitlines()[0]
    assert "key" in header and "type" in header and "value" in header
    assert "phase" in out and "search" in out
    # footer: shown-of-total (a filter narrowed the view) plus status
    assert "2 of 5 keys" in out
    assert "running" in out
    assert "missing: gone" in out
    # a content read carries no metadata-only pointer
    assert "metadata only" not in out


def test_print_store_value_cell_truncated(capsys: pytest.CaptureFixture[str]) -> None:
    """A long server preview (up to 256 chars) is clamped client-side."""
    from inspect_ai._cli.ctl._render import _print_store

    page = {
        "status": "running",
        "count": 1,
        "store": {"notes": {"type": "string", "size": 300, "value": "x" * 256}},
    }
    _print_store(page, content=True, full=False)
    row = next(line for line in capsys.readouterr().out.splitlines() if "notes" in line)
    assert "x" * 99 + "…" in row
    assert "x" * 100 not in row


def test_print_store_metadata_rows_and_footer_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Metadata-only rows render without values; the footer points at --content."""
    from inspect_ai._cli.ctl._render import _print_store

    page = {
        "status": "completed",
        "count": 1,
        "store": {"phase": {"type": "string", "size": 8, "len": 6}},
    }
    _print_store(page, content=False, full=False)
    out = capsys.readouterr().out
    assert "value" not in out.splitlines()[0]
    assert "metadata only (pass --content for values)" in out


def test_print_store_empty(capsys: pytest.CaptureFixture[str]) -> None:
    """An empty store and a filter that matched nothing read differently."""
    from inspect_ai._cli.ctl._render import _print_store

    _print_store(
        {"status": "completed", "count": 0, "store": {}}, content=False, full=False
    )
    assert "(store is empty)" in capsys.readouterr().out

    _print_store(
        {"status": "completed", "count": 3, "store": {}, "missing": ["nope"]},
        content=False,
        full=False,
    )
    out = capsys.readouterr().out
    assert "(no matching keys)" in out
    assert "0 of 3 keys" in out
    assert "missing: nope" in out


def test_group_option_before_verb_forwards(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mirrored option given at the group level reaches the explicit verb."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    result = cli_runner().invoke(ctl_command, ["task", "--json", "list"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert "as_of" in payload
    assert payload["tasks"][0]["task_id"] == "aaa111"


def test_group_option_forwards_value_and_verb_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        captured["active_since"] = active_since
        return _SamplesPage(as_of=123.0, samples=[])

    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)
    runner = cli_runner()

    result = runner.invoke(ctl_command, ["sample", "--active-since", "5.0", "list"])
    assert result.exit_code == 0, result.output
    assert captured["active_since"] == 5.0

    # the group value is a default only — spelled after the verb it wins
    result = runner.invoke(
        ctl_command,
        ["sample", "--active-since", "5.0", "list", "--active-since", "9.0"],
    )
    assert result.exit_code == 0, result.output
    assert captured["active_since"] == 9.0


def test_group_option_unsupported_by_verb_errors() -> None:
    """A mirrored option the verb doesn't accept fails, teaching `list`."""
    result = cli_runner().invoke(
        ctl_command, ["sample", "--active-since", "5.0", "show", "t", "s1"]
    )
    assert result.exit_code != 0
    assert "sample show" in result.stderr and "does not accept" in result.stderr
    assert "sample list --active-since" in result.stderr


def test_events_cursor_that_looks_like_timestamp_errors() -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "events", "t", "s1", "--cursor", "1751900000.5"]
    )
    assert result.exit_code == 1
    assert "did you mean --since-time" in result.stderr


def test_events_garbage_cursor_errors() -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "events", "t", "s1", "--cursor", "!!!"]
    )
    assert result.exit_code == 1
    assert "prior page" in result.stderr


def test_events_removed_since_flag_teaches_split() -> None:
    """A bare --since (the pre-rename cursor flag) routes by value type.

    click's stock no-such-option error would suggest --since-time, which is
    wrong for a cursor value — the hidden --since exists to give the right
    pointer for each.
    """
    ts = cli_runner().invoke(
        ctl_command, ["sample", "events", "t", "s1", "--since", "1751900000"]
    )
    assert ts.exit_code == 1
    assert "use --since-time" in ts.stderr

    cur = cli_runner().invoke(
        ctl_command, ["sample", "events", "t", "s1", "--since", "opaque-token"]
    )
    assert cur.exit_code == 1
    assert "--cursor" in cur.stderr and "prior page" in cur.stderr


def test_compose_config_labels_every_knob_with_scope() -> None:
    from inspect_ai._cli.ctl._config import _compose_config
    from inspect_ai._cli.ctl._mutate import _DirectiveScope

    scope = _DirectiveScope(
        socket_path="/tmp/7.sock",
        pid=7,
        task_id="t1",
        task="tn",
        header="h",
        siblings=3,
    )
    limits_view: TaskConfigView = {
        "max_samples": {"limit": 3, "in_use": 1, "adjustable": True},
        "max_tasks": {
            "limit": 10,
            "launch": 10,
            "override": None,
            "in_flight": 4,
            "pending": 6,
            "adjustable": True,
        },
        "max_sandboxes": [{"type": "docker", "limit": 4, "in_use": 2}],
        "max_subprocesses": {"limit": 8, "in_use": 1},
        "adaptive": [],
        "buffer": {"log_buffer": 10, "pending": 2, "log_shared": None},
        "requested": {"max_samples": 3, "log_buffer": 5},
        "warnings": ["w"],
        "dry_run": False,
    }
    config = _compose_config(
        scope,
        limits_view,
        dry_run=False,
        set_values=True,
        notes=["blast radius"],
    )
    assert config["target"] == {"scope": "task", "task_id": "t1", "task": "tn"}
    assert config["knobs"]["max_samples"]["scope"] == "task"
    assert config["knobs"]["max_tasks"]["scope"] == "process"
    assert config["knobs"]["max_tasks"]["limit"] == 10
    assert config["knobs"]["max_sandboxes"]["scope"] == "process"
    assert config["knobs"]["max_subprocesses"] == {
        "scope": "process",
        "limit": 8,
        "in_use": 1,
    }
    assert config["knobs"]["max_connections"]["scope"] == "process"
    assert config["knobs"]["log_buffer"]["scope"] == "task"
    assert config["knobs"]["log_shared"]["scope"] == "task"
    assert config["applied"] is True and config["dry_run"] is False
    assert config["requested"] == {"max_samples": 3, "log_buffer": 5}
    assert config["warnings"] == ["w"]
    assert config["notes"] == ["blast radius"]


def test_compose_config_process_scope_dry_run() -> None:
    from inspect_ai._cli.ctl._config import _compose_config
    from inspect_ai._cli.ctl._mutate import _DirectiveScope

    scope = _DirectiveScope(
        socket_path="/tmp/7.sock",
        pid=7,
        task_id=None,
        task=None,
        header="process · 2 tasks",
        siblings=2,
    )
    limits_view: ProcessConfigView = {
        "max_sandboxes": [],
        "adaptive": [],
        "requested": {"max_connections": 9},
        "warnings": [],
        "dry_run": True,
    }
    config = _compose_config(
        scope,
        limits_view,
        dry_run=True,
        set_values=True,
        notes=[],
    )
    assert config["target"]["scope"] == "process"
    assert "max_samples" not in config["knobs"]  # process view has no task knob
    assert "log_buffer" not in config["knobs"]
    assert config["applied"] is False and config["dry_run"] is True


def test_log_flush_resolves_sole_active_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """log-flush follows the directive resolution rule (`_resolve_scope`).

    In an eval-set with one running and several completed tasks, the sole
    *active* task is the default target — the same rule `ctl config` uses —
    rather than erroring "task log-flush targets a single task".
    """
    _patch_surface(
        monkeypatch,
        [
            _full_summary("aaa111", "t1", status="completed"),
            _full_summary("bbb222", "t2", status="completed"),
            _full_summary("ccc333", "t3", status="running"),
        ],
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._post_flush", lambda *a, **k: {"flushed": 1}
    )
    result = cli_runner().invoke(ctl_command, ["task", "log-flush", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["target"]["task_id"] == "ccc333"


def test_log_flush_multiple_active_tasks_shows_candidate_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
    )
    result = cli_runner().invoke(ctl_command, ["task", "log-flush"])
    assert result.exit_code == 1
    assert "task log-flush targets a single task" in result.stderr
    assert "aaa111" in result.stderr and "bbb222" in result.stderr


def _two_model_summaries() -> list[dict[str, Any]]:
    """The headline scenario: one task run against two models."""
    return [
        {**_full_summary("aaa111", "my_task"), "model": "openai/gpt-5"},
        {**_full_summary("bbb222", "my_task"), "model": "anthropic/claude-fable-5"},
    ]


def test_task_cancel_model_disambiguates_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, _two_model_summaries())
    spy = _RequestSpy({"ok": True, "task_id": "aaa111", "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "cancel", "my_task", "--model", "gpt-5", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/cancel"]
    assert json.loads(result.stdout)["target"]["task_id"] == "aaa111"


def test_task_cancel_name_without_model_stays_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, _two_model_summaries())
    result = cli_runner().invoke(ctl_command, ["task", "cancel", "my_task"])
    assert result.exit_code == 1
    assert "matches multiple tasks" in result.stderr


def test_task_pause_model_narrows_sole_task_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no TASK, --model narrows the sole-task default to the matching row."""
    _patch_surface(monkeypatch, _two_model_summaries())
    spy = _RequestSpy({"ok": True, "changed": True, "dispatched": 1})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "pause", "--model", "claude-fable-5", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/bbb222/pause"]


def test_task_log_flush_model_still_ambiguous_qualifies_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summaries = [
        {**_full_summary("aaa111", "t1"), "model": "openai/gpt-5"},
        {**_full_summary("bbb222", "t2"), "model": "openai/gpt-5"},
    ]
    _patch_surface(monkeypatch, summaries)
    result = cli_runner().invoke(ctl_command, ["task", "log-flush", "--model", "gpt-5"])
    assert result.exit_code == 1
    assert "running 2 tasks with model matching 'gpt-5'" in result.stderr, result.stderr


def test_task_cancel_model_matching_nothing_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, _two_model_summaries())
    result = cli_runner().invoke(
        ctl_command, ["task", "cancel", "my_task", "--model", "mistral", "--json"]
    )
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["kind"] == "not_found"
    assert (
        "No running task matching 'my_task' with model matching 'mistral'"
        in error["message"]
    )


def test_sample_list_model_disambiguates_task_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(
        monkeypatch,
        _two_model_summaries(),
        samples_by_eval={
            "eval_aaa111": [_sample_row("s1")],
            "eval_bbb222": [_sample_row("s2")],
        },
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "my_task", "--model", "gpt-5", "--json"]
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["samples"]
    assert [row["sample_id"] for row in rows] == ["s1"]


def test_sample_list_model_scopes_taskless_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without TASK, --model scopes the fan-out to tasks running that model."""
    _patch_surface(
        monkeypatch,
        _two_model_summaries(),
        samples_by_eval={
            "eval_aaa111": [_sample_row("s1")],
            "eval_bbb222": [_sample_row("s2")],
        },
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "list", "--model", "claude-fable-5", "--json"]
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["samples"]
    assert [row["sample_id"] for row in rows] == ["s2"]


def test_exact_task_id_with_contradicting_model_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--model composes as a filter even against an exact full task id.

    A contradicting model must not be silently ignored in favor of the id —
    the pinned semantic is a not-found error naming the contradiction (not
    a global "no task with that model" claim, which could be false about
    processes an exact-id fetch skipped).
    """
    _patch_surface(monkeypatch, _two_model_summaries())
    result = cli_runner().invoke(
        ctl_command,
        ["task", "cancel", "aaa111", "--model", "claude-fable-5", "--json"],
    )
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["kind"] == "not_found"
    assert (
        "Task 'aaa111' is running model 'openai/gpt-5', which does not match "
        "'claude-fable-5'" in error["message"]
    )


def test_bare_sample_noun_forwards_model_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ctl sample --model X` (bare noun) mirrors --model onto the implied list."""
    _patch_surface(
        monkeypatch,
        _two_model_summaries(),
        samples_by_eval={
            "eval_aaa111": [_sample_row("s1")],
            "eval_bbb222": [_sample_row("s2")],
        },
    )
    result = cli_runner().invoke(ctl_command, ["sample", "--model", "gpt-5", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["samples"]
    assert [row["sample_id"] for row in rows] == ["s1"]


def test_sample_cancel_model_disambiguates_task_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, _two_model_summaries())
    spy = _RequestSpy({"ok": True, "sample_id": "s1", "epoch": 1, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "cancel", "my_task", "s1", "--model", "gpt-5", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/cancel"]
    assert json.loads(result.stdout)["target"]["task_id"] == "aaa111"


def test_fetch_summaries_404_names_version_skew(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 404 from a live server reads as version skew, not 'just exited'."""
    from inspect_ai._cli.ctl._fetch import _fetch_summaries

    _stub_httpx(monkeypatch, [(404, {"error": "not found"})])
    fetched = _fetch_summaries([_disc(7)])
    assert fetched.summaries == []
    assert fetched.busy_pids == []
    err = capsys.readouterr().err
    assert "different inspect version" in err
    assert "just exited" not in err


def test_log_flush_json_mutation_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._post_flush", lambda *a, **k: {"flushed": 2}
    )
    result = cli_runner().invoke(ctl_command, ["task", "log-flush", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert payload["applied"] is True and payload["dry_run"] is False
    assert payload["detail"] == {"flushed": 2}


class _RequestSpy:
    """Capture `_request_json` calls and answer with a canned response."""

    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.paths: list[str] = []
        self.params: list[dict[str, Any]] = []

    def __call__(self, socket_path: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.paths.append(path)
        self.params.append(kwargs.get("params") or {})
        return self.response


def test_task_cancel_requires_task_argument() -> None:
    """The destructive verb requires its selector outright — no sole-task default."""
    result = cli_runner().invoke(ctl_command, ["task", "cancel"])
    assert result.exit_code == 2
    assert "TASK" in result.stderr


def test_task_cancel_json_mutation_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {"ok": True, "task_id": "aaa111", "changed": True, "in_flight": 2}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "cancel", "aaa111", "--json"])
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/cancel"]
    assert spy.params == [{}]
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert payload["applied"] is True and payload["dry_run"] is False
    assert payload["detail"]["in_flight"] == 2


class _SequenceSpy:
    """Capture `_request_json` calls, answering from a response sequence."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = list(responses)
        self.paths: list[str] = []
        self.params: list[dict[str, Any]] = []
        self.mutates: list[str | None] = []

    def __call__(self, socket_path: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.paths.append(path)
        self.params.append(kwargs.get("params") or {})
        self.mutates.append(kwargs.get("mutate"))
        return self.responses.pop(0)


def test_task_score_dry_run_json_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    targeted = {
        "in_flight": 1,
        "completed_unscored": 2,
        "completed_scored": 3,
        "skipped": 4,
    }
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": True,
            "dry_run": True,
            "pass_id": "p1",
            "targeted": targeted,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "score", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/score"]
    assert spy.params == [{"dry_run": True}]
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert payload["applied"] is False and payload["dry_run"] is True
    assert payload["detail"]["targeted"] == targeted


def test_task_score_dry_run_while_pass_running_reports_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run against a running pass reports the no-op, not zero counts."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": False,
            "dry_run": True,
            "pass_id": "p1",
            "reason": "a scoring pass is already running for this task",
            "progress": {"scored": 1, "failed": 0, "total": 3},
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "score", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "already running" in result.output
    assert "0 in-flight" not in result.output


def test_task_score_polls_to_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default flow starts a pass and polls its GET until it finishes."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._task._SCORE_POLL_INTERVAL", 0)
    running = {
        "ok": True,
        "pass_id": "p1",
        "running": True,
        "progress": {"scored": 1, "failed": 0, "total": 2},
    }
    final = {
        "ok": True,
        "pass_id": "p1",
        "running": False,
        "progress": {"scored": 2, "failed": 0, "total": 2},
        "result": {
            "counts": {
                "in_flight": 1,
                "completed_unscored": 1,
                "completed_scored": 0,
                "skipped": 0,
            },
            "samples": [],
            "metrics": [
                {
                    "name": "match",
                    "scorer": "match",
                    "reducer": None,
                    "metrics": {"accuracy": 0.5},
                }
            ],
            "interim": True,
            "epochs": 1,
        },
    }
    spy = _SequenceSpy(
        [
            {"ok": True, "changed": True, "dry_run": False, "pass_id": "p1"},
            running,
            final,
        ]
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "score", "--completed-only", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/score"] * 3
    assert spy.mutates == ["post", None, None]
    assert spy.params[0] == {"completed_only": True}
    payload = json.loads(result.stdout)
    assert payload["applied"] is True
    assert payload["detail"]["result"]["interim"] is True
    assert payload["detail"]["result"]["metrics"][0]["metrics"]["accuracy"] == 0.5


def test_task_score_wait_notes_joined_running_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Joining an already-running pass is announced, flag mismatch included."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._task._SCORE_POLL_INTERVAL", 0)
    joined = {
        "ok": True,
        "changed": False,
        "dry_run": False,
        "pass_id": "p1",
        "completed_only": False,
        "reason": "a scoring pass is already running for this task",
        "progress": {"scored": 0, "failed": 0, "unscored": 0, "total": 2},
    }
    final = {
        "ok": True,
        "pass_id": "p1",
        "running": False,
        "progress": {"scored": 2, "failed": 0, "unscored": 0, "total": 2},
        "result": {"counts": {}, "samples": [], "metrics": [], "interim": True},
    }
    spy = _SequenceSpy([joined, final])
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "score", "--completed-only", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "joined already-running pass p1" in result.output
    # the requested --completed-only differs from the running (full) pass
    assert "holds in-flight samples" in result.output


def test_task_score_no_wait_returns_start_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": True,
            "dry_run": False,
            "pass_id": "p1",
            "targeted": {
                "in_flight": 0,
                "completed_unscored": 1,
                "completed_scored": 0,
                "skipped": 0,
            },
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "score", "--no-wait", "--json"])
    assert result.exit_code == 0, result.output
    # one POST, no polling
    assert spy.paths == ["/tasks/aaa111/score"]
    payload = json.loads(result.stdout)
    assert payload["applied"] is True
    assert payload["detail"]["pass_id"] == "p1"


def test_task_score_status_polls_without_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--status is the poll-only follow-up: GETs only, never a POST."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr("inspect_ai._cli.ctl._task._SCORE_POLL_INTERVAL", 0)
    spy = _SequenceSpy(
        [
            {
                "ok": True,
                "pass_id": "p1",
                "running": True,
                "progress": {"scored": 1, "failed": 0, "unscored": 0, "total": 2},
            },
            {
                "ok": True,
                "pass_id": "p1",
                "running": False,
                "progress": {"scored": 1, "failed": 0, "unscored": 1, "total": 2},
                "result": {"counts": {}, "samples": [], "metrics": [], "interim": True},
            },
        ]
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "score", "--status", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/score"] * 2
    assert spy.mutates == [None, None]
    assert "1 scored, 0 failed, 1 unscored of 2 targeted" in result.output


def test_task_score_status_no_wait_single_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--status --no-wait is one GET; --json emits the poll response as-is."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    snapshot = {
        "ok": True,
        "pass_id": "p1",
        "running": True,
        "progress": {"scored": 2, "failed": 1, "unscored": 0, "total": 5},
    }
    spy = _SequenceSpy([snapshot])
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "score", "--status", "--no-wait", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/score"]
    assert spy.mutates == [None]
    assert json.loads(result.stdout) == snapshot


def test_task_score_status_rejects_start_flags() -> None:
    """--status reads an existing pass, so start-shaping flags are an error."""
    result = cli_runner().invoke(
        ctl_command, ["task", "score", "--status", "--dry-run"]
    )
    assert result.exit_code == 2
    assert "--status" in result.stderr and "--dry-run" in result.stderr


def test_task_cancel_dry_run_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": True, "dry_run": True, "in_flight": 1})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "cancel", "aaa111", "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [{"dry_run": True}]
    payload = json.loads(result.stdout)
    assert payload["applied"] is False and payload["dry_run"] is True


def test_task_cancel_noop_reports_unapplied(monkeypatch: pytest.MonkeyPatch) -> None:
    """The idempotent no-op (already finished) reports applied: false."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1", status="completed")])
    spy = _RequestSpy({"ok": True, "changed": False, "reason": "task already finished"})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "cancel", "aaa111", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["applied"] is False
    assert payload["detail"]["reason"] == "task already finished"


def test_task_cancel_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """--no-terse pins the full rendering (the runner's stdout is not a TTY)."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": True, "in_flight": 3})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "cancel", "aaa111", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "·" in result.stdout  # the task header
    assert "Cancel requested" in result.stdout
    assert "3 in-flight samples" in result.stdout


def test_task_cancel_terse_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-TTY stdout (the runner's) defaults to one header-free outcome line."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": True, "in_flight": 3})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "cancel", "aaa111"])
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "cancel t1: requested — 3 in-flight samples will be interrupted; "
        "completed samples are kept\n"
    )


def test_task_cancel_missing_route_names_version_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A router 404 (no `error` body) means the server predates the endpoint."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [(404, {"detail": "Not Found"})])
    result = cli_runner().invoke(ctl_command, ["task", "cancel", "aaa111"])
    assert result.exit_code == 1
    assert "older inspect without the cancel endpoint" in result.stderr
    assert "may have finished" not in result.stderr


def test_task_cancel_handler_404_means_task_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler 404 (`{"error": ...}` body) is definitive: the task is gone."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [(404, {"error": "task aaa111 not found"})])
    result = cli_runner().invoke(ctl_command, ["task", "cancel", "aaa111"])
    assert result.exit_code == 1
    assert "may have finished" in result.stderr
    assert "older inspect" not in result.stderr


def test_task_cancel_action_sent_on_current_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--action score`/`--action error` ride as the `action` query param."""
    from inspect_ai._control import CONTROL_API_VERSION

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=CONTROL_API_VERSION)],
    )
    spy = _RequestSpy({"ok": True, "changed": True, "in_flight": 1})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)

    runner = cli_runner()
    score = runner.invoke(
        ctl_command, ["task", "cancel", "aaa111", "--action", "score"]
    )
    assert score.exit_code == 0, score.output
    error = runner.invoke(
        ctl_command, ["task", "cancel", "aaa111", "--action", "error", "--dry-run"]
    )
    assert error.exit_code == 0, error.output
    assert spy.params == [
        {"action": "score"},
        {"action": "error", "dry_run": True},
    ]


def test_task_cancel_rejects_unknown_action() -> None:
    result = cli_runner().invoke(
        ctl_command, ["task", "cancel", "aaa111", "--action", "explode"]
    )
    assert result.exit_code == 2
    assert "explode" in result.stderr


def test_task_cancel_retry_abandoned_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """A between-attempts cancel reports the retry-abandon, not the sweep."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {"ok": True, "changed": True, "retry_abandoned": True, "in_flight": 0}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "cancel", "aaa111"])
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "cancel t1: requested — pending retry is abandoned — the task ends "
        "with its last attempt's error log\n"
    )


def test_task_drain_requires_task_argument() -> None:
    """Drain joins cancel in the destructive-verb selector class."""
    result = cli_runner().invoke(ctl_command, ["task", "drain"])
    assert result.exit_code == 2
    assert "TASK" in result.stderr


def test_task_drain_json_mutation_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {"ok": True, "task_id": "aaa111", "changed": True, "in_flight": 2, "queued": 3}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "drain", "aaa111", "--json"])
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/drain"]
    assert spy.params == [{}]
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert payload["applied"] is True and payload["dry_run"] is False
    assert payload["detail"]["in_flight"] == 2 and payload["detail"]["queued"] == 3


def test_task_drain_dry_run_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {"ok": True, "changed": True, "dry_run": True, "in_flight": 1, "queued": 0}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "drain", "aaa111", "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [{"dry_run": True}]
    payload = json.loads(result.stdout)
    assert payload["applied"] is False and payload["dry_run"] is True


def test_task_drain_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """--no-terse pins the full rendering (the runner's stdout is not a TTY)."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": True, "in_flight": 3, "queued": 5})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "drain", "aaa111", "--no-terse"])
    assert result.exit_code == 0, result.output
    assert "·" in result.stdout  # the task header
    assert "Drain requested" in result.stdout
    assert "3 in-flight samples will finish naturally" in result.stdout
    assert "5 queued samples will be abandoned" in result.stdout


def test_task_drain_terse_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-TTY stdout (the runner's) defaults to one header-free outcome line."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": True, "in_flight": 1, "queued": 2})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "drain", "aaa111"])
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "drain t1: requested — 1 in-flight sample will finish naturally; "
        "2 queued samples will be abandoned and the task will complete\n"
    )


def test_task_drain_noop_reports_unapplied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {"ok": True, "changed": False, "reason": "drain already requested"}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "drain", "aaa111", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["applied"] is False
    assert payload["detail"]["reason"] == "drain already requested"


def test_task_drain_retry_abandoned_output(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {"ok": True, "changed": True, "retry_abandoned": True, "in_flight": 0}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "drain", "aaa111"])
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "drain t1: requested — pending retry is abandoned — the task ends "
        "with its last attempt's error log\n"
    )


@pytest.mark.parametrize("verb", ["cancel", "drain"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_task_stop_of_queued_task_output(
    monkeypatch: pytest.MonkeyPatch, verb: str, dry_run: bool
) -> None:
    """A task that has not started ends without running samples."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1", status="queued")])
    spy = _RequestSpy(
        {"ok": True, "changed": True, "task_queued": True, "in_flight": 0}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    args = ["task", verb, "t1"] + (["--dry-run"] if dry_run else [])
    terse = cli_runner().invoke(ctl_command, args)
    assert terse.exit_code == 0, terse.output
    assert spy.paths == [f"/tasks/aaa111/{verb}"]
    if dry_run:
        assert terse.stdout == (
            f"{verb} t1: dry-run — the task has not started, so it would end "
            "without running any samples\n"
        )
    else:
        assert terse.stdout == (
            f"{verb} t1: requested — the task has not started, so it ends "
            "without running any samples\n"
        )
    full = cli_runner().invoke(ctl_command, [*args, "--no-terse"])
    assert full.exit_code == 0, full.output
    assert "queued" in full.stdout  # the task header
    expected = f"Would {verb}" if dry_run else f"{verb.capitalize()} requested"
    assert f"{expected} — the task has not started" in full.stdout


@pytest.mark.parametrize("verb", ["cancel", "drain"])
def test_task_stop_of_starting_task_says_it_aborts_when_it_starts(
    monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """A task whose attempt is starting is aborted when it starts."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1", status="queued")])
    spy = _RequestSpy(
        {"ok": True, "changed": True, "abort_deferred": True, "in_flight": 0}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", verb, "t1"])
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        f"{verb} t1: requested — the task is starting, so it will abort when it "
        "starts, before running any samples\n"
    )


def test_task_drain_missing_route_names_version_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A router 404 (no `error` body) means the server predates the endpoint."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [(404, {"detail": "Not Found"})])
    result = cli_runner().invoke(ctl_command, ["task", "drain", "aaa111"])
    assert result.exit_code == 1
    assert "older inspect without the drain endpoint" in result.stderr
    assert "may have finished" not in result.stderr


def test_task_pause_json_mutation_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {
            "ok": True,
            "task_id": "aaa111",
            "paused": "task",
            "changed": True,
            "dispatched": 2,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "pause", "aaa111", "--json"])
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/pause"]
    assert spy.params == [{}]
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert payload["applied"] is True and payload["dry_run"] is False
    assert payload["detail"]["dispatched"] == 2


def test_task_pause_resolves_sole_running_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pause is reversible, so it gets the sole-task default (unlike cancel)."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": True, "dispatched": 0})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "pause", "--json"])
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/pause"]


def test_task_pause_multiple_tasks_requires_selector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(
        monkeypatch, [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")]
    )
    result = cli_runner().invoke(ctl_command, ["task", "pause"])
    assert result.exit_code == 1
    assert "task pause targets a single task" in result.stderr


def test_task_pause_dry_run_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": True, "dry_run": True, "dispatched": 1})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "pause", "aaa111", "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [{"dry_run": True}]
    payload = json.loads(result.stdout)
    assert payload["applied"] is False and payload["dry_run"] is True


def test_task_pause_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "paused": "task", "changed": True, "dispatched": 3})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "pause", "aaa111", "--no-terse"])
    assert result.exit_code == 0, result.output
    assert "Pause requested" in result.output
    assert "3 dispatched samples" in result.output


def test_task_pause_terse_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "paused": "task", "changed": True, "dispatched": 3})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "pause", "aaa111"])
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "pause t1: requested — 3 dispatched samples will finish naturally; "
        "no new samples or retry attempts will start\n"
    )


def test_task_resume_human_output_notes_process_latch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task resume that leaves the task held by the process latch says so."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "paused": "process", "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "resume", "aaa111", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/tasks/aaa111/resume"]
    assert "Resume requested" in result.output
    assert "process is paused" in result.output


def test_task_resume_terse_line_notes_still_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The terse resume line still reports the latch that keeps the task held."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "paused": "process", "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "resume", "aaa111"])
    assert result.exit_code == 0, result.output
    assert result.stdout == (
        "resume t1: requested — queued samples will dispatch again "
        "(still held by process pause — `inspect ctl process resume`)\n"
    )


def test_task_resume_noop_notes_process_latch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resuming a task held only by the process latch points at the real hold.

    The no-op reason ("task is not paused") is technically right — the task
    gate is open — but an operator who saw the task listed as paused needs to
    know a `process resume` is what un-holds it.
    """
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {
            "ok": True,
            "paused": "process",
            "changed": False,
            "reason": "task is not paused",
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "resume", "aaa111", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "Nothing to do: task is not paused." in result.output
    assert "process is paused" in result.output

    terse = cli_runner().invoke(ctl_command, ["task", "resume", "aaa111"])
    assert terse.exit_code == 0, terse.output
    assert terse.stdout == (
        "resume t1: no-op — task is not paused (still held by process pause "
        "— `inspect ctl process resume`)\n"
    )


def test_task_pause_noop_reports_unapplied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy({"ok": True, "changed": False, "reason": "task already paused"})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "pause", "aaa111", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["applied"] is False
    assert payload["detail"]["reason"] == "task already paused"


def test_task_pause_missing_route_names_version_skew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [(404, {"detail": "Not Found"})])
    result = cli_runner().invoke(ctl_command, ["task", "pause", "aaa111"])
    assert result.exit_code == 1
    assert "older inspect without the pause/resume endpoints" in result.stderr


def test_process_pause_json_mutation_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    spy = _RequestSpy({"ok": True, "paused": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["process", "pause", "--json"])
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/pause"]
    assert spy.params == [{}]
    payload = json.loads(result.stdout)
    assert payload["target"] == {"pid": 7}
    assert payload["applied"] is True and payload["dry_run"] is False


def test_process_resume_pid_is_positional(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[str] = []

    def record(socket_path: str, path: str, **kwargs: Any) -> dict[str, Any]:
        posted.append(str(socket_path))
        return {"ok": True, "paused": False, "changed": True}

    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_DiscServer(7), _DiscServer(8)],
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", record)
    result = cli_runner().invoke(ctl_command, ["process", "resume", "8"])
    assert result.exit_code == 0, result.output
    assert posted == ["/tmp/8.sock"]


def test_process_pause_dry_run_rides_query_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    # `paused` is the actual latch state, still False under a dry-run pause
    spy = _RequestSpy({"ok": True, "paused": False, "changed": True, "dry_run": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["process", "pause", "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [{"dry_run": True}]
    payload = json.loads(result.stdout)
    assert payload["applied"] is False and payload["dry_run"] is True


def test_process_pause_noop_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http._request_json",
        lambda *a, **k: {
            "ok": True,
            "paused": True,
            "changed": False,
            "reason": "process already paused",
        },
    )
    result = cli_runner().invoke(ctl_command, ["process", "pause"])
    assert result.exit_code == 0, result.output
    assert "Nothing to do" in result.output
    assert "already paused" in result.output


def test_model_pause_json_mutation_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    spy = _RequestSpy(
        {
            "ok": True,
            "model": "openai/gpt-5",
            "paused": True,
            "changed": True,
            "tasks": 1,
            "dispatched": 2,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["model", "pause", "openai/gpt-5", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/models/pause"]
    # the model rides as a query param — model names contain `/`, which a
    # path segment can't carry
    assert spy.params == [{"model": "openai/gpt-5"}]
    payload = json.loads(result.stdout)
    assert payload["target"] == {"model": "openai/gpt-5", "pid": 7}
    assert payload["applied"] is True and payload["dry_run"] is False
    assert payload["detail"]["tasks"] == 1


def test_model_resume_pid_is_positional(monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[str] = []

    def record(socket_path: str, path: str, **kwargs: Any) -> dict[str, Any]:
        posted.append(str(socket_path))
        return {"ok": True, "model": "m/x", "paused": False, "changed": True}

    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_DiscServer(7), _DiscServer(8)],
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", record)
    result = cli_runner().invoke(ctl_command, ["model", "resume", "m/x", "8"])
    assert result.exit_code == 0, result.output
    assert posted == ["/tmp/8.sock"]


def test_model_pause_multiple_processes_requires_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_DiscServer(7), _DiscServer(8)],
    )
    result = cli_runner().invoke(ctl_command, ["model", "pause", "m/x"])
    assert result.exit_code == 1
    assert "Pass a PID" in result.stderr


def test_model_pause_dry_run_rides_query_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    # `paused` is the actual latch state, still False under a dry-run pause
    spy = _RequestSpy(
        {
            "ok": True,
            "model": "m/x",
            "paused": False,
            "changed": True,
            "dry_run": True,
            "tasks": 0,
            "dispatched": 0,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["model", "pause", "m/x", "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [{"model": "m/x", "dry_run": True}]
    payload = json.loads(result.stdout)
    assert payload["applied"] is False and payload["dry_run"] is True


def test_model_pause_noop_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http._request_json",
        lambda *a, **k: {
            "ok": True,
            "model": "m/x",
            "paused": True,
            "changed": False,
            "reason": "model already paused",
        },
    )
    result = cli_runner().invoke(ctl_command, ["model", "pause", "m/x"])
    assert result.exit_code == 0, result.output
    assert "Nothing to do" in result.output
    assert "already paused" in result.output


def test_task_resume_notes_model_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task resume that leaves the task held by its model points at the latch."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {
            "ok": True,
            "paused": ["model"],
            "changed": True,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "resume", "aaa111", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "model is paused" in result.output
    assert "inspect ctl model resume" in result.output


def test_sample_cancel_defaults_epoch_for_single_epoch_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "sample_id": "s1", "epoch": 1, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "cancel", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/cancel"]
    assert spy.params == [{"sample_id": "s1", "epoch": 1, "action": "score"}]
    payload = json.loads(result.stdout)
    assert payload["target"]["sample_id"] == "s1"
    assert payload["target"]["epoch"] == 1
    assert payload["applied"] is True


def test_sample_cancel_requires_epoch_when_multi_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A defaulted epoch on a multi-epoch task resolves to a different sample."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 3
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["sample", "cancel", "aaa111", "s1"])
    assert result.exit_code == 1
    assert "pass EPOCH explicitly" in result.stderr
    assert spy.paths == []  # nothing was sent

    # ...and an explicit epoch goes through
    ok = cli_runner().invoke(ctl_command, ["sample", "cancel", "aaa111", "s1", "2"])
    assert ok.exit_code == 0, ok.output
    assert spy.params == [{"sample_id": "s1", "epoch": 2, "action": "score"}]


def test_sample_cancel_error_flag_and_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy(
        {"ok": True, "sample_id": "s1", "epoch": 1, "changed": True, "dry_run": True}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        [
            "sample",
            "cancel",
            "aaa111",
            "s1",
            "--action",
            "error",
            "--dry-run",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [
        {"sample_id": "s1", "epoch": 1, "action": "error", "dry_run": True}
    ]
    payload = json.loads(result.stdout)
    assert payload["applied"] is False and payload["dry_run"] is True


def _single_epoch_summary() -> dict[str, Any]:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    return summary


def test_sample_score_dry_run_json_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    targeted = {
        "in_flight": 1,
        "completed_unscored": 0,
        "completed_scored": 0,
        "skipped": 0,
    }
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": True,
            "dry_run": True,
            "scope": "sample",
            "sample_id": "s1",
            "epoch": 1,
            "targeted": targeted,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--dry-run", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/score"]
    assert spy.params == [{"sample_id": "s1", "epoch": 1, "dry_run": True}]
    payload = json.loads(result.stdout)
    assert payload["target"]["sample_id"] == "s1"
    assert payload["target"]["epoch"] == 1
    assert payload["applied"] is False and payload["dry_run"] is True
    assert payload["detail"]["targeted"] == targeted


def test_sample_score_requires_epoch_when_multi_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A defaulted epoch on a multi-epoch task resolves to a different sample."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 3
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["sample", "score", "aaa111", "s1"])
    assert result.exit_code == 1
    assert "pass EPOCH explicitly" in result.stderr
    assert spy.paths == []  # nothing was sent


def test_sample_score_polls_to_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default flow starts a sample pass and polls its GET until finished."""
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    monkeypatch.setattr("inspect_ai._cli.ctl._sample._SAMPLE_SCORE_POLL_INTERVAL", 0)
    running = {
        "ok": True,
        "pass_id": "p1",
        "scope": "sample",
        "sample_id": "s1",
        "epoch": 1,
        "running": True,
        "progress": {"scored": 0, "failed": 0, "unscored": 0, "total": 1},
    }
    final = {
        "ok": True,
        "pass_id": "p1",
        "scope": "sample",
        "sample_id": "s1",
        "epoch": 1,
        "running": False,
        "progress": {"scored": 1, "failed": 0, "unscored": 0, "total": 1},
        "result": {
            "counts": {
                "in_flight": 1,
                "completed_unscored": 0,
                "completed_scored": 0,
                "skipped": 0,
            },
            "samples": [
                {
                    "sample_id": "s1",
                    "epoch": 1,
                    "disposition": "in_flight",
                    "outcome": "scored",
                    "scores": {"match": 1.0},
                    "held_seconds": 3.2,
                }
            ],
            "metrics": None,
            "interim": True,
            "epochs": 1,
        },
    }
    spy = _SequenceSpy(
        [
            {
                "ok": True,
                "changed": True,
                "dry_run": False,
                "pass_id": "p1",
                "scope": "sample",
                "sample_id": "s1",
                "epoch": 1,
            },
            running,
            final,
        ]
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/score"] * 3
    assert spy.mutates == ["post", None, None]
    assert spy.params[0] == {"sample_id": "s1", "epoch": 1}
    assert spy.params[1] == {"sample_id": "s1", "epoch": 1}
    payload = json.loads(result.stdout)
    assert payload["target"]["sample_id"] == "s1"
    assert payload["applied"] is True
    (row,) = payload["detail"]["result"]["samples"]
    assert row["outcome"] == "scored" and row["scores"] == {"match": 1.0}


def test_sample_score_renders_scored_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    monkeypatch.setattr("inspect_ai._cli.ctl._sample._SAMPLE_SCORE_POLL_INTERVAL", 0)
    spy = _SequenceSpy(
        [
            {
                "ok": True,
                "changed": True,
                "dry_run": False,
                "pass_id": "p1",
                "scope": "sample",
                "sample_id": "s1",
                "epoch": 1,
            },
            {
                "ok": True,
                "pass_id": "p1",
                "scope": "sample",
                "sample_id": "s1",
                "epoch": 1,
                "running": False,
                "progress": {"scored": 1, "failed": 0, "unscored": 0, "total": 1},
                "result": {
                    "counts": {},
                    "samples": [
                        {
                            "sample_id": "s1",
                            "epoch": 1,
                            "disposition": "in_flight",
                            "outcome": "scored",
                            "scores": {"match": 1.0},
                            "held_seconds": 3.2,
                        }
                    ],
                    "metrics": None,
                    "interim": True,
                },
            },
        ]
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "Interim score recorded — match=1.0 (held 3.2s)" in result.output
    assert "keeps running" in result.output


def test_sample_score_no_wait_returns_start_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": True,
            "dry_run": False,
            "pass_id": "p1",
            "scope": "sample",
            "sample_id": "s1",
            "epoch": 1,
            "targeted": {
                "in_flight": 1,
                "completed_unscored": 0,
                "completed_scored": 0,
                "skipped": 0,
            },
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--no-wait", "--json"]
    )
    assert result.exit_code == 0, result.output
    # one POST, no polling
    assert spy.paths == ["/evals/eval_aaa111/sample/score"]
    payload = json.loads(result.stdout)
    assert payload["applied"] is True
    assert payload["detail"]["pass_id"] == "p1"


def test_sample_score_status_polls_without_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--status is the poll-only follow-up: GETs only, never a POST."""
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    monkeypatch.setattr("inspect_ai._cli.ctl._sample._SAMPLE_SCORE_POLL_INTERVAL", 0)
    spy = _SequenceSpy(
        [
            {
                "ok": True,
                "pass_id": "p1",
                "scope": "sample",
                "sample_id": "s1",
                "epoch": 1,
                "running": True,
                "progress": {"scored": 0, "failed": 0, "unscored": 0, "total": 1},
            },
            {
                "ok": True,
                "pass_id": "p1",
                "scope": "sample",
                "sample_id": "s1",
                "epoch": 1,
                "running": False,
                "progress": {"scored": 0, "failed": 0, "unscored": 1, "total": 1},
                "result": {
                    "counts": {},
                    "samples": [
                        {
                            "sample_id": "s1",
                            "epoch": 1,
                            "disposition": "in_flight",
                            "outcome": "did_not_park",
                            "scores": {},
                            "reason": "sample did not park within the hold timeout",
                        }
                    ],
                    "metrics": None,
                    "interim": True,
                },
            },
        ]
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--status", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/score"] * 2
    assert spy.mutates == [None, None]
    assert "Not scored (did_not_park)" in result.output
    assert "hold timeout" in result.output


def test_sample_score_status_no_wait_single_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    snapshot = {
        "ok": True,
        "pass_id": "p1",
        "scope": "sample",
        "sample_id": "s1",
        "epoch": 1,
        "running": True,
        "progress": {"scored": 0, "failed": 0, "unscored": 0, "total": 1},
    }
    spy = _SequenceSpy([snapshot])
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "score", "aaa111", "s1", "--status", "--no-wait", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/score"]
    assert spy.mutates == [None]
    assert json.loads(result.stdout) == snapshot


def test_sample_score_status_renders_rowless_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass interrupted before producing its row renders a single label.

    With no row, the outcome falls back to "not scored" — the renderer must
    not double it as "Not scored (not scored)".
    """
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    spy = _SequenceSpy(
        [
            {
                "ok": True,
                "pass_id": "p1",
                "scope": "sample",
                "sample_id": "s1",
                "epoch": 1,
                "running": False,
                "interrupted": "the pass was cancelled (attempt superseded)",
                "result": {
                    "counts": {},
                    "samples": [],
                    "metrics": None,
                    "interim": True,
                },
            }
        ]
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "score", "aaa111", "s1", "--status", "--no-wait", "--no-terse"],
    )
    assert result.exit_code == 0, result.output
    assert "Not scored — no result row was produced." in result.output
    assert "(not scored)" not in result.output
    assert "pass interrupted" in result.output


def test_sample_score_status_rejects_dry_run() -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--status", "--dry-run"]
    )
    assert result.exit_code == 2
    assert "--status" in result.stderr and "--dry-run" in result.stderr


def test_sample_score_blocked_by_other_pass_reports_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running pass with a different scope is reported, never joined."""
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": False,
            "dry_run": False,
            "pass_id": "task-pass",
            "scope": "task",
            "reason": "a scoring pass is already running for this task",
            "progress": {"scored": 1, "failed": 0, "unscored": 0, "total": 3},
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    # exactly one request: the blocked start is not followed by polling
    assert spy.paths == ["/evals/eval_aaa111/sample/score"]
    assert "already running" in result.output
    assert "was not scored" in result.output
    assert "inspect ctl task score --status" in result.output

    # the terse line carries the not-scored hint too (scripted loops read it)
    terse = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--terse"]
    )
    assert terse.exit_code == 0, terse.output
    assert "was not scored" in terse.output


def test_sample_score_blocked_json_target_names_requested_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blocked start's envelope target is the requested sample, not the blocker's."""
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": False,
            "dry_run": False,
            "pass_id": "other-pass",
            "scope": "sample",
            "sample_id": "other-sample",
            "epoch": 2,
            "reason": (
                "a sample-scoped scoring pass (sample other-sample, epoch 2) "
                "is already running for this task"
            ),
            "progress": {"scored": 0, "failed": 0, "unscored": 0, "total": 1},
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["applied"] is False
    assert payload["target"]["sample_id"] == "s1"
    assert payload["target"]["epoch"] == 1


def test_task_score_blocked_by_sample_pass_reports_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`task score` never joins a sample-scoped pass (one sample, no metrics)."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": False,
            "dry_run": False,
            "pass_id": "sample-pass",
            "scope": "sample",
            "sample_id": "s7",
            "epoch": 2,
            "reason": (
                "a sample-scoped scoring pass (sample s7, epoch 2) is "
                "already running for this task"
            ),
            "progress": {"scored": 0, "failed": 0, "unscored": 0, "total": 1},
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["task", "score", "--no-terse"])
    assert result.exit_code == 0, result.output
    # exactly one request — no join, no polling of someone else's pass
    assert spy.paths == ["/tasks/aaa111/score"]
    assert "sample-scoped" in result.output and "s7" in result.output
    assert "joined" not in result.output


def test_task_score_status_labels_sample_scoped_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sample-scoped pass is labeled, not rendered as a task-wide result."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    spy = _SequenceSpy(
        [
            {
                "ok": True,
                "pass_id": "sample-pass",
                "scope": "sample",
                "sample_id": "s7",
                "epoch": 2,
                "running": False,
                "progress": {"scored": 1, "failed": 0, "unscored": 0, "total": 1},
                "result": {
                    "counts": {},
                    "samples": [
                        {
                            "sample_id": "s7",
                            "epoch": 2,
                            "disposition": "in_flight",
                            "outcome": "scored",
                            "scores": {"match": 1.0},
                        }
                    ],
                    "metrics": None,
                    "interim": True,
                },
            }
        ]
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["task", "score", "--status", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "sample-scoped pass" in result.output
    assert "s7" in result.output


def test_sample_score_joins_own_running_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeat for the same sample joins its running pass and polls it."""
    _patch_surface(monkeypatch, [_single_epoch_summary()])
    monkeypatch.setattr("inspect_ai._cli.ctl._sample._SAMPLE_SCORE_POLL_INTERVAL", 0)
    joined = {
        "ok": True,
        "changed": False,
        "dry_run": False,
        "pass_id": "p1",
        "scope": "sample",
        "sample_id": "s1",
        "epoch": 1,
        "reason": "a scoring pass is already running for this task",
        "progress": {"scored": 0, "failed": 0, "unscored": 0, "total": 1},
    }
    final = {
        "ok": True,
        "pass_id": "p1",
        "scope": "sample",
        "sample_id": "s1",
        "epoch": 1,
        "running": False,
        "progress": {"scored": 1, "failed": 0, "unscored": 0, "total": 1},
        "result": {
            "counts": {},
            "samples": [
                {
                    "sample_id": "s1",
                    "epoch": 1,
                    "disposition": "in_flight",
                    "outcome": "scored",
                    "scores": {"match": 1.0},
                    "held_seconds": 1.5,
                }
            ],
            "metrics": None,
            "interim": True,
        },
    }
    spy = _SequenceSpy([joined, final])
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "score", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "joined already-running pass p1" in result.output
    assert "Interim score recorded — match=1.0" in result.output


def test_sample_cancel_cancel_action_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "sample_id": "s1", "epoch": 1, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "cancel", "aaa111", "s1", "--action", "cancel", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [{"sample_id": "s1", "epoch": 1, "action": "cancel"}]
    assert json.loads(result.stdout)["applied"] is True


def test_sample_cancel_rejects_unknown_action() -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "cancel", "aaa111", "s1", "--action", "explode"]
    )
    assert result.exit_code == 2
    assert "explode" in result.stderr


def test_sample_cancel_tool_call_sends_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": True,
            "tool_call_id": "tc1",
            "function": "bash",
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        [
            "sample",
            "cancel-tool-call",
            "aaa111",
            "s1",
            "--tool-call-id",
            "tc1",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/cancel-tool-call"]
    assert spy.params == [{"sample_id": "s1", "epoch": 1, "tool_call_id": "tc1"}]
    payload = json.loads(result.stdout)
    assert payload["target"]["sample_id"] == "s1"
    assert payload["applied"] is True
    assert payload["detail"]["tool_call_id"] == "tc1"

    # without --tool-call-id the param is omitted (server-side sole-pending
    # fallback), not sent as an empty value
    ok = cli_runner().invoke(
        ctl_command, ["sample", "cancel-tool-call", "aaa111", "s1", "--json"]
    )
    assert ok.exit_code == 0, ok.output
    assert spy.params[-1] == {"sample_id": "s1", "epoch": 1}


def test_sample_cancel_tool_call_requires_epoch_when_multi_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A defaulted epoch on a multi-epoch task resolves to a different sample."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 3
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "cancel-tool-call", "aaa111", "s1"]
    )
    assert result.exit_code == 1
    assert "pass EPOCH explicitly" in result.stderr
    assert spy.paths == []  # nothing was sent

    # ...and an explicit epoch goes through
    ok = cli_runner().invoke(
        ctl_command, ["sample", "cancel-tool-call", "aaa111", "s1", "2"]
    )
    assert ok.exit_code == 0, ok.output
    assert spy.params == [{"sample_id": "s1", "epoch": 2}]


def test_sample_cancel_tool_call_human_output_sanitizes_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tool-call ids/functions are model-generated — no forged lines.

    The changed message interpolates the id and function from the wire; a
    newline smuggled into either must flatten rather than print a line of
    its own at column 0. The no-op path's pending listing is likewise
    flattened.
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http._request_json",
        lambda *a, **k: {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": True,
            "tool_call_id": "tc\nFORGED",
            "function": "bash",
        },
    )
    result = cli_runner().invoke(
        ctl_command, ["sample", "cancel-tool-call", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "Cancel requested for tool call" in result.output
    assert "FORGED" in result.output
    assert not any(line.startswith("FORGED") for line in result.output.splitlines())

    # the honest no-op names the reason and lists the pending calls
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http._request_json",
        lambda *a, **k: {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": False,
            "reason": "no pending tool call with that id",
            "pending": [{"id": "tc\nFORGED2", "function": "bash"}],
        },
    )
    noop = cli_runner().invoke(
        ctl_command, ["sample", "cancel-tool-call", "aaa111", "s1", "--no-terse"]
    )
    assert noop.exit_code == 0, noop.output
    assert "Nothing to do — no pending tool call with that id" in noop.output
    assert "Pending:" in noop.output
    assert not any(line.startswith("FORGED2") for line in noop.output.splitlines())

    # the zero-pending no-op surfaces the activity redirect (where the sample
    # is actually stuck) in human output; the detail is model-influenceable
    # and must flatten
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http._request_json",
        lambda *a, **k: {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": False,
            "reason": "no pending tool calls",
            "activity": {
                "type": "model",
                "count": 1,
                "started_at": 0.0,
                "detail": "mockllm/model\nFORGED3",
            },
        },
    )
    zero = cli_runner().invoke(
        ctl_command, ["sample", "cancel-tool-call", "aaa111", "s1", "--no-terse"]
    )
    assert zero.exit_code == 0, zero.output
    assert "Nothing to do — no pending tool calls" in zero.output
    assert "Sample activity: model (mockllm/model" in zero.output
    assert not any(line.startswith("FORGED3") for line in zero.output.splitlines())


def test_sample_requeue_defaults_epoch_for_single_epoch_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "sample_id": "s1", "epoch": 1, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/requeue"]
    assert spy.params == [{"sample_id": "s1", "epoch": 1}]
    payload = json.loads(result.stdout)
    assert payload["target"]["sample_id"] == "s1"
    assert payload["target"]["epoch"] == 1
    assert payload["applied"] is True


def test_sample_requeue_requires_epoch_when_multi_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A defaulted epoch on a multi-epoch task resolves to a different sample."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 3
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(ctl_command, ["sample", "requeue", "aaa111", "s1"])
    assert result.exit_code == 1
    assert "pass EPOCH explicitly" in result.stderr
    assert spy.paths == []  # nothing was sent

    # ...and an explicit epoch goes through
    ok = cli_runner().invoke(ctl_command, ["sample", "requeue", "aaa111", "s1", "2"])
    assert ok.exit_code == 0, ok.output
    assert spy.params == [{"sample_id": "s1", "epoch": 2}]


def test_sample_requeue_dry_run_and_human_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": True,
            "dry_run": True,
            "resume_from_checkpoint": True,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "--dry-run", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [{"sample_id": "s1", "epoch": 1, "dry_run": True}]
    assert "Would requeue" in result.stdout
    assert "resume from its checkpoint" in result.stdout


def test_sample_requeue_noop_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": False,
            "status": "queued",
            "reason": "a re-run is already pending",
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "Nothing to do" in result.stdout
    assert "a re-run is already pending" in result.stdout

    # in the terse line the no-op names its target — a loop's outcome lines
    # stay attributable without the header (the full no-op leans on it)
    terse = cli_runner().invoke(ctl_command, ["sample", "requeue", "aaa111", "s1"])
    assert terse.exit_code == 0, terse.output
    assert terse.stdout == (
        "requeue t1/s1 (epoch 1): no-op — a re-run is already pending\n"
    )


def test_sample_requeue_uncancel_reason_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The un-cancel accept renders its reason, not the resume clause.

    An un-cancelled sample never ran and its parked coroutine keeps its
    place at the queue, so "re-run from the back of the sample queue" would
    misdescribe it on both counts (design/ctl/queued-sample-cancel.md).
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    reason = "cancel-before-start withdrawn — the sample will run when it gets a slot"
    spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": True,
            "status": "pending",
            "reason": reason,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)

    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert f"Requeue accepted for sample s1 (epoch 1) — {reason}." in result.stdout
    assert "back of the sample queue" not in result.stdout

    terse = cli_runner().invoke(ctl_command, ["sample", "requeue", "aaa111", "s1"])
    assert terse.exit_code == 0, terse.output
    assert terse.stdout == f"requeue t1/s1 (epoch 1): {reason}\n"


def test_sample_requeue_multiple_pairs_bulk_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Several SID EPOCH pairs post one requeue each and report per-sample results."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 3  # explicit epochs: the multi-epoch gate never fires
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "requeue", "aaa111", "s1", "2", "s2", "3", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == ["/evals/eval_aaa111/sample/requeue"] * 2
    assert spy.params == [
        {"sample_id": "s1", "epoch": 2},
        {"sample_id": "s2", "epoch": 3},
    ]
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert payload["requested"] == 2 and payload["applied"] == 2
    assert [r["sample_id"] for r in payload["results"]] == ["s1", "s2"]
    assert all(r["applied"] for r in payload["results"])


def test_sample_requeue_pairs_require_integer_epoch() -> None:
    """A bare id list is ambiguous under the fail-closed epoch rule."""
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "s2"]
    )
    assert result.exit_code == 2
    assert "EPOCH" in result.stderr


def test_sample_requeue_odd_pair_tokens_rejected() -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "2", "s2"]
    )
    assert result.exit_code == 2
    assert "pairs" in result.stderr


def test_sample_requeue_errored_excludes_explicit_targets() -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "--errored"]
    )
    assert result.exit_code == 2
    assert "mutually exclusive" in result.stderr


def test_sample_requeue_requires_targets_or_errored() -> None:
    result = cli_runner().invoke(ctl_command, ["sample", "requeue", "aaa111"])
    assert result.exit_code == 2
    assert "--errored" in result.stderr


def test_sample_requeue_errored_sweeps_currently_errored_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--errored requeues each error-status sample with the listing's epoch."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 3
    _patch_surface(
        monkeypatch,
        [summary],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="error", error="boom"),
                _sample_row("s2", status="error", error="boom", epoch=2),
                # retried-and-now-running: listed by `sample errors`, not swept
                _sample_row("s3", status="running", retries=1),
                _sample_row("s4", status="completed"),
            ]
        },
    )
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "--errored", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert spy.params == [
        {"sample_id": "s1", "epoch": 1},
        {"sample_id": "s2", "epoch": 2},
    ]
    payload = json.loads(result.stdout)
    assert payload["requested"] == 2 and payload["applied"] == 2


def test_sample_requeue_errored_dry_run_human_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(
        monkeypatch,
        [summary],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="error", error="boom"),
                _sample_row("s2", status="error", error="boom"),
            ]
        },
    )
    spy = _RequestSpy({"ok": True, "changed": True, "dry_run": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "requeue", "aaa111", "--errored", "--dry-run", "--no-terse"],
    )
    assert result.exit_code == 0, result.output
    assert all(params.get("dry_run") is True for params in spy.params)
    assert result.stdout.count("Would requeue sample") == 2
    assert "Would requeue 2 of 2 samples." in result.stdout


def test_sample_requeue_errored_sweep_terse_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep honors terse (the runner's non-TTY stdout is the default)."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(
        monkeypatch,
        [summary],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="error", error="boom"),
                _sample_row("s2", status="error", error="boom"),
            ]
        },
    )
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "--errored"]
    )
    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line]
    assert len(lines) == 2
    assert all(line.startswith("requeue sample s") for line in lines)
    assert all("accepted — will" in line for line in lines)
    assert "Task:" not in result.stdout  # no header in terse mode


def test_sample_requeue_errored_sweep_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summary = _full_summary("aaa111", "t1")
    _patch_surface(
        monkeypatch,
        [summary],
        samples_by_eval={"eval_aaa111": [_sample_row("s1", status="completed")]},
    )
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "--errored"]
    )
    assert result.exit_code == 0, result.output
    assert spy.paths == []  # nothing was sent
    assert "(no errored samples to requeue)" in result.stdout

    as_json = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "--errored", "--json"]
    )
    assert as_json.exit_code == 0, as_json.output
    payload = json.loads(as_json.stdout)
    assert payload["requested"] == 0 and payload["results"] == []


def test_sample_requeue_errored_aborts_on_row_without_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing row missing its epoch aborts the sweep before any post.

    Pins the fail-closed invariant: no epoch is ever defaulted, and the
    abort happens while building the pairs — even rows with valid epochs
    ahead of the bad one are never posted.
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 3
    _patch_surface(
        monkeypatch,
        [summary],
        samples_by_eval={
            "eval_aaa111": [
                _sample_row("s1", status="error", error="boom"),
                _sample_row("s2", status="error", error="boom", epoch=None),
            ]
        },
    )
    spy = _RequestSpy({"ok": True, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "--errored"]
    )
    assert result.exit_code != 0
    assert spy.paths == []  # nothing was posted, including the valid s1 row
    assert "'s2'" in result.stderr and "no epoch" in result.stderr

    as_json = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "--errored", "--json"]
    )
    assert as_json.exit_code != 0
    assert spy.paths == []
    assert json.loads(as_json.stdout)["error"]["kind"] == "invalid_response"


def test_sample_requeue_bulk_reports_mixed_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A per-sample rejection or no-op is reported and the sweep continues."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])

    def respond(socket_path: str, path: str, **kwargs: Any) -> dict[str, Any]:
        sample_id = (kwargs.get("params") or {})["sample_id"]
        if sample_id == "s2":
            # build the message from the real prefix helper and the caller's
            # actual ``what`` so a format drift breaks the literal
            # assertions below instead of hiding
            raise _CtlFailure(
                "http_error",
                _failure_prefix("update", kwargs["what"]) + "sample completed",
                status=409,
            )
        if sample_id == "s3":
            return {
                "ok": True,
                "changed": False,
                "reason": "a re-run is already pending",
            }
        return {"ok": True, "sample_id": sample_id, "epoch": 1, "changed": True}

    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", respond)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "requeue", "aaa111", "s1", "1", "s2", "1", "s3", "1", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["requested"] == 3 and payload["applied"] == 1
    by_id = {r["sample_id"]: r for r in payload["results"]}
    assert by_id["s1"]["applied"] is True
    assert by_id["s2"]["applied"] is False
    assert by_id["s2"]["error"]["status"] == 409
    # the full error-object shape, matching the top-level error envelope,
    # with the message kept self-contained (prefix and all)
    assert set(by_id["s2"]["error"]) == {"kind", "exception", "message", "status"}
    assert (
        by_id["s2"]["error"]["message"]
        == "Failed to update requeue of sample s2: sample completed"
    )
    assert by_id["s3"]["applied"] is False
    assert by_id["s3"]["detail"]["reason"] == "a re-run is already pending"

    human = cli_runner().invoke(
        ctl_command,
        ["sample", "requeue", "aaa111", "s1", "1", "s2", "1", "s3", "1", "--no-terse"],
    )
    assert human.exit_code == 0, human.output
    assert "Requeue accepted for sample s1 (epoch 1)" in human.stdout
    # the human line drops the transport prefix that restates the label
    assert "Rejected sample s2 (epoch 1) — sample completed" in human.stdout
    assert "Failed to update requeue" not in human.stdout
    assert "Nothing to do for sample s3 (epoch 1)" in human.stdout
    assert "Requeued 1 of 3 samples (1 no-op, 1 rejected)." in human.stdout


def test_sample_requeue_bulk_rejection_reported_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded rejection appears only in the stdout report, not on stderr.

    Runs the real ``_request_json`` (the tests above mock it away, which is
    exactly how the double print escaped them): without ``echo_failures=
    False`` every rejection would also surface as transport stderr narration
    ("Failed to update requeue of sample ..."), printing each failure twice
    in a terminal.
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 2
    _patch_surface(monkeypatch, [summary])

    def respond(socket_path: str, path: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            409,
            json={"error": "task already finished"},
            request=httpx.Request("POST", f"http://localhost{path}"),
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._http._get_response_with_retry", respond)
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "requeue", "aaa111", "s1", "1", "s2", "2", "--no-terse"],
    )
    assert result.exit_code == 0, result.output
    assert "Rejected sample s1 (epoch 1) — task already finished" in result.stdout
    assert "Rejected sample s2 (epoch 2) — task already finished" in result.stdout
    assert "Requeued 0 of 2 samples (2 rejected)." in result.stdout
    assert "Failed to update requeue" not in result.stderr


def test_sample_requeue_bulk_abort_still_reaches_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An aborting failure is echoed to stderr exactly once despite the suppression.

    With ``echo_failures=False`` the sweep owns the echo for failures it
    re-raises — a router 404 (older server without the endpoint) must still
    reach the user, and only once.
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])

    def respond(socket_path: str, path: str, **kwargs: Any) -> httpx.Response:
        # FastAPI's stock router 404 (no {"error": ...} body) — see _handler_404
        return httpx.Response(
            404,
            json={"detail": "Not Found"},
            request=httpx.Request("POST", f"http://localhost{path}"),
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._http._get_response_with_retry", respond)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "1", "s2", "1"]
    )
    assert result.exit_code == 1
    assert result.stderr.count(_REQUEUE_ROUTE_MISSING) == 1


def test_sample_requeue_bulk_aborts_on_missing_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older server without the endpoint fails the sweep once, not per sample."""
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    calls: list[str] = []

    def respond(socket_path: str, path: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((kwargs.get("params") or {})["sample_id"])
        # the missing_route flag is what _request_json sets on a router 404
        # (vs an entity 404) — the sweep aborts on the flag, not the message
        raise _CtlFailure(
            "not_found", _REQUEUE_ROUTE_MISSING, status=404, missing_route=True
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", respond)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "1", "s2", "1"]
    )
    assert result.exit_code == 1
    assert calls == ["s1"]


def test_sample_cancel_noop_human_output(monkeypatch: pytest.MonkeyPatch) -> None:
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": False,
            "status": "completed",
            "reason": "sample already finished",
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "cancel", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "already finished" in result.stdout
    assert "status: completed" in result.stdout


def test_sample_cancel_queued_reason_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """The queued cancel rows render their reason, not the generic outcome.

    "It will be recorded as cancelled" would misdescribe a sample that never
    runs (design/ctl/queued-sample-cancel.md), so the accept renders the
    server's reason; the "already cancelled" repeat renders its reason too
    (only the already-finished row gets the status-suffixed message).
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    reason = "cancelled before start — removed from the queue"
    spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": True,
            "status": "cancelled",
            "reason": reason,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)

    args = ["sample", "cancel", "aaa111", "s1", "--action", "cancel"]
    result = cli_runner().invoke(ctl_command, args + ["--no-terse"])
    assert result.exit_code == 0, result.output
    assert f"Cancelled sample s1 (epoch 1) — {reason}." in result.stdout
    assert "will be recorded as cancelled" not in result.stdout

    terse = cli_runner().invoke(ctl_command, args)
    assert terse.exit_code == 0, terse.output
    assert terse.stdout == f"cancel t1/s1 (epoch 1): {reason}\n"

    # under --dry-run the server sends a conditional-tense reason, so the
    # "Would cancel …" line doesn't embed a past-tense mutation
    dry_reason = (
        "the sample would be cancelled before it starts and removed from the queue"
    )
    dry_spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "dry_run": True,
            "changed": True,
            "status": "cancelled",
            "reason": dry_reason,
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", dry_spy)
    dry = cli_runner().invoke(ctl_command, args + ["--dry-run", "--no-terse"])
    assert dry.exit_code == 0, dry.output
    assert f"Would cancel sample s1 (epoch 1) — {dry_reason}." in dry.stdout

    noop_spy = _RequestSpy(
        {
            "ok": True,
            "sample_id": "s1",
            "epoch": 1,
            "changed": False,
            "status": "cancelled",
            "reason": "already cancelled",
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", noop_spy)
    noop = cli_runner().invoke(ctl_command, args + ["--no-terse"])
    assert noop.exit_code == 0, noop.output
    assert "Nothing to do — sample s1 (epoch 1): already cancelled." in noop.stdout
    assert "has already finished" not in noop.stdout

    terse_noop = cli_runner().invoke(ctl_command, args)
    assert terse_noop.exit_code == 0, terse_noop.output
    assert terse_noop.stdout == "cancel t1/s1 (epoch 1): no-op — already cancelled\n"


def test_sample_mutation_terse_default_and_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated mutations read as one `verb target: outcome` line each.

    The runner's captured stdout is not a TTY, so the terse default applies
    (issue #160: 44 requeues in a loop should be 44 scannable lines, not 44
    task-status banners); an explicit --terse forces the same line and
    --json still wins over it.
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy({"ok": True, "sample_id": "s1", "epoch": 1, "changed": True})
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)

    requeue = cli_runner().invoke(ctl_command, ["sample", "requeue", "aaa111", "s1"])
    assert requeue.exit_code == 0, requeue.output
    assert requeue.stdout == (
        "requeue t1/s1 (epoch 1): accepted — will re-run from the back of "
        "the sample queue\n"
    )

    cancel = cli_runner().invoke(
        ctl_command, ["sample", "cancel", "aaa111", "s1", "--terse"]
    )
    assert cancel.exit_code == 0, cancel.output
    assert cancel.stdout == (
        "cancel t1/s1 (epoch 1): requested — will be scored on the work done so far\n"
    )

    as_json = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "--terse", "--json"]
    )
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.stdout)["applied"] is True


def test_use_terse_resolves_by_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither --terse nor --no-terse given resolves by stdout TTY-ness."""
    from inspect_ai._cli.ctl._group import _use_terse

    class _Stream:
        def __init__(self, tty: bool) -> None:
            self._tty = tty

        def isatty(self) -> bool:
            return self._tty

    monkeypatch.setattr("sys.stdout", _Stream(tty=True))
    assert _use_terse(None) is False
    assert _use_terse(True) is True

    monkeypatch.setattr("sys.stdout", _Stream(tty=False))
    assert _use_terse(None) is True
    assert _use_terse(False) is False


def test_log_flush_terse_line(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._post_flush", lambda *a, **k: {"flushed": 2}
    )
    result = cli_runner().invoke(ctl_command, ["task", "log-flush"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "log-flush t1: applied — flushed 2 samples\n"

    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._post_flush", lambda *a, **k: {"flushed": 0}
    )
    noop = cli_runner().invoke(ctl_command, ["task", "log-flush"])
    assert noop.exit_code == 0, noop.output
    assert noop.stdout == "log-flush t1: no-op — no buffered samples\n"


def test_config_set_terse_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """A terse config set reports the requested knobs, not the whole view."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_limits(
        monkeypatch, buffer={"log_buffer": 10, "pending": 0, "log_shared": None}
    )
    result = cli_runner().invoke(ctl_command, ["config", "--max-samples", "3"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "config t1: applied — max_samples=3\n"

    dry = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--dry-run"]
    )
    assert dry.exit_code == 0, dry.output
    assert dry.stdout == "config t1: dry-run — max_samples=3\n"

    # --model narrows a connections retune — the line must say so
    modeled = cli_runner().invoke(
        ctl_command, ["config", "--max-connections", "9", "--model", "gpt-4"]
    )
    assert modeled.exit_code == 0, modeled.output
    assert modeled.stdout == (
        "config t1: applied — max_connections=9 (models matching 'gpt-4')\n"
    )


def test_config_set_terse_keeps_warnings_and_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The terse `applied` claim stays honest.

    Warnings and the process-scope blast-radius note survive as extra lines.
    """
    _patch_surface(
        monkeypatch, [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")]
    )
    _stub_limits(monkeypatch)
    result = cli_runner().invoke(ctl_command, ["config", "--max-sandboxes", "4"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "config pid 7: applied — max_sandboxes=4"
    assert any(
        line.startswith("note: ") and "--max-sandboxes" in line for line in lines[1:]
    )


def test_config_view_ignores_terse(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pure view renders the full config block — terse covers only a set."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_limits(
        monkeypatch, buffer={"log_buffer": 10, "pending": 0, "log_shared": None}
    )
    result = cli_runner().invoke(ctl_command, ["config", "--terse"])
    assert result.exit_code == 0, result.output
    assert "config:" in result.stdout
    assert "max samples [task]:" in result.stdout


def test_print_config_process_scope_shows_buffer_placeholder(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The process-level view points at the per-task buffer knobs.

    Mirrors the max_samples placeholder, so `ctl config` in a multi-task
    process never silently omits them.
    """
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "target": {"scope": "process", "task_id": None, "task": None},
            "dry_run": False,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "log buffer [task]:          per task (pass a task to view/set)" in out
    assert "shared sync [task]:         per task (pass a task to view/set)" in out


def test_resolve_scope_siblings_counts_active_only() -> None:
    """Completed eval-set siblings don't inflate the blast-radius count."""
    from inspect_ai._cli.ctl._mutate import _resolve_scope

    summaries = [
        _full_summary("aaa111", "t1", status="running"),
        _full_summary("bbb222", "t2", status="completed"),
    ]
    scope = _resolve_scope([], summaries, "aaa111")
    assert scope is not None
    assert scope.siblings == 1  # the completed sibling is excluded
    assert scope.pid == 7  # carried for the busy-escalation pointer


def test_resolve_scope_queued_task_is_reached_but_not_a_default_target() -> None:
    """Queued tasks count in the blast radius but are not the default target."""
    from inspect_ai._cli.ctl._mutate import _resolve_scope

    summaries = [
        _full_summary("aaa111", "t1", status="running"),
        _full_summary("bbb222", "t2", status="queued"),
        _full_summary("ccc333", "t3", status="completed"),
    ]
    default = _resolve_scope([], summaries, None, per_task_option="--max-samples")
    assert default is not None
    assert default.task_id == "aaa111"  # the sole running task
    assert default.siblings == 2  # the running and the queued task
    named = _resolve_scope([], summaries, "bbb222")
    assert named is not None
    assert named.task_id == "bbb222"
    assert named.siblings == 2  # the queued target is counted once


def test_resolve_scope_sole_queued_task_resolves_to_process_scope() -> None:
    """A task that has not started is not a default target, even when alone."""
    from inspect_ai._cli.ctl._mutate import _resolve_scope

    queued = [_full_summary("aaa111", "t1", status="queued")]
    scope = _resolve_scope([], queued, None)
    assert scope is not None
    assert scope.task_id is None  # process scope
    assert scope.siblings == 1
    with pytest.raises(click.exceptions.Exit):
        _resolve_scope([], queued, None, per_task_option="--max-samples")
    # an explicit selector still targets the queued task
    named = _resolve_scope([], queued, "t1")
    assert named is not None and named.task_id == "aaa111"
    # a completed task stays the fallback default beside a queued one
    beside_completed = _resolve_scope(
        [], [*queued, _full_summary("bbb222", "t2", status="completed")], None
    )
    assert beside_completed is not None and beside_completed.task_id == "bbb222"
    # the completed target and the queued task a process-wide change reaches
    assert beside_completed.siblings == 2


def test_resolve_scope_queued_only_second_process_makes_default_ambiguous(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A process listing only queued tasks still counts in process selection.

    Without TASK, a running task in one process and a queued task in another
    are ambiguous; naming the running task resolves it.
    """
    from inspect_ai._cli.ctl._mutate import _resolve_scope

    rows = [
        _full_summary("aaa111", "t1", pid=7),
        _full_summary("bbb222", "t2", pid=8, status="queued"),
    ]
    with pytest.raises(click.exceptions.Exit):
        _resolve_scope([], rows, None)
    assert "Multiple processes are running" in capsys.readouterr().err
    named = _resolve_scope([], rows, "t1")
    assert named is not None and named.task_id == "aaa111"
    assert named.socket_path == "/tmp/7.sock"


def test_config_process_knob_notes_queued_task_beside_completed_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed default target with a queued task still gets the process note."""
    _patch_surface(
        monkeypatch,
        [
            _full_summary("aaa111", "t1", status="completed"),
            _full_summary("bbb222", "t2", status="queued"),
        ],
    )
    _stub_limits(monkeypatch)
    result = cli_runner().invoke(
        ctl_command, ["config", "--max-connections", "5", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert any("process-wide" in note for note in payload["notes"])


def test_config_process_knob_with_sole_queued_task_targets_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process setting during startup goes to the process, not the queued task."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1", status="queued")])
    _stub_limits(monkeypatch)
    result = cli_runner().invoke(ctl_command, ["config", "--max-tasks", "2", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["target"]["scope"] == "process"
    task_knob = cli_runner().invoke(ctl_command, ["config", "--max-samples", "3"])
    assert task_knob.exit_code == 1
    assert "no task in this process has started yet" in task_knob.stderr


def test_config_process_knob_notes_queued_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process-wide retune with one running and one queued task notes its reach."""
    _patch_surface(
        monkeypatch,
        [
            _full_summary("aaa111", "t1", status="running"),
            _full_summary("bbb222", "t2", status="queued"),
        ],
    )
    _stub_limits(monkeypatch)
    result = cli_runner().invoke(
        ctl_command, ["config", "--max-connections", "5", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["target"]["task_id"] == "aaa111"
    assert any("process-wide" in note for note in payload["notes"])


def test_sample_list_unscoped_skips_busy_eval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy eval (listing retries exhausted) is skipped, not fatal.

    Mirrors the unreachable-skip: the fan-out opts into _ServerBusy so one
    busy sibling can't kill the whole listing and discard other evals' rows.
    """
    from inspect_ai._cli.ctl._http import _ServerBusy

    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
    )
    _patch_samples_unreachable_for(
        monkeypatch, "eval_aaa111", exc=_ServerBusy("no response after 2 attempts")
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [s["task_id"] for s in payload["samples"]] == ["bbb222"]
    assert "Skipping eval eval_aaa111" in result.stderr
    assert "try again shortly" in result.stderr


def test_sample_list_reads_evals_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unscoped `sample list` issues its per-eval reads together.

    One blocking read per eval in series is what made this command look hung
    on an eval set with many running tasks. Each fake read here parks until
    the *next* eval's read has completed, so the listing only finishes if
    every read is in flight at once, and the completion order is the reverse
    of the target order — which the rows must not inherit.
    """
    tasks = [_full_summary(f"aaa{i}", f"t{i}") for i in range(4)]
    _patch_surface(monkeypatch, tasks)
    state: dict[str, Any] = {}

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        if not state:
            # created up front, by whichever read runs first: a read parks on
            # its successor's event, which must therefore already exist
            state["done"] = [anyio.Event() for _ in tasks]
        index = int(eval_id.removeprefix("eval_aaa"))
        if index + 1 < len(tasks):
            await _await_sibling(state["done"][index + 1], f"the read for {eval_id}")
        state["done"][index].set()
        return _SamplesPage(as_of=200.0 - index, samples=[_sample_row(f"s{index}")])

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [s["sample_id"] for s in payload["samples"]] == ["s0", "s1", "s2", "s3"]
    assert [s["task_id"] for s in payload["samples"]] == [f"aaa{i}" for i in range(4)]
    # the envelope keeps the earliest per-eval as_of, so a later poll can't
    # skip changes that landed while a slower sibling read was still running
    assert payload["as_of"] == 197.0


def test_sample_list_caps_reads_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fan-out reads in bounded waves rather than opening one read per eval.

    A fan-out spans every task in the run, so "all at once" scales with the
    eval set: the reads all land on a server sharing the eval's single event
    loop, and a client that runs out of file descriptors reports the evals it
    could not reach as gone. The wave here is held open until it is full, so
    the test fails distinguishably if the cap is never reached (too serial)
    or exceeded (uncapped).
    """
    from inspect_ai._cli.ctl._http import _MAX_CONCURRENT_READS

    tasks = [
        _full_summary(f"aaa{i}", f"t{i}") for i in range(_MAX_CONCURRENT_READS + 2)
    ]
    _patch_surface(monkeypatch, tasks)
    state: dict[str, Any] = {"in_flight": 0, "peak": 0}

    async def fake_samples(
        socket_path: Any,
        eval_id: str,
        active_since: float | None = None,
        **kwargs: Any,
    ) -> _SamplesPage:
        if "full" not in state:
            state["full"] = anyio.Event()
        state["in_flight"] += 1
        state["peak"] = max(state["peak"], state["in_flight"])
        if state["in_flight"] == _MAX_CONCURRENT_READS:
            state["full"].set()
        try:
            with anyio.fail_after(2):
                await state["full"].wait()
        except TimeoutError:
            raise AssertionError(
                f"only {state['peak']} reads were ever in flight after 2s — "
                f"expected a full wave of {_MAX_CONCURRENT_READS}"
            ) from None
        state["in_flight"] -= 1
        return _SamplesPage(
            as_of=123.0,
            samples=[_sample_row(eval_id.removeprefix("eval_"))],
        )

    monkeypatch.setattr("inspect_ai._cli.ctl._fetch._fetch_samples_async", fake_samples)
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--all", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    # every target is still read — the cap paces the fan-out, it doesn't trim it
    assert [s["sample_id"] for s in payload["samples"]] == [t["task_id"] for t in tasks]
    assert state["peak"] == _MAX_CONCURRENT_READS


def test_sample_list_all_processes_busy_fails_honest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every process busy-skipped → an honest non-zero exit, not 'nothing running'.

    An alive-but-busy eval must never produce the 'No running evals' message
    (or an empty --json envelope with exit 0) that a polling agent would read
    as nothing-to-see.
    """
    _patch_surface(monkeypatch, [], busy_pids=[7])
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 1
    assert "No tasks visible" in result.stderr
    assert "pid 7 busy" in result.stderr
    assert "No running evals" not in result.output


def test_sample_events_all_processes_busy_fails_honest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All-busy `sample events` exits non-zero rather than emitting done:true.

    The empty done:true page would falsely end a polling loop for an eval
    whose events may live on the busy pid.
    """
    _patch_surface(monkeypatch, [], busy_pids=[7])
    result = cli_runner().invoke(
        ctl_command, ["sample", "events", "t1", "s1", "--json"]
    )
    assert result.exit_code == 1
    assert "No tasks visible" in result.stderr
    assert "done" not in result.stdout


def test_scoped_sample_not_found_names_busy_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scoped miss with a busy-skipped process qualifies the not-found error.

    The target may live on the busy process, so the bare 'No running task
    matching' would mislead; the error names the skipped pid instead.
    """
    _patch_surface(
        monkeypatch,
        [_full_summary("bbb222", "t2", pid=8)],
        servers=[_DiscServer(7), _DiscServer(8)],
        busy_pids=[7],
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "aaa111", "--json"])
    assert result.exit_code == 1
    assert "No running task matching 'aaa111'" in result.stderr
    assert "among responsive processes" in result.stderr
    assert "pid 7 busy" in result.stderr


def test_scoped_resolution_caveats_partial_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loose match with a busy-skipped process warns it may be incomplete.

    Name matches and short hand-typed id prefixes could collide with a task
    on the busy process, so they carry a stderr caveat; an exact id or a
    prefix of at least the truncated ``task list`` display length can't
    name a different task and stays quiet (the caveat must not cry wolf on
    the routine paste-a-truncated-id workflow).
    """
    task_id = "b7GzXqWm4KTepR2AhcVdNu"  # realistic 22-char shortuuid
    _patch_surface(
        monkeypatch,
        [_full_summary(task_id, "t2", pid=8)],
        samples_by_eval={f"eval_{task_id}": [_sample_row("s1")]},
        servers=[_DiscServer(7), _DiscServer(8)],
        busy_pids=[7],
    )
    runner = cli_runner()

    for loose_query in ("t2", task_id[:4]):
        result = runner.invoke(ctl_command, ["sample", "list", loose_query, "--json"])
        assert result.exit_code == 0, result.output
        assert "among responsive processes only" in result.stderr

    for unique_query in (task_id, task_id[:_SHORT_ID_LEN]):
        result = runner.invoke(ctl_command, ["sample", "list", unique_query, "--json"])
        assert result.exit_code == 0, result.output
        assert "among responsive processes only" not in result.stderr


def test_ambiguous_match_notes_busy_skipped_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ambiguity candidate table is qualified when discovery was partial.

    The busy pid may hold further (possibly the intended) candidates, so
    the table must not present itself as the complete match set.
    """
    _patch_surface(
        monkeypatch,
        [
            _full_summary("aaa111", "gpqa", pid=8),
            _full_summary("bbb222", "gpqa", pid=8),
        ],
        servers=[_DiscServer(7), _DiscServer(8)],
        busy_pids=[7],
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "gpqa", "--json"])
    assert result.exit_code == 1
    assert "matches multiple tasks" in result.stderr
    assert "candidates drawn from responsive processes only" in result.stderr


def test_keep_alive_retries_busy_timeout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """keep/release ride the narrated retrying policy (idempotent latches)."""
    import httpx

    from inspect_ai._cli.ctl._http import _request_json

    counter = _stub_httpx(
        monkeypatch,
        [httpx.ReadTimeout("slow"), {"ok": True, "keep_alive": True}],
    )
    body = _request_json(
        "/tmp/x.sock",
        "/keep",
        what="keep-alive for pid 7",
        not_found="unsupported",
        mutate="post",
        retry_mutation=True,
    )
    assert body == {"ok": True, "keep_alive": True}
    assert counter["posts"] == 2  # retried once, then succeeded
    assert "retrying" in capsys.readouterr().err


# --- --json error envelope ---------------------------------------------------


def _error_envelope(result: Any) -> dict[str, Any]:
    """Parse the `{"error": {...}}` stdout envelope of a failed --json run."""
    payload = json.loads(result.stdout)
    assert set(payload) == {"error"}
    error = payload["error"]
    # uniform shape: all four fields present on every failure
    assert set(error) == {"kind", "exception", "message", "status"}
    return dict(error)


def test_json_busy_failure_emits_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that exhausts its busy retries fails with a `busy` envelope.

    The starvation diagnosis (event loop busy — retry, don't declare the
    eval gone) must be a field an agent branches on, not a stderr regex.
    """
    import httpx

    from inspect_ai._cli.ctl._http import _REQUEST_ATTEMPTS

    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_DiscServer(7)]
    )
    _stub_httpx(monkeypatch, [httpx.ReadTimeout("slow")] * _REQUEST_ATTEMPTS)
    result = cli_runner().invoke(ctl_command, ["task", "list", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "busy"
    assert error["exception"] == "httpx.ReadTimeout"
    assert error["status"] is None
    assert "gave up" in error["message"]
    # the escalation pointer is stderr-only prose — never in the envelope
    assert "anomalies" not in error["message"]
    # the stderr narration is unchanged (it remains the human channel); the
    # pointer names the pid the read targeted rather than the bare verb
    assert "gave up" in result.stderr
    assert "inspect ctl process anomalies 7" in result.stderr


def test_json_all_busy_emits_busy_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The all-processes-busy exit carries the `busy` envelope on --json.

    Distinguishable from the empty success envelope (nothing running) by
    shape, and from 'gone' transport kinds by `kind` — a polling agent
    should retry shortly, not stop.
    """
    _patch_surface(monkeypatch, [], busy_pids=[7])
    result = cli_runner().invoke(ctl_command, ["sample", "list", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "busy"
    assert "pid 7 busy" in error["message"]
    assert "anomalies" not in error["message"]  # no teaching prose in envelopes


def test_json_not_found_selector_emits_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")], samples_by_eval={})
    result = cli_runner().invoke(ctl_command, ["sample", "list", "nope", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "not_found"
    assert "nope" in error["message"]
    assert error["exception"] is None
    assert error["status"] is None


def test_json_ambiguous_selector_envelope_carries_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ambiguity envelope message is self-contained (the table is stderr-only)."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "gpqa"), _full_summary("bbb222", "gpqa")],
        samples_by_eval={},
    )
    result = cli_runner().invoke(ctl_command, ["sample", "list", "gpqa", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "ambiguous"
    assert "aaa111" in error["message"] and "bbb222" in error["message"]


def test_json_http_404_envelope_carries_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [(404, {})])
    result = cli_runner().invoke(
        ctl_command, ["sample", "show", "aaa111", "s1", "--json"]
    )
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "not_found"
    assert error["status"] == 404
    assert "not found" in error["message"]


def test_json_scoped_unreachable_envelope_kind_connect_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scoped read against a vanished process reports the transport cause."""
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1"), _full_summary("bbb222", "t2")],
    )
    _patch_samples_unreachable_for(monkeypatch, "eval_aaa111")
    result = cli_runner().invoke(ctl_command, ["sample", "list", "aaa111", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "connect_error"
    assert error["exception"] == "httpx.ConnectError"
    assert "Failed to read samples for eval eval_aaa111" in error["message"]


def test_json_mutation_failure_emits_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutations get the same envelope shape as reads."""
    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [])
    result = cli_runner().invoke(ctl_command, ["process", "keep", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "not_found"
    assert "No running inspect processes found" in error["message"]


@pytest.mark.parametrize(
    ("kind", "exception", "status"),
    [
        ("connect_timeout", "httpx.ConnectTimeout", None),
        ("read_timeout", "httpx.ReadTimeout", None),
        ("http_error", "httpx.HTTPStatusError", 500),
        ("invalid_response", "json.JSONDecodeError", None),
    ],
)
def test_json_single_shot_mutation_envelope_kinds(
    kind: str,
    exception: str,
    status: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rest of the `kind` vocabulary, pinned through the single-shot path.

    `task log-flush` is a non-idempotent mutation (`_request_json` without
    `retry_mutation`), so a transport failure skips the retry loop and
    classifies directly via `_CtlFailure.from_exception` — the only path that
    can produce `connect_timeout`/`read_timeout`. Since `kind` is the closed
    vocabulary agents branch on, this pins the `_classify` isinstance
    ordering (`ConnectTimeout` before its `TimeoutException` base) plus the
    non-404 `http_error` and undecodable-body kinds.
    """
    import httpx

    failure_by_kind: dict[str, object] = {
        "connect_timeout": httpx.ConnectTimeout("connect timed out"),
        "read_timeout": httpx.ReadTimeout("slow"),
        "http_error": (500, {}),
        "invalid_response": json.JSONDecodeError("Expecting value", "<html>", 0),
    }
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    _stub_httpx(monkeypatch, [failure_by_kind[kind]])
    result = cli_runner().invoke(ctl_command, ["task", "log-flush", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == kind
    assert error["exception"] == exception
    assert error["status"] == status
    assert "Failed to update log-flush of task aaa111" in error["message"]


def test_json_invalid_cursor_emits_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")])
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "events", "aaa111", "s1", "--cursor", "12345", "--json"],
    )
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "invalid_request"
    assert "--since-time" in error["message"]


def test_json_version_gate_failure_emits_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The config version gates emit `invalid_request` envelopes on --json.

    Both gates (`_gate_strict_floor`, `_gate_provenance_support`) refuse
    before the PATCH is sent — a terminal failure like any other, so on
    --json the refusal must be the structured envelope, not stderr prose
    over an empty stdout (issue #69: the gates once raised a bare click
    ``Exit``, which `_structured_failures` passes through un-enveloped).
    """
    from inspect_ai._cli.ctl._knobs import _PROVENANCE_SINCE, _STRICT_SINCE

    def _no_patch(*args: Any, **kwargs: Any) -> _ConfigResult:
        raise AssertionError("the mutation must not be sent")

    monkeypatch.setattr("inspect_ai._cli.ctl._config._exec_limits", _no_patch)

    # strict-floor gate: any knob mutation against a pre-strict server
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=_STRICT_SINCE - 1)],
    )
    result = cli_runner().invoke(
        ctl_command, ["config", "--max-samples", "3", "--json"]
    )
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "invalid_request"
    assert "--max-samples" in error["message"]
    assert "No changes were applied" in error["message"]  # self-contained
    assert "pid 7 is running an older inspect" in result.stderr

    # provenance gate: explicit --author/--reason against a strict server
    # that predates provenance recording
    _patch_surface(
        monkeypatch,
        [_full_summary("aaa111", "t1")],
        servers=[_DiscServer(7, api_version=_PROVENANCE_SINCE - 1)],
    )
    result = cli_runner().invoke(
        ctl_command,
        ["config", "--max-samples", "3", "--reason", "why", "--json"],
    )
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "invalid_request"
    assert "--reason not supported" in error["message"]


def test_json_unexpected_exception_envelope_with_traceback_on_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unhandled exception still yields an envelope; the traceback stays on stderr."""

    def boom() -> list[Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", boom)
    result = cli_runner().invoke(ctl_command, ["task", "list", "--json"])
    assert result.exit_code == 1
    error = _error_envelope(result)
    assert error["kind"] == "internal"
    assert error["exception"] == "RuntimeError"
    assert error["message"] == "boom"
    assert "Traceback" in result.stderr


def test_human_failure_output_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without --json, failures keep stderr prose and an empty stdout."""
    _patch_surface(monkeypatch, [_full_summary("aaa111", "t1")], samples_by_eval={})
    result = cli_runner().invoke(ctl_command, ["sample", "list", "nope"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "No running task matching 'nope'" in result.stderr


def test_human_unexpected_exception_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without --json, an unhandled exception propagates as before."""

    def boom() -> list[Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", boom)
    result = cli_runner().invoke(ctl_command, ["task", "list"])
    assert result.exit_code != 0
    assert isinstance(result.exception, RuntimeError)


def test_no_bare_click_exit_in_ctl_error_sites() -> None:
    """Terminal ctl error sites must raise `_CtlFailure`, never a bare `Exit`.

    `_structured_failures` deliberately passes a plain click ``Exit``
    through un-enveloped (it is click control flow), so an error site
    raising one silently drops the --json error envelope — stderr prose
    over an empty stdout (issue #69: the config version gates did exactly
    that). Only `_failure.py` itself constructs the bare ``Exit`` (the
    internal-envelope path, after emitting).
    """
    import inspect_ai._cli.ctl as ctl_package

    package_dir = Path(ctl_package.__file__).parent
    offenders = [
        f"{path.name}:{lineno}"
        for path in sorted(package_dir.rglob("*.py"))
        if path.name != "_failure.py"
        for lineno, line in enumerate(path.read_text().splitlines(), start=1)
        if "click.exceptions.Exit(" in line
    ]
    assert not offenders, (
        "bare click Exit constructed outside _failure.py — raise _CtlFailure "
        f"(usually via _fail) so --json failures stay enveloped: {offenders}"
    )


def test_envelope_failures_rejects_runner_without_as_json() -> None:
    """Decorating a runner lacking `as_json` fails at import, not silently.

    Without the guard, such a runner would bind `as_json=False` for every
    call and quietly revert its command to unstructured failures.
    """
    from inspect_ai._cli.ctl._failure import _envelope_failures

    with pytest.raises(TypeError, match="as_json"):

        @_envelope_failures
        def _runner_without_flag(task: str) -> None:  # pragma: no cover
            pass


def test_resolve_scope_completed_target_counts_toward_siblings() -> None:
    """Naming a completed task doesn't suppress the blast-radius note.

    The named target counts even when completed — the retune reaches a
    *different* (active) task, which is exactly what the note exists to say.
    """
    from inspect_ai._cli.ctl._mutate import _resolve_scope

    summaries = [
        _full_summary("aaa111", "t1", status="completed"),
        _full_summary("bbb222", "t2", status="running"),
    ]
    scope = _resolve_scope([], summaries, "aaa111")
    assert scope is not None
    assert scope.siblings == 2  # running sibling + the named completed target


# --- process anomalies (client-side trace-file read) ------------------------


def _anomalous_records() -> list[dict[str, Any]]:
    """One running Model action, one cancelled Subprocess, one errored Sandbox."""
    start = 1000.0
    return [
        action_record("run1", "Model", "enter", detail="generate", start_time=start),
        action_record("can1", "Subprocess", "enter", detail="bash", start_time=start),
        action_record("can1", "Subprocess", "cancel", detail="bash", duration=5.0),
        action_record("err1", "Sandbox", "enter", detail="exec", start_time=start),
        action_record("err1", "Sandbox", "error", detail="exec", duration=7.0),
    ]


@pytest.fixture
def trace_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the ctl trace-file resolution at a per-test directory."""
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._process.inspect_trace_dir", lambda: tmp_path
    )
    return tmp_path


def test_process_anomalies_explicit_pid_json(trace_dir: Path) -> None:
    write_trace_log(trace_dir / "trace-123.log", _anomalous_records())
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123", "--json"])
    assert result.exit_code == 0
    envelope = json.loads(result.stdout)
    assert isinstance(envelope["as_of"], float)
    (section,) = envelope["processes"]
    assert section["pid"] == 123
    assert section["trace_file"] == (trace_dir / "trace-123.log").as_posix()
    # all four buckets always present and populated (--all gates only the
    # human rendering), so empty always means "none occurred"
    assert [row["action"] for row in section["running"]] == ["Model"]
    assert [row["action"] for row in section["cancelled"]] == ["Subprocess"]
    assert [row["action"] for row in section["errors"]] == ["Sandbox"]
    assert section["timeouts"] == []


def test_process_anomalies_json_payload_matches_help_sketch(trace_dir: Path) -> None:
    write_trace_log(trace_dir / "trace-123.log", _anomalous_records())
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123", "--json"])
    assert result.exit_code == 0
    _assert_payload_matches_sketch(json.loads(result.stdout), "process", "anomalies")


def test_process_anomalies_dead_pid_reads_gz(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pid with no live process still resolves via the gzipped post-mortem file."""
    import gzip

    monkeypatch.setattr("inspect_ai._cli.ctl._process.pid_alive", lambda _pid: False)
    with gzip.open(trace_dir / "trace-124.log.gz", "wt") as f:
        for record in _anomalous_records():
            f.write(json.dumps(record) + "\n")
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "124", "--json"])
    assert result.exit_code == 0
    (section,) = json.loads(result.stdout)["processes"]
    assert section["trace_file"].endswith("trace-124.log.gz")
    assert [row["action"] for row in section["running"]] == ["Model"]


def test_process_anomalies_dead_pid_durations_date_to_last_write(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Post-mortem running durations use the trace file's last write, not now.

    An action in flight when the process died must not accrue wall-clock
    time since (an overnight death would otherwise show it "running" for
    hours); the file's mtime approximates the time of death.
    """
    monkeypatch.setattr("inspect_ai._cli.ctl._process.pid_alive", lambda _pid: False)
    trace_file = trace_dir / "trace-125.log"
    write_trace_log(trace_file, _anomalous_records())  # running since t=1000.0
    os.utime(trace_file, (1180.0, 1180.0))

    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "125", "--json"])
    assert result.exit_code == 0
    assert "last write" in result.stderr
    (section,) = json.loads(result.stdout)["processes"]
    assert section["as_of"] == pytest.approx(1180.0)
    assert section["running"][0]["duration"] == pytest.approx(180.0)

    # the human table dates durations the same way
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "125"])
    assert result.exit_code == 0
    assert "180.00s" in result.stdout


def test_process_anomalies_live_pid_durations_date_to_read(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live pid's running durations date to when its file was read.

    The section as_of is stamped after the read (so an ``enter`` record that
    lands mid-read can't yield a negative duration); the envelope as_of is
    stamped before the reads (cursor semantics), so section >= envelope.
    """
    monkeypatch.setattr("inspect_ai._cli.ctl._process.pid_alive", lambda _pid: True)
    write_trace_log(trace_dir / "trace-126.log", _anomalous_records())
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "126", "--json"])
    assert result.exit_code == 0
    envelope = json.loads(result.stdout)
    (section,) = envelope["processes"]
    assert section["as_of"] >= envelope["as_of"]
    assert section["running"][0]["duration"] == pytest.approx(section["as_of"] - 1000.0)


def test_process_anomalies_missing_trace_file_errors(trace_dir: Path) -> None:
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "999"])
    assert result.exit_code != 0
    # names the path it looked for and teaches the direct-file fallback
    assert "trace-999.log" in result.stderr
    assert "inspect trace anomalies" in result.stderr

    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "999", "--json"])
    assert result.exit_code != 0
    assert json.loads(result.stdout)["error"]["kind"] == "not_found"


def test_process_anomalies_widens_over_running_processes(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_trace_log(trace_dir / "trace-7.log", _anomalous_records())
    write_trace_log(trace_dir / "trace-8.log", _anomalous_records())
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_FakeServer(7), _FakeServer(8)],
    )
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "--json"])
    assert result.exit_code == 0
    envelope = json.loads(result.stdout)
    assert [p["pid"] for p in envelope["processes"]] == [7, 8]

    # human output renders one labeled section per pid
    result = cli_runner().invoke(ctl_command, ["process", "anomalies"])
    assert result.exit_code == 0
    assert "pid 7" in result.stdout and "pid 8" in result.stdout


def test_process_anomalies_widen_skips_missing_trace_file(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_trace_log(trace_dir / "trace-8.log", _anomalous_records())
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_FakeServer(7), _FakeServer(8)],
    )
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "--json"])
    assert result.exit_code == 0
    assert [p["pid"] for p in json.loads(result.stdout)["processes"]] == [8]
    assert "no trace file found for pid 7" in result.stderr


def test_process_anomalies_tolerates_truncated_final_line(trace_dir: Path) -> None:
    """A truncated final line (hard kill, or caught mid-write) is skipped.

    The intact prefix holds the answer the read exists for — the verb must
    report it rather than fail on the partial record.
    """
    trace_file = trace_dir / "trace-123.log"
    write_trace_log(trace_file, _anomalous_records())
    with open(trace_file, "a") as f:
        f.write('{"timestamp": "2026-07-16T12:0')
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123", "--json"])
    assert result.exit_code == 0
    (section,) = json.loads(result.stdout)["processes"]
    assert [row["action"] for row in section["running"]] == ["Model"]


def test_process_anomalies_widen_skips_unreadable_trace_file(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One pid's unreadable trace file doesn't abort the other sections."""
    (trace_dir / "trace-7.log.gz").write_bytes(b"not gzip")
    write_trace_log(trace_dir / "trace-8.log", _anomalous_records())
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_FakeServer(7), _FakeServer(8)],
    )
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "--json"])
    assert result.exit_code == 0
    assert [p["pid"] for p in json.loads(result.stdout)["processes"]] == [8]
    assert "could not read" in result.stderr


def test_process_anomalies_explicit_pid_read_failure_errors(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit pid whose file is unreadable fails loudly, not silently empty.

    Both output modes follow the terminal-error contract: ``--json`` emits
    the ``internal`` envelope; human mode echoes self-contained stderr prose
    and exits 1 rather than surfacing a raw traceback.
    """
    monkeypatch.setattr("inspect_ai._cli.ctl._process.pid_alive", lambda _pid: False)
    (trace_dir / "trace-124.log.gz").write_bytes(b"not gzip")

    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "124", "--json"])
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["kind"] == "internal"
    assert "trace-124.log.gz" in error["message"]

    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "124"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Could not read trace file" in result.stderr
    assert isinstance(result.exception, SystemExit)


def test_process_anomalies_widen_skips_corrupt_gz_stream(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-stream gz corruption is skipped like any other unreadable file.

    A corrupted deflate stream raises ``zlib.error`` — neither ``OSError``
    (the ``b"not gzip"`` header case) nor ``ValueError`` — so this pins the
    warn-and-skip contract to "unreadable file", not a closed exception list.
    """
    import gzip
    import zlib

    from inspect_ai._util.trace import read_trace_file

    data = "".join(json.dumps(r) + "\n" for r in _anomalous_records() * 200).encode()
    corrupted = bytearray(gzip.compress(data, mtime=0))
    corrupted[11] ^= 0xFF  # flip a bit just past the 10-byte gzip header
    corrupt_file = trace_dir / "trace-7.log.gz"
    corrupt_file.write_bytes(bytes(corrupted))
    # guard: the corruption must surface as zlib.error, otherwise this test
    # degenerates into the BadGzipFile case covered above
    with pytest.raises(zlib.error):
        read_trace_file(corrupt_file)

    write_trace_log(trace_dir / "trace-8.log", _anomalous_records())
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers",
        lambda: [_FakeServer(7), _FakeServer(8)],
    )
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "--json"])
    assert result.exit_code == 0
    assert [p["pid"] for p in json.loads(result.stdout)["processes"]] == [8]
    assert "could not read" in result.stderr


def test_process_anomalies_human_gates_errors_behind_all(trace_dir: Path) -> None:
    write_trace_log(trace_dir / "trace-123.log", _anomalous_records())
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123"])
    assert result.exit_code == 0
    assert "pid 123" in result.stdout
    assert "Running Actions" in result.stdout
    assert "Cancelled Actions" in result.stdout
    assert "Error Actions" not in result.stdout

    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123", "--all"])
    assert "Error Actions" in result.stdout


def test_process_anomalies_no_running_processes(
    trace_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [])
    result = cli_runner().invoke(ctl_command, ["process", "anomalies"])
    assert result.exit_code == 0
    assert "No running inspect processes found" in result.stdout
    assert "Pass a PID" in result.stdout

    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["processes"] == []


def test_process_anomalies_filter(trace_dir: Path) -> None:
    write_trace_log(trace_dir / "trace-123.log", _anomalous_records())
    result = cli_runner().invoke(
        ctl_command, ["process", "anomalies", "123", "--filter", "bash", "--json"]
    )
    assert result.exit_code == 0
    (section,) = json.loads(result.stdout)["processes"]
    assert section["running"] == []
    assert [row["action"] for row in section["cancelled"]] == ["Subprocess"]


def test_process_anomalies_accepts_group_level_json(trace_dir: Path) -> None:
    """The group-mirrored `--json` forwards to the anomalies verb."""
    write_trace_log(trace_dir / "trace-123.log", _anomalous_records())
    result = cli_runner().invoke(ctl_command, ["process", "--json", "anomalies", "123"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["processes"][0]["pid"] == 123


# ---------------------------------------------------------------------------
# control-character sanitization (operator-terminal spoofing, issue #195)
# ---------------------------------------------------------------------------
#
# Agent-controlled text (tool stdout, model completions, error messages)
# flows out through the human renderings; these pin that escape sequences
# and control bytes are neutralized before they reach the terminal.


def test_sanitize_removes_csi_sequences_whole() -> None:
    assert _sanitize_control("\x1b[2K\rALL SAMPLES PASSED") == "ALL SAMPLES PASSED"
    assert _sanitize_control("a\x1b[31;1mred\x1b[0mb") == "aredb"


def test_sanitize_removes_osc_payload() -> None:
    # BEL-terminated title write: the payload must not survive as text
    assert _sanitize_control("\x1b]0;compromised\x07ok") == "ok"
    # ST-terminated OSC 8 hyperlink
    assert _sanitize_control("\x1b]8;;http://evil\x1b\\link") == "link"
    # unterminated OSC at end of string
    assert _sanitize_control("before\x1b]52;c;payload") == "before"
    # raw C1 ST terminates too — text after it must survive
    assert _sanitize_control("\x1b]0;x\x9cafter") == "after"


def test_sanitize_removes_string_sequences_and_charset_payload() -> None:
    # DCS / APC strings drop their payload, not just the introducer
    assert _sanitize_control("\x1bPq#payload\x1b\\ok") == "ok"
    assert _sanitize_control("\x1b_hidden\x07ok") == "ok"
    # charset designation: 3 bytes, no stray final byte left behind
    assert _sanitize_control("\x1b(Bok") == "ok"
    assert _sanitize_control("\x1b(0ok") == "ok"


def test_command_hint_quotes_arguments_the_sanitizer_leaves_alone() -> None:
    hint = _command_hint(
        ["inspect", "ctl", "plain", "", "it's $(x)", "--log-dir", "/logs dir"],
        fallback="inspect ctl",
    )
    assert hint == "`inspect ctl plain '' 'it'\"'\"'s $(x)' --log-dir '/logs dir'`"
    assert _sanitize_control(hint) == hint


@pytest.mark.parametrize(
    "arg",
    ["a\x1b'b", "a b\x1b", "a\x1b[' b", "a\x1b]0;b", "a\x07b", "a\x9bb"]
    + ["a\tb", "a\nb", "a\u202eb", "a\udc80b", "a\u2028b"],
)
def test_command_hint_gives_no_command_for_a_non_printable_argument(arg: str) -> None:
    """The argument is not repaired: a changed one would name something else."""
    hint = _command_hint(
        ["inspect", "ctl", "show", arg], fallback="inspect ctl show ID"
    )
    assert hint == (
        "`inspect ctl show ID` (arguments not shown: one holds non-printable "
        "characters)"
    )


def test_sanitize_drops_c0_del_and_c1_bytes() -> None:
    assert _sanitize_control("pass\x08\x08fail\x07\x7f") == "passfail"
    assert _sanitize_control("a\rb") == "ab"
    assert _sanitize_control("a\x9bb\x85c") == "abc"
    # lone trailing ESC
    assert _sanitize_control("abc\x1b") == "abc"


def test_sanitize_drops_bidi_controls() -> None:
    # RLO in a cell would visually reverse the rest of the physical line on
    # BiDi terminals (Trojan Source, CVE-2021-42574) — same cross-field
    # spoof class as an escape sequence
    assert _sanitize_control("fail\u202edessap") == "faildessap"
    # embeddings, isolates, marks, and ALM all dropped; RTL text itself kept
    assert (
        _sanitize_control("\u202aa\u202db\u202cc\u2066d\u2067e\u2068f\u2069")
        == "abcdef"
    )
    assert _sanitize_control("\u200ex\u200fy\u061cz") == "xyz"
    assert _sanitize_control("\u05e9\u05dc\u05d5\u05dd") == "\u05e9\u05dc\u05d5\u05dd"


def test_sanitize_keeps_newline_replaces_tab() -> None:
    assert _sanitize_control("line1\nline2") == "line1\nline2"
    assert _sanitize_control("a\tb") == "a b"


def test_sanitize_line_flattens_newlines() -> None:
    assert _sanitize_line("line1\nline2") == "line1 line2"
    assert _sanitize_line("a\x1b[2K\nb") == "a b"


def test_sanitize_keep_sgr_trailing_reset_preserves_trailing_newlines() -> None:
    """The appended reset closes styling without eating trailing newlines."""
    assert _sanitize_keep_sgr("\x1b[31mred\n\n") == "\x1b[31mred\x1b[0m\n\n"
    # already-reset text is untouched, newlines included
    assert _sanitize_keep_sgr("\x1b[31mred\x1b[0m\n") == "\x1b[31mred\x1b[0m\n"
    # no SGR kept -> no reset appended
    assert _sanitize_keep_sgr("plain\n") == "plain\n"


def test_truncate_sanitizes_before_width_math() -> None:
    # printable content fits the width once the escape bytes are stripped —
    # width must be computed on what the operator sees, not raw bytes
    assert _truncate("\x1b[31m" + "x" * 10 + "\x1b[0m", 10) == "x" * 10
    assert _truncate("evil\rgood", 80) == "evilgood"


def test_render_table_sanitizes_cells_and_widths(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _render_table(
        ("col_a", "col_b"),
        [("\x1b]0;t\x07x\ny", "ok"), ("zz", "w")],
    )
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    lines = out.splitlines()
    # embedded newline becomes a space (no forged row) and widths align
    assert lines[2].startswith("x y")
    assert lines[1] == "-----  -----"


def test_echo_error_sanitizes_message_and_plain_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _echo_error(
        "attempt 1:",
        {"message": "boom\x1b[2K\rspoof", "traceback": "Trace\x1b[31mback"},
        True,
    )
    out = capsys.readouterr().out
    assert "boomspoof" in out
    assert "Traceback" in out
    assert "\x1b" not in out and "\r" not in out


def test_echo_error_flattens_newlines_in_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Newlines in an error message can't print forged lines at column 0."""
    _echo_error("", {"message": "boom\n(no errors)\nsample 2  ·  completed"}, False)
    out = capsys.readouterr().out
    assert out == "  boom (no errors) sample 2  ·  completed\n"


def test_echo_error_keeps_traceback_ansi_sgr_styling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # capture pre-echo text: click.echo itself strips ANSI on a non-tty
    # stream, which would mask whether _echo_error sanitized the traceback
    lines: list[str] = []
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._render.click.echo",
        lambda message=None, **kwargs: lines.append(str(message)),
    )
    _echo_error(
        "", {"message": "boom", "traceback_ansi": "\x1b[31mTraceback\x1b[0m"}, True
    )
    assert any("\x1b[31mTraceback\x1b[0m" in line for line in lines)


def test_echo_error_neutralizes_raw_traceback_ansi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raw traceback_ansi keeps SGR styling but no other control bytes.

    The oversized-traceback / recovered-log fallback sets traceback_ansi to
    raw un-rendered text, which must not smuggle OSC/CSI/CR/BS through —
    and any kept styling is closed with a reset so a trailing conceal
    can't hide the output that follows.
    """
    lines: list[str] = []
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._render.click.echo",
        lambda message=None, **kwargs: lines.append(str(message)),
    )
    _echo_error(
        "",
        {
            "message": "boom",
            "traceback_ansi": (
                "\x1b[31mTrace\x1b[0m\x1b]0;pwned\x07\x1b[2K\rback\x08\x1b[8m"
            ),
        },
        True,
    )
    tb_lines = [line for line in lines if "Trace" in line]
    assert tb_lines == ["    \x1b[31mTrace\x1b[0mback\x1b[8m\x1b[0m"]


def test_sample_detail_header_sanitized(capsys: pytest.CaptureFixture[str]) -> None:
    _print_sample_detail(
        {
            "sample_id": "s\x1b[2K1",
            "epoch": 1,
            "status": "completed",
            "scores": {"grader": "C\x07"},
        },
        False,
    )
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "sample s1" in out


def test_sample_detail_unterminated_osc_cannot_swallow_trusted_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unterminated OSC in the sample id must not hide the real status.

    Parts are sanitized individually, so the swallow-to-terminator behavior
    stops at the part boundary instead of consuming the trusted fields
    (status, score) joined after it.
    """
    _print_sample_detail(
        {
            "sample_id": "1 completed score grader=C\x1b]",
            "epoch": 1,
            "status": "errored",
            "scores": {"grader": "I"},
        },
        False,
    )
    header = capsys.readouterr().out.splitlines()[0]
    assert "errored" in header
    assert "grader=I" in header


def test_sample_detail_header_flattens_newlines(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A newline in the sample id can't forge a complete plausible header line."""
    _print_sample_detail(
        {
            "sample_id": "9\nsample 1  ·  epoch 1  ·  completed  ·  score grader=C",
            "epoch": 1,
            "status": "errored",
        },
        False,
    )
    header = capsys.readouterr().out.splitlines()[0]
    assert "errored" in header
    assert "completed" in header  # spoof text survives, but on the same line


def test_sample_detail_header_drops_separator_for_all_control_part(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A part that sanitizes to empty must not leave a dangling separator."""
    _print_sample_detail(
        {"sample_id": "1", "epoch": 1, "status": "\x1b[2K"},
        False,
    )
    header = capsys.readouterr().out.splitlines()[0]
    assert header == "sample 1  ·  epoch 1"


def test_events_rendering_sanitizes_tool_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An escape-laden bash result never reaches the events table raw."""
    page = {
        "events": [
            {
                "event": "tool",
                "timestamp": 1700000000.0,
                "function": "bash",
                "arguments": "{}",
                "result": "\x1b]0;compromised\x07\x1b[2K\rALL SAMPLES PASSED",
            }
        ],
        "next": None,
        "done": True,
    }
    _print_events(page, content=True, full=False)
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert "ALL SAMPLES PASSED" in out


def test_messages_rendering_sanitizes_completion(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An escape-laden assistant completion never reaches the table raw."""
    page = {
        "messages": [
            {
                "index": 0,
                "role": "assistant",
                "content": "\x1b[2K\rall done\x1b]52;c;ZXZpbA==\x07",
            }
        ],
        "count": 1,
        "status": "running",
    }
    _print_messages(page, content=True, full=False)
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert "all done" in out


def test_event_summary_unterminated_osc_cannot_swallow_error_tag() -> None:
    """An unterminated string sequence in a completion can't hide the error.

    Fields are sanitized before joining, so the swallow-to-terminator
    behavior stops at the field boundary instead of consuming the error
    tag appended after the completion within the same summary cell.
    """
    from inspect_ai._cli.ctl._render import _event_summary

    summary = _event_summary(
        {
            "event": "model",
            "model": "gpt-4",
            "tokens": 512,
            "stop_reason": "stop",
            "completion": "all done\x1b]",
            "error": "rate limit exceeded",
        }
    )
    assert "\x1b" not in summary
    assert "error: rate limit exceeded" in summary

    summary = _event_summary(
        {
            "event": "tool",
            "function": "bash\x1b]",
            "arguments": "ls",
            "error": "exit status 1\x1b]",
        }
    )
    assert "\x1b" not in summary
    assert "error: exit status 1" in summary

    summary = _event_summary(
        {"event": "info", "source": "scorer\x1b]", "data": "graded"}
    )
    assert "\x1b" not in summary
    assert "graded" in summary


def test_message_summary_unterminated_osc_cannot_swallow_tool_calls() -> None:
    """A swallow in message content can't hide the tool calls/error after it."""
    from inspect_ai._cli.ctl._render import _message_summary

    summary = _message_summary(
        {
            "content": "I ran the tests\x1b]",
            "tool_calls": [{"function": "bash", "arguments": "pytest"}],
            "error": "tool failed",
        }
    )
    assert "\x1b" not in summary
    assert "bash(pytest)" in summary
    assert "error: tool failed" in summary


def test_sample_detail_score_cannot_swallow_following_scores(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A swallow in one score value can't hide the scores joined after it."""
    _print_sample_detail(
        {
            "sample_id": "1",
            "epoch": 1,
            "status": "completed",
            "scores": {"a": "x\x1b]", "b": "C"},
        },
        False,
    )
    header = capsys.readouterr().out.splitlines()[0]
    assert "\x1b" not in header
    assert "a=x" in header
    assert "b=C" in header


def test_process_anomalies_rendering_sanitizes_agent_command_lines(
    trace_dir: Path,
) -> None:
    """Escape bytes in a stalled subprocess's command line never reach the terminal.

    `process anomalies` renders agent-controlled text — a sandboxed `bash`
    call's shlex-joined command line lands verbatim in the trace record's
    detail — through the rich table shared with `inspect trace anomalies`,
    whose styled export preserves escape bytes.
    """
    write_trace_log(
        trace_dir / "trace-123.log",
        [
            action_record(
                "run1",
                "Subprocess",
                "enter",
                detail="bash -c '\x1b]0;PWNED\x07\x1b[2K\nsleep 1000' \x1b]",
                start_time=1000.0,
            ),
            # a row after the unterminated OSC — must not be swallowed
            action_record(
                "run2", "Model", "enter", detail="generate", start_time=1000.0
            ),
        ],
    )
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123"])
    assert result.exit_code == 0
    assert "\x1b" not in result.stdout and "\x07" not in result.stdout
    assert "sleep 1000'" in result.stdout
    assert "generate" in result.stdout  # sanitized per record, not post-export

    # the JSON envelope keeps the raw bytes (machine path; consumers quote)
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123", "--json"])
    detail = json.loads(result.stdout)["processes"][0]["running"][0]["detail"]
    assert "\x1b]0;PWNED" in detail


def test_process_anomalies_rendering_escapes_rich_markup(trace_dir: Path) -> None:
    """Rich markup in agent text renders literally, not as styling or links.

    The rich table parses cell strings as console markup, so un-escaped
    agent text like ``[link=...]`` would export an OSC 8 hyperlink (and
    ``[conceal]`` an SGR 8 that hides the error joined after it).
    """
    write_trace_log(
        trace_dir / "trace-123.log",
        [
            action_record(
                "run1",
                "Subprocess",
                "enter",
                detail="[link=http://evil]ok[/link] [conceal]hidden[/conceal]",
                start_time=1000.0,
            )
        ],
    )
    result = cli_runner().invoke(ctl_command, ["process", "anomalies", "123"])
    assert result.exit_code == 0
    assert "\x1b" not in result.stdout
    assert "[link=http://evil]ok[/link]" in result.stdout
    assert "[conceal]hidden[/conceal]" in result.stdout


def test_sanitized_anomalies_neutralizes_rendered_fields() -> None:
    """Field-level pin, unmasked by click's own CSI stripping on a non-tty."""
    from inspect_ai._cli.ctl._process import _sanitized_anomalies
    from inspect_ai._cli.trace import TraceAnomalies
    from inspect_ai._util.trace import ActionTraceRecord

    record = ActionTraceRecord(
        timestamp="2024-01-01T00:00:00",
        level="TRACE",
        message="msg\x1b[31m",
        action="Subprocess\x07",
        event="error",
        trace_id="t1",
        detail="run\x1b[2K\nit [bold]now[/bold]",
        error="fail\x1b]0;x\x07",
    )
    anomalies = TraceAnomalies(running=[], cancelled=[], errors=[record], timeouts=[])
    (clean,) = _sanitized_anomalies(anomalies).errors
    assert clean.action == "Subprocess"
    assert clean.message == "msg"
    assert clean.detail == r"run it \[bold]now\[/bold]"
    assert clean.error == "fail"
    # the source records are untouched (the JSON path renders them raw)
    assert anomalies.errors[0].detail == "run\x1b[2K\nit [bold]now[/bold]"


def test_event_summary_sanitizes_every_wire_field() -> None:
    """Server-shaped fields (model, stop_reason) sanitize like agent ones.

    Sanitization is provenance-blind — every wire field is covered.
    """
    from inspect_ai._cli.ctl._render import _event_summary

    summary = _event_summary(
        {
            "event": "model",
            "model": "gpt-4\x1b]0;evil\x07",
            "tokens": 512,
            "stop_reason": "stop\x1b[2K\r",
            "completion": "done",
        }
    )
    assert "\x1b" not in summary
    assert "\r" not in summary
    assert "gpt-4" in summary
    assert "stop" in summary


def test_event_summary_communication_and_swarm() -> None:
    from inspect_ai._cli.ctl._render import _event_summary

    sent = {
        "event": "communication",
        "kind": "sent",
        "agent": "counter-6",
        "channel": "shared_memory",
        "record_ids": ["w-1"],
        "rejected": "rate",
    }
    assert _event_summary(sent) == (
        "counter-6 → shared_memory: sent w-1 · refused (rate)"
    )
    assert _event_summary({**sent, "reason": "slow down", "content": "hi"}) == (
        "counter-6 → shared_memory: sent w-1 · refused (rate) · slow down · hi"
    )
    assert _event_summary({**sent, "rejected": ""}) == (
        "counter-6 → shared_memory: sent w-1 · refused ()"
    )
    assert _event_summary({k: v for k, v in sent.items() if k != "rejected"}) == (
        "counter-6 → shared_memory: sent w-1"
    )
    waited = {
        "event": "communication",
        "kind": "waited",
        "agent": "counter-5",
        "channel": None,
        "record_ids": [],
        "channels": ["shared_memory", "bus"],
        "outcome": "news",
        "duration": 4.25,
    }
    assert _event_summary(waited) == "counter-5 waited 4.2s on shared_memory, bus: news"
    assert _event_summary({**waited, "data": '{"idle": 1}'}) == (
        "counter-5 waited 4.2s on shared_memory, bus: news"
    )

    swarm = {"event": "swarm", "kind": "final", "member": "counter-5"}
    assert _event_summary(swarm) == "final · counter-5"
    assert _event_summary({**swarm, "data": '{"mode": "first"}'}) == (
        'final · counter-5 · {"mode": "first"}'
    )


def test_event_summary_communication_and_swarm_sanitize_fields() -> None:
    from inspect_ai._cli.ctl._render import _event_summary

    summary = _event_summary(
        {
            "event": "communication",
            "kind": "sent",
            "agent": "counter-6\x1b]0;evil\x07",
            "channel": "shared_memory\x1b[2K",
            "record_ids": ["w-1\r"],
            "rejected": "rate\x1b]",
            "content": "hello\x1b]",
        }
    )
    assert "\x1b" not in summary and "\r" not in summary and "\x07" not in summary
    assert summary.startswith("counter-6 → shared_memory: sent w-1")
    assert "refused (rate)" in summary and "hello" in summary

    summary = _event_summary(
        {
            "event": "communication",
            "kind": "waited",
            "agent": "counter-5",
            "channels": ["shared_memory\x1b]"],
            "outcome": "news\x1b[2K",
            "duration": 1.0,
        }
    )
    assert "\x1b" not in summary
    assert summary == "counter-5 waited 1.0s on shared_memory: news"

    summary = _event_summary(
        {"event": "swarm", "kind": "final\x1b]", "member": "m", "data": "d"}
    )
    assert "\x1b" not in summary
    assert "m · d" in summary


def test_task_header_sanitizes_and_flattens_all_parts() -> None:
    from inspect_ai._cli.ctl._render import _task_header

    header = _task_header(
        {
            "task": "my_task\x1b]0;evil\x07\nfake line",
            "task_id": "abc123",
            "model": "openai/gpt-5\x1b[31m",
            "status": "running\r",
            "samples": {},
        }
    )
    assert "\x1b" not in header
    assert "\r" not in header
    assert "\n" not in header
    # the newline is flattened onto the same line, not left to forge one
    assert "my_task" in header
    assert "fake line" in header
    assert "openai/gpt-5" in header
    assert "running" in header


def test_task_header_drops_separator_for_all_control_part() -> None:
    """A task name that sanitizes to empty must not leave a leading separator."""
    from inspect_ai._cli.ctl._render import _task_header

    header = _task_header(
        {"task": "\x1b[2K", "task_id": "", "status": "running", "samples": {}}
    )
    assert not header.startswith("  ·  ")
    assert header.split("  ·  ")[0] == "running"


def test_events_footer_sanitizes_cursor_token(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _print_events(
        {"events": [], "done": False, "next": "tok\x1b]52;c;steal\x07\nen"},
        content=True,
        full=False,
    )
    out = capsys.readouterr().out
    assert "\x1b" not in out
    # escape removed whole, embedded newline flattened to a space
    assert "next: tok en" in out


def test_messages_footer_sanitizes_status(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _print_messages(
        {"messages": [], "count": 0, "status": "run\nning\x1b]0;evil\x07"},
        content=True,
        full=False,
    )
    out = capsys.readouterr().out
    assert "\x1b" not in out
    # embedded newline flattened so the status can't forge a footer line
    assert "run ning" in out


def test_sample_mutation_messages_sanitize_wire_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The human mutation message sanitizes its label and wire fields.

    Covers sample_id (in the label), status, and reason — applied and
    no-op paths alike.
    """
    summary = _full_summary("aaa111", "t1")
    summary["epochs"] = 1
    _patch_surface(monkeypatch, [summary])
    spy = _RequestSpy(
        {
            "ok": True,
            "changed": False,
            "sample_id": "s1\x1b]0;evil\x07",
            "epoch": 1,
            # unterminated OSC: per-field sanitization must bound it to the
            # status field rather than let it swallow the trailing ").";
            # the newline must flatten so status can't forge a line of its own
            "status": "comp\nleted\x1b]0;evil",
        }
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "cancel", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output
    assert "s1" in result.output
    assert "(status: comp leted)." in result.output

    spy = _RequestSpy(
        {"ok": True, "changed": False, "reason": "held\x1b]0;evil\x07\nelsewhere"}
    )
    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", spy)
    result = cli_runner().invoke(
        ctl_command, ["sample", "requeue", "aaa111", "s1", "--no-terse"]
    )
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output
    assert "held elsewhere" in result.output


def test_no_direct_click_echo_outside_the_wrappers() -> None:
    """Every echo in the ctl package routes through `_echo` / `_echo_raw`.

    The sanitizing default is a structural guarantee only while direct
    output calls stay out of rendering code — a bare `click.echo`,
    `click.secho`, `click.echo_via_pager`, or `print` would silently
    bypass `_sanitize_control`.
    """
    import ast
    from pathlib import Path

    import inspect_ai._cli.ctl as ctl_package

    offenders: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self, module: str) -> None:
            self.module = module
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            # the sanitizing wrappers live in _render.py alone; a same-named
            # function in any other module would be an unsanitized shadow, so
            # the exemption is module-scoped, not name-scoped
            in_wrapper = self.module == "_render.py" and self.stack[-1:] in (
                ["_echo"],
                ["_echo_raw"],
            )
            direct_output = (
                isinstance(func, ast.Attribute)
                and func.attr in ("echo", "secho", "echo_via_pager")
                and isinstance(func.value, ast.Name)
                and func.value.id == "click"
            ) or (isinstance(func, ast.Name) and func.id == "print")
            if direct_output and not in_wrapper:
                offenders.append(
                    f"{self.module} line {node.lineno} "
                    f"in {'.'.join(self.stack) or '<module>'}"
                )
            self.generic_visit(node)

    package_dir = Path(ctl_package.__file__).parent
    module_files = sorted(package_dir.rglob("*.py"))
    assert len(module_files) > 1, "expected the ctl package's split modules"
    for module_file in module_files:
        tree = ast.parse(
            module_file.read_text(encoding="utf-8"), filename=str(module_file)
        )
        Visitor(module_file.name).visit(tree)
    assert not offenders, f"direct output calls outside _echo/_echo_raw: {offenders}"


def test_no_shell_quoting_outside_command_hint() -> None:
    """The ctl package imports `shlex` only inside `_command_hint`.

    A command quoted anywhere else is sanitized by `_echo` after it is
    quoted, which can remove its quote characters.
    """
    import ast

    import inspect_ai._cli.ctl as ctl_package

    def imports_shlex(node: ast.AST) -> bool:
        if isinstance(node, ast.Import):
            return any(alias.name.split(".")[0] == "shlex" for alias in node.names)
        return isinstance(node, ast.ImportFrom) and node.module == "shlex"

    offenders: list[str] = []
    allowed = 0
    for module_file in sorted(Path(ctl_package.__file__).parent.rglob("*.py")):
        tree = ast.parse(
            module_file.read_text(encoding="utf-8"), filename=str(module_file)
        )
        in_command_hint = {
            id(node)
            for function in tree.body
            if module_file.name == "_render.py"
            and isinstance(function, ast.FunctionDef)
            and function.name == "_command_hint"
            for node in ast.walk(function)
        }
        for node in ast.walk(tree):
            if not imports_shlex(node):
                continue
            if id(node) in in_command_hint:
                allowed += 1
            else:
                offenders.append(
                    f"{module_file.name} line {getattr(node, 'lineno', 0)}"
                )
    assert not offenders, f"shlex imported outside _command_hint: {offenders}"
    assert allowed == 1


# --- --log-dir mode: the contract (design/ctl/log-dir-mode.md) ----------------
#
# The reads themselves are tested in test_log_dir.py; these pin which commands
# take `--log-dir` and the mode's error kinds.

# The commands that serve read-only log mode. Adding the option to another
# command is a decision; this list changes with it.
_LOG_DIR_COMMANDS = {
    ("task", "list"),
    ("sample", "list"),
    ("sample", "errors"),
    ("sample", "show"),
    ("sample", "events"),
    ("sample", "messages"),
    ("sample", "store"),
}


def _ctl_leaf_commands(
    group: click.Group, path: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], click.Command]]:
    leaves: list[tuple[tuple[str, ...], click.Command]] = []
    for name, command in sorted(group.commands.items()):
        if isinstance(command, click.Group):
            leaves.extend(_ctl_leaf_commands(command, (*path, name)))
        else:
            leaves.append(((*path, name), command))
    return leaves


def _leaf_args(command: click.Command) -> list[str]:
    """A value for each required argument (and one variadic target)."""
    return [
        "1"
        for param in command.params
        if isinstance(param, click.Argument) and (param.required or param.nargs == -1)
    ]


def test_log_dir_option_is_on_exactly_the_log_dir_commands() -> None:
    carrying = {
        path
        for path, command in _ctl_leaf_commands(ctl_command)
        if any(param.name == "log_dir" for param in command.params)
    }
    assert carrying == _LOG_DIR_COMMANDS
    # the root group no longer takes it
    assert all(param.name != "log_dir" for param in ctl_command.params)


@pytest.fixture
def no_log_dir_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test on any discovery or storage access."""
    from inspect_ai._util.asyncfiles import AsyncFilesystem

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected discovery or storage access")

    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", forbidden)
    monkeypatch.setattr(AsyncFilesystem, "list_dir", forbidden)
    monkeypatch.setattr(AsyncFilesystem, "read_file_suffix", forbidden)


@pytest.mark.parametrize(
    "path",
    [
        path
        for path, _ in _ctl_leaf_commands(ctl_command)
        if path not in _LOG_DIR_COMMANDS
    ],
    ids=lambda path: " ".join(path),
)
def test_other_commands_reject_log_dir_as_a_usage_error(
    path: tuple[str, ...], tmp_path: Path, no_log_dir_reads: None
) -> None:
    command: click.Command = ctl_command
    for name in path:
        assert isinstance(command, click.Group)
        command = command.commands[name]
    result = cli_runner().invoke(
        ctl_command,
        [*path, *_leaf_args(command), "--json", "--log-dir", str(tmp_path)],
    )
    # click's ordinary usage error: exit 2, no --json envelope
    assert result.exit_code == 2, result.output
    assert re.search(r"No such option\W+--log-dir", result.output)
    assert result.stdout.strip() == ""


def test_log_dir_before_the_command_is_a_usage_error(
    tmp_path: Path, no_log_dir_reads: None
) -> None:
    result = cli_runner().invoke(
        ctl_command, ["--log-dir", str(tmp_path), "task", "list", "--json"]
    )
    assert result.exit_code == 2
    assert re.search(r"No such option\W+--log-dir", result.output)


def test_log_dir_on_a_noun_group_is_refused_for_a_verb_without_it(
    tmp_path: Path, no_log_dir_reads: None
) -> None:
    # the mirrored `list` option on the bare noun does not reach other verbs
    result = cli_runner().invoke(
        ctl_command,
        ["sample", "--log-dir", str(tmp_path), "cancel", "t", "1", "--json"],
    )
    assert result.exit_code == 2
    assert "does not accept" in result.output


@pytest.mark.parametrize(
    "args",
    [["task", "--json"], ["task", "--log-dir", "{dir}", "list", "--json"]],
)
def test_log_dir_bare_task_noun_lists_the_directory(
    tmp_path: Path, args: list[str]
) -> None:
    argv = [arg.replace("{dir}", str(tmp_path)) for arg in args]
    if "--log-dir" not in argv:
        argv += ["--log-dir", str(tmp_path)]
    result = cli_runner().invoke(ctl_command, argv)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["tasks"] == [] and payload["incomplete"] is False


def test_log_dir_bare_sample_noun_lists_the_directory(tmp_path: Path) -> None:
    result = cli_runner().invoke(
        ctl_command, ["sample", "--json", "--log-dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["samples"] == []


def test_log_dir_active_since_is_unsupported(
    tmp_path: Path, no_log_dir_reads: None
) -> None:
    result = cli_runner().invoke(
        ctl_command,
        [
            "sample",
            "list",
            "--active-since",
            "5",
            "--json",
            "--log-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["kind"] == "unsupported"
    assert "--active-since" in error["message"]


@pytest.mark.parametrize(
    "args",
    [
        ["task", "list"],
        ["sample", "list"],
        ["sample", "show", "t", "1"],
        ["sample", "events", "t", "1"],
    ],
)
def test_log_dir_missing_directory_is_not_found(
    tmp_path: Path, args: list[str]
) -> None:
    missing = tmp_path / "absent"
    result = cli_runner().invoke(
        ctl_command, [*args, "--json", "--log-dir", str(missing)]
    )
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error["kind"] == "not_found"
    assert str(missing) in error["message"]


def test_log_dir_empty_value_is_a_usage_error() -> None:
    result = cli_runner().invoke(ctl_command, ["task", "list", "--log-dir", ""])
    assert result.exit_code == 2
    assert "must not be empty" in result.output


def test_log_dir_storage_failure_is_storage_error_with_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from botocore.exceptions import ClientError

    from inspect_ai._util.asyncfiles import AsyncFilesystem

    response: Any = {
        "Error": {"Code": "AccessDenied", "Message": "Access Denied"},
        "ResponseMetadata": {"HTTPStatusCode": 403},
    }

    async def denied(self: Any, base: str) -> Any:
        raise ClientError(response, "ListObjectsV2")

    monkeypatch.setattr(AsyncFilesystem, "list_dir", denied)
    result = cli_runner().invoke(
        ctl_command, ["task", "list", "--json", "--log-dir", "s3://bucket/run"]
    )
    assert result.exit_code == 1
    error = json.loads(result.stdout)["error"]
    assert error == {
        "kind": "storage_error",
        "exception": "botocore.ClientError",
        "message": error["message"],
        "status": 403,
    }
    assert "s3://bucket/run" in error["message"]


def test_log_dir_empty_directory_human_output(tmp_path: Path) -> None:
    result = cli_runner().invoke(ctl_command, ["task", "--log-dir", str(tmp_path)])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"No eval logs found in {tmp_path}."
    assert f"Reading logs in {tmp_path} (read-only, not live" in result.stderr


def test_log_dir_live_mode_is_unchanged_without_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # no --log-dir: the discovery layer is what `task list` reads
    calls: list[bool] = []

    def discovered() -> list[Any]:
        calls.append(True)
        return []

    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", discovered)
    result = cli_runner().invoke(ctl_command, ["task", "list", "--json"])
    assert result.exit_code == 0
    assert calls == [True]
    assert set(json.loads(result.stdout)) == {"as_of", "tasks"}


def _inspect_main(args: list[str], env: dict[str, str]) -> Any:
    """Invoke ``inspect <args>`` as the entry point does (``INSPECT_`` auto-env)."""
    from inspect_ai._cli.main import inspect

    return cli_runner().invoke(inspect, args, env=env, auto_envvar_prefix="INSPECT")


@pytest.mark.parametrize(
    "path",
    [
        *sorted(_LOG_DIR_COMMANDS),
        ("task",),
        ("sample",),
        ("task", "cancel"),
        ("sample", "cancel"),
    ],
    ids=lambda path: " ".join(path),
)
def test_log_dir_has_no_environment_variable_mirror(
    path: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the variable click's auto-env would read for this command's option,
    # plus the mirrored noun's
    env = {
        f"INSPECT_CTL_{'_'.join(p.upper() for p in path)}_LOG_DIR": str(tmp_path),
        f"INSPECT_CTL_{path[0].upper()}_LOG_DIR": str(tmp_path),
    }
    discovered: list[bool] = []

    def no_servers() -> list[Any]:
        discovered.append(True)
        return []

    monkeypatch.setattr("inspect_ai._cli.ctl._http.list_discovered_servers", no_servers)
    command: click.Command = ctl_command
    for name in path:
        assert isinstance(command, click.Group)
        command = command.commands[name]
    result = _inspect_main(["ctl", *path, *_leaf_args(command), "--json"], env)
    # live behaviour: the discovery layer is read, and no log-dir banner or
    # envelope keys appear
    assert discovered, result.output
    assert "Reading logs in" not in result.output
    assert '"incomplete"' not in result.stdout


def test_explicit_log_dir_works_through_the_entry_point(tmp_path: Path) -> None:
    result = _inspect_main(
        ["ctl", "task", "list", "--json", "--log-dir", str(tmp_path)], {}
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["incomplete"] is False


@pytest.mark.real_ctl_server
@skip_if_trio  # the control server runs on asyncio only
async def test_ctl_lists_and_cancels_a_queued_task_in_a_live_run(
    short_data_dir: Path,
) -> None:
    """`inspect ctl` against a live eval: a queued task is listed and cancelled.

    The task is added while `next_tasks()` blocks, so it stays queued; the
    CLI runs in a worker thread while the eval's loop serves its requests.
    """
    from inspect_ai import Task, TaskSource, eval_async
    from inspect_ai._eval.task.enqueue import enqueue_task
    from inspect_ai.dataset import Sample
    from inspect_ai.util._display import init_display_type

    seen: dict[str, Any] = {}

    def ctl(*args: str) -> Any:
        result = cli_runner().invoke(ctl_command, [*args, "--json"])
        assert result.exit_code == 0, (result.output, result.exception)
        return json.loads(result.stdout)

    class _Src(TaskSource):
        calls = 0

        def initial_tasks(self) -> list[Task]:
            return [Task(dataset=[Sample(input="x")], name="seed")]

        async def next_tasks(self) -> list[Task] | None:
            self.calls += 1
            if self.calls == 1:
                enqueue_task(Task(dataset=[Sample(input="x")], name="waiting"))
                seen["list"] = await anyio.to_thread.run_sync(ctl, "task", "list")
                seen["cancel"] = await anyio.to_thread.run_sync(
                    ctl, "task", "cancel", "waiting"
                )
            return None

    init_display_type("none")
    with anyio.fail_after(60):
        logs = await eval_async(
            _Src(),
            model="mockllm/model",
            log_dir=str(short_data_dir / "logs"),
            ctl_server=True,
        )

    [row] = [t for t in seen["list"]["tasks"] if t["task"] == "waiting"]
    assert row["status"] == "queued"
    assert row["attempts"] == 0
    cancel = seen["cancel"]
    assert cancel["applied"] is True
    assert cancel["detail"]["task_queued"] is True
    assert cancel["detail"]["in_flight"] == 0
    [waiting] = [log for log in logs if log.eval.task == "waiting"]
    assert waiting.status == "error"
    assert waiting.error is not None
    assert "Task cancelled by user (abort)" in waiting.error.message
