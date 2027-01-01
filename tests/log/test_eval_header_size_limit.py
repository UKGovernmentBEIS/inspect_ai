"""Reading a log's header refuses a header that expands past the size limit.

Headers are read whole into memory, so without a limit a small crafted
`.eval` file could exhaust memory when it is opened or listed.
"""

import os
import struct
import tracemalloc
import zlib
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import pytest
import zstandard

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.compression import DecompressedSizeError, decompress_bytes
from inspect_ai._util.zip_common import ZipCompressionMethod
from inspect_ai._util.zipfile import read_zip_member_bounded, zipfile_compress_kwargs
from inspect_ai.log import EvalConfig, EvalDataset, EvalPlan, EvalSpec, read_eval_log
from inspect_ai.log._recorders.eval import MAX_HEADER_SIZE_ENV, LogStart

MIB = 1024 * 1024

_ZSTD_MEMBER: dict[str, Any] = {
    "compress_type": zipfile_compress_kwargs["compression"],
    "compresslevel": zipfile_compress_kwargs["compresslevel"],
}


def _write_log(path: Path, member: str, padding_mib: int) -> Path:
    with ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=9) as zip:
        with zip.open(member, "w") as f:
            f.write(b'{"padding":"')
            for _ in range(padding_mib):
                f.write(b"A" * MIB)
            f.write(b'"}')
    return path


@pytest.mark.parametrize("member", ["header.json", "_journal/start.json"])
@pytest.mark.parametrize("source", ["path", "stream"])
def test_oversized_header_is_refused_without_being_read_into_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str, source: str
) -> None:
    monkeypatch.setenv(MAX_HEADER_SIZE_ENV, str(MIB))
    log_file = _write_log(tmp_path / "bomb.eval", member, 32)
    assert log_file.stat().st_size < MIB

    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match=MAX_HEADER_SIZE_ENV):
            if source == "path":
                read_eval_log(str(log_file), header_only=True)
            else:
                with open(log_file, "rb") as f:
                    read_eval_log(f, header_only=True)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    # the 32 MiB header was never expanded
    assert peak < 16 * MIB


def test_header_within_limit_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # under the limit the header is read (and here fails validation as a log)
    monkeypatch.setenv(MAX_HEADER_SIZE_ENV, str(4 * MIB))
    log_file = _write_log(tmp_path / "small.eval", "header.json", 1)

    with pytest.raises(ValueError) as ex:
        read_eval_log(str(log_file), header_only=True)

    assert MAX_HEADER_SIZE_ENV not in str(ex.value)


@pytest.mark.parametrize("value", ["0", "-1", "big"])
def test_invalid_limit_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(MAX_HEADER_SIZE_ENV, value)
    log_file = _write_log(tmp_path / "small.eval", "header.json", 1)

    with pytest.raises(ValueError, match="must be a positive number of bytes"):
        read_eval_log(str(log_file), header_only=True)


def _deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    return compressor.compress(data) + compressor.flush()


@pytest.mark.parametrize(
    "method,compress",
    [
        (ZipCompressionMethod.STORED, lambda data: data),
        (ZipCompressionMethod.DEFLATE, _deflate),
        (ZipCompressionMethod.ZSTD, zstandard.ZstdCompressor().compress),
    ],
)
def test_decompress_bytes_max_size(method: ZipCompressionMethod, compress: Any) -> None:
    data = b"A" * (2 * MIB)
    compressed = compress(data)

    assert decompress_bytes(compressed, method) == data
    assert decompress_bytes(compressed, method, max_size=len(data)) == data
    with pytest.raises(DecompressedSizeError):
        decompress_bytes(compressed, method, max_size=len(data) - 1)


def test_decompress_bytes_max_size_refuses_incomplete_deflate() -> None:
    truncated = _deflate(b"A" * MIB)[:-4]
    with pytest.raises(zlib.error):
        decompress_bytes(truncated, ZipCompressionMethod.DEFLATE)
    with pytest.raises(zlib.error):
        decompress_bytes(truncated, ZipCompressionMethod.DEFLATE, max_size=2 * MIB)


