import copy
from functools import partial
from typing import TYPE_CHECKING, Awaitable, Callable

import anyio
from tenacity import (
    RetryCallState,
    TryAgain,
    wait_exponential_jitter,
)
from tenacity.retry import RetryBaseT
from tenacity.stop import StopBaseT
from tenacity.wait import WaitBaseT
from typing_extensions import NotRequired, TypedDict

from inspect_ai._util.retry import backoff_multiplier
from inspect_ai._util.working import (
    ModelAttempts,
    add_sample_wait,
    sample_clock,
    sample_wait,
)
from inspect_ai.model._generate_overrides import generate_config_override

if TYPE_CHECKING:
    from inspect_ai.model._generate_config import GenerateConfig
    from inspect_ai.model._model import RetryDecision


# The longest wait after an authentication failure. The retry log warns from it.
AUTH_FAILURE_MAX_WAIT = 10 * 60


class ModelRetryConfig(TypedDict):
    wait: WaitBaseT
    retry: RetryBaseT
    before_sleep: Callable[[RetryCallState], (Awaitable[None] | None)]
    stop: StopBaseT
    before: NotRequired[Callable[[RetryCallState], None]]
    after: NotRequired[Callable[[RetryCallState], None]]
    sleep: NotRequired[Callable[[float], Awaitable[None]]]


async def _sleep(seconds: float) -> None:
    await anyio.sleep(seconds)


async def _sample_wait_sleep(seconds: float) -> None:
    """Retry backoff sleep, open as a known wait of the sample."""
    with sample_wait():
        await _sleep(seconds)


