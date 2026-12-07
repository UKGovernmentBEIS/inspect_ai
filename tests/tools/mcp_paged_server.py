"""MCP stdio server that lists its tools over several pages (mcp 2.x low-level API).

The second page's cursor is an empty string, which is a valid cursor.
"""

import importlib
from typing import Any

import anyio
from mcp import types
from mcp.server.stdio import stdio_server

PAGES: dict[str | None, tuple[list[str], str | None]] = {
    None: (["search", "fetch"], ""),
    "": (["delete"], "page-3"),
    "page-3": (["rename"], None),
}


async def on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
    names, next_cursor = PAGES[params.cursor if params else None]
    return types.ListToolsResult.model_validate(
        {
            "tools": [
                {"name": name, "description": name, "inputSchema": {"type": "object"}}
                for name in names
            ],
            "nextCursor": next_cursor,
        }
    )


async def on_call_tool(ctx: Any, params: Any) -> types.CallToolResult:
    return types.CallToolResult.model_validate(
        {"content": [{"type": "text", "text": f"called {params.name}"}]}
    )


async def main() -> None:
    # resolved dynamically so this module type-checks under mcp 1.x as well
    server = importlib.import_module("mcp.server.lowlevel").Server(
        "paged", on_list_tools=on_list_tools, on_call_tool=on_call_tool
    )
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(main)
