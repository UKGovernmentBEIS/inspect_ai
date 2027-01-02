from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import JsonValue

from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.model._providers.providers import validate_openai_client
from inspect_ai.tool._tools._code_execution import CodeExecutionProviders
from inspect_ai.tool._tools._web_search._web_search import WebSearchProviders

if TYPE_CHECKING:
    from openai.types.responses import Response


async def inspect_responses_api_request(
    json_data: dict[str, Any],
    headers: dict[str, str] | None,
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: AgentBridge,
) -> "Response":
    validate_openai_client("agent bridge")

    from .responses_impl import inspect_responses_api_request_impl

    return await inspect_responses_api_request_impl(
        json_data, headers, web_search, code_execution, bridge
    )


async def inspect_alpha_search_request(
    json_data: dict[str, Any],
    headers: dict[str, str] | None,
    web_search: WebSearchProviders | None,
    bridge: AgentBridge,
) -> dict[str, JsonValue]:
    validate_openai_client("agent bridge")

    from .responses_impl import inspect_alpha_search_request_impl

    return await inspect_alpha_search_request_impl(
        json_data, headers, web_search, bridge
    )
