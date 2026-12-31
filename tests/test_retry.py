import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Generator, Literal, cast

import pytest
import test_helpers.utils
from test_helpers.utils import (
    changing_named_scorer_failing_once_task,
    failing_once_solver,
    failing_task,
    failing_task_deterministic,
    named_scorers_failing_once_task,
    skip_if_no_docker,
    written_text,
)

from inspect_ai import (
    Task,
    enqueue_task,
    eval,
    eval_retry,
    samples_from_handle,
    task,
    task_with,
)
from inspect_ai._util.error import PrerequisiteError
from inspect_ai.approval import Approval, ApprovalPolicy, Approver, approver
from inspect_ai.dataset import Sample
from inspect_ai.log import (
    EvalLog,
    ProvenanceData,
    invalidate_samples,
    list_eval_logs,
    read_eval_log,
    read_eval_log_samples,
    retryable_eval_logs,
    write_eval_log,
)
from inspect_ai.model import (
    ChatMessage,
    ChatMessageTool,
    GenerateConfig,
    Model,
    ModelConfig,
    get_model,
)
from inspect_ai.model._model_info import clear_model_info_cache
from inspect_ai.model._providers.mockllm import MockLLM
from inspect_ai.review import Review, Reviewer, ReviewPolicy, reviewer
from inspect_ai.scorer import (
    Score,
    Scorer,
    Target,
    accuracy,
    exact,
    grouped,
    match,
    scorer,
    stderr,
)
from inspect_ai.solver import Generate, Solver, SolverSpec, TaskState, generate, solver
from inspect_ai.tool import MCPServerConfigHTTP, ToolCall, ToolCallView, ToolResult
from inspect_ai.util import (
    ExecResult,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxEnvironmentSpec,
    sandboxenv,
)
from inspect_ai.util._sandbox.registry import registry_find_sandboxenv
from inspect_ai.viewer import TaskSamplesView, ViewerConfig


def test_eval_retry():
    # run eval with a solver that fails 2/3 times
    log = eval(failing_task, limit=1, model="mockllm/model")[0]

    # note the task id so we can be certain it remains the same
    task_id = log.eval.task_id

    # retry until we succeed (confirming the task_id is stable)
    while log.status != "success":
        log = eval_retry(log)[0]
        assert log.eval.task_id == task_id


def test_eval_retryable():
    with tempfile.TemporaryDirectory() as log_dir:
        # run eval with a solver that fails 2/3 of the time
        log = eval(tasks=failing_task, limit=1, model="mockllm/model", log_dir=log_dir)[
            0
        ]

        # note the task id so we can be certain it remains the same
        task_id = log.eval.task_id

        # retry until we succeed (confirming the task_id is stable)
        retryable = retryable_eval_logs(list_eval_logs(log_dir))
        while len(retryable) > 0:
            assert len(retryable) == 1
            assert retryable[0].task_id == task_id
            eval_retry(retryable, log_dir=log_dir)
            retryable = retryable_eval_logs(list_eval_logs(log_dir))


@solver
def _raise_solver():
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        raise ValueError("failed")

    return solve


@solver
def _feeding_solver():
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        [handle] = enqueue_task(
            Task(
                dataset=samples_from_handle(),
                solver=_raise_solver(),
                fail_on_error=True,
                name="fed",
            )
        )
        await handle.enqueue_sample(Sample(input="x"))
        await handle.result()
        raise ValueError("creator failed")

    return solve


@task
def creator() -> Task:
    return Task(dataset=[Sample(input="x")], solver=_feeding_solver())


def test_eval_retryable_leaves_out_fed_task_logs(tmp_path: Path) -> None:
    log_dir = str(tmp_path)
    logs = eval(creator(), model="mockllm/model", log_dir=log_dir)
    assert sorted((log.eval.task, log.status) for log in logs) == [
        ("creator", "error"),
        ("fed", "error"),
    ]

    retryable = retryable_eval_logs(list_eval_logs(log_dir))
    assert [read_eval_log(log, header_only=True).eval.task for log in retryable] == [
        "creator"
    ]
    retried = eval_retry(retryable, log_dir=log_dir)
    assert "creator" in [log.eval.task for log in retried]


@task
def mytask():
    return Task(name="custom-task-name", solver=[])


_RELABEL_FAIL_FLAG = "INSPECT_TEST_RELABEL_FAIL_FLAG"


@solver
def relabel_category_fail_once() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        flag = Path(os.environ[_RELABEL_FAIL_FLAG])
        if state.sample_id == 4 and not flag.exists():
            flag.touch()
            raise RuntimeError("fail sample 4 on the first run")
        state.metadata["category"] = "relabelled"
        return state

    return solve


@scorer(metrics=[grouped(accuracy(), "category"), stderr(cluster="category")])
def correct_for_odd_ids() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value="C" if state.sample_id in (1, 3) else "I")

    return score


@task
def relabelled_category_task() -> Task:
    return Task(
        dataset=[
            Sample(id=id, input="a", metadata={"category": category})
            for id, category in [(1, "x"), (2, "y"), (3, "x"), (4, "y")]
        ],
        solver=relabel_category_fail_once(),
        scorer=correct_for_odd_ids(),
    )


