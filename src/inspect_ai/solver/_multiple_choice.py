import logging
import re
from enum import Enum
from random import Random

from typing_extensions import TypedDict, Unpack

from inspect_ai._util.answer import answer_character, answer_index
from inspect_ai._util.logger import warn_once
from inspect_ai.util import resource

from ._solver import Generate, Solver, solver
from ._task_state import Choices, TaskState

logger = logging.getLogger(__name__)

SINGLE_ANSWER_TEMPLATE = r"""
Answer the following multiple choice question. The entire content of your response should be of the following format: 'ANSWER: $LETTER' (without quotes) where LETTER is one of {letters}.

{question}

{choices}
""".strip()

SINGLE_ANSWER_TEMPLATE_COT = r"""
Answer the following multiple choice question. The last line of your response should be of the following format: 'ANSWER: $LETTER' (without quotes) where LETTER is one of {letters}. Think step by step before answering.

{question}

{choices}
""".strip()

MULTIPLE_ANSWER_TEMPLATE = r"""
Answer the following multiple choice question where multiple answers may be correct. The entire content of your response should be of the following format: 'ANSWER: $LETTERS' (without quotes) where LETTERS is one or more of {letters}.

{question}

{choices}
""".strip()


MULTIPLE_ANSWER_TEMPLATE_COT = r"""
Answer the following multiple choice question where multiple answers may be correct. The last line of your response should be of the following format: 'ANSWER: $LETTERS' (without quotes) where LETTERS is one or more of {letters}. Think step by step before answering.

{question}

{choices}
""".strip()


def unshuffle_choices(choices: Choices) -> Choices:
    # `sorted` returns `list[Choice]`, but for consistency we wrap this back
    # into a `Choices` object
    return Choices(sorted(choices, key=lambda choice: choice.original_position))


def answer_options(choices: Choices) -> str:
    r"""
    Returns the `choices` formatted as a multiple choice question, e.g.:

    ["choice 1", "choice 2", "choice 3"] ->
        "A) choice 1\nB) choice 2\nC) choice 3"
    """
    indexes = list(range(len(choices)))

    return "\n".join(
        [f"{answer_character(i)}) {choices[j].value}" for i, j in enumerate(indexes)]
    )


def prompt(question: str, choices: Choices, template: str) -> str:
    choices_text = answer_options(choices)
    letters = ",".join(answer_character(i) for i in range(len(choices)))

    return template.format(
        choices=choices_text,
        letters=letters,
        question=question,
    )


