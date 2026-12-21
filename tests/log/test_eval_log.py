import base64
import hashlib
import io
import json
import math
import operator
import os
import pickle
import re
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal, NamedTuple, cast
from unittest.mock import patch
from zipfile import ZipFile

import anyio
import pytest
from pydantic import BaseModel, ConfigDict
from pydantic_core import PydanticSerializationError
from test_helpers.utils import skip_if_trio
from typing_extensions import override

from inspect_ai import Task, eval, eval_async
from inspect_ai._util._async import current_async_backend, tg_collect
from inspect_ai._util.asyncfiles import (
    S3_COMPOSE_MIN_PREFIX,
    AsyncFilesystem,
    ComposeSource,
    _s3_copy_ranges,
)
from inspect_ai._util.constants import get_deserializing_context
from inspect_ai._util.content import ContentDocument
from inspect_ai._util.error import WriteConflictError
from inspect_ai._util.file import FileInfo, filesystem, local_path
from inspect_ai.dataset import Sample
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._sample_init import SampleInitEvent
from inspect_ai.event._sandbox import SandboxEvent
from inspect_ai.event._score_edit import ScoreEditEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._subtask import SubtaskEvent
from inspect_ai.event._timeline import TimelineEvent, timeline_build
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log import (
    EvalError,
    EvalShardEntry,
    EvalShards,
    read_eval_log,
)
from inspect_ai.log._edit import ProvenanceData
from inspect_ai.log._file import (
    ReadEvalLogsProgress,
    list_eval_logs,
    log_files_from_ls,
    read_eval_log_async,
    read_eval_log_headers,
    read_eval_log_sample,
    read_eval_log_sample_summaries_async,
    read_eval_log_samples,
    write_eval_log,
    write_eval_log_async,
)
from inspect_ai.log._log import EvalLog, EvalSample, EvalSpec, EvalStats
from inspect_ai.model import ChatMessage, ModelUsage, get_model
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import requested_model
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.scorer import (
    Metric,
    SampleScore,
    Score,
    Scorer,
    Target,
    exact,
    mean,
    metric,
    scorer,
)
from inspect_ai.solver import (
    Generate,
    TaskState,
    generate,
    solver,
)
from inspect_ai.util import SandboxEnvironmentType
from inspect_ai.util._checkpoint.config import CheckpointSampleConfig


def log_path(file: str) -> str:
    return os.path.join("tests", "log", "test_eval_log", f"{file}.txt")


def read_log(file: str, header_only: bool = False) -> EvalLog:
    return read_eval_log(file, header_only=header_only, format="json")


class NotSerializable:
    name: str


@pytest.mark.parametrize("format", ["json", "eval"])
def test_removed_web_browser_log_round_trip(
    tmp_path: Path, format: Literal["json", "eval"]
) -> None:
    """Old browser results and stored state remain readable without the tools."""
    source = (
        Path(__file__).parents[1]
        / "analysis/test_logs/2025-05-12T20-27-36-04-00_browser.json"
    )
    log = read_eval_log(source)
    assert log.samples
    sample = log.samples[0]
    browser_events = [
        event
        for event in sample.events
        if isinstance(event, ToolEvent) and event.function.startswith("web_browser_")
    ]
    assert browser_events
    assert any(key.startswith("WebBrowserStore:") for key in sample.store)

    target = tmp_path / f"browser.{format}"
    write_eval_log(log, target, format=format)
    restored = read_eval_log(target)
    assert restored.samples
    restored_sample = restored.samples[0]
    assert restored_sample.store == sample.store
    assert restored_sample.messages == sample.messages
    assert [
        event
        for event in restored_sample.events
        if isinstance(event, ToolEvent) and event.function.startswith("web_browser_")
    ] == browser_events


def test_ignore_unserializable():
    @solver
    def inject_unserializable():
        async def solve(state: TaskState, generate: Generate):
            state.metadata["not serializable"] = NotSerializable
            return state

        return solve

    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        solver=[inject_unserializable(), generate()],
    )

    try:
        eval(tasks=task, model="mockllm/model")
    except PydanticSerializationError:
        assert False, "Eval raised Pydantic serialization error."


def test_read_nan():
    def check_for_nan(log):
        assert math.isnan(log.results.metrics.get("accuracy").value)

    log_file = log_path("log_with_nan")
    check_for_nan(read_log(log_file))
    check_for_nan(read_log(log_file, header_only=True))


def test_fail_invalid():
    check_log_raises(log_path("log_invalid"))


def test_fail_version():
    check_log_raises(log_path("log_version_3"))


def test_valid_log_header():
    log = read_log(log_path("log_valid"), header_only=True)
    assert log.eval.metadata["meaning_of_life"] == 42


def test_migrate_length_stop_reason():
    log = read_log(log_path("log_length_stop_reason"))
    assert log.samples[0].output.stop_reason == "max_tokens"


def test_read_sample():
    log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.json")
    with tempfile.TemporaryDirectory() as tmpdirname:
        # try out json file
        sample = read_eval_log_sample(log_file, 1, 1)
        assert sample.target == " Yes"

        # try out eval file
        log = read_eval_log(log_file)
        eval_log_path = os.path.join(tmpdirname, "new_log.eval")
        write_eval_log(log, eval_log_path)
        sample = read_eval_log_sample(eval_log_path, 1, 1)
        assert sample.target == " Yes"


def test_read_sample_by_uuid():
    log_files = [
        os.path.join("tests", "log", "test_eval_log", file)
        for file in ["log_read_sample.json", "log_read_sample.eval"]
    ]
    for log_file in log_files:
        sampleA = read_eval_log_sample(log_file, id=1, epoch=1)
        sampleB = read_eval_log_sample(log_file, uuid=sampleA.uuid)
        assert sampleA.id == sampleB.id
        assert sampleA.epoch == sampleB.epoch
        assert sampleA.uuid == sampleB.uuid
        assert sampleA.input == sampleB.input


def test_read_sample_with_exclude_fields():
    eval_log_file = os.path.join(
        "tests", "log", "test_eval_log", "log_read_sample.eval"
    )
    sample = read_eval_log_sample(
        eval_log_file, id=1, epoch=1, exclude_fields={"store", "events"}
    )
    assert sample.id == 1
    assert sample.epoch == 1
    assert sample.input is not None
    assert not sample.store
    assert not sample.events


def test_log_location():
    json_log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.json")
    check_log_location(json_log_file)
    eval_log_file = os.path.join("tests", "log", "test_eval_log", "log_streaming.eval")
    check_log_location(eval_log_file)


def test_can_round_trip_serialize_model_event():
    original = ModelEvent(
        model="model",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(),
        # Set timestamp to a timezone-aware datetime object because when serializing to
        # JSON, the datetime is converted to a timezone-aware string.
        # If we set the timestamp to a timezone-naive datetime object (default
        # behaviour), the deserialized object will have a timezone-aware datetime object
        # and the assert will fail.
        timestamp=datetime.now(timezone.utc),
    )

    serialized = original.model_dump_json()
    deserialized = ModelEvent.model_validate_json(serialized)

    assert original == deserialized


def test_model_event_requested_model_round_trips_through_log(tmp_path: Path) -> None:
    @solver
    def bridged_generate():
        async def solve(state: TaskState, generate: Generate):
            with requested_model("gpt-4o-mini"):
                return await generate(state)

        return solve

    task = Task(dataset=[Sample(input="Say hello.")], solver=bridged_generate())
    log = eval(task, model="mockllm/model", log_dir=str(tmp_path))[0]
    assert log.status == "success"

    read_back = read_eval_log(log.location)
    assert read_back.samples is not None
    events = [e for e in read_back.samples[0].events if isinstance(e, ModelEvent)]
    assert [(e.model, e.requested_model) for e in events] == [
        ("mockllm/model", "gpt-4o-mini")
    ]


def test_model_event_requested_model_absent_in_older_log() -> None:
    log = read_eval_log(
        os.path.join("tests", "log", "test_eval_log", "log_read_sample.eval")
    )
    assert log.samples is not None
    events = [e for s in log.samples for e in s.events if isinstance(e, ModelEvent)]
    assert events
    assert all(e.requested_model is None for e in events)


def _inject_invalid_unicode_into_log(log: EvalLog) -> EvalLog:
    # Ensure samples exist
    assert log.samples is not None and len(log.samples) > 0
    sample = log.samples[0]
    # Inject invalid surrogate into the model output content
    surrogate_input = "\udc00"
    sample.output = ModelOutput.from_content(
        model="mockllm/model",
        content=f"This is a surrogate: {surrogate_input}",
    )
    # Sanity check the invalid content is present in the in-memory object
    assert sample.output.choices[0].message.content == "This is a surrogate: \udc00"
    return log


def test_json_log_writer_handles_invalid_unicode_safely(tmp_path: str):
    # Read a valid log, mutate it to include invalid unicode in model output
    log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.json")
    log = read_eval_log(log_file)
    log = _inject_invalid_unicode_into_log(log)

    # Attempt to write as .json should raise due to unsafe serialization path
    out_path = os.path.join(tmp_path, "bad_unicode_log.json")
    write_eval_log(log, out_path)

    # Read the log back in
    roundtripped_log = read_eval_log(out_path)
    assert roundtripped_log.samples and len(roundtripped_log.samples) > 0
    assert (
        roundtripped_log.samples[0].output.choices[0].message.content
        == "This is a surrogate: \\udc00"
    )


def test_eval_log_writer_handles_invalid_unicode_safely(tmp_path: str):
    # Read a valid log, mutate it to include invalid unicode in model output
    log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.json")
    log = read_eval_log(log_file)
    log = _inject_invalid_unicode_into_log(log)

    # Attempt to write as .eval should raise due to unsafe serialization path
    out_path = os.path.join(tmp_path, "bad_unicode_log.eval")
    write_eval_log(log, out_path)

    # Read the log back in
    roundtripped_log = read_eval_log(out_path)
    assert roundtripped_log.samples and len(roundtripped_log.samples) > 0
    assert (
        roundtripped_log.samples[0].output.choices[0].message.content
        == "This is a surrogate: \\udc00"
    )


def test_can_round_trip_serialize_tool_event():
    original = ToolEvent(
        id="id", function="fn", arguments={}, timestamp=datetime.now(timezone.utc)
    )

    serialized = original.model_dump_json()
    deserialized = ToolEvent.model_validate_json(serialized)

    assert original == deserialized


def test_can_round_trip_serialize_tool_event_with_document_result():
    """ToolEvent round-trips document results through JSON serialization."""
    original = ToolEvent(
        id="id",
        function="fn",
        arguments={},
        result=[ContentDocument(document="/path/to/report.pdf")],
        timestamp=datetime.now(timezone.utc),
    )

    serialized = original.model_dump_json()
    deserialized = ToolEvent.model_validate_json(serialized)

    assert original == deserialized


def test_can_round_trip_serialize_sample_init_event_with_none_state():
    # the eval recorder writes events with exclude_none=True, so a None state
    # is omitted from the written JSON and must not fail validation on read
    original = SampleInitEvent(
        sample=Sample(input="input"),
        state=None,
        timestamp=datetime.now(timezone.utc),
    )

    serialized = original.model_dump_json(exclude_none=True)
    assert '"state"' not in serialized
    deserialized = SampleInitEvent.model_validate_json(serialized)

    assert original == deserialized


def test_sample_init_event_omits_description_for_older_readers():
    original = SampleInitEvent(
        sample=Sample(input="input", description="solve this"),
        state=None,
        timestamp=datetime.now(timezone.utc),
    )

    serialized = original.model_dump(mode="json", exclude_none=True)
    legacy_sample = serialized["sample"]

    class PreviousSampleReader(BaseModel):
        model_config = ConfigDict(extra="forbid")

        input: str
        target: str | list[str]

    assert "description" not in legacy_sample
    PreviousSampleReader.model_validate(legacy_sample)
    assert SampleInitEvent.model_validate(serialized).sample.description is None

    schema = SampleInitEvent.model_json_schema(mode="serialization")
    assert schema["$defs"]["Sample"]
    assert schema["properties"]["sample"] == {"$ref": "#/$defs/Sample"}

    # The omission is specific to the event; persisted eval samples retain it.
    assert original.sample.model_dump(exclude_none=True)["description"] == "solve this"


def test_can_round_trip_serialize_sandbox_event():
    original = SandboxEvent(action="exec", timestamp=datetime.now(timezone.utc))

    serialized = original.model_dump_json()
    deserialized = SandboxEvent.model_validate_json(serialized)

    assert original == deserialized


def test_can_round_trip_serialize_subtask_event():
    original = SubtaskEvent(name="name", input={}, timestamp=datetime.now(timezone.utc))

    serialized = original.model_dump_json()
    deserialized = SubtaskEvent.model_validate_json(serialized)

    assert original == deserialized


def test_can_round_trip_serialize_score_edit_event():
    from inspect_ai.scorer._metric import ScoreEdit

    provenance = ProvenanceData(author="test_user", reason="Test edit")
    edit = ScoreEdit(value="I", provenance=provenance)
    original = ScoreEditEvent(
        score_name="test_scorer", edit=edit, timestamp=datetime.now(timezone.utc)
    )

    serialized = original.model_dump_json()
    deserialized = ScoreEditEvent.model_validate_json(serialized)

    assert original == deserialized


def test_can_load_log_with_all_tool_call_errors():
    # Log file contains all supported tool call errors.
    log_file = os.path.join("tests", "log", "test_eval_log", "log_tool_call_error.json")

    read_eval_log(log_file)


def test_log_provides_migrated_task_passed_args():
    log_file = os.path.join("tests", "log", "test_eval_log", "log_tool_call_error.json")
    log = read_eval_log(log_file)
    assert log.eval.task_args_passed == {"foo": "bar"}


def check_log_location(log_file: str):
    location = filesystem(log_file).info(log_file).name
    log = read_eval_log(location)
    assert log.location == location
    log = read_eval_log(location, header_only=True)
    assert log.location == location


def check_log_raises(log_file):
    with pytest.raises(ValueError):
        read_log(log_file)
    with pytest.raises(ValueError):
        read_log(log_file, header_only=True)


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_lone_surrogate_in_model_input_is_logged(
    tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    task = Task(
        dataset=[
            Sample(
                input="hi " + chr(0xD800) + " there",
                target="x",
            )
        ],
        solver=generate(),
    )

    [log] = eval(
        task,
        model="mockllm/model",
        log_dir=str(tmp_path),
        log_format=log_format,
        display="none",
    )

    assert log.status == "success"
    assert log.error is None
    assert log.samples is not None
    assert len(log.samples) == 1
    assert log.samples[0].input in (
        "hi \ud800 there",
        "hi \\ud800 there",
    )

    read_back = read_eval_log(log.location)
    assert read_back.status == "success"
    assert read_back.error is None
    assert read_back.samples is not None
    assert len(read_back.samples) == 1
    assert read_back.samples[0].input in (
        "hi \ud800 there",
        "hi \\ud800 there",
    )

    expected_inputs = ("hi \ud800 there", "hi \\ud800 there")
    for sample in (log.samples[0], read_back.samples[0]):
        [model_event] = [
            event for event in sample.events if isinstance(event, ModelEvent)
        ]
        assert any(message.text in expected_inputs for message in model_event.input)


def test_unicode_surrogates_are_escaped():
    task = Task(
        dataset=[Sample(input="Say hello.", target="Hello")],
        solver=generate(),
        scorer=exact(),
    )

    [log] = eval(
        tasks=task,
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.from_content(
                    model="mockllm/model",
                    content="\udc00\udc00\udc00",
                )
            ],
        ),
    )
    assert log.status == "success"
    sample = log.samples[0]
    assert sample.output.message.text == "\\udc00\\udc00\\udc00"
    assert sample.scores["exact"].answer == "\\udc00\\udc00\\udc00"


@pytest.mark.parametrize("resolve_attachments", [True, False, "full", "core"])
def test_message_deduplication(
    resolve_attachments: bool | Literal["full", "core"],
):
    log_file = os.path.join(
        "tests", "log", "test_eval_log", "log_message_deduplication.eval"
    )

    sample = read_eval_log_sample(
        log_file, id=0, epoch=1, resolve_attachments=resolve_attachments
    )

    # Messages appearing across multiple model event inputs should share
    # object identity (from the message pool). sample.messages is not
    # deduplicated against the pool since it reflects final state.
    messages_by_id = {}
    for event in sample.events:
        if isinstance(event, ModelEvent):
            for message in event.input:
                if message.id is None:
                    continue
                if message.id not in messages_by_id:
                    messages_by_id[message.id] = message
                else:
                    assert message is messages_by_id[message.id]


@pytest.mark.parametrize("format", ["json", "eval"])
def test_read_bytes_format(format):
    file_path = os.path.join("tests", "log", "test_eval_log", f"log_formats.{format}")

    log = read_eval_log(file_path)

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    bytesio = io.BytesIO(file_bytes)
    log2 = read_eval_log(bytesio, format=format)

    assert not log2.location
    assert log.eval.task == log2.eval.task
    assert log2.samples


def _log_bytes_with_location(format: Literal["json", "eval"], location: str) -> bytes:
    """Fixture log bytes with a `location` key added to the serialized EvalLog."""
    file_path = os.path.join("tests", "log", "test_eval_log", f"log_formats.{format}")
    if format == "json":
        with open(file_path, "rb") as f:
            return json.dumps({**json.load(f), "location": location}).encode()
    buf = io.BytesIO()
    with ZipFile(file_path) as src, ZipFile(buf, "w") as dst:
        for name in src.namelist():
            content = src.read(name)
            if name == "header.json":
                header = {**json.loads(content), "location": location}
                content = json.dumps(header).encode()
            dst.writestr(name, content)
    return buf.getvalue()