def test_eval_retry_reused_samples_match_a_fresh_run_when_a_solver_changes_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Samples reused by a retry give metrics the final metadata, as a fresh run does."""
    flag = tmp_path / "failed_once"
    monkeypatch.setenv(_RELABEL_FAIL_FLAG, str(flag))
    flag.touch()
    fresh = eval(
        relabelled_category_task(),
        model="mockllm/model",
        log_dir=str(tmp_path / "fresh"),
    )[0]
    flag.unlink()
    log = eval(
        relabelled_category_task(),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        fail_on_error=False,
    )[0]
    assert log.samples is not None
    assert len([s for s in log.samples if s.error is None]) == 3

    retried = eval_retry(log, log_dir=str(tmp_path / "logs"))[0]
    assert retried.status == "success"
    assert retried.results is not None
    assert fresh.results is not None
    metrics = retried.results.scores[0].metrics
    assert {k: m.value for k, m in metrics.items()} == {
        k: m.value for k, m in fresh.results.scores[0].metrics.items()
    }
    # grouped by the solver's category: one cluster, so the stderr is 0
    assert {k: m.value for k, m in metrics.items()} == {
        "relabelled": 0.5,
        "all": 0.5,
        "stderr": 0.0,
    }


def test_eval_retry_with_task_name():
    log = eval(mytask())[0]
    log = eval_retry(log)[0]


def test_eval_retry_keeps_logged_sandbox_override():
    log = eval(
        failing_task_deterministic([True]), sandbox="local", model="mockllm/model"
    )[0]
    assert log.status == "error"

    retried = eval_retry(log)[0]

    assert retried.eval.sandbox == SandboxEnvironmentSpec("local")


@pytest.mark.parametrize("credentials_of", ["model", "role", "eval"])
def test_eval_retry_refuses_redacted_credentials(
    tmp_path: Path, credentials_of: str
) -> None:
    header = {"Authorization": "Bearer secret"}
    with_credentials = get_model(
        "mockllm/model",
        base_url="https://user:secret@model-test.invalid/v1",
        config=GenerateConfig(extra_headers=header),
        default_headers={"X-Api-Key": "secret", "X-Team": "evals"},
    )
    without = get_model("mockllm/model")
    log = eval(
        failing_task_deterministic([True]),
        model=with_credentials if credentials_of == "model" else without,
        model_roles={
            "grader": with_credentials if credentials_of == "role" else without
        },
        extra_headers=header if credentials_of == "eval" else None,
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"

    # the log does not record the credentials, so a retry cannot send them
    with pytest.raises(PrerequisiteError) as ex:
        eval_retry(log.location, log_dir=str(tmp_path))
    message = str(ex.value.message)
    assert "extra_headers.Authorization" in message
    if credentials_of == "eval":
        # headers and model args can be given again
        assert "--extra-headers" in message
    else:
        assert "base_url" in message
        assert "model_args.default_headers.X-Api-Key" in message
        # a base URL cannot, so the refusal does not suggest it
        assert "run the eval again" in message
        assert "--extra-headers" not in message
    assert "X-Team" not in message and "secret" not in message

    # it is refused before a log is started or a sample runs
    assert len(list_eval_logs(str(tmp_path))) == 1


@solver
def _asks_helper(helper: Model):
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if os.environ.get("HELPER_OUTAGE"):
            raise RuntimeError("outage")
        await helper.generate("Say hello")
        return state

    return solve


@task
def _task_with_helper(helper: Model, mask: str) -> Task:
    return Task(
        dataset=[Sample(input=f"Replace names with {mask}", target="hello")],
        solver=_asks_helper(helper),
    )


@pytest.mark.parametrize("credential", [True, False])
def test_eval_retry_with_model_argument(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, credential: bool
) -> None:
    monkeypatch.setenv("HELPER_OUTAGE", "1")
    model_args: dict[str, Any] = {"auth_token": "secret"} if credential else {}
    helper = get_model("mockllm/helper", **model_args)
    log = eval(
        _task_with_helper(helper, mask="<redacted>"),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"

    # the model is created from the log, which does not record its credentials:
    # it refuses its first request. An argument that is not a credential is
    # replayed as it was, whatever its text.
    monkeypatch.delenv("HELPER_OUTAGE")
    retried = eval_retry(log.location, log_dir=str(tmp_path))[0]
    if credential:
        assert retried.status == "error" and retried.error is not None
        assert "model_args.auth_token" in retried.error.message
        assert "secret" not in retried.error.message
    else:
        assert retried.status == "success"


def test_eval_retry_of_older_log_redacts_model_argument(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HELPER_OUTAGE", "1")
    log = eval(
        _task_with_helper(get_model("mockllm/helper", auth_token="SECRET"), mask="x"),
        model="mockllm/model",
        log_dir=str(tmp_path),
        log_format="json",
    )[0]
    monkeypatch.delenv("HELPER_OUTAGE")

    # a log written before credentials were redacted records the credential
    # of a model passed as an argument, and a retry replays that argument
    older = tmp_path / "older.json"
    older.write_text(Path(log.location).read_text().replace("<redacted>", "SECRET"))

    retried = eval_retry(str(older), log_dir=str(tmp_path / "retried"))[0]
    assert retried.status == "success"
    assert "SECRET" not in Path(retried.location).read_text()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, Any]]:
    """The model, headers and model args of each request mockllm receives."""
    requests: list[tuple[str, Any, Any]] = []
    generate = MockLLM.generate

    async def record(
        self: MockLLM, input: Any, tools: Any, tool_choice: Any, config: GenerateConfig
    ) -> Any:
        requests.append((self.model_name, config.extra_headers, self.model_args))
        return await generate(self, input, tools, tool_choice, config)

    monkeypatch.setattr(MockLLM, "generate", record)
    return requests


@solver
def _fails_in_outage():
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if os.environ.get("RETRY_OUTAGE"):
            raise RuntimeError("outage")
        return await generate(state)

    return solve


@scorer(metrics=[accuracy()])
def _asks_grader():
    async def score(state: TaskState, target: Target) -> Score:
        await get_model(role="grader").generate("Grade this")
        return Score(value=1)

    return score


@task
def _graded_task(own_credentials: bool = False) -> Task:
    return Task(
        dataset=[Sample(input="Say hello", target="hello")],
        solver=_fails_in_outage(),
        scorer=_asks_grader(),
        config=GenerateConfig(
            extra_headers={"X-Api-Key": "TASK-HEADER-SECRET", "X-Team": "evals"}
            if own_credentials
            else None
        ),
        model_roles={"grader": get_model("mockllm/grader", auth_token="TASK-SECRET")}
        if own_credentials
        else None,
    )


def _log_of_outage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, task: Task, **eval_args: Any
) -> EvalLog:
    """The log of an eval that failed before any request, to retry afterwards."""
    monkeypatch.setenv("RETRY_OUTAGE", "1")
    log = eval(task, log_dir=str(tmp_path), **eval_args)[0]
    monkeypatch.delenv("RETRY_OUTAGE")
    assert log.status == "error"
    return log


def test_eval_retry_with_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent: list[tuple[str, Any, Any]]
) -> None:
    logs = [
        _log_of_outage(
            monkeypatch,
            tmp_path,
            _graded_task(),
            model=get_model(
                "mockllm/model",
                auth_token="ARG-SECRET",
                default_headers={"X-Api-Key": "NESTED-SECRET", "X-Team": "evals"},
            ),
            extra_headers={"Authorization": "Bearer HEADER-SECRET", "X-Trace": "a"},
        )
        for _ in range(2)
    ]

    # each log takes the credentials it has as redacted; nothing else that is
    # supplied is added to the logged settings or changes them
    read_logs = [read_eval_log(log.location) for log in logs]
    retried = eval_retry(
        read_logs,
        log_dir=str(tmp_path),
        extra_headers={
            "authorization": "Bearer HEADER-SECRET",
            "X-Trace": "changed",
            "X-Other-Key": "UNUSED-SECRET",
        },
        model_args={
            "auth_token": "ARG-SECRET",
            "default_headers": {"X-Api-Key": "NESTED-SECRET", "X-Team": "changed"},
            "other_token": "UNUSED-SECRET",
        },
    )
    assert [log.status for log in retried] == ["success", "success"]
    assert sent == 4 * [
        (
            "model",
            {"Authorization": "Bearer HEADER-SECRET", "X-Trace": "a"},
            {
                "auth_token": "ARG-SECRET",
                "default_headers": {"X-Api-Key": "NESTED-SECRET", "X-Team": "evals"},
            },
        )
    ]

    # the logs of the retries don't record them either, and the logs that were
    # passed are not changed
    assert "SECRET" not in written_text(tmp_path)
    for log in read_logs:
        assert log.eval.model_args["auth_token"] == "<redacted>"
        assert log.plan.config.extra_headers == {
            "Authorization": "<redacted>",
            "X-Trace": "a",
        }


def test_eval_retry_with_role_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent: list[tuple[str, Any, Any]]
) -> None:
    def grader(name: str, team: str, temperature: float) -> Model:
        return get_model(
            f"mockllm/{name}",
            auth_token="ARG-SECRET",
            config=GenerateConfig(
                temperature=temperature,
                extra_headers={"X-Api-Key": "HEADER-SECRET", "X-Team": team},
            ),
        )

    log = _log_of_outage(
        monkeypatch,
        tmp_path,
        _graded_task(),
        model="mockllm/model",
        model_roles={"grader": grader("grader", "evals", 0.5)},
    )

    # a role does not take what is supplied for the evaluated model, and the
    # refusal says how to supply them
    with pytest.raises(PrerequisiteError) as ex:
        eval_retry(
            log.location,
            log_dir=str(tmp_path),
            extra_headers={"X-Api-Key": "HEADER-SECRET"},
            model_args={"auth_token": "ARG-SECRET"},
        )
    assert sent == []
    for option in ["--extra-headers", "-M", "--model-role"]:
        assert option in str(ex.value.message)

    # only the credentials of the supplied model are used
    retried = eval_retry(
        log.location,
        log_dir=str(tmp_path),
        model_roles={"grader": grader("other", "changed", 1.0)},
    )[0]
    assert retried.status == "success"
    assert sent[-1] == (
        "grader",
        {"X-Api-Key": "HEADER-SECRET", "X-Team": "evals"},
        {"auth_token": "ARG-SECRET"},
    )
    assert retried.eval.model_roles is not None
    role = retried.eval.model_roles["grader"]
    assert isinstance(role, ModelConfig)
    assert role.model == "mockllm/grader" and role.config.temperature == 0.5
    assert "SECRET" not in written_text(tmp_path)


def test_eval_retry_with_credentials_for_several_role_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    graders = [
        get_model("mockllm/grader", auth_token="SECRET"),
        get_model("mockllm/other"),
    ]

    def retry_of(logged: Model | list[Model], supplied: Model | list[Model]) -> EvalLog:
        log = _log_of_outage(
            monkeypatch,
            tmp_path,
            _graded_task(),
            model="mockllm/model",
            model_roles={"grader": logged},
        )
        return eval_retry(
            log.location, log_dir=str(tmp_path), model_roles={"grader": supplied}
        )[0]

    # one model can't be matched with another by position or by name
    with pytest.raises(PrerequisiteError, match="not supported"):
        retry_of(logged=graders[0], supplied=graders)
    with pytest.raises(PrerequisiteError, match="not supported"):
        retry_of(logged=graders, supplied=graders[0])

    # a role with no redacted credentials is not looked at
    assert retry_of(logged=graders[1], supplied=graders).status == "success"


def test_eval_retry_does_not_take_credentials_from_the_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent: list[tuple[str, Any, Any]]
) -> None:
    # the reloaded task has its own header and role model, but the log does not
    # say whether the eval used them or values its caller gave in their place
    log = _log_of_outage(
        monkeypatch, tmp_path, _graded_task(own_credentials=True), model="mockllm/model"
    )
    with pytest.raises(PrerequisiteError, match="extra_headers.X-Api-Key"):
        eval_retry(log.location, log_dir=str(tmp_path))
    with pytest.raises(PrerequisiteError, match="mockllm/grader.*auth_token"):
        eval_retry(
            log.location,
            log_dir=str(tmp_path),
            extra_headers={"X-Api-Key": "HEADER-SECRET"},
        )
    assert sent == []

    retried = eval_retry(
        log.location,
        log_dir=str(tmp_path),
        extra_headers={"X-Api-Key": "HEADER-SECRET"},
        model_roles={"grader": get_model("mockllm/grader", auth_token="ARG-SECRET")},
    )[0]
    assert retried.status == "success"
    assert sent == [
        ("model", {"X-Api-Key": "HEADER-SECRET", "X-Team": "evals"}, {}),
        ("grader", None, {"auth_token": "ARG-SECRET"}),
    ]
    assert "SECRET" not in written_text(tmp_path)


_KEYED_BASE_URL = "https://model-test.invalid/v1?api-key=secret"


@task
def _task_with_its_own_model(model: Model | None = None) -> Task:
    # the task's own code creates its model, unless the task is given one
    return Task(
        dataset=[Sample(input="Say hello", target="hello")],
        solver=_fails_in_outage(),
        model=model or get_model("mockllm/model", base_url=_KEYED_BASE_URL),
    )


@pytest.mark.parametrize("model_from", ["task code", "task argument"])
def test_eval_retry_with_redacted_base_url_of_the_task_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model_from: str
) -> None:
    model = (
        get_model("mockllm/model", base_url=_KEYED_BASE_URL)
        if model_from == "task argument"
        else None
    )
    log = _log_of_outage(monkeypatch, tmp_path, _task_with_its_own_model(model))
    assert log.eval.model_base_url == "https://model-test.invalid/v1?api-key=<redacted>"

    if model_from == "task code":
        # a retry runs the task's code again, and that creates the model
        retried = eval_retry(log.location, log_dir=str(tmp_path))[0]
        assert retried.status == "success"
    else:
        # a model passed as an argument is created from the log
        with pytest.raises(PrerequisiteError, match="base_url"):
            eval_retry(log.location, log_dir=str(tmp_path))
    assert "secret" not in written_text(tmp_path)


def test_eval_retry_with_credentials_after_recovery(
    sent: list[tuple[str, Any, Any]],
) -> None:
    with tempfile.TemporaryDirectory() as log_dir:
        headers = {"Authorization": "Bearer HEADER-SECRET"}
        model = get_model(
            "mockllm/model",
            auth_token="ARG-SECRET",
            config=GenerateConfig(extra_headers=headers),
        )
        started_log, buffer = _setup_crashed_retry_log(log_dir, model=model)
        try:
            retried = eval_retry(
                started_log.location,
                log_dir=log_dir,
                extra_headers=headers,
                model_args={"auth_token": "ARG-SECRET"},
            )[0]
            assert retried.status == "success"
            assert sent and all(
                request == ("model", headers, {"auth_token": "ARG-SECRET"})
                for request in sent
            )
        finally:
            buffer.cleanup()


def test_eval_retry_command_with_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sent: list[tuple[str, Any, Any]]
) -> None:
    from click.testing import CliRunner

    from inspect_ai._cli.eval import eval_retry_command

    log = _log_of_outage(
        monkeypatch,
        tmp_path,
        _graded_task(),
        model=get_model("mockllm/model", auth_token="ARG-SECRET"),
        model_roles={"grader": get_model("mockllm/grader", auth_token="ROLE-SECRET")},
        extra_headers={"Authorization": "Bearer HEADER-SECRET"},
    )
    role = 'grader={"model":"mockllm/grader","model_args":{"auth_token":"ROLE-SECRET"}}'
    args = [log.location, "--log-dir", str(tmp_path), "--display", "none"]
    args += ["-M", "auth_token=ARG-SECRET", "--model-role", role]
    args += ["--extra-headers", '{"Authorization": "Bearer HEADER-SECRET"}']

    result = CliRunner().invoke(eval_retry_command, args)
    assert result.exit_code == 0, f"{result.output}\n{result.exception}"
    assert sent == [
        (
            "model",
            {"Authorization": "Bearer HEADER-SECRET"},
            {"auth_token": "ARG-SECRET"},
        ),
        ("grader", None, {"auth_token": "ROLE-SECRET"}),
    ]
    assert "SECRET" not in result.output


@pytest.mark.parametrize(
    ["option", "eval_variable"],
    [
        ("m", "INSPECT_EVAL_MODEL_ARGS"),
        ("extra_headers", "INSPECT_EVAL_EXTRA_HEADERS"),
        ("model_role", "INSPECT_EVAL_MODEL_ROLE"),
    ],
)
def test_eval_retry_command_credentials_are_not_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, option: str, eval_variable: str
) -> None:
    import click

    from inspect_ai._cli.main import inspect

    # neither the variable `inspect eval` reads for the option, nor the one
    # Click derives for this command from the root's prefix
    monkeypatch.setenv(eval_variable, "SECRET")
    monkeypatch.setenv(f"INSPECT_EVAL_RETRY_{option.upper()}", "SECRET")

    command = inspect.commands["eval-retry"]
    root = click.Context(inspect, info_name="inspect", auto_envvar_prefix="INSPECT")
    context = click.Context(command, info_name="eval-retry", parent=root)
    assert context.auto_envvar_prefix == "INSPECT_EVAL_RETRY"
    param = next(param for param in command.params if param.name == option)
    assert param.resolve_envvar_value(context) is None


@task
def hello_world():
    return Task(
        dataset=[
            Sample(
                input="Just reply with Hello World",
                target="Hello World",
            )
        ],
        solver=[generate()],
        scorer=exact(),
    )


def test_eval_retry_with_model_generate_config():
    generate_config = GenerateConfig(
        seed=42,
        temperature=0.7,
        top_p=0.95,
        max_connections=1,
    )
    model = get_model(
        model="mockllm/model",
        config=generate_config,
    )

    log = eval(
        model=model,
        tasks=hello_world(),
    )[0]

    assert log.status == "success"
    assert log.eval.model_generate_config == generate_config

    log = eval_retry(log)[0]
    assert log.status == "success"
    assert log.eval.model_generate_config == generate_config


def test_eval_retry_preserves_token_limit_type():
    log = eval(
        model="mockllm/model",
        tasks=hello_world(),
        token_limit="output:1m",
    )[0]

    assert log.status == "success"
    assert log.eval.config.token_limit == 1_000_000
    assert log.eval.config.token_limit_type == "output"

    log = eval_retry(log)[0]
    assert log.status == "success"
    assert log.eval.config.token_limit == 1_000_000
    assert log.eval.config.token_limit_type == "output"


@pytest.mark.parametrize(
    ("logged_transient", "max_retries", "max_transient_retries"),
    [(1, 0, None), (1, None, 0), (0, None, None)],
)
def test_eval_retry_honors_zero_max_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    logged_transient: int,
    max_retries: int | None,
    max_transient_retries: int | None,
) -> None:
    """A zero override stops the retry, and so does a logged zero transient limit."""
    original = eval(
        tasks=hello_world(),
        model="mockllm/model",
        max_retries=2,
        max_transient_retries=logged_transient,
        log_dir=str(tmp_path),
        display="none",
    )[0]
    original = read_eval_log(original.location)
    assert original.plan.config.max_retries == 2
    assert original.plan.config.max_transient_retries == logged_transient
    original = invalidate_samples(
        original,
        sample_uuids="all",
        provenance=ProvenanceData(author="test"),
    )

    attempts = 0

    async def retryable_failure(*args: object, **kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("retryable failure")

    monkeypatch.setattr(MockLLM, "generate", retryable_failure)
    monkeypatch.setattr(MockLLM, "should_retry", lambda _self, _ex: True)

    retried = eval_retry(
        original,
        max_retries=max_retries,
        max_transient_retries=max_transient_retries,
        log_dir=str(tmp_path),
        display="none",
    )[0]

    assert retried.status == "error"
    assert retried.plan.config.max_retries == (
        max_retries if max_retries is not None else 2
    )
    assert retried.plan.config.max_transient_retries == (
        max_transient_retries if max_transient_retries is not None else logged_transient
    )
    assert attempts == 1


def test_eval_transient_retry_limit_reaches_a_role_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role model generates with the eval's transient limit."""
    from inspect_ai.model import ModelOutput

    grader = get_model("mockllm/model", memoize=False)
    attempts = 0

    async def fails_once(*args: object, **kwargs: object) -> ModelOutput:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient failure")
        return ModelOutput.from_content("mockllm/model", "ok")

    monkeypatch.setattr(grader.api, "generate", fails_once)
    monkeypatch.setattr(grader.api, "should_retry", lambda ex: True)

    @solver
    def ask_grader() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await get_model(role="grader").generate("hi")
            return state

        return solve

    [log] = eval(
        Task(dataset=[Sample(input="hi")], solver=ask_grader()),
        model="mockllm/model",
        model_roles={"grader": grader},
        max_transient_retries=0,
        log_dir=str(tmp_path),
        display="none",
    )
    assert log.status == "error"
    assert attempts == 1


