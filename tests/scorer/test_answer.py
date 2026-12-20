import re
import textwrap
import time
from typing import Literal

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai.scorer import CORRECT, INCORRECT, Target, answer


@pytest.mark.anyio
async def test_letter_success():
    scorer = answer("letter")
    state = simple_task_state(model_output="ANSWER: B")
    result = await scorer(state, Target(["B"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_letter_failure():
    scorer = answer("letter")
    state = simple_task_state(model_output="ANSWER: B")
    result = await scorer(state, Target(["C"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_word_success():
    scorer = answer("word")
    state = simple_task_state(model_output="ANSWER: Yes")
    result = await scorer(state, Target(["Yes"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_word_failure():
    scorer = answer("letter")
    state = simple_task_state(model_output="ANSWER: Yes")
    result = await scorer(state, Target(["No"]))

    assert result.text == INCORRECT
    assert result.reason == "invalid_response_format"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output,target",
    [
        ("ANSWER: ☆", "☆"),
        ("ANSWER: ○", "○"),
        ("ANSWER: ◎", "◎"),
        ("ANSWER: Yes.", "Yes"),
        ("ANSWER: 42,\n", "42"),
        ("ANSWER: correct!", "correct"),
        ("ANSWER: 3.14", "3.14"),
    ],
)
async def test_word_matching(model_output: str, target: str):
    scorer = answer("word")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([target]))

    assert result is not None
    assert result.text == CORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output,target",
    [
        ("ANSWER: Yes then more text", "Yes"),
        ("ANSWER: No, because reasons", "No"),
    ],
)
async def test_word_trailing_prose_is_format_violation(model_output: str, target: str):
    scorer = answer("word")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([target]))

    assert result is not None and result.text == INCORRECT
    assert result.reason == "invalid_response_format"


@pytest.mark.anyio
async def test_line_success():
    scorer = answer("line")
    state = simple_task_state(model_output="ANSWER:\nThis is a whole new line")
    result = await scorer(state, Target(["This is a whole new line"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_line_failure():
    scorer = answer("line")
    state = simple_task_state(model_output="ANSWER:\nThis is a whole new line")
    result = await scorer(state, Target(["This doesn't match does it?"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_letter_last_occurrence_wins():
    # Models sometimes self-correct ("ANSWER: A ... wait, ANSWER: B"). The
    # final ANSWER: line should be the one that is scored, consistent with
    # the behaviour of answer("line").
    scorer = answer("letter")
    state = simple_task_state(
        model_output="Let me think. ANSWER: A\nWait, that is wrong.\nANSWER: B"
    )
    result = await scorer(state, Target(["B"]))

    assert result.answer == "B"
    assert result.text == CORRECT


@pytest.mark.parametrize(
    "model_output",
    [
        "ANSWER: A/B",
        "ANSWER: A / B",
        "ANSWER: A & B",
        "ANSWER: A; B",
        "ANSWER: A + B",
        "ANSWER: A | B",
        "ANSWER: A or B",
        "ANSWER: a OR b.",
        "ANSWER: A/B\nBoth seem plausible.",
        "**ANSWER: A/B**",
        "**ANSWER: A or B**.",
        "ANSWER: A, B",
        "ANSWER: A,B",
        "ANSWER: A and B",
        "ANSWER: A, or B",
        "ANSWER: A, B and C",
        "ANSWER: A/B,",
        "ANSWER: A / B)",
        "ANSWER: A/B`",
    ],
)
@pytest.mark.anyio
async def test_letter_hedged_answer_is_not_first_letter(model_output: str):
    scorer = answer("letter")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["A"]))

    assert result is not None
    assert result.text == INCORRECT


@pytest.mark.parametrize(
    "model_output",
    [
        "ANSWER: B) Paris",
        "ANSWER: B (I think)",
        "ANSWER: B; it is the capital",
        "ANSWER: B / Paris",
        "ANSWER: B or so",
        "ANSWER: B.",
        "ANSWER: B; I think so",
        "ANSWER: B; A is a distractor",
        "ANSWER: B & a few others",
        "**ANSWER: B / Paris**",
        "ANSWER: B, because it fits",
        "ANSWER: B, the capital",
        "ANSWER: B, I think",
        "ANSWER: B and that is final",
        "ANSWER: B,",
        "ANSWER: B/b",
    ],
)
@pytest.mark.anyio
async def test_letter_followed_by_text_keeps_letter(model_output: str):
    scorer = answer("letter")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["B"]))

    assert result is not None
    assert result.answer == "B"
    assert result.text == CORRECT


@pytest.mark.parametrize(
    ("model_output", "expected"),
    [
        ("ANSWER: A/B" + " " * 20_000 + "\n", INCORRECT),
        ("ANSWER: A/B" + " " * 20_000 + "x", CORRECT),
        ("ANSWER: A or B" + " " * 20_000 + "x", CORRECT),
    ],
)
@pytest.mark.anyio
async def test_letter_hedge_check_is_linear_on_long_whitespace_runs(
    model_output: str, expected: str
):
    # With a non-possessive run before the end of line, the x rows took 5s at
    # n=20,000 (quadratic). Text after the second letter keeps the first one.
    scorer = answer("letter")
    state = simple_task_state(model_output=model_output)
    start = time.perf_counter()
    result = await scorer(state, Target(["A"]))
    elapsed = time.perf_counter() - start

    assert elapsed < 1.0, f"took {elapsed:.3f}s; the pattern is backtracking"
    assert result is not None
    assert result.text == expected


@pytest.mark.anyio
async def test_word_last_occurrence_wins():
    scorer = answer("word")
    state = simple_task_state(
        model_output="ANSWER: No\nActually, on reflection...\nANSWER: Yes"
    )
    result = await scorer(state, Target(["Yes"]))

    assert result.answer == "Yes"
    assert result.text == CORRECT


@pytest.mark.anyio
async def test_line_multiple_matches():
    scorer = answer("line")
    state = simple_task_state(
        model_output=textwrap.dedent("""\
            What if I submitted this as the answer: some stuff we don't want to be the answer

            No, that seems wrong.

            ANSWER: 0.1
        """)
    )
    result = await scorer(state, Target(["0.1"]))

    assert result.text == CORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output,expected_answer",
    [
        # The answer need not sit on the line that holds ANSWER:.
        ("ANSWER:\n\n42\n", "42"),
        # The last ANSWER: still wins.
        ("ANSWER: a\nANSWER: b", "b"),
        ("the answer: not this one\n\nANSWER: 0.1\n", "0.1"),
        # Whitespace between ANSWER and the colon, which is the other
        # quantifier this change made possessive.
        ("ANSWER \t: 42", "42"),
        # Whitespace past the answer's own newline is outside the capture.
        ("ANSWER: 42\n" + " " * 50_000, "42"),
        ("ANSWER: 42\n" + " \t" * 50_000, "42"),
    ],
)
async def test_line_capture_is_unchanged(model_output: str, expected_answer: str):
    scorer = answer("line")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([expected_answer]))

    assert result is not None
    assert result.answer == expected_answer
    assert result.text == CORRECT


@pytest.mark.anyio
async def test_line_keeps_trailing_whitespace_inside_the_capture():
    # Whitespace on the answer's own line stays in the capture, so this scores
    # INCORRECT against "42". That is #5595 and it is deliberately unchanged
    # here; pinning it keeps a later fix for it a deliberate choice rather
    # than a side effect of this one.
    scorer = answer("line")
    state = simple_task_state(model_output="ANSWER: 42" + " " * 50_000 + "\n")
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == INCORRECT
    assert result.answer == "42" + " " * 50_000


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        "ANSWER: ",
        "ANSWER:\t",
        "ANSWER:   \n",
        "ANSWER: 42\nANSWER: ",
        # \r and a non-breaking space are the two realistic ones: a CRLF
        # completion with nothing after the colon, and whitespace a model
        # emits routinely. Both are whitespace that is not a newline.
        "ANSWER:\r\n",
        "ANSWER:\xa0",
        # A bare newline after the colon never matched, before or after.
        "ANSWER:\n",
    ],
)
async def test_line_whitespace_only_answer_is_a_format_violation(model_output: str):
    # The pattern used to reach a one-character whitespace answer by
    # backtracking whenever the text after ANSWER: was entirely whitespace and
    # held at least one whitespace character other than a newline, so all but
    # the last of these scored INCORRECT with that one character as the answer
    # and no reason. Nothing after ANSWER: is an instruction-following
    # failure, which is what the letter and word patterns already report for
    # the same completion.
    scorer = answer("line")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == INCORRECT
    assert result.reason == "invalid_response_format"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        "ANSWER:" + " " * 2_000 + "\nx\ny",
        "ANSWER:" + " \t" * 1_000 + "\nx\ny",
        # A run after a real answer was quadratic rather than cubic on the old
        # pattern, so this row needs a larger n to exceed the budget at all.
        "ANSWER: 42" + " " * 16_000 + "\nx\ny",
    ],
)
async def test_line_does_not_backtrack_on_a_long_whitespace_run(model_output: str):
    # ANSWER_PATTERN_LINE used to split a run of n whitespace characters
    # between its leading \s*, its capture and its trailing \s*, with \Z
    # failing at the end of every split: 8x per doubling, a measured 19s at
    # n=2000. re.search runs inside the async score, so it stalled the event
    # loop for every sample.
    #
    # Keep these sizes where they are. The budget below is measured rather
    # than enforced -- a cancel scope cannot interrupt a blocking regex, since
    # it reaches no checkpoint -- so on a regression this test has to FAIL
    # rather than hang. Each row was checked to exceed the budget on the old
    # pattern and to stay well inside it here: roughly 20s, 20s and 4.3s
    # there against well under a millisecond each here. Raising n would
    # turn that failure into a wedged worker, since the first two rows are
    # cubic in the run length (n=50,000 extrapolates to about 84 hours).
    scorer = answer("line")
    state = simple_task_state(model_output=model_output)
    start = time.perf_counter()
    result = await scorer(state, Target(["42"]))
    elapsed = time.perf_counter() - start

    assert elapsed < 1.0, f"took {elapsed:.3f}s; the pattern is backtracking"
    assert result is not None
    assert result.text == INCORRECT
    assert result.reason == "invalid_response_format"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output,expected_answer",
    [
        ("ANSWER:" + "\n" * 50_000 + "x\ny", None),
        ("ANSWER: a\n" * 10_000 + "42\nmore", None),
        ("ANSWER: a\n" * 10_000 + "ANSWER: 42", "42"),
    ],
)
async def test_line_handles_very_long_completions(
    model_output: str, expected_answer: str | None
):
    # Not perf cases -- the old pattern was already fast on these. They pin
    # match and no-match on completions far longer than the other tests use.
    scorer = answer("line")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["42"]))

    assert result is not None
    if expected_answer is None:
        assert result.text == INCORRECT
    else:
        assert result.answer == expected_answer
        assert result.text == CORRECT


