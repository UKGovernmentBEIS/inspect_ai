import importlib.util
import inspect
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_type_hints

import anyio
import pytest
import semver
from pydantic import ValidationError
from test_helpers import fake_sentinel
from test_helpers.fake_sentinel import report_version

from inspect_ai import (
    Task,
    enqueue_task,
    eval,
    eval_async,
    eval_retry,
    eval_retry_async,
    eval_set,
    task,
    task_with,
)
from inspect_ai._cli.util import parse_cli_config
from inspect_ai._display.core.config import task_config_str
from inspect_ai._display.core.display import TaskProfile
from inspect_ai._eval.eval import _retry_sentinel_endpoints
from inspect_ai._eval.eval_set_manifest import INSPECT_EVAL_SET_CAPTURE, EvalSetCapture
from inspect_ai._eval.eval_set_overrides import INSPECT_EVAL_SET_OVERRIDES
from inspect_ai._sentinel._config import SENTINEL_MIN_VERSION, sentinel_with_args
from inspect_ai._sentinel._context import active_sentinel
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.registry import is_registry_object, registry_info
from inspect_ai.dataset import Sample
from inspect_ai.event import SentinelEvent, SpanBeginEvent, ToolEvent
from inspect_ai.log import (
    EvalConfig,
    EvalLog,
    SentinelConfig,
    SentinelEndpointConfig,
    SentinelEntry,
    SentinelStepCounts,
    list_eval_logs,
    read_eval_log,
)
from inspect_ai.model import (
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model import ModelName
from inspect_ai.solver import Generate, Solver, TaskState, generate, solver, use_tools
from inspect_ai.tool import MCPServerConfigHTTP, Tool, tool
from inspect_ai.util import resource

# mypy checks the tests against inspect_sentinel's API; they run on the fake
if TYPE_CHECKING:
    from inspect_sentinel import (
        BeforeGenerate,
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Monitor,
        Observation,
        Protocol,
        monitor,
        protocol,
    )
else:
    from test_helpers.fake_sentinel import (
        BeforeGenerate,
        BeforeToolCall,
        Context,
        Decision,
        Escalations,
        Monitor,
        Observation,
        Protocol,
        monitor,
        protocol,
    )

pytestmark = pytest.mark.usefixtures("fake_sentinel")


@monitor
def d2_suspicion(score: float = 0.5) -> Monitor:
    async def check(context: Context, step: BeforeToolCall) -> Observation | None:
        return Observation.score(score)

    return check


@protocol
def d2_rule(reason: str = "no") -> Protocol:
    async def decide(
        context: Context,
        step: BeforeToolCall,
        escalations: Escalations,
    ) -> Decision | None:
        return Decision.reject(reason)

    return decide


@tool
def addition() -> Tool:
    async def execute(x: int, y: int) -> str:
        """Add two numbers.

        Args:
            x: First number to add.
            y: Second number to add.
        """
        return str(x + y)

    return execute


@solver
def record_sentinel() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        root = active_sentinel()
        if root is None:
            state.metadata["sentinel"] = None
        elif is_registry_object(root):
            state.metadata["sentinel"] = registry_info(root).name
        else:
            state.metadata["sentinel"] = type(root).__name__
        return state

    return solve


def sentinel_task(sentinel: Any = None) -> Task:
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=record_sentinel(),
        sentinel=sentinel,
    )


def active_root(log: EvalLog) -> str | None:
    assert log.status == "success", log.error
    assert log.samples
    return log.samples[0].metadata["sentinel"]


RULE_CONFIG = [{"name": "d2_rule", "params": {"reason": "no"}}]


def config_data(log: EvalLog) -> Any:
    assert log.eval.config.sentinel is not None
    return log.eval.config.sentinel.model_dump()


def test_task_sentinel_is_recorded_and_active() -> None:
    log = eval(sentinel_task(d2_rule(reason="no")), model="mockllm/model")[0]
    assert config_data(log) == {"name": "d2_rule", "params": {"reason": "no"}}
    assert active_root(log) == "d2_rule"


def test_no_sentinel_leaves_the_config_empty() -> None:
    task = Task(
        dataset=[Sample(input="x", target="y")],
        solver=[record_sentinel(), use_tools(addition()), generate()],
    )
    model = get_model(
        "mockllm/model",
        custom_outputs=[
            ModelOutput.for_tool_call(
                "mockllm/model", tool_name="addition", tool_arguments={"x": 1, "y": 2}
            ),
            ModelOutput.from_content("mockllm/model", content="done"),
        ],
        memoize=False,
    )
    log = eval(task, model=model)[0]
    assert log.eval.config.sentinel is None
    assert active_root(log) is None
    assert log.samples
    events = log.samples[0].events
    assert [e.result for e in events if isinstance(e, ToolEvent)] == ["3"]
    assert not any(isinstance(e, SentinelEvent) for e in events)
    assert not any(
        isinstance(e, SpanBeginEvent) and e.type == "sentinel" for e in events
    )


def test_task_with_sets_and_clears_the_sentinel() -> None:
    log = eval(task_with(sentinel_task(), sentinel=RULE_CONFIG), model="mockllm/model")[
        0
    ]
    assert config_data(log) == RULE_CONFIG
    log = eval(
        task_with(sentinel_task(d2_rule()), sentinel=None), model="mockllm/model"
    )[0]
    assert log.eval.config.sentinel is None
    assert active_root(log) is None


def test_eval_sentinel_overrides_the_task() -> None:
    log = eval(
        sentinel_task(d2_rule(reason="task")),
        model="mockllm/model",
        sentinel=[d2_suspicion(score=0.7), d2_rule(reason="eval")],
    )[0]
    assert config_data(log) == [
        {"name": "d2_suspicion", "params": {"score": 0.7}},
        {"name": "d2_rule", "params": {"reason": "eval"}},
    ]
    assert active_root(log) == "inspect_sentinel/concurrent"


@protocol
def d2_gate(monitors: list[Monitor], reject_at: float = 0.5) -> Protocol:
    async def decide(
        context: Context,
        step: BeforeToolCall,
        escalations: Escalations,
    ) -> Decision | None:
        return None

    return decide


def test_nested_config_round_trips_through_the_log(tmp_path: Path) -> None:
    config = [
        {
            "name": "d2_gate",
            "params": {"reject_at": 0.8},
            "monitors": [{"name": "d2_suspicion", "params": {"score": 0.9}}],
        }
    ]
    log = eval(
        sentinel_task(), model="mockllm/model", sentinel=config, log_dir=str(tmp_path)
    )[0]
    recorded = log.eval.config.sentinel
    assert config_data(log) == config

    read = read_eval_log(log.location)
    assert read.eval.config.sentinel == recorded
    assert (
        EvalConfig.model_validate_json(read.eval.config.model_dump_json()).sentinel
        == recorded
    )


@monitor(version=3)
def d2_versioned(score: float = 0.5) -> Monitor:
    async def check(context: Context, step: BeforeToolCall) -> Observation | None:
        return Observation.score(score)

    return check


