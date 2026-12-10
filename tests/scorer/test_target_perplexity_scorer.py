"""Tests for target_perplexity scorer."""

import math
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from test_helpers.utils import simple_task_state

from inspect_ai.model._model_output import Logprob, Logprobs
from inspect_ai.scorer import _target_perplexity as target_perplexity_module
from inspect_ai.scorer._target import Target
from inspect_ai.scorer._target_perplexity import target_perplexity
from inspect_ai.solver._task_state import TaskState


def _state_with_prompt_logprobs(
    prompt_logprobs: list[Logprob] | None,
    metadata: dict | None = None,
) -> TaskState:
    """Create a TaskState with prompt logprobs on the first choice."""
    state = simple_task_state(model_output="x")
    state.output.choices[0].prompt_logprobs = (
        Logprobs(content=prompt_logprobs) if prompt_logprobs is not None else None
    )
    if metadata:
        state.metadata.update(metadata)
    return state


def _mock_model_with_tokenize(token_ids: list[int]) -> MagicMock:
    """Create a mock model whose api.tokenize() returns given token IDs."""
    mock = MagicMock()
    mock.api.tokenize = AsyncMock(return_value=token_ids)
    return mock


# -- Behaves like target_perplexity when num_target_tokens is available --


@pytest.mark.anyio
async def test_uses_num_target_tokens_argument() -> None:
    """Explicit argument takes precedence, no tokenization needed."""
    lps = [
        Logprob(token="a", logprob=-1.0),
        Logprob(token="b", logprob=-3.0),
    ]
    state = _state_with_prompt_logprobs(lps)
    scorer = target_perplexity(num_target_tokens=1)

    result = await scorer(state, Target(["b"]))

    assert result is not None
    assert result.as_float() == pytest.approx(3.0)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 1


@pytest.mark.anyio
async def test_target_perplexity_overflowing_nll_records_infinite_perplexity() -> None:
    """An NLL beyond exp()'s range scores with infinite perplexity instead of raising."""
    lps = [Logprob(token="x", logprob=-10000.0)]
    state = _state_with_prompt_logprobs(lps)
    scorer = target_perplexity(num_target_tokens=1)

    result = await scorer(state, Target(["x"]))

    assert result is not None
    assert result.as_float() == pytest.approx(10000.0)
    assert result.metadata is not None
    assert result.metadata["perplexity"] == float("inf")
    assert "perplexity=inf" in (result.explanation or "")


@pytest.mark.anyio
async def test_uses_num_target_tokens_from_metadata() -> None:
    """num_target_tokens in metadata, no tokenization needed."""
    lps = [
        Logprob(token="prompt", logprob=-1.0),
        Logprob(token=" The", logprob=-0.8),
        Logprob(token=" answer", logprob=-1.2),
    ]
    state = _state_with_prompt_logprobs(
        lps,
        metadata={"num_target_tokens": 2},
    )
    scorer = target_perplexity()

    result = await scorer(state, Target(["The answer"]))

    assert result is not None
    expected_nll = -(-0.8 + -1.2) / 2
    assert result.as_float() == pytest.approx(expected_nll)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 2


@pytest.mark.anyio
async def test_defaults_to_1_without_metadata() -> None:
    """No num_target_tokens, no target_text — defaults to 1."""
    lps = [
        Logprob(token="a", logprob=-1.0),
        Logprob(token="b", logprob=-2.0),
    ]
    state = _state_with_prompt_logprobs(lps)
    scorer = target_perplexity()

    result = await scorer(state, Target(["b"]))

    assert result is not None
    assert result.as_float() == pytest.approx(2.0)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 1


# -- Auto-tokenization path (uses provider's api.tokenize()) --


@pytest.mark.anyio
async def test_uses_prompt_logprob_boundary_for_target_text() -> None:
    """Counts target tokens as tokenized in the prompt, not in isolation."""
    lps = [
        Logprob(token="prompt", logprob=-1.0),
        Logprob(token=" The", logprob=-0.8),
        Logprob(token=" answer", logprob=-1.2),
    ]
    state = _state_with_prompt_logprobs(
        lps,
        metadata={"target_text": "The answer"},
    )

    mock = _mock_model_with_tokenize([101, 202])

    with patch(
        "inspect_ai.scorer._target_perplexity.get_model",
        return_value=mock,
    ):
        scorer = target_perplexity()
        result = await scorer(state, Target(["The answer"]))

    assert result is not None
    expected_nll = -(-0.8 + -1.2) / 2
    assert result.as_float() == pytest.approx(expected_nll)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 2
    mock.api.tokenize.assert_not_awaited()


