import json
from typing import Any, Literal, cast

import httpx
import pytest
from groq import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncStream,
)
from groq.types.chat import ChatCompletionChunk
from pydantic import BaseModel
from test_helpers.utils import skip_if_no_groq

from inspect_ai.model import (
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    ModelUsage,
    ResponseSchema,
    RetryDecision,
    get_model,
)
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._providers.groq import (
    GroqAPI,
    GroqStreamError,
    _groq_model_usage,
    chat_tool_choice,
    chat_tools,
    groq_chat_message,
    groq_completion_from_stream,
)
from inspect_ai.model._stream import (
    ModelStreamObserver,
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_observer,
)
from inspect_ai.tool import ToolCallError, ToolFunction, ToolInfo
from inspect_ai.util import json_schema


@skip_if_no_groq
async def test_core_groq_api() -> None:
    model = get_model(
        "groq/openai/gpt-oss-20b",
        config=GenerateConfig(
            temperature=0.0,
            top_p=1.0,
        ),
    )

    message = ChatMessageUser(content="This is a test string. What are you?")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


def test_chat_tool_choice_any_maps_to_required() -> None:
    # Inspect's tool_choice "any" means "use at least one tool" (force a tool call). Groq is
    # OpenAI-compatible, where the value that forces a call is "required" ("auto" lets the
    # model skip the tool), matching the openai/azureai/bedrock/mistral providers.
    assert chat_tool_choice("any") == "required"


def test_chat_tool_choice_other_values_pass_through() -> None:
    assert chat_tool_choice("auto") == "auto"
    assert chat_tool_choice("none") == "none"
    assert chat_tool_choice(ToolFunction(name="my_tool")) == {
        "type": "function",
        "function": {"name": "my_tool"},
    }


class NounPhrase(BaseModel):
    noun_phrase: str


@skip_if_no_groq
async def test_groq_api_with_response_schema() -> None:
    model = get_model(
        "groq/openai/gpt-oss-20b",
        config=GenerateConfig(
            response_schema=ResponseSchema(
                name="noun_phrase_schema",
                json_schema=json_schema(NounPhrase),
                description="Noun Phrase",
                strict=True,
            ),
        ),
    )

    message = ChatMessageUser(content="This is a test string. What are you?")
    response = await model.generate(input=[message])
    assert len(response.completion) >= 1


# -- Streaming (on_stream) ------------------------------------------------------


class _StreamCollector:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def __call__(self, event: Any) -> None:
        self.events.append(event)


def _groq_api(streaming: bool | str = "auto") -> GroqAPI:
    # -M args arrive untyped, so the helper takes any string and casts at the
    # boundary; tests below rely on that to exercise the runtime guard.
    return GroqAPI(
        model_name="llama-3.3-70b",
        api_key="test",
        streaming=cast(bool | Literal["auto"], streaming),
    )


def test_groq_resolve_streaming_honors_on_stream() -> None:
    """Unset streaming is "auto": stream iff the caller passed on_stream."""
    config = GenerateConfig()
    collector = _StreamCollector()

    api = _groq_api()
    assert api.streaming is None
    assert api.resolve_streaming(config) is False
    with model_stream_observer(ModelStreamObserver("test", collector)):
        assert api.resolve_streaming(config) is True

        # auto mode declines requests carrying a response_schema
        schema_config = GenerateConfig(
            response_schema=ResponseSchema(
                name="noun_phrase_schema", json_schema=json_schema(NounPhrase)
            )
        )
        assert api.resolve_streaming(schema_config) is False
        # ...but an explicit opt-in still streams them
        assert _groq_api(streaming=True).resolve_streaming(schema_config) is True

        # auto mode declines compound models (server-side executed_tools are
        # not carried by the stream accumulator)
        compound = GroqAPI(model_name="groq/compound", api_key="test")
        assert compound.resolve_streaming(config) is False

        # explicit opt-out wins over an on_stream callback
        assert _groq_api(streaming=False).resolve_streaming(config) is False

    # explicit opt-in streams without a callback
    assert _groq_api(streaming=True).resolve_streaming(config) is True

    # -M args are YAML-parsed so "auto" arrives as a string; a typo'd value
    # raises rather than silently forcing streaming on or off
    assert _groq_api(streaming="auto").streaming is None
    with pytest.raises(ValueError, match="streaming"):
        _groq_api(streaming="always")


