#!/usr/bin/env python3

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import socket
import sys
import time
import traceback
from email.utils import formatdate
from http import HTTPStatus
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Optional,
    TypeAlias,
)
from urllib.parse import parse_qs, unquote, urlparse

from inspect_sandbox_tools._agent_bridge.peer_uid import (
    PEER_USER_ENV,
    PeerUser,
    TableReader,
    check_connection,
    read_table,
    resolve_peer_user,
)

# Shared with inspect_ai: the build and the tests' conftest.py put it here from
# src/inspect_ai/agent/_bridge/_wire.py.
from inspect_sandbox_tools._agent_bridge.wire import (
    anthropic_error_body,
    anthropic_error_event,
    anthropic_message_events,
    anthropic_message_start,
    anthropic_ping,
    chat_completions_events,
    google_error_body,
    google_events,
    openai_error_body,
    responses_events,
)

# ---------- Types ----------
RequestHandler: TypeAlias = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
RouteMap: TypeAlias = dict[str, RequestHandler]
MethodRoutes: TypeAlias = dict[str, RouteMap]
JsonValue: TypeAlias = (
    None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
)


# ---------- Limits / Defaults ----------
MAX_HEADER_BYTES = 64 * 1024
MAX_BODY_BYTES = 50 * 1024 * 1024
READ_TIMEOUT_S = 300
WRITE_TIMEOUT_S = 300
STREAM_CHUNK = 8192

