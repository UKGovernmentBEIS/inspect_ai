"""Tests for `web_search()` through OpenRouter's web search server tool."""

import base64
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from openai._models import construct_type
from openai.types.chat import ChatCompletion
from openai.types.responses import Response
from test_helpers.utils import skip_if_no_openrouter

from inspect_ai._util.citation import UrlCitation
from inspect_ai._util.content import ContentReasoning, ContentText, ContentToolUse
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageUser,
    GenerateConfig,
    get_model,
)
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._openai_responses import RESPONSES_VERBATIM
from inspect_ai.model._providers import openrouter as openrouter_module
from inspect_ai.model._providers.openrouter import OpenRouterAPI
from inspect_ai.tool import (
    ToolChoice,
    ToolDef,
    ToolFunction,
    ToolInfo,
    ToolParams,
    web_search,
)


def _api(model_name: str = "openai/gpt-5-mini", **kwargs: Any) -> OpenRouterAPI:
    return OpenRouterAPI(model_name=model_name, api_key="test-key", **kwargs)


def _web_search_info(options: dict[str, Any]) -> ToolInfo:
    return ToolInfo(name="web_search", description="Search the web.", options=options)


def _function_info(name: str = "add") -> ToolInfo:
    return ToolInfo(name=name, description="A function.", parameters=ToolParams())


def _response(
    output: list[dict[str, Any]], usage: dict[str, Any] | None = None
) -> Response:
    """A Responses API response, parsed by the SDK as it parses OpenRouter's."""
    response = construct_type(
        type_=Response,
        value={
            "id": "gen-1",
            "object": "response",
            "created_at": 0,
            "model": "anthropic/claude-sonnet-4.5",
            "status": "completed",
            "output": output,
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "error": None,
            "usage": {
                "input_tokens": 100,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": 20,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 120,
                **(usage or {}),
            },
        },
    )
    assert isinstance(response, Response)
    return response


def _answer(
    text: str, url: str | None = None, uncited: list[str] | None = None
) -> dict[str, Any]:
    annotations: list[dict[str, Any]] = (
        [
            {
                "type": "url_citation",
                "url": url,
                "title": "Source",
                "start_index": 0,
                "end_index": len(text),
            }
        ]
        if url
        else []
    )
    # as OpenRouter returns the pages a search found that the text does not cite
    annotations.extend(
        {
            "type": "url_citation",
            "url": uncited_url,
            "title": "Found",
            "start_index": 0,
            "end_index": 0,
            "content": "Page text.",
            "uncited": True,
        }
        for uncited_url in uncited or []
    )
    return {
        "id": "msg-1",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": annotations}],
    }


def _openrouter_search(item_id: str, query: str, urls: list[str]) -> dict[str, Any]:
    """A search as OpenRouter returns one it does not pass through from OpenAI."""
    return {
        "id": item_id,
        "content": None,
        "role": None,
        "status": "completed",
        "type": "openrouter:web_search",
        "phase": None,
        "action": {
            "type": "search",
            "query": query,
            "sources": [{"type": "url", "url": url} for url in urls],
        },
    }


def _server_tool_reasoning(item_id: str, state: dict[str, Any]) -> dict[str, Any]:
    """The reasoning item in which OpenRouter returns a server tool's state."""
    encoded = base64.urlsafe_b64encode(json.dumps(state).encode()).decode()
    return {
        "id": item_id,
        "summary": [],
        "type": "reasoning",
        "content": None,
        "encrypted_content": f"openrouter-server-tool.{encoded.rstrip('=')}",
        "status": "completed",
    }


def _exa_search_output() -> list[dict[str, Any]]:
    """Output of a search OpenRouter ran with Exa (as seen for Claude Sonnet 4.5)."""
    return [
        _openrouter_search("st_tmp_1", "inspect ai release", ["https://example.com/a"]),
        _server_tool_reasoning(
            "rs_server_tool_1",
            {"server_tool_call": {"v": 1, "item_id": "st_tmp_1", "result": "{}"}},
        ),
        _server_tool_reasoning(
            "rs_server_tool_round_1",
            {"server_tool_round": {"v": 1, "members": [{"item_id": "st_tmp_1"}]}},
        ),
        _answer(
            "It was released.",
            url="https://example.com/a",
            uncited=["https://example.com/b"],
        ),
    ]


