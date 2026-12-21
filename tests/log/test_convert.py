import importlib
import json
import ntpath
import os
import pathlib
import re
import shutil
import sys
import zipfile
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Literal, NamedTuple
from urllib.parse import urlsplit

import boto3
import pytest
from pydantic import JsonValue
from test_helpers.chunked_corpus import CORPUS_SMALL_CHUNK_SIZE, ChunkedCorpus

from inspect_ai import Task
from inspect_ai import eval as inspect_eval
from inspect_ai._util.constants import get_deserializing_context
from inspect_ai._util.content import ContentImage, ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import filesystem, to_uri
from inspect_ai._util.hash import content_key, mm3_hash
from inspect_ai.dataset import Sample
from inspect_ai.event import (
    Event,
    InfoEvent,
    ModelEvent,
    SampleInitEvent,
    ScoreEvent,
    SubtaskEvent,
    ToolEvent,
)
from inspect_ai.log import EEEOptions, EvalError, EvalRetryError, write_atif, write_eee
from inspect_ai.log._condense import MAX_JSON_VALUE_DEPTH, resolve_sample_attachments
from inspect_ai.log._convert import (
    _is_same_log_file,
    _stream_convert_file_in_place,
    convert_eval_logs,
)
from inspect_ai.log._edit import (
    MetadataEdit,
    ProvenanceData,
    TagsEdit,
    edit_eval_log,
)
from inspect_ai.log._file import (
    LogDestination,
    contained_log_destination,
    read_eval_log,
    write_eval_log,
)
from inspect_ai.log._formats._common import output_path, source_path
from inspect_ai.log._log import EvalLog, EvalSample
from inspect_ai.log._recorders.chunked import convert_eval_logs_to_chunked
from inspect_ai.log._recorders.chunked.convert import (
    _write_chunked_sample,
    chunked_sample,
)
from inspect_ai.log._recorders.chunked.format import (
    attachment_chunk_boundaries,
    boundary_ranges,
    chunk_boundaries,
    chunk_entry_name,
    chunk_ranges,
    classify_sample_shape,
    events_stats_entry_name,
    events_uuids_entry_name,
    metadata_entry_name,
    monolith_entry_name,
    sample_prefix,
    shell_entry_name,
    skeleton_entry_name,
)
from inspect_ai.log._recorders.chunked.stats import event_stats
from inspect_ai.log._recorders.create import recorder_type_for_location
from inspect_ai.log._recorders.eval import _parse_sample_data
from inspect_ai.log._resolve import resolve_sample_events_data
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
    GenerateConfig,
    ModelCall,
    ModelOutput,
    get_model,
)
from inspect_ai.scorer import Score, Scorer, Target, mean, scorer
from inspect_ai.solver import (
    Generate,
    Solver,
    TaskState,
    generate,
    solver,
    use_tools,
)
from inspect_ai.tool import Tool, tool

_TESTS_DIR = pathlib.Path(__file__).resolve().parent


@pytest.mark.parametrize(
    "stream", [True, False, 3], ids=["stream", "no-stream", "stream-3"]
)
@pytest.mark.parametrize("to", ["eval", "json"])
@pytest.mark.parametrize(
    "resolve_attachments",
    ["full", "core", False],
    ids=["resolve-attachments", "resolve-core-attachments", "no-resolve-attachments"],
)
def test_convert_eval_logs(
    tmp_path: pathlib.Path,
    stream: bool | int,
    to: Literal["eval", "json"],
    resolve_attachments: bool | Literal["full", "core"],
):
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )

    convert_eval_logs(
        str(input_file),
        to,
        str(tmp_path),
        resolve_attachments=resolve_attachments,
        stream=stream,
    )

    output_file = (tmp_path / input_file.name).with_suffix(f".{to}")
    assert output_file.exists()

    log = read_eval_log(str(output_file), resolve_attachments=resolve_attachments)
    assert isinstance(
        log,
        EvalLog,
    )
    assert log.samples
    assert log.samples[0].events
    sample_init_event = log.samples[0].events[0]
    assert isinstance(sample_init_event, SampleInitEvent)
    assert isinstance(sample_init_event.sample.input, str)
    if resolve_attachments is not False:
        assert sample_init_event.sample.input.startswith("Hey there, hipster!")
    else:
        assert sample_init_event.sample.input.startswith("attachment:")

    model_event = log.samples[0].events[6]
    assert isinstance(model_event, ModelEvent)
    assert model_event.call is not None
    model_event_call_messages = model_event.call.request.get("messages")
    assert isinstance(model_event_call_messages, list)
    model_event_call_message = model_event_call_messages[0]
    assert isinstance(model_event_call_message, dict)
    model_event_call_message_content = model_event_call_message.get("content")
    assert isinstance(model_event_call_message_content, str)
    if resolve_attachments == "full":
        assert model_event_call_message_content.startswith("Hey there, hipster!")
    else:
        assert model_event_call_message_content.startswith("attachment:")


_CONVERTERS: dict[str, Callable[[str, str], None]] = {
    "convert": lambda path, output_dir: convert_eval_logs(path, "json", output_dir),
    "chunked": convert_eval_logs_to_chunked,
}


def _nested_log_dir(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )
    log_dir = tmp_path / "logs"
    (log_dir / "sub").mkdir(parents=True)
    shutil.copy(input_file, log_dir / "sub" / input_file.name)
    return input_file, log_dir


@pytest.mark.parametrize("converter", _CONVERTERS.keys())
def test_convert_dir_keeps_nested_names(tmp_path: pathlib.Path, converter: str):
    input_file, log_dir = _nested_log_dir(tmp_path)
    output_dir = tmp_path / "out"

    _CONVERTERS[converter](str(log_dir), str(output_dir))

    extension = ".json" if converter == "convert" else ".eval"
    output_file = (output_dir / "sub" / input_file.name).with_suffix(extension)
    assert output_file.exists()


@pytest.mark.parametrize("converter", _CONVERTERS.keys())
def test_convert_dir_leaves_out_logs_in_excluded_dirs(
    tmp_path: pathlib.Path, converter: str, monkeypatch: pytest.MonkeyPatch
):
    _, log_dir = _nested_log_dir(tmp_path)
    shutil.copytree(log_dir / "sub", log_dir / "artifacts" / "sample")
    output_dir = tmp_path / "out"
    monkeypatch.setenv("INSPECT_LOG_EXCLUDE_DIRS", "artifacts")

    _CONVERTERS[converter](str(log_dir), str(output_dir))

    assert [path.name for path in output_dir.iterdir()] == ["sub"]


@pytest.mark.parametrize("link", ["dir", "file"])
@pytest.mark.parametrize("converter", _CONVERTERS.keys())
def test_convert_dir_refuses_symlinks_out_of_output_dir(
    tmp_path: pathlib.Path, converter: str, link: str
):
    input_file, log_dir = _nested_log_dir(tmp_path)
    output_dir = tmp_path / "out"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if link == "dir":
        output_dir.mkdir()
        (output_dir / "sub").symlink_to(elsewhere, target_is_directory=True)
    else:
        extension = ".json" if converter == "convert" else ".eval"
        output_file = (output_dir / "sub" / input_file.name).with_suffix(extension)
        output_file.parent.mkdir(parents=True)
        output_file.symlink_to(elsewhere / "converted")

    with pytest.raises(ValueError, match="would be written outside"):
        _CONVERTERS[converter](str(log_dir), str(output_dir))

    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("converter", _CONVERTERS.keys())
def test_convert_dir_refuses_symlinks_out_of_local_url_output_dir(
    tmp_path: pathlib.Path, converter: str
):
    _, log_dir = _nested_log_dir(tmp_path)
    output_dir = tmp_path / "out"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    output_dir.mkdir()
    (output_dir / "sub").symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(ValueError, match="would be written outside"):
        _CONVERTERS[converter](str(log_dir), f"local://{output_dir}")

    assert list(elsewhere.iterdir()) == []


def _record_chunked_destinations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    checked: list[str] = []

    def record(*args: Any, **kwargs: Any) -> LogDestination:
        destination = contained_log_destination(*args, **kwargs)
        checked.append(destination.destination)
        return destination

    monkeypatch.setattr(
        "inspect_ai.log._recorders.chunked.convert.contained_log_destination", record
    )
    return checked


def test_chunked_convert_dir_writes_where_it_checked_tilde(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
):
    input_file, log_dir = _nested_log_dir(tmp_path)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    checked = _record_chunked_destinations(monkeypatch)

    convert_eval_logs_to_chunked(str(log_dir), "~/out")

    written = home.resolve() / "out" / "sub" / input_file.name
    assert checked == [str(written)]
    assert written.is_file()
    assert not (tmp_path / "~").exists()


def test_chunked_convert_dir_writes_where_it_checked_file_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
):
    input_file, log_dir = _nested_log_dir(tmp_path)
    output_dir = tmp_path / "out dir"
    checked = _record_chunked_destinations(monkeypatch)

    convert_eval_logs_to_chunked(str(log_dir), to_uri(str(output_dir)))

    written = output_dir.resolve() / "sub" / input_file.name
    assert checked == [str(written)]
    assert written.is_file()
    assert not (tmp_path / "out%20dir").exists()


@pytest.mark.parametrize("converter", _CONVERTERS.keys())
def test_convert_dir_writes_to_remote_output_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, converter: str
):
    memory_fs = filesystem("memory://").fs
    monkeypatch.setattr(type(memory_fs), "store", {})
    monkeypatch.setattr(type(memory_fs), "pseudo_dirs", [""])
    input_file, log_dir = _nested_log_dir(tmp_path)
    monkeypatch.chdir(tmp_path)

    _CONVERTERS[converter](str(log_dir), "memory://out")

    extension = ".json" if converter == "convert" else ".eval"
    output_name = pathlib.PurePosixPath(input_file.name).with_suffix(extension).name
    assert memory_fs.isfile(f"/out/sub/{output_name}")
    assert not (tmp_path / "memory:").exists()


@pytest.mark.parametrize("converter", _CONVERTERS.keys())
def test_convert_dir_refuses_dot_components(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, converter: str
):
    memory_fs = filesystem("memory://").fs
    monkeypatch.setattr(type(memory_fs), "store", {})
    monkeypatch.setattr(type(memory_fs), "pseudo_dirs", [""])
    memory_fs.pipe(
        "/logs/sub/../../escaped/2024-01-01T00-00-00+00-00_task_abc.eval", b"log"
    )
    output_dir = tmp_path / "out"

    with pytest.raises(ValueError, match="has an invalid path"):
        _CONVERTERS[converter]("memory://logs", str(output_dir))

    assert not (tmp_path / "escaped").exists()


@pytest.mark.parametrize("converter", _CONVERTERS.keys())
def test_convert_dir_refuses_url_chain_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, converter: str
):
    memory_fs = filesystem("memory://").fs
    monkeypatch.setattr(type(memory_fs), "store", {})
    monkeypatch.setattr(type(memory_fs), "pseudo_dirs", [""])
    memory_fs.pipe("/logs/sub::x/2024-01-01T00-00-00+00-00_task_abc.eval", b"log")

    with pytest.raises(ValueError, match="has an invalid path"):
        _CONVERTERS[converter]("memory://logs", "memory://out")

    assert memory_fs.find("/out") == []


