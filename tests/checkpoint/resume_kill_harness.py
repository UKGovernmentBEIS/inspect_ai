"""Harness for the checkpoint resume-after-interrupt e2e test.

Lives alongside the e2e test in ``tests/checkpoint/`` and serves two roles:

1. **Importable** by the test — registering the ``@task`` / ``@modelapi`` so
   the final in-process resume works, and exposing shared constants.
2. **Runnable as a script** by the test for each interrupted attempt::

       python resume_kill_harness.py <log_dir> [<retry_from>]

Running the interrupted attempts in child processes is what lets the test
issue a *real* signal to an eval without taking down pytest. The ``crash``
tool ``os.kill``s its own (child) process with the signal named by
``SIGNAL_ENV``: ``SIGKILL`` for an unanticipated death (power loss / OOM /
preemption — no unwind, no log finalize), or ``SIGINT`` for what Ctrl-C
delivers.

Requires Docker (the sandbox backup path injects a Linux restic binary).
"""

from __future__ import annotations

import glob
import os
import signal
import sys
from pathlib import Path
from typing import Any, Literal

import anyio

from checkpoint.docker_projects import record_docker_projects
from checkpoint.transcript_store_cache import redirect_transcript_store_cache_dir
from inspect_ai import Task, eval, eval_retry, task
from inspect_ai._util.hash import content_key
from inspect_ai.agent import react
from inspect_ai.dataset import Sample
from inspect_ai.log import read_eval_log, transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
    modelapi,
)
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.scorer import includes
from inspect_ai.tool import Tool, ToolChoice, ToolInfo, bash, tool
from inspect_ai.util import (
    ArchiveSnapshots,
    CheckpointConfig,
    SandboxSnapshotConfig,
    TurnInterval,
    background,
    span,
    store,
)

LAYER1_CONTENT = "plain1"
STORE_KEY = "answer"
SCRIPTED_MODEL = "scripteddecode/model"

# Write under $HOME (not /workspace) so the default-user home-dir auto-backup
# captures it — the task declares no capture paths, exercising
# `resolve_sandbox_backup_paths` / `_resolve_home_and_cache`. Also drop a file
# under the XDG cache dir ($HOME/.cache) to prove auto-home mode excludes it,
# and a symlink inside $HOME, which the scoped restore must bring back as a
# symlink.
WRITE_CMD = (
    'mkdir -p "$HOME/workspace/decoded" "$HOME/.cache" && '
    f"printf '{LAYER1_CONTENT}' > \"$HOME/workspace/decoded/layer1.txt\" && "
    'ln -sfn decoded/layer1.txt "$HOME/workspace/layer1-link.txt" && '
    'printf cache > "$HOME/.cache/junk.txt"'
)
# Written on each post-resume turn so the new snapshot has a non-empty diff vs
# its parent — used to assert file listing records the *changed* file. Also
# cats the turn-0 file *through the symlink* so the live post-resume
# ToolEvent's result proves the sandbox filesystem — symlink included — was
# actually restored (not just that resume succeeded).
RESUME_WRITE_CMD = (
    'printf resumed > "$HOME/workspace/resumed.txt" && '
    'test -L "$HOME/workspace/layer1-link.txt" && '
    'cat "$HOME/workspace/layer1-link.txt"'
)

# The crash count + target live in a host file named by an env var, not module
# state: each killed attempt is a fresh process, and the count must survive
# both the kill and the next process's startup. The file is read by the
# scripted model (to decide when to crash vs work vs submit) and bumped by the
# crash tool just before it kills the process.
CANCEL_FILE_ENV = "INSPECT_TEST_RESUME_CANCEL_FILE"
TARGET_ENV = "INSPECT_TEST_RESUME_TARGET_CANCELS"

