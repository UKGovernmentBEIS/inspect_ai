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
_LETTER_SEPARATOR = r"(?:[/&;+|]|,(?:[ \t]*+(?:or|and)\b)?|(?:or|and)\b)"
ANSWER_PATTERN_LETTER = (
    r"(?is)ANSWER\s*:\s*([A-Za-z])"
    rf"(?![ \t]*+{_LETTER_SEPARATOR}[ \t]*+(?!\1)[A-Za-z]"
    rf"(?=[ \t]*+(?:{_LETTER_SEPARATOR}|[.!?,)`]?[*_]*[.!?,)`]?[ \t]*(?:\r?\n|$))))"
    r"(?:[^\w]|\n|$)(?!.*ANSWER\s*:)"
)
ANSWER_PATTERN_WORD = (
    r"(?is)ANSWER\s*:\s*(\S+?)(?=[.,;:!?]?\s*(?:\n|$))(?!.*ANSWER\s*:)"
)
ANSWER_PATTERN_LINE = r"(?i)ANSWER\s*+:\s*+(\S[^\n]*+)\s*+\Z"
