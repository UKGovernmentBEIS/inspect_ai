"""Tests for writing recovered .eval files."""

import json
import os
import tempfile
import tracemalloc
import warnings
from datetime import datetime, timezone
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
import shortuuid
from pydantic_core import to_jsonable_python
from test_helpers.utils import skip_if_trio

from inspect_ai._eval.task.results import ScorerInfo
from inspect_ai._util.async_zip import ZipCrcError
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.constants import LOG_SCHEMA_VERSION
from inspect_ai._util.content import ContentImage
from inspect_ai._util.error import EvalError
from inspect_ai._util.file import filesystem
from inspect_ai._util.hash import mm3_hash
from inspect_ai._util.zipfile import zipfile_compress_kwargs
from inspect_ai.dataset import Sample
from inspect_ai.event import ModelEvent, SampleInitEvent, ScoreEvent
from inspect_ai.log import read_eval_log_async, read_eval_log_sample_summaries_async
from inspect_ai.log._condense import ATTACHMENT_PROTOCOL
from inspect_ai.log._log import (
    SCORER_PLACEHOLDER,
    EvalConfig,
    EvalDataset,
    EvalMetricDefinition,
    EvalPlan,
    EvalSample,
    EvalScorer,
    EvalSpec,
)
from inspect_ai.log._metric import LogMetrics
from inspect_ai.log._recorders.eval import LogStart
from inspect_ai.log._recover import (
    CrashedEvalLog,
    default_output_path,
    read_crashed_eval_log,
    write_recovered_eval_log,
)
from inspect_ai.log._recover._api import _resolve_recovery_metrics
from inspect_ai.log._recover._write import RecoveryStats
from inspect_ai.model import ChatMessageUser, GenerateConfig, ModelCall
from inspect_ai.model._model_output import ModelOutput, ModelUsage
from inspect_ai.scorer import Metric, accuracy, grouped
from inspect_ai.scorer._metric import Score


def _to_json(obj: object) -> str:
    return json.dumps(to_jsonable_python(obj, exclude_none=True))


def _make_crashed_log(
    temp_dir: str,
    task: str = "test_task",
    samples: list[EvalSample] | None = None,
    scorers: list[EvalScorer] | None = None,
    compression: int = ZIP_STORED,
) -> CrashedEvalLog:
    """Create a CrashedEvalLog backed by an actual .eval ZIP file."""
    eval_spec = EvalSpec(
        created=datetime.now(timezone.utc).isoformat(),
        task=task,
        model="mockllm/model",
        dataset=EvalDataset(name="test", samples=4),
        config=EvalConfig(),
        scorers=scorers,
    )
    plan = EvalPlan()
    log_start = LogStart(version=LOG_SCHEMA_VERSION, eval=eval_spec, plan=plan)

    eval_path = os.path.join(temp_dir, "crashed.eval")
    sample_entries: list[str] = []

    with ZipFile(eval_path, "w", compression=compression) as zf:
        zf.writestr("_journal/start.json", _to_json(log_start))
        if samples:
            summaries = []
            for sample in samples:
                entry = f"samples/{sample.id}_epoch_{sample.epoch}.json"
                zf.writestr(entry, _to_json(sample))
                sample_entries.append(entry)
                summaries.append(sample.summary())
            zf.writestr("_journal/summaries/1.json", _to_json(summaries))

    return CrashedEvalLog(
        location=eval_path,
        version=LOG_SCHEMA_VERSION,
        eval=eval_spec,
        plan=plan,
        summaries=[s.summary() for s in samples] if samples else [],
        sample_entries=sample_entries,
    )


