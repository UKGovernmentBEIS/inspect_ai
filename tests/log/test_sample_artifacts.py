"""Reading the artifacts an `.eval` log stores with a sample."""

import copy
import errno
import hashlib
import io
import json
import os
import struct
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import anyio
import pytest
from pydantic import ValidationError

from inspect_ai import Task, eval_async
from inspect_ai._util._async import current_async_backend
from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import (
    AsyncFilesystem,
    SuffixResult,
    _current_async_fs,
)
from inspect_ai._util.file import file
from inspect_ai._util.registry import _registry
from inspect_ai._util.zipfile import zipfile_compress_kwargs
from inspect_ai.dataset import Sample
from inspect_ai.hooks import Hooks, SampleEnd, hooks
from inspect_ai.log import (
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalSample,
    EvalSpec,
    SampleArtifact,
    read_eval_log,
    read_eval_log_async,
    read_eval_log_sample,
    read_eval_log_sample_async,
    read_eval_log_sample_summaries_async,
    read_eval_log_samples,
    read_eval_log_samples_by_id_async,
    write_eval_log,
)
from inspect_ai.log._log import ArtifactSource
from inspect_ai.log._recorders import eval as eval_recorder
from inspect_ai.log._recorders.eval import artifact_member_name
from inspect_ai.util import SampleArtifacts, sample_artifacts

CONTENT = b"git bundle \x00\xff" * 1000
MIB = 1024 * 1024


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def listing(name: str, content: bytes) -> SampleArtifact:
    return SampleArtifact(name=name, size=len(content), sha256=digest(content))


def member(id: str, content: bytes, epoch: int = 1) -> str:
    name = artifact_member_name(id, epoch, digest(content))
    assert name is not None
    return name


def make_sample(
    id: int | str, artifacts: list[SampleArtifact] | None, epoch: int = 1
) -> EvalSample:
    return EvalSample(
        id=id,
        epoch=epoch,
        input="q",
        target="a",
        artifacts=artifacts,
        uuid=f"{id}-{epoch}",
    )


def write_log(
    location: str,
    samples: list[EvalSample],
    members: dict[str, bytes],
    compression: int = zipfile_compress_kwargs["compression"],
) -> str:
    """Write a log, then add artifact members to its zip."""
    log = EvalLog(
        status="success",
        eval=EvalSpec(
            created="2026-12-28T00:00:00+00:00",
            task="task",
            model="mockllm/model",
            dataset=EvalDataset(sample_ids=[sample.id for sample in samples]),
            config=EvalConfig(epochs=1),
        ),
        samples=samples,
    )
    write_eval_log(log, location)
    if members:
        with file(location, "rb") as f:
            data = io.BytesIO(f.read())
        with ZipFile(data, "a", compression=compression) as zip:
            for name, content in members.items():
                zip.writestr(name, content)
        with file(location, "wb") as f:
            f.write(data.getvalue())
    return location


@pytest.fixture
def log_file(tmp_path: Path) -> str:
    return write_log(
        str(tmp_path / "log.eval"),
        [make_sample(1, [listing("repo", CONTENT), listing("empty", b"")])],
        {member("1", CONTENT): CONTENT, member("1", b""): b""},
    )


@pytest.fixture
def s3_log_file(mock_s3: None) -> str:
    return write_log(
        "s3://test-bucket/artifacts.eval",
        [make_sample("a/b", [listing("repo", CONTENT)])],
        {member("a/b", CONTENT): CONTENT},
    )


async def test_list_and_read(log_file: str) -> None:
    artifacts = sample_artifacts(await read_eval_log_sample_async(log_file, 1))
    assert isinstance(artifacts, SampleArtifacts)
    # the caller owns the returned list
    artifacts.list().clear()
    assert artifacts.list() == [listing("repo", CONTENT), listing("empty", b"")]
    assert await artifacts.read("repo") == CONTENT
    assert await artifacts.read("empty") == b""
    with pytest.raises(KeyError):
        await artifacts.read("other")


