"""A blank target is not an answer, so text scorers must not match it (#5525)."""

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai.scorer import CORRECT, INCORRECT, Scorer, Target, includes, match

SCORERS = [
    pytest.param(includes(), id="includes"),
    pytest.param(includes(ignore_case=False), id="includes-case"),
    pytest.param(match("begin"), id="match-begin"),
    pytest.param(match("end"), id="match-end"),
    pytest.param(match("any"), id="match-any"),
    pytest.param(match("exact"), id="match-exact"),
    pytest.param(match(numeric=True), id="match-numeric"),
]


@pytest.mark.parametrize("scorer", SCORERS)
@pytest.mark.parametrize("target", ["", "   ", "\n"])
@pytest.mark.parametrize("completion", ["wrong answer 42", ""])
async def test_blank_target_scores_incorrect(
    scorer: Scorer, target: str, completion: str
) -> None:
    result = await scorer(simple_task_state(model_output=completion), Target(target))

    assert result is not None
    assert result.text == INCORRECT
    # the completion is still reported, and an empty one is still tagged
    assert result.answer == completion
    assert result.reason == (None if completion else "no_response")


@pytest.mark.parametrize("scorer", SCORERS)
@pytest.mark.parametrize(
    "completion, expected", [("42", CORRECT), ("wrong answer", INCORRECT)]
)
async def test_blank_target_does_not_hide_a_real_one(
    scorer: Scorer, completion: str, expected: str
) -> None:
    state = simple_task_state(model_output=completion)
    result = await scorer(state, Target(["", "42"]))

    assert result is not None
    assert result.text == expected
