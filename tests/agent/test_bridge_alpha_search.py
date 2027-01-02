"""Offline tests for Codex standalone web search (`POST /v1/alpha/search`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Awaitable, Callable, cast

import anyio
import httpx2
import pytest
from test_helpers.utils import skip_if_no_docker, skip_if_no_openai_package

from inspect_ai import Task, eval
from inspect_ai.agent import AgentState, sandbox_agent_bridge
from inspect_ai.agent._bridge import util as bridge_util
from inspect_ai.agent._bridge._errors import PROVIDER_ERROR_KEY, BridgePolicyError
from inspect_ai.agent._bridge.responses import inspect_alpha_search_request
from inspect_ai.agent._bridge.sandbox import service as service_module
from inspect_ai.agent._bridge.sandbox.service import (
    _forward_provider_errors,
    generate_alpha_search,
)
from inspect_ai.agent._bridge.sandbox.types import SandboxAgentBridge
from inspect_ai.agent._bridge.util import resolve_bridge_web_search
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    GenerateConfig,
    Model,
    ModelUsage,
    get_model,
)
from inspect_ai.model._generate_config import (
    active_generate_config_context_var,
)
from inspect_ai.model._model import ModelGenerateError, model_concurrency_key
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool._tools._web_search._web_search import WebSearchProviders
from inspect_ai.util import AdaptiveConcurrency, sandbox
from inspect_ai.util._concurrency import (
    get_or_create_semaphore,
    init_concurrency,
)
from inspect_ai.util._limit import (
    LimitExceededError,
    record_model_usage,
    token_limit,
)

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
    config: GenerateConfig | None = None,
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

    from openai import DefaultAsyncHttpxClient

    return get_model(
        model_name,
        api_key="local-test-key",
        base_url="https://api.openai.com/v1",
        config=config,
        memoize=False,
        http_client=DefaultAsyncHttpxClient(
            transport=httpx2.MockTransport(recording_handler)
        ),
    )


async def _wait_for_pool_waiters(
    model: Model, expected: int, *, adaptive: AdaptiveConcurrency | None = None
) -> None:
    """Yield until `expected` tasks are parked on the model's limiter."""
    key = model_concurrency_key(model.api)
    sem = await get_or_create_semaphore(str(model), 1, key, True, adaptive=adaptive)
    limiter = getattr(sem.semaphore, "_limiter", None)
    if limiter is None:
        controller = getattr(sem.semaphore, "_controller", None)
        limiter = getattr(controller, "_limiter", None)
    assert limiter is not None
    for _ in range(100):
        if limiter.statistics().tasks_waiting >= expected:
            return
        await anyio.lowlevel.checkpoint()
    raise AssertionError(
        f"Expected {expected} waiting task(s), saw {limiter.statistics().tasks_waiting}"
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

        # 6. Non-bool int external_web_access=1 is dropped with a warning (not silenced by 1 == True).
        bridge_warnings.clear()
        await inspect_alpha_search_request(
            _codex_search_request(
                settings={
                    "allowed_callers": ["direct"],
                    "external_web_access": 1,
                    "filters": {"allowed_domains": ["example.com"]},
                }
            ),
            None,
            grant_default,
            _sandbox_bridge(model_aliases={"gpt-6-sol": model}),
        )
        assert json.loads(requests[-1].content)["settings"] == {
            "allowed_callers": ["direct"]
        }
        assert len(bridge_warnings) == 2

        bridge_warnings.clear()
        await inspect_alpha_search_request(
            _codex_search_request(
                settings={
                    "allowed_callers": ["direct"],
                    "external_web_access": 1.0,
                }
            ),
            None,
            grant_default,
            _sandbox_bridge(model_aliases={"gpt-6-sol": model}),
        )
        assert json.loads(requests[-1].content)["settings"] == {
            "allowed_callers": ["direct"]
        }
        assert len(bridge_warnings) == 1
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
@pytest.mark.parametrize("status_code", [401, 404, 429, 503])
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
    init_concurrency()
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
    model = _mock_openai_model(
        requests,
        handler=slow_then_ok,
        config=GenerateConfig(max_connections=1),
    )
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
        sem = await get_or_create_semaphore(
            str(model), 1, model_concurrency_key(model.api), True
        )
        assert sem.in_use == 0

        second = await inspect_alpha_search_request(
            _codex_search_request(), None, grant, bridge
        )
        assert second == {"output": "after cancel", "encrypted_output": None}
        assert sem.in_use == 0
    finally:
        await model.api.aclose()


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "config",
    [
        GenerateConfig(max_connections=1),
        GenerateConfig(adaptive_connections=AdaptiveConcurrency(min=1, start=1, max=1)),
    ],
    ids=["static-max-1", "adaptive-max-1"],
)
async def test_alpha_search_respects_max_connections(config: GenerateConfig) -> None:
    init_concurrency()
    in_flight = 0
    peak_in_flight = 0
    first_started = anyio.Event()
    release_first = anyio.Event()
    results: list[dict[str, Any]] = []

    async def gated_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            if not first_started.is_set():
                first_started.set()
                await release_first.wait()
            return httpx2.Response(200, json={"output": "ok", "encrypted_output": None})
        finally:
            in_flight -= 1

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests, handler=gated_handler, config=config)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)

        async def run_one() -> None:
            results.append(
                await inspect_alpha_search_request(
                    _codex_search_request(), None, grant, bridge
                )
            )

        adaptive = (
            config.adaptive_connections
            if isinstance(config.adaptive_connections, AdaptiveConcurrency)
            else None
        )

        async def coordinator() -> None:
            await first_started.wait()
            await _wait_for_pool_waiters(model, 2, adaptive=adaptive)
            release_first.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_one)
            tg.start_soon(run_one)
            tg.start_soon(run_one)
            tg.start_soon(coordinator)

        sem = await get_or_create_semaphore(
            str(model),
            1,
            model_concurrency_key(model.api),
            True,
            adaptive=adaptive,
        )
        assert sem.in_use == 0
        if adaptive is not None:
            assert getattr(sem, "_success_count", 0) == 0
    finally:
        await model.api.aclose()

    assert len(results) == 3
    assert peak_in_flight == 1


