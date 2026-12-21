"""Tests for the control-channel modify-limits directive: ``limits``.

Covers the directive function in ``inspect_ai._control.limits`` (resolved
through the task_id-keyed sample-semaphore registry and the process-global
sandbox-limiter registry), the server routes that wrap it, and the CLI rendering helper.
"""

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import anyio
import httpx
import pytest
from test_helpers.utils import register_adaptive_controller as _register_controller

from inspect_ai._control.eval_state import (
    clear_all_eval_states,
    register_eval,
)
from inspect_ai._control.limits import task_limits
from inspect_ai._eval.task.log import TaskLogger
from inspect_ai.model._generate_overrides import (
    MAX_GENERATE_CONFIG_OVERRIDE,
    generate_config_override,
    reset_generate_config_overrides,
    set_generate_config_override,
)
from inspect_ai.util._concurrency import (
    AdaptiveConcurrencyController,
    ResizableLimiter,
    ResizableSemaphore,
    init_concurrency,
    register_sandbox_limiter,
    register_subprocess_limiter,
    register_task_sample_semaphore,
)


def _reset_all_states() -> None:
    """Reset every global store the control server mutates.

    The single reset choke point: the ``_clear_states`` fixture (setup and
    teardown) and any test needing a mid-test reset must all call this, so a
    future global store added here covers every reset site at once.
    """
    from inspect_ai._control.config_record import reset_process_config_updates
    from inspect_ai._control.max_tasks import reset_max_tasks_override
    from inspect_ai.util._concurrency import reset_connection_ceilings
    from inspect_ai.util._limit_overrides import reset_sample_limit_overrides

    clear_all_eval_states()
    init_concurrency()  # resets the sandbox and subprocess limiter registries
    reset_connection_ceilings()
    reset_generate_config_overrides()
    reset_max_tasks_override()
    reset_sample_limit_overrides()
    reset_process_config_updates()


@pytest.fixture(autouse=True)
def _clear_states():
    _reset_all_states()
    yield
    _reset_all_states()


def approx_deadline(expected: float) -> Any:
    """Deadline comparison with absolute tolerance for clock-read jitter.

    TimeLimit.__enter__ derives the deadline and _start_time from two
    separate clock reads, so approx's default relative tolerance leaves
    sub-millisecond slack that CI scheduling jitter can exceed. The
    _refresh_deadline path is exact (_start_time + limit); it uses the
    same tolerance for consistency.
    """
    return pytest.approx(expected, abs=0.1)


# ---------------------------------------------------------------------------
# Directive function
# ---------------------------------------------------------------------------


async def test_limits_read_only() -> None:
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    result = await task_limits("t1")
    assert result is not None
    assert result["dry_run"] is False
    assert result["max_samples"] == {"limit": 20, "in_use": 0, "adjustable": True}
    assert result["max_sandboxes"] == []
    assert result["requested"] is None
    assert result["warnings"] == []


async def test_limits_set_max_samples() -> None:
    limiter = ResizableLimiter(20)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    result = await task_limits("t1", max_samples=30)
    assert result is not None
    assert result["max_samples"] == {"limit": 30, "in_use": 0, "adjustable": True}
    assert result["requested"] == {"max_samples": 30}
    # the underlying limiter was actually retuned
    assert limiter.limit == 30


async def test_limits_dry_run_does_not_apply() -> None:
    limiter = ResizableLimiter(20)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    result = await task_limits("t1", max_samples=30, dry_run=True)
    assert result is not None
    assert result["dry_run"] is True
    assert result["requested"] == {"max_samples": 30}
    # view reflects the current (unchanged) value, and nothing was applied
    assert result["max_samples"] == {"limit": 20, "in_use": 0, "adjustable": True}
    assert limiter.limit == 20


async def test_limits_max_samples_not_adjustable_warns() -> None:
    # no sample semaphore registered (reused-log task / ran no samples here)
    register_eval("e1", 5, task_id="t1")

    result = await task_limits("t1", max_samples=30)
    assert result is not None
    assert result["max_samples"] == {"adjustable": False, "tracks_adaptive": False}
    assert any("max_samples is not adjustable" in w for w in result["warnings"])


def _adaptive_limiter(key: str = "k") -> Any:
    from inspect_ai.util._concurrency import AdaptiveConcurrency, DynamicSampleLimiter

    return DynamicSampleLimiter(AdaptiveConcurrency(min=1, max=100, start=10), key)


async def test_limits_adaptive_limiter_tracking_view() -> None:
    """An unpinned DynamicSampleLimiter reports the tracking view."""
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", _adaptive_limiter())

    result = await task_limits("t1")
    assert result is not None
    assert result["max_samples"] == {
        "limit": 15,  # start 10 + BUFFER 5
        "in_use": 0,
        "adjustable": True,
        "tracks_adaptive": True,
        "override": None,
    }
    # the never-matching "k" key surfaces the no-controller warning on a read
    assert any("no matching connection controller" in w for w in result["warnings"])


async def test_limits_adaptive_set_pins() -> None:
    """An integer set pins sample concurrency at exactly that value."""
    limiter = _adaptive_limiter()
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    result = await task_limits("t1", max_samples=30)
    assert result is not None
    assert result["max_samples"] == {
        "limit": 30,  # exact setpoint, no BUFFER
        "in_use": 0,
        "adjustable": True,
        "tracks_adaptive": True,
        "override": 30,
    }
    assert result["requested"] == {"max_samples": 30}
    assert result["warnings"] == []
    assert limiter.override == 30
    assert limiter.total_tokens == 30
    # the pin is the operator remedy for the stuck case — the
    # no-matching-controller warning is suppressed while pinned
    result = await task_limits("t1")
    assert result is not None
    assert result["warnings"] == []


async def test_limits_adaptive_clear_unpins() -> None:
    limiter = _adaptive_limiter()
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)
    limiter.set_override(30)

    result = await task_limits("t1", max_samples="clear")
    assert result is not None
    assert result["requested"] == {"max_samples": "clear"}
    assert limiter.override is None
    assert limiter.total_tokens == 15  # back to tracking (initial: no controller)
    view = result["max_samples"]
    assert view == {
        "limit": 15,
        "in_use": 0,
        "adjustable": True,
        "tracks_adaptive": True,
        "override": None,
    }


async def test_limits_adaptive_dry_run_does_not_apply() -> None:
    limiter = _adaptive_limiter()
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    result = await task_limits("t1", max_samples=30, dry_run=True)
    assert result is not None
    assert result["dry_run"] is True
    assert result["requested"] == {"max_samples": 30}
    assert limiter.override is None
    assert limiter.total_tokens == 15


async def test_limits_static_clear_warns_and_applies_others() -> None:
    """'clear' against a static setpoint warns; other knobs still apply."""
    limiter = ResizableLimiter(20)
    docker = ResizableSemaphore("docker", 4, True)
    register_sandbox_limiter("docker", docker)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    result = await task_limits("t1", max_samples="clear", max_sandboxes=8)
    assert result is not None
    assert any("max_samples is a fixed setpoint" in w for w in result["warnings"])
    assert limiter.limit == 20  # untouched
    assert docker.concurrency == 8  # the co-requested knob still landed
    # the static view stays bare (no tracks_adaptive key)
    assert result["max_samples"] == {"limit": 20, "in_use": 0, "adjustable": True}


async def test_limits_adaptive_pin_survives_retry_registry_reuse() -> None:
    """The pin lives on the task-scoped semaphore, shared across attempts."""
    from inspect_ai.util._concurrency import task_sample_semaphore

    limiter = _adaptive_limiter()
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)
    await task_limits("t1", max_samples=8)

    # an in-process retry re-registers the attempt but reuses the semaphore
    register_eval("e2", 5, task_id="t1")
    assert task_sample_semaphore("t1") is limiter
    result = await task_limits("t1")
    assert result is not None
    assert result["max_samples"]["override"] == 8  # type: ignore[typeddict-item]


async def test_limits_set_max_sandboxes() -> None:
    docker = ResizableSemaphore("docker", 4, True)
    local = ResizableSemaphore("local", 2, True)
    register_sandbox_limiter("docker", docker)
    register_sandbox_limiter("local", local)
    register_eval("e1", 5, task_id="t1")

    result = await task_limits("t1", max_sandboxes=8)
    assert result is not None
    # applied to every provider's limiter
    assert docker.concurrency == 8
    assert local.concurrency == 8
    by_type = {s["type"]: s for s in result["max_sandboxes"]}
    assert by_type["docker"]["limit"] == 8
    assert by_type["local"]["limit"] == 8
    assert result["requested"] == {"max_sandboxes": 8}


async def test_limits_max_sandboxes_not_adjustable_warns() -> None:
    register_eval("e1", 5, task_id="t1")  # no sandbox limiters in effect

    result = await task_limits("t1", max_sandboxes=8)
    assert result is not None
    assert result["max_sandboxes"] == []
    assert any("max_sandboxes is not adjustable" in w for w in result["warnings"])


async def test_limits_max_sandboxes_adjustable_before_first_acquire() -> None:
    """Run startup pre-registers the sandbox limiter, so a startup retune lands.

    Regression: registration used to happen only inside the first sample's
    acquired concurrency context, so a `--max-sandboxes` issued while sandbox
    startup (image pulls can take minutes) was still running found an empty
    registry and was dropped with a factually wrong "no limit in effect"
    warning.
    """
    from inspect_ai._eval.task.sandbox import ensure_sandbox_limiter
    from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

    register_eval("e1", 5, task_id="t1")
    # run-level sandbox startup (before task_init / before any sample acquires).
    # max_sandboxes is explicit, so the provider type's default is never read.
    resolved = await ensure_sandbox_limiter(LocalSandboxEnvironment, "docker", 8)
    assert resolved == 8

    result = await task_limits("t1", max_sandboxes=2)
    assert result is not None
    assert result["warnings"] == []
    assert result["max_sandboxes"] == [{"type": "docker", "limit": 2, "in_use": 0}]

    # the per-sample path re-ensures (idempotent) without resetting the retune
    assert await ensure_sandbox_limiter(LocalSandboxEnvironment, "docker", 8) == 8
    read = await task_limits("t1")
    assert read is not None
    assert read["max_sandboxes"][0]["limit"] == 2


async def test_limits_set_max_subprocesses() -> None:
    subprocs = ResizableSemaphore("subprocesses", 8, True)
    register_subprocess_limiter(subprocs)
    register_eval("e1", 5, task_id="t1")

    result = await task_limits("t1", max_subprocesses=4)
    assert result is not None
    assert subprocs.concurrency == 4
    assert result["max_subprocesses"] == {"limit": 4, "in_use": 0}
    assert result["requested"] == {"max_subprocesses": 4}


async def test_limits_max_subprocesses_not_adjustable_warns() -> None:
    register_eval("e1", 5, task_id="t1")  # no subprocess has run in this process

    result = await task_limits("t1", max_subprocesses=4)
    assert result is not None
    assert result["max_subprocesses"] is None
    assert any("max_subprocesses is not adjustable" in w for w in result["warnings"])


async def test_limits_max_subprocesses_dry_run_does_not_apply() -> None:
    subprocs = ResizableSemaphore("subprocesses", 8, True)
    register_subprocess_limiter(subprocs)
    register_eval("e1", 5, task_id="t1")

    result = await task_limits("t1", max_subprocesses=2, dry_run=True)
    assert result is not None
    assert result["dry_run"] is True
    assert result["requested"] == {"max_subprocesses": 2}
    # view reflects the current (unchanged) value, and nothing was applied
    assert result["max_subprocesses"] == {"limit": 8, "in_use": 0}
    assert subprocs.concurrency == 8


async def test_limits_all_knobs() -> None:
    """All concurrency knobs land in one request (per-task and process-global)."""
    limiter = ResizableLimiter(10)
    docker = ResizableSemaphore("docker", 4, True)
    subprocs = ResizableSemaphore("subprocesses", 8, True)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)
    register_sandbox_limiter("docker", docker)
    register_subprocess_limiter(subprocs)
    ctrl = await _register_controller(max=100, start=50)

    result = await task_limits(
        "t1", max_samples=15, max_sandboxes=6, max_subprocesses=12, max_connections=30
    )
    assert result is not None
    assert limiter.limit == 15
    assert docker.concurrency == 6
    assert subprocs.concurrency == 12
    # ceiling lowered and live limit clamped down to it
    assert (ctrl.max, ctrl.concurrency) == (30, 30)
    a = result["adaptive"][0]
    assert (a["max"], a["limit"]) == (30, 30)
    assert result["requested"] == {
        "max_samples": 15,
        "max_sandboxes": 6,
        "max_subprocesses": 12,
        "max_connections": 30,
    }


async def test_limits_none_when_task_missing() -> None:
    assert await task_limits("nope") is None


async def test_limits_unaffected_by_retry_supersede() -> None:
    """A retry superseding an attempt doesn't disturb the task's limits.

    The directive is keyed by task_id (stable across retries) and reads the
    limiter from the task_id-keyed semaphore registry — not from any attempt's
    state — so a retry (TaskLogger.reinit → detach_eval_live + a fresh eval_id
    under the same task_id) leaves reads and retunes working unchanged.
    """
    from inspect_ai._control.eval_state import detach_eval_live

    limiter = ResizableLimiter(20)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)
    detach_eval_live("e1")  # retry supersedes e1...
    register_eval("e2", 5, task_id="t1")  # ...and registers a fresh attempt

    result = await task_limits("t1", max_samples=2)
    assert result is not None
    assert result["max_samples"] == {"limit": 2, "in_use": 0, "adjustable": True}
    assert limiter.limit == 2  # the task's (shared) limiter was retuned