def parse_answers(state: TaskState, multiple_correct: bool) -> set[str]:
    """
    Convenience function for extracting answers from the state output.

    The generated response must be in the format 'ANSWER: <answers>',
    otherwise we can't extract what the model thinks is "true". We can be a
    bit flexible whether these are "AB" vs "A,B" vs "A B".

    However, if the answer isn't in the expected format the model has
    failed in the task so we'll ultimately just mark it as incorrect
    """
    # Remove wrappers before matching so trailing text still reaches the lenient fallback.
    # `plain` is the completion as main reads it; `completion` also has the
    # markdown, code, quote and bracket marks around the answer removed. The
    # two keep the same lines, so a line of one can be compared with the other.
    plain = _unwrap_labels(state.output.completion)
    completion = _unwrap_labels(_strip_answer_decoration(state.output.completion))

    # First check whether the string strictly ends with the expected answer
    # In this case, we're looking for a single line which contains the expected
    # ANSWER: <answer> string with only whitespace or a period/full stop at the end.
    # The CoT templates instruct the model to put the answer on the LAST line,
    # so if there are multiple matching lines we take the last one.
    # Possessive quantifiers keep matching linear on long runs of spaces. The
    # second branch keeps the whitespace-only answer that `\s*` reached by
    # backtracking (e.g. "ANSWER: \n").
    #
    # If we couldn't match the strict version, we can try the less strict
    # version for backward compatibility
    selected = _select_answer(plain, completion)
    if selected is None:
        return set()
    last_match, is_strict = selected
    lenient_tail = "" if is_strict else completion[last_match.end(1) :]
    decorated = _lines_differ(plain, completion, last_match)

    matched = last_match.group(1)

    # Strip trailing period / full stop, and uppercase so that e.g.
    # "ANSWER: b" is accepted (the regex above is case-insensitive)
    matched = matched.strip()
    matched = matched.rstrip(".")
    matched = matched.upper()

    allowed_options = set(answer_character(i) for i in range(len(state.choices)))

    separated = _separated_choice_labels(lenient_tail, matched, allowed_options)
    if separated is None:
        return set()
    if separated:
        if not multiple_correct:
            return set()
        matched = ",".join([matched, *separated])

    # The new formats are read in full or not at all: no credit for the labels
    # before a list item that can't be read ("A, {B}", "A) Berlin, B) Madrid"),
    # or for a letter followed by another option's text.
    if decorated and _has_unread_label(
        last_match.group(1),
        completion[last_match.end(1) :],
        allowed_options - {last_match.group(1).strip(" \n,").upper(), *separated},
    ):
        return set()

    def names_another_option(answers: set[str]) -> bool:
        if not decorated or separated or len(answers) != 1:
            return False
        rest = completion[last_match.end(1) :]
        return _names_another_option(rest, next(iter(answers)), state)

    if multiple_correct:
        # Match must contain only the allowed choices
        # (may be separated by commas, spaces, the word 'and', or nothing at all)

        matched = matched.replace(" AND ", ",")

        matched = matched.replace(" ", "")

        # ignore empty tokens (e.g. from a trailing or Oxford comma)
        split_comma = set(x for x in matched.split(",") if x)
        if split_comma.issubset(allowed_options):
            answers = split_comma
            return set() if names_another_option(answers) else answers

        split_nothing = set(matched)
        if split_nothing.issubset(allowed_options):
            answers = split_nothing
            return set() if names_another_option(answers) else answers

    else:
        # Match must contain a single letter in the allowed choices; tolerate a
        # stray comma (e.g. "ANSWER: A,") the way the multiple_correct branch does
        single_tokens = [token for token in matched.split(",") if token]
        if len(single_tokens) == 1 and single_tokens[0] in allowed_options:
            answers = {single_tokens[0]}
            return set() if names_another_option(answers) else answers

        # An uppercase letter followed by exactly its option's text names that
        # option. The whole answer line is compared, since the capture stops at "-".
        answer_line = completion[last_match.start(1) :].partition("\n")[0]
        letter_and_text = re.fullmatch(r"[ \t]*+([A-Z])[ \t]++(\S.*)", answer_line)
        if (
            letter_and_text
            and letter_and_text.group(1) in allowed_options
            # main reads no answer here, so a later one is not overridden
            and not _LENIENT_ANSWER.search(completion, last_match.end())
        ):
            letter = letter_and_text.group(1)
            option = state.choices[answer_index(letter)].value
            if _same_option_text(letter_and_text.group(2), option):
                return {letter}

    return set()


# Possessive `[ \t]*+` so a long run of spaces is scanned once.
_ANSWER_END = r"[.!?,)`]?[*_]*[.!?,)`]?[ \t]*(?:\r?\n|$)"
_STRONG_SEPARATOR = r"[/&;+|]"
# Atomic, so `, and` / `, or` is one separator: in `A/B, and C is also
# possible`, `_LIST_END` must not fall back to `,` and read `and C ...` as words.
_ANY_SEPARATOR = r"(?>[/&;+|]|,(?:[ \t]*+(?i:or|and)\b)?|(?i:or|and)\b)"
# The first label must follow `/`, `&`, `;`, `+` or `|`. Once a list has
# started, `,`, `and` and `or` also separate labels (`A/B/C, D`, `A/B and C`).
_FIRST_SEPARATED_LABEL = re.compile(
    rf"[ \t]*+({_STRONG_SEPARATOR})[ \t]*+([A-Za-z]|\d+)"
    rf"(?=[ \t]*+(?:{_ANY_SEPARATOR}|{_ANSWER_END}))"
)
_NEXT_SEPARATED_LABEL = re.compile(
    rf"[ \t]*+({_ANY_SEPARATOR})[ \t]*+([A-Za-z]|\d+)"
    rf"(?=[ \t]*+(?:{_ANY_SEPARATOR}|{_ANSWER_END}))"
)
# What may follow the last label of a list: the end of the answer, or a
# separator and then words (`A/B, because ...`), but not another label.
_LIST_END = re.compile(
    rf"[ \t]*+(?:{_ANSWER_END}|{_ANY_SEPARATOR}[ \t]*+(?!(?:[A-Za-z]|\d+)\b))"
)