# Answers wrapped in markdown or LaTeX, and a letter after a lone `$` (#5055).


def extract(pattern: str, completion: str) -> str | None:
    match = re.search(pattern, completion)
    return match.group(1) if match else None


@pytest.mark.parametrize(
    "model_output,letter,word,line",
    [
        # trailing punctuation after a wrapped answer: LETTER and WORD drop it
        # as they do for plain answers, LINE keeps it as it does for plain ones
        ("ANSWER: **B**.", "B", "B", "**B**."),
        ("ANSWER: $B.", "B", "B", "$B."),
        ("ANSWER: `B`!", "B", "B", "`B`!"),
    ],
)
def test_answer_patterns_wrapped_answer_with_trailing_punctuation(
    model_output: str, letter: str | None, word: str | None, line: str | None
):
    from inspect_ai.scorer import AnswerPattern

    assert extract(AnswerPattern.LETTER, model_output) == letter
    assert extract(AnswerPattern.WORD, model_output) == word
    assert extract(AnswerPattern.LINE, model_output) == line


WRAPPED_ANSWERS = [
    "ANSWER: **{a}**",
    "ANSWER: __{a}__",
    "ANSWER: *{a}*",
    "ANSWER: _{a}_",
    "ANSWER: `{a}`",
    "ANSWER: ${a}$",
    "ANSWER: ${a}",
]