def _groq_chunk(payload: dict[str, Any]) -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        dict(
            id="chatcmpl-1",
            object="chat.completion.chunk",
            created=123,
            model="llama-3.3-70b",
        )
        | payload
    )


async def _chunk_iter(chunks: list[ChatCompletionChunk]) -> Any:
    for chunk in chunks:
        yield chunk


async def test_groq_completion_from_stream() -> None:
    """The stream accumulator reconstructs the completion and reports deltas."""
    chunks = [
        _groq_chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(role="assistant", reasoning="hmm"),
                        finish_reason=None,
                    )
                ]
            )
        ),
        _groq_chunk(
            dict(choices=[dict(index=0, delta=dict(content="hel"), finish_reason=None)])
        ),
        _groq_chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(
                            tool_calls=[
                                dict(
                                    index=0,
                                    type="function",
                                    id="call_1",
                                    function=dict(name="bash", arguments="{"),
                                )
                            ]
                        ),
                        finish_reason=None,
                    )
                ]
            )
        ),
        # continuation fragment: id/name arrive only on a call's first fragment
        _groq_chunk(
            dict(
                choices=[
                    dict(
                        index=0,
                        delta=dict(
                            tool_calls=[
                                dict(index=0, function=dict(arguments='"cmd": "ls"}'))
                            ]
                        ),
                        finish_reason="tool_calls",
                    )
                ]
            )
        ),
        # final chunk carries usage under x_groq
        _groq_chunk(
            dict(
                choices=[],
                x_groq=dict(
                    id="req_1",
                    usage=dict(prompt_tokens=3, completion_tokens=7, total_tokens=10),
                ),
            )
        ),
    ]

    collector = _StreamCollector()
    with model_stream_observer(ModelStreamObserver("test", collector)):
        completion = await groq_completion_from_stream(_chunk_iter(chunks))

    # final completion accumulated from the chunks
    choice = completion.choices[0]
    assert choice.message.reasoning == "hmm"
    assert choice.message.content == "hel"
    assert choice.finish_reason == "tool_calls"
    tool_calls = choice.message.tool_calls
    assert tool_calls is not None and tool_calls[0].id == "call_1"
    assert tool_calls[0].function.name == "bash"
    assert tool_calls[0].function.arguments == '{"cmd": "ls"}'
    assert completion.usage is not None and completion.usage.total_tokens == 10

    # deltas were reported to on_stream (with tool fragments attributed)
    assert [type(e) for e in collector.events] == [
        StreamReasoningEvent,
        StreamTextEvent,
        StreamToolCallEvent,
        StreamToolCallEvent,
    ]
    assert collector.events[0].reasoning == "hmm"
    assert collector.events[1].text == "hel"
    assert collector.events[2].arguments == "{"
    assert collector.events[3].id == "call_1"
    assert collector.events[3].function == "bash"
    assert collector.events[3].arguments == '"cmd": "ls"}'

    # the accumulated completion flows through existing response parsing
    api = _groq_api()
    choices = api._chat_choices_from_response(completion, [])
    assert choices[0].stop_reason == "tool_calls"


async def test_groq_completion_from_stream_empty() -> None:
    with pytest.raises(RuntimeError, match="without delivering any chunks"):
        await groq_completion_from_stream(_chunk_iter([]))


async def test_groq_completion_from_stream_error() -> None:
    """A chunk-level x_groq.error raises rather than truncating silently."""
    chunks = [
        _groq_chunk(
            dict(choices=[dict(index=0, delta=dict(content="hel"), finish_reason=None)])
        ),
        _groq_chunk(dict(choices=[], x_groq=dict(error="over capacity"))),
    ]
    with pytest.raises(GroqStreamError, match="stopped early: over capacity") as ex:
        await groq_completion_from_stream(_chunk_iter(chunks))

    # a stream stopped early (canonically "over capacity") is the same
    # transient condition a non-streamed request retries as a 429/503 —
    # auto-streaming must not turn it into a permanently failed sample
    decision = _groq_api().should_retry(ex.value)
    assert isinstance(decision, RetryDecision) and decision.retry is True


