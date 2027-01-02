# Each pattern matches the LAST `ANSWER:` occurrence in the output (models
# sometimes self-correct, and CoT prompts instruct the answer on the last
# line). LETTER and WORD use a negative lookahead with DOTALL to skip earlier
# occurrences; LINE is anchored to end-of-string with \Z.
#
# All three patterns keep a single capture group (`match.group(1)`) so direct
# `re.search(AnswerPattern.*, ...).group(1)` callers continue to work.
#
# All three patterns unwrap common markdown/LaTeX delimiters (`**...**`,
# `*...*`, `` `...` ``, `$...$`, `$$...$$`) as well as single-letter wrappers
# (`_A_`, `__A__`, `(A)`, and a lone `$A` prefix from `ANSWER: $LETTER`
# prompts). Limiting underscore unwrapping to single letters preserves literal
# identifiers such as `__init__` and `_some answer_` in WORD and LINE;
# limiting lone-`$` and `(...)` unwrapping to single letters preserves
# currency amounts (`$35`) and parenthesized expressions (`(1, 2)`).
#
# LINE's quantifiers are possessive and its capture must start with a
# non-space, so a run of whitespace after `ANSWER:` or around a wrapper can be
# split only one way. Without that, the leading `\s*`, the capture and the
# trailing `\s*` could each take part of the run while `\Z` failed at the end
# of every split, which is cubic in the length of the run; it is now linear in
# it. Cost in the number of `ANSWER:` occurrences on one line is still
# quadratic -- this lowers the constant by roughly 150x but not the exponent,
# because `re.search` retries from each occurrence -- so one line holding 1MB
# of `ANSWER: a ` still takes around 25s. Making that linear needs a different
# shape (scan for the last case-insensitive `ANSWER\s*:` and match anchored
# from there), not a different regex.
#
# LETTER does not match an answer that names several letters (`A/B`, `A & B`,
# `A, B`, `A and B`, `A or B`), so a hedged answer is not read as its first
# letter. The second letter counts only when the answer ends after it, so
# `A, because ...` and `A / Paris` still read as `A`. Repeating the same
# letter (`B/b`) is not a hedge. With no choice list, a single-letter word at
# the end (`B; I.`) also counts as a letter, and `N/A` is not matched. Its
# whitespace runs are possessive so a long run of spaces is scanned once.
_HWS = r"[^\S\r\n]"
_LETTER_SEPARATOR = rf"(?:[/&;+|]|,(?:{_HWS}*+(?:or|and)\b)?|(?:or|and)\b)"
_LETTER_HEDGE_OPEN = r"(?:\*\*|\*|__|_|\$\$|\$|`|\()?"
_LETTER_HEDGE_CLOSE = r"(?:\*\*|\*|__|_|\$\$|\$|`|\))?"
_WORD_END_TAIL = r"[.,;:!?]?[^\S\n]*+(?:\n|$)"

