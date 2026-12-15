import os
import shutil
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import ValidationError
from test_helpers.buffer import simulate_crashed_buffer_db

from inspect_ai import Task, TaskSource, eval, eval_set, task
from inspect_ai._eval.eval_set_manifest import (
    EVAL_SET_CAPTURE_VERSION,
    INSPECT_EVAL_SET_CAPTURE,
    EvalSetCapture,
    EvalSetCaptureTask,
    samples_for_limit,
    task_args_hash,
)
from inspect_ai._eval.evalset import TASK_IDENTIFIER_VERSION
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import local_path
from inspect_ai._util.json import to_json_str_safe
from inspect_ai.dataset import Sample
from inspect_ai.event import SampleInitEvent
from inspect_ai.log import read_eval_log, write_eval_log
from inspect_ai.log._log import EvalSampleSummary
from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
from inspect_ai.log._recorders.eval import LogStart
from inspect_ai.log._recorders.types import SampleEvent
from inspect_ai.scorer import Score, exact
from inspect_ai.solver import generate


@task
def capture_task_one(difficulty: str = "easy") -> Task:
    return Task(
        dataset=[
            Sample(input="1+1", target="2"),
            Sample(input="2+2", target="4"),
            Sample(input="3+3", target="6"),
        ],
        solver=[generate()],
        scorer=exact(),
    )


@task
def capture_task_two() -> Task:
    return Task(
        dataset=[Sample(input="hello", target="hello")],
        solver=[generate()],
        scorer=exact(),
        epochs=3,
    )


def capture_eval_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **kwargs: object
) -> EvalSetCapture:
    manifest_path = tmp_path / "capture" / "manifest.json"
    manifest_path.parent.mkdir()
    log_dir = tmp_path / "logs"
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    with pytest.raises(SystemExit) as exc_info:
        eval_set(
            tasks=[capture_task_one(difficulty="hard"), capture_task_two()],
            model=["mockllm/model", "mockllm/model2"],
            log_dir=str(log_dir),
            display="plain",
            **kwargs,  # type: ignore[arg-type]
        )
    assert exc_info.value.code == 0
    assert not log_dir.exists()
    return EvalSetCapture.model_validate_json(manifest_path.read_bytes())


def test_eval_set_capture_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capture = capture_eval_set(monkeypatch, tmp_path, eval_set_id="capture-test")

    assert capture.version == EVAL_SET_CAPTURE_VERSION
    assert capture.identifier_version == TASK_IDENTIFIER_VERSION
    assert capture.eval_set_id == "capture-test"
    assert capture.options["log_dir"] == str(tmp_path / "logs")
    # effective value (default 10), not the raw None parameter
    assert capture.options["retry_attempts"] == 10
    # unset means the definition expressed no preference, which is different
    # from asking for whatever the runner's default happens to be
    assert capture.options["max_samples"] is None

    # two tasks crossed over two models
    assert len(capture.tasks) == 4
    assert {t.name for t in capture.tasks} == {"capture_task_one", "capture_task_two"}
    assert {t.model for t in capture.tasks} == {"mockllm/model", "mockllm/model2"}

    # identifiers are unique and match the documented format
    identifiers = [t.identifier for t in capture.tasks]
    assert len(set(identifiers)) == 4
    for t in capture.tasks:
        assert t.identifier.startswith(f"{t.file}@{t.name}#{t.args_hash}/{t.model}/")

    task_one = next(t for t in capture.tasks if t.name == "capture_task_one")
    assert task_one.args == {"difficulty": "hard"}
    assert task_one.args_full == {"difficulty": "hard"}
    assert task_one.args_hash == task_args_hash({"difficulty": "hard"})
    assert task_one.samples == 3
    assert task_one.epochs == 1
    assert task_one.solver == "generate"

    # task-level epochs apply when eval-set level epochs are not specified
    task_two = next(t for t in capture.tasks if t.name == "capture_task_two")
    assert task_two.samples == 1
    assert task_two.epochs == 3


def test_eval_set_capture_limit_and_epochs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capture = capture_eval_set(monkeypatch, tmp_path, limit=2, epochs=5)

    task_one = next(t for t in capture.tasks if t.name == "capture_task_one")
    assert task_one.samples == 2
    assert task_one.epochs == 5

    # eval-set level epochs override task-level epochs
    task_two = next(t for t in capture.tasks if t.name == "capture_task_two")
    assert task_two.samples == 1
    assert task_two.epochs == 5

    assert capture.options["limit"] == [2] or capture.options["limit"] == 2
    assert capture.options["epochs"] == 5


