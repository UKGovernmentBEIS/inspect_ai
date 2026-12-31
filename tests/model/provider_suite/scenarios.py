"""The scenario table, the test plan it makes, and the completeness check.

A cell is an (adapter, scenario, streaming mode). Each cell runs one test per
eligible fixture of the case its scenario names (rows 4 and 5 serve the
wire's `ok` and run once), and once per delivery variant. Rows 4, 5 and 10
also run once per extra `ok` of the wire and mode. Every cell must have a
runnable test or an entry in `matrix.py`.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Literal

from .adapters import ADAPTERS, Adapter
from .fixtures import Case, Fixture, Mode

Variant = Literal["inspect", "sdk"]
"""For the retryable rows: `inspect` turns the SDK's own retries off so the
error reaches Inspect's classification; `sdk` leaves them as in production."""

GapCheck = Literal["retry_reported"]
"""Result checks a gap can name. `retry_reported`: rows 1 to 5 report exactly
one retry, of the row's kind."""

GapKind = Literal["exception", "retry_reported"]
"""What a gap names: an exception, or one of the `GapCheck` result checks."""

RECOVERS: frozenset[GapKind] = frozenset({"exception", "retry_reported"})


@dataclass(frozen=True)
class Scenario:
    number: int
    name: str
    modes: tuple[Mode, ...]
    case: Case | None
    """The case the row serves besides `ok` (None: rows 4 and 5)."""

    serves_ok: bool
    variants: tuple[Variant | None, ...] = (None,)
    gap_kinds: frozenset[GapKind] = frozenset({"exception"})
    """The failures the row's runner can record as a gap."""

    extra_oks: bool = False
    """Whether the row runs a test of each extra `ok` fixture, in addition to
    its test of the main `ok` (rows 4, 5 and 10). The other rows serve only
    the main `ok`."""


BOTH: tuple[Mode, ...] = ("streamed", "non_streamed")

SCENARIOS: dict[str, Scenario] = {
    scenario.name: scenario
    for scenario in [
        Scenario(
            1, "rate_limit", BOTH, "rate_limit", True, ("inspect", "sdk"), RECOVERS
        ),
        Scenario(2, "transient", BOTH, "transient", True, ("inspect", "sdk"), RECOVERS),
        Scenario(
            3,
            "mid_stream_error",
            ("streamed",),
            "mid_stream_error",
            True,
            ("inspect",),
            RECOVERS,
        ),
        Scenario(
            4,
            "connection_dropped",
            BOTH,
            None,
            True,
            ("inspect", "sdk"),
            RECOVERS,
            extra_oks=True,
        ),
        Scenario(
            5,
            "empty_stream",
            ("streamed",),
            None,
            True,
            ("inspect",),
            RECOVERS,
            extra_oks=True,
        ),
        # any exception passes the row, so no failure is left to record
        Scenario(
            6,
            "bad_request",
            ("non_streamed",),
            "bad_request",
            False,
            (None,),
            frozenset(),
        ),
        Scenario(7, "content_filter", BOTH, "content_filter", False),
        Scenario(8, "model_length", ("non_streamed",), "model_length", False),
        Scenario(9, "max_tokens", BOTH, "max_tokens", False),
        # an exception gap could hide the other call's failure or output
        Scenario(
            10,
            "concurrent",
            BOTH,
            "max_tokens",
            True,
            (None,),
            frozenset(),
            extra_oks=True,
        ),
    ]
}


@dataclass(frozen=True)
class Gap:
    """A test the provider fails today, and how it fails.

    A gap names either an exception (`raises`, raised in `origin` during the
    call under test) or a result check (`check`). Only that failure is
    expected: every other check stays hard (a named result check runs after
    the scenario's other checks), and the test passing fails it.
    """

    adapter: str
    scenario: str
    mode: Mode
    fixture: str
    """The fixture under test (`ok` for rows 4 and 5)."""

    variant: Variant | None
    bug: str
    """Link to the bug filed for it, or the PR fixing it."""

    raises: type[BaseException] | None = None
    origin: str | None = None
    """The package or module whose code raises it, such as `anthropic`."""

    check: GapCheck | None = None

    def __post_init__(self) -> None:
        exception = self.raises is not None and self.origin is not None
        partial = (self.raises is None) != (self.origin is None)
        if partial or exception == (self.check is not None):
            raise ValueError(
                "a gap names either an exception (raises and origin) or a check"
            )

    @property
    def kind(self) -> GapKind:
        return self.check if self.check is not None else "exception"


@dataclass(frozen=True)
class Missing:
    """A cell with no fixture yet."""

    adapter: str
    scenario: str
    mode: Mode
    issue: str
    """Link to the issue tracking the missing fixture."""


@dataclass(frozen=True)
class DoesNotApply:
    """A cell the provider cannot produce (for both modes when `mode` is None)."""

    adapter: str
    scenario: str
    mode: Mode | None
    reason: str


@dataclass(frozen=True)
class SuiteTest:
    adapter: Adapter
    scenario: Scenario
    mode: Mode
    fixture: Fixture
    """The fixture under test (the wire's `ok` for rows 4 and 5)."""

    ok: Fixture | None
    """The `ok` the row serves: the wire's main `ok`, or an extra one."""

    variant: Variant | None
    gap: Gap | None = None
    """The gap entry for this test, set when the matrix has one."""

    @property
    def id(self) -> str:
        parts = [self.adapter.name, self.scenario.name, self.mode, self.fixture.name]
        if self.ok is not None and self.ok.extra_ok and self.ok is not self.fixture:
            parts.append(self.ok.name)
        if self.variant is not None:
            parts.append(self.variant)
        return "-".join(parts)


