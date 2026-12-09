import inspect
import os
import traceback
from pathlib import Path
from typing import Callable, Literal, overload
from unittest.mock import AsyncMock

import httpx
import pytest
from tenacity import RetryError, wait_none
from test_helpers.utils import skip_if_no_docker

import inspect_ai._eval.task.sandbox as task_sandbox
from inspect_ai import Task, eval
from inspect_ai._eval.task.sandbox import (
    _retrying_httpx_get,
    read_sandboxenv_file,
    resolve_sample_files,
)
from inspect_ai._util.constants import HTTP
from inspect_ai.dataset import Sample
from inspect_ai.dataset._dataset import MemoryDataset
from inspect_ai.event import SandboxEvent
from inspect_ai.log._transcript import transcript
from inspect_ai.solver._solver import Solver, solver
from inspect_ai.util._sandbox.context import sandbox
from inspect_ai.util._sandbox.environment import SandboxUserUnsupportedError
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

FILES_DIR = Path(__file__).parent / "test_sandbox_files"


async def test_file_user_events_roundtrip() -> None:
    if os.name != "posix":
        pytest.skip("requires POSIX user identities")
    provider = LocalSandboxEnvironment()
    proxy = SandboxEnvironmentProxy(provider)
    user = str(os.geteuid())
    try:
        await proxy.write_file("file", b"\xff\r\n", user=user)
        assert await proxy.read_file("file", False, user=user) == b"\xff\r\n"
        events = transcript().events[-2:]
        assert [
            event.action for event in events if isinstance(event, SandboxEvent)
        ] == ["write_file", "read_file"]
        for event in events:
            assert isinstance(event, SandboxEvent)
            restored = SandboxEvent.model_validate_json(event.model_dump_json())
            assert restored.options == {"user": user}
        legacy = SandboxEvent.model_validate(
            {"event": "sandbox", "action": "read_file", "file": "old"}
        )
        assert legacy.options is None
    finally:
        provider.directory.cleanup()


class _LegacyFileSandbox(LocalSandboxEnvironment):
    async def write_file(
        self, file: str, contents: str | bytes, **kwargs: object
    ) -> None:
        await super().write_file(file, contents)

    @overload
    async def read_file(
        self, file: str, text: Literal[True] = True, **kwargs: object
    ) -> str: ...

    @overload
    async def read_file(
        self, file: str, text: Literal[False], **kwargs: object
    ) -> bytes: ...

    async def read_file(
        self, file: str, text: bool = True, **kwargs: object
    ) -> str | bytes:
        if text:
            return await super().read_file(file)
        return await super().read_file(file, False)


