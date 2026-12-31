"""Tests for message and response translation in the Gemini bridge.

functionResponse in a model turn: localharness (Google Antigravity SDK) returns tool RESULTS as a `functionResponse`
part inside a `role="model"` turn (cloudcode dialect), not the public-Gemini
`role="user"`/function turn. Before the fix, `_extract_model_parts` had no
functionResponse branch, so the result was silently dropped -> an empty assistant turn
-> the request Inspect then sent to Gemini ended on a model turn and Gemini rejected it
with 400 "Requests ending with a model turn are not supported", stalling the agent
after a single tool call.

The fixture is the inbound `contents` captured from a live gemini-3.6-flash
Antigravity SDK run (roles: user, model[functionCall call_mcp_tool],
model[functionResponse]), trimmed for the repo: the system prompt is replaced with a
short stub and the thought-signature blobs are shortened (the tests rely only on the
turn structure and tool name, and the think-body/thoughtSignature strings still match).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from unittest.mock import MagicMock, patch

import pytest
from google.genai import types
from test_helpers.message_ids import edited_id, handed_calls, recording_placements

from inspect_ai._sentinel._config import resolve_sentinel_root, resolve_sentinel_spec
from inspect_ai._sentinel._context import init_sentinel
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentData,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
)
from inspect_ai.agent._bridge._errors import BridgePolicyError
from inspect_ai.agent._bridge.google_api_impl import (
    _gemini_cli_merged,
    gemini_response_from_output,
    messages_from_google_contents,
)
from inspect_ai.agent._bridge.types import AgentBridge, _Received
from inspect_ai.event import ToolEvent
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._google_parts import (
    is_gemini_thought,
    without_gemini_only_content,
    without_reasoning,
)
from inspect_ai.model._message_ids import content_hash
from inspect_ai.model._model import Model
from inspect_ai.model._model_output import Logprob, Logprobs, ModelOutput, TopLogprob
from inspect_ai.model._openrouter_reasoning import (
    openrouter_reasoning_details_to_reasoning,
    reasoning_to_openrouter_reasoning_details,
)
from inspect_ai.model._providers.anthropic import message_param
from inspect_ai.model._providers.google import completion_choice_from_candidate
from inspect_ai.model._providers.google import content as google_content
from inspect_ai.tool import ToolCall
from inspect_ai.tool._tool_info import ToolInfo

if TYPE_CHECKING:
    from inspect_sentinel import (
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Protocol,
        protocol,
    )
else:
    from test_helpers.fake_sentinel import (
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Protocol,
        protocol,
    )

_FIXTURE = json.loads(
    (
        Path(__file__).parent
        / "fixtures"
        / "live_localharness_functionresponse_model_turn.json"
    ).read_text(encoding="utf-8")
)
_CONTENTS: list[dict[str, object]] = _FIXTURE["contents"]
_SYSTEM_INSTRUCTION = _FIXTURE["system_instruction"]


def test_functionresponse_in_model_turn_is_reroled_to_tool_message() -> None:
    messages = messages_from_google_contents(_CONTENTS, _SYSTEM_INSTRUCTION)

    # The functionResponse-bearing model turn must land as a tool message (which maps
    # back to a Gemini user/functionResponse turn), NOT get dropped into an empty
    # assistant turn.
    assert isinstance(messages[-1], ChatMessageTool), (
        f"expected trailing tool message, got {type(messages[-1]).__name__}"
    )
    tool_msg = messages[-1]
    assert tool_msg.function == "call_mcp_tool"
    assert tool_msg.content, "tool message must carry the real captured result"

    # It must link to the preceding assistant tool-call turn by id.
    assistant_calls = {
        tc.id: tc.function
        for m in messages
        if isinstance(m, ChatMessageAssistant)
        for tc in (m.tool_calls or [])
    }
    assert "call_mcp_tool" in assistant_calls.values()
    assert tool_msg.tool_call_id in assistant_calls


def test_converted_conversation_does_not_end_on_a_model_turn() -> None:
    # The exact regression: an empty/bare assistant (model) turn as the final message
    # is what Gemini 400s on. After the fix the conversation ends on the tool result.
    messages = messages_from_google_contents(_CONTENTS, _SYSTEM_INSTRUCTION)
    last = messages[-1]
    assert not (isinstance(last, ChatMessageAssistant) and not last.tool_calls), (
        "conversation ends on an empty model turn (the Gemini-400 bug)"
    )


@pytest.mark.parametrize("role", ["user", "model"])
def test_google_bridge_rejects_file_data_parts(role: str) -> None:
    contents = [
        {
            "role": role,
            "parts": [
                {
                    "fileData": {
                        "mimeType": "application/pdf",
                        "fileUri": "https://example.com/report.pdf",
                    }
                }
            ],
        }
    ]

    with pytest.raises(BridgePolicyError, match="send the bytes as inlineData"):
        messages_from_google_contents(contents, None)


def test_google_response_preserves_token_logprobs() -> None:
    output = ModelOutput.from_content("mockllm/model", "Hello 世界")
    output.choices[0].logprobs = Logprobs(
        content=[
            Logprob(
                token="Hello",
                logprob=-0.3,
                top_logprobs=[
                    TopLogprob(token="Hi", logprob=-0.1),
                    TopLogprob(token="Hello", logprob=-0.3),
                ],
            ),
            Logprob(token=" 世界", logprob=-0.9, top_logprobs=[]),
            Logprob(token="", logprob=0.0),
        ]
    )

    candidate = gemini_response_from_output(output, "model")["candidates"][0]

    assert candidate["logprobsResult"] == {
        "chosenCandidates": [
            {"token": "Hello", "logProbability": -0.3},
            {"token": " 世界", "logProbability": -0.9},
            {"token": "", "logProbability": 0.0},
        ],
        "topCandidates": [
            {
                "candidates": [
                    {"token": "Hi", "logProbability": -0.1},
                    {"token": "Hello", "logProbability": -0.3},
                ]
            },
            {"candidates": []},
            {"candidates": []},
        ],
    }
    assert candidate["avgLogprobs"] == pytest.approx(-0.4)


@pytest.mark.parametrize("logprobs", [None, Logprobs(content=[])])
def test_google_response_without_logprobs_is_unchanged(
    logprobs: Logprobs | None,
) -> None:
    output = ModelOutput.from_content("mockllm/model", "Hello")
    expected = gemini_response_from_output(output, "model")
    output.choices[0].logprobs = logprobs

    response = gemini_response_from_output(output, "model")

    assert response == expected
    assert "logprobsResult" not in response["candidates"][0]
    assert "avgLogprobs" not in response["candidates"][0]


def test_google_bridge_preserves_reasoning_without_function_call() -> None:
    reasoning = ContentReasoning(
        reasoning="encrypted reasoning",
        summary="Reasoning summary",
        signature="provider-signature",
        redacted=True,
    )
    output = ModelOutput.from_content("mockllm/model", "done")
    output.message.content = [reasoning, ContentText(text="done")]

    candidate = gemini_response_from_output(output, "model")["candidates"][0]
    messages = messages_from_google_contents([candidate["content"]], None)

    assert isinstance(messages[-1], ChatMessageAssistant)
    assert messages[-1].content == [reasoning, ContentText(text="done")]


def test_google_response_carries_each_calls_id() -> None:
    output = ModelOutput.for_tool_call("mockllm/model", "read_file", {"path": "a"})
    [call] = output.message.tool_calls or []
    unnamed = ModelOutput.for_tool_call("mockllm/model", "read_file", {"path": "b"})
    for unnamed_call in unnamed.message.tool_calls or []:
        unnamed_call.id = ""

    def function_call(output: ModelOutput) -> object:
        parts = gemini_response_from_output(output, "model")["candidates"][0][
            "content"
        ]["parts"]
        [part] = [part for part in parts if "functionCall" in part]
        return part["functionCall"]

    assert function_call(output) == {
        "id": call.id,
        "name": "read_file",
        "args": {"path": "a"},
    }
    assert function_call(unnamed) == {"name": "read_file", "args": {"path": "b"}}


def echoed_contents(echoed: str) -> list[dict[str, object]]:
    return [
        {"role": "user", "parts": [{"text": "Read a."}]},
        {
            "role": "model",
            "parts": [
                {
                    "functionCall": {
                        "id": echoed,
                        "name": "read_file",
                        "args": {"path": "a"},
                    }
                }
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "id": echoed,
                        "name": "read_file",
                        "response": {"out": "x"},
                    }
                }
            ],
        },
    ]


def deterministic_id(name: str, args: dict[str, object], position: int) -> str:
    # the id main derives for a call carrying no id the bridge reads
    args_str = json.dumps(args, sort_keys=True) if args else ""
    digest = hashlib.md5(f"{name}:{args_str}:{position}".encode()).hexdigest()[:8]
    return f"call_{name}_{digest}"


def test_google_ids_the_scaffold_echoes_are_ignored_without_call_ids() -> None:
    messages = messages_from_google_contents(
        echoed_contents("read_file__read_file_1712_0"), None
    )

    assistant = next(m for m in messages if isinstance(m, ChatMessageAssistant))
    tool = next(m for m in messages if isinstance(m, ChatMessageTool))
    expected = deterministic_id("read_file", {"path": "a"}, 0)
    assert [call.id for call in assistant.tool_calls or []] == [expected]
    assert tool.tool_call_id == expected


@pytest.mark.parametrize("prefixed", [False, True])
def test_google_ids_the_scaffold_echoes_are_kept(prefixed: bool) -> None:
    # gemini-cli prefixes the id it is handed with `<function>__`
    echoed = "read_file__tok_1" if prefixed else "tok_1"
    contents = echoed_contents(echoed)

    messages = messages_from_google_contents(
        contents, None, handed={"tok_1": frozenset({"read_file"})}.get
    )

    assistant = next(m for m in messages if isinstance(m, ChatMessageAssistant))
    tool = next(m for m in messages if isinstance(m, ChatMessageTool))
    assert [call.id for call in assistant.tool_calls or []] == ["tok_1"]
    assert tool.tool_call_id == "tok_1"


@pytest.mark.parametrize(
    "handed,name,part_id,expected",
    [
        # a prefix of the part's name, as it is or stripped, is the id's
        ({"tok": " read_file"}, " read_file", " read_file__tok", "tok"),
        ({"tok": " read_file"}, " read_file", "read_file__tok", "tok"),
        ({"tok": "read_file "}, "read_file ", "read_file __tok", "tok"),
        ({"tok": ""}, "", "__tok", "tok"),
        ({"tok": ""}, "", "generic_tool__tok", "tok"),
        # the stripped name is one the call can come back under
        ({"tok": " read_file"}, "read_file", "read_file__tok", "tok"),
        # a handed id is taken as it is
        (
            {"tok": " read_file", " read_file__tok": " read_file"},
            " read_file",
            " read_file__tok",
            " read_file__tok",
        ),
        # not a prefix of the part's name in either form
        ({"tok": " read_file"}, "read_file", " read_file__tok", " read_file__tok"),
        # the id was handed over to another function: the part's name is no
        # name of its call, so the bridge reserved no such echo of it
        ({"tok": "status"}, " read_file", " read_file__tok", " read_file__tok"),
        ({"tok": "read_file"}, " read_file", " read_file__tok", " read_file__tok"),
        ({"tok": "read_file"}, " read_file", "read_file__tok", "read_file__tok"),
    ],
)
def test_a_google_id_prefixed_with_either_form_of_its_calls_name_is_read_as_the_id(
    handed: dict[str, str], name: str, part_id: str, expected: str
) -> None:
    """Gemini CLI's `name__id` is read as `id` under the name as sent or stripped, only for a call handed over to a function of the part's name."""
    from inspect_ai.agent._bridge._sentinel import wire_names
    from inspect_ai.agent._bridge.google_api_impl import _function_part_id

    names = {call_id: wire_names(function) for call_id, function in handed.items()}

    assert _function_part_id({"id": part_id}, name, names.get) == expected


def test_a_google_id_is_read_as_a_handed_one_only_where_the_bridge_reserved_it() -> (
    None
):
    """The ids the Google dialect reads as a handed id are echoes the bridge keeps from other calls.

    Each is one `_echoes` gives for the handed call, so `_Handouts.reused`
    leaves no other call under it. And each echo of the call's id under one of
    its names, prefixed with that name as it is or stripped, is read as the id.
    """
    from itertools import product

    from inspect_ai.agent._bridge._sentinel import _echoes, wire_names
    from inspect_ai.agent._bridge.google_api_impl import _function_part_id

    functions = ["", " ", "a", " a", "a ", "generic_tool", "computer", "a__b", " a__b"]
    names = sorted({name for function in functions for name in wire_names(function)})
    for function, call_id in product(functions, ["r", "a__r", "__r", " r"]):
        handed = {call_id: wire_names(function)}
        echoes = _echoes(ToolCall(id=call_id, function=function, arguments={}))
        for name, prefix in product(names, names):
            part_id = f"{prefix}__{call_id}"
            read = _function_part_id({"id": part_id}, name, handed.get)
            sent = name in handed[call_id] and prefix in (
                name,
                name.strip() or "generic_tool",
            )
            assert read == (call_id if sent else part_id), (function, name, part_id)
            assert not sent or part_id in echoes, (function, name, part_id)


def test_google_calls_without_ids_keep_their_deterministic_ids() -> None:
    contents: list[dict[str, object]] = [
        {"role": "user", "parts": [{"text": "Read a."}]},
        {
            "role": "model",
            "parts": [{"functionCall": {"name": "read_file", "args": {"path": "a"}}}],
        },
        {
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "read_file", "response": {"out": "x"}}}
            ],
        },
    ]

    first = messages_from_google_contents(contents, None, handed=lambda _: None)
    second = messages_from_google_contents(contents, None, handed=lambda _: None)

    [call] = (
        next(m for m in first if isinstance(m, ChatMessageAssistant)).tool_calls or []
    )
    tool = next(m for m in first if isinstance(m, ChatMessageTool))
    assert call.id.startswith("call_read_file_")
    assert tool.tool_call_id == call.id
    assert [m.model_dump(exclude={"id"}) for m in first] == [
        m.model_dump(exclude={"id"}) for m in second
    ]


def _read_contents(
    call_ids: list[str], result_ids: Sequence[str | None]
) -> list[dict[str, object]]:
    """`read_file` calls under `call_ids`, then results carrying `result_ids`."""

    def with_id(part: dict[str, object], part_id: str | None) -> dict[str, object]:
        return part if part_id is None else {**part, "id": part_id}

    return [
        {"role": "user", "parts": [{"text": "Read files."}]},
        {
            "role": "model",
            "parts": [
                {
                    "functionCall": with_id(
                        {"name": "read_file", "args": {"path": str(i)}}, call_id
                    )
                }
                for i, call_id in enumerate(call_ids)
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": with_id(
                        {"name": "read_file", "response": {"output": str(i)}},
                        result_id,
                    )
                }
                for i, result_id in enumerate(result_ids)
            ],
        },
    ]


def _result_ids(messages: list[ChatMessage]) -> list[str | None]:
    return [m.tool_call_id for m in messages if isinstance(m, ChatMessageTool)]


@pytest.mark.parametrize(
    "result_ids,expected",
    [
        # an explicit id takes its id's earliest remaining call
        (["a", None, None], ["a", "a", "b"]),
        # an id-less result takes the earliest remaining call
        ([None, "a", None], ["a", "a", "b"]),
        (["b", None, None], ["b", "a", "a"]),
        # nothing is left to answer: a fresh id (None here)
        ([None, "b", None, None], ["a", "b", "a", None]),
        # an explicit id beyond its calls is kept, taking no other call
        (["a", "a", "a", None], ["a", "a", "a", "b"]),
    ],
)
def test_google_results_pair_by_explicit_id_then_in_call_order(
    result_ids: list[str | None], expected: list[str | None]
) -> None:
    messages = messages_from_google_contents(
        _read_contents(["a", "a", "b"], result_ids),
        None,
        handed=lambda _: frozenset({"read_file"}),
    )

    paired = _result_ids(messages)
    assert len(paired) == len(expected)
    for call_id, want in zip(paired, expected):
        if want is None:
            assert call_id is not None and call_id.startswith("call_read_file_")
        else:
            assert call_id == want


@pytest.mark.parametrize("reverse", [False, True])
def test_explicit_google_result_ids_pair_with_linear_queue_work(reverse: bool) -> None:
    """Pairing results that carry their calls' ids is linear in the batch.

    Counts every comparison of a pending call id, including those made in C by
    the queue's containers, which a line tracer does not see.
    """
    from inspect_ai.agent._bridge import google_api_impl

    comparisons = 0

    class CountedId(str):
        def __eq__(self, other: object) -> bool:
            nonlocal comparisons
            comparisons += 1
            return super().__eq__(other)

        __hash__ = str.__hash__

    class CountedQueue(google_api_impl._CallQueue):
        def append(self, call_id: str) -> None:
            super().append(CountedId(call_id))

    def work(n: int) -> int:
        nonlocal comparisons
        ids = [f"call_{i}" for i in range(n)]
        contents = _read_contents(ids, ids[::-1] if reverse else ids)
        comparisons = 0
        with patch.object(google_api_impl, "_CallQueue", CountedQueue):
            messages = messages_from_google_contents(
                contents, None, handed=lambda _: frozenset({"read_file"})
            )
        assert _result_ids(messages) == (ids[::-1] if reverse else ids)
        return comparisons

    small, large = work(16), work(128)
    assert small > 0
    # linear is 8x; scanning the queue for each result is 64x
    assert large <= 12 * small, (small, large)


_READ_FILE_TOOLS: list[dict[str, object]] = [
    {
        "functionDeclarations": [
            {
                "name": "read_file",
                "description": "Read",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            }
        ]
    }
]


class _GoogleBridge(NamedTuple):
    bridge: AgentBridge

    inputs: list[list[ChatMessage]]
    """The input of each generation."""


def _google_bridge(*outputs: ModelOutput) -> _GoogleBridge:
    """A bridge without a sentinel whose model gives `outputs` in turn."""
    from inspect_ai.agent import AgentState
    from inspect_ai.model import get_model

    inputs: list[list[ChatMessage]] = []

    def respond(input: list[ChatMessage], *_: object) -> ModelOutput:
        inputs.append(list(input))
        return outputs[len(inputs) - 1]

    model = get_model("mockllm/model", custom_outputs=respond, memoize=False)
    bridge = AgentBridge(AgentState(messages=[]), model_aliases={"inspect": model})
    return _GoogleBridge(bridge, inputs)


async def _google_reply(
    bridge: AgentBridge, contents: list[dict[str, Any]]
) -> dict[str, Any]:
    """The content of the bridge's Gemini response to `contents`."""
    from inspect_ai.agent._bridge.google_api import inspect_google_api_request

    response = await inspect_google_api_request(
        {"model": "inspect", "contents": contents, "tools": _READ_FILE_TOOLS},
        None,
        None,
        bridge,
    )
    content: dict[str, Any] = response["candidates"][0]["content"]
    return content


