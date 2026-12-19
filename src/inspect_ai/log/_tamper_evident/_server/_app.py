"""The HTTP store's app: tokens, key rules and the size cap, over any ``Backend``.

Protocol version 1. The routes declare the whole contract:
``docs/tamper-evident-store-openapi.json`` is ``app.openapi()``, checked in.
"""

import re
import secrets
from collections.abc import Sequence
from datetime import timezone
from typing import Annotated, Any, Literal

import anyio.to_thread
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    Security,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator

from .._http import STORE_NAME, ListedKey
from ._backend import Backend, Entry
from ._tokens import Token

DEFAULT_MAX_RECORD_BYTES = 64 * 1024 * 1024

_KEY_SEGMENT = r"(?!\.\.?(/|$))[A-Za-z0-9_.~%-]{1,255}"
"""Not ``.`` or ``..``; the output alphabet of ``quote(safe="")``, at most the usual file name limit (255 bytes)."""

KEY_PATTERN = re.compile(f"^{_KEY_SEGMENT}(/{_KEY_SEGMENT}){{0,3}}$")
"""One to four segments: Inspect's deepest keys are ``<eval>/<sample>.<epoch>/<attempt>/<n>`` and ``rescores/<eval>/<rescore>/<sample>.<epoch>``.

A deeper key would only make folders on the server.
"""


def _check_key(key: str) -> str:
    """``fullmatch``: pydantic's ``pattern`` is a search, where ``$`` also matches before a final newline."""
    if not KEY_PATTERN.fullmatch(key):
        raise ValueError("The key does not match its pattern.")
    return key


Store = Annotated[
    str,
    Path(
        pattern=f"^{STORE_NAME.pattern}$",
        description="The store name. Lowercase, so two names never share a "
        "folder on a case-insensitive filesystem.",
    ),
]

Key = Annotated[
    str,
    AfterValidator(_check_key),
    Query(
        json_schema_extra={"pattern": KEY_PATTERN.pattern},
        description="The record's key, URL-encoded once: one to four segments "
        "joined by `/`, each 1 to 255 characters from `A-Za-z0-9_.~%-` and "
        "not `.` or `..`. Accept every key that matches the pattern. Inspect "
        "writes keys such as `<eval-id>/start` and "
        "`<eval-id>/<sample-id>.<epoch>/<attempt>/1`, with the sample id "
        "percent-encoded.",
    ),
]


_bearer = HTTPBearer(
    scheme_name="bearerAuth",
    auto_error=False,
    description="`Authorization: Bearer <token>`. A token is letters, digits "
    "and `._~+/=-`. Each token grants one role, or both, on one store: "
    "`append` creates records (the eval host), `read` lists and reads them "
    "(the checker). Each operation's security requirement names its role.",
)

_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"description": "No token, or a token the server does not know."},
    403: {"description": "The token does not have the operation's role on this store."},
    "4XX": {
        "description": "Any other client error, such as `405` for a method that "
        "these paths do not have. The client fails at once."
    },
    "5XX": {"description": "A server error. The client retries it."},
}

_BAD_KEY: dict[int | str, dict[str, Any]] = {
    400: {"description": "The key is missing or does not match its pattern."}
}

_DESCRIPTION = """\
Eval hosts create records with an `append` token; the checker lists and
reads them with a `read` token. See
https://inspect.aisi.org.uk/tamper-evident-logs.html.

There is no overwrite or delete: a server refuses any other request on these
paths, such as `DELETE`, with `403` or `405`, and never changes or removes a
record.

Error responses may have any body. The client shows only the status code,
never the body. It retries a `5xx`, a timeout and a network error, and fails
at once on any other status, a redirect included.
"""


def _listed(entry: Entry) -> ListedKey:
    """Validated first, so a naive time still fails; then in UTC, since pydantic drops an offset's seconds."""
    listed = ListedKey(key=entry.key, arrival=entry.arrival)
    return listed.model_copy(
        update={"arrival": listed.arrival.astimezone(timezone.utc)}
    )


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
    app = FastAPI(
        title="Inspect tamper-evident HTTP store",
        version="1",
        description=_DESCRIPTION,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )

    @app.exception_handler(RequestValidationError)
    async def bad_request(request: Request, ex: RequestValidationError) -> Response:
        return JSONResponse({"detail": "Bad key."}, status_code=400)

    def requires(role: Literal["append", "read"]) -> Any:
        """The dependency that checks the token: before the key, so ``401`` and ``403`` come before ``400``."""

        def authorize(
            request: Request,
            credentials: Annotated[
                HTTPAuthorizationCredentials | None, Depends(_bearer)
            ],
        ) -> None:
            matching = [
                t
                for t in tokens
                if credentials is not None
                and secrets.compare_digest(
                    t.token.encode(), credentials.credentials.encode()
                )
            ]
            if not matching:
                raise HTTPException(401, "No valid token.")
            store = request.path_params["store"]
            if not any(t.store == store and t.role == role for t in matching):
                raise HTTPException(
                    403, f"The token has no {role} access to this store."
                )

        return Security(authorize, scopes=[role])

    @app.put(
        "/v1/stores/{store}/records",
        operation_id="createRecord",
        summary="Create the record at the key.",
        description="The record is never replaced, and the server keeps it unchanged.",
        status_code=201,
        response_class=Response,
        dependencies=[requires("append")],
        responses={
            201: {
                "description": "Created, and durable: answer only once the "
                "record survives a crash or power loss. The Windows folder "
                "server cannot sync directory entries, so a confirmed record "
                "can disappear after a power loss."
            },
            **_BAD_KEY,
            409: {
                "description": "A record exists at the key. The server keeps "
                "it and never replaces it, even with the same bytes. The folder "
                "server (`inspect log tamper-store serve`) also answers `409` "
                "for a key that another record's key uses as a folder, or that "
                "passes through another record's key."
            },
            413: {"description": "The record is over the server's size limit."},
            **_RESPONSES,
        },
        openapi_extra={
            "requestBody": {
                "required": True,
                "description": "The record: raw bytes, stored and returned "
                "exactly. The client sends no `Content-Type`.",
                "content": {"*/*": {}},
            }
        },
    )
    async def create_record(request: Request, store: Store, key: Key) -> Response:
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

    @app.get(
        "/v1/stores/{store}/records",
        operation_id="readRecord",
        summary="Read the record at the key.",
        response_class=Response,
        dependencies=[requires("read")],
        responses={
            200: {
                "description": "The exact bytes written.",
                "content": {"application/octet-stream": {}},
            },
            **_BAD_KEY,
            404: {"description": "No record at the key."},
            **_RESPONSES,
        },
    )
    def read_record(store: Store, key: Key) -> Response:
        body = backend.read(store, key)
        if body is None:
            raise HTTPException(404, "No record at the key.")
        return Response(body, media_type="application/octet-stream")

    @app.get(
        "/v1/stores/{store}/keys",
        operation_id="listKeys",
        summary="List every record in the store.",
        dependencies=[requires("read")],
        responses={
            200: {
                "description": "Every record in the store, in any order. Never "
                "a partial list: answer `5xx` if any part of the store cannot "
                "be listed."
            },
            **_RESPONSES,
        },
    )
    def list_keys(store: Store) -> list[ListedKey]:
        try:
            entries = backend.list(store)
        except OSError as ex:
            raise HTTPException(
                500, f"Cannot list the whole store: {ex.strerror}"
            ) from ex
        return [_listed(e) for e in entries]

    return app
