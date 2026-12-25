import asyncio
import contextlib
import json
import os
import random
import struct
import sys
import weakref
import zipfile
import zlib
from collections.abc import AsyncIterator
from pathlib import Path

import anyio
import ijson  # type: ignore
import psutil
import pytest
from test_helpers.utils import skip_if_trio

from inspect_ai._util.async_bytes_reader import adapt_to_reader
from inspect_ai._util.async_zip import AsyncZipReader, CentralDirectory, ZipCrcError
from inspect_ai._util.asyncfiles import AsyncFilesystem, _BytesByteReceiveStream
from inspect_ai._util.compression_transcoding import _DeflateCompressStream
from inspect_ai._util.zip_common import ZipCompressionMethod, ZipEntry

# Import zipfile-zstd for Python < 3.14 (monkey-patches zipfile to support zstd)
if sys.version_info < (3, 14):
    import zipfile_zstd  # type: ignore[import-untyped]  # noqa: F401


@pytest.fixture
def test_zip_file(tmp_path: Path) -> Path:
    """Create a test ZIP file with sample data."""
    zip_path = tmp_path / "test_data.zip"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # Add test.json
        zf.writestr("test.json", json.dumps({"message": "hello world"}))
        # Add nested file
        zf.writestr("nested/data.txt", "This is nested data")

    return zip_path


async def test_read_local_zip_member(test_zip_file: Path) -> None:
    """Test reading a member from a local ZIP file."""
    zip_path = str(test_zip_file)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, zip_path)

        # Read the test.json member
        chunks = []
        async with await reader.open_member("test.json") as stream:
            async for chunk in stream:
                chunks.append(chunk)

        # Verify content
        data = b"".join(chunks)
        parsed = json.loads(data.decode("utf-8"))
        assert parsed["message"] == "hello world"


async def test_read_zip_with_maximum_comment(tmp_path: Path) -> None:
    """Test reading a ZIP file with the maximum-length archive comment."""
    zip_path = tmp_path / "max_comment.zip"
    content = b"payload"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("member.txt", content)
        zf.comment = b"x" * 65535

    with zipfile.ZipFile(zip_path) as zf:
        assert zf.read("member.txt") == content

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        entries = await reader.entries()
        assert [entry.filename for entry in entries.entries] == ["member.txt"]
        assert await reader.read_member_fully("member.txt") == content


async def test_read_nested_member(test_zip_file: Path) -> None:
    """Test reading a nested member from a local ZIP file."""
    zip_path = str(test_zip_file)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, zip_path)

        # Read the nested member
        chunks = []
        async with await reader.open_member("nested/data.txt") as stream:
            async for chunk in stream:
                chunks.append(chunk)

        data = b"".join(chunks)
        assert data == b"This is nested data"


async def test_open_member_reiteration(test_zip_file: Path) -> None:
    """Test that a member can be iterated multiple times within same context."""
    zip_path = str(test_zip_file)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, zip_path)

        async with await reader.open_member("test.json") as member:
            data1 = b"".join([chunk async for chunk in member])
            data2 = b"".join([chunk async for chunk in member])

        assert data1 == data2
        assert json.loads(data1.decode("utf-8"))["message"] == "hello world"


async def test_concurrent_iteration(tmp_path: Path) -> None:
    """Test that multiple concurrent iterators work correctly."""
    # Create zip with large incompressible file to force multiple chunks
    zip_path = tmp_path / "large.zip"
    large_data = os.urandom(1024 * 1024 * 2)  # 2MB random data

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("large.bin", large_data)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))

        async with await reader.open_member("large.bin") as member:
            # Get two independent iterators
            iter1 = aiter(member)
            iter2 = aiter(member)

            # Interleave: get first chunk from iter1, then from iter2
            chunk1_first = await anext(iter1)

            # Starting iter2 should NOT break iter1
            chunk2_first = await anext(iter2)

            # Continue iter1 - this is where the bug manifests
            chunks1 = [chunk1_first] + [chunk async for chunk in iter1]
            chunks2 = [chunk2_first] + [chunk async for chunk in iter2]

            data1 = b"".join(chunks1)
            data2 = b"".join(chunks2)

            # Both should get complete data
            assert data1 == large_data
            assert data2 == large_data


