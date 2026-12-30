import re
import textwrap
import time
from typing import Literal

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai.scorer import CORRECT, INCORRECT, AnswerPattern, Target, answer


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


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["letter", "word", "line"])
@pytest.mark.parametrize(
    ("model_output", "expected"),
    [
        ("ANSWER: **A**", "A"),
        ("ANSWER: *A*", "A"),
        ("ANSWER: `A`", "A"),
        ("ANSWER: $A$", "A"),
        ("ANSWER: $$A$$", "A"),
        ("ANSWER: $C", "C"),
        ("ANSWER: $C\r\n", "C"),
        ("ANSWER: $C   \r\n", "C"),
        ("ANSWER: _A_", "A"),
        ("ANSWER: __A__", "A"),
        ("ANSWER: (A)", "A"),
        ("ANSWER: **A**   \r\n", "A"),
    ],
)
async def test_wrapped_single_letter_extracted_across_modes(
    mode: Literal["letter", "word", "line"], model_output: str, expected: str
):
    scorer = answer(mode)
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([expected]))

    assert result is not None
    assert result.answer == expected
    assert result.text == CORRECT


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["letter", "word", "line"])
async def test_wrapped_wrong_answer_reports_unwrapped_answer(
    mode: Literal["letter", "word", "line"],
):
    scorer = answer(mode)
    state = simple_task_state(model_output="ANSWER: **B**")
    result = await scorer(state, Target(["A"]))

    assert result is not None
    assert result.text == INCORRECT
    assert result.answer == "B"


