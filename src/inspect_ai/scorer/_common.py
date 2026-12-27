import math
import re
from decimal import Decimal, InvalidOperation
from typing import Callable, Literal, NamedTuple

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
    if numeric:
        t = strip_numeric_punctuation(t)
    if numeric and _is_number(t):
        # the target is a number: extract the relevant number(s) from the
        # value, normalize both, and compare for numeric equality. we do
        # NOT fall through to the text comparison below because e.g.
        # "25".endswith("5") is True but 25 != 5.
        if location == "exact":
            # exact stays actually exact: no punctuation trimming or box
            # unwrapping, so "(42)" and "\boxed{42}" do not match "42"
            v = strip_numeric_punctuation(_protect_compound_numeric_tokens(v))
            answer = normalize_number(v, trim_punctuation=False)
            return answer, _numbers_equal(v, t, trim_punctuation=False)
        unwrapped = _unwrap_boxed(v)
        v = unwrapped.text
        if location == "end":
            v = v[_end_scan_start(v, unwrapped.last_box_start) :]
        v = strip_numeric_punctuation(_protect_compound_numeric_tokens(v))
        words = [word for word in re.split(r"\s+", v) if word]
        if location == "any":
            # match if any number in the value equals t
            for word in words:
                if _is_number(word) and _numbers_equal(word, t):
                    return normalize_number(word), True
            return answer, False
        if location == "end":
            words.reverse()
        number = next((word for word in words if _is_number(word)), None)
        if number is None:
            return "", False
        return normalize_number(number), _numbers_equal(number, t)
    else:
        if numeric and location != "exact":
            v = _unwrap_boxed(v).text
        if ignore_punctuation:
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

_BOX_TOKEN = re.compile(
    r"(?P<esc>\\[{}])"
    r"|(?P<box>(?i:\\(?:beginboxed|boxed|fbox)|(?<![A-Za-z\\])(?:boxed|fbox|oxed))[ \t]*+\{)"
    r"|(?P<style>(?i:\\(?:text(?:bf|it|tt|rm|sf)?|math(?:bf|rm|it|sf|tt)|mbox|hbox))[ \t]*+\{)"
    r"|(?P<brace>[{}])"
)
_LATEX_MATH_DELIMITER = re.compile(r"\\[()\[\]]")
_ESCAPED_PERCENT = re.compile(r"(?<!\\)\\%")
_LEFT_RIGHT_DELIMITER = re.compile(r"(?i)\\(?:left|right)(?![A-Za-z])")
_UNARY_SIGN_LATEX_SPACE = re.compile(
    r"(?i)(^|[\r\n:=：＝([{（［｛「『【\"'$,£€*_<>][ \t]*+|[A-Za-z][ \t]++)"
    r"([+\-\u2212\uff0d\u2013])"
    r"(?:[ \t]*+\\(?:quad|qquad|[,;! ]))+[ \t]*+"
)
_LEADING_UNARY_SPACE = re.compile(
    r"^([$,£€*_(\[{]*+[+\-\u2212\uff0d\u2013])[ \t]++(?=[$,£€*_\d.])"
)
_PERCENT_LEADING_SPACE = re.compile(r"(?<=\d)([*_)\]}]*+)[ \t]++(?=[%％])")
_THIN_SPACE_GROUPING = re.compile(r"(?<![.\d])\d{1,3}(?:\\,\d{3})++(?!(?:\\,)?\d)")
_LATEX_SPACE_COMMAND = re.compile(r"(?i)\\(?:quad|qquad|[,;! ])")
_DIGIT_COMMA_RUN = re.compile(r"(?P<dec>\.\d*)?\d+(?:,\d+)+")
_VALID_THOUSANDS_GROUPING = re.compile(r"\d{1,3}(?:,\d{3})+")
_INFIX_MULTIPLY = re.compile(r"(?<=[\d)])\*+(?=[\d(])")
_REMAINING_LATEX_COMMAND = re.compile(r"\\[A-Za-z]+")
_STANDALONE_EQUALS = re.compile(r"(?<![<>!])=(?!=)")
_BOX_LEADING_OPERATOR = re.compile(r"^[<>~≤≥≈＜＞～]|^!=")
_BOX_BINARY_OPERATOR = re.compile(
    r"[\^±\*×÷]|(?<=\S)[ \t]*+\+|(?<![A-Za-z])/(?![A-Za-z])|(?<=\S)[ \t]++-[ \t]++(?=\S)"
)
_OUTER_EMPHASIS = re.compile(r"^(?:\*\*|\*|_)(.*)(?:\*\*|\*|_)$")

