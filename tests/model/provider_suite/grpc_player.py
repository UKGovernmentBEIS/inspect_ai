"""A loopback gRPC server that plays `xai-grpc` fixtures to the Grok provider.

The server is a real `grpc.aio` server, so the client receives real gRPC
framing, metadata and status. The provider connects to it through a TCP
relay on 127.0.0.1 that forwards the bytes as they are and, for the delivery
faults, closes the provider's connection: before any response bytes
(`drop`), or part-way through the response messages' bytes (`cut`). After
a cut, gRPC can fail the call before it hands the client messages that had
fully arrived, so a streamed call may see no chunk before the error.

Like the HTTP player, it serves one delivery per request in arrival order
and records every problem, so the test fails even when the provider
swallows the error it gets.
"""

from __future__ import annotations

import asyncio
import importlib
import struct
from collections.abc import Awaitable, Callable, Coroutine
from types import TracebackType
from typing import Any

import grpc

from . import player as player_module
from .fixtures import Fixture, Wire
from .player import Delivery, PlayerError, _finish

_UNARY = "GetCompletion"
_STREAM = "GetCompletionChunk"

EXECUTE_BATCH_ERROR: type[Exception] = importlib.import_module(
    "grpc._cython.cygrpc"
).ExecuteBatchError
"""What a gRPC server send raises when the call's connection is gone."""

CUT_CLOSE_TIMEOUT = 5.0
"""Seconds the relay waits for the provider to close its end after a cut."""

_RPC_COROUTINE = "_schedule_rpc_coro"
"""The coroutine gRPC runs each server call in.

Its task ends once the call's last operation has completed in the event
loop. gRPC delivers each completion to the loop the operation started in, so
one still pending when the test's loop closes fails the next test that uses
gRPC with "Event loop is closed".
"""

_DATA_FRAME = 0x0
_FRAME_HEADER = 9


class _Relay:
    """One provider connection, relayed to the gRPC server.

    It forwards the server's bytes frame by frame (HTTP/2 framing), so it can
    stop part-way through the DATA frames that carry a response's messages.
    """

    def __init__(
        self, client: asyncio.StreamWriter, upstream: asyncio.StreamWriter
    ) -> None:
        self.client = client
        self.upstream = upstream
        self.cut_after: int | None = None
        """DATA payload bytes still to forward before closing (None: no cut)."""

        self.cut_done = False
        """Whether the cut has happened: the provider's bytes are discarded."""

    def cut(self, data_bytes: int) -> None:
        """Close the connection once `data_bytes` more DATA payload is forwarded."""
        self.cut_after = data_bytes

    def close(self) -> None:
        """Close both connections, letting bytes already written reach the provider."""
        if not self.client.is_closing():
            self.client.close()
        self.upstream.transport.abort()

    def drop(self) -> None:
        """Close the connection now, before anything more reaches the provider."""
        self.client.transport.abort()
        self.upstream.transport.abort()

    async def forward_to_upstream(self, reader: asyncio.StreamReader) -> None:
        while data := await reader.read(65536):
            if self.cut_done:
                continue
            self.upstream.write(data)
            await self.upstream.drain()

    async def forward_to_client(self, reader: asyncio.StreamReader) -> None:
        buffer = b""
        while data := await reader.read(65536):
            buffer += data
            while len(buffer) >= _FRAME_HEADER:
                length = int.from_bytes(buffer[:3], "big")
                if len(buffer) < _FRAME_HEADER + length:
                    break
                frame, buffer = (
                    buffer[: _FRAME_HEADER + length],
                    buffer[_FRAME_HEADER + length :],
                )
                if not self._send(frame):
                    # the bytes before the cut reach the provider, then the
                    # connection closes
                    # the bytes before the cut reach the provider, then its
                    # connection is half-closed: a full close while the
                    # provider still sends would reset the connection, and a
                    # reset can discard what it has not read yet
                    await self.client.drain()
                    self.cut_done = True
                    self.upstream.transport.abort()
                    self.client.write_eof()
                    return
            await self.client.drain()

    def _send(self, frame: bytes) -> bool:
        """Forward `frame`, or the part of it the cut allows; False once cut."""
        frame_type = frame[3]
        stream_id = struct.unpack(">I", frame[5:9])[0] & 0x7FFFFFFF
        if self.cut_after is not None and frame_type == _DATA_FRAME and stream_id != 0:
            payload = len(frame) - _FRAME_HEADER
            if payload >= self.cut_after:
                self.client.write(frame[: _FRAME_HEADER + self.cut_after])
                return False
            self.cut_after -= payload
        self.client.write(frame)
        return True


