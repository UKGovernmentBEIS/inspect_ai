import asyncio
import functools
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Iterator, cast
from unittest.mock import AsyncMock, Mock

import aiohttp
import anyio
import anyio.lowlevel
import boto3
import fsspec.asyn  # type: ignore[import-untyped]  # fsspec ships no type stubs
import pytest
from aiobotocore.awsrequest import AioAWSResponse
from anyio import EndOfStream
from anyio.abc import ByteReceiveStream
from boto3.s3.transfer import TransferConfig
from botocore.awsrequest import AWSPreparedRequest, AWSResponse, HTTPHeaders
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ResponseStreamingError,
)
from botocore.httpsession import URLLib3Session
from test_helpers.utils import skip_if_trio

from inspect_ai._util import asyncfiles
from inspect_ai._util._async import current_async_backend, run_coroutine, tg_collect
from inspect_ai._util.asyncfiles import (
    S3_COMPOSE_MIN_PREFIX,
    AsyncFilesystem,
    ComposeSource,
    ComposeSourceChangedError,
    ObjectChangedError,
    _current_async_fs,
    _RetiredClient,
    _s3_compose_async,
    _s3_copy_ranges,
    _s3_download_file_async,
    _s3_upload_fileobj_async,
    get_async_filesystem,
    s3_bucket_and_key,
    s3_read_file_suffix,
    s3_write_file_streaming,
)
from inspect_ai._util.error import WriteConflictError
from inspect_ai._util.file import filesystem, to_uri
from inspect_ai._util.nofollow import is_temp_name

S3_BUCKET = "s3://test-bucket"


# =============================================================================
# Tests for read_file_into(): copy a file into an open file object
# =============================================================================
async def test_read_file_into_local_file(tmp_path: Path) -> None:
    # local branch: one worker thread, honouring chunk_size
    payload = os.urandom(3 * 1024 + 100)
    source = tmp_path / "source.bin"
    source.write_bytes(payload)

    with tempfile.TemporaryFile() as dest:
        async with AsyncFilesystem() as fs:
            etag = await fs.read_file_into(str(source), dest, chunk_size=1024)
        dest.seek(0)
        assert dest.read() == payload
    assert etag is None


async def test_read_file_into_s3_returns_the_response_etag(mock_s3: None) -> None:
    # the seed's compose prefix pins the prior log to the version it copied,
    # so the ETag must come from the same response as the bytes
    payload = os.urandom(3 * 1024)
    s3_path = f"{S3_BUCKET}/read_file_into/etag.bin"
    with tempfile.TemporaryFile() as dest:
        async with AsyncFilesystem() as fs:
            await fs.write_file(s3_path, payload)
            etag = await fs.read_file_into(s3_path, dest, chunk_size=1024)
            info = await fs.info(s3_path)
        dest.seek(0)
        assert dest.read() == payload
    if current_async_backend() == "asyncio":
        assert etag == info.etag
    else:
        assert etag is None


@pytest.mark.parametrize("as_uri", [False, True])
async def test_read_file_into_local_cancellation_joins_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_uri: bool
) -> None:
    source = tmp_path / "source file.bin"
    source.write_bytes(b"x" * (33 * 1024))
    writing = anyio.Event()
    release = threading.Event()
    exited = False
    cancelled = False
    writes = 0

    with tempfile.TemporaryFile() as dest:
        original_write = dest.write

        def write(chunk: bytes) -> int:
            nonlocal writes, exited
            writes += 1
            anyio.from_thread.run_sync(writing.set)
            assert release.wait(timeout=10)
            try:
                return original_write(chunk)
            finally:
                exited = True

        monkeypatch.setattr(dest, "write", write)
        async with AsyncFilesystem() as fs:

            async def copy() -> None:
                nonlocal cancelled
                try:
                    await fs.read_file_into(
                        source.as_uri() if as_uri else str(source), dest, 1024
                    )
                except anyio.get_cancelled_exc_class():
                    cancelled = True
                    assert exited and not dest.closed
                    raise

            async with anyio.create_task_group() as group:
                group.start_soon(copy)
                try:
                    await writing.wait()
                    group.cancel_scope.cancel()
                finally:
                    release.set()
        assert cancelled and exited
        assert writes == 1
        assert dest.tell() == 1024
        assert not dest.closed


async def test_read_file_into_missing_local_file_raises(tmp_path: Path) -> None:
    with tempfile.TemporaryFile() as dest:
        async with AsyncFilesystem() as fs:
            with pytest.raises(FileNotFoundError):
                await fs.read_file_into(str(tmp_path / "missing.bin"), dest)