def _separated_choice_labels(
    tail: str, matched: str, allowed_options: set[str]
) -> list[str] | None:
    """Choice labels that follow an extracted answer after `/`, `&`, `;`, `+` or `|`.

    The lenient `ANSWER:` regex stops at the first non-word character, so for
    `ANSWER: A/B` it extracts only `A`. Returning the remaining labels lets the
    caller treat the answer as naming several choices instead of only the first.

    A label counts only when it is followed by another separator or the end of
    the answer (optional `.!?,)` or a backtick and closing `**` or `__`, then
    end of line), so explanations such as `B; a reasonable guess` or
    `B; A is a distractor` are not read as labels, and in `B / 42` or `C / x`
    (with four choices) the first letter stands. Once a list has started,
    `,`, `and`, `or`, `, and` and `, or` also separate labels, so `A/B/C, D`,
    `A/B/C and D` and `A/B, and C` are read in full.

    Returns `None`, so that no choice is marked, when the list cannot be read
    in full: it names a label that is not a choice (`A/B/E` with four
    choices), or a label in it is followed by more text (`A/B/C, D is
    wrong`, `A/B, and C is also possible`). Also returns `None` for `N/A`, which is not an answer. Returns an
    empty list when no other label follows. Repeats of the extracted answer
    (`B/b`) are dropped.
    """
    first = _FIRST_SEPARATED_LABEL.match(tail)
    if first is None or first.group(2).upper() not in allowed_options:
        return []
    separators = [first.group(1)]
    labels = [first.group(2).upper()]
    pos = first.end()
    while match := _NEXT_SEPARATED_LABEL.match(tail, pos):
        separators.append(match.group(1))
        labels.append(match.group(2).upper())
        pos = match.end()
    if not _LIST_END.match(tail, pos) or not set(labels).issubset(allowed_options):
        return None
    if matched == "N" and labels == ["A"] and separators == ["/"]:
        return None
    return list(dict.fromkeys(label for label in labels if label != matched))


# Each run of spaces can match only one way, so matching model output stays
# linear (the inner text cannot end in a space).
_LABELS = r"\s*([A-Za-z\d](?:[A-Za-z\d ,]*[A-Za-z\d,])?)\s*"
# "$C$" or "$A, B$" on one line. In "$A, and $B" the second "$" opens a label.
_MATH_LABELS = re.compile(
    r"\x24[ \t]*+([A-Za-z\d](?:[A-Za-z\d ,]*[A-Za-z\d,])?)[ \t]*\x24(?![A-Za-z\d])"
)
# Markdown emphasis or a code span closed around the label ("**ANSWER:** C",
# "*Answer*: C", "**Final Answer:** C"); the colon may sit inside or outside.
_DECORATED_LABEL = re.compile(
    r"(?i)(?<![\w*_\x60])(\*\*|__|\*|_|\x60)[ \t]*+((?:final[ \t]+)?answer)"
    r"[ \t]*+(:?)[ \t]*+\1[ \t]*+(:?)"
)
# A wrapper opened right after the label and closed at the end of that line
# ("ANSWER: **C) Paris**"), with no other wrapper inside.
_LINE_WRAPPED_AFTER_LABEL = re.compile(
    r"(?im)(answer[ \t]*+:\s*+)(\*\*|__|\*|_|\x60)(?=[A-Za-z\d])([^\n*_\x60]*?)\2"
    r"([ \t]*+\.?[ \t]*+)$"
)
# A single label in a closed pair of emphasis, code, quote or bracket marks
# ("*C*", "`C`", "'C'", "(C)", "[C]"), or after the "$" that the default
# templates' "ANSWER: $LETTER" invites models to copy ("$C").
_WRAPPED_LABEL_BODY = (
    r"(?:(?P<w>\*\*|__|\*|_|\x60|'|\")(?P<a>[A-Za-z\d])(?P=w)|\((?P<b>[A-Za-z\d])\)"
    r"|\[(?P<c>[A-Za-z\d])\]|\x24(?P<d>[A-Za-z\d]))"
    r"(?![\w*_\x60'\"])"
)
_WRAPPED_LABEL = re.compile(r"(?<![\w*_\x60'\"\x24])" + _WRAPPED_LABEL_BODY)
# A wrapped label right after a list separator ("A / (B)", "A/B, [C]").
_SEPARATED_WRAPPED_LABEL = re.compile(
    rf"(?P<sep>{_ANY_SEPARATOR}[ \t]*+)" + _WRAPPED_LABEL_BODY
)
# A list item that is a label in marks ("/ {B}") or with text after it
# (", B) Madrid", "and (B) Madrid").
_UNREAD_LABEL = re.compile(
    r"(?i)(?:[/&;+|,]|\b(?:or|and)\b)[ \t]*+"
    r"(?:[^\w\s]++([A-Z]|\d+)(?!\w)|([A-Z]|\d+)[*_\x60]*+[)\]:.])"
)
_WRAPPED_TEXT = re.compile(r"(\*\*|__|\*|_|\x60|\"|'|\x24)(.+)\1")
_STRICT_ANSWER = re.compile(
    r"(?i)^ANSWER\s*:(?:\s*+|[^\S ]*+)([A-Za-z\d ,]++)\s*(?:$|\n|\.)",
    flags=re.MULTILINE,
)
_LENIENT_ANSWER = re.compile(r"(?i)ANSWER\s*:\s*([A-Za-z\d ,]+)(?:[^\w]|\n|$|\.)")
_ANSWER_LINE = re.compile(r"(?i)(answer[ \t]*+:\s*+)([^\n]*)")


