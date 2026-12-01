"""Tests for driving a running task from a `SampleSource`.

The source seeds the task with `initial_samples()`, observes each result via
`sample_complete` (which may return follow-up samples), and produces more from
`next_samples()` until it returns `None` — all within one task / log. Added
samples are live: they start as soon as there is free capacity.
"""

import gc
import tempfile
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generator, Literal, overload
from zipfile import ZIP_STORED, ZipFile

import anyio
import pytest
from pydantic import BaseModel
from typing_extensions import override

from inspect_ai import (
    SampleAbandonedError,
    SampleSource,
    Task,
    TaskEndedError,
    TaskHandle,
    enqueue_sample,
    enqueue_task,
    eval,
    eval_async,
    eval_retry,
    eval_set,
    samples_from_handle,
    task,
    task_with,
)
from inspect_ai._eval.task.enqueue import get_run_queue
from inspect_ai._eval.task.log import TaskLogger
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.registry import _registry, registry_lookup
from inspect_ai.dataset import Sample
from inspect_ai.hooks import (
    Hooks,
    SampleAttemptEnd,
    SampleAttemptStart,
    SampleEnd,
    SampleEvent,
    SampleStart,
    hooks,
)
from inspect_ai.log import (
    EvalLog,
    EvalSample,
    ProvenanceData,
    TagsEdit,
    edit_eval_log,
    list_eval_logs,
    read_eval_log,
    read_eval_log_samples,
    write_eval_log,
)
from inspect_ai.scorer import (
    CORRECT,
    SampleScore,
    Score,
    Scorer,
    Target,
    accuracy,
    scorer,
)
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver
from inspect_ai.util import (
    ExecResult,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxEnvironmentSpec,
    sandboxenv,
)


def _sample_inputs(log: EvalLog) -> list[str]:
    return sorted(str(sample.input) for sample in (log.samples or []))


