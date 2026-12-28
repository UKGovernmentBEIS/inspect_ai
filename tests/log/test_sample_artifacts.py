"""Reading the artifacts an `.eval` log stores with a sample."""

import copy
import hashlib
import io
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from pydantic import ValidationError

from inspect_ai import Task, eval_async
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import file
from inspect_ai._util.zipfile import zipfile_compress_kwargs
from inspect_ai.dataset import Sample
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
    read_eval_log_samples,
    read_eval_log_samples_by_id_async,
    write_eval_log,
)
from inspect_ai.log._recorders.eval import artifact_member_name
from inspect_ai.util import sample_artifacts

CONTENT = b"git bundle \x00\xff" * 1000


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def listing(name: str, content: bytes) -> SampleArtifact:
    return SampleArtifact(name=name, size=len(content), sha256=digest(content))


def member(id: str, content: bytes) -> str:
    name = artifact_member_name(id, 1, digest(content))
    assert name is not None
    return name


def make_sample(id: int | str, artifacts: list[SampleArtifact] | None) -> EvalSample:
    return EvalSample(id=id, epoch=1, input="q", target="a", artifacts=artifacts)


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
    assert artifacts.list() == [listing("repo", CONTENT), listing("empty", b"")]
    assert await artifacts.read("repo") == CONTENT
    assert await artifacts.read("empty") == b""
    with pytest.raises(KeyError):
        await artifacts.read("other")


async def test_read_from_s3(s3_log_file: str) -> None:
    sample = await read_eval_log_sample_async(s3_log_file, "a/b")
    assert await sample_artifacts(sample).read("repo") == CONTENT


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


async def test_samples_returned_by_eval_have_a_source(tmp_path: Path) -> None:
    task = Task(dataset=[Sample(id="x", input="q", target="a")])
    [log] = await eval_async(task, model="mockllm/model", log_dir=str(tmp_path))
    assert log.samples
    assert log.samples[0]._artifact_source == (log.location, "x", 1)


async def test_source_survives_copies_edits_and_directory_changes(
    log_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(Path(log_file).parent)
    sample = await read_eval_log_sample_async("log.eval", 1)
    monkeypatch.chdir("/")
    renamed = sample.model_copy(update={"id": "renamed", "epoch": 2})
    for s in [sample, renamed, copy.deepcopy(sample)]:
        assert await sample_artifacts(s).read("repo") == CONTENT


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
        (CONTENT + b"x", "larger than"),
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
    await check_unreadable(corrupt_log, "Cannot read artifact")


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


def test_listing_in_sample_but_not_summary(log_file: str) -> None:
    sample = read_eval_log_sample(log_file, 1)
    assert "artifacts" not in sample.summary().model_dump()
    excluded = read_eval_log_sample(log_file, 1, exclude_fields={"artifacts"})
    assert excluded.artifacts is None
    assert sample_artifacts(excluded).list() == []


def test_listing_entry_is_immutable() -> None:
    artifact = listing("repo", CONTENT)
    with pytest.raises(ValidationError):
        setattr(artifact, "name", "other")
