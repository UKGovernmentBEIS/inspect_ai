"""Reading a log's header refuses a header that expands past the size limit.

Headers are read whole into memory, so without a limit a small crafted
`.eval` file could exhaust memory when it is opened or listed.
"""

import tracemalloc
import zlib
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
import zstandard

from inspect_ai._util.compression import DecompressedSizeError, decompress_bytes
from inspect_ai._util.zip_common import ZipCompressionMethod
from inspect_ai.log import read_eval_log
from inspect_ai.log._recorders.eval import MAX_HEADER_SIZE_ENV

MIB = 1024 * 1024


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