def model_retry_config(
    model_name: str,
    max_retries: int | None,
    timeout: int | None,
    should_retry: "Callable[[BaseException], bool | RetryDecision]",
    before_retry: Callable[[BaseException], (Awaitable[None] | None)],
    log_model_retry: Callable[[str, RetryCallState], Awaitable[None] | None],
    sample_waits: bool = False,
    wait: WaitBaseT | None = None,
    live_overrides: bool = True,
    report_retry_wait: bool = True,
    qualified_model_name: str | None = None,
    attempts: ModelAttempts | None = None,
    record_attempt_wait: Callable[[float, float], None] = partial(
        add_sample_wait, completed=False
    ),
    is_auth_failure: Callable[[Exception], bool] | None = None,
    max_transient_retries: int | None = None,
    is_rate_limit: Callable[[BaseException], bool] | None = None,
) -> ModelRetryConfig:
    # like max_retries the field has no lower bound: a negative cap allows no
    # transient retries, as 0 does
    if max_transient_retries is not None:
        max_transient_retries = max(max_transient_retries, 0)

    # `model_name` is the bare provider model name and is display-oriented
    # (trace retry lines, the ctl retry_wait activity view keep showing it);
    # `qualified_model_name` is the full `provider/model` string that keys
    # the throughput registry (see design/model-throughput.md "Key
    # discipline"). When None (e.g. a bare ModelAPI used outside get_model),
    # retries/backoff simply go unattributed in the registry.
    #
    # retry for transient http errors:
    # - stop at the first applicable retry limit or timeout
    # - exponential backoff starting at 3 seconds (will wait 25 minutes
    #   on the 10th retry,then will wait no longer than 30 minutes on
    #   subsequent retries)
    #
    # `live_overrides` controls whether the stop condition reads the live
    # `inspect ctl config` max_retries/timeout overrides (see the stop
    # comment below). Batchers pass False for their admin-operation retry
    # loops (batch create/poll): those run with the launch config only,
    # because an exhausted admin-op retry fails every request riding the
    # batch — a fail-fast retune aimed at stuck generate calls shouldn't
    # convert one transient poll error into a whole-batch failure. The
    # incident lever still reaches batch-mode generates: each request's
    # retries run in `Model._generate`'s own (live) retry loop.
    #
    # `sample_waits` records the backoff sleep and each retried attempt as
    # known waits of the active sample (see design/working-time-concurrency.md).
    # Batchers leave it off: their admin-op loops run on a worker task that
    # inherits an arbitrary sample's context. A config with it on serves a
    # single retry loop, since the attempt start is kept here. `attempts`
    # holds the loop's attempts in flight as known work; a retried attempt
    # stops being work when it becomes a wait.

    async def on_before_sleep(rs: RetryCallState) -> None:
        # `report_retry_wait` gates the per-sample record rather than relying
        # on sample_active() alone: a batcher's admin-op retry loop runs on a
        # worker task that inherits the context of whichever sample first
        # triggered it (run_in_background → start_soon copies the spawning
        # context), so without the gate an admin-op backoff would stamp — and
        # never clear — a retry wait on an unrelated sample.
        if report_retry_wait:
            from inspect_ai.log._samples import report_active_sample_retry_wait

            report_active_sample_retry_wait(
                model_name,
                rs.attempt_number,
                rs.upcoming_sleep,
                qualified_model=qualified_model_name,
            )

        # scheduled backoff feeds the per-model throughput registry whenever
        # the model is known — including admin-op loops that opt out of the
        # per-sample record above (backoff is the model's regardless of
        # which sample, if any, it belongs to)
        if qualified_model_name is not None:
            from inspect_ai.model._throughput import record_retry_wait

            record_retry_wait(qualified_model_name, rs.upcoming_sleep)

        res = log_model_retry(model_name, rs)
        if res is not None:
            await res
        if not rs.outcome:
            return
        ex = rs.outcome.exception()
        if ex is None:
            return
        res = before_retry(ex)
        if res is not None:
            await res

    # resolve wait
    if wait is None:
        backoff = wait_exponential_jitter(
            **backoff_multiplier(3), max=(30 * 60), jitter=3
        )
        auth_failures = 0

        def default_wait(rs: RetryCallState) -> float:
            # Auth failures back off on their own count. The key hooks are asked again
            # only after this wait, so a long one delays the new key or outlasts it.
            nonlocal auth_failures
            ex = rs.outcome.exception() if rs.outcome else None
            if not (
                isinstance(ex, Exception) and is_auth_failure and is_auth_failure(ex)
            ):
                auth_failures = 0
                return backoff(rs)
            auth_failures += 1
            # With max_retries a call keeps its pace, so its retries outlast an outage.
            if generate_config_override("max_retries", max_retries) is None:
                rs = copy.copy(rs)
                rs.attempt_number = auth_failures
            return min(backoff(rs), AUTH_FAILURE_MAX_WAIT)

        wait = default_wait

    def _retry_predicate(rs: RetryCallState) -> bool:
        from inspect_ai.model._model import RetryDecision

        ex = rs.outcome.exception() if rs.outcome else None
        if ex is None:
            return False
        result = should_retry(ex)
        # with `is_rate_limit` the policy is `Model.should_retry`, which
        # returns a bool; `is_rate_limit` classifies its retries
        if (
            max_transient_retries is not None
            and is_rate_limit is not None
            and not isinstance(result, bool)
        ):
            raise RuntimeError(
                "max_transient_retries needs Model.should_retry() to return a "
                f"bool, not {type(result).__name__}. Return a RetryDecision from "
                "the model API's should_retry() instead."
            )
        if not result:
            return False
        if isinstance(result, RetryDecision):
            result._report(qualified_model_name)
            if result.kind == "rate_limit":
                return True
        if max_transient_retries is not None:
            # a boolean retry policy (`Model.should_retry`) says nothing of the
            # kind, so `is_rate_limit` tells rate limits apart
            if is_rate_limit is not None and is_rate_limit(ex):
                return True
            # Tenacity gives each call its own statistics, even for concurrent
            # calls to the same function.
            stats = rs.retry_object.statistics
            stats["transient_failures"] = stats.get("transient_failures", 0) + 1
        return True

    # The stop condition reads the live `inspect ctl config` overrides on
    # every post-attempt check (not just at decoration time) so a mid-flight
    # retune of max_retries/timeout reaches generate calls already inside
    # their retry loop — the provider-incident case — while an in-flight
    # attempt always drains first. max_retries counts retries, as documented:
    # N retries allow N+1 total attempts (0 = fail after the first attempt).
    # Timeout semantics match tenacity's stop_after_delay.
    def stop(retry_state: RetryCallState) -> bool:
        # tenacity retries TryAgain without asking the retry predicate, so
        # the transient count can't see it
        if max_transient_retries is not None and retry_state.outcome is not None:
            ex = retry_state.outcome.exception()
            if isinstance(ex, TryAgain):
                raise RuntimeError(
                    "max_transient_retries can't count a retry the model API asks "
                    "for by raising tenacity.TryAgain. Raise an error that the "
                    "API's should_retry() classifies instead."
                ) from ex
        if live_overrides:
            effective_max_retries = generate_config_override("max_retries", max_retries)
            effective_timeout = generate_config_override("timeout", timeout)
        else:
            effective_max_retries, effective_timeout = max_retries, timeout
        if (
            effective_max_retries is not None
            and retry_state.attempt_number > effective_max_retries
        ):
            return True
        if (
            max_transient_retries is not None
            and retry_state.retry_object.statistics.get("transient_failures", 0)
            > max_transient_retries
        ):
            return True
        if (
            effective_timeout is not None
            and retry_state.seconds_since_start is not None
            and retry_state.seconds_since_start - _time_apart_from_the_call()
            >= effective_timeout
        ):
            return True
        return False

    def _time_apart_from_the_call() -> float:
        # The time a person took to answer a sentinel sidecar's question
        # about the call, and the time its requests took to register the
        # sample with the sidecar. It is not the model call's own time, so
        # it doesn't count toward the timeout. It is zero outside an agent
        # call through a sidecar. Only `Model._generate`'s loop, which sets
        # `sample_waits`, runs inside such a call.
        if not sample_waits:
            return 0.0
        from inspect_ai._sentinel._sidecar._received import time_apart_from_the_call

        return time_apart_from_the_call()

    config: ModelRetryConfig = {
        "wait": wait,
        "retry": _retry_predicate,
        "before_sleep": on_before_sleep,
        "stop": stop,
    }

    if sample_waits:
        attempt_start = sample_clock()

        def before_attempt(rs: RetryCallState) -> None:
            nonlocal attempt_start
            attempt_start = sample_clock()

        # tenacity calls `after` only for an outcome the retry policy
        # classified as retryable (before the stop check), so this credits
        # every retried attempt, including the last one of a call that runs
        # out of retries
        def after_retryable_attempt(rs: RetryCallState) -> None:
            record_attempt_wait(attempt_start, sample_clock())
            if attempts is not None:
                attempts.retried()

        config["before"] = before_attempt
        config["after"] = after_retryable_attempt
        config["sleep"] = _sample_wait_sleep

    return config


