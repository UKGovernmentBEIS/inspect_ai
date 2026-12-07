"""How a branch of an eval is resolved into a task run.

These tests resolve the task without running it. ``test_branch_e2e.py``
covers a branch end to end, and ``test_resume_copy.py`` its checkpoint copy.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import JsonValue

from inspect_ai import Task
from inspect_ai._cli.eval import checkpoint_tool_calls
from inspect_ai._eval.eval import (
    _branch_sample_id,
    branch_checkpoints_dir,
    eval_branch_async,
)
from inspect_ai._eval.loader import resolve_previous_task
from inspect_ai._eval.task import PreviousTask
from inspect_ai._eval.task.resolved import ResolvedTask
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.agent._channel import UserMessage, agent_channel
from inspect_ai.dataset import Sample
from inspect_ai.event import Event, InfoEvent, ToolEvent
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.log import (
    EvalBranch,
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalSpec,
    EvalStats,
)
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import Model, ModelUsage, get_model
from inspect_ai.util import CheckpointConfig
from inspect_ai.util._checkpoint._layout.schemas import Checkpoint, SnapshotDetails

MODEL = "openrouter/anthropic/claude-sonnet-5"
OTHER_MODEL = "openrouter/deepseek/deepseek-v3.2"
USAGE = {MODEL: ModelUsage(input_tokens=7, output_tokens=3, total_tokens=10)}
BRANCH = EvalBranch(
    log="parent.eval",
    eval_id="parent-eval-id",
    sample_id="s1",
    epoch=1,
    checkpoint_id=2,
)


@pytest.fixture(autouse=True)
def _model_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The models are only constructed, never called.

    They are not memoized either: a cached model would keep this placeholder
    key for later tests in the same process.
    """
    monkeypatch.setenv("OPENROUTER_API_KEY", "not-a-key")


def _parent_log(tmp_path: Path, branch: EvalBranch | None = None) -> EvalLog:
    return EvalLog(
        location=str(tmp_path / "parent.eval"),
        eval=EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="task",
            model=MODEL,
            dataset=EvalDataset(),
            config=EvalConfig(),
            branch=branch,
        ),
        stats=EvalStats(model_usage=USAGE),
    )


def _resolve(
    log: EvalLog,
    *,
    task: Task | None = None,
    branch: EvalBranch | None = None,
    model: Model | None = None,
) -> ResolvedTask:
    task = task or Task(dataset=[Sample(id="s1", input="input")])
    return resolve_previous_task(
        task,
        {},
        get_model(MODEL, memoize=False),
        None,
        PreviousTask(
            id="task-id",
            task=task,
            task_args={},
            model=model,
            model_roles=None,
            sandbox=None,
            log=log,
            log_info=None,
            branch=branch,
        ),
        0,
        CheckpointConfig(),
    )


async def test_branch_is_a_new_run_of_the_branched_sample(tmp_path: Path) -> None:
    """It reuses no sample and carries no usage of the eval it was branched from."""
    log = _parent_log(tmp_path)

    resolved = _resolve(log, branch=BRANCH)
    source = resolved.sample_source

    assert resolved.branch == BRANCH
    assert resolved.initial_model_usage is None
    assert resolved.initial_role_usage is None
    assert source is not None
    assert source.branch == BRANCH
    assert source.seed is None
    assert await source.lookup("s1", 1) is None
    assert source.prior_checkpoints_dir == str(tmp_path / "parent.checkpoints")


def test_retry_carries_the_usage_of_the_eval_it_retries(tmp_path: Path) -> None:
    resolved = _resolve(_parent_log(tmp_path))

    assert resolved.branch is None
    assert resolved.initial_model_usage == USAGE
    assert resolved.sample_source is not None
    assert resolved.sample_source.branch is None


def test_retry_of_a_branch_is_still_a_branch(tmp_path: Path) -> None:
    """The retry's log keeps the pointer, and the retry starts no new branch."""
    resolved = _resolve(_parent_log(tmp_path, branch=BRANCH))

    assert resolved.branch == BRANCH
    assert resolved.sample_source is not None
    assert resolved.sample_source.branch is None


def test_branch_of_a_task_that_disables_checkpointing_is_refused(
    tmp_path: Path,
) -> None:
    task = Task(dataset=[Sample(id="s1", input="input")], checkpoint=False)

    with pytest.raises(PrerequisiteError, match="disables checkpointing"):
        _resolve(_parent_log(tmp_path), task=task, branch=BRANCH)


def test_branch_model_outranks_the_task_model(tmp_path: Path) -> None:
    task = Task(
        dataset=[Sample(id="s1", input="input")],
        model=get_model(MODEL, memoize=False),
    )
    other = get_model(OTHER_MODEL, memoize=False)

    resolved = _resolve(_parent_log(tmp_path), task=task, branch=BRANCH, model=other)

    assert resolved.model is other