class _Generations(SampleSource):
    """Produces `count` samples one at a time; each produced after the prior."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.samples_seen: list[str] = []
        self._produced = 1  # s0 is the initial seed

    def initial_samples(self) -> list[Sample]:
        return [Sample(input="s0", target="ok")]

    async def sample_complete(self, sample: EvalSample) -> None:
        self.samples_seen.append(str(sample.input))

    async def next_samples(self) -> list[Sample] | None:
        if self._produced < self.count:
            name = f"s{self._produced}"
            self._produced += 1
            return [Sample(input=name, target="ok")]
        return None


def test_sample_source_runs_generations_in_one_task() -> None:
    source = _Generations(3)
    logs = eval(
        Task(dataset=source, solver=[generate()]),
        model="mockllm/model",
        display="none",
    )

    # all generations ran within a single task/log, observed by the source
    assert len(logs) == 1
    log = logs[0]
    assert log.status == "success"
    assert _sample_inputs(log) == ["s0", "s1", "s2"]
    assert sorted(source.samples_seen) == ["s0", "s1", "s2"]
    # the seed keeps its position id; injected samples get unique string ids
    ids = {str(sample.input): sample.id for sample in (log.samples or [])}
    assert ids["s0"] == 1
    added = [ids["s1"], ids["s2"]]
    assert all(isinstance(id, str) for id in added) and len(set(added)) == 2


class _GrowThenFailSource(SampleSource):
    """Seeds 2 samples, then adds 18 more (for the error-log denominator test)."""

    def __init__(self) -> None:
        self.added = False

    def initial_samples(self) -> list[Sample]:
        return [Sample(id=f"seed{i}", input="q") for i in range(2)]

    async def next_samples(self) -> list[Sample] | None:
        if self.added:
            return None
        self.added = True
        return [Sample(id=f"extra{i}", input="q") for i in range(18)]


@solver
def _fail_on_extra2() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == "extra2":
            raise ValueError("boom")
        return state

    return solve


def test_sample_source_error_log_keeps_total_samples() -> None:
    """An eval that errors mid-feed keeps its denominator on the log (#5814).

    `results` is absent (the eval died before scoring), and the dataset spec
    keeps describing only the seed (retry reuse depends on it), so without the
    header's running count nothing in the log says how many sample runs the
    attempt had accepted.
    """
    log = eval(
        Task(dataset=_GrowThenFailSource(), solver=[_fail_on_extra2(), generate()]),
        model="mockllm/model",
        max_samples=1,
        fail_on_error=True,
        retry_on_error=0,
    )[0]
    log = read_eval_log(log.location)
    assert log.status == "error"
    assert log.results is None
    assert log.eval.dataset.sample_ids == ["seed0", "seed1"]
    assert log.total_samples == 20


def test_sample_source_error_log_keeps_total_samples_through_rewrite() -> None:
    """Rewriting an errored log preserves the denominator (#5814).

    `write_eval_log` rebuilds the header through `log_finish`; without
    passing the count along, a rewritten log (and the same path used by
    `inspect log convert` and streaming `inspect score`) silently drops it
    back to `None`.
    """
    log = eval(
        Task(dataset=_GrowThenFailSource(), solver=[_fail_on_extra2(), generate()]),
        model="mockllm/model",
        max_samples=1,
        fail_on_error=True,
        retry_on_error=0,
    )[0]
    log = read_eval_log(log.location)
    assert log.total_samples == 20

    with tempfile.TemporaryDirectory() as tmp:
        rewritten = Path(tmp) / "rewritten.eval"
        write_eval_log(log, str(rewritten))
        reread = read_eval_log(str(rewritten))
        assert reread.status == "error"
        assert reread.total_samples == 20

        # header-only reads (used for listing/viewer) go through the
        # streaming header reader; the count must survive it too
        header = read_eval_log(str(rewritten), header_only=True)
        assert header.total_samples == 20

        # a persisted header edit (viewer tag/metadata) rewrites only the
        # header, rebuilt through _eval_log_header; the count must survive it
        edited_log = edit_eval_log(
            read_eval_log(str(rewritten), header_only=True),
            [TagsEdit(tags_add=["edited"])],
            ProvenanceData(author="test"),
        )
        write_eval_log(edited_log, str(rewritten), header_only=True)
        edited = read_eval_log(str(rewritten))
        assert "edited" in edited.tags
        assert edited.total_samples == 20

        # persisted JSON input keeps the count through the JSON header
        # reader (streaming) and a full read alike
        json_path = Path(tmp) / "rewritten.json"
        write_eval_log(log, str(json_path), format="json")
        assert read_eval_log(str(json_path), header_only=True).total_samples == 20
        assert read_eval_log(str(json_path)).total_samples == 20


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_sample_source_cancelled_before_completion_log_keeps_total_samples(
    tmp_path: Path,
    log_format: Literal["eval", "json"],
) -> None:
    """A cancelled eval keeps its accepted-run count, with nothing finished.

    The seed enqueues added work while it is still running (so acceptance is
    observable without waiting on the feed), both runs park before either
    completes, and the interrupt lands there: the log must finalize as
    cancelled, carry no results, and still count both accepted runs.
    """
    import os
    import signal
    import threading
    import time

    from inspect_ai import eval as inspect_eval

    seen: set[str] = set()
    both_parked = threading.Event()
    eval_returned = threading.Event()

    @solver(name="enqueue_then_park")
    def enqueue_then_park() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if str(state.sample_id) == "seed0":
                # enqueue added work from the still-running seed; the feed
                # loop wakes on enqueue and accepts the run (counting it)
                # before starting it
                enqueue_sample(Sample(id="next0", input="q"))
            seen.add(str(state.sample_id))
            if len(seen) >= 2:
                both_parked.set()
            await anyio.sleep(30)
            return state

        return solve

    def send_sigint() -> None:
        both_parked.wait(60)
        time.sleep(0.5)
        while not eval_returned.is_set():
            os.kill(os.getpid(), signal.SIGINT)
            eval_returned.wait(3)

    sigint_thread = threading.Thread(target=send_sigint, daemon=True)
    sigint_thread.start()

    class _EnqueueSeed(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [Sample(id="seed0", input="q")]

        async def next_samples(self) -> list[Sample] | None:
            await anyio.sleep(30)
            return None

    try:
        inspect_eval(
            Task(dataset=_EnqueueSeed(), solver=[enqueue_then_park()]),
            model="mockllm/model",
            max_samples=2,
            log_dir=str(tmp_path),
            log_format=log_format,
        )
    except KeyboardInterrupt:
        pass
    finally:
        eval_returned.set()
    sigint_thread.join(timeout=5)

    log_files = list_eval_logs(str(tmp_path))
    assert len(log_files) == 1
    reread = read_eval_log(log_files[0].name)
    assert reread.status == "cancelled"
    # no sample completed before the interrupt, so there are no results to
    # write — the header's count is the only denominator
    assert reread.results is None
    assert reread.total_samples == 2


def test_sample_source_seed_only_when_next_is_none() -> None:
    # next_samples() returns None immediately -> only the seed runs
    logs = eval(
        Task(dataset=_Generations(1), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["s0"]


def test_sample_complete_returning_samples_chains_generations() -> None:
    # the simplest source: return follow-up samples straight from
    # sample_complete, no next_samples(). The task chains until a completion
    # returns nothing.
    class _Chain(SampleSource):
        def __init__(self, count: int) -> None:
            self.count = count
            self._produced = 1  # s0 is the seed

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="s0", target="ok")]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if self._produced < self.count:
                name = f"s{self._produced}"
                self._produced += 1
                return [Sample(input=name, target="ok")]
            return None

    logs = eval(
        Task(dataset=_Chain(3), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["s0", "s1", "s2"]


def test_sample_source_factory_seed_and_callbacks() -> None:
    # from_samples() builds a SampleSource from a seed + callbacks (no
    # subclass); next_samples closes over shared state for two more samples
    produced = [1]
    samples_seen: list[str] = []

    async def next_samples() -> list[Sample] | None:
        if produced[0] < 3:
            name = f"s{produced[0]}"
            produced[0] += 1
            return [Sample(input=name, target="ok")]
        return None

    async def on_sample(sample: EvalSample) -> None:
        samples_seen.append(str(sample.input))

    source = SampleSource.from_samples(
        [Sample(input="s0", target="ok")],
        next_samples=next_samples,
        sample_complete=on_sample,
    )
    logs = eval(
        Task(dataset=source, solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["s0", "s1", "s2"]
    assert sorted(samples_seen) == ["s0", "s1", "s2"]


def test_sample_source_factory_seed_only_runs_once() -> None:
    # omitting next_samples stops after the seed (equivalent to a plain dataset)
    logs = eval(
        Task(
            dataset=SampleSource.from_samples([Sample(input="only", target="ok")]),
            solver=[generate()],
        ),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["only"]


def test_sample_source_empty_seed_pulls_from_next_samples() -> None:
    # an empty seed is allowed: the task starts by calling next_samples()
    produced = [False]

    class _EmptySeed(SampleSource):
        async def next_samples(self) -> list[Sample] | None:
            if not produced[0]:
                produced[0] = True
                return [Sample(input="only", target="ok")]
            return None

    logs = eval(
        Task(dataset=_EmptySeed(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["only"]


def test_sample_source_epochs_apply_to_injected_samples() -> None:
    # injected samples run for the task's configured epochs, like the seed
    class _Two(SampleSource):
        def __init__(self) -> None:
            self._done = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if not self._done:
                self._done = True
                return [Sample(input="added", target="ok")]
            return None

    logs = eval(
        Task(dataset=_Two(), solver=[generate()], epochs=2),
        model="mockllm/model",
        display="none",
    )
    log = logs[0]
    assert log.status == "success"
    runs = sorted((str(sample.input), sample.epoch) for sample in (log.samples or []))
    assert runs == [("added", 1), ("added", 2), ("seed", 1), ("seed", 2)]


def test_sample_source_explicit_and_auto_ids() -> None:
    # explicit injected ids are honored; a sample without an id gets a
    # unique string id, never the next integer
    class _Ids(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if not self._produced:
                self._produced = True
                return [
                    Sample(id=2, input="explicit", target="ok"),
                    Sample(input="auto", target="ok"),
                ]
            return None

    logs = eval(
        Task(dataset=_Ids(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    log = logs[0]
    assert log.status == "success"
    ids = {str(sample.input): sample.id for sample in (log.samples or [])}
    assert ids["seed"] == 1
    assert ids["explicit"] == 2
    assert isinstance(ids["auto"], str)


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
@pytest.mark.parametrize("log_format", ["eval", "json"])
@pytest.mark.parametrize("epochs,limit", [(1, None), (2, 5)])
def test_sample_source_duplicate_id_errors(
    epochs: int,
    limit: int | None,
    log_format: Literal["eval", "json"],
    backend: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # an injected sample whose id collides with an existing one fails the
    # task; a sample admitted earlier in the same batch still counts
    from inspect_ai._util._async import current_async_backend

    class _Dup(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            assert current_async_backend() == backend
            if not self._produced:
                self._produced = True
                return [
                    Sample(id=2, input="extra", target="ok"),
                    Sample(id=1, input="dup", target="ok"),
                ]
            return None

    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    logs = eval(
        Task(dataset=_Dup(), solver=[generate()]),
        model="mockllm/model",
        display="none",
        epochs=epochs,
        limit=limit,
        log_dir=str(tmp_path),
        log_format=log_format,
    )
    log = read_eval_log(logs[0].location)
    assert log.status == "error"
    assert "duplicate" in (log.error.message if log.error else "")
    # the seed and the admitted extra, each for every epoch
    assert log.total_samples == 2 * epochs


@scorer(metrics=[accuracy()])
def _record_scored_ids(scored: list[tuple[str | int, int]]) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        scored.append((state.sample_id, state.epoch))
        return Score(value=CORRECT)

    return score


_Add = tuple[str, int | None]


def _enqueue(adds: list[_Add]) -> None:
    for id, epoch in adds:
        enqueue_sample(Sample(id=id, input=id, target="ok"), epoch=epoch)


class _EpochAdds(SampleSource):
    """Seeds `seed`, enqueues `adds` once, and `then[(id, epoch)]` as that run completes."""

    def __init__(
        self,
        adds: list[_Add],
        seed: list[str] | None = None,
        then: dict[tuple[str, int], list[_Add]] | None = None,
    ) -> None:
        self._adds = adds
        self._seed = seed or []
        self._then = then or {}
        self._started = False

    def initial_samples(self) -> list[Sample]:
        return [Sample(id=id, input=id, target="ok") for id in self._seed]

    async def next_samples(self) -> list[Sample] | None:
        if self._started:
            return None
        self._started = True
        _enqueue(self._adds)
        return []

    async def sample_complete(self, sample: EvalSample) -> None:
        _enqueue(self._then.get((str(sample.id), sample.epoch), []))


def _runs(log: EvalLog) -> list[tuple[str, int]]:
    return sorted((str(sample.id), sample.epoch) for sample in log.samples or [])


def test_enqueue_sample_epoch_runs_one_id_as_distinct_epochs() -> None:
    # one sample enqueued as epochs 1..4 runs them concurrently, and as 5..6
    # once epoch 4 completed, every time under its own id (an RL harness
    # streaming repeated rollouts of one sample)
    solved: list[tuple[str | int, int]] = []
    scored: list[tuple[str | int, int]] = []
    all_started = anyio.Event()

    @solver
    def wait_for_group() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            solved.append((state.sample_id, state.epoch))
            if len(solved) == 4:
                all_started.set()
            if state.epoch <= 4:
                with anyio.fail_after(10):
                    await all_started.wait()
            return state

        return solve

    source = _EpochAdds(
        [("q", epoch) for epoch in range(1, 5)], then={("q", 4): [("q", 5), ("q", 6)]}
    )
    log = eval(
        Task(
            dataset=source, solver=[wait_for_group()], scorer=_record_scored_ids(scored)
        ),
        model="mockllm/model",
        display="none",
        max_samples=4,
    )[0]
    assert log.status == "success"
    expected = [("q", epoch) for epoch in range(1, 7)]
    assert sorted(solved[:4]) == expected[:4]
    assert sorted(solved) == sorted(scored) == _runs(log) == expected
    assert log.results is not None
    assert log.results.total_samples == 6
    assert log.results.scores[0].metrics["accuracy"].value == 1.0


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_read_eval_log_samples_includes_added_samples(
    log_format: Literal["eval", "json"], tmp_path: Path
) -> None:
    # the header's sample_ids stay seed-sized, so samples the source added
    # (including an explicit epoch above `epochs` and an empty id) must still
    # be read back
    source = _EpochAdds(
        [("rerun", 3)],
        seed=["seed"],
        then={("seed", 1): [("followup", None), ("", None)]},
    )
    log = eval(
        Task(dataset=source, solver=[generate()]),
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path),
        log_format=log_format,
    )[0]
    assert log.status == "success"
    assert log.eval.dataset.sample_ids == ["seed"]
    expected = [("", 1), ("followup", 1), ("rerun", 3), ("seed", 1)]
    assert _runs(log) == expected
    samples = read_eval_log_samples(log.location)
    assert sorted((str(sample.id), sample.epoch) for sample in samples) == expected


@pytest.mark.parametrize(
    "seed,adds,expected",
    [
        # an explicit epoch runs once, whatever the task's epochs; a sample
        # added without one runs every epoch, like the seed
        (
            ["seed"],
            [("once", 7), ("all", None)],
            [("all", 1), ("all", 2), ("once", 7), ("seed", 1), ("seed", 2)],
        ),
        # adds that don't collide mix: without an epoch then a further epoch,
        # the reverse, and a seed id run as a further epoch
        ([], [("q", None), ("q", 3)], [("q", 1), ("q", 2), ("q", 3)]),
        ([], [("q", 3), ("q", None)], [("q", 1), ("q", 2), ("q", 3)]),
        (["q"], [("q", 4)], [("q", 1), ("q", 2), ("q", 4)]),
        # each (id, epoch) is reserved once, in whichever form it was added
        ([], [("q", 1), ("q", 1)], "duplicate"),
        (["q"], [("q", 2)], "duplicate"),
        ([], [("q", None), ("q", 2)], "duplicate"),
        ([], [("q", 1), ("q", None)], "duplicate"),
        # an invalid epoch raises from enqueue_sample() itself
        *[
            ([], [("q", epoch)], "epoch must be an integer of 1 or more")
            for epoch in (0, -1, True, 1.0)
        ],
    ],
)
def test_enqueue_sample_epoch_runs(
    seed: list[str], adds: list[Any], expected: list[tuple[str, int]] | str
) -> None:
    log = eval(
        Task(dataset=_EpochAdds(adds, seed), solver=[generate()], epochs=2),
        model="mockllm/model",
        display="none",
    )[0]
    if isinstance(expected, str):
        assert log.status == "error"
        assert expected in (log.error.message if log.error else "")
    else:
        assert log.status == "success"
        assert _runs(log) == expected


@pytest.mark.parametrize(
    "seed,adds,expected",
    [
        # further epochs of an admitted id run; a new id beyond the limit
        # (and its later epochs) is ignored
        (
            [],
            [("a", 1), ("b", 1), ("a", 2), ("c", 1), ("c", 2)],
            [("a", 1), ("a", 2), ("b", 1)],
        ),
        # an id admitted in any form (seed, without an epoch, with one) is one
        # sample
        (
            ["s"],
            [("s", 3), ("a", None), ("a", 2), ("b", 1)],
            [("a", 1), ("a", 2), ("s", 1), ("s", 3)],
        ),
    ],
)
def test_enqueue_sample_epoch_limit_counts_samples(
    seed: list[str], adds: list[_Add], expected: list[tuple[str, int]]
) -> None:
    log = eval(
        Task(dataset=_EpochAdds(adds, seed), solver=[generate()]),
        model="mockllm/model",
        display="none",
        limit=2,
    )[0]
    assert log.status == "success"
    assert _runs(log) == expected


@pytest.mark.parametrize("epoch,expected", [(2, "dropped"), (1, "duplicate")])
def test_enqueue_sample_epoch_of_seed_id_trimmed_by_limit(
    epoch: int, expected: str
) -> None:
    # "u" is trimmed from the seed by the limit but keeps its seed epoch 1:
    # a further epoch of it is an over-limit sample, epoch 1 a duplicate (as
    # it would be without the limit)
    log = eval(
        Task(
            dataset=_EpochAdds([], ["s", "t", "u"], then={("s", 1): [("u", epoch)]}),
            solver=[generate()],
        ),
        model="mockllm/model",
        display="none",
        limit=2,
    )[0]
    if expected == "dropped":
        assert log.status == "success"
        assert _runs(log) == [("s", 1), ("t", 1)]
    else:
        assert log.status == "error"
        assert "duplicate" in (log.error.message if log.error else "")


class _LimitedRollouts(SampleSource):
    """Runs epochs of `q`: the seed, two per pull, and callback follow-ups.

    `q` is seeded when `seed`; each pull adds two epochs from epoch 10; each
    completion below epoch `followup_until` adds the next epoch.
    """

    def __init__(self, seed: bool, followup_until: int) -> None:
        self.sample = Sample(id="q", input="q", target="ok")
        self.seed = seed
        self.followup_until = followup_until
        self.next_calls = 0

    def initial_samples(self) -> list[Sample]:
        return [self.sample] if self.seed else []

    async def next_samples(self) -> list[Sample] | None:
        self.next_calls += 1
        if self.next_calls > 3:
            return None
        first = 8 + 2 * self.next_calls
        enqueue_sample(self.sample, epoch=first)
        enqueue_sample(self.sample, epoch=first + 1)
        return []

    async def sample_complete(self, sample: EvalSample) -> None:
        if sample.epoch < self.followup_until:
            enqueue_sample(self.sample, epoch=sample.epoch + 1)


@pytest.mark.parametrize(
    "seed,followup_until,expected_epochs,next_calls",
    [
        # the seed reaches the limit: the source is never pulled
        (True, 0, [1], 0),
        # the first pull reaches the limit: its further epoch of the admitted
        # id runs, but there is no second pull
        (False, 0, [10, 11], 1),
        # further epochs enqueued from sample_complete still run
        (True, 3, [1, 2, 3], 0),
    ],
)
def test_enqueue_sample_epoch_limit_ends_the_source(
    seed: bool, followup_until: int, expected_epochs: list[int], next_calls: int
) -> None:
    source = _LimitedRollouts(seed, followup_until)
    log = eval(
        Task(dataset=source, solver=[generate()]),
        model="mockllm/model",
        display="none",
        limit=1,
    )[0]
    assert log.status == "success"
    assert _runs(log) == [("q", epoch) for epoch in expected_epochs]
    assert source.next_calls == next_calls


def test_live_injection_runs_concurrently_with_in_flight_sample() -> None:
    # Discriminates live injection from batch-at-a-time: a sample injected
    # mid-run must start while another sample is still in flight. "blocker"
    # parks until "injected" releases it, and "injected" is only enqueued (by
    # "injector") once the task is already underway — so only live injection
    # lets this finish (the fail_after turns a regression into a fast failure
    # instead of a hang).
    released: anyio.Event | None = None
    order: list[str] = []

    @solver
    def router() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            assert released is not None
            if state.input_text == "blocker":
                order.append("blocker-start")
                with anyio.fail_after(10):
                    await released.wait()
                order.append("blocker-end")
            elif state.input_text == "injector":
                enqueue_sample(Sample(input="injected", target="ok"))
            elif state.input_text == "injected":
                order.append("injected")
                released.set()
            return state

        return solve

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [
                Sample(input="blocker", target="ok"),
                Sample(input="injector", target="ok"),
            ]

        async def next_samples(self) -> list[Sample] | None:
            return None

    released = anyio.Event()
    logs = eval(
        Task(dataset=_Src(), solver=[router()]),
        model="mockllm/model",
        display="none",
    )
    log = logs[0]
    assert log.status == "success"
    # blocker only reaches its end if the injected sample ran while it blocked
    assert "blocker-end" in order
    assert _sample_inputs(log) == ["blocker", "injected", "injector"]


def test_sample_complete_fires_for_per_sample_cancel() -> None:
    """A per-sample `cancel` interrupt still notifies the source.

    Only a task-level unwind skips `sample_complete`; a sample the operator
    cancelled individually completes (as cancelled) while the task runs on,
    so a source waiting on it must hear about it.
    """
    from inspect_ai.log._samples import sample_active

    completed: list[str] = []

    async def on_complete(sample: EvalSample) -> list[Sample] | None:
        completed.append(str(sample.id))
        return None

    @solver(name="self_cancel_solver")
    def self_cancel_solver() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "a":
                active = sample_active()
                assert active is not None
                active.interrupt("cancel")
                await anyio.sleep(10)
            return state

        return solve

    source = SampleSource.from_samples(
        [Sample(id="a", input="x"), Sample(id="b", input="x")],
        sample_complete=on_complete,
    )
    with tempfile.TemporaryDirectory() as log_dir:
        logs = eval(
            Task(dataset=source, solver=self_cancel_solver(), name="per_sample_cancel"),
            model="mockllm/model",
            log_dir=log_dir,
        )
        log = read_eval_log(logs[0].location)
        assert log.status == "success"
        assert sorted(completed) == ["a", "b"]
        assert log.samples is not None
        cancelled = next(s for s in log.samples if s.id == "a")
        assert cancelled.error is not None


def test_sample_complete_skipped_for_task_cancel() -> None:
    """A task-level cancel does not notify the source for any sample.

    Unlike a per-sample cancel, `cancel_task(..., action="cancel")` unwinds
    the whole task: every in-flight sample (the one issuing the cancel and a
    sibling still running) is resolved as cancelled by the task unwind, and
    `sample_complete` fires for none of them.
    """
    from inspect_ai._control.cancel import cancel_task as ctl_cancel_task
    from inspect_ai._control.eval_state import get_eval_states

    completed: list[str] = []
    sibling_started = anyio.Event()

    async def on_complete(sample: EvalSample) -> list[Sample] | None:
        completed.append(str(sample.id))
        return None

    @solver(name="task_cancel_solver")
    def task_cancel_solver() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "a":
                # wait for sibling `b` to be in flight before the task-level
                # cancel lands, so the unwind resolves both samples
                await sibling_started.wait()
                result = ctl_cancel_task(get_eval_states()[0].task_id, action="cancel")
                assert result is not None and result["ok"] is True
            else:
                sibling_started.set()
            await anyio.sleep(10)
            return state

        return solve

    source = SampleSource.from_samples(
        [Sample(id="a", input="x"), Sample(id="b", input="x")],
        sample_complete=on_complete,
    )
    with tempfile.TemporaryDirectory() as log_dir:
        logs = eval(
            Task(dataset=source, solver=task_cancel_solver(), name="task_cancel"),
            model="mockllm/model",
            log_dir=log_dir,
        )
        log = read_eval_log(logs[0].location)
        # an operator task cancel is logged as an error (not "cancelled", which
        # eval_set would take for an external ^C)
        assert log.status == "error"
        assert log.error is not None and "cancelled by user" in log.error.message
        assert log.samples is not None and len(log.samples) == 2
        assert all(s.error is not None for s in log.samples)
        assert completed == []


async def _wait_at_queue(eval_id: str, sample_id: str) -> None:
    """Poll a dry-run cancel until ``sample_id`` reads as parked at the queue.

    Only the queued row carries ``status == "cancelled"`` (a running sample's
    interrupt row reports ``changed`` with no status), so matching on it
    guarantees the follow-up real cancel exercises the queued path.
    """
    from inspect_ai._control.cancel import cancel_sample

    with anyio.fail_after(60):
        while True:
            probe = await cancel_sample(
                eval_id, sample_id, 1, action="cancel", dry_run=True
            )
            if (
                probe is not None
                and probe.get("ok")
                and probe.get("changed")
                and probe.get("status") == "cancelled"
            ):
                return
            await anyio.sleep(0.01)


def test_sample_abandoned_fires_for_queued_sample_cancel() -> None:
    """Cancelling a sample still parked in the queue notifies the source.

    The orchestrator pattern: sample `a` enqueues a rollout `b` and waits for
    the source to hear about it. `b` parks behind `blocker` (two slots, both
    held), the operator cancels it before it starts, and — since nothing was
    ever logged for it — the source is told via `sample_abandoned` (not
    `sample_complete`) once the run leaves the queue. The follow-up the
    callback returns runs like any enqueued sample.
    """
    from inspect_ai._control.cancel import cancel_sample
    from inspect_ai._control.eval_state import get_eval_states

    completed: list[str] = []
    abandoned: list[tuple[str, str, int]] = []
    abandoned_event = anyio.Event()
    blocker_started = anyio.Event()
    blocker_release = anyio.Event()

    async def on_complete(sample: EvalSample) -> list[Sample] | None:
        completed.append(str(sample.id))
        return None

    async def on_abandoned(sample: Sample, epoch: int) -> list[Sample] | None:
        abandoned.append((str(sample.id), str(sample.input), epoch))
        abandoned_event.set()
        return [Sample(id="c", input="replacement")]

    @solver(name="queued_cancel_orchestrator")
    def orchestrator() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "blocker":
                blocker_started.set()
                await blocker_release.wait()
            elif state.sample_id == "a":
                # both slots held before the rollout is enqueued, so it parks
                await blocker_started.wait()
                enqueue_sample(Sample(id="b", input="rollout"))
                eval_id = get_eval_states()[0].eval_id
                await _wait_at_queue(eval_id, "b")
                result = await cancel_sample(eval_id, "b", 1, action="cancel")
                assert result is not None
                assert result["ok"] is True and result["changed"] is True
                # the cancelled run leaves the queue once a slot frees
                blocker_release.set()
                with anyio.fail_after(30):
                    await abandoned_event.wait()
            return state

        return solve

    source = SampleSource.from_samples(
        [Sample(id="a", input="orchestrator"), Sample(id="blocker", input="x")],
        sample_complete=on_complete,
        sample_abandoned=on_abandoned,
    )
    with tempfile.TemporaryDirectory() as log_dir:
        logs = eval(
            Task(dataset=source, solver=orchestrator(), name="queued_cancel"),
            model="mockllm/model",
            log_dir=log_dir,
            max_samples=2,
        )
        log = read_eval_log(logs[0].location)
        assert log.status == "success"
        assert abandoned == [("b", "rollout", 1)]
        # the cancelled sample completes nowhere; the replacement ran
        assert sorted(completed) == ["a", "blocker", "c"]
        assert _sample_inputs(log) == ["orchestrator", "replacement", "x"]


def test_sample_abandoned_fires_for_drain_window_cancel() -> None:
    """A cancel landing in an errored sample's pre-retry drain window notifies.

    The interrupt arrives after the attempt's task group exited and before
    the retry decision, so it only suppresses the retry: the sample is
    abandoned as cancelled with nothing logged. The source hears about it via
    `sample_abandoned`; `sample_complete` never fires for it.
    """
    from inspect_ai._control.cancel import cancel_sample
    from inspect_ai._control.eval_state import get_eval_states

    attempts = 0
    completed: list[str] = []
    abandoned: list[tuple[str, int]] = []

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [Sample(id="a", input="x"), Sample(id="b", input="x")]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            completed.append(str(sample.id))
            return None

        async def sample_abandoned(
            self, sample: Sample, epoch: int
        ) -> list[Sample] | None:
            abandoned.append((str(sample.id), epoch))
            return None

    @solver(name="drain_window_cancel_solver")
    def erroring_solver() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            nonlocal attempts
            if state.sample_id == "a":
                attempts += 1
                raise RuntimeError("boom")
            return state

        return solve

    async def cleanup(state: TaskState) -> None:
        # runs in the errored attempt's drain window, where the sample still
        # reads as in flight and a per-sample cancel stamps its interrupt
        if state.sample_id == "a" and attempts == 1:
            eval_id = get_eval_states()[0].eval_id
            result = await cancel_sample(eval_id, "a", 1, action="cancel")
            assert result is not None
            assert result["ok"] is True and result["changed"] is True

    with tempfile.TemporaryDirectory() as log_dir:
        logs = eval(
            Task(
                dataset=_Src(),
                solver=erroring_solver(),
                cleanup=cleanup,
                name="drain_window_cancel",
            ),
            model="mockllm/model",
            log_dir=log_dir,
            retry_on_error=2,
        )
        log = read_eval_log(logs[0].location)
        assert log.status == "success"
        # the retry was suppressed and the sample abandoned, never logged
        assert attempts == 1
        assert abandoned == [("a", 1)]
        assert completed == ["b"]
        assert _sample_inputs(log) == ["x"]
        assert log.samples is not None and log.samples[0].id == "b"


def test_sample_abandoned_fires_for_drain_of_queued_sample() -> None:
    """A graceful task drain abandoning a queued sample notifies the source.

    `ctl task cancel --action drain` leaves in-flight samples to finish and
    abandons queued ones at queue exit. An in-flight orchestrator waiting on
    its queued rollout would otherwise wait forever, so the abandon is
    delivered via `sample_abandoned` — the graceful stamp doesn't unwind the
    task (unlike an abort, which notifies for nothing).
    """
    from inspect_ai._control.cancel import drain_task
    from inspect_ai._control.eval_state import get_eval_states

    completed: list[str] = []
    abandoned: list[tuple[str, int]] = []
    abandoned_event = anyio.Event()
    blocker_started = anyio.Event()
    blocker_release = anyio.Event()

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [Sample(id="a", input="x"), Sample(id="blocker", input="x")]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            completed.append(str(sample.id))
            return None

        async def sample_abandoned(
            self, sample: Sample, epoch: int
        ) -> list[Sample] | None:
            abandoned.append((str(sample.id), epoch))
            abandoned_event.set()
            return None

    @solver(name="drain_orchestrator")
    def orchestrator() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "blocker":
                blocker_started.set()
                await blocker_release.wait()
            elif state.sample_id == "a":
                await blocker_started.wait()
                enqueue_sample(Sample(id="b", input="rollout"))
                state_ = get_eval_states()[0]
                await _wait_at_queue(state_.eval_id, "b")
                result = drain_task(state_.task_id)
                assert result is not None and result["ok"] is True
                blocker_release.set()
                with anyio.fail_after(30):
                    await abandoned_event.wait()
            return state

        return solve

    with tempfile.TemporaryDirectory() as log_dir:
        logs = eval(
            Task(dataset=_Src(), solver=orchestrator(), name="drain_queued"),
            model="mockllm/model",
            log_dir=log_dir,
            max_samples=2,
        )
        log = read_eval_log(logs[0].location)
        assert log.status == "success"
        assert abandoned == [("b", 1)]
        assert sorted(completed) == ["a", "blocker"]
        assert sorted(str(s.id) for s in (log.samples or [])) == ["a", "blocker"]


def test_enqueue_sample_rejected_outside_sample_source_task() -> None:
    # enqueue_sample() requires a running SampleSource-driven task: a plain
    # task has a fixed sample set (no loop to run additions)
    @solver
    def bad() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            enqueue_sample(Sample(input="x"))
            return state

        return solve

    logs = eval(
        Task(dataset=[Sample(input="plain")], solver=[bad()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "error"
    assert "SampleSource" in (logs[0].error.message if logs[0].error else "")


def test_enqueue_sample_rejected_outside_task() -> None:
    with pytest.raises(RuntimeError, match="SampleSource"):
        enqueue_sample(Sample(input="x"))


def test_enqueue_sample_epoch_requires_an_id() -> None:
    # a sample without an id gets a fresh id each time it is added, so its
    # explicit epochs could never share one: refused before it is queued
    with pytest.raises(ValueError, match="requires each sample to have an id"):
        enqueue_sample([Sample(id="q", input="x"), Sample(input="y")], epoch=2)


class _TrackedGenerations(_Generations):
    """`_Generations` that counts `next_samples()` calls."""

    def __init__(self, count: int) -> None:
        super().__init__(count)
        self.next_calls = 0

    async def next_samples(self) -> list[Sample] | None:
        self.next_calls += 1
        return await super().next_samples()


def test_sample_source_limit_caps_total_samples() -> None:
    # --limit caps the total samples (seed + produced): limit 3 with a
    # 1-sample seed leaves a budget of 2, so a source that would produce 10
    # runs only s0..s2 (and the task still succeeds), and the source is not
    # consulted again once s2 spent the budget
    source = _TrackedGenerations(10)
    logs = eval(
        Task(dataset=source, solver=[generate()]),
        model="mockllm/model",
        display="none",
        limit=3,
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["s0", "s1", "s2"]
    assert source.next_calls == 2


def test_sample_source_limit_consumed_by_seed_skips_source() -> None:
    # a limit fully consumed by the seed ends the task without consulting
    # the source at all
    source = _TrackedGenerations(10)
    logs = eval(
        Task(dataset=source, solver=[generate()]),
        model="mockllm/model",
        display="none",
        limit=1,
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["s0"]
    assert source.next_calls == 0


def test_sample_source_limit_truncates_batch() -> None:
    # a produced batch larger than the remaining budget is truncated
    class _Batch(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="s0", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if not self._produced:
                self._produced = True
                return [Sample(input=f"b{i}", target="ok") for i in range(3)]
            return None

    logs = eval(
        Task(dataset=_Batch(), solver=[generate()]),
        model="mockllm/model",
        display="none",
        limit=2,
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["b0", "s0"]


def test_sample_source_limit_counts_samples_not_epoch_runs() -> None:
    # the limit counts samples: each sample within it still runs all epochs
    logs = eval(
        Task(dataset=_TrackedGenerations(10), solver=[generate()], epochs=2),
        model="mockllm/model",
        display="none",
        limit=2,
    )
    log = logs[0]
    assert log.status == "success"
    runs = sorted((str(sample.input), sample.epoch) for sample in (log.samples or []))
    assert runs == [("s0", 1), ("s0", 2), ("s1", 1), ("s1", 2)]


class _IdsSource(SampleSource):
    """Seed ids 1/2; produces ids 3/4 once."""

    def __init__(self) -> None:
        self._produced = False

    def initial_samples(self) -> list[Sample]:
        return [
            Sample(id=1, input="one", target="ok"),
            Sample(id=2, input="two", target="ok"),
        ]

    async def next_samples(self) -> list[Sample] | None:
        if not self._produced:
            self._produced = True
            return [
                Sample(id=3, input="three", target="ok"),
                Sample(id=4, input="four", target="ok"),
            ]
        return None


@pytest.mark.parametrize("sample_id", [[1, 3], "[13]"])
def test_sample_source_sample_id_filters_produced_samples(
    sample_id: list[int] | str,
) -> None:
    # --sample-id filters samples the source produces, not just the seed
    logs = eval(
        Task(dataset=_IdsSource(), solver=[generate()]),
        model="mockllm/model",
        display="none",
        sample_id=sample_id,
    )
    log = logs[0]
    assert log.status == "success"
    assert sorted(sample.id for sample in (log.samples or [])) == [1, 3]


def test_sample_source_unaddressed_task_never_polls_source() -> None:
    # a source task that no `task:id` selector names runs no samples, and its
    # source is never consulted (a source may block until its samples finish,
    # and none of them will run)
    class _Blocking(SampleSource):
        def __init__(self) -> None:
            self.polled = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            self.polled = True
            await anyio.Event().wait()
            return None

    source = _Blocking()
    foo = Task(name="foo", dataset=[Sample(id=1, input="hi", target="ok")])
    blocker = Task(name="blocker", dataset=source, solver=[generate()])
    logs = eval(
        [foo, blocker], model="mockllm/model", display="none", sample_id="foo:1"
    )
    assert [log.status for log in logs] == ["success", "success"]
    assert [sample.id for sample in (logs[0].samples or [])] == [1]
    assert not logs[1].samples
    assert not source.polled


def test_sample_source_sample_id_missing_from_seed_ok() -> None:
    # a requested id absent from the seed is not an error — the source may
    # produce it while the task runs
    logs = eval(
        Task(dataset=_IdsSource(), solver=[generate()]),
        model="mockllm/model",
        display="none",
        sample_id=4,
    )
    log = logs[0]
    assert log.status == "success"
    assert [sample.id for sample in (log.samples or [])] == [4]


def test_sample_source_enqueue_during_terminal_next_samples() -> None:
    # samples enqueued while next_samples() is returning None still run
    # (the dispatcher drains once more before finishing)
    class _Late(SampleSource):
        def __init__(self) -> None:
            self.calls = 0

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            self.calls += 1
            if self.calls == 1:
                enqueue_sample(Sample(input="late", target="ok"))
            return None

    logs = eval(
        Task(dataset=_Late(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sample_inputs(logs[0]) == ["late", "seed"]


# frozen so specs embedding it stay hashable (sandbox startup sets them)
class _SandboxConfig(BaseModel, frozen=True):
    name: str


_sandbox_events: list[str] = []


def _config_name(config: SandboxEnvironmentConfigType | None) -> str:
    assert isinstance(config, _SandboxConfig)
    return config.name


@sandboxenv(name="source_events")
class _EventsSandbox(SandboxEnvironment):
    """Sandboxenv that records task/sample lifecycle events by config name."""

    @override
    @classmethod
    def config_deserialize(cls, config: dict[str, Any]) -> BaseModel:
        return _SandboxConfig(**config)

    @override
    @classmethod
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        name = _config_name(config)
        _sandbox_events.append(f"task_init:{name}")
        if name.startswith("bad"):
            raise RuntimeError(f"task_init failed for {name}")

    @override
    @classmethod
    async def task_init_environment(
        cls, config: SandboxEnvironmentConfigType | None, metadata: dict[str, str]
    ) -> dict[str, str]:
        if "bad_env" in metadata:
            raise RuntimeError("task_init_environment failed")
        return {}

    @override
    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        _sandbox_events.append(f"sample_init:{_config_name(config)}")
        return {"default": _EventsSandbox()}

    @override
    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        pass

    @override
    @classmethod
    async def task_cleanup(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None, cleanup: bool
    ) -> None:
        _sandbox_events.append(f"task_cleanup:{_config_name(config)}")

    @override
    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        raise NotImplementedError

    @override
    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        raise NotImplementedError

    @overload
    async def read_file(
        self, file: str, text: Literal[True] = True, *, user: str | None = None
    ) -> str: ...

    @overload
    async def read_file(
        self, file: str, text: Literal[False], *, user: str | None = None
    ) -> bytes: ...

    @override
    async def read_file(
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> str | bytes:
        raise NotImplementedError


def test_sample_source_sandbox_startup_without_seed() -> None:
    # sandboxes don't require a seed: with an empty seed and a task-level
    # sandbox, the config is initialized (task_init) before the first added
    # sample runs, and its task_cleanup runs at the end of the run
    _sandbox_events.clear()

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        async def next_samples(self) -> list[Sample] | None:
            if not self._produced:
                self._produced = True
                return [Sample(input="added", target="ok")]
            return None

    logs = eval(
        Task(
            dataset=_Src(),
            solver=[generate()],
            sandbox=SandboxEnvironmentSpec("source_events", _SandboxConfig(name="A")),
        ),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sandbox_events.index("task_init:A") < _sandbox_events.index("sample_init:A")
    assert "task_cleanup:A" in _sandbox_events


def test_sample_source_sandbox_startup_for_added_config() -> None:
    # a sandbox config first seen in added samples gets task_init once (not
    # per sample) before any of them runs; the seed's config isn't re-inited
    _sandbox_events.clear()

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if not self._produced:
                self._produced = True
                sandbox = SandboxEnvironmentSpec(
                    "source_events", _SandboxConfig(name="B")
                )
                return [
                    Sample(input="added1", target="ok", sandbox=sandbox),
                    Sample(input="added2", target="ok", sandbox=sandbox),
                ]
            return None

    logs = eval(
        Task(
            dataset=_Src(),
            solver=[generate()],
            sandbox=SandboxEnvironmentSpec("source_events", _SandboxConfig(name="A")),
        ),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sandbox_events.count("task_init:A") == 1
    assert _sandbox_events.count("task_init:B") == 1
    assert _sandbox_events.index("task_init:B") < _sandbox_events.index("sample_init:B")
    assert _sandbox_events.count("sample_init:B") == 2
    assert "task_cleanup:A" in _sandbox_events
    assert "task_cleanup:B" in _sandbox_events


def test_sample_source_sandbox_same_config_not_reinited() -> None:
    # added samples reusing the seed's config don't trigger another task_init
    _sandbox_events.clear()

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if not self._produced:
                self._produced = True
                return [Sample(input="added", target="ok")]
            return None

    logs = eval(
        Task(
            dataset=_Src(),
            solver=[generate()],
            sandbox=SandboxEnvironmentSpec("source_events", _SandboxConfig(name="A")),
        ),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    assert _sandbox_events.count("task_init:A") == 1
    assert _sandbox_events.count("sample_init:A") == 2
    assert _sandbox_events.count("task_cleanup:A") == 1


class _AddedSandboxSource(SampleSource):
    """Seeds one sample, then adds each batch once nothing is in flight."""

    def __init__(self, batches: list[list[Sample]]) -> None:
        self._batches = batches

    def initial_samples(self) -> list[Sample]:
        return [Sample(id="seed", input="seed", target="ok")]

    async def next_samples(self) -> list[Sample] | None:
        return self._batches.pop(0) if self._batches else None


def test_sample_source_failed_sandbox_setup_fails_only_its_samples() -> None:
    # an added sample whose configuration fails setup (task_init, or resolving
    # its configuration) errors alone: the task and its other samples carry
    # on, and the failed configuration is not set up again in the run, not
    # for a later batch nor for a sample's error retry
    _sandbox_events.clear()
    bad = SandboxEnvironmentSpec("source_events", _SandboxConfig(name="bad"))
    good = SandboxEnvironmentSpec("source_events", _SandboxConfig(name="B"))
    source = _AddedSandboxSource(
        [
            [
                Sample(id="bad1", input="bad1", target="ok", sandbox=bad),
                Sample(id="good", input="good", target="ok", sandbox=good),
            ],
            [
                Sample(id="bad2", input="bad2", target="ok", sandbox=bad),
                Sample(
                    id="bad_env", input="bad_env", target="ok", metadata={"bad_env": 1}
                ),
            ],
        ]
    )

    logs = eval(
        Task(
            dataset=source,
            solver=[generate()],
            sandbox=SandboxEnvironmentSpec("source_events", _SandboxConfig(name="A")),
            fail_on_error=False,
        ),
        model="mockllm/model",
        retry_on_error=1,
        display="none",
    )

    assert logs[0].status == "success"
    assert logs[0].samples is not None
    errors = {
        sample.id: sample.error.message if sample.error else None
        for sample in logs[0].samples
    }
    assert errors["seed"] is None and errors["good"] is None
    for id in ["bad1", "bad2"]:
        message = errors[id]
        assert message is not None
        assert "Sandbox setup failed" in message
        assert "task_init failed for bad" in message
    assert errors["bad_env"] is not None
    assert "Sandbox setup failed" in errors["bad_env"]
    assert "task_init_environment failed" in errors["bad_env"]
    retried = {sample.id: len(sample.error_retries or []) for sample in logs[0].samples}
    assert retried["bad1"] == 1 and retried["bad2"] == 1
    assert _sandbox_events.count("task_init:bad") == 1
    assert "sample_init:bad" not in _sandbox_events
    assert "task_cleanup:bad" not in _sandbox_events
    assert _sandbox_events.count("sample_init:B") == 1


def test_sample_source_failed_sandbox_setup_keeps_only_its_sample() -> None:
    # the kept setup error holds its own sample (requeueable), not its batch:
    # a sibling from the same batch is freed once it completes
    _sandbox_events.clear()
    refs: dict[str, weakref.ref[Sample]] = {}
    alive: dict[str, bool] = {}

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._calls = 0

        def initial_samples(self) -> list[Sample]:
            return [Sample(id="seed", input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            self._calls += 1
            if self._calls == 1:
                batch = [
                    Sample(
                        id="bad_env",
                        input="bad_env",
                        target="ok",
                        metadata={"bad_env": 1},
                    ),
                    Sample(id="good", input="good", target="ok"),
                ]
                refs.update({str(sample.id): weakref.ref(sample) for sample in batch})
                return batch
            if self._calls == 2:
                # the feeder holds the last batch it was given until the next
                return [Sample(id="next", input="next", target="ok")]
            gc.collect()
            alive.update({id: ref() is not None for id, ref in refs.items()})
            return None

    logs = eval(
        Task(
            dataset=_Src(),
            solver=[generate()],
            sandbox=SandboxEnvironmentSpec("source_events", _SandboxConfig(name="A")),
            fail_on_error=False,
        ),
        model="mockllm/model",
        display="none",
    )

    assert logs[0].status == "success"
    assert logs[0].samples is not None
    [errored] = [sample for sample in logs[0].samples if sample.id == "bad_env"]
    assert errored.error is not None
    assert alive == {"bad_env": True, "good": False}


async def test_sample_source_failed_sandbox_setup_spares_a_running_sibling() -> None:
    # an added sample fails setup while a sibling is running: the sibling
    # finishes, and a sample added afterwards runs in the same task
    _sandbox_events.clear()
    sibling_started = anyio.Event()
    released = anyio.Event()
    order: list[str] = []
    bad = SandboxEnvironmentSpec("source_events", _SandboxConfig(name="bad"))

    @solver
    def router() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.input_text == "sibling":
                sibling_started.set()
                with anyio.fail_after(10):
                    await released.wait()
                order.append("sibling-end")
            elif state.input_text == "injector":
                await sibling_started.wait()
                enqueue_sample(Sample(id="bad", input="bad", target="ok", sandbox=bad))
            elif state.input_text == "after":
                order.append("after")
            return state

        return solve

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [
                Sample(id="sibling", input="sibling", target="ok"),
                Sample(id="injector", input="injector", target="ok"),
            ]

        async def next_samples(self) -> list[Sample] | None:
            return None

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id != "bad":
                return None
            order.append("bad-errored" if sample.error else "bad-ok")
            released.set()
            return [Sample(id="after", input="after", target="ok")]

    with anyio.fail_after(30):
        logs = await eval_async(
            Task(dataset=_Src(), solver=[router()], fail_on_error=False),
            model="mockllm/model",
        )

    [log] = logs
    assert log.status == "success"
    assert log.samples is not None
    errors = {sample.id: sample.error for sample in log.samples}
    assert errors.keys() == {"sibling", "injector", "bad", "after"}
    assert errors["bad"] is not None
    assert "task_init failed for bad" in errors["bad"].message
    assert errors["sibling"] is None and errors["after"] is None
    assert order[0] == "bad-errored"
    assert sorted(order[1:]) == ["after", "sibling-end"]


def test_sample_source_failed_sandbox_setup_counts_under_fail_on_error() -> None:
    # the failed setup is an ordinary sample error: under the default
    # fail_on_error it fails the task as any sample error does
    _sandbox_events.clear()
    bad = SandboxEnvironmentSpec("source_events", _SandboxConfig(name="bad"))
    source = _AddedSandboxSource(
        [[Sample(id="bad1", input="bad1", target="ok", sandbox=bad)]]
    )

    logs = eval(
        Task(dataset=source, solver=[generate()]),
        model="mockllm/model",
        display="none",
    )

    assert logs[0].status == "error"
    assert logs[0].error is not None
    assert "Sandbox setup failed" in logs[0].error.message
    assert "task_init failed for bad" in logs[0].error.message
    assert logs[0].samples is not None
    [errored] = [sample for sample in logs[0].samples if sample.id == "bad1"]
    assert errored.error is not None


class _SampleHookLog(Hooks):
    """Records each sample's lifecycle hooks and event types, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def on_sample_start(self, data: SampleStart) -> None:
        self.calls.append((data.sample_id, "start"))

    async def on_sample_attempt_start(self, data: SampleAttemptStart) -> None:
        self.calls.append((data.sample_id, "attempt_start"))

    async def on_sample_event(self, data: SampleEvent) -> None:
        self.calls.append((data.sample_id, f"event:{data.event.event}"))

    async def on_sample_attempt_end(self, data: SampleAttemptEnd) -> None:
        self.calls.append((data.sample_id, "attempt_end"))

    async def on_sample_end(self, data: SampleEnd) -> None:
        self.calls.append((data.sample_id, "end"))

    def of(self, uuid: str) -> list[str]:
        return [call for id, call in self.calls if id == uuid]


@contextmanager
def _sample_hook_log() -> Generator[_SampleHookLog, None, None]:
    name = "test_sample_source_hook_log"

    @hooks(name, description="records sample hooks")
    def _hook_log() -> type[_SampleHookLog]:
        return _SampleHookLog

    hook = registry_lookup("hooks", name)
    assert isinstance(hook, _SampleHookLog)
    try:
        yield hook
    finally:
        del _registry[f"hooks:{name}"]


@pytest.mark.parametrize("retries", [0, 1])
async def test_sample_source_failed_sandbox_setup_is_scored_on_error(
    retries: int,
) -> None:
    # under score_on_error the failed setup is scored on its final attempt,
    # without a sandbox, like any other sample error, and its hooks see the
    # sample start, each attempt and the score event before the sample ends
    _sandbox_events.clear()
    scored: list[tuple[str | int, int]] = []
    bad = SandboxEnvironmentSpec("source_events", _SandboxConfig(name="bad"))
    source = _AddedSandboxSource(
        [[Sample(id="bad1", input="bad1", target="ok", sandbox=bad)]]
    )

    with _sample_hook_log() as hook, anyio.fail_after(30):
        logs = await eval_async(
            Task(
                dataset=source,
                solver=[generate()],
                scorer=_record_scored_ids(scored),
                fail_on_error=False,
            ),
            model="mockllm/model",
            score_on_error=True,
            retry_on_error=retries,
        )

    [log] = logs
    assert log.status == "success"
    assert log.samples is not None
    [errored] = [sample for sample in log.samples if sample.id == "bad1"]
    assert errored.error is not None
    assert "Sandbox setup failed" in errored.error.message
    assert len(errored.error_retries or []) == retries
    assert errored.scores is not None and "_record_scored_ids" in errored.scores
    assert sorted(scored) == [("bad1", 1), ("seed", 1)]
    assert _sandbox_events.count("task_init:bad") == 1
    assert "sample_init:bad" not in _sandbox_events

    calls = hook.of(errored.uuid or "")
    assert calls[0] == "start" and calls[-1] == "end"
    assert calls.count("start") == 1 and calls.count("end") == 1
    assert calls.count("attempt_start") == calls.count("attempt_end") == retries + 1
    assert calls.count("event:score") == 1
    final_attempt = len(calls) - 1 - calls[::-1].index("attempt_start")
    assert final_attempt < calls.index("event:score") < calls.index("end")


async def test_sample_source_failed_sandbox_setup_cancelled_while_scoring() -> None:
    # cancelling the run while a setup-failed sample is being scored ends the
    # run promptly (its event emitter does not hold it open), after the
    # sample's start hooks ran
    _sandbox_events.clear()
    scoring = anyio.Event()
    uuids: list[str] = []
    bad = SandboxEnvironmentSpec("source_events", _SandboxConfig(name="bad"))
    source = _AddedSandboxSource(
        [[Sample(id="bad1", input="bad1", target="ok", sandbox=bad)]]
    )

    @scorer(metrics=[accuracy()])
    def _block_bad() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            if state.sample_id == "bad1":
                uuids.append(state.uuid)
                scoring.set()
                await anyio.sleep_forever()
            return Score(value=CORRECT)

        return score

    async def run() -> None:
        await eval_async(
            Task(
                dataset=source,
                solver=[generate()],
                scorer=_block_bad(),
                fail_on_error=False,
            ),
            model="mockllm/model",
            score_on_error=True,
        )

    with _sample_hook_log() as hook, anyio.fail_after(30):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run)
            await scoring.wait()
            tg.cancel_scope.cancel()

    [uuid] = uuids
    assert hook.of(uuid)[:2] == ["start", "attempt_start"]


class _EarlyStoppingStub:
    """Minimal EarlyStopping implementation (never stops anything)."""

    async def start_task(self, task: Any, samples: Any, epochs: int) -> str:
        return "stub"

    async def schedule_sample(self, id: str | int, epoch: int) -> None:
        return None

    async def complete_sample(
        self, id: str | int, epoch: int, scores: dict[str, SampleScore]
    ) -> None:
        return None

    async def complete_task(self) -> dict[str, Any]:
        return {}


def test_sample_source_early_stopping_rejected() -> None:
    # early stopping assumes a fixed sample set (the manager registers the
    # seed only, and halted samples complete without notifying the source),
    # so the combination is rejected pre-run with a clear error
    with pytest.raises(PrerequisiteError, match="early_stopping"):
        eval(
            Task(
                dataset=SampleSource.from_samples([Sample(input="x", target="y")]),
                solver=[generate()],
                early_stopping=_EarlyStoppingStub(),
            ),
            model="mockllm/model",
            display="none",
        )


def test_sample_source_range_limit_rejected() -> None:
    # a range limit selects seed samples by position; added samples have no
    # position, so the combination is rejected pre-run with a clear error
    with pytest.raises(PrerequisiteError, match="range"):
        eval(
            Task(
                dataset=SampleSource.from_samples([Sample(input="x", target="y")]),
                solver=[generate()],
            ),
            model="mockllm/model",
            display="none",
            limit=(2, 5),
        )


def test_sample_source_fractional_fail_on_error_uses_final_total() -> None:
    # a fractional fail_on_error is deferred to the end-of-run check: the
    # planned total grows while the task runs, so an early error must not be
    # measured against a transiently small denominator (here the 1-sample
    # seed errors first — 1/1 mid-run — but the final ratio is 1/4)
    @solver
    def fail_for_fail_input() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.input_text == "fail":
                raise RuntimeError("boom")
            return state

        return solve

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(input="fail", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if not self._produced:
                self._produced = True
                return [Sample(input=f"ok{i}", target="ok") for i in range(3)]
            return None

    logs = eval(
        Task(dataset=_Src(), solver=[fail_for_fail_input()]),
        model="mockllm/model",
        display="none",
        fail_on_error=0.5,
        retry_on_error=0,
    )
    log = logs[0]
    assert log.status == "success"
    errors = [str(sample.input) for sample in (log.samples or []) if sample.error]
    assert errors == ["fail"]
    assert len(log.samples or []) == 4


def test_sample_source_task_retry_regenerates_followups() -> None:
    # on a task retry, reused samples re-fire the source's sample_complete,
    # so a completion-driven source regenerates its follow-ups: the reused
    # seed produces the follow-up again, which (having errored last attempt)
    # re-runs and succeeds — nothing is silently dropped from the retry log
    attempts = {"n": 0}

    @solver
    def fail_followup_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.input_text == "followup":
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(SampleSource):
        # stateless on purpose: the same instance is re-driven on retry, so
        # follow-ups derive from the completion, not internal state
        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id == 1:
                return [Sample(id=2, input="followup", target="ok")]
            return None

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="seed", target="ok")]

    @task
    def retry_source_task() -> Task:
        return Task(
            dataset=_Src(),
            solver=[fail_followup_once()],
            name="retry_source_task",
        )

    with tempfile.TemporaryDirectory() as d:
        log_dir = str(Path(d) / "logs")
        Path(log_dir).mkdir()
        ok, logs = eval_set(
            tasks=[retry_source_task()],
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=2,
            retry_on_error=0,  # no sample-level retry -> task-level retry
        )
        assert ok, "eval-set did not succeed after task retry"
        log = read_eval_log(logs[0].location)

    assert sorted(str(sample.input) for sample in (log.samples or [])) == [
        "followup",
        "seed",
    ]
    followup = next(sample for sample in (log.samples or []) if sample.id == 2)
    assert followup.error is None
    # the re-run follow-up carries the prior attempt's error history
    assert followup.error_retries
    assert "transient failure" in followup.error_retries[0].message