# Request headers the proxy reads as one value; repeating one is rejected rather
# than joined like a list-valued header.
_SINGLE_VALUE_REQUEST_HEADERS = frozenset({"content-length", "content-type", "host"})

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class AsyncHTTPServer:
    """Async HTTP server supporting GET/POST with streaming + proxy utilities."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8000,
        peer_user: PeerUser | None = None,
        read_table: TableReader = read_table,
    ) -> None:
        self.host = host
        self.port = port
        self.peer_user = peer_user
        """The only user whose connections are served, or None to serve any."""
        self.read_table = read_table
        self.routes: MethodRoutes = {"GET": {}, "POST": {}}
        self.server: asyncio.Server | None = None
        self.servers: list[asyncio.Server] = []
        self.server_name: str = "asyncio-proxy"

    # -------- Routing --------
    def route(
        self, path: str, method: str = "GET"
    ) -> Callable[[RequestHandler], RequestHandler]:
        """Decorator to register a route (supports wildcard via trailing '*')."""

        def decorator(handler: RequestHandler) -> RequestHandler:
            if method not in self.routes:
                raise ValueError(f"Unsupported method: {method}")
            self.routes[method][path] = handler
            return handler

        return decorator

    def add_route(
        self, path: str, handler: RequestHandler, method: str = "GET"
    ) -> None:
        if method not in self.routes:
            raise ValueError(f"Unsupported method: {method}")
        self.routes[method][path] = handler

    def _find_handler(self, method: str, path: str) -> Optional[RequestHandler]:
        """Find handler by exact match or wildcard (prefix with '*'). Longest prefix wins."""
        routes = self.routes.get(method, {})
        if path in routes:
            return routes[path]
        best: tuple[int, Optional[RequestHandler]] = (-1, None)
        for route, handler in routes.items():
            if route.endswith("*"):
                prefix = route[:-1]
                if path.startswith(prefix) and len(prefix) > best[0]:
                    best = (len(prefix), handler)
        return best[1]

    # -------- Parsing --------
    async def _read_headers(self, reader: asyncio.StreamReader) -> list[str]:
        """Read raw header lines until CRLFCRLF with limits."""
        buf = bytearray()
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=READ_TIMEOUT_S)
            if not line:
                break
            buf += line
            if len(buf) > MAX_HEADER_BYTES:
                raise ValueError("Header section too large")
            if buf.endswith(b"\r\n\r\n") or buf.endswith(b"\n\n"):
                break
        return buf.decode("iso-8859-1").splitlines()

    async def _read_chunked(self, reader: asyncio.StreamReader) -> bytes:
        """Read and de-chunk a chunked-encoded body into raw bytes."""
        chunks = bytearray()
        while True:
            size_line = (
                await asyncio.wait_for(reader.readline(), timeout=READ_TIMEOUT_S)
            ).strip()
            if not size_line:
                raise ValueError("Malformed chunked encoding")
            # allow chunk extensions: "<hex>;<ext>"
            hex_size = size_line.split(b";", 1)[0]
            try:
                size = int(hex_size, 16)
            except ValueError:
                raise ValueError("Invalid chunk size")  # noqa: B904
            # checked before the chunk is read, so an oversized body is never buffered
            if len(chunks) + size > MAX_BODY_BYTES:
                raise ValueError("Body too large")
            if size == 0:
                # consume trailing headers until empty line
                while True:
                    trailer = await asyncio.wait_for(
                        reader.readline(), timeout=READ_TIMEOUT_S
                    )
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            chunk = await asyncio.wait_for(
                reader.readexactly(size), timeout=READ_TIMEOUT_S
            )
            chunks += chunk
            # consume CRLF after each chunk
            crlf = await asyncio.wait_for(reader.readline(), timeout=READ_TIMEOUT_S)
            if crlf not in (b"\r\n", b"\n"):
                raise ValueError("Malformed chunk terminator")
        return bytes(chunks)

    async def _parse_request(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> tuple[str, str, str, dict[str, str], bytes]:
        """Parse an HTTP/1.1 request. Returns (method, full_path, http_version, headers, body)."""
        # Request line
        request_line = await asyncio.wait_for(reader.readline(), timeout=READ_TIMEOUT_S)
        if not request_line:
            raise ValueError("Empty request")

        parts = request_line.decode("ascii", "strict").strip().split()
        if len(parts) != 3:
            raise ValueError("Invalid request line")
        method, full_path, http_version = parts

        # Headers
        headers: dict[str, str] = {}
        raw_header_lines = await self._read_headers(reader)
        for header in raw_header_lines:
            if not header or header in ("\r",):
                continue
            if ":" in header:
                key, value = header.split(":", 1)
                key, value = key.strip().lower(), value.strip()
                if key in headers:
                    # A repeated list-valued header is one comma-separated value
                    # (RFC 9110 5.3); a repeated single-valued one is ambiguous.
                    if key in _SINGLE_VALUE_REQUEST_HEADERS:
                        raise ValueError(f"Repeated {key} header")
                    value = f"{headers[key]}, {value}"
                headers[key] = value

        # Expect: 100-continue
        expectations = headers.get("expect", "").split(",")
        if any(item.strip().lower() == "100-continue" for item in expectations):
            try:
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                await asyncio.wait_for(writer.drain(), timeout=WRITE_TIMEOUT_S)
            except Exception:
                pass

        # Body
        body: bytes = b""
        te = headers.get("transfer-encoding", "").lower()
        if "chunked" in te:
            body = await self._read_chunked(reader)
        elif "content-length" in headers:
            content_length = int(headers["content-length"])
            if content_length > MAX_BODY_BYTES:
                raise ValueError("Body too large")
            if content_length > 0:
                body = await asyncio.wait_for(
                    reader.readexactly(content_length), timeout=READ_TIMEOUT_S
                )
        else:
            body = b""

        return method, full_path, http_version, headers, body

    # -------- Response building / streaming --------
    def _build_headers_block(
        self, status: int, headers: dict[str, str], reason: Optional[str] = None
    ) -> bytes:
        phrase = reason or _http_reason_phrase(status)
        status_line = f"HTTP/1.1 {status} {phrase}\r\n"
        base = {
            "Date": _http_date(),
            "Server": self.server_name,
        }
        out = {**base, **headers}
        lines = [status_line]
        for k, v in out.items():
            if v is None:
                continue
            if "\r" in str(v) or "\n" in str(v):
                raise ValueError("Invalid header value")
            lines.append(f"{k}: {v}\r\n")
        lines.append("\r\n")
        return "".join(lines).encode("ascii")

    def _build_response(
        self,
        status: int,
        body: str | bytes | dict[str, Any] | None = None,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: Optional[dict[str, str]] = None,
        reason: Optional[str] = None,
    ) -> bytes:
        if body is None:
            body_bytes = b""
        elif isinstance(body, dict):
            body_bytes = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body_bytes = body.encode("utf-8")
        else:
            body_bytes = body

        hdrs = {
            "Content-Type": content_type,
            "Content-Length": str(len(body_bytes)),
            "Connection": "close",
        }
        if extra_headers:
            hdrs.update(extra_headers)

        return self._build_headers_block(status, hdrs, reason=reason) + body_bytes

    async def _send_streaming_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        headers: Optional[dict[str, str]],
        body_iter: AsyncIterator[bytes],
        chunked: bool = True,
        reason: Optional[str] = None,
    ) -> None:
        """Send an internally-generated streaming response (e.g., SSE)."""
        hdrs = {
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
        if headers:
            hdrs.update(headers)
        hdrs.setdefault("Content-Type", "text/event-stream; charset=utf-8")
        if chunked:
            hdrs["Transfer-Encoding"] = "chunked"

        writer.write(self._build_headers_block(status, hdrs, reason=reason))
        await asyncio.wait_for(writer.drain(), timeout=WRITE_TIMEOUT_S)

        async for chunk in body_iter:
            if not chunk:
                continue
            if chunked:
                size = f"{len(chunk):X}\r\n".encode("ascii")
                writer.write(size + chunk + b"\r\n")
            else:
                writer.write(chunk)
            await asyncio.wait_for(writer.drain(), timeout=WRITE_TIMEOUT_S)

        if chunked:
            writer.write(b"0\r\n\r\n")
            await asyncio.wait_for(writer.drain(), timeout=WRITE_TIMEOUT_S)

    async def _relay_upstream_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        headers_list: list[tuple[str, str]],
        upstream_reader: asyncio.StreamReader,
        content_length: Optional[int],
    ) -> None:
        """Write upstream status/headers, then pass upstream body bytes through.

        Handles both Content-Length and Transfer-Encoding: chunked without
        re-chunking or decoding.
        """
        # Lowercase map for checks
        headers_lower = {k.lower(): v for k, v in headers_list}
        is_chunked = "chunked" in headers_lower.get("transfer-encoding", "").lower()

        # Compose headers (preserve original case)
        status_line = f"HTTP/1.1 {status} {reason or _http_reason_phrase(status)}\r\n"
        writer.write(status_line.encode("ascii"))
        for k, v in headers_list:
            writer.write(f"{k}: {v}\r\n".encode("latin-1", "strict"))
        writer.write(b"\r\n")
        await asyncio.wait_for(writer.drain(), timeout=WRITE_TIMEOUT_S)

        # Body relay
        if is_chunked:
            # Relay chunked framing verbatim until final 0-size chunk + trailers
            while True:
                size_line = await upstream_reader.readline()
                if not size_line:
                    break  # upstream closed unexpectedly
                writer.write(size_line)
                # parse size to know when to finish
                try:
                    hex_size = size_line.strip().split(b";", 1)[0]
                    size = int(hex_size, 16)
                except Exception:
                    size = None
                if size == 0:
                    # forward any trailing headers then final CRLF
                    while True:
                        trailer = await upstream_reader.readline()
                        writer.write(trailer)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    await writer.drain()
                    break
                if size is not None and size >= 0:
                    data = await upstream_reader.readexactly(size)
                    writer.write(data)
                    crlf = await upstream_reader.readline()
                    writer.write(crlf)
                else:
                    # If size couldn't be parsed, best-effort passthrough a single chunk
                    data = await upstream_reader.read(STREAM_CHUNK)
                    if not data:
                        break
                    writer.write(data)
                await writer.drain()
        else:
            if content_length is not None:
                remaining = content_length
                while remaining > 0:
                    n = min(STREAM_CHUNK, remaining)
                    chunk = await upstream_reader.readexactly(n)
                    writer.write(chunk)
                    await writer.drain()
                    remaining -= len(chunk)
            else:
                # read until EOF
                while True:
                    chunk = await upstream_reader.read(STREAM_CHUNK)
                    if not chunk:
                        break
                    writer.write(chunk)
                    await writer.drain()

    # -------- Connection handler --------
    def _reject_non_json_post(self, ctype: str, parsed_json: Any) -> bytes | None:
        """Response rejecting a POST that does not carry a JSON object body, or None.

        Every POST route is a JSON API, so the body contract is enforced here
        rather than in each handler. This is also the browser boundary: a
        cross-origin request a browser sends without a preflight can only carry
        a `text/plain`, form or multipart body, so refusing anything but
        `application/json` before the handler runs means such a request never
        reaches the bridge, whatever the handler would otherwise infer from the
        URL alone. `OPTIONS` is 405, so a preflighted request is never sent.
        """
        if not ctype.startswith("application/json"):
            return self._build_response(
                415,
                {
                    "error": {
                        "message": "Content-Type must be application/json",
                        "type": "invalid_request_error",
                        "code": 415,
                    }
                },
            )
        if not isinstance(parsed_json, dict):
            return self._build_response(
                400,
                {
                    "error": {
                        "message": "Request body must be a JSON object",
                        "type": "invalid_request_error",
                        "code": 400,
                    }
                },
            )
        return None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        t0 = time.monotonic()
        try:
            if self.peer_user is not None:
                check = check_connection(
                    writer.get_extra_info("socket"), self.peer_user, self.read_table
                )
                if check.action == "close":
                    print(f"connection closed unread: {check.reason}")
                    return
                if check.action == "refuse":
                    await self._refuse(reader, writer, check.reason or "")
                    return

            method, full_path, http_version, headers, body = await self._parse_request(
                reader, writer
            )
            parsed = urlparse(full_path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)

            # No browser clients, so no preflight: OPTIONS is not a served method
            if method == "OPTIONS":
                response_bytes = self._build_response(
                    405, b"", "text/plain", {"Allow": ", ".join(self.routes)}
                )
                writer.write(response_bytes)
                await writer.drain()
                return

            # Find handler
            handler = self._find_handler(method, path)
            if handler:
                # Build request context for handler
                request_data: dict[str, Any] = {
                    "method": method,
                    "path": path,  # decoded path
                    "full_path": full_path,  # includes query
                    "query": query,  # dict[str, list[str]]
                    "http_version": http_version,
                    "headers": headers,  # lowercase keys
                    "raw_body": body,
                    "json": None,
                    "text": None,
                }

                ctype = headers.get("content-type", "")
                if body:
                    if ctype.startswith("application/json"):
                        try:
                            request_data["json"] = json.loads(body.decode("utf-8"))
                        except Exception:
                            request_data["text"] = body.decode(
                                "utf-8", errors="replace"
                            )
                    elif ctype.startswith("text/"):
                        request_data["text"] = body.decode("utf-8", errors="replace")

                if method == "POST":
                    rejection = self._reject_non_json_post(ctype, request_data["json"])
                    if rejection is not None:
                        writer.write(rejection)
                        await writer.drain()
                        return

                # Call handler
                response = await handler(request_data)

                # Relay upstream?
                if "_relay" in response:
                    rinfo = response["_relay"]
                    await self._relay_upstream_response(
                        writer=writer,
                        status=int(rinfo.get("status", 200)),
                        reason=rinfo.get("reason", ""),
                        headers_list=rinfo.get("headers_list", []),
                        upstream_reader=rinfo["reader"],
                        content_length=rinfo.get("content_length"),
                    )
                # Streaming from local generator?
                elif "body_iter" in response:
                    await self._send_streaming_response(
                        writer=writer,
                        status=response.get("status", 200),
                        headers=response.get("headers", {}),
                        body_iter=response["body_iter"],
                        chunked=response.get("chunked", True),
                        reason=response.get("reason"),
                    )
                else:
                    # Normal response
                    status = response.get("status", 200)
                    body_data = response.get("body")
                    content_type = response.get(
                        "content_type", "application/json; charset=utf-8"
                    )
                    headers_extra = response.get("headers", {})
                    resp_bytes = self._build_response(
                        status,
                        body_data,
                        content_type,
                        headers_extra,
                        reason=response.get("reason"),
                    )
                    writer.write(resp_bytes)
            else:
                # 404
                error_response = {
                    "error": {
                        "message": f"Path {path} not found",
                        "type": "not_found",
                        "code": 404,
                    }
                }
                writer.write(self._build_response(404, error_response))

            await writer.drain()
        except Exception as e:
            try:
                err = {
                    "error": {"message": str(e), "type": "internal_error", "code": 500}
                }
                writer.write(self._build_response(500, err))
                await writer.drain()
            except Exception:
                pass
        finally:
            dur_ms = int((time.monotonic() - t0) * 1000)
            try:
                peer = writer.get_extra_info("peername")
                print(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')} - {peer} handled in {dur_ms} ms"
                )
            except Exception:
                pass
            try:
                writer.close()
                await writer.wait_closed()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    async def _refuse(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, message: str
    ) -> None:
        """Answer a connection the proxy does not serve with HTTP 403.

        The request is read within the usual limits, so the client receives the
        response rather than a reset, and discarded unparsed.
        """
        try:
            await self._parse_request(reader, writer)
        except Exception:
            pass
        writer.write(
            self._build_response(
                403,
                {
                    "error": {
                        "type": "permission_error",
                        "code": 403,
                        "message": message,
                    }
                },
            )
        )
        await writer.drain()

    # -------- Lifecycle --------
    async def start(self) -> None:
        if self.peer_user is not None:
            await self._start_for_peer_user(self.peer_user)
            return
        self.server = await asyncio.start_server(
            self._handle_client, self.host, self.port
        )
        print(f"Server running on http://{self.host}:{self.port}")
        async with self.server:
            await self.server.serve_forever()

    async def _start_for_peer_user(self, user: PeerUser) -> None:
        """Serve `user` on both loopback addresses.

        Binds `127.0.0.1`, then `[::1]` at the same port, so no other user can
        listen at either address where `localhost` may lead. A sandbox with no
        IPv6 loopback is served on `127.0.0.1` alone. Prints the listening line
        the bridge waits for, flushed, once both listen and before accepting.

        Raises:
            ProxyStartError: An address cannot be bound.
        """
        ipv4 = _listen(socket.AF_INET, "127.0.0.1", self.port)
        self.port = ipv4.getsockname()[1]
        try:
            ipv6: socket.socket | None = _listen(socket.AF_INET6, "::1", self.port)
        except ProxyStartError as ex:
            if ex.errno not in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
                ipv4.close()
                raise
            ipv6 = None
        self.servers = [
            await asyncio.start_server(
                self._handle_client, sock=sock, start_serving=False
            )
            for sock in (ipv4, ipv6)
            if sock is not None
        ]
        addresses = (
            f"127.0.0.1:{self.port} and [::1]:{self.port}"
            if ipv6 is not None
            else f"127.0.0.1:{self.port}, no IPv6 loopback,"
        )
        print(f"{LISTENING_PREFIX}{addresses} for uid {user.uid}", flush=True)
        await asyncio.gather(*(server.serve_forever() for server in self.servers))

    async def stop(self) -> None:
        for server in [*self.servers, *([self.server] if self.server else [])]:
            server.close()
            await server.wait_closed()
        self.server = None
        self.servers = []


LISTENING_PREFIX = "model_proxy: listening on "
"""Start of the line a proxy given a user prints once it listens (bridge.py reads it)."""


class ProxyStartError(OSError):
    """The proxy cannot listen at one of its addresses."""

    def __str__(self) -> str:
        return str(self.strerror)


def _listen(family: socket.AddressFamily, host: str, port: int) -> socket.socket:
    """A socket listening at `host`, bound as asyncio binds (`SO_REUSEADDR`).

    Never `SO_REUSEPORT`, which would let another socket share the port. It
    listens before the proxy reports listening, so the port cannot be taken
    between the bind and the listen.

    Raises:
        ProxyStartError: The socket cannot be created, bound or listen.
    """
    display = f"[{host}]:{port}" if family == socket.AF_INET6 else f"{host}:{port}"
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
    except OSError as ex:
        raise ProxyStartError(
            ex.errno, f"cannot listen on {display}: {ex.strerror}"
        ) from None
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((host, port))
        sock.listen(100)
    except OSError as ex:
        sock.close()
        raise ProxyStartError(
            ex.errno, f"cannot listen on {display}: {ex.strerror}"
        ) from None
    return sock


def _http_date() -> str:
    return formatdate(timeval=None, usegmt=True)


def _http_reason_phrase(status: int) -> str:
    """Reason phrase for a status line, tolerant of non-standard codes.

    `HTTPStatus(status)` raises `ValueError` for codes outside the standard
    registry (e.g. Anthropic's 529 "overloaded", Cloudflare's 520-527). Those
    are legitimate statuses to forward faithfully, so fall back to a generic
    class phrase instead of letting the lookup raise — an unguarded raise here
    is caught by the request handler and downgraded to a 500, defeating status
    forwarding.
    """
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        if 500 <= status <= 599:
            return "Server Error"
        if 400 <= status <= 499:
            return "Client Error"
        return ""


# ---------- Forwarded provider errors ----------
# Mirror of inspect_ai.agent._bridge._errors.PROVIDER_ERROR_KEY. The proxy is a
# separate shipped binary that cannot import inspect_ai, so the constant is
# duplicated here — keep the two in sync.
PROVIDER_ERROR_KEY = "__inspect_provider_error__"

# Status used when the host could not recover a provider HTTP status (e.g. an
# error raised by our own request translation rather than by the provider). 400
# fails fast without inviting client retry loops on a deterministic error.
_DEFAULT_ERROR_STATUS = 400


def _provider_error(result: Any) -> Optional[dict[str, Any]]:
    """Return the forwarded provider-error payload if present in a service result."""
    if isinstance(result, dict):
        payload = result.get(PROVIDER_ERROR_KEY)
        if isinstance(payload, dict):
            return payload
    return None


async def model_proxy_server(
    port: int,
    call_bridge_model_service_async: Any = None,
    peer_user: PeerUser | None = None,
    read_table: TableReader = read_table,
) -> AsyncHTTPServer:
    """Create and configure the model proxy server.

    Args:
        port: Port to run the server on
        call_bridge_model_service_async: Optional bridge service function for testing
        peer_user: The only user whose connections are served, on both loopback
            addresses, or None to serve any connection on `127.0.0.1`
        read_table: Reads a socket table for the peer check (for testing)

    Returns:
        Configured AsyncHTTPServer instance
    """
    # get generate method if not provided (for testing)
    call_bridge_model_service_async = (
        call_bridge_model_service_async or _call_bridge_model_service_async
    )

    # setup server
    server = AsyncHTTPServer(port=port, peer_user=peer_user, read_table=read_table)

    def _json_body(request: dict[str, Any]) -> dict[str, Any]:
        body = request.get("json")
        return body if isinstance(body, dict) else {}

    def _has_model(json_body: dict[str, Any]) -> bool:
        model = json_body.get("model")
        return isinstance(model, str) and bool(model.strip())

    def _openai_missing_param(param: str) -> dict[str, Any]:
        return {
            "status": 400,
            "body": {
                "error": {
                    "message": f"Missing required parameter: '{param}'.",
                    "type": "invalid_request_error",
                    "param": param,
                    "code": "missing_required_parameter",
                }
            },
        }

    def _anthropic_missing_param(param: str) -> dict[str, Any]:
        return {
            "status": 400,
            "body": {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": f"Missing required parameter: '{param}'.",
                },
            },
        }

    def _google_missing_model() -> dict[str, Any]:
        return {
            "status": 400,
            "body": {
                "error": {
                    "code": 400,
                    "message": "Missing required model in request path.",
                    "status": "INVALID_ARGUMENT",
                }
            },
        }

    @server.route("/v1/responses", method="POST")
    async def responses(request: dict[str, Any]) -> dict[str, Any]:
        try:
            json_body = _json_body(request)
            if not _has_model(json_body):
                return _openai_missing_param("model")
            if json_body.get("input") is None:
                return _openai_missing_param("input")
            stream = json_body.get("stream", False)

            completion = await call_bridge_model_service_async(
                "generate_responses", json_data=json_body, headers=request["headers"]
            )

            error = _provider_error(completion)
            if error is not None:
                status = error.get("status") or _DEFAULT_ERROR_STATUS
                body = error.get("body")
                return {
                    "status": status,
                    "body": openai_error_body(
                        status,
                        error.get("message") or "",
                        body if isinstance(body, dict) else None,
                    ),
                }

            if stream:

                async def stream_response() -> AsyncIterator[bytes]:
                    # Parse the completion as a dict
                    resp = (
                        completion
                        if isinstance(completion, dict)
                        else json.loads(completion)
                    )

                    for event in responses_events(resp):
                        yield event

                return {
                    "status": 200,
                    "body_iter": stream_response(),
                    "headers": {
                        "Content-Type": "text/event-stream; charset=utf-8",
                        "Cache-Control": "no-cache",
                    },
                    "chunked": True,
                }
            else:
                return {"status": 200, "body": completion}

        except Exception as ex:
            return _request_failed(ex, openai_error_body)

    @server.route("/v1/chat/completions", method="POST")
    async def chat_completions(request: dict[str, Any]) -> dict[str, Any]:
        try:
            json_body = _json_body(request)
            if not _has_model(json_body):
                return _openai_missing_param("model")
            if json_body.get("messages") is None:
                return _openai_missing_param("messages")
            stream = json_body.get("stream", False)

            # the openai codex cli seems to have a bug that causes
            # it to concatenate the 'arguments' of multiple tool_calls
            # when receiving them w/ stream=True (reproduced this as
            # well w/ the SDK going live against the ChatCompletion
            # API). Disable so we can side-step the bug.
            json_body["parallel_tool_calls"] = False

            completion = await call_bridge_model_service_async(
                "generate_completions", json_data=json_body, headers=request["headers"]
            )

            error = _provider_error(completion)
            if error is not None:
                status = error.get("status") or _DEFAULT_ERROR_STATUS
                body = error.get("body")
                return {
                    "status": status,
                    "body": openai_error_body(
                        status,
                        error.get("message") or "",
                        body if isinstance(body, dict) else None,
                    ),
                }

            if stream:

                async def stream_response() -> AsyncIterator[bytes]:
                    # Parse the completion as a dict
                    chat_completion = (
                        completion
                        if isinstance(completion, dict)
                        else json.loads(completion)
                    )

                    for event in chat_completions_events(json_body, chat_completion):
                        yield event

                return {
                    "status": 200,
                    "body_iter": stream_response(),
                    "headers": {
                        "Content-Type": "text/event-stream; charset=utf-8",
                        "Cache-Control": "no-cache",
                    },
                    "chunked": True,
                }
            else:
                return {"status": 200, "body": completion}
        except Exception as ex:
            return _request_failed(ex, openai_error_body)

    @server.route("/v1/messages", method="POST")
    async def anthropic(request: dict[str, Any]) -> dict[str, Any]:
        try:
            json_body = _json_body(request)
            if not _has_model(json_body):
                return _anthropic_missing_param("model")
            if json_body.get("messages") is None:
                return _anthropic_missing_param("messages")
            stream = json_body.get("stream", False)

            if stream:

                async def stream_response() -> AsyncIterator[bytes]:
                    # 1. Send message_start immediately (before awaiting completion)
                    #    so clients see data on the connection right away.
                    yield anthropic_message_start(json_body)

                    # 2. Await the actual completion, sending pings to keep alive.
                    #    try/finally ensures the task is cancelled if the
                    #    generator is abandoned (e.g. client disconnect).
                    PING_INTERVAL_S = 5.0
                    task = asyncio.create_task(
                        call_bridge_model_service_async(
                            "generate_anthropic",
                            json_data=json_body,
                            headers=request["headers"],
                        )
                    )
                    try:
                        while not task.done():
                            try:
                                await asyncio.wait_for(
                                    asyncio.shield(task), timeout=PING_INTERVAL_S
                                )
                            except asyncio.TimeoutError:
                                yield anthropic_ping()
                        completion = task.result()
                    except BaseException:
                        if not task.done():
                            task.cancel()
                            try:
                                await task
                            except asyncio.CancelledError:
                                pass
                        raise

                    # A forwarded provider error arrives after message_start has
                    # already been sent, so surface it as an SSE error event.
                    error = _provider_error(completion)
                    if error is not None:
                        status = error.get("status") or _DEFAULT_ERROR_STATUS
                        yield anthropic_error_event(status, error.get("message") or "")
                        return

                    try:
                        # Parse the completion as a dict
                        message = (
                            completion
                            if isinstance(completion, dict)
                            else json.loads(completion)
                        )
                    except (json.JSONDecodeError, TypeError) as e:
                        # Send error event if we can't parse the response
                        error_event = {
                            "type": "error",
                            "error": {
                                "type": "invalid_response_error",
                                "message": f"Failed to parse response: {str(e)}",
                            },
                        }
                        yield f"event: error\ndata: {json.dumps(error_event)}\n\n".encode(
                            "utf-8"
                        )
                        return

                    for event in anthropic_message_events(message):
                        yield event
                        await asyncio.sleep(0)  # Yield to event loop

                return {
                    "status": 200,
                    "body_iter": stream_response(),
                    "headers": {
                        "Content-Type": "text/event-stream; charset=utf-8",
                        "Cache-Control": "no-cache",
                    },
                    "chunked": True,
                }
            else:
                completion = await call_bridge_model_service_async(
                    "generate_anthropic",
                    json_data=json_body,
                    headers=request["headers"],
                )
                error = _provider_error(completion)
                if error is not None:
                    status = error.get("status") or _DEFAULT_ERROR_STATUS
                    return {
                        "status": status,
                        "body": anthropic_error_body(
                            status, error.get("message") or ""
                        ),
                    }
                return {"status": 200, "body": completion}
        except Exception as ex:
            return _request_failed(ex, anthropic_error_body)

    # ---------- Google Gemini API routes ----------
    # Route patterns for Google's Gemini API using wildcard matching
    # Supports: /v1beta/models/{model}:generateContent, /v1/models/{model}:generateContent
    # and /models/{model}:generateContent

    def _extract_model_from_google_path(path: str) -> str | None:
        """Extract model name from Google API path.

        Examples:
            /v1beta/models/gemini-2.5-pro:generateContent -> gemini-2.5-pro
            /v1/models/gemini-2.5-pro:generateContent -> gemini-2.5-pro
            /models/gemini-2.5-flash:streamGenerateContent -> gemini-2.5-flash
        """
        match = re.search(r"models/([^/:]+)", path)
        return match.group(1) if match else None

    @server.route("/v1beta/models/*", method="POST")
    @server.route("/v1/models/*", method="POST")
    @server.route("/models/*", method="POST")
    async def google_generate_content(request: dict[str, Any]) -> dict[str, Any]:
        try:
            path = request.get("path", "")
            json_body = _json_body(request)

            is_streaming = ":streamGenerateContent" in path

            model_name = _extract_model_from_google_path(path)
            if model_name is None:
                return _google_missing_model()
            json_body["model"] = model_name

            completion = await call_bridge_model_service_async(
                "generate_google", json_data=json_body
            )

            error = _provider_error(completion)
            if error is not None:
                status = error.get("status") or _DEFAULT_ERROR_STATUS
                return {
                    "status": status,
                    "body": google_error_body(status, error.get("message") or ""),
                }

            resp = (
                completion if isinstance(completion, dict) else json.loads(completion)
            )

            if not is_streaming:
                return {"status": 200, "body": resp}

            async def single_chunk_stream() -> AsyncIterator[bytes]:
                for event in google_events(resp):
                    yield event

            return {
                "status": 200,
                "body_iter": single_chunk_stream(),
                "headers": {
                    "Content-Type": "text/event-stream; charset=utf-8",
                    "Cache-Control": "no-cache",
                },
                "chunked": True,
            }

        except Exception as ex:
            return _request_failed(ex, google_error_body)

    # -------- MCP HTTP Server Endpoint --------

    MCP_PROTOCOL_VERSION = "2025-03-26"

    def _jsonrpc_response(req_id: Any, result: Any) -> dict[str, Any]:
        """Build a JSON-RPC 2.0 success response."""
        return {
            "status": 200,
            "body": {"jsonrpc": "2.0", "id": req_id, "result": result},
            "headers": {
                "Content-Type": "application/json",
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            },
        }

    def _jsonrpc_error(
        req_id: Any, code: int, message: str, data: Any = None
    ) -> dict[str, Any]:
        """Build a JSON-RPC 2.0 error response."""
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {
            "status": 200,
            "body": {"jsonrpc": "2.0", "id": req_id, "error": error},
            "headers": {
                "Content-Type": "application/json",
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            },
        }

    @server.route("/mcp/*", method="GET")
    async def mcp_endpoint_get(_request: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": 405,
            "headers": {
                "Allow": "POST",
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            },
        }

    @server.route("/mcp/*", method="POST")
    async def mcp_endpoint(request: dict[str, Any]) -> dict[str, Any]:
        """MCP HTTP server endpoint implementing JSON-RPC 2.0 over HTTP.

        Routes: /mcp/{server_name}
        Handles: initialize, notifications/initialized, tools/list, tools/call
        """
        try:
            # Extract server name from path: /mcp/{server_name}
            path = request.get("path", "")
            if "/mcp/" in path:
                server_name = path.split("/mcp/", 1)[1]
                # Remove any trailing slashes or path segments
                if "/" in server_name:
                    server_name = server_name.split("/")[0]
            else:
                return _jsonrpc_error(
                    None, -32600, "Invalid path: expected /mcp/{server_name}"
                )

            json_body = request.get("json", {}) or {}
            method = json_body.get("method")
            req_id = json_body.get("id")

            if method == "initialize":
                return _jsonrpc_response(
                    req_id,
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": server_name, "version": "1.0.0"},
                    },
                )

            elif method == "notifications/initialized":
                # Notifications don't get a response
                return {"status": 202}

            elif method == "tools/list":
                tools = await call_bridge_model_service_async(
                    "list_tools", server=server_name
                )
                return _jsonrpc_response(req_id, {"tools": tools})

            elif method == "tools/call":
                params = json_body.get("params", {})
                tool_name = params.get("name")
                arguments = params.get("arguments", {})

                if not tool_name:
                    return _jsonrpc_error(req_id, -32602, "Missing 'name' in params")

                result = await call_bridge_model_service_async(
                    "call_tool",
                    server=server_name,
                    tool=tool_name,
                    arguments=arguments,
                )
                return _jsonrpc_response(
                    req_id, {"content": _mcp_tool_result_content(result)}
                )

            else:
                return _jsonrpc_error(req_id, -32601, f"Unknown method: {method}")

        except Exception as ex:
            return _jsonrpc_error(
                json_body.get("id") if "json_body" in dir() else None,
                -32603,
                str(ex),
            )

    # return configured server
    return server


def _mcp_tool_result_content(result: JsonValue) -> JsonValue:
    match result:
        case str():
            return [{"type": "text", "text": result}]
        case _:
            return _mcp_tool_content_block(result)


def _mcp_tool_content_block(content: JsonValue) -> JsonValue:
    return content


async def run_model_proxy_server() -> None:
    """Run the model proxy server.

    An error reaching here means the proxy cannot serve: it could not start, or
    its server stopped. The process exits, and the bridge fails the sample with
    its stderr. An error serving one request is answered in its handler instead.
    """
    # determine port
    port = int(os.getenv("BRIDGE_MODEL_SERVICE_PORT", "13131"))

    try:
        # resolved before binding, so a proxy that cannot serve its user never listens
        user = os.getenv(PEER_USER_ENV)
        peer_user = resolve_peer_user(user) if user else None
        server = await model_proxy_server(port, peer_user=peer_user)
        await server.start()
    except (ValueError, ProxyStartError) as ex:
        sys.stderr.write(f"model_proxy: {ex}\n")
        sys.stderr.flush()
        os._exit(1)
    except Exception as ex:
        sys.stderr.write(f"Unexpected error running model proxy: {ex}\n")
        sys.stderr.write(traceback.format_exc())
        sys.stderr.flush()
        os._exit(1)


def _request_failed(
    ex: Exception, error_body: Callable[[int, str], dict[str, Any]]
) -> dict[str, Any]:
    """Answer a generation request that failed in the proxy with an error response.

    The failure is written to stderr with its traceback, which the bridge logs
    as a warning, and the proxy keeps serving later requests. A reply that the
    host is ending the sample (`_TERMINATING_REPLY`) is not written: the host
    reports the termination itself. Provider errors do not come
    here: the host returns them as results, and the handlers forward them with
    the provider's status. What does is an error reply on the service's RPC
    channel or a failure in the proxy's own request handling, which carries no
    status, so it gets `_DEFAULT_ERROR_STATUS`, as a forwarded error without a
    status does.

    Args:
        ex: The exception raised while serving the request.
        error_body: Builds the error body in the route's API dialect.
    """
    if not (
        isinstance(ex, _ServiceErrorReply) and str(ex).startswith(_TERMINATING_REPLY)
    ):
        sys.stderr.write(f"Unexpected error during model proxy call: {ex}\n")
        sys.stderr.write(traceback.format_exc())
        sys.stderr.flush()
    return {
        "status": _DEFAULT_ERROR_STATUS,
        "body": error_body(_DEFAULT_ERROR_STATUS, f"Model proxy error: {ex}"),
    }


class _ServiceErrorReply(Exception):
    """An error reply from the bridge model service to a request."""


_TERMINATING_REPLY = "Terminating: "
"""Start of the service's error reply to a request that ends the sample.

