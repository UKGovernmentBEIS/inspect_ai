"""Tests for background subagent dispatch (Phases 1–5).

Covers ``agent(background=True)``, the registry, ``_run_background``,
cap behaviour, ``background=True|False|int`` resolution, the lifecycle
tools (agent_status, agent_wait, agent_cancel, agent_list), the
``on_continue`` forgetting-backstop reminder, and the safety/async
edge cases (limit propagation, unexpected errors failing the sample, fork +
background, abandon-on-exit, timeout partials).
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from typing import Any, Awaitable, Callable, Coroutine, Iterator

import anyio
import pytest
from anyio.abc import TaskGroup
from typing_extensions import Unpack

from inspect_ai import Task, eval
from inspect_ai.agent import deepagent, subagent
from inspect_ai.agent._deepagent.agent_tool import (
    AgentFuture,
    BackgroundRegistry,
    _dispatch_background,
    active_background_agents,
    background_registry,
    current_background_registry,
)
from inspect_ai.agent._deepagent.deepagent import (
    DEFAULT_MAX_BACKGROUND,
    _resolve_background,
)
from inspect_ai.dataset import Sample
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log import EvalLog
from inspect_ai.model import ChatMessageUser, ModelOutput, ModelUsage, get_model
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver
from inspect_ai.tool import Tool, ToolError, tool
from inspect_ai.util import LimitExceededError, message_limit, token_limit
from inspect_ai.util._background import (
    BackgroundTarget,
    PosArgsT,
    background_target,
)
from inspect_ai.util._limit import Limit, check_limits, record_model_usage

# ---------------------------------------------------------------------------
# Test-only helper: wait for a specific AgentFuture to complete and report
# its status. Stands in for Phase 2's agent_wait/agent_status during Phase 1
# testing. Lives in the test file so it isn't part of the production surface.
# ---------------------------------------------------------------------------


@tool
def _wait_test_helper() -> Tool:
    """Test-only tool: wait for a specific background agent to complete.

    Returns a synthesised status string we can assert on.
    """

    async def execute(agent_id: str) -> str:
        """Wait for a background agent to finish and return its status.

        Args:
            agent_id: The AGENT-N handle to wait on.
        """
        reg = current_background_registry()
        if reg is None:
            return "no-registry"
        future = reg.futures.get(agent_id)
        if future is None:
            return f"unknown:{agent_id}"
        await future.done.wait()
        if future.status == "completed":
            return f"completed:{future.result}"
        if future.status == "errored":
            return f"errored:{future.error}"
        return future.status

    return execute


@tool
def _snapshot_test_helper() -> Tool:
    """Test-only tool: snapshot the current registry.

    Returns a deterministic string of ``AGENT-N=status`` entries for
    assertions.
    """

    async def execute() -> str:
        """Snapshot the current background registry as a flat string."""
        reg = current_background_registry()
        if reg is None:
            return "no-registry"
        if not reg.futures:
            return "empty"
        items = [f"{aid}={f.status}" for aid, f in reg.futures.items()]
        return ",".join(items)

    return execute


def _submit(answer: str = "done") -> ModelOutput:
    return ModelOutput.for_tool_call(
        model="mockllm/model",
        tool_name="submit",
        tool_arguments={"answer": answer},
    )


def _spawn(
    subagent_type: str | None = None, prompt: str = "Do work.", background: bool = True
) -> ModelOutput:
    """A model call to the agent tool.

    Pass `subagent_type` only for multi-subagent tools — single-subagent tools
    do not expose that parameter and reject it.
    """
    args: dict[str, object] = {"prompt": prompt, "background": background}
    if subagent_type is not None:
        args["subagent_type"] = subagent_type
    return ModelOutput.for_tool_call(
        model="mockllm/model", tool_name="agent", tool_arguments=args
    )


def _eval_deepagent(
    agent_kwargs: dict,
    outputs: list[ModelOutput],
    input: str = "Do the task",
    message_limit: int = 30,
    fail_on_error: bool = True,
) -> dict:
    agent_kwargs.setdefault("submit", True)
    # These are background-dispatch tests; deepagent()'s production default is
    # background=False, so enable it here unless a test opts out explicitly
    # (e.g. the disabled-surface and ValueError cases pass background=...).
    agent_kwargs.setdefault("background", True)
    da = deepagent(**agent_kwargs)
    task = Task(
        dataset=[Sample(input=input)],
        solver=da,
        message_limit=message_limit,
    )
    model = get_model("mockllm/model", custom_outputs=outputs)
    log = eval(task, model=model, fail_on_error=fail_on_error)[0]
    return {
        "log": log,
        "status": log.status,
        "messages": log.samples[0].messages if log.samples else [],
        "events": log.samples[0].events if log.samples else [],
    }


@tool
def _block_helper() -> Tool:
    """Test-only tool that blocks until the sample is cancelled.

    Used to keep a background subagent in 'running' state for the
    duration of a test (e.g. while the parent peeks/cancels it).
    """

    async def execute() -> str:
        """Block for a long time (returns only via cancellation)."""
        import anyio

        await anyio.sleep(60)
        return "done"

    return execute


@tool
def _say_helper() -> Tool:
    """Test-only tool: emit a chunk of text, then block.

    Lets a test seed a known last-assistant message before the subagent
    parks in 'running' state so the status peek has content to report.
    """

    async def execute(text: str) -> str:
        """Return the provided text (becomes a prior tool result).

        Args:
            text: Text to echo back as the tool result.
        """
        return text

    return execute


def _build_submit_subagent(name: str, answer: str):
    """Build a subagent whose only model output submits ``answer``."""
    from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

    bg_model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="submit",
                tool_arguments={"answer": answer},
            ),
        ],
    )
    return subagent_factory(
        name=name,
        description=f"Background {name} subagent.",
        prompt=f"You are a {name} agent.",
        model=bg_model,
    )


def _build_blocking_subagent(name: str, outputs: list[ModelOutput] | None = None):
    """Build a subagent that parks in 'running' state until cancellation.

    By default its only model output calls ``_block_helper``. Pass
    ``outputs`` to prepend other turns (e.g. a ``_say_helper`` call to
    seed a last-assistant message) before it blocks.
    """
    from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

    block_call = ModelOutput.for_tool_call(
        model="mockllm/model",
        tool_name="_block_helper",
        tool_arguments={},
    )
    custom_outputs = (outputs or []) + [block_call]
    bg_model = get_model("mockllm/model", custom_outputs=custom_outputs)
    return subagent_factory(
        name=name,
        description=f"Background {name} subagent.",
        prompt=f"You are a {name} agent.",
        model=bg_model,
        extra_tools=[_block_helper(), _say_helper()],
    )


def _build_erroring_subagent(name: str, message: str = "boom"):
    """Build a subagent whose model raises during generate.

    The raise is a plain ``RuntimeError`` (an ``Exception``, not a
    ``BaseException``), so it exercises ``_run_background``'s
    record-and-propagate path: the failure must reach the sample runner.
    """
    from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

    def _raise(input, tools, tool_choice, config):
        raise RuntimeError(message)

    bg_model = get_model("mockllm/model", custom_outputs=_raise)
    return subagent_factory(
        name=name,
        description=f"Erroring {name} subagent.",
        prompt=f"You are a {name} agent.",
        model=bg_model,
    )


def _build_limited_subagent(name: str, limits):
    """Build a subagent with scoped ``limits`` and a single submit output.

    With a tight limit (e.g. ``message_limit(1)``) the subagent trips the
    limit before completing; the ``apply_limits(catch_errors=True)`` scope
    in ``_run_background`` converts it to a ``"Subagent '…' stopped: …"``
    result, proving limits are enforced inside the background child.
    """
    from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

    bg_model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="submit",
                tool_arguments={"answer": "should-not-reach"},
            ),
        ],
    )
    return subagent_factory(
        name=name,
        description=f"Limited {name} subagent.",
        prompt=f"You are a {name} agent.",
        model=bg_model,
        limits=limits,
    )


def _agent_call(
    subagent_type: str | None = None, prompt: str = "go", background: bool = True
) -> ModelOutput:
    """As `_spawn`; `subagent_type` is omitted for single-subagent tools."""
    args: dict[str, object] = {"prompt": prompt, "background": background}
    if subagent_type is not None:
        args["subagent_type"] = subagent_type
    return ModelOutput.for_tool_call(
        model="mockllm/model", tool_name="agent", tool_arguments=args
    )


def _tool_call(tool_name: str, **arguments) -> ModelOutput:
    return ModelOutput.for_tool_call(
        model="mockllm/model",
        tool_name=tool_name,
        tool_arguments=arguments,
    )


# ---------------------------------------------------------------------------
# Unit tests: parameter resolution and registry primitives
# ---------------------------------------------------------------------------


class TestResolveBackground:
    def test_true_default_cap(self) -> None:
        assert _resolve_background(True) == (True, DEFAULT_MAX_BACKGROUND)

    def test_false_disables(self) -> None:
        assert _resolve_background(False) == (False, 0)

    def test_positive_int_sets_cap(self) -> None:
        assert _resolve_background(4) == (True, 4)
        assert _resolve_background(1) == (True, 1)
        assert _resolve_background(100) == (True, 100)

    def test_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="positive integer"):
            _resolve_background(0)

    def test_negative_raises(self) -> None:
        with pytest.raises(ValueError, match="positive integer"):
            _resolve_background(-1)

    def test_non_bool_non_int_raises(self) -> None:
        with pytest.raises(ValueError):
            _resolve_background("yes")  # type: ignore[arg-type]


class TestBackgroundRegistry:
    def test_counter_monotonic(self) -> None:
        reg = BackgroundRegistry(max_background=8)
        assert reg.next_id() == "AGENT-1"
        assert reg.next_id() == "AGENT-2"
        assert reg.next_id() == "AGENT-3"

    def test_running_count_excludes_terminal(self) -> None:
        reg = BackgroundRegistry(max_background=8)
        import anyio

        f1 = AgentFuture(agent_id="AGENT-1", span_id="x", subagent_name="r")
        f2 = AgentFuture(agent_id="AGENT-2", span_id="y", subagent_name="r")
        f2.status = "completed"
        f3 = AgentFuture(agent_id="AGENT-3", span_id="z", subagent_name="r")
        f3.status = "cancelled"
        f4 = AgentFuture(agent_id="AGENT-4", span_id="w", subagent_name="r")
        f4.status = "errored"
        reg.futures["AGENT-1"] = f1
        reg.futures["AGENT-2"] = f2
        reg.futures["AGENT-3"] = f3
        reg.futures["AGENT-4"] = f4
        # only f1 is running
        assert reg.running_count() == 1
        _ = anyio  # silence import-only check

    def test_active_background_agents_no_registry(self) -> None:
        # Outside a deepagent context, returns empty list (not error).
        assert active_background_agents() == []


# ---------------------------------------------------------------------------
# Schema tests: background=True vs False produces different agent tool shapes
# ---------------------------------------------------------------------------


class TestAgentToolSchema:
    def test_background_enabled_includes_param(self) -> None:
        from inspect_ai.agent._deepagent.agent_tool import agent_tool
        from inspect_ai.tool._tool_info import parse_tool_info

        sa = subagent(
            name="research",
            description="Gather info.",
            prompt="You are a research assistant.",
        )
        tool_obj = agent_tool(subagents=[sa], background_enabled=True)
        info = parse_tool_info(tool_obj)
        # Parameter is in the schema with a description.
        assert "background" in info.parameters.properties
        bg_param = info.parameters.properties["background"]
        assert bg_param.type == "boolean"
        assert bg_param.default is False
        assert bg_param.description and "background" in bg_param.description.lower()

    def test_background_disabled_omits_param(self) -> None:
        from inspect_ai.agent._deepagent.agent_tool import agent_tool
        from inspect_ai.tool._tool_info import parse_tool_info

        sa = subagent(
            name="research",
            description="Gather info.",
            prompt="You are a research assistant.",
        )
        tool_obj = agent_tool(subagents=[sa], background_enabled=False)
        info = parse_tool_info(tool_obj)
        # Parameter is completely absent from the schema.
        assert "background" not in info.parameters.properties


# ---------------------------------------------------------------------------
# E2E tests via mockllm
# ---------------------------------------------------------------------------


class TestBackgroundSpawn:
    """E2E test for the basic spawn path via mockllm.

    Multi-spawn and cap tests are unit-level (see ``TestDispatchBackground``
    below) because mockllm's shared output queue makes ordering across
    concurrent agents unreliable — the background subagent and parent
    pull from the same queue at unpredictable interleavings.
    """

    def test_basic_spawn_returns_handle(self) -> None:
        """agent(background=True) returns 'Dispatched AGENT-N.' immediately."""
        # Give the background subagent its own mockllm so the parent and the
        # background child don't race on a single shared custom_outputs queue.
        bg_sa = _build_submit_subagent("general", "background-done")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_sa]},
            outputs=[
                _spawn(prompt="Do background work."),
                _submit("parent-done"),
            ],
        )
        assert result["status"] == "success"
        agent_events = [
            e
            for e in result["events"]
            if isinstance(e, ToolEvent) and e.function == "agent"
        ]
        assert len(agent_events) == 1
        assert "AGENT-1" in str(agent_events[0].result)
        assert "Dispatched" in str(agent_events[0].result)

    def test_background_false_no_background_param(self) -> None:
        """deepagent(background=False) → agent tool has no background param."""
        # Spawning with background=True should fail because the parameter
        # isn't on the tool — model passes an unknown kwarg.
        result = _eval_deepagent(
            agent_kwargs={"background": False},
            outputs=[
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="agent",
                    tool_arguments={
                        "subagent_type": "general",
                        "prompt": "Some prompt.",
                        "background": True,
                    },
                ),
                _submit("sync-result"),
                _submit("parent"),
            ],
        )
        agent_events = [
            e
            for e in result["events"]
            if isinstance(e, ToolEvent) and e.function == "agent"
        ]
        assert len(agent_events) == 1
        # If background arg was rejected by schema validation, error is set;
        # if dispatch ran sync, no "Dispatched AGENT-" handle appears.
        assert agent_events[0].error is not None or "Dispatched AGENT-" not in str(
            agent_events[0].result
        )


class TestDispatchBackground:
    """Unit tests against _dispatch_background.

    Covers cap behaviour and the monotonic counter without mockllm
    concurrency complications. Uses an in-loop anyio test so we can
    construct AgentFuture (needs an event loop for CancelScope) and use
    background() (needs sample.tg). The tests don't actually run a real
    subagent — they call _dispatch_background directly and assert on
    registry mutations.
    """

    @staticmethod
    def _stub_future(reg: BackgroundRegistry, name: str = "general") -> AgentFuture:
        """Manually allocate a running AgentFuture in the registry.

        Simulates a successful spawn without actually running anything.
        """
        import anyio

        agent_id = reg.next_id()
        future = AgentFuture(
            agent_id=agent_id,
            span_id="x",
            subagent_name=name,
            cancel_scope=anyio.CancelScope(),
            started_at=anyio.current_time(),
        )
        reg.futures[agent_id] = future
        return future

    async def test_counter_monotonic_across_spawns(self) -> None:
        """Sequential next_id() calls produce AGENT-1, AGENT-2, AGENT-3."""
        reg = BackgroundRegistry(max_background=8)
        with background_registry(reg):
            f1 = self._stub_future(reg)
            f2 = self._stub_future(reg)
            f3 = self._stub_future(reg)
            assert f1.agent_id == "AGENT-1"
            assert f2.agent_id == "AGENT-2"
            assert f3.agent_id == "AGENT-3"
            assert list(reg.futures.keys()) == ["AGENT-1", "AGENT-2", "AGENT-3"]

    async def test_counter_never_reuses_after_completion(self) -> None:
        """Completing AGENT-1 doesn't free the name — the next spawn is AGENT-2."""
        reg = BackgroundRegistry(max_background=8)
        with background_registry(reg):
            f1 = self._stub_future(reg)
            f1.status = "completed"
            f2 = self._stub_future(reg)
            assert f2.agent_id == "AGENT-2"

    async def test_cap_check_blocks_at_max(self) -> None:
        """When running_count() >= max_background, _dispatch_background raises."""
        from inspect_ai.agent._deepagent.agent_tool import _dispatch_background
        from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

        reg = BackgroundRegistry(max_background=2)
        with background_registry(reg):
            self._stub_future(reg)
            self._stub_future(reg)
            # Both running; cap is 2 → next dispatch should raise.
            sa = subagent_factory(
                name="general",
                description="d",
                prompt="p",
            )

            async def dummy_agent(state):
                return state

            with pytest.raises(Exception) as exc_info:
                _dispatch_background(
                    child_agent=dummy_agent,
                    sa=sa,
                    dispatch_input="ignored",
                    span_id="x",
                    forked=False,
                    from_message=None,
                )
            assert "Maximum 2" in str(exc_info.value)
            assert "agent_wait" in str(exc_info.value)

    async def test_cap_check_excludes_terminal_futures(self) -> None:
        """Completed/cancelled/errored futures don't count toward the cap."""
        from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

        reg = BackgroundRegistry(max_background=2)
        with background_registry(reg):
            # 5 futures, but only 1 running — cap of 2 still has 1 slot left.
            f1 = self._stub_future(reg)
            f2 = self._stub_future(reg)
            f3 = self._stub_future(reg)
            f4 = self._stub_future(reg)
            self._stub_future(reg)  # AGENT-5 stays running
            f1.status = "completed"
            f2.status = "cancelled"
            f3.status = "errored"
            f4.status = "completed"
            # AGENT-5 is the only running one
            assert reg.running_count() == 1
            # A new dispatch should NOT be blocked (1 < 2).
            # (We don't actually dispatch — just verify the count.)
            _ = subagent_factory  # marker; subagent factory imported for parity

    async def test_no_registry_raises_clear_error(self) -> None:
        """Calling _dispatch_background outside a deepagent context raises."""
        from inspect_ai.agent._deepagent.agent_tool import _dispatch_background
        from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

        # No registry set on the contextvar
        sa = subagent_factory(name="general", description="d", prompt="p")

        async def dummy_agent(state):
            return state

        with pytest.raises(Exception) as exc_info:
            _dispatch_background(
                child_agent=dummy_agent,
                sa=sa,
                dispatch_input="ignored",
                span_id="x",
                forked=False,
                from_message=None,
            )
        assert "Background dispatch is not available" in str(exc_info.value)


