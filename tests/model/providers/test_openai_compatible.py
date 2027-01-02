from typing import Any, Literal

import anyio
import httpx2
import pytest
from openai import (
    APIError,
    APIStatusError,
    BadRequestError,
    ContentFilterFinishReasonError,
    LengthFinishReasonError,
)
from openai.types.chat import ChatCompletionChunk
from test_helpers.utils import (
    skip_if_no_openai,
    skip_if_no_together,
)

from inspect_ai._util.environ import environ_var
from inspect_ai.model import (
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    StopReason,
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    get_model,
)
from inspect_ai.model._openai import (
    OpenAIResponseError,
    chat_choices_from_openai,
    openai_chat_completion_stream_final,
    openai_handle_stream_error,
)
from inspect_ai.model._providers._openai_timeout import DEFAULT_OPENAI_REQUEST_TIMEOUT
from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
from inspect_ai.model._providers.together import TogetherAIAPI
from inspect_ai.model._stream import ModelStreamObserver, model_stream_observer
from inspect_ai.tool import ToolInfo


@skip_if_no_together
async def test_openai_compatible_together() -> None:
    model = get_model(
        "openai-api/together/Qwen/Qwen3.5-9B",
        base_url="https://api.together.xyz/v1",
        config=GenerateConfig(
            frequency_penalty=0.0,
            stop_seqs=None,
            max_tokens=50,
            presence_penalty=0.0,
            logit_bias=dict([(42, 10), (43, -10)]),
            seed=None,
            temperature=0.0,
            top_p=1.0,
            # reasoning would otherwise consume the small max_tokens budget
            extra_body={"reasoning": {"enabled": False}},
        ),
    )

    message = ChatMessageUser(content="This is a test string. What are you?")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


@pytest.mark.parametrize("strict_tools", [True, False])
def test_strict_tools_model_arg(strict_tools: bool) -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        strict_tools=strict_tools,
    )

    tools = api.tools_to_openai([ToolInfo(name="test_tool", description="Test tool")])
    assert tools[0]["function"]["strict"] is strict_tools


def test_strict_tools_default_true() -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
    )

    tools = api.tools_to_openai([ToolInfo(name="test_tool", description="Test tool")])
    assert tools[0]["function"]["strict"] is True


