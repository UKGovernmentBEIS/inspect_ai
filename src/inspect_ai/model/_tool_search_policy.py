from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, NamedTuple


class _ToolSearchToolsPolicy(NamedTuple):
    apply: Callable[[list[Any]], list[Any]]
    cache_key: str


_tool_search_tools_policy: ContextVar[_ToolSearchToolsPolicy | None] = ContextVar(
    "tool_search_tools_policy", default=None
)


@contextmanager
def tool_search_tools_policy(
    policy: Callable[[list[Any]], list[Any]], *, cache_key: str
) -> Iterator[None]:
    """Apply `policy` to the tools of every `tool_search` result read in this context.

    The agent bridge uses it to keep only the discovered tools it grants. The
    OpenAI Responses encoder applies it to each result it replays to the model. This
    module does not import the OpenAI SDK, so callers that never reach that
    encoder can set the policy without it.

    The policy changes the request after the model-output cache key is computed
    from the unfiltered input, so `cache_key` (every value the policy depends
    on) is added to that key (`tool_search_tools_policy_cache_key`).
    """
    token = _tool_search_tools_policy.set(_ToolSearchToolsPolicy(policy, cache_key))
    try:
        yield
    finally:
        _tool_search_tools_policy.reset(token)


def apply_tool_search_tools_policy(tools: list[Any]) -> list[Any]:
    """`tools` after the policy set with `tool_search_tools_policy`, if any."""
    policy = _tool_search_tools_policy.get()
    return policy.apply(tools) if policy is not None and tools else tools


def tool_search_tools_policy_cache_key() -> str | None:
    """The `cache_key` of the policy set with `tool_search_tools_policy`, if any."""
    policy = _tool_search_tools_policy.get()
    return policy.cache_key if policy is not None else None