async def test_read_file_into_non_s3_remote_reads_in_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a non-S3 remote filesystem (memory:// stands in for gs://, az://) has no
    # async client and cannot be read in a worker thread (the fsspec rule), so
    # it is read on the event loop one chunk at a time, yielding between chunks
    import anyio.lowlevel

    from inspect_ai._util.file import file

    chunk_size = 1024
    payload = os.urandom(chunk_size * 3 + 100)
    location = "memory://read_file_into/source.bin"
    with file(location, "wb") as f:
        f.write(payload)

    yields = 0
    original_checkpoint = anyio.lowlevel.checkpoint

    async def counting_checkpoint() -> None:
        nonlocal yields
        yields += 1
        await original_checkpoint()

    monkeypatch.setattr(anyio.lowlevel, "checkpoint", counting_checkpoint)

    with tempfile.TemporaryFile() as dest:
        async with AsyncFilesystem() as fs:
            await fs.read_file_into(location, dest, chunk_size=chunk_size)
        dest.seek(0)
        assert dest.read() == payload
    # one yield per chunk read (three full chunks and the partial last one)
    assert yields == 4


@pytest.mark.parametrize("s3_backend", ["asyncio", "trio"])
@pytest.mark.parametrize("failure", [None, "read", "write"])
async def test_read_file_into_s3_streams_and_closes_response(
    s3_backend: str, failure: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect_ai._util.asyncfiles as asyncfiles

    monkeypatch.setattr(asyncfiles, "current_async_backend", lambda: s3_backend)
    payload = b"bounded download" * 1000
    chunk_size = 1024

    with tempfile.TemporaryFile() as dest:
        position = 0
        closed = False

        def read(size: int = -1) -> bytes:
            nonlocal position
            assert size == chunk_size
            # Each chunk reaches the destination before the next is fetched.
            assert dest.tell() == position
            if failure == "read" and position:
                raise OSError("read failed")
            chunk = payload[position : position + size]
            position += len(chunk)
            return chunk

        async def read_async(size: int = -1) -> bytes:
            await anyio.lowlevel.checkpoint()
            return read(size)

        def close() -> None:
            nonlocal closed
            closed = True

        body = Mock(read=read_async if s3_backend == "asyncio" else read, close=close)
        client = Mock(get_object=Mock(return_value={"Body": body}))
        if s3_backend == "asyncio":
            client.get_object = AsyncMock(return_value={"Body": body})
        if failure == "write":
            monkeypatch.setattr(
                dest, "write", Mock(side_effect=OSError("write failed"))
            )

        async with AsyncFilesystem() as fs:
            monkeypatch.setattr(fs, "s3_client", lambda: client)
            monkeypatch.setattr(fs, "s3_client_async", AsyncMock(return_value=client))
            if failure:
                with pytest.raises(OSError, match=f"{failure} failed"):
                    await fs.read_file_into(f"{S3_BUCKET}/prior.eval", dest, chunk_size)
            else:
                await fs.read_file_into(f"{S3_BUCKET}/prior.eval", dest, chunk_size)
                dest.seek(0)
                assert dest.read() == payload
        assert closed
        assert not dest.closed
        assert client.get_object.call_count == 1


async def test_read_file_into_s3_cancellation_closes_worker_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import inspect_ai._util.asyncfiles as asyncfiles

    monkeypatch.setattr(asyncfiles, "current_async_backend", lambda: "trio")
    reading = anyio.Event()
    # This gate crosses the worker-thread boundary; the loop signals reading
    # with AnyIO, and releases the blocking SDK read after cancellation.
    release = threading.Event()
    closed = False
    cancelled = False
    reads = 0

    def read(size: int = -1) -> bytes:
        nonlocal reads
        reads += 1
        assert size == 1024
        anyio.from_thread.run_sync(reading.set)
        assert release.wait(timeout=10)
        return b"partial"

    def close() -> None:
        nonlocal closed
        closed = True

    client = Mock(get_object=Mock(return_value={"Body": Mock(read=read, close=close)}))
    with tempfile.TemporaryFile() as dest:
        async with AsyncFilesystem() as fs:
            monkeypatch.setattr(fs, "s3_client", lambda: client)

            async def copy() -> None:
                nonlocal cancelled
                try:
                    await fs.read_file_into(f"{S3_BUCKET}/prior.eval", dest, 1024)
                except anyio.get_cancelled_exc_class():
                    cancelled = True
                    raise

            async with anyio.create_task_group() as tg:
                tg.start_soon(copy)
                try:
                    await reading.wait()
                    tg.cancel_scope.cancel()
                finally:
                    release.set()
            assert cancelled and closed
            assert reads == 1
            assert not dest.closed


@pytest.mark.parametrize("code", ["NoSuchKey", "AccessDenied"])
async def test_read_file_into_sync_s3_preserves_error_contract(
    code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect_ai._util.asyncfiles as asyncfiles

    monkeypatch.setattr(asyncfiles, "current_async_backend", lambda: "trio")
    error = ClientError({"Error": {"Code": code}}, "GetObject")
    client = Mock(get_object=Mock(side_effect=error))
    with tempfile.TemporaryFile() as dest:
        async with AsyncFilesystem() as fs:
            monkeypatch.setattr(fs, "s3_client", lambda: client)
            expected = FileNotFoundError if code == "NoSuchKey" else ClientError
            with pytest.raises(expected):
                await fs.read_file_into(f"{S3_BUCKET}/prior.eval", dest)
            assert not dest.closed


# =============================================================================
# Tests for read_file_bytes() with local files
# Code path: LocalFileStream (uses AnyIO async file operations)
# =============================================================================
async def test_local_read_file_bytes_basic_chunking():
    """Test read_file_bytes with local files and basic chunked reading."""
    test_data = b"Hello, World!"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            stream = await fs.read_file_bytes(temp_path, 0, len(test_data))

            chunk1 = await stream.receive(5)
            assert chunk1 == b"Hello"

            chunk2 = await stream.receive(7)
            assert chunk2 == b", World"

            chunk3 = await stream.receive(10)
            assert chunk3 == b"!"

            with pytest.raises(EndOfStream):
                await stream.receive(10)

            await stream.aclose()
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_read_all_at_once():
    """Test reading entire range at once from local file."""
    test_data = b"0123456789"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            stream = await fs.read_file_bytes(temp_path, 0, len(test_data))

            chunk = await stream.receive(100)
            assert chunk == test_data

            with pytest.raises(EndOfStream):
                await stream.receive(10)

            await stream.aclose()
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_empty_range():
    """Test reading empty byte range from local file."""
    test_data = b"0123456789"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            stream = await fs.read_file_bytes(temp_path, 5, 5)

            with pytest.raises(EndOfStream):
                await stream.receive(10)

            await stream.aclose()
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_with_offset():
    """Test read_file_bytes with start/end offsets on local file."""
    test_data = b"0123456789ABCDEFGHIJ"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            stream = await fs.read_file_bytes(temp_path, 5, 15)

            chunk1 = await stream.receive(5)
            assert chunk1 == b"56789"

            chunk2 = await stream.receive(5)
            assert chunk2 == b"ABCDE"

            with pytest.raises(EndOfStream):
                await stream.receive(10)

            await stream.aclose()
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_small_chunks():
    """Test read_file_bytes with very small chunk sizes on local file."""
    test_data = b"0123456789"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            stream = await fs.read_file_bytes(temp_path, 2, 8)

            chunks = []
            try:
                while True:
                    chunk = await stream.receive(2)
                    chunks.append(chunk)
            except EndOfStream:
                pass

            assert b"".join(chunks) == b"234567"
            await stream.aclose()
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_large_file():
    """Test read_file_bytes with larger local file and multiple chunks."""
    test_data = b"0123456789" * 100  # 1000 bytes

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            stream = await fs.read_file_bytes(temp_path, 10, 50)

            chunks = []
            try:
                while True:
                    chunk = await stream.receive(15)
                    chunks.append(chunk)
            except EndOfStream:
                pass

            result = b"".join(chunks)
            assert result == test_data[10:50]

            await stream.aclose()
    finally:
        Path(temp_path).unlink()


# =============================================================================
# Tests for read_file_bytes_fully() with local files
# This function reads a byte range and consumes it fully into bytes
# =============================================================================
async def test_local_read_file_bytes_fully_basic():
    """Test read_file_bytes_fully with basic byte range."""
    test_data = b"Hello, World!"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            result = await fs.read_file_bytes_fully(temp_path, 0, len(test_data))
            assert result == test_data
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_fully_with_offset():
    """Test read_file_bytes_fully with start/end offsets."""
    test_data = b"0123456789ABCDEFGHIJ"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            result = await fs.read_file_bytes_fully(temp_path, 5, 15)
            assert result == b"56789ABCDE"
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_fully_empty_range():
    """Test read_file_bytes_fully with empty byte range."""
    test_data = b"0123456789"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            result = await fs.read_file_bytes_fully(temp_path, 5, 5)
            assert result == b""
    finally:
        Path(temp_path).unlink()


@pytest.mark.parametrize("as_uri", [False, True])
async def test_local_read_file_bytes_fully_one_thread_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_uri: bool
) -> None:
    """A local range read is a single worker-thread call, bounded or open-ended."""
    data = b"0123456789" * 1000
    path = tmp_path / "data file.bin"
    path.write_bytes(data)
    filename = path.as_uri() if as_uri else str(path)
    calls = 0
    real_run_sync = anyio.to_thread.run_sync

    async def counting_run_sync(
        func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal calls
        calls += 1
        return await real_run_sync(func, *args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", counting_run_sync)

    async with AsyncFilesystem() as fs:
        assert await fs.read_file_bytes_fully(filename, 100, 500) == data[100:500]
        assert calls == 1
        assert await fs.read_file_bytes_fully(filename, 9990, None) == b"0123456789"
        assert calls == 2
        with pytest.raises(FileNotFoundError):
            await fs.read_file_bytes_fully(str(tmp_path / "missing"), 0, 10)


async def test_local_read_file_bytes_fully_cancellation_closes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling a local read stops it between chunks and closes the file."""
    path = tmp_path / "data.bin"
    path.write_bytes(b"x" * 4096)
    monkeypatch.setattr(asyncfiles, "_READ_FULLY_CHUNK_SIZE", 1024)
    reading = anyio.Event()
    release = threading.Event()
    opened: list[io.BufferedReader] = []
    reads = 0
    cancelled = False

    class BlockingFile:
        def __init__(self, f: io.BufferedReader) -> None:
            self.f = f
            opened.append(f)

        def __enter__(self) -> "BlockingFile":
            return self

        def __exit__(self, *exc: object) -> None:
            self.f.close()

        def seek(self, pos: int) -> int:
            return self.f.seek(pos)

        def read(self, size: int) -> bytes:
            nonlocal reads
            reads += 1
            anyio.from_thread.run_sync(reading.set)
            assert release.wait(timeout=10)
            return self.f.read(size)

    monkeypatch.setattr(
        asyncfiles,
        "open",
        lambda file, mode: BlockingFile(cast(io.BufferedReader, open(file, mode))),
        raising=False,
    )

    async with AsyncFilesystem() as fs:

        async def read() -> None:
            nonlocal cancelled
            try:
                await fs.read_file_bytes_fully(str(path), 0, None)
            except anyio.get_cancelled_exc_class():
                cancelled = True
                raise

        async with anyio.create_task_group() as group:
            group.start_soon(read)
            try:
                with anyio.fail_after(10):
                    await reading.wait()
                group.cancel_scope.cancel()
            finally:
                release.set()

    assert cancelled
    assert reads == 1
    assert opened[0].closed


async def test_local_read_file_bytes_fully_large_file():
    """Test read_file_bytes_fully with larger file."""
    test_data = b"0123456789" * 1000  # 10,000 bytes

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            result = await fs.read_file_bytes_fully(temp_path, 100, 500)
            assert result == test_data[100:500]
            assert len(result) == 400
    finally:
        Path(temp_path).unlink()


async def test_local_read_file_bytes_fully_entire_file():
    """Test read_file_bytes_fully reading entire file."""
    test_data = b"Test content for full file read"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            result = await fs.read_file_bytes_fully(temp_path, 0, len(test_data))
            assert result == test_data
    finally:
        Path(temp_path).unlink()


# =============================================================================
# Tests for info() with local files
# =============================================================================
async def test_local_info_file():
    """Test info() returns correct FileInfo for a local file."""
    test_data = b"Hello, World!"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            info = await fs.info(temp_path)
            assert info.type == "file"
            assert info.size == len(test_data)
            assert info.mtime is not None
            assert info.name.endswith(Path(temp_path).name)
    finally:
        Path(temp_path).unlink()


async def test_local_info_directory():
    """Test info() returns correct FileInfo for a local directory."""
    with tempfile.TemporaryDirectory() as temp_dir:
        async with AsyncFilesystem() as fs:
            info = await fs.info(temp_dir)
            assert info.type == "directory"
            assert info.name.endswith(Path(temp_dir).name)


async def test_local_info_size_matches_get_size():
    """Test that info().size matches get_size() for local files."""
    test_data = b"0123456789" * 50  # 500 bytes

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            info = await fs.info(temp_path)
            size = await fs.get_size(temp_path)
            assert info.size == size
    finally:
        Path(temp_path).unlink()


async def test_local_get_size():
    """Test AsyncFilesystem.get_size with local files."""
    test_data = b"0123456789" * 50  # 500 bytes

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            size = await fs.get_size(temp_path)
            assert size == 500
    finally:
        Path(temp_path).unlink()


async def test_local_read_file():
    """Test AsyncFilesystem.read_file with local files."""
    test_data = b"Hello, World!"

    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(test_data)
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            content = await fs.read_file(temp_path)
            assert content == test_data
    finally:
        Path(temp_path).unlink()


async def test_read_file_info_local_returns_the_content_and_its_mtime(
    tmp_path: Path,
) -> None:
    path = tmp_path / "manifest.json"
    path.write_bytes(b"{}")
    os.utime(path, (1_700_000_000, 1_700_000_000))
    async with AsyncFilesystem() as fs:
        content = await fs.read_file_info(str(path))
        with pytest.raises(FileNotFoundError):
            await fs.read_file_info(str(tmp_path / "absent"))
    assert content.data == b"{}"
    assert content.etag is None
    assert content.mtime == pytest.approx(1_700_000_000 * 1000)


async def test_read_file_info_s3_returns_the_response_etag_and_last_modified(
    mock_s3: None,
) -> None:
    import boto3

    s3 = boto3.client("s3")
    s3.put_object(Bucket="test-bucket", Key="read_file_info/m.json", Body=b"{}")
    head = s3.head_object(Bucket="test-bucket", Key="read_file_info/m.json")
    async with AsyncFilesystem() as fs:
        content = await fs.read_file_info(f"{S3_BUCKET}/read_file_info/m.json")
        with pytest.raises(FileNotFoundError):
            await fs.read_file_info(f"{S3_BUCKET}/read_file_info/absent.json")
    assert content.data == b"{}"
    assert content.etag == head["ETag"].strip('"')
    assert content.mtime == head["LastModified"].timestamp() * 1000


async def test_read_file_bytes_s3_pinned_to_an_etag_fails_once_the_object_changes(
    mock_s3: None,
) -> None:
    import boto3

    s3 = boto3.client("s3")
    s3.put_object(Bucket="test-bucket", Key="if_match/a.bin", Body=b"0123456789")
    etag = s3.head_object(Bucket="test-bucket", Key="if_match/a.bin")["ETag"]
    url = f"{S3_BUCKET}/if_match/a.bin"
    sent: list[str | None] = []

    def record(request: Any, **kwargs: Any) -> None:
        sent.append(request.headers.get("If-Match"))

    async with AsyncFilesystem() as fs:
        client = (
            await fs.s3_client_async()
            if current_async_backend() == "asyncio"
            else fs.s3_client()
        )
        client.meta.events.register("before-send.s3.GetObject", record)
        pinned = await fs.read_file_bytes_fully(url, 2, 5, if_match=etag.strip('"'))
        s3.put_object(Bucket="test-bucket", Key="if_match/a.bin", Body=b"abcdefghij")
        with pytest.raises(ObjectChangedError):
            await fs.read_file_bytes_fully(url, 2, 5, if_match=etag.strip('"'))
        unpinned = await fs.read_file_bytes_fully(url, 2, 5)
    assert (pinned, unpinned) == (b"234", b"cde")
    # an HTTP entity tag, quoted
    assert [h.decode() if isinstance(h, bytes) else h for h in sent] == [
        etag,
        etag,
        None,
    ]


async def test_write_file_local():
    """Test AsyncFilesystem.write_file with local files."""
    test_data = b"Test write data"

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir) / "test_file.bin"

        async with AsyncFilesystem() as fs:
            await fs.write_file(str(temp_path), test_data)

        # Verify file was written correctly
        with open(temp_path, "rb") as f:
            content = f.read()
            assert content == test_data


# =============================================================================
# Tests for list_dir
# =============================================================================


async def test_list_dir_local_lists_direct_children_only(tmp_path: Path) -> None:
    (tmp_path / "a.eval").write_bytes(b"abc")
    (tmp_path / "sub" / "deeper").mkdir(parents=True)
    (tmp_path / "sub" / "b.eval").write_bytes(b"b")
    # a directory symlink is neither listed as a directory nor followed
    (tmp_path / "loop").symlink_to(tmp_path, target_is_directory=True)

    async with AsyncFilesystem() as fs:
        listing = await fs.list_dir(str(tmp_path))
        uri_listing = await fs.list_dir(tmp_path.as_uri())

    assert [f.name for f in listing.files] == [f"{tmp_path}/a.eval"]
    assert listing.files[0].size == 3
    assert listing.files[0].mtime == pytest.approx(
        (tmp_path / "a.eval").stat().st_mtime * 1000
    )
    assert listing.dirs == [f"{tmp_path}/sub"]
    # paths keep the form the base was given in
    assert [f.name for f in uri_listing.files] == [f"{tmp_path.as_uri()}/a.eval"]


async def test_list_dir_file_uri_encodes_reserved_characters(tmp_path: Path) -> None:
    from inspect_ai._util.file import local_path

    (tmp_path / "percent%20literal.eval").write_bytes(b"x")
    (tmp_path / "dir #1?x").mkdir()

    async with AsyncFilesystem() as fs:
        listing = await fs.list_dir(tmp_path.as_uri())

    # each child decodes back to the real path, not a sibling or a fragment
    assert [local_path(f.name) for f in listing.files] == [
        str(tmp_path / "percent%20literal.eval")
    ]
    assert [local_path(d) for d in listing.dirs] == [str(tmp_path / "dir #1?x")]
    assert all(d.startswith("file://") for d in listing.dirs)


async def test_list_dir_local_missing_raises(tmp_path: Path) -> None:
    async with AsyncFilesystem() as fs:
        with pytest.raises(FileNotFoundError):
            await fs.list_dir(str(tmp_path / "absent"))


async def test_list_dir_s3_returns_files_and_prefixes_from_one_listing(
    mock_s3: None,
) -> None:
    import boto3

    s3 = boto3.client("s3")
    for key in ("list_dir/a.eval", "list_dir/sub/b.eval", "list_dir/sub/c/d.eval"):
        s3.put_object(Bucket="test-bucket", Key=key, Body=b"xy")
    # a zero-byte "folder" marker is not a file
    s3.put_object(Bucket="test-bucket", Key="list_dir/", Body=b"")

    async with AsyncFilesystem() as fs:
        listing = await fs.list_dir(f"{S3_BUCKET}/list_dir/")
        empty = await fs.list_dir(f"{S3_BUCKET}/no_such_prefix")

    assert [f.name for f in listing.files] == [f"{S3_BUCKET}/list_dir/a.eval"]
    assert listing.files[0].size == 2 and listing.files[0].etag
    assert listing.dirs == [f"{S3_BUCKET}/list_dir/sub"]
    assert empty.files == [] and empty.dirs == []


async def test_list_s3_keys_lists_every_object_with_directory_markers(
    mock_s3: None,
) -> None:
    import boto3

    s3 = boto3.client("s3")
    for key in ("keys/", "keys/a.eval", "keys/sub/", "keys/sub/b", "keys-x/c"):
        s3.put_object(Bucket="test-bucket", Key=key, Body=b"")

    async with AsyncFilesystem() as fs:
        keys = await fs.list_s3_keys(f"{S3_BUCKET}/keys")
        with pytest.raises(ValueError, match="Not an S3 URL"):
            await fs.list_s3_keys("/tmp/keys")

    assert sorted(keys) == [
        f"{S3_BUCKET}/keys/",
        f"{S3_BUCKET}/keys/a.eval",
        f"{S3_BUCKET}/keys/sub/",
        f"{S3_BUCKET}/keys/sub/b",
    ]


# =============================================================================
# Tests for write_file_streaming
# =============================================================================


async def test_write_file_streaming_local():
    """Test AsyncFilesystem.write_file_streaming with local files."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Small data
        small_data = b"Hello streaming world!" * 100
        small_path = str(Path(temp_dir) / "small.bin")
        source = io.BytesIO(small_data)

        async with AsyncFilesystem() as fs:
            await fs.write_file_streaming(small_path, source)

        with open(small_path, "rb") as f:
            assert f.read() == small_data

        # Large data exceeding _STREAMING_COPY_BUFSIZE (16MB)
        large_data = b"\xab" * (20 * 1024 * 1024)  # 20MB
        large_path = str(Path(temp_dir) / "large.bin")
        source = io.BytesIO(large_data)

        async with AsyncFilesystem() as fs:
            await fs.write_file_streaming(large_path, source)

        with open(large_path, "rb") as f:
            assert f.read() == large_data


async def test_write_file_streaming_s3(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test AsyncFilesystem.write_file_streaming with mock S3."""
    if current_async_backend() == "trio":

        def reject_transfer_manager_factory(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("Trio S3 uploads must not auto-select the CRT manager")

        monkeypatch.setattr(
            "boto3.s3.transfer.create_transfer_manager",
            reject_transfer_manager_factory,
        )

    test_data = b"\xab" * (10 * 1024 * 1024)  # 10MB, exceeds 8MB multipart threshold
    s3_path = f"{S3_BUCKET}/streaming_test/file.bin"

    source = io.BytesIO(test_data)
    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_streaming(s3_path, source)
        assert not source.closed
        result = await fs.read_file(s3_path)
        assert result == test_data
        assert etag == (await fs.info(s3_path)).etag
        assert etag is not None and "-" in etag
        # sub-threshold (non-multipart) uploads must leave the source
        # open on the asyncio path too
        small = io.BytesIO(b"small payload")
        await fs.write_file_streaming(f"{s3_path}.small", small)
        assert not small.closed


class _ThreadRecordingBytesIO(io.BytesIO):
    """BytesIO that records the thread and requested size of each ``read``."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.read_threads: list[int] = []
        self.read_sizes: list[int | None] = []

    def read(self, size: int | None = -1) -> bytes:
        self.read_threads.append(threading.get_ident())
        self.read_sizes.append(size)
        return super().read(size)


@pytest.mark.parametrize(
    "size",
    [
        pytest.param(1024, id="single-put"),
        pytest.param(10 * 1024 * 1024, id="multipart"),
    ],
)
async def test_write_file_streaming_s3_reads_source_off_event_loop(
    mock_s3: None, size: int
) -> None:
    """S3 streaming uploads must never read the source on the event loop.

    The asyncio path assembles PUT bodies and multipart parts from whole-part
    reads of the source; a plain sync handle read on the loop would block it
    for every part. Both the single-PUT and multipart paths
    must hop to a worker thread for the read. The asyncio variant is the one
    that guards this; under trio the whole upload already runs in a worker
    thread.
    """
    test_data = b"\xcd" * size
    s3_path = f"{S3_BUCKET}/streaming_test/off_loop_{size}.bin"
    loop_thread = threading.get_ident()

    source = _ThreadRecordingBytesIO(test_data)
    async with AsyncFilesystem() as fs:
        await fs.write_file_streaming(s3_path, source)
        assert await fs.read_file(s3_path) == test_data

    assert source.read_threads, "source was never read"
    assert loop_thread not in source.read_threads


class _BlockingReadBytesIO(io.BytesIO):
    """BytesIO whose ``read`` signals ``read_started`` then waits on ``unblock``."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.read_started = threading.Event()
        self.unblock = threading.Event()
        self.read_finished = False

    def read(self, size: int | None = -1) -> bytes:
        self.read_started.set()
        self.unblock.wait()
        data = super().read(size)
        self.read_finished = True
        return data


class _PutObjectClient:
    """Fake async S3 client for sub-threshold uploads.

    ``put_object`` checkpoints like a real client awaiting the network, so a
    pending cancellation lands there rather than being lost.
    """

    async def put_object(self, **kwargs: Any) -> dict[str, Any]:
        await anyio.lowlevel.checkpoint()
        return {"ETag": '"etag-1"'}


@skip_if_trio
async def test_write_file_streaming_s3_cancel_waits_for_in_progress_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled S3 upload must not return while a source read is in flight.

    ``EvalRecorder.flush()`` reopens its temp-file zip right after the upload
    (even on cancellation), so a worker-thread read left running would race
    that reopen and corrupt the log. The read hop must therefore not abandon
    its thread on cancellation.
    """

    async def s3_client_async(self: AsyncFilesystem) -> Any:
        return _PutObjectClient()

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)

    source = _BlockingReadBytesIO(b"contents")
    read_finished_on_return: bool | None = None
    upload_exited = anyio.Event()

    async with AsyncFilesystem() as fs:
        scope = anyio.CancelScope()

        async def upload() -> None:
            nonlocal read_finished_on_return
            try:
                with scope:
                    await fs.write_file_streaming("s3://bucket/path/log.eval", source)
            finally:
                read_finished_on_return = source.read_finished
                upload_exited.set()

        async with anyio.create_task_group() as tg:
            tg.start_soon(upload)
            await anyio.to_thread.run_sync(source.read_started.wait)
            # The read is blocked in its worker thread. Cancel the upload and
            # give the cancellation time to land while the read is still
            # blocked: a hop that abandons its thread unwinds here at once
            # (and the assertion below catches it); the correct one cannot
            # unwind until the read completes, so the wait times out and the
            # read is then released.
            scope.cancel()
            with anyio.move_on_after(1):
                await upload_exited.wait()
            source.unblock.set()

    assert scope.cancelled_caught
    assert read_finished_on_return is True


def test_write_file_streaming_s3_small_upload_leaves_source_open(
    mock_s3: None,
) -> None:
    """A sub-multipart-threshold sync upload must not close the source.

    s3transfer's non-multipart PUT closes the fileobj it is handed, and the
    EvalRecorder reuses its temp file after every flush (trio evals take this
    sync boto3 path), so the upload must shield the source from closing.
    """
    test_data = b"small eval log " * 1024  # well below the 8MB multipart threshold
    bucket, key = s3_bucket_and_key(f"{S3_BUCKET}/streaming_test/small.eval")

    source = io.BytesIO(test_data)
    s3 = AsyncFilesystem().s3_client()
    s3_write_file_streaming(s3, bucket, key, source)

    assert not source.closed
    source.seek(0)
    assert source.read() == test_data
    assert s3.get_object(Bucket=bucket, Key=key)["Body"].read() == test_data


async def test_write_file_streaming_s3_sync_backend_source_reusable(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync (trio) write path leaves a sub-8MB source open for re-flush."""
    monkeypatch.setattr(
        "inspect_ai._util.asyncfiles.current_async_backend", lambda: "trio"
    )

    test_data = b"small eval log " * 1024
    s3_path = f"{S3_BUCKET}/streaming_test/small_sync.eval"

    source = io.BytesIO(test_data)
    async with AsyncFilesystem() as fs:
        await fs.write_file_streaming(s3_path, source)
        assert not source.closed
        # a recorder flushes the same stream repeatedly; a second write works
        source.seek(0)
        await fs.write_file_streaming(s3_path, source)
        assert not source.closed
        assert await fs.read_file(s3_path) == test_data


class _RetryingUploadClient:
    def __init__(self, fail_times: int = 1) -> None:
        self.fail_times = fail_times
        self.calls = 0
        self.uploaded: list[bytes] = []

    def upload_fileobj_sync(
        self, Fileobj: Any, Bucket: str, Key: str, **kwargs: Any
    ) -> None:
        self.record(Fileobj.read())

    async def put_object(self, Body: bytes, **kwargs: Any) -> dict[str, Any]:
        self.record(bytes(Body))
        return {"ETag": '"etag-1"'}

    def record(self, data: bytes) -> None:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ClientError(
                cast(
                    Any,
                    {
                        "Error": {"Code": "RequestTimeTooSkewed", "Message": "skewed"},
                        "ResponseMetadata": {"RequestId": "request-1"},
                    },
                ),
                "PutObject",
            )
        self.uploaded.append(data)

    async def upload_fileobj(
        self, Fileobj: Any, Bucket: str, Key: str, **kwargs: Any
    ) -> None:
        self.upload_fileobj_sync(Fileobj, Bucket, Key, **kwargs)


class _FailingUploadClient:
    def __init__(self, code: str) -> None:
        self.code = code
        self.calls = 0

    def upload_fileobj_sync(
        self, Fileobj: Any, Bucket: str, Key: str, **kwargs: Any
    ) -> None:
        Fileobj.read()
        self.fail()

    async def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.fail()
        return {}

    def fail(self) -> None:
        self.calls += 1
        raise ClientError(
            cast(
                Any,
                {
                    "Error": {"Code": self.code, "Message": self.code},
                    "ResponseMetadata": {"RequestId": "request-1"},
                },
            ),
            "PutObject",
        )

    async def upload_fileobj(
        self, Fileobj: Any, Bucket: str, Key: str, **kwargs: Any
    ) -> None:
        self.upload_fileobj_sync(Fileobj, Bucket, Key, **kwargs)


class _SyncUploadClient:
    def __init__(self, client: Any) -> None:
        self._client = client

    def upload_fileobj(
        self, Fileobj: Any, Bucket: str, Key: str, **kwargs: Any
    ) -> None:
        self._client.upload_fileobj_sync(Fileobj, Bucket, Key, **kwargs)


class _NonSeekableBytesIO(io.BytesIO):
    def seekable(self) -> bool:
        return False


async def test_write_file_streaming_s3_retries_stale_signature_from_start(
    monkeypatch,
):
    client = _RetryingUploadClient()

    async def s3_client_async(self):
        return client

    def s3_client(self):
        return _SyncUploadClient(client)

    async def no_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)
    monkeypatch.setattr(AsyncFilesystem, "s3_client", s3_client)
    monkeypatch.setattr("inspect_ai._util.asyncfiles.anyio.sleep", no_sleep)

    content = b"full eval log contents"
    async with AsyncFilesystem() as fs:
        await fs.write_file_streaming("s3://bucket/path/log.eval", io.BytesIO(content))

    assert client.calls == 2
    assert client.uploaded == [content]


async def test_write_file_streaming_s3_retries_stale_signature_full_budget(
    monkeypatch,
):
    """All stop_after_attempt(5) attempts are available.

    Note: this guards the attempt budget only. With anyio.sleep no-op'd the
    retries run in milliseconds, so it would not catch reintroduction of a
    wall-clock stop (stop_after_delay) — that only bites when an attempt
    itself consumes real time.
    """
    client = _RetryingUploadClient(fail_times=4)

    async def s3_client_async(self):
        return client

    def s3_client(self):
        return _SyncUploadClient(client)

    async def no_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)
    monkeypatch.setattr(AsyncFilesystem, "s3_client", s3_client)
    monkeypatch.setattr("inspect_ai._util.asyncfiles.anyio.sleep", no_sleep)

    content = b"full eval log contents"
    async with AsyncFilesystem() as fs:
        await fs.write_file_streaming("s3://bucket/path/log.eval", io.BytesIO(content))

    assert client.calls == 5
    assert client.uploaded == [content]


async def test_write_file_streaming_s3_does_not_retry_non_seekable_source(
    monkeypatch,
):
    client = _FailingUploadClient("RequestTimeTooSkewed")

    async def s3_client_async(self):
        return client

    def s3_client(self):
        return _SyncUploadClient(client)

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)
    monkeypatch.setattr(AsyncFilesystem, "s3_client", s3_client)

    async with AsyncFilesystem() as fs:
        with pytest.raises(ClientError) as exc_info:
            await fs.write_file_streaming(
                "s3://bucket/path/log.eval", _NonSeekableBytesIO(b"contents")
            )

    assert exc_info.value.response["Error"]["Code"] == "RequestTimeTooSkewed"
    assert client.calls == 1


async def test_write_file_streaming_s3_does_not_retry_non_retryable_error(
    monkeypatch,
):
    client = _FailingUploadClient("AccessDenied")

    async def s3_client_async(self):
        return client

    def s3_client(self):
        return _SyncUploadClient(client)

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)
    monkeypatch.setattr(AsyncFilesystem, "s3_client", s3_client)

    async with AsyncFilesystem() as fs:
        with pytest.raises(ClientError) as exc_info:
            await fs.write_file_streaming(
                "s3://bucket/path/log.eval", io.BytesIO(b"contents")
            )

    assert exc_info.value.response["Error"]["Code"] == "AccessDenied"
    assert client.calls == 1


class _MultipartClient:
    """Fake aiobotocore S3 client recording a multipart upload."""

    def __init__(self, fail_part: int | None = None) -> None:
        self.created: dict[str, Any] | None = None
        self.fail_part = fail_part
        self.parts: list[tuple[int, bytes]] = []
        self.completed: list[dict[str, Any]] | None = None
        self.aborted: list[str] = []
        self.block_part: int | None = None
        self.blocked = anyio.Event()

    async def put_object(self, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("put_object must not be used above the threshold")

    async def create_multipart_upload(self, **kwargs: Any) -> dict[str, Any]:
        self.created = kwargs
        return {"UploadId": "upload-1"}

    async def upload_part(
        self, PartNumber: int, Body: bytes, UploadId: str, **kwargs: Any
    ) -> dict[str, Any]:
        assert UploadId == "upload-1"
        if PartNumber == self.block_part:
            self.blocked.set()
            await anyio.sleep_forever()
        if PartNumber == self.fail_part:
            raise ClientError(
                cast(Any, {"Error": {"Code": "InternalError", "Message": "boom"}}),
                "UploadPart",
            )
        self.parts.append((PartNumber, Body))
        return {"ETag": f'"etag-{PartNumber}"'}

    async def complete_multipart_upload(
        self, MultipartUpload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        self.completed = MultipartUpload["Parts"]
        return {"ETag": '"final-etag-3"'}

    async def abort_multipart_upload(self, UploadId: str, **kwargs: Any) -> None:
        self.aborted.append(UploadId)


_SMALL_PARTS = functools.partial(
    TransferConfig, multipart_threshold=4, multipart_chunksize=4, max_concurrency=2
)


async def test_s3_upload_async_multipart_exact_multiple_of_chunksize() -> None:
    client = _MultipartClient()
    source = io.BytesIO(b"aaaabbbbcccc")

    etag = await _s3_upload_fileobj_async(
        client, source, "bucket", "key", _SMALL_PARTS()
    )

    assert etag == "final-etag-3"
    assert sorted(client.parts) == [(1, b"aaaa"), (2, b"bbbb"), (3, b"cccc")]
    assert client.completed == [
        {"ETag": '"etag-1"', "PartNumber": 1},
        {"ETag": '"etag-2"', "PartNumber": 2},
        {"ETag": '"etag-3"', "PartNumber": 3},
    ]
    assert client.aborted == []
    assert not source.closed
    assert client.created is not None and "ChecksumAlgorithm" not in client.created


async def test_s3_upload_async_reads_each_part_in_one_request() -> None:
    """Each part is read off the loop with one request for the whole part.

    Reading a part as ``io_chunksize`` slices, each hopping to a worker
    thread, costs 32 round trips per default 8 MB part; the loop over short
    reads belongs inside the single thread hop.
    """
    client = _MultipartClient()
    source = _ThreadRecordingBytesIO(b"a" * 1024 + b"b" * 1024 + b"c" * 512)
    loop_thread = threading.get_ident()

    await _s3_upload_fileobj_async(
        client,
        source,
        "bucket",
        "key",
        TransferConfig(
            multipart_threshold=1024,
            multipart_chunksize=1024,
            max_concurrency=1,
            io_chunksize=256,
        ),
    )

    assert sorted(client.parts) == [
        (1, b"a" * 1024),
        (2, b"b" * 1024),
        (3, b"c" * 512),
    ]
    # one whole-part request per part, then the short read that finds EOF
    assert source.read_sizes == [1024, 1024, 1024, 512]
    assert loop_thread not in source.read_threads


async def test_s3_upload_async_multipart_aborts_on_part_failure() -> None:
    client = _MultipartClient(fail_part=2)

    with pytest.raises(ClientError) as exc_info:
        await _s3_upload_fileobj_async(
            client, io.BytesIO(b"aaaabbbbcc"), "bucket", "key", _SMALL_PARTS()
        )

    assert exc_info.value.response["Error"]["Code"] == "InternalError"
    assert client.completed is None
    assert client.aborted == ["upload-1"]


async def test_s3_upload_async_multipart_aborts_on_cancel() -> None:
    client = _MultipartClient()
    client.block_part = 2

    async def upload() -> None:
        await _s3_upload_fileobj_async(
            client, io.BytesIO(b"aaaabbbbcccc"), "bucket", "key", _SMALL_PARTS()
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(upload)
        await client.blocked.wait()
        tg.cancel_scope.cancel()

    assert client.completed is None
    assert client.aborted == ["upload-1"]


# =============================================================================
# Tests for compose_file(): server-side prefix copy plus an uploaded tail
# =============================================================================

_MIB = 1024 * 1024


def _assert_contiguous_equal_ranges(ranges: list[tuple[int, int]], length: int) -> None:
    assert ranges[0][0] == 0 and ranges[-1][1] == length
    assert all(a[1] == b[0] for a, b in zip(ranges, ranges[1:]))
    sizes = [end - start for start, end in ranges]
    # equal slices: no small remainder that would break the 5 MiB part minimum
    assert max(sizes) - min(sizes) <= 1
    assert min(sizes) >= 5 * _MIB


def test_s3_copy_ranges_split_into_parallel_parts() -> None:
    part = asyncfiles._S3_COPY_PART_SIZE
    assert _s3_copy_ranges(S3_COMPOSE_MIN_PREFIX + 1) == [
        (0, S3_COMPOSE_MIN_PREFIX + 1)
    ]
    assert _s3_copy_ranges(part) == [(0, part)]
    assert _s3_copy_ranges(3 * part) == [
        (0, part),
        (part, 2 * part),
        (2 * part, 3 * part),
    ]
    for length in [part + 1, 3 * part - 1, 7 * part + 12345]:
        ranges = _s3_copy_ranges(length)
        assert len(ranges) == -(-length // part)
        assert max(end - start for start, end in ranges) <= part
        _assert_contiguous_equal_ranges(ranges, length)


def test_s3_copy_ranges_stay_within_the_part_count_limit() -> None:
    max_parts = asyncfiles._S3_MAX_COPY_PARTS
    length = max_parts * asyncfiles._S3_COPY_PART_SIZE + 1
    ranges = _s3_copy_ranges(length)
    assert len(ranges) == max_parts
    _assert_contiguous_equal_ranges(ranges, length)


async def test_can_compose_only_s3_under_asyncio() -> None:
    async with AsyncFilesystem() as fs:
        assert fs.can_compose("s3://bucket/key.eval") == (
            current_async_backend() == "asyncio"
        )
        assert not fs.can_compose("/tmp/key.eval")
        assert not fs.can_compose("gs://bucket/key.eval")


@skip_if_trio
@pytest.mark.parametrize("own_key", [False, True])
async def test_compose_file_s3_copies_prefix_and_uploads_tail(
    mock_s3: None, own_key: bool
) -> None:
    source_bytes = os.urandom(12 * _MIB)
    prefix_length = 10 * _MIB
    tail_bytes = os.urandom(_MIB)
    source_path = f"{S3_BUCKET}/compose/source-{own_key}.eval"
    dest_path = source_path if own_key else f"{S3_BUCKET}/compose/dest.eval"

    # the tail is read from its current position, not from 0
    tail = io.BytesIO(b"skipped" + tail_bytes)
    tail.seek(len(b"skipped"))
    async with AsyncFilesystem() as fs:
        source_etag = await fs.write_file(source_path, source_bytes)
        assert source_etag is not None
        etag = await fs.compose_file(
            dest_path, ComposeSource(source_path, source_etag, prefix_length), tail
        )
        assert (
            await fs.read_file(dest_path) == source_bytes[:prefix_length] + tail_bytes
        )
        assert etag == (await fs.info(dest_path)).etag
        if not own_key:
            assert await fs.read_file(source_path) == source_bytes
        client = await fs.s3_client_async()
        uploads = await client.list_multipart_uploads(Bucket="test-bucket")
        assert not uploads.get("Uploads")
    assert not tail.closed


@skip_if_trio
async def test_compose_file_s3_copies_prefix_in_several_parts(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(asyncfiles, "_S3_COPY_PART_SIZE", 6 * _MIB)
    source_bytes = os.urandom(24 * _MIB)
    prefix_length = 20 * _MIB + 3
    tail_bytes = os.urandom(_MIB)
    source_path = f"{S3_BUCKET}/compose/several-source.eval"
    dest_path = f"{S3_BUCKET}/compose/several-dest.eval"

    async with AsyncFilesystem() as fs:
        source_etag = await fs.write_file(source_path, source_bytes)
        assert source_etag is not None
        etag = await fs.compose_file(
            dest_path,
            ComposeSource(source_path, source_etag, prefix_length),
            io.BytesIO(tail_bytes),
        )
        assert (
            await fs.read_file(dest_path) == source_bytes[:prefix_length] + tail_bytes
        )
        # four copied parts and one uploaded tail part
        assert etag.endswith("-5")
        assert etag == (await fs.info(dest_path)).etag


class _ComposeClient(_MultipartClient):
    """Fake aiobotocore S3 client recording a compose."""

    def __init__(
        self,
        *,
        etag: str = "source-etag",
        size: int = 2 * S3_COMPOSE_MIN_PREFIX,
        head_error: str | None = None,
        copy_error: str | None = None,
        fail_part: int | None = None,
    ) -> None:
        super().__init__(fail_part=fail_part)
        self.etag = etag
        self.size = size
        self.head_error = head_error
        self.copy_error = copy_error
        self.copies: list[dict[str, Any]] = []
        self.complete_error: str | None = None
        self.completed_parts: list[list[tuple[int, bytes]]] = []

    async def head_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.head_error is not None:
            raise ClientError(
                cast(Any, {"Error": {"Code": self.head_error, "Message": "head"}}),
                "HeadObject",
            )
        return {"ETag": f'"{self.etag}"', "ContentLength": self.size}

    async def upload_part_copy(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["UploadId"] == "upload-1"
        if self.copy_error is not None:
            raise ClientError(
                cast(Any, {"Error": {"Code": self.copy_error, "Message": "copy"}}),
                "UploadPartCopy",
            )
        self.copies.append(kwargs)
        return {"CopyPartResult": {"ETag": f'"copy-{kwargs["PartNumber"]}"'}}

    async def complete_multipart_upload(
        self, MultipartUpload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        self.completed_parts.append(sorted(self.parts))
        self.parts = []
        if self.complete_error is not None:
            code, self.complete_error = self.complete_error, None
            raise ClientError(
                cast(Any, {"Error": {"Code": code, "Message": "complete"}}),
                "CompleteMultipartUpload",
            )
        return await super().complete_multipart_upload(MultipartUpload, **kwargs)


_COMPOSE_PREFIX = ComposeSource(
    "s3://bucket/prior.eval", "source-etag", S3_COMPOSE_MIN_PREFIX
)


async def test_s3_compose_async_copies_prefix_then_numbers_tail_parts() -> None:
    client = _ComposeClient()

    etag = await _s3_compose_async(
        client,
        "bucket",
        "dest.eval",
        _COMPOSE_PREFIX,
        io.BytesIO(b"aaaabb"),
        _SMALL_PARTS(),
    )

    assert etag == "final-etag-3"
    assert [
        (c["PartNumber"], c["CopySource"], c["CopySourceRange"], c["CopySourceIfMatch"])
        for c in client.copies
    ] == [
        (
            1,
            {"Bucket": "bucket", "Key": "prior.eval"},
            f"bytes=0-{S3_COMPOSE_MIN_PREFIX - 1}",
            '"source-etag"',
        )
    ]
    assert client.completed_parts == [[(2, b"aaaa"), (3, b"bb")]]
    assert client.completed == [
        {"ETag": '"copy-1"', "PartNumber": 1},
        {"ETag": '"etag-2"', "PartNumber": 2},
        {"ETag": '"etag-3"', "PartNumber": 3},
    ]
    assert client.aborted == []


async def test_s3_compose_async_copies_every_part_conditionally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(asyncfiles, "_S3_COPY_PART_SIZE", S3_COMPOSE_MIN_PREFIX // 2)
    client = _ComposeClient()
    half = S3_COMPOSE_MIN_PREFIX // 2

    await _s3_compose_async(
        client,
        "bucket",
        "dest.eval",
        _COMPOSE_PREFIX,
        io.BytesIO(b"aaaabb"),
        _SMALL_PARTS(),
    )

    assert sorted(
        (c["PartNumber"], c["CopySourceRange"], c["CopySourceIfMatch"])
        for c in client.copies
    ) == [
        (1, f"bytes=0-{half - 1}", '"source-etag"'),
        (2, f"bytes={half}-{S3_COMPOSE_MIN_PREFIX - 1}", '"source-etag"'),
    ]
    assert client.completed_parts == [[(3, b"aaaa"), (4, b"bb")]]
    assert client.completed == [
        {"ETag": '"copy-1"', "PartNumber": 1},
        {"ETag": '"copy-2"', "PartNumber": 2},
        {"ETag": '"etag-3"', "PartNumber": 3},
        {"ETag": '"etag-4"', "PartNumber": 4},
    ]


class _ConcurrencyComposeClient(_ComposeClient):
    """Fake client recording peak concurrent copies and part uploads.

    Part uploads wait until ten are in flight. With ``hold_copies``, copies never finish: ``copy_full`` is set once
    ``_S3_MAX_COPY_CONCURRENCY`` are in flight, and with ``fail_copy`` that
    last one raises instead.
    """

    def __init__(self, *, hold_copies: bool = False, fail_copy: bool = False):
        super().__init__()
        self.hold_copies = hold_copies
        self.fail_copy = fail_copy
        self.copy_full = anyio.Event()
        self.uploads_full = anyio.Event()
        self.copying = 0
        self.uploading = 0
        self.peak_copies = 0
        self.peak_uploads = 0

    async def upload_part_copy(self, **kwargs: Any) -> dict[str, Any]:
        self.copying += 1
        self.peak_copies = max(self.peak_copies, self.copying)
        try:
            if self.copying == asyncfiles._S3_MAX_COPY_CONCURRENCY:
                self.copy_full.set()
                if self.fail_copy:
                    raise ClientError(
                        cast(Any, {"Error": {"Code": "InternalError"}}),
                        "UploadPartCopy",
                    )
            if self.hold_copies:
                await anyio.sleep_forever()
            for _ in range(5):
                await anyio.sleep(0)
            return await super().upload_part_copy(**kwargs)
        finally:
            self.copying -= 1

    async def upload_part(
        self, PartNumber: int, Body: bytes, UploadId: str, **kwargs: Any
    ) -> dict[str, Any]:
        self.uploading += 1
        self.peak_uploads = max(self.peak_uploads, self.uploading)
        try:
            # parts are read off the loop one at a time; hold them until ten
            # are in flight (a lower bound times out)
            if self.uploading == 10:
                self.uploads_full.set()
            with anyio.fail_after(10):
                await self.uploads_full.wait()
            return await super().upload_part(PartNumber, Body, UploadId, **kwargs)
        finally:
            self.uploading -= 1


# more copy parts than the copy limit runs at once
_MANY_COPY_PARTS = S3_COMPOSE_MIN_PREFIX // 40


async def test_s3_compose_async_bounds_copies_apart_from_uploads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(asyncfiles, "_S3_COPY_PART_SIZE", _MANY_COPY_PARTS)
    client = _ConcurrencyComposeClient()

    await _s3_compose_async(
        client,
        "bucket",
        "dest.eval",
        _COMPOSE_PREFIX,
        io.BytesIO(b"x" * 4 * 30),
        TransferConfig(multipart_chunksize=4, max_concurrency=10),
    )

    assert len(client.copies) > asyncfiles._S3_MAX_COPY_CONCURRENCY
    assert client.peak_copies == asyncfiles._S3_MAX_COPY_CONCURRENCY == 32
    assert client.peak_uploads == 10
    assert client.aborted == []


@pytest.mark.parametrize("stop", ["fail", "cancel"])
async def test_s3_compose_async_aborts_with_every_copy_in_flight(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    monkeypatch.setattr(asyncfiles, "_S3_COPY_PART_SIZE", _MANY_COPY_PARTS)
    client = _ConcurrencyComposeClient(hold_copies=True, fail_copy=stop == "fail")

    async def compose() -> None:
        await _s3_compose_async(
            client,
            "bucket",
            "dest.eval",
            _COMPOSE_PREFIX,
            io.BytesIO(b"t"),
            _SMALL_PARTS(),
        )

    # a lower copy limit never fills: time out rather than hang
    if stop == "fail":
        with anyio.fail_after(10), pytest.raises(ClientError) as exc_info:
            await compose()
        assert exc_info.value.response["Error"]["Code"] == "InternalError"
    else:
        async with anyio.create_task_group() as tg:
            tg.start_soon(compose)
            with anyio.fail_after(10):
                await client.copy_full.wait()
            tg.cancel_scope.cancel()

    assert client.copy_full.is_set()
    assert client.copying == 0
    assert client.aborted == ["upload-1"]
    assert client.completed is None


@skip_if_trio
async def test_s3_client_pool_fits_the_copy_limit() -> None:
    client = await AsyncFilesystem._create_s3_client_async(region_name="us-east-1")
    try:
        assert (
            client.meta.config.max_pool_connections
            >= asyncfiles._S3_MAX_COPY_CONCURRENCY
        )
    finally:
        await client.__aexit__(None, None, None)


def _set_aws_env(monkeypatch: pytest.MonkeyPatch, endpoint_url: str) -> None:
    for key in list(os.environ):
        if key.startswith("FSSPEC_S3"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AWS_ENDPOINT_URL", endpoint_url)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "aws-env-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-env-secret")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    # the sync client uses boto3's default session, which caches the
    # credentials it first resolved; start each test from a fresh one
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)


def test_s3_sync_clients_use_fsspec_endpoint_over_aws_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.setitem(
        fsspec.config.conf, "s3", {"endpoint_url": "http://fsspec.example:2222"}
    )
    fs = AsyncFilesystem()
    assert fs.s3_client().meta.endpoint_url == "http://fsspec.example:2222"
    assert fs._s3_final_client().meta.endpoint_url == "http://fsspec.example:2222"
    # explicit s3_options win over the fsspec configuration
    explicit = AsyncFilesystem(s3_options={"endpoint_url": "http://explicit.example"})
    assert explicit.s3_client().meta.endpoint_url == "http://explicit.example"
    # a configured region applies, but an explicit region_name wins over it
    configured = {"config_kwargs": {"region_name": "eu-west-1"}}
    assert AsyncFilesystem(s3_options=configured).s3_client().meta.region_name == (
        "eu-west-1"
    )
    assert (
        AsyncFilesystem(region_name="us-west-2", s3_options=configured)
        .s3_client()
        .meta.region_name
        == "us-west-2"
    )


@skip_if_trio
async def test_s3_async_clients_use_fsspec_endpoint_over_aws_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.setitem(
        fsspec.config.conf, "s3", {"endpoint_url": "http://fsspec.example:2222"}
    )
    fs = AsyncFilesystem()
    try:
        client = await fs.s3_client_async()
        assert client.meta.endpoint_url == "http://fsspec.example:2222"
        final = await fs._s3_final_client_async()
        assert final.meta.endpoint_url == "http://fsspec.example:2222"
    finally:
        await fs.close()


def test_s3_client_uses_fsspec_env_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    # fsspec reads FSSPEC_S3_* once at import, so set it before the
    # subprocess starts, as a user's shell would
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("FSSPEC_S3", "AWS_"))
    }
    env.update(
        FSSPEC_S3_ENDPOINT_URL="http://fsspec-env.example:2222",
        AWS_ENDPOINT_URL="http://aws-env.example:1111",
        AWS_ACCESS_KEY_ID="aws-env-key",
        AWS_SECRET_ACCESS_KEY="aws-env-secret",
        AWS_DEFAULT_REGION="us-east-1",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from inspect_ai._util.asyncfiles import AsyncFilesystem;"
            "print(AsyncFilesystem().s3_client().meta.endpoint_url)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "http://fsspec-env.example:2222"


def test_s3_client_fsspec_config_wins_over_late_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # an FSSPEC_S3_* variable set after fsspec was imported is ignored by
    # s3fs, so the native client must ignore it too and use the config
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.setitem(
        fsspec.config.conf, "s3", {"endpoint_url": "http://fsspec.example:2222"}
    )
    monkeypatch.setenv("FSSPEC_S3_ENDPOINT_URL", "http://late-env.example:3333")
    fs = AsyncFilesystem()
    assert fs.s3_client().meta.endpoint_url == "http://fsspec.example:2222"


def test_s3_client_uses_fsspec_config_kwargs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.setitem(
        fsspec.config.conf,
        "s3",
        {
            "endpoint_url": "http://m:9000",
            "config_kwargs": {
                "s3": {"addressing_style": "path"},
                "region_name": "eu-west-1",
            },
        },
    )
    client = AsyncFilesystem().s3_client()
    assert client.meta.endpoint_url == "http://m:9000"
    assert client.meta.region_name == "eu-west-1"
    assert client.meta.config.s3 == {"addressing_style": "path"}


def test_s3_client_without_fsspec_config_keeps_express_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # no fsspec configuration must not force signature_version=s3v4 onto
    # the native client: S3 Express buckets need the CreateSession flow
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.delenv("AWS_ENDPOINT_URL")
    monkeypatch.setitem(fsspec.config.conf, "s3", {})
    client = AsyncFilesystem().s3_client()
    seen: list[str] = []

    def stop(request: Any, **kwargs: Any) -> None:
        seen.append(request.url)
        raise RuntimeError("stop before send")

    client.meta.events.register("before-send.s3.*", stop)
    with pytest.raises(RuntimeError, match="stop before send"):
        client.get_object(Bucket="foo--use1-az4--x-s3", Key="k.eval")
    assert seen and seen[0].endswith("/?session")


def test_s3_sync_client_keeps_boto3_default_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.setitem(fsspec.config.conf, "s3", {})
    boto3.setup_default_session(
        aws_access_key_id="appkey",
        aws_secret_access_key="appsecret",
        region_name="eu-west-1",
    )
    client = AsyncFilesystem().s3_client()
    assert client.meta.region_name == "eu-west-1"
    assert client._request_signer._credentials.access_key == "appkey"


def test_s3_client_without_fsspec_config_uses_aws_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.setitem(fsspec.config.conf, "s3", {})
    fs = AsyncFilesystem()
    client = fs.s3_client()
    assert client.meta.endpoint_url == "http://aws-env.example:1111"
    assert client._request_signer._credentials.access_key == "aws-env-key"


def _write_aws_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "aws-config"
    credentials = tmp_path / "aws-credentials"
    config.write_text("[profile inspect-test]\nregion = eu-west-1\n")
    credentials.write_text(
        "[inspect-test]\n"
        "aws_access_key_id = profile-key\n"
        "aws_secret_access_key = profile-secret\n"
    )
    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_DEFAULT_REGION",
        "AWS_REGION",
        "AWS_ENDPOINT_URL",
        "AWS_PROFILE",
    ):
        monkeypatch.delenv(key, raising=False)
    for key in list(os.environ):
        if key.startswith("FSSPEC_S3"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.setitem(fsspec.config.conf, "s3", {"profile": "inspect-test"})


def test_s3_sync_client_uses_fsspec_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_aws_profile(tmp_path, monkeypatch)
    client = AsyncFilesystem().s3_client()
    assert client.meta.region_name == "eu-west-1"
    assert client._request_signer._credentials.access_key == "profile-key"


@skip_if_trio
async def test_s3_async_client_uses_fsspec_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_aws_profile(tmp_path, monkeypatch)
    fs = AsyncFilesystem()
    try:
        client = await fs.s3_client_async()
        assert client.meta.region_name == "eu-west-1"
        assert client._request_signer._credentials.access_key == "profile-key"
    finally:
        await fs.close()


def test_s3_anonymous_wins_over_fsspec_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_aws_env(monkeypatch, "http://aws-env.example:1111")
    monkeypatch.setitem(
        fsspec.config.conf,
        "s3",
        {"anon": True, "key": "fsspec-key", "secret": "fsspec-secret"},
    )
    from botocore import UNSIGNED

    client = AsyncFilesystem().s3_client()
    assert client.meta.config.signature_version is UNSIGNED
    assert client._request_signer._credentials is None


async def test_s3_requester_pays_sent_on_native_requests(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in list(os.environ):
        if key.startswith("FSSPEC_S3"):
            monkeypatch.delenv(key)
    monkeypatch.setitem(fsspec.config.conf, "s3", {"requester_pays": True})
    url = f"{S3_BUCKET}/requester-pays/object.txt"
    seen: list[tuple[str, Any]] = []

    def record(request: Any, **kwargs: Any) -> None:
        seen.append((request.method, request.headers.get("x-amz-request-payer")))

    async with AsyncFilesystem() as fs:
        clients = [fs.s3_client()]
        if current_async_backend() == "asyncio":
            clients.append(await fs.s3_client_async())
        for client in clients:
            client.meta.events.register("before-send.s3.*", record)
        await fs.write_file(url, b"payload")
        assert await fs.read_file(url) == b"payload"
        assert await fs.exists(url)
        listed = [name async for name in fs.iter_files(S3_BUCKET, recursive=True)]
        assert url in listed
        await fs.delete_file(url)

    # every native request that accepts RequestPayer carries it, on both
    # the sync and async clients; none is sent without it
    assert seen
    assert all(payer in (b"requester", "requester") for _, payer in seen)
    assert {method for method, _ in seen} >= {"PUT", "GET", "HEAD", "DELETE"}


async def test_s3_no_requester_pays_without_fsspec_config(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in list(os.environ):
        if key.startswith("FSSPEC_S3"):
            monkeypatch.delenv(key)
    monkeypatch.setitem(fsspec.config.conf, "s3", {})
    url = f"{S3_BUCKET}/no-requester-pays/object.txt"
    seen: list[Any] = []

    def record(request: Any, **kwargs: Any) -> None:
        seen.append(request.headers.get("x-amz-request-payer"))

    async with AsyncFilesystem() as fs:
        fs.s3_client().meta.events.register("before-send.s3.*", record)
        if current_async_backend() == "asyncio":
            client = await fs.s3_client_async()
            client.meta.events.register("before-send.s3.*", record)
        await fs.write_file(url, b"payload")
        assert await fs.read_file(url) == b"payload"
        await fs.delete_file(url)

    assert seen
    assert all(payer is None for payer in seen)


@pytest.mark.parametrize(
    "head",
    [
        {"etag": "other-etag"},
        {"size": S3_COMPOSE_MIN_PREFIX - 1},
        {"head_error": "404"},
        {"head_error": "NoSuchKey"},
    ],
    ids=["etag", "size", "404", "no-such-key"],
)
async def test_s3_compose_async_changed_source_starts_no_upload(
    head: dict[str, Any],
) -> None:
    client = _ComposeClient(**head)
    with pytest.raises(ComposeSourceChangedError):
        await _s3_compose_async(
            client,
            "bucket",
            "dest.eval",
            _COMPOSE_PREFIX,
            io.BytesIO(b"t"),
            _SMALL_PARTS(),
        )
    assert client.created is None
    assert client.copies == []


async def test_s3_compose_async_precondition_failure_aborts_then_reports_change() -> (
    None
):
    client = _ComposeClient(copy_error="PreconditionFailed")

    with pytest.raises(ComposeSourceChangedError):
        await _s3_compose_async(
            client,
            "bucket",
            "dest.eval",
            _COMPOSE_PREFIX,
            io.BytesIO(b"t"),
            _SMALL_PARTS(),
        )
    assert client.aborted == ["upload-1"]
    assert client.completed is None


async def test_s3_compose_async_tail_failure_aborts() -> None:
    client = _ComposeClient(fail_part=3)

    with pytest.raises(ClientError) as exc_info:
        await _s3_compose_async(
            client,
            "bucket",
            "dest.eval",
            _COMPOSE_PREFIX,
            io.BytesIO(b"aaaabbbbcc"),
            _SMALL_PARTS(),
        )
    assert exc_info.value.response["Error"]["Code"] == "InternalError"
    assert client.aborted == ["upload-1"]
    assert client.completed is None


async def test_s3_compose_async_cancel_during_tail_aborts() -> None:
    client = _ComposeClient()
    client.block_part = 3

    async def compose() -> None:
        await _s3_compose_async(
            client,
            "bucket",
            "dest.eval",
            _COMPOSE_PREFIX,
            io.BytesIO(b"aaaabbbbcc"),
            _SMALL_PARTS(),
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(compose)
        await client.blocked.wait()
        tg.cancel_scope.cancel()

    assert client.aborted == ["upload-1"]
    assert client.completed is None


async def test_compose_file_retries_stale_signature_from_tail_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if current_async_backend() != "asyncio":
        pytest.skip("compose runs under asyncio only")
    client = _ComposeClient()
    client.complete_error = "RequestTimeTooSkewed"

    async def s3_client_async(self: AsyncFilesystem) -> Any:
        return client

    async def no_sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)
    monkeypatch.setattr("inspect_ai._util.asyncfiles.anyio.sleep", no_sleep)

    tail = io.BytesIO(b"prefix-bytes|the tail")
    tail.seek(len(b"prefix-bytes|"))
    async with AsyncFilesystem() as fs:
        etag = await fs.compose_file("s3://bucket/dest.eval", _COMPOSE_PREFIX, tail)

    assert etag == "final-etag-3"
    assert client.aborted == ["upload-1"]
    assert client.completed_parts == [[(2, b"the tail")], [(2, b"the tail")]]


async def test_compose_file_rejects_what_it_cannot_compose() -> None:
    async with AsyncFilesystem() as fs:
        with pytest.raises(ValueError):
            await fs.compose_file("/tmp/dest.eval", _COMPOSE_PREFIX, io.BytesIO())
        with pytest.raises(ValueError):
            await fs.compose_file(
                "s3://bucket/dest.eval",
                _COMPOSE_PREFIX._replace(filename="/tmp/prior.eval"),
                io.BytesIO(),
            )
        with pytest.raises(ValueError):
            await fs.compose_file(
                "s3://bucket/dest.eval",
                _COMPOSE_PREFIX._replace(length=S3_COMPOSE_MIN_PREFIX - 1),
                io.BytesIO(),
            )


class _RangedGetClient:
    def __init__(
        self,
        data: bytes,
        fail_reads: int = 0,
        read_error: Callable[[], Exception] = lambda: ResponseStreamingError(
            error=OSError("reset")
        ),
        head_etag: str | None = None,
    ) -> None:
        self.data = data
        self.etag = '"etag-original"'
        self.head_etag = head_etag or self.etag
        self.fail_reads = fail_reads
        self.read_error = read_error
        self.ranges: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def head_object(self, **kwargs: Any) -> dict[str, Any]:
        return {"ContentLength": len(self.data), "ETag": self.head_etag}

    async def get_object(
        self, Range: str, IfMatch: str, **kwargs: Any
    ) -> dict[str, Any]:
        if IfMatch != self.etag:
            raise ClientError(
                cast(Any, {"Error": {"Code": "PreconditionFailed", "Message": ""}}),
                "GetObject",
            )
        self.ranges.append(Range)
        start, end = (int(v) for v in Range.removeprefix("bytes=").split("-"))

        return {"Body": _RangedBody(self, self.data[start : end + 1])}


class _RangedBody:
    def __init__(self, client: _RangedGetClient, chunk: bytes) -> None:
        self.client = client
        self.chunk = chunk

    async def read(self) -> bytes:
        self.client.in_flight += 1
        self.client.max_in_flight = max(
            self.client.max_in_flight, self.client.in_flight
        )
        await anyio.sleep(0.01)
        self.client.in_flight -= 1

        if self.client.fail_reads > 0:
            self.client.fail_reads -= 1
            raise self.client.read_error()

        return self.chunk

    def close(self) -> None:
        pass


async def test_s3_download_async_concurrent_ranges() -> None:
    data = bytes(range(256)) * 4
    client = _RangedGetClient(data)

    with tempfile.TemporaryDirectory() as temp_dir:
        local = str(Path(temp_dir) / "out.bin")
        await _s3_download_file_async(
            client,
            "bucket",
            "key",
            local,
            TransferConfig(multipart_chunksize=300, max_concurrency=3),
        )
        assert Path(local).read_bytes() == data

    assert client.ranges == [
        "bytes=0-299",
        "bytes=300-599",
        "bytes=600-899",
        "bytes=900-1023",
    ]
    assert client.max_in_flight == 3


async def test_s3_download_async_retries_failed_body_read() -> None:
    data = b"\x01" * 1000
    client = _RangedGetClient(data, fail_reads=2)

    with tempfile.TemporaryDirectory() as temp_dir:
        local = str(Path(temp_dir) / "out.bin")
        await _s3_download_file_async(
            client,
            "bucket",
            "key",
            local,
            TransferConfig(multipart_chunksize=400, max_concurrency=1),
        )
        assert Path(local).read_bytes() == data

    assert len(client.ranges) == 5


async def test_s3_download_async_retries_aiohttp_payload_error() -> None:
    data = b"\x02" * 1000
    client = _RangedGetClient(
        data, fail_reads=1, read_error=lambda: aiohttp.ClientPayloadError("dropped")
    )

    with tempfile.TemporaryDirectory() as temp_dir:
        local = str(Path(temp_dir) / "out.bin")
        await _s3_download_file_async(
            client,
            "bucket",
            "key",
            local,
            TransferConfig(multipart_chunksize=400, max_concurrency=1),
        )
        assert Path(local).read_bytes() == data

    assert len(client.ranges) == 4


async def test_s3_download_async_rejects_object_changed_after_head() -> None:
    client = _RangedGetClient(b"\x01" * 1000, head_etag='"etag-stale"')

    with tempfile.TemporaryDirectory() as temp_dir:
        local = str(Path(temp_dir) / "out.bin")
        with pytest.raises(ClientError) as exc_info:
            await _s3_download_file_async(
                client, "bucket", "key", local, TransferConfig(multipart_chunksize=400)
            )

    assert exc_info.value.response["Error"]["Code"] == "PreconditionFailed"


async def test_s3_download_async_empty_object() -> None:
    client = _RangedGetClient(b"")

    with tempfile.TemporaryDirectory() as temp_dir:
        local = str(Path(temp_dir) / "out.bin")
        await _s3_download_file_async(
            client, "bucket", "key", local, TransferConfig(multipart_chunksize=300)
        )
        assert Path(local).read_bytes() == b""

    assert client.ranges == []


# =============================================================================
# Tests for get_file()
# =============================================================================


async def test_get_file_local() -> None:
    """get_file copies a local source to a local destination."""
    test_data = b"local get_file payload"

    with tempfile.TemporaryDirectory() as temp_dir:
        src = Path(temp_dir) / "src.bin"
        dst = Path(temp_dir) / "dst.bin"
        src.write_bytes(test_data)

        async with AsyncFilesystem() as fs:
            await fs.get_file(str(src), str(dst))

        assert dst.read_bytes() == test_data


def _link_to_outside(tmp_path: Path, link: Path) -> Path:
    target = tmp_path / "outside"
    target.write_bytes(b"outside")
    try:
        link.symlink_to(target)
    except OSError as ex:
        pytest.skip(f"cannot create symbolic links here: {ex}")
    return target


@pytest.mark.parametrize("source", ["local", "memory"])
async def test_get_file_replaces_link_at_destination(
    tmp_path: Path, source: str
) -> None:
    """A link at the destination is replaced, not written through."""
    if source == "local":
        src = str(tmp_path / "src.bin")
        Path(src).write_bytes(b"payload")
    else:
        from inspect_ai._util.file import file

        src = "memory://get_file_link/src.bin"
        with file(src, "wb") as f:
            f.write(b"payload")
    dst = tmp_path / "dst.bin"
    target = _link_to_outside(tmp_path, dst)

    async with AsyncFilesystem() as fs:
        await fs.get_file(src, str(dst))

    assert target.read_bytes() == b"outside"
    assert not dst.is_symlink()
    assert dst.read_bytes() == b"payload"
    assert not [p for p in tmp_path.iterdir() if is_temp_name(p.name)]


async def test_get_file_failure_leaves_destination(tmp_path: Path) -> None:
    dst = tmp_path / "dst.bin"
    dst.write_bytes(b"existing")

    async with AsyncFilesystem() as fs:
        with pytest.raises(FileNotFoundError):
            await fs.get_file(str(tmp_path / "missing.bin"), str(dst))

    assert dst.read_bytes() == b"existing"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dst.bin"]


async def test_get_file_to_file_uri(tmp_path: Path) -> None:
    from inspect_ai._util.file import file

    src = "memory://get_file_uri/src.bin"
    with file(src, "wb") as f:
        f.write(b"payload")
    dst = tmp_path / "dst.bin"

    async with AsyncFilesystem() as fs:
        await fs.get_file(src, dst.as_uri())
        assert dst.read_bytes() == b"payload"

        dst.write_bytes(b"existing")
        with pytest.raises(FileNotFoundError):
            await fs.get_file("memory://get_file_uri/missing.bin", dst.as_uri())

    assert dst.read_bytes() == b"existing"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dst.bin"]


async def test_get_file_expands_home_in_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    # Windows expands ~ from USERPROFILE, POSIX from HOME
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert os.path.expanduser("~") == str(home)
    src = tmp_path / "src.bin"
    src.write_bytes(b"payload")

    async with AsyncFilesystem() as fs:
        await fs.get_file(str(src), "~/dst.bin")
        assert (home / "dst.bin").read_bytes() == b"payload"

        with pytest.raises(FileNotFoundError):
            await fs.get_file(str(tmp_path / "missing.bin"), "~/dst.bin")

    assert (home / "dst.bin").read_bytes() == b"payload"
    assert os.listdir(home) == ["dst.bin"]


async def test_get_and_copy_file_accept_long_destination_names(
    tmp_path: Path,
) -> None:
    """The temp file's name does not extend the destination's."""
    from inspect_ai._util.file import file

    name = "d" * 225
    src = tmp_path / "src.bin"
    src.write_bytes(b"local")
    remote = "memory://get_file_long/src.bin"
    with file(remote, "wb") as f:
        f.write(b"remote")

    async with AsyncFilesystem() as fs:
        await fs.copy_file(str(src), str(tmp_path / name))
        assert (tmp_path / name).read_bytes() == b"local"
        await fs.get_file(remote, str(tmp_path / name))
        assert (tmp_path / name).read_bytes() == b"remote"

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([name, "src.bin"])


async def test_copy_file_local_replaces_link_at_destination(tmp_path: Path) -> None:
    src = tmp_path / "src.bin"
    src.write_bytes(b"payload")
    dst = tmp_path / "dst.bin"
    target = _link_to_outside(tmp_path, dst)

    async with AsyncFilesystem() as fs:
        await fs.copy_file(str(src), str(dst))

    assert target.read_bytes() == b"outside"
    assert not dst.is_symlink()
    assert dst.read_bytes() == b"payload"
    assert not [p for p in tmp_path.iterdir() if is_temp_name(p.name)]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize(
    "method,source",
    [("get_file", "local"), ("get_file", "memory"), ("copy_file", "local")],
)
async def test_replacing_destination_keeps_its_mode(
    tmp_path: Path, method: str, source: str
) -> None:
    """A 0600 destination stays 0600 under umask 022."""
    from inspect_ai._util.file import file

    if source == "local":
        src = str(tmp_path / "src.bin")
        Path(src).write_bytes(b"payload")
    else:
        src = f"memory://keeps_mode_{method}/src.bin"
        with file(src, "wb") as f:
            f.write(b"payload")
    dst = tmp_path / "dst.bin"
    dst.write_bytes(b"existing")
    dst.chmod(0o600)

    old_umask = os.umask(0o022)
    try:
        async with AsyncFilesystem() as fs:
            await getattr(fs, method)(src, str(dst))
    finally:
        os.umask(old_umask)

    assert dst.read_bytes() == b"payload"
    assert dst.stat().st_mode & 0o777 == 0o600


def test_get_file_s3(mock_s3: None) -> None:
    """get_file downloads an S3 source to a local destination."""
    test_data = b"\xcd" * (10 * 1024 * 1024)  # 10MB, spans two 8MB ranged GETs
    s3_path = f"{S3_BUCKET}/get_file_test/file.bin"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(s3_path, test_data)
            with tempfile.TemporaryDirectory() as temp_dir:
                dst = Path(temp_dir) / "downloaded.bin"
                await fs.get_file(s3_path, str(dst))
                assert dst.read_bytes() == test_data

    asyncio.run(run())


# =============================================================================
# Tests for exists()
# =============================================================================


async def test_exists_local_true() -> None:
    """Existing local file returns True."""
    with tempfile.NamedTemporaryFile(mode="wb", delete=False) as f:
        f.write(b"x")
        temp_path = f.name

    try:
        async with AsyncFilesystem() as fs:
            assert await fs.exists(temp_path) is True
    finally:
        Path(temp_path).unlink()


async def test_exists_local_false() -> None:
    """Missing local file returns False."""
    with tempfile.TemporaryDirectory() as temp_dir:
        missing = Path(temp_dir) / "does_not_exist.bin"
        async with AsyncFilesystem() as fs:
            assert await fs.exists(str(missing)) is False


def test_exists_s3_true(mock_s3: None) -> None:
    """Existing S3 key returns True."""
    s3_path = f"{S3_BUCKET}/exists_test/present.bin"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(s3_path, b"data")
            assert await fs.exists(s3_path) is True

    asyncio.run(run())


def test_exists_s3_false(mock_s3: None) -> None:
    """Missing S3 key returns False."""
    s3_path = f"{S3_BUCKET}/exists_test/absent.bin"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            assert await fs.exists(s3_path) is False

    asyncio.run(run())


# =============================================================================
# Tests for missing-object reads (NoSuchKey/404 -> FileNotFoundError)
# =============================================================================


def test_missing_s3_object_reads_raise_file_not_found(mock_s3: None) -> None:
    """A missing S3 object reads like a missing local file, not a ClientError.

    Callers treat an absent log file as a routine state (a retry attempt whose
    destination log is deferred until its reuse sweep settles, or a crashed
    attempt that never wrote one) and catch FileNotFoundError.
    """
    s3_path = f"{S3_BUCKET}/missing_test/absent.eval"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            with pytest.raises(FileNotFoundError):
                await fs.read_file(s3_path)
            with pytest.raises(FileNotFoundError):
                await fs.read_file_suffix(s3_path, 100)
            with pytest.raises(FileNotFoundError):
                await fs.read_file_bytes_fully(s3_path, 0, 10)
            with pytest.raises(FileNotFoundError):
                await fs.info(s3_path)
            with pytest.raises(FileNotFoundError):
                await fs.get_size(s3_path)
            with tempfile.TemporaryDirectory() as temp_dir:
                with pytest.raises(FileNotFoundError):
                    await fs.get_file(s3_path, str(Path(temp_dir) / "dst.bin"))

    asyncio.run(run())


def test_missing_s3_object_zip_read_raises_file_not_found(mock_s3: None) -> None:
    """AsyncZipReader over a missing S3 object raises FileNotFoundError.

    The reuse presence probe and the retry sample source both catch
    FileNotFoundError to degrade to no-reuse; on S3 the raw ClientError would
    otherwise surface per lookup.
    """
    from inspect_ai._util.async_zip import AsyncZipReader

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, f"{S3_BUCKET}/missing_test/absent-zip.eval")
            with pytest.raises(FileNotFoundError):
                await reader.entries()

    asyncio.run(run())


async def test_missing_s3_object_reads_raise_file_not_found_both_backends(
    mock_s3: None,
) -> None:
    """The mapping covers the trio path too (sync boto3 via a worker thread)."""
    s3_path = f"{S3_BUCKET}/missing_test/absent-backend.eval"

    async with AsyncFilesystem() as fs:
        with pytest.raises(FileNotFoundError):
            await fs.read_file(s3_path)
        with pytest.raises(FileNotFoundError):
            await fs.info(s3_path)
        with pytest.raises(FileNotFoundError):
            await fs.read_file_suffix(s3_path, 100)


def test_non_missing_s3_client_error_still_raises(monkeypatch) -> None:
    """Only 404/NoSuchKey map to FileNotFoundError; other errors propagate."""

    class _DenyingClient:
        async def get_object(self, **kwargs: Any) -> Any:
            raise ClientError(
                cast(
                    Any,
                    {"Error": {"Code": "AccessDenied", "Message": "denied"}},
                ),
                "GetObject",
            )

    async def s3_client_async(self):
        return _DenyingClient()

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            with pytest.raises(ClientError):
                await fs.read_file("s3://bucket/denied.eval")

    asyncio.run(run())


# =============================================================================
# Tests for reading a zero-byte S3 object
# =============================================================================


async def test_empty_s3_object_suffix_read_reports_size_zero(mock_s3: None) -> None:
    """A suffix read of a zero-byte S3 object returns empty data and size 0.

    S3 and moto answer the suffix range with a 200 without Content-Range.
    The sync boto3 helper is otherwise only reached by the trio variant.
    """
    s3_path = f"{S3_BUCKET}/empty_test/empty.eval"

    async with AsyncFilesystem() as fs:
        await fs.write_file(s3_path, b"")

        suffix = await fs.read_file_suffix(s3_path, 100)
        assert (suffix.data, suffix.file_size) == (b"", 0)
        assert suffix.etag is not None

        bucket, key = s3_bucket_and_key(s3_path)
        sync_suffix = s3_read_file_suffix(fs.s3_client(), bucket, key, 100)
        assert (sync_suffix.data, sync_suffix.file_size) == (b"", 0)
        assert sync_suffix.etag == suffix.etag


async def test_empty_s3_object_zip_read_raises_eocd_not_found(mock_s3: None) -> None:
    """AsyncZipReader over a zero-byte S3 object raises the missing-EOCD error."""
    from inspect_ai._util.async_zip import AsyncZipReader

    s3_path = f"{S3_BUCKET}/empty_test/empty-zip.eval"

    async with AsyncFilesystem() as fs:
        await fs.write_file(s3_path, b"")
        reader = AsyncZipReader(fs, s3_path)
        with pytest.raises(ValueError, match="EOCD not found"):
            await reader.entries()


# =============================================================================
# Tests for iter_files() and iter_dirs()
# =============================================================================


async def _collect(it):
    return [x async for x in it]


def _make_local_tree(root: Path) -> None:
    """Create a fixture tree for iter_files/iter_dirs tests.

    root/
      a.txt
      b.log
      sub1/
        c.txt
        d.log
        deep/
          e.txt
      sub2/
        f.txt
    """
    (root / "a.txt").write_bytes(b"a")
    (root / "b.log").write_bytes(b"b")
    (root / "sub1").mkdir()
    (root / "sub1" / "c.txt").write_bytes(b"c")
    (root / "sub1" / "d.log").write_bytes(b"d")
    (root / "sub1" / "deep").mkdir()
    (root / "sub1" / "deep" / "e.txt").write_bytes(b"e")
    (root / "sub2").mkdir()
    (root / "sub2" / "f.txt").write_bytes(b"f")


async def test_iter_files_local_one_level() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_files(str(root)))
            names = sorted(Path(p).name for p in paths)
            assert names == ["a.txt", "b.log"]


async def test_iter_files_local_pattern() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_files(str(root), "*.txt"))
            names = sorted(Path(p).name for p in paths)
            assert names == ["a.txt"]


async def test_iter_files_local_recursive() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_files(str(root), "*.txt", recursive=True))
            names = sorted(Path(p).name for p in paths)
            assert names == ["a.txt", "c.txt", "e.txt", "f.txt"]


async def test_iter_files_local_empty_result() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_files(str(root), "*.nope", recursive=True))
            assert paths == []


async def test_iter_files_local_question_mark_pattern() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "a1.txt").write_bytes(b"")
        (root / "a2.txt").write_bytes(b"")
        (root / "ab.txt").write_bytes(b"")
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_files(str(root), "a?.txt"))
            names = sorted(Path(p).name for p in paths)
            assert names == ["a1.txt", "a2.txt", "ab.txt"]


async def test_iter_files_local_bracket_pattern() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "a1.txt").write_bytes(b"")
        (root / "a2.txt").write_bytes(b"")
        (root / "ab.txt").write_bytes(b"")
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_files(str(root), "a[12].txt"))
            names = sorted(Path(p).name for p in paths)
            assert names == ["a1.txt", "a2.txt"]


async def test_iter_dirs_local_one_level() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_dirs(str(root)))
            terminal = sorted(p.rstrip("/").rsplit("/", 1)[-1] for p in paths)
            assert terminal == ["sub1", "sub2"]
            for p in paths:
                assert p.endswith("/")


async def test_iter_dirs_local_pattern() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_dirs(str(root), "sub1"))
            terminal = sorted(p.rstrip("/").rsplit("/", 1)[-1] for p in paths)
            assert terminal == ["sub1"]


async def test_iter_dirs_local_recursive() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_dirs(str(root), "*", recursive=True))
            terminal = sorted(p.rstrip("/").rsplit("/", 1)[-1] for p in paths)
            assert terminal == ["deep", "sub1", "sub2"]


async def test_iter_dirs_local_recursive_pattern() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_dirs(str(root), "deep", recursive=True))
            terminal = sorted(p.rstrip("/").rsplit("/", 1)[-1] for p in paths)
            assert terminal == ["deep"]


async def test_iter_dirs_local_empty() -> None:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "a.txt").write_bytes(b"")
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_dirs(str(root)))
            assert paths == []


async def test_iter_files_local_excludes_dirs() -> None:
    """iter_files at one level returns only files, not dirs."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        _make_local_tree(root)
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_files(str(root)))
            for p in paths:
                assert not p.endswith("/")
                assert Path(p).is_file()


def test_iter_files_s3_one_level(mock_s3: None) -> None:
    base = f"{S3_BUCKET}/iter_test_files_1lvl"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(f"{base}/a.txt", b"a")
            await fs.write_file(f"{base}/b.log", b"b")
            await fs.write_file(f"{base}/sub/c.txt", b"c")
            paths = await _collect(fs.iter_files(base))
            assert sorted(paths) == [
                f"{base}/a.txt",
                f"{base}/b.log",
            ]

    asyncio.run(run())


def test_iter_files_s3_pattern(mock_s3: None) -> None:
    base = f"{S3_BUCKET}/iter_test_files_pat"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(f"{base}/a.txt", b"a")
            await fs.write_file(f"{base}/b.log", b"b")
            paths = await _collect(fs.iter_files(base, "*.txt"))
            assert sorted(paths) == [f"{base}/a.txt"]

    asyncio.run(run())


def test_iter_files_s3_recursive(mock_s3: None) -> None:
    base = f"{S3_BUCKET}/iter_test_files_rec"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(f"{base}/a.txt", b"a")
            await fs.write_file(f"{base}/sub/b.txt", b"b")
            await fs.write_file(f"{base}/sub/deep/c.txt", b"c")
            await fs.write_file(f"{base}/sub/d.log", b"d")
            paths = await _collect(fs.iter_files(base, "*.txt", recursive=True))
            assert sorted(paths) == [
                f"{base}/a.txt",
                f"{base}/sub/b.txt",
                f"{base}/sub/deep/c.txt",
            ]

    asyncio.run(run())


def test_iter_files_s3_missing_prefix(mock_s3: None) -> None:
    """Missing prefix returns empty iterator (not an error)."""

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            paths = await _collect(
                fs.iter_files(f"{S3_BUCKET}/never_existed", recursive=True)
            )
            assert paths == []

    asyncio.run(run())


@pytest.mark.slow
def test_iter_files_s3_pagination(mock_s3: None) -> None:
    """Pagination: >1000 keys must all be returned.

    Marked slow: creating 1001+ keys (the S3 default page size) means ~1050
    real HTTP PUTs against the moto server, several seconds even in-process.
    """
    base = f"{S3_BUCKET}/iter_test_files_page"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await tg_collect(
                [
                    functools.partial(fs.write_file, f"{base}/k{i:04d}.txt", b"x")
                    for i in range(1050)
                ]
            )
            paths = await _collect(fs.iter_files(base, recursive=True))
            assert len(paths) == 1050

    asyncio.run(run())


def test_iter_dirs_s3_one_level(mock_s3: None) -> None:
    base = f"{S3_BUCKET}/iter_test_dirs_1lvl"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(f"{base}/sub1/a.txt", b"a")
            await fs.write_file(f"{base}/sub1/b.txt", b"b")
            await fs.write_file(f"{base}/sub2/c.txt", b"c")
            await fs.write_file(f"{base}/file.txt", b"f")
            paths = await _collect(fs.iter_dirs(base))
            assert sorted(paths) == [f"{base}/sub1/", f"{base}/sub2/"]
            for p in paths:
                assert p.endswith("/")

    asyncio.run(run())


def test_iter_dirs_s3_recursive_dedup(mock_s3: None) -> None:
    """Recursive: dir with many files yields once."""
    base = f"{S3_BUCKET}/iter_test_dirs_dedup"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            for i in range(5):
                await fs.write_file(f"{base}/sub/f{i}.txt", b"x")
            paths = await _collect(fs.iter_dirs(base, "sub", recursive=True))
            assert paths == [f"{base}/sub/"]

    asyncio.run(run())


def test_iter_dirs_s3_recursive_depth(mock_s3: None) -> None:
    base = f"{S3_BUCKET}/iter_test_dirs_depth"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(f"{base}/sub1/deep/a.txt", b"a")
            await fs.write_file(f"{base}/sub2/b.txt", b"b")
            paths = await _collect(fs.iter_dirs(base, "*", recursive=True))
            assert sorted(paths) == [
                f"{base}/sub1/",
                f"{base}/sub1/deep/",
                f"{base}/sub2/",
            ]

    asyncio.run(run())


def test_iter_dirs_s3_recursive_excludes_ancestors(mock_s3: None) -> None:
    """Recursive iter_dirs must NOT yield ancestors of base."""
    base = f"{S3_BUCKET}/iter_test_dirs_anc/nested"

    async def run() -> None:
        async with AsyncFilesystem() as fs:
            await fs.write_file(f"{base}/inner/a.txt", b"a")
            paths = await _collect(fs.iter_dirs(base, "*", recursive=True))
            assert paths == [f"{base}/inner/"]

    asyncio.run(run())


def test_iter_dirs_s3_empty(mock_s3: None) -> None:
    async def run() -> None:
        async with AsyncFilesystem() as fs:
            paths = await _collect(fs.iter_dirs(f"{S3_BUCKET}/iter_test_dirs_empty"))
            assert paths == []

    asyncio.run(run())


# =============================================================================
# Tests for AsyncFilesystem sharing via ContextVar
# =============================================================================


@pytest.fixture(autouse=True)
def _reset_async_fs_contextvar() -> None:
    """Reset the ContextVar before each test to ensure isolation."""
    _current_async_fs.set(None)


async def test_context_manager_sets_contextvar() -> None:
    """Async with AsyncFilesystem() sets the ContextVar."""
    assert _current_async_fs.get() is None
    async with AsyncFilesystem() as fs:
        assert _current_async_fs.get() is fs


async def test_context_manager_cleans_up_on_exit() -> None:
    """Async with AsyncFilesystem() clears the ContextVar on exit."""
    async with AsyncFilesystem():
        assert _current_async_fs.get() is not None
    assert _current_async_fs.get() is None


async def test_nested_context_manager_reuses_outer() -> None:
    """Nested async with AsyncFilesystem() reuses the outer instance."""
    async with AsyncFilesystem() as outer_fs:
        async with AsyncFilesystem() as inner_fs:
            assert inner_fs is outer_fs


async def test_nested_context_manager_does_not_clean_up() -> None:
    """Inner async with AsyncFilesystem() does not clean up on exit."""
    async with AsyncFilesystem() as outer_fs:
        async with AsyncFilesystem():
            pass
        # Outer should still be active after inner exits
        assert _current_async_fs.get() is outer_fs
    # Only cleaned up after outer exits
    assert _current_async_fs.get() is None


async def test_get_async_filesystem_returns_current() -> None:
    """get_async_filesystem() returns the current shared instance."""
    async with AsyncFilesystem() as fs:
        assert get_async_filesystem() is fs


async def test_get_async_filesystem_raises_when_none() -> None:
    """get_async_filesystem() raises RuntimeError when no filesystem exists."""
    with pytest.raises(RuntimeError, match="No AsyncFilesystem is available"):
        get_async_filesystem()


# =============================================================================
# Tests for async S3 client TTL refresh (credential rotation pickup)
# =============================================================================


class _FakeS3Client:
    def __init__(self) -> None:
        self.closed = False

    async def __aexit__(self, *args: Any) -> None:
        self.closed = True


def _patch_client_factory(
    monkeypatch: pytest.MonkeyPatch, fs: AsyncFilesystem
) -> list[_FakeS3Client]:
    created: list[_FakeS3Client] = []

    async def fake_create(**kwargs: Any) -> _FakeS3Client:
        client = _FakeS3Client()
        created.append(client)
        return client

    monkeypatch.setattr(fs, "_create_s3_client_async", fake_create)
    return created


async def test_s3_client_async_reused_within_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fs = AsyncFilesystem(client_ttl=60)
    created = _patch_client_factory(monkeypatch, fs)

    client1 = await fs.s3_client_async()
    client2 = await fs.s3_client_async()

    assert client2 is client1
    assert len(created) == 1

    await fs.close()
    assert client1.closed


async def test_s3_client_async_recreated_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fs = AsyncFilesystem(client_ttl=60)
    created = _patch_client_factory(monkeypatch, fs)

    client1 = await fs.s3_client_async()
    fs._s3_client_async_created = time.monotonic() - 61
    client2 = await fs.s3_client_async()

    assert client2 is not client1
    assert len(created) == 2
    # the retired client stays open (within grace) for in-flight operations
    assert not client1.closed

    await fs.close()
    assert client1.closed
    assert client2.closed


async def test_s3_client_async_retired_client_closed_after_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fs = AsyncFilesystem(client_ttl=60)
    created = _patch_client_factory(monkeypatch, fs)

    client1 = await fs.s3_client_async()
    fs._s3_client_async_created = time.monotonic() - 61
    client2 = await fs.s3_client_async()
    assert not client1.closed

    # age the retired client past the grace period and rotate again
    fs._s3_clients_retired = [
        _RetiredClient(retired.client, time.monotonic() - 61)
        for retired in fs._s3_clients_retired
    ]
    fs._s3_client_async_created = time.monotonic() - 61
    client3 = await fs.s3_client_async()

    assert len(created) == 3
    assert client1.closed
    # client2 was just retired: still within grace
    assert not client2.closed

    await fs.close()
    assert client2.closed
    assert client3.closed


async def test_s3_client_async_no_ttl_never_recreates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fs = AsyncFilesystem()
    created = _patch_client_factory(monkeypatch, fs)

    client1 = await fs.s3_client_async()
    fs._s3_client_async_created = time.monotonic() - 24 * 60 * 60
    client2 = await fs.s3_client_async()

    assert client2 is client1
    assert len(created) == 1

    await fs.close()
    assert client1.closed


def test_run_coroutine_no_loop_uses_configured_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_coroutine() with no running loop honours INSPECT_ASYNC_BACKEND=trio."""
    import sniffio

    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", "trio")

    async def report_backend() -> str:
        return sniffio.current_async_library()

    assert run_coroutine(report_backend()) == "trio"
    assert _current_async_fs.get() is None


def test_run_coroutine_reenters_asyncio_loop_from_sync_callback() -> None:
    """run_coroutine() re-enters asyncio even when sniffio has no async context."""
    result: int | None = None
    errors: list[BaseException] = []

    async def inner() -> int:
        return 42

    def callback() -> None:
        nonlocal result
        try:
            result = run_coroutine(inner())
        except BaseException as ex:
            errors.append(ex)
        finally:
            asyncio.get_running_loop().stop()

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.call_soon(callback)
        loop.run_forever()
    finally:
        asyncio.set_event_loop(None)
        loop.close()

    if errors:
        raise errors[0]

    assert result == 42
    assert _current_async_fs.get() is None


def test_run_coroutine_cleans_up_filesystem() -> None:
    """run_coroutine() cleans up the filesystem created during execution."""

    async def use_filesystem() -> None:
        assert _current_async_fs.get() is not None

    run_coroutine(use_filesystem())
    assert _current_async_fs.get() is None


def test_run_coroutine_with_nest_asyncio_preserves_outer_filesystem() -> None:
    """run_coroutine() under nest_asyncio doesn't close inherited filesystem."""

    async def outer() -> None:
        async with AsyncFilesystem() as outer_fs:

            async def inner() -> None:
                # The inner context should see the inherited filesystem
                async with AsyncFilesystem() as inner_fs:
                    assert inner_fs is outer_fs

            run_coroutine(inner())

            # The outer filesystem should still be active
            assert _current_async_fs.get() is outer_fs

    asyncio.run(outer())


async def test_concurrent_tasks_share_filesystem() -> None:
    """Concurrent tasks via tg_collect share the same filesystem."""
    async with AsyncFilesystem() as fs:
        seen_filesystems: list[AsyncFilesystem] = []

        async def task() -> None:
            async with AsyncFilesystem() as task_fs:
                seen_filesystems.append(task_fs)

        await tg_collect([task, task, task])

        assert len(seen_filesystems) == 3
        for seen_fs in seen_filesystems:
            assert seen_fs is fs


def test_concurrent_tasks_in_run_coroutine_share_filesystem() -> None:
    """Child tasks spawned by tg_collect inside run_coroutine share one filesystem.

    run_coroutine wraps the coroutine in async with AsyncFilesystem(), so the
    ContextVar is set in the parent context before tg_collect/start_soon copies
    it for child tasks.
    """
    seen_filesystems: list[AsyncFilesystem] = []

    async def task() -> None:
        async with AsyncFilesystem() as fs:
            seen_filesystems.append(fs)

    async def run_concurrent() -> None:
        await tg_collect([task, task, task])

    run_coroutine(run_concurrent())

    assert len(seen_filesystems) == 3
    assert seen_filesystems[0] is seen_filesystems[1]
    assert seen_filesystems[1] is seen_filesystems[2]


# =============================================================================
# Tests for nest_asyncio with mock S3
# =============================================================================


@pytest.mark.skip(reason="Slow (allocates 5GB+) and requires real S3 credentials")
async def test_write_file_s3_large_file() -> None:
    """write_file fails for S3 files larger than 5GB because put_object has a 5GB limit.

    S3 put_object API has a hard 5GB limit. Files larger than 5GB require
    multipart upload, which write_file does not currently support.
    """
    size = 5 * 1024 * 1024 * 1024 + 1  # 5GB + 1 byte
    large_data = b"\x00" * size

    async with AsyncFilesystem() as fs:
        await fs.write_file("s3://inspect-flow-test/large_test/big.bin", large_data)


def test_nest_asyncio_with_s3_requests(mock_s3: None) -> None:
    """Nested run_coroutine shares filesystem and both S3 requests succeed.

    Outer loop: creates AsyncFilesystem, writes/reads file1 from mock S3.
    Inner loop: run_coroutine() triggers nest_asyncio, writes/reads file2.
    Both requests complete correctly, and the outer filesystem survives.
    """
    file1 = f"{S3_BUCKET}/nest_test/file1.txt"
    file2 = f"{S3_BUCKET}/nest_test/file2.txt"
    data1 = b"outer context data"
    data2 = b"inner context data"

    async def outer() -> None:
        async with AsyncFilesystem() as outer_fs:
            # Write and read file1 in the outer context
            await outer_fs.write_file(file1, data1)
            result1 = await outer_fs.read_file(file1)
            assert result1 == data1
            future1 = outer_fs.read_file(file1)

            # Inner loop via run_coroutine (triggers nest_asyncio)
            async def inner() -> bytes:
                # The inner context should reuse the outer filesystem
                async with AsyncFilesystem() as inner_fs:
                    assert inner_fs is outer_fs
                    await inner_fs.write_file(file2, data2)
                    result1 = await future1
                    assert result1 == data1
                    return await inner_fs.read_file(file2)

            inner_result = run_coroutine(inner())
            assert inner_result == data2

            # Outer filesystem should still be active after inner exits
            assert _current_async_fs.get() is outer_fs

            # Outer can still read both files
            assert await outer_fs.read_file(file1) == data1
            assert await outer_fs.read_file(file2) == data2

    asyncio.run(outer())


async def test_s3_iter_files_skips_directory_marker_keys(mock_s3: None) -> None:
    """Zero-byte ``prefix/`` marker keys are not files.

    The S3 console's "Create folder" and some sync tools write them; a
    recursive listing must not report them (their empty basename would
    otherwise match ``*``, and a copy of the "file" would fail).
    """
    async with AsyncFilesystem() as fs:
        await fs.write_file("s3://test-bucket/markers/a/", b"")
        await fs.write_file("s3://test-bucket/markers/a/x.txt", b"x")
        await fs.write_file("s3://test-bucket/markers/b/", b"")

        listed = [
            uri
            async for uri in fs.iter_files("s3://test-bucket/markers", recursive=True)
        ]
        shallow = [uri async for uri in fs.iter_files("s3://test-bucket/markers/b")]

    assert listed == ["s3://test-bucket/markers/a/x.txt"]
    assert shallow == []


async def test_get_file_replaces_read_only_local_file(
    mock_s3: None, tmp_path: Path
) -> None:
    """A download over an existing read-only file replaces it.

    restic writes repo files ``0400``; a resume that re-pulls a repo into
    a reused staging dir must not fail opening them for writing.
    """
    target = tmp_path / "config"
    target.write_bytes(b"old")
    target.chmod(0o400)
    async with AsyncFilesystem() as fs:
        await fs.write_file("s3://test-bucket/get/config", b"new")
        await fs.get_file("s3://test-bucket/get/config", str(target))

    assert target.read_bytes() == b"new"
    assert os.listdir(tmp_path) == ["config"]


async def test_copy_file_s3_to_s3(mock_s3: None) -> None:
    async with AsyncFilesystem() as fs:
        await fs.write_file("s3://test-bucket/copy/src", b"payload")
        await fs.copy_file("s3://test-bucket/copy/src", "s3://test-bucket/copy/dst")
        assert await fs.read_file("s3://test-bucket/copy/dst") == b"payload"


# =============================================================================
# Tests for write_file_conditional() and get_file_if_match()
# =============================================================================

# S3 (and moto) refuse multipart parts below 5 MiB, except the last.
_PART = 5 * 1024 * 1024
_ROUTE_SIZES = {"put": 1024, "multipart": 2 * _PART + 1024}  # multipart: 3 parts


@pytest.fixture
def small_transfer_config(monkeypatch: pytest.MonkeyPatch) -> TransferConfig:
    import inspect_ai._util.asyncfiles as asyncfiles

    config = TransferConfig(
        multipart_threshold=_PART, multipart_chunksize=_PART, max_concurrency=2
    )
    monkeypatch.setattr(asyncfiles, "_s3_transfer_config", lambda: config)
    return config


def _conditional_key(name: str) -> tuple[str, str]:
    key = f"conditional/{name}-{uuid.uuid4().hex}"
    return key, f"{S3_BUCKET}/{key}"


def _in_progress_uploads(key: str) -> list[dict[str, Any]]:
    uploads = boto3.client("s3").list_multipart_uploads(
        Bucket="test-bucket", Prefix=key
    )
    return cast(list[dict[str, Any]], uploads.get("Uploads", []))


async def _s3_clients(fs: AsyncFilesystem) -> list[Any]:
    """The retrying client and the final-call client for the current backend."""
    if current_async_backend() == "asyncio":
        return [await fs.s3_client_async(), await fs._s3_final_client_async()]
    return [fs.s3_client(), fs._s3_final_client()]


class _RawBody:
    """Raw body of an injected response, for both botocore and aiobotocore."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def read(self) -> bytes:
        return self.data

    def stream(self, **kwargs: Any) -> Iterator[bytes]:
        yield self.data


def _error_response(
    request: AWSPreparedRequest,
    is_async: bool,
    status: int = 500,
    code: str = "InternalError",
) -> AWSResponse:
    body = _RawBody(f"<Error><Code>{code}</Code><Message>x</Message></Error>".encode())
    response_type = AioAWSResponse if is_async else AWSResponse
    return response_type(request.url, status, HTTPHeaders(), body)


@pytest.mark.parametrize("route", ["put", "multipart"])
async def test_write_file_conditional_if_none_match(
    mock_s3: None, small_transfer_config: TransferConfig, route: str
) -> None:
    key, url = _conditional_key(route)
    data = os.urandom(_ROUTE_SIZES[route])
    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(data), if_none_match=True
        )
        assert etag == (await fs.info(url)).etag
        assert await fs.read_file(url) == data

        with pytest.raises(WriteConflictError, match="already exists"):
            await fs.write_file_conditional(
                url, io.BytesIO(b"other" * len(data)), if_none_match=True
            )
        assert await fs.read_file(url) == data
    assert _in_progress_uploads(key) == []


@pytest.mark.parametrize("route", ["put", "multipart"])
async def test_write_file_conditional_if_match(
    mock_s3: None, small_transfer_config: TransferConfig, route: str
) -> None:
    key, url = _conditional_key(route)
    first = os.urandom(_ROUTE_SIZES[route])
    second = os.urandom(_ROUTE_SIZES[route])
    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(first), if_none_match=True
        )
        new_etag = await fs.write_file_conditional(
            url, io.BytesIO(second), if_match=etag
        )
        assert new_etag != etag
        assert new_etag == (await fs.info(url)).etag
        assert await fs.read_file(url) == second

        # the stale ETag is refused by the check
        with pytest.raises(WriteConflictError, match=etag):
            await fs.write_file_conditional(url, io.BytesIO(first), if_match=etag)
        assert await fs.read_file(url) == second

        # a missing object is a conflict too
        await fs.delete_file(url)
        with pytest.raises(WriteConflictError, match="no object"):
            await fs.write_file_conditional(url, io.BytesIO(first), if_match=new_etag)
        assert not await fs.exists(url)
    assert _in_progress_uploads(key) == []


@pytest.mark.parametrize(
    ("route", "condition"),
    [("put", "if_none_match"), ("multipart", "if_none_match"), ("put", "if_match")],
)
async def test_write_file_conditional_refused_by_s3_after_check(
    mock_s3: None, small_transfer_config: TransferConfig, route: str, condition: str
) -> None:
    """A write landing between the check and the final call is refused by S3.

    moto ignores ``IfMatch`` on ``complete_multipart_upload``, so that case is
    covered only by the check (``test_write_file_conditional_if_match``).
    """
    key, url = _conditional_key(route)
    data = os.urandom(_ROUTE_SIZES[route])
    final_op = "PutObject" if route == "put" else "CompleteMultipartUpload"
    racer = boto3.client("s3")

    def race(**kwargs: Any) -> None:
        racer.put_object(Bucket="test-bucket", Key=key, Body=b"racer")

    async with AsyncFilesystem() as fs:
        kwargs: dict[str, Any] = {"if_none_match": True}
        if condition == "if_match":
            kwargs = {
                "if_match": await fs.write_file_conditional(
                    url, io.BytesIO(b"seed"), if_none_match=True
                )
            }
        for client in await _s3_clients(fs):
            client.meta.events.register(f"before-send.s3.{final_op}", race)

        with pytest.raises(WriteConflictError) as exc_info:
            await fs.write_file_conditional(url, io.BytesIO(data), **kwargs)
        assert isinstance(exc_info.value.__cause__, ClientError)
        assert await fs.read_file(url) == b"racer"
    assert _in_progress_uploads(key) == []


@pytest.mark.parametrize("route", ["put", "multipart"])
async def test_write_file_conditional_sends_final_call_once(
    mock_s3: None, small_transfer_config: TransferConfig, route: str
) -> None:
    key, url = _conditional_key(route)
    final_op = "PutObject" if route == "put" else "CompleteMultipartUpload"
    is_async = current_async_backend() == "asyncio"
    dispatched = {"final": 0, "parts": 0}

    def fail_final(request: AWSPreparedRequest, **kwargs: Any) -> AWSResponse:
        dispatched["final"] += 1
        return _error_response(request, is_async)

    def fail_first_part(
        request: AWSPreparedRequest, **kwargs: Any
    ) -> AWSResponse | None:
        dispatched["parts"] += 1
        return _error_response(request, is_async) if dispatched["parts"] == 1 else None

    async with AsyncFilesystem() as fs:
        for client in await _s3_clients(fs):
            client.meta.events.register(f"before-send.s3.{final_op}", fail_final)
            client.meta.events.register("before-send.s3.UploadPart", fail_first_part)

        with pytest.raises(ClientError) as exc_info:
            await fs.write_file_conditional(
                url, io.BytesIO(os.urandom(_ROUTE_SIZES[route])), if_none_match=True
            )
        assert exc_info.value.response["Error"]["Code"] == "InternalError"
        assert not await fs.exists(url)

    assert dispatched["final"] == 1
    # the failed part was retried: three parts, four dispatches
    assert dispatched["parts"] == (4 if route == "multipart" else 0)
    assert _in_progress_uploads(key) == []


@pytest.mark.parametrize("route", ["put", "multipart"])
async def test_write_file_conditional_ambiguous_outcome_propagates(
    mock_s3: None, small_transfer_config: TransferConfig, route: str
) -> None:
    """A final call that lands but loses its response is not reported as a conflict."""
    key, url = _conditional_key(route)
    data = os.urandom(_ROUTE_SIZES[route])
    final_op = "PutObject" if route == "put" else "CompleteMultipartUpload"

    def deliver_then_drop(request: AWSPreparedRequest, **kwargs: Any) -> None:
        response = URLLib3Session().send(request)
        assert response.status_code == 200
        raise ConnectionClosedError(endpoint_url=request.url)

    async with AsyncFilesystem() as fs:
        for client in await _s3_clients(fs):
            client.meta.events.register(f"before-send.s3.{final_op}", deliver_then_drop)

        with pytest.raises(ConnectionClosedError):
            await fs.write_file_conditional(url, io.BytesIO(data), if_none_match=True)
        assert await fs.read_file(url) == data


@pytest.mark.parametrize("route", ["put", "multipart"])
@pytest.mark.parametrize(
    ("code", "conflict"),
    [("ConditionalRequestConflict", True), ("OperationAborted", False)],
)
async def test_write_file_conditional_409(
    mock_s3: None,
    small_transfer_config: TransferConfig,
    route: str,
    code: str,
    conflict: bool,
) -> None:
    """S3's 409 for concurrent conditional writes of one key is a conflict.

    The mapping matches the error code, so a 409 with another code is not
    treated as a failed condition and propagates unchanged.
    """
    key, url = _conditional_key(f"409-{route}")
    final_op = "PutObject" if route == "put" else "CompleteMultipartUpload"
    is_async = current_async_backend() == "asyncio"

    def respond_409(request: AWSPreparedRequest, **kwargs: Any) -> AWSResponse:
        return _error_response(request, is_async, status=409, code=code)

    async with AsyncFilesystem() as fs:
        for client in await _s3_clients(fs):
            client.meta.events.register(f"before-send.s3.{final_op}", respond_409)

        with pytest.raises(WriteConflictError if conflict else ClientError) as exc_info:
            await fs.write_file_conditional(
                url, io.BytesIO(os.urandom(_ROUTE_SIZES[route])), if_none_match=True
            )
        error = exc_info.value.__cause__ if conflict else exc_info.value
        assert isinstance(error, ClientError)
        assert error.response["Error"]["Code"] == code
        assert not await fs.exists(url)
    assert _in_progress_uploads(key) == []


def _record_closed_clients(
    monkeypatch: pytest.MonkeyPatch, fs: AsyncFilesystem
) -> list[Any]:
    """Record each async S3 client `fs` creates when it is closed."""
    closed: list[Any] = []
    create = fs._create_s3_client_async

    async def create_recorded(**kwargs: Any) -> Any:
        client = await create(**kwargs)
        aexit = client.__aexit__

        async def record_close(*exc_info: Any) -> None:
            closed.append(client)
            await aexit(*exc_info)

        client.__aexit__ = record_close
        return client

    monkeypatch.setattr(fs, "_create_s3_client_async", create_recorded)
    return closed


def _age_s3_clients(fs: AsyncFilesystem) -> None:
    """Age the current and retired async S3 clients past `client_ttl`."""
    assert fs._client_ttl is not None
    aged = time.monotonic() - fs._client_ttl - 1
    fs._s3_client_async_created = aged
    fs._s3_clients_retired = [
        _RetiredClient(retired.client, aged) for retired in fs._s3_clients_retired
    ]


@skip_if_trio  # client_ttl applies to the async clients only
async def test_write_file_conditional_final_client_rotated_and_closed(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, url = _conditional_key("rotate")
    fs = AsyncFilesystem(client_ttl=60)
    closed = _record_closed_clients(monkeypatch, fs)
    try:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(b"first"), if_none_match=True
        )
        first_final = fs._s3_client_final_async
        assert first_final is not None
        first_final_sends = 0

        def count_send(**kwargs: Any) -> None:
            nonlocal first_final_sends
            first_final_sends += 1

        first_final.meta.events.register("before-send.s3.PutObject", count_send)

        _age_s3_clients(fs)
        await fs.write_file_conditional(url, io.BytesIO(b"second"), if_match=etag)

        second_final = fs._s3_client_final_async
        assert second_final is not None and second_final is not first_final
        assert first_final_sends == 0
        assert first_final in [retired.client for retired in fs._s3_clients_retired]
        assert first_final not in closed
    finally:
        await fs.close()
    assert first_final in closed
    assert second_final in closed
    body = boto3.client("s3").get_object(Bucket="test-bucket", Key=key)["Body"]
    assert body.read() == b"second"


@skip_if_trio  # client_ttl applies to the async clients only
@pytest.mark.parametrize("operation", ["upload", "download"])
async def test_guards_keep_their_clients_through_rotations(
    mock_s3: None,
    small_transfer_config: TransferConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    operation: str,
) -> None:
    """Two client_ttl rotations during a transfer do not close its clients.

    The second rotation closes clients retired a full TTL earlier; the guards
    hold theirs until the transfer ends, and a later rotation closes them.
    """
    key, url = _conditional_key(f"rotate-mid-{operation}")
    data = os.urandom(_ROUTE_SIZES["multipart"])  # three parts or ranges
    local = tmp_path / "out.bin"
    etag = None
    if operation == "download":
        etag = boto3.client("s3").put_object(Bucket="test-bucket", Key=key, Body=data)[
            "ETag"
        ]
    fs = AsyncFilesystem(client_ttl=60)
    closed = _record_closed_clients(monkeypatch, fs)
    blocked = anyio.Event()
    resume = anyio.Event()
    requests = 0
    used: list[Any] = []

    async def hold_second_request(**kwargs: Any) -> None:
        nonlocal requests
        requests += 1
        if requests == 2:
            blocked.set()
            await resume.wait()

    async def rotate_twice() -> None:
        await blocked.wait()
        used.extend(
            client
            for client in (fs._s3_client_async, fs._s3_client_final_async)
            if client is not None
        )
        for _ in range(2):
            _age_s3_clients(fs)
            await fs.s3_client_async()
        resume.set()

    try:
        client = await fs.s3_client_async()
        op = "UploadPart" if operation == "upload" else "GetObject"
        client.meta.events.register(f"before-send.s3.{op}", hold_second_request)
        async with anyio.create_task_group() as tg:
            tg.start_soon(rotate_twice)
            if operation == "upload":
                await fs.write_file_conditional(
                    url, io.BytesIO(data), if_none_match=True
                )
            else:
                assert etag is not None
                await fs.get_file_if_match(url, str(local), etag)

        assert len(used) == (2 if operation == "upload" else 1)
        assert all(c in [r.client for r in fs._s3_clients_retired] for c in used)
        assert not any(c in closed for c in used)

        # released once the transfer ends: the next rotation closes them
        _age_s3_clients(fs)
        await fs.s3_client_async()
        assert all(c in closed for c in used)
    finally:
        await fs.close()

    if operation == "upload":
        assert (
            boto3.client("s3").get_object(Bucket="test-bucket", Key=key)["Body"].read()
            == data
        )
        assert _in_progress_uploads(key) == []
    else:
        assert local.read_bytes() == data


class _Clock:
    """A monotonic clock that moves only when a test advances it."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


@skip_if_trio  # client_ttl applies to the async clients only
@pytest.mark.parametrize("outcome", ["ok", "error", "cancelled"])
async def test_write_file_conditional_holds_clients_while_acquiring_them(
    mock_s3: None,
    small_transfer_config: TransferConfig,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """Rotations while a write acquires its clients do not close them.

    Each client creation and close outlasts `client_ttl`, so every
    acquisition rotates and reaps: the main client the write has already
    taken is retired and due by the time it acquires its final client.
    """
    clock = _Clock()
    monkeypatch.setattr(asyncfiles, "time", clock)
    key, url = _conditional_key(f"rotate-acquire-{outcome}")
    data = os.urandom(_ROUTE_SIZES["multipart"])
    fs = AsyncFilesystem(client_ttl=60)
    closed = _record_closed_clients(monkeypatch, fs)
    record = fs._create_s3_client_async
    created: list[Any] = []
    after_close: list[str] = []
    blocked = anyio.Event()

    async def create_slowly(**kwargs: Any) -> Any:
        client = await record(**kwargs)
        created.append(client)
        aexit = client.__aexit__

        async def close_slowly(*exc_info: Any) -> None:
            await aexit(*exc_info)
            clock.now += 61

        def check_open(event_name: str, **kwargs: Any) -> None:
            if client in closed:
                after_close.append(event_name)
                raise AssertionError(f"{event_name} on a closed client")

        client.__aexit__ = close_slowly
        client.meta.events.register("before-send.s3", check_open)
        if kwargs.get("max_attempts") == 0 and outcome == "error":
            client.meta.events.register(
                "before-send.s3.CompleteMultipartUpload",
                lambda request, **kwargs: _error_response(request, True),
            )
        if kwargs.get("max_attempts") == 0 and outcome == "cancelled":
            client.meta.events.register(
                "before-send.s3.CompleteMultipartUpload",
                _blocking_hook(blocked, threading.Event()),
            )
        clock.now += 61
        return client

    monkeypatch.setattr(fs, "_create_s3_client_async", create_slowly)
    try:
        await fs.s3_client_async()
        clock.now += 61
        write = fs.write_file_conditional(url, io.BytesIO(data), if_none_match=True)
        if outcome == "ok":
            await write
        elif outcome == "error":
            with pytest.raises(ClientError, match="InternalError"):
                await write
        else:
            async with anyio.create_task_group() as tg:
                tg.start_soon(lambda: write)
                await blocked.wait()
                tg.cancel_scope.cancel()

        assert after_close == []
        assert fs._s3_clients_held == []
        # released: the next rotation closes every client but the new one
        await fs.s3_client_async()
        current = fs._s3_client_async
        assert all(client in closed for client in created if client is not current)
    finally:
        await fs.close()

    stored = boto3.client("s3").list_objects_v2(Bucket="test-bucket", Prefix=key)
    assert stored.get("KeyCount", 0) == (1 if outcome == "ok" else 0)
    assert _in_progress_uploads(key) == []


@skip_if_trio  # client_ttl applies to the async clients only
@pytest.mark.parametrize("condition", ["if_none_match", "if_match"])
@pytest.mark.parametrize("outcome", ["ok", "conflict", "cancelled"])
async def test_write_file_conditional_holds_client_through_check(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch, condition: str, outcome: str
) -> None:
    """Two client_ttl rotations during the check's HEAD do not close its client."""
    key, url = _conditional_key(f"rotate-check-{condition}-{outcome}")
    s3 = boto3.client("s3")
    kwargs: dict[str, Any] = {"if_none_match": True}
    if condition == "if_match":
        etag = s3.put_object(Bucket="test-bucket", Key=key, Body=b"seed")["ETag"]
        kwargs = {"if_match": '"' + "0" * 32 + '"' if outcome == "conflict" else etag}
    elif outcome == "conflict":
        s3.put_object(Bucket="test-bucket", Key=key, Body=b"seed")
    fs = AsyncFilesystem(client_ttl=60)
    closed = _record_closed_clients(monkeypatch, fs)
    blocked = anyio.Event()
    resume = anyio.Event()
    heads = 0

    try:
        client = await fs.s3_client_async()

        async def hold_first_head(**kwargs: Any) -> None:
            nonlocal heads
            heads += 1
            if heads == 1:
                blocked.set()
                await resume.wait()
                if client in closed:
                    raise AssertionError("HEAD resumed on a closed client")

        client.meta.events.register("before-send.s3.HeadObject", hold_first_head)
        write = fs.write_file_conditional(url, io.BytesIO(b"new"), **kwargs)

        async def run_write() -> None:
            if outcome == "conflict":
                with pytest.raises(WriteConflictError):
                    await write
            else:
                await write

        async with anyio.create_task_group() as tg:
            tg.start_soon(run_write)
            await blocked.wait()
            if outcome == "cancelled":
                tg.cancel_scope.cancel()
            else:
                for _ in range(2):
                    _age_s3_clients(fs)
                    await fs.s3_client_async()
                resume.set()

        assert fs._s3_clients_held == []
        if outcome != "cancelled":
            assert client not in closed
        # released: retired, then closed by a rotation a client_ttl later
        for _ in range(2):
            _age_s3_clients(fs)
            await fs.s3_client_async()
        assert client in closed
    finally:
        await fs.close()

    stored = s3.list_objects_v2(Bucket="test-bucket", Prefix=key).get("Contents", [])
    if outcome == "ok":
        assert s3.get_object(Bucket="test-bucket", Key=key)["Body"].read() == b"new"
    elif condition == "if_match" or outcome == "conflict":
        assert s3.get_object(Bucket="test-bucket", Key=key)["Body"].read() == b"seed"
    else:
        assert stored == []


async def test_write_file_conditional_cancelled_part_upload_aborts(
    mock_s3: None, small_transfer_config: TransferConfig
) -> None:
    key, url = _conditional_key("cancel")
    is_async = current_async_backend() == "asyncio"
    blocked = anyio.Event()
    release = threading.Event()
    parts = 0
    finished = False

    async def block_second_part_async(**kwargs: Any) -> None:
        nonlocal parts
        parts += 1
        if parts == 2:
            blocked.set()
            await anyio.sleep_forever()

    def block_second_part_sync(**kwargs: Any) -> None:
        # Trio: the upload runs in a worker thread, which does not see the
        # cancellation until it returns to its next check
        nonlocal parts
        parts += 1
        if parts == 2:
            anyio.from_thread.run_sync(blocked.set)
            assert release.wait(timeout=10)

    async with AsyncFilesystem() as fs:
        for client in await _s3_clients(fs):
            client.meta.events.register(
                "before-send.s3.UploadPart",
                block_second_part_async if is_async else block_second_part_sync,
            )

        async def write() -> None:
            nonlocal finished
            await fs.write_file_conditional(
                url,
                io.BytesIO(os.urandom(_ROUTE_SIZES["multipart"])),
                if_none_match=True,
            )
            finished = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(write)
            await blocked.wait()
            tg.cancel_scope.cancel()
            release.set()

        assert not finished
        assert not await fs.exists(url)
    assert _in_progress_uploads(key) == []


def _blocking_hook(
    blocked: anyio.Event,
    release: threading.Event,
    when: Callable[[AWSPreparedRequest], bool] = lambda request: True,
) -> Callable[..., Any]:
    """A ``before-send`` hook that blocks the matching request until cancelled.

    On asyncio it waits on the event loop, where cancellation reaches it. On
    Trio the request runs in a worker thread that cancellation does not
    interrupt: it waits for `release`, then lets the request through.
    """
    if current_async_backend() == "asyncio":

        async def block_async(request: AWSPreparedRequest, **kwargs: Any) -> None:
            if when(request):
                blocked.set()
                await anyio.sleep_forever()

        return block_async

    def block_sync(request: AWSPreparedRequest, **kwargs: Any) -> None:
        if when(request):
            anyio.from_thread.run_sync(blocked.set)
            assert release.wait(timeout=10)

    return block_sync


@pytest.mark.parametrize("route", ["put", "multipart"])
async def test_write_file_conditional_cancelled_during_final_call_propagates(
    mock_s3: None, small_transfer_config: TransferConfig, route: str
) -> None:
    """Cancellation arriving while the final call is in flight is not swallowed.

    On Trio the call completes in its worker thread, so the object may exist
    (the ambiguous outcome); the caller must still see the cancellation.
    """
    key, url = _conditional_key(f"cancel-final-{route}")
    final_op = "PutObject" if route == "put" else "CompleteMultipartUpload"
    blocked = anyio.Event()
    release = threading.Event()
    finished = False

    async with AsyncFilesystem() as fs:
        for client in await _s3_clients(fs):
            client.meta.events.register(
                f"before-send.s3.{final_op}", _blocking_hook(blocked, release)
            )

        async def write() -> None:
            nonlocal finished
            await fs.write_file_conditional(
                url, io.BytesIO(os.urandom(_ROUTE_SIZES[route])), if_none_match=True
            )
            finished = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(write)
            await blocked.wait()
            tg.cancel_scope.cancel()
            release.set()

    assert not finished
    assert _in_progress_uploads(key) == []


async def test_get_file_if_match_cancelled_during_last_range_keeps_destination(
    mock_s3: None, small_transfer_config: TransferConfig, tmp_path: Path
) -> None:
    key, url = _conditional_key("get-cancel")
    local = tmp_path / "out.bin"
    local.write_bytes(b"old")
    blocked = anyio.Event()
    release = threading.Event()
    finished = False

    def last_range(request: AWSPreparedRequest) -> bool:
        return f"bytes={2 * _PART}-" in str(request.headers.get("Range", ""))

    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(os.urandom(_ROUTE_SIZES["multipart"])), if_none_match=True
        )
        for client in await _s3_clients(fs):
            client.meta.events.register(
                "before-send.s3.GetObject", _blocking_hook(blocked, release, last_range)
            )

        async def download() -> None:
            nonlocal finished
            await fs.get_file_if_match(url, str(local), etag)
            finished = True

        async with anyio.create_task_group() as tg:
            tg.start_soon(download)
            await blocked.wait()
            tg.cancel_scope.cancel()
            release.set()

    assert not finished
    assert local.read_bytes() == b"old"
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("as_uri", [False, True])
async def test_get_file_if_match_local_destination_forms(
    mock_s3: None, tmp_path: Path, as_uri: bool
) -> None:
    key, url = _conditional_key("get-uri")
    directory = tmp_path / "a dir%20x"
    directory.mkdir()
    local = directory / "out file.bin"
    destination = to_uri(str(local)) if as_uri else str(local)
    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(b"payload"), if_none_match=True
        )
        await fs.get_file_if_match(url, destination, etag)
    assert local.read_bytes() == b"payload"
    assert [p.name for p in directory.iterdir()] == ["out file.bin"]


async def test_write_file_conditional_rejects_bad_arguments(tmp_path: Path) -> None:
    async with AsyncFilesystem() as fs:
        with pytest.raises(ValueError, match="S3 URLs only"):
            await fs.write_file_conditional(
                str(tmp_path / "x"), io.BytesIO(b""), if_none_match=True
            )
        with pytest.raises(ValueError, match="exactly one"):
            await fs.write_file_conditional(f"{S3_BUCKET}/x", io.BytesIO(b""))
        with pytest.raises(ValueError, match="exactly one"):
            await fs.write_file_conditional(
                f"{S3_BUCKET}/x", io.BytesIO(b""), if_match="e", if_none_match=True
            )
        with pytest.raises(ValueError, match="S3 URLs only"):
            await fs.get_file_if_match(str(tmp_path / "x"), str(tmp_path / "y"), "e")


async def test_get_file_if_match_downloads_the_expected_version(
    mock_s3: None, small_transfer_config: TransferConfig, tmp_path: Path
) -> None:
    key, url = _conditional_key("get")
    data = os.urandom(_ROUTE_SIZES["multipart"])
    local = tmp_path / "out.bin"
    local.write_bytes(b"old")
    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(data), if_none_match=True
        )
        await fs.get_file_if_match(url, str(local), etag)
    assert local.read_bytes() == data
    assert not list(tmp_path.glob("*.part"))


async def test_get_file_if_match_refuses_a_stale_or_missing_object(
    mock_s3: None, small_transfer_config: TransferConfig, tmp_path: Path
) -> None:
    key, url = _conditional_key("get-stale")
    local = tmp_path / "out.bin"
    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(b"first"), if_none_match=True
        )
        await fs.write_file_conditional(url, io.BytesIO(b"second"), if_match=etag)
        with pytest.raises(WriteConflictError, match=etag):
            await fs.get_file_if_match(url, str(local), etag)

        await fs.delete_file(url)
        with pytest.raises(WriteConflictError):
            await fs.get_file_if_match(url, str(local), etag)
    assert not local.exists()
    assert not list(tmp_path.glob("*.part"))


async def test_get_file_if_match_refuses_object_replaced_during_download(
    mock_s3: None, small_transfer_config: TransferConfig, tmp_path: Path
) -> None:
    key, url = _conditional_key("get-replaced")
    local = tmp_path / "out.bin"
    racer = boto3.client("s3")
    replaced = False

    def replace(**kwargs: Any) -> None:
        nonlocal replaced
        if not replaced:
            replaced = True
            racer.put_object(Bucket="test-bucket", Key=key, Body=b"racer")

    async with AsyncFilesystem() as fs:
        etag = await fs.write_file_conditional(
            url, io.BytesIO(os.urandom(_ROUTE_SIZES["multipart"])), if_none_match=True
        )
        for client in await _s3_clients(fs):
            client.meta.events.register("before-send.s3.GetObject", replace)
        with pytest.raises(WriteConflictError):
            await fs.get_file_if_match(url, str(local), etag)
    assert replaced
    assert not local.exists()
    assert not list(tmp_path.glob("*.part"))


class _GeneratedObject:
    """A fake S3 object whose ranges are generated on request.

    moto reads a whole object to serve each range, so peak memory over
    ``mock_s3`` measures moto rather than the download.
    """

    def __init__(self, size: int) -> None:
        self.size = size
        self.etag = '"generated"'
        self.in_flight = 0
        self.max_in_flight = 0
        self.after_range: Callable[[], None] = lambda: None

    def head(self, IfMatch: str, **kwargs: Any) -> dict[str, Any]:
        assert IfMatch == self.etag
        return {"ContentLength": self.size, "ETag": self.etag}

    def range(self, Range: str, IfMatch: str) -> bytes:
        assert IfMatch == self.etag
        start, end = (int(v) for v in Range.removeprefix("bytes=").split("-"))
        data = b"\x01" * (end + 1 - start)
        self.after_range()
        return data


class _GeneratedSyncClient:
    def __init__(self, obj: _GeneratedObject) -> None:
        self.obj = obj

    def head_object(self, **kwargs: Any) -> dict[str, Any]:
        return self.obj.head(**kwargs)

    def get_object(self, Range: str, IfMatch: str, **kwargs: Any) -> dict[str, Any]:
        return {"Body": io.BytesIO(self.obj.range(Range, IfMatch))}


class _GeneratedAsyncClient:
    def __init__(self, obj: _GeneratedObject) -> None:
        self.obj = obj

    async def head_object(self, **kwargs: Any) -> dict[str, Any]:
        return self.obj.head(**kwargs)

    async def get_object(
        self, Range: str, IfMatch: str, **kwargs: Any
    ) -> dict[str, Any]:
        return {"Body": _GeneratedAsyncBody(self.obj, Range, IfMatch)}


class _GeneratedAsyncBody:
    def __init__(self, obj: _GeneratedObject, range: str, if_match: str) -> None:
        self.obj = obj
        self.range = range
        self.if_match = if_match

    async def read(self) -> bytes:
        self.obj.in_flight += 1
        self.obj.max_in_flight = max(self.obj.max_in_flight, self.obj.in_flight)
        try:
            await anyio.sleep(0.001)
            return self.obj.range(self.range, self.if_match)
        finally:
            self.obj.in_flight -= 1

    def close(self) -> None:
        pass


def _traced_bytes_under(filename: str) -> int:
    """Bytes tracemalloc holds for allocations with `filename` on their stack."""
    snapshot = tracemalloc.take_snapshot().filter_traces(
        [tracemalloc.Filter(True, filename, all_frames=True)]
    )
    return sum(trace.size for trace in snapshot.traces)


@pytest.mark.parametrize("interference", [False, True])
async def test_get_file_if_match_memory_is_bounded_by_ranges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interference: bool
) -> None:
    """Memory held by the download stays bounded by its concurrent ranges.

    tracemalloc's peak counts every thread in the process, including threads
    that earlier tests left running, so the download's memory is sampled
    after each range is generated, from snapshots filtered to allocations
    made under `asyncfiles`. `interference` holds an allocation as large as
    the object on another thread, and on asyncio delays each AnyIO worker
    after it reports its result, as a busy machine can.
    """
    import inspect_ai._util.asyncfiles as asyncfiles

    chunk = 256 * 1024
    concurrency = 4
    config = TransferConfig(multipart_chunksize=chunk, max_concurrency=concurrency)
    monkeypatch.setattr(asyncfiles, "_s3_transfer_config", lambda: config)
    obj = _GeneratedObject(64 * chunk + 100)
    local = tmp_path / "out.bin"
    peak = 0

    def sample() -> None:
        nonlocal peak
        peak = max(peak, _traced_bytes_under(asyncfiles.__file__))

    obj.after_range = sample

    allocated = threading.Event()
    release = threading.Event()

    def hold_allocation() -> None:
        held = bytearray(obj.size)
        allocated.set()
        release.wait(timeout=60)
        del held

    holder = threading.Thread(target=hold_allocation)
    if interference and current_async_backend() == "asyncio":
        loop = asyncio.get_running_loop()
        loop_thread = threading.current_thread()
        call_soon_threadsafe = loop.call_soon_threadsafe

        def delayed_call_soon_threadsafe(*args: Any, **kwargs: Any) -> Any:
            handle = call_soon_threadsafe(*args, **kwargs)
            if threading.current_thread() is not loop_thread:
                time.sleep(0.1)
            return handle

        monkeypatch.setattr(loop, "call_soon_threadsafe", delayed_call_soon_threadsafe)

    async with AsyncFilesystem() as fs:
        monkeypatch.setattr(
            fs, "s3_client_async", AsyncMock(return_value=_GeneratedAsyncClient(obj))
        )
        monkeypatch.setattr(fs, "s3_client", lambda: _GeneratedSyncClient(obj))
        tracemalloc.start(10)
        try:
            if interference:
                holder.start()
                assert allocated.wait(timeout=10)
            await fs.get_file_if_match(
                f"{S3_BUCKET}/generated", str(local), "generated"
            )
        finally:
            release.set()
            if holder.is_alive():
                holder.join(timeout=10)
            tracemalloc.stop()

    assert local.stat().st_size == obj.size
    assert peak < 2 * chunk * concurrency
    if current_async_backend() == "asyncio":
        assert obj.max_in_flight == concurrency