def test_entry_version_is_a_field_not_nested() -> None:
    entry = SentinelEntry.model_validate(
        {"name": "threshold", "version": 2, "monitors": [{"name": "d2_suspicion"}]}
    )
    assert entry.version == 2
    assert list(entry.nested) == ["monitors"]
    assert entry.model_dump() == {
        "name": "threshold",
        "params": {},
        "version": 2,
        "monitors": [{"name": "d2_suspicion", "params": {}}],
    }


def test_entry_without_version_omits_it() -> None:
    entry = SentinelEntry.model_validate({"name": "d2_rule"})
    assert entry.version is None
    assert "version" not in entry.model_dump()
    assert "version" not in entry.model_dump_json()


@pytest.mark.parametrize("version", [True, "3", 3.0])
def test_entry_version_must_be_an_int(version: object) -> None:
    with pytest.raises(ValidationError):
        SentinelEntry.model_validate({"name": "d2_rule", "version": version})


@pytest.mark.parametrize(
    "config",
    [
        [],
        {},
        {"name": "threshold", "monitors": []},
        {"name": "threshold", "monitors": {}},
    ],
)
def test_empty_layer_is_rejected(config: Any) -> None:
    with pytest.raises(ValidationError, match="at least 1 item"):
        SentinelConfig.model_validate(config)


@pytest.mark.parametrize("fn", [eval, eval_async, eval_set])
def test_eval_type_hints_resolve(fn: Callable[..., Any]) -> None:
    assert "sentinel" in get_type_hints(fn)


@pytest.mark.parametrize(
    "fn", [eval, eval_async, eval_set, eval_retry, eval_retry_async]
)
def test_eval_endpoints_type_hints_resolve(fn: Callable[..., Any]) -> None:
    assert "sentinel_endpoints" in get_type_hints(fn)


def test_entry_meta_round_trips_and_is_not_nested() -> None:
    data = {
        "name": "threshold",
        "params": {},
        "meta": {"added": {"later": [1, "two", None]}},
        "monitors": [{"name": "d2_suspicion", "params": {}}],
    }
    entry = SentinelEntry.model_validate(data)
    assert entry.meta == {"added": {"later": [1, "two", None]}}
    assert list(entry.nested) == ["monitors"]
    assert entry.model_dump() == data
    assert SentinelEntry.model_validate_json(entry.model_dump_json()) == entry


def test_entry_without_meta_omits_it() -> None:
    entry = SentinelEntry.model_validate({"name": "d2_rule"})
    assert entry.meta is None
    assert "meta" not in entry.model_dump()
    assert "meta" not in entry.model_dump_json()


def test_log_config_without_version_loads() -> None:
    config = EvalConfig.model_validate_json(
        json.dumps({"sentinel": [{"name": "d2_rule", "params": {"reason": "no"}}]})
    )
    assert config.sentinel is not None
    assert config.sentinel.model_dump() == RULE_CONFIG


def test_version_round_trips_through_the_log(tmp_path: Path) -> None:
    log = eval(
        sentinel_task([d2_versioned(score=0.1), d2_rule(reason="no")]),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )[0]
    expected = [
        {"name": "d2_versioned", "params": {"score": 0.1}, "version": 3},
        *RULE_CONFIG,
    ]
    assert config_data(log) == expected
    read = read_eval_log(log.location)
    assert read.eval.config.sentinel == log.eval.config.sentinel
    assert config_data(read) == expected


@solver
def fail_once(marker: str) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if not Path(marker).exists():
            Path(marker).touch()
            raise RuntimeError("first attempt fails")
        return state

    return solve


@task
def d2_retry_task(marker: str) -> Task:
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=[fail_once(marker), record_sentinel()],
    )


def test_eval_retry_rebuilds_the_sentinel(tmp_path: Path) -> None:
    log = eval(
        d2_retry_task(str(tmp_path / "marker")),
        model="mockllm/model",
        sentinel={"block": d2_rule(reason="retry")},
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"
    retried = eval_retry(log, log_dir=str(tmp_path))[0]
    assert config_data(retried) == {
        "block": {"name": "d2_rule", "params": {"reason": "retry"}}
    }
    assert active_root(retried) == "inspect_sentinel/concurrent"


@monitor
def d2_mcp_monitor(server: MCPServerConfigHTTP) -> Monitor:
    async def observe(context: Context, step: BeforeToolCall) -> Observation | None:
        return None

    return observe


@pytest.mark.parametrize("log_format", ["eval", "json"])
@pytest.mark.parametrize("credentials", ["header", "url", "none"])
def test_eval_retry_refuses_a_sentinel_with_redacted_mcp_server_credentials(
    tmp_path: Path, credentials: str, log_format: Literal["eval", "json"]
) -> None:
    server = MCPServerConfigHTTP(
        name="vault",
        type="http",
        url="https://mcp.example.com/mcp"
        + ("?token=secret" if credentials == "url" else ""),
        headers={"Authorization": "Bearer secret"} if credentials == "header" else None,
    )
    log = eval(
        d2_retry_task(str(tmp_path / "marker")),
        model="mockllm/model",
        sentinel={"watch": d2_mcp_monitor(server=server)},
        log_dir=str(tmp_path),
        log_format=log_format,
    )[0]
    assert log.status == "error"
    if credentials == "none":
        assert eval_retry(log, log_dir=str(tmp_path))[0].status == "success"
    else:
        saved = read_eval_log(log.location, header_only=True).eval.config.sentinel
        assert saved is not None
        assert "secret" not in json.dumps(saved.model_dump())
        with pytest.raises(
            PrerequisiteError, match="MCP servers are redacted \\(vault\\)"
        ):
            eval_retry(log, log_dir=str(tmp_path))
        assert len(list_eval_logs(str(tmp_path))) == 1


ENDPOINTS_CLASSIFIER = {"url": "https://classifier.test/?k=${KEY}", "timeout": 5}


@task
def endpoints_retry_task(marker: str) -> Task:
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=[fail_once(marker)],
        sentinel_endpoints={
            "classifier": ENDPOINTS_CLASSIFIER,
            "siem": {
                "url": "https://siem.test/events",
                "headers": {"authorization": "Bearer ${KEY}", "x-team": "red"},
                "timeout": 5,
            },
        },
    )


@task
def classifier_retry_task(marker: str) -> Task:
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=[fail_once(marker)],
        sentinel_endpoints={"classifier": ENDPOINTS_CLASSIFIER},
    )


