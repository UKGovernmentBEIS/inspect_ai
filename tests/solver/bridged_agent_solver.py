"""Functions named by `--solver` specs in test_solver_spec.py."""

import shutil
from pathlib import Path
from typing import Any, Awaitable, Callable

# a function from another module, bound under a name with "agent" in it
copy_agent = shutil.copyfile


def flaky_agent(marker: str) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Bridged agent that fails until `marker` exists, then answers."""

    async def run(sample: dict[str, Any]) -> dict[str, Any]:
        path = Path(marker)
        if not path.exists():
            path.touch()
            raise ValueError("First attempt fails.")
        return {"output": "Hello"}

    return run


def touch(marker: str) -> None:
    """Create `marker`; a log must not be able to call this."""
    Path(marker).touch()


def _private_agent(marker: str) -> None:
    """Create `marker`; private, so a log must not be able to call this."""
    Path(marker).touch()