class GrpcPlayer:
    """Serve `deliveries` for a gRPC wire on 127.0.0.1, one per request in order.

    Use as an async context manager; `base_url` is the relay's address, the
    host and port a gRPC client dials.
    """

    def __init__(self, wire: Wire, deliveries: list[Delivery]) -> None:
        self.wire = wire
        self.deliveries = list(deliveries)
        self.requests = 0
        self.errors: list[str] = []
        self._arrivals: list[asyncio.Event] = []
        self._server: grpc.aio.Server | None = None
        self._relay_server: asyncio.Server | None = None
        self._upstream_port = 0
        self._relays: dict[int, _Relay] = {}
        """Relays by the local port of their connection to the gRPC server."""
        self._connections: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        """Each accepted provider connection's relay task and its writer."""

    @property
    def base_url(self) -> str:
        assert self._relay_server is not None
        port = self._relay_server.sockets[0].getsockname()[1]
        return f"127.0.0.1:{port}"

    async def __aenter__(self) -> GrpcPlayer:
        self._server = grpc.aio.server()
        self._server.add_generic_rpc_handlers((_Handler(self),))
        self._upstream_port = self._server.add_insecure_port("127.0.0.1:0")
        try:
            await self._server.start()
            self._relay_server = await asyncio.start_server(
                self._accept, "127.0.0.1", 0
            )
        except BaseException:
            # `__aexit__` does not run when entry fails or is cancelled
            await _finish(self._server.stop(None))
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await _finish(self._shutdown())

    async def _shutdown(self) -> None:
        """Close the relay server and every connection it accepted, then the server.

        As in the HTTP player, yielding once tracks a connection accepted just
        before the close. A relay cancelled before it started, or while it
        was still connecting upstream, never closed its client, so every
        accepted client is closed here.

        The server's stop returns once its connections are gone, which can be
        before gRPC has finished a call on one of them, so the player then
        waits for gRPC's call tasks. The player's server is the only gRPC
        server in the event loop.
        """
        assert self._relay_server is not None and self._server is not None
        self._relay_server.close()
        await asyncio.sleep(0)
        for relay in list(self._relays.values()):
            relay.drop()
        connections = dict(self._connections)
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        for writer in connections.values():
            writer.transport.abort()
        self._connections.clear()
        await self._relay_server.wait_closed()
        await self._server.stop(None)
        await asyncio.gather(*_rpc_tasks(), return_exceptions=True)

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
        """Start a connection's relay, tracked from the moment it exists."""
        task = asyncio.get_running_loop().create_task(self._relay(reader, writer))
        self._connections[task] = writer
        task.add_done_callback(lambda done: self._connections.pop(done, None))

    async def _relay(
        self, client_reader: asyncio.StreamReader, client: asyncio.StreamWriter
    ) -> None:
        try:
            upstream_reader, upstream = await asyncio.open_connection(
                "127.0.0.1", self._upstream_port
            )
        except OSError as ex:
            self.errors.append(f"the relay could not reach the server: {ex!r}")
            client.transport.abort()
            return
        port = upstream.get_extra_info("sockname")[1]
        relay = _Relay(client, upstream)
        self._relays[port] = relay
        try:
            to_upstream = asyncio.ensure_future(
                relay.forward_to_upstream(client_reader)
            )
            to_client = asyncio.ensure_future(relay.forward_to_client(upstream_reader))
            try:
                await asyncio.wait(
                    [to_upstream, to_client], return_when=asyncio.FIRST_COMPLETED
                )
                if relay.cut_done:
                    # wait for the provider to close its end after the cut
                    await asyncio.wait([to_upstream], timeout=CUT_CLOSE_TIMEOUT)
            finally:
                for task in (to_upstream, to_client):
                    task.cancel()
                results = await asyncio.gather(
                    to_upstream, to_client, return_exceptions=True
                )
            for result in results:
                if isinstance(result, Exception) and not isinstance(
                    result, ConnectionError
                ):
                    self.errors.append(f"the relay failed: {result!r}")
        finally:
            self._relays.pop(port, None)
            relay.close()

    def relay_for(self, context: grpc.aio.ServicerContext) -> _Relay | None:
        """The relay carrying the call, found by the peer the server sees."""
        peer = context.peer()
        try:
            port = int(peer.rsplit(":", 1)[1])
        except (IndexError, ValueError):
            return None
        return self._relays.get(port)

    async def serve(
        self,
        method: str,
        context: grpc.aio.ServicerContext,
        write: Callable[[bytes], Awaitable[None]] | None,
    ) -> bytes | None:
        """Answer one call; `write` sends a stream message (None: a unary call)."""
        self.requests += 1
        number = self.requests
        self._arrived(number).set()
        if not self.wire.is_endpoint(method):
            self.errors.append(
                f"request {number}: {method} is not a {self.wire.name} "
                "generate endpoint"
            )
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, "not a generate method")
        if number > len(self.deliveries):
            self.errors.append(f"request {number}: no response for {method}")
            await context.abort(grpc.StatusCode.UNIMPLEMENTED, "no response")

        delivery = self.deliveries[number - 1]
        if delivery.hold:
            timeout = player_module.HOLD_TIMEOUT
            try:
                await asyncio.wait_for(self._arrived(delivery.hold).wait(), timeout)
            except TimeoutError:
                self.errors.append(
                    f"request {number}: held for {delivery.hold} requests, but "
                    f"{self.requests} arrived within {timeout}s"
                )
                await context.abort(grpc.StatusCode.UNAVAILABLE, "hold not met")

        relay: _Relay | None = None
        if delivery.fault in ("drop", "cut"):
            relay = self.relay_for(context)
            if relay is None:
                self.errors.append(
                    f"request {number}: no relay connection for {context.peer()}"
                )
                await context.abort(grpc.StatusCode.INTERNAL, "no relay")
            assert relay is not None
            if delivery.fault == "drop":
                relay.drop()
                await _abort_dropped(context)

        fixture = delivery.fixture
        assert fixture is not None
        payload = fixture.response.grpc
        assert payload is not None
        streamed = write is not None
        problem = _mismatch(fixture, streamed)
        if problem is not None:
            self.errors.append(f"request {number}: {problem}")
            await context.abort(grpc.StatusCode.INTERNAL, problem)

        messages = [] if delivery.fault == "empty" else payload.encode_messages()
        if delivery.fault == "cut":
            assert relay is not None
            # each message travels with a 5-byte length prefix
            total = sum(5 + len(m) for m in messages)
            relay.cut(max(1, total // 2))
        headers = tuple(fixture.response.headers.items())
        trailers = tuple(payload.trailers.items())
        if delivery.fault == "empty":
            await _send(context.send_initial_metadata(headers))
            return None
        if not messages and payload.code != grpc.StatusCode.OK:
            # an error before any message is a trailers-only response
            await context.abort(payload.code, payload.details, trailers)
        await _send(context.send_initial_metadata(headers))
        if write is not None:
            for message in messages:
                await write(message)
        if payload.code != grpc.StatusCode.OK:
            await context.abort(payload.code, payload.details, trailers)
        context.set_trailing_metadata(trailers)
        return None if write is not None else messages[0]


def _mismatch(fixture: Fixture, streamed: bool) -> str | None:
    """Why `fixture` cannot answer a call of this kind, or None."""
    payload = fixture.response.grpc
    if payload is None:
        return f"{fixture.name} has no grpc payload"
    if streamed and payload.message is not None:
        return f"{fixture.name} is a non-streamed response, served to a stream"
    if not streamed and payload.chunks is not None:
        return f"{fixture.name} is a stream, served to a non-streamed call"
    return None


class _Handler(grpc.GenericRpcHandler):
    """Routes every method to the player, as unary or streaming by its name."""

    def __init__(self, player: GrpcPlayer) -> None:
        self._player = player

    def service(
        self, handler_call_details: grpc.HandlerCallDetails
    ) -> grpc.RpcMethodHandler | None:
        method = str(handler_call_details.method)
        player = self._player

        if method.rsplit("/", 1)[-1] == _STREAM:

            async def stream(request: bytes, context: grpc.aio.ServicerContext) -> Any:
                async def write(message: bytes) -> None:
                    await _send(context.write(message))

                await _serving(player, method, context, write)

            return grpc.unary_stream_rpc_method_handler(stream)

        async def unary(request: bytes, context: grpc.aio.ServicerContext) -> bytes:
            response = await _serving(player, method, context, None)
            assert response is not None
            return response

        return grpc.unary_unary_rpc_method_handler(unary)


def _rpc_tasks() -> set[asyncio.Task[Any]]:
    """The tasks gRPC runs the server calls in, in the running event loop."""
    return {
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "__qualname__", None) == _RPC_COROUTINE
    }


async def _send(send: Coroutine[Any, Any, None]) -> None:
    """Run a send on a call to its end, even if gRPC cancels the handler meanwhile.

    gRPC cancels the handler when the client goes away before the status is
    sent. A send the handler stopped waiting for still completes, later, in
    the event loop it started in, which the test may have closed by then.
    Once the handler is cancelled, the send failing on the gone call is
    expected, and the cancellation is raised instead.
    """
    failures: list[Exception] = []

    async def sending() -> None:
        try:
            await send
        except Exception as ex:
            failures.append(ex)

    await _finish(sending())
    if failures:
        raise failures[0]


class _SendAfterDrop(Exception):
    """A dropped call's status send failed on its closed connection."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


async def _abort_dropped(context: grpc.aio.ServicerContext) -> None:
    """End a call whose connection the relay has closed.

    The status send can race the closed connection and fail. The client sees
    the drop either way, so that failure is expected, not the player's own.
    """
    try:
        await context.abort(grpc.StatusCode.UNAVAILABLE, "dropped")
    except EXECUTE_BATCH_ERROR as ex:
        raise _SendAfterDrop(ex) from ex


async def _serving(
    player: GrpcPlayer,
    method: str,
    context: grpc.aio.ServicerContext,
    write: Callable[[bytes], Awaitable[None]] | None,
) -> bytes | None:
    """Serve a call, recording any failure of the player's own."""
    if not _rpc_tasks():
        player.errors.append(
            f"gRPC runs no {_RPC_COROUTINE} task for the call, so the player "
            "cannot wait for the call to finish at exit"
        )
    try:
        return await player.serve(method, context, write)
    except (asyncio.CancelledError, grpc.aio.AbortError):
        raise
    except _SendAfterDrop as ex:
        # gRPC handles a failed send on a closed connection itself
        raise ex.error from None
    except Exception as ex:
        player.errors.append(f"the player failed: {ex!r}")
        raise