def test_a_retry_must_be_given_a_logged_endpoints_headers_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEY", "s3cret")
    log = eval(
        endpoints_retry_task(str(tmp_path / "marker")),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"
    with pytest.raises(PrerequisiteError) as raised:
        eval_retry(log, log_dir=str(tmp_path))
    message = str(raised.value.message)
    for text in ["siem", "authorization", "x-team", "sentinel_endpoints"]:
        assert text in message
    assert len(list(tmp_path.glob("*.eval"))) == 1

    retried = eval_retry(
        log,
        sentinel_endpoints={
            "siem": {
                "url": "https://other.test/events",
                "headers": {"authorization": "Bearer ${KEY}"},
            }
        },
        log_dir=str(tmp_path),
    )[0]
    assert retried.status == "success", retried.error
    logged = endpoints_data(log)
    assert logged is not None
    assert endpoints_data(retried) == {
        "classifier": logged["classifier"],
        "siem": {
            "url": "https://other.test/events",
            "methods": ["POST"],
            "timeout": 30,
            "max_retries": 2,
            "idempotent": False,
            "headers": ["authorization"],
        },
    }
    assert "s3cret" not in retried.model_dump_json()


def test_a_retry_reads_endpoints_without_headers_from_the_log_and_its_own_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KEY", "s3cret")
    log = eval(
        classifier_retry_task(str(tmp_path / "marker")),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"
    retried = eval_retry(log, log_dir=str(tmp_path))[0]
    assert retried.status == "success", retried.error
    assert endpoints_data(retried) == endpoints_data(log)
    assert endpoints_data(log) == {
        "classifier": described("https://classifier.test/?k=${KEY}", timeout=5)
    }

    monkeypatch.delenv("KEY")
    with pytest.raises(PrerequisiteError) as raised:
        eval_retry(log, log_dir=str(tmp_path))
    assert "KEY" in str(raised.value.message)


def test_a_retry_of_a_log_without_endpoints_takes_none() -> None:
    assert _retry_sentinel_endpoints(None, None) is None


LOGGED_CLASSIFIER = SentinelEndpointConfig(
    url="https://classifier.test/?k=${KEY}",
    methods=["POST"],
    timeout=5,
    max_retries=2,
    idempotent=False,
    headers=[],
)


def test_a_retry_adds_an_endpoint_given_under_a_name_the_log_lacks() -> None:
    assert _retry_sentinel_endpoints(
        {"classifier": LOGGED_CLASSIFIER}, {"siem": "https://siem.test/events"}
    ) == {
        "classifier": LOGGED_CLASSIFIER.model_dump(exclude={"headers"}),
        "siem": "https://siem.test/events",
    }


def test_a_retry_replaces_a_logged_endpoint_without_headers_with_the_one_given() -> (
    None
):
    given = {"url": "https://other.test/", "headers": {"x-team": "${TEAM}"}}
    assert _retry_sentinel_endpoints(
        {"classifier": LOGGED_CLASSIFIER}, {"classifier": given}
    ) == {"classifier": given}


@solver
def enqueue_tool_child(own_sentinel: bool) -> Solver:
    # adds a child task whose model calls `addition` once, with a sentinel of
    # its own or none
    child_solver = [record_sentinel(), use_tools(addition()), generate()]

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        model = get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.for_tool_call(
                    "mockllm/model",
                    tool_name="addition",
                    tool_arguments={"x": 1, "y": 2},
                ),
                ModelOutput.from_content("mockllm/model", content="done"),
            ],
            memoize=False,
        )
        enqueue_task(
            Task(
                dataset=[Sample(input="x", target="y")],
                solver=child_solver,
                model=model,
                sentinel=d2_rule(reason="child") if own_sentinel else None,
                name="child",
            )
        )
        return state

    return solve


@monitor
def st_sees_generates() -> Monitor:
    async def check(context: Context, step: BeforeGenerate) -> Observation | None:
        return Observation.score(0.0)

    return check


@solver
def st_fails_sample_2_once(marker: str) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        if state.sample_id == 2 and not Path(marker).exists():
            Path(marker).touch()
            raise RuntimeError("first run fails")
        return state

    return solve


@task
def d2_enqueue_parent(marker: str, own_sentinel: bool) -> Task:
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=[fail_once(marker), enqueue_tool_child(own_sentinel)],
    )


@pytest.mark.parametrize("own_sentinel", [False, True])
def test_eval_retry_guards_an_enqueued_task_with_the_logged_sentinel(
    tmp_path: Path, own_sentinel: bool
) -> None:
    # the logged sentinel overrides an enqueued task's own, as the eval's
    # sentinel did in the run the log records
    log_dir = tmp_path / "logs"
    log = eval(
        d2_enqueue_parent(str(tmp_path / "marker"), own_sentinel),
        model="mockllm/model",
        sentinel=d2_rule(reason="retry"),
        log_dir=str(log_dir),
    )[0]
    assert log.status == "error"

    retried = eval_retry(log, log_dir=str(log_dir))[0]

    assert retried.status == "success", retried.error
    [child] = [
        read_eval_log(str(file))
        for file in log_dir.glob("*.eval")
        if read_eval_log(str(file), header_only=True).eval.task == "child"
    ]
    assert config_data(child) == {"name": "d2_rule", "params": {"reason": "retry"}}
    assert active_root(child) == "d2_rule"
    assert child.samples
    events = child.samples[0].events
    [tool_event] = [e for e in events if isinstance(e, ToolEvent)]
    assert tool_event.error is not None
    assert tool_event.error.type == "approval"
    assert [
        (e.action, e.explanation) for e in events if isinstance(e, SentinelEvent)
    ] == [("reject", "retry")]


@task
def st_retry_task(marker: str) -> Task:
    return Task(
        dataset=[Sample(id=1, input="x"), Sample(id=2, input="y")],
        solver=[st_fails_sample_2_once(marker), generate()],
        sentinel=st_sees_generates(),
    )


