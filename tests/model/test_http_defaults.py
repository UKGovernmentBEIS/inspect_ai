"""Provider HTTP client defaults (connect deadline, pooling, connect retries)."""

import asyncio
import gc
import json
import os
import socket
import ssl
import sys
import threading
import urllib.request
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, NamedTuple

import anthropic
import anyio
import groq
import httpcore2
import httpx
import httpx._utils
import httpx2._utils
import pytest
import sniffio
import trustme
from test_helpers.utils import skip_if_trio

import inspect_ai._util._async as _async_backend
import inspect_ai._util.logger as logger_module
from inspect_ai._util import http_defaults, http_defaults_httpx2
from inspect_ai._util.http_defaults import (
    CONNECT_RETRIES_ENV,
    CONNECT_TIMEOUT_ENV,
    DEFAULT_CONNECT_RETRIES,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_POOL_CONNECTIONS,
    KEEPALIVE_EXPIRY_ENV,
    POOL_CONNECTIONS_ENV,
    POOL_KEEPALIVE_CONNECTIONS_ENV,
    REQUEST_TIMEOUT_ENV,
)
from inspect_ai.model._chat_message import ChatMessageUser
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._providers._openai_timeout import DEFAULT_OPENAI_REQUEST_TIMEOUT
from inspect_ai.model._providers.anthropic import (
    ANTHROPIC_GENERATE_TIMEOUT,
    AnthropicAPI,
)
from inspect_ai.model._providers.google import GoogleGenAIAPI
from inspect_ai.model._providers.groq import GroqAPI
from inspect_ai.model._providers.openai import OpenAIAPI
from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI

# Most tests need only the module under test; FLAVORS is for the few that also
# construct flavor-typed objects, whose classes are unrelated across the two.
DEFAULT_MODULES = [
    pytest.param(http_defaults, id="httpx"),
    pytest.param(http_defaults_httpx2, id="httpx2"),
]
FLAVORS = [
    pytest.param(http_defaults, httpx, id="httpx"),
    pytest.param(http_defaults_httpx2, httpx2, id="httpx2"),
]


@pytest.fixture(autouse=True)
def clean_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin proxy resolution to the environment, then clear it.

    `HTTPS_PROXY` is exported on many CI runners and changes how the transport
    is built; a macOS or Windows system proxy would do the same. The
    `INSPECT_HTTP_*` variables are cleared by the fixture in `conftest.py`.
    """
    for var in [name for name in os.environ if name.lower().endswith("_proxy")]:
        monkeypatch.delenv(var, raising=False)
    # httpx binds `getproxies` at import, so patch the name it actually calls;
    # this also keeps a developer's macOS system proxy out of the assertions.
    monkeypatch.setattr(
        httpx._utils, "getproxies", urllib.request.getproxies_environment
    )
    monkeypatch.setattr(
        httpx2._utils, "getproxies", urllib.request.getproxies_environment
    )


def timeout_of(client: Any) -> Any:
    """The SDK client's timeout, which it types as `float | Timeout | None`."""
    timeout = client.timeout
    assert isinstance(timeout, (httpx.Timeout, httpx2.Timeout))
    return timeout


LOOP_SCOPED = (
    http_defaults.LoopScopedTransport,
    http_defaults_httpx2.LoopScopedTransport,
)


async def _current_transport(scoped: Any) -> Any:
    return scoped.current()


def pool_of(transport: Any) -> Any:
    """The httpcore pool behind a transport (httpx or httpx2).

    httpx publishes no accessor for retries, limits or socket options and is
    unpinned here, so the one reach-through lives here with a diagnosable
    failure. A loop-scoped transport is unwrapped to the real one for the
    running loop, or for a throwaway loop when called from synchronous code.
    """
    if isinstance(transport, LOOP_SCOPED):
        try:
            sniffio.current_async_library()
        except sniffio.AsyncLibraryNotFoundError:
            transport = anyio.run(_current_transport, transport)
        else:
            transport = transport.current()
    pool = getattr(transport, "_pool", None)
    if pool is None:
        raise AssertionError(
            f"{type(transport).__module__}.{type(transport).__name__} has no "
            "_pool; these tests read pool internals to verify transport "
            "configuration"
        )
    return pool


def anthropic_api(**model_args: Any) -> AnthropicAPI:
    return AnthropicAPI(
        model_name="claude-haiku-4-5-20251001", api_key="sk-test", **model_args
    )


def openai_api(**model_args: Any) -> OpenAIAPI:
    return OpenAIAPI(model_name="gpt-4o", api_key="sk-test", **model_args)


def openai_compatible_api(**model_args: Any) -> OpenAICompatibleAPI:
    return OpenAICompatibleAPI(
        model_name="svc/model",
        base_url="https://example.invalid",
        api_key="sk-test",
        service="svc",
        **model_args,
    )


def google_api() -> GoogleGenAIAPI:
    return GoogleGenAIAPI(
        model_name="gemini-2.0-flash",
        base_url=None,
        api_key="test",
        config=GenerateConfig(),
    )


# --- the values themselves --------------------------------------------------


