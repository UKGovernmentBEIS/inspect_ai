import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from subprocess import Popen
from typing import Any, cast
from unittest.mock import Mock

import anyio
import httpx2
import pytest
from openai import DefaultAsyncHttpxClient

from inspect_ai.model import (
    ChatMessage,
    ChatMessageUser,
    GenerateConfig,
    Model,
    get_model,
    get_model_info,
)
from inspect_ai.model._model_data.model_data import ModelCost, ModelInfo
from inspect_ai.model._model_info import (
    _get_model_info_direct,
    get_model_input_tokens,
    set_model_cost,
    set_model_info,
)
from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
from inspect_ai.model._providers.sglang import (
    CONTEXT_WINDOW_MAX_ATTEMPTS,
    SGLangAPI,
    _server_context_length,
)


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._payload = payload
        self._status = status

    def raise_for_status(self) -> None:
        if self._status >= 400:
            raise RuntimeError(f"HTTP {self._status}")

    def json(self) -> dict[str, Any]:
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


def _sglang_api(model_name: str, client: Any) -> SGLangAPI:
    api = SGLangAPI(
        model_name=model_name,
        base_url="http://localhost:30000/v1",
        api_key="stub",
    )
    api.http_client = client
    return api


@contextmanager
def _stub_sglang_server(
    model_id: str,
    max_model_len: int | None = 4096,
    *,
    include_v1_suffix: bool = True,
) -> Iterator[tuple[str, dict[str, Any]]]:
    records: dict[str, Any] = {"models": 0, "completions": 0, "paths": []}

    class Handler(BaseHTTPRequestHandler):
        def _send(self, payload: dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            records["paths"].append(self.path)
            if self.path != "/v1/models":
                self._send({"error": f"unexpected path {self.path}"}, status=404)
                return
            records["models"] += 1
            card: dict[str, Any] = {"id": model_id, "object": "model"}
            if max_model_len is not None:
                card["max_model_len"] = max_model_len
            self._send({"object": "list", "data": [card]})

        def do_POST(self) -> None:
            records["paths"].append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if not self.path.endswith("/chat/completions"):
                self._send({"error": f"unexpected path {self.path}"}, status=404)
                return
            records["completions"] += 1
            self._send(
                {
                    "id": "chatcmpl-stub",
                    "object": "chat.completion",
                    "created": 0,
                    "model": model_id,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 1,
                        "total_tokens": 4,
                    },
                }
            )

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    suffix = "/v1" if include_v1_suffix else ""
    try:
        yield f"http://127.0.0.1:{server.server_port}{suffix}", records
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def isolated_model_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep set_model_info() writes out of the process-wide registry."""
    import inspect_ai.model._model_info as _model_info

    monkeypatch.setattr(_model_info, "_custom_models", dict(_model_info._custom_models))
    monkeypatch.setattr(_model_info, "_result_cache", {})
    monkeypatch.setattr(_model_info, "_cost_only_models", set())


@pytest.mark.parametrize("include_v1_suffix", [True, False])
@pytest.mark.anyio
async def test_sglang_generate_registers_server_context_window_once(
    isolated_model_registry: None, include_v1_suffix: bool
) -> None:
    """First generate() hits /v1/models once and subsequent calls reuse it."""
    name = "acme/not-in-catalog-sglang"
    with _stub_sglang_server(
        name, max_model_len=4096, include_v1_suffix=include_v1_suffix
    ) as (base_url, records):
        model = get_model(
            f"sglang/{name}", base_url=base_url, api_key="stub", memoize=False
        )
        try:
            await model.generate("hello")
            await model.generate("hello again")
            info = get_model_info(model)
        finally:
            await model.api.aclose()

        assert records["models"] == 1
        assert records["completions"] == 2
        assert records["paths"][0] == "/v1/models"
        assert info is not None
        assert info.context_length == 4096
        assert info.input_tokens == 4096


@pytest.mark.anyio
async def test_sglang_generate_without_max_model_len_keeps_catalog_window(
    isolated_model_registry: None,
) -> None:
    """A /v1/models card without max_model_len latches discovery and registers nothing."""
    name = "acme/not-in-catalog-sglang-no-len"
    with _stub_sglang_server(name, max_model_len=None) as (base_url, records):
        model = get_model(
            f"sglang/{name}", base_url=base_url, api_key="stub", memoize=False
        )
        try:
            await model.generate("hello")
            await model.generate("hello again")
        finally:
            await model.api.aclose()

        assert records["models"] == 1
        assert records["completions"] == 2
        assert _get_model_info_direct(name) is None


@pytest.mark.anyio
async def test_sglang_concurrent_register_coalesces_to_single_request(
    isolated_model_registry: None,
) -> None:
    """Concurrent calls coalesce via the double-checked discovery lock."""
    entered = anyio.Event()
    release = anyio.Event()

    class _SlowClient:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, **kwargs: object) -> _FakeResponse:
            self.calls += 1
            entered.set()
            await release.wait()
            return _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]})

    client = _SlowClient()
    api = _sglang_api("my/model", client)

    async def call_register() -> None:
        await api._register_context_window()

    async with anyio.create_task_group() as tg:
        tg.start_soon(call_register)
        await entered.wait()
        tg.start_soon(call_register)
        release.set()

    assert client.calls == 1
    assert api._context_window_registered is True
    assert api._served_context_window == 4096


@pytest.mark.anyio
async def test_sglang_queued_waiter_reads_refreshed_credentials(
    isolated_model_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued waiter picks up rotated api_key after refresh_credentials() resets."""
    token = "initial-key"
    first_started = anyio.Event()
    release_first = anyio.Event()
    auth_headers: list[str] = []

    monkeypatch.setenv("SGLANG_API_KEY", token)
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key",
        lambda env_var, val: token if env_var == "SGLANG_API_KEY" else None,
    )

    async def respond(request: httpx2.Request) -> httpx2.Response:
        auth_headers.append(request.headers["authorization"])
        if len(auth_headers) == 1:
            first_started.set()
            await release_first.wait()
        if request.headers["authorization"] != "Bearer rotated-key":
            return httpx2.Response(401, json={"error": "expired"})
        return httpx2.Response(
            200, json={"data": [{"id": "my/model", "max_model_len": 8192}]}
        )

    api = SGLangAPI(
        model_name="my/model",
        base_url="http://localhost:30000/v1",
        api_key=token,
    )
    mock_client = DefaultAsyncHttpxClient(transport=httpx2.MockTransport(respond))
    api.http_client = mock_client
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(api._register_context_window)
            await first_started.wait()
            # Queue a second waiter behind _lock while the first request holds it.
            tg.start_soon(api._register_context_window)
            with anyio.fail_after(5):
                while api._context_window_lock.statistics().tasks_waiting < 1:
                    await anyio.lowlevel.checkpoint()
            token = "rotated-key"
            await api.refresh_credentials()
            release_first.set()

        assert auth_headers == ["Bearer initial-key", "Bearer rotated-key"]
        assert api._context_window_registered is True
        assert api._served_context_window == 8192
    finally:
        await api.aclose()
        await mock_client.aclose()


