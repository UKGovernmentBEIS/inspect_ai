"""Tests for Bedrock Converse / ConverseStream content-filter ValidationException handling."""

from __future__ import annotations

import json
import struct
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, cast

import pytest
from test_helpers.utils import skip_if_trio

from inspect_ai import Task, eval_async
from inspect_ai.dataset import Sample
from inspect_ai.event._model import ModelEvent
from inspect_ai.model import (
    GenerateConfig,
    ModelRefusalError,
    ModelUsage,
    StopDetails,
    get_model,
)
from inspect_ai.model._model import ModelGenerateError
from inspect_ai.model._providers.bedrock import (
    BedrockAPI,
    _bedrock_validation_error_output,
    bedrock_error_code,
)
from inspect_ai.scorer import includes

pytest.importorskip("aiobotocore")
pytest.importorskip("botocore")


def _event_stream_frame(headers: dict[str, str], payload: dict[str, Any]) -> bytes:
    """Encode one AWS event-stream message (all headers as strings)."""
    encoded_headers = b""
    for name, value in headers.items():
        name_bytes, value_bytes = name.encode(), value.encode()
        encoded_headers += (
            struct.pack("!B", len(name_bytes))
            + name_bytes
            + b"\x07"  # string header value type
            + struct.pack("!H", len(value_bytes))
            + value_bytes
        )
    body = json.dumps(payload).encode()
    prelude = struct.pack(
        "!II", 16 + len(encoded_headers) + len(body), len(encoded_headers)
    )
    message = prelude + struct.pack("!I", zlib.crc32(prelude)) + encoded_headers + body
    return message + struct.pack("!I", zlib.crc32(message))


def _event_frame(event_type: str, payload: dict[str, Any]) -> bytes:
    return _event_stream_frame(
        {
            ":message-type": "event",
            ":event-type": event_type,
            ":content-type": "application/json",
        },
        payload,
    )


def _exception_frame(exception_type: str, message: str) -> bytes:
    return _event_stream_frame(
        {
            ":message-type": "exception",
            ":exception-type": exception_type,
            ":content-type": "application/json",
        },
        {"message": message},
    )


_MESSAGE_START = _event_frame("messageStart", {"role": "assistant"})
_TEXT_DELTA = _event_frame(
    "contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "partial"}}
)
_METADATA = _event_frame(
    "metadata",
    {
        "usage": {
            "inputTokens": 12,
            "outputTokens": 4,
            "totalTokens": 20,
            "cacheReadInputTokens": 3,
            "cacheWriteInputTokens": 1,
        },
        "metrics": {"latencyMs": 15},
    },
)
_USAGE = ModelUsage(
    input_tokens=12,
    output_tokens=4,
    total_tokens=20,
    input_tokens_cache_read=3,
    input_tokens_cache_write=1,
)

_CLAUDE_OUTPUT_BLOCKED = "Output blocked by content filtering policy"
_CLAUDE_WRAPPED_BLOCKED = "The model returned the following errors: Output blocked by content filtering policy"
_CLAUDE_INPUT_BLOCKED = "Input blocked by content filtering policy"
_PLATFORM_REQUEST_BLOCKED = "This request has been blocked by our content filters."
_PLATFORM_OUTPUT_BLOCKED = "The generated content was blocked by our content filters."


