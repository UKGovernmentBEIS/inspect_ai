"""Tests for multi-frame zstd compression of ZIP entries.

Producer-side fix: every ZIP_ZSTANDARD entry should be a multi-frame zstd
stream, capped at 200 MiB of input per frame, so JS decoders with per-frame
size limits (fzstd @ 256 MiB) can decode large inspect_ai .eval files.
"""

from __future__ import annotations

import random
import zipfile
from pathlib import Path
from typing import Any

import pytest
from test_helpers.zstd import (
    ZSTD_MAGIC,
    moderately_compressible_payload,
    read_raw_compressed_entry,
)

# Importing this module installs the zstd compression patches (registering
# ZIP_ZSTANDARD on Python < 3.14, and our multi-frame wrapper).
import inspect_ai._util.zipfile
from inspect_ai._util.zstd import zstd

MAX_INPUT_PER_FRAME = 200 * 1024 * 1024  # must match the value in _util/zipfile.py

# inspect_ai._util.zipfile adds ZIP_ZSTANDARD (93) to zipfile on Python < 3.14; use getattr
# so type checkers on Python < 3.14 (where stdlib zipfile doesn't declare it)
# stay happy.
ZIP_ZSTANDARD: int = getattr(zipfile, "ZIP_ZSTANDARD", 93)


@pytest.fixture(scope="module")
def large_payload() -> bytes:
    """~450 MiB of moderately compressible JSON-like bytes."""
    return moderately_compressible_payload(450 * 1024 * 1024)


def _iter_frames(compressed: bytes):
    """Yield (frame_index, decompressed_bytes) for each frame in a zstd stream."""
    idx = 0
    remaining = compressed
    while remaining:
        obj = zstd.ZstdDecompressor()
        out = obj.decompress(remaining)
        # a decompressor consumes one frame; remaining bytes are in unused_data
        yield idx, out
        idx += 1
        remaining = obj.unused_data


def test_large_entry_emits_multiple_capped_frames(
    tmp_path: Path, large_payload: bytes
) -> None:
    """A ~450 MiB payload should produce ≥3 zstd frames, each ≤ 200 MiB uncompressed."""
    zip_path = tmp_path / "large.zip"
    with zipfile.ZipFile(zip_path, "w", compression=ZIP_ZSTANDARD) as zf:
        zf.writestr("big.json", large_payload)

    raw = read_raw_compressed_entry(zip_path, "big.json")

    magic_count = raw.count(ZSTD_MAGIC)
    assert magic_count >= 3, (
        f"expected ≥3 zstd frames in a 450 MiB entry, found {magic_count}"
    )

    frame_sizes = [len(out) for _, out in _iter_frames(raw)]
    assert len(frame_sizes) == magic_count, (
        f"magic count {magic_count} != frames walked {len(frame_sizes)}"
    )
    for i, size in enumerate(frame_sizes):
        assert size <= MAX_INPUT_PER_FRAME, (
            f"frame {i} decompressed to {size} bytes, exceeds cap {MAX_INPUT_PER_FRAME}"
        )


def test_small_entry_emits_single_frame(tmp_path: Path) -> None:
    """A 1 MiB entry should still be exactly one zstd frame."""
    zip_path = tmp_path / "small.zip"
    payload = moderately_compressible_payload(1 * 1024 * 1024)
    with zipfile.ZipFile(zip_path, "w", compression=ZIP_ZSTANDARD) as zf:
        zf.writestr("small.json", payload)

    raw = read_raw_compressed_entry(zip_path, "small.json")
    assert raw.count(ZSTD_MAGIC) == 1, (
        f"expected exactly 1 frame for small entry, got {raw.count(ZSTD_MAGIC)}"
    )


def test_large_entry_round_trip(tmp_path: Path, large_payload: bytes) -> None:
    """Writing and reading back a multi-frame entry must preserve bytes exactly."""
    zip_path = tmp_path / "rt.zip"
    with zipfile.ZipFile(zip_path, "w", compression=ZIP_ZSTANDARD) as zf:
        zf.writestr("big.json", large_payload)

    with zipfile.ZipFile(zip_path) as zf:
        got = zf.read("big.json")

    assert got == large_payload, (
        f"round-trip mismatch: input {len(large_payload)} bytes, got {len(got)} bytes"
    )


MIN_READ_SIZE = 4096  # zipfile.ZipExtFile.MIN_READ_SIZE


