import math
import re
import string
import unicodedata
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
    numeric_target = strip_numeric_punctuation(t) if numeric else t
    if numeric and _is_number(numeric_target):
        # the target is a number: extract the relevant number(s) from the
        # value, normalize both, and compare for numeric equality. we do
        # NOT fall through to the text comparison below because e.g.
        # "25".endswith("5") is True but 25 != 5.
        v = strip_numeric_punctuation(v)
        t = numeric_target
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
            keep_currency = any(unicodedata.category(c) == "Sc" for c in t)
            v = _strip_punctuation_keep_sign(v, keep_currency)
            t = _strip_punctuation_keep_sign(t, keep_currency)
        else:
            v = strip_punctuation(v)
            t = strip_punctuation(t)

    if numeric and t:
        matched = _match_text_at_number_boundary(v, t, location)
        # Historically these three symbols were optional under punctuation
        # stripping. Only retry on a bare amount, never another currency.
        if not matched and ignore_punctuation and re.match(r"-?[$€£]\.?\d", t):
            bare = re.sub(r"[$€£]", "", t, count=1)
            matched = _match_text_at_number_boundary(v, bare, location, bare_only=True)
        return answer, matched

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
    value: str,
    target: str,
    location: Literal["begin", "end", "any", "exact"],
    *,
    bare_only: bool = False,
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
    if target.startswith("-") and _starts_with_amount(target[1:]):
        # a minus right after an ASCII letter, digit, "%" or "°" is a hyphen
        # ("GPT-5", "40-5%"); text without spaces such as CJK keeps the sign
        before = r"(?<![A-Za-z\d%°])"
    elif _starts_with_amount(target):
        # any other minus right before the digits makes the number negative
        before = r"(?<!\d)(?<!\d,)(?<!\.)(?<!^-)(?<![^A-Za-z\d%°]-)"
        if re.match(r"[A-Za-z]{0,3}\$", target):
            before += r"(?<![A-Za-z])"
    after = r"(?![.,]?\d)" if target[-1].isdigit() else ""
    pattern = before + re.escape(target) + after
    if location == "begin":
        return re.match(pattern, value) is not None
    if location == "end":
        pattern += r"\Z"
    if not bare_only and not _starts_with_amount(target):
        return re.search(pattern, value) is not None
    # An invalid prefix must not hide a later valid match at "any".
    return any(
        _allows_amount_prefix(value, m.start(), bare_only)
        for m in re.finditer(pattern, value)
    )


# Keep the code list explicit. Treating any three letters as currency
# would reject ordinary answers such as "it was 5 million". Codes that are
# also common English words (ALL, CUP, MAD, RUB, TOP, TRY) are left out.
_CURRENCY_CODE = (
    r"(?:USD|EUR|GBP|CHF|JPY|CNY|RMB|INR|KRW|CAD|AUD|NZD|SGD|HKD|TWD|"
    r"BRL|MXN|ARS|CLP|SEK|NOK|DKK|ISK|PLN|CZK|HUF|RON|ZAR|NGN|EGP|KES|"
    r"AED|SAR|QAR|KWD|BHD|OMR|ILS|PKR|BDT|THB|IDR|MYR|VND)"
)
_IS_CURRENCY_CODE = re.compile(rf"{_CURRENCY_CODE}\Z", re.I)
_LETTER_PREFIX = re.compile(r"(?<![A-Za-z])[A-Za-z]{1,3}\Z")


def _is_currency_symbol(c: str) -> bool:
    return unicodedata.category(c) == "Sc"


def _skip_back(
    value: str, start: int, *, whitespace: Literal["all", "inline"] | None = None
) -> int:
    """Skip emphasis and the same Unicode whitespace as the amount patterns."""
    while start:
        char = value[start - 1]
        if char not in "*_":
            if whitespace is None or not char.isspace():
                break
            if whitespace == "inline" and char in "\r\n":
                break
        start -= 1
    return start


