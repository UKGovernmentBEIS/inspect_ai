from pathlib import Path
from random import Random
from typing import Literal

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai import Task, eval, score
from inspect_ai._util.answer import answer_index
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalLog, read_eval_log
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.scorer import CORRECT, INCORRECT, NOANSWER, Target, choice
from inspect_ai.solver import multiple_choice


@pytest.mark.parametrize("log_format", ["eval", "json"])
@pytest.mark.parametrize(
    ("response", "target", "multiple_correct", "shuffle", "value", "reason"),
    [
        pytest.param("ANSWER: B", "B", False, False, CORRECT, None, id="single"),
        pytest.param("ANSWER: B, C", "A,B", True, True, CORRECT, None, id="shuffled"),
        pytest.param(
            "ANSWER: A, B",
            "A,B",
            False,
            False,
            INCORRECT,
            "invalid_response_format",
            id="invalid-single-answer",
        ),
        pytest.param("", "A", False, False, NOANSWER, "no_response", id="missing"),
    ],
)
def test_choice_score_after_log_roundtrip(
    tmp_path: Path,
    log_format: Literal["eval", "json"],
    response: str,
    target: str,
    multiple_correct: bool,
    shuffle: bool,
    value: str,
    reason: str | None,
) -> None:
    def run(score_during_eval: bool) -> EvalLog:
        model = get_model(
            "mockllm/model",
            custom_outputs=[ModelOutput.from_content("mockllm/model", response)],
        )
        task = Task(
            dataset=[
                Sample(
                    input="Pick the correct choices",
                    choices=["a", "b", "c"],
                    target=target,
                )
            ],
            solver=multiple_choice(
                multiple_correct=multiple_correct,
                shuffle=Random(4) if shuffle else False,
            ),
            scorer=choice(),
        )
        return eval(
            task,
            model=model,
            score=score_during_eval,
            log_dir=str(tmp_path),
            log_format=log_format,
        )[0]

    immediate = run(True)
    assert immediate.samples and immediate.samples[0].scores
    expected = immediate.samples[0].scores["choice"]
    assert expected.value == value
    assert expected.reason == reason

    deferred = score(read_eval_log(run(False).location), scorers=[choice()])
    assert deferred.samples and deferred.samples[0].scores
    assert deferred.samples[0].scores["choice"] == expected


@pytest.mark.anyio
async def test_score_single_letter():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: A",
        choices=["choice 1", "choice 2"],
    )
    state.choices.mark_choice(0, True)
    state.choices.mark_choice(1, False)

    result = await scorer(state, Target("A"))
    assert result.text == CORRECT
    assert result.answer == "A"
    assert result.explanation == "ANSWER: A"


@pytest.mark.anyio
async def test_score_multiple_letters():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: A, B",
        choices=["choice 1", "choice 2"],
    )
    state.choices.mark_choice(0, True)
    state.choices.mark_choice(1, True)

    result = await scorer(state, Target(["A", "B"]))
    assert result.text == CORRECT
    assert result.answer == "A, B"
    assert result.explanation == "ANSWER: A, B"


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["A,B", "A, B", "AB"])
async def test_score_multiple_letters_with_separators(target: str):
    # Targets for multi-answer questions are sometimes provided as a single
    # string with separators (e.g. "A,B" from a CSV column). Separator
    # characters must not be treated as answer letters.
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: A, B",
        choices=["choice 1", "choice 2", "choice 3"],
    )
    state.choices.mark_choice(0, True)
    state.choices.mark_choice(1, True)
    state.choices.mark_choice(2, False)

    result = await scorer(state, Target(target))
    assert result is not None
    assert result.text == CORRECT
    assert result.answer == "A, B"


