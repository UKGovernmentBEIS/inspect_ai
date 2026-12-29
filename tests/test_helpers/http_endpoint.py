"""A local HTTP endpoint for a sentinel's `fetch` to call, which keeps each request it is sent."""

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class LocalEndpoint:
    """A running endpoint: where it is, and the requests it has been sent."""

    url: str
    """The server's address, with no trailing slash."""

    seen: list[dict[str, Any]] = field(default_factory=list)
    """Each request: its `method`, `path` with its query, `headers` with their names lower-cased, and `body`."""


@contextmanager
def local_endpoint() -> Iterator[LocalEndpoint]:
    """Serve an endpoint on `127.0.0.1` in a thread, which answers every request 200 with `{"score": 0.9}`."""
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length).decode("utf-8") if length else ""
            seen.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "headers": {
                        name.lower(): value for name, value in self.headers.items()
                    },
                    "body": body,
                }
            )
            reply = json.dumps({"score": 0.9}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        do_GET = _answer
        do_POST = _answer
        do_PUT = _answer
        do_PATCH = _answer
        do_DELETE = _answer

        def log_message(self, format: str, *args: Any) -> None:
            # quiet, so a test's output holds only its own
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield LocalEndpoint(url=f"http://{host!s}:{port}", seen=seen)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