@pytest.fixture
def bedrock_server(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Local HTTP endpoint emulating Bedrock Converse and ConverseStream wire responses."""
    responses: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if not responses:
                body = json.dumps({"message": "unexpected extra request"}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                self.close_connection = True
                return

            spec = responses.pop(0)
            status: int = spec["status"]
            body = spec["body"]
            content_type: str = spec.get("content_type", "application/json")
            error_type: str | None = spec.get("error_type")

            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Connection", "close")
            if error_type is not None:
                self.send_header("x-amzn-ErrorType", error_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, format: str, *args: Any) -> None:
            pass

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", responses
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _json_error(error_type: str, message: str, status: int = 400) -> dict[str, Any]:
    return {
        "status": status,
        "error_type": error_type,
        "content_type": "application/json",
        "body": json.dumps({"message": message}).encode(),
    }


def _event_stream_response(frames: list[bytes]) -> dict[str, Any]:
    return {
        "status": 200,
        "content_type": "application/vnd.amazon.eventstream",
        "body": b"".join(frames),
    }


@skip_if_trio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "message",
    [
        _CLAUDE_OUTPUT_BLOCKED,
        _CLAUDE_WRAPPED_BLOCKED,
        _CLAUDE_INPUT_BLOCKED,
        _PLATFORM_REQUEST_BLOCKED,
        _PLATFORM_OUTPUT_BLOCKED,
    ],
)
async def test_bedrock_content_filter_validation_error_messages(
    bedrock_server: tuple[str, list[dict[str, Any]]],
    message: str,
    streaming: bool,
) -> None:
    """Content-filter ValidationExceptions become content_filter outputs in both modes."""
    base_url, responses = bedrock_server
    responses.append(_json_error("ValidationException", message))

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=streaming,
        memoize=False,
    ) as model:
        output = await model.generate("hello")

    assert responses == []
    assert output.stop_reason == "content_filter"
    assert output.completion == message
    assert output.choices[0].stop_details == StopDetails(
        type="refusal", explanation=message
    )
    assert output._rejection is True
    assert output.usage is None


@skip_if_trio
@pytest.mark.parametrize(
    ("frames", "expected_message", "rejection", "usage"),
    [
        # pre-output error frame is a rejection
        (
            [_exception_frame("validationException", _CLAUDE_OUTPUT_BLOCKED)],
            _CLAUDE_OUTPUT_BLOCKED,
            True,
            None,
        ),
        # messageStart alone is not output
        (
            [
                _MESSAGE_START,
                _exception_frame("validationException", _CLAUDE_OUTPUT_BLOCKED),
            ],
            _CLAUDE_OUTPUT_BLOCKED,
            True,
            None,
        ),
        # mid-stream block after partial text is not a pre-output rejection
        (
            [
                _MESSAGE_START,
                _TEXT_DELTA,
                _exception_frame("validationException", _CLAUDE_OUTPUT_BLOCKED),
            ],
            _CLAUDE_OUTPUT_BLOCKED,
            False,
            None,
        ),
        # mid-stream block after usage carries that reported usage
        (
            [
                _MESSAGE_START,
                _TEXT_DELTA,
                _METADATA,
                _exception_frame("validationException", _PLATFORM_OUTPUT_BLOCKED),
            ],
            _PLATFORM_OUTPUT_BLOCKED,
            False,
            _USAGE,
        ),
    ],
)
async def test_bedrock_content_filter_midstream_event_stream_error(
    bedrock_server: tuple[str, list[dict[str, Any]]],
    frames: list[bytes],
    expected_message: str,
    rejection: bool,
    usage: ModelUsage | None,
) -> None:
    """Mid-stream validationException content blocks settle output, usage, and rejection."""
    base_url, responses = bedrock_server
    responses.append(_event_stream_response(frames))

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=True,
        memoize=False,
    ) as model:
        output = await model.generate("hello")

    assert responses == []
    assert output.stop_reason == "content_filter"
    assert output.completion == expected_message
    assert output._rejection is rejection
    assert output.usage == usage
    assert output.choices[0].stop_details == StopDetails(
        type="refusal", explanation=expected_message
    )


@skip_if_trio
async def test_bedrock_content_filter_midstream_keeps_router_model(
    bedrock_server: tuple[str, list[dict[str, Any]]],
) -> None:
    """A mid-stream content block attributes reported usage to the prompt router's model."""
    invoked = "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-haiku-4-5-20251001-v1:0"
    router_metadata = _event_frame(
        "metadata",
        {
            "usage": {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12},
            "trace": {"promptRouter": {"invokedModelId": invoked}},
        },
    )
    base_url, responses = bedrock_server
    responses.append(
        _event_stream_response(
            [
                _MESSAGE_START,
                _TEXT_DELTA,
                router_metadata,
                _exception_frame("validationException", _CLAUDE_OUTPUT_BLOCKED),
            ]
        )
    )

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=True,
        memoize=False,
    ) as model:
        output = await model.generate("hello")
        assert isinstance(model.api, BedrockAPI)
        served = model.api.served_model_usage(output)

    assert responses == []
    assert output.stop_reason == "content_filter"
    assert output.completion == _CLAUDE_OUTPUT_BLOCKED
    assert output._rejection is False
    assert output.model == invoked
    assert output.message.model == invoked
    assert output.usage is not None and output.usage.total_tokens == 12
    assert served is not None
    assert served[0].model == "anthropic/claude-haiku-4-5-20251001"
    assert served[0].usage.total_tokens == 12


