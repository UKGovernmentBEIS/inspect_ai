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
    Iterator,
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


def _openai_error_body(
    status: int, message: str, provider_body: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    """OpenAI-dialect error body (Chat Completions and Responses).

    ``provider_body`` is the provider's own error object when the host recovered
    one (an exhausted retry of an OpenAI-compatible endpoint, say). Its keys are
    forwarded verbatim over the dialect's own -- clients read ``code`` values such
    as ``insufficient_quota`` from it -- but the dialect's guaranteed keys stay
    present: a body that lacks ``message`` (a FastAPI ``{"detail": ...}``, an empty
    object) still yields the host's recovered message and a ``type``.
    """
    error: dict[str, Any] = {
        "message": message,
        "type": "invalid_request_error" if 400 <= status < 500 else "api_error",
        "param": None,
        "code": None,
    }
    if provider_body is not None:
        error.update(provider_body)
    return {"error": error}


# The inverse of `status_code_of`: every status that helper can derive from a
# provider error body must map back to its Anthropic error type here. A status
# missing from this table degrades to `api_error`, and on the STREAMING route
# that error type is the only machine-readable signal the client gets -- the
# HTTP status is already 200 by the time the error is known -- so a missing
# entry silently reclassifies a client error as a server error.
_ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    504: "timeout_error",
    529: "overloaded_error",
}


def _anthropic_error_body(status: int, message: str) -> dict[str, Any]:
    """Anthropic-dialect error body.

    An unlisted 4xx keeps a CLIENT classification rather than degrading to
    `api_error`: the SDK recognizes statuses the table does not name (422 ->
    `UnprocessableEntityError`), and Anthropic's error documentation permits
    `invalid_request_error` for other 4xx responses. Calling a client error a
    server error is the same defect the table above exists to prevent, one
    status further out.
    """
    kind = _ANTHROPIC_ERROR_TYPES.get(status)
    if kind is None:
        kind = "invalid_request_error" if 400 <= status < 500 else "api_error"
    return {
        "type": "error",
        "error": {
            "type": kind,
            "message": message,
        },
    }


_GOOGLE_ERROR_STATUS = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL",
    503: "UNAVAILABLE",
    504: "DEADLINE_EXCEEDED",
}


