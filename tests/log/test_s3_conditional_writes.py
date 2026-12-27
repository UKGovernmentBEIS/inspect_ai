import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import boto3
import pytest
from test_helpers.utils import skip_if_trio

from inspect_ai import Task, eval, eval_set
from inspect_ai._util.error import WriteConflictError
from inspect_ai.dataset import Sample
from inspect_ai.log import (
    EvalLog,
    WriteEvalLogResult,
    convert_eval_logs,
    read_eval_log,
    read_eval_log_async,
    recover_eval_log,
    write_eval_log,
    write_eval_log_async,
)


@pytest.fixture
def sample_log():
    """Fixture to provide a sample log for testing."""
    log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.json")
    log = read_eval_log(log_file)
    log.location = None
    return log


@pytest.mark.parametrize("delimiter", ["#", "?"])
@pytest.mark.parametrize("header_only", [False, True])
def test_s3_ambiguous_read(
    sample_log: EvalLog, mock_s3: None, delimiter: str, header_only: bool
) -> None:
    write_eval_log(sample_log, "s3://test-bucket/run.eval")
    boto3.client("s3").copy_object(
        Bucket="test-bucket", Key="run", CopySource="test-bucket/run.eval"
    )
    location = f"s3://test-bucket/run{delimiter}1.eval"
    with pytest.raises(ValueError) as error:
        read_eval_log(location, header_only=header_only)
    assert location in str(error.value)


@pytest.mark.parametrize("delimiter", ["#", "?"])
@pytest.mark.parametrize("operation", ["eval", "eval_set", "eval_file", "json_file"])
def test_s3_ambiguous_write(
    sample_log: EvalLog, mock_s3: None, delimiter: str, operation: str
) -> None:
    s3 = boto3.client("s3")
    prefix = f"{operation}/"
    location = f"s3://test-bucket/{prefix}run{delimiter}1"
    if operation.endswith("_file"):
        location += "." + operation.removesuffix("_file")
        s3.put_object(Bucket="test-bucket", Key=prefix + "run", Body=b"keep")

    def objects() -> dict[str, str]:
        result = s3.list_objects_v2(Bucket="test-bucket")
        return {obj["Key"]: obj["ETag"] for obj in result.get("Contents", [])}

    before = objects()
    with pytest.raises(ValueError) as error:
        if operation.endswith("_file"):
            write_eval_log(sample_log, location)
        else:
            task = Task(dataset=[Sample(input="hi")], solver=[])
            run = eval if operation == "eval" else eval_set
            run(task, model="mockllm/model", log_dir=location)
    assert location in str(error.value)
    assert objects() == before


@pytest.mark.parametrize("scheme", ["s3", "s3a", "convert", "recover"])
def test_s3_ambiguous_write_does_not_create_bucket(
    scheme: str,
    tmp_path: Path,
    sample_log: EvalLog,
    mock_s3: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setattr("s3fs.S3FileSystem.cachable", False)
    s3 = boto3.client("s3")
    bucket = f"new-{scheme}"
    source = tmp_path / "run#1.json"
    if scheme == "convert":
        write_eval_log(sample_log, str(source))
    elif scheme == "recover":
        source = tmp_path / "crashed.eval"
        sample_log.status = "started"
        write_eval_log(sample_log, str(source))
    with pytest.raises(ValueError, match="run#1"):
        if scheme == "convert":
            convert_eval_logs(str(source), "eval", f"s3://{bucket}")
        elif scheme == "recover":
            recover_eval_log(
                str(source), output=f"s3://{bucket}/run#1.eval", allow_no_buffer=True
            )
        else:
            write_eval_log(sample_log, f"{scheme}://{bucket}/run#1.eval")
    assert bucket not in {b["Name"] for b in s3.list_buckets()["Buckets"]}


def test_s3_ambiguous_buffer_cleanup(mock_s3: None) -> None:
    s3 = boto3.client("s3")
    prefix = "cleanup/.buffer/"
    preserve = ("a#1", "a?1", r"a#1\z", r"a?1\z")
    for name in (*preserve, "z"):
        s3.put_object(
            Bucket="test-bucket", Key=f"{prefix}{name}/manifest.json", Body=b"{}"
        )

    task = Task(dataset=[Sample(input="hi")], solver=[])
    eval(task, model="mockllm/model", log_dir="s3://test-bucket/cleanup")

    result = s3.list_objects_v2(Bucket="test-bucket", Prefix=prefix)
    assert {obj["Key"] for obj in result.get("Contents", [])} == {
        f"{prefix}{name}/manifest.json" for name in preserve
    }


@pytest.mark.parametrize("name", ["ordinary", "with space", "100%23"])
def test_s3_literal_key(sample_log: EvalLog, mock_s3: None, name: str) -> None:
    location = f"s3://test-bucket/{name}.eval"
    write_eval_log(sample_log, location)
    boto3.client("s3").head_object(Bucket="test-bucket", Key=f"{name}.eval")
    assert read_eval_log(location).eval.task == sample_log.eval.task


def test_s3_versioned_header(mock_s3: None) -> None:
    s3 = boto3.client("s3")
    bucket = "versioned-logs"
    s3.create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "us-west-1"}
    )
    s3.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    data = Path("tests/log/test_eval_log/log_formats.json").read_bytes()
    version = s3.put_object(Bucket=bucket, Key="run.json", Body=data)["VersionId"]
    s3.put_object(Bucket=bucket, Key="run.json", Body=b"invalid")
    location = f"s3://{bucket}/run.json?versionId={version}"
    assert read_eval_log(location, format="json", header_only=True).eval.task