async def test_read_from_s3(s3_log_file: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Inspect's own setting: with it on trio, s3fs filesystems are refused
    monkeypatch.setenv("INSPECT_ASYNC_BACKEND", current_async_backend() or "asyncio")
    sample = await read_eval_log_sample_async(s3_log_file, "a/b")
    async with AsyncFilesystem() as fs:
        [by_id] = await read_eval_log_samples_by_id_async(s3_log_file, [("a/b", 1)])
        reader = AsyncZipReader(fs, s3_log_file)
        shared = await read_eval_log_sample_async(s3_log_file, "a/b", reader=reader)
    # the filesystem and reader these came from are closed
    for s in [sample, by_id, shared]:
        assert await sample_artifacts(s).read("repo") == CONTENT


@pytest.fixture
def s3_log(s3_log_file: str) -> EvalLog:
    # read here, as s3fs downloads need asyncio
    return read_eval_log(s3_log_file)


async def test_read_after_full_s3_read(s3_log: EvalLog) -> None:
    """The source is the S3 log, not the temporary copy a full read parses."""
    assert s3_log.samples
    assert await sample_artifacts(s3_log.samples[0]).read("repo") == CONTENT


async def test_async_readers_give_samples_a_source(log_file: str) -> None:
    log = await read_eval_log_async(log_file)
    resolved = await read_eval_log_async(log_file, resolve_attachments=True)
    partial = await read_eval_log_async(log_file, exclude_fields={"events"})
    async with AsyncFilesystem():
        by_id = await read_eval_log_samples_by_id_async(log_file, [(1, 1)])
    assert log.samples and resolved.samples and partial.samples
    for sample in [log.samples[0], resolved.samples[0], partial.samples[0], by_id[0]]:
        assert await sample_artifacts(sample).read("repo") == CONTENT


def test_sync_readers_give_samples_a_source(log_file: str) -> None:
    samples = [
        read_eval_log_sample(log_file, 1),
        *read_eval_log_samples(log_file),
        *(read_eval_log(log_file).samples or []),
    ]
    assert [s._artifact_source for s in samples] == [(log_file, "1", 1)] * 3


@pytest.fixture
def ended_samples() -> Iterator[list[EvalSample]]:
    """The samples passed to a sample-end hook."""
    ended: list[EvalSample] = []

    @hooks("sample_artifacts_test", description="Collect ended samples")
    class CollectSamples(Hooks):
        async def on_sample_end(self, data: SampleEnd) -> None:
            ended.append(data.sample)

    yield ended
    for key in [key for key in _registry if key.endswith("sample_artifacts_test")]:
        del _registry[key]


async def test_samples_returned_by_eval_have_a_source(
    tmp_path: Path, ended_samples: list[EvalSample]
) -> None:
    task = Task(dataset=[Sample(id="x", input="q", target="a")])
    [log] = await eval_async(task, model="mockllm/model", log_dir=str(tmp_path))
    assert log.samples
    assert log.samples[0]._artifact_source == (log.location, "x", 1)
    # the in-process sample has none, though its log is now written
    assert [sample._artifact_source for sample in ended_samples] == [None]


@pytest.mark.skipif(os.name == "nt", reason="':' is not allowed in a file name")
@pytest.mark.parametrize("name", ["log.eval", "run:part.eval"])
async def test_source_survives_copies_and_directory_changes(
    name: str, log_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    Path(log_file).rename(Path(log_file).with_name(name))
    monkeypatch.chdir(Path(log_file).parent)
    sample = await read_eval_log_sample_async(name, 1)
    log = await read_eval_log_async(name)
    assert log.samples
    monkeypatch.chdir("/")
    renamed = sample.model_copy(update={"id": "renamed", "epoch": 2})
    for s in [sample, log.samples[0], renamed, copy.deepcopy(sample)]:
        assert await sample_artifacts(s).read("repo") == CONTENT


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege")
@pytest.mark.parametrize("relative", [True, False])
async def test_link_is_followed_when_the_artifact_is_read(
    relative: bool, log_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = Path(log_file).with_name("latest.eval")
    link.symlink_to(log_file)
    monkeypatch.chdir(link.parent)
    sample = await read_eval_log_sample_async("latest.eval" if relative else link, 1)
    replacement = Path(log_file).rename(link.with_name("new.eval"))
    link.unlink()
    link.symlink_to(replacement)
    assert await sample_artifacts(sample).read("repo") == CONTENT


@pytest.mark.parametrize("url", ["s3://bucket/logs/run.eval/", "https://h/a?b=/c/"])
def test_source_keeps_a_url_as_given(url: str) -> None:
    sample = make_sample(1, None)
    eval_recorder._set_artifact_sources([sample], url)
    assert sample._artifact_source == (url, "1", 1)


@pytest.fixture
def two_epoch_log(tmp_path: Path) -> str:
    contents = {1: b"first", 2: b"second"}
    return write_log(
        str(tmp_path / "log.eval"),
        [make_sample(1, [listing("repo", c)], e) for e, c in contents.items()],
        {member("1", c, e): c for e, c in contents.items()},
    )


async def test_each_epoch_reads_its_own_artifact(two_epoch_log: str) -> None:
    by_id = await read_eval_log_sample_async(two_epoch_log, 1, epoch=2)
    by_uuid = await read_eval_log_sample_async(two_epoch_log, uuid="1-2")
    for sample in [by_id, by_uuid]:
        assert await sample_artifacts(sample).read("repo") == b"second"


@pytest.mark.parametrize("origin", ["built", "validated", "json log", "stream"])
async def test_sample_without_a_source(
    origin: str, log_file: str, tmp_path: Path
) -> None:
    sample = await read_eval_log_sample_async(log_file, 1)
    if origin == "built":
        sample = make_sample(1, sample.artifacts)
    elif origin == "validated":
        sample = EvalSample.model_validate_json(sample.model_dump_json())
    else:
        if origin == "json log":
            json_file = tmp_path / "log.json"
            log = await read_eval_log_async(log_file)
            json_file.write_text(log.model_dump_json())
            log = await read_eval_log_async(json_file)
        else:
            with open(log_file, "rb") as f:
                log = await read_eval_log_async(f)
        assert log.samples
        sample = log.samples[0]

    artifacts = sample_artifacts(sample)
    assert [a.name for a in artifacts.list()] == ["repo", "empty"]
    for name in ["repo", "other"]:
        with pytest.raises(ValueError, match="not read from an .eval file"):
            await artifacts.read(name)


async def check_unreadable(log_file: str, match: str) -> None:
    """The sample still reads, and its artifact raises, naming what failed."""
    sample = await read_eval_log_sample_async(log_file, 1)
    with pytest.raises(ValueError, match=match) as ex:
        await sample_artifacts(sample).read("repo")
    for part in ["'repo'", "sample 1 (epoch 1)", log_file]:
        assert part in str(ex.value)


@pytest.fixture
def tampered_log(tmp_path: Path, request: pytest.FixtureRequest) -> str:
    """A log whose artifact member is missing or holds something else."""
    stored: bytes | None = request.param
    members = {} if stored is None else {member("1", CONTENT): stored}
    return write_log(
        str(tmp_path / "log.eval"),
        [make_sample(1, [listing("repo", CONTENT)])],
        members,
    )


@pytest.mark.parametrize(
    "tampered_log,match",
    [
        (None, "does not hold its content"),
        (b"x" * len(CONTENT), "does not match"),
        (CONTENT[:-1], "does not match"),
        (CONTENT + b"x", "larger than its listed size"),
    ],
    indirect=["tampered_log"],
)
async def test_content_is_verified(tampered_log: str, match: str) -> None:
    await check_unreadable(tampered_log, match)


@pytest.fixture(
    params=[ZIP_STORED, ZIP_DEFLATED, zipfile_compress_kwargs["compression"]]
)
def corrupt_log(tmp_path: Path, request: pytest.FixtureRequest) -> str:
    """A log whose artifact member has damaged bytes."""
    name = member("1", CONTENT)
    path = write_log(
        str(tmp_path / "log.eval"),
        [make_sample(1, [listing("repo", CONTENT)])],
        {name: CONTENT},
        compression=request.param,
    )
    with ZipFile(path) as zip:
        info = zip.getinfo(name)
    data = bytearray(Path(path).read_bytes())
    start = info.header_offset + 30 + len(name)
    data[start : start + info.compress_size] = b"\xff" * info.compress_size
    Path(path).write_bytes(data)
    return path


async def test_corrupt_member(corrupt_log: str) -> None:
    await check_unreadable(corrupt_log, "does not match|is damaged")


def edit_directory_entry(path: str, name: str, field: int, value: int) -> None:
    """Overwrite a 4-byte or 2-byte field of a member's central directory entry."""
    data = bytearray(Path(path).read_bytes())
    start = data.index(name.encode(), data.index(b"PK\x01\x02")) - 46
    struct.pack_into("<H" if field == METHOD else "<I", data, start + field, value)
    Path(path).write_bytes(data)


METHOD, UNCOMPRESSED_SIZE, OFFSET = 10, 24, 42


async def test_unsupported_compression_method(log_file: str) -> None:
    edit_directory_entry(log_file, member("1", CONTENT), METHOD, 99)
    await check_unreadable(log_file, "is damaged")


async def test_member_offset_past_the_end(log_file: str) -> None:
    edit_directory_entry(log_file, member("1", CONTENT), OFFSET, 2**31)
    await check_unreadable(log_file, "is damaged")


@pytest.fixture
def s3_log_with_bad_offset(mock_s3: None, log_file: str) -> str:
    edit_directory_entry(log_file, member("1", CONTENT), OFFSET, 2**31)
    location = "s3://test-bucket/bad-offset.eval"
    with file(location, "wb") as f:
        f.write(Path(log_file).read_bytes())
    return location


async def test_member_offset_past_the_end_on_s3(s3_log_with_bad_offset: str) -> None:
    await check_unreadable(s3_log_with_bad_offset, "is damaged")


async def test_log_replaced_by_a_directory(log_file: str) -> None:
    sample = await read_eval_log_sample_async(log_file, 1)
    Path(log_file).unlink()
    Path(log_file).mkdir()
    with pytest.raises(ValueError, match="is damaged"):
        await sample_artifacts(sample).read("repo")


async def test_access_errors_are_not_translated(
    log_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = await read_eval_log_sample_async(log_file, 1)

    async def denied(*args: Any) -> SuffixResult:
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(AsyncFilesystem, "read_file_suffix", denied)
    with pytest.raises(PermissionError):
        await sample_artifacts(sample).read("repo")


async def test_errors_omit_url_credentials(
    log_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://user:hidden1@host/log.eval?X-Amz-Signature=hidden2"
    sample = make_sample(2, [listing("repo", CONTENT)])
    sample._artifact_source = ArtifactSource(url, "2", 1)
    read_suffix = AsyncFilesystem.read_file_suffix
    read_bytes = AsyncFilesystem.read_file_bytes_fully

    async def serve_log(fs: AsyncFilesystem, _: str, size: int) -> SuffixResult:
        return await read_suffix(fs, log_file, size)

    async def missing(fs: AsyncFilesystem, name: str, size: int) -> SuffixResult:
        raise FileNotFoundError(errno.ENOENT, "missing", name)

    async def invalid(fs: AsyncFilesystem, name: str, size: int) -> SuffixResult:
        raise ValueError(f"cannot parse {name}")

    monkeypatch.setattr(
        AsyncFilesystem,
        "read_file_bytes_fully",
        lambda fs, _, *args, **kwargs: read_bytes(fs, log_file, *args, **kwargs),
    )
    for respond in [serve_log, missing, invalid]:
        monkeypatch.setattr(AsyncFilesystem, "read_file_suffix", respond)
        with pytest.raises(ValueError, match="host/log.eval") as ex:
            await sample_artifacts(sample).read("repo")
        assert "hidden" not in "".join(traceback.format_exception(ex.value))


class ReadLog:
    """The byte ranges read from a log."""

    def __init__(self) -> None:
        self.sizes: list[int] = []

    def take(self) -> int:
        total = sum(self.sizes)
        self.sizes.clear()
        return total


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> ReadLog:
    log = ReadLog()
    read_bytes = AsyncFilesystem.read_file_bytes_fully

    async def record(
        fs: AsyncFilesystem, name: str, start: int, end: int, **kwargs: Any
    ) -> bytes:
        data = await read_bytes(fs, name, start, end, **kwargs)
        log.sizes.append(len(data))
        return data

    monkeypatch.setattr(AsyncFilesystem, "read_file_bytes_fully", record)
    return log


@pytest.fixture
def large_log(tmp_path: Path) -> str:
    """A log with two artifacts that do not compress."""
    contents = {"one": os.urandom(4 * MIB), "two": os.urandom(4 * MIB)}
    return write_log(
        str(tmp_path / "log.eval"),
        [make_sample(1, [listing(name, c) for name, c in contents.items()])],
        {member("1", c): c for c in contents.values()},
    )


async def test_only_the_requested_artifact_is_read(
    large_log: str, reads: ReadLog
) -> None:
    await read_eval_log_async(large_log, header_only=True)
    await read_eval_log_sample_summaries_async(large_log)
    sample = await read_eval_log_sample_async(large_log, 1)
    artifacts = sample_artifacts(sample)
    artifacts.list()
    assert 0 < reads.take() < MIB
    assert len(await artifacts.read("one")) == 4 * MIB
    assert 4 * MIB < reads.take() < 5 * MIB


async def test_reading_stops_at_the_listed_size(
    tmp_path: Path, large_log: str, reads: ReadLog
) -> None:
    """The archive understates a member's size to match its listing."""
    sample = await read_eval_log_sample_async(large_log, 1)
    assert sample.artifacts
    [one, _] = sample.artifacts
    sample.artifacts = [one.model_copy(update={"size": 1000})]
    name = artifact_member_name("1", 1, one.sha256)
    assert name is not None
    edit_directory_entry(large_log, name, UNCOMPRESSED_SIZE, 1000)
    reads.take()
    with pytest.raises(ValueError, match="larger than its listed size"):
        await sample_artifacts(sample).read("one")
    assert reads.take() < 2 * MIB


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
@pytest.mark.parametrize("nested", [False, True])
async def test_interrupted_read_closes_only_its_own_filesystem(
    outcome: str, nested: bool, s3_log_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = await read_eval_log_sample_async(s3_log_file, "a/b")
    closed: list[AsyncFilesystem] = []
    used: list[AsyncFilesystem] = []
    reading = anyio.Event()
    close = AsyncFilesystem.close
    read_bytes = AsyncFilesystem.read_file_bytes_fully

    async def record_close(fs: AsyncFilesystem) -> None:
        await close(fs)
        closed.append(fs)

    async def interrupt(fs: AsyncFilesystem, *args: Any, **kwargs: Any) -> bytes:
        # a real client is open by now
        await read_bytes(fs, *args, **kwargs)
        used.append(fs)
        reading.set()
        if outcome == "cancelled":
            await anyio.sleep_forever()
        raise ConnectionError("lost")

    async def interrupted_read() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(AsyncFilesystem, "close", record_close)
            patch.setattr(AsyncFilesystem, "read_file_bytes_fully", interrupt)
            if outcome == "failed":
                with pytest.raises(ConnectionError):
                    await sample_artifacts(sample).read("repo")
            else:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(sample_artifacts(sample).read, "repo")
                    await reading.wait()
                    tg.cancel_scope.cancel()

    if nested:
        async with AsyncFilesystem() as outer:
            await interrupted_read()
            assert used == [outer] and closed == []
            assert _current_async_fs.get() is outer
            assert await sample_artifacts(sample).read("repo") == CONTENT
    else:
        await interrupted_read()
        assert closed == used
        assert _current_async_fs.get() is None


async def test_log_deleted_after_reading_sample(log_file: str) -> None:
    sample = await read_eval_log_sample_async(log_file, 1)
    Path(log_file).unlink()
    with pytest.raises(ValueError, match="no longer exists"):
        await sample_artifacts(sample).read("repo")


@pytest.fixture(params=[digest(CONTENT).upper(), "../" + digest(CONTENT), ""])
def bad_digest_log(tmp_path: Path, request: pytest.FixtureRequest) -> str:
    artifact = SampleArtifact(name="repo", size=len(CONTENT), sha256=request.param)
    return write_log(
        str(tmp_path / "log.eval"),
        [make_sample(1, [artifact])],
        {f"artifacts/1_epoch_1/{request.param}": CONTENT},
    )


async def test_listed_digest_that_names_no_member(bad_digest_log: str) -> None:
    await check_unreadable(bad_digest_log, "does not hold its content")


@pytest.mark.parametrize(
    "id,key",
    [
        ("Az0._-", "Az0._-_epoch_3"),
        ("a_epoch_1/x", "a_epoch_1%2Fx_epoch_3"),
        ("a~b%é", "a%7Eb%25%C3%A9_epoch_3"),
        ("", "_epoch_3"),
    ],
)
def test_member_name(id: str, key: str) -> None:
    sha256 = digest(CONTENT)
    assert artifact_member_name(id, 3, sha256) == f"artifacts/{key}/{sha256}"


@pytest.fixture
def two_sample_log(tmp_path: Path) -> str:
    """Two samples with the same artifact, stored under one of them only."""
    return write_log(
        str(tmp_path / "log.eval"),
        [make_sample(id, [listing("repo", CONTENT)]) for id in ["a", "a_epoch_1/x"]],
        {member("a_epoch_1/x", CONTENT): CONTENT},
    )


async def test_member_belongs_to_one_sample(two_sample_log: str) -> None:
    owner = await read_eval_log_sample_async(two_sample_log, "a_epoch_1/x")
    assert await sample_artifacts(owner).read("repo") == CONTENT
    other = await read_eval_log_sample_async(two_sample_log, "a")
    with pytest.raises(ValueError, match="does not hold its content"):
        await sample_artifacts(other).read("repo")


async def test_log_rewritten_after_reading_sample(log_file: str) -> None:
    """A sample keeps its listing, read against what the log holds now."""
    before = await read_eval_log_sample_async(log_file, 1)
    new = b"replacement"

    # a superseding record, with the earlier record's member left in the log
    data = json.loads(make_sample(1, [listing("repo", new)]).model_dump_json())
    with ZipFile(log_file, "a") as zip:
        zip.writestr(member("1", new), new)
        with pytest.warns(UserWarning, match="Duplicate name"):
            zip.writestr("samples/1_epoch_1.json", json.dumps(data))
    after = await read_eval_log_sample_async(log_file, 1)
    assert sample_artifacts(after).list() == [listing("repo", new)]
    assert await sample_artifacts(after).read("repo") == new
    assert await sample_artifacts(before).read("repo") == CONTENT

    # the same log without the earlier member
    Path(log_file).unlink()
    with ZipFile(log_file, "w") as zip:
        zip.writestr(member("1", new), new)
    with pytest.raises(ValueError, match="does not hold its content"):
        await sample_artifacts(before).read("repo")


def test_source_does_not_affect_equality(log_file: str) -> None:
    sample = read_eval_log_sample(log_file, 1)
    parsed = EvalSample.model_validate_json(sample.model_dump_json())
    assert parsed._artifact_source is None
    assert sample == parsed and parsed == sample
    assert sample._artifact_source is not None

    assert sample != parsed.model_copy(update={"input": "other"})
    assert sample != parsed.model_copy(update={"artifacts": None})
    assert sample != "sample"
    parsed._attachment_state = "full"
    assert sample != parsed


def test_only_the_listing_is_serialized(log_file: str) -> None:
    sample = read_eval_log_sample(log_file, 1)
    data = json.loads(sample.model_dump_json())
    assert data["artifacts"] == [
        {"name": "repo", "size": len(CONTENT), "sha256": digest(CONTENT)},
        {"name": "empty", "size": 0, "sha256": digest(b"")},
    ]
    assert set(data) == set(EvalSample.model_fields)
    assert "artifacts" not in sample.summary().model_dump()

    del data["artifacts"][0]["sha256"]
    with pytest.raises(ValidationError, match="sha256"):
        EvalSample.model_validate(data)


async def test_excluded_listing(log_file: str) -> None:
    sample = await read_eval_log_sample_async(log_file, 1, exclude_fields={"artifacts"})
    assert sample.artifacts is None
    assert sample_artifacts(sample).list() == []
    with pytest.raises(KeyError):
        await sample_artifacts(sample).read("repo")


def test_listing_entry_is_immutable() -> None:
    artifact = listing("repo", CONTENT)
    with pytest.raises(ValidationError):
        setattr(artifact, "name", "other")