async def test_limits_adaptive_read_view() -> None:
    """The adaptive path reports live controller state (read-only)."""
    register_eval("e1", 5, task_id="t1")  # adaptive path: no registered setpoint
    ctrl = await _register_controller(start=10)
    ctrl.notify_retry()  # record a scale-down: 10 -> 8 (rate_limit)

    result = await task_limits("t1")
    assert result is not None
    # no task semaphore registered in this synthetic setup — not adjustable,
    # and not claimed to track the (other) controller
    assert result["max_samples"] == {"adjustable": False, "tracks_adaptive": False}
    assert len(result["adaptive"]) == 1
    a = result["adaptive"][0]
    assert a["name"] == "openai/gpt-4"
    assert a["limit"] == 8
    assert a["in_use"] == 0
    assert a["min"] == 1
    assert a["max"] == 100
    last = a["recent_changes"][-1]
    assert (last["from"], last["to"], last["reason"]) == (10, 8, "rate_limit")
    assert isinstance(last["at"], float)


async def test_limits_adaptive_empty_when_no_controllers() -> None:
    register_eval("e1", 5, task_id="t1")
    result = await task_limits("t1")
    assert result is not None
    assert result["adaptive"] == []


async def test_limits_max_connections_stored_without_controllers() -> None:
    register_eval("e1", 5, task_id="t1")  # no adaptive controllers registered
    result = await task_limits("t1", max_connections=30)
    assert result is not None
    assert result["adaptive"] == []
    assert any(
        "max_connections is stored; it applies to adaptive controllers created later"
        in w
        for w in result["warnings"]
    )


async def test_max_connections_dry_run_without_controllers_stores_nothing() -> None:
    from inspect_ai._control.limits import process_limits

    result = await process_limits(max_connections=30, dry_run=True)
    assert any(
        "max_connections would be stored; it would apply to adaptive controllers "
        "created later" in w
        for w in result["warnings"]
    )
    ctrl = await _register_controller(max=100, start=50)
    assert ctrl.max == 100  # keeps its launch ceiling


async def test_max_connections_retune_reaches_controller_created_later() -> None:
    """A retune made before a model's first generate reaches its new controller."""
    from inspect_ai._control.eval_state import reset_run_registries
    from inspect_ai._control.limits import process_limits
    from inspect_ai.model import get_model
    from inspect_ai.util._concurrency import adaptive_controllers

    await process_limits(max_connections=3)

    model = get_model("mockllm/model")
    await model.generate("hello")  # creates the model's adaptive controller
    [ctrl] = adaptive_controllers()
    assert ctrl.name == "mockllm/model"
    assert (ctrl.max, ctrl.concurrency) == (3, 3)
    assert ctrl.history[-1][3:] == (3, "manual")  # clamped at creation

    # the stored retunes end with the run
    reset_run_registries()
    init_concurrency()
    later = await _register_controller(name="mockllm/model", max=100, start=50)
    assert later.max == 100


async def test_max_connections_stored_retunes_select_like_live_ones() -> None:
    """Stored retunes apply in order, and an exact name match beats a prefix."""
    from inspect_ai._control.limits import process_limits

    await process_limits(max_connections=50)
    await process_limits(max_connections=30, model="gpt-4")

    # nothing else matches yet, so `gpt-4` selects a prefix match; the later
    # retune wins over the earlier global one
    turbo = await _register_controller(name="openai/gpt-4-turbo", max=100)
    assert turbo.max == 30
    # an exact match for `gpt-4` selects only that controller
    gpt4 = await _register_controller(name="openai/gpt-4", max=100)
    assert gpt4.max == 30
    mini = await _register_controller(name="openai/gpt-4-mini", max=100)
    assert mini.max == 50


# ---------------------------------------------------------------------------
# Process-level directive (no eval)
# ---------------------------------------------------------------------------


async def test_process_limits_read_only() -> None:
    from inspect_ai._control.limits import process_limits

    result = await process_limits()  # no eval, no controllers/sandboxes
    assert result["dry_run"] is False
    assert result["max_sandboxes"] == []
    assert result["adaptive"] == []
    assert result["requested"] is None
    assert result["warnings"] == []
    # process view carries no per-eval max_samples
    assert "max_samples" not in result


async def test_process_limits_set_max_connections() -> None:
    from inspect_ai._control.limits import process_limits

    ctrl = await _register_controller(max=100, start=50)
    result = await process_limits(max_connections=30)
    assert result["requested"] == {"max_connections": 30}
    assert ctrl.max == 30
    assert result["adaptive"][0]["max"] == 30


async def test_process_limits_set_max_sandboxes() -> None:
    from inspect_ai._control.limits import process_limits

    docker = ResizableSemaphore("docker", 4, True)
    register_sandbox_limiter("docker", docker)
    result = await process_limits(max_sandboxes=8)
    assert docker.concurrency == 8
    assert result["requested"] == {"max_sandboxes": 8}
    assert result["max_sandboxes"][0]["limit"] == 8


async def test_process_limits_set_max_subprocesses() -> None:
    from inspect_ai._control.limits import process_limits

    subprocs = ResizableSemaphore("subprocesses", 8, True)
    register_subprocess_limiter(subprocs)
    result = await process_limits(max_subprocesses=16)
    assert subprocs.concurrency == 16
    assert result["requested"] == {"max_subprocesses": 16}
    assert result["max_subprocesses"] == {"limit": 16, "in_use": 0}


async def test_process_limits_max_subprocesses_not_adjustable_warns() -> None:
    from inspect_ai._control.limits import process_limits

    result = await process_limits(max_subprocesses=16)  # no subprocess has run
    assert result["max_subprocesses"] is None
    assert any("max_subprocesses is not adjustable" in w for w in result["warnings"])


async def test_process_limits_dry_run_does_not_apply() -> None:
    from inspect_ai._control.limits import process_limits

    ctrl = await _register_controller(max=100, start=50)
    result = await process_limits(max_connections=30, dry_run=True)
    assert result["dry_run"] is True
    assert result["requested"] == {"max_connections": 30}
    assert ctrl.max == 100  # unchanged


def test_match_controllers_semantics() -> None:
    """--model matching: name-start or leaf (after '/') prefix, exact wins."""
    from inspect_ai._control.limits import _match_controllers
    from inspect_ai.util._concurrency import AdaptiveConcurrency

    def ctrl(name: str) -> AdaptiveConcurrencyController:
        return AdaptiveConcurrencyController(name, AdaptiveConcurrency(), visible=True)

    ctrls = [ctrl("openai/gpt-4"), ctrl("openai/gpt-4-turbo"), ctrl("anthropic/claude")]

    def names(query: str) -> set[str]:
        return {c.name for c in _match_controllers(ctrls, query)}

    assert names("openai") == {"openai/gpt-4", "openai/gpt-4-turbo"}  # name prefix
    assert names("claude") == {"anthropic/claude"}  # leaf prefix
    assert names("gpt-4") == {"openai/gpt-4"}  # exact leaf wins over prefix
    assert names("mistral") == set()  # no match


async def test_process_limits_model_filter_scopes_set() -> None:
    """--model restricts max_connections (and the view) to matching controllers."""
    from inspect_ai._control.limits import process_limits

    gpt = await _register_controller(name="openai/gpt-4", max=100, start=50)
    claude = await _register_controller(name="anthropic/claude", max=100, start=50)

    result = await process_limits(max_connections=30, model="claude")
    assert (claude.max, claude.concurrency) == (30, 30)  # matched → retuned
    assert (gpt.max, gpt.concurrency) == (100, 50)  # unmatched → untouched
    assert [a["name"] for a in result["adaptive"]] == ["anthropic/claude"]


async def test_process_limits_model_no_match_warns() -> None:
    from inspect_ai._control.limits import process_limits

    gpt = await _register_controller(name="openai/gpt-4", max=100, start=50)
    result = await process_limits(max_connections=30, model="mistral")
    assert gpt.max == 100  # nothing retuned
    assert result["adaptive"] == []
    assert any(
        "no adaptive connection controller matches model 'mistral'" in w
        for w in result["warnings"]
    )


# ---------------------------------------------------------------------------
# Retry-loop overrides (timeout / attempt_timeout / stream_idle_timeout /
# max_retries)
# ---------------------------------------------------------------------------


async def test_retry_overrides_default_view() -> None:
    from inspect_ai._control.limits import process_limits

    result = await process_limits()
    assert result["retry"] == {
        "timeout": None,
        "attempt_timeout": None,
        "stream_idle_timeout": None,
        "max_retries": None,
    }


async def test_retry_overrides_set_and_clear() -> None:
    from inspect_ai._control.limits import process_limits

    result = await process_limits(
        timeout=120, attempt_timeout=30, stream_idle_timeout=15, max_retries=5
    )
    assert result["requested"] == {
        "timeout": 120,
        "attempt_timeout": 30,
        "stream_idle_timeout": 15,
        "max_retries": 5,
    }
    assert result["retry"] == {
        "timeout": 120,
        "attempt_timeout": 30,
        "stream_idle_timeout": 15,
        "max_retries": 5,
    }
    # always adjustable — the override layer exists regardless of launch config
    assert result["warnings"] == []
    assert generate_config_override("timeout") == 120
    assert generate_config_override("stream_idle_timeout") == 15

    # "clear" removes an override (restoring launch config); the others stand
    result = await process_limits(timeout="clear")
    assert result["requested"] == {"timeout": "clear"}
    assert result["retry"] == {
        "timeout": None,
        "attempt_timeout": 30,
        "stream_idle_timeout": 15,
        "max_retries": 5,
    }
    assert generate_config_override("timeout") is None

    # 0 is a real value, not a clear — max_retries 0 = no retries (fail fast)
    result = await process_limits(max_retries=0)
    assert result["requested"] == {"max_retries": 0}
    assert result["retry"]["max_retries"] == 0
    assert generate_config_override("max_retries") == 0


async def test_retry_overrides_dry_run_does_not_apply() -> None:
    from inspect_ai._control.limits import process_limits

    result = await process_limits(max_retries=2, dry_run=True)
    assert result["dry_run"] is True
    assert result["requested"] == {"max_retries": 2}
    assert result["retry"]["max_retries"] is None
    assert generate_config_override("max_retries") is None


async def test_retry_overrides_via_task_limits() -> None:
    register_eval("e1", 5, task_id="t1")

    result = await task_limits("t1", max_retries=3)
    assert result is not None
    assert result["retry"]["max_retries"] == 3
    assert result["requested"] == {"max_retries": 3}
    assert generate_config_override("max_retries") == 3


def test_retry_override_reaches_live_retry_stop() -> None:
    """The tenacity stop reads the overrides on every post-attempt check.

    This is the mid-flight contract: a retune reaches generate calls already
    inside their retry loop (whose stop was built before the override was
    set), not just calls started afterwards.
    """
    from tenacity import RetryCallState

    from inspect_ai.model._retry import model_retry_config

    retry_config = model_retry_config(
        "m",
        None,  # max_retries: launch config says retry forever
        None,  # timeout
        lambda ex: True,
        lambda ex: None,
        lambda name, rs: None,
        max_transient_retries=10,  # a launch cap the overrides don't replace
    )
    stop = retry_config["stop"]
    assert callable(stop)

    statistics: dict[str, Any] = {}
    state = RetryCallState(
        cast(Any, SimpleNamespace(statistics=statistics)), None, (), {}
    )
    state.attempt_number = 5
    assert stop(state) is False  # no override → retry forever

    # max_retries counts retries: N allows N+1 attempts, so after attempt 5
    # an override of 4 (4 retries = 5 attempts) stops and 5 keeps going
    set_generate_config_override("max_retries", 4)
    assert stop(state) is True  # the same stop now fails fast
    set_generate_config_override("max_retries", 5)
    assert stop(state) is False
    set_generate_config_override("max_retries", None)
    assert stop(state) is False

    # 0 = no retries: stop right after the first attempt
    set_generate_config_override("max_retries", 0)
    state.attempt_number = 1
    assert stop(state) is True
    set_generate_config_override("max_retries", None)
    state.attempt_number = 5

    # total-budget override (timeout) keys on seconds_since_start
    state.outcome_timestamp = state.start_time + 100
    set_generate_config_override("timeout", 50)
    assert stop(state) is True
    set_generate_config_override("timeout", 200)
    assert stop(state) is False

    # the launch cap still stops the call under the retuned limits
    statistics["transient_failures"] = 11
    assert stop(state) is True


def test_retry_override_defers_to_base_config_when_unset() -> None:
    """Without an override the per-call config's own values stand."""
    from tenacity import RetryCallState

    from inspect_ai.model._retry import model_retry_config

    retry_config = model_retry_config(
        "m",
        2,  # max_retries from the call's GenerateConfig
        300,  # timeout
        lambda ex: True,
        lambda ex: None,
        lambda name, rs: None,
    )
    stop = retry_config["stop"]
    assert callable(stop)

    state = RetryCallState(cast(Any, None), None, (), {})
    state.attempt_number = 2
    assert stop(state) is False  # 2 retries = 3 attempts; attempt 2 continues
    state.attempt_number = 3
    assert stop(state) is True  # base max_retries exhausted after attempt 3

    # raising the override rides out what the base config would stop
    set_generate_config_override("max_retries", 10)
    assert stop(state) is False
    state.outcome_timestamp = state.start_time + 400
    assert stop(state) is True  # base timeout still stands (not overridden)


def test_retry_override_opted_out_for_batch_admin_ops() -> None:
    """`live_overrides=False` (batcher admin ops) pins the launch config.

    A fail-fast retune must not reach batch create/poll retry loops — an
    exhausted admin-op retry fails every request riding the batch.
    """
    from tenacity import RetryCallState

    from inspect_ai.model._retry import model_retry_config

    retry_config = model_retry_config(
        "m",
        None,  # launch config: retry forever
        None,
        lambda ex: True,
        lambda ex: None,
        lambda name, rs: None,
        live_overrides=False,
    )
    stop = retry_config["stop"]
    assert callable(stop)

    state = RetryCallState(cast(Any, None), None, (), {})
    state.attempt_number = 5
    set_generate_config_override("max_retries", 0)
    set_generate_config_override("timeout", 1)
    state.outcome_timestamp = state.start_time + 100
    assert stop(state) is False  # the fail-fast retune is ignored


