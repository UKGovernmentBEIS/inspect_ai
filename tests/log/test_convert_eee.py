import hashlib
import json
import logging
import math
import pathlib
import re
from typing import Any, cast

import pytest
from click.testing import CliRunner

from inspect_ai import Epochs, Task, eval
from inspect_ai._cli.log import convert_command
from inspect_ai._util.error import EvalError
from inspect_ai.dataset import Sample
from inspect_ai.log import (
    EEEFiles,
    EEEOptions,
    EvalLog,
    convert_eval_logs,
    read_eval_log,
    write_eee,
    write_eval_log,
)
from inspect_ai.log._formats import _eee_instance_types as eee_rows
from inspect_ai.log._formats import _eee_types as eee
from inspect_ai.log._formats._eee_mapping import (
    EEE_SCHEMA_VERSION,
    instance_rows,
    model_identity,
    score_float,
)
from inspect_ai.log._log import EvalSample
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ContentReasoning,
    ContentText,
    ModelOutput,
    get_model,
)
from inspect_ai.scorer import (
    CORRECT,
    INCORRECT,
    Metric,
    SampleScore,
    Score,
    Target,
    accuracy,
    aggregate,
    bootstrap_stderr,
    grouped,
    includes,
    mean,
    metric,
    perplexity_per_seq,
    perplexity_per_token,
    scorer,
    stderr,
)
from inspect_ai.solver import TaskState, generate
from inspect_ai.tool import ToolCall, ToolCallError

OPTIONS = EEEOptions(
    organization_name="Acme Labs",
    evaluator_relationship="third_party",
    model_developer="Mock",
)


@scorer(metrics=[accuracy(), stderr()])
def letter() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        correct = state.output.completion == target.text
        return Score(
            value=CORRECT if correct else INCORRECT, answer=state.output.completion
        )

    return score


@scorer(metrics=[{"a": [mean()], "b": [mean()]}])
def parts() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"a": 1, "b": 0.5})

    return score


@scorer(metrics=[{"same": [mean()], "other": [mean()]}])
def same() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"same": 1, "other": 0})

    return score


@scorer(metrics=[mean()])
def number(values: list[float]) -> Any:
    remaining = list(values)

    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=remaining.pop(0))

    return score


def run_log(
    tmp_path: pathlib.Path,
    scorers: list[Any] | None = None,
    outputs: list[str] | None = None,
    samples: int = 2,
    epochs: int | Epochs = 1,
    **task_args: Any,
) -> EvalLog:
    outputs = outputs or ["1", "wrong", "1", "wrong"]
    model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", o) for o in outputs],
    )
    return eval(
        Task(
            dataset=[
                Sample(id=f"s{i}", input=f"Say {i}", target="1", metadata={"n": i})
                for i in range(1, samples + 1)
            ],
            solver=generate(),
            scorer=scorers or [letter()],
            epochs=epochs,
            **task_args,
        ),
        model=model,
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]


def read_files(files: EEEFiles) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    def strict(value: str) -> Any:
        raise ValueError(f"non-strict JSON constant {value}")

    aggregate = json.loads(
        pathlib.Path(files.aggregate).read_text(), parse_constant=strict
    )
    eee.EvaluationLog.model_validate(aggregate)
    rows: list[dict[str, Any]] = []
    if files.instances:
        for line in pathlib.Path(files.instances).read_text().splitlines():
            row = json.loads(line, parse_constant=strict)
            eee_rows.InstanceLevelEvaluationLog.model_validate(row)
            rows.append(row)
    return aggregate, rows


