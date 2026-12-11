"""Task for the checkpoint branching end-to-end tests (``test_branch_e2e.py``).

It lives in its own file because a branch reloads the task, by name, from
the log it branches.

Each ``advance`` call returns the token the next call needs, so a model
takes one turn per step and cannot batch or reorder them. The scripted
model (``SCRIPTED_MODEL``) follows the tokens, so most tests run without a
model API; a real model can run the task too. Every step writes a file
under ``/work``, the one sandbox path the task checkpoints. The checkpoint
hooks record a listing of ``/work`` at each checkpoint and at each resume, so
a test can tell which checkpoint's files a run started from without relying
on what the model says.
"""

from __future__ import annotations

import os
import re
from typing import Any, Literal

from inspect_ai import Task, task
from inspect_ai.agent import react
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    GenerateConfig,
    ModelOutput,
    modelapi,
)
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.scorer import includes
from inspect_ai.solver import TaskState
from inspect_ai.tool import Tool, ToolChoice, ToolError, ToolInfo, tool
from inspect_ai.util import CheckpointConfig, TurnInterval, sandbox

WORK_DIR = "/work"

# TOKENS[k] admits step k + 1; the last one is the answer to submit
TOKENS = ["amber", "birch", "cedar", "dune", "ember", "fjord"]
STEPS = len(TOKENS) - 1

FILES_AT_CHECKPOINTS = "files_at_checkpoints"
"""Store key: the ``/work`` listing at each checkpoint, in checkpoint order."""

FILES_AT_RESUME = "files_at_resume"
"""Store key: the ``/work`` listing found by the latest resume."""

FAIL_AT_STEP_ENV = "INSPECT_TEST_BRANCH_FAIL_AT_STEP"
"""Step at which ``advance`` raises, failing the sample (unset: never)."""

SCRIPTED_MODEL = "branchscripted/model"
"""A model that follows the tokens: one ``advance`` call per turn, then submit.

A branch or retry rebuilds the model from the name its log records, so the
script is a registered provider (registered when this module is imported).
"""


async def work_listing() -> str:
    """Name and content hash of every file under ``/work``."""
    result = await sandbox().exec(
        ["sh", "-c", f"cd {WORK_DIR} && sha256sum * 2>/dev/null | sort -k2"]
    )
    return result.stdout


@tool
def advance() -> Tool:
    async def execute(token: str) -> str:
        """Record the next step.

        Args:
            token: Token for the next step.
        """
        if token not in TOKENS[:STEPS]:
            raise ToolError(f"{token!r} is not the token for the next step.")
        step = TOKENS.index(token) + 1
        if os.environ.get(FAIL_AT_STEP_ENV) == str(step):
            raise RuntimeError(f"step {step} failed")
        await sandbox().write_file(f"{WORK_DIR}/step-{step}.txt", token)
        following = TOKENS[step]
        if step == STEPS:
            return f"Step {step} recorded. All steps are done: submit {following!r}."
        return f"Step {step} recorded. The token for the next step is {following!r}."

    return execute


async def _record_files_at_checkpoint(state: TaskState) -> None:
    listings: list[str] = state.store.get(FILES_AT_CHECKPOINTS, [])
    state.store.set(FILES_AT_CHECKPOINTS, [*listings, await work_listing()])


async def _record_files_at_resume(
    state: TaskState, attempt: Literal["initial", "resume", "resume_for_scoring"]
) -> None:
    state.store.set(FILES_AT_RESUME, await work_listing())


def _follow_the_tokens(
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
) -> ModelOutput:
    results = [message for message in input if isinstance(message, ChatMessageTool)]
    if not results:
        return ModelOutput.for_tool_call(
            SCRIPTED_MODEL, "advance", {"token": TOKENS[0]}
        )
    [token] = re.findall(r"'(\w+)'", results[-1].text)
    if "submit" in results[-1].text:
        return ModelOutput.for_tool_call(SCRIPTED_MODEL, "submit", {"answer": token})
    return ModelOutput.for_tool_call(SCRIPTED_MODEL, "advance", {"token": token})


@modelapi(name="branchscripted")
def _branch_scripted_provider() -> type[MockLLM]:
    class BranchScripted(MockLLM):
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            kwargs.pop("custom_outputs", None)
            super().__init__(model_name, custom_outputs=_follow_the_tokens, **kwargs)

    return BranchScripted


@task
def branch_steps() -> Task:
    return Task(
        dataset=[
            Sample(
                id="steps",
                input=(
                    f"Record {STEPS} steps with the advance tool, one call at a "
                    f"time. The token for the first step is {TOKENS[0]!r}; each "
                    "call returns the token for the next. When all steps are "
                    "recorded, submit the word you are told to submit."
                ),
                target=TOKENS[STEPS],
            )
        ],
        solver=react(tools=[advance()]),
        scorer=includes(),
        sandbox=("docker", "branch_compose.yaml"),
        checkpoint=CheckpointConfig(
            trigger=TurnInterval(every=1),
            sandbox_paths={"default": [WORK_DIR]},
        ),
        on_checkpoint=_record_files_at_checkpoint,
        on_resume=_record_files_at_resume,
        message_limit=40,
    )