# =============================================================================
# Tests for reads from async fsspec filesystems (gs://, az://, ...): they run on
# fsspec's own event loop without blocking the caller's
# =============================================================================

_GATE_TIMEOUT = 5.0
_GATED_URL = "gatedtest://bucket/dir/a.bin"
_PAYLOAD = bytes(range(256)) * 4


class _GatedFS(fsspec.asyn.AsyncFileSystem):
    """An async fsspec filesystem whose calls finish only once released.

    A task on the caller's event loop releases each call (`released`) or all of
    them (`release`), so a call that blocks that loop never finishes: it times
    out instead. Like adlfs, it defines `_walk` as an unrelated synchronous
    helper and implements `_find` itself.
    """

    protocol = "gatedtest"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.files = {"bucket/dir/a.bin": _PAYLOAD, "bucket/dir/sub/b.bin": b"b"}
        self.release = threading.Event()
        self.released = 0
        self.entries = 0
        self.cat_ranges: list[tuple[int | None, int | None]] = []
        self.cat_returned = threading.Event()
        self.children_pending = 0
        self.late_writes = 0
        self.backend_cancelled = False

    async def _gate(self) -> None:
        assert asyncio.get_running_loop() is self.loop
        self.entries += 1
        entry = self.entries
        deadline = time.monotonic() + _GATE_TIMEOUT
        while not (self.release.is_set() or self.released >= entry):
            if time.monotonic() > deadline:
                raise TimeoutError("caller's event loop never released the gate")
            await asyncio.sleep(0.001)

    def _walk(self, path: str, dirs: Any, files: Any) -> None:
        raise AssertionError("adlfs's `_walk` is not fsspec's async walk")

    async def _find(
        self, path: str, withdirs: bool = False, detail: bool = False, **kwargs: Any
    ) -> Any:
        path = self._strip_protocol(path)
        await self._gate()
        found = {
            key: {"name": key, "size": len(data), "type": "file"}
            for key, data in sorted(self.files.items())
            if key.startswith(f"{path}/")
        }
        return found if detail else list(found)

    async def _info(self, path: str, **kwargs: Any) -> dict[str, Any]:
        path = self._strip_protocol(path)
        await self._gate()
        if path in self.files:
            return {"name": path, "size": len(self.files[path]), "type": "file"}
        if any(key.startswith(f"{path}/") for key in self.files):
            return {"name": path, "size": 0, "type": "directory"}
        raise FileNotFoundError(path)

    async def _ls(self, path: str, detail: bool = True, **kwargs: Any) -> list[Any]:
        path = self._strip_protocol(path)
        await self._gate()
        entries: dict[str, dict[str, Any]] = {}
        for key, data in self.files.items():
            if key.startswith(f"{path}/"):
                child, _, rest = key[len(path) + 1 :].partition("/")
                name = f"{path}/{child}"
                entries[name] = {
                    "name": name,
                    "size": 0 if rest else len(data),
                    "type": "directory" if rest else "file",
                }
        if not entries:
            raise FileNotFoundError(path)
        return list(entries.values()) if detail else list(entries)

    async def _cat_file(
        self, path: str, start: int | None = None, end: int | None = None, **kwargs: Any
    ) -> bytes:
        self.cat_ranges.append((start, end))
        path = self._strip_protocol(path)
        try:
            await self._gate()
            if path.endswith("timeout.bin"):
                raise TimeoutError(path)
            if path not in self.files:
                raise FileNotFoundError(path)
            if start is not None and 0 < len(self.files[path]) <= start:
                # as gcsfs and adlfs do (HTTP 416)
                raise OSError(f"range starting at {start} is past the end of {path}")
            return self.files[path][start:end]
        except asyncio.CancelledError:
            self.backend_cancelled = True
            raise
        finally:
            self.cat_returned.set()

    async def _get_file(self, rpath: str, lpath: str, **kwargs: Any) -> None:
        path = self._strip_protocol(rpath)
        if path not in self.files:
            raise FileNotFoundError(path)
        if path.endswith("chunked.bin"):
            await self._get_file_in_chunks(self.files[path], lpath)
            return
        await self._gate()
        with open(lpath, "wb") as f:
            f.write(self.files[path])

    async def _get_file_in_chunks(self, data: bytes, lpath: str) -> None:
        """Like the Azure SDK: chunk tasks that cancelling the download leaves running."""
        with open(lpath, "wb") as f:

            async def write_chunk(offset: int) -> None:
                try:
                    await self._gate()
                    # no await between seek and write: chunks share this loop
                    f.seek(offset)
                    f.write(data[offset : offset + 256])
                except Exception:
                    self.late_writes += 1
                finally:
                    self.children_pending -= 1

            children = []
            for offset in range(0, len(data), 256):
                self.children_pending += 1
                children.append(asyncio.ensure_future(write_chunk(offset)))
            try:
                await asyncio.wait(children)
            except asyncio.CancelledError:
                self.backend_cancelled = True
                raise