@pytest.mark.parametrize("stream", [True, 3], ids=["stream", "stream-3"])
@pytest.mark.parametrize("to", ["eval", "json"])
def test_stream_convert_preserves_log_updates(
    tmp_path: pathlib.Path,
    stream: bool | int,
    to: Literal["eval", "json"],
) -> None:
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )
    edited_input = tmp_path / input_file.name

    log = read_eval_log(str(input_file))
    log = edit_eval_log(
        log,
        [
            TagsEdit(tags_add=["qa_reviewed"]),
            MetadataEdit(metadata_set={"reviewer": "alice"}),
        ],
        ProvenanceData(author="alice", reason="qa"),
    )
    log.total_samples = 7
    write_eval_log(log, str(edited_input))

    convert_eval_logs(
        str(edited_input),
        to,
        str(tmp_path),
        overwrite=True,
        stream=stream,
    )

    output_file = (tmp_path / edited_input.name).with_suffix(f".{to}")

    # Check raw JSON on disk rather than read_eval_log, because the model
    # validator recomputes tags/metadata from log_updates and would mask
    # bugs where log_finish fails to persist the computed values.
    if to == "json":
        with open(output_file) as f:
            raw = json.load(f)
    else:
        with zipfile.ZipFile(output_file, "r") as zf:
            with zf.open("header.json") as f:
                raw = json.load(f)

    assert "qa_reviewed" in raw.get("tags", [])
    assert raw.get("metadata", {}).get("reviewer") == "alice"
    assert len(raw.get("log_updates", [])) == 1
    assert raw.get("total_samples") == 7


@pytest.mark.parametrize(
    "stream", [True, False, 3], ids=["stream", "no-stream", "stream-3"]
)
@pytest.mark.parametrize("to", ["eval", "json"])
def test_convert_preserves_eval_error(
    tmp_path: pathlib.Path,
    stream: bool | int,
    to: Literal["eval", "json"],
) -> None:
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )
    errored_input = tmp_path / "input" / input_file.name
    errored_input.parent.mkdir()

    log = read_eval_log(str(input_file))
    log.status = "error"
    log.error = EvalError(
        message="RuntimeError('boom')",
        traceback="Traceback (most recent call last): ...",
        traceback_ansi="Traceback (most recent call last): ...",
    )
    write_eval_log(log, str(errored_input))
    assert read_eval_log(str(errored_input), header_only=True).error is not None

    output_dir = tmp_path / "output"
    convert_eval_logs(str(errored_input), to, str(output_dir), stream=stream)

    output_file = (output_dir / input_file.name).with_suffix(f".{to}")
    converted = read_eval_log(str(output_file), header_only=True)
    assert converted.status == "error"
    assert converted.error is not None
    assert converted.error.message == "RuntimeError('boom')"
    assert converted.error.traceback == "Traceback (most recent call last): ..."


@pytest.mark.parametrize(
    "stream", [True, False, 3], ids=["stream", "no-stream", "stream-3"]
)
@pytest.mark.parametrize("to", ["eval", "json"])
@pytest.mark.parametrize("source", ["eval", "json"])
def test_convert_preserves_reductions(
    tmp_path: pathlib.Path,
    stream: bool | int,
    to: Literal["eval", "json"],
    source: Literal["eval", "json"],
) -> None:
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )
    source_file = tmp_path / "input" / input_file.with_suffix(f".{source}").name
    source_file.parent.mkdir()
    log = read_eval_log(str(input_file))
    assert log.reductions
    write_eval_log(log, str(source_file))

    output_dir = tmp_path / "output"
    convert_eval_logs(str(source_file), to, str(output_dir), stream=stream)

    converted = read_eval_log(
        str((output_dir / source_file.name).with_suffix(f".{to}"))
    )
    assert converted.reductions == log.reductions


@pytest.mark.parametrize(
    "stream", [True, False, 3], ids=["stream", "no-stream", "stream-3"]
)
@pytest.mark.parametrize("format", ["eval", "json"])
def test_convert_in_place_preserves_reductions(
    tmp_path: pathlib.Path,
    stream: bool | int,
    format: Literal["eval", "json"],
) -> None:
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )
    source_file = tmp_path / input_file.with_suffix(f".{format}").name
    log = read_eval_log(str(input_file))
    assert log.reductions
    write_eval_log(log, str(source_file))

    convert_eval_logs(
        str(source_file), format, str(tmp_path), overwrite=True, stream=stream
    )

    converted = read_eval_log(str(source_file))
    assert converted.samples
    assert converted.reductions == log.reductions


def _write_four_sample_log(location: str) -> None:
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )
    log = read_eval_log(str(input_file))
    assert log.samples
    log.samples = [log.samples[0].model_copy(update={"id": id}) for id in range(1, 5)]
    write_eval_log(log, location)


@pytest.mark.parametrize("stream", [1, 2])
@pytest.mark.parametrize("format", ["eval", "json"])
def test_stream_convert_in_place_keeps_every_sample(
    tmp_path: pathlib.Path, stream: int, format: Literal["eval", "json"]
) -> None:
    source_file = tmp_path / f"log.{format}"
    _write_four_sample_log(str(source_file))

    convert_eval_logs(
        str(source_file), format, str(tmp_path), overwrite=True, stream=stream
    )

    converted = read_eval_log(str(source_file))
    assert [sample.id for sample in converted.samples or []] == [1, 2, 3, 4]
    assert converted.status == "success"
    assert sorted(path.name for path in tmp_path.iterdir()) == [source_file.name]


def test_stream_convert_in_place_through_symlink(tmp_path: pathlib.Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_file = real_dir / "log.eval"
    _write_four_sample_log(str(real_file))
    link_file = tmp_path / "log.eval"
    try:
        link_file.symlink_to(real_file)
    except OSError:
        pytest.skip("symlinks are not supported here")

    convert_eval_logs(str(link_file), "eval", str(tmp_path), overwrite=True, stream=1)

    assert link_file.is_symlink()
    converted = read_eval_log(str(real_file))
    assert [sample.id for sample in converted.samples or []] == [1, 2, 3, 4]
    assert converted.status == "success"
    assert sorted(path.name for path in real_dir.iterdir()) == [real_file.name]


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize("format", ["eval", "json"])
def test_stream_convert_in_place_failure_leaves_input_unchanged(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    format: Literal["eval", "json"],
    error: type[BaseException],
) -> None:
    source_file = tmp_path / f"log.{format}"
    _write_four_sample_log(str(source_file))
    original = source_file.read_bytes()

    # fail (or interrupt) the conversion after the first sample has been
    # converted and flushed (stream=1 flushes after every sample)
    recorder = recorder_type_for_location(str(source_file))
    read_log_sample = recorder.read_log_sample

    async def failing_read_log_sample(
        cls: Any, location: str, id: str | int | None = None, *args: Any, **kwargs: Any
    ) -> EvalSample:
        if id != 1:
            raise error("conversion interrupted")
        return await read_log_sample(location, id, *args, **kwargs)

    monkeypatch.setattr(
        recorder, "read_log_sample", classmethod(failing_read_log_sample)
    )

    with pytest.raises(BaseException) as raised:
        convert_eval_logs(
            str(source_file), format, str(tmp_path), overwrite=True, stream=1
        )
    if isinstance(raised.value, BaseExceptionGroup):
        assert raised.group_contains(error)
    else:
        assert isinstance(raised.value, error)

    assert source_file.read_bytes() == original
    assert sorted(path.name for path in tmp_path.iterdir()) == [source_file.name]


@pytest.mark.parametrize(
    "source_file,output_dir",
    [
        ("memory://logs/log.eval", "memory://logs"),
        ("memory:///logs/log.eval", "memory://logs"),
        ("memory://logs/log.eval", "memory:///logs/"),
        ("memory://logs/log.eval", "simplecache::memory://logs"),
        ("memory://logs/log.eval", "simplecache://::memory://logs"),
        ("simplecache::memory://logs/log.eval", "simplecache://::memory://logs"),
    ],
    ids=[
        "same-spelling",
        "source-root-slash",
        "output-root-slash",
        "chained-output",
        "chained-output-with-slashes",
        "chained-both",
    ],
)
def test_stream_convert_remote_in_place_is_refused(
    monkeypatch: pytest.MonkeyPatch, source_file: str, output_dir: str
) -> None:
    memory_fs = filesystem("memory://").fs
    monkeypatch.setattr(type(memory_fs), "store", {})
    monkeypatch.setattr(type(memory_fs), "pseudo_dirs", [""])
    _write_four_sample_log(source_file)
    original = memory_fs.cat_file("/logs/log.eval")

    with pytest.raises(PrerequisiteError, match="in place"):
        convert_eval_logs(source_file, "eval", output_dir, overwrite=True, stream=1)

    assert memory_fs.cat_file("/logs/log.eval") == original
    assert memory_fs.find("/logs") == ["/logs/log.eval"]


@pytest.mark.parametrize(
    "output_dir",
    [
        "s3://test-bucket//{root}",
        "s3://test-bucket///{root}/",
    ],
    ids=["double-slash", "triple-slash"],
)
def test_stream_convert_s3_in_place_through_other_spellings_is_refused(
    mock_s3: None, output_dir: str
) -> None:
    import boto3
    import shortuuid

    # inspect's S3 reads and writes drop the slashes at the start of a key,
    # so each output here replaces the input object
    root = f"convert-{shortuuid.uuid()}"
    source_file = f"s3://test-bucket/{root}/log.eval"
    _write_four_sample_log(source_file)
    s3 = boto3.client("s3")

    def source_bytes() -> bytes:
        response = s3.get_object(Bucket="test-bucket", Key=f"{root}/log.eval")
        return bytes(response["Body"].read())

    original = source_bytes()

    with pytest.raises(PrerequisiteError, match="in place"):
        convert_eval_logs(
            source_file,
            "eval",
            output_dir.format(root=root),
            overwrite=True,
            stream=1,
        )

    assert source_bytes() == original
    listed = s3.list_objects_v2(Bucket="test-bucket", Prefix="")["Contents"]
    assert [item["Key"] for item in listed if root in item["Key"]] == [
        f"{root}/log.eval"
    ]


_ACCESS_POINT = "arn:aws:s3:us-west-1:123456789012:accesspoint"


@pytest.mark.parametrize(
    "source,output_dir",
    [
        ("s3a://{arn}:ap/{root}/log.eval", "s3://{arn}/ap/{root}"),
        ("s3://ap-123456789012/{root}/log.eval", "s3://{arn}/ap/{root}"),
        ("s3://{arn}/ap/{root}/log.eval", "s3://ap-123456789012/{root}"),
    ],
    ids=["arn-separator", "bucket-to-access-point", "access-point-to-bucket"],
)
def test_stream_convert_s3_onto_an_access_point_alias_is_refused(
    s3_access_point: tuple[str, str], source: str, output_dir: str
) -> None:
    import shortuuid

    s3 = boto3.client("s3")
    root = f"convert-{shortuuid.uuid()}"
    _write_four_sample_log(f"s3://ap-123456789012/{root}/log.eval")

    def source_bytes() -> bytes:
        response = s3.get_object(Bucket="ap-123456789012", Key=f"{root}/log.eval")
        return bytes(response["Body"].read())

    original = source_bytes()
    with pytest.raises(PrerequisiteError, match="in place"):
        convert_eval_logs(
            source.format(arn=_ACCESS_POINT, root=root),
            "eval",
            output_dir.format(arn=_ACCESS_POINT, root=root),
            overwrite=True,
            stream=1,
        )
    assert source_bytes() == original


@pytest.mark.parametrize("chunked", [False, True], ids=["convert", "chunked"])
@pytest.mark.parametrize("root", ["bucket", "access-point"])
def test_convert_a_directory_from_an_s3_root_with_a_trailing_slash(
    s3_access_point: tuple[str, str], tmp_path: pathlib.Path, root: str, chunked: bool
) -> None:
    """A root with a trailing slash converts each listed log once."""
    from inspect_ai.log._recorders.chunked import convert_eval_logs_to_chunked

    access_point, bucket = s3_access_point
    s3 = boto3.client("s3")
    for item in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=item["Key"])
    _write_four_sample_log(f"s3://{bucket}/run.eval")
    source = f"s3://{bucket if root == 'bucket' else access_point}/"
    output_dir = tmp_path / "out"
    if chunked:
        convert_eval_logs_to_chunked(source, str(output_dir))
    else:
        convert_eval_logs(source, "json", str(output_dir))
    outputs = [p for p in output_dir.rglob("*") if p.is_file()]
    assert [p.stem for p in outputs] == ["run"]


