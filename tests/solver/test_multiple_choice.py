import time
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


CAPITALS = ["Berlin", "Madrid", "Paris", "Rome"]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        # decorated label (#6535)
        ("**ANSWER:** C", {"Paris"}),
        ("**Answer:** C", {"Paris"}),
        ("*Answer*: C", {"Paris"}),
        ("__ANSWER:__ C", {"Paris"}),
        ("**Final Answer:** C", {"Paris"}),
        ("**ANSWER:** **C**", {"Paris"}),
        # decorated letter (#6535)
        ("ANSWER: (C) Paris", {"Paris"}),
        ("ANSWER: **C) Paris**", {"Paris"}),
        ("ANSWER: `C`", {"Paris"}),
        ("ANSWER: [C]", {"Paris"}),
        ('ANSWER: "C"', {"Paris"}),
        ("ANSWER: $C", {"Paris"}),
        # letter followed by its own option text
        ("ANSWER: C Paris", {"Paris"}),
        ("ANSWER: `C` Paris", {"Paris"}),
        # controls
        ("ANSWER: C", {"Paris"}),
        ("**ANSWER: C**", {"Paris"}),
        # still not an answer
        ("ANSWER: C Berlin", set()),
        ("ANSWER: A lot depends on the context", set()),
        ("ANSWER: A B", set()),
        ("ANSWER: (A, B)", set()),
        ("ANSWER: (see above) C", set()),
        ("ANSWER: **C", set()),
        ("ANSWER: (C Berlin", set()),
        ("ANSWER: C13H12O2", set()),
        ("The **answer** is C", set()),
        # text after the letter must be that option's text, in full
        ("ANSWER: C paris, the capital of France", set()),
        ("ANSWER: C Paris or B Madrid", set()),
        ("ANSWER: C Paris is wrong", set()),
        ("ANSWER: c Paris", set()),  # a lowercase letter before text stays prose
        # several wrapped letters read like the undecorated "A or B": no answer
        ("ANSWER: (A) or (B)", set()),
        ("ANSWER: (A) (B)", set()),
        ("ANSWER: [C] or [B]", set()),
        ('ANSWER: "A" or "B"', set()),
        ("ANSWER: 'C' or 'B'", set()),
        ("ANSWER: `A` or `B`", set()),
        ("ANSWER: *A* or *B*", set()),
        ("ANSWER: 'a' or 'b' are both wrong", set()),
        # a wrapped letter reads like the bare letter, never better
        ("ANSWER: (C) Berlin", set()),
        ("ANSWER: (A) or B", set()),
        ("ANSWER: [A] is wrong", set()),
        ("ANSWER: **A** *B*", set()),
        ("ANSWER: $A *B*", set()),
        ("ANSWER: (C]", set()),
        # a decorated hedge is a hedge, as undecorated "ANSWER: A/B" is
        ("**ANSWER:** A/B", set()),
        ("ANSWER: (A)/(B)", set()),
        ("ANSWER: `A` / `B`", set()),
        # a wrapped letter later in the line is left alone, as on main
        ("ANSWER: B (I)", {"Madrid"}),
        # "_answer_" inside an identifier is not a decorated label
        ("set my_answer_: B", set()),
    ],
)
@pytest.mark.anyio
async def test_decorated_label_letter_and_option_text(
    answer: str, expected: set[str]
) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice()
    state = simple_task_state(
        choices=CAPITALS,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    "answer",
    [
        "**" + " " * 50_000 + "!\nANSWER: C",
        "ANSWER: **" + " " * 50_000 + "!\nANSWER: C",
        "* " * 50_000 + "\nANSWER: C",
        "ANSWER: `" + "a" * 50_000 + "\nANSWER: C",
        "**answer" + " " * 50_000 + "!\nANSWER: C",
        "ANSWER: $A" + " " * 50_000 + "!\nANSWER: C",
        "ANSWER: A" + ", {" * 25_000 + "\nANSWER: C",
    ],
)
@pytest.mark.anyio
async def test_answer_decoration_parsing_is_linear(answer: str) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice()
    state = simple_task_state(
        choices=CAPITALS,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    start = time.perf_counter()
    new_state = await solver(state=state, generate=generate)
    assert time.perf_counter() - start < 1.0
    assert choices_marked_correct(new_state.choices) == {"Paris"}


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("ANSWER: *B*, *C*", {"Madrid", "Paris"}),
        ("ANSWER: [B], [C]", {"Madrid", "Paris"}),
        ("ANSWER: (B) and (C)", {"Madrid", "Paris"}),
        ("ANSWER: `B` `C`", {"Madrid", "Paris"}),
        ("ANSWER: 'B' and 'C'", {"Madrid", "Paris"}),
        ("ANSWER: (B) C D", {"Madrid", "Paris", "Rome"}),
        ("ANSWER: **B** *C*", {"Madrid", "Paris"}),
        ("ANSWER: $B, *C*", {"Madrid", "Paris"}),
        ("**ANSWER:** B/C", {"Madrid", "Paris"}),
        ("ANSWER: (B)/(C)", {"Madrid", "Paris"}),
    ],
)
@pytest.mark.anyio
async def test_multiple_correct_reads_every_wrapped_letter(
    answer: str, expected: set[str]
) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=True)
    state = simple_task_state(
        choices=CAPITALS,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    ("answer", "choices"),
    [
        # the regex capture stops at "-" or ".", so the line is compared in full
        ("ANSWER: A non-linear", ["non-competitive inhibition", "x", "non-linear"]),
        ("ANSWER: A 3.14", ["3.5", "3.14"]),
        ("ANSWER: B self-reported", ["x", "self-selected", "self-reported"]),
    ],
)
@pytest.mark.anyio
async def test_option_text_must_match_in_full(answer: str, choices: list[str]) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice()
    state = simple_task_state(
        choices=choices,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == set()


@pytest.mark.parametrize(
    ("answer", "multiple_correct", "expected"),
    [
        # a wrapped label after a separator is read, so the list is read in full
        ("**ANSWER:** A / (B)", False, set()),
        ("**ANSWER:** A / (B)", True, {"Berlin", "Madrid"}),
        ("ANSWER: A/(B)", False, set()),
        ("ANSWER: A/(B)", True, {"Berlin", "Madrid"}),
        ("**ANSWER:** A/B, [C]", False, set()),
        ("**ANSWER:** A/B, [C]", True, {"Berlin", "Madrid", "Paris"}),
        ("ANSWER: A/B and *C*", True, {"Berlin", "Madrid", "Paris"}),
        # or rejected when it cannot be read in full
        ("**ANSWER:** A/B, [C] is wrong", True, set()),
        ("ANSWER: A/B/(E)", True, set()),
        # an explanation after the answer is not a list
        ("ANSWER: B (I)", False, {"Madrid"}),
        ("ANSWER: B (I)", True, {"Madrid"}),
        ("**ANSWER:** B (I)", False, {"Madrid"}),
        ("**ANSWER:** B (I)", True, {"Madrid"}),
    ],
)
@pytest.mark.anyio
async def test_wrapped_labels_in_a_list_are_read_in_full(
    answer: str, multiple_correct: bool, expected: set[str]
) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=CAPITALS,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        # a line that only reads as an answer once decoration is removed does
        # not outrank a later answer, as on main
        ("ANSWER: $A\nOn reflection...\nFinal ANSWER: C", {"Paris"}),
        ("ANSWER: `A`\nOn reflection...\nFinal ANSWER: C", {"Paris"}),
        ("**ANSWER:** A\nOn reflection...\nFinal ANSWER: C", {"Paris"}),
        # the last answer still wins when it is the decorated one
        ("ANSWER: A\nOn reflection...\n**ANSWER:** C", {"Paris"}),
        ("ANSWER: A\nOn reflection...\nANSWER: $C", {"Paris"}),
        # also when a markdown pair spans lines
        (
            "**ANSWER:**\nA\n**Reasoning:** I reconsidered.\nFinal ANSWER: C",
            {"Paris"},
        ),
        # an answer that needs its option text does not override a later one
        ("ANSWER: A Berlin\nFinal ANSWER: C", set()),
        # unchanged from main: a strict answer line outranks a later lenient one
        ("ANSWER:\nA\nFinal ANSWER: C", {"Berlin"}),
        ("ANSWER: A\nOn reflection...\nFinal ANSWER: C", {"Berlin"}),
    ],
)
@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.anyio
async def test_decoration_does_not_change_which_answer_is_final(
    answer: str, expected: set[str], multiple_correct: bool
) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=CAPITALS,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    assert choices_marked_correct(new_state.choices) == expected