async def test_responses_phase_model_arg(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test responses_phase is an openai-api model arg, not an SDK arg."""
    captured: dict[str, Any] = {}

    async def mock_generate_responses(**kwargs: Any) -> ModelOutput:
        captured.update(kwargs)
        return ModelOutput.from_content(model="gpt-5", content="ok")

    monkeypatch.setattr(
        "inspect_ai.model._providers.openai_compatible.generate_responses",
        mock_generate_responses,
    )
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        responses_api=True,
        responses_phase=True,
    )
    try:
        assert api.responses_phase is True
        assert "responses_phase" not in api.model_args

        await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )
        assert captured["synthesize_phase"] is True
    finally:
        await api.aclose()


@skip_if_no_openai
async def test_openai_responses_compatible() -> None:
    with environ_var("OPENAI_BASE_URL", "https://api.openai.com/v1"):
        model = get_model("openai-api/openai/gpt-6-luna", responses_api=True)
        message = ChatMessageUser(content="This is a test string. What are you?")
        response = await model.generate(input=[message])
        assert len(response.completion) >= 1


@pytest.mark.parametrize(
    ("status_code", "message", "stop_reason"),
    [
        pytest.param(
            400,
            "Requested input length 125000 exceeds maximum input length 40000",
            "model_length",
            id="deepinfra_model_length",
        ),
        pytest.param(400, "Bad Request", None, id="bad_request"),
        pytest.param(403, "Forbidden", None, id="forbidden"),
        pytest.param(500, "Internal Server Error", None, id="internal_server_error"),
    ],
)
def test_handle_bad_request(
    status_code: int, message: str, stop_reason: StopReason | None
) -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
    )
    error = APIStatusError(
        message=message,
        response=httpx2.Response(
            request=httpx2.Request(method="POST", url="https://example.com"),
            status_code=status_code,
            json={"message": message},
        ),
        body={"message": message},
    )
    response = api.handle_bad_request(error)
    if stop_reason:
        assert isinstance(response, ModelOutput)
        assert message in response.completion
        assert response.stop_reason == stop_reason
    else:
        assert isinstance(response, APIStatusError)


@pytest.mark.parametrize(
    ("body", "expected_stop_reason"),
    [
        pytest.param(
            {
                "message": "blocked",
                "code": "invalid_prompt",
                "type": "invalid_request_error",
            },
            "content_filter",
            id="invalid_prompt",
        ),
        pytest.param(
            {
                "message": "content issue",
                "code": "content_policy_violation",
                "type": "invalid_request_error",
            },
            "content_filter",
            id="content_policy_violation",
        ),
        pytest.param(
            {
                "message": "filtered",
                "code": "content_filter",
                "type": "server_error",
            },
            "content_filter",
            id="content_filter_azure",
        ),
        pytest.param(
            {
                "message": "Your request was blocked by safety",
                "code": "some_other_code",
                "type": "invalid_request_error",
            },
            "content_filter",
            id="invalid_request_blocked_message",
        ),
        pytest.param(
            {
                "message": "This request has been flagged for potentially high-risk cyber activity.",
                "code": "cyber_policy",
                "type": "invalid_request",  # This is the error type for 5.4
            },
            "content_filter",
            id="cyber_policy",
        ),
        pytest.param(
            {
                "message": "Something else entirely",
                "code": "some_other_code",
                "type": "invalid_request_error",
            },
            None,
            id="invalid_request_not_blocked",
        ),
    ],
)
def test_handle_bad_request_content_filter(
    body: dict[str, str], expected_stop_reason: StopReason | None
) -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
    )
    error = APIStatusError(
        message=body["message"],
        response=httpx2.Response(
            request=httpx2.Request(method="POST", url="https://example.com"),
            status_code=400,
            json=body,
        ),
        body=body,
    )
    response = api.handle_bad_request(error)
    if expected_stop_reason:
        assert isinstance(response, ModelOutput)
        assert response.stop_reason == expected_stop_reason
    else:
        assert isinstance(response, APIStatusError)


def test_handle_bad_request_moonshot_content_filter_type() -> None:
    """Moonshot's content-filter 400 uses type=content_filter and a numeric code.

    The body in https://github.com/UKGovernmentBEIS/inspect_ai/issues/6801 is:

        {'error': {'code': 400, 'message': 'The request was rejected because it
        was considered high risk', 'param': 'prompt', 'type': 'content_filter'}}

    The OpenAI SDK unwraps the nested `error` object before constructing
    BadRequestError, so `.type` is `content_filter` and `.code` is `"400"`.
    That shape missed both the `code == "content_filter"` branch and the
    `invalid_request_error` + "blocked" heuristic, and was re-raised.
    """
    message = "The request was rejected because it was considered high risk"
    raw_body: dict[str, dict[str, object]] = {
        "error": {
            "code": 400,
            "message": message,
            "param": "prompt",
            "type": "content_filter",
        }
    }
    api = OpenAICompatibleAPI(
        model_name="openai-api/kimi-k2.6",
        api_key="test",
        base_url="https://api.moonshot.ai/v1",
    )
    request = httpx2.Request(
        method="POST", url="https://api.moonshot.ai/v1/chat/completions"
    )
    response = httpx2.Response(status_code=400, json=raw_body, request=request)
    inner = raw_body["error"]
    error = BadRequestError(
        f"Error code: 400 - {message}",
        response=response,
        body=inner,
    )
    assert error.code == "400"
    assert error.type == "content_filter"

    mapped = api.handle_bad_request(error)
    assert isinstance(mapped, ModelOutput)
    assert mapped.stop_reason == "content_filter"
    assert message in mapped.completion


async def test_initialize_recreates_closed_http_client() -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
    )
    await api.http_client.aclose()
    assert api.http_client.is_closed
    api.initialize()
    assert not api.http_client.is_closed


def test_client_timeout_sets_http_timeout() -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        client_timeout=1800.0,
    )
    timeout = api.http_client.timeout
    assert timeout.read == 1800.0
    assert timeout.write == 1800.0
    assert timeout.pool == 1800.0
    # The connect deadline is floored at the shared default rather than pinned
    # to it, so a budget already above the floor carries through unchanged.
    assert timeout.connect == 1800.0


def test_default_timeout_raises_read_deadline() -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
    )
    timeout = api.http_client.timeout
    assert timeout.read == DEFAULT_OPENAI_REQUEST_TIMEOUT
    assert timeout.write == 600.0
    assert timeout.pool == 600.0


@pytest.mark.anyio
async def test_client_timeout_preserved_after_reinitialize() -> None:
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        client_timeout=1800.0,
    )
    await api.http_client.aclose()
    assert api.http_client.is_closed
    api.initialize()
    assert not api.http_client.is_closed
    assert api.http_client.timeout.read == 1800.0
    assert api.http_client.timeout.connect == 1800.0


def test_user_supplied_http_client_not_overridden() -> None:
    custom_client = httpx2.AsyncClient(timeout=httpx2.Timeout(42.0))
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        client_timeout=1800.0,
        http_client=custom_client,
    )
    # user-supplied client should be used as-is
    assert api.http_client is custom_client
    assert api.http_client.timeout.read == 42.0


def _together_api(stream: bool | Literal["auto"] | None = None) -> TogetherAIAPI:
    return TogetherAIAPI(
        model_name="together/meta-llama/Llama-3.1-8B-Instruct-Turbo",
        api_key="test",
        base_url="https://example.com",
        stream=stream,
    )


def test_together_stream_defaults_to_auto() -> None:
    # unset stream is "auto": stream only when the caller passes on_stream
    api = _together_api()
    assert api.stream is None
    assert api.resolve_stream(GenerateConfig()) is False


@pytest.mark.parametrize("stream", [True, False])
def test_together_stream_model_arg_forwarded(stream: bool) -> None:
    assert _together_api(stream=stream).stream is stream


def test_stream_model_arg_normalized() -> None:
    # -M args are YAML-parsed, so -M stream=auto arrives as the string
    # "auto" — it must map to the auto sentinel (keeping the
    # auto_streamable guards in force), not a truthy explicit setting
    assert _together_api(stream="auto").stream is None
    # string bool spellings are accepted for non-YAML callers
    assert _together_api(stream="true").stream is True  # type: ignore[arg-type]
    assert _together_api(stream="False").stream is False  # type: ignore[arg-type]
    # a typo'd value raises rather than silently forcing streaming on or off
    with pytest.raises(ValueError, match="stream"):
        _together_api(stream="always")  # type: ignore[arg-type]


@skip_if_no_together
async def test_together_stream_end_to_end() -> None:
    # Use a generous max_tokens: reasoning models (e.g. Qwen3.5) spend their
    # budget on the reasoning channel and emit no answer content if it is too
    # low, producing an empty completion (regardless of streaming).
    events: list[Any] = []

    async def collect(event: Any) -> None:
        events.append(event)

    model = get_model(
        "together/Qwen/Qwen3.5-9B",
        stream=True,
        config=GenerateConfig(max_tokens=1024, temperature=0.0),
    )
    response = await model.generate(
        input=[ChatMessageUser(content="This is a test string. What are you?")],
        on_stream=collect,
    )
    assert len(response.completion) >= 1
    streamed = "".join(e.text for e in events if isinstance(e, StreamTextEvent))
    assert streamed == response.completion


class _FakeChunkStream:
    """A raw chunk stream as returned by `create(stream=True)`."""

    def __init__(self, chunks: list[ChatCompletionChunk]) -> None:
        self._chunks = chunks

    async def __aenter__(self) -> "_FakeChunkStream":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def __aiter__(self) -> Any:
        async def gen() -> Any:
            for chunk in self._chunks:
                yield chunk

        return gen()


async def test_openai_compatible_streaming_returns_partial_on_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A length-truncated stream returns the partial completion, like non-streaming.

    The SDK's final parse raises LengthFinishReasonError (carrying the
    accumulated snapshot); the streaming path recovers it.
    """
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=True,
    )

    chunks = [
        _chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(role="assistant", content="truncated"),
                        finish_reason=None,
                    )
                ]
            )
        ),
        _chunk(dict(choices=[dict(index=0, delta=dict(), finish_reason="length")])),
    ]

    async def fake_create(**kwargs: Any) -> _FakeChunkStream:
        return _FakeChunkStream(chunks)

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    try:
        result = await api._generate_completion({}, GenerateConfig())
        assert result.choices[0].message.content == "truncated"
        assert chat_choices_from_openai(result, [])[0].stop_reason == "max_tokens"
    finally:
        await api.aclose()