@pytest.mark.parametrize(
    "name",
    [
        "2024-11-05T13-32-37-05-00_task_x.json",
        "2024-11-05T13-32-37-05-00_task#1_x.json",
    ],
)
@pytest.mark.parametrize("root", ["bucket", "access-point"])
@pytest.mark.parametrize("scheme", ["s3", "s3a"])
def test_stream_convert_a_json_log_from_an_s3_root(
    s3_access_point: tuple[str, str],
    tmp_path: pathlib.Path,
    root: str,
    name: str,
    scheme: str,
) -> None:
    """The header and the samples come from the listed key, not from `/<key>`."""
    access_point, bucket = s3_access_point
    s3 = boto3.client("s3")
    for item in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=item["Key"])
    _write_four_sample_log(f"s3://{bucket}/{name}")
    other = tmp_path / "other.json"
    _write_four_sample_log(str(other))
    log = read_eval_log(str(other))
    log.eval.task = "other"
    write_eval_log(log, str(other))
    s3.upload_file(str(other), bucket, f"/{name}")
    source = f"{scheme}://{bucket if root == 'bucket' else access_point}/"
    output_dir = tmp_path / "out"

    convert_eval_logs(source, "eval", str(output_dir), stream=1)

    outputs = [p for p in output_dir.rglob("*") if p.is_file()]
    assert len(outputs) == 1
    assert read_eval_log(str(outputs[0]), header_only=True).eval.task != "other"


@pytest.mark.parametrize("stream", [False, 1])
@pytest.mark.parametrize("root", ["ftp://", "ftp:///"])
def test_convert_a_directory_from_a_configured_ftp_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, root: str, stream: int
) -> None:
    """An FTP root whose host comes from fsspec config keeps its `ftp://`."""
    import shortuuid

    name = "2024-11-05T13-32-37-05-00_task_x.json"
    source = tmp_path / name
    _write_four_sample_log(str(source))
    data = source.read_bytes()

    class FTP:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def connect(self, host: str, port: int) -> None:
            pass

        def login(self, *args: Any) -> None:
            pass

        def mlsd(self, path: str) -> Iterator[tuple[str, dict[str, str]]]:
            yield name, {"type": "file", "size": str(len(data))}

        def retrbinary(
            self,
            cmd: str,
            blocksize: int,
            callback: Callable[[bytes], None],
            rest: int | None = None,
        ) -> None:
            assert cmd == f"RETR /{name}"
            callback(data[rest or 0 :])

        def voidcmd(self, cmd: str) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr("fsspec.implementations.ftp.FTP", FTP)
    monkeypatch.setitem(
        importlib.import_module("fsspec.config").conf,
        "ftp",
        {"host": f"ftp-{shortuuid.uuid().lower()}.invalid"},
    )
    output_dir = tmp_path / "out"

    convert_eval_logs(root, "eval", str(output_dir), stream=stream)

    converted = read_eval_log(str(output_dir / name.replace(".json", ".eval")))
    assert [sample.id for sample in converted.samples or []] == [1, 2, 3, 4]


_ARN = "arn:aws:s3:us-west-1:123456789012:accesspoint"


@pytest.mark.parametrize(
    "input_file,output_file,same",
    [
        ("s3://bucket/logs/log.eval", "s3a://bucket/logs/log.eval", True),
        ("s3://bucket/logs/log.eval", "s3://bucket/logs/other.eval", False),
        ("s3://bucket/logs/log.eval", "s3://other/logs/log.eval", False),
        ("s3://bucket/logs/log.eval", "s3://bucket/logs//log.eval", True),
        ("memory://bucket/logs/log.eval", "s3://bucket/logs/log.eval", False),
        (f"s3://{_ARN}/ap/log.eval", f"s3://{_ARN}:ap/log.eval", True),
        (f"s3a://{_ARN}:ap/log.eval", f"s3://{_ARN}/ap/log.eval", True),
        (f"s3://{_ARN}/ap/log.eval", f"s3://{_ARN}/other/log.eval", True),
        ("s3://bucket/log.eval", f"s3://{_ARN}/ap/log.eval", True),
        (f"s3://{_ARN}/ap/log.eval", "s3://bucket/log.eval", True),
        (f"s3://{_ARN}/ap/log.eval", f"s3://{_ARN}/ap/other.eval", False),
        ("s3://bucket/log.eval", "s3://ap-abc-s3alias/log.eval", True),
        ("s3a://ap-abc-s3alias/log.eval", "s3://bucket/log.eval", True),
        ("s3://ap-abc-s3alias/log.eval", "s3://bucket/other.eval", False),
        (
            "s3://bucket--usw2-az1--x-s3/log.eval",
            "s3://ap--usw2-az1--xa-s3/log.eval",
            True,
        ),
        (
            "s3a://ap--usw2-az1--xa-s3/log.eval",
            "s3://bucket--usw2-az1--x-s3/log.eval",
            True,
        ),
        ("s3://ap-abc--op-s3/log.eval", "s3://bucket/log.eval", True),
        ("s3://ap--usw2-az1--xa-s3/log.eval", "s3://ap-abc--op-s3/log.eval", True),
    ],
    ids=[
        "protocol-alias",
        "different-key",
        "different-bucket",
        "inner-key-slash",
        "different-store",
        "access-point-separator",
        "s3a-access-point-separator",
        "two-access-points",
        "bucket-to-access-point",
        "access-point-to-bucket",
        "access-point-different-key",
        "bucket-to-alias",
        "alias-to-bucket",
        "alias-different-key",
        "directory-bucket-to-express-access-point",
        "express-access-point-to-directory-bucket",
        "outposts-alias-to-bucket",
        "express-access-point-to-outposts-alias",
    ],
)
def test_is_same_log_file_remote(input_file: str, output_file: str, same: bool) -> None:
    assert _is_same_log_file(input_file, output_file) is same


@pytest.mark.parametrize(
    "input_file,output_file,same",
    [
        ("memory://logs/log.eval", "simplecache::memory://logs/log.eval", True),
        ("simplecache::s3://bucket/log.eval", "s3://bucket/log.eval", True),
        ("filecache::s3://bucket/log.eval", "s3://other/log.eval", False),
        ("memory://logs/log.eval", "simplecache://::memory://logs/log.eval", True),
        # fsspec takes the path from the first link when it has one
        ("memory://logs/log.eval", "simplecache://logs/log.eval::memory://x", True),
        ("memory://logs/log.eval", "async_wrapper::memory://logs/log.eval", True),
    ],
    ids=[
        "simplecache",
        "chained-input",
        "different-target",
        "first-link-with-slashes",
        "first-link-path",
        "async-wrapper",
    ],
)
def test_is_same_log_file_chained(
    input_file: str, output_file: str, same: bool
) -> None:
    assert _is_same_log_file(input_file, output_file) is same


