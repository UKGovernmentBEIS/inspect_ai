"""A loopback HTTP server that plays fixtures to a provider.

It serves one delivery per request, in arrival order, and records every
problem (a request to an endpoint other than its wire's generate endpoints, a
request it has no delivery for, a hold that is never met) so the test fails
even when the provider swallows the error response it gets.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Literal

import pytest

from .fixtures import Fixture, Wire

LOOPBACK_HOSTS = "127.0.0.1,localhost"


def bypass_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Add the player's host to `NO_PROXY`, so no configured proxy sees its requests.

    Clients keep their production construction: they read the proxy
    variables from the environment as they would in an eval. gRPC reads
    `no_grpc_proxy` before `no_proxy`, so it gets the host too.
    """
    for name in ("NO_PROXY", "no_proxy", "no_grpc_proxy"):
        current = os.environ.get(name)
        value = f"{current},{LOOPBACK_HOSTS}" if current else LOOPBACK_HOSTS
        monkeypatch.setenv(name, value)


HOLD_TIMEOUT = 10.0
"""Seconds a held response waits for the other requests to arrive."""

Fault = Literal["cut", "drop", "empty"]
"""`cut`: close part-way through the body. `drop`: close before any response
headers. `empty`: send the fixture's status and headers but no events."""


@dataclass(frozen=True)
class Delivery:
    """How one request is answered."""

    fixture: Fixture | None
    """The fixture served (None only with the `drop` fault)."""

    fault: Fault | None = None

    hold: int = 0
    """Hold the response until this many requests have arrived."""

    def __post_init__(self) -> None:
        if self.fixture is None and self.fault != "drop":
            raise ValueError("only a dropped connection serves no fixture")
        if self.fault == "empty" and (
            self.fixture is None
            or (
                self.fixture.response.events is None
                and (
                    self.fixture.response.grpc is None
                    or self.fixture.response.grpc.chunks is None
                )
            )
        ):
            raise ValueError("the empty fault applies to a streamed fixture")


class PlayerError(AssertionError):
    pass