def test_both_flavors_export_the_same_names() -> None:
    # Public defaults stay aligned; each backend can have its own TLS helpers.
    def names(module: Any) -> set[str]:
        return {
            name
            for name, value in vars(module).items()
            if name.isupper()
            or (
                not name.startswith("_")
                and getattr(value, "__module__", None) == module.__name__
            )
        }

    assert names(http_defaults_httpx2) == names(http_defaults)


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_the_connect_deadline_is_sixty_seconds(defaults: Any) -> None:
    # 5s failed 75% of connects behind a 26s loop block and 15s failed 76.7%;
    # 30s was the first value that cleared it. Changing this needs new data.
    assert defaults.DEFAULT_CONNECT_TIMEOUT == 60.0


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
@pytest.mark.parametrize("limit", [None, "50"], ids=["default", "lowered"])
def test_keepalive_tracks_the_connection_limit(
    monkeypatch: pytest.MonkeyPatch, limit: str | None, defaults: Any
) -> None:
    # Below the cap every connection is destroyed the moment it goes idle,
    # stepping the new-connection rate ~20x once concurrency passes ~120. Two
    # independent defaults would also let the cap sit above the limit.
    expected = DEFAULT_POOL_CONNECTIONS
    if limit is not None:
        monkeypatch.setenv(POOL_CONNECTIONS_ENV, limit)
        expected = int(limit)
    limits = defaults.default_limits()
    assert limits.max_connections == expected
    assert limits.max_keepalive_connections == expected


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_keepalive_can_still_be_set_below_the_connection_limit(
    monkeypatch: pytest.MonkeyPatch, defaults: Any
) -> None:
    monkeypatch.setenv(POOL_KEEPALIVE_CONNECTIONS_ENV, "7")
    limits = defaults.default_limits()
    assert limits.max_connections == DEFAULT_POOL_CONNECTIONS
    assert limits.max_keepalive_connections == 7


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
@pytest.mark.parametrize("limit", [None, "200"], ids=["unset", "explicit"])
def test_an_uncapped_caller_default_yields_only_to_an_explicit_limit(
    monkeypatch: pytest.MonkeyPatch, limit: str | None, defaults: Any
) -> None:
    if limit is not None:
        monkeypatch.setenv(POOL_CONNECTIONS_ENV, limit)
    limits = defaults.default_limits(max_connections=None)
    expected = int(limit) if limit is not None else None
    assert limits.max_connections == expected
    assert limits.max_keepalive_connections == expected


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
@pytest.mark.parametrize(
    "value,expected",
    [
        ("12.5", 12.5),
        ("0", 0.0),
        ("", DEFAULT_CONNECT_TIMEOUT),
        ("   ", DEFAULT_CONNECT_TIMEOUT),
        ("garbage", DEFAULT_CONNECT_TIMEOUT),
        ("-1", DEFAULT_CONNECT_TIMEOUT),
    ],
)
def test_connect_timeout_env_override(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    expected: float,
    defaults: Any,
) -> None:
    monkeypatch.setenv(CONNECT_TIMEOUT_ENV, value)
    assert defaults.default_timeout().connect == expected


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
@pytest.mark.parametrize("value", ["garbage", "-1"], ids=["junk", "negative"])
def test_an_unusable_env_value_keeps_the_caller_default(
    monkeypatch: pytest.MonkeyPatch, value: str, defaults: Any
) -> None:
    # Falling back to the module default instead would silently widen a
    # provider's tighter budget or cap a pool it deliberately left uncapped.
    monkeypatch.setenv(REQUEST_TIMEOUT_ENV, value)
    monkeypatch.setenv(POOL_CONNECTIONS_ENV, value)
    assert defaults.default_timeout(request_timeout=60.0).read == 60.0
    assert defaults.default_limits(max_connections=None).max_connections is None


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_a_zero_connection_pool_is_rejected(
    monkeypatch: pytest.MonkeyPatch, defaults: Any
) -> None:
    # A pool of zero can never issue a request, so it is junk rather than a
    # deliberately tiny setting.
    monkeypatch.setenv(POOL_CONNECTIONS_ENV, "0")
    assert defaults.default_limits().max_connections == DEFAULT_POOL_CONNECTIONS


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
@pytest.mark.parametrize(
    "var,value", [(CONNECT_TIMEOUT_ENV, "60s"), (POOL_CONNECTIONS_ENV, "0")]
)
def test_an_ignored_env_value_is_warned_about(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    var: str,
    value: str,
    defaults: Any,
) -> None:
    # Falling back silently leaves an operator believing their setting took.
    monkeypatch.setattr(logger_module, "_warned", [])
    monkeypatch.setenv(var, value)
    with caplog.at_level("WARNING"):
        defaults.default_limits()
        defaults.default_timeout()
    assert any(var in r.message and value in r.message for r in caplog.records)


@pytest.mark.parametrize("defaults,httpx_mod", FLAVORS)
def test_keepalive_expiry_left_alone_unless_asked(
    monkeypatch: pytest.MonkeyPatch, defaults: Any, httpx_mod: Any
) -> None:
    # Raising it past an intermediary's idle timeout trades these failures for
    # stale-connection ones, so it only moves when a deployment sets it.
    assert (
        defaults.default_limits().keepalive_expiry
        == httpx_mod.Limits().keepalive_expiry
    )
    monkeypatch.setenv(KEEPALIVE_EXPIRY_ENV, "45")
    assert defaults.default_limits().keepalive_expiry == 45.0


# --- the transport ----------------------------------------------------------


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
@pytest.mark.parametrize(
    "env,expected", [(None, DEFAULT_CONNECT_RETRIES), ("4", 4)], ids=["default", "env"]
)
def test_transport_retries_connection_establishment(
    monkeypatch: pytest.MonkeyPatch, env: str | None, expected: int, defaults: Any
) -> None:
    if env is not None:
        monkeypatch.setenv(CONNECT_RETRIES_ENV, env)
    assert pool_of(defaults.default_async_client()._transport)._retries == expected


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_transport_keeps_the_sdk_tcp_keepalive_options(defaults: Any) -> None:
    # Socket options live on the transport, so supplying one drops those the
    # SDK installs and a reaped connection then hangs to the read deadline
    # instead of being surfaced by the kernel.
    pool = pool_of(defaults.default_async_client()._transport)
    sdk_pool = pool_of(anthropic.DefaultAsyncHttpxClient()._transport)
    assert sorted(pool._socket_options) == sorted(sdk_pool._socket_options)
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, True) in pool._socket_options


@pytest.mark.parametrize("defaults,httpx_mod", FLAVORS)
def test_a_caller_transport_is_left_alone(defaults: Any, httpx_mod: Any) -> None:
    supplied = httpx_mod.AsyncHTTPTransport()
    assert defaults.default_async_client(transport=supplied)._transport is supplied


@pytest.mark.parametrize("defaults,httpx_mod", FLAVORS)
async def test_a_caller_request_hook_still_runs(defaults: Any, httpx_mod: Any) -> None:
    seen: list[str] = []

    async def caller_hook(request: httpx.Request) -> None:
        seen.append("caller")

    client = defaults.default_async_client(
        transport=httpx_mod.MockTransport(lambda request: httpx_mod.Response(200)),
        event_hooks={"request": [caller_hook]},
    )
    await client.get("https://example.invalid")
    assert seen == ["caller"]