def _identical_reads(*call_ids: str) -> ModelOutput:
    """A response of identical `read_file` calls under `call_ids`."""
    return ModelOutput.from_message(
        ChatMessageAssistant(
            content="",
            tool_calls=[
                ToolCall(id=call_id, function="read_file", arguments={"path": "a"})
                for call_id in call_ids
            ],
        )
    )


def _handed_ids(content: dict[str, Any]) -> list[str]:
    return [
        part["functionCall"]["id"]
        for part in content["parts"]
        if "functionCall" in part
    ]


def _answers(messages: list[ChatMessage]) -> dict[str, str]:
    """Each result's call id, and its content."""
    return {
        m.tool_call_id or "": m.text for m in messages if isinstance(m, ChatMessageTool)
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_ids",
    [("call_1", "call_2"), ("", ""), ("null", "null")],
    ids=["distinct", "missing", "duplicate"],
)
@pytest.mark.parametrize("prefixed", [True, False], ids=["gemini_cli", "unprefixed"])
async def test_identical_google_calls_keep_their_own_ids_and_results_without_a_sentinel(
    model_ids: tuple[str, str], prefixed: bool
) -> None:
    """Two identical calls in a response are handed over and read back under their own ids.

    The scaffold sends each call and its result back under the call's id,
    prefixed with its function as Gemini CLI does or not, with the results
    in reverse order. Each result answers its own call. A call the model
    gave no id gets a fresh one, as do calls under one id (Mistral's
    `"null"`), which Gemini CLI would otherwise run as one call.
    """
    google = _google_bridge(
        _identical_reads(*model_ids), ModelOutput.from_content("mockllm/model", "done")
    )
    contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": "Read a."}]}]

    reply = await _google_reply(google.bridge, contents)

    handed = _handed_ids(reply)
    assert len(set(handed)) == 2 and all(handed)
    if len(set(model_ids)) == 2:
        assert handed == list(model_ids)
    else:
        assert not set(handed) & set(model_ids)

    def echoed(call_id: str) -> str:
        return f"read_file__{call_id}" if prefixed else call_id

    contents += [
        {
            "role": "model",
            "parts": [
                {"functionCall": {**part["functionCall"], "id": echoed(call_id)}}
                for part, call_id in zip(
                    [part for part in reply["parts"] if "functionCall" in part],
                    handed,
                    strict=True,
                )
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "id": echoed(call_id),
                        "name": "read_file",
                        "response": {"out": f"result of {call_id}"},
                    }
                }
                for call_id in reversed(handed)
            ],
        },
    ]
    await _google_reply(google.bridge, contents)

    [assistant] = [m for m in google.inputs[1] if isinstance(m, ChatMessageAssistant)]
    assert [call.id for call in assistant.tool_calls or []] == handed
    answers = _answers(google.inputs[1])
    assert answers.keys() == set(handed)
    for call_id, text in answers.items():
        assert f"result of {call_id}" in text


@pytest.mark.anyio
async def test_google_calls_sent_back_without_ids_fall_back_to_derived_ids() -> None:
    """A scaffold that drops the call ids gets main's derived ids, paired in call order."""
    google = _google_bridge(
        _identical_reads("call_1", "call_2"),
        ModelOutput.from_content("mockllm/model", "done"),
    )
    contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": "Read a."}]}]
    await _google_reply(google.bridge, contents)

    contents += [
        {
            "role": "model",
            "parts": [
                {"functionCall": {"name": "read_file", "args": {"path": "a"}}}
                for _ in range(2)
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "read_file",
                        "response": {"out": f"result {i}"},
                    }
                }
                for i in range(2)
            ],
        },
    ]
    await _google_reply(google.bridge, contents)

    derived = [deterministic_id("read_file", {"path": "a"}, i) for i in range(2)]
    [assistant] = [m for m in google.inputs[1] if isinstance(m, ChatMessageAssistant)]
    assert [call.id for call in assistant.tool_calls or []] == derived
    answers = _answers(google.inputs[1])
    assert list(answers) == derived
    assert "result 0" in answers[derived[0]]
    assert "result 1" in answers[derived[1]]


def _assistant_from_parts(parts: list[dict[str, object]]) -> ChatMessageAssistant:
    messages = messages_from_google_contents(
        [
            {"role": "user", "parts": [{"text": "Read a."}]},
            {"role": "model", "parts": parts},
        ],
        None,
    )
    assert isinstance(messages[-1], ChatMessageAssistant)
    return messages[-1]


def _reasoning(message: ChatMessageAssistant) -> ContentReasoning:
    assert isinstance(message.content, list)
    reasoning = [c for c in message.content if isinstance(c, ContentReasoning)]
    assert len(reasoning) == 1
    return reasoning[0]


@pytest.mark.parametrize(
    "signature",
    [
        base64.b64encode(b"\xfb\xff\xfe\xfa").decode(),
        "not a signature",
        "pas de clé",
    ],
)
def test_google_bridge_keeps_readable_reasoning_beside_signature(
    signature: str,
) -> None:
    message = _assistant_from_parts(
        [
            {"text": "<think>I should read the file.</think>"},
            {
                "functionCall": {"name": "read_file", "args": {"path": "a"}},
                "thoughtSignature": signature,
            },
        ]
    )

    assert message.tool_calls and message.tool_calls[0].function == "read_file"
    reasoning = _reasoning(message)
    assert reasoning.reasoning == signature
    assert reasoning.redacted


@pytest.mark.parametrize("keep_signature_field", [True, False])
def test_google_bridge_round_trips_openai_reasoning_token(
    keep_signature_field: bool,
) -> None:
    token = base64.urlsafe_b64encode(b"\x80\x00\xfb\xef\xbe\xff\xff\xff" * 3).decode()
    assert "-" in token and "_" in token
    output = ModelOutput.for_tool_call("mockllm/model", "read_file", {"path": "a"})
    output.message.content = [
        ContentReasoning(reasoning=token, signature="rs_1", redacted=True)
    ]

    content = gemini_response_from_output(output, "model")["candidates"][0]["content"]
    if not keep_signature_field:
        for part in content["parts"]:
            part.pop("thoughtSignature", None)
    message = _assistant_from_parts(content["parts"])

    reasoning = _reasoning(message)
    assert reasoning.reasoning == token
    assert reasoning.signature == "rs_1"
    assert reasoning.redacted


def test_google_bridge_keeps_openrouter_reasoning_after_sdk_serialization() -> None:
    original = openrouter_reasoning_details_to_reasoning(
        [
            {
                "type": "reasoning.text",
                "text": "read file",
                "format": "google-gemini-v1",
            },
            {
                "type": "reasoning.encrypted",
                "data": "+//++g==",
                "format": "google-gemini-v1",
            },
        ]
    )
    assert isinstance(original, ContentReasoning) and original.signature
    output = ModelOutput.for_tool_call("mockllm/model", "read_file", {"path": "a"})
    output.message.content = [original]

    content = gemini_response_from_output(output, "model")["candidates"][0]["content"]
    sdk_parts = types.Content(role="model", parts=content["parts"]).model_dump(
        mode="json", exclude_none=True
    )["parts"]
    assert any(p.get("thought_signature") == "-__--g==" for p in sdk_parts)
    reasoning = _reasoning(_assistant_from_parts(sdk_parts))

    assert reasoning.reasoning == original.reasoning
    assert reasoning.signature == original.signature
    assert reasoning.summary == original.summary
    assert reasoning.redacted == original.redacted
    assert reasoning_to_openrouter_reasoning_details(
        reasoning
    ) == reasoning_to_openrouter_reasoning_details(original)


def _openrouter_gemini_signature() -> str:
    gemini_sig = base64.b64encode(b"opaque gemini thought signature").decode()
    routing = base64.urlsafe_b64encode(
        b'{"endpoint_slug":"google/gemini-2.5-pro|google-vertex/global"}'
    ).decode()
    return f"{gemini_sig}.{routing}"


@pytest.mark.parametrize(
    "echo_mode",
    ["wire", "sdk", "calls_first", "without_thought_signature", "without_think_tag"],
)
def test_google_bridge_encodes_and_round_trips_openrouter_dotted_signature(
    echo_mode: str,
) -> None:
    openrouter_sig = _openrouter_gemini_signature()
    original = openrouter_reasoning_details_to_reasoning(
        [
            {
                "type": "reasoning.text",
                "text": "Look at out.png",
                "format": "google-gemini-v1",
            },
            {
                "type": "reasoning.encrypted",
                "data": openrouter_sig,
                "format": "google-gemini-v1",
            },
        ]
    )
    output = ModelOutput.for_tool_call(
        "mockllm/model", "read_file", {"path": "out.png"}
    )
    output.message.content = [original, ContentText(text="")]

    response = gemini_response_from_output(output, "model")
    fc_part = next(
        p for p in response["candidates"][0]["content"]["parts"] if "functionCall" in p
    )
    wire_sig = fc_part["thoughtSignature"]
    # Wire thoughtSignature must be canonical standard padded base64 (accepted by Go StdEncoding and google-genai).
    decoded_wire = base64.b64decode(wire_sig, validate=True)
    assert base64.b64encode(decoded_wire).decode("ascii") == wire_sig

    parsed_response = types.GenerateContentResponse.model_validate(response)
    assert parsed_response.candidates and parsed_response.candidates[0].content

    wire_parts = response["candidates"][0]["content"]["parts"]
    if echo_mode == "wire":
        echoed_parts = wire_parts
    elif echo_mode == "calls_first":
        echoed_parts = wire_parts[::-1]
    elif echo_mode == "sdk":
        echoed_parts = parsed_response.candidates[0].content.model_dump(
            mode="json", exclude_none=True
        )["parts"]
    elif echo_mode == "without_thought_signature":
        echoed_parts = [
            {k: v for k, v in p.items() if k != "thoughtSignature"} for p in wire_parts
        ]
    else:
        sdk_parts = parsed_response.candidates[0].content.model_dump(
            mode="json", exclude_none=True
        )["parts"]
        echoed_parts = [p for p in sdk_parts if "function_call" in p]

    reasoning = _reasoning(_assistant_from_parts(echoed_parts))
    assert reasoning.reasoning == openrouter_sig
    assert reasoning.redacted is True
    if echo_mode != "without_think_tag":
        assert reasoning.signature == original.signature
        assert reasoning.summary == original.summary
        assert reasoning_to_openrouter_reasoning_details(
            reasoning
        ) == reasoning_to_openrouter_reasoning_details(original)


def test_google_bridge_encoded_signature_prefix_collision_and_mismatch() -> None:
    from inspect_ai.agent._bridge.google_api_impl import (
        _ENCODED_THOUGHT_SIGNATURE_PREFIX,
        _encode_thought_signature,
    )
    from inspect_ai.event._model import ModelEvent
    from inspect_ai.model._generate_config import GenerateConfig

    # A canonical base64 signature whose decoded bytes happen to start with the
    # internal marker prefix must still round-trip back to itself unchanged,
    # both when thoughtSignature is echoed and when gemini-cli strips it.
    colliding_sig = base64.b64encode(
        _ENCODED_THOUGHT_SIGNATURE_PREFIX + b"raw-provider-bytes"
    ).decode("ascii")
    output = ModelOutput.for_tool_call("mockllm/model", "read_file", {"path": "a"})
    output.message.content = [ContentReasoning(reasoning=colliding_sig, redacted=True)]
    parts = gemini_response_from_output(output, "model")["candidates"][0]["content"][
        "parts"
    ]
    assert _reasoning(_assistant_from_parts(parts)).reasoning == colliding_sig
    stripped_parts = [
        {k: v for k, v in p.items() if k != "thoughtSignature"} for p in parts
    ]
    assert _reasoning(_assistant_from_parts(stripped_parts)).reasoning == colliding_sig

    # An encoded signature that disagrees with an embedded <think> capsule does not
    # adopt the mismatched capsule.
    other_sig = _openrouter_gemini_signature()
    mismatched = _assistant_from_parts(
        [
            {"text": "<think>unrelated readable thought</think>"},
            {
                "functionCall": {"name": "read_file", "args": {"path": "a"}},
                "thoughtSignature": _encode_thought_signature(other_sig),
            },
        ]
    )
    reasoning = _reasoning(mismatched)
    assert reasoning.reasoning == other_sig
    assert reasoning.redacted is True
    assert reasoning.signature is None

    # Base64-wrapped CESU-8 lone surrogates are rejected as invalid UTF-8 so a
    # client cannot smuggle an unserializable surrogate into ModelEvent logs.
    cesu8_surrogate = base64.b64encode(
        _ENCODED_THOUGHT_SIGNATURE_PREFIX + b"\xed\xa0\x80"
    ).decode("ascii")
    surrogate_msg = _assistant_from_parts(
        [
            {
                "functionCall": {"name": "read_file", "args": {"path": "a"}},
                "thoughtSignature": cesu8_surrogate,
            }
        ]
    )
    assert _reasoning(surrogate_msg).reasoning == cesu8_surrogate
    event = ModelEvent(
        model="mockllm/model",
        input=[surrogate_msg],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput.from_content("mockllm/model", "ok"),
    )
    assert cesu8_surrogate in event.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("with_openrouter_details", [False, True])
async def test_google_bridge_genai_client_round_trips_openrouter_signature(
    with_openrouter_details: bool,
) -> None:
    from google import genai

    from inspect_ai.agent import AgentState, agent_bridge
    from inspect_ai.model import get_model

    openrouter_sig = _openrouter_gemini_signature()
    if with_openrouter_details:
        original = openrouter_reasoning_details_to_reasoning(
            [
                {
                    "type": "reasoning.text",
                    "text": "Inspect out.png",
                    "format": "google-gemini-v1",
                },
                {
                    "type": "reasoning.encrypted",
                    "data": openrouter_sig,
                    "format": "google-gemini-v1",
                },
            ]
        )
    else:
        original = ContentReasoning(reasoning=openrouter_sig, redacted=True)

    first_output = ModelOutput.for_tool_call(
        "mockllm/model", "read_file", {"path": "out.png"}
    )
    first_output.message.content = [original, ContentText(text="")]
    second_output = ModelOutput.from_content("mockllm/model", "done")

    seen_inputs: list[list[ChatMessage]] = []

    def respond(input: list[ChatMessage], *_: object) -> ModelOutput:
        seen_inputs.append(list(input))
        return first_output if len(seen_inputs) == 1 else second_output

    model = get_model("mockllm/model", custom_outputs=respond, memoize=False)
    state = AgentState(messages=[])
    async with agent_bridge(state) as bridge:
        bridge.model_aliases = {"inspect": model}
        async with genai.Client(api_key="unused").aio as client:
            user = types.Content(
                role="user", parts=[types.Part(text="Look at out.png.")]
            )
            first = await client.models.generate_content(
                model="inspect", contents=[user]
            )
            assert first.candidates and first.candidates[0].content
            first_reply_id = bridge.state.output.message.id
            tool_result = types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="read_file", response={"output": "image bytes"}
                        )
                    )
                ],
            )
            second = await client.models.generate_content(
                model="inspect",
                contents=[user, first.candidates[0].content, tool_result],
            )
            assert second.text == "done"

    assert len(seen_inputs) == 2
    [replayed_assistant] = [
        m for m in seen_inputs[1] if isinstance(m, ChatMessageAssistant)
    ]
    assert replayed_assistant.id == first_reply_id
    replayed_reasoning = _reasoning(replayed_assistant)
    assert replayed_reasoning.reasoning == openrouter_sig
    assert replayed_reasoning.signature == original.signature
    assert replayed_reasoning.summary == original.summary
    assert replayed_reasoning.redacted is True