@skip_if_trio
@pytest.mark.parametrize(
    ("streaming", "response_spec", "expected_message"),
    [
        (
            False,
            _json_error("ValidationException", _CLAUDE_OUTPUT_BLOCKED),
            _CLAUDE_OUTPUT_BLOCKED,
        ),
        (
            True,
            _event_stream_response(
                [
                    _MESSAGE_START,
                    _TEXT_DELTA,
                    _METADATA,
                    _exception_frame("validationException", _CLAUDE_OUTPUT_BLOCKED),
                ]
            ),
            _CLAUDE_OUTPUT_BLOCKED,
        ),
    ],
)
async def test_bedrock_content_filter_scorable_in_eval(
    bedrock_server: tuple[str, list[dict[str, Any]]],
    tmp_path: Path,
    streaming: bool,
    response_spec: dict[str, Any],
    expected_message: str,
) -> None:
    """A content-filtered Bedrock sample completes and is scored rather than failing the eval."""
    base_url, responses = bedrock_server
    responses.append(response_spec)

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=streaming,
        memoize=False,
    ) as model:
        logs = await eval_async(
            Task(
                dataset=[Sample(input="hello", target="content filtering policy")],
                scorer=includes(),
            ),
            model=model,
            max_retries=1,
            log_dir=str(tmp_path),
        )

    assert responses == []
    assert logs[0].status == "success"
    assert logs[0].samples is not None
    sample = logs[0].samples[0]
    assert sample.error is None
    assert sample.output.stop_reason == "content_filter"
    assert sample.output.completion == expected_message
    assert sample.output.choices[0].stop_details == StopDetails(
        type="refusal", explanation=expected_message
    )
    assert sample.scores is not None and sample.scores["includes"].value == "C"

    event = next(e for e in sample.events if isinstance(e, ModelEvent))
    assert event.error is None
    assert event.call is not None and event.call.error is True
    assert isinstance(event.call.response, dict)
    error_detail = event.call.response["Error"]
    assert isinstance(error_detail, dict)
    assert error_detail["Message"] == expected_message


@skip_if_trio
@pytest.mark.parametrize("streaming", [False, True])
async def test_bedrock_content_filter_triggers_fail_on_refusal(
    bedrock_server: tuple[str, list[dict[str, Any]]],
    streaming: bool,
) -> None:
    """fail_on_refusal raises ModelRefusalError with stop_details on converted blocks."""
    base_url, responses = bedrock_server
    responses.append(_json_error("ValidationException", _CLAUDE_OUTPUT_BLOCKED))

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=streaming,
        memoize=False,
    ) as model:
        with pytest.raises(ModelRefusalError) as exc_info:
            await model.generate("hello", config=GenerateConfig(fail_on_refusal=True))

    assert responses == []
    assert exc_info.value.output.stop_reason == "content_filter"
    assert exc_info.value.output.completion == _CLAUDE_OUTPUT_BLOCKED
    assert exc_info.value.output.choices[0].stop_details == StopDetails(
        type="refusal", explanation=_CLAUDE_OUTPUT_BLOCKED
    )


@skip_if_trio
@pytest.mark.parametrize(
    ("streaming", "response_spec", "expected_message"),
    [
        (
            False,
            _json_error(
                "ValidationException", "The provided model identifier is invalid."
            ),
            "The provided model identifier is invalid.",
        ),
        (
            False,
            _json_error(
                "ValidationException",
                "Malformed input request: #/guardrailConfig/contentPolicyConfig: invalid content filter strength",
            ),
            "Malformed input request: #/guardrailConfig/contentPolicyConfig: invalid content filter strength",
        ),
        (
            True,
            _event_stream_response(
                [
                    _exception_frame(
                        "validationException",
                        "Malformed input request: #/guardrailConfig/contentPolicyConfig: invalid content filter strength",
                    )
                ]
            ),
            "Malformed input request: #/guardrailConfig/contentPolicyConfig: invalid content filter strength",
        ),
    ],
)
async def test_bedrock_unrelated_validation_errors_still_raise(
    bedrock_server: tuple[str, list[dict[str, Any]]],
    streaming: bool,
    response_spec: dict[str, Any],
    expected_message: str,
) -> None:
    """Ordinary ValidationExceptions (including config errors mentioning content filter) still raise."""
    from botocore.exceptions import ClientError

    base_url, responses = bedrock_server
    responses.append(response_spec)

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=streaming,
        memoize=False,
    ) as model:
        with pytest.raises(ModelGenerateError) as exc_info:
            await model.generate("hello")

    assert responses == []
    assert isinstance(exc_info.value.__cause__, ClientError)
    assert bedrock_error_code(exc_info.value.__cause__) == "ValidationException"
    assert expected_message in str(exc_info.value.__cause__)