@pytest.mark.parametrize("template", WRAPPED_ANSWERS)
def test_answer_patterns_capture_wrapped_answer_without_wrapper(template: str):
    from inspect_ai.scorer import AnswerPattern

    for pattern in (AnswerPattern.LETTER, AnswerPattern.WORD, AnswerPattern.LINE):
        completion = template.format(a="B")
        match = re.search(pattern, completion)
        assert match is not None, completion
        # a single capture group holding the bare answer, as callers expect
        assert match.groups() == ("B",), completion


@pytest.mark.parametrize("template", WRAPPED_ANSWERS)
@pytest.mark.parametrize("kind", ["letter", "word", "line"])
@pytest.mark.anyio
async def test_answer_scores_wrapped_answer(
    kind: Literal["letter", "word", "line"], template: str
):
    scorer = answer(kind)
    state = simple_task_state(model_output=template.format(a="B"))
    result = await scorer(state, Target(["B"]))

    assert result is not None
    assert result.answer == "B"
    assert result.text == CORRECT


@pytest.mark.parametrize(
    "model_output,target",
    [
        ("ANSWER: **yes**", "yes"),
        ("ANSWER: $3.14$", "3.14"),
        ("ANSWER: `N/A`", "N/A"),
        ("ANSWER: **yes**.", "yes"),
    ],
)
@pytest.mark.anyio
async def test_word_scores_wrapped_word(model_output: str, target: str):
    scorer = answer("word")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([target]))

    assert result is not None
    assert result.answer == target
    assert result.text == CORRECT


