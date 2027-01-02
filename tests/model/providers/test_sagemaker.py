import contextlib
import json
import struct
import sys
import threading
import time
import zlib
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from test_helpers.utils import skip_if_trio

from inspect_ai._util.registry import RegistryInfo, set_registry_info
from inspect_ai._util.working import (
    init_sample_working_time,
    sample_waiting_time,
    sample_working_time,
)
from inspect_ai.model import (
    ChatMessageAssistant,
    ChatMessageUser,
    GenerateConfig,
    ModelCall,
    ModelOutput,
)
from inspect_ai.model._chat_message import (
    ChatMessageSystem,
    ChatMessageTool,
)
from inspect_ai.model._model import Model
from inspect_ai.model._providers.sagemaker import (
    SagemakerAPI,
    collapse_consecutive_messages,
    model_output_from_response,
    process_chat_message,
    process_content,
)
from inspect_ai.model._response_headers import ResponseHeaders, track_response_headers
from inspect_ai.model._stream import (
    ModelStreamObserver,
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_observer,
)
from inspect_ai.tool import ToolInfo
from inspect_ai.tool._tool_choice import ToolFunction

# -- Fixtures ----------------------------------------------------------------


def _make_api(**model_args: Any):
    """Create a SagemakerAPI instance with mocked aiobotocore."""
    mock_session_module = MagicMock()
    mock_session_module.get_session.return_value = MagicMock()

    with patch.dict(sys.modules, {"aiobotocore.session": mock_session_module}):
        from inspect_ai.model._providers.sagemaker import SagemakerAPI

        return SagemakerAPI(
            model_name="test-endpoint",
            config=GenerateConfig(),
            region_name="us-west-2",
            **model_args,
        )


OPENAI_RESPONSE = {
    "id": "chatcmpl-abc123",
    "object": "chat.completion",
    "created": 1700000000,
    "model": "default",
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "Hello world",
                "tool_calls": [],
            },
            "finish_reason": "stop",
        }
    ],
    "usage": {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    },
}


# -- Real client ---------------------------------------------------------------

STREAM_CHUNK = {
    "id": "chatcmpl-abc123",
    "created": 1700000000,
    "model": "default",
    "choices": [
        {"index": 0, "delta": {"content": "Hello world"}, "finish_reason": "stop"}
    ],
}


def _payload_part(payload: bytes) -> bytes:
    """A PayloadPart event in the AWS event stream encoding."""
    headers = b"".join(
        bytes([len(name)]) + name + b"\x07" + struct.pack("!H", len(value)) + value
        for name, value in (
            (b":message-type", b"event"),
            (b":event-type", b"PayloadPart"),
        )
    )
    prelude = struct.pack("!II", 16 + len(headers) + len(payload), len(headers))
    message = prelude + struct.pack("!I", zlib.crc32(prelude)) + headers + payload
    return message + struct.pack("!I", zlib.crc32(message))


class _EndpointHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # set when a test is over, to let go of a response left unfinished
    release = threading.Event()

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        operation = self.path.rsplit("/", 1)[-1]
        status = 200
        unfinished = "/truncating-endpoint/" in self.path or (
            "/stalling-endpoint/" in self.path
        )
        if "/refusing-endpoint/" in self.path:
            status = 400
            content_type = "application/json"
            body = b'{"message": "no"}'
        elif unfinished:
            status = 503
            content_type = "application/json"
            body = b'{"message": "n'
        elif "/redirecting-endpoint/" in self.path:
            status = 307
            content_type = "application/json"
            body = b""
        elif operation == "invocations-response-stream":
            content_type = "application/vnd.amazon.eventstream"
            body = _payload_part(
                f"data: {json.dumps(STREAM_CHUNK)}\n\ndata: [DONE]\n\n".encode()
            )
        else:
            content_type = "application/json"
            body = json.dumps(OPENAI_RESPONSE).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        # an unfinished response promises more body than it sends
        self.send_header("Content-Length", str(len(body) + (100 if unfinished else 0)))
        self.send_header("X-Served-By", operation)
        if status == 307:
            # nothing listens there
            self.send_header("Location", "http://127.0.0.1:1/")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        if "/stalling-endpoint/" in self.path:
            self.release.wait(10)
        if unfinished:
            self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def endpoint_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EndpointHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _EndpointHandler.release.clear()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        _EndpointHandler.release.set()
        server.shutdown()
        server.server_close()
        thread.join()


OPERATIONS = pytest.mark.parametrize(
    ("stream", "operation"),
    [(False, "invocations"), (True, "invocations-response-stream")],
)


def _real_api(
    endpoint_name: str, endpoint_url: str, stream: bool, region_name: str = "us-west-2"
) -> SagemakerAPI:
    return SagemakerAPI(
        model_name=endpoint_name,
        config=GenerateConfig(),
        region_name=region_name,
        endpoint_url=endpoint_url,
        stream=stream,
    )


# aiobotocore runs on asyncio only
@skip_if_trio
@OPERATIONS
async def test_real_client_records_response_headers(
    endpoint_server: str, stream: bool, operation: str
) -> None:
    api = _real_api("test-endpoint", endpoint_server, stream)
    headers = ResponseHeaders()

    with track_response_headers(headers):
        result = await api.generate(
            [ChatMessageUser(content="hello")], [], "auto", GenerateConfig()
        )

    assert isinstance(result, tuple) and isinstance(result[0], ModelOutput)
    assert result[0].completion == "Hello world"
    assert headers.latest is not None
    assert headers.latest["x-served-by"] == operation


@skip_if_trio
@OPERATIONS
async def test_real_client_records_a_failed_responses_headers(
    endpoint_server: str, stream: bool, operation: str
) -> None:
    api = _real_api("refusing-endpoint", endpoint_server, stream)
    headers = ResponseHeaders()

    with track_response_headers(headers), pytest.raises(ClientError) as raised:
        await api.generate(
            [ChatMessageUser(content="hello")], [], "auto", GenerateConfig()
        )

    assert raised.value.response["ResponseMetadata"]["HTTPStatusCode"] == 400
    assert headers.latest is not None
    assert headers.latest["x-served-by"] == operation