@pytest.fixture
def temp_dir():
    """Fixture to create a temporary directory."""
    with tempfile.TemporaryDirectory() as tmpdirname:
        yield Path(tmpdirname)


@pytest.fixture
def s3_eval_log_for_header_edit(sample_log, mock_s3) -> str:
    """Create the existing S3 object required by a header-only edit."""
    log_path = "s3://test-bucket/test_async_header_only.eval"
    write_eval_log(sample_log, log_path)
    return log_path


@pytest.mark.parametrize("format", ["json", "eval"])
def test_read_eval_log_returns_no_etag_for_local_path(sample_log, temp_dir, format):
    """Test that ETag is None for local files in different formats."""
    local_path = temp_dir / f"test.{format}"
    result = write_eval_log(sample_log, local_path)

    log = read_eval_log(local_path)

    assert isinstance(result, WriteEvalLogResult)
    assert result.etag is None
    assert log.etag is None
    assert log.eval.task == sample_log.eval.task


@pytest.mark.parametrize("format", ["json", "eval"])
def test_read_eval_log_returns_etag_for_s3_path(sample_log, mock_s3, format):
    """Test that ETag is populated when reading from S3 in different formats."""
    log_path = f"s3://test-bucket/test_etag.{format}"
    result = write_eval_log(sample_log, log_path)

    log = read_eval_log(log_path)

    assert result.etag == log.etag
    assert log.etag is not None
    assert isinstance(log.etag, str)
    assert len(log.etag) > 0
    assert log.eval.task == sample_log.eval.task

    # ETag should be the same for the same content
    log2 = read_eval_log(log_path)
    assert log.etag == log2.etag
    assert log.model_dump_json() == log2.model_dump_json()