# Sandbox snapshot strategy for the *fresh* attempt ("restic" | "archive").
# Only the fresh eval reads it: resumes reconstruct the task from the log's
# recorded task args, which is itself part of what the e2e test exercises
# (the strategy pin hard-errors if the strategy didn't round-trip).
STRATEGY_ENV = "INSPECT_TEST_RESUME_STRATEGY"


def snapshot_strategy() -> str:
    return os.environ.get(STRATEGY_ENV, "restic")


# Checkpoint retention for the *fresh* attempt ("retain" unless set to
# "delete"); resumes reconstruct it from the log's recorded task args.
RETENTION_ENV = "INSPECT_TEST_RESUME_RETENTION"


def checkpoint_retention() -> Literal["delete", "retain"]:
    return "delete" if os.environ.get(RETENTION_ENV) == "delete" else "retain"


# Which signal the `crash` tool sends itself: SIGKILL (unanticipated death, no
# unwind) or SIGINT (what Ctrl-C delivers — graceful cancel, log finalized,
# sandboxes torn down). Resume must work from either.
SIGNAL_ENV = "INSPECT_TEST_RESUME_SIGNAL"

# Two-sample mode (the queued-sample e2e): run `resume_two_sample_task`
# instead, with max_samples=2 on the fresh attempt and max_samples=1 on
# retries — so on a retry, sample B sits queued behind sample A's resume
# when A crashes.
TWO_SAMPLE_ENV = "INSPECT_TEST_RESUME_TWO_SAMPLE"

# When set, the `crash` tool waits for this glob to match before killing
# the process — used by two-sample mode to guarantee sample B has a
# committed checkpoint (its ckpt file on the host) before sample A's
# crash takes the whole process down.
SIBLING_CKPT_GLOB_ENV = "INSPECT_TEST_RESUME_SIBLING_CKPT_GLOB"

# Sample B's identity in two-sample mode.
B_SAMPLE_ID = "resume2"
B_INPUT = "work steadily"
B_CONTENT = "plainB"
B_WRITE_CMD = (
    'mkdir -p "$HOME/workspace" && printf \'plainB\' > "$HOME/workspace/bfile.txt"'
)
# B submits at this tool-turn count: enough turns that B is still mid-run
# when A crashes attempt #0, few enough that the final resume stays quick.
B_SUBMIT_TURN = 4

# Subagent mode (the span-open-across-checkpoints e2e): run
# `resume_subagent_task` instead. Its sample opens a subagent span (in a
# background task, so it stays open while the agent loop fires checkpoints)
# that closes after the next fire, then opens a second one that is still open
# when the latest checkpoint fires and the process dies.
SUBAGENT_ENV = "INSPECT_TEST_RESUME_SUBAGENT"
SUBAGENT_INPUT = "run subagents"
SUBAGENT_SPAN = "sub"

# Sample turn budget, when the test sets one. The budget-carry e2e needs a live
# turn counter for the resume to carry; without a limit nothing counts turns.
TURN_LIMIT_ENV = "INSPECT_TEST_RESUME_TURN_LIMIT"

# Tokens the scripted model reports per generate, each direction.
GENERATE_TOKENS = 10

# When set to "1", the remember turn's assistant text and the remember tool's
# result are `literal_reply()`.
LITERAL_ENV = "INSPECT_TEST_RESUME_LITERAL"


def literal_reply() -> str | None:
    """Text that names the attachment turn 0's bash command is pooled in, when `LITERAL_ENV` is set."""
    if os.environ.get(LITERAL_ENV) != "1":
        return None
    return f"attachment://{content_key(WRITE_CMD)}"


def crash_signal() -> signal.Signals:
    return signal.Signals[os.environ.get(SIGNAL_ENV, "SIGKILL")]


def turn_limit() -> int | None:
    value = os.environ.get(TURN_LIMIT_ENV)
    return int(value) if value else None


def cancels_done() -> int:
    f = os.environ.get(CANCEL_FILE_ENV)
    return int(Path(f).read_text() or "0") if f and Path(f).exists() else 0