def test_transient_retry_limit_round_trips_in_the_log(tmp_path: Path) -> None:
    import json

    from inspect_ai.event._model import ModelEvent

    log = eval(
        Task(dataset=[Sample(input="hi")]),
        model=get_model(
            "mockllm/model",
            config=GenerateConfig(max_transient_retries=0),
            memoize=False,
        ),
        model_roles={
            "grader": get_model(
                "mockllm/model",
                config=GenerateConfig(max_transient_retries=1),
                memoize=False,
            )
        },
        max_transient_retries=0,
        log_dir=str(tmp_path),
        log_format="json",
        display="none",
    )[0]

    def limits(log: EvalLog) -> list[int | None]:
        assert log.samples is not None and log.eval.model_roles is not None
        [event] = [e for e in log.samples[0].events if isinstance(e, ModelEvent)]
        grader = log.eval.model_roles["grader"]
        assert not isinstance(grader, list)
        return [
            log.plan.config.max_transient_retries,
            log.eval.model_generate_config.max_transient_retries,
            grader.config.max_transient_retries,
            event.config.max_transient_retries,
        ]

    assert limits(read_eval_log(log.location)) == [0, 0, 1, 0]

    # a log written before the field existed reads it as unset
    def without_field(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: without_field(member)
                for key, member in value.items()
                if key != "max_transient_retries"
            }
        if isinstance(value, list):
            return [without_field(member) for member in value]
        return value

    older = tmp_path / "older.json"
    older.write_text(
        json.dumps(without_field(json.loads(Path(log.location).read_text())))
    )
    assert "max_transient_retries" not in older.read_text()
    assert limits(read_eval_log(older.as_posix())) == [None, None, None, None]


