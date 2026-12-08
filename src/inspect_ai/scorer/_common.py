import math
import re
import string
from typing import Callable, Literal

from inspect_ai._util.text import (
    strip_numeric_punctuation,
    strip_punctuation,
)
from inspect_ai.scorer._unicode import _MINUS_CHARS, unicode_number_to_float
from inspect_ai.solver._task_state import TaskState

from ._metric import CORRECT, INCORRECT, Score
from ._scorer import Scorer
from ._target import Target


def no_response(completion: str) -> bool:
    """Whether the model produced nothing that could be scored.

    An empty or whitespace-only completion never produced output that could
    violate a format, so `no_response` is the correct `ScoreReason` for it
    rather than `invalid_response_format`.

    Args:
        completion: The raw model completion, never an extracted answer.

    Returns:
        True when the raw completion is empty or whitespace only.
    """
    return not completion.strip()


def str_match_scorer(match: Callable[[str, str], tuple[str, bool]]) -> Scorer:
    """Scorer that uses a matching function.

    The matching function returns tuple[str,bool], where str is the answer
    extracted from the model output and bool is whether it matched the target
    """

    async def score(state: TaskState, target: Target) -> Score:
        # Decided once, above the loop, because a raw-empty completion can reach
        # the CORRECT return as well as the INCORRECT one. match() with a target
        # of "." normalizes that target to empty, and "".endswith("") is True;
        # includes() with an empty target is contained in anything. Both score
        # CORRECT off a completion the model never produced. The accepted scope
        # tags a raw-empty completion regardless of the value it ended up with,
        # so the value is preserved here and only the reason is added.
        empty = no_response(state.output.completion or "")
        answer: str | None = None
        for value in target:
            answer, matched = match(state.output.completion, value)
            if matched:
                return Score(
                    value=CORRECT,
                    answer=answer,
                    reason="no_response" if empty else None,
                    explanation=state.output.completion,
                )

        return Score(
            value=INCORRECT,
            answer=answer,
            reason="no_response" if empty else None,
            explanation=state.output.completion,
        )

    return score


def match_str(
    value: str,
    target: str,
    location: Literal["begin", "end", "any", "exact"] = "end",
    ignore_case: bool = True,
    ignore_punctuation: bool = True,
    numeric: bool = False,
) -> tuple[str, bool]:
    # strip ws
    v = value.strip()
    t = target.strip()

    # baseline answer (will only change for numeric)
    answer = v

    # further cleanup
    if ignore_case:
        v = v.casefold()
        t = t.casefold()
    if numeric:
        t = strip_numeric_punctuation(_SEPARATOR_BEFORE_MINUS.sub(" ", t))
    if numeric and _is_number(t):
        # the target is a number: extract the relevant number(s) from the
        # value, normalize both, and compare for numeric equality. we do
        # NOT fall through to the text comparison below because e.g.
        # "25".endswith("5") is True but 25 != 5.
        v = strip_numeric_punctuation(v)
        t = normalize_number(t)
        words = re.split(r"\s+", v)
        if location == "begin":
            v = first_number_normalized(words)
        elif location == "end":
            words.reverse()
            v = first_number_normalized(words)
        elif location == "exact":
            # exact stays actually exact: no punctuation trimming, so
            # "(42)" does not match a target of "42" under exact
            v = normalize_number(v, trim_punctuation=False)
        else:
            # location == "any": match if any number in the value equals t
            for number in all_numbers_normalized(words):
                if number == t:
                    return number, True
            return answer, False
        answer = v
        return answer, v == t
    elif ignore_punctuation:
        if numeric:
            # the target already had its numeric punctuation stripped above
            v = _SEPARATOR_BEFORE_MINUS.sub(" ", v)
            v = _strip_punctuation_keep_sign(strip_numeric_punctuation(v))
            t = _strip_punctuation_keep_sign(t)
        else:
            v = strip_punctuation(v)
            t = strip_punctuation(t)

    if numeric and t:
        return answer, _match_text_at_number_boundary(v, t, location)

    # comparisons
    if location == "begin":
        return answer, v.startswith(t)
    elif location == "end":
        return answer, v.endswith(t)
    elif location == "exact":
        return answer, v == t
    else:
        return answer, t in v