@pytest.mark.parametrize("filename", ["", None])
async def test_rejects_falsy_filename(filename: str | None) -> None:
    """Test that AsyncZipReader rejects falsy filenames."""
    async with AsyncFilesystem() as fs:
        with pytest.raises(ValueError):
            AsyncZipReader(fs, filename)  # type: ignore[arg-type]


async def test_member_not_found(test_zip_file: Path) -> None:
    """Test that KeyError is raised for non-existent member."""
    zip_path = str(test_zip_file)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, zip_path)

        with pytest.raises(KeyError):
            async with await reader.open_member("nonexistent.txt") as stream:
                async for _ in stream:
                    pass


@pytest.mark.slow
async def test_read_s3_zip_member() -> None:
    """Test reading a specific member from a ZIP file stored in S3 (public bucket)."""
    zip_url = "s3://slow-tests/swe_bench.eval"
    member_name = "samples/astropy__astropy-14309_epoch_1.json"

    # Use anonymous S3 access for public bucket
    async with AsyncFilesystem(anonymous=True, region_name="us-east-2") as fs:
        reader = AsyncZipReader(fs, zip_url)

        # Read the member and collect all chunks
        chunks: list[bytes] = []
        async with await reader.open_member(member_name) as stream:
            async for chunk in stream:
                chunks.append(chunk)

        # Verify we got data
        _the_json = json.loads(b"".join(chunks).decode("utf-8"))


@pytest.fixture
def zstd_zip_file(tmp_path: Path) -> Path:
    """Create a test ZIP file compressed with zstd (method 93)."""
    zip_path = tmp_path / "zstd_test.zip"

    # zipfile-zstd adds ZIP_ZSTANDARD (93) to zipfile
    # Use getattr to satisfy both mypy and runtime
    zstd_compression: int = getattr(zipfile, "ZIP_ZSTANDARD", 93)
    with zipfile.ZipFile(zip_path, "w", compression=zstd_compression) as zf:
        zf.writestr("test.json", json.dumps({"message": "hello zstd"}))

    return zip_path


async def test_read_zstd_compressed_member(zstd_zip_file: Path) -> None:
    """Test reading a zstd-compressed member from a ZIP file."""
    zip_path = str(zstd_zip_file)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, zip_path)

        # Verify the entry is zstd-compressed (method 93)
        entry = await reader.get_member_entry("test.json")
        assert entry.compression_method == 93

        # Read the test.json member
        chunks = []
        async with await reader.open_member("test.json") as stream:
            async for chunk in stream:
                chunks.append(chunk)

        # Verify content was decompressed correctly
        data = b"".join(chunks)
        parsed = json.loads(data.decode("utf-8"))
        assert parsed["message"] == "hello zstd"


async def test_read_member_fully_deflated(test_zip_file: Path) -> None:
    """Test read_member_fully with deflate-compressed members."""
    zip_path = str(test_zip_file)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, zip_path)

        data = await reader.read_member_fully("test.json")
        parsed = json.loads(data.decode("utf-8"))
        assert parsed["message"] == "hello world"

        data = await reader.read_member_fully("nested/data.txt")
        assert data == b"This is nested data"


async def test_read_member_fully_stored(tmp_path: Path) -> None:
    """Test read_member_fully with uncompressed (STORED) members."""
    zip_path = tmp_path / "stored.zip"
    content = b"uncompressed content here"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("plain.txt", content)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        data = await reader.read_member_fully("plain.txt")
        assert data == content


async def test_read_member_fully_zstd(zstd_zip_file: Path) -> None:
    """Test read_member_fully with zstd-compressed members."""
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zstd_zip_file))
        data = await reader.read_member_fully("test.json")
        parsed = json.loads(data.decode("utf-8"))
        assert parsed["message"] == "hello zstd"


async def test_read_member_fully_not_found(test_zip_file: Path) -> None:
    """Test that read_member_fully raises KeyError for non-existent member."""
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(test_zip_file))
        with pytest.raises(KeyError):
            await reader.read_member_fully("nonexistent.txt")


