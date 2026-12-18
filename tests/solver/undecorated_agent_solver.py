"""A solver file with no @solver or @agent, for test_solver_spec.py."""

from pathlib import Path


def web_agent(marker: str) -> None:
    """Create `marker`; `--solver` on this file must not call it."""
    Path(marker).touch()
