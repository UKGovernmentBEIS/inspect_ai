import re
import string
import unicodedata
from collections import Counter
from typing import Callable, List

from inspect_ai._util.text import is_finite_number
from inspect_ai.solver._task_state import TaskState

from ._common import no_response
from ._metric import CORRECT, INCORRECT, Score
from ._metrics import mean, stderr
from ._scorer import Scorer, scorer
from ._target import Target


@scorer(metrics=[mean(), stderr()])
def f1(
    answer_fn: Callable[[str], str] | None = None, stop_words: list[str] | None = None
) -> Scorer:
    """Scorer which produces an F1 score

    Computes the `F1` score for the answer (which balances recall precision by taking the harmonic mean between recall and precision).

    Args:
       answer_fn: Custom function to extract the answer from the completion (defaults to using the completion).
       stop_words: Stop words to exclude from answer tokenization.
    """

    async def score(state: TaskState, target: Target) -> Score:
        # Get generated answer and extract relevant answer text
        answer = (
            answer_fn(state.output.completion) if answer_fn else state.output.completion
        )
        targets = target.target

        f1_score = max_f1_score(answer, targets, stop_words=stop_words)
        return Score(
            value=f1_score,
            answer=answer,
            reason="no_response"
            if no_response(state.output.completion or "")
            else None,
        )

    return score


@scorer(metrics=[mean(), stderr()])
def exact() -> Scorer:
    """Scorer which produces an exact match score

    Normalizes the text of the answer and target(s) and performs an exact matching comparison of the text. This scorer will return `CORRECT` when the answer is an exact match to one or more targets.
    """

    async def score(state: TaskState, target: Target) -> Score:
        # Get generated answer and extract relevant answer text
        answer = state.output.completion
        targets = target.target

        exact_score = max_exact_score(answer, targets)
        return Score(
            value=CORRECT if exact_score == 1.0 else INCORRECT,
            answer=answer,
            reason="no_response"
            if no_response(state.output.completion or "")
            else None,
        )

    return score


def max_f1_score(
    answer: str, targets: List[str], stop_words: list[str] | None = None
) -> float:
    # Find the maximum F1 score for this answer
    max_f1 = 0.0
    for target in targets:
        # A target with no words after normalization (e.g. "-", or only stop
        # words) carries no scorable content; skip it like an empty target.
        if _to_word_counts(target, stop_words):
            f1_score = compute_f1(answer, target, stop_words)
            max_f1 = max(max_f1, f1_score)
        elif target_articles := _only_articles(target, stop_words):
            # A target of only articles (e.g. the letter "A") still has
            # content: its articles are compared with an answer of only
            # articles.
            answer_articles = _only_articles(answer, stop_words)
            f1_score = _f1(Counter(answer_articles), Counter(target_articles))
            max_f1 = max(max_f1, f1_score)
    return round(max_f1, 2)


def max_exact_score(answer: str, targets: List[str]) -> float:
    # Find the maximum exact score for this answer
    max_exact = 0.0
    answer_norm = _normalize(answer)
    for target in targets:
        target_norm = _normalize(target)
        # Skip targets with no content after normalization (e.g. "-"): an
        # empty normalized target must never match.
        if target_norm:
            exact_score = 1.0 if target_norm == answer_norm else 0.0
            max_exact = max(max_exact, exact_score)
        elif not answer_norm and (target_articles := _only_articles(target)):
            # A target of only articles (e.g. the letter "A") still has
            # content: it matches an answer of the same articles and nothing
            # else.
            exact_score = 1.0 if target_articles == _only_articles(answer) else 0.0
            max_exact = max(max_exact, exact_score)
    return max_exact


def compute_f1(answer: str, target: str, stop_words: list[str] | None = None) -> float:
    """Takes a predicted answer and a gold answer (that are both either a string or a list of strings), and returns exact match and the SQuAD F1 metric for the prediction."""
    answer_words = _to_word_counts(answer, stop_words)
    target_words = _to_word_counts(target, stop_words)

    return _f1(answer_words=answer_words, target_words=target_words)


def _only_articles(text: str, stop_words: list[str] | None = None) -> list[str]:
    """Return the articles of a text that is made of nothing else.

    The letter "A" (a multiple-choice key, a grade, a blood type) reads as an
    article, so `_normalize()` leaves nothing of it to compare. Returns an
    empty list for a text with other words, or with no articles. Articles
    configured as stop words are left out.
    """
    if _normalize(text):
        return []
    stops = [_normalize_token(word, keep_articles=True) for word in stop_words or []]
    # with nothing left by _normalize(), every token is an article or empty
    words = [_normalize_token(token, keep_articles=True) for token in _tokenize(text)]
    return [word for word in words if word and word not in stops]


def _to_word_counts(answer: str, stop_words: list[str] | None = None) -> Counter[str]:
    normalized = _normalize(answer, stop_words)
    # SQuAD F1 is a bag-of-tokens measure: multiplicities matter, so a repeated
    # token pays its precision cost (#4619 fixed this for exact match).
    return Counter(normalized.split())


