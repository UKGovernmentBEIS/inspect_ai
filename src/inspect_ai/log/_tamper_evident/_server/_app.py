"""The HTTP store's app: tokens, key rules and the size cap, over any ``Backend``.

Protocol version 1. The key is a query parameter, so it is encoded once.

- ``PUT /v1/stores/<store>/records?key=<key>`` (append token): ``201`` once
  durable, ``409`` key exists, ``400`` bad key, ``413`` over the size cap.
- ``GET /v1/stores/<store>/records?key=<key>`` (read token): ``200`` with
  the bytes, ``404``.
- ``GET /v1/stores/<store>/keys`` (read token): ``200`` with
  ``[{"key": ..., "arrival": "<RFC 3339 UTC>"}, ...]``.

No or an unknown token gets ``401``; a token for another store or role
``403``. There is no overwrite or delete.
"""

import re
import secrets
from collections.abc import Sequence
from typing import Literal

import anyio.to_thread
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from ._backend import Backend
from ._tokens import Token

DEFAULT_MAX_RECORD_BYTES = 64 * 1024 * 1024

MAX_KEY_SEGMENTS = 4
"""Inspect's deepest keys: ``<eval>/<sample>.<epoch>/<attempt>/<n>`` and ``rescores/<eval>/<rescore>/<sample>.<epoch>``.

A deeper key would only make folders on the server.
"""

_KEY_SEGMENT = re.compile(r"[A-Za-z0-9_.~%-]{1,255}")
"""The output alphabet of ``quote(safe="")``, at most the usual file name limit (255 bytes)."""


def create_app(
    backend: Backend,
    tokens: Sequence[Token],
    max_record_bytes: int = DEFAULT_MAX_RECORD_BYTES,
) -> FastAPI:
    """The HTTP tamper-evident store, keeping records in ``backend``.

    A relay is a script that calls this with its own ``Backend`` and runs
    the app with uvicorn.

    Args:
       backend: Keeps the records.
       tokens: Which token may append to or read which store.
       max_record_bytes: Largest record a write may send.

    Raises:
       ValueError: A token has entries for more than one store.
    """
    stores: dict[str, str] = {}
    for index, t in enumerate(tokens):
        if stores.setdefault(t.token, t.store) != t.store:
            raise ValueError(f"entry {index} has a token of another store")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    def authorize(
        request: Request, store: str, role: Literal["append", "read"]
    ) -> None:
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        matching = [
            t
            for t in tokens
            if scheme.lower() == "bearer"
            and secrets.compare_digest(t.token.encode(), presented.encode())
        ]
        if not matching:
            raise HTTPException(401, "No valid token.")
        if not any(t.store == store and t.role == role for t in matching):
            raise HTTPException(403, f"The token has no {role} access to this store.")

    def check_key(key: str) -> None:
        segments = key.split("/")
        if len(segments) > MAX_KEY_SEGMENTS or not all(
            _KEY_SEGMENT.fullmatch(segment) and segment not in (".", "..")
            for segment in segments
        ):
            raise HTTPException(400, "Bad key.")

    @app.put("/v1/stores/{store}/records", status_code=201)
    async def create_record(
        request: Request, store: str, key: str = Query()
    ) -> Response:
        authorize(request, store, "append")
        check_key(key)
        received = bytearray()
        async for chunk in request.stream():
            if len(received) + len(chunk) > max_record_bytes:
                raise HTTPException(
                    413, f"Records are at most {max_record_bytes} bytes."
                )
            received += chunk
        body = bytes(received)
        del received
        created = await anyio.to_thread.run_sync(backend.create, store, key, body)
        if not created:
            raise HTTPException(409, "The key exists.")
        return Response(status_code=201)

    @app.get("/v1/stores/{store}/records")
    def read_record(request: Request, store: str, key: str = Query()) -> Response:
        authorize(request, store, "read")
        check_key(key)
        body = backend.read(store, key)
        if body is None:
            raise HTTPException(404, "No record at the key.")
        return Response(body, media_type="application/octet-stream")

    @app.get("/v1/stores/{store}/keys")
    def list_keys(request: Request, store: str) -> JSONResponse:
        authorize(request, store, "read")
        try:
            entries = backend.list(store)
        except OSError as ex:
            raise HTTPException(
                500, f"Cannot list the whole store: {ex.strerror}"
            ) from ex
        return JSONResponse(
            [{"key": e.key, "arrival": e.arrival.isoformat()} for e in entries]
        )

    return app