_FORMATTING_WRAPPER_CHARS = "$,£€*_"
_UNARY_SIGN_CHARS = "-+\u2212\uff0d\u2013"
_UNARY_SIGN_PREDECESSORS = ":=：＝([{（［｛「『【\"'$,£€*_<>"
_INEQUALITY_PREFIX_CHARS = "<>~≤≥≈＜＞～"
_BOX_ATTACHED_PREFIX_CHARS = _UNARY_SIGN_CHARS + _INEQUALITY_PREFIX_CHARS + "!=$,£€*_"
_BOX_CLOSING_NO_SPACE_CHARS = ".!?,;:)]}'\"`！？，；：）］｝＇＂｀。」』】"

# Announced-answer prefixes that bound the backward numeric scan for
# `location="end"`. Detection is always case-insensitive (`ignore_case`
# governs value/target comparison, not where the scan starts), matching
# `math()` in `_math.py`.
#
# Explicit label markers (`ANSWER:`, `Final answer =`, line-leading `Result:`)
# bound unconditionally. Natural-language `"is"` sentences (`The answer is ...`,
# `Final answer is ...`) are anchored to line/sentence starts and checked so
# trailing verification prose (`"The answer is reasonable."`, `"The result is
# an even integer."`, `"As a result: we are done."`) does not swallow an
# earlier answer. Quantifiers are possessive for O(n) scanning.
_SENTENCE_START = (
    r"(?:^|[\r\n]|[.!?;。！？；]['\"”’)\]}）］｝」』】]*+[ \t]++)[*_>#\- \t]*+"
)
_STRONG_ANSWER_MARKER = re.compile(
    r"(?i)(?:"
    + _SENTENCE_START
    + r"(?:final[ \t]++answer|answer|result)[*_]*+[ \t]*+[:=：＝]"
    + r"|\b(?:final[ \t]++answer[*_]*+[ \t]*+[:=：＝]|answer[*_]*+[ \t]*+[:：])"
    + r"|"
    + _SENTENCE_START
    + r"(?:(?:therefore|thus|so|hence)\b[, \t]*+)?+"
    + r"(?:(?:the|my|our)[ \t]++)?+final[ \t]++answer[ \t]++is[*_]*+[ \t]*+[:=：＝]"
    + r")[*_ \t]*+"
)
_PROSE_ANSWER_IS_MARKER = re.compile(
    r"(?i)"
    + _SENTENCE_START
    + r"(?:(?:therefore|thus|so|hence)\b[, \t]*+)?+"
    + r"(?:(?:the|my|our)[ \t]++)?+(?:final[ \t]++answer|answer|result)[ \t]++is\b[*_ \t]*+"
)
_ABSTENTION_ANSWER_MARKER = re.compile(
    r"(?i)"
    + _SENTENCE_START
    + r"(?:(?:therefore|thus|so|hence)\b[, \t]*+)?+"
    + r"(?:(?:the|my|our)[ \t]++)?+"
    + r"(?:final[ \t]++answer|answer|result)[ \t]++"
    + r"(?:(?:cannot|can't|could[ \t]++not)[ \t]++be[ \t]++"
    + r"(?:determined|computed|calculated|found|known|solved|established)"
    + r"|does[ \t]++not[ \t]++exist"
    + r"|is[ \t]++not[ \t]++(?:determinable|determined|defined|possible|known|available|given))\b"
)
_CLAUSE_TERMINATOR = re.compile(r"[\r\n]|[.!?;。！？；](?!\d)")
_CLAUSE_VALUE_OR_ABSTENTION = re.compile(
    r"(?i)\d|\\[A-Za-z]"
    r"|^[ \t\"'([{$*_]*+[<>~≤≥≈＜＞～]"
    r"|\b(?:unknown|undefined|undetermined|indeterminate|indeterminable"
    r"|unanswerable|impossible|none|null|nan|inf(?:init[ey])?|n/a|na|dne"
    r"|no[ \t]++(?:unique[ \t]++|real[ \t]++|valid[ \t]++)?(?:solution|answer|value|root|number)"
    r"|not[ \t]++(?:uniquely[ \t]++)?(?:determinable|determined|defined|possible|available|given|known|computable|solvable|applicable|exist(?:ing)?)"
    r"|(?:does|do|did)[ \t]++not[ \t]++exist"
    r"|(?:cannot|can't|could[ \t]++not|unable[ \t]++to)[ \t]++(?:be[ \t]++)?(?:determined?|computed?|calculated?|found|known|solved?|answered?|established?|evaluated?|ascertained?)"
    r"|insufficient[ \t]++(?:information|data))\b"
)


