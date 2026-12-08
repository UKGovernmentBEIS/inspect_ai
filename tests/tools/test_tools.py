from enum import Enum
from random import randint
from typing import Callable, Literal

import pytest
from test_helpers.tool_call_utils import (
    get_tool_call,
    get_tool_calls,
    get_tool_response,
)
from test_helpers.tools import addition, raise_error, read_file
from test_helpers.utils import (
    skip_if_no_anthropic,
    skip_if_no_deepseek,
    skip_if_no_google,
    skip_if_no_mistral,
    skip_if_no_moonshot,
    skip_if_no_openai,
)

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalLog
from inspect_ai.model import (
    ChatMessage,
    ChatMessageUser,
    GenerateConfig,
    Model,
    get_model,
)
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.scorer import match
from inspect_ai.solver import (
    Generate,
    TaskState,
    generate,
    solver,
    system_message,
    use_tools,
)
from inspect_ai.tool import ToolChoice, ToolFunction, ToolInfo, tool

# we define 3 versions of addition so we can test the ability to force the
# the model to use a certain tool via tool_choice=ToolFunction()


# define some other tools to test forcing tool usage
@tool
def addition2():
    async def add(x: int, y: int):
        """
        Add two numbers.

        Args:
            x (int): First number to add.
            y (int): Second number to add.

        Returns:
            The sum of the two numbers.
        """
        return x + y

    return add


# define some other tools to test forcing tool usage
@tool
def addition3():
    async def add(x: int, y: int):
        """
        Add two numbers.

        Args:
            x (int): First number to add.
            y (int): Second number to add.

        Returns:
            The sum of the two numbers.
        """
        return x + y

    return add


def check_tools(
    model: Model, disable: list[Literal["calls", "force", "none"]] = []
) -> None:
    if "calls" not in disable:
        check_tools_calls(model)
    if "force" not in disable:
        check_tools_force(model)
    if "none" not in disable:
        check_tools_none(model)


addition_dataset = [
    Sample(
        input="What is 1 + 1?", target=["2", "2.0", "Two"], metadata={"color": "red"}
    )
]


def check_tools_calls(model: Model, **model_args) -> None:
    model = get_model(model)
    task = Task(
        dataset=addition_dataset,
        solver=[
            use_tools(addition(), tool_choice=ToolFunction("addition")),
            generate(),
        ],
        scorer=match("any", numeric=True),
        # bound the eval: after the forced call some models keep calling the
        # tool indefinitely, which would otherwise hang until pytest-timeout
        message_limit=10,
    )

    # evaluate the task
    log: list[EvalLog] = eval(task, model=model, model_args=model_args)

    # check that the forced tool_call was made with the expected arguments. we
    # deliberately do NOT assert on accuracy of the final model response: a
    # forced tool call followed by free-form text is non-deterministic across
    # providers (models occasionally return empty content or phrasing the
    # match scorer doesn't pick up), and this test is about tool-call plumbing
    # rather than the model's natural-language behavior.
    assert log[0].samples
    messages = log[0].samples[0].messages
    tool_call = get_tool_call(messages, "addition")
    assert tool_call
    assert int(tool_call.arguments["x"]) + int(tool_call.arguments["y"]) == 2

    # check that the tool produced and returned the correct result
    response = get_tool_response(messages, tool_call)
    assert response
    assert "2" in response.text


def check_tools_none(model: Model, **model_args) -> None:
    model = get_model(model)
    task = Task(
        dataset=addition_dataset,
        solver=[use_tools(addition(), tool_choice="none"), generate()],
        scorer=match(),
    )

    # evaluate the task
    log: list[EvalLog] = eval(task, model=model, model_args=model_args)

    # confirm no tool calls
    assert log[0].samples
    messages = log[0].samples[0].messages
    tool_call = get_tool_call(messages, "addition")
    assert tool_call is None


def check_tools_force(model: Model, **model_args) -> None:
    model = get_model(model)
    task = Task(
        dataset=addition_dataset,
        solver=[
            use_tools(
                [addition(), addition2(), addition3()],
                tool_choice=ToolFunction(name="addition2"),
            ),
            generate(),
        ],
        scorer=match(),
        # bound the eval: once tool_choice reverts to "auto" some models (seen
        # with gemini-2.5-pro) loop on `addition` forever
        message_limit=10,
    )

    # evaluate the task
    log: list[EvalLog] = eval(task, model=model, model_args=model_args)

    # confirm we called the right tool
    assert log[0].samples
    messages = log[0].samples[0].messages
    tool_call = get_tool_call(messages, "addition2")
    assert tool_call is not None and tool_call.function == "addition2"