def test_declared_size_is_not_trusted(tmp_path: Path) -> None:
    # a member whose central directory understates its size is still bounded
    from inspect_ai._util.zip_common import ZipEntry

    data = _deflate(b"A" * (8 * MIB))
    entry = ZipEntry(
        filename="header.json",
        compression_method=ZipCompressionMethod.DEFLATE,
        compressed_size=len(data),
        uncompressed_size=10,
        local_header_offset=0,
    )
    assert entry.uncompressed_size < MIB
    with pytest.raises(DecompressedSizeError):
        decompress_bytes(data, entry.compression_method, max_size=MIB)


def test_stored_log_header_over_limit_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_HEADER_SIZE_ENV, "1024")
    log_file = tmp_path / "stored.eval"
    with ZipFile(log_file, "w", compression=ZIP_STORED) as zip:
        zip.writestr("header.json", b'{"padding":"' + b"A" * 4096 + b'"}')

    with pytest.raises(ValueError, match=MAX_HEADER_SIZE_ENV):
        read_eval_log(str(log_file), header_only=True)


_START_JSON = LogStart(
    version=2,
    eval=EvalSpec(
        created="2026-01-01T00:00:00+00:00",
        task="task",
        dataset=EvalDataset(),
        model="mockllm/model",
        config=EvalConfig(),
    ),
    plan=EvalPlan(),
).model_dump_json(exclude_none=True)


def _declare(
    path: Path, member: str, crc: int, compress_size: int, file_size: int
) -> None:
    """Rewrite the CRC and sizes the archive declares for `member`."""
    raw = bytearray(path.read_bytes())
    with ZipFile(path) as zip:
        info = zip.getinfo(member)
    declared = struct.pack("<LLL", crc, compress_size, file_size)
    # local file header: crc, compressed size, size are at offset 14
    raw[info.header_offset + 14 : info.header_offset + 26] = declared
    # central directory header: the same three fields are at offset 16
    central = raw.rindex(b"PK\x01\x02", 0, raw.rindex(member.encode()))
    raw[central + 16 : central + 28] = declared
    path.write_bytes(bytes(raw))


def _understate_size(path: Path, member: str, prefix: bytes) -> None:
    """Rewrite `member`'s declared size and CRC to those of a prefix of it."""
    with ZipFile(path) as zip:
        compress_size = zip.getinfo(member).compress_size
    _declare(path, member, zlib.crc32(prefix), compress_size, len(prefix))


class _SmallReadsOnly(BytesIO):
    """A stream that refuses a request to read more than 2 MiB at once."""

    def read(self, size: int | None = -1, /) -> bytes:
        if size is not None and size > 2 * MIB:
            raise AssertionError(f"read of {size:,} bytes requested")
        return super().read(size)


_HEADER_MEMBERS = [
    "header.json",
    "_journal/start.json",
    "_journal/config_updates/1.json",
]


@pytest.mark.parametrize("member", _HEADER_MEMBERS)
@pytest.mark.parametrize("compression", [ZIP_STORED, ZIP_DEFLATED, "zstd"])
@pytest.mark.parametrize("header_only", [True, False])
def test_header_that_overstates_its_compressed_size_is_refused_before_it_is_read(
    tmp_path: Path, member: str, compression: Any, header_only: bool
) -> None:
    # the archive declares 1 GiB of compressed data for a member of a few bytes
    log_file = tmp_path / "overstated.eval"
    data = b"{}"
    kwargs = _ZSTD_MEMBER if compression == "zstd" else {"compress_type": compression}
    with ZipFile(log_file, "w") as zip:
        if member.startswith("_journal/config_updates"):
            zip.writestr("_journal/start.json", _START_JSON)
        zip.writestr(member, data, **kwargs)
    _declare(log_file, member, zlib.crc32(data), 1024 * MIB, len(data))

    with pytest.raises(BadZipFile):
        read_eval_log(_SmallReadsOnly(log_file.read_bytes()), header_only=header_only)


@pytest.mark.parametrize("compression", [ZIP_STORED, ZIP_DEFLATED, "zstd"])
def test_header_is_read_from_a_stream_in_small_reads(
    tmp_path: Path, compression: Any
) -> None:
    # a 16 MiB header that barely compresses is read without one large read
    kwargs = _ZSTD_MEMBER if compression == "zstd" else {"compress_type": compression}
    data = b'{"padding":"' + os.urandom(8 * MIB).hex().encode() + b'"}'
    path = tmp_path / "members.zip"
    with ZipFile(path, "w") as zip:
        zip.writestr("header.json", data, **kwargs)

    with ZipFile(_SmallReadsOnly(path.read_bytes())) as zip:
        assert zip.getinfo("header.json").compress_size > 4 * MIB
        assert read_zip_member_bounded(zip, "header.json", 32 * MIB) == data
        with pytest.raises(DecompressedSizeError):
            read_zip_member_bounded(zip, "header.json", len(data) - 1)