async def test_openai_compatible_streaming_returns_snapshot_on_content_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A content-filtered stream returns the snapshot, like non-streaming.

    The SDK's final parse raises ContentFilterFinishReasonError (with no
    payload) after recording finish_reason and any partial content on the
    snapshot; the streaming path recovers via the snapshot.
    """
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=True,
    )

    chunks = [
        _chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(role="assistant", content="partial"),
                        finish_reason=None,
                    )
                ]
            )
        ),
        _chunk(
            dict(choices=[dict(index=0, delta=dict(), finish_reason="content_filter")])
        ),
    ]

    async def fake_create(**kwargs: Any) -> _FakeChunkStream:
        return _FakeChunkStream(chunks)

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    try:
        result = await api._generate_completion({}, GenerateConfig())
        assert result.choices[0].message.content == "partial"
        assert chat_choices_from_openai(result, [])[0].stop_reason == "content_filter"
    finally:
        await api.aclose()


def _mid_stream_error(body: dict[str, Any]) -> APIError:
    """The exception the SDK's stream iterator raises for an error event: a plain APIError."""
    return APIError(
        message=str(body.get("message")),
        request=httpx2.Request(method="POST", url="https://example.com"),
        body=body,
    )


class _ErroringChunkStream(_FakeChunkStream):
    """A chunk stream that raises mid-iteration, like the SDK on error events."""

    def __init__(self, chunks: list[ChatCompletionChunk], error: APIError) -> None:
        super().__init__(chunks)
        self._error = error

    def __aiter__(self) -> Any:
        async def gen() -> Any:
            for chunk in self._chunks:
                yield chunk
            raise self._error

        return gen()


async def test_openai_compatible_streaming_converts_mid_stream_safeguard_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A safeguard block raised mid-stream becomes content_filter output (like the 400 path)."""
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=True,
    )

    stream = _ErroringChunkStream(
        [
            _chunk(
                dict(
                    choices=[
                        dict(
                            index=0,
                            delta=dict(role="assistant", content="par"),
                            finish_reason=None,
                        )
                    ]
                )
            )
        ],
        _mid_stream_error(
            dict(
                message="Your prompt was blocked by our content policy.",
                type="invalid_request_error",
                code="content_policy_violation",
            )
        ),
    )

    async def fake_create(**kwargs: Any) -> _ErroringChunkStream:
        return stream

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    try:
        result = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )
        assert isinstance(result, tuple)
        output, model_call = result
        assert isinstance(output, ModelOutput)
        assert output.choices[0].stop_reason == "content_filter"
        assert "blocked" in output.completion
        assert model_call.error is True
    finally:
        await api.aclose()


async def test_openai_compatible_streaming_raises_unrecognized_mid_stream_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mid-stream error that isn't a recognized block still raises."""
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=True,
    )

    error = _mid_stream_error(
        dict(message="The server had an error.", type="server_error")
    )

    async def fake_create(**kwargs: Any) -> _ErroringChunkStream:
        return _ErroringChunkStream([], error)

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    try:
        with pytest.raises(APIError) as excinfo:
            await api.generate(
                input=[ChatMessageUser(content="hi")],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
            )
        assert excinfo.value is error
    finally:
        await api.aclose()


_USAGE = dict(prompt_tokens=10, completion_tokens=3, total_tokens=13)
_ROLE_ONLY = dict(
    choices=[
        dict(
            index=0,
            delta=dict(role="assistant", content="", refusal=None),
            finish_reason=None,
        )
    ]
)
_CONTENT = dict(choices=[dict(index=0, delta=dict(content="par"), finish_reason=None)])
_TOKEN_LOGPROB = dict(token="par", logprob=-0.1, bytes=None, top_logprobs=[])


def _role_only_with_logprobs(content: list[dict[str, Any]]) -> dict[str, Any]:
    choice = dict(_ROLE_ONLY["choices"][0], logprobs=dict(content=content))
    return dict(choices=[choice])


_USAGE_ONLY = dict(choices=[], usage=_USAGE)
_BLOCK = dict(
    message="Your prompt was blocked by our content policy.",
    type="invalid_request_error",
    code="content_policy_violation",
)


def _status_error(status_code: int) -> APIStatusError:
    response = httpx2.Response(
        status_code=status_code,
        request=httpx2.Request(method="POST", url="https://example.com"),
    )
    if status_code == 400:
        return BadRequestError(message="blocked", response=response, body=_BLOCK)
    return APIStatusError(message="blocked", response=response, body=_BLOCK)


@pytest.mark.parametrize(
    "chunks,status_code,rejection,output_tokens",
    [
        pytest.param(None, 400, True, None, id="status-400"),
        pytest.param(None, 413, True, None, id="status-413"),
        pytest.param([], None, True, None, id="stream-error-first"),
        pytest.param([_ROLE_ONLY], None, True, None, id="after-role-only"),
        pytest.param([_ROLE_ONLY, _CONTENT], None, False, None, id="after-output"),
        pytest.param(
            [_role_only_with_logprobs([])], None, True, None, id="after-empty-logprobs"
        ),
        pytest.param(
            [_role_only_with_logprobs([_TOKEN_LOGPROB])],
            None,
            False,
            None,
            id="after-logprobs",
        ),
        pytest.param([_USAGE_ONLY], None, False, 3, id="after-usage"),
        pytest.param(
            [_CONTENT, _USAGE_ONLY, _ROLE_ONLY], None, False, 3, id="usage-kept"
        ),
    ],
)
async def test_openai_compatible_converted_error_rejection_and_usage(
    monkeypatch: pytest.MonkeyPatch,
    chunks: list[dict[str, Any]] | None,
    status_code: int | None,
    rejection: bool,
    output_tokens: int | None,
) -> None:
    """A converted error is a rejection only before any output or usage, and carries the stream's usage."""
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=chunks is not None,
    )

    async def fake_create(**kwargs: Any) -> _ErroringChunkStream:
        if status_code is not None:
            raise _status_error(status_code)
        assert chunks is not None
        return _ErroringChunkStream(
            [_chunk(c) for c in chunks], _mid_stream_error(_BLOCK)
        )

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    try:
        result = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )
        assert isinstance(result, tuple)
        output = result[0]
        assert isinstance(output, ModelOutput)
        assert output.stop_reason == "content_filter"
        assert output._rejection is rejection
        if output_tokens is None:
            assert output.usage is None
        else:
            assert output.usage is not None
            assert output.usage.output_tokens == output_tokens
    finally:
        await api.aclose()