async def test_read_member_fully_by_entry(test_zip_file: Path) -> None:
    """Test read_member_fully when passing a ZipEntry instead of a string."""
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(test_zip_file))
        entry = await reader.get_member_entry("test.json")
        data = await reader.read_member_fully(entry)
        parsed = json.loads(data.decode("utf-8"))
        assert parsed["message"] == "hello world"


def _make_entries(n: int) -> list[ZipEntry]:
    return [
        ZipEntry(
            filename=f"samples/{i}_epoch_1.json",
            compression_method=ZipCompressionMethod.DEFLATE,
            compressed_size=10,
            uncompressed_size=20,
            local_header_offset=i * 100,
        )
        for i in range(n)
    ]


def test_central_directory_entry_lookup() -> None:
    """CentralDirectory.entry() resolves members by name and misses cleanly."""
    entries = _make_entries(5)
    cd = CentralDirectory(entries=list(entries))

    for entry in entries:
        assert cd.entry(entry.filename) is entry
    assert cd.entry("samples/does_not_exist.json") is None


def test_central_directory_entry_index_is_cached() -> None:
    """The name index is built once and reused across lookups.

    Guards against a regression to the previous O(members) linear scan per
    lookup, which made a whole-log read O(members**2). The index must be
    constructed lazily on first lookup and then reused.
    """
    entries = _make_entries(3)
    cd = CentralDirectory(entries=list(entries))
    assert cd._by_name is None  # not built until first lookup

    cd.entry(entries[0].filename)
    index = cd._by_name
    assert index is not None

    cd.entry(entries[1].filename)
    assert cd._by_name is index  # same dict reused, not rebuilt


async def test_get_member_entry_uses_name_index(test_zip_file: Path) -> None:
    """get_member_entry resolves via the cached name index and misses cleanly."""
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(test_zip_file))
        entry = await reader.get_member_entry("test.json")
        assert entry.filename == "test.json"
        # index is populated after the first lookup and shared with entries()
        cd = await reader.entries()
        assert cd._by_name is not None
        with pytest.raises(KeyError):
            await reader.get_member_entry("nonexistent.txt")


async def test_read_member_fully_matches_open_member(tmp_path: Path) -> None:
    """Test that read_member_fully returns the same data as open_member."""
    zip_path = tmp_path / "compare.zip"
    large_data = os.urandom(1024 * 100)  # 100KB random data

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("large.bin", large_data)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))

        # read_member_fully path
        full_data = await reader.read_member_fully("large.bin")

        # open_member (streaming) path
        chunks = []
        async with await reader.open_member("large.bin") as stream:
            async for chunk in stream:
                chunks.append(chunk)
        streamed_data = b"".join(chunks)

        assert full_data == streamed_data == large_data


async def test_read_member_fully_large_extra_field(tmp_path: Path) -> None:
    """Test read_member_fully when the local header extra field exceeds the estimate.

    This exercises the fallback path where the initial read doesn't capture
    all compressed data because the local header's extra field is larger
    than the 256-byte padding estimate.
    """
    zip_path = tmp_path / "large_extra.zip"
    content = b"test content"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("test.txt", content)

    # Patch the local header's extra field to be very large (512 bytes)
    with open(zip_path, "r+b") as f:
        # Read local header
        sig = f.read(4)
        assert sig == b"PK\x03\x04"
        header_fields = f.read(26)
        name_len, extra_len = struct.unpack_from("<HH", header_fields, 22)

        # Read existing name and extra
        name = f.read(name_len)
        _old_extra = f.read(extra_len)
        data_pos = f.tell()

        # Read remaining file (compressed data + central directory + EOCD)
        rest = f.read()

        # Write back with a much larger extra field
        big_extra = b"\x00" * 512
        f.seek(0)
        f.write(b"PK\x03\x04")
        # Rewrite header with new extra_len
        new_header = header_fields[:22] + struct.pack("<HH", name_len, len(big_extra))
        f.write(new_header)
        f.write(name)
        f.write(big_extra)

        new_data_pos = f.tell()
        offset_delta = new_data_pos - data_pos

        f.write(rest)
        f.truncate()

        # Fix central directory's local header offset (it's still 0, so no change needed)
        # But we need to fix the central directory offset in EOCD
        f.seek(0)
        all_bytes = f.read()

        # Find EOCD
        eocd_idx = all_bytes.rfind(b"PK\x05\x06")
        # EOCD: sig(4) + disk(2) + cd_disk(2) + entries_disk(2) + entries_total(2) + cd_size(4) + cd_offset(4)
        cd_offset = struct.unpack_from("<I", all_bytes, eocd_idx + 16)[0]
        new_cd_offset = cd_offset + offset_delta

        # Find central directory entry and fix compressed data references
        # The central directory offset needs updating in EOCD
        f.seek(eocd_idx + 16)
        f.write(struct.pack("<I", new_cd_offset))

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        data = await reader.read_member_fully("test.txt")
        assert data == content