def batch_admin_retry_config(
    model_name: str,
    config: "GenerateConfig",
    should_retry: "Callable[[BaseException], bool | RetryDecision]",
    qualified_model_name: str | None = None,
) -> ModelRetryConfig:
    """Retry config for a batcher's admin operations (batch create/poll).

    Encodes the batcher opt-out from the live `inspect ctl config` retry
    overrides (``live_overrides=False``): an exhausted admin-op retry fails
    every request riding the batch, so a fail-fast retune aimed at stuck
    generate calls must not convert one transient poll error into a
    whole-batch failure. Batch-mode generates still take live overrides in
    ``Model._generate``'s own retry loop. Batching providers must build their
    admin-op retry config through this helper rather than calling
    :func:`model_retry_config` directly, so a new batcher can't drop the
    opt-outs by copying a generate-path call site.

    Also opts out of the per-sample retry-wait record
    (``report_retry_wait=False``): the batch worker inherits an arbitrary
    sample's context, and an admin-op backoff is not that sample's wait
    (see the gate comment in :func:`model_retry_config`).

    Leaves out ``config.max_transient_retries``: batch mode doesn't apply it.
    """
    from functools import partial

    from inspect_ai.model._model import log_model_retry

    return model_retry_config(
        model_name,
        config.max_retries,
        config.timeout,
        should_retry,
        lambda ex: None,
        partial(log_model_retry, qualified_model_name=qualified_model_name),
        live_overrides=False,
        report_retry_wait=False,
        qualified_model_name=qualified_model_name,
    )