# botocore rebuilds the client's config for a FIPS region name, and aiobotocore
# 2.18 leaves the HTTP session class out of the result
@skip_if_trio
@OPERATIONS
async def test_real_client_records_response_headers_for_a_fips_region(
    endpoint_server: str, stream: bool, operation: str
) -> None:
    api = _real_api("test-endpoint", endpoint_server, stream, "us-west-2-fips")
    headers = ResponseHeaders()

    with track_response_headers(headers):
        await api.generate(
            [ChatMessageUser(content="hello")], [], "auto", GenerateConfig()
        )

    assert headers.latest is not None
    assert headers.latest["x-served-by"] == operation


# aiobotocore reads an error's body before it reports the response, so a body
# that can't be read used to take the headers with it
@skip_if_trio
@OPERATIONS
async def test_real_client_records_the_headers_of_a_response_cut_short(
    endpoint_server: str, stream: bool, operation: str
) -> None:
    api = _real_api("truncating-endpoint", endpoint_server, stream)
    headers = ResponseHeaders()

    with track_response_headers(headers), pytest.raises(Exception) as raised:
        await api.generate(
            [ChatMessageUser(content="hello")], [], "auto", GenerateConfig()
        )

    assert not isinstance(raised.value, ClientError)
    assert headers.latest is not None
    assert headers.latest["x-served-by"] == operation


@skip_if_trio
@OPERATIONS
async def test_real_client_records_the_headers_of_a_redirect(
    endpoint_server: str, stream: bool, operation: str
) -> None:
    # aiobotocore < 3.11 follows the redirect and fails to connect; 3.11+
    # hands the 307 back to botocore, which raises a ClientError
    api = _real_api("redirecting-endpoint", endpoint_server, stream)
    headers = ResponseHeaders()

    with track_response_headers(headers), pytest.raises(Exception):
        await api.generate(
            [ChatMessageUser(content="hello")], [], "auto", GenerateConfig()
        )

    assert headers.latest is not None
    assert headers.latest["x-served-by"] == operation


@skip_if_trio
@OPERATIONS
async def test_real_client_cancelled_reading_a_body_keeps_the_headers(
    endpoint_server: str, stream: bool, operation: str
) -> None:
    api = _real_api("stalling-endpoint", endpoint_server, stream)
    headers = ResponseHeaders()

    async def call() -> None:
        await api.generate(
            [ChatMessageUser(content="hello")], [], "auto", GenerateConfig()
        )

    with track_response_headers(headers):
        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            # the headers have arrived and the rest of the body never will
            with anyio.fail_after(5):
                while headers.latest is None:
                    await anyio.sleep(0.01)
            tg.cancel_scope.cancel()

    assert headers.latest is not None
    assert headers.latest["x-served-by"] == operation


# -- Constructor / config tests ----------------------------------------------


class TestSagemakerInit:
    def test_defaults(self):
        api = _make_api()
        assert api.endpoint_name == "test-endpoint"
        assert api.model_args["region_name"] == "us-west-2"
        assert api.model_args["read_timeout"] == 600
        assert api.model_args["connect_timeout"] == 60
        # unset stream is "auto" (streams when the caller passes on_stream)
        assert api.stream is None

    def test_stream_bool(self):
        api = _make_api(stream=True)
        assert api.stream is True

    def test_stream_string_true(self):
        api = _make_api(stream="true")
        assert api.stream is True

    def test_stream_string_false(self):
        api = _make_api(stream="false")
        assert api.stream is False

    def test_stream_string_True(self):
        api = _make_api(stream="True")
        assert api.stream is True

    def test_stream_string_auto(self):
        # -M stream=auto arrives as the YAML string "auto" and must map to
        # the auto sentinel (stream only with on_stream), not explicit False
        api = _make_api(stream="auto")
        assert api.stream is None

    def test_stream_invalid_raises(self):
        with pytest.raises(ValueError, match="stream"):
            _make_api(stream="always")

    def test_timeout_coercion_from_string(self):
        api = _make_api(read_timeout="300", connect_timeout="30")
        assert api.model_args["read_timeout"] == 300
        assert api.model_args["connect_timeout"] == 30
        assert isinstance(api.model_args["read_timeout"], int)
        assert isinstance(api.model_args["connect_timeout"], int)

    def test_custom_endpoint_url(self):
        api = _make_api(endpoint_url="https://custom.example.com")
        assert api.model_args["endpoint_url"] == "https://custom.example.com"

    def test_connection_key(self):
        api = _make_api()
        assert api.connection_key() == "test-endpoint"

    def test_max_tokens(self):
        api = _make_api()
        assert api.max_tokens() is not None

    def test_collapse_messages_flags(self):
        api = _make_api()
        assert api.collapse_user_messages() is True
        assert api.collapse_assistant_messages() is True


# -- should_retry tests ------------------------------------------------------


class TestShouldRetry:
    def test_retry_on_503(self):
        api = _make_api()
        ex = ClientError(
            {"Error": {"Code": "ModelError"}, "OriginalStatusCode": 503},
            "InvokeEndpoint",
        )
        assert api.should_retry(ex).retry is True

    def test_retry_on_504(self):
        api = _make_api()
        ex = ClientError(
            {"Error": {"Code": "ModelError"}, "OriginalStatusCode": 504},
            "InvokeEndpoint",
        )
        assert api.should_retry(ex).retry is True

    def test_no_retry_on_400(self):
        api = _make_api()
        ex = ClientError(
            {"Error": {"Code": "ModelError"}, "OriginalStatusCode": 400},
            "InvokeEndpoint",
        )
        assert api.should_retry(ex).retry is False

    def test_no_retry_on_non_model_error(self):
        api = _make_api()
        ex = ClientError(
            {"Error": {"Code": "ValidationError"}, "OriginalStatusCode": 503},
            "InvokeEndpoint",
        )
        assert api.should_retry(ex).retry is False

    def test_no_retry_on_non_client_error(self):
        api = _make_api()
        assert api.should_retry(RuntimeError("boom")).retry is False

    def test_retry_on_endpoint_connection_error(self):
        api = _make_api()
        ex = EndpointConnectionError(endpoint_url="https://runtime.sagemaker")
        assert api.should_retry(ex).retry is True

    def test_retry_on_connection_closed_error(self):
        api = _make_api()
        ex = ConnectionClosedError(endpoint_url="https://runtime.sagemaker")
        assert api.should_retry(ex).retry is True

    def test_retry_on_connect_timeout_error(self):
        api = _make_api()
        ex = ConnectTimeoutError(endpoint_url="https://runtime.sagemaker")
        assert api.should_retry(ex).retry is True

    def test_retry_on_read_timeout_error(self):
        api = _make_api()
        ex = ReadTimeoutError(endpoint_url="https://runtime.sagemaker")
        assert api.should_retry(ex).retry is True

    def test_transport_retry_is_transient_not_rate_limit(self):
        api = _make_api()
        decision = api.should_retry(
            EndpointConnectionError(endpoint_url="https://runtime.sagemaker")
        )
        assert decision.retry is True
        assert decision.kind == "transient"