def test_eval_set_capture_max_samples(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a runner sets max_samples per worker through the selection document, so
    # it needs to see what the definition asked for or it will silently
    # override an explicit value with its own default
    capture = capture_eval_set(monkeypatch, tmp_path, max_samples=25)

    assert capture.options["max_samples"] == 25


def test_eval_set_capture_incomplete_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a `completion="definition"` worker refuses "error", so a runner needs to
    # see it before it starts workers
    capture = capture_eval_set(monkeypatch, tmp_path, incomplete_action="error")

    assert capture.options["incomplete_action"] == "error"


def test_eval_set_capture_model_roles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capture = capture_eval_set(
        monkeypatch, tmp_path, model_roles={"grader": "mockllm/grader"}
    )
    assert all(
        task.model_roles == {"grader": "mockllm/grader"} for task in capture.tasks
    )


def test_eval_set_capture_model_roles_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    capture = capture_eval_set(
        monkeypatch,
        tmp_path,
        model_roles={"grader": ["mockllm/grader_a", "mockllm/grader_b"]},
    )
    assert all(
        task.model_roles == {"grader": "mockllm/grader_a,mockllm/grader_b"}
        for task in capture.tasks
    )


def test_eval_set_capture_adhoc_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ad-hoc (non-@task) tasks capture with no registry name or full args."""
    manifest_path = tmp_path / "manifest.json"
    log_dir = tmp_path / "logs"
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    adhoc = Task(
        dataset=[Sample(input="1+1", target="2")],
        solver=[generate()],
        scorer=exact(),
        name="adhoc_task",
    )
    with pytest.raises(SystemExit):
        eval_set(
            tasks=[adhoc],
            model="mockllm/model",
            log_dir=str(log_dir),
            display="plain",
        )
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    task = capture.tasks[0]
    assert task.name == "adhoc_task"
    assert task.registry_name is None
    assert task.args == {}
    assert task.args_full is None
    assert task.identifier


def test_eval_set_capture_task_source_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(tmp_path / "manifest.json"))
    with pytest.raises(PrerequisiteError, match="TaskSource"):
        eval_set(
            tasks=TaskSource(),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            display="plain",
        )


def test_eval_set_capture_subprocess_protocol(tmp_path: Path) -> None:
    """Full protocol: a definition script under capture writes the manifest and exits before any code after the eval_set() call runs."""
    script = tmp_path / "evalset.py"
    script.write_text(
        textwrap.dedent(
            """
            from pathlib import Path

            from inspect_ai import Task, eval_set, task
            from inspect_ai.dataset import Sample
            from inspect_ai.scorer import exact
            from inspect_ai.solver import generate


            @task
            def subprocess_task() -> Task:
                return Task(
                    dataset=[Sample(input="1+1", target="2")],
                    solver=[generate()],
                    scorer=exact(),
                )


            eval_set(
                tasks=[subprocess_task()],
                model="mockllm/model",
                log_dir="logs",
            )

            Path("sentinel.txt").write_text("ran past eval_set")
            """
        )
    )
    manifest_path = tmp_path / "manifest.json"
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        env={
            **os.environ,
            INSPECT_EVAL_SET_CAPTURE: str(manifest_path),
            "INSPECT_DISPLAY": "plain",
        },
    )
    assert result.returncode == 0, result.stderr
    assert manifest_path.exists()
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    assert len(capture.tasks) == 1
    assert capture.tasks[0].name == "subprocess_task"
    # code after eval_set() never ran and log_dir was never created
    assert not (tmp_path / "sentinel.txt").exists()
    assert not (tmp_path / "logs").exists()


def run_eval_set(log_dir: Path, tasks: list[Task], **kwargs: Any) -> list[str]:
    """Run an eval set for real, returning its logs' locations as a log listing names them."""
    _, logs = eval_set(
        tasks=tasks,
        model="mockllm/model",
        log_dir=str(log_dir),
        retry_attempts=0,
        display="plain",
        **kwargs,
    )
    return [Path(log.location).as_uri() for log in logs]


def log_dir_state(log_dir: Path) -> list[tuple[Path, int, int]] | None:
    """Every path under a log directory with its mtime and size, or `None` if it doesn't exist."""
    if not log_dir.exists():
        return None
    return sorted(
        (path, path.stat().st_mtime_ns, path.stat().st_size)
        for path in log_dir.rglob("*")
    )


def capture_logs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    log_dir: Path,
    tasks: list[Task],
    **kwargs: Any,
) -> dict[str, EvalSetCaptureTask]:
    """Capture an eval set over an existing log directory, by task name."""
    manifest_path = tmp_path / "manifest.json"
    before = log_dir_state(log_dir)
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    with pytest.raises(SystemExit) as exc_info:
        eval_set(
            tasks=tasks,
            model="mockllm/model",
            log_dir=str(log_dir),
            display="plain",
            **kwargs,
        )
    monkeypatch.delenv(INSPECT_EVAL_SET_CAPTURE)
    assert exc_info.value.code == 0
    # capture reads the log directory and never writes to it
    assert log_dir_state(log_dir) == before
    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    return {t.name: t for t in capture.tasks}