@solver
def failing_solver():
    async def solve(state: TaskState, generate) -> TaskState:
        raise ValueError("Eval failed!")

    return solve


@skip_if_no_docker
@pytest.mark.slow
def test_eval_retry_resolves_relative_sandbox_paths():
    """Test that eval-retry correctly resolves relative sandbox config paths.

    This test verifies that when a task uses a relative path for its sandbox
    config (e.g., "compose.yaml"), eval-retry resolves it relative to the
    task file's directory, not the current working directory.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        task_dir = Path(tmpdir) / "my_task"
        task_dir.mkdir()

        compose_file = task_dir / "compose.yaml"
        compose_file.write_text(
            """services:
  default:
    image: "python:3.12-slim"
    command: "tail -f /dev/null"
    init: true
    network_mode: none
"""
        )

        task_file = task_dir / "task.py"
        task_file.write_text(
            """from inspect_ai import Task, task
from inspect_ai.dataset import Sample

@task
def my_task():
    return Task(
        dataset=[Sample(input="test")],
        sandbox=("docker", "compose.yaml"),
    )
"""
        )

        # Change to tmpdir (different from task_dir) to ensure CWD != task dir
        eval_wd = os.getcwd()
        try:
            os.chdir(tmpdir)

            # Run eval with a failing solver (limit to 1 sample)
            log = eval(
                f"{task_file}@my_task",
                solver=failing_solver(),
                model="mockllm/model",
                limit=1,
            )[0]

            assert log.status == "error"

            # Verify sandbox config was stored as relative path in log
            assert log.eval.sandbox is not None
            assert log.eval.sandbox.config == "compose.yaml"

            # Now retry from tmpdir (not task_dir)
            # This should work because eval-retry resolves relative to task file
            # eval_retry uses model and solver from the log
            log = eval_retry(log)[0]

            # If we get here without Docker errors, the path was resolved correctly
            # (The eval will still fail due to our failing_solver, but that's expected)
            assert log.status == "error"
            if log.error:
                assert "Error reading docker config" not in log.error.message

        finally:
            os.chdir(eval_wd)


@sandboxenv(name="retry_probe")
class RetryProbeSandbox(SandboxEnvironment):
    """Records the config each task_init receives."""

    task_init_configs: list[SandboxEnvironmentConfigType | None] = []

    @classmethod
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        cls.task_init_configs.append(config)

    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        return {"default": cls()}

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        pass

    async def exec(self, *args: Any, **kwargs: Any) -> ExecResult[str]:
        raise NotImplementedError

    async def write_file(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError

    async def read_file(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


@pytest.mark.parametrize("config", ['{"image": "python:3.12"}', "probe.json"])
def test_eval_retry_sandbox_config_from_another_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    """A retry from a log gives task_init the config the first run gave it.

    The task file is in its own directory, and the first run and the retry
    each run from a different working directory. An inline-JSON config
    reaches both task_init calls unchanged; a relative config file beside the
    task file reaches both as that file's absolute path.
    """
    task_dir = (tmp_path / "task").resolve()
    task_dir.mkdir()
    (task_dir / "probe.json").write_text("{}")
    task_file = task_dir / "probe_task.py"
    task_file.write_text(
        f"""from inspect_ai import Task, task
from inspect_ai.dataset import Sample


@task
def probe_task():
    return Task(dataset=[Sample(input="x")], sandbox=("retry_probe", {config!r}))
"""
    )
    first_wd = tmp_path / "first"
    retry_wd = tmp_path / "retry"
    first_wd.mkdir()
    retry_wd.mkdir()
    # the provider registered under the name: loading this module again from a
    # task file (as other tests here do) registers another copy of the class
    probe = cast(type[RetryProbeSandbox], registry_find_sandboxenv("retry_probe"))
    probe.task_init_configs = []

    monkeypatch.chdir(first_wd)
    log = eval(
        f"{task_file.as_posix()}@probe_task",
        solver=failing_solver(),
        model="mockllm/model",
        log_dir=(tmp_path / "logs").as_posix(),
    )[0]
    assert log.status == "error"

    monkeypatch.chdir(retry_wd)
    retried = eval_retry(log, log_dir=(tmp_path / "logs").as_posix())[0]
    assert retried.status == "error"

    expected = config if config.startswith("{") else (task_dir / config).as_posix()
    assert probe.task_init_configs == [expected, expected]


def test_invalidation(tmp_path: Path):
    @task
    def task_for_invalidation():
        return Task(
            dataset=[
                Sample(input=f"Just reply with {idx_sample}", target="Hello World")
                for idx_sample in range(10)
            ],
            solver=[generate()],
            scorer=exact(),
        )

    model = get_model(model="mockllm/model")
    (log,) = eval(tasks=[task_for_invalidation()], model=model, log_dir=str(tmp_path))

    assert log.status == "success"
    log = read_eval_log(log.location)
    assert log.samples is not None
    invalid_sample_uuid = str(log.samples[0].uuid)
    log = invalidate_samples(
        log,
        sample_uuids=[invalid_sample_uuid],
        provenance=ProvenanceData(author="test_person", reason="test_reason"),
    )
    write_eval_log(log, location=log.location)

    (log_retried,) = eval_retry(log.location)
    assert log_retried.status == "success"
    assert log_retried.eval.eval_id != log.eval.eval_id
    assert log_retried.samples is not None
    assert len(log_retried.samples) == 10
    new_uuids = {sample.uuid for sample in log_retried.samples}
    old_uuids = {sample.uuid for sample in log.samples or []}
    assert len(new_uuids) == len(old_uuids)
    assert new_uuids != old_uuids
    reused_uuids = old_uuids.intersection(new_uuids)
    assert reused_uuids == old_uuids - {invalid_sample_uuid}


def test_eval_retry_preserves_scorer_attribution(monkeypatch) -> None:
    # Restored (cached) samples must carry the same SampleScore.scorer
    # attribution as freshly executed samples. Regression: the cached path
    # previously omitted `scorer=` so restored scores had scorer=None and
    # were indistinguishable from solver-set scores in results aggregation.
    import inspect_ai._eval.task.run as run_mod

    captured: list[list[dict]] = []
    orig = getattr(run_mod, "eval_results")

    def spy(*args, **kwargs):
        scores = kwargs.get("scores", args[1] if len(args) > 1 else None)
        captured.append(list(scores))
        return orig(*args, **kwargs)

    monkeypatch.setattr(run_mod, "eval_results", spy)

    # 2 samples: first passes, second fails -> retry restores first from
    # cache and reruns second fresh
    log1 = eval(
        failing_task_deterministic([False, True]),
        model="mockllm/model",
        fail_on_error=False,
    )[0]
    assert log1.status == "success"
    captured.clear()

    log2 = eval_retry(log1)[0]
    assert log2.status == "success"

    by_id: dict[int, str | None] = {}
    for call_scores in captured:
        for d in call_scores:
            for ss in d.values():
                by_id[ss.sample_id] = ss.scorer

    assert 1 in by_id and 2 in by_id
    assert by_id[2] == "match", f"fresh sample scorer={by_id[2]!r}"
    assert by_id[1] == "match", f"restored sample scorer={by_id[1]!r}"


def test_eval_retry_attributes_reused_named_scores_to_their_scorer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reused score under a chosen name names its scorer, as a rerun sample's does."""
    import inspect_ai._eval.task.run as run_mod

    captured: list[list[dict[str, Any]]] = []
    orig = getattr(run_mod, "eval_results")

    def spy(*args: Any, **kwargs: Any) -> Any:
        scores = kwargs.get("scores", args[1] if len(args) > 1 else None)
        captured.append(list(scores or []))
        return orig(*args, **kwargs)

    monkeypatch.setattr(run_mod, "eval_results", spy)

    log1 = eval(
        named_scorers_failing_once_task(str(tmp_path / "failed")),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )[0]
    assert log1.status == "error"
    captured.clear()

    log2 = eval_retry(log1, log_dir=str(tmp_path / "logs"))[0]
    assert log2.status == "success"

    attributed = {
        (ss.sample_id, name): ss.scorer
        for sample_scores in captured[-1]
        for name, ss in sample_scores.items()
    }
    assert attributed == {
        (1, "strict"): "match",
        (1, "loose"): "includes",
        (2, "strict"): "match",
        (2, "loose"): "includes",
    }


