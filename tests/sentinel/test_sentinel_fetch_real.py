"""A sentinel's `fetch` through the real `inspect_sentinel`, on the eval's own host, so that what Inspect gives the sentinel and records of its calls is checked against the package.

The evals run in a process of their own (`test_helpers/real_fetch_eval.py`), since this suite keeps `inspect_sentinel` from being imported. One process runs every case, and each test reads its case from what that process wrote.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).parent.parent

_TIMEOUT = 120
"""How long every case may take in all, in seconds. They take a few."""

_BASE_URLS = ["ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "TOGETHER_BASE_URL"]


def _run_cases(folder: Path) -> dict[str, Any]:
    """Run every case in a process of its own, and give what it wrote, or why it wrote nothing under `failed`."""
    results = folder / "results.json"
    env = {name: value for name, value in os.environ.items() if name not in _BASE_URLS}
    env.setdefault("ANTHROPIC_API_KEY", "test-key")
    env.setdefault("OPENAI_API_KEY", "test-key")
    try:
        ran = subprocess.run(
            [
                sys.executable,
                "-m",
                "test_helpers.real_fetch_eval",
                str(results),
                str(folder / "logs"),
            ],
            cwd=_TESTS,
            env=env,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired as ex:
        stderr = ex.stderr.decode() if isinstance(ex.stderr, bytes) else ex.stderr
        return {
            "failed": f"The evals with the real sentinel didn't finish in {_TIMEOUT} seconds.\n{(stderr or '')[-4000:]}"
        }
    if ran.returncode != 0 or not results.exists():
        return {
            "failed": f"The evals with the real sentinel couldn't run (exit {ran.returncode}).\n{ran.stderr[-4000:]}"
        }
    found: dict[str, Any] = json.loads(results.read_text(encoding="utf-8"))
    return found


@pytest.fixture(scope="module")
def ran(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """What came of every case."""
    found = _run_cases(tmp_path_factory.mktemp("real_fetch"))
    if "failed" in found:
        pytest.fail(found["failed"])
    return found


def _came_of(ran: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = ran["cases"][name]
    assert "failed" not in found, found.get("failed")
    return found


def _with_fetches(found: dict[str, Any]) -> list[dict[str, Any]]:
    return [event for event in found["events"] if event["fetches"] is not None]


def test_a_monitor_in_the_eval_fetches_from_its_endpoint(
    ran: dict[str, Any],
) -> None:
    found = _came_of(ran, "in the eval")
    assert found["raised"] is None, found["raised"]
    assert found["status"] == "success", found["sample_error"]
    assert found["sample_error"] is None

    # the call went where the operator said, with the key put in
    [request] = found["seen"]
    assert request["method"] == "POST"
    assert request["path"] == "/score?k=s3cret"
    assert request["headers"]["authorization"] == "Bearer s3cret"
    assert json.loads(request["body"]) == {"t": 1}

    # the log has the endpoint as written, with its defaults, and no key
    assert found["sentinel_endpoints"] == {
        "classifier": {
            "url": f"{found['url']}/score?k=${{FETCH_KEY}}",
            "methods": ["POST"],
            "timeout": 30.0,
            "max_retries": 2,
            "idempotent": False,
            "headers": ["authorization"],
        }
    }
    assert found["secret_in_log"] is False

    # the call is recorded on the monitor's event, and on no other
    [event] = _with_fetches(found)
    assert event["path"] == "scores_by_classifier"
    [fetched] = event["fetches"]
    assert {key: value for key, value in fetched.items() if key != "time"} == {
        "endpoint": "classifier",
        "method": "POST",
        "status": 200,
        "error": None,
        "attempts": 1,
    }
    assert fetched["time"] >= 0


def test_an_unknown_endpoint_is_recorded_with_the_monitor_that_failed(
    ran: dict[str, Any],
) -> None:
    found = _came_of(ran, "an unknown endpoint")
    assert found["raised"] is None, found["raised"]

    [event] = _with_fetches(found)
    assert event["path"] == "scores_by_classifier"
    assert event["status"] == "error"
    assert event["error"].startswith("FetchError"), event["error"]
    [fetched] = event["fetches"]
    assert fetched["endpoint"] == "classifier"
    assert fetched["status"] is None
    assert fetched["error"] == "unknown_endpoint"
    assert fetched["attempts"] == 0
    assert found["seen"] == []


def test_a_variable_that_is_not_set_fails_the_eval_at_its_start(
    ran: dict[str, Any],
) -> None:
    found = _came_of(ran, "a variable not set")
    assert found["raised"] is not None, "eval() didn't raise"
    assert "classifier" in found["raised"]
    assert "NOT_SET_ANYWHERE" in found["raised"]
    assert found["logs"] == []
    assert found["seen"] == []


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_a_monitor_that_returns_nothing_after_a_call_is_recorded_as_abstained(
    ran: dict[str, Any], backend: str
) -> None:
    found = _came_of(ran, f"nothing after a call on {backend}")
    assert found["raised"] is None, found["raised"]
    assert found["status"] == "success", found["sample_error"]
    assert len(found["seen"]) == 1

    # one event for the monitor, with its call and no report
    [event] = [e for e in found["events"] if e["path"] == "scores_by_classifier"]
    assert event["status"] == "abstained"
    assert event["kind"] == "observation"
    assert event["function"] is None
    assert event["suspicion"] is None
    assert event["action"] is None
    assert event["explanation"] is None
    [fetched] = event["fetches"]
    assert fetched["endpoint"] == "classifier"
    assert fetched["status"] == 200
    assert _with_fetches(found) == [event]

    # the log reads back and replays
    assert found["replayed"] is not None
    assert "model_input" in found["replayed"]


@pytest.mark.parametrize("backend", ["asyncio", "trio"])
def test_a_monitor_that_returns_nothing_without_a_call_is_not_recorded(
    ran: dict[str, Any], backend: str
) -> None:
    found = _came_of(ran, f"nothing on {backend}")
    assert found["raised"] is None, found["raised"]
    assert found["status"] == "success", found["sample_error"]
    assert found["seen"] == []
    assert [e for e in found["events"] if e["path"] == "scores_by_classifier"] == []
    assert _with_fetches(found) == []


SAID = {
    "a mapping value": "could not parse the file (line 4, column 33)",
    "an alias": "could not parse the file (line 4, column 20)",
    "a tag": "could not parse the file (line 4, column 20)",
    # where the parser stopped is past the end: the quote it began at is given
    "an unclosed quote": "could not parse the file (line 5, column 1, in what begins at line 4, column 20)",
    # the JSON parser's place, and not the first tab's, where YAML stops
    "json": "could not parse the file as JSON: Expecting ',' delimiter (line 4, column 3)",
}


@pytest.mark.parametrize("written", list(SAID))
def test_an_unparseable_endpoints_file_is_reported_without_its_text(
    ran: dict[str, Any], written: str
) -> None:
    found = ran["unparseable"][written]
    assert "failed" not in found, found.get("failed")
    # where the parser stopped, and nothing of the header's value, in the
    # message or in the traceback shown with it
    assert found["message"] == f"{found['path']}: {SAID[written]}"
    assert "s3cret" not in found["traceback"]


def test_an_endpoints_file_that_parses_and_is_refused_is_reported_as_inspect_sentinel_says(
    ran: dict[str, Any],
) -> None:
    found = ran["unparseable"]["not a syntax error"]
    assert "failed" not in found, found.get("failed")
    assert "could not parse" not in found["message"]
    assert "classifier" in found["message"]
    assert "s3cret" not in found["message"]
