from __future__ import annotations

import asyncio
import errno
import functools
import io
import logging
import os
import shutil
import stat
import time
import uuid
from contextlib import AbstractAsyncContextManager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from types import TracebackType
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    BinaryIO,
    Callable,
    Coroutine,
    Iterator,
    Literal,
    Mapping,
    NamedTuple,
    TypeVar,
    cast,
    overload,
)
from urllib.parse import urlparse

import anyio
import anyio.to_thread
from anyio import AsyncFile, EndOfStream, open_file
from anyio.abc import ByteReceiveStream
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from botocore.exceptions import ClientError, ResponseStreamingError
from fsspec.exceptions import (  # type: ignore[import-untyped]  # fsspec ships no type stubs
    FSTimeoutError,
)
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    Retrying,
    retry_if_exception,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)
from typing_extensions import TYPE_CHECKING, override

if TYPE_CHECKING:
    from aiobotocore.response import StreamingBody
    from boto3.s3.transfer import TransferConfig

from inspect_ai._util._async import current_async_backend, tg_collect
from inspect_ai._util.constants import HTTP
from inspect_ai._util.error import WriteConflictError
from inspect_ai._util.file import (
    DEFAULT_FS_OPTIONS,
    FileInfo,
    FileSystem,
    file,
    filesystem,
    local_path,
    to_uri,
)
from inspect_ai._util.nofollow import temp_name

logger = logging.getLogger(__name__)

_S3_MISSING_OBJECT_CODES = ("404", "NoSuchKey", "NotFound")

# default chunk size for read_file_into
_READ_INTO_CHUNK_SIZE = 1024 * 1024  # 1 MB

# bytes per request when `read_file_bytes` streams through a pinned reader
_REMOTE_RANGE_SIZE = 8 * 1024 * 1024  # 8 MiB

# reads [start, end) of one version of a file (see `_pin_read`)
_RangeReader = Callable[[int, int], Awaitable[bytes]]


@contextmanager
def _partial_beside(local: str) -> Iterator[str]:
    """Yield a sibling temp path for writing `local`, then rename it into place.

    The rename replaces whatever entry `local` names, a link included,
    rather than writing through it. The temp file is removed if the body
    raises or is cancelled. Its name does not extend `local`'s, so any
    name the filesystem accepts for `local` works. A regular file at `local`
    passes on its permission bits: the temp file is created with them (plus
    owner write, so the writer can reopen it) and set to them before the
    rename.
    """
    keep: int | None = None
    with suppress(FileNotFoundError):
        entry = os.lstat(local)
        if stat.S_ISREG(entry.st_mode):
            keep = stat.S_IMODE(entry.st_mode) & 0o777
    create_mode = 0o666 if keep is None else keep | stat.S_IWUSR
    partial_path = os.path.join(os.path.dirname(local), temp_name())
    try:
        os.close(
            os.open(partial_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, create_mode)
        )
        yield partial_path
        if keep is not None:
            os.chmod(partial_path, keep)
        os.replace(partial_path, local)
    finally:
        with suppress(FileNotFoundError):
            os.remove(partial_path)


def _copy_local_file(source: str, destination: str) -> None:
    with _partial_beside(destination) as partial_path:
        shutil.copyfile(source, partial_path)


@contextmanager
def _map_missing_s3_object(filename: str) -> Iterator[None]:
    """Normalize S3 missing-object errors to ``FileNotFoundError``.

    Local reads raise ``FileNotFoundError`` for an absent file, but botocore
    surfaces a raw ``ClientError`` (404/NoSuchKey). Read callers treat an
    absent log file as a routine state (e.g. a retry attempt's destination
    log deferred until its reuse sweep settles, or a crashed attempt that
    never wrote one), so S3 reads must degrade the same way local reads do.
    """
    try:
        yield
    except ClientError as ex:
        if ex.response.get("Error", {}).get("Code") in _S3_MISSING_OBJECT_CODES:
            raise FileNotFoundError(
                errno.ENOENT, "No such file or directory", filename
            ) from ex
        raise


class ObjectChangedError(Exception):
    """An S3 object no longer has the ETag a read was pinned to (``if_match``)."""

    def __init__(self, filename: str, etag: str) -> None:
        super().__init__(f"{filename} changed: it no longer has ETag {etag}")
        self.filename = filename


@contextmanager
def _map_changed_s3_object(filename: str, if_match: str | None) -> Iterator[None]:
    """Raise ``ObjectChangedError`` for a read whose ``IfMatch`` failed."""
    try:
        yield
    except ClientError as ex:
        if if_match is not None and ex.response.get("Error", {}).get("Code") in (
            "PreconditionFailed",
            "412",
        ):
            raise ObjectChangedError(filename, if_match) from ex
        raise


class _BytesByteReceiveStream(ByteReceiveStream):
    """
    Adapt bytes into an AnyIO ByteReceiveStream

    This adapter is needed when using sync S3 under Trio
    """

    def __init__(self, data: bytes, chunk_size: int = 1024 * 1024):
        """Initialize with bytes data and chunk size (default 1MB)."""
        self._data = data
        self._chunk_size = chunk_size
        self._position = 0

    async def receive(self, max_bytes: int = 65536) -> bytes:
        """Receive up to max_bytes from the stream."""
        if self._position >= len(self._data):
            raise EndOfStream

        # Use the smaller of max_bytes or remaining data
        end = min(self._position + max_bytes, len(self._data))
        chunk = self._data[self._position : end]
        self._position = end
        return chunk

    async def aclose(self) -> None:
        """Close the stream."""
        pass


class _StreamingBodyByteReceiveStream(ByteReceiveStream):
    """
    Adapt AioBoto's StreamingBody into an AnyIO ByteReceiveStream

    This adapter is needed when using async S3 under asyncio
    """

    def __init__(self, body: StreamingBody, etag: str | None = None):
        """Initialize with S3 response body stream and the response's ETag."""
        self._body = body
        self.etag = etag

    async def receive(self, max_bytes: int = 65536) -> bytes:
        """Receive up to max_bytes from the S3 body stream."""
        # TODO: It's kind of lame that we're forced to provide an arbitrary max_bytes
        # It would be preferable if we could just read whatever is naturally in
        # the http response buffer
        chunk = await self._body.read(max_bytes)
        if not chunk:
            raise EndOfStream
        return chunk

    async def aclose(self) -> None:
        """Close the underlying S3 body stream."""
        self._body.close()


class _AnyIOFileByteReceiveStream(ByteReceiveStream):
    """
    Adapt a file's contents into an AnyIO ByteReceiveStream

    This adapter is needed when reading files.

    NOTE: This class does not support concurrent calls to receive.
    """

    def __init__(self, filename: str, start: int, end: int | None):
        """Initialize with file path and byte range (end=None reads to EOF)."""
        self._filename = filename
        self._start = start
        self._end = end
        self._position = start
        self._file: AsyncFile[bytes] | None = None

    async def receive(self, max_bytes: int = 65536) -> bytes:
        """Receive up to max_bytes from the file."""
        if self._file is None:
            self._file = await open_file(self._filename, "rb")
            await self._file.seek(self._start)

        limit = (
            max_bytes
            if self._end is None
            else min(max_bytes, self._end - self._position)
        )
        if limit <= 0 or not (chunk := await self._file.read(limit)):
            raise EndOfStream

        self._position += len(chunk)

        return chunk

    async def aclose(self) -> None:
        """Close the file if it was opened."""
        if self._file is not None:
            await self._file.aclose()
            self._file = None


class _RangedRemoteByteReceiveStream(ByteReceiveStream):
    """Stream [start, end) of one version of a remote file, one range at a time.

    NOTE: This class does not support concurrent calls to receive.
    """

    def __init__(self, read: _RangeReader, start: int, end: int) -> None:
        """Initialize with a pinned reader (see `_pin_read`) and the byte range."""
        self._read = read
        self._next = start
        self._end = end
        self._buffer = b""
        self._position = 0

    async def receive(self, max_bytes: int = 65536) -> bytes:
        """Receive up to max_bytes, fetching the next range once the buffer is spent.

        A receive cancelled while its range is in flight leaves the offset
        where it was: the next receive requests that range again.
        """
        if self._position >= len(self._buffer):
            if self._next >= self._end:
                raise EndOfStream
            stop = min(self._next + _REMOTE_RANGE_SIZE, self._end)
            # drop the spent range first, so memory holds at most one
            self._buffer = b""
            self._buffer = await self._read(self._next, stop)
            self._position = 0
            self._next = stop

        chunk = self._buffer[self._position : self._position + max_bytes]
        self._position += len(chunk)
        return chunk

    async def aclose(self) -> None:
        """Drop the buffer; no further range is fetched."""
        self._buffer = b""
        self._next = self._end


@dataclass
class SuffixResult:
    """Result of reading the suffix of a file."""

    data: bytes
    file_size: int
    etag: str | None = None


class DirListing(NamedTuple):
    """One directory's direct children (see :meth:`AsyncFilesystem.list_dir`)."""

    files: list[FileInfo]
    """The files directly under the directory."""

    dirs: list[str]
    """The subdirectories' paths, each without a trailing separator."""


class FileContent(NamedTuple):
    """A file's content and the version it was read from (see :meth:`AsyncFilesystem.read_file_info`)."""

    data: bytes

    etag: str | None
    """The response's ETag (S3), ``None`` where the backend has none."""

    mtime: float | None
    """Last modification time in milliseconds, as ``FileInfo.mtime``."""


class _S3ETagCapture:
    """Proxy an S3 client and retain the exact completed-upload ETag."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.etag: str | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def _capture(self, response: dict[str, Any]) -> dict[str, Any]:
        etag = response.get("ETag")
        if etag is not None:
            self.etag = str(etag).strip('"')
        return response

    def require_etag(self) -> str:
        if self.etag is None:
            raise RuntimeError("S3 upload completed without returning an ETag")
        return self.etag

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        return self._capture(self._client.put_object(**kwargs))

    def complete_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
        return self._capture(self._client.complete_multipart_upload(**kwargs))


def _read_exactly_sync(source: BinaryIO, size: int) -> bytearray:
    """Read up to ``size`` bytes from ``source``, retrying short reads until EOF."""
    data = bytearray()
    while len(data) < size:
        chunk = source.read(size - len(data))
        if not chunk:
            break
        data += chunk

    return data


async def _read_exactly(source: BinaryIO, size: int) -> bytearray:
    """Read up to ``size`` bytes from ``source`` without blocking the event loop.

    The whole part is read in one worker-thread hop: ``EvalRecorder.flush()``
    and checkpoint egress stream from disk, and a blocking read on the loop
    stalls every other sample for its duration, while hopping per
    ``io_chunksize`` slice costs 32 round trips for a default 8 MB part.
    ``run_sync`` is left non-abandoning (the default), so a cancelled upload
    does not unwind while a read is still in flight; callers reuse or close
    the source right after the upload (``flush()`` reopens its temp-file zip
    in a ``finally``), and an abandoned read would race that.
    """
    return await anyio.to_thread.run_sync(_read_exactly_sync, source, size)


async def _s3_upload_parts_async(
    client: Any,
    source: BinaryIO,
    bucket: str,
    key: str,
    upload_id: str,
    parts: list[dict[str, Any]],
    first_part_number: int,
    config: TransferConfig,
    first_part: bytearray | None = None,
) -> None:
    """Upload ``source`` from its position to EOF as parts of a multipart upload.

    Parts are numbered from ``first_part_number`` and appended to ``parts``.
    ``first_part`` is a chunk the caller has already read from ``source``.
    Parts are read off the loop in ``multipart_chunksize`` chunks and uploaded
    by ``max_request_concurrency`` workers, so every part but the last is a
    full chunk. The caller creates, completes and aborts the upload.
    """

    async def read_parts(send: MemoryObjectSendStream[tuple[int, bytearray]]) -> None:
        async with send:
            part_number = first_part_number
            body = (
                first_part
                if first_part is not None
                else await _read_exactly(source, config.multipart_chunksize)
            )
            while True:
                if body:
                    await send.send((part_number, body))
                    part_number += 1
                if len(body) < config.multipart_chunksize:
                    break
                body = await _read_exactly(source, config.multipart_chunksize)

    async def upload_parts(
        receive: MemoryObjectReceiveStream[tuple[int, bytearray]],
    ) -> None:
        async with receive:
            async for part_number, body in receive:
                response = await client.upload_part(
                    Bucket=bucket,
                    Key=key,
                    UploadId=upload_id,
                    PartNumber=part_number,
                    Body=body,
                )
                parts.append({"ETag": response["ETag"], "PartNumber": part_number})

    send, receive = anyio.create_memory_object_stream[tuple[int, bytearray]](0)
    async with receive:
        await tg_collect(
            [
                functools.partial(read_parts, send),
                *[
                    functools.partial(upload_parts, receive.clone())
                    for _ in range(config.max_request_concurrency)
                ],
            ]
        )


async def _s3_multipart_upload_async(
    client: Any,
    source: BinaryIO,
    bucket: str,
    key: str,
    first_part: bytearray,
    config: TransferConfig,
    *,
    condition: Mapping[str, str] | None = None,
    final_client: Any | None = None,
) -> dict[str, Any]:
    # Real S3 rejects this upload with "Checksum Type mismatch" if botocore attaches its default
    # CRC32 to each part without it being declared here. We rely on `_create_s3_client_async`
    # setting `request_checksum_calculation="when_required"` so no checksum is attached.
    created = await client.create_multipart_upload(Bucket=bucket, Key=key)
    upload_id = created["UploadId"]
    parts: list[dict[str, Any]] = []

    try:
        await _s3_upload_parts_async(
            client, source, bucket, key, upload_id, parts, 1, config, first_part
        )

        parts.sort(key=lambda part: part["PartNumber"])
        response = await (final_client or client).complete_multipart_upload(
            Bucket=bucket,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={"Parts": parts},
            **(condition or {}),
        )
    except BaseException:
        with anyio.move_on_after(_S3_ABORT_TIMEOUT, shield=True), suppress(Exception):
            await client.abort_multipart_upload(
                Bucket=bucket, Key=key, UploadId=upload_id
            )
        raise

    return cast(dict[str, Any], response)


async def _s3_upload_fileobj_async(
    client: Any,
    source: BinaryIO,
    bucket: str,
    key: str,
    config: TransferConfig | None = None,
    *,
    condition: Mapping[str, str] | None = None,
    final_client: Any | None = None,
) -> str:
    """Upload `source` to S3 and capture the final response ETag.

    `condition` (``IfMatch`` or ``IfNoneMatch``) is applied to the call that
    creates the object, the ``put_object`` or ``complete_multipart_upload``,
    which is sent through `final_client` when given.
    """
    from boto3.s3.transfer import TransferConfig

    config = config or TransferConfig()
    first_part = await _read_exactly(
        source, max(config.multipart_threshold, config.multipart_chunksize)
    )
    if len(first_part) < config.multipart_threshold:
        response = await (final_client or client).put_object(
            Bucket=bucket, Key=key, Body=first_part, **(condition or {})
        )
    else:
        response = await _s3_multipart_upload_async(
            client,
            source,
            bucket,
            key,
            first_part,
            config,
            condition=condition,
            final_client=final_client,
        )

    etag = response.get("ETag")
    if etag is None:
        raise RuntimeError("S3 upload completed without returning an ETag")

    return str(etag).strip('"')


class ComposeSource(NamedTuple):
    """An S3 object whose leading bytes become the start of a composed object."""

    filename: str
    """The object's ``s3://`` URL."""

    etag: str
    """The unquoted ETag the object must still carry."""

    length: int
    """How many leading bytes to copy: ``[0, length)``."""