def eval_set_verdict(
    log_dir: Path, tasks: list[Task], **kwargs: Any
) -> tuple[str | None, bool | None]:
    """What `eval_set()` does with a copy of a one-task log directory, as capture would report it.

    The name of the log it keeps and `True` when it runs nothing, the name of
    the log it resumes and `False`, or `(None, None)` when it runs the task fresh.
    """
    stock_dir = log_dir.with_name(f"{log_dir.name}-stock")
    shutil.copytree(log_dir, stock_dir)
    by_task_id = {
        read_eval_log(str(path), header_only=True).eval.task_id: path.name
        for path in stock_dir.glob("*.eval")
    }
    _, logs = eval_set(
        tasks=tasks,
        model="mockllm/model",
        log_dir=str(stock_dir),
        retry_attempts=0,
        display="plain",
        **kwargs,
    )
    ran = [log for log in logs if Path(log.location).name not in by_task_id.values()]
    if not ran:
        [kept] = logs
        return Path(kept.location).name, True
    [run] = ran
    resumed = by_task_id.get(run.eval.task_id)
    return (resumed, False) if resumed else (None, None)


def test_eval_set_capture_verdict_ignores_other_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a log of a task outside the eval set is neither refused nor matched
    log_dir = tmp_path / "logs"
    run_eval_set(log_dir, [capture_task_one(difficulty="easy")])

    tasks = capture_logs(
        monkeypatch, tmp_path, log_dir, [capture_task_one(difficulty="hard")]
    )

    assert tasks["capture_task_one"].log is None
    assert tasks["capture_task_one"].complete is None


def test_eval_set_capture_verdict_ignores_shard_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a shard log is skipped where eval_set() refuses the directory, so capture
    # reports the task as it would without the shard
    log_dir = tmp_path / "logs"
    [first] = run_eval_set(log_dir, [capture_task_one()])
    without_shard = capture_logs(monkeypatch, tmp_path, log_dir, [capture_task_one()])
    # a newer run of the task, which capture would otherwise choose
    [other] = run_eval_set(tmp_path / "other", [capture_task_one()])
    shard = log_dir / f"{Path(local_path(first)).stem}.shards" / "0"
    shard.mkdir(parents=True)
    shutil.copy(local_path(other), shard)
    stock_dir = tmp_path / "stock"
    shutil.copytree(log_dir, stock_dir)
    with pytest.raises(PrerequisiteError, match="holds shards"):
        run_eval_set(stock_dir, [capture_task_one()])

    tasks = capture_logs(monkeypatch, tmp_path, log_dir, [capture_task_one()])

    assert tasks == without_shard


def test_eval_set_capture_verdict_newest_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # the second run resumes the first (same task id) and both logs are kept;
    # capture must not clean up the older one
    log_dir = tmp_path / "logs"
    run_eval_set(log_dir, [capture_task_one()], limit=1, retry_cleanup=False)
    [full] = run_eval_set(log_dir, [capture_task_one()], limit=2, retry_cleanup=False)
    assert len(list(log_dir.glob("*.eval"))) == 2

    tasks = capture_logs(monkeypatch, tmp_path, log_dir, [capture_task_one()], limit=2)

    assert tasks["capture_task_one"].log == full
    assert tasks["capture_task_one"].complete is True