The host's sandbox service dispatcher writes it (inspect_ai/util/_sandbox/service.py).
"""


async def _call_bridge_model_service_async(method: str, **params: Any) -> Any:
    from asyncio import sleep

    request_id = _write_bridge_model_service_request(method, **params)
    while True:
        await sleep(0.1)
        success, result = _read_bridge_model_service_response(request_id, method)
        if success:
            return result


def _write_bridge_model_service_request(method: str, **params: Any) -> str:
    """Write a request file for the bridge model service and return its id.

    A request file that cannot be written in full is removed before the error
    is raised: the service rereads an incomplete file until it is complete, and
    the proxy now answers the failed request and keeps serving, so nothing
    else would remove it.
    """
    from json import dump
    from uuid import uuid4

    requests_dir = _bridge_model_service_service_dir("requests")
    request_id = str(uuid4())
    request_data = dict(id=request_id, method=method, params=params)
    request_path = requests_dir / (request_id + ".json")
    try:
        with open(request_path, "w") as f:
            dump(request_data, f)
    except BaseException:
        request_path.unlink(missing_ok=True)
        raise
    return request_id


def _read_bridge_model_service_response(
    request_id: str, method: str
) -> tuple[bool, Any]:
    from json import JSONDecodeError, load

    responses_dir = _bridge_model_service_service_dir("responses")
    response_path = responses_dir / (request_id + ".json")
    if response_path.exists():
        # read and remove the file
        with open(response_path, "r") as f:
            # it's possible the file is still being written so
            # just catch and wait for another retry if this occurs
            try:
                response = load(f)
            except JSONDecodeError:
                return False, None
        response_path.unlink()

        # raise error if we have one
        if response.get("error", None) is not None:
            raise _ServiceErrorReply(response["error"])

        # return response if we have one
        elif "result" in response:
            return True, response["result"]

        # invalid response
        else:
            raise RuntimeError(
                "No error or result field in response for method " + method
            )
    else:
        return False, None


def _bridge_model_service_service_dir(subdir: str) -> Any:
    import os
    from pathlib import Path

    service_dir = Path("/var/tmp/sandbox-services/bridge_model_service")
    instance = os.environ.get("BRIDGE_MODEL_SERVICE_INSTANCE", None)
    if instance is not None:
        service_dir = service_dir / instance
    return service_dir / subdir


if __name__ == "__main__":
    asyncio.run(run_model_proxy_server())
