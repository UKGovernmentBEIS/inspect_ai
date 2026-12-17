import inspect
from typing import (
    Any,
    Callable,
    Dict,
    get_args,
    get_type_hints,
)

from docstring_parser import Docstring, parse
from pydantic import BaseModel, Field, field_serializer

from inspect_ai._util.redact import REDACTED as REDACTED
from inspect_ai.util._json import JSONType, json_schema, json_schema_dump

from ._tool_description import tool_description
from ._tool_params import ToolParam, ToolParams

# Cache for parse_tool_info results, keyed on function id.
# We store (func, ToolInfo) tuples so the strong reference to func prevents
# id reuse while the entry exists, and we can validate identity on lookup.
_tool_info_cache: dict[int, tuple[Any, "ToolInfo"]] = {}


class ToolInfo(BaseModel):
    """Specification of a tool (JSON Schema compatible)

    If you are implementing a ModelAPI, most LLM libraries can
    be passed this object (dumped to a dict) directly as a function
    specification. For example, in the OpenAI provider:

    ```python
    ChatCompletionToolParam(
        type="function",
        function=tool.model_dump(
            mode="json", exclude_none=True, exclude={"options"}
        ),
    )
    ```

    Leave out `options`, as shown: they tell the provider how to send the
    tool and are not part of the function definition.

    In some cases the field names don't match up exactly. In that case
    call `model_dump()` on the `parameters` field. For example, in the
    Anthropic provider:

    ```python
    ToolParam(
        name=tool.name,
        description=tool.description,
        input_schema=tool.parameters.model_dump(mode="json", exclude_none=True),
    )
    ```

    Dump in JSON mode, as shown, so parameter defaults such as an `Enum`
    member are converted to JSON values.

    A schema declared as a dict (e.g. by an MCP server or an agent bridge
    client) keeps keywords that `JSONSchema` has no field for, such as `oneOf`
    or `$ref`, as extra fields, and `model_dump()` includes them. The built-in
    providers send them only to APIs that accept full JSON Schema (Anthropic).
    """

    name: str
    """Name of tool."""
    description: str
    """Short description of tool."""
    parameters: ToolParams = Field(default_factory=ToolParams)
    """JSON Schema of tool parameters object."""
    options: dict[str, Any] | None = Field(default=None)
    """Optional property bag that can be used by the model provider to customize the implementation of the tool

    For a remote MCP server tool, `headers` values are redacted when serialized.
    """

    @field_serializer("options")
    def _serialize_options(
        self, options: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return redact_mcp_server_options(self.name, options)


MCP_SERVER_TOOL_PREFIX = "mcp_server_"
"""Name prefix of the `ToolInfo` that carries a remote MCP server's config."""


def tool_function_dump(
    tool: ToolInfo, exclude: set[str] | None = None
) -> dict[str, Any]:
    """A tool as a function definition: its name, description and parameters.

    `options` tell the provider how to send the tool (for example Anthropic's
    `defer_loading`, or web search settings), so they are left out of what the
    model or API receives. *exclude* is passed to `json_schema_dump`.
    """
    function = json_schema_dump(tool, exclude=exclude)
    function.pop("options", None)
    return function


def redact_mcp_server_options(
    name: str, options: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Remote MCP server tool options with header values redacted.

    A remote MCP server's `headers` (including `Authorization`) are credentials
    the provider sends to the server. The live `ToolInfo.options` keep them for
    the provider; serialized forms (eval logs, events, `model_dump()`) don't.
    The serialization is lossy: a `ToolInfo` read back from a log (e.g. for
    replay) has `"<redacted>"` header values, and providers refuse to send it
    (see `mcp_server_config()`).
    All header values are redacted (not only credential-like ones) since the
    header names are kept and the values rarely matter for analysis.
    """
    if (
        options is not None
        and name.startswith(MCP_SERVER_TOOL_PREFIX)
        and options.get("type") in ("http", "sse")
        and isinstance(options.get("url"), str)
        and isinstance(headers := options.get("headers"), dict)
        and headers
    ):
        return options | {"headers": {key: REDACTED for key in headers}}
    else:
        return options


INTERNAL_TOOL_TYPE = "__internal_tool_type__"
"""Well-known ``ToolInfo.options`` key carrying the
:class:`~inspect_ai._util.content.ContentToolUse` ``tool_type`` literal
(``"web_search"`` / ``"code_execution"`` / ``"mcp_call"``) for tools that a
model provider may execute server-side within a single API call."""


def internal_tool_type(tool: ToolInfo) -> str | None:
    """Return the server-side tool type if ``tool`` is an internal tool.

    Internal tools (:func:`~inspect_ai.tool.web_search`,
    :func:`~inspect_ai.tool.code_execution`, hosted MCP) set
    :data:`INTERNAL_TOOL_TYPE` in their ``options``; this returns that value
    so callers (e.g. agent-bridge filters) can distinguish them from
    ordinary function tools without name-matching. Returns ``None`` for
    function tools.
    """
    return (tool.options or {}).get(INTERNAL_TOOL_TYPE)


def parse_tool_info(func: Callable[..., Any]) -> ToolInfo:
    return _parse_tool_info_shared(func).model_copy(deep=True)


def _described_tool_info(func: Callable[..., Any]) -> ToolInfo | None:
    # tool may already have registry attributes w/ tool info — these can be
    # updated at any time via set_tool_description / tool_with, so always
    # check them fresh (no caching for this path).
    description = tool_description(func)
    if (
        description.name
        and description.description
        and description.parameters is not None
    ):
        return ToolInfo(
            name=description.name,
            description=description.description,
            parameters=description.parameters,
        )
    return None


def _parse_tool_info_shared(func: Callable[..., Any]) -> ToolInfo:
    described = _described_tool_info(func)
    if described is not None:
        return described

    # check cache for the expensive reflection/docstring work
    func_id = id(func)
    cached = _tool_info_cache.get(func_id)
    if cached is not None and cached[0] is func:
        return cached[1]

    # get_type_hints requires a function, method, module, or class
    # For callable instances (objects with __call__),
    # resolve type hints from the __call__ method instead.
    if inspect.isfunction(func) or inspect.ismethod(func):
        type_hints = get_type_hints(func)
        func_name = func.__name__
    else:
        type_hints = get_type_hints(type(func).__call__)
        func_name = type(func).__name__

    signature = inspect.signature(func)
    docstring = inspect.getdoc(func)
    parsed_docstring: Docstring | None = parse(docstring) if docstring else None

    # build a lookup of docstring param info (parse once, not per-parameter)
    docstring_params: dict[str, Dict[str, str]] = {}
    if parsed_docstring:
        for ds_param in parsed_docstring.params:
            schema: Dict[str, str] = {"description": ds_param.description or ""}
            if ds_param.type_name:
                schema["docstring_type"] = ds_param.type_name
            docstring_params[ds_param.arg_name] = schema

    info = ToolInfo(name=func_name, description="")

    for param_name, param in signature.parameters.items():
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue

        tool_param = ToolParam()

        # Look up docstring info from pre-built dict
        docstring_info = docstring_params.get(param_name, {})

        # Get type information from type annotations
        if param_name in type_hints:
            tool_param = json_schema(type_hints[param_name])
        # as a fallback try to parse it from the docstring
        # (this is minimally necessary for backwards compatiblity
        #  with tools gen1 type parsing, which only used docstrings)
        elif "docstring_type" in docstring_info:
            json_type = python_type_to_json_type(docstring_info["docstring_type"])
            if json_type and (json_type in get_args(JSONType)):
                tool_param = ToolParam(type=json_type)

        # Get default value
        if param.default is param.empty:
            info.parameters.required.append(param_name)
        else:
            tool_param.default = param.default

        # Add description from docstring
        if "description" in docstring_info:
            tool_param.description = docstring_info["description"]

        # append the tool param
        info.parameters.properties[param_name] = tool_param

    # Add function description if available
    if parsed_docstring:
        if parsed_docstring.description:
            info.description = parsed_docstring.description.strip()
        elif parsed_docstring.long_description:
            info.description = parsed_docstring.long_description.strip()
        elif parsed_docstring.short_description:
            info.description = parsed_docstring.short_description.strip()

        # Add examples if available
        if parsed_docstring.examples:
            examples = "\n\n".join(
                [(example.description or "") for example in parsed_docstring.examples]
            )
            info.description = f"{info.description}\n\nExamples\n\n{examples}"

    _tool_info_cache[func_id] = (func, info)
    return info


def parse_docstring(docstring: str | None, param_name: str) -> Dict[str, str]:
    if not docstring:
        return {}

    parsed_docstring: Docstring = parse(docstring)

    for param in parsed_docstring.params:
        if param.arg_name == param_name:
            schema: Dict[str, str] = {"description": param.description or ""}

            if param.type_name:
                schema["docstring_type"] = param.type_name

            return schema

    return {}


def python_type_to_json_type(python_type: str) -> JSONType | None:
    match python_type:
        case "str":
            return "string"
        case "int":
            return "integer"
        case "float":
            return "number"
        case "bool":
            return "boolean"
        case "list":
            return "array"
        case "dict":
            return "object"
        case "None":
            return "null"
        case _:
            return None