def test_unconditional_s3_json_write_is_traced(
    sample_log, mock_s3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standard S3 JSON writes retain the existing Log Write trace."""
    from inspect_ai.log._recorders import json as json_recorder

    log_path = "s3://test-bucket/test_trace.json"
    actions: list[tuple[str, str]] = []

    @contextmanager
    def record_trace(logger, action: str, detail: str) -> Iterator[None]:
        actions.append((action, detail))
        yield

    monkeypatch.setattr(json_recorder, "trace_action", record_trace)

    result = write_eval_log(sample_log, log_path)

    assert result.etag is not None
    assert actions == [("Log Write", log_path)]


def test_s3_eval_header_only_write_is_traced(
    sample_log, s3_eval_log_for_header_edit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unconditional header-only .eval S3 uploads emit a Log Write trace."""
    from inspect_ai.log._recorders import eval as eval_recorder

    actions: list[tuple[str, str]] = []

    @contextmanager
    def record_trace(logger, action: str, detail: str) -> Iterator[None]:
        actions.append((action, detail))
        yield

    monkeypatch.setattr(eval_recorder, "trace_action", record_trace)

    result = write_eval_log(sample_log, s3_eval_log_for_header_edit, header_only=True)

    assert result.etag is not None
    assert actions == [("Log Write", s3_eval_log_for_header_edit)]


def test_s3_eval_header_only_missing_object_raises_file_not_found(
    sample_log, mock_s3
) -> None:
    """Missing S3 header-edit targets preserve FileNotFoundError semantics."""
    with pytest.raises(FileNotFoundError):
        write_eval_log(
            sample_log,
            "s3://test-bucket/missing_header.eval",
            header_only=True,
        )


@pytest.mark.parametrize("format", ["json", "eval"])
def test_s3_conditional_write_success(sample_log, mock_s3, format):
    """Test successful conditional write when ETag matches in different formats."""
    log_path = f"s3://test-bucket/test_conditional.{format}"

    if sample_log.eval.metadata is None:
        sample_log.eval.metadata = {}

    write_eval_log(sample_log, log_path)

    log = read_eval_log(log_path)

    # Modify the log
    if log.eval.metadata is None:
        log.eval.metadata = {}
    log.eval.metadata["test"] = f"{format}_format_conditional"

    # conditional write with matching ETag should succeed
    result = write_eval_log(log, log_path, if_match_etag=log.etag)

    # verify the write succeeded
    new_log = read_eval_log(log_path)
    assert result.etag == new_log.etag
    assert result.etag != log.etag
    assert new_log.eval.metadata is not None
    assert new_log.eval.metadata["test"] == f"{format}_format_conditional"


@pytest.mark.parametrize("format", ["json", "eval"])
def test_returned_etag_supports_chained_conditional_writes(sample_log, mock_s3, format):
    """Test that returned ETags support consecutive conditional writes."""
    log_path = f"s3://test-bucket/test_chained_conditional.{format}"

    initial = write_eval_log(sample_log, log_path)
    assert initial.etag is not None

    sample_log.eval.metadata = {"version": 2}
    second = write_eval_log(sample_log, log_path, if_match_etag=initial.etag)
    assert second.etag is not None
    assert second.etag != initial.etag

    sample_log.eval.metadata = {"version": 3}
    third = write_eval_log(sample_log, log_path, if_match_etag=second.etag)
    assert third.etag is not None
    assert third.etag != second.etag

    persisted = read_eval_log(log_path)
    assert persisted.etag == third.etag
    assert persisted.eval.metadata == {"version": 3}

    with pytest.raises(WriteConflictError):
        write_eval_log(sample_log, log_path, if_match_etag=initial.etag)


@pytest.mark.parametrize("format", ["json", "eval"])
def test_unconditional_write_returns_its_own_etag_during_race(
    sample_log, mock_s3, monkeypatch, format
):
    """A later writer must not change the ETag returned by this write."""
    from inspect_ai._util.asyncfiles import AsyncFilesystem

    log_path = f"s3://test-bucket/test_atomic_write_etag.{format}"
    upload_method = "write_file" if format == "json" else "write_file_streaming"
    original_upload = getattr(AsyncFilesystem, upload_method)
    later_etag = None

    async def racing_upload(async_fs, location, content):
        nonlocal later_etag
        write_etag = await original_upload(async_fs, location, content)
        client = await async_fs.s3_client_async()
        response = await client.put_object(
            Bucket="test-bucket",
            Key=f"test_atomic_write_etag.{format}",
            Body=b"concurrent writer",
        )
        later_etag = str(response["ETag"]).strip('"')
        return write_etag

    monkeypatch.setattr(AsyncFilesystem, upload_method, racing_upload)

    result = write_eval_log(sample_log, log_path)

    assert result.etag is not None
    assert later_etag is not None
    assert result.etag != later_etag
    with pytest.raises(WriteConflictError):
        write_eval_log(sample_log, log_path, if_match_etag=result.etag)


@pytest.mark.parametrize("format", ["json", "eval"])
@skip_if_trio
async def test_write_eval_log_async_returns_s3_etag(sample_log, mock_s3, format):
    """Test the async API returns the post-write S3 ETag."""
    log_path = f"s3://test-bucket/test_async_etag.{format}"

    result = await write_eval_log_async(sample_log, log_path)
    persisted = await read_eval_log_async(log_path)

    assert result.etag is not None
    assert result.etag == persisted.etag


async def test_write_eval_log_async_s3_header_only_supports_trio(
    sample_log, s3_eval_log_for_header_edit
) -> None:
    """Unconditional S3 header edits use the active async backend."""
    sample_log.eval.metadata = {"header-edited": True}
    result = await write_eval_log_async(
        sample_log, s3_eval_log_for_header_edit, header_only=True
    )
    persisted = await read_eval_log_async(s3_eval_log_for_header_edit, header_only=True)

    assert result.etag is not None
    assert persisted.eval.metadata == {"header-edited": True}


def test_s3_conditional_write_error(sample_log, mock_s3):
    """Test that conditional write errors when ETag doesn't match."""
    log_path = "s3://test-bucket/test_conflict.json"

    if sample_log.eval.metadata is None:
        sample_log.eval.metadata = {}

    # Initial write
    write_eval_log(sample_log, log_path)

    log = read_eval_log(log_path)

    # simulate another process modifying the file
    # update to change the ETag
    log2 = read_eval_log(log_path)
    if log2.eval.metadata is None:
        log2.eval.metadata = {}
    log2.eval.metadata["modified_by"] = "another_process"
    write_eval_log(log2, log_path)

    # try conditional write with old ETag
    if log.eval.metadata is None:
        log.eval.metadata = {}
    log.eval.metadata["modified_by"] = "original_process"

    with pytest.raises(WriteConflictError) as exc_info:
        write_eval_log(log, log_path, if_match_etag=log.etag)

    # verify error contains expected information
    assert log.etag in str(exc_info.value)
    assert "modified by another process" in str(exc_info.value).lower()

    # verify the file wasn't overwritten
    current_log = read_eval_log(log_path)
    assert current_log.eval.metadata is not None
    assert current_log.eval.metadata["modified_by"] == "another_process"


def test_s3_concurrent_modification_scenario(sample_log, mock_s3):
    """Test realistic concurrent modification scenario with two parties."""
    log_path = "s3://test-bucket/test_concurrent.json"

    if sample_log.eval.metadata is None:
        sample_log.eval.metadata = {}
    sample_log.eval.metadata.update({"counter": 0, "history": []})
    write_eval_log(sample_log, log_path)

    # party 1 reads
    log1 = read_eval_log(log_path)

    # party 2 reads
    log2 = read_eval_log(log_path)

    assert log1.etag == log2.etag  # both have same initial version

    # party 1 modifies and writes first
    if log1.eval.metadata is None:
        log1.eval.metadata = {}
    log1.eval.metadata["counter"] = 1
    log1.eval.metadata["history"] = log1.eval.metadata.get("history", []) + ["Party A"]
    write_eval_log(log1, log_path, if_match_etag=log1.etag)

    # party 2 tries to write with old ETag
    if log2.eval.metadata is None:
        log2.eval.metadata = {}
    log2.eval.metadata["counter"] = 1
    log2.eval.metadata["history"] = log2.eval.metadata.get("history", []) + ["Party B"]

    with pytest.raises(WriteConflictError):
        write_eval_log(log2, log_path, if_match_etag=log2.etag)

    # party 2 reads again and retries
    current_log = read_eval_log(log_path)
    assert current_log.eval.metadata is not None
    assert current_log.eval.metadata["counter"] == 1
    assert current_log.eval.metadata["history"] == ["Party A"]

    # add party 2's changes to party 1's
    current_log.eval.metadata["counter"] = 2
    current_log.eval.metadata["history"].append("Party B")
    write_eval_log(current_log, log_path, if_match_etag=current_log.etag)

    # verify final state has both updates
    new_log = read_eval_log(log_path)
    assert new_log.eval.metadata is not None
    assert new_log.eval.metadata["counter"] == 2
    assert new_log.eval.metadata["history"] == ["Party A", "Party B"]


def test_s3_etag_changes_after_modification(sample_log, mock_s3):
    """Test that ETag changes when content changes."""
    log_path = "s3://test-bucket/test_etag_change.json"

    write_eval_log(sample_log, log_path)
    log1 = read_eval_log(log_path)

    # update
    log1.eval.metadata = {"version": 2}
    write_eval_log(log1, log_path)

    # read again
    log2 = read_eval_log(log_path)

    assert log1.etag != log2.etag  # the ETag has changed
    assert log2.eval.metadata["version"] == 2  # content has changed


@pytest.mark.parametrize("format", ["json", "eval"])
def test_etag_consistent_between_full_and_header_only_read(sample_log, mock_s3, format):
    """Test that ETag format is consistent between full read and header-only read.

    Reproduces a bug where header_only=True returns ETag with surrounding quotes
    (e.g. '"abc123"') while header_only=False returns it without quotes ('abc123').
    """
    log_path = f"s3://test-bucket/test_etag_consistency.{format}"
    write_eval_log(sample_log, log_path)

    full_log = read_eval_log(log_path, header_only=False)
    header_log = read_eval_log(log_path, header_only=True)

    assert full_log.etag is not None
    assert header_log.etag is not None

    # ETags should be identical — no surrounding quotes on either
    assert full_log.etag == header_log.etag, (
        f"ETag mismatch: full read returned {full_log.etag!r}, "
        f"header-only read returned {header_log.etag!r}"
    )

    # Neither should have surrounding quotes
    assert not full_log.etag.startswith('"'), (
        f"Full read ETag has surrounding quotes: {full_log.etag!r}"
    )
    assert not header_log.etag.startswith('"'), (
        f"Header-only read ETag has surrounding quotes: {header_log.etag!r}"
    )


def test_conditional_write_without_etag_succeeds(sample_log, mock_s3):
    """Test that write without if_match_etag always succeeds (backward compatibility)."""
    log_path = "s3://test-bucket/test_unconditional.json"

    write_eval_log(sample_log, log_path)

    log = read_eval_log(log_path)

    # another process updates
    log2 = read_eval_log(log_path)
    log2.eval.metadata = {"modified": "by_another"}
    write_eval_log(log2, log_path)

    # unconditional write should still succeed (overwrites)
    log.eval.metadata = {"modified": "unconditionally"}
    write_eval_log(log, log_path)

    # verify it overwrote
    new_log = read_eval_log(log_path)
    assert new_log.eval.metadata["modified"] == "unconditionally"
