"""Reading a log refuses reductions or summaries that expand past a size limit.

`reductions.json`, `summaries.json` and the journal's summary members are read
whole into memory, and a header-only read includes the reductions. Without a
limit a small crafted `.eval` file could exhaust memory when it is opened or
listed.
"""

import os
import struct
import zlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.compression import DecompressedSizeError
from inspect_ai.log import (
    EvalConfig,
    EvalDataset,
    EvalPlan,
    EvalSpec,
    read_eval_log,
    read_eval_log_sample_summaries,
)
from inspect_ai.log._recorders.eval import (
    MAX_HEADER_SIZE_ENV,
    MAX_SUMMARY_SIZE_ENV,
    LogStart,
    _read_all_summaries,
    _read_summary_member_json,
)
from inspect_ai.log._recover._read import (
    _read_journal_summaries as read_recovery_summaries,
)

MIB = 1024 * 1024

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

_SUMMARY_MEMBERS = ["summaries.json", "_journal/summaries/1.json"]


def _write_log(path: Path, member: str, padding_mib: int) -> Path:
    """A started log whose `member` is an empty JSON list padded to a size."""
    with ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=9) as zip:
        zip.writestr("_journal/start.json", _START_JSON)
        with zip.open(member, "w") as f:
            f.write(b"[")
            for _ in range(padding_mib):
                f.write(b" " * MIB)
            f.write(b"]")
    return path


def _read(log_file: Path, source: str, header_only: bool) -> None:
    if source == "path":
        read_eval_log(str(log_file), header_only=header_only)
    else:
        with open(log_file, "rb") as f:
            read_eval_log(f, header_only=header_only)


@pytest.mark.parametrize("source", ["path", "stream"])
@pytest.mark.parametrize("header_only", [True, False])
def test_oversized_reductions_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, header_only: bool
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))
    log_file = _write_log(tmp_path / "big.eval", "reductions.json", 8)
    assert log_file.stat().st_size < MIB

    with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV) as ex:
        _read(log_file, source, header_only)

    assert "reductions.json" in str(ex.value)


@pytest.mark.parametrize("source", ["path", "stream"])
def test_reductions_within_the_limit_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(4 * MIB))
    log_file = _write_log(tmp_path / "ok.eval", "reductions.json", 2)

    _read(log_file, source, header_only=True)


def test_reductions_limit_is_separate_from_the_header_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # reductions hold a row per sample, so they may be larger than a header
    monkeypatch.setenv(MAX_HEADER_SIZE_ENV, str(MIB))
    log_file = _write_log(tmp_path / "ok.eval", "reductions.json", 2)

    read_eval_log(str(log_file), header_only=True)


@pytest.mark.parametrize("member", _SUMMARY_MEMBERS)
def test_oversized_summaries_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))
    log_file = _write_log(tmp_path / "big.eval", member, 8)

    with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV) as ex:
        read_eval_log_sample_summaries(str(log_file))

    assert member in str(ex.value)


@pytest.mark.parametrize("member", _SUMMARY_MEMBERS)
def test_summaries_within_the_limit_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(4 * MIB))
    log_file = _write_log(tmp_path / "ok.eval", member, 2)

    assert read_eval_log_sample_summaries(str(log_file)) == []


@pytest.mark.parametrize("member", _SUMMARY_MEMBERS)
def test_oversized_summaries_are_refused_by_the_sync_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))
    log_file = _write_log(tmp_path / "big.eval", member, 8)

    with ZipFile(log_file) as zip:
        with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
            _read_all_summaries(zip)


@pytest.mark.parametrize("member", _SUMMARY_MEMBERS)
async def test_oversized_summaries_are_refused_by_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))
    log_file = _write_log(tmp_path / "big.eval", member, 8)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(log_file))
        names = {e.filename for e in (await reader.entries()).entries}
        with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
            await read_recovery_summaries(reader, names)


@pytest.mark.parametrize("value", ["0", "-1", "big"])
def test_invalid_limit_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, value)
    log_file = _write_log(tmp_path / "ok.eval", "reductions.json", 1)

    with pytest.raises(ValueError, match="must be a positive number of bytes"):
        read_eval_log(str(log_file), header_only=True)


class _RecordingFilesystem(AsyncFilesystem):
    """Records the size of each ranged read."""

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