@pytest.mark.anyio
async def test_target_boundary_ignores_preceding_context_token() -> None:
    """A target merged with context in isolation still scores one token."""
    lps = [
        Logprob(token="The", logprob=-0.1),
        Logprob(token=" answer", logprob=-0.2),
        Logprob(token=" is", logprob=-0.3),
        Logprob(token=" banana", logprob=-2.0),
    ]
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "banana"})

    result = await target_perplexity()(state, Target(["banana"]))

    assert result is not None
    assert result.as_float() == pytest.approx(2.0)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 1


@pytest.mark.anyio
async def test_target_boundary_counts_empty_tokens() -> None:
    """Empty decoded tokens are part of the target when one character spans tokens."""
    lps = [
        Logprob(token="", logprob=-0.1),
        Logprob(token="", logprob=-0.2),
        Logprob(token="🦄", logprob=-0.3),
    ]
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "🦄"})

    result = await target_perplexity()(state, Target(["🦄"]))

    assert result is not None
    assert result.as_float() == pytest.approx(0.2)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 3


@pytest.mark.anyio
async def test_long_context_scan_stops_at_target_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long prompt must not be scanned to resolve a one-token target."""
    calls = 0
    decode = target_perplexity_module._token_text

    def counting_decode(lp: Logprob) -> str:
        nonlocal calls
        calls += 1
        return decode(lp)

    monkeypatch.setattr(target_perplexity_module, "_token_text", counting_decode)

    lps = [Logprob(token=" context", logprob=-0.1)] * 200_000
    lps.append(Logprob(token="banana", logprob=-2.0))
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "banana"})

    result = await target_perplexity()(state, Target(["banana"]))

    assert result is not None
    assert result.as_float() == pytest.approx(2.0)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 1
    # Target token, first context token, then one look-behind check. The
    # remaining 199,999 tokens are never examined.
    assert calls == 3


@pytest.mark.anyio
async def test_long_context_scan_preserves_split_character_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty decoded tokens before the target stay in the target span."""
    calls = 0
    decode = target_perplexity_module._token_text

    def counting_decode(lp: Logprob) -> str:
        nonlocal calls
        calls += 1
        return decode(lp)

    monkeypatch.setattr(target_perplexity_module, "_token_text", counting_decode)

    lps = [Logprob(token=" context", logprob=-0.1)] * 200_000
    lps.extend(
        [
            Logprob(token="", logprob=-0.1),
            Logprob(token="", logprob=-0.2),
            Logprob(token="🦄", logprob=-0.3),
        ]
    )
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "🦄"})

    result = await target_perplexity()(state, Target(["🦄"]))

    assert result is not None
    assert result.as_float() == pytest.approx(0.2)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 3
    # Target, two empty tokens, the context token that ends the scan, and
    # the look-behind checks that extend the span over the empty tokens.
    assert calls == 7


@pytest.mark.anyio
async def test_target_boundary_ignores_preceding_non_empty_context() -> None:
    """A preceding context token is not counted as part of the target."""
    lps = [
        Logprob(token=" ", logprob=-0.1),
        Logprob(token="hi", logprob=-0.2),
    ]
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "hi"})

    result = await target_perplexity()(state, Target(["hi"]))

    assert result is not None
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 1


@pytest.mark.anyio
async def test_target_boundary_handles_gpt2_space_markers() -> None:
    """GPT-2 style space markers are decoded before matching the target."""
    lps = [
        Logprob(token="The", logprob=-0.1),
        Logprob(token="Ġbanana", logprob=-2.0),
    ]
    # Some providers emit byte values above 255 in `bytes`; they must not
    # break boundary matching.
    lps[1].bytes = [ord(c) for c in "Ġbanana"]
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "banana"})

    result = await target_perplexity()(state, Target(["banana"]))

    assert result is not None
    assert result.as_float() == pytest.approx(2.0)
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 1


@pytest.mark.anyio
async def test_target_boundary_handles_gpt2_newline_marker() -> None:
    """GPT-2 newline markers are decoded before matching the target."""
    lps = [
        Logprob(token="a", logprob=-0.1),
        Logprob(token="Ċb", logprob=-0.2),
    ]
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "a\nb"})

    result = await target_perplexity()(state, Target(["a\nb"]))

    assert result is not None
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 2


@pytest.mark.anyio
async def test_falls_back_to_tokenize_when_boundary_unknown() -> None:
    """Provider tokenization is used when prompt logprobs cannot locate a boundary."""
    lps = [
        Logprob(token="a", logprob=-1.0),
        Logprob(token="b", logprob=-2.0),
    ]
    state = _state_with_prompt_logprobs(lps, metadata={"target_text": "some text"})
    mock = _mock_model_with_tokenize([101, 202])

    with patch(
        "inspect_ai.scorer._target_perplexity.get_model",
        return_value=mock,
    ):
        result = await target_perplexity()(state, Target(["b"]))

    assert result is not None
    assert result.metadata is not None
    assert result.metadata["num_tokens"] == 2
    mock.api.tokenize.assert_awaited_once_with("some text")


