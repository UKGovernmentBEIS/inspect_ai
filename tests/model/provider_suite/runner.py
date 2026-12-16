"""Run one suite test and assert its scenario's expected result.

Assertions use only public outcomes: the `ModelOutput` returned, the exception
raised, the retries reported through `report_http_retry` and their kind, and
(row 6) the number of requests the player received.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from typing import Any, NamedTuple

import anyio
import pytest

import inspect_ai.model._model as model_module
import inspect_ai.model._providers.util.hooks as hooks_module
from inspect_ai._util._async import tg_collect
from inspect_ai._util.retry import report_http_retry
from inspect_ai.model import (
    GenerateConfig,
    Model,
    ModelOutput,
    StreamEvent,
    StreamHandler,
    StreamTextEvent,
    get_model,
)

from .adapters import Adapter
from .fixtures import WIRES, Fixture, Mode, Wire
from .grpc_player import GrpcPlayer
from .player import HOLD_TIMEOUT, Delivery, Player, PlayerError
from .scenarios import Gap, GapCheck, SuiteTest, Variant

PROMPT = "Reply with a short greeting."

INSPECT_RETRIES = 3
"""Inspect's own retry budget per call, so a regression fails instead of looping."""


AnyPlayer = Player | GrpcPlayer


def player_for(wire: Wire, deliveries: list[Delivery]) -> AnyPlayer:
    """The player for `wire`: gRPC for a gRPC wire, HTTP otherwise."""
    if wire.grpc:
        return GrpcPlayer(wire, deliveries)
    return Player(wire, deliveries)


class Outcome(NamedTuple):
    """The parts of a `ModelOutput` a scenario compares."""

    completion: str
    stop_reason: str
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None


def outcome(output: ModelOutput) -> Outcome:
    usage = output.usage
    return Outcome(
        output.completion,
        output.stop_reason,
        usage.input_tokens if usage else None,
        usage.output_tokens if usage else None,
        usage.total_tokens if usage else None,
    )


def check_against_fixture(actual: Outcome, wire: Wire, fixture: Fixture) -> None:
    """Assert an output carries the fixture's text, stop reason and reported usage.

    The expected values are read from the fixture, not through the provider,
    so a decoding error cannot change both sides of a comparison. The total
    is checked only where the wire reports one.
    """
    wire_stop = wire.stop_reason(fixture)
    assert wire_stop is not None, f"{fixture.name} has no stop reason"
    usage = wire.usage(fixture)
    assert usage is not None, f"{fixture.name} reports no usage"
    expected = Outcome(
        wire.text(fixture),
        wire.stop_reasons[wire_stop],
        usage.input_tokens,
        usage.output_tokens,
        usage.total_tokens if usage.total_tokens is not None else actual.total_tokens,
    )
    assert actual == expected, f"{fixture.name}: got {actual}, expected {expected}"