def test_set_generate_config_override_rejects_out_of_range() -> None:
    """A programmatic sign or magnitude bug errors loudly, not becomes an override.

    An unbounded value would poison the point of use rather than the caller
    (a huge attempt_timeout raises OverflowError inside every subsequent
    generate call's `anyio.move_on_after`), so the store rejects it here.
    """
    with pytest.raises(ValueError, match="max_retries"):
        set_generate_config_override("max_retries", -1)
    with pytest.raises(ValueError, match="attempt_timeout"):
        set_generate_config_override(
            "attempt_timeout", MAX_GENERATE_CONFIG_OVERRIDE + 1
        )
    assert generate_config_override("max_retries") is None
    assert generate_config_override("attempt_timeout") is None
    # the bound itself is a legal value
    set_generate_config_override("timeout", MAX_GENERATE_CONFIG_OVERRIDE)
    assert generate_config_override("timeout") == MAX_GENERATE_CONFIG_OVERRIDE


# ---------------------------------------------------------------------------
# max_tasks (the task dispatchers' live concurrency override)
# ---------------------------------------------------------------------------


async def test_max_tasks_view_without_dispatcher() -> None:
    """With no live dispatcher the counters are null but the knob stays adjustable."""
    from inspect_ai._control.limits import process_limits

    result = await process_limits()
    assert result["max_tasks"] == {
        "limit": None,
        "launch": None,
        "override": None,
        "in_flight": None,
        "pending": None,
        "adjustable": True,
    }


async def test_max_tasks_set_and_clear() -> None:
    from inspect_ai._control.limits import process_limits
    from inspect_ai._control.max_tasks import max_tasks_override

    result = await process_limits(max_tasks=5)
    assert result["requested"] == {"max_tasks": 5}
    # always adjustable — the override layer exists regardless of launch config
    assert result["warnings"] == []
    assert result["max_tasks"]["override"] == 5
    assert result["max_tasks"]["limit"] == 5
    assert max_tasks_override() == 5

    result = await process_limits(max_tasks="clear")
    assert result["requested"] == {"max_tasks": "clear"}
    assert result["max_tasks"]["override"] is None
    assert result["max_tasks"]["limit"] is None  # no dispatcher, no override
    assert max_tasks_override() is None


async def test_max_tasks_dry_run_does_not_apply() -> None:
    from inspect_ai._control.limits import process_limits
    from inspect_ai._control.max_tasks import max_tasks_override

    result = await process_limits(max_tasks=9, dry_run=True)
    assert result["dry_run"] is True
    assert result["requested"] == {"max_tasks": 9}
    assert result["max_tasks"]["override"] is None
    assert max_tasks_override() is None


async def test_max_tasks_via_task_limits() -> None:
    from inspect_ai._control.max_tasks import max_tasks_override

    register_eval("e1", 5, task_id="t1")
    result = await task_limits("t1", max_tasks=7)
    assert result is not None
    assert result["requested"] == {"max_tasks": 7}
    assert result["max_tasks"]["override"] == 7
    assert max_tasks_override() == 7


async def test_max_tasks_view_and_record_with_live_dispatcher() -> None:
    """The view reads the live dispatcher's counters.

    The record's `previous` is the pre-change effective limit (the launch
    value on a first retune).
    """
    from inspect_ai._control.config_record import inherited_config_updates
    from inspect_ai._control.limits import process_limits
    from inspect_ai._control.max_tasks import (
        TaskDispatcherStats,
        register_task_dispatcher,
        remove_task_dispatcher,
    )

    def stats() -> TaskDispatcherStats:
        return TaskDispatcherStats(launch=10, in_flight=4, pending=6)

    register_task_dispatcher(stats)
    try:
        result = await process_limits()
        assert result["max_tasks"] == {
            "limit": 10,
            "launch": 10,
            "override": None,
            "in_flight": 4,
            "pending": 6,
            "adjustable": True,
        }

        result = await process_limits(max_tasks=25)
        assert result["max_tasks"] == {
            "limit": 25,
            "launch": 10,
            "override": 25,
            "in_flight": 4,
            "pending": 6,
            "adjustable": True,
        }
        updates = inherited_config_updates()
        assert len(updates) == 1
        (change,) = updates[0].changes
        assert change.config == "eval" and change.name == "max_tasks"
        assert change.value == 25 and change.previous == 10
        assert change.cleared is False

        result = await process_limits(max_tasks="clear")
        assert result["max_tasks"]["limit"] == 10  # back to launch
        assert result["max_tasks"]["override"] is None
        (change,) = inherited_config_updates()[1].changes
        assert change.cleared is True and change.previous == 25
    finally:
        remove_task_dispatcher(stats)


async def test_max_tasks_noop_resend_records_nothing() -> None:
    from inspect_ai._control.config_record import process_config_update_count
    from inspect_ai._control.limits import process_limits
    from inspect_ai._control.max_tasks import (
        TaskDispatcherStats,
        max_tasks_override,
        register_task_dispatcher,
        remove_task_dispatcher,
    )

    # a clear with no override in effect records nothing
    result = await process_limits(max_tasks="clear")
    assert result["persisted"] is None
    assert process_config_update_count() == 0

    # a re-send of the current override records nothing (but still applies)
    await process_limits(max_tasks=5)
    assert process_config_update_count() == 1
    result = await process_limits(max_tasks=5)
    assert result["persisted"] is None
    assert process_config_update_count() == 1
    assert max_tasks_override() == 5

    # setting the launch value with no override changes nothing effective —
    # the override still lands (pinning the value) but no record is written
    await process_limits(max_tasks="clear")

    def stats() -> TaskDispatcherStats:
        return TaskDispatcherStats(launch=8, in_flight=0, pending=0)

    register_task_dispatcher(stats)
    try:
        count = process_config_update_count()
        result = await process_limits(max_tasks=8)
        assert result["persisted"] is None
        assert process_config_update_count() == count
        assert max_tasks_override() == 8
    finally:
        remove_task_dispatcher(stats)


async def test_max_tasks_first_record_without_dispatcher_has_null_previous() -> None:
    """No live dispatcher → `previous` is None.

    The recording layer then fills it from each log's launch config (see
    fill_previous_from_launch).
    """
    from inspect_ai._control.config_record import inherited_config_updates
    from inspect_ai._control.limits import process_limits

    await process_limits(max_tasks=12)
    (change,) = inherited_config_updates()[0].changes
    assert change.value == 12 and change.previous is None


def test_set_max_tasks_override_rejects_out_of_range() -> None:
    """The store enforces both bounds for programmatic callers.

    max_tasks 0 would be a disguised pause and a magnitude bug an unbounded
    dispatch limit; the wire layers reject both first.
    """
    from inspect_ai._control.max_tasks import (
        max_tasks_override,
        set_max_tasks_override,
    )

    with pytest.raises(ValueError, match="max_tasks"):
        set_max_tasks_override(0)
    with pytest.raises(ValueError, match="max_tasks"):
        set_max_tasks_override(MAX_GENERATE_CONFIG_OVERRIDE + 1)
    assert max_tasks_override() is None
    # the bound itself is a legal value
    set_max_tasks_override(MAX_GENERATE_CONFIG_OVERRIDE)
    assert max_tasks_override() == MAX_GENERATE_CONFIG_OVERRIDE


def test_set_max_tasks_override_fires_dispatch_wakers() -> None:
    """A set wakes waiting dispatchers so a raise takes effect immediately."""
    from inspect_ai._control.max_tasks import set_max_tasks_override
    from inspect_ai._control.pause import add_dispatch_waker, remove_dispatch_waker

    fired: list[bool] = []

    def waker() -> None:
        fired.append(True)

    add_dispatch_waker(waker)
    try:
        set_max_tasks_override(3)
        assert fired
    finally:
        remove_dispatch_waker(waker)


def test_max_tasks_override_resets_at_run_boundary() -> None:
    from inspect_ai._control.eval_state import reset_run_registries
    from inspect_ai._control.max_tasks import (
        max_tasks_override,
        set_max_tasks_override,
    )

    set_max_tasks_override(4)
    reset_run_registries()
    assert max_tasks_override() is None


def test_effective_max_tasks_prefers_override() -> None:
    from inspect_ai._control.max_tasks import (
        effective_max_tasks,
        set_max_tasks_override,
    )

    assert effective_max_tasks(10) == 10
    set_max_tasks_override(3)
    assert effective_max_tasks(10) == 3
    set_max_tasks_override(None)
    assert effective_max_tasks(10) == 10


# ---------------------------------------------------------------------------
# Per-sample limit overrides (time_limit / token_limit / message_limit)
# ---------------------------------------------------------------------------


async def test_sample_limit_overrides_default_view() -> None:
    register_eval("e1", 5, task_id="t1")

    result = await task_limits("t1")
    assert result is not None
    assert result["limits"] == {
        "time_limit": None,
        "token_limit": None,
        "message_limit": None,
    }


async def test_sample_limit_overrides_set_and_clear() -> None:
    from inspect_ai.util._limit_overrides import sample_limit_override

    register_eval("e1", 5, task_id="t1")

    result = await task_limits(
        "t1", time_limit=600, token_limit=50_000, message_limit=100
    )
    assert result is not None
    assert result["requested"] == {
        "time_limit": 600,
        "token_limit": 50_000,
        "message_limit": 100,
    }
    assert result["limits"] == {
        "time_limit": 600,
        "token_limit": 50_000,
        "message_limit": 100,
    }
    # always adjustable — the override layer exists regardless of launch config
    assert result["warnings"] == []
    assert sample_limit_override("t1", "token_limit") == 50_000

    # "clear" removes an override (restoring launch config); the others stand
    result = await task_limits("t1", token_limit="clear")
    assert result is not None
    assert result["requested"] == {"token_limit": "clear"}
    assert result["limits"] == {
        "time_limit": 600,
        "token_limit": None,
        "message_limit": 100,
    }
    assert sample_limit_override("t1", "token_limit") is None

    # 0 is a real value, not a clear
    result = await task_limits("t1", message_limit=0)
    assert result is not None
    assert result["limits"]["message_limit"] == 0
    assert sample_limit_override("t1", "message_limit") == 0


async def test_sample_limit_overrides_dry_run_does_not_apply() -> None:
    from inspect_ai.util._limit_overrides import sample_limit_override

    register_eval("e1", 5, task_id="t1")

    result = await task_limits("t1", token_limit=5000, dry_run=True)
    assert result is not None
    assert result["dry_run"] is True
    assert result["requested"] == {"token_limit": 5000}
    assert result["limits"]["token_limit"] is None
    assert sample_limit_override("t1", "token_limit") is None


async def test_sample_limit_overrides_scoped_by_task() -> None:
    """The store is task-keyed — a retune of one task never leaks to another."""
    from inspect_ai.util._limit_overrides import sample_limit_override

    register_eval("e1", 5, task_id="t1")
    register_eval("e2", 5, task_id="t2")

    result = await task_limits("t1", token_limit=5000)
    assert result is not None
    assert sample_limit_override("t1", "token_limit") == 5000
    assert sample_limit_override("t2", "token_limit") is None
    other = await task_limits("t2")
    assert other is not None
    assert other["limits"]["token_limit"] is None


def test_set_sample_limit_override_rejects_out_of_range() -> None:
    """A programmatic sign or magnitude bug errors loudly, not becomes an override.

    An unbounded time_limit would overflow the float conversion when a live
    deadline is re-derived from it, so the store rejects it here (the wire
    layers reject it earlier for CLI/API callers).
    """
    from inspect_ai.util._limit_overrides import (
        MAX_SAMPLE_LIMIT_OVERRIDE,
        sample_limit_override,
        set_sample_limit_override,
    )

    with pytest.raises(ValueError, match="token_limit"):
        set_sample_limit_override("t1", "token_limit", -1)
    with pytest.raises(ValueError, match="time_limit"):
        set_sample_limit_override("t1", "time_limit", MAX_SAMPLE_LIMIT_OVERRIDE + 1)
    assert sample_limit_override("t1", "token_limit") is None
    assert sample_limit_override("t1", "time_limit") is None
    # the bound itself is a legal value
    set_sample_limit_override("t1", "message_limit", MAX_SAMPLE_LIMIT_OVERRIDE)
    assert sample_limit_override("t1", "message_limit") == MAX_SAMPLE_LIMIT_OVERRIDE


def test_sample_limit_override_bound_matches_generate_config_bound() -> None:
    """The two override bounds must stay equal.

    The shared CLI param type (``_IntOrClearType``) validates all override
    knobs against ``MAX_GENERATE_CONFIG_OVERRIDE`` only, so a divergence
    would let the CLI accept values the server rejects (or vice versa).
    The constants live in different layers (util vs model), so parity is
    pinned here rather than by one importing the other.
    """
    from inspect_ai.util._limit_overrides import MAX_SAMPLE_LIMIT_OVERRIDE

    assert MAX_SAMPLE_LIMIT_OVERRIDE == MAX_GENERATE_CONFIG_OVERRIDE


def _sample_root_limits() -> "tuple[Any, Any, Any]":
    """A sample's root limit nodes as the runner creates them (no ceilings)."""
    from inspect_ai.util._limit import message_limit, time_limit, token_limit

    return time_limit(None), token_limit(None), message_limit(None)


