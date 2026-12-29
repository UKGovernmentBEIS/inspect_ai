import json
from pathlib import Path

import pytest

from inspect_ai import Task, eval, score
from inspect_ai.dataset import Sample
from inspect_ai.log import (
    EffectiveEpochReducer,
    EvalLog,
    EvalSampleReductions,
    EvalSampleScore,
    effective_epoch_reducer,
    headline_metric,
    read_eval_log,
    write_eval_log,
)
from inspect_ai.scorer import (
    Metric,
    SampleScore,
    Score,
    Scorer,
    Target,
    aggregate,
    frequency,
    grouped,
    mean,
    metric,
    precomputed_scores,
    scorer,
)
from inspect_ai.solver import Generate, Solver, TaskState, solver


def _score(
    tmp_path: Path,
    metrics: list[Metric],
    reducers: list[str] | None = None,
    epochs: int = 5,
) -> EvalLog:
    task = Task(dataset=[Sample(id="a", input="x")], epochs=epochs)
    log = eval(task, model="mockllm/model")[0]
    path = tmp_path / "scores.json"
    path.write_text(
        json.dumps(
            [{"id": "a", "epoch": i, "value": i % 2} for i in range(1, epochs + 1)]
        )
    )
    scorer = precomputed_scores(str(path), metrics=[*metrics], on_missing="error")
    if reducers is None:
        return score(log, scorer)
    return score(log, scorer, epochs_reducer=reducers)


@pytest.mark.parametrize(
    "reducers,stored,expected",
    [
        (None, None, EffectiveEpochReducer("reduced", 5, "mean")),
        ([], None, EffectiveEpochReducer("unreduced", 5)),
        (["mean"], "mean", EffectiveEpochReducer("reduced", 5, "mean")),
    ],
)
def test_headline_round_trip(
    tmp_path: Path,
    reducers: list[str] | None,
    stored: str | None,
    expected: EffectiveEpochReducer,
) -> None:
    log = _score(tmp_path, [mean()], reducers)
    for suffix in ("eval", "json"):
        path = tmp_path / f"result.{suffix}"
        write_eval_log(log, path)
        header = read_eval_log(path, header_only=True)
        headline = headline_metric(header)
        assert headline and headline.score.reducer == stored
        assert header.eval.config.epochs_reducer == reducers
        before = header.model_dump_json()
        assert effective_epoch_reducer(header, headline.score) == expected
        assert header.model_dump_json() == before


@pytest.mark.parametrize(
    "metrics,reducers,expected",
    [
        ([frequency()], None, [None]),
        ([frequency()], ["max"], [None]),
        ([mean(), frequency()], None, ["mean", None]),
        ([mean(), frequency()], [], [None]),
        ([mean(), frequency()], ["mean", "max"], ["mean", "max", None]),
        ([mean()], ["pass_at_2"], ["pass_at_2"]),
    ],
)
def test_reduction_per_result(
    tmp_path: Path,
    metrics: list[Metric],
    reducers: list[str] | None,
    expected: list[str | None],
) -> None:
    log = _score(tmp_path, metrics, reducers)
    for suffix in ("eval", "json"):
        path = tmp_path / f"result.{suffix}"
        write_eval_log(log, path)
        header = read_eval_log(path, header_only=True)
        assert header.results
        assert [
            effective_epoch_reducer(header, row) for row in header.results.scores
        ] == [
            EffectiveEpochReducer("reduced", 5, name)
            if name
            else EffectiveEpochReducer("unreduced", 5)
            for name in expected
        ]


@pytest.mark.parametrize("by_group", [False, True])
def test_wrapped_metric_needs_reduction_evidence(
    tmp_path: Path, by_group: bool
) -> None:
    path = tmp_path / "scores.json"
    path.write_text('[{"id":"a","epoch":1,"value":{"k":1.0}}]')
    task = Task(dataset=[Sample(id="a", input="x", metadata={"category": "test"})])
    log = eval(task, model="mockllm/model", score=False)[0]
    wrapped = aggregate("k", frequency())
    if by_group:
        wrapped = grouped(wrapped, "category")
    scored = score(log, precomputed_scores(str(path), metrics=[wrapped]))
    target = tmp_path / "result.json"
    write_eval_log(scored, target)
    header = read_eval_log(target, header_only=True)
    assert header.results and header.reductions is None
    row = header.results.scores[0]
    assert effective_epoch_reducer(header, row) == EffectiveEpochReducer("unknown", 1)

    header.reductions = []
    assert effective_epoch_reducer(header, row) == EffectiveEpochReducer("unreduced", 1)
    header.reductions = [
        EvalSampleReductions(
            scorer=row.scorer,
            samples=[EvalSampleScore(sample_id="a", value={"k": 1.0})],
        )
    ]
    assert effective_epoch_reducer(header, row) == EffectiveEpochReducer(
        "reduced", 1, "mean"
    )