# --- event loops ------------------------------------------------------------


class _KeepAliveHandler(BaseHTTPRequestHandler):
    # HTTP/1.1 so the server holds the connection open and the client pools it;
    # a 1.0 response would be closed after every request and hide the bug.
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def keepalive_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# These drive `anyio.run` themselves so that each request's loop is explicit;
# they are synchronous tests, so the --runtrio invocation skips them.


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_a_pooled_connection_is_not_reused_on_a_new_event_loop(
    keepalive_server: str, defaults: Any
) -> None:
    # A memoized model spans eval() calls, each of which runs its own loop; the
    # keep-alive connection the first loop left in the pool must not be handed
    # to the second, where touching it raises "Event loop is closed".
    client = defaults.default_async_client()
    transports: list[Any] = []

    async def request() -> None:
        response = await client.get(keepalive_server)
        assert response.status_code == 200
        transports.append(client._transport.current())

    anyio.run(request)
    anyio.run(request)
    assert transports[0] is not transports[1]


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_trio_shares_one_transport_across_runs(
    keepalive_server: str, defaults: Any
) -> None:
    # trio sockets belong to no run, so a pooled connection is safe to reuse
    # and the per-loop split is deliberately not applied.
    client = defaults.default_async_client()
    transports: list[Any] = []

    async def request() -> None:
        response = await client.get(keepalive_server)
        assert response.status_code == 200
        transports.append(client._transport.current())

    anyio.run(request, backend="trio")
    anyio.run(request, backend="trio")
    assert transports[0] is transports[1]


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_a_client_closes_on_the_loop_that_used_it(
    keepalive_server: str, defaults: Any
) -> None:
    client = defaults.default_async_client()

    async def request_then_close() -> None:
        await client.get(keepalive_server)
        transport = client._transport.current()
        await client.aclose()
        assert pool_of(transport).connections == []

    anyio.run(request_then_close)
    assert client.is_closed


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_a_client_closes_on_a_loop_that_never_used_it(
    keepalive_server: str, defaults: Any
) -> None:
    # `aclose()` after the loop that opened the connections is gone: the only
    # transport that can be closed is the current loop's, and there is none.
    client = defaults.default_async_client()

    async def request() -> None:
        await client.get(keepalive_server)

    anyio.run(request)
    anyio.run(client.aclose)
    assert client.is_closed


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_an_explicit_proxy_is_loop_scoped_too(
    keepalive_server: str, defaults: Any
) -> None:
    # httpx builds the mount for `proxy=` itself, so without ours every request
    # would bypass the scoped transport. The keep-alive server stands in for a
    # forward proxy: it answers the absolute-URI request the client sends one.
    client = defaults.default_async_client(proxy=keepalive_server, trust_env=False)
    mounts = [t for t in client._mounts.values() if t is not None]
    assert len(mounts) == 1
    transports: list[Any] = []

    async def request() -> None:
        response = await client.get("http://upstream.invalid/")
        assert response.status_code == 200
        transports.append(mounts[0].current())

    anyio.run(request)
    anyio.run(request)
    assert transports[0] is not transports[1]


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_closing_on_asyncio_releases_a_trio_transport(
    keepalive_server: str, defaults: Any
) -> None:
    # "Drop the rest" includes the shared trio pool: a model used under trio
    # and closed under asyncio must not keep its idle connection reachable.
    client = defaults.default_async_client()
    released: list[weakref.ref[Any]] = []

    async def request() -> None:
        await client.get(keepalive_server)
        released.append(weakref.ref(client._transport.current()))

    anyio.run(request, backend="trio")
    anyio.run(client.aclose)
    gc.collect()
    assert released[0]() is None


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_threads_pruning_the_same_closed_loop_do_not_collide(
    monkeypatch: pytest.MonkeyPatch, keepalive_server: str, defaults: Any
) -> None:
    # Two threads whose loops first use the client at the same time both find
    # the earlier loop closed and prune it; without the lock the second delete
    # raised KeyError. Gating that loop's `is_closed` on a barrier holds the
    # first thread inside the prune until the second arrives: on a fixed tree
    # the lock keeps the second out and the barrier times out, on a broken one
    # both get through and collide.
    client = defaults.default_async_client()
    loops: list[asyncio.AbstractEventLoop] = []
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    async def request() -> None:
        loops.append(asyncio.get_running_loop())
        response = await client.get(keepalive_server)
        assert response.status_code == 200

    def run() -> None:
        try:
            anyio.run(request)
        except BaseException as ex:
            errors.append(ex)

    anyio.run(request)

    def gated_is_closed() -> bool:
        try:
            barrier.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        return True

    monkeypatch.setattr(loops[0], "is_closed", gated_is_closed)
    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


async def test_the_floor_hook_survives_httpx_hooks_on_httpx2() -> None:
    import httpx2

    from inspect_ai.model._providers.util.hooks import HttpxHooks

    # A client whose own connect deadline is BELOW the floor, so the hook has
    # something to raise and its absence is observable.
    client = http_defaults_httpx2.default_async_client(
        timeout=httpx2.Timeout(30.0, connect=5.0),
        transport=httpx2.MockTransport(lambda request: httpx2.Response(200)),
    )
    # Appends its own request hook after ours; must not displace it.
    HttpxHooks(client)

    seen: dict[str, float] = {}

    async def record(request: httpx2.Request) -> None:
        seen.update(request.extensions.get("timeout") or {})

    client.event_hooks["request"].append(record)
    await client.get("https://example.invalid")

    assert seen["connect"] == http_defaults_httpx2.DEFAULT_CONNECT_TIMEOUT
    assert seen["read"] == 30.0


# --- TLS --------------------------------------------------------------------


@pytest.fixture
def test_ca() -> trustme.CA:
    return trustme.CA()


@pytest.fixture
def test_ca_file(test_ca: trustme.CA, tmp_path: Path) -> Path:
    path = tmp_path / "ca.pem"
    path.write_bytes(test_ca.cert_pem.bytes())
    return path


