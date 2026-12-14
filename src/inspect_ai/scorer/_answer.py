from enum import Enum
from typing import Literal

from inspect_ai._util.pattern import (
    ANSWER_PATTERN_LETTER,
    ANSWER_PATTERN_LINE,
    ANSWER_PATTERN_WORD,
)

from ._metrics import accuracy, stderr
from ._pattern import pattern as make_pattern
from ._scorer import Scorer, scorer


class AnswerPattern(str, Enum):
    """Regular expressions for extracting answers from output.

    These expressions act on output prefixed with "ANSWER: ".
    """

    LETTER = ANSWER_PATTERN_LETTER
    """Extracts a single letter (used with multiple choice).

    An answer that names several letters (`A/B`, `A & B`, `A, B`, `A and B`,
    `A or B`) at the end of its line is not matched. The pattern has no list
    of choices, so a single-letter word at the end of the line (`B; I.`,
    `C / x`) also counts as a second letter, and `N/A` is not matched.
    """

    WORD = ANSWER_PATTERN_WORD
    """Extracts a single whitespace-free token (e.g. `yes`, `3.14`, `N/A`) after the last `ANSWER:` that is the last thing on its line apart from an optional single trailing `.,;:!?` and whitespace (used for yes/no output)."""

    LINE = ANSWER_PATTERN_LINE
    """Extracts the rest of the line after ANSWER: (used for more complex output).

    Note that when using a LINE pattern your prompt should instruct the
    model to answer with a separate line at the end.
    """


@scorer(metrics=[accuracy(), stderr()])
def answer(pattern: Literal["letter", "word", "line"]) -> Scorer:
    """Scorer for model output that preceded answers with ANSWER:.

    Some solvers including multiple_choice solicit answers from
    the model prefaced with "ANSWER:". This scorer extracts
    answers of this form for comparison with the target.

    Note that you must specify a `type` for the answer scorer.

    Args:
      pattern: Type of answer
        to extract. "letter" is used with multiple choice and
        extracts a single letter (nothing is extracted from an answer
        that names several letters, such as `A/B` or `A, B`; with no
        choice list, a single-letter word such as `C / x` at the end of
        the line also counts as a letter); "word" extracts a single
        whitespace-free token (e.g. `yes`, `3.14`, often used for
        yes/no answers) after the last `ANSWER:` that must be
        the last thing on its line apart from an optional single
        trailing `.,;:!?` and whitespace -- if more text follows
        on that line, nothing is extracted and the sample is
        scored incorrect with reason `invalid_response_format`;
        "line" will take the rest of the line (used for more
        complex answers that may have embedded spaces). Note that when using
        "line" your prompt should instruct the model to answer
        with a separate line at the end.

    """
    match pattern:
        case "letter":
            return make_pattern(AnswerPattern.LETTER)
        case "word":
            return make_pattern(AnswerPattern.WORD)
        case "line":
            return make_pattern(AnswerPattern.LINE)