def _google_error_body(status: int, message: str) -> dict[str, Any]:
    """Google-dialect error body."""
    return {
        "error": {
            "code": status,
            "message": message,
            "status": _GOOGLE_ERROR_STATUS.get(status, "UNKNOWN"),
        }
    }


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

    def _sse_bytes(payload: dict[str, Any]) -> bytes:
        # data-only SSE, as used by OpenAI's Chat Completions stream
        # https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    def _iter_chunks(text: str, max_len: int = 48) -> Iterator[str]:
        # Simple fixed-width chunking; adjust max_len to change granularity
        for i in range(0, len(text), max_len):
            yield text[i : i + max_len]

    def _event_logprobs(raw_logprobs: Any) -> list[dict[str, Any]]:
        if not isinstance(raw_logprobs, list) or not raw_logprobs:
            return []
        result: list[dict[str, Any]] = []
        for entry in raw_logprobs:
            if not isinstance(entry, dict):
                return []
            token = entry.get("token")
            logprob = entry.get("logprob")
            if (
                not isinstance(token, str)
                or not isinstance(logprob, (int, float))
                or isinstance(logprob, bool)
            ):
                return []
            top_entries = entry.get("top_logprobs")
            top_logprobs: list[dict[str, Any]] = []
            if isinstance(top_entries, list):
                for top in top_entries:
                    if not isinstance(top, dict):
                        continue
                    top_token = top.get("token")
                    top_lp = top.get("logprob")
                    if (
                        isinstance(top_token, str)
                        and isinstance(top_lp, (int, float))
                        and not isinstance(top_lp, bool)
                    ):
                        top_logprobs.append({"token": top_token, "logprob": top_lp})
            result.append(
                {
                    "token": token,
                    "logprob": logprob,
                    "top_logprobs": top_logprobs,
                }
            )
        return result

    def _token_bytes(raw_logprobs: list[Any]) -> list[bytes] | None:
        token_bytes: list[bytes] = []
        for entry in raw_logprobs:
            if not isinstance(entry, dict):
                return None
            raw = entry.get("bytes")
            if not isinstance(raw, list):
                return None
            if any(
                not isinstance(b, int) or isinstance(b, bool) or not 0 <= b <= 255
                for b in raw
            ):
                return None
            token_bytes.append(bytes(raw))
        return token_bytes

    def _iter_text_chunks_with_logprobs(
        text: str, raw_logprobs: Any, max_len: int = 48
    ) -> tuple[list[tuple[str, list[dict[str, Any]]]], list[dict[str, Any]]]:
        event_lps = _event_logprobs(raw_logprobs)
        if not event_lps:
            return ([(chunk, []) for chunk in _iter_chunks(text, max_len)], [])

        joined = "".join(lp["token"] for lp in event_lps)
        units: list[tuple[str, list[dict[str, Any]]]] = []
        matched_len = 0

        if text.startswith(joined):
            units = [(lp["token"], [lp]) for lp in event_lps]
            matched_len = len(joined)
        else:
            tok_bytes = _token_bytes(raw_logprobs)
            if tok_bytes is None:
                return ([(chunk, []) for chunk in _iter_chunks(text, max_len)], [])
            try:
                decoded = b"".join(tok_bytes).decode("utf-8")
            except UnicodeDecodeError:
                return ([(chunk, []) for chunk in _iter_chunks(text, max_len)], [])
            if not text.startswith(decoded):
                return ([(chunk, []) for chunk in _iter_chunks(text, max_len)], [])

            # Group consecutive tokens into minimal valid UTF-8 sequences so a
            # multi-byte character split across BPE tokens is never torn across deltas.
            pending_bytes = bytearray()
            pending_lps: list[dict[str, Any]] = []
            for tb, lp in zip(tok_bytes, event_lps, strict=True):
                pending_bytes.extend(tb)
                pending_lps.append(lp)
                try:
                    unit_text = pending_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                units.append((unit_text, pending_lps))
                pending_bytes = bytearray()
                pending_lps = []
            if pending_lps:
                return ([(chunk, []) for chunk in _iter_chunks(text, max_len)], [])
            matched_len = len(decoded)

        chunks: list[tuple[str, list[dict[str, Any]]]] = []
        cur_texts: list[str] = []
        cur_lps: list[dict[str, Any]] = []
        cur_len = 0
        for unit_text, unit_lps in units:
            if cur_lps and cur_len + len(unit_text) > max_len:
                chunks.append(("".join(cur_texts), cur_lps))
                cur_texts = []
                cur_lps = []
                cur_len = 0
            cur_texts.append(unit_text)
            cur_lps.extend(unit_lps)
            cur_len += len(unit_text)
        if cur_lps:
            chunks.append(("".join(cur_texts), cur_lps))

        remainder = text[matched_len:]
        if remainder:
            for chunk in _iter_chunks(remainder, max_len):
                chunks.append((chunk, []))

        return chunks, event_lps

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
                    "body": _openai_error_body(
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

                    # Helper to create SSE event
                    def _sse_event(
                        event_type: str, data: dict[str, Any], seq_num: int
                    ) -> bytes:
                        return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode(
                            "utf-8"
                        )

                    seq_num = 0

                    # Like the real API, created/in_progress carry no results yet:
                    # items arrive via output_item.added (openai >= 3.31 rejects
                    # an added index that the snapshot already holds).
                    in_progress_resp = {
                        **resp,
                        "status": "in_progress",
                        "output": [],
                        "usage": None,
                        "incomplete_details": None,
                    }

                    # 1. response.created event
                    seq_num += 1
                    yield _sse_event(
                        "response.created",
                        {
                            "response": in_progress_resp,
                            "sequence_number": seq_num,
                            "type": "response.created",
                        },
                        seq_num,
                    )

                    # 2. response.in_progress event
                    seq_num += 1
                    yield _sse_event(
                        "response.in_progress",
                        {
                            "response": in_progress_resp,
                            "sequence_number": seq_num,
                            "type": "response.in_progress",
                        },
                        seq_num,
                    )

                    # 3. Process each output item
                    for output_index, output_item in enumerate(resp.get("output", [])):
                        # Use dict directly - output_item is a dict
                        item_id = output_item.get("id", f"item_{output_index}")
                        item_type = output_item.get("type")

                        # 3a. response.output_item.added
                        seq_num += 1
                        # Set initial status to in_progress for streaming
                        item_dict = dict(output_item)
                        if "status" in item_dict:
                            item_dict["status"] = "in_progress"

                        yield _sse_event(
                            "response.output_item.added",
                            {
                                "item": item_dict,
                                "output_index": output_index,
                                "sequence_number": seq_num,
                                "type": "response.output_item.added",
                            },
                            seq_num,
                        )

                        # Process based on item type
                        if item_type == "message":
                            # Process message content - content is a list of dicts
                            for content_index, content in enumerate(
                                output_item.get("content", [])
                            ):
                                content_type = content.get("type")

                                # 3b. response.content_part.added
                                seq_num += 1
                                content_dict = dict(content)
                                if content_type == "output_text":
                                    # Clear text and logprobs for streaming
                                    content_dict["text"] = ""
                                    if "logprobs" in content_dict:
                                        content_dict["logprobs"] = []
                                elif content_type == "refusal":
                                    content_dict["refusal"] = ""

                                yield _sse_event(
                                    "response.content_part.added",
                                    {
                                        "item_id": item_id,
                                        "output_index": output_index,
                                        "content_index": content_index,
                                        "part": content_dict,
                                        "sequence_number": seq_num,
                                        "type": "response.content_part.added",
                                    },
                                    seq_num,
                                )

                                # Stream content
                                if content_type == "output_text":
                                    text = content.get("text", "")
                                    text_chunks, done_logprobs = (
                                        _iter_text_chunks_with_logprobs(
                                            text, content.get("logprobs")
                                        )
                                    )
                                    # Stream text in chunks aligned to token boundaries
                                    for chunk, chunk_logprobs in text_chunks:
                                        seq_num += 1
                                        yield _sse_event(
                                            "response.output_text.delta",
                                            {
                                                "item_id": item_id,
                                                "output_index": output_index,
                                                "content_index": content_index,
                                                "delta": chunk,
                                                "logprobs": chunk_logprobs,
                                                "sequence_number": seq_num,
                                                "type": "response.output_text.delta",
                                            },
                                            seq_num,
                                        )

                                    # Text done event
                                    seq_num += 1
                                    yield _sse_event(
                                        "response.output_text.done",
                                        {
                                            "item_id": item_id,
                                            "output_index": output_index,
                                            "content_index": content_index,
                                            "text": text,
                                            "logprobs": done_logprobs,
                                            "sequence_number": seq_num,
                                            "type": "response.output_text.done",
                                        },
                                        seq_num,
                                    )

                                elif content_type == "refusal":
                                    refusal_text = content.get("refusal", "")
                                    # Stream refusal in chunks
                                    for chunk in _iter_chunks(refusal_text):
                                        seq_num += 1
                                        yield _sse_event(
                                            "response.refusal.delta",
                                            {
                                                "item_id": item_id,
                                                "output_index": output_index,
                                                "content_index": content_index,
                                                "delta": chunk,
                                                "sequence_number": seq_num,
                                                "type": "response.refusal.delta",
                                            },
                                            seq_num,
                                        )

                                    # Refusal done event
                                    seq_num += 1
                                    yield _sse_event(
                                        "response.refusal.done",
                                        {
                                            "item_id": item_id,
                                            "output_index": output_index,
                                            "content_index": content_index,
                                            "refusal": refusal_text,
                                            "sequence_number": seq_num,
                                            "type": "response.refusal.done",
                                        },
                                        seq_num,
                                    )

                                # 3c. response.content_part.done
                                seq_num += 1
                                yield _sse_event(
                                    "response.content_part.done",
                                    {
                                        "item_id": item_id,
                                        "output_index": output_index,
                                        "content_index": content_index,
                                        "part": content,
                                        "sequence_number": seq_num,
                                        "type": "response.content_part.done",
                                    },
                                    seq_num,
                                )

                        elif item_type == "function_call":
                            # Handle function call streaming
                            arguments = output_item.get("arguments", "")

                            # Stream function arguments
                            for chunk in _iter_chunks(arguments, max_len=32):
                                seq_num += 1
                                yield _sse_event(
                                    "response.function_call_arguments.delta",
                                    {
                                        "item_id": item_id,
                                        "output_index": output_index,
                                        "delta": chunk,
                                        "sequence_number": seq_num,
                                        "type": "response.function_call_arguments.delta",
                                    },
                                    seq_num,
                                )

                            # Function arguments done
                            seq_num += 1
                            yield _sse_event(
                                "response.function_call_arguments.done",
                                {
                                    "item_id": item_id,
                                    "output_index": output_index,
                                    "arguments": arguments,
                                    "sequence_number": seq_num,
                                    "type": "response.function_call_arguments.done",
                                },
                                seq_num,
                            )

                        elif item_type == "computer_call":
                            # Computer calls complete immediately (no streaming)
                            pass

                        elif item_type == "reasoning":
                            # Handle reasoning item streaming
                            if output_item.get("content"):
                                for reasoning_idx, reasoning_content in enumerate(
                                    output_item.get("content", [])
                                ):
                                    if (
                                        reasoning_content.get("type")
                                        == "reasoning_text"
                                    ):
                                        text = reasoning_content.get("text", "")
                                        # Stream reasoning text
                                        for chunk in _iter_chunks(text):
                                            seq_num += 1
                                            yield _sse_event(
                                                "response.reasoning_text.delta",
                                                {
                                                    "item_id": item_id,
                                                    "output_index": output_index,
                                                    "content_index": reasoning_idx,
                                                    "delta": chunk,
                                                    "sequence_number": seq_num,
                                                    "type": "response.reasoning_text.delta",
                                                },
                                                seq_num,
                                            )

                                        # Reasoning text done
                                        seq_num += 1
                                        yield _sse_event(
                                            "response.reasoning_text.done",
                                            {
                                                "item_id": item_id,
                                                "output_index": output_index,
                                                "content_index": reasoning_idx,
                                                "text": text,
                                                "sequence_number": seq_num,
                                                "type": "response.reasoning_text.done",
                                            },
                                            seq_num,
                                        )

                            # Handle reasoning summary if present
                            if output_item.get("summary"):
                                for summary_index, summary_part in enumerate(
                                    output_item.get("summary", [])
                                ):
                                    # Add summary part
                                    seq_num += 1
                                    yield _sse_event(
                                        "response.reasoning_summary_part.added",
                                        {
                                            "item_id": item_id,
                                            "output_index": output_index,
                                            "summary_index": summary_index,
                                            "part": summary_part,
                                            "sequence_number": seq_num,
                                            "type": "response.reasoning_summary_part.added",
                                        },
                                        seq_num,
                                    )

                                    if summary_part.get("type") == "summary_text":
                                        text = summary_part.get("text", "")
                                        # Stream summary text
                                        for chunk in _iter_chunks(text):
                                            seq_num += 1
                                            yield _sse_event(
                                                "response.reasoning_summary_text.delta",
                                                {
                                                    "item_id": item_id,
                                                    "output_index": output_index,
                                                    "summary_index": summary_index,
                                                    "delta": chunk,
                                                    "sequence_number": seq_num,
                                                    "type": "response.reasoning_summary_text.delta",
                                                },
                                                seq_num,
                                            )

                                        # Summary text done
                                        seq_num += 1
                                        yield _sse_event(
                                            "response.reasoning_summary_text.done",
                                            {
                                                "item_id": item_id,
                                                "output_index": output_index,
                                                "summary_index": summary_index,
                                                "text": text,
                                                "sequence_number": seq_num,
                                                "type": "response.reasoning_summary_text.done",
                                            },
                                            seq_num,
                                        )

                                    # Summary part done
                                    seq_num += 1
                                    yield _sse_event(
                                        "response.reasoning_summary_part.done",
                                        {
                                            "item_id": item_id,
                                            "output_index": output_index,
                                            "summary_index": summary_index,
                                            "part": summary_part,
                                            "sequence_number": seq_num,
                                            "type": "response.reasoning_summary_part.done",
                                        },
                                        seq_num,
                                    )

                        elif item_type == "file_search_call":
                            # File search events
                            seq_num += 1
                            yield _sse_event(
                                "response.file_search_call.in_progress",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.file_search_call.in_progress",
                                },
                                seq_num,
                            )

                            seq_num += 1
                            yield _sse_event(
                                "response.file_search_call.searching",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.file_search_call.searching",
                                },
                                seq_num,
                            )

                            seq_num += 1
                            yield _sse_event(
                                "response.file_search_call.completed",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.file_search_call.completed",
                                },
                                seq_num,
                            )

                        elif item_type == "web_search_call":
                            # Web search events
                            seq_num += 1
                            yield _sse_event(
                                "response.web_search_call.in_progress",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.web_search_call.in_progress",
                                },
                                seq_num,
                            )

                            seq_num += 1
                            yield _sse_event(
                                "response.web_search_call.searching",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.web_search_call.searching",
                                },
                                seq_num,
                            )

                            seq_num += 1
                            yield _sse_event(
                                "response.web_search_call.completed",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.web_search_call.completed",
                                },
                                seq_num,
                            )

                        elif item_type == "image_generation_call":
                            # Image generation events
                            seq_num += 1
                            yield _sse_event(
                                "response.image_generation_call.in_progress",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.image_generation_call.in_progress",
                                },
                                seq_num,
                            )

                            seq_num += 1
                            yield _sse_event(
                                "response.image_generation_call.generating",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.image_generation_call.generating",
                                },
                                seq_num,
                            )

                            # Could simulate partial images here if result is available

                            seq_num += 1
                            yield _sse_event(
                                "response.image_generation_call.completed",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.image_generation_call.completed",
                                },
                                seq_num,
                            )

                        elif item_type == "code_interpreter_call":
                            # Code interpreter events
                            seq_num += 1
                            yield _sse_event(
                                "response.code_interpreter_call.in_progress",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.code_interpreter_call.in_progress",
                                },
                                seq_num,
                            )

                            # Stream code if available
                            code = item_dict.get("code", "")
                            if code:
                                for chunk in _iter_chunks(code):
                                    seq_num += 1
                                    yield _sse_event(
                                        "response.code_interpreter_call_code.delta",
                                        {
                                            "output_index": output_index,
                                            "item_id": item_id,
                                            "delta": chunk,
                                            "sequence_number": seq_num,
                                            "type": "response.code_interpreter_call_code.delta",
                                        },
                                        seq_num,
                                    )

                                seq_num += 1
                                yield _sse_event(
                                    "response.code_interpreter_call_code.done",
                                    {
                                        "output_index": output_index,
                                        "item_id": item_id,
                                        "code": code,
                                        "sequence_number": seq_num,
                                        "type": "response.code_interpreter_call_code.done",
                                    },
                                    seq_num,
                                )

                            seq_num += 1
                            yield _sse_event(
                                "response.code_interpreter_call.interpreting",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.code_interpreter_call.interpreting",
                                },
                                seq_num,
                            )

                            seq_num += 1
                            yield _sse_event(
                                "response.code_interpreter_call.completed",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.code_interpreter_call.completed",
                                },
                                seq_num,
                            )

                        elif item_type == "mcp_call":
                            # MCP call events
                            seq_num += 1
                            yield _sse_event(
                                "response.mcp_call.in_progress",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.mcp_call.in_progress",
                                },
                                seq_num,
                            )

                            # Stream MCP arguments
                            arguments = item_dict.get("arguments", "")
                            for chunk in _iter_chunks(arguments, max_len=32):
                                seq_num += 1
                                yield _sse_event(
                                    "response.mcp_call_arguments.delta",
                                    {
                                        "output_index": output_index,
                                        "item_id": item_id,
                                        "delta": chunk,
                                        "sequence_number": seq_num,
                                        "type": "response.mcp_call_arguments.delta",
                                    },
                                    seq_num,
                                )

                            seq_num += 1
                            yield _sse_event(
                                "response.mcp_call_arguments.done",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "arguments": arguments,
                                    "sequence_number": seq_num,
                                    "type": "response.mcp_call_arguments.done",
                                },
                                seq_num,
                            )

                            # Complete or fail based on error
                            if item_dict.get("error"):
                                seq_num += 1
                                yield _sse_event(
                                    "response.mcp_call.failed",
                                    {
                                        "output_index": output_index,
                                        "item_id": item_id,
                                        "sequence_number": seq_num,
                                        "type": "response.mcp_call.failed",
                                    },
                                    seq_num,
                                )
                            else:
                                seq_num += 1
                                yield _sse_event(
                                    "response.mcp_call.completed",
                                    {
                                        "output_index": output_index,
                                        "item_id": item_id,
                                        "sequence_number": seq_num,
                                        "type": "response.mcp_call.completed",
                                    },
                                    seq_num,
                                )

                        elif item_type == "mcp_list_tools":
                            # MCP list tools events
                            seq_num += 1
                            yield _sse_event(
                                "response.mcp_list_tools.in_progress",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "sequence_number": seq_num,
                                    "type": "response.mcp_list_tools.in_progress",
                                },
                                seq_num,
                            )

                            # Complete or fail based on error
                            if item_dict.get("error"):
                                seq_num += 1
                                yield _sse_event(
                                    "response.mcp_list_tools.failed",
                                    {
                                        "output_index": output_index,
                                        "item_id": item_id,
                                        "sequence_number": seq_num,
                                        "type": "response.mcp_list_tools.failed",
                                    },
                                    seq_num,
                                )
                            else:
                                seq_num += 1
                                yield _sse_event(
                                    "response.mcp_list_tools.completed",
                                    {
                                        "output_index": output_index,
                                        "item_id": item_id,
                                        "sequence_number": seq_num,
                                        "type": "response.mcp_list_tools.completed",
                                    },
                                    seq_num,
                                )

                        elif item_type == "custom_tool_call":
                            # Custom tool call events
                            input_data = item_dict.get("input", "")

                            # Stream custom tool input
                            for chunk in _iter_chunks(input_data, max_len=32):
                                seq_num += 1
                                yield _sse_event(
                                    "response.custom_tool_call_input.delta",
                                    {
                                        "output_index": output_index,
                                        "item_id": item_id,
                                        "delta": chunk,
                                        "sequence_number": seq_num,
                                        "type": "response.custom_tool_call_input.delta",
                                    },
                                    seq_num,
                                )

                            seq_num += 1
                            yield _sse_event(
                                "response.custom_tool_call_input.done",
                                {
                                    "output_index": output_index,
                                    "item_id": item_id,
                                    "input": input_data,
                                    "sequence_number": seq_num,
                                    "type": "response.custom_tool_call_input.done",
                                },
                                seq_num,
                            )

                        # 3d. response.output_item.done
                        seq_num += 1
                        # Update status to completed. custom_tool_call is a
                        # special case: the installed OpenAI SDK's
                        # ResponseCustomToolCall model omits "status" from its
                        # dict entirely, even though clients such as opencode's
                        # AI SDK require it on the done item to dispatch the
                        # call, so it's added even when not already present.
                        item_dict_completed = dict(output_item)
                        if (
                            "status" in item_dict_completed
                            or item_type == "custom_tool_call"
                        ):
                            item_dict_completed["status"] = "completed"

                        yield _sse_event(
                            "response.output_item.done",
                            {
                                "item": item_dict_completed,
                                "output_index": output_index,
                                "sequence_number": seq_num,
                                "type": "response.output_item.done",
                            },
                            seq_num,
                        )

                    # 4. response.completed event
                    seq_num += 1
                    completed_resp = dict(resp)
                    completed_resp["status"] = "completed"
                    yield _sse_event(
                        "response.completed",
                        {
                            "response": completed_resp,
                            "sequence_number": seq_num,
                            "type": "response.completed",
                        },
                        seq_num,
                    )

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
            return _request_failed(ex, _openai_error_body)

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
                    "body": _openai_error_body(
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

                    comp_id = chat_completion.get("id")
                    created = chat_completion.get("created")
                    model = chat_completion.get("model")
                    sys_fp = chat_completion.get("system_fingerprint")

                    def base_chunk() -> dict[str, Any]:
                        obj: dict[str, Any] = {
                            "id": comp_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [],
                        }
                        if sys_fp is not None:
                            obj["system_fingerprint"] = sys_fp
                        return obj

                    # Stream each choice independently (common clients support this).
                    for choice_idx, choice in enumerate(
                        chat_completion.get("choices", [])
                    ):
                        msg = choice.get("message")
                        role = msg.get("role") if msg else "assistant"

                        # 1) Initial role chunk
                        chunk = base_chunk()
                        chunk["choices"] = [
                            {
                                "index": choice_idx,
                                "delta": {
                                    "role": role
                                },  # spec: role appears once at start
                                "finish_reason": None,
                            }
                        ]
                        yield _sse_bytes(chunk)

                        # 2) Text content chunks
                        content = msg.get("content") if msg else None
                        if isinstance(content, str) and content:
                            for piece in _iter_chunks(content):
                                chunk = base_chunk()
                                chunk["choices"] = [
                                    {
                                        "index": choice_idx,
                                        "delta": {"content": piece},
                                        "finish_reason": None,
                                    }
                                ]
                                yield _sse_bytes(chunk)
                                # Optional tiny yield to event loop; uncomment if you want pacing
                                # await asyncio.sleep(0)

                        # 3) Legacy function_call streaming (older models/libs)
                        fn_call = msg.get("function_call") if msg else None
                        if fn_call:
                            fn_name = fn_call.get("name", "")
                            fn_args = fn_call.get("arguments", "")

                            # name first
                            chunk = base_chunk()
                            chunk["choices"] = [
                                {
                                    "index": choice_idx,
                                    "delta": {"function_call": {"name": fn_name}},
                                    "finish_reason": None,
                                }
                            ]
                            yield _sse_bytes(chunk)

                            # arguments as incremental deltas
                            for piece in _iter_chunks(fn_args):
                                chunk = base_chunk()
                                chunk["choices"] = [
                                    {
                                        "index": choice_idx,
                                        "delta": {
                                            "function_call": {"arguments": piece}
                                        },
                                        "finish_reason": None,
                                    }
                                ]
                                yield _sse_bytes(chunk)

                        # 4) Modern tool_calls streaming (fixed: repeat id/type on every delta)
                        tool_calls = msg.get("tool_calls") if msg else None
                        if tool_calls:
                            for tc_i, tc in enumerate(tool_calls):
                                tc_id = tc.get("id")
                                tc_type = tc.get("type")
                                # Handle both function and custom tool calls
                                fn = tc.get("function")
                                fn_name = fn.get("name", "") if fn else ""
                                fn_args = fn.get("arguments", "") if fn else ""

                                # Emit initial tool_call with id/type/name
                                chunk = base_chunk()
                                chunk["choices"] = [
                                    {
                                        "index": choice_idx,
                                        "delta": {
                                            "tool_calls": [
                                                {
                                                    "index": tc_i,
                                                    "id": tc_id,
                                                    "type": tc_type,
                                                    "function": {"name": fn_name},
                                                }
                                            ]
                                        },
                                        "finish_reason": None,
                                    }
                                ]
                                yield _sse_bytes(chunk)

                                # Emit arguments in pieces — NOTE: repeat id/type every time
                                for piece in _iter_chunks(
                                    fn_args, max_len=len(fn_args) or 1
                                ):
                                    chunk = base_chunk()
                                    chunk["choices"] = [
                                        {
                                            "index": choice_idx,
                                            "delta": {
                                                "tool_calls": [
                                                    {
                                                        "index": tc_i,
                                                        "id": tc_id,  # ← repeat
                                                        "type": tc_type,  # ← repeat
                                                        "function": {
                                                            "arguments": piece
                                                        },
                                                    }
                                                ]
                                            },
                                            "finish_reason": None,
                                        }
                                    ]
                                    yield _sse_bytes(chunk)

                        # 5) Final chunk for this choice with finish_reason
                        finish_reason = choice.get(
                            "finish_reason"
                        )  # e.g., "stop", "length", "tool_calls"
                        chunk = base_chunk()
                        chunk["choices"] = [
                            {
                                "index": choice_idx,
                                "delta": {},  # end-of-stream sentinel for this choice
                                "finish_reason": finish_reason,
                            }
                        ]
                        yield _sse_bytes(chunk)

                    # 6) Optional usage chunk (if client requested include_usage and we have it)
                    stream_opts = json_body.get("stream_options") or {}
                    usage = chat_completion.get("usage")
                    if stream_opts.get("include_usage") and usage:
                        chunk = base_chunk()
                        chunk[
                            "choices"
                        ] = []  # per OpenAI: last chunk contains only usage
                        chunk["usage"] = usage
                        yield _sse_bytes(chunk)

                    # 7) Overall terminal sentinel
                    yield b"data: [DONE]\n\n"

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
            return _request_failed(ex, _openai_error_body)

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
                    def _sse_anthropic(event_type: str, data: dict[str, Any]) -> bytes:
                        # Anthropic uses both event: and data: lines
                        return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode(
                            "utf-8"
                        )

                    # 1. Send message_start immediately (before awaiting completion)
                    #    so clients see data on the connection right away.
                    message_start = {
                        "type": "message_start",
                        "message": {
                            "id": f"msg_{os.urandom(12).hex()}",
                            "type": "message",
                            "role": "assistant",
                            "content": [],
                            "model": json_body.get("model", "unknown"),
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": {
                                "input_tokens": 0,
                                "output_tokens": 0,
                            },
                        },
                    }
                    yield _sse_anthropic("message_start", message_start)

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
                                yield _sse_anthropic("ping", {"type": "ping"})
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
                        yield _sse_anthropic(
                            "error",
                            _anthropic_error_body(status, error.get("message") or ""),
                        )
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

                    # 2. Process content blocks
                    content = message.get("content", [])
                    for index, block in enumerate(content):
                        # Optionally send ping events between blocks
                        if index > 0 and index % 3 == 0:
                            yield _sse_anthropic("ping", {"type": "ping"})
                        block_type = block.get("type")

                        if block_type == "text":
                            # content_block_start
                            yield _sse_anthropic(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": index,
                                    "content_block": {"type": "text", "text": ""},
                                },
                            )

                            # Stream text in chunks
                            text = block.get("text", "")
                            for chunk in _iter_chunks(text):
                                yield _sse_anthropic(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": index,
                                        "delta": {"type": "text_delta", "text": chunk},
                                    },
                                )
                                await asyncio.sleep(0)  # Yield to event loop

                            # content_block_stop
                            yield _sse_anthropic(
                                "content_block_stop",
                                {"type": "content_block_stop", "index": index},
                            )

                        elif block_type in ["tool_use", "server_tool_use"]:
                            # content_block_start for tool_use or server_tool_use
                            content_block = {
                                "type": block_type,
                                "id": block.get("id"),
                                "name": block.get("name"),
                                "input": {},
                            }

                            yield _sse_anthropic(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": index,
                                    "content_block": content_block,
                                },
                            )

                            # Stream input as partial JSON
                            input_data = block.get("input", {})
                            input_json = json.dumps(input_data, ensure_ascii=False)

                            # Stream the JSON in chunks
                            for i in range(0, len(input_json), 20):
                                chunk = input_json[i : i + 20]
                                yield _sse_anthropic(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": index,
                                        "delta": {
                                            "type": "input_json_delta",
                                            "partial_json": chunk,
                                        },
                                    },
                                )
                                await asyncio.sleep(0)

                            # content_block_stop
                            yield _sse_anthropic(
                                "content_block_stop",
                                {"type": "content_block_stop", "index": index},
                            )

                        elif block_type == "web_search_tool_result":
                            # Handle web search tool result blocks
                            yield _sse_anthropic(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": index,
                                    "content_block": {
                                        "type": "web_search_tool_result",
                                        "tool_use_id": block.get("tool_use_id"),
                                        "content": block.get("content", []),
                                    },
                                },
                            )

                            # Web search results are not streamed as deltas
                            yield _sse_anthropic(
                                "content_block_stop",
                                {"type": "content_block_stop", "index": index},
                            )

                        elif block_type == "thinking":
                            # content_block_start for thinking
                            yield _sse_anthropic(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": index,
                                    "content_block": {
                                        "type": "thinking",
                                        "thinking": "",
                                    },
                                },
                            )

                            # Stream thinking text
                            thinking_text = block.get("thinking", "")
                            for chunk in _iter_chunks(thinking_text):
                                yield _sse_anthropic(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": index,
                                        "delta": {
                                            "type": "thinking_delta",
                                            "thinking": chunk,
                                        },
                                    },
                                )
                                await asyncio.sleep(0)

                            # Add signature if present
                            if block.get("signature"):
                                yield _sse_anthropic(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": index,
                                        "delta": {
                                            "type": "signature_delta",
                                            "signature": block.get("signature"),
                                        },
                                    },
                                )

                            # content_block_stop
                            yield _sse_anthropic(
                                "content_block_stop",
                                {"type": "content_block_stop", "index": index},
                            )

                        elif block_type == "compaction":
                            # Compaction blocks stream differently - a single delta
                            # with the complete content (no intermediate streaming)
                            yield _sse_anthropic(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": index,
                                    "content_block": {
                                        "type": "compaction",
                                        "content": "",
                                    },
                                },
                            )

                            # Single delta with complete content
                            content_value = block.get("content", "")
                            yield _sse_anthropic(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": index,
                                    "delta": {
                                        "type": "compaction_delta",
                                        "content": content_value,
                                    },
                                },
                            )

                            # content_block_stop
                            yield _sse_anthropic(
                                "content_block_stop",
                                {"type": "content_block_stop", "index": index},
                            )

                        elif block_type == "fallback":
                            # server-side refusal fallback handoff marker. a
                            # plain start/stop pair with no deltas. emit the
                            # `from`/`to` wire shape (the message was dumped
                            # without by_alias, so `from` may arrive as `from_`)
                            fallback_block: dict[str, Any] = {
                                "type": "fallback",
                                "to": block.get("to"),
                            }
                            fallback_from = block.get("from", block.get("from_"))
                            if fallback_from is not None:
                                fallback_block["from"] = fallback_from
                            yield _sse_anthropic(
                                "content_block_start",
                                {
                                    "type": "content_block_start",
                                    "index": index,
                                    "content_block": fallback_block,
                                },
                            )
                            yield _sse_anthropic(
                                "content_block_stop",
                                {"type": "content_block_stop", "index": index},
                            )

                    # 3. message_delta event with cumulative usage
                    usage = message.get("usage", {})
                    message_delta_data: dict[str, Any] = {
                        "type": "message_delta",
                        "delta": {
                            "stop_reason": message.get("stop_reason"),
                            "stop_sequence": message.get("stop_sequence"),
                        },
                        "usage": {
                            "output_tokens": usage.get("output_tokens", 0),
                        },
                    }

                    # Add optional usage fields if present
                    if "input_tokens" in usage:
                        message_delta_data["usage"]["input_tokens"] = usage[
                            "input_tokens"
                        ]
                    if "cache_creation_input_tokens" in usage:
                        message_delta_data["usage"]["cache_creation_input_tokens"] = (
                            usage["cache_creation_input_tokens"]
                        )
                    if "cache_read_input_tokens" in usage:
                        message_delta_data["usage"]["cache_read_input_tokens"] = usage[
                            "cache_read_input_tokens"
                        ]

                    # Add server_tool_use if applicable (e.g., for web search)
                    if "server_tool_use" in usage:
                        message_delta_data["usage"]["server_tool_use"] = usage[
                            "server_tool_use"
                        ]

                    yield _sse_anthropic("message_delta", message_delta_data)

                    # 4. message_stop event
                    yield _sse_anthropic("message_stop", {"type": "message_stop"})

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
                        "body": _anthropic_error_body(
                            status, error.get("message") or ""
                        ),
                    }
                return {"status": 200, "body": completion}
        except Exception as ex:
            return _request_failed(ex, _anthropic_error_body)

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
                    "body": _google_error_body(status, error.get("message") or ""),
                }

            resp = (
                completion if isinstance(completion, dict) else json.loads(completion)
            )

            if not is_streaming:
                return {"status": 200, "body": resp}

            async def single_chunk_stream() -> AsyncIterator[bytes]:
                yield f"data: {json.dumps(resp)}\n\n".encode("utf-8")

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
            return _request_failed(ex, _google_error_body)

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