@pytest.mark.parametrize(
    "first_run,second_run,second_status,chosen",
    [
        # only the older run was recorded for the requested limit
        pytest.param(
            {"limit": 2}, {"limit": 1}, "success", "first", id="requested-limit"
        ),
        pytest.param({"limit": 2}, {"limit": 2}, "error", "second", id="newest"),
        # under a limit, a log of another shuffle holds other samples
        pytest.param(
            {"limit": 2, "sample_shuffle": 1},
            {"limit": 2, "sample_shuffle": 2},
            "error",
            "first",
            id="current-shuffle",
        ),
    ],
)
def test_eval_set_capture_verdict_logs_of_two_runs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    first_run: dict[str, Any],
    second_run: dict[str, Any],
    second_status: Literal["success", "error"],
    chosen: Literal["first", "second"],
) -> None:
    # two runs of one task that did not resume each other (two task ids); the
    # second is newer. eval_set uses one of them, and capture reports that one
    log_dir = tmp_path / "logs"
    [first] = run_eval_set(log_dir, [capture_task_one()], **first_run)
    [other] = run_eval_set(tmp_path / "other", [capture_task_one()], **second_run)
    second_log = read_eval_log(other)
    second_log.status = second_status
    second = log_dir / Path(local_path(other)).name
    write_eval_log(second_log, location=str(second))
    location = Path(local_path(first)) if chosen == "first" else second
    complete = chosen == "first" or second_status == "success"

    assert eval_set_verdict(log_dir, [capture_task_one()], **first_run) == (
        location.name,
        complete,
    )

    tasks = capture_logs(
        monkeypatch, tmp_path, log_dir, [capture_task_one()], **first_run
    )

    assert tasks["capture_task_one"].log == location.as_uri()
    assert tasks["capture_task_one"].complete is complete


def test_eval_set_capture_verdict_default_log_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # a definition that names no log_dir is recorded as naming none, while the
    # verdicts come from the directory eval_set() would use
    log_dir = tmp_path / "logs"
    [location] = run_eval_set(log_dir, [capture_task_one()])
    manifest_path = tmp_path / "manifest.json"
    monkeypatch.setenv("INSPECT_LOG_DIR", str(log_dir))
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest_path))
    with pytest.raises(SystemExit):
        eval_set(tasks=[capture_task_one()], model="mockllm/model", display="plain")

    capture = EvalSetCapture.model_validate_json(manifest_path.read_bytes())
    assert capture.options["log_dir"] is None
    assert capture.tasks[0].log == location
    assert capture.tasks[0].complete is True


def crash_log(task: Task, log_dir: Path) -> SampleBufferDatabase:
    """Leave a crashed (`started`) log of a two-sample `task` in `log_dir`.

    Sample 1 completed and sample 2 was in progress at the crash, both only in
    the sample buffer, which the caller cleans up.
    """
    started_log = eval(
        task, model="mockllm/model", log_dir=str(log_dir), run_samples=False
    )[0]
    with zipfile.ZipFile(local_path(started_log.location), "w") as zf:
        zf.writestr(
            "_journal/start.json",
            to_json_str_safe(
                LogStart(
                    version=started_log.version,
                    eval=started_log.eval,
                    plan=started_log.plan,
                )
            ),
        )
    buffer = SampleBufferDatabase(started_log.location)
    now = "2026-01-01T00:00:00+00:00"
    completed = EvalSampleSummary(
        id=1,
        epoch=1,
        input="Say hello",
        target="hello",
        scores={"accuracy": Score(value="C", answer="hello")},
        started_at=now,
        completed_at=now,
    )
    in_progress = EvalSampleSummary(
        id=2, epoch=1, input="Say hello", target="hello", started_at=now
    )
    for summary in (completed, in_progress):
        buffer.start_sample(summary)
        buffer.log_events(
            [
                SampleEvent(
                    id=summary.id,
                    epoch=1,
                    event=SampleInitEvent(
                        sample=Sample(id=summary.id, input="Say hello"), state={}
                    ),
                )
            ]
        )
    buffer.complete_sample(completed, sample_metadata=None)
    simulate_crashed_buffer_db(buffer)
    return buffer


def test_capture_reports_a_crashed_log_incomplete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Capture never recovers a log: a crashed one stays its task's incomplete `log`, even under `incomplete_action="error"`, with which `eval_set()` finalizes it."""

    def crashed() -> Task:
        return Task(
            dataset=[
                Sample(id=1, input="Say hello", target="hello"),
                Sample(id=2, input="Say hello", target="hello"),
            ],
            name="crashed",
        )

    log_dir = tmp_path / "logs"
    buffer = crash_log(crashed(), log_dir)
    try:
        [log_file] = log_dir.glob("*.eval")
        captured = capture_logs(
            monkeypatch, tmp_path, log_dir, [crashed()], incomplete_action="error"
        )["crashed"]
    finally:
        buffer.cleanup()

    assert captured.log == log_file.as_uri()
    assert captured.complete is False


def test_samples_for_limit() -> None:
    cases: list[tuple[int, int | tuple[int, int] | None, int]] = [
        (10, None, 10),
        (10, 3, 3),
        (2, 3, 2),
        (10, (2, 5), 3),
        (10, (12, 15), 0),
        (4, (2, 15), 2),
    ]
    for count, limit, expected in cases:
        assert samples_for_limit(count, limit) == expected, (count, limit)