def test_an_eval_retry_without_logged_samples_counts_the_samples_it_reuses(
    tmp_path: Path,
) -> None:
    log = eval(
        st_retry_task(str(tmp_path / "marker")),
        model="mockllm/model",
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"
    retried = eval_retry(log, log_dir=str(tmp_path), log_samples=False)[0]
    assert retried.status == "success", retried.error
    # sample 1 is reused from the first log, and sample 2 run again
    assert retried.stats.sentinel_stats is not None
    totals = retried.stats.sentinel_stats["concurrent"]
    assert totals.samples == 2
    assert totals.steps == {"model_input": SentinelStepCounts(total=2, judged=2)}


@pytest.mark.parametrize(
    "given,restored", [(None, "auto"), ("off", "off")], ids=["from log", "given"]
)
def test_eval_retry_restores_sentinel_proxy_unless_given(
    tmp_path: Path, given: Any, restored: str
) -> None:
    log = eval(
        d2_retry_task(str(tmp_path / "marker")),
        model="mockllm/model",
        sentinel_proxy="auto",
        log_dir=str(tmp_path),
    )[0]
    assert (log.status, log.eval.config.sentinel_proxy) == ("error", "auto")
    retried = eval_retry(log, log_dir=str(tmp_path), sentinel_proxy=given)[0]
    assert retried.eval.config.sentinel_proxy == restored


def test_cli_sentinel_args_become_the_entry_params() -> None:
    args = (
        "score=0.9",
        "strict=true",
        "items=[1, 2]",
        "options={a: 1}",
        "labels=x,y",
        "label=first",
        "label=second",
        "max-turns=3",
    )
    config = sentinel_with_args("d2_suspicion", args)
    assert isinstance(config, SentinelConfig)
    params = {
        "score": 0.9,
        "strict": True,
        "items": [1, 2],
        "options": {"a": 1},
        "labels": ["x", "y"],
        "label": "second",
        "max_turns": 3,
    }
    assert config.model_dump() == {"name": "d2_suspicion", "params": params}
    # parsed the same way as -T and -S values
    assert params == parse_cli_config(args, None)


def test_cli_sentinel_without_args_passes_through(tmp_path: Path) -> None:
    assert sentinel_with_args("d2_rule", ()) == "d2_rule"
    assert sentinel_with_args(None, None) is None
    config = tmp_path / "sentinel.yaml"
    config.write_text("sentinel:\n  name: d2_rule\n")
    assert sentinel_with_args(str(config), ()) == str(config)


@pytest.mark.parametrize("relative", [False, True])
def test_cli_sentinel_args_reject_a_config_file(
    tmp_path: Path, relative: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "sentinel.yaml"
    config.write_text("sentinel:\n  name: d2_rule\n")
    path = str(config)
    if relative:
        monkeypatch.chdir(tmp_path)
        path = "sentinel.yaml"
    with pytest.raises(
        PrerequisiteError, match="cannot be used with the sentinel config file"
    ):
        sentinel_with_args(path, ("reason=cli",))


def test_cli_sentinel_args_require_sentinel() -> None:
    with pytest.raises(PrerequisiteError, match="--sentinel-arg requires --sentinel"):
        sentinel_with_args(None, ("reason=cli",))


def test_cli_sentinel_args_require_key_value() -> None:
    with pytest.raises(PrerequisiteError, match="takes key=value, not 'reason'"):
        sentinel_with_args("d2_rule", ("reason",))


def test_cli_sentinel_args_unknown_name_fails_at_eval_start(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a registered monitor or protocol"):
        eval(
            sentinel_task(),
            model="mockllm/model",
            sentinel=sentinel_with_args("d2_missing", ("reason=cli",)),
            log_dir=str(tmp_path),
        )
    assert not list(tmp_path.glob("*.eval"))


def test_cli_sentinel_args_are_recorded_and_rebuilt_by_retry(tmp_path: Path) -> None:
    log = eval(
        d2_retry_task(str(tmp_path / "marker")),
        model="mockllm/model",
        sentinel=sentinel_with_args("d2_rule", ("reason=cli",)),
        log_dir=str(tmp_path),
    )[0]
    assert log.status == "error"
    expected = {"name": "d2_rule", "params": {"reason": "cli"}}
    assert config_data(read_eval_log(log.location)) == expected
    retried = eval_retry(log, log_dir=str(tmp_path))[0]
    assert config_data(retried) == expected
    assert active_root(retried) == "d2_rule"


def test_eval_set_sentinel(tmp_path: Path) -> None:
    success, logs = eval_set(
        sentinel_task(),
        log_dir=str(tmp_path),
        model="mockllm/model",
        sentinel=RULE_CONFIG,
    )
    assert success
    log = read_eval_log(logs[0].location)
    assert config_data(log) == RULE_CONFIG
    assert active_root(log) == "inspect_sentinel/concurrent"


def test_eval_set_endpoints(tmp_path: Path) -> None:
    success, logs = eval_set(
        fetching_task(),
        sentinel_endpoints={"classifier": "https://classifier.test/v1/score"},
        log_dir=str(tmp_path),
        model="mockllm/model",
    )
    assert success
    log = read_eval_log(logs[0].location)
    assert endpoints_data(log) == {
        "classifier": described("https://classifier.test/v1/score")
    }


def test_eval_set_bad_endpoints_fail_before_running(tmp_path: Path) -> None:
    with pytest.raises(PrerequisiteError, match="NOT_SET_ANYWHERE"):
        eval_set(
            fetching_task(),
            sentinel_endpoints={"classifier": "https://x.test/?k=${NOT_SET_ANYWHERE}"},
            log_dir=str(tmp_path / "logs"),
            model="mockllm/model",
        )
    assert not (tmp_path / "logs").exists() or not list(
        (tmp_path / "logs").glob("*.eval")
    )


def test_eval_set_bad_config_fails_before_running(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a registered monitor or protocol"):
        eval_set(
            sentinel_task(),
            log_dir=str(tmp_path / "logs"),
            model="mockllm/model",
            sentinel=[{"name": "d2_missing"}],
        )
    assert not (tmp_path / "logs").exists() or not list(
        (tmp_path / "logs").glob("*.eval")
    )


def test_capture_applies_and_validates_the_sentinel_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "manifest.json"
    overrides = tmp_path / "overrides.json"
    monkeypatch.setenv(INSPECT_EVAL_SET_CAPTURE, str(manifest))
    monkeypatch.setenv(INSPECT_EVAL_SET_OVERRIDES, str(overrides))

    overrides.write_text(json.dumps({"sentinel": [{"name": "d2_missing"}]}))
    with pytest.raises(ValueError, match="not a registered monitor or protocol"):
        eval_set(
            sentinel_task(),
            log_dir=str(tmp_path / "logs"),
            model="mockllm/model",
            sentinel=RULE_CONFIG,
        )
    assert not manifest.exists()

    overrides.write_text(json.dumps({"sentinel": RULE_CONFIG}))
    with pytest.raises(SystemExit):
        eval_set(sentinel_task(), log_dir=str(tmp_path / "logs"), model="mockllm/model")
    capture = EvalSetCapture.model_validate_json(manifest.read_bytes())
    assert capture.overrides is not None
    assert capture.overrides.sentinel == SentinelConfig.model_validate(RULE_CONFIG)


ran = False


@solver
def mark_ran() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        global ran
        ran = True
        return state

    return solve


@pytest.mark.parametrize(
    "sentinel,error,match",
    [
        ([{"name": "d2_missing"}], ValueError, "not a registered monitor or protocol"),
        ([{"name": "d2_rule", "params": {"bogus": 1}}], TypeError, "bogus"),
        (42, TypeError, "sentinel must be"),
    ],
)
def test_bad_config_fails_at_eval_start(
    sentinel: Any, error: type[Exception], match: str, tmp_path: Path
) -> None:
    global ran
    ran = False
    with pytest.raises(error, match=match):
        eval(
            Task(dataset=[Sample(input="x")], solver=mark_ran()),
            model="mockllm/model",
            sentinel=sentinel,
            log_dir=str(tmp_path),
        )
    assert not ran
    assert not list(tmp_path.glob("*.eval"))


def test_bad_task_config_fails_at_construction() -> None:
    with pytest.raises(ValueError, match="not a registered monitor or protocol"):
        sentinel_task([{"name": "d2_missing"}])


def test_mixed_constructed_and_config_is_rejected() -> None:
    with pytest.raises(TypeError, match="mixes"):
        sentinel_task([d2_rule(), {"name": "d2_rule"}])


def test_missing_package_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "inspect_sentinel._integration", None)
    with pytest.raises(PrerequisiteError) as raised:
        sentinel_task(RULE_CONFIG)
    message = str(raised.value.message)
    assert "pip install inspect-sentinel" in message
    with pytest.raises(
        PrerequisiteError, match="requires the inspect_sentinel package"
    ):
        eval(sentinel_task(), model="mockllm/model", sentinel="d2_rule")
    log = eval(sentinel_task(), model="mockllm/model")[0]
    assert active_root(log) is None


# 0.1.4's tool steps lack message_id; 0.2.0 has no ReplayStep
@pytest.mark.parametrize("reported", ["0.1.4", "0.2.0", f"{SENTINEL_MIN_VERSION}.dev3"])
def test_older_package_error(
    monkeypatch: pytest.MonkeyPatch, reported: str, tmp_path: Path
) -> None:
    global ran
    ran = False
    report_version(monkeypatch, reported)
    with pytest.raises(PrerequisiteError) as raised:
        sentinel_task(RULE_CONFIG)
    message = str(raised.value.message)
    assert f"inspect-sentinel>={SENTINEL_MIN_VERSION}" in message
    assert f"you have version {reported} installed" in message
    assert (
        f'pip install --upgrade "inspect-sentinel>={SENTINEL_MIN_VERSION}"' in message
    )
    with pytest.raises(PrerequisiteError, match="inspect-sentinel>="):
        eval(
            Task(dataset=[Sample(input="x")], solver=mark_ran()),
            model="mockllm/model",
            sentinel="d2_rule",
            log_dir=str(tmp_path),
        )
    assert not ran
    assert not list(tmp_path.glob("*.eval"))
    log = eval(sentinel_task(), model="mockllm/model", log_dir=str(tmp_path))[0]
    assert active_root(log) is None


def test_package_without_metadata_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib.metadata import PackageNotFoundError, version

    def fake_version(package: str) -> str:
        if package == "inspect-sentinel":
            raise PackageNotFoundError(package)
        return version(package)

    monkeypatch.setattr("inspect_ai._util.version.version", fake_version)
    monkeypatch.setattr("inspect_ai._sentinel._config.version", fake_version)
    with pytest.raises(PrerequisiteError) as raised:
        sentinel_task(RULE_CONFIG)
    message = str(raised.value.message)
    assert "has no package metadata" in message
    assert f'pip install "inspect-sentinel>={SENTINEL_MIN_VERSION}"' in message


REPO = Path(__file__).parents[2]


def test_dev_requirements_floor_is_the_minimum_version() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text())
    [floor] = [
        requirement.removeprefix("inspect-sentinel")
        for requirement in pyproject["project"]["optional-dependencies"]["dev"]
        if requirement.startswith("inspect-sentinel")
    ]
    assert floor == f">={SENTINEL_MIN_VERSION}"


def test_uv_lock_floor_is_the_minimum_version() -> None:
    lock = tomllib.loads((REPO / "uv.lock").read_text())
    packages = {package["name"]: package for package in lock["package"]}
    [requirement] = [
        requirement
        for requirement in packages["inspect-ai"]["metadata"]["requires-dist"]
        if requirement["name"] == "inspect-sentinel"
    ]
    assert requirement["specifier"] == f">={SENTINEL_MIN_VERSION}"
    locked = semver.Version.parse(packages["inspect-sentinel"]["version"])
    assert locked >= semver.Version.parse(SENTINEL_MIN_VERSION)


# a git install of sentinel main reports a dev build of the next release
@pytest.mark.parametrize(
    "reported",
    [
        SENTINEL_MIN_VERSION,
        f"{semver.Version.parse(SENTINEL_MIN_VERSION).bump_patch()}.dev1",
        str(semver.Version.parse(SENTINEL_MIN_VERSION).bump_minor()),
    ],
)
def test_supported_package_versions(
    monkeypatch: pytest.MonkeyPatch, reported: str
) -> None:
    report_version(monkeypatch, reported)
    log = eval(sentinel_task(), model="mockllm/model", sentinel="d2_rule")[0]
    assert active_root(log) == "d2_rule"


@pytest.mark.parametrize(
    "config,shown",
    [
        ({"name": "d2_rule", "params": {"reason": "no"}}, "d2_rule"),
        ([{"name": "d2_rule"}, {"name": "d2_suspicion"}], "d2_rule,d2_suspicion"),
        ({"first": {"name": "d2_rule"}, "second": {"name": "d2_rule"}}, "first,second"),
    ],
)
def test_task_header_shows_the_sentinel_names(config: Any, shown: str) -> None:
    profile = TaskProfile(
        name="task",
        file=None,
        model=ModelName("mockllm/model"),
        agent=None,
        dataset="(samples)",
        scorer="accuracy",
        samples=1,
        steps=1,
        eval_config=EvalConfig(sentinel=SentinelConfig.model_validate(config)),
        task_args={},
        generate_config=GenerateConfig(),
        tags=None,
        log_location="x",
        task_id="id",
        task_cancel=None,
    )
    assert f"sentinel: {shown}," in task_config_str(profile)


def test_log_with_sentinel_loads_without_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = eval(
        sentinel_task(RULE_CONFIG), model="mockllm/model", log_dir=str(tmp_path)
    )[0]
    monkeypatch.setitem(sys.modules, "inspect_sentinel._integration", None)
    assert config_data(read_eval_log(log.location)) == RULE_CONFIG


CLI_TASK = """
from inspect_ai import Task, task
from inspect_ai._eval.eval_set_manifest import INSPECT_EVAL_SET_CAPTURE, EvalSetCapture
from inspect_ai._eval.eval_set_overrides import INSPECT_EVAL_SET_OVERRIDES
from inspect_ai._sentinel._config import sentinel_with_args
from inspect_ai._sentinel._context import active_sentinel
from inspect_ai._util.registry import registry_info
from inspect_ai.dataset import Sample
from inspect_ai.solver import solver
from inspect_sentinel import BeforeToolCall, Decision, Protocol, protocol


@protocol
def cli_rule(reason: str = "no") -> Protocol:
    async def decide(context, step: BeforeToolCall, escalations) -> Decision | None:
        return Decision.reject(reason)

    return decide


@solver
def record_sentinel():
    async def solve(state, generate):
        root = active_sentinel()
        state.metadata["sentinel"] = registry_info(root).name if root else None
        return state

    return solve


@task
def cli_task():
    return Task(dataset=[Sample(input="x", target="y")], solver=record_sentinel())
"""

# the inspect CLI, with the fake installed as inspect_sentinel
CLI_MAIN = f"""
import sys

sys.path.insert(0, {str(Path(__file__).parents[1])!r})
from test_helpers import fake_sentinel

import pytest

sys.modules["inspect_sentinel"] = fake_sentinel
sys.modules["inspect_sentinel._integration"] = fake_sentinel
fake_sentinel.report_version(pytest.MonkeyPatch())

from inspect_ai._cli.main import main

main()
"""


def run_cli_eval(
    tmp_path: Path, args: list[str], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "cli_task.py").write_text(CLI_TASK)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            CLI_MAIN,
            "eval",
            "cli_task.py",
            "--model",
            "mockllm/model",
            "--log-dir",
            "logs",
            "--display",
            "none",
            *args,
        ],
        cwd=tmp_path,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=300,
    )