@pytest.mark.parametrize("member", _HEADER_MEMBERS)
@pytest.mark.parametrize("source", ["path", "stream"])
def test_zstd_header_that_understates_its_size_is_not_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str, source: str
) -> None:
    # the archive declares the size and CRC of a short valid JSON prefix of a
    # member that expands to 32 MiB
    monkeypatch.setenv(MAX_HEADER_SIZE_ENV, str(MIB))
    log_file = tmp_path / "bomb.eval"
    prefix = b"{}"
    with ZipFile(log_file, "w", **zipfile_compress_kwargs) as zip:
        if member.startswith("_journal/config_updates"):
            zip.writestr("_journal/start.json", _START_JSON)
        zip.writestr(member, prefix + b" " * (32 * MIB))
    _understate_size(log_file, member, prefix)
    assert log_file.stat().st_size < 64 * 1024
    with ZipFile(log_file) as zip:
        assert zip.getinfo(member).file_size == len(prefix)

    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match=MAX_HEADER_SIZE_ENV):
            if source == "path":
                read_eval_log(str(log_file), header_only=True)
            else:
                with open(log_file, "rb") as f:
                    read_eval_log(f, header_only=True)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 16 * MIB


def test_bounded_member_read_returns_a_member_within_the_limit(
    tmp_path: Path,
) -> None:
    data = b'{"padding":"' + b"A" * MIB + b'"}'
    path = tmp_path / "members.zip"
    with ZipFile(path, "w") as zip:
        zip.writestr("stored.json", data, compress_type=ZIP_STORED)
        zip.writestr("deflate.json", data, compress_type=ZIP_DEFLATED)
        zip.writestr("zstd.json", data, **_ZSTD_MEMBER)

    with ZipFile(path) as zip:
        for name in zip.namelist():
            assert read_zip_member_bounded(zip, name, len(data)) == data
            with pytest.raises(DecompressedSizeError):
                read_zip_member_bounded(zip, name, len(data) - 1)
            # other reads of the archive are unaffected
            assert zip.read(name) == data


def test_bounded_member_read_refuses_data_that_does_not_match_its_crc(
    tmp_path: Path,
) -> None:
    path = tmp_path / "members.zip"
    with ZipFile(path, "w", compression=ZIP_STORED) as zip:
        zip.writestr("header.json", b'{"a": 1}')
    raw = path.read_bytes().replace(b'{"a": 1}', b'{"a": 2}', 1)
    path.write_bytes(raw)

    with ZipFile(path) as zip:
        with pytest.raises(BadZipFile):
            read_zip_member_bounded(zip, "header.json", MIB)


def test_multi_frame_zstd_is_read_whole_within_the_limit() -> None:
    compressor = zstandard.ZstdCompressor()
    frames = compressor.compress(b"A" * MIB) + compressor.compress(b"B" * MIB)

    data = decompress_bytes(frames, ZipCompressionMethod.ZSTD, max_size=2 * MIB)

    assert data == b"A" * MIB + b"B" * MIB
    with pytest.raises(DecompressedSizeError):
        decompress_bytes(frames, ZipCompressionMethod.ZSTD, max_size=2 * MIB - 1)


class _RecordingFilesystem(AsyncFilesystem):
    """Records the size of each byte range read."""

    def __init__(self) -> None:
        super().__init__()
        self.read_sizes: list[int] = []

    async def read_file_bytes_fully(
        self,
        filename: str,
        start: int,
        end: int | None,
        *,
        if_match: str | None = None,
    ) -> bytes:
        assert end is not None
        self.read_sizes.append(end - start)
        return await super().read_file_bytes_fully(
            filename, start, end, if_match=if_match
        )


def _zip_kwargs(compression: Any) -> dict[str, Any]:
    return _ZSTD_MEMBER if compression == "zstd" else {"compress_type": compression}


