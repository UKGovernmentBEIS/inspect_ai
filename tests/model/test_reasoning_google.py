import pytest
from test_helpers.utils import skip_if_no_google

from inspect_ai import Task, eval
from inspect_ai._util.content import ContentReasoning
from inspect_ai.dataset import Sample
from inspect_ai.log._log import EvalLog
from inspect_ai.model import get_model
from inspect_ai.tool import Tool, ToolFunction, tool


@skip_if_no_google
def test_google_reasoning_tokens():
    # run eval w/ reasoning tokens
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(
        task,
        model="google/gemini-3.5-flash-lite",
        reasoning_tokens=1024,
    )[0]
    assert log.status == "success"

    # confirm thinking budget was set and reasoning was done
    log_json = log.model_dump_json(indent=2)
    assert '"thinkingBudget": 1024' in log_json

    check_for_reasoning(log)


@skip_if_no_google
def test_google_reasoning_effort():
    # run eval w/ reasoning tokens
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(
        task,
        model="google/gemini-3.1-pro-preview",
        reasoning_effort="low",
    )[0]
    assert log.status == "success"

    # confirm thinking budget was set and reasoning was done
    log_json = log.model_dump_json(indent=2)
    assert '"thinkingLevel": "LOW"' in log_json

    check_for_reasoning(log)


GEMINI_4_HYDROGEN_NEON = ["google/gemini-4-hydrogen", "google/gemini-4-neon"]
GEMINI_4_MODELS = [
    "google/gemini-4-argon",
    "google/gemini-4-carbon",
    *GEMINI_4_HYDROGEN_NEON,
]
GEMINI_HELIUM = "google/gemini-helium"
GEMINI_XHIGH_MODELS = [*GEMINI_4_HYDROGEN_NEON, GEMINI_HELIUM]
"""Models that accept XHIGH and keep thinking at thinking_budget=0."""


@skip_if_no_google
@pytest.mark.parametrize("model", [*GEMINI_4_MODELS, GEMINI_HELIUM])
def test_google_gemini_4_default(model: str) -> None:
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(task, model=model)[0]
    assert log.status == "success"
    assert "thinkingLevel" not in log.model_dump_json()


@skip_if_no_google
@pytest.mark.parametrize("model", [*GEMINI_4_MODELS, GEMINI_HELIUM])
def test_google_gemini_4_reasoning_effort_low(model: str) -> None:
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(task, model=model, reasoning_effort="low")[0]
    assert log.status == "success"
    assert '"thinkingLevel": "LOW"' in log.model_dump_json(indent=2)


@skip_if_no_google
@pytest.mark.parametrize("model", GEMINI_4_MODELS)
def test_google_gemini_4_reasoning_effort_minimal(model: str) -> None:
    # the API rejects MINIMAL for these models, so it is sent as LOW
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(task, model=model, reasoning_effort="minimal")[0]
    assert log.status == "success"
    assert '"thinkingLevel": "LOW"' in log.model_dump_json(indent=2)


@skip_if_no_google
@pytest.mark.parametrize("model", [GEMINI_HELIUM, "google/gemini-4-helium"])
def test_google_gemini_helium_reasoning_effort_minimal(model: str) -> None:
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(task, model=model, reasoning_effort="minimal")[0]
    assert log.status == "success"
    assert '"thinkingLevel": "MINIMAL"' in log.model_dump_json(indent=2)


@skip_if_no_google
@pytest.mark.parametrize("model", ["google/gemini-4-argon", "google/gemini-4-carbon"])
def test_google_gemini_4_reasoning_effort_none(model: str) -> None:
    # these models are not thinking-only, so none disables thinking
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(task, model=model, reasoning_effort="none")[0]
    assert log.status == "success"
    assert '"thinkingBudget": 0' in log.model_dump_json(indent=2)


@skip_if_no_google
@pytest.mark.parametrize("model", GEMINI_XHIGH_MODELS)
def test_google_gemini_4_reasoning_effort_xhigh(model: str) -> None:
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(task, model=model, reasoning_effort="xhigh")[0]
    assert log.status == "success"
    assert '"thinkingLevel": "XHIGH"' in log.model_dump_json(indent=2)


@skip_if_no_google
@pytest.mark.parametrize("model", [*GEMINI_XHIGH_MODELS, "google/gemini-4-helium"])
def test_google_gemini_4_thinking_only_reasoning_effort_none(model: str) -> None:
    # these models ignore thinking_budget=0, so none leaves thinking on
    task = Task(dataset=[Sample(input="Solve 3*x^3-5*x=1")])
    log = eval(task, model=model, reasoning_effort="none")[0]
    assert log.status == "success"
    assert "thinkingBudget" not in log.model_dump_json()
    check_for_reasoning(log)


@tool
def add() -> Tool:
    async def execute(x: int, y: int) -> int:
        """Add two numbers.

        Args:
            x: First number to add.
            y: Second number to add.

        Returns:
            The sum of the two numbers.
        """
        return x + y

    return execute


@skip_if_no_google
@pytest.mark.parametrize("model", [*GEMINI_4_MODELS, GEMINI_HELIUM])
async def test_google_gemini_4_tool_call(model: str) -> None:
    output = await get_model(model).generate(
        "Use the add tool to add 2 and 3.",
        tools=[add()],
        tool_choice=ToolFunction(name="add"),
    )
    assert output.message.tool_calls
    assert output.message.tool_calls[0].function == "add"
    assert output.message.tool_calls[0].arguments == {"x": 2, "y": 3}


def check_for_reasoning(log: EvalLog) -> None:
    assert log.samples
    output = log.samples[0].output
    assert output.usage
    assert output.usage.reasoning_tokens

    # confirm we captured the reasoning content block
    content = output.message.content
    if isinstance(content, ContentReasoning):
        pass
    elif isinstance(content, list):
        assert any(isinstance(item, ContentReasoning) for item in content), (
            "List should contain at least one ContentReasoning object"
        )
    else:
        assert False, f"Content should be ContentReasoning or list, got {type(content)}"
