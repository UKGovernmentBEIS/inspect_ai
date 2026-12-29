import json
import pickle
from pathlib import Path
from typing import Any, Literal, cast

import httpx2
import pytest
from pydantic import BaseModel
from test_helpers.utils import written_text

from inspect_ai import Task, eval, eval_set
from inspect_ai._eval.score import resolve_scorers
from inspect_ai._util.constants import HTTP
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.registry import redact_model_dicts, registry_value
from inspect_ai.agent import Agent, AgentState, agent
from inspect_ai.agent._bridge.util import _same_request_config
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.event._model import ModelEvent
from inspect_ai.log import EvalDataset, read_eval_log, write_eval_log
from inspect_ai.model import (
    ChatMessageUser,
    GenerateConfig,
    Model,
    ModelOutput,
    get_model,
)
from inspect_ai.model._model_config import (
    ModelConfig,
    model_config_to_model,
    model_to_model_config,
)
from inspect_ai.model._providers.util.hooks import HttpxHooks
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import Generate, Solver, SolverSpec, TaskState, generate, solver
from inspect_ai.tool import MCPServerConfigHTTP
from inspect_ai.tool._mcp._config import (
    mcp_server_config_for_log,
    redacted_mcp_server_names,
)
from inspect_ai.tool._tool_info import REDACTED


@scorer(metrics=[accuracy()])
def _graded_by(model: Model, config: GenerateConfig) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score


@pytest.mark.parametrize("log_format", ["eval", "json"])
def test_credentials_are_not_written_to_logs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    log_format: Literal["eval", "json"],
) -> None:
    sent_headers: list[httpx2.Headers] = []

    async def send(
        self: httpx2.AsyncClient, request: httpx2.Request, **kwargs: Any
    ) -> httpx2.Response:
        sent_headers.append(request.headers)
        if "rejected" in request.content.decode():
            return httpx2.Response(
                400,
                request=request,
                json={
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "rejected"},
                },
            )
        return httpx2.Response(
            200,
            request=request,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "4"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 4, "output_tokens": 1},
            },
        )

    monkeypatch.setattr(httpx2.AsyncClient, "send", send)

    model = get_model(
        "anthropic/claude-sonnet-4-6",
        api_key="KEY-SECRET",
        base_url="https://user:MAIN-URL-SECRET@redaction-test.invalid",
        streaming=False,
        default_headers={"X-Gateway-Key": "NESTED-SECRET", "X-Team": "evals"},
        config=GenerateConfig(
            max_tokens=32,
            max_retries=0,
            extra_headers={"Proxy-Authorization": "Basic MODEL-SECRET"},
        ),
        memoize=False,
    )
    grader = get_model(
        "mockllm/grader",
        base_url="https://user:URL-SECRET@grader-test.invalid/v1?api-version=2&api-key=URL-SECRET",
        auth_token="GRADER-ARG-SECRET",
        config=GenerateConfig(extra_headers={"X-Api-Key": "GRADER-SECRET"}),
        memoize=False,
    )
    secrets = [
        "KEY-SECRET",
        "NESTED-SECRET",
        "MODEL-SECRET",
        "EVAL-SECRET",
        "URL-SECRET",
        "MAIN-URL-SECRET",
        "GRADER-ARG-SECRET",
        "GRADER-SECRET",
        "CONFIG-SECRET",
    ]

    success, logs = eval_set(
        Task(
            dataset=[
                Sample(input="What is 2 + 2?", target="4"),
                Sample(input="This request is rejected", target="4"),
            ],
            solver=generate(),
            scorer=_graded_by(
                grader, GenerateConfig(extra_headers={"Cookie": "CONFIG-SECRET"})
            ),
        ),
        log_dir=str(tmp_path / "logs"),
        log_format=log_format,
        model=model,
        model_roles={"grader": grader},
        extra_headers={"Authorization": "Bearer EVAL-SECRET", "X-Trace-Id": "trace"},
        fail_on_error=False,
        ctl_server=False,
    )
    assert success

    # the requests were sent with the credentials
    assert len(sent_headers) == 2
    for headers in sent_headers:
        assert headers["Authorization"] == "Bearer EVAL-SECRET"
        assert headers["X-Gateway-Key"] == "NESTED-SECRET"
        assert headers["X-Trace-Id"] == "trace"

    # the models keep them
    assert model.config.extra_headers == {"Proxy-Authorization": "Basic MODEL-SECRET"}
    assert model.model_args["default_headers"]["X-Gateway-Key"] == "NESTED-SECRET"
    assert grader.config.extra_headers == {"X-Api-Key": "GRADER-SECRET"}

    # nothing written has them
    written = written_text(tmp_path)
    for secret in secrets:
        assert secret not in written

    # the log records that they were set, and keeps other values
    log = read_eval_log(logs[0].location)
    assert log.eval.model_generate_config.extra_headers == {
        "Proxy-Authorization": REDACTED
    }
    assert log.eval.model_args["default_headers"] == {
        "X-Gateway-Key": REDACTED,
        "X-Team": "evals",
    }
    assert "api_key" not in log.eval.model_args
    eval_headers = {"Authorization": REDACTED, "X-Trace-Id": "trace"}
    assert log.plan.config.extra_headers == eval_headers
    assert log.eval.model_roles is not None and log.eval.scorers is not None
    role = log.eval.model_roles["grader"]
    assert isinstance(role, ModelConfig)
    assert role.config.extra_headers == {"X-Api-Key": REDACTED}
    grader_url = (
        f"https://{REDACTED}@grader-test.invalid/v1?api-version=2&api-key={REDACTED}"
    )
    assert role.base_url == grader_url
    assert log.eval.model_base_url == f"https://{REDACTED}@redaction-test.invalid"
    assert role.args == {"auth_token": REDACTED}
    scorer_options = log.eval.scorers[0].options
    assert scorer_options is not None
    assert scorer_options["model"] == {
        "model": "mockllm/grader",
        "config": {"extra_headers": {"X-Api-Key": REDACTED}},
        "base_url": grader_url,
        "model_args": {"auth_token": REDACTED},
    }
    assert scorer_options["config"]["extra_headers"] == {"Cookie": REDACTED}

    assert log.samples is not None
    ok_sample, rejected_sample = log.samples
    events = [
        event
        for sample in log.samples
        for event in sample.events
        if isinstance(event, ModelEvent)
    ]
    assert len(events) == 2
    for event in events:
        assert event.config.extra_headers == eval_headers
        assert event.call is not None
        request_headers = event.call.request["extra_headers"]
        assert isinstance(request_headers, dict)
        assert request_headers["Authorization"] == REDACTED
        assert request_headers["X-Trace-Id"] == "trace"
    assert ok_sample.error is None
    assert rejected_sample.error is not None
    assert f'"Authorization": "{REDACTED}"' in rejected_sample.error.message

    # the eval set's task listing has the redacted model args
    eval_set_info = json.loads((tmp_path / "logs" / "eval-set.json").read_text())
    assert eval_set_info["tasks"][0]["model_args"]["default_headers"] == {
        "X-Gateway-Key": REDACTED,
        "X-Team": "evals",
    }


