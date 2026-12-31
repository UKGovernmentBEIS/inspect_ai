import base64
import inspect
import json
import logging
import os
import secrets
import urllib.parse
from collections.abc import Awaitable, Callable
from functools import partial
from io import BytesIO
from logging import getLogger
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import anyio
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse
from starlette.staticfiles import StaticFiles
from starlette.status import (
    HTTP_204_NO_CONTENT,
    HTTP_304_NOT_MODIFIED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_502_BAD_GATEWAY,
)
from starlette.types import ASGIApp, Receive, Scope, Send
from typing_extensions import override

from inspect_ai._display.core.active import display
from inspect_ai._eval.evalset import EvalSet, read_eval_set_info
from inspect_ai._util._async import tg_collect
from inspect_ai._util.asyncfiles import AsyncFilesystem, bind_async_filesystem
from inspect_ai._util.atomic_write import LinkRefusedError
from inspect_ai._util.constants import DEFAULT_SERVER_HOST, DEFAULT_VIEW_PORT
from inspect_ai._util.error import WriteConflictError
from inspect_ai._util.file import (
    HTTPRedirectError,
    default_fs_options,
    filesystem,
    fsspec_config_options,
    is_filesystem_chain,
    local_path,
    refuse_http_redirects,
    url_protocol,
)
from inspect_ai._util.local_server import get_machine_ip
from inspect_ai.log import EvalLog
from inspect_ai.log._convert import store_option_value, url_store_options
from inspect_ai.log._edit import LogUpdate
from inspect_ai.log._file import read_eval_log_headers_async
from inspect_ai.log._recorders.buffer import sample_buffer
from inspect_ai.log._recorders.buffer.types import (
    PendingSampleUrls,
    SampleData,
    Samples,
)

from ._csp import read_content_security_policy
from ._dist import resolve_dist_directory
from .common import (
    AppConfig,
    LogDirResponse,
    LogFilesResponse,
    LogInfo,
    LogInProgressError,
    LogListingResponse,
    apply_log_edits,
    build_pending_sample_urls,
    delete_log,
    get_app_config,
    get_log_dir,
    get_log_file,
    get_log_files,
    get_log_info,
    get_log_size,
    get_logs,
    normalize_uri,
    parse_log_token,
    read_eval_set_info_async,
    stream_log_bytes,
)
from .network import (
    BrowserOriginMiddleware,
    HostValidationMiddleware,
    SecurityHeadersMiddleware,
    ViewerNetworkPolicy,
    local_only,
    resolve_viewer_network_policy,
    serves_only_log_dir,
    unsafe_network_warning,
)
from .notify import view_last_eval_time
from .scout_routes import get_scout_search_router
from .user_info import UserInfo, user_info

logger = getLogger(__name__)

VIEW_REQUEST_HEADER = "X-Inspect-View-Request"
VIEW_REQUEST_HEADER_VALUE = "true"

SHARED_FS_CLIENT_TTL_SECONDS = 15 * 60


class AccessPolicy(Protocol):
    async def can_read(self, request: Request, file: str) -> bool: ...

    async def can_delete(self, request: Request, file: str) -> bool: ...

    async def can_list(self, request: Request, dir: str) -> bool: ...

    async def can_write(self, request: Request, file: str) -> bool: ...


class FileMappingPolicy(Protocol):
    async def map(self, request: Request, file: str) -> str: ...

    async def unmap(self, request: Request, file: str) -> str: ...


class InspectJsonResponse(JSONResponse):
    """Like the standard starlette JSON, but allows NaN."""

    @override
    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=True,
            indent=None,
            separators=(",", ":"),
        ).encode("utf-8")


class ReleasingStreamingResponse(StreamingResponse):
    """StreamingResponse that releases a connection-owning body.

    Use instead of `StreamingResponse` when the content exposes `release()`,
    e.g. the aiobotocore `StreamingBody` from `stream_log_bytes`.
    """

    @override
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Nothing else releases the body: starlette never closes a body
        # iterator, and a `send` failure on `http.response.start` leaves it
        # unstarted, so an iterator's own `finally` won't run either. An
        # abandoned S3 body holds its pool slot until every S3 read wedges.
        # release() is idempotent, so releasing a finished body is free.
        release: Callable[[], object] | None = getattr(
            self.body_iterator, "release", None
        )
        try:
            await super().__call__(scope, receive, send)
        finally:
            if release is not None:
                try:
                    release()
                except Exception:
                    # Don't mask whatever ended the request.
                    logger.warning("Failed to release response body", exc_info=True)