def test_openai_handle_stream_error_ignores_status_errors() -> None:
    """Status errors are never converted mid-stream; they keep retry semantics."""
    status_error = APIStatusError(
        message="blocked",
        response=httpx2.Response(
            status_code=429,
            request=httpx2.Request(method="POST", url="https://example.com"),
        ),
        body=dict(message="blocked", code="content_policy_violation"),
    )
    assert openai_handle_stream_error("gpt-5", status_error) is None

    converted = openai_handle_stream_error(
        "gpt-5",
        _mid_stream_error(dict(message="blocked", code="content_policy_violation")),
    )
    assert isinstance(converted, ModelOutput)
    assert converted.choices[0].stop_reason == "content_filter"


def test_openai_handle_stream_error_converts_response_errors() -> None:
    """Responses-API error events (OpenAIResponseError) convert by block code.

    Unrecognized codes return None so `server_error`/`rate_limit_exceeded`
    keep their retry classification.
    """
    converted = openai_handle_stream_error(
        "gpt-5",
        OpenAIResponseError(code="content_policy_violation", message="blocked"),
    )
    assert isinstance(converted, ModelOutput)
    assert converted.choices[0].stop_reason == "content_filter"

    unrecognized = openai_handle_stream_error(
        "gpt-5", OpenAIResponseError(code="server_error", message="oops")
    )
    assert unrecognized is None


def test_sdk_stream_state_contract() -> None:
    """The SDK contracts the stream accumulation and recovery depend on.

    `openai_chat_completion_stream_final` accumulates with a bare
    `ChatCompletionStreamState` (no input_tools/response_format — the
    resource-level `.stream()` helper instead rejects any function tool
    without `strict: true` before sending the request). It relies on:
    `handle_chunk` never raising for finish reasons without parseable
    input, `get_final_completion` raising on length/content_filter, the
    LengthFinishReasonError carrying the accumulated snapshot, and the
    state's snapshot recording finish_reason and partial content for the
    payload-less ContentFilterFinishReasonError.
    """
    from openai.lib.streaming.chat import ChatCompletionStreamState

    def accumulate(finish_reason: str) -> Any:
        state: Any = ChatCompletionStreamState()
        content = dict(role="assistant", content="par")
        # non-strict tool deltas accumulate without validation errors
        tool_delta = dict(
            tool_calls=[
                dict(
                    index=0,
                    type="function",
                    id="call_1",
                    function=dict(name="bash", arguments="{}"),
                )
            ]
        )
        for delta, finish in [(content, None), (tool_delta, finish_reason)]:
            list(
                state.handle_chunk(
                    _chunk(
                        dict(choices=[dict(index=0, delta=delta, finish_reason=finish)])
                    )
                )
            )
        return state

    state = accumulate("content_filter")
    with pytest.raises(ContentFilterFinishReasonError):
        state.get_final_completion()
    snapshot = state.current_completion_snapshot
    assert snapshot.choices[0].finish_reason == "content_filter"
    assert snapshot.choices[0].message.content == "par"

    state = accumulate("length")
    with pytest.raises(LengthFinishReasonError) as excinfo:
        state.get_final_completion()
    assert excinfo.value.completion.choices[0].message.content == "par"


# -- Stream observer reporting (on_stream) -------------------------------------


class _StreamCollector:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def __call__(self, event: Any) -> None:
        self.events.append(event)


def _compatible_api(stream: bool | None = None) -> OpenAICompatibleAPI:
    return OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=stream,
    )


def test_resolve_stream_honors_on_stream() -> None:
    """Unset stream is "auto": stream iff the caller passed on_stream."""
    config = GenerateConfig()
    collector = _StreamCollector()

    api = _compatible_api()
    assert api.stream is None
    assert api.resolve_stream(config) is False
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert api.resolve_stream(config) is True

    # explicit opt-out wins over an on_stream callback
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert _compatible_api(stream=False).resolve_stream(config) is False

    # explicit opt-in streams without a callback
    assert _compatible_api(stream=True).resolve_stream(config) is True


def _chunk(payload: dict[str, Any]) -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        dict(
            id="chatcmpl-1",
            object="chat.completion.chunk",
            created=0,
            model="gpt-5",
        )
        | payload
    )


async def test_chat_completion_stream_reports_deltas() -> None:
    """The shared stream consumer reports chunk deltas to on_stream.

    Also verifies the final completion is accumulated from the raw chunks
    (content, non-strict tool call, finish_reason, and usage).
    """
    reasoning_delta = dict(role="assistant", reasoning_content="hmm")
    text_delta = dict(content="hel")
    tool_delta = dict(
        tool_calls=[
            dict(
                index=0,
                type="function",
                id="call_1",
                function=dict(name="bash", arguments="{"),
            )
        ]
    )
    # continuation fragment: id/name arrive only on a call's first fragment
    tool_continuation_delta = dict(
        tool_calls=[dict(index=0, function=dict(arguments='"cmd": "ls"}'))]
    )
    usage = dict(prompt_tokens=3, completion_tokens=7, total_tokens=10)
    chunks = [
        _chunk(
            dict(choices=[dict(index=0, delta=reasoning_delta, finish_reason=None)])
        ),
        _chunk(dict(choices=[dict(index=0, delta=text_delta, finish_reason=None)])),
        _chunk(dict(choices=[dict(index=0, delta=tool_delta, finish_reason=None)])),
        _chunk(
            dict(
                choices=[
                    dict(index=0, delta=tool_continuation_delta, finish_reason="stop")
                ]
            )
        ),
        # final usage chunk (stream_options.include_usage)
        _chunk(dict(choices=[], usage=usage)),
    ]

    fake_stream: Any = _FakeChunkStream(chunks)
    collector = _StreamCollector()
    observer = ModelStreamObserver("test", collector)
    with model_stream_observer(observer):
        result = await openai_chat_completion_stream_final(fake_stream)

    # the final completion was accumulated from the chunks
    choice = result.choices[0]
    assert choice.message.content == "hel"
    assert choice.finish_reason == "stop"
    tool_calls = choice.message.tool_calls
    assert tool_calls is not None and tool_calls[0].id == "call_1"
    assert tool_calls[0].type == "function"
    assert tool_calls[0].function.arguments == '{"cmd": "ls"}'
    assert result.usage is not None and result.usage.completion_tokens == 7

    assert [type(e) for e in collector.events] == [
        StreamReasoningEvent,
        StreamTextEvent,
        StreamToolCallEvent,
        StreamToolCallEvent,
    ]
    assert collector.events[0].reasoning == "hmm"
    assert collector.events[1].text == "hel"
    tool_event = collector.events[2]
    assert tool_event.id == "call_1"
    assert tool_event.function == "bash"
    assert tool_event.arguments == "{"
    # the continuation fragment is attributed to its call (id/name are
    # remembered from the first fragment)
    continuation_event = collector.events[3]
    assert continuation_event.id == "call_1"
    assert continuation_event.function == "bash"
    assert continuation_event.arguments == '"cmd": "ls"}'
    # the usage chunk reported cumulative output tokens
    assert observer._tokens_current == 7