def _sdk_stream(api: GroqAPI, body: bytes) -> AsyncStream[ChatCompletionChunk]:
    """A real SDK chunk stream over a canned SSE body (HTTP 200)."""
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body,
        request=request,
    )
    return AsyncStream(
        cast_to=ChatCompletionChunk, response=response, client=api.client
    )


def _sse(payload: dict[str, Any], event: str | None = None) -> bytes:
    frame = f"data: {json.dumps(payload)}\n\n"
    return ((f"event: {event}\n" if event else "") + frame).encode()


_CHUNK = dict(
    id="chatcmpl-1",
    object="chat.completion.chunk",
    created=123,
    model="llama-3.3-70b",
    choices=[dict(index=0, delta=dict(content="hel"), finish_reason=None)],
)


@pytest.mark.parametrize(
    ("error", "event", "kind"),
    [
        # server-side failure frames are transient
        (
            dict(message="Service Unavailable", type="internal_server_error"),
            None,
            "transient",
        ),
        (
            dict(message="over capacity", type="service_unavailable"),
            "error",
            "transient",
        ),
        # rate limits scale the adaptive controller down
        (
            dict(
                message="Rate limit reached", type="tokens", code="rate_limit_exceeded"
            ),
            None,
            "rate_limit",
        ),
        # OpenAI-compatible servers often put the HTTP status in `code`
        (dict(message="upstream error", code=502), None, "transient"),
    ],
)
async def test_groq_stream_top_level_error_retries(
    error: dict[str, Any], event: str | None, kind: str
) -> None:
    """An in-band error frame (top-level `error` or `event: error`) is retried.

    The SDK raises these from the stream iterator as a bare `APIError` (no
    status code) — the same shape as a mid-stream failure on the OpenAI SDK —
    so retry classification must read the error body.
    """
    api = _groq_api()
    stream = _sdk_stream(api, _sse(_CHUNK) + _sse(dict(error=error), event=event))
    with pytest.raises(APIError) as excinfo:
        await groq_completion_from_stream(stream)
    assert not isinstance(excinfo.value, APIStatusError)
    assert excinfo.value.body == error

    decision = api.should_retry(excinfo.value)
    assert isinstance(decision, RetryDecision)
    assert decision.retry is True
    assert decision.kind == kind


async def test_groq_stream_unrecognized_error_not_retried() -> None:
    """An in-band error with no retryable code/type still fails the request."""
    api = _groq_api()
    error = dict(message="invalid request", type="invalid_request_error")
    stream = _sdk_stream(api, _sse(dict(error=error)))
    with pytest.raises(APIError) as excinfo:
        await groq_completion_from_stream(stream)
    assert bool(api.should_retry(excinfo.value)) is False


def test_groq_should_retry_stream_transport_errors() -> None:
    """Connection failures while reading a stream body are transient.

    The SDK wraps only request-time failures as `APIConnectionError`; a
    connection dropped mid-stream surfaces as a raw httpx transport error.
    """
    api = _groq_api()
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    for ex in (
        APIConnectionError(request=request),
        httpx.ReadError("connection reset"),
        httpx.RemoteProtocolError("peer closed connection"),
    ):
        decision = api.should_retry(ex)
        assert isinstance(decision, RetryDecision)
        assert decision.retry is True and decision.kind == "transient"
    assert bool(api.should_retry(ValueError("unrelated"))) is False


# -- Mid-stream error payloads (plain APIError) ---------------------------------


def _mid_stream_error(body: object) -> APIError:
    """The exception the SDK's stream iterator raises for an in-band error payload.

    A plain `APIError` with no status code; `body` is the payload's `error`
    value (the inner error object, or a bare string).
    """
    message = body.get("message") if isinstance(body, dict) else None
    return APIError(
        message=str(message) if message else "An error occurred during streaming",
        request=httpx.Request(
            "POST", "https://api.groq.com/openai/v1/chat/completions"
        ),
        body=body,
    )


