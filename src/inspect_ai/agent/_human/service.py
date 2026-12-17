from collections.abc import Awaitable, Callable

import anyio

from inspect_ai.agent._human.commands.clock import clock_action_event
from inspect_ai.model import ModelOutput
from inspect_ai.util._sandbox import sandbox
from inspect_ai.util._sandbox.service import sandbox_service

from .._agent import AgentState
from .commands.command import HumanAgentCommand
from .state import HumanAgentState
from .view import HumanAgentView


async def run_human_agent_service(
    user: str | None,
    state: AgentState,
    commands: list[HumanAgentCommand],
    view: HumanAgentView | None,
    on_ready: Callable[[], Awaitable[None]] | None = None,
) -> AgentState:
    # initialise agent state
    instructions = "\n\n".join([message.text for message in state.messages]).strip()
    agent_state = HumanAgentState(instructions=instructions)

    # record that clock is stopped
    clock_action_event("stop", agent_state)

    # extract service methods from commands
    methods = {
        command.name: command.service(agent_state)
        for command in commands
        if "service" in command.contexts
    }

    # callback to check if task is completed (use this to periodically
    # update the view with the current state)
    def task_is_completed() -> bool:
        if view:
            view.update_state(agent_state)
        return agent_state.answer is not None

    # run the service
    async def run_service(started: anyio.Event | None) -> None:
        await sandbox_service(
            name="human_agent",
            methods=methods,
            until=task_is_completed,
            sandbox=sandbox(),
            user=user,
            started=started,
        )

    if on_ready is None:
        await run_service(None)
    else:
        started = anyio.Event()
        error: Exception | None = None
        async with anyio.create_task_group() as tg:

            async def start() -> None:
                nonlocal error
                try:
                    await run_service(started)
                except Exception as ex:
                    error = ex
                    tg.cancel_scope.cancel()

            tg.start_soon(start)
            await started.wait()
            try:
                await on_ready()
            except Exception as ex:
                # raised below rather than out of the group, which would
                # wrap it in an ExceptionGroup
                error = ex
                tg.cancel_scope.cancel()

        if error is not None:
            raise error

    # set the answer if we have one
    if agent_state.answer is not None:
        state.output = ModelOutput.from_content("human_agent", agent_state.answer)

    # return state
    return state
