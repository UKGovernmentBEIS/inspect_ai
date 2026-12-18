import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from subprocess import Popen
from threading import Thread
from typing import Any
from unittest.mock import Mock

import anyio
import pytest
from anyio.abc import TaskStatus
from test_helpers.utils import skip_if_github_action, skip_if_no_vllm

from inspect_ai._util._async import tg_collect
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import (
    ChatMessageUser,
    GenerateConfig,
    get_model,
)
from inspect_ai.model._model_config import model_to_model_config
from inspect_ai.model._model_data.model_data import ModelInfo
from inspect_ai.model._model_info import _get_model_info_direct, set_model_info
from inspect_ai.model._providers.vllm import (
    CONTEXT_WINDOW_MAX_ATTEMPTS,
    EXISTING_SERVER_DEFAULT_API_KEY,
    VLLMAPI,
    _server_context_length,
)


@pytest.mark.parametrize(
    "provider,model_args,path",
    [
        pytest.param("vllm", {}, "/v1/chat/completions", id="default-lazy"),
        pytest.param("vllm", {"lazy_init": False}, "/v1/chat/completions", id="eager"),
        pytest.param("vllm-completions", {}, "/v1/completions", id="completions"),
    ],
)
async def test_vllm_generate_against_http_server(
    monkeypatch: pytest.MonkeyPatch,
    isolated_model_registry: None,
    provider: str,
    model_args: dict[str, Any],
    path: str,
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self, payload: dict[str, object]) -> None:
            paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_GET(self) -> None:
            self.reply({"data": [{"id": "my-model", "max_model_len": 4096}]})

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            chat = self.path == "/v1/chat/completions"
            choice = (
                {"message": {"role": "assistant", "content": "ok"}}
                if chat
                else {"text": "ok"}
            )
            self.reply(
                {
                    "id": "stub-completion",
                    "created": 0,
                    "model": "my-model",
                    "object": "chat.completion" if chat else "text_completion",
                    "choices": [{"index": 0, "finish_reason": "stop", **choice}],
                }
            )

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            async with get_model(
                f"{provider}/my-model",
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                config=GenerateConfig(max_retries=0),
                memoize=False,
                **model_args,
            ) as model:
                assert (await model.generate("Hi")).completion == "ok"
        finally:
            server.shutdown()
            thread.join()
    assert paths == ["/v1/models", path]


async def test_vllm_reresolve_preserves_pending_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    api = VLLMAPI("my-model", base_url="http://localhost:8000/v1", lazy_init=False)
    requests = api._client_requests
    await api.aclose()

    rebuild_queued = anyio.Event()

    async def request(*, task_status: TaskStatus[anyio.CancelScope]) -> None:
        with requests.request(), anyio.CancelScope() as scope:
            task_status.started(scope)
            await anyio.Event().wait()

    async def rebuild() -> None:
        rebuild_queued.set()
        async with requests.rebuild():
            assert request_scope.cancel_called

    try:
        async with anyio.create_task_group() as tasks:
            request_scope = await tasks.start(request)
            tasks.start_soon(rebuild)
            await rebuild_queued.wait()
            await api._resolve_server_off_loop()
            assert api._client_requests is requests
            assert requests.rebuilding
            request_scope.cancel()
        assert not requests.rebuilding
    finally:
        await api.aclose()


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_vllm
async def test_vllm_api() -> None:
    model = get_model(
        "vllm/EleutherAI/pythia-70m",
        config=GenerateConfig(
            max_tokens=1,
            seed=42,
            temperature=0.7,
            top_p=0.9,
            top_k=None,
            frequency_penalty=0.0,
            presence_penalty=0.0,
        ),
        device=0,
        # this allows us to run base models with the chat message scaffolding:
        chat_template="{% for message in messages %}{{ message.content }}{% endfor %}",
    )
    message = ChatMessageUser(content="Lorem ipsum dolor")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


def test_server_context_length_matches_model_id() -> None:
    data = {
        "data": [
            {"id": "other/model", "max_model_len": 4096},
            {"id": "my/model", "max_model_len": 8192},
        ]
    }
    assert _server_context_length(data, "my/model") == 8192


def test_server_context_length_falls_back_to_sole_entry() -> None:
    data = {"data": [{"id": "served/model", "max_model_len": 8192}]}
    assert _server_context_length(data, "unmatched") == 8192


def test_server_context_length_ambiguous_no_match_returns_none() -> None:
    data = {
        "data": [
            {"id": "a/model", "max_model_len": 4096},
            {"id": "b/model", "max_model_len": 8192},
        ]
    }
    assert _server_context_length(data, "unmatched") is None


def test_server_context_length_missing_or_empty() -> None:
    assert (
        _server_context_length({"data": [{"id": "served/model"}]}, "served/model")
        is None
    )
    assert _server_context_length({"data": []}, "x") is None
    assert _server_context_length({}, "x") is None


