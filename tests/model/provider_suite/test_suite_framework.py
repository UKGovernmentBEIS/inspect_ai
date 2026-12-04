"""Tests of the provider suite's own guarantees: schema, player, matrix, capture."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from anthropic._streaming import SSEDecoder as AnthropicSSEDecoder
from openai._streaming import SSEDecoder as OpenAISSEDecoder
from test_helpers.utils import skip_if_trio

from inspect_ai.model import ModelOutput, StreamEvent, StreamHandler, StreamTextEvent

from . import capture as capture_module
from . import player as player_module
from . import runner as runner_module
from .adapters import ADAPTERS
from .capture import _events, capture
from .fixtures import (
    WIRES,
    Fixture,
    FixtureError,
    Mode,
    Usage,
    load_fixture,
    load_fixtures,
)
from .player import Delivery, Player, PlayerError, bypass_proxies
from .runner import Outcome, baseline, prepare, run
from .scenarios import (
    DoesNotApply,
    Gap,
    Missing,
    SuiteTest,
    check_matrix,
    plan,
)

OPENAI_OK = load_fixture(
    Path(__file__).parent / "fixtures/openai-chat/ok.recorded.non_streamed.json"
)


def _fixture(**overrides: Any) -> dict[str, Any]:
    fixture: dict[str, Any] = {
        "wire": "openai-chat",
        "case": "transient",
        "mode": "both",
        "source": {
            "kind": "documented",
            "date": "2026-12-03",
            "url": "https://example.com",
            "evidence": "test",
        },
        "response": {"status": 503, "headers": {}, "body": {"error": {}}},
    }
    fixture.update(overrides)
    return fixture


def _write(directory: Path, name: str, fixture: dict[str, Any]) -> Path:
    path = directory / fixture.get("wire", "openai-chat") / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fixture))
    return path


@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"extra": 1}, "extra"),
        ({"wire": "no-such-wire"}, "unknown wire"),
        ({"case": "no_such_case"}, "case"),
        (
            {"response": {"status": 503, "headers": {"set-cookie": "a"}, "body": {}}},
            "allowlist",
        ),
        (
            {"response": {"status": 503, "headers": {"Retry-After": "1"}, "body": {}}},
            "lowercase",
        ),
        (
            {"response": {"status": 503, "body": {}, "text": "x"}},
            "exactly one",
        ),
        (
            {"mode": "both", "response": {"status": 200, "events": [{"data": {}}]}},
            "stream payload",
        ),
        (
            {"response": {"status": 503, "headers": {"x-request-id": "Ā"}, "body": {}}},
            "non-ASCII",
        ),
        ({"case": "model_length", "mode": "streamed"}, "no scenario runs"),
        ({"case": "bad_request", "mode": "streamed"}, "no scenario runs"),
        (
            {
                "mode": "streamed",
                "response": {"status": 200, "events": [{"event": "x", "data": {}}]},
            },
            "no event name",
        ),
    ],
)
def test_schema_refuses(
    tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    path = _write(tmp_path, "fixture", _fixture(**overrides))
    with pytest.raises(FixtureError, match=message):
        load_fixture(path)


def test_schema_refuses_fixture_in_another_wires_directory(tmp_path: Path) -> None:
    path = tmp_path / "anthropic-messages" / "fixture.json"
    path.parent.mkdir()
    path.write_text(json.dumps(_fixture()))
    with pytest.raises(FixtureError, match="belongs in"):
        load_fixture(path)


def test_loader_refuses_second_ok(tmp_path: Path) -> None:
    ok = json.loads(
        (
            Path(__file__).parent / "fixtures/openai-chat/ok.recorded.streamed.json"
        ).read_text()
    )
    _write(tmp_path, "ok.a.streamed", ok)
    _write(tmp_path, "ok.b.streamed", ok)
    with pytest.raises(FixtureError, match="two ok fixtures"):
        load_fixtures(tmp_path)


def test_committed_fixtures_load() -> None:
    fixtures = load_fixtures()
    assert {f.wire for f in fixtures} == {"openai-chat", "anthropic-messages"}


@skip_if_trio
async def test_player_fails_request_to_other_endpoint() -> None:
    async with Player(WIRES["openai-chat"], [Delivery(OPENAI_OK)]) as player:
        async with httpx.AsyncClient() as client:
            response = await client.post(player.base_url + "/v1/models", json={})
        assert response.status_code == 404
    with pytest.raises(PlayerError, match="not a openai-chat generate endpoint"):
        player.check()


@skip_if_trio
async def test_player_fails_request_it_has_no_response_for() -> None:
    async with Player(WIRES["openai-chat"], [Delivery(OPENAI_OK)]) as player:
        async with httpx.AsyncClient() as client:
            url = player.base_url + "/v1/chat/completions"
            assert (await client.post(url, json={})).status_code == 200
            assert (await client.post(url, json={})).status_code == 404
    assert player.requests == 2
    with pytest.raises(PlayerError, match="request 2: no response"):
        player.check()


@skip_if_trio
async def test_player_hold_not_met_reports_arrivals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player_module, "HOLD_TIMEOUT", 0.2)
    deliveries = [Delivery(OPENAI_OK, hold=2), Delivery(OPENAI_OK, hold=2)]
    async with Player(WIRES["openai-chat"], deliveries) as player:
        async with httpx.AsyncClient() as client:
            with pytest.raises(httpx.RemoteProtocolError):
                await client.post(player.base_url + "/v1/chat/completions", json={})
    with pytest.raises(PlayerError, match="held for 2 requests, but 1 arrived"):
        player.check()


def test_matrix_check_reports_each_problem() -> None:
    fixtures = load_fixtures()
    cells = plan(fixtures)
    # a cell whose scenario has no delivery variants, so "inspect" names no test
    runnable = next(
        c
        for c in cells
        if c.tests
        and c.scenario.variants == (None,)
        and "exception" in c.scenario.gap_kinds
    )
    test = runnable.tests[0]
    empty = next(c for c in cells if not c.tests)
    problems = check_matrix(
        cells,
        fixtures,
        gaps=[
            Gap(
                runnable.adapter.name,
                runnable.scenario.name,
                runnable.mode,
                test.fixture.name,
                "inspect",
                "bug",
                raises=AssertionError,
                origin="anthropic",
            ),
            Gap(
                "openai",
                "rate_limit",
                "streamed",
                "no.such.fixture",
                None,
                "bug",
                raises=AssertionError,
                origin="anthropic",
            ),
        ],
        missing=[
            Missing(runnable.adapter.name, runnable.scenario.name, runnable.mode, "x"),
            Missing("no-such-adapter", "rate_limit", "streamed", "x"),
            Missing("openai", "no_such_scenario", "streamed", "x"),
        ],
        does_not_apply=[],
    )
    text = "\n".join(problems)
    assert "not a runnable test of its cell" in text
    assert "unknown fixture 'no.such.fixture'" in text
    assert "has a runnable test, so it is not missing" in text
    assert "unknown adapter 'no-such-adapter'" in text
    assert "unknown scenario 'no_such_scenario'" in text
    empty_key = f"{empty.adapter.name}/{empty.scenario.name}/{empty.mode}"
    assert f"{empty_key}: no runnable test and no entry" in text


def _gap_on(test_id: str, **kind: Any) -> Gap:
    test = _suite_test(test_id)
    return Gap(
        test.adapter.name,
        test.scenario.name,
        test.mode,
        test.fixture.name,
        test.variant,
        "bug",
        **kind,
    )


@pytest.mark.parametrize(
    "test_id,kind,message",
    [
        (
            "openai-bad_request-non_streamed-bad_request.service_tier.both",
            {"raises": AssertionError, "origin": "openai"},
            "bad_request cannot record a 'exception' gap",
        ),
        (
            "openai-max_tokens-non_streamed-max_tokens.recorded.non_streamed",
            {"check": "retry_reported"},
            "max_tokens cannot record a 'retry_reported' gap",
        ),
    ],
)
def test_matrix_check_refuses_a_gap_its_row_cannot_record(
    test_id: str, kind: dict[str, Any], message: str
) -> None:
    fixtures = load_fixtures()
    problems = check_matrix(
        plan(fixtures), fixtures, [_gap_on(test_id, **kind)], [], []
    )
    assert any(message in problem for problem in problems), problems


def test_matrix_check_refuses_duplicate_entries() -> None:
    fixtures = load_fixtures()
    cells = plan(fixtures)
    empty = next(c for c in cells if not c.tests)
    key = (empty.adapter.name, empty.scenario.name, empty.mode)
    gap = _gap_on(RATE_LIMIT, raises=AssertionError, origin="openai")
    problems = check_matrix(
        cells,
        fixtures,
        [gap, replace(gap, bug="another bug")],
        [Missing(*key, "x"), Missing(*key, "y")],
        [],
    )
    text = "\n".join(problems)
    assert "the test has another gap entry" in text
    assert "the cell has another missing entry" in text


def test_every_adapter_wire_exists() -> None:
    assert all(adapter.wire in WIRES for adapter in ADAPTERS.values())


@skip_if_trio
@pytest.mark.parametrize("wire", ["openai-chat", "anthropic-messages"])
@pytest.mark.parametrize("mode", ["streamed", "non_streamed"])
async def test_capture_stores_what_the_server_sent(
    wire: str, mode: Mode, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture against the player round-trips the served fixture.

    The Anthropic non-streamed text has an emoji, so the round trip also
    checks that the capture is written as UTF-8, as the loader reads it.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    served = load_fixture(
        Path(__file__).parent / f"fixtures/{wire}/ok.recorded.{mode}.json"
    )
    async with Player(WIRES[wire], [Delivery(served)]) as player:
        base_url = player.base_url + ("/v1" if wire == "openai-chat" else "")
        path = await anyio.to_thread.run_sync(
            lambda: capture(
                wire,
                "ok",
                mode,
                base_url=base_url,
                directory=tmp_path,
                today=date(2026, 12, 3),
            )
        )
    player.check()
    captured = load_fixture(path)
    assert captured.source.kind == "recorded"
    assert captured.mode == mode
    # framing headers the player adds (content-length, transfer-encoding,
    # connection) are not kept
    assert captured.response == served.response


def _suite_test(test_id: str) -> SuiteTest:
    tests = [t for cell in plan(load_fixtures()) for t in cell.tests]
    return next(t for t in tests if t.id == test_id)


class _ProviderFailure(Exception):
    pass


def _fail_in_provider() -> None:
    raise _ProviderFailure("the provider failed")


def _fail_call_under_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the call under test (not the baseline) raise `_ProviderFailure` here."""
    model_for = runner_module.model_for

    def failing(adapter: Any, player: Any, mode: Any, variant: Any) -> Any:
        model = model_for(adapter, player, mode, variant)
        if variant is not None:

            async def generate(*args: Any, **kwargs: Any) -> Any:
                _fail_in_provider()

            monkeypatch.setattr(model, "generate", generate)
        return model

    monkeypatch.setattr(runner_module, "model_for", failing)


