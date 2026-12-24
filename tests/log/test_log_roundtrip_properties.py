"""Property tests: a sample reads back from the log as it was written.

For any sample holding raw values (see `test_helpers.log_strategies`):

- condensing and then resolving its attachments gives back the same sample,
  resolving with "full" at once or with "core" and then "full";
- writing it to a `.eval` log, or raw or condensed to a `.json` log, and
  reading it back resolved gives back the same sample, from `read_eval_log`,
  `read_eval_log_sample` and `read_eval_log_samples`;
- a log read at any resolve level and written again reads back the same;
- the live sample buffer gives back the events it was given;
- with lone surrogates in its text, which a log stores as escaped text,
  writing it still succeeds and the log reads back.

A sample nested too deeply for the log writer is the one exception:
condensing it raises `SampleSerializationError`, and only for such a sample.

The `xfail` tests at the end reproduce bugs these properties found. The
strategies leave those inputs out, so the properties keep searching for
others; when a fix lands, its test passes (failing the strict `xfail`) and
the exclusion in `test_helpers/log_strategies.py` can go.

The default profile runs few examples so the suite stays fast; run with
`HYPOTHESIS_PROFILE=long` to search harder.
"""

import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import pytest
from hypothesis import HealthCheck, example, given, settings
from pydantic import ValidationError
from test_helpers.log_strategies import MAX_JSON_DEPTH, eval_samples

from inspect_ai._util.hash import content_key
from inspect_ai.event import Event, InfoEvent, ModelEvent, SubtaskEvent
from inspect_ai.log import EvalSample
from inspect_ai.log._condense import (
    ATTACHMENT_PROTOCOL,
    SampleSerializationError,
    condense_sample,
    is_log_serializable,
    mark_attachments_resolved,
    resolve_events_attachments,
    resolve_sample_attachments,
)
from inspect_ai.log._file import (
    read_eval_log,
    read_eval_log_sample,
    read_eval_log_samples,
    write_eval_log,
)
from inspect_ai.log._log import (
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalSampleSummary,
    EvalSpec,
)
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.log._recover._reconstruct import reconstruct_events
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageUser,
    Content,
    ContentData,
    ContentDocument,
    ContentText,
    GenerateConfig,
    ModelCall,
    ModelOutput,
)

_settings = settings(
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large]
)

_JSON_READ_DEPTH = 180
"""Deepest JSON value the `.json` property draws.

Known bug: a `.json` log holding content nested deeper fails to read
(`test_json_log_with_deep_content_reads`).
"""