@pytest.fixture
def default_cert_loads(
    monkeypatch: pytest.MonkeyPatch, test_ca_file: Path
) -> list[ssl.SSLContext]:
    """Use a test CA as Linux's default trust and count each configuration."""
    monkeypatch.setattr(sys, "platform", "linux")
    for variable in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(variable, raising=False)
    paths = SimpleNamespace(cafile=str(test_ca_file), capath=None)
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    loads: list[ssl.SSLContext] = []

    def load_test_certificates(context: ssl.SSLContext) -> None:
        loads.append(context)
        context.load_verify_locations(cafile=paths.cafile)

    monkeypatch.setattr(
        ssl.SSLContext, "set_default_verify_paths", load_test_certificates
    )
    return loads


def tls_handshake(
    client_context: ssl.SSLContext,
    server_context: ssl.SSLContext,
    hostname: str = "localhost",
) -> None:
    """Complete a real TLS handshake offline, without connection timing races."""
    client_in, client_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(client_in, client_out, server_hostname=hostname)
    server = server_context.wrap_bio(server_in, server_out, server_side=True)
    for _ in range(10):
        completed = 0
        for connection, outgoing, incoming in (
            (client, client_out, server_in),
            (server, server_out, client_in),
        ):
            try:
                connection.do_handshake()
                completed += 1
            except ssl.SSLWantReadError:
                pass
            incoming.write(outgoing.read())
        if completed == 2:
            return
    pytest.fail("TLS handshake did not finish")


@pytest.mark.parametrize("trust_env", [True, False])
def test_tls_connections_load_default_certificates_only_once(
    default_cert_loads: list[ssl.SSLContext], test_ca: trustme.CA, trust_env: bool
) -> None:
    kwargs = http_defaults_httpx2.default_client_kwargs(trust_env=trust_env)
    context = pool_of(kwargs["transport"])._ssl_context
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    test_ca.issue_cert("localhost").configure_cert(server)

    for _ in range(20):
        tls_handshake(context, server)

    assert len(default_cert_loads) == 1
    assert default_cert_loads[0] is context
    assert kwargs["verify"] is context
    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize(
    "trusted,hostname",
    [(True, "wrong-host.invalid"), (False, "localhost")],
    ids=["wrong-hostname", "untrusted-certificate"],
)
def test_default_tls_rejects_invalid_certificates(
    default_cert_loads: list[ssl.SSLContext],
    test_ca: trustme.CA,
    trusted: bool,
    hostname: str,
) -> None:
    kwargs = http_defaults_httpx2.default_client_kwargs()
    context = pool_of(kwargs["transport"])._ssl_context
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca = test_ca if trusted else trustme.CA()
    ca.issue_cert("localhost").configure_cert(server)
    with pytest.raises(ssl.SSLCertVerificationError):
        tls_handshake(context, server, hostname)


@pytest.mark.parametrize("override", ["disabled", "context", "file"])
def test_explicit_verification_settings_are_preserved(
    default_cert_loads: list[ssl.SSLContext], test_ca_file: Path, override: str
) -> None:
    verify: ssl.SSLContext | str | bool
    if override == "disabled":
        verify = False
    elif override == "context":
        verify = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    else:
        verify = str(test_ca_file)
    kwargs = http_defaults_httpx2.default_client_kwargs(verify=verify)
    context = pool_of(kwargs["transport"])._ssl_context
    assert kwargs["verify"] is verify
    assert default_cert_loads == []
    if isinstance(verify, ssl.SSLContext):
        assert context is verify
    else:
        assert context.check_hostname is (verify is not False)


@pytest.mark.parametrize("variable", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_certificate_environment_keeps_httpx2_selection(
    monkeypatch: pytest.MonkeyPatch,
    default_cert_loads: list[ssl.SSLContext],
    variable: str,
) -> None:
    monkeypatch.setenv(variable, "/custom/trust")
    assert http_defaults_httpx2._default_ssl_context() is None
    assert default_cert_loads == []


@pytest.mark.parametrize("backend", ["darwin", "win32", "injected"])
def test_other_tls_backends_keep_httpx2_selection(
    monkeypatch: pytest.MonkeyPatch,
    default_cert_loads: list[ssl.SSLContext],
    backend: str,
) -> None:
    if backend == "injected":
        monkeypatch.setattr(ssl.SSLContext, "__module__", "custom_ssl")
    else:
        monkeypatch.setattr(sys, "platform", backend)
    assert http_defaults_httpx2._default_ssl_context() is None
    assert default_cert_loads == []


def test_unavailable_default_paths_keep_httpx2_selection(
    monkeypatch: pytest.MonkeyPatch, default_cert_loads: list[ssl.SSLContext]
) -> None:
    paths = SimpleNamespace(cafile=None, capath=None)
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    assert http_defaults_httpx2._default_ssl_context() is None
    assert default_cert_loads == []


def test_caller_transport_does_not_load_default_certificates(
    default_cert_loads: list[ssl.SSLContext],
) -> None:
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200))
    kwargs = http_defaults_httpx2.default_client_kwargs(transport=transport)
    assert kwargs["transport"] is transport
    assert "verify" not in kwargs
    assert default_cert_loads == []


@pytest.mark.parametrize("filename", [None, "certificate.pem", "012abcDE.0"])
def test_certificate_directory_requires_a_hashed_certificate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    default_cert_loads: list[ssl.SSLContext],
    filename: str | None,
) -> None:
    if filename is not None:
        (tmp_path / filename).touch()
    paths = SimpleNamespace(cafile=None, capath=str(tmp_path))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    assert (http_defaults_httpx2._default_ssl_context() is not None) is (
        filename == "012abcDE.0"
    )


# --- proxies ----------------------------------------------------------------