class _ErroringChunkStream:
    """A chunk stream (as returned by `create(stream=True)`) that raises mid-iteration."""

    def __init__(self, chunks: list[ChatCompletionChunk], error: Exception) -> None:
        self._chunks = chunks
        self._error = error

    async def __aenter__(self) -> "_ErroringChunkStream":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def __aiter__(self) -> Any:
        async def gen() -> Any:
            for chunk in self._chunks:
                yield chunk
            raise self._error

        return gen()


_PARTIAL_CHUNK = _groq_chunk(
    dict(
        choices=[
            dict(
                index=0, delta=dict(role="assistant", content="par"), finish_reason=None
            )
        ]
    )
)


async def _generate_streamed(
    api: GroqAPI, stream: _ErroringChunkStream, monkeypatch: pytest.MonkeyPatch
) -> tuple[ModelOutput | Exception, ModelCall]:
    async def fake_create(**kwargs: Any) -> _ErroringChunkStream:
        assert kwargs.get("stream") is True
        return stream

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)
    return await api.generate(
        input=[ChatMessageUser(content="hi")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(),
    )


async def test_groq_mid_stream_transient_error_raises_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient in-band error propagates (not returned) so the retry loop sees it.

    The model layer treats an exception *returned* from generate() as terminal,
    so a retryable condition must be raised, and classified by should_retry.
    """
    api = _groq_api(streaming=True)
    error = _mid_stream_error(
        dict(message="Over capacity", type="internal_server_error")
    )
    try:
        with pytest.raises(APIError) as excinfo:
            await _generate_streamed(
                api, _ErroringChunkStream([_PARTIAL_CHUNK], error), monkeypatch
            )
        assert excinfo.value is error
        decision = api.should_retry(excinfo.value)
        assert isinstance(decision, RetryDecision) and decision.retry is True
    finally:
        await api.aclose()


async def test_groq_mid_stream_context_length_error_converts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A context-length rejection delivered in-band converts like the 400 path."""
    api = _groq_api(streaming=True)
    error = _mid_stream_error(
        dict(
            message="Please reduce the length of the messages or completion.",
            type="invalid_request_error",
            code="context_length_exceeded",
        )
    )
    try:
        output, model_call = await _generate_streamed(
            api, _ErroringChunkStream([], error), monkeypatch
        )
        assert isinstance(output, ModelOutput)
        assert output.choices[0].stop_reason == "model_length"
        assert "reduce the length" in output.completion
        assert model_call.error is True
        assert model_call.response == dict(
            message="Please reduce the length of the messages or completion.",
            type="invalid_request_error",
            code="context_length_exceeded",
        )
    finally:
        await api.aclose()


_CONTEXT_LENGTH_ERROR = dict(
    message="Please reduce the length of the messages or completion.",
    type="invalid_request_error",
    code="context_length_exceeded",
)

_USAGE_CHUNK = _groq_chunk(
    dict(
        choices=[],
        usage=dict(prompt_tokens=10, completion_tokens=3, total_tokens=13),
    )
)

_ZERO_USAGE_CHUNK = _groq_chunk(
    dict(
        choices=[],
        usage=dict(prompt_tokens=0, completion_tokens=0, total_tokens=0),
    )
)

# cached and reasoning tokens, in the shape of the gpt-oss sample in #5529
_DETAILED_USAGE_DICT: dict[str, Any] = dict(
    prompt_tokens=4641,
    completion_tokens=80,
    total_tokens=4721,
    prompt_tokens_details=dict(cached_tokens=4608),
    completion_tokens_details=dict(reasoning_tokens=60),
)
_DETAILED_USAGE_CHUNK = _groq_chunk(dict(choices=[], usage=_DETAILED_USAGE_DICT))
_DETAILED_USAGE = ModelUsage(
    input_tokens=33,
    output_tokens=80,
    total_tokens=4721,
    input_tokens_cache_read=4608,
    reasoning_tokens=60,
)

_ANNOTATION_CHUNK = _groq_chunk(
    dict(
        choices=[
            dict(
                index=0,
                delta=dict(
                    annotations=[
                        dict(
                            type="document_citation",
                            document_citation=dict(
                                document_id="doc-1", start_index=0, end_index=3
                            ),
                        )
                    ]
                ),
                finish_reason=None,
            )
        ]
    )
)

_ROLE_CHUNK = _groq_chunk(
    dict(choices=[dict(index=0, delta=dict(role="assistant"), finish_reason=None)])
)

_FINISH_CHUNK = _groq_chunk(
    dict(choices=[dict(index=0, delta=dict(), finish_reason="stop")])
)


def _delta_chunk(**delta: Any) -> ChatCompletionChunk:
    return _groq_chunk(dict(choices=[dict(index=0, delta=delta, finish_reason=None)]))


_REASONING_CHUNK = _delta_chunk(reasoning="hmm")
_TOOL_CALL_CHUNK = _delta_chunk(
    tool_calls=[
        dict(
            index=0,
            type="function",
            id="call_1",
            function=dict(name="bash", arguments="{}"),
        )
    ]
)
# a compound model's server-side tool run (explicit streaming)
_EXECUTED_TOOL_CHUNK = _delta_chunk(
    executed_tools=[dict(index=0, type="search", arguments="{}")]
)

_USAGE = ModelUsage(input_tokens=10, output_tokens=3, total_tokens=13)
_ZERO_USAGE = ModelUsage(input_tokens=0, output_tokens=0, total_tokens=0)


async def test_groq_stream_without_delta_annotations() -> None:
    """A stream from a Groq SDK whose ChoiceDelta has no `annotations` field."""
    role_chunk = _groq_chunk(
        dict(choices=[dict(index=0, delta=dict(role="assistant"), finish_reason=None)])
    )
    # Groq SDK 0.28.0 (the supported minimum) has no ChoiceDelta.annotations
    delta = role_chunk.choices[0].delta
    delta.__dict__.pop("annotations", None)
    with pytest.raises(AttributeError):
        _ = delta.annotations

    completion = await groq_completion_from_stream(
        _chunk_iter([role_chunk, _PARTIAL_CHUNK, _USAGE_CHUNK])
    )

    assert completion.choices[0].message.content == "par"
    assert completion.usage is not None and completion.usage.total_tokens == 13


@pytest.mark.parametrize(
    ("chunks", "rejection", "usage"),
    [
        # the error comes first: a rejection
        ([], True, None),
        # a chunk with only the role announces the message, which is not output
        ([_ROLE_CHUNK], True, None),
        # a finish reason alone is not output
        ([_ROLE_CHUNK, _FINISH_CHUNK], True, None),
        # usage of zero is not reported usage
        ([_ZERO_USAGE_CHUNK], True, _ZERO_USAGE),
        # output without usage came first
        ([_PARTIAL_CHUNK], False, None),
        # reasoning, tool calls, executed tools and annotations are output
        ([_REASONING_CHUNK], False, None),
        ([_TOOL_CALL_CHUNK], False, None),
        ([_EXECUTED_TOOL_CHUNK], False, None),
        ([_ANNOTATION_CHUNK], False, None),
        # usage came first: it is carried, and the output is metered by it
        ([_USAGE_CHUNK], False, _USAGE),
        # a later all-zero usage update does not erase reported usage
        ([_USAGE_CHUNK, _ZERO_USAGE_CHUNK], False, _USAGE),
        # output, then usage, then a chunk without usage: the usage is kept
        ([_PARTIAL_CHUNK, _USAGE_CHUNK, _ROLE_CHUNK], False, _USAGE),
        # cached and reasoning tokens are carried into the converted output
        ([_PARTIAL_CHUNK, _DETAILED_USAGE_CHUNK], False, _DETAILED_USAGE),
    ],
)
async def test_groq_mid_stream_converted_error_settles_output(
    monkeypatch: pytest.MonkeyPatch,
    chunks: list[ChatCompletionChunk],
    rejection: bool,
    usage: ModelUsage | None,
) -> None:
    """A converted stream error is a rejection only when nothing came before it."""
    api = _groq_api(streaming=True)
    error = _mid_stream_error(_CONTEXT_LENGTH_ERROR)
    try:
        output, _ = await _generate_streamed(
            api, _ErroringChunkStream(chunks, error), monkeypatch
        )
        assert isinstance(output, ModelOutput)
        assert output.stop_reason == "model_length"
        assert output._rejection is rejection
        assert output.usage == usage
    finally:
        await api.aclose()


async def test_groq_stream_keeps_latest_reported_usage() -> None:
    """A later report replaces earlier usage; a later all-zero update does not."""
    later_usage = _groq_chunk(
        dict(
            choices=[],
            usage=dict(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )
    )
    completion = await groq_completion_from_stream(
        _chunk_iter([_PARTIAL_CHUNK, _USAGE_CHUNK, later_usage, _ZERO_USAGE_CHUNK])
    )

    assert completion.usage is not None
    assert completion.usage.total_tokens == 15


async def test_groq_status_error_converted_is_a_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _groq_api(streaming=False)
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")

    async def fake_create(**kwargs: Any) -> Any:
        raise APIStatusError(
            message="Error code: 400",
            response=httpx.Response(status_code=400, request=request),
            body=dict(error=_CONTEXT_LENGTH_ERROR),
        )

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)
    try:
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(),
        )
        assert isinstance(output, ModelOutput)
        assert output.stop_reason == "model_length"
        assert output._rejection is True
        assert output.usage is None
    finally:
        await api.aclose()


