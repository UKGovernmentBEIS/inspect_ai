import json
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from typing import Any, NamedTuple
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio.abc import TaskStatus
from openai.types.chat import ChatCompletion
from test_helpers.utils import skip_if_github_action, skip_if_no_vllm

from inspect_ai._util.constants import BASE_64_DATA_REMOVED
from inspect_ai._util.images import UnresolvedMediaError
from inspect_ai.event import ModelEvent
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    ContentImage,
    ContentText,
    ContentVideo,
    GenerateConfig,
    get_model,
    get_model_info,
    messages_to_openai,
)
from inspect_ai.model._model_config import model_to_model_config
from inspect_ai.model._model_data.model_data import ModelInfo
from inspect_ai.model._model_info import _get_model_info_direct, set_model_info
from inspect_ai.model._providers.vllm import (
    CONTEXT_WINDOW_MAX_ATTEMPTS,
    VLLMAPI,
    _server_context_length,
)
from inspect_ai.tool import ToolCall, ToolCallError


class _VLLMHTTPServer(NamedTuple):
    base_url: str
    paths: list[str]
    requests: list[dict[str, Any]]


@pytest.fixture
def vllm_http_server(
    monkeypatch: pytest.MonkeyPatch,
    isolated_model_registry: None,
) -> Iterator[_VLLMHTTPServer]:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    paths: list[str] = []
    requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self, payload: dict[str, object]) -> None:
            paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_GET(self) -> None:
            self.reply({"data": [{"id": "my-model", "max_model_len": 4096}]})

        def do_POST(self) -> None:
            requests.append(
                json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            )
            chat = self.path == "/v1/chat/completions"
            choice = (
                {"message": {"role": "assistant", "content": "ok"}}
                if chat
                else {"text": "ok"}
            )
            self.reply(
                {
                    "id": "stub-completion",
                    "created": 0,
                    "model": "my-model",
                    "object": "chat.completion" if chat else "text_completion",
                    "choices": [{"index": 0, "finish_reason": "stop", **choice}],
                }
            )

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield _VLLMHTTPServer(
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                paths=paths,
                requests=requests,
            )
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "provider,model_args,path",
    [
        pytest.param("vllm", {}, "/v1/chat/completions", id="default-lazy"),
        pytest.param("vllm", {"lazy_init": False}, "/v1/chat/completions", id="eager"),
        pytest.param("vllm-completions", {}, "/v1/completions", id="completions"),
    ],
)
async def test_vllm_generate_against_http_server(
    vllm_http_server: _VLLMHTTPServer,
    provider: str,
    model_args: dict[str, Any],
    path: str,
) -> None:
    async with get_model(
        f"{provider}/my-model",
        base_url=vllm_http_server.base_url,
        config=GenerateConfig(max_retries=0),
        memoize=False,
        **model_args,
    ) as model:
        assert (await model.generate("Hi")).completion == "ok"
    assert vllm_http_server.paths == ["/v1/models", path]


async def test_vllm_video_input(vllm_http_server: _VLLMHTTPServer) -> None:
    video = "data:video/mp4;base64,AAAA"
    image = "data:image/png;base64,iVBORw0KGgo="
    message = ChatMessageUser(
        content=[
            ContentText(text="Compare"),
            ContentImage(image=image),
            ContentVideo(video=video, format="mp4"),
            ContentText(text="with this clip"),
            ContentVideo(video="data:;base64,AQID", format="mov"),
        ]
    )
    init_transcript(Transcript())
    async with get_model(
        "vllm/my-model", base_url=vllm_http_server.base_url, memoize=False
    ) as model:
        assert (await model.generate([message])).completion == "ok"

    (request,) = vllm_http_server.requests
    assert request["messages"][0]["content"] == [
        {"type": "text", "text": "Compare"},
        {"type": "image_url", "image_url": {"url": image, "detail": "auto"}},
        {"type": "video_url", "video_url": {"url": video}},
        {"type": "text", "text": "with this clip"},
        {"type": "video_url", "video_url": {"url": "data:video/quicktime;base64,AQID"}},
    ]
    (event,) = [e for e in transcript().events if isinstance(e, ModelEvent)]
    assert event.call is not None
    redacted_video = {"type": "video_url", "video_url": {"url": BASE_64_DATA_REMOVED}}
    assert event.call.request["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Compare"},
                {
                    "type": "image_url",
                    "image_url": {"url": BASE_64_DATA_REMOVED, "detail": "auto"},
                },
                redacted_video,
                {"type": "text", "text": "with this clip"},
                redacted_video,
            ],
        }
    ]


