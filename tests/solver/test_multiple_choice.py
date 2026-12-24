import time
from pathlib import Path
from random import Random
from typing import Any, cast

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai import Task, eval
from inspect_ai._util.answer import answer_character
from inspect_ai.dataset._dataset import MemoryDataset, Sample
from inspect_ai.model import ChatMessageAssistant, ChatMessageUser, ModelOutput
from inspect_ai.model._model import get_model
from inspect_ai.scorer._choice import choice
from inspect_ai.scorer._metric import CORRECT, INCORRECT
from inspect_ai.scorer._target import Target
from inspect_ai.solver import MultipleChoiceTemplate, TaskState, multiple_choice
from inspect_ai.solver._task_state import Choice, Choices


async def generate(state: TaskState, **kwargs: Any) -> TaskState:
    state.messages.append(ChatMessageAssistant(content="ANSWER: A"))
    state.output = ModelOutput.from_content(model="model", content="ANSWER: A")
    return state


def generate_for_multiple_correct(answers: str):
    async def generate(state: TaskState, **kwargs: Any) -> TaskState:
        state.messages.append(ChatMessageAssistant(content=answers))
        state.output = ModelOutput.from_content(model="model", content=answers)
        return state

    return generate


@pytest.mark.anyio
async def test_raises_exception_if_no_choices():
    solver = multiple_choice()
    state = simple_task_state()
    with pytest.raises(
        ValueError, match="The multiple_choice solver requires samples with choices"
    ):
        await solver(state=state, generate=generate)


@pytest.mark.anyio
async def test_single_multiple_choice():
    solver = multiple_choice()
    state = simple_task_state(
        choices=["only one choice here"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert new_state.output.completion == "ANSWER: A"
    assert new_state.user_prompt.text == MultipleChoiceTemplate.SINGLE_ANSWER.format(
        letters="A", question="What's the answer?", choices="A) only one choice here"
    )
    assert new_state.choices[0].correct is True


@pytest.mark.anyio
async def test_maps_choices_without_shuffling():
    solver = multiple_choice()
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert new_state.messages[-1].content == "ANSWER: A"
    assert new_state.user_prompt.text == MultipleChoiceTemplate.SINGLE_ANSWER.format(
        letters="A,B,C",
        question="What's the answer?",
        choices="A) choice 1\nB) choice 2\nC) choice 3",
    )
    assert [choice.correct for choice in new_state.choices] == [
        True,
        False,
        False,
    ]


def test_more_than_26_choices():
    dataset = MemoryDataset(
        samples=[
            Sample(
                input="Please make the right choice",
                choices=[chr(i) for i in range(ord("A"), ord("Z") + 1)]
                + [str(i) for i in range(1, 10)],
                target="5",
            )
        ]
    )
    dataset.shuffle_choices(seed=42)
    task = Task(dataset=dataset, solver=multiple_choice(), scorer=choice())
    log = eval(
        task,
        model=get_model(
            "mockllm/model",
            custom_outputs=[ModelOutput.from_content("mockllm/model", "ANSWER: Q")],
        ),
    )[0]
    assert log.status == "success"
    assert log.results
    assert log.results.scores[0].metrics["accuracy"].value == 1.0


@pytest.mark.anyio
async def test_custom_template():
    solver = multiple_choice(template="Do this thing: {question} {choices}")
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert new_state.messages[-1].content == "ANSWER: A"

    assert (
        new_state.user_prompt.text
        == "Do this thing: What's the answer? A) choice 1\nB) choice 2\nC) choice 3"
    )


@pytest.mark.anyio
async def test_trailing_punctuation_whitespace():
    async def generate_trailing_punctuation(
        state: TaskState, **kwargs: Any
    ) -> TaskState:
        state.messages.append(ChatMessageAssistant(content="ANSWER: A. \n"))
        state.output = ModelOutput.from_content(model="model", content="ANSWER: A. \n")
        return state

    solver = multiple_choice()
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate_trailing_punctuation)

    assert new_state.output.completion == "ANSWER: A. \n"
    assert choices_marked_correct(new_state.choices) == {"choice 1"}


@pytest.mark.anyio
async def test_multiple_trailing_punctuation_whitespace():
    async def generate_1(state: TaskState, **kwargs: Any) -> TaskState:
        state.messages.append(ChatMessageAssistant(content="ANSWER: A, C. \n"))
        state.output = ModelOutput.from_content(
            model="model", content="ANSWER: A, C. \n"
        )
        return state

    async def generate_2(state: TaskState, **kwargs: Any) -> TaskState:
        state.messages.append(ChatMessageAssistant(content="ANSWER: A and C. \n"))
        state.output = ModelOutput.from_content(
            model="model", content="ANSWER: A and C. \n"
        )
        return state

    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state1 = await solver(state=state, generate=generate_1)
    new_state2 = await solver(state=state, generate=generate_2)

    assert choices_marked_correct(new_state1.choices) == {"choice 1", "choice 3"}
    assert choices_marked_correct(new_state2.choices) == {"choice 1", "choice 3"}


@pytest.mark.anyio
async def test_custom_template_raises_with_missing_fields():
    with pytest.raises(
        ValueError,
        match="The template must contain '{question}' and '{choices}' placeholders for string substitution.",
    ):
        multiple_choice(template="This template lacks substance")


@pytest.mark.anyio
async def test_can_shuffle_choices_when_calling_the_model():
    async def generate_shuffled(state: TaskState, **kwargs: Any):
        # Ensure that the choices are shuffled before we call the model
        assert "A) choice 3" in state.user_prompt.text
        assert "B) choice 2" in state.user_prompt.text
        assert "C) choice 1" in state.user_prompt.text
        return await generate(state=state)

    solver = multiple_choice(shuffle=Random(4))
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate_shuffled)

    assert new_state.output.completion == "ANSWER: C"
    assert new_state.messages[-1].content == "ANSWER: C"

    assert new_state.user_prompt.text == MultipleChoiceTemplate.SINGLE_ANSWER.format(
        letters="A,B,C",
        question="What's the answer?",
        choices="A) choice 1\nB) choice 2\nC) choice 3",
    )

    assert new_state.choices[0] == Choice(
        value="choice 3", correct=True, original_position=2
    )

    assert new_state.choices[1] == Choice(
        value="choice 2", correct=False, original_position=1
    )

    assert new_state.choices[2] == Choice(
        value="choice 1", correct=False, original_position=0
    )