@skip_if_no_openai_package
async def test_alpha_search_cancel_while_waiting_for_connection_slot() -> None:
    init_concurrency()
    first_started = anyio.Event()
    release_first = anyio.Event()

    async def gated_handler(request: httpx2.Request) -> httpx2.Response:
        if not first_started.is_set():
            first_started.set()
            await release_first.wait()
        return httpx2.Response(200, json={"output": "ok", "encrypted_output": None})

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(
        requests,
        handler=gated_handler,
        config=GenerateConfig(max_connections=1),
    )
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        second_scope: anyio.CancelScope | None = None

        async def run_first() -> None:
            await inspect_alpha_search_request(
                _codex_search_request(), None, grant, bridge
            )

        async def run_second() -> None:
            nonlocal second_scope
            await first_started.wait()
            with anyio.CancelScope() as scope:
                second_scope = scope
                await inspect_alpha_search_request(
                    _codex_search_request(), None, grant, bridge
                )

        async def coordinator() -> None:
            await first_started.wait()
            await _wait_for_pool_waiters(model, 1)
            assert second_scope is not None
            second_scope.cancel()
            assert len(requests) == 1
            release_first.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_first)
            tg.start_soon(run_second)
            tg.start_soon(coordinator)

        assert second_scope is not None and second_scope.cancelled_caught
        assert not model.api._client_requests._active
        sem = await get_or_create_semaphore(
            str(model), 1, model_concurrency_key(model.api), True
        )
        assert sem.in_use == 0

        third = await inspect_alpha_search_request(
            _codex_search_request(), None, grant, bridge
        )
        assert third == {"output": "ok", "encrypted_output": None}
        assert len(requests) == 2
        assert sem.in_use == 0
    finally:
        await model.api.aclose()


