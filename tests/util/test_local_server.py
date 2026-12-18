import io
import itertools
import json
import logging
import secrets
import socket
import subprocess
import time
from typing import Any, cast

import httpx
import pytest

from inspect_ai._util import local_server
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.local_server import _server_arg_to_cli_key


def test_server_arg_to_cli_key_converts_top_level_underscores() -> None:
    assert _server_arg_to_cli_key("tensor_parallel_size") == "tensor-parallel-size"


def test_server_arg_to_cli_key_preserves_dotted_nested_underscores() -> None:
    assert (
        _server_arg_to_cli_key("speculative_config.num_speculative_tokens")
        == "speculative-config.num_speculative_tokens"
    )


def test_server_arg_to_cli_key_preserves_multiple_nested_segments() -> None:
    assert (
        _server_arg_to_cli_key("speculative_config.draft_model.num_speculative_tokens")
        == "speculative-config.draft_model.num_speculative_tokens"
    )


SECRET = "sk-very-secret-value"


class _FakeProcess:
    pid = 12345

    def __init__(
        self,
        returncode: int | None = None,
        stdout: io.StringIO | None = None,
        stderr: io.StringIO | None = None,
    ) -> None:
        self._returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def poll(self) -> int | None:
        return self._returncode


def _start_with_mocks(
    monkeypatch: pytest.MonkeyPatch,
    process: _FakeProcess,
    timeout: int | None = None,
    server_args: dict[str, Any] | None = None,
) -> tuple[list[list[str]], str]:
    popen_calls: list[list[str]] = []

    def fake_popen(command: list[str], **kwargs: Any) -> _FakeProcess:
        popen_calls.append(list(command))
        return process

    def fake_get(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    monkeypatch.setattr("httpx.get", fake_get)
    monkeypatch.setattr(local_server, "terminate_process", lambda p: None)
    monkeypatch.setattr("time.sleep", lambda s: None)

    with pytest.raises(RuntimeError) as excinfo:
        local_server.start_local_server(
            ["vllm", "serve", "my-model", "--host", "0.0.0.0", "--api-key", SECRET],
            host="0.0.0.0",
            port=31234,
            api_key=SECRET,
            server_type="vLLM",
            timeout=timeout,
            server_args=server_args,
            env={"CUDA_VISIBLE_DEVICES": "0", "HF_TOKEN": SECRET},
        )
    return popen_calls, str(excinfo.value)


def test_start_failure_does_not_expose_api_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    popen_calls, error = _start_with_mocks(
        monkeypatch, _FakeProcess(returncode=1), server_args={"hf_token": SECRET}
    )

    # the real command still carries the secrets
    assert len(popen_calls) == 1
    assert popen_calls[0].count(SECRET) == 2
    assert "--api-key" in popen_calls[0]

    # but neither the log nor the error does
    assert "Started server with command" in caplog.text
    assert SECRET not in caplog.text
    assert "exited unexpectedly" in error
    assert SECRET not in error
    assert "--api-key ***" in error
    assert "--hf-token ***" in error
    assert "HF_TOKEN=***" in error
    assert "CUDA_VISIBLE_DEVICES=0" in error
    assert "vllm serve my-model" in error


def test_start_timeout_does_not_expose_api_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    # each clock read advances past the timeout
    times = itertools.count(start=0.0, step=100.0)
    monkeypatch.setattr("time.time", lambda: next(times))
    popen_calls, error = _start_with_mocks(
        monkeypatch, _FakeProcess(returncode=None), timeout=10
    )

    assert SECRET in popen_calls[0]
    assert "did not become ready" in error
    assert "--api-key ***" in error
    assert SECRET not in error
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "command,expected",
    [
        (["serve", "--api-key", "abc"], ["serve", "--api-key", "***"]),
        (["serve", "--api-key=abc"], ["serve", "--api-key=***"]),
        (["serve", "--hf-token", "abc"], ["serve", "--hf-token", "***"]),
        (["serve", "--admin_password", "abc"], ["serve", "--admin_password", "***"]),
        (["serve", "--client.secret=abc"], ["serve", "--client.secret=***"]),
        # unrelated flags are untouched
        (
            ["serve", "--max-num-batched-tokens", "8192", "--port", "1"],
            ["serve", "--max-num-batched-tokens", "8192", "--port", "1"],
        ),
        (["serve", "--ssl-keyfile", "k.pem"], ["serve", "--ssl-keyfile", "k.pem"]),
        # a valueless secret-named flag does not hide the next flag
        (["serve", "--api-key", "--port", "1"], ["serve", "--api-key", "--port", "1"]),
    ],
)
def test_redact_command(command: list[str], expected: list[str]) -> None:
    assert local_server.redact_command(command) == expected