def _strip_answer_decoration(completion: str) -> str:
    """Remove markdown, code, quote and bracket marks around the answer.

    A decorated answer then reads like its undecorated form, never better. Only
    closed pairs are removed, so "ANSWER: **A" keeps its current result.
    """

    def label(m: re.Match[str]) -> str:
        return m.group(2) + ":" if (m.group(3) or m.group(4)) else m.group(0)

    completion = _MATH_LABELS.sub(r"\1", completion)
    completion = _DECORATED_LABEL.sub(label, completion)
    completion = _LINE_WRAPPED_AFTER_LABEL.sub(r"\1\3\4", completion)
    return _ANSWER_LINE.sub(_unwrap_answer_labels, completion)


def _unwrap_answer_labels(line: re.Match[str]) -> str:
    """Unwrap the wrapped labels of the list on an answer line.

    "(A) or (B)" reads as "A or B" and "*C*, *D*" as "C, D", like their
    undecorated forms. On a line that does not open with a wrapped label, only
    those after a list separator are unwrapped ("A, [B]", "A / (B)"), so
    "ANSWER: B (I)" is left alone.
    """
    prefix, rest = line.group(1), line.group(2)
    if _WRAPPED_LABEL.match(rest):
        return prefix + _WRAPPED_LABEL.sub(_wrapped_label, rest)
    return prefix + _SEPARATED_WRAPPED_LABEL.sub(
        lambda m: m["sep"] + _wrapped_label(m), rest
    )


def _wrapped_label(m: re.Match[str]) -> str:
    return m["a"] or m["b"] or m["c"] or m["d"] or ""


def _unwrap_labels(completion: str) -> str:
    """Remove the wrappers `$C$` and `**C**`, and `(C)` after `:` or `,`.

    A `$` or `**` pair can span lines. Its line breaks are moved after the word
    it ends in, so the text reads the same and the line count is kept.
    """

    def unwrap(m: re.Match[str]) -> str:
        return m.group(1) + m.group(2) + "\n" * m.group(0).count("\n")

    completion = re.sub(rf"\x24{_LABELS}\x24([A-Za-z\d]*+)", unwrap, completion)
    completion = re.sub(rf"\*\*{_LABELS}\*\*([A-Za-z\d]*+)", unwrap, completion)
    return re.sub(
        r"(?i)(^|[:,])(\s*)\(([A-Za-z\d])\)(?=\s*(?:,|\.|\n|\Z))",
        r"\1\2\3",
        completion,
    )


def _lines_of(text: str, first: int, last: int) -> str:
    """Lines `first` to `last` of `text`."""
    return "\n".join(text.split("\n")[first : last + 1])


def _match_lines(completion: str, match: re.Match[str]) -> tuple[int, int]:
    """The first and last line of an answer match, which can span lines."""
    return completion.count("\n", 0, match.start()), completion.count(
        "\n", 0, match.end(1)
    )


def _lines_differ(plain: str, completion: str, match: re.Match[str]) -> bool:
    """Whether removing answer decoration changed the lines of `match`."""
    lines = _match_lines(completion, match)
    return _lines_of(plain, *lines) != _lines_of(completion, *lines)


def _select_answer(plain: str, completion: str) -> tuple[re.Match[str], bool] | None:
    """The answer to read, and whether it matched the strict pattern.

    As on main, the last strict `ANSWER:` line wins over any lenient match. A
    line that is strict only because its decoration was removed does not
    outrank a later answer: "ANSWER: $A", then "Final ANSWER: C" reads C, as
    it does on main.
    """
    strict = list(_STRICT_ANSWER.finditer(completion))
    if strict:
        last = strict[-1]
        plain_lines = _lines_of(plain, *_match_lines(completion, last))
        if _STRICT_ANSWER.search(plain_lines):
            return last, True
        later = list(_LENIENT_ANSWER.finditer(completion, last.end()))
        if not later:
            return last, True
        return later[-1], False
    lenient = list(_LENIENT_ANSWER.finditer(completion))
    return (lenient[-1], False) if lenient else None