RATE_LIMIT = "openai-rate_limit-streamed-rate_limit.slow_down.both-inspect"
EXCEPTION_GAP = Gap(
    "openai",
    "rate_limit",
    "streamed",
    "rate_limit.slow_down.both",
    "inspect",
    "bug",
    raises=_ProviderFailure,
    origin=__name__,
)


@skip_if_trio
async def test_gap_expects_only_its_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _fail_call_under_test(monkeypatch)
    test = replace(_suite_test(RATE_LIMIT), gap=EXCEPTION_GAP)
    with pytest.raises(pytest.xfail.Exception):
        await run(test, monkeypatch)


@skip_if_trio
async def test_gap_fails_on_a_failure_from_another_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_call_under_test(monkeypatch)
    gap = replace(EXCEPTION_GAP, origin="openai")
    with pytest.raises(_ProviderFailure):
        await run(replace(_suite_test(RATE_LIMIT), gap=gap), monkeypatch)


@skip_if_trio
async def test_gap_fails_on_a_failure_before_the_call_under_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a baseline that fails (here, served a 400) is not the gap's failure
    _fail_call_under_test(monkeypatch)
    bad_request = next(
        f
        for f in load_fixtures()
        if f.wire == "openai-chat" and f.case == "bad_request"
    )
    test = replace(_suite_test(RATE_LIMIT), ok=bad_request, gap=EXCEPTION_GAP)
    with pytest.raises(BaseException) as info:
        await run(test, monkeypatch)
    assert not isinstance(info.value, pytest.xfail.Exception)