async def test_summary_member_of_a_few_mib_is_read_in_one_request(
    tmp_path: Path,
) -> None:
    # larger than the reader's 1 MiB chunk: a remote log's summaries should
    # not cost a request per MiB
    data = b'["' + os.urandom(2 * MIB).hex().encode() + b'"]'
    path = tmp_path / "members.zip"
    with ZipFile(path, "w", compression=ZIP_STORED) as zip:
        zip.writestr("summaries.json", data)

    fs = _RecordingFilesystem()
    async with fs:
        reader = AsyncZipReader(fs, str(path))
        entry = await reader.get_member_entry("summaries.json")
        fs.read_sizes.clear()
        assert len((await _read_summary_member_json(reader, entry))[0]) == 4 * MIB
        assert len(fs.read_sizes) == 1


def _understate_size(path: Path, member: str, prefix: bytes) -> None:
    """Rewrite `member`'s declared size and CRC to those of a prefix of it."""
    raw = bytearray(path.read_bytes())
    with ZipFile(path) as zip:
        info = zip.getinfo(member)
    declared = struct.pack("<LLL", zlib.crc32(prefix), info.compress_size, len(prefix))
    # local file header: crc, compressed size, size are at offset 14
    raw[info.header_offset + 14 : info.header_offset + 26] = declared
    # central directory header: the same three fields are at offset 16
    central = raw.rindex(b"PK\x01\x02", 0, raw.rindex(member.encode()))
    raw[central + 16 : central + 28] = declared
    path.write_bytes(bytes(raw))


def _write_understated_log(path: Path, member: str) -> Path:
    """A log whose `member` declares 2 bytes and expands to 8 MiB."""
    prefix = b"[]"
    with ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=9) as zip:
        zip.writestr("_journal/start.json", _START_JSON)
        zip.writestr(member, prefix + b" " * (8 * MIB))
    _understate_size(path, member, prefix)
    with ZipFile(path) as zip:
        assert zip.getinfo(member).file_size == len(prefix)
    return path


@pytest.mark.parametrize("source", ["path", "stream"])
@pytest.mark.parametrize("header_only", [True, False])
def test_reductions_that_understate_their_size_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, header_only: bool
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))
    log_file = _write_understated_log(tmp_path / "bomb.eval", "reductions.json")

    with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
        _read(log_file, source, header_only)


@pytest.mark.parametrize("member", _SUMMARY_MEMBERS)
def test_summaries_that_understate_their_size_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))
    log_file = _write_understated_log(tmp_path / "bomb.eval", member)

    with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
        read_eval_log_sample_summaries(str(log_file))
    with ZipFile(log_file) as zip:
        with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
            _read_all_summaries(zip)


@pytest.mark.parametrize("member", _SUMMARY_MEMBERS)
async def test_summaries_that_understate_their_size_are_refused_by_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))
    log_file = _write_understated_log(tmp_path / "bomb.eval", member)

    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, str(log_file))
        names = {e.filename for e in (await reader.entries()).entries}
        with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
            await read_recovery_summaries(reader, names)


@pytest.mark.parametrize("member", ["reductions.json", *_SUMMARY_MEMBERS])
def test_limit_is_inclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    log_file = _write_log(tmp_path / "edge.eval", member, 1)
    size = MIB + 2

    def read() -> None:
        if member == "reductions.json":
            read_eval_log(str(log_file), header_only=True)
        else:
            read_eval_log_sample_summaries(str(log_file))

    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(size))
    read()
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(size - 1))
    with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
        read()


@pytest.mark.parametrize("compression", [ZIP_STORED, ZIP_DEFLATED])
async def test_member_read_in_several_requests_is_bounded(
    tmp_path: Path, compression: int
) -> None:
    data = b'["' + os.urandom(MIB).hex().encode() + b'"]'
    path = tmp_path / "members.zip"
    with ZipFile(path, "w", compression=compression) as zip:
        zip.writestr("summaries.json", data)

    fs = _RecordingFilesystem()
    async with fs:
        reader = AsyncZipReader(fs, str(path))
        entry = await reader.get_member_entry("summaries.json")
        fs.read_sizes.clear()
        chunk = 64 * 1024
        assert await reader.read_member_fully(entry, len(data), chunk) == data
        assert len(fs.read_sizes) > 8
        with pytest.raises(DecompressedSizeError):
            await reader.read_member_fully(entry, len(data) - 1, chunk)