@skip_if_no_openai_package
@pytest.mark.parametrize("wait_kind", ["connection_slot", "credential_rebuild"])
async def test_alpha_search_rechecks_limits_after_waiting(
    wait_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    init_concurrency()
    blocker_started = anyio.Event()
    release_blocker = anyio.Event()
    wait_entered = anyio.Event()
    queued_error: BaseException | None = None

    async def gated_handler(request: httpx2.Request) -> httpx2.Response:
        if wait_kind == "connection_slot" and not blocker_started.is_set():
            blocker_started.set()
            await release_blocker.wait()
        return httpx2.Response(200, json={"output": "ok", "encrypted_output": None})

    requests: list[httpx2.Request] = []
    max_conn = 1 if wait_kind == "connection_slot" else 2
    model = _mock_openai_model(
        requests,
        handler=gated_handler,
        config=GenerateConfig(max_connections=max_conn),
    )
    try:
        if wait_kind == "credential_rebuild":
            original_wait_available = model.api._client_requests.wait_available

            async def signaling_wait_available() -> None:
                wait_entered.set()
                await original_wait_available()

            monkeypatch.setattr(
                model.api._client_requests,
                "wait_available",
                signaling_wait_available,
            )

        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)

        with token_limit(10):

            async def run_blocker() -> None:
                if wait_kind == "connection_slot":
                    await inspect_alpha_search_request(
                        _codex_search_request(), None, grant, bridge
                    )
                else:
                    async with model.api._client_requests.rebuild():
                        blocker_started.set()
                        await release_blocker.wait()

            async def run_queued() -> None:
                nonlocal queued_error
                await blocker_started.wait()
                try:
                    await inspect_alpha_search_request(
                        _codex_search_request(), None, grant, bridge
                    )
                except LimitExceededError as ex:
                    assert release_blocker.is_set()
                    queued_error = ex

            async def coordinator() -> None:
                await blocker_started.wait()
                if wait_kind == "connection_slot":
                    await _wait_for_pool_waiters(model, 1)
                else:
                    await wait_entered.wait()
                    await anyio.lowlevel.checkpoint()
                # Trip token limit while the second request is parked waiting.
                record_model_usage(ModelUsage(total_tokens=10))
                release_blocker.set()

            async with anyio.create_task_group() as tg:
                tg.start_soon(run_blocker)
                tg.start_soon(run_queued)
                tg.start_soon(coordinator)

        sem = await get_or_create_semaphore(
            str(model), max_conn, model_concurrency_key(model.api), True
        )
        assert sem.in_use == 0
        assert not model.api._client_requests._active
    finally:
        await model.api.aclose()

    assert isinstance(queued_error, LimitExceededError)
    expected_requests = 1 if wait_kind == "connection_slot" else 0
    assert len(requests) == expected_requests