async def _generate(
    monkeypatch: pytest.MonkeyPatch,
    api: OpenRouterAPI,
    tools: list[ToolInfo],
    response: Response,
    input: list[Any] | None = None,
    config: GenerateConfig = GenerateConfig(),
) -> tuple[ModelOutput, dict[str, Any]]:
    create = AsyncMock(return_value=response)
    monkeypatch.setattr(api.client.responses, "create", create)
    result = await api.generate(
        input=input or [ChatMessageUser(content="What happened today?")],
        tools=tools,
        tool_choice="auto",
        config=config,
    )
    assert isinstance(result, tuple)
    output, _ = result
    assert isinstance(output, ModelOutput)
    return output, dict(create.call_args.kwargs)


def test_resolve_tools_sends_server_tool_with_parameters() -> None:
    api = _api()
    tools, _, _ = api.resolve_tools(
        [_web_search_info({"openrouter": {"engine": "exa", "max_results": 3}})],
        "auto",
        GenerateConfig(),
    )
    assert tools[0].options is not None
    assert tools[0].options[RESPONSES_VERBATIM] == {
        "type": "openrouter:web_search",
        "parameters": {"engine": "exa", "max_results": 3},
    }


@pytest.mark.parametrize("options", [{}, None])
def test_resolve_tools_sends_server_tool_without_parameters(
    options: dict[str, Any] | None,
) -> None:
    api = _api()
    tools, _, _ = api.resolve_tools(
        [_web_search_info({"openrouter": options})], "auto", GenerateConfig()
    )
    assert tools[0].options is not None
    assert tools[0].options[RESPONSES_VERBATIM] == {"type": "openrouter:web_search"}


def test_resolve_tools_sends_server_tool_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GOOGLE_CSE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CSE_ID", raising=False)
    tdef = ToolDef(web_search())
    tool = ToolInfo(
        name=tdef.name,
        description=tdef.description,
        parameters=tdef.parameters,
        options=tdef.options,
    )
    api = _api()
    tools, _, _ = api.resolve_tools([tool], "auto", GenerateConfig())
    assert tools[0].options is not None
    assert tools[0].options[RESPONSES_VERBATIM] == {"type": "openrouter:web_search"}


def test_resolve_tools_leaves_other_web_search_providers() -> None:
    api = _api()
    tool = _web_search_info({"openai": {}, "tavily": {}})
    tools, _, _ = api.resolve_tools([tool], "auto", GenerateConfig())
    assert tools == [tool]
    assert not api.uses_responses_api(tools, GenerateConfig())


def test_resolve_tools_internal_tools_false_leaves_function_tool() -> None:
    api = _api()
    tool = _web_search_info({"openrouter": {}, "tavily": {}})
    config = GenerateConfig(internal_tools=False)
    tools, _, _ = api.resolve_tools([tool], "auto", config)
    assert tools == [tool]
    assert not api.uses_responses_api(tools, config)


def test_resolve_tools_rejects_bad_options() -> None:
    api = _api()
    with pytest.raises(TypeError):
        api.resolve_tools(
            [_web_search_info({"openrouter": "exa"})], "auto", GenerateConfig()
        )


def test_forcing_web_search_is_an_error() -> None:
    api = _api()
    with pytest.raises(ValueError, match="cannot be forced"):
        api.resolve_tools(
            [_web_search_info({"openrouter": {}})],
            ToolFunction(name="web_search"),
            GenerateConfig(),
        )


def test_forcing_another_tool_is_allowed() -> None:
    api = _api()
    _, tool_choice, _ = api.resolve_tools(
        [_web_search_info({"openrouter": {}}), _function_info("add")],
        ToolFunction(name="add"),
        GenerateConfig(),
    )
    assert tool_choice == ToolFunction(name="add")


