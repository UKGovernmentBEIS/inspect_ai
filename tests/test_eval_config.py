import os
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import anyio
import pytest
from click.testing import CliRunner, Result
from pydantic import ValidationError

import inspect_ai._cli.eval as cli_eval
from inspect_ai import Epochs, Task, eval, task
from inspect_ai._cli.eval import (
    RunConfigInput,
    eval_command,
    eval_retry_command,
    eval_set_command,
    merge_run_config_params,
)
from inspect_ai._util.background import background_task_group
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.approval._policy import ApprovalPolicyConfig
from inspect_ai.dataset import Sample
from inspect_ai.log import EvalLog
from inspect_ai.log._file import list_eval_logs, read_eval_log
from inspect_ai.model import CachePolicy, GenerateConfig, get_model
from inspect_ai.scorer import includes
from inspect_ai.solver import (
    Solver,
    SolverSpec,
    chain,
    generate,
    solver,
    system_message,
)
from inspect_ai.util._limit import TokenLimit


def run_eval_cli(args: list[str], env: dict[str, str | None] | None = None) -> Result:
    """Invoke `inspect eval` in-process via CliRunner.

    In-process invocation avoids the ~2s interpreter + package-import startup
    that a fresh `inspect` subprocess pays on every call. `eval_command` is the
    same click command `inspect eval` dispatches to, so CLI option parsing and
    config resolution are exercised identically.

    A value of `None` in `env` unsets that variable for the invocation (used to
    clear `INSPECT_EVAL_*` overrides that would otherwise leak in from the
    ambient environment or repo `.env`).
    """
    return CliRunner().invoke(eval_command, args, env=env)


def run_eval_retry_cli(
    args: list[str], env: dict[str, str | None] | None = None
) -> Result:
    """Invoke `inspect eval-retry` in-process via CliRunner.

    Counterpart to `run_eval_cli` for the `eval-retry` command (see that
    function for why we invoke the click command directly instead of spawning a
    subprocess).
    """
    return CliRunner().invoke(eval_retry_command, args, env=env)


def run_eval_set_cli(
    args: list[str], env: dict[str, str | None] | None = None
) -> Result:
    """Invoke `inspect eval-set` in-process via CliRunner.

    Counterpart to `run_eval_cli` for the `eval-set` command (see that function
    for why we invoke the click command directly instead of spawning a
    subprocess).
    """
    return CliRunner().invoke(eval_set_command, args, env=env)


def assert_cli_success(result: Result) -> None:
    assert result.exit_code == 0, f"{result.output}\n{result.exception}"


def test_eval_cache_help_examples() -> None:
    result = run_eval_cli(["--help"])
    assert_cli_success(result)
    assert "1h, 3D, 6M" in " ".join(result.output.split())