class _OtherFailure(Exception):
    pass


def _fail_concurrent_calls(
    monkeypatch: pytest.MonkeyPatch, failures: list[type[Exception]]
) -> None:
    """Make concurrent call `i` raise `failures[i]` here, before either awaits.

    Neither call awaits, so both fail before the task group cancels either.
    """
    model_for = runner_module.model_for

    def failing(adapter: Any, player: Any, mode: Any, variant: Any) -> Any:
        model = model_for(adapter, player, mode, variant)
        calls: list[int] = []

        async def generate(*args: Any, **kwargs: Any) -> Any:
            index = len(calls)
            calls.append(index)
            raise failures[index]("the provider failed")

        monkeypatch.setattr(model, "generate", generate)
        return model

    monkeypatch.setattr(runner_module, "model_for", failing)


@skip_if_trio
async def test_gap_fails_when_a_concurrent_call_fails_another_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the first call fails as the gap records, the second does not
    _fail_concurrent_calls(monkeypatch, [_ProviderFailure, _OtherFailure])
    # BaseException, so an expected failure (xfail) is caught and fails below
    with pytest.raises(BaseException) as info:
        await runner_module.generate(
            ADAPTERS["openai"], "streamed", [], calls=2, gap=EXCEPTION_GAP
        )
    assert isinstance(info.value, ExceptionGroup), repr(info.value)
    assert [type(ex) for ex in info.value.exceptions] == [
        _ProviderFailure,
        _OtherFailure,
    ]


@skip_if_trio
async def test_gap_expects_concurrent_calls_that_all_fail_its_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_concurrent_calls(monkeypatch, [_ProviderFailure, _ProviderFailure])
    with pytest.raises(pytest.xfail.Exception):
        await runner_module.generate(
            ADAPTERS["openai"], "streamed", [], calls=2, gap=EXCEPTION_GAP
        )


@skip_if_trio
async def test_gap_on_a_passing_test_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    test = replace(_suite_test(RATE_LIMIT), gap=EXCEPTION_GAP)
    with pytest.raises(pytest.fail.Exception, match="remove its gap entry"):
        await run(test, monkeypatch)


def _alter_outputs(
    monkeypatch: pytest.MonkeyPatch, alter: Callable[[ModelOutput, int], None]
) -> None:
    """Pass every output of the provider through `alter(output, calls)`."""
    generate = runner_module.generate

    async def altered(*args: Any, **kwargs: Any) -> Any:
        outputs, player = await generate(*args, **kwargs)
        for output in outputs:
            alter(output, kwargs.get("calls", 1))
        return outputs, player

    monkeypatch.setattr(runner_module, "generate", altered)


def _erase_normal_text(output: ModelOutput, calls: int) -> None:
    if output.stop_reason == "stop":
        output.completion = ""