class Player:
    """Serve `deliveries` for `wire` on 127.0.0.1, one per request in order.

    Use as an async context manager; `base_url` is the server's address.
    """

    def __init__(self, wire: Wire, deliveries: list[Delivery]) -> None:
        self.wire = wire
        self.deliveries = list(deliveries)
        self.requests = 0
        self.errors: list[str] = []
        self._server: asyncio.Server | None = None
        self._arrivals: list[asyncio.Event] = []
        self._connections: dict[asyncio.Task[None], asyncio.StreamWriter] = {}

    @property
    def base_url(self) -> str:
        assert self._server is not None
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def __aenter__(self) -> Player:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await _finish(self._shutdown())

    async def _shutdown(self) -> None:
        """Close the server and every connection it accepted, then join them.

        A connection accepted just before the close has its `connection_made`
        (which calls `_accept`) already queued. The loop runs callbacks in
        order, so yielding once tracks it here rather than leaving it to be
        served after exit (Python 3.12 and later would wait for it in
        `wait_closed`). A handler cancelled before it started never ran its
        own cleanup, so its writer is closed here.
        """
        assert self._server is not None
        self._server.close()
        await asyncio.sleep(0)
        connections = dict(self._connections)
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        for task, writer in connections.items():
            if self._connections.pop(task, None) is not None:
                writer.close()
                await _wait_closed(writer)
        await self._server.wait_closed()

    def check(self) -> None:
        """Fail with every problem the player recorded."""
        if self.errors:
            raise PlayerError("; ".join(self.errors))

    def _arrived(self, count: int) -> asyncio.Event:
        while len(self._arrivals) < count:
            self._arrivals.append(asyncio.Event())
        return self._arrivals[count - 1]

    def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Start a connection's handler, tracked from the moment it exists."""
        task = asyncio.get_running_loop().create_task(self._handle(reader, writer))
        self._connections[task] = writer

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        try:
            await self._serve(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            # the client went away (for example, it gave up on a held request)
            pass
        except Exception as ex:
            self.errors.append(f"the player failed: {ex!r}")
        finally:
            writer.close()
            try:
                await _finish(_wait_closed(writer))
            finally:
                # tracked until its writer is closed, so exit can join it
                self._connections.pop(task, None)

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        request_line, *header_lines = head.decode("latin-1").split("\r\n")
        method, target, _ = request_line.split(" ", 2)
        headers = {}
        for line in header_lines:
            if line:
                name, _, value = line.partition(":")
                headers[name.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0"))
        if length:
            await reader.readexactly(length)

        self.requests += 1
        number = self.requests
        self._arrived(number).set()
        path = target.split("?", 1)[0]
        if method != "POST" or not self.wire.is_endpoint(path):
            self.errors.append(
                f"request {number}: {method} {path} is not a {self.wire.name} "
                "generate endpoint"
            )
            await _write_error(writer, f"not a generate endpoint: {path}")
            return
        if number > len(self.deliveries):
            self.errors.append(f"request {number}: no response for {method} {path}")
            await _write_error(writer, "the player has no response for this request")
            return

        delivery = self.deliveries[number - 1]
        if delivery.hold:
            try:
                await asyncio.wait_for(
                    self._arrived(delivery.hold).wait(), HOLD_TIMEOUT
                )
            except TimeoutError:
                self.errors.append(
                    f"request {number}: held for {delivery.hold} requests, but "
                    f"{self.requests} arrived within {HOLD_TIMEOUT}s"
                )
                return
        await _write_delivery(writer, self.wire, delivery)


async def _finish(work: Coroutine[Any, Any, None]) -> None:
    """Run `work` to the end even if the caller is cancelled meanwhile.

    The player's own cleanup (closing a connection, shutting the server
    down) finishes first; the caller's cancellation is raised after it.
    """
    task = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as ex:
            cancelled = ex
    if cancelled is not None:
        raise cancelled
    task.result()


async def _wait_closed(writer: asyncio.StreamWriter) -> None:
    try:
        await writer.wait_closed()
    except ConnectionError:
        pass


async def _write_delivery(
    writer: asyncio.StreamWriter, wire: Wire, delivery: Delivery
) -> None:
    if delivery.fault == "drop":
        return
    fixture = delivery.fixture
    assert fixture is not None
    response = fixture.response
    headers = dict(response.headers)
    if response.events is not None:
        headers.setdefault("content-type", wire.stream_content_type)
        headers["transfer-encoding"] = "chunked"
        writer.write(_head(response.status, headers))
        chunks = [] if delivery.fault == "empty" else fixture.encode_events()
        if delivery.fault == "cut":
            chunks = chunks[: max(1, len(chunks) // 2)]
        for chunk in chunks:
            writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            await writer.drain()
        if delivery.fault != "cut":
            writer.write(b"0\r\n\r\n")
    else:
        body = fixture.encode_body()
        if response.body is not None:
            headers.setdefault("content-type", "application/json")
        headers["content-length"] = str(len(body))
        writer.write(_head(response.status, headers))
        writer.write(body[: len(body) // 2] if delivery.fault == "cut" else body)
    await writer.drain()


async def _write_error(writer: asyncio.StreamWriter, message: str) -> None:
    body = message.encode()
    writer.write(
        _head(
            404,
            {"content-type": "text/plain", "content-length": str(len(body))},
        )
        + body
    )
    await writer.drain()


def _head(status: int, headers: dict[str, str]) -> bytes:
    lines = [f"HTTP/1.1 {status} {_REASONS.get(status, 'Status')}"]
    lines.extend(f"{name}: {value}" for name, value in headers.items())
    lines.append("connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


_REASONS = {
    200: "OK",
    400: "Bad Request",
    404: "Not Found",
    413: "Content Too Large",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
    529: "Overloaded",
}