def bump_cancels() -> int:
    n = cancels_done() + 1
    f = os.environ.get(CANCEL_FILE_ENV)
    if f:
        Path(f).write_text(str(n))
    return n


def target_cancels() -> int:
    return int(os.environ.get(TARGET_ENV, "1"))


class _ResumeState:
    """In-process model-call counter.

    Meaningful only for the resume that runs in the test process; killed
    attempts run in their own process.
    """

    generates: int = 0


_resume_state = _ResumeState()


def generates() -> int:
    return _resume_state.generates


def reset_generates() -> None:
    _resume_state.generates = 0


@tool
def remember() -> Tool:
    async def execute(key: str, value: str) -> str:
        """Record a key/value note in the sample store.

        Args:
            key: short label for the note.
            value: the value to remember.

        Returns:
            Confirmation string.
        """
        store().set(key, value)
        literal = literal_reply()
        return literal if literal is not None else f"remembered: {key}"

    return execute


@tool
def crash() -> Tool:
    async def execute() -> str:
        """Signal the eval process to die (SIGKILL) or cancel (SIGINT)."""
        # Two-sample mode: hold the crash until the sibling sample has a
        # committed checkpoint on the host, so the kill deterministically
        # leaves a checkpointed-but-unfinished sibling behind.
        sibling_glob = os.environ.get(SIBLING_CKPT_GLOB_ENV)
        if sibling_glob:
            while not glob.glob(sibling_glob):
                await anyio.sleep(0.1)
        # Record the crash before signalling (flushed to disk), then signal our
        # own process. Running inside the child, this is the child's PID.
        bump_cancels()
        os.kill(os.getpid(), crash_signal())
        # SIGKILL never gets here; under SIGINT this is where the eval's
        # cancellation lands.
        await anyio.sleep_forever()
        return "crashed"

    return execute


class _Subagent:
    """The subagent span this process has open, if any, and how many opened."""

    count: int = 0
    close: anyio.Event | None = None
    closed: anyio.Event | None = None


_subagent = _Subagent()


@tool
def subagent() -> Tool:
    async def execute(action: str) -> str:
        """Open or close a subagent span that runs in the background.

        Args:
            action: "open" or "close".

        Returns:
            Confirmation string.
        """
        if action == "open":
            close, closed, opened = anyio.Event(), anyio.Event(), anyio.Event()
            _subagent.count += 1
            count = _subagent.count

            async def run() -> None:
                async with span(SUBAGENT_SPAN, type="agent"):
                    transcript().info(f"sub-{count}-open")
                    opened.set()
                    await close.wait()
                    transcript().info(f"sub-{count}-close")
                closed.set()

            background(run)
            await opened.wait()
            _subagent.close, _subagent.closed = close, closed
        else:
            assert _subagent.close and _subagent.closed
            _subagent.close.set()
            await _subagent.closed.wait()
        return action

    return execute


# eval_retry reconstructs the task by registry name and rebuilds the model by
# name from the log — so the task must be a registered @task and the scripted
# behavior must live in a registered model provider. The provider drives a
# linear script keyed off the number of completed tool turns in the restored
# conversation, plus the host-file crash count:
#
#   turn 0: bash (write a sandbox file)        -> ckpt-1 fires next turn
#   turn 1: remember (write the store)         -> ckpt-2 fires next turn
#   turn 2: crash (1st kill) ..................... SIGKILL, then resume
#           bash (write a new sandbox file)    -> ckpt-3 fires next turn
#   turn 3: crash (2nd kill) ..................... SIGKILL, then resume
#           bash (write a new sandbox file)    -> ckpt-4 fires next turn
#   turn 4: submit
#
# Each resume cycle does one work turn (so a fresh checkpoint commits) before
# crashing, until `target` crashes are reached; the final resume submits.