@pytest.fixture
def gated_fs() -> Iterator[_GatedFS]:
    fsspec.register_implementation("gatedtest", _GatedFS, clobber=True)
    _GatedFS.clear_instance_cache()
    fs = filesystem("gatedtest://bucket").fs
    assert isinstance(fs, _GatedFS)
    yield fs
    _GatedFS.clear_instance_cache()


class _Changed(OSError):
    """`_PinnedFS`'s error for a file replaced after a reader was bound to it."""


class _PinnedFS(_GatedFS):
    """A gated filesystem that binds its own readers to one version of a file."""

    protocol = "pinnedtest"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.versions: dict[str, int] = {}

    def replace(self, path: str, data: bytes) -> None:
        self.files[path] = data
        self.versions[path] = self.versions.get(path, 1) + 1

    async def _pinned_range_reader(
        self, path: str
    ) -> tuple[int, Callable[[int, int], Coroutine[Any, Any, bytes]]]:
        path = self._strip_protocol(path)
        await self._gate()
        if path not in self.files:
            raise FileNotFoundError(path)
        version = self.versions.get(path, 1)

        async def read(start: int, end: int) -> bytes:
            data = await self._cat_file(path, start, end)
            # checked once the bytes are in hand, with no await in between
            if self.versions.get(path, 1) != version:
                raise _Changed(path)
            return data

        return len(self.files[path]), read