def _make_sample(
    id: int,
    epoch: int = 1,
    scored: bool = True,
    usage: ModelUsage | None = None,
) -> EvalSample:
    return EvalSample(
        id=id,
        epoch=epoch,
        input=f"input {id}",
        target=f"target {id}",
        output=ModelOutput.from_content(model="mockllm/model", content=f"output {id}"),
        messages=[],
        scores={"accuracy": Score(value="C", answer="C")} if scored else None,
        model_usage={
            "mockllm/model": usage
            or ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15)
        },
        role_usage={"grader": usage} if usage else {},
        started_at=datetime.now(timezone.utc).isoformat(),
        completed_at=datetime.now(timezone.utc).isoformat() if scored else None,
    )


async def test_write_recovered_eval_log_basic() -> None:
    """Test writing a recovered log and reading it back."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            flushed = [_make_sample(1), _make_sample(2)]
            buffer = [_make_sample(3)]
            crashed = _make_crashed_log(temp_dir, samples=flushed)

            log = await write_recovered_eval_log(
                crashed,
                iter([(sample, False) for sample in buffer]),
                output,
                metrics=None,
            )

            assert log.status == "error"
            assert log.error is not None

            read_log = await read_eval_log_async(output)
            assert read_log.status == "error"
            assert read_log.samples is not None
            assert len(read_log.samples) == 3  # 2 flushed + 1 buffer
            assert read_log.eval.task == "test_task"


async def test_write_recovered_eval_log_stats() -> None:
    """Test that EvalStats are computed from samples."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            samples = [_make_sample(1), _make_sample(2)]
            crashed = _make_crashed_log(temp_dir, samples=samples)

            log = await write_recovered_eval_log(
                crashed, iter([]), output, metrics=None
            )

            assert log.stats is not None
            assert log.stats.started_at != ""
            assert log.stats.completed_at != ""
            assert "mockllm/model" in log.stats.model_usage
            usage = log.stats.model_usage["mockllm/model"]
            assert usage.input_tokens == 20
            assert usage.output_tokens == 10


async def test_write_recovered_eval_log_stats_all_usage_fields() -> None:
    """Test that every ModelUsage field is carried into the model and role rollups."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            usage = ModelUsage(
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                input_tokens_cache_write=2,
                input_tokens_cache_read=1,
                reasoning_tokens=3,
                total_cost=0.125,
            )
            samples = [_make_sample(1, usage=usage), _make_sample(2, usage=usage)]
            crashed = _make_crashed_log(temp_dir, samples=samples)

            log = await write_recovered_eval_log(
                crashed, iter([]), output, metrics=None
            )

            assert log.stats is not None
            for rollup in (
                log.stats.model_usage["mockllm/model"],
                log.stats.role_usage["grader"],
            ):
                assert rollup.input_tokens == 20
                assert rollup.output_tokens == 10
                assert rollup.total_tokens == 30
                assert rollup.input_tokens_cache_write == 4
                assert rollup.input_tokens_cache_read == 2
                assert rollup.reasoning_tokens == 6
                assert rollup.total_cost == 0.25


async def test_write_recovered_eval_log_mixed_scored() -> None:
    """Test recovery with mix of scored and unscored samples."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            scored = [_make_sample(1, scored=True)]
            crashed = _make_crashed_log(temp_dir, samples=scored)

            # Buffer has unscored sample
            unscored = [_make_sample(2, scored=False)]
            await write_recovered_eval_log(
                crashed,
                iter([(sample, False) for sample in unscored]),
                output,
                metrics=None,
            )

            read_log = await read_eval_log_async(output)
            assert read_log.samples is not None
            scored_samples = [s for s in read_log.samples if s.scores]
            unscored_samples = [s for s in read_log.samples if not s.scores]
            assert len(scored_samples) == 1
            assert len(unscored_samples) == 1


def test_default_output_path() -> None:
    """Test default output path computation."""
    assert default_output_path("/tmp/mylog.eval") == "/tmp/mylog-recovered.eval"
    assert default_output_path("logs/test.eval") == "logs/test-recovered.eval"


