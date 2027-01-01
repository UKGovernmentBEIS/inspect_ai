from collections.abc import Mapping
from logging import Filter, LogRecord, getLogger
from types import TracebackType
from typing import Any

from typing_extensions import override

from inspect_ai._util.redact import redact_url
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.tool._tool_info import MCP_SERVER_TOOL_PREFIX, REDACTED, ToolInfo

from .._tool import Tool, ToolResult
from ._config import (
    MCPServerConfigHTTP,
    authorization_header_values,
    strip_bearer,
)
from ._types import MCPServer


class MCPServerRemote(MCPServer):
    def __init__(self, config: MCPServerConfigHTTP) -> None:
        self._config = config

    @override
    async def tools(self) -> list[Tool]:
        return [mcp_server_tool(self._config)]

    # no-op async context manager as we don't manage resources
    @override
    async def __aenter__(self) -> MCPServer:
        return self

    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        pass


def mcp_server_tool(config: MCPServerConfigHTTP) -> Tool:
    async def execute() -> ToolResult:
        raise RuntimeError("MCPServerTool should not be called directly")

    name = f"{MCP_SERVER_TOOL_PREFIX}{config.name}"

    return ToolDef(
        execute,
        name=name,
        description=name,
        options=config.model_dump(),
    ).as_tool()


def is_mcp_server_tool(tool: ToolInfo) -> bool:
    return tool.name.startswith(MCP_SERVER_TOOL_PREFIX) and tool.options is not None


def mcp_server_config(tool: ToolInfo) -> MCPServerConfigHTTP:
    """The remote MCP server config carried by an MCP server tool.

    Raises:
        ValueError: If the server's credentials were redacted (e.g. the
            `ToolInfo` was read back from an eval log), rather than sending the
            redaction marker to the server as a credential.
    """
    config = MCPServerConfigHTTP.model_validate(tool.options)
    redacted = [
        name for name, value in (config.headers or {}).items() if value == REDACTED
    ]
    # the agent bridge sends a recorded `authorization_token` as "BEARER <token>"
    if not any(name.lower() == "authorization" for name in redacted) and any(
        strip_bearer(value) == REDACTED
        for value in authorization_header_values(config.headers)
    ):
        redacted.append("Authorization")
    if redacted:
        raise ValueError(
            f"Remote MCP server '{config.name}' has redacted credentials "
            f"(headers: {', '.join(redacted)}). Its tool definition was likely read "
            "from an eval log, which doesn't record MCP server credentials. Pass "
            "the server (e.g. `mcp_server_http()`) to generate instead."
        )
    return config


def redact_anthropic_mcp_servers(request: dict[str, Any]) -> dict[str, Any]:
    """Anthropic request with `mcp_servers[].authorization_token` redacted.

    Handles `mcp_servers` at the top level and under `extra_body`. Returns
    `request` itself when there is nothing to redact; otherwise a copy (the
    request sent to the provider is never modified).
    """

    def redact_servers(servers: Any) -> Any:
        if not isinstance(servers, list) or not any(
            isinstance(s, dict) and s.get("authorization_token") for s in servers
        ):
            return servers
        return [
            s | {"authorization_token": REDACTED}
            if isinstance(s, dict) and s.get("authorization_token")
            else s
            for s in servers
        ]

    redacted = request
    servers = request.get("mcp_servers")
    if (new_servers := redact_servers(servers)) is not servers:
        redacted = redacted | {"mcp_servers": new_servers}
    extra_body = request.get("extra_body")
    if isinstance(extra_body, dict):
        servers = extra_body.get("mcp_servers")
        if (new_servers := redact_servers(servers)) is not servers:
            redacted = redacted | {
                "extra_body": extra_body | {"mcp_servers": new_servers}
            }
    return redacted


def redact_responses_mcp_tools(request: dict[str, Any]) -> dict[str, Any]:
    """OpenAI Responses request with `tools[type=mcp]` header values redacted.

    Returns `request` itself when there is nothing to redact; otherwise a copy
    (the request sent to the provider is never modified).
    """

    def has_headers(tool: Any) -> bool:
        return (
            isinstance(tool, dict)
            and tool.get("type") == "mcp"
            and isinstance(tool.get("headers"), dict)
            and len(tool["headers"]) > 0
        )

    tools = request.get("tools")
    if not isinstance(tools, list) or not any(has_headers(t) for t in tools):
        return request
    return request | {
        "tools": [
            t | {"headers": {k: REDACTED for k in t["headers"]}}
            if has_headers(t)
            else t
            for t in tools
        ]
    }


def redact_interactions_mcp_tools(request: dict[str, Any]) -> dict[str, Any]:
    """Google Interactions payload with `mcp_server` headers and URL credentials redacted.

    Walks nested dicts, lists, and tuples (covering top-level `tools`, echoed
    responses, and nested error payloads such as `error.details` or
    `interaction.tools`) and redacts `webhook_config.uris` credentials. Returns
    `request` itself when nothing needs redaction.
    """
    redacted = _redact_nested_interactions_payload(request)
    return redacted if isinstance(redacted, dict) else request


