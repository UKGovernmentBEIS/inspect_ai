"""Async ZIP file reader with streaming decompression support.

Supports reading individual members from large ZIP archives (including ZIP64)
stored locally or remotely (e.g., S3) using async range requests.
"""

import struct
import zlib
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from types import TracebackType

import anyio
from anyio.abc import ByteReceiveStream
from typing_extensions import Self

from inspect_ai._util.asyncfiles import AsyncFilesystem

from .compression import (
    BoundedDecompressor,
    DecompressedSizeError,
    decompress_bytes,
)
from .compression_transcoding import CompressedToUncompressedStream
from .zip_common import ZipCompressionMethod, ZipEntry

# Default chunk size for streaming compressed data (1MB)
DEFAULT_CHUNK_SIZE = 1024 * 1024

# Maximum archive comment length and minimum EOCD record size per the ZIP format
_MAX_ZIP_COMMENT_SIZE = (1 << 16) - 1
_MIN_EOCD_SIZE = 22


class ZipCrcError(ValueError):
    """A member's decompressed bytes do not match its central-directory CRC-32.

    Raised only by readers constructed with ``verify_crc=True``. Usually means
    the archive was replaced between the central-directory read and the member
    read (each is a separate range request), so the bytes came from two
    versions of the object.
    """


def _check_crc(filename: str, entry: ZipEntry, crc: int) -> None:
    if entry.crc32 is not None and crc != entry.crc32:
        raise ZipCrcError(
            f"CRC-32 mismatch for member {entry.filename} of {filename} "
            f"(expected {entry.crc32:08x}, read {crc:08x})"
        )


@dataclass
class CentralDirectoryLocation:
    """Location and raw data needed to parse the central directory."""

    offset: int
    size: int
    tail: bytes
    tail_start: int
    etag: str | None = None


@dataclass
class CentralDirectory:
    """Parsed central directory with entries and file metadata."""

    entries: list[ZipEntry]
    etag: str | None = None
    _by_name: dict[str, ZipEntry] | None = field(
        default=None, init=False, compare=False, repr=False
    )

    def entry(self, name: str) -> ZipEntry | None:
        """Look up a member entry by name in O(1).

        The name index is built lazily on first use and cached. A linear
        scan over ``entries`` per lookup is O(members) and turns a whole-log
        read (one lookup per member) into O(members**2); for logs with many
        samples that quadratic dominates read time.
        """
        if self._by_name is None:
            self._by_name = {e.filename: e for e in self.entries}
        return self._by_name.get(name)