# -- Request body building tests ---------------------------------------------


class TestBuildRequestBody:
    def test_basic_request_body(self):
        api = _make_api()
        config = GenerateConfig(max_tokens=100, temperature=0.5, top_p=0.9)
        messages = [{"role": "user", "content": "hello"}]
        body = api._build_request_body(config, messages, None, "auto")

        assert body["messages"] == messages
        assert body["max_tokens"] == 100
        assert body["temperature"] == 0.5
        assert body["top_p"] == 0.9
        assert "tools" not in body

    def test_optional_params_included(self):
        api = _make_api()
        config = GenerateConfig(
            max_tokens=100,
            temperature=0.5,
            top_p=0.9,
            top_k=50,
            stop_seqs=["STOP"],
            frequency_penalty=0.1,
            presence_penalty=0.2,
            seed=42,
        )
        body = api._build_request_body(config, [], None, "auto")

        assert body["top_k"] == 50
        assert body["stop"] == ["STOP"]
        assert body["frequency_penalty"] == 0.1
        assert body["presence_penalty"] == 0.2
        assert body["seed"] == 42

    def test_optional_params_excluded_when_none(self):
        api = _make_api()
        config = GenerateConfig(max_tokens=100, temperature=0)
        body = api._build_request_body(config, [], None, "auto")

        assert "top_k" not in body
        assert "stop" not in body
        assert "seed" not in body

    def test_extra_body_merged(self):
        api = _make_api()
        config = GenerateConfig(
            max_tokens=100,
            extra_body={"custom_param": "value"},
        )
        body = api._build_request_body(config, [], None, "auto")
        assert body["custom_param"] == "value"


# -- Tool choice tests -------------------------------------------------------


class TestToolChoice:
    def test_tool_choice_auto(self) -> None:
        api = _make_api()
        body: dict[str, Any] = {}
        api._add_tool_choice(body, "auto")
        assert body["tool_choice"] == "auto"

    def test_tool_choice_none(self) -> None:
        api = _make_api()
        body: dict[str, Any] = {}
        api._add_tool_choice(body, "none")
        assert body["tool_choice"] == "none"

    def test_tool_choice_any(self) -> None:
        api = _make_api()
        body: dict[str, Any] = {}
        api._add_tool_choice(body, "any")
        assert body["tool_choice"] == "required"

    def test_tool_choice_specific_function(self) -> None:
        api = _make_api()
        body: dict[str, Any] = {}
        api._add_tool_choice(body, ToolFunction(name="my_tool"))
        assert body["tool_choice"] == {
            "type": "function",
            "function": {"name": "my_tool"},
        }


# -- Tools config tests ------------------------------------------------------


class TestToolsConfig:
    def test_no_tools(self):
        api = _make_api()
        assert api._prepare_tools_config([]) is None

    def test_tools_formatted(self):
        api = _make_api()
        tool = MagicMock(spec=ToolInfo)
        tool.name = "search"
        tool.description = "Search the web"
        tool.parameters = MagicMock()
        tool.parameters.model_dump.return_value = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
        }

        result = api._prepare_tools_config([tool])
        assert result is not None
        assert len(result) == 1
        assert result[0]["type"] == "function"
        assert result[0]["function"]["name"] == "search"
        assert result[0]["function"]["description"] == "Search the web"


# -- vLLM config tests -------------------------------------------------------


class TestPrepareVllmConfig:
    def test_no_change_for_user_message(self):
        api = _make_api()
        config = GenerateConfig(max_tokens=100)
        messages = [ChatMessageUser(content="hello")]
        result = api._prepare_vllm_config(messages, config)
        assert result is config  # same object, not modified

    def test_sets_continuation_for_assistant_message(self):
        api = _make_api()
        config = GenerateConfig(max_tokens=100)
        messages = [ChatMessageAssistant(content="partial")]
        result = api._prepare_vllm_config(messages, config)
        assert result is not config
        assert result.extra_body["add_generation_prompt"] is False
        assert result.extra_body["continue_final_message"] is True

    def test_empty_input(self):
        api = _make_api()
        config = GenerateConfig(max_tokens=100)
        result = api._prepare_vllm_config([], config)
        assert result is config


# -- Message processing tests ------------------------------------------------


class TestProcessChatMessage:
    @pytest.mark.anyio
    async def test_system_message(self):
        msg = ChatMessageSystem(content="You are helpful")
        result = await process_chat_message(msg)
        assert result == {"role": "system", "content": "You are helpful"}

    @pytest.mark.anyio
    async def test_user_message(self):
        msg = ChatMessageUser(content="Hello")
        result = await process_chat_message(msg)
        assert result == {"role": "user", "content": "Hello"}

    @pytest.mark.anyio
    async def test_assistant_message(self):
        msg = ChatMessageAssistant(content="Hi there")
        result = await process_chat_message(msg)
        assert result == {"role": "assistant", "content": "Hi there"}

    @pytest.mark.anyio
    async def test_tool_message(self):
        msg = ChatMessageTool(content="result", tool_call_id="call_123")
        result = await process_chat_message(msg)
        assert result["role"] == "tool"
        assert result["tool_call_id"] == "call_123"
        assert result["content"] == "result"


# -- Process content tests ---------------------------------------------------


class TestProcessContent:
    @pytest.mark.anyio
    async def test_string_passthrough(self):
        result = await process_content("hello")
        assert result == "hello"

    @pytest.mark.anyio
    async def test_single_text_returns_string(self):
        from inspect_ai._util.content import ContentText

        result = await process_content([ContentText(text="hello")])
        assert result == "hello"


# -- Collapse messages tests -------------------------------------------------


