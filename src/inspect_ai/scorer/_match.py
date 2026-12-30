from typing import Literal

from ._common import match_str, str_match_scorer
from ._metrics import accuracy, stderr
from ._scorer import Scorer, scorer


@scorer(metrics=[accuracy(), stderr()])
def match(
    location: Literal["begin", "end", "any", "exact"] = "end",
    *,
    ignore_case: bool = True,
    numeric: bool = False,
) -> Scorer:
    """Scorer which matches text or a number.

    Args:
       location: Location to match at. "begin" matches at the start of
          the output, "end" at the end, and "any" anywhere in the
          output; "exact" requires the output be exactly
          equal to the target (module whitespace, etc.). For "begin",
          "end" and "any", a text match may not split a word or a
          number: "invalid" does not match a target of "valid", and
          "160%" does not match "60%", while a standalone label wrapped
          in one or two underscores as emphasis, "_valid_" or
          "__valid__", still matches "valid" (an underscore inside a
          word, as in "my_valid" or "valid_2", does not). A digit next
          to a letter does not split a word or a number, so "60kg"
          still matches "60". The word boundary applies only between
          cased letters (scripts with an upper and lower case
          distinction, such as Latin, Greek and Cyrillic). Letters
          without case can still match inside a longer string, so a
          target in such a script may match the tail of a longer
          word that contains it. When the output should be only a
          class label, use "exact"; for free-form answers with
          overlapping labels, extract the full label before comparing.
          Canonically equivalent spellings, such as a precomposed
          accented letter and the same letter with a combining accent,
          compare as the same text. Use `includes()` for plain substring
          matching anywhere in the output, with no word or number
          boundary.
       ignore_case: Do case insensitive comparison.
       numeric: Is this a numeric match? When True, currency symbols
          (`$`, `€`, `£`), thousands separators (`,`), and formatting
          markers (`*`, `_`) are stripped before numbers are normalized
          and compared. When both the answer and the target parse as
          finite numbers with Python's ordinary float syntax and represent
          integers, they are compared exactly. Other pairs, including any
          number only the Unicode fallback parses (such as fullwidth
          digits with a fullwidth decimal point), compare to 5 significant
          digits. The percent sign is not stripped: `60%` is
          ambiguous (it could mean `60` or `0.6`), so an answer of `60%`
          will not match a numeric target of `60`. To accept a
          percentage-formatted answer, pass both forms as targets, e.g.
          `Target(["60", "60%"])`, where the non-numeric `"60%"` is
          matched as a string.
    """

    def check(value: str, target: str) -> tuple[str, bool]:
        return match_str(
            value=value,
            target=target,
            location=location,
            ignore_case=ignore_case,
            numeric=numeric,
        )

    return str_match_scorer(check)


@scorer(metrics=[accuracy(), stderr()])
def includes(ignore_case: bool = True) -> Scorer:
    """Check whether the specified text is included in the model output.

    Args:
       ignore_case: Use a case insensitive comparison.

    """

    def check(value: str, target: str) -> tuple[str, bool]:
        if ignore_case:
            value = value.casefold()
            target = target.casefold()
        return value, target in value

    return str_match_scorer(check)