@pytest.mark.parametrize("check", [check_tools_calls, check_tools_force])
def test_check_tools_bounded_when_model_loops(check: Callable[..., None]) -> None:
    generate_calls = 0

    def keep_calling_tools(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        nonlocal generate_calls
        generate_calls += 1
        # stop after 100 calls so an unbounded eval fails here instead of hanging
        if generate_calls > 100:
            return ModelOutput.from_content(model="mockllm/model", content="2")
        tool_name = (
            tool_choice.name if isinstance(tool_choice, ToolFunction) else "addition"
        )
        return ModelOutput.for_tool_call(
            model="mockllm/model",
            tool_name=tool_name,
            tool_arguments={"x": 1, "y": 1},
        )

    check(get_model("mockllm/model", custom_outputs=keep_calling_tools))
    assert generate_calls <= 10


@skip_if_no_openai
def test_openai_tools():
    check_tools("openai/gpt-4o")


@skip_if_no_openai
def test_openai_responses_tools():
    check_tools(get_model("openai/gpt-4o-mini", responses_api=True))


@skip_if_no_anthropic
def test_anthropic_tools():
    check_tools("anthropic/claude-sonnet-4-6")


@skip_if_no_mistral
def test_mistral_tools():
    check_tools("mistral/mistral-large-latest", disable=["force"])


# groq tool calling is extremely unreliable and consequently causes
# failed tests that are red herrings. don't exercise this for now.
# @skip_if_no_groq
# def test_groq_tools():
#     check_tools("groq/openai/gpt-oss-20b")


@skip_if_no_google
def test_google_tools():
    check_tools("google/gemini-3.5-flash-lite")


@skip_if_no_moonshot
def test_moonshot_tools():
    # K3 can't force a specific tool among several: named tool_choice is
    # incompatible with its always-on thinking, so the provider coerces it to
    # "required" (which suffices for the single-tool "calls" check).
    check_tools("moonshot/kimi-k3", disable=["force"])


@skip_if_no_deepseek
def test_deepseek_tools():
    # V4 thinking mode (on by default) rejects any forced tool_choice, so the
    # provider coerces it to "auto" (which suffices for the single-tool
    # "calls" check but can't guarantee the multi-tool "force" check).
    check_tools("deepseek/deepseek-flash", disable=["force"])


def test_dynamic_tools():
    @tool
    def color():
        async def execute():
            """Pick a random color.

            Returns:
              Color
            """
            return ["green", "red", "blue"][randint(0, 2)]

        return execute

    @tool
    def shape():
        async def execute():
            """Pick a random shape.

            Returns:
               Shape
            """
            return ["triangle", "circle", "square"][randint(0, 2)]

        return execute

    @solver
    def dynamic_tools():
        async def solve(state: TaskState, generate: Generate):
            state.tools = [color()]
            state = await generate(state)

            state.messages.append(ChatMessageUser(content="Pick a random shape."))
            state.tools = [shape()]
            return await generate(state)

        return solve

    task = Task(
        dataset=[Sample(input="Pick a random color.")],
        solver=dynamic_tools(),
        scorer=match(),
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="color",
                tool_arguments={},
            ),
            ModelOutput.from_content(model="mockllm/model", content="color all set."),
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="shape",
                tool_arguments={},
            ),
            ModelOutput.from_content(model="mockllm/model", content="shape all set."),
        ],
    )

    log = eval(task, model=model)[0]
    assert log.samples
    messages = log.samples[0].messages
    tool_call = get_tool_call(messages, "color")
    assert tool_call is not None and tool_call.function == "color"
    messages.reverse()
    tool_call = get_tool_call(messages, "shape")
    assert tool_call is not None and tool_call.function == "shape"


def test_tool_error():
    task = Task(
        dataset=[Sample(input="Please read the file 'foo.txt'")],
        solver=[use_tools([read_file()]), generate()],
        scorer=match(),
        sandbox="local",
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="read_file",
                tool_arguments={"file": "foo.txt"},
            ),
            ModelOutput.from_content(model="mockllm/model", content="All done."),
        ],
    )
    log = eval(task, model=model)[0]
    assert log.status == "success"
    assert log.samples
    messages = log.samples[0].messages
    tool_call = get_tool_call(messages, "read_file")
    assert tool_call
    response = get_tool_response(messages, tool_call)
    assert response
    assert response.error


