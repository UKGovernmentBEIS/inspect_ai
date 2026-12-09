"""Dump and restore sample-root limit usage and related in-memory runtime.

Persisted as ``sample_runtime.json`` in the checkpoint host context.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from pydantic import JsonValue


def dump_sample_runtime() -> dict[str, Any]:
    """Snapshot sample-root runtime for the host context.

    Always returns a payload (zeros included) so fire writes the file.
    Presence on disk means this checkpoint has runtime state.
    ``token_interval_reference`` is filled in by the checkpointer at write
    time — the trigger lives there, not on the limit trees.

    ``sample_elapsed`` is the wall-clock time of every attempt so far,
    measured from the sample clock's start (``time_elapsed`` comes from the
    time-limit node, whose origin restore resets after hydration, so it
    misses the time an attempt spends before restore). ``working_elapsed``
    is the working time of every attempt so far and ``working_waiting`` the
    rest of ``sample_elapsed``.
    """
    from inspect_ai._sentinel._stats import dump_sentinel_stats
    from inspect_ai._util.working import sample_timing
    from inspect_ai.model._model import (
        sample_model_fallbacks_context_var,
        sample_model_usage,
        sample_role_usage,
    )
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.util._limit import (
        _CostLimit,
        _TimeLimit,
        _TokenLimit,
        _tree_root,
        _TurnLimit,
        cost_limit_tree,
        time_limit_tree,
        token_limit_tree,
        turn_limit_tree,
    )

    token_usage = ModelUsage()
    token_root = _tree_root(token_limit_tree)
    if isinstance(token_root, _TokenLimit):
        token_usage = token_root._usage

    cost = 0.0
    cost_root = _tree_root(cost_limit_tree)
    if isinstance(cost_root, _CostLimit):
        cost = cost_root._cost

    turns = 0
    turn_root = _tree_root(turn_limit_tree)
    if isinstance(turn_root, _TurnLimit):
        turns = turn_root._turns

    time_elapsed = 0.0
    time_root = _tree_root(time_limit_tree)
    if isinstance(time_root, _TimeLimit):
        time_elapsed = time_root.usage

    sample_elapsed = 0.0
    working_elapsed = 0.0
    timing = sample_timing()
    if timing is not None:
        sample_elapsed = timing.prior_wall + timing.elapsed()
        working_elapsed = timing.prior_working + timing.working()

    return {
        "token_usage": token_usage.model_dump(mode="json"),
        "cost": cost,
        "turns": turns,
        "time_elapsed": time_elapsed,
        "sample_elapsed": sample_elapsed,
        "working_elapsed": working_elapsed,
        "working_waiting": sample_elapsed - working_elapsed,
        "model_usage": {
            name: usage.model_dump(mode="json")
            for name, usage in sample_model_usage().items()
        },
        "role_usage": {
            name: usage.model_dump(mode="json")
            for name, usage in sample_role_usage().items()
        },
        "model_fallbacks": [
            {"model": model, "fallback_model": fallback_model, "count": count}
            for (model, fallback_model), count in (
                sample_model_fallbacks_context_var.get().items()
            )
        ],
        "sentinel_stats": dump_sentinel_stats(),
    }


def restore_sample_runtime(value: JsonValue | None, *, check: bool) -> None:
    """Reseed sample-root runtime from a prior :func:`dump_sample_runtime`.

    ``None`` (absent file / pre-this-feature checkpoint) is a no-op.
    Mutates live objects in place — no ``ContextVar.set()``.

    ``check`` separates reported usage from enforcement. Reported usage
    (counters, elapsed time, the prior working time behind every event's
    ``working_start``) is always restored. Enforcement — the working limit's
    prior usage, the ``check()`` calls, and the time limit's cancel-scope
    deadline — is restored only when ``check`` is True, i.e. for a normal
    ``"resume"``. A ``"resume_for_scoring"`` attempt must be able to score a
    sample whose budget was already spent when the checkpoint fired, so it
    arms nothing — and the restored elapsed is kept out of the deadline
    origin, so a later ``_refresh_deadline()`` (a live ``time_limit``
    retune) cannot re-arm the spent budget either.

    A budget that is already spent raises ``LimitExceededError`` and arms
    nothing, exactly as ``check=False``: the caller lets the agent restore its
    state before the sample ends on the limit, so neither the working monitor
    nor a deadline already in the past may cancel the sample first. The
    counted limits are checked before working and time, so a resume over
    several budgets reports a counted one.

    Raises:
        LimitExceededError: With ``check``, the restored usage already
            exceeds a token, cost, turn, working or time limit.
    """
    if not isinstance(value, dict):
        return

    import anyio

    from inspect_ai._sentinel._stats import restore_sentinel_stats
    from inspect_ai._util.working import sample_timing
    from inspect_ai.event._sample_limit import SampleLimitEvent
    from inspect_ai.log._transcript import transcript
    from inspect_ai.model._model import (
        sample_model_fallbacks_context_var,
        sample_model_usage_context_var,
        sample_role_usage_context_var,
    )
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.util._limit import (
        LimitExceededError,
        _CostLimit,
        _TimeLimit,
        _TokenLimit,
        _tree_root,
        _TurnLimit,
        _WorkingLimit,
        check_cost_limit,
        check_token_limit,
        check_turn_limit,
        check_working_limit,
        cost_limit_tree,
        time_limit_tree,
        token_limit_tree,
        turn_limit_tree,
        working_limit_tree,
    )

    payload: dict[str, Any] = value

    token_root = _tree_root(token_limit_tree)
    if isinstance(token_root, _TokenLimit) and payload.get("token_usage") is not None:
        token_root._usage = ModelUsage.model_validate(payload["token_usage"])

    cost_root = _tree_root(cost_limit_tree)
    if isinstance(cost_root, _CostLimit) and payload.get("cost") is not None:
        cost_root._cost = float(payload["cost"])

    turn_root = _tree_root(turn_limit_tree)
    if isinstance(turn_root, _TurnLimit) and payload.get("turns") is not None:
        turn_root._turns = int(payload["turns"])

    # Restore the prior attempt's elapsed time so `usage` / `remaining`
    # report the sample's total. A normal resume backdates the origin, so the
    # deadline (armed further down, under `check`) charges the prior attempt
    # too. A scoring resume must never enforce the prior elapsed — not even
    # through a later `_refresh_deadline()` (a live `time_limit` retune) — so
    # it keeps the origin fresh and carries the elapsed in the
    # reporting-only field.
    time_elapsed = float(payload.get("time_elapsed") or 0.0)
    time_node = _tree_root(time_limit_tree)
    time_root = time_node if isinstance(time_node, _TimeLimit) else None
    if time_root is not None and time_root._start_time is not None:
        if check:
            time_root._start_time = anyio.current_time() - time_elapsed
        else:
            time_root._start_time = anyio.current_time()
            time_root._prior_elapsed = time_elapsed
    else:
        time_root = None

    prior = _prior_attempts(payload)
    working_root = _tree_root(working_limit_tree)
    if check:
        # `monitor_working_limit` polls the root once a second with no
        # attempt awareness, so seeding a spent working budget would cancel a
        # scoring resume's plan task group before it scores.
        if (
            isinstance(working_root, _WorkingLimit)
            and working_root._start_time is not None
        ):
            working_root._prior_usage = prior.working

    timing = sample_timing()
    if timing is not None:
        # Carry the prior attempts so `sample_working_time()` — and every
        # event's `working_start` — keeps climbing across attempts. The
        # logged `working_time` stays attempt-local.
        timing.prior_wall = prior.wall
        timing.prior_working = prior.working

    model_usage = sample_model_usage_context_var.get(None)
    if model_usage is not None:
        _restore_usage_dict(model_usage, payload.get("model_usage"))
    role_usage = sample_role_usage_context_var.get(None)
    if role_usage is not None:
        _restore_usage_dict(role_usage, payload.get("role_usage"))
    fallbacks = sample_model_fallbacks_context_var.get(None)
    dumped_fallbacks = payload.get("model_fallbacks")
    if fallbacks is not None:
        fallbacks.clear()
        if isinstance(dumped_fallbacks, list):
            for item in dumped_fallbacks:
                if isinstance(item, dict):
                    fallbacks[(str(item["model"]), str(item["fallback_model"]))] = int(
                        item["count"]
                    )

    restore_sentinel_stats(
        payload.get("sentinel_stats"), recorded="sentinel_stats" in payload
    )

    if check:
        try:
            check_token_limit()
            check_cost_limit()
            check_turn_limit()
            check_working_limit()
            limit = time_root.limit if time_root is not None else None
            if limit is not None and time_elapsed >= limit:
                # what `_TimeLimit.__exit__` reports for a deadline that fired
                message = f"Time limit exceeded. limit: {limit} seconds"
                transcript()._event(
                    SampleLimitEvent(type="time", message=message, limit=limit)
                )
                raise LimitExceededError(
                    "time",
                    value=time_elapsed,
                    limit=limit,
                    message=message,
                    source=time_root,
                )
        except LimitExceededError:
            if isinstance(working_root, _WorkingLimit):
                working_root._prior_usage = 0.0
            if time_root is not None:
                time_root._start_time = anyio.current_time()
                time_root._prior_elapsed = time_elapsed
            raise
        if time_root is not None:
            time_root._refresh_deadline()
        if isinstance(working_root, _WorkingLimit):
            working_root._notify_monitor()


class _PriorAttempts(NamedTuple):
    wall: float
    working: float


def _prior_attempts(payload: dict[str, Any]) -> _PriorAttempts:
    """Prior attempts' wall time and working time from a dump.

    Wall time prefers ``sample_elapsed``, then ``time_elapsed``, then
    ``working_elapsed + working_waiting``. Working time is clamped to
    ``[0, wall]``, since older snapshots can hold negative values.
    """
    working_elapsed = payload.get("working_elapsed")
    working_waiting = payload.get("working_waiting")
    if payload.get("sample_elapsed") is not None:
        prior_wall = float(payload["sample_elapsed"])
    elif payload.get("time_elapsed") is not None:
        prior_wall = float(payload["time_elapsed"])
    elif working_elapsed is not None or working_waiting is not None:
        prior_wall = float(working_elapsed or 0.0) + float(working_waiting or 0.0)
    else:
        prior_wall = 0.0
    prior_wall = max(prior_wall, 0.0)
    prior_working = min(max(float(working_elapsed or 0.0), 0.0), prior_wall)
    return _PriorAttempts(wall=prior_wall, working=prior_working)


def _restore_usage_dict(current: dict[str, Any], dumped: object) -> None:
    from inspect_ai.model._model_output import ModelUsage

    current.clear()
    if not isinstance(dumped, dict):
        return
    for name, usage in dumped.items():
        current[str(name)] = ModelUsage.model_validate(usage)