def _comparable(value: Any) -> Any:
    """A sample dump with each number tagged by its type.

    Python equality takes NaN as unequal to itself and `True` as equal to
    `1` and `1.0`, while the log tells them apart; tagging compares what the
    log keeps.
    """
    if isinstance(value, dict):
        return {key: _comparable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_comparable(item) for item in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return ("float", repr(value))
    if isinstance(value, int):
        return ("int", value)
    return value


def _first_difference(actual: Any, expected: Any, path: str = "") -> str | None:
    """The path of the first place two dumps differ, with both values there."""
    if isinstance(actual, dict) and isinstance(expected, dict):
        for key in [*expected, *(k for k in actual if k not in expected)]:
            if key not in actual or key not in expected:
                return f"{path}.{key}: present in only one"
            found = _first_difference(actual[key], expected[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(actual, list) and isinstance(expected, list):
        if len(actual) != len(expected):
            return f"{path}: length {len(actual)} != {len(expected)}"
        for i, (a, e) in enumerate(zip(actual, expected)):
            found = _first_difference(a, e, f"{path}[{i}]")
            if found:
                return found
        return None
    if actual != expected:
        return f"{path}: read back {actual!r:.200}, written {expected!r:.200}"
    return None


def _snapshot(sample: EvalSample) -> Any:
    """The comparable dump of a sample, taken before any call can change it."""
    return _comparable(sample.model_dump())


def _assert_same(actual: EvalSample, expected: Any) -> None:
    """Assert a sample matches a `_snapshot` of the one written."""
    difference = _first_difference(_snapshot(actual), expected)
    assert difference is None, difference


def _sample(**fields: Any) -> EvalSample:
    """A sample holding raw values, marked resolved with "full"."""
    return mark_attachments_resolved(
        EvalSample(id=1, epoch=1, input="input", target="target", **fields), "full"
    )


def _model_event(
    input: list[ChatMessage] | None = None, output: ModelOutput | None = None
) -> ModelEvent:
    return ModelEvent(
        model="model",
        input=input or [],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=output or ModelOutput(),
    )


def _finite_versions() -> EvalSample:
    """Two versions of a message under one id that differ in a finite value.

    Each must read back as written. The strategies leave out versions that
    differ only in NaN, the infinities or None (a known bug); this example
    runs unfiltered.
    """
    message = ChatMessageUser(content=[ContentData(data={"k": 1})])
    version = message.model_copy(update={"content": [ContentData(data={"k": 2})]})
    return _sample(
        events=[_model_event(input=[message]), _model_event(input=[version])]
    )


def _nested(depth: int) -> Any:
    value: Any = None
    for i in range(depth):
        value = [value] if i % 2 else {"k": value}
    return value


def _deepest_info() -> EvalSample:
    """An `InfoEvent` with data as deep as the strategies draw.

    The strategies may not draw it in a run; this example always runs, so
    lowering `MAX_JSON_VALUE_DEPTH` below it fails the properties.
    """
    return _sample(events=[InfoEvent(data=_nested(MAX_JSON_DEPTH))])


def _condense(sample: EvalSample) -> EvalSample | None:
    """Condense the sample, or None when it is too deep for the log writer.

    Writability is checked before condensing, which may change the sample.
    """
    writable = is_log_serializable(sample)
    try:
        return condense_sample(sample, log_images=True)
    except SampleSerializationError:
        assert not writable, "refused a sample the writer can write"
        return None


def _eval_log(sample: EvalSample) -> EvalLog:
    return EvalLog(
        eval=EvalSpec(
            created=datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
            task="roundtrip",
            model="mockllm/model",
            dataset=EvalDataset(name="roundtrip", samples=1, sample_ids=[sample.id]),
            config=EvalConfig(epochs=sample.epoch),
        ),
        status="success",
        samples=[sample],
    )


def _log_file(tmp_path_factory: pytest.TempPathFactory, log_format: str) -> str:
    return os.fspath(Path(tmp_path_factory.mktemp("roundtrip")) / f"log.{log_format}")


def _write_then_read(sample: EvalSample, expected: Any, log_file: str) -> None:
    write_eval_log(_eval_log(sample), log_file)

    log = read_eval_log(log_file, resolve_attachments="full")
    assert log.samples is not None and len(log.samples) == 1
    _assert_same(log.samples[0], expected)

    _assert_same(
        read_eval_log_sample(
            log_file, id=sample.id, epoch=sample.epoch, resolve_attachments="full"
        ),
        expected,
    )

    [streamed] = read_eval_log_samples(
        log_file, all_samples_required=False, resolve_attachments="full"
    )
    _assert_same(streamed, expected)


@_settings
@example(sample=_finite_versions())
@example(sample=_deepest_info())
@given(sample=eval_samples())
def test_condense_then_resolve_full_returns_the_sample(sample: EvalSample) -> None:
    expected = _snapshot(sample)
    condensed = _condense(sample)
    if condensed is None:
        return
    _assert_same(resolve_sample_attachments(condensed, "full"), expected)


@_settings
@example(sample=_finite_versions())
@example(sample=_deepest_info())
@given(sample=eval_samples())
def test_condense_then_resolve_core_then_full_returns_the_sample(
    sample: EvalSample,
) -> None:
    expected = _snapshot(sample)
    condensed = _condense(sample)
    if condensed is None:
        return
    core = resolve_sample_attachments(condensed, "core")
    _assert_same(resolve_sample_attachments(core, "full"), expected)


@_settings
@example(sample=_finite_versions())
@given(sample=eval_samples())
def test_eval_log_write_then_read_returns_the_sample(
    tmp_path_factory: pytest.TempPathFactory, sample: EvalSample
) -> None:
    expected = _snapshot(sample)
    if _condense(sample) is None:
        return
    _write_then_read(sample, expected, _log_file(tmp_path_factory, "eval"))


@_settings
@example(sample=_finite_versions())
@given(sample=eval_samples(max_depth=_JSON_READ_DEPTH))
def test_json_log_write_then_read_returns_the_sample(
    tmp_path_factory: pytest.TempPathFactory, sample: EvalSample
) -> None:
    """Evals write condensed samples, so the `.json` log also gets the pools."""
    expected = _snapshot(sample)
    condensed = _condense(sample)
    if condensed is None:
        return
    _write_then_read(sample, expected, _log_file(tmp_path_factory, "json"))
    _write_then_read(condensed, expected, _log_file(tmp_path_factory, "json"))


@pytest.mark.parametrize("resolve", [False, "core", "full"])
@_settings
@example(sample=_finite_versions())
@given(sample=eval_samples(max_depth=_JSON_READ_DEPTH))
def test_rewriting_a_read_log_returns_the_sample(
    tmp_path_factory: pytest.TempPathFactory,
    resolve: Literal[False, "core", "full"],
    sample: EvalSample,
) -> None:
    """A log read at any resolve level and written again reads back the same."""
    expected = _snapshot(sample)
    if _condense(sample) is None:
        return
    log_file = _log_file(tmp_path_factory, "eval")
    write_eval_log(_eval_log(sample), log_file)
    rewritten = _log_file(tmp_path_factory, "json")
    write_eval_log(read_eval_log(log_file, resolve_attachments=resolve), rewritten)
    log = read_eval_log(rewritten, resolve_attachments="full")
    assert log.samples is not None and len(log.samples) == 1
    _assert_same(log.samples[0], expected)


@pytest.mark.parametrize("log_format", ["eval", "json"])
@_settings
@given(sample=eval_samples(max_depth=_JSON_READ_DEPTH, surrogates=True))
def test_log_with_lone_surrogates_writes_and_reads(
    tmp_path_factory: pytest.TempPathFactory,
    log_format: Literal["eval", "json"],
    sample: EvalSample,
) -> None:
    if _condense(sample) is None:
        return
    log_file = _log_file(tmp_path_factory, log_format)
    write_eval_log(_eval_log(sample), log_file)
    log = read_eval_log(log_file, resolve_attachments="full")
    assert log.samples is not None and len(log.samples) == 1


def _without_calls(events: list[Event]) -> list[Event]:
    return [
        event.model_copy(update={"call": None})
        if isinstance(event, ModelEvent)
        else event
        for event in events
    ]


# Known bug: the buffer writes a non-finite float in a field typed `Any` as
# null (test_sample_buffer_keeps_non_finite_floats).
@_settings
@given(sample=eval_samples(non_finite=False))
def test_sample_buffer_returns_the_events(
    tmp_path_factory: pytest.TempPathFactory, sample: EvalSample
) -> None:
    """The live sample buffer gives back the events it was given.

    The buffer is given model calls condensed by the transcript, so the
    events here have none; the sample properties above cover model calls.
    """
    events = _without_calls(sample.events)
    expected = _snapshot(_sample(events=events))
    if _condense(sample) is None:
        return
    buffer_dir = tmp_path_factory.mktemp("buffer")
    buffer = SampleBufferDatabase(str(buffer_dir / "log.eval"), db_dir=buffer_dir)
    buffer.start_sample(
        EvalSampleSummary(
            id=sample.id, epoch=sample.epoch, input=sample.input, target=sample.target
        )
    )
    for event in events:
        buffer.log_events([SampleEvent(id=sample.id, epoch=sample.epoch, event=event)])

    data = buffer.get_sample_data(sample.id, sample.epoch)
    assert data is not None
    attachments = {
        attachment.hash: attachment.content for attachment in data.attachments
    }
    read_back = resolve_events_attachments(
        reconstruct_events(data), attachments, "full"
    )
    _assert_same(_sample(events=read_back), expected)


def test_comparable_tells_apart_what_the_log_keeps() -> None:
    assert _comparable(math.nan) == _comparable(math.nan)
    assert _comparable(True) != _comparable(1)
    assert _comparable(1) != _comparable(1.0)
    assert _comparable(0.0) != _comparable(-0.0)


# Bugs the properties found, each as a minimal reproduction. Each `xfail`
# matches only the error its bug raises, so a fix gives a strict XPASS and
# any other failure fails the test.


def _known_bug(reason: str, error: type[Exception], match: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(
        strict=True, raises=pytest.RaisesExc(error, match=match), reason=reason
    )


@_known_bug(
    "condensing replaces JSON nested past MAX_JSON_VALUE_DEPTH even when the "
    "log writer could write it",
    AssertionError,
    r"^\.events\[0\]\.data[.k\[0\]]*: read back '<max nesting depth exceeded>'",
)
def test_writable_deep_content_survives_condensing() -> None:
    sample = _sample(events=[InfoEvent(data=_nested(241))])
    assert is_log_serializable(sample)
    expected = _snapshot(sample)
    _assert_same(resolve_sample_attachments(condense_sample(sample), "full"), expected)


@_known_bug(
    "an InfoEvent with data=None is written without its data",
    ValidationError,
    r"\bevents\.0\.info\.data\n\s*Field required",
)
@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_info_event_with_none_data_reads_back(tmp_path: Path, log_format: str) -> None:
    sample = _sample(events=[InfoEvent(data=None)])
    _write_then_read(
        sample, _snapshot(sample), os.fspath(tmp_path / f"log.{log_format}")
    )


@_known_bug(
    "the .json reader's nesting limit is below the writer's",
    ValueError,
    "^recursion limit exceeded",
)
def test_json_log_with_deep_content_reads(tmp_path: Path) -> None:
    sample = _sample(metadata={"k": _nested(200)})
    assert is_log_serializable(sample)
    _write_then_read(sample, _snapshot(sample), os.fspath(tmp_path / "log.json"))


@_known_bug(
    "to_json_safe escapes lone surrogates in values but not in keys (issue #5229)",
    ValueError,
    r"'\\ud800' in position 0: surrogates not allowed",
)
@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_surrogate_in_nested_key_writes(tmp_path: Path, log_format: str) -> None:
    sample = _sample(metadata={"k": {"\ud800": 1}})
    log_file = os.fspath(tmp_path / f"log.{log_format}")
    write_eval_log(_eval_log(sample), log_file)
    assert read_eval_log(log_file).samples


@_known_bug(
    "condensing drops an empty ModelCall.response to None",
    AssertionError,
    r"^\.events\[0\]\.call\.response: read back None, written \{\}\n",
)
def test_model_call_empty_response_reads_back_as_written() -> None:
    event = ModelEvent(
        model="model",
        input=[],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
        output=ModelOutput(),
        call=ModelCall(request={}, response={}),
    )
    sample = _sample(events=[event])
    expected = _snapshot(sample)
    _assert_same(resolve_sample_attachments(condense_sample(sample), "full"), expected)


@_known_bug(
    "condensing turns tool_calls=[] into None when the content is a list",
    AssertionError,
    r"^\.messages\[0\]\.tool_calls: read back None, written \[\]\n",
)
def test_assistant_empty_tool_calls_read_back_as_written() -> None:
    message = ChatMessageAssistant(content=[ContentText(text="text")], tool_calls=[])
    sample = _sample(messages=[message])
    expected = _snapshot(sample)
    _assert_same(resolve_sample_attachments(condense_sample(sample), "full"), expected)


@_known_bug(
    "a document in a model event's input with an empty filename reads back "
    "from a .eval log, or a .json log written condensed, with a filename "
    "derived from its attachment key",
    AssertionError,
    r"^\.events\[0\]\.input\[0\]\.content\[0\]\.filename: "
    r"read back '[0-9a-f]{32}', written ''\n",
)
@pytest.mark.parametrize(
    "log_format, condensed",
    [("eval", False), ("json", True)],
    ids=["eval", "json-condensed"],
)
def test_document_with_empty_filename_reads_back_as_written(
    tmp_path: Path, log_format: str, condensed: bool
) -> None:
    # a path with no name leaves the filename empty, and the text is long
    # enough to be pooled as an attachment
    document = ContentDocument(document="/" * 101, mime_type="application/octet-stream")
    sample = _sample(events=[_model_event(input=[ChatMessageUser(content=[document])])])
    expected = _snapshot(sample)
    written = condense_sample(sample, log_images=True) if condensed else sample
    _write_then_read(written, expected, os.fspath(tmp_path / f"log.{log_format}"))


@_known_bug(
    "the sample buffer writes each event as the JSON root, and event models do "
    "not set ser_json_inf_nan, so NaN in a field typed Any (subtask input and "
    "result, tool call arguments) becomes null",
    AssertionError,
    r"^result read back as None\n",
)
def test_sample_buffer_keeps_non_finite_floats(tmp_path: Path) -> None:
    event = SubtaskEvent(name="subtask", input={}, result=math.nan)
    buffer = SampleBufferDatabase(str(tmp_path / "log.eval"), db_dir=tmp_path)
    buffer.start_sample(EvalSampleSummary(id=1, epoch=1, input="input", target="t"))
    buffer.log_events([SampleEvent(id=1, epoch=1, event=event)])

    data = buffer.get_sample_data(1, 1)
    assert data is not None
    [read_back] = reconstruct_events(data)
    assert isinstance(read_back, SubtaskEvent)
    assert isinstance(read_back.result, float) and math.isnan(read_back.result), (
        f"result read back as {read_back.result!r}"
    )


_LONG_TEXT = "x" * 150
_POOLED_BLOCK = "x" * 110


@_known_bug(
    "resolving takes a stored completion equal to the condensed text of the "
    "first choice for one derived from it (logs before 0.3.123)",
    AssertionError,
    r"^\.events\[0\]\.output\.completion: read back 'x+(\\n)?', "
    r"written 'attachment://[0-9a-f]{32}(\\n)?'\n",
)
@pytest.mark.parametrize(
    "content, completion",
    [
        (_LONG_TEXT, f"{ATTACHMENT_PROTOCOL}{content_key(_LONG_TEXT)}"),
        # the first block is pooled; the text joins the blocks with a newline
        (
            [ContentText(text=_POOLED_BLOCK), ContentText(text="")],
            f"{ATTACHMENT_PROTOCOL}{content_key(_POOLED_BLOCK)}\n",
        ),
    ],
    ids=["one-block", "pooled-block-then-empty"],
)
def test_completion_equal_to_a_reference_reads_back_as_written(
    content: str | list[Content], completion: str
) -> None:
    output = ModelOutput(
        choices=[ChatCompletionChoice(message=ChatMessageAssistant(content=content))],
        completion=completion,
    )
    sample = _sample(events=[_model_event(output=output)])
    expected = _snapshot(sample)
    _assert_same(resolve_sample_attachments(condense_sample(sample), "full"), expected)


@_known_bug(
    "the message pool key encodes NaN and None alike, so a version of a message "
    "that changes one to the other reads back as the earlier version",
    AssertionError,
    r"^\.events\[1\]\.input\[0\]\.content\[0\]\.data\.k: "
    r"read back None, written \('float', 'nan'\)\n",
)
def test_message_versions_with_one_pool_key_read_back() -> None:
    message = ChatMessageUser(content=[ContentData(data={"k": None})])
    version = message.model_copy(
        update={"content": [ContentData(data={"k": math.nan})]}
    )
    sample = _sample(
        events=[_model_event(input=[message]), _model_event(input=[version])]
    )
    expected = _snapshot(sample)
    _assert_same(resolve_sample_attachments(condense_sample(sample), "full"), expected)