class TestBackgroundExecution:
    """E2E tests that exercise actual background execution.

    Each subagent gets its own mockllm instance so the parent's and the
    background's model output queues don't compete on shared state.
    ``get_model("mockllm/model", custom_outputs=...)`` bypasses memoization
    (see ``model/_model.py:1701-1702``) so each call returns a fresh queue.
    """

    @staticmethod
    def _build_subagent(name: str, outputs: list[ModelOutput]):
        """Construct a subagent with its own mockllm instance."""
        from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

        bg_model = get_model("mockllm/model", custom_outputs=outputs)
        return subagent_factory(
            name=name,
            description=f"Background {name} subagent.",
            prompt=f"You are a {name} agent.",
            model=bg_model,
        )

    def test_background_subagent_actually_runs(self) -> None:
        """Spawn a background subagent that submits its answer.

        Parent waits via the test helper and confirms the bg completed
        with the expected answer.
        """
        bg_sa = self._build_subagent(
            "research",
            [
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="submit",
                    tool_arguments={"answer": "found X"},
                ),
            ],
        )
        parent_outputs = [
            _spawn(prompt="Find X."),
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="_wait_test_helper",
                tool_arguments={"agent_id": "AGENT-1"},
            ),
            _submit("done"),
        ]
        result = _eval_deepagent(
            agent_kwargs={
                "subagents": [bg_sa],
                "tools": [_wait_test_helper()],
            },
            outputs=parent_outputs,
        )
        assert result["status"] == "success"
        wait_events = [
            e
            for e in result["events"]
            if isinstance(e, ToolEvent) and e.function == "_wait_test_helper"
        ]
        assert len(wait_events) == 1
        assert "completed:found X" in str(wait_events[0].result)

    def test_multiple_backgrounds_run_concurrently(self) -> None:
        """Spawn two background subagents with different models.

        Wait for both, verify each completed with its own answer.
        """
        bg_a = self._build_subagent(
            "alpha",
            [
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="submit",
                    tool_arguments={"answer": "alpha-done"},
                ),
            ],
        )
        bg_b = self._build_subagent(
            "beta",
            [
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="submit",
                    tool_arguments={"answer": "beta-done"},
                ),
            ],
        )
        parent_outputs = [
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="agent",
                tool_arguments={
                    "subagent_type": "alpha",
                    "prompt": "Do A.",
                    "background": True,
                },
            ),
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="agent",
                tool_arguments={
                    "subagent_type": "beta",
                    "prompt": "Do B.",
                    "background": True,
                },
            ),
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="_wait_test_helper",
                tool_arguments={"agent_id": "AGENT-1"},
            ),
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="_wait_test_helper",
                tool_arguments={"agent_id": "AGENT-2"},
            ),
            _submit("done"),
        ]
        result = _eval_deepagent(
            agent_kwargs={
                "subagents": [bg_a, bg_b],
                "tools": [_wait_test_helper()],
            },
            outputs=parent_outputs,
        )
        assert result["status"] == "success"
        wait_events = [
            e
            for e in result["events"]
            if isinstance(e, ToolEvent) and e.function == "_wait_test_helper"
        ]
        assert len(wait_events) == 2
        results = [str(e.result) for e in wait_events]
        assert "completed:alpha-done" in results[0]
        assert "completed:beta-done" in results[1]

    def test_e2e_cap_rejection(self) -> None:
        """E2E cap test: with background=2, the third spawn attempt fails.

        The first two background subagents must remain in "running"
        state when the third spawn is attempted, otherwise the cap check
        (which counts only running futures) won't fire. We give each bg
        a tool that blocks indefinitely; they get cancelled at sample end.
        """
        from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

        @tool
        def _block_helper() -> Tool:
            """Test-only tool that blocks until the sample is cancelled."""

            async def execute() -> str:
                """Block forever (returns only via cancellation)."""
                import anyio

                await anyio.sleep(60)
                return "done"

            return execute

        def _build_blocking_subagent(name: str):
            """Build a subagent whose only model output calls _block_helper.

            The subagent stays in 'running' state until cancellation.
            """
            bg_model = get_model(
                "mockllm/model",
                custom_outputs=[
                    ModelOutput.for_tool_call(
                        model="mockllm/model",
                        tool_name="_block_helper",
                        tool_arguments={},
                    ),
                ],
            )
            return subagent_factory(
                name=name,
                description=f"Background {name} subagent.",
                prompt=f"You are a {name} agent.",
                model=bg_model,
                extra_tools=[_block_helper()],
            )

        bg_a = _build_blocking_subagent("alpha")
        bg_b = _build_blocking_subagent("beta")
        bg_c = _build_blocking_subagent("gamma")  # never actually spawned

        parent_outputs = [
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="agent",
                tool_arguments={
                    "subagent_type": "alpha",
                    "prompt": "A",
                    "background": True,
                },
            ),
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="agent",
                tool_arguments={
                    "subagent_type": "beta",
                    "prompt": "B",
                    "background": True,
                },
            ),
            ModelOutput.for_tool_call(
                model="mockllm/model",
                tool_name="agent",
                tool_arguments={
                    "subagent_type": "gamma",
                    "prompt": "C — should fail at cap",
                    "background": True,
                },
            ),
            _submit("done"),
        ]
        result = _eval_deepagent(
            agent_kwargs={
                "background": 2,
                "subagents": [bg_a, bg_b, bg_c],
            },
            outputs=parent_outputs,
        )
        assert result["status"] == "success"
        agent_events = [
            e
            for e in result["events"]
            if isinstance(e, ToolEvent) and e.function == "agent"
        ]
        assert len(agent_events) == 3
        assert agent_events[0].error is None
        assert agent_events[1].error is None
        assert agent_events[2].error is not None
        assert "Maximum 2" in agent_events[2].error.message


class TestRegistryIsolation:
    """ContextVar isolation between nested deepagent scopes — unit-level."""

    async def test_nested_set_creates_fresh_registry(self) -> None:
        """Each ContextVar.set() creates a new scope.

        Resetting the inner token restores the outer registry intact.
        """
        outer = BackgroundRegistry(max_background=8)
        with background_registry(outer):
            # Allocate in outer registry
            outer.next_id()  # AGENT-1
            outer.next_id()  # AGENT-2
            assert outer.counter == 2

            # Set inner registry — outer is shadowed
            inner = BackgroundRegistry(max_background=4)
            with background_registry(inner):
                assert current_background_registry() is inner
                # Inner allocations start from 1
                inner.next_id()  # AGENT-1
                assert inner.counter == 1
                # Outer is untouched
                assert outer.counter == 2

            # After resetting inner, outer is restored
            assert current_background_registry() is outer
            assert outer.counter == 2

    async def test_active_background_agents_reads_current(self) -> None:
        """active_background_agents() returns only the current scope's futures.

        Outer scope's futures are invisible from inner.
        """
        outer = BackgroundRegistry(max_background=8)
        with background_registry(outer):
            # Stub one running future in outer
            import anyio

            outer.futures["AGENT-1"] = AgentFuture(
                agent_id="AGENT-1",
                span_id="x",
                subagent_name="general",
                cancel_scope=anyio.CancelScope(),
                started_at=anyio.current_time(),
            )
            assert len(active_background_agents()) == 1

            inner = BackgroundRegistry(max_background=4)
            with background_registry(inner):
                # Inner sees no agents (its own registry is empty)
                assert active_background_agents() == []

            # Restored: outer's one agent is visible again
            assert len(active_background_agents()) == 1