def test_server_output_does_not_expose_api_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    stdout = io.StringIO(f"stdout args: api_key='{SECRET}'\n")
    stderr = io.StringIO(f"stderr non-default args: {{'api_key': '{SECRET}'}}\n")
    process = _FakeProcess(stdout=stdout, stderr=stderr)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: process)

    local_server.execute_shell_command(["vllm", "serve", "m", "--api-key", SECRET])

    # the reader threads close each stream once they reach its end
    deadline = time.monotonic() + 10
    while not (stdout.closed and stderr.closed):
        assert time.monotonic() < deadline
        time.sleep(0.01)

    assert "stdout args" in caplog.text
    assert "stderr non-default args" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "key",
    [
        r"sk-secret\with-backslash",  # long, with a backslash
        "ab\\c",  # short, with a backslash
        'sk-it\'s-"quoted"',  # both quote characters
    ],
)
def test_server_output_does_not_expose_escaped_api_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, key: str
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    # servers log their args as a Python dict, which escapes the key
    printed = str({"api_key": key})
    stdout = io.StringIO(f"stdout non-default args: {printed}\n")
    stderr = io.StringIO(f"stderr non-default args: {printed}\n")
    process = _FakeProcess(stdout=stdout, stderr=stderr)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: process)

    local_server.execute_shell_command(["vllm", "serve", "m", "--api-key", key])

    deadline = time.monotonic() + 10
    while not (stdout.closed and stderr.closed):
        assert time.monotonic() < deadline
        time.sleep(0.01)

    assert "stdout non-default args" in caplog.text
    assert "stderr non-default args" in caplog.text
    for form in (key, repr(key)[1:-1], json.dumps(key)[1:-1]):
        assert form not in caplog.text
    assert caplog.text.count(f"{{'api_key': '{local_server._REDACTED}'}}") == 2


def test_short_secret_masked_only_as_quoted_value() -> None:
    redact = local_server._output_redactor(["test"])
    assert redact("non-default args: {'api_key': 'test'}") == (
        "non-default args: {'api_key': '***'}"
    )
    assert redact('api_key="test"') == 'api_key="***"'
    assert redact("running test suite on latest") == "running test suite on latest"


def test_secret_containing_another_secret_masked_whole() -> None:
    redact = local_server._output_redactor(["abcdefgh", "abcdefghXYZ"])
    assert redact("key abcdefghXYZ") == "key ***"


def test_generated_api_key_masked_in_command_and_output() -> None:
    key = local_server.generate_api_key()
    command = ["vllm", "serve", "m", "--host", "127.0.0.1", "--api-key", key]
    assert key not in local_server.redact_command(command)
    redact = local_server._output_redactor(local_server._command_secrets(command))
    assert redact(f"non-default args: {{'api_key': '{key}'}}") == (
        "non-default args: {'api_key': '***'}"
    )
    assert redact(f"api_key={key}") == "api_key=***"


def test_generated_api_key_is_random_and_not_a_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = {local_server.generate_api_key() for _ in range(100)}
    assert len(keys) == 100
    assert all(len(key) >= 32 for key in keys)

    # a key beginning with "-" would be read by the server as another flag
    tokens = iter(["-starts-with-dash", "--also-a-dash", "valid-key"])
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n: next(tokens))
    assert local_server.generate_api_key() == "valid-key"


def test_launch_binds_loopback_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    reserved: list[str] = []

    def fake_reserve(host: str) -> tuple[int, Any]:
        reserved.append(host)
        return 31234, None

    monkeypatch.setattr(local_server, "reserve_port", fake_reserve)
    monkeypatch.setattr(
        local_server,
        "execute_shell_command",
        lambda command, env=None, secrets=None: _FakeProcess(),
    )

    local_server.launch_server_cmd(["vllm", "serve", "m"])

    assert reserved == ["127.0.0.1"]