def test_is_same_log_file_chained_azure(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("adlfs")
    _clear_azure_environment(monkeypatch)
    # the target's URL rebuilt from the chain has no account, so adlfs can't
    # open it on its own: the chain may name the input, so it counts as the same
    assert _is_same_log_file(
        "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
        "simplecache::abfss://logs@destinationaccount.dfs.core.windows.net/log.json",
    )


def test_stream_convert_local_in_place_through_chain_is_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # convert_eval_logs() makes the chained output dir as a relative local
    # path (as on main), so keep that out of the working tree
    monkeypatch.chdir(tmp_path)
    source_file = tmp_path / "logs" / "log.eval"
    source_file.parent.mkdir()
    _write_four_sample_log(str(source_file))
    original = source_file.read_bytes()

    for output_dir in (
        f"simplecache::file://{source_file.parent}",
        f"simplecache://::file://{source_file.parent}",
    ):
        assert _is_same_log_file(str(source_file), f"{output_dir}/log.eval")
        with pytest.raises(PrerequisiteError, match="in place"):
            convert_eval_logs(
                str(source_file), "eval", output_dir, overwrite=True, stream=1
            )
        assert source_file.read_bytes() == original


_CONNECTION_STRING = (
    "DefaultEndpointsProtocol=https;AccountName=source;"
    "AccountKey=a2V5;EndpointSuffix=core.windows.net"
)

_MemoryFileSystem: Any = importlib.import_module(
    "fsspec.implementations.memory"
).MemoryFileSystem


class _AccountMemoryFileSystem(_MemoryFileSystem):
    """An in-memory store whose URLs name an account, the way adlfs URLs do.

    `fakeaccount://container@name.account/path` opens the store of account
    `name`. As with adlfs, the account reaches the filesystem only through
    `_get_kwargs_from_urls()`, and `_strip_protocol()` drops it, so the same
    path in two accounts strips to the same string. Also as with adlfs, a
    connection string (an option, or `AZURE_STORAGE_CONNECTION_STRING`)
    picks the account whatever the URL names.
    """

    protocol = ("fakeaccount",)
    cachable = False
    stores: dict[str | None, dict[str, Any]] = {}

    def __init__(
        self,
        account_name: str | None = None,
        connection_string: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.connection_string = connection_string or os.getenv(
            "AZURE_STORAGE_CONNECTION_STRING"
        )
        if self.connection_string:
            fields = dict(
                field.split("=", 1) for field in self.connection_string.split(";")
            )
            account_name = fields["AccountName"]
        self.store = self.stores.setdefault(account_name, {})
        self.pseudo_dirs = [""]

    @classmethod
    def _strip_protocol(cls, path: Any) -> Any:
        if str(path).startswith("fakeaccount://"):
            url = urlsplit(str(path))
            path = f"/{url.username or url.hostname}{url.path}"
        return super()._strip_protocol(path)

    @staticmethod
    def _get_kwargs_from_urls(path: str) -> dict[str, Any]:
        url = urlsplit(path)
        if url.username and str(url.hostname).endswith(".account"):
            return {"account_name": str(url.hostname).removesuffix(".account")}
        return {}


@pytest.fixture
def account_fs(monkeypatch: pytest.MonkeyPatch) -> type[_AccountMemoryFileSystem]:
    # fsspec has no public way to unregister a protocol, so patch its registry
    registry = importlib.import_module("fsspec.registry")._registry
    monkeypatch.setitem(registry, "fakeaccount", _AccountMemoryFileSystem)
    monkeypatch.setattr(_AccountMemoryFileSystem, "stores", {})
    return _AccountMemoryFileSystem


def test_stream_convert_remote_to_other_account(
    account_fs: type[_AccountMemoryFileSystem], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AZURE_STORAGE_CONNECTION_STRING", raising=False)
    source_file = "fakeaccount://logs@source.account/log.eval"
    _write_four_sample_log(source_file)
    original = account_fs.stores["source"]["/logs/log.eval"].getvalue()

    convert_eval_logs(
        source_file,
        "eval",
        "fakeaccount://logs@destination.account",
        overwrite=True,
        stream=1,
    )

    converted = read_eval_log("fakeaccount://logs@destination.account/log.eval")
    assert [sample.id for sample in converted.samples or []] == [1, 2, 3, 4]
    assert account_fs.stores["source"]["/logs/log.eval"].getvalue() == original


def test_stream_convert_remote_with_connection_string_is_refused(
    account_fs: type[_AccountMemoryFileSystem], monkeypatch: pytest.MonkeyPatch
) -> None:
    # the connection string picks the source account, so the URL naming
    # another account still reaches the input
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", _CONNECTION_STRING)
    source_file = "fakeaccount://logs@source.account/log.eval"
    _write_four_sample_log(source_file)
    original = account_fs.stores["source"]["/logs/log.eval"].getvalue()

    with pytest.raises(PrerequisiteError, match="in place"):
        convert_eval_logs(
            source_file,
            "eval",
            "fakeaccount://logs@destination.account",
            overwrite=True,
            stream=1,
        )

    assert account_fs.stores["source"]["/logs/log.eval"].getvalue() == original
    assert "destination" not in account_fs.stores


@pytest.mark.parametrize(
    "output_dir",
    [
        "fakeaccount://logs@source.account",
        "fakeaccount://logs@source.account/",
        # no account in the URL and none configured: the check cannot tell
        # which account the output is in, so it refuses
        "fakeaccount://logs",
    ],
    ids=["same-account", "trailing-slash", "account-unknown"],
)
def test_stream_convert_remote_same_account_is_refused(
    account_fs: type[_AccountMemoryFileSystem],
    monkeypatch: pytest.MonkeyPatch,
    output_dir: str,
) -> None:
    monkeypatch.delenv("AZURE_STORAGE_CONNECTION_STRING", raising=False)
    source_file = "fakeaccount://logs@source.account/log.eval"
    _write_four_sample_log(source_file)
    original = account_fs.stores["source"]["/logs/log.eval"].getvalue()

    with pytest.raises(PrerequisiteError, match="in place"):
        convert_eval_logs(source_file, "eval", output_dir, overwrite=True, stream=1)

    assert account_fs.stores["source"]["/logs/log.eval"].getvalue() == original


@pytest.mark.parametrize(
    "input_file,output_file,same",
    [
        (
            "webhdfs://hosta:50070/logs/log.eval",
            "webhdfs://hosta:50070/logs/log.eval",
            True,
        ),
        (
            "webhdfs://hosta/logs/log.eval",
            "webhdfs://hosta:50070/logs/log.eval",
            True,
        ),
        (
            "webhdfs://alice@hosta:50070/logs/log.eval",
            "webhdfs://hosta:50070/logs/log.eval",
            True,
        ),
        (
            "webhdfs://hosta:50070/logs/log.eval",
            "webhdfs://hostb:50070/logs/log.eval",
            False,
        ),
        (
            "webhdfs://hosta:50070/logs/log.eval",
            "webhdfs://hosta:9870/logs/log.eval",
            False,
        ),
        (
            "webhdfs://namenode:50070/logs/log.eval",
            "webhdfs://NameNode:50070/logs/log.eval",
            True,
        ),
        (
            "webhdfs://namenode.example.com:50070/logs/log.eval",
            "webhdfs://namenode.example.com.:50070/logs/log.eval",
            True,
        ),
        # a port stated on one side only can't tell the stores apart
        (
            "webhdfs://hosta/logs/log.eval",
            "webhdfs://hosta:9870/logs/log.eval",
            True,
        ),
    ],
    ids=[
        "same-endpoint",
        "default-port",
        "user-is-not-location",
        "different-host",
        "different-port",
        "host-case",
        "trailing-dot",
        "port-on-one-side",
    ],
)
def test_is_same_log_file_webhdfs(
    input_file: str, output_file: str, same: bool
) -> None:
    assert _is_same_log_file(input_file, output_file) is same


@pytest.mark.parametrize(
    "input_file,output_file,environment,same",
    [
        (
            "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
            "abfss://logs@destinationaccount.dfs.core.windows.net/log.json",
            None,
            False,
        ),
        # the connection string picks the account, whatever the URLs name
        (
            "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
            "abfss://logs@destinationaccount.dfs.core.windows.net/log.json",
            {"AZURE_STORAGE_CONNECTION_STRING": _CONNECTION_STRING},
            True,
        ),
        # inspect passes the SAS token instead, but adlfs still reads the
        # connection string from the environment and connects with it
        (
            "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
            "abfss://logs@destinationaccount.dfs.core.windows.net/log.json",
            {
                "AZURE_STORAGE_SAS_TOKEN": "sv=2024-01-01&sig=c2ln",
                "AZURE_STORAGE_CONNECTION_STRING": _CONNECTION_STRING,
            },
            True,
        ),
        (
            "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
            "abfs://logs@sourceaccount.dfs.core.windows.net/log.json",
            None,
            True,
        ),
        (
            "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
            "az://logs@sourceaccount.blob.core.windows.net/log.json",
            None,
            True,
        ),
        (
            "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
            "abfss://logs@SourceAccount.dfs.core.windows.net/log.json",
            None,
            True,
        ),
        (
            "az://logs/log.json",
            "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
            {"AZURE_STORAGE_ACCOUNT_NAME": "sourceaccount"},
            True,
        ),
    ],
    ids=[
        "different-account",
        "connection-string",
        "connection-string-with-sas",
        "abfs-alias",
        "blob-endpoint",
        "account-case",
        "account-from-environment",
    ],
)
def test_is_same_log_file_azure(
    monkeypatch: pytest.MonkeyPatch,
    input_file: str,
    output_file: str,
    environment: dict[str, str] | None,
    same: bool,
) -> None:
    pytest.importorskip("adlfs")
    _clear_azure_environment(monkeypatch)
    # inspect passes these to adlfs in the storage options
    for name, value in (environment or {}).items():
        monkeypatch.setenv(name, value)
    assert _is_same_log_file(input_file, output_file) is same


def test_is_same_log_file_azure_account_host(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("adlfs")
    _clear_azure_environment(monkeypatch)
    fsspec_config = importlib.import_module("fsspec.config").conf
    # adlfs connects to account_host when it is set (here through fsspec's
    # config, as FSSPEC_ABFSS_ACCOUNT_HOST would), whatever account the URL names
    monkeypatch.setitem(
        fsspec_config, "abfss", {"account_host": "sourceaccount.blob.core.windows.net"}
    )
    assert _is_same_log_file(
        "abfss://logs@sourceaccount.dfs.core.windows.net/log.json",
        "abfss://logs@destinationaccount.dfs.core.windows.net/log.json",
    )


def _clear_azure_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AZURE_STORAGE_ACCOUNT_NAME",
        "AZURE_ACCOUNT_NAME",
        "AZURE_STORAGE_SAS_TOKEN",
        "AZURE_SAS_TOKEN",
        "AZURE_STORAGE_ACCOUNT_KEY",
        "AZURE_ACCOUNT_KEY",
        "AZURE_STORAGE_CONNECTION_STRING",
    ):
        monkeypatch.delenv(name, raising=False)


def _home_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _local_spelling(spelling: str, path: pathlib.Path, home: pathlib.Path) -> str:
    if spelling == "tilde":
        return "~/" + path.relative_to(home).as_posix()
    return "local://" + path.as_posix()


# The spelling tests use JSON logs: the streaming .eval reader does not open
# `~` or `local://` paths, whether or not the conversion is in place.
@pytest.mark.parametrize("spelling", ["tilde", "local-url"])
def test_stream_convert_in_place_local_spellings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, spelling: str
) -> None:
    home = _home_dir(monkeypatch, tmp_path)
    source_file = home / "logs" / "log.json"
    source_file.parent.mkdir()
    _write_four_sample_log(str(source_file))

    convert_eval_logs(
        _local_spelling(spelling, source_file, home),
        "json",
        _local_spelling(spelling, source_file.parent, home),
        overwrite=True,
        stream=1,
    )

    converted = read_eval_log(str(source_file))
    assert [sample.id for sample in converted.samples or []] == [1, 2, 3, 4]
    assert converted.status == "success"
    assert sorted(path.name for path in source_file.parent.iterdir()) == [
        source_file.name
    ]


@pytest.mark.parametrize("spelling", ["tilde", "local-url"])
def test_stream_convert_file_in_place_resolves_output_spelling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, spelling: str
) -> None:
    home = _home_dir(monkeypatch, tmp_path)
    source_file = home / "logs" / "log.json"
    source_file.parent.mkdir()
    _write_four_sample_log(str(source_file))
    monkeypatch.chdir(tmp_path)

    _stream_convert_file_in_place(
        str(source_file),
        _local_spelling(spelling, source_file, home),
        resolve_attachments=False,
        stream=1,
    )

    converted = read_eval_log(str(source_file))
    assert [sample.id for sample in converted.samples or []] == [1, 2, 3, 4]
    assert sorted(path.name for path in source_file.parent.iterdir()) == [
        source_file.name
    ]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["home"]


@pytest.mark.parametrize("spelling", ["tilde", "local-url"])
def test_stream_convert_local_spellings_to_existing_destination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, spelling: str
) -> None:
    home = _home_dir(monkeypatch, tmp_path)
    source_file = home / "logs" / "log.json"
    source_file.parent.mkdir()
    _write_four_sample_log(str(source_file))
    original = source_file.read_bytes()
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    output_file = output_dir / "log.json"
    output_file.write_bytes(b"stale")

    convert_eval_logs(
        _local_spelling(spelling, source_file, home),
        "json",
        str(output_dir),
        overwrite=True,
        stream=1,
    )

    converted = read_eval_log(str(output_file))
    assert [sample.id for sample in converted.samples or []] == [1, 2, 3, 4]
    assert source_file.read_bytes() == original


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "no-stream"])
def test_convert_applies_message_pool_dedup(tmp_path: pathlib.Path, stream: bool):
    """Converting a v2 .eval file should apply message pool dedup."""
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )

    convert_eval_logs(
        str(input_file),
        "eval",
        str(tmp_path),
        overwrite=True,
        stream=stream,
    )

    output_file = (tmp_path / input_file.name).with_suffix(".eval")
    assert output_file.exists()

    log = read_eval_log(str(output_file))
    assert log.version == 2
    assert log.samples

    for sample in log.samples:
        # read_eval_log resolves pools, so input_refs should be None
        # and events_data should be None after round-trip
        assert sample.events_data is None
        model_events = [e for e in sample.events if isinstance(e, ModelEvent)]
        assert any(len(me.input) > 0 for me in model_events), (
            "At least one model event should have populated input"
        )
        for me in model_events:
            assert me.input_refs is None


# -- chunked per-sample shape (format core + converter) --


def test_chunk_ranges():
    assert chunk_ranges(0, 3) == []
    assert chunk_ranges(3, 3) == [(0, 3)]
    assert chunk_ranges(7, 3) == [(0, 3), (3, 6), (6, 7)]
    assert chunk_ranges(2, 1000) == [(0, 2)]


def test_chunk_boundaries():
    assert chunk_boundaries(0, 3) == []
    assert chunk_boundaries(7, 3) == [3, 6, 7]
    # last boundary is always the sequence count
    assert chunk_boundaries(9, 3)[-1] == 9