def _scripted_outputs(
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
) -> ModelOutput:
    _resume_state.generates += 1
    output = _scripted_tool_call(input)
    # MockLLM synthesizes usage only on its iterator path, not the callable one
    # this harness drives — so stamp a fixed amount, giving the budget-carry
    # e2e a token count to compare across the kill.
    output.usage = ModelUsage(
        input_tokens=GENERATE_TOKENS,
        output_tokens=GENERATE_TOKENS,
        total_tokens=2 * GENERATE_TOKENS,
    )
    return output


def _scripted_tool_call(input: list[ChatMessage]) -> ModelOutput:
    n = sum(1 for m in input if isinstance(m, ChatMessageTool))
    # Two-sample mode's sample B (recognized by its input text): never
    # crashes — it does steady work turns and submits, so it's the
    # checkpointed-but-unfinished sample the crashes leave behind.
    if any(m.role == "user" and B_INPUT in m.text for m in input):
        if n == 0:
            return ModelOutput.for_tool_call(
                SCRIPTED_MODEL, "bash", {"command": B_WRITE_CMD}
            )
        if n < B_SUBMIT_TURN:
            return ModelOutput.for_tool_call(
                SCRIPTED_MODEL, "bash", {"command": RESUME_WRITE_CMD}
            )
        return ModelOutput.for_tool_call(
            SCRIPTED_MODEL, "submit", {"answer": B_CONTENT}
        )
    if any(m.role == "user" and SUBAGENT_INPUT in m.text for m in input):
        return _subagent_tool_call(n)
    done = cancels_done()
    target = target_cancels()
    if n == 0:
        return ModelOutput.for_tool_call(SCRIPTED_MODEL, "bash", {"command": WRITE_CMD})
    if n == 1:
        return ModelOutput.for_tool_call(
            SCRIPTED_MODEL,
            "remember",
            {"key": STORE_KEY, "value": LAYER1_CONTENT},
            content=literal_reply(),
        )
    # The k-th crash (k = done) lands at turn `2 + done`; cycles that don't
    # crash do a work turn that writes a new sandbox file (non-empty diff vs
    # parent), then the final resume submits.
    if done < target and n == 2 + done:
        return ModelOutput.for_tool_call(SCRIPTED_MODEL, "crash", {})
    if n < 2 + target:
        return ModelOutput.for_tool_call(
            SCRIPTED_MODEL, "bash", {"command": RESUME_WRITE_CMD}
        )
    return ModelOutput.for_tool_call(
        SCRIPTED_MODEL, "submit", {"answer": LAYER1_CONTENT}
    )


def _subagent_tool_call(n: int) -> ModelOutput:
    """Subagent mode's script; ckpt-N fires at the start of turn N.

    turn 1 opens sub-1, so it is open when ckpt-2 fires; turn 2 closes it.
    turn 3 opens sub-2, still open when ckpt-4 fires; turn 4 kills the
    process (sub-2 never closes); the resume submits at turn 4.
    """
    if n == 0:
        return ModelOutput.for_tool_call(SCRIPTED_MODEL, "bash", {"command": WRITE_CMD})
    if n < 4:
        action = "close" if n == 2 else "open"
        return ModelOutput.for_tool_call(SCRIPTED_MODEL, "subagent", {"action": action})
    if cancels_done() < target_cancels():
        return ModelOutput.for_tool_call(SCRIPTED_MODEL, "crash", {})
    return ModelOutput.for_tool_call(
        SCRIPTED_MODEL, "submit", {"answer": LAYER1_CONTENT}
    )


@modelapi(name="scripteddecode")
def _scripteddecode_provider() -> type[MockLLM]:
    class ScriptedDecode(MockLLM):
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            # ignore any persisted custom_outputs; drive from _scripted_outputs
            kwargs.pop("custom_outputs", None)
            super().__init__(model_name, custom_outputs=_scripted_outputs, **kwargs)

    return ScriptedDecode


