import pytest
from rich.console import Console

from inspect_ai._display.core.results import task_scores
from inspect_ai.log._log import EvalMetric, EvalScore


@pytest.mark.parametrize("name", ["judge[en]", "judge[/bold]", "[red]judge"])
def test_task_scores_prints_bracketed_score_names_literally(name: str) -> None:
    """A score name is text: square brackets in it are not Rich markup."""
    score = EvalScore(
        name=name,
        scorer="match",
        metrics={"accuracy": EvalMetric(name="accuracy", value=1.0)},
    )
    console = Console(width=80, record=True, color_system=None)
    for row in task_scores([score]):
        console.print(row)

    assert name in console.export_text()
