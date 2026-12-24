"""Tests for the LiteLLM proxy provider.

Most are unit tests or use a local stub server for the proxy's model info
listing. Those marked `skip_if_no_litellm_proxy` run against a local LiteLLM
proxy in Docker, from a locally available image with fake upstreams, so they
need no network access or provider keys (see `test_helpers.litellm_proxy.proxy`).
Reasoning round trips through a proxy are in `test_litellm_proxy_reasoning.py`.
"""

import itertools
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple
from unittest.mock import AsyncMock

import httpx
import httpx2
import pytest
from openai import APIError, APIStatusError, BadRequestError, PermissionDeniedError
from test_helpers.litellm_proxy.errors import (
    _anthropic_error,
    _openai_error,
    error_deployments,
    error_route,
)
from test_helpers.litellm_proxy.proxy import (
    CALL_ID_HEADER,
    OWNER_LABEL,
    PINNED_IMAGES,
    LiteLLMProxy,
    isolate_model_info,
    machine_slot,
    proxy_slot,
    run_litellm_proxy,
    shared_label,
    skip_if_no_litellm_proxy,
    skip_if_no_litellm_proxy_database,
    start_reaper,
    take_slot,
    upstream_exchange,
)
from test_helpers.litellm_proxy.stubs import (
    SSE,
    FakeUpstream,
    Reply,
    StubRequest,
    fake_upstream,
    openai_responses_response,
    openai_responses_sse,
    reasoning_content_chat_response,
    reasoning_content_chat_sse,
    route,
)
from test_helpers.utils import skip_if_no_openai_package

from inspect_ai._util import logger as inspect_logger
from inspect_ai._util.content import ContentReasoning, ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    Model,
    ModelCost,
    ModelInfo,
    ModelOutput,
    ModelRefusalError,
    ModelUsage,
    StopReason,
    get_model,
    set_model_info,
)
from inspect_ai.model._call_tools import get_tools_info
from inspect_ai.model._model import (
    ModelGenerateError,
    RetryDecision,
    compute_model_cost,
)
from inspect_ai.model._model_info import (
    MODEL_INFO_LOOKUP_API_KEY,
    _get_custom_model_info,
    _get_model_info_direct,
    get_model_input_tokens,
    set_model_cost,
)
from inspect_ai.model._openai import (
    CONTEXT_LENGTH_EXCEEDED_MESSAGE,
    OpenAIResponseError,
)
from inspect_ai.model._openai_responses import openai_responses_tools
from inspect_ai.model._providers import (
    _litellm_proxy_model_info,
    _litellm_proxy_names,
)
from inspect_ai.model._providers import litellm_proxy as litellm_proxy_module
from inspect_ai.model._providers._first_party import FRONTIER_MODELS
from inspect_ai.model._providers._litellm_proxy_caching import (
    cache_write_ttl,
    with_cache_breakpoints,
    with_tool_cache_breakpoint,
)
from inspect_ai.model._providers._litellm_proxy_errors import (
    litellm_error_model_output,
    primary_error_details,
    sanitize_litellm_error_response,
    upstream_message,
)
from inspect_ai.model._providers._litellm_proxy_model_info import (
    ProxyDeployment,
    proxy_model_info,
)
from inspect_ai.model._providers._litellm_proxy_names import resolve_deployments
from inspect_ai.model._providers._litellm_proxy_reasoning import (
    ThinkingBlocksAccumulator,
)
from inspect_ai.model._providers._litellm_proxy_reasoning_effort import (
    next_effort,
    rejected_effort,
    rejected_thinking,
)
from inspect_ai.model._providers._litellm_proxy_vendor import (
    Vendor,
    claude_thinks_adaptively,
    frontier_base_model,
    upstream_vendor,
)
from inspect_ai.model._providers.litellm_proxy import (
    LITELLM_PROXY_API_BASE,
    LITELLM_PROXY_BASE_URL,
    LiteLLMProxyAPI,
    PrefillNotSupportedError,
    merged_model_info,
)
from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
from inspect_ai.tool import (
    Tool,
    ToolCall,
    ToolChoice,
    ToolFunction,
    ToolInfo,
    ToolParam,
    ToolParams,
    code_execution,
    computer,
    web_search,
)

MOCK_MODEL = "mock-model"
MOCK_RESPONSE = "Hello from the mock proxy"

PROXY_CONFIG: dict[str, Any] = {
    "model_list": [
        {
            "model_name": MOCK_MODEL,
            "litellm_params": {
                "model": f"openai/{MOCK_MODEL}",
                "api_key": "fake",
                "mock_response": MOCK_RESPONSE,
            },
            "model_info": {
                "max_input_tokens": 200000,
                "max_output_tokens": 8192,
                "supports_reasoning": True,
            },
        },
        {
            # an opaque deployment name identified by base_model
            "model_name": "azure-prod",
            "litellm_params": {
                "model": "openai/prod-deployment-7",
                "api_key": "fake",
                "mock_response": MOCK_RESPONSE,
            },
            "model_info": {"base_model": "azure/gpt-5"},
        },
    ]
}


@pytest.fixture(autouse=True)
def isolated_model_info(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_model_info(monkeypatch)


@pytest.fixture(scope="module")
def litellm_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiteLLMProxy]:
    with run_litellm_proxy(tmp_path_factory.mktemp("litellm"), PROXY_CONFIG) as proxy:
        yield proxy


def _proxy_model(proxy: LiteLLMProxy, **model_args: Any) -> Model:
    return get_model(
        f"litellm-proxy/{MOCK_MODEL}",
        base_url=proxy.base_url,
        api_key=proxy.api_key,
        config=GenerateConfig(max_retries=0),
        **model_args,
    )


def test_litellm_proxy_test_images_are_pinned_by_digest() -> None:
    # The live tests hand provider keys to the proxy container. A name with
    # no registry host is a Docker Hub image, the only kind whose bumps
    # Dependabot holds back for the cooldown.
    for image in PINNED_IMAGES.values():
        assert re.fullmatch(r"[a-z0-9/_-]+:\S+@sha256:[0-9a-f]{64}", image), image


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_litellm_proxy_generate(litellm_proxy: LiteLLMProxy) -> None:
    output = await _proxy_model(litellm_proxy).generate("Hello")
    assert output.completion == MOCK_RESPONSE


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_litellm_proxy_generate_responses_api(
    litellm_proxy: LiteLLMProxy,
) -> None:
    # LiteLLM's mock_response can't stream Responses, which is the default for
    # an OpenAI route (streaming is covered against fake upstreams)
    model = _proxy_model(litellm_proxy, responses_api=True, stream=False)
    output = await model.generate("Hello")
    assert output.completion == MOCK_RESPONSE


@skip_if_no_litellm_proxy
def test_litellm_proxy_model_info(litellm_proxy: LiteLLMProxy) -> None:
    response = httpx.get(
        f"{litellm_proxy.base_url}/model/info",
        headers={"Authorization": f"Bearer {litellm_proxy.api_key}"},
    )
    response.raise_for_status()
    [model] = [m for m in response.json()["data"] if m["model_name"] == MOCK_MODEL]
    assert model["model_info"]["max_input_tokens"] == 200000
    assert model["model_info"]["max_output_tokens"] == 8192
    assert model["model_info"]["supports_reasoning"] is True


def _proxy_api(model: Model) -> LiteLLMProxyAPI:
    assert isinstance(model.api, LiteLLMProxyAPI)
    return model.api


@pytest.fixture
def clear_model_info_cache() -> Iterator[None]:
    _litellm_proxy_model_info._clear_cache()
    yield
    _litellm_proxy_model_info._clear_cache()


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
def test_litellm_proxy_fetches_model_info(
    litellm_proxy: LiteLLMProxy, clear_model_info_cache: None
) -> None:
    [deployment] = _proxy_api(_proxy_model(litellm_proxy))._deployments or []
    assert deployment.model_name == MOCK_MODEL
    assert deployment.model == f"openai/{MOCK_MODEL}"
    assert deployment.model_info["max_input_tokens"] == 200000


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
def test_litellm_proxy_fetches_model_info_without_v1(
    litellm_proxy: LiteLLMProxy, clear_model_info_cache: None
) -> None:
    model = get_model(
        f"litellm-proxy/{MOCK_MODEL}",
        base_url=litellm_proxy.base_url.removesuffix("/v1"),
        api_key=litellm_proxy.api_key,
    )
    [deployment] = _proxy_api(model)._deployments or []
    assert deployment.model_name == MOCK_MODEL


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
def test_litellm_proxy_resolves_base_model(
    litellm_proxy: LiteLLMProxy, clear_model_info_cache: None
) -> None:
    model = get_model(
        "litellm-proxy/azure-prod",
        base_url=litellm_proxy.base_url,
        api_key=litellm_proxy.api_key,
        memoize=False,
    )
    assert model.canonical_name() == "openai/gpt-5"
    assert model.api.model_family() == "gpt-5"

    # Inspect's entry for gpt-5, with the prices LiteLLM reports for azure/gpt-5
    info = _get_model_info_direct(model)
    assert info is not None
    assert info.context_length == 400000
    assert get_model_input_tokens(model) == 272000
    assert info.cost is not None
    assert (info.cost.input, info.cost.output) == (1.25, 10.0)


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
def test_litellm_proxy_registers_proxy_model_info(
    litellm_proxy: LiteLLMProxy, clear_model_info_cache: None
) -> None:
    # mock-model is not in Inspect's database; its configured model_info is
    model = _proxy_model(litellm_proxy, memoize=False)
    info = _get_model_info_direct(model)
    assert info is not None
    assert (info.context_length, info.output_tokens) == (200000, 8192)
    assert info.reasoning is True


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
def test_litellm_proxy_model_info_unknown_key(
    litellm_proxy: LiteLLMProxy, clear_model_info_cache: None
) -> None:
    with pytest.raises(PrerequisiteError) as ex:
        get_model(
            f"litellm-proxy/{MOCK_MODEL}",
            base_url=litellm_proxy.base_url,
            api_key="sk-wrong-key",
        )
    # the test proxy has no database to check keys other than the master key:
    # LiteLLM answers 401 from 1.112, and 400 up to 1.110
    message = str(ex.value.message)
    assert (
        "HTTP 401; the proxy rejected the API key" in message
        or "HTTP 400: No connected db." in message
    )


@skip_if_no_openai_package
def test_litellm_proxy_requires_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (LITELLM_PROXY_BASE_URL, LITELLM_PROXY_API_BASE):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("INSPECT_EVAL_MODEL_BASE_URL", raising=False)
    with pytest.raises(PrerequisiteError) as ex:
        get_model(f"litellm-proxy/{MOCK_MODEL}", api_key="key")
    assert LITELLM_PROXY_BASE_URL in str(ex.value.message)
    assert LITELLM_PROXY_API_BASE in str(ex.value.message)


# Model info fetch (stub server) ----------------------------------------------

STUB_ROWS = [
    {
        "model_name": "claude",
        "litellm_params": {"model": "anthropic/claude-sonnet-4-5"},
        "model_info": {"max_input_tokens": 200000},
    },
    {
        "model_name": "claude",
        "litellm_params": {
            "model": "bedrock/arn:aws:bedrock:us-east-1:1:application-inference-profile/x",
            "custom_llm_provider": "bedrock",
        },
        "model_info": {
            "base_model": "anthropic.claude-sonnet-4-5",
            "max_input_tokens": 1000000,
        },
    },
    {"model_name": "other", "litellm_params": {"model": "openai/gpt-5"}},
]


KEY_NOT_FOUND = (
    404,
    {"error": {"message": "Key not found in database", "type": "not_found_error"}},
)
"""LiteLLM's /key/info answer for the master key (no key record)."""

UNEXPLAINED_500 = (
    500,
    {
        "error": {
            "message": "Internal server error from /key/info. Details are in "
            "the proxy server logs.",
            "type": "internal_error",
        }
    },
)
"""LiteLLM's /key/info answer (1.109 and later) for a failure it doesn't explain, including the master key on a proxy without a database."""


@dataclass
class ModelInfoStub:
    url: str
    status: int = 200
    body: bytes = json.dumps({"data": STUB_ROWS}).encode()
    requests: list[dict[str, str]] = field(default_factory=list)
    release: threading.Event = field(default_factory=threading.Event)
    hang: bool = False
    key_info: tuple[int, Any] = KEY_NOT_FOUND
    """Status and body for /key/info."""
    team_info: tuple[int, Any] = KEY_NOT_FOUND
    """Status and body for /team/info."""
    readiness: tuple[int, Any] | None = (200, {"status": "healthy", "db": "connected"})
    """Status and body for /health/readiness (bytes are sent as they are; `None` closes the connection)."""

    def model_info_requests(self) -> list[dict[str, str]]:
        return [r for r in self.requests if r["path"].endswith("/model/info")]


@pytest.fixture
def model_info_stub(clear_model_info_cache: None) -> Iterator[ModelInfoStub]:
    stub: ModelInfoStub | None = None

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            assert stub is not None
            stub.requests.append({"path": self.path, **dict(self.headers)})
            if stub.hang:
                stub.release.wait()
                return
            status, body = stub.status, stub.body
            replies = {
                "/key/info": stub.key_info,
                "/team/info": stub.team_info,
                "/health/readiness": stub.readiness,
            }
            for path, reply in replies.items():
                if path in self.path:
                    if reply is None:
                        return
                    status, body = reply
                    if not isinstance(body, bytes):
                        body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    stub = ModelInfoStub(url=f"http://127.0.0.1:{server.server_address[1]}/v1")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield stub
    finally:
        stub.release.set()
        server.shutdown()
        server.server_close()


def _stub_provider(
    stub: ModelInfoStub, alias: str = "claude", **model_args: Any
) -> LiteLLMProxyAPI:
    model_args = {"base_url": stub.url, "api_key": "sk-stub"} | model_args
    return _proxy_api(get_model(f"litellm-proxy/{alias}", **model_args))


@skip_if_no_openai_package
def test_model_info_deployments_for_alias(model_info_stub: ModelInfoStub) -> None:
    provider = _stub_provider(
        model_info_stub, default_headers={"x-gateway-token": "gateway"}
    )
    assert provider._deployments == [
        ProxyDeployment(
            model_name="claude",
            model="anthropic/claude-sonnet-4-5",
            custom_llm_provider=None,
            base_model=None,
            model_info={"max_input_tokens": 200000},
        ),
        ProxyDeployment(
            model_name="claude",
            model="bedrock/arn:aws:bedrock:us-east-1:1:application-inference-profile/x",
            custom_llm_provider="bedrock",
            base_model="anthropic.claude-sonnet-4-5",
            model_info={
                "base_model": "anthropic.claude-sonnet-4-5",
                "max_input_tokens": 1000000,
            },
        ),
    ]
    [request] = model_info_stub.model_info_requests()
    assert request["path"] == "/v1/model/info"
    assert request["Authorization"] == "Bearer sk-stub"
    assert request["x-gateway-token"] == "gateway"


@skip_if_no_openai_package
def test_model_info_alias_not_listed(model_info_stub: ModelInfoStub) -> None:
    provider = _stub_provider(
        model_info_stub, alias="missing", require_model_info=False
    )
    assert provider._deployments == []


@skip_if_no_openai_package
def test_model_info_cached_per_base_url_and_key(
    model_info_stub: ModelInfoStub,
) -> None:
    _stub_provider(model_info_stub)
    _stub_provider(model_info_stub, alias="other")
    assert len(model_info_stub.model_info_requests()) == 1
    _stub_provider(model_info_stub, api_key="sk-other")
    assert len(model_info_stub.model_info_requests()) == 2


@skip_if_no_openai_package
def test_model_info_fetch_skipped(model_info_stub: ModelInfoStub) -> None:
    assert _stub_provider(model_info_stub, model_info=False)._deployments is None
    placeholder = _stub_provider(model_info_stub, api_key=MODEL_INFO_LOOKUP_API_KEY)
    assert placeholder._deployments is None
    # headers read back from an eval log, which records them redacted
    from_log = _stub_provider(
        model_info_stub, default_headers={"x-gateway-token": "<redacted>"}
    )
    assert from_log._deployments is None
    from_log = _stub_provider(
        model_info_stub,
        base_url=model_info_stub.url.replace("//", "//<redacted>@", 1),
    )
    assert from_log._deployments is None
    assert model_info_stub.requests == []


# Key and team aliases ---------------------------------------------------------

ALIAS_ROWS = [
    {
        "model_name": "target-a",
        "litellm_params": {"model": "anthropic/claude-sonnet-4-5"},
        "model_info": {"max_input_tokens": 200000},
    },
    {
        "model_name": "target-b",
        "litellm_params": {"model": "openai/gpt-5"},
        "model_info": {"max_input_tokens": 272000},
    },
    {
        "model_name": "shadow",
        "litellm_params": {"model": "openai/gpt-5-mini"},
        "model_info": {"max_input_tokens": 272000},
    },
]


def _key_info(aliases: dict[str, str], team_id: str | None = None) -> Any:
    return (200, {"key": "hash", "info": {"aliases": aliases, "team_id": team_id}})


def _team_info(aliases: dict[str, str]) -> Any:
    return (
        200,
        {
            "team_id": "t1",
            "team_info": {
                "model_aliases": None,
                "litellm_model_table": {"model_aliases": aliases},
            },
        },
    )


def _key_alias_provider(
    stub: ModelInfoStub, alias: str, **model_args: Any
) -> LiteLLMProxyAPI:
    stub.body = json.dumps({"data": ALIAS_ROWS}).encode()
    return _stub_provider(stub, alias=alias, memoize=False, **model_args)


@skip_if_no_openai_package
def test_key_alias_resolves(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info({"my-alias": "target-a"})
    provider = _key_alias_provider(model_info_stub, "my-alias")
    assert provider._alias_target == "target-a"
    assert [d.model_name for d in provider._deployments or []] == ["target-a"]
    assert provider.canonical_name() == "anthropic/claude-sonnet-4-5"
    info = _get_model_info_direct("litellm-proxy/my-alias")
    assert info is not None and info.context_length == 200000
    # served at the proxy root, not under /v1
    paths = [r["path"] for r in model_info_stub.requests]
    assert paths == ["/v1/model/info", "/key/info"]
    assert model_info_stub.requests[1]["Authorization"] == "Bearer sk-stub"


@skip_if_no_openai_package
def test_team_alias_resolves(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info({}, team_id="t1")
    model_info_stub.team_info = _team_info({"team-alias": "target-a"})
    provider = _key_alias_provider(model_info_stub, "team-alias")
    assert provider._alias_target == "target-a"
    assert model_info_stub.requests[-1]["path"] == "/team/info?team_id=t1"


@skip_if_no_openai_package
def test_team_alias_wins_over_key_alias(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info({"both": "target-a"}, team_id="t1")
    model_info_stub.team_info = _team_info({"both": "target-b"})
    assert _key_alias_provider(model_info_stub, "both")._alias_target == "target-b"


@skip_if_no_openai_package
def test_key_alias_shadows_listed_model(model_info_stub: ModelInfoStub) -> None:
    # LiteLLM routes a key alias before looking at model names
    model_info_stub.key_info = _key_info({"shadow": "target-a"})
    provider = _key_alias_provider(model_info_stub, "shadow")
    assert provider.canonical_name() == "anthropic/claude-sonnet-4-5"


@skip_if_no_openai_package
def test_alias_chain_and_cycle(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info(
        {"k1": "k2", "k2": "target-a", "c1": "c2", "c2": "c1"}
    )
    assert _key_alias_provider(model_info_stub, "k1")._alias_target == "target-a"
    cycle = _key_alias_provider(model_info_stub, "c1", require_model_info=False)
    assert cycle._alias_target == "c2"
    assert cycle._deployments == []


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "key_aliases,team_aliases,alias,target",
    [
        # LiteLLM applies a team alias once, without following team chains
        ({}, {"t1": "target-b", "target-b": "target-a"}, "t1", "target-b"),
        # a key alias's target is not looked up in the team aliases
        ({"a": "target-b"}, {"target-b": "target-a"}, "a", "target-b"),
        # key aliases apply to the team alias's target
        ({"target-b": "target-a"}, {"t1": "target-b"}, "t1", "target-a"),
    ],
)
def test_alias_order_matches_litellm(
    model_info_stub: ModelInfoStub,
    key_aliases: dict[str, str],
    team_aliases: dict[str, str],
    alias: str,
    target: str,
) -> None:
    model_info_stub.key_info = _key_info(key_aliases, team_id="t1")
    model_info_stub.team_info = _team_info(team_aliases)
    assert _key_alias_provider(model_info_stub, alias)._routed_name() == target


@skip_if_no_openai_package
def test_alias_default_follows_target_route(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info({"fast": "target-b"})
    assert _key_alias_provider(model_info_stub, "fast").responses_api is True


@skip_if_no_openai_package
def test_alias_lookups_cached(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info({"my-alias": "target-a"})
    _key_alias_provider(model_info_stub, "my-alias")
    _key_alias_provider(model_info_stub, "target-a")
    paths = [r["path"] for r in model_info_stub.requests]
    assert paths.count("/key/info") == 1


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "key_info",
    [
        KEY_NOT_FOUND,
        # a proxy without a database, for the master key and for other keys
        (
            500,
            {
                "error": {
                    "message": "Database not connected. Connect a database to "
                    "your proxy",
                    "type": "internal_server_error",
                }
            },
        ),
        (400, {"error": {"message": "No connected db.", "type": "no_db_connection"}}),
    ],
)
def test_no_aliases_is_not_an_error(
    model_info_stub: ModelInfoStub, key_info: Any
) -> None:
    model_info_stub.key_info = key_info
    with pytest.raises(PrerequisiteError) as ex:
        _key_alias_provider(model_info_stub, "unlisted")
    assert "not an alias of the API key or its team" in str(ex.value)
    assert "could not be read" not in str(ex.value)


@skip_if_no_openai_package
def test_unexplained_key_info_500_without_a_database_is_no_aliases(
    model_info_stub: ModelInfoStub,
) -> None:
    model_info_stub.key_info = UNEXPLAINED_500
    model_info_stub.readiness = (200, {"status": "healthy", "db": "Not connected"})
    with pytest.raises(PrerequisiteError) as ex:
        _key_alias_provider(model_info_stub, "unlisted")
    assert "not an alias of the API key or its team" in str(ex.value)
    assert "could not be read" not in str(ex.value)
    paths = [r["path"] for r in model_info_stub.requests]
    assert paths == ["/v1/model/info", "/key/info", "/health/readiness"]


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "readiness",
    [
        # a gateway that doesn't serve it
        (404, {"detail": "Not Found"}),
        (200, b"<html></html>"),
        (200, ["ok"]),
        # no answer
        None,
    ],
)
def test_unexplained_key_info_500_is_reported_when_readiness_says_nothing(
    model_info_stub: ModelInfoStub, readiness: tuple[int, Any] | None
) -> None:
    model_info_stub.key_info = UNEXPLAINED_500
    model_info_stub.readiness = readiness
    with pytest.raises(PrerequisiteError) as ex:
        _key_alias_provider(model_info_stub, "unlisted")
    assert "could not be read" in str(ex.value)
    assert "HTTP 500: Internal server error" in str(ex.value)


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "key_info,team_info,cause",
    [
        (
            _key_info({}, team_id="t2"),
            (
                403,
                {"error": {"message": "Team key not authorized", "type": "auth_error"}},
            ),
            "HTTP 403: Team key not authorized",
        ),
        # a 404 that isn't LiteLLM's "no key record" (e.g. from a gateway)
        ((404, {"detail": "Not Found"}), KEY_NOT_FOUND, "HTTP 404"),
        # a proxy that has a database and fails
        (UNEXPLAINED_500, KEY_NOT_FOUND, "HTTP 500: Internal server error"),
        # a 500 that isn't LiteLLM's (e.g. from a gateway)
        ((500, {"detail": "Bad Gateway"}), KEY_NOT_FOUND, "HTTP 500"),
        ((403, UNEXPLAINED_500[1]), KEY_NOT_FOUND, "HTTP 403"),
    ],
)
def test_alias_read_failure_reported(
    model_info_stub: ModelInfoStub,
    monkeypatch: pytest.MonkeyPatch,
    key_info: Any,
    team_info: Any,
    cause: str,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    model_info_stub.key_info = key_info
    model_info_stub.team_info = team_info
    with pytest.raises(PrerequisiteError) as ex:
        _key_alias_provider(model_info_stub, "unlisted")
    assert "could not be read" in str(ex.value)
    assert cause in str(ex.value)
    # a listed model is still usable, with a warning that aliases were not
    # applied
    assert _key_alias_provider(model_info_stub, "target-a")._deployments
    [warning] = warnings
    assert "Could not read the key and team model aliases" in warning
    assert cause in warning
    # only LiteLLM's unexplained 500 leaves the cause open
    asked = any("/health/readiness" in r["path"] for r in model_info_stub.requests)
    assert asked == (key_info == UNEXPLAINED_500)


@skip_if_no_openai_package
def test_alias_target_not_listed(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info({"gone": "retired-model"})
    with pytest.raises(PrerequisiteError, match="alias for 'retired-model'"):
        _key_alias_provider(model_info_stub, "gone")
    provider = _key_alias_provider(model_info_stub, "gone", require_model_info=False)
    assert provider.canonical_name() == "retired-model"
    assert provider.model_family() == "retired-model"


@skip_if_no_openai_package
def test_alias_model_info_error_names_target(model_info_stub: ModelInfoStub) -> None:
    model_info_stub.key_info = _key_info({"fast": "target-x"})
    model_info_stub.body = json.dumps(
        {"data": [_row("target-x", "openai/orion-22")]}
    ).encode()
    with pytest.raises(PrerequisiteError) as ex:
        _stub_provider(model_info_stub, alias="fast", memoize=False)
    message = str(ex.value)
    assert "model 'fast' (a key or team alias for 'target-x')" in message
    assert "add model_info to the 'target-x' deployment" in message


@skip_if_no_openai_package
def test_alias_vendor_from_target(model_info_stub: ModelInfoStub) -> None:
    # an opaque upstream: the target's name is the best evidence of the vendor
    model_info_stub.key_info = _key_info({"gpt-fast": "claude-x"})
    arn = "bedrock/arn:aws:bedrock:us-east-1:1:application-inference-profile/x"
    model_info_stub.body = json.dumps(
        {"data": [_row("claude-x", arn, max_input_tokens=200000)]}
    ).encode()
    provider = _stub_provider(model_info_stub, alias="gpt-fast", memoize=False)
    assert provider._vendor == "anthropic"


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "suffix,key_info_path",
    [("", "/key/info"), ("/v1/", "/key/info"), ("/litellm/v1", "/litellm/key/info")],
)
def test_alias_urls(
    model_info_stub: ModelInfoStub, suffix: str, key_info_path: str
) -> None:
    root = model_info_stub.url.removesuffix("/v1")
    model_info_stub.key_info = _key_info({"my-alias": "target-a"})
    _key_alias_provider(model_info_stub, "target-a", base_url=root + suffix)
    paths = [r["path"] for r in model_info_stub.requests]
    assert key_info_path in paths


DB_PROXY_CONFIG: dict[str, Any] = {
    "model_list": [
        {
            "model_name": name,
            "litellm_params": {
                "model": model,
                "api_key": "fake",
                "mock_response": name,
            },
        }
        for name, model in [
            ("target-a", "openai/gpt-5"),
            ("target-b", "anthropic/claude-sonnet-4-5"),
            ("shadow", "openai/gpt-5-mini"),
        ]
    ]
}


class AliasKeys(NamedTuple):
    proxy: LiteLLMProxy
    key: str
    """A virtual key with key aliases."""

    team_key: str
    """A key of a team with team aliases."""


@pytest.fixture(scope="module")
def alias_keys(tmp_path_factory: pytest.TempPathFactory) -> Iterator[AliasKeys]:
    with run_litellm_proxy(
        tmp_path_factory.mktemp("litellm-db"), DB_PROXY_CONFIG, database=True
    ) as proxy:
        admin = {"Authorization": f"Bearer {proxy.api_key}"}
        root = proxy.base_url.removesuffix("/v1")

        def post(path: str, body: dict[str, Any]) -> dict[str, Any]:
            response = httpx.post(f"{root}{path}", json=body, headers=admin, timeout=60)
            response.raise_for_status()
            result: dict[str, Any] = response.json()
            return result

        key = post(
            "/key/generate",
            {"aliases": {"key-alias": "target-a", "shadow": "target-a"}},
        )
        team = post("/team/new", {"model_aliases": {"team-alias": "target-b"}})
        team_key = post("/key/generate", {"team_id": team["team_id"]})
        yield AliasKeys(proxy=proxy, key=key["key"], team_key=team_key["key"])


@skip_if_no_openai_package
@skip_if_no_litellm_proxy_database
@pytest.mark.parametrize(
    "alias,team,target,canonical",
    [
        ("key-alias", False, "target-a", "openai/gpt-5"),
        # the key alias wins over the listed model of the same name
        ("shadow", False, "target-a", "openai/gpt-5"),
        ("team-alias", True, "target-b", "anthropic/claude-sonnet-4-5"),
    ],
)
async def test_aliases_through_proxy(
    alias_keys: AliasKeys,
    clear_model_info_cache: None,
    alias: str,
    team: bool,
    target: str,
    canonical: str,
) -> None:
    model = get_model(
        f"litellm-proxy/{alias}",
        base_url=alias_keys.proxy.base_url,
        api_key=alias_keys.team_key if team else alias_keys.key,
        # LiteLLM's mock_response can't stream Responses
        stream=False,
        memoize=False,
    )
    api = _proxy_api(model)
    assert api._alias_target == target
    assert api.canonical_name() == canonical
    # the proxy routes the alias to the same deployment (its mock response)
    output = await model.generate("Hello")
    assert output.completion == target


# Responses API default -------------------------------------------------------

VLLM_BASE = "http://vllm.internal:8000/v1"


def _route_row(
    model: str,
    *,
    alias: str = "m",
    custom_llm_provider: str | None = None,
    api_base: str | None = None,
    base_model: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"model": model}
    if custom_llm_provider:
        params["custom_llm_provider"] = custom_llm_provider
    if api_base:
        params["api_base"] = api_base
    info: dict[str, Any] = {"max_input_tokens": 200000}
    if base_model:
        info["base_model"] = base_model
    return {"model_name": alias, "litellm_params": params, "model_info": info}


def _route_provider(
    stub: ModelInfoStub, rows: list[dict[str, Any]], **model_args: Any
) -> LiteLLMProxyAPI:
    stub.body = json.dumps({"data": rows}).encode()
    _litellm_proxy_model_info._clear_cache()
    return _stub_provider(stub, alias="m", memoize=False, **model_args)


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "rows,expected",
    [
        ([_route_row("openai/gpt-5.5")], True),
        ([_route_row("gpt-5")], True),
        ([_route_row("openai/o3")], True),
        ([_route_row("openai/codex-mini-latest")], True),
        ([_route_row("openai/responses/gpt-5")], True),
        ([_route_row("openai/gpt-5", api_base="https://api.openai.com/v1")], True),
        ([_route_row("openai/gpt-5", api_base="https://us.api.openai.com/v1")], True),
        ([_route_row("openai/gpt-5", custom_llm_provider="openai")], True),
        # later GPT versions, including ones Inspect's database doesn't know
        ([_route_row("openai/gpt-6-astra")], True),
        ([_route_row("openai/gpt-7")], True),
        ([_route_row("openai/orion-22", base_model="openai/gpt-6-astra")], True),
        # an unrecognized name may be another server behind OPENAI_API_BASE
        ([_route_row("openai/orion-22")], False),
        ([_route_row("azure/orion-22", api_base="https://x.azure.com")], False),
        ([_route_row("openai/text-embedding-3-large")], False),
        ([_route_row("openai/gpt-4.1")], False),
        ([_route_row("openai/gpt-oss-120b")], False),
        ([_route_row("azure/gpt-5", api_base="https://x.openai.azure.com")], False),
        ([_route_row("openai/gpt-5", api_base=VLLM_BASE)], False),
        (
            [
                _route_row(
                    "my-served-model",
                    custom_llm_provider="openai",
                    api_base=VLLM_BASE,
                    base_model="openai/gpt-5",
                )
            ],
            False,
        ),
        (
            [_route_row("anthropic/claude-sonnet-5", base_model="openai/gpt-5")],
            False,
        ),
        ([_route_row("openai/gpt-5"), _route_row("azure/gpt-5")], False),
        ([_route_row("anthropic/claude-sonnet-5")], False),
        # xAI's own API, for Grok 4 and later (including codenames)
        ([_route_row("xai/grok-4.7")], True),
        ([_route_row("xai/grok-4-1-fast-reasoning")], True),
        ([_route_row("xai/grok-4.7", api_base="https://api.x.ai/v1")], True),
        ([_route_row("xai/sherlock-think", base_model="xai/grok-4.7")], True),
        ([_route_row("xai/grok-3-mini")], False),
        ([_route_row("xai/grok-4.7", api_base=VLLM_BASE)], False),
        ([_route_row("openrouter/x-ai/grok-4.7")], False),
        ([_route_row("xai/grok-4.7"), _route_row("openai/gpt-5")], False),
        # the Meta Model API, for every model
        ([_route_row("meta/muse-wonder-1.0")], True),
        ([_route_row("meta/muse-spark-1.3", api_base="https://api.meta.ai/v1")], True),
        ([_route_row("meta/muse-wonder-1.0", api_base=VLLM_BASE)], False),
        ([_route_row("openrouter/meta/muse-spark-1.3")], False),
    ],
)
def test_responses_default_route(
    model_info_stub: ModelInfoStub, rows: list[dict[str, Any]], expected: bool
) -> None:
    assert bool(_route_provider(model_info_stub, rows).responses_api) is expected


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "model_args,config",
    [
        ({"responses_api": False}, GenerateConfig()),
        ({"emulate_tools": True}, GenerateConfig()),
        ({}, GenerateConfig(num_choices=2)),
        ({"model_info": False}, GenerateConfig()),
    ],
)
def test_responses_default_off(
    model_info_stub: ModelInfoStub, model_args: dict[str, Any], config: GenerateConfig
) -> None:
    provider = _route_provider(
        model_info_stub, [_route_row("openai/gpt-5")], config=config, **model_args
    )
    assert not provider.responses_api


@skip_if_no_openai_package
def test_responses_explicit_kept_for_other_routes(
    model_info_stub: ModelInfoStub,
) -> None:
    provider = _route_provider(
        model_info_stub, [_route_row("anthropic/claude-sonnet-5")], responses_api=True
    )
    assert provider.responses_api is True


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "row,model_args,streams",
    [
        # Responses to OpenAI streams, by default or explicitly
        (_route_row("openai/gpt-5"), {}, True),
        (_route_row("openai/gpt-5.5"), {"responses_api": True}, True),
        # as does Responses to xAI
        (_route_row("xai/grok-4.7"), {}, True),
        (_route_row("meta/muse-wonder-1.0"), {}, True),
        # Responses to other upstreams doesn't (LiteLLM #43010)
        (_route_row("anthropic/claude-sonnet-5"), {"responses_api": True}, False),
        (
            _route_row("openai/gpt-5", api_base=VLLM_BASE),
            {"responses_api": True},
            False,
        ),
        # Chat Completions streams for every upstream
        (_route_row("openai/gpt-4.1"), {}, True),
        (_route_row("openai/gpt-5"), {"responses_api": False}, True),
        # an explicit stream arg wins
        (_route_row("openai/gpt-5"), {"stream": False}, False),
    ],
)
def test_responses_streaming(
    model_info_stub: ModelInfoStub,
    row: dict[str, Any],
    model_args: dict[str, Any],
    streams: bool,
) -> None:
    provider = _route_provider(model_info_stub, [row], **model_args)
    assert provider.resolve_stream(GenerateConfig()) is streams


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "model,active,headers,expected",
    [
        ("xai/grok-4.7", True, None, {"x-grok-conv-id": "sample-uuid-1"}),
        (
            "xai/grok-4.7",
            True,
            {"x-other": "1"},
            {"x-grok-conv-id": "sample-uuid-1", "x-other": "1"},
        ),
        # a caller-supplied header wins
        ("xai/grok-4.7", True, {"X-Grok-Conv-Id": "mine"}, {"X-Grok-Conv-Id": "mine"}),
        # no conversation to key on outside a sample
        ("xai/grok-4.7", False, None, None),
        ("anthropic/claude-sonnet-5", True, None, None),
    ],
)
def test_grok_conv_id_header(
    model_info_stub: ModelInfoStub,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    active: bool,
    headers: dict[str, str] | None,
    expected: dict[str, str] | None,
) -> None:
    monkeypatch.setattr(
        litellm_proxy_module,
        "sample_active",
        lambda: SimpleNamespace(sample_uuid="sample-uuid-1") if active else None,
    )
    provider = _route_provider(model_info_stub, [_route_row(model)])
    config = provider._with_grok_conv_id(GenerateConfig(extra_headers=headers))
    assert config.extra_headers == expected