@pytest.mark.parametrize("raw", [False, True])
def test_custom_metric_without_sibling(tmp_path: Path, raw: bool) -> None:
    @metric(name="epoch_test_metric", scores="unreduced" if raw else "auto")
    def custom() -> Metric:
        def compute(scores: list[SampleScore]) -> float:
            return float(len(scores))

        return compute

    log = _score(tmp_path, [custom()], epochs=1)
    path = tmp_path / "result.json"
    write_eval_log(log, path)
    header = read_eval_log(path, header_only=True)
    assert header.reductions is None
    assert header.results and len(header.results.scores) == 1
    row = header.results.scores[0]
    assert row.reducer is None
    assert effective_epoch_reducer(header, row) == EffectiveEpochReducer("unknown", 1)

    full = read_eval_log(path)
    assert full.results
    expected = (
        EffectiveEpochReducer("unreduced", 1)
        if raw
        else EffectiveEpochReducer("reduced", 1, "mean")
    )
    assert effective_epoch_reducer(full, full.results.scores[0]) == expected


@pytest.mark.parametrize("suffix", ["eval", "json"])
@pytest.mark.parametrize("header_only", [True, False])
def test_legacy_unnamed_mean(suffix: str, header_only: bool) -> None:
    path = Path(__file__).parent / "test_eval_log" / f"log_read_sample.{suffix}"
    log = read_eval_log(path, header_only=header_only)
    assert log.results and log.eval.config.epochs_reducer == ["mean"]
    row = log.results.scores[0]
    assert row.reducer is None
    assert effective_epoch_reducer(log, row) == EffectiveEpochReducer(
        "reduced", 1, "mean"
    )


def test_partial_reductions(tmp_path: Path) -> None:
    log = _score(tmp_path, [mean()])
    assert log.results and log.reductions
    row = log.results.scores[0]
    log.reductions[0].scorer = "another"
    assert effective_epoch_reducer(log, row) == EffectiveEpochReducer(
        "reduced", 5, "mean"
    )
    log.eval.scorers = None
    assert effective_epoch_reducer(log, row) == EffectiveEpochReducer("unknown", 5)


@pytest.mark.parametrize(
    "epochs,named,reverse",
    [(1, False, False), (5, False, False), (5, False, True), (5, True, False)],
)
def test_two_appends_after_unscored_eval(
    tmp_path: Path, epochs: int, named: bool, reverse: bool
) -> None:
    path = tmp_path / "scores.json"
    path.write_text(
        json.dumps(
            [{"id": "a", "epoch": i, "value": i % 2} for i in range(1, epochs + 1)]
        )
    )
    reduced = precomputed_scores(str(path), metrics=[mean()])
    raw = precomputed_scores(str(path), metrics=[frequency()])
    task = Task(
        dataset=[Sample(id="a", input="x")],
        epochs=epochs,
        scorer=raw if reverse else reduced,
    )
    log = eval(task, model="mockllm/model", score=False)[0]
    first, second = (reduced, raw) if reverse else (raw, reduced)
    log = score(log, {"a": first} if named else first)
    log = score(log, {"b": second} if named else second)
    expected = [
        EffectiveEpochReducer("unreduced", epochs),
        EffectiveEpochReducer("reduced", epochs, "mean"),
    ]
    if reverse:
        expected.reverse()
    for suffix in ("eval", "json"):
        target = tmp_path / f"result.{suffix}"
        write_eval_log(log, target)
        for header_only in (True, False):
            result = read_eval_log(target, header_only=header_only)
            assert result.results
            before = result.model_dump_json()
            assert [
                effective_epoch_reducer(result, row) for row in result.results.scores
            ] == expected
            assert result.model_dump_json() == before


@pytest.mark.parametrize("override", [False, True])
def test_ambiguous_scorer_after_append(tmp_path: Path, override: bool) -> None:
    path = tmp_path / "scores.json"
    path.write_text('[{"id":"a","epoch":1,"value":1}]')
    task = Task(
        dataset=[Sample(id="a", input="x")],
        scorer=precomputed_scores(str(path), metrics=[mean()]),
    )
    log = eval(task, model="mockllm/model", score=False)[0]
    if override:
        scored = score(
            log, precomputed_scores(str(path), metrics=[mean()]), metrics=[frequency()]
        )
    else:
        scored = score(log, precomputed_scores(str(path), metrics=[frequency()]))
    assert scored.reductions == []
    target = tmp_path / "result.json"
    write_eval_log(scored, target)
    header = read_eval_log(target, header_only=True)
    assert header.results and header.eval.scorers
    row = header.results.scores[0]
    planned, applied = header.eval.scorers
    assert applied.options == row.params
    assert (planned.options == row.params) == override
    if not override:
        assert effective_epoch_reducer(header, row) == EffectiveEpochReducer(
            "unreduced", 1
        )
        row.params = {}
    assert effective_epoch_reducer(header, row) == EffectiveEpochReducer("unknown", 1)
    if override:
        applied.options = {"scores": str(path)}
        assert effective_epoch_reducer(header, row) == EffectiveEpochReducer(
            "unknown", 1
        )