@skip_if_trio
@pytest.mark.parametrize(
    ("streaming", "response_spec", "expected_code"),
    [
        (
            False,
            _json_error("AccessDeniedException", _CLAUDE_OUTPUT_BLOCKED, status=403),
            "AccessDeniedException",
        ),
        (
            False,
            _json_error("InternalServerException", _CLAUDE_OUTPUT_BLOCKED, status=500),
            "InternalServerException",
        ),
        (
            True,
            _event_stream_response(
                [_exception_frame("internalServerException", _CLAUDE_OUTPUT_BLOCKED)]
            ),
            "InternalServerException",
        ),
    ],
)
async def test_bedrock_non_validation_errors_not_converted(
    bedrock_server: tuple[str, list[dict[str, Any]]],
    streaming: bool,
    response_spec: dict[str, Any],
    expected_code: str,
) -> None:
    """Only ValidationException is converted; other error codes still raise."""
    from botocore.exceptions import ClientError

    base_url, responses = bedrock_server
    responses.append(response_spec)

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=streaming,
        memoize=False,
    ) as model:
        with pytest.raises(ClientError) as exc_info:
            await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert responses == []
    assert bedrock_error_code(exc_info.value) == expected_code


@skip_if_trio
async def test_bedrock_model_length_validation_unchanged(
    bedrock_server: tuple[str, list[dict[str, Any]]],
) -> None:
    """Context-length ValidationExceptions keep stop_reason='model_length' and no stop_details."""
    base_url, responses = bedrock_server
    responses.append(_json_error("ValidationException", "Input is too long"))

    async with get_model(
        "bedrock/anthropic.claude-sonnet-4-6-20260101-v1:0",
        base_url=base_url,
        streaming=False,
        memoize=False,
    ) as model:
        output = await model.generate("hello")

    assert responses == []
    assert output.stop_reason == "model_length"
    assert output.choices[0].stop_details is None
    assert output._rejection is True


def test_bedrock_validation_error_helper_edge_cases() -> None:
    """Unit coverage for case/whitespace handling, malformed Error payloads, and non-validation codes."""
    from botocore.exceptions import ClientError

    # uppercase + surrounding whitespace still matches and trims content/explanation
    ex = ClientError(
        {
            "Error": {
                "Code": "ValidationException",
                "Message": "  OUTPUT BLOCKED BY CONTENT FILTERING POLICY  ",
            }
        },
        "Converse",
    )
    output = _bedrock_validation_error_output("anthropic.claude-sonnet-4-6", ex)
    assert output is not None
    assert output.stop_reason == "content_filter"
    assert output.completion == "OUTPUT BLOCKED BY CONTENT FILTERING POLICY"
    assert output.choices[0].stop_details == StopDetails(
        type="refusal", explanation="OUTPUT BLOCKED BY CONTENT FILTERING POLICY"
    )

    # missing or non-dict Error payloads return None instead of raising KeyError/AttributeError
    missing_msg = ClientError({"Error": {"Code": "ValidationException"}}, "Converse")
    assert (
        _bedrock_validation_error_output("anthropic.claude-sonnet-4-6", missing_msg)
        is None
    )

    none_error = ClientError({}, "Converse")
    none_error.response = cast(Any, {"Error": None})
    assert bedrock_error_code(none_error) == ""
    assert (
        _bedrock_validation_error_output("anthropic.claude-sonnet-4-6", none_error)
        is None
    )

    # helper itself rejects non-ValidationException error codes even with a matching message
    wrong_code = ClientError(
        {
            "Error": {
                "Code": "InternalServerException",
                "Message": _CLAUDE_OUTPUT_BLOCKED,
            }
        },
        "Converse",
    )
    assert (
        _bedrock_validation_error_output("anthropic.claude-sonnet-4-6", wrong_code)
        is None
    )