X_CHOICES = ["x < 1", "x = 1", "x > 1"]


@pytest.mark.parametrize(
    ("answer", "choices", "single", "multiple"),
    [
        # another option's text after a decorated letter gets no credit
        ("ANSWER: **C) Berlin**", CAPITALS, set(), set()),
        ("ANSWER: **C. Berlin**", CAPITALS, set(), set()),
        ("ANSWER: `C`: Berlin", CAPITALS, set(), set()),
        ("**ANSWER:** C - Berlin", CAPITALS, set(), set()),
        ("ANSWER: **C) Paris**", CAPITALS, {"Paris"}, {"Paris"}),
        ("**ANSWER:** C) Paris", CAPITALS, {"Paris"}, {"Paris"}),
        # symbols are part of the option text
        ("ANSWER: A x > 1", X_CHOICES, set(), set()),
        ("ANSWER: C x > 1", X_CHOICES, {"x > 1"}, set()),
        ("ANSWER: **A) x > 1**", X_CHOICES, set(), set()),
        ("ANSWER: **C) x > 1**", X_CHOICES, {"x > 1"}, {"x > 1"}),
        ("ANSWER: A x + 1", ["x - 1", "x + 1"], set(), set()),
        ("ANSWER: B x + 1", ["x - 1", "x + 1"], {"x + 1"}, set()),
        # unchanged from main: the undecorated form is read as before
        ("ANSWER: C) Berlin", CAPITALS, {"Paris"}, {"Paris"}),
    ],
)
@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.anyio
async def test_conflicting_option_text_gets_no_credit(
    answer: str,
    choices: list[str],
    single: set[str],
    multiple: set[str],
    multiple_correct: bool,
) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=choices,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    expected = multiple if multiple_correct else single
    assert choices_marked_correct(new_state.choices) == expected