def test_eval_retry_attributes_reused_named_score_to_the_scorer_that_produced_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reused score names the prior run's scorer when the task's scorer has changed."""
    import inspect_ai._eval.task.run as run_mod

    captured: list[list[dict[str, Any]]] = []
    orig = getattr(run_mod, "eval_results")

    def spy(*args: Any, **kwargs: Any) -> Any:
        scores = kwargs.get("scores", args[1] if len(args) > 1 else None)
        captured.append(list(scores or []))
        return orig(*args, **kwargs)

    monkeypatch.setattr(run_mod, "eval_results", spy)

    log1 = eval(
        changing_named_scorer_failing_once_task(str(tmp_path / "failed")),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )[0]
    assert log1.status == "error"
    captured.clear()

    log2 = eval_retry(log1, log_dir=str(tmp_path / "logs"))[0]
    assert log2.status == "success"

    attributed = {
        (ss.sample_id, name): ss.scorer
        for sample_scores in captured[-1]
        for name, ss in sample_scores.items()
    }
    assert attributed == {(1, "primary"): "match", (2, "primary"): "includes"}


def test_eval_retry_keeps_dict_score_names(tmp_path: Path) -> None:
    """A retry names reused and rerun samples' scores for the task's dict keys."""
    log1 = eval(
        named_scorers_failing_once_task(str(tmp_path / "failed")),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )[0]
    assert log1.status == "error"
    assert log1.samples is not None
    assert [(s.id, list(s.scores or {})) for s in log1.samples] == [
        (1, ["strict", "loose"]),
        (2, []),
    ]

    log2 = eval_retry(log1, log_dir=str(tmp_path / "logs"))[0]
    assert log2.status == "success"
    assert log2.samples is not None and log2.results is not None
    assert log2.eval.scorers is not None and log2.reductions is not None
    assert [(s.id, list(s.scores or {})) for s in log2.samples] == [
        (1, ["strict", "loose"]),
        (2, ["strict", "loose"]),
    ]
    assert [s.name for s in log2.results.scores] == ["strict", "loose"]
    assert [(r.scorer, len(r.samples)) for r in log2.reductions] == [
        ("strict", 2),
        ("loose", 2),
    ]
    assert [(s.name, s.score_name) for s in log2.eval.scorers] == [
        ("match", "strict"),
        ("includes", "loose"),
    ]


def test_eval_retry_scores_under_the_tasks_current_names(tmp_path: Path) -> None:
    """A retry reloads the task and scores the remaining samples under its names.

    Names applied with `task_with()` are not part of the task's definition, so
    a retry doesn't see them, as it doesn't see other `task_with()` changes.
    Reused samples keep the scores they have.
    """
    log1 = eval(
        task_with(
            named_scorers_failing_once_task(str(tmp_path / "failed")),
            scorer={"only": exact()},
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )[0]
    assert log1.status == "error"

    log2 = eval_retry(log1, log_dir=str(tmp_path / "logs"))[0]
    assert log2.status == "success"
    assert log2.samples is not None and log2.eval.scorers is not None
    assert [(s.id, list(s.scores or {})) for s in log2.samples] == [
        (1, ["only"]),
        (2, ["strict", "loose"]),
    ]
    assert [(s.name, s.score_name) for s in log2.eval.scorers] == [
        ("match", "strict"),
        ("includes", "loose"),
    ]


@task
def changing_scorers_task(marker: str) -> Task:
    """A task whose second sample fails once and whose scorers a test redefines.

    A retry runs this file again, so the definition is kept in a module that
    stays loaded.
    """
    return Task(
        dataset=[
            Sample(input="Say hello", target="hello", id=1),
            Sample(input="Say hello", target="hello", id=2),
        ],
        solver=[failing_once_solver(marker, sample_id=2), generate()],
        **getattr(test_helpers.utils, "changing_scorers_task_args"),
    )


def _run_then_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: dict[str, Any],
    retry: dict[str, Any],
) -> EvalLog:
    # "hello there" is correct for match(location="any") only
    monkeypatch.setattr(MockLLM, "default_output", "hello there")
    monkeypatch.setattr(
        test_helpers.utils, "changing_scorers_task_args", first, raising=False
    )
    log1 = eval(
        changing_scorers_task(str(tmp_path / "failed")),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )[0]
    assert log1.status == "error"
    monkeypatch.setattr(test_helpers.utils, "changing_scorers_task_args", retry)
    return eval_retry(log1, log_dir=str(tmp_path / "logs"))[0]


def test_eval_retry_names_follow_scorers_when_dict_is_reordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two configurations of one scorer keep their own names when the dict is reordered."""
    log2 = _run_then_retry(
        tmp_path,
        monkeypatch,
        first={"scorer": {"strict": match(), "loose": match(location="any")}},
        retry={"scorer": {"loose": match(location="any"), "strict": match()}},
    )
    assert log2.status == "success"
    assert log2.results is not None and log2.eval.scorers is not None
    assert {s.name: s.metrics["accuracy"].value for s in log2.results.scores} == {
        "strict": 0.0,
        "loose": 1.0,
    }
    assert [(s.score_name, s.options) for s in log2.eval.scorers] == [
        ("loose", {"location": "any"}),
        ("strict", {}),
    ]


def test_eval_retry_preserves_token_usage():
    # 10 samples: first 8 pass, last 2 fail
    # On retry: fresh iterator, 2 samples read [False, False] -> both pass
    log1 = eval(
        failing_task_deterministic([False] * 8 + [True] * 2),
        model="mockllm/model",
    )[0]

    assert log1.status == "error"
    assert log1.stats.model_usage
    model_name = list(log1.stats.model_usage.keys())[0]
    tokens1 = log1.stats.model_usage[model_name].total_tokens
    assert tokens1 > 0

    # Retry - fresh iterator reads [False, False] for the 2 failed samples
    log2 = eval_retry(log1)[0]

    assert log2.status == "success"
    tokens2 = log2.stats.model_usage[model_name].total_tokens
    assert tokens2 > tokens1


def test_eval_retry_token_usage_multi_retry():
    # 4 samples with pattern: [False, True, False, True]
    # First run: samples 0,2 pass; samples 1,3 fail
    # Retry 1: 2 samples read [False, True] -> sample 1 passes, sample 3 fails
    # Retry 2: 1 sample reads [False] -> sample 3 passes
    log1 = eval(
        failing_task_deterministic([False, True, False, True]),
        model="mockllm/model",
    )[0]

    def get_tokens(log):
        model_name = list(log.stats.model_usage.keys())[0]
        return log.stats.model_usage[model_name].total_tokens

    assert log1.status == "error"
    tokens1 = get_tokens(log1)
    assert tokens1 > 0

    # First retry
    log2 = eval_retry(log1)[0]
    assert log2.status == "error"
    tokens2 = get_tokens(log2)
    assert tokens2 > tokens1

    # Second retry
    log3 = eval_retry(log2)[0]
    assert log3.status == "success"
    tokens3 = get_tokens(log3)
    assert tokens3 > tokens2


async def _log_with_clean_sample(
    log_dir: str, sample_id: int, exclude: object = None
) -> str | None:
    """Path of a .eval log in `log_dir` holding a clean copy of `sample_id`."""
    from inspect_ai.log._file import read_eval_log_sample_async

    for name in os.listdir(log_dir):
        if not name.endswith(".eval"):
            continue
        location = os.path.join(log_dir, name)
        if exclude == location:
            continue
        try:
            sample = await read_eval_log_sample_async(location, sample_id, 1)
        except Exception:
            continue
        if sample.error is None:
            return location
    return None


@solver
def _reuse_flush_probe_solver(log_dir: str, probe_dir: str):
    # cross-attempt state lives in probe_dir marker files: eval_retry
    # re-imports the task's source file, so module globals don't survive
    # into the retry attempt
    import anyio

    failed_marker = os.path.join(probe_dir, "failed")
    first_log_marker = os.path.join(probe_dir, "first_log")
    flushed_marker = os.path.join(probe_dir, "reused_flushed_during_live")

    async def solve(state: TaskState, generate):
        if state.sample_id == 1:
            return state
        if not os.path.exists(failed_marker):
            # first attempt: fail only once sample 1 is flushed to the log,
            # so the retry deterministically has a completed sample to reuse
            with anyio.fail_after(30):
                while (first_log := await _log_with_clean_sample(log_dir, 1)) is None:
                    await anyio.sleep(0.1)
            with open(first_log_marker, "w") as f:
                f.write(first_log)
            open(failed_marker, "w").close()
            raise ValueError("first attempt fails")
        # retry attempt: while this live sample runs (it completes nothing, so
        # no threshold/stale-timer flush ever triggers), the seeded log's
        # log_start flush must have landed the reused sample in the new
        # destination log
        with open(first_log_marker) as f:
            first_log = f.read()
        with anyio.move_on_after(30):
            while await _log_with_clean_sample(log_dir, 1, exclude=first_log) is None:
                await anyio.sleep(0.1)
            open(flushed_marker, "w").close()
        return state

    return solve


@task
def _reuse_flush_probe_task(log_dir: str, probe_dir: str) -> Task:
    return Task(
        dataset=[
            Sample(input="Say hello", target="hello"),
            Sample(input="Say hello again", target="hello"),
        ],
        solver=[_reuse_flush_probe_solver(log_dir, probe_dir)],
    )


