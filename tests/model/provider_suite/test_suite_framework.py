"""Tests of the provider suite's own guarantees: schema, player, matrix, capture."""

from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import grpc
import httpx
import pytest
from anthropic._streaming import SSEDecoder as AnthropicSSEDecoder
from openai._streaming import SSEDecoder as OpenAISSEDecoder
from test_helpers.utils import skip_if_trio

from inspect_ai.model import ModelOutput, StreamEvent, StreamHandler, StreamTextEvent

from . import capture as capture_module
from . import grpc_player as grpc_player_module
from . import player as player_module
from . import runner as runner_module
from .adapters import ADAPTERS
from .capture import _aws_events, _events, _GenaiSSEDecoder, capture
from .fixtures import (
    FIXTURES_DIR,
    WIRES,
    Fixture,
    FixtureError,
    Mode,
    Usage,
    load_fixture,
    load_fixtures,
)
from .grpc_player import EXECUTE_BATCH_ERROR, GrpcPlayer, _Handler, _Relay
from .matrix import DOES_NOT_APPLY, GAPS, MISSING
from .player import Delivery, Fault, Player, PlayerError, bypass_proxies
from .runner import (
    INSPECT_RETRIES,
    Outcome,
    baseline,
    generate,
    is_gap_failure,
    prepare,
    recorded_retries,
    run,
)
from .scenarios import (
    DoesNotApply,
    Gap,
    Missing,
    SuiteTest,
    check_matrix,
    main_ok,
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
        (
            {
                "mode": "streamed",
                "response": {
                    "status": 200,
                    "events": [{"message_type": "event", "data": {}}],
                },
            },
            "no message type",
        ),
        (
            {
                "wire": "bedrock-converse",
                "mode": "streamed",
                "response": {
                    "status": 200,
                    "events": [{"event": "messageStart", "data": {}}],
                },
            },
            "name their message type",
        ),
        (
            {
                "wire": "bedrock-converse",
                "mode": "streamed",
                "response": {
                    "status": 200,
                    "events": [
                        {"event": "messageStart", "message_type": "event", "data": []}
                    ],
                },
            },
            "JSON object",
        ),
        ({"extra_ok": True}, "only an ok fixture can be an extra ok"),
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


def _openai_streamed_ok() -> dict[str, Any]:
    path = Path(__file__).parent / "fixtures/openai-chat/ok.recorded.streamed.json"
    return dict(json.loads(path.read_text()))


def test_loader_accepts_an_extra_ok_beside_the_main_ok(tmp_path: Path) -> None:
    ok = _openai_streamed_ok()
    _write(tmp_path, "ok.a.streamed", ok)
    _write(tmp_path, "ok.b.streamed", ok | {"extra_ok": True})
    fixtures = load_fixtures(tmp_path)
    assert [f.extra_ok for f in fixtures] == [False, True]


def test_loader_refuses_an_extra_ok_without_the_main_ok(tmp_path: Path) -> None:
    _write(tmp_path, "ok.b.streamed", _openai_streamed_ok() | {"extra_ok": True})
    with pytest.raises(FixtureError, match="needs the openai-chat main ok"):
        load_fixtures(tmp_path)


def test_extra_ok_runs_only_in_rows_4_5_and_10() -> None:
    """The error rows keep the main `ok`, and every test keeps a distinct id."""
    fixtures = [f for f in load_fixtures() if not f.extra_ok]
    main = main_ok(fixtures, "openai-chat", "streamed")
    assert main is not None
    extra = main.model_copy(update={"name": "ok.extra.streamed", "extra_ok": True})
    before = [t for cell in plan(fixtures) for t in cell.tests]
    after = [t for cell in plan([*fixtures, extra]) for t in cell.tests]
    added = [t for t in after if t.id not in {b.id for b in before}]
    assert len({t.id for t in after}) == len(after)
    assert {t.id for t in before} <= {t.id for t in after}
    assert all(t.ok is extra for t in added)
    assert {(t.adapter.wire, t.scenario.number) for t in added} == {
        ("openai-chat", 4),
        ("openai-chat", 5),
        ("openai-chat", 10),
    }
    assert all(t.fixture is extra for t in added if t.scenario.number in (4, 5))
    assert all(t.fixture.case == "max_tokens" for t in added if t.scenario.number == 10)


def test_matrix_check_refuses_two_tests_with_one_id(tmp_path: Path) -> None:
    """A fixture name can make two row 10 pairs join to the same test id."""
    shutil.copytree(FIXTURES_DIR, tmp_path, dirs_exist_ok=True)
    wire = tmp_path / "google-genai"
    clash = wire / "max_tokens.recorded.streamed-ok.vertex_missing_index.streamed.json"
    clash.write_text((wire / "max_tokens.recorded.streamed.json").read_text())
    fixtures = load_fixtures(tmp_path)
    problems = check_matrix(plan(fixtures), fixtures, GAPS, MISSING, DOES_NOT_APPLY)
    test_id = (
        "google-concurrent-streamed-max_tokens.recorded.streamed"
        "-ok.vertex_missing_index.streamed"
    )
    assert problems == [f"{test_id}: 2 tests have this id"]


def test_committed_fixtures_load() -> None:
    fixtures = load_fixtures()
    assert {f.wire for f in fixtures} == set(WIRES)


@skip_if_trio
@pytest.mark.parametrize(
    "wire,path",
    [
        ("openai-chat", "/v1/models"),
        ("google-genai", "/v1beta/models/gemini-3.8-flash:countTokens"),
        ("google-genai", "/v1beta/models/a/b:generateContent"),
        ("bedrock-converse", "/model/amazon.nova-pro-v1:0/invoke"),
    ],
)
async def test_player_fails_request_to_other_endpoint(wire: str, path: str) -> None:
    async with Player(WIRES[wire], [Delivery(OPENAI_OK)]) as player:
        async with httpx.AsyncClient() as client:
            response = await client.post(player.base_url + path, json={})
        assert response.status_code == 404
    with pytest.raises(PlayerError, match=f"not a {wire} generate endpoint"):
        player.check()


@pytest.mark.parametrize(
    "wire,path",
    [
        ("google-genai", "/v1beta/models/gemini-3.8-flash:generateContent"),
        ("google-genai", "/v1beta/models/gemini-3.8-flash:streamGenerateContent"),
        ("bedrock-converse", "/model/amazon.nova-pro-v1%3A0/converse"),
        ("bedrock-converse", "/model/amazon.nova-pro-v1%3A0/converse-stream"),
    ],
)
def test_wire_accepts_its_generate_endpoints(wire: str, path: str) -> None:
    assert WIRES[wire].is_endpoint(path)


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
        (
            "openai-concurrent-streamed-max_tokens.recorded.streamed",
            {"raises": AssertionError, "origin": "openai"},
            "concurrent cannot record a 'exception' gap",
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


def _capture_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Credentials for every capture script, none of them real."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    prepare(ADAPTERS["bedrock"], monkeypatch)


def _capture_base_url(player: Player, wire: str) -> str:
    return player.base_url + ("/v1" if wire.startswith("openai") else "")


@skip_if_trio
@pytest.mark.parametrize(
    "wire,served_name",
    [
        (wire, f"ok.recorded.{mode}")
        for wire in ("openai-chat", "openai-responses", "anthropic-messages")
        for mode in ("streamed", "non_streamed")
    ]
    + [
        ("google-genai", "ok.recorded.streamed"),
        ("google-genai", "ok.recorded.non_streamed"),
        ("bedrock-converse", "ok.recorded.streamed"),
        ("bedrock-converse", "ok.recorded.non_streamed"),
        ("bedrock-converse", "max_tokens.documented.streamed"),
    ],
)
async def test_capture_stores_what_the_server_sent(
    wire: str, served_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture against the player round-trips the served fixture.

    The Anthropic non-streamed text has an emoji, so the round trip also
    checks that the capture is written as UTF-8, as the loader reads it.
    """
    _capture_env(monkeypatch)
    served = load_fixture(Path(__file__).parent / f"fixtures/{wire}/{served_name}.json")
    mode = served.modes[0]
    async with Player(WIRES[wire], [Delivery(served)]) as player:
        base_url = _capture_base_url(player, wire)
        path = await anyio.to_thread.run_sync(
            lambda: capture(
                wire,
                served.case,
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
    matches = [t for t in tests if t.id == test_id]
    assert len(matches) == 1, f"{len(matches)} tests have the id {test_id}"
    return matches[0]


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


def test_gap_origin_is_the_code_awaiting_a_python_future() -> None:
    """`nest_asyncio` installs asyncio's pure-Python Future on Python 3.11.

    That Future re-raises an exception set on it from asyncio's own frames.
    """
    python_future = vars(asyncio.futures)["_PyFuture"]

    async def awaiting() -> None:
        future = python_future()
        future.set_exception(_ProviderFailure())
        await future

    with pytest.raises(_ProviderFailure) as info:
        asyncio.run(awaiting())
    assert is_gap_failure(EXCEPTION_GAP, info.value)
    assert not is_gap_failure(replace(EXCEPTION_GAP, origin="asyncio"), info.value)


def test_gap_origin_keeps_an_error_asyncio_raises_itself() -> None:
    async def notify_without_lock() -> None:
        asyncio.Condition().notify()

    with pytest.raises(RuntimeError) as info:
        asyncio.run(notify_without_lock())
    gap = replace(EXCEPTION_GAP, raises=RuntimeError)
    assert not is_gap_failure(gap, info.value)
    assert is_gap_failure(replace(gap, origin="asyncio.locks"), info.value)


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
    """Each adapter and mode has a concurrent test, unless its fixture is missing."""
    tests = [t for cell in plan(load_fixtures()) for t in cell.tests]
    covered = {
        (t.adapter.name, t.mode) for t in tests if t.scenario.name == "concurrent"
    }
    missing = {(m.adapter, m.mode) for m in MISSING if m.scenario == "concurrent"}
    expected = {(a.name, mode) for a in ADAPTERS.values() for mode in a.modes}
    assert covered == expected - missing
    assert len(covered) == 14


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
        "grok-rate_limit-streamed-rate_limit.resource_exhausted.both-inspect",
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
    # gRPC reads its own pair first: an exclusion list without loopback
    monkeypatch.setenv("grpc_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("no_grpc_proxy", "example.com")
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
    "openai-responses": OpenAISSEDecoder,
    "anthropic-messages": AnthropicSSEDecoder,
    "google-genai": _GenaiSSEDecoder,
}


@pytest.mark.parametrize(
    "fixture",
    [f for f in load_fixtures() if f.response.events is not None],
    ids=lambda f: f"{f.wire}/{f.name}",
)
def test_capture_reads_back_every_committed_stream(fixture: Fixture) -> None:
    """Splitting a committed stream's served bytes gives back its events.

    An AWS event stream is split by botocore's own parser, which also checks
    each frame's CRCs.
    """
    _assert_reads_back(fixture)


def _assert_reads_back(fixture: Fixture) -> None:
    content = b"".join(fixture.encode_events())
    # unset optional fields are left out; `data` is kept, even when null
    stored = [
        {**e.model_dump(exclude_none=True), "data": e.data}
        for e in fixture.response.events or []
    ]
    if WIRES[fixture.wire].aws_event_stream:
        assert _aws_events(content) == stored
    else:
        assert _events(_DECODERS[fixture.wire](), content) == stored


def test_capture_reads_back_an_event_whose_data_is_null() -> None:
    fixture = Fixture.model_validate(
        _fixture(
            case="ok",
            mode="streamed",
            response={"status": 200, "events": [{"data": None}, {"data": "[DONE]"}]},
        )
    )
    _assert_reads_back(fixture)


def test_event_stream_exception_frame_raises_its_error_in_botocore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception frame is raised by botocore as an error of the frame's type."""
    from botocore.eventstream import EventStream
    from botocore.exceptions import EventStreamError
    from botocore.model import StructureShape
    from botocore.parsers import EventStreamJSONParser
    from botocore.session import get_session

    fixture = load_fixture(
        Path(__file__).parent
        / "fixtures/bedrock-converse/mid_stream_error.model_stream_error.streamed.json"
    )
    prepare(ADAPTERS["bedrock"], monkeypatch)
    model = get_session().get_service_model("bedrock-runtime")
    output = model.operation_model("ConverseStream").output_shape
    assert output is not None

    class _Raw:
        def stream(self) -> Iterator[bytes]:
            return iter(fixture.encode_events())

    shape = output.members["stream"]
    assert isinstance(shape, StructureShape)
    stream: EventStream[dict[str, Any]] = EventStream(
        _Raw(),
        shape,
        EventStreamJSONParser(),
        "ConverseStream",
    )
    seen: list[str] = []
    with pytest.raises(EventStreamError) as raised:
        for event in stream:
            seen.extend(event)
    assert seen == ["messageStart"] + ["contentBlockDelta"] * 3
    assert raised.value.response["Error"] == {
        "Code": "modelStreamErrorException",
        "Message": "A streaming error occurred. Retry your request.",
    }


@skip_if_trio
async def test_bedrock_retries_a_mid_stream_exception_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider reads the exception frame as a transient error and retries it.

    The suite's row 3 needs a streamed `ok` to recover with, which Bedrock
    has no fixture for yet, so this runs the error alone until Inspect's
    retries are spent.
    """
    from botocore.exceptions import ClientError
    from tenacity import RetryError

    adapter = ADAPTERS["bedrock"]
    prepare(adapter, monkeypatch)
    error = load_fixture(
        Path(__file__).parent
        / "fixtures/bedrock-converse/mid_stream_error.model_stream_error.streamed.json"
    )
    with recorded_retries(monkeypatch) as retries:
        with pytest.raises(RetryError) as raised:
            await generate(
                adapter,
                "streamed",
                [Delivery(error)] * (INSPECT_RETRIES + 1),
                variant="inspect",
            )
    last = raised.value.last_attempt.exception()
    assert isinstance(last, ClientError)
    assert last.response["Error"]["Code"] == "modelStreamErrorException"
    # every failure is classified, the last one included
    assert retries == ["transient"] * (INSPECT_RETRIES + 1)


@skip_if_trio
@pytest.mark.parametrize("mode", ["streamed", "non_streamed"])
@pytest.mark.parametrize(
    "wire", ["openai-chat", "openai-responses", "anthropic-messages", "google-genai"]
)
async def test_capture_refuses_a_response_that_is_not_utf8(
    wire: str, mode: Mode, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _capture_env(monkeypatch)
    served = load_fixture(
        Path(__file__).parent / f"fixtures/{wire}/ok.recorded.{mode}.json"
    )
    write_delivery = player_module._write_delivery

    replaced: list[bytes] = []

    async def invalid_utf8(writer: Any, wire_: Any, delivery: Delivery) -> None:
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
        await write_delivery(writer, wire_, delivery)

    monkeypatch.setattr(player_module, "_write_delivery", invalid_utf8)
    existing = tmp_path / wire / f"ok.recorded.{mode}.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")
    async with Player(WIRES[wire], [Delivery(served)]) as player:
        base_url = _capture_base_url(player, wire)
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


def _ok(wire: str, mode: Mode, payload: dict[str, Any]) -> Fixture:
    return Fixture.model_validate(
        _fixture(
            wire=wire,
            case="ok",
            mode=mode,
            response={"status": 200, "headers": {}, **payload},
        )
    )


@pytest.mark.parametrize("streamed", [False, True])
def test_openai_responses_usage_excludes_cached_tokens(streamed: bool) -> None:
    response = {
        "status": "completed",
        "output": [],
        "usage": {
            "input_tokens": 2048,
            "input_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 24},
            "output_tokens": 10,
            "total_tokens": 2058,
        },
    }
    payload: dict[str, Any] = (
        {
            "events": [
                {
                    "event": "response.completed",
                    "data": {"type": "response.completed", "response": response},
                }
            ]
        }
        if streamed
        else {"body": response}
    )
    fixture = _ok(
        "openai-responses", "streamed" if streamed else "non_streamed", payload
    )
    assert WIRES["openai-responses"].usage(fixture) == Usage(1024, 10, 2058)
    assert WIRES["openai-responses"].stop_reason(fixture) == "completed"


def test_google_usage_reads_as_inspect_counts_it() -> None:
    """Input leaves out the cached prompt and adds tool-use prompts; output adds thoughts."""
    usage = {
        "promptTokenCount": 2048,
        "cachedContentTokenCount": 1024,
        "toolUsePromptTokenCount": 5,
        "candidatesTokenCount": 10,
        "thoughtsTokenCount": 30,
        "totalTokenCount": 2093,
    }
    fixture = _ok("google-genai", "non_streamed", {"body": {"usageMetadata": usage}})
    assert WIRES["google-genai"].usage(fixture) == Usage(1029, 40, 2093)


@skip_if_trio
async def test_google_streamed_text_joins_fragments_as_inspect_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream's text fragments are concatenated; thoughts are left out."""
    recorded = Path(__file__).parent / "fixtures/google-genai"
    fixture = json.loads((recorded / "ok.recorded.streamed.json").read_text())
    first = fixture["response"]["events"][0]["data"]
    parts = first["candidates"][0]["content"]["parts"]
    text = parts[0]["text"]
    parts[:] = [
        {"text": "a thought", "thought": True},
        {"text": text[:5]},
        {"text": text[5:]},
    ]
    altered = load_fixture(_write(tmp_path, "ok.recorded.streamed", fixture))
    assert WIRES["google-genai"].text(altered) == text
    adapter = ADAPTERS["google"]
    prepare(adapter, monkeypatch)
    actual = await baseline(adapter, "streamed", altered)
    assert actual.completion == text


@skip_if_trio
async def test_bedrock_text_joins_blocks_as_inspect_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = Path(__file__).parent / "fixtures/bedrock-converse"
    fixture = json.loads((recorded / "ok.recorded.non_streamed.json").read_text())
    content = fixture["response"]["body"]["output"]["message"]["content"]
    content.append({"text": "A second block."})
    altered = load_fixture(_write(tmp_path, "ok.recorded.non_streamed", fixture))
    expected = content[0]["text"] + "\nA second block."
    assert WIRES["bedrock-converse"].text(altered) == expected
    adapter = ADAPTERS["bedrock"]
    prepare(adapter, monkeypatch)
    actual = await baseline(adapter, "non_streamed", altered)
    assert actual.completion == expected


def test_google_stream_refuses_text_after_a_signature() -> None:
    """Inspect would keep the later text as a second part; no capture has one."""
    recorded = Path(__file__).parent / "fixtures/google-genai"
    raw = json.loads((recorded / "ok.recorded.streamed.json").read_text())
    last = next(
        e["data"]
        for e in reversed(raw["response"]["events"])
        if isinstance(e["data"], dict) and e["data"].get("candidates")
    )
    parts = last["candidates"][0]["content"]["parts"]
    assert parts[-1].get("thoughtSignature") and not parts[-1]["text"]
    parts.append({"text": "second"})
    fixture = Fixture.model_validate(raw)
    with pytest.raises(ValueError, match="text after a signature"):
        WIRES["google-genai"].text(fixture)


def _bedrock_stream() -> dict[str, Any]:
    path = (
        Path(__file__).parent
        / "fixtures/bedrock-converse/max_tokens.documented.streamed.json"
    )
    raw: dict[str, Any] = json.loads(path.read_text())
    return raw


@skip_if_trio
async def test_bedrock_streamed_text_leaves_out_an_empty_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _bedrock_stream()
    events = raw["response"]["events"]
    for event in events:
        if event["event"] == "contentBlockDelta":
            event["data"]["contentBlockIndex"] = 1
    start = next(i for i, e in enumerate(events) if e["event"] == "contentBlockDelta")
    events.insert(
        start,
        {
            "event": "contentBlockDelta",
            "message_type": "event",
            "data": {"delta": {"text": ""}, "contentBlockIndex": 0},
        },
    )
    altered = load_fixture(_write(tmp_path, "max_tokens.documented.streamed", raw))
    assert WIRES["bedrock-converse"].text(altered) == " Title: The"
    adapter = ADAPTERS["bedrock"]
    prepare(adapter, monkeypatch)
    actual = await baseline(adapter, "streamed", altered)
    assert actual.completion == " Title: The"


def test_bedrock_stream_refuses_a_second_usage_report() -> None:
    """Inspect keeps the latest nonzero report; no capture has two."""
    raw = _bedrock_stream()
    raw["response"]["events"].append(
        {
            "event": "metadata",
            "message_type": "event",
            "data": {"usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}},
        }
    )
    fixture = Fixture.model_validate(raw)
    with pytest.raises(ValueError, match="more than one usage report"):
        WIRES["bedrock-converse"].usage(fixture)


@skip_if_trio
async def test_bedrock_preparation_ignores_an_ambient_default_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Botocore reads AWS_DEFAULT_PROFILE before AWS_PROFILE."""
    monkeypatch.setenv("AWS_DEFAULT_PROFILE", "a-developer-profile")
    fixture = load_fixture(
        Path(__file__).parent
        / "fixtures/bedrock-converse/ok.recorded.non_streamed.json"
    )
    adapter = ADAPTERS["bedrock"]
    prepare(adapter, monkeypatch)
    actual = await baseline(adapter, "non_streamed", fixture)
    assert actual.completion == WIRES["bedrock-converse"].text(fixture)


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
@pytest.mark.parametrize(
    "make_player,handler",
    [
        (lambda: Player(WIRES["openai-chat"], [Delivery(OPENAI_OK)]), "Player._handle"),
        (
            lambda: GrpcPlayer(WIRES["xai-grpc"], []),
            "GrpcPlayer._relay",
        ),
    ],
    ids=["http", "grpc"],
)
async def test_player_exit_closes_a_connection_accepted_before_it(
    make_player: Callable[[], Player | GrpcPlayer],
    handler: str,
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
        async with make_player() as player:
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
            if getattr(task.get_coro(), "__qualname__", "") == handler
        ]
    finally:
        client.close()


@skip_if_trio
async def test_grpc_player_exit_closes_a_connection_still_reaching_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit closes a provider connection whose relay is still connecting upstream."""
    loop = asyncio.get_running_loop()
    connecting = asyncio.Event()

    async def never_connects(*args: Any, **kwargs: Any) -> Any:
        connecting.set()
        await asyncio.Event().wait()

    client = socket.socket()
    client.setblocking(False)
    try:
        async with GrpcPlayer(WIRES["xai-grpc"], [Delivery(GROK_OK)]) as player:
            monkeypatch.setattr(asyncio, "open_connection", never_connects)
            port = int(player.base_url.rsplit(":", 1)[1])
            await loop.sock_connect(client, ("127.0.0.1", port))
            await asyncio.wait_for(connecting.wait(), 10)
        assert await asyncio.wait_for(loop.sock_recv(client, 1), 10) == b""
        player.check()
    finally:
        client.close()


@skip_if_trio
@pytest.mark.parametrize("failure", ["error", "cancelled"])
async def test_grpc_player_stops_its_server_when_entry_fails(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relay listener that fails or is cancelled at entry still stops the server."""
    # grpc.aio.server() returns this class; the stubs do not export it
    server_class: Any = importlib.import_module("grpc.aio._server").Server
    server_stop = server_class.stop
    stops: list[object] = []
    starting = asyncio.Event()

    async def stop(server: Any, grace: float | None) -> None:
        stops.append(server)
        await server_stop(server, grace)

    async def start_server(*args: Any, **kwargs: Any) -> Any:
        starting.set()
        if failure == "error":
            raise OSError("no port")
        await asyncio.Event().wait()

    monkeypatch.setattr(server_class, "stop", stop)
    monkeypatch.setattr(asyncio, "start_server", start_server)

    async def enter() -> None:
        async with GrpcPlayer(WIRES["xai-grpc"], []):
            pytest.fail("entry succeeded")

    task = asyncio.create_task(enter())
    await starting.wait()
    if failure == "cancelled":
        task.cancel()
    with pytest.raises(asyncio.CancelledError if failure == "cancelled" else OSError):
        await task
    assert len(stops) == 1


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
        base_url = _capture_base_url(player, wire)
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
        base_url = _capture_base_url(player, wire)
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


def _bedrock_validation_error(message: str) -> dict[str, Any]:
    return {
        "wire": "bedrock-converse",
        "case": "bad_request",
        "mode": "both",
        "source": {
            "kind": "documented",
            "date": "2026-12-04",
            "url": "https://example.com",
            "evidence": "test",
        },
        "response": {
            "status": 400,
            "headers": {
                "content-type": "application/json",
                "x-amzn-errortype": "ValidationException",
            },
            "body": {"message": message},
        },
    }


@skip_if_trio
@pytest.mark.parametrize(
    "wire,served,accepted",
    [
        ("google-genai", "google-genai/model_length.recorded.non_streamed.json", True),
        ("google-genai", "google-genai/bad_request.invalid_argument.both.json", False),
        (
            "bedrock-converse",
            _bedrock_validation_error("Input is too long for requested model."),
            True,
        ),
        (
            "bedrock-converse",
            _bedrock_validation_error(
                "The model returned the following errors: input length and "
                "`max_tokens` exceed context limit: 175116 + 32000 > 200000"
            ),
            True,
        ),
        (
            "bedrock-converse",
            "bedrock-converse/model_length.recorded.non_streamed.json",
            True,
        ),
        (
            "bedrock-converse",
            "bedrock-converse/bad_request.validation.both.json",
            False,
        ),
    ],
)
async def test_model_length_capture_takes_only_a_context_length_rejection(
    wire: str,
    served: str | dict[str, Any],
    accepted: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another validation error is refused and leaves the earlier capture."""
    _capture_env(monkeypatch)
    fixture = (
        load_fixture(_write(tmp_path / "served", "too_long", served))
        if isinstance(served, dict)
        else load_fixture(Path(__file__).parent / "fixtures" / served)
    )
    existing = tmp_path / wire / "model_length.recorded.non_streamed.json"
    existing.parent.mkdir()
    existing.write_text("previous capture")

    def model_length() -> Path:
        return capture(
            wire,
            "model_length",
            "non_streamed",
            base_url=player.base_url,
            context_tokens=10,
            directory=tmp_path,
        )

    async with Player(WIRES[wire], [Delivery(fixture)]) as player:
        if accepted:
            assert await anyio.to_thread.run_sync(model_length) == existing
        else:
            with pytest.raises(RuntimeError, match="not a rejection"):
                await anyio.to_thread.run_sync(model_length)
    player.check()
    if accepted:
        assert load_fixture(existing).response == fixture.response
    else:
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


GROK_FIXTURES = Path(__file__).parent / "fixtures/xai-grpc"
GROK_OK = load_fixture(GROK_FIXTURES / "ok.recorded.non_streamed.json")
GROK_STREAM = load_fixture(GROK_FIXTURES / "ok.recorded.streamed.json")


def _grok_fixture(mode: str = "both", **grpc_payload: Any) -> dict[str, Any]:
    return _fixture(
        wire="xai-grpc",
        mode=mode,
        response={"status": 200, "headers": {}, "grpc": grpc_payload},
    )


_CHUNK = {"outputs": [{"delta": {"content": "Hi"}}]}
_MESSAGE = {"outputs": [{"message": {"content": "Hi"}, "finishReason": "REASON_STOP"}]}


@pytest.mark.parametrize(
    "fixture,message",
    [
        (
            _fixture(
                response={"status": 200, "grpc": {"status": "UNAVAILABLE"}},
            ),
            "not a gRPC wire",
        ),
        (
            _fixture(wire="xai-grpc", response={"status": 503, "body": {}}),
            "payload is grpc",
        ),
        (
            _fixture(
                wire="xai-grpc",
                response={"status": 503, "grpc": {"status": "UNAVAILABLE"}},
            ),
            "HTTP status 200",
        ),
        (_grok_fixture(status="NO_SUCH_STATUS"), "unknown gRPC status"),
        (_grok_fixture(status="UNAVAILABLE", chunks=[_CHUNK]), "stream payload"),
        (
            _grok_fixture("non_streamed", status="UNAVAILABLE", chunks=[_CHUNK]),
            "stream payload",
        ),
        (_grok_fixture("streamed", message=_MESSAGE), "mode 'non_streamed'"),
        (
            _grok_fixture("non_streamed", status="UNAVAILABLE", message=_MESSAGE),
            "carries no message",
        ),
        (
            _grok_fixture("streamed", message=_MESSAGE, chunks=[_CHUNK]),
            "not both",
        ),
        (_grok_fixture("non_streamed"), "status OK has messages"),
        (
            _grok_fixture("streamed", chunks=[{"outputs": [{"no_such_field": 1}]}]),
            "does not parse",
        ),
        (
            _grok_fixture(status="UNAVAILABLE", trailers={"set-cookie": "a"}),
            "allowlist",
        ),
        (
            _fixture(
                wire="xai-grpc",
                response={
                    "status": 200,
                    "headers": {"x-request-id": "abc"},
                    "grpc": {"status": "UNAVAILABLE"},
                },
            ),
            "trailers-only",
        ),
        (
            _fixture(
                wire="xai-grpc",
                mode="streamed",
                response={
                    "status": 200,
                    "headers": {"x-request-id": "\u00e9"},
                    "grpc": {"chunks": [_CHUNK], "trailers": {"x-request-id": "a"}},
                },
            ),
            "non-ASCII",
        ),
    ],
)
def test_grpc_schema_refuses(
    tmp_path: Path, fixture: dict[str, Any], message: str
) -> None:
    path = _write(tmp_path, "fixture", fixture)
    with pytest.raises(FixtureError, match=message):
        load_fixture(path)


@pytest.mark.parametrize(
    "path",
    ["/xai_api.Chat/GetCompletion", "/xai_api.Chat/GetCompletionChunk"],
)
def test_grpc_wire_accepts_its_generate_methods(path: str) -> None:
    assert WIRES["xai-grpc"].is_endpoint(path)


async def _grpc_call(
    target: str, method: str, streamed: bool, timeout: float | None = None
) -> grpc.RpcError:
    """Call `method` on `target` with an empty request; return the error it fails with."""
    async with grpc.aio.insecure_channel(
        target, options=[("grpc.enable_retries", 0)]
    ) as channel:
        # untyped: no serializers, so requests and responses are bytes
        stream: Any = channel.unary_stream(method)
        unary: Any = channel.unary_unary(method)
        try:
            if streamed:
                async for _ in stream(b"", timeout=timeout):
                    pass
            else:
                await unary(b"", timeout=timeout)
        except grpc.RpcError as ex:
            return ex
    raise AssertionError(f"{method} succeeded")


@skip_if_trio
async def test_grpc_player_fails_request_to_other_method() -> None:
    async with GrpcPlayer(WIRES["xai-grpc"], [Delivery(GROK_OK)]) as player:
        error = await _grpc_call(
            player.base_url, "/xai_api.Tokenize/TokenizeText", streamed=False
        )
    assert error.code() == grpc.StatusCode.UNIMPLEMENTED
    with pytest.raises(PlayerError, match="not a xai-grpc generate endpoint"):
        player.check()


@skip_if_trio
async def test_grpc_player_fails_request_it_has_no_response_for() -> None:
    async with GrpcPlayer(WIRES["xai-grpc"], []) as player:
        await _grpc_call(player.base_url, "/xai_api.Chat/GetCompletion", False)
    with pytest.raises(PlayerError, match="request 1: no response"):
        player.check()


@skip_if_trio
async def test_grpc_player_fails_a_stream_served_to_a_non_streamed_call() -> None:
    async with GrpcPlayer(WIRES["xai-grpc"], [Delivery(GROK_STREAM)]) as player:
        await _grpc_call(player.base_url, "/xai_api.Chat/GetCompletion", False)
    with pytest.raises(PlayerError, match="served to a non-streamed call"):
        player.check()


@skip_if_trio
async def test_grpc_player_hold_not_met_reports_arrivals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player_module, "HOLD_TIMEOUT", 0.2)
    deliveries = [Delivery(GROK_OK, hold=2), Delivery(GROK_OK, hold=2)]
    async with GrpcPlayer(WIRES["xai-grpc"], deliveries) as player:
        await _grpc_call(player.base_url, "/xai_api.Chat/GetCompletion", False)
    with pytest.raises(PlayerError, match="held for 2 requests, but 1 arrived"):
        player.check()


@skip_if_trio
@pytest.mark.parametrize("fixture", [GROK_OK, GROK_STREAM], ids=lambda f: f.name)
@pytest.mark.parametrize("fault", ["drop", "cut"])
async def test_grpc_player_faults_close_the_connection(
    fixture: Fixture, fault: Fault
) -> None:
    """A dropped or cut connection fails the call as the client sees it."""
    streamed = fixture.response.grpc is not None and bool(fixture.response.grpc.chunks)
    method = "/xai_api.Chat/GetCompletion" + ("Chunk" if streamed else "")
    delivery = Delivery(None if fault == "drop" else fixture, fault=fault)
    async with GrpcPlayer(WIRES["xai-grpc"], [delivery]) as player:
        error = await _grpc_call(player.base_url, method, streamed)
    player.check()
    assert error.code() == grpc.StatusCode.UNAVAILABLE
    assert player.requests == 1


class _FailingAbort:
    """A servicer context whose status send fails, as on a closed connection."""

    def __init__(self, context: grpc.aio.ServicerContext) -> None:
        self._context = context

    def __getattr__(self, name: str) -> Any:
        return getattr(self._context, name)

    async def abort(self, *args: Any, **kwargs: Any) -> None:
        raise EXECUTE_BATCH_ERROR("Failed send_status_from_server")


@skip_if_trio
@pytest.mark.parametrize("dropped", [True, False], ids=["drop", "error"])
async def test_grpc_player_expects_a_failed_status_send_only_after_a_drop(
    dropped: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A status send that fails after a drop is not a player failure; elsewhere it is."""
    serve = GrpcPlayer.serve

    async def failing_abort(
        player: GrpcPlayer, method: str, context: Any, write: Any
    ) -> bytes | None:
        failing: Any = _FailingAbort(context)
        return await serve(player, method, failing, write)

    monkeypatch.setattr(GrpcPlayer, "serve", failing_abort)
    transient = load_fixture(GROK_FIXTURES / "transient.unavailable.both.json")
    delivery = Delivery(None, fault="drop") if dropped else Delivery(transient)
    async with GrpcPlayer(WIRES["xai-grpc"], [delivery]) as player:
        # with the status unsent and the connection open, only a deadline ends it
        await _grpc_call(player.base_url, "/xai_api.Chat/GetCompletion", False, 2)
    if dropped:
        player.check()
    else:
        with pytest.raises(PlayerError, match="ExecuteBatchError"):
            player.check()


@skip_if_trio
async def test_grpc_player_exit_waits_for_the_calls_it_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit returns only once gRPC has finished each call the server took.

    The server's stop can return while a call whose connection has closed is
    still finishing. gRPC completes that call's operations later, in an event
    loop the test has closed, and the next test that uses gRPC fails with
    "Event loop is closed".
    """
    server_class: Any = importlib.import_module("grpc.aio._server").Server
    server_stop = server_class.stop
    stopped = asyncio.Event()
    started = asyncio.Event()
    finished: list[str] = []

    async def stop(server: Any, grace: float | None) -> None:
        await server_stop(server, grace)
        stopped.set()

    async def held(
        player: GrpcPlayer, method: str, context: Any, write: Any
    ) -> bytes | None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            # the call is still finishing after the server's stop returns
            await stopped.wait()
            await asyncio.sleep(0.1)
            finished.append(method)
        return None

    monkeypatch.setattr(server_class, "stop", stop)
    monkeypatch.setattr(GrpcPlayer, "serve", held)
    method = "/xai_api.Chat/GetCompletion"
    async with GrpcPlayer(WIRES["xai-grpc"], [Delivery(GROK_OK)]) as player:
        call = asyncio.create_task(_grpc_call(player.base_url, method, False))
        await started.wait()
    assert finished == [method]
    assert (await call).code() == grpc.StatusCode.UNAVAILABLE
    player.check()


@skip_if_trio
async def test_grpc_player_refuses_a_grpc_without_its_call_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gRPC release that renames the call task fails the player, not a later test."""
    async with GrpcPlayer(WIRES["xai-grpc"], []) as player:
        # only the call sees the rename: exit still waits for the call task
        with monkeypatch.context() as renamed:
            renamed.setattr(grpc_player_module, "_RPC_COROUTINE", "renamed")
            await _grpc_call(player.base_url, "/xai_api.Chat/GetCompletion", False)
    with pytest.raises(PlayerError, match="cannot wait for the call"):
        player.check()


@skip_if_trio
@pytest.mark.parametrize("outcome", ["cancelled-fails", "cancelled-sent", "fails"])
async def test_grpc_player_handler_cancelled_mid_send_waits_for_the_send(
    outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler that gRPC cancels while it sends ends only after the send.

    gRPC cancels the handler when the client goes away. A send the handler
    stops waiting for still completes later, in the event loop it was started
    in, which may have closed by then. Once cancelled, the handler raises the
    cancellation whatever the send's outcome; a send that fails without a
    cancel is the player's own failure.
    """
    cancel = outcome != "fails"
    sending = asyncio.Event()
    release = asyncio.Event()

    class _Context:
        async def write(self, message: bytes) -> None:
            sending.set()
            await release.wait()
            if outcome != "cancelled-sent":
                raise EXECUTE_BATCH_ERROR("Failed send_message")

    async def serve(
        player: GrpcPlayer, method: str, context: Any, write: Any
    ) -> bytes | None:
        await write(b"message")
        return None

    monkeypatch.setattr(GrpcPlayer, "serve", serve)
    player = GrpcPlayer(WIRES["xai-grpc"], [])
    details: Any = SimpleNamespace(method="/xai_api.Chat/GetCompletionChunk")
    handler: Any = _Handler(player).service(details)
    task = asyncio.create_task(handler.unary_stream(b"", _Context()))
    await sending.wait()
    if cancel:
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert not done
    release.set()
    with pytest.raises(asyncio.CancelledError if cancel else EXECUTE_BATCH_ERROR):
        await task
    failed = [error for error in player.errors if "the player failed" in error]
    assert len(failed) == (0 if cancel else 1)


@skip_if_trio
@pytest.mark.parametrize("delivery", ["ok", "empty"])
async def test_grpc_player_handler_cancelled_mid_metadata_waits_for_the_send(
    delivery: str,
) -> None:
    """The player's own metadata send also ends before a cancelled handler does."""
    sending = asyncio.Event()
    release = asyncio.Event()

    class _Context:
        async def send_initial_metadata(self, metadata: Any) -> None:
            sending.set()
            await release.wait()

    if delivery == "ok":
        served, method = Delivery(GROK_OK), "/xai_api.Chat/GetCompletion"
    else:
        served = Delivery(GROK_STREAM, fault="empty")
        method = "/xai_api.Chat/GetCompletionChunk"
    details: Any = SimpleNamespace(method=method)
    handler: Any = _Handler(GrpcPlayer(WIRES["xai-grpc"], [served])).service(details)
    call = handler.unary_unary if delivery == "ok" else handler.unary_stream
    task = asyncio.create_task(call(b"", _Context()))
    await sending.wait()
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=0.5)
    assert not done
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task


class _Written:
    """A stand-in for the provider's connection that keeps what is written."""

    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data


def _frame(frame_type: int, stream_id: int, payload: bytes) -> bytes:
    return (
        len(payload).to_bytes(3, "big")
        + bytes([frame_type, 0])
        + stream_id.to_bytes(4, "big")
        + payload
    )


def test_grpc_relay_cut_stops_part_way_through_the_data() -> None:
    """The cut counts only response DATA payload; other frames pass whole."""
    written = _Written()
    client: Any = written
    relay = _Relay(client, client)
    relay.cut(5)
    headers = _frame(0x1, 1, b"hdrs")
    settings = _frame(0x4, 0, b"")
    first = _frame(0x0, 1, b"abc")
    second = _frame(0x0, 1, b"defgh")
    assert relay._send(headers) and relay._send(settings) and relay._send(first)
    assert not relay._send(second)
    assert written.data == headers + settings + first + second[: 9 + 2]


def test_xai_usage_reads_as_inspect_counts_it() -> None:
    """Usage leaves cached tokens out of input and counts uncounted reasoning as output."""
    message = {
        "outputs": [{"message": {"content": "Hi"}, "finishReason": "REASON_STOP"}],
        "usage": {
            "promptTokens": 200,
            "cachedPromptTextTokens": 128,
            "completionTokens": 2,
            "reasoningTokens": 170,
            "totalTokens": 372,
        },
    }
    fixture = Fixture.model_validate(
        _grok_fixture("non_streamed", message=message) | {"case": "ok"}
    )
    assert WIRES["xai-grpc"].usage(fixture) == Usage(72, 172, 372)
    assert WIRES["xai-grpc"].stop_reason(fixture) == "REASON_STOP"


def test_xai_streamed_text_joins_the_chunks_first_output() -> None:
    chunks = [
        {"outputs": [{"delta": {"content": "Hel"}}]},
        {"outputs": [{"index": 1, "delta": {"content": "other"}}]},
        {"outputs": [{"delta": {"content": "lo"}, "finishReason": "REASON_STOP"}]},
    ]
    fixture = Fixture.model_validate(
        _grok_fixture("streamed", chunks=chunks) | {"case": "ok"}
    )
    assert WIRES["xai-grpc"].text(fixture) == "Hello"


@skip_if_trio
@pytest.mark.parametrize(
    "served_name",
    [
        "ok.recorded.streamed",
        "ok.recorded.non_streamed",
        "max_tokens.recorded.streamed",
        "bad_request.recorded.non_streamed",
        "model_length.recorded.non_streamed",
    ],
)
async def test_grpc_capture_stores_what_the_server_sent(
    served_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    served = load_fixture(GROK_FIXTURES / f"{served_name}.json")
    # only model_length sends a long prompt; the other cases keep the default
    # size, which gRPC's 4 MB message limit would refuse if they sent it
    context_tokens = 10 if served.case == "model_length" else 1_100_000
    async with GrpcPlayer(WIRES["xai-grpc"], [Delivery(served)]) as player:
        base_url = player.base_url
        path = await anyio.to_thread.run_sync(
            lambda: capture(
                "xai-grpc",
                served.case,
                served.modes[0],
                base_url=base_url,
                context_tokens=context_tokens,
                directory=tmp_path,
                today=date(2026, 12, 7),
            )
        )
    player.check()
    captured = load_fixture(path)
    assert captured.source.kind == "recorded"
    assert captured.response == served.response


def test_capture_refuses_a_bad_request_on_a_wire_without_a_trigger(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="not captured on request"):
        capture("openai-chat", "bad_request", "non_streamed", directory=tmp_path)