@pytest.mark.anyio
async def test_multiple_correct():
    generate = generate_for_multiple_correct(answers="ANSWER: AB")
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert new_state.output.completion == "ANSWER: AB"
    assert new_state.user_prompt.text == MultipleChoiceTemplate.MULTIPLE_ANSWER.format(
        letters="A,B,C",
        question="What's the answer?",
        choices="A) choice 1\nB) choice 2\nC) choice 3",
    )

    assert new_state.choices[0] == Choice(
        value="choice 1", correct=True, original_position=0
    )

    assert new_state.choices[1] == Choice(
        value="choice 2", correct=True, original_position=1
    )

    assert new_state.choices[2] == Choice(
        value="choice 3", correct=False, original_position=2
    )


@pytest.mark.anyio
async def test_multiple_correct_model_generated_commas():
    generate = generate_for_multiple_correct(answers="ANSWER: B, C")
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert new_state.output.completion == "ANSWER: B, C"
    assert new_state.user_prompt.text == MultipleChoiceTemplate.MULTIPLE_ANSWER.format(
        letters="A,B,C",
        question="What's the answer?",
        choices="A) choice 1\nB) choice 2\nC) choice 3",
    )

    assert new_state.choices[0] == Choice(
        value="choice 1", correct=False, original_position=0
    )

    assert new_state.choices[1] == Choice(
        value="choice 2", correct=True, original_position=1
    )

    assert new_state.choices[2] == Choice(
        value="choice 3", correct=True, original_position=2
    )


@pytest.mark.anyio
async def test_multiple_shuffled_answers_one_answer():
    # Given the shuffling before calling generate, the actual answer is actually A
    actual_generate = generate_for_multiple_correct(answers="ANSWER: C")

    async def generate_shuffled(state: TaskState, **kwargs: Any):
        # Ensure that the choices are shuffled before we call the model
        assert "A) choice 3" in state.user_prompt.text
        assert "B) choice 2" in state.user_prompt.text
        assert "C) choice 1" in state.user_prompt.text
        return await actual_generate(state=state)

    solver = multiple_choice(multiple_correct=True, shuffle=Random(4))
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate_shuffled)

    assert new_state.output.completion == "ANSWER: A"
    assert new_state.messages[-1].content == "ANSWER: A"
    assert new_state.user_prompt.text == MultipleChoiceTemplate.MULTIPLE_ANSWER.format(
        letters="A,B,C",
        question="What's the answer?",
        choices="A) choice 1\nB) choice 2\nC) choice 3",
    )

    assert new_state.choices[0] == Choice(
        value="choice 3", correct=False, original_position=2
    )

    assert new_state.choices[1] == Choice(
        value="choice 2", correct=False, original_position=1
    )

    assert new_state.choices[2] == Choice(
        value="choice 1", correct=True, original_position=0
    )