@pytest.mark.parametrize("responses_api", [None, False, True])
def test_web_search_uses_responses_api(responses_api: bool | None) -> None:
    api = _api(responses_api=responses_api)
    tools, _, config = api.resolve_tools(
        [_web_search_info({"openrouter": {}})], "auto", GenerateConfig()
    )
    assert api.uses_responses_api(tools, config)


def test_unresolved_web_search_uses_responses_api() -> None:
    # e.g. the agent bridge, which asks before the tools are resolved
    tools = [_web_search_info({"openrouter": {}})]
    assert _api().uses_responses_api(tools, GenerateConfig())
    assert not _api().uses_responses_api(tools, GenerateConfig(internal_tools=False))


def test_web_search_with_emulate_tools_is_an_error() -> None:
    with pytest.raises(ValueError, match="emulate_tools"):
        _api(emulate_tools=True).resolve_tools(
            [_web_search_info({"openrouter": {}})], "auto", GenerateConfig()
        )


def test_without_web_search_responses_api_unchanged() -> None:
    assert not _api().uses_responses_api([_function_info()], GenerateConfig())
    assert _api(responses_api=True).uses_responses_api(
        [_function_info()], GenerateConfig()
    )


@pytest.mark.anyio
async def test_request_sends_server_tool_and_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _api(
        "anthropic/claude-sonnet-4.5",
        provider={"only": ["anthropic"]},
        models=["anthropic/claude-sonnet-4"],
        transforms=["middle-out"],
    )
    _, request = await _generate(
        monkeypatch,
        api,
        [
            _web_search_info({"openrouter": {"engine": "native"}}),
            _function_info("add"),
        ],
        _response([_answer("ok")]),
        config=GenerateConfig(extra_body={"user": "eval"}),
    )

    tools = request["tools"]
    assert {"type": "openrouter:web_search", "parameters": {"engine": "native"}} in (
        tools
    )
    assert any(t.get("type") == "function" and t.get("name") == "add" for t in tools)
    assert request["extra_body"] == {
        "user": "eval",
        "provider": {"only": ["anthropic"]},
        "models": ["anthropic/claude-sonnet-4"],
        "transforms": ["middle-out"],
    }


@pytest.mark.anyio
async def test_request_sends_session_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        openrouter_module, "sample_cache_affinity_key", lambda: "sample-uuid-1"
    )
    _, request = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response([_answer("ok")]),
    )
    assert request["extra_headers"]["x-session-id"] == "sample-uuid-1"


@pytest.mark.anyio
async def test_responses_request_resolves_tools_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _api("anthropic/claude-sonnet-4.5")
    resolve_tools = api.resolve_tools
    calls: list[ToolChoice] = []

    def spy(
        tools: list[ToolInfo], tool_choice: ToolChoice, config: GenerateConfig
    ) -> tuple[list[ToolInfo], ToolChoice, GenerateConfig]:
        calls.append(tool_choice)
        return resolve_tools(tools, tool_choice, config)

    monkeypatch.setattr(api, "resolve_tools", spy)
    await _generate(
        monkeypatch,
        api,
        [_web_search_info({"openrouter": {}})],
        _response([_answer("ok")]),
    )
    assert calls == ["auto"]


@pytest.mark.anyio
async def test_extra_headers_override_session_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        openrouter_module, "sample_cache_affinity_key", lambda: "sample-uuid-1"
    )
    _, request = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response([_answer("ok")]),
        config=GenerateConfig(extra_headers={"x-session-id": "mine"}),
    )
    assert request["extra_headers"]["x-session-id"] == "mine"


