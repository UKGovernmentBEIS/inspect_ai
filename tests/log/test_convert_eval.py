"""Converting each task's log when the task ends (`log_convert` on `eval()`)."""

import asyncio
import importlib
import inspect
import logging
import pathlib
from typing import Any, cast

import anyio
import pytest
from click.testing import CliRunner

from inspect_ai import (
    Task,
    eval,
    eval_async,
    eval_retry,
    eval_retry_async,
    eval_set,
    task,
)
from inspect_ai._cli.eval import eval_command, eval_retry_command, eval_set_command
from inspect_ai._eval import log_convert as log_convert_module
from inspect_ai._eval.log_convert import LogConvert, convert_task_log
from inspect_ai.dataset import Sample
from inspect_ai.log import EEEOptions, list_eval_logs
from inspect_ai.scorer import match
from inspect_ai.solver import Generate, TaskState, solver

EEE = EEEOptions(
    organization_name="Acme Labs",
    evaluator_relationship="third_party",
    model_developer="Acme",
)

FAILURES = {"remaining": 0}


@solver
def fail_while_remaining() -> Any:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if FAILURES["remaining"] > 0:
            FAILURES["remaining"] -= 1
            raise RuntimeError("attempt fails")
        return await generate(state)

    return solve


@task
def convert_task() -> Task:
    return Task(
        dataset=[
            Sample(id=i, input="hi", target="Default output from mockllm")
            for i in range(2)
        ],
        solver=fail_while_remaining(),
        scorer=match(),
    )


@pytest.fixture(autouse=True)
def no_failures() -> None:
    FAILURES["remaining"] = 0


def stem(location: str) -> str:
    return pathlib.Path(location).stem


def files(root: pathlib.Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_converts_success_log(tmp_path: pathlib.Path) -> None:
    out = tmp_path / "out"
    (log,) = eval(
        convert_task(),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        log_convert=["atif", EEE],
        log_convert_dir=str(out),
    )
    assert log.status == "success"
    assert log.location
    assert log.samples
    written = files(out)
    atif = [f for f in written if f.startswith(stem(log.location))]
    assert sorted(pathlib.Path(f).stem for f in atif) == sorted(
        str(s.uuid) for s in log.samples
    )
    eee = [f for f in written if f.startswith("data/convert_task/acme/model/")]
    assert len(eee) == 2
    assert any(f.endswith("_samples.jsonl") for f in eee)

    # run options: no log records them
    assert "Acme Labs" not in log.model_dump_json()
    assert "log_convert" not in log.model_dump_json()


def test_log_convert_dir_required(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="requires log_convert_dir"):
        eval(convert_task(), model="mockllm/model", log_convert=["atif"])
    with pytest.raises(ValueError, match="without log_convert"):
        eval(convert_task(), model="mockllm/model", log_convert_dir=str(tmp_path))


def test_unknown_target(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="Unknown log_convert target 'eee'"):
        eval(
            convert_task(),
            model="mockllm/model",
            log_convert=cast(Any, ["eee"]),
            log_convert_dir=str(tmp_path),
        )


def test_shard_run_warns_once_and_converts_nothing(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    out = tmp_path / "out"
    with caplog.at_level(logging.WARNING):
        (log,) = eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(tmp_path / "x.shards" / "0"),
            log_convert=["atif"],
            log_convert_dir=str(out),
        )
    assert log.status == "success"
    assert caplog.text.count("is a shard directory") == 1
    assert not out.exists()


def test_atif_without_samples_raises_before_run(tmp_path: pathlib.Path) -> None:
    logs = tmp_path / "logs"
    with pytest.raises(ValueError, match="log_samples is False"):
        eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(logs),
            log_samples=False,
            log_convert=["atif"],
            log_convert_dir=str(tmp_path / "out"),
        )
    assert not logs.exists() or not list_eval_logs(str(logs))


def test_eee_without_samples_writes_aggregate(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    out = tmp_path / "out"
    with caplog.at_level(logging.WARNING):
        eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            log_samples=False,
            log_convert=[EEE],
            log_convert_dir=str(out),
        )
    written = files(out)
    assert len(written) == 1 and written[0].endswith(".json")
    assert "Could not convert" not in caplog.text