@pytest.mark.parametrize(
    "clear_before_typing",
    [None, False, True],
    ids=["omitted", "false", "true"],
)
def test_google_response_sends_type_text_at_clear_before_typing(
    clear_before_typing: bool | None,
) -> None:
    """The bridged agent clears the field when the flag is missing, so False is sent."""
    # computer() call as made by a Gemini model given computer() as an ordinary
    # function (e.g. gemini-2.5-pro), which leaves clear_before_typing out
    arguments: dict[str, object] = {
        "action": "type",
        "text": "200",
        "coordinate": [683, 384],
    }
    if clear_before_typing is not None:
        arguments["clear_before_typing"] = clear_before_typing
    output = ModelOutput.for_tool_call("mockllm/model", "computer", arguments)

    parts = gemini_response_from_output(output, "model")["candidates"][0]["content"][
        "parts"
    ]

    function_call = next(p["functionCall"] for p in parts if "functionCall" in p)
    assert function_call["name"] == "type_text_at"
    assert function_call["args"]["clear_before_typing"] is bool(clear_before_typing)


@protocol
def allow_every_call() -> Protocol:
    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        return None

    return decide


def _read_part(path: str = "a.txt", signed: bool = False) -> types.Part:
    """A Gemini `read_file` call, signed as the first call of a thinking model's step is."""
    return types.Part(
        function_call=types.FunctionCall(name="read_file", args={"path": path}),
        thought_signature=b"gemini-thought-signature" if signed else None,
    )


_GEMINI_SEARCH = [
    types.Part(
        tool_call=types.ToolCall(
            id="s1",
            tool_type=types.ToolType.GOOGLE_SEARCH_WEB,
            args={"queries": ["x"]},
        ),
        thought_signature=b"\xfb\xffsearch",
    ),
    types.Part(
        tool_response=types.ToolResponse(
            id="s1", tool_type=types.ToolType.GOOGLE_SEARCH_WEB, response={"a": "b"}
        ),
        thought_signature=b"\xfb\xffresult",
    ),
]

_REPLY_SHAPES: dict[str, list[types.Part]] = {
    "text, call": [types.Part(text="Let me look."), _read_part()],
    "text, signed call": [types.Part(text="Let me look."), _read_part(signed=True)],
    "text ending in a newline, signed call": [
        types.Part(text="Let me look.\n"),
        _read_part(signed=True),
    ],
    "two texts, call": [
        types.Part(text="First, "),
        types.Part(text="let me look."),
        _read_part(),
    ],
    "two texts, signed call": [
        types.Part(text="First, "),
        types.Part(text="let me look."),
        _read_part(signed=True),
    ],
    "thought, text, signed call": [
        types.Part(text="**Planning** I should read a.txt", thought=True),
        types.Part(text="Let me look."),
        _read_part(signed=True),
    ],
    "signed call": [_read_part(signed=True)],
    "text, signed call, parallel call": [
        types.Part(text="Reading both."),
        _read_part(signed=True),
        _read_part("b.txt"),
    ],
    "search beside a call": [_GEMINI_SEARCH[0], _read_part(), _GEMINI_SEARCH[1]],
}
"""Gemini replies whose parts Gemini CLI merges in its history, or (two) leaves as they are."""


def _gemini_cli_history(content: dict[str, Any]) -> dict[str, Any]:
    """A reply as Gemini CLI records it (`geminiChat.ts`, `processStreamResponse`, v0.68.0).

    Thought parts are dropped; a non-thought text part is appended to a
    non-empty non-thought text part before it; a call's id is prefixed with
    its name.
    """

    def is_text(part: dict[str, Any]) -> bool:
        return isinstance(part.get("text"), str) and not part.get("thought")

    parts: list[dict[str, Any]] = []
    for part in content["parts"]:
        if part.get("thought"):
            continue
        if "functionCall" in part:
            call = part["functionCall"]
            part = {
                **part,
                "functionCall": {**call, "id": f"{call['name']}__{call['id']}"},
            }
        if parts and parts[-1].get("text") and is_text(parts[-1]) and is_text(part):
            parts[-1] = {**parts[-1], "text": parts[-1]["text"] + part["text"]}
        else:
            parts.append(part)
    return {**content, "parts": parts}


class _Echo(NamedTuple):
    reply_id: bool
    """Whether the echoed reply has the reply's id, or its edit's if its content differs."""

    placed: bool
    """Whether the request echoing the reply was placed by it."""

    linked: bool
    """Whether the host execution of the reply's first call is linked to its result."""


async def _echo(parts: list[types.Part], gemini_cli: bool) -> _Echo:
    """Send the reply the model makes of `parts` back, as Gemini CLI records it or unchanged, with its results."""
    choice = completion_choice_from_candidate(
        "gemini-3-pro-preview",
        types.Candidate(
            content=types.Content(role="model", parts=parts),
            finish_reason=types.FinishReason.STOP,
        ),
    )
    google = _google_bridge(
        ModelOutput(model="gemini-3-pro-preview", choices=[choice]),
        ModelOutput.from_content("mockllm/model", "done"),
    )
    contents: list[dict[str, Any]] = [
        {"role": "user", "parts": [{"text": "Read a.txt."}]}
    ]
    with recording_placements() as placements:
        content = await _google_reply(google.bridge, contents)
        reply = google.bridge.state.output.message
        assert reply.id and reply.tool_calls
        call = reply.tool_calls[0]
        event = ToolEvent(id=call.id, function=call.function, arguments=call.arguments)
        google.bridge._await_result_message(
            handed_calls(google.bridge, reply.id, reply.tool_calls)[0],
            event,
            _Received("contents"),
        )
        echoed = _gemini_cli_history(content) if gemini_cli else content
        results = [
            {
                "functionResponse": {
                    "id": part["functionCall"]["id"],
                    "name": "read_file",
                    "response": {"output": "contents"},
                }
            }
            for part in echoed["parts"]
            if "functionCall" in part
        ]
        await _google_reply(
            google.bridge,
            [*contents, echoed, {"role": "user", "parts": results}],
        )

    [returned] = [m for m in google.inputs[1] if isinstance(m, ChatMessageAssistant)]
    [result] = [
        m
        for m in google.inputs[1]
        if isinstance(m, ChatMessageTool) and m.tool_call_id == call.id
    ]
    return _Echo(
        reply_id=returned.id
        == (
            reply.id
            if content_hash(returned) == content_hash(reply)
            else edited_id(reply.id, returned)
        ),
        placed=returned.id in placements[1],
        linked=event.message_id is not None and event.message_id == result.id,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("sentinel", [False, True], ids=["plain", "sentinel"])
@pytest.mark.parametrize("parts", _REPLY_SHAPES.values(), ids=_REPLY_SHAPES.keys())
async def test_gemini_cli_echo_of_a_reply_with_merged_text_is_the_reply(
    parts: list[types.Part], sentinel: bool, request: pytest.FixtureRequest
) -> None:
    """Gemini CLI's echo of a reply, with its text parts merged, is recognized as an unchanged echo is.

    The bridge embeds a signed reply's reasoning as a text part before its
    first call, which Gemini CLI merges into the text before it. The echo
    has the reply's id, or its edit's where merging changed the text (the
    whitespace by the reasoning, or two texts joined), its request is placed
    by it, and a host execution of its call is linked to the result it sends.
    """
    with contextlib.ExitStack() as stack:
        if sentinel:
            request.getfixturevalue("fake_sentinel")
            init_sentinel(
                resolve_sentinel_root(resolve_sentinel_spec(allow_every_call()))
            )
            stack.callback(init_sentinel, None)
        unchanged = await _echo(parts, gemini_cli=False)
        merged = await _echo(parts, gemini_cli=True)

    assert unchanged == merged == _Echo(reply_id=True, placed=True, linked=True)


# The second-turn request litellm 1.91.5 (mini-swe-agent 2.2.3's client) sends for
# `gemini/<model>`: tools, functionCall and functionResponse are snake_case.
_LITELLM_REQUEST: dict[str, object] = {
    "contents": [
        {"role": "user", "parts": [{"text": "List files."}]},
        {
            "role": "model",
            "parts": [
                {
                    "function_call": {"name": "bash", "args": {"command": "ls"}},
                    "thoughtSignature": "c2lnLTE=",
                }
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "function_response": {
                        "name": "bash",
                        "response": {"content": "a.txt\nb.txt"},
                    }
                }
            ],
        },
    ],
    "tools": [
        {
            "function_declarations": [
                {
                    "name": "bash",
                    "description": "Execute a bash command",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "description": "The bash command to execute",
                            }
                        },
                        "required": ["command"],
                    },
                }
            ]
        }
    ],
}


@pytest.mark.anyio
async def test_google_bridge_reads_snake_case_litellm_request() -> None:
    from inspect_ai.agent._agent import AgentState
    from inspect_ai.agent._bridge.google_api_impl import (
        inspect_google_api_request_impl,
    )
    from inspect_ai.agent._bridge.types import AgentBridge
    from inspect_ai.model._chat_message import ChatMessageUser
    from inspect_ai.model._model import get_model

    calls: list[dict[str, object]] = []

    def _capture(input, tools, tool_choice, config):
        calls.append({"input": input, "tools": tools})
        return ModelOutput.from_content(model="mockllm/model", content="done")

    model = get_model("mockllm/model", custom_outputs=_capture)
    bridge = AgentBridge(
        state=AgentState(messages=[ChatMessageUser(content="hi")]),
        model=str(model),
    )
    bridge.model_aliases = {"inspect": model}

    await inspect_google_api_request_impl(
        json_data={"model": "inspect", **_LITELLM_REQUEST},
        web_search_providers=None,
        code_execution_providers=None,
        bridge=bridge,
    )

    assert len(calls) == 1
    call = calls[0]
    tools = call["tools"]
    assert isinstance(tools, list)
    assert [tool.name for tool in tools] == ["bash"]
    assert tools[0].parameters.required == ["command"]

    input = call["input"]
    assert isinstance(input, list)
    assistant = next(m for m in input if isinstance(m, ChatMessageAssistant))
    assert assistant.tool_calls is not None
    assert assistant.tool_calls[0].function == "bash"
    tool_message = input[-1]
    assert isinstance(tool_message, ChatMessageTool)
    assert tool_message.tool_call_id == assistant.tool_calls[0].id


@pytest.mark.parametrize("google_tool", [{"codeExecution": {}}, {"code_execution": {}}])
def test_google_bridge_reads_code_execution_tool(
    google_tool: dict[str, object],
) -> None:
    from inspect_ai.agent._bridge.google_api_impl import tools_from_google_tools
    from inspect_ai.tool._tool_def import ToolDef

    tools = tools_from_google_tools(
        [google_tool],
        web_search_providers=None,
        code_execution_providers={"google": True},
    )
    assert len(tools) == 1
    tool = tools[0]
    assert not isinstance(tool, ToolInfo)
    assert ToolDef(tool).name == "code_execution"


@pytest.mark.parametrize("snake_case", [False, True])
@pytest.mark.parametrize("data", ["+/8=", "-_8", "+/\n8="])
def test_google_bridge_reads_a_users_image(data: str, snake_case: bool) -> None:
    part = (
        {"inline_data": {"mime_type": "image/png", "data": data}}
        if snake_case
        else {"inlineData": {"mimeType": "image/png", "data": data}}
    )
    [message] = messages_from_google_contents([{"role": "user", "parts": [part]}], None)
    assert message.content == [ContentImage(image="data:image/png;base64,+/8=")]


@pytest.mark.parametrize("mime_type", ["application/pdf", "audio/wav", "video/mp4"])
def test_google_bridge_warns_of_user_media_it_leaves_out(
    mime_type: str, caplog: pytest.LogCaptureFixture
) -> None:
    media = {"inlineData": {"mimeType": mime_type, "data": "AAAA"}}
    contents = [{"role": "user", "parts": [media, {"text": "hi"}]}]
    [message] = messages_from_google_contents(contents, None)
    assert message.content == "hi"
    assert mime_type in caplog.text


@pytest.mark.parametrize("role", ["user", "model"])
@pytest.mark.parametrize(
    ("part", "error"),
    [
        (
            {"inlineData": {"mimeType": "image/png", "data": "not base64!"}},
            "inlineData.data: input should be base64",
        ),
        ({"inlineData": "x"}, "inlineData: input should be an object, got str"),
        ({"text": 5}, "text: input should be a string, got int"),
        (
            {"text": "hi", "thoughtSignature": "not base64!"},
            "thoughtSignature: input should be base64",
        ),
        (
            {"toolCall": {"toolType": "GOOGLE_SEARCH_WEB", "toolName": 5}},
            "input should be a string, got int",
        ),
        (
            {"executableCode": {"id": 5, "code": "1"}},
            "input should be a string, got int",
        ),
    ],
)
def test_google_bridge_rejects_malformed_parts(
    role: str, part: dict[str, Any], error: str
) -> None:
    with pytest.raises(BridgePolicyError, match=error):
        messages_from_google_contents([{"role": role, "parts": [part]}], None)


_PNG = types.Blob(mime_type="image/png", data=b"\xfb\xffPNG")
_CODE = types.Part(
    executable_code=types.ExecutableCode(code="1", language=types.Language.PYTHON),
    thought_signature=b"\xfb\xffcode",
)
_CODE_RESULT = types.Part(
    code_execution_result=types.CodeExecutionResult(
        outcome=types.Outcome.OUTCOME_OK, output="1"
    )
)
_SIGNED_IMAGE = types.Part(inline_data=_PNG, thought_signature=b"image")
_PLACEHOLDER = b"skip_thought_signature_validator"


def _call_with_id(signed: bool = False) -> types.Part:
    part = _read_part(signed=signed)
    assert part.function_call
    part.function_call.id = "call-1"
    return part


_GEMINI = "google/gemini-3-pro-preview"

# turns as Gemini sends them
_BRIDGED_TURNS: dict[str, list[types.Part]] = {
    "signed image": [_SIGNED_IMAGE],
    "signed text, signed image": [
        types.Part(text="Here:", thought_signature=b"text"),
        _SIGNED_IMAGE,
    ],
    "thought, signed text, signed image": [
        types.Part(text="Hm.", thought=True),
        types.Part(text="Here:", thought_signature=b"text"),
        _SIGNED_IMAGE,
    ],
    "signed text, signed image, signed call": [
        types.Part(text="Here:", thought_signature=b"text"),
        _SIGNED_IMAGE,
        _call_with_id(signed=True),
    ],
    "signed text, signed image, signed and unsigned call": [
        types.Part(text="Here:", thought_signature=b"text"),
        _SIGNED_IMAGE,
        _call_with_id(signed=True),
        types.Part(function_call=types.FunctionCall(id="call-2", name="draw", args={})),
    ],
    "signed text, signed image between signed calls": [
        types.Part(text="Here:", thought_signature=b"text"),
        _call_with_id(signed=True),
        _SIGNED_IMAGE,
        types.Part(
            function_call=types.FunctionCall(id="call-2", name="draw", args={}),
            thought_signature=b"call 2",
        ),
    ],
    "two signed texts, each with a signed image": [
        types.Part(text="Here:", thought_signature=b"text"),
        _SIGNED_IMAGE,
        types.Part(text="Again:", thought_signature=b"text 2"),
        _SIGNED_IMAGE,
    ],
    "signed texts with a thought between them, signed image": [
        types.Part(text="Here:", thought_signature=b"text"),
        types.Part(text="Hm.", thought=True),
        types.Part(text="Done:", thought_signature=b"text 2"),
        _SIGNED_IMAGE,
    ],
    "code execution": [_CODE, _CODE_RESULT, types.Part(text="1")],
    "code execution in a thought": [
        _CODE.model_copy(update={"thought": True}),
        types.Part(text="1"),
    ],
    "code execution, signed call": [_CODE, _CODE_RESULT, _call_with_id(signed=True)],
    "search, signed text": [
        *_GEMINI_SEARCH,
        types.Part(text="b", thought_signature=b"\xfb\xfftext"),
    ],
    "search beside an unsigned call": [
        _GEMINI_SEARCH[0],
        _call_with_id(),
        _GEMINI_SEARCH[1],
    ],
    "signed call, search": [_call_with_id(signed=True), *_GEMINI_SEARCH],
}


def _gemini_output(*parts: types.Part) -> ModelOutput:
    choice = completion_choice_from_candidate(
        "gemini-3-pro-preview",
        types.Candidate(content=types.Content(role="model", parts=list(parts))),
    )
    return ModelOutput(model="gemini-3-pro-preview", choices=[choice])


async def _echoed_to_gemini(
    content: dict[str, Any], sdk_client: bool = False
) -> list[types.Part]:
    """What Gemini gets when a client sends the bridge's reply back unchanged."""
    if sdk_client:
        content = types.Content.model_validate(content).model_dump(
            mode="json", exclude_none=True
        )
    reply = messages_from_google_contents(
        [content], None, handed=lambda _: frozenset({"read_file"})
    )[-1]
    assert isinstance(reply, ChatMessageAssistant)
    return (await google_content(MagicMock(), reply)).parts or []


@pytest.mark.parametrize("sdk_client", [False, True])
@pytest.mark.parametrize("turn", _BRIDGED_TURNS)
async def test_gemini_turn_survives_the_bridge(turn: str, sdk_client: bool) -> None:
    """Gemini gets its turn back as it sent it, signatures and order included."""
    response = gemini_response_from_output(
        _gemini_output(*_BRIDGED_TURNS[turn]), "model", from_gemini=True
    )
    wire = response["candidates"][0]["content"]

    # Go and Java clients read only standard base64
    for part in wire["parts"]:
        assert part.get("thoughtSignature") != ""
        base64.b64decode(part.get("thoughtSignature", ""), validate=True)

    # Gemini doesn't need its thoughts back
    expected = [
        part
        for part in _BRIDGED_TURNS[turn]
        if not part.thought or part.executable_code
    ]
    assert await _echoed_to_gemini(wire, sdk_client) == expected