async def test_write_recovered_eval_log_empty() -> None:
    """Test recovery with no samples at all."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir)

            log = await write_recovered_eval_log(
                crashed, iter([]), output, metrics=None
            )

            assert log.status == "error"
            read_log = await read_eval_log_async(output)
            assert read_log.status == "error"


async def test_write_recovered_eval_log_keeps_genuine_references() -> None:
    """Condensed flushed and buffer samples keep their references, and literals stay literal."""
    image = "data:image/png;base64," + ("B" * 120)
    long_text = "genuine long text " * 10
    literal = "attachment://" + mm3_hash(long_text)
    escaped = f"{ATTACHMENT_PROTOCOL}{mm3_hash(literal)}"
    image_ref = f"{ATTACHMENT_PROTOCOL}{mm3_hash(image)}"
    text_ref = f"{ATTACHMENT_PROTOCOL}{mm3_hash(long_text)}"
    attachments = {
        mm3_hash(image): image,
        mm3_hash(long_text): long_text,
        mm3_hash(literal): literal,
    }

    def condensed_sample(id: int) -> EvalSample:
        return _make_sample(id).model_copy(
            update={
                "messages": [
                    ChatMessageUser(content=[ContentImage(image=image_ref)]),
                    ChatMessageUser(content=escaped),
                ],
                "events": [
                    ModelEvent(
                        model="mockllm/model",
                        input=[ChatMessageUser(content=text_ref)],
                        tools=[],
                        tool_choice="auto",
                        config=GenerateConfig(),
                        output=ModelOutput.from_content("mockllm/model", escaped),
                        call=ModelCall(
                            request={"messages": [{"content": text_ref}]},
                            response={"content": text_ref},
                        ),
                    )
                ],
                "attachments": attachments,
            }
        )

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[condensed_sample(1)])

            await write_recovered_eval_log(
                crashed,
                iter([(condensed_sample(2), False)]),
                output,
                metrics=None,
            )

            stored = await read_eval_log_async(output)
            assert stored.samples is not None and len(stored.samples) == 2
            for sample in stored.samples:
                assert sample.attachments == attachments

            resolved = await read_eval_log_async(output, resolve_attachments=True)
            assert resolved.samples is not None
            for sample in resolved.samples:
                content = sample.messages[0].content
                assert isinstance(content, list)
                assert isinstance(content[0], ContentImage)
                assert content[0].image == image
                assert sample.messages[1].text == literal
                [event] = [e for e in sample.events if isinstance(e, ModelEvent)]
                assert event.input[0].text == long_text
                assert event.output.message.text == literal
                assert event.call is not None
                assert event.call.response == {"content": long_text}


async def test_write_recovered_eval_log_keeps_recorded_score_names() -> None:
    """Recovered metrics use the score names recorded in the log header."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            sample = _make_sample(1)
            sample.scores = {"strict": Score(value="C"), "loose": Score(value="I")}
            crashed = _make_crashed_log(
                temp_dir,
                samples=[sample],
                scorers=[
                    EvalScorer(
                        name="match",
                        metrics=[EvalMetricDefinition(name="inspect_ai/accuracy")],
                        score_name=score_name,
                    )
                    for score_name in ["strict", "loose"]
                ],
            )

            await write_recovered_eval_log(
                crashed,
                iter([]),
                output,
                metrics=_resolve_recovery_metrics(
                    crashed, trust_log=False, untrusted_metrics="raise"
                ),
            )

            read_log = await read_eval_log_async(output)
            assert read_log.results is not None
            assert [
                (score.name, list(score.metrics)) for score in read_log.results.scores
            ] == [("strict", ["accuracy"]), ("loose", ["accuracy"])]