def _redact_nested_interactions_payload(value: Any) -> Any:
    if isinstance(value, dict):
        is_mcp = value.get("type") == "mcp_server"
        changed = False
        items: dict[Any, Any] = {}
        for key, item in value.items():
            if is_mcp and key == "headers" and isinstance(item, dict) and item:
                new_item: Any = {k: REDACTED for k in item}
            elif is_mcp and key == "url" and isinstance(item, str):
                new_item = redact_url(item)
            elif key == "webhook_config" and isinstance(item, dict):
                new_item = _redact_webhook_config(item)
            else:
                new_item = _redact_nested_interactions_payload(item)
            if new_item is not item and new_item != item:
                changed = True
            items[key] = new_item
        return items if changed else value
    if isinstance(value, (list, tuple)):
        new_items = [_redact_nested_interactions_payload(item) for item in value]
        if any(new is not old for new, old in zip(new_items, value)):
            return tuple(new_items) if isinstance(value, tuple) else new_items
        return value
    return value


def _redact_webhook_config(config: dict[str, Any]) -> dict[str, Any]:
    uris = config.get("uris")
    if not isinstance(uris, (list, tuple)):
        return config
    new_uris_list = [redact_url(u) if isinstance(u, str) else u for u in uris]
    new_uris: list[Any] | tuple[Any, ...] = (
        tuple(new_uris_list) if isinstance(uris, tuple) else new_uris_list
    )
    if new_uris == uris:
        return config
    return {**config, "uris": new_uris}


def redact_grok_mcp_tools(request: dict[str, Any]) -> dict[str, Any]:
    """Grok request with `tools[].mcp` `authorization` and `extraHeaders` redacted.

    Returns `request` itself when there is nothing to redact; otherwise a copy
    (the request sent to the provider is never modified).
    """

    def redact(tool: Any) -> Any:
        mcp = tool.get("mcp") if isinstance(tool, dict) else None
        if not isinstance(mcp, dict):
            return tool
        redacted = mcp
        if mcp.get("authorization"):
            redacted = redacted | {"authorization": REDACTED}
        if isinstance(headers := mcp.get("extraHeaders"), dict) and headers:
            redacted = redacted | {"extraHeaders": {k: REDACTED for k in headers}}
        return tool if redacted is mcp else tool | {"mcp": redacted}

    tools = request.get("tools")
    if not isinstance(tools, list):
        return request
    new_tools = [redact(t) for t in tools]
    if all(new is old for new, old in zip(new_tools, tools)):
        return request
    return request | {"tools": new_tools}


def _redact_nested_mcp_servers(value: Any, in_mcp_servers: bool = False) -> Any:
    """`value` with every `mcp_servers[].authorization_token` redacted, at any depth.

    Covers each request shape the SDK logs, e.g. a message body, `extra_body`
    and batch `requests[].params`. Returns `value` itself when nothing changes;
    otherwise copies only the containers on the path to a redacted token.
    """
    if isinstance(value, Mapping):
        if in_mcp_servers and value.get("authorization_token") not in (None, ""):
            return {**value, "authorization_token": REDACTED}
        items = {
            key: _redact_nested_mcp_servers(item, key == "mcp_servers")
            for key, item in value.items()
        }
        changed = any(items[key] is not item for key, item in value.items())
        return items if changed else value
    if isinstance(value, list | tuple):
        new_items = [_redact_nested_mcp_servers(item, in_mcp_servers) for item in value]
        changed = any(new is not old for new, old in zip(new_items, value))
        return type(value)(new_items) if changed else value
    return value


class _AnthropicRequestOptionsRedactor(Filter):
    """Redacts MCP tokens in the Anthropic SDK's "Request options" debug record.

    At debug level the SDK logs each request's options, and Inspect captures
    debug records into the eval log. The request sent is not modified.
    """

    def filter(self, record: LogRecord) -> bool:
        # a single mapping argument is stored as `record.args` itself
        options = record.args
        if record.msg == "Request options: %s" and isinstance(options, Mapping):
            # an exception here would fail the request being logged, so if the
            # options can't be walked (e.g. nested too deeply) log without them
            try:
                record.args = _redact_nested_mcp_servers(options)
            except Exception:
                record.args = ("<omitted: request options could not be redacted>",)
        return True


_anthropic_request_options_redactor = _AnthropicRequestOptionsRedactor()


def redact_anthropic_sdk_debug_log() -> None:
    """Install the redactor on the Anthropic SDK's request logger (idempotent)."""
    getLogger("anthropic._base_client").addFilter(_anthropic_request_options_redactor)