def test_sample_limit_override_reaches_inflight_token_check() -> None:
    """The root token node resolves the override at each check.

    This is the mid-flight contract: a retune reaches samples already inside
    their limit scopes (whose nodes were created before the override was
    set), not just samples started afterwards.
    """
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.util._limit import (
        LimitExceededError,
        check_token_limit,
        record_model_usage,
    )
    from inspect_ai.util._limit_overrides import (
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    time_node, token_node, message_node = _sample_root_limits()
    with sample_limit_override_scope(
        "t1", time=time_node, token=token_node, message=message_node
    ):
        with token_node:
            record_model_usage(ModelUsage(input_tokens=80, total_tokens=80))
            check_token_limit()  # no ceiling configured — nothing to exceed

            set_sample_limit_override("t1", "token_limit", 50)
            with pytest.raises(LimitExceededError) as exc_info:
                check_token_limit()
            assert exc_info.value.type == "token"
            assert exc_info.value.limit == 50
            assert token_node.limit == 50

            # clearing restores launch config (unlimited here)
            set_sample_limit_override("t1", "token_limit", None)
            check_token_limit()
            assert token_node.limit is None


def test_sample_limit_override_reaches_inflight_message_check() -> None:
    from inspect_ai.util._limit import LimitExceededError, check_message_limit
    from inspect_ai.util._limit_overrides import (
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    time_node, token_node, message_node = _sample_root_limits()
    with sample_limit_override_scope(
        "t1", time=time_node, token=token_node, message=message_node
    ):
        with message_node:
            check_message_limit(80, raise_for_equal=False)

            set_sample_limit_override("t1", "message_limit", 50)
            with pytest.raises(LimitExceededError) as exc_info:
                check_message_limit(80, raise_for_equal=False)
            assert exc_info.value.type == "message"
            assert exc_info.value.limit == 50

            set_sample_limit_override("t1", "message_limit", None)
            check_message_limit(80, raise_for_equal=False)


def test_sample_limit_override_does_not_reach_nested_limits() -> None:
    """Only the sample root resolves the override — agent-opened limits keep theirs."""
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.util._limit import token_limit
    from inspect_ai.util._limit_overrides import (
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    time_node, token_node, message_node = _sample_root_limits()
    with sample_limit_override_scope(
        "t1", time=time_node, token=token_node, message=message_node
    ):
        with token_node:
            nested = token_limit(1000)
            with nested:
                set_sample_limit_override("t1", "token_limit", 50)
                assert token_node.limit == 50
                assert nested.limit == 1000
                nested.record(ModelUsage(input_tokens=60, total_tokens=60))
                # the nested node's own check is against its own ceiling
                nested._check_self()


async def test_sample_limit_override_retunes_inflight_time_deadline() -> None:
    """A time retune re-derives the live cancel-scope deadline (set and clear)."""
    import math

    from inspect_ai.util._limit_overrides import (
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    time_node, token_node, message_node = _sample_root_limits()
    with sample_limit_override_scope(
        "t1", time=time_node, token=token_node, message=message_node
    ):
        with time_node:
            assert time_node._cancel_scope.deadline == math.inf

            set_sample_limit_override("t1", "time_limit", 500)
            assert time_node._cancel_scope.deadline == approx_deadline(
                time_node._start_time + 500
            )

            set_sample_limit_override("t1", "time_limit", None)
            assert time_node._cancel_scope.deadline == math.inf


async def test_sample_limit_override_cancels_sample_past_new_deadline() -> None:
    """Lowering the time limit below the elapsed time cancels the sample now."""
    from inspect_ai.util._limit import LimitExceededError
    from inspect_ai.util._limit_overrides import (
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    time_node, token_node, message_node = _sample_root_limits()
    with pytest.raises(LimitExceededError) as exc_info:
        with sample_limit_override_scope(
            "t1", time=time_node, token=token_node, message=message_node
        ):
            with time_node:
                set_sample_limit_override("t1", "time_limit", 0)
                await anyio.sleep(60)
                pytest.fail("the retuned deadline should have cancelled the sleep")
    assert exc_info.value.type == "time"
    assert exc_info.value.limit == 0


async def test_sample_limit_override_after_deadline_fired_keeps_honest_limit() -> None:
    """A retune landing after the deadline fired must not falsify the outcome.

    A fired cancellation is never rescinded, so the exceeded error must
    report the limit that actually governed it — and a clear back to an
    unlimited launch config must not swallow the delivered cancellation
    (which would let a raw CancelledError escape the limit scope).
    """
    from inspect_ai.util._limit import LimitExceededError
    from inspect_ai.util._limit_overrides import (
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    time_node, token_node, message_node = _sample_root_limits()
    with pytest.raises(LimitExceededError) as exc_info:
        with sample_limit_override_scope(
            "t1", time=time_node, token=token_node, message=message_node
        ):
            with time_node:
                set_sample_limit_override("t1", "time_limit", 0)
                try:
                    await anyio.sleep(60)
                finally:
                    # the cancellation is unwinding; the operator clears the
                    # override before __exit__ observes it
                    set_sample_limit_override("t1", "time_limit", None)
    assert exc_info.value.type == "time"
    assert exc_info.value.limit == 0


async def test_sample_limit_override_applies_to_new_time_scope() -> None:
    """A sample started after the retune opens its scope with the override."""
    from inspect_ai.util._limit_overrides import (
        sample_limit_override_scope,
        set_sample_limit_override,
    )

    set_sample_limit_override("t1", "time_limit", 500)
    time_node, token_node, message_node = _sample_root_limits()
    with sample_limit_override_scope(
        "t1", time=time_node, token=token_node, message=message_node
    ):
        with time_node:
            assert time_node._cancel_scope.deadline == approx_deadline(
                time_node._start_time + 500
            )


def test_sample_list_token_ceiling_reflects_override() -> None:
    """`sample list` resolves a retuned token ceiling at read time.

    The override store is keyed by the stable task id while a live sample
    row carries the per-attempt eval id — the view translates through the
    eval registry.
    """
    from inspect_ai._control.state import _active_sample_summary
    from inspect_ai.util._limit_overrides import set_sample_limit_override

    class _FakeHistory:
        last_event = None
        event_count = 0

    class _FakeTranscript:
        history = _FakeHistory()
        pending_events: list[Any] = []

    class _FakeSample:
        id = "s1"

    class _FakeActive:
        eval_id = "e1"
        sample = _FakeSample()
        epoch = 1
        started = 1.0
        completed = 2.0
        running_time = 1.0
        total_tokens = 800
        total_messages = 3
        total_turns = 1
        token_limit_usage = 800
        token_limit = 10_000
        token_limit_type = "all"
        retries = None
        transcript = _FakeTranscript()
        interrupt_action = None

    register_eval("e1", 5, task_id="t1")
    fake = cast(Any, _FakeActive())
    assert _active_sample_summary(fake)["token_limit_total"] == 10_000
    # keyed by the stable task id (as the directive writes it), read off a
    # row that carries only the per-attempt eval id
    set_sample_limit_override("t1", "token_limit", 5000)
    assert _active_sample_summary(fake)["token_limit_total"] == 5000
    # a different task's samples are untouched
    register_eval("e2", 5, task_id="t2")
    fake.eval_id = "e2"
    assert _active_sample_summary(fake)["token_limit_total"] == 10_000


@pytest.mark.parametrize("log_samples", [True, False])
def test_sample_limit_overrides_wired_into_sample_runner(log_samples: bool) -> None:
    """The runner attaches the override sources to each sample's root limits.

    End-to-end through the real directive: a `task_limits` retune issued
    while a real sample runs (keyed by the *stable* task id, as an operator
    PATCH is — NOT the per-attempt eval id the sample runner sees) is
    visible through the sample's root limit nodes (`sample_limits()`), and
    the time node's live cancel-scope deadline tracks it. Runs with and
    without per-sample logging — under --no-log-samples the runner has no
    per-sample logger, but the control channel is just as targetable.
    """
    from inspect_ai import Task
    from inspect_ai import eval as inspect_eval
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import Generate, Solver, TaskState, solver

    observed: dict[str, Any] = {}

    @solver
    def probe() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            from inspect_ai._control.eval_state import get_eval_state
            from inspect_ai.log._samples import sample_active
            from inspect_ai.util._limit import sample_limits

            active = sample_active()
            assert active is not None
            eval_state = get_eval_state(active.eval_id)
            assert eval_state is not None
            # the stable task id differs from the per-attempt eval id — the
            # regression this test pins is the runner keying its override
            # scope by the wrong one
            observed["distinct_ids"] = eval_state.task_id != active.eval_id
            result = await task_limits(
                eval_state.task_id, token_limit=1234, time_limit=600
            )
            assert result is not None
            observed["view"] = result["limits"]
            limits = sample_limits()
            observed["token"] = limits.token.limit
            observed["time"] = limits.time.limit
            time_node = cast(Any, limits.time)
            observed["deadline_tracks_override"] = time_node._cancel_scope.deadline == (
                approx_deadline(time_node._start_time + 600)
            )
            return state

        return solve

    log = inspect_eval(
        Task(dataset=[Sample(input="hi")], solver=probe()),
        model="mockllm/model",
        display="none",
        log_samples=log_samples,
    )[0]
    assert log.status == "success"
    assert observed == {
        "distinct_ids": True,
        "view": {"time_limit": 600, "token_limit": 1234, "message_limit": None},
        "token": 1234,
        "time": 600,
        "deadline_tracks_override": True,
    }


def test_sample_limit_retune_stamped_on_logged_sample() -> None:
    """A mid-run limits retune is stamped onto the logged sample record.

    The logged ``EvalSample`` carries the *effective* per-sample limits — a
    ``task_limits`` retune issued while the sample runs supersedes the launch
    values in the stamped ``message_limit`` / ``token_limit`` / ``time_limit``
    fields, so a log consumer never has to fold ``EvalLog.config_updates``
    timestamps to answer "what limits did this sample run under?".
    """
    from inspect_ai import Task
    from inspect_ai import eval as inspect_eval
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import Generate, Solver, TaskState, solver

    @solver
    def retune() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            from inspect_ai._control.eval_state import get_eval_state
            from inspect_ai.log._samples import sample_active

            active = sample_active()
            assert active is not None
            eval_state = get_eval_state(active.eval_id)
            assert eval_state is not None
            result = await task_limits(
                eval_state.task_id,
                time_limit=600,
                token_limit=1234,
                message_limit=55,
            )
            assert result is not None
            return state

        return solve

    log = inspect_eval(
        Task(
            dataset=[Sample(input="hi")],
            solver=retune(),
            message_limit=10,
            token_limit=100,
            time_limit=100,
        ),
        model="mockllm/model",
        display="none",
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    sample = log.samples[0]
    assert sample.message_limit == 55
    assert sample.token_limit == 1234
    assert sample.time_limit == 600


# ---------------------------------------------------------------------------
# Named concurrency keys (--key)
# ---------------------------------------------------------------------------


async def test_process_limits_key_retune() -> None:
    """A named concurrency() registry entry is retunable by exact name."""
    from inspect_ai._control.limits import process_limits
    from inspect_ai.util._concurrency import get_or_create_semaphore

    sem = await get_or_create_semaphore("google_web_search", 10, None, True)
    result = await process_limits(key="google_web_search", key_limit=3)
    assert sem.concurrency == 3
    row = next(r for r in result["concurrency"] if r["name"] == "google_web_search")
    assert row == {
        "name": "google_web_search",
        "limit": 3,
        "in_use": 0,
        "adjustable": True,
    }
    assert result["requested"] == {"concurrency:google_web_search": 3}
    assert result["warnings"] == []


async def test_process_limits_key_retune_reaches_all_entries_sharing_a_name() -> None:
    """A name backing several entries (distinct storage keys) retunes them all.

    E.g. one model on two accounts — matching by exact name fans out like
    max_connections' name matching does.
    """
    from inspect_ai._control.limits import process_limits
    from inspect_ai.util._concurrency import get_or_create_semaphore

    account1 = await get_or_create_semaphore("model", 10, "model#account1", True)
    account2 = await get_or_create_semaphore("model", 10, "model#account2", True)
    result = await process_limits(key="model", key_limit=3)
    assert account1.concurrency == 3
    assert account2.concurrency == 3
    # both entries appear in the view, under the shared display name
    rows = [r for r in result["concurrency"] if r["name"] == "model"]
    assert [r["limit"] for r in rows] == [3, 3]
    assert result["warnings"] == []


async def test_task_limits_key_retune() -> None:
    """The key knob rides the per-task route too (the registry is process-global)."""
    from inspect_ai.util._concurrency import get_or_create_semaphore

    register_eval("e1", 5, task_id="t1")
    sem = await get_or_create_semaphore("hidden-injection", 1, None, False)
    result = await task_limits("t1", key="hidden-injection", key_limit=2)
    assert result is not None
    assert sem.concurrency == 2
    # visible=False entries are still listed and retunable — visibility
    # governs the status bar, not the control channel
    assert any(r["name"] == "hidden-injection" for r in result["concurrency"])


async def test_limits_key_dry_run_does_not_apply() -> None:
    from inspect_ai._control.limits import process_limits
    from inspect_ai.util._concurrency import get_or_create_semaphore

    sem = await get_or_create_semaphore("google_web_search", 10, None, True)
    result = await process_limits(key="google_web_search", key_limit=3, dry_run=True)
    assert sem.concurrency == 10
    assert result["dry_run"] is True
    assert result["requested"] == {"concurrency:google_web_search": 3}
    row = next(r for r in result["concurrency"] if r["name"] == "google_web_search")
    assert row["limit"] == 10  # view reflects the current (unchanged) value


async def test_limits_unknown_key_errors_before_other_knobs_apply() -> None:
    """An unknown key fails the whole request — nothing else is applied."""
    from inspect_ai._control.limits import UnknownConcurrencyKeyError
    from inspect_ai.util._concurrency import get_or_create_semaphore

    register_eval("e1", 5, task_id="t1")
    limiter = ResizableLimiter(20)
    register_task_sample_semaphore("t1", limiter)
    await get_or_create_semaphore("google_web_search", 10, None, True)

    with pytest.raises(UnknownConcurrencyKeyError) as exc_info:
        await task_limits("t1", max_samples=5, key="nope", key_limit=3)
    # the error lists the keys that do exist and explains the lazy creation
    assert "google_web_search" in str(exc_info.value)
    assert "lazily" in str(exc_info.value)
    # the co-requested max_samples did NOT land
    assert limiter.limit == 20


async def test_limits_unknown_key_with_empty_registry() -> None:
    from inspect_ai._control.limits import UnknownConcurrencyKeyError, process_limits

    with pytest.raises(UnknownConcurrencyKeyError, match="no concurrency keys"):
        await process_limits(key="nope", key_limit=3)


async def test_limits_key_adaptive_controller_warns() -> None:
    """A key naming an adaptive controller warns and points at max_connections."""
    from inspect_ai._control.limits import process_limits

    ctrl = await _register_controller(name="openai/gpt-4", max=100, start=50)
    result = await process_limits(key="openai/gpt-4", key_limit=3)
    assert (ctrl.max, ctrl.concurrency) == (100, 50)  # untouched
    assert any(
        "managed by adaptive connections" in w and "max_connections" in w
        for w in result["warnings"]
    )
    # adaptive controllers are not listed among the static keys
    assert result["concurrency"] == []


async def test_limits_key_non_resizable_warns() -> None:
    """A key whose semaphore can't resize warns instead of erroring."""
    from inspect_ai._control.limits import process_limits
    from inspect_ai.util._concurrency import (
        _concurrency_registry,
        _create_anyio_semaphore,
    )

    # a fixed semaphore, the shape a custom registry could still hand out
    # (the default registry no longer creates these for limits >= 1)
    _concurrency_registry._semaphores["fixed#static"] = _create_anyio_semaphore(  # type: ignore[attr-defined]
        "fixed", 4, True
    )
    result = await process_limits(key="fixed", key_limit=2)
    assert any("'fixed' is not adjustable" in w for w in result["warnings"])
    row = next(r for r in result["concurrency"] if r["name"] == "fixed")
    assert row == {"name": "fixed", "limit": 4, "in_use": 0, "adjustable": False}


async def test_limits_key_view_on_pure_read() -> None:
    """The concurrency view is part of every read, not just a key set."""
    from inspect_ai.util._concurrency import get_or_create_semaphore

    register_eval("e1", 5, task_id="t1")
    await get_or_create_semaphore("google_web_search", 10, None, True)
    result = await task_limits("t1")
    assert result is not None
    assert [r["name"] for r in result["concurrency"]] == ["google_web_search"]


# ---------------------------------------------------------------------------
# Server routes
# ---------------------------------------------------------------------------


def _app():
    from inspect_ai._control.server import ControlServer

    return ControlServer(run_id="test")._build_app()


async def test_limits_route_get_and_patch() -> None:
    limiter = ResizableLimiter(20)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        got = await client.get("/tasks/t1/config")
        assert got.status_code == 200, got.text
        assert got.json()["max_samples"]["limit"] == 20

        patched = await client.patch("/tasks/t1/config", params={"max_samples": 40})
        assert patched.status_code == 200, patched.text
        assert patched.json()["max_samples"]["limit"] == 40
        assert limiter.limit == 40

        missing = await client.get("/tasks/missing/config")
        assert missing.status_code == 404


async def test_limits_route_rejects_below_one() -> None:
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        bad = await client.patch("/tasks/t1/config", params={"max_samples": 0})
        assert bad.status_code == 400
        assert "max_samples" in bad.json()["error"]


async def test_limits_route_max_samples_pin_and_clear() -> None:
    """The route parses max_samples as int-or-'clear' (the adaptive pin)."""
    limiter = _adaptive_limiter()
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        pinned = await client.patch("/tasks/t1/config", params={"max_samples": 8})
        assert pinned.status_code == 200, pinned.text
        assert pinned.json()["max_samples"]["override"] == 8
        assert limiter.total_tokens == 8

        cleared = await client.patch(
            "/tasks/t1/config", params={"max_samples": "clear"}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["max_samples"]["override"] is None
        assert limiter.total_tokens == 15  # resumed tracking (initial)

        # garbage 400s at the wire with the friendly error-keyed body
        bad = await client.patch("/tasks/t1/config", params={"max_samples": "lots"})
        assert bad.status_code == 400
        assert "max_samples" in bad.json()["error"]
        assert "'clear'" in bad.json()["error"]

        # 0 400s at the wire too (not a 500 from the apply layer), and the
        # negative-value rejection advertises the same >= 1 floor
        for below_floor in (0, -1):
            bad = await client.patch(
                "/tasks/t1/config", params={"max_samples": below_floor}
            )
            assert bad.status_code == 400
            assert "max_samples must be an integer >= 1" in bad.json()["error"]


async def test_max_tasks_route_set_clear_and_floor() -> None:
    """max_tasks rides both PATCH routes, string-typed to admit `clear`.

    The floor of 1 is server-enforced (0 must not become a bogus dispatch
    limit).
    """
    from inspect_ai._control.max_tasks import max_tasks_override

    register_eval("e1", 5, task_id="t1")

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        got = await client.get("/config")
        assert got.status_code == 200, got.text
        assert got.json()["max_tasks"]["override"] is None

        patched = await client.patch("/config", params={"max_tasks": "25"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["max_tasks"]["override"] == 25
        assert max_tasks_override() == 25

        # the floor rides _limits_below_one post-parse, so the error shape
        # matches the int-typed knobs — and nothing was applied
        zero = await client.patch("/config", params={"max_tasks": "0"})
        assert zero.status_code == 400
        assert zero.json()["error"] == "max_tasks must be >= 1 (got 0)"
        assert max_tasks_override() == 25

        # the parse error advertises the knob's real floor (1, not the retry
        # knobs' 0)
        junk = await client.patch("/config", params={"max_tasks": "lots"})
        assert junk.status_code == 400
        assert "max_tasks must be an integer between 1 and" in junk.json()["error"]
        negative = await client.patch("/config", params={"max_tasks": "-5"})
        assert negative.status_code == 400
        assert "between 1 and" in negative.json()["error"]

        # the task-keyed route carries the knob too (it's process-scoped)
        task_patched = await client.patch(
            "/tasks/t1/config", params={"max_tasks": "30"}
        )
        assert task_patched.status_code == 200, task_patched.text
        assert task_patched.json()["max_tasks"]["override"] == 30
        task_zero = await client.patch("/tasks/t1/config", params={"max_tasks": "0"})
        assert task_zero.status_code == 400
        task_got = await client.get("/tasks/t1/config")
        assert task_got.json()["max_tasks"]["override"] == 30

        cleared = await client.patch("/config", params={"max_tasks": "clear"})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["max_tasks"]["override"] is None
        assert max_tasks_override() is None


async def test_limits_route_rejects_unknown_param_atomically() -> None:
    """PATCH with an unknown knob 400s before applying anything (fail closed)."""
    limiter = ResizableLimiter(20)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        bad = await client.patch(
            "/tasks/t1/config", params={"max_samples": 40, "max_gizmos": 3}
        )
        assert bad.status_code == 400
        assert "unknown query parameter(s): max_gizmos" in bad.json()["error"]
        assert "does not support" in bad.json()["error"]
        # atomic: the recognized knob in the same request was NOT applied
        assert limiter.limit == 20

        # multiple unknown params are all named (sorted)
        bad = await client.patch("/tasks/t1/config", params={"zeta": 1, "alpha": 2})
        assert bad.status_code == 400
        assert "unknown query parameter(s): alpha, zeta" in bad.json()["error"]


async def test_process_limits_route_rejects_unknown_param() -> None:
    ctrl = await _register_controller(max=100, start=50)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        bad = await client.patch(
            "/config", params={"max_connections": 30, "max_gizmos": 3}
        )
        assert bad.status_code == 400
        assert "unknown query parameter(s): max_gizmos" in bad.json()["error"]
        assert ctrl.max == 100  # nothing applied


async def test_post_mutation_routes_reject_unknown_param() -> None:
    """POST mutation routes are strict too, so any future param is born strict."""
    from inspect_ai._control.server import keep_alive_intent, reset_keep_alive

    reset_keep_alive()
    transport = httpx.ASGITransport(app=_app())
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            for path in ("/keep", "/release", "/tasks/t1/log-flush"):
                bad = await client.post(path, params={"bogus": 1})
                assert bad.status_code == 400, bad.text
                assert "unknown query parameter(s): bogus" in bad.json()["error"]
            # the rejected /keep and /release never reached their handlers
            assert keep_alive_intent() is False
    finally:
        reset_keep_alive()


async def test_limits_route_get_tolerates_unknown_param() -> None:
    """GET config routes stay tolerant — an ignored read param can't corrupt."""
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        got = await client.get("/config", params={"max_gizmos": 3})
        assert got.status_code == 200, got.text
        got = await client.get("/tasks/t1/config", params={"max_gizmos": 3})
        assert got.status_code == 200, got.text


async def test_strict_params_allow_sub_dependency_query_params() -> None:
    """A query param declared by a sub-dependency is allowed, not falsely 400'd."""
    from fastapi import Depends, FastAPI, Request
    from fastapi.responses import JSONResponse

    from inspect_ai._control.strict import (
        UnknownQueryParamsError,
        reject_unknown_query_params,
    )

    def sub_dep(extra: int = 0) -> int:
        return extra

    # attached app-wide, mirroring how the control server wires it
    app = FastAPI(dependencies=[Depends(reject_unknown_query_params)])

    @app.exception_handler(UnknownQueryParamsError)
    async def _unknown_params(
        request: Request, exc: UnknownQueryParamsError
    ) -> JSONResponse:
        return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.patch("/thing")
    async def patch_thing(base: int = 1, extra: int = Depends(sub_dep)) -> dict:
        return {"base": base, "extra": extra}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        ok = await client.patch("/thing", params={"base": 2, "extra": 3})
        assert ok.status_code == 200, ok.text
        assert ok.json() == {"base": 2, "extra": 3}

        bad = await client.patch("/thing", params={"base": 2, "bogus": 1})
        assert bad.status_code == 400
        assert "unknown query parameter(s): bogus" in bad.json()["error"]


async def test_limits_route_patch_max_connections() -> None:
    register_eval("e1", 5, task_id="t1")
    ctrl = await _register_controller(max=100, start=50)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        patched = await client.patch("/tasks/t1/config", params={"max_connections": 25})
        assert patched.status_code == 200, patched.text
        assert patched.json()["adaptive"][0]["max"] == 25
        assert ctrl.max == 25

        bad = await client.patch("/tasks/t1/config", params={"max_connections": 0})
        assert bad.status_code == 400
        assert "max_connections" in bad.json()["error"]


async def test_process_limits_route_get_and_patch() -> None:
    """The process-level /config route reads and retunes without an eval id."""
    ctrl = await _register_controller(max=100, start=50)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        got = await client.get("/config")
        assert got.status_code == 200, got.text
        assert got.json()["adaptive"][0]["max"] == 100
        assert "max_samples" not in got.json()  # process view, no per-eval knob

        patched = await client.patch("/config", params={"max_connections": 25})
        assert patched.status_code == 200, patched.text
        assert patched.json()["adaptive"][0]["max"] == 25
        assert ctrl.max == 25

        bad = await client.patch("/config", params={"max_connections": 0})
        assert bad.status_code == 400
        assert "max_connections" in bad.json()["error"]


async def test_process_limits_route_patch_max_subprocesses() -> None:
    """max_subprocesses rides the process /config route like the other knobs."""
    subprocs = ResizableSemaphore("subprocesses", 8, True)
    register_subprocess_limiter(subprocs)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        got = await client.get("/config")
        assert got.status_code == 200, got.text
        assert got.json()["max_subprocesses"] == {"limit": 8, "in_use": 0}

        patched = await client.patch("/config", params={"max_subprocesses": 3})
        assert patched.status_code == 200, patched.text
        assert patched.json()["max_subprocesses"] == {"limit": 3, "in_use": 0}
        assert subprocs.concurrency == 3

        bad = await client.patch("/config", params={"max_subprocesses": 0})
        assert bad.status_code == 400
        assert "max_subprocesses" in bad.json()["error"]


async def test_limits_route_patch_max_subprocesses_task_keyed() -> None:
    """max_subprocesses also rides the task config route (process-scoped knob)."""
    subprocs = ResizableSemaphore("subprocesses", 8, True)
    register_subprocess_limiter(subprocs)
    register_eval("e1", 5, task_id="t1")

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        patched = await client.patch("/tasks/t1/config", params={"max_subprocesses": 5})
        assert patched.status_code == 200, patched.text
        assert patched.json()["max_subprocesses"] == {"limit": 5, "in_use": 0}
        assert subprocs.concurrency == 5


async def test_process_limits_route_model_filter() -> None:
    """`model` on the /config route scopes the retune to matching controllers."""
    gpt = await _register_controller(name="openai/gpt-4", max=100, start=50)
    claude = await _register_controller(name="anthropic/claude", max=100, start=50)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        patched = await client.patch(
            "/config", params={"max_connections": 20, "model": "gpt-4"}
        )
        assert patched.status_code == 200, patched.text
        assert [a["name"] for a in patched.json()["adaptive"]] == ["openai/gpt-4"]
        assert gpt.max == 20
        assert claude.max == 100  # unmatched, untouched


async def test_retry_overrides_route_patch_and_clear() -> None:
    register_eval("e1", 5, task_id="t1")

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        patched = await client.patch("/config", params={"timeout": 90})
        assert patched.status_code == 200, patched.text
        assert patched.json()["retry"]["timeout"] == 90
        assert generate_config_override("timeout") == 90

        # the task-keyed route carries the same knobs (process-scoped)
        patched = await client.patch(
            "/tasks/t1/config",
            params={"max_retries": 4, "stream_idle_timeout": 20},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["retry"] == {
            "timeout": 90,
            "attempt_timeout": None,
            "stream_idle_timeout": 20,
            "max_retries": 4,
        }
        assert generate_config_override("stream_idle_timeout") == 20

        # "clear" removes an override; 0 is a real value (no retries)
        cleared = await client.patch("/config", params={"timeout": "clear"})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["retry"]["timeout"] is None
        zeroed = await client.patch("/config", params={"max_retries": 0})
        assert zeroed.status_code == 200, zeroed.text
        assert zeroed.json()["retry"]["max_retries"] == 0
        assert generate_config_override("max_retries") == 0
        restored = await client.patch("/config", params={"max_retries": 4})
        assert restored.status_code == 200, restored.text

        # negative, non-integer and over-bound values are rejected on both
        # routes (an over-bound attempt_timeout would otherwise surface as
        # an OverflowError inside every subsequent generate call)
        for path in ("/config", "/tasks/t1/config"):
            for bad_value in ("-1", "unset", str(MAX_GENERATE_CONFIG_OVERRIDE + 1)):
                bad = await client.patch(path, params={"attempt_timeout": bad_value})
                assert bad.status_code == 400
                assert "attempt_timeout" in bad.json()["error"]

        # GET reports the active overrides too
        got = await client.get("/config")
        assert got.status_code == 200, got.text
        assert got.json()["retry"]["max_retries"] == 4


async def test_sample_limit_overrides_route_patch_and_clear() -> None:
    from inspect_ai.util._limit_overrides import (
        MAX_SAMPLE_LIMIT_OVERRIDE,
        sample_limit_override,
    )

    register_eval("e1", 5, task_id="t1")

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        patched = await client.patch(
            "/tasks/t1/config",
            params={"time_limit": 600, "token_limit": 50000, "message_limit": 100},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["limits"] == {
            "time_limit": 600,
            "token_limit": 50000,
            "message_limit": 100,
        }
        assert sample_limit_override("t1", "token_limit") == 50000

        # "clear" removes an override; 0 is a real value
        cleared = await client.patch(
            "/tasks/t1/config", params={"token_limit": "clear"}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["limits"]["token_limit"] is None
        zeroed = await client.patch("/tasks/t1/config", params={"message_limit": 0})
        assert zeroed.status_code == 200, zeroed.text
        assert zeroed.json()["limits"]["message_limit"] == 0

        # negative, non-integer and over-bound values are rejected (an
        # over-bound time_limit would otherwise overflow the deadline
        # re-derivation for every live sample)
        for bad_value in ("-1", "unset", str(MAX_SAMPLE_LIMIT_OVERRIDE + 1)):
            bad = await client.patch(
                "/tasks/t1/config", params={"time_limit": bad_value}
            )
            assert bad.status_code == 400
            assert "time_limit" in bad.json()["error"]

        # GET reports the active overrides too
        got = await client.get("/tasks/t1/config")
        assert got.status_code == 200, got.text
        assert got.json()["limits"] == {
            "time_limit": 600,
            "token_limit": None,
            "message_limit": 0,
        }

        # task-scoped: the process route doesn't carry these knobs (400,
        # fail closed — a strict-server contract, not a silent drop)
        rejected = await client.patch("/config", params={"token_limit": 1000})
        assert rejected.status_code == 400
        assert "token_limit" in rejected.json()["error"]


async def test_limits_route_dry_run() -> None:
    limiter = ResizableLimiter(20)
    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", limiter)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        resp = await client.patch(
            "/tasks/t1/config", params={"max_samples": 40, "dry_run": True}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["dry_run"] is True
        assert resp.json()["max_samples"]["limit"] == 20  # unchanged
        assert limiter.limit == 20


async def test_limits_route_key_patch() -> None:
    """PATCH with key/key_limit retunes the named registry entry."""
    from inspect_ai.util._concurrency import get_or_create_semaphore

    sem = await get_or_create_semaphore("google_web_search", 10, None, True)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        patched = await client.patch(
            "/config", params={"key": "google_web_search", "key_limit": 3}
        )
        assert patched.status_code == 200, patched.text
        assert sem.concurrency == 3
        row = next(
            r for r in patched.json()["concurrency"] if r["name"] == "google_web_search"
        )
        assert (row["limit"], row["adjustable"]) == (3, True)

        # GET carries the concurrency view too
        got = await client.get("/config")
        assert got.status_code == 200, got.text
        assert [r["name"] for r in got.json()["concurrency"]] == ["google_web_search"]


async def test_limits_route_key_unknown_is_400() -> None:
    from inspect_ai.util._concurrency import get_or_create_semaphore

    register_eval("e1", 5, task_id="t1")
    await get_or_create_semaphore("google_web_search", 10, None, True)

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        for path in ("/config", "/tasks/t1/config"):
            bad = await client.patch(path, params={"key": "nope", "key_limit": 3})
            assert bad.status_code == 400, bad.text
            error = bad.json()["error"]
            assert "no concurrency key named 'nope'" in error
            assert "google_web_search" in error  # lists the available keys


async def test_limits_route_key_requires_pair() -> None:
    """A bare key (or bare key_limit) is a malformed request, not a read."""
    register_eval("e1", 5, task_id="t1")

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        for path in ("/config", "/tasks/t1/config"):
            bad = await client.patch(path, params={"key": "google_web_search"})
            assert bad.status_code == 400
            assert "provided together" in bad.json()["error"]

            bad = await client.patch(path, params={"key_limit": 3})
            assert bad.status_code == 400
            assert "provided together" in bad.json()["error"]

        # key_limit rides the shared below-one validation
        bad = await client.patch(
            "/config", params={"key": "google_web_search", "key_limit": 0}
        )
        assert bad.status_code == 400
        assert "key_limit" in bad.json()["error"]


# ---------------------------------------------------------------------------
# Config-update recording (EvalLog.config_updates)
# ---------------------------------------------------------------------------


class _RecordingLive:
    """A fake live logger that collects recorded config updates."""

    def __init__(self, fail: bool = False, finished: bool = False) -> None:
        self.updates: list[Any] = []
        self.fail = fail
        self.finished = finished
        self.log_buffer = 10

    async def log_config_update(self, update: Any) -> bool:
        if self.fail:
            raise RuntimeError("boom")
        if self.finished:
            # mirrors TaskLogger: a finished log declines the record
            return False
        self.updates.append(update)
        return True

    def buffer_config(
        self, log_buffer: int | None = None, log_shared: int | None = None
    ) -> Any:
        from inspect_ai._control.eval_state import BufferConfig

        if log_buffer is not None:
            self.log_buffer = max(1, log_buffer)
        return BufferConfig(log_buffer=self.log_buffer, pending=0, log_shared=None)


def _register_with_live(eval_id: str, task_id: str, live: _RecordingLive) -> None:
    # the fake implements only the recording slice of LiveEvalData
    register_eval(eval_id, 5, task_id=task_id, live=cast(Any, live))


async def test_config_update_recorded_for_task_scoped_knob() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    result = await task_limits("t1", max_samples=30, author="alice", reason="ramp up")
    assert result is not None
    assert result["persisted"] == {"max_samples": True}
    assert len(live.updates) == 1
    update = live.updates[0]
    assert update.scope == "task"
    assert update.provenance.author == "alice"
    assert update.provenance.reason == "ramp up"
    change = update.changes[0]
    assert (change.config, change.name) == ("eval", "max_samples")
    assert (change.value, change.previous, change.cleared) == (30, 20, False)


async def test_config_update_recorded_for_log_buffer() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)

    result = await task_limits("t1", log_buffer=20)
    assert result is not None
    assert result["persisted"] == {"log_buffer": True}
    change = live.updates[0].changes[0]
    assert (change.config, change.name) == ("eval", "log_buffer")
    assert (change.value, change.previous) == (20, 10)
    # a rejected log_shared set (no shared sync active) records nothing
    live.updates.clear()
    result = await task_limits("t1", log_shared=30)
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_idempotent_resend_records_nothing() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    result = await task_limits("t1", max_samples=20)
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_dry_run_records_nothing() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    result = await task_limits("t1", max_samples=30, dry_run=True)
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_unadjustable_knob_records_nothing() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)  # no sample semaphore

    result = await task_limits("t1", max_samples=30)
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_recorded_for_adaptive_pin_and_clear() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    limiter = _adaptive_limiter()
    register_task_sample_semaphore("t1", limiter)

    # pin: recorded with previous=None ("no prior pin" — the recording layer
    # falls back to the log's launch value, None for an adaptive task)
    result = await task_limits("t1", max_samples=30)
    assert result is not None
    assert result["persisted"] == {"max_samples": True}
    change = live.updates[0].changes[0]
    assert (change.config, change.name) == ("eval", "max_samples")
    assert (change.value, change.previous, change.cleared) == (30, None, False)

    # re-send of the same value records nothing
    live.updates.clear()
    result = await task_limits("t1", max_samples=30)
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []

    # a repin records the honest previous
    result = await task_limits("t1", max_samples=12)
    assert result is not None
    change = live.updates[0].changes[0]
    assert (change.value, change.previous, change.cleared) == (12, 30, False)

    # clear: cleared=True with the released pin as previous
    live.updates.clear()
    result = await task_limits("t1", max_samples="clear")
    assert result is not None
    assert result["persisted"] == {"max_samples": True}
    change = live.updates[0].changes[0]
    assert (change.value, change.previous, change.cleared) == (None, 12, True)

    # no-op clear (nothing pinned) records nothing
    live.updates.clear()
    result = await task_limits("t1", max_samples="clear")
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []
    assert limiter.override is None


async def test_config_update_process_scope_fans_out_to_all_live_logs() -> None:
    from inspect_ai._control.limits import process_limits

    live1 = _RecordingLive()
    live2 = _RecordingLive()
    _register_with_live("e1", "t1", live1)
    _register_with_live("e2", "t2", live2)

    result = await process_limits(timeout=120, author="alice")
    assert result["persisted"] == {"timeout": True}
    for live in (live1, live2):
        assert len(live.updates) == 1
        update = live.updates[0]
        assert update.scope == "process"
        change = update.changes[0]
        assert (change.config, change.name, change.value) == (
            "generate",
            "timeout",
            120,
        )
        # no prior override: previous is filled per-log from launch config
        # (by TaskLogger), so the applier-level record leaves it None
        assert change.previous is None


async def test_config_update_process_scope_skips_finished_logs() -> None:
    """A finished log declines the record without reading as a failure."""
    from inspect_ai._control.limits import process_limits

    done = _RecordingLive(finished=True)
    running = _RecordingLive()
    _register_with_live("e1", "t1", done)
    _register_with_live("e2", "t2", running)

    result = await process_limits(timeout=120)
    # the running task's log recorded the change — the earlier-finished
    # sibling's decline must not flip persisted to False
    assert result["persisted"] == {"timeout": True}
    assert done.updates == []
    assert len(running.updates) == 1


async def test_config_update_process_scope_all_finished_reports_unpersisted() -> None:
    from inspect_ai._control.limits import process_limits

    done = _RecordingLive(finished=True)
    _register_with_live("e1", "t1", done)

    result = await process_limits(timeout=120)
    # applied, but no live log carries the record
    assert result["persisted"] == {"timeout": False}
    assert done.updates == []


async def test_config_update_partial_fanout_failure_reports_unpersisted() -> None:
    from inspect_ai._control.limits import process_limits

    ok = _RecordingLive()
    bad = _RecordingLive(fail=True)
    _register_with_live("e1", "t1", ok)
    _register_with_live("e2", "t2", bad)

    result = await process_limits(timeout=120)
    assert result["persisted"] == {"timeout": False}
    # the record still landed where it could
    assert len(ok.updates) == 1


async def test_config_update_model_filter_stamped_in_provenance() -> None:
    """A --model-filtered max_connections retune records the filter."""
    from inspect_ai._control.limits import process_limits

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    await _register_controller(name="openai/gpt-4", max=100, start=50)
    await _register_controller(name="anthropic/claude", max=100, start=50)

    result = await process_limits(max_connections=30, model="claude")
    assert result["persisted"] == {"max_connections": True}
    assert live.updates[0].provenance.metadata == {"max_connections_model": "claude"}

    # an unfiltered retune carries no filter metadata
    live.updates.clear()
    await process_limits(max_connections=40)
    assert live.updates[0].provenance.metadata == {}


async def test_config_update_max_connections_recorded_without_controllers() -> None:
    """A retune matching no controller is stored, and recorded when made."""
    from inspect_ai._control.limits import process_limits

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    await _register_controller(name="openai/gpt-4", max=100, start=50)

    result = await process_limits(max_connections=30, model="claude")
    assert result["persisted"] == {"max_connections": True}
    [update] = live.updates
    assert update.scope == "process"
    assert update.provenance.metadata == {"max_connections_model": "claude"}
    change = update.changes[0]
    assert (change.config, change.name) == ("generate", "max_connections")
    # no controller to read: each log fills it from its launch config
    assert (change.value, change.previous) == (30, None)

    # a re-send of the same retune is a no-op
    live.updates.clear()
    result = await process_limits(max_connections=30, model="claude")
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_max_connections_resend_after_other_model() -> None:
    """A re-send records nothing unless a retune since could select its models."""
    from inspect_ai._control.limits import process_limits

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    a = await _register_controller(name="openai/a", max=100, start=50)
    b = await _register_controller(name="openai/b", max=100, start=50)

    await process_limits(max_connections=30, model="openai/a")
    await process_limits(max_connections=40, model="openai/b")
    live.updates.clear()
    result = await process_limits(max_connections=30, model="openai/a")
    assert result["persisted"] is None
    assert live.updates == []

    # a global retune since then also set `openai/a`: the re-send changes it
    await process_limits(max_connections=50)
    live.updates.clear()
    result = await process_limits(max_connections=30, model="openai/a")
    assert result["persisted"] == {"max_connections": True}
    assert (a.max, b.max) == (30, 50)


async def test_config_update_mixed_scopes_split_by_scope() -> None:
    """One PATCH carrying task and process knobs writes one update per scope."""
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    result = await task_limits("t1", max_samples=30, max_retries=3)
    assert result is not None
    assert result["persisted"] == {"max_samples": True, "max_retries": True}
    assert [u.scope for u in live.updates] == ["task", "process"]
    # both updates from the one PATCH share provenance
    assert live.updates[0].provenance == live.updates[1].provenance


async def test_config_update_clear_with_no_override_records_nothing() -> None:
    from inspect_ai._control.limits import process_limits

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)

    result = await process_limits(timeout="clear")
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_clear_records_cleared_change() -> None:
    from inspect_ai._control.limits import process_limits

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    set_generate_config_override("timeout", 120)

    result = await process_limits(timeout="clear")
    assert result["persisted"] == {"timeout": True}
    change = live.updates[0].changes[0]
    assert (change.cleared, change.value, change.previous) == (True, None, 120)


async def test_config_update_recorded_for_sample_limit_override() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)

    result = await task_limits("t1", token_limit=5000, author="alice", reason="runaway")
    assert result is not None
    assert result["persisted"] == {"token_limit": True}
    update = live.updates[0]
    assert update.scope == "task"
    assert update.provenance.author == "alice"
    assert update.provenance.reason == "runaway"
    change = update.changes[0]
    assert (change.config, change.name) == ("eval", "token_limit")
    # `previous` None = no prior override (the recording layer falls back to
    # the log's launch value)
    assert (change.value, change.previous, change.cleared) == (5000, None, False)

    # an idempotent re-send records nothing
    live.updates.clear()
    result = await task_limits("t1", token_limit=5000)
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []

    # a re-tune records the prior override as `previous`
    result = await task_limits("t1", token_limit=8000)
    assert result is not None
    change = live.updates[0].changes[0]
    assert (change.value, change.previous) == (8000, 5000)


async def test_config_update_sample_limit_clear_records_cleared_change() -> None:
    from inspect_ai.util._limit_overrides import set_sample_limit_override

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    set_sample_limit_override("t1", "time_limit", 600)

    result = await task_limits("t1", time_limit="clear")
    assert result is not None
    assert result["persisted"] == {"time_limit": True}
    update = live.updates[0]
    assert update.scope == "task"
    change = update.changes[0]
    assert (change.config, change.name) == ("eval", "time_limit")
    assert (change.cleared, change.value, change.previous) == (True, None, 600)

    # a clear with no active override records nothing
    live.updates.clear()
    result = await task_limits("t1", message_limit="clear")
    assert result is not None
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_recording_failure_degrades_to_persisted_false() -> None:
    live = _RecordingLive(fail=True)
    _register_with_live("e1", "t1", live)
    limiter = ResizableLimiter(20)
    register_task_sample_semaphore("t1", limiter)

    result = await task_limits("t1", max_samples=30)
    assert result is not None
    # the retune still applied — recording is bookkeeping, never control
    assert limiter.limit == 30
    assert result["persisted"] == {"max_samples": False}


async def test_config_update_process_scope_with_no_live_logs() -> None:
    from inspect_ai._control.limits import process_limits

    register_eval("e1", 5, task_id="t1")  # no live logger

    result = await process_limits(max_retries=3)
    # applied, but recorded in no log
    assert result["persisted"] == {"max_retries": False}


async def test_config_update_records_key_change() -> None:
    """A --key retune is recorded as an audit-only "concurrency" change."""
    from inspect_ai._control.config_record import inherited_config_updates
    from inspect_ai._control.limits import process_limits
    from inspect_ai.util._concurrency import get_or_create_semaphore

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    await get_or_create_semaphore("google_web_search", 10, None, True)

    result = await process_limits(
        key="google_web_search", key_limit=3, reason="provider incident"
    )
    assert result["persisted"] == {"google_web_search": True}
    update = live.updates[0]
    assert update.scope == "process"
    assert update.provenance.reason == "provider incident"
    change = update.changes[0]
    assert (change.config, change.name) == ("concurrency", "google_web_search")
    assert (change.value, change.previous) == (3, 10)
    # process-scoped like the other process knobs: it joins the run's
    # inheritance snapshot for logs that start later
    assert len(inherited_config_updates()) == 1


async def test_config_update_key_retune_to_current_value_records_nothing() -> None:
    from inspect_ai._control.limits import process_limits
    from inspect_ai.util._concurrency import get_or_create_semaphore

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    await get_or_create_semaphore("google_web_search", 10, None, True)

    result = await process_limits(key="google_web_search", key_limit=10)
    assert result["persisted"] is None
    assert live.updates == []


async def test_config_update_key_mixed_previous_records_none() -> None:
    """Entries sharing a name with disagreeing old limits get previous=None."""
    from inspect_ai._control.limits import process_limits
    from inspect_ai.util._concurrency import get_or_create_semaphore

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    await get_or_create_semaphore("model", 10, "model#account1", True)
    await get_or_create_semaphore("model", 5, "model#account2", True)

    await process_limits(key="model", key_limit=3)
    change = live.updates[0].changes[0]
    assert (change.config, change.name, change.value) == ("concurrency", "model", 3)
    assert change.previous is None


async def test_config_update_inheritance_snapshot() -> None:
    from inspect_ai._control.config_record import inherited_config_updates
    from inspect_ai._control.eval_state import reset_run_registries
    from inspect_ai._control.limits import process_limits

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)

    await process_limits(timeout=120, author="alice")
    inherited = inherited_config_updates()
    assert len(inherited) == 1
    copy = inherited[0]
    assert copy.provenance.metadata == {"inherited": True}
    assert copy.provenance.author == "alice"
    # the original accumulated update is not mutated by the snapshot
    assert live.updates[0].provenance.metadata == {}
    # task-scoped changes are not accumulated
    register_task_sample_semaphore("t1", ResizableLimiter(20))
    await task_limits("t1", max_samples=30)
    assert len(inherited_config_updates()) == 1

    # run-boundary reset clears the accumulator
    reset_run_registries()
    assert inherited_config_updates() == []


class _QueuedTaskLogger(TaskLogger):
    """Just the recording slice of TaskLogger (bypasses its heavy __init__)."""

    def __init__(self, fail: bool = False) -> None:
        self.updates: list[Any] = []
        self.fail = fail
        self._location = "mock://log"
        self._process_updates_recorded = 0

    async def log_config_update(self, update: Any) -> bool:
        if self.fail:
            raise RuntimeError("boom")
        self.updates.append(update)
        return True


async def test_config_update_catch_up_for_task_queued_at_retune_time() -> None:
    """A logger inited before a process retune catches up at task start.

    A run's initial loggers are all init()ed up front while retunes fan out
    only to registered evals, so a task queued behind --max-tasks records a
    retune applied while it waited via the watermark catch-up that task_run
    invokes just before register_eval.
    """
    from inspect_ai._control.limits import process_limits

    queued = _QueuedTaskLogger()
    # init-time snapshot: no retunes yet
    await queued.record_inherited_config_updates()
    assert queued.updates == []

    # a retune lands while the task waits: it fans out to the running
    # task's registered log, but `queued` is not yet a fan-out target
    running = _RecordingLive()
    _register_with_live("e1", "t1", running)
    result = await process_limits(timeout=120)
    assert result["persisted"] == {"timeout": True}
    assert len(running.updates) == 1
    assert queued.updates == []

    # at task start (immediately before register_eval) the queued logger
    # catches up; the copy is marked inherited with original provenance
    await queued.record_inherited_config_updates()
    assert len(queued.updates) == 1
    assert queued.updates[0].scope == "process"
    assert queued.updates[0].provenance.metadata == {"inherited": True}

    # the watermark makes the catch-up idempotent
    await queued.record_inherited_config_updates()
    assert len(queued.updates) == 1


async def test_config_update_catch_up_failure_degrades_to_warning() -> None:
    from inspect_ai._control.limits import process_limits

    await process_limits(timeout=120)

    failing = _QueuedTaskLogger(fail=True)
    # recording is bookkeeping, never control: the failure must not raise
    await failing.record_inherited_config_updates()
    assert failing.updates == []

    # the watermark advanced past the failed update — no retry loop
    failing.fail = False
    await failing.record_inherited_config_updates()
    assert failing.updates == []


async def test_config_update_default_author_falls_back_to_os_user() -> None:
    import getpass

    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    await task_limits("t1", max_samples=30)
    assert live.updates[0].provenance.author == getpass.getuser()


async def test_config_update_route_carries_provenance_params() -> None:
    live = _RecordingLive()
    _register_with_live("e1", "t1", live)
    register_task_sample_semaphore("t1", ResizableLimiter(20))

    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        patched = await client.patch(
            "/tasks/t1/config",
            params={
                "max_samples": 40,
                "author": "alice <a@example.org>",
                "reason": "provider incident",
            },
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["persisted"] == {"max_samples": True}
        update = live.updates[0]
        assert update.provenance.author == "alice <a@example.org>"
        assert update.provenance.reason == "provider incident"

        # process route too
        patched = await client.patch(
            "/config", params={"max_retries": 2, "reason": "fail fast"}
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["persisted"] == {"max_retries": True}


def test_config_update_programmatic_patch_records_identically_to_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-ctl mutation produces the same config_updates records as the CLI.

    Open question 3 of design/ctl/config-log-persistence.md. The property
    this pins: record construction is entirely server-side, at the PATCH
    config handler / applier choke point — the ctl CLI contributes nothing to
    the record beyond assembling query params. That is what makes recording
    hold for *every* HTTP client: a Python ``ControlClient`` (or curl)
    speaking the same routes gets correct records for free, with no client
    cooperation. If any part of the behavior migrated into the CLI (say,
    provenance assembly the server merely stores), the raw-PATCH leg or the
    equality assertion below would break.

    Pinned by driving one retune (a task-scoped ``max_samples`` plus a
    process-scoped ``timeout``) through a raw PATCH and through the real
    ``inspect ctl config`` command against the same server app, then
    comparing the recorded updates field-for-field (timestamps aside).
    Author/reason are passed explicitly on both legs: author *defaulting*
    (git identity) is deliberately client-side — the server records whatever
    ``author`` param arrives — so defaulting stays out of the comparison.
    """
    from _control.conftest import cli_runner
    from inspect_ai._cli.ctl import ctl_command
    from inspect_ai._cli.ctl._fetch import _FetchedSummaries
    from inspect_ai._control import CONTROL_API_VERSION

    def fresh_target() -> tuple[_RecordingLive, ResizableLimiter]:
        """Identical launch state for each leg."""
        _reset_all_states()
        live = _RecordingLive()
        _register_with_live("e1", "t1", live)
        limiter = ResizableLimiter(20)
        register_task_sample_semaphore("t1", limiter)
        return live, limiter

    async def asgi_patch(params: dict[str, Any]) -> dict[str, Any]:
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            response = await client.patch("/tasks/t1/config", params=params)
        assert response.status_code == 200, response.text
        return cast(dict[str, Any], response.json())

    # --- programmatic path: a raw PATCH, exactly what a ControlClient sends
    live, limiter = fresh_target()
    view = anyio.run(
        asgi_patch,
        {
            "max_samples": 30,
            "timeout": 120,
            "author": "alice",
            "reason": "provider incident",
        },
    )
    assert view["persisted"] == {"max_samples": True, "timeout": True}
    assert limiter.limit == 30
    programmatic = [update.model_dump() for update in live.updates]

    # the record is written, with full shape and provenance (not just present)
    assert [update["scope"] for update in programmatic] == ["task", "process"]
    task_change = programmatic[0]["changes"][0]
    assert (task_change["config"], task_change["name"]) == ("eval", "max_samples")
    assert (task_change["value"], task_change["previous"]) == (30, 20)
    process_change = programmatic[1]["changes"][0]
    assert (process_change["config"], process_change["name"]) == (
        "generate",
        "timeout",
    )
    # a first override has no prior value; the recording layer leaves previous
    # None for TaskLogger to fill from launch config (see the fan-out tests)
    assert (process_change["value"], process_change["previous"]) == (120, None)
    for update in programmatic:
        assert update["provenance"]["author"] == "alice"
        assert update["provenance"]["reason"] == "provider incident"

    # --- CLI path: the real `inspect ctl config` command against the same
    # server app (only the UDS transport is bridged to ASGI — the CLI's knob
    # → param assembly and the server's handler → applier → record run real)
    class _Server:
        pid = 7
        socket_path = "/tmp/7.sock"
        started_at = 100.0
        api_version = CONTROL_API_VERSION

    summary = {
        "task_id": "t1",
        "task": "task_one",
        "eval_id": "e1",
        "socket_path": "/tmp/7.sock",
        "pid": 7,
        "status": "running",
        "samples": {},
        "started_at": 100.0,
        "keep_alive": False,
    }
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._http.list_discovered_servers", lambda: [_Server()]
    )
    monkeypatch.setattr(
        "inspect_ai._cli.ctl._fetch._fetch_summaries",
        lambda servers, **kwargs: _FetchedSummaries([summary], []),
    )

    def asgi_request_json(
        socket_path: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        mutate: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        assert socket_path == "/tmp/7.sock"
        assert path == "/tasks/t1/config" and mutate == "patch"
        return anyio.run(asgi_patch, params or {})

    monkeypatch.setattr("inspect_ai._cli.ctl._http._request_json", asgi_request_json)

    live, limiter = fresh_target()
    result = cli_runner().invoke(
        ctl_command,
        [
            "config",
            "--max-samples",
            "30",
            "--timeout",
            "120",
            "--author",
            "alice",
            "--reason",
            "provider incident",
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert limiter.limit == 30
    cli = [update.model_dump() for update in live.updates]

    # both paths wrote records — identical field-for-field modulo timestamp
    def sans_timestamp(dumps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                **dump,
                "provenance": {
                    key: value
                    for key, value in dump["provenance"].items()
                    if key != "timestamp"
                },
            }
            for dump in dumps
        ]

    assert sans_timestamp(cli) == sans_timestamp(programmatic)


# ---------------------------------------------------------------------------
# CLI rendering
# ---------------------------------------------------------------------------


def test_print_config(capsys: pytest.CaptureFixture[str]) -> None:
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_samples": {
                    "scope": "task",
                    "limit": 20,
                    "in_use": 5,
                    "adjustable": True,
                },
                "max_sandboxes": {
                    "scope": "process",
                    "providers": [{"type": "docker", "limit": 8, "in_use": 3}],
                },
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "config:" in out
    # every knob line is labeled with its scope
    assert "max samples [task]:         20 (5 in use)" in out
    assert "max sandboxes [process]:    docker 8 (3 in use)" in out


def test_print_config_max_subprocesses(capsys: pytest.CaptureFixture[str]) -> None:
    """An active subprocess limiter renders its limit; a dry-run set an arrow."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": True,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_subprocesses": {"scope": "process", "limit": 16, "in_use": 9},
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": {"max_subprocesses": 4},
            "warnings": [],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "max subprocesses [process]: 16 → 4 (9 in use)" in out


def test_print_config_max_subprocesses_inactive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A run with no subprocess limiter yet renders the knob as inactive."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_subprocesses": {"scope": "process"},
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert (
        "max subprocesses [process]: inactive (no adjustable subprocess limiter yet)"
        in out
    )


def test_print_config_updated_with_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_samples": {"scope": "task", "adjustable": False},
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": {"max_samples": 30},
            "warnings": ["max_samples is not adjustable for this eval."],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "updated config:" in out
    assert "not adjustable" in out
    assert "max sandboxes [process]:    none in effect" in out
    assert "! max_samples is not adjustable" in out


def test_print_config_dry_run_header(capsys: pytest.CaptureFixture[str]) -> None:
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": True,
            "knobs": {
                "max_samples": {
                    "scope": "task",
                    "limit": 20,
                    "in_use": 0,
                    "adjustable": True,
                },
                "max_sandboxes": {
                    "scope": "process",
                    "providers": [{"type": "docker", "limit": 8, "in_use": 3}],
                },
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": {"max_samples": 40, "max_sandboxes": 16},
            "warnings": [],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "would-be config (dry run):" in out
    # would-be values render as `current → requested`, not the bare current value
    assert "max samples [task]:         20 → 40 (0 in use)" in out
    assert "docker 8 → 16 (3 in use)" in out


def test_print_config_dry_run_unchanged_knob_has_no_arrow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dry-run knob whose requested value equals the current one shows no arrow."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": True,
            "knobs": {
                "max_samples": {
                    "scope": "task",
                    "limit": 20,
                    "in_use": 0,
                    "adjustable": True,
                },
                # max_sandboxes not in `requested` (only max_samples was set),
                # and max_samples requested == current, so no line gets an arrow.
                "max_sandboxes": {
                    "scope": "process",
                    "providers": [{"type": "docker", "limit": 8, "in_use": 3}],
                },
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": {"max_samples": 20},
            "warnings": [],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "→" not in out
    assert "max samples [task]:         20 (0 in use)" in out
    assert "docker 8 (3 in use)" in out


def test_print_config_adaptive_section(capsys: pytest.CaptureFixture[str]) -> None:
    """The adaptive path renders live controller state instead of a bare label.

    The max_samples view here is the *older server's* adaptive shape
    (adjustable=False, no numbers) — current servers send the adjustable
    tracking/pinned shape covered by the tests below.
    """
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_samples": {
                    "scope": "task",
                    "adjustable": False,
                    "tracks_adaptive": True,
                },
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {
                    "scope": "process",
                    "adaptive": [
                        {
                            "name": "openai/gpt-4",
                            "limit": 45,
                            "in_use": 40,
                            "min": 1,
                            "max": 100,
                            "recent_changes": [
                                {
                                    "at": 1.0,
                                    "from": 50,
                                    "to": 45,
                                    "reason": "rate_limit",
                                },
                            ],
                        }
                    ],
                },
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "max samples [task]:         tracks adaptive connections (see below)" in out
    assert "adaptive connections [process]:" in out
    assert "openai/gpt-4: 45 (40 in use), range 1–100" in out
    assert "last: 50→45 rate_limit" in out


def _adaptive_max_samples_config(view: dict[str, Any]) -> dict[str, Any]:
    return {
        "dry_run": False,
        "knobs": {
            "max_samples": {"scope": "task", **view},
            "max_sandboxes": {"scope": "process", "providers": []},
            "max_connections": {"scope": "process", "adaptive": []},
        },
        "requested": None,
        "warnings": [],
        "notes": [],
    }


def test_print_config_adaptive_tracking_arm(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unpinned adaptive limiter renders numbers + the tracking hint.

    Guards the arm discriminator: the tracking view carries adjustable=True,
    so an adjustable-first chain would misrender it with the static arm.
    """
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        _adaptive_max_samples_config(
            {
                "limit": 25,
                "in_use": 18,
                "adjustable": True,
                "tracks_adaptive": True,
                "override": None,
            }
        ),
        changed=False,
    )
    out = capsys.readouterr().out
    assert (
        "max samples [task]:         25 (18 in use, tracking adaptive "
        "connections — set to pin)" in out
    )


def test_print_config_adaptive_pinned_arm(capsys: pytest.CaptureFixture[str]) -> None:
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        _adaptive_max_samples_config(
            {
                "limit": 8,
                "in_use": 8,
                "adjustable": True,
                "tracks_adaptive": True,
                "override": 8,
            }
        ),
        changed=False,
    )
    out = capsys.readouterr().out
    assert (
        "max samples [task]:         8 (8 in use, pinned — 'clear' resumes "
        "adaptive tracking)" in out
    )


def test_print_config_adaptive_dry_run_shows_ceiling_arrow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dry-run max_connections renders the ceiling as `max → requested`."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": True,
            "knobs": {
                "max_samples": {"scope": "task", "adjustable": False},
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {
                    "scope": "process",
                    "adaptive": [
                        {
                            "name": "openai/gpt-4",
                            "limit": 50,
                            "in_use": 10,
                            "min": 1,
                            "max": 100,
                            "recent_changes": [],
                        }
                    ],
                },
            },
            "requested": {"max_connections": 30},
            "warnings": [],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "range 1–100 → 30" in out


def test_print_config_process_scope(capsys: pytest.CaptureFixture[str]) -> None:
    """The process-level view (no max_samples knob) shows max samples as per-task."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                # note: no "max_samples" knob → process scope
                "max_sandboxes": {
                    "scope": "process",
                    "providers": [{"type": "docker", "limit": 8, "in_use": 3}],
                },
                "max_connections": {
                    "scope": "process",
                    "adaptive": [
                        {
                            "name": "openai/gpt-4",
                            "limit": 45,
                            "in_use": 40,
                            "min": 1,
                            "max": 100,
                            "recent_changes": [],
                        }
                    ],
                },
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "max samples [task]:         per task (pass a task to view/set)" in out
    assert "docker 8 (3 in use)" in out
    assert "adaptive connections [process]:" in out


def test_print_config_buffer_knobs_and_notes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The absorbed buffer knobs render with their task scope; notes print last."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "log_buffer": {"scope": "task", "value": 10, "pending": 2},
                "log_shared": {"scope": "task", "value": None},
            },
            "requested": None,
            "warnings": [],
            "notes": ["--max-connections applies process-wide."],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "log buffer [task]:          10 samples (2 pending)" in out
    assert "shared sync [task]:         off" in out
    assert "note: --max-connections applies process-wide." in out


def test_print_config_retry_overrides(capsys: pytest.CaptureFixture[str]) -> None:
    """Retry knobs render the live override, or 'launch config' when unset."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "timeout": {"scope": "process", "override": None},
                "attempt_timeout": {"scope": "process", "override": 30},
                "max_retries": {"scope": "process", "override": None},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "  timeout [process]:          launch config" in out
    assert "  attempt timeout [process]:  30s (override)" in out
    assert "  max retries [process]:      launch config" in out


def test_print_config_retry_overrides_dry_run_arrows(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dry-run renders `current → requested`, with `clear` shown as its meaning."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": True,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "timeout": {"scope": "process", "override": None},
                "attempt_timeout": {"scope": "process", "override": 30},
                "max_retries": {"scope": "process", "override": None},
            },
            "requested": {"timeout": 300, "attempt_timeout": "clear", "max_retries": 0},
            "warnings": [],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "launch config → 300s" in out
    assert "30s (override) → launch config" in out
    # 0 is a real requested value (no retries), not a clear
    assert "  max retries [process]:      launch config → 0\n" in out


def test_print_config_omits_retry_knobs_for_older_server(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An older server's view has no retry knobs — no line, no value claim."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "timeout" not in out
    assert "max retries" not in out


def test_print_config_sample_limit_overrides(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Sample-limit knobs render the live override, or 'launch config' when unset."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "target": {"scope": "task", "task_id": "t1", "task": "demo"},
            "dry_run": False,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "time_limit": {"scope": "task", "override": 600},
                "token_limit": {"scope": "task", "override": None},
                "message_limit": {"scope": "task", "override": None},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "  time limit [task]:          600s (override)" in out
    assert "  token limit [task]:         launch config" in out
    assert "  message limit [task]:       launch config" in out


def test_print_config_sample_limit_overrides_dry_run_arrows(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dry-run renders `current → requested`, with `clear` shown as its meaning."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "target": {"scope": "task", "task_id": "t1", "task": "demo"},
            "dry_run": True,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "time_limit": {"scope": "task", "override": 600},
                "token_limit": {"scope": "task", "override": None},
                "message_limit": {"scope": "task", "override": None},
            },
            "requested": {
                "time_limit": "clear",
                "token_limit": 50000,
                "message_limit": 0,
            },
            "warnings": [],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "600s (override) → launch config" in out
    assert "launch config → 50000" in out
    # 0 is a real requested value, not a clear
    assert "  message limit [task]:       launch config → 0\n" in out


def test_print_config_sample_limits_process_placeholder(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The process view can't show the task-scoped limit knobs — placeholder."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "target": {"scope": "process", "task_id": None, "task": None},
            "dry_run": False,
            "knobs": {
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "  time limit [task]:          per task (pass a task to view/set)" in out
    assert "  token limit [task]:         per task (pass a task to view/set)" in out
    assert "  message limit [task]:       per task (pass a task to view/set)" in out


def test_compose_config_sample_limit_overrides() -> None:
    """The composed view carries the limit knobs with their task scope."""
    from inspect_ai._cli.ctl._config import _compose_config
    from inspect_ai._cli.ctl._mutate import _DirectiveScope
    from inspect_ai._control.views import TaskConfigView

    scope = _DirectiveScope(
        socket_path="/tmp/sock",
        pid=123,
        task_id="t1",
        task="demo",
        header="demo (t1)",
        siblings=0,
    )
    limits_view: TaskConfigView = {
        # a task envelope always carries max_samples — it is the
        # task/process discriminator (_as_task_view)
        "max_samples": {"limit": 4, "in_use": 0, "adjustable": True},
        "limits": {"time_limit": None, "token_limit": 5000, "message_limit": None},
        "max_sandboxes": [],
        "adaptive": [],
        "buffer": None,
        "requested": None,
        "warnings": [],
        "dry_run": False,
    }
    config = _compose_config(
        scope,
        limits_view,
        dry_run=False,
        set_values=True,
        notes=[],
    )
    assert config["knobs"]["token_limit"] == {"scope": "task", "override": 5000}
    assert config["knobs"]["time_limit"] == {"scope": "task", "override": None}
    assert config["knobs"]["message_limit"] == {"scope": "task", "override": None}


def test_print_config_concurrency_keys_section(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The named-key section lists registry entries with their scope label."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": False,
            "knobs": {
                "max_samples": {"scope": "task", "adjustable": False},
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "concurrency": {
                    "scope": "process",
                    "keys": [
                        {
                            "name": "fixed",
                            "limit": 4,
                            "in_use": 0,
                            "adjustable": False,
                        },
                        {
                            "name": "google_web_search",
                            "limit": 10,
                            "in_use": 3,
                            "adjustable": True,
                        },
                    ],
                },
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        },
        changed=False,
    )
    out = capsys.readouterr().out
    assert "concurrency keys [process]:" in out
    assert "google_web_search: 10 (3 in use)" in out
    assert "fixed: 4 (0 in use) — not adjustable" in out


def test_print_config_concurrency_keys_empty_states(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An empty registry renders a placeholder, distinct from an old server.

    Named limits are created lazily on first use, so an eval can genuinely
    have zero entries early on — the placeholder keeps the `--key` knob
    discoverable and tells that state apart from a server whose view predates
    the section (`keys` is None).
    """
    from inspect_ai._cli.ctl._render import _print_config

    def view(keys: list[dict[str, Any]] | None) -> dict[str, Any]:
        return {
            "dry_run": False,
            "knobs": {
                "max_samples": {"scope": "task", "adjustable": False},
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "concurrency": {"scope": "process", "keys": keys},
            },
            "requested": None,
            "warnings": [],
            "notes": [],
        }

    _print_config(view([]), changed=False)
    out = capsys.readouterr().out
    assert (
        "concurrency keys [process]: none registered yet "
        "(named limits appear on first use)" in out
    )

    _print_config(view(None), changed=False)
    out = capsys.readouterr().out
    assert "concurrency keys [process]: not reported (older server)" in out


def test_print_config_concurrency_keys_dry_run_arrow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dry-run key set renders the targeted key as `current → requested`."""
    from inspect_ai._cli.ctl._render import _print_config

    _print_config(
        {
            "dry_run": True,
            "knobs": {
                "max_samples": {"scope": "task", "adjustable": False},
                "max_sandboxes": {"scope": "process", "providers": []},
                "max_connections": {"scope": "process", "adaptive": []},
                "concurrency": {
                    "scope": "process",
                    "keys": [
                        {
                            "name": "google_web_search",
                            "limit": 10,
                            "in_use": 3,
                            "adjustable": True,
                        },
                    ],
                },
            },
            "requested": {"concurrency:google_web_search": 4},
            "warnings": [],
            "notes": [],
        },
        changed=True,
    )
    out = capsys.readouterr().out
    assert "google_web_search: 10 → 4 (3 in use)" in out


def test_process_scope_note() -> None:
    """The process-wide scope note fires only for a global knob in a multi-eval process."""
    from inspect_ai._cli.ctl._config import _process_scope_note

    # nothing set → no note
    assert _process_scope_note([], 3) is None
    # global knob set but process hosts a single eval → distinction invisible
    assert _process_scope_note(["--max-connections"], 1) is None
    # single global knob across a multi-eval process → singular "applies"
    note = _process_scope_note(["--max-connections"], 3)
    assert note == (
        "--max-connections applies process-wide — every active task in "
        "this process is affected."
    )
    # both global knobs → plural "apply", joined
    note = _process_scope_note(["--max-connections", "--max-sandboxes"], 2)
    assert (
        note
        == "--max-connections and --max-sandboxes apply process-wide — every active task in this process is affected."
    )


def test_limits_route_error_becomes_500() -> None:
    """A directive exception surfaces as the structured 500."""
    from inspect_ai._control import server as server_mod

    # a limiter whose setter raises when applied
    class _Boom(ResizableLimiter):
        @property
        def limit(self) -> int:
            return 5

        @limit.setter
        def limit(self, value: int) -> None:
            raise RuntimeError("boom")

    register_eval("e1", 5, task_id="t1")
    register_task_sample_semaphore("t1", _Boom(5))

    async def scenario() -> httpx.Response:
        app = server_mod.ControlServer(run_id="test")._build_app()
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            return await client.patch("/tasks/t1/config", params={"max_samples": 9})

    response = asyncio.run(scenario())
    assert response.status_code == 500
    assert "boom" in response.json()["error"]
