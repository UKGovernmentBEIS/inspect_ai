import json

from inspect_ai.model import ChatMessageUser
from inspect_ai.model._providers.util.llama31 import Llama31Handler
from inspect_ai.tool import ToolInfo
from inspect_ai.tool._tool_info import tool_function_dump
from inspect_ai.tool._tool_params import ToolParam, ToolParams
from inspect_ai.util._json import json_schema_dump


def _tool() -> ToolInfo:
    return ToolInfo(
        name="get_vpop",
        description="Get a vpop.",
        parameters=ToolParams(
            properties={"options": ToolParam(type="string", description="d")}
        ),
        options={"defer_loading": True},
    )


def test_tool_function_dump_leaves_out_options() -> None:
    function = tool_function_dump(_tool())
    assert set(function) == {"name", "description", "parameters"}
    # a parameter named "options" is part of the function and is kept
    assert function["parameters"]["properties"]["options"] == {
        "type": "string",
        "description": "d",
    }


def test_tool_function_dump_matches_json_schema_dump_without_options() -> None:
    tool = _tool()
    expected = json_schema_dump(tool, exclude={"description"})
    del expected["options"]
    assert tool_function_dump(tool, exclude={"description"}) == expected


def test_llama31_tool_prompt_leaves_out_tool_options() -> None:
    [system, _] = Llama31Handler("llama-3.1").input_with_tools(
        [ChatMessageUser(content="hi")], [_tool()]
    )
    function = tool_function_dump(_tool())
    assert json.dumps(function, indent=2) in system.text
    assert "defer_loading" not in system.text