def test_eee_aggregate_and_rows(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path, epochs=2)
    files = write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    aggregate, rows = read_files(files)

    # layout: data/<task>/<developer>/<model>/<uuid>.json, samples file beside it
    relative = pathlib.Path(files.aggregate).relative_to(tmp_path / "eee").as_posix()
    match = re.fullmatch(r"data/task/mock/model/([0-9a-f-]{36})\.json", relative)
    assert match
    file_uuid = match.group(1)
    assert file_uuid[14] == "4" and file_uuid[19] in "89ab"
    assert files == EEEFiles(
        aggregate=files.aggregate,
        instances=files.aggregate.replace(".json", "_samples.jsonl"),
        traces=None,
    )

    assert aggregate["schema_version"] == EEE_SCHEMA_VERSION
    assert aggregate["evaluation_id"] == f"task/mock_model/{log.eval.eval_id}"
    assert aggregate["retrieved_timestamp"].isdigit()
    assert aggregate["source_metadata"] == {
        "source_type": "evaluation_run",
        "source_organization_name": "Acme Labs",
        "evaluator_relationship": "third_party",
    }
    assert aggregate["eval_library"] == {
        "name": "inspect_ai",
        "version": log.eval.packages["inspect_ai"],
        "additional_details": {"eval_id": log.eval.eval_id},
    }
    assert aggregate["model_info"] == {
        "name": "mockllm/model",
        "id": "mock/model",
        "developer": "Mock",
        "additional_details": {
            "deployment_type": "unknown",
            "model_availability": "unknown",
        },
    }

    # one result per metric, stderr carried as the accuracy's uncertainty
    [result] = aggregate["evaluation_results"]
    assert result["evaluation_result_id"] == "letter/accuracy"
    assert result["evaluation_name"] == "task"
    assert result["source_data"] == {"dataset_name": "task", "source_type": "other"}
    assert result["metric_config"] == {
        "metric_name": "accuracy",
        "lower_is_better": False,
    }
    assert result["score_details"]["score"] == 0.5
    assert result["score_details"]["uncertainty"]["standard_error"]["method"] == (
        "analytic"
    )

    # one row per sample and epoch, with the file's checksum and count
    detailed = aggregate["detailed_evaluation_results"]
    samples_bytes = pathlib.Path(files.instances or "").read_bytes()
    assert detailed["file_path"] == f"data/task/mock/model/{file_uuid}_samples.jsonl"
    assert detailed["checksum"] == hashlib.sha256(samples_bytes).hexdigest()
    assert detailed["total_rows"] == len(rows) == 4
    assert detailed["additional_details"] == {"skipped_rows": "0"}
    assert {(r["sample_id"], r["metadata"]["epoch"]) for r in rows} == {
        ("s1", "1"),
        ("s1", "2"),
        ("s2", "1"),
        ("s2", "2"),
    }
    row = next(
        r for r in rows if r["sample_id"] == "s1" and r["metadata"]["epoch"] == "1"
    )
    assert row["evaluation_id"] == aggregate["evaluation_id"]
    assert row["model_id"] == "mock/model"
    assert row["evaluation_result_id"] == "letter/accuracy"
    assert row["interaction_type"] == "single_turn"
    assert row["input"] == {"raw": "Say 1", "reference": ["1"]}
    assert row["output"] == {"raw": ["1"]}
    assert "messages" not in row
    assert row["evaluation"] == {"score": 1.0, "is_correct": True}
    assert row["metadata"] == {"n": "1", "epoch": "1"}
    assert row["answer_attribution"] == [
        {
            "turn_idx": 0,
            "source": "output.raw",
            "extracted_value": "1",
            "extraction_method": "letter",
            "is_terminal": True,
        }
    ]


def test_eee_json_log(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path)
    json_log = str(tmp_path / "log.json")
    write_eval_log(read_eval_log(log.location), json_log)
    _, rows = read_files(write_eee(json_log, str(tmp_path / "eee"), OPTIONS))
    assert len(rows) == 2


def test_eee_dict_scores(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path, scorers=[parts()])
    aggregate, rows = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert [r["evaluation_result_id"] for r in aggregate["evaluation_results"]] == [
        "parts/a/mean",
        "parts/b/mean",
    ]
    by_result = {
        r["evaluation_result_id"]: r["evaluation"]["score"]
        for r in rows
        if r["sample_id"] == "s1"
    }
    assert by_result == {"parts/a/mean": 1.0, "parts/b/mean": 0.5}


def test_eee_dict_key_named_as_scorer(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path, scorers=[same()])
    aggregate, rows = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert [r["evaluation_result_id"] for r in aggregate["evaluation_results"]] == [
        "same/mean",
        "same/other/mean",
    ]
    assert {
        r["evaluation_result_id"]: r["evaluation"]["score"]
        for r in rows
        if r["sample_id"] == "s1"
    } == {"same/mean": 1.0, "same/other/mean": 0.0}


def test_eee_reducers_give_per_epoch_rows(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path, samples=1, epochs=Epochs(2, ["mean", "max"]))
    aggregate, rows = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    ids = [r["evaluation_result_id"] for r in aggregate["evaluation_results"]]
    assert ids == ["letter/mean/accuracy", "letter/max/accuracy"]
    scores = {
        r["evaluation_result_id"]: r["score_details"]["score"]
        for r in aggregate["evaluation_results"]
    }
    assert scores == {"letter/mean/accuracy": 0.5, "letter/max/accuracy": 1.0}
    # rows are per epoch (not reduced), for each result
    assert sorted(
        (r["evaluation_result_id"], r["metadata"]["epoch"], r["evaluation"]["score"])
        for r in rows
    ) == [
        ("letter/max/accuracy", "1", 1.0),
        ("letter/max/accuracy", "2", 0.0),
        ("letter/mean/accuracy", "1", 1.0),
        ("letter/mean/accuracy", "2", 0.0),
    ]