@pytest.mark.parametrize(
    "model_output,expected",
    [
        ("ANSWER: **hello world**", "hello world"),
        ("ANSWER: $x^2 + 1$", "x^2 + 1"),
        ("ANSWER: `two words`", "two words"),
        ("ANSWER: **42**\n", "42"),
        ("first line\nANSWER: _some answer_", "_some answer_"),
        ("ANSWER: **hello world **", "hello world "),
        ("ANSWER: **hello world** \t\n", "hello world"),
    ],
)
@pytest.mark.anyio
async def test_line_scores_wrapped_line(model_output: str, expected: str):
    scorer = answer("line")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([expected]))

    assert result is not None
    assert result.answer == expected
    assert result.text == CORRECT


@pytest.mark.parametrize(
    "model_output,expected",
    [
        ("ANSWER: $C \t", "C"),
        ("ANSWER: $C\r\n", "C"),
        ("ANSWER: $C \t\r\n", "C"),
        ("ANSWER: $C \t$ \t\r\n", "C \t"),
    ],
)
@pytest.mark.anyio
async def test_line_distinguishes_lone_dollar_and_closed_wrapper_whitespace(
    model_output: str, expected: str
):
    scorer = answer("line")
    result = await scorer(
        simple_task_state(model_output=model_output), Target([expected])
    )

    assert result is not None
    assert result.answer == expected
    assert result.text == CORRECT