@task
def resume_decode_task(
    strategy: str = "restic", retention: Literal["delete", "retain"] = "retain"
) -> Task:
    return Task(
        dataset=[Sample(id="resume", input="decode the layers", target=LAYER1_CONTENT)],
        solver=react(tools=[bash(timeout=60), remember(), crash()]),
        scorer=includes(),
        # Default sandbox image: its ~955 MB /root is mostly /root/.cache,
        # which auto-home mode excludes — so the egress stays small without a
        # custom small-home image, and this exercises that exclude for real.
        sandbox="docker",
        checkpoint=CheckpointConfig(
            trigger=TurnInterval(every=1),
            # No capture paths in either case, so the default sandbox's $HOME
            # is auto-captured. "restic" leaves sandbox_paths unset entirely,
            # exercising the default strategy-selection path; "archive"
            # selects the strategy explicitly (paths=None keeps auto-home).
            sandbox_paths=(
                {"default": SandboxSnapshotConfig(strategy=ArchiveSnapshots())}
                if strategy == "archive"
                else None
            ),
            retention=retention,
        ),
    )


@task
def resume_two_sample_task() -> Task:
    """Two samples: A (the crasher) and B (steady worker, never crashes).

    For the queued-sample e2e: with ``max_samples=1`` on a retry, B sits
    queued behind A's resume when A crashes — B's checkpoints from the
    prior attempt must survive that retry's death (#4870).
    """
    return Task(
        dataset=[
            Sample(id="resume", input="decode the layers", target=LAYER1_CONTENT),
            Sample(id=B_SAMPLE_ID, input=B_INPUT, target=B_CONTENT),
        ],
        solver=react(tools=[bash(timeout=60), remember(), crash()]),
        scorer=includes(),
        sandbox="docker",
        checkpoint=CheckpointConfig(
            trigger=TurnInterval(every=1),
            retention="retain",
        ),
    )


@task
def resume_subagent_task() -> Task:
    """One sample whose subagent spans stay open across checkpoint fires."""
    return Task(
        dataset=[Sample(id="resume", input=SUBAGENT_INPUT, target=LAYER1_CONTENT)],
        solver=react(tools=[bash(timeout=60), subagent(), crash()]),
        scorer=includes(),
        sandbox="docker",
        checkpoint=CheckpointConfig(
            trigger=TurnInterval(every=1),
            retention="retain",
        ),
    )


def run_eval(log_dir: str, retry_from: str | None = None) -> None:
    """Run a fresh eval, or resume one from a prior log.

    Never returns when the scripted run is due to crash — the ``crash`` tool
    ``SIGKILL``s the process. Two-sample mode (``TWO_SAMPLE_ENV``) runs
    both samples concurrently on the fresh attempt, then one at a time on
    retries (so the retry's crash leaves sample B queued, never started).
    """
    two_sample = os.environ.get(TWO_SAMPLE_ENV) == "1"
    if retry_from is None:
        if os.environ.get(SUBAGENT_ENV) == "1":
            eval(resume_subagent_task(), model=SCRIPTED_MODEL, log_dir=log_dir)
        elif two_sample:
            eval(
                resume_two_sample_task(),
                model=SCRIPTED_MODEL,
                log_dir=log_dir,
                max_samples=2,
            )
        else:
            eval(
                resume_decode_task(
                    strategy=snapshot_strategy(), retention=checkpoint_retention()
                ),
                model=SCRIPTED_MODEL,
                log_dir=log_dir,
                turn_limit=turn_limit(),
            )
    else:
        # limits ride along in the log's eval config
        eval_retry(
            read_eval_log(retry_from),
            log_dir=log_dir,
            max_samples=1 if two_sample else None,
        )


def main() -> None:
    log_dir = sys.argv[1]
    retry_from = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None
    with redirect_transcript_store_cache_dir(), record_docker_projects():
        run_eval(log_dir, retry_from)


if __name__ == "__main__":
    main()