def view_server_app(
    mapping_policy: FileMappingPolicy | None = None,
    access_policy: AccessPolicy | None = None,
    default_dir: str = "",
    recursive: bool = True,
    fs_options: dict[str, Any] = {},
    generate_direct_urls: bool = False,
    allow_direct_urls: bool = True,
    show_shards: bool = False,
    trust_content: bool | None = None,
    scout_search_history: bool = True,
) -> "FastAPI":
    """Create the view server's JSON API.

    Args:
        mapping_policy: Maps request paths to storage paths and back.
        access_policy: Authorizes reads, writes, deletes and listings.
        default_dir: Log directory used when a request doesn't name one.
        recursive: Recursively list log directories.
        fs_options: Additional arguments for the filesystem provider.
        generate_direct_urls: Include a presigned S3 URL in `/log-info`.
        allow_direct_urls: When False, never presign S3 URLs, overriding
            `generate_direct_urls` and leaving `/pending-sample-data-urls`
            segments without a `direct_url`, so clients read through the
            server. For a client whose Content-Security-Policy blocks S3.
        show_shards: List shard logs that a merged log already covers.
        trust_content: Reported in `/app-config`. False makes the viewer show
            every log's content as plain text; None defers to each log.
        scout_search_history: With an `access_policy`, serve Scout's list of
            recent search inputs, which no policy can check: the list is the
            server user's own and is not kept per directory. Scout's other
            routes are always checked against the policy.
    """
    app = FastAPI()
    app.add_middleware(RefuseHttpRedirectsMiddleware)

    @app.exception_handler(FileNotFoundError)
    async def _file_not_found(_request: Request, exc: FileNotFoundError) -> Response:
        # fsspec reports a failed HTTP lookup (here, a refused redirect) as
        # FileNotFoundError, keeping the original error as its cause
        if _redirect_error(exc) is not None:
            return _redirect_refused_response(exc)
        return Response(status_code=HTTP_404_NOT_FOUND)

    @app.exception_handler(HTTPRedirectError)
    async def _redirect_refused(_request: Request, exc: HTTPRedirectError) -> Response:
        return _redirect_refused_response(exc)

    async def _map_file(request: Request, file: str) -> str:
        if mapping_policy is not None:
            return await mapping_policy.map(request, file)
        return file

    async def _unmap_file(request: Request, file: str) -> str:
        if mapping_policy is not None:
            return await mapping_policy.unmap(request, file)
        return file

    async def _validate_read(request: Request, file: str) -> None:
        if access_policy is not None:
            if not await access_policy.can_read(request, file):
                raise HTTPException(status_code=HTTP_403_FORBIDDEN)

    async def _validate_delete(request: Request, file: str) -> None:
        if access_policy is not None:
            if not await access_policy.can_delete(request, file):
                raise HTTPException(status_code=HTTP_403_FORBIDDEN)

    async def _validate_write(request: Request, file: str) -> None:
        if access_policy is not None:
            if not await access_policy.can_write(request, file):
                raise HTTPException(status_code=HTTP_403_FORBIDDEN)

    def _read_checker(request: Request) -> Callable[[str], Awaitable[bool]] | None:
        if access_policy is None:
            return None
        policy = access_policy

        async def can_read(name: str) -> bool:
            return await policy.can_read(request, await _unmap_file(request, name))

        return can_read

    async def _validate_list(request: Request, file: str) -> None:
        if access_policy is not None:
            if not await access_policy.can_list(request, file):
                raise HTTPException(status_code=HTTP_403_FORBIDDEN)

    async def _validate_read_in_dir(request: Request, dir: str, name: str) -> None:
        # Listing a directory doesn't authorize reading a file in it (the
        # file can be a symlink to somewhere else), so check the file too.
        await _validate_read(request, f"{dir.rstrip('/')}/{name}" if dir else name)

    def _validate_mutating_request(request: Request) -> None:
        if request.headers.get(VIEW_REQUEST_HEADER) != VIEW_REQUEST_HEADER_VALUE:
            raise HTTPException(status_code=HTTP_403_FORBIDDEN)

        fetch_dest = request.headers.get("Sec-Fetch-Dest")
        if fetch_dest is not None and fetch_dest != "empty":
            raise HTTPException(status_code=HTTP_403_FORBIDDEN)

    @app.get("/logs/{log:path}", response_model=EvalLog)
    async def api_log(
        request: Request,
        log: str,
        header_only: str | None = Query(None, alias="header-only"),
    ) -> Response:
        file = normalize_uri(log)
        await _validate_read(request, file)
        body, etag = await get_log_file(await _map_file(request, file), header_only)
        headers = {"ETag": etag} if etag is not None else {}
        return Response(content=body, media_type="application/json", headers=headers)

    @app.get("/log-size/{log:path}")
    async def api_log_size(request: Request, log: str) -> int:
        file = normalize_uri(log)
        await _validate_read(request, file)
        return await get_log_size(await _map_file(request, file))

    @app.get("/log-info/{log:path}", response_model_exclude_none=True)
    async def api_log_info(request: Request, log: str) -> LogInfo:
        file = normalize_uri(log)
        await _validate_read(request, file)
        return await get_log_info(
            await _map_file(request, file),
            generate_direct_url=generate_direct_urls and allow_direct_urls,
        )

    @app.delete("/log-delete/{log:path}")
    async def api_log_delete(request: Request, log: str) -> bool:
        _validate_mutating_request(request)
        file = normalize_uri(log)
        await _validate_delete(request, file)
        await delete_log(await _map_file(request, file))
        return True

    @app.post("/log-edit/{log:path}", response_model=EvalLog)
    async def api_log_edit(request: Request, log: str, update: LogUpdate) -> Response:
        _validate_mutating_request(request)
        file = normalize_uri(log)
        await _validate_write(request, file)
        if_match = request.headers.get("If-Match")
        try:
            contents, new_etag = await apply_log_edits(
                await _map_file(request, file), update, if_match_etag=if_match
            )
        except LogInProgressError as ex:
            # 409 Conflict — the recorder still owns the file. Distinct
            # from 412 (stale ETag) and 400 (bad input).
            raise HTTPException(status_code=409, detail=str(ex))
        except ValueError as ex:
            raise HTTPException(status_code=400, detail=str(ex))
        except WriteConflictError as ex:
            raise HTTPException(status_code=412, detail=str(ex))
        except LinkRefusedError:
            # the error names the server's path for the log; the detail does not
            raise HTTPException(status_code=400, detail="This log is a symbolic link.")
        headers = {"ETag": new_etag} if new_etag is not None else {}
        return Response(
            content=contents, media_type="application/json", headers=headers
        )

    @app.get("/log-bytes/{log:path}")
    async def api_log_bytes(
        request: Request,
        log: str,
        start: int = Query(...),
        end: int = Query(...),
    ) -> Response:
        file = normalize_uri(log)
        await _validate_read(request, file)
        mapped_file = await _map_file(request, file)

        # Get actual file size to clamp the requested range
        file_size = await get_log_size(mapped_file)

        if start >= file_size:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}"},
            )

        actual_end = min(end, file_size - 1)

        response = await stream_log_bytes(
            mapped_file, start, actual_end, log_file_size=file_size
        )

        if isinstance(response, BytesIO):
            # Return in-memory bytes directly: StreamingResponse would iterate
            # the BytesIO line-by-line (newline-split binary chunks), sending
            # each through a threadpool hop — ~1MB/s for local range reads.
            return Response(
                content=response.getvalue(),
                media_type="application/octet-stream",
            )
        else:
            # For S3 streaming responses, omit Content-Length to use chunked
            # transfer encoding. The file may change between get_log_size()
            # and the actual S3 read (e.g. in-progress evals being rewritten),
            # which would cause a Content-Length mismatch.
            return ReleasingStreamingResponse(
                content=response,
                media_type="application/octet-stream",
            )

    @app.get("/log-download/{log:path}")
    async def api_log_download(
        request: Request,
        log: str,
    ) -> Response:
        file = normalize_uri(log)
        await _validate_read(request, file)

        mapped_file = await _map_file(request, file)

        base_name = Path(file).stem
        filename = f"{base_name}.eval"

        # Percent-encode names starlette can't encode as latin-1 (it encodes
        # every header that way, so a CJK or emoji log name would raise in the
        # response constructor). RFC 6266 form, as starlette's FileResponse.
        quoted = urllib.parse.quote(filename)
        disposition = (
            f'attachment; filename="{filename}"'
            if quoted == filename
            else f"attachment; filename*=utf-8''{quoted}"
        )
        headers = {"Content-Disposition": disposition}

        # Acquire the body last: anything raising before the return strands
        # it, since only __call__ can release it.
        file_size = await get_log_size(mapped_file)
        stream = await stream_log_bytes(mapped_file, log_file_size=file_size)

        # No explicit Content-Length: the file may change between
        # get_log_size() and the read (in-progress evals are rewritten
        # in place), and a stale size makes clients fail the download.
        # The buffered branch lets the framework set it from the actual
        # body; the streaming branch uses chunked transfer encoding
        # (same rationale as /log-bytes above).
        if isinstance(stream, BytesIO):
            return Response(
                content=stream.getvalue(),
                headers=headers,
                media_type="application/octet-stream",
            )
        else:
            return ReleasingStreamingResponse(
                content=stream,
                headers=headers,
                media_type="application/octet-stream",
            )

    @app.get("/log-dir")
    async def api_log_dir(
        request: Request,
        log_dir: str | None = Query(None, alias="log_dir"),
    ) -> LogDirResponse:
        if log_dir is None:
            log_dir = default_dir
        await _validate_list(request, log_dir)
        return get_log_dir(log_dir)

    @app.get("/log-files", response_class=InspectJsonResponse)
    async def api_log_files(
        request: Request,
        log_dir: str | None = Query(None, alias="log_dir"),
    ) -> LogFilesResponse:
        if log_dir is None:
            log_dir = default_dir
        await _validate_list(request, log_dir)

        client_etag = request.headers.get("If-None-Match")
        mtime = 0.0
        file_count = 0
        if client_etag is not None:
            mtime, file_count = parse_log_token(client_etag)
        result = await get_log_files(
            await _map_file(request, log_dir),
            recursive=recursive,
            fs_options=fs_options,
            mtime=mtime,
            file_count=file_count,
            show_shards=show_shards,
            can_read=_read_checker(request),
        )
        for entry in result.files:
            entry.name = await _unmap_file(request, entry.name)
        return result

    @app.get(
        "/logs", response_model=LogListingResponse, response_class=InspectJsonResponse
    )
    async def api_logs(
        request: Request,
        log_dir: str | None = Query(None, alias="log_dir"),
    ) -> LogListingResponse | Response:
        if log_dir is None:
            log_dir = default_dir
        await _validate_list(request, log_dir)
        listing = await get_logs(
            await _map_file(request, log_dir),
            recursive=recursive,
            fs_options=fs_options,
            show_shards=show_shards,
            can_read=_read_checker(request),
        )
        if listing is None:
            return Response(status_code=HTTP_404_NOT_FOUND)
        for entry in listing.files:
            entry.name = await _unmap_file(request, entry.name)
        listing.log_dir = await _unmap_file(request, listing.log_dir)
        if listing.log_dir_uri is not None:
            listing.log_dir_uri = await _unmap_file(request, listing.log_dir_uri)
        return listing

    @app.get(
        "/eval-set",
        response_class=InspectJsonResponse,
        response_model_exclude_none=True,
    )
    async def eval_set(
        request: Request,
        log_dir: str = Query(None, alias="log_dir"),
        sub_dir: str = Query(None, alias="dir"),
    ) -> EvalSet | None:
        # resolve the eval-set directory (using the log_dir and dir params)
        base_dir = log_dir if log_dir else default_dir
        if sub_dir and base_dir:
            eval_set_dir = base_dir + "/" + sub_dir.lstrip("/")
        elif sub_dir:
            eval_set_dir = sub_dir.lstrip("/")
        else:
            eval_set_dir = base_dir

        # validate that the directory can be listed
        await _validate_list(request, eval_set_dir)
        await _validate_read_in_dir(request, eval_set_dir, "eval-set.json")

        # return the eval set info for this directory (async fs, not to_thread —
        # see the fsspec/to_thread warning in AGENTS.md)
        mapped = await _map_file(request, eval_set_dir)
        if fs_options:
            return read_eval_set_info(mapped, fs_options=fs_options)
        async with AsyncFilesystem() as afs:
            return await read_eval_set_info_async(mapped, afs)

    @app.get("/flow")
    async def flow(
        request: Request,
        log_dir: str = Query(None, alias="log_dir"),
        sub_dir: str = Query(None, alias="dir"),
    ) -> Response:
        # resolve the eval-set directory (using the log_dir and dir params)
        base_dir = log_dir if log_dir else default_dir
        if sub_dir and base_dir:
            flow_dir = base_dir + "/" + sub_dir.lstrip("/")
        elif sub_dir:
            flow_dir = sub_dir.lstrip("/")
        else:
            flow_dir = base_dir

        # validate that the directory can be listed
        await _validate_list(request, flow_dir)
        await _validate_read_in_dir(request, flow_dir, "flow.yaml")

        mapped_dir = await _map_file(request, flow_dir)
        sep = filesystem(mapped_dir).sep
        flow_file = f"{mapped_dir.rstrip('/').rstrip(sep)}{sep}flow.yaml"

        # async fs, not to_thread — see the fsspec/to_thread warning in AGENTS.md
        async with AsyncFilesystem() as afs:
            content = (
                await afs.read_file(flow_file) if await afs.exists(flow_file) else None
            )
        if content is not None:
            return Response(
                content=content.decode("utf-8"),
                status_code=200,
                media_type="text/yaml",
            )
        else:
            return Response(status_code=HTTP_404_NOT_FOUND)

    @app.get(
        "/log-headers",
        response_model=list[EvalLog],
        response_class=InspectJsonResponse,
    )
    async def api_log_headers(
        request: Request, file: list[str] = Query([])
    ) -> Response:
        files = [normalize_uri(f) for f in file]

        async def _validate_and_map(f: str) -> str:
            await _validate_read(request, f)
            return await _map_file(request, f)

        mapped_files = await tg_collect([partial(_validate_and_map, f) for f in files])

        headers = await read_eval_log_headers_async(mapped_files)
        return InspectJsonResponse(
            content=[
                header.model_dump(mode="json", by_alias=True, exclude_none=True)
                for header in headers
            ]
        )

    @app.get("/user-info", response_model_exclude_none=True)
    async def api_user_info() -> UserInfo:
        return user_info()

    @app.get("/events")
    async def api_events(
        last_eval_time: str | None = None,
    ) -> list[str]:
        return (
            ["refresh-evals"]
            if last_eval_time and view_last_eval_time() > int(last_eval_time)
            else []
        )

    @app.get(
        "/pending-samples", response_model=Samples, response_class=InspectJsonResponse
    )
    async def api_pending_samples(
        request: Request, log: str = Query(...)
    ) -> Samples | Response:
        file = urllib.parse.unquote(log)
        await _validate_read(request, file)

        client_etag = request.headers.get("If-None-Match")

        # NOTE: sync on the event loop. The sample buffer can be filestore-backed
        # (fsspec) and must not be wrapped in to_thread — see the fsspec/to_thread
        # warning in AGENTS.md.
        buffer = sample_buffer(await _map_file(request, file))
        samples = buffer.get_samples(client_etag)
        if samples == "NotModified":
            return Response(status_code=HTTP_304_NOT_MODIFIED)
        elif samples is None:
            return Response(status_code=HTTP_404_NOT_FOUND)
        else:
            return InspectJsonResponse(
                content=samples.model_dump(mode="json", by_alias=True),
                headers={"ETag": samples.etag},
            )

    @app.post("/log-message")
    async def api_log_message(
        request: Request, log_file: str, message: str
    ) -> Response:
        _validate_mutating_request(request)
        file = urllib.parse.unquote(log_file)
        await _validate_read(request, file)

        logger = logging.getLogger(__name__)
        logger.warning(f"[CLIENT MESSAGE] ({file}): {message}")

        return Response(status_code=HTTP_204_NO_CONTENT)

    @app.get(
        "/pending-sample-data",
        response_model=SampleData,
        response_class=InspectJsonResponse,
    )
    async def api_sample_events(
        request: Request,
        log: str,
        id: str,
        epoch: int,
        last_event_id: int | None = Query(None, alias="last-event-id"),
        after_attachment_id: int | None = Query(None, alias="after-attachment-id"),
        after_message_pool_id: int | None = Query(None, alias="after-message-pool-id"),
        after_call_pool_id: int | None = Query(None, alias="after-call-pool-id"),
    ) -> SampleData | Response:
        file = urllib.parse.unquote(log)
        await _validate_read(request, file)

        buffer = sample_buffer(await _map_file(request, file))
        sample_data = await buffer.get_sample_data_async(
            id=id,
            epoch=epoch,
            after_event_id=last_event_id,
            after_attachment_id=after_attachment_id,
            after_message_pool_id=after_message_pool_id,
            after_call_pool_id=after_call_pool_id,
        )

        if sample_data is None:
            return Response(status_code=HTTP_404_NOT_FOUND)
        else:
            return sample_data

    @app.get(
        "/pending-sample-data-urls",
        response_model=PendingSampleUrls,
        response_model_exclude_none=False,
        response_class=InspectJsonResponse,
    )
    async def api_pending_sample_data_urls(
        request: Request,
        log: str,
        id: str,
        epoch: int,
        last_event_id: int | None = Query(None, alias="last-event-id"),
        after_attachment_id: int | None = Query(None, alias="after-attachment-id"),
        after_message_pool_id: int | None = Query(None, alias="after-message-pool-id"),
        after_call_pool_id: int | None = Query(None, alias="after-call-pool-id"),
        max_segments: int | None = Query(None, alias="max-segments"),
        tail: bool = Query(False),
    ) -> PendingSampleUrls | Response:
        file = urllib.parse.unquote(log)
        await _validate_read(request, file)

        mapped = await _map_file(request, file)
        body = await build_pending_sample_urls(
            file=mapped,
            id=id,
            epoch=epoch,
            after_event_id=last_event_id,
            after_attachment_id=after_attachment_id,
            after_message_pool_id=after_message_pool_id,
            after_call_pool_id=after_call_pool_id,
            max_segments=max_segments,
            tail=tail,
            direct_urls=allow_direct_urls,
        )
        if body is None:
            return Response(status_code=HTTP_404_NOT_FOUND)
        return body

    @app.get("/app-config", response_model=AppConfig)
    async def api_app_config() -> AppConfig:
        return get_app_config(trust_content)

    scout_router = get_scout_search_router()
    if scout_router is not None:
        app.include_router(
            scout_router,
            prefix="/scout",
            dependencies=(
                [
                    Depends(
                        _scout_dir_access(access_policy, "/scout", scout_search_history)
                    )
                ]
                if access_policy is not None
                else None
            ),
        )

    return app