async def test_write_recovered_eval_log_metrics_group_by_final_metadata() -> None:
    """Recovered metrics group by the final metadata, as the run's metrics do."""

    def sample(id: int, category: str, value: str) -> EvalSample:
        # a solver relabelled the category, so the final metadata differs
        # from the dataset metadata in the sample_init event
        return _make_sample(id).model_copy(
            update=dict(
                scores={"sc": Score(value=value)},
                metadata={"category": "relabelled"},
                events=[
                    SampleInitEvent(
                        sample=Sample(
                            id=id, input=f"input {id}", metadata={"category": category}
                        )
                    ),
                    # scored during the run, before the sample completed
                    ScoreEvent(
                        score=Score(value=value),
                        scorer="sc",
                        scorer_args={},
                        timestamp=datetime(2020, 1, 1, tzinfo=timezone.utc),
                    ),
                ],
            )
        )

    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[sample(1, "x", "C")])
            log = await write_recovered_eval_log(
                crashed,
                iter([(sample(2, "y", "I"), False)]),
                output,
                metrics=LogMetrics(
                    reducers=None,
                    metrics=None,
                    scorers=[
                        ScorerInfo(name="sc", metrics=[grouped(accuracy(), "category")])
                    ],
                ),
            )

            assert log.results is not None
            metrics = log.results.scores[0].metrics
            assert {k: m.value for k, m in metrics.items()} == {
                "relabelled": 0.5,
                "all": 0.5,
            }


def _member(path: str, name: str) -> tuple[bytes, int, int]:
    """A zip member's data, compression method and CRC-32."""
    with ZipFile(path) as zf:
        info = zf.getinfo(name)
        return zf.read(name), info.compress_type, info.CRC


def _replace_member(path: str, name: str, data: str) -> None:
    """Rewrite the zip at `path` with `name` holding `data`."""
    with ZipFile(path) as zf:
        members = {member: zf.read(member) for member in zf.namelist()}
    members[name] = data.encode()
    with ZipFile(path, "w") as zf:
        for member, content in members.items():
            zf.writestr(member, content)


def _scorer_metrics(name: str, metric: Metric) -> LogMetrics:
    return LogMetrics(
        reducers=None, metrics=None, scorers=[ScorerInfo(name=name, metrics=[metric])]
    )


async def test_write_recovered_eval_log_metrics_read_full_flushed_values() -> None:
    """Metrics get a flushed sample's full metadata and scores, not its summary's."""
    category = "c" * 2000
    explanation = "e" * 2000
    flushed = _make_sample(1).model_copy(
        update=dict(
            scores={"sc": Score(value="C", explanation=explanation)},
            metadata={"category": category},
        )
    )
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[flushed])
            # the journaled summary holds neither value in full
            summary = crashed.summaries[0]
            assert summary.metadata != {"category": category}
            assert summary.scores is not None
            assert summary.scores["sc"].explanation != explanation

            log = await write_recovered_eval_log(
                crashed,
                iter([]),
                output,
                metrics=_scorer_metrics("sc", grouped(accuracy(), "category")),
            )

            assert log.results is not None
            assert set(log.results.scores[0].metrics) == {category, "all"}
            assert log.reductions is not None
            assert log.reductions[0].samples[0].explanation == explanation