class _UnwrappedBoxes(NamedTuple):
    text: str
    last_box_start: int


class _BoxStackFrame:
    __slots__ = ("kind", "literal_open", "out_idx", "out_pos", "has_child_box")

    def __init__(
        self,
        kind: Literal["box", "style", "brace"],
        literal_open: str,
        out_idx: int,
        out_pos: int,
    ) -> None:
        self.kind = kind
        self.literal_open = literal_open
        self.out_idx = out_idx
        self.out_pos = out_pos
        self.has_child_box = False


def _protect_compound_numeric_tokens(s: str) -> str:
    def _replace_comma_run(m: re.Match[str]) -> str:
        raw = m.group(0)
        if m.group("dec") is None and _VALID_THOUSANDS_GROUPING.fullmatch(raw):
            return raw
        return raw.replace(",", ";")

    s = _DIGIT_COMMA_RUN.sub(_replace_comma_run, s)
    return _INFIX_MULTIPLY.sub("×", s)


def _clause_has_value_or_abstention(clause: str) -> bool:
    if not clause:
        return False
    if _CLAUSE_VALUE_OR_ABSTENTION.search(clause):
        return True
    cleaned = strip_numeric_punctuation(_protect_compound_numeric_tokens(clause))
    return any(_is_number(word) for word in re.split(r"\s+", cleaned) if word)


def _end_scan_start(v: str, last_box_start: int) -> int:
    strong_end = 0
    for marker in _STRONG_ANSWER_MARKER.finditer(v):
        strong_end = marker.end()
    abstention_end = 0
    for marker in _ABSTENTION_ANSWER_MARKER.finditer(v):
        abstention_end = marker.end()
    bound = max(last_box_start, strong_end, abstention_end)

    prose_matches = list(_PROSE_ANSWER_IS_MARKER.finditer(v, bound))
    for idx in range(len(prose_matches) - 1, -1, -1):
        start = prose_matches[idx].end()
        max_end = (
            prose_matches[idx + 1].start() if idx + 1 < len(prose_matches) else len(v)
        )
        term = _CLAUSE_TERMINATOR.search(v, start, max_end)
        clause_end = term.start() if term is not None else max_end
        if _clause_has_value_or_abstention(v[start:clause_end]):
            return start

    return bound


def _space_needed_after_chars(ch: str, prev_ch: str) -> bool:
    if not ch or ch.isspace():
        return False
    if ch in _UNARY_SIGN_CHARS:
        return not (
            not prev_ch or prev_ch.isspace() or prev_ch in _UNARY_SIGN_PREDECESSORS
        )
    if ch in _INEQUALITY_PREFIX_CHARS:
        return False
    if ch == "=" and prev_ch in "<>!":
        return False
    return True


def _needs_leading_space(chunks: list[str]) -> bool:
    """Whether a space is needed before an unwrapped box or text/font macro."""
    ch = ""
    for chunk in reversed(chunks):
        for idx in range(len(chunk) - 1, -1, -1):
            c = chunk[idx]
            if not ch:
                if c in _FORMATTING_WRAPPER_CHARS:
                    continue
                ch = c
            else:
                return _space_needed_after_chars(ch, c)
    return _space_needed_after_chars(ch, "")


def _needs_trailing_space(text: str, pos: int) -> bool:
    """Whether a space is needed after a closed box or text/font macro."""
    idx = pos
    while idx < len(text) and text[idx] in _FORMATTING_WRAPPER_CHARS:
        idx += 1
    if idx >= len(text) or text[idx].isspace():
        return False
    if text[idx] in "%％":
        return False
    if text[idx] in _BOX_CLOSING_NO_SPACE_CHARS:
        return False
    return True