def test_attachment_chunk_boundaries():
    assert attachment_chunk_boundaries([], 10) == []
    # pack until target exceeded
    assert attachment_chunk_boundaries([4, 4, 4], 10) == [2, 3]
    # oversized item gets a chunk to itself
    assert attachment_chunk_boundaries([25, 1, 1], 10) == [1, 3]
    assert attachment_chunk_boundaries([1, 25, 1], 10) == [1, 2, 3]
    # everything fits in one chunk
    assert attachment_chunk_boundaries([1, 2, 3], 10) == [3]


def test_boundary_ranges():
    assert boundary_ranges([]) == []
    assert boundary_ranges([3, 6, 7]) == [(0, 3), (3, 6), (6, 7)]


def test_event_stats():
    from pydantic import TypeAdapter

    from inspect_ai.event._event import DiscriminatedEvent, Event

    adapter: TypeAdapter[list[Event]] = TypeAdapter(list[DiscriminatedEvent])
    ts = {"timestamp": "2026-01-01T00:00:00+00:00", "working_start": 0.0}
    model = {
        "event": "model",
        "span_id": "S1",
        "model": "mockllm/model",
        "input": [],
        "tools": [],
        "tool_choice": "auto",
        "config": {},
        "output": {},
        **ts,
    }
    events = adapter.validate_python(
        [
            {"event": "span_begin", "id": "S1", "name": "agent", "type": "agent", **ts},
            model,
            {"event": "info", "span_id": "S1", "data": "note", **ts},
            model,
            {"event": "span_end", "id": "S1", **ts},
        ],
        context=get_deserializing_context(),
    )

    stats = event_stats(events, [3, 5])
    assert [chunk.start for chunk in stats.chunks] == [0, 3]
    first_chunk, last_chunk = stats.chunks
    assert first_chunk.type_counts == {"span_begin": 1, "model": 1, "info": 1}
    assert (first_chunk.first.type, first_chunk.first.span_id) == ("span_begin", None)
    assert (first_chunk.last.type, first_chunk.last.span_id) == ("info", "S1")
    assert last_chunk.type_counts == {"model": 1, "span_end": 1}
    assert (last_chunk.first.type, last_chunk.first.span_id) == ("model", "S1")
    assert (last_chunk.last.type, last_chunk.last.span_id) == ("span_end", None)

    # canonical JSON form omits null span_id
    dumped = stats.model_dump(mode="json", exclude_none=True)
    assert "span_id" not in dumped["chunks"][0]["first"]
    assert dumped["chunks"][0]["last"]["span_id"] == "S1"

    assert event_stats([], []).chunks == []


def test_monolith_entry_name_matches_eval_recorder():
    from inspect_ai.log._recorders.eval import _sample_filename

    assert monolith_entry_name("abc", 2) == _sample_filename("abc", 2)
    assert monolith_entry_name(5, 1) == _sample_filename(5, 1)


def test_classify_sample_shape_mixed_log():
    names = {
        monolith_entry_name("mono", 1),
        shell_entry_name("chunky", 1),
        chunk_entry_name("chunky", 1, "events", 0),
        chunk_entry_name("chunky", 1, "messages", 0),
        "header.json",
        "summaries.json",
    }
    assert classify_sample_shape(names, "mono", 1) == "monolith"
    assert classify_sample_shape(names, "chunky", 1) == "chunked"
    assert classify_sample_shape(names, "chunky", 2) is None
    assert classify_sample_shape(names, "absent", 1) is None


_CHUNK_SIZE = 3

_SEQUENCES = ("messages", "events", "calls", "attachments")


def _chunk_starts(
    names: set[str], id: str | int, epoch: int, sequence: str
) -> list[int]:
    """Chunk start indexes from entry names — the only persisted layout."""
    prefix = f"{sample_prefix(id, epoch)}/{sequence}/"

    def stem(entry: str) -> str:
        return entry.rsplit("/", 1)[1].removesuffix(".json")

    # chunk entry names are purely numeric (events/ also holds stats.json)
    return sorted(
        int(stem(n)) for n in names if n.startswith(prefix) and stem(n).isdigit()
    )


def _read_chunked_sequence(
    zf: zipfile.ZipFile, id: str | int, epoch: int, sequence: str
) -> list:
    """Read a full sequence, verifying chunks are contiguous and complete."""
    items: list = []
    for start in _chunk_starts(set(zf.namelist()), id, epoch, sequence):
        # each chunk's name is the index of its first item
        assert start == len(items)
        items += json.loads(zf.read(chunk_entry_name(id, epoch, sequence, start)))
    return items


def _reassemble_chunked_sample(
    zf: zipfile.ZipFile, id: str | int, epoch: int
) -> tuple[EvalSample, dict[str, str]]:
    """Reassemble a chunked sample into an `EvalSample` + its attachment map.

    Returns the sample with pool refs resolved (`input_refs`/`call_refs`
    expanded back to inline input/calls) and an attachment map keyed by
    sequence index (for resolving `attachment://<index>` refs).
    """
    names = set(zf.namelist())
    shell = json.loads(zf.read(shell_entry_name(id, epoch)))

    messages, events, calls, attachments = (
        _read_chunked_sequence(zf, id, epoch, sequence) for sequence in _SEQUENCES
    )

    data = dict(shell)
    message_refs = data.pop("message_refs")
    data["messages"] = [
        message
        for start, end_exclusive in message_refs
        for message in messages[start:end_exclusive]
    ]
    data["events"] = events
    data["events_data"] = {"messages": messages, "calls": calls}
    attachment_map = {str(i): content for i, content in enumerate(attachments)}
    data["attachments"] = attachment_map

    metadata_entry = metadata_entry_name(id, epoch)
    if metadata_entry in names:
        data["metadata"] = json.loads(zf.read(metadata_entry))

    sample = EvalSample.model_validate(data, context=get_deserializing_context())
    return resolve_sample_events_data(sample), attachment_map


_ATTACHMENT_REF = re.compile(r"attachment://([0-9a-f]{32}|\d+)")


def _resolved_dump(sample: EvalSample, attachments: dict[str, str]) -> dict:
    """Dump a sample to JSON with every attachment ref resolved to content.

    Resolves refs textually (rather than via the typed walkers) so ref
    sites the walkers miss — e.g. provider payloads, state deltas — are
    covered uniformly on both sides of the round-trip comparison. Unknown
    refs are left as-is (symmetric with the converter's renumberer).
    """

    def resolve(value):
        if isinstance(value, str):
            return _ATTACHMENT_REF.sub(
                lambda m: attachments.get(m.group(1), m.group(0)), value
            )
        if isinstance(value, list):
            return [resolve(v) for v in value]
        if isinstance(value, dict):
            return {k: resolve(v) for k, v in value.items()}
        return value

    dump = sample.model_dump(mode="json", exclude_none=True)
    # attachments are a different currency per shape (hash map vs sequence)
    dump.pop("attachments", None)
    # events in logs that predate working_start get a parse-time
    # default_factory value, nondeterministic across parses (two plain
    # read_eval_log calls differ too) — exclude it from the comparison
    for event in dump["events"]:
        event.pop("working_start", None)
    return resolve(dump)


def test_convert_chunked_layout(tmp_path: pathlib.Path):
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )

    convert_eval_logs_to_chunked(str(input_file), str(tmp_path), chunk_size=_CHUNK_SIZE)

    output_file = tmp_path / input_file.name
    assert output_file.exists()
    assert output_file.suffix == ".eval"

    original = read_eval_log(str(input_file), resolve_attachments="full")
    assert original.samples
    original_sample = original.samples[0]
    id, epoch = original_sample.id, original_sample.epoch

    with zipfile.ZipFile(input_file) as zf:
        journal_entries = {
            n: zf.read(n) for n in zf.namelist() if n.startswith("_journal/")
        }
    assert journal_entries

    with zipfile.ZipFile(output_file) as zf:
        names = set(zf.namelist())
        assert "header.json" in names
        assert "summaries.json" in names

        # _journal/ entries pass through unchanged
        for name, content in journal_entries.items():
            assert zf.read(name) == content

        # every sample entry lives under the per-sample prefix (no
        # monolith entries remain)
        sample_entries = [n for n in names if n.startswith("samples/")]
        prefix = sample_prefix(id, epoch) + "/"
        assert sample_entries
        assert all(n.startswith(prefix) for n in sample_entries)
        assert classify_sample_shape(names, id, epoch) == "chunked"

        shell = json.loads(zf.read(shell_entry_name(id, epoch)))

        # chunked/relocated fields must not appear in the shell; the chunk
        # layout is never persisted (central-directory entry names carry it)
        for field in ("messages", "events", "attachments", "events_data", "metadata"):
            assert field not in shell
        assert "sequences" not in shell

        # all four sequences are present with count-capped chunks
        # (attachments chunk by bytes, not count)
        assert all(_chunk_starts(names, id, epoch, s) for s in _SEQUENCES)
        for sequence in ("messages", "events", "calls"):
            for start in _chunk_starts(names, id, epoch, sequence):
                chunk = json.loads(
                    zf.read(chunk_entry_name(id, epoch, sequence, start))
                )
                assert 0 < len(chunk) <= _CHUNK_SIZE

        messages, events, calls, attachments = (
            _read_chunked_sequence(zf, id, epoch, sequence) for sequence in _SEQUENCES
        )

        # events/uuids.json mirrors the event sequence's uuids, in ordinal order
        uuids = json.loads(zf.read(events_uuids_entry_name(id, epoch)))
        assert uuids == [e.get("uuid") for e in events]

        # every ref is renumbered to a valid attachment sequence index
        # (no hash-form refs survive)
        refs = _ATTACHMENT_REF.findall(json.dumps([shell, messages, events, calls]))
        assert refs
        assert all(ref.isdigit() and int(ref) < len(attachments) for ref in refs)

        # model event inputs/calls are condensed into range-encoded refs
        # (half-open [start, end_exclusive) pairs, never flat lists)
        model_events = [e for e in events if e["event"] == "model"]
        input_refs = [r for e in model_events for r in e.get("input_refs") or []]
        assert input_refs
        assert all(
            len(ref) == 2 and ref[0] < ref[1] <= len(messages) for ref in input_refs
        )
        assert all(not e.get("input") for e in model_events)
        assert any((e.get("call") or {}).get("call_refs") for e in model_events)

        # the shell's message_refs are half-open ranges reconstructing the
        # final conversation (stored once — in the message sequence)
        assert all(
            len(ref) == 2 and ref[0] < ref[1] <= len(messages)
            for ref in shell["message_refs"]
        )
        final = [
            messages[i]
            for start, end_exclusive in shell["message_refs"]
            for i in range(start, end_exclusive)
        ]
        assert [m["role"] for m in final] == [m.role for m in original_sample.messages]

        # metadata lives in a sibling entry (written only when non-empty)
        if original_sample.metadata:
            assert json.loads(zf.read(metadata_entry_name(id, epoch))) == (
                original_sample.metadata
            )
        else:
            assert metadata_entry_name(id, epoch) not in names

    # the source (monolith) log classifies as monolith with the same helper
    with zipfile.ZipFile(input_file) as zf:
        assert classify_sample_shape(set(zf.namelist()), id, epoch) == "monolith"