@pytest.mark.parametrize("format", ["json", "eval"])
@pytest.mark.parametrize("header_only", [False, True])
@pytest.mark.parametrize("auto", [False, True])
def test_read_bytes_ignores_location_in_content(
    format: Literal["json", "eval"], header_only: bool, auto: bool, tmp_path: Path
) -> None:
    """A stream read returns an empty location whatever the bytes contain."""
    embedded = tmp_path / f"embedded.{format}"
    log_bytes = _log_bytes_with_location(format, str(embedded))

    log = read_eval_log(
        io.BytesIO(log_bytes),
        header_only=header_only,
        format="auto" if auto else format,
    )

    assert log.location == ""
    with pytest.raises(ValueError, match="does not have a location"):
        write_eval_log(log)
    assert not embedded.exists()


def test_rewrite_eval_zip_dedupes_duplicate_members():
    """A header rewrite keeps one entry per duplicate member name.

    A requeued sample's fresh record supersedes the prior one as a duplicate
    zip member (last entry wins on read); the rewrite must copy only that
    winning entry — not double it — and must not emit zipfile's
    duplicate-name warning.
    """
    import warnings
    from zipfile import ZipFile

    from inspect_ai.log._recorders.eval import _rewrite_eval_zip_with_new_header

    file_path = os.path.join("tests", "log", "test_eval_log", "log_formats.eval")
    log = read_eval_log(file_path)
    with open(file_path, "rb") as f:
        buf = io.BytesIO(f.read())

    member = "samples/1_epoch_1.json"
    superseding = b'{"superseding": true}'
    with warnings.catch_warnings(), ZipFile(buf, "a") as zf:
        warnings.filterwarnings("ignore", message="Duplicate name:")
        zf.writestr(member, superseding)

    with warnings.catch_warnings():
        warnings.filterwarnings("error", message="Duplicate name:")
        rewritten = _rewrite_eval_zip_with_new_header(buf.getvalue(), log)

    with ZipFile(io.BytesIO(rewritten)) as result:
        assert result.namelist().count(member) == 1
        assert result.read(member) == superseding


def test_read_eval_log_samples_with_duplicate_members(tmp_path):
    """`read_eval_log_samples` yields the superseding record, once.

    A requeued sample's fresh record is appended as a duplicate zip member
    (last entry wins on name-based reads); the per-(id, epoch) generator must
    yield exactly one sample per key, carrying the fresh record.
    """
    import shutil
    import warnings
    from zipfile import ZipFile

    src = os.path.join("tests", "log", "test_eval_log", "log_formats.eval")
    log_file = str(tmp_path / "requeued.eval")
    shutil.copy(src, log_file)

    fresh = read_eval_log_sample(src, id=1, epoch=1)
    fresh.metadata = {**(fresh.metadata or {}), "requeued": True}
    with warnings.catch_warnings(), ZipFile(log_file, "a") as zf:
        warnings.filterwarnings("ignore", message="Duplicate name:")
        zf.writestr("samples/1_epoch_1.json", fresh.model_dump_json(exclude_none=True))

    samples = list(read_eval_log_samples(log_file))
    assert len(samples) == 1
    assert samples[0].id == 1 and samples[0].epoch == 1
    assert samples[0].metadata is not None
    assert samples[0].metadata["requeued"] is True


@pytest.mark.parametrize("format", ["json", "eval"])
def test_read_bytes_format_detection(format):
    file_path = os.path.join("tests", "log", "test_eval_log", f"log_formats.{format}")

    log = read_eval_log(file_path)

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    bytesio = io.BytesIO(file_bytes)
    log2 = read_eval_log(bytesio, format="auto")

    assert log.eval.task == log2.eval.task
    assert log2.samples


@pytest.mark.parametrize("format", ["json", "eval"])
def test_read_bytes_header(format):
    file_path = os.path.join("tests", "log", "test_eval_log", f"log_formats.{format}")

    log = read_eval_log(file_path, header_only=True)

    with open(file_path, "rb") as f:
        file_bytes = f.read()

    bytesio = io.BytesIO(file_bytes)
    log2 = read_eval_log(bytesio, header_only=True, format=format)

    assert log2.samples is None
    assert log.eval.task == log2.eval.task


log_formats_eval = os.path.join("tests", "log", "test_eval_log", "log_formats.eval")


def _eval_shards(selection: Literal["ids", "count", "none"]) -> EvalShards:
    return EvalShards(
        selection=selection,
        sample_count=3 if selection == "count" else None,
        ledger=[
            EvalShardEntry(
                shard="0",
                log="2026-09-24T11-00-00+00-00_task_aaa.eval",
                eval_set_id="set-1",
                status="success",
                samples=4,
                started_at="2026-09-24T11:00:00+00:00",
                completed_at="2026-09-24T11:30:00+00:00",
                model_usage={
                    "mockllm/model": ModelUsage(
                        input_tokens=10, output_tokens=5, total_tokens=15
                    )
                },
                role_usage={
                    "grader": ModelUsage(
                        input_tokens=3, output_tokens=1, total_tokens=4
                    )
                },
                size=1234,
                etag='"0123abcd"',
                mtime=1790247600.5,
            ),
            EvalShardEntry(
                shard="1",
                log="2026-09-24T11-05-00+00-00_task_bbb.eval",
                status="error",
                error=EvalError(
                    message="boom", traceback="Traceback", traceback_ansi="Traceback"
                ),
                samples=1,
                started_at="2026-09-24T11:05:00+00:00",
                size=99,
            ),
        ],
    )


def _eval_log_header_json(location: str) -> dict[str, Any]:
    with ZipFile(location) as zf:
        return cast(dict[str, Any], json.loads(zf.read("header.json")))


@pytest.mark.parametrize("selection", ["ids", "count", "none"])
def test_eval_log_header_round_trips_shards(
    tmp_path: Path, selection: Literal["ids", "count", "none"]
) -> None:
    log = read_eval_log(log_formats_eval, header_only=True)
    shards = _eval_shards(selection)
    log.eval.shards = shards
    location = str(tmp_path / "merged.eval")
    write_eval_log(log, location)

    stored = _eval_log_header_json(location)["eval"]["shards"]
    assert stored["selection"] == selection
    if selection == "count":
        assert stored["sample_count"] == 3
        assert set(stored) == {"selection", "sample_count", "ledger"}
    else:
        assert set(stored) == {"selection", "ledger"}
    assert set(stored["ledger"][0]) == {
        "shard",
        "log",
        "eval_set_id",
        "status",
        "samples",
        "started_at",
        "completed_at",
        "model_usage",
        "role_usage",
        "size",
        "etag",
        "mtime",
    }
    assert stored["ledger"][0]["samples"] == 4
    assert stored["ledger"][0]["etag"] == '"0123abcd"'
    assert "error" not in stored["ledger"][0]
    assert stored["ledger"][1]["error"]["message"] == "boom"
    assert "etag" not in stored["ledger"][1]
    assert "mtime" not in stored["ledger"][1]

    assert read_eval_log(location).eval.shards == shards
    assert read_eval_log(location, header_only=True).eval.shards == shards


def test_eval_log_header_without_shards_has_no_shards_key(tmp_path: Path) -> None:
    log = read_eval_log(log_formats_eval, header_only=True)
    assert log.eval.shards is None
    location = str(tmp_path / "plain.eval")
    write_eval_log(log, location)

    assert "shards" not in _eval_log_header_json(location)["eval"]
    assert read_eval_log(location, header_only=True).eval.shards is None


def test_eval_log_header_with_unknown_keys_validates(tmp_path: Path) -> None:
    log = read_eval_log(log_formats_eval, header_only=True)
    shards = _eval_shards("ids")
    log.eval.shards = shards
    written = str(tmp_path / "written.eval")
    write_eval_log(log, written)

    # a header from a newer writer, with keys this version does not know
    header = _eval_log_header_json(written)
    header["eval"]["future_eval_field"] = "x"
    header["eval"]["shards"]["future_shards_field"] = 1
    header["eval"]["shards"]["ledger"][0]["future_entry_field"] = {"x": 1}
    location = str(tmp_path / "newer.eval")
    with ZipFile(written) as src, ZipFile(location, "w") as dst:
        for info in src.infolist():
            if info.filename != "header.json":
                dst.writestr(info, src.read(info))
        dst.writestr("header.json", json.dumps(header))

    read = read_eval_log(location, header_only=True)
    assert read.eval.shards == shards


list_logs_dir = os.path.join("tests", "log", "test_list_logs")


def test_progress_called_with_read_eval_log_headers():
    log_files = list_eval_logs(list_logs_dir, formats=["eval", "json"])

    class TrackingProgress(ReadEvalLogsProgress):
        def __init__(self) -> None:
            self.total: int | None = None
            self.read_files: list[str] = []

        @override
        def before_reading_logs(self, total_files: int) -> None:
            self.total = total_files

        @override
        def after_read_log(self, log_file: str) -> None:
            self.read_files.append(log_file)

    progress = TrackingProgress()
    headers = read_eval_log_headers(log_files, progress)

    assert progress.total == len(log_files)
    assert len(progress.read_files) == len(log_files)
    assert len(headers) == len(log_files)


# =============================================================================
# Tests that verify eval log reading works under the Trio backend.
#
# NOTE: We use anyio.run(backend="trio") directly rather than
# @pytest.mark.anyio because pytest-asyncio's asyncio_mode=auto
# intercepts the [trio] variant and runs it under asyncio, masking the bug.
# =============================================================================


def test_read_eval_log_header_trio():
    """Test reading .eval log header works under the Trio backend."""
    import anyio

    from inspect_ai._util.asyncfiles import AsyncFilesystem
    from inspect_ai.log._file import read_eval_log_async

    eval_log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.eval")

    async def main() -> None:
        async with AsyncFilesystem():
            log = await read_eval_log_async(eval_log_file, header_only=True)

        assert log.eval is not None
        assert log.status is not None
        assert log.samples is None  # header_only

    anyio.run(main, backend="trio")


def test_read_eval_log_full_trio():
    """Test reading full .eval log works under the Trio backend."""
    import anyio

    from inspect_ai._util.asyncfiles import AsyncFilesystem
    from inspect_ai.log._file import read_eval_log_async

    eval_log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.eval")

    async def main() -> None:
        async with AsyncFilesystem():
            log = await read_eval_log_async(eval_log_file)

        assert log.eval is not None
        assert log.samples is not None
        assert len(log.samples) > 0

    anyio.run(main, backend="trio")


def test_read_eval_log_exclude_fields_trio():
    """Reading a .eval log with exclude_fields works under the Trio backend.

    exclude_fields routes through ijson's streaming parse_async, whose default
    yajl2_c backend is asyncio-only and raises "trio.run received unrecognized
    yield message None" under trio. This pins the pure-Python fallback.
    """
    import anyio

    from inspect_ai._util.asyncfiles import AsyncFilesystem
    from inspect_ai.log._file import read_eval_log_async

    eval_log_file = os.path.join("tests", "log", "test_eval_log", "log_formats.eval")

    async def main() -> None:
        async with AsyncFilesystem():
            log = await read_eval_log_async(eval_log_file, exclude_fields={"messages"})

        assert log.eval is not None
        assert log.samples is not None
        assert len(log.samples) > 0

    anyio.run(main, backend="trio")


def test_read_eval_log_sample_trio():
    """Test reading a sample from .eval log works under the Trio backend."""
    import anyio

    from inspect_ai._util.asyncfiles import AsyncFilesystem
    from inspect_ai.log._file import read_eval_log_sample_async

    eval_log_file = os.path.join(
        "tests", "log", "test_eval_log", "log_read_sample.eval"
    )

    async def main() -> None:
        async with AsyncFilesystem():
            sample = await read_eval_log_sample_async(eval_log_file, id=1, epoch=1)

        assert sample.id == 1
        assert sample.epoch == 1

    anyio.run(main, backend="trio")


# =============================================================================
# Tests for ZipLogFile flush cycles
# =============================================================================


@skip_if_trio
async def test_zip_log_file_flush_cycles() -> None:
    """Test that multiple flush cycles produce a valid .eval file."""
    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalSample,
        EvalSpec,
    )
    from inspect_ai.log._recorders.eval import LogStart, ZipLogFile
    from inspect_ai.model._model_output import ModelOutput

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "test.eval")

        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="test_task",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=6),
            config=EvalConfig(),
        )
        plan = EvalPlan()
        log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

        zip_log = ZipLogFile(eval_path)
        await zip_log.init(log_start=None, summary_counter=0, summaries=[])
        await zip_log.start(log_start)

        # Write samples in 3 batches with flush between each
        all_sample_ids: list[int] = []
        for batch in range(3):
            for i in range(2):
                sample_id = batch * 2 + i + 1
                all_sample_ids.append(sample_id)
                sample = EvalSample(
                    id=sample_id,
                    epoch=1,
                    input=f"input {sample_id}",
                    target=f"target {sample_id}",
                    output=ModelOutput.from_content(
                        model="mockllm/model",
                        content=f"output {sample_id}",
                    ),
                    messages=[],
                )
                await zip_log.buffer_sample(sample)
            await zip_log.write_buffered_samples()
            await zip_log.flush()

        await zip_log.close(header_only=False)

        # Read back and verify
        log = read_eval_log(eval_path)
        assert log.eval.task == "test_task"
        assert log.samples is not None
        assert len(log.samples) == 6
        read_ids = sorted([s.id for s in log.samples])
        assert read_ids == all_sample_ids


def test_zip_log_file_flush_cycles_s3_trio(mock_s3: None) -> None:
    """A trio eval flushing a sub-8MB .eval log to S3 keeps its temp file open.

    Regression test: the trio backend uploads via sync boto3, and s3transfer's
    non-multipart PUT (below the 8MB threshold) closed the source fileobj, so
    the reopen after flush crashed with "ValueError: seek of closed file".
    Uses anyio.run(backend="trio") directly for the reason in the NOTE above.
    """
    import anyio

    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalSpec,
    )
    from inspect_ai.log._recorders.eval import LogStart, ZipLogFile

    eval_path = "s3://test-bucket/flush_cycles_trio/test.eval"

    eval_spec = EvalSpec(
        created=datetime.now(timezone.utc).isoformat(),
        task="test_task",
        model="mockllm/model",
        dataset=EvalDataset(name="test", samples=4),
        config=EvalConfig(),
    )
    log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=EvalPlan())

    async def main() -> None:
        zip_log = ZipLogFile(eval_path)
        await zip_log.init(log_start=None, summary_counter=0, summaries=[])
        await zip_log.start(log_start)

        # write samples in 2 batches with a flush between: the second batch's
        # writes (and second flush) require the temp file the first flush
        # uploaded to still be open
        for batch in range(2):
            for i in range(2):
                sample_id = batch * 2 + i + 1
                sample = EvalSample(
                    id=sample_id,
                    epoch=1,
                    input=f"input {sample_id}",
                    target=f"target {sample_id}",
                    output=ModelOutput.from_content(
                        model="mockllm/model",
                        content=f"output {sample_id}",
                    ),
                    messages=[],
                )
                await zip_log.buffer_sample(sample)
            await zip_log.write_buffered_samples()
            await zip_log.flush()

        await zip_log.close(header_only=False)

    anyio.run(main, backend="trio")

    # read back and verify (outside the trio context)
    log = read_eval_log(eval_path)
    assert log.eval.task == "test_task"
    assert log.samples is not None
    assert sorted([s.id for s in log.samples]) == [1, 2, 3, 4]


async def test_zip_log_write_buffered_samples_yields_between_samples() -> None:
    """Regression test for the checkpoint in ``write_buffered_samples``.

    Each buffered sample serializes and compresses synchronously on the event
    loop, so the flush must yield between samples — otherwise a large batch
    monopolizes the loop (starving in-flight samples and the control-channel
    server). Assert a sibling task gets scheduled while the flush iterates by
    recording its progress counter at each zip member write.
    """
    from unittest.mock import patch

    import anyio
    import anyio.lowlevel

    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalSample,
        EvalSpec,
    )
    from inspect_ai.log._recorders.eval import LogStart, ZipLogFile

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "test.eval")
        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="yield_test",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=5),
            config=EvalConfig(),
        )
        log_start = LogStart(
            version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=EvalPlan()
        )

        zip_log = ZipLogFile(eval_path)
        await zip_log.init(log_start=None, summary_counter=0, summaries=[])
        await zip_log.start(log_start)

        num_samples = 5
        for i in range(1, num_samples + 1):
            await zip_log.buffer_sample(
                EvalSample(id=i, epoch=1, input=f"input {i}", target="", messages=[])
            )

        counter = 0
        observed: list[int] = []
        flush_done = anyio.Event()

        original_writestr = zip_log._zip_writestr

        def recording_writestr(filename: str, data: object) -> None:
            observed.append(counter)
            original_writestr(filename, data)

        async def sibling() -> None:
            nonlocal counter
            while not flush_done.is_set():
                counter += 1
                await anyio.lowlevel.checkpoint()

        async with anyio.create_task_group() as tg:
            tg.start_soon(sibling)
            with patch.object(zip_log, "_zip_writestr", recording_writestr):
                await zip_log.write_buffered_samples()
            flush_done.set()

        # release the temp-file handle; flush first because close() on a
        # zip with unflushed writes closes the temp file out from under the
        # ZipFile's end-of-archive write
        await zip_log.flush()
        await zip_log.close(header_only=True)

        # num_samples sample members plus the summaries journal
        assert len(observed) == num_samples + 1
        # the sibling advanced while the flush iterated over the batch: with
        # no checkpoint in the loop the flush runs await-free, so the counter
        # would read identical at every sample write (asserting only across
        # the batch — not per adjacent pair — keeps this deterministic under
        # trio's batched scheduling as well as asyncio's FIFO)
        assert observed[num_samples - 1] > observed[0]