WEATHER_TOOL = ToolInfo(name="get_weather", description="Get the weather.")


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "tool_choice,sent_tools,sent_choice",
    [
        ("auto", 1, "auto"),
        ("any", 1, "auto"),
        (ToolFunction(name="get_weather"), 1, "auto"),
        # the API rejects "none", so the tools are left out instead
        ("none", 0, "none"),
    ],
)
def test_meta_tool_choice(
    model_info_stub: ModelInfoStub,
    tool_choice: ToolChoice,
    sent_tools: int,
    sent_choice: ToolChoice,
) -> None:
    provider = _route_provider(model_info_stub, [_route_row("meta/muse-wonder-1.0")])
    tools, choice, _ = provider.resolve_tools(
        [WEATHER_TOOL], tool_choice, GenerateConfig()
    )
    assert (len(tools), choice) == (sent_tools, sent_choice)


@skip_if_no_openai_package
def test_meta_drops_unsupported_parameters(
    model_info_stub: ModelInfoStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(inspect_logger, "_warned", [])
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    provider = _route_provider(
        model_info_stub, [_route_row("meta/muse-wonder-1.0")], responses_api=False
    )
    config = GenerateConfig(
        logprobs=True, top_logprobs=2, stop_seqs=["x"], num_choices=2, temperature=0.5
    )
    _, _, resolved = provider.resolve_tools([], "none", config)
    assert resolved.logprobs is None and resolved.top_logprobs is None
    params = provider.completion_params(resolved, tools=False)
    assert "stop" not in params and "n" not in params
    assert params["temperature"] == 0.5
    assert len(warnings) == 4


@skip_if_no_openai_package
def test_meta_shaping_only_for_meta(model_info_stub: ModelInfoStub) -> None:
    provider = _route_provider(model_info_stub, [_route_row("openai/gpt-4.1")])
    config = GenerateConfig(logprobs=True, stop_seqs=["x"])
    tools, choice, resolved = provider.resolve_tools([WEATHER_TOOL], "any", config)
    assert (len(tools), choice, resolved.logprobs) == (1, "any", True)
    assert "stop" in provider.completion_params(resolved, tools=True)


def _wire_tool_types(provider: LiteLLMProxyAPI, tools: list[Tool]) -> dict[str, str]:
    """Tool name to the type it is sent as on the Responses API."""
    config = GenerateConfig()
    resolved, _, _ = provider.resolve_tools(get_tools_info(tools), "auto", config)
    params = openai_responses_tools(resolved, provider.model_family(), config)
    return {str(param.get("name", param["type"])): param["type"] for param in params}


@skip_if_no_openai_package
# gpt-5.5 has native computer use and code interpreter; gpt-5 only the latter
@pytest.mark.parametrize("model", ["openai/gpt-5.5", "openai/gpt-5"])
def test_responses_default_hosts_only_web_search(
    model_info_stub: ModelInfoStub, model: str
) -> None:
    provider = _route_provider(model_info_stub, [_route_row(model)])
    assert provider.responses_api is True
    types = _wire_tool_types(provider, [web_search(), computer(), code_execution()])
    # OpenAI hosts web search; the other tools are function tools, as on
    # Chat Completions
    assert types == {
        "web_search": "web_search",
        "computer": "function",
        "code_execution": "function",
    }


@skip_if_no_openai_package
def test_chat_tools_unchanged(model_info_stub: ModelInfoStub) -> None:
    provider = _route_provider(model_info_stub, [_route_row("openai/gpt-4.1")])
    tools = get_tools_info([computer(), code_execution()])
    resolved, _, _ = provider.resolve_tools(tools, "auto", GenerateConfig())
    assert resolved == tools


@skip_if_no_openai_package
def test_responses_default_claims_web_search(model_info_stub: ModelInfoStub) -> None:
    provider = _route_provider(model_info_stub, [_route_row("openai/gpt-5.5")])
    _resolve_search_tools(provider, web_search())
    # a route the default doesn't cover still gets the error, and its hint
    azure = _route_provider(
        model_info_stub, [_route_row("azure/gpt-5", api_base="https://x.azure.com")]
    )
    with pytest.raises(PrerequisiteError, match="responses_api=true"):
        _resolve_search_tools(azure, web_search())


@skip_if_no_openai_package
def test_model_info_arg_must_be_bool(model_info_stub: ModelInfoStub) -> None:
    with pytest.raises(ValueError, match="model_info must be a bool"):
        _stub_provider(model_info_stub, model_info="no")


@skip_if_no_openai_package
def test_model_info_base_url_alias(
    model_info_stub: ModelInfoStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(LITELLM_PROXY_BASE_URL, raising=False)
    monkeypatch.setenv(LITELLM_PROXY_API_BASE, model_info_stub.url)
    provider = _proxy_api(get_model("litellm-proxy/claude", api_key="sk-stub"))
    assert provider.base_url == model_info_stub.url
    assert len(provider._deployments or []) == 2


@pytest.mark.parametrize(
    "status,body,cause",
    [
        (401, b"{}", "HTTP 401; the proxy rejected the API key"),
        (500, b"boom", "HTTP 500: boom"),
        (
            500,
            b'{"error": {"message": "Internal error", "code": "500"}}',
            "HTTP 500: Internal error",
        ),
        (200, b"<html>", "the response is not JSON"),
        (200, b'{"models": []}', "the response has no 'data' list"),
        (200, b'{"data": [{"litellm_params": {}}]}', "unexpected deployment row"),
    ],
)
@skip_if_no_openai_package
def test_model_info_fetch_errors(
    model_info_stub: ModelInfoStub, status: int, body: bytes, cause: str
) -> None:
    model_info_stub.status = status
    model_info_stub.body = body
    _assert_fetch_error(lambda: _stub_provider(model_info_stub), cause)


@skip_if_no_openai_package
def test_model_info_fetch_timeout(
    model_info_stub: ModelInfoStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_litellm_proxy_model_info, "MODEL_INFO_TIMEOUT", 0.2)
    model_info_stub.hang = True
    _assert_fetch_error(
        lambda: _stub_provider(model_info_stub), "no response within 0.2s"
    )


@skip_if_no_openai_package
def test_model_info_fetch_connection_refused(clear_model_info_cache: None) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    _assert_fetch_error(
        lambda: get_model(
            "litellm-proxy/claude",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-stub",
        ),
        "ConnectError",
    )


@skip_if_no_openai_package
def test_model_info_fetch_error_redacts_url_credentials(
    clear_model_info_cache: None,
) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(PrerequisiteError) as ex:
        get_model(
            "litellm-proxy/claude",
            base_url=f"http://user:URLSECRET@127.0.0.1:{port}/v1",
            api_key="sk-stub",
        )
    message = str(ex.value.message)
    assert f"http://<redacted>@127.0.0.1:{port}/v1/model/info" in message
    assert "URLSECRET" not in message


def _assert_fetch_error(construct: Any, cause: str) -> None:
    with pytest.raises(PrerequisiteError) as ex:
        construct()
    message = str(ex.value.message)
    assert "/model/info" in message
    assert cause in message
    assert "-M model_info=false" in message


# Reasoning conversion ---------------------------------------------------------

THINKING = {"type": "thinking", "thinking": "Let me think.", "signature": "sig-1"}
REDACTED = {"type": "redacted_thinking", "data": "opaque-1"}
TOOL_CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "get_weather", "arguments": '{"city": "Oslo"}'},
}


def _provider() -> LiteLLMProxyAPI:
    api = get_model(
        "litellm-proxy/claude",
        base_url="http://localhost:4000/v1",
        api_key="key",
        model_info=False,
    ).api
    assert isinstance(api, LiteLLMProxyAPI)
    return api


def _completion(message: dict[str, Any]) -> Any:
    from openai.types.chat import ChatCompletion

    return ChatCompletion.model_validate(
        {
            "id": "c1",
            "object": "chat.completion",
            "created": 0,
            "model": "claude",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {"role": "assistant"} | message,
                }
            ],
        }
    )


def _assistant(message: dict[str, Any]) -> ChatMessageAssistant:
    [choice] = _provider().chat_choices_from_completion(_completion(message), [])
    return choice.message


@skip_if_no_openai_package
def test_litellm_proxy_reads_thinking_blocks() -> None:
    message = _assistant(
        {
            "content": "Checking.",
            # LiteLLM's reasoning_content is the text of the blocks
            "reasoning_content": "Let me think.",
            "thinking_blocks": [THINKING, REDACTED],
            "tool_calls": [TOOL_CALL],
        }
    )
    assert message.content == [
        ContentReasoning(
            reasoning="Let me think.", signature="sig-1", internal="thinking_blocks"
        ),
        ContentReasoning(
            reasoning="opaque-1", redacted=True, internal="thinking_blocks"
        ),
        ContentText(text="Checking."),
    ]


@skip_if_no_openai_package
def test_litellm_proxy_reads_redacted_only_thinking() -> None:
    message = _assistant({"content": "Done.", "thinking_blocks": [REDACTED]})
    assert message.content == [
        ContentReasoning(
            reasoning="opaque-1", redacted=True, internal="thinking_blocks"
        ),
        ContentText(text="Done."),
    ]


@skip_if_no_openai_package
def test_litellm_proxy_reads_thought_signatures() -> None:
    message = _assistant(
        {
            "content": "Answer.",
            "reasoning_content": "Thought summary.",
            "provider_specific_fields": {"thought_signatures": ["gsig-1"]},
        }
    )
    assert message.content == [
        ContentReasoning(
            reasoning="gsig-1", redacted=True, internal="thought_signatures"
        ),
        ContentReasoning(reasoning="Thought summary.", internal="reasoning_content"),
        ContentText(text="Answer."),
    ]


@skip_if_no_openai_package
async def test_litellm_proxy_replays_litellm_reasoning_fields() -> None:
    provider = _provider()
    returned = {
        "content": "Answer.",
        "reasoning_content": "Let me think.",
        "thinking_blocks": [THINKING, REDACTED],
        "provider_specific_fields": {"thought_signatures": ["gsig-1"]},
        "tool_calls": [TOOL_CALL],
    }
    message = _assistant(returned)
    [_, replayed] = await provider.messages_to_openai(
        [ChatMessageUser(content="Hi"), message]
    )
    assert replayed["role"] == "assistant"
    replayed_dict = dict(replayed)
    assert replayed_dict["thinking_blocks"] == returned["thinking_blocks"]
    assert replayed_dict["reasoning_content"] == "Let me think."
    assert replayed_dict["provider_specific_fields"] == {
        "thought_signatures": ["gsig-1"]
    }
    # the text goes back exactly as returned, without the reasoning
    assert replayed_dict["content"] == "Answer."


@skip_if_no_openai_package
async def test_litellm_proxy_replays_reasoning_content_unchanged() -> None:
    # open models return reasoning_content only, which goes back as is
    message = _assistant({"content": "Answer.", "reasoning_content": "Because."})
    [replayed] = await _provider().messages_to_openai([message])
    replayed_dict = dict(replayed)
    assert replayed_dict["reasoning_content"] == "Because."
    assert "thinking_blocks" not in replayed_dict


@skip_if_no_openai_package
async def test_litellm_proxy_replays_text_parts_joined() -> None:
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(
                reasoning="Hmm.", signature="s", internal="thinking_blocks"
            ),
            ContentText(text="First. "),
            ContentText(text="Second."),
        ]
    )
    [replayed] = await _provider().messages_to_openai([message])
    assert dict(replayed)["content"] == "First. Second."


@skip_if_no_openai_package
async def test_litellm_proxy_replays_other_reasoning_as_base() -> None:
    # reasoning LiteLLM did not return goes into the text, as for other providers
    message = ChatMessageAssistant(
        content=[ContentReasoning(reasoning="Hmm."), ContentText(text="Answer.")]
    )
    [replayed] = await _provider().messages_to_openai([message])
    assert "<think>" in str(dict(replayed)["content"])


def _accumulate(*entries: dict[str, Any]) -> list[dict[str, Any]]:
    accumulator = ThinkingBlocksAccumulator()
    for entry in entries:
        accumulator.add(entry)
    return accumulator.blocks()


def test_thinking_blocks_accumulator_signature_repeats_text() -> None:
    # current LiteLLM: the signature entry repeats the block's full text
    assert _accumulate(
        {"type": "thinking", "thinking": "Let me "},
        {"type": "thinking", "thinking": "think."},
        {"type": "thinking", "thinking": "Let me think.", "signature": "sig-1"},
    ) == [THINKING]


def test_thinking_blocks_accumulator_signature_without_text() -> None:
    assert _accumulate(
        {"type": "thinking", "thinking": "Let me "},
        {"type": "thinking", "thinking": "think."},
        {"type": "thinking", "signature": "sig-1"},
    ) == [THINKING]


def test_thinking_blocks_accumulator_signature_with_last_delta() -> None:
    assert _accumulate(
        {"type": "thinking", "thinking": "Let me "},
        {"type": "thinking", "thinking": "think.", "signature": "sig-1"},
    ) == [THINKING]


def test_thinking_blocks_accumulator_separates_blocks() -> None:
    assert _accumulate(
        REDACTED,
        {"type": "thinking", "thinking": "Let me think."},
        {"type": "thinking", "thinking": "Let me think.", "signature": "sig-1"},
        {"type": "redacted_thinking", "data": "opaque-2"},
        {"type": "thinking", "thinking": "Unsigned."},
    ) == [
        REDACTED,
        THINKING,
        {"type": "redacted_thinking", "data": "opaque-2"},
        {"type": "thinking", "thinking": "Unsigned."},
    ]


def test_thinking_blocks_accumulator_many_summary_deltas() -> None:
    # summarized thinking streams one entry per small delta (1,181 in one
    # live run), then the signature entry repeating the whole text
    words = [f"word{i} " for i in range(1200)]
    summary = "".join(words)
    assert _accumulate(
        *({"type": "thinking", "thinking": word} for word in words),
        {"type": "thinking", "thinking": summary, "signature": "sig-1"},
    ) == [{"type": "thinking", "thinking": summary, "signature": "sig-1"}]


def test_thinking_blocks_accumulator_omitted_text() -> None:
    # omitted thinking: a signature entry with no text and no deltas before it
    assert _accumulate({"type": "thinking", "thinking": "", "signature": "sig-1"}) == [
        {"type": "thinking", "thinking": "", "signature": "sig-1"}
    ]


def test_thinking_blocks_accumulator_no_blocks() -> None:
    # at low effort Claude may not think at all
    assert _accumulate() == []


def _chunk(delta: dict[str, Any], finish_reason: str | None = None) -> Any:
    from openai.types.chat import ChatCompletionChunk

    return ChatCompletionChunk.model_validate(
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "claude",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
    )


@skip_if_no_openai_package
async def test_litellm_proxy_streams_thinking_blocks() -> None:
    def thinking(entry: dict[str, Any], reasoning_content: str) -> dict[str, Any]:
        # LiteLLM sends each entry both on the delta and in its
        # provider_specific_fields
        return {
            "reasoning_content": reasoning_content,
            "thinking_blocks": [entry],
            "provider_specific_fields": {"thinking_blocks": [entry]},
        }

    chunks = [
        _chunk({"role": "assistant"} | thinking(REDACTED, "")),
        _chunk(thinking({"type": "thinking", "thinking": "Let me "}, "Let me ")),
        _chunk(thinking({"type": "thinking", "thinking": "think."}, "think.")),
        _chunk(thinking(THINKING, "")),
        _chunk({"content": "Answer."}, finish_reason="stop"),
    ]

    async def stream() -> AsyncIterator[Any]:
        for chunk in chunks:
            yield chunk

    completion = await _provider().stream_completion(stream())
    message = completion.choices[0].message
    assert message.model_extra is not None
    assert message.model_extra["thinking_blocks"] == [REDACTED, THINKING]
    assert message.model_extra.get("provider_specific_fields") == {}
    assert getattr(message, "reasoning_content") == "Let me think."
    assert message.content == "Answer."


@skip_if_no_openai_package
async def test_litellm_proxy_thinking_block_before_stream_error_is_not_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thinking block is output, though the thinking-block wrapper removes it before the stream helper sees the chunk."""
    block = dict(
        message="Your prompt was blocked by our content policy.",
        type="invalid_request_error",
        code="content_policy_violation",
    )
    error = APIError(
        message="blocked",
        request=httpx2.Request("POST", "http://localhost:4000/v1"),
        body=block,
    )
    chunks = [
        _chunk(
            {
                "role": "assistant",
                "reasoning_content": "",
                "thinking_blocks": [REDACTED],
                "provider_specific_fields": {"thinking_blocks": [REDACTED]},
            }
        )
    ]

    class _Stream:
        async def __aenter__(self) -> "_Stream":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def __aiter__(self) -> Any:
            async def gen() -> Any:
                for chunk in chunks:
                    yield chunk
                raise error

            return gen()

    api = _provider()

    async def create(**kwargs: Any) -> _Stream:
        assert kwargs.get("stream") is True
        return _Stream()

    monkeypatch.setattr(api.client.chat.completions, "create", create)
    result = await api.generate(
        [ChatMessageUser(content="Hi")], [], "none", GenerateConfig()
    )
    assert isinstance(result, tuple)
    output = result[0]
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output._rejection is False


def _one_hour_cache_write_chunk() -> Any:
    """A usage chunk reporting 2,000 cache-write tokens written with a 1-hour TTL."""
    from openai.types.chat import ChatCompletionChunk

    return ChatCompletionChunk.model_validate(
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "claude",
            "choices": [],
            "usage": {
                "prompt_tokens": 2100,
                "completion_tokens": 5,
                "total_tokens": 2105,
                "prompt_tokens_details": {
                    "cached_tokens": 0,
                    "cache_write_tokens": 2000,
                    "cache_creation_token_details": {
                        "ephemeral_5m_input_tokens": 0,
                        "ephemeral_1h_input_tokens": 2000,
                    },
                },
            },
        }
    )


def _content_policy_stream_error() -> APIError:
    return APIError(
        message="blocked",
        request=httpx2.Request("POST", "http://localhost:4000/v1"),
        body=dict(
            message="Your prompt was blocked by our content policy.",
            type="invalid_request_error",
            code="content_policy_violation",
        ),
    )


class _ChunkStream:
    """A stream of chunks that raises `error` (if any) after them."""

    def __init__(self, chunks: list[Any], error: Exception | None) -> None:
        self._chunks = chunks
        self._error = error

    async def __aenter__(self) -> "_ChunkStream":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def __aiter__(self) -> Any:
        async def gen() -> Any:
            for chunk in self._chunks:
                yield chunk
            if self._error is not None:
                raise self._error

        return gen()


@skip_if_no_openai_package
async def test_litellm_proxy_recovered_usage_keeps_cache_write_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Usage carried to a converted stream error is priced at the cache-write TTL it reports, as a completed stream's is."""
    usage_chunk = _one_hour_cache_write_chunk()
    error = _content_policy_stream_error()
    content = _chunk({"role": "assistant", "content": "par"})
    streams = [
        _ChunkStream([content, _chunk({}, finish_reason="stop"), usage_chunk], None),
        _ChunkStream([content, usage_chunk], error),
    ]
    api = _alias_provider("claude-metis")

    async def create(**kwargs: Any) -> _ChunkStream:
        assert kwargs.get("stream") is True
        return streams.pop(0)

    monkeypatch.setattr(api.client.chat.completions, "create", create)
    cost = ModelCost(input=3, output=15, input_cache_write=3.75, input_cache_read=0.3)
    billed: list[tuple[str | None, float]] = []
    for stop_reason in ("stop", "content_filter"):
        result = await api.generate(
            [ChatMessageUser(content="Hi")], [], "none", GenerateConfig()
        )
        assert isinstance(result, tuple)
        output = result[0]
        assert isinstance(output, ModelOutput)
        assert output.stop_reason == stop_reason
        assert output.usage is not None
        assert output.usage.input_tokens_cache_write == 2000
        ttl = api.cache_write_ttl()
        billed.append((ttl, compute_model_cost(cost, output.usage, ttl)))
    assert billed[0][0] == "1h"
    assert billed[1] == billed[0]


