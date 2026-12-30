import math
from typing import Any

from .._metric import Metric, SampleScore, metric


def _binary_value(value: Any) -> int:
    """Map an Inspect correct/incorrect label or numeric 0/1 to a binary value."""
    if isinstance(value, bool):
        raise ValueError(
            "rogan_gladen() accepts only CORRECT/INCORRECT or numeric 0/1 scores"
        )
    if value in ("C", "I"):
        return 1 if value == "C" else 0
    if isinstance(value, (int, float)) and value in (0, 1):
        return int(value)
    raise ValueError(
        "rogan_gladen() accepts only CORRECT/INCORRECT or numeric 0/1 scores; "
        f"got {value!r}"
    )


@metric(scores="unreduced")
def rogan_gladen(
    sensitivity: float,
    specificity: float,
    clip: bool = True,
) -> Metric:
    r"""Rogan-Gladen prevalence estimate for calibrated binary judge scores.

    Estimates the underlying positive prevalence from the observed positive
    rate of a binary judge plus the judge's sensitivity and specificity::

        theta = (p_hat + specificity - 1) / (sensitivity + specificity - 1)

    Args:
       sensitivity: Judge sensitivity (true positive rate) on the calibration
          set, in ``[0, 1]``.
       specificity: Judge specificity (true negative rate) on the calibration
          set, in ``[0, 1]``.
       clip: If ``True`` (default), clamp the estimate to ``[0, 1]``. If
          ``False``, return the raw estimate, which can fall outside that range.

    Returns:
       Rogan-Gladen prevalence metric
    """
    for name, value in (("sensitivity", sensitivity), ("specificity", specificity)):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(f"{name} must be a number in [0, 1]")
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError(f"{name} must be a finite number in [0, 1]")
    denominator = sensitivity + specificity - 1
    if denominator <= 0:
        raise ValueError(
            "sensitivity + specificity - 1 must be positive to estimate prevalence"
        )

    def compute(scores: list[SampleScore]) -> float:
        if not scores:
            # No scores to summarize; return 0 rather than nan, matching the
            # empty-input guards used by mean(), median() and std().
            return 0.0
        positives = sum(_binary_value(score.score.value) for score in scores)
        observed = positives / float(len(scores))
        estimate = (observed + specificity - 1) / denominator
        if clip:
            return min(1.0, max(0.0, estimate))
        return estimate

    return compute