@skip_if_trio
async def test_zip_log_streaming_normalizes_unserializable_store() -> None:
    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalSample,
        EvalSpec,
    )
    from inspect_ai.log._recorders.buffer.history import SampleHistory
    from inspect_ai.log._recorders.eval import LogStart, ZipLogFile

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "test.eval")
        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="streaming_store_test",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=1),
            config=EvalConfig(),
        )
        log_start = LogStart(
            version=LOG_SCHEMA_VERSION,
            eval=eval_spec,
            plan=EvalPlan(),
        )
        sample = EvalSample(
            id=1,
            epoch=1,
            input="input",
            target="target",
            messages=[],
            store={"opaque": object()},
        )

        zip_log = ZipLogFile(eval_path)
        await zip_log.init(log_start=None, summary_counter=0, summaries=[])
        await zip_log.start(log_start)
        await zip_log.buffer_sample_streaming(sample, SampleHistory([], {}, {}, {}))
        await zip_log.flush()
        await zip_log.close(header_only=False)

        log = read_eval_log(eval_path)
        assert log.samples is not None
        assert log.samples[0].store["opaque"] is None


# =============================================================================
# Tests for LazyList / lazy sample loading
# =============================================================================


def _run_lazy_list_eval(tmp_path: Path, log_format: Literal["eval", "json"]) -> EvalLog:
    task = Task(
        dataset=[Sample(id=i, input=f"input {i}") for i in (1, 2, 3)],
        solver=[],
    )
    (log,) = eval(
        task, model="mockllm/model", log_dir=str(tmp_path), log_format=log_format
    )
    assert log.status == "success", log.error
    return log


@pytest.fixture
def lazy_list_log(tmp_path: Path) -> EvalLog:
    return _run_lazy_list_eval(tmp_path, "eval")


class _SampleLists(NamedTuple):
    lazy: list[EvalSample]
    plain: list[EvalSample]


@pytest.fixture
def sample_lists(lazy_list_log: EvalLog) -> _SampleLists:
    from inspect_ai.log._recorders.eval import LazyList

    lazy = lazy_list_log.samples
    assert isinstance(lazy, LazyList)
    assert lazy._lazy_data is not None and not lazy._lazy_data.loaded
    plain = read_eval_log(lazy_list_log.location).samples
    assert type(plain) is list
    return _SampleLists(lazy, plain)


def test_eval_returns_unloaded_samples(lazy_list_log: EvalLog) -> None:
    from inspect_ai.log._recorders.eval import LazyList

    samples = lazy_list_log.samples
    assert isinstance(samples, LazyList)
    lazy_data = samples._lazy_data
    assert lazy_data is not None and not lazy_data.loaded

    log_header = read_eval_log(lazy_list_log.location, header_only=True)
    log_header.samples = samples
    assert not lazy_data.loaded
    assert len(log_header.samples) == 3
    assert lazy_data.loaded


def test_pickle_eval_log_with_lazy_samples(lazy_list_log: EvalLog) -> None:
    restored = pickle.loads(pickle.dumps(lazy_list_log))

    assert isinstance(restored, EvalLog)
    assert restored.samples is not None
    assert [sample.id for sample in restored.samples] == [1, 2, 3]


@pytest.mark.parametrize(
    "validate", [False, True], ids=["constructor", "model_validate"]
)
def test_create_eval_log_with_lazy_samples(
    lazy_list_log: EvalLog, tmp_path: Path, validate: bool
) -> None:
    log = lazy_list_log
    if validate:
        new_log = EvalLog.model_validate(
            {
                "eval": log.eval,
                "plan": log.plan,
                "status": log.status,
                "samples": log.samples,
            }
        )
    else:
        new_log = EvalLog(
            eval=log.eval, plan=log.plan, status=log.status, samples=log.samples
        )

    path = tmp_path / "copied.eval"
    write_eval_log(new_log, path)
    samples = read_eval_log(path).samples
    assert samples is not None
    assert [sample.id for sample in samples] == [1, 2, 3]


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_copy_edit_write_eval_samples(
    tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    log = _run_lazy_list_eval(tmp_path, log_format)
    original = log.samples
    assert original is not None
    edited = original.copy()
    for sample in edited:
        sample.metadata["edited"] = True
    log.samples = edited
    write_eval_log(log)

    saved = read_eval_log(log.location).samples
    assert saved is not None
    assert [sample.id for sample in saved] == [1, 2, 3]
    assert all(sample.metadata.get("edited") is True for sample in saved)
    assert type(edited) is list and edited is not original
    assert edited[0] is original[0]


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda samples, value: samples.index(value, 1, -1), id="index"),
        pytest.param(lambda samples, value: samples.count(value), id="count"),
    ],
)
def test_lazy_list_search(
    sample_lists: _SampleLists,
    operation: Callable[[list[EvalSample], EvalSample], int],
) -> None:
    lazy, plain = sample_lists
    value = plain[1]
    assert operation(lazy, value) == operation(plain, value)


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(
            lambda samples, _: samples.sort(key=lambda s: str(s.id), reverse=True),
            id="sort",
        ),
        pytest.param(lambda samples, _: samples.reverse(), id="reverse"),
        pytest.param(lambda samples, _: samples.clear(), id="clear"),
        pytest.param(lambda samples, _: samples.pop(), id="pop"),
        pytest.param(lambda samples, value: samples.remove(value), id="remove"),
        pytest.param(lambda samples, value: samples.append(value), id="append"),
        pytest.param(lambda samples, value: samples.extend(iter([value])), id="extend"),
        pytest.param(lambda samples, value: samples.insert(1, value), id="insert"),
        pytest.param(
            lambda samples, value: operator.setitem(samples, 0, value), id="setitem"
        ),
        pytest.param(
            lambda samples, value: operator.setitem(samples, slice(0, 1), [value]),
            id="setitem_slice",
        ),
        pytest.param(lambda samples, _: operator.delitem(samples, 1), id="delitem"),
        pytest.param(
            lambda samples, _: operator.delitem(samples, slice(0, 2)),
            id="delitem_slice",
        ),
        pytest.param(
            lambda samples, value: operator.iadd(samples, iter([value])), id="iadd"
        ),
        pytest.param(lambda samples, _: operator.imul(samples, 2), id="imul"),
    ],
)
def test_lazy_list_mutation(
    sample_lists: _SampleLists,
    operation: Callable[[list[EvalSample], EvalSample], object],
) -> None:
    lazy, plain = sample_lists
    value = plain[1]
    actual = operation(lazy, value)
    expected = operation(plain, value)
    assert actual == expected
    assert (actual is lazy) == (expected is plain)
    assert list(lazy) == plain


@pytest.mark.parametrize(
    "operation", [operator.mul, lambda samples, n: n * samples], ids=["mul", "rmul"]
)
def test_lazy_list_repeat(
    sample_lists: _SampleLists,
    operation: Callable[[list[EvalSample], int], list[EvalSample]],
) -> None:
    lazy, plain = sample_lists
    repeated = operation(lazy, 2)
    assert type(repeated) is list
    assert repeated == operation(plain, 2)
    assert list(lazy) == plain


@pytest.mark.parametrize(
    ("operation", "prefix_length"),
    [
        pytest.param(operator.lt, 2, id="lt"),
        pytest.param(operator.le, 2, id="le"),
        pytest.param(operator.gt, 2, id="gt"),
        pytest.param(operator.ge, 2, id="ge"),
        pytest.param(operator.ne, 3, id="ne"),
    ],
)
def test_lazy_list_comparison(
    sample_lists: _SampleLists,
    operation: Callable[[list[EvalSample], list[EvalSample]], bool],
    prefix_length: int,
) -> None:
    lazy, plain = sample_lists
    other = plain[:prefix_length]

    assert operation(lazy, other) == operation(plain, other)


def test_lazy_list_comparison_loads_both_operands(
    lazy_list_log: EvalLog, sample_lists: _SampleLists
) -> None:
    from inspect_ai.log._recorders.eval import LazyList, _LazyLogData

    lazy, plain = sample_lists
    assert isinstance(lazy, LazyList)
    lazy_data = lazy._lazy_data
    other_data = _LazyLogData(lazy_list_log.location)
    other: LazyList[EvalSample] = LazyList(other_data)
    other_data.samples_list = other

    assert (lazy >= other) == (plain >= plain.copy())
    assert lazy_data is not None and lazy_data.loaded
    assert other_data.loaded


@skip_if_trio
async def test_concurrent_lazy_list_first_reads(tmp_path: Path) -> None:
    from inspect_ai.log._recorders.eval import LazyList

    task = Task(
        dataset=[Sample(id=i, input=f"input {i}") for i in (1, 2, 3)],
        solver=[],
    )
    (log,) = await eval_async(
        task, model="mockllm/model", log_dir=str(tmp_path), log_format="eval"
    )
    samples = log.samples
    assert isinstance(samples, LazyList)
    assert samples._lazy_data is not None and not samples._lazy_data.loaded

    async def count_samples() -> int:
        return len(samples)

    assert await tg_collect([count_samples, count_samples]) == [3, 3]
    assert [sample.id for sample in samples] == [1, 2, 3]


@skip_if_trio
async def test_lazy_list_mutation_during_first_read(
    sample_lists: _SampleLists,
) -> None:
    lazy, plain = sample_lists
    extra = plain[0].model_copy(update={"id": 4})
    read_started = anyio.Event()
    append_finished = anyio.Event()

    async def read_with_overlapping_append(*args: Any, **kwargs: Any) -> EvalLog:
        if not read_started.is_set():
            read_started.set()
            await append_finished.wait()
        return await read_eval_log_async(*args, **kwargs)

    async def read_length() -> None:
        len(lazy)

    async def append_sample() -> None:
        await read_started.wait()
        try:
            lazy.append(extra)
        finally:
            append_finished.set()

    with patch(
        "inspect_ai.log._file.read_eval_log_async", read_with_overlapping_append
    ):
        await tg_collect([read_length, append_sample])

    assert [sample.id for sample in lazy] == [1, 2, 3, 4]


@skip_if_trio
async def test_lazy_list_defers_loading() -> None:
    """Test that close(header_only=False) returns LazyList and defers loading."""
    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalSample,
        EvalSpec,
    )
    from inspect_ai.log._recorders.eval import LazyList, LogStart, ZipLogFile
    from inspect_ai.model._model_output import ModelOutput

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "test.eval")

        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="lazy_test",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=4),
            config=EvalConfig(),
        )
        plan = EvalPlan()
        log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

        zip_log = ZipLogFile(eval_path)
        await zip_log.init(log_start=None, summary_counter=0, summaries=[])
        await zip_log.start(log_start)

        for i in range(1, 5):
            sample = EvalSample(
                id=i,
                epoch=1,
                input=f"input {i}",
                target=f"target {i}",
                output=ModelOutput.from_content(
                    model="mockllm/model",
                    content=f"output {i}",
                ),
                messages=[],
            )
            await zip_log.buffer_sample(sample)
        await zip_log.write_buffered_samples()
        await zip_log.flush()

        log = await zip_log.close(header_only=False)

        # Should be a LazyList instance (and also a list)
        assert isinstance(log.samples, LazyList)
        assert isinstance(log.samples, list)

        # The lazy data should not have been loaded yet
        lazy_data = log.samples._lazy_data
        assert lazy_data is not None
        assert not lazy_data.loaded

        # Accessing samples triggers loading
        assert len(log.samples) == 4
        assert lazy_data.loaded

        # Verify correct data
        sample_ids = sorted([s.id for s in log.samples])
        assert sample_ids == [1, 2, 3, 4]

    # Separate test block: model_dump() as the first access triggering lazy load
    with tempfile.TemporaryDirectory() as temp_dir2:
        from inspect_ai.log._recorders.eval import EvalRecorder

        eval_spec2 = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="lazy_dump_test",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=4),
            config=EvalConfig(),
        )

        recorder = EvalRecorder(temp_dir2)
        await recorder.log_init(eval_spec2, clean=True)
        await recorder.log_start(eval_spec2, EvalPlan())

        for i in range(1, 5):
            sample = EvalSample(
                id=i,
                epoch=1,
                input=f"input {i}",
                target=f"target {i}",
                output=ModelOutput.from_content(
                    model="mockllm/model",
                    content=f"output {i}",
                ),
                messages=[],
            )
            await recorder.log_sample(eval_spec2, sample)

        from inspect_ai.log._log import EvalResults, EvalStats

        log2 = await recorder.log_finish(
            eval_spec2,
            status="success",
            stats=EvalStats(),
            results=EvalResults(),
            reductions=None,
        )

        assert isinstance(log2.samples, LazyList)
        assert not log2.samples._lazy_data.loaded
        # Reductions should be None since none were written
        assert log2.reductions is None
        # model_dump() should be the first and only trigger for lazy load
        dumped = log2.model_dump()
        assert dumped["samples"] is not None
        assert len(dumped["samples"]) == 4


@skip_if_trio
@pytest.mark.parametrize("validate", [False, True], ids=["copy", "model_validate"])
async def test_lazy_list_with_reductions(validate: bool) -> None:
    """Test that reductions are also lazily loaded."""
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalResults,
        EvalSample,
        EvalSampleReductions,
        EvalSpec,
        EvalStats,
    )
    from inspect_ai.log._recorders.eval import EvalRecorder, LazyList
    from inspect_ai.model._model_output import ModelOutput

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="lazy_reductions_test",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=2),
            config=EvalConfig(),
        )

        recorder = EvalRecorder(temp_dir)
        await recorder.log_init(eval_spec, clean=True)
        await recorder.log_start(eval_spec, EvalPlan())

        for i in range(1, 3):
            sample = EvalSample(
                id=i,
                epoch=1,
                input=f"input {i}",
                target=f"target {i}",
                output=ModelOutput.from_content(
                    model="mockllm/model",
                    content=f"output {i}",
                ),
                messages=[],
            )
            await recorder.log_sample(eval_spec, sample)

        reductions = [
            EvalSampleReductions(
                scorer="test_scorer",
                samples=[],
            )
        ]

        log = await recorder.log_finish(
            eval_spec,
            status="success",
            stats=EvalStats(),
            results=EvalResults(),
            reductions=reductions,
        )

        # Both should be LazyList
        assert isinstance(log.samples, LazyList)
        assert isinstance(log.reductions, LazyList)

        if validate:
            new_log = EvalLog.model_validate(
                {"eval": log.eval, "plan": log.plan, "reductions": log.reductions}
            )
            assert new_log.reductions == reductions
        else:
            assert log.reductions.copy() == reductions
        assert len(log.samples) == 2


@skip_if_trio
async def test_lazy_list_eq_triggers_load() -> None:
    """Test that __eq__ on an unloaded LazyList triggers loading."""
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalResults,
        EvalSample,
        EvalSpec,
        EvalStats,
    )
    from inspect_ai.log._recorders.eval import EvalRecorder, LazyList
    from inspect_ai.model._model_output import ModelOutput

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="lazy_eq_test",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=2),
            config=EvalConfig(),
        )

        recorder = EvalRecorder(temp_dir)
        await recorder.log_init(eval_spec, clean=True)
        await recorder.log_start(eval_spec, EvalPlan())

        for i in range(1, 3):
            sample = EvalSample(
                id=i,
                epoch=1,
                input=f"input {i}",
                target=f"target {i}",
                output=ModelOutput.from_content(
                    model="mockllm/model",
                    content=f"output {i}",
                ),
                messages=[],
            )
            await recorder.log_sample(eval_spec, sample)

        log = await recorder.log_finish(
            eval_spec,
            status="success",
            stats=EvalStats(),
            results=EvalResults(),
            reductions=None,
        )

        assert isinstance(log.samples, LazyList)
        lazy_data = log.samples._lazy_data
        assert lazy_data is not None
        assert not lazy_data.loaded

        # Comparing with an empty list should trigger loading
        result = log.samples == []
        assert result is False
        assert lazy_data.loaded


@skip_if_trio
async def test_lazy_list_lazy_vs_lazy() -> None:
    """Test that __eq__ and __add__ between two LazyLists loads both sides."""
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalResults,
        EvalSample,
        EvalSpec,
        EvalStats,
    )
    from inspect_ai.log._recorders.eval import EvalRecorder, LazyList
    from inspect_ai.model._model_output import ModelOutput

    async def _make_lazy_log(
        temp_dir: str, task_name: str, sample_ids: list[int]
    ) -> EvalLog:
        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task=task_name,
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=len(sample_ids)),
            config=EvalConfig(),
        )
        recorder = EvalRecorder(temp_dir)
        await recorder.log_init(eval_spec, clean=True)
        await recorder.log_start(eval_spec, EvalPlan())
        for i in sample_ids:
            sample = EvalSample(
                id=i,
                epoch=1,
                input=f"input {i}",
                target=f"target {i}",
                output=ModelOutput.from_content(
                    model="mockllm/model", content=f"output {i}"
                ),
                messages=[],
            )
            await recorder.log_sample(eval_spec, sample)
        return await recorder.log_finish(
            eval_spec,
            status="success",
            stats=EvalStats(),
            results=EvalResults(),
            reductions=None,
        )

    with tempfile.TemporaryDirectory() as dir_a, tempfile.TemporaryDirectory() as dir_b:
        log_a = await _make_lazy_log(dir_a, "task_a", [1, 2])
        log_b = await _make_lazy_log(dir_b, "task_b", [1, 2])

        assert isinstance(log_a.samples, LazyList)
        assert isinstance(log_b.samples, LazyList)

        # Neither should be loaded yet
        lazy_a = log_a.samples._lazy_data
        lazy_b = log_b.samples._lazy_data
        assert lazy_a is not None and not lazy_a.loaded
        assert lazy_b is not None and not lazy_b.loaded

        # __eq__ should trigger loading on both sides (content differs, but
        # the important thing is that both sides get loaded)
        _ = log_a.samples == log_b.samples
        assert lazy_a.loaded
        assert lazy_b.loaded

    # Test __add__ with two fresh lazy lists
    with tempfile.TemporaryDirectory() as dir_c, tempfile.TemporaryDirectory() as dir_d:
        log_c = await _make_lazy_log(dir_c, "task_c", [1, 2])
        log_d = await _make_lazy_log(dir_d, "task_d", [3, 4])

        lazy_c = log_c.samples._lazy_data
        lazy_d = log_d.samples._lazy_data

        combined = log_c.samples + log_d.samples
        assert lazy_c.loaded
        assert lazy_d.loaded
        assert len(combined) == 4
        combined_ids = sorted([s.id for s in combined])
        assert combined_ids == [1, 2, 3, 4]

    # Test __radd__: regular_list + lazy_list
    with tempfile.TemporaryDirectory() as dir_e:
        log_e = await _make_lazy_log(dir_e, "task_e", [5, 6])
        lazy_e = log_e.samples._lazy_data
        assert not lazy_e.loaded

        result = [1, 2, 3] + log_e.samples
        assert lazy_e.loaded
        assert len(result) == 5


