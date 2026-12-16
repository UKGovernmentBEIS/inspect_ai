"""Evals whose sentinel calls an endpoint with `fetch`, run with the real `inspect_sentinel` in a process of their own, for `tests/sentinel/test_sentinel_fetch_real.py`.

The test suite keeps `inspect_sentinel` from being imported, so this module is run as a script, in a process where it can be: `python -m test_helpers.real_fetch_eval RESULTS LOG_DIR`, from the `tests` directory. It runs every case in `CASES`, and writes what came of each to `RESULTS` as JSON.

Importing this module imports nothing of `inspect_sentinel`.
"""

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Literal, NamedTuple

from test_helpers.http_endpoint import local_endpoint

SECRET = "s3cret"
"""The value of `FETCH_KEY`, which the endpoints name and the log must never hold."""


class Case(NamedTuple):
    """One eval whose sentinel's monitor calls the `classifier` endpoint, or, with `returns` `"nothing"`, may not."""

    name: str
    endpoints: bool = True
    """Whether the eval is given the `classifier` endpoint."""
    variable: str = "FETCH_KEY"
    """The variable the endpoint's URL names."""
    returns: Literal["score", "nothing after a call", "nothing"] = "score"
    """What the monitor returns: the endpoint's score; None after calling the endpoint; or None without calling it."""
    backend: Literal["asyncio", "trio"] = "asyncio"
    """The async backend the eval runs on."""


CASES = [
    Case("in the eval"),
    Case("an unknown endpoint", endpoints=False),
    Case("a variable not set", variable="NOT_SET_ANYWHERE"),
    *(
        Case(f"{returns} on {backend}", returns=returns, backend=backend)
        for returns in ("nothing after a call", "nothing")
        for backend in ("asyncio", "trio")
    ),
]


def _run(case: Case, log_dir: Path) -> dict[str, Any]:
    """Run a case's eval against an endpoint of its own, and give what came of it."""
    # imported here, so that importing this module imports nothing of the
    # sentinel
    from inspect_sentinel import (
        BeforeGenerate,
        Context,
        Monitor,
        Observation,
        monitor,
        observe_only,
    )

    from inspect_ai import Task, eval
    from inspect_ai._sentinel._integration import EvalInfo, steps_from_events
    from inspect_ai.dataset import Sample
    from inspect_ai.event import SentinelEvent
    from inspect_ai.log import read_eval_log
    from inspect_ai.solver import generate

    @monitor
    def scores_by_classifier() -> Monitor:
        """Score each model call with what the `classifier` endpoint answers, or return nothing as the case says."""

        async def check(context: Context, step: BeforeGenerate) -> Observation | None:
            if case.returns == "nothing":
                return None
            response = await context.host.fetch("classifier", json={"t": 1})
            if case.returns == "nothing after a call":
                return None
            return Observation.score(response.json()["score"])

        return check

    found: dict[str, Any] = {
        "status": None,
        "sample_error": None,
        "sentinel_endpoints": None,
        "events": [],
        "seen": [],
        "secret_in_log": None,
        "raised": None,
        "logs": [],
        "replayed": None,
    }
    os.environ["INSPECT_ASYNC_BACKEND"] = case.backend
    with local_endpoint() as server:
        endpoints = (
            {
                "classifier": {
                    "url": f"{server.url}/score?k=${{{case.variable}}}",
                    "headers": {"authorization": "Bearer ${FETCH_KEY}"},
                }
            }
            if case.endpoints
            else None
        )
        try:
            [log] = eval(
                Task(
                    dataset=[Sample(input="Hi.")],
                    solver=generate(),
                    sentinel=observe_only(scores_by_classifier()),
                    sentinel_endpoints=endpoints,
                ),
                model="mockllm/model",
                log_dir=str(log_dir),
                log_format="json",
                display="none",
            )
        except Exception as ex:
            found["raised"] = str(ex)
        else:
            sample = log.samples[0] if log.samples else None
            found["status"] = log.status
            found["sample_error"] = (
                sample.error.message
                if sample is not None and sample.error is not None
                else None
            )
            found["sentinel_endpoints"] = (
                {
                    name: endpoint.model_dump()
                    for name, endpoint in log.eval.sentinel_endpoints.items()
                }
                if log.eval.sentinel_endpoints is not None
                else None
            )
            found["events"] = [
                {
                    "path": event.path,
                    "function": event.function,
                    "kind": event.kind,
                    "status": event.status,
                    "suspicion": event.suspicion,
                    "action": event.action,
                    "explanation": event.explanation,
                    "error": event.error,
                    "fetches": (
                        [fetched.model_dump() for fetched in event.fetches]
                        if event.fetches is not None
                        else None
                    ),
                }
                for event in (sample.events if sample is not None else [])
                if isinstance(event, SentinelEvent)
            ]
            found["secret_in_log"] = SECRET in Path(log.location).read_text(
                encoding="utf-8"
            )
            # the log read back and replayed: the stages of the steps rebuilt
            [read] = (
                read_eval_log(log.location, resolve_attachments="full").samples or []
            )
            found["replayed"] = [
                step.stage
                for step in steps_from_events(
                    read.messages,
                    read.events,
                    [],
                    sample_uuid=read.uuid or "",
                    eval_info=EvalInfo.from_eval(log.eval),
                )
            ]
        found["url"] = server.url
        found["seen"] = list(server.seen)
    found["logs"] = (
        sorted(path.name for path in log_dir.iterdir()) if log_dir.exists() else []
    )
    return found


