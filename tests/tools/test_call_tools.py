import datetime
from dataclasses import dataclass, field
from datetime import date, time, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Coroutine,
    Dict,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
    Union,
)

import anyio
import pytest
from pydantic import BaseModel
from typing_extensions import TypedDict

from inspect_ai._util.content import ContentDocument, ContentText
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.model._call_tools import MAX_TOOL_CALL_ARGUMENTS_DEPTH, execute_tools
from inspect_ai.model._chat_message import (
    ChatMessageAssistant,
    ChatMessageTool,
)
from inspect_ai.tool import (
    Tool,
    ToolError,
    ToolParam,
    ToolParams,
    todo_write,
    tool,
    update_plan,
)
from inspect_ai.tool._tool import tool_result_content
from inspect_ai.tool._tool_call import ToolCall, ToolCallError
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.util._limit import (
    Limit,
    LimitExceededError,
    cost_limit,
    message_limit,
    time_limit,
    token_limit,
)
from inspect_ai.util._sandbox import (
    SandboxTimeoutError,
    SandboxTimeoutReason,
    SandboxUnavailableError,
)

# --- Helpers ---------------------------------------------------------------


def make_call(function_name, args):
    return ToolCall(
        id="test", function=function_name, arguments=args or {}, parse_error=None
    )


# --- Simple tool -------------------------------------------------


@tool
def incr():
    async def incr(x: int) -> int:
        """
        Increment an integer by 1.

        Args:
            x (int): The integer to increment.

        Returns:
            int: The incremented result.
        """
        return x + 1

    return incr


# --- Complex tool ----------------------------------------------


class MyTypedDict(TypedDict):
    count: int
    label: str


@dataclass
class MyDataClass:
    value: float
    flag: bool


@dataclass
class NonInitDataClass:
    value: int
    constant: int = field(default=7, init=False)
    items: list[int] = field(default_factory=list, init=False)
    doubled: int = field(default=0, init=False)

    def __post_init__(self):
        self.items.append(self.value)
        self.doubled = self.value * 2


@tool
def non_init_tool():
    async def execute(data: list[NonInitDataClass]) -> str:
        """Read dataclass values.

        Args:
            data: Values with constructor-managed fields.
        """
        return str([(d.value, d.constant, d.items, d.doubled) for d in data])

    return execute


@dataclass
class MyStringAnnotatedDataClass:
    # string annotations are what `from __future__ import annotations`
    # (PEP 563) leaves in `field.type`
    value: "float"
    flag: "bool"
    items: "list[int]" = field(default_factory=list)
    computed: "float" = field(default=0.0, init=False)


@dataclass
class MyTree:
    label: str
    children: "list[MyTree]" = field(default_factory=list)


class MyPydanticModel(BaseModel):
    name: str
    id: int


class MyEnum(str, Enum):
    ALPHA = "alpha"
    BRAVO = "bravo"


@tool
def complex_tool():
    async def complex_tool(
        text: str,
        count: int,
        ratio: float,
        active: bool,
        enum: MyEnum,
        literal: Literal["a", "b"],
        numbers: List[int],
        strings: Set[str],
        tags: Tuple[str, ...],
        mapping: Dict[str, int],
        optional_text: Optional[str],
        either: Union[int, str],
        td: MyTypedDict,
        dc: MyDataClass,
        pm: MyPydanticModel,
        timestamp: datetime.datetime,
        the_date: date,
        the_time: time,
        anything: Any,
    ) -> dict:
        """
        Echo back diverse parameters of various types.

        Args:
            text (str): A simple text string.
            count (int): An integer count.
            ratio (float): A floating-point ratio.
            active (bool): A boolean flag.
            enum (MyEnum): An enum value.
            literal (Literal['a', 'b']): A literal value.
            numbers (List[int]): A list of integers.
            strings (Set[str]): A set of strings.
            tags (Tuple[str, ...]): A tuple of strings.
            mapping (Dict[str, int]): A dict mapping strings to integers.
            optional_text (Optional[str]): An optional string value.
            either (Union[int, str]): A value that can be int or str.
            td (MyTypedDict): A TypedDict with 'count' and 'label'.
            dc (MyDataClass): A dataclass with 'value' and 'flag'.
            pm (MyPydanticModel): A Pydantic model with 'name' and 'id'.
            timestamp (datetime): A datetime object.
            the_date (date): A date object.
            the_time (time): A time object.
            anything (Any): Any arbitrary data.

        Returns:
            dict: A dictionary echoing all inputs.
        """
        return {
            "text": text,
            "count": count,
            "ratio": ratio,
            "active": active,
            "enum": enum.value,
            "literal": literal,
            "numbers": numbers,
            "strings": strings,
            "tags": tags,
            "mapping": mapping,
            "optional_text": optional_text,
            "either": either,
            "td": td,
            "dc": {"value": dc.value, "flag": dc.flag},
            "pm": pm.model_dump(),
            "timestamp": timestamp,
            "the_date": the_date,
            "the_time": the_time,
            "anything": anything,
        }

    return complex_tool