@pytest.mark.parametrize("keeps_ids", [True, False])
@pytest.mark.parametrize("next_model", ["google/gemini-3-pro-preview", "mockllm/model"])
@pytest.mark.parametrize("turn", _BRIDGED_TURNS)
async def test_another_provider_gets_only_a_gemini_turns_text_and_calls(
    turn: str, next_model: str, keeps_ids: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude rejects Gemini's server tool calls and images in its own turns."""
    from inspect_ai.agent import AgentState
    from inspect_ai.model import get_model

    outputs = [
        _gemini_output(*_BRIDGED_TURNS[turn], types.Part(text="Done.")),
        ModelOutput.from_content("model", "ok"),
    ]
    inputs: list[list[ChatMessage]] = []

    async def generate(input: list[ChatMessage], **_: object) -> ModelOutput:
        inputs.append(list(input))
        return outputs[len(inputs) - 1]

    bridge = AgentBridge(AgentState(messages=[]))
    user = {"role": "user", "parts": [{"text": "Go."}]}
    contents = [user]
    for name in ("google/gemini-3-pro-preview", next_model):
        model = get_model(name, api_key="unused", memoize=False)
        monkeypatch.setattr(model.api, "generate", generate)
        bridge.model_aliases = {"inspect": model}
        content = await _google_reply(bridge, contents)
        if not keeps_ids:
            for part in content["parts"]:
                part.get("functionCall", {}).pop("id", None)
        contents = [*contents, content, user]
    reply = outputs[0].message

    [returned] = [m for m in inputs[1] if isinstance(m, ChatMessageAssistant)]
    assert reply.id and returned.id in (reply.id, edited_id(reply.id, returned))
    if next_model.startswith("mockllm"):
        assert returned.text.endswith("Done.")
        # as sent to Claude
        blocks = json.loads(json.dumps((await message_param(returned))["content"]))
        assert {block["type"] for block in blocks} <= {"text", "tool_use"}


@pytest.mark.parametrize("use", ["filter", "summary", "native", "count"])
@pytest.mark.parametrize("ending", [[types.Part(text="Done.")], []], ids=["text", ""])
@pytest.mark.parametrize("turn", _BRIDGED_TURNS)
async def test_claude_takes_a_gemini_chat_the_bridge_reads(
    turn: str, ending: list[types.Part], use: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filter, compaction or a token count can send a Google request to Claude."""
    from inspect_ai.agent import AgentState
    from inspect_ai.model import (
        CompactionEdit,
        CompactionNative,
        CompactionStrategy,
        CompactionSummary,
        get_model,
    )

    parts = [*_BRIDGED_TURNS[turn], *ending]
    received: dict[str, list[list[ChatMessage]]] = {"gemini": [], "claude": []}

    def patched(name: str) -> Model:
        api_name = "anthropic/claude-opus-5-6" if name == "claude" else _GEMINI
        model = get_model(api_name, api_key="unused", memoize=False)

        async def generate(input: list[ChatMessage], **_: object) -> ModelOutput:
            received[name].append(list(input))
            return _gemini_output(*parts)

        async def count_tokens(input: list[ChatMessage], *_: object) -> int:
            if use == "count":
                received[name].append(list(input))
            # the second prompt starts compaction, which leaves out a prompt
            return 300 * sum(m.text == "Go." for m in input)

        async def compact(input: list[ChatMessage], *_: object) -> Any:
            received[name].append(list(input))
            return [ChatMessageUser(content="Compacted.")], None

        monkeypatch.setattr(model.api, "generate", generate)
        monkeypatch.setattr(model.api, "count_tokens", count_tokens)
        monkeypatch.setattr(model.api, "compact", compact)
        return model

    gemini, claude = patched("gemini"), patched("claude")

    async def ask_claude(model: Model, messages: list[ChatMessage], *_: object) -> None:
        await claude.generate(messages)

    compactions: dict[str, CompactionStrategy] = {
        "summary": CompactionSummary(threshold=500, model=claude),
        "native": CompactionNative(threshold=500),
        "count": CompactionEdit(threshold=100_000),
    }
    bridge = AgentBridge(
        AgentState(messages=[]),
        filter=ask_claude if use == "filter" else None,
        compaction=compactions.get(use),
        model_aliases={"inspect": gemini},
    )
    if use in ("native", "count"):
        # the model of the first request compacts and counts every request
        bridge.compaction([], claude)

    user = {"role": "user", "parts": [{"text": "Go."}]}
    content = await _google_reply(bridge, [user])
    received["claude"].clear()
    await _google_reply(bridge, [user, content, user])

    turns = [
        m
        for input in received["claude"]
        for m in input
        if isinstance(m, ChatMessageAssistant)
    ]
    text = "".join(p.text or "" for p in parts if not p.thought)
    calls = [p.function_call.id for p in parts if p.function_call]
    assert received["claude"] and all(received["claude"])
    # a turn with nothing that Claude can take is left out
    assert bool(turns) == bool(text or calls)
    for message in turns:
        assert message.text.replace("\n", "") == text
        assert [call.id for call in message.tool_calls or []] == calls
        # a call's signature goes to every provider
        if not calls:
            assert all(isinstance(c, ContentText) for c in message.content)
        blocks = json.loads(json.dumps((await message_param(message))["content"]))
        assert {block["type"] for block in blocks} <= {"text", "tool_use"}
    if use in ("filter", "count"):
        [replayed] = [
            m for m in received["gemini"][-1] if isinstance(m, ChatMessageAssistant)
        ]
        assert (await google_content(MagicMock(), replayed)).parts == [
            part for part in parts if not part.thought or part.executable_code
        ]


@pytest.mark.parametrize("ids", [("s", "s"), (None, None)])
def test_google_bridge_rejects_a_result_for_two_searches(
    ids: tuple[str | None, str | None],
) -> None:
    """Each search would get its own copy, however large the result is."""
    call, result = (
        part.model_dump(mode="json", exclude_none=True) for part in _GEMINI_SEARCH
    )
    calls = [{**call, "tool_call": {**call["tool_call"], "id": id}} for id in ids]
    answer = {**result, "tool_response": {**result["tool_response"], "id": ids[0]}}

    def read(*parts: dict[str, Any]) -> list[ChatMessage]:
        return messages_from_google_contents([{"role": "model", "parts": parts}], None)

    with pytest.raises(BridgePolicyError, match="answers more than one toolCall"):
        read(*calls, answer)

    [message] = read(calls[0], answer, calls[1], answer)
    assert [c.type for c in message.content if not isinstance(c, str)] == [
        "tool_use",
        "tool_use",
    ]


async def test_clearing_old_reasoning_keeps_an_image_turns_signatures() -> None:
    """Gemini rejects an image, or text in the same turn, without its signature."""
    from inspect_ai.model import CompactionEdit, get_model

    output = _gemini_output(
        types.Part(text="Drawing.", thought=True),
        types.Part(text="Here:", thought_signature=b"text"),
        _SIGNED_IMAGE,
    )
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    reply = wire["candidates"][0]["content"]
    user = {"role": "user", "parts": [{"text": "Go."}]}
    messages = messages_from_google_contents([user, reply, user, reply, user], None)

    strategy = CompactionEdit(keep_thinking_turns=1)
    compacted, _ = await strategy.compact(get_model("mockllm/model"), messages, [])

    older = compacted[1]
    assert isinstance(older, ChatMessageAssistant)
    assert "Drawing." not in str(older.content)
    assert (await google_content(MagicMock(), older)).parts == [
        types.Part(text="Here:", thought_signature=b"text"),
        _SIGNED_IMAGE,
    ]


@pytest.mark.parametrize("model_name", [_GEMINI, "openai/gpt-5"])
@pytest.mark.parametrize("reasoning_history", ["none", "last"])
async def test_reasoning_history_keeps_an_image_turns_signatures_for_gemini(
    reasoning_history: Literal["none", "last"],
    model_name: str,
) -> None:
    """Gemini rejects the image without it, but other providers reject it."""
    from inspect_ai.model import GenerateConfig, get_model

    model = get_model(model_name, api_key="unused", memoize=False)
    call = types.Part(
        function_call=types.FunctionCall(id="call-1", name="bash", args={}),
        thought_signature=b"call",
    )
    text = types.Part(text="Here:", thought_signature=b"text")
    provider_turn = _gemini_output(
        types.Part(text="Drawing.", thought=True), text, _SIGNED_IMAGE, call
    ).message
    result = ChatMessageTool(content="ok", tool_call_id="call-1", function="bash")
    user = ChatMessageUser(content="Go.")
    newer = ChatMessageAssistant(content=[ContentReasoning(reasoning="hmm")])
    prepared = await model._prepare_input(
        [user, provider_turn, result, newer, user],
        [],
        None,
        GenerateConfig(reasoning_history=reasoning_history),
    )

    older = prepared.input[1]
    assert isinstance(older, ChatMessageAssistant)
    assert "Drawing." not in str(older.content)
    if model_name == _GEMINI:
        replayed = await google_content(MagicMock(), older)
        assert replayed.parts == [text, _SIGNED_IMAGE, call]
    else:
        assert [type(c) for c in older.content] == [ContentText, ContentImage]


async def test_reasoning_history_removes_a_readable_thought_that_anchors_a_call() -> (
    None
):
    from inspect_ai.model import GenerateConfig, get_model

    call = {"functionCall": {"id": "call-1", "name": "bash", "args": {}}}
    search = [p.model_dump(mode="json", exclude_none=True) for p in _GEMINI_SEARCH]
    parts = [{"text": "<think>hmm</think>"}, call, *search]
    messages = messages_from_google_contents(
        [
            {"role": "user", "parts": [{"text": "Go."}]},
            {"role": "model", "parts": parts},
        ],
        None,
    )
    assert "hmm" in str(messages[1].content)
    model = get_model(_GEMINI, api_key="unused", memoize=False)
    config = GenerateConfig(reasoning_history="none")
    prepared = await model._prepare_input(messages, [], None, config)
    turn = prepared.input[1]
    assert isinstance(turn, ChatMessageAssistant)
    assert "hmm" not in str(turn.content)
    first, *_ = (await google_content(MagicMock(), turn)).parts or []
    assert first.function_call


@pytest.mark.parametrize(
    "turn,signatures",
    [
        ("call, image", [_PLACEHOLDER]),
        ("signed call, image, call", [b"call", _PLACEHOLDER]),
        ("call, image, signed call", [_PLACEHOLDER, b"call"]),
        ("call, signed call, image", [None, b"call"]),
        ("signed call, call, image", [b"call", None]),
        ("call, call", [None, None]),
    ],
)
async def test_each_group_of_calls_beside_a_signed_image_has_a_signature(
    turn: str, signatures: list[bytes | None]
) -> None:
    """Gemini rejects its latest turn if one has none."""
    parts = [
        _SIGNED_IMAGE
        if kind == "image"
        else types.Part(
            function_call=types.FunctionCall(id=f"call-{i}", name="bash", args={}),
            thought_signature=b"call" if kind == "signed call" else None,
        )
        for i, kind in enumerate(turn.split(", "))
    ]
    replayed = (await google_content(MagicMock(), _gemini_output(*parts).message)).parts
    assert [
        p.thought_signature for p in replayed or [] if p.function_call
    ] == signatures


async def test_a_call_parallel_to_a_signed_search_needs_no_signature() -> None:
    call, result = _GEMINI_SEARCH
    turn = [call, _call_with_id(), result, _SIGNED_IMAGE]
    assert call.thought_signature
    message = _gemini_output(*turn).message
    assert (await google_content(MagicMock(), message)).parts == turn


@pytest.mark.parametrize("edit", ["remove image", "remove signature"])
async def test_calls_are_signed_only_beside_an_image_gemini_gets(edit: str) -> None:
    message = _gemini_output(_SIGNED_IMAGE, _call_with_id()).message
    assert isinstance(message.content, list)
    removed = ContentImage if edit == "remove image" else ContentReasoning
    kept = [c for c in message.content if not isinstance(c, removed)]
    message.content = kept
    parts = (await google_content(MagicMock(), message)).parts or []
    signatures = [p.thought_signature for p in parts]
    assert signatures == ([None] if edit == "remove image" else [_PLACEHOLDER] * 2)


@pytest.mark.parametrize("reader", ["provider", "import", "bridge", "reply", "client"])
@pytest.mark.parametrize("clear", ["all", "none", "last", "edit"])
@pytest.mark.parametrize(
    "turn",
    [
        [_SIGNED_IMAGE],
        [_SIGNED_IMAGE, types.Part(text="Hi", thought_signature=b"text")],
        [types.Part(text="Hi", thought_signature=b"text"), _SIGNED_IMAGE],
    ],
    ids=["image", "image, caption", "caption, image"],
)
async def test_calls_a_filter_adds_beside_a_signed_image_borrow_no_signature(
    turn: list[types.Part],
    clear: Literal["all", "none", "last", "edit"],
    reader: str,
) -> None:
    """Gemini rejects its latest turn if neither call is signed.

    A response filter adds them to the `reply`, or the `client` to its history.
    """
    output = _gemini_output(*turn)
    bridged = reader in ("reply", "client")
    message = output.message if bridged else await _read_turn(reader, *turn)
    assert isinstance(message.content, list)
    message.content = [c for c in message.content if not isinstance(c, ContentText)]
    ids = ("added", "also")
    if reader != "client":
        message.tool_calls = [
            ToolCall(id=id, function="check", arguments={}) for id in ids
        ]
    if bridged:
        wire = gemini_response_from_output(output, "model", from_gemini=True)
        content = wire["candidates"][0]["content"]
        if reader == "client":
            content["parts"] += [
                {"functionCall": {"id": id, "name": "check", "args": {}}} for id in ids
            ]
        *_, echoed = messages_from_google_contents(
            [content],
            None,
            handed=lambda _: frozenset({"check"}),
        )
        assert isinstance(echoed, ChatMessageAssistant)
        message = echoed
    message = await _with_old_reasoning_cleared(message, clear)
    image, *calls = (await google_content(MagicMock(), message)).parts or []
    assert image == _SIGNED_IMAGE
    assert [(c.function_call and c.function_call.id) for c in calls] == [
        "added",
        "also",
    ]
    assert [c.thought_signature for c in calls] == [_PLACEHOLDER, None]


@pytest.mark.parametrize("supported", [True, False])
def test_google_bridge_rejects_a_tool_name_the_host_cannot_send(
    supported: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client can have a newer google-genai than the bridge."""
    from google.genai._common import BaseModel

    class ToolCall(BaseModel):
        id: str | None = None

    class ToolCallWithName(ToolCall):
        tool_name: str | None = None

    call, result = (
        part.model_dump(mode="json", exclude_none=True, by_alias=True)
        for part in _GEMINI_SEARCH
    )
    call["toolCall"]["toolName"] = "google_search"
    contents = [{"role": "model", "parts": [call, result]}]
    monkeypatch.setattr(types, "ToolCall", ToolCallWithName if supported else ToolCall)

    if not supported:
        with pytest.raises(BridgePolicyError, match=r"toolCall\.toolName"):
            messages_from_google_contents(contents, None)
        # another provider doesn't get the search
        messages_from_google_contents(contents, None, for_google=False)
        return
    [message] = messages_from_google_contents(contents, None)
    assert isinstance(message.content, list)
    [search] = message.content
    assert '"toolName": "google_search"' in json.dumps(search.internal)


async def test_clearing_old_reasoning_clears_openais_before_an_image() -> None:
    from inspect_ai.model import CompactionEdit, get_model

    image = ContentImage(image="data:image/png;base64,AAAA")
    reasoning = ContentReasoning(reasoning="enc", signature="rs_1", redacted=True)
    user = ChatMessageUser(content="Go.")
    older = ChatMessageAssistant(content=[reasoning, image])
    newer = ChatMessageAssistant(content="ok")
    messages: list[ChatMessage] = [user, older, user, newer, user]
    compacted, _ = await CompactionEdit(keep_thinking_turns=1).compact(
        get_model("mockllm/model"), messages, []
    )
    assert compacted[1].content == [image]


@pytest.mark.parametrize(
    "reasoning",
    [
        ContentReasoning(
            reasoning="c2ln", signature="reasoning-details://x", redacted=True
        ),
        ContentReasoning(
            reasoning="c2ln", redacted=True, internal="thought_signatures"
        ),
    ],
    ids=["OpenRouter", "LiteLLM"],
)
def test_a_proxys_gemini_signature_goes_back_to_the_proxy(
    reasoning: ContentReasoning,
) -> None:
    output = ModelOutput.from_content("google/gemini-3-pro", "")
    output.message.content = [reasoning, ContentText(text="Hi")]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    content = response["candidates"][0]["content"]
    [reply] = messages_from_google_contents([content], None, for_google=False)
    [kept] = without_gemini_only_content([reply])
    assert kept.content == output.message.content


@pytest.mark.parametrize("turn", _BRIDGED_TURNS)
async def test_claude_and_gemini_take_an_imported_gemini_turn(turn: str) -> None:
    """Claude rejects Gemini's signatures, server tool calls and signed images."""
    from inspect_ai.model import messages_from_google

    parts = _BRIDGED_TURNS[turn]
    imported = await messages_from_google([types.Content(role="model", parts=parts)])

    text = "\n".join(p.text for p in parts if p.text and not p.thought)
    calls = [p.function_call.id for p in parts if p.function_call]
    for_claude = without_gemini_only_content(imported)
    # a turn with nothing that Claude can take is left out
    assert len(for_claude) == bool(text or calls)
    for message in for_claude:
        assert isinstance(message, ChatMessageAssistant)
        assert message.text == text
        assert [call.id for call in message.tool_calls or []] == calls
        for content in message.content:
            assert isinstance(content, ContentText) or (
                isinstance(content, ContentReasoning) and not content.redacted
            )

    [for_gemini] = imported
    assert isinstance(for_gemini, ChatMessageAssistant)
    assert (await google_content(MagicMock(), for_gemini)).parts == [
        p for p in parts if not p.thought or p.executable_code
    ]


async def test_an_image_without_a_signature_goes_to_other_providers_if_imported() -> (
    None
):
    """The importer always kept these, but the bridge reads them only for Gemini."""
    from inspect_ai.model import messages_from_google

    turn = types.Content(role="model", parts=[types.Part(inline_data=_PNG)])
    imported = await messages_from_google([turn])
    assert without_gemini_only_content(imported) == imported

    wire = turn.model_dump(mode="json", exclude_none=True)
    [read] = messages_from_google_contents([wire], None)
    assert isinstance(read.content, list) and len(read.content) == 1
    assert without_gemini_only_content([read]) == []


async def test_an_images_signature_stays_off_a_call_that_a_filter_adds() -> None:
    output = _gemini_output(_SIGNED_IMAGE)
    output.message.tool_calls = [ToolCall(id="c1", function="bash", arguments={})]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    wire = response["candidates"][0]["content"]
    call = types.Part(function_call=types.FunctionCall(id="c1", name="bash", args={}))
    assert types.Content.model_validate(wire).parts == [_SIGNED_IMAGE, call]


async def test_google_bridge_keeps_a_signature_after_the_text() -> None:
    signature = types.Part(text="", thought_signature=b"text")
    output = _gemini_output(types.Part(text="hi"), signature)
    response = gemini_response_from_output(output, "model", from_gemini=True)
    wire = response["candidates"][0]["content"]
    assert await _echoed_to_gemini(wire) == [
        types.Part(text="hi", thought_signature=b"text")
    ]


async def test_google_bridge_leaves_out_a_draft_image() -> None:
    draft = types.Part(inline_data=_PNG, thought=True)
    output = _gemini_output(types.Part(text="hmm", thought=True), draft, _SIGNED_IMAGE)
    response = gemini_response_from_output(output, "model", from_gemini=True)
    wire = response["candidates"][0]["content"]
    assert types.Content.model_validate(wire).parts == [_SIGNED_IMAGE]
    assert await _echoed_to_gemini(wire) == [_SIGNED_IMAGE]


async def test_google_bridge_sends_calls_in_the_order_a_filter_left_them() -> None:
    """A call that a filter puts first, such as a check, isn't sent last."""
    output = _gemini_output(
        *_GEMINI_SEARCH, _read_part("a.txt", signed=True), _read_part("b.txt")
    )
    check = ToolCall(id="check", function="check", arguments={})
    a, b = output.message.tool_calls or []
    output.message.tool_calls = [check, b, a]

    response = gemini_response_from_output(output, "model", from_gemini=True)

    parts = response["candidates"][0]["content"]["parts"]
    calls = [p for p in parts if "functionCall" in p]
    assert [c["functionCall"]["id"] for c in calls] == ["check", b.id, a.id]
    # the signature was a's, which is no longer first
    assert not any("thoughtSignature" in c for c in calls)


def test_calls_that_share_an_id_beside_a_signed_image_are_unsigned() -> None:
    """Which of them Gemini signed can't be told."""
    output = _gemini_output(_SIGNED_TEXT, _SIGNED_IMAGE, _call_with_id(signed=True))
    [call] = output.message.tool_calls or []
    added = ToolCall(call.id, call.function, {"path": "other"})
    output.message.tool_calls = [added, call]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    parts = response["candidates"][0]["content"]["parts"]
    calls = [part for part in parts if "functionCall" in part]
    assert len(calls) == 2
    assert not any("thoughtSignature" in part for part in calls)


def test_google_response_sends_an_image_without_a_mime_type() -> None:
    output = ModelOutput.from_content("mockllm/model", "")
    output.message.content = [ContentImage(image="data:;base64,iVBORw0KGgo=")]
    response = gemini_response_from_output(output, "model")
    assert response["candidates"][0]["content"]["parts"] == [
        {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}
    ]


@pytest.mark.parametrize(
    "content",
    [
        ContentImage(image="https://example.com/a.png"),
        ContentAudio(audio="data:audio/wav;base64,AAAA", format="wav"),
        ContentData(data={"x": 1}),
        ContentToolUse(
            tool_type="web_search", id="w", name="web_search", arguments="", result=""
        ),
    ],
    ids=["remote image", "audio", "data", "other provider's tool use"],
)
def test_google_response_warns_of_content_it_leaves_out(
    content: Content, caplog: pytest.LogCaptureFixture
) -> None:
    output = ModelOutput.from_content("mockllm/model", "")
    output.message.content = [content, ContentText(text="done")]
    response = gemini_response_from_output(output, "model")
    assert response["candidates"][0]["content"]["parts"] == [{"text": "done"}]
    assert f"can't send {content.type} content" in caplog.text


@pytest.mark.parametrize("token", ["ab-_cdef", "YWJjZA"])
def test_google_bridge_keeps_another_providers_token_as_issued(token: str) -> None:
    output = ModelOutput.for_tool_call("mockllm/model", "read_file", {"path": "a"})
    output.message.content = [ContentReasoning(reasoning=token, redacted=True)]
    parts = gemini_response_from_output(output, "model")["candidates"][0]["content"][
        "parts"
    ]
    assert _reasoning(_assistant_from_parts(parts)).reasoning == token


@pytest.mark.parametrize(
    ("routed", "reported", "from_gemini"),
    [
        ("google/gemini-3-pro-preview", "gemini-3-pro-preview", True),
        ("google/zeta-exp", "zeta-exp-0827", True),
        ("google/zeta-exp", "claude-opus-5-6", False),
        ("google/zeta-exp", "", False),
        ("mockllm/model", "gemini-3-pro-preview", True),
        ("mockllm/model", "model", False),
    ],
)
def test_google_bridge_tells_a_gemini_output_by_its_model(
    routed: str, reported: str, from_gemini: bool
) -> None:
    from inspect_ai.agent._bridge.google_api_impl import _is_from_gemini
    from inspect_ai.model import get_model

    model = get_model(routed, api_key="unused", memoize=False)
    assert _is_from_gemini(ModelOutput(model=reported), model) == from_gemini


def test_google_bridge_keeps_claudes_thinking_before_an_image() -> None:
    """Only Gemini's token is the image's own. Claude's needs its summary back."""
    thinking = ContentReasoning(
        reasoning="Y2xhdWRl", summary="Let me think.", redacted=True
    )
    image = ContentImage(image="data:image/png;base64,AAAA")
    output = ModelOutput.from_content("claude-opus-5-6", "")
    output.message.content = [thinking, image]
    response = gemini_response_from_output(output, "model")
    [reply] = messages_from_google_contents(
        [response["candidates"][0]["content"]], None
    )
    assert isinstance(reply.content, list)
    [returned_thinking, returned_image] = reply.content
    assert returned_thinking == thinking
    assert isinstance(returned_image, ContentImage)
    assert returned_image.image == image.image


def test_a_call_signature_from_an_old_log_does_not_sign_an_image() -> None:
    """Without anchors, the provider replays a turn's signature on its first call."""
    output = ModelOutput.from_content("gemini-3-pro-image", "")
    output.message.content = [
        ContentReasoning(reasoning="c2ln", redacted=True),
        ContentImage(image="data:image/png;base64,AAAA"),
    ]
    output.message.tool_calls = [ToolCall(id="c1", function="bash", arguments={})]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    signed = [
        [name for name in ("inlineData", "functionCall") if name in part]
        for part in response["candidates"][0]["content"]["parts"]
        if "thoughtSignature" in part
    ]
    assert signed == [["functionCall"]]


async def test_a_call_a_filter_renames_beside_a_signed_image_is_unsigned() -> None:
    """The signature is for the function that Gemini called."""
    output = _gemini_output(_SIGNED_TEXT, _SIGNED_IMAGE, _call_with_id(signed=True))
    [call] = output.message.tool_calls or []
    call.function = "check"
    response = gemini_response_from_output(output, "model", from_gemini=True)
    renamed = response["candidates"][0]["content"]["parts"][-1]
    assert renamed["functionCall"]["name"] == "check"
    assert "thoughtSignature" not in renamed


async def test_calls_keep_their_signatures_if_a_filter_reorders_them() -> None:
    turn = _BRIDGED_TURNS["signed text, signed image between signed calls"]
    output = _gemini_output(*turn)
    first, second = output.message.tool_calls or []
    check = ToolCall(id="check", function="check", arguments={})
    output.message.tool_calls = [check, second, first]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    parts = await _echoed_to_gemini(response["candidates"][0]["content"])
    assert {
        part.function_call.id: part.thought_signature
        for part in parts
        if part.function_call
    } == {
        "check": None,
        "call-1": _call_with_id(signed=True).thought_signature,
        "call-2": b"call 2",
    }


async def test_an_image_a_filter_adds_beside_a_bridged_call_has_the_placeholder() -> (
    None
):
    call = _call_with_id(signed=True)
    output = _gemini_output(call)
    response = gemini_response_from_output(output, "model", from_gemini=True)
    [*_, message] = messages_from_google_contents(
        [response["candidates"][0]["content"]],
        None,
        handed=lambda _: frozenset({"read_file"}),
    )
    assert isinstance(message, ChatMessageAssistant)
    assert isinstance(message.content, list)
    data = base64.b64encode(b"other").decode()
    message.content.append(ContentImage(image=f"data:image/png;base64,{data}"))
    parts = (await google_content(MagicMock(), message)).parts
    added = types.Part(inline_data=_OTHER_PNG, thought_signature=_PLACEHOLDER)
    assert parts == [added, call]


async def test_a_calls_signature_stays_off_another_if_a_filter_removes_the_image() -> (
    None
):
    output = _gemini_output(_SIGNED_IMAGE, _call_with_id(signed=True))
    message = output.message
    assert isinstance(message.content, list)
    message.content = [c for c in message.content if not isinstance(c, ContentImage)]
    added = ToolCall(id="check", function="check", arguments={})
    message.tool_calls = [added, *(message.tool_calls or [])]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    *_, check, call = await _echoed_to_gemini(response["candidates"][0]["content"])
    assert check.function_call and check.thought_signature is None
    assert call == _call_with_id()


async def test_audio_gemini_sent_unsigned_stays_unsigned() -> None:
    wav = types.Part(inline_data=types.Blob(mime_type="audio/wav", data=b"RIFF"))
    message = _gemini_output(wav).message
    client = MagicMock(vertexai=True)
    [audio] = (await google_content(client, message)).parts or []
    assert audio.thought_signature is None


async def test_an_image_from_an_old_log_keeps_its_signature() -> None:
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="c2ln", redacted=True),
            ContentImage(image="data:image/png;base64,AAAA"),
            ContentText(text="Drawn."),
        ]
    )
    [image, text] = (await google_content(MagicMock(), message)).parts or []
    assert image.thought_signature == b"sig"
    assert text == types.Part(text="Drawn.")