async def test_chat_completion_stream_gated_without_on_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an on_stream consumer only usage/heartbeat progress runs.

    Explicit stream=true callers (and providers that stream by default)
    stream without asking for stream events, so delta construction
    (on_stream support code) must not run for them.
    """
    import inspect_ai.model._openai as openai_module

    async def fail(delta: object) -> None:
        raise AssertionError("delta reported without an on_stream consumer")

    monkeypatch.setattr(openai_module, "report_model_stream_delta", fail)

    usage = dict(prompt_tokens=3, completion_tokens=7, total_tokens=10)
    chunks = [
        _chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(role="assistant", content="hel"),
                        finish_reason=None,
                    )
                ]
            )
        ),
        _chunk(
            dict(
                choices=[dict(index=0, delta=dict(content="lo"), finish_reason="stop")]
            )
        ),
        _chunk(dict(choices=[], usage=usage)),
    ]

    fake_stream: Any = _FakeChunkStream(chunks)
    observer = ModelStreamObserver("test", None)
    with model_stream_observer(observer):
        result = await openai_chat_completion_stream_final(fake_stream)

    # response assembly and the usage progress channel are unaffected
    assert result.choices[0].message.content == "hello"
    assert observer._tokens_current == 7


async def test_chat_completion_stream_empty_raises() -> None:
    """A zero-chunk stream raises a descriptive, retryable error, not a bare assert."""
    from inspect_ai.model._stream import NoStreamDataError

    fake_stream: Any = _FakeChunkStream([])
    with pytest.raises(NoStreamDataError, match="without delivering any chunks"):
        await openai_chat_completion_stream_final(fake_stream)


async def test_chat_completion_stream_keeps_usage_after_usage_less_chunk() -> None:
    """A usage-less chunk after the usage chunk does not drop the stream's usage.

    The SDK accumulator takes each chunk's usage, `None` included.
    """
    fake_stream: Any = _FakeChunkStream(
        [
            _chunk(
                dict(
                    choices=[
                        dict(index=0, delta=dict(content="hi"), finish_reason="stop")
                    ]
                )
            ),
            _chunk(
                dict(
                    choices=[],
                    usage=dict(prompt_tokens=5, completion_tokens=2, total_tokens=7),
                )
            ),
            _chunk(dict(choices=[])),
        ]
    )
    completion = await openai_chat_completion_stream_final(fake_stream)
    assert completion.usage is not None
    assert completion.usage.total_tokens == 7


async def test_converted_error_refuses_unnormalized_cache_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Usage reporting cache writes only as cache_creation_input_tokens is refused rather than carried to a converted error as uncached input."""
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=True,
    )
    usage = dict(
        prompt_tokens=2100,
        completion_tokens=3,
        total_tokens=2103,
        cache_creation_input_tokens=2000,
    )

    async def fake_create(**kwargs: Any) -> _ErroringChunkStream:
        return _ErroringChunkStream(
            [_chunk(_CONTENT), _chunk(dict(choices=[], usage=usage))],
            _mid_stream_error(_BLOCK),
        )

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    try:
        with pytest.raises(ValueError, match="cache_creation_input_tokens"):
            await api.generate(
                input=[ChatMessageUser(content="hi")],
                tools=[],
                tool_choice="auto",
                config=GenerateConfig(),
            )
    finally:
        await api.aclose()


@pytest.mark.parametrize(
    "trailing_chunks",
    [
        [],
        [_chunk(dict(choices=[]))],
    ],
    ids=["ends-on-zero", "ends-on-usage-less-after-zero"],
)
async def test_chat_completion_stream_refuses_usage_back_to_zero(
    trailing_chunks: list[ChatCompletionChunk],
) -> None:
    """A stream that reports usage and ends without recovering from zero usage is refused."""
    fake_stream: Any = _FakeChunkStream(
        [
            _chunk(dict(choices=[], usage=_USAGE)),
            _chunk(
                dict(
                    choices=[],
                    usage=dict(prompt_tokens=0, completion_tokens=0, total_tokens=0),
                )
            ),
            *trailing_chunks,
        ]
    )
    with pytest.raises(ValueError, match="reported usage and then reported zero"):
        await openai_chat_completion_stream_final(fake_stream)


async def test_chat_completion_stream_allows_transient_zero_usage() -> None:
    """A mid-stream zero-usage chunk followed by non-zero totals (e.g. Cloudflare) succeeds."""
    fake_stream: Any = _FakeChunkStream(
        [
            _chunk(
                dict(
                    choices=[dict(index=0, delta=dict(role="assistant"))],
                    usage=dict(prompt_tokens=41, completion_tokens=0, total_tokens=41),
                )
            ),
            _chunk(
                dict(
                    choices=[dict(index=0, delta=dict(content="yes"))],
                    usage=dict(prompt_tokens=0, completion_tokens=1, total_tokens=1),
                )
            ),
            _chunk(
                dict(
                    choices=[dict(index=0, delta=dict(), finish_reason="stop")],
                    usage=dict(prompt_tokens=0, completion_tokens=1, total_tokens=1),
                )
            ),
            _chunk(
                dict(
                    choices=[],
                    usage=dict(prompt_tokens=0, completion_tokens=0, total_tokens=0),
                )
            ),
            _chunk(
                dict(
                    choices=[],
                    usage=dict(prompt_tokens=41, completion_tokens=2, total_tokens=43),
                )
            ),
        ]
    )
    completion = await openai_chat_completion_stream_final(fake_stream)
    assert completion.choices[0].message.content == "yes"
    assert completion.usage is not None
    assert completion.usage.prompt_tokens == 41
    assert completion.usage.completion_tokens == 2
    assert completion.usage.total_tokens == 43