@pytest.mark.parametrize(
    "fixture,pooled",
    [
        (
            "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval",
            False,
        ),
        (
            "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval",
            True,
        ),
        ("test_eval_log/log_streaming.eval", False),
    ],
    ids=["input-task", "input-task-pooled", "multi-sample"],
)
def test_convert_chunked_round_trip(tmp_path: pathlib.Path, fixture: str, pooled: bool):
    """Reassembled chunked samples are content-equal to the originals."""
    input_file = _TESTS_DIR / fixture

    if pooled:
        # produce an events_data-pooled input (exercises preserved pool indices)
        pooled_dir = tmp_path / "pooled"
        convert_eval_logs(str(input_file), "eval", str(pooled_dir))
        input_file = pooled_dir / input_file.name

    output_dir = tmp_path / "chunked"
    convert_eval_logs_to_chunked(
        str(input_file), str(output_dir), chunk_size=_CHUNK_SIZE
    )

    original = read_eval_log(str(input_file))
    assert original.samples

    with zipfile.ZipFile(output_dir / input_file.name) as zf:
        for original_sample in original.samples:
            reassembled, attachment_map = _reassemble_chunked_sample(
                zf, original_sample.id, original_sample.epoch
            )
            assert _resolved_dump(reassembled, attachment_map) == _resolved_dump(
                original_sample, original_sample.attachments
            )


def test_convert_chunked_sidecars(tmp_path: pathlib.Path):
    """Every converted sample carries skeleton.json + events/stats.json.

    Stats are consistent with the skeleton (per-type chunk counts sum to
    sample totals) and with raw chunk contents (first/last at chunk
    edges); rechunking changes stats but never the skeleton.
    """
    input_file = _TESTS_DIR / "test_eval_log/log_streaming.eval"

    dirs = (tmp_path / "a", tmp_path / "b")
    for dir, chunk_size in zip(dirs, (_CHUNK_SIZE, _CHUNK_SIZE + 2)):
        convert_eval_logs_to_chunked(str(input_file), str(dir), chunk_size=chunk_size)

    original = read_eval_log(str(input_file))
    assert original.samples

    class Sidecars(NamedTuple):
        skeleton: dict
        stats: dict
        events_starts: list[int]

    def read_sidecars(zf: zipfile.ZipFile, id: str | int, epoch: int) -> Sidecars:
        return Sidecars(
            skeleton=json.loads(zf.read(skeleton_entry_name(id, epoch))),
            stats=json.loads(zf.read(events_stats_entry_name(id, epoch))),
            events_starts=_chunk_starts(set(zf.namelist()), id, epoch, "events"),
        )

    def check_stats(
        zf: zipfile.ZipFile, id: str | int, epoch: int, sidecars: Sidecars
    ) -> None:
        # one stats entry per chunk, starts mirroring the chunk entry names
        assert sidecars.stats["version"] == 1
        chunks = sidecars.stats["chunks"]
        assert [c["start"] for c in chunks] == sidecars.events_starts

        # per-chunk type_counts sum to the skeleton's sample totals
        counts = sidecars.skeleton["counts"]
        assert sum(sum(c["type_counts"].values()) for c in chunks) == counts["events"]
        assert sum(c["type_counts"].get("model", 0) for c in chunks) == counts["models"]

        # first/last (type + span_id) match raw chunk contents at the edges
        for c, start in zip(chunks, sidecars.events_starts):
            raw = json.loads(zf.read(chunk_entry_name(id, epoch, "events", start)))
            assert sum(c["type_counts"].values()) == len(raw)
            for edge, event in (("first", raw[0]), ("last", raw[-1])):
                assert c[edge]["type"] == event["event"]
                assert c[edge].get("span_id") == event.get("span_id")

    with (
        zipfile.ZipFile(dirs[0] / input_file.name) as zf_a,
        zipfile.ZipFile(dirs[1] / input_file.name) as zf_b,
    ):
        rechunked_stats = 0
        for sample in original.samples:
            id, epoch = sample.id, sample.epoch
            a = read_sidecars(zf_a, id, epoch)
            b = read_sidecars(zf_b, id, epoch)
            check_stats(zf_a, id, epoch, a)
            check_stats(zf_b, id, epoch, b)

            # rechunking changes stats but never the skeleton (modulo
            # `working`: events predating working_start get a parse-time
            # default_factory value, nondeterministic across the two
            # conversions' independent parses — same caveat as _resolved_dump)
            for span in a.skeleton["spans"] + b.skeleton["spans"]:
                span.pop("working")
            assert b.skeleton == a.skeleton
            if b.events_starts != a.events_starts:
                assert b.stats != a.stats
                rechunked_stats += 1
        # at least one sample spans multiple chunks, exercising the rechunk case
        assert rechunked_stats > 0


@pytest.mark.parametrize(
    "corpus_fixture",
    ["chunked_corpus", "chunked_corpus_small_chunks"],
    ids=["default-chunks", "small-chunks"],
)
def test_chunked_corpus_round_trip(
    request: pytest.FixtureRequest, corpus_fixture: str
) -> None:
    """End-to-end check over the session chunked corpus (all test logs).

    Every converted sample classifies as chunked, carries the
    skeleton/stats sidecars, and reassembles content-equal to its
    original. The small-chunk corpus must exercise multi-chunk samples.
    """
    corpus: ChunkedCorpus = request.getfixturevalue(corpus_fixture)

    # exclusions must not silently grow: the interim-format dedup fixture
    # (dangling pool refs — see _has_dangling_pool_refs) is the only one
    assert [path.name for path in corpus.excluded] == ["log_message_deduplication.eval"]

    checked_samples = 0
    multi_chunk_samples = 0
    for original_path, converted_path in corpus.logs.items():
        original = read_eval_log(str(original_path))
        with zipfile.ZipFile(converted_path) as zf:
            names = set(zf.namelist())
            for sample in original.samples or []:
                id, epoch = sample.id, sample.epoch
                assert classify_sample_shape(names, id, epoch) == "chunked"
                assert skeleton_entry_name(id, epoch) in names
                assert events_stats_entry_name(id, epoch) in names
                assert events_uuids_entry_name(id, epoch) in names

                if any(len(_chunk_starts(names, id, epoch, s)) > 1 for s in _SEQUENCES):
                    multi_chunk_samples += 1

                reassembled, attachment_map = _reassemble_chunked_sample(zf, id, epoch)
                assert _resolved_dump(reassembled, attachment_map) == _resolved_dump(
                    sample, sample.attachments
                )
                checked_samples += 1

    assert checked_samples >= 20
    if corpus.chunk_size <= CORPUS_SMALL_CHUNK_SIZE:
        assert multi_chunk_samples > 0


def test_convert_chunked_overwrite(tmp_path: pathlib.Path):
    input_file = (
        _TESTS_DIR
        / "test_list_logs/2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
    )

    convert_eval_logs_to_chunked(str(input_file), str(tmp_path))
    with pytest.raises(FileExistsError):
        convert_eval_logs_to_chunked(str(input_file), str(tmp_path))
    convert_eval_logs_to_chunked(str(input_file), str(tmp_path), overwrite=True)


@pytest.mark.parametrize(
    "cut, error",
    [(1, "EOCD not found"), (19, "central directory"), (40, "central directory")],
)
def test_convert_chunked_truncated_log_raises(
    tmp_path: pathlib.Path, cut: int, error: str
):
    """A truncated log fails to convert rather than converting empty.

    The sample id puts the EOCD signature in the central directory, where a
    search that skipped the truncated EOCD would find it.
    """
    log = read_eval_log(str(_TESTS_DIR / "test_eval_log/log_read_sample.eval"))
    assert log.samples
    log.samples[0].id = "PK\x05\x06" + "A" * 30
    input_file = tmp_path / "input" / "truncated.eval"
    input_file.parent.mkdir()
    write_eval_log(log, str(input_file))
    input_file.write_bytes(input_file.read_bytes()[:-cut])

    output_dir = tmp_path / "output"
    with pytest.raises(ValueError, match=error):
        convert_eval_logs_to_chunked(str(input_file), str(output_dir))
    assert not (output_dir / input_file.name).exists()


def test_convert_chunked_cli_hidden():
    from inspect_ai._cli.log import log_command

    command = log_command.get_command(None, "convert-chunked")
    assert command is not None
    assert command.hidden


def test_convert_chunked_keeps_literal_reference_text(tmp_path: pathlib.Path):
    """A reply that reads like a reference survives chunking; real refs still resolve."""
    system_prompt = "You are a careful assistant who answers in full. " * 4
    literal = f"attachment://{content_key(system_prompt)}"
    # holds a reference as part of a longer string
    quoted = f"Please explain {literal} to me."
    model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", literal)],
    )
    task = Task(
        dataset=[
            Sample(
                input=[
                    ChatMessageSystem(content=system_prompt),
                    ChatMessageUser(content=quoted),
                ]
            )
        ]
    )
    [log] = inspect_eval(
        task, model=model, log_dir=str(tmp_path / "logs"), display="none"
    )
    assert log.location
    stored = read_eval_log(log.location)
    assert stored.samples
    assert stored.samples[0].attachments[content_key(system_prompt)] == system_prompt

    output_dir = tmp_path / "chunked"
    convert_eval_logs_to_chunked(log.location, str(output_dir), chunk_size=_CHUNK_SIZE)

    with zipfile.ZipFile(output_dir / pathlib.Path(log.location).name) as zf:
        sample, _ = _reassemble_chunked_sample(zf, 1, 1)
    resolved = resolve_sample_attachments(sample, "full")
    assert resolved.messages[0].text == system_prompt
    assert resolved.messages[-1].text == literal
    [model_event] = [e for e in resolved.events if isinstance(e, ModelEvent)]
    assert model_event.input[0].text == system_prompt
    assert model_event.output.message.text == literal

    # the model call payload, whose request messages are in the calls sequence
    assert model_event.call is not None
    request_messages = model_event.call.request["messages"]
    assert isinstance(request_messages, list)
    assert [
        message["content"] for message in request_messages if isinstance(message, dict)
    ] == [system_prompt, quoted]
    assert model_event.call.response == {"content": literal}


def test_chunked_sample_keeps_call_data_nested_beyond_the_walk_limit() -> None:
    """Renumbering leaves call data nested deeper than the walk limit as written."""
    text = "You are a careful assistant who answers in full. " * 4
    deep: JsonValue = "deep"
    for _ in range(MAX_JSON_VALUE_DEPTH + 1):
        deep = [deep]
    message: dict[str, JsonValue] = {
        "role": "user",
        "content": f"attachment://{mm3_hash(text)}",
        "deep": deep,
    }
    sample = EvalSample(
        id=1,
        epoch=1,
        input="hi",
        target="",
        events=[
            ModelEvent(
                model="mockllm/model",
                input=[],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                output=ModelOutput.from_content("mockllm/model", "ok"),
                call=ModelCall(request={"messages": [message]}, response={}),
            )
        ],
        attachments={mm3_hash(text): text},
    )
    reread = _parse_sample_data(json.dumps(sample.model_dump(mode="json")).encode())

    chunked = chunked_sample(reread, 100)

    assert chunked.calls == [{**message, "content": "attachment://0"}]


