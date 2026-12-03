"""Tests of the provider suite's own guarantees: schema, player, matrix, capture."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from test_helpers.utils import skip_if_trio

from . import player as player_module
from .adapters import ADAPTERS
from .capture import capture
from .fixtures import WIRES, FixtureError, Mode, load_fixture, load_fixtures
from .player import Delivery, Player, PlayerError
from .scenarios import Gap, Missing, check_matrix, plan

OPENAI_OK = load_fixture(
    Path(__file__).parent / "fixtures/openai-chat/ok.documented.non_streamed.json"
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
            Path(__file__).parent / "fixtures/openai-chat/ok.documented.streamed.json"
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
    runnable = next(c for c in cells if c.tests and c.scenario.variants == (None,))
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
            ),
            Gap("openai", "rate_limit", "streamed", "no.such.fixture", None, "bug"),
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


def test_every_adapter_wire_exists() -> None:
    assert all(adapter.wire in WIRES for adapter in ADAPTERS.values())


@skip_if_trio
@pytest.mark.parametrize("wire", ["openai-chat", "anthropic-messages"])
@pytest.mark.parametrize("mode", ["streamed", "non_streamed"])
async def test_capture_stores_what_the_server_sent(
    wire: str, mode: Mode, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capture against the player round-trips the served fixture."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    served = load_fixture(
        Path(__file__).parent / f"fixtures/{wire}/ok.documented.{mode}.json"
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