@tool
def string_annotated_tool():
    async def string_annotated_tool(dc: MyStringAnnotatedDataClass) -> dict:
        """Echo a dataclass whose fields use string annotations.

        Args:
            dc (MyStringAnnotatedDataClass): A dataclass with 'value', 'flag' and 'items'.
        """
        return {"value": dc.value, "flag": dc.flag, "items": dc.items}

    return string_annotated_tool


@tool
def tree_tool():
    async def tree_tool(tree: MyTree) -> str:
        """Describe a recursive dataclass.

        Args:
            tree (MyTree): A tree with a 'label' and 'children'.
        """
        return f"{tree.label}:{len(tree.children)}:{type(tree.children[0]).__name__ if tree.children else ''}"

    return tree_tool


@tool
def document_tool():
    async def document_tool() -> ContentDocument:
        """Return a document tool result."""
        return ContentDocument(document="/path/to/report.pdf")

    return document_tool


@tool
def mixed_content_tool():
    async def mixed_content_tool() -> list[ContentText | ContentDocument]:
        """Return mixed structured content."""
        return [
            ContentText(text="Attached report"),
            ContentDocument(document="/path/to/report.pdf"),
        ]

    return mixed_content_tool


# --- Positive tests -------------------------------------------------------
async def test_incr_simple_positive():
    """Calling incr(0) should return 1."""
    tool_def = ToolDef(incr())
    call = make_call("incr", {"x": 0})

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].content == "1"


def test_dataclass_non_init_schema():
    schema = ToolDef(non_init_tool()).parameters.properties["data"].items
    assert schema is not None
    assert schema.properties is not None
    assert list(schema.properties) == ["value"]
    assert schema.required == ["value"]


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"constant": 99},
        {"items": []},
        {"doubled": 0},
        {"constant": 99, "items": [], "doubled": 0},
    ],
)
@pytest.mark.parametrize("schema_kind", ["inferred", "permissive", "explicit"])
async def test_dataclass_non_init_fields(extra, schema_kind):
    transcript = Transcript()
    init_transcript(transcript)
    tool_def = ToolDef(non_init_tool())
    if schema_kind != "inferred":
        schema = tool_def.parameters.properties["data"].items
        assert schema is not None
        if schema_kind == "permissive":
            schema.additionalProperties = True
        else:
            assert schema.properties is not None
            schema.properties.update(
                constant=ToolParam(type="integer"),
                items=ToolParam(type="array", items=ToolParam(type="integer")),
                doubled=ToolParam(type="integer"),
            )
    call = make_call("non_init_tool", {"data": [{"value": 5, **extra}]})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [tool_def],
    )

    assert isinstance(messages[-1], ChatMessageTool)
    if extra:
        assert messages[-1].error is not None
        assert messages[-1].error.type == "parsing"
        if schema_kind == "inferred":
            assert "Additional properties are not allowed" in messages[-1].error.message
        else:
            assert "non-init dataclass fields" in messages[-1].error.message
        for name in extra:
            assert name in messages[-1].error.message
    else:
        assert messages[-1].error is None
        assert messages[-1].content == "[(5, 7, [5], 10)]"

    (event,) = [e for e in transcript.events if isinstance(e, ToolEvent)]
    assert event.error == messages[-1].error
    assert event.message_id == messages[-1].id
    assert event.completed is not None


async def test_dataclass_non_init_fields_fail_before_approval():
    from inspect_ai.approval import Approval, ApprovalPolicy, Approver, approver

    approved: list[ToolCall] = []
    executed: list[NonInitDataClass] = []

    @tool
    def overseen_non_init_tool():
        async def execute(data: list[NonInitDataClass]) -> str:
            """Read dataclass values.

            Args:
                data: Values with constructor-managed fields.
            """
            executed.extend(data)
            return "ran"

        return execute

    @approver(name="test_non_init_recorder")
    def recorder() -> Approver:
        async def approve(
            message: str, call: ToolCall, view: Any, history: Any
        ) -> Approval:
            approved.append(call)
            return Approval(decision="approve")

        return approve

    transcript = Transcript()
    init_transcript(transcript)
    tool_def = ToolDef(overseen_non_init_tool())
    call = make_call(tool_def.name, {"data": [{"value": 5}]})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [tool_def],
        approval=[ApprovalPolicy(recorder(), "*")],
    )

    assert not approved
    assert not executed
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "parsing"
    assert "do not convert back" in messages[-1].error.message
    assert "non-init dataclass fields" in messages[-1].error.message
    (event,) = [e for e in transcript.events if isinstance(e, ToolEvent)]
    assert event.error == messages[-1].error
    assert event.message_id == messages[-1].id
    assert event.completed is not None


def test_string_annotated_dataclass_schema():
    schema = ToolDef(string_annotated_tool()).parameters.properties["dc"]
    assert schema.properties is not None
    assert "computed" not in schema.properties
    assert schema.properties["value"].type == "number"
    assert schema.properties["flag"].type == "boolean"
    assert schema.properties["items"].type == "array"
    assert schema.properties["items"].items is not None
    assert schema.properties["items"].items.type == "integer"