@pytest.mark.parametrize(
    "metrics,binary",
    [
        ([accuracy()], True),
        ([mean()], False),
        ([grouped(accuracy(), "n")], True),
        # a group labelled "accuracy" is not the accuracy metric
        ([grouped(mean(), "n", name_template="accuracy")], False),
    ],
)
def test_eee_is_correct(
    tmp_path: pathlib.Path, metrics: list[Any], binary: bool
) -> None:
    log = run_log(tmp_path, scorers=[number([1, 0.5])], metrics=metrics)
    _, rows = read_files(write_eee(log.location, str(tmp_path / "eee"), OPTIONS))
    assert sorted(
        (r["evaluation"]["score"], r["evaluation"]["is_correct"]) for r in rows
    ) == [
        (0.5, False),
        (1.0, binary),
    ]


@scorer(metrics=[mean()])
def dict_number(values: list[float]) -> Any:
    remaining = list(values)

    async def score(state: TaskState, target: Target) -> Score:
        return Score(
            value={"quality": remaining.pop(0)},
            metadata={"num_tokens": 4, "sum_log_probs": -4.0},
        )

    return score


@pytest.mark.parametrize(
    "metrics",
    [
        [aggregate("quality", accuracy())],
        [grouped(aggregate("quality", accuracy()), "n")],
    ],
)
def test_eee_is_correct_under_aggregate(
    tmp_path: pathlib.Path, metrics: list[Any]
) -> None:
    log = run_log(tmp_path, scorers=[dict_number([1, 0.5])], metrics=metrics)
    _, rows = read_files(write_eee(log.location, str(tmp_path / "eee"), OPTIONS))
    assert sorted(
        (r["evaluation"]["score"], r["evaluation"]["is_correct"]) for r in rows
    ) == [(0.5, False), (1.0, True)]


@scorer(metrics=[mean()])
def grade_and_verdict() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"grade": 1, "verdict": 0})

    return score


@pytest.mark.parametrize(
    "metrics,correct",
    [
        # accuracy of another field does not make the row's grade binary
        ([aggregate("grade", mean()), aggregate("verdict", accuracy())], False),
        ([aggregate("grade", accuracy()), aggregate("verdict", mean())], True),
    ],
)
def test_eee_is_correct_reads_the_row_s_own_field(
    tmp_path: pathlib.Path, metrics: list[Any], correct: bool
) -> None:
    log = run_log(tmp_path, scorers=[grade_and_verdict()], samples=1, metrics=metrics)
    _, [row] = read_files(write_eee(log.location, str(tmp_path / "eee"), OPTIONS))
    assert row["evaluation"] == {"score": 1.0, "is_correct": correct}


@pytest.mark.parametrize(
    "metrics",
    [
        [aggregate("quality", perplexity_per_seq())],
        [grouped(aggregate("quality", perplexity_per_seq()), "n")],
        [aggregate("quality", perplexity_per_token())],
        [grouped(aggregate("quality", perplexity_per_token()), "n")],
    ],
)
def test_eee_lower_is_better_under_aggregate(
    tmp_path: pathlib.Path, metrics: list[Any]
) -> None:
    log = run_log(tmp_path, scorers=[dict_number([1, 1])], metrics=metrics)
    aggregate_log, _ = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert {
        r["metric_config"]["lower_is_better"]
        for r in aggregate_log["evaluation_results"]
    } == {True}


@pytest.mark.parametrize("metric_name", ["perplexity_per_seq", "perplexity_per_token"])
def test_eee_lower_is_better_under_aggregate_legacy_grouped(
    tmp_path: pathlib.Path, metric_name: str
) -> None:
    log = read_eval_log(
        run_log(
            tmp_path,
            scorers=[dict_number([1, 1])],
            metrics=[aggregate("quality", grouped(mean(), "n"))],
        ).location
    )
    assert log.results
    for eval_metric in log.results.scores[0].metrics.values():
        eval_metric.params["agg"]["params"]["metric"]["name"] = metric_name
    write_eval_log(log, log.location)
    aggregate_log, _ = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert {
        r["metric_config"]["lower_is_better"]
        for r in aggregate_log["evaluation_results"]
    } == {True}