async def test_false_zip64_locator_in_compressed_data(tmp_path: Path) -> None:
    """Test that a false ZIP64 locator signature in compressed data is ignored."""
    zip_path = tmp_path / "false_locator.zip"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.json", json.dumps({"key": "value"}))

    # Inject the PK\x06\x07 signature into the compressed data region so it
    # falls within the last-65KB tail that _find_central_directory reads.
    data = zip_path.read_bytes()
    eocd_pos = data.rfind(b"PK\x05\x06")

    # Find the compressed data region (between local header and central dir)
    # and inject the false signature there.
    cd_offset = struct.unpack_from("<I", data, eocd_pos + 16)[0]
    # Place the false signature midway through the file, before the CD
    inject_pos = cd_offset // 2
    patched = data[:inject_pos] + b"PK\x06\x07" + data[inject_pos + 4 :]
    assert len(patched) == len(data)
    zip_path.write_bytes(patched)

    # This should NOT raise ValueError("Corrupt ZIP64 structure")
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        cd = await reader.entries()
        assert len(cd.entries) > 0


async def test_eocd_fields_containing_eocd_signature(tmp_path: Path) -> None:
    """A valid archive whose EOCD fields spell out the EOCD signature is read."""
    zip_path = tmp_path / "eocd_in_eocd.zip"

    # 0x4B50 entries puts b"PK" in the entry-count field; a central directory
    # size of 0x....0605 follows it with b"\x05\x06".
    count = 0x4B50
    names = [f"{i:05d}" for i in range(count)]
    pad = (0x0605 - count * 46 - sum(len(n) for n in names)) % 0x10000
    names = [n + ("x" if i < pad else "") for i, n in enumerate(names)]
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name in names:
            zf.writestr(name, b"")
    assert zip_path.read_bytes()[-12:-8] == b"PK\x05\x06"

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        cd = await reader.entries()
        assert [e.filename for e in cd.entries] == names


async def test_eocd_with_trailing_data(tmp_path: Path) -> None:
    """Bytes appended after the EOCD don't hide it, as with stdlib zipfile."""
    zip_path = tmp_path / "trailing.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("member.txt", b"payload")
    with open(zip_path, "ab") as f:
        f.write(b"\0" * 100)

    with zipfile.ZipFile(zip_path) as zf:
        assert zf.read("member.txt") == b"payload"

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        assert await reader.read_member_fully("member.txt") == b"payload"


async def test_truncated_eocd_raises(tmp_path: Path) -> None:
    """A truncated EOCD raises rather than an earlier signature being read."""
    zip_path = tmp_path / "truncated.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("PK\x05\x06" + "A" * 30, b"")
    zip_path.write_bytes(zip_path.read_bytes()[:-1])

    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(zip_path)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        with pytest.raises(ValueError, match="EOCD not found"):
            await reader.entries()


@pytest.mark.parametrize("cut", [19, 34])
async def test_truncation_exposing_earlier_eocd_signature_raises(
    tmp_path: Path, cut: int
) -> None:
    """A central directory that doesn't match the EOCD found raises.

    Cutting 19 or more bytes leaves too little of the real EOCD to be found,
    so the signature in a member name is read as the EOCD instead.
    """
    zip_path = tmp_path / "truncated.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a", b"")
        zf.writestr("PK\x05\x06" + "A" * 30, b"")
    zip_path.write_bytes(zip_path.read_bytes()[:-cut])

    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(zip_path)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        with pytest.raises(ValueError, match="central directory"):
            await reader.entries()