async def test_groq_mid_stream_unrecognized_error_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-band error that is neither transient nor a known rejection still fails."""
    api = _groq_api(streaming=True)
    error = _mid_stream_error(
        dict(
            message="Invalid API key",
            type="invalid_request_error",
            code="invalid_api_key",
        )
    )
    try:
        with pytest.raises(APIError) as excinfo:
            await _generate_streamed(
                api, _ErroringChunkStream([_PARTIAL_CHUNK], error), monkeypatch
            )
        assert excinfo.value is error
        decision = api.should_retry(excinfo.value)
        assert isinstance(decision, RetryDecision) and decision.retry is False
        # the failed request was closed out in the hooks bookkeeping
        assert api._http_hooks._requests == {}
    finally:
        await api.aclose()


async def test_groq_mid_stream_transient_error_drives_retry_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end: the model layer retries a mid-stream over-capacity error."""
    from tenacity import wait_none

    model = get_model(
        "groq/llama-3.3-70b",
        api_key="test",
        streaming=True,
        config=GenerateConfig(max_retries=2),
    )
    api = model.api
    assert isinstance(api, GroqAPI)
    attempts: list[int] = []

    async def fake_create(**kwargs: Any) -> _ErroringChunkStream:
        attempts.append(1)
        return _ErroringChunkStream(
            [_PARTIAL_CHUNK],
            _mid_stream_error(
                dict(message="Over capacity", type="internal_server_error")
            ),
        )

    monkeypatch.setattr(api.client.chat.completions, "create", fake_create)
    monkeypatch.setattr(api, "retry_wait", lambda: wait_none())
    try:
        with pytest.raises(Exception):
            await model.generate([ChatMessageUser(content="hi")])
        assert len(attempts) == 3
    finally:
        await api.aclose()


