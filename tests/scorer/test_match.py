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


# --- boxed final answers and answer-marker scan bounds (#6536) ---------------


@pytest.mark.parametrize(
    ("completion", "target", "expected_answer", "expected_match"),
    [
        (
            "She earns 9 * 2 = 18 dollars a day.\n\nANSWER: \\boxed{126}",
            "18",
            "126",
            False,
        ),
        (
            "Janet sells them at $2 per egg.\n\nANSWER: \\boxed{18}",
            "18",
            "18",
            True,
        ),
        ("ANSWER: 18", "18", "18", True),
    ],
)
def test_numeric_boxed_issue_repro_table(
    completion: str,
    target: str,
    expected_answer: str,
    expected_match: bool,
) -> None:
    assert match_str(
        completion,
        target,
        location="end",
        ignore_case=True,
        ignore_punctuation=True,
        numeric=True,
    ) == (expected_answer, expected_match)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("completion", "target", "expected_score", "expected_answer"),
    [
        # Wrapper variants, nested boxes, and styling macros
        ("9 * 2 = 18.\n\\boxed{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\fbox{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\beginboxed{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\nboxed{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\nfbox{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\noxed{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\boxed{\\fbox{ 42 }}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\boxed{\\mathbf{42}}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\textbf{\\boxed{42}}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\boxed{\\left(42\\right)}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\boxed{42\\text{ cm}}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\boxed{x = 42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\nANSWER: \\boxed{18}\\text{ dollars}", "18", CORRECT, "18"),
        # Math delimiters, markdown bold, trailing sentence punctuation, currency, commas
        ("9 * 2 = 18.\nANSWER: $\\boxed{42}$.", "42", CORRECT, "42"),
        ("9 * 2 = 18.\nANSWER: $$\\boxed{42}$$", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\[\\boxed{42}\\]", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n\\(\\boxed{42}\\)", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n**ANSWER: \\boxed{42}**", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n**Answer:** \\boxed{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\n**Answer**: \\boxed{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\nANSWER:\\boxed{42}", "42", CORRECT, "42"),
        ("9 * 2 = 18.\nANSWER: \\boxed{\\$1,234.50}", "1234.5", CORRECT, "1234.5"),
        ("9 * 2 = 18.\nANSWER: \\boxed{1\\,234}", "1234", CORRECT, "1234"),
        ("9 * 2 = 18.\nANSWER: \\boxed{-3.25}", "-3.25", CORRECT, "-3.25"),
        # Minus sign outside the box is preserved
        ("9 * 2 = 18.\nANSWER: -\\boxed{42}", "-42", CORRECT, "-42"),
        ("9 * 2 = 18.\nANSWER: $-\\boxed{42}$", "-42", CORRECT, "-42"),
        ("9 * 2 = 18.\n-\\boxed{42}", "-42", CORRECT, "-42"),
        # Adjacent box after period, `$...$`, `=`, brackets, or CJK does not glue tokens
        ("She earns 18.\\boxed{126}", "126", CORRECT, "126"),
        ("She earns 18.\\boxed{126}", "18", INCORRECT, "126"),
        ("She earns 18.$\\boxed{126}$", "126", CORRECT, "126"),
        ("She earns 18.**\\boxed{126}**", "126", CORRECT, "126"),
        ("\\boxed{9}\\boxed{18}", "18", CORRECT, "18"),
        ("$\\boxed{9}$$\\boxed{18}$", "18", CORRECT, "18"),
        ("9 * 2 = 18. $x=\\boxed{42}$", "42", CORRECT, "42"),
        ("9 * 7 * 2 =\\boxed{126}", "126", CORRECT, "126"),
        ("Answer(\\boxed{42})", "42", CORRECT, "42"),
        ("答えは「\\boxed{42}」", "42", CORRECT, "42"),
        ("答えは\\boxed{42}です。", "42", CORRECT, "42"),
        # Inequality bounds and bare percentages stay rejected
        ("Earlier 42.\nThe answer is <\\boxed{42}", "42", INCORRECT, ""),
        ("Earlier 42.\nThe answer is <$\\boxed{42}$", "42", INCORRECT, ""),
        ("Earlier 42.\nThe answer is <=\\boxed{42}", "42", INCORRECT, ""),
        ("Earlier 42.\nANSWER: \\boxed{< 42}", "42", INCORRECT, ""),
        ("Earlier 60.\nANSWER: \\boxed{60}%", "60", INCORRECT, ""),
        ("Earlier 60.\nANSWER: $\\boxed{60}$%", "60", INCORRECT, ""),
        # Compound math expressions inside a box do not match a single operand
        ("ANSWER: \\boxed{\\frac{ 18 }{ 7 }}", "7", INCORRECT, ""),
        ("ANSWER: \\boxed{18 / 7}", "7", INCORRECT, ""),
        ("ANSWER: \\boxed{3 + 18}", "18", INCORRECT, ""),
        ("ANSWER: \\boxed{18 + \\sqrt{2}}", "18", INCORRECT, ""),
        ("ANSWER: \\boxed{2 \\pi}", "2", INCORRECT, ""),
        ("ANSWER: \\boxed{(3, 18)}", "18", INCORRECT, ""),
        ("ANSWER: \\boxed{3 * 6}", "36", INCORRECT, ""),
        ("ANSWER: \\boxed{3 * 6}", "3", INCORRECT, ""),
        ("ANSWER: \\boxed{3 * 6}", "6", INCORRECT, ""),
        ("ANSWER: \\boxed{3*6}", "36", INCORRECT, ""),
        ("ANSWER: \\boxed{3 \\times 6}", "36", INCORRECT, ""),
        ("ANSWER: \\boxed{3 \\cdot 6}", "6", INCORRECT, ""),
        ("ANSWER: \\boxed{(3,18)}", "318", INCORRECT, ""),
        ("ANSWER: \\boxed{(3,18)}", "18", INCORRECT, ""),
        ("ANSWER: \\boxed{(3,18)}", "3", INCORRECT, ""),
        ("ANSWER: \\boxed{3,18}", "318", INCORRECT, ""),
        ("ANSWER: \\boxed{(1, 234)}", "1234", INCORRECT, ""),
        ("ANSWER: \\boxed{(1, 234)}", "234", INCORRECT, ""),
        # Valid thousands separators remain supported
        ("ANSWER: \\boxed{1,234}", "1234", CORRECT, "1234"),
        ("ANSWER: \\boxed{(1,234)}", "1234", CORRECT, "1234"),
        ("ANSWER: \\boxed{\\$1,234,567.89}", "1234567.89", CORRECT, "1.2346e+06"),
        ("ANSWER: \\boxed{1\\,234\\,567}", "1234567", CORRECT, "1.2346e+06"),
        # Boxed arithmetic (including nested boxes and LaTeX-spaced subtraction)
        # does not give credit for an operand
        ("ANSWER: \\boxed{3 + \\boxed{6}}", "6", INCORRECT, ""),
        ("ANSWER: \\boxed{3 + \\boxed{6}}", "3", INCORRECT, ""),
        ("ANSWER: \\boxed{\\boxed{3} + 6}", "6", INCORRECT, ""),
        ("ANSWER: \\boxed{\\boxed{3} + 6}", "3", INCORRECT, ""),
        ("ANSWER: \\boxed{\\boxed{3} + \\boxed{6}}", "6", INCORRECT, ""),
        ("ANSWER: \\boxed{3-\\,6}", "6", INCORRECT, ""),
        ("ANSWER: \\boxed{3-\\,6}", "3", INCORRECT, ""),
        ("ANSWER: \\boxed{x -\\, 6}", "6", INCORRECT, ""),
        ("Earlier 6.\nANSWER: \\boxed{3 + \\boxed{6}}", "6", INCORRECT, ""),
        ("ANSWER: \\boxed{\\text{step: }\\boxed{42}}", "42", CORRECT, "42"),
        ("ANSWER: \\boxed{x = \\boxed{42}}", "42", CORRECT, "42"),
        ("ANSWER: \\boxed{-\\boxed{42}}", "-42", CORRECT, "-42"),
        ("ANSWER: \\boxed{-\\boxed{42}}", "42", INCORRECT, "-42"),
        # Signs and percent suffixes preserved through LaTeX spacing/escaping and math delimiters
        ("ANSWER: \\boxed{-\\,42}", "42", INCORRECT, "-42"),
        ("ANSWER: \\boxed{-\\,42}", "-42", CORRECT, "-42"),
        ("ANSWER: \\boxed{- 42}", "42", INCORRECT, "-42"),
        ("ANSWER: \\boxed{- 42}", "-42", CORRECT, "-42"),
        ("ANSWER: \\boxed{-\\quad 42}", "-42", CORRECT, "-42"),
        ("ANSWER: -\\,\\boxed{42}", "-42", CORRECT, "-42"),
        ("ANSWER: -\\,\\boxed{42}", "42", INCORRECT, "-42"),
        ("ANSWER: $-\\,42$", "-42", CORRECT, "-42"),
        ("\\(-\\,42\\)", "-42", CORRECT, "-42"),
        ("\\(-\\,42\\)", "42", INCORRECT, "-42"),
        ("-\\(\\boxed{42}\\)", "-42", CORRECT, "-42"),
        ("-\\(\\boxed{42}\\)", "42", INCORRECT, "-42"),
        ("-\\[\\boxed{42}\\]", "-42", CORRECT, "-42"),
        ("-\\,\\(\\boxed{42}\\)", "-42", CORRECT, "-42"),
        ("-\\(42\\)", "-42", CORRECT, "-42"),
        ("-\\(42\\)", "42", INCORRECT, "-42"),
        ("ANSWER: \\boxed{60 \\%}", "60", INCORRECT, ""),
        ("ANSWER: \\boxed{60\\,\\%}", "60", INCORRECT, ""),
        ("ANSWER: \\boxed{60} \\%", "60", INCORRECT, ""),
        ("ANSWER: \\boxed{60\\text{ \\%}}", "60", INCORRECT, ""),
        ("ANSWER: 60 \\%", "60", INCORRECT, ""),
        ("$\\boxed{60}$ \\%", "60", INCORRECT, ""),
        ("\\(\\boxed{60}\\) \\%", "60", INCORRECT, ""),
        ("$$\\boxed{60}$$ \\%", "60", INCORRECT, ""),
        # Next-line abstentions and values after prose markers
        ("18. The final answer is\nunknown.", "18", INCORRECT, ""),
        ("18. The final answer is\r\nunknown.", "18", INCORRECT, ""),
        ("18. The final answer is\n\ncannot be determined.", "18", INCORRECT, ""),
        ("18. The final answer is\nreasonable.", "18", CORRECT, "18"),
        ("18. The final answer is\n42.", "42", CORRECT, "42"),
        # Unboxed locale comma groupings remain intact outside boxes
        ("1,23,456", "1,23,456", CORRECT, "1.2346e+05"),
        ("1,23,456", "123456", CORRECT, "1.2346e+05"),
        # Styled text stops at inner answer box
        ("\\textbf{18 then \\boxed{unknown}}", "18", INCORRECT, ""),
        ("\\textbf{18 then \\boxed{}}", "18", INCORRECT, ""),
        ("\\textbf{18 then \\boxed{42}}", "18", INCORRECT, "42"),
        ("\\textbf{18 then \\boxed{42}}", "42", CORRECT, "42"),
        ("\\textbf{18 then -\\boxed{42}}", "-42", CORRECT, "-42"),
        ("\\textbf{18 then -\\boxed{42}}", "42", INCORRECT, "-42"),
        # Prose markers require a value or abstention
        ("18. The final answer is reasonable.", "18", CORRECT, "18"),
        (
            "ANSWER: 18. The answer is determined by substitution.",
            "18",
            CORRECT,
            "18",
        ),
        ("18. The final answer is uniquely determinable.", "18", CORRECT, "18"),
        ("18. The answer is unknown", "18", INCORRECT, ""),
        ("18. The answer is cannot be determined", "18", INCORRECT, ""),
        ("18. The answer cannot be determined", "18", INCORRECT, ""),
        (
            "18. The final answer cannot be determined from the given information.",
            "18",
            INCORRECT,
            "",
        ),
        # Unparseable or truncated final answers after markers or inside boxes do not fall back
        ("Step 1: 9 * 2 = 18.\nANSWER: unknown", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\nFinal answer is: not determinable", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\nFinal answer is unknown", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\nTherefore, the answer is N/A.", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\nResult = \\frac{18}{7}", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\n\\[ \\boxed{\\text{unknown}} \\]", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\\boxed{}", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.$\\boxed{}$", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\n\\textbf{\\boxed{unknown}}", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\n\\boxed{126", "18", INCORRECT, ""),
        ("Step 1: 9 * 2 = 18.\n\\boxed{ \\fbox{unknown} ", "18", INCORRECT, ""),
        ("Step 1: \\boxed{18}.\nANSWER: unknown", "18", INCORRECT, ""),
        # Trailing verification prose does not swallow an earlier announced answer
        ("ANSWER: 18\nThis result is reasonable.", "18", CORRECT, "18"),
        ("ANSWER: 18.\nThe answer is reasonable.", "18", CORRECT, "18"),
        ("ANSWER: 18.\nThus, the answer is reasonable.", "18", CORRECT, "18"),
        (
            "Final answer: 18.\nWe double-checked that the final answer is an integer.",
            "18",
            CORRECT,
            "18",
        ),
        (
            "ANSWER: 42.\nIn summary, the final answer is consistent with the bounds.",
            "42",
            CORRECT,
            "42",
        ),
        (
            "ANSWER: 42.\nNotice that `result = f(x)` has no side effects.",
            "42",
            CORRECT,
            "42",
        ),
        ("28 + 32 = 60.\nAs a result: we are done.", "60", CORRECT, "60"),
        ("28 + 32 = 60.\nThe result is an even integer.", "60", CORRECT, "60"),
        (
            "28 + 32 = 60\n- The answer is positive.\n- The answer is even.",
            "60",
            CORRECT,
            "60",
        ),
        ("28 + 32 = 60\nCheck that the answer is positive.", "60", CORRECT, "60"),
        ("9 * 2 = 18.\n\\boxed{18}\nThis solves the problem.", "18", CORRECT, "18"),
        ("9 * 2 = 18.\n\\boxed{18}\nThe answer is reasonable.", "18", CORRECT, "18"),
    ],
)
async def test_numeric_boxed_and_marker_end_cases(
    completion: str,
    target: str,
    expected_score: str,
    expected_answer: str,
) -> None:
    scorer = match(numeric=True)
    result = await scorer(simple_task_state(model_output=completion), Target([target]))
    assert result is not None
    assert result.text == expected_score
    assert result.answer == expected_answer


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("location", "completion", "expected"),
    [
        ("end", "Step 1: 3/5 = 0.6. ANSWER: \\boxed{60\\%}", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. ANSWER: \\boxed{60 \\%}", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. ANSWER: \\boxed{60\\,\\%}", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. ANSWER: \\boxed{60} \\%", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. ANSWER: \\boxed{60\\text{ \\%}}", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. ANSWER: 60 \\%", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. $\\boxed{60}$ \\%", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. \\(\\boxed{60}\\) \\%", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. $$\\boxed{60}$$ \\%", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. ANSWER: \\boxed{60}%", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. ANSWER: $\\boxed{60\\%}$", CORRECT),
        ("end", "Step 1: 3/5 = 0.6. \\[\\boxed{60\\%}\\]", CORRECT),
        ("begin", "\\boxed{60%} of the base", CORRECT),
        ("begin", "\\boxed{600%} of the base", INCORRECT),
        ("any", "It rose \\boxed{60\\%} overall", CORRECT),
        ("end", "Step 1: 60%.\nANSWER: \\boxed{75%}", INCORRECT),
    ],
)
async def test_numeric_boxed_percentage_multi_target_recipe(
    location: Literal["begin", "end", "any"],
    completion: str,
    expected: str,
) -> None:
    scorer = match(numeric=True, location=location)
    result = await scorer(
        simple_task_state(model_output=completion), Target(["60", "60%"])
    )
    assert result is not None
    assert result.text == expected