def _has_unread_label(read: str, rest: str, unread_options: set[str]) -> bool:
    """Whether the answer goes on to name a label that was not read.

    True when the text read stops at a comma with more after it ("A, {B}"), or
    when a later list item is a label in marks that are not removed ("A / {B}")
    or a label with its text ("A) Berlin, B) Madrid").
    """
    line = rest.partition("\n")[0]
    if read.rstrip(" \n").endswith(",") and line.strip(" \t*_\x60."):
        return True
    return any(
        (m.group(1) or m.group(2)).upper() in unread_options
        for m in _UNREAD_LABEL.finditer(line)
    )


def _option_text_key(text: str) -> str:
    """Option text compared without case, spacing, wrappers or final punctuation.

    Other symbols are kept, so "x > 1" and "x < 1" stay different, and so do
    "5" and "-5".
    """
    key = " ".join(text.casefold().replace("\u2212", "-").split())
    while True:
        bare = key.rstrip(".,;:").rstrip()
        if wrapped := _WRAPPED_TEXT.fullmatch(bare):
            bare = wrapped.group(2).strip()
        if bare == key:
            return key
        key = bare


def _same_option_text(text: str, option: str) -> bool:
    """Whether `text` is the option's text, ignoring case and spacing."""
    text_key = _option_text_key(text)
    return bool(text_key) and text_key == _option_text_key(option)


def _names_another_option(rest: str, letter: str, state: TaskState) -> bool:
    """Whether the text after a decorated answer letter is another option's text.

    "ANSWER: **C) Berlin**" names C but gives option A's text, so it gets no
    credit. Text that is no option's ("B (I)") is left as an explanation. The
    text can be on the next line. A dash is first read as a minus sign ("-5")
    and only then as a separator ("- Berlin").
    """
    text = re.sub(r"^\s*+[)\].:,]?\s*+", "", rest).partition("\n")[0]
    chosen = answer_index(letter)
    for candidate in (text, re.sub(r"^[-\u2013\u2014][ \t]*+", "", text)):
        named = [
            i
            for i, choice in enumerate(state.choices)
            if _same_option_text(candidate, choice.value)
        ]
        if named:
            return chosen not in named
    return False


def set_choices_based_on_generated_response(
    state: TaskState, answers: set[str]
) -> None:
    true_answers: list[int] = []
    for letter in answers:
        try:
            true_answers.append(answer_index(letter))
        except ValueError:
            pass

    for i in range(len(state.choices)):
        if i in true_answers:
            state.choices.mark_choice(i, True)
        else:
            state.choices.mark_choice(i, False)


def pretend_we_didnt_shuffle(
    state: TaskState, original_question: str, template: str
) -> None:
    """
    If we shuffled the choices, revert them to their unshuffled versions in the message history

    This is essentially just for usability. Without doing this, matching up the
    sample choices to the target value(s) can be misleading:

        * You may be expecting a particular result from your dataset which
          doesn't show up in the logs, for example you're expecting all correct
          answers to be "A" but they're not.
        * The Log Viewer knows nothing about the `TaskState` or shuffling, it's
          just looking at the messages and the Score. This leads to
          inconsistencies between the raw `Target` and the answers we're getting
          back from the models.

    By pretending we didn't shuffle in the message history, these
    inconsistencies are easily resolved as the output is what's expected for a
    given `Sample` and `Target`.

    Note that this just rewrites message history. The `TaskState.choices` are
    left shuffled, to allow us to be transparent about this elsewhere (e.g. in
    the scoring explanation).
    """
    # First, change the prompt to the unshuffled version
    pretend_prompt = prompt(
        question=original_question,
        choices=unshuffle_choices(state.choices),
        template=template,
    )
    state.user_prompt.text = pretend_prompt

    # Then, change the last message to appear as though we received unshuffled
    # answers
    answer_text = ", ".join(
        sorted(
            [
                answer_character(choice.original_position)
                for choice in state.choices
                if choice.correct is True
            ]
        )
    )
    pretend_answer = f"ANSWER: {answer_text}"

    state.output.completion = pretend_answer
    state.messages[-1].content = pretend_answer