@pytest.fixture
def pinned_fs() -> Iterator[_PinnedFS]:
    fsspec.register_implementation("pinnedtest", _PinnedFS, clobber=True)
    _PinnedFS.clear_instance_cache()
    fs = filesystem("pinnedtest://bucket").fs
    assert isinstance(fs, _PinnedFS)
    yield fs
    _PinnedFS.clear_instance_cache()


async def _release_when_entered(fs: _GatedFS, entries: int = 1) -> None:
    while fs.entries < entries:
        await anyio.sleep(0.001)
    fs.release.set()


async def _keep_releasing(fs: _GatedFS) -> None:
    """Release each gated call once the caller's loop has run since it started."""
    while True:
        fs.released = fs.entries
        await anyio.sleep(0.001)


async def _flush_fsspec_loop(fs: _GatedFS) -> None:
    """Return once fsspec's loop has run every callback queued before this one."""
    flushed = threading.Event()
    fs.loop.call_soon_threadsafe(flushed.set)
    while not flushed.is_set():
        await anyio.sleep(0.001)


async def _settle(fs: _GatedFS) -> None:
    """Let the caller handle its cancellation and fsspec's loop act on it."""
    for _ in range(5):
        await anyio.lowlevel.checkpoint()
    # a cancelled task's next step is queued behind the cancel itself
    await _flush_fsspec_loop(fs)
    await _flush_fsspec_loop(fs)


