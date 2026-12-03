"""Tests for `web_search()` through OpenRouter's web search server tool."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from openai._models import construct_type
from openai.types.responses import Response
from test_helpers.utils import skip_if_no_openrouter

from inspect_ai._util.citation import UrlCitation
from inspect_ai._util.content import ContentText, ContentToolUse
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageUser,
    GenerateConfig,
    get_model,
)
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._openai_responses import RESPONSES_VERBATIM
from inspect_ai.model._providers.openrouter import OpenRouterAPI
from inspect_ai.tool import ToolDef, ToolFunction, ToolInfo, ToolParams, web_search


def _api(model_name: str = "openai/gpt-5-mini", **kwargs: Any) -> OpenRouterAPI:
    return OpenRouterAPI(model_name=model_name, api_key="test-key", **kwargs)


def _web_search_info(options: dict[str, Any]) -> ToolInfo:
    return ToolInfo(name="web_search", description="Search the web.", options=options)


def _function_info(name: str = "add") -> ToolInfo:
    return ToolInfo(name=name, description="A function.", parameters=ToolParams())


def _response(output: list[dict[str, Any]]) -> Response:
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
            },
        },
    )
    assert isinstance(response, Response)
    return response


def _answer(text: str, url: str | None = None) -> dict[str, Any]:
    annotations = (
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
    return {
        "id": "msg-1",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": annotations}],
    }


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
async def test_openrouter_search_item_recorded_as_web_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search OpenRouter reports as its own item is recorded like OpenAI's."""
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response(
            [
                {
                    "id": "ws-1",
                    "type": "openrouter:web_search",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "query": "inspect ai release",
                        "sources": [{"type": "url", "url": "https://example.com/a"}],
                    },
                },
                _answer("It was released.", url="https://example.com/a"),
            ]
        ),
    )

    content = output.message.content
    assert isinstance(content, list)
    searches = [c for c in content if isinstance(c, ContentToolUse)]
    assert len(searches) == 1
    assert searches[0].tool_type == "web_search"
    assert searches[0].id == "ws-1"
    assert searches[0].name == "search"
    assert "inspect ai release" in searches[0].arguments
    assert searches[0].error is None

    texts = [c for c in content if isinstance(c, ContentText)]
    assert [t.text for t in texts] == ["It was released."]
    citations = texts[0].citations or []
    assert [c.url for c in citations if isinstance(c, UrlCitation)] == [
        "https://example.com/a"
    ]


@pytest.mark.anyio
async def test_openrouter_search_item_with_top_level_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output, _ = await _generate(
        monkeypatch,
        _api("anthropic/claude-sonnet-4.5"),
        [_web_search_info({"openrouter": {}})],
        _response(
            [
                {
                    "id": "ws-1",
                    "type": "openrouter:web_search",
                    "status": "completed",
                    "query": "weather in Paris",
                },
                _answer("Sunny."),
            ]
        ),
    )
    content = output.message.content
    assert isinstance(content, list)
    search = next(c for c in content if isinstance(c, ContentToolUse))
    assert "weather in Paris" in search.arguments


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
                {
                    "id": "ws-1",
                    "type": "openrouter:web_search",
                    "status": "completed",
                    "action": {"type": "search", "query": "first query"},
                },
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
@skip_if_no_openrouter
@pytest.mark.parametrize(
    "model",
    ["openrouter/openai/gpt-5-mini", "openrouter/anthropic/claude-sonnet-4.5"],
)
async def test_openrouter_web_search_live(model: str) -> None:
    output = await get_model(model).generate(
        input=[
            ChatMessageUser(
                content="Search the web for the latest stable release of Python "
                "and tell me its version number."
            )
        ],
        tools=[web_search("openrouter")],
    )
    assert isinstance(output.message, ChatMessageAssistant)
    content = output.message.content
    assert isinstance(content, list)
    assert any(
        isinstance(c, ContentToolUse) and c.tool_type == "web_search" for c in content
    )
    assert output.message.text