@pytest.mark.anyio
async def test_responses_api_without_web_search_sends_openrouter_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the same request fields as with Chat Completions, now also with responses_api
    monkeypatch.setattr(
        openrouter_module, "sample_cache_affinity_key", lambda: "sample-uuid-1"
    )
    _, request = await _generate(
        monkeypatch,
        _api(
            "anthropic/claude-sonnet-4.5",
            responses_api=True,
            provider={"only": ["anthropic"]},
            reasoning_enabled=True,
        ),
        [_function_info("add")],
        _response([_answer("ok")]),
        config=GenerateConfig(reasoning_tokens=4000, extra_body={"user": "eval"}),
    )
    assert request["extra_body"] == {
        "user": "eval",
        "provider": {"only": ["anthropic"]},
    }
    assert request["extra_headers"]["x-session-id"] == "sample-uuid-1"
    assert request["reasoning"]["max_tokens"] == 4000
    assert request["reasoning"]["enabled"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reasoning",
    [
        ContentReasoning(
            reasoning="Thinking.",
            signature='reasoning-details://[{"type": "reasoning.text", "text": "Thinking.", "signature": "sig"}]',
        ),
        ContentReasoning(reasoning="Thinking.", internal="reasoning"),
        ContentReasoning(reasoning="Thinking.", internal="think"),
    ],
)
async def test_chat_completions_reasoning_not_replayed(
    monkeypatch: pytest.MonkeyPatch, reasoning: ContentReasoning
) -> None:
    # reasoning from an earlier Chat Completions request (before the search)
    _, request = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response([_answer("ok")]),
        input=[
            ChatMessageUser(content="Hello"),
            ChatMessageAssistant(content=[reasoning, ContentText(text="Hi.")]),
            ChatMessageUser(content="What happened today?"),
        ],
    )
    assert not [item for item in request["input"] if item.get("type") == "reasoning"]
    assert any(
        item.get("role") == "assistant" and "Hi." in json.dumps(item)
        for item in request["input"]
    )


@pytest.mark.anyio
async def test_openrouter_search_item_recorded_as_web_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search OpenRouter reports as its own item is recorded like OpenAI's."""
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response(_exa_search_output()),
    )

    content = output.message.content
    assert isinstance(content, list)
    searches = [c for c in content if isinstance(c, ContentToolUse)]
    assert len(searches) == 1
    assert searches[0].tool_type == "web_search"
    assert searches[0].id == "st_tmp_1"
    assert searches[0].name == "search"
    arguments = json.loads(searches[0].arguments)
    assert arguments["query"] == "inspect ai release"
    assert arguments["sources"] == [{"type": "url", "url": "https://example.com/a"}]
    assert searches[0].error is None

    texts = [c for c in content if isinstance(c, ContentText)]
    assert [t.text for t in texts] == ["It was released."]


@pytest.mark.anyio
async def test_uncited_annotations_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pages a search found but the text does not cite are not citations."""
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response(_exa_search_output()),
    )
    content = output.message.content
    assert isinstance(content, list)
    text = next(c for c in content if isinstance(c, ContentText))
    assert [c.url for c in text.citations or [] if isinstance(c, UrlCitation)] == [
        "https://example.com/a"
    ]


@pytest.mark.anyio
async def test_server_tool_state_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenRouter's server tool state items are kept and sent back as given."""
    api = _api("anthropic/claude-sonnet-4.5")
    tools = [_web_search_info({"openrouter": {}})]
    first, _ = await _generate(monkeypatch, api, tools, _response(_exa_search_output()))
    content = first.message.content
    assert isinstance(content, list)
    assert [c.signature for c in content if isinstance(c, ContentReasoning)] == [
        "rs_server_tool_1",
        "rs_server_tool_round_1",
    ]

    _, request = await _generate(
        monkeypatch,
        api,
        tools,
        _response([_answer("Second answer.")]),
        input=[
            ChatMessageUser(content="What happened today?"),
            first.message,
            ChatMessageUser(content="And yesterday?"),
        ],
    )
    sent = {
        i["id"]: i.get("encrypted_content")
        for i in request["input"]
        if i.get("type") == "reasoning"
    }
    expected = {
        i["id"]: i["encrypted_content"]
        for i in _exa_search_output()
        if i["type"] == "reasoning"
    }
    assert sent == expected


@pytest.mark.anyio
async def test_server_tool_usage_in_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    details = {
        "web_search_requests": 5,
        "tool_calls_requested": 5,
        "tool_calls_executed": 5,
    }
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response(
            _exa_search_output(),
            usage={"cost": 0.104846, "server_tool_use_details": details},
        ),
    )
    assert output.metadata is not None
    assert output.metadata["server_tool_use_details"] == details
    assert output.metadata["openrouter_cost"] == 0.104846


