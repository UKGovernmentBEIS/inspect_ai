"""A local HTTP tamper-evident store: the folder server under uvicorn, in a thread."""

import socket
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import uvicorn

from inspect_ai.log._tamper_evident._http import TOKEN_ENV, HttpStore
from inspect_ai.log._tamper_evident._server import Backend, Token, create_app
from inspect_ai.log._tamper_evident._server._app import DEFAULT_MAX_RECORD_BYTES
from inspect_ai.log._tamper_evident._server._serve import prepare_root
from inspect_ai.log._tamper_evident._tamper_check import (
    TamperCheckReport,
    tamper_check_store,
)
from test_helpers.tamper_evident_moto import CliResult, tamper_check_cli

STORE = "evals"
APPEND_TOKEN = "append-token"
READ_TOKEN = "read-token"
BOTH_TOKEN = "both-token"
"""Has both roles on ``STORE``: an eval host that can read."""

TOKENS = [
    Token(name="host", token=APPEND_TOKEN, role="append", store=STORE),
    Token(name="checker", token=READ_TOKEN, role="read", store=STORE),
    Token(name="both", token=BOTH_TOKEN, role="append", store=STORE),
    Token(name="both", token=BOTH_TOKEN, role="read", store=STORE),
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def http_tamper_evident_server(
    root: Path,
    tokens: Sequence[Token] = TOKENS,
    max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
    backend: Backend | None = None,
) -> Iterator[str]:
    """Serve ``root`` (or ``backend``) on a free loopback port; yields the endpoint (``http://127.0.0.1:<port>``)."""
    port = _free_port()
    app = create_app(backend or prepare_root(root, tokens), tokens, max_record_bytes)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@dataclass(frozen=True)
class HttpServerStore:
    """The store ``STORE`` on a running server, as the tests of evals use a store."""

    endpoint: str

    @property
    def url(self) -> str:
        return f"{self.endpoint}/{STORE}"

    def host_env(self) -> dict[str, str]:
        return {TOKEN_ENV: APPEND_TOKEN}

    def checker_env(self) -> dict[str, str]:
        return {TOKEN_ENV: READ_TOKEN}

    def read(self, key: str) -> bytes:
        return HttpStore(self.url, READ_TOKEN).read(key, None)

    def tamper_check(self, log_dir: str | Path) -> TamperCheckReport:
        return tamper_check_store(HttpStore(self.url, READ_TOKEN), str(log_dir))

    def tamper_check_cli(self, log_dir: str | Path) -> CliResult:
        return tamper_check_cli(self.url, self.checker_env(), log_dir)