def test_credential_model_args_are_not_written_to_logs(tmp_path: Path) -> None:
    success, logs = eval_set(
        Task(dataset=[Sample(input="Hello", target="Hello")], solver=generate()),
        log_dir=str(tmp_path),
        model="mockllm/model",
        model_args={
            "api_key": "KEY-SECRET",
            "aws_access_key_id": "ACCESS-KEY-ID",
            "aws_secret_access_key": "ACCESS-KEY-SECRET",
            "aws_region": "us-east-1",
            "auth_token": "TOKEN-SECRET",
            "extra_body": {"token": "request data"},
            "retries": 3,
        },
        ctl_server=False,
    )
    assert success
    recorded = {
        "auth_token": REDACTED,
        "extra_body": {"token": "request data"},
        "retries": 3,
    }
    assert read_eval_log(logs[0].location).eval.model_args == recorded
    eval_set_info = json.loads((tmp_path / "eval-set.json").read_text())
    assert eval_set_info["tasks"][0]["model_args"] == recorded
    written = written_text(tmp_path)
    for value in [
        "KEY-SECRET",
        "ACCESS-KEY-ID",
        "ACCESS-KEY-SECRET",
        "us-east-1",
        "TOKEN-SECRET",
    ]:
        assert value not in written


@solver
def _with_helper(helper: Model, config: GenerateConfig) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        return state

    return solve


