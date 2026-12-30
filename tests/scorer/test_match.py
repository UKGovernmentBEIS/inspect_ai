from typing import Literal

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai.scorer import CORRECT, INCORRECT, Target, match
from inspect_ai.scorer._common import match_str


@pytest.mark.anyio
async def test_number_eol():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="28 + 32 = 60\nThis solves the problem.")
    result = await scorer(state, Target(["60"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_non_number_eol_markdown():
    scorer = match(numeric=True)
    state = simple_task_state(
        model_output="**ANSWER: 28 + 32 = 60**\nThis solves the problem."
    )
    result = await scorer(state, Target(["60"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_non_numeric_match():
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="28 + 32 = 60%\nThis solves the problem.")
    result = await scorer(state, Target(["60", "60%"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_non_numeric_match_end():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="28 + 32 = 60%")
    result = await scorer(state, Target(["60%"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_non_numeric_match_plain():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="28 + 32 = 60%")
    result = await scorer(state, Target(["32"]))

    assert result.text == CORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output,target,location,expected",
    [
        # the documented Target(["60", "60%"]) recipe must not accept a number
        # that merely ends (or starts) with the target's digits
        ("The answer is 160%", ["60", "60%"], "end", INCORRECT),
        ("The answer is 1,060%", ["60", "60%"], "end", INCORRECT),
        ("The answer is 25", ["5", "5%"], "end", INCORRECT),
        ("The answer is 6.5%", ["5", "5%"], "end", INCORRECT),
        ("600% of the base", ["60", "60%"], "begin", INCORRECT),
        ("It rose 160% overall", ["60", "60%"], "any", INCORRECT),
        ("The answer is 60%", ["60", "60%"], "end", CORRECT),
        ("The rate is 60%.", ["60", "60%"], "end", CORRECT),
        ("60% of the base", ["60", "60%"], "begin", CORRECT),
        ("It rose 60% overall", ["60", "60%"], "any", CORRECT),
        ("Answers: 40%,60%", ["60", "60%"], "end", CORRECT),
        ("Growth was 12.5%", ["2.5", "2.5%"], "end", INCORRECT),
        # a target ending in a digit must not match the start of a longer number
        ("We used GPT-4.5 today", ["GPT-4"], "any", INCORRECT),
        ("We used GPT-4 today", ["GPT-4"], "any", CORRECT),
        ("I counted 160 items", ["60 items"], "end", INCORRECT),
        ("I counted 60 items", ["60 items"], "end", CORRECT),
    ],
)
async def test_numeric_text_target_does_not_split_number(
    model_output: str,
    target: list[str],
    location: Literal["begin", "end", "any"],
    expected: str,
) -> None:
    scorer = match(numeric=True, location=location)
    result = await scorer(simple_task_state(model_output=model_output), Target(target))

    assert result is not None
    assert result.text == expected


@pytest.mark.anyio
async def test_numeric_end_no_digit_suffix_match():
    # "25" ends with "5" as a string, but 25 != 5 as a number
    scorer = match(numeric=True)
    state = simple_task_state(model_output="The answer is 25")
    result = await scorer(state, Target(["5"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_end_no_digit_suffix_match_multidigit():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="the value is 110")
    result = await scorer(state, Target(["10"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_begin_no_digit_prefix_match():
    # "50" starts with "5" as a string, but 50 != 5 as a number
    scorer = match(numeric=True, location="begin")
    state = simple_task_state(model_output="50 is the answer")
    result = await scorer(state, Target(["5"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_any_no_digit_substring_match():
    # "5" is a substring of "25", but no token equals 5
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="got 25 here")
    result = await scorer(state, Target(["5"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_any_finds_number_in_middle():
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="first 7 then 25 then done")
    result = await scorer(state, Target(["25"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_any_answer_is_matched_number():
    # the Score.answer should be the matched number, not the full output
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="first 7 then 25 then done")
    result = await scorer(state, Target(["25"]))

    assert result.text == CORRECT
    assert result.answer == "25"


@pytest.mark.anyio
async def test_numeric_negative_target_wrong_sign():
    # target -5 must not match output 5
    scorer = match(numeric=True)
    state = simple_task_state(model_output="5")
    result = await scorer(state, Target(["-5"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_negative_target_correct():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="the result is -5")
    result = await scorer(state, Target(["-5"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_negative_target_correct_with_trailing_text():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="the result is -5 exactly")
    result = await scorer(state, Target(["-5"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_decimal_target():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="pi is approximately 3.14")
    result = await scorer(state, Target(["3.14"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_decimal_target_wrong():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="pi is approximately 33.14")
    result = await scorer(state, Target(["3.14"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_scientific_target():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="the value is 1000")
    result = await scorer(state, Target(["1e3"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_normalization_preserved():
    # 2.0 should still match 2 after normalization
    scorer = match(numeric=True)
    state = simple_task_state(model_output="2.0")
    result = await scorer(state, Target(["2"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_negative_normalization():
    # -5.0 should match -5 after normalization
    scorer = match(numeric=True)
    state = simple_task_state(model_output="result: -5.0")
    result = await scorer(state, Target(["-5"]))

    assert result.text == CORRECT


# --- location="exact" strictness ---------------------------------------------
# normalize_number must not silently truncate a value with trailing content
# to its numeric prefix (e.g. "5 some text" -> "5").


@pytest.mark.anyio
async def test_numeric_exact_rejects_trailing_text():
    scorer = match(numeric=True, location="exact")
    state = simple_task_state(model_output="5 some text")
    result = await scorer(state, Target(["5"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_exact_rejects_trailing_alpha():
    scorer = match(numeric=True, location="exact")
    state = simple_task_state(model_output="5abc")
    result = await scorer(state, Target(["5"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_exact_clean_match():
    scorer = match(numeric=True, location="exact")
    state = simple_task_state(model_output="5")
    result = await scorer(state, Target(["5"]))

    assert result.text == CORRECT


# --- unicode / sign-variant numbers in model output --------------------------
# The gate predicate must agree with the parser: any token the parser can
# turn into a finite number is recognised as a number token.


@pytest.mark.anyio
async def test_numeric_unicode_minus_in_output():
    # U+2212 MINUS SIGN, not ASCII hyphen-minus
    scorer = match(numeric=True)
    state = simple_task_state(model_output="answer: −5")
    result = await scorer(state, Target(["-5"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_vulgar_fraction_in_output():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="the result is ½")
    result = await scorer(state, Target(["0.5"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_negative_vulgar_fraction_in_output():
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="got -½ as the result")
    result = await scorer(state, Target(["-0.5"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_mixed_fraction_in_output():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="answer 2½")
    result = await scorer(state, Target(["2.5"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_chinese_numeral_in_output():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="result: 三")
    result = await scorer(state, Target(["3"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_fullwidth_digits_in_output():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="the answer is １２３")
    result = await scorer(state, Target(["123"]))

    assert result.text == CORRECT


# --- position-fragility guards ----------------------------------------------
# Before the fix, `first_number_normalized` fell back to words[0] when no
# token was recognised as a number, so a unicode token would only match
# when it happened to land at the scan's starting position. Both cases
# below must now match regardless of position.


@pytest.mark.anyio
async def test_numeric_unicode_minus_with_trailing_text():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="the answer is -½ extra")
    result = await scorer(state, Target(["-0.5"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_unicode_minus_with_leading_text():
    scorer = match(numeric=True, location="begin")
    state = simple_task_state(model_output="leading text then -½")
    result = await scorer(state, Target(["-0.5"]))

    # location="begin" semantically means "the first number in the value",
    # not "the value must start with a number".
    assert result.text == CORRECT


# --- any unmatched returns raw output ---------------------------------------
# Counterpoint to test_numeric_any_answer_is_matched_number: when no number
# matches, fall back to the raw model output rather than an extracted form.


@pytest.mark.anyio
async def test_numeric_any_answer_when_no_match():
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="got 7 and 11")
    result = await scorer(state, Target(["25"]))

    assert result.text == INCORRECT
    assert result.answer == "got 7 and 11"


# --- numbers with sentence / enclosing punctuation ---------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        "The answer is 42!",
        "The answer is 42?",
        "The answer is 42:",
        "The answer is (42).",
        "The answer is [42]",
        'The answer is "42"',
    ],
)
async def test_numeric_match_with_punctuation(model_output: str):
    scorer = match(numeric=True)
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == CORRECT
    assert result.answer == "42"


@pytest.mark.anyio
async def test_numeric_match_any_with_punctuation():
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="The total is (42)!")
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == CORRECT
    assert result.answer == "42"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        "The answer is 42！",
        "The answer is 42？",
        "The answer is 42：",
        "The answer is 42；",
        "The answer is （42）",
        "The answer is ［42］",
        "The answer is ｛42｝",
        "The answer is ＂42＂",
        "The answer is ｀42｀",
        "The answer is ＇42＇",
        "The answer is （42）。",
        "答え: 42。",
        "The answer is 「42」",
        "The answer is 『42』",
        "The answer is 【42】",
        "答えは 「42」",
    ],
)
async def test_numeric_match_with_fullwidth_punctuation(model_output: str):
    scorer = match(numeric=True)
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == CORRECT
    assert result.answer == "42"


@pytest.mark.anyio
async def test_numeric_match_any_with_fullwidth_punctuation():
    scorer = match(numeric=True, location="any")
    state = simple_task_state(model_output="first 7 then （42） then done")
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == CORRECT
    assert result.answer == "42"


@pytest.mark.anyio
async def test_numeric_match_begin_with_fullwidth_punctuation():
    scorer = match(numeric=True, location="begin")
    state = simple_task_state(model_output="（42） is the answer")
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == CORRECT
    assert result.answer == "42"


@pytest.mark.anyio
async def test_numeric_end_uses_last_fullwidth_number():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="途中は 7。 答え: 42。")

    last = await scorer(state, Target(["42"]))
    assert last.text == CORRECT
    assert last.answer == "42"

    earlier = await scorer(state, Target(["7"]))
    assert earlier.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_fullwidth_punctuation_on_target():
    scorer = match(numeric=True)
    state = simple_task_state(model_output="答え: 42。")
    result = await scorer(state, Target(["（42）"]))

    assert result is not None
    assert result.text == CORRECT
    assert result.answer == "42"


@pytest.mark.anyio
async def test_numeric_fullwidth_decimal_is_not_trimmed_to_integer():
    # U+FF0E is a decimal separator, same as ASCII ".". Stripping it would
    # score "．42" (0.42) as 42.
    scorer = match(numeric=True)
    state = simple_task_state(model_output="The answer is ．42")

    as_integer = await scorer(state, Target(["42"]))
    assert as_integer.text == INCORRECT

    as_decimal = await scorer(state, Target(["0.42"]))
    assert as_decimal.text == CORRECT

    state = simple_task_state(model_output="The answer is 42．5")
    fractional = await scorer(state, Target(["42.5"]))
    assert fractional.text == CORRECT
    collapsed = await scorer(state, Target(["42"]))
    assert collapsed.text == INCORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_output",
    [
        # operator characters express bounds/approximations, not the value:
        # they must NOT be trimmed into a match (false CORRECTs inflate
        # scores silently — nobody audits their passing samples)
        "The answer is <42",
        "The answer is >=42",
        "The answer is ~42",
        "The answer is &42",
        "The answer is ＜42",
    ],
)
async def test_numeric_match_operator_prefix_stays_incorrect(model_output: str):
    scorer = match(numeric=True)
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_match_exact_rejects_punctuation():
    # location="exact" stays actually exact: punctuation-wrapped numbers
    # do not match (the trim applies to begin/end/any extraction only)
    scorer = match(numeric=True, location="exact")

    state = simple_task_state(model_output="(42)")
    result = await scorer(state, Target(["42"]))
    assert result is not None
    assert result.text == INCORRECT

    state = simple_task_state(model_output="42!")
    result = await scorer(state, Target(["42"]))
    assert result is not None
    assert result.text == INCORRECT

    state = simple_task_state(model_output="（42）")
    result = await scorer(state, Target(["42"]))
    assert result is not None
    assert result.text == INCORRECT

    state = simple_task_state(model_output="42。")
    result = await scorer(state, Target(["42"]))
    assert result is not None
    assert result.text == INCORRECT

    state = simple_task_state(model_output="「42」")
    result = await scorer(state, Target(["42"]))
    assert result is not None
    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_match_exact_still_matches_clean_number():
    scorer = match(numeric=True, location="exact")
    state = simple_task_state(model_output="42")
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_long_repeated_chinese_units_malformed_no_crash():
    # Long repeated-unit output previously raised RecursionError in the
    # compound-unit parser instead of returning a score; malformed output
    # scores INCORRECT, as it did before the compound-unit change.
    scorer = match(numeric=True)
    state = simple_task_state(model_output="万" * 1100 + "x")
    result = await scorer(state, Target(["42"]))

    assert result is not None
    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_long_repeated_chinese_units_scores():
    # A long repeated-unit numeral still parses (to 0.0) and can match.
    scorer = match(numeric=True)
    state = simple_task_state(model_output="万" * 1100)
    result = await scorer(state, Target(["0"]))

    assert result is not None
    assert result.text == CORRECT


@pytest.mark.anyio
async def test_numeric_match_digit_run_before_chinese_unit():
    # 12万 is 120_000, not 2·10⁴: the digits before the unit are a run
    scorer = match(numeric=True)
    state = simple_task_state(model_output="The population is 12万")

    result = await scorer(state, Target(["120000"]))
    assert result is not None
    assert result.text == CORRECT
    assert result.answer is not None and float(result.answer) == 120_000.0

    result = await scorer(state, Target(["20000"]))
    assert result is not None
    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_numeric_match_digit_run_outside_float_range():
    # A run long enough to lose its float counterpart must score INCORRECT,
    # not raise OverflowError out of the comparison.
    scorer = match(numeric=True)
    state = simple_task_state(model_output="9" * 305 + "万")

    result = await scorer(state, Target(["1"]))
    assert result is not None
    assert result.text == INCORRECT

    # The target is a number the run cannot represent either, so there is
    # nothing to match against; it must not raise on the way to that answer.
    result = await scorer(state, Target(["10" + "0" * 309]))
    assert result is not None
    assert result.text == INCORRECT


# match(numeric=True) compares exact integers exactly, whatever their spelling (#6537)
def _numeric_match(
    value: str,
    target: str,
    location: Literal["begin", "end", "any", "exact"] = "end",
) -> bool:
    return match_str(
        value,
        target,
        location=location,
        ignore_case=True,
        ignore_punctuation=True,
        numeric=True,
    )[1]


@pytest.mark.parametrize(
    "answer", ["187503", "187503.0", "1.87503e5", "187,503", "１８７５０３"]
)
def test_exact_spellings_match(answer: str) -> None:
    assert _numeric_match(f"ANSWER: {answer}", "187503")


@pytest.mark.parametrize(
    "answer", ["187503", "187503.0", "1.87503e5", "187,503", "１８７５０３"]
)
def test_exact_spellings_differ(answer: str) -> None:
    assert not _numeric_match(f"ANSWER: {answer}", "187500")


def test_adjacent_integers_above_2_53() -> None:
    assert not _numeric_match(f"ANSWER: {2**53 + 1}", str(2**53))
    assert _numeric_match(f"ANSWER: {2**53 + 1}", str(2**53 + 1))


def test_fullwidth_separator_uses_approximate_fallback() -> None:
    # "．" needs the Unicode fallback: approximate, so it keeps the .5g comparison
    assert _numeric_match("ANSWER: １８７５０３．０", "187503")
    assert _numeric_match(
        "ANSWER: １８７５０３．０", "187500"
    )  # documented limit: fallback parses stay approximate (a later fix may flip this)


def test_non_integers_keep_float_formatting() -> None:
    assert _numeric_match("ANSWER: 1.20", "1.2")
    assert _numeric_match("ANSWER: 1.2", "1.20")
    assert _numeric_match("ANSWER: 0.1", "0.10")
    assert not _numeric_match("ANSWER: 1.3", "1.2")


def test_integer_vs_non_integer() -> None:
    assert _numeric_match("ANSWER: 12.0", "12")
    assert not _numeric_match("ANSWER: 12.5", "12")


def test_non_finite_still_rejected() -> None:
    # float() gives inf for 1e999, so it is not a number: the answer falls back to the 7 before it
    assert _numeric_match("7 then 1e999", "7")
    assert not _numeric_match("ANSWER: 1e999", str(10**999))


def test_other_locations() -> None:
    assert _numeric_match("the total was 187503 dollars", "187503", location="any")
    assert not _numeric_match("the total was 187503 dollars", "187500", location="any")
    assert _numeric_match("187503 is the answer", "187503", location="begin")
    assert not _numeric_match("187503 is the answer", "187500", location="begin")
    assert _numeric_match("187503", "187503", location="exact")
    assert not _numeric_match("187503", "187500", location="exact")
    assert not _numeric_match("(42)", "42", location="exact")


def test_unchanged_small_cases() -> None:
    assert _numeric_match("ANSWER: 18", "18")
    assert not _numeric_match("ANSWER: 25", "5")
    assert _numeric_match("ANSWER: 12000", "12000")
    assert not _numeric_match("ANSWER: 12001", "12000")


def test_negative_integers_and_zero() -> None:
    assert not _numeric_match("ANSWER: -187503", "-187500")
    assert _numeric_match("ANSWER: -187503", "-187503")
    # decided by value: -0 equals 0
    assert _numeric_match("ANSWER: -0", "0")


def test_any_location_skips_an_earlier_near_miss() -> None:
    assert _numeric_match("187500 or 187503", "187503", location="any")


def test_huge_exponent_does_not_stall_exact_location() -> None:
    # the finite-float check runs before Decimal/int; without it this takes minutes
    assert not _numeric_match("1e999999999", "5", location="exact")
    assert _numeric_match("0e999999999", "0", location="exact")


@pytest.mark.anyio
async def test_numeric_near_miss_scores_incorrect_with_unchanged_answer() -> None:
    scorer = match(numeric=True)
    state = simple_task_state(model_output="ANSWER: 187503")
    result = await scorer(state, Target(["187500"]))

    assert result is not None
    assert result.text == INCORRECT
    assert result.answer == "1.875e+05"


@pytest.mark.parametrize(
    "value,target,location,expected",
    [
        # one label is the tail of the other, so a plain endswith or
        # substring test grades the wrong label as correct
        ("invalid", "valid", "end", False),
        ("So the answer is invalid.", "valid", "end", False),
        ("untrue", "true", "end", False),
        ("disagree", "agree", "any", False),
        ("validity", "valid", "begin", False),
        ("validity", "valid", "any", False),
        ("my_valid", "valid", "end", False),
        # the label itself still matches, including with punctuation
        ("valid", "valid", "end", True),
        ("Answer: valid.", "valid", "end", True),
        ("So the answer is valid.", "valid", "end", True),
        ("valid, because the premises hold", "valid", "begin", True),
        ("the argument is valid overall", "valid", "any", True),
        ("invalid", "invalid", "end", True),
        # the same suffix trap in a cased script beyond Latin: the
        # Cyrillic word for incorrect ends with the word for correct
        ("Это неверно", "верно", "end", False),
        ("Это неверно", "верно", "any", False),
        ("неверно", "верно", "any", False),
        ("мой_верно", "верно", "end", False),
        # a standalone Cyrillic label still matches
        ("верно", "верно", "end", True),
        ("Это верно", "верно", "end", True),
        ("Это верно.", "верно", "end", True),
        ("верно, потому что посылки верны", "верно", "begin", True),
        # a digit next to a letter does not split a word or a number,
        # so a unit written against the number still matches
        ("The weight is 60kg", "60", "any", True),
        ("60kg", "60", "begin", True),
        ("The distance is 5km", "km", "end", True),
        ("5km", "km", "any", True),
        ("верно2", "верно", "begin", True),
        # splitting a number or a word still does not match
        ("The weight is 160kg", "60", "any", False),
        ("The weight is 60.5kg", "60", "any", False),
        ("The distance is 5kms", "km", "any", False),
        ("valid_2", "valid", "begin", False),
        ("valid_2", "valid", "any", False),
        ("my_valid", "valid", "any", False),
        # a standalone label wrapped in underscores as emphasis still
        # matches, at every location
        ("_valid_ because the premises hold", "valid", "begin", True),
        ("__valid__ because the premises hold", "valid", "begin", True),
        ("Answer: _valid_.", "valid", "end", True),
        ("Answer: __valid__.", "valid", "end", True),
        ("the answer is _valid_ overall", "valid", "any", True),
        ("the answer is __valid__ overall", "valid", "any", True),
        # but an underscore joining a longer word is no wrapper
        ("my__valid", "valid", "end", False),
        ("my__valid", "valid", "any", False),
        ("valid__2", "valid", "begin", False),
        ("valid__2", "valid", "any", False),
        ("Answer: _valid_2.", "valid", "end", False),
        ("the answer is my_valid overall", "valid", "any", False),
        # canonically equivalent spellings compare the same: a
        # decomposed accented letter (e plus a combining acute) must
        # not slip past the word boundary that the precomposed
        # spelling respects, and the two spellings match each other
        ("défaire", "faire", "end", False),
        ("de\u0301faire", "faire", "end", False),
        ("défaire", "faire", "any", False),
        ("de\u0301faire", "faire", "any", False),
        ("à faire", "faire", "end", True),
        ("a\u0300 faire", "faire", "end", True),
        ("défaire", "de\u0301faire", "exact", True),
        ("de\u0301faire", "défaire", "exact", True),
        ("de\u0301faire", "défaire", "end", True),
        # a target in a script written without spaces can still be
        # found inside a longer string
        ("答案是巴黎", "巴黎", "end", True),
        ("答案是巴黎", "巴黎", "any", True),
        ("巴黎是首都", "巴黎", "begin", True),
        # exact is unchanged
        ("invalid", "valid", "exact", False),
        ("valid", "valid", "exact", True),
    ],
)
def test_text_match_does_not_split_a_word(
    value: str,
    target: str,
    location: Literal["begin", "end", "any", "exact"],
    expected: bool,
) -> None:
    assert match_str(value, target, location=location)[1] is expected


@pytest.mark.anyio
async def test_suffix_label_scores_incorrect() -> None:
    scorer = match()
    state = simple_task_state(model_output="invalid")
    result = await scorer(state, Target(["valid"]))

    assert result is not None
    assert result.text == INCORRECT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "location,model_output",
    [
        ("begin", "_valid_ because the premises hold"),
        ("begin", "__valid__ because the premises hold"),
        ("end", "Answer: _valid_."),
        ("end", "Answer: __valid__."),
        ("any", "the answer is _valid_ overall"),
        ("any", "the answer is __valid__ overall"),
    ],
)
async def test_underscore_wrapped_label_scores_correct(
    location: Literal["begin", "end", "any"], model_output: str
) -> None:
    scorer = match(location=location)
    state = simple_task_state(model_output=model_output)
    result = await scorer(state, Target(["valid"]))

    assert result is not None
    assert result.text == CORRECT


@pytest.mark.anyio
async def test_underscore_wrapped_percent_scores_correct() -> None:
    scorer = match(numeric=True)
    state = simple_task_state(model_output="Answer: _60%_.")
    result = await scorer(state, Target(["60", "60%"]))

    assert result is not None
    assert result.text == CORRECT