def cli_log(tmp_path: Path, result: subprocess.CompletedProcess[str]) -> EvalLog:
    assert result.returncode == 0, result.stderr
    [log_file] = list((tmp_path / "logs").glob("*.eval"))
    return read_eval_log(str(log_file))


@pytest.mark.parametrize("via", ["option", "env"])
def test_cli_sentinel(tmp_path: Path, via: str) -> None:
    args = ["--sentinel", "cli_rule"] if via == "option" else []
    env = {"INSPECT_EVAL_SENTINEL": "cli_rule"} if via == "env" else {}
    log = cli_log(tmp_path, run_cli_eval(tmp_path, args, env))
    assert config_data(log) == {"name": "cli_rule", "params": {}}
    assert active_root(log) == "cli_rule"


@pytest.mark.parametrize("via", ["option", "env"])
def test_cli_sentinel_args(tmp_path: Path, via: str) -> None:
    pairs = ["reason=first", "reason=second"]
    if via == "option":
        args = ["--sentinel", "cli_rule"]
        args += [arg for pair in pairs for arg in ("--sentinel-arg", pair)]
        env = {}
    else:
        args = []
        env = {
            "INSPECT_EVAL_SENTINEL": "cli_rule",
            "INSPECT_EVAL_SENTINEL_ARGS": " ".join(pairs),
        }
    log = cli_log(tmp_path, run_cli_eval(tmp_path, args, env))
    assert config_data(log) == {"name": "cli_rule", "params": {"reason": "second"}}
    assert active_root(log) == "cli_rule"