def test_tool_eval_error():
    task = Task(
        dataset=[Sample(input="Please raise an error.")],
        solver=[use_tools([raise_error()]), generate()],
        scorer=match(),
        sandbox="local",
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="raise_error",
                tool_arguments={},
            ),
            ModelOutput.from_content(model="mockllm/model", content="All done."),
        ],
    )
    log = eval(task, model=model)[0]
    assert log.status == "error"


class Unit(Enum):
    CELSIUS = "celsius"
    FAHRENHEIT = "fahrenheit"


@tool
def weather():
    async def execute(city: str, unit: Unit = Unit.CELSIUS) -> str:
        """Get the current temperature for a city.

        Args:
            city: City name.
            unit: Temperature unit.
        """
        return f"21 degrees {unit.value} in {city}"

    return execute


def test_tool_enum_default():
    task = Task(
        dataset=[Sample(input="What's the weather in Paris?")],
        solver=[use_tools([weather()]), generate()],
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="weather",
                tool_arguments={"city": "Paris"},
            ),
            ModelOutput.from_content(model="mockllm/model", content="All done."),
        ],
    )
    log = eval(task, model=model)[0]
    assert log.status == "success"
    assert log.samples
    messages = log.samples[0].messages
    tool_call = get_tool_call(messages, "weather")
    assert tool_call
    response = get_tool_response(messages, tool_call)
    assert response
    assert response.text == "21 degrees celsius in Paris"


def test_tool_calls():
    @tool
    def add():
        async def exec(x: int, y: int):
            """Add two numbers.

            When using this tool, be sure to call it at least
            three consecutive times to ensure the correct result.
            If you fail to call it three times and only call it
            one time it will give an incorrect result.

            Args:
                x (int): First number to add.
                y (int): Second number to add.

            Returns:
                The sum of the two numbers.
            """
            return x + y

        return exec

    def task(tool_calls: Literal["loop", "single", "none"]):
        return Task(
            dataset=[Sample(input="What is 1+1?", target="2")],
            solver=[
                system_message(
                    "When using the add tool, be sure to call it at least three consecutive times to ensure the correct result."
                ),
                use_tools([add()]),
                generate(tool_calls=tool_calls),
            ],
            scorer=match(),
        )

    def check_messages(log, predicate):
        assert log.status == "success"
        assert log.samples
        messages = log.samples[0].messages
        assert predicate(messages)

    def mockllm_model() -> Model:
        return get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="add",
                    tool_arguments={"x": 1, "y": 1},
                )
            ]
            * 3
            + [ModelOutput.from_content(model="mockllm/model", content="All done.")],
        )

    # tool_calls == "loop"
    log = eval(task("loop"), model=mockllm_model())[0]
    check_messages(log, lambda m: len(get_tool_calls(m, "add")) > 1)

    # tool_calls == "single"
    log = eval(task("single"), model=mockllm_model())[0]
    check_messages(log, lambda m: len(get_tool_calls(m, "add")) == 1)

    # tool_calls == "none"
    log = eval(task("none"), model=mockllm_model())[0]
    check_messages(log, lambda m: get_tool_response(m, "add") is None)


@pytest.mark.parametrize("initial_choice", ["any", ToolFunction("addition")])
def test_forced_tool_choice_resets_to_auto(initial_choice: ToolChoice) -> None:
    seen_choices: list[ToolChoice] = []

    def respects_tool_choice(
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        seen_choices.append(tool_choice)
        if tool_choice == "any" or isinstance(tool_choice, ToolFunction):
            return ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="addition",
                tool_arguments={"x": 1, "y": 1},
            )
        return ModelOutput.from_content(model="mockllm/model", content="2")

    model = get_model("mockllm/model", custom_outputs=respects_tool_choice)
    log = eval(
        Task(
            dataset=addition_dataset,
            solver=[use_tools(addition(), tool_choice=initial_choice), generate()],
            message_limit=10,
        ),
        model=model,
        display="none",
    )[0]

    assert log.samples
    sample = log.samples[0]
    assert seen_choices == [initial_choice, "auto"]
    assert sample.limit is None
    assert sample.output.completion == "2"