@pytest.mark.parametrize("source", ["environment", "argument"])
@pytest.mark.parametrize("verify", [True, False])
def test_https_proxies_use_separate_verified_tls_contexts(
    monkeypatch: pytest.MonkeyPatch,
    default_cert_loads: list[ssl.SSLContext],
    source: str,
    verify: bool,
) -> None:
    url = "https://proxy.example:3128"
    if source == "environment":
        monkeypatch.setenv("HTTPS_PROXY", url)
    client = http_defaults_httpx2.default_async_client(
        verify=verify, **({"proxy": url} if source == "argument" else {})
    )
    pool = next(pool_of(t) for t in client._mounts.values() if t is not None)
    assert pool._ssl_context.check_hostname is verify
    proxy_context = pool._proxy_ssl_context
    assert proxy_context is not pool._ssl_context
    assert proxy_context.check_hostname
    assert proxy_context.verify_mode == ssl.CERT_REQUIRED
    assert proxy_context in default_cert_loads


@pytest.mark.parametrize("custom_context", [True, False])
def test_proxy_defaults_preserve_credentials_and_supplied_contexts(
    default_cert_loads: list[ssl.SSLContext], custom_context: bool
) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT) if custom_context else None
    proxy = httpx2.Proxy(
        "https://proxy.example:3128",
        ssl_context=context,
        auth=("username", "password"),
        headers={"X-Proxy-Header": "value"},
    )
    kwargs = http_defaults_httpx2.default_client_kwargs(proxy=proxy)
    assert "proxy" not in kwargs
    pool = pool_of(kwargs["mounts"]["all://"])
    assert pool._proxy_url == httpcore2.URL(str(proxy.url))
    headers = {name.lower(): value for name, value in pool._proxy_headers}
    assert headers[b"x-proxy-header"] == b"value"
    assert headers[b"proxy-authorization"].startswith(b"Basic ")
    assert proxy.ssl_context is context
    if custom_context:
        assert pool._proxy_ssl_context is context
    else:
        assert pool._proxy_ssl_context in default_cert_loads


@pytest.mark.parametrize("defaults,httpx_mod", FLAVORS)
def test_an_explicit_proxy_object_keeps_its_settings(
    defaults: Any, httpx_mod: Any
) -> None:
    # The mount for `proxy=` is built here now, so the object form (the only
    # way to pass proxy credentials or headers) must survive untouched.
    proxy = httpx_mod.Proxy(
        "http://proxy.example:3128",
        auth=("username", "password"),
        headers={"X-Proxy-Header": "value"},
    )
    client = defaults.default_async_client(proxy=proxy, trust_env=False)
    mounts = [t for t in client._mounts.values() if t is not None]
    assert len(mounts) == 1
    pool = pool_of(mounts[0])
    assert pool._proxy_url.host == b"proxy.example"
    headers = {name.lower(): value for name, value in pool._proxy_headers}
    assert headers[b"x-proxy-header"] == b"value"
    assert headers[b"proxy-authorization"].startswith(b"Basic ")


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
@pytest.mark.parametrize(
    "var,proxied",
    [
        ("HTTPS_PROXY", True),
        ("Https_Proxy", True),
        ("https_proxy", True),
        ("FTP_PROXY", False),
    ],
)
def test_a_proxy_variable_is_mounted_for_every_spelling(
    monkeypatch: pytest.MonkeyPatch,
    var: str,
    proxied: bool,
    defaults: Any,
) -> None:
    # httpx matches `<scheme>_proxy` case-insensitively but mounts only
    # http/https/all, so an ftp proxy must not produce a mount.
    monkeypatch.setenv(var, "http://proxy.example:3128")
    assert bool(defaults.default_async_client()._mounts) is proxied


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_a_proxy_mount_keeps_the_keepalive_options(
    monkeypatch: pytest.MonkeyPatch, defaults: Any
) -> None:
    # Supplying a transport turns off httpx's proxy discovery. Rebuilding the
    # mounts is what stops a proxied deployment from silently losing the kernel
    # keepalive probes, which is what the SDK's own client would have carried.
    # httpx's proxy pool takes no `retries`, so the connect retry is genuinely
    # unavailable behind a proxy.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    client = defaults.default_async_client()
    mounted = [t for t in client._mounts.values() if t is not None]
    assert mounted, "expected a proxy mount"
    for transport in mounted:
        pool = pool_of(transport)
        assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, True) in pool._socket_options
    assert pool_of(client._transport)._retries == DEFAULT_CONNECT_RETRIES


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_no_proxy_excludes_a_host(
    monkeypatch: pytest.MonkeyPatch, defaults: Any
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "localhost")
    mounts = defaults.default_async_client()._mounts
    assert any(
        transport is None and "localhost" in pattern.pattern
        for pattern, transport in mounts.items()
    )


@pytest.mark.parametrize("defaults", DEFAULT_MODULES)
def test_trust_env_false_disables_proxy_mounts(
    monkeypatch: pytest.MonkeyPatch, defaults: Any
) -> None:
    # httpx itself gates environment proxy discovery on `trust_env`
    # (`allow_env_proxies = trust_env and transport is None`); rebuilding the
    # mounts unconditionally would silently ignore a caller's opt-out.
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    assert defaults.default_async_client()._mounts
    assert defaults.default_async_client(trust_env=False)._mounts == {}


def test_openai_sdk_client_takes_our_proxy_mounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # DefaultAsyncHttpxClient may build proxy mounts of its own, which ours
    # would replace wholesale.
    from openai import DefaultAsyncHttpxClient

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    bare = DefaultAsyncHttpxClient()
    ours = DefaultAsyncHttpxClient(**http_defaults_httpx2.default_client_kwargs())

    # If the SDK builds its own mounts, ours must not lose any of its keys.
    assert {k.pattern for k in bare._mounts} <= {k.pattern for k in ours._mounts}
    mounted = [t for t in ours._mounts.values() if t is not None]
    assert mounted, "expected a proxy mount"
    for transport in mounted:
        pool = pool_of(transport)
        assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, True) in pool._socket_options


def test_openai_sdk_client_respects_explicit_arguments() -> None:
    import httpx2
    from openai import DefaultAsyncHttpxClient

    client = DefaultAsyncHttpxClient(
        **http_defaults_httpx2.default_client_kwargs(
            timeout=httpx2.Timeout(timeout=1.0, connect=2.0)
        )
    )
    assert client.timeout.connect == 2.0