@pytest.mark.parametrize(
    ("pattern_enum", "model_output", "expected"),
    [
        (AnswerPattern.LETTER, "ANSWER: **A**", "A"),
        (AnswerPattern.LETTER, "ANSWER: B", "B"),
        (AnswerPattern.WORD, "ANSWER: Yes", "Yes"),
        (AnswerPattern.WORD, "ANSWER: **Yes**", "Yes"),
        (AnswerPattern.WORD, "ANSWER: $42$", "42"),
        (AnswerPattern.LINE, "ANSWER: 42", "42"),
        (AnswerPattern.LINE, "ANSWER: $x + 1$", "x + 1"),
        (AnswerPattern.LINE, "ANSWER: **some answer**", "some answer"),
    ],
)
def test_answer_patterns_preserve_single_capture_group(
    pattern_enum: AnswerPattern, model_output: str, expected: str
):
    match = re.search(pattern_enum, model_output)
    assert match is not None
    assert len(match.groups()) == 1
    assert match.group(1) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model_output", "expected"),
    [
        ("ANSWER: **Yes**", "Yes"),
        ("ANSWER: *Yes*", "Yes"),
        ("ANSWER: `Yes`", "Yes"),
        ("ANSWER: $42$", "42"),
        ("ANSWER: $$42$$", "42"),
        ("ANSWER: Yes\r", "Yes"),
        ("ANSWER: Yes.\r", "Yes"),
        ("ANSWER: **Yes**.", "Yes"),
        ("ANSWER: **3.14**", "3.14"),
        ("ANSWER: $35", "$35"),
        ("ANSWER: Yes\xa0\n", "Yes"),
        ("ANSWER: ***Yes**", "***Yes**"),
        ("ANSWER: $$$42$$", "$$$42$$"),
        ("ANSWER: foo**", "foo**"),
        ("ANSWER: A)", "A)"),
    ],
)
async def test_word_wrapped_and_currency_cases(model_output: str, expected: str):
    scorer = answer("word")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([expected]))

    assert result is not None
    assert result.answer == expected
    assert result.text == CORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("model_output", "expected"),
    [
        ("ANSWER: **some answer**", "some answer"),
        ("ANSWER: *some answer*", "some answer"),
        ("ANSWER: `some answer`", "some answer"),
        ("ANSWER: $x + 1$", "x + 1"),
        ("ANSWER: $$x + 1$$", "x + 1"),
        ("ANSWER: **2 * 3 = 6**", "2 * 3 = 6"),
        # Spaces inside closed wrappers are preserved; trailing spaces/CRLF outside are stripped.
        ("ANSWER: ** A **", " A "),
        ("ANSWER: ** A **   \r\n", " A "),
        ("ANSWER: $C   ", "C"),
        ("ANSWER: $C\r\n", "C"),
        # Plain answers with CRLF do not capture \r.
        ("ANSWER: 42\r\n", "42"),
        # Non-letter dollar prefix (currency) and multi-item parens stay intact.
        ("ANSWER: $35", "$35"),
        ("ANSWER: (1, 2)", "(1, 2)"),
        ("ANSWER: **a** and **b**", "**a** and **b**"),
        ("ANSWER: **\xa0**", "**\xa0**"),
        ("ANSWER: *\xa0*", "*\xa0*"),
        ("ANSWER: `\xa0`", "`\xa0`"),
        ("ANSWER: $\xa0$", "$\xa0$"),
        ("ANSWER: $$\xa0$$", "$$\xa0$$"),
        ("ANSWER: ***Yes**", "***Yes**"),
        ("ANSWER: $$$42$$", "$$$42$$"),
        ("ANSWER: 42**", "42**"),
    ],
)
async def test_line_wrapped_whitespace_and_crlf_cases(model_output: str, expected: str):
    scorer = answer("line")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target([expected]))

    assert result is not None
    assert result.answer == expected
    assert result.text == CORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "model_output", "literal_target", "bare_target"),
    [
        ("word", "ANSWER: __init__", "__init__", "init"),
        ("word", "ANSWER: __Paris__", "__Paris__", "Paris"),
        ("line", "ANSWER: __init__", "__init__", "init"),
        ("line", "ANSWER: __Paris__", "__Paris__", "Paris"),
        ("line", "ANSWER: _some answer_", "_some answer_", "some answer"),
    ],
)
async def test_multi_char_underscores_are_preserved(
    mode: Literal["letter", "word", "line"],
    model_output: str,
    literal_target: str,
    bare_target: str,
):
    scorer = answer(mode)
    state = simple_task_state(model_output=model_output)

    literal_result = await scorer(state, Target([literal_target]))
    assert literal_result is not None
    assert literal_result.text == CORRECT
    assert literal_result.answer == literal_target

    bare_result = await scorer(state, Target([bare_target]))
    assert bare_result is not None
    assert bare_result.text == INCORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        "ANSWER: $A + 1$",
        "ANSWER: $A^2$",
        "ANSWER: $A = B$",
        "ANSWER: **A***",
        "ANSWER: $$A$$$",
        "ANSWER: **A**\xa0/\xa0**B**",
        "ANSWER: **A** / **B**\xa0",
        "ANSWER: $A$,\xa0or $B$",
        "ANSWER: **A/B**",
        "ANSWER: $A/B$",
        "ANSWER: **A** / **B**",
        "ANSWER: $A$ / $B$",
        "ANSWER: $A$ / $B$.",
        "ANSWER: $A$/$B$",
        "ANSWER: $A$ or $B$",
        "ANSWER: $A$, $B$",
        "ANSWER: $A$ + $B$",
        "ANSWER: $A$ & $B$",
        "ANSWER: $A$ / B",
        "ANSWER: $A$B$",
        "ANSWER: $a$b",
        "ANSWER: $A$foo",
        "ANSWER: $A$100",
        "ANSWER: *A**",
        "ANSWER: **A*",
        "ANSWER: $C$$",
        "ANSWER: $$C$",
        "ANSWER: `A``",
        "ANSWER: ``A`",
        "ANSWER: $A or B",
        "ANSWER: _A",
        "ANSWER: A_",
        "ANSWER: __init__",
        "ANSWER: **Yes**",
        "ANSWER: $35",
    ],
)
async def test_letter_rejects_wrapped_hedges_and_non_letters(model_output: str):
    scorer = answer("letter")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["A"]))

    assert result is not None
    assert result.text == INCORRECT
    assert result.answer is None
    assert result.reason == "invalid_response_format"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        "ANSWER: **B**.",
        "ANSWER: **B**, because it fits",
        "ANSWER: **B** / Paris",
        "ANSWER: $B$ / Paris",
        "ANSWER: $B$ / $b$",
        "ANSWER: $B, because it fits",
        "ANSWER: (B) Paris",
    ],
)
async def test_letter_wrapped_followed_by_text_keeps_letter(model_output: str):
    scorer = answer("letter")
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["B"]))

    assert result is not None
    assert result.answer == "B"
    assert result.text == CORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        "ANSWER: **hello**" + " " * 64_000 + "\nx\ny",
        "ANSWER: **hello" + " " * 64_000 + "\nx\ny",
        "ANSWER: $hello" + " " * 64_000 + "\nx\ny",
        "ANSWER:" + " " * 64_000 + "**A**\nx\ny",
        "ANSWER: **" + " " * 64_000 + "A**\nx\ny",
    ],
)
async def test_line_wrapped_does_not_backtrack_on_long_whitespace_runs(
    model_output: str,
):
    scorer = answer("line")
    state = simple_task_state(model_output=model_output)
    start = time.perf_counter()
    result = await scorer(state, Target(["hello"]))
    elapsed = time.perf_counter() - start

    assert elapsed < 1.0, f"took {elapsed:.3f}s; wrapped LINE pattern is backtracking"
    assert result is not None
    assert result.text == INCORRECT
    assert result.reason == "invalid_response_format"
