import math
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Callable, Literal

from inspect_ai._util.text import (
    strip_numeric_punctuation,
    strip_punctuation,
)
from inspect_ai.scorer._unicode import unicode_number_to_float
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
    # Compare canonically equivalent spellings as the same text. Without
    # this, a decomposed accented letter (e plus a combining acute) is a
    # separate character from the letter before the target, so the word
    # boundary check sees no split and "de\u0301faire" matches "faire"
    # while the precomposed spelling does not.
    v = unicodedata.normalize("NFC", v)
    t = unicodedata.normalize("NFC", t)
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
        v = strip_punctuation(v)
        t = strip_punctuation(t)

    if location == "exact":
        return answer, v == t
    if not t:
        # Preserve the long-standing behaviour for a target that normalizes
        # to empty (for example "."): it is contained in any value.
        return answer, True
    return answer, _match_text_at_boundary(v, t, location)


# Sentence/enclosing punctuation only, including the full-width forms of
# those characters, the ideographic full stop ("42。", "（42）"), and the CJK
# corner brackets used as quotes ("「42」", "『42』", "【42】"). Operator
# characters (~ < > = etc.) are deliberately excluded: "<42", ">=42", "~42"
# express bounds or approximations, not the value itself, and trimming them
# would grade a hedge as the exact answer (false CORRECTs). U+FF0E
# FULLWIDTH FULL STOP is excluded too: like ASCII ".", it is a decimal
# separator ("．42" is 0.42).
_NUMERIC_PUNCTUATION_TRIM = "!?:;()[]{}'\"`！？：；（）［］｛｝＇＂｀。「」『』【】"


def _is_cased_letter(char: str) -> bool:
    # Letters in scripts with an upper and lower case distinction, such as
    # Latin, Greek and Cyrillic. Letters without case, such as Chinese
    # characters, return False.
    return char.isalpha() and char.lower() != char.upper()


def _splits_word_or_number(edge: str, neighbour: str) -> bool:
    # A match is blocked only where it would split two letters or a
    # number. A digit next to a letter is not a split: "60kg" still
    # matches a target of "60", and "5km" still matches "km", as both
    # are correct answers with the unit written against the number.
    # An underscore in the target joins the characters on either side,
    # so it blocks next to a letter, a digit or another underscore. An
    # underscore in the value is handled by the boundary checks below,
    # which tell a standalone emphasis wrapper ("_valid_") apart from
    # an underscore inside a word ("my_valid", "valid_2").
    if edge == "_":
        return neighbour == "_" or neighbour.isdigit() or _is_cased_letter(neighbour)
    if neighbour == "_":
        return False
    if _is_cased_letter(edge) and _is_cased_letter(neighbour):
        return True
    return edge.isdigit() and neighbour.isdigit()


def _is_underscore_wrapper(run_length: int, outside: str) -> bool:
    # Whether a run of underscores next to a match is emphasis around
    # a standalone label, as in "_valid_" or "__valid__". The character
    # on the far side of the run decides: in "my_valid" and "valid_2"
    # it is a letter or digit, so the underscore joins a longer word
    # and is no wrapper. An empty outside means the run sits at the
    # start or end of the value.
    if not 1 <= run_length <= 2:
        return False
    return not (outside.isdigit() or _is_cased_letter(outside))


def _match_text_at_boundary(
    value: str, target: str, location: Literal["begin", "end", "any", "exact"]
) -> bool:
    """Match a text target without splitting a word or a number.

    A plain suffix, prefix or substring test grades the wrong label as
    correct when one label is the tail of another: "invalid" ends with
    "valid", and "disagree" contains "agree". It likewise accepts "160%"
    for a target of "60%". So a match may not split two cased letters or
    a number: where the target begins or ends with a cased letter, the
    neighbouring character may not be a cased letter, and where it begins
    or ends with a digit, the neighbour may not be a digit or continue a
    decimal. A digit next to a letter does not block the match, so
    "60kg" still matches a target of "60" and "5km" still matches "km".
    An underscore inside a word joins its two sides, so "my_valid" and
    "valid_2" do not match "valid", while a standalone label wrapped in
    one or two underscores as emphasis, "_valid_" or "__valid__", does.

    Only cased letters count towards a word boundary, so a target in a
    script written without spaces can still be found inside a longer
    string, where a word boundary is not defined by spacing. The same rule
    covers labels in cased scripts beyond Latin: "неверно" does not match
    a target of "верно", while a standalone "верно" still does.
    """
    if location == "exact":
        return value == target
    if location == "begin":
        starts = [0] if value.startswith(target) else []
    elif location == "end":
        start = len(value) - len(target)
        starts = [start] if start >= 0 and value.endswith(target) else []
    else:
        starts = []
        start = value.find(target)
        while start != -1:
            starts.append(start)
            start = value.find(target, start + 1)
    return any(
        _has_boundary_before(value, target, start)
        and _has_boundary_after(value, target, start + len(target))
        for start in starts
    )


def _has_boundary_before(value: str, target: str, start: int) -> bool:
    if start == 0:
        return True
    first = target[0]
    previous = value[start - 1]
    if previous == "_" and first != "_":
        run_start = start - 1
        while run_start > 0 and value[run_start - 1] == "_":
            run_start -= 1
        outside = value[run_start - 1] if run_start > 0 else ""
        return _is_underscore_wrapper(start - run_start, outside)
    if _splits_word_or_number(first, previous):
        return False
    if first.isdigit():
        return not (previous in ".," and start >= 2 and value[start - 2].isdecimal())
    return True


def _has_boundary_after(value: str, target: str, end: int) -> bool:
    if end == len(value):
        return True
    last = target[-1]
    following = value[end]
    if following == "_" and last != "_":
        run_end = end + 1
        while run_end < len(value) and value[run_end] == "_":
            run_end += 1
        outside = value[run_end] if run_end < len(value) else ""
        return _is_underscore_wrapper(run_end - end, outside)
    if _splits_word_or_number(last, following):
        return False
    if last.isdigit():
        return not (
            following in ".," and end + 1 < len(value) and value[end + 1].isdecimal()
        )
    return True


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