@contextmanager
def recorded_retries(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record the kind of each retry reported through `report_http_retry`."""
    kinds: list[str] = []

    def record(kind: Any = "transient", *args: Any, **kwargs: Any) -> None:
        kinds.append(kind)
        report_http_retry(kind, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(model_module, "report_http_retry", record)
        patch.setattr(hooks_module, "report_http_retry", record)
        yield kinds


def model_for(
    adapter: Adapter, player: AnyPlayer, mode: Mode, variant: Variant | None
) -> Model:
    model_args = dict(adapter.model_args)
    model_args[adapter.stream_arg] = mode == "streamed"
    if variant == "inspect":
        model_args.update(adapter.no_sdk_retries)
    config = adapter.config.merge(
        GenerateConfig(max_retries=INSPECT_RETRIES, timeout=60)
    )
    return get_model(
        adapter.model,
        base_url=player.base_url + adapter.base_url_path,
        config=config,
        memoize=False,
        **model_args,
    )


def is_gap_failure(gap: Gap, ex: BaseException) -> bool:
    """Whether `ex` is the failure `gap` records: its type, raised in its origin."""
    if gap.raises is None or gap.origin is None:
        return False
    if not isinstance(ex, gap.raises) or isinstance(ex, PlayerError):
        return False
    module = _raising_module(ex)
    if module is None:
        return False
    return module == gap.origin or module.startswith(gap.origin + ".")


_FUTURE_PROPAGATION = frozenset(
    {
        ("asyncio.futures", "Future.__await__"),
        ("asyncio.futures", "Future.result"),
        ("asyncio.tasks", "Task.__step"),
        ("asyncio.tasks", "Task.__step_run_and_handle_result"),
        ("asyncio.tasks", "Task.__wakeup"),
    }
)
"""asyncio's pure-Python frames that re-raise an exception set on a Future."""


def _raising_module(ex: BaseException) -> str | None:
    """The module of the innermost traceback frame that raised `ex`.

    An exception set on asyncio's pure-Python Future (installed by
    `nest_asyncio` on Python 3.11) is re-raised from the Future's and Task's
    own frames, so those trailing frames are skipped: the code that awaited the
    future is the one that raised it. Any other asyncio frame keeps its origin.
    """
    frames = []
    tb = ex.__traceback__
    while tb is not None:
        frames.append(tb.tb_frame)
        tb = tb.tb_next
    while (
        len(frames) > 1
        and (
            str(frames[-1].f_globals.get("__name__", "")),
            frames[-1].f_code.co_qualname,
        )
        in _FUTURE_PROPAGATION
    ):
        frames.pop()
    return str(frames[-1].f_globals.get("__name__", "")) if frames else None


def named_check(test: SuiteTest, check: GapCheck, passed: bool, message: str) -> None:
    """Assert a result check a gap can name.

    When the test's gap names it, its failure ends the test as an expected
    failure, so callers run it after every hard check.
    """
    if passed:
        return
    if test.gap is not None and test.gap.check == check:
        pytest.xfail(f"gap: {test.gap.bug}: {message}")
    raise AssertionError(message)


async def generate(
    adapter: Adapter,
    mode: Mode,
    deliveries: list[Delivery],
    variant: Variant | None = None,
    calls: int = 1,
    gap: Gap | None = None,
    on_stream: list[StreamHandler] | None = None,
) -> tuple[list[ModelOutput], AnyPlayer]:
    """Serve `deliveries` and make `calls` concurrent generate calls.

    With `gap`, the failure it records ends the test as an expected failure.
    `on_stream` holds one stream handler per call.
    """
    handlers: list[StreamHandler | None] = (
        list(on_stream) if on_stream is not None else [None] * calls
    )
    assert len(handlers) == calls
    with pytest.MonkeyPatch.context() as patch:
        if variant == "inspect":
            for name, value in adapter.no_sdk_retries_env.items():
                patch.setenv(name, value)
        async with player_for(WIRES[adapter.wire], deliveries) as player:
            model = model_for(adapter, player, mode, variant)
            async with model:
                try:
                    outputs = await tg_collect(
                        [partial(model.generate, PROMPT, on_stream=h) for h in handlers]
                    )
                except Exception as ex:
                    # a problem the player saw explains the failure better
                    player.check()
                    if gap is not None and is_gap_failure(gap, ex):
                        pytest.xfail(f"gap: {gap.bug}")
                    raise
            player.check()
            return outputs, player


async def baseline(adapter: Adapter, mode: Mode, fixture: Fixture) -> Outcome:
    """The output the provider returns when served `fixture` alone.

    It is checked against the fixture before a scenario compares with it.
    """
    outputs, _ = await generate(adapter, mode, [Delivery(fixture)])
    result = outcome(outputs[0])
    check_against_fixture(result, WIRES[adapter.wire], fixture)
    return result


def prepare(adapter: Adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in adapter.env.items():
        monkeypatch.setenv(name, value)
    for name in adapter.unset_env:
        monkeypatch.delenv(name, raising=False)
    adapter.no_sdk_sleep(monkeypatch)


async def run(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare(test.adapter, monkeypatch)
    runner = _RUNNERS[test.scenario.name]
    await runner(test, monkeypatch)
    if test.gap is not None:
        pytest.fail(f"{test.id} passes: remove its gap entry ({test.gap.bug})")


async def _recover(
    test: SuiteTest,
    monkeypatch: pytest.MonkeyPatch,
    first: Delivery,
    kind: str | None,
) -> None:
    """Rows 1 to 5: serve `first`, then `ok`; expect the `ok` output after one retry."""
    assert test.ok is not None
    expected = await baseline(test.adapter, test.mode, test.ok)
    with recorded_retries(monkeypatch) as retries:
        outputs, _ = await generate(
            test.adapter,
            test.mode,
            [first, Delivery(test.ok)],
            test.variant,
            gap=test.gap,
        )
    assert outcome(outputs[0]) == expected
    reported = len(retries) == 1 and (kind is None or retries == [kind])
    expected_kind = kind or "any kind"
    named_check(
        test,
        "retry_reported",
        reported,
        f"expected one retry of {expected_kind} reported, got {retries}",
    )


async def _rate_limit(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    await _recover(test, monkeypatch, Delivery(test.fixture), "rate_limit")


async def _transient(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    await _recover(test, monkeypatch, Delivery(test.fixture), "transient")


async def _mid_stream_error(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    await _recover(test, monkeypatch, Delivery(test.fixture), "transient")


async def _connection_dropped(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    # the SDK retries a drop before any response; one cut part-way through
    # the body reaches Inspect once the SDK's retries are off
    if test.variant == "sdk":
        first = Delivery(None, fault="drop")
    else:
        first = Delivery(test.fixture, fault="cut")
    await _recover(test, monkeypatch, first, "transient")


async def _empty_stream(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    await _recover(test, monkeypatch, Delivery(test.fixture, fault="empty"), None)


async def _no_retry(
    test: SuiteTest, monkeypatch: pytest.MonkeyPatch, stop_reason: str
) -> ModelOutput:
    """Rows 7, 8 and 11: an output with `stop_reason`, no exception, no retry."""
    with recorded_retries(monkeypatch) as retries:
        outputs, player = await generate(
            test.adapter, test.mode, [Delivery(test.fixture)], gap=test.gap
        )
    assert outputs[0].stop_reason == stop_reason
    assert retries == []
    assert player.requests == 1
    return outputs[0]


async def _bad_request(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    async with player_for(WIRES[test.adapter.wire], [Delivery(test.fixture)]) as player:
        model = model_for(test.adapter, player, test.mode, None)
        async with model:
            with recorded_retries(monkeypatch) as retries:
                with pytest.raises(Exception):
                    await model.generate(PROMPT)
        player.check()
    assert player.requests == 1, f"{player.requests} requests reached the player"
    assert retries == []


async def _content_filter(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    await _no_retry(test, monkeypatch, "content_filter")


async def _model_length(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    output = await _no_retry(test, monkeypatch, "model_length")
    grpc = test.fixture.response.grpc
    rejected = (grpc is not None and grpc.status != "OK") or (
        test.fixture.response.status or 0
    ) >= 400
    if rejected:
        assert output.error is not None and output.error.strip()
    else:
        assert output.error is None


async def _schema_enforcement_failed(
    test: SuiteTest, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = await _no_retry(test, monkeypatch, "unknown")
    details = output.choices[0].stop_details
    assert details is not None
    assert details.type == "schema_enforcement_failed"
    assert output.error is not None
    assert output.error == details.explanation


async def _max_tokens(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    with recorded_retries(monkeypatch) as retries:
        outputs, _ = await generate(
            test.adapter, test.mode, [Delivery(test.fixture)], gap=test.gap
        )
    output = outputs[0]
    assert output.stop_reason == "max_tokens"
    assert output.error is None
    check_against_fixture(outcome(output), WIRES[test.adapter.wire], test.fixture)
    assert retries == []


class StreamBarrier:
    """Hold each streamed call at its first text delta until every call has one.

    Row 10 uses it so the concurrent responses are decoded at the same time:
    each call has started reading its stream, and none has finished, when
    the barrier opens, however the bytes arrive.

    Generation catches and logs a stream handler's exceptions, so a handler
    that waits too long records the failure instead, and `check()` reports
    it after the calls return.
    """

    def __init__(self, calls: int) -> None:
        self.calls = calls
        self.arrived = 0
        self.failures: list[str] = []
        self._open = anyio.Event()

    def check(self) -> None:
        """Assert every call reached the barrier and none waited too long."""
        assert not self.failures, "; ".join(self.failures)
        assert self.arrived == self.calls, (
            f"{self.arrived} of {self.calls} streams sent text"
        )

    def handlers(self) -> list[StreamHandler]:
        return [self._handler() for _ in range(self.calls)]

    def _handler(self) -> StreamHandler:
        waited = False

        async def on_stream(event: StreamEvent) -> None:
            nonlocal waited
            if waited or not isinstance(event, StreamTextEvent):
                return
            waited = True
            self.arrived += 1
            if self.arrived == self.calls:
                self._open.set()
            with anyio.move_on_after(HOLD_TIMEOUT):
                await self._open.wait()
            if not self._open.is_set():
                self.failures.append(
                    f"{self.arrived} of {self.calls} streams reached a text "
                    f"delta within {HOLD_TIMEOUT}s"
                )

        return on_stream


async def _concurrent(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    assert test.ok is not None
    expected_ok = await baseline(test.adapter, test.mode, test.ok)
    expected_max = await baseline(test.adapter, test.mode, test.fixture)
    assert expected_ok != expected_max, "the two fixtures must differ"
    barrier = StreamBarrier(2) if test.mode == "streamed" else None
    outputs, _ = await generate(
        test.adapter,
        test.mode,
        [Delivery(test.ok, hold=2), Delivery(test.fixture, hold=2)],
        calls=2,
        on_stream=barrier.handlers() if barrier else None,
    )
    if barrier is not None:
        barrier.check()
    actual = sorted((outcome(o) for o in outputs), key=repr)
    expected = sorted([expected_ok, expected_max], key=repr)
    assert actual == expected, f"concurrent outputs {actual}, expected {expected}"


_RUNNERS = {
    "rate_limit": _rate_limit,
    "transient": _transient,
    "mid_stream_error": _mid_stream_error,
    "connection_dropped": _connection_dropped,
    "empty_stream": _empty_stream,
    "bad_request": _bad_request,
    "content_filter": _content_filter,
    "model_length": _model_length,
    "max_tokens": _max_tokens,
    "concurrent": _concurrent,
    "schema_enforcement_failed": _schema_enforcement_failed,
}