def test_checkpoint_tool_calls_lists_the_calls_each_checkpoint_followed() -> None:
    def checkpoint(checkpoint_id: int) -> CheckpointEvent:
        return CheckpointEvent.from_details(
            Checkpoint(
                checkpoint_id=checkpoint_id,
                trigger="turn",
                turn=checkpoint_id,
                created_at=datetime.now(timezone.utc),
                duration_ms=1,
                size_bytes=1,
                host=SnapshotDetails(snapshot_id="s", size_bytes=1, duration_ms=1),
            )
        )

    def call(function: str, **arguments: JsonValue) -> ToolEvent:
        return ToolEvent(id=function, function=function, arguments=dict(arguments))

    events: list[Event] = [
        call("bash", cmd="cat   README.md\nls"),
        checkpoint(1),
        call("bash", cmd="x" * 100),
        call("submit"),
        checkpoint(2),
        checkpoint(3),
    ]

    calls = checkpoint_tool_calls(events)

    assert calls[1] == ["bash: cat README.md ls"]
    assert calls[2][0] == "bash: " + "x" * 69 + "…"
    assert calls[2][1] == "submit"
    assert calls[3] == []


@pytest.mark.parametrize(
    ("shuffled", "logged_samples"),
    [
        pytest.param(True, 2, id="shuffled"),
        pytest.param(False, 3, id="resized"),
    ],
)
def test_branch_refuses_position_numbered_samples_that_moved(
    tmp_path: Path, shuffled: bool, logged_samples: int
) -> None:
    """Without ids, a sample's id is its position, which a shuffle or resize moves."""
    task = Task(dataset=[Sample(input="a"), Sample(input="b")])
    if shuffled:
        task.dataset.shuffle(seed=1)
    log = _parent_log(tmp_path)
    log.eval.dataset = EvalDataset(samples=logged_samples)

    with pytest.raises(PrerequisiteError, match="numbers its samples by position"):
        _resolve(log, task=task, branch=BRANCH)


def test_branch_allows_position_numbered_samples_that_did_not_move(
    tmp_path: Path,
) -> None:
    task = Task(dataset=[Sample(input="a"), Sample(input="b")])
    log = _parent_log(tmp_path)
    log.eval.dataset = EvalDataset(samples=2)

    assert _resolve(log, task=task, branch=BRANCH).branch == BRANCH


def test_retry_of_a_branch_without_checkpoints_is_refused(tmp_path: Path) -> None:
    """Otherwise the retry would run the sample from the start, labelled a branch."""
    task = Task(dataset=[Sample(id="s1", input="input")], checkpoint=False)

    with pytest.raises(PrerequisiteError, match="is a branch"):
        _resolve(_parent_log(tmp_path, branch=BRANCH), task=task)


def test_branch_sample_id_is_the_dataset_id() -> None:
    task = Task(dataset=[Sample(id=5, input="a"), Sample(id="web-1", input="b")])

    assert _branch_sample_id(task, "5") == 5
    assert _branch_sample_id(task, "web-1") == "web-1"
    with pytest.raises(PrerequisiteError, match="selects 2 samples"):
        _branch_sample_id(task, "*")
    with pytest.raises(PrerequisiteError, match="selects 0 samples"):
        _branch_sample_id(task, "web-2")


def test_branch_checkpoints_dir_uses_the_task_checkpoint_location(
    tmp_path: Path,
) -> None:
    task = Task(
        checkpoint=CheckpointConfig(checkpoints_location=str(tmp_path / "ckpts"))
    )
    log = _parent_log(tmp_path)

    checkpoints_dir = branch_checkpoints_dir(log, task, CheckpointConfig())

    assert checkpoints_dir == str(tmp_path / "ckpts" / "parent.checkpoints")


async def test_eval_branch_async_checks_the_checkpoint_before_running(
    tmp_path: Path,
) -> None:
    """Callable on its own: the up-front check sets up its own file access."""
    task_file = tmp_path / "task.py"
    task_file.write_text(
        "from inspect_ai import Task, task\n"
        "from inspect_ai.dataset import Sample\n\n"
        "@task\n"
        "def parent():\n"
        "    return Task(dataset=[Sample(id='s1', input='input')])\n"
    )
    log = _parent_log(tmp_path)
    log.eval.task = "parent"
    log.eval.task_file = str(task_file)

    with pytest.raises(PrerequisiteError, match="can start from: none"):
        await eval_branch_async(
            log, sample_id="s1", checkpoint_id=1, log_dir=str(tmp_path / "logs")
        )


async def test_resume_message_is_posted_to_the_first_channel_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = ["Try another approach."]

    class FakeCheckpointer:
        def take_resume_message(self) -> str | None:
            return messages.pop() if messages else None

    class FakeSample:
        acp_transport = None
        checkpointer = FakeCheckpointer()

    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: FakeSample())
    init_transcript(Transcript())

    async with agent_channel() as first:
        posted = first._drain()
    async with agent_channel() as second:
        assert second._drain() == []

    [item] = posted
    assert isinstance(item, UserMessage)
    assert item.message.text == "Try another approach."
    assert item.message.source == "operator"
    assert [
        e.data
        for e in transcript().events
        if isinstance(e, InfoEvent) and e.source == "checkpoint"
    ] == [{"event": "resume_message_posted"}]