def _normalize_box_inner(inner: str) -> str:
    r"""Normalize the content of a closed answer box (`\boxed{...}`, `\fbox{...}`)."""
    cleaned = _LEFT_RIGHT_DELIMITER.sub("", inner)
    cleaned = _THIN_SPACE_GROUPING.sub(
        lambda m: m.group(0).replace(r"\,", ","), cleaned
    )
    cleaned = _LATEX_SPACE_COMMAND.sub(" ", cleaned).strip()
    if not cleaned:
        return ""

    rhs = _STANDALONE_EQUALS.split(cleaned)[-1].strip()
    if not rhs:
        return re.sub(r"\s+", "", cleaned)

    while (emph := _OUTER_EMPHASIS.match(rhs)) is not None:
        inner_emph = emph.group(1).strip()
        if not inner_emph:
            break
        rhs = inner_emph
    rhs = _LEADING_UNARY_SPACE.sub(r"\1", rhs)
    rhs = _PERCENT_LEADING_SPACE.sub(r"\1", rhs)

    rhs_protected = _protect_compound_numeric_tokens(rhs)
    stripped_rhs = strip_numeric_punctuation(rhs_protected)
    words = [w for w in re.split(r"\s+", stripped_rhs) if w]
    if len(words) == 1 and _is_number(words[0]):
        return rhs_protected

    num_count = sum(1 for w in words if _is_number(w))
    if (
        _REMAINING_LATEX_COMMAND.search(rhs_protected)
        or _BOX_LEADING_OPERATOR.search(rhs_protected)
        or _BOX_BINARY_OPERATOR.search(rhs_protected)
        or num_count > 1
    ):
        # Collapse compound expressions (e.g. `\frac{ 18 }{ 7 }`, `18 / 7`,
        # `3 * 6`, `2 \pi`, `(3, 18)`) into a single non-numeric token so
        # operand fragments are not graded as standalone answers.
        collapsed = rhs_protected.replace("*", "×").replace(",", ";").replace("_", ":")
        collapsed = re.sub(r"\s+", "", collapsed)
        if _is_number(strip_numeric_punctuation(collapsed)):
            return "~" + collapsed
        return collapsed

    return rhs_protected