async def test_string_annotated_dataclass_arguments():
    call = make_call(
        "string_annotated_tool", {"dc": {"value": 2, "flag": True, "items": [1, 2]}}
    )

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [ToolDef(string_annotated_tool())],
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    result = eval(messages[-1].content)
    assert result == {"value": 2.0, "flag": True, "items": [1, 2]}
    assert isinstance(result["value"], float)


@pytest.mark.parametrize(
    "children,expected",
    [([], "root:0:"), ([{"label": "leaf", "children": []}], "root:1:MyTree")],
)
async def test_recursive_dataclass_arguments(children, expected):
    schema = ToolDef(tree_tool()).parameters.properties["tree"]
    assert schema.properties is not None
    assert schema.properties["children"].type == "array"

    call = make_call("tree_tool", {"tree": {"label": "root", "children": children}})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [ToolDef(tree_tool())],
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    assert messages[-1].content == expected


async def test_deeply_nested_dict_arguments_rejected_as_parse_error():
    # providers that construct ToolCall from an already-parsed dict never go
    # through parse_tool_call, so the argument nesting bound must also be
    # enforced at execution time, surfacing as the same parsing error
    deep: dict[str, Any] = {"a": 1}
    for _ in range(MAX_TOOL_CALL_ARGUMENTS_DEPTH + 50):
        deep = {"a": deep}
    call = make_call("incr", {"x": deep})

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [ToolDef(incr())]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "parsing"
    assert "nesting depth" in messages[-1].error.message


async def test_complex_tool_all_params():
    """Exercise every parameter type in one call."""
    args = {
        "text": "hello",
        "count": 10,
        "ratio": 0.75,
        "active": False,
        "enum": "alpha",
        "literal": "a",
        "numbers": [5, 10, 15],
        "strings": ["a", "b", "c"],
        "tags": ["x", "y", "z"],
        "mapping": {"a": 1, "b": 2},
        "optional_text": "opt",
        "either": 123,
        "td": {"count": 1, "label": "one"},
        "dc": {"value": 2.5, "flag": True},
        "pm": {"name": "test", "id": 42},
        "timestamp": "2025-04-17T12:00:00",
        "the_date": "2025-04-17",
        "the_time": "12:00:00",
        "anything": {"complex": ["structure", 123]},
    }
    tool_def = ToolDef(complex_tool())
    call = make_call("complex_tool", args)

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)

    result = eval(messages[-1].content)

    # primitives
    assert result["text"] == "hello"
    assert result["count"] == 10
    assert abs(result["ratio"] - 0.75) < 1e-9
    assert result["active"] is False

    # enum/literal
    assert result["enum"] == "alpha"
    assert result["literal"] == "a"

    # collections
    assert result["numbers"] == [5, 10, 15]
    assert result["strings"] == {"a", "b", "c"}
    assert result["tags"] == ("x", "y", "z")
    assert result["mapping"] == {"a": 1, "b": 2}

    # Optional and Union
    assert result["optional_text"] == "opt"
    assert result["either"] == 123

    # TypedDict, dataclass, Pydantic
    assert result["td"] == {"count": 1, "label": "one"}
    assert result["dc"] == {"value": 2.5, "flag": True}
    assert result["pm"] == {"name": "test", "id": 42}

    # date/time/any
    assert result["timestamp"] == datetime.datetime(
        2025, 4, 17, 12, 0, 0, 0, timezone.utc
    )
    assert result["the_date"] == date(2025, 4, 17)
    assert result["the_time"] == time(12, 0, 0)
    assert result["anything"] == {"complex": ["structure", 123]}


def test_tool_result_content_preserves_documents():
    """tool_result_content preserves document content blocks."""
    document = ContentDocument(document="/path/to/report.pdf")

    assert tool_result_content([document]) == [document]


async def test_document_tool_result_preserved_as_structured_content():
    """execute_tools preserves a document tool result as structured content."""
    tool_def = ToolDef(document_tool())
    call = make_call("document_tool", {})

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].content == [ContentDocument(document="/path/to/report.pdf")]


async def test_mixed_tool_result_preserved_as_structured_content():
    """execute_tools preserves mixed text and document tool results."""
    tool_def = ToolDef(mixed_content_tool())
    call = make_call("mixed_content_tool", {})

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].content == [
        ContentText(text="Attached report"),
        ContentDocument(document="/path/to/report.pdf"),
    ]


@tool
def search_with_default_none():
    async def search(query: str, filters: dict = None) -> str:  # type: ignore[assignment]
        """Search with optional filters.

        Args:
            query: the query string.
            filters: optional filters dict.
        """
        return f"q={query} filters={filters}"

    return search


async def test_default_none_param_not_required():
    """Param with default=None (non-Optional annotation) is not required."""
    tool_def = ToolDef(search_with_default_none())

    # schema generation already treats `filters` as optional
    assert "filters" not in tool_def.parameters.required

    # model omits `filters` -- should succeed, not raise ToolParsingError
    call = make_call("search_with_default_none", {"query": "cats"})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None, f"unexpected tool error: {messages[-1].error}"
    assert messages[-1].content == "q=cats filters=None"


