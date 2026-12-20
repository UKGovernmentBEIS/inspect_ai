import asyncio
from typing import Any

import pytest

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    ChatMessageUser,
    GenerateConfig,
    Model,
    ModelName,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model import init_active_model
from inspect_ai.scorer import match
from inspect_ai.solver import (
    Generate,
    Solver,
    TaskState,
    chain_of_thought,
    generate,
    self_critique,
    solver,
)
from inspect_ai.solver._plan import Plan


def test_solvers_termination():
    @solver
    def user_input(input: str):
        async def solve(state: TaskState, generate: Generate):
            state.messages.append(ChatMessageUser(content=input))
            return state

        return solve

    @solver
    def complete_task():
        async def solve(state: TaskState, generate: Generate):
            state.completed = True
            return state

        return solve

    @solver
    def finish():
        async def solve(state: TaskState, generate: Generate):
            state.output = ModelOutput.from_content(
                model="mockllm/model", content="finished"
            )
            return state

        return solve

    model = get_model("mockllm/model")
    task = Task(
        dataset=[Sample(input="What is 1 + 1?", target=["2", "2.0", "Two"])],
        solver=Plan(
            [
                chain_of_thought(),
                generate(),
                user_input("How about multiplying the numbers?"),
                generate(),
                complete_task(),
                user_input("How about subtracting the numbers?"),
                generate(),
            ],
            finish=finish(),
            internal=True,
        ),
        scorer=match(),
    )

    log = eval(task, model=model)[0]
    assert len(log.samples[0].messages) == 4
    assert log.samples[0].output.completion == "finished"

    log = eval(task, model=model, message_limit=2)[0]
    assert len(log.samples[0].messages) == 2


def test_invalid_solvers_error():
    def not_async():
        def inner(state: TaskState, generate: Generate) -> TaskState:
            return state

        return inner

    class NotCallable:
        async def inner(self, state: TaskState, generate: Generate) -> TaskState:
            return state

    class NotAsyncCallable:
        def __call__(self, state: TaskState, target: Generate) -> TaskState:
            return state

    for f in [not_async, NotCallable, NotAsyncCallable]:
        with pytest.raises(TypeError):
            solver(name=f.__name__)(f)()


def test_valid_solvers_succeed():
    def is_async():
        async def inner(self, state: TaskState, generate: Generate) -> TaskState:
            return state

        return inner

    class IsAsyncCallable:
        async def __call__(self, state: TaskState, generate: Generate) -> TaskState:
            return state

    for f in [is_async, IsAsyncCallable]:
        solver(name=f.__name__)(f)()


def _repeating_model(text: str) -> Model:
    # answers every call, so a model wrongly reused for a later call shows up
    # as the wrong critique rather than as exhausted mock outputs
    return get_model(
        "mockllm/model",
        custom_outputs=lambda *_: ModelOutput.from_content("mockllm/model", text),
    )


async def _critique_under_active_models(
    critique: Solver, active_models: list[Model]
) -> list[str]:
    """Run the same solver instance once under each active model.

    Returns the critique message that the solver adds for each call.
    """

    async def passthrough(state: TaskState, *args: Any, **kwargs: Any) -> TaskState:
        return state

    async def run(active: Model) -> str:
        init_active_model(active, GenerateConfig())
        state = TaskState(
            model=ModelName("mockllm/model"),
            sample_id=1,
            epoch=1,
            input="What is 1 + 1?",
            messages=[],
            output=ModelOutput.from_content("mockllm/model", "3"),
        )
        state = await critique(state, passthrough)
        return state.messages[-1].text

    return [await run(active) for active in active_models]


def test_self_critique_instance_critiques_with_each_active_model() -> None:
    critique = self_critique()

    messages = asyncio.run(
        _critique_under_active_models(
            critique,
            [
                _repeating_model("critique from first active model"),
                _repeating_model("critique from second active model"),
            ],
        )
    )

    assert "critique from first active model" in messages[0]
    assert "critique from second active model" in messages[1]


