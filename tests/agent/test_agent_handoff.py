import pytest
from test_helpers.tool_call_utils import find_tool_call, get_tool_event
from test_helpers.tools import addition
from test_helpers.utils import skip_if_no_openai

from inspect_ai import Task, eval
from inspect_ai.agent import Agent, AgentState, agent, handoff
from inspect_ai.agent._filter import MessageFilter, last_message, remove_tools
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ModelOutput,
    get_model,
)
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import Tool


@agent
def searcher() -> Agent:
    async def execute(state: AgentState, max_searches: int = 5) -> AgentState:
        """Searcher that computes max searches.

        Args:
            state: Input state (conversation)
            max_searches: Maximum number of web searches to conduct

        Returns:
            Ouput state (additions to conversation)
        """
        state.messages.append(
            ChatMessageUser(content=f"The maximum searches is {max_searches}")
        )

        return state

    return execute


def check_agent_handoff(
    max_searches: int | None = None, handoff_tool: Tool | None = None
):
    input = (
        "Please use the searcher to determine the max_searches. "
        + "You should only handoff to the searcher tool a single time, then just report the result."
    )
    if max_searches and not handoff_tool:
        input = f"{input} Please pass the value {max_searches} to the searcher."
    log = eval(
        Task(dataset=[Sample(input=input)]),
        solver=[use_tools(handoff_tool or handoff(searcher())), generate()],
        model="openai/gpt-4o-mini",
    )[0]
    assert log.samples
    tool_call = find_tool_call(log, "transfer_to_searcher")
    assert tool_call
    max_searches = max_searches or 5
    assistant_message = log.samples[0].messages[-1]
    assert str(max_searches) in assistant_message.text


# These tests are flaky because, occasionally, the model will call the with a max_searches parameter


@skip_if_no_openai
@pytest.mark.flaky
def test_agent_handoff_tool():
    check_agent_handoff()


@skip_if_no_openai
@pytest.mark.flaky
def test_agent_handoff_tool_arg():
    check_agent_handoff(10)


@skip_if_no_openai
@pytest.mark.flaky
def test_agent_handoff_tool_curry():
    check_agent_handoff(15, handoff(searcher(), max_searches=15))


@agent
def searcher2() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        """Searcher that computes max searches.

        Args:
            state: Input state (conversation)
            max_searches: Maximum number of web searches to conduct

        Returns:
            Ouput state (additions to conversation)
        """
        return state

    return execute


@skip_if_no_openai
@pytest.mark.flaky
def test_agent_handoff_user_message():
    log = eval(
        Task(
            dataset=[
                Sample(input="Please use the searcher2 to determine the max_searches.")
            ]
        ),
        solver=[use_tools(handoff(searcher2())), generate()],
        model="openai/gpt-4o-mini",
    )[0]
    assert log.samples
    messages = log.samples[0].messages

    def check_message(message: ChatMessage, message_type: type[ChatMessage]) -> None:
        assert isinstance(message, message_type)
        assert "searcher2" in message.text

    check_message(messages[-1], ChatMessageAssistant)
    check_message(messages[-2], ChatMessageUser)
    check_message(messages[-3], ChatMessageTool)


@agent
def searcher3() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        """Searcher that computes max searches.

        Args:
            state: Input state (conversation)
            max_searches: Maximum number of web searches to conduct

        Returns:
            Ouput state (additions to conversation)
        """
        output = await get_model().generate(state.messages)
        state.messages.append(output.message)
        state.output = output

        return state

    return execute


def test_agent_handoff_assistant_prefix():
    # the "[searcher3]" prefix is applied by the framework, so script the
    # handoff against mockllm: the outer model hands off, searcher3's own
    # get_model().generate() consumes the second output, then the outer
    # model answers (a live model can loop on the handoff indefinitely)
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call("mockllm/model", "transfer_to_searcher3", {}),
            ModelOutput.from_content("mockllm/model", "The max_searches is 5."),
            ModelOutput.from_content("mockllm/model", "The searcher3 reported 5."),
        ],
    )
    log = eval(
        Task(
            dataset=[
                Sample(input="Please use the searcher3 to determine the max_searches.")
            ]
        ),
        solver=[use_tools(handoff(searcher3())), generate()],
        model=model,
    )[0]
    assert log.samples
    messages = log.samples[0].messages
    assistant_message = messages[-3]
    assert isinstance(assistant_message, ChatMessageAssistant)
    assert assistant_message.text.startswith("[searcher3]")


@agent
def eventsource() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        """Agent that yields events

        Args:
            state: Input state (conversation)
            max_searches: Maximum number of web searches to conduct

        Returns:
            Ouput state (additions to conversation)
        """
        from inspect_ai.log._transcript import transcript

        # this creates a model event
        model = get_model("mockllm/model")
        await model.generate("What time is it?")

        # this creates an info event
        transcript().info("This is an InfoEvent")

        # raise an error
        raise RuntimeError("Boom!")

    return execute