@pytest.mark.anyio
async def test_sglang_local_server_startup_discovers_and_closes(
    isolated_model_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locally started server is probed on _register_context_window() and close() resets."""
    monkeypatch.delenv("SGLANG_BASE_URL", raising=False)
    monkeypatch.delenv("INSPECT_EVAL_MODEL_BASE_URL", raising=False)
    monkeypatch.delenv("SGLANG_API_KEY", raising=False)

    process = Mock(spec=Popen)
    process.poll.return_value = None
    terminated: list[object] = []

    def fake_terminate(proc: Popen[str]) -> None:
        terminated.append(proc)
        process.poll.return_value = 0

    monkeypatch.setattr(
        "inspect_ai.model._providers.sglang.terminate_process",
        fake_terminate,
    )

    with _stub_sglang_server("my/local-model", max_model_len=6144) as (
        base_url,
        records,
    ):

        def fake_start_server(
            self: SGLangAPI, model_path: str, api_key: str | None = None
        ) -> tuple[str, str]:
            self.server_process = cast(Popen[str], process)
            return base_url, "local-key"

        monkeypatch.setattr(SGLangAPI, "_start_server", fake_start_server)

        api = SGLangAPI(model_name="my/local-model")
        assert api.server_found is False
        try:
            await api._register_context_window()
            assert records["models"] == 1
            assert api._served_context_window == 6144
        finally:
            await api.aclose()

        assert api._context_window_registered is False
        assert terminated == [process]


@pytest.mark.anyio
async def test_sglang_context_window_unreachable_server_retries(
    isolated_model_registry: None,
) -> None:
    """Transient connection errors don't permanently latch discovery."""
    client = _FakeClient(
        ConnectionError("connection refused"),
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]}),
    )
    api = _sglang_api("my/model", client)

    await api._register_context_window()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert api._context_window_registered is True
    assert client.calls == 2
    assert api._served_context_window == 4096