@pytest.mark.parametrize("cache", ["3d", "cache.yaml"])
def test_eval_rejects_invalid_cache_expiry_before_launch(
    cache: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cache.yaml").write_text("expiry: 3d\n", encoding="utf-8")

    with patch.object(cli_eval, "eval_exec") as launch:
        result = run_eval_cli(["--model", "mockllm/model", "--cache", cache])

    assert result.exit_code != 0
    assert "Invalid expiry: 3d" in str(result.exception)
    launch.assert_not_called()


@pytest.mark.parametrize("cache", ["3D", "cache.yaml", "3d"])
def test_eval_accepts_valid_cache_expiry(
    cache: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for path in ("cache.yaml", "3d"):
        (tmp_path / path).write_text("expiry: 3D\n", encoding="utf-8")

    with patch.object(cli_eval, "eval_exec") as launch:
        result = run_eval_cli(["--model", "mockllm/model", "--cache", cache])

    assert_cli_success(result)
    assert launch.call_args.kwargs["cache"].expiry == "3D"


@pytest.mark.parametrize(
    ("config_option", "config_yaml"),
    [
        ("--run-config", "generate_config: {cache: {expiry: 3d}}"),
        (
            "--run-config",
            "model: {model: mockllm/model, config: {cache: {expiry: 3d}}}",
        ),
        ("--generate-config", "cache: {expiry: 3d}"),
    ],
    ids=["run-generate-config", "run-model-config", "generate-config"],
)
@pytest.mark.parametrize("override", [True, False])
def test_eval_validates_effective_cache_expiry(
    config_option: str, config_yaml: str, override: bool, tmp_path: Path
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(config_yaml, encoding="utf-8")
    log_dir = tmp_path / "logs"
    args = [
        "tests/test_eval_config.py@eval_config_task",
        "--model",
        "mockllm/model",
        config_option,
        str(config),
        "--log-dir",
        str(log_dir),
    ]
    if override:
        args.extend(["--cache", "3D"])

    # An environment value must not rescue an invalid --run-config cache.
    env = {"INSPECT_EVAL_CACHE": "3D" if config_option == "--run-config" else None}
    result = run_eval_cli(args, env=env)

    if override:
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.status == "success"
        assert log.plan.config.cache == CachePolicy(expiry="3D")
    else:
        assert result.exit_code != 0
        assert "Invalid expiry: 3d" in str(result.exception)
        assert not list(log_dir.glob("*"))


def test_eval_cache_override_preserves_aliased_model_role_policy(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
generate_config: &policy
  cache: {expiry: 1D}
model_roles:
  grader:
    model: mockllm/model
    config: *policy
""",
        encoding="utf-8",
    )
    log_dir = (tmp_path / "logs").as_posix()
    result = run_eval_cli(
        ["--run-config", str(config), "--cache", "3D", "--log-dir", log_dir]
    )
    assert_cli_success(result)
    log = read_eval_log(list_eval_logs(log_dir)[0])
    assert log.plan.config.cache == CachePolicy(expiry="3D")
    assert log.eval.model_roles is not None
    grader = log.eval.model_roles["grader"]
    assert not isinstance(grader, list)
    assert grader.config.cache == CachePolicy(expiry="1D")


@pytest.mark.parametrize(
    ("top_cache", "expected"),
    [
        ("{expiry: 3D}", CachePolicy(expiry="3D")),
        ("false", False),
        ("null", None),
    ],
    ids=["policy", "disabled", "null-falls-back"],
)
def test_eval_run_config_top_level_cache_override(
    tmp_path: Path, top_cache: str, expected: CachePolicy | bool | None
) -> None:
    config = tmp_path / "run.yaml"
    config.write_text(
        f"""
task: tests/test_eval_config.py@eval_config_task
model:
  model: mockllm/model
  config:
    cache: {{expiry: 3d}}
    temperature: 0.25
generate_config:
  cache: {top_cache}
""",
        encoding="utf-8",
    )
    log_dir = tmp_path / "logs"
    result = run_eval_cli(["--run-config", str(config), "--log-dir", str(log_dir)])

    if expected is None:
        assert result.exit_code != 0
        assert "Invalid expiry: 3d" in str(result.exception)
        assert not list(log_dir.glob("*"))
    else:
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.status == "success"
        assert log.plan.config.cache == expected
        assert log.plan.config.temperature == 0.25


@pytest.mark.parametrize(
    "role_config",
    [
        "{model: mockllm/old, config: {cache: {expiry: 3d}}}",
        "[{model: mockllm/old, config: {cache: {expiry: 3d}}}]",
    ],
    ids=["single-model", "model-list"],
)
@pytest.mark.parametrize("role_source", ["cli", "env", "unrelated-cli"])
def test_eval_run_config_model_role_cache_override(
    tmp_path: Path, role_config: str, role_source: str
) -> None:
    config = tmp_path / "run.yaml"
    config.write_text(
        f"""
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
model_roles:
  grader: {role_config}
  other:
    model: mockllm/other
    config:
      cache: {{expiry: 1D}}
""",
        encoding="utf-8",
    )
    log_dir = tmp_path / "logs"
    args = ["--run-config", str(config), "--log-dir", str(log_dir)]
    role = "other" if role_source == "unrelated-cli" else "grader"
    role_override = f"{role}={{model: mockllm/new, cache: {{expiry: 3D}}}}"
    env = {"INSPECT_EVAL_MODEL_ROLE": role_override if role_source == "env" else None}
    if role_source != "env":
        args.extend(["--model-role", role_override])

    result = run_eval_cli(args, env=env)

    if role_source == "cli":
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.status == "success"
        assert log.eval.model_roles is not None
        grader = log.eval.model_roles["grader"]
        other = log.eval.model_roles["other"]
        assert not isinstance(grader, list)
        assert not isinstance(other, list)
        assert grader.model == "mockllm/new"
        assert grader.config.cache == CachePolicy(expiry="3D")
        assert other.config.cache == CachePolicy(expiry="1D")
    else:
        assert result.exit_code != 0
        assert "Invalid expiry: 3d" in str(result.exception)
        assert not list(log_dir.glob("*"))


def test_run_config_rejects_unknown_top_level_field():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        RunConfigInput.model_validate({"unknown_field": "value"})


def test_run_config_rejects_unknown_generate_config_field():
    with pytest.raises(ValidationError, match="[Uu]nknown"):
        RunConfigInput.model_validate(
            {"generate_config": {"temperature": 0.5, "typo_field": 123}}
        )


def test_run_config_rejects_unknown_eval_config_field():
    with pytest.raises(ValidationError, match="[Uu]nknown"):
        RunConfigInput.model_validate({"eval_config": {"limit": 10, "bad_field": 1}})


def test_run_config_preserves_approval_policy_type(tmp_path: Path):
    params = RunConfigInput.model_validate(
        {
            "eval_config": {
                "approval": {
                    "approvers": [
                        {
                            "name": "auto",
                            "tools": "*",
                            "params": {"decision": "approve"},
                        }
                    ]
                }
            }
        }
    ).to_params()

    assert isinstance(params["approval"], ApprovalPolicyConfig)
    log = eval(
        "tests/test_eval_config.py@eval_config_task",
        model="mockllm/model",
        log_dir=tmp_path.as_posix(),
        **params,
    )[0]
    assert log.eval.config.approval == params["approval"]


def test_eval_config_task():
    log = eval(
        tasks="eval_config_task",
        task_args=config_path("task.yaml"),
        model="mockllm/model",
        model_args=config_path("model.yaml"),
    )[0]
    check_log(log)


def test_eval_config_task_cli():
    with tempfile.TemporaryDirectory() as log_dir:
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                "--task-config",
                config_path("task.yaml"),
                "-T",
                "color=green",
                "--model-config",
                config_path("model.yaml"),
                "--solver",
                "eval_config_solver",
                "--solver-config",
                config_path("solver.yaml"),
                "--log-dir",
                log_dir,
                "--model",
                "mockllm/model",
                "--model-role",
                "grader={model: mockllm/model, temperature: 0.5, max_tokens: 1000}",
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir)[0])
        check_log(log, "green", check_model_roles=True)


def test_eval_generate_config_cli():
    with tempfile.TemporaryDirectory() as log_dir:
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                "--generate-config",
                config_path("generate_config.yaml"),
                "--temperature",
                "0.9",
                "--max-transient-retries",
                "2",
                "--log-dir",
                log_dir,
                "--model",
                "mockllm/model",
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir)[0])
        # temperature should be overridden by explicit CLI option
        assert log.plan.config.temperature == 0.9
        assert log.plan.config.max_transient_retries == 2
        # these should come from the config file
        assert log.plan.config.max_tokens == 512
        assert log.plan.config.seed == 42


@pytest.mark.parametrize("batch_on", ["eval", "model"])
def test_eval_with_transient_retry_limit_and_batch_fails_at_first_request(
    tmp_path: Path, batch_on: str
) -> None:
    """The eval starts and writes a log; its sample fails at the first request."""
    model = get_model(
        "mockllm/model",
        config=GenerateConfig(batch=True if batch_on == "model" else None),
        memoize=False,
    )
    [log] = eval(
        Task(dataset=[Sample(input="hi")]),
        model=model,
        max_transient_retries=0,
        batch=True if batch_on == "eval" else None,
        log_dir=tmp_path.as_posix(),
    )
    assert log.status == "error"
    assert log.error is not None
    assert "doesn't apply to batch mode" in log.error.message
    assert len(list_eval_logs(tmp_path.as_posix())) == 1


def test_eval_generate_config_file_transient_retry_limit(tmp_path: Path) -> None:
    config = tmp_path / "generate.yaml"
    config.write_text("max_transient_retries: 0\n")
    result = run_eval_cli(
        [
            "tests/test_eval_config.py@eval_config_task",
            "--model",
            "mockllm/model",
            "--generate-config",
            config.as_posix(),
            "--log-dir",
            tmp_path.as_posix(),
        ]
    )
    assert_cli_success(result)
    log = read_eval_log(list_eval_logs(tmp_path.as_posix())[0])
    assert log.plan.config.max_transient_retries == 0


def test_eval_transient_retry_flag_overrides_config_file(tmp_path: Path) -> None:
    config = tmp_path / "generate.yaml"
    config.write_text("max_transient_retries: 3\n")
    result = run_eval_cli(
        [
            "tests/test_eval_config.py@eval_config_task",
            "--model",
            "mockllm/model",
            "--generate-config",
            config.as_posix(),
            "--max-transient-retries",
            "0",
            "--log-dir",
            tmp_path.as_posix(),
        ]
    )
    assert_cli_success(result)
    log = read_eval_log(list_eval_logs(tmp_path.as_posix())[0])
    assert log.plan.config.max_transient_retries == 0


@pytest.mark.parametrize("source", ["flag", "env"])
def test_eval_retry_cli_overrides_logged_transient_retry_limit(
    tmp_path: Path, source: str
) -> None:
    log_dir = tmp_path.as_posix()
    assert_cli_success(
        run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                "--model",
                "mockllm/model",
                "--max-transient-retries",
                "1",
                "--log-dir",
                log_dir,
            ]
        )
    )
    [logged] = list_eval_logs(log_dir)
    if source == "flag":
        retried = run_eval_retry_cli(
            [logged.name, "--max-transient-retries", "0", "--log-dir", log_dir]
        )
    else:
        retried = run_eval_retry_cli(
            [logged.name, "--log-dir", log_dir],
            env={"INSPECT_EVAL_MAX_TRANSIENT_RETRIES": "0"},
        )
    assert_cli_success(retried)
    limits = {
        read_eval_log(log).plan.config.max_transient_retries
        for log in list_eval_logs(log_dir)
    }
    assert limits == {0, 1}


MODEL_SPECS = [
    "--model-spec",
    "{model: mockllm/model, temperature: 0.25}",
    "--model-spec",
    '{"model": "mockllm/model", "temperature": 0.75}',
]


def assert_model_spec_temperatures(log_dir: Path) -> None:
    """Assert the two MODEL_SPECS each produced their own log.

    The specs name one model twice, so this fails if the two specs collapse
    onto a single model or a single log.
    """
    logs = [read_eval_log(f) for f in list_eval_logs(log_dir.as_posix())]
    assert [log.eval.model for log in logs] == ["mockllm/model"] * 2
    assert {log.eval.model_generate_config.temperature for log in logs} == {0.25, 0.75}


def test_eval_model_spec_cli():
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                *MODEL_SPECS,
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        assert_model_spec_temperatures(log_dir)


def test_eval_set_model_spec_cli():
    """An eval set must treat two specs for one model as two units of work.

    Task identity hashes the model's generate config, so the specs must not
    dedupe onto each other.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_set_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                *MODEL_SPECS,
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        assert_model_spec_temperatures(log_dir)


def test_eval_model_spec_cli_with_model_role():
    """A spec fills the main model and a role fills a named one, so both apply.

    The role is shared across the specs and keeps its own config; it does not
    override, and is not overridden by, the model of a spec.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                *MODEL_SPECS,
                "--model-role",
                "grader={model: mockllm/model, temperature: 0.5, max_tokens: 1000}",
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        assert_model_spec_temperatures(log_dir)
        for log in [read_eval_log(f) for f in list_eval_logs(log_dir.as_posix())]:
            assert log.eval.model_roles is not None
            grader = log.eval.model_roles["grader"]
            assert grader.config.temperature == 0.5
            assert grader.config.max_tokens == 1000


def test_eval_model_spec_cli_unset_model_role_inherits_each_spec():
    """An unset role resolves to the spec that is running, not to one of them."""
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                *MODEL_SPECS,
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        logs = [read_eval_log(f) for f in list_eval_logs(log_dir.as_posix())]
        # each log's grader carries that log's own main-model temperature
        for log in logs:
            assert log.eval.model_roles is not None
            assert (
                log.eval.model_roles["grader"].config.temperature
                == log.eval.model_generate_config.temperature
            )
        assert {log.eval.model_roles["grader"].config.temperature for log in logs} == {
            0.25,
            0.75,
        }


@pytest.mark.parametrize(
    "conflict",
    [
        ["--model", "mockllm/model"],
        ["--model-base-url", "http://localhost:9999/v1"],
        ["--model-config", "tests/test_eval_config/model.yaml"],
        ["-M", "custom_outputs=null"],
    ],
)
def test_eval_model_spec_cli_conflicts_with_single_model_options(conflict):
    """A spec owns the model, so these options would reach nothing."""
    result = run_eval_cli(
        ["tests/test_eval_config.py@eval_config_task", *MODEL_SPECS, *conflict]
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, PrerequisiteError)
    assert f"--model-spec cannot be used with {conflict[0]}" in (
        result.exception.message
    )


def test_eval_model_spec_env_var_yields_to_explicit_model():
    """An INSPECT_EVAL_MODEL_SPEC must not break an explicit --model.

    The variable is an ambient default, often from a `.env` file, so a typed
    option wins over it rather than failing the run.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                "--model",
                "mockllm/from_cli",
                "--log-dir",
                log_dir.as_posix(),
            ],
            env={"INSPECT_EVAL_MODEL_SPEC": MODEL_SPECS[1]},
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.model == "mockllm/from_cli"
        assert log.eval.model_generate_config.temperature is None


def test_eval_model_spec_cli_conflicts_with_run_config_model():
    """A run config `model` field sets args and a base url a spec would drop."""
    with tempfile.TemporaryDirectory() as temp_dir:
        run_config = Path(temp_dir) / "run.yaml"
        run_config.write_text(
            """
task: tests/test_eval_config.py@eval_config_task
model:
  model: mockllm/model
  base_url: http://localhost:9999/v1
""".strip()
        )
        result = run_eval_cli(["--run-config", run_config.as_posix(), *MODEL_SPECS])
        assert result.exit_code != 0
        assert isinstance(result.exception, PrerequisiteError)
        assert "the 'model' field of --run-config" in result.exception.message


def test_eval_model_spec_cli_allows_model_env_var():
    """INSPECT_EVAL_MODEL is an ambient default, so --model-spec replaces it."""
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                *MODEL_SPECS,
                "--log-dir",
                log_dir.as_posix(),
            ],
            env={"INSPECT_EVAL_MODEL": "mockllm/from_env"},
        )
        assert_cli_success(result)
        assert_model_spec_temperatures(log_dir)


def test_eval_run_config_cli():
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        log_dir = temp_path / "logs"
        run_config = temp_path / "run.yaml"
        run_config.write_text(
            """
task:
  task: tests/test_eval_config.py@eval_config_task
  args:
    epochs: 2
    color: purple
model:
  model: mockllm/model
  args:
    foo: run
model_roles:
  grader:
    model: mockllm/model
    config:
      temperature: 0.5
      max_tokens: 1000
generate_config:
  temperature: 0.1
  max_tokens: 512
  seed: 42
solver:
  solver: eval_config_solver
  args:
    shape: square
eval_config:
  limit: 1
""".strip()
        )

        result = run_eval_cli(
            [
                "--run-config",
                run_config.as_posix(),
                "-T",
                "color=green",
                "--temperature",
                "0.9",
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.task == "eval_config_task"
        assert log.eval.task_args["epochs"] == 2
        assert log.eval.task_args["color"] == "green"
        assert log.eval.model == "mockllm/model"
        assert log.eval.model_args["foo"] == "run"
        assert log.eval.solver_args == {"shape": "square"}
        assert log.plan.config.temperature == 0.9
        assert log.plan.config.max_tokens == 512
        assert log.plan.config.seed == 42
        assert log.eval.config.limit == 1
        assert log.eval.model_roles is not None
        assert log.eval.model_roles["grader"].model == "mockllm/model"
        assert log.eval.model_roles["grader"].config.temperature == 0.5
        assert log.eval.model_roles["grader"].config.max_tokens == 1000


@pytest.mark.parametrize(
    "replace_solver", [False, True], ids=["merge-solver", "replace-solver"]
)
@pytest.mark.parametrize(
    "reducer", [None, "mean"], ids=["keep-reducer", "replace-reducer"]
)
def test_merge_run_config_params(replace_solver: bool, reducer: str | None) -> None:
    file_args = {"prefix": "FROMFILE", "suffix": "kept"}
    cli_args = {"prefix": "FROMCLI"}
    file_solver = SolverSpec("file_solver", file_args, file_args)
    cli_solver = (
        SolverSpec("cli_solver", cli_args, cli_args) if replace_solver else None
    )
    file_epochs = Epochs(3, "max")
    cli_epochs = Epochs(4, reducer)

    params = merge_run_config_params(
        {"solver": file_solver, "epochs": file_epochs},
        {"solver": cli_solver, "epochs": cli_epochs},
        solver_args=cli_args,
    )

    merged_args = file_args | cli_args
    assert params["solver"] == (
        cli_solver or SolverSpec("file_solver", merged_args, merged_args)
    )
    assert params["epochs"].epochs == 4
    expected_epochs = cli_epochs if reducer is not None else file_epochs
    assert params["epochs"].reducer == expected_epochs.reducer


@solver
def run_config_message_solver(prefix: str, suffix: str) -> Solver:
    return chain(system_message(f"{prefix} {suffix}"), generate())


def test_eval_run_config_cli_merges_solver_args_and_keeps_reducer(
    tmp_path: Path,
) -> None:
    config = tmp_path / "run.yaml"
    config.write_text(
        """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
solver:
  solver: tests/test_eval_config.py@run_config_message_solver
  args: {prefix: FROMFILE, suffix: kept}
eval_config: {epochs: 3, epochs_reducer: [max]}
""",
        encoding="utf-8",
    )
    log_dir = tmp_path / "logs"
    result = run_eval_cli(
        [
            "--run-config",
            str(config),
            "--log-dir",
            str(log_dir),
            "-S",
            "prefix=FROMCLI",
            "--epochs",
            "4",
        ],
        env={
            "INSPECT_EVAL_EPOCHS_REDUCER": None,
            "INSPECT_EVAL_NO_EPOCHS_REDUCER": None,
        },
    )
    assert_cli_success(result)
    log = read_eval_log(list_eval_logs(str(log_dir))[0])
    assert log.status == "success", log.error
    assert (log.eval.solver_args, log.eval.config.epochs_reducer) == (
        {"prefix": "FROMCLI", "suffix": "kept"},
        ["max"],
    )
    assert log.eval.config.epochs == 4
    assert log.samples is not None
    message = log.samples[0].messages[0]
    assert message.role == "system"
    assert message.text == "FROMCLI kept"


def test_eval_run_config_cli_env_var_overridden_by_run_config():
    """INSPECT_EVAL_MODEL must not override a model set in --run-config."""
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        log_dir = temp_path / "logs"
        run_config = temp_path / "run.yaml"
        run_config.write_text(
            """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
eval_config:
  limit: 1
""".strip()
        )

        result = run_eval_cli(
            [
                "--run-config",
                run_config.as_posix(),
                "--log-dir",
                log_dir.as_posix(),
            ],
            env={"INSPECT_EVAL_MODEL": "anthropic/claude-sonnet-4-6"},
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.model == "mockllm/model"


@pytest.mark.parametrize(
    "env",
    [
        {"INSPECT_EVAL_SENTINEL_ARGS": "reason=env"},
        {"INSPECT_EVAL_SENTINEL": "other", "INSPECT_EVAL_SENTINEL_ARGS": "reason=env"},
    ],
    ids=["args", "name and args"],
)
def test_eval_run_config_sentinel_overrides_env_sentinel_args(
    env: dict[str, str | None], tmp_path: Path
) -> None:
    """INSPECT_EVAL_SENTINEL_ARGS defers to a sentinel set in --run-config."""
    run_config = tmp_path / "run.yaml"
    run_config.write_text(
        """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
eval_config:
  sentinel:
    name: rule
    params:
      reason: run
""".strip()
    )
    captured: dict[str, Any] = {}

    def record(*args: Any, **kwargs: Any) -> list[EvalLog]:
        captured.update(kwargs)
        return []

    with patch.object(cli_eval, "eval", record):
        result = run_eval_cli(
            ["--run-config", run_config.as_posix(), "--log-dir", str(tmp_path)],
            env=env,
        )
    assert_cli_success(result)
    assert captured["sentinel"] == {"name": "rule", "params": {"reason": "run"}}


def test_eval_run_config_cli_env_var_overridden_by_explicit_flag():
    """An explicit --model flag must beat both INSPECT_EVAL_MODEL and --run-config."""
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        log_dir = temp_path / "logs"
        run_config = temp_path / "run.yaml"
        run_config.write_text(
            """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/from_run_config
eval_config:
  limit: 1
""".strip()
        )

        result = run_eval_cli(
            [
                "--run-config",
                run_config.as_posix(),
                "--model",
                "mockllm/from_cli",
                "--log-dir",
                log_dir.as_posix(),
            ],
            env={"INSPECT_EVAL_MODEL": "mockllm/from_env"},
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.model == "mockllm/from_cli"


def test_eval_run_config_cli_env_var_used_when_run_config_missing_field():
    """INSPECT_EVAL_MODEL still applies when --run-config doesn't set `model`."""
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        log_dir = temp_path / "logs"
        run_config = temp_path / "run.yaml"
        # run config provides task + eval_config but NO top-level model
        run_config.write_text(
            """
task: tests/test_eval_config.py@eval_config_task
eval_config:
  limit: 1
""".strip()
        )

        # Defeat VSCode-mode .env override (inspect's init_dotenv uses
        # override=True when TERM_PROGRAM=vscode, which would overwrite
        # INSPECT_EVAL_MODEL from the repo .env and mask the env value
        # this test is checking).
        env = {"INSPECT_EVAL_MODEL": "mockllm/from_env"}
        if os.environ.get("TERM_PROGRAM") == "vscode":
            env["TERM_PROGRAM"] = "xterm"

        result = run_eval_cli(
            [
                "--run-config",
                run_config.as_posix(),
                "--log-dir",
                log_dir.as_posix(),
            ],
            env=env,
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.model == "mockllm/from_env"


def test_eval_run_config_cli_paper_config():
    """Task and model supplied on CLI; run config provides the rest (the 'paper config' use case)."""
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        log_dir = temp_path / "logs"
        run_config = temp_path / "paper.yaml"
        run_config.write_text(
            """
model_roles:
  grader:
    model: mockllm/model
    config:
      temperature: 0.3
generate_config:
  temperature: 0.5
  seed: 99
eval_config:
  limit: 1
""".strip()
        )

        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                "--model",
                "mockllm/model",
                "--run-config",
                run_config.as_posix(),
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.task == "eval_config_task"
        assert log.eval.model == "mockllm/model"
        assert log.plan.config.temperature == 0.5
        assert log.plan.config.seed == 99
        assert log.eval.config.limit == 1
        assert log.eval.model_roles is not None
        assert log.eval.model_roles["grader"].model == "mockllm/model"
        assert log.eval.model_roles["grader"].config.temperature == 0.3


def test_eval_run_config_cli_conflicts_with_config_files():
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        run_config = temp_path / "run.yaml"
        run_config.write_text(
            """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
""".strip()
        )

        conflicts = [
            ["--generate-config", config_path("generate_config.yaml")],
            ["--task-config", config_path("task.yaml")],
            [
                "--solver",
                "eval_config_solver",
                "--solver-config",
                config_path("solver.yaml"),
            ],
        ]
        for conflict in conflicts:
            result = run_eval_cli(
                [
                    "--run-config",
                    run_config.as_posix(),
                    *conflict,
                ]
            )
            assert result.exit_code != 0
            assert isinstance(result.exception, PrerequisiteError)
            assert "--run-config cannot be used with" in str(result.exception.message)


def test_eval_run_config_score_on_error_not_clobbered():
    """A run-config eval_config flag must survive when the CLI flag is absent.

    --score-on-error / --continue-on-fail are positive flags; an absent flag must
    not overwrite a `true` set in --run-config.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        log_dir = temp_path / "logs"
        run_config = temp_path / "run.yaml"
        run_config.write_text(
            """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
eval_config:
  score_on_error: true
  continue_on_fail: true
  limit: 1
""".strip()
        )

        result = run_eval_cli(
            [
                "--run-config",
                run_config.as_posix(),
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.config.score_on_error is True
        assert log.eval.config.continue_on_fail is True


def test_eval_cli_preserves_task_score_on_error():
    """A task-level positive error flag must survive when the CLI flag is absent."""
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_error_flags_task",
                "--model",
                "mockllm/model",
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.config.score_on_error is True
        assert log.eval.config.continue_on_fail is True


def test_eval_cli_score_on_error_default_when_unset():
    """With neither task nor CLI setting the flags, they default to off."""
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                "--model",
                "mockllm/model",
                "--log-dir",
                log_dir.as_posix(),
            ],
            # unset the env vars: their presence would force the flags on
            env={
                "INSPECT_EVAL_SCORE_ON_ERROR": None,
                "INSPECT_EVAL_CONTINUE_ON_FAIL": None,
            },
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert not log.eval.config.score_on_error
        assert not log.eval.config.continue_on_fail


def test_eval_cli_score_on_error_flag_turns_on():
    """Explicitly passing the positive flags must still turn them on.

    Guards against the default change (False -> None) silently breaking the
    flags' ability to set the option, and confirms the CLI value overrides a
    task that leaves them at their default.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_task",
                "--model",
                "mockllm/model",
                "--log-dir",
                log_dir.as_posix(),
                "--score-on-error",
                "--continue-on-fail",
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.config.score_on_error is True
        assert log.eval.config.continue_on_fail is True


def test_eval_retry_cli_preserves_error_flags_from_log():
    """`inspect eval-retry` with the flags absent must inherit them from the log.

    This is the "prior eval log being retried" path: a retry that omits the
    flags must not clobber the values baked into the log it is retrying.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        log_dir = Path(temp_dir) / "logs"
        # produce a retryable (errored) log whose config carries both flags
        result = run_eval_cli(
            [
                "tests/test_eval_config.py@eval_config_failing_error_flags_task",
                "--model",
                "mockllm/model",
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        first = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert first.status == "error"
        assert first.eval.config.score_on_error is True
        assert first.eval.config.continue_on_fail is True

        # retry without the flags; the retried log must preserve them
        retry = run_eval_retry_cli([first.location, "--log-dir", log_dir.as_posix()])
        assert_cli_success(retry)
        logs = [read_eval_log(f) for f in list_eval_logs(log_dir.as_posix())]
        assert len(logs) == 2  # original + retry
        for log in logs:
            assert log.eval.config.score_on_error is True
            assert log.eval.config.continue_on_fail is True


@solver
def eval_config_solver(shape="square"):
    async def solve(state, generate):
        return await generate(state)

    return solve


@task
def eval_config_task(epochs=1, color="red") -> Task:
    return Task(epochs=epochs, model_roles={"grader": get_model(role="grader")})


@task
def eval_config_error_flags_task() -> Task:
    """Task that turns on the positive error flags in its own definition."""
    return Task(score_on_error=True, continue_on_fail=True)


@solver
def eval_config_always_error_solver():
    async def solve(state, generate):
        raise RuntimeError("intentional failure for eval-retry test")

    return solve


@solver
def cancel_cli_solver():
    async def solve(state, generate):
        tg = background_task_group()
        assert tg is not None
        tg.cancel_scope.cancel()
        await anyio.sleep_forever()
        return state

    return solve


@task
def cancel_cli_task() -> Task:
    return Task(
        dataset=[Sample(input="x", target="x", id="s1")],
        solver=cancel_cli_solver(),
        scorer=includes(),
        name="cancel_cli_task",
    )


def test_eval_cli_cancelled_run_exits_nonzero(tmp_path: Path) -> None:
    """A cancelled run exits non-zero instead of reporting success.

    Regression test for #4859: the cancelled log was dropped, so the CLI
    returned exit code 0.
    """
    log_dir = tmp_path / "logs"
    result = run_eval_cli(
        [
            "tests/test_eval_config.py@cancel_cli_task",
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir.as_posix(),
            "--display",
            "none",
        ]
    )

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    (log_info,) = list_eval_logs(log_dir.as_posix())
    assert read_eval_log(log_info).status == "cancelled"


def test_eval_retry_cli_cancelled_run_exits_nonzero(tmp_path: Path) -> None:
    """A retry that returns a cancelled log exits non-zero."""
    log_dir = tmp_path / "logs"
    first = run_eval_cli(
        [
            "tests/test_eval_config.py@cancel_cli_task",
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir.as_posix(),
            "--display",
            "none",
        ]
    )
    assert first.exit_code != 0
    (log_info,) = list_eval_logs(log_dir.as_posix())
    log = read_eval_log(log_info)
    assert log.status == "cancelled"

    with patch.object(cli_eval, "eval_retry", return_value=[log]):
        result = run_eval_retry_cli(
            [
                log_info.name,
                "--log-dir",
                log_dir.as_posix(),
                "--display",
                "none",
            ]
        )

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)


def test_eval_cli_cancelled_run_json_exits_nonzero_without_done(
    tmp_path: Path,
) -> None:
    """`inspect eval --json` emits no `done` record and exits non-zero on cancel."""
    log_dir = tmp_path / "logs"
    result = run_eval_cli(
        [
            "tests/test_eval_config.py@cancel_cli_task",
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir.as_posix(),
            "--json",
        ]
    )

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert '"event": "done"' not in result.output
    assert '"event": "done"' not in result.stdout
    (log_info,) = list_eval_logs(log_dir.as_posix())
    assert read_eval_log(log_info).status == "cancelled"


def test_eval_retry_cli_cancelled_run_json_exits_nonzero_without_done(
    tmp_path: Path,
) -> None:
    """`inspect eval-retry --json` emits no `done` record and exits non-zero on cancel."""
    log_dir = tmp_path / "logs"
    first = run_eval_cli(
        [
            "tests/test_eval_config.py@cancel_cli_task",
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir.as_posix(),
            "--display",
            "none",
        ]
    )
    assert first.exit_code != 0
    (log_info,) = list_eval_logs(log_dir.as_posix())
    log = read_eval_log(log_info)
    assert log.status == "cancelled"

    with patch.object(cli_eval, "eval_retry", return_value=[log]):
        result = run_eval_retry_cli(
            [
                log_info.name,
                "--log-dir",
                log_dir.as_posix(),
                "--json",
            ]
        )

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert '"event": "done"' not in result.output
    assert '"event": "done"' not in result.stdout


@task
def eval_config_failing_error_flags_task() -> Task:
    """Always errors, with the positive error flags set in its own definition.

    Produces a retryable (errored) log carrying score_on_error / continue_on_fail
    so `inspect eval-retry` can be checked for preserving them.
    """
    return Task(
        solver=[eval_config_always_error_solver()],
        score_on_error=True,
        continue_on_fail=True,
    )


def check_log(log: EvalLog, color="purple", check_model_roles=False) -> None:
    assert log.eval.config.epochs == 2
    assert log.eval.task_args["color"] == color
    assert log.eval.model_args["foo"] == "bar"
    if log.eval.model_roles and check_model_roles:
        grader = log.eval.model_roles["grader"]
        assert not isinstance(grader, list)
        assert grader.config.temperature == 0.5
        assert grader.config.max_tokens == 1000
        assert grader.model == "mockllm/model"
    if log.eval.solver_args:
        assert log.eval.solver_args["shape"] == "square"


TEST_EVAL_CONFIG_PATH = Path("tests/test_eval_config")


def config_path(file: str) -> str:
    return (TEST_EVAL_CONFIG_PATH / file).as_posix()


def test_run_config_reconstructs_token_limit():
    """eval_config.token_limit_type must not be forwarded as a generate option.

    Export writes the metering type next to the numeric limit. eval() accepts
    one token_limit argument, so the two fields are combined the same way
    epochs and epochs_reducer are.
    """
    output = RunConfigInput.model_validate(
        {"eval_config": {"token_limit": 1000, "token_limit_type": "output"}}
    ).to_params()
    assert output["token_limit"] == TokenLimit(tokens=1000, type="output")
    assert "token_limit_type" not in output

    explicit_all = RunConfigInput.model_validate(
        {"eval_config": {"token_limit": 1000, "token_limit_type": "all"}}
    ).to_params()
    assert explicit_all["token_limit"] == 1000
    assert "token_limit_type" not in explicit_all

    omitted = RunConfigInput.model_validate(
        {"eval_config": {"token_limit": 1000}}
    ).to_params()
    assert omitted["token_limit"] == 1000
    assert "token_limit_type" not in omitted

    # A type without a numeric limit is not a token limit and must not leak.
    type_only = RunConfigInput.model_validate(
        {"eval_config": {"token_limit_type": "output"}}
    ).to_params()
    assert "token_limit" not in type_only
    assert "token_limit_type" not in type_only


def test_run_config_cli_replays_output_token_limit():
    """`--run-config` must not treat token_limit_type as a generate option.

    export-config writes the metering type next to the numeric limit. Replaying
    that file is the failure reported in #5602.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        run_config = Path(temp_dir) / "run.yaml"
        log_dir = Path(temp_dir) / "logs"
        run_config.write_text(
            """
task: tests/test_eval_config.py@eval_config_task
model: mockllm/model
eval_config:
  token_limit: 1000
  token_limit_type: output
  limit: 1
""".strip()
        )
        result = run_eval_cli(
            [
                "--run-config",
                run_config.as_posix(),
                "--log-dir",
                log_dir.as_posix(),
            ]
        )
        assert_cli_success(result)
        log = read_eval_log(list_eval_logs(log_dir.as_posix())[0])
        assert log.eval.config.token_limit == 1000
        assert log.eval.config.token_limit_type == "output"
