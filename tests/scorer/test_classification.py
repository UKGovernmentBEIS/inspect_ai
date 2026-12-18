import pytest
from test_helpers.utils import simple_task_state

from inspect_ai.scorer import Target
from inspect_ai.scorer._classification import (
    _tokenize,
    exact,
    f1,
    max_exact_score,
    max_f1_score,
)
from inspect_ai.scorer._metric import CORRECT, INCORRECT


@pytest.mark.anyio
async def test_exact_match():
    scorer = exact()
    state = simple_task_state(model_output="foo")
    result = await scorer(state, Target(["foo"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_exact_match_max():
    scorer = exact()
    state = simple_task_state(model_output="foo")
    result = await scorer(state, Target(["foobar", "boofar", "foo"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_exact_nonmatch():
    scorer = exact()
    state = simple_task_state(model_output="foo1")
    result = await scorer(state, Target(["foo"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_f1_basic_match():
    scorer = f1()
    state = simple_task_state(model_output="foo")
    result = await scorer(state, Target(["foo"]))

    assert result.text == "1.0"


@pytest.mark.anyio
async def test_f1_basic_nonmatch():
    scorer = f1()
    state = simple_task_state(model_output="foo1")
    result = await scorer(state, Target(["foo"]))

    assert result.text == "0.0"


@pytest.mark.anyio
async def test_f1_good_match():
    scorer = f1()
    state = simple_task_state(model_output="Paris")
    result = await scorer(state, Target(["Paris, Texas", "Paris"]))

    assert result.text == "1.0"


@pytest.mark.anyio
async def test_f1_partial_match():
    scorer = f1()
    state = simple_task_state(model_output="Paris")
    result = await scorer(state, Target(["Paris, Texas"]))

    assert result.text == "0.67"


@pytest.mark.anyio
async def test_stop_words():
    scorer = f1(stop_words=["Paris"])
    state = simple_task_state(model_output="Paris")
    result = await scorer(state, Target(["Paris, Texas"]))

    assert result.text == "0.0"


@pytest.mark.anyio
async def test_stop_words2():
    scorer = f1(stop_words=["Texas"])
    state = simple_task_state(model_output="Paris")
    result = await scorer(state, Target(["Paris, Texas"]))

    assert result.text == "1.0"


@pytest.mark.parametrize("separator", ["\n", "\t", "\r\n", " "])
def test_stop_words_removed_after_any_whitespace(separator: str):
    # A stop word is removed whatever whitespace separates it from the
    # surrounding words, so the same answer scores the same however it is
    # laid out (#5935).
    answer = f"Paris{separator}Texas"
    assert max_f1_score(answer, ["Paris"], stop_words=["texas"]) == 1.0
    # With the stop word kept, "Texas" would count against precision (0.5).
    assert max_f1_score(answer, ["Paris Dallas"], stop_words=["texas"]) == 0.67


@pytest.mark.anyio
async def test_stop_words_multiline_answer():
    scorer = f1(stop_words=["Texas"])
    state = simple_task_state(model_output="Paris\nTexas")
    result = await scorer(state, Target(["Paris"]))

    assert result.text == "1.0"


def test_tokenize_hyphen_and_number_handling_unchanged():
    # Hyphens still split tokens and numbers are still normalized per token.
    assert max_f1_score("well-known", ["well known"]) == 1.0
    assert max_f1_score("3-5", ["3 5"]) == 1.0
    assert max_f1_score("3-5", ["3.0 5.0"]) == 1.0
    assert max_f1_score("Paris-Texas", ["Paris"], stop_words=["Texas"]) == 1.0


def test_exact_whitespace_variants_normalize_alike():
    # exact() shares the tokenizer. Words separated by a newline or tab are
    # now normalized one at a time, so numbers next to them are parsed as
    # numbers instead of losing their punctuation ("3.0\n5" used to become
    # "30 5").
    assert max_exact_score("Paris\nTexas", ["Paris Texas"]) == 1.0
    assert max_exact_score("3.0\n5", ["3.0 5"]) == 1.0
    assert max_exact_score("(3.14)\t7", ["3.14 7"]) == 1.0


def test_max_score_target_leading_whitespace():
    # Targets with leading whitespace must not be silently skipped — the
    # whole target string is checked, not just its first character.
    assert max_f1_score("hello", [" hello"]) == 1.0
    assert max_exact_score("hello", [" hello"]) == 1.0


def test_max_score_empty_target_no_index_error():
    # An empty target string should be skipped, not raise IndexError.
    assert max_f1_score("hello", [""]) == 0.0
    assert max_exact_score("hello", [""]) == 0.0
    assert max_f1_score("hello", ["", "hello"]) == 1.0


def test_max_score_blank_after_normalization_target():
    # Targets made only of articles or punctuation normalize to the empty
    # string: an answer with no content at all must not score as a perfect
    # match against them.
    for target in ["a", "an", "the", "-"]:
        assert max_exact_score("", [target]) == 0.0
        assert max_f1_score("", [target]) == 0.0
        assert max_exact_score("   ", [target]) == 0.0
        assert max_f1_score("\n\t ", [target]) == 0.0
        # A blank-normalizing target alongside a real one does not
        # affect the real target's score.
        assert max_exact_score("hello", [target, "hello"]) == 1.0
        assert max_f1_score("hello", [target, "hello"]) == 1.0
    # The controls named on the issue, verbatim.
    assert max_exact_score("", ["a", "blue"]) == 0.0
    assert max_f1_score("", ["a", "blue"]) == 0.0
    assert max_f1_score("blue", ["a", "blue"]) == 1.0


def test_max_score_article_only_answer_matches_same_target():
    # A target that is only an article still names an answer (the letter "A"
    # of a multiple-choice key, a grade, a blood type). An answer that is
    # only articles too is compared with it with the articles kept.
    assert max_exact_score("A", ["A"]) == 1.0
    assert max_f1_score("A", ["A"]) == 1.0
    assert max_exact_score("a.", ["A"]) == 1.0
    assert max_exact_score("A", ["(A)"]) == 1.0
    assert max_f1_score("(A)", ["A"]) == 1.0
    assert max_exact_score("The", ["the"]) == 1.0
    assert max_f1_score("An", ["an"]) == 1.0
    assert max_exact_score("A", ["B", "A"]) == 1.0
    assert max_f1_score("A", ["B", "A"]) == 1.0
    # An article configured as a stop word is still dropped from both sides.
    assert max_f1_score("the A", ["A"], stop_words=["the"]) == 1.0


def test_max_score_article_only_target_needs_that_answer():
    # No answer, or another answer, still scores 0 against such a target.
    for answer in ["", "   ", "-", "B", "the", "an", "A cat"]:
        assert max_exact_score(answer, ["A"]) == 0.0
    for answer in ["", "\n\t ", "-", "B", "the", "an"]:
        assert max_f1_score(answer, ["A"]) == 0.0
    # Exact match still compares order and count.
    assert max_exact_score("a the", ["The A"]) == 0.0
    assert max_exact_score("A A", ["A"]) == 0.0
    # An answer with other words gets no credit for containing the article.
    assert max_f1_score("A cat", ["A"]) == 0.0
    assert max_f1_score("It is a dog", ["A"]) == 0.0
    assert max_f1_score("a red car", ["a", "blue"]) == 0.0
    # A target emptied by configured stop words is still skipped.
    assert max_f1_score("A", ["A"], stop_words=["a"]) == 0.0
    assert max_f1_score("apple", ["apple"], stop_words=["an apple"]) == 0.0
    assert max_f1_score("the", ["The Paris"], stop_words=["paris"]) == 0.0
    assert max_f1_score("a", ["A cat"], stop_words=["cat"]) == 0.0
    # Known limit: an extra article counts here, unlike "The B" against "B".
    assert max_exact_score("The A", ["A"]) == 0.0
    assert max_f1_score("The A", ["A"]) == 0.67


def test_max_f1_score_stop_words_only_target():
    # A target whose every word is a configured stop word has no scorable
    # content left after stop-word removal and is skipped like an empty
    # target, even though it is non-empty before normalization.
    assert max_f1_score("", ["Paris"], stop_words=["PARIS"]) == 0.0
    # Targets with remaining content still score as before.
    assert max_f1_score("", ["Paris", "Berlin"], stop_words=["PARIS"]) == 0.0
    assert max_f1_score("Berlin", ["Paris", "Berlin"], stop_words=["PARIS"]) == 1.0


@pytest.mark.anyio
async def test_exact_blank_normalized_target_scores_incorrect():
    scorer = exact()
    state = simple_task_state(model_output="")
    result = await scorer(state, Target(["a"]))

    assert result.text == INCORRECT


@pytest.mark.anyio
async def test_f1_blank_normalized_target_scores_zero():
    scorer = f1()
    state = simple_task_state(model_output="")
    result = await scorer(state, Target(["the"]))

    assert result.text == "0.0"


@pytest.mark.anyio
async def test_exact_letter_a_target_scores_correct():
    scorer = exact()
    state = simple_task_state(model_output="A")
    result = await scorer(state, Target(["A"]))

    assert result.text == CORRECT


@pytest.mark.anyio
async def test_f1_letter_a_target_scores_one():
    scorer = f1()
    state = simple_task_state(model_output="A")
    result = await scorer(state, Target(["A"]))

    assert result.text == "1.0"


def test_f1_duplicate_tokens_pay_precision_cost():
    # SQuAD F1 is count-sensitive: repeating a target word must not score 1.0.
    assert max_f1_score("hello hello", ["hello"]) == 0.67
    assert max_f1_score("Paris Paris Paris Paris Paris", ["Paris"]) == 0.33
    assert max_f1_score("the answer is 42 42", ["the answer is 42"]) == 0.86


def test_f1_multiset_overlap_counts_multiplicity_on_both_sides():
    assert max_f1_score("cat cat dog", ["cat dog dog"]) == 0.67
    # Order-insensitivity is deliberate and stays: same counts, any order.
    assert max_f1_score("dog cat", ["cat dog"]) == 1.0
    assert max_f1_score("dog dog cat", ["cat dog dog"]) == 1.0


@pytest.mark.anyio
async def test_f1_decimal_number_with_punctuation():
    scorer = f1()
    state1 = simple_task_state(model_output="(3.14)")
    result1 = await scorer(state1, Target(["3.14"]))
    assert result1.text == "1.0"

    state2 = simple_task_state(model_output="The answer is 3.14.")
    result2 = await scorer(state2, Target(["3.14"]))
    assert result2.text == "0.5"


@pytest.mark.anyio
async def test_exact_decimal_number_with_punctuation():
    scorer = exact()
    state = simple_task_state(model_output="(3.14)")
    result = await scorer(state, Target(["3.14"]))

    assert result.text == CORRECT


def test_remove_punc_preserves_existing_normalization():
    # Boundary stripping applies only when it rescues a number — all other
    # tokens keep the remove-all-punctuation semantics.
    assert max_exact_score("3,000", ["3000"]) == 1.0
    assert max_exact_score("$1,000.", ["1000"]) == 1.0
    assert max_exact_score("don't", ["dont"]) == 1.0
    assert max_exact_score("U.S.", ["US"]) == 1.0


def test_max_exact_score_word_order_and_duplicates():
    # max_exact_score must preserve word order and count (not compare word sets)
    assert max_exact_score("world hello", ["hello world"]) == 0.0
    assert max_exact_score("hello hello", ["hello"]) == 0.0


@pytest.mark.anyio
async def test_exact_and_f1_keep_the_sign_of_a_negative_answer():
    exact_result = await exact()(simple_task_state(model_output="-5"), Target(["5"]))
    assert exact_result.text == INCORRECT
    f1_result = await f1()(simple_task_state(model_output="-5"), Target(["5"]))
    assert f1_result.text == "0.0"


def test_negative_numbers_keep_their_sign():
    assert max_exact_score("-5", ["5"]) == 0.0
    assert max_exact_score("-5", ["-5"]) == 1.0
    assert max_exact_score("-3.5", ["3.5"]) == 0.0
    assert max_exact_score("The answer is -40", ["The answer is 40"]) == 0.0
    assert max_exact_score("The answer is -40", ["the answer is -40"]) == 1.0
    # boundary punctuation is still stripped, but not the sign
    assert max_exact_score("(-40)", ["40"]) == 0.0
    assert max_exact_score("(-40)", ["-40"]) == 1.0
    assert max_exact_score("-40,", ["-40"]) == 1.0
    assert max_f1_score("-5", ["5"]) == 0.0
    assert max_f1_score("x is -5", ["x is 5"]) == 0.67
    assert max_f1_score("x is -5", ["x is -5"]) == 1.0


def test_hyphens_as_punctuation_and_in_ranges_score_as_before():
    assert max_exact_score("well-known", ["well known"]) == 1.0
    assert max_exact_score("e-mail", ["e mail"]) == 1.0
    assert max_exact_score("x-5", ["x 5"]) == 1.0
    assert max_exact_score("x - 5", ["x 5"]) == 1.0
    assert max_exact_score("3-5", ["3 5"]) == 1.0
    assert max_exact_score("pages 3-5", ["pages 3 5"]) == 1.0
    assert max_exact_score("5%-10%", ["5 10"]) == 1.0
    assert max_exact_score("2024-05-01", ["2024 05 01"]) == 1.0
    assert max_f1_score("3-5 apples", ["3 5 apples"]) == 1.0
    assert max_f1_score("f(-1)", ["f 1"]) == 1.0
    assert max_f1_score("\\frac{-1}{2}", ["frac 12"]) == 1.0


@pytest.mark.anyio
async def test_exact_and_f1_split_a_minus_after_a_word_and_nested_brackets():
    exact_result = await exact()(
        simple_task_state(model_output="f([-1])"), Target(["f1"])
    )
    assert exact_result.text == INCORRECT
    f1_result = await f1()(simple_task_state(model_output="f([-1])"), Target(["f1"]))
    assert f1_result.text == "0.0"


def test_minus_after_a_word_and_nested_brackets_splits_as_before():
    assert max_exact_score("f([-1])", ["f1"]) == 0.0
    assert max_exact_score("f((-1))", ["f1"]) == 0.0
    assert max_exact_score("\\frac{{-1}}{2}", ["frac12"]) == 0.0
    assert max_f1_score("f([-1])", ["f1"]) == 0.0
    assert max_f1_score("f([-1])", ["f 1"]) == 1.0
    assert max_f1_score("f((-1))", ["f 1"]) == 1.0
    assert max_f1_score("\\frac{{-1}}{2}", ["frac 12"]) == 1.0
    # a minus behind a run of brackets that opens the token is still a sign
    assert max_exact_score("((-40))", ["-40"]) == 1.0
    assert max_exact_score("((-40))", ["40"]) == 0.0
    assert max_exact_score("x is ([-40])", ["x is -40"]) == 1.0


@pytest.mark.parametrize(
    "answer,target",
    [
        ("1e-5", "0.00001"),
        ("1e-05", "0.00001"),
        ("1.5e-3", "0.0015"),
        ("1.5E-3", "0.0015"),
        ("1.6e-19", "0.00000000000000000016"),
        ("6.626e-34", "6.626E-34"),
        ("1e+3", "1000"),
        ("-1.5e-3", "-0.0015"),
        ("(1e-5)", "0.00001"),
        ("1e-5.", "0.00001"),
    ],
)
def test_negative_exponent_matches_its_decimal_form(answer: str, target: str):
    assert max_exact_score(answer, [target]) == 1.0
    assert max_f1_score(answer, [target]) == 1.0
    assert max_exact_score(f"x is {answer}", [f"x is {target}"]) == 1.0


@pytest.mark.parametrize(
    "answer,target",
    [
        # the mantissa keeps its decimal point, so these differ by 10x to 1000x
        ("1.5e-3", "15e-3"),
        ("1.6e-19", "16e-19"),
        ("6.626e-34", "6626e-34"),
        ("1e-5", "1e-4"),
        ("-1.5e-3", "1.5e-3"),
    ],
)
def test_negative_exponent_does_not_match_a_different_number(answer: str, target: str):
    assert max_exact_score(answer, [target]) == 0.0
    assert max_f1_score(answer, [target]) == 0.0


def test_hyphen_between_numbers_in_scientific_notation_still_separates_them():
    assert max_exact_score("1e-3-2e-3", ["0.001-0.002"]) == 1.0
    assert max_f1_score("1e-3-2e-3", ["0.001-0.002"]) == 1.0
    # only the second endpoint differs: no exact match, half the tokens agree
    assert max_exact_score("1e-3-2e-3", ["0.001-0.0002"]) == 0.0
    assert max_f1_score("1e-3-2e-3", ["0.001-0.0002"]) == 0.5
    assert max_exact_score("x-1e-3", ["x 0.001"]) == 1.0


@pytest.mark.anyio
async def test_exact_and_f1_accept_a_negative_exponent_for_its_decimal_form():
    state = simple_task_state(model_output="1.5e-3")
    assert (await exact()(state, Target(["0.0015"]))).text == CORRECT
    assert (await f1()(state, Target(["0.0015"]))).text == "1.0"
    assert (await exact()(state, Target(["15e-3"]))).text == INCORRECT
    assert (await f1()(state, Target(["15e-3"]))).text == "0.0"


@pytest.mark.parametrize(
    "answer,target",
    [
        # a unit or decimal glued to the exponent: not a number, so the hyphen
        # separates as before and a negative exponent never equals a positive one
        ("5e-3m", "5e3m"),
        ("1.5e-3kg", "1.5e3kg"),
        ("1e-6s", "1e6s"),
        ("1e-3.5", "1e35"),
    ],
)
def test_exponent_followed_by_a_unit_does_not_become_a_positive_exponent(
    answer: str, target: str
):
    assert max_exact_score(answer, [target]) == 0.0
    assert max_f1_score(answer, [target]) == 0.0
    assert max_exact_score("5e-3m", ["5e 3m"]) == 1.0


def test_long_digit_run_before_a_hyphen_tokenizes_in_linear_time():
    # a quadratic mantissa pattern took seconds on a model-sized digit run
    assert _tokenize("1" * 50_000 + "-5") == ["1" * 50_000, "5"]


def test_hyphen_after_an_e_that_is_not_an_exponent_still_splits():
    assert max_exact_score("5e-mail", ["5e mail"]) == 1.0
    assert max_exact_score("e-5", ["e 5"]) == 1.0
    assert max_exact_score("type2e-3", ["type2e 3"]) == 1.0
    assert max_exact_score("3-5", ["3 5"]) == 1.0