@pytest.mark.anyio
async def test_multiple_shuffled_answers_more():
    # Given the shuffling before calling generate, the actual answers are B, C
    actual_generate = generate_for_multiple_correct(answers="ANSWER: A, D")

    async def generate_shuffled(state: TaskState, **kwargs: Any):
        # Ensure that the choices are shuffled before we call the model
        assert "A) choice 3" in state.user_prompt.text
        assert "B) choice 1" in state.user_prompt.text
        assert "C) choice 4" in state.user_prompt.text
        assert "D) choice 2" in state.user_prompt.text
        return await actual_generate(state=state)

    solver = multiple_choice(multiple_correct=True, shuffle=Random(4))
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate_shuffled)
    assert new_state.output.completion == "ANSWER: B, C"
    assert new_state.messages[-1].content == "ANSWER: B, C"
    assert new_state.user_prompt.text == MultipleChoiceTemplate.MULTIPLE_ANSWER.format(
        letters="A,B,C,D",
        question="What's the answer?",
        choices="A) choice 1\nB) choice 2\nC) choice 3\nD) choice 4",
    )

    assert new_state.choices[0] == Choice(
        value="choice 3", correct=True, original_position=2
    )

    assert new_state.choices[1] == Choice(
        value="choice 1", correct=False, original_position=0
    )

    assert new_state.choices[2] == Choice(
        value="choice 4", correct=False, original_position=3
    )

    assert new_state.choices[3] == Choice(
        value="choice 2", correct=True, original_position=1
    )


cot_complex = """
Let's approach this step-by-step:

1. First, we need to understand that the question is about what happens after fertilization has occurred. The sperm has already been injected into the egg, so we're dealing with post-fertilization issues.

2. Option B can be eliminated immediately because it talks about sperm binding to the egg, which has already happened in this scenario.

3. Option C is not correct because chromosomal recombination typically occurs during meiosis, which happens when gametes (sperm and egg) are formed, not after fertilization.

4. Now we're left with options A and D. Let's consider each:

   A) Epistatic interactions refer to how genes interact with each other. While this could potentially cause issues, it's not likely to be the main cause of zygote mortality.

   D) Chromosomal incompatibilities leading to failure of meiosis is more likely to be the main cause of zygote mortality.

5. Here's why D is the most probable answer:
   - Even though both species have the same number of chromosomes, the chromosomes themselves may be structurally different.
   - These structural differences can lead to problems during cell division.
   - The first cell division after fertilization is crucial for embryo development.
   - If the chromosomes can't properly align or separate due to incompatibilities, it would lead to cell division failure and subsequent death of the zygote.

6. While epistatic interactions (option A) could potentially cause issues later in development, chromosomal incompatibilities (option D) would cause problems immediately and be more likely to result in early zygote mortality.

Therefore, the most likely main cause of zygote mortality in this scenario would be chromosomal incompatibilities.

ANSWER: D"""