@pytest.mark.parametrize(
    "metrics,row_result",
    [
        ([grouped(accuracy(), "n", all=False), accuracy()], "letter/accuracy"),
        ([grouped(accuracy(), "n", all=False), stderr()], None),
        # a grouped uncertainty does not take rows
        ([grouped(stderr(), "n"), accuracy()], "letter/accuracy"),
        ([grouped(stderr(), "n")], None),
    ],
)
def test_eee_rows_go_under_a_result_for_all_samples(
    tmp_path: pathlib.Path, metrics: list[Any], row_result: str | None
) -> None:
    log = run_log(tmp_path, samples=2, outputs=["1", "1"], metrics=metrics)
    files = write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    if row_result is None:
        assert files.instances is None
    else:
        _, rows = read_files(files)
        assert [r["evaluation_result_id"] for r in rows] == [row_result] * 2


def test_eee_grouped_metric_rows(tmp_path: pathlib.Path) -> None:
    log = run_log(
        tmp_path,
        samples=3,
        outputs=["1", "1", "1"],
        metrics=[grouped(accuracy(), "n"), stderr()],
    )
    aggregate, rows = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert [r["evaluation_result_id"] for r in aggregate["evaluation_results"]] == [
        "letter/all",
        "letter/1",
        "letter/2",
        "letter/3",
        "letter/stderr",
    ]
    assert [
        r["metric_config"]["metric_name"] for r in aggregate["evaluation_results"]
    ] == ["grouped/all", "grouped/1", "grouped/2", "grouped/3", "stderr"]
    assert sorted((r["sample_id"], r["evaluation_result_id"]) for r in rows) == [
        ("s1", "letter/all"),
        ("s2", "letter/all"),
        ("s3", "letter/all"),
    ]


@scorer(metrics=[mean()])
def quality_scorer() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"quality": 0.25, "quality_scorer": 0.9})

    return score


@pytest.mark.parametrize(
    "metrics,result_id",
    [
        ([aggregate("quality", mean())], "quality_scorer/aggregate"),
        ([grouped(aggregate("quality", mean()), "n")], "quality_scorer/all"),
    ],
)
def test_eee_rows_read_the_field_the_metric_records(
    tmp_path: pathlib.Path, metrics: list[Any], result_id: str
) -> None:
    log = run_log(tmp_path, scorers=[quality_scorer()], metrics=metrics, samples=1)
    aggregate_log, rows = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert aggregate_log["evaluation_results"][0]["score_details"]["score"] == 0.25
    assert [(r["evaluation_result_id"], r["evaluation"]["score"]) for r in rows] == [
        (result_id, 0.25)
    ]


@pytest.mark.parametrize("aggregate_outside", [True, False])
@pytest.mark.parametrize(
    "grouping,label",
    [({}, "all"), ({"all_label": "overall"}, "overall"), ({"all": False}, None)],
)
def test_eee_rows_under_aggregate_and_grouped(
    tmp_path: pathlib.Path,
    aggregate_outside: bool,
    grouping: dict[str, Any],
    label: str | None,
) -> None:
    """Either wrapper order: rows go under the overall result, never a group's."""
    metric = (
        aggregate("quality", grouped(accuracy(), "n", **grouping))
        if aggregate_outside
        else grouped(aggregate("quality", accuracy()), "n", **grouping)
    )
    log = run_log(tmp_path, scorers=[dict_number([1, 0])], metrics=[metric], samples=2)
    files = write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    if label is None:
        assert files.instances is None
    else:
        _, rows = read_files(files)
        assert sorted(
            (r["evaluation_result_id"], r["evaluation"]["is_correct"]) for r in rows
        ) == [(f"dict_number/{label}", False), (f"dict_number/{label}", True)]


@pytest.mark.parametrize(
    "uncertainty",
    [aggregate("quality", stderr()), grouped(aggregate("quality", stderr()), "n")],
)
def test_eee_rows_skip_an_aggregated_uncertainty(
    tmp_path: pathlib.Path, uncertainty: Any
) -> None:
    log = run_log(
        tmp_path,
        scorers=[quality_scorer()],
        metrics=[uncertainty, aggregate("quality", mean())],
        samples=2,
    )
    aggregate_log, rows = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    mean_result = next(
        r["evaluation_result_id"]
        for r in aggregate_log["evaluation_results"]
        if r["evaluation_result_id"].startswith("quality_scorer/aggregate")
        and r["score_details"]["score"] == 0.25
    )
    assert [r["evaluation_result_id"] for r in rows] == [mean_result] * 2