def _read_like_post_gh156002(decomp: Any, compressed: bytes, n: int) -> bytes:
    """Mirror ``ZipExtFile._read1`` after CPython gh-156002.

    It probes ``needs_input`` (falling back to ``_needs_input`` like the stdlib)
    before reading more, calls ``decompress(data, max_length)``, and stops on
    ``eof or (input exhausted and needs_input)``. Each call must return at most
    ``max_length`` bytes, so a call either reads input or drains output.
    """

    def needs_input(d: Any) -> bool:
        probe = getattr(d, "needs_input", None)
        return d._needs_input if probe is None else probe

    max_length = max(n, MIN_READ_SIZE)
    out, pos, eof, calls = bytearray(), 0, False, 0
    while not eof:
        calls += 1
        assert calls <= (len(compressed) + len(out)) // MIN_READ_SIZE + 4, (
            "drain loop never terminates"
        )
        if needs_input(decomp):
            chunk = compressed[pos : pos + max_length]
            pos += len(chunk)
        else:
            chunk = b""
        piece = decomp.decompress(chunk, max_length)
        assert len(piece) <= max_length
        out += piece
        eof = decomp.eof or (pos >= len(compressed) and needs_input(decomp))
    return bytes(out)


# 4096 reads the 50 KB stream in a dozen slices across the frame boundary;
# 65_536 reads it in one.
@pytest.mark.parametrize("n", [4096, 65_536])
def test_post_gh156002_read1_loop_reassembles_multi_frame_entry(n: int) -> None:
    payload = random.Random(0).randbytes(50_000)  # incompressible: ~1:1
    stream = zstd.compress(payload[:17_000], 3) + zstd.compress(payload[17_000:], 3)
    get_decompressor = getattr(zipfile, "_get_decompressor", None)
    assert get_decompressor is not None
    assert (
        _read_like_post_gh156002(get_decompressor(ZIP_ZSTANDARD), stream, n) == payload
    )


def test_zip_member_read_paths_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``read``, ``read1`` and ``readline`` reassemble a multi-frame entry."""
    # Shrink the frame cap so a 3 MiB payload becomes a 3-frame entry.
    monkeypatch.setattr(inspect_ai._util.zipfile, "_MAX_INPUT_PER_FRAME", 1024 * 1024)
    payload = moderately_compressible_payload(3 * 1024 * 1024)
    zip_path = tmp_path / "paths.zip"
    with zipfile.ZipFile(zip_path, "w", compression=ZIP_ZSTANDARD) as zf:
        zf.writestr("entry.json", payload)
    assert read_raw_compressed_entry(zip_path, "entry.json").count(ZSTD_MAGIC) == 3

    with zipfile.ZipFile(zip_path) as zf:
        assert zf.read("entry.json") == payload

        with zf.open("entry.json") as fp:
            assert isinstance(fp, zipfile.ZipExtFile)
            got = bytearray()
            while chunk := fp.read1(7_000):
                got += chunk
            assert bytes(got) == payload

        with zf.open("entry.json") as fp:
            assert b"".join(iter(fp.readline, b"")) == payload


def test_decompressor_holds_output_to_max_length_across_frame_boundaries() -> None:
    """Small frames inside one input chunk: output stays within ``max_length``.

    Each frame expands to more than ``max_length``, so every boundary is
    reached with the next frame's bytes still unread; they must be held,
    and ``needs_input`` stay False, until they have been decoded.
    """
    parts = [bytes([65 + i]) * 10_000 for i in range(5)]
    stream = b"".join(zstd.compress(part) for part in parts)
    get_decompressor = getattr(zipfile, "_get_decompressor", None)
    assert get_decompressor is not None
    decomp = get_decompressor(ZIP_ZSTANDARD)
    out = bytearray(decomp.decompress(stream, 4096))
    assert len(out) == 4096
    while not decomp.needs_input:
        piece = decomp.decompress(b"", 4096)
        assert len(piece) <= 4096
        out += piece
    assert bytes(out) == b"".join(parts)


def test_compressor_options_respect_libzstd_thread_support() -> None:
    """Threads are requested only when the linked libzstd supports them."""
    options = inspect_ai._util.zipfile._zstd_options(3)
    assert options[zstd.CompressionParameter.compression_level] == 3
    supported = zstd.CompressionParameter.nb_workers.bounds()[1]
    assert options.get(zstd.CompressionParameter.nb_workers, 0) == min(12, supported)