# vLLM sets max_model_len on base model cards only; a LoRA adapter's card
# carries `parent` instead. That has held since max_model_len was added to
# ModelCard in v0.5.0 (PR #4643, which touched the base card only) through
# current main, where OpenAIServingModels.show_available_models() appends
# lora_cards built without it. Base cards always come first, and the base
# model is always listed (base_model_paths is never empty).
def _lora_models_response() -> dict:
    return {
        "object": "list",
        "data": [
            {
                "id": "meta-llama/Llama-3-8B",
                "object": "model",
                "owned_by": "vllm",
                "root": "meta-llama/Llama-3-8B",
                "parent": None,
                "max_model_len": 8192,
            },
            {
                "id": "my-adapter",
                "object": "model",
                "owned_by": "vllm",
                "root": "/adapters/my-adapter",
                "parent": "meta-llama/Llama-3-8B",
                "max_model_len": None,
            },
        ],
    }


def test_server_context_length_lora_adapter_uses_parent() -> None:
    """An adapter card has no window of its own; its parent's applies."""
    assert (
        _server_context_length(
            _lora_models_response(), "my-adapter", "meta-llama/Llama-3-8B"
        )
        == 8192
    )


def test_server_context_length_lora_adapter_without_parent() -> None:
    """Adapter cards omitted `parent` in vLLM before v0.6.3."""
    data = _lora_models_response()
    del data["data"][1]["parent"]
    assert _server_context_length(data, "my-adapter", "meta-llama/Llama-3-8B") == 8192


def test_server_context_length_lora_adapter_with_served_model_name() -> None:
    """`--served-model-name` renames the base card; `parent` still points at it."""
    data = _lora_models_response()
    data["data"][0]["id"] = "llama3"
    data["data"][1]["parent"] = "llama3"
    assert _server_context_length(data, "my-adapter", "meta-llama/Llama-3-8B") == 8192


def test_server_context_length_unrelated_parent_not_borrowed() -> None:
    """A dangling parent doesn't reach across to an unrelated model's window."""
    data = _lora_models_response()
    data["data"][1]["parent"] = "someone/else"
    assert _server_context_length(data, "my-adapter", "other/base") is None


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self._status = status

    def raise_for_status(self) -> None:
        if self._status >= 400:
            raise RuntimeError(f"HTTP {self._status}")

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """Stands in for ``http_client``, replaying one outcome per GET."""

    def __init__(self, *outcomes: object) -> None:
        self._outcomes = list(outcomes)
        self._last: object = None
        self.calls = 0

    async def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.calls += 1
        outcome = self._outcomes.pop(0) if self._outcomes else self._last
        self._last = outcome
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, _FakeResponse)
        return outcome


def _vllm_api(model_name: str, client: _FakeClient) -> VLLMAPI:
    api = VLLMAPI(model_name=model_name, base_url="http://localhost:8000/v1")
    api.base_url = "http://localhost:8000/v1"
    api.http_client = client
    return api


@pytest.fixture
def isolated_model_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep set_model_info() writes out of the process-wide registry."""
    import inspect_ai.model._model_info as _model_info
    import inspect_ai.model._providers.vllm as _vllm

    monkeypatch.setattr(_model_info, "_custom_models", dict(_model_info._custom_models))
    monkeypatch.setattr(_model_info, "_result_cache", {})
    monkeypatch.setattr(_vllm, "_registered_context_windows", {})


@pytest.mark.anyio
async def test_context_window_unreachable_server_retries(
    isolated_model_registry: None,
) -> None:
    """A server that is briefly unreachable doesn't permanently latch the catalog.

    generate() itself retries through a transient connection failure, so
    latching on the first one would silently revert to the catalog window for
    the rest of the run.
    """
    client = _FakeClient(
        ConnectionError("connection refused"),
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]}),
    )
    api = _vllm_api("my/model", client)

    await api._register_context_window()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert api._context_window_registered is True
    assert client.calls == 2
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 4096


@pytest.mark.anyio
async def test_context_window_unreachable_server_gives_up(
    isolated_model_registry: None,
) -> None:
    """Retries are bounded so an unreachable endpoint isn't re-probed forever."""
    client = _FakeClient(ConnectionError("connection refused"))
    api = _vllm_api("my/model", client)

    for _ in range(CONTEXT_WINDOW_MAX_ATTEMPTS + 2):
        await api._register_context_window()

    assert api._context_window_registered is True
    assert client.calls == CONTEXT_WINDOW_MAX_ATTEMPTS


@pytest.mark.anyio
async def test_context_window_error_response_latches(
    isolated_model_registry: None,
) -> None:
    """An HTTP response settles the question, whatever its status."""
    client = _FakeClient(_FakeResponse({}, status=404))
    api = _vllm_api("my/model", client)

    await api._register_context_window()
    await api._register_context_window()

    assert api._context_window_registered is True
    assert client.calls == 1