@pytest.mark.parametrize("operation", ["read_file", "write_file"])
async def test_old_file_provider_rejects_explicit_user_before_call(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _LegacyFileSandbox()
    proxy = SandboxEnvironmentProxy(SandboxEnvironmentProxy(provider))
    called = AsyncMock(wraps=getattr(provider, operation))
    # Keep the legacy signature visible while recording any invocation.
    called.__signature__ = inspect.signature(getattr(provider, operation))
    monkeypatch.setattr(provider, operation, called)
    try:
        with pytest.raises(SandboxUserUnsupportedError, match="does not support"):
            if operation == "read_file":
                await proxy.read_file("secret", user="agent")
            else:
                await proxy.write_file("secret", "changed", user="agent")
        called.assert_not_awaited()
        with proxy.no_events():
            await proxy.write_file("old", b"legacy")
            assert await proxy.read_file("old", False) == b"legacy"
    finally:
        provider.directory.cleanup()


@pytest.mark.parametrize("operation", ["read_file", "write_file"])
@pytest.mark.parametrize(
    "failure", [PermissionError, TimeoutError, TypeError, SandboxUserUnsupportedError]
)
async def test_file_user_failure_never_retries_without_user(
    operation: str, failure: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = LocalSandboxEnvironment()
    calls: list[str | None] = []

    async def fail(*args: object, user: str | None = None) -> None:
        calls.append(user)
        raise failure("requested user failed")

    monkeypatch.setattr(provider, operation, fail)
    proxy = SandboxEnvironmentProxy(provider)
    try:
        with pytest.raises(failure, match="requested user failed"):
            if operation == "read_file":
                await proxy.read_file("secret", user="agent")
            else:
                await proxy.write_file("secret", "changed", user="agent")
        assert calls == ["agent"]
    finally:
        provider.directory.cleanup()


def test_resolve_sample_files_empty_string_is_literal_content() -> None:
    # "" must be treated as empty file contents, not as a path (fsspec
    # resolves "" to the cwd, which would copy the entire working
    # directory into the sandbox)
    files = {"submission/report.md": ""}
    assert resolve_sample_files(files) == files


async def test_read_sandboxenv_file_empty_string_is_literal_content() -> None:
    assert await read_sandboxenv_file("") == b""


_SECRETS = ("USERSECRET", "QUERYSECRET", "TARGETSECRET")
_SECRET_URL = "https://user:USERSECRET@files.example/data/f.bin?sig=QUERYSECRET"
_SHOWN_URL = "https://<redacted>@files.example/data/f.bin?sig=<redacted>"


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _assert_no_secrets(text: str) -> None:
    assert not [secret for secret in _SECRETS if secret in text], text


def _error_text(ex: BaseException) -> str:
    return "".join([str(ex), repr(ex), *traceback.format_exception(ex)])


async def test_file_url_retry_log_omits_url_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(task_sandbox, "wait_exponential_jitter", wait_none)
    statuses = iter([503, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses), content=b"ok")

    with caplog.at_level(HTTP, logger="inspect_ai._util.httpx"):
        assert await _retrying_httpx_get(_SECRET_URL, _client(handler)) == b"ok"

    retries = [r.getMessage() for r in caplog.records if "retry" in r.getMessage()]
    assert len(retries) == 1
    assert f"{_SHOWN_URL} connection retry 1" in retries[0]
    # httpx logs the request URL itself at INFO, so check only Inspect's records
    _assert_no_secrets(
        "\n".join(
            r.getMessage() for r in caplog.records if r.name.startswith("inspect_ai")
        )
    )


async def test_file_url_status_error_omits_url_credentials() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await _retrying_httpx_get(_SECRET_URL, _client(handler))

    assert excinfo.value.response.status_code == 403
    assert f"Client error '403 Forbidden' for url '{_SHOWN_URL}'" in str(excinfo.value)
    _assert_no_secrets(_error_text(excinfo.value))


async def test_file_url_status_error_after_redirect_omits_target_url_credentials() -> (
    None
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.example":
            target = "https://cdn.example/x/f.bin?sig=TARGETSECRET"
            return httpx.Response(302, headers={"Location": target})
        return httpx.Response(403)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await _retrying_httpx_get(_SECRET_URL, _client(handler))

    shown_target = "https://cdn.example/x/f.bin?sig=<redacted>"
    assert f"for url '{_SHOWN_URL}' (redirected to {shown_target})\n" in str(
        excinfo.value
    )
    _assert_no_secrets(_error_text(excinfo.value))


async def test_file_url_status_error_after_exhausted_retries_omits_url_credentials() -> (
    None
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    with pytest.raises(RetryError) as excinfo:
        await _retrying_httpx_get(_SECRET_URL, _client(handler), max_retries=1)

    # the status error is chained, so its message is in the traceback
    text = _error_text(excinfo.value)
    assert f"Server error '503 Service Unavailable' for url '{_SHOWN_URL}'" in text
    _assert_no_secrets(text)


def test_file_url_failure_keeps_url_credentials_out_of_eval_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    async def get(url: str) -> bytes:
        return await _retrying_httpx_get(url, _client(handler))

    monkeypatch.setattr(task_sandbox, "_retrying_httpx_get", get)
    # traceback locals are opt-in and record the URL as a local variable
    monkeypatch.delenv("INSPECT_TRACEBACK_LOCALS", raising=False)

    log = eval(
        Task(
            dataset=[Sample(input="hi", files={"f.bin": _SECRET_URL})],
            sandbox="local",
        ),
        model="mockllm/model",
    )[0]

    assert log.status == "error"
    assert log.samples and log.samples[0].error
    assert _SHOWN_URL in log.samples[0].error.message
    _assert_no_secrets(log.model_dump_json())


@skip_if_no_docker
@pytest.mark.slow
def test_docker_sandbox_files_dir() -> None:
    def check_sandbox_files_dir(files_dir: Path) -> None:
        files = {files_dir.name: files_dir.as_posix()}
        dataset = MemoryDataset([Sample(input="Here are some files", files=files)])

        task = Task(
            dataset=dataset,
            solver=[verify_files(files_dir)],
            sandbox="docker",
        )

        log = eval(task, model="mockllm/model")[0]
        assert log.status == "success"

    check_sandbox_files_dir(FILES_DIR / "dir1")
    check_sandbox_files_dir(FILES_DIR / "dir1" / "dirA")


@solver
def verify_files(files_dir: Path) -> Solver:
    # list of relative file paths
    relative_paths = [
        f"{files_dir.name}/{str(path.relative_to(files_dir))}"
        for path in files_dir.rglob("*")
        if path.is_file()
    ]

    async def solve(state, generate):
        for path in relative_paths:
            try:
                await sandbox().read_file(path)
            except FileNotFoundError:
                assert False

        return state

    return solve