@pytest.mark.anyio
async def test_sglang_context_window_unreachable_server_gives_up(
    isolated_model_registry: None,
) -> None:
    """Retries are bounded so unreachable endpoints aren't re-probed forever."""
    client = _FakeClient(ConnectionError("connection refused"))
    api = _sglang_api("my/model", client)

    for _ in range(CONTEXT_WINDOW_MAX_ATTEMPTS + 2):
        await api._register_context_window()

    assert api._context_window_registered is True
    assert client.calls == CONTEXT_WINDOW_MAX_ATTEMPTS


@pytest.mark.anyio
async def test_sglang_context_window_error_response_latches(
    isolated_model_registry: None,
) -> None:
    """An HTTP response settles discovery immediately."""
    client = _FakeClient(_FakeResponse({}, status=404))
    api = _sglang_api("my/model", client)

    await api._register_context_window()
    await api._register_context_window()

    assert api._context_window_registered is True
    assert client.calls == 1


@pytest.mark.anyio
async def test_sglang_context_window_keeps_explicit_set_model_info(
    isolated_model_registry: None,
) -> None:
    """An explicit caller set_model_info() takes precedence over served max_model_len."""
    set_model_info("my/model", ModelInfo(context_length=2048))

    client = _FakeClient(
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]})
    )
    api = _sglang_api("my/model", client)

    await api._register_context_window()

    assert _get_model_info_direct("my/model") == ModelInfo(context_length=2048)


@pytest.mark.anyio
async def test_sglang_context_window_overrides_explicit_input_tokens(
    isolated_model_registry: None,
) -> None:
    """The served window replaces a catalog entry's explicit _input_tokens override."""
    catalog = _get_model_info_direct("openai/gpt-5.1")
    assert catalog is not None
    assert catalog.input_tokens != catalog.context_length

    client = _FakeClient(
        _FakeResponse({"data": [{"id": "openai/gpt-5.1", "max_model_len": 8192}]})
    )
    model = get_model(
        "sglang/openai/gpt-5.1",
        base_url="http://localhost:8000/v1",
        api_key="stub",
        memoize=False,
    )
    assert isinstance(model.api, SGLangAPI)
    api = model.api
    api.http_client = client
    await api._register_context_window()

    registered = get_model_info(model)
    assert registered is not None
    assert registered.context_length == 8192
    assert registered.output_tokens == catalog.output_tokens
    assert registered.input_tokens == 8192


@pytest.mark.anyio
async def test_sglang_close_and_refresh_credentials_reset_discovery(
    isolated_model_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """close() and refresh_credentials() (even on error) reset context discovery."""
    client = _FakeClient(
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]}),
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 8192}]}),
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 16384}]}),
    )
    api = _sglang_api("my/model", client)

    await api._register_context_window()
    assert api._served_context_window == 4096

    api.close()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert api._served_context_window == 8192

    async def failing_refresh(self: OpenAICompatibleAPI) -> None:
        raise RuntimeError("refresh failed")

    monkeypatch.setattr(OpenAICompatibleAPI, "refresh_credentials", failing_refresh)
    with pytest.raises(RuntimeError, match="refresh failed"):
        await api.refresh_credentials()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert client.calls == 3
    assert api._served_context_window == 16384


