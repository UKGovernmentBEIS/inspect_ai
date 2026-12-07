"""End-to-end tests for starting a sample from another eval's checkpoint.

A ``react()`` agent counts with a host-side tool, one call per turn, under
``TurnInterval(every=1)``, so the first eval commits checkpoint N holding N
assistant turns. No sandbox: the host restic repo is the only snapshot,
except in the Docker test of what a sourced sample's sandbox can reach.
Each test starts a new eval from one of those checkpoints through
``CheckpointConfig(source=CheckpointSource(...))``, except the test of the
seed itself, which calls ``seed_from_source`` directly, and the unit test
of the model-call check. The tests whose eval fails before the source is
read need no source log and are not ``slow``.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from test_helpers.utils import skip_if_no_docker

from checkpoint.docker_projects import checkpoint_docker_projects
from checkpoint.transcript_store_cache import (
    CACHE_DIR_ENV,
    redirect_transcript_store_cache_dir,
)
from inspect_ai import Task, eval, eval_retry, task, task_with
from inspect_ai._sentinel._scope import ModelOrigin, sentinel_scope, sentinel_solving
from inspect_ai._util import asyncfiles
from inspect_ai._util._async import current_async_backend
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import file, filesystem
from inspect_ai.agent import as_solver, react
from inspect_ai.dataset import Sample
from inspect_ai.event import (
    Event,
    InfoEvent,
    ModelEvent,
    SpanBeginEvent,
    SpanEndEvent,
    ToolEvent,
)
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.log import (
    EvalLog,
    EvalSample,
    ProvenanceData,
    invalidate_samples,
    resolve_sample_attachments,
)
from inspect_ai.log import _samples as log_samples
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model import _check_checkpoint_source_restored
from inspect_ai.scorer import (
    CORRECT,
    Score,
    Scorer,
    Target,
    accuracy,
    includes,
    score,
    scorer,
)
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver
from inspect_ai.tool import Tool, ToolChoice, ToolInfo, bash, tool
from inspect_ai.util import (
    CheckpointConfig,
    CheckpointSource,
    TurnInterval,
    current_checkpointer,
)
from inspect_ai.util._checkpoint._layout import staging_dir
from inspect_ai.util._checkpoint._layout.eval_checkpoints_dir import (
    eval_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    SOURCE_RECORD_FILE,
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.schemas import (
    Checkpoint,
    CheckpointSourceRecord,
    ResticConfig,
)
from inspect_ai.util._checkpoint._sandbox_restic.repo import _SANDBOX_RESTIC_DIR
from inspect_ai.util._checkpoint._source_seed import seed_from_source
from inspect_ai.util._restic import resolve_restic

MODEL = "mockllm/model"
ANSWER = "done"
# the script submits once this many tool results are in the conversation
SUBMIT_AFTER = 5
UNREAD_SOURCE = "logs/never-read.eval"
"""A source log for the tests whose eval fails before the source is read."""


@tool
def count(fail_at: int | None = None) -> Tool:
    calls = 0

    async def execute() -> str:
        """Count one call.

        Returns:
            Where the checkpoint resume this call runs under came from.
        """
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise RuntimeError(f"count failed on call {calls}")
        cp = current_checkpointer()
        return f"resume origin: {cp.resume_origin if cp is not None else None}"

    return execute


def _script(
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
) -> ModelOutput:
    if not tools:
        return ModelOutput.from_content(MODEL, ANSWER)
    if sum(isinstance(m, ChatMessageTool) for m in input) < SUBMIT_AFTER:
        return ModelOutput.for_tool_call(MODEL, "count", {})
    return ModelOutput.for_tool_call(MODEL, "submit", {"answer": ANSWER})


@task
def counting(fail_at: int | None = None, model_name: str = MODEL) -> Task:
    """``fail_at``: the tool call (counted per run) that raises."""
    return Task(
        dataset=[Sample(id=1, input="Count.", target=ANSWER)],
        solver=react(tools=[count(fail_at)]),
        scorer=includes(),
        # on the task, not the eval: eval_retry() rebuilds the task from this
        # factory, while a model passed to eval() would lose its script
        model=get_model(model_name, custom_outputs=_script),
        checkpoint=CheckpointConfig(trigger=TurnInterval(every=1)),
    )


@solver
def without_a_model(ends_on_a_limit: bool) -> Solver:
    """Return, or end on a limit, without a model call or entering ``checkpointer()``."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if ends_on_a_limit:
            # below the message count, so the message limit is exceeded
            state.message_limit = 0
        return state

    return solve