@pytest.mark.parametrize("via", ["option", "env"])
def test_cli_sentinel_endpoints(tmp_path: Path, via: str) -> None:
    (tmp_path / "endpoints.yaml").write_text(
        "classifier: https://classifier.test/v1/score\n"
    )
    args = ["--sentinel", "cli_rule"]
    env = {}
    if via == "option":
        args += ["--sentinel-endpoints", "endpoints.yaml"]
    else:
        env["INSPECT_EVAL_SENTINEL_ENDPOINTS"] = "endpoints.yaml"
    log = cli_log(tmp_path, run_cli_eval(tmp_path, args, env))
    assert log.eval.sentinel_endpoints is not None
    assert (
        log.eval.sentinel_endpoints["classifier"].url
        == "https://classifier.test/v1/score"
    )


def test_cli_sentinel_args_without_sentinel_fail(tmp_path: Path) -> None:
    result = run_cli_eval(tmp_path, ["--sentinel-arg", "reason=cli"], {})
    assert result.returncode != 0
    assert "--sentinel-arg requires --sentinel" in result.stdout + result.stderr
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize(
    "fn,expected",
    [
        (Task.__init__, ["sentinel"]),
        (
            eval,
            [
                "sentinel",
                "sentinel_proxy",
                "tamper_evident_store",
                "sentinel_endpoints",
            ],
        ),
        (
            eval_async,
            [
                "sentinel",
                "sentinel_proxy",
                "tamper_evident_store",
                "sentinel_endpoints",
            ],
        ),
        (
            eval_set,
            [
                "sentinel",
                "sentinel_proxy",
                "tamper_evident_store",
                "sentinel_endpoints",
            ],
        ),
        (
            eval_retry,
            [
                "sentinel_proxy",
                "extra_headers",
                "model_args",
                "model_roles",
                "tamper_evident_store",
                "sentinel_endpoints",
                "max_transient_retries",
            ],
        ),
        (
            eval_retry_async,
            [
                "sentinel_proxy",
                "extra_headers",
                "model_args",
                "model_roles",
                "tamper_evident_store",
                "sentinel_endpoints",
                "max_transient_retries",
            ],
        ),
    ],
)
def test_newest_parameters_are_last(
    fn: Callable[..., Any], expected: list[str]
) -> None:
    # the newest parameters stay last, in the order they were added, so they
    # do not shift the positions of the others: the sentinel, the sidecar
    # client's setting, the retry credentials, the tamper-evident store,
    # the sentinel endpoints, then the transient retry limit (for `eval_retry`)
    names = [
        p.name
        for p in inspect.signature(fn).parameters.values()
        if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]
    assert names[-len(expected) :] == expected


# a task file whose sentinel reads a source file named relative to the
# directory it is created in, as `human(channel=)` does; the task fails once,
# so there is a retry
NOTED_TASK = """
import runpy
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import solver
from inspect_sentinel import (
    BeforeToolCall,
    Decision,
    Protocol,
    protocol,
    source_references,
)

FAILED_ONCE = Path(__file__).parent / "failed_once"


@protocol
@source_references("reason")
def noted(reason: str) -> Protocol:
    file, _, name = reason.rpartition(":")
    text = runpy.run_path(file)[name]
    with open(Path(__file__).parent / "reads.txt", "a") as reads:
        reads.write(text + "\\n")

    async def decide(context, step: BeforeToolCall, escalations) -> Decision | None:
        return Decision.reject(text)

    return decide


@solver
def fail_once():
    async def solve(state, generate):
        if not FAILED_ONCE.exists():
            FAILED_ONCE.touch()
            raise RuntimeError("first attempt fails")
        return state

    return solve


@task
def noted_task():
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=fail_once(),
        sentinel=noted(reason="reasons.py:REASON"),
    )
"""


def write_noted_task(project: Path) -> Path:
    tasks = project / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "reasons.py").write_text('REASON = "noted"\n')
    task_file = tasks / "noted_task.py"
    task_file.write_text(NOTED_TASK)
    return task_file


@pytest.mark.parametrize(
    ("launch", "reference"),
    [
        ("project", "tasks/reasons.py:REASON"),
        # outside the project, so the log records the task file by its
        # absolute path
        ("run", "../project/tasks/reasons.py:REASON"),
    ],
)
def test_a_task_sentinels_file_reference_is_logged_relative_to_the_launch_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch: str, reference: str
) -> None:
    task_file = write_noted_task(tmp_path / "project")
    (tmp_path / launch).mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path / launch)
    task = "tasks/noted_task.py" if launch == "project" else str(task_file)
    log = eval(task, model="mockllm/model", log_dir=str(tmp_path / "logs"))[0]
    assert log.status == "error"

    retried = eval_retry(log, log_dir=str(tmp_path / "logs"))[0]

    assert config_data(log) == {"name": "noted", "params": {"reason": reference}}
    assert retried.status == "success", retried.error
    assert config_data(retried) == config_data(log)


