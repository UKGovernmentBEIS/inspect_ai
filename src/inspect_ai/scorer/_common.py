import math
import re
import string
from decimal import Decimal, InvalidOperation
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
    # Decide from the original target whether its minus is attached to a
    # number. Removing "$", "*" or "," below must not create one, as in
    # "-$5 million" or "-*5%*", which score as they do without this check.
    target_attached_minus = re.match(r"[^\w\s]*-\.?[0-9]", t) is not None
    if numeric:
        t = strip_numeric_punctuation(t)
    if numeric and _is_number(t):
        # the target is a number: extract the relevant number(s) from the
        # value, normalize both, and compare for numeric equality. we do
        # NOT fall through to the text comparison below because e.g.
        # "25".endswith("5") is True but 25 != 5.
        v = strip_numeric_punctuation(v)
        words = re.split(r"\s+", v)
        if location == "any":
            # match if any number in the value equals t
            for word in words:
                if _is_number(word) and _numbers_equal(word, t):
                    return normalize_number(word), True
            return answer, False
        if location == "exact":
            # exact stays actually exact: no punctuation trimming, so
            # "(42)" does not match a target of "42" under exact
            answer = normalize_number(v, trim_punctuation=False)
            return answer, _numbers_equal(v, t, trim_punctuation=False)
        if location == "end":
            words.reverse()
        number = next((word for word in words if _is_number(word)), None)
        if number is None:
            return "", False
        return normalize_number(number), _numbers_equal(number, t)
    elif ignore_punctuation:
        if numeric:
            v = _strip_punctuation_keep_attached_minus(v)
            t = _strip_punctuation_keep_attached_minus(t)
            if not target_attached_minus and re.match(r"-\.?[0-9]", t):
                t = t[1:]
        else:
            v = strip_punctuation(v)
            t = strip_punctuation(t)

    if numeric and t:
        # A unicode minus attached to a number is the same sign as "-".
        unicode_minus = "[" + "".join(_MINUS_CHARS - {"-"}) + r"](?=\.?[0-9])"
        return answer, _match_text_at_number_boundary(
            re.sub(unicode_minus, "-", v), re.sub(unicode_minus, "-", t), location
        )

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
    A minus directly attached to a number is its sign, so "-5%" and "5%" do
    not match each other. A hyphen after a digit, "%" or degree sign is a
    range ("40-60%"), not a sign.
    """
    if location == "exact":
        return value == target
    if re.match(r"-\.?[0-9]", target):
        # the sign must open the number: "GPT-5" and "40-5%" are not "-5%".
        # The letter class is ASCII so text without spaces, such as CJK,
        # still reads the minus as a sign.
        before = r"(?<![A-Za-z0-9_%°])"
    else:
        before = r"(?<!\d)(?<!\d[.,])" if target[0].isdigit() else ""
        if re.match(r"\.?[0-9]", target) or target[0].isdigit():
            before += r"(?<!^-)(?<![^A-Za-z0-9_%°]-)(?<!-\.)"
    after = r"(?![.,]?\d)" if target[-1].isdigit() else ""
    pattern = before + re.escape(target) + after
    if location == "begin":
        return re.match(pattern, value) is not None
    elif location == "end":
        return re.search(pattern + r"\Z", value) is not None
    else:
        return re.search(pattern, value) is not None


def _strip_punctuation_keep_attached_minus(s: str) -> str:
    """Strip enclosing punctuation, keeping a minus attached to a number.

    ``strip_punctuation("-5%")`` would drop the sign along with the other
    leading punctuation. Only a minus directly before the digits (or the
    decimal point) is kept, so "- 5%" and "-$5" strip as they always have.
    """
    stripped = strip_punctuation(s)
    if not stripped or not stripped[0].isdigit():
        return stripped
    leading = s[: len(s) - len(s.lstrip(string.whitespace + string.punctuation))]
    sign = re.search(r"-\.?\Z", leading)
    return sign.group() + stripped if sign else stripped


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


def _exact_integer(s: str, *, trim_punctuation: bool = True) -> int | None:
    """The integer `s` denotes, when plain float syntax parses it exactly.

    Returns None for non-integers, for values float() rejects or makes
    non-finite (so "1e999" stays rejected), and for anything only the
    Unicode fallback accepts: a fallback parse goes through float, so an
    integral result there is still approximate. The finite-float check also
    bounds the int() conversion (at most ~309 digits), so an answer like
    "1e999999999" cannot stall scoring.
    """
    s_cleaned = _clean_numeric_word(s) if trim_punctuation else s
    try:
        if not math.isfinite(float(s_cleaned)):
            return None
        d = Decimal(s_cleaned)
    except (ValueError, InvalidOperation):
        return None
    return int(d) if d == d.to_integral_value() else None


def _numbers_equal(value: str, target: str, *, trim_punctuation: bool = True) -> bool:
    """Exact comparison when both sides are exact integers, else the .5g float path.

    `trim_punctuation` applies to the value only; the target is always trimmed.
    """
    iv = _exact_integer(value, trim_punctuation=trim_punctuation)
    it = _exact_integer(target)
    if iv is not None and it is not None:
        return iv == it
    return normalize_number(
        value, trim_punctuation=trim_punctuation
    ) == normalize_number(target)


def _is_number(s: str) -> bool:
    return _parse_number(s) is not None


def normalize_number(
    number: str, precision: int = 5, *, trim_punctuation: bool = True
) -> str:
    num = _parse_number(number, trim_punctuation=trim_punctuation)
    if num is None:
        return number
    return format(num, f".{precision}g")