@pytest.mark.anyio
async def test_context_window_lookup_does_not_resolve_provider(
    isolated_model_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Looking up the catalog entry must not instantiate another provider.

    A model whose org prefix collides with an Inspect provider name and which
    misses the catalog (``openai/...``, ``google/...``) would otherwise import
    and construct that provider mid-generate(), just for metadata.
    """
    import inspect_ai.model._model as _model

    # recorded rather than raised: _resolve_model_info swallows any exception
    # from the resolution it attempts, so raising here would go unnoticed
    resolved: list[object] = []

    def spy(model: object, *args: object, **kwargs: object) -> object:
        resolved.append(model)
        raise ValueError("provider unavailable")

    monkeypatch.setattr(_model, "get_model", spy)

    name = "openai/gpt-oss-safeguard-20b"
    assert _get_model_info_direct(name) is None  # catalog miss

    client = _FakeClient(_FakeResponse({"data": [{"id": name, "max_model_len": 4096}]}))
    await _vllm_api(name, client)._register_context_window()

    assert resolved == []
    registered = _get_model_info_direct(name)
    assert registered is not None and registered.context_length == 4096


@pytest.mark.anyio
async def test_context_window_overrides_explicit_input_tokens(
    isolated_model_registry: None,
) -> None:
    """The served window replaces a catalog entry's explicit input_tokens.

    ``ModelInfo.input_tokens`` prefers the private override read from the
    catalog YAML over ``context_length``, and that is the value compaction
    consumes, so registering the served window has to clear it. max_model_len
    bounds input and output together, so it caps input capacity too.
    """
    catalog = _get_model_info_direct("openai/gpt-5.1")
    assert catalog is not None
    assert catalog.input_tokens != catalog.context_length  # the trap

    client = _FakeClient(
        _FakeResponse({"data": [{"id": "openai/gpt-5.1", "max_model_len": 8192}]})
    )
    api = _vllm_api("openai/gpt-5.1", client)

    await api._register_context_window()

    registered = _get_model_info_direct("openai/gpt-5.1")
    assert registered is not None
    assert registered.context_length == 8192
    assert registered.input_tokens == 8192


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_vllm
async def test_vllm_disable_chat_template() -> None:
    model = get_model(
        "vllm/EleutherAI/pythia-70m",
        config=GenerateConfig(
            max_tokens=1,
            seed=42,
            temperature=0.7,
        ),
        device=0,
        use_chat_template=False,
    )
    message = ChatMessageUser(content="Lorem ipsum dolor")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


@pytest.mark.anyio
async def test_context_window_keeps_explicit_set_model_info(
    isolated_model_registry: None,
) -> None:
    """An explicit set_model_info() wins over the served window.

    Registering it is the caller stating the window they want, sometimes
    deliberately below what the server reports.
    """
    set_model_info("my/model", ModelInfo(context_length=2048))

    client = _FakeClient(
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]})
    )
    api = _vllm_api("my/model", client)

    await api._register_context_window()

    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 2048


@pytest.mark.anyio
async def test_close_reregisters_context_window(
    isolated_model_registry: None,
) -> None:
    """A restarted server may serve a different max_model_len."""
    client = _FakeClient(
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]}),
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 8192}]}),
    )
    api = _vllm_api("my/model", client)

    await api._register_context_window()
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 4096

    api.close()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert client.calls == 2
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 8192


def test_eager_init_sends_nothing_to_a_redacted_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a base URL read back from an eval log: the model refuses requests, so
    # the provider must not send its own before that
    resolved: list[str | None] = []
    monkeypatch.setattr(
        VLLMAPI, "_resolve_server", lambda self: resolved.append(self._init_base_url)
    )
    for base_url in (
        "http://<redacted>@localhost:8000/v1",
        "http://localhost:8000/v1?api-key=<redacted>",
        "http://localhost:8000/v1",
    ):
        VLLMAPI(model_name="org/model", base_url=base_url, lazy_init=False)
    assert resolved == ["http://localhost:8000/v1"]


@pytest.mark.parametrize("lazy_init", [True, False])
def test_redacted_base_url_is_kept_for_the_log(
    monkeypatch: pytest.MonkeyPatch, lazy_init: bool
) -> None:
    # a log of a model created from a redacted base URL records it again, so
    # that a retry of that log is refused too
    monkeypatch.setenv("VLLM_BASE_URL", "http://localhost:9000/v1")
    base_url = "http://localhost:8000/v1?api-key=<redacted>"
    model = get_model(
        "vllm/org/model", base_url=base_url, lazy_init=lazy_init, memoize=False
    )
    assert model_to_model_config(model).base_url == base_url


# -- servers Inspect starts ---------------------------------------------------


class _LaunchRecorder:
    """Stands in for ``start_local_server``, recording each launch."""

    def __init__(self) -> None:
        self.launches: list[dict[str, Any]] = []
        self.fail_next = False

    def __call__(
        self,
        cmd: list[str],
        *,
        host: str,
        port: int | None,
        api_key: str,
        server_args: dict[str, Any],
        env: dict[str, str],
        **_: Any,
    ) -> tuple[str, Any, int]:
        # widen the window in which a second resolve could start another server
        time.sleep(0.01)
        self.launches.append(
            {
                "cmd": list(cmd),
                "host": host,
                "api_key": api_key,
                "server_args": dict(server_args),
                "env": dict(env),
            }
        )
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("Failed to start vLLM server")
        process = Mock(spec=Popen)
        process.poll.return_value = None
        found_port = 31000 + len(self.launches)
        return f"http://127.0.0.1:{found_port}/v1", process, found_port

    def flag(self, launch: int, name: str) -> str:
        cmd = self.launches[launch]["cmd"]
        return cmd[cmd.index(name) + 1]

    def key(self, launch: int) -> str:
        """The key a launch gave the server: in its environment, never its arguments."""
        started = self.launches[launch]
        assert "--api-key" not in started["cmd"]
        assert not {"api_key", "api-key"} & started["server_args"].keys()
        key: str = started["env"]["VLLM_API_KEY"]
        assert key not in started["cmd"]
        return key


@pytest.fixture
def vllm_launcher(monkeypatch: pytest.MonkeyPatch) -> _LaunchRecorder:
    for var in (
        "VLLM_API_KEY",
        "VLLM_BASE_URL",
        "VLLM_DEFAULT_SERVER_ARGS",
        "INSPECT_EVAL_MODEL_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    monkeypatch.setitem(sys.modules, "vllm", Mock())
    launcher = _LaunchRecorder()
    monkeypatch.setattr("inspect_ai.model._providers.vllm.start_local_server", launcher)
    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.terminate_process", lambda p: None
    )
    return launcher


def test_started_server_is_local_with_generated_key(
    vllm_launcher: _LaunchRecorder,
) -> None:
    api = VLLMAPI("org/model", lazy_init=False)

    assert len(vllm_launcher.launches) == 1
    assert vllm_launcher.flag(0, "--host") == "127.0.0.1"
    assert vllm_launcher.launches[0]["host"] == "127.0.0.1"
    key = vllm_launcher.key(0)
    assert key != EXISTING_SERVER_DEFAULT_API_KEY and len(key) >= 32
    assert vllm_launcher.launches[0]["api_key"] == key
    assert api.api_key == key
    assert api.client.api_key == key
    assert key not in api.connection_key()


def test_started_server_key_differs_per_server(
    vllm_launcher: _LaunchRecorder,
) -> None:
    VLLMAPI("org/model-a", lazy_init=False)
    VLLMAPI("org/model-b", lazy_init=False)

    assert vllm_launcher.key(0) != vllm_launcher.key(1)


async def test_instances_sharing_a_server_share_its_key(
    vllm_launcher: _LaunchRecorder,
) -> None:
    api1 = VLLMAPI("org/model")
    api2 = VLLMAPI("org/model")

    await tg_collect([api1._resolve_server_off_loop, api2._resolve_server_off_loop])

    assert len(vllm_launcher.launches) == 1
    key = vllm_launcher.key(0)
    assert api1.client.api_key == key
    assert api2.client.api_key == key

    # an instance created once the server is running adopts its key
    api3 = VLLMAPI("org/model")
    await api3._resolve_server_off_loop()
    assert len(vllm_launcher.launches) == 1
    assert api3.client.api_key == key


async def test_restart_after_close_generates_a_new_key(
    vllm_launcher: _LaunchRecorder,
) -> None:
    api1 = VLLMAPI("org/model")
    api2 = VLLMAPI("org/model")
    await api1._resolve_server_off_loop()
    await api2._resolve_server_off_loop()
    first_key = vllm_launcher.key(0)

    api1.close()
    await api2._resolve_server_off_loop()
    await api1._resolve_server_off_loop()

    assert len(vllm_launcher.launches) == 2
    second_key = vllm_launcher.key(1)
    assert second_key != first_key
    assert api1.client.api_key == second_key
    assert api2.client.api_key == second_key


async def test_failed_start_leaves_no_key_and_retry_uses_a_new_one(
    vllm_launcher: _LaunchRecorder,
) -> None:
    api = VLLMAPI("org/model")
    vllm_launcher.fail_next = True
    with pytest.raises(RuntimeError):
        await api._resolve_server_off_loop()
    assert api._server.api_key is None
    assert api._server.base_url is None

    await api._resolve_server_off_loop()
    assert len(vllm_launcher.launches) == 2
    key = vllm_launcher.key(1)
    assert key != vllm_launcher.key(0)
    assert api._server.api_key == key
    assert api.client.api_key == key


async def test_refresh_credentials_keeps_the_started_server_key(
    vllm_launcher: _LaunchRecorder,
) -> None:
    api = VLLMAPI("org/model")
    await api._resolve_server_off_loop()
    key = vllm_launcher.key(0)

    await api.refresh_credentials()

    assert api.api_key == key
    assert api.client.api_key == key


@pytest.mark.parametrize(
    "server_args,env_args",
    [
        pytest.param({"host": "0.0.0.0"}, None, id="model-arg"),
        pytest.param({}, '{"host": "0.0.0.0"}', id="env-default-args"),
    ],
)
def test_started_server_honors_explicit_host(
    vllm_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    server_args: dict[str, Any],
    env_args: str | None,
) -> None:
    if env_args is not None:
        monkeypatch.setenv("VLLM_DEFAULT_SERVER_ARGS", env_args)
    VLLMAPI("org/model", lazy_init=False, **server_args)

    assert vllm_launcher.flag(0, "--host") == "0.0.0.0"
    assert vllm_launcher.launches[0]["host"] == "0.0.0.0"


@pytest.mark.parametrize("source", ["model-arg", "env"])
def test_started_server_uses_configured_key(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    if source == "env":
        monkeypatch.setenv("VLLM_API_KEY", "configured-key")
        api = VLLMAPI("org/model", lazy_init=False)
    else:
        api = VLLMAPI("org/model", api_key="configured-key", lazy_init=False)

    assert vllm_launcher.key(0) == "configured-key"
    assert api.client.api_key == "configured-key"


@pytest.mark.parametrize(
    "model_args,env",
    [
        pytest.param({"base_url": "http://gpu1:8000/v1"}, {}, id="base-url"),
        pytest.param({"port": 8000}, {}, id="port"),
        pytest.param({}, {"VLLM_BASE_URL": "http://gpu1:8000/v1"}, id="env"),
    ],
)
async def test_existing_server_key_is_unchanged(
    vllm_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    model_args: dict[str, Any],
    env: dict[str, str],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    api1 = VLLMAPI("org/model", **model_args)
    api2 = VLLMAPI("org/model", **model_args)
    await api1._resolve_server_off_loop()
    await api2._resolve_server_off_loop()

    assert vllm_launcher.launches == []
    assert api1.client.api_key == EXISTING_SERVER_DEFAULT_API_KEY == "inspectai"
    assert api2.client.api_key == EXISTING_SERVER_DEFAULT_API_KEY

    configured = VLLMAPI("org/other", api_key="their-key", **model_args)
    await configured._resolve_server_off_loop()
    assert configured.client.api_key == "their-key"


@pytest.mark.parametrize("spelling", ["api_key", "api-key"])
def test_started_server_takes_a_server_arg_key_once(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    # e.g. default server args that repeat the old fixed key
    monkeypatch.setenv("VLLM_DEFAULT_SERVER_ARGS", json.dumps({spelling: "inspectai"}))
    api = VLLMAPI("org/model", lazy_init=False)

    assert vllm_launcher.key(0) == "inspectai"
    assert api.client.api_key == "inspectai"

    # a configured key comes first, and is still the only one the server gets
    configured = VLLMAPI("org/other", api_key="configured-key", lazy_init=False)
    assert vllm_launcher.key(1) == "configured-key"
    assert configured.client.api_key == "configured-key"


async def test_overlapping_eager_starts_share_one_server(
    vllm_launcher: _LaunchRecorder,
) -> None:
    apis: list[VLLMAPI] = []

    def construct() -> None:
        apis.append(VLLMAPI("org/model", lazy_init=False))

    threads = [Thread(target=construct) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(vllm_launcher.launches) == 1
    key = vllm_launcher.key(0)
    for api in apis:
        await api.refresh_credentials()
        assert api.client.api_key == key
        assert str(api.client.base_url).startswith("http://127.0.0.1:31001/")


@pytest.mark.parametrize(
    "model_args,env",
    [
        pytest.param({"base_url": "http://gpu1:8000/v1"}, {}, id="base-url"),
        pytest.param({"port": 8000}, {}, id="port"),
        pytest.param({}, {"VLLM_BASE_URL": "http://gpu1:8000/v1"}, id="env"),
    ],
)
async def test_existing_server_hook_sees_an_empty_key(
    vllm_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    model_args: dict[str, Any],
    env: dict[str, str],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("VLLM_API_KEY", "")
    # a hook that supplies a key only where none is configured
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key",
        lambda env_var, value: "from-hook" if value == "" else None,
    )
    api1 = VLLMAPI("org/model", **model_args)
    api2 = VLLMAPI("org/model", **model_args)
    await api1._resolve_server_off_loop()
    await api2._resolve_server_off_loop()

    assert api1.client.api_key == "from-hook"
    assert api2.client.api_key == "from-hook"


async def test_started_server_is_reached_without_environment_proxies(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    started = VLLMAPI("org/model", lazy_init=False)
    assert started.http_client.trust_env is False
    assert not started.http_client._mounts

    # a server someone named keeps the environment's proxy settings
    named = VLLMAPI("org/other", base_url="http://gpu1:8000/v1", lazy_init=False)
    assert named.http_client._mounts
    await started.aclose()
    await named.aclose()


async def test_refresh_begun_before_a_restart_keeps_the_new_server_key(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    api1 = VLLMAPI("org/model")
    api2 = VLLMAPI("org/model")
    await api1._resolve_server_off_loop()
    api1.close()

    # api1's hook is still running when api2 starts the replacement server
    started: list[bool] = []

    def slow_hook(env_var: str, value: str) -> str | None:
        if started:
            return None
        started.append(True)
        api2._resolve_server()
        return "stale-key"

    monkeypatch.setattr("inspect_ai.hooks._hooks.has_api_key_override", lambda: True)
    monkeypatch.setattr("inspect_ai.hooks._hooks.override_api_key", slow_hook)
    api1._apply_api_key_overrides()

    key = vllm_launcher.key(1)
    assert key != "stale-key"
    assert api1._server.api_key == key
    assert api1.api_key == key
    assert api2.client.api_key == key


async def test_refresh_during_a_start_never_sees_half_of_the_new_record(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    api1 = VLLMAPI("org/model")
    api2 = VLLMAPI("org/model")
    await api1._resolve_server_off_loop()
    old_key = vllm_launcher.key(0)
    api1.close()
    server = api1._server

    # api2 starts the replacement. While it holds the record lock to publish
    # the new server, api1 refreshes on another thread, with no hook.
    refreshed = threading.Event()

    def refresh_api1() -> None:
        api1._apply_api_key_overrides()
        refreshed.set()

    refresh = Thread(target=refresh_api1)
    seen_mid_publish: list[bool] = []

    class _PublishSpy:
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.armed = True

        def __enter__(self) -> None:
            self.lock.acquire()
            if self.armed and threading.current_thread() is starter:
                self.armed = False
                refresh.start()
                # the refresh waits for the lock: it does not run while the
                # new key and process are being written
                seen_mid_publish.append(refreshed.wait(0.3))

        def __exit__(self, *args: Any) -> None:
            self.lock.release()

    monkeypatch.setattr(server, "_record_lock", _PublishSpy())
    starter = Thread(target=api2._resolve_server)
    starter.start()
    starter.join()
    refresh.join()

    assert seen_mid_publish == [False]
    key = vllm_launcher.key(1)
    assert key != old_key
    assert server.api_key == key
    assert api1.api_key == key
    assert api2.client.api_key == key
    # an instance created later adopts the replacement's key too
    api3 = VLLMAPI("org/model")
    await api3._resolve_server_off_loop()
    assert api3.client.api_key == key


async def test_refresh_before_a_start_is_published_is_overwritten_by_it(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    api1 = VLLMAPI("org/model")
    api2 = VLLMAPI("org/model")
    await api1._resolve_server_off_loop()
    api1.close()

    # api1 refreshes, with no hook, while the replacement is still starting
    launch = vllm_launcher.__call__

    def launch_then_refresh(*args: Any, **kwargs: Any) -> Any:
        result = launch(*args, **kwargs)
        api1._apply_api_key_overrides()
        return result

    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.start_local_server", launch_then_refresh
    )
    api2._resolve_server()

    key = vllm_launcher.key(1)
    assert api1._server.api_key == key
    assert api2.client.api_key == key
    api3 = VLLMAPI("org/model")
    await api3._resolve_server_off_loop()
    assert api3.client.api_key == key
    await api1._resolve_server_off_loop()
    assert api1.client.api_key == key


async def test_refresh_on_the_restarting_instance_keeps_the_launch_key(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    api1 = VLLMAPI("org/model")
    await api1._resolve_server_off_loop()
    old_key = vllm_launcher.key(0)
    api1.close()

    # api1's credential refresh is paused in its hook, holding the old key,
    # when api1 restarts the server. The hook returns no key once the
    # launcher has the new key, before the new server is published.
    in_hook = threading.Event()
    launched = threading.Event()
    calls: list[str] = []

    def paused_hook(env_var: str, value: str) -> str | None:
        calls.append(value)
        if len(calls) == 1:
            in_hook.set()
            assert launched.wait(5)
        return None

    monkeypatch.setattr("inspect_ai.hooks._hooks.has_api_key_override", lambda: True)
    monkeypatch.setattr("inspect_ai.hooks._hooks.override_api_key", paused_hook)
    refresh = Thread(target=api1._apply_api_key_overrides)
    refresh.start()
    assert in_hook.wait(5)
    launch = vllm_launcher.__call__

    def launch_then_finish_refresh(*args: Any, **kwargs: Any) -> Any:
        result = launch(*args, **kwargs)
        launched.set()
        refresh.join()
        return result

    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.start_local_server",
        launch_then_finish_refresh,
    )
    api1._resolve_server()

    assert calls[0] == old_key
    key = vllm_launcher.key(1)
    assert key and key != old_key
    assert api1._server.api_key == key
    assert api1.client.api_key == key
    api2 = VLLMAPI("org/model")
    await api2._resolve_server_off_loop()
    assert api2.client.api_key == key


async def test_refresh_before_the_launch_key_is_chosen_does_not_restore_the_old_key(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    api1 = VLLMAPI("org/model")
    await api1._resolve_server_off_loop()
    old_key = vllm_launcher.key(0)
    api1.close()

    # api1's credential refresh is paused in its hook, holding the old key.
    # api1 then restarts the server. The refresh finishes, with no key from
    # the hook, after the restart has reset api1's key and before it has
    # chosen the launch key (while the restart is asking the hook itself).
    in_hook = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def paused_hook(env_var: str, value: str) -> str | None:
        calls.append(value)
        if len(calls) == 1:
            in_hook.set()
            assert release.wait(5)
        elif len(calls) == 2:
            release.set()
            refresh.join()
        return None

    # no registered hook, as with INSPECT_API_KEY_OVERRIDE alone: the restart
    # asks for a key once, with the empty value, after resetting api1's key
    monkeypatch.setattr("inspect_ai.hooks._hooks.has_api_key_override", lambda: False)
    monkeypatch.setattr("inspect_ai.hooks._hooks.override_api_key", paused_hook)
    refresh = Thread(target=api1._apply_api_key_overrides)
    refresh.start()
    assert in_hook.wait(5)
    api1._resolve_server()

    assert calls[:2] == [old_key, ""]
    key = vllm_launcher.key(1)
    assert key and key != old_key
    assert api1._server.api_key == key
    assert api1.client.api_key == key
    api2 = VLLMAPI("org/model")
    await api2._resolve_server_off_loop()
    assert api2.client.api_key == key


@pytest.mark.parametrize("provider", ["chat", "completions"])
@pytest.mark.parametrize(
    "model_args",
    [
        pytest.param({}, id="managed"),
        pytest.param({"base_url": "http://gpu1:8000/v1"}, id="named"),
    ],
)
async def test_legacy_key_override_supplies_a_key_when_none_is_configured(
    vllm_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model_args: dict[str, Any],
) -> None:
    from inspect_ai.model._providers.vllm_completions import VLLMCompletionsAPI

    calls: list[tuple[str, str]] = []

    def callback(var: str, value: str) -> str | None:
        calls.append((var, value))
        return "from-callback" if value == "" else None

    # INSPECT_API_KEY_OVERRIDE alone: no registered hook, no VLLM_API_KEY
    monkeypatch.setattr("inspect_ai.hooks._legacy._override_api_key", callback)
    cls = VLLMAPI if provider == "chat" else VLLMCompletionsAPI
    api = cls("org/model", **model_args)
    await api._resolve_server_off_loop()

    assert ("VLLM_API_KEY", "") in calls
    assert api.client.api_key == "from-callback"
    if not model_args:
        assert vllm_launcher.key(0) == "from-callback"


@pytest.mark.parametrize("provider", ["chat", "completions", "lora"])
async def test_key_loaded_after_the_model_was_created_reaches_the_server(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    from inspect_ai.model._providers.vllm_completions import VLLMCompletionsAPI

    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.get_adapter_rank", lambda adapter: None
    )
    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.ensure_adapter_loaded", lambda *args: None
    )
    # a hook that always supplies the same key, as a secrets manager would
    monkeypatch.setattr("inspect_ai.hooks._hooks.has_api_key_override", lambda: True)
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key", lambda var, value: "hook-key"
    )
    cls = VLLMCompletionsAPI if provider == "completions" else VLLMAPI
    api = cls("org/model:org/adapter" if provider == "lora" else "org/model")
    # eval() loads .env after a lazy get_model() made the model
    monkeypatch.setenv("VLLM_API_KEY", "late-reference")

    await api._resolve_server_off_loop()

    assert vllm_launcher.key(0) == "hook-key"
    assert api._server.api_key == "hook-key"
    assert api.client.api_key == "hook-key"
    # the launch path leaves the parent environment as it found it
    assert os.environ["VLLM_API_KEY"] == "late-reference"


async def test_key_loaded_after_the_model_was_created_is_used_without_a_hook(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = VLLMAPI("org/model")
    monkeypatch.setenv("VLLM_API_KEY", "late-key")

    await api._resolve_server_off_loop()

    assert vllm_launcher.key(0) == "late-key"
    assert api.client.api_key == "late-key"


async def test_hook_that_answers_empty_keeps_a_reference_from_the_server(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VLLM_API_KEY", "secret-ref://vault/key")
    monkeypatch.setattr("inspect_ai.hooks._hooks.has_api_key_override", lambda: True)
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key", lambda var, value: ""
    )
    api = VLLMAPI("org/model")

    await api._resolve_server_off_loop()

    key = vllm_launcher.key(0)
    assert key and "secret-ref" not in key
    assert api.client.api_key == key


@pytest.mark.parametrize("provider", ["chat", "completions", "lora"])
@pytest.mark.parametrize(
    "content",
    [
        pytest.param("api-key: from-their-file\n", id="api-key"),
        pytest.param("api_key: from-their-file\n", id="api_key"),
        pytest.param("api-key: [from-their-file, other]\n", id="list"),
    ],
)
@pytest.mark.parametrize("configured", [None, "from-their-file"])
def test_config_file_that_sets_a_key_stops_before_launch(
    vllm_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider: str,
    content: str,
    configured: str | None,
) -> None:
    from inspect_ai.model._providers.vllm_completions import VLLMCompletionsAPI

    # vLLM prefers a key in its config file to VLLM_API_KEY, which is how
    # Inspect passes its key: the key belongs with Inspect, not in the file
    config = tmp_path / "vllm.yaml"
    config.write_text(content + "max-model-len: 4096\n")
    monkeypatch.setenv("VLLM_DEFAULT_SERVER_ARGS", json.dumps({"config": str(config)}))
    if configured:
        monkeypatch.setenv("VLLM_API_KEY", configured)
    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.get_adapter_rank", lambda adapter: None
    )
    cls = VLLMCompletionsAPI if provider == "completions" else VLLMAPI
    model = "org/model:org/adapter" if provider == "lora" else "org/model"

    with pytest.raises(PrerequisiteError, match="VLLM_API_KEY") as excinfo:
        cls(model, lazy_init=False)

    assert vllm_launcher.launches == []
    assert "from-their-file" not in str(excinfo.value)


def test_config_file_without_a_key_is_passed_through(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "vllm.yaml"
    config.write_text("max-model-len: 4096\n")
    monkeypatch.setenv("VLLM_DEFAULT_SERVER_ARGS", json.dumps({"config": str(config)}))

    api = VLLMAPI("org/model", lazy_init=False)

    assert api.client.api_key == vllm_launcher.key(0)
    assert vllm_launcher.launches[0]["server_args"]["config"] == str(config)


def test_config_file_parse_error_does_not_quote_the_file(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import traceback

    # an unquoted value starting with "!" is a YAML tag, and the parser's
    # error quotes it
    config = tmp_path / "vllm.yaml"
    config.write_text("max-model-len: 4096\napi-key: !sk-very-secret\n")
    monkeypatch.setenv("VLLM_DEFAULT_SERVER_ARGS", json.dumps({"config": str(config)}))

    with pytest.raises(PrerequisiteError) as excinfo:
        VLLMAPI("org/model", lazy_init=False)

    error = excinfo.value
    assert vllm_launcher.launches == []
    assert str(config) in str(error) and "line 2" in str(error)
    assert error.__cause__ is None and error.__context__ is None
    assert "sk-very-secret" not in "".join(traceback.format_exception(error))


@pytest.mark.anyio
async def test_unreachable_models_request_log_omits_the_error_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # an error whose text carries the request's Authorization header
    error = RuntimeError("Illegal header value b'Bearer sk-very-secret\\n'")
    api = _vllm_api("org/model", _FakeClient(error))
    # the provider's own logger: once an eval has run in this process the
    # "inspect_ai" logger has a level of its own, and a level set on the root
    # logger no longer reaches this module
    with caplog.at_level("DEBUG", logger="inspect_ai.model._providers.vllm"):
        await api._register_context_window()

    assert "Could not reach vLLM /v1/models: RuntimeError" in caplog.text
    assert "sk-very-secret" not in caplog.text


@pytest.mark.parametrize(
    "model", ["vllm/org/model", "vllm-completions/org/model", "vllm/org/model:adapter"]
)
async def test_model_info_lookup_instance_never_uses_a_server(
    vllm_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    from inspect_ai.model._model_info import MODEL_INFO_LOOKUP_API_KEY

    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.get_adapter_rank", lambda adapter: 8
    )
    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.ensure_adapter_loaded", lambda *a: None
    )
    # what get_model_info() builds to canonicalize a name it does not know
    lookup = get_model(model, api_key=MODEL_INFO_LOOKUP_API_KEY, memoize=False).api
    assert isinstance(lookup, VLLMAPI)

    assert lookup.canonical_name() == ("adapter" if ":" in model else "org/model")
    with pytest.raises(RuntimeError, match="only to look up model info"):
        await lookup._resolve_server_off_loop()
    assert vllm_launcher.launches == []

    # an ordinary instance on the same base model starts the server, and the
    # lookup instance can neither take its key nor stop it
    api = get_model(model, memoize=False).api
    assert isinstance(api, VLLMAPI)
    await api._resolve_server_off_loop()
    assert len(vllm_launcher.launches) == 1
    key = vllm_launcher.key(0)
    assert key != MODEL_INFO_LOOKUP_API_KEY

    with pytest.raises(RuntimeError, match="only to look up model info"):
        await lookup._resolve_server_off_loop()
    lookup.close()
    assert api._server.process is not None
    assert api._server.api_key == key