def _f1(answer_words: Counter[str], target_words: Counter[str]) -> float:
    intersection = sum((answer_words & target_words).values())
    if not answer_words:
        precision = 1.0
    else:
        precision = intersection / float(sum(answer_words.values()))
    if not target_words:
        recall = 1.0
    else:
        recall = intersection / float(sum(target_words.values()))
    f1 = (
        (2 * precision * recall) / (precision + recall)
        if not (precision == 0.0 and recall == 0.0)
        else 0.0
    )
    return f1


def _remove_articles(text: str) -> str:
    _ARTICLES = re.compile(r"\b(a|an|the)\b", re.UNICODE)
    return _ARTICLES.sub(" ", text)


def _remove_punc(text: str) -> str:
    if is_finite_number(text):
        return text
    # boundary punctuation around a number (e.g. "(3.14)", "3.14." or "“3.14”") hides
    # it from the finite-number check above — strip the boundary and re-check
    stripped = _strip_boundary(text)
    if is_finite_number(stripped):
        # a minus directly before the number is its sign, not punctuation
        leading = text[: text.index(stripped)]
        # a point directly before the digits is a decimal point: "“.5”" is 0.5, not 5
        if leading.endswith(".") and is_finite_number("." + stripped):
            stripped, leading = "." + stripped, leading[:-1]
        return f"-{stripped}" if leading.endswith("-") else stripped
    # Unicode punctuation between digits can carry meaning ("3·14", "5′10"), so
    # deleting it would make a different number; keep it
    kept = {
        index
        for match in re.finditer(r"(?<=\d)[^\w\s]+(?=\d)", text)
        if not match.group().isascii()
        for index in range(*match.span())
    }
    return "".join(
        ch for index, ch in enumerate(text) if index in kept or not _is_punctuation(ch)
    )


def _strip_boundary(text: str) -> str:
    start, end = 0, len(text)
    while start < end and (text[start].isspace() or _is_punctuation(text[start])):
        start += 1
    while end > start and (text[end - 1].isspace() or _is_punctuation(text[end - 1])):
        end -= 1
    return text[start:end]


def _is_punctuation(ch: str) -> bool:
    # string.punctuation is ASCII only; curly quotes, en/em dashes and other
    # Unicode punctuation (category P*) must normalize away the same way. Per mille
    # and per ten thousand signs are in P* too, but they change a number's value.
    return ch in string.punctuation or (
        unicodedata.category(ch).startswith("P")
        and ch not in "\u2030\u2031\u0609\u060a"
    )


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def _normalize_number(text: str) -> str:
    if is_finite_number(text):
        return str(float(text))
    else:
        return text


# dashes that are also written as a minus sign ("–5" from autocorrect, "−5", "－5") read
# as "-", so the minus-sign rule below decides whether they are a sign or a separator;
# full-width, small and Arabic decimal points ("３．１４", "٣٫١٤") read as "."
_ASCII_FORMS = str.maketrans(
    dict.fromkeys("\u2010\u2011\u2012\u2013\u2212\ufe63\uff0d", "-")
    | dict.fromkeys("\uff0e\ufe52\u066b", ".")
)


def _tokenize(text: str) -> List[str]:
    # split on whitespace and dashes (any Unicode dash, such as an em dash),
    # except a minus sign that opens a number
    # ("-5", "(-5)", "((-5))"); a minus after a word and any run of opening
    # brackets ("f(-1)", "f([-1])") still splits, as before. Any whitespace
    # character separates tokens, so stop words after a newline or tab are
    # removed like the ones after a space.
    tokens = []
    start = 0
    for index, ch in enumerate(text):
        if not (ch.isspace() or unicodedata.category(ch) == "Pd"):
            continue
        if ch == "-" and _is_minus_sign(text, index):
            continue
        tokens.append(text[start:index])
        start = index + 1
    tokens.append(text[start:])
    return tokens


def _is_minus_sign(text: str, index: int) -> bool:
    if not re.match(r"-\.?\d", text[index:]):
        return False
    before = index
    # opening brackets and quotes may sit before the sign: "(-5)", "“-5”", "»-5«"
    while before > 0 and (
        text[before - 1] in "([{\"'"
        or unicodedata.category(text[before - 1]) in ("Ps", "Pi", "Pf")
    ):
        before -= 1
    return before == 0 or text[before - 1].isspace()


def _normalize(text: str, stop_words: list[str] | None = None) -> str:
    """Normalize text to remove extraneous characters and words."""
    tokens = []
    tokenized_answer = _tokenize(text.translate(_ASCII_FORMS))

    # Process stop words, if present
    if stop_words is not None:
        folded_stop_words = [_normalize_token(word) for word in stop_words]
    else:
        folded_stop_words = []

    # Now process the text
    for token in tokenized_answer:
        token = _normalize_token(token)
        if folded_stop_words is None or token not in folded_stop_words:
            tokens.append(token)

    # re-join the tokens into a normalized string
    tokens = [token for token in tokens if token.strip()]
    normalized = " ".join(tokens).strip()
    return normalized


def _normalize_token(token: str, *, keep_articles: bool = False) -> str:
    token = _remove_punc(token.casefold())
    token = _normalize_number(token)
    if not keep_articles:
        token = _remove_articles(token)
    token = _normalize_whitespace(token)
    return token