class ComposeSourceChangedError(Exception):
    """A compose source no longer matches its ``ComposeSource``.

    Its ETag changed, it is shorter than the prefix, or it no longer exists.
    """


# Compose only when the copied prefix is at least this long. Below it the
# whole object is a single PutObject anyway (the multipart threshold), and it
# clears S3's 5 MiB minimum for every part but the last.
S3_COMPOSE_MIN_PREFIX = 8 * 1024 * 1024

# One UploadPartCopy runs at about 50 MB/s on S3, so the prefix is copied as
# parallel parts of at most this size (measured best of 16, 32 and 64 MiB).
_S3_COPY_PART_SIZE = 16 * 1024 * 1024

# S3 allows 10,000 parts per upload; the copy takes at most half of them.
_S3_MAX_COPY_PARTS = 5_000


def _s3_copy_ranges(length: int) -> list[tuple[int, int]]:
    """Split ``[0, length)`` into equal ``[start, end)`` ranges.

    Each range is at most ``_S3_COPY_PART_SIZE``, or larger when that would
    take more than ``_S3_MAX_COPY_PARTS`` parts. Sizes differ by at most one
    byte, so none falls under S3's 5 MiB part minimum when
    ``length >= S3_COMPOSE_MIN_PREFIX``.
    """
    count = min(-(-length // _S3_COPY_PART_SIZE), _S3_MAX_COPY_PARTS)
    size, extra = divmod(length, count)
    ranges = []
    start = 0
    for index in range(count):
        end = start + size + (1 if index < extra else 0)
        ranges.append((start, end))
        start = end
    return ranges


def _s3_error_code(ex: ClientError) -> str | None:
    return ex.response.get("Error", {}).get("Code")


def _s3_response_etag(response: dict[str, Any]) -> str | None:
    etag = response.get("ETag")
    return str(etag).strip('"') if etag else None


async def _s3_compose_async(
    client: Any,
    bucket: str,
    key: str,
    prefix: ComposeSource,
    tail: BinaryIO,
    config: TransferConfig,
) -> str:
    """Replace ``bucket/key`` with ``prefix``'s leading bytes then ``tail``.

    One multipart upload: ``UploadPartCopy`` of the prefix in parallel parts
    (each conditional on its ETag, at most ``_S3_MAX_COPY_CONCURRENCY`` at a
    time), then ``tail`` from its position to EOF as uploaded parts.
    The ``HeadObject`` check comes first because some S3-compatible stores
    (moto among them) ignore ``CopySourceIfMatch``; real S3 enforces it as
    well. Any failure after the upload is created aborts it. Returns the
    new object's ETag.
    """
    source_bucket, source_key = s3_bucket_and_key(prefix.filename)
    try:
        head = await client.head_object(Bucket=source_bucket, Key=source_key)
    except ClientError as ex:
        if _s3_error_code(ex) in _S3_MISSING_OBJECT_CODES:
            raise ComposeSourceChangedError(
                f"{prefix.filename} no longer exists"
            ) from ex
        raise
    etag = _s3_response_etag(head)
    size = int(head["ContentLength"])
    if etag != prefix.etag or size < prefix.length:
        raise ComposeSourceChangedError(
            f"{prefix.filename} changed (ETag {etag}, {size} bytes; expected "
            f"ETag {prefix.etag}, at least {prefix.length} bytes)"
        )

    created = await client.create_multipart_upload(Bucket=bucket, Key=key)
    upload_id = created["UploadId"]
    parts: list[dict[str, Any]] = []
    copy_limiter = anyio.CapacityLimiter(_S3_MAX_COPY_CONCURRENCY)

    async def copy_part(part_number: int, start: int, end: int) -> None:
        async with copy_limiter:
            response = await client.upload_part_copy(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=part_number,
                CopySource={"Bucket": source_bucket, "Key": source_key},
                CopySourceRange=s3_range_header(start, end),
                CopySourceIfMatch=f'"{prefix.etag}"',
            )
        parts.append(
            {"ETag": response["CopyPartResult"]["ETag"], "PartNumber": part_number}
        )

    try:
        ranges = _s3_copy_ranges(prefix.length)
        try:
            await tg_collect(
                [
                    functools.partial(copy_part, number, start, end)
                    for number, (start, end) in enumerate(ranges, start=1)
                ]
            )
        except ClientError as ex:
            if _s3_error_code(ex) in ("PreconditionFailed", *_S3_MISSING_OBJECT_CODES):
                raise ComposeSourceChangedError(
                    f"{prefix.filename} changed during the copy"
                ) from ex
            raise
        await _s3_upload_parts_async(
            client, tail, bucket, key, upload_id, parts, len(ranges) + 1, config
        )

        parts.sort(key=lambda part: part["PartNumber"])
        response = await client.complete_multipart_upload(
            Bucket=bucket,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={"Parts": parts},
        )
    except BaseException:
        with anyio.move_on_after(_S3_ABORT_TIMEOUT, shield=True), suppress(Exception):
            await client.abort_multipart_upload(
                Bucket=bucket, Key=key, UploadId=upload_id
            )
        raise

    composed_etag = _s3_response_etag(response)
    if composed_etag is None:
        raise RuntimeError("S3 upload completed without returning an ETag")
    return composed_etag


def _write_and_release(f: BinaryIO, chunks: list[bytes]) -> None:
    """Write the one chunk in `chunks` to `f`, removing it from the list.

    AnyIO's asyncio worker thread drops its call's arguments only after it
    reports the result, and on a busy machine it may not run again until the
    event loop has fetched the next range. Emptying the list frees the chunk
    before that.
    """
    f.write(chunks.pop())


async def _s3_download_file_async(
    client: Any,
    bucket: str,
    key: str,
    local: str,
    config: TransferConfig,
    if_match: str | None = None,
) -> None:
    """Download an S3 object to `local` with concurrent ranged GETs.

    Every range is pinned to one ETag: `if_match` when given (the ``head_object``
    is then conditional too), else the one ``head_object`` returns.
    """
    import aiohttp
    from s3transfer.utils import S3_RETRYABLE_DOWNLOAD_ERRORS

    head = await client.head_object(
        Bucket=bucket, Key=key, **({"IfMatch": if_match} if if_match else {})
    )
    etag = if_match or head["ETag"]
    size = int(head["ContentLength"])
    part_starts = range(0, size, config.multipart_chunksize)
    pending = iter(part_starts)
    open(local, "wb").close()

    async def download_part(f: BinaryIO, start: int) -> None:
        response = await client.get_object(
            Bucket=bucket,
            Key=key,
            IfMatch=etag,
            Range=s3_range_header(start, min(start + config.multipart_chunksize, size)),
        )
        body = response["Body"]
        try:
            data = await body.read()
        except aiohttp.ClientPayloadError as e:
            raise ResponseStreamingError(error=e) from e
        finally:
            body.close()

        f.seek(start)
        await anyio.to_thread.run_sync(_write_and_release, f, [data])

    async def download_parts() -> None:
        with open(local, "r+b") as f:
            for start in pending:
                async for attempt in AsyncRetrying(
                    retry=retry_if_exception_type(S3_RETRYABLE_DOWNLOAD_ERRORS),
                    stop=stop_after_attempt(config.num_download_attempts),
                    reraise=True,
                ):
                    with attempt:
                        await download_part(f, start)

    await tg_collect(
        [download_parts] * min(config.max_request_concurrency, len(part_starts))
    )


def _s3_upload_fileobj_sync(
    client: Any,
    source: BinaryIO,
    bucket: str,
    key: str,
    config: TransferConfig | None = None,
) -> str | None:
    """Run boto3's managed upload and capture its final response ETag."""
    if not hasattr(client, "meta"):
        client.upload_fileobj(Fileobj=source, Bucket=bucket, Key=key, Config=config)
        return None

    from boto3.s3.transfer import TransferConfig
    from s3transfer.manager import TransferManager

    capture = _S3ETagCapture(client)
    # Always use the classic manager: the CRT manager bypasses the botocore
    # client proxy, so it cannot expose the completed upload's ETag here.
    with TransferManager(cast(Any, capture), config or TransferConfig()) as manager:
        manager.upload(source, bucket, key).result()
    return capture.require_etag()


def _s3_upload_fileobj_conditional_sync(
    client: Any,
    final_client: Any,
    source: BinaryIO,
    bucket: str,
    key: str,
    condition: Mapping[str, str],
    config: TransferConfig,
) -> str:
    """Upload `source` with `condition` on the final call, from an AnyIO worker.

    s3transfer cannot send ``IfMatch`` or ``IfNoneMatch``, so this is a small
    sequential upload: one ``put_object`` below the multipart threshold, else
    create, ``upload_part`` per chunk and ``complete_multipart_upload``. The
    final call goes through `final_client`. Cancellation is checked before each
    part and before the final call; a cancellation or error before the final
    call returns aborts the multipart upload.
    """
    anyio.from_thread.check_cancelled()
    body = _read_exactly_sync(
        source, max(config.multipart_threshold, config.multipart_chunksize)
    )
    if len(body) < config.multipart_threshold:
        anyio.from_thread.check_cancelled()
        response = final_client.put_object(
            Bucket=bucket, Key=key, Body=body, **condition
        )
    else:
        upload_id = client.create_multipart_upload(Bucket=bucket, Key=key)["UploadId"]
        try:
            parts: list[dict[str, Any]] = []
            while body:
                anyio.from_thread.check_cancelled()
                part_number = len(parts) + 1
                part = client.upload_part(
                    Bucket=bucket,
                    Key=key,
                    UploadId=upload_id,
                    PartNumber=part_number,
                    Body=body,
                )
                parts.append({"ETag": part["ETag"], "PartNumber": part_number})
                if len(body) < config.multipart_chunksize:
                    break
                body = _read_exactly_sync(source, config.multipart_chunksize)
            anyio.from_thread.check_cancelled()
            response = final_client.complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
                **condition,
            )
        except BaseException:
            with suppress(Exception):
                client.abort_multipart_upload(
                    Bucket=bucket, Key=key, UploadId=upload_id
                )
            raise

    etag = response.get("ETag")
    if etag is None:
        raise RuntimeError("S3 upload completed without returning an ETag")
    return str(etag).strip('"')


def _s3_download_file_if_match_sync(
    s3: Any, bucket: str, key: str, local: str, if_match: str, config: TransferConfig
) -> None:
    """Download an S3 object to `local` in ranges pinned to `if_match`, from an AnyIO worker.

    The synchronous counterpart of `_s3_download_file_async` for Trio: ranges
    are fetched one at a time, with a cancellation check before each.
    """
    from s3transfer.utils import S3_RETRYABLE_DOWNLOAD_ERRORS

    def read_range(start: int, end: int) -> bytes:
        anyio.from_thread.check_cancelled()
        response = s3.get_object(
            Bucket=bucket, Key=key, IfMatch=if_match, Range=s3_range_header(start, end)
        )
        body = response["Body"]
        try:
            return cast(bytes, body.read())
        finally:
            body.close()

    retrying = Retrying(
        retry=retry_if_exception_type(S3_RETRYABLE_DOWNLOAD_ERRORS),
        stop=stop_after_attempt(config.num_download_attempts),
        reraise=True,
    )
    head = s3.head_object(Bucket=bucket, Key=key, IfMatch=if_match)
    size = int(head["ContentLength"])
    with open(local, "wb") as f:
        for start in range(0, size, config.multipart_chunksize):
            end = min(start + config.multipart_chunksize, size)
            f.write(retrying(read_range, start, end))


def _is_s3_condition_failure(ex: ClientError, *, missing: bool) -> bool:
    """Whether `ex` reports a failed ``IfMatch`` / ``IfNoneMatch`` condition.

    A 412 (``PreconditionFailed``) or a 409 ``ConditionalRequestConflict`` (a
    concurrent conditional write to the same key). With `missing`, an absent
    object also counts: the caller expected a specific version to exist.
    """
    code = ex.response.get("Error", {}).get("Code")
    status = ex.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status == 412 or code in ("PreconditionFailed", "ConditionalRequestConflict"):
        return True
    return missing and code in _S3_MISSING_OBJECT_CODES


def _quoted_etag(etag: str) -> str:
    return '"' + etag.strip('"') + '"'


class _RetiredClient(NamedTuple):
    """An async S3 client rotated out by `client_ttl`, awaiting closure."""

    client: Any
    retired_at: float


class _S3ClientOptions(NamedTuple):
    """The s3fs storage options a native S3 client is built from."""

    anonymous: bool
    requester_pays: bool
    profile: str | None
    client_kwargs: dict[str, Any]
    config_kwargs: dict[str, Any]


def _s3_option_flag(value: Any) -> bool:
    # fsspec config files (INI) and FSSPEC_S3_* environment variables carry
    # strings, so "false" must not read as true.
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _resolve_s3_options(
    explicit: Mapping[str, Any] | None = None,
) -> _S3ClientOptions:
    """Resolve the s3fs storage options for a native S3 client.

    Merges the same sources the fsspec/s3fs path (`filesystem()`) sees, in
    the same precedence: the fsspec config ``s3`` section first (which
    already reflects the ``FSSPEC_S3_*`` environment as of fsspec import,
    exactly as s3fs sees it), then `DEFAULT_FS_OPTIONS` (which s3fs
    receives as explicit kwargs via `default_fs_options`, so it wins over
    config), then `explicit` options from the caller. With no fsspec S3
    configuration the result carries no endpoint, profile, credentials, or
    signature version, so botocore falls back to the AWS environment and
    shared config exactly as before (including S3 Express session
    signing).
    """
    import fsspec.config  # type: ignore[import-untyped]  # fsspec ships no type stubs

    merged: dict[str, Any] = dict(fsspec.config.conf.get("s3") or {})
    # DEFAULT_FS_OPTIONS directly, not default_fs_options(): the latter
    # refuses s3 under trio (where the native client is the supported
    # path) and adds fsspec-only cache flags. Its config_kwargs
    # (signature_version=s3v4, for s3fs) is dropped: forcing s3v4 on the
    # native client breaks S3 Express CreateSession signing for users
    # with no fsspec configuration, and the shallow update would replace
    # a configured config_kwargs wholesale. A config_kwargs from the
    # fsspec config or explicit options is honored as-is.
    defaults = dict(DEFAULT_FS_OPTIONS.get("s3", {}))
    defaults.pop("config_kwargs", None)
    merged.update(defaults)
    if explicit:
        merged.update(explicit)

    client_kwargs: dict[str, Any] = {}
    if isinstance(merged.get("client_kwargs"), Mapping):
        client_kwargs.update(merged["client_kwargs"])
    config_kwargs: dict[str, Any] = {}
    if isinstance(merged.get("config_kwargs"), Mapping):
        config_kwargs.update(merged["config_kwargs"])

    # Fold the top-level s3fs options into client_kwargs, where a value
    # already present in client_kwargs wins (it is the more specific
    # spelling, as in s3fs's create_client call).
    endpoint_url = merged.get("endpoint_url")
    if endpoint_url is not None:
        client_kwargs.setdefault("endpoint_url", endpoint_url)
    for client_key, option_keys in (
        ("aws_access_key_id", ("key", "username")),
        ("aws_secret_access_key", ("secret", "password")),
        ("aws_session_token", ("token",)),
    ):
        for option_key in option_keys:
            if merged.get(option_key) is not None:
                client_kwargs.setdefault(client_key, merged[option_key])
                break
    if merged.get("use_ssl") is not None:
        client_kwargs.setdefault("use_ssl", _s3_option_flag(merged["use_ssl"]))
    # A region in config_kwargs would override the client's region_name
    # in botocore, so route it through client_kwargs where an explicit
    # AsyncFilesystem region_name still wins.
    config_region = config_kwargs.pop("region_name", None)
    if config_region is not None:
        client_kwargs.setdefault("region_name", config_region)

    profile = merged.get("profile") or client_kwargs.pop("profile", None)
    return _S3ClientOptions(
        anonymous=_s3_option_flag(merged.get("anon", False)),
        requester_pays=_s3_option_flag(merged.get("requester_pays", False)),
        profile=str(profile) if profile else None,
        client_kwargs=client_kwargs,
        config_kwargs=config_kwargs,
    )


def _s3_client_kwargs(
    options: _S3ClientOptions, anonymous: bool, region_name: str | None
) -> dict[str, Any]:
    """Botocore `create_client` kwargs for `options`.

    An explicit `region_name` wins over the options; anonymous requests
    drop any configured credentials so UNSIGNED signing is not undermined
    by a profile or static keys. Absent values are omitted rather than
    passed as None, so botocore still reads the AWS environment (e.g.
    ``AWS_ENDPOINT_URL``) and the selected profile.
    """
    kwargs = dict(options.client_kwargs)
    if region_name is not None:
        kwargs["region_name"] = region_name
    if anonymous:
        for key in (
            "aws_access_key_id",
            "aws_secret_access_key",
            "aws_session_token",
        ):
            kwargs.pop(key, None)
    return {key: value for key, value in kwargs.items() if value is not None}


def _s3_config_kwargs(
    options: _S3ClientOptions, anonymous: bool, max_attempts: int
) -> dict[str, Any]:
    """Botocore `Config` kwargs: configured values under Inspect's fixed ones."""
    from botocore import UNSIGNED

    kwargs = dict(options.config_kwargs)
    kwargs.update(
        max_pool_connections=50,
        retries={"max_attempts": max_attempts, "mode": "adaptive"},
        # Disable boto3 1.36+ default integrity checksums.
        # The AwsChunkedWrapper body framing is buggy under
        # concurrent multipart uploads and intermittently
        # produces IncompleteBody from S3. See GH-3858.
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    if anonymous:
        kwargs["signature_version"] = UNSIGNED
    return kwargs


def _apply_requester_pays(client: Any) -> None:
    """Send ``RequestPayer=requester`` on every operation that accepts it.

    Injected through the botocore event system rather than at each call
    site, so get/head/list/put/multipart and transfer-manager operations
    are all covered, and operations whose input shape has no
    ``RequestPayer`` member are left untouched. An explicit
    ``RequestPayer`` from a caller is kept.
    """

    def add_request_payer(params: dict[str, Any], model: Any, **kwargs: Any) -> None:
        if model.input_shape is not None and "RequestPayer" in (
            model.input_shape.members
        ):
            params.setdefault("RequestPayer", "requester")

    client.meta.events.register("provide-client-params.s3", add_request_payer)


class AsyncFilesystem(AbstractAsyncContextManager["AsyncFilesystem"]):
    """Interface for reading/writing files that uses different interfaces depending on context

    1. Use aiobotocore when accessing s3 under the asyncio backend
    2. Use boto3 with anyio.to_thread when using s3 under the trio backend
    3. Use fsspec when using any other filesystem

    When used as a context manager, the filesystem is registered in a ContextVar
    so that it is shared with all downstream code within the same async context.
    If a shared filesystem already exists, the context manager reuses it and does
    not close it on exit (the original owner handles cleanup).
    """

    def __init__(
        self,
        anonymous: bool = False,
        region_name: str | None = None,
        client_ttl: float | None = None,
        s3_options: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize the filesystem.

        Args:
            anonymous: Use unsigned (anonymous) S3 requests.
            region_name: AWS region for the S3 client.
            s3_options: s3fs storage options (e.g. ``endpoint_url``,
                ``profile``, ``requester_pays``) for the native S3
                clients, overriding the fsspec S3 configuration they
                otherwise resolve from (see `_resolve_s3_options`), so
                native reads and writes go to the same endpoint with
                the same credentials as the fsspec/s3fs path.
            client_ttl: Recreate the cached async S3 client when it is older
                than this many seconds, so that externally rotated static
                credentials (e.g. tooling that rewrites ~/.aws/credentials)
                get picked up without a restart — botocore only auto-refreshes
                provider-based credentials (STS/SSO/IMDS); static keys are
                pinned at client creation. None (the default) never recreates;
                intended for long-lived instances such as the view server's
                shared filesystem.
        """
        self._anonymous = anonymous
        self._region_name = region_name
        self._client_ttl = client_ttl
        self._s3_options = s3_options
        self._s3_client: Any | None = None
        self._s3_client_final: Any | None = None
        self._s3_client_async: Any | None = None
        self._s3_client_final_async: Any | None = None
        self._s3_client_async_created: float = 0.0
        self._s3_clients_retired: list[_RetiredClient] = []
        self._s3_clients_held: list[Any] = []
        self._s3_lock = anyio.Lock()
        self._owns_context: bool = False

    async def get_size(self, filename: str) -> int:
        return (await self.info(filename)).size

    async def info(self, filename: str) -> FileInfo:
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)
            if current_async_backend() == "asyncio":
                return await _s3_info_async(await self.s3_client_async(), filename)
            with _map_missing_s3_object(filename):
                return await anyio.to_thread.run_sync(
                    s3_info, self.s3_client(), bucket, key, filename
                )
        else:
            fsw = filesystem(filename)
            if _is_async_remote(fsw):
                info = await _run_on_fsspec_loop(fsw.fs, fsw.fs._info(filename))
                return fsw._file_info(info)
            return fsw.info(filename)

    async def exists(self, filename: str) -> bool:
        """Return True if `filename` exists, False otherwise."""
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)
            if current_async_backend() == "asyncio":
                from botocore.exceptions import ClientError

                try:
                    await (await self.s3_client_async()).head_object(
                        Bucket=bucket, Key=key
                    )
                    return True
                except ClientError as e:
                    if (
                        e.response.get("Error", {}).get("Code")
                        in _S3_MISSING_OBJECT_CODES
                    ):
                        return False
                    raise
            return await anyio.to_thread.run_sync(
                s3_exists, self.s3_client(), bucket, key
            )
        else:
            fsw = filesystem(filename)
            if _is_async_remote(fsw):
                exists = await _run_on_fsspec_loop(fsw.fs, fsw.fs._exists(filename))
                return exists is True
            return fsw.exists(filename)

    async def read_file(self, filename: str) -> bytes:
        """Read a file's full contents.

        Raises ``FileNotFoundError`` for a missing file on every
        backend (S3 missing-key errors are normalized to it, matching
        the local branch).
        """
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)
            with _map_missing_s3_object(filename):
                if current_async_backend() == "asyncio":
                    response = await (await self.s3_client_async()).get_object(
                        Bucket=bucket, Key=key
                    )
                    body = response["Body"]
                    try:
                        return cast(bytes, await body.read())
                    finally:
                        body.close()

                else:
                    return await anyio.to_thread.run_sync(
                        s3_read_file, self.s3_client(), bucket, key
                    )
        else:
            fsw = filesystem(filename)
            if _is_async_remote(fsw):
                path = fsw.fs._strip_protocol(filename)
                return cast(
                    bytes, await _run_on_fsspec_loop(fsw.fs, fsw.fs._cat_file(path))
                )
            with file(filename, "rb") as f:
                return f.read()

    async def read_file_info(self, filename: str) -> FileContent:
        """Read a file's full contents with the ETag and Last-Modified they came from.

        One request on S3 (the ``get_object`` response carries both). A local
        file is opened, ``fstat``-ed and read through the same descriptor, so
        the time describes the bytes returned; other fsspec backends read, then
        look the file up. Raises ``FileNotFoundError`` for a missing file on
        every backend.
        """
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)
            with _map_missing_s3_object(filename):
                if current_async_backend() == "asyncio":
                    response = await (await self.s3_client_async()).get_object(
                        Bucket=bucket, Key=key
                    )
                    body = response["Body"]
                    try:
                        data = cast(bytes, await body.read())
                    finally:
                        body.close()
                    return _s3_file_content(data, response)
                return await anyio.to_thread.run_sync(
                    s3_read_file_info, self.s3_client(), bucket, key
                )
        fsw = filesystem(filename)
        if fsw.is_local():
            return await anyio.to_thread.run_sync(
                _local_read_file_info, local_path(filename)
            )
        if _is_async_remote(fsw):
            path = fsw.fs._strip_protocol(filename)
            data = await _run_on_fsspec_loop(fsw.fs, fsw.fs._cat_file(path))
            info = await self.info(filename)
        else:
            with file(filename, "rb") as f:
                data = f.read()
            info = fsw.info(filename)
        return FileContent(data=data, etag=info.etag, mtime=info.mtime)

    async def read_file_bytes(
        self,
        filename: str,
        start: int,
        end: int | None,
        *,
        if_match: str | None = None,
    ) -> ByteReceiveStream:
        """Stream the byte range [start, end) of a file (end=None reads to EOF).

        ``if_match`` pins an S3 read to that ETag: if the object has changed,
        the read raises :class:`ObjectChangedError`. Other backends ignore it.

        An async fsspec filesystem that provides ``_pinned_range_reader`` is
        read through it in 8 MiB ranges as the stream is consumed, all from
        one version of the file: a reader that stops early fetches only what
        it read, and memory is bounded by one range. Any other async fsspec
        filesystem (``gs://``, ``az://``, ...) reads the range in one backend
        call.
        """
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)
            with (
                _map_missing_s3_object(filename),
                _map_changed_s3_object(filename, if_match),
            ):
                if current_async_backend() == "asyncio":
                    response = await (await self.s3_client_async()).get_object(
                        Bucket=bucket,
                        Key=key,
                        Range=s3_range_header(start, end),
                        **_s3_if_match(if_match),
                    )
                    return _StreamingBodyByteReceiveStream(
                        response["Body"], _s3_response_etag(response)
                    )
                return _BytesByteReceiveStream(
                    await anyio.to_thread.run_sync(
                        functools.partial(
                            s3_read_file_bytes,
                            self.s3_client(),
                            bucket,
                            key,
                            start,
                            end,
                            if_match=if_match,
                        )
                    )
                )
        else:
            fs = filesystem(filename)
            if fs.is_local():
                # If local, use AnyIO's async/chunking file reading support
                return _AnyIOFileByteReceiveStream(local_path(filename), start, end)
            if _is_async_remote(fs):
                path = fs.fs._strip_protocol(filename)
                # as the file object's `seek` does; `_cat_file` would read a suffix
                if start < 0:
                    raise ValueError(f"Negative start offset: {start}")
                # the file object looks the file up and returns b"" here; older
                # gcsfs releases' `_cat_file` sends an unsatisfiable range instead
                if end is not None and end <= start:
                    await _run_on_fsspec_loop(fs.fs, fs.fs._info(path))
                    return _BytesByteReceiveStream(b"")
                pinned = await _pin_read(fs.fs, path, filename)
                if pinned is None:
                    return _BytesByteReceiveStream(
                        await _run_on_fsspec_loop(
                            fs.fs, fs.fs._cat_file(path, start=start, end=end)
                        )
                    )
                end = pinned.size if end is None else min(end, pinned.size)
                return _RangedRemoteByteReceiveStream(pinned.read, start, end)
            with file(filename, "rb") as f:
                f.seek(start)
                return _BytesByteReceiveStream(
                    f.read(-1 if end is None else end - start)
                )

    async def read_file_bytes_fully(
        self,
        filename: str,
        start: int,
        end: int | None,
        *,
        if_match: str | None = None,
    ) -> bytes:
        """Read the byte range [start, end) of a file into bytes (end=None reads to EOF).

        ``if_match`` is as for :meth:`read_file_bytes`. A local range is read
        in one worker thread rather than through :meth:`read_file_bytes`, whose
        file stream makes a thread hop for each open, seek, read and close;
        an async fsspec range is fetched in one request, even on a filesystem
        whose reads that method streams in ranges.
        """
        if not is_s3_filename(filename):
            fsw = filesystem(filename)
            if fsw.is_local():
                return await anyio.to_thread.run_sync(
                    _read_local_range, local_path(filename), start, end
                )
            # a negative or empty range keeps `read_file_bytes`'s checks
            if _is_async_remote(fsw) and start >= 0 and (end is None or end > start):
                path = fsw.fs._strip_protocol(filename)
                return cast(
                    bytes,
                    await _run_on_fsspec_loop(
                        fsw.fs, fsw.fs._cat_file(path, start=start, end=end)
                    ),
                )
        stream = await self.read_file_bytes(filename, start, end, if_match=if_match)
        chunks: list[bytes] = []
        try:
            # Pull in large chunks rather than the stream's default
            # iteration size — one thread/network hop per megabyte instead
            # of per 64KB matters when reading tens of MB into memory.
            while True:
                try:
                    chunks.append(await stream.receive(_READ_FULLY_CHUNK_SIZE))
                except EndOfStream:
                    break
        finally:
            await stream.aclose()
        return b"".join(chunks)

    async def read_file_into(
        self, filename: str, dest: BinaryIO, chunk_size: int = _READ_INTO_CHUNK_SIZE
    ) -> str | None:
        """Copy a file's full contents into an open binary file object.

        The download counterpart of :meth:`write_file_streaming`, for a
        destination that is a file object rather than a path (an anonymous
        temp file). A local source is copied in one worker thread
        (a thread hop per chunk through an async file would cost more than
        the copy), with cancellation checks between chunks. An S3 source
        streams into ``dest`` chunk by chunk: under
        trio the synchronous response is copied in a worker thread, with
        cancellation checks between chunks; under asyncio a byte stream
        from :meth:`read_file_bytes` is written inline (a buffered
        write of one chunk lands in the page cache faster than a thread hop
        would). An async fsspec filesystem (``gs://``, ``az://``, ...) is
        read with one ranged request per chunk on fsspec's own event loop,
        without blocking the caller's; one that provides
        ``_pinned_range_reader`` is read through it, so every chunk comes
        from one version of the file. Any other remote filesystem has no
        async API and, per the fsspec rule in AGENTS.md, cannot be read in a
        worker thread either, so it is read synchronously on the event loop
        one chunk at a time with a checkpoint between chunks: each stall is
        bounded by one chunk's fetch rather than the whole download.

        Returns the S3 object's ETag on the asyncio backend, taken from the
        response the bytes came from, so both describe the same object
        version; ``None`` on every other backend.

        Raises ``FileNotFoundError`` for a missing file on every backend.
        Cancellation waits for an active worker to close its response before
        returning, so the caller can safely close or reuse ``dest``.
        """
        etag: str | None = None
        if is_s3_filename(filename) and current_async_backend() != "asyncio":
            bucket, key = s3_bucket_and_key(filename)
            with _map_missing_s3_object(filename):
                await anyio.to_thread.run_sync(
                    s3_read_file_into, self.s3_client(), bucket, key, dest, chunk_size
                )
        elif is_s3_filename(filename):
            stream = await self.read_file_bytes(filename, 0, None)
            if isinstance(stream, _StreamingBodyByteReceiveStream):
                etag = stream.etag
            try:
                while True:
                    try:
                        chunk = await stream.receive(chunk_size)
                    except EndOfStream:
                        break
                    dest.write(chunk)
            finally:
                await stream.aclose()
        elif (fsw := filesystem(filename)).is_local():
            await anyio.to_thread.run_sync(
                _copy_local_file_into, local_path(filename), dest, chunk_size
            )
        elif _is_async_remote(fsw):
            path = fsw.fs._strip_protocol(filename)
            pinned = await _pin_read(fsw.fs, path, filename)
            if pinned is not None:
                for start in range(0, pinned.size, chunk_size):
                    end = min(start + chunk_size, pinned.size)
                    dest.write(await pinned.read(start, end))
            else:
                info = await _run_on_fsspec_loop(fsw.fs, fsw.fs._info(path))
                size = info["size"]
                for start in range(0, size, chunk_size):
                    end = min(start + chunk_size, size)
                    dest.write(
                        await _run_on_fsspec_loop(
                            fsw.fs, fsw.fs._cat_file(path, start=start, end=end)
                        )
                    )
        else:
            with file(filename, "rb") as src:
                while chunk := src.read(chunk_size):
                    dest.write(chunk)
                    await anyio.lowlevel.checkpoint()
        return etag

    async def read_file_suffix(self, filename: str, suffix_length: int) -> SuffixResult:
        """Read the last suffix_length bytes of a file.

        Uses a suffix range request (``bytes=-N``) to avoid a separate
        HEAD request for the file size.

        Returns:
            SuffixResult with data, file_size, and etag (S3 only).
        """
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)
            with _map_missing_s3_object(filename):
                if current_async_backend() == "asyncio":
                    response = await (await self.s3_client_async()).get_object(
                        Bucket=bucket, Key=key, Range=f"bytes=-{suffix_length}"
                    )
                    total_size = _s3_suffix_total_size(response)
                    etag_raw = response.get("ETag")
                    etag = cast(str, etag_raw).strip('"') if etag_raw else None
                    body = response["Body"]
                    try:
                        data = cast(bytes, await body.read())
                    finally:
                        body.close()
                    return SuffixResult(data, total_size, etag)
                else:
                    return await anyio.to_thread.run_sync(
                        s3_read_file_suffix,
                        self.s3_client(),
                        bucket,
                        key,
                        suffix_length,
                    )
        else:
            file_size = (await self.info(filename)).size
            start = max(0, file_size - suffix_length)
            data = await self.read_file_bytes_fully(filename, start, file_size)
            return SuffixResult(data, file_size)

    async def write_file(self, filename: str, content: bytes) -> str | None:
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)

            async def do_put() -> str | None:
                if current_async_backend() == "asyncio":
                    client = await self.s3_client_async()
                    return await _s3_upload_fileobj_async(
                        client, io.BytesIO(content), bucket, key
                    )
                else:
                    return await anyio.to_thread.run_sync(
                        s3_write_file, self.s3_client(), bucket, key, content
                    )

            return await _s3_put_with_retry(do_put, location=filename)
        else:
            with file(filename, "wb") as f:
                f.write(content)
            return None

    async def write_file_streaming(self, filename: str, source: BinaryIO) -> str | None:
        """Write a file from a binary stream without reading it all into memory.

        Uses the appropriate backend for streaming writes:
        - S3: native upload_fileobj with TransferConfig for multipart chunking
        - Local/other: chunked copy via fsspec with explicit block_size

        The source stream is never closed — the caller owns its lifecycle and
        may keep writing to / re-uploading it (e.g. ``EvalRecorder.flush()``
        reuses its temp file across flushes).

        Args:
            filename: Destination file path or URL.
            source: A readable binary file-like object.
        """
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)

            try:
                # Only retry streams we can replay exactly from their current offset.
                # Non-seekable streams use one upload attempt because a retry after a
                # partial read could otherwise write a truncated object.
                start = source.tell() if source.seekable() else None
                if start is not None:
                    source.seek(start)
            except (AttributeError, OSError):
                start = None

            async def do_put() -> str | None:
                if start is not None:
                    source.seek(start)
                if current_async_backend() == "asyncio":
                    client = await self.s3_client_async()
                    return await _s3_upload_fileobj_async(
                        client, source, bucket, key, _s3_transfer_config()
                    )
                else:
                    return await anyio.to_thread.run_sync(
                        s3_write_file_streaming,
                        self.s3_client(),
                        bucket,
                        key,
                        source,
                    )

            if start is None:
                return await do_put()
            else:
                return await _s3_put_with_retry(do_put, location=filename)
        else:
            with file(
                filename, "wb", fs_options={"block_size": _FSSPEC_WRITE_BLOCK_SIZE}
            ) as f:
                shutil.copyfileobj(source, f, length=_STREAMING_COPY_BUFSIZE)
            return None

    def can_compose(self, filename: str) -> bool:
        """Whether :meth:`compose_file` can write ``filename``.

        True for an ``s3://`` URL under the asyncio backend. Trio uploads
        through boto3 in a worker thread and keeps whole-file uploads.
        """
        return is_s3_filename(filename) and current_async_backend() == "asyncio"

    async def compose_file(
        self, filename: str, prefix: ComposeSource, tail: BinaryIO
    ) -> str:
        """Replace ``filename`` with ``prefix``'s leading bytes followed by ``tail``.

        The prefix is copied server-side (S3 ``UploadPartCopy``), so only
        ``tail``, read from its current position to EOF, is uploaded. A
        stale-signature failure is retried from the same tail position, as
        :meth:`write_file_streaming` does. ``tail`` is never closed.

        Returns:
            The new object's ETag.

        Raises:
            ComposeSourceChangedError: The source's ETag or size no longer
                matches ``prefix``, or the source is gone.
            ValueError: ``can_compose`` is false for ``filename``, the source
                is not an ``s3://`` URL, or ``prefix.length`` is under
                ``S3_COMPOSE_MIN_PREFIX``.
            ClientError: Any other S3 failure. A multipart upload this call
                created is aborted on every failure it observes.
        """
        if not self.can_compose(filename) or not is_s3_filename(prefix.filename):
            raise ValueError(
                f"Cannot compose {filename} from {prefix.filename}: both must be "
                "s3:// URLs under the asyncio backend"
            )
        if prefix.length < S3_COMPOSE_MIN_PREFIX:
            raise ValueError(
                f"Cannot compose {filename}: the prefix ({prefix.length} bytes) is "
                f"under the {S3_COMPOSE_MIN_PREFIX} byte minimum"
            )
        bucket, key = s3_bucket_and_key(filename)
        tail_start = tail.tell()

        async def do_compose() -> str:
            tail.seek(tail_start)
            client = await self.s3_client_async()
            return await _s3_compose_async(
                client, bucket, key, prefix, tail, _s3_transfer_config()
            )

        return await _s3_put_with_retry(do_compose, location=filename)

    async def write_file_conditional(
        self,
        filename: str,
        source: BinaryIO,
        *,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> str:
        """Upload `source` to an S3 key only if the key's current state matches.

        Exactly one of `if_match` (the expected ETag) and `if_none_match` (the
        key must not exist) is required. The condition is sent on the call that
        creates the object: ``put_object`` below the multipart threshold,
        ``complete_multipart_upload`` at or above it. A ``head_object`` check
        runs first, for backends that ignore the condition; for
        `if_none_match` it narrows the window rather than closing it.

        The final call is sent once, through a client with SDK retries off: a
        retry of a call that had in fact succeeded would be refused by its own
        condition. If it fails without a response (a timeout, a reset
        connection) or the task is cancelled after it was sent, the object may
        or may not have been written, and that error propagates as is. Part
        uploads and the check keep the usual retries. A failed or cancelled
        multipart upload is aborted.

        S3 URLs only; other backends have no conditional write.

        Args:
            filename: The S3 URL to write.
            source: A readable binary stream, read from its current position
                and left open.
            if_match: The ETag the object must have.
            if_none_match: Require that no object exists at `filename`.

        Returns:
            The new object's ETag.

        Raises:
            WriteConflictError: The condition failed: the object exists (with
                `if_none_match`), or it is missing or has another ETag (with
                `if_match`).
            ValueError: `filename` is not an S3 URL, or not exactly one
                condition was given.
        """
        if not is_s3_filename(filename):
            raise ValueError(f"Conditional writes support S3 URLs only: {filename}")
        if (if_match is None) == (not if_none_match):
            raise ValueError("Pass exactly one of if_match and if_none_match.")
        bucket, key = s3_bucket_and_key(filename)
        expected = if_match.strip('"') if if_match is not None else None
        condition = (
            {"IfMatch": _quoted_etag(expected)}
            if expected is not None
            else {"IfNoneMatch": "*"}
        )

        async def check(client: Any | None) -> None:
            try:
                info = (
                    await _s3_info_async(client, filename)
                    if client is not None
                    else await self.info(filename)
                )
                current = info.etag
            except FileNotFoundError:
                current = None
            if expected is None and current is not None:
                raise WriteConflictError(f"{filename} already exists.")
            if expected is not None and current != expected:
                raise WriteConflictError(
                    f"{filename} was modified or removed by another process. "
                    f"Expected ETag: {expected}, found: {current or 'no object'}."
                )

        try:
            if current_async_backend() == "asyncio":
                client = await self.s3_client_async()
                # held from the check on, through acquiring the final client
                # (which can rotate)
                with self._hold_s3_clients(client):
                    await check(client)
                    final_client = await self._s3_final_client_async()
                    with self._hold_s3_clients(final_client):
                        return await _s3_upload_fileobj_async(
                            client,
                            source,
                            bucket,
                            key,
                            _s3_transfer_config(),
                            condition=condition,
                            final_client=final_client,
                        )
            await check(None)
            etag = await anyio.to_thread.run_sync(
                _s3_upload_fileobj_conditional_sync,
                self.s3_client(),
                self._s3_final_client(),
                source,
                bucket,
                key,
                condition,
                _s3_transfer_config(),
            )
            # the worker is not abandoned on cancellation, so a cancellation
            # that arrived during its final call is raised here
            await anyio.lowlevel.checkpoint_if_cancelled()
            return etag
        except ClientError as ex:
            if _is_s3_condition_failure(ex, missing=expected is not None):
                raise WriteConflictError(
                    f"{filename} was changed by another process during the upload."
                    + (f" Expected ETag: {expected}." if expected else "")
                ) from ex
            raise

    async def get_file(self, remote: str, local: str) -> None:
        """Download `remote` to local path `local`.

        S3 downloads land in a sibling temp file and are renamed into
        place, so a partial download never masquerades as the file and an
        existing read-only target (restic writes repo files ``0400``) is
        replaced rather than opened for writing. boto3's ``download_file``
        does this itself; the asyncio path streams into the temp file. The
        non-S3 branch also downloads into a sibling temp file, so a link at
        `local` is replaced rather than written through; an async fsspec
        filesystem (``gs://``, ``az://``, ...) downloads on fsspec's own
        event loop without blocking the caller's. `local` may be a plain
        path (``~`` is expanded) or a ``file://`` URI.
        """
        local = os.path.expanduser(local_path(local))
        if is_s3_filename(remote):
            bucket, key = s3_bucket_and_key(remote)
            with _map_missing_s3_object(remote):
                if current_async_backend() == "asyncio":
                    client = await self.s3_client_async()
                    with _partial_beside(local) as partial_path:
                        await _s3_download_file_async(
                            client, bucket, key, partial_path, _s3_transfer_config()
                        )
                else:
                    await anyio.to_thread.run_sync(
                        s3_get_file, self.s3_client(), bucket, key, local
                    )
        else:
            fsw = filesystem(remote)
            with _partial_beside(local) as partial_path:
                if _is_async_remote(fsw):
                    await _run_on_fsspec_loop(
                        fsw.fs, fsw.fs._get_file(remote, partial_path)
                    )
                else:
                    fsw.get_file(remote, partial_path)

    async def get_file_if_match(self, remote: str, local: str, etag: str) -> None:
        """Download the S3 object `remote` to `local` only if its ETag is `etag`.

        Every request (the ``head_object`` for the size, then each ranged GET of
        the transfer chunk size) carries ``IfMatch: etag``, so all the bytes
        come from that version and memory is bounded by the chunk size times
        the concurrency (ranges are fetched one at a time on Trio). The
        download lands in a sibling temp file that replaces `local` on success
        and is removed on failure or cancellation. `local` is a local path or
        ``file://`` URI.

        S3 URLs only.

        Raises:
            WriteConflictError: The object was replaced or removed, before or
                during the download.
            ValueError: `remote` is not an S3 URL.
        """
        if not is_s3_filename(remote):
            raise ValueError(f"get_file_if_match supports S3 URLs only: {remote}")
        bucket, key = s3_bucket_and_key(remote)
        if_match = _quoted_etag(etag)
        local = local_path(local)
        partial_path = f"{local}.{uuid.uuid4().hex}.part"
        try:
            try:
                if current_async_backend() == "asyncio":
                    client = await self.s3_client_async()
                    with self._hold_s3_clients(client):
                        await _s3_download_file_async(
                            client,
                            bucket,
                            key,
                            partial_path,
                            _s3_transfer_config(),
                            if_match=if_match,
                        )
                else:
                    await anyio.to_thread.run_sync(
                        _s3_download_file_if_match_sync,
                        self.s3_client(),
                        bucket,
                        key,
                        partial_path,
                        if_match,
                        _s3_transfer_config(),
                    )
            except ClientError as ex:
                if _is_s3_condition_failure(ex, missing=True):
                    raise WriteConflictError(
                        f"{remote} was modified or removed by another process. "
                        f"Expected ETag: {if_match}."
                    ) from ex
                raise
            # a cancellation during the last range must not replace `local`
            await anyio.lowlevel.checkpoint_if_cancelled()
            os.replace(partial_path, local)
        finally:
            with suppress(FileNotFoundError):
                os.remove(partial_path)

    async def copy_file(self, source: str, destination: str) -> None:
        """Copy `source` to `destination`; either side may be local or remote.

        An s3 → s3 pair copies server-side (single `CopyObject` — capped
        at 5GB per object by S3, well above any file this codebase
        copies; restic pack files top out at 128MiB). A local
        destination's parent directory must already exist; it is written
        through a sibling temp file and renamed into place, so a link at
        the destination is replaced rather than written through. Pairs
        involving a non-s3 remote (gs://, az://, ...) buffer the file
        through memory — never `to_thread` over fsspec's own event-loop
        thread (deadlock hazard; see AGENTS.md), and fine for the file
        sizes above.
        """
        src_s3 = is_s3_filename(source)
        dst_s3 = is_s3_filename(destination)
        src_local = not src_s3 and filesystem(source).is_local()
        dst_local = not dst_s3 and filesystem(destination).is_local()
        if src_s3 and dst_s3:
            src_bucket, src_key = s3_bucket_and_key(source)
            dst_bucket, dst_key = s3_bucket_and_key(destination)

            async def do_copy() -> None:
                if current_async_backend() == "asyncio":
                    client = await self.s3_client_async()
                    await client.copy_object(
                        CopySource={"Bucket": src_bucket, "Key": src_key},
                        Bucket=dst_bucket,
                        Key=dst_key,
                    )
                else:
                    await anyio.to_thread.run_sync(
                        s3_copy_object,
                        self.s3_client(),
                        src_bucket,
                        src_key,
                        dst_bucket,
                        dst_key,
                    )

            await _s3_put_with_retry(do_copy, location=destination)
        elif src_local and dst_local:
            await anyio.to_thread.run_sync(
                _copy_local_file, local_path(source), local_path(destination)
            )
        elif dst_local:
            await self.get_file(source, local_path(destination))
        elif src_local:
            with open(local_path(source), "rb") as f:
                await self.write_file_streaming(destination, f)
        else:
            # a non-s3 remote is involved on at least one side: buffer
            # through memory using the per-scheme read/write paths
            await self.write_file(destination, await self.read_file(source))

    async def delete_file(self, filename: str) -> None:
        """Delete `filename`.

        Raises `FileNotFoundError` for a missing local file; S3 deletes
        are idempotent (no error for a missing key).
        """
        if is_s3_filename(filename):
            bucket, key = s3_bucket_and_key(filename)
            if current_async_backend() == "asyncio":
                client = await self.s3_client_async()
                await client.delete_object(Bucket=bucket, Key=key)
            else:
                await anyio.to_thread.run_sync(
                    s3_delete_object, self.s3_client(), bucket, key
                )
        else:
            fs = filesystem(filename)
            if fs.is_local():
                await anyio.to_thread.run_sync(fs.rm, filename)
            else:
                # non-s3 remote: run the sync fsspec call on the loop thread
                # rather than to_thread over fsspec's own event-loop thread
                # (deadlock hazard; see AGENTS.md) — matches `get_file`'s
                # non-s3 branch
                fs.rm(filename)

    @overload
    def iter_files(
        self,
        base: str,
        pattern: str = "*",
        *,
        recursive: bool = False,
        detail: Literal[False] = False,
    ) -> AsyncIterator[str]: ...

    @overload
    def iter_files(
        self,
        base: str,
        pattern: str = "*",
        *,
        recursive: bool = False,
        detail: Literal[True],
    ) -> AsyncIterator[FileInfo]: ...

    async def iter_files(
        self,
        base: str,
        pattern: str = "*",
        *,
        recursive: bool = False,
        detail: bool = False,
    ) -> AsyncIterator[str | FileInfo]:
        """Yield files under `base` — URIs, or `FileInfo` when ``detail=True``.

        Matching is fnmatch-on-basename (case-sensitive). When `recursive`
        is False, only direct children of `base` are considered; otherwise
        any file at any depth under `base` is considered.

        The `pattern` argument matches the basename only; it must not
        contain `/`. With ``detail=True`` each match is a `FileInfo`
        (name/size/mtime/etag) built from metadata the listing already
        returns — no extra stat calls.
        """
        if is_s3_filename(base):
            bucket, prefix = s3_bucket_and_key(base)
            prefix = prefix.rstrip("/") + "/" if prefix else ""
            if current_async_backend() == "asyncio":
                client = await self.s3_client_async()
                paginator = client.get_paginator("list_objects_v2")
                kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
                if not recursive:
                    kwargs["Delimiter"] = "/"
                async for page in paginator.paginate(**kwargs):
                    for obj in page.get("Contents", []):
                        if _is_s3_file_key(obj["Key"], pattern):
                            yield (
                                _s3_obj_to_file_info(bucket, obj)
                                if detail
                                else f"s3://{bucket}/{obj['Key']}"
                            )
            else:
                results = await anyio.to_thread.run_sync(
                    s3_iter_files,
                    self.s3_client(),
                    bucket,
                    prefix,
                    pattern,
                    recursive,
                    detail,
                )
                for r in results:
                    yield r
        else:
            fsw = filesystem(base)
            fs = fsw.fs
            on_loop = _is_async_remote(fsw)
            if recursive:
                if detail:
                    found = (
                        await _run_on_fsspec_loop(fs, fs._find(base, detail=True))
                        if on_loop
                        else fs.find(base, detail=True)
                    )
                    for path, info in found.items():
                        if fnmatchcase(path.rsplit("/", 1)[-1], pattern):
                            yield fsw._file_info(info)
                else:
                    paths = (
                        await _run_on_fsspec_loop(fs, fs._find(base))
                        if on_loop
                        else fs.find(base)
                    )
                    if isinstance(paths, dict):
                        paths = list(paths.keys())
                    for path in paths:
                        if fnmatchcase(path.rsplit("/", 1)[-1], pattern):
                            yield path
            else:
                entries = (
                    await _run_on_fsspec_loop(fs, fs._ls(base, detail=True))
                    if on_loop
                    else fs.ls(base, detail=True)
                )
                for entry in entries:
                    if entry["type"] == "file":
                        name = entry["name"]
                        if fnmatchcase(name.rsplit("/", 1)[-1], pattern):
                            yield fsw._file_info(entry) if detail else name

    async def iter_dirs(
        self, base: str, pattern: str = "*", *, recursive: bool = False
    ) -> AsyncIterator[str]:
        """Yield URIs (ending in `/`) of directory-like entries under `base`.

        Matching is fnmatch-on-terminal-name (case-sensitive). When
        `recursive` is False, only direct subdirectories of `base` are
        considered; otherwise matching directories at any depth are
        yielded once (deduplicated).

        The `pattern` argument matches the terminal name only; it must
        not contain `/`.
        """
        if is_s3_filename(base):
            bucket, prefix = s3_bucket_and_key(base)
            prefix = prefix.rstrip("/") + "/" if prefix else ""
            if current_async_backend() == "asyncio":
                client = await self.s3_client_async()
                paginator = client.get_paginator("list_objects_v2")
                if not recursive:
                    async for page in paginator.paginate(
                        Bucket=bucket, Prefix=prefix, Delimiter="/"
                    ):
                        for cp in page.get("CommonPrefixes", []):
                            cp_key = cp["Prefix"]
                            name = cp_key.rstrip("/").rsplit("/", 1)[-1]
                            if fnmatchcase(name, pattern):
                                yield f"s3://{bucket}/{cp_key}"
                else:
                    base_depth = len(prefix.rstrip("/").split("/")) if prefix else 0
                    seen: set[str] = set()
                    async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                        for obj in page.get("Contents", []):
                            key = obj["Key"]
                            parts = key.split("/")
                            for i in range(base_depth, len(parts) - 1):
                                if fnmatchcase(parts[i], pattern):
                                    dir_path = "/".join(parts[: i + 1])
                                    if dir_path not in seen:
                                        seen.add(dir_path)
                                        yield f"s3://{bucket}/{dir_path}/"
            else:
                results = await anyio.to_thread.run_sync(
                    s3_iter_dirs,
                    self.s3_client(),
                    bucket,
                    prefix,
                    pattern,
                    recursive,
                )
                for r in results:
                    yield r
        else:
            fsw = filesystem(base)
            fs = fsw.fs
            on_loop = _is_async_remote(fsw)
            if not recursive:
                entries = (
                    await _run_on_fsspec_loop(fs, fs._ls(base, detail=True))
                    if on_loop
                    else fs.ls(base, detail=True)
                )
                for entry in entries:
                    if entry["type"] == "directory":
                        name = entry["name"]
                        terminal = name.rstrip("/").rsplit("/", 1)[-1]
                        if fnmatchcase(terminal, pattern):
                            yield name.rstrip("/") + "/"
            elif on_loop:
                async for dirpath, dirnames in _walk_dirs(fs, base):
                    for dirname in dirnames:
                        if fnmatchcase(dirname, pattern):
                            yield f"{dirpath.rstrip('/')}/{dirname}/"
            else:
                for dirpath, dirnames, _ in fs.walk(base):
                    for dirname in dirnames:
                        if fnmatchcase(dirname, pattern):
                            yield f"{dirpath.rstrip('/')}/{dirname}/"

    async def list_dir(
        self, base: str, *, indirect_error: type[Exception] | None = None
    ) -> DirListing:
        """List the files and subdirectories directly under ``base``.

        One delimited listing: on S3 a single ``list_objects_v2`` sweep with
        ``Delimiter="/"``, taking ``Contents`` and ``CommonPrefixes`` from the
        same pages (``iter_files`` and ``iter_dirs`` would each sweep). Local
        directories use ``os.scandir`` without following directory symlinks,
        so a symlink loop cannot recurse; other fsspec backends use ``ls``.

        Paths keep the form ``base`` was given in (plain path, ``file://`` or
        ``s3://``); a ``file://`` child is built from its local path with
        ``to_uri``, so reserved characters in names are percent-encoded. Local
        ``mtime`` is in milliseconds, as on the other backends.

        Raises ``FileNotFoundError`` when a local ``base`` does not exist; an
        S3 prefix with no objects lists as empty.

        Other fsspec backends name each child after the last component of the
        entry ``ls`` returned, so an entry that is not a name directly under
        ``base`` (a key with an empty path component lists as ``base``
        itself) would read as a child. With ``indirect_error``, such an entry
        raises that error instead. Local and S3 names are not rebuilt, so a
        caller can check those itself.
        """
        prefix_path = base.rstrip("/")
        if is_s3_filename(base):
            bucket, prefix = s3_bucket_and_key(base)
            prefix = prefix.rstrip("/") + "/" if prefix else ""
            if current_async_backend() == "asyncio":
                client = await self.s3_client_async()
                paginator = client.get_paginator("list_objects_v2")
                pages = [
                    page
                    async for page in paginator.paginate(
                        Bucket=bucket, Prefix=prefix, Delimiter="/"
                    )
                ]
            else:
                pages = await anyio.to_thread.run_sync(
                    _s3_list_pages, self.s3_client(), bucket, prefix
                )
            files: list[FileInfo] = []
            dirs: list[str] = []
            for page in pages:
                for obj in page.get("Contents", []):
                    if _is_s3_file_key(obj["Key"], "*"):
                        files.append(_s3_obj_to_file_info(bucket, obj))
                for cp in page.get("CommonPrefixes", []):
                    dirs.append(f"s3://{bucket}/{cp['Prefix'].rstrip('/')}")
            return DirListing(files=files, dirs=dirs)

        fsw = filesystem(base)
        if fsw.is_local():
            return await anyio.to_thread.run_sync(
                _scandir_listing,
                local_path(base),
                prefix_path,
                base.startswith("file://"),
            )
        files = []
        dirs = []
        listed = fsw.fs._strip_protocol(base).rstrip("/") if indirect_error else None
        entries = (
            await _run_on_fsspec_loop(fsw.fs, fsw.fs._ls(base, detail=True))
            if _is_async_remote(fsw)
            else fsw.fs.ls(base, detail=True)
        )
        for entry in entries:
            name = entry["name"].rstrip("/").rsplit("/", 1)[-1]
            if indirect_error is not None:
                # compared in the backend's path form: some backends (WebHDFS)
                # name entries with the qualified URL they were listed with
                entry_path = fsw.fs._strip_protocol(entry["name"]).rstrip("/")
                parent, _, child = entry_path.rpartition("/")
                if not child or parent != listed:
                    raise indirect_error(
                        f"{base} lists {entry['name']}, which is not a file or "
                        "directory directly in it: a name with an empty path "
                        "component ('//') lists this way. Rename it."
                    )
            if entry["type"] == "directory":
                dirs.append(f"{prefix_path}/{name}")
            elif entry["type"] == "file":
                info = fsw._file_info(entry)
                files.append(info.model_copy(update={"name": f"{prefix_path}/{name}"}))
        return DirListing(files=files, dirs=dirs)

    async def list_s3_keys(self, base: str) -> list[str]:
        """Every object under the S3 prefix ``base/``, as ``s3://`` URLs.

        One recursive ``list_objects_v2`` sweep. Unlike ``iter_files``, it
        keeps directory markers (keys ending in ``/``, including ``base/``
        itself). Only keys under ``base`` followed by ``/`` are listed, so
        ``base-x/`` is not.

        Raises:
            ValueError: `base` is not an ``s3://`` URL.
        """
        if not is_s3_filename(base):
            raise ValueError(f"Not an S3 URL: {base}")
        bucket, prefix = s3_bucket_and_key(base)
        prefix = prefix.rstrip("/") + "/" if prefix else ""
        if current_async_backend() == "asyncio":
            client = await self.s3_client_async()
            paginator = client.get_paginator("list_objects_v2")
            pages = [
                page async for page in paginator.paginate(Bucket=bucket, Prefix=prefix)
            ]
        else:
            pages = await anyio.to_thread.run_sync(
                _s3_list_all_pages, self.s3_client(), bucket, prefix
            )
        return [
            f"s3://{bucket}/{obj['Key']}"
            for page in pages
            for obj in page.get("Contents", [])
        ]

    @override
    async def __aenter__(self) -> "AsyncFilesystem":
        existing = _current_async_fs.get()
        if existing is not None:
            self._owns_context = False
            return existing
        self._owns_context = True
        _current_async_fs.set(self)
        return self

    @override
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._owns_context:
            _current_async_fs.set(None)
            await self.close()

    async def close(
        self,
    ) -> None:
        clients = [retired.client for retired in self._s3_clients_retired]
        if self._s3_client_async is not None:
            clients.append(self._s3_client_async)
        if self._s3_client_final_async is not None:
            clients.append(self._s3_client_final_async)
        self._s3_client_async = None
        self._s3_client_final_async = None
        self._s3_clients_retired = []
        for client in clients:
            await client.__aexit__(None, None, None)

    def s3_client(self) -> Any:
        if self._s3_client is None:
            self._s3_client = self._create_s3_client(
                anonymous=self._anonymous,
                region_name=self._region_name,
                s3_options=self._s3_options,
            )

        return self._s3_client

    def _s3_final_client(self) -> Any:
        """The synchronous client for a conditional write's final call: no SDK retries."""
        if self._s3_client_final is None:
            self._s3_client_final = self._create_s3_client(
                anonymous=self._anonymous,
                region_name=self._region_name,
                max_attempts=0,
                s3_options=self._s3_options,
            )
        return self._s3_client_final

    @staticmethod
    def _create_s3_client(
        anonymous: bool = False,
        region_name: str | None = None,
        max_attempts: int = 10,
        s3_options: Mapping[str, Any] | None = None,
    ) -> Any:
        import boto3
        from botocore.config import Config

        options = _resolve_s3_options(s3_options)
        anonymous = anonymous or options.anonymous
        config = Config(**_s3_config_kwargs(options, anonymous, max_attempts))
        kwargs = _s3_client_kwargs(options, anonymous, region_name)
        # Without a configured profile, keep boto3's default session so
        # setup_default_session() credentials/region still apply, as
        # before; a configured profile needs its own session.
        if options.profile:
            client = boto3.Session(profile_name=options.profile).client(
                "s3", config=config, **kwargs
            )
        else:
            client = boto3.client("s3", config=config, **kwargs)
        if options.requester_pays:
            _apply_requester_pays(client)
        return client

    async def s3_client_async(self) -> Any:
        def expired() -> bool:
            if self._s3_client_async is None:
                return True
            return (
                self._client_ttl is not None
                and time.monotonic() - self._s3_client_async_created > self._client_ttl
            )

        if expired():
            async with self._s3_lock:
                if expired():
                    if self._s3_client_async is not None:
                        # retired, not closed: in-flight operations may still
                        # hold a reference to it; closed once a full client_ttl
                        # has passed (below, on a later rotation) or in close()
                        self._s3_clients_retired.append(
                            _RetiredClient(self._s3_client_async, time.monotonic())
                        )
                        self._s3_client_async = None
                    if self._s3_client_final_async is not None:
                        self._s3_clients_retired.append(
                            _RetiredClient(
                                self._s3_client_final_async, time.monotonic()
                            )
                        )
                        self._s3_client_final_async = None
                    client = await self._create_s3_client_async(
                        anonymous=self._anonymous,
                        region_name=self._region_name,
                        s3_options=self._s3_options,
                    )
                    self._s3_client_async = client
                    self._s3_client_async_created = time.monotonic()
                    if self._s3_clients_retired:
                        await self._close_retired_clients_past_grace()
        return self._s3_client_async

    async def _s3_final_client_async(self) -> Any:
        """The async client for a conditional write's final call: no SDK retries.

        Created on first use. `s3_client_async` retires it along with the main
        client when `client_ttl` expires, so it picks up rotated credentials
        too.
        """
        await self.s3_client_async()
        async with self._s3_lock:
            if self._s3_client_final_async is None:
                self._s3_client_final_async = await self._create_s3_client_async(
                    anonymous=self._anonymous,
                    region_name=self._region_name,
                    max_attempts=0,
                    s3_options=self._s3_options,
                )
            return self._s3_client_final_async

    @contextmanager
    def _hold_s3_clients(self, *clients: Any) -> Iterator[None]:
        """Keep `clients` open until the block exits, even once retired.

        A conditional write or download can outlast the grace period of
        `_close_retired_clients_past_grace`, and its final call or last range
        must not go through a closed client. Held clients that are due are
        closed on a later rotation, or by `close()`.
        """
        self._s3_clients_held.extend(clients)
        try:
            yield
        finally:
            for client in clients:
                self._s3_clients_held.remove(client)

    async def _close_retired_clients_past_grace(self) -> None:
        """Close retired clients that have aged past the reuse-safety grace.

        The grace period is one `client_ttl`: an operation still streaming
        through a retired client when it was rotated out gets at least a full
        TTL to finish before the client can be closed under it. Clients held
        by `_hold_s3_clients` are left open. Called only from
        `s3_client_async` while holding `_s3_lock`, so rotations (the only
        producer of retirees) and reaping never interleave.
        """
        assert self._client_ttl is not None
        now = time.monotonic()
        due = [
            retired
            for retired in self._s3_clients_retired
            if now - retired.retired_at > self._client_ttl
            and retired.client not in self._s3_clients_held
        ]
        if due:
            self._s3_clients_retired = [
                retired for retired in self._s3_clients_retired if retired not in due
            ]
            for retired in due:
                try:
                    await retired.client.__aexit__(None, None, None)
                except Exception:
                    logger.warning("Error closing retired S3 client", exc_info=True)

    @staticmethod
    async def _create_s3_client_async(
        anonymous: bool = False,
        region_name: str | None = None,
        max_attempts: int = 10,
        s3_options: Mapping[str, Any] | None = None,
    ) -> Any:
        from aiobotocore.config import AioConfig
        from aiobotocore.session import AioSession, get_session

        options = _resolve_s3_options(s3_options)
        anonymous = anonymous or options.anonymous
        session = (
            AioSession(profile=options.profile) if options.profile else get_session()
        )
        config = AioConfig(**_s3_config_kwargs(options, anonymous, max_attempts))
        client = await session.create_client(
            "s3", config=config, **_s3_client_kwargs(options, anonymous, region_name)
        ).__aenter__()
        if options.requester_pays:
            _apply_requester_pays(client)
        return client


async def _s3_info_async(client: Any, filename: str) -> FileInfo:
    bucket, key = s3_bucket_and_key(filename)
    with _map_missing_s3_object(filename):
        response = await client.head_object(Bucket=bucket, Key=key)
    return _s3_head_to_file_info(filename, response)


def _s3_head_to_file_info(filename: str, response: dict[str, Any]) -> FileInfo:
    size = cast(int, response["ContentLength"])
    last_modified = response.get("LastModified")
    mtime = last_modified.timestamp() * 1000 if last_modified else None
    etag_raw = response.get("ETag")
    etag = cast(str, etag_raw).strip('"') if etag_raw else None
    return FileInfo(name=filename, type="file", size=size, mtime=mtime, etag=etag)


def _s3_obj_to_file_info(bucket: str, obj: dict[str, Any]) -> FileInfo:
    """Build a FileInfo from a `list_objects_v2` `Contents` entry.

    Mirrors `FileSystem._file_info`: name is the full `s3://` URI and mtime is
    `LastModified` in milliseconds, so listings match the fsspec-built path.
    """
    last_modified = obj.get("LastModified")
    mtime = last_modified.timestamp() * 1000 if last_modified else None
    etag_raw = obj.get("ETag")
    etag = cast(str, etag_raw).strip('"') if etag_raw else None
    return FileInfo(
        name=f"s3://{bucket}/{obj['Key']}",
        type="file",
        size=cast(int, obj.get("Size", 0)),
        mtime=mtime,
        etag=etag,
    )


def s3_info(s3: Any, bucket: str, key: str, filename: str) -> FileInfo:
    response = s3.head_object(Bucket=bucket, Key=key)
    return _s3_head_to_file_info(filename, response)


def s3_read_file(s3: Any, bucket: str, key: str) -> bytes:
    response = s3.get_object(Bucket=bucket, Key=key)
    return cast(bytes, response["Body"].read())


def s3_read_file_info(s3: Any, bucket: str, key: str) -> FileContent:
    response = s3.get_object(Bucket=bucket, Key=key)
    return _s3_file_content(cast(bytes, response["Body"].read()), response)


def _s3_file_content(data: bytes, response: dict[str, Any]) -> FileContent:
    last_modified = response.get("LastModified")
    etag_raw = response.get("ETag")
    return FileContent(
        data=data,
        etag=cast(str, etag_raw).strip('"') if etag_raw else None,
        mtime=last_modified.timestamp() * 1000 if last_modified else None,
    )


def _local_read_file_info(path: str) -> FileContent:
    with open(path, "rb") as f:
        mtime = os.fstat(f.fileno()).st_mtime * 1000
        return FileContent(data=f.read(), etag=None, mtime=mtime)


def s3_range_header(start: int, end: int | None) -> str:
    """Range header for [start, end) — end=None is an open-ended range."""
    return f"bytes={start}-" if end is None else f"bytes={start}-{end - 1}"


def _s3_if_match(etag: str | None) -> dict[str, str]:
    """``get_object``'s ``IfMatch`` argument pinning a read to ``etag``.

    ETags are kept without their quotes; an HTTP entity tag needs them.
    """
    if etag is None:
        return {}
    return {"IfMatch": '"' + etag.strip('"') + '"'}


def s3_read_file_bytes(
    s3: Any,
    bucket: str,
    key: str,
    start: int,
    end: int | None,
    *,
    if_match: str | None = None,
) -> bytes:
    response = s3.get_object(
        Bucket=bucket,
        Key=key,
        Range=s3_range_header(start, end),
        **_s3_if_match(if_match),
    )
    return cast(bytes, response["Body"].read())


def s3_read_file_into(
    s3: Any, bucket: str, key: str, dest: BinaryIO, chunk_size: int
) -> None:
    """Stream an S3 response into a caller-owned file from an AnyIO worker.

    Memory is bounded by ``chunk_size``. Close the response on success,
    failure or cancellation, leaving the destination's lifecycle to its owner.
    """
    response = s3.get_object(Bucket=bucket, Key=key)
    body = response["Body"]
    try:
        while True:
            anyio.from_thread.check_cancelled()
            chunk = body.read(chunk_size)
            if not chunk:
                break
            dest.write(chunk)
    finally:
        body.close()


def _s3_suffix_total_size(response: dict[str, Any]) -> int:
    """Object size from the response to a suffix range (``bytes=-N``) read.

    S3 answers a suffix range on a zero-byte object with a 200 without
    ``Content-Range``; the size is then the body length.
    """
    content_range: str | None = response.get("ContentRange")
    if content_range is None:
        return int(response["ContentLength"])
    return int(content_range.split("/")[-1])


def s3_read_file_suffix(
    s3: Any, bucket: str, key: str, suffix_length: int
) -> SuffixResult:
    response = s3.get_object(Bucket=bucket, Key=key, Range=f"bytes=-{suffix_length}")
    total_size = _s3_suffix_total_size(response)
    etag_raw = response.get("ETag")
    etag = cast(str, etag_raw).strip('"') if etag_raw else None
    data = cast(bytes, response["Body"].read())
    return SuffixResult(data, total_size, etag)


def s3_write_file(s3: Any, bucket: str, key: str, content: bytes) -> str | None:
    return _s3_upload_fileobj_sync(s3, io.BytesIO(content), bucket, key)


class _CloseShieldedReader:
    """File-like proxy that turns ``close()`` into a no-op.

    s3transfer's non-multipart PUT path (uploads below ``multipart_threshold``)
    closes the source fileobj when the request body is closed. Callers of the
    sync streaming write own the stream's lifecycle and reuse it after the
    upload — ``EvalRecorder.flush()`` reopens its temp-file zip after every
    flush — so the upload must not close it. (The multipart path reads parts
    into memory and never closes the source; the async path reads parts into
    memory and doesn't close either.)

    Everything except ``close`` is delegated via ``__getattr__`` so the proxy
    presents exactly the source's interface — s3transfer routes uploads by
    probing capabilities with ``hasattr`` fallbacks, and proxying only an
    enumerated subset would change how duck-typed sources are handled.
    """

    def __init__(self, fileobj: BinaryIO) -> None:
        self._fileobj = fileobj

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fileobj, name)

    def close(self) -> None:
        pass


def s3_write_file_streaming(
    s3: Any, bucket: str, key: str, source: BinaryIO
) -> str | None:
    """Upload a file-like stream to S3 via boto3 managed transfer.

    Multipart above the transfer-config threshold, a single PUT below it.
    The source stream is left open either way (see ``_CloseShieldedReader``);
    returns the completed upload's ETag when available.
    """
    return _s3_upload_fileobj_sync(
        s3,
        cast(BinaryIO, _CloseShieldedReader(source)),
        bucket,
        key,
        _s3_transfer_config(),
    )


def _is_stale_signature_error(ex: BaseException) -> bool:
    return (
        isinstance(ex, ClientError)
        and ex.response.get("Error", {}).get("Code") == "RequestTimeTooSkewed"
    )


def _log_s3_retry_attempt(location: str) -> Callable[[RetryCallState], None]:
    def log_attempt(retry_state: RetryCallState) -> None:
        from inspect_ai._util.retry import report_http_retry, sample_context_prefix

        ex = retry_state.outcome.exception() if retry_state.outcome else None
        request_id = ""
        if isinstance(ex, ClientError):
            request_id = ex.response.get("ResponseMetadata", {}).get("RequestId", "")

        report_http_retry("transient")
        logger.log(
            HTTP,
            "%sS3 write to %s hit RequestTimeTooSkewed on attempt %d; "
            "retrying in %.0fs (request id %s)",
            sample_context_prefix(),
            location,
            retry_state.attempt_number,
            retry_state.upcoming_sleep,
            request_id or "unknown",
        )

    return log_attempt


_PutResult = TypeVar("_PutResult")


async def _s3_put_with_retry(
    do_put: Callable[[], Coroutine[Any, Any, _PutResult]], *, location: str
) -> _PutResult:
    # bound by attempt count only (each attempt re-signs the request). A
    # wall-clock stop (stop_after_delay) is exactly wrong for this error:
    # a stale signature means the attempt itself was delayed (e.g. queued
    # behind a starved connection pool for 15+ minutes), so a single slow
    # failure would exhaust the budget and the write would never be retried
    # with a fresh signature.
    async for attempt in AsyncRetrying(
        retry=retry_if_exception(_is_stale_signature_error),
        wait=wait_exponential_jitter(),
        stop=stop_after_attempt(5),
        sleep=anyio.sleep,
        before_sleep=_log_s3_retry_attempt(location),
        reraise=True,
    ):
        with attempt:
            return await do_put()
    raise AssertionError("S3 retry loop exited without returning or raising")


def s3_get_file(s3: Any, bucket: str, key: str, filename: str) -> None:
    s3.download_file(Bucket=bucket, Key=key, Filename=filename)


def s3_copy_object(
    s3: Any, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str
) -> None:
    s3.copy_object(
        CopySource={"Bucket": src_bucket, "Key": src_key},
        Bucket=dst_bucket,
        Key=dst_key,
    )


def s3_delete_object(s3: Any, bucket: str, key: str) -> None:
    s3.delete_object(Bucket=bucket, Key=key)


def _is_s3_file_key(key: str, pattern: str) -> bool:
    """Whether a listed key is a file whose basename matches ``pattern``.

    Zero-byte "directory marker" keys (``prefix/``, created by the S3
    console's "Create folder" and by some sync tools) are not files —
    their empty basename would otherwise match ``*``.
    """
    return not key.endswith("/") and fnmatchcase(key.rsplit("/", 1)[-1], pattern)


def s3_iter_files(
    s3: Any,
    bucket: str,
    prefix: str,
    pattern: str,
    recursive: bool,
    detail: bool = False,
) -> list[str | FileInfo]:
    paginator = s3.get_paginator("list_objects_v2")
    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
    if not recursive:
        kwargs["Delimiter"] = "/"
    results: list[str | FileInfo] = []
    for page in paginator.paginate(**kwargs):
        for obj in page.get("Contents", []):
            if _is_s3_file_key(obj["Key"], pattern):
                results.append(
                    _s3_obj_to_file_info(bucket, obj)
                    if detail
                    else f"s3://{bucket}/{obj['Key']}"
                )
    return results


def _s3_list_pages(s3: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    paginator = s3.get_paginator("list_objects_v2")
    return list(paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"))


def _s3_list_all_pages(s3: Any, bucket: str, prefix: str) -> list[dict[str, Any]]:
    paginator = s3.get_paginator("list_objects_v2")
    return list(paginator.paginate(Bucket=bucket, Prefix=prefix))


def _scandir_listing(directory: str, prefix_path: str, as_uri: bool) -> DirListing:
    """A local directory's children (see :meth:`AsyncFilesystem.list_dir`)."""
    files: list[FileInfo] = []
    dirs: list[str] = []
    with os.scandir(directory) as entries:
        for entry in entries:
            path = (
                to_uri(os.path.join(directory, entry.name))
                if as_uri
                else f"{prefix_path}/{entry.name}"
            )
            if entry.is_dir(follow_symlinks=False):
                dirs.append(path)
            elif entry.is_file():
                stat = entry.stat()
                files.append(
                    FileInfo(
                        name=path,
                        type="file",
                        size=stat.st_size,
                        mtime=stat.st_mtime * 1000,
                    )
                )
    return DirListing(files=files, dirs=dirs)


def s3_iter_dirs(
    s3: Any, bucket: str, prefix: str, pattern: str, recursive: bool
) -> list[str]:
    paginator = s3.get_paginator("list_objects_v2")
    results: list[str] = []
    if not recursive:
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
            for cp in page.get("CommonPrefixes", []):
                cp_key = cp["Prefix"]
                name = cp_key.rstrip("/").rsplit("/", 1)[-1]
                if fnmatchcase(name, pattern):
                    results.append(f"s3://{bucket}/{cp_key}")
    else:
        base_depth = len(prefix.rstrip("/").split("/")) if prefix else 0
        seen: set[str] = set()
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                parts = key.split("/")
                for i in range(base_depth, len(parts) - 1):
                    if fnmatchcase(parts[i], pattern):
                        dir_path = "/".join(parts[: i + 1])
                        if dir_path not in seen:
                            seen.add(dir_path)
                            results.append(f"s3://{bucket}/{dir_path}/")
    return results


def s3_exists(s3: Any, bucket: str, key: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in _S3_MISSING_OBJECT_CODES:
            return False
        raise


def s3_bucket_and_key(filename: str) -> tuple[str, str]:
    parsed = urlparse(filename)
    bucket = parsed.netloc
    key = parsed.path.lstrip("/")
    return bucket, key


def is_s3_filename(filename: str) -> bool:
    return filename.startswith("s3://")


_current_async_fs: ContextVar[AsyncFilesystem | None] = ContextVar(
    "_current_async_fs", default=None
)


_T = TypeVar("_T")


def _is_async_remote(fsw: FileSystem) -> bool:
    """Whether reads from `fsw` go through :func:`_run_on_fsspec_loop`."""
    fs = fsw.fs
    # a `DirFileSystem` is async by class even over a synchronous filesystem,
    # whose coroutines it then calls
    while "dir" in _protocols(fs):
        fs = fs.fs
    # These keep the file-object path. HTTP's `_cat_file` doesn't check that
    # the server honoured the range, and its size can be unknown (the file
    # streams). `ReferenceFileSystem._info` calls its targets' synchronous API,
    # which can't run on fsspec's loop.
    return bool(fs.async_impl) and not {"http", "https", "reference"} & _protocols(fs)


def _protocols(fs: Any) -> set[str]:
    protocol = fs.protocol
    return set(protocol if isinstance(protocol, tuple) else (protocol,))


class _PinnedRead(NamedTuple):
    """One version of a file, as bound by a filesystem's ``_pinned_range_reader``."""

    size: int
    read: _RangeReader


async def _pin_read(fs: Any, path: str, filename: str) -> _PinnedRead | None:
    """Bind a reader to one version of `path`, if the fsspec filesystem `fs` can.

    An async fsspec filesystem opts in by defining ``_pinned_range_reader``
    (see "Custom Filesystems" in the docs); this returns None for one that
    doesn't. The returned ``read(start, end)`` runs on fsspec's loop and
    raises ``OSError`` unless it gets exactly ``end - start`` bytes.
    """
    bind = getattr(fs, "_pinned_range_reader", None)
    if bind is None:
        return None
    size, backend_read = await _run_on_fsspec_loop(fs, bind(path))

    async def read(start: int, end: int) -> bytes:
        data: bytes = await _run_on_fsspec_loop(fs, backend_read(start, end))
        if len(data) != end - start:
            raise OSError(
                f"{filename}: the pinned reader returned {len(data)} bytes for "
                f"the {end - start}-byte range starting at {start}"
            )
        return data

    return _PinnedRead(size=size, read=read)


async def _run_on_fsspec_loop(fs: Any, coro: Coroutine[Any, Any, _T]) -> _T:
    """Run `coro`, a coroutine of the async fsspec filesystem `fs`, on fsspec's loop.

    Like ``fsspec.asyn.sync()``, but the caller's event loop keeps running. On
    cancellation it waits for the coroutine to finish, then re-raises: backends
    such as the Azure SDK start child tasks that cancelling the coroutine would
    not stop, so a cancel takes as long as the request in flight, with no upper
    bound for a slow whole-object transfer. As with ``sync()``, a
    ``TimeoutError`` is raised as ``FSTimeoutError``.
    """
    # `sync()` without its blocking wait: no thread pool is nested over
    # fsspec's loop, so the fsspec rule in AGENTS.md holds
    backend = current_async_backend()
    # as `run_coroutine_threadsafe` does: `start` can't report a failure
    if not asyncio.iscoroutine(coro):
        raise TypeError(f"A coroutine object is required, not {type(coro)!r}")
    try:
        # an `asynchronous=True` filesystem runs on the caller's asyncio loop;
        # `fs.loop` raises in a forked child, as `sync()` does
        loop = asyncio.get_running_loop() if fs.asynchronous else fs.loop
    except BaseException:
        coro.close()
        raise
    if loop is None or loop.is_closed():
        coro.close()
        raise RuntimeError("Loop is not running")

    # a wake-up only schedules work on the caller's loop: that loop may itself
    # be blocked in a synchronous fsspec call, so waiting on it would deadlock
    done = anyio.Event()
    if backend == "trio":
        import trio

        token = trio.lowlevel.current_trio_token()

        def wake() -> None:
            token.run_sync_soon(done.set)
    else:
        caller_loop = asyncio.get_running_loop()

        def wake() -> None:
            caller_loop.call_soon_threadsafe(done.set)

    tasks: list[asyncio.Task[_T]] = []

    def start() -> None:
        task = loop.create_task(coro)
        # fires even for a task cancelled before its first step
        task.add_done_callback(lambda _: wake())
        tasks.append(task)

    loop.call_soon_threadsafe(start)
    try:
        await done.wait()
    except BaseException:
        while not done.is_set():
            try:
                with anyio.CancelScope(shield=True):
                    await done.wait()
            except anyio.get_cancelled_exc_class():
                # a repeated native asyncio cancel reaches through the shield
                continue
        if not tasks[0].cancelled():
            # retrieved so asyncio doesn't log it; the cancellation wins
            tasks[0].exception()
        raise
    try:
        return tasks[0].result()
    except TimeoutError as ex:
        raise FSTimeoutError from ex


async def _walk_dirs(fs: Any, path: str) -> AsyncIterator[tuple[str, list[str]]]:
    """``(dirpath, dirnames)`` per directory, lazily, as ``fs.walk(path)`` yields them."""
    path = fs._strip_protocol(path)
    # `_ls`, not `_walk`: adlfs defines `_walk` as an unrelated synchronous helper
    try:
        listing = await _run_on_fsspec_loop(fs, fs._ls(path, detail=True))
    except (FileNotFoundError, OSError):
        return
    dirs: dict[str, str] = {}
    for info in listing:
        pathname = info["name"].rstrip("/")
        if info["type"] == "directory" and pathname != path:
            dirs[pathname.rsplit("/", 1)[-1]] = pathname
    yield path, list(dirs)
    for pathname in dirs.values():
        async for entry in _walk_dirs(fs, pathname):
            yield entry


def with_async_fs(
    main: Callable[[], Coroutine[Any, Any, _T]],
) -> Callable[[], Coroutine[Any, Any, _T]]:
    """Wrap an async callable so it runs with a shared AsyncFilesystem."""

    async def wrapper() -> _T:
        async with AsyncFilesystem():
            return await main()

    return wrapper


def get_async_filesystem() -> AsyncFilesystem:
    """Get the current shared AsyncFilesystem from the ContextVar.

    Raises:
        RuntimeError: If no AsyncFilesystem has been established via
            ``async with AsyncFilesystem()``.
    """
    fs = _current_async_fs.get()
    if fs is None:
        raise RuntimeError(
            "No AsyncFilesystem is available. "
            "Use 'async with AsyncFilesystem()' to establish one."
        )
    return fs


@contextmanager
def bind_async_filesystem(fs: AsyncFilesystem) -> Iterator[None]:
    """Bind `fs` as the shared AsyncFilesystem for the current context.

    Unlike ``async with AsyncFilesystem()``, this neither creates nor closes a
    filesystem — the caller owns ``fs``'s lifecycle. Within the bound scope (and
    any child tasks that inherit the context), ``get_async_filesystem()`` and
    ``async with AsyncFilesystem()`` reuse ``fs``, so downstream S3 access shares
    its client and connection pool.

    Intended for binding a single long-lived, pre-warmed filesystem around a
    unit of work — e.g. per-request in ASGI middleware — so reads don't re-pay
    client/connection setup. Safe to nest; the previous binding is restored on
    exit.
    """
    token = _current_async_fs.set(fs)
    try:
        yield
    finally:
        _current_async_fs.reset(token)


@functools.cache
def _s3_transfer_config() -> TransferConfig:
    # boto3 S3 multipart upload configuration for streaming writes.
    # Values are the boto3.s3.transfer.TransferConfig library defaults
    # as of 2026-03-07.
    # - multipart_threshold: use multipart upload for files larger than this
    # - multipart_chunksize: size of each part in a multipart upload
    # - max_concurrency: maximum threads for concurrent part uploads
    from boto3.s3.transfer import TransferConfig

    return TransferConfig(
        multipart_threshold=8 * 1024 * 1024,  # 8 MB
        multipart_chunksize=8 * 1024 * 1024,  # 8 MB
        max_concurrency=10,
    )


# Concurrent UploadPartCopy requests per compose. Higher than the upload bound
# above: each copy runs at only ~40-55 MB/s on S3's side, and 10 at a time was
# measured slower than main's whole upload on an in-region EC2 host. The S3
# client's connection pool (max_pool_connections=50) caps the requests of
# composes that share it.
_S3_MAX_COPY_CONCURRENCY = 32


# fsspec write buffer size for cloud storage backends (GCS, Azure, etc.).
# 4MB is the fsspec AbstractFileSystem.blocksize library default
# as of 2026-03-07. We set to 8 MB to match boto3 values above.
# When the in-memory write buffer reaches this size, it is flushed as
# a multipart upload part. Individual backends may override this class
# attribute with a different default.
_FSSPEC_WRITE_BLOCK_SIZE = 8 * 1024 * 1024  # 8 MB

# Size of chunks read from the source stream per iteration when
# copying to local or fsspec-backed files via shutil.copyfileobj.
_STREAMING_COPY_BUFSIZE = 16 * 1024 * 1024  # 16 MB

# Granularity for `read_file_bytes_fully`: one read hop (remote) or one
# cancellation check (local) per chunk while accumulating a range into memory.
_READ_FULLY_CHUNK_SIZE = 1024 * 1024  # 1 MB

_S3_ABORT_TIMEOUT = 30


def _read_local_range(path: str, start: int, end: int | None) -> bytes:
    """Blocking local range read for ``read_file_bytes_fully`` — run in a worker thread."""
    remaining = None if end is None else max(0, end - start)
    chunks: list[bytes] = []
    with open(path, "rb") as f:
        f.seek(start)
        while remaining != 0:
            anyio.from_thread.check_cancelled()
            size = _READ_FULLY_CHUNK_SIZE
            chunk = f.read(size if remaining is None else min(size, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return b"".join(chunks)


def _copy_local_file_into(path: str, dest: BinaryIO, chunk_size: int) -> None:
    """Blocking local copy for ``read_file_into`` — run in a worker thread."""
    with open(path, "rb") as src:
        while True:
            anyio.from_thread.check_cancelled()
            chunk = src.read(chunk_size)
            if not chunk:
                break
            dest.write(chunk)