# Upstream model resolution -----------------------------------------------------

# upstream model string (litellm_params.model or base_model) -> Inspect database
# key, covering the name forms in design/litellm-proxy.md
UPSTREAM_CASES = [
    ("anthropic/claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
    ("anthropic/claude-sonnet-4-5-20250929", "anthropic/claude-sonnet-4-5-20250929"),
    ("openai/gpt-5", "openai/gpt-5"),
    ("openai/o3", "openai/o3"),
    ("gemini/gemini-2.5-pro", "google/gemini-2.5-pro"),
    ("xai/grok-4", "grok/grok-4"),
    ("meta/muse-spark-1.3", "meta/muse-spark-1.3"),
    ("openrouter/meta/muse-spark-1.3", "meta/muse-spark-1.3"),
    ("hosted_vllm/muse-spark-1.2", "meta/muse-spark-1.2"),
    ("mistral/mistral-small-2506", "mistral/mistral-small-2506"),
    ("deepseek/deepseek-reasoner", "DeepSeek/deepseek-reasoner"),
    ("moonshot/kimi-k2.6", "moonshotai/kimi-k2.6"),
    ("zai/glm-5.3", "z-ai/glm-5.3"),
    ("claude-opus-4-5", "anthropic/claude-opus-4-5"),
    ("gpt-4o", "openai/gpt-4o"),
    ("chatgpt/gpt-5", "openai/gpt-5"),
    ("openai/responses/gpt-5.1", "openai/gpt-5.1"),
    ("openai/ft:gpt-4o-2024-08-06:my-org::abc123", "openai/gpt-4o-2024-08-06"),
    ("text-completion-openai/gpt-3.5-turbo", "openai/gpt-3.5-turbo"),
    (
        "bedrock/anthropic.claude-sonnet-4-5-20250929-v1:0",
        "anthropic/claude-sonnet-4-5-20250929",
    ),
    (
        "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "anthropic/claude-sonnet-4-5-20250929",
    ),
    (
        "bedrock/global.anthropic.claude-opus-4-5-20251101-v1:0",
        "anthropic/claude-opus-4-5-20251101",
    ),
    (
        "bedrock/converse/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "anthropic/claude-sonnet-4-5-20250929",
    ),
    (
        "bedrock/invoke/anthropic.claude-3-5-sonnet-20240620-v1:0",
        "anthropic/claude-3-5-sonnet-20240620",
    ),
    (
        "bedrock_converse/eu.anthropic.claude-3-7-sonnet-20250219-v1:0",
        "anthropic/claude-3-7-sonnet-20250219",
    ),
    (
        "bedrock/us-gov-west-1/anthropic.claude-sonnet-4-5-20250929-v1:0",
        "anthropic/claude-sonnet-4-5-20250929",
    ),
    ("bedrock/us.anthropic.claude-opus-4-6-v1[1m]", "anthropic/claude-opus-4-6"),
    (
        "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0:51k",
        "anthropic/claude-3-5-sonnet-20241022",
    ),
    (
        "bedrock/arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-4-5-20250929-v1:0",
        "anthropic/claude-sonnet-4-5-20250929",
    ),
    (
        "bedrock/arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123",
        None,
    ),
    ("bedrock/converse/openai.gpt-oss-120b-1:0", "openai/gpt-oss-120b"),
    ("bedrock/meta.llama3-3-70b-instruct-v1:0", "meta-llama/Llama-3.3-70B-Instruct"),
    (
        "bedrock/us.meta.llama4-scout-17b-instruct-v1:0",
        "meta-llama/Llama-4-Scout-17B-16E-Instruct",
    ),
    (
        "bedrock/mistral.mixtral-8x7b-instruct-v0:1",
        "mistralai/Mixtral-8x7B-Instruct-v0.1",
    ),
    ("bedrock/deepseek.r1-v1:0", "deepseek-ai/DeepSeek-R1"),
    ("bedrock/qwen.qwen3-32b-v1:0", "Qwen/Qwen3-32B"),
    ("bedrock/moonshot.kimi-k2-thinking", "moonshotai/Kimi-K2-Thinking"),
    ("bedrock/nvidia.nemotron-nano-9b-v2", "nvidia/NVIDIA-Nemotron-Nano-9B-v2"),
    ("bedrock/amazon.nova-pro-v1:0", None),
    ("vertex_ai/claude-opus-4-5@20251101", "anthropic/claude-opus-4-5@20251101"),
    ("vertex_ai/claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
    ("vertex_ai/gemini-2.5-flash", "google/gemini-2.5-flash"),
    ("vertex_ai/gemini-1.5-pro-002", "google/gemini-1.5-pro-002"),
    ("vertex_ai_beta/gemini-3.1-pro-preview", "google/gemini-3.1-pro-preview"),
    ("vertex_ai/openai/gpt-oss-120b-maas", "openai/gpt-oss-120b"),
    ("vertex_ai/deepseek-ai/deepseek-r1-0528-maas", "deepseek-ai/DeepSeek-R1-0528"),
    ("azure/gpt-5", "openai/gpt-5"),
    ("azure/responses/gpt-5.1", "openai/gpt-5.1"),
    ("azure/gpt5_series/gpt-5-mini", "openai/gpt-5-mini"),
    ("azure/eu/gpt-4o", "openai/gpt-4o"),
    ("azure/gpt-35-turbo", "openai/gpt-3.5-turbo"),
    ("azure/o_series/o3-mini", "openai/o3-mini"),
    ("azure/my-prod-deployment", None),
    ("azure_ai/deepseek-r1", "deepseek-ai/DeepSeek-R1"),
    ("azure_ai/grok-4", "grok/grok-4"),
    ("fireworks_ai/accounts/fireworks/models/glm-5p3", "fireworks/glm-5p3"),
    ("fireworks_ai/glm-5p3", "fireworks/glm-5p3"),
    ("openrouter/anthropic/claude-sonnet-4.5", "anthropic/claude-sonnet-4-5"),
    ("openrouter/openai/gpt-5", "openai/gpt-5"),
    ("openrouter/z-ai/glm-4.6:exacto", "zai-org/GLM-4.6"),
    ("openrouter/x-ai/grok-4", "grok/grok-4"),
    (
        "together_ai/meta-llama/Llama-3.3-70B-Instruct-Turbo",
        "meta-llama/Llama-3.3-70B-Instruct-Turbo",
    ),
    ("together_ai/moonshotai/Kimi-K2-Thinking", "moonshotai/Kimi-K2-Thinking"),
    ("hosted_vllm/Qwen/Qwen3-32B", "Qwen/Qwen3-32B"),
    ("openai/meta-llama/Llama-3.3-70B-Instruct", "meta-llama/Llama-3.3-70B-Instruct"),
    ("replicate/openai/gpt-5", "openai/gpt-5"),
    ("deepinfra/deepseek-ai/DeepSeek-V3.1", "deepseek-ai/DeepSeek-V3.1"),
    ("meta-llama/Llama-3.3-70B-Instruct", "meta-llama/Llama-3.3-70B-Instruct"),
    ("openai/gpt-5-mini", "openai/gpt-5-mini"),
    ("google/gemini-2.5-pro", "google/gemini-2.5-pro"),
    ("openai/gpt-5-pro", None),
    ("openai/o3-deep-research", None),
    ("openai/gpt-4-32k", None),
    ("gemini/gemini-2.5-pro-preview-tts", None),
    ("ollama/llama3.1:8b", None),
    # bare Bedrock ids, as operators write base_model
    ("anthropic.claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
    (
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        "anthropic/claude-sonnet-4-5-20250929",
    ),
]


def _deployment(
    model: str | None,
    *,
    alias: str = "alias",
    base_model: str | None = None,
    custom_llm_provider: str | None = None,
) -> ProxyDeployment:
    return ProxyDeployment(
        model_name=alias,
        model=model,
        custom_llm_provider=custom_llm_provider,
        base_model=base_model,
        model_info={},
    )


@pytest.mark.parametrize("upstream,db_key", UPSTREAM_CASES)
def test_resolve_upstream_model(upstream: str, db_key: str | None) -> None:
    resolution = resolve_deployments("alias", [_deployment(upstream)])
    assert resolution is not None
    assert resolution.db_key == db_key


def test_resolve_custom_llm_provider_prepended() -> None:
    resolution = resolve_deployments(
        "alias",
        [_deployment("Qwen/Qwen3-32B", custom_llm_provider="hosted_vllm")],
    )
    assert resolution is not None
    assert resolution.db_key == "Qwen/Qwen3-32B"


def test_resolve_base_model_wins() -> None:
    resolution = resolve_deployments(
        "alias", [_deployment("azure/prod-deployment-7", base_model="azure/gpt-5")]
    )
    assert resolution is not None
    assert resolution.db_key == "openai/gpt-5"


def test_resolve_ignores_unresolved_deployments() -> None:
    resolution = resolve_deployments(
        "alias",
        [
            _deployment(
                "bedrock/arn:aws:bedrock:us-east-1:1:application-inference-profile/x"
            ),
            _deployment("anthropic/claude-sonnet-4-5"),
        ],
    )
    assert resolution is not None
    assert resolution.db_key == "anthropic/claude-sonnet-4-5"


def test_resolve_disagreeing_deployments_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(_litellm_proxy_names.logger, "warning", warnings.append)
    resolution = resolve_deployments(
        "mixed-alias",
        [_deployment("openai/gpt-5"), _deployment("anthropic/claude-sonnet-4-5")],
    )
    assert resolution is not None
    assert resolution.db_key == "openai/gpt-5"
    [warning] = warnings
    assert "openai/gpt-5, anthropic/claude-sonnet-4-5" in warning


def test_resolve_unmatched_keeps_normalized_upstream() -> None:
    resolution = resolve_deployments(
        "alias", [_deployment("azure/responses/gpt-7-preview")]
    )
    assert resolution is not None
    assert resolution.db_key is None
    assert resolution.upstream == "openai/gpt-7-preview"


def _serve(stub: ModelInfoStub, rows: list[dict[str, Any]]) -> None:
    stub.body = json.dumps({"data": rows}).encode()


def _row(alias: str, model: str, **model_info: Any) -> dict[str, Any]:
    return {
        "model_name": alias,
        "litellm_params": {"model": model},
        "model_info": model_info,
    }


@skip_if_no_openai_package
def test_provider_canonical_name_and_family(model_info_stub: ModelInfoStub) -> None:
    provider = _stub_provider(model_info_stub)
    assert provider.canonical_name() == "anthropic/claude-sonnet-4-5"
    assert provider.model_family() == "claude-sonnet-4-5"


@skip_if_no_openai_package
def test_provider_unresolved_upstream(model_info_stub: ModelInfoStub) -> None:
    _serve(model_info_stub, [_row("next", "openai/gpt-7-preview")])
    provider = _stub_provider(model_info_stub, alias="next", require_model_info=False)
    assert provider.canonical_name() == "openai/gpt-7-preview"
    assert provider.model_family() == "gpt-7-preview"


@skip_if_no_openai_package
def test_provider_alias_without_model_info(model_info_stub: ModelInfoStub) -> None:
    provider = _stub_provider(model_info_stub, model_info=False)
    assert provider.canonical_name() == "claude"
    assert provider.model_family() == "claude"
    unlisted = _stub_provider(
        model_info_stub, alias="unlisted", require_model_info=False
    )
    assert unlisted.canonical_name() == "unlisted"
    assert unlisted.model_family() == "unlisted"


@skip_if_no_openai_package
def test_provider_registered_family_wins(
    model_info_stub: ModelInfoStub,
) -> None:
    set_model_info("litellm-proxy/claude", ModelInfo(family="gpt-5"))
    assert _stub_provider(model_info_stub).model_family() == "gpt-5"


@skip_if_no_openai_package
def test_provider_request_shape_follows_upstream(
    model_info_stub: ModelInfoStub,
) -> None:
    _serve(
        model_info_stub,
        [
            _row("prod", "azure/prod-deployment-7", base_model="azure/gpt-5"),
            _row("claude", "anthropic/claude-sonnet-4-5"),
        ],
    )
    gpt_5 = _stub_provider(model_info_stub, alias="prod")
    params = gpt_5.completion_params(GenerateConfig(max_tokens=100), tools=False)
    assert params["max_completion_tokens"] == 100
    assert "max_tokens" not in params
    claude = _stub_provider(model_info_stub)
    assert claude.model_family() == "claude-sonnet-4-5"
    params = claude.completion_params(GenerateConfig(max_tokens=100), tools=False)
    assert params["max_tokens"] == 100


# Model info registration and the gate ------------------------------------------


def _proxy_deployment(**model_info: Any) -> ProxyDeployment:
    return ProxyDeployment(
        model_name="alias",
        model="openai/x",
        custom_llm_provider=None,
        base_model=None,
        model_info=model_info,
    )


def test_proxy_model_info_fields() -> None:
    info = proxy_model_info(
        [
            _proxy_deployment(
                max_input_tokens=272000,
                max_output_tokens=128000,
                supports_reasoning=True,
                default_reasoning_effort="medium",
                input_cost_per_token=1.25e-06,
                output_cost_per_token=1e-05,
                cache_read_input_token_cost=1.25e-07,
                cache_creation_input_token_cost=None,
            )
        ]
    )
    assert info == ModelInfo(
        context_length=272000,
        output_tokens=128000,
        reasoning=True,
        reasoning_effort_default="medium",
        cost=ModelCost(
            input=1.25, output=10.0, input_cache_write=1.25, input_cache_read=0.125
        ),
    )


def test_proxy_model_info_combines_deployments() -> None:
    info = proxy_model_info(
        [
            _proxy_deployment(
                max_input_tokens=1000000,
                supports_reasoning=True,
                input_cost_per_token=3e-06,
                output_cost_per_token=1.5e-05,
            ),
            _proxy_deployment(
                max_input_tokens=200000,
                max_output_tokens=64000,
                supports_reasoning=False,
                input_cost_per_token=6e-06,
                output_cost_per_token=2.25e-05,
                cache_read_input_token_cost=6e-07,
            ),
            # prices without an output price are not a cost
            _proxy_deployment(input_cost_per_token=1e-03),
        ]
    )
    assert info is not None
    assert (info.context_length, info.output_tokens) == (200000, 64000)
    assert info.reasoning is None
    assert info.cost == ModelCost(
        input=6.0, output=22.5, input_cache_write=6.0, input_cache_read=3.0
    )


@pytest.mark.parametrize(
    "model_info",
    [
        {},
        {"max_input_tokens": "200000", "supports_reasoning": "yes"},
        {"max_input_tokens": 0, "max_output_tokens": True},
        {"input_cost_per_token": -1, "output_cost_per_token": 1e-06},
    ],
)
def test_proxy_model_info_ignores_missing_and_invalid(
    model_info: dict[str, Any],
) -> None:
    assert proxy_model_info([_proxy_deployment(**model_info)]) is None


def test_merged_model_info_precedence() -> None:
    primary = ModelInfo(family="gpt-5", output_tokens=1000)
    secondary = ModelInfo(
        organization="OpenAI",
        context_length=400000,
        output_tokens=128000,
        _input_tokens=272000,
    )
    merged = merged_model_info(primary, secondary)
    assert merged.family == "gpt-5"
    assert merged.output_tokens == 1000
    assert merged.organization == "OpenAI"
    assert (merged.context_length, merged.input_tokens) == (400000, 272000)
    assert merged_model_info(None, None) == ModelInfo()


PRICES = {"input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05}


def _stub_model(stub: ModelInfoStub, alias: str, **model_args: Any) -> Model:
    model_args = {"base_url": stub.url, "api_key": "sk-stub"} | model_args
    return get_model(f"litellm-proxy/{alias}", **model_args)


@skip_if_no_openai_package
def test_registers_database_info_with_proxy_prices(
    model_info_stub: ModelInfoStub,
) -> None:
    _serve(
        model_info_stub,
        [_row("prod", "azure/prod-deployment-7", base_model="azure/gpt-5", **PRICES)],
    )
    model = _stub_model(model_info_stub, "prod")
    info = _get_model_info_direct(model)
    assert info is not None
    assert (info.organization, info.context_length) == ("OpenAI", 400000)
    assert get_model_input_tokens(model) == 272000
    assert info.cost is not None and (info.cost.input, info.cost.output) == (3, 15)


@skip_if_no_openai_package
def test_registers_proxy_only_model(model_info_stub: ModelInfoStub) -> None:
    _serve(
        model_info_stub,
        [_row("local", "hosted_vllm/my-model", max_input_tokens=32000, **PRICES)],
    )
    model = _stub_model(model_info_stub, "local")
    assert get_model_input_tokens(model) == 32000
    info = _get_model_info_direct(model)
    assert info is not None and info.cost is not None


@skip_if_no_openai_package
def test_same_alias_on_two_proxies_warns(
    model_info_stub: ModelInfoStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    _serve(model_info_stub, [_row("big", "anthropic/claude-opus-4-5")])
    _stub_model(model_info_stub, "big", memoize=False)
    # the same server under another URL stands in for a second proxy
    other_url = model_info_stub.url.replace("127.0.0.1", "localhost")
    _serve(model_info_stub, [_row("big", "anthropic/claude-haiku-4-5")])
    _stub_model(model_info_stub, "big", base_url=other_url, memoize=False)
    assert len(warnings) == 1
    assert "served by more than one proxy" in warnings[0]


@skip_if_no_openai_package
@pytest.mark.parametrize("other_host", ["127.0.0.1", "localhost"])
def test_same_alias_same_info_does_not_warn(
    model_info_stub: ModelInfoStub, monkeypatch: pytest.MonkeyPatch, other_host: str
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    _serve(model_info_stub, [_row("big", "anthropic/claude-opus-4-5")])
    _stub_model(model_info_stub, "big", memoize=False)
    # the same proxy again, or another URL listing the same deployment
    other_url = model_info_stub.url.replace("127.0.0.1", other_host)
    _stub_model(model_info_stub, "big", base_url=other_url, memoize=False)
    assert warnings == []


@skip_if_no_openai_package
def test_user_registration_fields_win(model_info_stub: ModelInfoStub) -> None:
    _serve(model_info_stub, [_row("claude", "anthropic/claude-sonnet-4-5", **PRICES)])
    set_model_info("litellm-proxy/claude", ModelInfo(output_tokens=1000))
    set_model_cost(
        "anthropic/claude-sonnet-4-5",
        ModelCost(input=1, output=2, input_cache_write=1, input_cache_read=1),
    )
    for _ in range(2):  # constructing again merges from the user's entry again
        model = _stub_model(model_info_stub, "claude", memoize=False)
        info = _get_model_info_direct(model)
        assert info is not None
        assert info.output_tokens == 1000
        assert info.context_length == 200000
        assert info.cost is not None and info.cost.input == 1


@skip_if_no_openai_package
def test_gate_rejects_alias_without_model_info(
    model_info_stub: ModelInfoStub,
) -> None:
    _serve(model_info_stub, [_row("next", "openai/gpt-7-preview")])
    with pytest.raises(PrerequisiteError) as ex:
        _stub_model(model_info_stub, "next")
    message = str(ex.value.message)
    assert "'openai/gpt-7-preview' is not in Inspect's model database" in message
    assert "base_model" in message
    assert 'set_model_info("litellm-proxy/next"' in message
    assert "-M require_model_info=false" in message

    with pytest.raises(PrerequisiteError, match="has no deployment for it"):
        _stub_model(model_info_stub, "unlisted")


@skip_if_no_openai_package
def test_gate_accepts_user_context_window(model_info_stub: ModelInfoStub) -> None:
    _serve(model_info_stub, [_row("next", "openai/gpt-7-preview")])
    set_model_info("litellm-proxy/next", ModelInfo(context_length=500000))
    assert get_model_input_tokens(_stub_model(model_info_stub, "next")) == 500000


@skip_if_no_openai_package
def test_gate_disabled_registers_empty_info(model_info_stub: ModelInfoStub) -> None:
    # an alias that would fuzzy match a database model
    _serve(model_info_stub, [_row("gpt-5-mini", "openai/opaque-deployment")])
    model = _stub_model(model_info_stub, "gpt-5-mini", require_model_info=False)
    assert _get_model_info_direct(model) == ModelInfo()
    assert get_model_input_tokens(model) is None


@skip_if_no_openai_package
def test_require_model_info_must_be_bool(model_info_stub: ModelInfoStub) -> None:
    with pytest.raises(ValueError, match="require_model_info must be a bool"):
        _stub_model(model_info_stub, "claude", require_model_info="no")


@skip_if_no_openai_package
def test_no_registration_without_model_info(model_info_stub: ModelInfoStub) -> None:
    _stub_model(model_info_stub, "unlisted", model_info=False)
    assert _get_custom_model_info("litellm-proxy/unlisted") is None
    assert model_info_stub.requests == []


# Error messages as LiteLLM proxy 1.104 sends them (the `message` of the error
# body), with the stop reason and upstream message they should map to.
LITELLM_ERROR_MESSAGES = [
    pytest.param(
        "litellm.ContextWindowExceededError: litellm.BadRequestError: "
        'AnthropicError - b\'{"type": "error", "error": {"type": '
        '"invalid_request_error", "message": "prompt is too long: 250000 tokens > '
        "200000 maximum\"}}'\nmodel=a. context_window_fallbacks=None. "
        "fallbacks=None.\n\nSet 'context_window_fallback' - "
        "https://docs.litellm.ai/docs/routing#fallbacks\n\nLiteLLM: model group "
        "'a' failed with the error above. No fallback was attempted.",
        "model_length",
        "prompt is too long: 250000 tokens > 200000 maximum",
        id="anthropic-streaming",
    ),
    pytest.param(
        "litellm.BadRequestError: OpenAIException - Your input exceeds the "
        "context window of this model. Please adjust your input and try again."
        "\n\nLiteLLM: model group 'o' failed with the error above. No fallback "
        "was attempted.",
        "model_length",
        "Your input exceeds the context window of this model. Please adjust your "
        "input and try again.",
        id="openai-unmapped-by-litellm",
    ),
    pytest.param(
        'b\'{"error": {"code": 400, "message": "The input token count (1200000) '
        'exceeds the maximum number of tokens allowed (1048576).", "status": '
        "\"INVALID_ARGUMENT\"}}'\n\nLiteLLM: model group 'g' failed with the "
        "error above. No fallback was attempted.",
        "model_length",
        "The input token count (1200000) exceeds the maximum number of tokens "
        "allowed (1048576).",
        id="gemini-streaming-unprefixed",
    ),
    pytest.param(
        "litellm.ContextWindowExceededError: litellm.BadRequestError: "
        'BedrockException: Context Window Error - {"message": "Input is too long '
        'for requested model."}\nmodel=b. context_window_fallbacks=None. '
        "fallbacks=None.",
        "model_length",
        "Input is too long for requested model.",
        id="bedrock",
    ),
    pytest.param(
        "litellm.BadRequestError: MoonshotException - Invalid request: Your "
        "request exceeded model token limit: 262144\n\nLiteLLM: model group 'm' "
        "failed with the error above. No fallback was attempted.",
        "model_length",
        "Invalid request: Your request exceeded model token limit: 262144",
        id="moonshot",
    ),
    pytest.param(
        'litellm.BadRequestError: XaiException - {"code":"invalid-argument",'
        '"error":"Failed to start sampling: [input_too_large] The prompt is too '
        "long for this model's context window (601243 tokens > 500000 tokens)\"}"
        "\n\nLiteLLM: model group 'g' failed with the error above. No fallback "
        "was attempted.",
        "model_length",
        "Failed to start sampling: [input_too_large] The prompt is too long for "
        "this model's context window (601243 tokens > 500000 tokens)",
        id="xai-context-window",
    ),
    pytest.param(
        "litellm.BadRequestError: litellm.ContentPolicyViolationError: "
        'ContentPolicyViolationError: OpenAIException - {"error": {"message": '
        '"Invalid prompt: your prompt was flagged.", "type": '
        '"invalid_request_error", "param": null, "code": "invalid_prompt"}}\n'
        "model=o. content_policy_fallback=None. fallbacks=None.",
        "content_filter",
        "Invalid prompt: your prompt was flagged.",
        id="openai-invalid-prompt",
    ),
    pytest.param(
        'litellm.ContentPolicyViolationError: OpenAIException - {"error": '
        '{"message": "Request refused\\nmodel=primary. Fallback to backup also '
        'failed: Requested input length 90000 exceeds maximum 32768"}}',
        "content_filter",
        "Request refused",
        id="json-wrapped-fallback",
    ),
    pytest.param(
        "litellm.BadRequestError: litellm.ContentPolicyViolationError: The "
        "response was filtered due to the prompt triggering Azure OpenAI's "
        "content management policy.\nmodel=az. content_policy_fallback=None.",
        "content_filter",
        "The response was filtered due to the prompt triggering Azure OpenAI's "
        "content management policy.",
        id="azure-content-filter",
    ),
]


@pytest.mark.parametrize("message,stop_reason,content", LITELLM_ERROR_MESSAGES)
def test_litellm_error_model_output(
    message: str, stop_reason: str, content: str
) -> None:
    output = litellm_error_model_output("model", message)
    assert output is not None
    assert output.stop_reason == stop_reason
    assert output.completion == content
    details = output.choices[0].stop_details
    if stop_reason == "content_filter":
        assert details is not None and details.type == "refusal"
        assert details.explanation == content
    else:
        assert details is None


@pytest.mark.parametrize(
    "message",
    [
        "litellm.RateLimitError: AnthropicException - Rate limit exceeded",
        "litellm.InternalServerError: AnthropicError - Overloaded",
        "litellm.BadRequestError: OpenAIException - Invalid 'tools[0].name'",
    ],
)
def test_litellm_error_model_output_unrecognized(message: str) -> None:
    assert litellm_error_model_output("model", message) is None


XAI_SAFETY_CHECK = (
    'litellm.APIError: APIError: XaiException - {"code": "permission-denied", '
    '"error": "Content violates usage guidelines. Failed check: '
    "SAFETY_CHECK_TYPE_CSAM\"}\n\nLiteLLM: model group 'g' failed with the "
    "error above. No fallback was attempted."
)


@pytest.mark.parametrize(
    "message,content",
    [
        (
            XAI_SAFETY_CHECK,
            "Content violates usage guidelines. Failed check: SAFETY_CHECK_TYPE_CSAM",
        ),
        (
            'litellm.BadRequestError: XaiException - {"code": '
            '"permission-denied", "error": "I can\'t help with that request."}',
            "I can't help with that request.",
        ),
    ],
)
def test_litellm_error_model_output_xai_refusal(message: str, content: str) -> None:
    output = litellm_error_model_output("model", message, xai=True)
    assert output is not None
    assert output.stop_reason == "content_filter"
    assert output.completion == content
    # the markers apply only to xAI models
    assert litellm_error_model_output("model", message) is None


def test_litellm_error_model_output_openai_safety_checks() -> None:
    message = (
        "litellm.BadRequestError: OpenAIException - Missing required parameter: "
        "'input[3].acknowledged_safety_checks'."
    )
    assert litellm_error_model_output("model", message) is None


@pytest.mark.parametrize(
    "text,message",
    [
        ('{"error": {"message": "nested"}}', "nested"),
        ('{"code": "invalid-argument", "error": "xai"}', "xai"),
        ('{"error": "Bad Request", "message": "detail"}', "detail"),
    ],
)
def test_upstream_message_json_bodies(text: str, message: str) -> None:
    assert upstream_message(f"litellm.BadRequestError: XException - {text}") == message


def test_upstream_message_keeps_unparsed_message() -> None:
    assert upstream_message("something went wrong") == "something went wrong"
    assert upstream_message("litellm.BadRequestError: ") == "litellm.BadRequestError: "


def test_upstream_message_strips_escaped_trailers() -> None:
    json_trailer_only = (
        'litellm.ContentPolicyViolationError: OpenAIException - {"error": '
        '{"message": "\\nmodel=internal api_base=https://internal.example"}}'
    )
    assert upstream_message(json_trailer_only) == ""
    doubly_escaped = (
        'litellm.ContextWindowExceededError: OpenAIException - {"error": '
        '{"message": "too long\\\\nmodel=internal api_base=https://internal.example"}}'
    )
    assert upstream_message(doubly_escaped) == "too long"
    empty_json_message = 'litellm.ContextWindowExceededError: OpenAIException - {"error": {"message": ""}}'
    assert (
        upstream_message(empty_json_message, fallback=CONTEXT_LENGTH_EXCEEDED_MESSAGE)
        == CONTEXT_LENGTH_EXCEEDED_MESSAGE
    )
    non_json_escaped = (
        "litellm.BadRequestError: OpenAIException - {'error': 'line1\\nline2"
        "\\nmodel=internal api_base=https://internal.example'}"
    )
    cleaned = upstream_message(non_json_escaped)
    assert cleaned == "{'error': 'line1\\nline2"
    sanitized = sanitize_litellm_error_response(
        {"detail": json_trailer_only, "nested": doubly_escaped}
    )
    assert sanitized == {"detail": "", "nested": "too long"}
    bytes_escaped = (
        "litellm.ContextWindowExceededError: Vertex_ai_betaException - "
        'b\'{"error": {"message": "too long"}}\'\\nmodel=internal'
    )
    assert upstream_message(bytes_escaped) == "too long"


def test_litellm_error_model_output_primary_precedence_and_json_fields() -> None:
    # Explicit ContentPolicyViolationError beats broad `"input length"` substring.
    policy_with_input_length = (
        "litellm.ContentPolicyViolationError: OpenAIException - "
        "Refused due to policy on input length content"
    )
    output = litellm_error_model_output("model", policy_with_input_length)
    assert output is not None
    assert output.stop_reason == "content_filter"
    assert output.error is None

    # Primary JSON `cyber_policy` classifies consistently with or without a fallback.
    cyber_body = (
        'litellm.BadRequestError: OpenAIException - {"error": {"message": '
        '"Disallowed cyber request", "type": "invalid_request_error", '
        '"code": "cyber_policy"}}'
    )
    cyber_with_fallback = (
        f"{cyber_body}\n\nLiteLLM: model group 'primary' failed with the error "
        "above. Fallback to backup also failed: Requested input length 90000 "
        "exceeds maximum 32768"
    )
    for msg, env_code in (
        (cyber_body, "400"),
        (cyber_with_fallback, "context_length_exceeded"),
    ):
        cyber_out = litellm_error_model_output("model", msg, code=env_code)
        assert cyber_out is not None
        assert cyber_out.stop_reason == "content_filter"
        assert cyber_out.completion == "Disallowed cyber request"
        details = cyber_out.choices[0].stop_details
        assert details is not None and details.category == "cyber"

    # Non-400 primary errors containing `"blocked"` (plain, prefixed, or JSON-wrapped)
    # are never reclassified as refusals by a fallback's `invalid_request_error`.
    for primary in (
        "litellm.PermissionDeniedError: API key blocked",
        "Error code: 403 - litellm.PermissionDeniedError: API key blocked",
        "litellm.AuthenticationError: Account blocked",
        'litellm.PermissionDeniedError: OpenAIException - {"error": {"message": '
        '"API key blocked", "type": "invalid_request_error", "code": "403"}}',
    ):
        denied_msg = (
            f"{primary}\n\nLiteLLM: model group 'primary' failed with the error "
            "above. Fallback to backup also failed: Invalid tools"
        )
        assert (
            litellm_error_model_output(
                "model", denied_msg, error_type="invalid_request_error"
            )
            is None
        )
        denied_ex = _permission_denied(denied_msg, "invalid_request_error")
        assert _provider().handle_bad_request(denied_ex) is denied_ex
        assert _provider().handle_stream_error(denied_ex) is None

    # JSON-wrapped fallback trailer with a tainted fallback code does not
    # reclassify an unrelated primary error.
    json_tainted_fallback = (
        'litellm.BadRequestError: OpenAIException - {"error": '
        '{"message": "Invalid tools\\nmodel=primary. Fallback to backup also '
        'failed: Invalid prompt", "type": "invalid_request_error", '
        '"code": "invalid_prompt"}}'
    )
    assert litellm_error_model_output("model", json_tainted_fallback) is None

    # Non-400 errors mentioning broad `"input length"` are not turned into `model_length`.
    rate_limit_input = "litellm.RateLimitError: input length quota exceeded for minute"
    assert litellm_error_model_output("model", rate_limit_input) is None
    denied_input = _permission_denied("Key policy input length limit reached")
    assert _provider().handle_bad_request(denied_input) is denied_input
    assert _provider().handle_stream_error(denied_input) is None


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "message",
    [
        # as LiteLLM returns a non-streamed refusal (verified on 1.96 and later)
        {"refusal": None, "provider_specific_fields": {"refusal": "No."}},
        {"refusal": "No."},
    ],
)
def test_chat_refusal_from_provider_specific_fields(message: dict[str, Any]) -> None:
    completion = _completion({"content": None} | message)
    [choice] = _provider().chat_choices_from_completion(completion, [])
    assert isinstance(choice.message.content, list)
    [content] = choice.message.content
    assert isinstance(content, ContentText)
    assert content.text == "No." and content.refusal
    assert choice.stop_details is not None and choice.stop_details.type == "refusal"


def _bad_request(
    message: str, param: str | None = None, *, code: str = "400"
) -> BadRequestError:
    request = httpx2.Request("POST", "http://proxy/v1/chat/completions")
    return BadRequestError(
        f"Error code: 400 - {message}",
        response=httpx2.Response(400, request=request),
        body={
            "message": message,
            "type": "invalid_request_error",
            "param": param,
            "code": code,
        },
    )


@skip_if_no_openai_package
def test_provider_bad_request_context_window() -> None:
    output = _provider().handle_bad_request(
        _bad_request(
            "litellm.ContextWindowExceededError: litellm.BadRequestError: "
            "AnthropicError - prompt is too long: 250000 tokens > 200000 maximum"
        )
    )
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "model_length"


@skip_if_no_openai_package
def test_provider_empty_context_error_uses_generic_message() -> None:
    output = _provider().handle_bad_request(
        _bad_request("", code="context_length_exceeded")
    )
    assert isinstance(output, ModelOutput)
    assert output.error == output.completion == CONTEXT_LENGTH_EXCEEDED_MESSAGE


@skip_if_no_openai_package
def test_provider_bad_request_blocked_records_upstream_message() -> None:
    output = _provider().handle_bad_request(
        _bad_request(
            'litellm.BadRequestError: AnthropicException - {"type": "error", '
            '"error": {"type": "invalid_request_error", "message": "Output '
            'blocked by content filtering policy"}}'
        )
    )
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output.completion == "Output blocked by content filtering policy"


@skip_if_no_openai_package
def test_provider_bad_request_unrecognized() -> None:
    ex = _bad_request("litellm.BadRequestError: OpenAIException - Invalid tools")
    assert _provider().handle_bad_request(ex) is ex


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "fallback",
    [
        "Requested input length 90000 exceeds maximum 32768",
        "Output blocked by content filtering policy",
        "thinking.type.enabled is not supported",
        "assistant message prefill is not supported",
    ],
)
def test_provider_ignores_fallback_error(fallback: str) -> None:
    message = (
        "litellm.BadRequestError: OpenAIException - Invalid tools"
        "\n\nLiteLLM: model group 'primary' failed with the error above. "
        f"Fallback to backup also failed: {fallback}"
    )
    api = _provider()
    bad_request = _bad_request(message)
    denied = _permission_denied(message)
    assert api.handle_bad_request(bad_request) is bad_request
    assert api.handle_bad_request(denied) is denied
    assert api.handle_stream_error(denied) is None
    stream = APIError(message, bad_request.request, body=bad_request.body)
    assert api.handle_stream_error(stream) is None
    for fallback_code in ("context_length_exceeded", "invalid_prompt"):
        fallback_coded = _bad_request(message, code=fallback_code)
        assert api.handle_bad_request(fallback_coded) is fallback_coded
        response_err = OpenAIResponseError(fallback_code, message)
        assert api.handle_stream_error(response_err) is None


@skip_if_no_openai_package
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "primary,expected",
    [
        ("litellm.ContentPolicyViolationError: Request refused", "raise_refusal"),
        ("litellm.ContentPolicyViolationError: Request refused", "content_filter"),
        ("litellm.ContextWindowExceededError: Prompt too long", "model_length"),
        ("litellm.BadRequestError: Invalid tools", "error"),
    ],
)
async def test_litellm_proxy_primary_error(
    monkeypatch: pytest.MonkeyPatch,
    responses_api: bool,
    stream: bool,
    primary: str,
    expected: str,
) -> None:
    api = _alias_provider("gpt-5", responses_api=responses_api, stream=stream)
    model = Model(api, GenerateConfig(max_retries=0))
    message = (
        f"{primary}\nmodel=primary. fallbacks=['backup']."
        "\n\nLiteLLM: model group 'primary' failed with the error above. "
        "Fallback to backup also failed: litellm.BadRequestError: OpenAIException - "
        "Requested input length 90000 exceeds maximum 32768"
    )
    error: Exception
    if not stream:
        error = _bad_request(message)
    elif responses_api:
        error = OpenAIResponseError("invalid_request_error", message)
    else:
        error = APIError(
            message,
            httpx2.Request("POST", "http://proxy/v1/chat/completions"),
            body={"message": message, "type": "invalid_request_error"},
        )

    create = (
        AsyncMock(return_value=_ChunkStream([], error))
        if stream
        else AsyncMock(side_effect=error)
    )
    endpoint = api.client.responses if responses_api else api.client.chat.completions
    monkeypatch.setattr(endpoint, "create", create)
    config = GenerateConfig(fail_on_refusal=expected == "raise_refusal")
    if expected == "error":
        if stream:
            with pytest.raises(type(error)) as raised:
                await model.generate("Hello", config=config)
            assert raised.value is error
        else:
            with pytest.raises(ModelGenerateError) as wrapped:
                await model.generate("Hello", config=config)
            assert wrapped.value.__cause__ is error
        return

    if expected == "raise_refusal":
        with pytest.raises(ModelRefusalError) as refusal:
            await model.generate("Hello", config=config)
        output = refusal.value.output
    else:
        output = await model.generate("Hello", config=config)
    if expected == "model_length":
        assert output.stop_reason == "model_length"
        assert output.error == output.completion == "Prompt too long"
    else:
        assert output.stop_reason == "content_filter"
        assert output.completion == "Request refused"
        assert output.error is None


@skip_if_no_openai_package
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "field_order",
    list(itertools.permutations(("message", "type", "provider_specific_fields"))),
    ids=lambda order: "-".join(order),
)
@pytest.mark.parametrize(
    "prefix,primary_text,fallback_psf,expected",
    [
        (
            "litellm.BadRequestError: OpenAIException - ",
            "Invalid tools parameter",
            {"code": "context_length_exceeded"},
            "error",
        ),
        (
            "litellm.BadRequestError: OpenAIException - ",
            "Your input exceeds the context window of this model.",
            {"code": "invalid_prompt"},
            "model_length",
        ),
        (
            "litellm.ContextWindowExceededError: litellm.BadRequestError: OpenAIException - ",
            "Request exceeded model context limit",
            {"code": "invalid_prompt"},
            "model_length",
        ),
        (
            "litellm.ContentPolicyViolationError: OpenAIException - ",
            "Request refused",
            {"code": "context_length_exceeded"},
            "raise_refusal",
        ),
    ],
    ids=[
        "invalid-tools-with-overflow-psf",
        "primary-overflow-message",
        "primary-overflow-class",
        "primary-refusal-with-overflow-psf",
    ],
)
async def test_litellm_proxy_wrapped_failure_field_orders(
    monkeypatch: pytest.MonkeyPatch,
    responses_api: bool,
    stream: bool,
    field_order: tuple[str, str, str],
    prefix: str,
    primary_text: str,
    fallback_psf: dict[str, str],
    expected: str,
) -> None:
    api = _alias_provider("gpt-5", responses_api=responses_api, stream=stream)
    model = Model(api, GenerateConfig(max_retries=0))
    fields: dict[str, Any] = {
        "message": (
            f"{primary_text}\nmodel=primary. fallbacks=['backup']."
            "\n\nLiteLLM: model group 'primary' failed with the error above. "
            "Fallback to backup also failed: Requested input length 90000 "
            "exceeds maximum 32768"
        ),
        "type": "invalid_request_error",
        "provider_specific_fields": fallback_psf,
    }
    ordered_error = {key: fields[key] for key in field_order}
    wrapped_message = f"{prefix}{json.dumps({'error': ordered_error})}"

    error: Exception
    if not stream:
        error = _bad_request(wrapped_message, code=fallback_psf["code"])
    elif responses_api:
        error = OpenAIResponseError(fallback_psf["code"], wrapped_message)
    else:
        error = APIError(
            wrapped_message,
            httpx2.Request("POST", "http://proxy/v1/chat/completions"),
            body={
                "message": wrapped_message,
                "type": "invalid_request_error",
                "code": fallback_psf["code"],
            },
        )

    create = (
        AsyncMock(return_value=_ChunkStream([], error))
        if stream
        else AsyncMock(side_effect=error)
    )
    endpoint = api.client.responses if responses_api else api.client.chat.completions
    monkeypatch.setattr(endpoint, "create", create)
    config = GenerateConfig(fail_on_refusal=expected == "raise_refusal")

    if expected == "error":
        if stream:
            with pytest.raises(type(error)) as raised:
                await model.generate("Hello", config=config)
            assert raised.value is error
        else:
            with pytest.raises(ModelGenerateError) as wrapped:
                await model.generate("Hello", config=config)
            assert wrapped.value.__cause__ is error
        return

    if expected == "raise_refusal":
        with pytest.raises(ModelRefusalError) as refusal:
            await model.generate("Hello", config=config)
        output = refusal.value.output
        assert output.stop_reason == "content_filter"
        assert output.completion == primary_text
        assert output.error is None
        return

    output = await model.generate("Hello", config=config)
    assert output.stop_reason == "model_length"
    assert output.error == output.completion == primary_text


@skip_if_no_openai_package
def test_litellm_error_wrapped_fallback_shapes() -> None:
    api = _provider()
    trailer = (
        "\nmodel=primary. Fallback to backup also failed: "
        "Requested input length 90000 exceeds maximum 32768"
    )

    # 1. Flat JSON (no outer `error` key) and `code` before `message` in all 6 orders.
    for extra_key, extra_val in (
        ("type", "invalid_request_error"),
        ("code", "context_length_exceeded"),
    ):
        fields: dict[str, Any] = {
            "message": f"Invalid tools parameter{trailer}",
            extra_key: extra_val,
            "provider_specific_fields": {"code": "context_length_exceeded"},
        }
        for order in itertools.permutations(fields.keys()):
            ordered = {k: fields[k] for k in order}
            for payload in (json.dumps(ordered), json.dumps({"error": ordered})):
                msg = f"litellm.BadRequestError: OpenAIException - {payload}"
                assert (
                    litellm_error_model_output(
                        "model", msg, code="context_length_exceeded"
                    )
                    is None
                )
                http_ex = _bad_request(msg, code="context_length_exceeded")
                assert api.handle_bad_request(http_ex) is http_ex
                stream_ex = OpenAIResponseError("context_length_exceeded", msg)
                assert api.handle_stream_error(stream_ex) is None

    # 2. Wrapped failure with `provider_specific_fields` even without a fallback trailer.
    for order in (
        ("provider_specific_fields", "type", "message"),
        ("message", "type", "provider_specific_fields"),
    ):
        fields_no_trailer: dict[str, Any] = {
            "provider_specific_fields": {"code": "context_length_exceeded"},
            "type": "invalid_request_error",
            "message": "Invalid tools parameter",
        }
        ordered = {k: fields_no_trailer[k] for k in order}
        msg = f"litellm.BadRequestError: OpenAIException - {json.dumps({'error': ordered})}"
        http_ex = _bad_request(msg, code="context_length_exceeded")
        assert api.handle_bad_request(http_ex) is http_ex
        assert (
            api.handle_stream_error(OpenAIResponseError("context_length_exceeded", msg))
            is None
        )

    # 3. `b'...'` bytes repr (compact, pretty-printed, UTF-8), Python dict repr
    # (nested, xAI flat, inner+outer escaped trailers), raw unescaped newline
    # inside JSON, `. Received Model Group=...` router trailer, and repeated
    # prefixes with `provider_specific_fields` before `message`.
    psf_first_dict = {
        "error": {
            "provider_specific_fields": {"code": "context_length_exceeded"},
            "type": "invalid_request_error",
            "message": f"Invalid tools parameter{trailer}",
        }
    }
    pretty_utf8_bytes = json.dumps(
        {
            "error": {
                "provider_specific_fields": {"code": "context_length_exceeded"},
                "type": "invalid_request_error",
                "message": "Invalid \u201ctools\u201d parameter",
            }
        },
        indent=2,
        ensure_ascii=False,
    ).encode("utf-8")
    xai_psf_repr = {
        "provider_specific_fields": {"code": "context_length_exceeded"},
        "code": "invalid-argument",
        "error": "Invalid tools parameter",
    }
    raw_nl_json = (
        '{"error": {"provider_specific_fields": {"code": "context_length_exceeded"}, '
        '"type": "invalid_request_error", '
        f'"message": "Invalid tools parameter{trailer}"'
        "}}"
    )
    psf_compact = json.dumps(psf_first_dict)
    for wrapped_msg in (
        f"litellm.BadRequestError: OpenAIException - b'{psf_compact}'",
        f"litellm.BadRequestError: OpenAIException - {pretty_utf8_bytes!r}",
        f"litellm.BadRequestError: OpenAIException - Error code: 400 - {psf_first_dict!r}",
        f"litellm.BadRequestError: OpenAIException - Error code: 400 - {psf_first_dict!r}\\nmodel=outer",
        f"litellm.BadRequestError: XaiException - Error code: 400 - {xai_psf_repr!r}",
        f"litellm.BadRequestError: OpenAIException - {raw_nl_json}",
        f"litellm.BadRequestError: OpenAIException - {psf_compact}. "
        "Received Model Group=gpt-5\nAvailable Model Group Fallbacks=None",
        f"litellm.BadRequestError: OpenAIException - {psf_compact}\r\nmodel=primary",
        f"litellm.BadRequestError: OpenAIException - {psf_compact}.\nmodel=primary",
        f"litellm.BadRequestError: OpenAIException: {psf_compact}",
        f"litellm.BadRequestError: BedrockException: us-east-1 - {psf_compact}",
        f"litellm.BadRequestError: Vertex_ai_betaException - b'[{psf_compact}]'",
        'litellm.BadRequestError: OpenAIException - b\'{"error": '
        '{"provider_specific_fields": {"code": "context_length_exceeded"}, '
        '"type": "invalid_request_error", "message": "Invalid \'tools\' parameter"}}\n\'',
        'litellm.BadRequestError: OpenAIException - {"detail": {"message": '
        '"Invalid tools parameter", "type": "invalid_request_error", '
        '"provider_specific_fields": {"code": "context_length_exceeded"}}}',
        f"litellm.BadRequestError: OpenAIException - Error code: 400 - "
        f"litellm.BadRequestError: OpenAIException - {psf_compact}",
        f"litellm.BadRequestError: Vertex_ai_betaException - "
        f"litellm.BadRequestError: {psf_compact}",
    ):
        http_ex = _bad_request(wrapped_msg, code="context_length_exceeded")
        assert api.handle_bad_request(http_ex) is http_ex
        assert (
            api.handle_stream_error(
                OpenAIResponseError("context_length_exceeded", wrapped_msg)
            )
            is None
        )

    # Outer HTTP / streamed body with `provider_specific_fields` directly on `ex.body`.
    req = httpx2.Request("POST", "http://proxy/v1/responses")
    direct_psf_body: dict[str, Any] = {
        "message": "litellm.BadRequestError: OpenAIException - Invalid tools parameter",
        "type": "invalid_request_error",
        "code": "context_length_exceeded",
        "provider_specific_fields": {"code": "context_length_exceeded"},
    }
    direct_psf_http = BadRequestError(
        "Error code: 400 - Invalid tools parameter",
        response=httpx2.Response(400, request=req),
        body=direct_psf_body,
    )
    assert api.handle_bad_request(direct_psf_http) is direct_psf_http
    direct_psf_stream = APIError("Invalid tools parameter", req, body=direct_psf_body)
    assert api.handle_stream_error(direct_psf_stream) is None

    # Double-wrapped JSON where outer wrapper carried `provider_specific_fields` + `code`
    # does not carry outer `code` onto an inner primary body that omits `code`.
    double_wrapped_psf = (
        'litellm.BadRequestError: OpenAIException - {"error": {"code": '
        '"context_length_exceeded", "type": "invalid_request_error", '
        '"provider_specific_fields": {"code": "context_length_exceeded"}, '
        '"message": "litellm.BadRequestError: OpenAIException - '
        '{\\"error\\": {\\"message\\": \\"Invalid tools parameter\\", '
        '\\"type\\": \\"invalid_request_error\\"}}"}}'
    )
    assert litellm_error_model_output("model", double_wrapped_psf) is None

    # Fallback-tainted outer `param` does not override primary JSON `param`.
    tainted_param_msg = (
        'litellm.BadRequestError: OpenAIException - {"error": {"message": '
        "\"Unsupported value: 'high' is not supported with the 'gpt-5' model.\", "
        '"type": "invalid_request_error", "param": "text.verbosity"}}\n\n'
        "LiteLLM: model group 'p' failed with the error above. "
        "Fallback to backup also failed: reasoning.effort invalid"
    )
    param_details = primary_error_details(
        tainted_param_msg, fallback_param="reasoning.effort"
    )
    assert param_details.param == "text.verbosity"
    assert rejected_effort(param_details.message, "high", param_details.param) is None

    # 4. `provider_specific_fields` cannot spoof prefill, adaptive-thinking,
    # reasoning-effort, or thinking-parameter rejections (even when `message`
    # is omitted from the wrapped body).
    spoof_psf = {
        "error": {
            "provider_specific_fields": {
                "message": (
                    "assistant message prefill; thinking.type.enabled is not "
                    "supported; reasoning_effort=high is not supported; "
                    "adaptive thinking is not supported"
                )
            },
            "type": "invalid_request_error",
            "message": "Invalid tools parameter",
        }
    }
    spoof_msg = f"litellm.BadRequestError: OpenAIException - {json.dumps(spoof_psf)}"
    spoof_ex = _bad_request(spoof_msg)
    assert api.handle_bad_request(spoof_ex) is spoof_ex
    spoof_details = primary_error_details(spoof_msg)
    assert rejected_effort(spoof_details.message, "high", spoof_details.param) is None
    assert not rejected_thinking(spoof_details.message)

    missing_msg_psf = (
        'litellm.BadRequestError: OpenAIException - {"error": '
        '{"provider_specific_fields": {"message": "thinking.type.enabled is '
        'not supported"}, "type": "invalid_request_error"}}'
    )
    missing_msg_ex = _bad_request(missing_msg_psf)
    assert api.handle_bad_request(missing_msg_ex) is missing_msg_ex
    assert upstream_message(missing_msg_psf) == ""

    # 5. Wrapped `Error code: NNN - litellm.<Class>Error:` prefixes keep trusted
    # class precedence, and FastAPI/list error envelopes preserve genuine overflows.
    assert (
        litellm_error_model_output(
            "model",
            '{"error": {"message": "Error code: 403 - litellm.PermissionDeniedError: '
            'API key blocked", "type": "invalid_request_error"}}',
        )
        is None
    )
    wrapped_policy = litellm_error_model_output(
        "model",
        '{"error": {"message": "Error code: 400 - litellm.ContentPolicyViolationError: '
        'Refused due to input length policy"}}',
    )
    assert wrapped_policy is not None and wrapped_policy.stop_reason == "content_filter"
    assert (
        litellm_error_model_output(
            "model",
            '{"error": {"message": "Error code: 429 - litellm.RateLimitError: '
            'input length quota exceeded"}}',
        )
        is None
    )
    for alt_overflow in (
        'litellm.BadRequestError: OpenAIException - {"detail": '
        '"Your input exceeds the context window of this model."}',
        'litellm.BadRequestError: OpenAIException - {"errors": [{"message": '
        '"prompt is too long: 250000 tokens > 200000 maximum"}]}',
    ):
        alt_out = litellm_error_model_output("model", alt_overflow)
        assert alt_out is not None and alt_out.stop_reason == "model_length"

    # 6. Double-wrapped JSON preserves outer `code`/`has_code_key` when inner omits them.
    double_wrapped_invalid = (
        '{"error": {"code": "400", "type": "invalid_request_error", "message": '
        '"litellm.BadRequestError: OpenAIException - {\\"error\\": {\\"message\\": '
        '\\"Invalid tools parameter\\"}}"}}'
    )
    assert (
        litellm_error_model_output(
            "model", double_wrapped_invalid, code="context_length_exceeded"
        )
        is None
    )
    double_wrapped_cyber = (
        '{"error": {"code": "cyber_policy", "message": '
        '"litellm.BadRequestError: OpenAIException - {\\"error\\": {\\"message\\": '
        '\\"Disallowed request\\"}}"}}'
    )
    cyber_out = litellm_error_model_output("model", double_wrapped_cyber)
    assert cyber_out is not None and cyber_out.stop_reason == "content_filter"

    # 7. Genuine primary overflow identified by primary JSON `code="context_length_exceeded"`
    # without fallback still returns `model_length`.
    genuine_coded = (
        'litellm.BadRequestError: OpenAIException - {"error": {"code": '
        '"context_length_exceeded", "type": "invalid_request_error", '
        '"message": "Token budget exceeded"}}'
    )
    out = api.handle_bad_request(_bad_request(genuine_coded))
    assert isinstance(out, ModelOutput)
    assert out.stop_reason == "model_length"
    assert out.error == out.completion == "Token budget exceeded"
    stream_out = api.handle_stream_error(
        OpenAIResponseError("invalid_request_error", genuine_coded)
    )
    assert stream_out is not None
    assert stream_out.stop_reason == "model_length"
    assert stream_out.error == stream_out.completion == "Token budget exceeded"


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "field_order",
    list(itertools.permutations(("provider_specific_fields", "type", "message"))),
    ids=lambda order: "-".join(order),
)
@pytest.mark.parametrize(
    "variant",
    [
        "trailing-lf",
        "trailing-crlf",
        "unknown-suffix",
        "py-dict-crlf",
        "bytes-trailing-lf",
        "bytes-inner-trailer",
        "bytes-utf8-bom",
        "py-detail-dict",
        "prefix-newline-colon",
        "prefix-newline-dash",
        "double-encoded-json",
    ],
)
def test_litellm_wrapped_psf_isolation_variants(
    field_order: tuple[str, str, str], variant: str
) -> None:
    api = _provider()
    ordered_fields = {
        "provider_specific_fields": {"code": "context_length_exceeded"},
        "type": "invalid_request_error",
        "message": "Invalid tools parameter",
    }
    ordered_obj = {k: ordered_fields[k] for k in field_order}
    payload_json = json.dumps({"error": ordered_obj})
    payload_py = repr({"error": ordered_obj})

    if variant == "trailing-lf":
        wrapped = f"litellm.BadRequestError: OpenAIException - {payload_json}\n"
    elif variant == "trailing-crlf":
        wrapped = f"litellm.BadRequestError: OpenAIException - {payload_json}\r\n"
    elif variant == "unknown-suffix":
        wrapped = f"litellm.BadRequestError: OpenAIException - {payload_json} (request_id=req_1)"
    elif variant == "py-dict-crlf":
        wrapped = f"Error code: 400 - {payload_py}\r\n"
    elif variant == "bytes-trailing-lf":
        wrapped = f"litellm.BadRequestError: OpenAIException - b'{payload_json}'\n"
    elif variant == "bytes-inner-trailer":
        wrapped = (
            f"litellm.BadRequestError: OpenAIException - b'{payload_json}\\n\\n"
            "LiteLLM: model group primary failed. Fallback to backup also failed: "
            "context_length_exceeded'"
        )
    elif variant == "bytes-utf8-bom":
        wrapped = "litellm.BadRequestError: OpenAIException - " + repr(
            b"\xef\xbb\xbf" + payload_json.encode("utf-8")
        )
    elif variant == "py-detail-dict":
        wrapped = f"Error code: 400 - {repr({'detail': ordered_obj})}"
    elif variant == "prefix-newline-colon":
        wrapped = f"litellm.BadRequestError: OpenAIException:\n{payload_json}"
    elif variant == "prefix-newline-dash":
        wrapped = f"litellm.BadRequestError:\nOpenAIException - {payload_json}"
    else:
        wrapped = (
            f"litellm.BadRequestError: OpenAIException - {json.dumps(payload_json)}"
        )

    http_ex = _bad_request(wrapped, code="context_length_exceeded")
    assert api.handle_bad_request(http_ex) is http_ex
    assert (
        api.handle_stream_error(OpenAIResponseError("context_length_exceeded", wrapped))
        is None
    )


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "msg,expected_stop",
    [
        (
            "litellm.BadRequestError: OpenAIException - Invalid tool name: "
            "litellm.ContextWindowExceededError",
            None,
        ),
        (
            "litellm.BadRequestError: OpenAIException - Tool failed: "
            "litellm.ContextWindowExceededError: unexpected argument",
            None,
        ),
        (
            "litellm.ContentPolicyViolationErrorOtherError: OpenAIException - "
            "Invalid tools parameter",
            None,
        ),
        (
            "litellm.ContextWindowExceededErrorOtherError: OpenAIException - "
            "Invalid tools parameter",
            None,
        ),
        (
            "OpenAIException: Invalid tool litellm.ContextWindowExceededError: "
            "unsupported - Invalid tools parameter",
            None,
        ),
        (
            "OpenAIException: Invalid tool litellm.ContentPolicyViolationError: "
            "unsupported - Invalid tools parameter",
            None,
        ),
        (
            "litellm.BadRequestError:litellm.ContextWindowExceededError: "
            "Request rejected",
            "model_length",
        ),
        (
            "litellm.BadRequestError:litellm.ContentPolicyViolationError: "
            "Request rejected",
            "content_filter",
        ),
    ],
)
def test_litellm_exact_exception_class_matching(
    msg: str, expected_stop: str | None
) -> None:
    out = litellm_error_model_output("model", msg)
    if expected_stop is None:
        assert out is None
    else:
        assert out is not None
        assert out.stop_reason == expected_stop


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "primary_code,expected_stop",
    [
        ("context_length_exceeded", "model_length"),
        ("cyber_policy", "content_filter"),
    ],
)
def test_litellm_psf_layer_scoping_and_empty_psf(
    primary_code: str, expected_stop: str
) -> None:
    api = _provider()
    req = httpx2.Request("POST", "http://proxy/v1/responses")

    # Empty `provider_specific_fields: {}` + outer fallback trailer preserves primary code.
    empty_psf_json = (
        "litellm.BadRequestError: OpenAIException - "
        + json.dumps(
            {
                "error": {
                    "message": "Request cannot be processed",
                    "type": "invalid_request_error",
                    "code": primary_code,
                    "provider_specific_fields": {},
                }
            }
        )
        + "\n\nLiteLLM: model group 'primary' failed with the error above. "
        "Fallback to backup also failed: Invalid tools parameter"
    )
    empty_psf_out = litellm_error_model_output("model", empty_psf_json, code="400")
    assert empty_psf_out is not None
    assert empty_psf_out.stop_reason == expected_stop

    # Direct `ex.body` with empty `provider_specific_fields: {}` preserves `ex.code`.
    empty_psf_body: dict[str, Any] = {
        "message": "Request cannot be processed",
        "type": "invalid_request_error",
        "code": primary_code,
        "provider_specific_fields": {},
    }
    empty_psf_http = BadRequestError(
        "Error code: 400 - Request cannot be processed",
        response=httpx2.Response(400, request=req),
        body=empty_psf_body,
    )
    http_res = api.handle_bad_request(empty_psf_http)
    assert isinstance(http_res, ModelOutput)
    assert http_res.stop_reason == expected_stop

    # Outer `provider_specific_fields.code="400"` must not clear inner `error.code`.
    outer_psf_inner_code = "litellm.BadRequestError: OpenAIException - " + json.dumps(
        {
            "provider_specific_fields": {"code": "400"},
            "error": {
                "message": "Request rejected",
                "type": "invalid_request_error",
                "code": primary_code,
            },
        }
    )
    outer_psf_out = litellm_error_model_output("model", outer_psf_inner_code)
    assert outer_psf_out is not None
    assert outer_psf_out.stop_reason == expected_stop