def test_error_log_warns_and_converts_nothing(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    FAILURES["remaining"] = 100
    out = tmp_path / "out"
    with caplog.at_level(logging.WARNING):
        (log,) = eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            log_convert=["atif"],
            log_convert_dir=str(out),
        )
    assert log.status == "error"
    assert f"Not converting log {log.location}" in caplog.text
    assert "'error'" in caplog.text
    assert not out.exists()


def test_task_retry_converts_final_log_only(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    FAILURES["remaining"] = 1
    out = tmp_path / "out"
    with caplog.at_level(logging.WARNING):
        (log,) = eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            task_retry_attempts=1,
            log_convert=["atif"],
            log_convert_dir=str(out),
        )
    assert log.status == "success"
    assert log.location
    assert [p.name for p in out.iterdir()] == [stem(log.location)]
    assert len(list((out / stem(log.location)).glob("*.json"))) == 2
    assert "Not converting" not in caplog.text


def test_conversion_error_warns_and_keeps_log(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("conversion failed")

    monkeypatch.setattr(log_convert_module, "write_eee_async", fail)
    out = tmp_path / "out"
    with caplog.at_level(logging.WARNING):
        (log,) = eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            log_convert=[EEE, "atif"],
            log_convert_dir=str(out),
        )
    assert log.status == "success"
    assert f"Could not convert log {log.location} to eee" in caplog.text
    assert "conversion failed" in caplog.text
    assert log.location
    assert [p.name for p in out.iterdir()] == [stem(log.location)]