NUMBERS = ["5", "\u22125", "-3", "3"]


@pytest.mark.parametrize(
    ("answer", "choices", "single", "multiple"),
    [
        # a comma list is read in full
        ("**ANSWER:** A, [B]", CAPITALS, set(), {"Berlin", "Madrid"}),
        ("**ANSWER:** A, B, [C]", CAPITALS, set(), {"Berlin", "Madrid", "Paris"}),
        ("**ANSWER:**\n(A), `B`", CAPITALS, set(), {"Berlin", "Madrid"}),
        ("**ANSWER:** *A*/$B, and $C", CAPITALS, set(), {"Berlin", "Madrid", "Paris"}),
        # or not at all
        ("**ANSWER:** A, {B}", CAPITALS, set(), set()),
        ("**ANSWER:** A / {B}", CAPITALS, set(), set()),
        ("**ANSWER:** A) Berlin, B) Madrid", CAPITALS, set(), set()),
        # numeric signs are part of the option text
        ("**ANSWER:** A -5", NUMBERS, set(), set()),
        ("**ANSWER:** B -5", NUMBERS, {"\u22125"}, {"\u22125"}),
        ("**ANSWER:** B) \u22125", NUMBERS, {"\u22125"}, {"\u22125"}),
        ("**ANSWER:** A - 5", NUMBERS, {"5"}, {"5"}),
        ("**ANSWER:** D) -3", NUMBERS, set(), set()),
        # conflicting text is found across punctuation, wrappers and line breaks
        ("**ANSWER:** C) Berlin,", CAPITALS, set(), set()),
        ("**ANSWER:** C) Berlin;", CAPITALS, set(), set()),
        ("**ANSWER:** C) *Berlin*.", CAPITALS, set(), set()),
        ("**ANSWER:**\nC) Berlin", CAPITALS, set(), set()),
        ("**ANSWER:** C\nBerlin", CAPITALS, set(), set()),
        ("ANSWER: `C`\n**Berlin**", CAPITALS, set(), set()),
        ("**ANSWER:** C) Paris,", CAPITALS, {"Paris"}, {"Paris"}),
        ("**ANSWER:**\nC) Paris", CAPITALS, {"Paris"}, {"Paris"}),
        ("**ANSWER:** C) f", ["f'", "x", "f"], {"f"}, {"f"}),
        ("**ANSWER:** C) f'", ["f'", "x", "f"], set(), set()),
    ],
)
@pytest.mark.parametrize("multiple_correct", [False, True])
@pytest.mark.anyio
async def test_decorated_answer_is_read_in_full_or_not_at_all(
    answer: str,
    choices: list[str],
    single: set[str],
    multiple: set[str],
    multiple_correct: bool,
) -> None:
    generate = generate_for_multiple_correct(answers=answer)
    solver = multiple_choice(multiple_correct=multiple_correct)
    state = simple_task_state(
        choices=choices,
        messages=[ChatMessageUser(content="What's the answer?", source="input")],
    )
    new_state = await solver(state=state, generate=generate)
    expected = multiple if multiple_correct else single
    assert choices_marked_correct(new_state.choices) == expected