def filter_fastapi_log() -> None:
    #  filter overly chatty /api/events messages
    class RequestFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return "/api/events" not in record.getMessage()

    # don't add if we already have
    access_logger = getLogger("uvicorn.access")
    for existing_filter in access_logger.filters:
        if isinstance(existing_filter, RequestFilter):
            return

    # add the filter
    access_logger.addFilter(RequestFilter())


def authorization_middleware(authorization: str) -> type[BaseHTTPMiddleware]:
    class AuthorizationMiddleware(BaseHTTPMiddleware):
        async def dispatch(
            self, request: Request, call_next: RequestResponseEndpoint
        ) -> Response:
            auth_header = request.headers.get("authorization", None)
            if auth_header is None or not secrets.compare_digest(
                auth_header.encode(), authorization.encode()
            ):
                return Response("Unauthorized", status_code=401)
            return await call_next(request)

    return AuthorizationMiddleware


class AsyncFilesystemMiddleware:
    """Bind one shared AsyncFilesystem for the lifetime of each request.

    Pure-ASGI (not BaseHTTPMiddleware) so the ContextVar set here propagates to
    the route handler and into its `tg_collect` fan-out tasks — BaseHTTPMiddleware
    runs the endpoint in a separate task and would drop it. The single instance
    keeps one warm aiobotocore client + connection pool across all requests, so S3
    reads don't re-pay the credential/connection cold-start on every request.
    """

    def __init__(self, app: Any, fs: AsyncFilesystem) -> None:
        self.app = app
        self.fs = fs

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with bind_async_filesystem(self.fs):
            await self.app(scope, receive, send)