@pytest.mark.anyio
async def test_auto_tokenize_raises_on_failure() -> None:
    """Raises when target_text is provided but tokenization fails."""
    lps = [
        Logprob(token="a", logprob=-1.0),
        Logprob(token="b", logprob=-2.0),
    ]
    state = _state_with_prompt_logprobs(
        lps,
        metadata={"target_text": "some text"},
    )

    mock = MagicMock()
    mock.api.tokenize = AsyncMock(side_effect=Exception("connection refused"))

    with patch(
        "inspect_ai.scorer._target_perplexity.get_model",
        return_value=mock,
    ):
        scorer = target_perplexity()
        with pytest.raises(Exception, match="connection refused"):
            await scorer(state, Target(["b"]))


@pytest.mark.anyio
async def test_raises_when_provider_lacks_tokenize() -> None:
    """Raises NotImplementedError when provider doesn't support tokenize()."""
    lps = [
        Logprob(token="a", logprob=-1.0),
        Logprob(token="b", logprob=-2.0),
    ]
    state = _state_with_prompt_logprobs(
        lps,
        metadata={"target_text": "some text"},
    )

    mock = MagicMock()
    mock.api.tokenize = AsyncMock(
        side_effect=NotImplementedError("does not support tokenize()")
    )

    with patch(
        "inspect_ai.scorer._target_perplexity.get_model",
        return_value=mock,
    ):
        scorer = target_perplexity()
        with pytest.raises(NotImplementedError, match="does not support tokenize"):
            await scorer(state, Target(["b"]))


@pytest.mark.anyio
async def test_num_target_tokens_metadata_skips_tokenization() -> None:
    """When num_target_tokens is in metadata, tokenize() is NOT called."""
    lps = [
        Logprob(token="a", logprob=-1.0),
        Logprob(token="b", logprob=-3.0),
    ]
    state = _state_with_prompt_logprobs(
        lps,
        metadata={"num_target_tokens": 1, "target_text": "b"},
    )

    scorer = target_perplexity()
    # No mocking needed — if it tried to call get_model()/tokenize it would fail
    result = await scorer(state, Target(["b"]))

    assert result is not None
    assert result.as_float() == pytest.approx(3.0)


# -- Edge cases --


@pytest.mark.anyio
async def test_no_choices() -> None:
    """Returns NaN when model output has no choices."""
    state = simple_task_state(model_output="")
    state.output.choices = []
    scorer = target_perplexity()

    result = await scorer(state, Target(["x"]))
    assert result is not None
    assert math.isnan(result.as_float())


@pytest.mark.anyio
async def test_no_prompt_logprobs() -> None:
    """Returns NaN when prompt_logprobs is None."""
    state = _state_with_prompt_logprobs(None)
    scorer = target_perplexity()

    result = await scorer(state, Target(["x"]))
    assert result is not None
    assert math.isnan(result.as_float())
    assert "No prompt logprobs" in (result.explanation or "")


@pytest.mark.anyio
async def test_not_enough_logprobs() -> None:
    """Returns NaN when fewer logprobs than num_target_tokens."""
    lps = [Logprob(token="a", logprob=-1.0)]
    state = _state_with_prompt_logprobs(
        lps,
        metadata={"num_target_tokens": 5},
    )
    scorer = target_perplexity()

    result = await scorer(state, Target(["x"]))
    assert result is not None
    assert math.isnan(result.as_float())
    assert "num_target_tokens=5" in (result.explanation or "")


@pytest.mark.anyio
async def test_target_perplexity_unscorable_states_carry_reason() -> None:
    """Unscorable states return Score.unscored with a machine-readable reason."""
    scorer = target_perplexity()

    state = simple_task_state(model_output="")
    state.output.choices = []
    result = await scorer(state, Target(["x"]))
    assert result is not None
    assert result.reason == "scoring_failed"

    state = _state_with_prompt_logprobs(None)
    result = await scorer(state, Target(["x"]))
    assert result is not None
    assert result.reason == "scoring_failed"

    # fewer logprobs than num_target_tokens
    state = _state_with_prompt_logprobs(
        [Logprob(token="a", logprob=-1.0)],
        metadata={"num_target_tokens": 5},
    )
    result = await scorer(state, Target(["x"]))
    assert result is not None
    assert result.reason == "scoring_failed"

    # non-positive num_target_tokens
    state = _state_with_prompt_logprobs(
        [Logprob(token="a", logprob=-1.0)],
        metadata={"num_target_tokens": 0},
    )
    result = await scorer(state, Target(["x"]))
    assert result is not None
    assert result.reason == "scoring_failed"