@skip_if_trio
async def test_lazy_list_header_only_no_lazy() -> None:
    """Test that close(header_only=True) does NOT use LazyList."""
    from inspect_ai._util.constants import LOG_SCHEMA_VERSION
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalSample,
        EvalSpec,
    )
    from inspect_ai.log._recorders.eval import LazyList, LogStart, ZipLogFile
    from inspect_ai.model._model_output import ModelOutput

    with tempfile.TemporaryDirectory() as temp_dir:
        eval_path = os.path.join(temp_dir, "test.eval")

        eval_spec = EvalSpec(
            created=datetime.now(timezone.utc).isoformat(),
            task="header_only_test",
            model="mockllm/model",
            dataset=EvalDataset(name="test", samples=2),
            config=EvalConfig(),
        )
        plan = EvalPlan()
        log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

        zip_log = ZipLogFile(eval_path)
        await zip_log.init(log_start=None, summary_counter=0, summaries=[])
        await zip_log.start(log_start)

        for i in range(1, 3):
            sample = EvalSample(
                id=i,
                epoch=1,
                input=f"input {i}",
                target=f"target {i}",
                output=ModelOutput.from_content(
                    model="mockllm/model",
                    content=f"output {i}",
                ),
                messages=[],
            )
            await zip_log.buffer_sample(sample)
        await zip_log.write_buffered_samples()
        await zip_log.flush()

        log = await zip_log.close(header_only=True)

        # header_only should have samples=None, not a LazyList
        assert log.samples is None
        assert not isinstance(log.samples, LazyList)


# =============================================================================
# Tests for log_files_from_ls sort key
# =============================================================================


def test_log_files_from_ls_sort_order():
    """Test sort order with mixed and None mtime values."""
    files = [
        FileInfo(name="2024-01-01T00:00:00.eval", type="file", size=100, mtime=300.0),
        FileInfo(name="2024-01-02T00:00:00.eval", type="file", size=100, mtime=100.0),
        FileInfo(name="2024-01-03T00:00:00.eval", type="file", size=100, mtime=None),
        FileInfo(name="2024-01-04T00:00:00.eval", type="file", size=100, mtime=200.0),
    ]

    # Descending: highest mtime first, None (treated as 0) last
    desc = log_files_from_ls(files, descending=True)
    desc_mtimes = [
        300.0,  # mtime=300
        200.0,  # mtime=200
        100.0,  # mtime=100
        None,  # mtime=None (sorts as 0)
    ]
    assert [f.mtime for f in desc] == desc_mtimes

    # Ascending: None (treated as 0) first, then lowest mtime
    asc = log_files_from_ls(files, descending=False)
    asc_mtimes = [
        None,  # mtime=None (sorts as 0)
        100.0,  # mtime=100
        200.0,  # mtime=200
        300.0,  # mtime=300
    ]
    assert [f.mtime for f in asc] == asc_mtimes


def test_eval_sample_timeline_round_trip():
    """EvalSample with timelines can round-trip through serialization.

    Timeline events are serialized as UUID strings. Deserialization must
    resolve those UUIDs back to Event objects using the sample's events.
    """
    now = datetime.now(timezone.utc)
    events = [
        SpanBeginEvent(id="span1", name="test_span", timestamp=now),
        InfoEvent(data="hello", timestamp=now),
        SpanEndEvent(id="span1", timestamp=now),
    ]

    timeline = timeline_build(events)

    sample = EvalSample(
        id=1,
        epoch=1,
        input="test input",
        target="test target",
        events=events,
        timelines=[timeline],
    )

    # Serialize — timeline event refs become UUID strings
    data = sample.model_dump()

    # Deserialize — should resolve UUID strings back to Event objects
    restored = EvalSample.model_validate(data, context=get_deserializing_context())

    assert restored.timelines is not None
    assert len(restored.timelines) == 1
    assert restored.timelines[0].name == timeline.name

    # Walk timeline content and verify events are resolved (not UUID strings)
    def find_timeline_events(content: list) -> list[TimelineEvent]:
        result = []
        for item in content:
            if isinstance(item, TimelineEvent):
                result.append(item)
            elif hasattr(item, "content"):
                result.extend(find_timeline_events(item.content))
        return result

    timeline_events = find_timeline_events(restored.timelines[0].root.content)
    assert len(timeline_events) > 0
    for te in timeline_events:
        # event should be an Event object, not a string
        assert not isinstance(te.event, str)
        assert te.event.uuid is not None


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_non_finite_scores_survive_log_round_trip(
    log_format: Literal["eval", "json"],
) -> None:
    """NaN score values round-trip through eval logs in every shape.

    NaN marks a sample as unscored (scalar root, dict leaf, or list element).
    It must serialize as a JSON constant rather than null: a null dict leaf
    reloads as None and is miscounted as 0.0 by metrics, and a null list
    element fails Value validation entirely (#4491).
    """

    @scorer(metrics=[mean()])
    def scalar_nan() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=float("nan"))

        return score

    @scorer(metrics=[mean()])
    def list_nan() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=[float("nan"), 1.0])

        return score

    @scorer(metrics={"a": [mean()], "b": [mean()]})
    def dict_nan() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value={"a": float("nan"), "b": 1.0})

        return score

    with tempfile.TemporaryDirectory() as log_dir:
        log = eval(
            Task(
                dataset=[Sample(id=1, input="Say hello.")],
                scorer=[scalar_nan(), list_nan(), dict_nan()],
            ),
            log_dir=log_dir,
            log_format=log_format,
            model="mockllm/model",
        )[0]
        assert log.status == "success"

        # no score value is serialized as null anywhere in the log file
        # (samples, summaries, reductions, header)
        null_value = re.compile(r'"value":\s*(null|\[\s*null|\{"a":\s*null)')
        location = local_path(log.location)
        if log_format == "eval":
            with ZipFile(location) as zf:
                for name in zf.namelist():
                    content = zf.read(name).decode(errors="replace")
                    assert not null_value.search(content), name
        else:
            with open(location, "r") as f:
                assert not null_value.search(f.read())

        reloaded = read_eval_log(log.location)
        assert reloaded.samples is not None
        scores = reloaded.samples[0].scores
        assert scores is not None
        assert isinstance(scores["scalar_nan"].value, float)
        assert math.isnan(scores["scalar_nan"].value)
        list_value = scores["list_nan"].value
        assert isinstance(list_value, list)
        assert math.isnan(cast(float, list_value[0]))
        assert list_value[1] == 1.0
        dict_value = scores["dict_nan"].value
        assert isinstance(dict_value, dict)
        assert math.isnan(cast(float, dict_value["a"]))
        assert dict_value["b"] == 1.0

        # NaN leaves count as unscored, not as 0.0
        assert reloaded.results is not None
        results = {score.name: score for score in reloaded.results.scores}
        assert results["scalar_nan"].unscored_samples == 1
        assert results["a"].unscored_samples == 1
        assert results["b"].scored_samples == 1
        assert results["b"].metrics["mean"].value == 1.0


def test_non_finite_serialization_configured_on_all_wire_roots() -> None:
    """Known serialization roots for score-bearing data emit NaN constants.

    Pydantic reads ser_json_inf_nan from the dump-root model only -- a
    nested Score's own config is ignored -- so each model that is itself
    serialized to logs, the realtime buffer, the store, or view server
    responses must carry the setting. This test documents the known roots
    and prevents the config from being dropped; it cannot discover new
    roots, so anything that dumps score-bearing models directly must be
    added here and covered by a round-trip test at its call site (see
    design/nan-serialization.md).
    """
    from inspect_ai.agent._human.state import IntermediateScoring
    from inspect_ai.event._score import ScoreEvent
    from inspect_ai.event._score_edit import ScoreEditEvent
    from inspect_ai.log._log import EvalSampleReductions, EvalSampleSummary
    from inspect_ai.log._recorders.buffer.filestore import Manifest
    from inspect_ai.log._recorders.buffer.types import SampleData, Samples
    from inspect_ai.scorer._metric import Score, ScoreEdit

    wire_roots: list[type[BaseModel]] = [
        Score,
        ScoreEdit,
        ScoreEvent,
        ScoreEditEvent,
        EvalSample,
        EvalSampleSummary,
        EvalSampleReductions,
        EvalLog,
        Samples,
        SampleData,
        Manifest,
        IntermediateScoring,
    ]
    for model in wire_roots:
        assert model.model_config.get("ser_json_inf_nan") == "constants", model.__name__


def test_negative_infinity_survives_streaming_reads() -> None:
    """-Infinity takes the NaN/Inf fallback in both ijson streaming readers.

    The yajl2 ijson backend rejects -Infinity with a different message than
    NaN/Infinity ("a digit is required after the minus sign"), which
    is_ijson_nan_inf_error must also recognize: the header-only read of
    .json logs and the exclude_fields sample read of .eval logs both stream
    with ijson and fall back to standard json parsing on that error.
    """

    @metric
    def neg_inf() -> Metric:
        def compute(scores: list[SampleScore]) -> float:
            return float("-inf")

        return compute

    @scorer(metrics=[neg_inf()])
    def neg_inf_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=float("-inf"))

        return score

    task = Task(dataset=[Sample(id=1, input="Say hello.")], scorer=neg_inf_scorer())

    with tempfile.TemporaryDirectory() as log_dir:
        # .json header-only read streams the header with ijson
        log = eval(task, log_dir=log_dir, log_format="json", model="mockllm/model")[0]
        header = read_eval_log(log.location, header_only=True)
        assert header.results is not None
        assert header.results.scores[0].metrics["neg_inf"].value == float("-inf")

        # .eval exclude_fields sample read streams the sample with ijson
        log = eval(task, log_dir=log_dir, log_format="eval", model="mockllm/model")[0]
        sample = read_eval_log_sample(log.location, 1, exclude_fields={"messages"})
        assert sample.scores is not None
        assert sample.scores["neg_inf_scorer"].value == float("-inf")


async def test_eval_recorder_log_sample_write_through(tmp_path) -> None:
    # write_through parks the full sample (events included) in the temp-file
    # zip immediately and serves reads from there — nothing stays in the
    # flush buffer or the streaming-path copies
    from inspect_ai.log._log import (
        EvalConfig,
        EvalDataset,
        EvalPlan,
        EvalSpec,
    )
    from inspect_ai.log._recorders.eval import EvalRecorder

    spec = EvalSpec(
        created=datetime.now(timezone.utc).isoformat(),
        task="write_through_test",
        model="mockllm/model",
        dataset=EvalDataset(name="test", samples=1),
        config=EvalConfig(),
    )
    recorder = EvalRecorder(str(tmp_path))
    location = await recorder.log_init(spec, clean=True)
    await recorder.log_start(spec, EvalPlan())

    sample = EvalSample(
        id=1,
        epoch=1,
        input="input",
        target="target",
        events=[InfoEvent(data="hello")],
    )
    await recorder.log_sample(spec, sample, write_through=True)

    zip_log = recorder.data[recorder._log_file_key(spec)]
    assert zip_log._samples == []
    assert zip_log._streaming_samples == {}

    # summary journalled immediately, exactly once
    summaries = await recorder.sample_summaries(spec)
    assert summaries is not None
    assert [(s.id, s.epoch) for s in summaries] == [(1, 1)]

    # reads serve the whole sample (events included) from the local temp zip,
    # before and after the flush
    buffered = await recorder.buffered_sample(spec, 1, 1)
    assert buffered is not None
    assert [e.data for e in buffered.events if isinstance(e, InfoEvent)] == ["hello"]

    # a flush lands the sample on disk; the local read keeps serving it
    await recorder.flush(spec)
    buffered = await recorder.buffered_sample(spec, 1, 1)
    assert buffered is not None
    assert [e.data for e in buffered.events if isinstance(e, InfoEvent)] == ["hello"]
    read_back = await EvalRecorder.read_log_sample(location, 1, 1)
    assert [e.data for e in read_back.events if isinstance(e, InfoEvent)] == ["hello"]

    # summary still reported exactly once after the flush
    summaries = await recorder.sample_summaries(spec)
    assert summaries is not None
    assert [(s.id, s.epoch) for s in summaries] == [(1, 1)]


@pytest.mark.anyio
async def test_file_recorder_read_log_sample_uuid_and_missing_args() -> None:
    from unittest.mock import patch

    from inspect_ai.log._log import EvalConfig, EvalDataset, EvalSpec
    from inspect_ai.log._recorders.file import FileRecorder

    fake_log = EvalLog(
        eval=EvalSpec(
            task="t",
            task_id="1",
            run_id="1",
            created="2026-01-01T00:00:00Z",
            model="m",
            dataset=EvalDataset(name="d", samples=1),
            config=EvalConfig(),
        ),
        samples=[
            EvalSample(
                id=1,
                epoch=1,
                uuid="real-uuid",
                input="test input",
                target="test target",
            )
        ],
    )

    with patch.object(FileRecorder, "_log_file_maybe_cached", return_value=fake_log):
        # Missing both id and uuid
        with pytest.raises(
            ValueError, match=r"You must specify an 'id' or 'uuid' to read"
        ):
            await FileRecorder.read_log_sample("dummy.eval")

        # Nonexistent uuid
        with pytest.raises(
            IndexError,
            match=r"Sample with uuid 'missing-uuid' not found in log dummy\.eval",
        ):
            await FileRecorder.read_log_sample("dummy.eval", uuid="missing-uuid")

        # Existing uuid
        sample = await FileRecorder.read_log_sample("dummy.eval", uuid="real-uuid")
        assert sample.id == 1
        assert sample.uuid == "real-uuid"


# ---------------------------------------------------------------------------
# EvalRecorder.log_seed: a retry attempt's log seeded from the prior log
# (design/retry-seeded-attempt-log.md)
# ---------------------------------------------------------------------------


def _seed_spec(eval_id: str) -> "EvalSpec":
    from inspect_ai.log._log import EvalConfig, EvalDataset, EvalSpec

    return EvalSpec(
        eval_id=eval_id,
        created=datetime.now(timezone.utc).isoformat(),
        task="seed_test",
        model="mockllm/model",
        dataset=EvalDataset(name="test", samples=3),
        config=EvalConfig(),
    )


def _seed_sample(id: str | int, text: str, *, error: str | None = None) -> EvalSample:
    from inspect_ai.log import EvalError

    return EvalSample(
        id=id,
        epoch=1,
        input=text,
        target="target",
        metadata={"text": text},
        events=[InfoEvent(data=text)],
        error=EvalError(message=error, traceback="", traceback_ansi="")
        if error
        else None,
    )


async def _write_seed_prior(
    log_dir: Path | str, samples: list[EvalSample], *, finish: bool = True
) -> str:
    """Write a prior attempt's log; `finish=False` leaves it a started (journal-only) log."""
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    spec = _seed_spec("prior-attempt")
    recorder = EvalRecorder(str(log_dir))
    location = await recorder.log_init(spec, clean=True)
    await recorder.log_start(spec, EvalPlan())
    for sample in samples:
        await recorder.log_sample(spec, sample)
    if finish:
        await recorder.log_finish(spec, "error", EvalStats(), None, None)
    else:
        await recorder.flush(spec)
    return location


async def test_eval_recorder_seed_copies_prunes_and_supersedes(tmp_path) -> None:
    from inspect_ai.log._file import (
        read_eval_log_async,
        read_eval_log_sample_async,
        read_eval_log_sample_summaries_async,
    )
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    # A restricted seed physically removes sample 3 before its first flush.
    big = os.urandom(200_000).hex()
    prior = await _write_seed_prior(
        tmp_path / "prior",
        [
            _seed_sample(1, "one"),
            _seed_sample(2, "two", error="RuntimeError('boom')"),
            _seed_sample(3, big),
        ],
    )
    prior_bytes = Path(local_path(prior)).read_bytes()

    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep={(1, 1), (2, 1), (9, 1)})

    zip_log = recorder.data[recorder._log_file_key(spec)]
    assert zip_log._zip is not None
    with ZipFile(io.BytesIO(prior_bytes)) as prior_zip:
        assert zip_log._zip.read("samples/1_epoch_1.json") == prior_zip.read(
            "samples/1_epoch_1.json"
        )
    names = set(zip_log._zip.NameToInfo)
    assert {"samples/1_epoch_1.json", "samples/2_epoch_1.json"} <= names
    assert "samples/3_epoch_1.json" not in names
    assert not names & {"header.json", "summaries.json", "reductions.json"}
    assert "_journal/start.json" not in names
    journal = [n for n in names if n.startswith("_journal/summaries/")]
    assert journal == ["_journal/summaries/1.json"]

    summaries = await recorder.sample_summaries(spec)
    assert summaries is not None
    assert {s.id for s in summaries} == {1, 2}

    # seeded records are served from the local zip; a pruned key is not
    seeded = await recorder.buffered_sample(spec, 1, 1)
    assert seeded is not None and seeded.input == "one"
    assert [e.data for e in seeded.events if isinstance(e, InfoEvent)] == ["one"]
    assert await recorder.buffered_sample(spec, 3, 1) is None

    # the first destination write carries the prior set and this attempt's
    # start record, not the prior attempt's finished header
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)
    summaries = await read_eval_log_sample_summaries_async(location)
    assert {s.id for s in summaries} == {1, 2}
    header = await read_eval_log_async(location, header_only=True)
    assert header.eval.eval_id == "retry-attempt"
    assert header.status == "started"
    assert Path(local_path(location)).stat().st_size < len(prior_bytes) // 2

    # a re-run supersedes the seeded record for every reader
    await recorder.log_sample(spec, _seed_sample(2, "two again"))
    await recorder.flush(spec)
    rerun = await recorder.buffered_sample(spec, 2, 1)
    assert rerun is not None and rerun.input == "two again" and rerun.error is None
    assert (await read_eval_log_sample_async(location, 2, 1)).input == "two again"

    # The final log round-trips after the re-run.
    await recorder.log_finish(spec, "success", EvalStats(), None, None)
    with ZipFile(local_path(location)) as zf:
        member_names = zf.namelist()
        assert "samples/3_epoch_1.json" not in member_names
    assert Path(local_path(location)).stat().st_size < len(prior_bytes)
    final = await read_eval_log_async(location)
    assert final.status == "success"
    assert final.samples is not None
    assert {(s.id, s.input) for s in final.samples} == {(1, "one"), (2, "two again")}
    summaries = await read_eval_log_sample_summaries_async(location)
    assert {s.id for s in summaries} == {1, 2}


