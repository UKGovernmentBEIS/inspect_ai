import json
import stat
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from subprocess import Popen
from typing import Any, cast
from unittest.mock import Mock

import anyio
import httpx2
import pytest
import yaml
from openai import DefaultAsyncHttpxClient

from inspect_ai.model import get_model, get_model_info
from inspect_ai.model._model_data.model_data import ModelInfo
from inspect_ai.model._model_info import _get_model_info_direct, set_model_info
from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
from inspect_ai.model._providers.sglang import (
    CONTEXT_WINDOW_MAX_ATTEMPTS,
    SGLangAPI,
    _server_context_length,
    _sglang_reads_config_file,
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
    import inspect_ai.model._providers.sglang as _sglang

    monkeypatch.setattr(_model_info, "_custom_models", dict(_model_info._custom_models))
    monkeypatch.setattr(_model_info, "_result_cache", {})
    monkeypatch.setattr(_sglang, "_registered_context_windows", {})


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
        finally:
            await model.api.aclose()

        assert records["models"] == 1
        assert records["completions"] == 2
        assert records["paths"][0] == "/v1/models"
        info = get_model_info(model)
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
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 4096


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
        registered = _get_model_info_direct("my/model")
        assert registered is not None and registered.context_length == 8192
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
            registered = _get_model_info_direct("my/local-model")
            assert registered is not None and registered.context_length == 6144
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
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 4096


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

    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 2048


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
    api = _sglang_api("openai/gpt-5.1", client)

    await api._register_context_window()

    registered = _get_model_info_direct("openai/gpt-5.1")
    assert registered is not None
    assert registered.context_length == 8192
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
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 4096

    api.close()
    assert api._context_window_registered is False

    await api._register_context_window()
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 8192

    async def failing_refresh(self: OpenAICompatibleAPI) -> None:
        raise RuntimeError("refresh failed")

    monkeypatch.setattr(OpenAICompatibleAPI, "refresh_credentials", failing_refresh)
    with pytest.raises(RuntimeError, match="refresh failed"):
        await api.refresh_credentials()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert client.calls == 3
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 16384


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
    registered = _get_model_info_direct("my/model")
    assert registered is not None and registered.context_length == 4096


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


# -- servers Inspect starts ---------------------------------------------------


class _LaunchRecorder:
    """Stands in for ``start_local_server``, recording each launch."""

    def __init__(self) -> None:
        self.launches: list[dict[str, Any]] = []

    def __call__(
        self,
        cmd: list[str],
        *,
        host: str,
        api_key: str,
        server_args: dict[str, Any],
        **_: Any,
    ) -> tuple[str, Any, int]:
        launch: dict[str, Any] = {
            "cmd": list(cmd),
            "host": host,
            "api_key": api_key,
            "server_args": dict(server_args),
        }
        if "--config" in cmd:
            # the config file exists only while the server starts
            config_path = Path(cmd[cmd.index("--config") + 1])
            launch["config_path"] = config_path
            launch["config_mode"] = stat.S_IMODE(config_path.stat().st_mode)
            launch["config"] = yaml.safe_load(config_path.read_text())
        self.launches.append(launch)
        process = Mock(spec=Popen)
        process.poll.return_value = None
        return "http://127.0.0.1:31001/v1", process, 31001

    def flag(self, name: str) -> str:
        cmd = self.launches[-1]["cmd"]
        return cmd[cmd.index(name) + 1]

    def key(self) -> str:
        """The key the last launch gave the server: in a private file, never its arguments."""
        started = self.launches[-1]
        assert "--api-key" not in started["cmd"]
        assert not {"api_key", "api-key", "config"} & started["server_args"].keys()
        assert started["config_path"].suffix == ".yaml"
        assert started["config_mode"] == 0o600
        assert not started["config_path"].exists()
        key: str = started["config"]["api-key"]
        assert key not in started["cmd"]
        return key


@pytest.fixture
def sglang_launcher(monkeypatch: pytest.MonkeyPatch) -> _LaunchRecorder:
    for var in (
        "SGLANG_API_KEY",
        "SGLANG_BASE_URL",
        "SGLANG_DEFAULT_SERVER_ARGS",
        "INSPECT_EVAL_MODEL_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setitem(sys.modules, "sglang", Mock())
    launcher = _LaunchRecorder()
    monkeypatch.setattr(
        "inspect_ai.model._providers.sglang.start_local_server", launcher
    )
    monkeypatch.setattr("inspect_ai.model._providers.sglang.atexit.register", Mock())
    monkeypatch.setattr(
        "inspect_ai.model._providers.sglang._sglang_reads_config_file", lambda: True
    )
    return launcher


def test_sglang_started_server_is_local_with_generated_key(
    sglang_launcher: _LaunchRecorder,
) -> None:
    api = SGLangAPI(model_name="my/model")

    assert api.server_found is False
    assert sglang_launcher.flag("--host") == "127.0.0.1"
    assert sglang_launcher.launches[0]["host"] == "127.0.0.1"
    key = sglang_launcher.key()
    assert key not in ("inspectai", "dummy") and len(key) >= 32
    assert sglang_launcher.launches[0]["api_key"] == key
    assert api.client.api_key == key
    assert key not in api.connection_key()

    SGLangAPI(model_name="my/model")
    assert sglang_launcher.key() != key


@pytest.mark.parametrize(
    "server_args,env_args",
    [
        pytest.param({"host": "0.0.0.0"}, None, id="model-arg"),
        pytest.param({}, '{"host": "0.0.0.0"}', id="env-default-args"),
    ],
)
def test_sglang_started_server_honors_explicit_host(
    sglang_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    server_args: dict[str, Any],
    env_args: str | None,
) -> None:
    if env_args is not None:
        monkeypatch.setenv("SGLANG_DEFAULT_SERVER_ARGS", env_args)
    SGLangAPI(model_name="my/model", **server_args)

    assert sglang_launcher.flag("--host") == "0.0.0.0"
    assert sglang_launcher.launches[0]["host"] == "0.0.0.0"


@pytest.mark.parametrize("source", ["model-arg", "env"])
def test_sglang_started_server_uses_configured_key(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    if source == "env":
        monkeypatch.setenv("SGLANG_API_KEY", "configured-key")
        api = SGLangAPI(model_name="my/model")
    else:
        api = SGLangAPI(model_name="my/model", api_key="configured-key")

    assert api.server_found is False
    assert sglang_launcher.key() == "configured-key"
    assert api.client.api_key == "configured-key"


@pytest.mark.parametrize(
    "model_args,env",
    [
        pytest.param({"base_url": "http://gpu1:30000/v1"}, {}, id="base-url"),
        pytest.param({"port": 30000}, {}, id="port"),
        pytest.param({}, {"SGLANG_BASE_URL": "http://gpu1:30000/v1"}, id="env"),
    ],
)
def test_sglang_existing_server_key_is_unchanged(
    sglang_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    model_args: dict[str, Any],
    env: dict[str, str],
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    api = SGLangAPI(model_name="my/model", **model_args)

    assert api.server_found is True
    assert sglang_launcher.launches == []
    assert api.client.api_key == "dummy"

    configured = SGLangAPI(model_name="my/model", api_key="their-key", **model_args)
    assert configured.client.api_key == "their-key"


@pytest.mark.parametrize("spelling", ["api_key", "api-key"])
def test_sglang_started_server_takes_a_server_arg_key_once(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    # e.g. default server args that repeat the old fixed key
    monkeypatch.setenv(
        "SGLANG_DEFAULT_SERVER_ARGS", json.dumps({spelling: "inspectai"})
    )
    api = SGLangAPI(model_name="my/model")

    assert sglang_launcher.key() == "inspectai"
    assert api.client.api_key == "inspectai"

    # a configured key comes first, and is still the only one the server gets
    configured = SGLangAPI(model_name="my/model", api_key="configured-key")
    assert sglang_launcher.key() == "configured-key"
    assert configured.client.api_key == "configured-key"


def test_sglang_before_config_files_gets_the_key_as_an_argument(
    sglang_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "inspect_ai.model._providers.sglang._sglang_reads_config_file", lambda: False
    )
    monkeypatch.setenv(
        "SGLANG_DEFAULT_SERVER_ARGS", json.dumps({"config": "theirs.yaml"})
    )

    with caplog.at_level("WARNING"):
        api = SGLangAPI(model_name="my/model")

    started = sglang_launcher.launches[0]
    assert "--config" not in started["cmd"]
    # one argument, so the key is masked wherever the command is shown
    key_args = [arg for arg in started["cmd"] if arg.startswith("--api-key")]
    assert len(key_args) == 1 and key_args[0].startswith("--api-key=")
    key = key_args[0].removeprefix("--api-key=")
    assert len(key) >= 32 and api.client.api_key == key
    # a config file they named is still handed to SGLang
    assert started["server_args"]["config"] == "theirs.yaml"
    assert "command line" in caplog.text and key not in caplog.text


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        ("0.5.3", True),
        ("0.5.3.post1", True),
        ("0.6.0", True),
        ("0.4.4.post2", False),
        ("0.5.2", False),
        ("unknown", False),
    ],
)
def test_sglang_reads_config_file_from_0_5_3(
    monkeypatch: pytest.MonkeyPatch, installed: str, expected: bool
) -> None:
    monkeypatch.setattr(
        "inspect_ai.model._providers.sglang.package_version", lambda _: installed
    )
    assert _sglang_reads_config_file() is expected


def test_sglang_reads_config_file_is_false_when_version_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(_: str) -> str:
        raise PackageNotFoundError("sglang")

    monkeypatch.setattr("inspect_ai.model._providers.sglang.package_version", missing)
    assert _sglang_reads_config_file() is False


def test_sglang_started_server_keeps_the_options_of_a_named_config(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user_config = tmp_path / "sglang.yaml"
    user_config.write_text("context-length: 8192\napi-key: from-their-file\n")

    # SGLang reads a single config file, so this one's options move into the
    # file that carries the key
    monkeypatch.setenv(
        "SGLANG_DEFAULT_SERVER_ARGS", json.dumps({"config": str(user_config)})
    )
    api = SGLangAPI(model_name="my/model")

    key = sglang_launcher.key()
    assert key != "from-their-file" and len(key) >= 32
    assert api.client.api_key == key
    assert sglang_launcher.launches[0]["config"] == {
        "context-length": 8192,
        "api-key": key,
    }
    assert user_config.exists()


@pytest.mark.anyio
async def test_sglang_started_server_gets_the_key_a_hook_resolves(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a hook that resolves a reference to a secret, as in docs/extensions-hooks.qmd
    monkeypatch.setenv("SGLANG_API_KEY", "secret-ref://sglang")
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key",
        lambda env_var, value: (
            "resolved-key" if value.startswith("secret-ref://") else None
        ),
    )
    api = SGLangAPI(model_name="my/model")

    assert sglang_launcher.key() == "resolved-key"
    assert sglang_launcher.launches[0]["api_key"] == "resolved-key"
    assert api.client.api_key == "resolved-key"

    # a hook that would now answer differently does not move the client off
    # the key the running server was started with
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key", lambda env_var, value: "rotated"
    )
    await api.refresh_credentials()
    assert api.client.api_key == "resolved-key"


def test_sglang_started_server_is_reached_without_environment_proxies(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    started = SGLangAPI(model_name="my/model")
    assert started.http_client.trust_env is False
    assert not started.http_client._mounts

    # a server someone named keeps the environment's proxy settings
    named = SGLangAPI(model_name="my/model", base_url="http://gpu1:30000/v1")
    assert named.http_client._mounts


def test_sglang_server_runs_under_the_interpreter_that_was_checked(
    sglang_launcher: _LaunchRecorder,
) -> None:
    SGLangAPI(model_name="my/model")

    # the SGLang version is read from this interpreter's packages, so the
    # server must run under it and not whichever `python` is first on PATH
    assert sglang_launcher.launches[0]["cmd"][:3] == [
        sys.executable,
        "-m",
        "sglang.launch_server",
    ]


def test_sglang_fallback_key_shaped_like_a_flag_is_masked(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai._util.local_server import redact_command

    monkeypatch.setattr(
        "inspect_ai.model._providers.sglang._sglang_reads_config_file", lambda: False
    )
    monkeypatch.setenv("SGLANG_API_KEY", "--flag-shaped-secret")

    SGLangAPI(model_name="my/model")

    cmd = sglang_launcher.launches[0]["cmd"]
    assert "--api-key=--flag-shaped-secret" in cmd
    shown = " ".join(redact_command(cmd))
    assert "--api-key=***" in shown
    assert "flag-shaped-secret" not in shown


@pytest.mark.parametrize("content", ["false", "0", "[]", "just text"])
def test_sglang_named_config_that_is_not_a_mapping_stops_before_launch(
    sglang_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: str,
) -> None:
    user_config = tmp_path / "sglang.yaml"
    user_config.write_text(content + "\n")
    monkeypatch.setenv(
        "SGLANG_DEFAULT_SERVER_ARGS", json.dumps({"config": str(user_config)})
    )

    with pytest.raises(ValueError, match="must hold a mapping"):
        SGLangAPI(model_name="my/model")

    assert sglang_launcher.launches == []


def test_sglang_empty_named_config_is_accepted(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user_config = tmp_path / "sglang.yaml"
    user_config.write_text("# nothing set\n")
    monkeypatch.setenv(
        "SGLANG_DEFAULT_SERVER_ARGS", json.dumps({"config": str(user_config)})
    )

    SGLangAPI(model_name="my/model")

    key = sglang_launcher.key()
    assert sglang_launcher.launches[0]["config"] == {"api-key": key}


def test_sglang_legacy_key_override_supplies_the_started_server_key(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    # INSPECT_API_KEY_OVERRIDE alone: no registered hook, no SGLANG_API_KEY
    monkeypatch.setattr(
        "inspect_ai.hooks._legacy._override_api_key",
        lambda var, value: "from-callback" if value == "" else None,
    )

    api = SGLangAPI(model_name="my/model")

    assert sglang_launcher.key() == "from-callback"
    assert api.client.api_key == "from-callback"


@pytest.mark.parametrize("source", ["registered-hook", "legacy-callback"])
def test_sglang_empty_env_key_still_asks_for_a_key(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    # an empty SGLANG_API_KEY is no key: whatever supplies one is asked, and
    # the server, its readiness check and the client all use the answer
    monkeypatch.setenv("SGLANG_API_KEY", "")

    def supply(var: str, value: str) -> str | None:
        return "supplied-key" if var == "SGLANG_API_KEY" and value == "" else None

    if source == "registered-hook":
        monkeypatch.setattr(
            "inspect_ai.hooks._hooks.has_api_key_override", lambda: True
        )
        monkeypatch.setattr("inspect_ai.hooks._hooks.override_api_key", supply)
    else:
        monkeypatch.setattr("inspect_ai.hooks._legacy._override_api_key", supply)

    api = SGLangAPI(model_name="my/model")

    assert sglang_launcher.key() == "supplied-key"
    assert sglang_launcher.launches[0]["api_key"] == "supplied-key"
    assert api.client.api_key == "supplied-key"


@pytest.mark.parametrize("source", ["registered-hook", "legacy-callback"])
@pytest.mark.parametrize("channel", ["config-file", "command-line"])
def test_sglang_hook_that_answers_empty_keeps_a_reference_from_the_server(
    sglang_launcher: _LaunchRecorder,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    channel: str,
) -> None:
    # None from a hook keeps the original value; an empty answer means no
    # key, so the reference it declined to resolve is not the server's key
    reference = "secret-ref://vault/key"
    monkeypatch.setenv("SGLANG_API_KEY", reference)
    if channel == "command-line":
        monkeypatch.setattr(
            "inspect_ai.model._providers.sglang._sglang_reads_config_file",
            lambda: False,
        )

    def decline(var: str, value: str) -> str | None:
        return ""

    if source == "registered-hook":
        monkeypatch.setattr(
            "inspect_ai.hooks._hooks.has_api_key_override", lambda: True
        )
        monkeypatch.setattr("inspect_ai.hooks._hooks.override_api_key", decline)
    else:
        monkeypatch.setattr("inspect_ai.hooks._legacy._override_api_key", decline)

    api = SGLangAPI(model_name="my/model")

    launch = sglang_launcher.launches[0]
    key = launch["api_key"]
    assert key and key != reference
    assert not any(reference in str(arg) for arg in launch["cmd"])
    if channel == "config-file":
        assert launch["config"]["api-key"] == key
    else:
        assert f"--api-key={key}" in launch["cmd"]
    assert api.client.api_key == key


def test_sglang_config_parse_error_does_not_quote_the_file(
    sglang_launcher: _LaunchRecorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import traceback

    from inspect_ai._util.error import PrerequisiteError

    # an unquoted value starting with "!" is a YAML tag, and the parser's
    # error quotes it
    user_config = tmp_path / "sglang.yaml"
    user_config.write_text("tp: 2\napi-key: !sk-very-secret\n")
    monkeypatch.setenv(
        "SGLANG_DEFAULT_SERVER_ARGS", json.dumps({"config": str(user_config)})
    )

    with pytest.raises(PrerequisiteError) as excinfo:
        SGLangAPI(model_name="my/model")

    error = excinfo.value
    assert sglang_launcher.launches == []
    assert str(user_config) in str(error) and "line 2" in str(error)
    assert error.__cause__ is None and error.__context__ is None
    assert "sk-very-secret" not in "".join(traceback.format_exception(error))


async def test_sglang_model_info_lookup_instance_starts_no_server(
    sglang_launcher: _LaunchRecorder, isolated_model_registry: None
) -> None:
    from inspect_ai.model import GenerateConfig
    from inspect_ai.model._model_info import MODEL_INFO_LOOKUP_API_KEY

    # what get_model_info() builds to canonicalize a name it does not know
    lookup = SGLangAPI(model_name="my/model", api_key=MODEL_INFO_LOOKUP_API_KEY)

    assert sglang_launcher.launches == []
    assert lookup.canonical_name() == "my/model"
    assert lookup.api_key is None
    with pytest.raises(RuntimeError, match="only to look up model info"):
        await lookup.generate([], [], "none", GenerateConfig())
    await lookup.aclose()

    assert get_model_info("sglang/my/model") is None
    assert sglang_launcher.launches == []

    # an ordinary instance still starts its server, with a generated key
    api = SGLangAPI(model_name="my/model")
    assert len(sglang_launcher.launches) == 1
    assert sglang_launcher.key() != MODEL_INFO_LOOKUP_API_KEY
    assert api.client.api_key == sglang_launcher.key()