# --- the connect floor ------------------------------------------------------


@pytest.mark.parametrize("defaults,httpx_mod", FLAVORS)
@pytest.mark.parametrize(
    "connect,expected",
    [
        (5.0, DEFAULT_CONNECT_TIMEOUT),
        (DEFAULT_CONNECT_TIMEOUT, DEFAULT_CONNECT_TIMEOUT),
        (900.0, 900.0),
        (None, None),
    ],
    ids=["raised", "unchanged", "longer-kept", "no-deadline-kept"],
)
async def test_the_floor_only_ever_raises_the_connect_deadline(
    connect: float | None, expected: float | None, defaults: Any, httpx_mod: Any
) -> None:
    request = httpx_mod.Request(
        "POST",
        "https://example.invalid",
        extensions={"timeout": {"connect": connect, "read": 30.0}},
    )
    await defaults._floor_connect_timeout(request)
    assert request.extensions["timeout"] == {"connect": expected, "read": 30.0}


_CHAT_COMPLETION = {
    "id": "x",
    "object": "chat.completion",
    "created": 0,
    "model": "m",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hi"},
            "finish_reason": "stop",
        }
    ],
}


def capture_timeout(
    client: Any, payload: dict[str, Any], httpx_mod: Any = httpx
) -> dict[str, float]:
    """Swap in a mock transport and record the deadlines it is handed.

    The client's own `timeout` reads correct even when a connect deadline has
    collapsed, so it is the wrong thing to assert on. Event hooks are client
    level, so they still run. `httpx_mod` must match the client's flavor: a
    mock from the other flavor fails inside the client.
    """
    seen: dict[str, float] = {}

    def handler(request: Any) -> Any:
        seen.update(request.extensions.get("timeout") or {})
        return httpx_mod.Response(200, json=payload)

    client._transport = httpx_mod.MockTransport(handler)
    return seen


async def transport_timeout(api: Any) -> dict[str, float]:
    seen = capture_timeout(api.client._client, _CHAT_COMPLETION, httpx2)
    await api.client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": "hi"}]
    )
    return seen


@pytest.mark.parametrize(
    "api_factory",
    [openai_api, openai_compatible_api],
    ids=["openai", "openai-compatible"],
)
async def test_a_scalar_client_timeout_does_not_shorten_the_connect_deadline(
    api_factory: Any,
) -> None:
    # The SDK stamps client_timeout into every request as a bare float, which
    # httpx expands to all four deadlines, so without the floor an overall
    # budget silently becomes the connect deadline.
    seen = await transport_timeout(api_factory(client_timeout=30.0))
    assert seen["connect"] == DEFAULT_CONNECT_TIMEOUT
    assert seen["read"] == 30.0


@pytest.mark.parametrize(
    "api_factory",
    [openai_api, openai_compatible_api],
    ids=["openai", "openai-compatible"],
)
async def test_default_connect_deadline_reaches_the_transport(
    api_factory: Any,
) -> None:
    assert (await transport_timeout(api_factory()))["connect"] == (
        DEFAULT_CONNECT_TIMEOUT
    )


@pytest.mark.parametrize(
    "api_factory",
    [openai_api, openai_compatible_api],
    ids=["openai", "openai-compatible"],
)
async def test_default_read_deadline_is_raised(api_factory: Any) -> None:
    seen = await transport_timeout(api_factory())
    assert seen["read"] == DEFAULT_OPENAI_REQUEST_TIMEOUT
    assert seen["write"] == 600.0
    assert seen["pool"] == 600.0


@pytest.mark.parametrize(
    "api_factory",
    [openai_api, openai_compatible_api],
    ids=["openai", "openai-compatible"],
)
async def test_request_timeout_env_wins(
    api_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REQUEST_TIMEOUT_ENV, "42")
    assert (await transport_timeout(api_factory()))["read"] == 42.0


@pytest.mark.parametrize(
    "api_factory",
    [openai_api, openai_compatible_api],
    ids=["openai", "openai-compatible"],
)
async def test_timeout_model_arg_wins(api_factory: Any) -> None:
    seen = await transport_timeout(api_factory(timeout=42.0))
    assert seen["read"] == 42.0
    assert seen["connect"] == DEFAULT_CONNECT_TIMEOUT


@pytest.mark.parametrize(
    "service_tier,expected_timeout,expected_read,expected_connect,expected_sdk_timeout",
    [
        (None, None, DEFAULT_OPENAI_REQUEST_TIMEOUT, DEFAULT_CONNECT_TIMEOUT, 600.0),
        ("flex", 900.0, 900.0, 900.0, 900.0),
    ],
    ids=["default", "flex"],
)
async def test_zero_client_timeout_is_treated_as_unset(
    service_tier: str | None,
    expected_timeout: float | None,
    expected_read: float,
    expected_connect: float,
    expected_sdk_timeout: float,
) -> None:
    api = openai_api(client_timeout=0, service_tier=service_tier)
    assert api.client_timeout == expected_timeout
    seen = await transport_timeout(api)
    assert seen["read"] == expected_read
    assert seen["connect"] == expected_connect
    assert seen["write"] == expected_sdk_timeout
    assert seen["pool"] == expected_sdk_timeout


@pytest.mark.parametrize(
    "value", [0, -1, True, "not-a-number", float("nan"), float("inf")]
)
def test_invalid_timeout_model_arg_is_rejected(value: Any) -> None:
    with pytest.raises(ValueError, match="positive number"):
        openai_api(timeout=value)


async def test_a_longer_connect_deadline_is_left_alone() -> None:
    # service_tier="flex" sets a 900s budget with no user flag; the floor only
    # ever raises, so a deployment that wants a long deadline keeps it.
    seen = await transport_timeout(openai_api(service_tier="flex"))
    assert seen["read"] == 900.0
    assert seen["connect"] == 900.0


async def test_invalid_request_timeout_env_uses_openai_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(REQUEST_TIMEOUT_ENV, "not-a-number")
    assert (await transport_timeout(openai_api()))["read"] == (
        DEFAULT_OPENAI_REQUEST_TIMEOUT
    )


# --- providers --------------------------------------------------------------


_MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "m",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


