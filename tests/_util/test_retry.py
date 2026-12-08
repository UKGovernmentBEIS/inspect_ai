import warnings
from typing import Any, cast

import pytest
from tenacity import RetryCallState, wait_exponential_jitter
from tenacity.wait import WaitBaseT

from inspect_ai._util.retry import backoff_multiplier
from inspect_ai.model._generate_overrides import (
    reset_generate_config_overrides,
    set_generate_config_override,
)
from inspect_ai.model._retry import model_retry_config


def _waits(wait: WaitBaseT, attempts: int) -> list[float]:
    """Wait computed after each of attempts 1..`attempts`."""
    state = RetryCallState(cast(Any, None), None, (), {})
    waits: list[float] = []
    for attempt in range(1, attempts + 1):
        state.attempt_number = attempt
        waits.append(wait(state))
    return waits


@pytest.mark.parametrize(
    ("multiplier", "kwargs", "expected"),
    [
        pytest.param(
            3,
            {"max": 30 * 60},
            [3, 6, 12, 24, 48, 96, 192, 384, 768, 1536, 1800, 1800],
            id="model-retry",
        ),
        pytest.param(2, {}, [2, 4, 8, 16, 32], id="exec-remote-poll"),
    ],
)
def test_backoff_multiplier_waits_without_warning(
    multiplier: float, kwargs: dict[str, float], expected: list[float]
) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        wait = wait_exponential_jitter(
            **backoff_multiplier(multiplier), **kwargs, jitter=0
        )
    assert _waits(wait, len(expected)) == expected


@pytest.mark.real_retry_wait
def test_model_retry_default_wait_without_warning() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        config = model_retry_config(
            "m",
            None,
            None,
            lambda ex: True,
            lambda ex: None,
            lambda name, rs: None,
        )
    # 3s doubling capped at 30 minutes, plus up to 3s of jitter
    for attempt, wait in enumerate(_waits(config["wait"], 12), start=1):
        base = min(3 * 2 ** (attempt - 1), 30 * 60)
        assert base <= wait <= min(base + 3, 30 * 60)


class _AuthFailure(Exception):
    pass


@pytest.mark.real_retry_wait
@pytest.mark.parametrize(
    ("max_retries", "live_max_retries", "failures", "expected"),
    [
        # auth failures in a row: 3 s, doubling to a 10-minute cap
        pytest.param(
            None,
            None,
            "aaaaaaaaaa",
            [3, 6, 12, 24, 48, 96, 192, 384, 600, 600],
            id="in-a-row",
        ),
        # another failure waits the call's own backoff and restarts the count
        pytest.param(None, None, "aaoa", [3, 6, 12, 3], id="count-restarts"),
        # with max_retries: the call's own backoff, capped after an auth failure
        pytest.param(
            15,
            None,
            "oooooooooaa",
            [3, 6, 12, 24, 48, 96, 192, 384, 768, 600, 600],
            id="max-retries",
        ),
        # a live max_retries cleared before the last failure: the count went on
        pytest.param(
            None,
            50,
            "aaaaaaaaaa",
            [3, 6, 12, 24, 48, 96, 192, 384, 600, 600],
            id="live-max-retries-cleared",
        ),
        # a live max_retries keeps the call's pace; once cleared, the count rules
        pytest.param(
            None,
            50,
            "oooaaa",
            [3, 6, 12, 24, 48, 12],
            id="live-max-retries-keeps-pace",
        ),
    ],
)
def test_model_retry_wait_after_auth_failures(
    max_retries: int | None,
    live_max_retries: int | None,
    failures: str,
    expected: list[int],
) -> None:
    config = model_retry_config(
        "m",
        max_retries,
        None,
        lambda ex: True,
        lambda ex: None,
        lambda name, rs: None,
        is_auth_failure=lambda ex: isinstance(ex, _AuthFailure),
    )
    state = RetryCallState(cast(Any, None), None, (), {})
    try:
        for attempt, (failure, base) in enumerate(zip(failures, expected), start=1):
            if live_max_retries is not None:
                last = attempt == len(failures)
                set_generate_config_override(
                    "max_retries", None if last else live_max_retries
                )
            state.attempt_number = attempt
            ex = _AuthFailure() if failure == "a" else Exception()
            state.set_exception((type(ex), ex, None))
            # the expected wait, plus up to 3 s of jitter below a cap
            assert base <= config["wait"](state) <= base + 3
    finally:
        reset_generate_config_overrides()