async def test_truncation_exposing_earlier_eocd_with_bad_header_raises(
    tmp_path: Path,
) -> None:
    """A stray EOCD pointing at bytes that aren't central directory headers raises.

    The member's extra field completes the signature in its name into an EOCD
    describing a 46-byte central directory at offset 0, the local file header.
    """
    zip_path = tmp_path / "truncated.zip"
    info = zipfile.ZipInfo("bPK\x05\x06")
    info.extra = struct.pack("<HHHHIIH", 0x9999, 14, 1, 1, 46, 0, 0)
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(info, b"")
    zip_path.write_bytes(zip_path.read_bytes()[:-19])

    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(zip_path)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        with pytest.raises(ValueError, match="Bad signature"):
            await reader.entries()


async def test_read_empty_archive(tmp_path: Path) -> None:
    zip_path = tmp_path / "empty.zip"
    with zipfile.ZipFile(zip_path, "w"):
        pass

    async with AsyncFilesystem() as fs:
        cd = await AsyncZipReader(fs, str(zip_path)).entries()
        assert cd.entries == []


async def test_65535_entries_without_zip64(tmp_path: Path) -> None:
    """A 0xFFFF entry count with no ZIP64 locator isn't sent searching for one.

    stdlib writes 65535 entries as a plain EOCD. Here a member name puts the
    locator signature in the tail, where a search would find it.
    """
    zip_path = tmp_path / "65535.zip"
    names = [str(i) for i in range(0xFFFF - 1)] + ["PK\x06\x07" + "A" * 20]
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name in names:
            zf.writestr(name, b"")
    data = zip_path.read_bytes()
    assert b"PK\x06\x06" not in data
    assert struct.unpack_from("<H", data, len(data) - 12)[0] == 0xFFFF

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        cd = await reader.entries()
        assert [e.filename for e in cd.entries] == names


async def test_deflate_compress_stream() -> None:
    """Test that _DeflateCompressStream correctly deflate-compresses data."""
    original_data = b"The quick brown fox jumps over the lazy dog. " * 100

    async def source_iterator() -> "AsyncIterator[bytes]":
        """Yield the original data in chunks."""
        chunk_size = 1024
        for i in range(0, len(original_data), chunk_size):
            yield original_data[i : i + chunk_size]

    # Compress with _DeflateCompressStream
    compressed_chunks = []
    compress_stream = _DeflateCompressStream(source_iterator())
    try:
        async for chunk in compress_stream:
            compressed_chunks.append(chunk)
    finally:
        await compress_stream.aclose()

    compressed_data = b"".join(compressed_chunks)

    # Verify compressed data is smaller than original
    assert len(compressed_data) < len(original_data)

    # Verify we can decompress with zlib (raw DEFLATE, wbits=-15)
    decompressor = zlib.decompressobj(-15)
    decompressed = decompressor.decompress(compressed_data) + decompressor.flush()
    assert decompressed == original_data


@skip_if_trio
async def test_ijson_kvitems_async_with_zip_member(tmp_path: Path) -> None:
    """Test that ijson.kvitems_async works with _ZipMemberBytes from open_member().

    This exercises the code path used by EvalRecorder._read_log_sample_impl
    when exclude_fields is set: it passes the _ZipMemberBytes async context
    manager result directly to ijson.kvitems_async, which expects an async
    file-like object with a read() method.
    """
    sample_data = {
        "id": 1,
        "epoch": 1,
        "input": "test input",
        "messages": [{"role": "user", "content": "hello"}],
        "store": {"big_data": "x" * 1000},
    }

    zip_path = tmp_path / "test.eval"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("samples/1_epoch_1.json", json.dumps(sample_data))

    exclude_fields = {"store"}
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        data: dict[str, object] = {}
        async with await reader.open_member("samples/1_epoch_1.json") as f:
            async for key, value in ijson.kvitems_async(
                adapt_to_reader(f), "", use_float=True
            ):
                if key not in exclude_fields:
                    data[key] = value

    assert "store" not in data
    assert data["id"] == 1
    assert data["input"] == "test input"
    assert data["messages"] == [{"role": "user", "content": "hello"}]