@metric
def score_mean() -> Metric:
    def compute(scores: list[SampleScore]) -> float:
        values = [float(cast(Any, s.score.value)["score"]) for s in scores]
        return sum(values) / len(values) if values else 0.0

    return compute


@scorer(metrics=[score_mean()])
def answered() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value={"score": 0.25, "is_answered": 1})

    return score


def test_eee_rows_with_an_unknown_field_are_reported(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    log = run_log(tmp_path, scorers=[answered()], samples=2)
    with caplog.at_level(logging.WARNING):
        files = write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    assert files.instances is None
    assert "'answered/score_mean'" in caplog.text
    assert "2 samples" in caplog.text


@scorer(metrics=[perplexity_per_seq()])
def perplexity() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1, metadata={"num_tokens": 4, "sum_log_probs": -4.0})

    return score


@pytest.mark.parametrize(
    "metrics,lower_is_better",
    [
        ([perplexity_per_seq()], [True]),
        # a group labelled as a perplexity metric is not one
        ([grouped(mean(), "subset")], [False, False]),
    ],
)
def test_eee_lower_is_better(
    tmp_path: pathlib.Path, metrics: list[Any], lower_is_better: list[bool]
) -> None:
    log = eval(
        Task(
            dataset=[
                Sample(
                    input="Say 1", target="1", metadata={"subset": "perplexity_per_seq"}
                )
            ],
            scorer=perplexity(),
            metrics=metrics,
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        display="none",
    )[0]
    aggregate_log, _ = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert [
        r["metric_config"]["lower_is_better"]
        for r in aggregate_log["evaluation_results"]
    ] == lower_is_better


def test_eee_lower_is_better_legacy_grouped(tmp_path: pathlib.Path) -> None:
    log = read_eval_log(
        eval(
            Task(
                dataset=[
                    Sample(
                        input="Say 1",
                        target="1",
                        metadata={"subset": "wiki"},
                    )
                ],
                scorer=perplexity(),
                metrics=[grouped(mean(), "subset")],
            ),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            display="none",
        )[0].location
    )
    assert log.results
    for eval_metric in log.results.scores[0].metrics.values():
        eval_metric.params["metric"]["name"] = "perplexity_per_seq"
    write_eval_log(log, log.location)
    aggregate_log, _ = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert [
        r["metric_config"]["lower_is_better"]
        for r in aggregate_log["evaluation_results"]
    ] == [True, True]


@pytest.mark.parametrize(
    "value,expected",
    [
        ("C", 1.0),
        ("I", 0.0),
        ("P", 0.5),
        ("N", 0.0),
        (True, 1.0),
        (False, 0.0),
        (3, 3.0),
        ("2.5", 2.5),
        ("abc", None),
        (float("nan"), None),
        ("inf", None),
        ([1], None),
        ({"a": 1}, None),
    ],
)
def test_eee_score_float(value: Any, expected: float | None) -> None:
    assert score_float(value) == expected


@pytest.mark.parametrize(
    "model,developer,expected",
    [
        ("openai/gpt-4o", None, ("openai/gpt-4o", "OpenAI")),
        ("openai/azure/gpt-4o", None, ("openai/gpt-4o", "OpenAI")),
        ("anthropic/bedrock/claude-x", None, ("anthropic/claude-x", "Anthropic")),
        ("google/vertex/gemini-x", None, ("google/gemini-x", "Google")),
        (
            "together/meta-llama/Llama-3.3-70B",
            None,
            ("meta-llama/Llama-3.3-70B", None),
        ),
        (
            "together/meta-llama/Llama-3.3-70B",
            "Meta",
            ("meta-llama/Llama-3.3-70B", None),
        ),
        (
            "openai-api/deepseek/deepseek-chat",
            "DeepSeek",
            ("deepseek/deepseek-chat", "DeepSeek"),
        ),
        (
            "openai-api-completions/deepseek/deepseek-chat",
            "DeepSeek",
            ("deepseek/deepseek-chat", "DeepSeek"),
        ),
        (
            "fireworks/accounts/fireworks/models/llama-v3p1",
            "Meta",
            ("meta/llama-v3p1", "Meta"),
        ),
        ("ollama/llama3:8b", "Meta", ("meta/llama3:8b", "Meta")),
    ],
)
def test_eee_model_identity(
    model: str, developer: str | None, expected: tuple[str, str | None]
) -> None:
    assert tuple(model_identity(model, developer)) == expected


def test_eee_flat_model_without_developer_raises() -> None:
    with pytest.raises(ValueError, match="--eee-model-developer"):
        model_identity("ollama/llama3:8b", None)


def test_eee_model_directory_replaces_colon(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path)
    log = read_eval_log(log.location)
    log.eval.model = "ollama/llama3:8b"
    write_eval_log(log, log.location)
    files = write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    assert "/data/task/mock/llama3_8b/" in files.aggregate
    aggregate, _ = read_files(files)
    assert aggregate["model_info"]["id"] == "mock/llama3:8b"


def test_eee_non_finite_primary_gives_no_result_but_keeps_its_stderr(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    log = run_log(
        tmp_path,
        scorers=[number([-math.inf])],
        samples=1,
        metrics=[mean(), stderr()],
    )
    with caplog.at_level(logging.WARNING):
        aggregate, _ = read_files(
            write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
        )
    assert [
        (r["evaluation_result_id"], r["score_details"]["score"])
        for r in aggregate["evaluation_results"]
    ] == [("number/stderr", 0.0)]
    assert "'number/mean' has value -inf" in caplog.text


def test_eee_entry_without_accuracy_or_mean_gives_uncertainty_results(
    tmp_path: pathlib.Path,
) -> None:
    log = read_eval_log(run_log(tmp_path).location)
    assert log.results
    del log.results.scores[0].metrics["accuracy"]
    write_eval_log(log, log.location)
    aggregate, _ = read_files(write_eee(log.location, str(tmp_path / "eee"), OPTIONS))
    assert [r["evaluation_result_id"] for r in aggregate["evaluation_results"]] == [
        "letter/stderr"
    ]


@scorer(metrics=[accuracy(), stderr(), stderr(cluster="n"), bootstrap_stderr()])
def letter_with_estimates() -> Any:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=CORRECT if state.output.completion == "1" else INCORRECT)

    return score


def test_eee_estimates_the_uncertainty_does_not_use_are_results(
    tmp_path: pathlib.Path,
) -> None:
    """Only the estimates attached to accuracy are left out as results."""
    log = run_log(tmp_path, scorers=[letter_with_estimates()], samples=4)
    assert log.results
    metrics = log.results.scores[0].metrics
    aggregate, _ = read_files(write_eee(log.location, str(tmp_path / "eee"), OPTIONS))
    results = {r["evaluation_result_id"]: r for r in aggregate["evaluation_results"]}
    assert list(results) == [
        "letter_with_estimates/accuracy",
        "letter_with_estimates/stderr2",
        "letter_with_estimates/bootstrap_stderr",
    ]
    # analytic before bootstrap
    assert results["letter_with_estimates/accuracy"]["score_details"][
        "uncertainty"
    ] == {"standard_error": {"value": metrics["stderr"].value, "method": "analytic"}}
    assert (
        results["letter_with_estimates/stderr2"]["score_details"]["score"]
        == metrics["stderr2"].value
    )


@pytest.mark.parametrize("first_finite", [True, False])
def test_eee_duplicate_result_ids_raise(
    tmp_path: pathlib.Path, first_finite: bool
) -> None:
    log = read_eval_log(run_log(tmp_path).location)
    assert log.results
    log.results.scores.append(log.results.scores[0].model_copy(deep=True))
    if not first_finite:
        log.results.scores[0].metrics["accuracy"].value = math.nan
    write_eval_log(log, log.location)
    with pytest.raises(ValueError, match="Duplicate"):
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)