HTTP_REDIRECT_REFUSED_MESSAGE = (
    "The log URL returned an HTTP redirect. The log viewer does not follow "
    "redirects: use the final URL of the log."
)


def _redirect_error(exc: BaseException) -> HTTPRedirectError | None:
    """The `HTTPRedirectError` that `exc` is or was raised from, if any."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, HTTPRedirectError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _redirect_refused_response(exc: BaseException) -> Response:
    logger.warning(f"Log read refused: {_redirect_error(exc)}")
    return JSONResponse(
        status_code=HTTP_502_BAD_GATEWAY,
        content={"detail": HTTP_REDIRECT_REFUSED_MESSAGE},
    )


class RefuseHttpRedirectsMiddleware:
    """Make every HTTP(S) read in a request fail on a redirect.

    The server authorizes the URL a request names, so the bytes it returns
    must come from that URL and not from wherever it redirects. Pure ASGI, so
    the setting reaches the route handler and its streamed response body.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with refuse_http_redirects():
            await self.app(scope, receive, send)


class _InspectStaticFiles(StaticFiles):
    """StaticFiles with no-cache headers to avoid stale assets."""

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["expires"] = "Fri, 01 Jan 1990 00:00:00 GMT"
        response.headers["pragma"] = "no-cache"
        response.headers["cache-control"] = (
            "no-cache, no-store, max-age=0, must-revalidate"
        )
        return response


