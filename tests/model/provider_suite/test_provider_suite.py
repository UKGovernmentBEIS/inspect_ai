"""The offline provider suite: every scenario for every in-scope provider.

See README.md in this directory, and design/provider-test-suite.md.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import replace
from typing import Any

import pytest
from test_helpers.utils import skip_if_trio

import inspect_ai.log._samples as samples_module
import inspect_ai.model._model as model_module
from inspect_ai._sentinel._sidecar._received import receiving_call
from inspect_ai.event._model import ModelEvent
from inspect_ai.model._model_call import ModelRequestId
from inspect_ai.model._response_headers import (
    ResponseHeaders,
    track_response_headers,
)

from .adapters import ADAPTERS
from .fixtures import WIRES, Mode, load_fixtures
from .matrix import DOES_NOT_APPLY, GAPS, MISSING
from .player import Delivery, Fault
from .runner import baseline, generate, outcome, prepare, recorded_retries, run
from .scenarios import SuiteTest, check_matrix, plan

FIXTURES = load_fixtures()
CELLS = plan(FIXTURES)


def _params() -> list[object]:
    params: list[object] = []
    not_applicable = {
        (entry.adapter, entry.scenario, mode)
        for entry in DOES_NOT_APPLY
        for mode in ([entry.mode] if entry.mode else ["streamed", "non_streamed"])
    }
    missing = {(m.adapter, m.scenario, m.mode): m for m in MISSING}
    gaps = {(g.adapter, g.scenario, g.mode, g.fixture, g.variant): g for g in GAPS}
    for cell in CELLS:
        key = (cell.adapter.name, cell.scenario.name, cell.mode)
        cell_id = "-".join(key)
        if key in not_applicable:
            continue
        if not cell.tests:
            entry = missing.get(key)
            reason = f"missing fixture: {entry.issue}" if entry else "no entry"
            params.append(
                pytest.param(None, id=cell_id, marks=pytest.mark.skip(reason=reason))
            )
            continue
        for test in cell.tests:
            gap = gaps.get((*key, test.fixture.name, test.variant))
            params.append(pytest.param(replace(test, gap=gap), id=test.id))
    return params


@skip_if_trio
@pytest.mark.parametrize("test", _params())
async def test_scenario(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    await run(test, monkeypatch)


def test_matrix_is_complete() -> None:
    problems = check_matrix(CELLS, FIXTURES, GAPS, MISSING, DOES_NOT_APPLY)
    assert not problems, "\n".join(problems)


@skip_if_trio
async def test_bedrock_stream_without_usage_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Bedrock stream that ends after `messageStop`, before `metadata`, is retried.

    No scenario row ends a stream cleanly before its last event, so this
    serves the recorded `ok` stream without its trailing `metadata` event,
    then the whole `ok`, with botocore's retries off.
    """
    adapter = ADAPTERS["bedrock"]
    ok = next(
        f
        for f in FIXTURES
        if f.wire == adapter.wire and f.case == "ok" and f.mode == "streamed"
    )
    events = ok.response.events
    assert events is not None and events[-1].event == "metadata"
    assert events[-2].event == "messageStop"
    without_usage = ok.model_copy(
        update={
            "name": f"{ok.name}.without_metadata",
            "response": ok.response.model_copy(update={"events": events[:-1]}),
        }
    )
    assert WIRES[adapter.wire].usage(without_usage) is None

    prepare(adapter, monkeypatch)
    expected = await baseline(adapter, "streamed", ok)
    with recorded_retries(monkeypatch) as retries:
        outputs, player = await generate(
            adapter,
            "streamed",
            [Delivery(without_usage), Delivery(ok)],
            "inspect",
        )
    assert outcome(outputs[0]) == expected
    assert retries == ["transient"]
    assert player.requests == 2


@skip_if_trio
@pytest.mark.parametrize("mode", ["streamed", "non_streamed"])
@pytest.mark.parametrize("fault", ["cut", "drop"])
async def test_google_call_through_a_sentinel_sidecar_is_retried_on_httpx(
    mode: Mode, fault: Fault, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Google call through a sentinel sidecar recovers from a failed connection.

    The provider sends such a call with httpx, where every other call under
    asyncio is sent with aiohttp, and classifies httpx's connection errors
    for it. No adapter reaches that transport: the player is no sidecar, so
    this marks the call as one through a sidecar (`receiving_call`) and
    serves row 4's deliveries: the recorded `ok` cut part-way or dropped
    before any response, then the whole `ok`.
    """
    adapter = ADAPTERS["google"]
    ok = next(
        f
        for f in FIXTURES
        if f.wire == adapter.wire and f.case == "ok" and f.mode == mode
    )
    first = Delivery(ok, fault="cut") if fault == "cut" else Delivery(None, fault=fault)

    prepare(adapter, monkeypatch)
    expected = await baseline(adapter, mode, ok)
    with receiving_call(), recorded_retries(monkeypatch) as retries:
        outputs, player = await generate(
            adapter, mode, [first, Delivery(ok)], "inspect"
        )
    assert outcome(outputs[0]) == expected
    assert retries == ["transient"]
    assert player.requests == 2


@skip_if_trio
async def test_google_mid_stream_error_records_status_and_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Google mid-stream error on aiohttp records HTTP 200 and x-request-id once."""
    adapter = ADAPTERS["google"]
    mid_stream_error = next(
        f
        for f in FIXTURES
        if f.wire == adapter.wire
        and f.case == "mid_stream_error"
        and f.mode == "streamed"
    )
    ok = next(
        f
        for f in FIXTURES
        if f.wire == adapter.wire and f.case == "ok" and f.mode == "streamed"
    )
    mid_stream_error_with_id = mid_stream_error.model_copy(
        update={
            "response": mid_stream_error.response.model_copy(
                update={
                    "headers": {
                        **mid_stream_error.response.headers,
                        "x-request-id": "req-google-mid-stream-1",
                    }
                }
            )
        }
    )
    ok_with_id = ok.model_copy(
        update={
            "response": ok.response.model_copy(
                update={
                    "headers": {
                        **ok.response.headers,
                        "x-request-id": "req-google-ok-2",
                    }
                }
            )
        }
    )

    prepare(adapter, monkeypatch)
    expected = await baseline(adapter, "streamed", ok_with_id)

    kept_headers: list[ResponseHeaders] = []
    kept_events: list[ModelEvent] = []
    real_track_event = samples_module.track_active_model_event

    def record_headers(headers: ResponseHeaders) -> AbstractContextManager[None]:
        kept_headers.append(headers)
        return track_response_headers(headers)

    def record_event(event: ModelEvent) -> AbstractContextManager[Any]:
        kept_events.append(event)
        return real_track_event(event)

    monkeypatch.setattr(model_module, "track_response_headers", record_headers)
    monkeypatch.setattr(samples_module, "track_active_model_event", record_event)

    with recorded_retries(monkeypatch) as retries:
        outputs, player = await generate(
            adapter,
            "streamed",
            [Delivery(mid_stream_error_with_id), Delivery(ok_with_id)],
        )

    assert outcome(outputs[0]) == expected
    assert retries == ["transient"]
    assert player.requests == 2
    assert [(h.latest or {}).get("x-request-id") for h in kept_headers] == [
        "req-google-mid-stream-1",
        "req-google-ok-2",
    ]
    assert [e.request_ids for e in kept_events] == [
        [
            ModelRequestId(
                id="req-google-mid-stream-1", header="x-request-id", status=200
            )
        ],
        [ModelRequestId(id="req-google-ok-2", header="x-request-id", status=200)],
    ]