@tool
def perm_error_tool():
    async def execute() -> str:
        """Raise PermissionError with a custom message (no errno/filename)."""
        raise PermissionError("Sandbox policy: write to /etc denied")

    return execute


@tool
def fnf_error_tool():
    async def execute() -> str:
        """Raise FileNotFoundError with a custom message (no filename)."""
        raise FileNotFoundError("Workspace file 'config.yaml' missing")

    return execute


@tool
def sandbox_timeout_tool(reason: SandboxTimeoutReason | None = None) -> Tool:
    async def execute() -> str:
        """Raise a sandbox timeout with partial output."""
        raise SandboxTimeoutError(
            "exec timed out",
            truncated_output="partial output before timeout",
            reason=reason,
        )

    return execute


async def test_oserror_custom_message_preserved():
    """OSError subclasses raised with a bare message surface that message.

    PermissionError/FileNotFoundError constructed with a single string arg
    have .strerror/.filename == None; the model must still see the message,
    not the literal 'None'.
    """
    # PermissionError
    tool_def = ToolDef(perm_error_tool())
    call = make_call("perm_error_tool", {})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "permission"
    assert "None" not in messages[-1].error.message
    assert "Sandbox policy: write to /etc denied" in messages[-1].error.message

    # FileNotFoundError
    tool_def = ToolDef(fnf_error_tool())
    call = make_call("fnf_error_tool", {})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "file_not_found"
    assert "None" not in messages[-1].error.message
    assert "Workspace file 'config.yaml' missing" in messages[-1].error.message


@pytest.mark.parametrize("reason", [None, "command", "no_response", "unknown"])
async def test_sandbox_timeout_partial_output_returned_as_tool_result(
    reason: SandboxTimeoutReason | None,
) -> None:
    """Every timeout classification retains output and gives a timeout tool error."""
    tool_def = ToolDef(sandbox_timeout_tool(reason=reason))
    call = make_call("sandbox_timeout_tool", {})

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].content == "partial output before timeout"
    assert messages[-1].error is not None
    assert messages[-1].error.type == "timeout"
    assert messages[-1].error.message == "Command timed out before completing."


@tool
def sandbox_unavailable_tool():
    async def execute() -> str:
        """Raise SandboxUnavailableError as a dead sandbox provider would."""
        raise SandboxUnavailableError(
            'The sandbox is not running and cannot execute: service "default" is not running'
        )

    return execute


async def test_sandbox_unavailable_surfaces_as_typed_tool_error():
    """A dead sandbox is recorded with its own error type, filterable in logs."""
    tool_def = ToolDef(sandbox_unavailable_tool())
    call = make_call("sandbox_unavailable_tool", {})

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is not None
    assert messages[-1].error.type == "sandbox_unavailable"
    assert "is not running" in messages[-1].error.message


@tool
def mixed_content_and_str_tool():
    async def execute() -> list:
        """Return a list mixing Content and a raw str."""
        return [ContentText(text="header"), "RAW STRING"]

    return execute


async def test_mixed_content_and_str_list_does_not_crash():
    """Mixed Content/non-Content list result falls back to str coercion.

    Only homogeneous Content lists are passed through as structured content;
    a heterogeneous list must not crash the sample with a ValidationError.
    """
    tool_def = ToolDef(mixed_content_and_str_tool())
    call = make_call("mixed_content_and_str_tool", {})

    # previously this raised an unhandled pydantic ValidationError when
    # building the ToolEvent (outside the tool-error try/except)
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    # mixed list falls through to str() coercion rather than being treated
    # as list[Content]
    assert isinstance(messages[-1].content, str)
    assert "RAW STRING" in messages[-1].content


@tool
def value_error_tool():
    async def execute() -> str:
        """Raise a ValueError unrelated to null bytes."""
        raise ValueError("ordinary value error")

    return execute


async def test_other_value_error_escapes_the_tool_call_handler():
    """A `ValueError` other than the null-byte case is not captured as a tool failure.

    Pins the pre-existing shape so the shared `tool_call_error` mapping stays
    behaviour-neutral: the exception escapes the per-call handler (the sample
    fails) and the event is finalised by the stage's cancellation handling
    rather than recorded as a captured failure with no error.
    """
    transcript = Transcript()
    init_transcript(transcript)

    tool_def = ToolDef(value_error_tool())
    call = make_call("value_error_tool", {})
    with pytest.raises(ValueError, match="ordinary value error"):
        await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
        )

    (event,) = [e for e in transcript.events if isinstance(e, ToolEvent)]
    assert event.failed is True
    assert event.error is not None
    assert event.error.type == "cancelled"


