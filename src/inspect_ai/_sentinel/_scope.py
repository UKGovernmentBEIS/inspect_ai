from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Literal, NamedTuple

if TYPE_CHECKING:
    from inspect_ai.event._model import ModelEvent

ModelOrigin = Literal[
    "agent",
    "environment",
    "helper",
    "tool",
    "compaction",
    "approval",
    "review",
    "sampling",
    "sentinel",
    "scorer",
    "setup",
    "utility",
]
"""Where a model call was made (`ModelEvent.origin`); only `"agent"` is an agent turn.

`"utility"` is a bridged request's call that its agent classified as utility (`set_agent_bridge_context()`): not an agent turn, but checked by sentinels as one (`is_checked_turn()`).
"""

# the name of an agent bridge's tool-stage check span (type `sentinel`), which
# replay never assigns to a native call
BRIDGE_CHECK_SPAN = "sentinel_bridge"


class _Scope(NamedTuple):
    origin: ModelOrigin
    final: bool


# the phase fence: model calls are agent turns only while the solvers run
_solving: ContextVar[bool] = ContextVar("sentinel_solving", default=False)
_scope: ContextVar[_Scope] = ContextVar(
    "sentinel_scope", default=_Scope("agent", False)
)


@contextmanager
def sentinel_solving() -> Iterator[None]:
    token = _solving.set(True)
    try:
        yield
    finally:
        _solving.reset(token)


def solving() -> bool:
    return _solving.get()


@contextmanager
def sentinel_scope(origin: ModelOrigin, *, final: bool = False) -> Iterator[None]:
    token = enter_scope(origin, final=final)
    try:
        yield
    finally:
        exit_scope(token)


def current_origin() -> ModelOrigin:
    """The origin of a model call made here: the innermost region's kind, `"setup"` for an agent call outside the solve.

    An agent call (not in a final region) made where the agent bridge context (`current_agent_bridge_context()`) is utility's is `"utility"`.
    """
    # deferred: importing it loads `inspect_ai.agent`, which imports this module
    from inspect_ai.agent._bridge.context import current_agent_bridge_context

    scope = _scope.get()
    if scope.origin != "agent":
        return scope.origin
    if not solving():
        return "setup"
    context = current_agent_bridge_context()
    if not scope.final and context is not None and context.kind == "utility":
        return "utility"
    return "agent"


def is_agent_turn(origin: str | None) -> bool:
    """Whether a model call with this origin is one of its conversation's agent turns.

    The one rule, live and from a log: a kind added later reads as not a turn.
    """
    return origin == "agent"


def is_checked_turn(origin: str | None) -> bool:
    """Whether a sentinel checks a model call with this origin at its generate stages, live and in replay.

    An agent turn, or a call its bridged agent classified as utility: the classification comes from the agent's own requests, so it shapes the timeline but does not exempt the call from monitoring.
    """
    return origin in ("agent", "utility")


def adds_no_turn(event: "ModelEvent") -> bool:
    """Whether a model call returned no message outside the agent's turns.

    Native compaction's events have no message and a non-agent origin, which
    is `"compaction"` or, inside a final scope such as a scorer's, that
    scope's origin. An agent turn with no message (e.g. a sentinel's refusal),
    a bridged agent's `"utility"` request with none (a sidecar ending it) and
    logs that predate `origin` are kept.
    """
    return (
        event.output.empty
        and event.origin is not None
        and not is_checked_turn(event.origin)
    )


def in_final_scope() -> bool:
    return _scope.get().final


def enter_scope(origin: ModelOrigin, *, final: bool = False) -> Token[_Scope]:
    # innermost wins, except that nothing inside a final scope changes it
    current = _scope.get()
    return _scope.set(current if current.final else _Scope(origin, final))


def exit_scope(token: Token[_Scope]) -> None:
    _scope.reset(token)