async def test_write_recovered_eval_log_reads_a_flushed_sample_with_no_summary() -> (
    None
):
    """A flushed sample the journal has no summary for is still recovered."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[_make_sample(1)])
            crashed.summaries = []
            await write_recovered_eval_log(crashed, iter([]), output, metrics=None)

            summaries = await read_eval_log_sample_summaries_async(output)
            assert [summary.id for summary in summaries] == [1]
            read_log = await read_eval_log_async(output)
            assert read_log.samples is not None
            assert [sample.id for sample in read_log.samples] == [1]


async def test_write_recovered_eval_log_rewrites_a_flushed_sample_with_a_deprecated_score() -> (
    None
):
    """A member with the deprecated `score` field is read whole, keeping its score."""
    sample = _make_sample(1)
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[sample])
            name = crashed.sample_entries[0]
            data = to_jsonable_python(sample, exclude_none=True)
            data["score"] = data.pop("scores")["accuracy"]
            _replace_member(crashed.location, name, json.dumps(data))

            await write_recovered_eval_log(crashed, iter([]), output, metrics=None)

            with ZipFile(output) as zf:
                assert zf.namelist().count(name) == 1
                recovered = json.loads(zf.read(name))
            assert "score" not in recovered
            assert list(recovered["scores"]) == [SCORER_PLACEHOLDER]


async def test_write_recovered_eval_log_renames_a_flushed_sample_stored_under_another_id() -> (
    None
):
    """A member holding another id than its name's is written under its own id."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[_make_sample(1)])
            _replace_member(
                crashed.location, crashed.sample_entries[0], _to_json(_make_sample(2))
            )

            await write_recovered_eval_log(crashed, iter([]), output, metrics=None)

            with ZipFile(output) as zf:
                names = [n for n in zf.namelist() if n.startswith("samples/")]
            assert names == ["samples/2_epoch_1.json"]
            summaries = await read_eval_log_sample_summaries_async(output)
            assert [summary.id for summary in summaries] == [2]


async def test_write_recovered_eval_log_takes_the_last_record_of_a_flushed_sample() -> (
    None
):
    """A sample logged twice is recovered from its last member and summary."""
    first = _make_sample(1)
    second = first.model_copy(update=dict(target="second"))
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Duplicate name:")
                location = _make_crashed_log(temp_dir, samples=[first, second]).location
            crashed = await read_crashed_eval_log(location)
            assert len(crashed.summaries) == 2 and len(crashed.sample_entries) == 1

            stats = RecoveryStats()
            await write_recovered_eval_log(
                crashed, iter([]), output, metrics=None, stats=stats
            )

            assert stats.sample_count == 1
            summaries = await read_eval_log_sample_summaries_async(output)
            assert [summary.target for summary in summaries] == ["second"]
            name = crashed.sample_entries[0]
            assert json.loads(_member(output, name)[0])["target"] == "second"


async def test_write_recovered_eval_log_counts_a_failed_flushed_sample() -> None:
    """A flushed sample that ended in an error counts as failed, not completed."""
    failed = _make_sample(2, scored=False).model_copy(
        update=dict(error=EvalError(message="boom", traceback="", traceback_ansi=""))
    )
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[_make_sample(1), failed])
            stats = RecoveryStats()
            log = await write_recovered_eval_log(
                crashed,
                iter([]),
                output,
                stats=stats,
                metrics=_scorer_metrics("accuracy", accuracy()),
            )

            assert (stats.sample_count, stats.failed_count) == (2, 1)
            assert log.results is not None
            assert log.results.completed_samples == 1


@pytest.mark.parametrize(
    "compression", [ZIP_STORED, ZIP_DEFLATED, zipfile_compress_kwargs["compression"]]
)
async def test_write_recovered_eval_log_copies_flushed_members(
    compression: int,
) -> None:
    """A flushed sample's member reaches the recovered log byte for byte."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(
                temp_dir,
                samples=[_make_sample(1), _make_sample(2)],
                compression=compression,
            )
            await write_recovered_eval_log(crashed, iter([]), output, metrics=None)

            for name in crashed.sample_entries:
                assert _member(output, name) == _member(crashed.location, name)
            summaries = await read_eval_log_sample_summaries_async(output)
            assert [summary.id for summary in summaries] == [1, 2]
            read_log = await read_eval_log_async(output)
            assert read_log.samples is not None
            assert [sample.id for sample in read_log.samples] == [1, 2]


async def test_write_recovered_eval_log_copies_flushed_members_from_s3(
    mock_s3: None,
) -> None:
    """A crashed log on S3 has its flushed members copied too."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            crashed = _make_crashed_log(temp_dir, samples=[_make_sample(1)])
            local = crashed.location
            root = f"s3://test-bucket/recover-{shortuuid.uuid()}"
            crashed.location = f"{root}/crashed.eval"
            filesystem(crashed.location).put_file(local, crashed.location)
            output = f"{root}/recovered.eval"
            await write_recovered_eval_log(crashed, iter([]), output, metrics=None)

            downloaded = os.path.join(temp_dir, "recovered.eval")
            filesystem(output).get_file(output, downloaded)
            name = crashed.sample_entries[0]
            assert _member(downloaded, name) == _member(local, name)


