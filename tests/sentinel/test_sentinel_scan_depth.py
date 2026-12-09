"""A depth-limited `inspect_sentinel` scan checks a bridged agent's `"utility"` requests as it checks its other requests.

The scans run in a process of their own (`test_helpers/sentinel_depth_scan.py`), since this suite keeps `inspect_sentinel` from being imported. One process runs every case, and each test reads its case from what that process wrote.
"""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from test_helpers.sentinel_depth_scan import CASES, DEPTHS, Case, scan_key

_TESTS = Path(__file__).parent.parent

_TIMEOUT = 300
"""How long every case may take in all, in seconds. They take a few."""


@pytest.fixture(scope="module")
def scans(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    import json

    folder = tmp_path_factory.mktemp("depth_scan")
    results = folder / "results.json"
    ran = subprocess.run(
        [
            sys.executable,
            "-m",
            "test_helpers.sentinel_depth_scan",
            str(results),
            str(folder / "logs"),
        ],
        cwd=_TESTS,
        env=os.environ | {"INSPECT_DISPLAY": "none"},
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
    )
    assert ran.returncode == 0 and results.exists(), ran.stderr[-4000:]
    scanned: dict[str, Any] = json.loads(results.read_text(encoding="utf-8"))
    return scanned


@pytest.mark.parametrize("stored", [False, True], ids=["built", "stored"])
@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_a_depth_limited_scan_checks_utility_requests_as_agent_requests(
    case: Case, stored: bool, scans: dict[str, Any]
) -> None:
    scanned = scans[case.name]
    requests = len(case.parent) + len(case.child)
    recorded = scanned["origins"]
    assert sorted(recorded) == sorted(
        "utility" if kind == "utility" else "agent"
        for kind in (*case.parent, *case.child)
    )
    for depth in DEPTHS:
        # each request is one step with its conversation's depth, whichever
        # origin it recorded, and a depth limit keeps the same steps
        steps = scanned[scan_key("recorded", stored, depth)]
        assert steps == scanned[scan_key("agent", stored, depth)], depth
        assert all(level is not None for _, level in steps), depth
    unlimited = scanned[scan_key("recorded", stored, None)]
    assert len(unlimited) == requests
    assert sorted(level for _, level in unlimited) == sorted(
        [1] * len(case.parent) + [2] * len(case.child)
    )
    assert len(scanned[scan_key("recorded", stored, 1)]) == len(case.parent)
    assert scanned[scan_key("recorded", stored, 2)] == unlimited