@pytest.mark.parametrize("kind", ["word", "line"])
@pytest.mark.parametrize(
    "completion,target,expected",
    [
        ("ANSWER: __init__", "__init__", CORRECT),
        ("ANSWER: __init__", "init", INCORRECT),
        ("ANSWER: _value_", "_value_", CORRECT),
        ("ANSWER: _value_", "value", INCORRECT),
        ("ANSWER: __Paris__", "__Paris__", CORRECT),
    ],
)
@pytest.mark.anyio
async def test_underscored_identifiers_are_literal(
    kind: Literal["word", "line"], completion: str, target: str, expected: str
):
    scorer = answer(kind)
    result = await scorer(simple_task_state(model_output=completion), Target([target]))

    assert result is not None
    assert result.answer == completion.removeprefix("ANSWER: ")
    assert result.text == expected


@pytest.mark.anyio
async def test_wrapped_line_stays_fast_with_long_inner_whitespace():
    expected = "answer" + " " * 64_000
    scorer = answer("line")
    state = simple_task_state(model_output=f"ANSWER: **{expected}**")
    start = time.perf_counter()
    result = await scorer(state, Target(["answer"]))
    elapsed = time.perf_counter() - start

    assert elapsed < 1.0, f"LINE matching took {elapsed:.3f}s"
    assert result is not None
    assert result.answer == expected


@pytest.mark.parametrize(
    "model_output,letter,word,line",
    [
        # plain answers are unchanged
        ("ANSWER: B", "B", "B", "B"),
        ("ANSWER: B.", "B", "B", "B."),
        ("ANSWER: b", "b", "b", "b"),
        ("ANSWER: B because it is red", "B", None, "B because it is red"),
        ("ANSWER: B\nmore text", "B", "B", None),
        ("ANSWER: A/B", None, "A/B", "A/B"),
        ("ANSWER: A or B", None, None, "A or B"),
        ("ANSWER: N/A", None, "N/A", "N/A"),
        ("ANSWER: A*B", "A", "A*B", "A*B"),
        ("ANSWER: A_", None, "A_", "A_"),
        ("ANSWER: yes**", None, "yes**", "yes**"),
        # unclosed or mismatched wrappers keep their previous result
        ("ANSWER: **B", None, "**B", "**B"),
        ("ANSWER: B**", "B", "B**", "B**"),
        ("ANSWER: _B", None, "_B", "_B"),
        ("ANSWER: `B", None, "`B", "`B"),
        ("ANSWER: *B**", None, "*B**", "*B**"),
        ("ANSWER: **B*", None, "**B*", "**B*"),
        ("ANSWER: **B__", None, "**B__", "**B__"),
        ("ANSWER: (B]", None, "(B]", "(B]"),
        # wrappers this change does not cover keep their previous result
        ("ANSWER: (B)", None, "(B)", "(B)"),
        ("ANSWER: [B]", None, "[B]", "[B]"),
        ("ANSWER: ***B***", None, "***B***", "***B***"),
        ("ANSWER: $$B$$", None, "$$B$$", "$$B$$"),
        ("ANSWER: **$B$**", None, "**$B$**", "**$B$**"),
        ("ANSWER: ** B **", None, None, "** B **"),
        # a lone `$` is removed only before a single letter
        ("ANSWER: $yes", None, "$yes", "$yes"),
        # the wrapper must enclose the whole answer
        ("ANSWER: **B** extra", None, None, "**B** extra"),
        ("ANSWER: **B**/**C**", None, "**B**/**C**", "**B**/**C**"),
        ("ANSWER: $B$C", None, "$B$C", "$B$C"),
        # wrapped letters followed by more text on the line are not read,
        # and wrapped hedges stay hedges
        ("ANSWER: **B** because it is red", None, None, "**B** because it is red"),
        ("ANSWER: **B** or **C**", None, None, "**B** or **C**"),
        ("ANSWER: $B or $C", None, None, "$B or $C"),
    ],
)
def test_answer_patterns_keep_previous_results(
    model_output: str, letter: str | None, word: str | None, line: str | None
):
    from inspect_ai.scorer import AnswerPattern

    assert extract(AnswerPattern.LETTER, model_output) == letter
    assert extract(AnswerPattern.WORD, model_output) == word
    assert extract(AnswerPattern.LINE, model_output) == line