@skip_if_no_openai_package
def test_litellm_nested_message_dict_and_depth_bounds() -> None:
    # 4-layer string-wrapped JSON and pathological >8-layer nesting fail closed.
    deep_msg = json.dumps(
        {
            "error": {
                "provider_specific_fields": {"code": "context_length_exceeded"},
                "type": "invalid_request_error",
                "message": "Invalid tools parameter",
            }
        }
    )
    for _ in range(3):
        deep_msg = json.dumps({"error": {"message": deep_msg}})
    assert (
        litellm_error_model_output(
            "model",
            f"litellm.BadRequestError: OpenAIException - {deep_msg}",
            code="context_length_exceeded",
        )
        is None
    )
    too_deep = deep_msg
    for _ in range(7):
        too_deep = json.dumps({"error": {"message": too_deep}})
    assert (
        litellm_error_model_output(
            "model",
            f"litellm.BadRequestError: OpenAIException - {too_deep}",
            code="context_length_exceeded",
        )
        is None
    )

    # Same-layer `provider_specific_fields.code` mirroring `error.code` is not trusted.
    same_layer_psf_code = (
        'litellm.BadRequestError: OpenAIException - {"error": {"code": '
        '"context_length_exceeded", "provider_specific_fields": '
        '{"code": "context_length_exceeded"}, "type": "invalid_request_error", '
        '"message": "Invalid tools parameter"}}'
    )
    assert litellm_error_model_output("model", same_layer_psf_code) is None

    # Nested dict `error.message` preserves genuine overflow and isolates nested PSF.
    nested_dict_overflow = "litellm.BadRequestError: OpenAIException - " + json.dumps(
        {
            "error": {
                "message": {
                    "message": "Your input exceeds the context window of this model.",
                    "type": "invalid_request_error",
                }
            }
        }
    )
    nested_overflow_out = litellm_error_model_output("model", nested_dict_overflow)
    assert nested_overflow_out is not None
    assert nested_overflow_out.stop_reason == "model_length"
    assert (
        nested_overflow_out.completion
        == "Your input exceeds the context window of this model."
    )

    nested_dict_psf = "litellm.BadRequestError: OpenAIException - " + json.dumps(
        {
            "error": {
                "message": {
                    "provider_specific_fields": {"code": "context_length_exceeded"},
                    "message": "Invalid tools parameter",
                    "type": "invalid_request_error",
                }
            }
        }
    )
    assert (
        litellm_error_model_output(
            "model", nested_dict_psf, code="context_length_exceeded"
        )
        is None
    )