async def _find_central_directory(
    filesystem: AsyncFilesystem, filename: str, pin_version: bool = False
) -> CentralDirectoryLocation:
    """Locate and parse the central directory metadata.

    Uses a suffix range request to avoid a separate HEAD for the file size.
    With ``pin_version``, a further read (the ZIP64 end record) is pinned to
    the suffix response's ETag.

    Returns:
        CentralDirectoryLocation with offset, size, tail data, and etag.

    Raises:
        ValueError: If EOCD signature not found or ZIP64 structure is corrupt
    """
    suffix = await filesystem.read_file_suffix(
        filename, _MAX_ZIP_COMMENT_SIZE + _MIN_EOCD_SIZE
    )
    tail = suffix.data
    tail_start = suffix.file_size - len(tail)

    # Like stdlib zipfile, first check for a comment-less EOCD ending the file:
    # its own fields can contain the signature (e.g. 0x4B50 entries followed by
    # a central directory size ending 0x0605), so a search would find that
    # instead. Otherwise take the last signature, and reject a truncated record
    # rather than falling back to an earlier match.
    eocd_sig = b"PK\x05\x06"
    idx = len(tail) - _MIN_EOCD_SIZE
    if idx < 0 or tail[idx : idx + 4] != eocd_sig or tail[-2:] != b"\x00\x00":
        idx = tail.rfind(eocd_sig)
    if idx == -1 or idx + _MIN_EOCD_SIZE > len(tail):
        raise ValueError("EOCD not found")

    # Parse 32-bit EOCD fields
    (
        disk_no,
        cd_start_disk,
        num_entries_disk,
        num_entries_total,
        cd_size_32,
        cd_offset_32,
        _comment_len,
    ) = struct.unpack_from("<HHHHIIH", tail, idx + 4)

    cd_offset = cd_offset_32
    cd_size = cd_size_32

    # Only look for ZIP64 structures when the standard EOCD has overflow
    # sentinel values. Searching unconditionally can match the PK\x06\x07
    # signature inside compressed entry data, causing false positives.
    needs_zip64 = (
        disk_no == 0xFFFF
        or cd_start_disk == 0xFFFF
        or num_entries_disk == 0xFFFF
        or num_entries_total == 0xFFFF
        or cd_size_32 == 0xFFFFFFFF
        or cd_offset_32 == 0xFFFFFFFF
    )

    if needs_zip64:
        # The ZIP64 EOCD Locator is exactly 20 bytes and per the spec
        # appears immediately before the standard EOCD record. Without it the
        # sentinels are real values (e.g. stdlib writes 65535 entries as a
        # plain EOCD), so, like stdlib, look only there.
        loc_idx = idx - 20
        if loc_idx >= 0 and tail[loc_idx : loc_idx + 4] == b"PK\x06\x07":
            # Parse ZIP64 EOCD locator to get EOCD64 offset
            fields = struct.unpack_from("<IQI", tail, loc_idx + 4)
            eocd64_offset = fields[1]

            # Sanity check: offset must be within the file
            file_size = tail_start + len(tail)
            if eocd64_offset >= file_size:
                raise ValueError("Corrupt ZIP64 structure")

            # Read ZIP64 EOCD (reuse tail if possible)
            if eocd64_offset >= tail_start:
                rel = eocd64_offset - tail_start
                eocd64_data = tail[rel : rel + 56]
            else:
                eocd64_data = await filesystem.read_file_bytes_fully(
                    filename,
                    eocd64_offset,
                    eocd64_offset + 56,
                    if_match=suffix.etag if pin_version else None,
                )

            # Verify ZIP64 EOCD signature
            eocd64_sig = b"PK\x06\x06"
            if not eocd64_data.startswith(eocd64_sig):
                raise ValueError("Corrupt ZIP64 structure")

            # Parse ZIP64 central directory size and offset
            cd_size, cd_offset = struct.unpack_from("<QQ", eocd64_data, 40)

    return CentralDirectoryLocation(cd_offset, cd_size, tail, tail_start, suffix.etag)