def test_self_critique_instance_prefers_explicit_model() -> None:
    critique = self_critique(model=_repeating_model("critique from explicit model"))

    messages = asyncio.run(
        _critique_under_active_models(
            critique,
            [
                _repeating_model("critique from first active model"),
                _repeating_model("critique from second active model"),
            ],
        )
    )

    assert all("critique from explicit model" in message for message in messages)


def test_task_state_input_text_empty_user_message():
    from inspect_ai.model import ChatMessageAssistant

    state_empty_str = TaskState(
        model="mockllm/model", sample_id=1, epoch=1, input="", messages=[]
    )
    assert state_empty_str.input_text == ""

    state_empty_msg = TaskState(
        model="mockllm/model",
        sample_id=1,
        epoch=1,
        input=[ChatMessageUser(content="")],
        messages=[],
    )
    assert state_empty_msg.input_text == ""

    state_no_user = TaskState(
        model="mockllm/model",
        sample_id=1,
        epoch=1,
        input=[ChatMessageAssistant(content="hi")],
        messages=[],
    )
    with pytest.raises(
        ValueError, match="input_text requested from TaskState but none available"
    ):
        _ = state_no_user.input_text


def test_task_state_input_text_non_text_user_message():
    from inspect_ai.model import ContentAudio, ContentImage, ContentText

    def input_text(content: list[Any]) -> str:
        return TaskState(
            model=ModelName("mockllm/model"),
            sample_id=1,
            epoch=1,
            input=[ChatMessageUser(content=content)],
            messages=[],
        ).input_text

    image = ContentImage(image="data:image/png;base64,iVBORw0KGgo=")
    audio = ContentAudio(audio="data:audio/wav;base64,UklGRg==", format="wav")

    # no text: name the non-text parts rather than returning a blank string
    assert input_text([image]) == "[image]"
    assert input_text([ContentText(text=""), image]) == "[image]"
    assert input_text([image, audio]) == "[image] [audio]"

    # text present: the text alone, as before
    assert input_text([ContentText(text="Describe this."), image]) == "Describe this."

    # no content parts at all: genuinely empty
    assert input_text([]) == ""


def test_task_state_tools_setter_reads_before_clearing() -> None:
    import itertools

    from test_helpers.tools import addition, list_files, read_file
    from test_helpers.utils import simple_task_state

    add_tool = addition()
    read_tool = read_file()
    list_tool = list_files()

    state = simple_task_state()
    tools_ref = state.tools
    state.tools = [add_tool, read_tool]
    assert state.tools == [add_tool, read_tool]
    assert state.tools is tools_ref

    state.tools = state.tools
    assert state.tools == [add_tool, read_tool]

    state.tools = state.tools or [list_tool]
    assert state.tools == [add_tool, read_tool]

    state.tools = reversed(state.tools)
    assert state.tools == [read_tool, add_tool]

    state.tools = filter(lambda t: t is add_tool, state.tools)
    assert state.tools == [add_tool]

    state.tools = itertools.chain(state.tools, [read_tool])
    assert state.tools == [add_tool, read_tool]

    state.tools = (t for t in state.tools if t is read_tool)
    assert state.tools == [read_tool]
    assert state.tools is tools_ref


def test_task_state_tools_setter_preserves_existing_on_error() -> None:
    from test_helpers.tools import addition, read_file
    from test_helpers.utils import simple_task_state

    from inspect_ai.tool import Tool, ToolDef

    class BrokenToolDef(ToolDef):
        def as_tool(self) -> Tool:
            raise RuntimeError("boom")

    add_tool = addition()
    read_tool = read_file()
    state = simple_task_state()
    state.tools = [add_tool]

    with pytest.raises(RuntimeError, match="boom"):
        state.tools = [read_tool, BrokenToolDef(read_tool)]

    assert state.tools == [add_tool]

    state.tools = [ToolDef(read_tool)]
    assert len(state.tools) == 1
    assert state.tools[0] is read_tool