# =============================================================================
# Tests that verify AsyncZipReader works under the Trio backend.
#
# NOTE: We use anyio.run(backend="trio") directly rather than
# @pytest.mark.anyio because pytest-asyncio's asyncio_mode=auto
# intercepts the [trio] variant and runs it under asyncio, masking
# any asyncio-specific code paths that would fail under real Trio.
# =============================================================================


def test_read_local_zip_member_trio(test_zip_file: Path) -> None:
    """Test reading a ZIP member works under the Trio backend."""
    import anyio

    zip_path = str(test_zip_file)

    async def main() -> None:
        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, zip_path)

            chunks = []
            async with await reader.open_member("test.json") as stream:
                async for chunk in stream:
                    chunks.append(chunk)

            data = b"".join(chunks)
            parsed = json.loads(data.decode("utf-8"))
            assert parsed["message"] == "hello world"

    anyio.run(main, backend="trio")


def test_read_member_fully_trio(test_zip_file: Path) -> None:
    """Test read_member_fully works under the Trio backend."""
    import anyio

    zip_path = str(test_zip_file)

    async def main() -> None:
        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, zip_path)

            data = await reader.read_member_fully("test.json")
            parsed = json.loads(data.decode("utf-8"))
            assert parsed["message"] == "hello world"

            data = await reader.read_member_fully("nested/data.txt")
            assert data == b"This is nested data"

    anyio.run(main, backend="trio")


def test_entries_caching_trio(test_zip_file: Path) -> None:
    """Test that entries() caching works under the Trio backend."""
    import anyio

    zip_path = str(test_zip_file)

    async def main() -> None:
        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, zip_path)

            # Call entries() twice - should return the same result
            cd1 = await reader.entries()
            cd2 = await reader.entries()

            assert len(cd1.entries) == len(cd2.entries)
            assert {e.filename for e in cd1.entries} == {
                e.filename for e in cd2.entries
            }

    anyio.run(main, backend="trio")


