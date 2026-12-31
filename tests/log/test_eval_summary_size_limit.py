"""Reading a log refuses reductions or summaries that expand past a size limit.

`reductions.json`, `summaries.json` and the journal's summary members are read
whole into memory, and a header-only read includes the reductions. Without a
limit a small crafted `.eval` file could exhaust memory when it is opened or
listed.
"""

import gc
import os
import struct
import tracemalloc
import zlib
from collections.abc import Callable
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import pytest

from inspect_ai import Task, eval
from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.compression import DecompressedSizeError
from inspect_ai.dataset import Sample
from inspect_ai.log import (
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalPlan,
    EvalResults,
    EvalSampleReductions,
    EvalSampleScore,
    EvalSpec,
    EvalStats,
    read_eval_log,
    read_eval_log_sample_summaries,
    write_eval_log,
)
from inspect_ai.log._file import read_eval_log_async, read_written_eval_log
from inspect_ai.log._recorders.eval import (
    MAX_HEADER_SIZE_ENV,
    MAX_SUMMARY_SIZE_ENV,
    EvalLogMemberTooLarge,
    EvalRecorder,
    LogStart,
    _read_all_summaries,
    _read_summary_member_json,
)
from inspect_ai.log._recover._read import (
    _read_journal_summaries as read_recovery_summaries,
)
from inspect_ai.scorer import match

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


def _write_understated_member(path: Path, member: str) -> Path:
    """A log whose `member` declares 2 bytes and expands to 8 MiB."""
    prefix = b"[]" if member in ("reductions.json", *_SUMMARY_MEMBERS) else b"{}"
    with ZipFile(path, "w", compression=ZIP_DEFLATED, compresslevel=9) as zip:
        if member not in ("header.json", "_journal/start.json"):
            zip.writestr("_journal/start.json", _START_JSON)
        zip.writestr(member, prefix + b" " * (8 * MIB))
    _understate_size(path, member, prefix)
    return path


def _refusal(read: Callable[[], object], env: str) -> tuple[ValueError, int]:
    """The error `read` raises, and the traced memory still held with it."""
    # once untraced, so lazily built caches are not counted
    with pytest.raises(ValueError, match=env):
        read()
    gc.collect()
    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match=env) as ex:
            read()
        error = ex.value
        del ex
        gc.collect()
        held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    return error, held


@pytest.mark.parametrize(
    "member,env",
    [
        ("reductions.json", MAX_SUMMARY_SIZE_ENV),
        ("summaries.json", MAX_SUMMARY_SIZE_ENV),
        ("_journal/summaries/1.json", MAX_SUMMARY_SIZE_ENV),
        ("header.json", MAX_HEADER_SIZE_ENV),
        ("_journal/start.json", MAX_HEADER_SIZE_ENV),
    ],
)
@pytest.mark.parametrize("source", ["path", "stream"])
def test_refused_member_is_not_kept_with_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str, env: str, source: str
) -> None:
    # the data decompressed before the refusal (up to the limit) is released
    # even while the error is kept, as a listing keeps an unreadable log's
    monkeypatch.setenv(env, str(4 * MIB))
    log_file = _write_understated_member(tmp_path / "bomb.eval", member)

    def read() -> None:
        if member in _SUMMARY_MEMBERS:
            if source == "path":
                read_eval_log_sample_summaries(str(log_file))
            else:
                with ZipFile(log_file) as zip:
                    _read_all_summaries(zip)
        else:
            _read(log_file, source, header_only=True)

    error, held = _refusal(read, env)

    assert error.__context__ is None
    assert held < MIB


def _log(status: str, reductions: bool) -> EvalLog:
    log = EvalLog.model_validate_json(_START_JSON)
    log.status = "success" if status == "success" else "started"
    if reductions:
        log.results = EvalResults()
        log.reductions = [
            EvalSampleReductions(
                scorer="scorer", samples=[EvalSampleScore(value=1, sample_id=1)]
            )
        ]
    return log


def test_writing_a_log_is_not_refused_for_its_own_reductions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a write that replaced the destination must not then report failure
    log_file = tmp_path / "log.eval"
    write_eval_log(_log("started", reductions=False), str(log_file))

    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, "16")
    write_eval_log(_log("success", reductions=True), str(log_file))

    # the limit still applies to reading the log back
    with pytest.raises(ValueError, match=MAX_SUMMARY_SIZE_ENV):
        read_eval_log(str(log_file), header_only=True)
    monkeypatch.delenv(MAX_SUMMARY_SIZE_ENV)
    written = read_eval_log(str(log_file), header_only=True)
    assert written.status == "success"
    assert written.reductions is not None and len(written.reductions) == 1


@pytest.mark.parametrize("header_only", [True, False])
async def test_finishing_a_log_is_not_refused_for_its_own_reductions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header_only: bool
) -> None:
    # the log a writer returns holds the reductions it wrote, whatever the
    # limit; reading the file is still refused
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, "16")
    source = _log("success", reductions=True)
    recorder = EvalRecorder(str(tmp_path))
    await recorder.log_init(source.eval, str(tmp_path / "log.eval"))
    await recorder.log_start(source.eval, source.plan)

    log = await recorder.log_finish(
        source.eval,
        "success",
        EvalStats(),
        source.results,
        source.reductions,
        header_only=header_only,
    )

    assert log.status == "success"
    assert log.reductions is not None
    assert [r.scorer for r in log.reductions] == ["scorer"]
    if not header_only:
        assert log.samples == []
    with pytest.raises(EvalLogMemberTooLarge, match=MAX_SUMMARY_SIZE_ENV):
        await read_eval_log_async(str(tmp_path / "log.eval"), header_only=True)