@pytest.mark.anyio
async def test_uppercase_marker_bounds_scan_when_case_sensitive() -> None:
    scorer = match(numeric=True, ignore_case=False)
    result = await scorer(
        simple_task_state(model_output="Step: 18 apples.\nANSWER: unknown"),
        Target(["18"]),
    )
    assert result is not None
    assert result.text == INCORRECT
    assert result.answer == ""


@pytest.mark.parametrize(
    ("location", "completion", "target", "expected"),
    [
        ("begin", "\\boxed{126} because 9 * 2 = 18", "126", True),
        ("begin", "\\boxed{126} because 9 * 2 = 18", "9", False),
        ("any", "We found \\boxed{42} in step 2.", "42", True),
        ("any", "ANSWER:\\boxed{42} in step 2.", "42", True),
        ("exact", "\\boxed{42}", "42", False),
        ("exact", "42", "42", True),
        ("exact", "1,23,456", "1,23,456", True),
        ("exact", "1,23,456", "123456", True),
    ],
)
def test_numeric_boxed_other_locations(
    location: Literal["begin", "end", "any", "exact"],
    completion: str,
    target: str,
    expected: bool,
) -> None:
    assert _numeric_match(completion, target, location=location) is expected


def test_numeric_boxed_linear_time_on_deep_and_unclosed_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from inspect_ai.scorer import _common

    # Guard against quadratic backtracking or recursion on adversarial inputs.
    assert _numeric_match(r"\boxed{" * 5_000 + "42" + "}" * 5_000, "42")
    assert _numeric_match(r"\boxed{" * 10_000 + " 42", "42")
    assert _numeric_match("42 " + r"\boxed{}" * 20_000 + r" \boxed{42}", "42")
    assert _numeric_match("ANSWER: 42." + " " * 100_000 + "done", "42")
    assert _numeric_match(
        "ANSWER: 18.\n" + "The answer is reasonable.\n" * 10_000, "18"
    )
    assert _numeric_match(
        "18. " + "The final answer is determined by substitution. " * 10_000, "18"
    )
    assert _numeric_match(
        "".join(r"\boxed{step: " for _ in range(5_000)) + r"\boxed{42}" + "}" * 5_000,
        "42",
    )
    assert not _numeric_match(
        "".join(r"\boxed{step + " for _ in range(5_000)) + r"\boxed{42}" + "}" * 5_000,
        "42",
    )
    assert not _numeric_match(
        "".join(r"\boxed{step + " for _ in range(5_000)) + "42" + "}" * 5_000,
        "42",
    )
    assert not _numeric_match(
        "".join(r"\textbf{18 then " for _ in range(3_000))
        + r"\boxed{unknown}"
        + "}" * 3_000,
        "18",
    )

    # Deterministic work-growth checks (input scaled 8x: n=250 -> n=2000).
    chars_seen = 0
    orig_normalize_inner = _common._normalize_box_inner_info
    orig_strip_emph = _common._strip_outer_emphasis
    orig_clause = _common._clause_has_value_or_abstention
    orig_parse = _common._parse_number

    def count_normalize_inner(inner: str) -> _common._ChildBoxInfo:
        nonlocal chars_seen
        chars_seen += len(inner)
        return orig_normalize_inner(inner)

    def count_strip_emph(s: str) -> str:
        nonlocal chars_seen
        chars_seen += len(s)
        return orig_strip_emph(s)

    def count_clause(clause: str) -> bool:
        nonlocal chars_seen
        chars_seen += len(clause)
        return orig_clause(clause)

    def count_parse(s: str, *, trim_punctuation: bool = True) -> float | None:
        nonlocal chars_seen
        chars_seen += len(s)
        return orig_parse(s, trim_punctuation=trim_punctuation)

    monkeypatch.setattr(_common, "_normalize_box_inner_info", count_normalize_inner)
    monkeypatch.setattr(_common, "_strip_outer_emphasis", count_strip_emph)
    monkeypatch.setattr(_common, "_clause_has_value_or_abstention", count_clause)
    monkeypatch.setattr(_common, "_parse_number", count_parse)

    work_cases = [
        (
            "verification_lines",
            lambda n: ("ANSWER: 18.\n" + "The answer is reasonable.\n" * n, "18", True),
        ),
        (
            "nested_labeled_boxes",
            lambda n: (
                "".join(r"\boxed{step: " for _ in range(n)) + r"\boxed{42}" + "}" * n,
                "42",
                True,
            ),
        ),
        (
            "nested_arithmetic_boxes",
            lambda n: (
                "".join(r"\boxed{step + " for _ in range(n)) + r"\boxed{42}" + "}" * n,
                "42",
                False,
            ),
        ),
        (
            "nested_styled_unknown",
            lambda n: (
                "".join(r"\textbf{18 then " for _ in range(n))
                + r"\boxed{unknown}"
                + "}" * n,
                "18",
                False,
            ),
        ),
        (
            "boxed_emphasis",
            lambda n: (r"\boxed{" + "*" * n + "42" + "*" * n + "}", "42", True),
        ),
    ]
    for label, builder in work_cases:
        chars_seen = 0
        v_small, t_small, expected = builder(250)
        assert _numeric_match(v_small, t_small) is expected, label
        small_chars = chars_seen

        chars_seen = 0
        v_large, t_large, expected = builder(2_000)
        assert _numeric_match(v_large, t_large) is expected, label
        large_chars = chars_seen

        assert large_chars <= 12 * max(small_chars, 1), (
            f"{label}: work grew from {small_chars} to {large_chars} chars for 8x input"
        )

    # Restore real helpers before relative timing checks on regex/scan paths.
    monkeypatch.undo()

    timing_cases = [
        ("unboxed_decimal", lambda n: ("0." + "1" * n, "0." + "1" * n, True)),
        (
            "boxed_decimal",
            lambda n: (r"\boxed{0." + "1" * n + "}", "0." + "1" * n, True),
        ),
        (
            "boxed_decimal_comma",
            lambda n: (r"\boxed{0." + "1" * n + " + (3,18)}", "318", False),
        ),
        (
            "boxed_emphasis_stars",
            lambda n: (r"\boxed{" + "*" * n + "42" + "*" * n + "}", "42", True),
        ),
        (
            "boxed_emphasis_spaced",
            lambda n: (r"\boxed{" + "* " * n + "42" + " *" * n + "}", "42", True),
        ),
    ]

    def measure_min(v: str, t: str, expected: bool) -> float:
        assert _numeric_match(v, t) is expected
        best = float("inf")
        for _ in range(5):
            t0 = time.perf_counter()
            assert _numeric_match(v, t) is expected
            best = min(best, time.perf_counter() - t0)
        return best

    for label, builder in timing_cases:
        small_time = measure_min(*builder(2_000))
        large_time = measure_min(*builder(16_000))
        assert large_time <= 20 * max(small_time, 0.0005), (
            f"{label}: time grew from {small_time * 1000:.2f}ms to "
            f"{large_time * 1000:.2f}ms for 8x input"
        )