@skip_if_no_openai_package
def test_provider_stream_error_context_window() -> None:
    output = _provider().handle_stream_error(
        OpenAIResponseError(
            "invalid_request_error",
            "litellm.ContextWindowExceededError: litellm.BadRequestError: "
            'ContextWindowExceededError: Vertex_ai_betaException - b\'{"error": '
            '{"code": 400, "message": "The input token count (1200000) exceeds '
            "the maximum number of tokens allowed (1048576).\"}}'",
        )
    )
    assert output is not None and output.stop_reason == "model_length"


@skip_if_no_openai_package
def test_provider_stream_error_keeps_retryable_errors() -> None:
    request = httpx2.Request("POST", "http://proxy/v1/chat/completions")
    overloaded = APIError(
        "litellm.InternalServerError: AnthropicError - Overloaded",
        request,
        body={"message": "litellm.InternalServerError: AnthropicError - Overloaded"},
    )
    assert _provider().handle_stream_error(overloaded) is None

    # status errors are left to retry classification whatever their message
    status_error = APIStatusError(
        "litellm.ContextWindowExceededError: prompt is too long",
        response=httpx2.Response(500, request=request),
        body=None,
    )
    assert _provider().handle_stream_error(status_error) is None


def _permission_denied(
    message: str, error_type: str = "permission_error"
) -> PermissionDeniedError:
    request = httpx2.Request("POST", "http://proxy/v1/responses")
    return PermissionDeniedError(
        f"Error code: 403 - {message}",
        response=httpx2.Response(403, request=request),
        body={"message": message, "type": error_type, "code": "403"},
    )


@skip_if_no_openai_package
def test_provider_stream_error_xai_refusal() -> None:
    # the Responses path sends a 403 here rather than to handle_bad_request
    grok = get_model(
        "litellm-proxy/grok-4.7",
        base_url="http://localhost:4000/v1",
        api_key="key",
        model_info=False,
    ).api
    assert isinstance(grok, LiteLLMProxyAPI)
    output = grok.handle_stream_error(_permission_denied(XAI_SAFETY_CHECK))
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    # another 403 is raised with its usual classification
    assert grok.handle_stream_error(_permission_denied("Key blocked")) is None
    blocked_key = _permission_denied("API key blocked", "invalid_request_error")
    assert grok.handle_stream_error(blocked_key) is None
    assert grok.handle_bad_request(blocked_key) is blocked_key
    # as is an xAI-worded 403 for a model that isn't xAI's
    assert _provider().handle_stream_error(_permission_denied(XAI_SAFETY_CHECK)) is None


# Upstream errors and refusals through a proxy (`test_helpers.litellm_proxy.errors`):
# the stop reason of the output, the retry kind of the raised error, or "error"
# for an error raised and not retried.
ERROR_EXPECTATIONS: dict[str, str] = {
    "anthropic-context": "model_length",
    "anthropic-blocked": "content_filter",
    "anthropic-rate-limit": "retry:rate_limit",
    "anthropic-overloaded": "retry:transient",
    "anthropic-refusal": "content_filter",
    "anthropic-context-stop": "model_length",
    "openai-context": "model_length",
    "openai-invalid-prompt": "content_filter",
    "openai-cyber": "content_filter",
    "gemini-context": "model_length",
    "gemini-rate-limit": "retry:rate_limit",
    "gemini-unavailable": "retry:transient",
    "gemini-safety": "content_filter",
    "bedrock-context": "model_length",
    "bedrock-guardrail": "content_filter",
    "deepseek-context": "model_length",
    "moonshot-context": "model_length",
    "grok-context": "model_length",
    "grok-refusal": "content_filter",
    "grok-rate-limit": "retry:rate_limit",
    "muse-context": "error",
    "muse-policy": "content_filter",
    "muse-refusal": "content_filter",
    "muse-rate-limit": "retry:rate_limit",
    "azure-content-filter": "content_filter",
}


def _error_cases() -> list[Any]:
    cases: list[Any] = []
    for scenario in [*ERROR_EXPECTATIONS, "anthropic-overloaded-mid-stream"]:
        for responses_api in (False, True):
            for stream in (False, True):
                # the fake speaks Converse JSON only, not the eventstream encoding
                if scenario.startswith("bedrock") and stream:
                    continue
                if scenario == "anthropic-overloaded-mid-stream":
                    expected = "retry:transient" if stream else "stop"
                else:
                    expected = ERROR_EXPECTATIONS[scenario]
                # LiteLLM maps Anthropic's model_context_window_exceeded to "stop"
                marks = (
                    [pytest.mark.xfail(strict=True, reason="LiteLLM #43012")]
                    if scenario == "anthropic-context-stop"
                    else []
                )
                api = "responses" if responses_api else "chat"
                cases.append(
                    pytest.param(
                        scenario,
                        responses_api,
                        stream,
                        expected,
                        marks=marks,
                        id=f"{scenario}-{api}-{'stream' if stream else 'nostream'}",
                    )
                )
    return cases


@pytest.fixture(scope="module")
def error_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiteLLMProxy]:
    with fake_upstream(error_route) as upstream:
        config = {
            "model_list": error_deployments(upstream.docker_url),
            # Inspect's retries only, so each error reaches the client once
            "router_settings": {"num_retries": 0},
        }
        with run_litellm_proxy(
            tmp_path_factory.mktemp("litellm-errors"), config
        ) as proxy:
            yield proxy


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("scenario,responses_api,stream,expected", _error_cases())
async def test_litellm_proxy_error_handling(
    error_proxy: LiteLLMProxy,
    scenario: str,
    responses_api: bool,
    stream: bool,
    expected: str,
) -> None:
    api = _proxy_api(
        get_model(
            f"litellm-proxy/{scenario}",
            base_url=error_proxy.base_url,
            api_key=error_proxy.api_key,
            responses_api=responses_api,
            stream=stream,
            max_retries=0,
            model_info=False,
        )
    )
    try:
        result = await api.generate(
            [ChatMessageUser(content="Hello")], [], "none", GenerateConfig()
        )
        output = result[0] if isinstance(result, tuple) else result
    except Exception as ex:
        output = ex

    if expected == "error":
        assert isinstance(output, Exception), output
        decision = api.should_retry(output)
        assert not (isinstance(decision, RetryDecision) and decision.retry), output
    elif expected.startswith("retry:"):
        assert isinstance(output, Exception), output
        decision = api.should_retry(output)
        assert isinstance(decision, RetryDecision) and decision.retry, output
        assert decision.kind == expected.removeprefix("retry:")
    else:
        assert isinstance(output, ModelOutput), output
        assert output.stop_reason == expected


# Reasoning effort ---------------------------------------------------------------

# rejections as LiteLLM proxy 1.104 (and OpenAI, for values it forwards) word them
PARAMETER_REJECTED = (
    "litellm.UnsupportedParamsError: xai does not support parameters: "
    "['reasoning_effort'], for model=grok-4. To drop these, set "
    "`litellm.drop_params=True` or for proxy:\n\n`litellm_settings:\n drop_params: "
    "true`\n."
)


@pytest.mark.parametrize(
    "message,sent,kind",
    [
        (PARAMETER_REJECTED, "high", "parameter"),
        (
            "litellm.UnsupportedParamsError: gpt-4.1 doesn't support "
            "`reasoning.effort` (its model cost map entry lacks "
            "`supports_reasoning`). To drop unsupported params set "
            "`litellm.drop_params = True`",
            "none",
            "parameter",
        ),
        (
            "litellm.UnsupportedParamsError: reasoning_effort=xhigh is not "
            "supported for this model.",
            "xhigh",
            "value",
        ),
        (
            "litellm.UnsupportedParamsError: Invalid `reasoning_effort`: 'max'. Must "
            "be one of: 'minimal', 'low', 'medium', 'high', 'none', 'disable'.",
            "max",
            "value",
        ),
        (
            "litellm.BadRequestError: effort='xhigh' is not supported by this "
            "model. Got model: claude-opus-4-6",
            "xhigh",
            "value",
        ),
        (
            "litellm.BadRequestError: OpenAIException - Unsupported value: "
            "'reasoning_effort' does not support 'max' with this model. Supported "
            "values are: 'minimal', 'low', 'medium', and 'high'.",
            "max",
            "value",
        ),
        (
            'litellm.BadRequestError: OpenAIException - {\n  "error": {\n    '
            '"message": "Unsupported value: \'none\' is not supported with the '
            "'gpt-5' model. Supported values are: 'minimal', 'low', 'medium', and "
            '\'high\'.",\n    "type": "invalid_request_error",\n    "param": '
            '"reasoning.effort",\n    "code": "unsupported_value"\n  }\n}',
            "none",
            "value",
        ),
        # Meta (muse-wonder-1.0), on chat completions and Responses
        (
            "litellm.BadRequestError: MetaException - reasoning_effort 'none' is "
            "not supported for model 'muse-wonder-1.0'. Supported values: "
            "[minimal, low, medium, high, xhigh, max]",
            "none",
            "value",
        ),
        (
            'litellm.BadRequestError: MetaException - {"error":{"code":null,'
            '"message":"reasoning_effort \'none\' is not supported for model '
            "'muse-wonder-1.0'. Supported values: [minimal, low, medium, high, "
            'xhigh, max]","param":"reasoning.effort","type":'
            '"invalid_request_error"}}',
            "none",
            "value",
        ),
        # xAI (grok-4.7), which LiteLLM forwards unmapped
        (
            'litellm.BadRequestError: XaiException - {"code":"invalid-argument",'
            '"error":"This model does not support `reasoning_effort` value '
            '`none`."}',
            "none",
            "value",
        ),
        # xAI's wording for a value it does not know, as `max` once was
        (
            'litellm.BadRequestError: XaiException - {"code":"invalid-argument",'
            '"error":"Invalid reasoning effort."}',
            "max",
            "value",
        ),
        (
            'litellm.BadRequestError: XaiException - {"code":"invalid-argument",'
            '"error":"This model does not support `reasoning_effort` value '
            '`none`."}',
            "high",
            None,
        ),
        # an unsupported value for another parameter
        (
            'litellm.BadRequestError: OpenAIException - {"error": {"message": '
            "\"Unsupported value: 'none' is not supported with the 'gpt-5' "
            'model.", "param": "temperature"}}',
            "none",
            None,
        ),
        # a value rejection names a different value than the one sent
        (
            "litellm.UnsupportedParamsError: reasoning_effort=xhigh is not "
            "supported for this model.",
            "high",
            None,
        ),
        (
            "litellm.BadRequestError: OpenAIException - Invalid 'tools[0].name'",
            "high",
            None,
        ),
        # LiteLLM 1.110 checks a Responses effort against its model map
        (
            "litellm.UnsupportedParamsError: reasoning.effort=none is not "
            "supported for gpt-5. To drop unsupported params set "
            "`litellm.drop_params = True`",
            "none",
            "value",
        ),
        # LiteLLM 1.114, for a Claude model that always thinks
        (
            "litellm.BadRequestError: claude-opus-5-5 does not support "
            "reasoning_effort=none. This model cannot disable thinking.",
            "none",
            "value",
        ),
    ],
)
def test_rejected_effort(message: str, sent: str, kind: str | None) -> None:
    rejection = rejected_effort(message, sent)
    assert (rejection.kind if rejection else None) == kind


# LiteLLM from 1.112 reports OpenAI's Responses rejection without the error JSON
OPENAI_RESPONSES_VALUE_REJECTED = (
    "litellm.BadRequestError: OpenAIException - Unsupported value: 'xhigh' is "
    "not supported with the 'gpt-5' model. Supported values are: 'minimal', "
    "'low', 'medium', and 'high'."
)


@pytest.mark.parametrize(
    "param,kind",
    [("reasoning.effort", "value"), ("temperature", None), (None, None)],
)
def test_rejected_effort_named_by_error_param(
    param: str | None, kind: str | None
) -> None:
    rejection = rejected_effort(OPENAI_RESPONSES_VALUE_REJECTED, "xhigh", param)
    assert (rejection.kind if rejection else None) == kind


@pytest.mark.parametrize(
    "requested,rejected,expected",
    [
        ("xhigh", {"xhigh"}, "high"),
        ("max", {"max", "xhigh"}, "high"),
        ("minimal", {"minimal"}, "low"),
        ("minimal", {"minimal", "low"}, "medium"),
        ("high", set(), "high"),
        ("none", {"none"}, None),
        ("turbo", {"turbo"}, None),
        ("high", {"minimal", "low", "medium", "high", "xhigh", "max"}, None),
    ],
)
def test_next_effort(requested: str, rejected: set[str], expected: str | None) -> None:
    assert next_effort(requested, rejected) == expected


Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]

EFFORTS: list[Effort] = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]

STRICT_OPENAI_EFFORTS = ("low", "medium", "high")
"""Efforts the strict fake OpenAI upstream accepts (like o3)."""

SUMMARIZED = {"type": "adaptive", "display": "summarized"}
"""The `thinking` the provider sends to Claude 4.6+ with an effort."""


def _xai_effort_rejection(body: dict[str, Any]) -> Reply | None:
    """XAI's rejection of `none`, which grok-4.7 doesn't take (verified live).

    It accepts `max`, which its documentation does not list.
    """
    effort = (
        body.get("reasoning_effort")
        if "messages" in body
        else (body.get("reasoning") or {}).get("effort")
    )
    if effort != "none":
        return None
    error = "This model does not support `reasoning_effort` value `none`."
    return Reply(400, {"code": "invalid-argument", "error": error})


def _meta_effort_rejection(body: dict[str, Any]) -> Reply | None:
    """Meta's rejection of `none` for muse-wonder-1.0 (verified live)."""
    effort = (
        body.get("reasoning_effort")
        if "messages" in body
        else (body.get("reasoning") or {}).get("effort")
    )
    if effort != "none":
        return None
    message = (
        "reasoning_effort 'none' is not supported for model 'muse-wonder-1.0'. "
        "Supported values: [minimal, low, medium, high, xhigh, max]"
    )
    return Reply(
        400,
        {"error": {"code": None, "message": message, "type": "invalid_request_error"}},
    )


def _strict_openai_route(request: StubRequest) -> dict[str, Any] | SSE | Reply | None:
    """The fake upstreams, plus an OpenAI model that rejects other efforts.

    Also grok-4.7, which rejects `none` as xAI does, and
    muse-wonder-1.0, which rejects `none` as Meta does.
    """
    body = request.body or {}
    if body.get("model") == "grok-4.7":
        rejection = _xai_effort_rejection(body)
        if rejection is not None:
            return rejection
    if body.get("model") == "muse-wonder-1.0":
        rejection = _meta_effort_rejection(body)
        if rejection is not None:
            return rejection
    if body.get("model") == "strict-openai":
        param = "reasoning_effort" if "messages" in body else "reasoning.effort"
        effort = (
            body.get("reasoning_effort")
            if "messages" in body
            else (body.get("reasoning") or {}).get("effort")
        )
        if effort is not None and effort not in STRICT_OPENAI_EFFORTS:
            # OpenAI's wording differs between chat completions and Responses
            message = (
                f"Unsupported value: '{param}' does not support '{effort}' with "
                "this model."
                if "messages" in body
                else f"Unsupported value: '{effort}' is not supported with the "
                "'strict-openai' model."
            )
            return Reply(
                400,
                {
                    "error": {
                        "message": f"{message} Supported values are: 'low', "
                        "'medium', and 'high'.",
                        "type": "invalid_request_error",
                        "param": param,
                        "code": "unsupported_value",
                    }
                },
            )
    return route(request)


EFFORT_DEPLOYMENTS = {
    "claude-3-5-haiku": "anthropic/claude-3-5-haiku-20241022",
    "claude-opus-4-6": "anthropic/claude-opus-4-6",
    "claude-opus-5-5": "anthropic/claude-opus-5-5",
    "gemini-2.5-pro": "gemini/gemini-2.5-pro",
    "gemini-3-pro": "gemini/gemini-3-pro-preview",
    "gemini-3.7-flash": "gemini/gemini-3.7-flash",
    "gemini-2.0-flash": "gemini/gemini-2.0-flash",
    # Gemini codenames (current frontier)
    "nimbus": "gemini/nimbus-preview",
    "orion-pro": "gemini/orion-pro-preview",
    "gpt-5": "openai/gpt-5",
    "gpt-5.5": "openai/gpt-5.5",
    "gpt-4.1": "openai/gpt-4.1",
    "grok-4": "xai/grok-4",
    "grok-4.7": "xai/grok-4.7",
    "muse-wonder-1.0": "meta/muse-wonder-1.0",
    "deepseek-reasoner": "deepseek/deepseek-reasoner",
    "strict-openai": "openai/strict-openai",
    # the strict fake as a codename identified by base_model
    "strict-codename": "openai/strict-openai",
}


def _effort_params(model: str, url: str) -> dict[str, Any]:
    if model.startswith("anthropic/"):
        return {"model": model, "api_base": url, "api_key": "fake"}
    if model.startswith("gemini/"):
        return {"model": model, "api_base": f"{url}/v1beta", "api_key": "fake"}
    return {"model": model, "api_base": f"{url}/v1", "api_key": "fake"}


def _effort_model_info(alias: str) -> dict[str, Any]:
    # LiteLLM's map does not know the strict fake; without supports_reasoning,
    # LiteLLM refuses reasoning.effort on the Responses path
    if alias == "strict-openai":
        return {"supports_reasoning": True}
    if alias == "strict-codename":
        return {"supports_reasoning": True, "base_model": "openai/gpt-5.5"}
    return {}


@pytest.fixture(scope="module")
def effort_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiteLLMProxy]:
    with fake_upstream(_strict_openai_route) as upstream:
        config = {
            "model_list": [
                {
                    "model_name": alias,
                    "litellm_params": _effort_params(model, upstream.docker_url),
                    "model_info": _effort_model_info(alias),
                }
                for alias, model in EFFORT_DEPLOYMENTS.items()
            ],
            "router_settings": {"num_retries": 0},
        }
        with run_litellm_proxy(
            tmp_path_factory.mktemp("litellm-effort"), config, capture=True
        ) as proxy:
            yield proxy


def _sent_effort(request: dict[str, Any]) -> Any:
    """The effort-related part of an upstream request."""
    if "generationConfig" in request or "contents" in request:
        return (request.get("generationConfig") or {}).get("thinkingConfig")
    if "output_config" in request or "thinking" in request:
        return (request.get("output_config") or {}).get("effort")
    if "reasoning" in request:
        return (request.get("reasoning") or {}).get("effort")
    return request.get("reasoning_effort")