async def test_converted_error_keeps_usage_after_transient_zero_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mid-stream converted error after a zero-usage chunk keeps the prior non-zero usage."""
    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=True,
    )

    async def fake_create(**kwargs: Any) -> _ErroringChunkStream:
        return _ErroringChunkStream(
            [
                _chunk(_CONTENT),
                _chunk(dict(choices=[], usage=_USAGE)),
                _chunk(
                    dict(
                        choices=[],
                        usage=dict(
                            prompt_tokens=0, completion_tokens=0, total_tokens=0
                        ),
                    )
                ),
            ],
            _mid_stream_error(_BLOCK),
        )

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    try:
        output, _call = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )
        assert isinstance(output, ModelOutput)
        assert output.stop_reason == "content_filter"
        assert output.usage is not None
        assert output.usage.input_tokens == _USAGE["prompt_tokens"]
        assert output.usage.output_tokens == _USAGE["completion_tokens"]
        assert output.usage.total_tokens == _USAGE["total_tokens"]
        assert output._rejection is False
    finally:
        await api.aclose()


class _ScriptedChunkStream(_FakeChunkStream):
    """Yields its chunks, sets `sent`, then waits for `proceed` before raising `error`."""

    def __init__(
        self,
        chunks: list[ChatCompletionChunk],
        sent: anyio.Event,
        proceed: anyio.Event,
        error: APIError,
    ) -> None:
        super().__init__(chunks)
        self._sent = sent
        self._proceed = proceed
        self._error = error
        self.closed = False

    async def __aexit__(self, *exc: object) -> None:
        self.closed = True

    def __aiter__(self) -> Any:
        async def gen() -> Any:
            for chunk in self._chunks:
                yield chunk
            self._sent.set()
            await self._proceed.wait()
            raise self._error

        return gen()


async def test_stream_receipts_isolated_across_concurrent_and_cancelled_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each request settles from its own stream, also when a concurrent one is cancelled mid-stream or a request raises."""
    from inspect_ai.model._openai import (
        _chat_completion_stream_receipt,
        chat_completion_stream_receipt,
    )

    api = OpenAICompatibleAPI(
        model_name="openai-api/openai/gpt-5",
        api_key="test",
        base_url="https://example.com",
        stream=True,
    )
    a_sent, b_sent, c_sent, never = (anyio.Event() for _ in range(4))
    block = _mid_stream_error(_BLOCK)

    def usage_chunk(model: str, completion_tokens: int) -> ChatCompletionChunk:
        usage = dict(
            prompt_tokens=10,
            completion_tokens=completion_tokens,
            total_tokens=10 + completion_tokens,
        )
        return _chunk(dict(model=model, choices=[], usage=usage))

    streams = {
        # no output and no usage, and raises only once b has output and usage
        "a": _ScriptedChunkStream([_chunk(_ROLE_ONLY)], a_sent, b_sent, block),
        # output and usage from another model, then cancelled mid-stream
        "b": _ScriptedChunkStream(
            [_chunk(dict(_CONTENT, model="served-b")), usage_chunk("served-b", 5)],
            b_sent,
            never,
            block,
        ),
        "c": _ScriptedChunkStream([usage_chunk("served-c", 3)], c_sent, c_sent, block),
        # an error that is not converted
        "d": _ScriptedChunkStream(
            [usage_chunk("served-d", 7)],
            anyio.Event(),
            c_sent,
            _mid_stream_error(dict(message="oops", type="server_error")),
        ),
    }

    async def fake_create(**kwargs: Any) -> _ScriptedChunkStream:
        return streams[kwargs["messages"][0]["content"]]

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    async def generate(text: str) -> ModelOutput:
        result = await api.generate(
            input=[ChatMessageUser(content=text)],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )
        assert isinstance(result, tuple)
        assert isinstance(result[0], ModelOutput)
        return result[0]

    outputs: dict[str, ModelOutput] = {}
    a_done = anyio.Event()
    b_scope = anyio.CancelScope()

    async def run_a() -> None:
        outputs["a"] = await generate("a")
        a_done.set()

    async def run_b() -> None:
        with b_scope:
            outputs["b"] = await generate("b")

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run_a)
            tg.start_soon(run_b)
            await a_done.wait()
            b_scope.cancel()

        # a saw b's output and usage arrive before its own error
        assert outputs["a"].stop_reason == "content_filter"
        assert outputs["a"]._rejection is True
        assert outputs["a"].usage is None
        assert outputs["a"].model == "openai/gpt-5"
        # b was cancelled mid-stream, and its stream closed
        assert "b" not in outputs
        assert streams["b"].closed
        # a later request settles from its own stream only
        outputs["c"] = await generate("c")
        assert outputs["c"]._rejection is False
        assert outputs["c"].usage is not None
        assert outputs["c"].usage.output_tokens == 3
        assert outputs["c"].model == "served-c"
        # an error that is not converted restores the enclosing receipt
        with chat_completion_stream_receipt() as enclosing:
            with pytest.raises(APIError):
                await generate("d")
            assert _chat_completion_stream_receipt.get() is enclosing
        assert enclosing.usage is None
        assert not enclosing.output
        assert _chat_completion_stream_receipt.get() is None
    finally:
        await api.aclose()