@pytest.mark.parametrize(
    "after",
    [
        ContentImage(image="data:image/png;base64,AAAA"),
        ContentText(text="Hi"),
        ContentText(text=""),
    ],
    ids=["image", "text", "empty text"],
)
async def test_a_signature_that_a_filter_empties_is_as_one_it_removes(
    after: Content,
) -> None:
    emptied = ContentReasoning(reasoning="", redacted=True)
    sent = [
        (await google_content(MagicMock(), ChatMessageAssistant(content=turn))).parts
        for turn in ([emptied, after], [after])
    ]
    assert sent[0] == sent[1]


async def test_a_call_without_an_anchor_follows_a_later_one_with_an_anchor() -> None:
    message = _gemini_output(_call_with_id(signed=True)).message
    [anchored] = message.tool_calls or []
    added = ToolCall(id="added", function="read_file", arguments={})
    message.tool_calls = [added, anchored]
    parts = (await google_content(MagicMock(), message)).parts or []
    assert [p.function_call and p.function_call.id for p in parts] == [
        "call-1",
        "added",
    ]


async def test_a_turn_that_another_provider_does_not_get_counts_no_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compaction can count one turn, and Claude rejects an empty request."""
    from inspect_ai.model import get_model, messages_from_google

    model = get_model("anthropic/claude-opus-5-6", api_key="unused", memoize=False)

    async def count_tokens(input: list[ChatMessage], *_: object) -> int:
        raise AssertionError("sent an empty request")

    monkeypatch.setattr(model.api, "count_tokens", count_tokens)
    turn = types.Content(role="model", parts=[_SIGNED_IMAGE])
    assert await model.count_tokens(await messages_from_google([turn])) == 0


async def test_an_imported_draft_image_goes_only_to_gemini() -> None:
    from inspect_ai.model import messages_from_google

    draft = types.Part(inline_data=_PNG, thought=True)
    turn = types.Content(role="model", parts=[draft, _SIGNED_IMAGE])
    imported = await messages_from_google([turn])
    assert without_gemini_only_content(imported) == []


@pytest.mark.parametrize("role", ["model", "user"])
@pytest.mark.parametrize("thought", [None, True])
@pytest.mark.parametrize("mime_type", ["image/png", "audio/wav", "application/pdf"])
async def test_an_imported_signed_file_reference_is_left_out(
    mime_type: str,
    thought: bool | None,
    role: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Inspect can't send a reference, so keeping it would fail the next request."""
    from inspect_ai.model import messages_from_google

    file = types.FileData(mime_type=mime_type, file_uri="gs://bucket/a")
    part = types.Part(file_data=file, thought=thought, thought_signature=b"file")
    imported = await messages_from_google(
        [types.Content(role=role, parts=[part, types.Part(text="Hi")])]
    )
    assert "Skipping a signed file_data reference" in caplog.text
    [message] = imported
    assert message.content == [ContentText(text="Hi")]


async def test_a_users_turn_gets_no_reasoning_from_the_models_parts() -> None:
    """A user can send Gemini's own parts back, such as an image to edit."""
    from inspect_ai.model import messages_from_google

    parts = [
        _THOUGHT,
        _SIGNED_TEXT,
        _SIGNED_IMAGE,
        _DRAFT,
        types.Part(text="Edit it"),
    ]
    [message] = await messages_from_google([types.Content(role="user", parts=parts)])
    assert isinstance(message, ChatMessageUser)
    assert not any(
        is_gemini_thought(c) for c in message.content if not isinstance(c, str)
    )
    image = types.Part(inline_data=_PNG)
    assert (await google_content(MagicMock(), message)).parts == [
        types.Part(text="Here:"),
        image,
        image,
        types.Part(text="Edit it"),
    ]


_THOUGHT = types.Part(text="Drawing.", thought=True)
_SIGNED_TEXT = types.Part(text="Here:", thought_signature=b"text")
_DRAFT = types.Part(inline_data=_PNG, thought=True)
_PLOT = types.Part(inline_data=_PNG)


def _replayed(turn: list[types.Part]) -> list[types.Part]:
    """The turn as Gemini gets it back, with the placeholder on each `_PLOT`."""
    signed = types.Part(inline_data=_PNG, thought_signature=_PLACEHOLDER)
    return [signed if part == _PLOT else part for part in turn]


@pytest.mark.parametrize(
    "parts",
    [[_SIGNED_TEXT, _SIGNED_IMAGE], [_SIGNED_TEXT]],
    ids=["text and image", "text"],
)
async def test_a_reply_embeds_a_signature_without_its_thought(
    parts: list[types.Part],
) -> None:
    """The SDK puts the embedded text in `response.text`."""
    output = _gemini_output(_THOUGHT, *parts)
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    response = types.GenerateContentResponse.model_validate(
        {"candidates": wire["candidates"]}
    )
    assert response.text and "Drawing." not in response.text

    reply = wire["candidates"][0]["content"]
    [echoed] = messages_from_google_contents([reply], None)
    assert isinstance(echoed, ChatMessageAssistant)
    assert (await google_content(MagicMock(), echoed)).parts == parts