class _StoreSettings(NamedTuple):
    """The filesystem settings that say which store a URL is on."""

    from_url: dict[str, Any]
    """Settings the URL itself states (an Azure account, an FTP host)."""
    defaults: dict[str, Any]
    """Settings the environment supplies for the URL's protocol."""


# The Scout route that lists recent search inputs. It names no directory, and
# its list is the server user's own, kept outside any log directory.
_SCOUT_SEARCH_HISTORY_ROUTE = "/searches"


def _scout_dir_access(
    access_policy: AccessPolicy, prefix: str, search_history: bool
) -> Callable[[Request], Awaitable[None]]:
    """A dependency that applies `access_policy` to Scout's search routes.

    Those routes name the directory they search in a base64url `dir` path
    segment, which must be readable under the policy (a search returns log
    content). A route that names no directory in that way cannot be checked
    and is refused. The one exception is the list of recent search inputs,
    served when `search_history` is set.
    """

    async def check(request: Request) -> None:
        # The matched route says which one this is: the app can be mounted
        # under a path with parameters of its own. Its path has the router's
        # prefix or not, depending on the FastAPI version.
        route_path = getattr(request.scope.get("route"), "path", None)
        if search_history and route_path in (
            _SCOUT_SEARCH_HISTORY_ROUTE,
            f"{prefix}{_SCOUT_SEARCH_HISTORY_ROUTE}",
        ):
            return
        encoded = request.path_params.get("dir")
        try:
            if not isinstance(encoded, str):
                raise ValueError("no directory named")
            dir = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        except ValueError:
            raise HTTPException(status_code=HTTP_403_FORBIDDEN) from None
        # The viewer names a local directory to Scout by its path, and a
        # policy may know it by the `file://` URI that listings give.
        names = [dir]
        if (
            url_protocol(dir) is None
            and os.path.isabs(dir)
            and not is_filesystem_chain(dir)
        ):
            names.append(filesystem("file://").path_as_uri(dir))
        for name in names:
            if await access_policy.can_read(request, name):
                return
        raise HTTPException(status_code=HTTP_403_FORBIDDEN)

    return check