@pytest.mark.anyio
async def test_score_multi_digit_choice_label():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: 10",
        choices=[f"choice {index}" for index in range(36)],
    )
    for index in range(36):
        state.choices.mark_choice(index, index == 35)

    result = await scorer(state, Target("10"))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_score_multiple_multi_digit_choice_labels():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: 10, 12",
        choices=[f"choice {index}" for index in range(40)],
    )
    for index in range(40):
        state.choices.mark_choice(index, index in (35, 37))

    result = await scorer(state, Target("10, 12"))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_score_mixed_letter_and_multi_digit_target():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: A, 10",
        choices=[f"choice {index}" for index in range(36)],
    )
    for index in range(36):
        state.choices.mark_choice(index, index in (0, 35))

    result = await scorer(state, Target("A,10"))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_score_target_beyond_choices_raises():
    # a "10" target resolves to index 35; with only 30 choices that is a
    # dataset error and must raise rather than silently score incorrect
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: 10",
        choices=[f"choice {index}" for index in range(30)],
    )
    for index in range(30):
        state.choices.mark_choice(index, index == 0)

    with pytest.raises(ValueError, match="beyond the task's 30 choices"):
        await scorer(state, Target("10"))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "target",
    [
        "No",  # alphanumeric, parseable as answer labels
        "The answer is 42.",  # free text, unparseable as answer labels
        "",  # empty
    ],
)
async def test_score_no_choices_raises(target: str):
    scorer = choice()
    state = simple_task_state(model_output="No", choices=[])

    with pytest.raises(
        ValueError, match="The choice scorer requires samples with choices"
    ):
        await scorer(state, Target(target))


@pytest.mark.anyio
async def test_score_no_selection_is_incorrect():
    scorer = choice()
    state = simple_task_state(model_output="I don't know", choices=["Paris", "Berlin"])

    result = await scorer(state, Target("A"))

    assert result is not None
    assert result.text == INCORRECT
    assert result.answer == ""
    assert result.explanation == "I don't know"


def test_answer_index_rejects_separators():
    # answer_index() should never silently return garbage indices for
    # separator characters -- it should raise so callers know to filter.
    with pytest.raises(ValueError):
        answer_index(",")
    with pytest.raises(ValueError):
        answer_index(" ")


def test_answer_index_zero_and_invalid_alpha():
    # "0" should raise ValueError rather than colliding with index 25 ("Z")
    with pytest.raises(ValueError, match="numeric choices start at 1"):
        answer_index("0")

    # Multi-character alpha should raise ValueError
    with pytest.raises(ValueError):
        answer_index("AB")


@pytest.mark.anyio
async def test_letter_incorrect_if_false_positives_found():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: A, B",
        choices=["choice 1", "choice 2"],
    )
    state.choices.mark_choice(0, True)
    state.choices.mark_choice(1, True)

    # Model generated B as an answer but not valid
    result = await scorer(state, Target("A"))
    assert result.text == INCORRECT
    assert result.answer == "A, B"
    assert result.explanation == "ANSWER: A, B"


@pytest.mark.anyio
async def test_letter_incorrect_if_missed_correct_answers():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: A",
        choices=["choice 1", "choice 2"],
    )
    state.choices.mark_choice(0, True)
    state.choices.mark_choice(1, False)

    # Model generated B as an answer but not valid
    result = await scorer(state, Target(["A", "B"]))
    assert result.text == INCORRECT
    assert result.answer == "A"
    assert result.explanation == "ANSWER: A"


@pytest.mark.anyio
async def test_score_shuffled_positions_letter():
    scorer = choice()
    state = simple_task_state(
        # "A" is the correct answer ("choice 3") as far as the model is concerned
        model_output="ANSWER: A",
        # Choices initially in order from Sample, Target below says "choice 3"
        # is correct
        choices=["choice 1", "choice 2", "choice 3"],
    )
    state.choices.shuffle(Random(4))
    state.choices.mark_choice(0, True)  # choice 3 because of shuffling
    state.choices.mark_choice(1, False)  # choice 2 because of shuffling
    state.choices.mark_choice(2, False)  # choice 1 because of shuffling

    # The target is based on unshuffled choices, choice corresponding to
    # "choice 3" is correct
    result = await scorer(state, Target(["C"]))
    assert result.text == CORRECT
    assert result.answer == "C"
    assert (
        result.explanation
        == "Choices were shuffled before generating a response, the following was sent to the model:\n\nA) choice 3\nB) choice 2\nC) choice 1\nShuffled answer:\nANSWER: A"
    )


@pytest.mark.anyio
async def test_correct_single_answer():
    scorer = choice()
    state = simple_task_state(model_output="ANSWERS: A", choices=["A"])
    state.choices.mark_choice(0, True)
    result = await scorer(state, Target(["A"]))

    assert result.text == CORRECT
    assert result.answer == "A"
    assert result.explanation == "ANSWERS: A"