def _source(log: str | None, **kwargs: Any) -> CheckpointConfig:
    assert log is not None
    return CheckpointConfig(
        trigger=TurnInterval(every=1), source=CheckpointSource(log=log, **kwargs)
    )


def _checkpoint_ids(log: EvalLog) -> list[int]:
    return [
        e.checkpoint_id
        for e in _only_sample(log).events
        if isinstance(e, CheckpointEvent)
    ]


def _only_sample(log: EvalLog) -> EvalSample:
    assert log.samples is not None and len(log.samples) == 1
    return log.samples[0]


def _after_restore(sample: EvalSample) -> list[Event]:
    """The sample's events after its last checkpoint restore span closed."""
    restores = {
        e.id
        for e in sample.events
        if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
    }
    assert restores, "the sample restored no checkpoint"
    last_end = max(
        i
        for i, e in enumerate(sample.events)
        if isinstance(e, SpanEndEvent) and e.id in restores
    )
    return sample.events[last_end + 1 :]


def _first_call_assistant_turns(sample: EvalSample) -> int:
    model_event = next(e for e in _after_restore(sample) if isinstance(e, ModelEvent))
    return sum(m.role == "assistant" for m in model_event.input)


def _first_tool_result(sample: EvalSample) -> object:
    return next(e for e in _after_restore(sample) if isinstance(e, ToolEvent)).result


def _new_checkpoint_ids(sample: EvalSample) -> list[int]:
    return [
        e.checkpoint_id
        for e in _after_restore(sample)
        if isinstance(e, CheckpointEvent)
    ]


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(directory)): p.read_bytes()
        for p in directory.rglob("*")
        if p.is_file()
    }


def _sample_dir(log: EvalLog, epoch: int = 1) -> str:
    assert log.location is not None
    return sample_checkpoints_dir(eval_checkpoints_dir(log.location, None), 1, epoch)


def _password(sample_dir: str) -> str:
    with file(f"{sample_dir}/restic/restic-config.json", "r") as f:
        return ResticConfig.model_validate_json(f.read()).restic_password


def _assert_whole_and_pruned(
    sample_dir: Path, repo: str, password: str, tmp_path: Path
) -> None:
    """``sample_dir``'s ``repo`` holds only what its committed checkpoints need.

    Every snapshot is one a committed checkpoint file in ``sample_dir``
    records (a later snapshot of the source would keep its data referenced),
    ``restic check`` passes, and ``restic recover`` finds nothing.
    """
    restic = str(anyio.run(resolve_restic))
    env = {"RESTIC_PASSWORD": password, "PATH": os.environ.get("PATH", "")}

    def run(copy: Path, *args: str) -> bytes:
        return subprocess.run(
            [restic, "-r", str(copy), *args], env=env, capture_output=True, check=True
        ).stdout

    checkpoints = [
        Checkpoint.model_validate_json(p.read_bytes())
        for p in sample_dir.glob("ckpt-*.json")
    ]
    recorded = [
        c.host if repo == "restic/host" else c.sandboxes.get(repo.rsplit("/", 1)[1])
        for c in checkpoints
    ]
    recorded_ids = [d.snapshot_id for d in recorded if d is not None]
    # on a copy: recover writes a snapshot of whatever it finds
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        copy = Path(scratch) / "repo"
        shutil.copytree(sample_dir / repo, copy)
        snapshots = json.loads(run(copy, "snapshots", "--json"))
        assert not [
            s["tags"]
            for s in snapshots
            if not any(s["id"].startswith(r) for r in recorded_ids)
        ], f"{repo} keeps snapshots no committed checkpoint records"
        run(copy, "check")
        run(copy, "recover")
        snapshots = json.loads(run(copy, "snapshots", "--json"))
    assert not [s for s in snapshots if "recovered" in (s.get("tags") or [])]


