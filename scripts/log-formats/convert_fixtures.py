"""Write fixture logs and convert them to EEE and ATIF, for the upstream validators.

Usage: python scripts/log-formats/convert_fixtures.py <output-dir>

Writes `<output-dir>/logs`, then `<output-dir>/eee` (an EEE datastore root) and
`<output-dir>/atif`. `validate.py` checks the converted files with EEE's and
Harbor's validators (see design/log-extras.md, "Schema versions").
"""

import sys

from inspect_ai import Task, eval
from inspect_ai._util.content import ContentImage, ContentReasoning, ContentText
from inspect_ai.agent import as_tool, handoff, react
from inspect_ai.dataset import Sample
from inspect_ai.log import EEEOptions, EvalLog, write_atif, write_eee
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageUser,
    CompactionSummary,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model_output import ChatCompletionChoice
from inspect_ai.scorer import (
    Score,
    Scorer,
    Target,
    accuracy,
    aggregate,
    includes,
    match,
    mean,
    scorer,
    stderr,
)
from inspect_ai.solver import TaskState, generate
from inspect_ai.tool import Tool, ToolCall, tool

MODEL = "mockllm/model"

# a 1x1 transparent PNG
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="


@tool
def add() -> Tool:
    async def execute(x: int, y: int) -> int:
        """Add two numbers.

        Args:
            x: First number.
            y: Second number.
        """
        return x + y

    return execute


@tool
def verbose() -> Tool:
    async def execute() -> str:
        """Return a long result."""
        return "x" * 1500

    return execute


@scorer(metrics={"correct": [accuracy(), stderr()], "length": [accuracy()]})
def dict_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(
            value={
                "correct": 1 if state.output.completion else 0,
                "length": min(len(state.output.completion), 100) / 100,
            }
        )

    return score


@scorer(metrics=[aggregate("length", mean())])
def length_scorer() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(
            value={
                "length": min(len(state.output.completion), 100) / 100,
                "length_scorer": 0.0,
            }
        )

    return score


def tool_calls(calls: list[tuple[str, str, dict[str, int]]]) -> ModelOutput:
    message = ChatMessageAssistant(
        content=[ContentReasoning(reasoning="I should add."), ContentText(text="")],
        tool_calls=[ToolCall(id=i, function=f, arguments=a) for i, f, a in calls],
        model=MODEL,
        source="generate",
    )
    return ModelOutput(
        model=MODEL,
        choices=[ChatCompletionChoice(message=message, stop_reason="tool_calls")],
    )


def submit() -> ModelOutput:
    return ModelOutput.for_tool_call(MODEL, "submit", {"answer": "3"})


def run(task: Task, outputs: list[ModelOutput] | None, log_dir: str) -> EvalLog:
    model = get_model(MODEL, custom_outputs=outputs) if outputs else MODEL
    (log,) = eval(task, model=model, log_dir=log_dir, display="none")
    return log


def main(output_dir: str) -> None:
    log_dir = f"{output_dir}/logs"
    helper = react(name="helper", description="Helper agent", tools=[add()])
    question = [Sample(input="What is 1+2?", target="3")]
    logs = [
        # multiple scorers, epochs, a dict score
        run(
            Task(
                dataset=[
                    Sample(id=i, input=f"Say {i}", target=str(i)) for i in range(1, 4)
                ],
                solver=generate(),
                scorer=[match(), includes(), dict_scorer(), length_scorer()],
                epochs=2,
            ),
            None,
            log_dir,
        ),
        # single turn with an image and reasoning
        run(
            Task(
                dataset=[
                    Sample(
                        input=[
                            ChatMessageUser(
                                content=[
                                    ContentText(text="What is this?"),
                                    ContentImage(image=f"data:image/png;base64,{PNG}"),
                                ]
                            )
                        ],
                        target="pixel",
                    )
                ],
                solver=generate(),
                scorer=includes(),
            ),
            [
                ModelOutput.from_message(
                    ChatMessageAssistant(
                        content=[
                            ContentReasoning(reasoning="It is small."),
                            ContentText(text="A pixel."),
                        ],
                        model=MODEL,
                    )
                )
            ],
            log_dir,
        ),
        # an agent with parallel tool calls
        run(
            Task(dataset=question, solver=react(tools=[add()]), scorer=includes()),
            [
                tool_calls(
                    [("c1", "add", {"x": 1, "y": 2}), ("c2", "add", {"x": 3, "y": 4})]
                ),
                submit(),
            ],
            log_dir,
        ),
        # a subagent as a tool
        run(
            Task(
                dataset=question,
                solver=react(tools=[as_tool(helper)]),
                scorer=includes(),
            ),
            [
                ModelOutput.for_tool_call(MODEL, "helper", {"input": "add 1 2"}),
                tool_calls([("c1", "add", {"x": 1, "y": 2})]),
                submit(),
                submit(),
            ],
            log_dir,
        ),
        # an agent whose context is compacted
        run(
            Task(
                dataset=question,
                solver=react(
                    tools=[verbose()],
                    compaction=CompactionSummary(threshold=1000),
                ),
                scorer=includes(),
            ),
            [ModelOutput.for_tool_call(MODEL, "verbose", {}) for _ in range(4)]
            + [ModelOutput.from_content(MODEL, "Summary: four calls."), submit()],
            log_dir,
        ),
        # a handoff
        run(
            Task(
                dataset=question,
                solver=react(tools=[handoff(helper)]),
                scorer=includes(),
            ),
            [
                ModelOutput.for_tool_call(MODEL, "transfer_to_helper", {}),
                submit(),
                submit(),
            ],
            log_dir,
        ),
    ]

    options = EEEOptions(
        organization_name="Inspect CI",
        evaluator_relationship="third_party",
        model_developer="Mock",
    )
    for log in logs:
        assert log.status == "success" and log.location, log.location
        files = write_eee(log.location, f"{output_dir}/eee", options)
        assert files.instances is not None
        paths = write_atif(log.location, f"{output_dir}/atif")
        assert paths
        print(f"{log.location}: {files.aggregate}, {len(paths)} ATIF files")


if __name__ == "__main__":
    main(sys.argv[1])
