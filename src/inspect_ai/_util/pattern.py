# Each pattern matches the LAST `ANSWER:` occurrence in the output (models
# sometimes self-correct, and CoT prompts instruct the answer on the last
# line). LETTER and WORD use a negative lookahead with DOTALL to skip earlier
# occurrences; LINE is anchored to end-of-string with \Z.
#
# LINE's quantifiers are possessive and its capture must start with a
# non-space, so a run of whitespace after `ANSWER:` can be split only one way.
# Without that, the leading `\s*`, the capture and the trailing `\s*` could
# each take part of the run while `\Z` failed at the end of every split, which
# is cubic in the length of the run; it is now linear in it. Cost in the
# number of `ANSWER:` occurrences on one line is still quadratic -- this
# lowers the constant by roughly 150x but not the exponent, because
# `re.search` retries from each occurrence -- so one line holding 1MB of
# `ANSWER: a ` still takes around 25s. Making that linear needs a different
# shape (scan for the last case-insensitive `ANSWER\s*:` and match anchored
# from there), not a different regex.
#
# LETTER does not match an answer that names several letters (`A/B`, `A & B`,
# `A, B`, `A and B`, `A or B`), so a hedged answer is not read as its first
# letter. The second letter counts only when the answer ends after it, so
# `A, because ...` and `A / Paris` still read as `A`. Repeating the same
# letter (`B/b`) is not a hedge. With no choice list, a single-letter word at
# the end (`B; I.`) also counts as a letter, and `N/A` is not matched. Its
# `[ \t]*+` runs are possessive so a long run of spaces is scanned once.
#
# Models sometimes wrap their answer in markdown or LaTeX (`**A**`, `__A__`,
# `*A*`, `_A_`, `` `A` ``, `$A$`), or put a `$` before it (`$C`). Each pattern
# captures the bare answer in those cases. The opening wrapper is optional and
# sits outside the capture group, so each pattern still has a single group,
# read by callers as `group(1)`. It is only consumed when the lookahead before
# it (`_wrapped_ahead`) sees a closed pair, or `$` and one letter, so an
# unclosed or mismatched wrapper (`**A`, `**A__`) keeps its previous result.
# Single and double underscores only wrap single letters, not identifiers.
# Once the opener is consumed, the capture starts right after a wrapper
# character, which tells the wrapped form from a plain answer.
_LETTER_SEPARATOR = r"(?:[/&;+|]|,(?:[ \t]*+(?:or|and)\b)?|(?:or|and)\b)"

# Wrapper pairs, longest first. A single `*` or `_` must not be half of a
# `**` or `__`, so `***A***` is not read as wrapped.
_WRAPPER_PAIRS = [
    (r"\*\*", r"\*\*"),
    (r"\x60", r"\x60"),
    (r"\$", r"\$"),
    (r"(?<!\*)\*(?!\*)", r"(?<!\*)\*(?!\*)"),
]
_UNDERSCORE_WRAPPER_PAIRS = [
    (r"__", r"__"),
    (r"(?<!_)_(?!_)", r"(?<!_)_(?!_)"),
]
_OPEN_WRAPPER = r"(?:\*\*|__|\x60|\$|(?<!\*)\*(?!\*)|(?<!_)_(?!_))"
_AFTER_OPEN_WRAPPER = r"(?<=[*_\x60$])"
_NOT_AFTER_OPEN_WRAPPER = r"(?<![*_\x60$])"
# Closing wrapper of a wrapped answer. The lookahead has already checked that
# the pair matches, so any wrapper is the right closer here. It is consumed
# only after content that does not end in a wrapper character, so a plain
# answer ending in one (`yes**`) keeps it.
_CLOSE_WRAPPER = r"(?:(?<=[^*_\x60$])(?:\*\*|__|[*_\x60$]))?"


def _wrapped_ahead(content: str, end: str) -> str:
    """Lookahead: a closed wrapper around `content`, or `$` and one letter."""
    pairs = [o + content + c for o, c in _WRAPPER_PAIRS]
    pairs.extend(o + r"[A-Za-z]" + c for o, c in _UNDERSCORE_WRAPPER_PAIRS)
    pairs.append(r"\$[A-Za-z](?![A-Za-z])")
    return r"(?:(?:" + "|".join(pairs) + r")" + end + r")"


def _optional_open_wrapper(content: str, end: str) -> str:
    """Optional opening wrapper, consumed only for a wrapped answer."""
    return r"(?:(?=" + _wrapped_ahead(content, end) + r")" + _OPEN_WRAPPER + r")?"


# LETTER: a wrapped letter is read only when nothing but optional punctuation
# follows it on its line, so `**A** or **B**` is not read as `A`.
_LETTER_WRAPPED_END = r"(?=[.!?,;:]?\s*(?:\r?\n|$))"
ANSWER_PATTERN_LETTER = (
    r"(?is)ANSWER\s*:\s*"
    + _optional_open_wrapper(r"[A-Za-z]", _LETTER_WRAPPED_END)
    + r"([A-Za-z])(?:"
    + r"(?<=[*_\x60$][A-Za-z])"
    + r"(?:\*\*|__|[*_\x60$])?"
    + _LETTER_WRAPPED_END
    + r"|"
    + r"(?<![*_\x60$][A-Za-z])"
    + r")"
    rf"(?![ \t]*+{_LETTER_SEPARATOR}[ \t]*+(?!\1)[A-Za-z]"
    rf"(?=[ \t]*+(?:{_LETTER_SEPARATOR}|[.!?,)`]?[*_]*[.!?,)`]?[ \t]*(?:\r?\n|$))))"
    r"(?:[^\w]|\n|$)(?!.*ANSWER\s*:)"
)

# WORD: the answer is a single token at the end of its line.
_WORD_END = r"(?=[.,;:!?]?(?:\s*(?:\n|$)))"
ANSWER_PATTERN_WORD = (
    r"(?is)ANSWER\s*:\s*"
    + _optional_open_wrapper(r"[^\s*_\x60$]+?", _WORD_END)
    + r"((?:"
    + _AFTER_OPEN_WRAPPER
    + r"[^\s*_\x60$]+?|"
    + _NOT_AFTER_OPEN_WRAPPER
    # the lookahead keeps the lazy plain capture from stopping before a
    # trailing wrapper character that the optional closing wrapper could take
    + r"\S+?"
    + _WORD_END
    + r"))"
    + _CLOSE_WRAPPER
    + _WORD_END
    + r"(?!.*ANSWER\s*:)"
)

# LINE: the rest of the last line. The wrapped body excludes every closing
# delimiter, so it can be possessive without consuming the closing delimiter.
# Keep whitespace inside the wrapper; consume whitespace after it separately.
_LINE_END = r"(?=\s*+\Z)"
ANSWER_PATTERN_LINE = (
    r"(?i)ANSWER\s*+:\s*+"
    + _optional_open_wrapper(r"[^\s*_\x60$][^\n*_\x60$]*+", _LINE_END)
    + r"((?:"
    # A lone dollar precedes one letter. Unlike a closed wrapper, there is
    # no closing delimiter, so any following whitespace is outside the capture.
    + r"(?<=\$)[A-Za-z]"
    + _LINE_END
    + r"|"
    + _AFTER_OPEN_WRAPPER
    + r"[^\s*_\x60$][^\n*_\x60$]*+|"
    + _NOT_AFTER_OPEN_WRAPPER
    + r"\S[^\n]*+(?=\s*+\Z)))"
    + _CLOSE_WRAPPER
    + r"\s*+\Z"
)