class OnlyDirAccessPolicy(AccessPolicy):
    """Allow only paths inside one directory.

    A requested path is compared with the directory from its text and the
    directory's own filesystem. No filesystem is created for it, so a refused
    request cannot make a backend connect anywhere. (A directory given as an
    fsspec chain, with `::`, is the exception: its paths are resolved through
    fsspec as before.)

    `listed_as` is the name the filesystem reports for the directory, when
    that is not `dir` itself (`s3:///bucket/logs` is listed as
    `s3://bucket/logs`). Paths inside either name are inside the directory.
    """

    def __init__(self, dir: str, listed_as: str | None = None) -> None:
        super().__init__()
        self.dir = dir
        self._fs = filesystem(dir)
        self._chained = is_filesystem_chain(dir)
        protocol = self._fs.fs.protocol
        self._protocols = (protocol,) if isinstance(protocol, str) else tuple(protocol)
        self._dir_uri = self._canonical_uri(dir)
        self._dir_uris = {self._dir_uri}
        if listed_as is not None:
            self._dir_uris.add(self._canonical_uri(listed_as))
        # What the filesystem uses for a setting that nothing else gives (the
        # FTP port, say).
        self._class_defaults = {
            name: store_option_value(name, parameter.default)
            for name, parameter in inspect.signature(
                type(self._fs.fs).__init__
            ).parameters.items()
            if parameter.default is not inspect.Parameter.empty
        }

    def _canonical_uri(self, path: str) -> str:
        fs = filesystem(path) if self._chained else self._fs
        stripped_path = fs.fs._strip_protocol(path)
        if fs.is_local():
            # Case-fold for case-insensitive local filesystems, but keep "/"
            # separators: on Windows normcase also flips "/" to "\", which
            # would defeat the "/" directory-boundary check below.
            stripped_path = os.path.normcase(stripped_path).replace(os.sep, "/")
        return fs.path_as_uri(stripped_path).rstrip("/")

    def _on_dir_filesystem(self, file: str) -> bool:
        """Whether `file` names the filesystem the directory is on.

        The protocol must be one of that filesystem's. A setting the URL
        selects its store with (an Azure account, an FTP host) must be the
        directory's: two URLs can differ in one and still have the same
        canonical URI. A URL that leaves a setting out, as the names listed
        from an Azure directory leave out the account, is on the directory's
        store unless the environment, fsspec's configuration or the
        filesystem's own default supplies a different value for it.
        """
        if self._chained:
            return True
        if is_filesystem_chain(file):
            return False
        if (url_protocol(file) or "file") not in self._protocols:
            return False
        dir_settings = self._store_settings(self.dir)
        file_settings = self._store_settings(file)
        for name in dir_settings.from_url.keys() | file_settings.from_url.keys():
            dir_value = self._setting(dir_settings, name)
            file_value = self._setting(file_settings, name)
            if file_value is not None and file_value != dir_value:
                return False
        return True

    def _setting(self, settings: _StoreSettings, name: str) -> Any:
        for source in (settings.from_url, settings.defaults):
            if name in source:
                return source[name]
        return self._class_defaults.get(name)

    def _store_settings(self, path: str) -> _StoreSettings:
        # fsspec fills in a filesystem's arguments from its own configuration
        # (`FSSPEC_<PROTOCOL>_<NAME>` variables and config files) where the
        # caller gives none.
        defaults: dict[str, Any] = {}
        for protocol in self._protocols:
            defaults.update(fsspec_config_options(protocol))
        defaults.update(default_fs_options(path))
        return _StoreSettings(
            from_url=url_store_options(type(self._fs.fs), path),
            defaults={
                name: store_option_value(name, value)
                for name, value in defaults.items()
            },
        )

    def _validate_log_dir(self, file: str, *, opened: bool = True) -> bool:
        """Whether `file` is inside the directory.

        `opened` says the path will be opened as a file, not listed as a
        directory. See `_resolves_within_dir()`.
        """
        # This guard is load-bearing: canonicalization below does not resolve
        # ".." segments, so a traversal like `dir/../../etc` would otherwise
        # pass the directory-boundary prefix check.
        if ".." in file:
            return False

        try:
            if not self._on_dir_filesystem(file):
                return False
            file_uri = self._canonical_uri(file)
        except Exception:
            # Access validation must fail closed for malformed filesystem URIs.
            return False
        if not any(
            file_uri == dir_uri or file_uri.startswith(f"{dir_uri}/")
            for dir_uri in self._dir_uris
        ):
            return False

        if not self._resolves_within_dir(file, opened):
            return False
        # Some readers open a name with `::` in it up to the `::`, so that
        # shorter name must be one the viewer may open too.
        # (Local names only: a remote URL has no links to follow, and its
        # host can be an IPv6 address.)
        if opened and "::" in file and self._fs.is_local():
            return self._validate_log_dir(file.split("::", 1)[0])
        return True

    def _resolves_within_dir(self, file: str, opened: bool) -> bool:
        # The check above compares paths as written. A symlink inside the
        # directory can point anywhere, so for a local directory also require
        # that the path stays inside the directory once symlinks are resolved.
        try:
            if not self._fs.is_local():
                # A store may decode percent-escapes in the path it is asked
                # for (a web server does), so one that hides a ".." segment
                # is refused like a visible one.
                decoded = file
                while (once := urllib.parse.unquote(decoded)) != decoded:
                    decoded = once
                return ".." not in decoded
            paths = {self._fs.fs._strip_protocol(file)}
            # The filesystem resolves a name its own way (it strips the
            # scheme and expands `~`), and that is the path listings use.
            # Other readers open `local_path()` of the name: for `file://`
            # that decodes percent-escapes and stops at `#` or `?`, and
            # anything else is opened as written. A path that is opened must
            # be inside the directory in both forms. A listing only uses the
            # first, so a directory whose own name has such characters can
            # be listed.
            if opened:
                paths.add(local_path(file))
            real_dir = os.path.normcase(
                os.path.realpath(self._fs.fs._strip_protocol(self.dir))
            )
            return all(
                os.path.commonpath([os.path.normcase(os.path.realpath(path)), real_dir])
                == real_dir
                for path in paths
            )
        except Exception:
            # fail closed (e.g. paths on different drives, symlink loops)
            return False

    async def can_read(self, request: Request, file: str) -> bool:
        return self._validate_log_dir(file)

    async def can_delete(self, request: Request, file: str) -> bool:
        return self._validate_log_dir(file)

    async def can_list(self, request: Request, dir: str) -> bool:
        return self._validate_log_dir(dir, opened=False)

    async def can_write(self, request: Request, file: str) -> bool:
        return self._validate_log_dir(file)