@pytest.mark.parametrize("keep", [{(1, 1)}, {(1, 1), (2, 1)}])
async def test_restricted_seed_physically_excludes_private_payloads(
    tmp_path: Path, keep: set[tuple[str | int, int]]
) -> None:
    from zipfile import ZIP_STORED

    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(
        tmp_path / "prior", [_seed_sample(1, "one"), _seed_sample(2, "two")]
    )
    live_secret = "excluded-live-transcript-secret"
    dead_secret = "inherited-unreferenced-transcript-secret"
    with ZipFile(local_path(prior), "a", compression=ZIP_STORED) as archive:
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr(
                "samples/2_epoch_1.json", _seed_sample(2, live_secret).model_dump_json()
            )
        archive.writestr(
            "samples/3_epoch_1.json", _seed_sample(3, dead_secret).model_dump_json()
        )
        archive.filelist = [
            info
            for info in archive.filelist
            if info.filename != "samples/3_epoch_1.json"
        ]
        archive.NameToInfo.pop("samples/3_epoch_1.json")
    original = Path(local_path(prior)).read_bytes()
    assert live_secret.encode() in original and dead_secret.encode() in original

    spec = _seed_spec("restricted")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=keep)
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)

    def check_destination() -> None:
        raw = Path(local_path(location)).read_bytes()
        assert dead_secret.encode() not in raw
        if (2, 1) not in keep:
            assert live_secret.encode() not in raw
        with ZipFile(io.BytesIO(raw)) as archive:
            assert {
                name for name in archive.namelist() if name.startswith("samples/")
            } == {f"samples/{id}_epoch_{epoch}.json" for id, epoch in keep}

    check_destination()
    await recorder.log_finish(spec, "success", EvalStats(), None, None)
    check_destination()
    assert Path(local_path(prior)).read_bytes() == original


@pytest.mark.parametrize("cancel", [False, True])
async def test_restricted_seed_rewrite_failure_keeps_destination_unwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    import inspect_ai.log._recorders.eval as eval_module

    prior = await _write_seed_prior(
        tmp_path / "prior", [_seed_sample(1, "one"), _seed_sample(2, "excluded")]
    )
    recorder = eval_module.EvalRecorder(str(tmp_path / "retry"))
    spec = _seed_spec("rewrite-failure")
    location = await recorder.log_init(spec)
    zip_log = recorder.data[recorder._log_file_key(spec)]
    original_file = zip_log._temp_file
    temporary_files: list[BinaryIO] = []
    temporary_file = tempfile.TemporaryFile
    from inspect_ai._util.zipfile import compact_zip as compact

    def track_temporary_file() -> BinaryIO:
        result = temporary_file()
        temporary_files.append(result)
        return result

    def fail_rewrite(src: BinaryIO, live: frozenset[str]) -> BinaryIO:
        if cancel:
            anyio.from_thread.run_sync(scope.cancel)
            return compact(src, live)
        raise OSError("restricted rewrite failed")

    monkeypatch.setattr(tempfile, "TemporaryFile", track_temporary_file)
    monkeypatch.setattr(eval_module, "compact_zip", fail_rewrite)
    with anyio.CancelScope() as scope:
        if cancel:
            await recorder.log_seed(spec, prior, keep={(1, 1)})
        else:
            with pytest.raises(OSError, match="restricted rewrite failed"):
                await recorder.log_seed(spec, prior, keep={(1, 1)})
    assert scope.cancelled_caught == cancel
    assert temporary_files and all(f.closed for f in temporary_files)
    assert zip_log._temp_file is original_file and not original_file.closed
    assert not recorder.destination_written(spec)
    assert not Path(local_path(location)).exists()
    await recorder.log_discard(spec)


@pytest.mark.parametrize("keep", [{(7, 1), (999, 1)}, None, set()])
async def test_cross_format_seed_reads_only_selected_bodies_in_batches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keep: set[tuple[str | int, int]] | None,
) -> None:
    from inspect_ai._util.async_zip import AsyncZipReader
    from inspect_ai.log._recorders.json import JSONRecorder

    samples = [_seed_sample(i, f"sample {i}") for i in range(40)]
    prior = await _write_seed_prior(tmp_path / "prior", samples)
    recorder = JSONRecorder(str(tmp_path / "retry"))
    spec = _seed_spec("cross-format")
    await recorder.log_init(spec)
    read_ids: list[int] = []
    logged = 0
    max_ahead = 0
    original_read = AsyncZipReader.read_member_fully
    original_log = recorder.log_sample

    async def read_member(reader: AsyncZipReader, name: str) -> bytes:
        nonlocal max_ahead
        if name.startswith("samples/"):
            read_ids.append(int(name.split("/")[1].split("_epoch_")[0]))
            max_ahead = max(max_ahead, len(read_ids) - logged)
        return await original_read(reader, name)

    async def log_sample(
        eval: EvalSpec, sample: EvalSample, *, write_through: bool = False
    ) -> None:
        nonlocal logged
        await original_log(eval, sample, write_through=write_through)
        logged += 1

    monkeypatch.setattr(AsyncZipReader, "read_member_fully", read_member)
    monkeypatch.setattr(recorder, "log_sample", log_sample)
    await recorder.log_seed(spec, prior, keep)
    expected = (
        {id for id, epoch in keep if id in range(40)}
        if keep is not None
        else set(range(40))
    )
    assert set(read_ids) == expected
    assert len(read_ids) == logged == len(expected)
    assert 0 <= max_ahead <= 8
    assert {s.id for s in await recorder.sample_summaries(spec) or []} == expected
    await recorder.log_discard(spec)


async def test_eval_recorder_seed_from_started_prior_reads_journal(tmp_path) -> None:
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(
        tmp_path / "prior",
        [_seed_sample(1, "one"), _seed_sample(2, "two")],
        finish=False,
    )
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    await recorder.log_init(spec)

    await recorder.log_seed(spec, prior, keep=None)

    summaries = await recorder.sample_summaries(spec)
    assert summaries is not None and {s.id for s in summaries} == {1, 2}


async def test_eval_recorder_seed_prunes_by_member_name(tmp_path) -> None:
    # names are generated and compared, never parsed: a string id containing
    # `_epoch_` and an int-vs-str id are handled by the same rule the sample
    # readers use
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(
        tmp_path / "prior",
        [
            _seed_sample("a_epoch_1", "a"),
            _seed_sample("b", "b"),
            _seed_sample(7, "seven"),
        ],
    )
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    await recorder.log_init(spec)

    await recorder.log_seed(spec, prior, keep={("a_epoch_1", 1), ("7", 1)})

    summaries = await recorder.sample_summaries(spec)
    assert summaries is not None
    assert {s.id for s in summaries} == {"a_epoch_1", 7}
    zip_log = recorder.data[recorder._log_file_key(spec)]
    assert zip_log._zip is not None
    assert "samples/b_epoch_1.json" not in zip_log._zip.NameToInfo
    assert await recorder.buffered_sample(spec, "a_epoch_1", 1) is not None


async def test_eval_recorder_seed_relogs_json_prior(tmp_path) -> None:
    # a `.json` prior cannot be byte-copied into an `.eval` log: the base
    # recorder re-logs its kept samples instead, with the same local read-back
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder
    from inspect_ai.log._recorders.json import JSONRecorder

    prior_spec = _seed_spec("prior-attempt")
    json_recorder = JSONRecorder(str(tmp_path / "prior"))
    prior = await json_recorder.log_init(prior_spec)
    await json_recorder.log_start(prior_spec, EvalPlan())
    await json_recorder.log_sample(prior_spec, _seed_sample(1, "one"))
    await json_recorder.log_sample(prior_spec, _seed_sample(2, "two"))
    await json_recorder.log_finish(prior_spec, "error", EvalStats(), None, None)

    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep={(1, 1)})

    summaries = await recorder.sample_summaries(spec)
    assert summaries is not None and [s.id for s in summaries] == [1]
    seeded = await recorder.buffered_sample(spec, 1, 1)
    assert seeded is not None and seeded.input == "one"
    assert await recorder.buffered_sample(spec, 2, 1) is None


async def test_eval_recorder_seed_rejects_corrupt_prior(tmp_path) -> None:
    # append mode would treat a non-zip as an empty archive and seed nothing;
    # a corrupt prior must fail the seed instead
    from zipfile import BadZipFile

    from inspect_ai.log._recorders.eval import EvalRecorder

    corrupt = tmp_path / "corrupt.eval"
    corrupt.write_bytes(b"not a zip file at all")
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    await recorder.log_init(spec)

    with pytest.raises(BadZipFile):
        await recorder.log_seed(spec, str(corrupt), keep=None)

    # the log is untouched and usable
    zip_log = recorder.data[recorder._log_file_key(spec)]
    assert zip_log._zip is not None and zip_log._zip.namelist() == []


async def test_eval_recorder_compacts_superseded_members(tmp_path) -> None:
    # a re-run's superseding member alone (no prior-log seed) leaves dead bytes
    # that a successful finish reclaims once they dominate the file
    from inspect_ai.log._file import read_eval_log_async
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    spec = _seed_spec("compact")
    recorder = EvalRecorder(str(tmp_path))
    location = await recorder.log_init(spec)
    await recorder.log_start(spec, EvalPlan())
    await recorder.log_sample(spec, _seed_sample(1, os.urandom(200_000).hex()))
    await recorder.flush(spec)
    superseded_size = Path(location).stat().st_size
    await recorder.log_sample(spec, _seed_sample(1, "small"))
    await recorder.log_finish(spec, "success", EvalStats(), None, None)

    with ZipFile(local_path(location)) as zf:
        names = zf.namelist()
        assert names.count("samples/1_epoch_1.json") == 1
    assert Path(location).stat().st_size < superseded_size
    final = await read_eval_log_async(location)
    assert final.samples is not None and [s.input for s in final.samples] == ["small"]


async def test_eval_recorder_compacts_dead_bytes_inherited_from_prior(
    tmp_path,
) -> None:
    # attempt 2 seeds from attempt 1, prunes its large sample and errors: an
    # errored finish never compacts, so the pruned bytes ride along into
    # attempt 3's byte copy, unreferenced by the copied central directory.
    # attempt 3 prunes and supersedes no sample of its own, yet its successful
    # finish must measure the inherited dead bytes and reclaim them
    from inspect_ai.log._file import read_eval_log_async
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    first = await _write_seed_prior(
        tmp_path / "first",
        [
            _seed_sample(1, "one"),
            _seed_sample(2, "two", error="RuntimeError('boom')"),
            _seed_sample(3, os.urandom(200_000).hex()),
        ],
    )

    second_spec = _seed_spec("second-attempt")
    second_recorder = EvalRecorder(str(tmp_path / "second"))
    second = await second_recorder.log_init(second_spec)
    await second_recorder.log_seed(second_spec, first, keep=None)
    await second_recorder.log_start(second_spec, EvalPlan())
    from inspect_ai.log._recorders.recorder import SampleRecordKey

    await second_recorder.log_prune(second_spec, {SampleRecordKey("3", 1)})
    await second_recorder.log_finish(second_spec, "error", EvalStats(), None, None)
    second_size = Path(local_path(second)).stat().st_size
    assert second_size > 150_000

    third_spec = _seed_spec("third-attempt")
    third_recorder = EvalRecorder(str(tmp_path / "third"))
    third = await third_recorder.log_init(third_spec)
    await third_recorder.log_seed(third_spec, second, keep=None)
    await third_recorder.log_start(third_spec, EvalPlan())
    await third_recorder.log_finish(third_spec, "success", EvalStats(), None, None)

    assert Path(local_path(third)).stat().st_size < 50_000
    final = await read_eval_log_async(third)
    assert final.status == "success"
    assert final.samples is not None
    assert {(s.id, s.input) for s in final.samples} == {(1, "one"), (2, "two")}


async def test_json_recorder_relog_supersedes_same_key(tmp_path) -> None:
    # a re-log of the same (id, epoch) — a seeded errored record's re-run, or
    # a requeue — replaces the earlier record rather than listing it twice,
    # in the written log and in the live summaries alike
    from inspect_ai.log import EvalError
    from inspect_ai.log._file import read_eval_log_async
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.json import JSONRecorder

    spec = _seed_spec("json-supersede")
    recorder = JSONRecorder(str(tmp_path))
    location = await recorder.log_init(spec)
    await recorder.log_start(spec, EvalPlan())
    errored = _seed_sample(1, "first").model_copy(
        update={
            "error": EvalError(
                message="RuntimeError('boom')", traceback="", traceback_ansi=""
            )
        }
    )
    await recorder.log_sample(spec, errored)
    await recorder.log_sample(spec, _seed_sample(2, "other"))
    await recorder.log_sample(spec, _seed_sample(1, "second"))

    summaries = await recorder.sample_summaries(spec)
    assert summaries is not None
    assert [(s.id, s.error) for s in summaries] == [(2, None), (1, None)]
    buffered = await recorder.buffered_sample(spec, 1, 1)
    assert buffered is not None and buffered.input == "second"

    log = await recorder.log_finish(spec, "success", EvalStats(), None, None)
    assert log.samples is not None
    assert sorted((s.id, s.input) for s in log.samples) == [(1, "second"), (2, "other")]
    written = await read_eval_log_async(location)
    assert written.samples is not None
    assert sorted((s.id, s.input) for s in written.samples) == [
        (1, "second"),
        (2, "other"),
    ]


async def test_eval_recorder_seed_missing_prior_raises_and_keeps_log_usable(
    tmp_path,
) -> None:
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path))
    location = await recorder.log_init(spec)

    with pytest.raises(FileNotFoundError):
        await recorder.log_seed(spec, str(tmp_path / "never-written.eval"), keep=None)
    assert not Path(location).exists()

    # the log is empty but intact: the attempt can still start and finish
    await recorder.log_start(spec, EvalPlan())
    await recorder.log_sample(spec, _seed_sample(1, "one"))
    log = await recorder.log_finish(spec, "success", EvalStats(), None, None)
    assert log.samples is not None and [s.id for s in log.samples] == [1]


async def test_eval_recorder_seed_retries_transient_copy_failure(
    tmp_path, monkeypatch
) -> None:
    import inspect_ai._util.asyncfiles as asyncfiles_module
    import inspect_ai.log._recorders.eval as eval_module
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(tmp_path / "prior", [_seed_sample(1, "one")])
    original = asyncfiles_module._copy_local_file_into
    failures = {"n": 0}

    def flaky_copy(path: str, dest: BinaryIO, chunk_size: int) -> None:
        if failures["n"] < 2:
            failures["n"] += 1
            raise OSError("simulated storage failure")
        original(path, dest, chunk_size)

    monkeypatch.setattr(asyncfiles_module, "_copy_local_file_into", flaky_copy)
    monkeypatch.setattr(eval_module, "SEED_COPY_BACKOFF_SECONDS", 0.0)

    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=None)
    assert failures["n"] == 2
    assert await recorder.buffered_sample(spec, 1, 1) is not None

    # a persistent failure surfaces after the retries
    failures["n"] = -10
    spec2 = _seed_spec("retry-attempt-2")
    await recorder.log_init(spec2)
    with pytest.raises(OSError, match="simulated storage failure"):
        await recorder.log_seed(spec2, prior, keep=None)


async def test_copy_prior_log_does_not_retry_a_cancellation(monkeypatch) -> None:
    # tenacity's attempt manager catches BaseException, so the retry predicate
    # must not match a cancellation landing mid-copy (Ctrl-C during a long
    # download): it propagates at once rather than being swallowed for a step
    # as a "transient failure" (a spurious retrying warning and a temp-file
    # reset before the next sleep re-raised it)
    import inspect_ai.log._recorders.eval as eval_module
    from inspect_ai._util.asyncfiles import AsyncFilesystem

    attempts = 0
    started = anyio.Event()

    async def hanging_copy(
        self: AsyncFilesystem, location: str, dest: BinaryIO, chunk_size: int
    ) -> None:
        nonlocal attempts
        attempts += 1
        dest.write(b"partial")
        started.set()
        await anyio.sleep_forever()

    monkeypatch.setattr(AsyncFilesystem, "read_file_into", hanging_copy)

    with tempfile.TemporaryFile() as dest:
        with patch.object(eval_module.logger, "warning") as warning:
            async with anyio.create_task_group() as tg:
                tg.start_soon(eval_module._copy_prior_log, "remote://prior.eval", dest)
                await started.wait()
                tg.cancel_scope.cancel()

        assert attempts == 1
        warning.assert_not_called()
        # no retry reset the copy in flight
        dest.seek(0)
        assert dest.read() == b"partial"