async def test_openai_chat_still_rejects_video() -> None:
    video = ContentVideo(video="data:video/mp4;base64,AAAA", format="mp4")
    with pytest.raises(RuntimeError, match="Video content is not currently supported"):
        await messages_to_openai([ChatMessageUser(content=[video])])


async def test_vllm_serializer_rejects_unresolved_video(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    api = VLLMAPI("my-model")
    message = ChatMessageUser(
        content=[ContentVideo(video="file:///tmp/clip.mp4", format="mp4")]
    )
    with pytest.raises(UnresolvedMediaError, match="materialized"):
        await api.messages_to_openai([message])


@pytest.mark.parametrize("follow_up", ["", "Try again."])
async def test_vllm_mistral_preserves_timeout_after_image(
    monkeypatch: pytest.MonkeyPatch, follow_up: str
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    image = "data:image/png;base64,AAAA"
    create = AsyncMock(
        return_value=ChatCompletion(
            id="stub", created=0, model="my-model", object="chat.completion", choices=[]
        )
    )
    async with get_model(
        "vllm/my-model",
        base_url="http://localhost:8000/v1",
        is_mistral=True,
        lazy_init=False,
        memoize=False,
    ) as model:
        assert isinstance(model.api, VLLMAPI)
        monkeypatch.setattr(model.api, "_register_context_window", AsyncMock())
        monkeypatch.setattr(model.api.client.chat.completions, "create", create)
        await model.generate(
            [
                ChatMessageAssistant(
                    content="",
                    tool_calls=[
                        ToolCall(id="a", function="draw", arguments={}),
                        ToolCall(id="b", function="post", arguments={}),
                    ],
                ),
                ChatMessageTool(tool_call_id="a", content=[ContentImage(image=image)]),
                ChatMessageTool(
                    tool_call_id="b",
                    content="",
                    error=ToolCallError(type="timeout", message="Post timed out."),
                ),
                *([ChatMessageUser(content=follow_up)] if follow_up else []),
            ]
        )

    assistant, first, second = create.call_args.kwargs["messages"]
    assert [call["id"] for call in assistant["tool_calls"]] == ["a", "b"]
    assert first["role"] == second["role"] == "tool"
    assert [first["tool_call_id"], second["tool_call_id"]] == ["a", "b"]
    assert first["content"] == "Image content is included below."
    assert second["content"] == f"Error: Post timed out.[Image: {image}]{follow_up}"


async def test_vllm_reresolve_preserves_pending_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    api = VLLMAPI("my-model", base_url="http://localhost:8000/v1", lazy_init=False)
    requests = api._client_requests
    await api.aclose()

    rebuild_queued = anyio.Event()

    async def request(*, task_status: TaskStatus[anyio.CancelScope]) -> None:
        with requests.request(), anyio.CancelScope() as scope:
            task_status.started(scope)
            await anyio.Event().wait()

    async def rebuild() -> None:
        rebuild_queued.set()
        async with requests.rebuild():
            assert request_scope.cancel_called

    try:
        async with anyio.create_task_group() as tasks:
            request_scope = await tasks.start(request)
            tasks.start_soon(rebuild)
            await rebuild_queued.wait()
            await api._resolve_server_off_loop()
            assert api._client_requests is requests
            assert requests.rebuilding
            request_scope.cancel()
        assert not requests.rebuilding
    finally:
        await api.aclose()


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_vllm
async def test_vllm_api() -> None:
    model = get_model(
        "vllm/EleutherAI/pythia-70m",
        config=GenerateConfig(
            max_tokens=1,
            seed=42,
            temperature=0.7,
            top_p=0.9,
            top_k=None,
            frequency_penalty=0.0,
            presence_penalty=0.0,
        ),
        device=0,
        # this allows us to run base models with the chat message scaffolding:
        chat_template="{% for message in messages %}{{ message.content }}{% endfor %}",
    )
    message = ChatMessageUser(content="Lorem ipsum dolor")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


def test_server_context_length_matches_model_id() -> None:
    data = {
        "data": [
            {"id": "other/model", "max_model_len": 4096},
            {"id": "my/model", "max_model_len": 8192},
        ]
    }
    assert _server_context_length(data, "my/model") == 8192


def test_server_context_length_falls_back_to_sole_entry() -> None:
    data = {"data": [{"id": "served/model", "max_model_len": 8192}]}
    assert _server_context_length(data, "unmatched") == 8192


def test_server_context_length_ambiguous_no_match_returns_none() -> None:
    data = {
        "data": [
            {"id": "a/model", "max_model_len": 4096},
            {"id": "b/model", "max_model_len": 8192},
        ]
    }
    assert _server_context_length(data, "unmatched") is None


def test_server_context_length_missing_or_empty() -> None:
    assert (
        _server_context_length({"data": [{"id": "served/model"}]}, "served/model")
        is None
    )
    assert _server_context_length({"data": []}, "x") is None
    assert _server_context_length({}, "x") is None


# vLLM sets max_model_len on base model cards only; a LoRA adapter's card
# carries `parent` instead. That has held since max_model_len was added to
# ModelCard in v0.5.0 (PR #4643, which touched the base card only) through
# current main, where OpenAIServingModels.show_available_models() appends
# lora_cards built without it. Base cards always come first, and the base
# model is always listed (base_model_paths is never empty).
def _lora_models_response() -> dict:
    return {
        "object": "list",
        "data": [
            {
                "id": "meta-llama/Llama-3-8B",
                "object": "model",
                "owned_by": "vllm",
                "root": "meta-llama/Llama-3-8B",
                "parent": None,
                "max_model_len": 8192,
            },
            {
                "id": "my-adapter",
                "object": "model",
                "owned_by": "vllm",
                "root": "/adapters/my-adapter",
                "parent": "meta-llama/Llama-3-8B",
                "max_model_len": None,
            },
        ],
    }


def test_server_context_length_lora_adapter_uses_parent() -> None:
    """An adapter card has no window of its own; its parent's applies."""
    assert (
        _server_context_length(
            _lora_models_response(), "my-adapter", "meta-llama/Llama-3-8B"
        )
        == 8192
    )


def test_server_context_length_lora_adapter_without_parent() -> None:
    """Adapter cards omitted `parent` in vLLM before v0.6.3."""
    data = _lora_models_response()
    del data["data"][1]["parent"]
    assert _server_context_length(data, "my-adapter", "meta-llama/Llama-3-8B") == 8192


def test_server_context_length_lora_adapter_with_served_model_name() -> None:
    """`--served-model-name` renames the base card; `parent` still points at it."""
    data = _lora_models_response()
    data["data"][0]["id"] = "llama3"
    data["data"][1]["parent"] = "llama3"
    assert _server_context_length(data, "my-adapter", "meta-llama/Llama-3-8B") == 8192


def test_server_context_length_unrelated_parent_not_borrowed() -> None:
    """A dangling parent doesn't reach across to an unrelated model's window."""
    data = _lora_models_response()
    data["data"][1]["parent"] = "someone/else"
    assert _server_context_length(data, "my-adapter", "other/base") is None


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self._status = status

    def raise_for_status(self) -> None:
        if self._status >= 400:
            raise RuntimeError(f"HTTP {self._status}")

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """Stands in for ``http_client``, replaying one outcome per GET."""

    def __init__(self, *outcomes: object) -> None:
        self._outcomes = list(outcomes)
        self._last: object = None
        self.calls = 0

    async def get(self, url: str, **kwargs: object) -> _FakeResponse:
        self.calls += 1
        outcome = self._outcomes.pop(0) if self._outcomes else self._last
        self._last = outcome
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, _FakeResponse)
        return outcome


def _vllm_api(model_name: str, client: _FakeClient) -> VLLMAPI:
    api = VLLMAPI(model_name=model_name, base_url="http://localhost:8000/v1")
    api.base_url = "http://localhost:8000/v1"
    api.http_client = client
    return api


@pytest.fixture
def isolated_model_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep set_model_info() writes out of the process-wide registry."""
    import inspect_ai.model._model_info as _model_info

    monkeypatch.setattr(_model_info, "_custom_models", dict(_model_info._custom_models))
    monkeypatch.setattr(_model_info, "_result_cache", {})


@pytest.mark.anyio
async def test_context_window_unreachable_server_retries(
    isolated_model_registry: None,
) -> None:
    """A server that is briefly unreachable doesn't permanently latch the catalog.

    generate() itself retries through a transient connection failure, so
    latching on the first one would silently revert to the catalog window for
    the rest of the run.
    """
    client = _FakeClient(
        ConnectionError("connection refused"),
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]}),
    )
    api = _vllm_api("my/model", client)

    await api._register_context_window()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert api._context_window_registered is True
    assert client.calls == 2
    assert api._served_context_window == 4096


@pytest.mark.anyio
async def test_context_window_unreachable_server_gives_up(
    isolated_model_registry: None,
) -> None:
    """Retries are bounded so an unreachable endpoint isn't re-probed forever."""
    client = _FakeClient(ConnectionError("connection refused"))
    api = _vllm_api("my/model", client)

    for _ in range(CONTEXT_WINDOW_MAX_ATTEMPTS + 2):
        await api._register_context_window()

    assert api._context_window_registered is True
    assert client.calls == CONTEXT_WINDOW_MAX_ATTEMPTS


@pytest.mark.anyio
async def test_context_window_error_response_latches(
    isolated_model_registry: None,
) -> None:
    """An HTTP response settles the question, whatever its status."""
    client = _FakeClient(_FakeResponse({}, status=404))
    api = _vllm_api("my/model", client)

    await api._register_context_window()
    await api._register_context_window()

    assert api._context_window_registered is True
    assert client.calls == 1


@pytest.mark.anyio
async def test_context_window_lookup_does_not_resolve_provider(
    isolated_model_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Looking up the catalog entry must not instantiate another provider.

    A model whose org prefix collides with an Inspect provider name and which
    misses the catalog (``openai/...``, ``google/...``) would otherwise import
    and construct that provider mid-generate(), just for metadata.
    """
    import inspect_ai.model._model as _model

    # recorded rather than raised: _resolve_model_info swallows any exception
    # from the resolution it attempts, so raising here would go unnoticed
    resolved: list[object] = []

    def spy(model: object, *args: object, **kwargs: object) -> object:
        resolved.append(model)
        raise ValueError("provider unavailable")

    monkeypatch.setattr(_model, "get_model", spy)

    name = "openai/gpt-oss-safeguard-20b"
    assert _get_model_info_direct(name) is None  # catalog miss

    client = _FakeClient(_FakeResponse({"data": [{"id": name, "max_model_len": 4096}]}))
    api = _vllm_api(name, client)
    await api._register_context_window()

    assert resolved == []
    assert api._served_context_window == 4096


@pytest.mark.anyio
async def test_context_window_overrides_explicit_input_tokens(
    isolated_model_registry: None,
) -> None:
    """The served window replaces a catalog entry's explicit input_tokens.

    ``ModelInfo.input_tokens`` prefers the private override read from the
    catalog YAML over ``context_length``, and that is the value compaction
    consumes, so registering the served window has to clear it. max_model_len
    bounds input and output together, so it caps input capacity too.
    """
    catalog = _get_model_info_direct("openai/gpt-5.1")
    assert catalog is not None
    assert catalog.input_tokens != catalog.context_length  # the trap

    client = _FakeClient(
        _FakeResponse({"data": [{"id": "openai/gpt-5.1", "max_model_len": 8192}]})
    )
    model = get_model(
        "vllm/openai/gpt-5.1",
        base_url="http://localhost:8000/v1",
        api_key="stub",
        memoize=False,
    )
    assert isinstance(model.api, VLLMAPI)
    api = model.api
    api.http_client = client
    await api._register_context_window()

    registered = get_model_info(model)
    assert registered is not None
    assert registered.context_length == 8192
    assert registered.output_tokens == catalog.output_tokens
    assert registered.input_tokens == 8192


@pytest.mark.anyio
@skip_if_github_action
@skip_if_no_vllm
async def test_vllm_disable_chat_template() -> None:
    model = get_model(
        "vllm/EleutherAI/pythia-70m",
        config=GenerateConfig(
            max_tokens=1,
            seed=42,
            temperature=0.7,
        ),
        device=0,
        use_chat_template=False,
    )
    message = ChatMessageUser(content="Lorem ipsum dolor")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


@pytest.mark.anyio
async def test_context_window_keeps_explicit_set_model_info(
    isolated_model_registry: None,
) -> None:
    """An explicit set_model_info() wins over the served window.

    Registering it is the caller stating the window they want, sometimes
    deliberately below what the server reports.
    """
    set_model_info("my/model", ModelInfo(context_length=2048))

    client = _FakeClient(
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]})
    )
    api = _vllm_api("my/model", client)

    await api._register_context_window()

    assert _get_model_info_direct("my/model") == ModelInfo(context_length=2048)


@pytest.mark.anyio
async def test_close_reregisters_context_window(
    isolated_model_registry: None,
) -> None:
    """A restarted server may serve a different max_model_len."""
    client = _FakeClient(
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 4096}]}),
        _FakeResponse({"data": [{"id": "my/model", "max_model_len": 8192}]}),
    )
    api = _vllm_api("my/model", client)

    await api._register_context_window()
    assert api._served_context_window == 4096

    api.close()
    assert api._context_window_registered is False

    await api._register_context_window()
    assert client.calls == 2
    assert api._served_context_window == 8192


def test_eager_init_sends_nothing_to_a_redacted_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a base URL read back from an eval log: the model refuses requests, so
    # the provider must not send its own before that
    resolved: list[str | None] = []
    monkeypatch.setattr(
        VLLMAPI, "_resolve_server", lambda self: resolved.append(self._init_base_url)
    )
    for base_url in (
        "http://<redacted>@localhost:8000/v1",
        "http://localhost:8000/v1?api-key=<redacted>",
        "http://localhost:8000/v1",
    ):
        VLLMAPI(model_name="org/model", base_url=base_url, lazy_init=False)
    assert resolved == ["http://localhost:8000/v1"]


@pytest.mark.parametrize("lazy_init", [True, False])
def test_redacted_base_url_is_kept_for_the_log(
    monkeypatch: pytest.MonkeyPatch, lazy_init: bool
) -> None:
    # a log of a model created from a redacted base URL records it again, so
    # that a retry of that log is refused too
    monkeypatch.setenv("VLLM_BASE_URL", "http://localhost:9000/v1")
    base_url = "http://localhost:8000/v1?api-key=<redacted>"
    model = get_model(
        "vllm/org/model", base_url=base_url, lazy_init=lazy_init, memoize=False
    )
    assert model_to_model_config(model).base_url == base_url


def _capture_vllm_launch(
    monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> tuple[VLLMAPI, list[str], dict[str, Any]]:
    """Construct a VLLMAPI that starts a server; capture the launch."""
    import sys
    from subprocess import Popen
    from unittest.mock import Mock

    from inspect_ai.model._providers import vllm as _vllm

    monkeypatch.delenv("VLLM_BASE_URL", raising=False)
    monkeypatch.delenv("INSPECT_EVAL_MODEL_BASE_URL", raising=False)
    monkeypatch.setitem(sys.modules, "vllm", Mock())
    monkeypatch.setattr(_vllm, "_vllm_servers", {})
    captured: dict[str, Any] = {}

    def fake_start_local_server(
        cmd: list[str], **start_kwargs: Any
    ) -> tuple[str, Any, int]:
        captured["cmd"] = cmd
        captured.update(start_kwargs)
        return "http://localhost:1234/v1", Mock(spec=Popen), 1234

    monkeypatch.setattr(_vllm, "start_local_server", fake_start_local_server)
    api = VLLMAPI("org/model", lazy_init=False, **kwargs)
    return api, captured["cmd"], captured


def _flag(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_vllm_started_server_binds_loopback_with_generated_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    api, cmd, captured = _capture_vllm_launch(monkeypatch)
    key = _flag(cmd, "--api-key")
    assert _flag(cmd, "--host") == "127.0.0.1"
    assert captured["host"] == "127.0.0.1"
    assert key != "inspectai" and len(key) >= 32
    assert api.api_key == key
    assert captured["api_key"] == key


def test_vllm_started_server_keeps_configured_host_and_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VLLM_API_KEY", "env-key")
    api, cmd, _ = _capture_vllm_launch(monkeypatch, host="0.0.0.0")
    assert _flag(cmd, "--host") == "0.0.0.0"
    assert _flag(cmd, "--api-key") == "env-key"
    assert api.api_key == "env-key"

    api, cmd, _ = _capture_vllm_launch(monkeypatch, api_key="arg-key")
    assert _flag(cmd, "--api-key") == "arg-key"
    assert api.api_key == "arg-key"


@pytest.mark.parametrize("source", ["arg", "env"])
def test_vllm_started_server_keeps_an_explicit_old_default_key(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    kwargs: dict[str, Any] = {}
    if source == "arg":
        kwargs["api_key"] = "inspectai"
    else:
        monkeypatch.setenv("VLLM_API_KEY", "inspectai")
    api, cmd, _ = _capture_vllm_launch(monkeypatch, **kwargs)
    assert _flag(cmd, "--api-key") == "inspectai"
    assert api.api_key == "inspectai"


def test_vllm_generated_key_is_never_parsed_as_a_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    for _ in range(200):
        _, cmd, _ = _capture_vllm_launch(monkeypatch)
        assert _flag(cmd, "--api-key").isalnum()


def test_vllm_named_server_keeps_default_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    api = VLLMAPI("org/model", base_url="http://localhost:8000/v1", lazy_init=False)
    assert api.api_key == "inspectai"


async def test_lazy_vllm_keeps_endpoint_from_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    first = "http://localhost:8001/v1"
    monkeypatch.setenv("VLLM_BASE_URL", first)
    api = VLLMAPI("acme/endpoint-test")
    monkeypatch.setenv("VLLM_BASE_URL", "http://localhost:8002/v1")
    try:
        endpoint = await api.proxy_endpoint()
        assert endpoint is not None and endpoint[1] == first
        assert api.base_url == first
    finally:
        await api.aclose()


@pytest.mark.parametrize("served", [8192, None])
async def test_preloaded_adapter_keeps_qualified_context_override(
    isolated_model_registry: None, monkeypatch: pytest.MonkeyPatch, served: int | None
) -> None:
    from inspect_ai.model._model_info import get_model_input_tokens

    name = "vllm/acme/base:my-adapter"
    monkeypatch.setattr(
        "inspect_ai.model._providers.vllm.get_adapter_rank", lambda _: None
    )
    set_model_info(name, ModelInfo(context_length=2048))
    async with get_model(
        name, base_url="http://localhost:8000/v1", api_key="stub", memoize=False
    ) as model:
        assert isinstance(model.api, VLLMAPI)
        api = model.api
        assert api.adapter is not None
        api._server.loaded_adapters.add(api.adapter)
        await api._resolve_server_off_loop()
        api.http_client = _FakeClient(
            _FakeResponse({"data": [{"id": "my-adapter", "max_model_len": served}]})
        )
        await api._register_context_window()
        assert get_model_input_tokens(model) == 2048
        info = get_model_info(model)
        assert info is not None and info.input_tokens == 2048
        assert _get_model_info_direct("vllm/acme/base") is None


@pytest.mark.parametrize("suffix", ["/v1/", ""])
async def test_vllm_shares_server_key(
    monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    root = "http://localhost:8001"
    first = VLLMAPI("acme/model", base_url=root + "/v1")
    second = VLLMAPI("acme/model", base_url=root + suffix)
    try:
        assert first._server is second._server
        await first.proxy_endpoint()
        await second.proxy_endpoint()
        assert second.base_url == root + suffix
    finally:
        await first.aclose()
        await second.aclose()


async def test_vllm_startup_wait_obeys_attempt_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tenacity

    from inspect_ai.model._model import AttemptTimeoutError

    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    async with get_model(
        "vllm/acme/locked", base_url="http://localhost:8001/v1", memoize=False
    ) as model:
        assert isinstance(model.api, VLLMAPI)
        api = model.api
        async with anyio.create_task_group() as group:

            async def hold_lock(*, task_status: TaskStatus[None]) -> None:
                async with api._server._init_lock:
                    task_status.started()
                    await anyio.sleep_forever()

            await group.start(hold_lock)
            with anyio.fail_after(4), pytest.raises(tenacity.RetryError) as error:
                await model.generate(
                    "hello", config=GenerateConfig(attempt_timeout=1, max_retries=0)
                )
            group.cancel_scope.cancel()
        assert isinstance(error.value.last_attempt.exception(), AttemptTimeoutError)


async def test_compaction_waits_for_slow_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.model._compaction._compaction import compaction
    from inspect_ai.model._compaction.trim import CompactionTrim

    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    monkeypatch.delenv("VLLM_BASE_URL", raising=False)
    async with get_model(
        "vllm/acme/slow",
        config=GenerateConfig(attempt_timeout=1, max_retries=2),
        memoize=False,
    ) as model:
        assert isinstance(model.api, VLLMAPI)

        async def startup() -> None:
            await anyio.sleep(1.2)

        async def discover() -> None:
            model.api._served_context_window = 8192

        monkeypatch.setattr(model.api, "_ensure_server_started", startup)
        monkeypatch.setattr(model.api, "_register_context_window", discover)

        async def compact() -> None:
            handler = compaction(
                CompactionTrim(threshold=0.9), prefix=[], tools=None, model=model
            )
            await handler.compact_input([ChatMessageUser(content="hello")])

        async with anyio.create_task_group() as group:
            for _ in range(3):
                group.start_soon(compact)
        assert model.api._served_context_window == 8192


async def test_startup_and_generation_share_attempt_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tenacity

    from inspect_ai.model import ModelOutput
    from inspect_ai.model._model import AttemptTimeoutError

    monkeypatch.setattr("inspect_ai.model._providers.vllm._vllm_servers", {})
    async with get_model("vllm/acme/slow", memoize=False) as model:
        assert isinstance(model.api, VLLMAPI)

        async def startup() -> None:
            await anyio.sleep(0.65)

        async def discover() -> None:
            pass

        async def generate(**kwargs: Any) -> ModelOutput:
            await anyio.sleep(0.65)
            return ModelOutput.from_content(model="slow", content="ok")

        monkeypatch.setattr(model.api, "_ensure_server_started", startup)
        monkeypatch.setattr(model.api, "_register_context_window", discover)
        monkeypatch.setattr(model.api, "generate", generate)
        with pytest.raises(tenacity.RetryError) as error:
            await model.generate(
                "hello", config=GenerateConfig(attempt_timeout=1, max_retries=0)
            )
        assert isinstance(error.value.last_attempt.exception(), AttemptTimeoutError)
