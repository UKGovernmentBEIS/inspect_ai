"""End-to-end checkpoint resume test: interrupt an attempt, then retry — twice.

Drives a ``react()`` agent through tool-calling turns with
``TurnInterval(every=1)``, so a checkpoint fires at the start of each turn
after the first. The agent calls a ``crash`` tool that signals its own
process mid-run, parametrized over both ways a run really ends:

- ``SIGKILL`` — an *unanticipated* death (power loss / OOM / preemption)
  with no graceful unwind, no log finalize, and an orphaned sandbox
  container. Recovering from exactly that is the point of checkpointing.
- ``SIGINT`` — what Ctrl-C delivers. The opposite hazard: a lot of cleanup
  *does* run (sandbox teardown, log finalize, the sample logged with a
  cancellation error), any of which could plausibly leave the run
  unresumable.

Because a real ``SIGKILL`` can't kill the pytest process and let it continue,
each killed attempt runs in a **child process** (the harness in
``tests/checkpoint/resume_kill_harness.py``, run as a script); the
``crash`` tool kills that child. ``test_checkpoint_resume_rehydrated_event_layout``
kills a fresh attempt (after ck1/ck2 commit), resumes and kills again (after
ck3), then resumes a final time *in-process* to completion. It checks, via
the public ``.eval`` log: each resume's restored checkpoints appear as
``CheckpointEvent``s inside its own ``prior_run`` ("checkpoint restore N")
span; the wraps are sequentially numbered, span-balanced siblings; a new
checkpoint commits *during* the final resume (a ``CheckpointEvent`` outside
the wraps, continuing the numbering); and resume restored the prior
conversation (only the remaining turns run, not a replay from scratch).

``test_checkpoint_resume_rehydrated_event_layout`` is parametrized over
both sandbox snapshot strategies — the default ``restic-incremental``
and ``archive`` — so the full kill/resume cycle (capture, adopt,
restore, strategy pin round-trip) runs end-to-end against each.

The sandbox tests require Docker: the sandbox backup path runs Linux tooling
inside the sandbox (an injected restic binary, or tar + compressor for the
archive strategy), which only works with a Linux container
(``detect_sandbox_os`` rejects non-Linux hosts).
``test_resume_over_a_lowered_limit_is_scored_on_the_restored_state`` runs
in-process with no sandbox.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from pytest_mock import MockerFixture
from test_helpers.utils import flaky_retry, skip_if_no_anthropic, skip_if_no_docker

import inspect_ai.util._sandbox.docker.docker as docker_provider
from checkpoint.docker_projects import (
    PROJECTS_DIR_ENV,
    DockerProjects,
    checkpoint_docker_projects,
)
from checkpoint.hydrate_interrupt_harness import HOOK_NEVER_FIRED_EXIT_CODE
from checkpoint.resume_kill_harness import (
    B_CONTENT,
    B_SAMPLE_ID,
    CANCEL_FILE_ENV,
    LAYER1_CONTENT,
    LITERAL_ENV,
    RETENTION_ENV,
    SIBLING_CKPT_GLOB_ENV,
    SIGNAL_ENV,
    STRATEGY_ENV,
    SUBAGENT_ENV,
    SUBAGENT_SPAN,
    TARGET_ENV,
    TURN_LIMIT_ENV,
    TWO_SAMPLE_ENV,
    WRITE_CMD,
    generates,
    literal_reply,
    reset_generates,
)
from checkpoint.resume_kill_thinking_harness import (
    CRASH_FILE_ENV,
    committed_thinking_signatures,
)
from checkpoint.resume_tool_checkpoint_harness import ANSWER as TOOL_CHECKPOINT_ANSWER
from inspect_ai import Task, eval, eval_retry, task
from inspect_ai._util.file import local_path
from inspect_ai.agent import react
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
from inspect_ai.log import EvalSample, list_eval_logs, read_eval_log
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.scorer import CORRECT, includes
from inspect_ai.tool import Tool, ToolChoice, ToolInfo, tool
from inspect_ai.util import CheckpointConfig, TurnInterval
from inspect_ai.util._checkpoint._layout.eval_checkpoints_dir import (
    eval_checkpoints_dir,
)
from inspect_ai.util._checkpoint._layout.host_context import SAMPLE_RUNTIME
from inspect_ai.util._checkpoint._sandbox_restic.repo import _SANDBOX_RESTIC_DIR
from inspect_ai.util._checkpoint._snapshot import (
    STRATEGY_ARCHIVE,
    STRATEGY_RESTIC,
    snapshot_strategy_name,
)
from inspect_ai.util._sandbox.docker.util import ComposeProject


def assert_spans_balanced(events: list[Event]) -> None:
    """Assert the event stream's spans are well-formed (LIFO-nested).

    Treats ``span_begin``/``span_end`` as brackets: every end must close
    the innermost open span, and nothing may be left open at the end.
    Presence/membership assertions can't catch an *additive* structural
    corruption (extra unbalanced spans wrapped around otherwise-correct
    content) — this can.
    """
    stack: list[str] = []
    for e in events:
        if isinstance(e, SpanBeginEvent):
            stack.append(e.id)
        elif isinstance(e, SpanEndEvent):
            assert stack, f"span_end {e.id} with no open span"
            top = stack.pop()
            assert top == e.id, (
                f"span_end {e.id} closes out of order; innermost open span is {top}"
            )
    assert not stack, f"{len(stack)} unclosed span(s): {stack}"


def _latest_log(log_dir: str) -> str:
    """Location of the most recently written eval log.

    Filenames are timestamp-prefixed, so lexicographic max is newest.
    """
    logs = list_eval_logs(log_dir)
    assert logs, f"no eval logs under {log_dir}"
    return max(logs, key=lambda info: info.name).name


def _run_interrupted_attempt(
    log_dir: str,
    retry_from: str | None,
    tests_dir: Path,
    interrupt: str = "SIGKILL",
    harness_name: str = "resume_kill_harness.py",
) -> None:
    """Run an eval in a child process that signals itself mid-run.

    ``SIGKILL`` is an unanticipated death (no unwind, no log finalize);
    ``SIGINT`` is what Ctrl-C delivers (graceful cancel, finalized log,
    sandboxes torn down). Asserts the attempt ended the way the signal
    implies, so a mode that silently stopped taking effect can't pass.
    """
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            p for p in (str(tests_dir), os.environ.get("PYTHONPATH", "")) if p
        ),
        SIGNAL_ENV: interrupt,
    }
    harness = str(tests_dir / "checkpoint" / harness_name)
    proc = subprocess.run(
        [sys.executable, harness, log_dir, retry_from or ""],
        env=env,
        timeout=600,
    )
    if interrupt == "SIGKILL":
        assert proc.returncode == -signal.SIGKILL, (
            f"expected the child to die by SIGKILL (-{signal.SIGKILL}); "
            f"got returncode {proc.returncode}"
        )
    else:
        # The child's exit code is not a useful signal here: inspect absorbs
        # the interrupt rather than re-raising KeyboardInterrupt, so a
        # SIGINTed eval() exits 0 and a SIGINTed eval_retry() exits 1 on an
        # IndexError. What matters is that the run wound down gracefully —
        # a *finalized* log with status "cancelled" (a hard kill never
        # finalizes one).
        assert proc.returncode != -signal.SIGKILL, "child was hard-killed, not SIGINTed"
        status = read_eval_log(_latest_log(log_dir), header_only=True).status
        assert status == "cancelled", (
            f"expected the SIGINTed attempt to finalize a cancelled log; got '{status}'"
        )


@skip_if_no_docker
@pytest.mark.slow
def test_checkpoint_cleanup_preserves_peer_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cleanup after a killed child must leave a same-task peer alive."""
    tests_dir = Path(__file__).parent.parent
    peer_directory = tmp_path / "peer-projects"
    peer_directory.mkdir(exist_ok=True)
    peer = DockerProjects(peer_directory)
    try:
        with checkpoint_docker_projects(tmp_path) as owned:
            for name in ("owned", "peer"):
                cancel_file = tmp_path / f"{name}-cancels.txt"
                cancel_file.unlink(missing_ok=True)
                with monkeypatch.context() as env:
                    env.setenv(CANCEL_FILE_ENV, str(cancel_file))
                    env.setenv(TARGET_ENV, "1")
                    if name == "peer":
                        env.setenv(PROJECTS_DIR_ENV, str(peer_directory))
                    _run_interrupted_attempt(str(tmp_path / name), None, tests_dir)

            owned_ids = owned.container_ids()
            peer_ids = peer.container_ids()
            assert len(owned_ids) == len(peer_ids) == 1
            assert set(owned_ids).isdisjoint(peer_ids)
            owned.cleanup()
            assert owned.container_ids() == []
            assert peer.container_ids() == peer_ids
            subprocess.run(
                ["docker", "exec", peer_ids[0], "true"],
                capture_output=True,
                check=True,
                timeout=60,
            )
    finally:
        peer.cleanup()


