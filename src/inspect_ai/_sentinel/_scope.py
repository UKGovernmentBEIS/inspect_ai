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
]
"""Where a model call was made (`ModelEvent.origin`); only `"agent"` is an agent turn."""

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
    """The origin of a model call made here: the innermost region's kind, `"setup"` for an agent call outside the solve."""
    origin = _scope.get().origin
    return "setup" if origin == "agent" and not solving() else origin


def classified_utility() -> bool:
    """Whether an agent turn made here is for a bridged request its agent classified as utility (`ModelEvent.utility`).

    The agent bridge context (`current_agent_bridge_context()`) is utility's, and a model call made here is an agent turn (a final region's origin is never `"agent"`). The call is still an agent turn: the classification comes from the agent's own requests, so it changes how the call is shown and nothing a sentinel checks.
    """
    # deferred: importing it loads `inspect_ai.agent`, which imports this module
    from inspect_ai.agent._bridge.context import current_agent_bridge_context

    if current_origin() != "agent":
        return False
    context = current_agent_bridge_context()
    return context is not None and context.kind == "utility"


def is_agent_turn(origin: str | None) -> bool:
    """Whether a model call with this origin is one of its conversation's agent turns.

    The one rule, live and from a log: a kind added later reads as not a turn.
    """
    return origin == "agent"


def adds_no_turn(event: "ModelEvent") -> bool:
    """Whether a model call returned no message outside the agent's turns.

    Native compaction's events have no message and a non-agent origin, which
    is `"compaction"` or, inside a final scope such as a scorer's, that
    scope's origin. An agent turn with no message (e.g. a sentinel's refusal)
    and logs that predate `origin` are kept.
    """
    return (
        event.output.empty
        and event.origin is not None
        and not is_agent_turn(event.origin)
    )


def in_final_scope() -> bool:
    return _scope.get().final


def enter_scope(origin: ModelOrigin, *, final: bool = False) -> Token[_Scope]:
    # innermost wins, except that nothing inside a final scope changes it
    current = _scope.get()
    return _scope.set(current if current.final else _Scope(origin, final))


def exit_scope(token: Token[_Scope]) -> None:
    _scope.reset(token)
