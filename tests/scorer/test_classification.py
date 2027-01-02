import sys
import unicodedata

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai.scorer import Target
from inspect_ai.scorer._classification import exact, f1, max_exact_score, max_f1_score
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
    "answer, target",
    [
        ("O’Neill", "O'Neill"),  # curly apostrophe
        ("O'Neill", "O’Neill"),  # the target has it
        ("“Hamlet”", "Hamlet"),  # curly quotes
        ("1914–1918", "1914-1918"),  # en dash
        ("Jean‐Paul Sartre", "Jean-Paul Sartre"),  # Unicode hyphen
        ("well—known", "well known"),  # em dash
        ("a well—known poet", "a well known poet"),  # em dash as a word boundary
        ("«Война и мир»", "Война и мир"),  # guillemets
        ("„Война и мир“", "Война и мир"),  # low-high quotes
    ],
)
def test_unicode_punctuation_normalizes_like_ascii(answer: str, target: str) -> None:
    assert max_exact_score(answer, [target]) == 1.0
    assert max_f1_score(answer, [target]) == 1.0


def test_unicode_letters_are_not_punctuation() -> None:
    assert max_exact_score("été", ["ete"]) == 0.0
    assert max_exact_score("été", ["ÉTÉ"]) == 1.0


def test_cjk_punctuation_is_removed_like_ascii() -> None:
    # Pins the cross-script decision: an ideographic comma is removed, as an ASCII comma already is.
    assert max_exact_score("北京、上海", ["北京上海"]) == 1.0
    assert max_exact_score("北京,上海", ["北京上海"]) == 1.0
    # a modifier letter apostrophe is a letter (category Lm), so it is kept
    assert max_exact_score("Oʼneill", ["O'Neill"]) == 0.0


@pytest.mark.parametrize("quoted", ["“3.14”", "«3.14»", "‘3.14’"])
def test_unicode_quotes_around_a_number_keep_its_value(quoted: str) -> None:
    for score in (max_exact_score, max_f1_score):
        assert score(quoted, ["3.14"]) == 1.0
        assert score("3.14", [quoted]) == 1.0
        assert score(quoted, ["314"]) == 0.0
        assert score("314", [quoted]) == 0.0


@pytest.mark.parametrize(
    "quoted",
    ['"-3.14"', "'-3.14'", "“-3.14”", "„-3.14“", "«-3.14»", "»-3.14«", "”-3.14”"],
)
def test_quotes_around_a_negative_number_keep_its_sign(quoted: str) -> None:
    for score in (max_exact_score, max_f1_score):
        assert score(quoted, ["-3.14"]) == 1.0
        assert score(quoted, ["3.14"]) == 0.0


@pytest.mark.parametrize(
    "minus", ["\u2010", "\u2011", "\u2012", "\u2013", "\u2212", "\ufe63", "\uff0d"]
)
def test_a_dash_written_as_a_minus_keeps_the_sign(minus: str) -> None:
    for score in (max_exact_score, max_f1_score):
        assert score(f"{minus}5", ["-5"]) == 1.0
        assert score(f"{minus}5", ["5"]) == 0.0
        assert score("5", [f"{minus}5"]) == 0.0


@pytest.mark.parametrize("dash", ["\u2013", "\u2014", "\ufe63", "\uff0d"])
def test_any_dash_between_numbers_separates_them(dash: str) -> None:
    assert max_exact_score(f"10{dash}20", ["10 20"]) == 1.0
    assert max_exact_score(f"10{dash}20", ["1020"]) == 0.0


@pytest.mark.parametrize("quoted", ["“.5”", "(.5)", "“-.5”"])
def test_a_leading_decimal_point_inside_quotes_is_kept(quoted: str) -> None:
    value = "-0.5" if "-" in quoted else "0.5"
    for score in (max_exact_score, max_f1_score):
        assert score(quoted, [value]) == 1.0
        assert score(quoted, ["5"]) == 0.0


@pytest.mark.parametrize("number", ["３．１４", "٣٫١٤", "3﹒14", "“３．１４”"])
def test_unicode_decimal_points_keep_the_value(number: str) -> None:
    for score in (max_exact_score, max_f1_score):
        assert score(number, ["3.14"]) == 1.0
        assert score("3.14", [number]) == 1.0
        assert score(number, ["314"]) == 0.0
        assert score("314", [number]) == 0.0


def test_a_leading_unicode_decimal_point_is_kept() -> None:
    for score in (max_exact_score, max_f1_score):
        assert score("．5", ["0.5"]) == 1.0
        assert score("．5", ["5"]) == 0.0


def test_no_unicode_punctuation_joins_two_numbers() -> None:
    marks = [
        chr(code)
        for code in range(128, sys.maxunicode + 1)
        if unicodedata.category(chr(code)).startswith("P")
    ]
    for score in (max_exact_score, max_f1_score):
        assert [m for m in marks if score(f"3{m}14", ["314"]) > 0] == []
        assert [m for m in marks if score("314", [f"3{m}14"]) > 0] == []


@pytest.mark.parametrize("sign", ["‰", "‱", "؉", "؊"])
def test_per_mille_signs_are_not_dropped(sign: str) -> None:
    for score in (max_exact_score, max_f1_score):
        assert score(f"5{sign}", ["5"]) == 0.0
        assert score("5", [f"5{sign}"]) == 0.0