class TestCollapseConsecutiveMessages:
    def test_empty(self):
        assert collapse_consecutive_messages([], True, True) == []

    def test_no_collapse_different_roles(self):
        msgs = [
            ChatMessageUser(content="a"),
            ChatMessageAssistant(content="b"),
        ]
        result = collapse_consecutive_messages(msgs, True, True)
        assert len(result) == 2

    def test_collapse_user_messages(self):
        msgs = [
            ChatMessageUser(content="a"),
            ChatMessageUser(content="b"),
        ]
        result = collapse_consecutive_messages(msgs, True, False)
        assert len(result) == 1

    def test_no_collapse_when_disabled(self):
        msgs = [
            ChatMessageUser(content="a"),
            ChatMessageUser(content="b"),
        ]
        result = collapse_consecutive_messages(msgs, False, False)
        assert len(result) == 2

    def test_collapse_assistant_messages(self):
        msgs = [
            ChatMessageAssistant(content="a"),
            ChatMessageAssistant(content="b"),
        ]
        result = collapse_consecutive_messages(msgs, False, True)
        assert len(result) == 1


# -- model_output_from_response tests ----------------------------------------


class TestModelOutputFromResponse:
    def test_valid_openai_response(self):
        output = model_output_from_response(OPENAI_RESPONSE, [])
        assert output.completion == "Hello world"

    def test_stop_reason(self):
        output = model_output_from_response(OPENAI_RESPONSE, [])
        assert output.stop_reason == "stop"

    def test_usage_populated(self):
        output = model_output_from_response(OPENAI_RESPONSE, [])
        assert output.usage is not None
        assert output.usage.input_tokens == 10
        assert output.usage.output_tokens == 5
        assert output.usage.total_tokens == 15


# -- End-to-end generate (mocked) -------------------------------------------


class TestGenerate:
    @pytest.mark.anyio
    async def test_generate_non_streaming(self):
        api = _make_api()

        # Mock the async context manager client
        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)

        model_output, model_call = result
        assert model_output.completion == "Hello world"
        mock_client.invoke_endpoint.assert_called_once()

        # Verify the request body structure
        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert sent_body["max_tokens"] == 100
        assert sent_body["temperature"] == 0
        assert sent_body["stream"] is False


# -- Completion mode (CPT) tests ---------------------------------------------

COMPLETION_RESPONSE = {
    "id": "cmpl-abc123",
    "object": "text_completion",
    "created": 1700000000,
    "model": "default",
    "choices": [
        {
            "index": 0,
            "text": "The answer is 42",
            "finish_reason": "stop",
        }
    ],
    "usage": {
        "prompt_tokens": 8,
        "completion_tokens": 5,
        "total_tokens": 13,
    },
}

COMPLETION_RESPONSE_WITH_LOGPROBS = {
    "id": "cmpl-abc123",
    "object": "text_completion",
    "created": 1700000000,
    "model": "default",
    "choices": [
        {
            "index": 0,
            "text": "The answer",
            "finish_reason": "stop",
            "logprobs": {
                "tokens": ["The", " answer"],
                "token_logprobs": [-0.5, -1.2],
                "top_logprobs": [
                    {"The": -0.5, "A": -1.0, "An": -2.0},
                    {" answer": -1.2, " result": -1.5, " value": -2.5},
                ],
            },
        }
    ],
    "usage": {
        "prompt_tokens": 8,
        "completion_tokens": 2,
        "total_tokens": 10,
    },
}


class TestCompletionModeInit:
    def test_completion_mode_default_false(self):
        api = _make_api()
        assert api.completion_mode is False

    def test_completion_mode_bool(self):
        api = _make_api(completion_mode=True)
        assert api.completion_mode is True

    def test_completion_mode_string_true(self):
        api = _make_api(completion_mode="True")
        assert api.completion_mode is True

    def test_completion_mode_string_false(self):
        api = _make_api(completion_mode="false")
        assert api.completion_mode is False

    def test_prompt_logprobs(self):
        api = _make_api(prompt_logprobs=1)
        assert api.prompt_logprobs == 1

    def test_prompt_logprobs_string_coercion(self):
        api = _make_api(prompt_logprobs="3")
        assert api.prompt_logprobs == 3
        assert isinstance(api.prompt_logprobs, int)

    def test_prompt_logprobs_default_none(self):
        api = _make_api()
        assert api.prompt_logprobs is None


class TestGenerateCompletion:
    def _mock_client(
        self, response_dict: dict[str, Any]
    ) -> tuple[AsyncMock, AsyncMock]:
        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(response_dict).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        return mock_ctx, mock_client

    @pytest.mark.anyio
    async def test_completion_mode_routes_to_generate_completion(self):
        api = _make_api(completion_mode=True)
        mock_ctx, mock_client = self._mock_client(COMPLETION_RESPONSE)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="What is the meaning of life?")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, model_call = result

        assert model_output.completion == "The answer is 42"

        # Verify it sent a prompt (completions format), not messages (chat format)
        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert "prompt" in sent_body
        assert "messages" not in sent_body
        assert sent_body["stream"] is False

    @pytest.mark.anyio
    async def test_completion_prompt_built_from_messages(self):
        api = _make_api(completion_mode=True)
        mock_ctx, mock_client = self._mock_client(COMPLETION_RESPONSE)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [
            ChatMessageSystem(content="You are helpful"),
            ChatMessageUser(content="Hello"),
            ChatMessageAssistant(content="Hi"),
            ChatMessageUser(content="Bye"),
        ]
        config = GenerateConfig(max_tokens=50, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert sent_body["prompt"] == "You are helpful\nHello\nHi\nBye"

    @pytest.mark.anyio
    async def test_completion_with_logprobs(self):
        api = _make_api(completion_mode=True)
        mock_ctx, mock_client = self._mock_client(COMPLETION_RESPONSE_WITH_LOGPROBS)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(
            max_tokens=100, temperature=0, logprobs=True, top_logprobs=3
        )

        result = await api.generate(messages, [], "auto", config)
        model_output, _ = result

        # Verify logprobs were parsed
        assert model_output.choices[0].logprobs is not None
        content_lps = model_output.choices[0].logprobs.content
        assert len(content_lps) == 2
        assert content_lps[0].token == "The"
        assert content_lps[0].logprob == -0.5
        assert content_lps[1].token == " answer"
        assert content_lps[1].logprob == -1.2

        # Verify top_logprobs
        assert content_lps[0].top_logprobs is not None
        assert len(content_lps[0].top_logprobs) == 3

        # Verify request body included logprobs param
        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert sent_body["logprobs"] == 3

    @pytest.mark.anyio
    async def test_completion_without_logprobs(self):
        api = _make_api(completion_mode=True)
        mock_ctx, mock_client = self._mock_client(COMPLETION_RESPONSE)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, _ = result

        assert model_output.choices[0].logprobs is None

        # Verify request body did NOT include logprobs param
        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert "logprobs" not in sent_body

    @pytest.mark.anyio
    async def test_completion_logprobs_requires_both_flags(self):
        """logprobs=True without top_logprobs should not send logprobs param."""
        api = _make_api(completion_mode=True)
        mock_ctx, mock_client = self._mock_client(COMPLETION_RESPONSE)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0, logprobs=True)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert "logprobs" not in sent_body

    @pytest.mark.anyio
    async def test_completion_with_prompt_logprobs(self):
        api = _make_api(completion_mode=True, prompt_logprobs=1)
        mock_ctx, mock_client = self._mock_client(COMPLETION_RESPONSE)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert sent_body["prompt_logprobs"] == 1

    @pytest.mark.anyio
    async def test_completion_with_optional_params(self):
        api = _make_api(completion_mode=True)
        mock_ctx, mock_client = self._mock_client(COMPLETION_RESPONSE)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(
            max_tokens=100, temperature=0, top_k=50, stop_seqs=["END"]
        )

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert sent_body["top_k"] == 50
        assert sent_body["stop"] == ["END"]

    @pytest.mark.anyio
    async def test_non_completion_mode_uses_chat(self):
        """Verify that without completion_mode, generate uses chat format."""
        api = _make_api()  # completion_mode defaults to False
        mock_ctx, mock_client = self._mock_client(OPENAI_RESPONSE)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, _ = result

        call_args = mock_client.invoke_endpoint.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert "messages" in sent_body
        assert "prompt" not in sent_body