def test_sample_source_task_retry_reuses_completed_followup() -> None:
    # on a task retry, an injected follow-up that *completed* in the prior
    # attempt is reused via the prior-attempt lookup (never re-run) — the
    # early-return that also releases the follow-up's in-memory slot through
    # the run's SampleTerminalReporter, like every other terminal path. The
    # flaky sample errors only after the follow-up completes (synchronized
    # via the source's sample_complete), so the first attempt's log carries
    # a completed follow-up for the retry to reuse.
    flaky_runs = {"n": 0}
    followup_runs = {"n": 0}
    followup_logged: dict[str, anyio.Event] = {}

    @solver
    def fail_flaky_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.input_text == "followup":
                followup_runs["n"] += 1
            if state.input_text == "flaky":
                flaky_runs["n"] += 1
                if flaky_runs["n"] == 1:
                    with anyio.fail_after(30):
                        await followup_logged.setdefault("done", anyio.Event()).wait()
                    raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(SampleSource):
        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id == 1:
                return [Sample(id=2, input="followup", target="ok")]
            if sample.id == 2:
                followup_logged.setdefault("done", anyio.Event()).set()
            return None

        def initial_samples(self) -> list[Sample]:
            return [
                Sample(id=1, input="seed", target="ok"),
                Sample(id=3, input="flaky", target="ok"),
            ]

    @task
    def reuse_followup_task() -> Task:
        return Task(
            dataset=_Src(),
            solver=[fail_flaky_once()],
            name="reuse_followup_task",
        )

    with tempfile.TemporaryDirectory() as d:
        log_dir = str(Path(d) / "logs")
        Path(log_dir).mkdir()
        ok, logs = eval_set(
            tasks=[reuse_followup_task()],
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=2,
            retry_on_error=0,  # no sample-level retry -> task-level retry
            max_samples=4,  # flaky blocks while the follow-up runs alongside
        )
        assert ok, "eval-set did not succeed after task retry"
        log = read_eval_log(logs[0].location)

    assert _sample_inputs(log) == ["flaky", "followup", "seed"]
    assert all(sample.error is None for sample in (log.samples or []))
    # the retry reused the completed follow-up rather than re-running it
    assert followup_runs["n"] == 1
    assert flaky_runs["n"] == 2