def test_cli_eval_retry_rebuilds_a_task_sentinels_file_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_noted_task(tmp_path)
    monkeypatch.chdir(tmp_path)
    log = eval("tasks/noted_task.py", model="mockllm/model", log_dir="logs")[0]
    assert log.status == "error"

    result = subprocess.run(
        [sys.executable, "-c", CLI_MAIN, "eval-retry", log.location]
        + ["--log-dir", "logs", "--display", "none"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode == 0, result.stderr
    [retried] = [
        read_eval_log(str(file))
        for file in (tmp_path / "logs").glob("*.eval")
        if str(file) != log.location
    ]
    assert retried.status == "success", retried.error
    assert config_data(retried) == {
        "name": "noted",
        "params": {"reason": "tasks/reasons.py:REASON"},
    }


ENDPOINTS_RETRY_TASK = """
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import solver

MARKER = Path(__file__).parent / "marker"


@solver
def fail_once():
    async def solve(state, generate):
        if not MARKER.exists():
            MARKER.touch()
            raise RuntimeError("first attempt fails")
        return state

    return solve


@task
def endpoints_retry_task():
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=fail_once(),
        sentinel_endpoints={
            "siem": {
                "url": "https://siem.test/events",
                "headers": {"authorization": "Bearer ${KEY}"},
            }
        },
    )
"""


def run_cli_eval_retry(
    tmp_path: Path, log: EvalLog, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", CLI_MAIN, "eval-retry", log.location]
        + ["--log-dir", "logs", "--display", "none", *args],
        cwd=tmp_path,
        env={**os.environ, "KEY": "s3cret"},
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_cli_eval_retry_takes_endpoints_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "endpoints_task.py").write_text(ENDPOINTS_RETRY_TASK)
    (tmp_path / "again.yaml").write_text(
        "siem:\n  url: https://siem.test/events\n  headers:\n"
        "    authorization: Bearer ${KEY}\n"
    )
    monkeypatch.setenv("KEY", "s3cret")
    monkeypatch.chdir(tmp_path)
    log = eval("endpoints_task.py", model="mockllm/model", log_dir="logs")[0]
    assert log.status == "error"

    refused = run_cli_eval_retry(tmp_path, log)
    assert refused.returncode != 0
    assert "siem" in refused.stdout + refused.stderr
    assert "authorization" in refused.stdout + refused.stderr

    result = run_cli_eval_retry(tmp_path, log, "--sentinel-endpoints", "again.yaml")
    assert result.returncode == 0, result.stderr
    [retried] = [
        read_eval_log(str(file))
        for file in (tmp_path / "logs").glob("*.eval")
        if str(file) != log.location
    ]
    assert retried.status == "success", retried.error
    assert retried.eval.sentinel_endpoints is not None
    assert retried.eval.sentinel_endpoints["siem"].headers == ["authorization"]


def test_a_sentinel_without_config_relative_to_logs_its_references_as_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_helpers import fake_sentinel

    monkeypatch.delattr(fake_sentinel, "config_relative_to")
    write_noted_task(tmp_path)
    monkeypatch.chdir(tmp_path)

    log = eval("tasks/noted_task.py", model="mockllm/model", log_dir="logs")[0]

    assert log.status == "error"
    assert config_data(log) == {
        "name": "noted",
        "params": {"reason": "reasons.py:REASON"},
    }


def import_noted_task(task_file: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    # the task file imported as a module, registering `imported_noted_task`,
    # as a project imports its own task factories
    task_file.write_text(
        NOTED_TASK.replace("def noted_task", "def imported_noted_task")
    )
    spec = importlib.util.spec_from_file_location("imported_noted", task_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "imported_noted", module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("called_as", ["object", "name"])
def test_an_imported_task_factorys_sentinel_is_logged_from_where_it_was_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, called_as: str
) -> None:
    # the factory runs in the launch directory, so its relative file is the
    # root's, not the one beside the task file
    task_file = write_noted_task(tmp_path)
    (task_file.parent / "reasons.py").write_text('REASON = "beside the task file"\n')
    (tmp_path / "reasons.py").write_text('REASON = "root"\n')
    module = import_noted_task(task_file, monkeypatch)
    monkeypatch.chdir(tmp_path)
    task = (
        module.imported_noted_task() if called_as == "object" else "imported_noted_task"
    )
    log = eval(task, model="mockllm/model", log_dir="logs")[0]
    assert log.status == "error"

    retried = eval_retry(log, log_dir="logs")[0]

    assert config_data(log) == {
        "name": "noted",
        "params": {"reason": "reasons.py:REASON"},
    }
    assert retried.status == "success", retried.error
    # the retry loads the task from its file, in its directory, then builds
    # the logged sentinel, which replaces the task's own, in the root
    reads = (task_file.parent / "reads.txt").read_text().splitlines()
    assert reads == ["root", "beside the task file", "root"]


def test_a_sentinel_made_elsewhere_and_attached_to_a_task_is_logged_from_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_file = write_noted_task(tmp_path)
    (tmp_path / "reasons.py").write_text('REASON = "root"\n')
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "reasons.py").write_text('REASON = "elsewhere"\n')
    module = import_noted_task(task_file, monkeypatch)
    monkeypatch.chdir(tmp_path / "elsewhere")
    sentinel = module.noted(reason="reasons.py:REASON")
    monkeypatch.chdir(tmp_path)
    log = eval(
        task_with(module.imported_noted_task(), sentinel=sentinel),
        model="mockllm/model",
        log_dir="logs",
    )[0]
    assert log.status == "error"

    retried = eval_retry(log, log_dir="logs")[0]

    assert config_data(log) == {
        "name": "noted",
        "params": {"reason": "elsewhere/reasons.py:REASON"},
    }
    assert retried.status == "success", retried.error
    # once when it was made and once from the log on retry; the retried
    # task's own sentinel reads the root's
    reads = (task_file.parent / "reads.txt").read_text().splitlines()
    assert reads.count("elsewhere") == 2


# a task file with no sentinel of its own, which fails once
PLAIN_TASK = NOTED_TASK.replace('sentinel=noted(reason="reasons.py:REASON"),', "")


@protocol
def d2_policy(policy_file: str, reader: str, reads: str) -> Protocol:
    # reads a data file named relative to where it is created, and appends what
    # it read to `reads`, a file named by its absolute path
    policy = (
        Path(policy_file).read_text() if reader == "path" else resource(policy_file)
    )
    with open(reads, "a") as file:
        file.write(policy + "\n")

    async def decide(
        context: Context, step: BeforeToolCall, escalations: Escalations
    ) -> Decision | None:
        return None

    return decide


@pytest.mark.parametrize("reader", ["path", "resource"])
def test_eval_retry_rebuilds_an_eval_sentinel_where_the_eval_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    # a data file of the same name beside the task file is not read
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "plain_task.py").write_text(PLAIN_TASK)
    (tasks / "policy.txt").write_text("the task file's policy")
    (tmp_path / "policy.txt").write_text("the eval's policy")
    reads = tmp_path / "reads.txt"
    monkeypatch.chdir(tmp_path)
    log = eval(
        "tasks/plain_task.py",
        model="mockllm/model",
        sentinel=d2_policy(policy_file="policy.txt", reader=reader, reads=str(reads)),
        log_dir="logs",
    )[0]
    assert log.status == "error"

    retried = eval_retry(log, log_dir="logs")[0]

    assert retried.status == "success", retried.error
    assert reads.read_text().splitlines() == ["the eval's policy"] * 2
    assert config_data(retried) == config_data(log)


@protocol
def fetching_rule(endpoint: str = "classifier") -> Protocol:
    async def decide(
        context: Context,
        step: BeforeGenerate,
        escalations: Escalations,
    ) -> Decision | None:
        await context.host.fetch(endpoint, json={"t": 1})
        return Decision.proceed()

    return decide


def fetching_task(**task_args: Any) -> Task:
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=generate(),
        sentinel=fetching_rule(),
        **task_args,
    )


def endpoints_data(log: EvalLog) -> dict[str, Any] | None:
    endpoints = log.eval.sentinel_endpoints
    if endpoints is None:
        return None
    return {name: endpoint.model_dump() for name, endpoint in endpoints.items()}


def described(url: str, **fields: Any) -> dict[str, Any]:
    return {
        "url": url,
        "methods": ["POST"],
        "timeout": 30,
        "max_retries": 2,
        "idempotent": False,
        "headers": [],
    } | fields