def standalone_view_app(
    *,
    log_dir: str,
    network_policy: ViewerNetworkPolicy,
    recursive: bool = True,
    fs_options: dict[str, Any] = {},
    generate_direct_urls: bool = False,
    dist_dir: Path | None = None,
    show_shards: bool = False,
    trust_content: bool | None = None,
    access_dir: str | None = None,
) -> ASGIApp:
    """Create the standalone viewer app.

    `access_dir` is the log directory as the access policy should address it,
    when that differs from `log_dir` (the name listings use): a remote URL can
    carry settings, such as an Azure account, that the listed name drops.
    """
    resolved_dist_dir = dist_dir or resolve_dist_directory()
    content_security_policy = read_content_security_policy(resolved_dist_dir)

    # The viewer policy's `connect-src 'self'` blocks presigned S3 URLs, so
    # don't hand any out; the viewer then reads through the server.
    allow_direct_urls = content_security_policy is None
    if generate_direct_urls and not allow_direct_urls:
        logger.info(
            "Not generating direct S3 URLs: the log viewer's "
            "Content-Security-Policy only allows connections to this server."
        )

    api = view_server_app(
        mapping_policy=None,
        access_policy=(
            OnlyDirAccessPolicy(access_dir or log_dir, listed_as=log_dir)
            if serves_only_log_dir(network_policy)
            else None
        ),
        default_dir=log_dir,
        recursive=recursive,
        fs_options=fs_options,
        generate_direct_urls=generate_direct_urls,
        allow_direct_urls=allow_direct_urls,
        show_shards=show_shards,
        trust_content=trust_content,
        scout_search_history=local_only(network_policy),
    )

    @api.get("/dist")
    async def api_dist() -> dict[str, str]:
        return {"path": resolved_dist_dir.as_posix()}

    api_mount = "/api"
    app = FastAPI()
    app.mount(api_mount, BrowserOriginMiddleware(api, network_policy))
    app.mount(
        "/",
        _InspectStaticFiles(directory=resolved_dist_dir.as_posix(), html=True),
        name="static",
    )

    if network_policy.authorization:
        app.add_middleware(authorization_middleware(network_policy.authorization))

    protected_app: ASGIApp = HostValidationMiddleware(app, network_policy)
    return SecurityHeadersMiddleware(
        protected_app,
        content_security_policy=content_security_policy,
        viewer_policy_exempt_paths=tuple(
            path
            for path in (
                app.docs_url,
                app.redoc_url,
                app.openapi_url,
                app.swagger_ui_oauth2_redirect_url,
            )
            if path is not None
        ),
        viewer_policy_exempt_mounts=(api_mount,),
    )