@dataclass(frozen=True)
class Cell:
    adapter: Adapter
    scenario: Scenario
    mode: Mode
    tests: tuple[SuiteTest, ...]


def eligible(
    fixtures: list[Fixture], wire: str, case: Case, mode: Mode
) -> list[Fixture]:
    return [
        f for f in fixtures if f.wire == wire and f.case == case and mode in f.modes
    ]


def main_ok(fixtures: list[Fixture], wire: str, mode: Mode) -> Fixture | None:
    """The wire's main `ok` for `mode`, never an extra one."""
    oks = eligible(fixtures, wire, "ok", mode)
    return next((f for f in oks if not f.extra_ok), None)


def plan(fixtures: list[Fixture]) -> list[Cell]:
    """Every cell of the matrix, with the tests it can run."""
    cells: list[Cell] = []
    for adapter in ADAPTERS.values():
        for scenario in SCENARIOS.values():
            for mode in scenario.modes:
                if mode not in adapter.modes:
                    continue
                oks = eligible(fixtures, adapter.wire, "ok", mode)
                ok = main_ok(fixtures, adapter.wire, mode)
                served = [ok]
                if scenario.extra_oks and ok is not None:
                    served += [f for f in oks if f.extra_ok]
                pairs: list[tuple[Fixture, Fixture | None]]
                if scenario.case is None:
                    pairs = [(f, f) for f in served if f is not None]
                else:
                    under_test = eligible(fixtures, adapter.wire, scenario.case, mode)
                    if scenario.serves_ok and ok is None:
                        under_test = []
                    pairs = [(fixture, o) for o in served for fixture in under_test]
                tests = tuple(
                    SuiteTest(adapter, scenario, mode, fixture, served_ok, variant)
                    for fixture, served_ok in pairs
                    for variant in scenario.variants
                )
                cells.append(Cell(adapter, scenario, mode, tests))
    return cells


def check_matrix(
    cells: list[Cell],
    fixtures: list[Fixture],
    gaps: list[Gap],
    missing: list[Missing],
    does_not_apply: list[DoesNotApply],
) -> list[str]:
    """Problems that make the matrix incomplete or its entries invalid."""
    problems: list[str] = []
    # an id joins fixture names, which can contain its separator
    ids = Counter(test.id for cell in cells for test in cell.tests)
    problems.extend(
        f"{test_id}: {count} tests have this id"
        for test_id, count in ids.items()
        if count > 1
    )
    names = {f.name for f in fixtures}
    by_cell = {(c.adapter.name, c.scenario.name, c.mode): c for c in cells}

    def known(adapter: str, scenario: str, mode: Mode | None, entry: object) -> bool:
        if adapter not in ADAPTERS:
            problems.append(f"{entry}: unknown adapter {adapter!r}")
            return False
        if scenario not in SCENARIOS:
            problems.append(f"{entry}: unknown scenario {scenario!r}")
            return False
        if mode is not None and (adapter, scenario, mode) not in by_cell:
            problems.append(
                f"{entry}: {adapter} has no {scenario} cell in mode {mode!r}"
            )
            return False
        return True

    excused: set[tuple[str, str, Mode]] = set()
    for entry in does_not_apply:
        if known(entry.adapter, entry.scenario, entry.mode, entry):
            modes = (
                [entry.mode] if entry.mode else list(SCENARIOS[entry.scenario].modes)
            )
            excused.update((entry.adapter, entry.scenario, m) for m in modes)
    missing_cells: set[tuple[str, str, Mode]] = set()
    for m in missing:
        if not known(m.adapter, m.scenario, m.mode, m):
            continue
        key = (m.adapter, m.scenario, m.mode)
        if key in missing_cells:
            problems.append(f"{m}: the cell has another missing entry")
        if by_cell[key].tests:
            problems.append(f"{m}: the cell has a runnable test, so it is not missing")
        if key in excused:
            problems.append(f"{m}: the cell is also recorded as does not apply")
        missing_cells.add(key)
    gap_tests: set[tuple[str, str, Mode, str, Variant | None]] = set()
    for gap in gaps:
        if not known(gap.adapter, gap.scenario, gap.mode, gap):
            continue
        test_key = (gap.adapter, gap.scenario, gap.mode, gap.fixture, gap.variant)
        if test_key in gap_tests:
            problems.append(f"{gap}: the test has another gap entry")
        gap_tests.add(test_key)
        if gap.kind not in SCENARIOS[gap.scenario].gap_kinds:
            problems.append(f"{gap}: {gap.scenario} cannot record a {gap.kind!r} gap")
            continue
        if gap.fixture not in names:
            problems.append(f"{gap}: unknown fixture {gap.fixture!r}")
            continue
        if (gap.adapter, gap.scenario, gap.mode) in excused:
            problems.append(f"{gap}: the cell is also recorded as does not apply")
            continue
        cell = by_cell[(gap.adapter, gap.scenario, gap.mode)]
        if not any(
            t.fixture.name == gap.fixture and t.variant == gap.variant
            for t in cell.tests
        ):
            problems.append(f"{gap}: not a runnable test of its cell")
    for key, cell in by_cell.items():
        if key in excused:
            continue
        if not cell.tests and key not in missing_cells:
            problems.append("{}/{}/{}: no runnable test and no entry".format(*key))
    return problems