def test_eval_retry_flushes_reused_samples_during_live_run(tmp_path: Path):
    # design/retry-seeded-attempt-log.md: a retry seeds its log with the prior
    # attempt's completed samples before its first flush, so they are
    # durable/readable in the new attempt's log without waiting for a
    # live-sample completion (which the probe withholds)
    log_dir = str(tmp_path / "logs")
    probe_dir = str(tmp_path / "probe")
    os.makedirs(log_dir)
    os.makedirs(probe_dir)

    log = eval(
        _reuse_flush_probe_task(log_dir, probe_dir),
        model="mockllm/model",
        log_dir=log_dir,
    )[0]
    assert log.status == "error"

    retryable = retryable_eval_logs(list_eval_logs(log_dir))
    assert len(retryable) == 1
    retry_log = eval_retry(retryable, log_dir=log_dir)[0]

    assert os.path.exists(os.path.join(probe_dir, "reused_flushed_during_live"))
    assert retry_log.status == "success"
    assert retry_log.samples is not None
    assert {(s.id, s.epoch) for s in retry_log.samples} == {(1, 1), (2, 1)}


def _eval_logs_in(log_dir: str) -> list[str]:
    return sorted(name for name in os.listdir(log_dir) if name.endswith(".eval"))


@solver
def _seeded_log_probe_solver(log_dir: str, probe_dir: str):
    # cross-attempt state lives in probe_dir marker files (eval_retry
    # re-imports the task's source file, so module globals don't survive)
    import anyio

    failed_marker = os.path.join(probe_dir, "failed")
    first_log_marker = os.path.join(probe_dir, "first_log")
    seeded_marker = os.path.join(probe_dir, "destination_with_reused_sample")

    async def solve(state: TaskState, generate):
        if state.sample_id == 1:
            return state
        if not os.path.exists(failed_marker):
            # first attempt: fail once sample 1 is in the log, so the retry
            # deterministically has a completed sample to reuse
            with anyio.fail_after(30):
                while (first_log := await _log_with_clean_sample(log_dir, 1)) is None:
                    await anyio.sleep(0.1)
            with open(first_log_marker, "w") as f:
                f.write(first_log)
            open(failed_marker, "w").close()
            raise ValueError("first attempt fails")

        # retry attempt: the log was seeded and flushed by log_start before
        # any live sample ran, so the destination must already exist and its
        # first on-disk version must already carry the reused sample. Recorded
        # for the test to assert on (so a regression reports as a missing log
        # rather than failing as a sample error).
        with open(first_log_marker) as f:
            first_log = f.read()
        seeded = await _log_with_clean_sample(log_dir, 1, exclude=first_log)
        with open(seeded_marker, "w") as f:
            f.write(seeded or "")
        return state

    return solve


@task
def _seeded_log_probe_task(log_dir: str, probe_dir: str) -> Task:
    return Task(
        dataset=[
            Sample(input="Say hello", target="hello"),
            Sample(input="Say hello again", target="hello"),
        ],
        solver=[_seeded_log_probe_solver(log_dir, probe_dir)],
    )


def test_eval_retry_seeds_destination_log_before_first_write(
    tmp_path: Path, monkeypatch
):
    # design/retry-seeded-attempt-log.md: a retry attempt seeds its log with
    # the prior attempt's sample records before its first destination write,
    # so a hard kill before the seed lands leaves no file (the next retry
    # chains to the prior attempt's log with its completed samples) rather
    # than an empty newest log, and the destination's very first on-disk
    # version already carries the reused set.
    from typing import Any

    from inspect_ai._eval.task.log import TaskLogger

    log_dir = str(tmp_path / "logs")
    probe_dir = str(tmp_path / "probe")
    os.makedirs(log_dir)
    os.makedirs(probe_dir)

    log = eval(
        _seeded_log_probe_task(log_dir, probe_dir),
        model="mockllm/model",
        log_dir=log_dir,
    )[0]
    assert log.status == "error"
    first_logs = _eval_logs_in(log_dir)
    assert len(first_logs) == 1

    # record which logs exist when the retry attempt seeds its log (before
    # the log_start flush that follows the seed)
    original_seed = TaskLogger.seed_from_prior
    seed_marker = os.path.join(probe_dir, "logs_at_seed")

    async def recording_seed(self: TaskLogger, *args: Any, **kwargs: Any) -> None:
        with open(seed_marker, "w") as f:
            f.write("\n".join(_eval_logs_in(log_dir)))
        await original_seed(self, *args, **kwargs)

    monkeypatch.setattr(TaskLogger, "seed_from_prior", recording_seed)

    retryable = retryable_eval_logs(list_eval_logs(log_dir))
    assert len(retryable) == 1
    retry_log = eval_retry(retryable, log_dir=log_dir)[0]

    assert os.path.exists(seed_marker), "retry attempt never seeded its log"
    with open(seed_marker) as f:
        logs_at_seed = f.read().splitlines()
    # only the prior attempt's log exists until the seed lands
    assert logs_at_seed == first_logs
    # ...and the destination's first on-disk version carries the reused sample
    seeded_marker = os.path.join(probe_dir, "destination_with_reused_sample")
    assert os.path.exists(seeded_marker), "probe never ran on the retry attempt"
    with open(seeded_marker) as f:
        seeded_log = f.read()
    assert seeded_log and os.path.basename(seeded_log) not in first_logs
    assert retry_log.status == "success"
    assert retry_log.samples is not None
    assert {(s.id, s.epoch) for s in retry_log.samples} == {(1, 1), (2, 1)}


@task
def retry_incomplete_task():
    return Task(
        dataset=[
            Sample(id=1, input="Say hello", target="hello"),
            Sample(id=2, input="Say hello", target="hello"),
        ],
        solver=[generate()],
    )


def _setup_crashed_retry_log(
    log_dir: str, flushed_sample_1: bool = False, model: str | Model = "mockllm/model"
):
    """Create a crashed 'started' log artifact for `retry_incomplete_task`.

    Rewrites a real eval log as a hard-crash artifact (start journal only, no
    header), with a buffer DB holding sample 1 completed (unflushed) and
    sample 2 in progress at crash. With `flushed_sample_1`, sample 1 is in the
    log (uuid "flushed-1") instead of the buffer. Returns (started_log,
    buffer); the caller owns buffer cleanup.
    """
    import zipfile
    from datetime import datetime, timezone

    from test_helpers.buffer import simulate_crashed_buffer_db

    from inspect_ai._util.file import local_path
    from inspect_ai._util.json import to_json_str_safe
    from inspect_ai.event import SampleInitEvent
    from inspect_ai.log import EvalSample, EvalSampleSummary
    from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
    from inspect_ai.log._recorders.eval import LogStart
    from inspect_ai.log._recorders.types import SampleEvent
    from inspect_ai.scorer import Score

    the_task = retry_incomplete_task()
    samples = list(the_task.dataset)

    started_log = eval(the_task, model=model, log_dir=log_dir, run_samples=False)[0]
    assert started_log.location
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
        if flushed_sample_1:
            flushed = EvalSample(
                id=1,
                epoch=1,
                uuid="flushed-1",
                input="Say hello",
                target="hello",
                scores={"accuracy": Score(value="C", answer="hello")},
            )
            zf.writestr("samples/1_epoch_1.json", to_json_str_safe(flushed))
            zf.writestr(
                "_journal/summaries/1.json", to_json_str_safe([flushed.summary()])
            )

    buffer = SampleBufferDatabase(started_log.location)
    now = datetime.now(timezone.utc).isoformat()
    if not flushed_sample_1:
        # sample 1: completed (scored) but unflushed at crash
        completed = EvalSampleSummary(
            id=1,
            epoch=1,
            input="Say hello",
            target="hello",
            scores={"accuracy": Score(value="C", answer="hello")},
            started_at=now,
            completed_at=now,
        )
        buffer.start_sample(completed)
        buffer.log_events(
            [
                SampleEvent(
                    id=1, epoch=1, event=SampleInitEvent(sample=samples[0], state={})
                )
            ]
        )
        buffer.complete_sample(completed, sample_metadata=None)

    # sample 2: in progress at crash
    in_progress = EvalSampleSummary(
        id=2, epoch=1, input="Say hello", target="hello", started_at=now
    )
    buffer.start_sample(in_progress)
    buffer.log_events(
        [SampleEvent(id=2, epoch=1, event=SampleInitEvent(sample=samples[1], state={}))]
    )
    simulate_crashed_buffer_db(buffer)

    return started_log, buffer


def test_eval_retry_incomplete_action_error_finalizes():
    """Recovery with incomplete_action='error' finalizes; nothing is retried.

    The crashed log has one completed and one in-progress sample covering the
    whole dataset, so recovery resolves the in-progress sample as an error and
    finalizes the log as "success" — eval_retry returns the recovered log
    without re-running anything.
    """
    with tempfile.TemporaryDirectory() as log_dir:
        started_log, buffer = _setup_crashed_retry_log(log_dir)
        try:
            logs = eval_retry(
                started_log.location, log_dir=log_dir, incomplete_action="error"
            )
            assert len(logs) == 1
            final = logs[0]
            assert final.status == "success"
            # the finalized recovered log is returned, not a re-run
            assert final.location is not None
            assert "-recovered" in final.location

            recovered = read_eval_log(final.location)
            assert recovered.samples is not None
            assert len(recovered.samples) == 2
            resolved = next(s for s in recovered.samples if s.id == 2)
            assert resolved.error is not None
            assert "terminated by operator during recovery" in resolved.error.message
            # the recovered file is the final log, so the buffer is swept
            assert not buffer.db_path.exists()
        finally:
            buffer.cleanup()