@pytest.mark.parametrize("compression", [ZIP_STORED, ZIP_DEFLATED, "zstd"])
@pytest.mark.parametrize("long_extra_field", [False, True])
async def test_async_bounded_read_takes_the_compressed_data_in_chunks(
    tmp_path: Path, compression: Any, long_extra_field: bool
) -> None:
    # a 16 MiB member that barely compresses, so its compressed data is large
    data = b'{"padding":"' + os.urandom(8 * MIB).hex().encode() + b'"}'
    path = tmp_path / "members.zip"
    with ZipFile(path, "w") as zip:
        info = ZipInfo("header.json")
        info.compress_type = _zip_kwargs(compression)["compress_type"]
        if long_extra_field:
            # longer than the padding the first read allows for a local header
            info.extra = struct.pack("<HH", 0xCAFE, 1000) + b"\0" * 1000
        zip.writestr(info, data)

    fs = _RecordingFilesystem()
    async with fs:
        reader = AsyncZipReader(fs, str(path), verify_crc=True)
        entry = await reader.get_member_entry("header.json")
        assert entry.compressed_size > 4 * MIB

        fs.read_sizes.clear()
        assert await reader.read_member_fully(entry, 32 * MIB) == data
        assert max(fs.read_sizes) < 2 * MIB

        # a declared size over the limit is refused without reading the member
        fs.read_sizes.clear()
        with pytest.raises(DecompressedSizeError):
            await reader.read_member_fully(entry, len(data) - 1)
        assert fs.read_sizes == []

    # when the archive understates the size, reading stops once the output
    # passes the limit
    with ZipFile(path) as zip:
        compress_size = zip.getinfo("header.json").compress_size
    _declare(path, "header.json", zlib.crc32(b"{}"), compress_size, 2)
    fs = _RecordingFilesystem()
    async with fs:
        reader = AsyncZipReader(fs, str(path))
        entry = await reader.get_member_entry("header.json")
        assert entry.uncompressed_size == 2
        fs.read_sizes.clear()
        with pytest.raises(DecompressedSizeError):
            await reader.read_member_fully(entry, 2 * MIB)
        assert max(fs.read_sizes) < 2 * MIB
        assert sum(fs.read_sizes) < 6 * MIB


async def test_async_bounded_read_of_a_small_member_is_one_request(
    tmp_path: Path,
) -> None:
    path = tmp_path / "members.zip"
    with ZipFile(path, "w", **zipfile_compress_kwargs) as zip:
        zip.writestr("header.json", b'{"a": 1}')

    fs = _RecordingFilesystem()
    async with fs:
        reader = AsyncZipReader(fs, str(path))
        entry = await reader.get_member_entry("header.json")
        fs.read_sizes.clear()
        assert await reader.read_member_fully(entry, MIB) == b'{"a": 1}'
        assert len(fs.read_sizes) == 1


@pytest.mark.parametrize("member", _HEADER_MEMBERS)
def test_path_read_of_a_header_declaring_huge_compressed_data_reads_in_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    # the header's declared compressed data runs over 24 MiB of other members
    monkeypatch.setenv(MAX_HEADER_SIZE_ENV, str(MIB))
    log_file = tmp_path / "overstated.eval"
    data = b"{}"
    with ZipFile(log_file, "w", compression=ZIP_STORED) as zip:
        if member.startswith("_journal/config_updates"):
            zip.writestr("_journal/start.json", _START_JSON)
        zip.writestr(member, data, **_ZSTD_MEMBER)
        zip.writestr("samples/big.json", os.urandom(24 * MIB))
    _declare(log_file, member, zlib.crc32(data), 20 * MIB, len(data))

    tracemalloc.start()
    try:
        with pytest.raises(Exception):
            read_eval_log(str(log_file), header_only=True)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 8 * MIB


def test_many_short_zstd_frames_take_no_more_memory_than_their_output() -> None:
    # 200,000 frames of one byte each: within the limit as decompressed bytes
    count = 200_000
    frames = zstandard.ZstdCompressor().compress(b"A") * count

    tracemalloc.start()
    try:
        data = decompress_bytes(frames, ZipCompressionMethod.ZSTD, max_size=count)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert data == b"A" * count
    # kept as one object per frame, the output took over 16 MiB
    assert peak < 4 * MIB
    with pytest.raises(DecompressedSizeError):
        decompress_bytes(frames, ZipCompressionMethod.ZSTD, max_size=count - 1)