def test_unusable_destination_warns_and_keeps_log(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A destination whose filesystem package is missing (e.g. `gs://` without `gcsfs`)."""
    monkeypatch.setitem(
        importlib.import_module("fsspec.registry").known_implementations,
        "missingfs",
        {"class": "missing_fsspec_package.MissingFS", "err": "Install missingfs"},
    )
    with caplog.at_level(logging.WARNING):
        (log,) = eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            log_convert=[EEE, "atif"],
            log_convert_dir="missingfs://bucket/out",
        )
    assert log.status == "success"
    assert log.location and pathlib.Path(log.location).exists()
    assert f"Could not convert log {log.location} to eee" in caplog.text
    assert f"Could not convert log {log.location} to atif" in caplog.text
    assert "Install missingfs" in caplog.text


async def test_existing_output_warns(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    (log,) = await eval_async(
        convert_task(), model="mockllm/model", log_dir=str(tmp_path / "logs")
    )
    convert = LogConvert(targets=["atif", EEE], output_dir=str(tmp_path / "out"))
    await convert_task_log(log, convert)
    before = files(tmp_path / "out")
    with caplog.at_level(logging.WARNING):
        await convert_task_log(log, convert)
    assert caplog.text.count("already exists") == 2
    assert files(tmp_path / "out") == before


async def test_cancellation_during_conversion_propagates(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (log,) = await eval_async(
        convert_task(), model="mockllm/model", log_dir=str(tmp_path / "logs")
    )
    started = anyio.Event()
    calls = 0

    async def hang(*args: Any, **kwargs: Any) -> list[str]:
        nonlocal calls
        calls += 1
        started.set()
        await anyio.sleep_forever()
        return []

    monkeypatch.setattr(log_convert_module, "write_atif_async", hang)
    convert = LogConvert(targets=["atif", "atif"], output_dir=str(tmp_path / "out"))
    with caplog.at_level(logging.WARNING):
        async with anyio.create_task_group() as tg:
            tg.start_soon(convert_task_log, log, convert)
            await started.wait()
            tg.cancel_scope.cancel()
    assert calls == 1
    assert "Could not convert" not in caplog.text


def two_tasks() -> list[Task]:
    return [
        Task(dataset=[Sample(input="hi", target="x")], scorer=match(), name=name)
        for name in ("first", "second")
    ]


@pytest.mark.parametrize("target", ["atif", "eee"])
@pytest.mark.parametrize("runner", ["eval", "eval_set"])
def test_a_conversion_cancelled_on_its_own_warns_and_the_run_goes_on(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    target: str,
    runner: str,
) -> None:
    """A cancellation that no cancellation of the run caused (eval() runs asyncio)."""

    async def cancelled(*args: Any, **kwargs: Any) -> None:
        future = asyncio.get_running_loop().create_future()
        future.cancel()
        await future

    monkeypatch.setattr(log_convert_module, f"write_{target}_async", cancelled)
    options: dict[str, Any] = dict(
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        max_tasks=1,
        log_convert=[EEE if target == "eee" else "atif"],
        log_convert_dir=str(tmp_path / "out"),
    )
    with caplog.at_level(logging.WARNING):
        if runner == "eval":
            logs = eval(two_tasks(), **options)
        else:
            success, logs = eval_set(two_tasks(), **options)
            assert success
    assert sorted((log.eval.task, log.status) for log in logs) == [
        ("first", "success"),
        ("second", "success"),
    ]
    assert caplog.text.count(f"to {target} was cancelled") == 2


async def test_a_run_cancelled_during_conversion_starts_no_other_task(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = anyio.Event()

    async def hang(*args: Any, **kwargs: Any) -> list[str]:
        started.set()
        await anyio.sleep_forever()
        return []

    monkeypatch.setattr(log_convert_module, "write_atif_async", hang)
    logs: list[Any] = []

    async def run() -> None:
        logs.extend(
            await eval_async(
                two_tasks(),
                model="mockllm/model",
                log_dir=str(tmp_path / "logs"),
                max_tasks=1,
                log_convert=["atif"],
                log_convert_dir=str(tmp_path / "out"),
            )
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run)
        await started.wait()
        tg.cancel_scope.cancel()
    # the run ends with the converting task's log, and the next task never starts
    assert [log.eval.task for log in logs] == ["first"]
    assert len(list_eval_logs(str(tmp_path / "logs"))) == 1


def test_eval_retry_converts_retried_log(tmp_path: pathlib.Path) -> None:
    FAILURES["remaining"] = 100
    logs = tmp_path / "logs"
    out = tmp_path / "out"
    (failed,) = eval(convert_task(), model="mockllm/model", log_dir=str(logs))
    assert failed.status == "error"
    FAILURES["remaining"] = 0
    (retried,) = eval_retry(
        failed, log_dir=str(logs), log_convert=["atif"], log_convert_dir=str(out)
    )
    assert retried.status == "success"
    assert retried.location
    assert [p.name for p in out.iterdir()] == [stem(retried.location)]


def test_eval_retry_checks_options_first(tmp_path: pathlib.Path) -> None:
    FAILURES["remaining"] = 100
    logs = tmp_path / "logs"
    (failed,) = eval(convert_task(), model="mockllm/model", log_dir=str(logs))
    with pytest.raises(ValueError, match="requires log_convert_dir"):
        eval_retry(failed, log_dir=str(logs), log_convert=["atif"])
    assert len(list_eval_logs(str(logs))) == 1


def test_eval_retry_inherits_log_samples(tmp_path: pathlib.Path) -> None:
    FAILURES["remaining"] = 100
    logs = tmp_path / "logs"
    (failed,) = eval(
        convert_task(), model="mockllm/model", log_dir=str(logs), log_samples=False
    )
    with pytest.raises(ValueError, match="log_samples is False"):
        eval_retry(
            failed,
            log_dir=str(logs),
            log_convert=["atif"],
            log_convert_dir=str(tmp_path / "out"),
        )
    assert len(list_eval_logs(str(logs))) == 1


def test_eval_set_converts_only_logs_it_writes(tmp_path: pathlib.Path) -> None:
    logs = tmp_path / "logs"
    # inside the log directory: conversion output is not listed as logs
    out = logs / "converted"
    for _ in range(2):
        success, (log,) = eval_set(
            convert_task(),
            model="mockllm/model",
            log_dir=str(logs),
            log_convert=["atif"],
            log_convert_dir=str(out),
        )
        assert success
        assert log.location
        assert [p.name for p in out.iterdir()] == [stem(log.location)]
        assert len(list_eval_logs(str(logs))) == 1


def test_cli(tmp_path: pathlib.Path) -> None:
    task_file = tmp_path / "convert_cli.py"
    task_file.write_text(
        "from inspect_ai import Task, task\n"
        "from inspect_ai.dataset import Sample\n"
        "\n"
        "@task\n"
        "def convert_cli():\n"
        "    return Task(dataset=[Sample(id=1, input='hi')])\n"
    )
    eee_args = [
        "--eee-organization",
        "Acme Labs",
        "--eee-relationship",
        "third_party",
        "--eee-model-developer",
        "Acme",
    ]
    for command, name in [(eval_command, "eval"), (eval_set_command, "set")]:
        out = tmp_path / f"out-{name}"
        result = CliRunner().invoke(
            command,
            [
                str(task_file),
                "--model",
                "mockllm/model",
                "--log-dir",
                str(tmp_path / f"logs-{name}"),
                "--display",
                "none",
                "--log-convert",
                "atif",
                "--log-convert",
                "eee",
                "--log-convert-dir",
                str(out),
                *eee_args,
            ],
        )
        assert result.exit_code == 0, f"{result.output}\n{result.exception}"
        written = files(out)
        assert any(f.startswith("data/convert_cli/acme/model/") for f in written)
        assert any(not f.startswith("data/") for f in written)

    result = CliRunner().invoke(
        eval_command,
        [
            str(task_file),
            "--model",
            "mockllm/model",
            "--log-dir",
            str(tmp_path / "logs-missing"),
            "--log-convert",
            "eee",
            "--log-convert-dir",
            str(tmp_path / "out-missing"),
        ],
    )
    assert result.exit_code != 0
    assert "requires --eee-organization and --eee-relationship" in result.output

    result = CliRunner().invoke(
        eval_command,
        [str(task_file), "--model", "mockllm/model", "--log-convert", "atif"],
    )
    assert result.exit_code != 0
    assert "log_convert requires log_convert_dir" in str(result.exception)

    result = CliRunner().invoke(
        eval_command,
        [
            str(task_file),
            "--model",
            "mockllm/model",
            "--log-convert",
            "atif",
            "--log-convert-dir",
            str(tmp_path / "out-stray"),
            "--eee-organization",
            "Acme",
        ],
    )
    assert result.exit_code != 0
    assert "apply only to the eee target" in result.output

    (log,) = list_eval_logs(str(tmp_path / "logs-eval"))
    out = tmp_path / "out-retry"
    result = CliRunner().invoke(
        eval_retry_command,
        [
            log.name,
            "--log-dir",
            str(tmp_path / "logs-retry"),
            "--display",
            "none",
            "--log-convert",
            "atif",
            "--log-convert-dir",
            str(out),
        ],
    )
    assert result.exit_code == 0, f"{result.output}\n{result.exception}"
    assert len(list(out.iterdir())) == 1


@pytest.mark.parametrize(
    "function", [eval, eval_async, eval_set, eval_retry, eval_retry_async]
)
def test_log_convert_options_are_keyword_only(function: Any) -> None:
    parameters = inspect.signature(function).parameters
    assert [parameters[name].kind for name in ("log_convert", "log_convert_dir")] == [
        inspect.Parameter.KEYWORD_ONLY
    ] * 2


def test_eee_without_developer_warns_and_keeps_other_targets(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    no_developer = EEEOptions(
        organization_name="Acme Labs", evaluator_relationship="third_party"
    )
    out = tmp_path / "out"
    with caplog.at_level(logging.WARNING):
        (log,) = eval(
            convert_task(),
            model="mockllm/model",
            log_dir=str(tmp_path / "logs"),
            display="none",
            log_convert=[no_developer, "atif"],
            log_convert_dir=str(out),
        )
    assert log.status == "success"
    assert "model_developer" in caplog.text
    assert len(list(out.rglob("*.json"))) == 2
