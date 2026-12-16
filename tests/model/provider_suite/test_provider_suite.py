"""The offline provider suite: every scenario for every in-scope provider.

See README.md in this directory, and design/provider-test-suite.md.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_helpers.utils import skip_if_trio

from .adapters import ADAPTERS
from .fixtures import WIRES, load_fixtures
from .matrix import DOES_NOT_APPLY, GAPS, MISSING
from .player import Delivery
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