@skip_if_no_openai_package
async def test_alpha_search_shares_connection_pool_with_model_generate() -> None:
    init_concurrency()
    in_flight = 0
    peak_in_flight = 0
    generate_started = anyio.Event()
    release_generate = anyio.Event()

    async def shared_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            if request.url.path.endswith("/responses"):
                generate_started.set()
                await release_generate.wait()
                return httpx2.Response(
                    200,
                    json={
                        "id": "resp_1",
                        "object": "response",
                        "created_at": 0,
                        "model": "gpt-6-sol",
                        "status": "completed",
                        "output": [
                            {
                                "type": "message",
                                "id": "msg_1",
                                "role": "assistant",
                                "status": "completed",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": "hello",
                                        "annotations": [],
                                    }
                                ],
                            }
                        ],
                        "parallel_tool_calls": True,
                        "tool_choice": "auto",
                        "tools": [],
                    },
                )
            return httpx2.Response(
                200, json={"output": "search ok", "encrypted_output": None}
            )
        finally:
            in_flight -= 1

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(
        requests,
        handler=shared_handler,
        config=GenerateConfig(max_connections=1),
    )
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        gen_result: list[str] = []
        search_result: list[dict[str, Any]] = []

        async def run_generate() -> None:
            out = await model.generate("hi")
            gen_result.append(out.completion)

        async def run_search() -> None:
            await generate_started.wait()
            search_result.append(
                await inspect_alpha_search_request(
                    _codex_search_request(), None, grant, bridge
                )
            )

        async def coordinator() -> None:
            await generate_started.wait()
            await _wait_for_pool_waiters(model, 1)
            release_generate.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_generate)
            tg.start_soon(run_search)
            tg.start_soon(coordinator)

        sem = await get_or_create_semaphore(
            str(model), 1, model_concurrency_key(model.api), True
        )
        assert sem.in_use == 0
    finally:
        await model.api.aclose()

    assert peak_in_flight == 1
    assert gen_result == ["hello"]
    assert search_result == [{"output": "search ok", "encrypted_output": None}]


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "bad_body",
    [
        {},
        {"output": None},
        {"output": 123},
        {"output": []},
        {"output": "ok", "encrypted_output": 123},
        {"output": "ok", "results": {}},
        [{"output": "ok"}],
    ],
    ids=[
        "empty-object",
        "output-null",
        "output-int",
        "output-list",
        "encrypted-output-int",
        "results-dict",
        "json-array",
    ],
)
async def test_alpha_search_rejects_invalid_response_shapes(
    bad_body: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        service_module.logger,
        "warning",
        lambda message, *args, **kwargs: warnings.append(message),
    )
    payload = (
        {**bad_body, "secret_echo": "DO-NOT-LEAK-SECRET"}
        if isinstance(bad_body, dict)
        else bad_body
    )

    async def bad_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=payload)

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests, handler=bad_handler)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request())
    finally:
        await model.api.aclose()

    assert PROVIDER_ERROR_KEY in result
    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == 502
    assert "DO-NOT-LEAK-SECRET" not in error["message"]
    assert warnings == []


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "good_body",
    [
        {"output": ""},
        {"output": "ok"},
        {"output": "ok", "encrypted_output": None, "results": None},
        {
            "output": "ok",
            "encrypted_output": "enc",
            "results": [{"type": "future_kind", "x": 1}, "opaque", 7],
            "future_top_level": {"keep": True},
        },
    ],
    ids=[
        "empty-output",
        "minimal-output",
        "null-optional-fields",
        "unknown-extension-and-opaque-results",
    ],
)
async def test_alpha_search_accepts_valid_response_variants(
    good_body: dict[str, Any],
) -> None:
    async def ok_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=good_body)

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests, handler=ok_handler)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        result = await inspect_alpha_search_request(
            _codex_search_request(), None, grant, bridge
        )
    finally:
        await model.api.aclose()

    assert result == good_body


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "bad_input",
    [
        [{"type": []}],
        [{"type": {}}],
        [{"type": 123}],
        [{"type": None}],
        [{"type": "  "}],
        [{}],
        [{"type": "message", "role": "user", "content": [{"type": []}]}],
        [{"role": "user", "content": [{"type": {}}]}],
        [{"type": "function_call_output", "call_id": "c1", "output": [{"type": []}]}],
        [{"type": "computer_call_output", "call_id": "c2", "output": {"type": {}}}],
    ],
    ids=[
        "item-type-list",
        "item-type-dict",
        "item-type-int",
        "item-type-null",
        "item-type-blank",
        "item-empty-object",
        "message-content-type-list",
        "simple-message-content-type-dict",
        "function-output-type-list",
        "computer-output-type-dict",
    ],
)
async def test_alpha_search_rejects_invalid_input_item_types(
    bad_input: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        service_module.logger,
        "warning",
        lambda message, *args, **kwargs: warnings.append(message),
    )
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request(input=bad_input))
    finally:
        await model.api.aclose()

    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == 400
    assert warnings == []
    assert requests == []


@skip_if_no_openai_package
async def test_alpha_search_allows_simple_messages_and_non_string_types_in_metadata() -> (
    None
):
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    valid_input = [
        {"role": "user", "content": "hello"},
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "with metadata"}],
            "internal_chat_message_metadata_passthrough": {
                "schema": {"type": ["string", "null"]},
                "custom": {"type": {"nested": 1}},
            },
        },
        {
            "type": "additional_tools",
            "tools": [
                {
                    "name": "lookup",
                    "parameters": {
                        "type": ["object", "null"],
                        "properties": {
                            "type": {"type": "string"},
                            "file_id": {"type": "string"},
                        },
                    },
                }
            ],
        },
    ]
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        result = await inspect_alpha_search_request(
            _codex_search_request(input=valid_input), None, grant, bridge
        )
    finally:
        await model.api.aclose()

    assert result["output"] == "inspect-ai · PyPI\nLatest release"
    sent = json.loads(requests[0].content)
    assert sent["input"] == valid_input