async def test_tool_event_message_id_for_multiple_calls():
    """Each ToolEvent.message_id references its own ChatMessageTool."""
    transcript = Transcript()
    init_transcript(transcript)

    tool_def = ToolDef(incr())
    calls = [
        ToolCall(id="call-1", function="incr", arguments={"x": 1}, parse_error=None),
        ToolCall(id="call-2", function="incr", arguments={"x": 2}, parse_error=None),
        ToolCall(id="call-3", function="incr", arguments={"x": 3}, parse_error=None),
    ]

    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=calls)], [tool_def]
    )

    tool_messages = [m for m in messages if isinstance(m, ChatMessageTool)]
    tool_events = [e for e in transcript.events if isinstance(e, ToolEvent)]
    assert len(tool_messages) == 3
    assert len(tool_events) == 3

    for tool_message, tool_event in zip(tool_messages, tool_events):
        assert tool_event.id == tool_message.tool_call_id
        assert tool_event.message_id == tool_message.id

    # ensure each event has a distinct message_id (regression: previously
    # every event pointed at the first ChatMessageTool)
    assert len({e.message_id for e in tool_events}) == 3


@pytest.mark.parametrize(
    "tool_factory,name,item",
    [
        (todo_write, "todos", {"content": "write tests", "status": "pending"}),
        (update_plan, "plan", {"step": "write tests", "status": "pending"}),
    ],
    ids=["todo_write", "update_plan"],
)
async def test_plan_tools_run_as_approved(
    tool_factory: Any, name: str, item: dict[str, str]
) -> None:
    """The built-in tools that take `list[BaseModel]` run under approval."""
    from inspect_ai.approval import Approval, ApprovalPolicy, Approver, approver

    approved: list[ToolCall] = []

    @approver(name="test_plan_recorder")
    def recorder() -> Approver:
        async def approve(
            message: str, call: ToolCall, view: Any, history: Any
        ) -> Approval:
            approved.append(call)
            return Approval(decision="approve")

        return approve

    tool_def = ToolDef(tool_factory())
    messages, _ = await execute_tools(
        [
            ChatMessageAssistant(
                content=[], tool_calls=[make_call(tool_def.name, {name: [item]})]
            )
        ],
        [tool_def],
        approval=[ApprovalPolicy(recorder(), "*")],
    )

    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    assert [c.arguments for c in approved] == [{name: [item]}]


async def test_tool_with_varargs_and_kwargs():
    # control: **kwargs: Any still passes tool arguments straight through
    from inspect_ai.tool._tool_info import parse_tool_info

    @tool
    def varargs_tool():
        async def execute(x: int, y: str = "default", *args: Any, **kwargs: Any) -> str:
            """Tool with varargs and kwargs.

            Args:
                x (int): An integer.
                y (str): A string.
                *args (Any): Variable arguments.
                **kwargs (Any): Variable keyword arguments.
            """
            return f"{x}_{y}"

        return execute

    tool_fn = varargs_tool()
    info = parse_tool_info(tool_fn)
    assert "args" not in info.parameters.properties
    assert "kwargs" not in info.parameters.properties
    assert info.parameters.required == ["x"]
    assert "x" in info.parameters.properties
    assert "y" in info.parameters.properties

    tool_def = ToolDef(tool_fn)
    call = make_call("varargs_tool", {"x": 42})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    assert messages[-1].content == "42_default"


async def test_tool_with_varargs_only():
    @tool
    def varargs_only_tool():
        async def execute(x: int, *args: int) -> str:
            """Tool with varargs.

            Args:
                x (int): An integer.
                *args (int): Variable arguments.
            """
            return f"{x}_{args}"

        return execute

    call = make_call("varargs_only_tool", {"x": 42})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])],
        [ToolDef(varargs_only_tool())],
    )
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    assert messages[-1].content == "42_()"


async def _execute_with_schema(
    execute: Any,
    properties: list[str],
    arguments: dict[str, Any],
    types: dict[str, Any] | None = None,
) -> ChatMessageTool:
    # explicit schema: string properties except `x`, which is an integer
    # (unless overridden by `types`)
    types = types or {}
    tool_def = ToolDef(
        execute,
        name="schema_tool",
        description="Tool with an explicit schema.",
        parameters=ToolParams(
            properties={
                name: ToolParam(
                    type=types.get(name, "integer" if name == "x" else "string")
                )
                for name in properties
            },
            required=properties,
        ),
    )
    call = make_call("schema_tool", arguments)
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
    )
    assert isinstance(messages[-1], ChatMessageTool)
    assert messages[-1].error is None
    return messages[-1]


async def test_tool_explicit_schema_kwargs():
    async def execute(**kwargs: str) -> str:
        return repr(kwargs)

    message = await _execute_with_schema(execute, ["kwargs"], {"kwargs": "hello"})
    assert message.content == repr({"kwargs": "hello"})


async def test_tool_explicit_schema_named_kwargs():
    async def execute(**options: str) -> str:
        return repr(options)

    message = await _execute_with_schema(execute, ["options"], {"options": "hello"})
    assert message.content == repr({"options": "hello"})


async def test_tool_explicit_schema_kwargs_with_named_params():
    async def execute(x: int, *args: int, **options: str) -> str:
        return f"{x}_{args}_{options!r}"

    message = await _execute_with_schema(
        execute,
        ["x", "label", "mode"],
        {"x": 1, "label": "first", "mode": "fast"},
    )
    assert message.content == f"1_()_{ {'label': 'first', 'mode': 'fast'}!r}"