@pytest.mark.anyio
async def test_no_server_tool_usage_without_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response([_answer("No search needed.")], usage={"cost": 0.001}),
    )
    assert "openrouter_cost" not in (output.metadata or {})
    assert "server_tool_use_details" not in (output.metadata or {})


@pytest.mark.anyio
async def test_openrouter_search_item_with_unknown_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = _openrouter_search("ws-1", "weather in Paris", [])
    item["status"] = "unknown"
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response([item, _answer("Sunny.")]),
    )
    content = output.message.content
    assert isinstance(content, list)
    search = next(c for c in content if isinstance(c, ContentToolUse))
    assert search.error is None
    assert "weather in Paris" in search.arguments


@pytest.mark.anyio
async def test_unsupported_openrouter_item_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="openrouter:web_fetch"):
        await _generate(
            monkeypatch,
            _api("anthropic/claude-sonnet-4.5"),
            [_web_search_info({"openrouter": {}})],
            _response(
                [
                    {
                        "id": "wf-1",
                        "type": "openrouter:web_fetch",
                        "status": "completed",
                    },
                    _answer("Fetched."),
                ]
            ),
        )


@pytest.mark.anyio
async def test_openrouter_search_item_without_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response(
            [
                {"id": "ws-1", "type": "openrouter:web_search", "status": "failed"},
                _answer("I could not search."),
            ]
        ),
    )
    content = output.message.content
    assert isinstance(content, list)
    search = next(c for c in content if isinstance(c, ContentToolUse))
    assert search.tool_type == "web_search"
    assert search.error == "failed"
    assert output.message.text == "I could not search."


@pytest.mark.anyio
async def test_openrouter_search_item_with_unrecognized_action(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    item = _openrouter_search("ws-1", "weather in Paris", [])
    item["action"] = {"type": "unknown"}
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response([item, _answer("Sunny.")]),
    )
    assert "Unrecognized OpenRouter web search action" in caplog.text
    content = output.message.content
    assert isinstance(content, list)
    search = next(c for c in content if isinstance(c, ContentToolUse))
    assert search.tool_type == "web_search"
    assert output.message.text == "Sunny."


@pytest.mark.anyio
async def test_openai_native_search_item_passed_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output, _ = await _generate(
        monkeypatch,
        _api("openai/gpt-5-mini"),
        [_web_search_info({"openrouter": {}})],
        _response(
            [
                {
                    "id": "ws_abc",
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "query": "news"},
                },
                _answer("Here is the news."),
            ]
        ),
    )
    content = output.message.content
    assert isinstance(content, list)
    search = next(c for c in content if isinstance(c, ContentToolUse))
    assert search.id == "ws_abc"
    assert "news" in search.arguments


@pytest.mark.anyio
async def test_recorded_search_replayed_as_web_search_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _api("anthropic/claude-sonnet-4.5")
    tools = [_web_search_info({"openrouter": {}})]
    first, _ = await _generate(
        monkeypatch,
        api,
        tools,
        _response(
            [
                _openrouter_search("ws-1", "first query", []),
                _answer("First answer."),
            ]
        ),
    )

    _, request = await _generate(
        monkeypatch,
        api,
        tools,
        _response([_answer("Second answer.")]),
        input=[
            ChatMessageUser(content="What happened today?"),
            first.message,
            ChatMessageUser(content="And yesterday?"),
        ],
    )

    replayed = [i for i in request["input"] if i.get("type") == "web_search_call"]
    assert len(replayed) == 1
    assert replayed[0]["id"] == "ws-1"
    assert replayed[0]["action"]["query"] == "first query"