# ---------------------------------------------------------------------------
# Phase 2 — lifecycle tools (agent_status / agent_wait / agent_cancel /
# agent_list)
# ---------------------------------------------------------------------------


def _events_for(result: dict, function: str) -> list[ToolEvent]:
    return [
        e
        for e in result["events"]
        if isinstance(e, ToolEvent) and e.function == function
    ]


class TestLifecycleToolsSurfaced:
    """The four lifecycle tools appear only when background is enabled."""

    def _tool_names(self, da_kwargs: dict) -> set[str]:
        from inspect_ai._util.registry import is_registry_object, registry_info
        from inspect_ai.tool._tool_def import ToolDef

        # Drive a no-op eval and inspect the tools the model was offered by
        # reading the first model event's available tools is overkill; instead
        # build the agent and introspect via a probe tool call is also complex.
        # Simplest: run a minimal eval that immediately submits, then read the
        # tools from the model event.
        result = _eval_deepagent(
            agent_kwargs=da_kwargs,
            outputs=[_submit("done")],
        )
        names: set[str] = set()
        from inspect_ai.event._model import ModelEvent

        for e in result["events"]:
            if isinstance(e, ModelEvent):
                for t in e.tools:
                    names.add(t.name)
                break
        # silence unused imports
        _ = (is_registry_object, registry_info, ToolDef)
        return names

    def test_lifecycle_tools_present_when_enabled(self) -> None:
        names = self._tool_names({})
        assert {"agent_status", "agent_wait", "agent_cancel", "agent_list"} <= names

    def test_lifecycle_tools_absent_when_disabled(self) -> None:
        names = self._tool_names({"background": False})
        assert "agent_status" not in names
        assert "agent_wait" not in names
        assert "agent_cancel" not in names
        assert "agent_list" not in names


class TestAgentStatus:
    def test_status_completed_includes_result(self) -> None:
        bg = _build_submit_subagent("research", "the findings")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _agent_call(),
                # Wait for it first so it is completed when we check status.
                _tool_call("agent_wait", agent_ids=["AGENT-1"]),
                _tool_call("agent_status", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        status_events = _events_for(result, "agent_status")
        assert len(status_events) == 1
        body = str(status_events[0].result)
        assert "AGENT-1" in body
        assert "completed" in body
        assert "the findings" in body

    def test_status_running_reports_running_with_peek_fields(self) -> None:
        # A dispatched agent is "running" from the moment of dispatch until it
        # completes/cancels; this one blocks for 60s, so the peek is always
        # taken while it is running (no scheduling assumptions). We assert the
        # running-status shape (status + the elapsed / message-count peek
        # fields), which is what _format_future_status emits for any running
        # agent. (Last-assistant-message content can't be asserted
        # deterministically without a scheduling barrier the harness lacks.)
        bg = _build_blocking_subagent("worker")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _agent_call(),
                _tool_call("agent_status", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        status_events = _events_for(result, "agent_status")
        assert len(status_events) == 1
        body = str(status_events[0].result)
        assert "AGENT-1" in body
        assert "running" in body
        # Peek fields present
        assert "elapsed" in body
        assert "messages" in body

    def test_status_unknown_id_reports_as_content(self) -> None:
        # Lifecycle tools never raise — an unknown id is reported as
        # content, and the tool call itself succeeds.
        bg = _build_submit_subagent("research", "x")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _tool_call("agent_status", agent_id="AGENT-99"),
                _submit("done"),
            ],
        )
        status_events = _events_for(result, "agent_status")
        assert len(status_events) == 1
        assert status_events[0].error is None
        assert "Unknown agent id" in str(status_events[0].result)


class TestAgentWait:
    def test_wait_all_returns_both(self) -> None:
        bg_a = _build_submit_subagent("alpha", "alpha-result")
        bg_b = _build_submit_subagent("beta", "beta-result")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_a, bg_b]},
            outputs=[
                _agent_call("alpha"),
                _agent_call("beta"),
                _tool_call("agent_wait", agent_ids=["AGENT-1", "AGENT-2"], mode="all"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        wait_events = _events_for(result, "agent_wait")
        assert len(wait_events) == 1
        body = str(wait_events[0].result)
        assert "AGENT-1" in body and "AGENT-2" in body
        assert "alpha-result" in body
        assert "beta-result" in body

    def test_wait_any_returns_on_first(self) -> None:
        # One completes (submit), one blocks. mode="any" must return without
        # waiting for the blocker.
        bg_fast = _build_submit_subagent("fast", "fast-result")
        bg_slow = _build_blocking_subagent("slow")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_fast, bg_slow]},
            outputs=[
                _agent_call("fast"),
                _agent_call("slow"),
                _tool_call("agent_wait", agent_ids=["AGENT-1", "AGENT-2"], mode="any"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        wait_events = _events_for(result, "agent_wait")
        assert len(wait_events) == 1
        body = str(wait_events[0].result)
        # The fast one completed with its result.
        assert "fast-result" in body

    def test_wait_timeout_reports_running(self) -> None:
        bg = _build_blocking_subagent("slow")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _agent_call(),
                _tool_call("agent_wait", agent_ids=["AGENT-1"], timeout=0.2),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        wait_events = _events_for(result, "agent_wait")
        assert len(wait_events) == 1
        body = str(wait_events[0].result)
        # Did not lie — still running after timeout.
        assert "AGENT-1" in body
        assert "running" in body

    def test_wait_empty_ids_reports_as_content(self) -> None:
        bg = _build_submit_subagent("research", "x")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _tool_call("agent_wait", agent_ids=[]),
                _submit("done"),
            ],
        )
        wait_events = _events_for(result, "agent_wait")
        assert len(wait_events) == 1
        assert wait_events[0].error is None
        assert "No agent_ids" in str(wait_events[0].result)

    def test_wait_unknown_id_reports_as_content(self) -> None:
        bg = _build_submit_subagent("research", "x")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _tool_call("agent_wait", agent_ids=["AGENT-77"]),
                _submit("done"),
            ],
        )
        wait_events = _events_for(result, "agent_wait")
        assert len(wait_events) == 1
        assert wait_events[0].error is None
        assert "Unknown agent id" in str(wait_events[0].result)

    def test_wait_mixed_known_and_unknown(self) -> None:
        # A known completed agent plus an unknown id: the known result is
        # returned and the unknown id is noted — no raise.
        bg = _build_submit_subagent("research", "the-result")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _agent_call(),
                _tool_call("agent_wait", agent_ids=["AGENT-1", "AGENT-X"]),
                _submit("done"),
            ],
        )
        wait_events = _events_for(result, "agent_wait")
        assert len(wait_events) == 1
        assert wait_events[0].error is None
        body = str(wait_events[0].result)
        assert "the-result" in body
        assert "AGENT-X" in body


