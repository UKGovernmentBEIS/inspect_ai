import base64
import re
import time
import tracemalloc
from array import array
from typing import TYPE_CHECKING, Any, Callable, Iterator, TypeVar

import pytest

from inspect_ai.model import _reasoning
from inspect_ai.model._reasoning import (
    ReasoningCapsule,
    parse_content_with_reasoning,
    split_content_with_reasoning,
)

T = TypeVar("T")


def test_reasoning_parse_basic():
    content, reasoning = parse_content_with_reasoning(
        "<think>Simple reasoning</think>Normal text"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Simple reasoning"
    assert content == "Normal text"
    assert reasoning.signature is None
    assert reasoning.redacted is False


def test_reasoning_parse_with_leading_whitespace():
    content, reasoning = parse_content_with_reasoning(
        "   \n  <think>Indented reasoning</think>Text"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Indented reasoning"
    assert content == "Text"
    assert reasoning.signature is None
    assert reasoning.redacted is False


def test_reasoning_parse_with_trailing_whitespace():
    content, reasoning = parse_content_with_reasoning(
        "<think>Reasoning</think>   \n  Text   \n"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Reasoning"
    assert content == "Text"
    assert reasoning.signature is None
    assert reasoning.redacted is False


def test_reasoning_parse_with_newlines_in_reasoning():
    content, reasoning = parse_content_with_reasoning(
        "<think>Multi\nline\nreasoning</think>Text"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Multi\nline\nreasoning"
    assert content == "Text"
    assert reasoning.signature is None
    assert reasoning.redacted is False


def test_reasoning_parse_empty():
    content, reasoning = parse_content_with_reasoning("<think></think>Text")
    assert reasoning is not None
    assert reasoning.reasoning == ""
    assert content == "Text"
    assert reasoning.signature is None
    assert reasoning.redacted is False


def test_reasoning_parse_empty_content():
    content, reasoning = parse_content_with_reasoning("<think>Just reasoning</think>")
    assert reasoning is not None
    assert reasoning.reasoning == "Just reasoning"
    assert content == ""
    assert reasoning.signature is None
    assert reasoning.redacted is False


def test_reasoning_parse_whitespace_everywhere():
    content, reasoning = parse_content_with_reasoning("""
        <think>
            Messy
            reasoning
        </think>
            Messy
            text
    """)
    assert reasoning is not None
    assert reasoning.reasoning == "Messy\n            reasoning"
    assert content == "Messy\n            text"
    assert reasoning.signature is None
    assert reasoning.redacted is False


def test_reasoning_parse_no_think_tag():
    content, reasoning = parse_content_with_reasoning("No think tag here")
    assert reasoning is None


def test_reasoning_parse_unclosed_tag():
    content, reasoning = parse_content_with_reasoning("<think>Unclosed reasoning")
    assert reasoning is None


def test_reasoning_parse_nested_blocks():
    content, reasoning = parse_content_with_reasoning(
        "<think>Outer <think>inner</think> continues</think>Visible text"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Outer <think>inner</think> continues"
    assert content == "Visible text"


def test_reasoning_parse_nested_blocks_with_extra_close_tag():
    content, reasoning = parse_content_with_reasoning(
        "<think>Outer <think>inner</think> continues</think></think>Visible text"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Outer <think>inner</think> continues"
    assert content == "</think>Visible text"


def test_reasoning_parse_malformed_nested_block_falls_back():
    content, reasoning = parse_content_with_reasoning(
        "<think>Outer <think> inner text </think>Visible text"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Outer <think> inner text"
    assert content == "Visible text"


def test_reasoning_parse_unclosed_nested_block_falls_back():
    content, reasoning = parse_content_with_reasoning(
        "<think>Outer <think>inner</think> continues<think> inner </think>Visible text"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Outer <think>inner"
    assert content == "continues<think> inner </think>Visible text"


# New tests for signature attribute
def test_reasoning_parse_with_signature():
    content, reasoning = parse_content_with_reasoning(
        '<think signature="45ef5ab">Reasoning with signature</think>Content'
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Reasoning with signature"
    assert content == "Content"
    assert reasoning.signature == "45ef5ab"
    assert reasoning.redacted is False


# New tests for redacted attribute
def test_reasoning_parse_with_redacted():
    content, reasoning = parse_content_with_reasoning(
        '<think redacted="true">Redacted reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Redacted reasoning"
    assert content == "Content"
    assert reasoning.signature is None
    assert reasoning.redacted is True


# New tests for both attributes
def test_reasoning_parse_with_signature_and_redacted():
    content, reasoning = parse_content_with_reasoning(
        '<think signature="45ef5ab" redacted="true">Both attributes</think>Content'
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Both attributes"
    assert content == "Content"
    assert reasoning.signature == "45ef5ab"
    assert reasoning.redacted is True


# Test with whitespace in attributes
def test_reasoning_parse_with_whitespace_in_attributes():
    content, reasoning = parse_content_with_reasoning(
        '<think  signature="45ef5ab"  redacted="true" >Whitespace in attributes</think>Content'
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Whitespace in attributes"
    assert content == "Content"
    assert reasoning.signature == "45ef5ab"
    assert reasoning.redacted is True


# Test with attributes and multiline content
def test_reasoning_parse_with_attributes_and_multiline():
    content, reasoning = parse_content_with_reasoning("""
        <think signature="45ef5ab" redacted="true">
            Complex
            reasoning
        </think>
            Content
            here
    """)
    assert reasoning is not None
    assert reasoning.reasoning == "Complex\n            reasoning"
    assert content == "Content\n            here"
    assert reasoning.signature == "45ef5ab"
    assert reasoning.redacted is True


# Tests for summary field
def test_reasoning_parse_with_summary():
    content, reasoning = parse_content_with_reasoning(
        "<think><summary>This is a summary</summary>Reasoning content</think>Content"
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Reasoning content"
    assert reasoning.summary == "This is a summary"
    assert content == "Content"


def test_reasoning_parse_with_all_attributes_and_summary():
    content, reasoning = parse_content_with_reasoning(
        '<think signature="abc" redacted="true"><summary>Summary text</summary>Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.signature == "abc"
    assert reasoning.redacted is True
    assert reasoning.summary == "Summary text"
    assert reasoning.reasoning == "Reasoning"


def test_reasoning_parse_attributes_any_order():
    content, reasoning = parse_content_with_reasoning(
        '<think redacted="true" signature="sig">Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.signature == "sig"
    assert reasoning.redacted is True


def test_reasoning_parse_multiline_summary():
    content, reasoning = parse_content_with_reasoning(
        "<think><summary>Line 1\nLine 2\nLine 3</summary>Reasoning</think>Content"
    )
    assert reasoning is not None
    assert reasoning.summary == "Line 1\nLine 2\nLine 3"
    assert reasoning.reasoning == "Reasoning"


def test_reasoning_round_trip():
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    original = ContentReasoning(
        reasoning="Test reasoning",
        signature="sig123",
        redacted=True,
        summary="A summary\nwith multiple lines",
    )

    serialized = reasoning_to_think_tag(original)
    _, parsed = parse_content_with_reasoning(serialized)

    assert parsed is not None
    assert parsed.reasoning == original.reasoning
    assert parsed.signature == original.signature
    assert parsed.redacted == original.redacted
    assert parsed.summary == original.summary


def test_reasoning_round_trip_no_summary():
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    original = ContentReasoning(
        reasoning="Test reasoning",
        signature="sig123",
        redacted=False,
    )

    serialized = reasoning_to_think_tag(original)
    _, parsed = parse_content_with_reasoning(serialized)

    assert parsed is not None
    assert parsed.reasoning == original.reasoning
    assert parsed.signature == original.signature
    assert parsed.redacted == original.redacted
    assert parsed.summary is None


def test_reasoning_round_trip_signature_with_quotes():
    # OpenRouter encodes its reasoning_details payload as a JSON-bearing
    # signature, which contains double quotes that must survive the
    # think-tag attribute round-trip.
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    original = ContentReasoning(
        reasoning="Test reasoning",
        signature='reasoning-details://[{"type": "reasoning.text", "text": "hi"}]',
    )

    serialized = reasoning_to_think_tag(original)
    _, parsed = parse_content_with_reasoning(serialized)

    assert parsed is not None
    assert parsed.signature == original.signature
    assert parsed.reasoning == original.reasoning


def test_reasoning_round_trip_signature_with_angle_brackets_and_amp():
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    original = ContentReasoning(
        reasoning="Test reasoning",
        signature='a<b>c & d "e"',
    )

    serialized = reasoning_to_think_tag(original)
    _, parsed = parse_content_with_reasoning(serialized)

    assert parsed is not None
    assert parsed.signature == original.signature
    assert parsed.reasoning == original.reasoning


# Tests for internal field (values are base64-encoded JSON)
def test_reasoning_parse_with_internal_simple():
    # base64("123") = "MTIz"
    content, reasoning = parse_content_with_reasoning(
        '<think internal="MTIz">Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.reasoning == "Reasoning"
    assert reasoning.internal == 123
    assert content == "Content"


def test_reasoning_parse_with_internal_string():
    # base64('"hello"') = "ImhlbGxvIg=="
    content, reasoning = parse_content_with_reasoning(
        '<think internal="ImhlbGxvIg==">Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.internal == "hello"


def test_reasoning_parse_with_internal_object():
    # base64('{"key": "value", "num": 42}') = "eyJrZXkiOiAidmFsdWUiLCAibnVtIjogNDJ9"
    content, reasoning = parse_content_with_reasoning(
        '<think internal="eyJrZXkiOiAidmFsdWUiLCAibnVtIjogNDJ9">Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.internal == {"key": "value", "num": 42}


def test_reasoning_parse_with_internal_array():
    # base64('[1, 2, "three"]') = "WzEsIDIsICJ0aHJlZSJd"
    content, reasoning = parse_content_with_reasoning(
        '<think internal="WzEsIDIsICJ0aHJlZSJd">Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.internal == [1, 2, "three"]


def test_reasoning_parse_with_internal_null():
    # base64("null") = "bnVsbA=="
    content, reasoning = parse_content_with_reasoning(
        '<think internal="bnVsbA==">Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.internal is None


def test_reasoning_parse_with_internal_boolean():
    # base64("true") = "dHJ1ZQ=="
    content, reasoning = parse_content_with_reasoning(
        '<think internal="dHJ1ZQ==">Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.internal is True


def test_reasoning_parse_with_all_attributes_and_internal():
    # base64('{"data": 123}') = "eyJkYXRhIjogMTIzfQ=="
    content, reasoning = parse_content_with_reasoning(
        '<think signature="sig" redacted="true" internal="eyJkYXRhIjogMTIzfQ=="><summary>Sum</summary>Reasoning</think>Content'
    )
    assert reasoning is not None
    assert reasoning.signature == "sig"
    assert reasoning.redacted is True
    assert reasoning.summary == "Sum"
    assert reasoning.internal == {"data": 123}
    assert reasoning.reasoning == "Reasoning"
    assert content == "Content"


def test_reasoning_round_trip_with_internal_object():
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    original = ContentReasoning(
        reasoning="Test reasoning",
        signature="sig123",
        redacted=False,
        internal={"key": "value", "nested": {"a": 1}},
    )

    serialized = reasoning_to_think_tag(original)
    _, parsed = parse_content_with_reasoning(serialized)

    assert parsed is not None
    assert parsed.reasoning == original.reasoning
    assert parsed.signature == original.signature
    assert parsed.redacted == original.redacted
    assert parsed.internal == original.internal


def test_reasoning_round_trip_with_internal_array():
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    original = ContentReasoning(
        reasoning="Test reasoning",
        internal=[1, "two", {"three": 3}],
    )

    serialized = reasoning_to_think_tag(original)
    _, parsed = parse_content_with_reasoning(serialized)

    assert parsed is not None
    assert parsed.internal == original.internal


def test_reasoning_round_trip_with_internal_string_with_quotes():
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._reasoning import reasoning_to_think_tag

    original = ContentReasoning(
        reasoning="Test",
        internal='string with "quotes" and & ampersand',
    )

    serialized = reasoning_to_think_tag(original)
    _, parsed = parse_content_with_reasoning(serialized)

    assert parsed is not None
    assert parsed.internal == original.internal


@pytest.mark.parametrize(
    "internal",
    [
        "not valid json",
        base64.b64encode(b"not json").decode(),
        base64.b64encode(b"\xff\xfe").decode(),
        base64.b64encode(("[" * 250 + "]" * 250).encode()).decode(),
        base64.b64encode(("[" * 300 + "]" * 300).encode()).decode(),
    ],
)
def test_reasoning_parse_with_undecodable_internal_is_literal(internal: str) -> None:
    """A block whose `internal` can't become a content object's `internal` is text."""
    text = f'Quoted: <think internal="{internal}">Reasoning</think>Content'
    assert parse_content_with_reasoning(text) == (text, None)


def test_reasoning_split_skips_undecodable_block() -> None:
    literal = '<think internal="not valid json">quoted</think>'
    encoded = base64.b64encode(b'{"a": 1}').decode()
    segments = split_content_with_reasoning(
        f'{literal}\n<think internal="{encoded}">real</think>\nanswer'
    )
    assert segments == [
        literal,
        ReasoningCapsule(reasoning="real", internal={"a": 1}),
        "answer",
    ]


def test_reasoning_parse_redacted_collapses_wrapped_payload():
    encrypted = "abcDEF123+/=" * 50
    wrapped = "\n".join(encrypted[i : i + 17] for i in range(0, len(encrypted), 17))

    content, reasoning = parse_content_with_reasoning(
        f'<think signature="rs_123" redacted="true">\n{wrapped}\n</think>Content'
    )

    assert reasoning is not None
    assert reasoning.reasoning == encrypted
    assert reasoning.redacted is True
    assert content == "Content"


def test_split_content_with_reasoning_keeps_every_block_in_order():
    segments = split_content_with_reasoning(
        '<think>first</think>\nvisible\n<think redacted="true">second</think>\ntail'
    )
    assert segments == [
        ReasoningCapsule(reasoning="first"),
        "visible",
        ReasoningCapsule(reasoning="second", redacted=True),
        "tail",
    ]


def test_split_content_with_reasoning_without_think_tag():
    assert split_content_with_reasoning("plain text") == ["plain text"]
    assert split_content_with_reasoning("") == []


def test_split_content_with_reasoning_after_unbalanced_block():
    """A block after an unclosed opening is found once the opening falls back."""
    segments = split_content_with_reasoning(
        "<think>a <think>b</think>c<think>d</think>e"
    )
    assert segments == [
        ReasoningCapsule(reasoning="a <think>b"),
        "c",
        ReasoningCapsule(reasoning="d"),
        "e",
    ]


def test_split_content_with_reasoning_keeps_rejected_unbalanced_block_literal():
    """A rejected block found by the fallback stays literal; the next one is found."""
    segments = split_content_with_reasoning(
        '<think internal="!">a <think>b</think>c<think>d</think>e'
    )
    assert segments == [
        '<think internal="!">a <think>b</think>c',
        ReasoningCapsule(reasoning="d"),
        "e",
    ]


def test_reasoning_parse_without_closing_tag_skips_the_tag_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_reasoning, "_THINK_TAG", None)
    text = "<think>a <think"
    assert parse_content_with_reasoning(text) == (text, None)
    assert split_content_with_reasoning(text) == [text]


class _CountingPattern:
    def __init__(self, pattern: "re.Pattern[str]") -> None:
        self.pattern = pattern
        self.calls = 0

    def match(self, *args: Any) -> "re.Match[str] | None":
        self.calls += 1
        return self.pattern.match(*args)


def test_reasoning_parse_close_inside_opening_tag_stays_literal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The only closing tag ends the opening tag: one anchored attempt, no block."""
    first_close = _CountingPattern(_reasoning._THINK_BLOCK_FIRST_CLOSE)
    monkeypatch.setattr(_reasoning, "_THINK_BLOCK_FIRST_CLOSE", first_close)
    text = "a <think x <think y</think> b"
    assert parse_content_with_reasoning(text) == (text, None)
    assert first_close.calls == 1
    assert split_content_with_reasoning(text) == [text]
    assert first_close.calls == 2


def test_reasoning_parse_extracts_first_complete_summary():
    _, capsule = parse_content_with_reasoning(
        "<think>prose <summary>s1</summary> more <summary>s2</summary></think>"
    )
    assert capsule == ReasoningCapsule(
        reasoning="prose more <summary>s2</summary>", summary="s1"
    )


def test_reasoning_parse_keeps_unclosed_summary_literal():
    _, capsule = parse_content_with_reasoning("<think>x <summary>open</think>")
    assert capsule == ReasoningCapsule(reasoning="x <summary>open")


def test_reasoning_parse_summary_ends_at_first_closing_tag():
    _, capsule = parse_content_with_reasoning(
        "<think><summary>a <summary>b</summary> rest</think>"
    )
    assert capsule == ReasoningCapsule(reasoning="rest", summary="a <summary>b")


def test_reasoning_parse_stops_at_first_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the first block is matched and decoded."""
    matches = 0
    decodes = 0
    think_matches = _reasoning._think_matches
    parse_internal_attr = _reasoning._parse_internal_attr

    def counting_think_matches(content: str) -> Iterator["re.Match[str]"]:
        nonlocal matches
        for match in think_matches(content):
            matches += 1
            yield match

    def counting_parse_internal_attr(attrs_str: str) -> Any:
        nonlocal decodes
        decodes += 1
        return parse_internal_attr(attrs_str)

    monkeypatch.setattr(_reasoning, "_think_matches", counting_think_matches)
    monkeypatch.setattr(
        _reasoning, "_parse_internal_attr", counting_parse_internal_attr
    )
    _, capsule = parse_content_with_reasoning(
        "<think>a</think><think>b</think><think>c</think>"
    )
    assert capsule == ReasoningCapsule(reasoning="a")
    assert (matches, decodes) == (1, 1)


def test_split_content_with_reasoning_slices_linearly() -> None:
    """Splitting many blocks copies each character of the text a bounded number of times."""
    sliced = 0

    class CountingStr(str):
        def __getitem__(self, key: Any) -> "CountingStr":
            nonlocal sliced
            part = super().__getitem__(key)
            sliced += len(part)
            return CountingStr(part)

    text = "<think>a</think>b" * 1000
    segments = split_content_with_reasoning(CountingStr(text))
    assert len(segments) == 2000
    assert 0 < sliced <= 2 * len(text)


_DEPTH = 100_000


def _traced_peak(parse: Callable[[str], T], text: str) -> tuple[T, int]:
    tracemalloc.start()
    try:
        result = parse(text)
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    "text,limit,expected",
    [
        pytest.param(
            "<think><think>a</think>" + "<think>" * _DEPTH + "</think>" * (_DEPTH + 1),
            1.25,
            [
                ReasoningCapsule(
                    reasoning="<think>a</think>"
                    + "<think>" * _DEPTH
                    + "</think>" * _DEPTH
                )
            ],
            id="balanced-nesting",
        ),
        pytest.param(
            "<think><think>x</think>"
            + "<think>" * _DEPTH
            + "</think>tail<think>z</think>",
            # The scan records each opening after the first close (8 bytes each).
            1.5,
            [
                ReasoningCapsule(reasoning="<think>x"),
                ReasoningCapsule(reasoning="<think>" * (_DEPTH - 1)),
                "tail",
                ReasoningCapsule(reasoning="z"),
            ],
            id="unbalanced-openings-then-one-close",
        ),
        pytest.param(
            "<think><think>a</think>"
            + "<think>" * _DEPTH
            + "</think>" * _DEPTH
            + "<think>c <think>d</think>e<think>f</think>",
            1.25,
            [
                ReasoningCapsule(reasoning="<think>a"),
                ReasoningCapsule(
                    reasoning="<think>" * (_DEPTH - 1) + "</think>" * (_DEPTH - 1)
                ),
                ReasoningCapsule(reasoning="c <think>d"),
                "e",
                ReasoningCapsule(reasoning="f"),
            ],
            id="deep-scan-leaves-few-unbalanced",
        ),
        pytest.param(
            '<think internal="!">' + "<think>" * _DEPTH + "</think>" * (_DEPTH + 1),
            0.25,
            ['<think internal="!">' + "<think>" * _DEPTH + "</think>" * (_DEPTH + 1)],
            id="rejected-balanced-nesting",
        ),
        pytest.param(
            ('<think x="' + "a" * 7 * _DEPTH + '">a</think>') * 2,
            0.75,
            [ReasoningCapsule(reasoning="a"), ReasoningCapsule(reasoning="a")],
            id="adjacent-large-attributes",
        ),
    ],
)
def test_reasoning_parse_peak_memory(
    text: str, limit: float, expected: list[str | ReasoningCapsule]
) -> None:
    """Parsing holds little beyond the block bodies it returns (as a share of the text)."""
    first, parse_peak = _traced_peak(parse_content_with_reasoning, text)
    segments, split_peak = _traced_peak(split_content_with_reasoning, text)
    assert segments == expected
    assert first[1] == next(
        (s for s in expected if isinstance(s, ReasoningCapsule)), None
    )
    assert parse_peak < limit * len(text)
    assert split_peak < limit * len(text)


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    "head,unit,tail",
    [
        pytest.param("</think>", "<think>", "", id="openings-after-last-close"),
        pytest.param("<think x</think>", "<think>", "", id="close-inside-opening-tag"),
        pytest.param(
            "<think>", "<think><think><think>a</think>", "", id="unbalanced-nesting"
        ),
        pytest.param(
            "<think>",
            '<think internal="!"><think>x</think>',
            "",
            id="unbalanced-nesting-rejected-internal",
        ),
        pytest.param("<think>", "<summary>", "</think>", id="unclosed-summaries"),
    ],
)
def test_reasoning_parse_time_is_linear(head: str, unit: str, tail: str) -> None:
    """Adversarial marker text parses in linear time (it was quadratic).

    Every row ends with "<think" markers that have no ">", so no closing tag
    follows them.
    """
    text = (
        head
        + unit * (512 * 1024 // len(unit))
        + tail
        + "<think" * (256 * 1024 // len("<think"))
    )
    start = time.perf_counter()
    parse_content_with_reasoning(text)
    split_content_with_reasoning(text)
    assert time.perf_counter() - start < 5


def test_reasoning_parse_unbalanced_lookups_are_linear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each opening is checked against those with no balanced close in O(1) reads."""
    reads = 0
    if TYPE_CHECKING:
        Base = array[int]
    else:
        Base = array

    class CountingArray(Base):
        def __getitem__(self, index: Any) -> Any:
            nonlocal reads
            reads += 1
            return super().__getitem__(index)

    monkeypatch.setattr(_reasoning, "array", CountingArray)
    for repetitions in (256, 4096):
        reads = 0
        split_content_with_reasoning("<think><think>a</think>" * repetitions)
        assert 0 < reads <= 4 * repetitions