async def test_tool_explicit_schema_kwargs_docstring_float():
    # **options documented (not annotated) as float converts its values
    async def execute(**options) -> str:
        """Return the hexadecimal representation of a number.

        Args:
            options (float): Number to format.
        """
        return str(options["options"].hex())

    message = await _execute_with_schema(
        execute, ["options"], {"options": 2}, types={"options": "number"}
    )
    assert message.content == (2.0).hex()


async def test_tool_explicit_schema_kwargs_docstring_int():
    # **options documented (not annotated) as int converts its values
    async def execute(**options) -> str:
        """Increment a number.

        Args:
            options (int): Number to increment.
        """
        return str(options["options"] + 1)

    message = await _execute_with_schema(execute, ["options"], {"options": "2"})
    assert message.content == "3"


async def test_tool_explicit_schema_kwargs_untyped():
    # **options with no annotation or docstring type passes values through
    async def execute(**options) -> str:
        return repr(options)

    message = await _execute_with_schema(execute, ["options"], {"options": "hello"})
    assert message.content == repr({"options": "hello"})


async def test_tool_explicit_schema_kwargs_unresolved_docstring_type():
    # **options documented with a type that can't be resolved is an error
    # (rather than silently passing values through as Any)
    called = False

    async def execute(**options) -> str:
        """Accept values.

        Args:
            options (list[str]): Values.
        """
        nonlocal called
        called = True
        return repr(options)

    tool_def = ToolDef(
        execute,
        name="schema_tool",
        description="Tool with an explicit schema.",
        parameters=ToolParams(
            properties={
                "options": ToolParam(type="array", items=ToolParam(type="string"))
            },
            required=["options"],
        ),
    )
    call = make_call("schema_tool", {"options": ["a"]})
    with pytest.raises(
        ValueError, match="No type annotation available for parameter options"
    ):
        await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])], [tool_def]
        )
    assert not called


# --- Exception groups ----------------------------------------------------


_GROUP_REPEATS = 50
"""Order-sensitive group cases repeat with fresh exceptions: a group's leaves
were once ordered by a set (object addresses), so one order could pass by
chance."""


def _token_limit() -> LimitExceededError:
    return LimitExceededError("token", value=1001, limit=1000)


def _ordered(leaves: list[Exception], reverse: bool) -> list[Exception]:
    return leaves[::-1] if reverse else leaves


def _grouped_tool(leaves: Callable[[], list[Exception]] | Exception) -> Tool:
    """A tool raising a fresh group of `leaves()` (or one bare exception)."""

    async def execute() -> str:
        """Raise.

        Returns:
            Never returns.
        """
        if isinstance(leaves, Exception):
            raise leaves
        raise ExceptionGroup("tool errors", leaves())

    return ToolDef(
        execute, name="grouped", description="Raise.", parameters={}
    ).as_tool()


async def _execute_grouped(tool: Tool) -> tuple[ChatMessageTool, ToolEvent]:
    transcript = Transcript()
    init_transcript(transcript)
    call = ToolCall(id="call-1", function="grouped", arguments={})
    messages, _ = await execute_tools(
        [ChatMessageAssistant(content=[], tool_calls=[call])], [tool]
    )
    message = messages[-1]
    assert isinstance(message, ChatMessageTool)
    (event,) = [e for e in transcript.events if isinstance(e, ToolEvent)]
    return message, event


async def _execute_grouped_raising(tool: Tool) -> tuple[BaseException, ToolEvent]:
    transcript = Transcript()
    init_transcript(transcript)
    call = ToolCall(id="call-1", function="grouped", arguments={})
    with pytest.raises(BaseException) as excinfo:
        await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=[call])], [tool]
        )
    (event,) = [e for e in transcript.events if isinstance(e, ToolEvent)]
    return excinfo.value, event


@pytest.mark.parametrize("fatal_first", [False, True])
async def test_native_group_with_fatal_leaf_fails_the_sample(fatal_first: bool) -> None:
    def leaves() -> list[Exception]:
        return _ordered([ToolError("retry"), RuntimeError("fatal defect")], fatal_first)

    for _ in range(_GROUP_REPEATS):
        raised, event = await _execute_grouped_raising(_grouped_tool(leaves))
        assert isinstance(raised, RuntimeError)
        assert str(raised) == "fatal defect"
        assert event.failed is True


@pytest.mark.parametrize("limit_first", [False, True])
async def test_native_group_with_limit_leaf_is_reported_as_the_limit(
    limit_first: bool,
) -> None:
    """The group is reported as its limit, exactly as the bare limit would be."""
    bare_message, bare_event = await _execute_grouped(_grouped_tool(_token_limit()))
    assert bare_message.error is not None and bare_message.error.type == "limit"

    def leaves() -> list[Exception]:
        return _ordered([ToolError("retry"), _token_limit()], limit_first)

    for _ in range(_GROUP_REPEATS):
        message, event = await _execute_grouped(_grouped_tool(leaves))
        assert message.error == bare_message.error
        assert message.content == bare_message.content
        assert event.error == bare_event.error