@skip_if_no_openai
def test_agent_handoff_tool_event():
    log = eval(
        Task(
            dataset=[Sample(input="Please use the eventsource to source some events.")]
        ),
        solver=[use_tools(handoff(eventsource())), generate()],
        model="openai/gpt-4o-mini",
        log_format="json",
    )[0]
    assert log.samples

    # ensure that we have a tool event with the embedded model event
    tool_event = next(
        (event for event in log.samples[0].events if event.event == "tool")
    )
    assert tool_event
    model_event = next(
        (
            event
            for event in reversed(log.samples[0].events)
            if event.event == "model" and event.model == "mockllm/model"
        )
    )
    assert model_event
    assert model_event.input[0].text == "What time is it?"


@agent
def tool_checker() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        """Tool checker that checks if tool messages are present.

        Args:
            state: Input state (conversation)

        Returns:
            Ouput state (additions to conversation)
        """
        tool_messages = sum(
            [
                1
                for m in state.messages
                if isinstance(m, ChatMessageTool)
                or (isinstance(m, ChatMessageAssistant) and m.tool_calls is not None)
            ]
        )
        state.messages.append(ChatMessageAssistant(content=str(tool_messages)))

        return state

    return execute


def check_agent_handoff_input_filter(
    input_filter: MessageFilter | None, tool_count: int
):
    log = eval(
        Task(
            dataset=[
                Sample(
                    input="Please use the addition tool to add 1+1. Then, handoff to the tool_checker. "
                    + "You should only handoff to the tool checker a single time, then just report the result."
                )
            ]
        ),
        solver=[
            use_tools(addition(), handoff(tool_checker(), input_filter=input_filter)),
            generate(),
        ],
        model="openai/gpt-4o-mini",
        parallel_tool_calls=False,
        log_format="json",
    )[0]
    assert log.samples
    assert (
        next(
            (
                message
                for message in log.samples[0].messages
                if message.text == f"[tool_checker] {tool_count}"
            ),
            None,
        )
        is not None
    )


@skip_if_no_openai
def test_agent_handoff_no_input_filter():
    check_agent_handoff_input_filter(None, 4)


@skip_if_no_openai
def test_agent_handoff_remove_tools_input_filter():
    check_agent_handoff_input_filter(remove_tools, 0)


def test_agent_handoff_empty_input_filter():
    async def empty_filter(messages: list[ChatMessage]) -> list[ChatMessage]:
        return []

    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call("mockllm/model", "transfer_to_tool_checker", {}),
            ModelOutput.from_content("mockllm/model", "Done."),
        ],
    )
    log = eval(
        Task(dataset=[Sample(input="Count the tool messages.")]),
        solver=[
            use_tools(handoff(tool_checker(), input_filter=empty_filter)),
            generate(),
        ],
        model=model,
    )[0]
    assert log.status == "success", log.error
    assert log.samples
    assert any(m.text == "[tool_checker] 0" for m in log.samples[0].messages)


@agent
def oracle() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        """Oracle that answers questions.

        Args:
            state: Input state (conversation)

        Returns:
            Ouput state (additions to conversation)
        """
        state.output = await get_model().generate(state.messages)
        state.messages.append(state.output.message)
        state.messages.append(
            ChatMessageUser(content="That's great, can you give me another answer?")
        )
        state.output = await get_model().generate(state.messages)
        state.messages.append(state.output.message)

        return state

    return execute


def check_agent_handoff_output_filter(
    output_filter: MessageFilter | None, messages_len: int
):
    log = eval(
        Task(
            dataset=[
                Sample(
                    input="Please ask the oracle a question?"
                    + "You should only ask the oracle a single question, then just report the result."
                )
            ]
        ),
        solver=[use_tools(handoff(oracle(), output_filter=output_filter)), generate()],
        model="openai/gpt-4o-mini",
        log_format="json",
        # bound the handoff loop: with output_filter=None the oracle injects a
        # "give me another answer?" user turn that can prompt the model to hand
        # off again, and with no limit a runaway loop runs until CI's per-test
        # timeout kills the worker with no output (meridianlabs-ai/inspect_ai#232)
        message_limit=20,
    )[0]
    assert log.samples
    assert len(log.samples[0].messages) == messages_len

    tool_message = log.samples[0].messages[2]
    assert tool_message.role == "tool"
    tool_event = get_tool_event(log)
    assert tool_event
    assert tool_event.message_id == tool_message.id


@skip_if_no_openai
def test_agent_handoff_no_output_filter():
    check_agent_handoff_output_filter(None, 8)


@skip_if_no_openai
def test_agent_handoff_last_message_output_filter():
    check_agent_handoff_output_filter(last_message, 6)