async def _cancel_then_release(
    fs: _GatedFS, scope: anyio.CancelScope, entries: int = 1
) -> None:
    """Cancel once a backend call is in flight; release it once that has settled."""
    while fs.entries < entries:
        await anyio.sleep(0.001)
    scope.cancel()
    with anyio.CancelScope(shield=True):
        await _settle(fs)
        fs.release.set()


async def _get_file_and_read(afs: AsyncFilesystem, tmp: Path) -> bytes:
    local = tmp / "out.bin"
    await afs.get_file(_GATED_URL, str(local))
    return local.read_bytes()


def _basename(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


async def _info_fields(afs: AsyncFilesystem, tmp: Path) -> tuple[str, int, str]:
    info = await afs.info(_GATED_URL)
    return info.name, info.size, info.type


async def _iter_file_names(afs: AsyncFilesystem, recursive: bool) -> set[str]:
    base = "gatedtest://bucket/dir"
    return {_basename(f) async for f in afs.iter_files(base, recursive=recursive)}


async def _iter_file_info_names(afs: AsyncFilesystem, tmp: Path) -> set[str]:
    files = afs.iter_files("gatedtest://bucket/dir", recursive=True, detail=True)
    return {_basename(f.name) async for f in files}


async def _iter_dir_names(afs: AsyncFilesystem, recursive: bool) -> set[str]:
    base = "gatedtest://bucket/dir"
    return {d async for d in afs.iter_dirs(base, recursive=recursive)}


async def _list_dir_names(afs: AsyncFilesystem, tmp: Path) -> tuple[set[str], set[str]]:
    listing = await afs.list_dir("gatedtest://bucket/dir")
    return {_basename(f.name) for f in listing.files}, {
        _basename(d) for d in listing.dirs
    }


async def _read_file_info_data(afs: AsyncFilesystem, tmp: Path) -> bytes:
    return (await afs.read_file_info(_GATED_URL)).data


async def _read_file_suffix_fields(
    afs: AsyncFilesystem, tmp: Path
) -> tuple[bytes, int]:
    suffix = await afs.read_file_suffix(_GATED_URL, 100)
    return suffix.data, suffix.file_size


async def _read_file_bytes_drained(afs: AsyncFilesystem, tmp: Path) -> bytes:
    stream = await afs.read_file_bytes(_GATED_URL, 2, 5)
    async with stream:
        return b"".join([chunk async for chunk in stream])


async def _read_file_into_bytes(afs: AsyncFilesystem, tmp: Path) -> bytes:
    with tempfile.TemporaryFile() as dest:
        await afs.read_file_into(_GATED_URL, dest, chunk_size=100)
        dest.seek(0)
        return dest.read()


_NonBlockingCall = Callable[[AsyncFilesystem, Path], Awaitable[Any]]

_NON_BLOCKING_CASES = [
    pytest.param(lambda afs, tmp: afs.read_file(_GATED_URL), _PAYLOAD, id="read_file"),
    pytest.param(_get_file_and_read, _PAYLOAD, id="get_file"),
    pytest.param(
        _info_fields, ("gatedtest://bucket/dir/a.bin", 1024, "file"), id="info"
    ),
    pytest.param(lambda afs, tmp: afs.exists(_GATED_URL), True, id="exists"),
    pytest.param(
        lambda afs, tmp: _iter_file_names(afs, recursive=False),
        {"a.bin"},
        id="iter_files",
    ),
    pytest.param(
        lambda afs, tmp: _iter_file_names(afs, recursive=True),
        {"a.bin", "b.bin"},
        id="iter_files_recursive",
    ),
    pytest.param(
        _iter_file_info_names, {"a.bin", "b.bin"}, id="iter_files_recursive_detail"
    ),
    pytest.param(
        lambda afs, tmp: _iter_dir_names(afs, recursive=False),
        {"bucket/dir/sub/"},
        id="iter_dirs",
    ),
    pytest.param(
        lambda afs, tmp: _iter_dir_names(afs, recursive=True),
        {"bucket/dir/sub/"},
        id="iter_dirs_recursive",
    ),
    pytest.param(_list_dir_names, ({"a.bin"}, {"sub"}), id="list_dir"),
    pytest.param(_read_file_info_data, _PAYLOAD, id="read_file_info"),
    pytest.param(_read_file_bytes_drained, _PAYLOAD[2:5], id="read_file_bytes"),
    pytest.param(
        lambda afs, tmp: afs.read_file_bytes_fully(_GATED_URL, 2, 5),
        _PAYLOAD[2:5],
        id="read_file_bytes_fully",
    ),
    pytest.param(
        _read_file_suffix_fields, (_PAYLOAD[-100:], 1024), id="read_file_suffix"
    ),
    pytest.param(_read_file_into_bytes, _PAYLOAD, id="read_file_into"),
]


@pytest.mark.parametrize("call,expected", _NON_BLOCKING_CASES)
async def test_async_fsspec_reads_do_not_block_the_loop(
    gated_fs: _GatedFS, tmp_path: Path, call: _NonBlockingCall, expected: Any
) -> None:
    async with AsyncFilesystem() as afs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_keep_releasing, gated_fs)
            result = await call(afs, tmp_path)
            tg.cancel_scope.cancel()
    assert result == expected


