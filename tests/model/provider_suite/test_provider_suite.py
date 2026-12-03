"""The offline provider suite: every scenario for every in-scope provider.

See README.md in this directory, and design/provider-test-suite.md.
"""

from __future__ import annotations

import pytest
from test_helpers.utils import skip_if_trio

from .fixtures import load_fixtures
from .matrix import DOES_NOT_APPLY, GAPS, MISSING
from .runner import run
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
            marks = (
                [pytest.mark.xfail(strict=True, reason=f"gap: {gap.bug}")]
                if gap
                else []
            )
            params.append(pytest.param(test, id=test.id, marks=marks))
    return params


@skip_if_trio
@pytest.mark.parametrize("test", _params())
async def test_scenario(test: SuiteTest, monkeypatch: pytest.MonkeyPatch) -> None:
    await run(test, monkeypatch)


def test_matrix_is_complete() -> None:
    problems = check_matrix(CELLS, FIXTURES, GAPS, MISSING, DOES_NOT_APPLY)
    assert not problems, "\n".join(problems)