def test_sample_source_task_retry_never_reuses_anonymous_followups() -> None:
    # follow-ups without ids get unique ids, so a retry can never reuse one
    # follow-up's prior record for another. Here the follow-ups are admitted
    # in a different order in each attempt: attempt 1 admits seed b's
    # follow-up before seed a's, and the retry's reuse sweep re-fires a
    # first. With integer ids allocated in admission order, follow-a took
    # follow-b's errored record (and its error history) and follow-b
    # reused follow-a's clean record, so the log held follow-a twice.
    runs: list[str] = []
    events: dict[str, anyio.Event] = {}

    def event(name: str) -> anyio.Event:
        return events.setdefault(name, anyio.Event())

    @solver
    def swap_followups() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            name = state.input_text
            runs.append(name)
            if runs.count(name) == 1:
                with anyio.fail_after(30):
                    if name == "a":
                        # admit b's follow-up first
                        await event("follow-b started").wait()
                    elif name == "follow-b":
                        event("follow-b started").set()
                        # fail the attempt once follow-a is logged
                        await event("follow-a logged").wait()
                        raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [Sample(input="a", target="ok"), Sample(input="b", target="ok")]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            name = str(sample.input)
            if name == "follow-a":
                event("follow-a logged").set()
            if name in ("a", "b"):
                return [Sample(input=f"follow-{name}", target="ok")]
            return None

    @task
    def anonymous_followups_task() -> Task:
        return Task(
            dataset=_Src(),
            solver=[swap_followups()],
            name="anonymous_followups_task",
        )

    with tempfile.TemporaryDirectory() as d:
        log_dir = str(Path(d) / "logs")
        Path(log_dir).mkdir()
        ok, logs = eval_set(
            tasks=[anonymous_followups_task()],
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=2,
            retry_on_error=0,  # no sample-level retry -> task-level retry
            max_samples=4,  # a and follow-b block while follow-a runs
        )
        assert ok, "eval-set did not succeed after task retry"
        log = read_eval_log(logs[0].location)

    samples = log.samples or []
    assert _sample_inputs(log) == ["a", "b", "follow-a", "follow-b"]
    assert all(sample.error is None for sample in samples)
    # the seed keeps its position ids; follow-ups get unique string ids
    ids = {str(sample.input): sample.id for sample in samples}
    assert ids["a"] == 1 and ids["b"] == 2
    assert isinstance(ids["follow-a"], str) and isinstance(ids["follow-b"], str)
    # no record of follow-b's errored run went to follow-a
    follow_a = next(sample for sample in samples if sample.input == "follow-a")
    assert not follow_a.error_retries
    # the seeds were reused; both follow-ups ran fresh in the retry
    assert sorted(runs) == sorted(
        ["a", "b", "follow-a", "follow-a", "follow-b", "follow-b"]
    )