@solver
def _supply_score(key: str) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        state.scores = {key: Score(value=1)}
        return state

    return solve


def test_reused_name_after_solver_score(tmp_path: Path) -> None:
    task = Task(
        dataset=[Sample(id="a", input="x")],
        solver=_supply_score("precomputed_scores"),
    )
    log = eval(task, model="mockllm/model", score=False)[0]
    path = tmp_path / "scores.json"
    path.write_text("[]")
    first = score(log, precomputed_scores(str(path)), metrics={"k": [frequency()]})
    path.write_text('[{"id":"a","epoch":1,"value":1}]')
    second = score(first, precomputed_scores(str(path)), metrics=[mean()])
    target = tmp_path / "result.eval"
    write_eval_log(second, target)
    header = read_eval_log(target, header_only=True)
    assert header.results
    _, raw, reduced = header.results.scores
    assert raw.name == "k" and raw.scorer == reduced.scorer
    assert effective_epoch_reducer(header, raw) == EffectiveEpochReducer("unknown", 1)


def test_solver_score_shadows_planned_scorer(tmp_path: Path) -> None:
    @scorer(metrics=[frequency()])
    def planned_frequency() -> Scorer:
        async def run(state: TaskState, target: Target) -> Score:
            raise AssertionError("The planned scorer should not run")

        return run

    task = Task(
        dataset=[Sample(id="a", input="x")],
        solver=_supply_score("solver_total"),
        scorer={"solver_total": planned_frequency()},
    )
    log = eval(task, model="mockllm/model", score=False)[0]
    target = tmp_path / "result.json"
    write_eval_log(log, target)
    header = read_eval_log(target, header_only=True)
    assert header.results
    row = header.results.scores[0]
    assert set(row.metrics) == {"accuracy", "stderr"}
    assert effective_epoch_reducer(header, row) == EffectiveEpochReducer("unknown", 1)
    row.metrics = {}
    assert effective_epoch_reducer(header, row) == EffectiveEpochReducer("unknown", 1)
    full = read_eval_log(target)
    assert full.results and full.reductions
    assert effective_epoch_reducer(
        full, full.results.scores[0]
    ) == EffectiveEpochReducer("reduced", 1, "mean")


def test_conflicting_reduction_records(tmp_path: Path) -> None:
    reduced = _score(tmp_path, [mean()])
    raw = _score(tmp_path, [frequency()])
    reduced.reductions, raw.reductions = raw.reductions, reduced.reductions
    for log in (reduced, raw):
        assert log.results
        assert effective_epoch_reducer(
            log, log.results.scores[0]
        ) == EffectiveEpochReducer("unknown", 5)


@pytest.mark.parametrize("keyed", [True, False])
def test_reused_scorer_name(tmp_path: Path, keyed: bool) -> None:
    log = _score(tmp_path, [mean()], epochs=1)
    empty = tmp_path / "empty.json"
    empty.write_text("[]")
    first = score(
        log,
        precomputed_scores(str(empty), metrics={"k": [mean()]} if keyed else [mean()]),
        action="overwrite",
    )
    second = score(
        first, precomputed_scores(str(tmp_path / "scores.json"), metrics=[frequency()])
    )
    path = tmp_path / "result.eval"
    write_eval_log(second, path)
    header = read_eval_log(path, header_only=True)
    assert header.results
    a, b = header.results.scores
    assert a.scorer == b.scorer
    assert (a.name != b.name) == keyed
    for row in (a, b):
        assert effective_epoch_reducer(header, row) == EffectiveEpochReducer(
            "unknown", 1
        )


def test_reader_registry_cannot_override_mean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inspect_ai._util.registry import _registry, registry_key

    log = _score(tmp_path, [mean()])
    path = tmp_path / "result.json"
    write_eval_log(log, path)
    header = read_eval_log(path, header_only=True)
    assert header.results
    monkeypatch.setitem(
        _registry, registry_key("metric", "inspect_ai/mean"), frequency()
    )
    assert effective_epoch_reducer(
        header, header.results.scores[0]
    ) == EffectiveEpochReducer("reduced", 5, "mean")