@pytest.mark.anyio
async def test_correct_multiple_answers_one_incorrect():
    scorer = choice()
    state = simple_task_state(model_output="ANSWERS: ", choices=["A"])
    state.choices.mark_choice(0, False)
    result = await scorer(state, Target([""]))

    assert result.text == CORRECT
    assert result.answer == ""
    assert result.explanation == "ANSWERS: "


@pytest.mark.anyio
async def test_correct_multiple_answers_all_incorrect():
    scorer = choice()
    state = simple_task_state(model_output="ANSWERS: ", choices=["A", "B"])
    state.choices.mark_choice(0, False)
    state.choices.mark_choice(1, False)
    result = await scorer(state, Target(""))

    assert result.text == CORRECT
    assert result.answer == ""
    assert result.explanation == "ANSWERS: "


@pytest.mark.anyio
@pytest.mark.parametrize("completion", ["", "   "])
async def test_score_empty_completion_is_noanswer(completion: str):
    # the solver leaves choices unmarked when there is nothing to parse,
    # which the scorer reads the same as all-False
    scorer = choice()
    state = simple_task_state(model_output=completion, choices=["choice 1", "choice 2"])

    result = await scorer(state, Target("A"))

    assert result is not None
    assert result.text == NOANSWER
    assert result.reason == "no_response"
    assert result.answer == ""


@pytest.mark.anyio
@pytest.mark.parametrize("completion", ["", "   "])
async def test_score_empty_completion_with_empty_target_is_correct(completion: str):
    scorer = choice()
    state = simple_task_state(model_output=completion, choices=["choice 1", "choice 2"])

    result = await scorer(state, Target([]))

    assert result is not None
    assert result.text == CORRECT
    assert result.reason == "no_response"
    assert result.answer == ""


@pytest.mark.anyio
async def test_score_unparsable_completion_marks_format_reason():
    scorer = choice()
    state = simple_task_state(
        model_output="I think it is the second one, honestly.",
        choices=["choice 1", "choice 2"],
    )

    result = await scorer(state, Target("A"))

    assert result.text == INCORRECT
    assert result.reason == "invalid_response_format"
    assert result.answer == ""


@pytest.mark.anyio
async def test_score_selected_choices_carry_no_reason():
    scorer = choice()
    state = simple_task_state(
        model_output="ANSWER: B", choices=["choice 1", "choice 2"]
    )
    state.choices.mark_choice(0, False)
    state.choices.mark_choice(1, True)

    result = await scorer(state, Target("A"))

    assert result.text == INCORRECT
    assert result.reason is None
    assert result.answer == "B"

    state = simple_task_state(
        model_output="ANSWER: A", choices=["choice 1", "choice 2"]
    )
    state.choices.mark_choice(0, True)
    state.choices.mark_choice(1, False)

    result = await scorer(state, Target("A"))

    assert result.text == CORRECT
    assert result.reason is None


@pytest.mark.anyio
@pytest.mark.parametrize("completion", ["", "   "])
async def test_score_marked_choice_with_empty_completion_keeps_answer(
    completion: str,
):
    scorer = choice()
    state = simple_task_state(model_output=completion, choices=["choice 1", "choice 2"])
    state.choices.mark_choice(0, False)
    state.choices.mark_choice(1, True)

    result = await scorer(state, Target("A"))

    assert result is not None
    assert result.text == INCORRECT
    assert result.reason is None
    assert result.answer == "B"


def test_target_sequences():
    t_str = Target("A")
    assert len(t_str) == 1
    assert t_str[0] == "A"
    assert t_str.text == "A"

    t_list = Target(["A", "B"])
    assert len(t_list) == 2
    assert t_list[0] == "A"
    assert t_list[1] == "B"
    assert t_list.text == "AB"

    t_tuple = Target(("A", "B"))
    assert len(t_tuple) == 2
    assert t_tuple[0] == "A"
    assert t_tuple[1] == "B"
    assert t_tuple.text == "AB"

    t_target = Target(t_tuple)
    assert len(t_target) == 2
    assert t_target[0] == "A"
    assert t_target[1] == "B"
    assert t_target.text == "AB"