@pytest.mark.anyio
async def test_chat_completions_without_web_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an OpenRouter web search, requests still use Chat Completions."""
    api = _api()
    responses_create = AsyncMock()
    monkeypatch.setattr(api.client.responses, "create", responses_create)
    chat_create = AsyncMock(side_effect=RuntimeError("chat completions"))
    monkeypatch.setattr(api.client.chat.completions, "create", chat_create)

    with pytest.raises(RuntimeError, match="chat completions"):
        await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[_web_search_info({"openai": {}, "tavily": {}})],
            tool_choice="auto",
            config=GenerateConfig(),
        )
    responses_create.assert_not_called()
    chat_create.assert_called_once()


@pytest.mark.anyio
async def test_request_without_web_search_after_search_uses_chat_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later request without the web search (e.g. tool_choice="none") goes to Chat Completions."""
    api = _api("anthropic/claude-sonnet-4.5")
    first, _ = await _generate(
        monkeypatch,
        api,
        [_web_search_info({"openrouter": {}})],
        _response(_exa_search_output()),
    )
    completion = construct_type(
        type_=ChatCompletion,
        value={
            "id": "gen-2",
            "object": "chat.completion",
            "created": 0,
            "model": "anthropic/claude-sonnet-4.5",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Summary."},
                }
            ],
        },
    )
    chat_create = AsyncMock(return_value=completion)
    monkeypatch.setattr(api.client.chat.completions, "create", chat_create)
    responses_create = AsyncMock()
    monkeypatch.setattr(api.client.responses, "create", responses_create)

    result = await api.generate(
        input=[
            ChatMessageUser(content="What happened today?"),
            first.message,
            ChatMessageUser(content="Summarize."),
        ],
        tools=[],
        tool_choice="none",
        config=GenerateConfig(),
    )
    assert isinstance(result, tuple)
    output, _ = result
    assert isinstance(output, ModelOutput)
    assert output.message.text == "Summary."
    responses_create.assert_not_called()
    messages = chat_create.call_args.kwargs["messages"]
    assert "It was released." in json.dumps(messages)


@pytest.mark.anyio
@skip_if_no_openrouter
@pytest.mark.parametrize(
    "model",
    ["openrouter/openai/gpt-5-mini", "openrouter/anthropic/claude-sonnet-4.5"],
)
async def test_openrouter_web_search_live(model: str) -> None:
    openrouter_model = get_model(model)
    tools = [web_search("openrouter")]
    input: list[ChatMessage] = [
        ChatMessageUser(
            content="Search the web for the latest stable release of Python "
            "and tell me its version number."
        )
    ]
    output = await openrouter_model.generate(input=input, tools=tools)
    assert isinstance(output.message, ChatMessageAssistant)
    content = output.message.content
    assert isinstance(content, list)
    assert any(
        isinstance(c, ContentToolUse) and c.tool_type == "web_search" for c in content
    )
    assert output.message.text

    # a second turn replays the search (and OpenRouter's server tool state)
    input.extend(
        [
            output.message,
            ChatMessageUser(content="Which release came just before that one?"),
        ]
    )
    output = await openrouter_model.generate(input=input, tools=tools)
    assert output.message.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "config,model_args,expected",
    [
        (GenerateConfig(reasoning_tokens=4000), {}, {"max_tokens": 4000}),
        (GenerateConfig(), {"reasoning_enabled": False}, {"enabled": False}),
        (
            GenerateConfig(reasoning_tokens=4000),
            {"reasoning_enabled": True},
            {"max_tokens": 4000, "enabled": True},
        ),
        # effort wins over tokens, as on Chat Completions
        (
            GenerateConfig(reasoning_effort="high", reasoning_tokens=4000),
            {},
            {"effort": "high"},
        ),
    ],
)
async def test_reasoning_options_sent_with_web_search(
    monkeypatch: pytest.MonkeyPatch,
    config: GenerateConfig,
    model_args: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    """Reasoning options sent with Chat Completions are also sent to the Responses API."""
    _, request = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5", **model_args),
        [_web_search_info({"openrouter": {}})],
        _response([_answer("ok")]),
        config=config,
    )
    reasoning = request["reasoning"]
    for key, value in expected.items():
        assert reasoning[key] == value
    if "effort" in expected:
        assert "max_tokens" not in reasoning
    # sent once, in the request's reasoning object
    assert "reasoning" not in (request.get("extra_body") or {})