def test_chunked_calls_resolve_a_reference_nested_beyond_the_walk_limit(
    tmp_path: pathlib.Path,
) -> None:
    """A pooled reference deeper than the walk limit renumbers; longer text keeps it."""
    text = "You are a careful assistant who answers in full. " * 4
    ref = f"attachment://{mm3_hash(text)}"
    quoted = f"Please explain {ref} to me."
    deep: JsonValue = {"ref": ref, "quoted": quoted}
    for _ in range(MAX_JSON_VALUE_DEPTH + 3):
        deep = {"nested": deep}
    sample = EvalSample(
        id=1,
        epoch=1,
        input="hi",
        target="",
        events=[
            ModelEvent(
                model="mockllm/model",
                input=[],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
                output=ModelOutput.from_content("mockllm/model", "ok"),
                call=ModelCall(
                    request={"messages": [{"role": "user", "deep": deep}]},
                    response={},
                ),
            )
        ],
        attachments={mm3_hash(text): text},
    )
    reread = _parse_sample_data(json.dumps(sample.model_dump(mode="json")).encode())

    path = tmp_path / "chunked.zip"
    with zipfile.ZipFile(path, "w") as zf:
        _write_chunked_sample(zf, reread, 100)
    with zipfile.ZipFile(path) as zf:
        [message] = _read_chunked_sequence(zf, 1, 1, "calls")
        attachments = _read_chunked_sequence(zf, 1, 1, "attachments")

    leaf = message["deep"]
    for _ in range(MAX_JSON_VALUE_DEPTH + 3):
        leaf = leaf["nested"]
    index = leaf["ref"].removeprefix("attachment://")
    assert attachments[int(index)] == text
    assert leaf["quoted"] == quoted


def test_convert_chunked_keeps_raw_fields_that_read_like_references(
    tmp_path: pathlib.Path,
):
    """Plain fields stay as written when a literal names an attachment; references still renumber."""
    system_prompt = "You are a careful assistant who answers in full. " * 4
    image = "data:image/png;base64," + ("A" * 200)
    first = f"attachment://{content_key(system_prompt)}"
    # names the attachment that holds `first`, which is stored as a literal
    final = f"attachment://{content_key(first)}"

    @tool
    def echo() -> Tool:
        async def execute(text: str) -> str:
            """Return the text.

            Args:
                text: Text to return.
            """
            return text

        return execute

    @solver
    def ask_again() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            state.store.set("note", final)
            state.messages.append(ChatMessageUser(content="Again."))
            return state

        return solve

    @scorer(metrics=[mean()])
    def explain() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=1, explanation=final)

        return score

    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call("mockllm/model", "echo", {"text": final}),
            ModelOutput.from_content("mockllm/model", first),
            ModelOutput.from_content("mockllm/model", final),
        ],
    )
    task = Task(
        dataset=[
            Sample(
                input=[
                    ChatMessageSystem(content=system_prompt),
                    ChatMessageUser(
                        content=[ContentText(text="Look."), ContentImage(image=image)]
                    ),
                ],
                target=final,
                metadata={"note": final},
            )
        ],
        solver=[use_tools(echo()), generate(), ask_again(), generate()],
        scorer=explain(),
    )
    [log] = inspect_eval(
        task, model=model, log_dir=str(tmp_path / "logs"), display="none"
    )
    assert log.location
    stored = read_eval_log(log.location)
    assert stored.samples
    assert stored.samples[0].attachments[content_key(system_prompt)] == system_prompt
    assert stored.samples[0].attachments[content_key(first)] == first

    # add event metadata and a copy of the events as retry history, then
    # write the fully read sample back
    full = read_eval_log(log.location, resolve_attachments="full")
    assert full.samples
    raw = full.samples[0]
    events = [*raw.events, InfoEvent(data="note", metadata={"note": final})]
    raw = raw.model_copy(
        update={
            "events": events,
            "error_retries": [
                EvalRetryError(
                    message="retry",
                    traceback="",
                    traceback_ansi="",
                    events=list(events),
                )
            ],
        }
    )
    full.samples = [raw]
    source = tmp_path / "source" / pathlib.Path(log.location).name
    write_eval_log(full, str(source))

    output_dir = tmp_path / "chunked"
    convert_eval_logs_to_chunked(str(source), str(output_dir), chunk_size=_CHUNK_SIZE)
    with zipfile.ZipFile(output_dir / source.name) as zf:
        sample, _ = _reassemble_chunked_sample(zf, 1, 1)

    # shell fields
    assert sample.output.completion == final
    assert sample.output.message.text == final
    assert sample.target == final
    assert sample.store["note"] == final
    assert sample.metadata["note"] == final
    assert sample.scores is not None
    assert sample.scores["explain"].explanation == final

    resolved = resolve_sample_attachments(sample, "full")

    # renumbered references still resolve
    assert isinstance(resolved.input, list)
    content = resolved.input[1].content
    assert isinstance(content, list)
    assert isinstance(content[1], ContentImage)
    assert content[1].image == image
    assert resolved.messages[0].text == system_prompt

    # messages
    assistant = [m for m in resolved.messages if isinstance(m, ChatMessageAssistant)]
    assert assistant[0].tool_calls is not None
    assert assistant[0].tool_calls[0].arguments == {"text": final}
    assert [m.text for m in assistant[1:]] == [first, final]
    [tool_message] = [m for m in resolved.messages if m.role == "tool"]
    assert tool_message.text == final

    # events, and their copies in the retry history
    assert resolved.error_retries is not None
    retry_events = resolved.error_retries[0].events
    assert retry_events is not None
    for event_list in (resolved.events, retry_events):
        model_events = [e for e in event_list if isinstance(e, ModelEvent)]
        assert model_events[0].input[0].text == system_prompt
        assert model_events[-1].output.completion == final
        assert model_events[-1].output.message.text == final
        [tool_event] = [e for e in event_list if isinstance(e, ToolEvent)]
        assert tool_event.arguments == {"text": final}
        assert tool_event.result == final
        [score_event] = [e for e in event_list if isinstance(e, ScoreEvent)]
        assert score_event.score.explanation == final
        [info_event] = [
            e for e in event_list if isinstance(e, InfoEvent) and e.data == "note"
        ]
        assert info_event.metadata == {"note": final}