async def test_streaming_requests_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Streaming requests ask for usage on the final chunk (include_usage).

    Goes through generate() to also verify the logged ModelCall request
    matches the wire request (stream_options is added before the snapshot).
    """
    api = _compatible_api()  # stream unset ("auto")

    chunks = [
        _chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(role="assistant", content="ok"),
                        finish_reason="stop",
                    )
                ]
            )
        ),
    ]

    captured: dict[str, Any] = {}

    async def fake_create(**kwargs: Any) -> _FakeChunkStream:
        captured.update(kwargs)
        return _FakeChunkStream(chunks)

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)

    async def collect(event: Any) -> None:
        pass

    try:
        with model_stream_observer(ModelStreamObserver("test", collect)):
            result = await api.generate(
                input=[ChatMessageUser(content="hi")],
                tools=[],
                tool_choice="none",
                config=GenerateConfig(),
            )
        assert isinstance(result, tuple)
        output, model_call = result
        assert isinstance(output, ModelOutput)
        assert output.completion == "ok"
        assert captured["stream"] is True
        assert captured["stream_options"] == {"include_usage": True}
        # the logged request matches what was sent on the wire
        assert model_call.request["stream"] is True
        assert model_call.request["stream_options"] == {"include_usage": True}
    finally:
        await api.aclose()


def test_resolve_stream_declines_prompt_logprobs() -> None:
    """Auto mode declines to stream when prompt_logprobs is requested.

    The streaming path drops prompt_logprobs, and a display-only on_stream
    request must not degrade results (an explicit opt-in still streams,
    with a warning).
    """
    config = GenerateConfig(prompt_logprobs=1)
    collector = _StreamCollector()
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert _compatible_api().resolve_stream(config) is False
        assert _compatible_api(stream=True).resolve_stream(config) is True


def test_together_resolve_stream_excludes_batching() -> None:
    """Batching and streaming are mutually exclusive.

    A batched request never streams (and so never carries stream_options
    in its logged ModelCall).
    """
    config = GenerateConfig(batch=True)
    collector = _StreamCollector()
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert _together_api().resolve_stream(config) is False
        assert _together_api(stream=True).resolve_stream(config) is False


async def test_together_batch_sends_each_header_set_separately() -> None:
    """Together batches are created with only their own headers, without the request id."""
    import functools
    import json
    import time
    from pathlib import Path
    from unittest.mock import AsyncMock, MagicMock, patch

    import anyio
    from openai import AsyncOpenAI

    from inspect_ai._util._async import tg_collect
    from inspect_ai._util.background import set_background_task_group
    from inspect_ai.model._generate_config import BatchConfig
    from inspect_ai.model._providers._together_batch import TogetherBatcher
    from inspect_ai.model._providers.util.batch import BatchCheckResult
    from inspect_ai.model._providers.util.hooks import HttpxHooks
    from inspect_ai.model._retry import model_retry_config

    class CompletingTogetherBatcher(TogetherBatcher):
        """Completes each batch at once, answering each request with its id."""

        async def _check_batch(self, batch):
            return BatchCheckResult(
                completed_count=len(batch.requests),
                failed_count=0,
                created_at=int(time.time()),
                completion_info={"result_uris": []},
            )

        async def _handle_batch_result(self, batch, completion_info):
            return {custom_id: custom_id for custom_id in batch.requests}

    uploads: list[list[str]] = []

    def upload(file, purpose):
        lines = Path(file).read_text().splitlines()
        uploads.append(sorted(json.loads(line)["custom_id"] for line in lines))
        return MagicMock(id=f"file-{len(uploads)}")

    # AsyncTogether is created per batch with that batch's headers as defaults
    created: list[tuple[dict[str, str], str]] = []

    def async_together(api_key, base_url, default_headers):
        client = MagicMock()

        async def create(endpoint, input_file_id):
            created.append((default_headers, input_file_id))
            return MagicMock(job=MagicMock(id=f"job-{len(created)}"))

        client.batches.create = AsyncMock(side_effect=create)
        return client

    batcher = CompletingTogetherBatcher(
        AsyncOpenAI(api_key="test", base_url="https://api.together.xyz/v1"),
        BatchConfig(size=10, send_delay=0.02, tick=0.001),
        model_retry_config(
            "test", 3, None, lambda e: True, lambda ex: None, lambda m, s: None
        ),
    )
    batcher._together_sync_client = MagicMock()
    batcher._together_sync_client.files.upload = MagicMock(side_effect=upload)

    def request(name: str, org: str) -> dict[str, Any]:
        return {
            "model": "meta-llama/Llama-3.1-8B-Instruct-Turbo",
            "messages": [{"role": "user", "content": name}],
            "extra_headers": {
                HttpxHooks.REQUEST_ID_HEADER: f"rid-{name}",
                "x-org": org,
            },
        }

    with patch("together.AsyncTogether", side_effect=async_together):
        async with anyio.create_task_group() as tg:
            set_background_task_group(tg)
            try:
                results = await tg_collect(
                    [
                        functools.partial(
                            batcher.generate_for_request, request("a1", "a")
                        ),
                        functools.partial(
                            batcher.generate_for_request, request("b1", "b")
                        ),
                        functools.partial(
                            batcher.generate_for_request, request("a2", "a")
                        ),
                    ]
                )
            finally:
                set_background_task_group(None)

    assert [str(result) for result in results] == ["rid-a1", "rid-b1", "rid-a2"]
    file_ids = {f"file-{i + 1}": custom_ids for i, custom_ids in enumerate(uploads)}
    batches = sorted((file_ids[file_id], headers) for headers, file_id in created)
    assert batches == [
        (["rid-a1", "rid-a2"], {"x-org": "a"}),
        (["rid-b1"], {"x-org": "b"}),
    ]


@skip_if_no_together
@pytest.mark.slow
async def test_together_batch_live_round_trip() -> None:
    """Live Together batch round trip through the real SDK (issue #6300).

    Uploads a batch file with the sync Together client, creates the batch
    with the async Together client, and polls to a completed result. On
    main with together 3.x this fails at file upload: the SDK builds
    /v1-prefixed paths, so the uncorrected base URL requests
    .../v1/v1/files and the upload returns a non-JSON 409.
    """
    import functools
    import os

    import anyio
    from openai import AsyncOpenAI

    from inspect_ai._util._async import tg_collect
    from inspect_ai._util.background import set_background_task_group
    from inspect_ai.model._generate_config import BatchConfig
    from inspect_ai.model._providers._together_batch import TogetherBatcher
    from inspect_ai.model._retry import model_retry_config

    batcher = TogetherBatcher(
        AsyncOpenAI(
            api_key=os.environ["TOGETHER_API_KEY"],
            base_url="https://api.together.xyz/v1",
        ),
        BatchConfig(size=1, send_delay=0.02, tick=5),
        model_retry_config(
            "test", 3, None, lambda e: True, lambda ex: None, lambda m, s: None
        ),
    )
    request: dict[str, Any] = {
        "model": "meta-llama/Llama-3.1-8B-Instruct-Turbo",
        "messages": [{"role": "user", "content": "Reply with the single word apple."}],
        "max_tokens": 8,
        "temperature": 0.0,
    }

    async with anyio.create_task_group() as tg:
        set_background_task_group(tg)
        try:
            results = await tg_collect(
                [functools.partial(batcher.generate_for_request, request)]
            )
        finally:
            set_background_task_group(None)

    completion = results[0]
    assert completion.choices, "batch completed without any choices"
    content = completion.choices[0].message.content
    assert content, "batch completed with empty content"
    assert "apple" in content.lower()


@skip_if_no_together
def test_together_batcher_base_url_matches_together_sdk_v3() -> None:
    """TogetherBatcher passes the Together SDK a base URL that builds correct resource URLs.

    Together SDK 3.x prefixes resource paths with /v1, so a base URL ending
    in /v1 produces .../v1/v1/files and every batch fails at creation.
    The batcher strips one trailing /v1 before constructing SDK clients.
    (issue #6300)
    """
    from unittest.mock import MagicMock, patch

    import together
    from openai import AsyncOpenAI

    from inspect_ai.model._generate_config import BatchConfig
    from inspect_ai.model._providers._together_batch import TogetherBatcher
    from inspect_ai.model._retry import model_retry_config

    captured: dict[str, str] = {}

    def fake_together(api_key: str, base_url: str) -> MagicMock:
        captured["sync"] = base_url
        return MagicMock()

    with patch("together.Together", side_effect=fake_together):
        TogetherBatcher(
            AsyncOpenAI(api_key="test", base_url="https://api.together.xyz/v1"),
            BatchConfig(size=10, send_delay=0.02, tick=0.001),
            model_retry_config(
                "test", 3, None, lambda e: True, lambda ex: None, lambda m, s: None
            ),
        )

    client = together.Together(api_key="test", base_url=captured["sync"])
    assert client._prepare_url("/v1/files") == "https://api.together.xyz/v1/files"
    assert client._prepare_url("/v1/batches") == "https://api.together.xyz/v1/batches"


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://api.together.xyz/v1", "https://api.together.xyz"),
        ("https://api.together.xyz/v1/", "https://api.together.xyz"),
        ("https://api.together.xyz", "https://api.together.xyz"),
        ("https://proxy.example.com/v1", "https://proxy.example.com"),
        ("https://proxy.example.com/together/v1", "https://proxy.example.com/together"),
    ],
)
def test_together_sdk_base_url(base_url: str, expected: str) -> None:
    """The Together SDK base URL strips one trailing /v1 (together >= 3.0.0)."""
    from inspect_ai.model._providers._together_batch import _together_sdk_base_url

    assert _together_sdk_base_url(base_url) == expected


def test_together_resolve_stream_declines_logprobs() -> None:
    """Auto mode declines to stream when logprobs is requested.

    Together's native tokens/token_logprobs shape is not carried into
    the final completion by the SDK stream accumulator, so a display-only
    on_stream request must not enable streaming (an explicit opt-in
    still streams).
    """
    config = GenerateConfig(logprobs=True)
    collector = _StreamCollector()
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert _together_api().resolve_stream(config) is False
        assert _together_api(stream=True).resolve_stream(config) is True
        # logprobs unset still auto-streams
        assert _together_api().resolve_stream(GenerateConfig()) is True


def test_perplexity_resolve_stream_auto() -> None:
    """Perplexity auto-streams from an on_stream callback.

    Its search results arrive on the terminal Responses event, which
    carries the whole response (an explicit opt-out still declines).
    """
    from inspect_ai.model._providers.perplexity import PerplexityAPI

    def perplexity_api(stream: bool | None = None) -> PerplexityAPI:
        return PerplexityAPI(
            model_name="perplexity/sonar",
            api_key="test",
            base_url="https://example.com",
            stream=stream,
        )

    config = GenerateConfig()
    collector = _StreamCollector()
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert perplexity_api().resolve_stream(config) is True
        assert perplexity_api(stream=False).resolve_stream(config) is False


def test_openrouter_resolve_stream_declines_reasoning() -> None:
    """OpenRouter auto mode declines to stream reasoning-bearing requests.

    Whether the SDK stream accumulator reassembles OpenRouter's streamed
    reasoning_details losslessly is unverified against the live API, so a
    display-only on_stream request declines to stream when the request asks
    for reasoning (an explicit opt-in still streams).
    """
    from inspect_ai.model._providers.openrouter import OpenRouterAPI

    def openrouter_api(
        stream: bool | None = None,
        model: str = "openrouter/anthropic/claude-sonnet-4",
        **model_args: Any,
    ) -> OpenRouterAPI:
        return OpenRouterAPI(
            model_name=model, api_key="test", stream=stream, **model_args
        )

    collector = _StreamCollector()
    with model_stream_observer(ModelStreamObserver("test", collector)):
        # no reasoning in play: auto-streams
        assert openrouter_api().resolve_stream(GenerateConfig()) is True
        # reasoning requested via config or model arg: declines (explicit
        # opt-in still streams)
        effort = GenerateConfig(reasoning_effort="medium")
        assert openrouter_api().resolve_stream(effort) is False
        assert openrouter_api(stream=True).resolve_stream(effort) is True
        tokens = GenerateConfig(reasoning_tokens=1024)
        assert openrouter_api().resolve_stream(tokens) is False
        assert (
            openrouter_api(reasoning_enabled=True).resolve_stream(GenerateConfig())
            is False
        )
        # the :thinking model variant enables reasoning without any config
        thinking = openrouter_api(
            model="openrouter/anthropic/claude-3.7-sonnet:thinking"
        )
        assert thinking.resolve_stream(GenerateConfig()) is False
        # reasoning explicitly disabled wins over effort/tokens
        assert openrouter_api(reasoning_enabled=False).resolve_stream(effort) is True
