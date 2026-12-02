from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

_tool_search_tools_policy: ContextVar[Callable[[list[Any]], list[Any]] | None] = (
    ContextVar("tool_search_tools_policy", default=None)
)


@contextmanager
def tool_search_tools_policy(
    policy: Callable[[list[Any]], list[Any]],
) -> Iterator[None]:
    """Apply `policy` to the tools of every `tool_search` result read in this context.

    The agent bridge uses it to keep only the discovered tools it grants. The
    OpenAI Responses encoder applies it (`tool_search_output_tools`). This
    module does not import the OpenAI SDK, so callers that never reach that
    encoder can set the policy without it.
    """
    token = _tool_search_tools_policy.set(policy)
    try:
        yield
    finally:
        _tool_search_tools_policy.reset(token)


def apply_tool_search_tools_policy(tools: list[Any]) -> list[Any]:
    """`tools` after the policy set with `tool_search_tools_policy`, if any."""
    policy = _tool_search_tools_policy.get()
    return policy(tools) if policy is not None and tools else tools
