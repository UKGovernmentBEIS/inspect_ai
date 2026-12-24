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


# The same line prefixes are used for wrapper normalization and revision
# selection. Once a list starts, separator-delimited items keep an enclosing
# answer marker from being interpreted as another choice.
_ANSWER_WRAPPER = r"(?:\*{1,2}|__|`|[$]{1,2})[ \t]*+"
_ANSWER_PREFIX = (
    rf"^[ \t]*+(?:{_ANSWER_WRAPPER})?(?:final[ \t]++(?:{_ANSWER_WRAPPER})?)?"
)
_LABELS = r"[A-Za-z\d](?:[A-Za-z\d ,]*[A-Za-z\d,])?"
_WRAPPED_CHOICE = rf"(?P<marker>\$|\*\*)\s*(?P<labels>{_LABELS})\s*(?P=marker)"
_ANSWER_ITEM = rf"(?:[A-Za-z\d]++|\$\s*{_LABELS}\s*\$|\*\*\s*{_LABELS}\s*\*\*)"
_WRAPPED_ANSWER_LINE = re.compile(
    rf"(?P<prefix>{_ANSWER_PREFIX}ANSWER[ \t]*+:\s*+)"
    rf"(?P<choices>{_ANSWER_ITEM}(?:[ ,/&;+|]++{_ANSWER_ITEM})*+[ ,]*+)"
    r"(?:(?P<punctuation>[ \t]*+[!?])|"
    r"(?=[ \t]*+(?:[.(]|(?:\*{1,2}|__|`|[$]{1,2})?[.!?]?[ \t]*+\r?$)))",
    flags=re.IGNORECASE | re.MULTILINE,
)


def _normalize_wrapped_answer_line(match: re.Match[str]) -> str:
    labels = match.group("choices")
    punctuation = match.group("punctuation") or ""
    # A newline inside this list can only occur in a balanced wrapper.
    # Treat its terminal ! or ? like a period in the normalized line, but
    # leave ordinary non-wrapped answer punctuation and precedence alone.
    if punctuation and "\n" in labels:
        punctuation = punctuation[:-1] + "."
    return (
        match.group("prefix")
        + re.sub(_WRAPPED_CHOICE, r"\g<labels>", labels)
        + punctuation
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
    # Normalize complete answer lists first, where balanced wrappers can
    # safely span an opening newline without consuming a later prose mention.
    completion = _WRAPPED_ANSWER_LINE.sub(
        _normalize_wrapped_answer_line, state.output.completion
    )

    # Remove wrappers before matching so trailing text still reaches the lenient fallback.
    # Require content on the opening line so a closing marker cannot pair
    # with prose on the next line. The closing marker itself may wrap.
    # Each run of spaces can match only one way in these patterns, so matching
    # model output stays linear (the inner text cannot end in a space).
    completion = re.sub(
        r"\x24[^\S\r\n]*([A-Za-z\d](?:[A-Za-z\d ,]*[A-Za-z\d,])?)\s*\x24",
        r"\1",
        completion,
    )
    completion = re.sub(
        r"\*\*[^\S\r\n]*([A-Za-z\d](?:[A-Za-z\d ,]*[A-Za-z\d,])?)\s*\*\*",
        r"\1",
        completion,
    )
    completion = re.sub(
        r"(?i)(^|[:,])(\s*)\(([A-Za-z\d])\)(?=\s*(?:,|\.|\n|\Z))",
        r"\1\2\3",
        completion,
    )

    # First find strict answer lines. We're looking for a line which contains the expected
    # ANSWER: <answer> string with only whitespace or a period/full stop at the end.
    # The CoT templates instruct the model to put the answer on the LAST line,
    # so if there are multiple matching lines we take the last one.
    # Possessive quantifiers keep matching linear on long runs of spaces. The
    # second branch keeps the whitespace-only answer that `\s*` reached by
    # backtracking (e.g. "ANSWER: \n").
    matches = list(
        re.finditer(
            r"(?i)^ANSWER\s*:(?:\s*+|[^\S ]*+)([A-Za-z\d ,]++)\s*(?:$|\n|\.)",
            completion,
            flags=re.MULTILINE,
        )
    )
    last_strict = matches[-1] if matches else None

    # After a strict answer, only a new answer line can revise it. Keep the
    # original inline fallback when there was no strict answer at all.
    prefix = ""
    end = r"(?:[^\w]|$)"
    start = 0
    if last_strict:
        prefix = _ANSWER_PREFIX
        # Unlike other wrappers, closing underscores are word characters.
        end = r"(?:[^\w]|__(?=[.!?]?[ \t]*+\r?$)|$)"
        start = last_strict.start() + 1

    lenient = list(
        re.compile(rf"(?im){prefix}ANSWER\s*:\s*([A-Za-z\d ,]+){end}").finditer(
            completion, start
        )
    )
    match = lenient[-1] if lenient else last_strict

    if match is None:
        return set()

    matched = match.group(1)
    # Only a lenient match can stop at a separator inside a choice list.
    lenient_tail = completion[match.end(1) :] if lenient else ""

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

    if multiple_correct:
        # Match must contain only the allowed choices
        # (may be separated by commas, spaces, the word 'and', or nothing at all)

        matched = matched.replace(" AND ", ",")

        matched = matched.replace(" ", "")

        # ignore empty tokens (e.g. from a trailing or Oxford comma)
        split_comma = set(x for x in matched.split(",") if x)
        if split_comma.issubset(allowed_options):
            answers = split_comma
            return answers

        split_nothing = set(matched)
        if split_nothing.issubset(allowed_options):
            answers = split_nothing
            return answers

    else:
        # Match must contain a single letter in the allowed choices; tolerate a
        # stray comma (e.g. "ANSWER: A,") the way the multiple_correct branch does
        single_tokens = [token for token in matched.split(",") if token]
        if len(single_tokens) == 1 and single_tokens[0] in allowed_options:
            answers = {single_tokens[0]}
            return answers

    return set()


# Possessive `[ \t]*+` so a long run of spaces is scanned once.
_ANSWER_END = r"[.!?,)`]?[*_$]*[.!?,)`]?[ \t]*(?:\r?\n|$)"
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
    the answer (optional `.!?,)` or a backtick and closing `**`, `__` or `$`, then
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