async def test_groq_mid_stream_connection_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection errors raised while streaming keep their own classification."""
    api = _groq_api(streaming=True)
    error = APITimeoutError(
        request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    )
    try:
        with pytest.raises(APITimeoutError) as excinfo:
            await _generate_streamed(
                api, _ErroringChunkStream([_PARTIAL_CHUNK], error), monkeypatch
            )
        assert excinfo.value is error
        decision = api.should_retry(excinfo.value)
        assert isinstance(decision, RetryDecision) and decision.retry is True
    finally:
        await api.aclose()


def test_groq_handle_bad_request_status_errors() -> None:
    """Status errors: only a 400 is inspected, and its body is the full `{"error": ...}` payload."""
    api = _groq_api()
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    body = dict(
        error=dict(
            message="Please reduce the length of the messages or completion.",
            type="invalid_request_error",
            code="context_length_exceeded",
        )
    )

    def status_error(status: int) -> APIStatusError:
        return APIStatusError(
            message="Error code: 400",
            response=httpx.Response(status_code=status, request=request),
            body=body,
        )

    converted = api.handle_bad_request(status_error(400))
    assert isinstance(converted, ModelOutput)
    assert converted.choices[0].stop_reason == "model_length"
    assert "reduce the length" in converted.completion

    # a 400 that isn't a context-length rejection is returned unchanged
    other = APIStatusError(
        message="Error code: 400",
        response=httpx.Response(status_code=400, request=request),
        body=dict(error=dict(message="bad request", type="invalid_request_error")),
    )
    assert api.handle_bad_request(other) is other

    # conversion is a bad-request concern: other statuses pass through
    # unchanged whatever the body says (their retry handling lives elsewhere)
    unavailable = status_error(503)
    assert api.handle_bad_request(unavailable) is unavailable


async def test_groq_stream_gated_without_on_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an on_stream consumer only usage/heartbeat progress runs.

    Explicit streaming=true callers stream without asking for stream events,
    so delta construction (on_stream support code) must not run for them.
    """
    import inspect_ai.model._providers.groq as groq_module

    async def fail(delta: object) -> None:
        raise AssertionError("delta reported without an on_stream consumer")

    monkeypatch.setattr(groq_module, "report_model_stream_delta", fail)

    chunks = [
        _groq_chunk(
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
        _groq_chunk(
            dict(
                choices=[dict(index=0, delta=dict(content="lo"), finish_reason="stop")]
            )
        ),
        _groq_chunk(
            dict(
                choices=[],
                x_groq=dict(
                    id="req_1",
                    usage=dict(prompt_tokens=3, completion_tokens=7, total_tokens=10),
                ),
            )
        ),
    ]

    observer = ModelStreamObserver("test", None)
    with model_stream_observer(observer):
        completion = await groq_completion_from_stream(_chunk_iter(chunks))

    # response assembly and the usage progress channel are unaffected
    assert completion.choices[0].message.content == "hello"
    assert observer._tokens_current == 7


@skip_if_no_groq
async def test_groq_stream_end_to_end() -> None:
    """Passing on_stream alone enables streaming and reconstructs the output."""
    events: list[Any] = []

    async def collect(event: Any) -> None:
        events.append(event)

    model = get_model(
        "groq/openai/gpt-oss-20b",
        config=GenerateConfig(max_tokens=1024, temperature=0.0),
    )
    response = await model.generate(
        input=[ChatMessageUser(content="This is a test string. What are you?")],
        on_stream=collect,
    )
    assert len(response.completion) >= 1
    streamed = "".join(e.text for e in events if isinstance(e, StreamTextEvent))
    assert streamed == response.completion


async def test_groq_output_records_response_id() -> None:
    from unittest.mock import AsyncMock, patch

    from groq.types.chat import ChatCompletion, ChatCompletionMessage
    from groq.types.chat.chat_completion import Choice
    from groq.types.completion_usage import CompletionUsage

    from inspect_ai.model._providers.groq import GroqAPI

    api = GroqAPI(model_name="llama-3.3-70b-versatile", api_key="test-key")
    completion = ChatCompletion(
        id="groq-response",
        object="chat.completion",
        created=0,
        model="llama-3.3-70b-versatile",
        choices=[
            Choice(
                index=0,
                finish_reason="stop",
                message=ChatCompletionMessage(role="assistant", content="hi"),
            )
        ],
        usage=CompletionUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )

    with patch.object(
        api.client.chat.completions, "create", AsyncMock(return_value=completion)
    ):
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="none",
            config=GenerateConfig(),
        )

    assert isinstance(output, ModelOutput)
    assert output.response_id == "groq-response"