def test_eval_retry_reruns_invalidated_sample_of_finalized_recovery() -> None:
    """A recovery finalized as "success" is still retried when a sample is invalidated.

    The crashed log's flushed sample was invalidated and the log written again
    (a "started" header). Recovery with incomplete_action='error' covers the
    whole dataset and finalizes it, but the invalidated sample has to re-run.
    """
    with tempfile.TemporaryDirectory() as log_dir:
        started_log, buffer = _setup_crashed_retry_log(log_dir, flushed_sample_1=True)
        try:
            crashed = invalidate_samples(
                read_eval_log(started_log.location),
                sample_uuids=["flushed-1"],
                provenance=ProvenanceData(author="test_person", reason="test_reason"),
            )
            write_eval_log(crashed, location=started_log.location)

            (final,) = eval_retry(
                started_log.location, log_dir=log_dir, incomplete_action="error"
            )

            assert final.status == "success"
            assert not final.invalidated
            # a retry ran: the result is a fresh log, not the recovered file
            assert final.location is not None
            assert "-recovered" not in final.location
            retried = read_eval_log(final.location)
            assert retried.samples is not None
            rerun = next(s for s in retried.samples if s.id == 1)
            assert rerun.uuid != "flushed-1"
            assert rerun.invalidation is None
        finally:
            buffer.cleanup()