@skip_if_trio
@pytest.mark.timeout(30, method="thread")
async def test_repeated_native_cancel_still_waits_for_the_backend(
    gated_fs: _GatedFS, tmp_path: Path
) -> None:
    gated_fs.files["bucket/dir/chunked.bin"] = _PAYLOAD
    local = tmp_path / "out.bin"
    async with AsyncFilesystem() as afs:
        task = asyncio.create_task(
            afs.get_file("gatedtest://bucket/dir/chunked.bin", str(local))
        )
        while gated_fs.entries < 1:
            await anyio.sleep(0.001)
        task.cancel()
        await _settle(gated_fs)
        # a native cancel reaches through anyio's shield
        task.cancel()
        await _settle(gated_fs)
        assert not task.done()
        assert not gated_fs.backend_cancelled
        gated_fs.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (gated_fs.children_pending, gated_fs.late_writes) == (0, 0)
    # the download finished into a temp file, which the cancellation discards
    assert list(tmp_path.iterdir()) == []


async def test_async_fsspec_reads_overlap(gated_fs: _GatedFS) -> None:
    # released only once both reads are inside the filesystem at the same time
    async with AsyncFilesystem() as afs:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_release_when_entered, gated_fs, 2)
            results = await tg_collect([lambda: afs.read_file(_GATED_URL)] * 2)
    assert results == [_PAYLOAD, _PAYLOAD]