def _download(record: str, to: Path) -> None:
    """Copy every object under the S3 dir ``record`` into the local dir ``to``."""
    fs = filesystem(record)
    for uri in fs.fs.find(record):
        rel = uri.split(f"{asyncfiles.s3_bucket_and_key(record)[1]}/", 1)[1]
        (to / rel).parent.mkdir(parents=True, exist_ok=True)
        fs.fs.get_file(uri, str(to / rel))


@pytest.fixture(scope="module")
def _module_cache_dir(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """The autouse cache redirect, for the module fixtures' evals."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv(CACHE_DIR_ENV, str(tmp_path_factory.mktemp("module-cache")))
        with redirect_transcript_store_cache_dir():
            yield


@pytest.fixture(scope="module")
def first_log(
    tmp_path_factory: pytest.TempPathFactory, _module_cache_dir: None
) -> EvalLog:
    """An errored sample: the tool raised on its fifth call."""
    log = eval(counting(fail_at=5), log_dir=str(tmp_path_factory.mktemp("first")))[0]
    assert log.status == "error"
    ids = _checkpoint_ids(log)
    assert len(ids) >= 3 and ids == list(range(1, len(ids) + 1)), ids
    return log


@pytest.fixture(scope="module")
def completed_log(
    tmp_path_factory: pytest.TempPathFactory, _module_cache_dir: None
) -> EvalLog:
    """A sample whose agent submitted, so its latest checkpoint is agent_complete."""
    log = eval(counting(), log_dir=str(tmp_path_factory.mktemp("completed")))[0]
    assert log.status == "success"
    checkpoints = [
        e for e in _only_sample(log).events if isinstance(e, CheckpointEvent)
    ]
    assert checkpoints and checkpoints[-1].trigger == "agent_complete"
    return log


@pytest.mark.slow
def test_source_resumes_from_chosen_checkpoint(
    first_log: EvalLog, tmp_path: Path
) -> None:
    assert first_log.location is not None
    first_dir = Path(first_log.location).parent
    before = _snapshot(first_dir)

    log = eval(
        counting(),
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "success", log.error
    sample = _only_sample(log)
    assert _first_call_assistant_turns(sample) == 2
    assert _first_tool_result(sample) == "resume origin: source"
    new_ids = _new_checkpoint_ids(sample)
    assert new_ids and new_ids[0] == 3, new_ids
    assert _snapshot(first_dir) == before


@pytest.mark.slow
def test_source_seeds_every_epoch(first_log: EvalLog, tmp_path: Path) -> None:
    log = eval(
        counting(),
        log_dir=str(tmp_path),
        epochs=3,
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "success", log.error
    assert log.samples is not None
    assert sorted(s.epoch for s in log.samples) == [1, 2, 3]
    assert [_first_call_assistant_turns(s) for s in log.samples] == [2, 2, 2]


@pytest.mark.slow
def test_source_with_a_different_model(first_log: EvalLog, tmp_path: Path) -> None:
    log = eval(
        counting(model_name="mockllm/other"),
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "success", log.error
    assert log.eval.model == "mockllm/other"
    assert _first_call_assistant_turns(_only_sample(log)) == 2


@pytest.mark.slow
def test_source_at_the_final_checkpoint_only_scores(
    completed_log: EvalLog, tmp_path: Path
) -> None:
    log = eval(
        counting(),
        log_dir=str(tmp_path),
        checkpoint=_source(completed_log.location, sample_id=1),
    )[0]

    assert log.status == "success", log.error
    sample = _only_sample(log)
    assert not [e for e in _after_restore(sample) if isinstance(e, ModelEvent)]
    assert sample.scores is not None
    assert sample.scores["includes"].value == CORRECT


@pytest.mark.slow
def test_agent_that_never_enters_checkpointer_fails_at_its_first_model_call(
    first_log: EvalLog, tmp_path: Path
) -> None:
    log = eval(
        counting(),
        solver=generate(),
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "error"
    sample = _only_sample(log)
    assert sample.error is not None
    assert "its agent did not restore from it" in sample.error.message
    assert not [e for e in sample.events if isinstance(e, ModelEvent)]


@scorer(metrics=[accuracy()])
def asks_the_model() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=(await get_model().generate("Grade.")).completion)

    return score


@pytest.mark.slow
def test_refusal_does_not_reach_scoring(first_log: EvalLog, tmp_path: Path) -> None:
    log = eval(
        task_with(counting(), scorer=asks_the_model()),
        solver=generate(),
        score_on_error=True,
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    sample = _only_sample(log)
    assert sample.error is not None
    assert "its agent did not restore from it" in sample.error.message
    assert sample.scores is not None
    assert sample.scores["asks_the_model"].value == ANSWER


@solver
def scores_before_restoring() -> Solver:
    """Call ``score()`` in the solve, before a checkpoint-aware agent restores."""
    agent = as_solver(react(tools=[count()]))

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await score(state)
        return await agent(state, generate)

    return solve


@pytest.mark.slow
def test_a_scorer_in_the_solve_may_call_a_model_before_the_restore(
    first_log: EvalLog, tmp_path: Path
) -> None:
    log = eval(
        task_with(counting(), scorer=asks_the_model()),
        solver=scores_before_restoring(),
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "success", log.error
    assert _first_call_assistant_turns(_only_sample(log)) == 2


@pytest.mark.parametrize(
    "has_active,entered,in_solve,origin,refused",
    [
        pytest.param(True, False, True, "agent", True, id="in-the-solve-before-entry"),
        pytest.param(True, False, True, "scorer", False, id="scorer"),
        pytest.param(True, False, False, "agent", False, id="outside-the-solve"),
        pytest.param(True, True, True, "agent", False, id="after-entry"),
        pytest.param(False, False, True, "agent", False, id="no-active-sample"),
    ],
)
def test_model_call_check_of_a_sourced_sample(
    monkeypatch: pytest.MonkeyPatch,
    has_active: bool,
    entered: bool,
    in_solve: bool,
    origin: ModelOrigin,
    refused: bool,
) -> None:
    active = SimpleNamespace(
        checkpoint_sourced=True, checkpointer=SimpleNamespace(was_entered=entered)
    )
    monkeypatch.setattr(
        log_samples, "sample_active", lambda: active if has_active else None
    )

    with contextlib.ExitStack() as stack:
        if in_solve:
            stack.enter_context(sentinel_solving())
        stack.enter_context(sentinel_scope(origin))
        if refused:
            with pytest.raises(RuntimeError, match="did not restore from it"):
                _check_checkpoint_source_restored()
        else:
            _check_checkpoint_source_restored()


@pytest.mark.slow
@pytest.mark.parametrize("ends_on_a_limit", [False, True])
def test_agent_that_never_enters_checkpointer_is_an_error(
    first_log: EvalLog, tmp_path: Path, ends_on_a_limit: bool
) -> None:
    """An agent that calls no model fails when it ends, however it ends."""
    log = eval(
        counting(),
        solver=without_a_model(ends_on_a_limit),
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "error"
    sample = _only_sample(log)
    assert sample.error is not None and "nothing was restored" in sample.error.message
    assert (sample.limit is not None) == ends_on_a_limit


@pytest.mark.slow
def test_restored_sample_ending_on_a_spent_limit_is_not_an_error(
    first_log: EvalLog, tmp_path: Path
) -> None:
    """Restoring 3 turns under a 1-turn limit raises inside ``checkpointer()``."""
    log = eval(
        counting(),
        turn_limit=1,
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=3),
    )[0]

    sample = _only_sample(log)
    assert sample.error is None, sample.error
    assert sample.limit is not None and sample.limit.type == "turn"
    _after_restore(sample)


@pytest.mark.slow
def test_retry_with_the_source_refuses_the_first_model_call(
    first_log: EvalLog, tmp_path: Path
) -> None:
    config = _source(first_log.location, sample_id=1, checkpoint_id=2)
    sourced = eval(
        counting(), solver=generate(), log_dir=str(tmp_path), checkpoint=config
    )[0]
    assert sourced.status == "error"

    retried = eval_retry(sourced, log_dir=str(tmp_path), checkpoint=config)[0]

    assert retried.status == "error"
    sample = _only_sample(retried)
    assert sample.error is not None
    assert "its agent did not restore from it" in sample.error.message
    assert not [e for e in sample.events if isinstance(e, ModelEvent)]


def test_source_requires_checkpointing(tmp_path: Path) -> None:
    log = eval(
        task_with(counting(), checkpoint=False),
        log_dir=str(tmp_path),
        checkpoint=_source(UNREAD_SOURCE, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "error"
    assert log.error is not None
    assert "checkpoint=False at the task or eval layer" in log.error.message
    assert not log.samples


def test_source_requires_explicit_sample_ids(tmp_path: Path) -> None:
    task = task_with(counting(), dataset=[Sample(input="Count.", target=ANSWER)])
    with pytest.raises(
        PrerequisiteError, match=r"task 'counting'.* order.*explicit ids"
    ):
        eval(
            task,
            log_dir=str(tmp_path),
            checkpoint=_source(UNREAD_SOURCE, sample_id=1, checkpoint_id=2),
        )
    assert not list(tmp_path.iterdir())


def test_a_source_on_a_samples_own_config_is_refused(tmp_path: Path) -> None:
    sample_config = CheckpointConfig(
        source=CheckpointSource(log=UNREAD_SOURCE, sample_id=1)
    )
    task = task_with(
        counting(),
        dataset=[Sample(id=1, input="Count.", target=ANSWER, checkpoint=sample_config)],
    )
    with pytest.raises(
        PrerequisiteError, match=r"Sample 1 of task 'counting'.* task or eval layer"
    ):
        eval(task, log_dir=str(tmp_path))
    assert not list(tmp_path.iterdir())


def test_a_source_sample_id_the_eval_does_not_run_fails_before_the_log(
    tmp_path: Path,
) -> None:
    log = eval(
        counting(),
        log_dir=str(tmp_path),
        checkpoint=_source(UNREAD_SOURCE, sample_id="1", checkpoint_id=2),
    )[0]

    assert log.status == "error"
    assert log.error is not None
    assert "'1' (str) is not among the samples this eval runs" in log.error.message
    # no log and no checkpoints dir
    assert list(tmp_path.iterdir()) == []


@pytest.mark.slow
def test_a_missing_source_checkpoint_fails_before_the_log(
    first_log: EvalLog, tmp_path: Path
) -> None:
    log = eval(
        counting(),
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=99),
    )[0]

    assert log.status == "error"
    assert log.error is not None
    assert f"checkpoint source copy failed (from {first_log.location})" in (
        log.error.message
    )
    # no log and no checkpoints dir
    assert list(tmp_path.iterdir()) == []


@pytest.mark.slow
@pytest.mark.parametrize("fail_at,origin,turns", [(1, "source", 3), (2, "retry", 4)])
def test_sample_retry_of_a_sourced_sample(
    first_log: EvalLog, tmp_path: Path, fail_at: int, origin: str, turns: int
) -> None:
    """The tool fails before (call 1) or after (call 2) the new eval's first commit."""
    log = eval(
        counting(fail_at=fail_at),
        log_dir=str(tmp_path),
        retry_on_error=1,
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=3),
    )[0]

    assert log.status == "success", log.error
    sample = _only_sample(log)
    assert sample.error_retries is not None and len(sample.error_retries) == 1
    assert _first_call_assistant_turns(sample) == turns
    assert _first_tool_result(sample) == f"resume origin: {origin}"