def test_sample_source_task_retry_runs_retained_anonymous_sample_fresh() -> None:
    # the generated id is local to the attempt: a source that keeps its
    # anonymous Sample and returns the same object on retry adds it without
    # an id again, so it runs fresh under a new id (and so a new checkpoint
    # key) rather than reusing the prior attempt's record
    runs: list[str] = []
    followup_logged = anyio.Event()
    retained = Sample(input="first", target="ok")

    @solver
    def fail_flaky_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            runs.append(state.input_text)
            if state.input_text == "flaky" and runs.count("flaky") == 1:
                with anyio.fail_after(30):
                    await followup_logged.wait()
                raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [
                Sample(id=1, input="seed", target="ok"),
                Sample(id=2, input="flaky", target="ok"),
            ]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id == 1:
                return [retained]
            if sample.input == "first":
                # the source edits its own object after it was logged
                retained.input = "second"
                followup_logged.set()
            return None

    @task
    def retained_sample_task() -> Task:
        return Task(
            dataset=_Src(),
            solver=[fail_flaky_once()],
            name="retained_sample_task",
        )

    with tempfile.TemporaryDirectory() as d:
        log_dir = str(Path(d) / "logs")
        Path(log_dir).mkdir()
        ok, logs = eval_set(
            tasks=[retained_sample_task()],
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=2,
            retry_on_error=0,  # no sample-level retry -> task-level retry
            retry_cleanup=False,
            max_samples=3,  # flaky blocks while the follow-up runs
        )
        assert ok, "eval-set did not succeed after task retry"
        final = read_eval_log(logs[0].location)
        first = next(
            log
            for log in (
                read_eval_log(str(path)) for path in Path(log_dir).glob("*.eval")
            )
            if log.status == "error"
        )

    assert runs.count("first") == 1 and runs.count("second") == 1
    assert _sample_inputs(final) == ["flaky", "second", "seed"]
    assert retained.id is None
    first_id = next(s.id for s in (first.samples or []) if s.input == "first")
    second_id = next(s.id for s in (final.samples or []) if s.input == "second")
    assert isinstance(first_id, str) and isinstance(second_id, str)
    assert first_id != second_id