async def test_read_multi_frame_zstd_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AsyncZipReader must read back zstd entries that span multiple frames."""
    from test_helpers.zstd import (
        ZSTD_MAGIC,
        moderately_compressible_payload,
        read_raw_compressed_entry,
    )

    # Lower the per-frame cap so the test produces multi-frame output cheaply.
    monkeypatch.setattr("inspect_ai._util.zipfile._MAX_INPUT_PER_FRAME", 64 * 1024)

    payload = moderately_compressible_payload(256 * 1024)
    zip_path = tmp_path / "multi_frame_zstd.zip"
    zip_zstandard: int = getattr(zipfile, "ZIP_ZSTANDARD", 93)
    with zipfile.ZipFile(zip_path, "w", compression=zip_zstandard) as zf:
        zf.writestr("big.json", payload)

    raw = read_raw_compressed_entry(zip_path, "big.json")
    frame_count = raw.count(ZSTD_MAGIC)
    assert frame_count >= 2, (
        f"expected >=2 zstd frames in entry, found {frame_count} "
        f"(monkey-patch may have failed)"
    )

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(zip_path))
        chunks: list[bytes] = []
        async with await reader.open_member("big.json") as stream:
            async for chunk in stream:
                chunks.append(chunk)

    data = b"".join(chunks)
    assert data == payload, (
        f"round-trip mismatch: wrote {len(payload)} bytes, read back {len(data)} bytes"
    )


# --- opt-in CRC-32 verification (inspect ctl ... --log-dir) -------------------


@pytest.fixture
def crc_zip(tmp_path: Path) -> Path:
    zip_path = tmp_path / "crc.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("member.json", json.dumps({"value": "x" * 5000}))
        zf.writestr("stored.txt", "stored bytes", compress_type=zipfile.ZIP_STORED)
    return zip_path


async def _stream(reader: AsyncZipReader, member: str | ZipEntry) -> bytes:
    chunks = []
    async with await reader.open_member(member) as stream:
        async for chunk in stream:
            chunks.append(chunk)
    return b"".join(chunks)


async def test_central_directory_keeps_member_crc(crc_zip: Path) -> None:
    async with AsyncFilesystem() as fs:
        cd = await AsyncZipReader(fs, str(crc_zip)).entries()
    with zipfile.ZipFile(crc_zip) as zf:
        expected = {info.filename: info.CRC for info in zf.infolist()}
    assert {e.filename: e.crc32 for e in cd.entries} == expected


@pytest.mark.parametrize("member", ["member.json", "stored.txt"])
async def test_verify_crc_accepts_intact_members(crc_zip: Path, member: str) -> None:
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(crc_zip), verify_crc=True)
        full = await reader.read_member_fully(member)
        assert await _stream(reader, member) == full


@pytest.mark.parametrize("member", ["member.json", "stored.txt"])
async def test_verify_crc_rejects_a_mismatch_on_full_and_streamed_reads(
    crc_zip: Path, member: str
) -> None:
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(crc_zip), verify_crc=True)
        entry = await reader.get_member_entry(member)
        assert entry.crc32 is not None
        # as if the member came from another version of the object
        entry.crc32 ^= 1
        with pytest.raises(ZipCrcError, match="CRC-32 mismatch"):
            await reader.read_member_fully(member)
        with pytest.raises(ZipCrcError, match="CRC-32 mismatch"):
            await _stream(reader, member)


async def test_crc_is_not_verified_by_default_or_for_raw_or_early_closed_reads(
    crc_zip: Path,
) -> None:
    async with AsyncFilesystem() as fs:
        default = AsyncZipReader(fs, str(crc_zip))
        entry = await default.get_member_entry("member.json")
        assert entry.crc32 is not None
        entry.crc32 ^= 1
        # existing callers are unchanged
        assert await default.read_member_fully("member.json")
        assert await _stream(default, "member.json")

        verifying = AsyncZipReader(
            fs, str(crc_zip), verify_crc=True, central_directory=await default.entries()
        )
        # raw bytes are compressed, so the CRC does not apply to them
        async with await verifying.open_member_raw("member.json") as raw:
            assert b"".join([chunk async for chunk in raw])
        # a stream closed before its end is never validated (and raises nothing)
        async with await verifying.open_member("member.json") as stream:
            async for _ in stream:
                break


async def test_reader_reuses_a_given_central_directory(
    crc_zip: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with AsyncFilesystem() as fs:
        cd = await AsyncZipReader(fs, str(crc_zip)).entries()

        async def no_suffix_read(*args: object) -> None:
            raise AssertionError("central directory re-read")

        monkeypatch.setattr(fs, "read_file_suffix", no_suffix_read)
        reader = AsyncZipReader(fs, str(crc_zip), central_directory=cd)
        assert await reader.entries() is cd
        assert json.loads(await reader.read_member_fully("member.json"))["value"]


@pytest.mark.skipif(sys.platform == "win32", reason="counts open file descriptors")
# ijson's C backend is asyncio-only (the log reader uses the Python one under trio)
@skip_if_trio
@pytest.mark.parametrize(
    "compression",
    [zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED],
    ids=["deflated", "stored"],
)
@pytest.mark.parametrize("scoped", [False, True], ids=["task-cancel", "cancel-scope"])
async def test_cancelled_parse_does_not_leak_descriptors(
    tmp_path: Path, compression: int, scoped: bool
) -> None:
    """Cancelling a parse mid-read must still release the member's descriptor.

    ijson reads through an adapter, so a cancellation can land with a read in
    flight. ijson's C parser does not pass the cancellation on: the read stays
    suspended until the parser is freed, and is then closed, where nothing may
    await — so the iteration cannot close its stream there and __aexit__ has
    to own it. Before Python 3.13 that close does not reach an async generator
    at all, so the iteration must not be one.

    Both cancellation shapes matter. A bare task.cancel() delivers once, so
    cleanup awaits normally; an enclosing cancel scope stays cancelled, and an
    unshielded close would be abandoned at its first checkpoint.
    """
    zip_path = tmp_path / "cancel.zip"
    rng = random.Random(0)  # random data, so a deflated member spans many reads too
    with zipfile.ZipFile(zip_path, "w", compression) as zf:
        zf.writestr(
            "big.json",
            json.dumps(
                [{"i": i, "pad": rng.randbytes(40).hex()} for i in range(30000)]
            ),
        )

    loop = asyncio.get_running_loop()
    read_to_end = 0

    async def parse(
        cancel_after: float | None = None, scope: anyio.CancelScope | None = None
    ) -> None:
        nonlocal read_to_end
        async with AsyncFilesystem() as fs:
            reader = AsyncZipReader(fs, str(zip_path))
            async with await reader.open_member("big.json") as member:
                async for _ in ijson.parse_async(adapt_to_reader(member)):
                    if cancel_after is not None:
                        # Timed from the first event, so that a slow start
                        # cannot use up the delay before there is a read.
                        if scope is not None:
                            loop.call_later(cancel_after, scope.cancel)
                        else:
                            loop.call_later(cancel_after, task.cancel)
                        cancel_after = None
                read_to_end += 1

    await parse()  # warm up one-time allocations
    before = psutil.Process().num_fds()
    read_to_end = 0
    for i in range(40):
        if scoped:
            with anyio.CancelScope() as scope:
                await parse(i * 0.0004, scope)
        else:
            task = asyncio.ensure_future(parse(i * 0.0004))
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # A cancellation that fired once the member had been read to its end would
    # leak nothing and prove nothing, so require that most cut the read short.
    landed = 40 - read_to_end
    assert landed >= 10, f"only {landed}/40 cancellations landed mid-parse"
    after = psutil.Process().num_fds()
    assert after <= before, f"leaked {after - before} descriptors over 40 cancellations"


async def test_member_iteration_refuses_a_concurrent_read(
    test_zip_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with AsyncFilesystem() as fs:
        opening = anyio.Event()

        async def never_opens(*args: object) -> None:
            opening.set()
            await anyio.sleep_forever()

        reader = AsyncZipReader(fs, str(test_zip_file))
        async with await reader.open_member("test.json") as member:
            monkeypatch.setattr(fs, "read_file_bytes", never_opens)
            chunks = aiter(member)
            async with anyio.create_task_group() as tg:
                tg.start_soon(chunks.__anext__)
                await opening.wait()
                # an error, as from a generator, not a member that ends early
                with pytest.raises(RuntimeError, match="already running"):
                    with anyio.fail_after(5):
                        await anext(chunks)
                tg.cancel_scope.cancel()


async def test_scope_cancelled_at_the_last_read_still_closes_the_member(
    test_zip_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The close at exhaustion must not be abandoned by a cancelled scope.

    A scope cancelled during a member's last read is delivered at the next
    checkpoint, which is in the close that follows. A decompressing stream
    cannot be closed a second time, so `__aexit__` could not make up for it.
    """

    class Source(_BytesByteReceiveStream):
        closed = False

        async def aclose(self) -> None:
            await anyio.lowlevel.checkpoint()  # a local file's close yields
            self.closed = True

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(test_zip_file))
        async with await reader.open_member_raw("test.json") as raw:
            source = Source(b"".join([chunk async for chunk in raw]))

        async def open_source(*args: object) -> Source:
            return source

        with anyio.CancelScope() as scope:
            async with await reader.open_member("test.json") as member:
                monkeypatch.setattr(fs, "read_file_bytes", open_source)
                async for _ in member:
                    scope.cancel()
        assert source.closed


async def test_exhausted_iteration_releases_its_source(
    test_zip_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An iteration read to its end must not keep its source alive.

    A source can hold a member's whole compressed bytes (S3 under trio), which
    a caller that still holds the iteration would otherwise keep in memory.
    """
    sources = [_BytesByteReceiveStream(b"data")]
    source = weakref.ref(sources[0])

    async def open_source(*args: object) -> _BytesByteReceiveStream:
        return sources.pop()

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(test_zip_file))
        async with await reader.open_member_raw("test.json") as member:
            monkeypatch.setattr(fs, "read_file_bytes", open_source)
            chunks = aiter(member)
            assert [chunk async for chunk in chunks] == [b"data"]
            assert source() is None