async def test_native_group_of_expected_errors_replies_as_today() -> None:
    """Identical expected leaves (the only case today's choice was stable) are unchanged."""
    bare_message, bare_event = await _execute_grouped(_grouped_tool(ToolError("retry")))
    assert bare_message.error == ToolCallError("unknown", "retry")

    for _ in range(_GROUP_REPEATS):
        message, event = await _execute_grouped(
            _grouped_tool(lambda: [ToolError("retry"), ToolError("retry")])
        )
        assert message.error == bare_message.error
        assert message.content == bare_message.content
        assert event.error == bare_event.error
        assert event.failed is None


async def test_native_group_of_expected_errors_replies_with_the_first() -> None:
    for _ in range(_GROUP_REPEATS):
        message, _ = await _execute_grouped(
            _grouped_tool(lambda: [ToolError("first"), ToolError("second")])
        )
        assert message.error == ToolCallError("unknown", "first")


async def test_native_nested_group_with_fatal_leaf_fails_the_sample() -> None:
    def leaves() -> list[Exception]:
        return [
            ExceptionGroup("a", [ToolError("retry")]),
            ExceptionGroup("b", [_token_limit(), RuntimeError("fatal defect")]),
        ]

    for _ in range(_GROUP_REPEATS):
        raised, _ = await _execute_grouped_raising(_grouped_tool(leaves))
        assert isinstance(raised, RuntimeError)


@pytest.mark.parametrize("terminate_first", [False, True])
async def test_native_group_with_termination_terminates(terminate_first: bool) -> None:
    def leaves() -> list[Exception]:
        return _ordered(
            [ToolError("retry"), RuntimeError("defect"), TerminateSampleError("stop")],
            terminate_first,
        )

    for _ in range(_GROUP_REPEATS):
        raised, _ = await _execute_grouped_raising(_grouped_tool(leaves))
        assert isinstance(raised, TerminateSampleError)


def _parallel_raiser() -> Tool:
    """Raises once both of its parallel calls are running, so both fail together.

    The wait is shielded: the first call to fail cancels its sibling, which
    must still raise rather than be cancelled.
    """
    arrived: list[str] = []
    both = anyio.Event()

    async def execute(error: str) -> str:
        """Raise an unexpected exception or a termination.

        Args:
            error: "terminate" or "defect".

        Returns:
            Never returns.
        """
        arrived.append(error)
        if len(arrived) == 2:
            both.set()
        with anyio.CancelScope(shield=True):
            await both.wait()
        if error == "terminate":
            raise TerminateSampleError("stop")
        raise RuntimeError("defect")

    return ToolDef(
        execute,
        name="parallel_raiser",
        description="Raise.",
        parallel=True,
        parameters=ToolParams(
            properties={"error": ToolParam(type="string", description="Kind.")},
            required=["error"],
        ),
    ).as_tool()


@pytest.mark.parametrize("terminate_first", [False, True])
async def test_native_parallel_calls_keep_a_termination(terminate_first: bool) -> None:
    """Parallel calls failing together form a group; a termination still wins."""
    errors = ["terminate", "defect"] if terminate_first else ["defect", "terminate"]
    for _ in range(_GROUP_REPEATS):
        init_transcript(Transcript())
        tool_def = _parallel_raiser()
        calls = [
            ToolCall(id=f"call-{i}", function="parallel_raiser", arguments={"error": e})
            for i, e in enumerate(errors)
        ]
        with anyio.fail_after(10), pytest.raises(BaseException) as excinfo:
            await execute_tools(
                [ChatMessageAssistant(content=[], tool_calls=calls)], [tool_def]
            )
        assert isinstance(excinfo.value, TerminateSampleError)


# --- Limit ownership ---------------------------------------------------------


def _exceeded(
    type: Literal["message", "token", "cost"], limit: Limit
) -> LimitExceededError:
    """The error `limit` raises when exceeded (with no event or check)."""
    assert limit.limit is not None
    return LimitExceededError(
        type, value=limit.limit + 1, limit=limit.limit, source=limit
    )


def _inner_token_limit(limit: int = 10) -> Limit:
    """A token limit entered (and exited) by the caller, inside the tool call."""
    with token_limit(limit) as inner:
        pass
    return inner


async def test_native_group_with_a_foreign_limit_propagates_combined() -> None:
    """A group of the tool's own token limit and an enclosing cost limit leaves the tool.

    The call does not own the cost limit, so the error is not mapped: their
    combined error propagates, and its event records a failed call.
    """
    with cost_limit(1.0) as outer:
        raised, event = await _execute_grouped_raising(
            _grouped_tool(
                lambda: [
                    _exceeded("token", _inner_token_limit()),
                    _exceeded("cost", outer),
                ]
            )
        )
    assert isinstance(raised, LimitExceededError)
    assert [error.source for error in raised.limits][0] is outer
    assert [error.type for error in raised.limits] == ["cost", "token"]
    assert event.failed is True and event.error is None


async def test_native_group_with_a_message_limit_and_a_foreign_limit_propagates() -> (
    None
):
    """A message limit does not let a tool keep a foreign budget's error."""
    with message_limit(10) as messages, cost_limit(1.0) as outer:
        raised, _ = await _execute_grouped_raising(
            _grouped_tool(
                lambda: [_exceeded("message", messages), _exceeded("cost", outer)]
            )
        )
    assert isinstance(raised, LimitExceededError)
    assert [error.source for error in raised.limits] == [messages, outer]