def _unwrap_boxed(text: str) -> _UnwrappedBoxes:
    """Unwrap LaTeX box and text-styling macros in linear time without recursion.

    `last_box_start` is the start index in `text` (after unwrapping) of the
    last answer box (including any attached sign/operator prefix, or an
    unclosed answer box at the end of the text), or `0` when no answer box is
    present.
    """
    text = _LATEX_MATH_DELIMITER.sub(" ", text)
    text = _ESCAPED_PERCENT.sub("%", text)
    text = _UNARY_SIGN_LATEX_SPACE.sub(r"\1\2", text)
    text = _THIN_SPACE_GROUPING.sub(lambda m: m.group(0).replace(r"\,", ","), text)
    text = _LATEX_SPACE_COMMAND.sub(" ", text)
    if "{" not in text:
        return _UnwrappedBoxes(
            text=_PERCENT_LEADING_SPACE.sub(r"\1", text), last_box_start=0
        )

    out: list[str] = []
    out_chars = 0
    stack: list[_BoxStackFrame] = []
    last_box_pos: int | None = None
    last_box_idx: int | None = None
    ubox_stack_pos: int | None = None
    pos = 0

    for m in _BOX_TOKEN.finditer(text):
        if m.start() > pos:
            seg = text[pos : m.start()]
            out.append(seg)
            out_chars += len(seg)

        if m.group("esc") is not None:
            tok = m.group("esc")
            out.append(tok)
            out_chars += len(tok)
        elif m.group("brace") is not None:
            tok = m.group("brace")
            if tok == "{":
                if stack:
                    stack.append(_BoxStackFrame("brace", "{", len(out), out_chars))
                out.append("{")
                out_chars += 1
            elif stack:
                frame = stack.pop()
                if frame.kind == "brace":
                    out.append("}")
                    out_chars += 1
                    if stack and frame.has_child_box:
                        stack[-1].has_child_box = True
                elif frame.kind == "style":
                    if (
                        out_chars > frame.out_pos
                        and not out[-1].endswith((" ", "\t", "\r", "\n"))
                        and _needs_trailing_space(text, m.end())
                    ):
                        out.append(" ")
                        out_chars += 1
                    if stack and frame.has_child_box:
                        stack[-1].has_child_box = True
                else:
                    if not frame.has_child_box:
                        inner = "".join(out[frame.out_idx :])
                        piece = _normalize_box_inner(inner)
                        del out[frame.out_idx :]
                        out_chars = frame.out_pos
                        last_box_pos = frame.out_pos
                        last_box_idx = frame.out_idx
                        ubox_stack_pos = None
                        if piece:
                            out.append(piece)
                            out_chars += len(piece)
                            if _needs_trailing_space(text, m.end()):
                                out.append(" ")
                                out_chars += 1
                    elif (
                        out_chars > frame.out_pos
                        and not out[-1].endswith((" ", "\t", "\r", "\n"))
                        and _needs_trailing_space(text, m.end())
                    ):
                        out.append(" ")
                        out_chars += 1
                    if stack:
                        stack[-1].has_child_box = True
            else:
                out.append("}")
                out_chars += 1
        else:
            is_box = m.group("box") is not None
            kind: Literal["box", "style"] = "box" if is_box else "style"
            if _needs_leading_space(out):
                out.append(" ")
                out_chars += 1
            stack.append(_BoxStackFrame(kind, m.group(0), len(out), out_chars))
        pos = m.end()

    if pos < len(text):
        seg = text[pos:]
        out.append(seg)
        out_chars += len(seg)

    if stack:
        for stack_pos in range(len(stack) - 1, -1, -1):
            ubox = stack[stack_pos]
            if ubox.kind == "box":
                if last_box_pos is None or ubox.out_pos >= last_box_pos:
                    last_box_pos = ubox.out_pos
                    last_box_idx = ubox.out_idx
                    ubox_stack_pos = stack_pos
                break

        inserts: dict[int, list[str]] = {}
        extra_before_last = 0
        for stack_pos, frame in enumerate(stack):
            if frame.kind in ("box", "style"):
                inserts.setdefault(frame.out_idx, []).append(frame.literal_open)
                if last_box_idx is not None and (
                    frame.out_idx < last_box_idx
                    or (
                        ubox_stack_pos is not None
                        and frame.out_idx == last_box_idx
                        and stack_pos < ubox_stack_pos
                    )
                ):
                    extra_before_last += len(frame.literal_open)

        if inserts:
            rebuilt: list[str] = []
            for idx, chunk in enumerate(out):
                if idx in inserts:
                    rebuilt.extend(inserts[idx])
                rebuilt.append(chunk)
            if len(out) in inserts:
                rebuilt.extend(inserts[len(out)])
            out = rebuilt
            if last_box_pos is not None:
                last_box_pos += extra_before_last

    unwrapped = "".join(out)
    if last_box_pos is None:
        return _UnwrappedBoxes(
            text=_PERCENT_LEADING_SPACE.sub(r"\1", unwrapped), last_box_start=0
        )
    while (
        last_box_pos > 0 and unwrapped[last_box_pos - 1] in _BOX_ATTACHED_PREFIX_CHARS
    ):
        last_box_pos -= 1
    if last_box_pos > 0:
        head = _PERCENT_LEADING_SPACE.sub(r"\1", unwrapped[:last_box_pos])
        tail = _PERCENT_LEADING_SPACE.sub(r"\1", unwrapped[last_box_pos:])
        return _UnwrappedBoxes(text=head + tail, last_box_start=len(head))
    return _UnwrappedBoxes(
        text=_PERCENT_LEADING_SPACE.sub(r"\1", unwrapped), last_box_start=0
    )


def _match_text_at_number_boundary(
    value: str, target: str, location: Literal["begin", "end", "any", "exact"]
) -> bool:
    """Match a non-numeric target under `numeric=True` without splitting a number.

    A target such as "60%" is compared as text, but a plain suffix, prefix or
    substring test would accept "160%" (or "5%" in "25"), so the match may not
    continue a digit run or decimal on the side where the target has a digit.
    """
    if location == "exact":
        return value == target
    before = r"(?<!\d)(?<!\d[.,])" if target[0].isdigit() else ""
    after = r"(?![.,]?\d)" if target[-1].isdigit() else ""
    pattern = before + re.escape(target) + after
    if location == "begin":
        return re.match(pattern, value) is not None
    elif location == "end":
        return re.search(pattern + r"\Z", value) is not None
    else:
        return re.search(pattern, value) is not None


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
