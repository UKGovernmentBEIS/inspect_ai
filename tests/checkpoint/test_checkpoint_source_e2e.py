"""End-to-end tests for starting a sample from another eval's checkpoint.

A ``react()`` agent counts with a host-side tool, one call per turn, under
``TurnInterval(every=1)``, so the first eval commits checkpoint N holding N
assistant turns. No sandbox: the host restic repo is the only snapshot.
Each test starts a new eval from one of those checkpoints through
``CheckpointConfig(source=CheckpointSource(...))``.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from checkpoint.transcript_store_cache import (
    CACHE_DIR_ENV,
    redirect_transcript_store_cache_dir,
)
from inspect_ai import Task, eval, eval_retry, task, task_with
from inspect_ai._util import asyncfiles
from inspect_ai._util.file import file
from inspect_ai.agent import react
from inspect_ai.dataset import Sample
from inspect_ai.event import Event, ModelEvent, SpanBeginEvent, SpanEndEvent, ToolEvent
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.log import (
    EvalLog,
    EvalSample,
    ProvenanceData,
    invalidate_samples,
)
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.scorer import CORRECT, includes
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver
from inspect_ai.tool import Tool, ToolChoice, ToolInfo, tool
from inspect_ai.util import (
    CheckpointConfig,
    CheckpointSource,
    TurnInterval,
    current_checkpointer,
)
from inspect_ai.util._checkpoint._layout.eval_checkpoints_dir import (
    eval_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.sample_checkpoints_dir import (
    SOURCE_RECORD_FILE,
    sample_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.schemas import CheckpointSourceRecord

MODEL = "mockllm/model"
ANSWER = "done"
# the script submits once this many tool results are in the conversation
SUBMIT_AFTER = 5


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
def generate_until_limit() -> Solver:
    """Generate until a limit ends the sample, without entering ``checkpointer()``."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        while True:
            state = await generate(state)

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
@pytest.mark.parametrize("ends_on_a_limit", [False, True])
def test_agent_that_never_enters_checkpointer_is_an_error(
    first_log: EvalLog, tmp_path: Path, ends_on_a_limit: bool
) -> None:
    log = eval(
        counting(),
        solver=generate_until_limit() if ends_on_a_limit else generate(),
        message_limit=4 if ends_on_a_limit else None,
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "error"
    error = _only_sample(log).error
    assert error is not None and "nothing was restored" in error.message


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
def test_retry_without_the_source_still_requires_entering_checkpointer(
    first_log: EvalLog, tmp_path: Path
) -> None:
    config = _source(first_log.location, sample_id=1, checkpoint_id=2)
    sourced = eval(
        counting(), solver=generate(), log_dir=str(tmp_path), checkpoint=config
    )[0]
    assert sourced.status == "error"

    retried = eval_retry(sourced, log_dir=str(tmp_path))[0]

    assert retried.status == "error"
    error = _only_sample(retried).error
    assert error is not None and "nothing was restored" in error.message


@pytest.mark.slow
def test_source_requires_checkpointing(first_log: EvalLog, tmp_path: Path) -> None:
    log = eval(
        task_with(counting(), checkpoint=False),
        log_dir=str(tmp_path),
        checkpoint=_source(first_log.location, sample_id=1, checkpoint_id=2),
    )[0]

    assert log.status == "error"
    assert log.error is not None and "requires checkpointing" in log.error.message
    assert not log.samples


@pytest.mark.slow
@pytest.mark.parametrize(
    "sample_id,checkpoint_id,message",
    [
        ("1", 2, "'1' (str) is not among the samples this eval runs"),
        (1, 99, "checkpoint source copy failed (from {log})"),
    ],
)
def test_bad_source_fails_before_the_log(
    first_log: EvalLog,
    tmp_path: Path,
    sample_id: int | str,
    checkpoint_id: int,
    message: str,
) -> None:
    log = eval(
        counting(),
        log_dir=str(tmp_path),
        checkpoint=_source(
            first_log.location, sample_id=sample_id, checkpoint_id=checkpoint_id
        ),
    )[0]

    assert log.status == "error"
    assert log.error is not None
    assert message.format(log=first_log.location) in log.error.message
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


@pytest.mark.slow
@pytest.mark.parametrize("retry_with_source", [True, False])
def test_invalidated_sourced_sample_fails_instead_of_starting_fresh(
    first_log: EvalLog, tmp_path: Path, retry_with_source: bool
) -> None:
    config = _source(first_log.location, sample_id=1, checkpoint_id=3)
    sourced = eval(counting(fail_at=2), log_dir=str(tmp_path), checkpoint=config)[0]
    assert sourced.status == "error"
    invalidated = invalidate_samples(sourced, "all", ProvenanceData(author="test"))

    retried = eval_retry(
        invalidated,
        log_dir=str(tmp_path),
        checkpoint=config if retry_with_source else None,
    )[0]
    # the first retry deleted the payload; a retry of its log, without the
    # source, must still find the sample sourced
    retried_again = eval_retry(retried, log_dir=str(tmp_path))[0]

    for log in (retried, retried_again):
        sample = _only_sample(log)
        assert sample.error is not None
        assert "no committed checkpoint to restore" in sample.error.message
        assert not [e for e in sample.events if isinstance(e, ModelEvent)]