class TestAgentCancel:
    def test_cancel_running_agent(self) -> None:
        bg = _build_blocking_subagent("slow")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _agent_call(),
                _tool_call("agent_cancel", agent_id="AGENT-1"),
                # Confirm via status that it is cancelled.
                _tool_call("agent_status", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        cancel_events = _events_for(result, "agent_cancel")
        assert len(cancel_events) == 1
        assert "AGENT-1" in str(cancel_events[0].result)
        status_events = _events_for(result, "agent_status")
        assert "cancelled" in str(status_events[0].result)

    def test_cancel_completed_is_noop(self) -> None:
        bg = _build_submit_subagent("research", "done-result")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _agent_call(),
                _tool_call("agent_wait", agent_ids=["AGENT-1"]),
                # Cancel after completion — should not error, reports completed.
                _tool_call("agent_cancel", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        cancel_events = _events_for(result, "agent_cancel")
        assert len(cancel_events) == 1
        assert cancel_events[0].error is None
        assert "completed" in str(cancel_events[0].result)


class TestAgentList:
    def test_list_empty(self) -> None:
        bg = _build_submit_subagent("research", "x")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg]},
            outputs=[
                _tool_call("agent_list"),
                _submit("done"),
            ],
        )
        list_events = _events_for(result, "agent_list")
        assert len(list_events) == 1
        assert "No background agents" in str(list_events[0].result)

    def test_list_populated(self) -> None:
        bg_a = _build_submit_subagent("alpha", "a")
        bg_b = _build_submit_subagent("beta", "b")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_a, bg_b]},
            outputs=[
                _agent_call("alpha"),
                _agent_call("beta"),
                _tool_call("agent_wait", agent_ids=["AGENT-1", "AGENT-2"]),
                _tool_call("agent_list"),
                _submit("done"),
            ],
        )
        list_events = _events_for(result, "agent_list")
        assert len(list_events) == 1
        body = str(list_events[0].result)
        assert "AGENT-1" in body and "AGENT-2" in body

    def test_list_status_filter(self) -> None:
        # One completed, one running. Filter to running should show only the
        # blocker.
        bg_done = _build_submit_subagent("done_one", "r")
        bg_run = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_done, bg_run]},
            outputs=[
                _agent_call("done_one"),
                _agent_call("run_one"),
                _tool_call("agent_wait", agent_ids=["AGENT-1"]),  # ensure 1 done
                _tool_call("agent_list", status_filter="running"),
                _submit("done"),
            ],
        )
        list_events = _events_for(result, "agent_list")
        assert len(list_events) == 1
        body = str(list_events[0].result)
        # AGENT-2 (run_one) is the only running one.
        assert "AGENT-2" in body
        assert "AGENT-1" not in body

    def test_list_omits_results_and_stays_brief(self) -> None:
        """agent_list must not embed reports — it is the re-orientation tool.

        Completed futures stay in the registry for the whole sample, so a
        listing that embedded their reports would grow without bound as
        dispatches accumulate. agent_status is the retrieval path.
        """
        report_a = "A" * 40_000
        report_b = "B" * 40_000
        result = _eval_deepagent(
            agent_kwargs={
                "subagents": [
                    _build_submit_subagent("alpha", report_a),
                    _build_submit_subagent("beta", report_b),
                ]
            },
            outputs=[
                _agent_call("alpha"),
                _agent_call("beta"),
                _tool_call("agent_wait", agent_ids=["AGENT-1", "AGENT-2"]),
                _tool_call("agent_list"),
                _tool_call("agent_status", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )

        listing = str(_events_for(result, "agent_list")[0].result)
        assert "AGENT-1" in listing and "AGENT-2" in listing
        assert report_a not in listing and report_b not in listing
        # brief means brief, whatever the reports weigh
        assert len(listing) < 1000
        assert "agent_status" in listing  # points at the retrieval path

        # ...and the retrieval path still returns the report whole
        status = str(_events_for(result, "agent_status")[0].result)
        assert report_a in status


class TestFormatStatusUnit:
    """Unit tests for _format_future_status / _peek_messages."""

    async def test_running_block_truncates_last_message(self) -> None:
        from inspect_ai.agent._agent import AgentState
        from inspect_ai.agent._deepagent.lifecycle_tools import _format_future_status
        from inspect_ai.model._chat_message import ChatMessageAssistant

        future = AgentFuture(
            agent_id="AGENT-1",
            span_id="x",
            subagent_name="research",
            cancel_scope=anyio.CancelScope(),
            started_at=anyio.current_time(),
        )
        big = "Z" * 5000
        future.child_state = AgentState(messages=[ChatMessageAssistant(content=big)])
        block = _format_future_status(future)
        assert "AGENT-1" in block
        assert "running" in block
        # The latest line must be present but truncated well under 5000 chars.
        assert "latest:" in block
        assert len(block) < 4000

    async def test_completed_block_has_result(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _format_future_status

        future = AgentFuture(
            agent_id="AGENT-2",
            span_id="y",
            subagent_name="general",
            cancel_scope=anyio.CancelScope(),
            started_at=anyio.current_time(),
        )
        future.status = "completed"
        future.result = "the answer"
        block = _format_future_status(future)
        assert "AGENT-2" in block
        assert "completed" in block
        assert "the answer" in block

    async def test_init_window_no_child_state(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _format_future_status

        future = AgentFuture(
            agent_id="AGENT-3",
            span_id="z",
            subagent_name="research",
            cancel_scope=anyio.CancelScope(),
            started_at=anyio.current_time(),
        )
        # child_state is None (default) — should not raise.
        block = _format_future_status(future)
        assert "AGENT-3" in block
        assert "running" in block
        assert "messages: 0" in block

    async def test_errored_block_has_error(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _format_future_status

        future = AgentFuture(
            agent_id="AGENT-4",
            span_id="e",
            subagent_name="general",
            cancel_scope=anyio.CancelScope(),
            started_at=anyio.current_time(),
        )
        future.status = "errored"
        future.error = "RuntimeError: boom"
        block = _format_future_status(future)
        assert "AGENT-4" in block
        assert "errored" in block
        assert "boom" in block

    async def test_cancelled_block_header_only(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _format_future_status

        future = AgentFuture(
            agent_id="AGENT-5",
            span_id="c",
            subagent_name="general",
            cancel_scope=anyio.CancelScope(),
            started_at=anyio.current_time(),
        )
        future.status = "cancelled"
        block = _format_future_status(future)
        assert "AGENT-5" in block
        assert "cancelled" in block
        # header only — no elapsed/peek/result lines
        assert "elapsed" not in block
        assert "latest" not in block


class TestLifecycleViewers:
    """Custom ToolCallViewer titles render from call arguments."""

    def test_status_viewer_title(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _status_viewer
        from inspect_ai.tool._tool_call import ToolCall

        view = _status_viewer(
            ToolCall(id="1", function="agent_status", arguments={"agent_id": "AGENT-1"})
        )
        assert view.call is not None
        assert view.call.title == "agent_status: AGENT-1"

    def test_wait_viewer_title(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _wait_viewer
        from inspect_ai.tool._tool_call import ToolCall

        view = _wait_viewer(
            ToolCall(
                id="1",
                function="agent_wait",
                arguments={"agent_ids": ["AGENT-1", "AGENT-2"], "mode": "any"},
            )
        )
        assert view.call is not None
        assert view.call.title == "agent_wait: AGENT-1, AGENT-2 (any)"

    def test_list_viewer_title_filtered(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _list_viewer
        from inspect_ai.tool._tool_call import ToolCall

        view = _list_viewer(
            ToolCall(
                id="1",
                function="agent_list",
                arguments={"status_filter": "running"},
            )
        )
        assert view.call is not None
        assert view.call.title == "agent_list: running"


# ---------------------------------------------------------------------------
# Phase 4: periodic background-agent reminder (via on_continue)
# ---------------------------------------------------------------------------


def _idle(text: str = "still working") -> ModelOutput:
    """A parent turn with no tool calls (advances the reminder counter)."""
    return ModelOutput.from_content(model="mockllm/model", content=text)


def _reminder_messages(result: dict) -> list:
    """Parent ChatMessageUser reminders injected by the on_continue wrapper."""
    from inspect_ai.model._chat_message import ChatMessageUser

    return [
        m
        for m in result["messages"]
        if isinstance(m, ChatMessageUser) and "Automatic reminder" in m.text
    ]


class TestUsedBackgroundTool:
    """Unit tests for the interaction detector that gates the counter."""

    def _state(self, *tool_calls):
        from inspect_ai.agent._agent import AgentState
        from inspect_ai.model._chat_message import ChatMessageAssistant

        return AgentState(
            messages=[
                ChatMessageAssistant(
                    content="thinking", tool_calls=list(tool_calls) or None
                )
            ]
        )

    def _call(self, function: str, **arguments):
        from inspect_ai.tool._tool_call import ToolCall

        return ToolCall(id="1", function=function, arguments=arguments)

    def test_lifecycle_tool_detected(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _used_background_tool

        for name in ("agent_status", "agent_wait", "agent_cancel", "agent_list"):
            assert _used_background_tool(self._state(self._call(name))) is True

    def test_background_dispatch_detected(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _used_background_tool

        st = self._state(
            self._call("agent", subagent_type="r", prompt="go", background=True)
        )
        assert _used_background_tool(st) is True

    def test_sync_dispatch_not_detected(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _used_background_tool

        st = self._state(
            self._call("agent", subagent_type="r", prompt="go", background=False)
        )
        assert _used_background_tool(st) is False

    def test_neutral_tool_not_detected(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _used_background_tool

        assert _used_background_tool(self._state(self._call("bash"))) is False

    def test_text_only_turn_not_detected(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _used_background_tool

        assert _used_background_tool(self._state()) is False

    def test_no_assistant_message(self) -> None:
        from inspect_ai.agent._agent import AgentState
        from inspect_ai.agent._deepagent.lifecycle_tools import _used_background_tool

        assert _used_background_tool(AgentState(messages=[])) is False


class TestBackgroundReminderMessage:
    """Unit tests for the passive reminder formatter."""

    def _future(self, agent_id: str, name: str, status: str = "running") -> AgentFuture:
        future = AgentFuture(
            agent_id=agent_id,
            span_id="x",
            subagent_name=name,
            cancel_scope=anyio.CancelScope(),
            started_at=anyio.current_time(),
        )
        future.status = status  # type: ignore[assignment]
        return future

    async def test_running_is_passive_no_collect_line(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        msg = background_reminder_message([self._future("AGENT-1", "research")])
        assert msg is not None
        text = msg.text
        assert "AGENT-1" in text and "research" in text
        assert "no action needed" in text.lower()
        assert "Still running" in text
        # running agents must not be framed as something to collect
        assert "collect" not in text.lower()

    async def test_completed_has_collect_line(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        msg = background_reminder_message(
            [self._future("AGENT-2", "general", "completed")]
        )
        assert msg is not None
        assert "collect" in msg.text.lower()
        assert "agent_status('AGENT-2')" in msg.text

    async def test_errored_listed_as_finished(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        msg = background_reminder_message(
            [self._future("AGENT-3", "general", "errored")]
        )
        assert msg is not None
        assert "AGENT-3" in msg.text
        assert "errored" in msg.text

    async def test_only_cancelled_returns_none(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        assert (
            background_reminder_message(
                [self._future("AGENT-4", "general", "cancelled")]
            )
            is None
        )

    async def test_empty_returns_none(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        assert background_reminder_message([]) is None

    async def test_excludes_notified_finished(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        # a finish the model has already been shown (notified) is dropped from
        # the "collect" list; the uncollected one is still listed
        msg = background_reminder_message(
            [
                self._future("AGENT-1", "research", "completed"),
                self._future("AGENT-2", "general", "completed"),
            ],
            notified={"AGENT-1"},
        )
        assert msg is not None
        assert "AGENT-2" in msg.text
        assert "AGENT-1" not in msg.text

    async def test_all_finished_notified_returns_none(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        # nothing running, the only finish already seen -> nothing to remind
        assert (
            background_reminder_message(
                [self._future("AGENT-1", "general", "completed")],
                notified={"AGENT-1"},
            )
            is None
        )

    async def test_running_listed_even_when_finish_notified(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_reminder_message,
        )

        # the running section is unaffected by notified (it is current state)
        msg = background_reminder_message(
            [
                self._future("AGENT-1", "research", "completed"),
                self._future("AGENT-2", "general", "running"),
            ],
            notified={"AGENT-1"},
        )
        assert msg is not None
        assert "AGENT-2" in msg.text and "Still running" in msg.text
        assert "AGENT-1" not in msg.text


class TestReminderE2E:
    """End-to-end: the on_continue forgetting-backstop reminder."""

    def test_fires_after_idle_turns(self) -> None:
        bg_run = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_run]},
            outputs=[
                _agent_call(),  # dispatch (counter resets to 0)
                _idle(),  # 1
                _idle(),  # 2
                _idle(),  # 3
                _idle(),  # 4
                _idle(),  # 5 -> reminder injected
                _submit("done"),
            ],
        )
        reminders = _reminder_messages(result)
        assert len(reminders) >= 1
        text = reminders[0].text
        assert "AGENT-1" in text
        assert "run_one" in text
        assert "Still running" in text

    def test_resets_on_interaction(self) -> None:
        # 4 idles, an agent_status interaction (resets), then 4 more idles.
        # The counter never reaches REMINDER_INTERVAL (5), so no reminder.
        bg_run = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_run]},
            outputs=[
                _agent_call(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _tool_call("agent_status", agent_id="AGENT-1"),  # resets counter
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _submit("done"),
            ],
            message_limit=40,
        )
        assert _reminder_messages(result) == []

    def test_no_reminder_when_no_agents(self) -> None:
        # Background enabled but nothing dispatched -> never inject.
        result = _eval_deepagent(
            agent_kwargs={"background": True},
            outputs=[
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _submit("done"),
            ],
        )
        assert _reminder_messages(result) == []

    def test_no_reminder_when_disabled(self) -> None:
        # background=False installs no wrapper at all.
        result = _eval_deepagent(
            agent_kwargs={"background": False},
            outputs=[
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _submit("done"),
            ],
        )
        assert _reminder_messages(result) == []

    def test_composes_with_callable_on_continue(self) -> None:
        # A user-supplied on_continue is still invoked, and the reminder
        # rides along on top of it.
        from inspect_ai.agent._agent import AgentState

        calls = {"n": 0}

        async def my_continue(state: AgentState) -> bool:
            calls["n"] += 1
            return True

        bg_run = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [bg_run], "on_continue": my_continue},
            outputs=[
                _agent_call(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _submit("done"),
            ],
        )
        assert calls["n"] >= 5
        assert len(_reminder_messages(result)) >= 1

    def test_composes_with_str_on_continue(self) -> None:
        # A str on_continue is injected on idle (stop) turns; when a reminder
        # is due it is appended to that string (same user message).
        bg_run = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={
                "subagents": [bg_run],
                "on_continue": "Carry on with the plan.",
            },
            outputs=[
                _agent_call(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _idle(),
                _submit("done"),
            ],
        )
        from inspect_ai.model._chat_message import ChatMessageUser

        user_texts = [
            m.text for m in result["messages"] if isinstance(m, ChatMessageUser)
        ]
        # the custom continue string is used on idle turns
        assert any("Carry on with the plan." in t for t in user_texts)
        # the reminder rides along in the same message it is appended to
        combined = [
            t
            for t in user_texts
            if "Carry on with the plan." in t and "Automatic reminder" in t
        ]
        assert len(combined) >= 1


# ---------------------------------------------------------------------------
# Phase 5 Tier 1 — correctness-critical: limits, errors, fork, abandon
# ---------------------------------------------------------------------------


class TestBackgroundLimits:
    """Limits are enforced inside background subagents (Phase 1 requirement)."""

    def test_sa_limits_stop_background_child(self) -> None:
        # A scoped limit on the subagent is checked inside background() and
        # converts to a "stopped" result via apply_limits(catch_errors=True).
        capped = _build_limited_subagent("capped", [message_limit(1)])
        result = _eval_deepagent(
            agent_kwargs={"subagents": [capped], "tools": [_wait_test_helper()]},
            outputs=[
                _agent_call(prompt="go"),
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        waits = _events_for(result, "_wait_test_helper")
        assert len(waits) == 1
        body = str(waits[0].result)
        assert "stopped" in body
        assert "limit" in body.lower()

    def test_background_child_runs_in_sample_context(self) -> None:
        # The child's agent span and model usage are recorded in the sample —
        # evidence it ran under the sample's contextvar tree (the same
        # propagation path sample-level limits rely on).
        worker = _build_submit_subagent("worker", "the-bg-answer")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [worker], "tools": [_wait_test_helper()]},
            outputs=[
                _agent_call(prompt="go"),
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        span_names = [
            getattr(e, "name", None)
            for e in result["events"]
            if e.event == "span_begin"
        ]
        assert "worker" in span_names
        total = sum(u.total_tokens for u in result["log"].stats.model_usage.values())
        assert total > 0


async def _run_child_spending(
    limits: list[Limit], inner_limit: int | None
) -> AgentFuture:
    """Run a background child whose agent spends 2 tokens, checked.

    With `inner_limit`, the spend is inside a plain `with token_limit()`
    block the agent enters.
    """
    from inspect_ai.agent import AgentState
    from inspect_ai.agent._deepagent.agent_tool import _run_background

    async def child(state: AgentState) -> AgentState:
        with token_limit(inner_limit) if inner_limit else nullcontext():
            record_model_usage(ModelUsage(total_tokens=2))
            check_limits()
        return state

    future = AgentFuture(
        agent_id="AGENT-1",
        span_id="test-limits",
        subagent_name="worker",
        cancel_scope=anyio.CancelScope(),
    )
    await _run_background(
        future,
        child,
        _build_limited_subagent("worker", limits),
        "go",
        future.span_id,
        False,
        None,
    )
    return future


class TestBackgroundChildOwnership:
    """A background child catches only when it has limits of its own."""

    async def test_child_without_limits_passes_a_limit_entered_inside_it(
        self,
    ) -> None:
        with pytest.raises(LimitExceededError) as exc_info:
            await _run_child_spending([], inner_limit=1)
        assert exc_info.value.limit == 1

    async def test_child_with_limits_reports_a_limit_entered_inside_it(
        self,
    ) -> None:
        future = await _run_child_spending([token_limit(100)], inner_limit=1)
        assert future.status == "completed"
        assert future.result == (
            "Subagent 'worker' stopped: Token limit exceeded. value: 2; limit: 1"
        )

    async def test_child_with_limits_passes_its_parents_limit(self) -> None:
        with token_limit(1) as parent:
            with pytest.raises(LimitExceededError) as exc_info:
                await _run_child_spending([token_limit(100)], inner_limit=None)
        assert exc_info.value.source is parent

    async def test_sync_subagent_reports_its_limit_swallowed_in_the_agent(
        self,
    ) -> None:
        from inspect_ai.agent import AgentState
        from inspect_ai.agent._deepagent.agent_tool import _dispatch

        async def child(state: AgentState) -> AgentState:
            try:
                record_model_usage(ModelUsage(total_tokens=2))
                check_limits()
            except LimitExceededError:
                pass
            return state

        result = await _dispatch(
            child, _build_limited_subagent("worker", [token_limit(1)]), "go"
        )
        assert result == (
            "Subagent 'worker' stopped: Token limit exceeded. value: 2; limit: 1"
        )


class TestBackgroundErrors:
    """Unexpected subagent failures fail the sample in either dispatch mode."""

    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("fail_on_error", [False, True])
    def test_error_fails_sample(self, background: bool, fail_on_error: bool) -> None:
        boomer = _build_erroring_subagent("boomer", "kaboom")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [boomer], "tools": [_wait_test_helper()]},
            outputs=[
                _agent_call(prompt="go", background=background),
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _submit("done"),
            ],
            fail_on_error=fail_on_error,
        )
        assert result["status"] == ("error" if fail_on_error else "success")
        sample = result["log"].samples[0]
        assert sample.error is not None
        assert "kaboom" in sample.error.message

    @pytest.mark.parametrize("background", [False, True])
    @pytest.mark.parametrize("error_type", [RuntimeError, ToolError])
    def test_tool_errors(self, background: bool, error_type: type[Exception]) -> None:
        @tool
        def fail() -> Tool:
            async def execute() -> str:
                """Raise a tool or infrastructure error."""
                raise error_type("sandbox failure")

            return execute

        worker = subagent(
            name="worker",
            description="Failing worker.",
            prompt="Do the task.",
            tools=[fail()],
            model=get_model(
                "mockllm/model",
                custom_outputs=[_tool_call("fail"), _submit("recovered")],
            ),
        )
        result = _eval_deepagent(
            agent_kwargs={"subagents": [worker], "tools": [_wait_test_helper()]},
            outputs=[
                _agent_call(background=background),
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        sample = result["log"].samples[0]
        if error_type is ToolError:
            assert result["status"] == "success"
            assert sample.error is None
        else:
            assert result["status"] == "error"
            assert sample.error is not None
            assert "sandbox failure" in sample.error.message

    def test_background_error_is_retried(self) -> None:
        from inspect_ai.model import ChatMessage, ChatMessageTool, GenerateConfig
        from inspect_ai.tool import ToolChoice, ToolInfo

        worker_calls = 0

        def worker_output(
            input: list[ChatMessage],
            tools: list[ToolInfo],
            tool_choice: ToolChoice,
            config: GenerateConfig,
        ) -> ModelOutput:
            nonlocal worker_calls
            worker_calls += 1
            if worker_calls == 1:
                raise RuntimeError("temporary infrastructure failure")
            return _submit("recovered")

        def parent_output(
            input: list[ChatMessage],
            tools: list[ToolInfo],
            tool_choice: ToolChoice,
            config: GenerateConfig,
        ) -> ModelOutput:
            called = {m.function for m in input if isinstance(m, ChatMessageTool)}
            if "agent" not in called:
                return _agent_call()
            if "_wait_test_helper" not in called:
                return _tool_call("_wait_test_helper", agent_id="AGENT-1")
            return _submit("done")

        worker = subagent(
            name="worker",
            description="Retrying worker.",
            prompt="Do the task.",
            model=get_model("mockllm/model", custom_outputs=worker_output),
        )
        task = Task(
            solver=deepagent(
                subagents=[worker],
                tools=[_wait_test_helper()],
                background=True,
                submit=True,
            )
        )
        log = eval(
            task,
            model=get_model("mockllm/model", custom_outputs=parent_output),
            retry_on_error=1,
        )[0]
        assert log.status == "success"
        assert worker_calls == 2
        assert log.samples is not None
        sample = log.samples[0]
        assert sample.error is None
        assert sample.error_retries is not None
        assert len(sample.error_retries) == 1
        assert "temporary infrastructure failure" in sample.error_retries[0].message

    async def test_error_settles_future_and_propagates(self) -> None:
        from inspect_ai.agent import AgentState
        from inspect_ai.agent._deepagent.agent_tool import _run_background

        error = RuntimeError("infrastructure failed")

        async def fail(state: AgentState) -> AgentState:
            raise error

        future = AgentFuture(
            agent_id="AGENT-1",
            span_id="test-error",
            subagent_name="worker",
            cancel_scope=anyio.CancelScope(),
        )
        with pytest.raises(RuntimeError) as caught:
            await _run_background(
                future,
                fail,
                _build_erroring_subagent("worker"),
                "go",
                future.span_id,
                False,
                None,
            )
        assert caught.value is error
        assert future.status == "errored"
        assert future.error == "RuntimeError: infrastructure failed"
        assert future.done.is_set()


def _build_refusing_subagent(name: str):
    """Build a subagent that refuses once, then submits if allowed to continue."""
    from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

    bg_model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.from_content(
                model="mockllm/model",
                content="I cannot help with that.",
                stop_reason="content_filter",
            ),
            _submit("refusal handled"),
        ],
    )
    return subagent_factory(
        name=name,
        description=f"Refusing {name} subagent.",
        prompt=f"You are a {name} agent.",
        model=bg_model,
    )


class TestRefusals:
    """Under fail_on_refusal a subagent refusal fails the sample, foreground or background."""

    def _eval(self, background: bool, monkeypatch: pytest.MonkeyPatch) -> tuple:
        worker_errors: list[str] = []
        monkeypatch.setattr(
            "inspect_ai.util._background.logger.error",
            lambda msg, *args, **kwargs: worker_errors.append(str(msg)),
        )
        refuser = _build_refusing_subagent("refuser")
        da = deepagent(
            subagents=[refuser],
            tools=[_wait_test_helper()],
            submit=True,
            background=True,
            # the default (3) would need four refusal outputs per attempt
            retry_refusals=None,
        )
        task = Task(dataset=[Sample(input="Do the task")], solver=da, message_limit=30)
        model = get_model(
            "mockllm/model",
            custom_outputs=[
                _agent_call(prompt="go", background=background),
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        log = eval(task, model=model, fail_on_refusal=True, fail_on_error=False)[0]
        return log, worker_errors

    def test_background_refusal_fails_sample(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log, worker_errors = self._eval(True, monkeypatch)
        assert log.samples
        error = log.samples[0].error
        assert error is not None
        assert "Model refusal (mockllm/model)" in error.message
        # propagated as sample control flow, not double-reported as a worker failure
        assert not any("Background worker error" in e for e in worker_errors)

    def test_foreground_refusal_fails_sample(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log, _ = self._eval(False, monkeypatch)
        assert log.samples
        error = log.samples[0].error
        assert error is not None
        assert "Model refusal (mockllm/model)" in error.message

    def test_refusal_without_option_does_not_fail_sample(self) -> None:
        """Without fail_on_refusal the background refusal is just the subagent's output."""
        refuser = _build_refusing_subagent("refuser")
        result = _eval_deepagent(
            agent_kwargs={
                "subagents": [refuser],
                "tools": [_wait_test_helper()],
                "retry_refusals": None,
            },
            outputs=[
                _agent_call(prompt="go"),
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"


class TestForkedBackground:
    """fork=True works with background=True (forked timeline-branch path)."""

    def test_forked_background_completes(self) -> None:
        from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

        bg_model = get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="submit",
                    tool_arguments={"answer": "forked-result"},
                ),
            ],
        )
        forked = subagent_factory(
            name="forked_worker",
            description="Forked worker subagent.",
            prompt="You are a forked worker.",
            model=bg_model,
            fork=True,
        )
        result = _eval_deepagent(
            agent_kwargs={"subagents": [forked], "tools": [_wait_test_helper()]},
            outputs=[
                _agent_call(prompt="investigate"),
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        waits = _events_for(result, "_wait_test_helper")
        assert len(waits) == 1
        body = str(waits[0].result)
        assert "forked-result" in body


class TestAbandonOnExit:
    """The parent may exit while a background child is still running."""

    def test_parent_exits_without_waiting(self) -> None:
        # Spawn a 60s blocker, then submit immediately without waiting. The
        # sample completes successfully and the child is abandoned (cancelled
        # at sample teardown). If abandonment were broken the test would stall
        # on the blocker rather than returning promptly.
        blocker = _build_blocking_subagent("runner")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [blocker]},
            outputs=[
                _agent_call(prompt="go"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        agent_events = _events_for(result, "agent")
        assert len(agent_events) == 1
        assert "AGENT-1" in str(agent_events[0].result)


def _capture_background_registry(captured: list[BackgroundRegistry]) -> Tool:
    """Build a parent tool that records the deepagent's background registry."""

    @tool
    def capture_background_registry() -> Tool:
        """Record the current deepagent background registry."""

        async def execute() -> str:
            """Record the active background registry."""
            registry = current_background_registry()
            assert registry is not None
            captured.append(registry)
            return "captured"

        return execute

    return capture_background_registry()


def _eval_in_scorer(
    run_in_scorer: Callable[[TaskState], Awaitable[None]], **eval_kwargs: Any
) -> EvalLog:
    """Eval one sample whose scorer awaits ``run_in_scorer`` after the solver."""

    @scorer(metrics=[accuracy()])
    def run_after_solver() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            await run_in_scorer(state)
            return Score(value=1.0)

        return score

    task = Task(
        dataset=[Sample(input="Solve this.", target="done")],
        solver=[generate()],
        scorer=run_after_solver(),
    )
    solver_model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", "done")],
    )
    return eval(task, model=solver_model, **eval_kwargs)[0]


class TestNoLiveSampleTaskGroup:
    """Background dispatch when the sample's task group cannot take children.

    The sample runner cancels its task group when the solver chain finishes,
    so a deepagent that starts in a scorer owns the task group its children
    run in. Inside a solver, children keep the sample-scoped lifetime.
    """

    def test_scorer_dispatches_and_waits_for_background_agent(self) -> None:
        from inspect_ai.agent._agent import AgentState

        reviewer = _build_submit_subagent("reviewer", "reviewed")
        reviewer_model = get_model(
            "mockllm/model",
            custom_outputs=[
                _agent_call(prompt="Review the completed solver output."),
                _tool_call("agent_wait", agent_ids=["AGENT-1"], mode="all"),
                _submit("scorecard complete"),
            ],
        )

        async def review(state: TaskState) -> None:
            review_agent = deepagent(
                subagents=[reviewer],
                model=reviewer_model,
                background=True,
                submit=True,
            )
            await review_agent(AgentState(messages=list(state.messages)))

        log = _eval_in_scorer(review)

        assert log.status == "success"
        assert log.samples is not None
        events = log.samples[0].events
        agent_events = [
            e for e in events if isinstance(e, ToolEvent) and e.function == "agent"
        ]
        assert len(agent_events) == 1
        assert agent_events[0].error is None
        wait_events = [
            e for e in events if isinstance(e, ToolEvent) and e.function == "agent_wait"
        ]
        assert len(wait_events) == 1
        assert wait_events[0].error is None
        assert "completed" in str(wait_events[0].result)
        assert "reviewed" in str(wait_events[0].result)

    def test_solver_child_outlives_parent_until_sample_teardown(self) -> None:
        from inspect_ai.agent._agent import AgentState

        captured: list[BackgroundRegistry] = []
        status_after_return: list[str] = []
        agent = deepagent(
            subagents=[_build_blocking_subagent("runner")],
            tools=[_capture_background_registry(captured)],
            model=get_model(
                "mockllm/model",
                custom_outputs=[
                    _agent_call(prompt="go"),
                    _tool_call("capture_background_registry"),
                    _submit("done"),
                ],
            ),
            background=True,
            submit=True,
        )

        @solver
        def run_agent() -> Solver:
            async def solve(state: TaskState, generate: Generate) -> TaskState:
                await agent(AgentState(messages=list(state.messages)))
                status_after_return.append(captured[0].futures["AGENT-1"].status)
                return state

            return solve

        log = eval(
            Task(dataset=[Sample(input="Do work.")], solver=[run_agent()]),
            model="mockllm/model",
        )[0]

        assert log.status == "success"
        assert status_after_return == ["running"]
        future = captured[0].futures["AGENT-1"]
        assert future.status == "cancelled"
        assert future.done.is_set()

    def test_scorer_parent_return_cancels_children(self) -> None:
        from inspect_ai.agent._agent import AgentState

        captured: list[BackgroundRegistry] = []
        agent = deepagent(
            subagents=[_build_blocking_subagent("runner")],
            tools=[_capture_background_registry(captured)],
            model=get_model(
                "mockllm/model",
                custom_outputs=[
                    _agent_call(prompt="go"),
                    _tool_call("capture_background_registry"),
                    _submit("done"),
                ],
            ),
            background=True,
            submit=True,
        )

        async def run_agent(state: TaskState) -> None:
            # The child blocks for 60s, so returning promptly proves it was
            # cancelled rather than awaited.
            with anyio.fail_after(30):
                await agent(AgentState(messages=list(state.messages)))

        log = _eval_in_scorer(run_agent)

        assert log.status == "success"
        assert log.samples is not None and log.samples[0].error is None
        future = captured[0].futures["AGENT-1"]
        assert future.status == "cancelled"
        assert future.done.is_set()

    def test_scorer_parent_failure_cancels_children_and_keeps_cause(self) -> None:
        from inspect_ai.agent._agent import AgentState

        captured: list[BackgroundRegistry] = []
        errors: list[RuntimeError] = []
        calls = 0

        def parent_output(input, tools, tool_choice, config):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _agent_call(prompt="go")
            if calls == 2:
                return _tool_call("capture_background_registry")
            raise RuntimeError("root failure") from ValueError("root cause")

        agent = deepagent(
            subagents=[_build_blocking_subagent("runner")],
            tools=[_capture_background_registry(captured)],
            model=get_model("mockllm/model", custom_outputs=parent_output),
            background=True,
            submit=True,
        )

        async def run_agent(state: TaskState) -> None:
            with anyio.fail_after(30):
                try:
                    await agent(AgentState(messages=list(state.messages)))
                except RuntimeError as ex:
                    errors.append(ex)

        log = _eval_in_scorer(run_agent)

        assert log.status == "success"
        assert [str(ex) for ex in errors] == ["root failure"]
        assert isinstance(errors[0].__cause__, ValueError)
        future = captured[0].futures["AGENT-1"]
        assert future.status == "cancelled"
        assert future.done.is_set()

    def test_scorer_parent_cancellation_cancels_children(self) -> None:
        from inspect_ai.agent._agent import AgentState

        captured: list[BackgroundRegistry] = []
        cancelled: list[bool] = []

        async def run_agent(state: TaskState) -> None:
            with anyio.fail_after(30):
                with anyio.CancelScope() as cancel_scope:

                    @tool
                    def cancel_parent() -> Tool:
                        """Cancel the scope enclosing the deepagent."""

                        async def execute() -> str:
                            """Cancel the enclosing scope."""
                            cancel_scope.cancel()
                            await anyio.sleep(0)
                            return "unreachable"

                        return execute

                    agent = deepagent(
                        subagents=[_build_blocking_subagent("runner")],
                        tools=[_capture_background_registry(captured), cancel_parent()],
                        model=get_model(
                            "mockllm/model",
                            custom_outputs=[
                                _agent_call(prompt="go"),
                                _tool_call("capture_background_registry"),
                                _tool_call("cancel_parent"),
                            ],
                        ),
                        background=True,
                        submit=True,
                    )
                    await agent(AgentState(messages=list(state.messages)))
            cancelled.append(cancel_scope.cancel_called)

        log = _eval_in_scorer(run_agent)

        assert log.status == "success"
        assert cancelled == [True]
        future = captured[0].futures["AGENT-1"]
        assert future.status == "cancelled"
        assert future.done.is_set()

    def test_scorer_parent_exception_group_reaches_caller_intact(self) -> None:
        from inspect_ai.agent._agent import AgentState

        errors: list[ExceptionGroup] = []

        def parent_output(input, tools, tool_choice, config):
            raise ExceptionGroup("grp", [ValueError("a"), KeyError("b")])

        agent = deepagent(
            subagents=[_build_submit_subagent("helper", "done")],
            model=get_model("mockllm/model", custom_outputs=parent_output),
            background=True,
            submit=True,
        )

        async def run_agent(state: TaskState) -> None:
            try:
                await agent(AgentState(messages=list(state.messages)))
            except ExceptionGroup as ex:
                errors.append(ex)

        log = _eval_in_scorer(run_agent)

        assert log.status == "success"
        assert len(errors) == 1
        assert errors[0].message == "grp"
        assert [type(ex) for ex in errors[0].exceptions] == [ValueError, KeyError]

    @pytest.mark.parametrize("background", [False, True])
    def test_scorer_parent_saved_cancellation_reaches_caller(
        self, background: bool
    ) -> None:
        # A library may save a cancellation from a scope it cancelled itself
        # and re-raise it after that scope exits. The owned task group's own
        # cancel must not absorb it and turn it into a normal return.
        from inspect_ai.agent._agent import AgentState

        escaped: list[BaseException] = []

        async def parent_output(input, tools, tool_choice, config):
            saved: BaseException | None = None
            with anyio.CancelScope() as scope:
                scope.cancel()
                try:
                    await anyio.sleep(10)
                except anyio.get_cancelled_exc_class() as ex:
                    saved = ex
            assert saved is not None
            raise saved

        agent = deepagent(
            subagents=[_build_submit_subagent("helper", "done")],
            model=get_model("mockllm/model", custom_outputs=parent_output),
            background=background,
            submit=True,
        )

        async def run_agent(state: TaskState) -> None:
            try:
                await agent(AgentState(messages=list(state.messages)))
            except anyio.get_cancelled_exc_class() as ex:
                escaped.append(ex)
                raise

        log = _eval_in_scorer(run_agent)

        assert len(escaped) == 1
        assert log.samples is not None
        assert log.samples[0].error is not None
        assert not log.samples[0].scores

    def test_scorer_child_refusal_reaches_caller(self) -> None:
        from inspect_ai.agent._agent import AgentState
        from inspect_ai.model._model import ModelRefusalError

        raised: list[BaseException] = []
        agent = deepagent(
            subagents=[_build_refusing_subagent("refuser")],
            tools=[_wait_test_helper()],
            model=get_model(
                "mockllm/model",
                custom_outputs=[
                    _agent_call(prompt="go"),
                    _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                    _submit("done"),
                ],
            ),
            background=True,
            submit=True,
            retry_refusals=None,
        )

        async def run_agent(state: TaskState) -> None:
            try:
                await agent(AgentState(messages=list(state.messages)))
            except BaseException as ex:
                raised.append(ex)
                raise

        log = _eval_in_scorer(run_agent, fail_on_refusal=True, fail_on_error=False)

        assert [type(ex) for ex in raised] == [ModelRefusalError]
        assert log.samples is not None
        error = log.samples[0].error
        assert error is not None
        assert "Model refusal (mockllm/model)" in error.message


class _TaskGroupTarget:
    """A background target over an anyio task group."""

    def __init__(self, tg: TaskGroup) -> None:
        self._tg = tg
        self.started = 0

    def start_soon(
        self,
        func: Callable[[Unpack[PosArgsT]], Coroutine[Any, Any, Any]],
        *args: Unpack[PosArgsT],
    ) -> None:
        self.started += 1
        self._tg.start_soon(func, *args)


class _ClosedTarget:
    """A background target that refuses new work, as a closed owner does."""

    def start_soon(
        self,
        func: Callable[[Unpack[PosArgsT]], Coroutine[Any, Any, Any]],
        *args: Unpack[PosArgsT],
    ) -> None:
        raise RuntimeError("target closed")


@contextmanager
def _target(target: BackgroundTarget | None) -> Iterator[None]:
    token = background_target.set(target)
    try:
        yield
    finally:
        background_target.reset(token)


def _dispatch_dummy() -> str:
    async def dummy_agent(state):
        return state

    return _dispatch_background(
        child_agent=dummy_agent,
        sa=subagent(name="general", description="d", prompt="p"),
        dispatch_input="ignored",
        span_id="x",
        forked=False,
        from_message=None,
    )


class TestBackgroundTarget:
    """Children start in ``background_target`` when it is set."""

    def test_solver_child_runs_in_target(self) -> None:
        from inspect_ai.agent._agent import AgentState

        captured: list[BackgroundRegistry] = []
        observed: dict[str, object] = {}
        agent = deepagent(
            subagents=[_build_blocking_subagent("runner")],
            tools=[_capture_background_registry(captured)],
            model=get_model(
                "mockllm/model",
                custom_outputs=[
                    _agent_call(prompt="go"),
                    _tool_call("capture_background_registry"),
                    _submit("done"),
                ],
            ),
            background=True,
            submit=True,
        )

        @solver
        def run_agent() -> Solver:
            async def solve(state: TaskState, generate: Generate) -> TaskState:
                async with anyio.create_task_group() as tg:
                    target = _TaskGroupTarget(tg)
                    with _target(target):
                        await agent(AgentState(messages=list(state.messages)))
                    observed["started"] = target.started
                    observed["after_return"] = captured[0].futures["AGENT-1"].status
                    tg.cancel_scope.cancel()
                # The sample's task group is still live here, so the child
                # was cancelled by the target's group, not by sample teardown.
                observed["after_cancel"] = captured[0].futures["AGENT-1"].status
                return state

            return solve

        log = eval(
            Task(dataset=[Sample(input="Do work.")], solver=[run_agent()]),
            model="mockllm/model",
        )[0]

        assert log.status == "success"
        assert observed == {
            "started": 1,
            "after_return": "running",
            "after_cancel": "cancelled",
        }

    async def test_owned_task_group_steps_aside_for_target(self) -> None:
        # Outside a sample there is no live sample task group, so without a
        # target the registry owns one.
        registry = BackgroundRegistry(max_background=1)
        async with registry.owned_task_group():
            assert registry._task_group is not None

        async with anyio.create_task_group() as tg:
            with _target(_TaskGroupTarget(tg)):
                async with registry.owned_task_group():
                    assert registry._task_group is None

    @pytest.mark.parametrize("change", ["set", "reset", "replaced"])
    async def test_dispatch_refused_when_target_changes(self, change: str) -> None:
        async with anyio.create_task_group() as tg:
            first, second = _TaskGroupTarget(tg), _TaskGroupTarget(tg)
            entry = None if change == "set" else first
            later = None if change == "reset" else second
            registry = BackgroundRegistry(max_background=1)
            with _target(entry):
                async with registry.owned_task_group():
                    with background_registry(registry), _target(later):
                        with pytest.raises(ToolError, match="target changed"):
                            _dispatch_dummy()

        assert registry.futures == {}
        assert first.started == second.started == 0

    async def test_dispatch_unregisters_future_when_target_raises(self) -> None:
        registry = BackgroundRegistry(max_background=1)
        with _target(_ClosedTarget()):
            async with registry.owned_task_group():
                with background_registry(registry):
                    with pytest.raises(RuntimeError, match="target closed"):
                        _dispatch_dummy()

        assert registry.futures == {}
        assert registry.running_count() == 0

        # The failed start gave its id back, so the next dispatch reuses it.
        async with anyio.create_task_group() as tg:
            target = _TaskGroupTarget(tg)
            with _target(target):
                async with registry.owned_task_group():
                    with background_registry(registry):
                        assert _dispatch_dummy() == "Dispatched AGENT-1."
            tg.cancel_scope.cancel()
        assert list(registry.futures) == ["AGENT-1"]
        assert target.started == 1

    def test_scorer_child_runs_in_target(self) -> None:
        from inspect_ai.agent._agent import AgentState

        captured: list[BackgroundRegistry] = []
        started: list[int] = []
        reviewer_model = get_model(
            "mockllm/model",
            custom_outputs=[
                _agent_call(prompt="Review the completed solver output."),
                _tool_call("capture_background_registry"),
                _tool_call("agent_wait", agent_ids=["AGENT-1"], mode="all"),
                _submit("scorecard complete"),
            ],
        )
        review_agent = deepagent(
            subagents=[_build_submit_subagent("reviewer", "reviewed")],
            tools=[_capture_background_registry(captured)],
            model=reviewer_model,
            background=True,
            submit=True,
        )

        async def review(state: TaskState) -> None:
            async with anyio.create_task_group() as tg:
                target = _TaskGroupTarget(tg)
                with _target(target):
                    await review_agent(AgentState(messages=list(state.messages)))
                started.append(target.started)

        log = _eval_in_scorer(review)

        assert log.status == "success"
        assert started == [1]
        # The sample's task group is cancelled during scoring, so the child
        # completing shows it ran in the target.
        future = captured[0].futures["AGENT-1"]
        assert future.status == "completed"
        assert future.result is not None and "reviewed" in future.result

    def test_nested_deepagent_children_run_in_same_target(self) -> None:
        from inspect_ai.agent._agent import AgentState

        captured: list[BackgroundRegistry] = []
        observed: dict[str, object] = {}
        inner = deepagent(
            subagents=[_build_blocking_subagent("inner_runner")],
            tools=[_capture_background_registry(captured)],
            model=get_model(
                "mockllm/model",
                custom_outputs=[
                    _agent_call(prompt="go"),
                    _tool_call("capture_background_registry"),
                    _submit("inner done"),
                ],
            ),
            background=True,
            submit=True,
        )

        @tool
        def run_inner() -> Tool:
            """Run a nested deepagent."""

            async def execute() -> str:
                """Run the nested deepagent to completion."""
                await inner(AgentState(messages=[ChatMessageUser(content="go")]))
                return "inner returned"

            return execute

        outer = deepagent(
            subagents=[_build_blocking_subagent("outer_runner")],
            tools=[_capture_background_registry(captured), run_inner()],
            model=get_model(
                "mockllm/model",
                custom_outputs=[
                    _agent_call(prompt="go"),
                    _tool_call("capture_background_registry"),
                    _tool_call("run_inner"),
                    _submit("done"),
                ],
            ),
            background=True,
            submit=True,
        )

        @solver
        def run_agent() -> Solver:
            async def solve(state: TaskState, generate: Generate) -> TaskState:
                async with anyio.create_task_group() as tg:
                    target = _TaskGroupTarget(tg)
                    with _target(target):
                        await outer(AgentState(messages=list(state.messages)))
                    observed["started"] = target.started
                    tg.cancel_scope.cancel()
                observed["statuses"] = [
                    registry.futures["AGENT-1"].status for registry in captured
                ]
                return state

            return solve

        log = eval(
            Task(dataset=[Sample(input="Do work.")], solver=[run_agent()]),
            model="mockllm/model",
        )[0]

        assert log.status == "success"
        assert len(captured) == 2 and captured[0] is not captured[1]
        assert observed == {"started": 2, "statuses": ["cancelled", "cancelled"]}


# ---------------------------------------------------------------------------
# Phase 5 Tier 2 — async edge branches
# ---------------------------------------------------------------------------


class TestAgentWaitPartialTimeout:
    """agent_wait timeout paths that return honest partial results."""

    def test_wait_all_partial_on_timeout(self) -> None:
        # mode="all" with one completed + one still blocking → on timeout,
        # both are reported honestly (one completed, one running).
        done = _build_submit_subagent("done_one", "done-1")
        run = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [done, run]},
            outputs=[
                _agent_call("done_one"),
                _agent_call("run_one"),
                # ensure AGENT-1 has completed before the partial wait
                _tool_call("agent_wait", agent_ids=["AGENT-1"]),
                _tool_call(
                    "agent_wait",
                    agent_ids=["AGENT-1", "AGENT-2"],
                    mode="all",
                    timeout=0.2,
                ),
                _submit("done"),
            ],
        )
        body = str(_events_for(result, "agent_wait")[-1].result)
        assert "AGENT-1" in body and "completed" in body
        assert "AGENT-2" in body and "running" in body

    def test_wait_any_all_blocking_times_out(self) -> None:
        # mode="any" where every agent blocks → returns after the timeout with
        # all reported running (no hang, no false completion).
        a = _build_blocking_subagent("blk_a")
        b = _build_blocking_subagent("blk_b")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [a, b]},
            outputs=[
                _agent_call("blk_a"),
                _agent_call("blk_b"),
                _tool_call(
                    "agent_wait",
                    agent_ids=["AGENT-1", "AGENT-2"],
                    mode="any",
                    timeout=0.2,
                ),
                _submit("done"),
            ],
        )
        body = str(_events_for(result, "agent_wait")[-1].result)
        assert "AGENT-1" in body and "AGENT-2" in body
        assert "running" in body


class TestReminderComposition:
    """on_continue composition branches the existing reminder tests don't hit."""

    def test_on_continue_returning_agentstate(self) -> None:
        from inspect_ai.agent._agent import AgentState
        from inspect_ai.model._chat_message import ChatMessageUser

        async def my_continue(state: AgentState) -> AgentState:
            # return a fresh AgentState (replaces messages); the reminder must
            # be appended to the messages THIS state carries
            return AgentState(
                messages=list(state.messages)
                + [ChatMessageUser(content="custom-state-marker")]
            )

        blocker = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [blocker], "on_continue": my_continue},
            outputs=[_agent_call()] + [_idle()] * 5 + [_submit("done")],
        )
        user_texts = [
            m.text for m in result["messages"] if isinstance(m, ChatMessageUser)
        ]
        assert any("custom-state-marker" in t for t in user_texts)
        assert len(_reminder_messages(result)) >= 1

    def test_on_continue_false_suppresses_reminder(self) -> None:
        from inspect_ai.agent._agent import AgentState

        calls = {"n": 0}

        async def my_continue(state: AgentState) -> bool:
            calls["n"] += 1
            # True for the dispatch turn + 4 idles, then False on the turn the
            # counter reaches REMINDER_INTERVAL (5) — exercising the
            # `result is False` suppression branch with the counter at threshold
            return calls["n"] < 6

        blocker = _build_blocking_subagent("run_one")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [blocker], "on_continue": my_continue},
            outputs=[_agent_call()] + [_idle()] * 5 + [_submit("done")],
        )
        assert calls["n"] >= 6
        assert _reminder_messages(result) == []


# ---------------------------------------------------------------------------
# Eager completion notification (push) — option C
# ---------------------------------------------------------------------------


def _completion_messages(result: dict) -> list:
    """Parent ChatMessageUser eager completion notices injected by on_continue."""
    from inspect_ai.model._chat_message import ChatMessageUser

    return [
        m
        for m in result["messages"]
        if isinstance(m, ChatMessageUser) and "Automatic update" in m.text
    ]


def _mk_future(agent_id: str, name: str, status: str = "running") -> AgentFuture:
    # started_at/cancel_scope left at loop-free defaults so this helper works
    # in both sync and async unit tests (no running event loop required).
    f = AgentFuture(
        agent_id=agent_id,
        span_id="x",
        subagent_name=name,
    )
    f.status = status  # type: ignore[assignment]
    return f


class TestBackgroundCompletionMessage:
    """Unit tests for the terse eager completion formatter."""

    def test_lists_completed_and_errored(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_completion_message,
        )

        msg = background_completion_message(
            [
                _mk_future("AGENT-1", "research", "completed"),
                _mk_future("AGENT-2", "audit", "errored"),
            ]
        )
        assert msg is not None
        assert "Automatic update" in msg
        assert "AGENT-1" in msg and "research" in msg and "completed" in msg
        assert "AGENT-2" in msg and "audit" in msg and "errored" in msg
        # collection-only: points at agent_status, never inlines the result
        assert "agent_status('AGENT-1')" in msg

    def test_empty_returns_none(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            background_completion_message,
        )

        assert background_completion_message([]) is None


class TestNoteSeenTerminal:
    """Unit tests for the terminal-seen recorder (the eager-push dedup source).

    It records the status the tool ACTUALLY rendered: only currently-terminal
    (completed/errored) agents — never running (so a peek at a live agent does
    not suppress its later completion push) and never cancelled (never pushed).
    """

    def test_records_only_terminal(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import _note_seen_terminal

        reg = BackgroundRegistry(max_background=8)
        _note_seen_terminal(
            reg,
            [
                _mk_future("AGENT-1", "r", "completed"),
                _mk_future("AGENT-2", "r", "running"),
                _mk_future("AGENT-3", "r", "errored"),
                _mk_future("AGENT-4", "r", "cancelled"),
            ],
        )
        assert reg.notified == {"AGENT-1", "AGENT-3"}


class TestEagerCompletionOnContinue:
    """Drive the on_continue wrapper against a real registry.

    A real ``BackgroundRegistry`` (installed via ``background_registry``) gives
    deterministic control over the eager push (registry futures + the
    ``notified`` dedup set) and the periodic backstop (the idle-turn counter),
    without depending on background completion timing.
    """

    def _registry(self, *futures: AgentFuture) -> BackgroundRegistry:
        reg = BackgroundRegistry(max_background=8)
        for f in futures:
            reg.futures[f.agent_id] = f
        return reg

    def _idle_state(self, *tool_calls):
        from inspect_ai.agent._agent import AgentState
        from inspect_ai.model._chat_message import ChatMessageAssistant

        return AgentState(
            messages=[
                ChatMessageAssistant(
                    content="working", tool_calls=list(tool_calls) or None
                )
            ]
        )

    def _call(self, function: str, **arguments):
        from inspect_ai.tool._tool_call import ToolCall

        return ToolCall(id="1", function=function, arguments=arguments)

    async def test_pushes_on_completion_once(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import background_on_continue

        reg = self._registry(_mk_future("AGENT-1", "research", "completed"))
        with background_registry(reg):
            execute = background_on_continue(None)
            first = await execute(self._idle_state())
            assert isinstance(first, str)
            assert "[Automatic update]" in first
            assert "AGENT-1" in first and "research" in first and "completed" in first
            # not re-announced on a subsequent turn
            assert await execute(self._idle_state()) is True

    async def test_pushes_errored(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import background_on_continue

        reg = self._registry(_mk_future("AGENT-2", "audit", "errored"))
        with background_registry(reg):
            res = await background_on_continue(None)(self._idle_state())
        assert isinstance(res, str)
        assert "[Automatic update]" in res and "AGENT-2" in res and "errored" in res

    async def test_cancelled_not_pushed(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import background_on_continue

        reg = self._registry(_mk_future("AGENT-3", "x", "cancelled"))
        with background_registry(reg):
            # cancelled is excluded from the eager push (and the periodic reminder)
            assert await background_on_continue(None)(self._idle_state()) is True

    async def test_already_notified_not_pushed(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import background_on_continue

        # a finish the model was already shown (notified) is not re-pushed
        reg = self._registry(_mk_future("AGENT-1", "research", "completed"))
        reg.notified.add("AGENT-1")
        with background_registry(reg):
            assert await background_on_continue(None)(self._idle_state()) is True

    async def test_disabled_constant_no_push(self, monkeypatch) -> None:
        from inspect_ai.agent._deepagent import lifecycle_tools

        monkeypatch.setattr(lifecycle_tools, "EAGER_COMPLETION_NOTIFY", False)
        reg = self._registry(_mk_future("AGENT-1", "research", "completed"))
        with background_registry(reg):
            assert (
                await lifecycle_tools.background_on_continue(None)(self._idle_state())
                is True
            )

    async def test_merges_with_periodic_reminder(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import background_on_continue

        running = _mk_future("AGENT-1", "research", "running")
        finishing = _mk_future("AGENT-2", "audit", "running")
        reg = self._registry(running, finishing)
        with background_registry(reg):
            execute = background_on_continue(None)
            # 4 idle turns: both running, counter climbs to 4 -> nothing injected
            for _ in range(4):
                assert await execute(self._idle_state()) is True

            # turn 5: AGENT-2 finishes AND the counter hits REMINDER_INTERVAL, so
            # the eager push (AGENT-2) and periodic reminder (AGENT-1) merge
            finishing.status = "completed"
            res = await execute(self._idle_state())
        assert isinstance(res, str)
        assert "[Automatic update]" in res  # eager completion (AGENT-2)
        assert "Automatic reminder" in res  # periodic backstop (AGENT-1)
        assert "AGENT-1" in res and "AGENT-2" in res

    async def test_periodic_reminder_excludes_collected_finish(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import background_on_continue

        # AGENT-1 finished (gets eagerly pushed -> notified); AGENT-2 keeps running
        done = _mk_future("AGENT-1", "research", "completed")
        running = _mk_future("AGENT-2", "audit", "running")
        reg = self._registry(done, running)
        with background_registry(reg):
            execute = background_on_continue(None)
            # turn 1: eager push announces AGENT-1, marking it notified
            first = await execute(self._idle_state())
            assert isinstance(first, str) and "AGENT-1" in first
            # turns 2-5: idle; the periodic backstop fires at REMINDER_INTERVAL
            last: bool | str | object = True
            for _ in range(4):
                last = await execute(self._idle_state())
        assert isinstance(last, str)
        assert "Automatic reminder" in last
        assert "AGENT-2" in last  # still running -> listed
        # already collected/pushed -> the backstop does NOT re-nag about it
        assert "AGENT-1" not in last


class TestEagerDedupAcrossTools:
    """Dedup is driven by what a lifecycle tool ACTUALLY showed the model.

    Closes the High review gap: referencing an id is not the same as seeing it
    finish. A status/wait that showed an agent as *running* must NOT suppress
    the later completion push.
    """

    def _idle_state(self):
        from inspect_ai.agent._agent import AgentState
        from inspect_ai.model._chat_message import ChatMessageAssistant

        return AgentState(messages=[ChatMessageAssistant(content="working")])

    async def test_status_while_running_then_completes_still_pushes(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            agent_status,
            background_on_continue,
        )

        running = _mk_future("AGENT-1", "research", "running")
        reg = BackgroundRegistry(max_background=8)
        reg.futures["AGENT-1"] = running
        with background_registry(reg):
            # model peeks at the still-running agent: shows "running", records nothing
            shown = str(await agent_status()(agent_id="AGENT-1"))
            assert "running" in shown
            assert reg.notified == set()

            # the agent later completes -> the completion is still pushed
            running.status = "completed"
            res = await background_on_continue(None)(self._idle_state())
        assert isinstance(res, str)
        assert "[Automatic update]" in res and "AGENT-1" in res

    async def test_wait_any_returns_on_sibling_other_still_pushes(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import (
            agent_wait,
            background_on_continue,
        )

        first = _mk_future("AGENT-1", "research", "completed")
        first.done.set()  # already finished -> agent_wait(any) returns immediately
        second = _mk_future("AGENT-2", "audit", "running")
        reg = BackgroundRegistry(max_background=8)
        reg.futures["AGENT-1"] = first
        reg.futures["AGENT-2"] = second
        with background_registry(reg):
            # wait(any) returns as soon as AGENT-1 is done; AGENT-2 shown running
            shown = str(
                await agent_wait()(
                    agent_ids=["AGENT-1", "AGENT-2"], mode="any", timeout=2.0
                )
            )
            assert "AGENT-2" in shown and "running" in shown
            # only the agent shown terminal is recorded
            assert reg.notified == {"AGENT-1"}

            # AGENT-2 later completes -> still pushed; AGENT-1 already seen, not
            second.status = "completed"
            res = await background_on_continue(None)(self._idle_state())
        assert isinstance(res, str)
        assert "[Automatic update]" in res
        assert "AGENT-2" in res and "AGENT-1" not in res


class TestEagerCompletionE2E:
    """End-to-end: the eager completion push through a real eval()."""

    def test_pushes_completion(self) -> None:
        done = _build_submit_subagent("done_one", "result-A")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [done], "tools": [_wait_test_helper()]},
            outputs=[
                _agent_call(),
                # _wait_test_helper is not a lifecycle tool, so it deterministically
                # blocks until completion WITHOUT marking AGENT-1 as collected
                _tool_call("_wait_test_helper", agent_id="AGENT-1"),
                _idle(),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        msgs = _completion_messages(result)
        assert len(msgs) == 1
        text = msgs[0].text
        assert "AGENT-1" in text and "done_one" in text and "completed" in text


class TestErroredCancelledDisplay:
    """agent_status / agent_list render errored and cancelled agents."""

    async def test_status_and_list_show_errored(self) -> None:
        from inspect_ai.agent._deepagent.lifecycle_tools import agent_list, agent_status

        future = _mk_future("AGENT-1", "boomer2", "errored")
        future.error = "RuntimeError: splat"
        future.done.set()
        registry = BackgroundRegistry(max_background=8)
        registry.futures[future.agent_id] = future
        with background_registry(registry):
            status = str(await agent_status()(agent_id="AGENT-1"))
            listing = str(await agent_list()())
        assert "AGENT-1" in status and "errored" in status and "splat" in status
        assert "AGENT-1" in listing and "errored" in listing

    def test_list_shows_cancelled(self) -> None:
        blocker = _build_blocking_subagent("run_c")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [blocker]},
            outputs=[
                _agent_call(),
                _tool_call("agent_cancel", agent_id="AGENT-1"),
                _tool_call("agent_list"),
                _submit("done"),
            ],
        )
        listing = str(_events_for(result, "agent_list")[0].result)
        assert "AGENT-1" in listing and "cancelled" in listing


# ---------------------------------------------------------------------------
# Code-review fixes — regression tests
# ---------------------------------------------------------------------------


@tool
def _loop_helper() -> Tool:
    """Test-only no-op tool used to grow a child's conversation length."""

    async def execute() -> str:
        """Return a constant so the child keeps looping."""
        return "ok"

    return execute


def _build_looping_subagent(name: str):
    """A subagent that calls ``_loop_helper`` forever (until a limit stops it).

    Its model is a callable that always returns the same tool call, so the
    child's react loop never submits — it grows its conversation until a
    message/token limit fires inside the background child.
    """
    from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

    def _always_loop(input, tools, tool_choice, config):
        return ModelOutput.for_tool_call(
            model="mockllm/model",
            tool_name="_loop_helper",
            tool_arguments={},
        )

    bg_model = get_model("mockllm/model", custom_outputs=_always_loop)
    return subagent_factory(
        name=name,
        description=f"Looping {name} subagent.",
        prompt=f"You are a {name} agent.",
        model=bg_model,
        extra_tools=[_loop_helper()],
    )


@tool
def _shield_block_helper() -> Tool:
    """Test-only tool that ignores cancellation for ~1s, then parks.

    The shielded sleep makes the child slow to settle after a cancel so
    ``agent_cancel``'s bounded settle-wait elapses and reports "pending".
    """

    async def execute() -> str:
        """Sleep shielded (delays cancellation), then block."""
        import anyio

        with anyio.CancelScope(shield=True):
            await anyio.sleep(1.0)
        await anyio.sleep(60)
        return "done"

    return execute


def _build_shielded_subagent(name: str):
    """A subagent that parks in ``_shield_block_helper`` (slow to cancel)."""
    from inspect_ai.agent._deepagent.subagent import subagent as subagent_factory

    block_call = ModelOutput.for_tool_call(
        model="mockllm/model",
        tool_name="_shield_block_helper",
        tool_arguments={},
    )
    bg_model = get_model("mockllm/model", custom_outputs=[block_call])
    return subagent_factory(
        name=name,
        description=f"Shielded {name} subagent.",
        prompt=f"You are a {name} agent.",
        model=bg_model,
        extra_tools=[_shield_block_helper()],
    )


class TestPromptReflectsBackgroundSetting:
    """The model-facing system prompt matches the background switch.

    Regression: deepagent() built the system prompt without threading the
    ``background`` flag, so a default (background=False) deepagent hid the
    parameter and lifecycle tools yet still instructed the model to use
    ``background=True`` / ``agent_status`` / ``agent_wait``.
    """

    def test_disabled_prompt_omits_background_instructions(self) -> None:
        from inspect_ai.model._chat_message import ChatMessageSystem

        sa = _build_submit_subagent("worker", "x")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [sa], "background": False},
            outputs=[_submit("done")],
        )
        system = "\n".join(
            m.text for m in result["messages"] if isinstance(m, ChatMessageSystem)
        )
        # subagent dispatch is still described (synchronous) ...
        assert "worker" in system
        # ... but no background-dispatch surface leaks into the prompt
        assert "background=True" not in system
        assert "agent_status" not in system
        assert "agent_wait" not in system

    def test_enabled_prompt_includes_background_instructions(self) -> None:
        from inspect_ai.model._chat_message import ChatMessageSystem

        sa = _build_submit_subagent("worker", "x")
        # _eval_deepagent defaults background=True
        result = _eval_deepagent(
            agent_kwargs={"subagents": [sa]},
            outputs=[_submit("done")],
        )
        system = "\n".join(
            m.text for m in result["messages"] if isinstance(m, ChatMessageSystem)
        )
        assert "background=True" in system
        assert "agent_status" in system


class TestNestedBackgroundDisabled:
    """Nested subagents must not expose ``background`` (no lifecycle tools there).

    Regression: agent_tool threaded ``background_enabled`` into the nested
    agent_tool, so a ``max_depth>=2`` subagent saw an ``agent`` tool with a
    ``background`` parameter it could never status/wait/cancel/list.
    """

    def test_nested_agent_tool_omits_background_param(self) -> None:
        from inspect_ai.agent._deepagent.agent_tool import _resolve_tools
        from inspect_ai.tool._tool_info import parse_tool_info

        sa = subagent(
            name="research",
            description="Gather info.",
            prompt="You are a research assistant.",
        )
        tools = _resolve_tools(
            sa,
            [sa],
            None,  # parent_tools
            None,  # parent_model
            None,  # parent_skills
            0,  # depth
            2,  # max_depth -> a nested agent tool is included
            None,  # get_messages
        )
        infos = [parse_tool_info(t) for t in tools]  # type: ignore[arg-type]
        # By NAME, not by the presence of `subagent_type`: this tool is built with a single
        # subagent, which no longer exposes that parameter, so the old heuristic silently
        # found nothing and the assertion below failed for the wrong reason.
        agent_infos = [i for i in infos if i.name == "agent"]
        assert agent_infos, (
            "a nested agent tool should be present when depth < max_depth"
        )
        assert "background" not in agent_infos[0].parameters.properties


class TestBackgroundControlExceptionsPropagate:
    """Sample-level control flow inside a background child is not swallowed.

    Regression: ``_run_background``'s generic ``except Exception`` caught
    foreign-scope ``LimitExceededError`` / ``TerminateSampleError`` (which
    ``apply_limits(catch_errors=True)`` deliberately re-raises), downgrading
    a sample limit into a per-agent "errored" result and letting the sample
    run past its limit. The fix re-raises control exceptions so the sample
    runner records/enforces them.
    """

    def test_sample_message_limit_in_child_stops_sample(self) -> None:
        # The child loops forever; with no sa.limits of its own, the
        # most-recent message limit it checks is the SAMPLE's, whose source
        # is foreign to the child -> apply_limits re-raises it. The parent
        # parks in a 60s blocker; if the error were swallowed the child would
        # just be "errored" and the parent would hang on the blocker. With
        # the fix the limit propagates, cancels the parent, and the sample is
        # recorded with the message limit (so the test returns promptly).
        looper = _build_looping_subagent("looper")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [looper], "tools": [_block_helper()]},
            input="go",
            message_limit=15,
            outputs=[
                _agent_call(),
                _tool_call("_block_helper"),
                _submit("done"),
            ],
        )
        sample = result["log"].samples[0]
        assert sample.limit is not None
        assert sample.limit.type == "message"


class TestAgentCancelBoundedWait:
    """agent_cancel does not block indefinitely on an un-yielding child.

    Regression: agent_cancel awaited ``future.done`` with no timeout, so a
    child stuck in a shielded / un-yielding section could hang the parent
    inside the cancel tool. The fix caps the settle-wait and reports the
    cancellation as pending if the child has not stopped in time.
    """

    def test_cancel_reports_pending_when_child_slow_to_settle(
        self, monkeypatch
    ) -> None:
        from inspect_ai.agent._deepagent import lifecycle_tools

        # tiny settle window << the child's 1s shielded sleep, so the bounded
        # wait elapses and agent_cancel returns the "pending" message
        monkeypatch.setattr(lifecycle_tools, "_CANCEL_SETTLE_TIMEOUT", 0.2)
        slow = _build_shielded_subagent("slow")
        result = _eval_deepagent(
            agent_kwargs={"subagents": [slow]},
            outputs=[
                _agent_call(),
                _tool_call("agent_cancel", agent_id="AGENT-1"),
                _submit("done"),
            ],
        )
        assert result["status"] == "success"
        cancels = _events_for(result, "agent_cancel")
        assert len(cancels) == 1
        body = str(cancels[0].result)
        assert "cancellation requested" in body.lower()
        assert "AGENT-1" in body