@pytest.mark.anyio
async def test_sglang_cancelled_discovery_releases_lock_and_preserves_attempts(
    isolated_model_registry: None,
) -> None:
    """Cancelling mid-fetch releases the lock without latching or burning attempts."""
    started = anyio.Event()
    gate = anyio.Event()

    class _CancellableClient:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, **kwargs: object) -> _FakeResponse:
            self.calls += 1
            if self.calls == 1:
                started.set()
                await gate.wait()
            return _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]})

    client = _CancellableClient()
    api = _sglang_api("my/model", client)

    async def _run_and_cancel() -> None:
        await api._register_context_window()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_and_cancel)
        await started.wait()
        tg.cancel_scope.cancel()

    assert api._context_window_registered is False
    assert api._context_window_attempts == 0

    await api._register_context_window()
    assert api._context_window_registered is True
    assert client.calls == 2
    assert api._served_context_window == 4096


def test_server_context_length_matches_model_id() -> None:
    """Matches the model card matching ``model_id`` when multiple models exist."""
    data = {
        "data": [
            {"id": "other/model", "max_model_len": 2048},
            {"id": "my/model", "max_model_len": 8192},
        ]
    }
    assert _server_context_length(data, "my/model") == 8192


def test_server_context_length_falls_back_to_sole_entry() -> None:
    """Falls back to the sole model card when the ID does not match."""
    data = {"data": [{"id": "served/model", "max_model_len": 8192}]}
    assert _server_context_length(data, "unmatched") == 8192


def test_server_context_length_ambiguous_no_match_returns_none() -> None:
    """Returns None when multiple models exist and none match ``model_id``."""
    data = {
        "data": [
            {"id": "a/model", "max_model_len": 4096},
            {"id": "b/model", "max_model_len": 8192},
        ]
    }
    assert _server_context_length(data, "unmatched") is None


def test_server_context_length_adapter_parent_fallback() -> None:
    """An adapter card without ``max_model_len`` resolves via its ``parent`` entry."""
    data = {
        "data": [
            {"id": "base/model", "max_model_len": 8192},
            {"id": "my-adapter", "parent": "base/model"},
        ]
    }
    assert _server_context_length(data, "my-adapter") == 8192


def test_server_context_length_rejects_non_positive_and_bool() -> None:
    """Rejects booleans, zero, negative numbers, strings, and missing values."""
    for invalid in (0, -1024, True, False, "invalid", None):
        data = {"data": [{"id": "my/model", "max_model_len": invalid}]}
        assert _server_context_length(data, "my/model") is None


@pytest.mark.parametrize(
    "data",
    [
        [{"id": "my/model", "max_model_len": 8192}],
        {"data": {"id": "my/model", "max_model_len": 8192}},
        {"data": ["my/model", 8192, None]},
    ],
)
def test_server_context_length_malformed_payload_returns_none(data: Any) -> None:
    """A body that isn't a dict holding a list of model cards yields no window."""
    assert _server_context_length(data, "my/model") is None


@pytest.mark.anyio
async def test_sglang_empty_base_url_returns_without_latching(
    isolated_model_registry: None,
) -> None:
    """An empty base_url skips /v1/models without making HTTP calls or latching."""
    client = _FakeClient(
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]})
    )
    api = _sglang_api("my/model", client)
    api.base_url = None

    await api._register_context_window()

    assert client.calls == 0
    assert api._context_window_registered is False
    assert api._context_window_attempts == 0