@pytest.mark.parametrize("clear", ["none", "last", "edit", "all"])
@pytest.mark.parametrize("reader", ["import", "bridge"])
@pytest.mark.parametrize("signature", ["with text", "on its own"])
async def test_a_streamed_image_turn_keeps_its_signatures(
    signature: str, reader: str, clear: Literal["none", "last", "edit", "all"]
) -> None:
    """The SDK's chat records each chunk of a streamed turn as a content."""
    from inspect_ai.model import (
        CompactionEdit,
        GenerateConfig,
        get_model,
        messages_from_google,
    )

    text = (
        [_SIGNED_TEXT]
        if signature == "with text"
        else [types.Part(text="Here:"), types.Part(text="", thought_signature=b"text")]
    )
    chunks = [_THOUGHT, _DRAFT, *text, _SIGNED_IMAGE, types.Part(text="")]
    contents = [
        types.Content(role="user", parts=[types.Part(text="Go.")]),
        *(types.Content(role="model", parts=[chunk]) for chunk in chunks),
        types.Content(role="user", parts=[types.Part(text="Go.")]),
    ]
    messages = (
        await messages_from_google(contents)
        if reader == "import"
        else messages_from_google_contents(
            [c.model_dump(mode="json", exclude_none=True) for c in contents], None
        )
    )
    newer = ChatMessageAssistant(content=[ContentReasoning(reasoning="hmm")])
    messages += [newer, ChatMessageUser(content="Go.")]
    model = get_model(_GEMINI, api_key="unused", memoize=False)
    config = GenerateConfig()
    if clear == "edit":
        strategy = CompactionEdit(keep_thinking_turns=1)
        messages = list((await strategy.compact(model, messages, []))[0])
    else:
        config = GenerateConfig(reasoning_history=clear)
    prepared = await model._prepare_input(messages, [], None, config)

    [turn, *_] = [m for m in prepared.input if isinstance(m, ChatMessageAssistant)]
    replayed = (await google_content(MagicMock(), turn)).parts or []
    sent = [part for part in replayed if part.text != "(no content)"]
    thought = [_THOUGHT, _DRAFT] if clear == "all" else []
    assert sent == [*thought, _SIGNED_TEXT, _SIGNED_IMAGE]


@pytest.mark.parametrize("clear", ["none", "last", "edit"])
@pytest.mark.parametrize("final", [[], [_SIGNED_IMAGE]], ids=["draft only", "final"])
async def test_clearing_reasoning_removes_a_draft_image(
    final: list[types.Part], clear: Literal["none", "last", "edit"]
) -> None:
    from inspect_ai.model import CompactionEdit, GenerateConfig, get_model

    user = ChatMessageUser(content="Go.")
    newer = ChatMessageAssistant(content=[ContentReasoning(reasoning="hmm")])
    older = _gemini_output(_DRAFT, *final).message
    messages: list[ChatMessage] = [user, older, user, newer, user]
    model = get_model(_GEMINI, api_key="unused", memoize=False)
    if clear == "edit":
        strategy = CompactionEdit(keep_thinking_turns=1)
        cleared = list((await strategy.compact(model, messages, []))[0])
    else:
        config = GenerateConfig(reasoning_history=clear)
        cleared = (await model._prepare_input(messages, [], None, config)).input
    turn = cleared[1]
    assert isinstance(turn, ChatMessageAssistant)
    replayed = (await google_content(MagicMock(), turn)).parts or []
    assert [part for part in replayed if part.inline_data] == final


@pytest.mark.parametrize("reader", ["import", "bridge"])
@pytest.mark.parametrize("signed", [_SIGNED_TEXT, _SIGNED_IMAGE], ids=["text", "image"])
async def test_another_provider_gets_the_thought_before_a_signature(
    signed: types.Part, reader: str
) -> None:
    """A signature keeps the thought before it as its summary."""
    from inspect_ai.model import messages_from_google

    turn = types.Content(role="model", parts=[_THOUGHT, signed])
    wire = [turn.model_dump(mode="json", exclude_none=True)]
    [direct] = messages_from_google_contents(wire, None, for_google=False)
    read = (
        await messages_from_google([turn])
        if reader == "import"
        else messages_from_google_contents(wire, None)
    )
    [redirected] = without_gemini_only_content(read)
    assert redirected.content == direct.content
    assert ContentReasoning(reasoning="Drawing.") in redirected.content


async def test_a_call_a_filter_adds_to_an_image_reply_has_the_placeholder() -> None:
    output = _gemini_output(_SIGNED_TEXT, _SIGNED_IMAGE)
    output.message.tool_calls = [ToolCall(id="added", function="bash", arguments={})]
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    # a user message goes before a call
    [*_, echoed] = messages_from_google_contents(
        [wire["candidates"][0]["content"]], None
    )
    assert isinstance(echoed, ChatMessageAssistant)
    text, image, call = (await google_content(MagicMock(), echoed)).parts or []
    assert [text, image] == [_SIGNED_TEXT, _SIGNED_IMAGE]
    assert call.function_call and call.thought_signature == _PLACEHOLDER


@pytest.mark.parametrize("signed", ["draft", "final", "call", "none"])
def test_an_image_that_may_be_a_draft_is_not_sent(signed: str) -> None:
    """A cached reply can have a draft image stored like a final one.

    Older versions also stored the final image's signature with the thought before
    it, which can be before the draft.
    """
    image = ContentImage(image="data:image/png;base64,AAAA")
    signature = ContentReasoning(reasoning="c2ln", redacted=True)
    text = ContentText(text="Done")
    output = ModelOutput.from_content("gemini-3-pro-image", "")
    if signed == "draft":
        output.message.content = [signature, image, image, text]
    elif signed == "final":
        output.message.content = [image, signature, image, text]
    elif signed == "none":
        output.message.content = [image, text]
    else:
        signature.internal = {"gemini_function_call_id": "c1"}
        output.message.content = [image, text, signature]
        output.message.tool_calls = [ToolCall(id="c1", function="bash", arguments={})]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    parts = response["candidates"][0]["content"]["parts"]
    assert not any("inlineData" in part for part in parts)
    assert response["text"] == "Done"


@pytest.mark.parametrize("bridged", [True, False])
@pytest.mark.parametrize(
    "turn",
    [
        [_CODE, _CODE_RESULT, _PLOT, _SIGNED_TEXT],
        [_CODE, _CODE_RESULT, _SIGNED_TEXT, _PLOT],
        [_SIGNED_TEXT, _PLOT],
    ],
    ids=["plot from code", "plot from code last", "image"],
)
async def test_an_image_gemini_did_not_sign_has_the_placeholder(
    turn: list[types.Part], bridged: bool
) -> None:
    """Gemini 3's image models reject the image without it, and others accept both."""
    output = _gemini_output(*turn)
    if bridged:
        wire = gemini_response_from_output(output, "model", from_gemini=True)
        replayed = await _echoed_to_gemini(wire["candidates"][0]["content"])
    else:
        replayed = (await google_content(MagicMock(), output.message)).parts or []
    assert replayed == _replayed(turn)


def test_a_call_keeps_its_tag_when_a_filter_removes_the_image() -> None:
    """The tag has the call's signature, for a client that drops it from the call."""
    output = _gemini_output(_SIGNED_IMAGE, _call_with_id(signed=True))
    assert isinstance(output.message.content, list)
    output.message.content = [
        c for c in output.message.content if not isinstance(c, ContentImage)
    ]
    response = gemini_response_from_output(output, "model", from_gemini=True)
    tag, call = response["candidates"][0]["content"]["parts"]
    assert tag["text"].startswith("<think") and "functionCall" in call


async def test_gemini_cli_joins_no_tag_to_a_signed_text_beside_every_part() -> None:
    call = _call_with_id(signed=True)
    turn = [_SIGNED_TEXT, _SIGNED_IMAGE, _SIGNED_TEXT, call, _SIGNED_TEXT]
    wire = gemini_response_from_output(_gemini_output(*turn), "model", from_gemini=True)
    echoed = _gemini_cli_merged(wire["candidates"][0]["content"])
    assert await _echoed_to_gemini(echoed) == turn


async def test_gemini_cli_joins_no_tag_to_a_signed_text() -> None:
    call = _call_with_id(signed=True)
    output = _gemini_output(_SIGNED_IMAGE, _SIGNED_TEXT, types.Part(text=" Hi"), call)
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    echoed = _gemini_cli_merged(wire["candidates"][0]["content"])
    joined = types.Part(text="Here: Hi", thought_signature=b"text")
    assert await _echoed_to_gemini(echoed) == [_SIGNED_IMAGE, joined, call]


_OTHER_PNG = types.Blob(mime_type="image/png", data=b"other")
_LITERAL_TAG = "The literal tag is <think>example</think>."


@pytest.mark.parametrize("client", ["sdk", "cli"])
@pytest.mark.parametrize("for_google", [True, False])
@pytest.mark.parametrize("prefix_at", [None, 0, 1])
async def test_a_think_tag_in_signed_text_is_text(
    prefix_at: int | None, for_google: bool, client: str
) -> None:
    """The bridge signs no text that has its own tag, and a filter can add text.

    Gemini CLI joins the texts with only the first one's signature.
    """
    caption = types.Part(text=_LITERAL_TAG, thought_signature=b"text")
    output = _gemini_output(caption, _SIGNED_IMAGE)
    prefix = "" if prefix_at is None else "Prefix. "
    if prefix_at is not None:
        # before the caption's signature, or between it and the caption
        assert isinstance(output.message.content, list)
        output.message.content.insert(prefix_at, ContentText(text=prefix))
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    content = wire["candidates"][0]["content"]
    if client == "cli":
        content = _gemini_cli_merged(content)
    if for_google:
        joined = types.Part(text=prefix + _LITERAL_TAG, thought_signature=b"text")
        assert await _echoed_to_gemini(content) == [joined, _SIGNED_IMAGE]
    else:
        [echoed] = messages_from_google_contents([content], None, for_google=False)
        assert echoed.content == [ContentText(text=prefix + _LITERAL_TAG)]


@pytest.mark.parametrize("client", ["sdk", "cli"])
@pytest.mark.parametrize("call", [None, "signed", "unsigned"])
@pytest.mark.parametrize("caption_at", ["first", "after image", "last"])
@pytest.mark.parametrize("attributes", ["", ' redacted="true"'])
async def test_a_think_tag_in_text_beside_a_signed_image_is_text(
    attributes: str, caption_at: str, call: str | None, client: str
) -> None:
    """A response filter can add an unsigned caption that has a literal tag."""
    caption = types.Part(text=f"A <think{attributes}>example</think>.")
    calls = [_call_with_id(signed=call == "signed")] if call else []
    output = _gemini_output(_SIGNED_IMAGE, *calls)
    assert isinstance(output.message.content, list)
    [image] = [
        i for i, c in enumerate(output.message.content) if isinstance(c, ContentImage)
    ]
    at = {"first": 0, "after image": image + 1, "last": len(output.message.content)}
    output.message.content.insert(at[caption_at], ContentText(text=caption.text or ""))
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    content = wire["candidates"][0]["content"]
    if client == "cli":
        content = _gemini_cli_merged(content)
    replayed = await _echoed_to_gemini(content)
    assert [part.text for part in replayed if part.text] == [caption.text]
    others = [part for part in replayed if not part.text]
    if call == "unsigned":
        assert others[0] == _SIGNED_IMAGE and others[1].function_call
    else:
        assert others == [_SIGNED_IMAGE, *calls]


async def test_a_removed_texts_signature_is_not_joined_to_another_text() -> None:
    """A response filter can remove a text and leave its signature."""
    end = types.Part(text="End.", thought_signature=b"end")
    output = _gemini_output(_SIGNED_IMAGE, _SIGNED_TEXT, _THOUGHT, end)
    assert isinstance(output.message.content, list)
    assert output.message.content.pop() == ContentText(text="End.")
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    echoed = _gemini_cli_merged(wire["candidates"][0]["content"])
    assert await _echoed_to_gemini(echoed) == [_SIGNED_IMAGE, _SIGNED_TEXT]