async def _parse_central_directory(
    filesystem: AsyncFilesystem, filename: str, pin_version: bool = False
) -> CentralDirectory:
    """Parse the central directory and return all entries.

    With ``pin_version``, every read after the suffix read is pinned to the
    suffix response's ETag (S3), so the returned etag describes all of the
    central directory's bytes.

    Returns:
        CentralDirectory with entries and etag.

    Raises:
        ValueError: If the EOCD or central directory is missing or corrupt.
        ObjectChangedError: with ``pin_version``, the object was replaced
            between the suffix read and a later read.
    """
    cd_loc = await _find_central_directory(filesystem, filename, pin_version)

    # Reuse the tail buffer if the central directory falls within it
    if cd_loc.offset >= cd_loc.tail_start:
        rel = cd_loc.offset - cd_loc.tail_start
        buf = cd_loc.tail[rel : rel + cd_loc.size]
    else:
        buf = await filesystem.read_file_bytes_fully(
            filename,
            cd_loc.offset,
            cd_loc.offset + cd_loc.size,
            if_match=cd_loc.etag if pin_version else None,
        )

    entries = []
    pos = 0
    sig = b"PK\x01\x02"

    # Like stdlib zipfile, a valid header must start wherever the declared size
    # says one does. A mismatch usually means the EOCD found isn't this
    # archive's (e.g. a truncated file whose last signature is inside an
    # earlier member name or comment).
    while pos < cd_loc.size:
        if pos + 46 > len(buf):
            raise ValueError("Truncated central directory")
        if buf[pos : pos + 4] != sig:
            raise ValueError("Bad signature in central directory")

        # Parse central directory file header (46 bytes)
        (
            _ver_made,
            _ver_needed,
            _flags,
            method,
            _time,
            _date,
            crc,
            compressed_size,
            uncompressed_size,
            name_len,
            extra_len,
            comment_len,
            _disk,
            _int_attr,
            _ext_attr,
            local_header_off,
        ) = struct.unpack_from("<HHHHHHIIIHHHHHII", buf, pos + 4)

        # Extract filename
        name_start = pos + 46
        name = buf[name_start : name_start + name_len].decode("utf-8")

        # Extract extra field
        extra_start = name_start + name_len
        extra = buf[extra_start : extra_start + extra_len]

        # Handle ZIP64 extra fields (0x0001)
        if (
            compressed_size == 0xFFFFFFFF
            or uncompressed_size == 0xFFFFFFFF
            or local_header_off == 0xFFFFFFFF
        ):
            i = 0
            while i + 4 <= len(extra):
                header_id, data_size = struct.unpack_from("<HH", extra, i)
                i += 4
                if header_id == 0x0001:  # ZIP64 extended information
                    # Parse available 64-bit fields in order
                    num_fields = data_size // 8
                    if num_fields > 0:
                        fields = struct.unpack_from(f"<{num_fields}Q", extra, i)
                        field_idx = 0
                        if uncompressed_size == 0xFFFFFFFF and field_idx < len(fields):
                            uncompressed_size = fields[field_idx]
                            field_idx += 1
                        if compressed_size == 0xFFFFFFFF and field_idx < len(fields):
                            compressed_size = fields[field_idx]
                            field_idx += 1
                        if local_header_off == 0xFFFFFFFF and field_idx < len(fields):
                            local_header_off = fields[field_idx]
                    break
                i += data_size

        entries.append(
            ZipEntry(
                name,
                method,
                compressed_size,
                uncompressed_size,
                local_header_off,
                crc,
            )
        )
        pos += 46 + name_len + extra_len + comment_len

    return CentralDirectory(entries, cd_loc.etag)


class _ZipMemberChunks(AsyncGenerator[bytes, None]):
    """One iteration over a member's data.

    A class with the async generator interface, not an async generator
    function, so that each `__anext__` is a plain coroutine. ijson's C parser
    strands the read it is awaiting when its task is cancelled: the read is
    never resumed, only closed once the parser is freed. Before Python 3.13
    that close does not reach an async generator (python/cpython#117714): it
    stays suspended, holding the read's worker thread limiter token, so the
    close in `_ZipMemberBytes.__aexit__` fails. A coroutine is unwound on
    every version.
    """

    def __init__(self, member: "_ZipMemberBytes") -> None:
        self._member = member
        self._stream: CompressedToUncompressedStream | ByteReceiveStream | None = None
        self._crc = 0
        self._running = False
        self._finished = False

    async def asend(self, value: None) -> bytes:
        if self._running:
            raise RuntimeError("anext(): zip member iteration is already running")
        if self._finished:
            raise StopAsyncIteration
        self._running = True
        try:
            return await self._read()
        except BaseException:
            # as for a generator, an iteration that raises is over
            self._finished = True
            raise
        finally:
            self._running = False

    async def _read(self) -> bytes:
        member = self._member
        if self._stream is None:
            byte_stream = await member._filesystem.read_file_bytes(
                member._filename, member._offset, member._end
            )
            self._stream = (
                byte_stream
                if member._raw or member._method == ZipCompressionMethod.STORED
                else CompressedToUncompressedStream(byte_stream, member._method)
            )
            member._active_streams.add(self._stream)
        try:
            chunk = await self._stream.__anext__()
        except StopAsyncIteration:
            pass
        else:
            if member._verify is not None:
                self._crc = zlib.crc32(chunk, self._crc)
            return chunk
        # Close only here, on normal exhaustion, and never from a `finally`:
        # when a stranded read is closed, GeneratorExit lands at an await
        # above, and a close awaited there raises "coroutine ignored
        # GeneratorExit", leaking the stream. __aexit__ owns every other exit.
        # Shielded: a decompressing stream's close cannot be retried, so
        # __aexit__ could not finish one that a cancelled scope abandoned.
        with anyio.CancelScope(shield=True):
            await self._stream.aclose()
        member._active_streams.discard(self._stream)
        # as a finished generator drops its frame: a source may hold the
        # whole member, and a caller may hold this iteration after its end
        self._stream = None
        # reached only when the stream was consumed to its end: a stream
        # closed early is never treated as verified
        if member._verify is not None:
            _check_crc(member._filename, member._verify, self._crc)
        raise StopAsyncIteration

    async def athrow(
        self,
        typ: type[BaseException] | BaseException,
        val: object = None,
        tb: TracebackType | None = None,
        /,
    ) -> bytes:
        # nothing to unwind: the stream stays registered for __aexit__
        self._finished = True
        if isinstance(val, BaseException):
            raise val.with_traceback(tb)
        raise typ


