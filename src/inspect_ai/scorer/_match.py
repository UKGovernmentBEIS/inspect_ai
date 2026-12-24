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
    r"""Scorer which matches text or a number.

    Args:
       location: Location to match at. "any" matches anywhere in the
          output; "exact" requires the output be exactly
          equal to the target (module whitespace, etc.)
       ignore_case: Do case insensitive comparison.
       numeric: Is this a numeric match? When True, currency symbols
          (`$`, `€`, `£`), thousands separators (`,`), and formatting
          markers (`*`, `_`) are stripped, and LaTeX box wrappers
          (`\boxed{...}`, `\fbox{...}`, `\beginboxed{...}`, `boxed{...}`,
          `fbox{...}`) and math delimiters (`\( ... \)`, `\[ ... \]`) are
          unwrapped (except under `location="exact"`) before numbers are
          normalized and compared. With `location="end"`, the backward scan
          stops at the last announced answer marker (e.g. `ANSWER:`,
          `Final answer is`, `Result =`) or the last boxed expression rather
          than falling through into earlier reasoning. When both the answer
          and the target parse as finite numbers with Python's ordinary
          float syntax and represent integers, they are compared exactly. Other pairs, including any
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