@pytest.mark.parametrize(
    "error,expected",
    [
        (None, "result text"),
        (ToolCallError("unknown", "boom"), "Error: boom"),
    ],
)
async def test_groq_tool_message_error(
    error: ToolCallError | None, expected: str
) -> None:
    param = await groq_chat_message(
        ChatMessageTool(
            content="result text", tool_call_id="call_1", function="f", error=error
        )
    )
    assert param["role"] == "tool"
    assert param["content"] == expected


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # cached tokens are moved out of input_tokens; reasoning is recorded
        (_DETAILED_USAGE_DICT, _DETAILED_USAGE),
        # explicit zeros stay zero
        (
            dict(
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
                prompt_tokens_details=dict(cached_tokens=0),
                completion_tokens_details=dict(reasoning_tokens=0),
            ),
            ModelUsage(
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                input_tokens_cache_read=0,
                reasoning_tokens=0,
            ),
        ),
        # no details reported: unknown, not zero
        (
            dict(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        ),
    ],
)
def test_groq_model_usage_cached_and_reasoning_tokens(
    usage: dict[str, Any], expected: ModelUsage
) -> None:
    from groq.types.completion_usage import CompletionUsage

    assert _groq_model_usage(CompletionUsage.model_validate(usage)) == expected

    # groq 0.28.0 (the supported minimum) does not declare the details fields:
    # they are missing, or kept as plain dicts when the API sends them
    counts = {k: v for k, v in usage.items() if not k.endswith("_details")}
    sdk_0_28 = CompletionUsage.model_validate(counts)
    for field in ("prompt_tokens_details", "completion_tokens_details"):
        del sdk_0_28.__dict__[field]
    with pytest.raises(AttributeError):
        _ = sdk_0_28.prompt_tokens_details
    sdk_0_28.__dict__.update({k: v for k, v in usage.items() if k.endswith("_details")})
    assert _groq_model_usage(sdk_0_28) == expected