# -- Streaming metadata tracking tests ---------------------------------------


class TestStreamingMetadataTracking:
    @pytest.mark.anyio
    async def test_streaming_tracks_metadata_across_chunks(self):
        """Verify that id, model, usage, and finish_reason are tracked.

        Tracked incrementally across chunks, not just from the last chunk.
        """
        api = _make_api(stream=True)

        # Simulate vLLM streaming: stop chunk arrives before usage chunk
        chunks = [
            # Content chunk
            {
                "id": "chatcmpl-123",
                "created": 1700000000,
                "model": "my-model",
                "choices": [
                    {"index": 0, "delta": {"content": "Hello"}, "finish_reason": None}
                ],
            },
            # Stop chunk (finish_reason set, but no usage yet)
            {
                "id": "chatcmpl-123",
                "created": 1700000000,
                "model": "my-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
            # Usage chunk (arrives last, no choices)
            {
                "id": "chatcmpl-123",
                "created": 1700000000,
                "model": "my-model",
                "choices": [],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 1,
                    "total_tokens": 11,
                },
            },
        ]

        # Build mock streaming response (newline-delimited SSE)
        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_response = {"Body": mock_event_stream()}
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value=mock_response
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hi")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, model_call = result

        assert model_output.completion == "Hello"
        assert model_output.stop_reason == "stop"
        assert model_output.usage is not None
        assert model_output.usage.input_tokens == 10
        assert model_output.usage.output_tokens == 1

    @pytest.mark.anyio
    async def test_streaming_finish_reason_from_middle_chunk(self):
        """finish_reason in a non-last chunk should still be captured."""
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-456",
                "created": 1700000001,
                "model": "my-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "World"},
                        "finish_reason": "length",
                    }
                ],
            },
            # Final chunk with usage only
            {
                "id": "chatcmpl-456",
                "created": 1700000001,
                "model": "my-model",
                "choices": [],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "total_tokens": 6,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hi")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, _ = result

        assert model_output.completion == "World"
        assert model_output.stop_reason == "max_tokens"


# -- InferenceComponentName tests --------------------------------------------


class TestInferenceComponentName:
    def test_default_none(self):
        api = _make_api()
        assert api.inference_component_name is None

    def test_set_from_model_args(self):
        api = _make_api(inference_component_name="my-ic")
        assert api.inference_component_name == "my-ic"

    @pytest.mark.anyio
    async def test_non_streaming_passes_inference_component_name(self):
        api = _make_api(inference_component_name="my-ic")

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        assert call_args.kwargs["InferenceComponentName"] == "my-ic"

    @pytest.mark.anyio
    async def test_non_streaming_omits_when_none(self):
        api = _make_api()

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        assert "InferenceComponentName" not in call_args.kwargs

    @pytest.mark.anyio
    async def test_streaming_passes_inference_component_name(self):
        api = _make_api(stream=True, inference_component_name="my-ic")

        chunks = [
            {
                "id": "chatcmpl-123",
                "created": 1700000000,
                "model": "my-model",
                "choices": [
                    {"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop"}
                ],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "total_tokens": 6,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint_with_response_stream.call_args
        assert call_args.kwargs["InferenceComponentName"] == "my-ic"

    @pytest.mark.anyio
    async def test_streaming_omits_when_none(self):
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-123",
                "created": 1700000000,
                "model": "my-model",
                "choices": [
                    {"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop"}
                ],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 1,
                    "total_tokens": 6,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint_with_response_stream.call_args
        assert "InferenceComponentName" not in call_args.kwargs


# -- Perplexity / prompt_logprobs tests --------------------------------------

OPENAI_RESPONSE_WITH_PROMPT_LOGPROBS = {
    "id": "chatcmpl-abc123",
    "object": "chat.completion",
    "created": 1700000000,
    "model": "default",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Hello"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    "prompt_logprobs": [
        None,
        {"101": {"decoded_token": "is", "logprob": -0.5, "rank": 1}},
        {"102": {"decoded_token": "2", "logprob": -1.2, "rank": 1}},
    ],
}

COMPLETION_RESPONSE_WITH_PROMPT_LOGPROBS = {
    "id": "cmpl-abc123",
    "object": "text_completion",
    "created": 1700000000,
    "model": "default",
    "choices": [
        {
            "index": 0,
            "text": "World",
            "finish_reason": "stop",
            "prompt_logprobs": [
                None,
                {"101": {"decoded_token": "is", "logprob": -0.4, "rank": 1}},
                {"102": {"decoded_token": "great", "logprob": -0.9, "rank": 1}},
            ],
        }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}


class TestPromptLogprobsInSagemakerChatMode:
    """Test that prompt_logprobs flows through the SageMaker chat mode pipeline."""

    @pytest.mark.anyio
    async def test_prompt_logprobs_in_request_body(self):
        """prompt_logprobs from GenerateConfig appears in the request body."""
        api = _make_api()

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0, prompt_logprobs=1)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        request_body = json.loads(call_args.kwargs["Body"])
        assert request_body["prompt_logprobs"] == 1

    @pytest.mark.anyio
    async def test_prompt_logprobs_omitted_when_none(self):
        """prompt_logprobs is not in request body when not set."""
        api = _make_api()

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        request_body = json.loads(call_args.kwargs["Body"])
        assert "prompt_logprobs" not in request_body

    @pytest.mark.anyio
    async def test_prompt_logprobs_parsed_from_response(self):
        """prompt_logprobs from vLLM response are parsed into ChatCompletionChoice."""
        api = _make_api()

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE_WITH_PROMPT_LOGPROBS).encode(
                "utf-8"
            )
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0, prompt_logprobs=1)

        result = await api.generate(messages, [], "auto", config)
        model_output = result[0]

        assert len(model_output.choices) == 1
        choice = model_output.choices[0]
        assert choice.prompt_logprobs is not None
        assert len(choice.prompt_logprobs.content) == 2
        assert choice.prompt_logprobs.content[0].token == "is"
        assert choice.prompt_logprobs.content[0].logprob == -0.5
        assert choice.prompt_logprobs.content[1].token == "2"
        assert choice.prompt_logprobs.content[1].logprob == -1.2


