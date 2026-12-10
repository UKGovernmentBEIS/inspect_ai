"""Unit tests for the process-level EvalState terminal-counter reconciliation.

``finalize_eval`` is the task-finish safety net: samples cancelled while
still queued (parked at the sample semaphore when the task group tears down)
never reach a per-sample terminal record, so without reconciliation the
counters never reach ``total`` and the eval reads "running" forever.
"""

from typing import Any

import pytest
from test_helpers.live_eval_data import FakeLiveEvalData

from inspect_ai._control.eval_state import (
    EvalState,
    clear_all_eval_states,
    finalize_eval,
    get_eval_state,
    record_sample_completed,
    record_sample_errored,
    record_samples_added,
    register_eval,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_all_eval_states()
    yield
    clear_all_eval_states()


def test_finalize_folds_unaccounted_samples_into_cancelled() -> None:
    # 6 planned; one errored, none of the queued 5 ever recorded (the
    # semaphore-parked cancellation shape)
    register_eval("e1", 6)
    record_sample_errored("e1")

    finalize_eval("e1")

    state = get_eval_state("e1")
    assert state is not None
    assert state.errored == 1
    assert state.cancelled == 5
    assert state.is_finished
    assert state.completed_at is not None


def test_queued_is_the_undispatched_remainder_clamped_at_zero() -> None:
    state = EvalState(eval_id="e1", total=6, completed=2, errored=1, cancelled=1)
    assert state.queued(in_flight=1) == 1
    # the terminal counters and the live in-flight read aren't one snapshot:
    # a sample counted in both must not produce a negative queue
    assert state.queued(in_flight=3) == 0


def test_dynamic_eval_not_provisionally_finished() -> None:
    # a SampleSource-driven eval's totals grow while it runs: counters
    # reaching total (or an empty seed's 0 >= 0 at registration) must not
    # read as finished — the task may be idle awaiting its source — so the
    # stamp waits for finalize_eval, keeping task cancel and status honest
    state = register_eval("e1", 0, dynamic=True)
    assert state.completed_at is None

    record_samples_added("e1", 2)
    record_sample_completed("e1")
    record_sample_completed("e1")
    assert state.terminal == state.total
    assert state.completed_at is None

    finalize_eval("e1")
    assert state.completed_at is not None


def test_finalize_is_a_noop_when_counters_already_complete() -> None:
    register_eval("e1", 2)
    record_sample_completed("e1")
    record_sample_completed("e1")
    state = get_eval_state("e1")
    assert state is not None
    completed_at = state.completed_at
    assert completed_at is not None

    finalize_eval("e1")

    assert state.cancelled == 0
    # the original finish time is preserved (no re-stamp)
    assert state.completed_at == completed_at


def test_finalize_is_a_noop_for_unregistered_eval() -> None:
    # eg. run_samples=False returns before register_eval
    finalize_eval("never-registered")
    assert get_eval_state("never-registered") is None


def test_finalize_preserves_recorded_outcomes() -> None:
    # recorded outcomes are untouched; only the shortfall is folded
    register_eval("e1", 4)
    record_sample_completed("e1", tokens=10, messages=2)
    record_sample_errored("e1", tokens=5, messages=1)

    finalize_eval("e1")

    state = get_eval_state("e1")
    assert state is not None
    assert state.completed == 1
    assert state.errored == 1
    assert state.cancelled == 2
    assert state.total_tokens == 15
    assert state.total_messages == 3


def test_detach_eval_live_clears_live_data() -> None:
    """Detaching a superseded attempt clears its live data source only.

    On task retry the (shared) TaskLogger is re-pointed at the new attempt;
    the superseded attempt's ``live`` is that same logger, so left attached it
    would serve the new attempt's data under the old eval_id. Counters and
    metadata persist.
    """
    from inspect_ai._control.eval_state import detach_eval_live

    async def summaries():
        return []

    async def sample(id, epoch, *, exclude_fields=None):
        return None

    register_eval(
        "e1",
        2,
        log_location="logs/a.eval",
        live=FakeLiveEvalData(
            summaries=summaries, sample=sample, events=lambda id, epoch: None
        ),
    )
    record_sample_errored("e1")

    detach_eval_live("e1")

    state = get_eval_state("e1")
    assert state is not None
    assert state.live is None
    # everything else is untouched
    assert state.errored == 1
    assert state.log_location == "logs/a.eval"

    # unregistered evals no-op
    detach_eval_live("never-registered")


def test_retry_sweep_removes_log_and_invalidates_summaries_memo(tmp_path) -> None:
    """Deleting a superseded attempt's log also drops its summaries memo.

    ``EvalState.log_sample_summaries`` holds data read from the attempt's own
    log, so it stays valid through ``detach_eval_live`` — but must not outlive
    the file: once the retry sweep removes it, listings must degrade to empty
    (matching per-request reads' ``FileNotFoundError`` handling) rather than
    serve memoized rows whose samples 404 on detail reads.
    """
    from types import SimpleNamespace
    from typing import cast

    from inspect_ai._eval.evalset import Log, latest_completed_task_eval_logs
    from inspect_ai.log import EvalLog, EvalSampleSummary
    from inspect_ai.log._file import EvalLogInfo

    older = tmp_path / "older.eval"
    newer = tmp_path / "newer.eval"
    older.touch()
    newer.touch()

    def _log(path: Any, eval_id: str, mtime: float, status: str) -> Log:
        return Log(
            info=EvalLogInfo(
                name=str(path),
                type="file",
                size=0,
                mtime=mtime,
                task="t",
                task_id="tid",
                suffix=None,
            ),
            # only status / eval.task_id / eval.eval_id / eval.created are
            # consulted
            header=cast(
                EvalLog,
                SimpleNamespace(
                    status=status,
                    eval=SimpleNamespace(
                        task_id="tid",
                        eval_id=eval_id,
                        created="2026-01-01T00:00:00+00:00",
                    ),
                ),
            ),
            task_identifier="tid",
        )

    state = register_eval("attempt-1", 1, log_location=str(older))
    state.log_sample_summaries = [
        EvalSampleSummary(id="s1", epoch=1, input="i", target="t", completed=True)
    ]

    latest = latest_completed_task_eval_logs(
        logs=[
            _log(older, "attempt-1", mtime=1.0, status="error"),
            _log(newer, "attempt-2", mtime=2.0, status="success"),
        ],
        cleanup_older=True,
    )

    assert [log.header.eval.eval_id for log in latest] == ["attempt-2"]
    assert not older.exists()
    assert newer.exists()
    assert state.log_sample_summaries is None


async def test_summary_carries_registration_metadata() -> None:
    """Registration metadata (model, solver, epochs) flows through to /evals summaries.

    ``epochs`` matters beyond display: the CLI's multi-epoch EPOCH guard for
    sample mutations treats a missing field as an old server and falls back
    to the epoch-1 default, so dropping it from the summary would silently
    disable the guard with the CLI tests still green.
    """
    from inspect_ai._control.state import current_eval_summaries

    register_eval(
        "e1",
        3,
        task="t",
        task_id="tid",
        model="mockllm/model",
        solver="react",
        epochs=3,
    )

    [entry] = await current_eval_summaries(0.0)
    assert entry["model"] == "mockllm/model"
    assert entry["solver"] == "react"
    assert entry["epochs"] == 3


async def test_deferred_sample_stats_resolve_lazily_and_once() -> None:
    """Reused evals' summaries-derived stats resolve on first read, memoized.

    Registration is header-only (eval-set already parsed the headers to
    decide reuse); the per-log summaries read happens on the first
    ``current_eval_summaries`` call — never at eval-set startup — and exactly
    once.
    """
    from inspect_ai._control.eval_state import (
        DeferredSampleStats,
        register_completed_eval,
    )
    from inspect_ai._control.state import current_eval_summaries

    calls = {"n": 0}

    async def provider() -> DeferredSampleStats:
        calls["n"] += 1
        return DeferredSampleStats(total_messages=7, completed=1, errored=1)

    register_completed_eval(
        "e1",
        total=2,
        completed=2,  # provisional header-derived split
        errored=0,
        task="t",
        task_id="tid",
        deferred_sample_stats=provider,
    )
    assert calls["n"] == 0  # nothing read at registration

    [entry] = await current_eval_summaries(0.0)
    assert calls["n"] == 1
    assert entry["samples"]["completed"] == 1
    assert entry["samples"]["errored"] == 1
    assert entry["total_messages"] == 7

    # memoized: subsequent reads don't re-read
    [entry] = await current_eval_summaries(0.0)
    assert calls["n"] == 1
    assert entry["samples"]["errored"] == 1


async def test_deferred_sample_stats_failure_keeps_provisional_split() -> None:
    """A failed resolution keeps the header-derived provisional values.

    They sum to ``total``, so the row still renders terminal (no phantom
    ``queued``) — just with the header's coarser completed/errored split.
    The provider is not retried.
    """
    from inspect_ai._control.eval_state import register_completed_eval
    from inspect_ai._control.state import current_eval_summaries

    calls = {"n": 0}

    async def failing_provider() -> Any:
        calls["n"] += 1
        raise OSError("log unreadable")

    register_completed_eval(
        "e1",
        total=3,
        completed=2,
        errored=1,
        task="t",
        task_id="tid",
        deferred_sample_stats=failing_provider,
    )

    [entry] = await current_eval_summaries(0.0)
    assert entry["samples"] == {
        "total": 3,
        "completed": 2,
        "errored": 1,
        "cancelled": 0,
        "in_flight": 0,
        "queued": 0,
    }
    [entry] = await current_eval_summaries(0.0)
    assert calls["n"] == 1  # no retry storm


async def test_deferred_resolution_failure_never_fails_request_or_siblings() -> None:
    """Any Exception from a provider degrades that row only.

    The summaries read of a corrupt reused log raises outside (OSError,
    ValueError) — eg. zipfile.BadZipFile. It must neither fail the GET /evals
    request (a 500 for the whole listing) nor cancel sibling resolutions
    mid-read (which would strand THEIR rows on provisional values too).
    """
    from zipfile import BadZipFile

    from inspect_ai._control.eval_state import (
        DeferredSampleStats,
        register_completed_eval,
    )
    from inspect_ai._control.state import current_eval_summaries

    async def corrupt_provider() -> DeferredSampleStats:
        raise BadZipFile("truncated central directory")

    async def healthy_provider() -> DeferredSampleStats:
        return DeferredSampleStats(total_messages=5, completed=1, errored=1)

    register_completed_eval(
        "corrupt",
        total=4,
        completed=4,
        errored=0,
        task="a",
        task_id="ta",
        deferred_sample_stats=corrupt_provider,
    )
    register_completed_eval(
        "healthy",
        total=2,
        completed=2,
        errored=0,
        task="b",
        task_id="tb",
        deferred_sample_stats=healthy_provider,
    )

    entries = {e["task"]: e for e in await current_eval_summaries(0.0)}
    # corrupt row degrades to its provisional split; healthy row refines
    assert entries["a"]["samples"]["completed"] == 4
    assert entries["a"]["samples"]["errored"] == 0
    assert entries["b"]["samples"]["completed"] == 1
    assert entries["b"]["samples"]["errored"] == 1


async def test_deferred_resolution_cancelled_mid_read_retries_later() -> None:
    """Cancellation mid-read restores the claim for a later retry.

    A client disconnect (or server teardown) cancels the resolving request
    mid-await. The provider was already claimed; without restoring it the row
    would be stranded on provisional values forever — a LATER request must
    retry and refine.
    """
    import anyio

    from inspect_ai._control.eval_state import (
        DeferredSampleStats,
        register_completed_eval,
        resolve_deferred_sample_stats,
    )
    from inspect_ai._control.state import current_eval_summaries

    started = anyio.Event()
    calls = {"n": 0}

    async def provider() -> DeferredSampleStats:
        calls["n"] += 1
        if calls["n"] == 1:
            started.set()
            await anyio.Event().wait()  # parked until cancelled
        return DeferredSampleStats(total_messages=7, completed=1, errored=1)

    state = register_completed_eval(
        "e1",
        total=2,
        completed=2,
        errored=0,
        task="t",
        task_id="tid",
        deferred_sample_stats=provider,
    )

    # request 1: cancelled mid-read (the client went away)
    async with anyio.create_task_group() as tg:
        tg.start_soon(resolve_deferred_sample_stats, state)
        await started.wait()
        tg.cancel_scope.cancel()

    assert state.deferred_sample_stats is not None, "claim must be restored"

    # request 2: retries and refines
    [entry] = await current_eval_summaries(0.0)
    assert calls["n"] == 2
    assert entry["samples"]["errored"] == 1
    assert entry["total_messages"] == 7


async def test_deferred_resolutions_run_concurrently() -> None:
    """The first-request resolution fans out concurrently (not serially).

    Effective concurrency is governed by the filesystem's connection pool
    (matching the bulk header reads in ``read_eval_logs_async``) — at this
    layer the reads just must not serialize.
    """
    import anyio

    from inspect_ai._control.eval_state import (
        DeferredSampleStats,
        register_completed_eval,
    )
    from inspect_ai._control.state import current_eval_summaries

    in_flight = {"now": 0, "max": 0}

    def make_provider() -> Any:
        async def provider() -> DeferredSampleStats:
            in_flight["now"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["now"])
            await anyio.sleep(0.001)
            in_flight["now"] -= 1
            return DeferredSampleStats(total_messages=1, completed=1, errored=0)

        return provider

    for i in range(20):
        register_completed_eval(
            f"e{i}",
            total=1,
            completed=1,
            errored=0,
            task=f"t{i}",
            task_id=f"tid{i}",
            deferred_sample_stats=make_provider(),
        )

    entries = await current_eval_summaries(0.0)
    assert len(entries) == 20
    assert all(e["total_messages"] == 1 for e in entries)
    assert in_flight["max"] > 1  # genuinely concurrent


async def test_started_at_pinned_as_samples_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``started_at`` stays fixed at the earliest sample start.

    Regression for #4305: the start was recomputed as the min over
    *currently active* samples on every read, so it crept forward as early
    samples finished and left ``active_samples``. It must instead pin to the
    eval's first sample start.
    """
    from types import SimpleNamespace

    import inspect_ai.log._samples as samples_mod
    from inspect_ai._control.state import current_eval_summaries

    register_eval("e1", 3, task="t", task_id="tid")

    def _sample(started: float) -> Any:
        return SimpleNamespace(
            eval_id="e1",
            run_id="r",
            task="t",
            model="m",
            log_location="logs/a.eval",
            started=started,
            completed=None,
            total_tokens=0,
            total_messages=0,
            refusals=0,
            http_retries=0,
        )

    # First poll: all three samples in flight (starts 100, 200, 300).
    monkeypatch.setattr(
        samples_mod,
        "active_samples",
        lambda: [_sample(100.0), _sample(200.0), _sample(300.0)],
    )
    [entry] = await current_eval_summaries(0.0)
    assert entry["started_at"] == 100.0

    # Later poll: the two earliest finished and left ``active_samples``; only
    # the last (start 300) is still live. The reported start must stay 100.
    monkeypatch.setattr(samples_mod, "active_samples", lambda: [_sample(300.0)])
    [entry] = await current_eval_summaries(0.0)
    assert entry["started_at"] == 100.0


async def test_started_at_pinned_from_terminal_record_before_first_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The earliest start is pinned even if its sample finishes before any poll.

    ``active_samples`` only holds *live* samples, so a sample that started and
    finished between polls would never be seen there. ``record_sample_*``
    captures its start (``started=``), so the eval's reported start still pins
    to it rather than to a later still-running sample.
    """
    from types import SimpleNamespace

    import inspect_ai.log._samples as samples_mod
    from inspect_ai._control.state import current_eval_summaries

    register_eval("e1", 2, task="t", task_id="tid")

    def _sample(started: float) -> Any:
        return SimpleNamespace(
            eval_id="e1",
            run_id="r",
            task="t",
            model="m",
            log_location="logs/a.eval",
            started=started,
            completed=None,
            total_tokens=0,
            total_messages=0,
            refusals=0,
            http_retries=0,
        )

    # The earliest sample (start 100) finished and left active_samples before
    # the first poll ever ran — its start survives only via the terminal record.
    record_sample_completed("e1", started=100.0)

    # First poll sees only the later still-running sample (start 300), yet the
    # reported start must be the recorded 100, not 300.
    monkeypatch.setattr(samples_mod, "active_samples", lambda: [_sample(300.0)])
    [entry] = await current_eval_summaries(0.0)
    assert entry["started_at"] == 100.0


def test_event_counts_accumulate_across_attempts() -> None:
    """Refusals and HTTP retries are counted per ATTEMPT, unlike the usage totals.

    ``record_sample_completed`` fires once per sample with its final attempt's
    usage; these fire as each attempt leaves ``active_samples``, because a retried
    attempt's refusals and retries really did happen. That is also what keeps them
    consistent with the process-global counters the TUI footer shows.
    """
    from inspect_ai._control.eval_state import record_sample_event_counts

    register_eval("e1", 2)
    record_sample_event_counts("e1", refusals=1, http_retries=3)  # attempt 1
    record_sample_event_counts("e1", refusals=2, http_retries=0)  # its retry
    record_sample_event_counts("e1", refusals=0, http_retries=5)  # a second sample

    state = get_eval_state("e1")
    assert state is not None
    assert state.refusals == 3
    assert state.http_retries == 8
    # the terminal counters are untouched — this records neither an outcome nor usage
    assert (state.completed, state.errored, state.total_tokens) == (0, 0, 0)


def test_event_counts_no_op_when_empty_or_unregistered() -> None:
    """The common case is a sample with neither, so it must not take the lock."""
    from inspect_ai._control.eval_state import record_sample_event_counts

    register_eval("e1", 1)
    record_sample_event_counts("e1")  # nothing to add
    record_sample_event_counts("nope", refusals=4)  # no such eval

    state = get_eval_state("e1")
    assert state is not None
    assert (state.refusals, state.http_retries) == (0, 0)


def test_explicit_epoch_runs_are_planned_individually() -> None:
    # an explicit-epoch add plans its (id, epoch) only, for both the pending
    # listing and the cancel/requeue resolvers
    from inspect_ai._control.requeue import _is_planned
    from inspect_ai._control.state import _add_pending_samples

    state = register_eval("e1", 2, sample_ids=["seed"], epochs=2, dynamic=True)
    record_samples_added("e1", 3, sample_epochs=[("q", 1), ("q", 5), ("seed", 3)])
    assert state.total == 5

    by_key: dict[tuple[Any, int], dict[str, Any]] = {}
    _add_pending_samples("e1", by_key)
    assert sorted(by_key) == [
        ("q", 1),
        ("q", 5),
        ("seed", 1),
        ("seed", 2),
        ("seed", 3),
    ]

    assert _is_planned(state, "q", 5)
    assert not _is_planned(state, "q", 2)
    assert _is_planned(state, "seed", 2)
    assert _is_planned(state, "seed", 3)
    assert not _is_planned(state, "seed", 5)