def _allows_amount_prefix(value: str, start: int, bare_only: bool) -> bool:
    """Check the currency and sign in front of an amount at `start`.

    Line breaks, spaces or emphasis can split the prefix, as in
    "-**US$** 5,000", "-USD $5,000" or "-AED 5,000". A minus that opens it
    makes the whole amount negative, so it never matches a target without
    one. With `bare_only` (the answer left out the target's `$`, `€` or
    `£`), any currency in front of the amount also blocks the match.
    """
    pos = _skip_back(value, start, whitespace="all")
    has_symbol = pos > 0 and _is_currency_symbol(value[pos - 1])
    if has_symbol:
        pos -= 1
        if pos and value[pos - 1] == "\\":
            pos -= 1
    letters_end = _skip_back(value, pos, whitespace="inline") if has_symbol else pos
    letters = _LETTER_PREFIX.search(value, max(0, letters_end - 4), letters_end)
    if letters:
        # region letters on a dollar sign ("US$") or a known code ("USD")
        is_code = (has_symbol and letters_end == pos) or bool(
            _IS_CURRENCY_CODE.match(letters.group())
        )
        pos = letters.start()
    else:
        is_code = False
    pos = _skip_back(value, pos)
    # Any letters count for the sign: a minus right before a word is never
    # a hyphen ("x-5"), so "-XYZ 5" is a negative amount.
    signed = (
        (has_symbol or letters is not None)
        and pos > 0
        and value[pos - 1] == "-"
        and re.match(r"[A-Za-z\d%°]", value[pos - 2 : pos - 1] or " ") is None
    )
    if signed:
        return False
    return not (bare_only and (has_symbol or is_code))


_MINUS_TO_ASCII = str.maketrans(dict.fromkeys(_MINUS_CHARS - {"-"}, "-"))


_SIGNED_LETTER_PREFIX = re.compile(
    r"[A-Za-z]{1,3}(?![A-Za-z])[*_]*[^\S\r\n]*[*_]*"
    r"(?:\\?(?P<symbol>[^\w\s])[*_]*\s*[*_]*)?(?=\.?\d)"
)


def _opens_letter_prefixed_amount(text: str) -> bool:
    """Letters such as "USD", "AED" or "USD $" followed by an amount."""
    m = _SIGNED_LETTER_PREFIX.match(text)
    return m is not None and (m["symbol"] is None or _is_currency_symbol(m["symbol"]))


def _starts_with_amount(text: str) -> bool:
    return bool(text) and (
        re.match(r"\.?\d", text) is not None
        or unicodedata.category(text[0]) == "Sc"
        or re.match(r"[A-Za-z]{1,3}\$", text) is not None
        or re.match(rf"{_CURRENCY_CODE}\s*[*_]*\.?\d", text, re.I) is not None
    )


def _strip_punctuation_keep_sign(s: str, keep_currency: bool) -> str:
    """Trim enclosing punctuation without splitting a signed or decimal number."""
    s = s.translate(_MINUS_TO_ASCII)
    # A closing math delimiter must not consume the next currency prefix
    # in an answer such as "$-5 million or $5 million", even when spaces
    # or emphasis come before the amount ("/$ 5 million", "/$**5 million**").
    # Emphasis or brackets may enclose the pair ("**$-5°C$**", "($-5°C$)").
    s = re.sub(
        r"^([*_(\[{]*)(\${1,2})(-\.?\d[^$\r\n]*)(?<![\s\\])\2"
        r"(?!\$|[*_]*[^\S\r\n]*[*_]*\.?\d)",
        r"\1\3",
        s,
    )

    def currency_prefix(m: re.Match[str]) -> str:
        if unicodedata.category(m["symbol"]) != "Sc":
            return m[0]
        prefix = (m["region"] or "") + m["symbol"] if keep_currency else ""
        return prefix + m["amount"]

    # Bind the whole prefix (e.g. US$ or ₹**) before removing grouping
    # commas. Only a target without currency can ignore the prefix.
    s = re.sub(
        r"(?<!\d)"
        r"(?:(?<=-)(?:\*\*?|__?)?(?P<region>[A-Za-z]{1,3}(?=\\?\$))?)?"
        r"\\?(?P<symbol>[^\w\s])(?:(?:\*\*?|__?)(?=[^\S\r\n]))?[^\S\r\n]*"
        r"(?P<em>\*\*?|__?)?(?P<amount>\.?\d+(?:[.,]\d+)*)(?P=em)?",
        currency_prefix,
        s,
    )
    # Emphasis can enclose just the code or the whole amount. Resolve it
    # before comma removal so the prefix check still sees the minus.
    s = re.sub(
        rf"(?<!\w)(\*\*?|__?)(-?{_CURRENCY_CODE})\1?(?=\s*[*_]*\.?\d)",
        r"\2",
        s,
        flags=re.I,
    )
    s = re.sub(r"(?<=-)(?:\*\*?|__?)(?=\.?\d)", "", s)
    s = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", s)
    # Preserve a leading $ across line breaks for the prefix check, but
    # still trim a closing math delimiter for a currency-free target.
    trim = string.whitespace + string.punctuation.replace("$", "")
    stripped = s.lstrip(trim).rstrip(trim if keep_currency else trim + "$")
    if _starts_with_amount(stripped) or _opens_letter_prefixed_amount(stripped):
        leading = s[: len(s) - len(s.lstrip(trim))]
        prefix = re.search(r"-?\.\Z|-(?=[*_]*\Z)", leading)
        if prefix:
            return prefix.group() + stripped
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
