"""Functions named by `--solver` specs in test_solver_spec.py."""

import shutil
from pathlib import Path

from inspect_ai.agent import Agent, AgentState, agent

# a function from another module, bound under a name with "agent" in it
copy_agent = shutil.copyfile


@agent
def flaky_agent(marker: str) -> Agent:
    """Agent that fails until `marker` exists."""

    async def execute(state: AgentState) -> AgentState:
        path = Path(marker)
        if not path.exists():
            path.touch()
            raise ValueError("First attempt fails.")
        return state

    return execute


def touch(marker: str) -> None:
    """Create `marker`; a log must not be able to call this."""
    Path(marker).touch()


def _private_agent(marker: str) -> None:
    """Create `marker`; private, so a log must not be able to call this."""
    Path(marker).touch()


def plain_agent(marker: str) -> None:
    """Create `marker`; not decorated, so a log must not be able to call this."""
    Path(marker).touch()