async def anthropic_transport_timeout(api: AnthropicAPI) -> dict[str, float]:
    seen = capture_timeout(api.client._client, _MESSAGE, httpx2)
    await api.client.messages.create(
        model="m", max_tokens=1, messages=[{"role": "user", "content": "hi"}]
    )
    return seen


_STREAM_EVENTS: list[dict[str, Any]] = [
    {"type": "message_start", "message": {**_MESSAGE, "content": []}},
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "hi"},
    },
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 1},
    },
    {"type": "message_stop"},
]
_STREAM = "".join(
    f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in _STREAM_EVENTS
)


async def anthropic_generate_timeout(
    api: AnthropicAPI, *, streaming: bool, max_tokens: int = 1024
) -> dict[str, float]:
    """Deadlines a `generate()` call hands the transport."""
    seen: dict[str, float] = {}

    def handler(request: Any) -> Any:
        seen.update(request.extensions.get("timeout") or {})
        if json.loads(request.content).get("stream"):
            return httpx2.Response(
                200,
                content=_STREAM.encode(),
                headers={"content-type": "text/event-stream"},
            )
        return httpx2.Response(200, json=_MESSAGE)

    api.client._client._transport = httpx2.MockTransport(handler)
    api.streaming = streaming
    await api.generate(
        input=[ChatMessageUser(content="hi")],
        tools=[],
        tool_choice="none",
        config=GenerateConfig(max_tokens=max_tokens),
    )
    return seen


class TestAnthropicDefaults:
    def test_client_gets_the_defaults(self) -> None:
        client = anthropic_api().client
        pool = pool_of(client._client._transport)
        assert pool._max_keepalive_connections == DEFAULT_POOL_CONNECTIONS
        assert pool._retries == DEFAULT_CONNECT_RETRIES

    async def test_a_caller_timeout_keeps_the_connect_floor(self) -> None:
        # The caller's budget is theirs, but it must not drag the connect
        # deadline down with it — the failure this module exists to fix.
        seen = await anthropic_transport_timeout(anthropic_api(timeout=3.0))
        assert seen["read"] == 3.0
        assert seen["connect"] == DEFAULT_CONNECT_TIMEOUT

    def test_caller_http_client_wins(self) -> None:
        supplied = httpx2.AsyncClient()
        assert anthropic_api(http_client=supplied).client._client is supplied

    async def test_the_sdk_long_request_guard_still_fires(self) -> None:
        # The SDK runs this check only while `client.timeout` is its own
        # DEFAULT_TIMEOUT. Substituting an equivalent timeout would turn an
        # immediate ValueError into a request that stalls to the read deadline
        # and then retries — the failure this module exists to remove.
        api = anthropic_api()
        # The guard fires before any request, so this transport should never be
        # reached — it is here so a regression fails offline instead of calling
        # the live API.
        capture_timeout(api.client._client, _MESSAGE, httpx2)
        with pytest.raises(ValueError, match="Streaming is required"):
            await api.client.messages.create(
                model="m",
                max_tokens=100_000,
                messages=[{"role": "user", "content": "hi"}],
            )

    def test_an_operator_budget_still_reaches_the_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Overriding the budget necessarily gives up the SDK guard above; the
        # operator asked for it, so their value must win.
        monkeypatch.setenv(REQUEST_TIMEOUT_ENV, "123")
        assert timeout_of(anthropic_api().client).read == 123.0

    @pytest.mark.parametrize("streaming", [False, True])
    async def test_generate_gets_the_long_budget(self, streaming: bool) -> None:
        # A non-streaming response (or a stream behind a buffering proxy)
        # sends nothing until it is complete, so a long input outlasts the
        # 10 minute default on every retry.
        seen = await anthropic_generate_timeout(anthropic_api(), streaming=streaming)
        assert seen["read"] == ANTHROPIC_GENERATE_TIMEOUT
        assert seen["connect"] == DEFAULT_CONNECT_TIMEOUT

    @pytest.mark.parametrize("streaming", [False, True])
    @pytest.mark.parametrize(
        "model_args, env, expected",
        [
            ({"timeout": 42.0}, None, 42.0),
            ({}, "123", 123.0),
            # Equal to the SDK default, so the client keeps its DEFAULT_TIMEOUT
            # object; the operator still asked for 600s.
            ({}, "600", 600.0),
            ({"timeout": 600.0}, None, 600.0),
        ],
        ids=["model-arg", "env", "env-equal-to-sdk-default", "model-arg-600"],
    )
    async def test_generate_keeps_a_caller_budget(
        self,
        monkeypatch: pytest.MonkeyPatch,
        streaming: bool,
        model_args: dict[str, Any],
        env: str | None,
        expected: float,
    ) -> None:
        if env is not None:
            monkeypatch.setenv(REQUEST_TIMEOUT_ENV, env)
        seen = await anthropic_generate_timeout(
            anthropic_api(**model_args), streaming=streaming
        )
        assert seen["read"] == expected

    async def test_generate_raises_only_the_read_deadline(self) -> None:
        seen = await anthropic_generate_timeout(anthropic_api(), streaming=True)
        assert seen["write"] == anthropic.DEFAULT_TIMEOUT.write
        assert seen["pool"] == anthropic.DEFAULT_TIMEOUT.pool

    async def test_non_streaming_generate_keeps_the_sdk_long_request_guard(
        self,
    ) -> None:
        # With an explicit timeout the SDK skips this check, and a request
        # whose output can outlast any read deadline would retry forever.
        with pytest.raises(ValueError, match="Streaming is required"):
            await anthropic_generate_timeout(
                anthropic_api(), streaming=False, max_tokens=64_000
            )

    def test_skipped_when_sdk_is_not_httpx_based(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The SDK's own default timeout is our flavor sentinel: if anthropic
        # ever moves off httpx2, it would reject the httpx2 objects we build,
        # which is exactly how openai 3.0 broke every OpenAI-compatible request.
        sdk_default = anthropic.DEFAULT_TIMEOUT
        monkeypatch.setattr(anthropic, "DEFAULT_TIMEOUT", object())
        assert timeout_of(anthropic_api().client).connect == sdk_default.connect


class TestAnthropicClientLifetime:
    """`aclose()` + `initialize()` is the rebuild path of `refresh_credentials()`."""

    async def test_reinitialize_rebuilds_our_closed_client(self) -> None:
        # Reusing a closed client fails every later request with
        # APIConnectionError — the error class these defaults exist to remove,
        # and one inspect treats as transient, so the model retries forever.
        api = anthropic_api()
        first = api.client._client
        await api.aclose()
        assert first.is_closed

        api.initialize()
        second = api.client._client
        assert second is not first
        assert not second.is_closed
        assert second.timeout.connect == DEFAULT_CONNECT_TIMEOUT

    async def test_reinitialize_never_replaces_a_caller_client(self) -> None:
        # Only that we leave it alone. The SDK closes a caller-supplied client
        # on `aclose()` and the caller owns rebuilding it; that predates this
        # module, so do not read this as the client still being usable.
        supplied = httpx2.AsyncClient()
        api = anthropic_api(http_client=supplied)
        await api.aclose()
        api.initialize()
        assert api.client._client is supplied


class GroqSettings(NamedTuple):
    connect: float | None
    read: float | None
    max_connections: int | None
    max_keepalive: int | None
    keepalive_expiry: float | None
    retries: int
    socket_options: Any


def groq_settings(**model_args: Any) -> GroqSettings:
    api = GroqAPI(
        model_name="llama-3.3-70b-versatile", api_key="gsk-test", **model_args
    )
    timeout = timeout_of(api.client)
    pool = pool_of(api.client._client._transport)
    return GroqSettings(
        connect=timeout.connect,
        read=timeout.read,
        max_connections=pool._max_connections,
        max_keepalive=pool._max_keepalive_connections,
        keepalive_expiry=pool._keepalive_expiry,
        retries=pool._retries,
        socket_options=pool._socket_options,
    )


class TestGroqDefaults:
    """Groq supplies its own client, so it needs the defaults applied by hand."""

    def test_connect_deadline_is_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Use a value distinct from groq's own 60s read budget: otherwise
        # `connect == 60` is equally satisfied by connect merely inheriting it.
        monkeypatch.setenv(CONNECT_TIMEOUT_ENV, "77")
        settings = groq_settings()
        assert settings.connect == 77.0
        assert settings.read == groq.DEFAULT_TIMEOUT.read
        assert settings.retries == DEFAULT_CONNECT_RETRIES
        assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, True) in (
            settings.socket_options
        )

    def test_provider_defaults_are_kept(self) -> None:
        # Widening the read budget would take a stalled response from ~3 to ~30
        # minutes, since the SDK retries twice and groq honours no inspect
        # timeout; the uncapped pool is likewise deliberate.
        settings = groq_settings()
        assert settings.read == groq.DEFAULT_TIMEOUT.read
        assert settings.max_connections is not None
        assert settings.max_connections > DEFAULT_POOL_CONNECTIONS

    @pytest.mark.parametrize(
        "var,value,setting,expected",
        [
            (REQUEST_TIMEOUT_ENV, "123", "read", 123.0),
            (KEEPALIVE_EXPIRY_ENV, "42", "keepalive_expiry", 42.0),
            (POOL_CONNECTIONS_ENV, "200", "max_connections", 200),
            (POOL_CONNECTIONS_ENV, "200", "max_keepalive", 200),
        ],
    )
    def test_an_operator_override_beats_a_provider_default(
        self,
        monkeypatch: pytest.MonkeyPatch,
        var: str,
        value: str,
        setting: str,
        expected: float,
    ) -> None:
        # Those defaults are a starting point, not a refusal to be configured,
        # and this is the provider most likely to exhaust a descriptor limit.
        monkeypatch.setenv(var, value)
        assert getattr(groq_settings(), setting) == expected

    def test_caller_http_client_wins(self) -> None:
        supplied = httpx.AsyncClient()
        api = GroqAPI(model_name="m", api_key="gsk-test", http_client=supplied)
        assert api.client._client is supplied