def test_checkpoint_project_tracking_cleans_failed_startup(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """A failure during startup must not leave an unrecorded sandbox."""
    startup = mocker.patch.object(
        docker_provider, "project_startup", side_effect=RuntimeError("startup failed")
    )
    docker_run = mocker.patch(
        "checkpoint.docker_projects.subprocess.run",
        return_value=subprocess.CompletedProcess([], 0, stdout="owned-container\n"),
    )
    project = ComposeProject(
        name="inspect-resume_decod-i123456",
        config=None,
        sample_id="resume",
        epoch=1,
        env=None,
    )
    with pytest.raises(RuntimeError, match="startup failed"):
        with checkpoint_docker_projects(tmp_path):
            getattr(docker_provider, "project_startup")(project)

    startup.assert_called_once_with(project)
    assert docker_run.call_args_list[0].args[0] == [
        "docker",
        "ps",
        "-aq",
        "--filter",
        f"label=com.docker.compose.project={project.name}",
    ]
    assert docker_run.call_args_list[1].args[0] == [
        "docker",
        "rm",
        "-f",
        "owned-container",
    ]


def test_checkpoint_project_query_failure_is_not_an_empty_sandbox(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """Docker query failures must not satisfy the SIGINT no-leak assertion."""
    (tmp_path / "inspect-resume_decod-i123456").touch()
    mocker.patch(
        "checkpoint.docker_projects.subprocess.run",
        side_effect=subprocess.CalledProcessError(1, ["docker", "ps"]),
    )
    with pytest.raises(subprocess.CalledProcessError):
        DockerProjects(tmp_path).container_ids()


def _assert_snapshot_dir_hidden(container_id: str, strategy: str) -> None:
    """The in-sandbox snapshot work area is inside ``.cache`` and root-only.

    Probes the live sandbox container of a killed attempt (checkpoints
    committed → the strategy's in-sandbox area exists). Both strategies
    share the same root-only dir (restic's home doubles as the archive
    strategy's staging parent):

    - the path sits under ``/root/.cache/`` — inside the always-on backup
      exclude (``**/.cache``, so the area never backs itself up) and under
      a parent whose dirent is invisible to non-root;
    - the dir is mode 0700 owned by root, and a non-root uid cannot list
      it;
    - restic: the injected repo is present. archive: no restic repo was
      ever injected, and the tar staging area was cleaned up after the
      last capture.
    """
    assert _SANDBOX_RESTIC_DIR.startswith("/root/.cache/")

    stat = subprocess.run(
        ["docker", "exec", container_id, "stat", "-c", "%a %u", _SANDBOX_RESTIC_DIR],
        capture_output=True,
        text=True,
    )
    assert stat.returncode == 0, f"snapshot dir missing in sandbox: {stat.stderr}"
    assert stat.stdout.split() == ["700", "0"]

    def _dir_exists(path: str) -> bool:
        return (
            subprocess.run(
                ["docker", "exec", container_id, "test", "-d", path],
                capture_output=True,
            ).returncode
            == 0
        )

    if strategy == "restic":
        assert _dir_exists(f"{_SANDBOX_RESTIC_DIR}/repo"), (
            "restic repo missing in sandbox"
        )
    else:
        assert not _dir_exists(f"{_SANDBOX_RESTIC_DIR}/repo"), (
            "restic repo injected despite the archive strategy"
        )
        assert not _dir_exists(f"{_SANDBOX_RESTIC_DIR}/snapshot-staging"), (
            "archive staging area not cleaned up after capture"
        )

    denied = subprocess.run(
        [
            "docker",
            "exec",
            "-u",
            "65534:65534",
            container_id,
            "ls",
            _SANDBOX_RESTIC_DIR,
        ],
        capture_output=True,
        text=True,
    )
    assert denied.returncode != 0, (
        f"snapshot dir is listable by a non-root user: {denied.stdout}"
    )


class _SpentBudget(NamedTuple):
    turns: int
    tokens: int


def _spent_budget(log_location: str) -> _SpentBudget:
    """Peak turn/token usage across the limit snapshots a run committed."""
    turns = 0
    tokens = 0
    root = Path(local_path(eval_checkpoints_dir(log_location, None)))
    for path in root.rglob(SAMPLE_RUNTIME):
        try:
            snapshot: dict[str, Any] = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        turns = max(turns, int(snapshot.get("turns") or 0))
        usage: dict[str, Any] = snapshot.get("token_usage") or {}
        tokens = max(tokens, int(usage.get("total_tokens") or 0))
    return _SpentBudget(turns=turns, tokens=tokens)


def _thinking_signatures(log_location: str) -> set[str]:
    """Anthropic thinking-block signatures dumped under a run's checkpoints dir.

    Reads every ``context/assistant_internal.json`` under the checkpoints dir
    derived from ``log_location`` (a run writes its checkpoints to a dir keyed
    off its *own* log basename, so this isolates one run's dumps from another's).
    """
    return committed_thinking_signatures(eval_checkpoints_dir(log_location, None))


@skip_if_no_anthropic
@skip_if_no_docker
@pytest.mark.slow
@flaky_retry(max_retries=2)
def test_checkpoint_resume_restores_assistant_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real Anthropic model's thinking blocks survive a hard-kill + resume.

    With extended thinking on, the provider records thinking blocks (keyed by
    signature) in its per-sample assistant-internal state. This drives one
    tool turn — so a checkpoint with a recorded block commits — then
    ``SIGKILL``s the eval, and resumes.

    Two artifact assertions (resume *succeeding* can't catch a regression: the
    request builder reconstructs a thinking block from the message's own
    ``ContentReasoning`` on a cache miss, so a broken restore degrades fidelity
    rather than erroring):

    1. the killed attempt dumped real thinking-block signatures into its
       checkpoint host context (real-provider serialization works); and
    2. those signatures reappear in the *resume's* own checkpoint dump —
       replaying history never re-records them, so they're present only if
       restore put them back into the live assistant-internal state.
    """
    crash_file = tmp_path / "crashed.txt"
    monkeypatch.setenv(CRASH_FILE_ENV, str(crash_file))

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    # flaky-retry re-runs this body in-process reusing `tmp_path`. Both the
    # crash marker and the log dir are stateful on disk: a stale crash marker
    # would skip the kill, and stale checkpoints would trip the `crash` tool's
    # "thinking checkpoint committed" gate before this run commits its own.
    # Reset both so every attempt starts clean.
    crash_file.unlink(missing_ok=True)
    shutil.rmtree(log_dir, ignore_errors=True)

    with checkpoint_docker_projects(tmp_path):
        _run_interrupted_attempt(
            log_dir, None, tests_dir, harness_name="resume_kill_thinking_harness.py"
        )
        killed_log = _latest_log(log_dir)
        prekill_sigs = _thinking_signatures(killed_log)
        assert prekill_sigs, (
            "no Anthropic thinking-block signatures were checkpointed before "
            "the kill — the model may not have thought + called a tool before "
            "the first checkpoint fired"
        )

        resume = eval_retry(
            read_eval_log(killed_log), log_dir=log_dir, display="plain"
        )[0]

    assert resume.status == "success"
    assert resume.samples is not None and len(resume.samples) == 1
    assert resume.samples[0].error is None

    postresume_sigs = _thinking_signatures(resume.location)
    assert prekill_sigs <= postresume_sigs, (
        "pre-kill thinking-block signatures are missing from the resume's own "
        "checkpoint dump — assistant-internal state was not restored on resume"
    )


@skip_if_no_docker
@pytest.mark.slow
def test_checkpoint_resume_carries_budget_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resumed sample keeps the budget it already spent.

    Turn count is the readable one: the killed attempt spends at least two
    turns, the resume spends two more, and the logged count has to include
    both. Limit counters live in per-sample objects the runner rebuilds on
    every attempt, so without the restore the resume reports only its own
    turns and the sample gets a second full budget.
    """
    cancel_file = tmp_path / "cancels.txt"
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    monkeypatch.setenv(TARGET_ENV, "1")
    # generous: this asserts the counter carries, not that it halts anything
    monkeypatch.setenv(TURN_LIMIT_ENV, "50")
    cancel_file.unlink(missing_ok=True)

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    with checkpoint_docker_projects(tmp_path):
        _run_interrupted_attempt(log_dir, None, tests_dir)

        killed_log = _latest_log(log_dir)
        spent = _spent_budget(killed_log)
        assert spent.turns >= 2 and spent.tokens > 0, (
            f"the killed attempt committed no usable limit snapshot: {spent}"
        )

        reset_generates()
        resume = eval_retry(read_eval_log(killed_log), log_dir=log_dir)[0]

    assert resume.status == "success"
    assert resume.samples is not None and len(resume.samples) == 1
    sample = resume.samples[0]
    assert sample.error is None

    # The resume runs two turns (bash + submit) — no more than the killed
    # attempt had already spent — so a reset counter cannot reach past it.
    assert sample.turn_count is not None
    assert sample.turn_count > spent.turns

    resumed_tokens = sum(usage.total_tokens for usage in sample.model_usage.values())
    assert resumed_tokens > spent.tokens


@skip_if_no_docker
@pytest.mark.slow
def test_checkpoint_resume_keeps_literal_reference_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text that names one of the sample's attachments reads back as written after a resume.

    The remember turn's assistant text and tool result name the attachment
    turn 0's bash command is pooled in. The killed attempt checkpoints that
    turn, and the resumed sample takes it from the checkpoint.
    """
    cancel_file = tmp_path / "cancels.txt"
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    monkeypatch.setenv(TARGET_ENV, "1")
    monkeypatch.setenv(LITERAL_ENV, "1")
    cancel_file.unlink(missing_ok=True)
    literal = literal_reply()
    assert literal is not None

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    with checkpoint_docker_projects(tmp_path):
        _run_interrupted_attempt(log_dir, None, tests_dir)
        killed_log = _latest_log(log_dir)
        reset_generates()
        resume = eval_retry(read_eval_log(killed_log), log_dir=log_dir)[0]

    assert resume.status == "success"
    assert resume.location
    stored = read_eval_log(resume.location)
    assert stored.samples is not None
    assert stored.samples[0].attachments[literal.removeprefix("attachment://")] == (
        WRITE_CMD
    )
    for resolve in (True, "core"):
        log = read_eval_log(resume.location, resolve_attachments=resolve)
        assert log.samples is not None
        [sample] = log.samples
        assert any(
            isinstance(event, SpanBeginEvent) and event.type == "prior_run"
            for event in sample.events
        )

        remember_calls = [
            message
            for message in sample.messages
            if isinstance(message, ChatMessageAssistant)
            and message.tool_calls
            and message.tool_calls[0].function == "remember"
        ]
        assert [message.text for message in remember_calls] == [literal]
        remember_results = [
            message
            for message in sample.messages
            if isinstance(message, ChatMessageTool) and message.function == "remember"
        ]
        assert [message.text for message in remember_results] == [literal]
        tool_events = [event for event in sample.events if isinstance(event, ToolEvent)]
        assert [
            event.result for event in tool_events if event.function == "remember"
        ] == [literal]
        # the restored model event of the remember turn
        [remember_turn] = [
            event
            for event in sample.events
            if isinstance(event, ModelEvent)
            and event.output.message.tool_calls
            and event.output.message.tool_calls[0].function == "remember"
        ]
        assert remember_turn.output.message.text == literal
        if resolve is True:
            assert remember_turn.call is not None
            assert remember_turn.call.response == {"content": literal}
        # the genuine reference to the pooled command still resolves
        assert tool_events[0].function == "bash"
        assert tool_events[0].arguments == {"command": WRITE_CMD}

        later_model_events = [
            event
            for event in sample.events
            if isinstance(event, ModelEvent)
            and any(
                isinstance(message, ChatMessageTool) and message.function == "remember"
                for message in event.input
            )
        ]
        assert later_model_events
        for event in later_model_events:
            [result] = [
                message
                for message in event.input
                if isinstance(message, ChatMessageTool)
                and message.function == "remember"
            ]
            assert result.text == literal
            if resolve is True:
                assert event.call is not None
                request = json.dumps(event.call.request)
                assert json.dumps(literal) in request


@skip_if_no_docker
@pytest.mark.slow
@pytest.mark.parametrize("strategy", ["restic", "archive"])
@pytest.mark.parametrize("interrupt", ["SIGKILL", "SIGINT"])
def test_checkpoint_resume_rehydrated_event_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strategy: str, interrupt: str
) -> None:
    """Resume works whether the eval was hard-killed or Ctrl-C'd.

    Ctrl-C (SIGINT) runs a lot of graceful cleanup a hard kill skips —
    sandbox teardown, log finalize, a sample logged with a cancellation
    error — so it reaches checkpoint resume down a different path than
    the SIGKILL case, and gets the same result.
    """
    # Crash count (host file) + target + snapshot strategy are inherited by
    # the child processes. Only the fresh attempt reads the strategy; resumes
    # reconstruct it from the log's recorded task args (pin-checked).
    cancel_file = tmp_path / "cancels.txt"
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    monkeypatch.setenv(TARGET_ENV, "2")
    monkeypatch.setenv(STRATEGY_ENV, strategy)
    # The crash count is stateful on disk. Under flaky-retry (this test is
    # `_needs_flaky_retry` via `skip_if_no_docker`) the body re-runs with the
    # same `tmp_path`, so reset it — otherwise a retry would inherit a
    # count >= target, no attempt would crash, and the retry would
    # spuriously fail.
    cancel_file.unlink(missing_ok=True)

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    with checkpoint_docker_projects(tmp_path) as projects:
        # --- attempt #0: fresh eval, interrupted at turn 2 (after ck1/ck2) --
        _run_interrupted_attempt(log_dir, None, tests_dir, interrupt)

        assert list(projects.directory.iterdir()), "child recorded no sandbox projects"
        leaked = projects.container_ids()
        if interrupt == "SIGKILL":
            # The hard kill leaves the attempt's sandbox container running —
            # probe it for the snapshot dir's location and permissions.
            assert leaked, "expected the killed attempt to leak its sandbox container"
            _assert_snapshot_dir_hidden(leaked[0], strategy)
        else:
            assert not leaked, f"Ctrl-C should tear down the sandbox; leaked {leaked}"

        # --- attempt #1: resume, work one turn (ck3), interrupt at turn 3 ---
        _run_interrupted_attempt(log_dir, _latest_log(log_dir), tests_dir, interrupt)

        # --- final resume: runs in this process, to completion --------------
        reset_generates()
        resume = eval_retry(read_eval_log(_latest_log(log_dir)), log_dir=log_dir)[0]

    assert resume.status == "success"
    assert resume.samples is not None and len(resume.samples) == 1
    sample = resume.samples[0]
    assert sample.error is None

    # the final resume restored the full prior conversation, so only the
    # remaining turns ran (one bash + submit = 2 generates; a fresh re-run
    # would have redone the earlier turns as well).
    assert generates() == 2

    # the restored + completed run scored correct
    assert sample.scores is not None
    assert sample.scores["includes"].value == CORRECT
    assert LAYER1_CONTENT in sample.output.completion

    # --- examine the completed .eval: restore spans + checkpoint events ----
    completed = read_eval_log(resume.location)
    assert completed.samples is not None
    events = completed.samples[0].events

    # the rehydrated wraps must be self-contained, balanced subtrees — not
    # closed while restored structural spans are still open (the regression)
    assert_spans_balanced(events)

    # each resume contributed one "checkpoint restore" (prior_run) wrap,
    # sequentially numbered
    restore_spans = [
        e for e in events if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
    ]
    assert [s.name for s in restore_spans] == [
        "checkpoint restore 1",
        "checkpoint restore 2",
    ]

    # index range each wrap spans (begin..matching end)
    def _span_range(span_id: str) -> tuple[int, int]:
        begin_idx = next(
            i
            for i, e in enumerate(events)
            if isinstance(e, SpanBeginEvent) and e.id == span_id
        )
        end_idx = next(
            i
            for i, e in enumerate(events)
            if isinstance(e, SpanEndEvent) and e.id == span_id
        )
        return begin_idx, end_idx

    wrap_ranges = [_span_range(s.id) for s in restore_spans]

    def _in_wrap(i: int) -> bool:
        return any(begin < i < end for begin, end in wrap_ranges)

    # every checkpoint that fired before a kill is rehydrated inside a wrap:
    # ckpt-1/ckpt-2 (initial attempt) and ckpt-3 (first resume).
    restored_checkpoint_ids = {
        e.checkpoint_id
        for i, e in enumerate(events)
        if isinstance(e, CheckpointEvent) and _in_wrap(i)
    }
    assert restored_checkpoint_ids == {1, 2, 3}

    # the prior tool activity was rehydrated inside the wraps too
    restored_tools = {
        e.function
        for i, e in enumerate(events)
        if isinstance(e, ToolEvent) and _in_wrap(i)
    }
    assert {"bash", "remember"} <= restored_tools

    # the checkpoints committed *during* the final resume are live — outside
    # any wrap — and continue the numbering past the restored ones: ckpt-4 is
    # the post-resume turn fire, ckpt-5 is the `agent_complete` finalize fired
    # when the agent loop exits cleanly (the scoring-phase resume marker).
    new_checkpoints = {
        (e.checkpoint_id, e.trigger)
        for i, e in enumerate(events)
        if isinstance(e, CheckpointEvent) and not _in_wrap(i)
    }
    assert new_checkpoints == {(4, "turn"), (5, "agent_complete")}

    # The live post-resume bash turns (outside any wrap) cat the turn-0 file —
    # their output proves the sandbox *filesystem* was actually restored
    # across both kills (resume merely succeeding can't: the submit answer
    # comes from the model script, not from the sandbox).
    live_bash = [
        e
        for i, e in enumerate(events)
        if isinstance(e, ToolEvent) and e.function == "bash" and not _in_wrap(i)
    ]
    assert live_bash and live_bash[-1].error is None
    assert LAYER1_CONTENT in str(live_bash[-1].result)

    # Every committed snapshot's details name the strategy that wrote them.
    details_by_id = {
        e.checkpoint_id: e.sandboxes["default"]
        for e in events
        if isinstance(e, CheckpointEvent) and "default" in e.sandboxes
    }
    assert {1, 2, 3, 4} <= set(details_by_id)
    expected_strategy = STRATEGY_ARCHIVE if strategy == "archive" else STRATEGY_RESTIC
    assert all(
        snapshot_strategy_name(d) == expected_strategy for d in details_by_id.values()
    )

    if strategy == "archive":
        # A complete tar per checkpoint: no parent to diff against, so no
        # per-snapshot file listing is recorded.
        assert all(
            d.files is None and d.additional_files is None
            for d in details_by_id.values()
        )
    else:
        # File listing (restic) records each sandbox snapshot's added/changed
        # files (diff vs parent), not the whole tree.
        #
        # ckpt-1 is the first sandbox snapshot (no parent) → full listing,
        # which includes the turn-0 write but NOT the XDG cache dir
        # (auto-home excludes $HOME/.cache).
        ckpt1_files = details_by_id[1].files
        assert ckpt1_files is not None
        assert any(p.endswith("workspace/decoded/layer1.txt") for p in ckpt1_files)
        assert not any("/.cache/" in p for p in ckpt1_files)

        # ckpt-3 diffs against its parent (ckpt-2): it lists the post-resume
        # write but NOT the unchanged turn-0 file — proving it's a delta, not
        # the tree.
        ckpt3_details = details_by_id[3]
        assert ckpt3_details.files is not None
        assert any(p.endswith("workspace/resumed.txt") for p in ckpt3_details.files)
        assert not any(
            p.endswith("workspace/decoded/layer1.txt") for p in ckpt3_details.files
        )
        assert ckpt3_details.additional_files is None


@skip_if_no_docker
@pytest.mark.slow
def test_checkpoint_resume_keeps_layout_with_span_open_across_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restore nests by span id when a subagent span stays open across fires.

    The killed attempt opens sub-1 before ckpt-2 fires and closes it after,
    then opens sub-2, which is still open when ckpt-4 (the latest) fires and
    the process is killed. In the resumed log, every restored checkpoint span
    and ``CheckpointEvent`` must be a direct child of "checkpoint restore 1"
    (not the transcript root, and not the still-open sub-2), and each
    subagent's events must stay in its own span.
    """
    cancel_file = tmp_path / "cancels.txt"
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    monkeypatch.setenv(TARGET_ENV, "1")
    monkeypatch.setenv(SUBAGENT_ENV, "1")
    # stateful on disk; reset for flaky-retry re-runs (see the layout test)
    cancel_file.unlink(missing_ok=True)

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    with checkpoint_docker_projects(tmp_path):
        _run_interrupted_attempt(log_dir, None, tests_dir)
        resume = eval_retry(read_eval_log(_latest_log(log_dir)), log_dir=log_dir)[0]

    assert resume.status == "success"
    completed = read_eval_log(resume.location)
    assert completed.samples is not None
    events = completed.samples[0].events

    # the premise: ckpt-2 fired while sub-1 was open, ckpt-4 while sub-2 was
    order = [
        e.data if isinstance(e, InfoEvent) else e.checkpoint_id
        for e in events
        if isinstance(e, InfoEvent | CheckpointEvent)
    ]
    assert order.index("sub-1-open") < order.index(2) < order.index("sub-1-close")
    assert order.index("sub-2-open") < order.index(4)

    spans = {e.id: e for e in events if isinstance(e, SpanBeginEvent)}
    [restore] = [s for s in spans.values() if s.type == "prior_run"]
    assert restore.name == "checkpoint restore 1"

    restored_spans = {
        s.name: s.parent_id
        for s in spans.values()
        if s.type == "checkpoint" and s.name in {f"checkpoint {n}" for n in range(1, 5)}
    }
    assert restored_spans == {f"checkpoint {n}": restore.id for n in range(1, 5)}
    restored_markers = {
        e.checkpoint_id: e.span_id
        for e in events
        if isinstance(e, CheckpointEvent) and e.checkpoint_id <= 4
    }
    assert restored_markers == {n: restore.id for n in range(1, 5)}

    def _ancestors(span_id: str | None) -> list[str]:
        chain: list[str] = []
        while span_id in spans:
            chain.append(span_id)
            span_id = spans[span_id].parent_id
        return chain

    subs = [s for s in spans.values() if s.name == SUBAGENT_SPAN]
    assert len(subs) == 2
    assert all(restore.id in _ancestors(s.id) for s in subs)
    sub_events = {
        e.data: e.span_id
        for e in events
        if isinstance(e, InfoEvent) and str(e.data).startswith("sub-")
    }
    assert sub_events == {
        "sub-1-open": subs[0].id,
        "sub-1-close": subs[0].id,
        "sub-2-open": subs[1].id,
    }


@skip_if_no_docker
@pytest.mark.slow
def test_checkpoint_retention_delete_after_cancel_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With retention="delete", a cancel keeps the checkpoints and the resume's success deletes its own.

    The Ctrl-C'd attempt's cancelled log leaves its checkpoints in place, the
    retry resumes from them, and the retry's success removes the checkpoints
    dir it wrote.
    """
    cancel_file = tmp_path / "cancels.txt"
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    monkeypatch.setenv(TARGET_ENV, "1")
    monkeypatch.setenv(RETENTION_ENV, "delete")
    cancel_file.unlink(missing_ok=True)

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    with checkpoint_docker_projects(tmp_path):
        # fresh eval, Ctrl-C'd at turn 2 (after ck1/ck2)
        _run_interrupted_attempt(log_dir, None, tests_dir, "SIGINT")
        cancelled = _latest_log(log_dir)
        cancelled_dir = Path(local_path(eval_checkpoints_dir(cancelled, None)))
        assert list(cancelled_dir.glob("*/ckpt-*.json")), (
            "the cancelled attempt's checkpoints were deleted"
        )

        reset_generates()
        resume = eval_retry(read_eval_log(cancelled), log_dir=log_dir)[0]

    assert resume.status == "success"
    assert resume.samples is not None and resume.samples[0].error is None
    # resumed from the checkpoints rather than re-running: one bash turn and
    # the submit
    assert generates() == 2
    resume_dir = Path(local_path(eval_checkpoints_dir(resume.location, None)))
    assert resume_dir != cancelled_dir
    assert not resume_dir.exists()


def _run_hydrate_interrupted_resume(
    log_dir: str, retry_from: str, tests_dir: Path, interrupt: str
) -> None:
    """Resume in a child process that signals itself mid-copy.

    The signal lands on the first sample-dir data copy of the startup pass
    (``copy_resume_payloads``), which runs before the destination
    log's first write — so the interrupted attempt leaves no log at
    all. ``SIGKILL`` dies on the spot; ``SIGINT`` unwinds gracefully
    (Ctrl-C semantics). The no-log outcome is asserted by the caller.
    """
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            p for p in (str(tests_dir), os.environ.get("PYTHONPATH", "")) if p
        ),
        SIGNAL_ENV: interrupt,
    }
    harness = str(tests_dir / "checkpoint" / "hydrate_interrupt_harness.py")
    proc = subprocess.run(
        [sys.executable, harness, log_dir, retry_from],
        env=env,
        timeout=600,
    )
    if interrupt == "SIGKILL":
        # also catches HOOK_NEVER_FIRED_EXIT_CODE: an un-fired hook means
        # the resume ran to completion and exited normally, not by signal
        assert proc.returncode == -signal.SIGKILL, (
            f"expected the child to die by SIGKILL (-{signal.SIGKILL}); "
            f"got returncode {proc.returncode}"
        )
    else:
        assert proc.returncode != HOOK_NEVER_FIRED_EXIT_CODE, (
            "the harness's hydration hook never fired — the data-copy seam it "
            "patches has moved; this run was an ordinary uninterrupted resume"
        )


@skip_if_no_docker
@pytest.mark.slow
@pytest.mark.parametrize("interrupt", ["SIGINT", "SIGKILL"])
def test_checkpoint_resume_survives_interrupted_hydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    """An interrupt *during a resume's own startup* doesn't lose the run.

    A resume copies the prior attempt's checkpoint payload into the new
    attempt's dir at retry startup, before the destination log's first
    write (see ``_resume_copy``). Interrupting that copy used to leave
    a dir that looked committed (checkpoint files present) with no
    restic data behind it — every later resume failed on the missing
    repo, and each retry copied the bad state forward (#4861). Now an
    interrupted copy means the attempt never writes a log: the next
    retry sources the newest log that exists, whose checkpoint dirs are
    complete by construction.

    Flow: SIGKILL a fresh attempt at turn 2 (ck1/ck2 committed) →
    resume and interrupt it inside the startup copy window (a real
    SIGINT or SIGKILL, parametrized: graceful unwind vs. instant
    death must land in the same no-log state) → resume again,
    in-process, to completion. Asserts the interrupted attempt left
    no log and that the final resume genuinely restored (restore
    span + only the remaining turns ran) rather than re-running from
    scratch.
    """
    cancel_file = tmp_path / "cancels.txt"
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    monkeypatch.setenv(TARGET_ENV, "1")
    # stateful on disk; reset for flaky-retry re-runs (see the layout test)
    cancel_file.unlink(missing_ok=True)

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    with checkpoint_docker_projects(tmp_path):
        # --- attempt #0: fresh eval, hard-killed at turn 2 (ck1/ck2) -----
        _run_interrupted_attempt(log_dir, None, tests_dir)
        source_log = _latest_log(log_dir)

        # --- attempt #1: resume, interrupted inside the startup copy window
        _run_hydrate_interrupted_resume(log_dir, source_log, tests_dir, interrupt)
        # the copy runs before the destination log's first write, so the
        # interrupted attempt must leave no log — its partial checkpoint
        # copies are unreachable orphans, and the source log stays newest
        assert _latest_log(log_dir) == source_log, (
            "the interrupted resume wrote a destination log — its existence "
            "would wrongly certify the (incomplete) checkpoint copy"
        )

        # --- final resume: from the source log, in-process, to completion
        reset_generates()
        resume = eval_retry(read_eval_log(source_log), log_dir=log_dir)[0]

    assert resume.status == "success"
    assert resume.samples is not None and len(resume.samples) == 1
    sample = resume.samples[0]
    assert sample.error is None

    # restored, not re-run: only the remaining turns ran (bash + submit)
    assert generates() == 2
    assert sample.scores is not None
    assert sample.scores["includes"].value == CORRECT

    completed = read_eval_log(resume.location)
    assert completed.samples is not None
    events = completed.samples[0].events
    assert_spans_balanced(events)
    restore_spans = [
        e for e in events if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
    ]
    assert [s.name for s in restore_spans] == ["checkpoint restore 1"]
    checkpoints = {
        (e.checkpoint_id, e.trigger) for e in events if isinstance(e, CheckpointEvent)
    }
    # ck1/ck2 restored from the source; ck3 (turn) + ck4 (agent_complete)
    # committed live during the final resume
    assert checkpoints == {(1, "turn"), (2, "turn"), (3, "turn"), (4, "agent_complete")}


@skip_if_no_docker
@pytest.mark.slow
def test_checkpoint_retry_preserves_queued_sample_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sample still queued when a retry dies keeps its checkpoints (#4870).

    Two samples, two kills. Attempt #0 runs both concurrently: sample B
    checkpoints steadily and never crashes; sample A crashes the process
    once B has a committed checkpoint. Attempt #1 retries with
    ``max_samples=1``: A resumes first and crashes again — B is still
    queued, having run *nothing* in attempt #1. Before the startup
    copy existed, attempt #1 left no trace of B (per-sample copying only
    happened when a sample started), so the final retry — which resolves
    attempt #1's dirs — silently re-ran B from scratch. Now the copy runs
    at retry startup for every incomplete sample, so B's payload is in
    attempt #1's dir despite B never starting.

    Asserts the on-disk property directly (B's payload present in the
    dead attempt's dir) and the behavior: the final in-process retry
    *restores* B (its transcript carries a "checkpoint restore" span)
    rather than re-running it.
    """
    cancel_file = tmp_path / "cancels.txt"
    log_dir = str(tmp_path / "logs")
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    monkeypatch.setenv(TARGET_ENV, "2")
    monkeypatch.setenv(TWO_SAMPLE_ENV, "1")
    monkeypatch.setenv(
        SIBLING_CKPT_GLOB_ENV,
        f"{log_dir}/*.checkpoints/{B_SAMPLE_ID}__1/ckpt-*.json",
    )
    # stateful on disk; reset for flaky-retry re-runs (see the layout test)
    cancel_file.unlink(missing_ok=True)
    shutil.rmtree(log_dir, ignore_errors=True)

    tests_dir = Path(__file__).parent.parent

    with checkpoint_docker_projects(tmp_path):
        # --- attempt #0: both samples in flight, killed once B checkpointed
        _run_interrupted_attempt(log_dir, None, tests_dir)
        first_log = _latest_log(log_dir)

        # --- attempt #1: A resumes and crashes; B queued, never started ---
        _run_interrupted_attempt(log_dir, first_log, tests_dir)
        second_log = _latest_log(log_dir)
        assert second_log != first_log, "the retry attempt wrote no log"
        # the premise: B was still queued when attempt #1 died, so its dir
        # there can only have come from the startup copy
        second = read_eval_log(second_log)
        assert not any(
            s.id == B_SAMPLE_ID and s.error is None for s in second.samples or []
        ), "sample B ran in the retry attempt; the test premise did not hold"

        # The #4870 property: the dead retry's checkpoints dir holds B's
        # payload — copied at startup — even though B never ran.
        b_dir = Path(local_path(eval_checkpoints_dir(second_log, None))) / (
            f"{B_SAMPLE_ID}__1"
        )
        assert list(b_dir.glob("ckpt-*.json")), (
            "the retry left no checkpoint payload for the queued sample — "
            "the startup copy regressed; a further retry would re-run "
            "the sample from scratch"
        )

        # --- final retry: in-process, to completion ----------------------
        resume = eval_retry(read_eval_log(second_log), log_dir=log_dir, max_samples=1)[
            0
        ]

    assert resume.status == "success"
    assert resume.samples is not None and len(resume.samples) == 2
    b_sample = next(s for s in resume.samples if s.id == B_SAMPLE_ID)
    assert b_sample.error is None
    assert b_sample.scores is not None
    assert b_sample.scores["includes"].value == CORRECT
    assert B_CONTENT in b_sample.output.completion

    # B was *restored*, not re-run: its transcript opens with a checkpoint
    # restore wrap containing its prior-attempt checkpoints
    assert_spans_balanced(b_sample.events)
    b_restores = [
        e
        for e in b_sample.events
        if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
    ]
    assert [s.name for s in b_restores] == ["checkpoint restore 1"], (
        "the queued sample did not resume from its checkpoints — its "
        "prior-attempt progress was silently discarded"
    )


@pytest.mark.slow
def test_checkpoint_resume_nests_checkpoints_fired_inside_a_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checkpoints fired from inside a tool are restored inside their wrap.

    A fire inside a tool ends ``checkpoint 1`` and begins ``checkpoint 2``
    while the tool span is still open, so the restored span events
    interleave. Both restored checkpoint spans must still have the
    ``prior_run`` wrap as parent, not the killed attempt's agent span
    (which is not in the resumed log).
    """
    cancel_file = tmp_path / "cancels.txt"
    monkeypatch.setenv(CANCEL_FILE_ENV, str(cancel_file))
    # stateful on disk; reset for flaky-retry re-runs (see the layout test)
    cancel_file.unlink(missing_ok=True)

    log_dir = str(tmp_path / "logs")
    tests_dir = Path(__file__).parent.parent

    # --- attempt #0: two in-tool checkpoints, then SIGKILL --------------
    _run_interrupted_attempt(
        log_dir, None, tests_dir, harness_name="resume_tool_checkpoint_harness.py"
    )

    # --- resume: in-process, to completion -------------------------------
    resume = eval_retry(read_eval_log(_latest_log(log_dir)), log_dir=log_dir)[0]

    assert resume.status == "success"
    assert resume.samples is not None and len(resume.samples) == 1
    sample = resume.samples[0]
    assert sample.error is None
    assert sample.scores is not None
    assert sample.scores["includes"].value == CORRECT
    assert TOOL_CHECKPOINT_ANSWER in sample.output.completion

    completed = read_eval_log(resume.location)
    assert completed.samples is not None
    events = completed.samples[0].events

    span_begins = [e for e in events if isinstance(e, SpanBeginEvent)]
    (wrap,) = [s for s in span_begins if s.type == "prior_run"]
    wrap_begin = events.index(wrap)
    wrap_end = next(
        i
        for i, e in enumerate(events)
        if isinstance(e, SpanEndEvent) and e.id == wrap.id
    )
    restored = events[wrap_begin + 1 : wrap_end]

    restored_checkpoints = [
        e for e in restored if isinstance(e, SpanBeginEvent) and e.type == "checkpoint"
    ]
    assert [(s.name, s.parent_id) for s in restored_checkpoints] == [
        ("checkpoint 1", wrap.id),
        ("checkpoint 2", wrap.id),
    ]
    assert {e.checkpoint_id for e in restored if isinstance(e, CheckpointEvent)} == {
        1,
        2,
    }

    # no span in the resumed log points at a parent the log doesn't hold
    span_ids = {s.id for s in span_begins}
    dangling = [
        (s.name, s.parent_id)
        for s in span_begins
        if s.parent_id is not None and s.parent_id not in span_ids
    ]
    assert not dangling, f"spans with a parent missing from the log: {dangling}"


@tool
def count_calls(fail_at: int) -> Tool:
    calls = 0

    async def execute() -> str:
        """Count one call."""
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise RuntimeError(f"count_calls failed on call {calls}")
        return "counted"

    return execute


def _always_counts(
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
) -> ModelOutput:
    return ModelOutput.for_tool_call("mockllm/model", "count_calls", {})


@task
def errors_on_the_fifth_turn() -> Task:
    """One tool call per turn under ``TurnInterval(every=1)``, so a checkpoint per turn."""
    return Task(
        dataset=[Sample(id=1, input="Count.", target="done")],
        solver=react(tools=[count_calls(fail_at=5)]),
        scorer=includes(),
        # on the task: eval_retry() rebuilds the task from this factory
        model=get_model("mockllm/model", custom_outputs=_always_counts),
        checkpoint=CheckpointConfig(trigger=TurnInterval(every=1)),
    )


def _count(sample: EvalSample, kind: type[Event]) -> int:
    return sum(isinstance(e, kind) for e in sample.events)


@pytest.mark.slow
def test_resume_over_a_lowered_limit_is_scored_on_the_restored_state(
    tmp_path: Path,
) -> None:
    first = eval(errors_on_the_fifth_turn(), log_dir=str(tmp_path / "first"))[0]
    assert first.status == "error"
    assert first.samples is not None and len(first.samples) == 1
    restored_turns = _count(first.samples[0], CheckpointEvent)
    assert restored_turns >= 3

    lowered = first.model_copy(deep=True)
    lowered.eval.config.token_limit = 1
    limited = eval_retry(lowered, log_dir=str(tmp_path / "limited"))[0]
    assert limited.samples is not None and len(limited.samples) == 1
    sample = limited.samples[0]

    assert sample.error is None, sample.error
    assert sample.limit is not None and sample.limit.type == "token"
    # this attempt made no model call and committed no checkpoint
    assert _count(sample, ModelEvent) == restored_turns
    assert _count(sample, CheckpointEvent) == restored_turns
    # the scorer saw the restored conversation
    assert sum(m.role == "assistant" for m in sample.messages) == restored_turns
    resumes = [
        e.data
        for e in sample.events
        if isinstance(e, InfoEvent)
        and e.source == "checkpoint"
        and isinstance(e.data, dict)
        and e.data.get("event") == "resume"
    ]
    assert [data["attempt"] for data in resumes] == ["resume_for_scoring"]
