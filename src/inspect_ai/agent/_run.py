from copy import copy
from typing import Any, overload

from inspect_ai.model._chat_message import ChatMessage, ChatMessageUser
from inspect_ai.util._limit import Limit, LimitExceededError, apply_limits
from inspect_ai.util._span import AGENT_SPAN_TYPE, span

from ._agent import Agent, AgentState, agent_display_name


@overload
async def run(
    agent: Agent,
    input: str | list[ChatMessage] | AgentState,
    limits: list[Limit],
    *,
    name: str | None = None,
    span_id: str | None = None,
    **agent_kwargs: Any,
) -> tuple[AgentState, LimitExceededError | None]: ...


@overload
async def run(
    agent: Agent,
    input: str | list[ChatMessage] | AgentState,
    limits: None = ...,
    *,
    name: str | None = None,
    span_id: str | None = None,
    **agent_kwargs: Any,
) -> AgentState: ...


async def run(
    agent: Agent,
    input: str | list[ChatMessage] | AgentState,
    limits: list[Limit] | None = None,
    *,
    name: str | None = None,
    span_id: str | None = None,
    **agent_kwargs: Any,
) -> AgentState | tuple[AgentState, LimitExceededError | None]:
    """Run an agent.

    The input messages(s) will be copied prior to running so are
    not modified in place.

    The agent's conversation is available only via the returned
    `AgentState` — it is not propagated back to the input. When calling
    `run()` from a solver, copy the returned state back into the
    `TaskState` (e.g. `state.messages = agent_state.messages` and
    `state.output = agent_state.output`) if the agent's conversation and
    output should be reflected in the sample (`as_solver()` does this
    automatically).

    Args:
        agent: Agent to run.
        input: Agent input (string, list of messages, or an `AgentState`).
        limits: List of limits to apply to the agent. A `LimitExceededError` whose
            limits were all passed here or entered inside the agent is caught and
            returned. An error that holds any other limit (e.g. a sample limit)
            propagates. When `limits` is None, no error is caught.
        name: Optional display name for the transcript entry. If not provided, the
            agent's name as defined in the registry will be used.
        span_id: Optional span ID for the agent span. If not provided, one is
            generated automatically.
        **agent_kwargs: Additional arguments to pass to agent.

    Returns:
        AgentState: Messages and generated output. This is all that is returned if no
            limits are supplied.
        LimitExceededError | None: If a limits list is supplied, a tuple is
            returned. If a limit was exceeded, the second value in the tuple is the
            exception instance, which lists every limit that raised in its `limits`. If no
            limit was exceeded, the second element is None.
    """
    # copy input so we don't mutate it in place
    input = copy(input)

    # resolve str
    if isinstance(input, str):
        input_messages: list[ChatMessage] = [
            ChatMessageUser(content=input, source="input")
        ]
    elif isinstance(input, list):
        input_messages = [
            message.model_copy(update=dict(source="input")) for message in input
        ]
    else:
        input_messages = [
            message.model_copy(update=dict(source="input"))
            for message in input.messages
        ]

    # create state
    state = AgentState(messages=input_messages)

    # run the agent with limits; without a limits list there is no way to
    # return a caught error, so nothing is caught
    with apply_limits(limits or [], catch_errors=limits is not None) as limit_scope:
        # run the agent
        agent_name = name or agent_display_name(agent)
        async with span(name=agent_name, type=AGENT_SPAN_TYPE, id=span_id):
            state = await agent(state, **agent_kwargs)

    # read the error after the block, so one raised by the exit check is returned
    if limits is not None:
        return state, limit_scope.limit_error
    else:
        return state