def test_eee_without_instances(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    log = run_log(tmp_path)
    options = OPTIONS.model_copy(update={"instances": False})
    with caplog.at_level(logging.WARNING):
        files = write_eee(log.location, str(tmp_path / "eee"), options)
    assert files.instances is None
    aggregate, _ = read_files(files)
    assert "detailed_evaluation_results" not in aggregate
    assert "No EEE instance rows" not in caplog.text


def test_eee_skipped_rows_and_no_rows(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    log = read_eval_log(run_log(tmp_path).location)
    assert log.samples
    log.samples[0].scores = None
    write_eval_log(log, log.location)
    aggregate, rows = read_files(write_eee(log.location, str(tmp_path / "a"), OPTIONS))
    assert len(rows) == 1
    assert aggregate["detailed_evaluation_results"]["additional_details"] == {
        "skipped_rows": "1"
    }

    for sample in log.samples:
        sample.scores = None
    write_eval_log(log, log.location)
    with caplog.at_level(logging.WARNING):
        files = write_eee(log.location, str(tmp_path / "b"), OPTIONS)
    assert files.instances is None
    aggregate, _ = read_files(files)
    assert "detailed_evaluation_results" not in aggregate
    assert "No EEE instance rows" in caplog.text


@pytest.mark.parametrize("problem", ["error", "invalidated", "no_results"])
def test_eee_status(tmp_path: pathlib.Path, problem: str) -> None:
    log = read_eval_log(run_log(tmp_path).location)
    if problem == "error":
        log.status = "error"
    elif problem == "invalidated":
        log.invalidated = True
    else:
        log.results = None
    write_eval_log(log, log.location)
    with pytest.raises(ValueError, match="EEE converts only"):
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)


def test_eee_directory_skips_logs_it_does_not_convert(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    good = run_log(tmp_path)
    bad = read_eval_log(run_log(tmp_path).location)
    bad.status = "error"
    write_eval_log(bad, bad.location)
    with caplog.at_level(logging.WARNING):
        convert_eval_logs(str(tmp_path / "logs"), OPTIONS, str(tmp_path / "eee"))
    assert bad.location in caplog.text
    aggregates = list((tmp_path / "eee").glob("data/*/*/*/*.json"))
    assert len(aggregates) == 1
    assert good.eval.eval_id in aggregates[0].read_text()


def test_eee_overwrite(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path)
    out = str(tmp_path / "eee")
    first = write_eee(log.location, out, OPTIONS)
    with pytest.raises(FileExistsError):
        write_eee(log.location, out, OPTIONS)
    assert write_eee(log.location, out, OPTIONS, overwrite=True) == first


@pytest.mark.parametrize(
    "second", [{"instances": False}, {"organization_name": "Other Org"}]
)
@pytest.mark.parametrize("overwrite", [False, True])
def test_eee_aggregate_only_refuses_beside_a_samples_file(
    tmp_path: pathlib.Path, second: dict[str, Any], overwrite: bool
) -> None:
    log = read_eval_log(run_log(tmp_path).location)
    out = str(tmp_path / "eee")
    first = write_eee(log.location, out, OPTIONS)
    assert first.instances
    aggregate_before = pathlib.Path(first.aggregate).read_text()
    if "instances" not in second:
        # a reconversion that gives no rows
        for sample in log.samples or []:
            sample.scores = None
        write_eval_log(log, log.location)
    with pytest.raises(
        FileExistsError,
        match="choose a fresh output" if overwrite else "already exists",
    ):
        write_eee(
            log.location,
            out,
            OPTIONS.model_copy(update=second),
            overwrite=overwrite,
        )
    assert pathlib.Path(first.aggregate).read_text() == aggregate_before


def test_eee_convert_refuses_stream_and_attachments(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path)
    with pytest.raises(ValueError, match="do not apply"):
        convert_eval_logs(log.location, OPTIONS, str(tmp_path / "eee"), stream=True)
    with pytest.raises(ValueError, match="do not apply"):
        convert_eval_logs(
            log.location, OPTIONS, str(tmp_path / "eee"), resolve_attachments=True
        )


def _sample(messages: list[Any], score: Score, **kwargs: Any) -> EvalSample:
    return EvalSample(
        id=1,
        epoch=1,
        input="question",
        target="42",
        messages=messages,
        output=ModelOutput.from_message(messages[-1])
        if isinstance(messages[-1], ChatMessageAssistant)
        else ModelOutput(),
        scores={"s": score},
        **kwargs,
    )


def _rows(sample: EvalSample, log: EvalLog) -> list[dict[str, Any]]:
    from inspect_ai.log._formats._eee_mapping import evaluation_results

    results = evaluation_results(log, "task")
    return [
        row.model_dump(mode="json", exclude_none=True)
        for row in instance_rows(sample, results, "e", "m/m", "task")
    ]


def _log_with_scorer(tmp_path: pathlib.Path) -> EvalLog:
    log = read_eval_log(run_log(tmp_path).location)
    assert log.results
    log.results.scores[0].scorer = "s"
    log.results.scores[0].name = "s"
    return log


def test_eee_rows_for_agentic_sample(tmp_path: pathlib.Path) -> None:
    log = _log_with_scorer(tmp_path)
    messages = [
        ChatMessageUser(content="question"),
        ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning="thinking"),
                ContentText(text="calling"),
            ],
            tool_calls=[ToolCall(id="c1", function="f", arguments={"x": 1, "y": "s"})],
        ),
        ChatMessageTool(content="result", tool_call_id="c1", function="f"),
        ChatMessageAssistant(content="the answer is 42"),
        ChatMessageAssistant(content="done"),
    ]
    sample = _sample(
        messages,
        Score(value=1, answer="42"),
        error=EvalError(message="boom", traceback="", traceback_ansi=""),
    )
    [row] = _rows(sample, log)
    assert row["interaction_type"] == "agentic"
    assert "output" not in row
    assert row["messages"][1] == {
        "turn_idx": 1,
        "role": "assistant",
        "content": "calling",
        "reasoning_trace": "thinking",
        "tool_calls": [{"id": "c1", "name": "f", "arguments": {"x": "1", "y": "s"}}],
    }
    assert row["messages"][2]["tool_call_id"] == ["c1"]
    assert row["answer_attribution"] == [
        {
            "turn_idx": 3,
            "source": "messages[3].content",
            "extracted_value": "42",
            "extraction_method": "s",
            "is_terminal": True,
        }
    ]
    assert row["error"] == "boom"


