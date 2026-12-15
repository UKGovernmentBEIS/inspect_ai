import warnings
from typing import Any, cast
from unittest.mock import AsyncMock

import anyio
import pytest
from tenacity import RetryCallState, RetryError, wait_exponential_jitter
from tenacity.wait import WaitBaseT

from inspect_ai._util._async import tg_collect
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.registry import _registry
from inspect_ai._util.retry import backoff_multiplier, http_retries_count
from inspect_ai.event._model import ModelEvent
from inspect_ai.hooks import BeforeModelGenerate, Hooks, hooks
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.model import (
    ChatMessage,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    RetryDecision,
    get_model,
)
from inspect_ai.model._generate_overrides import (
    reset_generate_config_overrides,
    set_generate_config_override,
)
from inspect_ai.model._retry import model_retry_config
from inspect_ai.util import LimitExceededError


@pytest.mark.parametrize(
    ("total", "transient", "errors", "succeeds"),
    [
        (1, None, [429, 429], False),
        (4, 1, [429, 429, 500], True),
        (4, 1, [500, 429, 500], False),
        (4, 1, [500, 500], False),
        (4, 1, [429] * 5, False),
        (4, 0, [429, 429], True),
        (0, 1, [429], False),
        (None, 0, [500], False),
        (None, 0, [429, 429, 429], True),
    ],
)
async def test_model_retry_limits(
    monkeypatch: pytest.MonkeyPatch,
    total: int | None,
    transient: int | None,
    errors: list[int],
    succeeds: bool,
) -> None:
    def classify(ex: Exception) -> RetryDecision:
        return (
            RetryDecision.rate_limit()
            if ex.args[0] == 429
            else RetryDecision.transient()
        )

    model = get_model("mockllm/model", memoize=False)
    generate = AsyncMock(
        side_effect=[
            *(RuntimeError(code) for code in errors),
            ModelOutput.from_content("mockllm/model", "ok"),
        ]
    )
    monkeypatch.setattr(model.api, "generate", generate)
    monkeypatch.setattr(model.api, "should_retry", classify)
    config = GenerateConfig(max_retries=total, max_transient_retries=transient)
    before = http_retries_count()
    if succeeds:
        assert (await model.generate("hello", config=config)).completion == "ok"
    else:
        with pytest.raises(RetryError) as exc:
            await model.generate("hello", config=config)
        assert exc.value.last_attempt.attempt_number == len(errors)
    assert generate.await_count == len(errors) + int(succeeds)
    assert http_retries_count() - before == len(errors)


@pytest.mark.parametrize(
    ("config", "decision"),
    [
        (GenerateConfig(max_transient_retries=0), True),
        (
            GenerateConfig(max_retries=0, max_transient_retries=1),
            RetryDecision.rate_limit(),
        ),
        (GenerateConfig(timeout=0, max_transient_retries=1), RetryDecision.transient()),
    ],
)
async def test_count_tokens_retry_limits(
    monkeypatch: pytest.MonkeyPatch,
    config: GenerateConfig,
    decision: bool | RetryDecision,
) -> None:
    model = get_model("mockllm/model", memoize=False)
    count = AsyncMock(side_effect=[RuntimeError("retryable"), 3])
    monkeypatch.setattr(model.api, "count_tokens", count)
    monkeypatch.setattr(model.api, "should_retry", lambda ex: decision)
    with pytest.raises(RetryError):
        await model.count_tokens("hello", config=config)
    assert count.await_count == 1


async def test_model_retry_override(monkeypatch: pytest.MonkeyPatch) -> None:
    model = get_model("mockllm/model", memoize=False)
    generate = AsyncMock(side_effect=[RuntimeError("do not retry"), ModelOutput()])
    monkeypatch.setattr(model.api, "generate", generate)
    monkeypatch.setattr(model.api, "should_retry", lambda ex: True)
    monkeypatch.setattr(model, "should_retry", lambda ex: False)
    with pytest.raises(RuntimeError, match="do not retry"):
        await model.generate("hello")
    assert generate.await_count == 1


async def test_model_retry_override_refuses_transient_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = get_model("mockllm/model", memoize=False)
    generate = AsyncMock(return_value=ModelOutput.from_content("mockllm/model", "ok"))
    monkeypatch.setattr(model.api, "generate", generate)
    monkeypatch.setattr(model, "should_retry", lambda ex: True)
    with pytest.raises(PrerequisiteError, match="overrides should_retry"):
        await model.generate("hello", config=GenerateConfig(max_transient_retries=0))
    assert generate.await_count == 0


async def test_negative_transient_retry_limit_is_refused_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = get_model("mockllm/model", memoize=False)
    generate = AsyncMock(return_value=ModelOutput.from_content("mockllm/model", "ok"))
    monkeypatch.setattr(model.api, "generate", generate)
    config = GenerateConfig()
    config.max_transient_retries = -1
    with pytest.raises(ValueError, match="must be non-negative, got -1"):
        await model.generate("hello", config=config)
    assert generate.await_count == 0


@pytest.mark.parametrize("hook_value", [-1, 3])
async def test_model_event_records_the_transient_retry_limit_that_governed_it(
    monkeypatch: pytest.MonkeyPatch, hook_value: int
) -> None:
    class SetLimit(Hooks):
        async def on_before_model_generate(self, data: BeforeModelGenerate) -> None:
            data.config.max_transient_retries = hook_value

    @hooks("transient_limit_hook", description="sets max_transient_retries")
    def set_limit() -> type[Hooks]:
        return SetLimit

    model = get_model("mockllm/model", memoize=False)
    generate = AsyncMock(side_effect=[RuntimeError("down"), RuntimeError("down")])
    monkeypatch.setattr(model.api, "generate", generate)
    monkeypatch.setattr(model.api, "should_retry", lambda ex: True)
    current = Transcript()
    init_transcript(current)
    try:
        with pytest.raises(RetryError):
            await model.generate(
                "hello", config=GenerateConfig(max_retries=5, max_transient_retries=0)
            )
    finally:
        del _registry["hooks:transient_limit_hook"]

    assert generate.await_count == 1
    (event,) = [e for e in current._events if isinstance(e, ModelEvent)]
    assert event.config.max_transient_retries == 0
    ModelEvent.model_validate(event.model_dump())