def test_a_tasks_endpoints_are_recorded_and_reach_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIEM_KEY", "s3cret")
    task = fetching_task(
        sentinel_endpoints={
            "classifier": "https://classifier.test/v1/score",
            "siem": {
                "url": "https://siem.test/events?k=${SIEM_KEY}",
                "headers": {"authorization": "Bearer ${SIEM_KEY}"},
                "timeout": 5,
                "idempotent": True,
            },
        }
    )
    log = eval(task, model="mockllm/model")[0]
    assert log.status == "success", log.error
    assert endpoints_data(log) == {
        "classifier": {
            "url": "https://classifier.test/v1/score",
            "methods": ["POST"],
            "timeout": 30,
            "max_retries": 2,
            "idempotent": False,
            "headers": [],
        },
        "siem": {
            "url": "https://siem.test/events?k=${SIEM_KEY}",
            "methods": ["POST"],
            "timeout": 5,
            "max_retries": 2,
            "idempotent": True,
            "headers": ["authorization"],
        },
    }
    [host] = fake_sentinel.host_endpoints
    assert host.fetched == [
        {
            "endpoint": "classifier",
            "method": "POST",
            "json": {"t": 1},
            "params": None,
            "headers": None,
            "timeout": None,
        }
    ]
    assert host.closed
    assert "s3cret" not in log.model_dump_json()


def test_an_evals_endpoints_merge_over_the_tasks_by_name() -> None:
    task = fetching_task(
        sentinel_endpoints={
            "classifier": "https://task.test/a",
            "siem": "https://task.test/siem",
        }
    )
    log = eval(
        task,
        model="mockllm/model",
        sentinel_endpoints={"classifier": {"url": "https://eval.test/a", "timeout": 5}},
    )[0]
    assert log.status == "success", log.error
    assert endpoints_data(log) == {
        "classifier": described("https://eval.test/a", timeout=5),
        "siem": described("https://task.test/siem"),
    }
    log = eval(task, model="mockllm/model")[0]
    assert endpoints_data(log) == {
        "classifier": described("https://task.test/a"),
        "siem": described("https://task.test/siem"),
    }


def test_endpoints_are_a_files_path_or_a_mapping(tmp_path: Path) -> None:
    path = tmp_path / "endpoints.yaml"
    path.write_text("classifier: https://classifier.test/v1/score\n")
    mapping = {"classifier": {"url": "https://classifier.test/v1/score"}}
    expected = endpoints_data(
        eval(fetching_task(sentinel_endpoints=mapping), model="mockllm/model")[0]
    )
    assert expected == {"classifier": described("https://classifier.test/v1/score")}
    from_eval = eval(
        fetching_task(), model="mockllm/model", sentinel_endpoints=str(path)
    )[0]
    from_task = eval(
        fetching_task(sentinel_endpoints=str(path)), model="mockllm/model"
    )[0]
    assert endpoints_data(from_eval) == expected
    assert endpoints_data(from_task) == expected


def test_a_task_without_endpoints_records_none_and_its_fetch_fails_the_sample() -> None:
    log = eval(fetching_task(), model="mockllm/model")[0]
    assert log.eval.sentinel_endpoints is None
    assert log.samples
    error = log.samples[0].error
    assert error is not None
    assert "FetchError" in error.message


def test_an_endpoint_whose_variable_is_not_set_fails_before_the_eval_starts(
    tmp_path: Path,
) -> None:
    global ran
    ran = False
    with pytest.raises(PrerequisiteError) as raised:
        eval(
            Task(dataset=[Sample(input="x")], solver=mark_ran()),
            model="mockllm/model",
            sentinel_endpoints={"classifier": "https://x.test/?k=${NOT_SET_ANYWHERE}"},
            log_dir=str(tmp_path),
        )
    message = str(raised.value.message)
    assert "classifier" in message
    assert "NOT_SET_ANYWHERE" in message
    assert not ran
    assert not list(tmp_path.glob("*.eval"))


@solver
def raises() -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        raise RuntimeError("the solver failed")

    return solve


def test_a_tasks_endpoints_are_closed_when_it_fails() -> None:
    task = Task(
        dataset=[Sample(input="x")],
        solver=raises(),
        sentinel=fetching_rule(),
        sentinel_endpoints={"classifier": "https://classifier.test/v1/score"},
    )
    log = eval(task, model="mockllm/model")[0]
    assert log.status == "error"
    [host] = fake_sentinel.host_endpoints
    assert host.closed


def test_task_with_sets_and_clears_the_endpoints() -> None:
    endpoints = {"classifier": "https://classifier.test/v1/score"}
    log = eval(
        task_with(fetching_task(), sentinel_endpoints=endpoints),
        model="mockllm/model",
    )[0]
    assert endpoints_data(log) == {
        "classifier": described("https://classifier.test/v1/score")
    }
    log = eval(
        task_with(fetching_task(sentinel_endpoints=endpoints), sentinel_endpoints=None),
        model="mockllm/model",
    )[0]
    assert log.eval.sentinel_endpoints is None


def test_endpoints_require_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "inspect_sentinel._integration", None)
    with pytest.raises(
        PrerequisiteError, match="requires the inspect_sentinel package"
    ):
        Task(dataset=[Sample(input="x")], sentinel_endpoints={"c": "https://x.test/"})


def test_a_missing_endpoints_file_is_a_prerequisite_error(tmp_path: Path) -> None:
    path = tmp_path / "missing.yaml"
    with pytest.raises(PrerequisiteError) as raised:
        Task(dataset=[Sample(input="x")], sentinel_endpoints=str(path))
    assert str(path) in str(raised.value.message)


def test_an_endpoints_file_is_read_from_a_file_uri_with_an_encoded_path(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "my project"
    directory.mkdir()
    path = directory / "endpoints.yaml"
    path.write_text("classifier: https://classifier.test/v1/score\n")
    assert "%20" in path.as_uri()
    log = eval(
        fetching_task(), model="mockllm/model", sentinel_endpoints=path.as_uri()
    )[0]
    assert endpoints_data(log) == {
        "classifier": described("https://classifier.test/v1/score")
    }


def test_endpoints_built_before_a_failed_start_are_closed(tmp_path: Path) -> None:
    tasks = [
        Task(
            dataset=[Sample(input="x")],
            name="first",
            sentinel_endpoints={"classifier": "https://classifier.test/v1/score"},
        ),
        Task(
            dataset=[Sample(input="x")],
            name="second",
            sentinel_endpoints={"classifier": "https://x.test/?k=${NOT_SET_ANYWHERE}"},
        ),
    ]
    with pytest.raises(PrerequisiteError, match="NOT_SET_ANYWHERE"):
        eval(tasks, model="mockllm/model", log_dir=str(tmp_path))
    [host] = fake_sentinel.host_endpoints
    assert host.closed


async def test_a_cancelled_evals_endpoints_are_closed(tmp_path: Path) -> None:
    started = anyio.Event()

    @solver
    def wait_forever() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            started.set()
            await anyio.sleep_forever()
            return state

        return solve

    task = Task(
        dataset=[Sample(input="x")],
        solver=wait_forever(),
        sentinel_endpoints={"classifier": "https://classifier.test/v1/score"},
    )
    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as tg:

            async def cancel_once_started() -> None:
                await started.wait()
                scope.cancel()

            tg.start_soon(cancel_once_started)
            await eval_async(task, model="mockllm/model", log_dir=str(tmp_path))
            tg.cancel_scope.cancel()
    assert scope.cancel_called
    [host] = fake_sentinel.host_endpoints
    assert host.closed
