"""Harness for the e2e test of checkpoints fired from inside a tool.

Run as a script by the test for the killed attempt::

    python resume_tool_checkpoint_harness.py <log_dir> [<retry_from>]

A ``react()`` agent with a ``Manual()`` trigger calls the ``save_point``
tool twice. The tool fires a checkpoint while its own tool span is open,
so the checkpointer rotates its ``checkpoint N`` spans inside the tool.
The agent then calls ``crash`` (from ``resume_kill_harness``), which kills
the process with ``SIGKILL``. The final resume runs in the test process
and submits.

The task has no sandbox, so this needs no Docker.
"""

from __future__ import annotations

import sys
from typing import Any

from checkpoint.resume_kill_harness import cancels_done, crash
from checkpoint.transcript_store_cache import redirect_transcript_store_cache_dir
from inspect_ai import Task, eval, eval_retry, task
from inspect_ai.agent import react
from inspect_ai.dataset import Sample
from inspect_ai.log import read_eval_log
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    GenerateConfig,
    ModelOutput,
    modelapi,
)
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.scorer import includes
from inspect_ai.tool import Tool, ToolChoice, ToolInfo, tool
from inspect_ai.util import CheckpointConfig, Manual, current_checkpointer

TOOL_CHECKPOINT_MODEL = "toolcheckpoint/model"
ANSWER = "saved"
SAVE_POINTS = 2


@tool
def save_point() -> Tool:
    async def execute() -> str:
        """Commit a checkpoint of the work so far.

        Returns:
            Confirmation string.
        """
        checkpointer = current_checkpointer()
        assert checkpointer is not None, "save_point needs an active checkpointer"
        await checkpointer.checkpoint()
        return "saved"

    return execute


# Script keyed off completed tool turns in the (possibly restored)
# conversation: `SAVE_POINTS` save_point calls (one checkpoint each), then a
# crash on the first attempt, then submit on the resume.
def _scripted_outputs(
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
) -> ModelOutput:
    n = sum(1 for m in input if isinstance(m, ChatMessageTool))
    if n < SAVE_POINTS:
        return ModelOutput.for_tool_call(TOOL_CHECKPOINT_MODEL, "save_point", {})
    if cancels_done() == 0:
        return ModelOutput.for_tool_call(TOOL_CHECKPOINT_MODEL, "crash", {})
    return ModelOutput.for_tool_call(
        TOOL_CHECKPOINT_MODEL, "submit", {"answer": ANSWER}
    )


@modelapi(name="toolcheckpoint")
def _toolcheckpoint_provider() -> type[MockLLM]:
    class ToolCheckpoint(MockLLM):
        def __init__(self, model_name: str, **kwargs: Any) -> None:
            kwargs.pop("custom_outputs", None)
            super().__init__(model_name, custom_outputs=_scripted_outputs, **kwargs)

    return ToolCheckpoint


@task
def resume_tool_checkpoint_task() -> Task:
    return Task(
        dataset=[Sample(id="resume", input="save twice", target=ANSWER)],
        solver=react(tools=[save_point(), crash()]),
        scorer=includes(),
        checkpoint=CheckpointConfig(trigger=Manual(), retention="retain"),
    )


def main() -> None:
    log_dir = sys.argv[1]
    retry_from = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else None
    with redirect_transcript_store_cache_dir():
        if retry_from is None:
            eval(
                resume_tool_checkpoint_task(),
                model=TOOL_CHECKPOINT_MODEL,
                log_dir=log_dir,
            )
        else:
            eval_retry(read_eval_log(retry_from), log_dir=log_dir)


if __name__ == "__main__":
    main()