async def test_a_retry_hook_that_aborts_leaves_the_earlier_event_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each event keeps its own config, so a later attempt's hook can't change it."""

    class AbortRetry(Hooks):
        async def on_before_model_generate(self, data: BeforeModelGenerate) -> None:
            if generate.await_count:
                data.config.max_transient_retries = -1
                raise LimitExceededError("custom", value=1, limit=1)

    @hooks("abort_retry_hook", description="changes the limit, then aborts")
    def abort_retry() -> type[Hooks]:
        return AbortRetry

    model = get_model("mockllm/model", memoize=False)
    generate = AsyncMock(side_effect=RuntimeError("down"))
    monkeypatch.setattr(model.api, "generate", generate)
    monkeypatch.setattr(
        model.api, "should_retry", lambda ex: isinstance(ex, RuntimeError)
    )
    current = Transcript()
    init_transcript(current)
    try:
        with pytest.raises(LimitExceededError):
            await model.generate(
                "hello", config=GenerateConfig(max_transient_retries=1)
            )
    finally:
        del _registry["hooks:abort_retry_hook"]

    assert generate.await_count == 1
    (event,) = [e for e in current._events if isinstance(e, ModelEvent)]
    assert event.config.max_transient_retries == 1
    ModelEvent.model_validate(event.model_dump())


async def test_generate_refuses_transient_retry_limit_with_batch() -> None:
    model = get_model("mockllm/model", memoize=False)
    with pytest.raises(PrerequisiteError, match="doesn't apply to batch mode"):
        await model.generate(
            "hello", config=GenerateConfig(batch=True, max_transient_retries=0)
        )


async def test_native_compaction_refuses_transient_retry_limit_with_batch() -> None:
    model = get_model(
        "mockllm/model",
        config=GenerateConfig(batch=True, max_transient_retries=0),
        memoize=False,
    )
    with pytest.raises(PrerequisiteError, match="doesn't apply to batch mode"):
        await model.compact([ChatMessageUser(content="hello")], [])


async def test_cancel_during_retry_releases_model_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = get_model("mockllm/model", memoize=False)
    attempts = 0
    config = GenerateConfig(max_connections=1, max_transient_retries=1)
    with anyio.CancelScope() as scope:

        async def generate(*args: object, **kwargs: object) -> ModelOutput:
            nonlocal attempts
            attempts += 1
            if attempts in (1, 3):
                raise RuntimeError("transient")
            if attempts == 2:
                scope.cancel()
                await anyio.sleep_forever()
            return ModelOutput.from_content("mockllm/model", "ok")

        monkeypatch.setattr(model.api, "generate", generate)
        monkeypatch.setattr(model.api, "should_retry", lambda ex: True)
        await model.generate("hello", config=config)
    assert scope.cancelled_caught
    # the next call spends its own allowance on its first failure
    with anyio.fail_after(5):
        assert (await model.generate("hello", config=config)).completion == "ok"
    assert attempts == 4


async def test_concurrent_calls_each_spend_their_transient_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = get_model("mockllm/model", memoize=False)
    attempts: dict[str, int] = {}
    first_attempts = 0
    both_failing = anyio.Event()

    async def generate(
        input: list[ChatMessage], *args: object, **kwargs: object
    ) -> ModelOutput:
        nonlocal first_attempts
        prompt = input[0].text
        attempts[prompt] = attempts.get(prompt, 0) + 1
        if attempts[prompt] == 1:
            # both calls are in their retry loops before either fails
            first_attempts += 1
            if first_attempts == 2:
                both_failing.set()
            await both_failing.wait()
            raise RuntimeError("transient")
        return ModelOutput.from_content("mockllm/model", prompt)

    monkeypatch.setattr(model.api, "generate", generate)
    monkeypatch.setattr(model.api, "should_retry", lambda ex: RetryDecision.transient())
    config = GenerateConfig(max_connections=2, max_transient_retries=1)
    with anyio.fail_after(10):
        outputs = await tg_collect(
            [
                lambda: model.generate("a", config=config),
                lambda: model.generate("b", config=config),
            ]
        )
    assert [output.completion for output in outputs] == ["a", "b"]
    assert attempts == {"a": 2, "b": 2}


async def test_transient_limit_keeps_live_total_and_sample_retry_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the limit set, a live max_retries retune still applies, and retries count on the sample."""
    sample_retries: list[None] = []
    monkeypatch.setattr(
        "inspect_ai.log._samples.report_active_sample_retry",
        lambda: sample_retries.append(None),
    )
    model = get_model("mockllm/model", memoize=False)
    generate = AsyncMock(side_effect=RuntimeError("rate limited"))
    monkeypatch.setattr(model.api, "generate", generate)
    monkeypatch.setattr(
        model.api, "should_retry", lambda ex: RetryDecision.rate_limit()
    )
    set_generate_config_override("max_retries", 1)
    try:
        with pytest.raises(RetryError):
            await model.generate(
                "hello", config=GenerateConfig(max_retries=5, max_transient_retries=0)
            )
    finally:
        reset_generate_config_overrides()
    assert generate.await_count == 2
    assert len(sample_retries) == 2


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