def valid_template(template: str) -> bool:
    """Check if a template has the required capture groups for a multiple choice question"""
    return bool(
        re.search(r"\{question\}", template) and re.search(r"\{choices\}", template)
    )


class MultipleChoiceTemplate(str, Enum):
    """Templates for multiple choice questions.

    Based on the multiple choice template in openai simple evals:
    https://github.com/openai/simple-evals/blob/main/mmlu_eval.py
    """

    SINGLE_ANSWER = SINGLE_ANSWER_TEMPLATE
    SINGLE_ANSWER_COT = SINGLE_ANSWER_TEMPLATE_COT
    MULTIPLE_ANSWER = MULTIPLE_ANSWER_TEMPLATE
    MULTIPLE_ANSWER_COT = MULTIPLE_ANSWER_TEMPLATE_COT


class DeprecatedArgs(TypedDict, total=False):
    shuffle: bool | Random


@solver
def multiple_choice(
    *,
    template: str | None = None,
    cot: bool = False,
    multiple_correct: bool = False,
    max_tokens: int | None = None,
    **kwargs: Unpack[DeprecatedArgs],
) -> Solver:
    """Multiple choice question solver. Formats a multiple choice question prompt, then calls `generate()`.

    Note that due to the way this solver works, it has some constraints:

    1. The `Sample` must have the `choices` attribute set.
    2. The only built-in compatible scorer is the `choice` scorer.
    3. It calls `generate()` internally, so you don't need to call it again

    Args:
      template: Template to use for the multiple choice question.
        The defaults vary based on the options and are taken from the `MultipleChoiceTemplate` enum. The template will have questions and possible answers substituted into it before being sent to the model. Consequently it requires three specific template variables:

          - `{question}`: The question to be asked.
          - `{choices}`: The choices available, which will be formatted as a
            list of A) ... B) ... etc. before sending to the model.
          - `{letters}`: (optional) A string of letters representing the choices, e.g.
            "A,B,C". Used to be explicit to the model about the possible answers.
      cot: Default `False`. Whether the solver should perform chain-of-thought
        reasoning before answering. NOTE: this has no effect if you provide a custom template.
      multiple_correct: Default `False`. Whether to allow multiple
        answers to the multiple choice question. For example, "What numbers are
        squares? A) 3, B) 4, C) 9" has multiple correct answers, B and C. Leave
        as `False` if there's exactly one correct answer from the choices
        available. NOTE: this has no effect if you provide a custom template.
      max_tokens: Default `None`. Controls the number of tokens generated through the call
        to generate().
      **kwargs (Any): Deprecated arguments for backward compatibility.

    #### Shuffling

    You can shuffle choices when you load your dataset by using the `shuffle_choices` method or parameter of the datasets API.
    """
    shuffle: bool | Random = False
    if "shuffle" in kwargs:
        shuffle = kwargs["shuffle"]

        if shuffle:
            warn_once(
                logger,
                "The multiple choice shuffle parameter is deprecated. Please shuffle choices at the time your dataset is read by using the shuffle_choices method/parameter of the datasets API.",
            )

    if template and not valid_template(template):
        raise ValueError(
            "The template must contain '{question}' and '{choices}' placeholders for string substitution."
        )

    if template is None:
        if multiple_correct:
            if cot:
                template = MULTIPLE_ANSWER_TEMPLATE_COT
            else:
                template = MULTIPLE_ANSWER_TEMPLATE
        else:
            if cot:
                template = SINGLE_ANSWER_TEMPLATE_COT
            else:
                template = SINGLE_ANSWER_TEMPLATE

    template = resource(template)

    if shuffle is True:
        shuffle = Random()

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if not state.choices:
            raise ValueError("The multiple_choice solver requires samples with choices")

        if isinstance(shuffle, Random):
            state.choices.shuffle(shuffle)

        # Memoise the current prompt (which is the raw "question" part of the
        # sample). Required in case we unshuffle, because we then alter message
        # history based on the multiple-choice template.
        original_question = state.user_prompt.text

        state.user_prompt.text = prompt(
            question=state.user_prompt.text,
            choices=state.choices,
            template=str(template),
        )

        state = await generate(state, max_tokens=max_tokens)

        answers = parse_answers(state, multiple_correct)
        if answers:
            # If we've found answers, update the state appropriately
            set_choices_based_on_generated_response(
                state=state,
                answers=answers,
            )
            if shuffle:
                pretend_we_didnt_shuffle(
                    state=state,
                    original_question=original_question,
                    template=str(template),
                )

        return state

    return solve