def test_mistral_gets_the_defaults() -> None:
    # The SDK client it replaces applies a flat 5s to every phase.
    from inspect_ai.model._providers.mistral import MistralAPI

    api = MistralAPI(model_name="mistral-large-latest", api_key="test")
    client = api._http_default_args()["async_client"]
    assert client.timeout.connect == DEFAULT_CONNECT_TIMEOUT
    pool = pool_of(client._transport)
    assert pool._retries == DEFAULT_CONNECT_RETRIES
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, True) in pool._socket_options


def test_mistral_caller_async_client_wins() -> None:
    from inspect_ai.model._providers.mistral import MistralAPI

    supplied = httpx.AsyncClient()
    api = MistralAPI(
        model_name="mistral-large-latest", api_key="test", async_client=supplied
    )
    assert api._http_default_args()["async_client"] is supplied


def test_google_uses_the_defaults_on_its_httpx_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Google reaches httpx only under trio, and CI never passes --runtrio, so
    # drive the branch directly rather than depending on the live backend.
    #
    # Only transport-level settings apply: google stamps its own scalar timeout
    # (3600s by default) onto every request, so the connect floor never binds
    # and the client's own timeout never reaches the wire.
    monkeypatch.setattr(_async_backend, "current_async_backend", lambda: "trio")
    client = google_api().model_client()._api_client._async_httpx_client
    assert client is not None
    pool = pool_of(client._transport)
    assert pool._retries == DEFAULT_CONNECT_RETRIES
    assert (socket.SOL_SOCKET, socket.SO_KEEPALIVE, True) in pool._socket_options


@skip_if_trio
async def test_google_leaves_its_aiohttp_path_alone() -> None:
    # Deliberately uncovered: that path sets no connect deadline at all, so
    # there is none there for a blocked loop to outlast. Drives model_client()
    # under the real (unmocked) asyncio backend: our defaults only apply under
    # trio, so the SDK's own default httpx client — recognisable by its
    # retries, which it never sets — must be the one that comes back.
    client = google_api().model_client()._api_client._async_httpx_client
    assert client is not None
    assert pool_of(client._transport)._retries == 0