def test_model_in_solver_spec_is_not_written_to_logs(tmp_path: Path) -> None:
    helper = {
        "model": "mockllm/helper",
        "config": {"extra_headers": {"Authorization": "SECRET"}},
        "base_url": None,
        "model_args": {"auth_token": "SECRET"},
    }
    args = {
        "helper": helper,
        "config": GenerateConfig(extra_headers={"Cookie": "SECRET"}),
    }
    log = eval(
        Task(dataset=[Sample(input="Hello", target="Hello")]),
        solver=SolverSpec("_with_helper", args=args, args_passed=args),
        log_dir=str(tmp_path),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert "SECRET" not in written_text(tmp_path)
    recorded = read_eval_log(log.location).eval.solver_args
    assert recorded is not None
    assert recorded["helper"]["model_args"] == {"auth_token": REDACTED}
    assert recorded["config"]["extra_headers"] == {"Cookie": REDACTED}


def test_rewriting_a_log_redacts_its_credentials(tmp_path: Path) -> None:
    log = eval(
        Task(dataset=[Sample(input="Hello", target="Hello")], solver=generate()),
        log_dir=str(tmp_path / "logs"),
        log_format="json",
        model=get_model(
            "mockllm/model",
            base_url="https://user:p[w@model-test.invalid/v1?api-key=SECRET",
            auth_token="SECRET",
        ),
        extra_headers={"Authorization": "SECRET"},
    )[0]
    assert (
        log.eval.model_base_url
        == f"https://{REDACTED}@model-test.invalid/v1?api-key={REDACTED}"
    )

    # a log written before credentials were redacted records them
    plaintext = tmp_path / "plaintext.json"
    plaintext.write_text(Path(log.location).read_text().replace(REDACTED, "SECRET"))
    before = read_eval_log(str(plaintext))
    assert before.eval.model_args == {"auth_token": "SECRET"}
    assert (
        before.eval.model_base_url
        == "https://SECRET@model-test.invalid/v1?api-key=SECRET"
    )
    assert before.plan.config.extra_headers == {"Authorization": "SECRET"}

    rewritten = tmp_path / "rewritten.json"
    write_eval_log(before, str(rewritten))
    assert "SECRET" in plaintext.read_text()
    assert "SECRET" not in rewritten.read_text()


def test_log_redaction_leaves_config_and_model_identity_unchanged() -> None:
    def model(config: GenerateConfig, key: str) -> Model:
        headers = {"X-Api-Key": key}
        return get_model(
            "openai/gpt-4o-mini", api_key="k", config=config, default_headers=headers
        )

    config = GenerateConfig(extra_headers={"Authorization": "Bearer SECRET"})
    other = GenerateConfig(extra_headers={"Authorization": "Bearer OTHER"})
    event = ModelEvent(
        model="openai/gpt-4o-mini",
        input=[],
        tools=[],
        tool_choice="auto",
        config=config,
        output=ModelOutput.from_content("openai/gpt-4o-mini", ""),
    )
    assert "SECRET" not in event.model_dump_json()
    assert event.model_dump(include={"config": {"extra_headers"}}) == {
        "config": {"extra_headers": {"Authorization": REDACTED}}
    }

    # the config itself is compared and keyed with its headers
    assert event.config.extra_headers == {"Authorization": "Bearer SECRET"}
    assert config.model_dump()["extra_headers"] == {"Authorization": "Bearer SECRET"}
    assert _same_request_config(event.config, config)
    assert not _same_request_config(event.config, other)
    assert model(config, "SECRET") is model(config, "SECRET")
    assert model(config, "SECRET") is not model(other, "SECRET")
    assert model(config, "SECRET") is not model(config, "OTHER")

    # a model config carries a model to another process with its credentials
    grader = get_model(
        "mockllm/grader",
        base_url="https://user:SECRET@grader-test.invalid/v1",
        config=config,
        auth_token="SECRET",
    )
    model_config = model_to_model_config(grader)
    assert "SECRET" not in model_config.model_dump_json()
    assert model_config.model_dump(include={"args": {"auth_token"}}) == {
        "args": {"auth_token": REDACTED}
    }
    by_hand = ModelConfig(model="mockllm/grader", args={"api_key": "SECRET", "n": 1})
    assert by_hand.model_dump()["args"] == {"n": 1}
    carried = model_config_to_model(pickle.loads(pickle.dumps(model_config)))
    assert carried.api.base_url == grader.api.base_url
    assert carried.config.extra_headers == config.extra_headers
    assert carried.model_args == {"auth_token": "SECRET"}


async def test_model_refuses_to_send_redacted_credentials() -> None:
    header = GenerateConfig(extra_headers={"Authorization": REDACTED})
    from_log = [
        (get_model("mockllm/model", config=header), None),
        (get_model("mockllm/model", default_headers={"Authorization": REDACTED}), None),
        (get_model("mockllm/model"), header),
    ]
    for model, config in from_log:
        with pytest.raises(PrerequisiteError, match="Authorization"):
            await model.generate("Hello", config=config or GenerateConfig())
        with pytest.raises(PrerequisiteError, match="Authorization"):
            await model.count_tokens("Hello", config=config)
    with pytest.raises(PrerequisiteError, match="Authorization"):
        await from_log[0][0].compact([ChatMessageUser(content="Hello")], [])
    for url in [
        f"https://{REDACTED}@model-test.invalid/v1",
        f"https://model-test.invalid/v1?api-version=1&mask={REDACTED}",
    ]:
        with pytest.raises(PrerequisiteError, match="base_url"):
            await get_model("mockllm/model", base_url=url).generate("Hello")

    # the marker is refused whatever its name
    marked: list[dict[str, Any]] = [
        {"mask": REDACTED},
        {"extra_body": {"token": REDACTED}},
    ]
    for model_args in marked:
        with pytest.raises(PrerequisiteError, match="model_args"):
            await get_model("mockllm/model", **model_args).generate("Hello")

    # text that contains the marker is not a redacted credential
    model = get_model(
        "mockllm/model",
        base_url=f"https://model-test.invalid/v1?mask=Bearer%20{REDACTED}",
        mask=f"Bearer {REDACTED}",
    )
    # a model is checked as it was created: args changed later (here to refer
    # to themselves) are not walked on each request
    model.model_args["cyclic"] = model.model_args
    config = GenerateConfig(extra_headers={"Authorization": f"Not {REDACTED}"})
    assert (await model.generate("Hello", config=config)).completion


def test_model_args_without_credentials_are_recorded_as_before() -> None:
    # logs written before redaction hold these forms and eval set task
    # identifiers hash them, so a change here stops an eval set finding its logs
    class Settings(BaseModel):
        retries: int = 1
        region: str | None = None

    def on_reply() -> None: ...

    model = get_model("mockllm/model", settings=Settings(), on_reply=on_reply)

    # the evaluated model and a role model
    assert model_to_model_config(model).model_dump()["args"] == {
        "settings": {"retries": 1},
        "on_reply": None,
    }
    # a model passed as a task, solver or scorer argument
    assert registry_value(model)["model_args"] == {
        "settings": {"retries": 1, "region": None},
        "on_reply": "on_reply",
    }


async def test_http_log_message_redacts_base_url_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda request: httpx2.Response(200))
    )
    HttpxHooks(client)
    with caplog.at_level(HTTP, logger="inspect_ai.model._providers.util.hooks"):
        await client.get(
            "https://user:SECRET@example.test/v1/models?api-version=2&api-key=SECRET"
        )
    assert (
        "GET https://<redacted>@example.test/v1/models?api-version=2&api-key=<redacted> "
        in caplog.text
    )
    assert "SECRET" not in caplog.text