def test_env_server_args_log_does_not_expose_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    monkeypatch.setenv(
        "VLLM_DEFAULT_SERVER_ARGS",
        json.dumps({"hf_token": SECRET, "nested": {"api-key": SECRET}, "seed": 7}),
    )
    args = local_server.merge_env_server_args(
        "VLLM_DEFAULT_SERVER_ARGS", {}, logging.getLogger(local_server.__name__)
    )

    # the real args keep the secrets
    assert args["hf_token"] == SECRET
    assert args["nested"]["api-key"] == SECRET
    assert "Loaded server args" in caplog.text
    assert "'seed': 7" in caplog.text
    assert SECRET not in caplog.text


def test_env_server_args_parse_failure_does_not_echo_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    monkeypatch.setenv("SGLANG_DEFAULT_SERVER_ARGS", f"{{hf_token: {SECRET}")
    args = local_server.merge_env_server_args(
        "SGLANG_DEFAULT_SERVER_ARGS", {}, logging.getLogger(local_server.__name__)
    )

    assert args == {}
    assert "Failed to parse SGLANG_DEFAULT_SERVER_ARGS" in caplog.text
    assert SECRET not in caplog.text


def test_secret_note_shown_when_only_env_is_masked() -> None:
    with pytest.raises(RuntimeError) as excinfo:
        local_server.wait_for_server(
            "http://localhost:1",
            cast("subprocess.Popen[str]", _FakeProcess(returncode=1)),
            full_command=["serve", "m"],
            env={"HF_TOKEN": SECRET},
        )
    error = str(excinfo.value)
    assert "HF_TOKEN=***" in error
    assert "Secret values are shown as ***" in error
    assert SECRET not in error


def test_server_output_does_not_expose_a_key_passed_outside_the_command(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    stdout = io.StringIO(f"stdout args: api_key='{SECRET}'\n")
    stderr = io.StringIO(f"stderr non-default args: {{'api_key': '{SECRET}'}}\n")
    process = _FakeProcess(stdout=stdout, stderr=stderr)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: process)

    # the key reaches the server in its environment, so the command lacks it
    local_server.execute_shell_command(
        ["vllm", "serve", "m"], env={"VLLM_API_KEY": SECRET}, secrets=[SECRET]
    )

    deadline = time.monotonic() + 10
    while not (stdout.closed and stderr.closed):
        assert time.monotonic() < deadline
        time.sleep(0.01)

    assert "stdout args" in caplog.text
    assert "stderr non-default args" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize(
    "server_args,remaining,key",
    [
        ({"api_key": "k", "tp": 2}, {"tp": 2}, "k"),
        ({"api-key": "k", "tp": 2}, {"tp": 2}, "k"),
        ({"api_key": "", "api-key": "k"}, {}, "k"),
        ({"api_key": None, "tp": 2}, {"tp": 2}, None),
        ({"tp": 2}, {"tp": 2}, None),
    ],
)
def test_split_api_key_server_arg(
    server_args: dict[str, Any], remaining: dict[str, Any], key: str | None
) -> None:
    original = dict(server_args)
    assert local_server.split_api_key_server_arg(server_args) == (remaining, key)
    assert server_args == original


@pytest.mark.parametrize(
    "host,url_host",
    [
        # one address: used as given (localhost may resolve to another family)
        ("127.0.0.1", "127.0.0.1"),
        ("::1", "[::1]"),
        ("localhost", "localhost"),
        # every interface: loopback of the same family
        ("0.0.0.0", "127.0.0.1"),
        ("::", "[::1]"),
        ("10.1.2.3", "10.1.2.3"),
        ("fd00::5", "[fd00::5]"),
    ],
)
def test_started_server_is_checked_and_called_where_it_listens(
    monkeypatch: pytest.MonkeyPatch, host: str, url_host: str
) -> None:
    requests: list[tuple[str, dict[str, Any]]] = []

    def fake_get(url: str, **kwargs: Any) -> Any:
        requests.append((url, kwargs))
        return httpx.Response(200, request=httpx.Request("GET", url))

    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: _FakeProcess())
    monkeypatch.setattr("httpx.get", fake_get)

    base_url, _, port = local_server.start_local_server(
        ["vllm", "serve", "m", "--host", host], host=host, port=31234, api_key="k"
    )

    assert base_url == f"http://{url_host}:31234/v1"
    # the readiness check goes straight to the server, past any proxy
    assert requests == [
        (
            f"http://{url_host}:31234/v1/models",
            {
                "headers": {"Authorization": "Bearer k"},
                "timeout": 5.0,
                "trust_env": False,
            },
        )
    ]