def test_eval_retry_stops_when_the_crashed_log_is_refused_for_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crashed log refused for a member size limit is not retried without it.

    Recovery cannot read the log's flushed samples, so going on would run
    them again and report success.
    """
    from inspect_ai._eval.evalset import _recover_crashed_log
    from inspect_ai.log import list_eval_logs
    from inspect_ai.log._recorders.eval import (
        MAX_SUMMARY_SIZE_ENV,
        EvalLogMemberTooLarge,
    )

    with tempfile.TemporaryDirectory() as log_dir:
        started_log, buffer = _setup_crashed_retry_log(log_dir, flushed_sample_1=True)
        try:
            [log_info] = list_eval_logs(log_dir)
            header = read_eval_log(started_log.location, header_only=True)
            monkeypatch.setenv(MAX_SUMMARY_SIZE_ENV, "16")
            before = sorted(os.listdir(log_dir))

            with pytest.raises(EvalLogMemberTooLarge, match=MAX_SUMMARY_SIZE_ENV):
                eval_retry(
                    started_log.location, log_dir=log_dir, incomplete_action="error"
                )
            # the eval set path stops the same way
            with pytest.raises(EvalLogMemberTooLarge, match=MAX_SUMMARY_SIZE_ENV):
                _recover_crashed_log(header, log_info, incomplete_action="error")

            # nothing ran: no retry log and no recovered log
            assert sorted(os.listdir(log_dir)) == before
        finally:
            buffer.cleanup()


def test_eval_retry_incomplete_max_inert_under_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """incomplete_max without a resolving disposition warns once and is ignored.

    The guard only applies to incomplete_action='error'; under the default
    disposition the in-progress sample is recovered as retryable and re-run,
    and a single warning makes the inert setting visible.
    """
    with tempfile.TemporaryDirectory() as log_dir:
        started_log, buffer = _setup_crashed_retry_log(log_dir)
        try:
            with caplog.at_level(logging.WARNING, logger="inspect_ai"):
                logs = eval_retry(
                    started_log.location, log_dir=log_dir, incomplete_max=0
                )
            assert len(logs) == 1
            final = logs[0]
            assert final.status == "success"
            assert final.location is not None
            assert "-recovered" not in final.location
            warnings = [r for r in caplog.records if "incomplete_max=0" in r.message]
            assert len(warnings) == 1
        finally:
            buffer.cleanup()


def test_eval_retry_incomplete_max_falls_back_to_retry():
    """Exceeding incomplete_max falls back to recover-and-retry.

    With incomplete_max=0 the single in-progress sample exceeds the guard, so
    the resolving disposition is abandoned: recovery marks the sample as a
    retryable cancelled error and the retry re-runs it to completion.
    """
    with tempfile.TemporaryDirectory() as log_dir:
        started_log, buffer = _setup_crashed_retry_log(log_dir)
        try:
            logs = eval_retry(
                started_log.location,
                log_dir=log_dir,
                incomplete_action="error",
                incomplete_max=0,
            )
            assert len(logs) == 1
            final = logs[0]
            assert final.status == "success"
            # a retry ran (result is a fresh log, not the recovered file)
            assert final.location is not None
            assert "-recovered" not in final.location

            retried = read_eval_log(final.location)
            assert retried.samples is not None
            assert len(retried.samples) == 2
            # the in-progress sample was re-run rather than resolved
            rerun = next(s for s in retried.samples if s.id == 2)
            assert rerun.error is None
        finally:
            buffer.cleanup()


def test_eval_retry_keeps_untrusted_content() -> None:
    # task_with() isn't part of the task definition the retry reloads, but the
    # retried log carries the first run's samples, so their trust must carry
    # over too.
    log1 = eval(
        task_with(
            failing_task_deterministic([False, True]),
            viewer=ViewerConfig(trust_content=False),
        ),
        model="mockllm/model",
    )[0]
    assert log1.status == "error"

    log2 = eval_retry(log1)[0]
    assert log2.eval.viewer is not None
    assert log2.eval.viewer.trust_content is False


@task
def custom_view_task() -> Task:
    return Task(
        dataset=[Sample(input="Say hello", target="hello")],
        solver=[generate()],
        scorer=exact(),
        viewer=ViewerConfig(task_samples_view=TaskSamplesView(name="Custom")),
    )


def test_eval_retry_keeps_untrusted_content_and_task_viewer() -> None:
    # The retry reloads the task's own viewer config and keeps it, adding back
    # only the untrusted marking that task_with() applied.
    log1 = eval(
        task_with(custom_view_task(), viewer=ViewerConfig(trust_content=False)),
        model="mockllm/model",
    )[0]

    log2 = eval_retry(log1)[0]
    assert log2.eval.viewer is not None
    assert log2.eval.viewer.trust_content is False
    assert log2.eval.viewer.task_samples_view == TaskSamplesView(name="Custom")


def test_eval_retry_help_says_trusted_logs_only() -> None:
    from click.testing import CliRunner

    from inspect_ai._cli.eval import eval_retry_command

    result = CliRunner().invoke(eval_retry_command, ["--help"])
    help_text = " ".join(result.output.split())
    assert "Only run it on logs you trust." in help_text
    assert "Hugging Face repo" in help_text


@task
def retry_sample_id_task() -> Task:
    sample_id: int | str = os.environ.get("RETRY_SAMPLE_ID", 1)
    return Task(dataset=[Sample(id=sample_id, input="hi")])


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_read_eval_log_samples_after_retry_changes_id_type(
    log_format: Literal["eval", "json"],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the retried log's header records the new "1" while the reused sample
    # keeps its stored 1; reading it back must yield that sample once
    log = eval(
        retry_sample_id_task(),
        model="mockllm/model",
        log_dir=str(tmp_path),
        log_format=log_format,
    )[0]
    monkeypatch.setenv("RETRY_SAMPLE_ID", "1")
    retried = eval_retry(log, log_dir=str(tmp_path), log_format=log_format)[0]
    assert retried.status == "success"
    assert retried.eval.dataset.sample_ids == ["1"]
    assert [sample.id for sample in retried.samples or []] == [1]

    samples = list(read_eval_log_samples(retried.location))
    assert [(sample.id, sample.epoch) for sample in samples] == [(1, 1)]


@pytest.fixture
def clear_model_info() -> Generator[None, None, None]:
    clear_model_info_cache()
    yield
    clear_model_info_cache()


@pytest.mark.usefixtures("clear_model_info")
def test_eval_retry_preserves_cost_limit_and_max_dataset_memory(
    tmp_path: Path,
) -> None:
    from inspect_ai.model import ModelCost, ModelInfo, set_model_info

    set_model_info(
        "mockllm/model",
        ModelInfo(
            cost=ModelCost(
                input=1000.0,
                output=1000.0,
                input_cache_read=0.0,
                input_cache_write=0.0,
            )
        ),
    )

    fail_file = tmp_path / "fail"

    @solver
    def fail_once():
        async def solve(state: TaskState, generate: Any) -> TaskState:
            if fail_file.exists():
                raise RuntimeError("transient failure")
            return state

        return solve

    @task
    def retry_task() -> Task:
        return Task(dataset=[Sample(input="x")], solver=[fail_once(), generate()])

    fail_file.touch()
    log = eval(
        retry_task(),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        cost_limit=0.01,
        max_dataset_memory=64,
    )[0]
    assert log.status == "error"
    assert log.eval.config.cost_limit == 0.01
    assert log.eval.config.max_dataset_memory == 64

    fail_file.unlink()
    retried = eval_retry(log, log_dir=str(tmp_path), display="none")[0]
    assert retried.status == "success"
    assert retried.eval.config.cost_limit == 0.01
    assert retried.eval.config.max_dataset_memory == 64
    assert retried.samples is not None
    assert len(retried.samples) == 1
    assert retried.samples[0].limit is not None
    assert retried.samples[0].limit.type == "cost"


@pytest.mark.usefixtures("clear_model_info")
def test_eval_retry_model_cost_config(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from inspect_ai._cli.eval import eval_retry_command
    from inspect_ai.model import ModelInfo, set_model_info

    def register_unpriced_model() -> None:
        # Drop every pricing entry, as in a fresh process. set_model_cost()
        # only prices a known model, and mockllm's is not in the database.
        clear_model_info_cache()
        set_model_info("model", ModelInfo())

    pricing_file = tmp_path / "pricing.yaml"
    pricing_file.write_text(
        "model:\n"
        "  input: 1000.0\n"
        "  output: 1000.0\n"
        "  input_cache_read: 0.0\n"
        "  input_cache_write: 0.0\n"
    )

    fail_file = tmp_path / "fail"

    @solver
    def fail_once():
        async def solve(state: TaskState, generate: Any) -> TaskState:
            if fail_file.exists():
                raise RuntimeError("transient failure")
            return state

        return solve

    @task
    def retry_cost_config_task() -> Task:
        return Task(dataset=[Sample(input="x")], solver=[fail_once(), generate()])

    register_unpriced_model()
    fail_file.touch()
    log = eval(
        retry_cost_config_task(),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
        cost_limit=0.01,
        model_cost_config=str(pricing_file),
    )[0]
    assert log.status == "error"

    fail_file.unlink()

    register_unpriced_model()

    # Retrying via Python API with model_cost_config
    retried = eval_retry(
        log,
        model_cost_config=str(pricing_file),
        log_dir=str(tmp_path),
        display="none",
    )[0]
    assert retried.status == "success"
    assert retried.eval.config.cost_limit == 0.01
    assert retried.samples is not None
    assert retried.samples[0].limit is not None
    assert retried.samples[0].limit.type == "cost"

    # Retrying via CLI with --model-cost-config
    register_unpriced_model()
    runner = CliRunner()
    res = runner.invoke(
        eval_retry_command,
        [log.location, "--model-cost-config", str(pricing_file), "--display", "none"],
    )
    assert res.exit_code == 0, f"CLI retry failed: {res.output}\n{res.exception}"


def _mcp_server(credentials: str) -> MCPServerConfigHTTP:
    return MCPServerConfigHTTP(
        name="vault",
        type="http",
        url="https://mcp-test.invalid/mcp?api_key=secret"
        if credentials == "url"
        else "https://mcp-test.invalid/mcp",
        headers={"Authorization": "Bearer secret"} if credentials == "header" else None,
    )


@solver
def _uses_mcp_servers(
    servers: list[MCPServerConfigHTTP], name: str = "", type: str = "", url: str = ""
) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if os.environ.get("MCP_OUTAGE"):
            raise RuntimeError("outage")
        return state

    return solve


@task
def _task_with_mcp_servers(
    servers: list[MCPServerConfigHTTP], name: str = "", type: str = "", url: str = ""
) -> Task:
    return Task(dataset=[Sample(input="Hello")], solver=_uses_mcp_servers(servers))


@task
def _task_without_solver() -> Task:
    return Task(dataset=[Sample(input="Hello")])


@pytest.mark.parametrize("passed_to", ["task", "solver", "solver_spec"])
@pytest.mark.parametrize("credentials", ["header", "url", "none"])
@pytest.mark.parametrize(
    "sibling_args", [False, True], ids=["plain_args", "sibling_config_keys"]
)
def test_eval_retry_refuses_redacted_mcp_server_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    passed_to: str,
    credentials: str,
    sibling_args: bool,
) -> None:
    monkeypatch.setenv("MCP_OUTAGE", "1")
    servers = [_mcp_server(credentials)]
    args: dict[str, Any] = {"servers": servers}
    if sibling_args:
        args.update(name="outer", type="http", url="https://outer.example.com/mcp")
    retry_solver = (
        SolverSpec("_uses_mcp_servers", args=args, args_passed=args)
        if passed_to == "solver_spec"
        else _uses_mcp_servers(**args)
        if passed_to == "solver"
        else None
    )
    log = eval(
        _task_with_mcp_servers(**args)
        if passed_to == "task"
        else _task_without_solver(),
        solver=retry_solver,
        model="mockllm/model",
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"
    monkeypatch.delenv("MCP_OUTAGE")
    if passed_to == "solver_spec" and credentials == "url":
        saved = read_eval_log(log.location).eval.solver_args_passed
        assert saved is not None
        assert "headers" not in saved["servers"][0]

    if credentials != "none":
        # the log does not record the server's credentials, so the task or
        # solver rebuilt from it would send the redaction marker to the server
        with pytest.raises(PrerequisiteError) as ex:
            eval_retry(log.location, log_dir=str(tmp_path))
        message = str(ex.value.message)
        assert "MCP servers are redacted (vault)" in message
        assert "secret" not in message
        assert log.location in message
        assert "eval set" in message
        # it is refused before a log is started or a sample runs
        assert len(list_eval_logs(str(tmp_path))) == 1
    else:
        # a server without credentials is replayed as it was
        assert eval_retry(log.location, log_dir=str(tmp_path))[0].status == "success"


@pytest.mark.parametrize("credentials", ["header", "url"])
def test_eval_retry_refuses_in_memory_json_mcp_server_credentials(
    tmp_path: Path, credentials: str
) -> None:
    args = {"servers": [_mcp_server(credentials)]}
    log = eval(
        _task_without_solver(),
        solver=SolverSpec("_uses_mcp_servers", args=args, args_passed=args),
        model="mockllm/model",
        log_format="json",
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "success"
    assert log.eval.solver_args_passed is not None
    assert isinstance(log.eval.solver_args_passed["servers"][0], MCPServerConfigHTTP)
    with pytest.raises(PrerequisiteError, match="MCP servers are redacted \\(vault\\)"):
        eval_retry(log, log_dir=str(tmp_path))
    assert len(list_eval_logs(str(tmp_path))) == 1


def test_eval_retry_checks_all_logs_for_mcp_credentials_before_starting_any(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MCP_OUTAGE", "1")
    logs = [
        eval(
            _task_with_mcp_servers([_mcp_server(credentials)]),
            model="mockllm/model",
            log_dir=str(tmp_path),
        )[0]
        for credentials in ("none", "header")
    ]
    assert all(log.status == "error" for log in logs)
    monkeypatch.delenv("MCP_OUTAGE")
    original_logs = {log.name for log in list_eval_logs(str(tmp_path))}
    with pytest.raises(PrerequisiteError) as ex:
        eval_retry([log.location for log in logs], log_dir=str(tmp_path))
    assert {log.name for log in list_eval_logs(str(tmp_path))} == original_logs
    assert logs[1].location in str(ex.value.message)


@approver
def _approver_with_mcp_servers(servers: list[MCPServerConfigHTTP]) -> Approver:
    async def approve(
        message: str, call: ToolCall, view: ToolCallView, history: list[ChatMessage]
    ) -> Approval:
        return Approval(decision="approve")

    return approve


@reviewer
def _reviewer_with_mcp_servers(servers: list[MCPServerConfigHTTP]) -> Reviewer:
    async def review(
        message: str,
        call: ToolCall,
        result: ChatMessageTool,
        output: ToolResult,
        view: ToolCallView,
        history: list[ChatMessage],
    ) -> Review:
        return Review(decision="continue")

    return review


@pytest.mark.parametrize("policy", ["approval", "review"])
@pytest.mark.parametrize("credentials", ["header", "url", "none"])
def test_eval_retry_checks_mcp_credentials_in_policies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, policy: str, credentials: str
) -> None:
    servers = [_mcp_server(credentials)]
    monkeypatch.setenv("MCP_OUTAGE", "1")
    log = eval(
        _task_with_mcp_servers([]),
        approval=[ApprovalPolicy(_approver_with_mcp_servers(servers), "*")]
        if policy == "approval"
        else None,
        review=[ReviewPolicy(_reviewer_with_mcp_servers(servers), "*")]
        if policy == "review"
        else None,
        model="mockllm/model",
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"
    monkeypatch.delenv("MCP_OUTAGE")
    if credentials == "none":
        assert eval_retry(log.location, log_dir=str(tmp_path))[0].status == "success"
    else:
        with pytest.raises(PrerequisiteError) as ex:
            eval_retry(log.location, log_dir=str(tmp_path))
        message = str(ex.value.message)
        assert log.location in message
        assert "MCP servers are redacted (vault)" in message
        assert "eval set" in message
        assert len(list_eval_logs(str(tmp_path))) == 1