@skip_if_trio
@pytest.mark.parametrize(
    "test_id",
    [
        RATE_LIMIT,
        "anthropic-transient-non_streamed-transient.overloaded.both-inspect",
        "openai-concurrent-streamed-max_tokens.recorded.streamed",
        "anthropic-concurrent-non_streamed-max_tokens.recorded.non_streamed",
    ],
)
async def test_consistently_wrong_normal_output_fails(
    test_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _alter_outputs(monkeypatch, _erase_normal_text)
    with pytest.raises(AssertionError, match="ok.recorded"):
        await run(_suite_test(test_id), monkeypatch)


def _concurrent_ids() -> list[str]:
    tests = [t for cell in plan(load_fixtures()) for t in cell.tests]
    return [t.id for t in tests if t.scenario.name == "concurrent"]


def test_every_adapter_and_mode_has_a_concurrent_test() -> None:
    assert len(_concurrent_ids()) == 6


@skip_if_trio
@pytest.mark.parametrize("test_id", _concurrent_ids())
async def test_concurrent_checks_total_tokens(
    test_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bump_concurrent_total(output: ModelOutput, calls: int) -> None:
        if calls > 1:
            assert output.usage is not None
            output.usage.total_tokens += 1

    _alter_outputs(monkeypatch, bump_concurrent_total)
    with pytest.raises(AssertionError):
        await run(_suite_test(test_id), monkeypatch)


@skip_if_trio
@pytest.mark.parametrize(
    "test_id",
    [
        "openai-rate_limit-streamed-rate_limit.slow_down.both-inspect",
        "openai-api-rate_limit-streamed-rate_limit.slow_down.both-inspect",
        "anthropic-rate_limit-streamed-rate_limit.documented.both-inspect",
    ],
)
async def test_player_requests_bypass_configured_proxies(
    test_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
        monkeypatch.setenv(name.lower(), "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    bypass_proxies(monkeypatch)
    await run(_suite_test(test_id), monkeypatch)


@skip_if_trio
async def test_model_length_capture_refuses_another_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    rate_limit = load_fixture(
        Path(__file__).parent / "fixtures/openai-chat/rate_limit.slow_down.both.json"
    )
    existing = tmp_path / "openai-chat/model_length.recorded.non_streamed.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")
    async with Player(WIRES["openai-chat"], [Delivery(rate_limit)]) as player:
        with pytest.raises(RuntimeError, match="not a rejection"):
            await anyio.to_thread.run_sync(
                lambda: capture(
                    "openai-chat",
                    "model_length",
                    "non_streamed",
                    base_url=player.base_url + "/v1",
                    directory=tmp_path,
                )
            )
    player.check()
    assert existing.read_text() == "previous capture"


@pytest.mark.parametrize("decoder", [OpenAISSEDecoder, AnthropicSSEDecoder])
def test_capture_refuses_json_string_event(decoder: Any) -> None:
    with pytest.raises(ValueError, match="JSON string"):
        _events(decoder(), b'data: "a string"\n\n')


_DECODERS: dict[str, Callable[[], Any]] = {
    "openai-chat": OpenAISSEDecoder,
    "anthropic-messages": AnthropicSSEDecoder,
}


@pytest.mark.parametrize(
    "fixture",
    [f for f in load_fixtures() if f.response.events is not None],
    ids=lambda f: f"{f.wire}/{f.name}",
)
def test_capture_reads_back_every_committed_stream(fixture: Fixture) -> None:
    """Splitting a committed stream's served bytes gives back its events."""
    content = b"".join(fixture.encode_events())
    stored = [
        {"data": e.data} if e.event is None else {"event": e.event, "data": e.data}
        for e in fixture.response.events or []
    ]
    assert _events(_DECODERS[fixture.wire](), content) == stored


@skip_if_trio
@pytest.mark.parametrize("mode", ["streamed", "non_streamed"])
@pytest.mark.parametrize("wire", ["openai-chat", "anthropic-messages"])
async def test_capture_refuses_a_response_that_is_not_utf8(
    wire: str, mode: Mode, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    served = load_fixture(
        Path(__file__).parent / f"fixtures/{wire}/ok.recorded.{mode}.json"
    )
    write_delivery = player_module._write_delivery

    replaced: list[bytes] = []

    async def invalid_utf8(writer: Any, delivery: Delivery) -> None:
        # the text's first character, in the body, becomes a lone byte
        assert delivery.fixture is not None
        first = WIRES[wire].text(delivery.fixture)[0].encode()
        assert len(first) == 1
        target = b'"' + first
        original = writer.write

        def write(data: bytes) -> None:
            if replaced or target not in data or data.startswith(b"HTTP/"):
                original(data)
                return
            replaced.append(data)
            original(data.replace(target, b'"\xff', 1))

        writer.write = write
        await write_delivery(writer, delivery)

    monkeypatch.setattr(player_module, "_write_delivery", invalid_utf8)
    existing = tmp_path / wire / f"ok.recorded.{mode}.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")
    async with Player(WIRES[wire], [Delivery(served)]) as player:
        base_url = player.base_url + ("/v1" if wire == "openai-chat" else "")
        with pytest.raises(ValueError, match="not valid UTF-8"):
            await anyio.to_thread.run_sync(
                lambda: capture(wire, "ok", mode, base_url=base_url, directory=tmp_path)
            )
    player.check()
    assert replaced, "the served text was not altered"
    assert existing.read_text() == "previous capture"


@pytest.mark.parametrize("streamed", [False, True])
def test_openai_usage_excludes_cached_tokens(streamed: bool) -> None:
    usage = {
        "prompt_tokens": 2048,
        "completion_tokens": 10,
        "prompt_tokens_details": {"cached_tokens": 1024},
    }
    payload: dict[str, Any] = (
        {"events": [{"data": {"choices": [], "usage": usage}}, {"data": "[DONE]"}]}
        if streamed
        else {"body": {"choices": [], "usage": usage}}
    )
    fixture = Fixture.model_validate(
        _fixture(
            case="ok",
            mode="streamed" if streamed else "non_streamed",
            response={"status": 200, "headers": {}, **payload},
        )
    )
    assert WIRES["openai-chat"].usage(fixture) == Usage(1024, 10)


_DELETE = object()


@skip_if_trio
@pytest.mark.parametrize("final,expected", [(27, 27), (None, 13), (_DELETE, 13)])
async def test_anthropic_usage_takes_the_final_input_count(
    final: object, expected: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = Path(__file__).parent / "fixtures/anthropic-messages"
    fixture = json.loads((recorded / "ok.recorded.streamed.json").read_text())
    for event in fixture["response"]["events"]:
        data = event.get("data")
        if isinstance(data, dict) and data.get("type") == "message_start":
            assert data["message"]["usage"]["input_tokens"] == 13
        if isinstance(data, dict) and data.get("type") == "message_delta":
            if final is _DELETE:
                del data["usage"]["input_tokens"]
            else:
                data["usage"]["input_tokens"] = final
    altered = load_fixture(_write(tmp_path, "ok.recorded.streamed", fixture))
    assert WIRES["anthropic-messages"].usage(altered) == Usage(expected, 16)
    adapter = ADAPTERS["anthropic"]
    prepare(adapter, monkeypatch)
    actual = await baseline(adapter, "streamed", altered)
    assert actual.input_tokens == expected


RETRY_GAP = Gap(
    "openai",
    "rate_limit",
    "streamed",
    "rate_limit.slow_down.both",
    "inspect",
    "bug",
    check="retry_reported",
)


@contextmanager
def _no_retry_reports(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    yield []


def test_gap_names_an_exception_or_a_check() -> None:
    cases: list[dict[str, Any]] = [
        {},
        {"raises": AssertionError},
        {"raises": AssertionError, "origin": "x", "check": "retry_reported"},
    ]
    for fields in cases:
        with pytest.raises(ValueError, match="either an exception"):
            Gap("openai", "rate_limit", "streamed", "f", None, "bug", **fields)


@skip_if_trio
async def test_check_gap_expects_a_missing_retry_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_module, "recorded_retries", _no_retry_reports)
    test = replace(_suite_test(RATE_LIMIT), gap=RETRY_GAP)
    with pytest.raises(pytest.xfail.Exception, match="expected one retry"):
        await run(test, monkeypatch)


@skip_if_trio
async def test_missing_retry_report_fails_without_a_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_module, "recorded_retries", _no_retry_reports)
    with pytest.raises(AssertionError, match="expected one retry"):
        await run(_suite_test(RATE_LIMIT), monkeypatch)


@skip_if_trio
async def test_check_gap_keeps_the_output_check_hard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def other_baseline(*args: Any) -> Outcome:
        return Outcome("something else", "stop", 1, 1, 2)

    monkeypatch.setattr(runner_module, "recorded_retries", _no_retry_reports)
    monkeypatch.setattr(runner_module, "baseline", other_baseline)
    test = replace(_suite_test(RATE_LIMIT), gap=RETRY_GAP)
    with pytest.raises(AssertionError) as info:
        await run(test, monkeypatch)
    assert "expected one retry" not in str(info.value)


@skip_if_trio
async def test_check_gap_fails_on_an_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_request = next(
        f
        for f in load_fixtures()
        if f.wire == "openai-chat" and f.case == "bad_request"
    )
    test = replace(_suite_test(RATE_LIMIT), ok=bad_request, gap=RETRY_GAP)
    with pytest.raises(BaseException) as info:
        await run(test, monkeypatch)
    assert not isinstance(info.value, pytest.xfail.Exception)


@skip_if_trio
async def test_check_gap_on_a_passing_test_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test = replace(_suite_test(RATE_LIMIT), gap=RETRY_GAP)
    with pytest.raises(pytest.fail.Exception, match="remove its gap entry"):
        await run(test, monkeypatch)


@skip_if_trio
@pytest.mark.parametrize(
    "field,change",
    [
        ("completion", "1 2 3 4 6 "),
        ("input_tokens", 1),
        ("output_tokens", 1),
        ("total_tokens", 1),
    ],
)
async def test_max_tokens_checks_text_and_usage_against_the_fixture(
    field: str, change: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    generate = runner_module.generate

    async def altered(*args: Any, **kwargs: Any) -> Any:
        outputs, player = await generate(*args, **kwargs)
        output = outputs[0]
        if field == "completion":
            output.completion = change
        else:
            assert output.usage is not None
            setattr(output.usage, field, getattr(output.usage, field) + change)
        return outputs, player

    monkeypatch.setattr(runner_module, "generate", altered)
    test = _suite_test(
        "openai-max_tokens-non_streamed-max_tokens.recorded.non_streamed"
    )
    with pytest.raises(AssertionError):
        await run(test, monkeypatch)


@skip_if_trio
async def test_player_records_its_own_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*args: Any) -> None:
        raise RuntimeError("cannot encode")

    monkeypatch.setattr(player_module, "_write_delivery", broken)
    async with Player(WIRES["openai-chat"], [Delivery(OPENAI_OK)]) as player:
        async with httpx.AsyncClient() as client:
            with pytest.raises(httpx.RemoteProtocolError):
                await client.post(player.base_url + "/v1/chat/completions", json={})
    with pytest.raises(PlayerError, match="the player failed: RuntimeError"):
        player.check()


class _HeldClose:
    """Hold each player connection's close until `release` is set.

    `closing` is set when a close starts, `exiting` when the player's exit
    closes the server (releasing the connection with `release_on_exit`), and
    `closed` records the writer and server close waits that finish.
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, release_on_exit: bool = False
    ) -> None:
        self.closing = asyncio.Event()
        self.release = asyncio.Event()
        self.exiting = asyncio.Event()
        self.closed: list[str] = []
        writer_wait_closed = asyncio.StreamWriter.wait_closed
        server_close = asyncio.Server.close
        server_wait_closed = asyncio.Server.wait_closed

        async def held(writer: asyncio.StreamWriter) -> None:
            self.closing.set()
            await self.release.wait()
            await writer_wait_closed(writer)
            self.closed.append("writer")

        def close(server: asyncio.Server) -> None:
            self.exiting.set()
            if release_on_exit:
                self.release.set()
            server_close(server)

        async def wait_closed(server: asyncio.Server) -> None:
            await server_wait_closed(server)
            self.closed.append("server")

        monkeypatch.setattr(asyncio.StreamWriter, "wait_closed", held)
        monkeypatch.setattr(asyncio.Server, "close", close)
        monkeypatch.setattr(asyncio.Server, "wait_closed", wait_closed)

    async def serve_one(self, player: Player) -> None:
        async with httpx.AsyncClient() as client:
            await client.post(player.base_url + "/v1/chat/completions", json={})
        await self.closing.wait()


@skip_if_trio
async def test_player_exit_joins_a_connection_still_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldClose(monkeypatch, release_on_exit=True)
    async with Player(WIRES["openai-chat"], [Delivery(OPENAI_OK)]) as player:
        await held.serve_one(player)
    assert held.closed == ["writer", "server"]
    player.check()


@skip_if_trio
async def test_player_finishes_its_cleanup_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldClose(monkeypatch)

    async def serve() -> None:
        async with Player(WIRES["openai-chat"], [Delivery(OPENAI_OK)]) as player:
            await held.serve_one(player)

    task = asyncio.create_task(serve())
    await held.exiting.wait()
    task.cancel()
    held.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert held.closed == ["writer", "server"]


@skip_if_trio
async def test_player_exit_closes_a_connection_accepted_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection whose callback is still queued when exit starts is closed.

    The connection's `connection_made` is held, then queued behind the
    server's close, as when the loop accepts it just before the player
    exits. The task owning the player is cancelled during exit.
    """
    loop = asyncio.get_running_loop()
    connection_made = asyncio.StreamReaderProtocol.connection_made
    server_close = asyncio.Server.close
    held: list[tuple[asyncio.StreamReaderProtocol, asyncio.BaseTransport]] = []
    arrived = asyncio.Event()
    leave = asyncio.Event()
    owner: asyncio.Task[None] | None = None

    def held_made(
        protocol: asyncio.StreamReaderProtocol, transport: asyncio.BaseTransport
    ) -> None:
        held.append((protocol, transport))
        arrived.set()

    def close(server: asyncio.Server) -> None:
        server_close(server)
        for protocol, transport in held:
            loop.call_soon(connection_made, protocol, transport)
        assert owner is not None
        owner.cancel()

    monkeypatch.setattr(asyncio.Server, "close", close)
    monkeypatch.setattr(asyncio.StreamReaderProtocol, "connection_made", held_made)
    client = socket.socket()
    client.setblocking(False)

    async def serve() -> None:
        async with Player(WIRES["openai-chat"], [Delivery(OPENAI_OK)]) as player:
            port = int(player.base_url.rsplit(":", 1)[1])
            await loop.sock_connect(client, ("127.0.0.1", port))
            await arrived.wait()
            await leave.wait()

    try:
        owner = asyncio.create_task(serve())
        await arrived.wait()
        leave.set()
        done, _ = await asyncio.wait({owner}, timeout=10)
        if not done:
            # free the stuck exit so the test can fail rather than hang
            held[0][1].close()
            await asyncio.wait({owner})
            pytest.fail("the player's exit waited for the queued connection")
        assert owner.cancelled()
        assert held[0][1].is_closing()
        assert await loop.sock_recv(client, 1) == b""
        assert not [
            task
            for task in asyncio.all_tasks()
            if getattr(task.get_coro(), "__qualname__", "") == "Player._handle"
        ]
    finally:
        client.close()


@skip_if_trio
@pytest.mark.parametrize(
    "wire,case,served,message",
    [
        (
            "openai-chat",
            "max_tokens",
            "openai-chat/ok.recorded.non_streamed.json",
            "ended with 'stop'",
        ),
        (
            "anthropic-messages",
            "ok",
            "anthropic-messages/content_filter.refusal.non_streamed.json",
            "ended with 'refusal'",
        ),
    ],
)
async def test_capture_refuses_another_stop_reason(
    wire: str,
    case: str,
    served: str,
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    fixture = load_fixture(Path(__file__).parent / "fixtures" / served)
    existing = tmp_path / wire / f"{case}.recorded.non_streamed.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")
    async with Player(WIRES[wire], [Delivery(fixture)]) as player:
        base_url = player.base_url + ("/v1" if wire == "openai-chat" else "")
        with pytest.raises(RuntimeError, match=message):
            await anyio.to_thread.run_sync(
                lambda: capture(
                    wire, case, "non_streamed", base_url=base_url, directory=tmp_path
                )
            )
    player.check()
    assert existing.read_text() == "previous capture"


@skip_if_trio
async def test_capture_refuses_a_stream_cut_inside_its_usage_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text and stop reason arrived, but the SDK drops the cut usage event."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    served = load_fixture(
        Path(__file__).parent / "fixtures/openai-chat/ok.recorded.streamed.json"
    )
    encode_events = Fixture.encode_events

    def cut_in_usage(fixture: Fixture) -> list[bytes]:
        chunks = encode_events(fixture)
        usage = next(i for i, c in enumerate(chunks) if b'"prompt_tokens"' in c)
        return [*chunks[:usage], chunks[usage][: len(chunks[usage]) // 2]]

    monkeypatch.setattr(Fixture, "encode_events", cut_in_usage)
    existing = tmp_path / "openai-chat/ok.recorded.streamed.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")
    async with Player(WIRES["openai-chat"], [Delivery(served)]) as player:
        with pytest.raises(RuntimeError, match="reports no usage"):
            await anyio.to_thread.run_sync(
                lambda: capture(
                    "openai-chat",
                    "ok",
                    "streamed",
                    base_url=player.base_url + "/v1",
                    directory=tmp_path,
                )
            )
    player.check()
    assert existing.read_text() == "previous capture"


def _two_text_blocks(mode: Mode) -> tuple[dict[str, Any], str]:
    """The recorded Anthropic `ok` with two text blocks, and its expected text.

    The streamed one's first block also starts with text, before its deltas.
    """
    path = (
        Path(__file__).parent / f"fixtures/anthropic-messages/ok.recorded.{mode}.json"
    )
    fixture = json.loads(path.read_text())
    if mode == "non_streamed":
        fixture["response"]["body"]["content"] = [
            {"type": "text", "text": "first"},
            {"type": "text", "text": "second"},
        ]
        return fixture, "first\nsecond"
    events: list[dict[str, Any]] = []
    first = ""
    for event in fixture["response"]["events"]:
        data = event["data"]
        if data.get("type") == "content_block_start":
            data["content_block"]["text"] = "Start: "
            first += "Start: "
        if data.get("type") == "content_block_delta":
            first += data["delta"]["text"]
        events.append(event)
        if data.get("type") == "content_block_stop":
            second: list[dict[str, Any]] = [
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "text_delta", "text": "second"},
                },
                {"type": "content_block_stop", "index": 1},
            ]
            events.extend({"event": d["type"], "data": d} for d in second)
    fixture["response"]["events"] = events
    return fixture, f"{first}\nsecond"


@skip_if_trio
@pytest.mark.parametrize("mode", ["streamed", "non_streamed"])
async def test_anthropic_text_joins_blocks_as_inspect_does(
    mode: Mode, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, expected = _two_text_blocks(mode)
    fixture = load_fixture(_write(tmp_path, f"ok.recorded.{mode}", raw))
    assert WIRES["anthropic-messages"].text(fixture) == expected
    adapter = ADAPTERS["anthropic"]
    prepare(adapter, monkeypatch)
    actual = await baseline(adapter, mode, fixture)
    assert actual.completion == expected


@skip_if_trio
@pytest.mark.parametrize(
    "wire,served",
    [
        ("openai-chat", "openai-chat/model_length.recorded.non_streamed.json"),
        (
            "anthropic-messages",
            "anthropic-messages/model_length.recorded.non_streamed.json",
        ),
    ],
)
async def test_model_length_capture_refuses_the_error_body_with_a_200(
    wire: str, served: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    raw = json.loads((Path(__file__).parent / "fixtures" / served).read_text())
    raw["response"]["status"] = 200
    fixture = load_fixture(_write(tmp_path / "served", "model_length.ok", raw))
    existing = tmp_path / wire / "model_length.recorded.non_streamed.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")
    async with Player(WIRES[wire], [Delivery(fixture)]) as player:
        base_url = player.base_url + ("/v1" if wire == "openai-chat" else "")
        with pytest.raises(RuntimeError, match="got HTTP 200"):
            await anyio.to_thread.run_sync(
                lambda: capture(
                    wire,
                    "model_length",
                    "non_streamed",
                    base_url=base_url,
                    directory=tmp_path,
                )
            )
    player.check()
    assert existing.read_text() == "previous capture"


@skip_if_trio
async def test_capture_refuses_a_payload_it_cannot_store_as_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An escaped lone surrogate is valid JSON but has no UTF-8 encoding."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    path = Path(__file__).parent / "fixtures/openai-chat/ok.recorded.non_streamed.json"
    raw = json.loads(path.read_text())
    raw["response"]["body"]["choices"][0]["message"]["content"] += "\ud800"
    served = load_fixture(_write(tmp_path / "served", "ok.recorded.non_streamed", raw))
    existing = tmp_path / "openai-chat/ok.recorded.non_streamed.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")
    async with Player(WIRES["openai-chat"], [Delivery(served)]) as player:
        with pytest.raises(ValueError, match="cannot be stored as UTF-8"):
            await anyio.to_thread.run_sync(
                lambda: capture(
                    "openai-chat",
                    "ok",
                    "non_streamed",
                    base_url=player.base_url + "/v1",
                    directory=tmp_path,
                )
            )
    player.check()
    assert existing.read_text() == "previous capture"


def test_capture_refuses_a_mode_no_scenario_runs_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_request(*args: Any) -> Any:
        raise AssertionError("a request was sent")

    monkeypatch.setitem(capture_module.CAPTURES, "openai-chat", no_request)
    with pytest.raises(ValueError, match="no scenario runs"):
        capture("openai-chat", "model_length", "streamed", directory=tmp_path)
    assert not any(tmp_path.iterdir())


def _share_openai_stream_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every Chat Completions stream accumulate into the newest one's state.

    Correct for one stream at a time; wrong when two are decoded at once.
    """
    from openai.lib.streaming.chat import ChatCompletionStreamState

    import inspect_ai.model._openai as openai_module

    state_class = ChatCompletionStreamState
    current: dict[str, Any] = {}

    class Shared:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            current["state"] = state_class(*args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(current["state"], name)

    monkeypatch.setattr(openai_module, "ChatCompletionStreamState", Shared)


def _share_anthropic_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every Messages stream accumulate into the newest one's snapshot.

    Correct for one stream at a time; wrong when two are decoded at once.
    """
    import anthropic.lib.streaming._messages as messages_module

    accumulate = messages_module.accumulate_event
    current: dict[str, Any] = {}

    def shared(*, event: Any, current_snapshot: Any, **kwargs: Any) -> Any:
        if event.type == "message_start":
            current["snapshot"] = None
        current["snapshot"] = accumulate(
            event=event, current_snapshot=current.get("snapshot"), **kwargs
        )
        return current["snapshot"]

    monkeypatch.setattr(messages_module, "accumulate_event", shared)


@skip_if_trio
@pytest.mark.parametrize(
    "test_id,share",
    [
        (
            "openai-concurrent-streamed-max_tokens.recorded.streamed",
            _share_openai_stream_state,
        ),
        (
            "openai-api-concurrent-streamed-max_tokens.recorded.streamed",
            _share_openai_stream_state,
        ),
        (
            "anthropic-concurrent-streamed-max_tokens.recorded.streamed",
            _share_anthropic_snapshot,
        ),
    ],
)
async def test_concurrent_streams_overlap(
    test_id: str,
    share: Callable[[pytest.MonkeyPatch], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decoder state shared between streams fails row 10, not the baselines."""
    share(monkeypatch)
    with pytest.raises(AssertionError, match="concurrent outputs"):
        await run(_suite_test(test_id), monkeypatch)


@skip_if_trio
async def test_concurrent_fails_when_a_stream_arrives_after_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A barrier timeout fails row 10 even though the other stream arrives later.

    The second call's first text delta is held until the first call's barrier
    wait has timed out, so the streams are never decoded at the same time.
    """
    monkeypatch.setattr(runner_module, "HOLD_TIMEOUT", 0.2)
    handlers = runner_module.StreamBarrier.handlers
    timed_out = anyio.Event()

    def late_second(barrier: runner_module.StreamBarrier) -> list[StreamHandler]:
        first, second = handlers(barrier)
        reached: set[int] = set()

        def wrap(index: int, inner: StreamHandler) -> StreamHandler:
            async def on_stream(event: StreamEvent) -> None:
                if not isinstance(event, StreamTextEvent) or index in reached:
                    await inner(event)
                    return
                reached.add(index)
                if index == 1:
                    await timed_out.wait()
                    await inner(event)
                    return
                try:
                    await inner(event)
                finally:
                    timed_out.set()

            return on_stream

        return [wrap(0, first), wrap(1, second)]

    monkeypatch.setattr(runner_module.StreamBarrier, "handlers", late_second)
    test = _suite_test("openai-concurrent-streamed-max_tokens.recorded.streamed")
    with pytest.raises(AssertionError, match="1 of 2 streams reached a text delta"):
        await run(test, monkeypatch)


@pytest.mark.parametrize("mode", ["streamed", None])
def test_matrix_check_refuses_a_gap_on_a_cell_that_does_not_apply(
    mode: Mode | None,
) -> None:
    fixtures = load_fixtures()
    cells = plan(fixtures)
    test = _suite_test(RATE_LIMIT)
    gap = replace(EXCEPTION_GAP, raises=AssertionError, origin="openai")
    assert (gap.fixture, gap.variant) == (test.fixture.name, test.variant)
    problems = check_matrix(
        cells,
        fixtures,
        gaps=[gap],
        missing=[],
        does_not_apply=[DoesNotApply("openai", "rate_limit", mode, "test")],
    )
    assert any("also recorded as does not apply" in p for p in problems)