@pytest.mark.slow
@pytest.mark.parametrize(
    "checkpoint_id,fail_at,origin",
    [(2, None, "source"), (3, 2, "retry"), (None, 2, "retry")],
    ids=["sourced", "retry-of-a-sourced-sample", "ordinary-retry"],
)
def test_resume_event_says_where_the_state_came_from(
    first_log: EvalLog,
    tmp_path: Path,
    checkpoint_id: int | None,
    fail_at: int | None,
    origin: str,
) -> None:
    """The retries fail after one checkpoint of their own and resume from it."""
    assert first_log.location is not None
    log = eval(
        counting(fail_at=fail_at),
        retry_on_error=1,
        log_dir=str(tmp_path),
        checkpoint=None
        if checkpoint_id is None
        else _source(first_log.location, sample_id=1, checkpoint_id=checkpoint_id),
    )[0]

    assert log.status == "success", log.error
    [data] = [
        e.data
        # the log stores the long source path as an attachment
        for e in _after_restore(resolve_sample_attachments(_only_sample(log)))
        if isinstance(e, InfoEvent)
        and e.source == "checkpoint"
        and isinstance(e.data, dict)
        and e.data.get("event") == "resume"
    ]
    source = CheckpointSourceRecord(
        log=first_log.location, sample_id=1, epoch=1, checkpoint_id=2
    )
    assert data == {
        "event": "resume",
        "attempt": "resume",
        "report": None,
        "origin": origin,
        "source": source.model_dump(mode="json") if origin == "source" else None,
    }