ANSWER_PATTERN_LETTER = (
    r"(?is)ANSWER\s*:\s*"
    r"(?:\*\*|\*|__|_|\$\$|\$|`|\()?"
    r"([A-Za-z])"
    r"(?:"
    r"(?<=\*\*[A-Za-z])\*\*(?!\*)"
    r"|(?<=(?<!\*)\*[A-Za-z])\*(?!\*)"
    r"|(?<=__[A-Za-z])__"
    r"|(?<=(?<!_)_[A-Za-z])_"
    r"|(?<=\$\$[A-Za-z])\$\$(?!\$)"
    # A copied $LETTER placeholder can lack its closing dollar. Don't
    # mistake the first variable in an expression like $A + 1$ for a choice.
    r"|(?<=(?<!\$)\$[A-Za-z])"
    rf"(?:\$(?!\$)|(?={_HWS}*+(?:[.,;:!?](?=\s|$)(?![^\r\n]*\$)|\r?\n|$)))"
    r"|(?<=`[A-Za-z])`(?!`)"
    r"|(?<=\([A-Za-z])\)"
    r"|(?<![*_$(\x60][A-Za-z])"
    r")"
    rf"(?!{_HWS}*+{_LETTER_SEPARATOR}{_HWS}*+{_LETTER_HEDGE_OPEN}(?!\1)[A-Za-z]{_LETTER_HEDGE_CLOSE}"
    rf"(?={_HWS}*+(?:{_LETTER_SEPARATOR}|[.!?,)`$]?[*_$]*[.!?,)`$]?{_HWS}*+(?:\r?\n|$))))"
    r"(?:[^\w]|\n|$)(?!.*ANSWER\s*:)"
)
ANSWER_PATTERN_WORD = (
    r"(?is)ANSWER\s*+:\s*+"
    r"(?:"
    rf"(?=\*\*(?!\*)(?:[^\s*]++|\*(?!\*))++\*\*{_WORD_END_TAIL})\*\*"
    rf"|(?=\*(?!\*)[^\s*]++\*(?!\*){_WORD_END_TAIL})\*"
    rf"|(?=`(?!`)[^\s`]++`(?!`){_WORD_END_TAIL})`"
    rf"|(?=\$\$(?!\$)(?:[^\s$]++|\$(?!\$))++\$\${_WORD_END_TAIL})\$\$"
    rf"|(?=\$(?!\$)[^\s$]++\$(?!\$){_WORD_END_TAIL})\$"
    rf"|(?=__[A-Za-z]__{_WORD_END_TAIL})__"
    rf"|(?=_[A-Za-z]_{_WORD_END_TAIL})_"
    rf"|(?=\([A-Za-z]\){_WORD_END_TAIL})\("
    rf"|(?=\$[A-Za-z]{_WORD_END_TAIL})\$"
    r"|"
    r")"
    r"("
    r"(?<=\*\*)(?:[^\s*]++|\*(?!\*))++"
    r"|(?<=(?<!\*)\*)[^\s*]++"
    r"|(?<=`)[^\s`]++"
    r"|(?<=\$\$)(?:[^\s$]++|\$(?!\$))++"
    r"|(?<=(?<!\$)\$)(?:[^\s$]++(?=\$)|[A-Za-z])"
    r"|(?<=__)[A-Za-z]"
    r"|(?<=(?<!_)_)[A-Za-z]"
    r"|(?<=\()[A-Za-z]"
    rf"|(?<=[:\s])\S+?(?={_WORD_END_TAIL})"
    r")"
    rf"(?:\*\*|\*|`|__|_|\$\$|\$|\))?(?={_WORD_END_TAIL})(?!.*ANSWER\s*:)"
)
ANSWER_PATTERN_LINE = (
    r"(?i)ANSWER\s*+:\s*+"
    r"(?:"
    rf"(?=\*\*(?!\*)(?={_HWS}*+[^*\r\n\s])(?:[^*\r\n]++|\*(?!\*))++\*\*\s*+\Z)\*\*"
    rf"|(?=\*(?!\*)(?={_HWS}*+[^*\r\n\s])[^*\r\n]++\*(?!\*)\s*+\Z)\*"
    rf"|(?=`(?!`)(?={_HWS}*+[^`\r\n\s])[^`\r\n]++`(?!`)\s*+\Z)`"
    rf"|(?=\$\$(?!\$)(?={_HWS}*+[^$\r\n\s])(?:[^$\r\n]++|\$(?!\$))++\$\$\s*+\Z)\$\$"
    rf"|(?=\$(?!\$)(?={_HWS}*+[^$\r\n\s])[^$\r\n]++\$(?!\$)\s*+\Z)\$"
    r"|(?=__[A-Za-z]__\s*+\Z)__"
    r"|(?=_[A-Za-z]_\s*+\Z)_"
    r"|(?=\([A-Za-z]\)\s*+\Z)\("
    r"|(?=\$[A-Za-z]\s*+\Z)\$"
    r"|"
    r")"
    r"("
    r"(?<=\*\*)(?:[^*\r\n]++|\*(?!\*))++"
    r"|(?<=(?<!\*)\*)[^*\r\n]++"
    r"|(?<=`)[^`\r\n]++"
    r"|(?<=\$\$)(?:[^$\r\n]++|\$(?!\$))++"
    r"|(?<=(?<!\$)\$)(?:[^$\r\n]++(?=\$)|[A-Za-z])"
    r"|(?<=__)[A-Za-z]"
    r"|(?<=(?<!_)_)[A-Za-z]"
    r"|(?<=\()[A-Za-z]"
    # Reject non-final lines with a fast single-character scan before
    # scanning for both CR and LF at each candidate ANSWER: on the line.
    r"|(?<=[:\s])(?=[^\n]*+\s*+\Z)\S[^\r\n]*+"
    r")"
    r"(?:\*\*|\*|`|__|_|\$\$|\$|\))?\s*+\Z"
)