async def _generate_effort(
    proxy: LiteLLMProxy, alias: str, responses_api: bool | None, effort: Effort
) -> tuple[ModelOutput | Exception, Any]:
    """Generate with `effort`; `responses_api=None` uses the provider default."""
    model_args: dict[str, Any] = (
        # the default needs the route from model info
        {"require_model_info": False}
        if responses_api is None
        else {"responses_api": responses_api, "model_info": False}
    )
    api = _proxy_api(
        get_model(
            f"litellm-proxy/{alias}",
            base_url=proxy.base_url,
            api_key=proxy.api_key,
            max_retries=0,
            memoize=False,
            **model_args,
        )
    )
    call_id = str(uuid.uuid4())
    result = await api.generate(
        [ChatMessageUser(content="Hello")],
        [],
        "none",
        GenerateConfig(
            reasoning_effort=effort, extra_headers={CALL_ID_HEADER: call_id}
        ),
    )
    output = result[0] if isinstance(result, tuple) else result
    sent = None
    if isinstance(output, ModelOutput):
        assert proxy.capture_dir is not None
        sent = _sent_effort(upstream_exchange(proxy.capture_dir, call_id).request)
    return output, sent


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("responses_api", [False, True], ids=["chat", "responses"])
@pytest.mark.parametrize("alias", list(EFFORT_DEPLOYMENTS))
async def test_litellm_proxy_reasoning_effort_never_fails(
    effort_proxy: LiteLLMProxy, alias: str, responses_api: bool
) -> None:
    for effort in EFFORTS:
        output, _ = await _generate_effort(effort_proxy, alias, responses_api, effort)
        assert isinstance(output, ModelOutput), f"{effort}: {output}"


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize(
    "alias,responses_api,effort,sent",
    [
        ("claude-opus-4-6", False, "xhigh", "high"),
        ("claude-opus-4-6", True, "xhigh", "high"),
        ("claude-opus-5-5", True, "max", "max"),
        (
            "gemini-3-pro",
            False,
            "max",
            {"thinkingLevel": "high", "includeThoughts": True},
        ),
        (
            "gemini-3-pro",
            False,
            "minimal",
            {"thinkingLevel": "low", "includeThoughts": True},
        ),
        (
            "gemini-3.7-flash",
            False,
            "minimal",
            {"thinkingLevel": "low", "includeThoughts": True},
        ),
        # codenames need the deployment (model info) to be known as Gemini
        (
            "nimbus",
            None,
            "max",
            {"thinkingLevel": "high", "includeThoughts": True},
        ),
        ("gemini-3-pro", False, "none", None),
        ("orion-pro", None, "none", None),
        (
            "gemini-2.5-pro",
            False,
            "high",
            {"thinkingBudget": 16000, "includeThoughts": True},
        ),
        (
            "gemini-2.5-pro",
            False,
            "max",
            {"thinkingBudget": 32000, "includeThoughts": True},
        ),
        ("gemini-2.5-pro", False, "none", None),
        ("gemini-2.0-flash", False, "high", None),
        ("gpt-5", False, "xhigh", "high"),
        ("gpt-5.5", False, "minimal", "low"),
        ("gpt-4.1", False, "high", None),
        ("grok-4", False, "high", None),
        ("grok-4.7", False, "max", "xhigh"),
        ("grok-4.7", True, "max", "xhigh"),
        ("grok-4.7", False, "none", None),
        ("grok-4.7", True, "none", None),
        ("muse-wonder-1.0", False, "none", None),
        ("muse-wonder-1.0", True, "none", None),
        ("muse-wonder-1.0", True, "max", "max"),
        ("strict-openai", False, "max", "high"),
        ("strict-openai", True, "max", "high"),
        ("strict-openai", False, "none", None),
    ],
)
async def test_litellm_proxy_reasoning_effort_lowered(
    effort_proxy: LiteLLMProxy,
    alias: str,
    responses_api: bool | None,
    effort: Effort,
    sent: Any,
) -> None:
    output, upstream = await _generate_effort(
        effort_proxy, alias, responses_api, effort
    )
    assert isinstance(output, ModelOutput), output
    assert upstream == sent


def _gemini_request(
    alias: str, effort: Effort, config: GenerateConfig | None = None
) -> tuple[str | None, dict[str, Any] | None]:
    """The effort and `thinking` the provider would first send for `alias`."""
    api = _proxy_api(
        get_model(
            f"litellm-proxy/{alias}",
            base_url="http://localhost:4000",
            api_key="sk-test",
            model_info=False,
            memoize=False,
        )
    )
    return _first_request(api, effort, config or GenerateConfig())


def _first_request(
    api: LiteLLMProxyAPI, effort: Effort, config: GenerateConfig
) -> tuple[str | None, dict[str, Any] | None]:
    sent = api._effort_for(api._mapped_effort(effort, config))
    return sent, api._thinking_for(effort, sent, config)


def _budget(tokens: int) -> dict[str, Any]:
    return {"type": "enabled", "budget_tokens": tokens}


@pytest.mark.parametrize(
    "alias,effort,sent,thinking",
    [
        # Gemini 3+: levels, minimal only where supported
        ("gemini-3-pro-preview", "minimal", "low", None),
        ("gemini-3-pro-preview", "max", "high", None),
        ("gemini-3-pro-preview", "medium", "medium", None),
        ("gemini-3.6-flash", "minimal", "minimal", None),
        ("gemini-3.7-flash", "minimal", "low", None),
        ("gemini-3.7-flash", "none", "none", None),
        ("gemini/gemini-helium", "minimal", "minimal", None),
        ("gemini/gemini-4-helium", "minimal", "minimal", None),
        # models that take XHIGH get xhigh for xhigh and max
        ("gemini/gemini-4-hydrogen", "xhigh", "xhigh", None),
        ("gemini/gemini-4-hydrogen", "max", "xhigh", None),
        ("gemini/gemini-4-neon", "xhigh", "xhigh", None),
        ("gemini/gemini-4-neon", "max", "xhigh", None),
        ("vertex_ai/gemini-4-neon", "xhigh", "xhigh", None),
        ("gemini/gemini-helium", "xhigh", "xhigh", None),
        ("gemini/gemini-helium", "max", "xhigh", None),
        ("gemini/gemini-4-helium", "xhigh", "xhigh", None),
        ("gemini/gemini-4-helium", "max", "xhigh", None),
        # models that do not take XHIGH get high
        ("gemini-3-pro-preview", "xhigh", "high", None),
        ("gemini/gemini-4-argon", "xhigh", "high", None),
        ("gemini/gemini-4-carbon", "max", "high", None),
        # thinking-only models keep thinking
        ("gemini-3-pro-preview", "none", None, None),
        ("gemini-2.5-pro", "none", None, None),
        ("gemini/gemini-4-hydrogen", "none", None, None),
        ("gemini/gemini-4-neon", "none", None, None),
        ("gemini/gemini-helium", "none", None, None),
        ("gemini/gemini-4-helium", "none", None, None),
        # codenames are the current frontier
        ("gemini/nimbus-preview", "xhigh", "xhigh", None),
        ("gemini/gemini-4-example", "xhigh", "xhigh", None),
        ("gemini/gemini-4-example", "max", "xhigh", None),
        ("gemini/nimbus-preview", "minimal", "low", None),
        ("gemini/orion-pro-preview", "none", None, None),
        # Gemini 2.5: Inspect's thinking budgets
        ("gemini-2.5-pro", "minimal", None, _budget(2048)),
        ("gemini-2.5-pro", "high", None, _budget(16000)),
        ("gemini-2.5-flash", "max", None, _budget(24576)),
        ("gemini-2.5-pro", "max", None, _budget(32000)),
        ("gemini-2.5-flash", "none", "none", None),
        # no thinking config
        ("gemini-2.0-flash", "high", None, None),
        ("gemini-1.5-pro", "low", None, None),
        # other Google models and other vendors are unchanged
        ("google/gemma-3-27b-it", "high", "high", None),
        ("claude-opus-4-1", "max", "max", None),
        ("gpt-5", "minimal", "minimal", None),
    ],
)
def test_litellm_proxy_gemini_effort(
    alias: str, effort: Effort, sent: str | None, thinking: dict[str, Any] | None
) -> None:
    assert _gemini_request(alias, effort) == (sent, thinking)


@pytest.mark.parametrize(
    "effort,sent", [("max", "xhigh"), ("xhigh", "xhigh"), ("none", "none")]
)
def test_litellm_proxy_grok_effort(effort: Effort, sent: str) -> None:
    # xAI accepts `max` but documents no level above `xhigh`; `none` is
    # dropped only once xAI rejects it
    assert _gemini_request("xai/grok-4.7", effort) == (sent, None)


def test_litellm_proxy_gemini_budget_yields_to_extra_body() -> None:
    config = GenerateConfig(extra_body={"thinking": _budget(500)})
    assert _gemini_request("gemini-2.5-pro", "max", config) == ("high", None)


def test_litellm_proxy_gemini_budget_rejected_sends_effort() -> None:
    api = _proxy_api(
        get_model(
            "litellm-proxy/gemini-2.5-flash",
            base_url="http://localhost:4000",
            api_key="sk-test",
            model_info=False,
            memoize=False,
        )
    )
    api._thinking_unsupported = True
    assert _first_request(api, "max", GenerateConfig()) == ("high", None)
    assert _first_request(api, "minimal", GenerateConfig()) == ("minimal", None)


def test_litellm_proxy_gemini_effort_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    _gemini_request("gemini-3-pro-preview", "minimal")
    _gemini_request("gemini-3-pro-preview", "none")
    _gemini_request("gemini-3-pro-preview", "max")
    _gemini_request("gemini-3-pro-preview", "xhigh")
    _gemini_request("gemini/gemini-4-argon", "max")
    _gemini_request("gemini/gemini-4-neon", "xhigh")
    _gemini_request("gemini/gemini-4-neon", "max")
    _gemini_request("gemini-2.5-pro", "high")
    assert warnings == [
        "Model gemini-3-pro-preview does not support minimal thinking; "
        "using low instead.",
        "Thinking cannot be disabled for model gemini-3-pro-preview.",
        "Inspect maps xhigh and max to high for model gemini-3-pro-preview.",
        "Inspect maps xhigh and max to high for model gemini/gemini-4-argon.",
    ]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize(
    "alias,effort,sent",
    [
        ("strict-codename", "max", "high"),
        ("strict-codename", "xhigh", "high"),
        ("strict-codename", "none", None),
        # OpenAI applies its own rules to gpt-5 on Responses
        ("gpt-5", "high", "high"),
    ],
)
async def test_litellm_proxy_reasoning_effort_lowered_responses_default(
    effort_proxy: LiteLLMProxy,
    monkeypatch: pytest.MonkeyPatch,
    alias: str,
    effort: Effort,
    sent: Any,
) -> None:
    # the fake upstream stands in for OpenAI's API
    monkeypatch.setattr(
        litellm_proxy_module, "is_openai_api_base", lambda api_base: True
    )
    default = _proxy_api(
        get_model(
            f"litellm-proxy/{alias}",
            base_url=effort_proxy.base_url,
            api_key=effort_proxy.api_key,
            require_model_info=False,
            memoize=False,
        )
    )
    assert default.responses_api is True
    output, upstream = await _generate_effort(effort_proxy, alias, None, effort)
    assert isinstance(output, ModelOutput), output
    assert upstream == sent


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_litellm_proxy_reasoning_effort_remembered(
    effort_proxy: LiteLLMProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    attempts = 0
    generate = OpenAICompatibleAPI.generate

    async def counting_generate(self: Any, *args: Any) -> Any:
        nonlocal attempts
        attempts += 1
        return await generate(self, *args)

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", counting_generate)
    api = _proxy_api(
        get_model(
            "litellm-proxy/gpt-5.5",
            base_url=effort_proxy.base_url,
            api_key=effort_proxy.api_key,
            model_info=False,
            max_retries=0,
            memoize=False,
        )
    )
    for expected_attempts in (2, 3):
        result = await api.generate(
            [ChatMessageUser(content="Hello")],
            [],
            "none",
            GenerateConfig(reasoning_effort="minimal"),
        )
        output = result[0] if isinstance(result, tuple) else result
        assert isinstance(output, ModelOutput)
        assert attempts == expected_attempts
    assert warnings == [
        "LiteLLM proxy model 'gpt-5.5' does not accept reasoning_effort='minimal'; "
        "using 'low'."
    ]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize(
    "alias,effort,display,upstream",
    [
        (
            "claude-opus-5-5",
            "xhigh",
            "summarized",
            {"thinking": SUMMARIZED, "output_config": {"effort": "xhigh"}},
        ),
        (
            "claude-opus-5-5",
            "high",
            "omitted",
            {
                "thinking": {"type": "adaptive", "display": "omitted"},
                "output_config": {"effort": "high"},
            },
        ),
        # LiteLLM rejects xhigh for 4.6; the lowered effort keeps the thinking
        (
            "claude-opus-4-6",
            "xhigh",
            "summarized",
            {"thinking": SUMMARIZED, "output_config": {"effort": "high"}},
        ),
        # no effort: LiteLLM's default thinking, not ours
        ("claude-opus-5-5", "none", "summarized", {}),
    ],
)
async def test_litellm_proxy_claude_thinking_upstream(
    effort_proxy: LiteLLMProxy,
    alias: str,
    effort: Effort,
    display: str,
    upstream: dict[str, Any],
) -> None:
    api = _proxy_api(
        get_model(
            f"litellm-proxy/{alias}",
            base_url=effort_proxy.base_url,
            api_key=effort_proxy.api_key,
            model_info=False,
            max_retries=0,
            memoize=False,
            thinking_display=display,
        )
    )
    call_id = str(uuid.uuid4())
    result = await api.generate(
        [ChatMessageUser(content="Hello")],
        [],
        "none",
        GenerateConfig(
            reasoning_effort=effort, extra_headers={CALL_ID_HEADER: call_id}
        ),
    )
    output = result[0] if isinstance(result, tuple) else result
    assert isinstance(output, ModelOutput), output
    assert effort_proxy.capture_dir is not None
    request = upstream_exchange(effort_proxy.capture_dir, call_id).request
    sent = {
        key: request[key] for key in ("thinking", "output_config") if key in request
    }
    assert sent == upstream


def _adaptive_only_route(request: StubRequest) -> dict[str, Any] | SSE | Reply | None:
    """The fake upstreams, with Claude rejecting extended thinking as 4.7+ do."""
    body = request.body or {}
    if (body.get("thinking") or {}).get("type") == "enabled":
        return Reply(
            400, _anthropic_error("invalid_request_error", ADAPTIVE_THINKING_REJECTION)
        )
    return route(request)


CODENAME_BASE_MODEL = {"base_model": "anthropic/claude-opus-5-5"}


@pytest.fixture(scope="module")
def codename_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiteLLMProxy]:
    with fake_upstream(_adaptive_only_route) as upstream:

        def params(model: str) -> dict[str, Any]:
            return {"model": model, "api_base": upstream.docker_url, "api_key": "fake"}

        # distinct upstream names: LiteLLM applies a deployment's model_info
        # flags to every deployment of the same upstream model
        config = {
            "model_list": [
                {
                    "model_name": "metis",
                    "litellm_params": params("anthropic/metis-v2"),
                    "model_info": CODENAME_BASE_MODEL,
                },
                {
                    "model_name": "metis-adaptive",
                    "litellm_params": params("anthropic/metis-v3"),
                    "model_info": CODENAME_BASE_MODEL
                    | {"supports_reasoning": True, "supports_adaptive_thinking": True},
                },
                # model info from limits alone: LiteLLM refuses the effort
                {
                    "model_name": "metis-limits",
                    "litellm_params": params("anthropic/metis-v4"),
                    "model_info": {"max_input_tokens": 200000},
                },
                {
                    "model_name": "bedrock-metis-limits",
                    "litellm_params": {
                        "model": "bedrock/converse/us.anthropic.metis-v5:0",
                        "api_base": upstream.docker_url,
                        "aws_access_key_id": "fake",
                        "aws_secret_access_key": "fake",
                        "aws_region_name": "us-east-1",
                    },
                    "model_info": {"max_input_tokens": 200000},
                },
            ],
            "router_settings": {"num_retries": 0},
        }
        with run_litellm_proxy(
            tmp_path_factory.mktemp("litellm-codename"), config, capture=True
        ) as proxy:
            yield proxy


async def _generate_codename(
    proxy: LiteLLMProxy, alias: str, stream: bool
) -> tuple[ModelOutput | Exception, str]:
    api = _proxy_api(
        get_model(
            f"litellm-proxy/{alias}",
            base_url=proxy.base_url,
            api_key=proxy.api_key,
            max_retries=0,
            memoize=False,
            stream=stream,
        )
    )
    call_id = str(uuid.uuid4())
    result = await api.generate(
        [ChatMessageUser(content="Hello")],
        [],
        "none",
        GenerateConfig(
            reasoning_effort="high", extra_headers={CALL_ID_HEADER: call_id}
        ),
    )
    return (result[0] if isinstance(result, tuple) else result), call_id


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True])
async def test_litellm_proxy_codename_extended_thinking_rejected(
    codename_proxy: LiteLLMProxy, stream: bool
) -> None:
    # LiteLLM sends extended thinking to a codename, even with base_model
    output, _ = await _generate_codename(codename_proxy, "metis", stream)
    assert isinstance(output, PrerequisiteError), output
    assert "supports_adaptive_thinking: true" in str(output.message)
    assert "add to the 'metis' deployment" in str(output.message)


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize(
    "alias,base_model", [("metis-limits", False), ("bedrock-metis-limits", True)]
)
async def test_litellm_proxy_codename_effort_refused_names_fix(
    codename_proxy: LiteLLMProxy,
    monkeypatch: pytest.MonkeyPatch,
    alias: str,
    base_model: bool,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    # the fake Bedrock upstream speaks Converse JSON only, not the eventstream
    output, _ = await _generate_codename(codename_proxy, alias, stream=False)
    assert isinstance(output, ModelOutput), output
    [warning] = warnings
    assert "does not accept reasoning_effort='high'; sending no reasoning_effort" in (
        warning
    )
    assert "supports_adaptive_thinking: true" in warning
    assert f"add to the '{alias}' deployment" in warning
    assert ("base_model: anthropic/" in warning) == base_model


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True])
async def test_litellm_proxy_codename_adaptive_thinking_flag(
    codename_proxy: LiteLLMProxy, stream: bool
) -> None:
    # the fix the error names
    output, call_id = await _generate_codename(codename_proxy, "metis-adaptive", stream)
    assert isinstance(output, ModelOutput), output
    assert codename_proxy.capture_dir is not None
    request = upstream_exchange(codename_proxy.capture_dir, call_id).request
    assert request["thinking"] == SUMMARIZED
    assert request["output_config"] == {"effort": "high"}


# Claude request shaping, prompt caching and defaults ----------------------


@pytest.mark.parametrize(
    "names,vendor",
    [
        (["anthropic/claude-metis-v1"], "anthropic"),
        (["bedrock/converse/us.anthropic.claude-metis-v1:0"], "anthropic"),
        (["vertex_ai/claude-opus-5-5@default"], "anthropic"),
        (["anthropic/metis"], "anthropic"),
        ([None, None, "claude-metis"], "anthropic"),
        (["hosted_vllm/llama-4", "claude-metis"], "anthropic"),
        (["xai/mimas"], "grok"),
        (["meta/muse-wonder-1.0"], "meta"),
        (["meta/nebula"], "meta"),
        (["openrouter/meta/muse-spark-1.3"], "meta"),
        ([None, "muse-wonder"], "meta"),
        # another host's model named `muse-`
        (["hosted_vllm/muse-spark-1.3"], None),
        (["fireworks_ai/accounts/fireworks/models/muse-glimmer-30b"], None),
        (["fireworks/muse-glimmer-30b"], None),
        # Llama is served as open weights by many providers
        (["meta_llama/Llama-4-Maverick-17B-128E-Instruct-FP8"], None),
        (["together_ai/meta-llama/Llama-3.3-70B-Instruct-Turbo"], None),
        (["vertex_ai/meta/llama-3.1-405b-instruct-maas"], None),
        (["meta/llama-3.1-405b-instruct"], None),
        (["nvidia_nim/meta/llama-3.1-70b-instruct"], None),
        (["openrouter/x-ai/grok-5"], "grok"),
        (["gemini/gemini-4-pro"], "google"),
        (["google/nimbus-preview"], "google"),
        (["gemini/nimbus-preview"], "google"),
        (["openai/gpt-7-preview"], "openai"),
        (["azure/o5-mini"], "openai"),
        (["bedrock/converse/us.openai.gpt-6-astra"], "openai"),
        (["openai/gpt-oss-120b"], None),
        (["hosted_vllm/llama-4"], None),
        (["openai/mimas"], None),
        ([None], None),
    ],
)
def test_upstream_vendor(names: list[str | None], vendor: str | None) -> None:
    assert upstream_vendor(names) == vendor


def _frontier_model(vendor: str) -> str:
    return FRONTIER_MODELS[vendor].split("/", 1)[1]


@pytest.mark.parametrize(
    "vendor,litellm_provider",
    [
        ("anthropic", "anthropic"),
        ("openai", "openai"),
        ("google", "gemini"),
        ("grok", "xai"),
        ("meta", "meta"),
    ],
)
def test_frontier_base_model(vendor: Vendor, litellm_provider: str) -> None:
    assert frontier_base_model(vendor) == (
        f"{litellm_provider}/{_frontier_model(vendor)}"
    )


def _cached(block: dict[str, Any]) -> bool:
    return block.get("cache_control") == {"type": "ephemeral"}


def test_with_cache_breakpoints() -> None:
    messages: list[Any] = [
        {"role": "system", "content": "Be helpful."},
        {"role": "user", "content": [{"type": "text", "text": "Look up ABC."}]},
        {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]},
        {"role": "tool", "tool_call_id": "call_1", "content": "ABC is 1."},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Done."}],
            "thinking_blocks": [THINKING],
        },
    ]
    result: list[Any] = with_cache_breakpoints(messages)
    assert _cached(result[0]["content"][-1])
    assert not _cached(result[1]["content"][-1])
    # an assistant turn with only tool calls has no block to mark
    assert result[2]["content"] is None
    assert result[3]["content"] == [
        {"type": "text", "text": "ABC is 1.", "cache_control": {"type": "ephemeral"}}
    ]
    assert _cached(result[4]["content"][-1])
    assert result[4]["thinking_blocks"] == [THINKING]
    # the input is not modified
    assert messages[0]["content"] == "Be helpful."
    assert "cache_control" not in messages[4]["content"][-1]


def test_with_cache_breakpoints_single_message() -> None:
    result: list[Any] = with_cache_breakpoints([{"role": "user", "content": "Hi"}])
    assert _cached(result[0]["content"][-1])
    assert with_cache_breakpoints([]) == []


def test_with_tool_cache_breakpoint() -> None:
    tools: list[Any] = [
        {"type": "function", "function": {"name": name, "parameters": {}}}
        for name in ("a", "b")
    ]
    result: list[Any] = with_tool_cache_breakpoint(tools)
    assert "cache_control" not in result[0]["function"]
    assert _cached(result[1]["function"])
    assert "cache_control" not in tools[1]["function"]
    assert with_tool_cache_breakpoint([]) == []


@pytest.mark.parametrize(
    "details,ttl",
    [
        ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 20}, "1h"),
        ({"ephemeral_5m_input_tokens": 20, "ephemeral_1h_input_tokens": 0}, "5m"),
        ({"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 20}, "1h"),
        ({"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}, None),
        (None, None),
    ],
)
def test_cache_write_ttl(details: dict[str, int] | None, ttl: str | None) -> None:
    prompt_tokens_details: dict[str, Any] = {"cache_write_tokens": 20}
    if details is not None:
        prompt_tokens_details["cache_creation_token_details"] = details
    assert cache_write_ttl({"prompt_tokens_details": prompt_tokens_details}) == ttl


def _alias_provider(alias: str, **model_args: Any) -> LiteLLMProxyAPI:
    api = get_model(
        f"litellm-proxy/{alias}",
        base_url="http://localhost:4000/v1",
        api_key="key",
        model_info=False,
        memoize=False,
        **model_args,
    ).api
    assert isinstance(api, LiteLLMProxyAPI)
    return api


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "config,max_tokens",
    [
        (GenerateConfig(), 32000),
        (GenerateConfig(reasoning_effort="none"), 32000),
        (GenerateConfig(reasoning_effort="minimal"), 36096),
        (GenerateConfig(reasoning_effort="low"), 36096),
        (GenerateConfig(reasoning_effort="high"), 48000),
        # a name that is no known release stops at 64k
        (GenerateConfig(reasoning_effort="xhigh"), 64000),
        (GenerateConfig(reasoning_effort="max"), 64000),
        # not sent through the proxy, so no room is made for it
        (GenerateConfig(reasoning_tokens=8000), 32000),
    ],
)
def test_claude_max_tokens(config: GenerateConfig, max_tokens: int) -> None:
    assert _alias_provider("claude-metis").max_tokens_for_config(config) == max_tokens


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "alias,effort,max_tokens",
    [
        # never above the release's output limit
        ("claude-opus-4-1", "low", 32000),
        ("claude-opus-4-1", "max", 32000),
        ("claude-haiku-4-5", "max", 64000),
        # Claude 3 and 3.5 default to 4,096, as on the native provider
        ("claude-3-5-sonnet-20241022", None, 4096),
        ("claude-3-5-sonnet-20241022", "high", 4096),
        # the output limit when the request runs at xhigh or max
        ("claude-opus-4-8", "max", 128000),
        ("claude-sonnet-5", "xhigh", 128000),
        ("claude-opus-4-8", "high", 48000),
        # Sonnet 4.6 runs xhigh as high
        ("claude-sonnet-4-6", "xhigh", 48000),
        ("claude-sonnet-4-6", "max", 128000),
        # an unlisted Claude 5 line is still Claude 5
        ("claude-saga-5", "max", 128000),
        # names that say nothing of the release, or an unlisted 4.x
        ("claude-prod", "max", 64000),
        ("claude-opus-4-latest", "max", 64000),
        ("claude-prod", "high", 48000),
    ],
)
def test_claude_max_tokens_by_release(alias: str, effort: Any, max_tokens: int) -> None:
    config = GenerateConfig(reasoning_effort=effort)
    assert _alias_provider(alias).max_tokens_for_config(config) == max_tokens


@skip_if_no_openai_package
async def test_reasoning_tokens_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])

    async def generate(self: Any, *args: Any) -> ModelOutput:
        return ModelOutput.from_content("claude", "Hi")

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    api = _alias_provider("claude-metis")
    for _ in range(2):
        await api.generate(
            [ChatMessageUser(content="Hi")],
            [],
            "none",
            GenerateConfig(reasoning_tokens=8000),
        )
    assert len(warnings) == 1
    assert "so it is ignored" in warnings[0]


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "before,stop_reason,rejection_kept",
    [
        (None, "content_filter", True),
        # an attempt with a choice or reported usage is output
        ("metered", "content_filter", False),
        ("choice", "content_filter", False),
        # an attempt with neither (older LiteLLM's choices=[]) is not
        ("empty", "content_filter", True),
        ("empty", "model_length", True),
    ],
)
async def test_gemini_rejection_label_only_without_earlier_output(
    monkeypatch: pytest.MonkeyPatch,
    before: str | None,
    stop_reason: StopReason,
    rejection_kept: bool,
) -> None:
    """A final rejection keeps its label unless a malformed-function-call attempt before it delivered output or usage."""
    rejection = ModelOutput.from_content("gemini", "blocked", stop_reason=stop_reason)
    rejection._rejection = True
    usage = ModelUsage(input_tokens=100, output_tokens=7, total_tokens=107)
    earlier = {
        "metered": ModelOutput.from_content("gemini", "", stop_reason="stop"),
        "choice": ModelOutput.from_content("gemini", "", stop_reason="stop"),
        "empty": ModelOutput(model="gemini"),
    }
    if before == "metered":
        earlier["metered"].usage = usage
    outputs = [rejection] if before is None else [earlier[before], rejection]

    async def generate(self: Any, *args: Any) -> ModelOutput:
        return outputs.pop(0)

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    api = _alias_provider("gemini-3-pro-preview")
    assert api._vendor == "google"
    output = await api.generate(
        [ChatMessageUser(content="Weather in Paris?")],
        [ToolInfo(name="get_weather", description="Get the weather.")],
        "auto",
        GenerateConfig(),
    )
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == stop_reason
    assert outputs == []
    assert output._rejection is rejection_kept
    assert output.usage == (usage if before == "metered" else None)


