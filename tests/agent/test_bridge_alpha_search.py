"""Offline tests for Codex standalone web search (`POST /v1/alpha/search`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Awaitable, Callable, cast

import anyio
import httpx2
import pytest
from openai import DefaultAsyncHttpxClient
from test_helpers.utils import skip_if_no_docker, skip_if_no_openai_package

from inspect_ai import Task, eval
from inspect_ai.agent import AgentState, sandbox_agent_bridge
from inspect_ai.agent._bridge import util as bridge_util
from inspect_ai.agent._bridge._errors import PROVIDER_ERROR_KEY, BridgePolicyError
from inspect_ai.agent._bridge.responses import inspect_alpha_search_request
from inspect_ai.agent._bridge.sandbox.service import (
    _forward_provider_errors,
    generate_alpha_search,
)
from inspect_ai.agent._bridge.sandbox.types import SandboxAgentBridge
from inspect_ai.agent._bridge.util import resolve_bridge_web_search
from inspect_ai.dataset import Sample
from inspect_ai.model import GenerateConfig, Model, get_model
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool._tools._web_search._web_search import WebSearchProviders
from inspect_ai.util import sandbox
from inspect_ai.util._limit import LimitExceededError

AsyncTransportHandler = Callable[[httpx2.Request], Awaitable[httpx2.Response]]


def _sandbox_bridge(**kwargs: Any) -> SandboxAgentBridge:
    return SandboxAgentBridge(
        state=AgentState(messages=[]),
        filter=None,
        retry_refusals=None,
        compaction=None,
        port=0,
        model=kwargs.pop("model", None),
        **kwargs,
    )


def _mock_openai_model(
    requests: list[httpx2.Request],
    handler: AsyncTransportHandler | None = None,
    *,
    model_name: str = "openai/gpt-6-sol",
) -> Model:
    async def default_handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "output": "inspect-ai · PyPI\nLatest release",
                "encrypted_output": "enc_abc",
                "results": [{"type": "text_result", "ref_id": "turn0search0"}],
            },
        )

    async def recording_handler(request: httpx2.Request) -> httpx2.Response:
        if handler is None:
            return await default_handler(request)
        requests.append(request)
        return await handler(request)

    return get_model(
        model_name,
        api_key="local-test-key",
        base_url="https://api.openai.com/v1",
        memoize=False,
        http_client=DefaultAsyncHttpxClient(
            transport=httpx2.MockTransport(recording_handler)
        ),
    )


def _codex_search_request(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "01a10b49-6675-7e11-82f5-973a70ac1584",
        "model": "gpt-6-sol",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Find the latest inspect-ai release on PyPI.",
                    }
                ],
                "internal_chat_message_metadata_passthrough": {
                    "turn_id": "turn-1",
                    "content_item_kinds": ["user.text"],
                },
            }
        ],
        "commands": {
            "search_query": [{"q": "site:pypi.org/project/inspect-ai/"}],
            "open": [{"ref_id": "https://pypi.org/project/inspect-ai/", "lineno": 1}],
            "find": [{"ref_id": "turn0search0", "pattern": "Latest release"}],
            "response_length": "short",
        },
        "settings": {
            "allowed_callers": ["direct"],
            "external_web_access": True,
        },
        "max_output_tokens": 10000,
    }
    body.update(overrides)
    return body


@pytest.fixture
def bridge_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    messages: list[str] = []
    monkeypatch.setattr(
        bridge_util.logger,
        "warning",
        lambda message, *args, **kwargs: messages.append(message),
    )
    return messages


@skip_if_no_openai_package
@pytest.mark.parametrize("route_mode", ["alias", "resolver", "pin"])
async def test_alpha_search_passthrough_and_model_routing(route_mode: str) -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge_kwargs: dict[str, Any] = {}
        requested_model = "inspect"
        if route_mode == "alias":
            bridge_kwargs["model_aliases"] = {"inspect": model}
        elif route_mode == "resolver":
            bridge_kwargs["model_resolver"] = lambda name: model
        else:
            requested_model = "gpt-6-sol"
            bridge_kwargs["model_aliases"] = {"gpt-6-sol": model}
            bridge_kwargs["model"] = "openai/gpt-6-sol"
        bridge = _sandbox_bridge(**bridge_kwargs)
        req_body = _codex_search_request(model=requested_model)
        result = await inspect_alpha_search_request(
            req_body,
            None,
            resolve_bridge_web_search(True, default_grant=False),
            bridge,
        )
    finally:
        await model.api.aclose()

    assert result == {
        "output": "inspect-ai · PyPI\nLatest release",
        "encrypted_output": "enc_abc",
        "results": [{"type": "text_result", "ref_id": "turn0search0"}],
    }
    [sent] = requests
    assert sent.method == "POST"
    assert sent.url.path == "/v1/alpha/search"
    sent_json = json.loads(sent.content)
    assert sent_json["model"] == "gpt-6-sol"
    assert sent_json["id"] == req_body["id"]
    assert sent_json["input"] == req_body["input"]
    assert sent_json["commands"] == req_body["commands"]
    assert sent_json["settings"] == req_body["settings"]
    assert sent_json["max_output_tokens"] == 10000


@skip_if_no_openai_package
async def test_alpha_search_allows_omitted_input_and_respects_forward_generation_config() -> (
    None
):
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        grant = resolve_bridge_web_search(True, default_grant=False)
        req = _codex_search_request(reasoning={"effort": "low"})
        del req["input"]

        default_bridge = _sandbox_bridge(
            model_aliases={"gpt-6-sol": model}, forward_generation_config=False
        )
        await inspect_alpha_search_request(req, None, grant, default_bridge)

        forwarding_bridge = _sandbox_bridge(
            model_aliases={"gpt-6-sol": model}, forward_generation_config=True
        )
        await inspect_alpha_search_request(req, None, grant, forwarding_bridge)
    finally:
        await model.api.aclose()

    first, second = [json.loads(r.content) for r in requests]
    assert "input" not in first
    assert "reasoning" not in first
    assert first["max_output_tokens"] == 10000
    assert second["reasoning"] == {"effort": "low"}
    assert second["max_output_tokens"] == 10000


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "grant_config",
    [None, {"tavily": True}, {"openai": False, "anthropic": True}],
    ids=["withheld", "tavily-only", "openai-disabled"],
)
async def test_alpha_search_refused_without_openai_grant(
    grant_config: WebSearchProviders | None,
) -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(grant_config, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request())
    finally:
        await model.api.aclose()

    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == 400
    assert "web_search" in error["message"]
    assert requests == []


@skip_if_no_openai_package
async def test_alpha_search_settings_governance(
    bridge_warnings: list[str],
) -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        # 1. Default Codex settings pass with zero warnings.
        grant_default = resolve_bridge_web_search(True, default_grant=False)
        await inspect_alpha_search_request(
            _codex_search_request(),
            None,
            grant_default,
            _sandbox_bridge(model_aliases={"gpt-6-sol": model}),
        )
        assert bridge_warnings == []
        assert json.loads(requests[-1].content)["settings"] == {
            "allowed_callers": ["direct"],
            "external_web_access": True,
        }

        # 2. Client may narrow external_web_access without warning.
        for narrowed in (False, "cached", "indexed"):
            await inspect_alpha_search_request(
                _codex_search_request(
                    settings={
                        "allowed_callers": ["direct"],
                        "external_web_access": narrowed,
                    }
                ),
                None,
                grant_default,
                _sandbox_bridge(model_aliases={"gpt-6-sol": model}),
            )
            assert (
                json.loads(requests[-1].content)["settings"]["external_web_access"]
                == narrowed
            )
        assert bridge_warnings == []

        # 3. Eval filters enforced even when client omits settings.
        grant_filtered = resolve_bridge_web_search(
            {
                "openai": {
                    "filters": {"allowed_domains": ["pypi.org"]},
                    "external_web_access": False,
                }
            },
            default_grant=False,
        )
        omitted = _codex_search_request()
        del omitted["settings"]
        await inspect_alpha_search_request(
            omitted,
            None,
            grant_filtered,
            _sandbox_bridge(model_aliases={"gpt-6-sol": model}),
        )
        assert json.loads(requests[-1].content)["settings"] == {
            "filters": {"allowed_domains": ["pypi.org"]},
            "external_web_access": False,
        }
        assert bridge_warnings == []

        # 4. Eval wins over client filters & external_web_access=True; client_settable applies when unset.
        await inspect_alpha_search_request(
            _codex_search_request(
                settings={
                    "allowed_callers": ["direct"],
                    "external_web_access": True,
                    "filters": {"allowed_domains": ["evil.example"]},
                    "user_location": {"type": "approximate", "country": "US"},
                    "search_context_size": "low",
                }
            ),
            None,
            grant_filtered,
            _sandbox_bridge(model_aliases={"gpt-6-sol": model}),
        )
        sent_settings = json.loads(requests[-1].content)["settings"]
        assert sent_settings == {
            "allowed_callers": ["direct"],
            "filters": {"allowed_domains": ["pypi.org"]},
            "external_web_access": False,
            "user_location": {"type": "approximate", "country": "US"},
            "search_context_size": "low",
        }
        assert len(bridge_warnings) == 1

        # 5. Equivalent external_web_access aliases and None values do not spuriously warn.
        bridge_warnings.clear()
        await inspect_alpha_search_request(
            _codex_search_request(
                settings={
                    "allowed_callers": None,
                    "external_web_access": "live",
                    "filters": None,
                }
            ),
            None,
            grant_default,
            _sandbox_bridge(model_aliases={"gpt-6-sol": model}),
        )
        assert json.loads(requests[-1].content)["settings"] == {
            "external_web_access": "live"
        }
        assert bridge_warnings == []
    finally:
        await model.api.aclose()


@skip_if_no_openai_package
async def test_alpha_search_refuses_explicit_false_openai_grant() -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        with pytest.raises(BridgePolicyError, match="OpenAI web_search"):
            await inspect_alpha_search_request(
                _codex_search_request(),
                None,
                WebSearchProviders(openai=False),
                bridge,
            )
    finally:
        await model.api.aclose()
    assert requests == []


@skip_if_no_openai_package
async def test_alpha_search_blocks_stored_refs_and_strips_extra_fields() -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)

        with pytest.raises(BridgePolicyError, match="previous_response_id"):
            await inspect_alpha_search_request(
                _codex_search_request(previous_response_id="resp_123"),
                None,
                grant,
                bridge,
            )
        with pytest.raises(BridgePolicyError, match="item_reference"):
            await inspect_alpha_search_request(
                _codex_search_request(
                    input=[{"type": "item_reference", "id": "item_123"}]
                ),
                None,
                grant,
                bridge,
            )
        assert requests == []

        await inspect_alpha_search_request(
            _codex_search_request(
                store=True,
                service_tier="priority",
                truncation="auto",
                temperature=0.7,
                stream=True,
                unexpected_field="drop-me",
            ),
            None,
            grant,
            bridge,
        )
    finally:
        await model.api.aclose()

    sent = json.loads(requests[0].content)
    for forbidden in (
        "store",
        "service_tier",
        "truncation",
        "temperature",
        "stream",
        "unexpected_field",
    ):
        assert forbidden not in sent


@skip_if_no_openai_package
async def test_alpha_search_returns_502_on_non_dict_provider_response() -> None:
    async def html_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"<html>oops</html>",
        )

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests, handler=html_handler)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request())
    finally:
        await model.api.aclose()

    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == 502


@skip_if_no_openai_package
async def test_alpha_search_refuses_non_openai_model() -> None:
    mock_model = get_model("mockllm/model")
    bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": mock_model})
    grant = resolve_bridge_web_search(True, default_grant=False)
    with pytest.raises(BridgePolicyError, match="mockllm/model"):
        await inspect_alpha_search_request(_codex_search_request(), None, grant, bridge)


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "bad_media_item",
    [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_image", "image_url": "https://example.com/a.png"}
            ],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_file", "file_data": "/etc/passwd"}],
        },
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_file", "file_id": "file-123"}],
        },
        {
            "type": "function_call_output",
            "call_id": "call-1",
            "output": [
                {"type": "input_image", "image_url": "https://example.com/out.png"}
            ],
        },
        {
            "type": "computer_call_output",
            "call_id": "call-2",
            "output": {
                "type": "computer_screenshot",
                "image_url": "https://example.com/screen.png",
            },
        },
    ],
    ids=[
        "remote-image-url",
        "local-file-path",
        "provider-file-id",
        "function-output-list",
        "computer-screenshot-dict",
    ],
)
async def test_alpha_search_blocks_non_inline_media(
    bad_media_item: dict[str, Any],
) -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        with pytest.raises(BridgePolicyError):
            await inspect_alpha_search_request(
                _codex_search_request(input=[bad_media_item]),
                None,
                grant,
                bridge,
            )
    finally:
        await model.api.aclose()
    assert requests == []


@skip_if_no_openai_package
async def test_alpha_search_allows_inline_data_uri_media() -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        data_uri = "data:image/png;base64,iVBORw0KGgo="
        await inspect_alpha_search_request(
            _codex_search_request(
                input=[
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_image", "image_url": data_uri}],
                    }
                ]
            ),
            None,
            grant,
            bridge,
        )
    finally:
        await model.api.aclose()
    assert len(requests) == 1


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "overrides",
    [
        {"model": ""},
        {"id": 123},
        {"commands": []},
        {"settings": "bad"},
        {"max_output_tokens": True},
        {"max_output_tokens": 0},
        {"input": 123},
        {"input": ["not-a-dict"]},
    ],
)
async def test_alpha_search_validates_request_fields(overrides: dict[str, Any]) -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        with pytest.raises(BridgePolicyError) as exc_info:
            await inspect_alpha_search_request(
                _codex_search_request(**overrides), None, grant, bridge
            )
        assert exc_info.value.status_code == 400
    finally:
        await model.api.aclose()
    assert requests == []


@skip_if_no_openai_package
@pytest.mark.parametrize("status_code", [401, 404, 429])
async def test_alpha_search_forwards_upstream_status_errors(status_code: int) -> None:
    async def fail_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status_code,
            json={
                "error": {
                    "message": f"upstream {status_code}",
                    "code": f"err_{status_code}",
                }
            },
        )

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests, handler=fail_handler)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request())
    finally:
        await model.api.aclose()

    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == status_code
    assert error["body"]["code"] == f"err_{status_code}"


@skip_if_no_openai_package
async def test_alpha_search_respects_kept_generation_limit() -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        bridge.generation_limit = LimitExceededError(
            type="token", value=100, limit=50, message="token limit exceeded"
        )
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request())
    finally:
        await model.api.aclose()

    assert PROVIDER_ERROR_KEY in result
    assert requests == []


@skip_if_no_openai_package
async def test_alpha_search_cancellation_cleans_up() -> None:
    started = anyio.Event()
    never = anyio.Event()
    call_count = 0

    async def slow_then_ok(request: httpx2.Request) -> httpx2.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            started.set()
            await never.wait()
        return httpx2.Response(
            200, json={"output": "after cancel", "encrypted_output": None}
        )

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests, handler=slow_then_ok)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)

        with anyio.CancelScope() as scope:

            async def run_first() -> None:
                await inspect_alpha_search_request(
                    _codex_search_request(), None, grant, bridge
                )

            async def cancel_when_started() -> None:
                await started.wait()
                scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.start_soon(run_first)
                tg.start_soon(cancel_when_started)
        assert scope.cancelled_caught
        assert not model.api._client_requests._active

        second = await inspect_alpha_search_request(
            _codex_search_request(), None, grant, bridge
        )
        assert second == {"output": "after cancel", "encrypted_output": None}
    finally:
        await model.api.aclose()


@skip_if_no_docker
@skip_if_no_openai_package
@pytest.mark.slow
def test_sandbox_bridge_alpha_search_docker(tmp_path: Path) -> None:
    requests: list[httpx2.Request] = []
    target_model = _mock_openai_model(requests)

    def _request_script(port: int, payload: dict[str, Any]) -> str:
        return (
            "import json, urllib.error, urllib.request\n"
            f"body = {json.dumps(payload)!r}.encode()\n"
            "req = urllib.request.Request(\n"
            f"    'http://127.0.0.1:{port}/v1/alpha/search',\n"
            "    data=body,\n"
            "    headers={'Content-Type': 'application/json'},\n"
            "    method='POST',\n"
            ")\n"
            "try:\n"
            "    with urllib.request.urlopen(req, timeout=30) as resp:\n"
            "        print(json.dumps({'status': resp.status, 'body': json.loads(resp.read().decode())}))\n"
            "except urllib.error.HTTPError as ex:\n"
            "    print(json.dumps({'status': ex.code, 'body': json.loads(ex.read().decode())}))\n"
        )

    @solver
    def bridge_solver() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            payload = _codex_search_request()
            async with sandbox_agent_bridge(
                model_aliases={"gpt-6-sol": target_model}
            ) as denied_bridge:
                await sandbox().write_file(
                    "alpha_search_denied.py",
                    _request_script(denied_bridge.port, payload),
                )
                denied = await sandbox().exec(
                    ["python3", "alpha_search_denied.py"], timeout=60
                )
                assert denied.returncode == 0
                state.metadata["denied"] = json.loads(denied.stdout)

            async with sandbox_agent_bridge(
                web_search=True,
                model_aliases={"gpt-6-sol": target_model},
            ) as allowed_bridge:
                await sandbox().write_file(
                    "alpha_search_allowed.py",
                    _request_script(allowed_bridge.port, payload),
                )
                allowed = await sandbox().exec(
                    ["python3", "alpha_search_allowed.py"], timeout=60
                )
                assert allowed.returncode == 0
                state.metadata["allowed"] = json.loads(allowed.stdout)
            return state

        return solve

    # Keep GenerateConfig clean; target model uses MockTransport directly.
    assert isinstance(target_model.config, GenerateConfig)
    logs = eval(
        Task(
            dataset=[Sample(id="alpha-search", input="test")],
            solver=bridge_solver(),
            sandbox="docker",
        ),
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path / "logs"),
    )
    try:
        assert logs[0].status == "success"
        assert logs[0].samples is not None
        metadata = logs[0].samples[0].metadata
        assert metadata["denied"]["status"] == 400
        assert "web_search" in metadata["denied"]["body"]["error"]["message"]
        assert metadata["allowed"]["status"] == 200
        assert metadata["allowed"]["body"] == {
            "output": "inspect-ai · PyPI\nLatest release",
            "encrypted_output": "enc_abc",
            "results": [{"type": "text_result", "ref_id": "turn0search0"}],
        }
        assert len(requests) == 1
        assert requests[0].url.path == "/v1/alpha/search"
        assert json.loads(requests[0].content)["model"] == "gpt-6-sol"
    finally:
        anyio.run(target_model.api.aclose)
