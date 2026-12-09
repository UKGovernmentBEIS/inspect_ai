"""Depth-limited `inspect_sentinel` scans of bridged agents' logs, in a process of their own, for `tests/sentinel/test_sentinel_scan_depth.py`.

The test suite keeps `inspect_sentinel` from being imported, so this module is run as a script: `python -m test_helpers.sentinel_depth_scan RESULTS LOG_DIR`, from the `tests` directory. It runs every case in `CASES`, scans its log with `as_scanner()` as recorded and with each `"utility"` request read as `"agent"`, and writes the steps each scan checked to `RESULTS` as JSON.

Importing this module imports nothing of `inspect_sentinel`, so the tests can read `CASES` from it.
"""

import json
import sys
from typing import Any, Literal, NamedTuple

Kind = Literal["root", "utility"]
"""How a bridged request is classified: `"root"` or `"utility"`."""


class Case(NamedTuple):
    """A bridged agent's requests, and those of an agent it runs after its first."""

    name: str
    parent: tuple[Kind, ...]
    child: tuple[Kind, ...] = ()


CASES = [
    Case("a utility-only agent", parent=("utility", "utility")),
    Case("a utility-only child", parent=("root", "root"), child=("utility", "utility")),
    Case(
        "a utility-only parent", parent=("utility", "utility"), child=("root", "root")
    ),
    Case("utility-only parent and child", parent=("utility",), child=("utility",)),
    Case("an agent with both", parent=("root", "utility", "root")),
    Case(
        "parent and child with both",
        parent=("root", "utility", "root"),
        child=("root", "utility", "root"),
    ),
]

DEPTHS: list[int | None] = [None, 1, 2]

STORED = "stored"
"""The name the built timeline is stored under."""


def scan_key(origins: str, stored: bool, depth: int | None) -> str:
    """The key of one scan of a case in the results."""
    return f"{origins}/{'stored' if stored else 'built'}/{depth}"


def _scaffold(case: Case) -> Any:
    from inspect_ai.agent import Agent, AgentState, agent, run
    from inspect_ai.agent._bridge.context import (
        AgentBridgeContext,
        set_agent_bridge_context,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.agent._bridge.util import bridge_generate
    from inspect_ai.model import (
        ChatMessage,
        ChatMessageSystem,
        ChatMessageUser,
        GenerateConfig,
        get_model,
    )

    def classifies(kind: Kind) -> Any:
        async def classify(*request: Any) -> None:
            set_agent_bridge_context(AgentBridgeContext(kind))

        return classify

    async def requests(state: AgentState, kinds: tuple[Kind, ...], then: Any) -> None:
        messages: list[ChatMessage] = [
            ChatMessageSystem(content="You are a coding agent."),
            *state.messages,
        ]
        for index, kind in enumerate(kinds):
            output, _ = await bridge_generate(
                AgentBridge(state=state, filter=classifies(kind)),
                get_model(),
                messages,
                [],
                None,
                GenerateConfig(),
                requested_model="scaffold-slug",
            )
            messages = [*messages, output.message, ChatMessageUser(content="Go on.")]
            if index == 0 and then is not None:
                await then()

    @agent(name="child_scaffold")
    def child() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            await requests(state, case.child, None)
            return state

        return execute

    @agent(name="parent_scaffold")
    def parent() -> Agent:
        async def execute(state: AgentState) -> AgentState:
            async def run_child() -> None:
                await run(child(), "Fix the bug.")

            await requests(state, case.parent, run_child if case.child else None)
            return state

        return execute

    return parent()


def watch() -> Any:
    """A monitor of every model call's input."""
    from inspect_sentinel import BeforeGenerate, Context, Observation, monitor

    @monitor(name="depth_scan_watch")
    def depth_scan_watch() -> Any:
        async def before(context: Context, step: BeforeGenerate) -> Observation:
            return Observation.score(0.0)

        return before

    return depth_scan_watch()


async def _scan(case: Case, log_dir: str) -> dict[str, Any]:
    from inspect_scout import Transcript
    from inspect_sentinel.scout import as_scanner

    from inspect_ai import Task, eval_async
    from inspect_ai.agent import as_solver
    from inspect_ai.dataset import Sample
    from inspect_ai.event import ModelEvent, timeline_build
    from inspect_ai.log import read_eval_log_async

    [log] = await eval_async(
        Task(
            dataset=[Sample(input="Fix the bug.", target="done")],
            solver=as_solver(_scaffold(case)),
        ),
        model="mockllm/model",
        log_dir=log_dir,
    )
    assert log.status == "success", log.error
    [sample] = (
        await read_eval_log_async(log.location, resolve_attachments="full")
    ).samples or []
    recorded = list(sample.events)
    as_agent = [
        e.model_copy(update={"origin": "agent"})
        if isinstance(e, ModelEvent) and e.origin == "utility"
        else e
        for e in recorded
    ]
    scans: dict[str, Any] = {
        "origins": [e.origin for e in recorded if isinstance(e, ModelEvent)]
    }
    for origins, events in (("recorded", recorded), ("agent", as_agent)):
        timeline = timeline_build(events, name=STORED)
        for stored in (False, True):
            transcript = Transcript(
                transcript_id=sample.uuid or "",
                source_type="eval_log",
                source_uri=log.location,
                messages=sample.messages,
                events=events,
                timelines=[timeline],
            )
            for depth in DEPTHS:
                scanner = as_scanner(
                    watch(), timeline=STORED if stored else None, depth=depth
                )
                results = await scanner(transcript)
                assert isinstance(results, list)
                scans[scan_key(origins, stored, depth)] = [
                    [r.metadata["step_id"], r.metadata["depth"]]
                    for r in results
                    if r.metadata is not None
                ]
    return scans


def main(results: str, log_dir: str) -> None:
    import anyio

    async def run_cases() -> dict[str, Any]:
        return {case.name: await _scan(case, log_dir) for case in CASES}

    with open(results, "w", encoding="utf-8") as file:
        json.dump(anyio.run(run_cases), file)


if __name__ == "__main__":
    # the scan records its monitor by module, so run under the module's name
    from test_helpers.sentinel_depth_scan import main as run_main

    run_main(sys.argv[1], sys.argv[2])