@skip_if_no_openai_package
def test_claude_max_tokens_capped_by_output_limit() -> None:
    set_model_info("litellm-proxy/claude-small", ModelInfo(output_tokens=8192))
    api = _alias_provider("claude-small")
    assert api.max_tokens_for_config(GenerateConfig(reasoning_effort="max")) == 8192


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "rows,max_tokens",
    [
        # the proxy's limit for the deployment, though the release allows more
        ([("anthropic/claude-opus-4-8", 64000)], 64000),
        ([("bedrock/converse/us.anthropic.claude-sonnet-4-6", 64000)], 64000),
        # the lowest, since the router can send a request to any deployment
        (
            [
                ("anthropic/claude-opus-4-8", 128000),
                ("anthropic/claude-opus-4-8", 64000),
            ],
            64000,
        ),
        ([("anthropic/claude-opus-4-8", 128000)], 128000),
        ([("anthropic/claude-opus-4-8", None)], 128000),
    ],
)
def test_claude_max_tokens_capped_by_proxy_output_limit(
    model_info_stub: ModelInfoStub, rows: list[tuple[str, int | None]], max_tokens: int
) -> None:
    model_info_stub.body = json.dumps(
        {
            "data": [
                _row("claude", model, max_input_tokens=200000)
                | (
                    {
                        "model_info": {
                            "max_input_tokens": 200000,
                            "max_output_tokens": limit,
                        }
                    }
                    if limit
                    else {}
                )
                for model, limit in rows
            ]
        }
    ).encode()
    api = _stub_provider(model_info_stub, memoize=False)
    assert (
        api.max_tokens_for_config(GenerateConfig(reasoning_effort="max")) == max_tokens
    )


@skip_if_no_openai_package
def test_max_tokens_default_only_for_claude() -> None:
    assert _alias_provider("gpt-5").max_tokens_for_config(GenerateConfig()) is None


@pytest.mark.parametrize(
    "family,adaptive",
    [
        ("claude-opus-4-6", True),
        ("claude-opus-4-7", True),
        ("claude-sonnet-5", True),
        ("claude-opus-5-5", True),
        ("claude-fable-5-1", True),
        ("claude-metis", True),
        ("metis", True),
        ("claude-sonnet-4-5", False),
        ("claude-sonnet-4-5-20250929", False),
        ("claude-haiku-4-5", False),
        ("claude-opus-4-1", False),
        ("claude-opus-4-0", False),
        ("claude-sonnet-4", False),
        ("claude-sonnet-4-20250514", False),
        ("claude-sonnet-4@20250514", False),
        ("claude-3-7-sonnet-20250219", False),
        ("claude-3-5-haiku-20241022", False),
        ("claude-3-opus-20240229", False),
        # dotted versions (e.g. OpenRouter) and version-first names
        ("claude-3.5-sonnet", False),
        ("claude-3.7-sonnet", False),
        ("claude-sonnet-4.5", False),
        ("claude-opus-4.1", False),
        ("claude-4-sonnet", False),
        ("claude-4-opus", False),
        ("claude-4.5-sonnet", False),
        ("claude-sonnet-4:beta", False),
        # a deployment label after the version, and a Claude 3 alias with no line
        ("claude-sonnet-4-prod", False),
        ("claude-opus-4-thinking", False),
        ("claude-3-7", False),
        # `latest` on a Claude 4 name is the newest 4.x of that line
        ("claude-sonnet-4-latest", True),
        ("claude-sonnet-4@latest", True),
        ("claude-haiku-4-latest", False),
        # retired models, read as unknown releases like any other unlisted name
        ("claude-2.1", True),
        ("claude-instant-1.2", True),
        ("claude-v2", True),
        ("claude-sonnet-4.6", True),
        ("claude-opus-4.7", True),
        ("claude-opus-5.5", True),
        ("claude-opus-4-6-20260101", True),
    ],
)
def test_claude_thinks_adaptively(family: str, adaptive: bool) -> None:
    assert claude_thinks_adaptively(family) == adaptive


class _SentConfigs(NamedTuple):
    configs: list[GenerateConfig]
    """The config of each request the provider made."""


@pytest.fixture
def sent_configs(monkeypatch: pytest.MonkeyPatch) -> _SentConfigs:
    """Record each request's config instead of sending it."""
    sent = _SentConfigs(configs=[])

    async def generate(
        self: Any, input: Any, tools: Any, tool_choice: Any, config: GenerateConfig
    ) -> ModelOutput:
        sent.configs.append(config)
        return ModelOutput.from_content("claude", "Hi")

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    return sent


async def _sent_thinking(
    api: LiteLLMProxyAPI, sent: _SentConfigs, config: GenerateConfig
) -> Any:
    await api.generate([ChatMessageUser(content="Hi")], [], "none", config)
    return (sent.configs[-1].extra_body or {}).get("thinking")


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "alias,effort,thinking",
    [
        ("claude-opus-5-5", "high", SUMMARIZED),
        ("claude-opus-4-6", "low", SUMMARIZED),
        ("claude-metis", "max", SUMMARIZED),
        # LiteLLM would replace the effort's thinking budget with its own
        ("claude-sonnet-4-5", "high", None),
        ("claude-3-7-sonnet", "high", None),
        # adaptive thinking without an effort would change the model's behavior
        ("claude-opus-5-5", None, None),
        ("claude-opus-5-5", "none", None),
        ("gpt-5.5", "high", None),
        ("gemini-3-pro", "high", None),
    ],
)
async def test_claude_thinking_display(
    sent_configs: _SentConfigs, alias: str, effort: Any, thinking: Any
) -> None:
    config = GenerateConfig(reasoning_effort=effort)
    assert await _sent_thinking(_alias_provider(alias), sent_configs, config) == (
        thinking
    )


@skip_if_no_openai_package
async def test_claude_thinking_display_omitted(sent_configs: _SentConfigs) -> None:
    api = _alias_provider("claude-opus-5-5", thinking_display="omitted")
    config = GenerateConfig(reasoning_effort="high")
    assert await _sent_thinking(api, sent_configs, config) == {
        "type": "adaptive",
        "display": "omitted",
    }


@skip_if_no_openai_package
def test_claude_thinking_display_must_be_valid() -> None:
    with pytest.raises(ValueError, match="thinking_display"):
        _alias_provider("claude-opus-5-5", thinking_display="full")


@skip_if_no_openai_package
async def test_claude_thinking_not_on_responses(sent_configs: _SentConfigs) -> None:
    api = _alias_provider("claude-opus-5-5", responses_api=True)
    config = GenerateConfig(reasoning_effort="high")
    assert await _sent_thinking(api, sent_configs, config) is None


@skip_if_no_openai_package
async def test_claude_thinking_keeps_extra_body(sent_configs: _SentConfigs) -> None:
    api = _alias_provider("claude-opus-5-5")
    await _sent_thinking(
        api,
        sent_configs,
        GenerateConfig(reasoning_effort="high", extra_body={"top_k": 5}),
    )
    assert sent_configs.configs[-1].extra_body == {"top_k": 5, "thinking": SUMMARIZED}
    user_thinking = {"type": "adaptive", "display": "omitted"}
    config = GenerateConfig(
        reasoning_effort="high", extra_body={"thinking": user_thinking}
    )
    assert await _sent_thinking(api, sent_configs, config) == user_thinking


@skip_if_no_openai_package
def test_claude_thinking_in_request_body() -> None:
    api = _alias_provider("claude-opus-5-5")
    config = GenerateConfig(
        reasoning_effort="high",
        extra_body={"thinking": SUMMARIZED},
    )
    params = api.completion_params(config, tools=False)
    assert params["reasoning_effort"] == "high"
    assert params["extra_body"] == {"thinking": SUMMARIZED}


@pytest.mark.parametrize(
    "message,rejected",
    [
        (
            "litellm.UnsupportedParamsError: anthropic does not support "
            "parameters: ['thinking'], for model=metis.",
            True,
        ),
        (
            "litellm.BadRequestError: AnthropicException - "
            '{"type":"error","error":{"type":"invalid_request_error","message":'
            "\"thinking.adaptive.display: Input should be 'summarized', "
            "'omitted'\"}}",
            True,
        ),
        (
            "litellm.BadRequestError: AnthropicException - "
            '{"type":"error","error":{"type":"invalid_request_error","message":'
            '"adaptive thinking is not supported on this model"}}',
            True,
        ),
        # both words, but not about the thinking parameter
        (
            "messages.3.content.0: the display of a thinking block is invalid",
            False,
        ),
        (
            "litellm.UnsupportedParamsError: anthropic does not support "
            "parameters: ['reasoning_effort'], for model=metis.",
            False,
        ),
        ("prompt is too long: 250000 tokens > 200000 maximum", False),
    ],
)
def test_rejected_thinking(message: str, rejected: bool) -> None:
    assert rejected_thinking(message) == rejected


@skip_if_no_openai_package
def test_thinking_rejection_reaches_generate_unchanged() -> None:
    # generate() retries on the BadRequestError that handle_bad_request returns
    for message in (
        "thinking.adaptive.display: Input should be 'summarized', 'omitted'",
        "adaptive thinking is not supported on this model",
        "litellm.UnsupportedParamsError: anthropic does not support "
        "parameters: ['thinking'], for model=metis.",
    ):
        error = _bad_request(message)
        assert _alias_provider("claude-opus-5-5").handle_bad_request(error) is error


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "fallback",
    ["reasoning_effort=high is not supported", "adaptive thinking is not supported"],
)
async def test_no_retry_for_fallback_rejection(
    monkeypatch: pytest.MonkeyPatch, fallback: str
) -> None:
    error = _bad_request(
        f"Invalid tools\nLiteLLM: model group 'primary' failed. {fallback}"
    )
    generate = AsyncMock(return_value=error)
    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    await _alias_provider("claude-opus-5-5").generate(
        [ChatMessageUser(content="Hi")],
        [],
        "none",
        GenerateConfig(reasoning_effort="high"),
    )
    generate.assert_awaited_once()


@skip_if_no_openai_package
async def test_claude_thinking_rejected_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    configs: list[GenerateConfig] = []

    async def generate(
        self: Any, input: Any, tools: Any, tool_choice: Any, config: GenerateConfig
    ) -> ModelOutput | BadRequestError:
        configs.append(config)
        if "thinking" in (config.extra_body or {}):
            return _bad_request(
                "litellm.BadRequestError: AnthropicException - thinking.adaptive."
                "display: Extra inputs are not permitted"
            )
        return ModelOutput.from_content("claude", "Hi")

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    api = _alias_provider("claude-opus-5-5")
    for expected_attempts in (2, 3):
        result = await api.generate(
            [ChatMessageUser(content="Hi")],
            [],
            "none",
            GenerateConfig(reasoning_effort="high"),
        )
        assert isinstance(result, ModelOutput)
        assert len(configs) == expected_attempts
    # the effort is still sent
    assert configs[-1].reasoning_effort == "high"
    assert warnings == [
        "LiteLLM proxy model 'claude-opus-5-5' does not accept "
        "thinking={'type': 'adaptive', 'display': 'summarized'}; sending no "
        "thinking parameter, so its thinking may not be summarized."
    ]


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "alias,hint",
    [("claude-metis", True), ("claude-sonnet-4-5", False), ("gpt-5.5", False)],
)
async def test_effort_refused_hint_only_for_adaptive_claude(
    monkeypatch: pytest.MonkeyPatch, alias: str, hint: bool
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])

    async def generate(
        self: Any, input: Any, tools: Any, tool_choice: Any, config: GenerateConfig
    ) -> ModelOutput | BadRequestError:
        if config.reasoning_effort is not None:
            return _bad_request(
                "litellm.UnsupportedParamsError: anthropic does not support "
                f"parameters: ['reasoning_effort'], for model={alias}."
            )
        return ModelOutput.from_content(alias, "Hi")

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    await _alias_provider(alias).generate(
        [ChatMessageUser(content="Hi")],
        [],
        "none",
        GenerateConfig(reasoning_effort="high"),
    )
    [warning] = warnings
    assert ("supports_adaptive_thinking: true" in warning) == hint


@skip_if_no_openai_package
@pytest.mark.parametrize("alias", ["gemini/gemini-4-neon", "vertex_ai/gemini-4-neon"])
@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_litellm_proxy_gemini_xhigh_rejected_is_lowered(
    monkeypatch: pytest.MonkeyPatch, alias: str, effort: Effort
) -> None:
    # an older LiteLLM proxy, or a model without xhigh, rejects xhigh
    warnings: list[str] = []
    monkeypatch.setattr(litellm_proxy_module.logger, "warning", warnings.append)
    monkeypatch.setattr(inspect_logger, "_warned", [])
    efforts: list[str | None] = []

    async def generate(
        self: Any, input: Any, tools: Any, tool_choice: Any, config: GenerateConfig
    ) -> ModelOutput | BadRequestError:
        efforts.append(config.reasoning_effort)
        if config.reasoning_effort == "xhigh":
            return _bad_request(
                "litellm.UnsupportedParamsError: Invalid `reasoning_effort`: "
                "'xhigh'. Must be one of: 'minimal', 'low', 'medium', 'high'."
            )
        return ModelOutput.from_content(alias, "Hi")

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    api = _alias_provider(alias)
    for _ in range(2):
        result = await api.generate(
            [ChatMessageUser(content="Hi")],
            [],
            "none",
            GenerateConfig(reasoning_effort=effort),
        )
        assert isinstance(result, ModelOutput), result
    # the rejection is remembered, so the second request sends high directly
    assert efforts == ["xhigh", "high", "high"]
    assert len(warnings) == 1, warnings
    assert "does not accept reasoning_effort=" in warnings[0]
    assert "using 'high'" in warnings[0]


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "param,lowered", [("reasoning.effort", True), ("temperature", False)]
)
async def test_effort_rejection_named_by_error_param_is_lowered(
    monkeypatch: pytest.MonkeyPatch, param: str, lowered: bool
) -> None:
    efforts: list[str | None] = []

    async def generate(
        self: Any, input: Any, tools: Any, tool_choice: Any, config: GenerateConfig
    ) -> ModelOutput | BadRequestError:
        efforts.append(config.reasoning_effort)
        if config.reasoning_effort == "xhigh":
            return _bad_request(OPENAI_RESPONSES_VALUE_REJECTED, param)
        return ModelOutput.from_content("gpt-5", "Hi")

    monkeypatch.setattr(OpenAICompatibleAPI, "generate", generate)
    result = await _alias_provider("gpt-5").generate(
        [ChatMessageUser(content="Hi")],
        [],
        "none",
        GenerateConfig(reasoning_effort="xhigh"),
    )
    assert isinstance(result, ModelOutput if lowered else BadRequestError)
    assert efforts == (["xhigh", "high"] if lowered else ["xhigh"])


@skip_if_no_openai_package
def test_claude_keeps_full_tool_schemas() -> None:
    assert _alias_provider("claude-metis").schema_exclude_fields is None
    assert _alias_provider("gpt-5").schema_exclude_fields is not None


@skip_if_no_openai_package
def test_streams_by_default() -> None:
    config = GenerateConfig()
    assert _alias_provider("gpt-5").resolve_stream(config)
    assert not _alias_provider("gpt-5", stream=False).resolve_stream(config)
    assert not _alias_provider("gpt-5", responses_api=True).resolve_stream(config)
    assert not _alias_provider("gpt-5").resolve_stream(
        GenerateConfig(prompt_logprobs=1)
    )


@skip_if_no_openai_package
def test_provider_bad_request_prefill() -> None:
    message = (
        "litellm.BadRequestError: AnthropicException - "
        '{"type":"error","error":{"type":"invalid_request_error","message":'
        '"This model does not support assistant message prefill. The '
        'conversation must end with a user message."}}\nmodel=claude-metis'
    )
    error = _provider().handle_bad_request(_bad_request(message))
    assert isinstance(error, PrefillNotSupportedError)
    assert "ends with an assistant message" in str(error)
    assert "This model does not support assistant message prefill." in str(error)


ADAPTIVE_THINKING_REJECTION = (
    '"thinking.type.enabled" is not supported for this model. Use '
    '"thinking.type.adaptive" and "output_config.effort" to control thinking '
    "behavior."
)
"""Anthropic's message for extended thinking sent to Claude 4.7+."""


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "message",
    [
        # as LiteLLM wraps it: the upstream body, JSON-escaped
        "litellm.BadRequestError: AnthropicException - "
        + json.dumps(
            _anthropic_error("invalid_request_error", ADAPTIVE_THINKING_REJECTION)
        )
        + "\nmodel=metis",
        ADAPTIVE_THINKING_REJECTION,
    ],
)
def test_provider_bad_request_adaptive_thinking_required(message: str) -> None:
    error = _alias_provider("metis").handle_bad_request(_bad_request(message))
    assert isinstance(error, PrerequisiteError)
    text = str(error.message)
    assert "LiteLLM proxy model 'metis' takes only adaptive thinking" in text
    assert "add to the 'metis' deployment" in text
    assert (
        "        supports_reasoning: true\n        supports_adaptive_thinking: true\n"
        in text
    )
    assert "base_model does not change this" in text
    assert f"Proxy error: {ADAPTIVE_THINKING_REJECTION}" in text


def _search_provider(alias: str, **model_args: Any) -> LiteLLMProxyAPI:
    api = get_model(
        f"litellm-proxy/{alias}",
        base_url="http://localhost:4000/v1",
        api_key="key",
        model_info=False,
        **model_args,
    ).api
    assert isinstance(api, LiteLLMProxyAPI)
    return api


def _resolve_search_tools(
    api: LiteLLMProxyAPI, search: Tool, config: GenerateConfig = GenerateConfig()
) -> None:
    api.resolve_tools(get_tools_info([search]), "auto", config)


@skip_if_no_openai_package
@pytest.mark.parametrize("alias", ["claude-sonnet-5", "gemini-3.1-pro", "gpt-5.5"])
def test_web_search_built_in_only_fails(alias: str) -> None:
    with pytest.raises(PrerequisiteError) as ex:
        _resolve_search_tools(_search_provider(alias), web_search())
    assert "web_search() has no provider" in str(ex.value)
    assert 'web_search("tavily")' in str(ex.value)
    # the Responses API fix is offered only for OpenAI models
    assert ("responses_api=true" in str(ex.value)) == alias.startswith("gpt")


@skip_if_no_openai_package
@pytest.mark.parametrize("external", ["tavily", "exa"])
def test_web_search_external_provider_passes(
    external: Literal["tavily", "exa"],
) -> None:
    _resolve_search_tools(
        _search_provider("claude-sonnet-5"), web_search(["anthropic", external])
    )


@skip_if_no_openai_package
def test_web_search_openai_responses_passes() -> None:
    _resolve_search_tools(_search_provider("gpt-5.5", responses_api=True), web_search())


@skip_if_no_openai_package
def test_web_search_openai_responses_internal_tools_off_fails() -> None:
    with pytest.raises(PrerequisiteError) as ex:
        _resolve_search_tools(
            _search_provider("gpt-5.5", responses_api=True),
            web_search(),
            GenerateConfig(internal_tools=False),
        )
    # already on the Responses API, so that fix is not offered
    assert "responses_api=true" not in str(ex.value)


@skip_if_no_openai_package
def test_web_search_responses_non_openai_fails() -> None:
    with pytest.raises(PrerequisiteError):
        _resolve_search_tools(
            _search_provider("claude-sonnet-5", responses_api=True),
            web_search(["anthropic"]),
        )


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "env,key",
    [
        ({"LITELLM_PROXY_API_KEY": "proxy", "LITELLM_API_KEY": "short"}, "proxy"),
        ({"LITELLM_API_KEY": "short"}, "short"),
    ],
)
def test_env_var_fallbacks(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], key: str
) -> None:
    for var in (
        "LITELLM_PROXY_BASE_URL",
        "LITELLM_PROXY_API_BASE",
        "LITELLM_PROXY_API_KEY",
        "LITELLM_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LITELLM_BASE_URL", "http://proxy.example:4000")
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    api = get_model("litellm-proxy/claude", model_info=False, memoize=False).api
    assert api.base_url == "http://proxy.example:4000"
    assert api.api_key == key


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "upstream,vendor",
    [
        ("anthropic/claude-metis-v1", "anthropic"),
        ("bedrock/converse/us.anthropic.claude-metis-v1:0", "anthropic"),
        ("openai/gpt-7-preview", "openai"),
        ("gemini/gemini-4-pro", "google"),
        ("xai/mimas", "grok"),
        ("meta/nebula", "meta"),
    ],
)
def test_gate_suggests_frontier_base_model(
    model_info_stub: ModelInfoStub, upstream: str, vendor: Vendor
) -> None:
    base_model = frontier_base_model(vendor)
    _serve(model_info_stub, [_row("next", upstream)])
    with pytest.raises(PrerequisiteError) as ex:
        _stub_model(model_info_stub, "next")
    assert f"        base_model: {base_model}\n" in str(ex.value.message)


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "upstream,adaptive",
    [
        ("anthropic/claude-metis-v1", True),
        ("bedrock/converse/us.anthropic.claude-metis-v1:0", True),
        ("openai/gpt-7-preview", False),
    ],
)
def test_gate_suggests_adaptive_thinking_for_claude(
    model_info_stub: ModelInfoStub, upstream: str, adaptive: bool
) -> None:
    _serve(model_info_stub, [_row("next", upstream)])
    with pytest.raises(PrerequisiteError) as ex:
        _stub_model(model_info_stub, "next")
    message = str(ex.value.message)
    assert (
        "        supports_reasoning: true\n"
        "        supports_adaptive_thinking: true\n" in message
    ) == adaptive
    assert ("base_model does not change this" in message) == adaptive


@skip_if_no_openai_package
def test_gate_suggests_limits_for_other_vendors(
    model_info_stub: ModelInfoStub,
) -> None:
    _serve(model_info_stub, [_row("next", "hosted_vllm/llama-5")])
    with pytest.raises(PrerequisiteError) as ex:
        _stub_model(model_info_stub, "next")
    message = str(ex.value.message)
    assert "max_input_tokens: <context window>" in message
    assert "max_output_tokens: <output limit>" in message


# The upstream's usage for a call that writes the prompt cache with a 1 hour TTL
CACHE_USAGE = {
    "input_tokens": 10,
    "output_tokens": 5,
    "cache_read_input_tokens": 3000,
    "cache_creation_input_tokens": 2000,
    "cache_creation": {
        "ephemeral_5m_input_tokens": 0,
        "ephemeral_1h_input_tokens": 2000,
    },
}


def _cache_usage_route(request: StubRequest) -> dict[str, Any] | SSE | None:
    response = route(request)
    if request.path.split("?")[0].endswith("/v1/messages"):
        if isinstance(response, SSE):
            response.events[0][1]["message"]["usage"] = CACHE_USAGE
        elif isinstance(response, dict):
            response["usage"] = CACHE_USAGE
    return response


CLAUDE_DEPLOYMENTS = {
    # names neither LiteLLM nor Inspect know
    "claude-metis": "anthropic/claude-metis-v1",
    "bedrock-metis": "bedrock/converse/us.anthropic.claude-metis-v1:0",
}
CLAUDE_MODEL_INFO = {
    # without it LiteLLM rejects tool_choice for an unknown Bedrock model
    "bedrock-metis": {"base_model": "anthropic/claude-opus-5-5"},
}


@pytest.fixture(scope="module")
def claude_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiteLLMProxy]:
    with fake_upstream(_cache_usage_route) as upstream:
        credentials = {
            "anthropic": {"api_key": "fake"},
            "bedrock": {
                "aws_access_key_id": "fake",
                "aws_secret_access_key": "fake",
                "aws_region_name": "us-east-1",
            },
        }
        config = {
            "model_list": [
                {
                    "model_name": alias,
                    "litellm_params": {
                        "model": model,
                        "api_base": upstream.docker_url,
                    }
                    | credentials[model.split("/")[0]],
                    "model_info": CLAUDE_MODEL_INFO.get(alias, {}),
                }
                for alias, model in CLAUDE_DEPLOYMENTS.items()
            ],
            "router_settings": {"num_retries": 0},
        }
        with run_litellm_proxy(
            tmp_path_factory.mktemp("litellm-claude"), config, capture=True
        ) as proxy:
            yield proxy


def _lookup_tool() -> ToolInfo:
    return ToolInfo(
        name="lookup",
        description="Look up a code.",
        parameters=ToolParams(
            properties={
                "code": ToolParam(type="string", pattern="^[A-Z]{3}$", minLength=3)
            },
            required=["code"],
        ),
    )


def _tool_conversation() -> list[ChatMessage]:
    return [
        ChatMessageSystem(content="Be helpful."),
        ChatMessageUser(content="Look up ABC."),
        ChatMessageAssistant(
            content="",
            tool_calls=[
                ToolCall(id="toolu_1", function="lookup", arguments={"code": "ABC"})
            ],
        ),
        ChatMessageTool(content="ABC is 1.", tool_call_id="toolu_1", function="lookup"),
    ]


class ClaudeCall(NamedTuple):
    api: LiteLLMProxyAPI
    output: ModelOutput
    request: dict[str, Any]
    """The request the provider sent to the proxy."""

    upstream: dict[str, Any]
    """The request the proxy sent upstream."""


async def _generate_claude(
    proxy: LiteLLMProxy, alias: str, config: GenerateConfig, **model_args: Any
) -> ClaudeCall:
    get_model_args: dict[str, Any] = {"model_info": False} | model_args
    api = _proxy_api(
        get_model(
            f"litellm-proxy/{alias}",
            base_url=proxy.base_url,
            api_key=proxy.api_key,
            max_retries=0,
            memoize=False,
            **get_model_args,
        )
    )
    call_id = str(uuid.uuid4())
    config = config.merge(GenerateConfig(extra_headers={CALL_ID_HEADER: call_id}))
    if config.max_tokens is None:
        config.max_tokens = api.max_tokens_for_config(config)
    result = await api.generate(_tool_conversation(), [_lookup_tool()], "auto", config)
    assert isinstance(result, tuple)
    output, model_call = result
    assert isinstance(output, ModelOutput), output
    assert proxy.capture_dir is not None
    return ClaudeCall(
        api=api,
        output=output,
        request=model_call.request,
        upstream=upstream_exchange(proxy.capture_dir, call_id).request,
    )


def _anthropic_breakpoints(request: dict[str, Any]) -> list[str]:
    """Where an Anthropic Messages request has cache breakpoints."""
    system = request["system"]
    blocks = system if isinstance(system, list) else []
    marked = [f"system[{i}]" for i, b in enumerate(blocks) if _cached(b)]
    marked += [f"tools[{i}]" for i, t in enumerate(request["tools"]) if _cached(t)]
    for i, message in enumerate(request["messages"]):
        content = message["content"]
        for block in content if isinstance(content, list) else []:
            nested = block.get("content") if block["type"] == "tool_result" else None
            nested = nested if isinstance(nested, list) else []
            if _cached(block) or any(_cached(b) for b in nested):
                marked.append(f"messages[{i}].{block['type']}")
    return marked