# Sentence/enclosing punctuation only, including the full-width forms of
# those characters, the ideographic full stop ("42。", "（42）"), and the CJK
# corner brackets used as quotes ("「42」", "『42』", "【42】"). Operator
# characters (~ < > = etc.) are deliberately excluded: "<42", ">=42", "~42"
# express bounds or approximations, not the value itself, and trimming them
# would grade a hedge as the exact answer (false CORRECTs). U+FF0E
# FULLWIDTH FULL STOP is excluded too: like ASCII ".", it is a decimal
# separator ("．42" is 0.42).
_NUMERIC_PUNCTUATION_TRIM = "!?:;()[]{}'\"`！？：；（）［］｛｝＇＂｀。「」『』【】"


def _match_text_at_number_boundary(
    value: str, target: str, location: Literal["begin", "end", "any", "exact"]
) -> bool:
    """Match a non-numeric target under `numeric=True` without splitting a number.

    A target such as "60%" is compared as text, but a plain suffix, prefix or
    substring test would accept "160%" (or "5%" in "25"), so the match may not
    continue a digit run or decimal on the side where the target has a digit.
    A minus sign that opens a number is part of it, so "-5%" and "5%" do not
    match each other.
    """
    if location == "exact":
        return value == target
    before = ""
    if target.startswith("-") and target[1:2].isdigit():
        # a minus right after an ASCII letter, digit, "%" or "°" is a hyphen
        # ("GPT-5", "40-5%"); text without spaces such as CJK keeps the sign
        before = r"(?<![A-Za-z\d%°])"
    elif target[:1].isdigit():
        # any other minus right before the digits makes the number negative
        before = r"(?<!\d)(?<!\d[.,])(?<!^-)(?<![^A-Za-z\d%°]-)"
    after = r"(?![.,]?\d)" if target[-1].isdigit() else ""
    pattern = before + re.escape(target) + after
    if location == "begin":
        return re.match(pattern, value) is not None
    elif location == "end":
        return re.search(pattern + r"\Z", value) is not None
    else:
        return re.search(pattern, value) is not None


_MINUS_TO_ASCII = str.maketrans(dict.fromkeys(_MINUS_CHARS - {"-"}, "-"))

# strip_numeric_punctuation deletes these separators, which would join a
# negative number to the text before it ("-3%,-5%" -> "-3%-5%")
_SEPARATOR_BEFORE_MINUS = re.compile(
    "[,*_](?=[" + re.escape("".join(sorted(_MINUS_CHARS))) + r"]\d)"
)


def _strip_punctuation_keep_sign(s: str) -> str:
    """`strip_punctuation`, keeping a minus sign directly before a number.

    Unicode minus signs become "-" first, as they do for numeric targets.
    """
    s = s.translate(_MINUS_TO_ASCII)
    stripped = strip_punctuation(s)
    leading = s[: len(s) - len(s.lstrip(string.whitespace + string.punctuation))]
    if stripped[:1].isdigit() and leading.endswith("-"):
        return f"-{stripped}"
    return stripped


def _clean_numeric_word(s: str) -> str:
    return s.strip(_NUMERIC_PUNCTUATION_TRIM)


def _parse_number(s: str, *, trim_punctuation: bool = True) -> float | None:
    """Parse `s` as a finite number, or None.

    Recognises plain float syntax (signs, decimals, exponents) and the
    full set of inputs handled by ``unicode_number_to_float`` (unicode
    minus, vulgar fractions, superscripts, Chinese numerals, fullwidth
    digits, locale grouping). Rejects strings with trailing non-numeric
    content (so ``"5 some text"`` returns None). Sentence/enclosing
    punctuation attached to the number ("42!", "(42)", "42。") is trimmed unless
    ``trim_punctuation=False`` — the ``location="exact"`` path passes False
    so that exact stays actually exact. ``nan`` and ``inf`` also return None.
    """
    s_cleaned = _clean_numeric_word(s) if trim_punctuation else s
    for parse in (float, unicode_number_to_float):
        try:
            num = parse(s_cleaned)
        except ValueError:
            continue
        if math.isfinite(num):
            return num
    return None


def _is_number(s: str) -> bool:
    return _parse_number(s) is not None


def first_number_normalized(words: list[str]) -> str:
    number = next((word for word in words if _is_number(word)), None)
    return normalize_number(number) if number is not None else ""


def all_numbers_normalized(words: list[str]) -> list[str]:
    return [normalize_number(word) for word in words if _is_number(word)]


def normalize_number(
    number: str, precision: int = 5, *, trim_punctuation: bool = True
) -> str:
    num = _parse_number(number, trim_punctuation=trim_punctuation)
    if num is None:
        return number
    return format(num, f".{precision}g")