def _capture_sglang_launch(
    monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> tuple[SGLangAPI, list[str], dict[str, Any]]:
    """Construct an SGLangAPI that starts a server; capture the launch."""
    monkeypatch.delenv("SGLANG_BASE_URL", raising=False)
    monkeypatch.delenv("INSPECT_EVAL_MODEL_BASE_URL", raising=False)
    import sys

    from inspect_ai.model._providers import sglang as _sglang

    monkeypatch.setitem(sys.modules, "sglang", Mock())
    captured: dict[str, Any] = {}

    def fake_start_local_server(
        cmd: list[str], **start_kwargs: Any
    ) -> tuple[str, Any, int]:
        captured["cmd"] = cmd
        captured.update(start_kwargs)
        return "http://localhost:1234/v1", Mock(spec=Popen), 1234

    monkeypatch.setattr(_sglang, "start_local_server", fake_start_local_server)
    monkeypatch.setattr("atexit.register", lambda fn: None)
    api = SGLangAPI("org/model", **kwargs)
    return api, captured["cmd"], captured


def _flag(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_sglang_started_server_binds_loopback_with_generated_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SGLANG_API_KEY", raising=False)
    api, cmd, captured = _capture_sglang_launch(monkeypatch)
    key = _flag(cmd, "--api-key")
    assert _flag(cmd, "--host") == "127.0.0.1"
    assert captured["host"] == "127.0.0.1"
    assert key != "inspectai" and len(key) >= 32
    assert api.api_key == key


def test_sglang_started_server_keeps_configured_host_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SGLANG_API_KEY", raising=False)
    api, cmd, _ = _capture_sglang_launch(monkeypatch, host="0.0.0.0", api_key="k")
    assert _flag(cmd, "--host") == "0.0.0.0"
    assert _flag(cmd, "--api-key") == "k"
    assert api.api_key == "k"

    # an explicit key equal to the old default is kept
    api, cmd, _ = _capture_sglang_launch(monkeypatch, api_key="inspectai")
    assert _flag(cmd, "--api-key") == "inspectai"


def test_sglang_generated_key_is_never_parsed_as_a_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SGLANG_API_KEY", raising=False)
    for _ in range(200):
        _, cmd, _ = _capture_sglang_launch(monkeypatch)
        assert _flag(cmd, "--api-key").isalnum()


def test_sglang_started_server_key_survives_an_api_key_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.hooks import _hooks

    monkeypatch.delenv("SGLANG_API_KEY", raising=False)
    monkeypatch.setattr(_hooks, "has_api_key_override", lambda: True)
    monkeypatch.setattr(_hooks, "override_api_key", lambda var, value: "hook-key")
    api, cmd, _ = _capture_sglang_launch(monkeypatch)
    key = _flag(cmd, "--api-key")
    assert key != "hook-key"
    assert api.api_key == key
    api._apply_api_key_overrides()
    assert api.api_key == key


@pytest.mark.parametrize("provider", ["vllm", "sglang"])
async def test_served_windows_are_local_to_each_server(
    isolated_model_registry: None, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    name = "acme/shared-server-model"
    with (
        _stub_sglang_server(name, 4096) as (a, _),
        _stub_sglang_server(name, 16384) as (b, _),
    ):
        async with (
            get_model(
                f"{provider}/{name}", base_url=a, api_key="stub", memoize=False
            ) as first,
            get_model(
                f"{provider}/{name}", base_url=b, api_key="stub", memoize=False
            ) as second,
        ):
            assert get_model_info(first) is None
            await first.generate("hello")
            await second.generate("hello")
            assert get_model_input_tokens(first) == 4096
            assert get_model_input_tokens(second) == 16384
            assert _get_model_info_direct(name) is None

            # Equal lengths do not make a caller's input budget a discovered value.
            explicit = ModelInfo(context_length=4096, _input_tokens=2048)
            set_model_info(name, explicit)
            assert (
                get_model_input_tokens(first) == get_model_input_tokens(second) == 2048
            )
            assert get_model_info(second) is explicit
            set_model_info(str(second), ModelInfo(family="custom"))
            info = get_model_info(second)
            assert info is not None and info.family == "custom"
            assert get_model_input_tokens(second) == 2048


async def test_matching_explicit_registration_survives_rediscovery(
    isolated_model_registry: None,
) -> None:
    name = "acme/explicit"
    api = _sglang_api(
        name,
        _FakeClient(
            _FakeResponse({"data": [{"id": name, "max_model_len": 4096}]}),
            _FakeResponse({"data": [{"id": name, "max_model_len": 8192}]}),
        ),
    )
    await api._register_context_window()
    explicit = ModelInfo(context_length=4096, _input_tokens=2048)
    set_model_info(name, explicit)
    api._reset_context_window_discovery()
    await api._register_context_window()
    assert _get_model_info_direct(name) is explicit


async def test_slow_discovery_does_not_consume_attempt_timeout(
    isolated_model_registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "acme/slow-probe"
    with _stub_sglang_server(name) as (url, records):
        async with get_model(
            f"sglang/{name}", base_url=url, api_key="stub", memoize=False
        ) as model:
            assert isinstance(model.api, SGLangAPI)
            api = model.api
            original = api.http_client.get

            async def slow_get(*args: Any, **kwargs: Any) -> httpx2.Response:
                await anyio.sleep(1.1)
                return await original(*args, **kwargs)

            monkeypatch.setattr(api.http_client, "get", slow_get)
            output = await model.generate(
                "hello", config=GenerateConfig(attempt_timeout=1, max_retries=0)
            )
            assert output.completion == "ok"
            assert records["paths"] == ["/v1/models", "/v1/chat/completions"]


async def test_first_compaction_uses_served_window(
    isolated_model_registry: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.model._compaction import _compaction
    from inspect_ai.model._compaction.trim import CompactionTrim

    name = "openai/gpt-oss-20b"
    cost = ModelCost(input=1, output=2, input_cache_write=0, input_cache_read=0)
    set_model_cost(name, cost)
    thresholds: list[int] = []
    resolve = _compaction._resolve_threshold

    def record_threshold(model: Model, threshold: int | float) -> int:
        result = resolve(model, threshold)
        thresholds.append(result)
        return result

    monkeypatch.setattr(_compaction, "_resolve_threshold", record_threshold)
    with _stub_sglang_server(name, 8192) as (url, records):
        async with get_model(
            f"sglang/{name}", base_url=url, api_key="stub", memoize=False
        ) as model:

            async def compact() -> None:
                handler = _compaction.compaction(
                    CompactionTrim(threshold=0.5), prefix=[], tools=None, model=model
                )
                await handler.compact_input([ChatMessageUser(content="hello")])

            async with anyio.create_task_group() as tg:
                for _ in range(3):
                    tg.start_soon(compact)
            assert thresholds == [4096] * 3
            info = get_model_info(model)
            assert info is not None and info.cost == cost
            assert records["models"] == 1


@pytest.mark.parametrize("redacted", [True, False])
async def test_compaction_does_not_probe_when_requests_are_disallowed(
    monkeypatch: pytest.MonkeyPatch,
    redacted: bool,
) -> None:
    from inspect_ai._util.error import PrerequisiteError
    from inspect_ai.model._compaction._compaction import compaction
    from inspect_ai.model._compaction.trim import CompactionTrim

    with _stub_sglang_server("my/model") as (url, records):
        async with get_model(
            "sglang/my/model", base_url=url, api_key="stub", memoize=False
        ) as model:
            handler = compaction(
                CompactionTrim(threshold=0.5), prefix=[], tools=None, model=model
            )
            messages: list[ChatMessage] = [ChatMessageUser(content="hello")]
            if redacted:
                model.config.extra_headers = {"X-Token": "<redacted>"}
                with pytest.raises(PrerequisiteError, match="redacted"):
                    await handler.compact_input(messages)
            else:
                monkeypatch.setenv("INSPECT_DISABLE_MODEL_API", "1")
                await handler.compact_input(messages)
            assert records["paths"] == []