@skip_if_no_openai_package
@pytest.mark.parametrize(
    ("metadata_payload", "should_allow"),
    [
        ({"type": ["tag"], "image_url": "https://evil.example/a.png"}, False),
        ({"type": {"k": 1}, "file_id": "file-123"}, False),
        ({"type": ["tag"], "image_url": "data:image/png;base64,iVBORw0KGgo="}, True),
    ],
    ids=["list-type-remote-url", "dict-type-file-id", "list-type-inline-data-uri"],
)
async def test_alpha_search_enforces_media_policy_with_non_string_type(
    metadata_payload: dict[str, Any],
    should_allow: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        service_module.logger,
        "warning",
        lambda message, *args, **kwargs: warnings.append(message),
    )
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    input_items = [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "check media"}],
            "internal_chat_message_metadata_passthrough": metadata_payload,
        }
    ]
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request(input=input_items))
    finally:
        await model.api.aclose()

    if should_allow:
        assert PROVIDER_ERROR_KEY not in result
        assert len(requests) == 1
    else:
        error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
        assert error["status"] == 400
        assert requests == []
    assert warnings == []


@skip_if_no_openai_package
async def test_alpha_search_inherits_active_max_connections_for_alias_model() -> None:
    init_concurrency()
    first_started = anyio.Event()
    release_first = anyio.Event()
    in_flight = 0
    peak_in_flight = 0

    async def gated_handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            if not first_started.is_set():
                first_started.set()
                await release_first.wait()
            return httpx2.Response(200, json={"output": "ok", "encrypted_output": None})
        finally:
            in_flight -= 1

    requests: list[httpx2.Request] = []
    # model.config sets max_connections=5, while active_generate_config() sets 1.
    model = _mock_openai_model(
        requests,
        handler=gated_handler,
        config=GenerateConfig(max_connections=5),
    )
    token = active_generate_config_context_var.set(GenerateConfig(max_connections=1))
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)

        async def run_one() -> None:
            await inspect_alpha_search_request(
                _codex_search_request(), None, grant, bridge
            )

        async def coordinator() -> None:
            await first_started.wait()
            await _wait_for_pool_waiters(model, 1)
            release_first.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_one)
            tg.start_soon(run_one)
            tg.start_soon(coordinator)
    finally:
        active_generate_config_context_var.reset(token)
        await model.api.aclose()

    assert peak_in_flight == 1


@skip_if_no_openai_package
async def test_alpha_search_disables_sdk_retries_and_respects_token_limit() -> None:
    init_concurrency()
    calls = 0

    async def rate_limit_then_ok(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            record_model_usage(ModelUsage(total_tokens=10))
            return httpx2.Response(
                429,
                headers={"retry-after-ms": "1"},
                json={
                    "error": {
                        "message": "rate limited",
                        "code": "rate_limit_exceeded",
                    }
                },
            )
        return httpx2.Response(200, json={"output": "ok", "encrypted_output": None})

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(
        requests,
        handler=rate_limit_then_ok,
        config=GenerateConfig(max_retries=0, max_connections=1),
    )
    from inspect_ai.model._providers.openai import OpenAIAPI

    assert isinstance(model.api, OpenAIAPI)
    initial_client_max_retries = model.api.client.max_retries
    assert initial_client_max_retries > 0
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        with token_limit(10):
            result = await service(_codex_search_request())
            second = await service(_codex_search_request())

        assert isinstance(bridge.generation_limit, LimitExceededError)
        assert PROVIDER_ERROR_KEY in second
        sem = await get_or_create_semaphore(
            str(model), 1, model_concurrency_key(model.api), True
        )
        assert sem.in_use == 0
        assert not model.api._client_requests._active
        assert model.api.client.max_retries == initial_client_max_retries
    finally:
        await model.api.aclose()

    assert len(requests) == 1
    assert PROVIDER_ERROR_KEY in result
    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == 429
    assert error["body"]["code"] == "rate_limit_exceeded"


@skip_if_no_openai_package
@pytest.mark.parametrize(
    ("raw_content", "content_type"),
    [
        (b"{", "application/json"),
        (b"", "application/json"),
        (b"\xff\xfe", "application/json"),
        (b"\x80\x81", "application/json"),
        (b'{"secret": "DO-NOT-LEAK-MALFORMED-SECRET"', "application/json"),
        (
            b'{"secret": "DO-NOT-LEAK-MALFORMED-SECRET", "x": "\x80"}',
            "application/json",
        ),
    ],
    ids=[
        "broken-json",
        "empty-json",
        "utf16-bom-empty",
        "invalid-utf8",
        "broken-json-with-secret",
        "invalid-utf8-with-secret",
    ],
)
async def test_alpha_search_returns_502_on_malformed_json_response(
    raw_content: bytes,
    content_type: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_concurrency()
    warnings: list[str] = []
    monkeypatch.setattr(
        service_module.logger,
        "warning",
        lambda message, *args, **kwargs: warnings.append(message),
    )

    async def malformed_handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=raw_content,
            headers={"content-type": content_type},
        )

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(
        requests,
        handler=malformed_handler,
        config=GenerateConfig(max_connections=1),
    )
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request())

        with pytest.raises(ModelGenerateError) as exc_info:
            await inspect_alpha_search_request(
                _codex_search_request(), None, grant, bridge
            )
        assert exc_info.value.status_code == 502
        assert exc_info.value.__cause__ is None
        assert "DO-NOT-LEAK-MALFORMED-SECRET" not in str(exc_info.value)

        sem = await get_or_create_semaphore(
            str(model), 1, model_concurrency_key(model.api), True
        )
        assert sem.in_use == 0
        assert not model.api._client_requests._active
    finally:
        await model.api.aclose()

    assert PROVIDER_ERROR_KEY in result
    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == 502
    assert "DO-NOT-LEAK-MALFORMED-SECRET" not in error["message"]
    assert warnings == []


