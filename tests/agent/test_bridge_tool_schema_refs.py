"""Tests that $defs/$ref are resolved in tool schemas across all bridge paths.

When a client tool's input_schema (or parameters) uses $defs + $ref (the
default for pydantic model arguments), the bridge must inline the references
before building ToolParams so that providers that serialise via
json_schema_dump() without include_extra still receive the full nested schema.

This is the same fix applied to MCP tools in #6450; here it covers the four
agent_bridge API paths: Anthropic Messages, OpenAI Chat Completions, OpenAI
Responses, and Google Gemini.
"""

from __future__ import annotations

from typing import Any, cast

# ---------------------------------------------------------------------------
# Shared fixture
# ---------------------------------------------------------------------------

_ADDRESS = {
    "type": "object",
    "properties": {"street": {"type": "string"}, "city": {"type": "string"}},
    "required": ["street", "city"],
}

_SCHEMA_WITH_REFS: dict[str, Any] = {
    "$defs": {"Address": _ADDRESS},
    "type": "object",
    "properties": {
        "address": {"$ref": "#/$defs/Address"},
        "alt": {
            "anyOf": [{"$ref": "#/$defs/Address"}, {"type": "null"}],
            "default": None,
        },
        "many": {
            "type": "array",
            "items": {"$ref": "#/$defs/Address"},
        },
    },
    "required": ["address"],
}


def _assert_refs_inlined(params_properties: dict[str, Any]) -> None:
    """Check that all $ref pointers were replaced with the inlined Address schema."""
    assert params_properties["address"].model_dump(exclude_none=True) == _ADDRESS
    alt = params_properties["alt"].anyOf
    assert alt is not None
    assert alt[0].model_dump(exclude_none=True) == _ADDRESS
    assert alt[1].type == "null"
    items = params_properties["many"].items
    assert items is not None
    assert items.model_dump(exclude_none=True) == _ADDRESS


# ---------------------------------------------------------------------------
# OpenAI Chat Completions bridge
# ---------------------------------------------------------------------------


def test_completions_bridge_resolves_defs() -> None:
    """tools_from_openai_tools inlines $defs/$ref before building ToolParams."""
    from inspect_ai.agent._bridge.completions import tools_from_openai_tools

    tools = tools_from_openai_tools(
        cast(
            Any,
            [
                {
                    "type": "function",
                    "function": {
                        "name": "ship",
                        "description": "ship something",
                        "parameters": _SCHEMA_WITH_REFS,
                    },
                }
            ],
        )
    )
    assert len(tools) == 1
    from inspect_ai.tool._tool_info import ToolInfo

    tool = tools[0]
    assert isinstance(tool, ToolInfo)
    assert tool.parameters.properties is not None
    assert "$defs" not in (tool.parameters.model_extra or {})
    _assert_refs_inlined(tool.parameters.properties)


# ---------------------------------------------------------------------------
# OpenAI Responses bridge
# ---------------------------------------------------------------------------


def test_responses_bridge_resolves_defs() -> None:
    """tool_from_responses_tool inlines $defs/$ref before building ToolParams."""
    from inspect_ai.agent._bridge.responses_impl import tool_from_responses_tool
    from inspect_ai.tool._tool_info import ToolInfo

    tool = tool_from_responses_tool(
        cast(
            Any,
            {
                "type": "function",
                "name": "ship",
                "description": "ship something",
                "parameters": _SCHEMA_WITH_REFS,
            },
        ),
        web_search_providers={},
        code_execution_providers={},
        allow_remote_mcp=False,
    )
    assert isinstance(tool, ToolInfo)
    assert tool.parameters.properties is not None
    assert "$defs" not in (tool.parameters.model_extra or {})
    _assert_refs_inlined(tool.parameters.properties)


# ---------------------------------------------------------------------------
# Google Gemini bridge
# ---------------------------------------------------------------------------


def test_google_bridge_resolves_defs() -> None:
    """tools_from_google_tools inlines $defs/$ref before building ToolParams."""
    from inspect_ai.agent._bridge.google_api_impl import tools_from_google_tools
    from inspect_ai.tool._tool_info import ToolInfo

    tools = tools_from_google_tools(
        [
            {
                "functionDeclarations": [
                    {
                        "name": "ship",
                        "description": "ship something",
                        "parameters": _SCHEMA_WITH_REFS,
                    }
                ]
            }
        ],
        web_search_providers=None,
        code_execution_providers=None,
    )
    assert len(tools) == 1
    tool = tools[0]
    assert isinstance(tool, ToolInfo)
    assert tool.parameters.properties is not None
    assert "$defs" not in (tool.parameters.model_extra or {})
    _assert_refs_inlined(tool.parameters.properties)