async def test_http_log_message_omits_the_servers_reason_phrase(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # a server's reason phrase can repeat the request target
    phrase = b"No route for /v1/models?api-key=SECRET"
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(404, extensions={"reason_phrase": phrase})
        )
    )
    HttpxHooks(client)
    with caplog.at_level(HTTP, logger="inspect_ai.model._providers.util.hooks"):
        response = await client.get("https://example.test/v1/models?api-key=SECRET")
    assert response.reason_phrase == phrase.decode()
    assert '404 Not Found"' in caplog.text
    assert "SECRET" not in caplog.text


async def test_http_log_message_for_a_status_code_with_no_standard_reason_phrase(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda request: httpx2.Response(529))
    )
    HttpxHooks(client)
    with caplog.at_level(HTTP, logger="inspect_ai.model._providers.util.hooks"):
        await client.get("https://example.test/v1/models")
    assert 'GET https://example.test/v1/models "HTTP/1.1 529" ' in caplog.text


def test_dataset_location_credentials_are_redacted(tmp_path: Path) -> None:
    location = "https://user:SECRET@data.example/d.csv?sv=2024-01-01&sig=SECRET"
    shown = f"https://{REDACTED}@data.example/d.csv?sv=2024-01-01&sig={REDACTED}"
    log = eval(
        Task(
            dataset=MemoryDataset(
                [Sample(input="Hello", target="Hello")], location=location
            ),
            solver=generate(),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
        log_format="json",
    )[0]
    assert log.eval.dataset.location == shown
    assert "SECRET" not in Path(log.location).read_text()

    # rewriting a log written before the location was redacted redacts it
    log.eval.dataset.location = location
    rewritten = tmp_path / "rewritten.json"
    write_eval_log(log, str(rewritten))
    assert "SECRET" not in rewritten.read_text()
    assert read_eval_log(str(rewritten)).eval.dataset.location == shown

    # a URL's scheme can be in either case
    dataset = EvalDataset(location="HTTPS://user:SECRET@data.example/d.csv")
    assert dataset.model_dump()["location"] == f"HTTPS://{REDACTED}@data.example/d.csv"


@pytest.mark.parametrize(
    "location",
    [
        # `@` and `#` mean other things outside an HTTP URL
        "abfs://container@account.dfs.core.windows.net/d.csv",
        "github://org:repo@main/data/d.csv",
        "s3://bucket/run#3/key=train/d.jsonl",
        "/data/run#3/key=train/d.jsonl",
        None,
    ],
)
def test_dataset_location_that_is_not_an_http_url_is_recorded_as_given(
    location: str | None,
) -> None:
    assert EvalDataset(location=location).model_dump()["location"] == location


def test_dataset_location_given_as_a_path_is_recorded(tmp_path: Path) -> None:
    log = eval(
        Task(
            dataset=MemoryDataset(
                [Sample(input="Hello", target="Hello")],
                location=cast(str, Path.cwd() / "data" / "d.jsonl"),
            ),
            solver=generate(),
        ),
        model="mockllm/model",
        log_dir=str(tmp_path / "logs"),
    )[0]
    assert log.status == "success"
    assert log.eval.dataset.location == "data/d.jsonl"


_MCP_SECRET = "MCP-SECRET"


def _mcp_servers() -> list[MCPServerConfigHTTP]:
    return [
        MCPServerConfigHTTP(
            name="with_header",
            type="http",
            url="https://mcp.example.com/mcp",
            headers={"Authorization": f"Bearer {_MCP_SECRET}", "X-Region": "eu"},
        ),
        MCPServerConfigHTTP(
            name="with_query",
            type="http",
            url=f"https://mcp.example.com/mcp?api_key={_MCP_SECRET}&region=eu",
        ),
    ]


_mcp_servers_seen: list[MCPServerConfigHTTP] = []


@solver
def _with_mcp_servers(mcp_servers: list[MCPServerConfigHTTP]) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        _mcp_servers_seen.extend(mcp_servers)
        return state

    return solve


@agent
def _agent_with_mcp_servers(mcp_servers: list[MCPServerConfigHTTP]) -> Agent:
    async def execute(state: AgentState) -> AgentState:
        _mcp_servers_seen.extend(mcp_servers)
        return state

    return execute


@pytest.mark.parametrize("as_agent", [False, True])
def test_mcp_server_credentials_are_not_written_to_logs(
    tmp_path: Path, as_agent: bool
) -> None:
    _mcp_servers_seen.clear()
    solver_ = (
        _agent_with_mcp_servers(mcp_servers=_mcp_servers())
        if as_agent
        else _with_mcp_servers(mcp_servers=_mcp_servers())
    )
    log = eval(
        Task(dataset=[Sample(input="Hello", target="Hello")], solver=solver_),
        log_dir=str(tmp_path),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    # the solver still gets the real credentials
    assert _mcp_servers_seen == _mcp_servers()
    assert _MCP_SECRET not in written_text(tmp_path)
    step = read_eval_log(log.location).plan.steps[0]
    for params in (step.params, step.params_passed):
        with_header, with_query = params["mcp_servers"]
        assert with_header["headers"] == {"Authorization": REDACTED, "X-Region": "eu"}
        assert with_header["url"] == "https://mcp.example.com/mcp"
        assert with_query["headers"] is None
        assert with_query["url"] == (
            f"https://mcp.example.com/mcp?api_key={REDACTED}&region=eu"
        )


def test_mcp_server_config_in_solver_spec_is_not_written_to_logs(
    tmp_path: Path,
) -> None:
    args = {"mcp_servers": _mcp_servers()}
    log = eval(
        Task(dataset=[Sample(input="Hello", target="Hello")]),
        solver=SolverSpec("_with_mcp_servers", args=args, args_passed=args),
        log_dir=str(tmp_path),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert _MCP_SECRET not in written_text(tmp_path)
    recorded = read_eval_log(log.location).eval.solver_args
    assert recorded is not None
    assert recorded["mcp_servers"][0]["headers"]["Authorization"] == REDACTED


def test_mcp_server_config_given_as_a_dict_is_recorded_as_given(
    tmp_path: Path,
) -> None:
    args = {"mcp_servers": [server.model_dump() for server in _mcp_servers()]}
    log = eval(
        Task(dataset=[Sample(input="Hello", target="Hello")]),
        solver=SolverSpec("_with_mcp_servers", args=args, args_passed=args),
        log_dir=str(tmp_path),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert _MCP_SECRET in written_text(tmp_path)
    recorded = read_eval_log(log.location).eval.solver_args
    assert recorded == args
    assert registry_value(args) == args
    assert redact_model_dicts(args) == args


class _TimedServer(MCPServerConfigHTTP):
    timeout: int = 30


def test_mcp_server_config_subclass_is_redacted() -> None:
    server = _TimedServer(
        name="s",
        type="http",
        url=f"https://mcp.example.com/?token={_MCP_SECRET}",
        headers={"Authorization": f"Bearer {_MCP_SECRET}", "X-Region": "eu"},
    )
    for recorded in (registry_value(server), redact_model_dicts(server)):
        assert isinstance(recorded, _TimedServer)
        assert recorded.headers == {"Authorization": REDACTED, "X-Region": "eu"}
        assert recorded.url == f"https://mcp.example.com/?token={REDACTED}"
        assert recorded.timeout == 30
    assert server.headers is not None
    assert _MCP_SECRET in server.headers["Authorization"]
    assert _MCP_SECRET in server.url


def test_mcp_server_config_nested_in_an_object_is_recorded_as_given() -> None:
    class Options(BaseModel):
        server: MCPServerConfigHTTP

    options = Options(server=_mcp_servers()[0])
    assert registry_value(options) is options
    assert redact_model_dicts(options) is options


@scorer(metrics=[accuracy()])
def _scored_with_mcp_servers(
    servers: list[MCPServerConfigHTTP], name: str = "", type: str = "", url: str = ""
) -> Scorer:
    async def score(state: TaskState, target: Target) -> Score:
        return Score(value=1)

    return score


@pytest.mark.parametrize("from_results", [False, True])
@pytest.mark.parametrize("credential", ["header", "url", "none"])
@pytest.mark.parametrize(
    "sibling_args", [False, True], ids=["plain_args", "sibling_config_keys"]
)
def test_scorers_with_redacted_mcp_servers_are_not_rebuilt_from_a_log(
    tmp_path: Path, credential: str, from_results: bool, sibling_args: bool
) -> None:
    server = MCPServerConfigHTTP(
        name="vault",
        type="http",
        url=f"https://mcp.example.com/mcp?api_key={_MCP_SECRET}"
        if credential == "url"
        else "https://mcp.example.com/mcp",
        headers={"Authorization": f"Bearer {_MCP_SECRET}"}
        if credential == "header"
        else None,
    )
    args: dict[str, Any] = {"servers": [server]}
    if sibling_args:
        args.update(name="outer", type="http", url="https://outer.example.com/mcp")
    log = eval(
        Task(
            dataset=[Sample(input="Hello", target="Hello")],
            scorer=_scored_with_mcp_servers(**args),
        ),
        log_dir=str(tmp_path),
        model="mockllm/model",
    )[0]
    assert log.status == "success"
    assert _MCP_SECRET not in written_text(tmp_path)
    log = read_eval_log(log.location)
    if from_results:
        log.eval.scorers = None
    if credential == "none":
        assert len(resolve_scorers(log, None, None)) == 1
    else:
        # the scorer would be rebuilt with the redaction marker as its credential
        with pytest.raises(PrerequisiteError) as ex:
            resolve_scorers(log, None, None)
        assert "(vault)" in str(ex.value.message)
        assert (
            len(resolve_scorers(log, "_scored_with_mcp_servers", {"servers": [server]}))
            == 1
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example.com/?label=<redacted>",
        "https://mcp.example.com/?label=%3Credacted%3E",
        "https://mcp.example.com/#label=<redacted>",
    ],
)
def test_mcp_server_url_marker_is_detected_regardless_of_parameter_name(
    url: str,
) -> None:
    server = MCPServerConfigHTTP(name="labelled", type="http", url=url)
    assert mcp_server_config_for_log(server).url == url
    assert redacted_mcp_server_names([server.model_dump()]) == ["labelled"]


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize("headers", [None, {}, {"Authorization": REDACTED}])
def test_saved_mcp_config_recognition(
    transport: str, headers: dict[str, str] | None
) -> None:
    config: dict[str, Any] = {
        "type": transport,
        "name": "vault",
        "url": f"https://mcp.example/?token={REDACTED}",
    }
    if headers is not None:
        config["headers"] = headers
    assert redacted_mcp_server_names({"servers": [config]}) == ["vault"]
    for field, value in (("type", "stdio"), ("name", None), ("url", None)):
        assert redacted_mcp_server_names(config | {field: value}) == []


def test_generate_config_for_log_redacts_webhook_config_uris() -> None:
    from inspect_ai.model._generate_config import generate_config_for_log
    from inspect_ai.model._model_config import ModelConfig

    raw_uri = (
        "https://user:HOOK-PASS@hooks.example.invalid/cb?token=HOOK-SECRET&env=prod"
    )
    clean_uri = "https://hooks.example.invalid/cb?env=prod"
    config = GenerateConfig(
        extra_body={
            "webhook_config": {"uris": [raw_uri, clean_uri], "events": ["completed"]},
            "labels": {"run": "1"},
        }
    )

    logged = generate_config_for_log(config)
    assert logged is not config
    assert logged.extra_body is not None
    redacted_uris = logged.extra_body["webhook_config"]["uris"]
    assert "HOOK-PASS" not in redacted_uris[0]
    assert "HOOK-SECRET" not in redacted_uris[0]
    assert "env=prod" in redacted_uris[0]
    assert redacted_uris[1] == clean_uri
    assert logged.extra_body["webhook_config"]["events"] == ["completed"]
    assert logged.extra_body["labels"] == {"run": "1"}
    # Original config stays intact for the outgoing request.
    assert config.extra_body is not None
    assert config.extra_body["webhook_config"]["uris"] == [raw_uri, clean_uri]

    # Serializing through GenerateConfigForLog strips the credentials as well.
    serialized = ModelConfig(
        model="google/gemini-helium", config=config
    ).model_dump_json()
    assert "HOOK-PASS" not in serialized
    assert "HOOK-SECRET" not in serialized

    # Tuple uris stay tuples; configs without credentials return unchanged.
    tuple_cfg = GenerateConfig(extra_body={"webhook_config": {"uris": (raw_uri,)}})
    tuple_logged = generate_config_for_log(tuple_cfg)
    assert tuple_logged.extra_body is not None
    assert isinstance(tuple_logged.extra_body["webhook_config"]["uris"], tuple)
    assert "HOOK-SECRET" not in tuple_logged.extra_body["webhook_config"]["uris"][0]

    clean_cfg = GenerateConfig(extra_body={"webhook_config": {"uris": [clean_uri]}})
    assert generate_config_for_log(clean_cfg) is clean_cfg

    # Pydantic BaseModel webhook_config (accepted by provider JSON normalization).
    from pydantic import BaseModel

    class _WebhookConfig(BaseModel):
        uris: list[str]

    model_webhook = _WebhookConfig(uris=[raw_uri, clean_uri])
    model_cfg = GenerateConfig(extra_body={"webhook_config": model_webhook})
    model_serialized = ModelConfig(
        model="google/gemini-helium", config=model_cfg
    ).model_dump_json()
    assert "HOOK-PASS" not in model_serialized
    assert "HOOK-SECRET" not in model_serialized
    assert model_webhook.uris == [raw_uri, clean_uri]