@pytest.fixture
def legacy_nested_event_log(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    """Log whose subtask and tool events hold nested events, as older Inspect wrote them.

    Older writers condensed the nested events, so their model input, choice
    text and call payload hold genuine references; they reload as dicts.
    Returns the log path and the referenced content.
    """
    content = "nested model input that was pooled " * 4
    ref = f"attachment://{mm3_hash(content)}"
    nested_model = ModelEvent(
        model="mockllm/model",
        input=[ChatMessageUser(content=ref)],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput.from_content("mockllm/model", ref),
        call=ModelCall(
            request={"messages": [{"role": "user", "content": ref}]}, response={}
        ),
    ).model_dump(mode="json")
    nested_subtask = SubtaskEvent(
        name="inner", input={}, events=[nested_model]
    ).model_dump(mode="json")
    legacy_events: list[Event] = [
        SubtaskEvent(name="outer", input={}, events=[nested_model, nested_subtask]),
        ToolEvent(id="call", function="echo", arguments={}, events=[nested_model]),
    ]

    [log] = inspect_eval(
        Task(dataset=[Sample(input="hello")]),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
    )
    assert log.location
    read = read_eval_log(log.location)
    assert read.samples
    sample = read.samples[0]
    read.samples = [
        sample.model_copy(
            update={
                "events": [*sample.events, *legacy_events],
                "error_retries": [
                    EvalRetryError(
                        message="retry",
                        traceback="",
                        traceback_ansi="",
                        events=list(legacy_events),
                    )
                ],
                "attachments": {**sample.attachments, mm3_hash(content): content},
            }
        )
    ]
    source = tmp_path / "source" / pathlib.Path(log.location).name
    write_eval_log(read, str(source))
    return source, content


def test_convert_chunked_renumbers_references_in_legacy_nested_events(
    tmp_path: pathlib.Path, legacy_nested_event_log: tuple[pathlib.Path, str]
):
    source, content = legacy_nested_event_log
    output_dir = tmp_path / "chunked"
    convert_eval_logs_to_chunked(str(source), str(output_dir), chunk_size=_CHUNK_SIZE)
    with zipfile.ZipFile(output_dir / source.name) as zf:
        sample, attachments = _reassemble_chunked_sample(zf, 1, 1)

    def nested_refs(nested: dict) -> list[str]:
        return [
            nested["input"][0]["content"],
            nested["output"]["choices"][0]["message"]["content"],
            nested["call"]["request"]["messages"][0]["content"],
        ]

    assert sample.error_retries is not None
    retry_events = sample.error_retries[0].events
    assert retry_events is not None
    refs: list[str] = []
    for event_list in (sample.events, retry_events):
        [outer] = [e for e in event_list if isinstance(e, SubtaskEvent)]
        [tool_event] = [e for e in event_list if isinstance(e, ToolEvent)]
        nested_model, nested_subtask = outer.events
        refs += nested_refs(nested_model)
        refs += nested_refs(nested_subtask["events"][0])
        refs += nested_refs(tool_event.events[0])
    assert len(refs) == 18
    for ref in refs:
        assert re.fullmatch(r"attachment://\d+", ref), ref
        assert attachments[ref.removeprefix("attachment://")] == content


@pytest.mark.skipif(sys.platform == "win32", reason="a backslash is a separator")
@pytest.mark.parametrize("converter", ["atif", "eee"])
def test_output_dir_with_trailing_backslash_on_posix(
    tmp_path: pathlib.Path, converter: str
) -> None:
    """On POSIX a trailing backslash is part of the directory name."""
    output_dir = tmp_path / "out\\"
    assert output_path(str(output_dir), "a/b.json") == f"{output_dir}/a/b.json"
    assert output_path("memory://out/", "a/b.json") == "memory://out/a/b.json"
    assert output_path("s3://bucket/out", "a/b.json") == "s3://bucket/out/a/b.json"

    log = inspect_eval(
        Task(dataset=[Sample(input="hi", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    assert log.location
    if converter == "atif":
        written = write_atif(log.location, str(output_dir))
    else:
        written = [
            write_eee(
                log.location,
                str(output_dir),
                EEEOptions(
                    organization_name="Acme",
                    evaluator_relationship="other",
                    model_developer="Mock",
                ),
            ).aggregate
        ]
    assert written
    assert all(path.startswith(f"{output_dir}/") for path in written)
    assert all(pathlib.Path(path).is_file() for path in written)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["logs", "out\\"]


@pytest.mark.parametrize(
    "converter,output_dir,stem",
    [(converter, "s3://test-bucket/out?x", "log") for converter in ("atif", "eee")]
    + [(converter, "s3://test-bucket/out#x", "log") for converter in ("atif", "eee")]
    # an ATIF directory is named from the log stem; EEE paths do not use it
    + [
        ("atif", "s3://test-bucket/out", "run?1"),
        ("atif", "s3://test-bucket/out", "run#1"),
    ],
)
def test_s3_destination_with_an_unsupported_name_is_refused(
    tmp_path: pathlib.Path, mock_s3: None, converter: str, output_dir: str, stem: str
) -> None:
    """Conversion refuses an S3 destination with `?` or `#` in its name."""
    log = inspect_eval(
        Task(dataset=[Sample(input="hi", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    assert log.location
    location = tmp_path / f"{stem}.eval"
    shutil.copy(log.location, location)
    with pytest.raises(ValueError, match="cannot be used"):
        if converter == "atif":
            write_atif(str(location), output_dir)
        else:
            write_eee(
                str(location),
                output_dir,
                EEEOptions(
                    organization_name="Acme",
                    evaluator_relationship="other",
                    model_developer="Mock",
                ),
            )


@pytest.mark.parametrize("scheme", ["s3", "s3a"])
@pytest.mark.parametrize("slash", ["", "/"])
@pytest.mark.parametrize("converter", ["atif", "eee"])
def test_s3_bucket_root_converts(
    tmp_path: pathlib.Path, mock_s3: None, converter: str, slash: str, scheme: str
) -> None:
    """`s3://bucket` and `s3a://bucket` name the bucket root, as with a `/`."""
    log = inspect_eval(
        Task(dataset=[Sample(input="hi", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    assert log.location
    bucket = f"root-{scheme}-{converter}{'-slash' if slash else ''}"
    s3 = boto3.client("s3")
    s3.create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "us-west-1"}
    )
    s3.upload_file(log.location, bucket, "run.eval")
    output_dir = tmp_path / "out"
    convert_eval_logs(
        f"{scheme}://{bucket}{slash}",
        "atif"
        if converter == "atif"
        else EEEOptions(
            organization_name="Acme",
            evaluator_relationship="other",
            model_developer="Mock",
        ),
        str(output_dir),
    )
    assert any(p.suffix == ".json" for p in output_dir.rglob("*"))


@pytest.mark.parametrize("scheme", ["s3", "s3a"])
@pytest.mark.parametrize("log_format", ["eval", "json"])
@pytest.mark.parametrize("converter", ["atif", "eee"])
def test_s3_source_with_an_unsupported_name_is_refused(
    tmp_path: pathlib.Path,
    mock_s3: None,
    converter: str,
    log_format: Literal["eval", "json"],
    scheme: str,
) -> None:
    """Conversion refuses an S3 source with `#` in its name."""
    logs = inspect_eval(
        [
            Task(dataset=[Sample(input="hi", target="x")], name=name)
            for name in ("run", "copy")
        ],
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        log_format=log_format,
        display="none",
    )
    prefix = f"{tmp_path.name}-{converter}-{log_format}-{scheme}"
    keys = [
        f"{prefix}/run.{log_format}",
        f"{prefix}/run.{log_format}#copy.{log_format}",
    ]
    for log, key in zip(logs, keys):
        assert log.location
        boto3.client("s3").upload_file(log.location, "test-bucket", key)
    sources = [f"{scheme}://test-bucket/{key}" for key in keys]
    output_dir = str(tmp_path / "out")
    with pytest.raises(ValueError, match="cannot be used"):
        if converter == "atif":
            write_atif(sources[1], output_dir)
        else:
            write_eee(
                sources[1],
                output_dir,
                EEEOptions(
                    organization_name="Acme",
                    evaluator_relationship="other",
                    model_developer="Mock",
                ),
            )
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("converter", ["atif", "eee"])
def test_file_uri_naming_two_logs_is_refused(
    tmp_path: pathlib.Path, converter: str
) -> None:
    """`list_eval_logs()` names `run%20a.eval` with a URI that also decodes to `run a.eval`."""
    logs = inspect_eval(
        [
            Task(dataset=[Sample(input="hi", target="x")], name=name)
            for name in ("literal", "decoded")
        ],
        model="mockllm/model",
        log_dir=str(tmp_path / "src"),
        display="none",
    )
    names = ["run%20a.eval", "run a.eval"]
    (tmp_path / "logs").mkdir()
    for log, name in zip(logs, names):
        assert log.location
        shutil.copy(log.location, tmp_path / "logs" / name)
    options = EEEOptions(
        organization_name="Acme",
        evaluator_relationship="other",
        model_developer="Mock",
    )

    def convert(log: str, out: str) -> str:
        if converter == "atif":
            return next(p for p in write_atif(log, out) if p.endswith(".json"))
        return write_eee(log, out, options).aggregate

    listed = f"file://{tmp_path / 'logs' / names[0]}"
    with pytest.raises(ValueError, match="names two files"):
        convert(listed, str(tmp_path / "out"))
    with pytest.raises(ValueError, match="names two files"):
        convert_eval_logs(
            listed, "atif" if converter == "atif" else options, str(tmp_path / "out")
        )
    assert not (tmp_path / "out").exists()
    # a native path names one file
    for log, name in zip(logs, names):
        written = convert(str(tmp_path / "logs" / name), str(tmp_path / name))
        assert log.eval.eval_id in pathlib.Path(written).read_text()

    # `#` (or `?`) ends a URI's path: `a#b/run.eval` would read as `a`
    (tmp_path / "a#b").mkdir()
    (tmp_path / "a").mkdir()
    for log, directory in zip(logs, ["a#b", "a"]):
        assert log.location
        shutil.copy(log.location, tmp_path / directory / "run.eval")
    listed = f"file://{tmp_path / 'a#b' / 'run.eval'}"
    with pytest.raises(ValueError, match="names two files"):
        convert(listed, str(tmp_path / "out"))
    with pytest.raises(ValueError, match="names two files"):
        convert_eval_logs(
            listed, "atif" if converter == "atif" else options, str(tmp_path / "out")
        )
    assert not (tmp_path / "out").exists()


def test_file_uri_names_one_file_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows the literal and decoded forms of one file differ only in separators."""
    from inspect_ai.log._formats import _common

    monkeypatch.setattr(_common, "native_path", lambda log: "C:/logs/run.eval")
    monkeypatch.setattr(_common, "local_path", lambda log: "C:\\logs\\run.eval")
    # both forms exist (they are one file); only `_common`'s `os` is replaced
    monkeypatch.setattr(
        "inspect_ai.log._formats._common.os",
        SimpleNamespace(
            path=SimpleNamespace(exists=lambda path: True, normpath=ntpath.normpath)
        ),
    )
    assert _common.source_path("file:///C:/logs/run.eval") == "C:\\logs\\run.eval"


_AP = "arn:aws:s3:us-west-1:123456789012:accesspoint/ap"


@pytest.mark.parametrize(
    "log,expected",
    [
        ("s3://bucket", "s3://bucket/"),
        ("s3://bucket/", "s3://bucket/"),
        (f"s3://{_AP}", f"s3://{_AP}/"),
        (f"s3://{_AP}/", f"s3://{_AP}/"),
        ("s3://bucket/logs/", "s3://bucket/logs/"),
    ],
)
def test_source_path_of_an_s3_root(log: str, expected: str) -> None:
    assert source_path(log) == expected


def test_chunked_sample_keeps_existing_attachment_keys() -> None:
    """Content already stored under an existing key is not stored again."""
    log = read_eval_log(
        str(
            pathlib.Path(__file__).parent
            / "test_list_logs"
            / "2024-11-05T13-32-37-05-00_input-task_hxs4q9azL3ySGkjJirypKZ.eval"
        )
    )
    assert log.samples
    chunked = chunked_sample(log.samples[0], CORPUS_SMALL_CHUNK_SIZE)
    assert len(chunked.attachments) == 4
    assert len(chunked.messages) == 4


# fsspec 2024.2.0 expands '?' in the key it opens, so `run?1.json` read the
# header of `run-1.json`, which sorts first
def test_stream_convert_of_a_question_mark_s3_key_keeps_its_own_header(
    mock_s3: None, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shortuuid

    # `fsspec.open` on later releases expands as 2024.2.0 does by default
    monkeypatch.setattr("fsspec.core.DEFAULT_EXPAND", True, raising=False)
    root = f"expand-{shortuuid.uuid()}"
    s3 = boto3.client("s3")
    for name in ("neighbor", "own"):
        log = inspect_eval(
            Task(name=name, dataset=[Sample(input=name, target="x")]),
            model="mockllm/model",
            log_dir=str(tmp_path / name),
            log_format="json",
            display="none",
        )[0]
        key = f"{root}/run{'-' if name == 'neighbor' else '?'}1.json"
        s3.put_object(
            Bucket="test-bucket", Key=key, Body=pathlib.Path(log.location).read_bytes()
        )

    output_dir = tmp_path / "out"
    convert_eval_logs(
        f"s3://test-bucket/{root}/run?1.json", "eval", str(output_dir), stream=1
    )

    converted = read_eval_log(str(output_dir / "run?1.eval"))
    assert converted.eval.task == "own"
    assert converted.samples is not None and converted.samples[0].input == "own"
    s3.delete_objects(
        Bucket="test-bucket",
        Delete={"Objects": [{"Key": f"{root}/run{c}1.json"} for c in "-?"]},
    )


@pytest.mark.parametrize("suffix", ["#", "?", "?x=1"])
def test_stream_convert_s3_to_a_key_with_a_fragment_or_query_keeps_the_input(
    mock_s3: None, suffix: str
) -> None:
    import boto3
    import shortuuid

    root = f"convert-{shortuuid.uuid()}"
    source_file = f"s3://test-bucket/{root}/log.eval"
    _write_four_sample_log(source_file)
    s3 = boto3.client("s3")
    original = s3.get_object(Bucket="test-bucket", Key=f"{root}/log.eval")[
        "Body"
    ].read()

    convert_eval_logs(
        source_file,
        "eval",
        f"s3://test-bucket/{root}/log.eval{suffix}",
        overwrite=True,
        stream=1,
    )

    listed = s3.list_objects_v2(Bucket="test-bucket", Prefix=f"{root}/")["Contents"]
    assert sorted(item["Key"] for item in listed) == [
        f"{root}/log.eval",
        f"{root}/log.eval{suffix}/log.eval",
    ]
    source = s3.get_object(Bucket="test-bucket", Key=f"{root}/log.eval")
    assert source["Body"].read() == original


@pytest.mark.parametrize("stream", [False, 1])
@pytest.mark.parametrize("to", ["eval", "json"])
def test_convert_without_overwrite_refuses_the_s3_key_it_would_write(
    mock_s3: None, to: Literal["eval", "json"], stream: int | bool
) -> None:
    """The recorder writes `s3://bucket//x` to the key `x`."""
    import shortuuid

    root = f"convert-{shortuuid.uuid()}"
    source_file = f"s3://test-bucket/{root}/src/log.eval"
    _write_four_sample_log(source_file)
    output_dir = f"s3://test-bucket//{root}"
    key = f"{root}/log.{to}"
    s3 = boto3.client("s3")
    s3.put_object(Bucket="test-bucket", Key=key, Body=b"existing")

    with pytest.raises(FileExistsError):
        convert_eval_logs(
            source_file,
            to,
            output_dir,
            overwrite=False,
            stream=stream,
        )
    assert s3.get_object(Bucket="test-bucket", Key=key)["Body"].read() == b"existing"


@pytest.mark.parametrize("suffix", ["-s3alias", "--xa-s3", "--op-s3", "--ol-s3"])
@pytest.mark.parametrize("to_alias", [True, False], ids=["to-alias", "from-alias"])
def test_stream_convert_s3_between_a_bucket_and_an_access_point_alias_is_refused(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch, to_alias: bool, suffix: str
) -> None:
    import shortuuid

    # moto serves the alias as a bucket of its own, so the source is checked
    # where it was written; it has no S3 Express sessions for `--xa-s3`
    monkeypatch.setenv("AWS_S3_DISABLE_EXPRESS_SESSION_AUTH", "true")
    alias = f"ap-{shortuuid.uuid().lower()[:8]}{suffix}"
    s3 = boto3.client("s3")
    s3.create_bucket(
        Bucket=alias, CreateBucketConfiguration={"LocationConstraint": "us-west-1"}
    )
    source_bucket, output_bucket = (
        ("test-bucket", alias) if to_alias else (alias, "test-bucket")
    )
    root = f"convert-{shortuuid.uuid()}"
    key = f"{root}/run#1.eval"
    _write_four_sample_log(f"s3://{source_bucket}/{key}")
    original = s3.get_object(Bucket=source_bucket, Key=key)["Body"].read()

    with pytest.raises(PrerequisiteError, match="in place"):
        convert_eval_logs(
            f"s3://{source_bucket}/{root}/run#1.eval",
            "eval",
            f"s3://{output_bucket}/{root}",
            overwrite=True,
            stream=1,
        )
    assert s3.get_object(Bucket=source_bucket, Key=key)["Body"].read() == original