@pytest.mark.anyio
async def test_cot_complex_text():
    # Tests and end to end multiple choice generate and score
    # with a real cot response that can trick our answer parsing

    solver = multiple_choice()
    state = simple_task_state(
        choices=["A", "B", "C", "D"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    async def generate_cot_text(state: TaskState, **kwargs: Any) -> TaskState:
        state.messages.append(ChatMessageAssistant(content=cot_complex))
        state.output = ModelOutput.from_content(model="model", content=cot_complex)
        return state

    new_state = await solver(state=state, generate=generate_cot_text)

    scorer = choice()
    result = await scorer(new_state, Target("D"))
    print(vars(result))

    assert result.value == CORRECT
    assert result.answer == "D"


@pytest.mark.anyio
async def test_lowercase_answer_letter():
    # Regex is case-insensitive so a lowercase "ANSWER: b" should be accepted
    generate = generate_for_multiple_correct(answers="ANSWER: b")
    solver = multiple_choice()
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert choices_marked_correct(new_state.choices) == {"choice 2"}


@pytest.mark.anyio
async def test_multiple_correct_lowercase_answer_letters():
    generate = generate_for_multiple_correct(answers="ANSWER: a, c")
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert choices_marked_correct(new_state.choices) == {"choice 1", "choice 3"}


@pytest.mark.anyio
async def test_cot_last_answer_line_wins():
    # The CoT template instructs "the LAST line of your response should be
    # ANSWER: $LETTER". An earlier line that happens to start with "Answer:"
    # (natural CoT phrasing) must not shadow the final answer line.
    cot_output = (
        "Let me think step by step.\n"
        "Answer: this question asks which option is correct\n"
        "Working through the options...\n"
        "ANSWER: B"
    )
    generate = generate_for_multiple_correct(answers=cot_output)
    solver = multiple_choice(cot=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert choices_marked_correct(new_state.choices) == {"choice 2"}


@pytest.mark.parametrize(
    "earlier_answer",
    ["ANSWER: B", "Answer: this question asks which option is correct", "ANSWER: none"],
)
@pytest.mark.parametrize(
    "final_template",
    [
        "**ANSWER: {answer}**",
        "Final ANSWER: {answer}",
        "  ANSWER: {answer}",
        "$ANSWER: {answer}$",
        "  **Final Answer: {answer}**",
        "Final $ANSWER: {answer}$",
        "\t__ANSWER: {answer}__",
        "`ANSWER: {answer}`",
        "$$ANSWER: {answer}$$",
        "*Answer: {answer}*",
    ],
)
@pytest.mark.parametrize("multiple_correct", [False, True])
async def test_revised_final_answer_wins(
    earlier_answer: str, final_template: str, multiple_correct: bool
) -> None:
    answer = "A, C" if multiple_correct else "C"
    completion = (
        f"{earlier_answer}\nLet me reconsider.\n{final_template.format(answer=answer)}"
    )
    state = simple_task_state(
        choices=["Berlin", "Madrid", "Paris", "Rome"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await multiple_choice(cot=True, multiple_correct=multiple_correct)(
        state=state, generate=generate_for_multiple_correct(completion)
    )

    assert choices_marked_correct(new_state.choices) == (
        {"Berlin", "Paris"} if multiple_correct else {"Paris"}
    )
    score = await choice()(new_state, Target(answer))
    assert score is not None and score.value == CORRECT
    draft_score = await choice()(new_state, Target("B"))
    assert draft_score is not None and draft_score.value == INCORRECT


@pytest.mark.parametrize(
    ("completion", "expected"),
    [
        ("The correct answer: C.", {"Paris"}),  # legacy fallback without a strict line
        ("**ANSWER: B**\nANSWER: C", {"Paris"}),
        ("ANSWER: B\n**ANSWER: C**\nANSWER: D", {"Rome"}),
        ("ANSWER: B\nFinal ANSWER: C\nFinal ANSWER: D", {"Rome"}),
        ("ANSWER: B\nFinal ANSWER: none", set()),
        ("ANSWER: B\n**ANSWER: C, D**", set()),
        ("ANSWER: B\n  ANSWER: C) Paris", {"Paris"}),
    ],
)
async def test_final_answer_preserves_order_and_validation(
    completion: str, expected: set[str]
) -> None:
    state = simple_task_state(
        choices=["Berlin", "Madrid", "Paris", "Rome"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await multiple_choice(cot=True)(
        state=state, generate=generate_for_multiple_correct(completion)
    )
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.parametrize(
    "completion",
    [
        "ANSWER: C\nThe other student wrote ANSWER: B.",
        "ANSWER: C\nRationale: My initial ANSWER: B was wrong.",
        "ANSWER: C. Another ANSWER: B.",
        "ANSWER: C\r\nThey wrote **ANSWER: B**",
        "ANSWER: C\nMy final ANSWER: B.",
        "ANSWER: $C\n$\nThey wrote $ANSWER: B$.",
        "ANSWER: **C\n**\nThey wrote **ANSWER: B**.",
        "ANSWER: C\n> ANSWER: B",
        "ANSWER: B\n**ANSWER: C**\nThey wrote ANSWER: B.",
        "ANSWER: B\n**ANSWER: C**\nThey wrote **ANSWER: B**.",
        "ANSWER: B\n$ANSWER: C$\nThey wrote $ANSWER: B$.",
        "ANSWER: B\nThey wrote ANSWER: A.\nFinal ANSWER: C",
    ],
)
async def test_inline_mention_does_not_override_answer_line(
    completion: str, multiple_correct: bool
) -> None:
    state = simple_task_state(
        choices=["Berlin", "Madrid", "Paris"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    result = await multiple_choice(cot=True, multiple_correct=multiple_correct)(
        state=state, generate=generate_for_multiple_correct(completion)
    )
    assert choices_marked_correct(result.choices) == {"Paris"}
    for target, expected in (("C", CORRECT), ("B", INCORRECT)):
        score = await choice()(result, Target(target))
        assert score is not None and score.value == expected


@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.parametrize(
    "final_answer",
    [
        "**ANSWER: A/C**",
        "$ANSWER: A/C$",
        "ANSWER: $A$, $C\n$",
        "ANSWER: **A**, **C\n**",
        "ANSWER: $A$, $C\r\n  $",
        "ANSWER: **A**, **C\r\n  **",
    ],
)
@pytest.mark.parametrize("prefix", ["", "ANSWER: B\n"])
@pytest.mark.anyio
async def test_revised_final_answer_validates_separated_choices(
    prefix: str,
    multiple_correct: bool,
    final_answer: str,
) -> None:
    state = simple_task_state(
        choices=["Berlin", "Madrid", "Paris"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await multiple_choice(cot=True, multiple_correct=multiple_correct)(
        state=state,
        generate=generate_for_multiple_correct(prefix + final_answer),
    )

    assert choices_marked_correct(new_state.choices) == (
        {"Berlin", "Paris"} if multiple_correct else set()
    )
    for target in ("A", "B"):
        score = await choice()(new_state, Target(target))
        assert score is not None and score.value == INCORRECT
    if multiple_correct:
        score = await choice()(new_state, Target("A, C"))
        assert score is not None and score.value == CORRECT


@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.parametrize("marker", ["$", "**"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("suffix", ["", "They wrote ANSWER: B."])
@pytest.mark.parametrize("prefix", ["", "ANSWER: B\n"])
async def test_opening_marker_wrap_preserves_choice_list(
    multiple_correct: bool, marker: str, newline: str, suffix: str, prefix: str
) -> None:
    completion = f"{prefix}ANSWER: {marker}A{marker}, {marker}{newline}C{marker}"
    if suffix:
        completion += newline + suffix
    state = simple_task_state(
        choices=["Berlin", "Madrid", "Paris"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    result = await multiple_choice(cot=True, multiple_correct=multiple_correct)(
        state=state, generate=generate_for_multiple_correct(completion)
    )
    assert choices_marked_correct(result.choices) == (
        {"Berlin", "Paris"} if multiple_correct else set()
    )
    for target in ("A", "B"):
        score = await choice()(result, Target(target))
        assert score is not None and score.value == INCORRECT
    if multiple_correct:
        score = await choice()(result, Target("A, C"))
        assert score is not None and score.value == CORRECT


@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.parametrize(
    ("completion", "expected"),
    [
        ("ANSWER: $\nA$, **\nC\n**", {"A", "C"}),
        ("ANSWER: $A$, ** \r\n  C**. Another ANSWER: B.", {"A", "C"}),
        ("ANSWER: $A$, $\nC$ / **B**", {"A", "B", "C"}),
        ("ANSWER: $A$ / $\nC$", {"A", "C"}),
        ("ANSWER: $A$, $\nC$, **\nB**", {"A", "B", "C"}),
        ("ANSWER: **A**, $\nZ$", set()),
        ("ANSWER: $\nC$\nThey wrote $ANSWER: B$.", {"C"}),
        ("ANSWER: $A$, $\n12$", {"A", "12"}),
    ],
)
async def test_opening_marker_wrap_boundary_cases(
    multiple_correct: bool, completion: str, expected: set[str]
) -> None:
    # The invalid Z example has only three choices; the numeric example
    # intentionally crosses the alphabetic/numeric choice boundary.
    choice_count = 38 if "12" in expected else 3
    choices = [answer_character(i) for i in range(choice_count)]
    state = simple_task_state(
        choices=choices,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    result = await multiple_choice(cot=True, multiple_correct=multiple_correct)(
        state=state, generate=generate_for_multiple_correct(completion)
    )
    assert choices_marked_correct(result.choices) == (
        expected if multiple_correct or len(expected) == 1 else set()
    )


@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.parametrize("marker", ["$", "**"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("punctuation", ["!", "?"])
async def test_opening_marker_wrap_with_punctuation(
    multiple_correct: bool, marker: str, newline: str, punctuation: str
) -> None:
    completion = (
        f"ANSWER:{newline}{marker}A{marker}, {marker}{newline}C{marker}"
        f"{punctuation}{newline}They wrote ANSWER: B."
    )
    state = simple_task_state(
        choices=["A", "B", "C"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    result = await multiple_choice(cot=True, multiple_correct=multiple_correct)(
        state=state, generate=generate_for_multiple_correct(completion)
    )
    assert choices_marked_correct(result.choices) == (
        {"A", "C"} if multiple_correct else set()
    )
    score = await choice()(result, Target("A"))
    assert score is not None and score.value == INCORRECT


@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.parametrize(
    "revision",
    [
        "  ANSWER: $A$, $\nC$",
        "FINAL ANSWER: **A**, **\nC**",
        "**ANSWER: $A$, $\nC$**",
        "$ANSWER: **A**, **\nC**$",
        "ANSWER: $A$, $\nC$ (both)",
    ],
)
@pytest.mark.parametrize("later_revision", [False, True])
async def test_opening_marker_wrap_preserves_revision_precedence(
    multiple_correct: bool, revision: str, later_revision: bool
) -> None:
    completion = f"ANSWER: B\n{revision}\nThey wrote ANSWER: B."
    if later_revision:
        completion += "\nANSWER: D"
    state = simple_task_state(
        choices=["A", "B", "C", "D"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    result = await multiple_choice(cot=True, multiple_correct=multiple_correct)(
        state=state, generate=generate_for_multiple_correct(completion)
    )
    assert choices_marked_correct(result.choices) == (
        {"D"} if later_revision else ({"A", "C"} if multiple_correct else set())
    )


def test_revised_final_answer_eval_scores(tmp_path: Path) -> None:
    completion = "ANSWER: B\nLet me reconsider.\n**ANSWER: C**"
    task = Task(
        dataset=[
            Sample(
                input="Which city?",
                choices=["Berlin", "Madrid", "Paris"],
                target=target,
            )
            for target in ["C", "B"]
        ],
        solver=multiple_choice(cot=True),
        scorer=choice(),
    )
    log = eval(
        task,
        model=get_model(
            "mockllm/model",
            custom_outputs=[ModelOutput.from_content("mockllm/model", completion)] * 2,
        ),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success"
    assert log.samples
    assert [
        sample.scores["choice"].value for sample in log.samples if sample.scores
    ] == [
        CORRECT,
        INCORRECT,
    ]


@pytest.mark.anyio
async def test_multiple_correct_comma_and():
    # "A, B and C" is the most common natural-language list format
    generate = generate_for_multiple_correct(answers="ANSWER: A, B and C")
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert choices_marked_correct(new_state.choices) == {
        "choice 1",
        "choice 2",
        "choice 3",
    }


@pytest.mark.anyio
async def test_multiple_correct_oxford_comma():
    # "A, B, and C" uses an Oxford comma
    generate = generate_for_multiple_correct(answers="ANSWER: A, B, and C")
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert choices_marked_correct(new_state.choices) == {
        "choice 1",
        "choice 2",
        "choice 3",
    }


@pytest.mark.anyio
async def test_multiple_correct_trailing_comma():
    generate = generate_for_multiple_correct(answers="ANSWER: A, C,")
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert choices_marked_correct(new_state.choices) == {
        "choice 1",
        "choice 3",
    }


@pytest.mark.anyio
async def test_single_choice_trailing_comma():
    generate = generate_for_multiple_correct(answers="ANSWER: A,")
    solver = multiple_choice()
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate)

    assert choices_marked_correct(new_state.choices) == {"choice 1"}


@pytest.mark.parametrize(
    "answer",
    [
        "ANSWER: $B$",
        "ANSWER: **B**",
        "ANSWER: (B)",
        "ANSWER: (B)\n\nExplanation: Paris is the answer.",
        "ANSWER: $B$.",
        "ANSWER: **B**.",
    ],
)
@pytest.mark.anyio
async def test_answer_letter_with_latex_or_markdown_decoration(answer: str):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice()
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == {"choice 2"}


@pytest.mark.parametrize(
    "answer",
    [
        "ANSWER: $A$, $B$",
        "ANSWER: **A**, **B**",
        "ANSWER: (A), (B)",
        "ANSWER: $A, B$",
    ],
)
@pytest.mark.anyio
async def test_multiple_correct_with_latex_or_markdown_decoration(answer: str):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == {"choice 1", "choice 2"}


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("ANSWER: A * B", {"choice 1"}),
        ("ANSWER: A$B", {"choice 1"}),
        ("ANSWER: **A", set()),
    ],
)
@pytest.mark.anyio
async def test_malformed_answer_wrappers_preserve_fallback_behavior(
    answer: str, expected: set[str]
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("ANSWER:" + " " * 50_000 + "!", set()),
        ("ANSWER: A" + " " * 50_000 + "!", {"choice 1"}),
        ("ANSWER:" + " \t" * 50_000 + "!", set()),
        ("$a" + " " * 50_000 + "!\nANSWER: B", {"choice 2"}),
        ("**a" + " " * 50_000 + "!\nANSWER: B", {"choice 2"}),
        ("ANSWER: B\nANSWER: \n", set()),
        ("ANSWER: \nA!", set()),
        # a run after the second label: 5s at n=20,000 with a non-possessive run
        ("ANSWER: A/B" + " " * 20_000 + "!", set()),
        ("ANSWER: A/B" + " " * 20_000 + "x", {"choice 1"}),
        ("ANSWER: A" + " " * 20_000 + "/B" + " " * 20_000 + "x", {"choice 1"}),
    ],
)
@pytest.mark.anyio
async def test_answer_parsing_is_linear_on_long_whitespace_runs(
    answer: str, expected: set[str]
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice()
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    start = time.perf_counter()
    new_state = await solver(state=state, generate=generate)
    assert time.perf_counter() - start < 1.0
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    ("answer", "multiple_correct", "expected"),
    [
        ("ANSWER: B) Paris", False, {"choice 2"}),
        ("ANSWER: B (I think)", False, {"choice 2"}),
        ("ANSWER: B (I)", False, {"choice 2"}),
        ("ANSWER: B (Paris).", False, {"choice 2"}),
        ("ANSWER: A, B (both)", True, {"choice 1", "choice 2"}),
    ],
)
@pytest.mark.anyio
async def test_answer_with_trailing_text(
    answer: str, multiple_correct: bool, expected: set[str]
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    "answer",
    [
        "ANSWER: A/B",
        "ANSWER: A / B",
        "ANSWER: A & B",
        "ANSWER: A; B",
        "ANSWER: A + B",
        "ANSWER: A | B",
        "ANSWER: A/B\n\nBoth seem plausible.",
        "ANSWER: A/B.",
        "ANSWER: A/B\r\n",
        "**ANSWER: A/B**",
        "**ANSWER: A & B**.",
        "ANSWER: A/B,",
        "ANSWER: A / B)",
        "ANSWER: A/B`",
    ],
)
@pytest.mark.anyio
async def test_hedged_answer_marks_no_choice(answer: str):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice()
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == set()

    result = await choice()(new_state, Target("A"))
    assert result is not None
    assert result.value == INCORRECT


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("ANSWER: A/B", {"choice 1", "choice 2"}),
        ("ANSWER: A & C", {"choice 1", "choice 3"}),
        ("ANSWER: A; B; C", {"choice 1", "choice 2", "choice 3"}),
        ("ANSWER: A + C", {"choice 1", "choice 3"}),
        ("**ANSWER: A/B**", {"choice 1", "choice 2"}),
    ],
)
@pytest.mark.anyio
async def test_multiple_correct_reads_every_separated_choice(
    answer: str, expected: set[str]
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    "answer",
    [
        # text after the separator is an explanation, not a second answer
        "ANSWER: B; it is the capital",
        "ANSWER: B / Paris",
        "ANSWER: B/I think",
        "ANSWER: B; a reasonable guess",
        "ANSWER: B; A is a distractor",
        "**ANSWER: B / Paris**",
        # a token that is not one of the choices is text, not a second answer
        "ANSWER: B / 42",
        "ANSWER: B | 42",
        "ANSWER: B; 3",
        "ANSWER: B / x",
        "ANSWER: B / z.",
        "ANSWER: B | T",
        "ANSWER: B; I",
        "ANSWER: B & D",
        # the same choice twice is one answer
        "ANSWER: B/b",
    ],
)
@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.anyio
async def test_separator_followed_by_explanation_keeps_answer(
    answer: str, multiple_correct: bool
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == {"choice 2"}


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("ANSWER: A/B/C, D", {"choice 1", "choice 2", "choice 3", "choice 4"}),
        ("ANSWER: A/B/C and D", {"choice 1", "choice 2", "choice 3", "choice 4"}),
        ("ANSWER: A/B, C", {"choice 1", "choice 2", "choice 3"}),
        ("ANSWER: A & B or D.", {"choice 1", "choice 2", "choice 4"}),
        ("ANSWER: A/B/C, and D", {"choice 1", "choice 2", "choice 3", "choice 4"}),
        ("ANSWER: A/B, and C", {"choice 1", "choice 2", "choice 3"}),
        ("ANSWER: A/B, or C.", {"choice 1", "choice 2", "choice 3"}),
        ("ANSWER: A/B, and C, and D", {"choice 1", "choice 2", "choice 3", "choice 4"}),
        # words after the list are an explanation
        ("ANSWER: A/B, because both hold", {"choice 1", "choice 2"}),
        ("ANSWER: A/B, and that is final", {"choice 1", "choice 2"}),
        ("ANSWER: A/B, or so", {"choice 1", "choice 2"}),
    ],
)
@pytest.mark.anyio
async def test_multiple_correct_reads_the_complete_separated_list(
    answer: str, expected: set[str]
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    "answer",
    [
        # a list that cannot be read in full gets no credit
        "ANSWER: A/B/C, D is wrong",
        "ANSWER: A/B, C is wrong",
        "ANSWER: A/B/C/E",
        "ANSWER: A/B, E",
        "ANSWER: B / A and C are wrong",
        "ANSWER: A/B, and C is also possible",
        "ANSWER: A/B, or C is also possible",
        "ANSWER: A/B,and C is also possible",
        "ANSWER: A/B, AND C is also possible",
        "ANSWER: A/B, and C, and D is wrong",
        # a list is not one answer
        "ANSWER: A/B/C, D",
        "ANSWER: A/B/C and D",
    ],
)
@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.anyio
async def test_partially_read_list_gets_no_credit(answer: str, multiple_correct: bool):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    result = await choice()(new_state, Target(["A", "B"]))
    assert result is not None
    assert result.value == INCORRECT


@pytest.mark.parametrize(
    "answer",
    [
        # a label in the list is followed by more text: no choice is marked,
        # not the labels read before it (`B / A and C are wrong` read B before)
        "ANSWER: B / A and C are wrong",
        "ANSWER: A/B, C is wrong",
        "ANSWER: A/B, and C is also possible",
        "ANSWER: A/B, or C is also possible",
        "ANSWER: A/B, and C, and D is wrong",
    ],
)
@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.anyio
async def test_list_followed_by_more_text_marks_no_choice(
    answer: str, multiple_correct: bool
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=["choice 1", "choice 2", "choice 3", "choice 4"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == set()


@pytest.mark.parametrize(
    ("answer", "multiple_correct", "expected"),
    [
        # numeric labels start at the 27th choice; 42 and 10 are not choices
        ("ANSWER: B / 42", False, {"B"}),
        ("ANSWER: B / 42", True, {"B"}),
        ("ANSWER: A / 10", False, {"A"}),
        ("ANSWER: A / 10", True, {"A"}),
        # 1 is the 27th choice
        ("ANSWER: B / 1", False, set()),
        ("ANSWER: B / 1", True, {"B", "1"}),
        # N/A is not an answer, not N and A
        ("ANSWER: N/A", False, set()),
        ("ANSWER: N/A", True, set()),
        ("ANSWER: n / a", True, set()),
    ],
)
@pytest.mark.anyio
async def test_separated_labels_with_many_choices(
    answer: str, multiple_correct: bool, expected: set[str]
):
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    choices = [f"choice {i}" for i in range(30)]
    state = simple_task_state(
        choices=choices,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    marked = {answer_character(i) for i, c in enumerate(new_state.choices) if c.correct}
    assert marked == expected


def choices_marked_correct(choices: Choices) -> set[str]:
    """Helper function"""
    return set([choice.value for choice in choices if choice.correct])


@pytest.mark.anyio
async def test_none_of_the_above_should_not_mark_choices():
    async def generate_none_of_above(state: TaskState, **kwargs: Any) -> TaskState:
        content = "ANSWER: None of the above"
        state.messages.append(ChatMessageAssistant(content=content))
        state.output = ModelOutput.from_content(model="model", content=content)
        return state

    solver = multiple_choice()
    state = simple_task_state(
        choices=["Option A", "Option B", "Option C", "Option D"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate_none_of_above)

    assert choices_marked_correct(new_state.choices) == set()


@pytest.mark.anyio
async def test_dont_know_should_not_mark_choices():
    async def generate_dont_know(state: TaskState, **kwargs: Any) -> TaskState:
        content = "ANSWER: Don't know"
        state.messages.append(ChatMessageAssistant(content=content))
        state.output = ModelOutput.from_content(model="model", content=content)
        return state

    solver = multiple_choice()
    state = simple_task_state(
        choices=["Option A", "Option B", "Option C", "Option D"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate_dont_know)

    assert choices_marked_correct(new_state.choices) == set()

    # No false positives when scoring
    scorer = choice()
    result = await scorer(new_state, Target("D"))
    assert result.value != CORRECT  # Should not be marked as correct


@pytest.mark.anyio
async def test_i_dont_know_should_not_mark_choices():
    async def generate_i_dont_know(state: TaskState, **kwargs: Any) -> TaskState:
        content = "ANSWER: I don't know"
        state.messages.append(ChatMessageAssistant(content=content))
        state.output = ModelOutput.from_content(model="model", content=content)
        return state

    solver = multiple_choice()
    state = simple_task_state(
        choices=[
            "Option A",
            "Option B",
            "Option C",
            "Option D",
            "Option E",
            "Option F",
            "Option G",
            "Option H",
            "Option I",
        ],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=generate_i_dont_know)

    assert choices_marked_correct(new_state.choices) == set()


def test_choices_multiple_shuffles_preserve_original_positions() -> None:
    from inspect_ai.solver._task_state import Choices

    choices = Choices(["A", "B", "C", "D"])
    assert [c.original_position for c in choices] == [0, 1, 2, 3]

    # First shuffle
    choices.shuffle(Random(42))
    val_to_orig = {c.value: c.original_position for c in choices}
    assert val_to_orig == {"A": 0, "B": 1, "C": 2, "D": 3}

    # Second shuffle
    choices.shuffle(Random(123))
    val_to_orig = {c.value: c.original_position for c in choices}
    assert val_to_orig == {"A": 0, "B": 1, "C": 2, "D": 3}


@pytest.mark.anyio
async def test_model_answer_zero_scores_incorrect() -> None:
    async def generate_zero(state: TaskState, **kwargs: Any) -> TaskState:
        content = "ANSWER: 0"
        state.messages.append(ChatMessageAssistant(content=content))
        state.output = ModelOutput.from_content(model="model", content=content)
        return state

    solver = multiple_choice()
    state = simple_task_state(
        choices=["Option A", "Option B", "Option C", "Option D"],
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )

    new_state = await solver(state=state, generate=cast(Any, generate_zero))
    assert choices_marked_correct(new_state.choices) == set()

    scorer = choice()
    result = await scorer(new_state, Target("A"))
    assert result is not None and result.value == INCORRECT