async def test_copy_prior_log_reads_a_non_s3_remote_in_chunks(monkeypatch) -> None:
    # a non-S3 remote filesystem (gs://, az://; memory:// here) has no async
    # client and cannot be read in a worker thread (the fsspec rule), so the
    # copy reads it on the event loop one chunk at a time and yields between
    # chunks: a large download stalls the loop for one chunk at most
    import inspect_ai.log._recorders.eval as eval_module
    from inspect_ai._util.file import file

    chunk_size = 1024
    monkeypatch.setattr(eval_module, "_SEED_COPY_CHUNK_SIZE", chunk_size)
    payload = os.urandom(chunk_size * 3 + 100)
    location = "memory://seed/prior.eval"
    with file(location, "wb") as f:
        f.write(payload)

    yields = 0
    original_checkpoint = anyio.lowlevel.checkpoint

    async def counting_checkpoint() -> None:
        nonlocal yields
        yields += 1
        await original_checkpoint()

    monkeypatch.setattr(anyio.lowlevel, "checkpoint", counting_checkpoint)

    with tempfile.TemporaryFile() as dest:
        await eval_module._copy_prior_log(location, dest)
        dest.seek(0)
        assert dest.read() == payload
    # one yield per chunk read (three full chunks and the partial last one)
    assert yields == 4


async def test_read_log_downloads_a_non_s3_remote_in_chunks(monkeypatch) -> None:
    # read_log downloads a remote .eval log to a temp file before reading it;
    # a non-S3 remote (gs://, az://; memory:// here) has no async client and
    # cannot be read in a worker thread (the fsspec rule), so the download
    # must read on the event loop one chunk at a time, yielding between chunks
    # rather than stalling the loop for the whole file
    from inspect_ai._util.file import file
    from inspect_ai.log._file import read_eval_log_async

    local_log = os.path.join("tests", "log", "test_eval_log", "log_streaming.eval")
    location = "memory://read_log/log.eval"
    with open(local_log, "rb") as src, file(location, "wb") as dst:
        dst.write(src.read())
    with file(location, "rb") as f:
        memory_file_cls = type(f)  # fsspec MemoryFile (its module is untyped)

    yields = 0
    original_checkpoint = anyio.lowlevel.checkpoint

    async def counting_checkpoint() -> None:
        nonlocal yields
        yields += 1
        await original_checkpoint()

    monkeypatch.setattr(anyio.lowlevel, "checkpoint", counting_checkpoint)

    # the number of yields seen so far at each chunk read of the remote file
    yields_at_read: list[int] = []
    original_read = memory_file_cls.read

    def counting_read(self: io.BytesIO, size: int = -1) -> bytes:
        yields_at_read.append(yields)
        return original_read(self, size)

    monkeypatch.setattr(memory_file_cls, "read", counting_read)

    log = await read_eval_log_async(location)

    assert log.eval.task == (await read_eval_log_async(local_log)).eval.task
    # the file is read in chunks up to the empty read at EOF, and the loop
    # gets a checkpoint between one chunk read and the next
    assert len(yields_at_read) >= 2
    assert all(b > a for a, b in zip(yields_at_read, yields_at_read[1:]))


async def test_read_log_cancelled_mid_download_removes_the_temp_file(
    monkeypatch,
) -> None:
    # the chunked download yields between chunks, so a cancellation can land
    # mid-download; the temp file the log is downloaded into must not leak
    from inspect_ai._util.file import file
    from inspect_ai.log._file import read_eval_log_async

    local_log = os.path.join("tests", "log", "test_eval_log", "log_streaming.eval")
    location = "memory://read_log/cancelled.eval"
    with open(local_log, "rb") as src, file(location, "wb") as dst:
        dst.write(src.read())
    with file(location, "rb") as f:
        memory_file_cls = type(f)

    created: list[str] = []
    original_named_temporary_file = tempfile.NamedTemporaryFile

    def recording_named_temporary_file(*args, **kwargs):
        temp = original_named_temporary_file(*args, **kwargs)
        created.append(temp.name)
        return temp

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", recording_named_temporary_file)

    # cancel once the first chunk has been read (takes effect at the
    # checkpoint that follows writing it)
    original_read = memory_file_cls.read

    def cancelling_read(self: io.BytesIO, size: int = -1) -> bytes:
        chunk = original_read(self, size)
        if chunk:
            scope.cancel()
        return chunk

    monkeypatch.setattr(memory_file_cls, "read", cancelling_read)

    with anyio.CancelScope() as scope:
        await read_eval_log_async(location)

    assert scope.cancelled_caught
    assert len(created) == 1
    assert not os.path.exists(created[0])


async def test_eval_recorder_seed_preserves_config_updates_and_discard(
    tmp_path,
) -> None:
    from inspect_ai.log._config_update import ConfigUpdate, ConfigValueChange
    from inspect_ai.log._file import read_eval_log_async
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(tmp_path / "prior", [_seed_sample(1, "one")])
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(str(tmp_path / "retry"))
    location = await recorder.log_init(spec)
    # a process-scoped retune recorded between init and the seed must survive
    # the seed's rewrite of the temp zip
    update = ConfigUpdate(
        changes=[ConfigValueChange(config="eval", name="time_limit", value=10)],
        scope="process",
        provenance=ProvenanceData(author="test"),
    )
    await recorder.log_config_update(spec, update)

    await recorder.log_seed(spec, prior, keep=None)
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)
    header = await read_eval_log_async(location, header_only=True)
    assert header.config_updates is not None
    assert [c.name for u in header.config_updates for c in u.changes] == ["time_limit"]

    # the seeded log's destination is this attempt's own: discard removes it
    await recorder.log_discard(spec)
    assert not Path(location).exists()
    assert Path(local_path(prior)).exists()


# ---------------------------------------------------------------------------
# A seeded retry's first flush to S3 composes the prior log's member area
# server-side instead of uploading it (design/s3-incremental-log-flush.md)
# ---------------------------------------------------------------------------


class _S3CallSpy:
    """Proxy an aiobotocore S3 client, recording calls and injecting failures.

    A failure is an exception to raise, or a cancel scope to cancel from
    inside the call.
    """

    def __init__(
        self,
        client: Any,
        calls: list[tuple[str, dict[str, Any]]],
        failures: dict[str, Exception | anyio.CancelScope],
    ) -> None:
        self._client = client
        self._calls = calls
        self._failures = failures

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if not callable(attr) or name.startswith("_"):
            return attr

        async def call(**kwargs: Any) -> Any:
            self._calls.append((name, kwargs))
            failure = self._failures.pop(name, None)
            if isinstance(failure, anyio.CancelScope):
                failure.cancel()
                await anyio.lowlevel.checkpoint()
            elif failure is not None:
                raise failure
            return await attr(**kwargs)

        return call


def _spy_s3(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Exception | anyio.CancelScope]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    failures: dict[str, Exception | anyio.CancelScope] = {}
    original = AsyncFilesystem.s3_client_async

    async def s3_client_async(self: AsyncFilesystem) -> Any:
        return _S3CallSpy(await original(self), calls, failures)

    monkeypatch.setattr(AsyncFilesystem, "s3_client_async", s3_client_async)
    return calls, failures


def _uploaded_bytes(calls: list[tuple[str, dict[str, Any]]]) -> int:
    return sum(
        len(kwargs["Body"])
        for name, kwargs in calls
        if name in ("upload_part", "put_object")
    )


def _large_seed_samples(count: int, size: int, *, first: int = 1) -> list[EvalSample]:
    """Samples whose records hold ``size`` random (incompressible) bytes each."""
    return [
        _seed_sample(id, base64.b64encode(os.urandom(size)).decode())
        for id in range(first, first + count)
    ]


def _s3_log_dir(name: str) -> str:
    return f"s3://test-bucket/{name}-{uuid.uuid4().hex}"


async def _s3_object(location: str) -> bytes:
    async with AsyncFilesystem() as fs:
        return await fs.read_file(location)


def _temp_bytes(zip_log: Any) -> bytes:
    zip_log._temp_file.seek(0)
    return cast(bytes, zip_log._temp_file.read())


def _in_progress_uploads() -> list[Any]:
    import boto3

    uploads = boto3.client("s3").list_multipart_uploads(Bucket="test-bucket")
    return cast(list[Any], uploads.get("Uploads", []))


def _flip_byte(zip_log: Any, offset: int) -> None:
    """Rewrite one temp-file byte under the compose prefix, as a buggy writer would."""
    temp = zip_log._temp_file
    position = temp.tell()
    temp.seek(offset)
    byte = temp.read(1)
    temp.seek(offset)
    temp.write(bytes([byte[0] ^ 0xFF]))
    temp.seek(position)


# 4 x 2.5 MB of random sample data: a prior log whose member area is over
# the compose minimum
_LARGE_PRIOR = (4, 2_500_000)


@pytest.mark.parametrize("keep", [None, {(1, 1), (2, 1), (3, 1), (4, 1)}])
async def test_seeded_start_flush_composes_from_s3_prior(
    mock_s3: None,
    monkeypatch: pytest.MonkeyPatch,
    keep: set[tuple[str | int, int]] | None,
) -> None:
    from inspect_ai.log._file import (
        read_eval_log_async,
        read_eval_log_sample_summaries_async,
    )
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(
        _s3_log_dir("compose-prior"), _large_seed_samples(*_LARGE_PRIOR)
    )
    prior_size = len(await _s3_object(prior))
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("compose-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=keep)
    zip_log = recorder.data[recorder._log_file_key(spec)]
    prefix = zip_log._compose_prefix
    if current_async_backend() == "asyncio":
        assert prefix is not None and prefix.filename == prior
        assert prefix.length >= S3_COMPOSE_MIN_PREFIX
        assert zip_log._compose_prefix_digest is not None
    else:
        # trio keeps whole-file uploads: read_file_into reports no ETag
        assert prefix is None

    calls, _ = _spy_s3(monkeypatch)
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)

    # the object is the bytes a whole upload writes
    assert await _s3_object(location) == _temp_bytes(zip_log)
    copies = [kwargs for name, kwargs in calls if name == "upload_part_copy"]
    if current_async_backend() == "asyncio":
        assert prefix is not None
        bucket, key = prior.removeprefix("s3://").split("/", 1)
        copies.sort(key=lambda c: c["PartNumber"])
        assert [(c["CopySource"], c["CopySourceRange"]) for c in copies] == [
            ({"Bucket": bucket, "Key": key}, f"bytes={start}-{end - 1}")
            for start, end in _s3_copy_ranges(prefix.length)
        ]
        assert len(copies) > 1
        # only the new tail is uploaded, however large the prior
        assert _uploaded_bytes(calls) < 1024 * 1024 < prior_size
        assert zip_log._etag == (await AsyncFilesystem().info(location)).etag
    else:
        assert copies == []
    header = await read_eval_log_async(location, header_only=True)
    assert header.eval.eval_id == "retry-attempt" and header.status == "started"
    summaries = await read_eval_log_sample_summaries_async(location)
    assert {s.id for s in summaries} == {1, 2, 3, 4}

    # later flushes compose onto the log's own object
    calls.clear()
    await recorder.log_sample(spec, _seed_sample(2, "two again"))
    await recorder.flush(spec)
    copies = [kwargs for name, kwargs in calls if name == "upload_part_copy"]
    if current_async_backend() == "asyncio":
        bucket, key = location.removeprefix("s3://").split("/", 1)
        assert copies and all(
            c["CopySource"] == {"Bucket": bucket, "Key": key} for c in copies
        )
    else:
        assert copies == []
    assert await _s3_object(location) == _temp_bytes(zip_log)

    final = await recorder.log_finish(spec, "success", EvalStats(), None, None)
    if current_async_backend() == "asyncio":
        # under trio the finish reads its samples eagerly from the temp file
        final = await read_eval_log_async(location)
    assert final.status == "success" and final.samples is not None
    assert {s.id for s in final.samples} == {1, 2, 3, 4}
    assert _in_progress_uploads() == []