@pytest.mark.parametrize("cached", [False, True])
async def test_a_hook_can_add_a_gemini_turn_to_another_providers_request(
    cached: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider and the cache get what they get if the caller adds the turn."""
    from inspect_ai.hooks import _hooks
    from inspect_ai.model import get_model, messages_from_google

    monkeypatch.setenv("INSPECT_CACHE_DIR", str(tmp_path))
    turn = types.Content(
        role="model", parts=[_SIGNED_TEXT, _SIGNED_IMAGE, *_GEMINI_SEARCH]
    )
    imported = await messages_from_google([turn])
    user = ChatMessageUser(content="Go.")

    async def add_turn(*, input: list[ChatMessage], **_: object) -> None:
        if len(input) == 1:
            input[:0] = imported

    received: list[list[ChatMessage]] = []

    async def generate(input: list[ChatMessage], **_: object) -> ModelOutput:
        received.append(list(input))
        return ModelOutput.from_content("model", "ok")

    model = get_model("mockllm/model", memoize=False)
    monkeypatch.setattr(model.api, "generate", generate)
    await model.generate([*imported, user], cache=cached)
    monkeypatch.setattr(_hooks, "emit_before_model_generate", add_turn)
    output = await model.generate([user], cache=cached)
    if cached:
        assert len(received) == 1 and output.completion == "ok"
    else:
        direct, hooked = received
        assert [m.content for m in hooked] == [m.content for m in direct]
        assert hooked[0].content == [ContentText(text="Here:")]


@pytest.mark.parametrize("reader", ["import", "bridge"])
async def test_an_unsigned_calls_place_is_not_the_last_reasoning(reader: str) -> None:
    """`last` keeps the reasoning of the last turn that has some."""
    from inspect_ai.model import GenerateConfig, get_model, messages_from_google

    result = types.Part(
        function_response=types.FunctionResponse(
            name="read_file", response={"output": "ok"}
        )
    )
    turns = [
        types.Content(role="user", parts=[types.Part(text="Go.")]),
        types.Content(role="model", parts=[_THOUGHT, _read_part("a.txt", signed=True)]),
        types.Content(role="user", parts=[result]),
        types.Content(role="model", parts=[*_GEMINI_SEARCH, _read_part("b.txt")]),
        types.Content(role="user", parts=[result]),
    ]
    history = (
        await messages_from_google(turns)
        if reader == "import"
        else messages_from_google_contents(
            [turn.model_dump(mode="json", exclude_none=True) for turn in turns], None
        )
    )
    model = get_model(_GEMINI, api_key="unused", memoize=False)
    config = GenerateConfig(reasoning_history="last")
    prepared = await model._prepare_input(history, [], None, config)
    assert [m.content for m in prepared.input] == [m.content for m in history]


async def test_last_leaves_an_unsigned_calls_place_out_for_another_provider() -> None:
    from inspect_ai.model import GenerateConfig, get_model

    message = _gemini_output(_read_part()).message
    assert [type(c) for c in message.content] == [ContentReasoning]
    model = get_model("mockllm/model", memoize=False)
    config = GenerateConfig(reasoning_history="last")
    prepared = await model._prepare_input([message], [], None, config)
    assert prepared.input[0].content == []


@pytest.mark.parametrize("client", ["sdk", "cli"])
@pytest.mark.parametrize("label_at", [0, 1], ids=["first", "before the image"])
@pytest.mark.parametrize(
    "before",
    [[], [_call_with_id(signed=True)], _GEMINI_SEARCH, [_CODE, _CODE_RESULT]],
    ids=["", "call", "search", "code"],
)
async def test_gemini_takes_an_image_reply_a_filter_adds_text_to(
    before: list[types.Part], label_at: int, client: str
) -> None:
    """Gemini rejects the turn if the image or the first text before it is unsigned."""
    output = _gemini_output(*before, _SIGNED_IMAGE)
    assert isinstance(output.message.content, list)
    label_at += len(output.message.content) - 2
    output.message.content.insert(label_at, ContentText(text=_LITERAL_TAG))
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    content = wire["candidates"][0]["content"]
    if client == "cli":
        content = _gemini_cli_merged(content)
    label = types.Part(text=_LITERAL_TAG, thought_signature=_PLACEHOLDER)
    assert await _echoed_to_gemini(content) == [*before, label, _SIGNED_IMAGE]


@pytest.mark.parametrize(
    "turn,signature",
    [
        ([_SIGNED_IMAGE, types.Part(text="Hi")], None),
        ([_SIGNED_IMAGE, types.Part(text="Hi"), _SIGNED_IMAGE], _PLACEHOLDER),
        ([types.Part(text="Hi"), types.Part(inline_data=_PNG)], _PLACEHOLDER),
    ],
    ids=["after", "between", "before an unsigned image"],
)
async def test_only_text_before_an_image_that_needs_a_signature_has_the_placeholder(
    turn: list[types.Part], signature: bytes | None
) -> None:
    parts = (await google_content(MagicMock(), _gemini_output(*turn).message)).parts
    assert [p.thought_signature for p in parts or [] if p.text] == [signature]


def test_a_signed_image_is_not_sent_if_a_filter_removes_its_signature() -> None:
    """Gemini rejects the image without it."""
    output = _gemini_output(_SIGNED_TEXT, _SIGNED_IMAGE)
    assert isinstance(output.message.content, list)
    output.message.content = [
        c for c in output.message.content if not isinstance(c, ContentReasoning)
    ]
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    assert wire["candidates"][0]["content"]["parts"] == [{"text": "Here:"}]


@pytest.mark.parametrize("reader", ["import", "bridge"])
@pytest.mark.parametrize("clear", ["all", "none", "last", "edit"])
@pytest.mark.parametrize(
    "rest",
    [
        [types.Part(text="tail")],
        [types.Part(text="tail", thought_signature=b"tail")],
        [types.Part(text="tail"), types.Part(inline_data=_PNG)],
    ],
    ids=["text", "signed text", "text, unsigned image"],
)
async def test_a_signature_goes_with_the_image_a_request_filter_removes(
    rest: list[types.Part], clear: Literal["all", "none", "last", "edit"], reader: str
) -> None:
    from inspect_ai.model import messages_from_google

    turn = types.Content(role="model", parts=[_SIGNED_IMAGE, *rest])
    [older] = (
        await messages_from_google([turn])
        if reader == "import"
        else messages_from_google_contents(
            [turn.model_dump(mode="json", exclude_none=True)], None
        )
    )
    assert isinstance(older, ChatMessageAssistant)
    assert isinstance(older.content, list)
    del older.content[1]  # the signed image
    replayed = await _with_old_reasoning_cleared(older, clear)
    if clear != "all":
        rest = [p.model_copy(update={"thought_signature": None}) for p in rest]
    if any(p.inline_data for p in rest):
        rest = [p.model_copy(update={"thought_signature": _PLACEHOLDER}) for p in rest]
    assert (await google_content(MagicMock(), replayed)).parts == rest


@pytest.mark.parametrize(
    "rest",
    [
        [types.Part(text="Hi")],
        [_CODE, _CODE_RESULT, _PLOT],
        [_CODE, _CODE_RESULT, _SIGNED_TEXT, _SIGNED_IMAGE],
    ],
    ids=["text", "plot", "code"],
)
async def test_a_removed_images_signature_goes_on_no_other_part(
    rest: list[types.Part],
) -> None:
    """A response filter can remove an image and leave its signature."""
    removed = types.Part(inline_data=_OTHER_PNG, thought_signature=b"removed")
    output = _gemini_output(removed, *rest)
    assert isinstance(output.message.content, list)
    first = next(
        i for i, c in enumerate(output.message.content) if isinstance(c, ContentImage)
    )
    del output.message.content[first]
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    [echoed] = messages_from_google_contents([wire["candidates"][0]["content"]], None)
    assert isinstance(echoed, ChatMessageAssistant)
    replayed = (await google_content(MagicMock(), echoed)).parts
    assert replayed == _replayed(rest)


async def test_signed_audio_that_is_not_sent_signs_no_text() -> None:
    wav = types.Blob(mime_type="audio/wav", data=b"RIFF")
    audio = types.Part(inline_data=wav, thought_signature=b"audio")
    output = _gemini_output(audio, types.Part(text="Hi"))
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    assert wire["candidates"][0]["content"]["parts"] == [{"text": "Hi"}]


async def test_text_added_before_a_draft_is_signed() -> None:
    message = _gemini_output(_THOUGHT, _DRAFT, _SIGNED_IMAGE).message
    assert isinstance(message.content, list)
    message.content.insert(0, ContentText(text="Prefix."))
    [prefix, *_, image] = (await google_content(MagicMock(), message)).parts or []
    assert prefix == types.Part(text="Prefix.", thought_signature=_PLACEHOLDER)
    assert image == _SIGNED_IMAGE


def test_the_replys_text_has_a_signed_caption_that_starts_with_a_tag() -> None:
    caption = types.Part(text="<think> is a tag.", thought_signature=b"text")
    output = _gemini_output(caption, _SIGNED_IMAGE)
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    assert wire["text"] == caption.text


@pytest.mark.parametrize("vertexai", [True, False])
@pytest.mark.parametrize("clear", ["all", "none"])
async def test_signed_audio_keeps_its_signature_on_replay(
    clear: Literal["all", "none"], vertexai: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.model import GenerateConfig, get_model, messages_from_google
    from inspect_ai.model._providers import google

    async def uploaded(*_: object) -> types.File:
        return types.File(uri="https://example.com/a.wav", mime_type="audio/wav")

    monkeypatch.setattr(google, "_upload_file", uploaded)
    wav = types.Blob(mime_type="audio/wav", data=b"RIFF")
    part = types.Part(inline_data=wav, thought_signature=b"media")
    turn = types.Content(role="model", parts=[_SIGNED_TEXT, part])
    messages = await messages_from_google([turn])
    model = get_model(_GEMINI, api_key="unused", memoize=False)
    config = GenerateConfig(reasoning_history=clear)
    prepared = await model._prepare_input(messages, [], None, config)
    [replayed] = [m for m in prepared.input if isinstance(m, ChatMessageAssistant)]
    client = MagicMock(vertexai=vertexai)
    parts = (await google_content(client, replayed)).parts or []
    assert [p.thought_signature for p in parts] == [b"text", b"media"]
    assert bool(parts[1].inline_data) == vertexai


async def test_a_removed_images_signature_goes_on_no_draft() -> None:
    message = _gemini_output(_SIGNED_IMAGE, _DRAFT, _SIGNED_IMAGE).message
    assert isinstance(message.content, list)
    del message.content[1]
    replayed = (await google_content(MagicMock(), message)).parts
    assert replayed == [_DRAFT, _SIGNED_IMAGE]


@pytest.mark.parametrize("calls_first", [True, False])
@pytest.mark.parametrize("keeps_image", [True, False])
async def test_a_call_beside_an_image_gets_its_signature_from_the_tag(
    keeps_image: bool, calls_first: bool
) -> None:
    """Some clients drop signatures, or build the history from text and calls."""
    call = _call_with_id(signed=True)
    output = _gemini_output(_SIGNED_IMAGE, call)
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    content = wire["candidates"][0]["content"]
    for part in content["parts"]:
        part.pop("thoughtSignature", None)
    if not keeps_image:
        content["parts"] = [p for p in content["parts"] if "inlineData" not in p]
    if calls_first:
        content["parts"].reverse()
    *rest, last = await _echoed_to_gemini(content)
    assert last == call
    image = types.Part(inline_data=_PNG, thought_signature=_PLACEHOLDER)
    assert rest == ([image] if keeps_image else [])


@pytest.mark.parametrize("calls_first", [True, False])
@pytest.mark.parametrize(
    "order",
    [
        [_SIGNED_TEXT, _SIGNED_IMAGE, _call_with_id(signed=True)],
        [_SIGNED_IMAGE, _SIGNED_TEXT, _call_with_id(signed=True)],
        [_SIGNED_TEXT, _call_with_id(signed=True), _SIGNED_IMAGE],
        [_SIGNED_TEXT, _call_with_id(signed=True), _SIGNED_TEXT, _SIGNED_IMAGE],
        [_SIGNED_IMAGE, _SIGNED_TEXT, _call_with_id(signed=True), _SIGNED_TEXT],
    ],
    ids=[
        "text, image, call",
        "image, text, call",
        "text, call, image",
        "text, call, text, image",
        "image, text, call, text",
    ],
)
async def test_a_turn_rebuilt_from_text_and_calls_has_a_signed_call(
    order: list[types.Part], calls_first: bool
) -> None:
    """The SDK's `response.text` and `response.function_calls` have no signatures."""
    output = _gemini_output(*order)
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    # Gemini CLI gets the turn back whole
    content = wire["candidates"][0]["content"]
    assert await _echoed_to_gemini(_gemini_cli_merged(content)) == order

    del wire["text"]  # not in the SDK's model
    response = types.GenerateContentResponse.model_validate(wire)
    parts = [
        types.Part(text=response.text),
        *(types.Part(function_call=call) for call in response.function_calls or []),
    ]
    rebuilt = types.Content(role="model", parts=parts[::-1] if calls_first else parts)
    text, call = await _echoed_to_gemini(
        rebuilt.model_dump(mode="json", exclude_none=True)
    )
    assert text.text == "Here:" * order.count(_SIGNED_TEXT)
    assert call == _call_with_id(signed=True)


@pytest.mark.parametrize("client", ["sdk", "cli"])
@pytest.mark.parametrize(
    "order", ["call, image, text, call", "call, call, text, image"]
)
async def test_a_turn_whose_image_a_filter_removes_ends_in_its_calls(
    order: str, client: str
) -> None:
    """Gemini rejects calls that a caption separates, and a signed caption after them."""
    first = _call_with_id(signed=True)
    second = types.Part(
        function_call=types.FunctionCall(id="call-2", name="draw", args={}),
        thought_signature=b"call 2",
    )
    calls = iter([first, second])
    parts = {"image": _SIGNED_IMAGE, "text": _SIGNED_TEXT}
    output = _gemini_output(
        *(next(calls) if p == "call" else parts[p] for p in order.split(", "))
    )
    assert isinstance(output.message.content, list)
    output.message.content = [
        c for c in output.message.content if not isinstance(c, ContentImage)
    ]
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    content = wire["candidates"][0]["content"]
    if client == "cli":
        content = _gemini_cli_merged(content)
    assert await _echoed_to_gemini(content) == [
        types.Part(text="Here:"),
        first,
        types.Part(function_call=second.function_call),
    ]


async def test_a_removed_texts_signature_stays_off_a_text_beside_signed_audio() -> None:
    audio = types.Part(
        inline_data=types.Blob(mime_type="audio/wav", data=b"RIFF"),
        thought_signature=b"audio",
    )
    removed = types.Part(text="Bye", thought_signature=b"bye")
    output = _gemini_output(audio, _SIGNED_TEXT, removed)
    assert isinstance(output.message.content, list)
    output.message.content = [
        c for c in output.message.content if getattr(c, "text", None) != "Bye"
    ]
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    content = _gemini_cli_merged(wire["candidates"][0]["content"])
    assert await _echoed_to_gemini(content) == [_SIGNED_TEXT]


async def test_a_call_a_client_adds_does_not_take_another_calls_signature() -> None:
    turn = [_SIGNED_IMAGE, _call_with_id(signed=True)]
    wire = gemini_response_from_output(_gemini_output(*turn), "model", from_gemini=True)
    content = wire["candidates"][0]["content"]
    assert await _echoed_to_gemini(content) == turn
    added = _read_part("b.txt")
    content["parts"].insert(0, added.model_dump(mode="json", exclude_none=True))
    first, *rest = await _echoed_to_gemini(content)
    assert first.function_call and first.thought_signature == _PLACEHOLDER
    assert rest == turn


@pytest.mark.parametrize("key", ["parametersJsonSchema", "parameters_json_schema"])
def test_google_bridge_keeps_json_schema_parameters_as_sent(key: str) -> None:
    from inspect_ai.agent._bridge.google_api_impl import tools_from_google_tools

    schema = {
        "type": "object",
        "properties": {
            "unit": {"type": "string", "enum": ["Celsius"], "default": "Celsius"},
            "place": {"$ref": "#/$defs/Place"},
        },
        "required": ["place"],
        "additionalProperties": False,
        "$defs": {"Place": {"type": "object", "minProperties": 1}},
    }
    tools = tools_from_google_tools(
        [{"functionDeclarations": [{"name": "weather", key: schema}]}],
        web_search_providers=None,
        code_execution_providers=None,
    )
    assert len(tools) == 1
    assert isinstance(tools[0], ToolInfo)
    assert tools[0].parameters.model_dump(exclude_none=True) == schema


@pytest.mark.parametrize("client", ["sdk", "cli"])
@pytest.mark.parametrize("edit", ["insert", "append", "replace"])
async def test_an_image_a_filter_adds_to_a_reply_has_no_signature(
    edit: str, client: str
) -> None:
    """The client gets only the images that Gemini signed."""
    output = _gemini_output(_SIGNED_TEXT, _SIGNED_IMAGE)
    _add_image(output.message, edit)
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    content = wire["candidates"][0]["content"]
    if client == "cli":
        content = _gemini_cli_merged(content)
    image = [] if edit == "replace" else [_SIGNED_IMAGE]
    assert await _echoed_to_gemini(content) == [_SIGNED_TEXT, *image]


@pytest.mark.parametrize("reader", ["provider", "import", "bridge"])
@pytest.mark.parametrize("clear", ["all", "none", "last", "edit"])
@pytest.mark.parametrize("edit", ["insert", "append", "replace"])
async def test_an_image_a_filter_adds_to_a_history_has_the_placeholder_signature(
    edit: str, clear: Literal["all", "none", "last", "edit"], reader: str
) -> None:
    """Gemini rejects the turn if an image in it is unsigned."""
    from inspect_ai.model import (
        CompactionEdit,
        GenerateConfig,
        get_model,
    )

    older = await _read_turn(reader, _SIGNED_TEXT, _SIGNED_IMAGE)
    _add_image(older, edit)

    user = ChatMessageUser(content="Go.")
    newer = ChatMessageAssistant(content=[ContentReasoning(reasoning="hmm")])
    messages: list[ChatMessage] = [user, older, user, newer, user]
    model = get_model(_GEMINI, api_key="unused", memoize=False)
    if clear == "edit":
        strategy = CompactionEdit(keep_thinking_turns=1)
        messages = list((await strategy.compact(model, messages, []))[0])
    else:
        config = GenerateConfig(reasoning_history=clear)
        messages = (await model._prepare_input(messages, [], None, config)).input
    replayed = messages[1]
    assert isinstance(replayed, ChatMessageAssistant)

    added = types.Part(inline_data=_OTHER_PNG, thought_signature=_PLACEHOLDER)
    images = {
        "insert": [added, _SIGNED_IMAGE],
        "append": [_SIGNED_IMAGE, added],
        "replace": [added],
    }[edit]
    parts = (await google_content(MagicMock(), replayed)).parts
    assert parts == [_SIGNED_TEXT, *images]


@pytest.mark.parametrize("reader", ["import", "bridge"])
@pytest.mark.parametrize("at_end", [True, False])
@pytest.mark.parametrize(
    "turn",
    [
        [_SIGNED_TEXT, _SIGNED_IMAGE],
        [_SIGNED_TEXT],
        [_call_with_id(signed=True)],
        _GEMINI_SEARCH,
    ],
    ids=["text, image", "text", "call", "search"],
)
async def test_an_image_a_client_adds_to_its_history_has_the_placeholder_signature(
    turn: list[types.Part], at_end: bool, reader: str
) -> None:
    """Gemini's image models reject an unsigned image in a model turn."""
    history = turn
    if reader == "bridge":
        output = _gemini_output(*turn)
        wire = gemini_response_from_output(output, "model", from_gemini=True)
        content = types.Content.model_validate(wire["candidates"][0]["content"])
        history = content.parts or []
    new = types.Part(inline_data=_OTHER_PNG)
    edited = [*history, new] if at_end else [new, *history]
    message = await _read_turn(reader, *edited)
    parts = (await google_content(MagicMock(), message)).parts or []
    added = types.Part(inline_data=_OTHER_PNG, thought_signature=_PLACEHOLDER)
    assert parts.count(added) == 1
    assert [part for part in parts if part != added] == turn


async def test_an_image_a_client_adds_before_a_caption_does_not_take_its_signature() -> (
    None
):
    wire = gemini_response_from_output(
        _gemini_output(_SIGNED_TEXT), "model", from_gemini=True
    )
    [tag, caption] = wire["candidates"][0]["content"]["parts"]
    new = types.Part(inline_data=_OTHER_PNG).model_dump(mode="json", exclude_none=True)
    echoed = await _echoed_to_gemini({"role": "model", "parts": [tag, new, caption]})
    added = types.Part(inline_data=_OTHER_PNG, thought_signature=_PLACEHOLDER)
    assert echoed == [added, _SIGNED_TEXT]


@pytest.mark.parametrize("reader", ["import", "bridge"])
async def test_an_identical_image_a_client_adds_takes_no_signature(reader: str) -> None:
    message = await _read_turn(reader, _IMAGE_A, _IMAGE_B, types.Part(inline_data=_PNG))
    assert isinstance(message.content, list)
    del message.content[1]  # the first image, but not its signature
    parts = (await google_content(MagicMock(), message)).parts or []
    assert [p.thought_signature for p in parts] == [b"B", _PLACEHOLDER]


@pytest.mark.parametrize("bridged", [True, False])
async def test_an_image_a_filter_removes_the_signature_of_has_the_placeholder(
    bridged: bool,
) -> None:
    """Gemini rejects an unsigned image, even if nothing else is signed."""
    output = _gemini_output(_SIGNED_TEXT, _SIGNED_IMAGE)
    message = output.message
    if bridged:
        response = gemini_response_from_output(output, "model", from_gemini=True)
        turn = response["candidates"][0]["content"]
        [read] = messages_from_google_contents([turn], None)
        assert isinstance(read, ChatMessageAssistant)
        message = read
    assert isinstance(message.content, list)
    message.content = [
        c for c in message.content if not isinstance(c, ContentReasoning)
    ]
    replayed = (await google_content(MagicMock(), message)).parts or []
    assert [p.thought_signature for p in replayed] == [_PLACEHOLDER, _PLACEHOLDER]


_IMAGE_A = types.Part(inline_data=_PNG, thought_signature=b"A")
_IMAGE_B = types.Part(inline_data=_PNG, thought_signature=b"B")
_IMAGE_C = types.Part(inline_data=_OTHER_PNG, thought_signature=b"C")


async def _with_old_reasoning_cleared(
    older: ChatMessageAssistant, clear: Literal["all", "none", "last", "edit"]
) -> ChatMessageAssistant:
    """The turn as Gemini gets it when a newer one has reasoning."""
    from inspect_ai.model import CompactionEdit, GenerateConfig, get_model

    user = ChatMessageUser(content="Go.")
    newer = ChatMessageAssistant(content=[ContentReasoning(reasoning="hmm")])
    results: list[ChatMessage] = [
        ChatMessageTool(content="ok", tool_call_id=call.id, function=call.function)
        for call in older.tool_calls or []
    ]
    messages: list[ChatMessage] = [user, older, *results, user, newer, user]
    model = get_model(_GEMINI, api_key="unused", memoize=False)
    if clear == "edit":
        strategy = CompactionEdit(keep_thinking_turns=1)
        messages = list((await strategy.compact(model, messages, []))[0])
    else:
        config = GenerateConfig(reasoning_history=clear)
        messages = (await model._prepare_input(messages, [], None, config)).input
    replayed = messages[1]
    assert isinstance(replayed, ChatMessageAssistant)
    return replayed


async def _read_turn(reader: str, *parts: types.Part) -> ChatMessageAssistant:
    """The model turn as the provider, an import or the bridge reads it."""
    from inspect_ai.model import messages_from_google

    turn = types.Content(role="model", parts=list(parts))
    message: ChatMessage
    if reader == "provider":
        message = _gemini_output(*parts).message
    elif reader == "import":
        [message] = await messages_from_google([turn])
    else:
        wire = turn.model_dump(mode="json", exclude_none=True)
        handed = frozenset({"read_file"})
        [*_, message] = messages_from_google_contents(
            [wire], None, handed=lambda _: handed
        )
    assert isinstance(message, ChatMessageAssistant)
    return message


@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("reader", ["provider", "import", "bridge", "reply"])
@pytest.mark.parametrize(
    "turn,edit,expected",
    [
        ([_IMAGE_A, _IMAGE_B], "remove first", [b"B"]),
        ([_IMAGE_A, _IMAGE_B], "remove last", [b"A"]),
        ([_IMAGE_C, _IMAGE_A], "copy last over first", [_PLACEHOLDER, b"A"]),
        ([_IMAGE_A, _IMAGE_B], "remove first, separate", [_PLACEHOLDER]),
        ([_IMAGE_A, _IMAGE_B], "move images last", [b"A", b"B"]),
        (
            [_IMAGE_C, _IMAGE_A],
            "copy last after, separate",
            [b"C", *[_PLACEHOLDER] * 2],
        ),
    ],
)
async def test_identical_images_keep_their_own_signatures(
    turn: list[types.Part], edit: str, expected: list[bytes], reader: str, clear: bool
) -> None:
    output = _gemini_output(*turn)
    message = output.message if reader == "reply" else await _read_turn(reader, *turn)
    assert isinstance(message.content, list)
    first, last = (
        i for i, c in enumerate(message.content) if isinstance(c, ContentImage)
    )
    copied = message.content[last]
    assert isinstance(copied, ContentImage)
    if edit.startswith("copy last after"):
        message.content.append(ContentImage(image=copied.image))
    if edit == "move images last":
        message.content.sort(key=lambda c: isinstance(c, ContentImage))
    if edit.endswith("separate"):
        message.content.insert(last, ContentText(text="Added."))
    if edit == "copy last over first":
        message.content[first] = ContentImage(image=copied.image)
    if edit.startswith("remove"):
        del message.content[last if edit == "remove last" else first]
    if clear:
        message.content = without_reasoning(message.content)
    if reader == "reply":
        response = gemini_response_from_output(output, "model", from_gemini=True)
        parts = await _echoed_to_gemini(response["candidates"][0]["content"])
        # the client doesn't get an image without its signature
        expected = [signature for signature in expected if signature != _PLACEHOLDER]
    else:
        parts = (await google_content(MagicMock(), message)).parts or []
    assert [p.thought_signature for p in parts if p.inline_data] == expected


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("reader", ["provider", "import", "bridge", "reply"])
async def test_a_caption_keeps_its_signature_if_a_filter_adds_an_image_before_it(
    reader: str, count: int
) -> None:
    turn = [_SIGNED_TEXT, _SIGNED_IMAGE, _call_with_id(signed=True)]
    output = _gemini_output(*turn)
    message = output.message if reader == "reply" else await _read_turn(reader, *turn)
    assert isinstance(message.content, list)
    index = next(i for i, c in enumerate(message.content) if isinstance(c, ContentText))
    data = base64.b64encode(b"other").decode()
    image = ContentImage(image=f"data:image/png;base64,{data}")
    message.content[index:index] = [image] * count
    if reader == "reply":
        response = gemini_response_from_output(output, "model", from_gemini=True)
        assert await _echoed_to_gemini(response["candidates"][0]["content"]) == turn
    else:
        added = types.Part(inline_data=_OTHER_PNG, thought_signature=_PLACEHOLDER)
        parts = (await google_content(MagicMock(), message)).parts
        assert parts == [*[added] * count, *turn]


@pytest.mark.parametrize("reader", ["provider", "import", "bridge", "reply"])
@pytest.mark.parametrize(
    "turn",
    [
        [_CODE, _CODE_RESULT, _PLOT, _SIGNED_TEXT, _SIGNED_IMAGE],
        [_CODE, _CODE_RESULT, _PLOT, _SIGNED_TEXT],
        [_DRAFT, _SIGNED_TEXT, _SIGNED_IMAGE],
        [_SIGNED_IMAGE, _SIGNED_TEXT],
    ],
    ids=["plot", "plot, no signed image", "draft", "signed"],
)
async def test_a_caption_keeps_its_signature_if_a_filter_puts_an_image_by_it(
    turn: list[types.Part], reader: str
) -> None:
    """The first image goes between the caption and its signature."""
    output = _gemini_output(*turn)
    message = output.message if reader == "reply" else await _read_turn(reader, *turn)
    assert isinstance(message.content, list)
    image = next(c for c in message.content if isinstance(c, ContentImage))
    message.content = [c for c in message.content if c is not image]
    index = next(i for i, c in enumerate(message.content) if isinstance(c, ContentText))
    message.content.insert(index, image)
    if reader == "reply":
        response = gemini_response_from_output(output, "model", from_gemini=True)
        parts = await _echoed_to_gemini(response["candidates"][0]["content"])
        # the client doesn't get a draft
        turn = [part for part in turn if part is not _DRAFT]
    else:
        parts = (await google_content(MagicMock(), message)).parts or []
    assert parts == _replayed(turn)


@pytest.mark.parametrize("copied", [True, False])
@pytest.mark.parametrize("reader", ["provider", "import", "bridge", "reply"])
async def test_an_image_that_replaces_an_unsigned_one_has_the_placeholder(
    reader: str, copied: bool
) -> None:
    turn = [_CODE, _CODE_RESULT, _PLOT, _PLOT, types.Part(text="Done.")]
    output = _gemini_output(*turn)
    message = output.message if reader == "reply" else await _read_turn(reader, *turn)
    assert isinstance(message.content, list)
    index = next(
        i for i, c in enumerate(message.content) if isinstance(c, ContentImage)
    )
    other = f"data:image/png;base64,{base64.b64encode(b'other').decode()}"
    message.content[index] = (
        message.content[index].model_copy(update={"image": other})
        if copied
        else ContentImage(image=other)
    )
    replaced = [types.Part(inline_data=_OTHER_PNG, thought_signature=_PLACEHOLDER)]
    if reader == "reply":
        response = gemini_response_from_output(output, "model", from_gemini=True)
        parts = await _echoed_to_gemini(response["candidates"][0]["content"])
        # the client gets only what Gemini sent
        replaced = []
    else:
        parts = (await google_content(MagicMock(), message)).parts or []
    assert parts == [*turn[:2], *replaced, *_replayed(turn[3:])]


@pytest.mark.parametrize("order", ["same", "reversed", "swapped pairs"])
@pytest.mark.parametrize("reader", ["replay", "reply"])
async def test_placing_many_calls_beside_an_image_is_linear(
    reader: str, order: str
) -> None:
    """The bridge places calls on the event loop all samples share."""
    reads = 0

    class CountedCall(ToolCall):
        def __getattribute__(self, name: str) -> Any:
            nonlocal reads
            reads += name == "id"
            return super().__getattribute__(name)

    async def work(n: int) -> int:
        nonlocal reads
        calls = [_call_with_id(signed=True) for _ in range(n)]
        for i, call in enumerate(calls):
            assert call.function_call
            call.function_call.id = f"call-{i}"
        output = _gemini_output(_SIGNED_IMAGE, *calls)
        tool_calls: list[ToolCall] = [
            CountedCall(id=call.id, function=call.function, arguments=call.arguments)
            for call in output.message.tool_calls or []
        ]
        if order == "reversed":
            tool_calls.reverse()
        elif order == "swapped pairs":
            tool_calls = [tool_calls[i ^ 1] for i in range(n)]
        output.message.tool_calls = tool_calls
        reads = 0
        if reader == "reply":
            response = gemini_response_from_output(output, "model", from_gemini=True)
            replied = response["candidates"][0]["content"]["parts"]
            assert sum("functionCall" in part for part in replied) == n
        else:
            parts = (await google_content(MagicMock(), output.message)).parts
            assert parts == [_SIGNED_IMAGE, *calls]
        return reads

    small, large = await work(16), await work(128)
    assert small > 0
    # linear is 8x; looking through the calls already placed is 64x
    assert large <= 12 * small, (small, large)


@pytest.mark.parametrize(
    "before",
    [[_THOUGHT, _DRAFT], [_call_with_id(signed=True), _SIGNED_IMAGE]],
    ids=["thought", "call"],
)
async def test_only_a_texts_signature_moves_past_an_image(
    before: list[types.Part],
) -> None:
    turn = [*before, types.Part(text="Hi")]
    message = _gemini_output(*turn).message
    assert (await google_content(MagicMock(), message)).parts == turn


_GEMINI_IMAGE_SEARCH = [part.model_copy(deep=True) for part in _GEMINI_SEARCH]
for _part in _GEMINI_IMAGE_SEARCH:
    for _side in (_part.tool_call, _part.tool_response):
        if _side is not None:
            _side.tool_type = types.ToolType.GOOGLE_SEARCH_IMAGE


@pytest.mark.parametrize("replaced", [True, False])
@pytest.mark.parametrize("before", [[], [_SIGNED_IMAGE]], ids=["", "image"])
@pytest.mark.parametrize("reader", ["provider", "import", "bridge", "reply"])
@pytest.mark.parametrize(
    "after",
    [
        _GEMINI_SEARCH,
        _GEMINI_IMAGE_SEARCH,
        [_CODE, _CODE_RESULT],
        [_CODE.model_copy(update={"thought_signature": None}), _CODE_RESULT],
        [_PLOT],
        [_DRAFT],
    ],
    ids=["search", "image search", "code", "unsigned code", "plot", "draft"],
)
async def test_a_replaced_captions_signature_does_not_sign_geminis_next_part(
    after: list[types.Part], reader: str, before: list[types.Part], replaced: bool
) -> None:
    turn = [*before, _SIGNED_TEXT, *after]
    output = _gemini_output(*turn)
    message = output.message if reader == "reply" else await _read_turn(reader, *turn)
    assert isinstance(message.content, list)
    index = next(i for i, c in enumerate(message.content) if isinstance(c, ContentText))
    data = base64.b64encode(b"other").decode()
    image = ContentImage(image=f"data:image/png;base64,{data}")
    message.content[index : index + 1] = [image] if replaced else []
    if reader == "reply":
        response = gemini_response_from_output(output, "model", from_gemini=True)
        # the client doesn't get the added image or a draft
        added = []
        after = [part for part in after if part != _DRAFT]
        parts = await _echoed_to_gemini(response["candidates"][0]["content"])
    else:
        # without a signed image, the turn looks like an old log's signed image
        signature = _PLACEHOLDER if before else b"text"
        added = [types.Part(inline_data=_OTHER_PNG, thought_signature=signature)]
        parts = (await google_content(MagicMock(), message)).parts or []
    assert parts == [*before, *(added if replaced else []), *_replayed(after)]


@pytest.mark.parametrize(
    "edit",
    [
        {"reasoning": ""},
        {"redacted": False},
        {"internal": {"gemini_media_signature": ["not a hash"]}},
    ],
)
async def test_an_image_whose_signature_a_filter_spoils_is_as_one_without(
    edit: dict[str, Any],
) -> None:
    output = _gemini_output(_SIGNED_IMAGE, types.Part(text="Done."))
    assert isinstance(output.message.content, list)
    [signature, *rest] = output.message.content
    output.message.content = [signature.model_copy(update=edit), *rest]
    [image, _] = (await google_content(MagicMock(), output.message)).parts or []
    assert image.thought_signature == _PLACEHOLDER
    response = gemini_response_from_output(output, "model", from_gemini=True)
    assert response["candidates"][0]["content"]["parts"] == [{"text": "Done."}]


async def test_a_signature_that_names_no_media_signs_nothing() -> None:
    signature = ContentReasoning(
        reasoning="c2ln", redacted=True, internal={"gemini_media_signature": None}
    )
    message = ChatMessageAssistant(content=[signature, ContentText(text="hi")])
    parts = (await google_content(MagicMock(), message)).parts
    assert parts == [types.Part(text="hi")]


async def test_a_removed_texts_signature_does_not_sign_an_added_image() -> None:
    message = _gemini_output(_SIGNED_TEXT, _SIGNED_IMAGE).message
    _add_image(message, "replace")
    assert isinstance(message.content, list)
    message.content = [c for c in message.content if not isinstance(c, ContentText)]
    [image] = (await google_content(MagicMock(), message)).parts or []
    assert image.thought_signature == _PLACEHOLDER


def _add_image(message: ChatMessageAssistant, edit: str) -> None:
    assert isinstance(message.content, list)
    assert isinstance(message.content[-1], ContentImage)
    data = base64.b64encode(b"other").decode()
    image = ContentImage(image=f"data:image/png;base64,{data}")
    if edit == "replace":
        message.content[-1] = image
    else:
        index = len(message.content) - (edit == "insert")
        message.content.insert(index, image)


@pytest.mark.parametrize("redacted", ["[redacted]", "(Tool result removed)", "{}"])
async def test_a_client_gets_the_server_tool_results_a_filter_edits(
    redacted: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `filter` can generate and return an edited copy of the reply."""
    from inspect_ai.agent import AgentState
    from inspect_ai.model import get_model

    model = get_model(_GEMINI, api_key="unused", memoize=False)
    parts = [*_GEMINI_SEARCH, _CODE, _CODE_RESULT, types.Part(text="Done.")]

    async def generate(input: list[ChatMessage], **_: object) -> ModelOutput:
        return _gemini_output(*parts)

    async def redact(*args: Any) -> ModelOutput:
        output = (await model.generate(args[1])).model_copy(deep=True)
        for content in output.message.content:
            if isinstance(content, ContentToolUse):
                content.result = redacted
        return output

    monkeypatch.setattr(model.api, "generate", generate)
    bridge = AgentBridge(AgentState(messages=[]), filter=redact)
    bridge.model_aliases = {"inspect": model}
    reply = await _google_reply(bridge, [{"role": "user", "parts": [{"text": "Go."}]}])

    result = {} if redacted == "{}" else {"result": redacted}
    [_, search, _, code, _] = reply["parts"]
    assert search["toolResponse"]["response"] == result
    assert code["codeExecutionResult"]["output"] == redacted
    # the rest is unchanged, and Gemini gets the edit back
    replayed = await _echoed_to_gemini(reply)
    assert replayed[1].tool_response and replayed[3].code_execution_result
    replayed[1].tool_response.response = {"a": "b"}
    replayed[3].code_execution_result.output = "1"
    assert replayed == parts


async def test_the_provider_replays_the_server_tool_uses_a_filter_edits() -> None:
    parts = [*_GEMINI_SEARCH, _CODE, _CODE_RESULT]
    message = _gemini_output(*parts).message
    assert isinstance(message.content, list)
    [search, code] = message.content
    assert isinstance(search, ContentToolUse) and isinstance(code, ContentToolUse)
    search.arguments, search.result = '{"queries": ["y"]}', '{"c": "d"}'
    code.arguments, code.result = "2", "3"
    stored = message.model_copy(deep=True)
    replayed = (await google_content(MagicMock(), message)).parts or []
    assert message == stored
    [call, response, executed, output] = replayed
    assert call.tool_call and call.tool_call.args == {"queries": ["y"]}
    assert response.tool_response and response.tool_response.response == {"c": "d"}
    assert executed.executable_code and executed.executable_code.code == "2"
    assert output.code_execution_result and output.code_execution_result.output == "3"
    assert [p.thought_signature for p in replayed] == [
        p.thought_signature for p in parts
    ]


@pytest.mark.parametrize(
    "arguments,args",
    [
        ('{"queries":["y"]}', {"queries": ["y"]}),
        ("[redacted]", {"arguments": "[redacted]"}),
    ],
)
async def test_gemini_and_a_client_get_the_search_arguments_a_filter_writes(
    arguments: str, args: dict[str, Any]
) -> None:
    output = _gemini_output(*_GEMINI_SEARCH)
    assert isinstance(output.message.content, list)
    [search] = output.message.content
    assert isinstance(search, ContentToolUse)
    search.arguments = arguments
    [replayed, _] = (await google_content(MagicMock(), output.message)).parts or []
    assert replayed.tool_call and replayed.tool_call.args == args
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    [call, _] = wire["candidates"][0]["content"]["parts"]
    assert call["toolCall"]["args"] == args


@pytest.mark.parametrize(
    "edit",
    [{"name": "other"}, {"id": "other"}, {"error": "oops"}],
    ids=lambda edit: next(iter(edit)),
)
def test_a_server_tool_use_with_an_edit_gemini_has_no_form_for_is_not_sent(
    edit: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    output = _gemini_output(*_GEMINI_SEARCH, types.Part(text="Done."))
    assert isinstance(output.message.content, list)
    [search, text] = output.message.content
    output.message.content = [search.model_copy(update=edit), text]
    wire = gemini_response_from_output(output, "model", from_gemini=True)
    assert wire["candidates"][0]["content"]["parts"] == [{"text": "Done."}]
    assert "a filter edited it" in caplog.text