class _ZipMemberBytes:
    """AsyncIterable + AsyncContextManager for zip member data.

    Each iteration creates a fresh decompression stream, enabling re-reads:

        async with await zip_reader.open_member("file.json") as member:
            async for chunk in member:  # first read
                process(chunk)

            async for chunk in member:  # second read (e.g., retry on error)
                process_differently(chunk)

    Must be used as an async context manager: an iteration abandoned before
    exhaustion releases its stream at context exit, not when the loop ends.
    """

    def __init__(
        self,
        filesystem: AsyncFilesystem,
        filename: str,
        range_and_method: tuple[int, int, ZipCompressionMethod],
        *,
        raw: bool = False,
        verify: ZipEntry | None = None,
    ):
        self._filesystem = filesystem
        self._filename = filename
        self._offset, self._end, self._method = range_and_method
        self._raw = raw
        # entry whose CRC-32 the decompressed stream is checked against once
        # fully consumed (never for raw reads, whose bytes are compressed)
        self._verify = None if raw else verify
        self._active_streams: set[
            CompressedToUncompressedStream | ByteReceiveStream
        ] = set()

    def __aiter__(self) -> AsyncGenerator[bytes, None]:
        return _ZipMemberChunks(self)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        error: Exception | None = None
        for stream in list(self._active_streams):
            # Shielded: a close that yields to a cancelled scope would be
            # abandoned mid-flight, and a decompressing stream cannot be
            # closed twice (its aclose() marks itself done before awaiting),
            # so its file would be left to the finalizer. Untrack only once
            # the close lands.
            with anyio.CancelScope(shield=True):
                try:
                    await stream.aclose()
                    self._active_streams.discard(stream)
                except Exception as ex:
                    error = error if error is not None else ex
        if error is not None:
            raise error