# Golden values for the capture schema. These must NOT be changed for an
# existing version. If the schema or the args hash computation changes, bump
# EVAL_SET_CAPTURE_VERSION and update accordingly (see also
# TASK_IDENTIFIER_VERSION in tests/test_task_identifier_version.py).
_EXPECTED_CAPTURE_TASK_FIELDS: dict[int, set[str]] = {
    1: {
        "name",
        "display_name",
        "registry_name",
        "file",
        "args",
        "args_full",
        "args_hash",
        "solver",
        "model",
        "model_args",
        "model_roles",
        "sequence",
        "identifier",
        "samples",
        "epochs",
    },
    # v2 changed the manifest and not the task entry: `overrides` records the
    # operational overrides in force, because `options` is now unambiguously a
    # record of the *definition* and a run with an `epochs` or `limit` override
    # has per-task `samples` the definition's options cannot account for.
    2: {
        "name",
        "display_name",
        "registry_name",
        "file",
        "args",
        "args_full",
        "args_hash",
        "solver",
        "model",
        "model_args",
        "model_roles",
        "sequence",
        "identifier",
        "samples",
        "epochs",
    },
}

# v3 changed the manifest and not the task entry: `scan` serializes the
# definition's scanner configuration (a scout `ScanSpec` dump plus the
# output-location override) so a runner can own the scan directory's
# lifecycle without executing the definition — workers scan record-only in
# selection mode. `options["scanners"]` remains the quick boolean beside it.
_EXPECTED_CAPTURE_TASK_FIELDS[3] = _EXPECTED_CAPTURE_TASK_FIELDS[2]

# v4 added the log eval_set() would reuse or resume for each task (`log`) and
# whether it is complete (`complete`), so a runner can plan from the capture.
_EXPECTED_CAPTURE_TASK_FIELDS[4] = _EXPECTED_CAPTURE_TASK_FIELDS[3] | {
    "log",
    "complete",
}

_EXPECTED_CAPTURE_FIELDS: dict[int, set[str]] = {
    1: {"version", "identifier_version", "eval_set_id", "options", "tasks"},
    2: {
        "version",
        "identifier_version",
        "eval_set_id",
        "options",
        "overrides",
        "tasks",
    },
    3: {
        "version",
        "identifier_version",
        "eval_set_id",
        "options",
        "overrides",
        "scan",
        "tasks",
    },
}
_EXPECTED_CAPTURE_FIELDS[4] = _EXPECTED_CAPTURE_FIELDS[3]

# v5 changed neither field set: `overrides.generate_config` may carry
# `max_transient_retries`, which a version 4 reader refuses.
_EXPECTED_CAPTURE_TASK_FIELDS[5] = _EXPECTED_CAPTURE_TASK_FIELDS[4]
_EXPECTED_CAPTURE_FIELDS[5] = _EXPECTED_CAPTURE_FIELDS[4]

# generate-config fields an override may set, by the capture version that
# added them (fields not listed here have been allowed since version 2)
_CAPTURE_OVERRIDE_GENERATE_CONFIG_FIELD_INTRODUCED = {"max_transient_retries": 5}


def test_eval_set_capture_schema_stability() -> None:
    assert EVAL_SET_CAPTURE_VERSION in _EXPECTED_CAPTURE_TASK_FIELDS
    assert (
        set(EvalSetCaptureTask.model_fields.keys())
        == _EXPECTED_CAPTURE_TASK_FIELDS[EVAL_SET_CAPTURE_VERSION]
    )
    assert (
        set(EvalSetCapture.model_fields.keys())
        == _EXPECTED_CAPTURE_FIELDS[EVAL_SET_CAPTURE_VERSION]
    )
    assert all(
        introduced <= EVAL_SET_CAPTURE_VERSION
        for introduced in _CAPTURE_OVERRIDE_GENERATE_CONFIG_FIELD_INTRODUCED.values()
    )
    # empty task args hash (also pinned in test_task_identifier_version.py)
    assert (
        task_args_hash({})
        == "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
    )


def test_eval_set_capture_refuses_transient_override_before_version_5() -> None:
    def capture(version: int, generate_config: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": version,
            "identifier_version": 1,
            "options": {},
            "overrides": {"generate_config": generate_config},
            "tasks": [],
        }

    EvalSetCapture.model_validate(capture(4, {"max_retries": 1}))
    EvalSetCapture.model_validate(capture(5, {"max_transient_retries": 1}))
    with pytest.raises(ValidationError, match="needs capture version 5"):
        EvalSetCapture.model_validate(capture(4, {"max_transient_retries": 1}))