@pytest.mark.parametrize("case", ["small", "restricted", "local_prior"])
async def test_seeded_start_flush_uploads_whole_without_a_usable_prefix(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    from inspect_ai.log._file import read_eval_log_sample_summaries_async
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders.eval import EvalRecorder

    samples = (
        [_seed_sample(1, "one"), _seed_sample(2, "two")]
        if case == "small"
        else _large_seed_samples(*_LARGE_PRIOR)
    )
    prior_dir = (
        str(tmp_path / "prior") if case == "local_prior" else _s3_log_dir("whole-prior")
    )
    prior = await _write_seed_prior(prior_dir, samples)
    # a restricted seed rewrites the copy, so no S3 object holds its bytes
    keep: set[tuple[str | int, int]] | None = (
        {(1, 1), (2, 1)} if case == "restricted" else None
    )

    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("whole-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=keep)
    zip_log = recorder.data[recorder._log_file_key(spec)]
    if case == "small" and current_async_backend() == "asyncio":
        prefix = zip_log._compose_prefix
        assert prefix is not None and prefix.length < S3_COMPOSE_MIN_PREFIX
    else:
        assert zip_log._compose_prefix is None

    calls, _ = _spy_s3(monkeypatch)
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)

    assert not [name for name, _ in calls if name == "upload_part_copy"]
    assert await _s3_object(location) == _temp_bytes(zip_log)
    summaries = await read_eval_log_sample_summaries_async(location)
    assert {s.id for s in summaries} == (
        {id for id, _ in keep} if keep else {s.id for s in samples}
    )


@pytest.mark.parametrize("replacement", ["restricted", "local_prior"])
async def test_seed_replacement_drops_the_earlier_compose_prefix(
    mock_s3: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    replacement: str,
) -> None:
    # a second seed whose copy cannot compose must not keep the first seed's
    # prefix: it describes a temp file that no longer exists
    from inspect_ai.log._file import read_eval_log_sample_summaries_async
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders.eval import EvalRecorder

    first = await _write_seed_prior(
        _s3_log_dir("replaced-prior"), _large_seed_samples(*_LARGE_PRIOR)
    )
    second = (
        first
        if replacement == "restricted"
        else await _write_seed_prior(
            str(tmp_path / "prior"), _large_seed_samples(*_LARGE_PRIOR)
        )
    )
    keep: set[tuple[str | int, int]] | None = (
        {(1, 1)} if replacement == "restricted" else None
    )

    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("replaced-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, first, keep=None)
    zip_log = recorder.data[recorder._log_file_key(spec)]
    if current_async_backend() == "asyncio":
        assert zip_log._compose_prefix is not None
    await recorder.log_seed(spec, second, keep=keep)
    assert zip_log._compose_prefix is None
    assert zip_log._compose_prefix_digest is None

    calls, _ = _spy_s3(monkeypatch)
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)

    assert not [name for name, _ in calls if name == "upload_part_copy"]
    assert await _s3_object(location) == _temp_bytes(zip_log)
    summaries = await read_eval_log_sample_summaries_async(location)
    assert {s.id for s in summaries} == ({1} if keep else {1, 2, 3, 4})


@skip_if_trio
async def test_seeded_start_flush_uploads_whole_when_prior_changed(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(
        _s3_log_dir("changed-prior"), _large_seed_samples(*_LARGE_PRIOR)
    )
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("changed-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=None)
    zip_log = recorder.data[recorder._log_file_key(spec)]

    # another writer replaces the prior (e.g. a viewer header edit): the same
    # bytes as one PutObject carry a different ETag from the multipart upload
    async with AsyncFilesystem() as fs:
        prior_bytes = await fs.read_file(prior)
        bucket, key = prior.removeprefix("s3://").split("/", 1)
        client = await fs.s3_client_async()
        await client.put_object(Bucket=bucket, Key=key, Body=prior_bytes)

    calls, _ = _spy_s3(monkeypatch)
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)

    assert "compose source changed" in caplog.text
    assert not [name for name, _ in calls if name == "upload_part_copy"]
    assert await _s3_object(location) == _temp_bytes(zip_log)
    assert not zip_log._compose_disabled


@skip_if_trio
async def test_seeded_start_flush_compose_failure_aborts_and_uploads_whole(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from botocore.exceptions import ClientError

    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders.eval import EvalRecorder

    prior = await _write_seed_prior(
        _s3_log_dir("failing-prior"), _large_seed_samples(*_LARGE_PRIOR)
    )
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("failing-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=None)
    zip_log = recorder.data[recorder._log_file_key(spec)]

    calls, failures = _spy_s3(monkeypatch)
    # the compose's tail upload fails after its prefix part was copied
    failures["upload_part"] = ClientError(
        cast(Any, {"Error": {"Code": "NotImplemented", "Message": "no"}}),
        "UploadPart",
    )
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)

    names = [name for name, _ in calls]
    assert names.index("upload_part_copy") < names.index("abort_multipart_upload")
    assert "server-side compose failed" in caplog.text
    assert zip_log._compose_disabled
    assert _in_progress_uploads() == []
    assert await _s3_object(location) == _temp_bytes(zip_log)


def test_compose_prefix_verify_mode_is_on_in_the_test_suite() -> None:
    from inspect_ai.log._recorders.eval import _verify_compose_prefix

    assert os.environ["INSPECT_VERIFY_COMPOSE_PREFIX"] == "1"
    assert _verify_compose_prefix()


@skip_if_trio
async def test_compose_prefix_violation_fails_flushes_and_close(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect_ai.log._recorders.eval as eval_module
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import (
        ComposePrefixInvariantError,
        EvalRecorder,
    )

    digests: list[int] = []
    digest_prefix = eval_module._digest_prefix

    def spy_digest(file: BinaryIO, length: int) -> bytes:
        digests.append(length)
        return digest_prefix(file, length)

    prior = await _write_seed_prior(
        _s3_log_dir("violation-prior"), _large_seed_samples(*_LARGE_PRIOR)
    )
    # after the prior's own flushes, which record its prefixes
    monkeypatch.setattr(eval_module, "_digest_prefix", spy_digest)
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("violation-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=None)
    zip_log = recorder.data[recorder._log_file_key(spec)]
    prefix = zip_log._compose_prefix
    assert prefix is not None
    assert digests == [prefix.length]

    _flip_byte(zip_log, prefix.length // 2)
    await recorder.log_start(spec, EvalPlan())
    with pytest.raises(ComposePrefixInvariantError, match="changed since it was"):
        await recorder.flush(spec)
    assert digests == [prefix.length, prefix.length]
    async with AsyncFilesystem() as fs:
        assert not await fs.exists(location)
    assert _in_progress_uploads() == []

    # sticky: no later flush or the finish writes anything
    with pytest.raises(ComposePrefixInvariantError):
        await recorder.flush(spec)
    with pytest.raises(ComposePrefixInvariantError):
        await recorder.log_finish(spec, "error", EvalStats(), None, None)
    with pytest.raises(ComposePrefixInvariantError):
        await zip_log.close(header_only=True)
    async with AsyncFilesystem() as fs:
        assert not await fs.exists(location)


@skip_if_trio
async def test_compose_prefix_unverified_outside_verify_mode(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # production relies on the invariant: without verify mode a corrupted
    # prefix composes, and the object differs from the temp file
    import inspect_ai.log._recorders.eval as eval_module
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders.eval import EvalRecorder

    monkeypatch.delenv("INSPECT_VERIFY_COMPOSE_PREFIX")

    def no_digest(file: BinaryIO, length: int) -> bytes:
        raise AssertionError("verify mode is off")

    monkeypatch.setattr(eval_module, "_digest_prefix", no_digest)

    prior = await _write_seed_prior(
        _s3_log_dir("unverified-prior"), _large_seed_samples(*_LARGE_PRIOR)
    )
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("unverified-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=None)
    zip_log = recorder.data[recorder._log_file_key(spec)]
    prefix = zip_log._compose_prefix
    assert prefix is not None and zip_log._compose_prefix_digest is None

    _flip_byte(zip_log, prefix.length // 2)
    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)

    composed = await _s3_object(location)
    local = _temp_bytes(zip_log)
    assert len(composed) == len(local) and composed != local
    assert composed[prefix.length :] == local[prefix.length :]


async def _assert_composed_object(
    location: str, zip_log: Any, prefix: ComposeSource, digest: bytes
) -> None:
    """Compare a composed object with the recorded prefix digest and the temp file.

    Reads the object's prefix range back with an unconditional GET: its ETag
    must be the one the flush returned, and its digest the one recorded from
    the temp file when the prefix was recorded.
    """
    bucket, key = location.removeprefix("s3://").split("/", 1)
    async with AsyncFilesystem() as fs:
        client = await fs.s3_client_async()
        response = await client.get_object(
            Bucket=bucket, Key=key, Range=f"bytes=0-{prefix.length - 1}"
        )
        body = response["Body"]
        try:
            prefix_bytes = await body.read()
        finally:
            body.close()
    assert str(response["ETag"]).strip('"') == zip_log._etag
    assert hashlib.blake2b(prefix_bytes).digest() == digest
    assert await _s3_object(location) == _temp_bytes(zip_log)


@pytest.mark.slow
@skip_if_trio
@pytest.mark.parametrize("size_mib", [120, 200])
async def test_seeded_start_flush_composes_large_prior_byte_for_byte(
    mock_s3: None, size_mib: int
) -> None:
    """A seeded retry's flushes compose objects that match the temp file.

    The start flush composes from the prior log and each later flush from
    the log's own object. The retry benchmark's shapes (about 120 MiB and
    200 MiB logs).
    """
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    sample_size = 2 * 1024 * 1024
    prior = await _write_seed_prior(
        _s3_log_dir("large-prior"),
        _large_seed_samples(size_mib * 1024 * 1024 // sample_size, sample_size),
    )
    spec = _seed_spec("retry-attempt")
    recorder = EvalRecorder(_s3_log_dir("large-retry"))
    location = await recorder.log_init(spec)
    await recorder.log_seed(spec, prior, keep=None)
    zip_log = recorder.data[recorder._log_file_key(spec)]
    prefix = zip_log._compose_prefix
    digest = zip_log._compose_prefix_digest
    assert prefix is not None and prefix.filename == prior and digest is not None

    await recorder.log_start(spec, EvalPlan())
    await recorder.flush(spec)
    await _assert_composed_object(location, zip_log, prefix, digest)

    for id in (1, 2):
        prefix = zip_log._compose_prefix
        digest = zip_log._compose_prefix_digest
        assert prefix is not None and prefix.filename == location
        assert digest is not None
        await recorder.log_sample(spec, _seed_sample(id, f"rerun {id}"))
        await recorder.flush(spec)
        await _assert_composed_object(location, zip_log, prefix, digest)
    await recorder.log_finish(spec, "error", EvalStats(), None, None)


@pytest.mark.slow
@skip_if_trio
@pytest.mark.parametrize("size_mib", [120, 200])
async def test_s3_flushes_compose_large_log_byte_for_byte(
    mock_s3: None, size_mib: int
) -> None:
    """A fresh log flushed every few samples composes each flush onto its own object.

    The retry benchmark's shapes (about 120 MiB and 200 MiB logs).
    """
    from inspect_ai.log._log import EvalPlan, EvalStats
    from inspect_ai.log._recorders.eval import EvalRecorder

    sample_size = 2 * 1024 * 1024
    log_buffer = 10
    spec = _seed_spec("fresh-attempt")
    recorder = EvalRecorder(_s3_log_dir("large-fresh"))
    location = await recorder.log_init(spec)
    await recorder.log_start(spec, EvalPlan())
    zip_log = recorder.data[recorder._log_file_key(spec)]
    await recorder.flush(spec)

    composed = 0
    for batch in range(-(-size_mib * 1024 * 1024 // (sample_size * log_buffer))):
        prefix = zip_log._compose_prefix
        digest = zip_log._compose_prefix_digest
        for sample in _large_seed_samples(
            log_buffer, sample_size, first=1 + batch * log_buffer
        ):
            await recorder.log_sample(spec, sample)
        await recorder.flush(spec)
        if prefix is not None and prefix.length >= S3_COMPOSE_MIN_PREFIX:
            assert prefix.filename == location and digest is not None
            await _assert_composed_object(location, zip_log, prefix, digest)
            composed += 1
        else:
            assert await _s3_object(location) == _temp_bytes(zip_log)
    assert composed >= 4
    await recorder.log_finish(spec, "error", EvalStats(), None, None)


# ---------------------------------------------------------------------------
# Every S3 flush composes onto the log's own object, uploading only what was
# written since the previous flush (design/s3-incremental-log-flush.md, #481)
# ---------------------------------------------------------------------------

# 2 x 3 MB of random sample data: each batch grows the member area past the
# compose minimum
_LARGE_BATCH = (2, 3_000_000)


async def _start_s3_log(name: str) -> tuple[Any, EvalSpec, str, Any]:
    """An S3 log after ``log_start``: its recorder, spec, location and zip log."""
    from inspect_ai.log._log import EvalPlan
    from inspect_ai.log._recorders.eval import EvalRecorder

    spec = _seed_spec(name)
    recorder = EvalRecorder(_s3_log_dir(name))
    location = await recorder.log_init(spec)
    await recorder.log_start(spec, EvalPlan())
    return recorder, spec, location, recorder.data[recorder._log_file_key(spec)]


async def _log_large_batch(recorder: Any, spec: EvalSpec, batch: int) -> None:
    count, size = _LARGE_BATCH
    for sample in _large_seed_samples(count, size, first=1 + batch * count):
        await recorder.log_sample(spec, sample)


def _copies(calls: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return sorted(
        (kwargs for name, kwargs in calls if name == "upload_part_copy"),
        key=lambda c: cast(int, c["PartNumber"]),
    )


async def test_s3_flushes_compose_onto_the_log_own_object(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai.log._recorders.recorder import SampleRecordKey

    recorder, spec, location, zip_log = await _start_s3_log("own-object")
    bucket, key = location.removeprefix("s3://").split("/", 1)
    calls, _ = _spy_s3(monkeypatch)
    for batch in range(3):
        if batch == 2:
            # a directory-only prune leaves the member area in place
            await recorder.log_prune(spec, {SampleRecordKey("1", 1)})
        previous = zip_log._compose_prefix
        await _log_large_batch(recorder, spec, batch)
        calls.clear()
        await recorder.flush(spec)

        local = _temp_bytes(zip_log)
        assert await _s3_object(location) == local
        if current_async_backend() == "asyncio" and batch > 0:
            # copies the previous object's member area, uploads the rest
            assert previous is not None and previous.filename == location
            assert [
                (c["CopySource"], c["CopySourceRange"]) for c in _copies(calls)
            ] == [
                ({"Bucket": bucket, "Key": key}, f"bytes={start}-{end - 1}")
                for start, end in _s3_copy_ranges(previous.length)
            ]
            assert _uploaded_bytes(calls) == len(local) - previous.length
        elif current_async_backend() == "asyncio":
            assert _copies(calls) == []
            assert _uploaded_bytes(calls) == len(local)

        prefix = zip_log._compose_prefix
        if current_async_backend() == "asyncio":
            assert zip_log._zip is not None
            assert prefix == ComposeSource(
                location, cast(str, zip_log._etag), zip_log._zip.start_dir
            )
            assert prefix.length >= S3_COMPOSE_MIN_PREFIX
            assert zip_log._etag == (await AsyncFilesystem().info(location)).etag
        else:
            # trio keeps whole-file uploads
            assert prefix is None

    summaries = await read_eval_log_sample_summaries_async(location)
    assert {s.id for s in summaries} == {2, 3, 4, 5, 6}
    await recorder.log_finish(spec, "error", EvalStats(), None, None)
    assert _in_progress_uploads() == []


@skip_if_trio
@pytest.mark.parametrize("status", ["success", "error"])
async def test_s3_finish_composes_unless_the_log_is_compacted(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch, status: Literal["success", "error"]
) -> None:
    recorder, spec, location, zip_log = await _start_s3_log("finish")
    await _log_large_batch(recorder, spec, 0)
    await recorder.flush(spec)
    # a re-run of sample 1 leaves its first record as dead bytes, enough for
    # a successful finish to compact the log
    await recorder.log_sample(spec, _seed_sample(1, "one again"))

    calls, _ = _spy_s3(monkeypatch)
    final = await recorder.log_finish(spec, status, EvalStats(), None, None)
    assert (_copies(calls) == []) == (status == "success")

    log = await read_eval_log_async(location)
    assert log.status == status and log.samples is not None
    assert {s.id: s.input for s in log.samples}[1] == "one again"
    assert {s.id for s in log.samples} == {1, 2}
    assert final.etag is not None
    assert final.etag == (await AsyncFilesystem().info(location)).etag

    # the conditional header write accepts the ETag the finish returned
    log.eval.metadata = {"edited": True}
    await write_eval_log_async(
        log, location, if_match_etag=final.etag, header_only=True
    )
    edited = await read_eval_log_async(location, header_only=True)
    assert edited.eval.metadata == {"edited": True}


@skip_if_trio
@pytest.mark.parametrize("failure", ["changed", "unsupported"])
async def test_s3_flush_uploads_whole_when_compose_fails(
    mock_s3: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    import boto3
    from botocore.exceptions import ClientError

    recorder, spec, location, zip_log = await _start_s3_log("fallback")
    await _log_large_batch(recorder, spec, 0)
    await recorder.flush(spec)

    calls, failures = _spy_s3(monkeypatch)
    if failure == "changed":
        # another writer replaces the object: the same bytes as one
        # PutObject carry a different ETag from the multipart upload
        bucket, key = location.removeprefix("s3://").split("/", 1)
        boto3.client("s3").put_object(
            Bucket=bucket, Key=key, Body=await _s3_object(location)
        )
    else:
        # a store without UploadPartCopy
        failures["upload_part_copy"] = ClientError(
            cast(Any, {"Error": {"Code": "NotImplemented", "Message": "no"}}),
            "UploadPartCopy",
        )
    await _log_large_batch(recorder, spec, 1)
    await recorder.flush(spec)

    local = _temp_bytes(zip_log)
    assert await _s3_object(location) == local
    assert _uploaded_bytes(calls) == len(local)
    if failure == "changed":
        assert "compose source changed" in caplog.text
        assert _copies(calls) == []
    else:
        assert "server-side compose failed" in caplog.text
    assert zip_log._compose_disabled == (failure == "unsupported")
    assert _in_progress_uploads() == []

    # a changed source composes again from the new object; an unsupported
    # store keeps uploading whole logs without warning again
    calls.clear()
    caplog.clear()
    await _log_large_batch(recorder, spec, 2)
    await recorder.flush(spec)
    assert await _s3_object(location) == _temp_bytes(zip_log)
    assert bool(_copies(calls)) == (failure == "changed")
    assert "compose" not in caplog.text
    await recorder.log_finish(spec, "error", EvalStats(), None, None)


@skip_if_trio
async def test_s3_cancelled_compose_clears_the_prefix(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder, spec, location, zip_log = await _start_s3_log("cancelled")
    await _log_large_batch(recorder, spec, 0)
    await recorder.flush(spec)
    written = await _s3_object(location)

    calls, failures = _spy_s3(monkeypatch)
    await _log_large_batch(recorder, spec, 1)
    with anyio.CancelScope() as scope:
        # cancelled while uploading the tail, after the prefix copy
        failures["upload_part"] = scope
        await recorder.flush(spec)
    assert scope.cancelled_caught
    assert _copies(calls)
    assert "abort_multipart_upload" in [name for name, _ in calls]
    assert _in_progress_uploads() == []
    assert await _s3_object(location) == written
    assert zip_log._compose_prefix is None and zip_log._compose_prefix_digest is None

    # the next flush uploads the whole log
    calls.clear()
    await recorder.flush(spec)
    local = _temp_bytes(zip_log)
    assert await _s3_object(location) == local
    assert _copies(calls) == [] and _uploaded_bytes(calls) == len(local)
    await recorder.log_finish(spec, "error", EvalStats(), None, None)


@skip_if_trio
async def test_own_object_compose_prefix_violation_fails_flushes(
    mock_s3: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect_ai.log._recorders.eval as eval_module
    from inspect_ai.log._recorders.eval import ComposePrefixInvariantError

    digests: list[int] = []
    digest_prefix = eval_module._digest_prefix

    def spy_digest(file: BinaryIO, length: int) -> bytes:
        digests.append(length)
        return digest_prefix(file, length)

    monkeypatch.setattr(eval_module, "_digest_prefix", spy_digest)

    recorder, spec, location, zip_log = await _start_s3_log("own-violation")
    await _log_large_batch(recorder, spec, 0)
    await recorder.flush(spec)
    prefix = zip_log._compose_prefix
    assert prefix is not None and prefix.filename == location
    # the successful flush recorded the prefix's digest
    assert digests == [prefix.length]
    written = await _s3_object(location)

    _flip_byte(zip_log, prefix.length // 2)
    await _log_large_batch(recorder, spec, 1)
    with pytest.raises(ComposePrefixInvariantError, match="changed since it was"):
        await recorder.flush(spec)
    assert digests == [prefix.length, prefix.length]
    assert await _s3_object(location) == written
    assert _in_progress_uploads() == []

    # sticky: the next flush raises without writing
    with pytest.raises(ComposePrefixInvariantError):
        await recorder.flush(spec)
    assert await _s3_object(location) == written
    await recorder.log_discard(spec, keep_destination=True)


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_log_task_and_sample_description(
    tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    from inspect_ai.log import read_eval_log_sample_summaries

    task = Task(
        dataset=[
            Sample(id=1, input="x", description="Say x."),
            Sample(id=2, input="y"),
        ],
        description="Say the input.",
    )
    log = eval(
        task, model="mockllm/model", log_dir=str(tmp_path), log_format=log_format
    )[0]

    for read in [
        read_eval_log(log.location),
        read_eval_log(log.location, header_only=True),
    ]:
        assert read.eval.task_description == "Say the input."
    samples = sorted(read_eval_log(log.location).samples or [], key=lambda s: s.id)
    assert [s.description for s in samples] == ["Say x.", None]
    summaries = sorted(read_eval_log_sample_summaries(log.location), key=lambda s: s.id)
    assert [s.description for s in summaries] == ["Say x.", None]

    # rewriting the log preserves both fields
    rewritten = tmp_path / f"rewritten.{log_format}"
    write_eval_log(read_eval_log(log.location), str(rewritten))
    reread = read_eval_log(str(rewritten))
    assert reread.eval.task_description == "Say the input."
    assert reread.samples is not None
    assert sorted(s.description or "" for s in reread.samples) == ["", "Say x."]


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_description_logs_are_readable_by_legacy_sample_constructor(
    tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    class LegacySample:
        """The pre-description Sample constructor used by previous readers."""

        def __init__(
            self,
            input: str | list[ChatMessage],
            choices: list[str] | None = None,
            target: str | list[str] = "",
            id: int | str | None = None,
            metadata: dict[str, Any] | None = None,
            sandbox: SandboxEnvironmentType | None = None,
            files: dict[str, str] | None = None,
            setup: str | None = None,
            checkpoint: CheckpointSampleConfig | None = None,
        ) -> None:
            self.input = input
            self.choices = choices
            self.target = target
            self.id = id
            self.metadata = metadata
            self.sandbox = sandbox
            self.files = files
            self.setup = setup
            self.checkpoint = checkpoint

    from inspect_ai.log import read_eval_log_sample_summaries

    task = Task(
        dataset=[Sample(id=1, input="x", description="Say x.")],
        description="Say the input.",
    )
    log = eval(
        task, model="mockllm/model", log_dir=str(tmp_path), log_format=log_format
    )[0]
    full_log = read_eval_log(log.location)
    sample_record = read_eval_log_sample(log.location, id=1)

    assert full_log.eval.task_description == "Say the input."
    assert full_log.samples is not None
    assert full_log.samples[0].description == "Say x."
    assert sample_record.description == "Say x."
    assert read_eval_log_sample_summaries(log.location)[0].description == "Say x."

    for record in [full_log.samples[0], sample_record]:
        init_events = [
            event for event in record.events if isinstance(event, SampleInitEvent)
        ]
        assert len(init_events) == 1
        legacy_sample = LegacySample(
            **init_events[0].sample.model_dump(exclude_none=True)
        )
        assert legacy_sample.input == "x"
        assert "description" not in init_events[0].sample.model_dump(exclude_none=True)


@pytest.mark.parametrize("log_file", ["log_formats.json", "log_formats.eval"])
def test_log_without_description_reads(log_file: str) -> None:
    log = read_eval_log(os.path.join("tests", "log", "test_eval_log", log_file))
    assert log.eval.task_description is None
    assert log.samples
    assert all(sample.description is None for sample in log.samples)
    assert all(sample.summary().description is None for sample in log.samples)


@pytest.fixture
def s3_two_json_log_versions(
    mock_s3: None, request: pytest.FixtureRequest
) -> Iterator[tuple[str, list[str]]]:
    """A JSON log on a versioned bucket, written twice with different task names.

    Its key is the indirect parameter, if any. Yields its URL and the version
    ids, oldest first.
    """
    key = getattr(request, "param", "logs/run.json")
    import boto3

    bucket = f"versioned-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3")
    s3.create_bucket(
        Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "us-west-1"}
    )
    s3.put_bucket_versioning(
        Bucket=bucket, VersioningConfiguration={"Status": "Enabled"}
    )
    with open("tests/log/test_eval_log/log_formats.json", "rb") as f:
        log = json.load(f)
    versions = []
    for task in ("old", "new"):
        log["eval"]["task"] = task
        log["samples"][0]["id"] = task
        response = s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(log).encode())
        versions.append(response["VersionId"])
    yield f"s3://{bucket}/{key}", versions
    boto3.resource("s3").Bucket(bucket).object_versions.delete()
    s3.delete_bucket(Bucket=bucket)


# s3fs reads the named version when it is configured version aware, or when
# the URL's query parses to a `versionId`, which a '#' or '?' earlier in the
# key prevents
@pytest.mark.parametrize(
    "s3_two_json_log_versions,version_aware,task",
    [
        ("logs/run.json", False, "old"),
        ("logs/run#1.json", False, "new"),
        ("logs/run?1.json", False, "new"),
        ("logs/run#1.json", True, "old"),
        ("logs/run?1.json", True, "old"),
    ],
    indirect=["s3_two_json_log_versions"],
)
# fsspec opens the header read's path without a trailing slash
@pytest.mark.parametrize("suffix", ["", "/"])
def test_json_log_reads_the_s3_version_a_url_names(
    s3_two_json_log_versions: tuple[str, list[str]],
    version_aware: bool,
    task: str,
    suffix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if version_aware:
        # fsspec ships no type stubs; its config applies to new filesystems
        conf = sys.modules["fsspec.config"].conf
        monkeypatch.setitem(conf, "s3", {"version_aware": True})
    location, (old, _) = s3_two_json_log_versions
    url = f"{location}?versionId={old}{suffix}"
    header = read_eval_log(url, header_only=True, format="json")
    full = read_eval_log(url, format="json")
    assert (header.eval.task, header.etag) == (full.eval.task, full.etag)
    assert full.eval.task == task
    assert full.etag


@pytest.mark.parametrize("header_only", [True, False])
def test_json_log_read_of_an_s3_version_with_a_leading_slash_is_refused(
    s3_two_json_log_versions: tuple[str, list[str]], header_only: bool
) -> None:
    location, (old, _) = s3_two_json_log_versions
    bucket, key = location.removeprefix("s3://").split("/", 1)
    url = f"s3://{bucket}//{key}?versionId={old}"
    with pytest.raises(ValueError, match="cannot be used"):
        read_eval_log(url, header_only=header_only, format="json")


# s3a:// reads the named version, as on main
def test_s3a_json_header_read_of_a_version_reads_it(
    s3_two_json_log_versions: tuple[str, list[str]],
) -> None:
    location, (old, _) = s3_two_json_log_versions
    url = f"s3a://{location.removeprefix('s3://')}?versionId={old}"
    header = read_eval_log(url, header_only=True, format="json")
    assert header.eval.task == "old"


async def test_async_filesystem_refuses_an_s3_version_id(
    s3_two_json_log_versions: tuple[str, list[str]],
) -> None:
    location, (old, _) = s3_two_json_log_versions
    url = f"{location}?versionId={old}"
    before = _s3_object_versions(location)
    async with AsyncFilesystem() as fs:
        with pytest.raises(ValueError, match="cannot be used"):
            await fs.read_file(url)
        with pytest.raises(ValueError, match="cannot be used"):
            await fs.write_file(url, b"replacement")
    assert _s3_object_versions(location) == before


def _s3_object_versions(location: str) -> list[tuple[str, str]]:
    import boto3

    bucket = location.removeprefix("s3://").split("/", 1)[0]
    response = boto3.client("s3").list_object_versions(Bucket=bucket)
    return [(v["Key"], v["VersionId"]) for v in response.get("Versions", [])]


# the JSON recorder reads S3 with the asyncio-only aiobotocore client, on main too
@skip_if_trio
async def test_json_header_only_write_to_an_s3_version_is_refused(
    s3_two_json_log_versions: tuple[str, list[str]],
) -> None:
    location, (old, _) = s3_two_json_log_versions
    log = read_eval_log("tests/log/test_eval_log/log_formats.json")
    before = _s3_object_versions(location)
    with pytest.raises(ValueError, match="cannot be used"):
        await write_eval_log_async(
            log, f"{location}?versionId={old}", format="json", header_only=True
        )
    assert _s3_object_versions(location) == before


# a key with slashes at its start names the key without them, as on main
@skip_if_trio
async def test_json_header_only_write_with_a_leading_slash_keeps_the_samples(
    s3_two_json_log_versions: tuple[str, list[str]],
) -> None:
    location, _ = s3_two_json_log_versions
    bucket, key = location.removeprefix("s3://").split("/", 1)
    log = await read_eval_log_async(location, format="json")
    log.samples = None
    await write_eval_log_async(
        log, f"s3://{bucket}//{key}", format="json", header_only=True
    )
    current = await read_eval_log_async(location, format="json")
    assert [sample.id for sample in current.samples or []] == ["new"]
    assert all(k != f"/{key}" for k, _ in _s3_object_versions(location))


# the header is read at the literal key but would be written without its '/'
def test_json_header_only_write_at_a_literal_leading_slash_key_is_refused(
    mock_s3: None, tmp_path: Path
) -> None:
    import boto3

    log = eval(
        Task(dataset=[Sample(input="hi", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path),
        log_format="json",
        display="none",
    )[0]
    prefix = f"literal-only-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3")
    s3.put_object(
        Bucket="test-bucket",
        Key=f"/{prefix}/run.json",
        Body=Path(log.location).read_bytes(),
    )
    location = f"s3://test-bucket//{prefix}/run.json"
    header = read_eval_log(location, header_only=True)
    header.eval.metadata = {"edited": "header"}
    with pytest.raises(ValueError, match="starts with '/'"):
        write_eval_log(header, location, header_only=True)
    listed = s3.list_objects_v2(Bucket="test-bucket", Prefix=prefix)
    assert listed.get("Contents", []) == []
    # a new destination is created without the '/', as on main
    write_eval_log(header, f"s3://test-bucket//{prefix}/new/run.json", header_only=True)
    assert read_eval_log(f"s3://test-bucket/{prefix}/new/run.json").samples is None


# the header would be read at the literal key and merged into the other log
@pytest.mark.parametrize("char", ["?", "#"])
def test_json_header_only_write_with_both_leading_slash_keys_is_refused(
    mock_s3: None, tmp_path: Path, char: str
) -> None:
    import boto3

    def run(name: str) -> bytes:
        log = eval(
            Task(name=name, dataset=[Sample(input="hi", target="x")]),
            model="mockllm/model",
            log_dir=str(tmp_path / name),
            log_format="json",
            display="none",
        )[0]
        return Path(log.location).read_bytes()

    prefix = f"both-keys-{uuid.uuid4().hex[:8]}"
    keys = {f"/{prefix}/run{char}1.json": run("first")}
    keys[f"{prefix}/run{char}1.json"] = run("second")
    s3 = boto3.client("s3")
    for key, body in keys.items():
        s3.put_object(Bucket="test-bucket", Key=key, Body=body)
    location = f"s3://test-bucket//{prefix}/run{char}1.json"
    header = read_eval_log(location, header_only=True)
    header.eval.metadata = {"edited": "header"}
    with pytest.raises(ValueError, match="starts with '/'"):
        write_eval_log(header, location, header_only=True)
    for key, body in keys.items():
        assert s3.get_object(Bucket="test-bucket", Key=key)["Body"].read() == body


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_eval_with_a_leading_slash_s3_log_dir_writes_and_reads_back(
    mock_s3: None, log_format: Literal["eval", "json"]
) -> None:
    import boto3

    prefix = f"leading-slash-{uuid.uuid4().hex[:8]}"
    log = eval(
        Task(dataset=[Sample(input="hi", target="x")]),
        model="mockllm/model",
        log_dir=f"s3://test-bucket//{prefix}",
        log_format=log_format,
        display="none",
    )[0]
    assert log.status == "success"
    listed = boto3.client("s3").list_objects_v2(Bucket="test-bucket", Prefix=prefix)
    assert [o["Key"] for o in listed.get("Contents", [])] == [
        f"{prefix}/{log.location.rsplit('/', 1)[1]}"
    ]
    assert read_eval_log(log.location).samples == log.samples
    # a JSON header read at the '//' spelling reads the literal key, as on main
    # (see test_json_log_header_at_a_literal_leading_slash_key_reads)
    if log_format == "eval":
        header = read_eval_log(log.location, header_only=True)
        assert header.status == "success" and header.samples is None


def test_json_log_header_at_a_literal_leading_slash_key_reads(
    mock_s3: None, tmp_path: Path
) -> None:
    import boto3

    log = eval(
        Task(dataset=[Sample(input="hi", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path),
        log_format="json",
        display="none",
    )[0]
    key = f"/literal-slash-{uuid.uuid4().hex[:8]}/run.json"
    boto3.client("s3").put_object(
        Bucket="test-bucket", Key=key, Body=Path(log.location).read_bytes()
    )
    header = read_eval_log(f"s3://test-bucket/{key}", header_only=True)
    assert header.eval.task_id == log.eval.task_id


# '#' and '?' are part of the key: S3 helpers that cut them off read or wrote
# another object
@pytest.mark.parametrize("char", ["#", "?"], ids=["hash", "query"])
def test_eval_log_with_a_hash_or_query_in_the_s3_key_round_trips(
    mock_s3: None, tmp_path: Path, char: str
) -> None:
    import boto3

    log = eval(
        Task(dataset=[Sample(input="hi", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )[0]
    prefix = f"literal-{uuid.uuid4().hex[:8]}"
    location = f"s3://test-bucket/{prefix}/run{char}1.eval"
    result = write_eval_log(log, location)
    assert read_eval_log(location).samples == log.samples

    log.eval.metadata = {"edited": "header"}
    write_eval_log(log, location, header_only=True)
    log.eval.metadata = {"edited": "etag"}
    etag = filesystem(location).info(location).etag
    assert etag != result.etag
    write_eval_log(log, location, if_match_etag=etag, header_only=True)

    listed = boto3.client("s3").list_objects_v2(Bucket="test-bucket", Prefix=prefix)
    assert [o["Key"] for o in listed["Contents"]] == [f"{prefix}/run{char}1.eval"]
    current = read_eval_log(location)
    assert current.eval.metadata == {"edited": "etag"}
    assert current.samples == log.samples


# fsspec 2024.2.0 expands '?' in the key it opens, so `run?1.json` read the
# header of `run-1.json`, which sorts first
def test_json_header_edit_at_a_question_mark_s3_key_keeps_its_own_header(
    mock_s3: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import boto3

    # `fsspec.open` on later releases expands as 2024.2.0 does by default
    monkeypatch.setattr("fsspec.core.DEFAULT_EXPAND", True, raising=False)
    prefix = f"expand-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3")
    for name in ("neighbor", "own"):
        log = eval(
            Task(name=name, dataset=[Sample(input=name, target="x")]),
            model="mockllm/model",
            log_dir=str(tmp_path / name),
            log_format="json",
            display="none",
        )[0]
        key = f"{prefix}/run{'-' if name == 'neighbor' else '?'}1.json"
        s3.put_object(
            Bucket="test-bucket", Key=key, Body=Path(log.location).read_bytes()
        )
    location = f"s3://test-bucket/{prefix}/run?1.json"
    header = read_eval_log(location, header_only=True)
    assert header.eval.task == "own"

    header.eval.metadata = {"edited": "header"}
    write_eval_log(header, location, if_match_etag=header.etag, header_only=True)

    current = read_eval_log(location)
    assert (current.eval.task, current.eval.metadata) == ("own", {"edited": "header"})
    assert current.samples is not None and current.samples[0].input == "own"
    s3.delete_objects(
        Bucket="test-bucket",
        Delete={"Objects": [{"Key": f"{prefix}/run{c}1.json"} for c in "-?"]},
    )


@pytest.mark.parametrize("archive", ["zip", "tar", "dir"])
def test_json_header_read_through_a_chained_url(tmp_path: Path, archive: str) -> None:
    import tarfile

    log = eval(
        Task(name="chained", dataset=[Sample(input="x", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        log_format="json",
        display="none",
    )[0]
    archive_path = tmp_path / f"logs.{archive}"
    if archive == "zip":
        with ZipFile(archive_path, "w") as zf:
            zf.write(log.location, "run.json")
    elif archive == "tar":
        with tarfile.open(archive_path, "w") as tf:
            tf.add(log.location, "run.json")
    if archive == "dir":
        root = f"memory://chained-{uuid.uuid4().hex[:8]}"
        filesystem(root).fs.pipe(f"{root}/run.json", Path(log.location).read_bytes())
        location = f"dir://run.json::{root}"
    else:
        location = f"{archive}://run.json::{archive_path.as_uri()}"

    header = read_eval_log(location, header_only=True, format="json")
    assert header.eval == read_eval_log(location, format="json").eval
    assert header.eval.task == "chained"


# s3a:// log I/O routes as on main: a header write with a stale ETag is refused
@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_s3a_header_write_with_a_stale_etag_is_refused(
    mock_s3: None, tmp_path: Path, log_format: Literal["eval", "json"]
) -> None:
    import boto3

    [log] = eval(
        Task(dataset=[Sample(input="x", target="x")]),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        log_format=log_format,
        display="none",
    )
    log.eval.metadata = {"edited": "newer"}
    newer_file = str(tmp_path / f"newer.{log_format}")
    write_eval_log(log, newer_file)
    key = f"s3a-{uuid.uuid4().hex[:8]}/run.{log_format}"
    s3 = boto3.client("s3")
    s3.put_object(Bucket="test-bucket", Key=key, Body=Path(log.location).read_bytes())
    url = f"s3a://test-bucket/{key}"
    stale = read_eval_log(url)
    newer = Path(newer_file).read_bytes()
    s3.put_object(Bucket="test-bucket", Key=key, Body=newer)

    stale.eval.metadata = {"edited": "stale"}
    with pytest.raises(WriteConflictError):
        write_eval_log(stale, url, if_match_etag=stale.etag, header_only=True)
    assert s3.get_object(Bucket="test-bucket", Key=key)["Body"].read() == newer


# s3a:// reads a key with a leading slash at the key main reads
def test_s3a_read_at_a_leading_slash_reads_the_key_main_reads(
    mock_s3: None, tmp_path: Path
) -> None:
    import boto3

    logs = eval(
        [
            Task(dataset=[Sample(input=name, target="x")], name=name)
            for name in ("normalized", "literal")
        ],
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )
    prefix = f"s3a-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3")
    for log, key in zip(logs, [f"{prefix}/run.eval", f"/{prefix}/run.eval"]):
        s3.put_object(
            Bucket="test-bucket", Key=key, Body=Path(log.location).read_bytes()
        )
    log = read_eval_log(f"s3a://test-bucket//{prefix}/run.eval")
    assert log.eval.task == "normalized"


# s3fs's ARN pattern drops a final line break and splits at an inner one, so
# the write would land on `logs/run.json` or elsewhere in the bucket
@pytest.mark.parametrize("name", ["run.json\n", "run.json\r", "ru\nn.json"])
@pytest.mark.parametrize("fmt", ["json", "eval"])
def test_write_eval_log_refuses_an_s3_arn_key_with_a_line_break(
    s3_access_point: tuple[str, str], name: str, fmt: Literal["json", "eval"]
) -> None:
    import boto3
    import shortuuid

    from inspect_ai.log import EvalConfig, EvalDataset

    access_point, bucket = s3_access_point
    root = f"arn-{shortuuid.uuid()}"
    s3 = boto3.client("s3")
    s3.put_object(Bucket=bucket, Key=f"{root}/run.json", Body=b"neighbor")
    log = EvalLog(
        eval=EvalSpec(
            created="2025-01-01T00:00:00Z",
            task="task",
            dataset=EvalDataset(),
            model="model",
            config=EvalConfig(),
        )
    )

    with pytest.raises(ValueError, match="line break"):
        write_eval_log(log, f"s3://{access_point}/{root}/{name}", format=fmt)

    listed = s3.list_objects_v2(Bucket=bucket, Prefix=f"{root}/")
    assert [obj["Key"] for obj in listed["Contents"]] == [f"{root}/run.json"]
    body = s3.get_object(Bucket=bucket, Key=f"{root}/run.json")["Body"].read()
    assert body == b"neighbor"