async def test_native_group_owned_by_the_call_is_the_limit_tool_error() -> None:
    """Message limits and limits entered in the call are its own.

    The reply names the combined error's primary limit, the earliest entered.
    """
    with message_limit(10) as messages:
        message, event = await _execute_grouped(
            _grouped_tool(
                lambda: [
                    _exceeded("token", _inner_token_limit()),
                    _exceeded("message", messages),
                ]
            )
        )
        assert message.error == ToolCallError(
            "limit", "The tool exceeded its message limit of 10."
        )
        assert event.failed is None

        only_message, _ = await _execute_grouped(
            _grouped_tool(lambda: [_exceeded("message", messages), ToolError("retry")])
        )
        assert only_message.error == message.error

    def nested() -> list[Exception]:
        with token_limit(100) as outer:
            inner = _inner_token_limit(10)
        return [_exceeded("token", inner), _exceeded("token", outer)]

    message, _ = await _execute_grouped(_grouped_tool(nested))
    assert message.error == ToolCallError(
        "limit", "The tool exceeded its token limit of 100."
    )


async def test_native_time_limit_entered_in_the_call_is_the_limit_tool_error() -> None:
    async def execute() -> str:
        """Run out of time.

        Returns:
            Never returns.
        """
        with time_limit(0.01):
            await anyio.sleep(10)
        return "done"

    tool = ToolDef(execute, name="grouped", description="Wait.", parameters={})
    message, _ = await _execute_grouped(tool.as_tool())
    assert message.error is not None and message.error.type == "limit"
    assert message.error.message.startswith("The tool exceeded its time limit")


def _parallel_limit_tool(
    execute: Callable[[str], Coroutine[Any, Any, str]],
) -> Tool:
    return ToolDef(
        execute,
        name="parallel_limits",
        description="Raise.",
        parallel=True,
        parameters=ToolParams(
            properties={"role": ToolParam(type="string", description="Role.")},
            required=["role"],
        ),
    ).as_tool()


async def _execute_parallel(
    tool: Tool, roles: list[str]
) -> tuple[BaseException, list[ToolEvent]]:
    transcript = Transcript()
    init_transcript(transcript)
    calls = [
        ToolCall(id=f"call-{i}", function="parallel_limits", arguments={"role": role})
        for i, role in enumerate(roles)
    ]
    with anyio.fail_after(10), pytest.raises(BaseException) as excinfo:
        await execute_tools(
            [ChatMessageAssistant(content=[], tool_calls=calls)], [tool]
        )
    events = [e for e in transcript.events if isinstance(e, ToolEvent)]
    return excinfo.value, events


async def test_native_foreign_limit_cancels_a_waiting_sibling() -> None:
    """A foreign limit leaves `execute_tools()` once a waiting parallel sibling has cleaned up."""
    waiting = anyio.Event()
    cleaned_up: list[str] = []

    with cost_limit(1.0) as outer:

        async def execute(role: str) -> str:
            """Wait, or raise the enclosing cost limit.

            Args:
                role: "wait" or "raise".

            Returns:
                Never returns.
            """
            if role == "wait":
                try:
                    waiting.set()
                    await anyio.sleep(30)
                finally:
                    with anyio.CancelScope(shield=True):
                        await anyio.sleep(0)
                    cleaned_up.append(role)
            await waiting.wait()
            raise _exceeded("cost", outer)

        raised, events = await _execute_parallel(
            _parallel_limit_tool(execute), ["wait", "raise"]
        )

    assert isinstance(raised, LimitExceededError)
    assert [error.source for error in raised.limits] == [outer]
    assert cleaned_up == ["wait"]
    waited, raising = sorted(events, key=lambda event: event.id)
    assert not waited.pending and waited.failed is True
    assert waited.error is not None and waited.error.type == "cancelled"
    assert not raising.pending and raising.failed is True and raising.error is None


async def test_native_parallel_foreign_limits_combine() -> None:
    """Foreign limits raised by two parallel calls leave as one combined error."""
    arrived: list[str] = []
    both = anyio.Event()

    with token_limit(100) as tokens, cost_limit(1.0) as cost:

        async def execute(role: str) -> str:
            """Raise the enclosing token or cost limit once both calls run.

            Args:
                role: "token" or "cost".

            Returns:
                Never returns.
            """
            arrived.append(role)
            if len(arrived) == 2:
                both.set()
            # shielded: the first call to raise cancels its sibling, which
            # must still raise rather than be cancelled
            with anyio.CancelScope(shield=True):
                await both.wait()
            raise (
                _exceeded("cost", cost)
                if role == "cost"
                else _exceeded("token", tokens)
            )

        raised, _ = await _execute_parallel(
            _parallel_limit_tool(execute), ["cost", "token"]
        )

    assert isinstance(raised, LimitExceededError)
    assert [error.source for error in raised.limits] == [tokens, cost]