# -- Streaming reasoning tests ------------------------------------------------


class TestStreamingReasoning:
    """Tests for streaming handler capturing reasoning tokens from thinking models."""

    @pytest.mark.anyio
    async def test_streaming_captures_reasoning_field(self):
        """Reasoning in delta.reasoning is captured and included in response."""
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-789",
                "created": 1700000000,
                "model": "qwen3-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning": "Let me think"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-789",
                "created": 1700000000,
                "model": "qwen3-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning": " about this"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-789",
                "created": 1700000000,
                "model": "qwen3-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "The answer is A"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-789",
                "created": 1700000000,
                "model": "qwen3-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
            {
                "id": "chatcmpl-789",
                "created": 1700000000,
                "model": "qwen3-model",
                "choices": [],
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 10,
                    "total_tokens": 30,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="What is the answer?")]
        config = GenerateConfig(max_tokens=1000, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, model_call = result

        assert model_output.completion == "The answer is A"
        # Verify reasoning was captured in the response for downstream parsing
        assert (
            model_call.response["choices"][0]["message"].get("reasoning_content")
            == "Let me think about this"
        )

    @pytest.mark.anyio
    async def test_streaming_captures_reasoning_content_field(self):
        """Reasoning in delta.reasoning_content is captured (OpenAI-compatible style)."""
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-rc",
                "created": 1700000000,
                "model": "thinking-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": None, "reasoning_content": "Thinking..."},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-rc",
                "created": 1700000000,
                "model": "thinking-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "Answer: B"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-rc",
                "created": 1700000000,
                "model": "thinking-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 15,
                    "completion_tokens": 8,
                    "total_tokens": 23,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="What is the answer?")]
        config = GenerateConfig(max_tokens=1000, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, model_call = result

        assert model_output.completion == "Answer: B"
        assert (
            model_call.response["choices"][0]["message"].get("reasoning_content")
            == "Thinking..."
        )

    @pytest.mark.anyio
    async def test_streaming_reasoning_only_no_content(self):
        """When model only produces reasoning (no content), content is empty but reasoning preserved."""
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-empty",
                "created": 1700000000,
                "model": "qwen3-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning": "Deep reasoning here..."},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-empty",
                "created": 1700000000,
                "model": "qwen3-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Think about this")]
        config = GenerateConfig(max_tokens=1000, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, model_call = result

        # Content is empty but reasoning is preserved
        assert model_output.completion == ""
        assert (
            model_call.response["choices"][0]["message"]["reasoning_content"]
            == "Deep reasoning here..."
        )

    @pytest.mark.anyio
    async def test_streaming_no_reasoning_field_when_absent(self):
        """When no reasoning is produced, reasoning_content is not in the response."""
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-normal",
                "created": 1700000000,
                "model": "normal-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "Just text"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 2,
                    "total_tokens": 7,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, model_call = result

        assert model_output.completion == "Just text"
        assert "reasoning_content" not in model_call.response["choices"][0]["message"]

    @pytest.mark.anyio
    async def test_streaming_zero_chunks_raises(self):
        """Zero data chunks should raise RuntimeError for retry."""
        api = _make_api(stream=True)

        async def mock_event_stream():
            # Only yields a non-data event (no PayloadPart)
            return
            yield  # make it an async generator

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        with pytest.raises(RuntimeError, match="No data chunks"):
            await api.generate(messages, [], "auto", config)

    @pytest.mark.anyio
    async def test_streaming_tool_calls_accumulated(self):
        """Streamed tool_call deltas are accumulated into complete tool calls."""
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-tc",
                "created": 1700000000,
                "model": "tool-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "search", "arguments": ""},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-tc",
                "created": 1700000000,
                "model": "tool-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": '{"query":'}}
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-tc",
                "created": 1700000000,
                "model": "tool-model",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "function": {"arguments": ' "hello"}'}}
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-tc",
                "created": 1700000000,
                "model": "tool-model",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Search for hello")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        _, model_call = result

        tool_calls = model_call.response["choices"][0]["message"].get("tool_calls")
        assert tool_calls is not None
        assert len(tool_calls) == 1
        assert tool_calls[0]["id"] == "call_1"
        assert tool_calls[0]["function"]["name"] == "search"
        assert tool_calls[0]["function"]["arguments"] == '{"query": "hello"}'

    @pytest.mark.anyio
    async def test_streaming_multibyte_split_across_chunks(self):
        """Multi-byte UTF-8 characters split across PayloadPart boundaries are handled."""
        api = _make_api(stream=True)

        # "δ" is U+03B4, encoded as 2 bytes: 0xCE 0xB4
        # We'll split a chunk containing "δE" across two PayloadParts
        full_line = 'data: {"id":"x","created":0,"model":"m","choices":[{"index":0,"delta":{"content":"δE"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}\n\n'
        raw_bytes = full_line.encode("utf-8")
        # Find the position of δ (0xCE 0xB4) and split between them
        delta_pos = raw_bytes.index(b"\xce\xb4")
        part1 = raw_bytes[: delta_pos + 1]  # includes 0xCE but not 0xB4
        part2 = raw_bytes[delta_pos + 1 :]  # starts with 0xB4

        async def mock_event_stream():
            yield {"PayloadPart": {"Bytes": part1}}
            yield {"PayloadPart": {"Bytes": part2}}

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hi")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        result = await api.generate(messages, [], "auto", config)
        model_output, _ = result

        assert model_output.completion == "δE"

    @staticmethod
    def _jsonlines_chunks() -> list[dict[str, Any]]:
        def chunk(
            delta: dict[str, str], finish_reason: str | None = None
        ) -> dict[str, Any]:
            return {
                "id": "chatcmpl-lmi",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": "lmi",
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": finish_reason}
                ],
            }

        return [
            chunk({"role": "assistant", "content": ""}),
            chunk({"reasoning": "17 * 23"}),
            chunk({"reasoning": " = 391"}),
            chunk({"content": "391"}),
            chunk({}, "stop"),
        ]

    async def _generate_from_payload(
        self, payload: bytes, part_size: int
    ) -> tuple[ModelOutput, ModelCall]:
        api = _make_api(stream=True)
        parts = [payload[i : i + part_size] for i in range(0, len(payload), part_size)]

        async def mock_event_stream():
            for part in parts:
                yield {"PayloadPart": {"Bytes": part}}

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        result = await api.generate(
            [ChatMessageUser(content="Hi")],
            [],
            "auto",
            GenerateConfig(max_tokens=100, temperature=0),
        )
        model_output, model_call = result
        return model_output, model_call

    @pytest.mark.anyio
    @pytest.mark.parametrize("part_size", [4096, 7], ids=["one-part", "7-byte-parts"])
    async def test_streaming_jsonlines_without_data_prefix(self, part_size: int):
        """application/jsonlines streams (one chunk object per line, no "data:") are parsed."""
        payload = "".join(
            json.dumps(c) + "\n" for c in self._jsonlines_chunks()
        ).encode()

        model_output, model_call = await self._generate_from_payload(payload, part_size)

        assert model_output.completion == "391"
        assert model_output.stop_reason == "stop"
        response: Any = model_call.response
        assert (
            response["choices"][0]["message"].get("reasoning_content")
            == "17 * 23 = 391"
        )

    @pytest.mark.anyio
    async def test_streaming_jsonlines_without_trailing_newline(self):
        """The last JSON line is parsed when the stream ends without a newline."""
        payload = "\n".join(json.dumps(c) for c in self._jsonlines_chunks()).encode()

        model_output, _ = await self._generate_from_payload(payload, 4096)

        assert model_output.completion == "391"
        assert model_output.stop_reason == "stop"

    @pytest.mark.anyio
    async def test_streaming_includes_stream_options(self):
        """stream_options.include_usage is set in the request body when streaming."""
        api = _make_api(stream=True)

        chunks = [
            {
                "id": "chatcmpl-opt",
                "created": 1700000000,
                "model": "m",
                "choices": [
                    {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
        ]

        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hi")]
        config = GenerateConfig(max_tokens=100, temperature=0)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint_with_response_stream.call_args
        sent_body = json.loads(call_args.kwargs["Body"])
        assert sent_body["stream"] is True
        assert sent_body["stream_options"] == {"include_usage": True}


class TestStreamObserver:
    """Streamed chunks are reported to the model layer's stream observer."""

    def _mock_streaming_client(self, api, chunks: list[dict[str, Any]]):
        async def mock_event_stream():
            for chunk in chunks:
                yield {
                    "PayloadPart": {
                        "Bytes": f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    }
                }

        mock_client = AsyncMock()
        mock_client.invoke_endpoint_with_response_stream = AsyncMock(
            return_value={"Body": mock_event_stream()}
        )
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)
        return mock_client

    @pytest.mark.anyio
    async def test_on_stream_auto_enables_streaming_and_reports_deltas(self):
        """Unset stream + on_stream streams and reports deltas by kind."""
        api = _make_api()  # stream unset ("auto")

        chunks = [
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "hmm"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "hel"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "bash",
                                        "arguments": '{"cmd": ',
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            },
            # continuation fragment: id/name arrive only on the first fragment
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": '"ls"}'},
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
            },
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 7,
                    "total_tokens": 10,
                },
            },
        ]
        mock_client = self._mock_streaming_client(api, chunks)

        events: list[Any] = []

        async def collect(event: Any) -> None:
            events.append(event)

        observer = ModelStreamObserver("sagemaker/test", collect)
        with model_stream_observer(observer):
            result = await api.generate(
                [ChatMessageUser(content="Hi")],
                [],
                "auto",
                GenerateConfig(max_tokens=100, temperature=0),
            )

        # on_stream alone enabled streaming
        mock_client.invoke_endpoint_with_response_stream.assert_called_once()
        model_output, _ = result
        assert model_output.completion == "hel"

        assert [type(e) for e in events] == [
            StreamReasoningEvent,
            StreamTextEvent,
            StreamToolCallEvent,
            StreamToolCallEvent,
        ]
        assert events[0].reasoning == "hmm"
        assert events[1].text == "hel"
        assert events[2].id == "call_1"
        assert events[2].function == "bash"
        assert events[2].arguments == '{"cmd": '
        # the continuation fragment is attributed to its call (id/name are
        # remembered from the first fragment)
        assert events[3].id == "call_1"
        assert events[3].function == "bash"
        assert events[3].arguments == '"ls"}'
        # the usage chunk reported cumulative output tokens
        assert observer._tokens_current == 7

    @pytest.mark.anyio
    async def test_stream_gated_without_on_stream(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Without an on_stream consumer only usage/heartbeat progress runs.

        Explicit stream=true callers stream without asking for stream events,
        so delta construction (on_stream support code) must not run for them.
        """
        import inspect_ai.model._providers.sagemaker as sagemaker_module

        async def fail(delta: Any) -> None:
            raise AssertionError("delta reported without an on_stream consumer")

        monkeypatch.setattr(sagemaker_module, "report_model_stream_delta", fail)

        api = _make_api(stream=True)
        chunks = [
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "hel"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "lo"},
                        "finish_reason": "stop",
                    }
                ],
            },
            {
                "id": "chatcmpl-obs",
                "created": 1700000000,
                "model": "m",
                "choices": [],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 7,
                    "total_tokens": 10,
                },
            },
        ]
        mock_client = self._mock_streaming_client(api, chunks)

        observer = ModelStreamObserver("sagemaker/test", None)
        with model_stream_observer(observer):
            result = await api.generate(
                [ChatMessageUser(content="Hi")],
                [],
                "auto",
                GenerateConfig(max_tokens=100, temperature=0),
            )

        # response assembly and the usage progress channel are unaffected
        mock_client.invoke_endpoint_with_response_stream.assert_called_once()
        model_output, _ = result
        assert model_output.completion == "hello"
        assert observer._tokens_current == 7

    @pytest.mark.anyio
    async def test_explicit_stream_false_wins_over_on_stream(self):
        """An explicit stream=False opt-out wins over an on_stream callback."""
        api = _make_api(stream=False)

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        async def collect(event: Any) -> None:
            pass

        with model_stream_observer(ModelStreamObserver("sagemaker/test", collect)):
            await api.generate(
                [ChatMessageUser(content="Hi")],
                [],
                "auto",
                GenerateConfig(max_tokens=100, temperature=0),
            )

        mock_client.invoke_endpoint.assert_called_once()

    @pytest.mark.anyio
    async def test_auto_stream_disabled_for_lossy_configs(self):
        """Auto-streaming stays off when the parser would drop response data."""
        api = _make_api()  # stream unset ("auto")

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(OPENAI_RESPONSE).encode("utf-8")
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})
        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        async def collect(event: Any) -> None:
            pass

        with model_stream_observer(ModelStreamObserver("sagemaker/test", collect)):
            await api.generate(
                [ChatMessageUser(content="Hi")],
                [],
                "auto",
                GenerateConfig(max_tokens=100, temperature=0, num_choices=2),
            )

        # the streaming parser only reads the first choice, so num_choices > 1
        # must not auto-stream
        mock_client.invoke_endpoint.assert_called_once()


class TestCompletionModePromptLogprobs:
    @pytest.mark.anyio
    async def test_completion_mode_uses_config_prompt_logprobs(self):
        """config.prompt_logprobs is used when model_args prompt_logprobs is not set."""
        api = _make_api(completion_mode=True)

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(COMPLETION_RESPONSE_WITH_PROMPT_LOGPROBS).encode(
                "utf-8"
            )
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0, prompt_logprobs=1)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        request_body = json.loads(call_args.kwargs["Body"])
        assert request_body["prompt_logprobs"] == 1

    @pytest.mark.anyio
    async def test_completion_mode_model_args_takes_precedence(self):
        """model_args prompt_logprobs takes precedence over config."""
        api = _make_api(completion_mode=True, prompt_logprobs=5)

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(COMPLETION_RESPONSE_WITH_PROMPT_LOGPROBS).encode(
                "utf-8"
            )
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0, prompt_logprobs=1)

        await api.generate(messages, [], "auto", config)

        call_args = mock_client.invoke_endpoint.call_args
        request_body = json.loads(call_args.kwargs["Body"])
        assert request_body["prompt_logprobs"] == 5

    @pytest.mark.anyio
    async def test_completion_mode_parses_prompt_logprobs_from_response(self):
        """Prompt logprobs from completion response are parsed into ChatCompletionChoice."""
        api = _make_api(completion_mode=True)

        mock_client = AsyncMock()
        mock_body = AsyncMock()
        mock_body.read = AsyncMock(
            return_value=json.dumps(COMPLETION_RESPONSE_WITH_PROMPT_LOGPROBS).encode(
                "utf-8"
            )
        )
        mock_client.invoke_endpoint = AsyncMock(return_value={"Body": mock_body})

        mock_ctx = AsyncMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        api._create_client = MagicMock(return_value=mock_ctx)

        messages = [ChatMessageUser(content="Hello")]
        config = GenerateConfig(max_tokens=100, temperature=0, prompt_logprobs=1)

        result = await api.generate(messages, [], "auto", config)
        model_output = result[0]

        assert model_output.choices[0].prompt_logprobs is not None
        assert len(model_output.choices[0].prompt_logprobs.content) == 2
        assert model_output.choices[0].prompt_logprobs.content[0].token == "is"
        assert model_output.choices[0].prompt_logprobs.content[0].logprob == -0.4
        assert model_output.choices[0].prompt_logprobs.content[1].token == "great"
        assert model_output.choices[0].prompt_logprobs.content[1].logprob == -0.9


# -- Working time ------------------------------------------------------------


WORKING_TIME_COMPLETION_RESPONSE = {
    "choices": [{"text": "Hello world", "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}


@pytest.mark.parametrize(
    "model_args,response",
    [
        ({"stream": False}, OPENAI_RESPONSE),
        ({"stream": True}, OPENAI_RESPONSE),
        ({"completion_mode": True}, WORKING_TIME_COMPLETION_RESPONSE),
    ],
)
async def test_successful_request_is_working_time(
    model_args: dict[str, Any], response: dict[str, Any]
) -> None:
    """SageMaker reports no request time, so a successful call is all working time."""
    api = _make_api(**model_args)
    set_registry_info(api, RegistryInfo(type="modelapi", name="sagemaker"))

    @contextlib.asynccontextmanager
    async def client() -> AsyncIterator[Any]:
        yield MagicMock()

    async def invoke(client: Any, request_body: dict[str, Any]) -> bytes:
        await anyio.sleep(0.3)
        return json.dumps(response).encode()

    async def invoke_streaming(
        client: Any, request_body: dict[str, Any]
    ) -> tuple[bytes, dict[str, Any]]:
        await anyio.sleep(0.3)
        return b"", response

    init_sample_working_time(time.monotonic())
    with (
        patch.object(api, "_create_client", client),
        patch.object(api, "_invoke_endpoint", invoke),
        patch.object(api, "_invoke_endpoint_streaming", invoke_streaming),
    ):
        output = await Model(api, GenerateConfig()).generate("hi")

    assert output.completion == "Hello world"
    assert sample_waiting_time() < 0.05
    assert sample_working_time() >= 0.3