def test_eval_result_loads_its_samples_and_reductions_whatever_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, "16")

    [log] = eval(
        Task(dataset=[Sample(input="q", target="a")], scorer=match()),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )

    assert log.status == "success"
    assert log.samples is not None and len(log.samples) == 1
    assert log.reductions is not None and len(log.reductions) == 1
    # an explicit read of the path keeps the limit: the file there may no
    # longer be the one this process wrote
    with pytest.raises(EvalLogMemberTooLarge, match="reductions.json"):
        read_eval_log(log.location)


def test_reading_a_written_log_back_does_not_read_its_reductions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the reader behind the lazy lists skips the member; it does not read it
    # without a limit, so it is no way around the limit for another log
    log_file = _write_log(tmp_path / "big.eval", "reductions.json", 8)
    with ZipFile(log_file, "a") as zip:
        zip.writestr(
            "header.json",
            _log("success", reductions=True).model_dump_json(exclude={"reductions"}),
        )
    monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, str(MIB))

    tracemalloc.start()
    try:
        log = read_written_eval_log(str(log_file))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert log.reductions is None
    assert peak < 4 * MIB


@pytest.mark.parametrize("env", [MAX_SUMMARY_SIZE_ENV, MAX_HEADER_SIZE_ENV])
def test_refusal_is_a_distinct_error_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    member = "reductions.json" if env == MAX_SUMMARY_SIZE_ENV else "header.json"
    monkeypatch.setenv(env, str(MIB))
    log_file = _write_understated_member(tmp_path / "bomb.eval", member)

    with pytest.raises(EvalLogMemberTooLarge, match=env) as ex:
        read_eval_log(str(log_file), header_only=True)
    assert isinstance(ex.value, ValueError)


@pytest.mark.parametrize("member", ["reductions.json", "header.json"])
def test_member_whose_local_header_names_another_file_is_refused(
    tmp_path: Path, member: str
) -> None:
    # as ZipFile.open() refuses it: the directory's name for a member must be
    # the name in the member's own header
    log_file = tmp_path / "renamed.eval"
    with ZipFile(log_file, "w") as zip:
        zip.writestr("_journal/start.json", _START_JSON)
        zip.writestr(member, b"[]" if member == "reductions.json" else b"{}")
    raw = bytearray(log_file.read_bytes())
    with ZipFile(log_file) as zip:
        offset = zip.getinfo(member).header_offset + 30
    other = member.replace("json", "jsox").encode()
    raw[offset : offset + len(other)] = other
    log_file.write_bytes(bytes(raw))

    with open(log_file, "rb") as f, pytest.raises(BadZipFile, match="differ"):
        read_eval_log(f, header_only=True)


def _central_header_offset(raw: bytes | bytearray, member: str) -> int:
    return raw.rindex(b"PK\x01\x02", 0, raw.rindex(member.encode()))


@pytest.mark.parametrize(
    "flag,error", [(0x1, RuntimeError), (0x20, NotImplementedError)]
)
def test_encrypted_or_patched_member_is_refused(
    tmp_path: Path, flag: int, error: type[Exception]
) -> None:
    # as ZipFile.open() refuses them
    log_file = _write_log(tmp_path / "flagged.eval", "reductions.json", 0)
    raw = bytearray(log_file.read_bytes())
    central = _central_header_offset(raw, "reductions.json")
    (flags,) = struct.unpack_from("<H", raw, central + 8)
    struct.pack_into("<H", raw, central + 8, flags | flag)
    log_file.write_bytes(bytes(raw))

    with open(log_file, "rb") as f, pytest.raises(error):
        read_eval_log(f, header_only=True)


@pytest.mark.skipif(
    not hasattr(ZipInfo, "_end_offset"),
    reason="this Python's zipfile does not record where the next member starts",
)
def test_member_that_overlaps_the_next_one_is_refused(tmp_path: Path) -> None:
    log_file = tmp_path / "overlap.eval"
    with ZipFile(log_file, "w", compression=ZIP_STORED) as zip:
        zip.writestr("_journal/start.json", _START_JSON)
        zip.writestr("reductions.json", b"[" + b" " * 256 + b"]")
        zip.writestr("zz.json", b"{}")
    raw = bytearray(log_file.read_bytes())
    with ZipFile(log_file) as zip:
        inside = zip.getinfo("reductions.json").header_offset + 64
    # the directory now says the next member starts inside reductions.json
    struct.pack_into("<L", raw, _central_header_offset(raw, "zz.json") + 42, inside)
    log_file.write_bytes(bytes(raw))

    with open(log_file, "rb") as f, pytest.raises(BadZipFile, match="Overlapped"):
        read_eval_log(f, header_only=True)
