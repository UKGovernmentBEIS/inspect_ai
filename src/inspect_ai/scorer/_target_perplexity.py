"""Target-completion perplexity scorer.

Measures how well a model predicts a target continuation by computing
the negative log-likelihood (NLL) of the target tokens only, given a
prompt context.  Supports both pre-computed token counts and automatic
determination of the target token boundary from the prompt logprobs,
falling back to the model provider's :meth:`~ModelAPI.tokenize` method.

This corresponds to the ``loglikelihood`` evaluation pattern in:
    - EleutherAI lm-evaluation-harness, ``LM.loglikelihood()``:
      https://github.com/EleutherAI/lm-evaluation-harness/blob/main/lm_eval/api/model.py

Usage::

    Task(
        dataset=dataset,
        solver=generate(max_tokens=1, prompt_logprobs=1),
        scorer=target_perplexity(),
    )

Each ``Sample`` should have either:
- ``metadata={"num_target_tokens": N}`` (pre-computed, no tokenization call), or
- ``metadata={"target_text": "..."}`` (boundary matched from the prompt logprobs).
"""

from __future__ import annotations

import logging

from inspect_ai._util.logger import warn_once
from inspect_ai.model._model import get_model
from inspect_ai.model._model_output import Logprob
from inspect_ai.solver._task_state import TaskState

from ._metric import Score
from ._metrics.perplexity import _exp_or_inf, perplexity_per_seq, perplexity_per_token
from ._scorer import Scorer, scorer
from ._target import Target

logger = logging.getLogger(__name__)


def _token_text(lp: Logprob) -> str:
    """Decode provider token text into the characters it represents."""
    return lp.token.replace("Ġ", " ").replace("Ċ", "\n").replace("▁", " ")


def _target_token_count(target_text: str, lps: list[Logprob]) -> int | None:
    """Count trailing prompt tokens that make up ``target_text``.

    Tokenizing the target in isolation can change its tokens at the prompt
    boundary (e.g. ``"banana"`` is two tokens alone but one in
    ``"The answer is banana"``). Matching the trailing prompt logprob tokens
    keeps the boundary aligned with the tokens the provider actually scored.

    Returns the matching suffix length, or ``None`` when the target cannot be
    matched and the boundary must be resolved another way. The backward scan
    stops as soon as a non-empty token makes a match impossible, so context
    beyond the target is not examined; a long run of empty decoded tokens
    before the target is still examined.

    Args:
        target_text: Target continuation recorded in sample metadata.
        lps: Prompt logprobs for the scored choice.
    """
    # A target after a space is usually tokenized with the space attached to
    # its first token, so accept both forms.
    candidates = (target_text, f" {target_text}")
    suffix = ""
    matches: list[int] = []
    for n, lp in enumerate(reversed(lps), start=1):
        token_text = _token_text(lp)
        if token_text:
            suffix = token_text + suffix
            # Adding more non-empty tokens only lengthens the suffix. Once it
            # is no longer a suffix of a candidate, no match can follow.
            if not any(candidate.endswith(suffix) for candidate in candidates):
                break
        if suffix in candidates:
            matches.append(n)
    if not matches:
        return None

    # Empty decoded tokens (one character split across several tokens) carry
    # no text but are still part of the target span. Preceding non-empty
    # tokens are context and must not be counted.
    n = min(matches)
    while n < len(lps) and _token_text(lps[-n - 1]) == "":
        n += 1
    return n


@scorer(metrics=[perplexity_per_token(), perplexity_per_seq()])
def target_perplexity(
    num_target_tokens: int | None = None,
    target_text_key: str = "target_text",
) -> Scorer:
    """Score samples by computing NLL of target-completion tokens.

    *N* (number of target tokens) is resolved in order:

    1. The ``num_target_tokens`` argument (uniform for all samples).
    2. ``state.metadata["num_target_tokens"]`` (per-sample).
    3. Match ``state.metadata[target_text_key]`` against the trailing
       prompt-logprob tokens, which tokenizes the target as it appears in
       the actual prompt. If the boundary cannot be determined, fall back
       to the model provider's :meth:`~ModelAPI.tokenize` method.
    4. Raises an error if ``target_text`` is present and its boundary
       cannot be determined and tokenization fails (no silent fallback
       to incorrect results).

    If neither ``num_target_tokens`` nor ``target_text`` is available,
    defaults to ``1`` (single-token targets like ``" A"``).

    Args:
        num_target_tokens: Fixed number of trailing prompt tokens.
            When ``None``, resolved per-sample from metadata or from the
            target token boundary in the prompt logprobs.
        target_text_key: Metadata key holding the target text used to
            locate its token boundary.  Defaults to ``"target_text"``.
    """

    async def score(state: TaskState, target: Target) -> Score:
        if not state.output.choices:
            return Score.unscored(
                reason="scoring_failed",
                explanation="No model output choices available.",
            )

        choice = state.output.choices[0]
        if not choice.prompt_logprobs or choice.prompt_logprobs.content is None:
            return Score.unscored(
                reason="scoring_failed",
                explanation=(
                    "No prompt logprobs available. "
                    "Ensure prompt_logprobs is set in GenerateConfig."
                ),
            )

        all_lps = choice.prompt_logprobs.content

        # Resolve N: argument > metadata > prompt boundary > tokenize > default 1
        n = num_target_tokens
        if n is None:
            n = state.metadata.get("num_target_tokens")
        if n is None:
            target_text = state.metadata.get(target_text_key)
            if target_text:
                n = _target_token_count(target_text, all_lps)
                if n is None:
                    warn_once(
                        logger,
                        "target_perplexity: cannot determine the target token "
                        "boundary from prompt logprobs; "
                        "falling back to provider tokenization.",
                    )
                    # Provider errors are not caught because an incorrect n
                    # would silently produce wrong scores.
                    token_ids = await get_model().api.tokenize(target_text)
                    n = len(token_ids)
            else:
                warn_once(
                    logger,
                    f"target_perplexity: neither 'num_target_tokens' nor "
                    f"'{target_text_key}' found in sample metadata; "
                    f"defaulting to num_target_tokens=1.",
                )
                n = 1

        if n <= 0:
            return Score.unscored(
                reason="scoring_failed",
                explanation=f"num_target_tokens must be > 0, got {n}.",
            )

        if len(all_lps) < n:
            return Score.unscored(
                reason="scoring_failed",
                explanation=(
                    f"prompt_logprobs has {len(all_lps)} entries but "
                    f"num_target_tokens={n}."
                ),
            )

        target_lps = all_lps[-n:]
        sum_log_probs = sum(lp.logprob for lp in target_lps)
        nll = -sum_log_probs / n
        perplexity_value = _exp_or_inf(nll)

        return Score(
            value=nll,
            explanation=(
                f"target tokens={n}, "
                f"per-token NLL={nll:.4f}, "
                f"perplexity={perplexity_value:.4f}"
            ),
            metadata={
                "num_tokens": n,
                "sum_log_probs": sum_log_probs,
                "perplexity": perplexity_value,
            },
        )

    return score