def test_sample_source_generated_ids_sort_in_admission_order() -> None:
    # generated ids are dyn-<token>-<counter>, zero-padded so the log (and
    # the viewer, which also compares ids as strings) lists follow-ups in the
    # order they were added: the tenth must not sort before the second
    added: list[str] = []

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [Sample(input=str(n), target="ok") for n in range(1, 6)]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id not in range(1, 6):
                return None
            followups = [f"{sample.input}a", f"{sample.input}b"]
            added.extend(followups)
            return [Sample(input=name, target="ok") for name in followups]

    logs = eval(
        Task(dataset=_Src(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    log = read_eval_log(logs[0].location)
    followups = [s for s in (log.samples or []) if isinstance(s.id, str)]
    assert [str(s.input) for s in followups] == added
    token = str(followups[0].id).split("-")[1]
    assert [s.id for s in followups] == [f"dyn-{token}-{n:04d}" for n in range(1, 11)]


DYNAMIC_CREATED = "2027-01-15T08:00:00+00:00"
DYNAMIC_TOKEN = "tro8w0"  # DYNAMIC_CREATED in Unix seconds, base 36


def _freeze_dynamic_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every attempt's log in the same second."""
    from inspect_ai._eval.task import log as log_module

    monkeypatch.setattr(
        log_module, "iso_now", lambda timespec="seconds": DYNAMIC_CREATED
    )


def _retried_followup_task(runs: list[str], seed: list[Sample]) -> Task:
    """A task whose seed id 1 adds one anonymous follow-up.

    The seed sample with input "flaky" fails in the first attempt once the
    follow-up is logged, so a retry must decide whether to reuse it.
    """
    followup_logged = anyio.Event()

    @solver
    def fail_flaky_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            runs.append(state.input_text)
            if state.input_text == "flaky" and runs.count("flaky") == 1:
                with anyio.fail_after(30):
                    await followup_logged.wait()
                raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return seed

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id == 1:
                return [Sample(input="follow", target="ok")]
            if sample.input == "follow":
                followup_logged.set()
            return None

    @task
    def retried_followup_task() -> Task:
        return Task(
            dataset=_Src(),
            solver=[fail_flaky_once()],
            name="retried_followup_task",
        )

    return retried_followup_task()


def _eval_set_with_one_retry(
    runs: list[str], seed: list[Sample]
) -> tuple[EvalLog, EvalLog]:
    """Run the follow-up task with one task retry: (failed log, final log)."""
    with tempfile.TemporaryDirectory() as d:
        log_dir = str(Path(d) / "logs")
        Path(log_dir).mkdir()
        ok, logs = eval_set(
            tasks=[_retried_followup_task(runs, seed)],
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=2,
            retry_on_error=0,  # no sample-level retry -> task-level retry
            retry_cleanup=False,
            max_samples=len(seed) + 1,  # flaky blocks while the follow-up runs
        )
        assert ok, "eval-set did not succeed after task retry"
        final = read_eval_log(logs[0].location)
        first = next(
            log
            for log in (
                read_eval_log(str(path)) for path in Path(log_dir).glob("*.eval")
            )
            if log.status == "error"
        )
    return first, final


def _followup_id(log: EvalLog, input: str = "follow") -> int | str:
    return next(s.id for s in (log.samples or []) if s.input == input)


def test_sample_source_task_retry_within_a_second_gets_later_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # an immediate task retry can start in the same second as the attempt it
    # retries. Its log's created time is still later, so the follow-up runs
    # again under a new id that sorts after the prior one, rather than
    # reusing the prior attempt's record for that id
    _freeze_dynamic_clock(monkeypatch)
    runs: list[str] = []
    first, final = _eval_set_with_one_retry(
        runs,
        [
            Sample(id=1, input="seed", target="ok"),
            Sample(id=2, input="flaky", target="ok"),
        ],
    )
    assert runs.count("follow") == 2
    assert _followup_id(first) == f"dyn-{DYNAMIC_TOKEN}-0001"
    assert _followup_id(final) == "dyn-tro8w1-0001"
    assert str(_followup_id(final)) > str(_followup_id(first))


@pytest.mark.parametrize("retry", ["without_sample_logging", "into_another_log_dir"])
def test_sample_source_eval_retry_gets_later_ids(
    monkeypatch: pytest.MonkeyPatch, retry: str
) -> None:
    # eval_retry() reads the prior results whether or not it logs samples,
    # and in whatever log dir it writes to, where no existing log moves its
    # created time on. Its token still goes past the prior log's
    _freeze_dynamic_clock(monkeypatch)
    runs: list[str] = []
    seed = [
        Sample(id=1, input="seed", target="ok"),
        Sample(id=2, input="flaky", target="ok"),
    ]
    with (
        tempfile.TemporaryDirectory() as log_dir,
        tempfile.TemporaryDirectory() as other_dir,
    ):
        first = eval(
            _retried_followup_task(runs, seed),
            model="mockllm/model",
            log_dir=log_dir,
            display="none",
            retry_on_error=0,
            max_samples=3,
        )[0]
        assert first.status == "error"
        retried = eval_retry(
            first,
            log_dir=other_dir if retry == "into_another_log_dir" else log_dir,
            log_samples=retry != "without_sample_logging",
            display="none",
        )[0]
        assert retried.status == "success"
        if retry == "into_another_log_dir":
            retried_log = read_eval_log(retried.location)
            assert _followup_id(retried_log) == "dyn-tro8w1-0001"
    assert runs.count("follow") == 2
    assert _followup_id(first) == f"dyn-{DYNAMIC_TOKEN}-0001"


@pytest.mark.parametrize(
    "seed_id, limit",
    [
        # a limited retry carries only the selected runs into its log, so the
        # third attempt's prior log no longer holds the first follow-up
        ("dyn-" + "z" * 12 + "-0001", 2),
        # an explicit id one day ahead of the clock that only looks generated
        ("dyn-trq3k0-9999", None),
    ],
)
def test_sample_source_task_retries_never_repeat_a_token(
    monkeypatch: pytest.MonkeyPatch, seed_id: str, limit: int | None
) -> None:
    # every attempt starts in the same second, and each follow-up has its
    # own input: each attempt's follow-up must run, under a new id, rather
    # than reuse an earlier attempt's record. Explicit ids that look
    # generated play no part in choosing the token
    _freeze_dynamic_clock(monkeypatch)
    runs: list[str] = []
    followups = {"n": 0}

    @solver
    def fail_followups_twice() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            runs.append(state.input_text)
            if state.input_text in ("follow-1", "follow-2"):
                raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(SampleSource):
        def initial_samples(self) -> list[Sample]:
            return [Sample(id=seed_id, input="seed", target="ok")]

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.input == "seed":
                followups["n"] += 1
                return [Sample(input=f"follow-{followups['n']}", target="ok")]
            return None

    @task
    def repeated_retry_task() -> Task:
        return Task(
            dataset=_Src(), solver=[fail_followups_twice()], name="repeated_retry_task"
        )

    with tempfile.TemporaryDirectory() as d:
        log_dir = str(Path(d) / "logs")
        Path(log_dir).mkdir()
        ok, _ = eval_set(
            tasks=[repeated_retry_task()],
            log_dir=log_dir,
            model="mockllm/model",
            limit=limit,
            retry_attempts=3,
            retry_on_error=0,  # no sample-level retry -> task-level retry
            retry_cleanup=False,
        )
        assert ok, "eval-set did not succeed after task retries"
        attempts = sorted(
            (read_eval_log(str(path)) for path in Path(log_dir).glob("*.eval")),
            key=lambda log: log.eval.created,
        )

    assert runs == ["seed", "follow-1", "follow-2", "follow-3"]
    assert [_followup_id(log, f"follow-{n}") for n, log in enumerate(attempts, 1)] == [
        f"dyn-{token}-0001" for token in ("tro8w0", "tro8w1", "tro8w2")
    ]


def test_sample_source_generated_ids_skip_explicit_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a generated id is never one an explicit sample already holds, in any
    # epoch: the seed's, an earlier explicit admission's, or one added only
    # for a further epoch
    _freeze_dynamic_clock(monkeypatch)

    def dyn(n: int) -> str:
        return f"dyn-{DYNAMIC_TOKEN}-{n:04d}"

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._calls = 0

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=dyn(1), input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            self._calls += 1
            if self._calls == 1:
                return [
                    Sample(id=dyn(2), input="explicit", target="ok"),
                    Sample(input="anon-1", target="ok"),
                ]
            if self._calls == 2:
                enqueue_sample(Sample(id=dyn(4), input="epoch-2", target="ok"), epoch=2)
                return []
            if self._calls == 3:
                return [Sample(input="anon-2", target="ok")]
            return None

    logs = eval(
        Task(dataset=_Src(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    ids = {str(s.input): s.id for s in (logs[0].samples or [])}
    assert ids == {
        "seed": dyn(1),
        "explicit": dyn(2),
        "anon-1": dyn(3),
        "epoch-2": dyn(4),
        "anon-2": dyn(5),
    }


def test_sample_source_explicit_sample_cannot_reuse_generated_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a generated id holds every epoch, so an explicit sample added under it
    # for a further epoch is a duplicate, not a second input for that id
    _freeze_dynamic_clock(monkeypatch)
    generated = f"dyn-{DYNAMIC_TOKEN}-0001"

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._calls = 0

        def initial_samples(self) -> list[Sample]:
            return [Sample(id="seed", input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            self._calls += 1
            if self._calls == 1:
                return [Sample(input="anon", target="ok")]
            if self._calls == 2:
                enqueue_sample(
                    Sample(id=generated, input="other", target="ok"), epoch=2
                )
                return []
            return None

    logs = eval(
        Task(dataset=_Src(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "error"
    assert logs[0].error is not None
    assert f"duplicate id '{generated}' for epoch 2" in logs[0].error.message


@pytest.mark.parametrize("route", ["next_samples", "sample_complete", "enqueue_sample"])
def test_sample_source_generated_id_not_written_to_source_sample(route: str) -> None:
    # every admission path runs an anonymous sample under a copy carrying
    # the generated id; the source's own object keeps id=None
    added = Sample(input="added", target="ok")

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._produced = False

        def initial_samples(self) -> list[Sample]:
            return [Sample(id="seed", input="seed", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if self._produced or route == "sample_complete":
                return None
            self._produced = True
            if route == "next_samples":
                return [added]
            enqueue_sample(added)
            return []

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if route == "sample_complete" and sample.id == "seed":
                return [added]
            return None

    logs = eval(
        Task(dataset=_Src(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    ids = {str(sample.input): sample.id for sample in (logs[0].samples or [])}
    assert isinstance(ids["added"], str)
    assert added.id is None


@pytest.mark.parametrize("route", ["next_samples", "enqueue_sample"])
def test_sample_source_same_anonymous_sample_added_twice_gets_two_ids(
    route: str,
) -> None:
    # one anonymous object added twice runs as two samples with distinct
    # generated ids, and the caller's object keeps id=None
    added = Sample(input="added", target="ok")

    class _Src(SampleSource):
        def __init__(self) -> None:
            self._calls = 0

        def initial_samples(self) -> list[Sample]:
            return []

        async def next_samples(self) -> list[Sample] | None:
            self._calls += 1
            if self._calls > 2:
                return None
            if route == "next_samples":
                return [added]
            enqueue_sample(added)
            return []

    logs = eval(
        Task(dataset=_Src(), solver=[generate()]),
        model="mockllm/model",
        display="none",
    )
    assert logs[0].status == "success"
    ids = [sample.id for sample in (logs[0].samples or [])]
    assert len(ids) == 2
    assert all(isinstance(id, str) for id in ids)
    assert len(set(ids)) == 2
    assert added.id is None


def test_sample_source_task_retry_drops_prior_records_outside_the_realized_plan() -> (
    None
):
    # a dynamic feed has no upfront plan, so its retry attempt is seeded with
    # every prior record. When the feed's realized set shrinks — here the
    # reused seed's re-fired sample_complete yields one follow-up instead of
    # two — the seeded record for the sample the retry never produced must
    # not stand in its success log beside a total_samples and metrics that
    # exclude it: a natural success drops it, and the log describes the
    # attempt's own plan
    completions = {"n": 0}
    runs: list[str] = []

    @solver
    def fail_s3_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            runs.append(str(state.sample_id))
            if state.sample_id == 3 and runs.count("3") == 1:
                raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(SampleSource):
        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id != 1:
                return None
            completions["n"] += 1
            followups = [Sample(id=2, input="s2", target="ok")]
            if completions["n"] == 1:
                followups.append(Sample(id=3, input="s3", target="ok"))
            return followups

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="s1", target="ok")]

    @task
    def shrinking_source_task() -> Task:
        return Task(
            dataset=_Src(),
            solver=[fail_s3_once()],
            name="shrinking_source_task",
        )

    with tempfile.TemporaryDirectory() as d:
        log_dir = str(Path(d) / "logs")
        Path(log_dir).mkdir()
        ok, logs = eval_set(
            tasks=[shrinking_source_task()],
            log_dir=log_dir,
            model="mockllm/model",
            retry_attempts=2,
            retry_on_error=0,  # no sample-level retry -> task-level retry
            retry_cleanup=False,
        )
        assert ok, "eval-set did not succeed after task retry"
        final = read_eval_log(logs[0].location)
        all_logs = sorted(
            (read_eval_log(str(path)) for path in Path(log_dir).glob("*.eval")),
            key=lambda log: log.eval.created,
        )

    # the reused seed re-fired sample_complete on the retry (shrinking the
    # feed); samples 1 and 2 were reused rather than re-run, and 3 never ran
    assert completions["n"] == 2
    assert sorted(runs) == ["1", "2", "3"], runs
    assert final.status == "success"
    assert _sample_inputs(final) == ["s1", "s2"]
    assert final.results is not None and final.results.total_samples == 2
    # the errored attempt's log still carries every prior record (it is the
    # seed for the retry); only the success log is pruned to its plan
    assert [log.status for log in all_logs] == ["error", "success"]
    assert _sample_inputs(all_logs[0]) == ["s1", "s2", "s3"]


@pytest.mark.parametrize("selected_id,filter", [(1, [1]), ("keep-1", ["keep-*"])])
@pytest.mark.parametrize("selected_in_seed", [False, True])
def test_sample_source_retry_filters_prior_payloads_before_publication(
    selected_id: str | int,
    filter: list[str | int],
    selected_in_seed: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._eval.task.log import TaskLogger
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders import eval as eval_recorder

    secret = "excluded-dynamic-sample-private-input"
    selected = Sample(id=selected_id, input="selected", target="ok")
    excluded = Sample(id=2, input=secret, target="ok")
    failing = True
    runs: list[str | int] = []
    excluded_complete: dict[str, anyio.Event] = {}

    class Source(SampleSource):
        def __init__(self) -> None:
            self.produced = False

        def initial_samples(self) -> list[Sample]:
            return [excluded, selected] if selected_in_seed else [excluded]

        async def sample_complete(self, sample: EvalSample) -> None:
            if sample.id == 2:
                excluded_complete.setdefault("done", anyio.Event()).set()

        async def next_samples(self) -> list[Sample] | None:
            if not selected_in_seed and not self.produced:
                self.produced = True
                return [selected]
            return None

    @solver
    def fail_selected_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            runs.append(state.sample_id)
            if state.sample_id == selected_id and failing:
                await excluded_complete.setdefault("done", anyio.Event()).wait()
                raise RuntimeError("retry selected sample")
            return state

        return solve

    @task
    def filtered_source_task() -> Task:
        return Task(dataset=Source(), solver=fail_selected_once())

    monkeypatch.setattr(
        eval_recorder, "zipfile_compress_kwargs", {"compression": ZIP_STORED}
    )
    log_dir = str(tmp_path / "logs")
    ok, prior_logs = eval_set(
        filtered_source_task(),
        model="mockllm/model",
        log_dir=log_dir,
        retry_attempts=1,
        retry_immediate=False,
        fail_on_error=True,
        retry_on_error=0,
        log_realtime=False,
        display="none",
    )
    assert not ok
    assert secret.encode() in Path(prior_logs[0].location).read_bytes()
    failing = False
    start = TaskLogger.log_start
    snapshots: list[str] = []

    def check_snapshot(location: str) -> None:
        assert secret.encode() not in Path(location).read_bytes()
        with ZipFile(location) as archive:
            assert {
                name for name in archive.namelist() if name.startswith("samples/")
            } == {f"samples/{selected_id}_epoch_1.json"}

    async def check_start(logger: TaskLogger, plan: EvalPlan) -> None:
        await start(logger, plan)
        assert logger.prior_seeded
        check_snapshot(_initialized_location(logger))
        snapshots.append(_initialized_location(logger))

    monkeypatch.setattr(TaskLogger, "log_start", check_start)
    ok, logs = eval_set(
        filtered_source_task(),
        model="mockllm/model",
        log_dir=log_dir,
        sample_id=filter,
        retry_attempts=1,
        retry_immediate=False,
        retry_on_error=0,
        log_realtime=False,
        display="none",
    )
    assert ok and len(snapshots) == 1
    check_snapshot(logs[0].location)
    assert runs.count(selected_id) == 2 and runs.count(2) == 1


@pytest.mark.parametrize("log_format", ["eval", "json"])
@pytest.mark.parametrize(
    "initial_count,limit,expected_ids",
    [
        (2, 1, {1}),
        (0, 1, {1}),
        (1, 2, {1, 2}),
        (1, 3, {1, 2, 3}),
        (1, None, {1, 2, 3}),
    ],
)
def test_sample_source_retry_applies_limit_and_epochs_before_publication(
    log_format: Literal["eval", "json"],
    initial_count: int,
    limit: int | None,
    expected_ids: set[int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._eval.task.log import TaskLogger
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders import eval as eval_recorder

    failing = True
    runs: list[tuple[str | int, int]] = []

    class Source(SampleSource):
        def __init__(self) -> None:
            self.next_id = initial_count + 1

        def initial_samples(self) -> list[Sample]:
            return [
                Sample(id=id, input=f"private-sample-{id}", target="ok")
                for id in range(1, initial_count + 1)
            ]

        async def next_samples(self) -> list[Sample] | None:
            if self.next_id > 3:
                return None
            id = self.next_id
            self.next_id += 1
            return [Sample(id=id, input=f"private-sample-{id}", target="ok")]

    @solver
    def fail_last_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            runs.append((state.sample_id, state.epoch))
            state.metadata["private"] = f"private-epoch-{state.epoch}"
            if state.sample_id == 3 and failing:
                raise RuntimeError("retry task")
            return state

        return solve

    @task
    def limited_source_task() -> Task:
        return Task(dataset=Source(), solver=fail_last_once())

    monkeypatch.setattr(
        eval_recorder, "zipfile_compress_kwargs", {"compression": ZIP_STORED}
    )
    monkeypatch.setattr(eval_recorder, "COMPACT_DEAD_BYTES_FRACTION", 2.0)
    log_dir = str(tmp_path / "logs")
    ok, prior_logs = eval_set(
        limited_source_task(),
        model="mockllm/model",
        log_dir=log_dir,
        log_format=log_format,
        epochs=2,
        retry_attempts=1,
        retry_immediate=False,
        fail_on_error=True,
        retry_on_error=0,
        log_realtime=False,
        display="none",
    )
    assert not ok
    prior_bytes = Path(prior_logs[0].location).read_bytes()
    assert b"private-sample-2" in prior_bytes
    assert b"private-epoch-2" in prior_bytes
    failing = False
    runs.clear()
    start = TaskLogger.log_start
    snapshots: list[str] = []

    def check_snapshot(location: str) -> None:
        raw = Path(location).read_bytes()
        assert b"private-epoch-2" not in raw
        for id in {1, 2, 3} - expected_ids:
            assert f"private-sample-{id}".encode() not in raw
        if log_format == "eval":
            with ZipFile(location) as archive:
                bodies = {
                    name for name in archive.namelist() if name.startswith("samples/")
                }
                assert bodies <= {f"samples/{id}_epoch_1.json" for id in expected_ids}

    async def check_start(logger: TaskLogger, plan: EvalPlan) -> None:
        await start(logger, plan)
        assert logger.prior_seeded
        check_snapshot(_initialized_location(logger))
        snapshots.append(_initialized_location(logger))

    monkeypatch.setattr(TaskLogger, "log_start", check_start)
    ok, logs = eval_set(
        limited_source_task(),
        model="mockllm/model",
        log_dir=log_dir,
        log_format=log_format,
        limit=limit,
        epochs=1,
        retry_attempts=1,
        retry_immediate=False,
        retry_on_error=0,
        log_realtime=False,
        display="none",
    )
    assert ok and len(snapshots) == 1
    check_snapshot(logs[0].location)
    final = read_eval_log(logs[0].location)
    assert {(s.id, s.epoch) for s in final.samples or []} == {
        (id, 1) for id in expected_ids
    }
    assert runs == ([(3, 1)] if 3 in expected_ids else [])
    if 3 in expected_ids:
        retried = next(s for s in final.samples or [] if s.id == 3)
        assert retried.error_retries
        assert "retry task" in retried.error_retries[-1].message


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_sample_source_retry_admission_copy_failure_keeps_total_samples(
    log_format: Literal["eval", "json"],
    backend: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A limited retry that fails copying an admitted run's prior record still counts it.

    The run is admitted (and charged to the limit) before its prior record
    is copied, so the finished log's total must include it even when the
    copy fails.
    """
    from inspect_ai._eval.task.log import TaskLogger
    from inspect_ai._util._async import current_async_backend

    failing = True

    class Source(SampleSource):
        def __init__(self) -> None:
            self.next_id = 2

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="q", target="ok")]

        async def next_samples(self) -> list[Sample] | None:
            if self.next_id > 3:
                return None
            id = self.next_id
            self.next_id += 1
            return [Sample(id=id, input="q", target="ok")]

    @solver
    def fail_last_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == 3 and failing:
                raise RuntimeError("retry task")
            return state

        return solve

    @task
    def admission_copy_task() -> Task:
        return Task(dataset=Source(), solver=fail_last_once())

    log_dir = str(tmp_path / "logs")
    ok, _ = eval_set(
        admission_copy_task(),
        model="mockllm/model",
        log_dir=log_dir,
        log_format=log_format,
        retry_attempts=1,
        retry_immediate=False,
        fail_on_error=True,
        retry_on_error=0,
        display="none",
    )
    assert not ok
    failing = False

    async def fail_copy(
        logger: TaskLogger,
        prior: str | list[EvalSample],
        keep: set[tuple[str | int, int]],
    ) -> None:
        assert current_async_backend() == backend
        raise OSError("prior log unreadable")

    monkeypatch.setattr(TaskLogger, "seed_added_samples", fail_copy)
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", backend)
    ok, logs = eval_set(
        admission_copy_task(),
        model="mockllm/model",
        log_dir=log_dir,
        log_format=log_format,
        limit=3,
        retry_attempts=1,
        retry_immediate=False,
        retry_on_error=0,
        display="none",
    )
    assert not ok
    retry = read_eval_log(logs[0].location)
    assert retry.status == "error"
    assert retry.error is not None
    assert "prior log unreadable" in retry.error.message
    # the seed (1) plus the admitted run (2) whose copy failed
    assert retry.total_samples == 2


def test_sample_source_task_retry_reuses_explicit_epoch_runs() -> None:
    # on a task retry, runs added with an explicit epoch (including epochs
    # beyond the task's) that completed in the prior attempt are reused, not
    # re-run: the reused seed adds them again
    flaky_runs = {"n": 0}
    rollout_runs: list[int] = []
    rollouts_completed: set[int] = set()
    rollouts_logged = anyio.Event()

    @solver
    def fail_flaky_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "q":
                rollout_runs.append(state.epoch)
            if state.sample_id == "flaky":
                flaky_runs["n"] += 1
                if flaky_runs["n"] == 1:
                    with anyio.fail_after(30):
                        await rollouts_logged.wait()
                    raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(_EpochAdds):
        async def sample_complete(self, sample: EvalSample) -> None:
            await super().sample_complete(sample)
            if sample.id == "q":
                rollouts_completed.add(sample.epoch)
                if len(rollouts_completed) == 3:
                    rollouts_logged.set()

    rollouts: list[_Add] = [("q", 1), ("q", 2), ("q", 3)]
    source = _Src([], seed=["seed", "flaky"], then={("seed", 1): rollouts})

    @task
    def reuse_epoch_runs_task() -> Task:
        return Task(
            dataset=source, solver=[fail_flaky_once()], name="reuse_epoch_runs_task"
        )

    with tempfile.TemporaryDirectory() as d:
        ok, logs = eval_set(
            tasks=[reuse_epoch_runs_task()],
            log_dir=d,
            model="mockllm/model",
            retry_attempts=2,
            retry_on_error=0,  # no sample-level retry -> task-level retry
            max_samples=5,  # flaky blocks while the rollouts run alongside
        )
        assert ok, "eval-set did not succeed after task retry"
        log = read_eval_log(logs[0].location)

    assert _runs(log) == [("flaky", 1), ("q", 1), ("q", 2), ("q", 3), ("seed", 1)]
    assert all(sample.error is None for sample in (log.samples or []))
    assert sorted(rollout_runs) == [1, 2, 3]
    assert flaky_runs["n"] == 2


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_sample_source_task_retry_keeps_explicit_epochs_through_failed_attempt(
    log_format: Literal["eval", "json"], tmp_path: Path
) -> None:
    # explicit epochs beyond the task's that completed in attempt 1 stay in
    # attempt 2's log although attempt 2 fails before the source adds them
    # again, so attempt 3 (seeded from attempt 2) reuses rather than re-runs them
    flaky_runs = {"n": 0}
    seed_completions = {"n": 0}
    rollout_runs: list[int] = []
    rollouts_completed: set[int] = set()
    rollouts_logged = anyio.Event()

    @solver
    def fail_flaky_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "q":
                rollout_runs.append(state.epoch)
            if state.sample_id == "flaky":
                flaky_runs["n"] += 1
                if flaky_runs["n"] == 1:
                    with anyio.fail_after(30):
                        await rollouts_logged.wait()
                    raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(_EpochAdds):
        async def sample_complete(self, sample: EvalSample) -> None:
            if sample.id == "seed":
                seed_completions["n"] += 1
                if seed_completions["n"] == 2:
                    raise RuntimeError("feed failure")
            await super().sample_complete(sample)
            if sample.id == "q":
                rollouts_completed.add(sample.epoch)
                if len(rollouts_completed) == 2:
                    rollouts_logged.set()

    source = _Src([], seed=["seed", "flaky"], then={("seed", 1): [("q", 2), ("q", 3)]})

    @task
    def keep_epoch_runs_task() -> Task:
        return Task(
            dataset=source, solver=[fail_flaky_once()], name="keep_epoch_runs_task"
        )

    ok, logs = eval_set(
        tasks=[keep_epoch_runs_task()],
        log_dir=str(tmp_path),
        log_format=log_format,
        model="mockllm/model",
        retry_attempts=3,
        retry_on_error=0,  # no sample-level retry -> task-level retry
        retry_cleanup=False,
        max_samples=4,  # flaky blocks while the rollouts run alongside
    )
    assert ok, "eval-set did not succeed after task retries"
    attempts = sorted(
        (
            read_eval_log(str(path))
            for path in tmp_path.glob(f"*_keep-epoch-runs-task_*.{log_format}")
        ),
        key=lambda log: log.eval.created,
    )
    assert [log.status for log in attempts] == ["error", "error", "success"]
    assert attempts[1].error is not None
    assert "feed failure" in attempts[1].error.message
    assert {("q", 2), ("q", 3)} <= set(_runs(attempts[1]))
    assert ("q", 2) in _runs(attempts[2]) and ("q", 3) in _runs(attempts[2])
    assert all(sample.error is None for sample in (attempts[2].samples or []))
    assert sorted(rollout_runs) == [2, 3]


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_sample_source_task_retry_copies_only_epochs_the_seed_left_out(
    log_format: Literal["eval", "json"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a retry with fewer epochs (2 -> 1) reuses rollouts the source re-admits
    # one at a time: those above the prior's count are in the upfront seed,
    # so only (q, 2), which the reduced count left out, is copied on admission
    from inspect_ai._eval.task.log import TaskLogger

    rollout_runs: list[int] = []
    rollouts_logged = anyio.Event()
    failing = True

    @solver
    def fail_flaky_once() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.sample_id == "q":
                rollout_runs.append(state.epoch)
            if state.sample_id == "flaky" and state.epoch == 1 and failing:
                with anyio.fail_after(30):
                    await rollouts_logged.wait()
                raise RuntimeError("transient failure")
            return state

        return solve

    class _Src(_EpochAdds):
        async def sample_complete(self, sample: EvalSample) -> None:
            await super().sample_complete(sample)
            if (str(sample.id), sample.epoch) == ("q", 5):
                rollouts_logged.set()

    chain: dict[tuple[str, int], list[_Add]] = {("seed", 1): [("q", 2)]}
    chain.update({("q", epoch): [("q", epoch + 1)] for epoch in range(2, 5)})

    @task
    def readmit_epoch_runs_task() -> Task:
        return Task(
            dataset=_Src([], seed=["seed", "flaky"], then=chain),
            solver=[fail_flaky_once()],
            name="readmit_epoch_runs_task",
        )

    def run(epochs: int) -> tuple[bool, list[EvalLog]]:
        return eval_set(
            readmit_epoch_runs_task(),
            model="mockllm/model",
            log_dir=str(tmp_path),
            log_format=log_format,
            epochs=epochs,
            retry_attempts=1,
            retry_immediate=False,
            fail_on_error=True,
            retry_on_error=0,
            display="none",
        )

    ok, _ = run(epochs=2)
    assert not ok
    assert sorted(rollout_runs) == [2, 3, 4, 5]
    failing = False
    admission_copies: list[set[tuple[str | int, int]]] = []
    seed_added_samples = TaskLogger.seed_added_samples

    async def record_copies(
        logger: TaskLogger,
        prior: str | list[EvalSample],
        keep: set[tuple[str | int, int]],
    ) -> None:
        admission_copies.append(set(keep))
        await seed_added_samples(logger, prior, keep)

    monkeypatch.setattr(TaskLogger, "seed_added_samples", record_copies)
    ok, logs = run(epochs=1)
    assert ok
    final = read_eval_log(logs[0].location)
    assert _runs(final) == [
        ("flaky", 1),
        ("q", 2),
        ("q", 3),
        ("q", 4),
        ("q", 5),
        ("seed", 1),
    ]
    assert all(sample.error is None for sample in final.samples or [])
    assert sorted(rollout_runs) == [2, 3, 4, 5]
    assert admission_copies == [{("q", 2)}]


def test_sample_source_task_retry_feed_raise_leaves_reuse_counted() -> None:
    # the reuse path reports the reused run terminal (counted `completed`)
    # *before* notifying the source, so a raising `sample_complete` tears the
    # retry attempt down with the run already in its terminal bucket — the
    # accepted ordering in design/sample-lifecycle.md's side-effect table
    from inspect_ai._control.eval_state import (
        clear_all_eval_states,
        get_eval_states,
    )

    observed: list[tuple[int, int, int]] = []

    @solver
    def fail_followup() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.input_text == "followup":
                raise RuntimeError("followup failure")
            return state

        return solve

    class _Src(SampleSource):
        def __init__(self) -> None:
            self.seed_completions = 0

        async def sample_complete(self, sample: EvalSample) -> list[Sample] | None:
            if sample.id == 1:
                self.seed_completions += 1
                if self.seed_completions >= 2:
                    # the retry's reuse notification: capture the live
                    # attempt's terminal counters as seen by the raising feed
                    state = next(s for s in get_eval_states() if s.completed_at is None)
                    observed.append((state.completed, state.errored, state.cancelled))
                    raise RuntimeError("feed failure")
                return [Sample(id=2, input="followup", target="ok")]
            return None

        def initial_samples(self) -> list[Sample]:
            return [Sample(id=1, input="seed", target="ok")]

    @task
    def feed_raise_task() -> Task:
        return Task(
            dataset=_Src(),
            solver=[fail_followup()],
            name="feed_raise_task",
        )

    clear_all_eval_states()
    try:
        with tempfile.TemporaryDirectory() as d:
            log_dir = str(Path(d) / "logs")
            Path(log_dir).mkdir()
            ok, logs = eval_set(
                tasks=[feed_raise_task()],
                log_dir=log_dir,
                model="mockllm/model",
                retry_attempts=2,
                retry_on_error=0,  # no sample-level retry -> task-level retry
            )
            # the feed raise failed the retry attempt...
            assert not ok
            final = read_eval_log(logs[0].location)
            assert final.status == "error"
            assert final.error is not None and "feed failure" in final.error.message
    finally:
        clear_all_eval_states()

    # ...but the reused run was already counted completed, not cancelled
    assert observed and observed[0] == (1, 0, 0)


def _initialized_location(logger: TaskLogger) -> str:
    """The location of a logger whose log has been initialised."""
    assert logger.location is not None
    return logger.location


# --- tasks fed through a handle (design/task-handles.md) --------------------


@solver
def _fed_solver() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.metadata.get("raise"):
            raise ValueError("rollout failed")
        return state

    return solve


def _fed_task(**kwargs: Any) -> Task:
    kwargs.setdefault("fail_on_error", False)
    return Task(
        dataset=samples_from_handle(), solver=[_fed_solver()], name="fed", **kwargs
    )


@solver
def _run_body(body: Any) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await body(state)
        return state

    return solve


def _creator(body: Any, name: str = "creator", **kwargs: Any) -> Task:
    return Task(
        dataset=[Sample(input="x")], solver=[_run_body(body)], name=name, **kwargs
    )


def _logs_named(logs: list[EvalLog], name: str) -> list[EvalLog]:
    return [log for log in logs if log.eval.task == name]


def test_fed_task_dataset_name_is_reserved() -> None:
    from inspect_ai.dataset import MemoryDataset

    assert _fed_task().dataset.name == "samples_from_handle"
    reserved = MemoryDataset([Sample(input="x")], name="samples_from_handle")
    with pytest.raises(ValueError, match="reserved"):
        Task(dataset=reserved)
    with pytest.raises(ValueError, match="reserved"):
        task_with(Task(dataset=[Sample(input="x")]), dataset=reserved)


def test_fed_task_sample_ids_and_delivery() -> None:
    handles: list[TaskHandle] = []
    sent: list[Sample] = []
    returned: list[list[str]] = []

    async def body(state: TaskState) -> None:
        [first, second] = [enqueue_task(_fed_task())[0] for _ in range(2)]
        handles.extend([first, second])
        # sent before the task starts, and several at once, equal in value
        samples = [Sample(input="same") for _ in range(3)]
        sent.extend(samples)
        runs: list[EvalSample] = []

        async def send(sample: Sample) -> None:
            runs.append(await first.enqueue_sample(sample))

        async with anyio.create_task_group() as tg:
            for sample in samples:
                tg.start_soon(send, sample)
        returned.append(sorted(str(run.id) for run in runs))
        # one sent while next_samples() blocks starts at once
        run = await first.enqueue_sample(Sample(input="later"))
        returned.append([str(run.id)])
        returned.append([str((await second.enqueue_sample(Sample(input="b"))).id)])
        # the channel holds no request once each call has returned
        queue = get_run_queue()
        assert queue is not None
        for handle in (first, second):
            record = queue.find(handle.task_id)
            assert record is not None and record.channel is not None
            assert record.channel.requests == {}

    logs = eval(_creator(body), model="mockllm/model", display="none")
    fed = {log.eval.task_id: log for log in _logs_named(logs, "fed")}
    first_token = handles[0].task_id[:8]
    second_token = handles[1].task_id[:8]
    assert first_token != second_token
    assert returned == [
        [f"send-{first_token}-000{n}" for n in (1, 2, 3)],
        [f"send-{first_token}-0004"],
        [f"send-{second_token}-0001"],
    ]
    # the caller's samples keep no id
    assert all(sample.id is None for sample in sent)
    first_log = fed[handles[0].task_id]
    assert first_log.samples is not None
    assert sorted(str(s.id) for s in first_log.samples) == [
        f"send-{first_token}-000{n}" for n in (1, 2, 3, 4)
    ]


def test_fed_tasks_of_a_retried_creator_share_no_sample_id() -> None:
    attempts: list[str] = []

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(_fed_task())
        run = await handle.enqueue_sample(Sample(input="x"))
        attempts.append(str(run.id))
        if len(attempts) == 1:
            raise ValueError("creator fails once")

    logs = eval(
        _creator(body),
        model="mockllm/model",
        display="none",
        task_retry_attempts=1,
    )
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert len(_logs_named(logs, "fed")) == 2


@pytest.mark.parametrize(
    "run_args",
    [{"sample_id": 3}, {"limit": 2}, {"epochs": 3}],
    ids=["sample_id", "limit", "epochs"],
)
def test_run_selection_does_not_apply_to_a_fed_task(run_args: dict[str, Any]) -> None:
    returned: list[int] = []

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(_fed_task())
        for _ in range(4):
            await handle.enqueue_sample(Sample(input="x"))
            returned.append(1)
        handle.close()

    creator = Task(
        dataset=[Sample(input=str(n), id=n) for n in range(1, 5)],
        solver=[_run_body(body)],
        name="creator",
    )
    logs = eval(creator, model="mockllm/model", display="none", **run_args)
    [creator_log] = _logs_named(logs, "creator")
    creator_runs = len(creator_log.samples or [])
    expected_runs = {"sample_id": 1, "limit": 2, "epochs": 12}[next(iter(run_args))]
    assert creator_runs == expected_runs
    fed_logs = _logs_named(logs, "fed")
    assert len(fed_logs) == creator_runs
    assert len(returned) == 4 * creator_runs
    for fed in fed_logs:
        assert fed.samples is not None and len(fed.samples) == 4
        assert fed.eval.config.limit is None
        assert fed.eval.config.sample_id is None
        assert fed.eval.config.epochs == 1


@pytest.mark.parametrize("reducer", ["at_least_2", "pass_at_2", "pass_k_2"])
def test_run_epoch_reducer_does_not_apply_to_a_fed_task(reducer: str) -> None:
    from inspect_ai import Epochs

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(_fed_task())
        await handle.enqueue_sample(Sample(input="x"))
        handle.close()

    logs = eval(
        _creator(body),
        model="mockllm/model",
        display="none",
        epochs=Epochs(3, reducer),
    )
    for fed in _logs_named(logs, "fed"):
        assert fed.status == "success"
        assert fed.eval.config.epochs == 1
        assert fed.eval.config.epochs_reducer in (None, [])
    [creator_log] = _logs_named(logs, "creator")
    assert creator_log.eval.config.epochs == 3
    assert creator_log.eval.config.epochs_reducer == [reducer]


def test_fed_task_settings_resolve_before_the_runs() -> None:
    from inspect_ai.approval import ApprovalPolicy, auto_approver

    async def body(state: TaskState) -> None:
        own = enqueue_task(
            _fed_task(
                time_limit=60,
                turn_limit=100,
                fail_on_error=False,
                max_samples=3,
                approval=[ApprovalPolicy(auto_approver("reject"), "*")],
            )
        )[0]
        none = enqueue_task(
            Task(dataset=samples_from_handle(), solver=[_fed_solver()], name="fed_none")
        )[0]
        enqueue_task(
            Task(dataset=[Sample(input="o")], turn_limit=100, epochs=1, name="ordinary")
        )
        for handle in (own, none):
            await handle.enqueue_sample(Sample(input="x"))
            handle.close()

    logs = eval(
        _creator(body),
        model="mockllm/model",
        display="none",
        time_limit=10,
        message_limit=5,
        turn_limit=5,
        fail_on_error=True,
        max_samples=2,
        epochs=3,
        approval=[ApprovalPolicy(auto_approver("approve"), "*")],
    )
    # the creator runs three epochs, each adding the three tasks
    assert len(_logs_named(logs, "fed")) == 3
    own = _logs_named(logs, "fed")[0]
    none = _logs_named(logs, "fed_none")[0]
    ordinary = _logs_named(logs, "ordinary")[0]
    assert own.eval.config.time_limit == 60
    assert own.eval.config.turn_limit == 100
    assert own.eval.config.fail_on_error is False
    assert own.eval.config.message_limit == 5
    assert own.eval.config.max_samples == 3
    assert none.eval.config.time_limit == 10
    assert none.eval.config.turn_limit == 5
    assert none.eval.config.fail_on_error is True
    assert none.eval.config.message_limit == 5
    assert none.eval.config.max_samples == 2
    # the run's approval policy applies to a fed task that sets its own
    assert own.eval.config.approval is not None
    assert own.eval.config.approval.approvers[0].params.get("decision") == "approve"
    # an ordinary added task takes the run's values, as before
    assert ordinary.eval.config.turn_limit == 5
    assert ordinary.eval.config.epochs == 3


def test_fed_task_without_max_samples_takes_the_model_default() -> None:
    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(_fed_task())
        await handle.enqueue_sample(Sample(input="x"))
        handle.close()

    logs = eval(_creator(body), model="mockllm/model", display="none")
    [fed] = _logs_named(logs, "fed")
    assert fed.eval.config.max_samples is None


def test_free_enqueue_sample_is_refused_in_a_fed_task() -> None:
    refused: list[BaseException] = []

    @solver
    def adds_own() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            try:
                enqueue_sample(Sample(input="extra"))
            except RuntimeError as ex:
                refused.append(ex)
            return state

        return solve

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(
            Task(dataset=samples_from_handle(), solver=[adds_own()], name="fed")
        )
        await handle.enqueue_sample(Sample(input="x"))
        handle.close()

    @solver
    def ordinary_adds() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            if state.input == "seed":
                enqueue_sample(Sample(input="added"))
            return state

        return solve

    ordinary = Task(
        dataset=SampleSource.from_samples([Sample(input="seed")]),
        solver=[ordinary_adds()],
        name="ordinary",
    )
    logs = eval([_creator(body), ordinary], model="mockllm/model", display="none")
    assert len(refused) == 1
    [fed] = _logs_named(logs, "fed")
    assert fed.samples is not None and len(fed.samples) == 1
    [ordinary_log] = _logs_named(logs, "ordinary")
    assert _sample_inputs(ordinary_log) == ["added", "seed"]


def test_first_errored_rollout_ends_a_fed_task_with_default_fail_on_error() -> None:
    outcomes: list[Any] = []

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(
            Task(dataset=samples_from_handle(), solver=[_fed_solver()], name="fed")
        )
        run = await handle.enqueue_sample(Sample(input="x", metadata={"raise": True}))
        outcomes.append(run.error is not None)
        with pytest.raises(TaskEndedError) as raised:
            await handle.enqueue_sample(Sample(input="y"))
        outcomes.append(raised.value.log)

    logs = eval(_creator(body), model="mockllm/model", display="none")
    [fed] = _logs_named(logs, "fed")
    assert fed.status == "error"
    assert outcomes[0] is True
    assert outcomes[1] is not None and outcomes[1].eval.eval_id == fed.eval.eval_id


@pytest.mark.parametrize("action", ["drain", "score", "error"])
def test_graceful_cancel_of_an_idle_fed_task_ends_it(
    action: Literal["drain", "score", "error"],
) -> None:
    from inspect_ai._control.cancel import cancel_task, drain_task

    outcomes: list[str] = []

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(_fed_task())
        await handle.enqueue_sample(Sample(input="x"))
        # the task idles in next_samples(); a graceful cancel ends it
        if action == "drain":
            drain_task(handle.task_id)
        else:
            cancel_task(handle.task_id, action=action)
        log = await handle.result()
        outcomes.append(log.status if log is not None else "none")
        with pytest.raises(TaskEndedError):
            await handle.enqueue_sample(Sample(input="y"))

    logs = eval(_creator(body), model="mockllm/model", display="none")
    assert _logs_named(logs, "creator")[0].status == "success"
    assert outcomes == ["success"]


def test_creator_attempt_end_closes_its_channels() -> None:
    async def body(state: TaskState) -> None:
        [used] = enqueue_task(_fed_task())
        enqueue_task(Task(dataset=samples_from_handle(), name="unused"))
        await used.enqueue_sample(Sample(input="x"))
        # neither handle is closed: the creator's attempt end closes both

    logs = eval(_creator(body), model="mockllm/model", display="none")
    assert sorted(log.eval.task for log in logs) == ["creator", "fed"]
    assert all(log.status == "success" for log in logs)


def test_fed_task_failure_does_not_fail_an_eval_set(tmp_path: Path) -> None:
    async def body(state: TaskState) -> None:
        [failing] = enqueue_task(
            Task(dataset=samples_from_handle(), solver=[_fed_solver()], name="fed")
        )
        await failing.enqueue_sample(Sample(input="x", metadata={"raise": True}))
        with pytest.raises(TaskEndedError):
            await failing.enqueue_sample(Sample(input="y"))
        # a fresh rollout task replaces the failed one
        [fresh] = enqueue_task(_fed_task())
        await fresh.enqueue_sample(Sample(input="z"))
        # and one cancelled before it starts, and one cancelled running
        [unstarted] = enqueue_task(_fed_task())
        unstarted.cancel()
        [running] = enqueue_task(_fed_task())
        await running.enqueue_sample(Sample(input="w"))
        running.cancel()

    success, logs = eval_set(
        _creator(body), log_dir=str(tmp_path), model="mockllm/model"
    )
    assert success
    fed_logs = _logs_named(logs, "fed")
    assert sorted(log.status for log in fed_logs) == ["error", "error", "success"]
    on_disk = [info.name for info in list_eval_logs(str(tmp_path))]
    assert len(on_disk) == 4

    # a creator that fails makes the result failure
    async def failing_body(state: TaskState) -> None:
        [handle] = enqueue_task(_fed_task())
        await handle.enqueue_sample(Sample(input="x"))
        raise ValueError("search failed")

    success, _ = eval_set(
        _creator(failing_body, name="failing"),
        log_dir=str(tmp_path / "failing"),
        model="mockllm/model",
        retry_attempts=0,
    )
    assert not success


def test_eval_retry_refuses_a_fed_tasks_log(tmp_path: Path) -> None:
    factory_calls: list[int] = []

    @task
    def registered_rollout() -> Task:
        factory_calls.append(1)
        return Task(dataset=SampleSource.from_samples([]), name="registered_rollout")

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(
            task_with(registered_rollout(), dataset=samples_from_handle())
        )
        await handle.enqueue_sample(Sample(input="x"))

    logs = eval(
        _creator(body), model="mockllm/model", display="none", log_dir=str(tmp_path)
    )
    [fed] = _logs_named(logs, "registered_rollout")
    assert fed.status == "success"
    assert fed.eval.dataset.name == "samples_from_handle"
    calls = len(factory_calls)
    before = {info.name for info in list_eval_logs(str(tmp_path))}
    with pytest.raises(PrerequisiteError, match="took its samples through"):
        eval_retry(fed, log_dir=str(tmp_path))
    assert len(factory_calls) == calls
    assert {info.name for info in list_eval_logs(str(tmp_path))} == before


@pytest.mark.parametrize("action", ["sample_cancel", "drain", "score", "error"])
async def test_sample_abandoned_before_running_settles_its_sender(
    tmp_path: Path, action: str
) -> None:
    from inspect_ai._control.cancel import cancel_sample, cancel_task, drain_task
    from inspect_ai._control.eval_state import latest_eval_for_task

    running = anyio.Event()
    release = anyio.Event()
    outcomes: dict[str, EvalSample | SampleAbandonedError] = {}
    ids: list[str] = []
    still_held: list[bool] = []

    @solver
    def hold() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            running.set()
            await release.wait()
            return state

        return solve

    async def body(state: TaskState) -> None:
        [handle] = enqueue_task(
            Task(
                dataset=samples_from_handle(),
                solver=[hold()],
                max_samples=1,
                fail_on_error=False,
                name="fed",
            )
        )
        queue = get_run_queue()
        assert queue is not None
        record = queue.find(handle.task_id)
        assert record is not None and record.channel is not None
        channel = record.channel

        async def send(label: str) -> None:
            try:
                outcomes[label] = await handle.enqueue_sample(Sample(input=label))
            except SampleAbandonedError as ex:
                outcomes[label] = ex
                # settled by the abandonment itself, while the task runs on
                still_held.append(str(ex.sample.id) in channel.requests)
                still_held.append(record.phase == "ended")

        async with anyio.create_task_group() as tg:
            tg.start_soon(send, "a")
            await running.wait()
            # b waits for the only sample slot
            tg.start_soon(send, "b")
            await anyio.wait_all_tasks_blocked()
            ids.extend(channel.requests)
            eval_state = latest_eval_for_task(handle.task_id)
            assert eval_state is not None
            if action == "sample_cancel":
                cancelled = await cancel_sample(
                    eval_state.eval_id, ids[1], 1, action="cancel"
                )
                assert cancelled is not None and cancelled["ok"]
            else:
                stamped = (
                    drain_task(handle.task_id)
                    if action == "drain"
                    else cancel_task(
                        handle.task_id,
                        action="score" if action == "score" else "error",
                    )
                )
                assert stamped is not None and stamped["ok"]
            release.set()
        await handle.result()

    with anyio.fail_after(30):
        logs = await eval_async(
            _creator(body), model="mockllm/model", log_dir=str(tmp_path)
        )
    assert all(log.status == "success" for log in logs)
    abandoned = outcomes["b"]
    assert isinstance(abandoned, SampleAbandonedError)
    assert abandoned.sample.id == ids[1] and ids[1].startswith("send-")
    assert still_held == [False, False]
    # a follows the directive's own rule
    ran = outcomes["a"]
    assert isinstance(ran, EvalSample) and ran.id == ids[0]
    if action in ("sample_cancel", "drain"):
        assert ran.error is None
    elif action == "error":
        assert ran.error is not None