async def test_groq_output_records_cached_and_reasoning_tokens() -> None:
    from unittest.mock import AsyncMock, patch

    from groq.types.chat import ChatCompletion, ChatCompletionMessage
    from groq.types.chat.chat_completion import Choice
    from groq.types.completion_usage import CompletionUsage

    api = GroqAPI(model_name="openai/gpt-oss-120b", api_key="test-key")
    completion = ChatCompletion(
        id="groq-response",
        object="chat.completion",
        created=0,
        model="openai/gpt-oss-120b",
        choices=[
            Choice(
                index=0,
                finish_reason="stop",
                message=ChatCompletionMessage(role="assistant", content="hi"),
            )
        ],
        usage=CompletionUsage.model_validate(_DETAILED_USAGE_DICT),
    )

    with patch.object(
        api.client.chat.completions, "create", AsyncMock(return_value=completion)
    ):
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="none",
            config=GenerateConfig(),
        )

    assert isinstance(output, ModelOutput)
    assert output.usage == _DETAILED_USAGE


async def test_groq_stream_keeps_cached_and_reasoning_tokens() -> None:
    completion = await groq_completion_from_stream(
        _chunk_iter([_PARTIAL_CHUNK, _DETAILED_USAGE_CHUNK])
    )

    assert completion.usage is not None
    assert _groq_model_usage(completion.usage) == _DETAILED_USAGE


def test_groq_function_tools_leave_out_tool_options() -> None:
    """A bridged tool's provider options are not sent as part of its function."""
    from inspect_ai.agent._bridge.anthropic_api_impl import tools_from_anthropic_tools

    [tool] = tools_from_anthropic_tools(
        [
            cast(
                Any,
                {
                    "name": "get_vpop",
                    "description": "Get a vpop.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"options": {"type": "string"}},
                    },
                    "defer_loading": True,
                },
            )
        ],
        None,
        None,
        None,
        False,
    )
    assert isinstance(tool, ToolInfo) and tool.options

    [param] = chat_tools([tool])
    assert param["type"] == "function"
    assert set(param["function"]) == {"name", "description", "parameters"}
    assert param["function"]["parameters"]["properties"] == {
        "options": {"type": "string"}
    }