@pytest.mark.parametrize(
    "key",
    [
        pytest.param(f"{SECRET}\n", id="trailing-newline"),
        pytest.param(f"{SECRET}\r\n", id="trailing-crlf"),
        pytest.param(f" {SECRET}", id="leading-space"),
        pytest.param(f"{SECRET[:4]}\n{SECRET[4:]}", id="inner-newline"),
        pytest.param(f"{SECRET}\x00", id="nul"),
        pytest.param(f"{SECRET}\u2603", id="non-latin-1"),
        pytest.param(f"{SECRET}\u00e9", id="latin-1"),
    ],
)
def test_key_that_cannot_be_a_header_value_stops_before_launch(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, key: str
) -> None:
    # a key read from a file with its trailing newline: the HTTP client
    # rejects the header, and its error and debug log hold the whole value
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    for transport in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection"):
        caplog.set_level(logging.DEBUG, logger=transport)
    launched: list[Any] = []
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: launched.append(a))

    with pytest.raises(PrerequisiteError) as excinfo:
        local_server.start_local_server(
            ["vllm", "serve", "m"], host="127.0.0.1", port=31234, api_key=key
        )

    assert launched == []
    assert SECRET not in str(excinfo.value)
    assert SECRET[:4] not in caplog.text


def test_readiness_check_refuses_a_malformed_key_before_any_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    for transport in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection"):
        caplog.set_level(logging.DEBUG, logger=transport)

    # a listening socket: without the check, the header would be written,
    # rejected and logged by the transport once the connection is made
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with pytest.raises(PrerequisiteError) as excinfo:
            local_server.wait_for_server(
                f"http://127.0.0.1:{port}",
                cast("subprocess.Popen[str]", _FakeProcess()),
                api_key=f"{SECRET}\n",
            )

    assert SECRET not in str(excinfo.value)
    assert SECRET not in caplog.text


def test_readiness_check_log_records_only_the_error_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)

    class _ExitsAfterOnePoll:
        polls = 0

        def poll(self) -> int | None:
            self.polls += 1
            return None if self.polls == 1 else 1

    # a port nothing listens on: the connection error names the address
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    with pytest.raises(RuntimeError, match="exited unexpectedly"):
        local_server.wait_for_server(
            f"http://127.0.0.1:{port}",
            cast("subprocess.Popen[str]", _ExitsAfterOnePoll()),
            api_key="k",
        )

    assert "Server check failed: ConnectError, retrying..." in caplog.text


def _has_ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _has_ipv6_loopback(), reason="no IPv6 loopback")
@pytest.mark.parametrize("host", ["::1", "::"])
def test_a_free_port_is_reserved_on_an_ipv6_bind_address(host: str) -> None:
    port, lock_socket = local_server.reserve_port(host)
    try:
        assert lock_socket.family == socket.AF_INET6
        assert port > 0
    finally:
        local_server.release_port(lock_socket)


def test_a_free_port_is_reserved_on_an_ipv4_bind_address() -> None:
    port, lock_socket = local_server.reserve_port("127.0.0.1")
    try:
        assert lock_socket.family == socket.AF_INET
        assert port > 0
    finally:
        local_server.release_port(lock_socket)


def test_start_failure_masks_a_key_given_as_one_flag_shaped_argument(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=local_server.__name__)
    flag_shaped = f"--{SECRET}"
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: _FakeProcess(returncode=1))

    with pytest.raises(RuntimeError) as excinfo:
        local_server.start_local_server(
            ["python", "-m", "sglang.launch_server", f"--api-key={flag_shaped}"],
            host="127.0.0.1",
            port=30000,
            api_key=flag_shaped,
            server_type="SGLang",
        )

    assert "Started server with command" in caplog.text
    assert "--api-key=***" in caplog.text and "--api-key=***" in str(excinfo.value)
    assert SECRET not in caplog.text
    assert SECRET not in str(excinfo.value)


def test_model_info_lookup_placeholder_is_never_a_launch_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai._util.local_server import resolve_launch_api_key
    from inspect_ai.model._model_info import MODEL_INFO_LOOKUP_API_KEY

    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    assert not resolve_launch_api_key("VLLM_API_KEY", MODEL_INFO_LOOKUP_API_KEY)

    monkeypatch.setenv("VLLM_API_KEY", "from-env")
    assert resolve_launch_api_key("VLLM_API_KEY", MODEL_INFO_LOOKUP_API_KEY) == (
        "from-env"
    )