@pytest.mark.timeout(30, method="thread")
async def test_cancelled_get_file_waits_for_backend_child_tasks(
    gated_fs: _GatedFS, tmp_path: Path
) -> None:
    gated_fs.files["bucket/dir/chunked.bin"] = _PAYLOAD
    local = tmp_path / "out.bin"
    with anyio.CancelScope() as scope:
        async with AsyncFilesystem() as afs, anyio.create_task_group() as tg:
            tg.start_soon(_cancel_then_release, gated_fs, scope)
            await afs.get_file("gatedtest://bucket/dir/chunked.bin", str(local))
    assert scope.cancelled_caught
    assert not gated_fs.backend_cancelled
    assert (gated_fs.children_pending, gated_fs.late_writes) == (0, 0)
    # the download finished into a temp file, which the cancellation discards
    assert list(tmp_path.iterdir()) == []


@pytest.mark.timeout(30, method="thread")
async def test_async_fsspec_read_completes_while_loop_makes_sync_call(
    gated_fs: _GatedFS,
) -> None:
    async def wait_for_read_task() -> None:
        # runs on fsspec's loop: returns once the read's `_cat_file` has
        # returned and its task's done callback has had a loop iteration to run
        while not gated_fs.cat_returned.is_set():
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.001)

    async def release_then_block() -> None:
        await _release_when_entered(gated_fs)
        # blocks this loop until the read task's done callback has run on
        # fsspec's loop; deadlocks if that callback waits for this loop
        fsspec.asyn.sync(gated_fs.loop, wait_for_read_task)

    async with AsyncFilesystem() as afs, anyio.create_task_group() as tg:
        tg.start_soon(release_then_block)
        assert await afs.read_file(_GATED_URL) == _PAYLOAD


async def test_async_fsspec_errors_pass_through(
    gated_fs: _GatedFS, pinned_fs: _PinnedFS
) -> None:
    gated_fs.release.set()
    pinned_fs.release.set()
    async with AsyncFilesystem() as afs:
        with pytest.raises(FileNotFoundError):
            await afs.read_file("gatedtest://bucket/missing.bin")
        with pytest.raises(fsspec.FSTimeoutError):
            await afs.read_file("gatedtest://bucket/timeout.bin")
        with pytest.raises(FileNotFoundError):
            await afs.read_file_bytes("pinnedtest://bucket/missing.bin", 0, 10)


async def test_async_fsspec_read_range_edges(gated_fs: _GatedFS) -> None:
    gated_fs.release.set()
    async with AsyncFilesystem() as afs:
        assert await afs.read_file_bytes_fully(_GATED_URL, 10, 10) == b""
        with pytest.raises(FileNotFoundError):
            await afs.read_file_bytes_fully("gatedtest://bucket/missing.bin", 0, 0)
        with pytest.raises(ValueError):
            await afs.read_file_bytes_fully(_GATED_URL, -1, None)
    # older gcsfs releases' `_cat_file` sends an unsatisfiable range for an empty one
    assert gated_fs.cat_ranges == []


_RANGE = 1024
_RANGED_URL = "pinnedtest://bucket/dir/big.bin"


@pytest.fixture
def ranged_file(pinned_fs: _PinnedFS, monkeypatch: pytest.MonkeyPatch) -> bytes:
    """A 3.5-range file on the released pinned filesystem, with `_RANGE` ranges."""
    monkeypatch.setattr(asyncfiles, "_REMOTE_RANGE_SIZE", _RANGE)
    pinned_fs.release.set()
    payload = os.urandom(3 * _RANGE + _RANGE // 2)
    pinned_fs.files["bucket/dir/big.bin"] = payload
    return payload


def _ranges(start: int, end: int) -> list[tuple[int, int]]:
    """Contiguous ranges of at most `_RANGE` bytes covering [start, end)."""
    return [(s, min(s + _RANGE, end)) for s in range(start, end, _RANGE)]


async def _drain(stream: ByteReceiveStream) -> bytes:
    async with stream:
        return b"".join([chunk async for chunk in stream])


async def test_async_remote_read_file_bytes_streams_in_ranges(
    pinned_fs: _PinnedFS, ranged_file: bytes
) -> None:
    # each backend call is released from this loop, so none of them blocks it
    pinned_fs.release.clear()
    start, end = 100, len(ranged_file)
    async with AsyncFilesystem() as afs, anyio.create_task_group() as tg:
        tg.start_soon(_keep_releasing, pinned_fs)
        data = await _drain(await afs.read_file_bytes(_RANGED_URL, start, end))
        tg.cancel_scope.cancel()
    assert data == ranged_file[start:end]
    assert pinned_fs.cat_ranges == _ranges(start, end)


async def test_async_remote_read_file_bytes_stops_fetching_when_closed(
    pinned_fs: _PinnedFS, ranged_file: bytes
) -> None:
    async with AsyncFilesystem() as afs:
        stream = await afs.read_file_bytes(_RANGED_URL, 0, len(ranged_file))
        assert await stream.receive(10) == ranged_file[:10]
        await stream.aclose()
        with pytest.raises(EndOfStream):
            await stream.receive(10)
    assert pinned_fs.cat_ranges == [(0, _RANGE)]


async def test_async_remote_read_file_bytes_fully_is_one_request(
    pinned_fs: _PinnedFS, ranged_file: bytes
) -> None:
    end = len(ranged_file)
    async with AsyncFilesystem() as afs:
        whole = await afs.read_file_bytes_fully(_RANGED_URL, 0, end)
        to_eof = await afs.read_file_bytes_fully(_RANGED_URL, 100, None)
    assert (whole, to_eof) == (ranged_file, ranged_file[100:])
    assert pinned_fs.cat_ranges == [(0, end), (100, None)]


@pytest.mark.timeout(30, method="thread")
async def test_async_remote_read_file_bytes_cancelled_receive_keeps_offset(
    pinned_fs: _PinnedFS, ranged_file: bytes
) -> None:
    start = 100
    async with AsyncFilesystem() as afs:
        stream = await afs.read_file_bytes(_RANGED_URL, start, len(ranged_file))
        pinned_fs.release.clear()
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tg:
                # wait for the range request, not the calls made so far
                tg.start_soon(
                    _cancel_then_release, pinned_fs, scope, pinned_fs.entries + 1
                )
                await stream.receive(10)
        assert scope.cancelled_caught
        # the cancelled receive's `_cat_file` ran to completion first
        assert pinned_fs.cat_returned.is_set()
        assert not pinned_fs.backend_cancelled
        assert await stream.receive(10) == ranged_file[start : start + 10]
    assert pinned_fs.cat_ranges == [(start, start + _RANGE)] * 2


@pytest.mark.parametrize("extra", [-48, 1], ids=["short", "long"])
async def test_pinned_read_of_the_wrong_length_raises(
    pinned_fs: _PinnedFS,
    ranged_file: bytes,
    monkeypatch: pytest.MonkeyPatch,
    extra: int,
) -> None:
    cat_file = pinned_fs._cat_file

    async def wrong_length(path: str, start: int, end: int) -> bytes:
        data = await cat_file(path, start, end)
        return data[:extra] if extra < 0 else data + b"!" * extra

    monkeypatch.setattr(pinned_fs, "_cat_file", wrong_length)
    async with AsyncFilesystem() as afs:
        stream = await afs.read_file_bytes(_RANGED_URL, 0, None)
        with pytest.raises(OSError, match="bytes"):
            await stream.receive(_RANGE)


@pytest.mark.parametrize("pieces_read", [0, 1], ids=["first_piece", "later_piece"])
async def test_streamed_read_stays_on_one_version(
    pinned_fs: _PinnedFS, ranged_file: bytes, pieces_read: int
) -> None:
    async with AsyncFilesystem() as afs:
        stream = await afs.read_file_bytes(_RANGED_URL, 0, None)
        if pieces_read:
            assert await stream.receive(_RANGE) == ranged_file[:_RANGE]
        pinned_fs.replace("bucket/dir/big.bin", b"x" * len(ranged_file))
        with pytest.raises(_Changed):
            await stream.receive(_RANGE)


async def test_filesystem_without_a_pinned_reader_reads_a_range_in_one_call(
    gated_fs: _GatedFS, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(asyncfiles, "_REMOTE_RANGE_SIZE", _RANGE)
    gated_fs.release.set()
    payload = os.urandom(3 * _RANGE + _RANGE // 2)
    gated_fs.files["bucket/dir/big.bin"] = payload
    url, size = "gatedtest://bucket/dir/big.bin", len(payload)
    async with AsyncFilesystem() as afs:
        assert await _drain(await afs.read_file_bytes(url, 100, size)) == payload[100:]
        assert await _drain(await afs.read_file_bytes(url, 100, None)) == payload[100:]
    assert gated_fs.cat_ranges == [(100, size), (100, None)]


async def test_unpinned_read_starting_past_the_end_raises_the_backends_error(
    gated_fs: _GatedFS,
) -> None:
    gated_fs.release.set()
    async with AsyncFilesystem() as afs:
        with pytest.raises(OSError, match="past the end"):
            await afs.read_file_bytes(_GATED_URL, len(_PAYLOAD), None)


async def test_read_file_into_copies_through_a_pinned_reader(
    pinned_fs: _PinnedFS,
) -> None:
    pinned_fs.release.set()
    dest = io.BytesIO()
    async with AsyncFilesystem() as afs:
        await afs.read_file_into("pinnedtest://bucket/dir/a.bin", dest, chunk_size=100)
    assert dest.getvalue() == _PAYLOAD
    assert pinned_fs.cat_ranges == [
        (start, min(start + 100, len(_PAYLOAD)))
        for start in range(0, len(_PAYLOAD), 100)
    ]


async def test_read_file_into_stays_on_one_version(pinned_fs: _PinnedFS) -> None:
    class ReplacingDest(io.BytesIO):
        def write(self, data: Any) -> int:
            if not self.getvalue():
                pinned_fs.replace("bucket/dir/a.bin", b"x" * len(_PAYLOAD))
            return super().write(data)

    dest = ReplacingDest()
    url = "pinnedtest://bucket/dir/a.bin"
    # each backend call is released from this loop, so none of them blocks it
    async with AsyncFilesystem() as afs, anyio.create_task_group() as tg:
        tg.start_soon(_keep_releasing, pinned_fs)
        with pytest.raises(_Changed):
            await afs.read_file_into(url, dest, chunk_size=256)
        tg.cancel_scope.cancel()
    assert dest.getvalue() == _PAYLOAD[:256]


def test_http_keeps_the_synchronous_path() -> None:
    assert not asyncfiles._is_async_remote(filesystem("https://example.com/x.eval"))


async def test_reference_keeps_the_synchronous_path(
    gated_fs: _GatedFS, monkeypatch: pytest.MonkeyPatch
) -> None:
    gated_fs.release.set()
    reference = {"fo": {"foo": [_GATED_URL]}, "fs": gated_fs}
    monkeypatch.setitem(fsspec.config.conf, "reference", reference)
    dest = io.BytesIO()
    async with AsyncFilesystem() as afs:
        await afs.read_file_into("reference://foo", dest)
    assert dest.getvalue() == _PAYLOAD


async def test_dir_over_a_sync_filesystem_keeps_the_synchronous_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "a.bin").write_bytes(_PAYLOAD)
    dir_options = {"path": str(tmp_path), "target_protocol": "file"}
    monkeypatch.setitem(fsspec.config.conf, "dir", dir_options)
    async with AsyncFilesystem() as afs:
        assert await afs.read_file("dir://a.bin") == _PAYLOAD