def _bedrock_breakpoints(request: dict[str, Any]) -> list[str]:
    """Where a Bedrock Converse request has cache points."""
    marked = [
        f"system[{i - 1}]"
        for i, block in enumerate(request["system"])
        if "cachePoint" in block
    ]
    for i, message in enumerate(request["messages"]):
        for j, block in enumerate(message["content"]):
            if "cachePoint" in block:
                marked.append(f"messages[{i}].{next(iter(message['content'][j - 1]))}")
    return marked


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_litellm_proxy_claude_request(claude_proxy: LiteLLMProxy) -> None:
    call = await _generate_claude(
        claude_proxy, "claude-metis", GenerateConfig(reasoning_effort="high")
    )
    assert call.request["stream"] is True
    request = call.upstream
    assert request["max_tokens"] == 48000
    schema = request["tools"][0]["input_schema"]
    assert schema["properties"]["code"]["pattern"] == "^[A-Z]{3}$"
    assert schema["properties"]["code"]["minLength"] == 3
    assert _anthropic_breakpoints(request) == [
        "system[0]",
        "tools[0]",
        "messages[0].text",
        "messages[2].tool_result",
    ]
    # no placeholder for the tool call turn's missing text
    assert request["messages"][1]["content"] == [
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "lookup",
            "input": {"code": "ABC"},
        }
    ]
    usage = call.output.usage
    assert usage is not None
    assert usage.input_tokens_cache_write == 2000
    assert usage.input_tokens_cache_read == 3000
    assert call.api.cache_write_ttl() == "1h"


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_litellm_proxy_claude_request_bedrock(
    claude_proxy: LiteLLMProxy,
) -> None:
    call = await _generate_claude(
        claude_proxy, "bedrock-metis", GenerateConfig(), stream=False, model_info=True
    )
    request = call.upstream
    assert request["inferenceConfig"]["maxTokens"] == 32000
    schema = request["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]
    assert schema["properties"]["code"]["pattern"] == "^[A-Z]{3}$"
    assert _bedrock_breakpoints(request) == [
        "system[0]",
        "messages[0].text",
        "messages[2].toolResult",
    ]


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
async def test_litellm_proxy_claude_cache_prompt_false(
    claude_proxy: LiteLLMProxy,
) -> None:
    call = await _generate_claude(
        claude_proxy, "claude-metis", GenerateConfig(cache_prompt=False)
    )
    assert _anthropic_breakpoints(call.upstream) == []


# ---------------------------------------------------------------------------
# Router fallbacks: error handling and pricing
# ---------------------------------------------------------------------------

# what the fake upstream reports as the model for each upstream id (None fails)
FALLBACK_SERVED = {
    "fallback-primary": None,
    "fallback-backup": "gpt-4o-mini-2024-07-18",
    "fallback-same": "gpt-4o-2024-08-06",
    "fallback-pool-primary": None,
    "fallback-pool-expensive": "gpt-5-2025-08-07",
    "fallback-pool-cheap": "gpt-4o-mini-2024-07-18",
}


def _fallback_route(request: StubRequest) -> Any:
    path = request.path.split("?")[0]
    body = request.body
    if body["model"] == "refusing":
        error = _openai_error(
            "Invalid prompt: your prompt was flagged as potentially violating our usage policy.",
            "invalid_request_error",
            "invalid_prompt",
        )
        if body.get("stream"):
            if path.endswith("/responses"):
                return SSE([("error", error["error"] | {"type": "error"})])
            return SSE([(None, error), (None, "[DONE]")])
        return Reply(400, error)
    if body["model"] == "short-context":
        return Reply(
            400,
            _openai_error(
                "Requested input length 90000 exceeds maximum 32768",
                "invalid_request_error",
                "invalid_request_error",
            ),
        )
    if body["model"] == "invalid-tools":
        return Reply(
            400,
            _openai_error(
                "Invalid tools parameter",
                "invalid_request_error",
                None,
            ),
        )
    served = FALLBACK_SERVED[body["model"]]
    if served is None:
        return Reply(500, {"error": {"message": "unavailable", "type": "server_error"}})
    if path.endswith("/chat/completions"):
        chat = reasoning_content_chat_response(body) | {"model": served}
        return reasoning_content_chat_sse(chat) if body.get("stream") else chat
    if path.endswith("/responses"):
        response = openai_responses_response(body) | {"model": served}
        return openai_responses_sse(response) if body.get("stream") else response
    return None


class FallbackProxy(NamedTuple):
    proxy: LiteLLMProxy
    upstream: FakeUpstream


@pytest.fixture(scope="module")
def fallback_proxy(tmp_path_factory: pytest.TempPathFactory) -> Iterator[FallbackProxy]:
    with fake_upstream(_fallback_route) as upstream:

        def deployment(
            name: str, model: str, base_model: str, **model_info: Any
        ) -> dict[str, Any]:
            return {
                "model_name": name,
                "litellm_params": {
                    "model": f"openai/{model}",
                    "api_base": f"{upstream.docker_url}/v1",
                    "api_key": "fake",
                },
                "model_info": {"base_model": base_model} | model_info,
            }

        config = {
            "model_list": [
                deployment("refusing", "refusing", "openai/gpt-4o"),
                deployment("refusing-fallback", "refusing", "openai/gpt-4o-mini"),
                deployment("short-context", "short-context", "openai/gpt-4o-mini"),
                deployment("overflowing", "short-context", "openai/gpt-4o"),
                deployment("invalid-tools", "invalid-tools", "openai/gpt-4o"),
                deployment("invalid-tools-refusal", "invalid-tools", "openai/gpt-4o"),
                deployment("primary", "fallback-primary", "openai/gpt-4o"),
                deployment("backup", "fallback-backup", "openai/gpt-4o-mini"),
                deployment("same", "fallback-same", "openai/gpt-4o"),
                deployment("pool-primary", "fallback-pool-primary", "openai/gpt-4o"),
                # a fallback pool: an expensive deployment priced only by the
                # proxy, and a cheap one with a native price
                deployment(
                    "pool",
                    "fallback-pool-expensive",
                    "openai/gpt-5",
                    **_proxy_price(2000.0),
                ),
                deployment("pool", "fallback-pool-cheap", "openai/gpt-4o-mini"),
            ],
            "router_settings": {
                "num_retries": 0,
                "fallbacks": [
                    {"primary": ["backup"]},
                    {"pool-primary": ["pool"]},
                    {"refusing": ["short-context"]},
                    {"overflowing": ["refusing-fallback"]},
                    {"invalid-tools": ["short-context"]},
                    {"invalid-tools-refusal": ["refusing-fallback"]},
                ],
            },
        }
        with run_litellm_proxy(
            tmp_path_factory.mktemp("litellm-fallback"), config
        ) as proxy:
            yield FallbackProxy(proxy, upstream)


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize("fail_on_refusal", [False, True])
async def test_litellm_proxy_refusal_before_fallback_overflow(
    fallback_proxy: FallbackProxy,
    stream: bool,
    responses_api: bool,
    fail_on_refusal: bool,
) -> None:
    proxy, upstream = fallback_proxy
    model = get_model(
        "litellm-proxy/refusing",
        base_url=proxy.base_url,
        api_key=proxy.api_key,
        responses_api=responses_api,
        stream=stream,
        config=GenerateConfig(max_retries=0),
        model_info=False,
    )
    start = len(upstream.requests)
    config = GenerateConfig(fail_on_refusal=fail_on_refusal)
    if fail_on_refusal:
        with pytest.raises(ModelRefusalError) as refusal:
            await model.generate("Hello", config=config)
        output = refusal.value.output
    else:
        output = await model.generate("Hello", config=config)
    assert [r.body["model"] for r in upstream.requests[start:]] == [
        "refusing",
        "short-context",
    ]
    assert output.stop_reason == "content_filter"
    assert output.error is None
    assert output.completion == (
        "Invalid prompt: your prompt was flagged as potentially violating our usage policy."
    )


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("responses_api", [False, True])
async def test_litellm_proxy_primary_overflow_before_fallback_refusal(
    fallback_proxy: FallbackProxy,
    stream: bool,
    responses_api: bool,
) -> None:
    proxy, upstream = fallback_proxy
    model = get_model(
        "litellm-proxy/overflowing",
        base_url=proxy.base_url,
        api_key=proxy.api_key,
        responses_api=responses_api,
        stream=stream,
        config=GenerateConfig(max_retries=0),
        model_info=False,
    )
    start = len(upstream.requests)
    output = await model.generate("Hello", config=GenerateConfig(fail_on_refusal=True))
    assert [r.body["model"] for r in upstream.requests[start:]] == [
        "short-context",
        "refusing",
    ]
    assert output.stop_reason == "model_length"
    assert (
        output.error
        == output.completion
        == "Requested input length 90000 exceeds maximum 32768"
    )


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize(
    "alias,fallback_model",
    [
        ("invalid-tools", "short-context"),
        ("invalid-tools-refusal", "refusing"),
    ],
)
async def test_litellm_proxy_unrelated_primary_error_ignores_fallback(
    fallback_proxy: FallbackProxy,
    stream: bool,
    responses_api: bool,
    alias: str,
    fallback_model: str,
) -> None:
    proxy, upstream = fallback_proxy
    model = get_model(
        f"litellm-proxy/{alias}",
        base_url=proxy.base_url,
        api_key=proxy.api_key,
        responses_api=responses_api,
        stream=stream,
        config=GenerateConfig(max_retries=0),
        model_info=False,
    )
    start = len(upstream.requests)
    with pytest.raises((ModelGenerateError, OpenAIResponseError)) as raised:
        await model.generate("Hello", config=GenerateConfig(fail_on_refusal=True))
    assert not isinstance(raised.value, ModelRefusalError)
    assert [r.body["model"] for r in upstream.requests[start:]] == [
        "invalid-tools",
        fallback_model,
    ]
    assert "Invalid tools parameter" in str(raised.value)


def _cost(rate: float) -> ModelCost:
    return ModelCost(
        input=rate, output=rate, input_cache_write=rate, input_cache_read=rate
    )


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize(
    "alias,rate",
    [
        # falls back to `backup`: the fallback's base model rate
        ("primary", 100.0),
        # served by its own deployment: the alias's rate, not the snapshot's
        ("same", 1000.0),
    ],
)
async def test_litellm_proxy_priced_by_serving_deployment(
    fallback_proxy: FallbackProxy,
    alias: str,
    rate: float,
    responses_api: bool,
    stream: bool,
) -> None:
    set_model_cost("openai/gpt-4o", _cost(1000.0))
    set_model_cost("openai/gpt-4o-mini", _cost(100.0))
    # the snapshot `same` reports when streaming Responses
    set_model_cost("openai/gpt-4o-2024-08-06", _cost(50.0))
    model = get_model(
        f"litellm-proxy/{alias}",
        base_url=fallback_proxy.proxy.base_url,
        api_key=fallback_proxy.proxy.api_key,
        config=GenerateConfig(max_retries=0),
        responses_api=responses_api,
        stream=stream,
        memoize=False,
    )
    output = await model.generate("Hello")
    # reported as an alias or an upstream id, depending on API and streaming
    print(f"reported model: {output.model}")
    if alias == "primary":
        assert output.model != alias
    assert output.usage is not None
    assert output.usage.total_cost == pytest.approx(
        output.usage.total_tokens * rate / 1_000_000
    )


@skip_if_no_openai_package
@skip_if_no_litellm_proxy
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("responses_api", [False, True])
async def test_litellm_proxy_fallback_pool_priced_as_alias(
    fallback_proxy: FallbackProxy, responses_api: bool, stream: bool
) -> None:
    set_model_cost("openai/gpt-4o", _cost(1000.0))
    set_model_cost("openai/gpt-4o-mini", _cost(100.0))
    model = get_model(
        "litellm-proxy/pool-primary",
        base_url=fallback_proxy.proxy.base_url,
        api_key=fallback_proxy.proxy.api_key,
        config=GenerateConfig(max_retries=0),
        responses_api=responses_api,
        stream=stream,
        memoize=False,
    )
    output = await model.generate("Hello")
    print(f"reported model: {output.model}")
    # the pool's alias (streamed Chat Completions) does not say which
    # deployment served, so it is priced as the alias ($2000/M, its first
    # deployment's proxy price), never as the other deployment's native price
    rate = {
        "pool": 2000.0,
        "gpt-5-2025-08-07": 2000.0,
        "gpt-4o-mini-2024-07-18": 100.0,
    }[output.model]
    assert output.usage is not None
    assert output.usage.total_cost == pytest.approx(
        output.usage.total_tokens * rate / 1_000_000
    )


def _proxy_price(rate: float) -> dict[str, Any]:
    """Proxy `model_info` pricing every token at `rate` dollars per million."""
    return {
        "input_cost_per_token": rate / 1_000_000,
        "output_cost_per_token": rate / 1_000_000,
        "max_input_tokens": 100000,
    }


SERVED_ROWS = [
    # private upstreams the model database does not know, priced by the proxy
    _row("primary", "openai/review-primary", **_proxy_price(1000.0)),
    _row("backup", "openai/review-backup", **_proxy_price(100.0)),
    # aliases whose deployments serve different models, in both orders
    _row("mixed", "openai/gpt-4o"),
    _row("mixed", "openai/gpt-4o-mini"),
    _row("mixed-reversed", "openai/gpt-4o-mini"),
    _row("mixed-reversed", "openai/gpt-4o"),
    # one deployment, identified by its base model
    _row("same", "openai/review-same", base_model="openai/gpt-4o"),
]


@pytest.fixture
def served_stub(model_info_stub: ModelInfoStub) -> ModelInfoStub:
    _serve(model_info_stub, SERVED_ROWS)
    set_model_cost("openai/gpt-4o", _cost(1000.0))
    set_model_cost("openai/gpt-4o-mini", _cost(100.0))
    return model_info_stub


def _served_cost(stub: ModelInfoStub, alias: str, reported: str) -> float | None:
    from inspect_ai.model import ModelUsage
    from inspect_ai.model._model import model_usage_cost

    model = get_model(
        f"litellm-proxy/{alias}", base_url=stub.url, api_key="sk-stub", memoize=False
    )
    usage = ModelUsage(input_tokens=10, output_tokens=10, total_tokens=20)
    return model_usage_cost(model, usage, ModelOutput(model=reported, usage=usage))


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "reported", ["backup", "review-backup", "openai/review-backup"]
)
def test_fallback_priced_from_proxy_metadata(
    served_stub: ModelInfoStub, reported: str
) -> None:
    # 20 tokens at the fallback's $100/M, not the called alias's $1000/M
    assert _served_cost(served_stub, "primary", reported) == pytest.approx(0.002)
    # the same once a model for the fallback alias exists
    get_model("litellm-proxy/backup", base_url=served_stub.url, api_key="sk-stub")
    assert _served_cost(served_stub, "primary", reported) == pytest.approx(0.002)


@skip_if_no_openai_package
def test_fallback_alias_price_registered_by_user_wins(
    served_stub: ModelInfoStub,
) -> None:
    set_model_info("litellm-proxy/backup", ModelInfo(cost=_cost(10.0)))
    assert _served_cost(served_stub, "primary", "backup") == pytest.approx(0.0002)


@skip_if_no_openai_package
@pytest.mark.parametrize("alias", ["mixed", "mixed-reversed"])
@pytest.mark.parametrize(
    "reported,cost",
    [
        ("openai/gpt-4o-mini", 0.002),
        ("gpt-4o-mini", 0.002),
        ("gpt-4o-mini-2024-07-18", 0.002),
        ("openai/gpt-4o", 0.02),
        ("gpt-4o-2024-08-06", 0.02),
    ],
)
def test_deployment_named_by_response_is_priced(
    served_stub: ModelInfoStub, alias: str, reported: str, cost: float
) -> None:
    # the called alias
    assert _served_cost(served_stub, alias, reported) == pytest.approx(cost)
    # a fallback alias (the response names one of its deployments)
    if alias == "mixed":
        assert _served_cost(served_stub, "primary", reported) == pytest.approx(cost)


@skip_if_no_openai_package
def test_called_deployment_keeps_alias_price(served_stub: ModelInfoStub) -> None:
    # the alias's own deployment, named by its raw id or a snapshot
    for reported in ["same", "review-same", "openai/review-same", "gpt-4o-2024-08-06"]:
        assert _served_cost(served_stub, "same", reported) == pytest.approx(0.02)
    # an explicit price for the alias wins over its deployment's model
    set_model_info("litellm-proxy/same", ModelInfo(cost=_cost(10.0)))
    assert _served_cost(served_stub, "same", "gpt-4o-2024-08-06") == pytest.approx(
        0.0002
    )


@skip_if_no_openai_package
def test_unlisted_upstream_priced_by_database_name(
    served_stub: ModelInfoStub,
) -> None:
    from inspect_ai.model import ModelUsage, ServedModelUsage

    usage = ModelUsage(input_tokens=10, output_tokens=10, total_tokens=20)
    provider = _stub_provider(served_stub, "primary")
    assert provider.served_model_usage(
        ModelOutput(model="claude-opus-4-8", usage=usage)
    ) == [ServedModelUsage("anthropic/claude-opus-4-8", usage)]


UNPRICED_ROWS = [
    _row("primary", "openai/review-primary", **_proxy_price(1000.0)),
    # a priced first deployment and an unpriced second one
    _row("review-mixed", "openai/gpt-5", **_proxy_price(2000.0)),
    _row("review-mixed", "openai/gpt-4o-mini"),
    # a private upstream with no proxy price
    _row("private", "openai/review-private", max_input_tokens=100000),
]


@pytest.fixture
def unpriced_stub(
    model_info_stub: ModelInfoStub, monkeypatch: pytest.MonkeyPatch
) -> tuple[ModelInfoStub, list[str]]:
    from inspect_ai.model import _model as model_module

    _serve(model_info_stub, UNPRICED_ROWS)
    warnings: list[str] = []
    monkeypatch.setattr(inspect_logger, "_warned", [])
    monkeypatch.setattr(model_module.logger, "warning", warnings.append)
    return model_info_stub, warnings


@skip_if_no_openai_package
def test_unpriced_deployment_priced_at_called_rate_with_warning(
    unpriced_stub: tuple[ModelInfoStub, list[str]],
) -> None:
    stub, warnings = unpriced_stub
    # a fallback to the unpriced deployment: the called alias's $1000/M
    assert _served_cost(stub, "primary", "gpt-4o-mini-2024-07-18") == pytest.approx(
        0.02
    )
    # unchanged once a model for the fallback alias exists (its registered
    # info carries the first deployment's $2000/M)
    get_model("litellm-proxy/review-mixed", base_url=stub.url, api_key="sk-stub")
    assert _served_cost(stub, "primary", "gpt-4o-mini-2024-07-18") == pytest.approx(
        0.02
    )
    # the called alias, served by its unpriced deployment: the alias's rate
    assert _served_cost(
        stub, "review-mixed", "gpt-4o-mini-2024-07-18"
    ) == pytest.approx(0.04)
    assert len(warnings) == 2
    assert all("'openai/gpt-4o-mini'" in warning for warning in warnings)


@skip_if_no_openai_package
@pytest.mark.parametrize("alias", ["primary", "review-mixed"])
def test_priced_snapshot_of_unpriced_deployment(
    unpriced_stub: tuple[ModelInfoStub, list[str]], alias: str
) -> None:
    stub, warnings = unpriced_stub
    set_model_cost("openai/gpt-4o-mini-2024-07-18", _cost(100.0))
    assert _served_cost(stub, alias, "gpt-4o-mini-2024-07-18") == pytest.approx(0.002)
    assert warnings == []


@skip_if_no_openai_package
@pytest.mark.parametrize(
    "reported", ["private", "review-private", "openai/review-private"]
)
def test_private_upstream_priced_by_its_registration(
    unpriced_stub: tuple[ModelInfoStub, list[str]], reported: str
) -> None:
    stub, warnings = unpriced_stub
    set_model_info("openai/review-private", ModelInfo(cost=_cost(100.0)))
    assert _served_cost(stub, "primary", reported) == pytest.approx(0.002)
    assert warnings == []


POOL_ROWS = [
    _row("primary", "openai/review-primary", **_proxy_price(1000.0)),
    # an expensive deployment priced only by the proxy, and a cheap one with
    # a native price, in both orders
    _row("pool", "openai/gpt-5", **_proxy_price(2000.0)),
    _row("pool", "openai/gpt-4o-mini"),
    _row("pool-reversed", "openai/gpt-4o-mini"),
    _row("pool-reversed", "openai/gpt-5", **_proxy_price(2000.0)),
]


@pytest.fixture
def pool_stub(model_info_stub: ModelInfoStub) -> ModelInfoStub:
    _serve(model_info_stub, POOL_ROWS)
    set_model_cost("openai/gpt-4o-mini", _cost(100.0))
    return model_info_stub


@skip_if_no_openai_package
def test_fallback_pool_reported_by_alias_priced_as_alias(
    pool_stub: ModelInfoStub,
) -> None:
    # the alias does not say which deployment served: never the cheap
    # deployment's native price
    assert _served_cost(pool_stub, "primary", "pool") == pytest.approx(0.04)
    # identified deployments are priced on their own
    assert _served_cost(pool_stub, "primary", "gpt-5-2025-08-07") == pytest.approx(0.04)
    assert _served_cost(
        pool_stub, "primary", "gpt-4o-mini-2024-07-18"
    ) == pytest.approx(0.002)


@skip_if_no_openai_package
@pytest.mark.parametrize("pool", ["pool", "pool-reversed"])
def test_fallback_pool_priced_as_alias_is_when_called(
    pool_stub: ModelInfoStub, pool: str
) -> None:
    called = _served_cost(pool_stub, pool, pool)
    assert called is not None
    assert _served_cost(pool_stub, "primary", pool) == pytest.approx(called)


# --- the test helper's own containers ----------------------------------------

TESTS_DIR = Path(__file__).parents[2]

# Starts a database and a proxy without waiting for a machine slot, prints its
# owner label and its reaper's pid, then waits to be killed.
_OWNER_SCRIPT = """\
import sys
from pathlib import Path

from test_helpers.litellm_proxy import proxy

with proxy._postgres() as database:
    proxy._start_proxy(Path(sys.argv[1]), None, (), database)
    print(proxy.owner_label(), proxy._reapers[0].pid, flush=True)
    sys.stdin.read()
"""

# Says when it holds the slot, then holds it until stdin closes.
_SLOT_SCRIPT = """\
import sys
from pathlib import Path

from test_helpers.litellm_proxy.proxy import machine_slot

with machine_slot(Path(sys.argv[1]), 1):
    print("held", flush=True)
    sys.stdin.read()
"""

# Says which proxy it uses, then uses it until stdin closes.
_SHARED_PROXY_SCRIPT = """\
import sys
from pathlib import Path

from test_helpers.litellm_proxy.proxy import shared_litellm_proxy

with shared_litellm_proxy(Path(sys.argv[1]), {"model_list": []}) as proxy:
    print(proxy.base_url, flush=True)
    sys.stdin.read()
"""


def _helper_process(script: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", script, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=TESTS_DIR,
    )


def _owned(kind: list[str], label: str) -> list[str]:
    return subprocess.run(
        ["docker", *kind, "--filter", f"label={label}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()


@pytest.fixture
def held_proxy_slot() -> Iterator[None]:
    """This process's machine slot, for a proxy that a helper process starts."""
    with proxy_slot():
        yield


@skip_if_no_litellm_proxy_database
@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")
@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGKILL"])
def test_killed_test_process_leaves_no_containers(
    signal_name: str, tmp_path: Path, held_proxy_slot: None
) -> None:
    sig = signal.Signals[signal_name]
    label = None
    with _helper_process(_OWNER_SCRIPT, str(tmp_path)) as owner:
        assert owner.stdout is not None
        try:
            assert select.select([owner.stdout], [], [], 120)[0], "nothing started"
            started = owner.stdout.readline().split()
            assert started, "the helper exited before it started its containers"
            label, reaper = started
            assert len(_owned(["ps", "-aq"], label)) == 2
            assert len(_owned(["network", "ls", "-q"], label)) == 1
            if sig == signal.SIGTERM:
                # what terminates a test run reaches every process of the user
                os.kill(int(reaper), sig)
            owner.send_signal(sig)
            owner.wait()
            deadline = time.monotonic() + 30
            while _owned(["ps", "-aq"], label) or _owned(
                ["network", "ls", "-q"], label
            ):
                assert time.monotonic() < deadline, "the containers stayed"
                time.sleep(0.5)
        finally:
            owner.kill()
            for kind, remove in (
                (["ps", "-aq"], ["rm", "-f", "-v"]),
                (["network", "ls", "-q"], ["network", "rm"]),
            ):
                if label and (ids := _owned(kind, label)):
                    subprocess.run(["docker", *remove, *ids], capture_output=True)


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")
def test_reaper_ignores_sigterm_from_the_start() -> None:
    with start_reaper(f"{OWNER_LABEL}=none") as reaper:
        try:
            reaper.send_signal(signal.SIGTERM)
            with pytest.raises(subprocess.TimeoutExpired):
                reaper.wait(1)
        finally:
            reaper.kill()


def test_reaper_that_does_not_start_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "test_helpers.litellm_proxy.proxy._REAPER_SOURCE", "raise SystemExit(1)"
    )
    with pytest.raises(RuntimeError, match="reaper did not start"):
        start_reaper(f"{OWNER_LABEL}=none")


@pytest.mark.skipif(sys.platform == "win32", reason="the slot is a POSIX file lock")
def test_machine_slot_is_held_by_one_process_until_it_dies(tmp_path: Path) -> None:
    with _helper_process(_SLOT_SCRIPT, str(tmp_path)) as holder:
        try:
            assert holder.stdout is not None
            assert select.select([holder.stdout], [], [], 30)[0], "no slot when free"
            assert holder.stdout.readline() == "held\n"
            assert take_slot(tmp_path, 1) is None
            holder.kill()
            holder.wait()
            with machine_slot(tmp_path, 1):
                pass
        finally:
            holder.kill()


@skip_if_no_litellm_proxy
@pytest.mark.skipif(sys.platform == "win32", reason="shared through POSIX file locks")
def test_shared_proxy_runs_once_until_its_last_user_is_gone(tmp_path: Path) -> None:
    def base_url(user: subprocess.Popen[str]) -> str:
        assert user.stdout is not None
        assert select.select([user.stdout], [], [], 180)[0], "no proxy"
        return user.stdout.readline().strip()

    with (
        _helper_process(_SHARED_PROXY_SCRIPT, str(tmp_path)) as first,
        _helper_process(_SHARED_PROXY_SCRIPT, str(tmp_path)) as second,
    ):
        try:
            url = base_url(first)
            assert url and base_url(second) == url
            label = shared_label(tmp_path)
            containers = _owned(["ps", "-aq"], label)
            assert len(containers) == 1
            # the process that started the proxy can be either, so both take a turn
            first.kill()
            first.wait()
            with _helper_process(_SHARED_PROXY_SCRIPT, str(tmp_path)) as third:
                try:
                    assert base_url(third) == url
                    assert _owned(["ps", "-aq"], label) == containers
                    second.kill()
                    second.wait()
                    # a reaper that took the proxy with its starter has done so by now
                    time.sleep(2)
                    assert _owned(["ps", "-q"], label) == containers
                finally:
                    third.kill()
            deadline = time.monotonic() + 30
            while _owned(["ps", "-aq"], label):
                assert time.monotonic() < deadline, "the proxy stayed"
                time.sleep(0.5)
        finally:
            first.kill()
            second.kill()
            if ids := _owned(["ps", "-aq"], shared_label(tmp_path)):
                subprocess.run(["docker", "rm", "-f", "-v", *ids], capture_output=True)


def test_shared_label_is_new_for_a_directory_made_again(tmp_path: Path) -> None:
    directory = tmp_path / "shared"
    directory.mkdir()
    label = shared_label(directory)
    assert shared_label(directory) == label
    shutil.rmtree(directory)
    directory.mkdir()
    assert shared_label(directory) != label


@skip_if_no_litellm_proxy
@pytest.mark.skipif(sys.platform == "win32", reason="waits on a POSIX file lock")
def test_reaper_with_a_lock_file_waits_for_it_on_every_pass(tmp_path: Path) -> None:
    import fcntl

    label = f"{OWNER_LABEL}={uuid.uuid4().hex}"

    def network() -> None:
        subprocess.run(
            ["docker", "network", "create", "--label", label, uuid.uuid4().hex],
            capture_output=True,
            check=True,
        )

    def wait_until_removed() -> None:
        deadline = time.monotonic() + 60
        while _owned(["network", "ls", "-q"], label):
            assert time.monotonic() < deadline, "the network stayed"
            time.sleep(0.5)

    users = tmp_path / "users.lock"
    users.touch()
    network()
    with start_reaper(label, users) as reaper:
        try:
            wait_until_removed()
            # what a `docker run` in flight during the first pass leaves, with
            # a process using it
            with open(users) as user:
                fcntl.flock(user, fcntl.LOCK_SH)
                network()
                # the second pass is 5 seconds after the first
                time.sleep(7)
                assert _owned(["network", "ls", "-q"], label)
            wait_until_removed()
        finally:
            reaper.kill()
            if ids := _owned(["network", "ls", "-q"], label):
                subprocess.run(["docker", "network", "rm", *ids], capture_output=True)
