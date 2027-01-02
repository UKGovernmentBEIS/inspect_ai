"""Perplexity metrics for aggregating NLL scores across samples.

Perplexity is defined as the exponentiated average negative log-likelihood:

    PPL(X) = exp( -1/N * sum_i log p(x_i | x_{<i}) )

Two aggregation strategies are provided:

- ``perplexity_per_token``: Standard corpus-level perplexity weighted by
  token count.  Longer samples contribute proportionally more.  This matches
  the HuggingFace Transformers documentation and the EleutherAI
  lm-evaluation-harness (``weighted_perplexity``).

- ``perplexity_per_seq``: Equal weight per scored sample epoch regardless of
  length.  Computes ``exp(mean_over_samples(-sum_log_probs_i / num_tokens_i))``
  -- the geometric mean of per-sequence perplexities.  This has no
  equivalent in the EleutherAI lm-evaluation-harness: its ``perplexity``
  aggregation is ``exp(-mean(loglikelihood_i))`` over raw per-document
  log-likelihoods, with no per-token normalization.

Both metrics declare ``scores="unreduced"`` so multi-epoch runs aggregate
over every scored sample epoch instead of reducing each sample to the first
epoch's metadata. Both expect each score's metadata to contain
``"num_tokens"`` and ``"sum_log_probs"`` (set by the perplexity and
target_perplexity scorers).

References:
    - HuggingFace Transformers, "Perplexity of fixed-length models":
      https://huggingface.co/docs/transformers/en/perplexity
    - EleutherAI lm-evaluation-harness, ``weighted_perplexity``
      aggregation function:
      https://github.com/EleutherAI/lm-evaluation-harness/blob/main/lm_eval/api/metrics.py
"""

import logging
import math

from .._metric import Metric, SampleScore, metric

logger = logging.getLogger(__name__)


def _get_perplexity_metadata(
    sample: SampleScore,
) -> tuple[int, float]:
    """Extract num_tokens and sum_log_probs from score metadata.

    Returns (0, 0.0) without warning for unscored (NaN) scores, or logs a
    warning and returns (0, 0.0) if keys are missing.
    """
    if isinstance(sample.score.value, float) and math.isnan(sample.score.value):
        return (0, 0.0)
    md = sample.score.metadata or {}
    num_tokens = md.get("num_tokens")
    sum_log_probs = md.get("sum_log_probs")
    if num_tokens is None or sum_log_probs is None:
        logger.warning(
            "Perplexity metric: sample %s missing metadata keys "
            "(num_tokens=%r, sum_log_probs=%r). "
            "Ensure the scorer is perplexity() or target_perplexity().",
            sample.sample_id,
            num_tokens,
            sum_log_probs,
        )
        return (0, 0.0)
    return (int(num_tokens), float(sum_log_probs))


def _exp_or_inf(value: float) -> float:
    """Exponentiate an NLL, reporting infinite perplexity once exp() overflows."""
    try:
        return math.exp(value)
    except OverflowError:
        return float("inf")


@metric(scores="unreduced")
def perplexity_per_token() -> Metric:
    """Corpus-level perplexity weighted by token count.

    Longer samples contribute proportionally more.  Computed as
    ``exp(-total_sum_log_probs / total_num_tokens)``.

    Declares ``scores="unreduced"``, so multi-epoch runs pool token counts
    and log probabilities across all scored sample epochs.

    This is the standard definition of corpus perplexity used in the
    HuggingFace Transformers documentation and the EleutherAI
    lm-evaluation-harness (``weighted_perplexity``).
    """

    def metric_fn(scores: list[SampleScore]) -> float:
        total_log_probs = 0.0
        total_tokens = 0
        for sample in scores:
            n, s = _get_perplexity_metadata(sample)
            if n > 0:
                total_log_probs += s
                total_tokens += n
        if total_tokens == 0:
            return float("nan")
        return _exp_or_inf(-total_log_probs / total_tokens)

    return metric_fn


@metric(scores="unreduced")
def perplexity_per_seq() -> Metric:
    """Corpus-level perplexity with equal weight per scored sample epoch.

    Each scored sample epoch's per-token NLL is averaged, then exponentiated.
    Computed as ``exp(mean_over_samples(-sum_log_probs_i / num_tokens_i))``
    -- the geometric mean of per-sequence perplexities.

    Declares ``scores="unreduced"``, so multi-epoch runs weight every scored
    sample epoch equally rather than reducing each sample to its first
    epoch's metadata.

    Unlike ``perplexity_per_token``, this gives equal weight to each
    scored sequence regardless of length, preventing long samples from
    dominating the metric.  The EleutherAI lm-evaluation-harness
    ``perplexity`` aggregation is a different metric,
    ``exp(-mean(loglikelihood_i))`` over raw per-document
    log-likelihoods with no per-token normalization.
    """

    def metric_fn(scores: list[SampleScore]) -> float:
        nll_per_seq: list[float] = []
        for sample in scores:
            n, s = _get_perplexity_metadata(sample)
            if n > 0:
                nll_per_seq.append(-s / n)
        if not nll_per_seq:
            return float("nan")
        return _exp_or_inf(sum(nll_per_seq) / len(nll_per_seq))

    return metric_fn