def test_eee_tool_error_gives_its_message(tmp_path: pathlib.Path) -> None:
    """A tool that raised `ToolError` has no text: its error is what the model saw."""
    log = _log_with_scorer(tmp_path)
    messages = [
        ChatMessageUser(content="question"),
        ChatMessageAssistant(
            content="", tool_calls=[ToolCall(id="c1", function="f", arguments={})]
        ),
        ChatMessageTool(
            content="",
            tool_call_id="c1",
            function="f",
            error=ToolCallError("unknown", "File not found"),
        ),
        ChatMessageAssistant(content="the answer is 42"),
    ]
    [row] = _rows(_sample(messages, Score(value=1, answer="42")), log)
    assert row["messages"][2]["content"] == "File not found"


def test_eee_rows_for_multi_turn_sample(tmp_path: pathlib.Path) -> None:
    log = _log_with_scorer(tmp_path)
    messages = [
        ChatMessageUser(content="question"),
        ChatMessageAssistant(content="one"),
        ChatMessageUser(content="again"),
        ChatMessageAssistant(content="two"),
    ]
    [row] = _rows(_sample(messages, Score(value=1, answer="absent")), log)
    assert row["interaction_type"] == "multi_turn"
    assert len(row["messages"]) == 4
    assert row["answer_attribution"] == []