class AsyncZipReader:
    """Async ZIP reader that supports streaming decompression of individual members.

    This reader minimizes data transfer by using range requests to read only
    the necessary portions of the ZIP file (central directory + requested member).
    Supports ZIP64 archives and streams decompressed data incrementally.

    For example:

        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, "s3://bucket/large-archive.zip")
            async with await reader.open_member("trajectory_001.json") as iterable:
                async for chunk in iterable:
                    process(chunk)
    """

    def __init__(
        self,
        filesystem: AsyncFilesystem,
        filename: str,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        *,
        verify_crc: bool = False,
        pin_version: bool = False,
        central_directory: CentralDirectory | None = None,
    ):
        """Initialize the async ZIP reader.

        Args:
            filesystem: AsyncFilesystem instance for reading files
            filename: Path or URL to ZIP file (local path or s3:// URL)
            chunk_size: Size of chunks for streaming compressed data
            verify_crc: Check every decompressed member read (whole, or a
                stream consumed to its end) against the central directory's
                CRC-32, raising :class:`ZipCrcError` on a mismatch.
            pin_version: Pin the central directory's reads after the suffix
                read (a ZIP64 end record, or a central directory larger than
                the suffix) to the suffix response's ETag (S3), so
                :attr:`etag` describes every byte of the central directory;
                a replacement in between raises ``ObjectChangedError``.
            central_directory: A central directory already parsed from this
                file, used instead of reading it again.

        Raises:
            ValueError: If filename is empty or None
        """
        if not filename:
            raise ValueError("filename must not be empty")
        self._filesystem = filesystem
        self._filename = filename
        self._chunk_size = chunk_size
        self._verify_crc = verify_crc
        self._pin_version = pin_version
        self._central_directory: CentralDirectory | None = central_directory
        self._lock = anyio.Lock()

    @property
    def etag(self) -> str | None:
        """ETag from the S3 response used to read the central directory."""
        cd = self._central_directory
        return cd.etag if cd is not None else None

    async def entries(self) -> CentralDirectory:
        """Load and cache the central directory."""
        if self._central_directory is None:
            async with self._lock:
                if self._central_directory is None:
                    self._central_directory = await _parse_central_directory(
                        self._filesystem, self._filename, self._pin_version
                    )
        return self._central_directory

    async def get_member_entry(self, member_name: str) -> ZipEntry:
        cd = await self.entries()
        entry = cd.entry(member_name)
        if entry is None:
            raise KeyError(member_name)
        return entry

    async def open_member_raw(self, member: str | ZipEntry) -> _ZipMemberBytes:
        """Open a ZIP member for streaming its raw (likely compressed) bytes.

        Unlike open_member(), this does NOT decompress the data. Use this when
        you want to pass through the raw bytes (e.g., for HTTP streaming with
        Content-Encoding: deflate).

        Returns a "cold" iterable - the stream is not opened until iteration.
        Must be used as an async context manager, as for open_member(): an
        iteration abandoned before exhaustion is closed at context exit.

        Args:
            member: Name or ZipEntry of the member file within the archive

        Returns:
            _ZipMemberBytes that yields raw bytes (may be compressed)
        """
        return _ZipMemberBytes(
            self._filesystem,
            self._filename,
            await self._get_member_range_and_method(member),
            raw=True,
        )

    async def open_member(self, member: str | ZipEntry) -> _ZipMemberBytes:
        """Open a ZIP member and stream its decompressed contents.

        Must be used as an async context manager to ensure proper cleanup.
        Can be re-iterated within the same context manager scope.

        Args:
            member: Name or ZipEntry of the member file within the archive

        Returns:
            AsyncIterable of decompressed data chunks

        Raises:
            KeyError: If member_name not found in archive
            NotImplementedError: If compression method is not supported

        Example:
            async with await zip_reader.open_member("file.json") as stream:
                async for chunk in stream:
                    process(chunk)
        """
        entry = (
            member
            if isinstance(member, ZipEntry)
            else await self.get_member_entry(member)
        )
        return _ZipMemberBytes(
            self._filesystem,
            self._filename,
            await self._get_member_range_and_method(entry),
            verify=entry if self._verify_crc else None,
        )

    async def read_member_fully(
        self, member: str | ZipEntry, max_size: int | None = None
    ) -> bytes:
        """Read a member's decompressed content fully into memory.

        Reads the local file header and compressed data in a single request,
        then decompresses. More efficient than ``open_member`` for small members
        because it avoids a separate request for the local file header.

        Args:
            member: Name or ZipEntry of the member file within the archive
            max_size: Maximum decompressed size in bytes. The size the archive
                declares is checked before anything is read, and decompression
                stops once the output passes the limit (the declared size is
                not trusted).

        Returns:
            Decompressed member content as bytes

        Raises:
            DecompressedSizeError: The member is larger than `max_size`.
        """
        entry = (
            member
            if isinstance(member, ZipEntry)
            else await self.get_member_entry(member)
        )
        if max_size is not None:
            if entry.uncompressed_size > max_size:
                raise DecompressedSizeError(max_size)
            data = await self._read_member_bounded(entry, max_size)
            if self._verify_crc:
                _check_crc(self._filename, entry, zlib.crc32(data))
            return data

        # Estimate variable header size from central directory filename
        # plus generous padding for the extra field
        name_len_estimate = len(entry.filename.encode("utf-8"))
        variable_header_padding = name_len_estimate + 256

        # Read local header + compressed data in one request
        read_start = entry.local_header_offset
        read_end = read_start + 30 + variable_header_padding + entry.compressed_size
        buf = await self._filesystem.read_file_bytes_fully(
            self._filename, read_start, read_end
        )

        # Parse local header to find exact data offset
        _, _, _, _, _, _, _, _, _, name_len, extra_len = struct.unpack_from(
            "<4sHHHHHIIIHH", buf
        )
        data_start = 30 + name_len + extra_len

        if data_start + entry.compressed_size <= len(buf):
            compressed_data = buf[data_start : data_start + entry.compressed_size]
        else:
            # Variable header was larger than estimated; fall back to separate read
            abs_data_start = read_start + data_start
            compressed_data = await self._filesystem.read_file_bytes_fully(
                self._filename,
                abs_data_start,
                abs_data_start + entry.compressed_size,
            )

        data = decompress_bytes(compressed_data, entry.compression_method)
        if self._verify_crc:
            _check_crc(self._filename, entry, zlib.crc32(data))
        return data

    async def _read_member_bounded(self, entry: ZipEntry, max_size: int) -> bytes:
        """Read a member, holding no more than a chunk of its compressed data.

        The compressed size comes from the archive, so the data is read in
        requests of at most `chunk_size` bytes and decompressed as it arrives.
        Reading stops once the output passes `max_size`. A member that fits in
        one chunk (as headers do) is still read in a single request.
        """
        decompressor = BoundedDecompressor(entry.compression_method, max_size)

        # local header, with padding for its file name and extra field, and
        # the first chunk of data
        padding = len(entry.filename.encode("utf-8")) + 256
        remaining = entry.compressed_size
        read_start = entry.local_header_offset
        buf = await self._filesystem.read_file_bytes_fully(
            self._filename,
            read_start,
            read_start + 30 + padding + min(remaining, self._chunk_size),
        )
        _, _, _, _, _, _, _, _, _, name_len, extra_len = struct.unpack_from(
            "<4sHHHHHIIIHH", buf
        )
        data_start = 30 + name_len + extra_len
        position = read_start + data_start
        # (an extra field longer than the padding leaves no data in `buf`)
        chunk = buf[data_start : data_start + remaining]
        del buf

        while True:
            decompressor.write(chunk)
            position += len(chunk)
            remaining -= len(chunk)
            if remaining <= 0:
                break
            chunk = await self._filesystem.read_file_bytes_fully(
                self._filename,
                position,
                position + min(remaining, self._chunk_size),
            )
            if not chunk:
                # the file ends before the member does
                break
        return decompressor.finish()

    async def _get_member_range_and_method(
        self, member: str | ZipEntry
    ) -> tuple[int, int, ZipCompressionMethod]:
        entry = (
            member
            if isinstance(member, ZipEntry)
            else await self.get_member_entry(member)
        )

        # Read local file header to determine actual data offset
        local_header = await self._filesystem.read_file_bytes_fully(
            self._filename,
            entry.local_header_offset,
            entry.local_header_offset + 30,
        )
        _, _, _, _, _, _, _, _, _, name_len, extra_len = struct.unpack_from(
            "<4sHHHHHIIIHH", local_header
        )

        data_offset = entry.local_header_offset + 30 + name_len + extra_len
        data_end = data_offset + entry.compressed_size
        return (data_offset, data_end, entry.compression_method)