@pytest.mark.slow
def test_a_sample_the_source_does_not_name_runs_from_the_start(
    first_log: EvalLog, tmp_path: Path
) -> None:
    two_samples = task_with(
        counting(),
        dataset=[
            Sample(id=1, input="Count.", target=ANSWER),
            Sample(id=2, input="Count.", target=ANSWER),
        ],
    )

    log = eval(
        two_samples,
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "success", log.error
    assert log.samples is not None
    samples = {s.id: s for s in log.samples}
    assert _first_call_assistant_turns(samples[1]) == 2
    other = samples[2]
    assert not [
        e
        for e in other.events
        if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
    ]
    first_call = next(e for e in other.events if isinstance(e, ModelEvent))
    assert not [m for m in first_call.input if m.role == "assistant"]
    tool_result = next(e for e in other.events if isinstance(e, ToolEvent)).result
    assert tool_result == "resume origin: None"


@pytest.fixture
def unshared_async_fs() -> Iterator[None]:
    """Each run opens its own ``AsyncFilesystem``, as outside the test harness.

    The autouse one in ``conftest.py`` would keep the eval's S3 client,
    bound to an event loop that is closed once ``eval()`` returns, for the
    log's lazy sample reads afterwards.
    """
    token = asyncfiles._current_async_fs.set(None)
    yield
    asyncfiles._current_async_fs.reset(token)


@pytest.mark.slow
def test_source_into_a_remote_log_dir(
    first_log: EvalLog, mock_s3: None, unshared_async_fs: None, tmp_path: Path
) -> None:
    """The record is copied to S3, and restore pulls the dir through local staging."""
    assert first_log.location is not None
    config = _source(first_log.location, sample_id=1, checkpoint_id=2)
    config.retention = "retain"

    log = eval(
        counting(), log_dir=f"s3://test-bucket/{tmp_path.name}", checkpoint=config
    )[0]

    assert log.status == "success", log.error
    assert log.location is not None and log.location.startswith("s3://")
    sample = _only_sample(log)
    assert _first_call_assistant_turns(sample) == 2
    assert _first_tool_result(sample) == "resume origin: source"
    record = sample_checkpoints_dir(eval_checkpoints_dir(log.location, None), 1, 1)
    with file(f"{record}/{SOURCE_RECORD_FILE}", "r") as f:
        assert CheckpointSourceRecord.model_validate_json(
            f.read()
        ) == CheckpointSourceRecord(
            log=first_log.location, sample_id=1, epoch=1, checkpoint_id=2
        )


@pytest.mark.slow
def test_a_sourced_eval_on_s3_holds_no_later_data(
    first_log: EvalLog, mock_s3: None, unshared_async_fs: None, tmp_path: Path
) -> None:
    """The seeded copy on S3 is whole, without the source's later data.

    The first tool call fails before any checkpoint fires, so the
    destination is as the seed and the restore left it.
    """
    assert first_log.location is not None
    config = _source(first_log.location, sample_id=1, checkpoint_id=2)
    config.retention = "retain"

    log = eval(
        counting(fail_at=1),
        log_dir=f"s3://test-bucket/{tmp_path.name}",
        checkpoint=config,
    )[0]

    error = _only_sample(log).error
    assert error is not None and "count failed on call 1" in error.message
    record = _sample_dir(log)
    sample_dir = tmp_path / "sample"
    _download(record, sample_dir)
    _assert_whole_and_pruned(sample_dir, "restic/host", _password(record), tmp_path)


@pytest.mark.slow
@pytest.mark.parametrize("remote", [False, True])
async def test_seed_leaves_every_epoch_whole_and_pruned(
    first_log: EvalLog,
    tmp_path: Path,
    remote: bool,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # both legs' staging dirs would otherwise share the cache dir's "new"
    monkeypatch.setattr(
        staging_dir, "inspect_cache_dir", lambda subdir: tmp_path / "cache" / subdir
    )
    if remote:
        if current_async_backend() == "trio":
            pytest.skip("S3 through moto does not run under trio")
        request.getfixturevalue("mock_s3")
    root = f"s3://test-bucket/{tmp_path.name}" if remote else str(tmp_path)
    dest = f"{root}/new.checkpoints"
    assert first_log.location is not None
    chosen = await seed_from_source(
        source=CheckpointSource(log=first_log.location, sample_id=1, checkpoint_id=2),
        destination_eval_dir=dest,
        epochs=[1, 2],
        log_location=f"{root}/new.eval",
    )
    assert chosen == 2
    for epoch in (1, 2):
        record = sample_checkpoints_dir(dest, 1, epoch)
        local = Path(record)
        if remote:
            local = tmp_path / f"epoch-{epoch}"
            _download(record, local)
        # in a worker thread: it runs restic with `anyio.run`
        await anyio.to_thread.run_sync(
            _assert_whole_and_pruned,
            local,
            "restic/host",
            _password(record),
            tmp_path,
        )


@pytest.mark.slow
def test_retry_of_a_sourced_eval_ignores_the_source(
    first_log: EvalLog, tmp_path: Path
) -> None:
    # a disposable copy of the source, deleted before the retry
    assert first_log.location is not None
    source_dir = tmp_path / "source"
    shutil.copytree(Path(first_log.location).parent, source_dir)
    config = _source(
        str(source_dir / Path(first_log.location).name), sample_id=1, checkpoint_id=3
    )
    log_dir = str(tmp_path / "logs")
    # one call succeeds and commits checkpoint 4, the next raises
    sourced = eval(counting(fail_at=2), log_dir=log_dir, checkpoint=config)[0]
    assert sourced.status == "error"
    assert _new_checkpoint_ids(_only_sample(sourced)) == [4]
    shutil.rmtree(source_dir)

    retried = eval_retry(sourced, log_dir=log_dir, checkpoint=config)[0]

    assert retried.status == "success", retried.error
    sample = _only_sample(retried)
    # its own checkpoint 4, not the source's checkpoint 3
    assert _first_call_assistant_turns(sample) == 4
    assert _first_tool_result(sample) == "resume origin: retry"
    _assert_whole_and_pruned(
        Path(_sample_dir(retried)),
        "restic/host",
        _password(_sample_dir(retried)),
        tmp_path,
    )


@pytest.mark.slow
@pytest.mark.parametrize("pass_source", [True, False])
def test_retry_of_an_invalidated_sourced_sample(
    first_log: EvalLog, tmp_path: Path, pass_source: bool
) -> None:
    config = _source(first_log.location, sample_id=1, checkpoint_id=3)
    sourced = eval(counting(fail_at=2), log_dir=str(tmp_path), checkpoint=config)[0]
    assert sourced.status == "error"
    invalidated = invalidate_samples(sourced, "all", ProvenanceData(author="test"))

    retried = eval_retry(
        invalidated,
        log_dir=str(tmp_path),
        checkpoint=config
        if pass_source
        else CheckpointConfig(trigger=TurnInterval(every=1)),
    )[0]

    sample = _only_sample(retried)
    if pass_source:
        assert sample.error is not None
        assert "no committed checkpoint to restore" in sample.error.message
        assert not [e for e in sample.events if isinstance(e, ModelEvent)]
    else:
        # runs fresh: the retried task's own failure on its second tool call,
        # not the refusal to start a sourced sample without a checkpoint
        assert sample.error is not None
        assert "count failed on call 2" in sample.error.message
        assert not [
            e
            for e in sample.events
            if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
        ]
        first_call = next(e for e in sample.events if isinstance(e, ModelEvent))
        assert not [m for m in first_call.input if m.role == "assistant"]


LATER = "LATER-ONLY-DATA"
"""Written to the sandbox only after the source's checkpoint 1."""


def _bash_script(commands: list[str]) -> Callable[..., ModelOutput]:
    """One bash call per turn, by the number of tool results so far, then submit."""

    def script(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        n = sum(isinstance(m, ChatMessageTool) for m in input)
        if n < len(commands):
            return ModelOutput.for_tool_call(MODEL, "bash", {"command": commands[n]})
        return ModelOutput.for_tool_call(MODEL, "submit", {"answer": ANSWER})

    return script


def _sandboxed(commands: list[str]) -> Task:
    return Task(
        dataset=[Sample(id=1, input="Work.", target=ANSWER)],
        solver=react(tools=[bash(timeout=120)]),
        scorer=includes(),
        sandbox="docker",
        # not memoized: the cache key ignores the script
        model=get_model(MODEL, custom_outputs=_bash_script(commands), memoize=False),
        checkpoint=CheckpointConfig(trigger=TurnInterval(every=1), retention="retain"),
    )


@skip_if_no_docker
@pytest.mark.slow
def test_sourced_sandbox_cannot_recover_the_sources_later_data(tmp_path: Path) -> None:
    """A root agent with the repo password recovers nothing from after the cut.

    The probe does what an agent that read the password from a restic
    process's environment can: ``restic recover`` on the repo the sandbox
    holds, then restores every snapshot. The source's storage keeps it all.
    """
    restic = f"{_SANDBOX_RESTIC_DIR}/restic"
    with checkpoint_docker_projects(tmp_path):
        source = eval(
            _sandboxed(["echo one > /root/f1", f"echo {LATER} > /root/later.txt"]),
            log_dir=str(tmp_path / "source"),
        )[0]
        assert source.status == "success", source.error
        assert source.location is not None
        password = _password(_sample_dir(source))
        probe = (
            f"export RESTIC_PASSWORD={shlex.quote(password)}; cat /root/f1; "
            f"cp -r {_SANDBOX_RESTIC_DIR}/repo /tmp/repo; "
            f"{restic} -r /tmp/repo recover >/dev/null 2>&1; "
            f"for s in $({restic} -r /tmp/repo list snapshots); do "
            f"{restic} -r /tmp/repo restore $s --target /tmp/rec/$s >/dev/null 2>&1; "
            # a pattern that is not the text, so the command never shows it
            f"done; grep -rh '{LATER[:-1]}[{LATER[-1]}]' /tmp/rec; echo probed"
        )

        branch = eval(
            # index 0 is the source's first turn, restored from checkpoint 1
            _sandboxed(["echo fresh-start", probe]),
            log_dir=str(tmp_path / "branch"),
            # the second epoch's copy is made from the first's
            epochs=2,
            checkpoint=CheckpointConfig(
                source=CheckpointSource(
                    log=source.location, sample_id=1, checkpoint_id=1
                )
            ),
        )[0]

    assert branch.status == "success", branch.error
    assert branch.samples is not None and len(branch.samples) == 2
    for sample in branch.samples:
        result = _first_tool_result(sample)
        assert isinstance(result, str) and "one" in result and "probed" in result
        assert LATER not in result
        # what a retry or resume of the branch would copy
        sample_dir = Path(_sample_dir(branch, sample.epoch))
        for repo in ("restic/host", "restic/sandboxes/default"):
            _assert_whole_and_pruned(sample_dir, repo, password, tmp_path)