def test_eee_single_turn_reasoning(tmp_path: pathlib.Path) -> None:
    log = _log_with_scorer(tmp_path)
    messages = [
        ChatMessageUser(content="question"),
        ChatMessageAssistant(
            content=[
                ContentReasoning(reasoning="sig", summary="readable", redacted=True),
                ContentText(text="42"),
            ]
        ),
    ]
    [row] = _rows(_sample(messages, Score(value=1)), log)
    assert row["output"] == {"raw": ["42"], "reasoning_trace": ["readable"]}


def test_eee_cli(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        convert_command,
        [log.location, "--to", "eee", "--output-dir", str(tmp_path / "eee")],
    )
    assert result.exit_code != 0
    assert "--eee-organization" in result.output

    result = runner.invoke(
        convert_command,
        [
            log.location,
            "--to",
            "atif",
            "--output-dir",
            str(tmp_path / "atif"),
            "--eee-organization",
            "Acme",
        ],
    )
    assert result.exit_code != 0
    assert "apply only to the eee target" in result.output

    result = runner.invoke(
        convert_command,
        [
            log.location,
            "--to",
            "eee",
            "--output-dir",
            str(tmp_path / "eee"),
            "--eee-organization",
            "Acme",
            "--eee-relationship",
            "first_party",
            "--eee-model-developer",
            "Mock",
            "--eee-no-instances",
        ],
    )
    assert result.exit_code == 0, result.output
    [aggregate_file] = (tmp_path / "eee").glob("data/*/*/*/*")
    aggregate = json.loads(aggregate_file.read_text())
    assert aggregate["source_metadata"]["evaluator_relationship"] == "first_party"
    assert "detailed_evaluation_results" not in aggregate


def test_eee_includes_scorer(tmp_path: pathlib.Path) -> None:
    log = run_log(tmp_path, scorers=[includes()])
    aggregate, rows = read_files(
        write_eee(log.location, str(tmp_path / "eee"), OPTIONS)
    )
    assert aggregate["evaluation_results"][0]["evaluation_result_id"] == (
        "includes/accuracy"
    )
    assert [r["evaluation"]["is_correct"] for r in rows] == [True, False]