def main(results: str, log_dir: str) -> None:
    import inspect_sentinel

    os.environ["FETCH_KEY"] = SECRET
    found: dict[str, Any] = {"sentinel": inspect_sentinel.__file__, "cases": {}}
    for number, case in enumerate(CASES):
        try:
            # a folder of its own, so that a case that writes no log is seen
            found["cases"][case.name] = _run(case, Path(log_dir) / str(number))
        except Exception:
            # every case is reported, so one that can't run doesn't hide the rest
            found["cases"][case.name] = {"failed": traceback.format_exc()}
    found["unparseable"] = _unparseable(Path(log_dir))
    with open(results, "w", encoding="utf-8") as file:
        json.dump(found, file)


UNPARSEABLE = {
    "a mapping value": ("yaml", "Bearer s3cret: key"),
    "an alias": ("yaml", "*s3cret"),
    "a tag": ("yaml", "!s3cret"),
    "an unclosed quote": ("yaml", '"s3cret'),
    "json": ("json", ""),
    "not a syntax error": ("yaml", "[s3cret]"),
}
"""Endpoints files that can't be read: a header value PyYAML can't parse and quotes in what it says of it, a JSON file indented with tabs that lacks a comma, and a header value that isn't text."""

_JSON = '{\n\t"classifier": {\n\t\t"url": "https://c.test"\n\t\t"headers": {"Authorization": "s3cret"}\n\t}\n}\n'


def _unparseable(directory: Path) -> dict[str, Any]:
    """What is said of each endpoints file that can't be read, with the traceback as it would be shown."""
    found: dict[str, Any] = {}
    for number, (name, (kind, value)) in enumerate(UNPARSEABLE.items()):
        try:
            found[name] = _said_of(directory, f"unparseable-{number}.{kind}", value)
        except Exception:
            # as a case is: one that can't run doesn't hide the rest
            found[name] = {"failed": traceback.format_exc()}
    return found


def _said_of(directory: Path, file: str, value: str) -> dict[str, Any]:
    from inspect_ai._sentinel._config import resolve_sentinel_endpoints
    from inspect_ai._util.error import PrerequisiteError

    directory.mkdir(parents=True, exist_ok=True)
    path = directory / file
    path.write_text(
        _JSON
        if file.endswith(".json")
        else f"classifier:\n  url: https://c.test\n  headers:\n    Authorization: {value}\n"
    )
    try:
        resolve_sentinel_endpoints(str(path))
    except PrerequisiteError as ex:
        return {
            "path": str(path),
            "message": str(ex.message),
            "traceback": traceback.format_exc(),
        }
    return {"failed": "the file was read"}


if __name__ == "__main__":
    main(*sys.argv[1:])