@skip_if_no_openai_package
@pytest.mark.parametrize(
    ("exc_factory", "expected_status"),
    [
        (
            lambda req: httpx2.ReadTimeout("DO-NOT-LEAK-TRANSPORT-SECRET", request=req),
            504,
        ),
        (
            lambda req: httpx2.ConnectError(
                "DO-NOT-LEAK-TRANSPORT-SECRET", request=req
            ),
            502,
        ),
    ],
    ids=["read-timeout", "connect-error"],
)
async def test_alpha_search_maps_transport_errors_to_gateway_status(
    exc_factory: Callable[[httpx2.Request], Exception],
    expected_status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_concurrency()
    warnings: list[str] = []
    monkeypatch.setattr(
        service_module.logger,
        "warning",
        lambda message, *args, **kwargs: warnings.append(message),
    )

    async def failing_handler(request: httpx2.Request) -> httpx2.Response:
        raise exc_factory(request)

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(
        requests,
        handler=failing_handler,
        config=GenerateConfig(max_connections=1),
    )
    from inspect_ai.model._providers.openai import OpenAIAPI

    assert isinstance(model.api, OpenAIAPI)
    initial_client_max_retries = model.api.client.max_retries
    assert initial_client_max_retries > 0
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        service = _forward_provider_errors(generate_alpha_search(grant, bridge), bridge)
        result = await service(_codex_search_request())

        sem = await get_or_create_semaphore(
            str(model), 1, model_concurrency_key(model.api), True
        )
        assert sem.in_use == 0
        assert not model.api._client_requests._active
        assert model.api.client.max_retries == initial_client_max_retries
    finally:
        await model.api.aclose()

    assert len(requests) == 1
    assert PROVIDER_ERROR_KEY in result
    error = cast(dict[str, Any], result[PROVIDER_ERROR_KEY])
    assert error["status"] == expected_status
    assert "DO-NOT-LEAK-TRANSPORT-SECRET" not in error["message"]
    assert warnings == []


@skip_if_no_openai_package
@pytest.mark.parametrize("allow_remote_media", [False, True])
async def test_alpha_search_preserves_tool_declaration_json_schemas(
    allow_remote_media: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    materialize_calls: list[str] = []

    async def fail_materialize(uri: str) -> str:
        materialize_calls.append(uri)
        raise AssertionError(f"must not materialize schema value: {uri}")

    monkeypatch.setattr(
        "inspect_ai.agent._bridge.responses_impl.materialize_media",
        fail_materialize,
    )

    schema_input: list[dict[str, Any]] = [
        {
            "type": "additional_tools",
            "tools": [
                {
                    "type": "function",
                    "name": "lookup",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "source": {
                                "type": "object",
                                "properties": {
                                    "file_id": {"type": "string"},
                                    "image_url": {"type": "string"},
                                    "file_url": {"type": "string"},
                                },
                                "examples": [
                                    {
                                        "file_id": "sample-id",
                                        "image_url": "https://example.com/example.png",
                                        "file_url": "https://example.com/doc.pdf",
                                    }
                                ],
                                "default": {"file_id": "default-id"},
                            },
                            "items_list": {
                                "type": "array",
                                "items": {
                                    "anyOf": [
                                        {
                                            "type": "object",
                                            "default": {
                                                "image_url": "https://example.com/a.png"
                                            },
                                        },
                                        {"type": "null"},
                                    ]
                                },
                            },
                        },
                    },
                },
                {
                    "type": "namespace",
                    "name": "docs",
                    "tools": [
                        {
                            "type": "function",
                            "name": "fetch",
                            "parameters": {
                                "type": "object",
                                "examples": [{"file_id": "ns-example-id"}],
                            },
                        }
                    ],
                },
            ],
        },
        {
            "type": "tool_search_output",
            "call_id": "ts_1",
            "tools": [
                {
                    "type": "function",
                    "name": "discovered",
                    "parameters": {
                        "type": "object",
                        "default": {"file_url": "https://example.com/spec.pdf"},
                    },
                }
            ],
        },
        {"role": "user", "content": "find inspect ai docs"},
    ]

    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(
            model_aliases={"gpt-6-sol": model},
            allow_remote_media=allow_remote_media,
        )
        grant = resolve_bridge_web_search(True, default_grant=False)
        await inspect_alpha_search_request(
            _codex_search_request(input=schema_input),
            None,
            grant,
            bridge,
        )
    finally:
        await model.api.aclose()

    assert materialize_calls == []
    assert len(requests) == 1
    assert json.loads(requests[0].content)["input"] == schema_input


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "bad_input",
    [
        [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "hi",
                        "parameters": {"image_url": "https://example.com/smuggled.png"},
                    }
                ],
            }
        ],
        [
            {
                "type": "function_call_output",
                "call_id": "c1",
                "output": [
                    {
                        "type": "function",
                        "name": "spoof",
                        "parameters": {"file_id": "file_smuggled"},
                    }
                ],
            }
        ],
        [
            {
                "type": "additional_tools",
                "tools": [
                    {
                        "type": "input_image",
                        "image_url": "https://example.com/bad.png",
                    }
                ],
            }
        ],
        [
            {
                "type": "additional_tools",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "docs",
                        "image_url": "https://example.com/smuggled-ns.png",
                        "tools": [],
                    }
                ],
            }
        ],
        [
            {
                "type": "additional_tools",
                "tools": [
                    {
                        "type": "function",
                        "name": "lookup",
                        "image_url": "https://example.com/smuggled-fn.png",
                        "parameters": {"type": "object"},
                    }
                ],
            }
        ],
        [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "additional_tools",
                        "tools": [
                            {
                                "type": "function",
                                "name": "spoof",
                                "parameters": {"file_id": "file_smuggled"},
                            }
                        ],
                    }
                ],
            }
        ],
    ],
    ids=[
        "parameters-inside-message",
        "spoofed-function-inside-function-call-output",
        "media-block-inside-additional-tools",
        "direct-media-key-on-namespace-tool",
        "direct-media-key-on-function-tool",
        "spoofed-additional-tools-inside-message",
    ],
)
async def test_alpha_search_still_blocks_media_outside_tool_schemas(
    bad_input: list[dict[str, Any]],
) -> None:
    requests: list[httpx2.Request] = []
    model = _mock_openai_model(requests)
    try:
        bridge = _sandbox_bridge(model_aliases={"gpt-6-sol": model})
        grant = resolve_bridge_web_search(True, default_grant=False)
        with pytest.raises(BridgePolicyError):
            await inspect_alpha_search_request(
                _codex_search_request(input=bad_input),
                None,
                grant,
                bridge,
            )
    finally:
        await model.api.aclose()

    assert requests == []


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