def view_server(
    log_dir: str,
    recursive: bool = True,
    host: str = DEFAULT_SERVER_HOST,
    port: int = DEFAULT_VIEW_PORT,
    authorization: str | None = None,
    fs_options: dict[str, Any] = {},
    generate_direct_urls: bool = False,
    trusted_origins: tuple[str, ...] = (),
    trusted_hosts: tuple[str, ...] = (),
    unsafe_allow_unauthenticated: bool = False,
    network_policy: ViewerNetworkPolicy | None = None,
    show_shards: bool = False,
    trust_content: bool | None = None,
    restrict_to_log_dir: bool | None = None,
) -> None:
    network_policy = network_policy or resolve_viewer_network_policy(
        bind_host=host,
        port=port,
        trusted_hosts=trusted_hosts,
        trusted_origins=trusted_origins,
        authorization=authorization,
        unsafe_allow_unauthenticated=unsafe_allow_unauthenticated,
        restrict_to_log_dir=restrict_to_log_dir,
    )

    # get filesystem and resolve log_dir to full path
    with refuse_http_redirects():
        fs = filesystem(log_dir)
        if not fs.exists(log_dir):
            fs.mkdir(log_dir, True)
        access_dir = None if fs.is_local() else fs.dir_location(log_dir)
        log_dir = fs.info(log_dir).name
        if fs.is_local():
            # OnlyDirAccessPolicy refuses every path containing "..", so a
            # dir given as e.g. "../logs" has to be resolved up front
            local_path = fs.fs._strip_protocol(log_dir)
            if ".." in local_path.split("/"):
                log_dir = fs.path_as_uri(os.path.realpath(local_path))

    app = standalone_view_app(
        log_dir=log_dir,
        network_policy=network_policy,
        recursive=recursive,
        fs_options=fs_options,
        generate_direct_urls=generate_direct_urls,
        show_shards=show_shards,
        trust_content=trust_content,
        access_dir=access_dir,
    )

    # one server-lifetime async filesystem (shared client + connection pool)
    # bound into every request by AsyncFilesystemMiddleware; client_ttl so the
    # long-running server picks up externally rotated static AWS credentials
    shared_fs = AsyncFilesystem(client_ttl=SHARED_FS_CLIENT_TTL_SECONDS)
    app = AsyncFilesystemMiddleware(app, fs=shared_fs)

    # filter request log (remove /api/events)
    filter_fastapi_log()

    # run app
    display().print(f"Inspect View: {log_dir}")
    warning = unsafe_network_warning(network_policy)
    if warning:
        logger.warning(warning)

    async def run_server() -> None:
        async def warm_shared_fs() -> None:
            # Warm the shared async S3 client (connection pool + credentials)
            # concurrently with server startup, so the first request doesn't
            # pay the cold-start but slow credential resolution doesn't delay
            # listening. Only relevant for S3; other backends don't use the
            # aiobotocore client.
            try:
                await shared_fs.exists(log_dir)
            except Exception:
                logger.warning("Failed to pre-warm shared S3 filesystem", exc_info=True)

        config = uvicorn.Config(
            app,
            host=network_policy.bind_host,
            port=network_policy.port,
            log_config=None,
            timeout_keep_alive=15,
        )
        server = uvicorn.Server(config)

        async def announce_when_ready() -> None:
            while not server.started:
                await anyio.sleep(0.05)

            # Only show machine IP when binding to 0.0.0.0 (accessible from all interfaces)
            machine_ip = network_policy.bind_host
            if network_policy.bind_host == "0.0.0.0":
                machine_ip = get_machine_ip() or "0.0.0.0"
            display().print(
                "======== Running on "
                f"http://{machine_ip}:{network_policy.port} ========\n"
                "(Press CTRL+C to quit)"
            )

        try:
            async with anyio.create_task_group() as tg:
                if fs.is_s3():
                    tg.start_soon(warm_shared_fs)
                tg.start_soon(announce_when_ready)
                await server.serve()
        finally:
            await shared_fs.close()

    anyio.run(run_server)