@skip_if_trio  # under trio the recorder reads the finished log back whole
@pytest.mark.parametrize(
    "compression", [ZIP_STORED, zipfile_compress_kwargs["compression"]]
)
async def test_write_recovered_eval_log_streams_a_large_flushed_sample(
    compression: int,
) -> None:
    """Recovery does not hold a flushed sample in memory."""
    size = 32 * 1024 * 1024
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            large = _make_sample(1).model_copy(
                update=dict(
                    attachments={
                        str(i): f"{i:08d}" * 2048 for i in range(size // 16384)
                    }
                )
            )
            crashed = _make_crashed_log(
                temp_dir, samples=[large], compression=compression
            )
            del large
            with ZipFile(crashed.location) as zf:
                assert zf.getinfo(crashed.sample_entries[0]).file_size > size

            tracemalloc.start()
            try:
                await write_recovered_eval_log(crashed, iter([]), output, metrics=None)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert peak < size // 4


async def test_write_recovered_eval_log_copies_a_flushed_sample_holding_nan() -> None:
    """A member the streaming parser refuses (NaN) is copied and still scored."""
    flushed = _make_sample(1).model_copy(update=dict(metadata={"x": float("nan")}))
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[flushed])
            name = crashed.sample_entries[0]
            assert b"NaN" in _member(crashed.location, name)[0]

            log = await write_recovered_eval_log(
                crashed,
                iter([]),
                output,
                metrics=_scorer_metrics("accuracy", accuracy()),
            )

            assert _member(output, name) == _member(crashed.location, name)
            assert log.results is not None
            assert log.results.scores[0].metrics["accuracy"].value == 1.0


@pytest.mark.parametrize("journaled", [True, False])
async def test_write_recovered_eval_log_refuses_a_damaged_flushed_sample(
    journaled: bool,
) -> None:
    """A flushed member whose bytes do not match its CRC-32 fails the recovery."""
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[_make_sample(1)])
            if not journaled:
                crashed.summaries = []
            with open(crashed.location, "rb") as f:
                data = f.read()
            # the sample member is stored, and comes before the journal
            with open(crashed.location, "wb") as f:
                f.write(data.replace(b"input 1", b"input 9", 1))

            with pytest.raises(ZipCrcError, match="samples/1_epoch_1.json"):
                await write_recovered_eval_log(crashed, iter([]), output, metrics=None)


async def test_write_recovered_eval_log_summary_names_a_copied_sample_error() -> None:
    """A journaled summary with no error takes the one its flushed sample holds.

    A streaming recovery journals an interrupted sample that way, and a retry
    seeded from its log carries the row along.
    """
    failed = _make_sample(1, scored=False).model_copy(
        update=dict(error=EvalError(message="boom", traceback="", traceback_ansi=""))
    )
    async with AsyncFilesystem():
        with tempfile.TemporaryDirectory() as temp_dir:
            output = os.path.join(temp_dir, "recovered.eval")
            crashed = _make_crashed_log(temp_dir, samples=[failed])
            crashed.summaries = [
                summary.model_copy(update=dict(error=None))
                for summary in crashed.summaries
            ]
            await write_recovered_eval_log(crashed, iter([]), output, metrics=None)

            name = crashed.sample_entries[0]
            assert _member(output, name) == _member(crashed.location, name)
            summaries = await read_eval_log_sample_summaries_async(output)
            assert [summary.error for summary in summaries] == ["boom"]
