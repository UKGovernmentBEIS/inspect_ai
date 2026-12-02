from test_helpers.tool_call_utils import get_tool_event

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.event._model import ModelEvent
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import think

THOUGHT = "The sky is blue."


def check_think_tool(description: str | None = None):
    task = Task(
        dataset=[Sample(input="Please use the think tool to think about something.")],
        solver=[use_tools(think(description=description)), generate()],
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call("mockllm/model", "think", {"thought": THOUGHT}),
            ModelOutput.from_content("mockllm/model", THOUGHT),
        ],
    )
    log = eval(task, model=model)[0]
    assert log.status == "success"
    tool_event = get_tool_event(log)
    assert tool_event
    assert tool_event.function == "think"
    assert tool_event.error is None
    assert tool_event.arguments["thought"] == THOUGHT
    return log


def test_think_tool():
    check_think_tool()


def test_think_tool_description():
    description = "This is a tool you can use for thinking."
    log = check_think_tool(description)
    assert log.samples
    model_event = next(
        event for event in log.samples[0].events if isinstance(event, ModelEvent)
    )
    assert model_event.tools[0].description == description
