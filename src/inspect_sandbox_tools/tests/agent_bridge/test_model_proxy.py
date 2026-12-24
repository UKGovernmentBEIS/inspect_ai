"""Tests for async HTTP server."""

import asyncio
import errno
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, AsyncIterator

import httpx2
import pytest
from aiohttp import ClientSession
from anthropic import APIStatusError, AsyncAnthropic
from anthropic.types import ToolParam
from google import genai
from inspect_sandbox_tools._agent_bridge import proxy as proxy_module
from inspect_sandbox_tools._agent_bridge.proxy import (
    PROVIDER_ERROR_KEY,
    AsyncHTTPServer,
    model_proxy_server,
)
from openai import AsyncOpenAI, RateLimitError
from openai.types.responses import (
    FunctionToolParam,
    ResponseOutputText,
)


@pytest.fixture
async def http_server() -> AsyncGenerator[tuple[AsyncHTTPServer, str], None]:
    """Fixture to create and start an HTTP server for testing."""
    server = AsyncHTTPServer(host="127.0.0.1", port=0)  # port=0 for auto-selection

    async def start_server() -> None:
        # Override the start method to not call serve_forever
        server.server = await asyncio.start_server(
            server._handle_client, server.host, server.port
        )
        # Get the actual port that was assigned
        server.port = server.server.sockets[0].getsockname()[1]

    await start_server()
    base_url = f"http://{server.host}:{server.port}"

    try:
        yield server, base_url
    finally:
        # Clean up
        if server.server:
            server.server.close()
            await server.server.wait_closed()


@pytest.mark.asyncio
async def test_model_proxy_get_request(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test GET request handling."""
    server, base_url = http_server

    # Register a GET handler
    @server.route("/test", method="GET")
    async def test_model_proxy_handler(_request: dict[str, Any]) -> dict[str, Any]:
        return {"status": 200, "body": {"message": "GET successful", "method": "GET"}}

    # Make request
    async with ClientSession() as session:
        async with session.get(f"{base_url}/test") as response:
            assert response.status == 200
            data = await response.json()
            assert data["message"] == "GET successful"
            assert data["method"] == "GET"


@pytest.mark.asyncio
async def test_model_proxy_post_request(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test POST request handling."""
    server, base_url = http_server

    # Register a POST handler
    @server.route("/echo", method="POST")
    async def echo_handler(request: dict[str, Any]) -> dict[str, Any]:
        # New server provides json, text, or raw_body instead of body
        return {"status": 200, "body": {"echo": request.get("json"), "method": "POST"}}

    # Make request
    test_data = {"test": "data", "number": 42}
    async with ClientSession() as session:
        async with session.post(f"{base_url}/echo", json=test_data) as response:
            assert response.status == 200
            data = await response.json()
            assert data["echo"] == test_data
            assert data["method"] == "POST"


@pytest.mark.asyncio
async def test_model_proxy_openai_chat_completions(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI-compatible chat completions endpoint."""
    server, base_url = http_server

    # Register OpenAI chat completions handler
    @server.route("/v1/chat/completions", method="POST")
    async def chat_completions(request: dict[str, Any]) -> dict[str, Any]:
        # New server provides json instead of body
        json_body = request.get("json", {})
        messages = json_body.get("messages", [])
        model = json_body.get("model", "gpt-3.5-turbo")

        # Simple echo response
        response_content = "Test response"
        if messages:
            last_message = messages[-1].get("content", "")
            response_content = f"Echo: {last_message}"

        return {
            "status": 200,
            "body": {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1234567890,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": response_content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        }

    # Make request
    request_data = {
        "model": "gpt-3.5-turbo",
        "messages": [{"role": "user", "content": "Hello, AI!"}],
    }

    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/v1/chat/completions", json=request_data
        ) as response:
            assert response.status == 200
            data = await response.json()
            assert data["object"] == "chat.completion"
            assert data["model"] == "gpt-3.5-turbo"
            assert len(data["choices"]) == 1
            assert data["choices"][0]["message"]["content"] == "Echo: Hello, AI!"


@pytest.mark.asyncio
async def test_model_proxy_openai_models_list(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI-compatible models list endpoint."""
    server, base_url = http_server

    # Register models list handler
    @server.route("/v1/models", method="GET")
    async def list_models(_request: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": 200,
            "body": {
                "object": "list",
                "data": [
                    {
                        "id": "gpt-3.5-turbo",
                        "object": "model",
                        "created": 1677610602,
                        "owned_by": "openai",
                    },
                    {
                        "id": "gpt-4",
                        "object": "model",
                        "created": 1687882411,
                        "owned_by": "openai",
                    },
                ],
            },
        }

    # Make request
    async with ClientSession() as session:
        async with session.get(f"{base_url}/v1/models") as response:
            assert response.status == 200
            data = await response.json()
            assert data["object"] == "list"
            assert len(data["data"]) == 2
            assert data["data"][0]["id"] == "gpt-3.5-turbo"


@pytest.mark.asyncio
async def test_model_proxy_404_not_found(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test 404 response for unregistered paths."""
    _server, base_url = http_server

    async with ClientSession() as session:
        async with session.get(f"{base_url}/nonexistent") as response:
            assert response.status == 404
            data = await response.json()
            assert "error" in data
            assert data["error"]["code"] == 404
            assert data["error"]["type"] == "not_found"


@pytest.mark.asyncio
async def test_model_proxy_add_route_programmatically(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test adding routes programmatically instead of with decorator."""
    server, base_url = http_server

    # Define handler function
    async def custom_handler(_request: dict[str, Any]) -> dict[str, Any]:
        return {"status": 200, "body": {"message": "Programmatically added"}}

    # Add route programmatically
    server.add_route("/custom", custom_handler, method="GET")

    # Make request
    async with ClientSession() as session:
        async with session.get(f"{base_url}/custom") as response:
            assert response.status == 200
            data = await response.json()
            assert data["message"] == "Programmatically added"


@pytest.mark.asyncio
async def test_model_proxy_request_headers_and_body(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test that headers and body are properly parsed and passed to handlers."""
    server, base_url = http_server

    received_request = {}

    @server.route("/inspect", method="POST")
    async def inspect_handler(request: dict[str, Any]) -> dict[str, Any]:
        # Store the request for inspection
        received_request.update(request)
        return {
            "status": 200,
            "body": {
                "headers_received": "content-type" in request.get("headers", {}),
                "body_received": request.get("json") is not None,
            },
        }

    # Make request with custom headers and body
    test_body = {"key": "value", "nested": {"data": 123}}
    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/inspect",
            json=test_body,
            headers={"X-Custom-Header": "test-value"},
        ) as response:
            assert response.status == 200
            data = await response.json()
            assert data["headers_received"] is True
            assert data["body_received"] is True

            # Verify the request was properly parsed
            assert received_request["method"] == "POST"
            assert received_request["path"] == "/inspect"
            assert received_request["json"] == test_body
            assert "content-type" in received_request["headers"]


async def _raw_request(base_url: str, header_lines: list[str]) -> bytes:
    host, port = base_url.removeprefix("http://").split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    body = b"{}"
    request = (
        "POST /inspect HTTP/1.1\r\n"
        + "".join(f"{line}\r\n" for line in header_lines)
        + f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body
    writer.write(request)
    await writer.drain()
    response = await reader.read()
    writer.close()
    await writer.wait_closed()
    return response


async def test_model_proxy_joins_repeated_header_lines(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """A list-valued header split across lines keeps every line's values."""
    server, base_url = http_server
    received: list[dict[str, str]] = []

    @server.route("/inspect", method="POST")
    async def inspect_handler(request: dict[str, Any]) -> dict[str, Any]:
        received.append(request["headers"])
        return {"status": 200, "body": {}}

    response = await _raw_request(
        base_url,
        [
            "Host: localhost",
            "Content-Type: application/json",
            "anthropic-beta: beta-a",
            "Anthropic-Beta: beta-b, beta-c",
        ],
    )

    assert response.startswith(b"HTTP/1.1 200")
    assert received[0]["anthropic-beta"] == "beta-a, beta-b, beta-c"


@pytest.mark.parametrize("expect_lines", [1, 2])
async def test_model_proxy_sends_100_continue_before_reading_the_body(
    http_server: tuple[AsyncHTTPServer, str], expect_lines: int
) -> None:
    """A client that withholds the body until `100 Continue` is not left waiting."""
    server, base_url = http_server
    received: list[Any] = []

    @server.route("/inspect", method="POST")
    async def inspect_handler(request: dict[str, Any]) -> dict[str, Any]:
        received.append(request["json"])
        return {"status": 200, "body": {}}

    host, port = base_url.removeprefix("http://").split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    body = b'{"a": 1}'
    writer.write(
        (
            "POST /inspect HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Content-Type: application/json\r\n"
            + "Expect: 100-continue\r\n" * expect_lines
            + f"Content-Length: {len(body)}\r\n\r\n"
        ).encode()
    )
    await writer.drain()
    interim = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    assert interim == b"HTTP/1.1 100 Continue\r\n\r\n"

    writer.write(body)
    await writer.drain()
    response = await asyncio.wait_for(reader.read(), timeout=5)
    writer.close()
    await writer.wait_closed()

    assert response.startswith(b"HTTP/1.1 200")
    assert received == [{"a": 1}]


@pytest.mark.parametrize("buffered", [0, 10])
async def test_chunk_over_the_body_limit_is_refused_before_it_is_read(
    monkeypatch: pytest.MonkeyPatch, buffered: int
) -> None:
    """A chunk whose declared size takes the body over the limit is never read.

    The stream ends after the size line, so reading the chunk would fail with
    `IncompleteReadError` rather than the limit's `ValueError`.
    """
    monkeypatch.setattr(proxy_module, "MAX_BODY_BYTES", 100)
    reader = asyncio.StreamReader()
    if buffered:
        reader.feed_data(b"%X\r\n" % buffered + b"a" * buffered + b"\r\n")
    reader.feed_data(b"%X\r\n" % (101 - buffered))
    reader.feed_eof()

    with pytest.raises(ValueError, match="Body too large"):
        await AsyncHTTPServer()._read_chunked(reader)


async def test_chunked_body_at_the_limit_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proxy_module, "MAX_BODY_BYTES", 11)
    reader = asyncio.StreamReader()
    reader.feed_data(b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")
    reader.feed_eof()

    assert await AsyncHTTPServer()._read_chunked(reader) == b"hello world"


@pytest.mark.parametrize("name", ["Content-Length", "Host", "Content-Type"])
async def test_model_proxy_rejects_repeated_single_value_headers(
    http_server: tuple[AsyncHTTPServer, str], name: str
) -> None:
    server, base_url = http_server
    received: list[dict[str, str]] = []

    @server.route("/inspect", method="POST")
    async def inspect_handler(request: dict[str, Any]) -> dict[str, Any]:
        received.append(request["headers"])
        return {"status": 200, "body": {}}

    value = "2" if name == "Content-Length" else "x"
    response = await _raw_request(
        base_url,
        ["Host: localhost", "Content-Type: application/json"] + [f"{name}: {value}"],
    )

    assert response.startswith(b"HTTP/1.1 500")
    assert f"Repeated {name.lower()} header".encode() in response
    assert received == []


@pytest.mark.asyncio
async def test_model_proxy_forwards_client_headers_to_model_service() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def call_model_service(method: str, **params: Any) -> dict[str, str]:
        calls.append((method, params))
        return {"id": "completion"}

    server = await model_proxy_server(
        port=0,
        call_bridge_model_service_async=call_model_service,
    )
    handler = server.routes["POST"]["/v1/chat/completions"]

    await handler(
        {
            "json": {"model": "inspect", "messages": []},
            "headers": {"x-claude-code-agent-id": "toolu_x"},
        }
    )

    assert calls == [
        (
            "generate_completions",
            {
                "json_data": {
                    "model": "inspect",
                    "messages": [],
                    "parallel_tool_calls": False,
                },
                "headers": {"x-claude-code-agent-id": "toolu_x"},
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "method"),
    [
        (
            "/v1/responses",
            {"model": "inspect", "input": "hello"},
            "generate_responses",
        ),
        (
            "/v1/messages",
            {"model": "inspect", "messages": [], "max_tokens": 1},
            "generate_anthropic",
        ),
    ],
)
async def test_model_proxy_forwards_client_headers_for_other_generation_routes(
    path: str,
    body: dict[str, Any],
    method: str,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def call_model_service(service_method: str, **params: Any) -> dict[str, str]:
        calls.append((service_method, params))
        return {"id": "completion"}

    server = await model_proxy_server(
        port=0,
        call_bridge_model_service_async=call_model_service,
    )
    handler = server.routes["POST"][path]

    await handler(
        {
            "json": body,
            "headers": {"x-claude-code-agent-id": "toolu_x"},
        }
    )

    assert calls[0][0] == method
    assert calls[0][1]["headers"] == {"x-claude-code-agent-id": "toolu_x"}


@pytest.mark.asyncio
async def test_model_proxy_non_json_response(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test returning non-JSON response."""
    server, base_url = http_server

    @server.route("/text", method="GET")
    async def text_handler(_request: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": 200,
            "body": "Plain text response",
            "content_type": "text/plain",
        }

    async with ClientSession() as session:
        async with session.get(f"{base_url}/text") as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == "text/plain"
            text = await response.text()
            assert text == "Plain text response"


@pytest.mark.asyncio
async def test_model_proxy_error_handling_in_handler(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test that errors in handlers return 500 status."""
    server, base_url = http_server

    @server.route("/error", method="GET")
    async def error_handler(_request: dict[str, Any]) -> dict[str, Any]:
        raise ValueError("Intentional test error")

    async with ClientSession() as session:
        async with session.get(f"{base_url}/error") as response:
            assert response.status == 500
            data = await response.json()
            assert "error" in data
            assert data["error"]["code"] == 500
            assert "Intentional test error" in data["error"]["message"]


@pytest.mark.asyncio
async def test_model_proxy_multiple_methods_same_path(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test different methods on the same path."""
    server, base_url = http_server

    @server.route("/resource", method="GET")
    async def get_resource(_request: dict[str, Any]) -> dict[str, Any]:
        return {"status": 200, "body": {"method": "GET"}}

    @server.route("/resource", method="POST")
    async def post_resource(_request: dict[str, Any]) -> dict[str, Any]:
        return {"status": 200, "body": {"method": "POST"}}

    async with ClientSession() as session:
        # Test GET
        async with session.get(f"{base_url}/resource") as response:
            assert response.status == 200
            data = await response.json()
            assert data["method"] == "GET"

        # Test POST (every POST route takes a JSON object body)
        async with session.post(f"{base_url}/resource", json={}) as response:
            assert response.status == 200
            data = await response.json()
            assert data["method"] == "POST"


# ============ OpenAI SDK Tests ============


@pytest.mark.asyncio
async def test_model_proxy_openai_sdk_models_list(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI SDK models.list() with our server."""
    server, base_url = http_server

    # Register models endpoint
    @server.route("/v1/models", method="GET")
    async def list_models(_request: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": 200,
            "body": {
                "object": "list",
                "data": [
                    {
                        "id": "gpt-3.5-turbo",
                        "object": "model",
                        "created": 1677610602,
                        "owned_by": "openai",
                    },
                    {
                        "id": "gpt-4",
                        "object": "model",
                        "created": 1687882411,
                        "owned_by": "openai",
                    },
                ],
            },
        }

    # Use OpenAI SDK
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    models = await client.models.list()
    model_ids = [model.id for model in models.data]
    assert "gpt-3.5-turbo" in model_ids
    assert "gpt-4" in model_ids
    assert len(model_ids) == 2


@pytest.mark.asyncio
async def test_model_proxy_openai_sdk_chat_completion(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI SDK chat.completions.create() with our server."""
    server, base_url = http_server

    # Register chat completions endpoint
    @server.route("/v1/chat/completions", method="POST")
    async def chat_completions(request: dict[str, Any]) -> dict[str, Any]:
        json_body = request.get("json", {})
        messages = json_body.get("messages", [])
        model = json_body.get("model", "gpt-3.5-turbo")

        # Echo the last user message
        response_content = "Default response"
        if messages:
            last_message = messages[-1]
            if last_message.get("role") == "user":
                response_content = f"You said: {last_message.get('content', '')}"

        return {
            "status": 200,
            "body": {
                "id": "chatcmpl-test123",
                "object": "chat.completion",
                "created": 1234567890,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": response_content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 15,
                    "total_tokens": 25,
                },
            },
        }

    # Use OpenAI SDK
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    response = await client.chat.completions.create(
        model="gpt-3.5-turbo",
        messages=[
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hello, world!"},
        ],
    )

    assert response.choices[0].message.content == "You said: Hello, world!"
    assert response.model == "gpt-3.5-turbo"
    assert response.usage
    assert response.usage.total_tokens == 25


@pytest.mark.asyncio
async def test_model_proxy_openai_sdk_streaming(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI SDK streaming response with SSE."""
    server, base_url = http_server

    # SSE generator for streaming response
    async def stream_generator(messages: list[dict[str, Any]]) -> AsyncIterator[bytes]:
        """Generate SSE events for streaming chat completion."""
        # Get the last user message for echo
        content = "Hello"
        if messages:
            for msg in reversed(messages):
                if msg.get("role") == "user":
                    content = msg.get("content", "Hello")
                    break

        # Stream the response word by word
        words = f"You said: {content}".split()

        # Initial message
        yield b'data: {"id":"chatcmpl-stream","object":"chat.completion.chunk","created":1234567890,"model":"gpt-3.5-turbo","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}\n\n'

        # Stream each word
        for word in words:
            chunk = {
                "id": "chatcmpl-stream",
                "object": "chat.completion.chunk",
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": word + " "},
                        "finish_reason": None,
                    }
                ],
            }
            import json

            yield f"data: {json.dumps(chunk)}\n\n".encode()
            await asyncio.sleep(0.01)  # Small delay to simulate streaming

        # Final message
        yield b'data: {"id":"chatcmpl-stream","object":"chat.completion.chunk","created":1234567890,"model":"gpt-3.5-turbo","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
        yield b"data: [DONE]\n\n"

    # Register streaming endpoint
    @server.route("/v1/chat/completions", method="POST")
    async def chat_completions_stream(request: dict[str, Any]) -> dict[str, Any]:
        json_body = request.get("json", {})
        messages = json_body.get("messages", [])
        stream = json_body.get("stream", False)

        if not stream:
            # Non-streaming response
            response_content = "Non-streaming response"
            if messages:
                last_msg = messages[-1]
                if last_msg.get("role") == "user":
                    response_content = f"You said: {last_msg.get('content', '')}"

            return {
                "status": 200,
                "body": {
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "created": 1234567890,
                    "model": "gpt-3.5-turbo",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": response_content,
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 15,
                        "total_tokens": 25,
                    },
                },
            }
        else:
            # Streaming response
            return {
                "status": 200,
                "headers": {
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                },
                "body_iter": stream_generator(messages),
                "chunked": True,
            }

    # Use OpenAI SDK with streaming
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Test streaming response
    stream = await client.chat.completions.create(
        model="gpt-3.5-turbo",
        messages=[{"role": "user", "content": "Hello AI!"}],
        stream=True,
    )

    # Collect streamed chunks
    collected_content = []
    async for chunk in stream:
        if chunk.choices[0].delta.content:
            collected_content.append(chunk.choices[0].delta.content)

    full_response = "".join(collected_content)
    assert "You said: Hello AI!" in full_response


@pytest.mark.asyncio
async def test_model_proxy_openai_sdk_error_handling(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI SDK error handling with our server."""
    server, base_url = http_server

    # Register endpoint that returns an error
    @server.route("/v1/chat/completions", method="POST")
    async def chat_completions_error(request: dict[str, Any]) -> dict[str, Any]:
        json_body = request.get("json", {})
        model = json_body.get("model", "")

        if model == "invalid-model":
            return {
                "status": 400,
                "body": {
                    "error": {
                        "message": "Invalid model specified",
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                    }
                },
            }

        return {
            "status": 200,
            "body": {
                "id": "chatcmpl-ok",
                "object": "chat.completion",
                "created": 1234567890,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
        }

    # Use OpenAI SDK
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Test successful request
    response = await client.chat.completions.create(
        model="gpt-3.5-turbo", messages=[{"role": "user", "content": "Hi"}]
    )
    assert response.choices[0].message.content == "OK"

    # Test error handling
    from openai import BadRequestError

    with pytest.raises(BadRequestError) as exc_info:
        await client.chat.completions.create(
            model="invalid-model", messages=[{"role": "user", "content": "Hi"}]
        )

    assert "Invalid model specified" in str(exc_info.value)


# ============ OpenAI Responses API Tests ============


@pytest.fixture
async def proxy_server() -> AsyncGenerator[tuple[AsyncHTTPServer, str], None]:
    """Fixture to create and start the actual model proxy server for testing."""
    from inspect_sandbox_tools._agent_bridge.proxy import model_proxy_server

    # Mock the bridge service
    async def mock_bridge_service(
        method: str,
        json_data: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Mock implementation of call_bridge_model_service_async."""
        if method == "generate_responses":
            # Return a mock response for testing
            input_data = json_data.get("input", "")

            # Check for special test triggers in input
            if "test_web_search" in str(input_data):
                # Return a ResponseFunctionWebSearch
                return {
                    "id": "resp_web_search",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "web_search_1",
                            "type": "function_call",
                            "call_id": "call_ws123",
                            "name": "web_search",
                            "arguments": '{"query": "latest AI news"}',
                            "status": "completed",
                        }
                    ],
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 10,
                        "total_tokens": 30,
                    },
                }
            elif "test_computer" in str(input_data):
                # Return a ResponseComputerToolCall
                return {
                    "id": "resp_computer",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "computer_1",
                            "type": "computer_call",
                            "call_id": "call_comp123",
                            "function": {
                                "name": "computer_tool",
                                "arguments": '{"action": "screenshot"}',
                            },
                            "status": "completed",
                        }
                    ],
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 10,
                        "total_tokens": 30,
                    },
                }
            elif "test_reasoning" in str(input_data):
                # Return a ResponseReasoningItem
                return {
                    "id": "resp_reasoning",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "reasoning_1",
                            "type": "reasoning",
                            "content": [
                                {
                                    "type": "reasoning_text",
                                    "text": "Let me think about this step by step...",
                                }
                            ],
                            "summary": [
                                {
                                    "type": "summary_text",
                                    "text": "I analyzed the problem carefully.",
                                }
                            ],
                            "status": "completed",
                        }
                    ],
                    "parallel_tool_calls": False,
                    "tool_choice": "auto",
                    "tools": [],
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 30,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 50,
                    },
                }
            elif "test_custom_tool_call" in str(input_data):
                # Return a ResponseCustomToolCall. The installed OpenAI SDK's
                # ResponseCustomToolCall has no `status` field, so — unlike the
                # other mocked output items above — this dict intentionally
                # omits "status" to mirror what real host serialization produces.
                return {
                    "id": "resp_custom_tool_call",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "custom_1",
                            "type": "custom_tool_call",
                            "call_id": "call_custom123",
                            "name": "my_custom_tool",
                            "input": "custom tool input payload",
                        }
                    ],
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 10,
                        "total_tokens": 30,
                    },
                }
            elif "test_mcp_call" in str(input_data):
                # Return an McpCall
                return {
                    "id": "resp_mcp_call",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "mcp_call_1",
                            "type": "mcp_call",
                            "call_id": "call_mcp123",
                            "function": {
                                "name": "mcp_function",
                                "arguments": '{"param": "value"}',
                            },
                            "status": "completed",
                        }
                    ],
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 10,
                        "total_tokens": 30,
                    },
                }
            elif "test_mcp_list_tools" in str(input_data):
                # Return an McpListTools
                return {
                    "id": "resp_mcp_list",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "mcp_list_1",
                            "type": "mcp_list_tools",
                            "status": "completed",
                        }
                    ],
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 5,
                        "total_tokens": 25,
                    },
                }

            # Default behavior - check if tool calls are requested
            response_text = (
                f"You said: {input_data}"
                if isinstance(input_data, str)
                else "Test response"
            )
            tools = json_data.get("tools", [])
            if tools:
                # Return a response with tool calls
                return {
                    "id": "resp_tools",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "func_call_1",
                            "type": "function_call",
                            "call_id": "call_abc123",
                            "name": "get_weather",
                            "arguments": '{"location": "San Francisco"}',
                            "status": "completed",
                        }
                    ],
                    "parallel_tool_calls": False,
                    "tool_choice": "auto",
                    "tools": tools,
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 10,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 30,
                    },
                }
            else:
                # Return a regular message response
                return {
                    "id": "resp_test123",
                    "object": "response",
                    "created_at": 1234567890,
                    "model": json_data.get("model", "gpt-4o"),
                    "output": [
                        {
                            "id": "msg_test",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": response_text,
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "parallel_tool_calls": False,
                    "tool_choice": "auto",
                    "tools": [],
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 15,
                        "input_tokens_details": {"cached_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": 0},
                        "total_tokens": 25,
                    },
                }
        elif method == "generate_completions":
            # Return a mock chat completion for testing
            return {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1234567890,
                "model": json_data.get("model", "gpt-3.5-turbo"),
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Test completion response",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 15,
                    "total_tokens": 25,
                },
            }
        else:
            raise ValueError(f"Unknown method: {method}")

    # Create server with mocked bridge service
    server = await model_proxy_server(
        port=0, call_bridge_model_service_async=mock_bridge_service
    )

    # Start server manually (not using start() which blocks)
    server.server = await asyncio.start_server(
        server._handle_client, server.host, server.port
    )

    # Get the actual port that was assigned
    port = server.server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"

    try:
        yield server, base_url
    finally:
        # Clean up
        if server.server:
            server.server.close()
            await server.server.wait_closed()


@pytest.mark.asyncio
async def test_model_proxy_responses_non_streaming(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API non-streaming endpoint using actual OpenAI client."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Make request using the OpenAI client
    response = await client.responses.create(
        model="gpt-4o",
        input="Hello, Response API!",
    )

    # Verify response
    assert response.object == "response"
    assert response.model == "gpt-4o"
    assert len(response.output) == 1

    # Check the message output
    output_item = response.output[0]
    assert output_item.type == "message"
    assert isinstance(output_item.content[0], ResponseOutputText)
    assert output_item.content[0].text == "You said: Hello, Response API!"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "invalid_body", "valid_body"),
    [
        ("/v1/responses", {}, {"model": "gpt-4o", "input": "Hello"}),
        (
            "/v1/responses",
            {"model": []},
            {"model": "gpt-4o", "input": "Hello"},
        ),
        (
            "/v1/chat/completions",
            {},
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "Hello"}]},
        ),
        (
            "/v1/chat/completions",
            {"model": []},
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "Hello"}]},
        ),
    ],
)
async def test_openai_proxy_rejects_missing_model_without_crashing(
    proxy_server: tuple[AsyncHTTPServer, str],
    path: str,
    invalid_body: Any,
    valid_body: dict[str, Any],
) -> None:
    """Reject malformed requests before they reach the bridge service."""
    _server, base_url = proxy_server

    async with ClientSession() as session:
        async with session.post(f"{base_url}{path}", json=invalid_body) as response:
            assert response.status == 400
            body = await response.json()
            assert body["error"]["type"] == "invalid_request_error"
            assert body["error"]["param"] == "model"

        async with session.post(f"{base_url}{path}", json=valid_body) as response:
            assert response.status == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "param", "invalid_body", "valid_body"),
    [
        (
            "/v1/responses",
            "input",
            {"model": "gpt-4o"},
            {"model": "gpt-4o", "input": "Hello"},
        ),
        (
            "/v1/responses",
            "input",
            {"model": "gpt-4o", "input": None},
            {"model": "gpt-4o", "input": "Hello"},
        ),
        (
            "/v1/chat/completions",
            "messages",
            {"model": "gpt-4o"},
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "Hello"}]},
        ),
        (
            "/v1/chat/completions",
            "messages",
            {"model": "gpt-4o", "messages": None},
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "Hello"}]},
        ),
    ],
)
async def test_openai_proxy_rejects_missing_content_without_crashing(
    proxy_server: tuple[AsyncHTTPServer, str],
    path: str,
    param: str,
    invalid_body: dict[str, Any],
    valid_body: dict[str, Any],
) -> None:
    """A valid model but missing messages/input is still a bad request, not a crash."""
    _server, base_url = proxy_server

    async with ClientSession() as session:
        async with session.post(f"{base_url}{path}", json=invalid_body) as response:
            assert response.status == 400
            body = await response.json()
            assert body["error"]["type"] == "invalid_request_error"
            assert body["error"]["param"] == param

        async with session.post(f"{base_url}{path}", json=valid_body) as response:
            assert response.status == 200


@pytest.mark.asyncio
async def test_model_proxy_responses_streaming(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API streaming endpoint using actual OpenAI client."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Stream response using the OpenAI client
    # Collect events
    events = []
    output_text = ""

    async with client.responses.stream(
        model="gpt-4o",
        input="Hello streaming!",
    ) as stream:
        async for event in stream:
            events.append(event)

            # Collect text from output_text.delta events
            if hasattr(event, "type") and event.type == "response.output_text.delta":
                if hasattr(event, "delta"):
                    output_text += event.delta

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "response.created" in event_types
    assert "response.in_progress" in event_types
    assert "response.output_item.added" in event_types
    assert "response.output_text.delta" in event_types
    assert "response.output_text.done" in event_types
    assert "response.completed" in event_types

    # Verify the streamed text
    assert "You said: Hello streaming!" in output_text


@pytest.mark.asyncio
async def test_model_proxy_responses_streaming_logprobs() -> None:
    """Streaming Responses API carries aligned logprobs on delta, done, and final response."""
    tokens = [
        ("Streaming", -0.1, [("Streaming", -0.1), ("Sending", -2.0)]),
        (" aligned", -0.2, [(" aligned", -0.2)]),
        (" token", -0.3, [(" token", -0.3)]),
        (" probabilities", -0.4, [(" probabilities", -0.4)]),
        (" across", -0.5, [(" across", -0.5)]),
        (" multiple", -0.6, [(" multiple", -0.6)]),
        (" simulated", -0.7, [(" simulated", -0.7)]),
        (" delta", -0.8, [(" delta", -0.8)]),
        (" chunks!", -0.9, [(" chunks!", -0.9)]),
    ]
    full_text = "".join(tok for tok, _, _ in tokens)
    assert len(full_text) > 48
    wire_logprobs = [
        {
            "token": tok,
            "bytes": list(tok.encode("utf-8")),
            "logprob": lp,
            "top_logprobs": [
                {
                    "token": top_tok,
                    "bytes": list(top_tok.encode("utf-8")),
                    "logprob": top_lp,
                }
                for top_tok, top_lp in tops
            ],
        }
        for tok, lp, tops in tokens
    ]

    responses_queue = [
        {
            "id": "resp_stream_lp",
            "object": "response",
            "created_at": 1700000000,
            "model": "gpt-4o",
            "status": "completed",
            "output": [
                {
                    "id": "msg_stream_lp",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": full_text,
                            "annotations": [],
                            "logprobs": wire_logprobs,
                        }
                    ],
                }
            ],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        },
        {
            "id": "resp_stream_no_lp",
            "object": "response",
            "created_at": 1700000001,
            "model": "gpt-4o",
            "status": "completed",
            "output": [
                {
                    "id": "msg_stream_no_lp",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Plain reply",
                            "annotations": [],
                            "logprobs": [],
                        }
                    ],
                }
            ],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        },
    ]

    async def mock_bridge_service(method: str, **params: Any) -> dict[str, Any]:
        assert method == "generate_responses"
        return responses_queue.pop(0)

    server = await model_proxy_server(
        port=0, call_bridge_model_service_async=mock_bridge_service
    )
    server.server = await asyncio.start_server(
        server._handle_client, server.host, server.port
    )
    port = server.server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"

    try:
        client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

        # 1. Stream with populated logprobs across multiple chunks
        delta_events: list[Any] = []
        done_events: list[Any] = []
        async with client.responses.stream(
            model="gpt-4o",
            input="Stream with logprobs",
        ) as stream:
            async for event in stream:
                if event.type == "response.output_text.delta":
                    delta_events.append(event)
                elif event.type == "response.output_text.done":
                    done_events.append(event)
            final_response = await stream.get_final_response()

        assert len(delta_events) >= 2
        assert "".join(e.delta for e in delta_events) == full_text
        for event in delta_events:
            assert "".join(lp.token for lp in event.logprobs) == event.delta

        flattened_delta_lps = [
            (
                lp.token,
                lp.logprob,
                [(t.token, t.logprob) for t in (lp.top_logprobs or [])],
            )
            for event in delta_events
            for lp in event.logprobs
        ]
        assert flattened_delta_lps == tokens

        assert len(done_events) == 1
        assert done_events[0].text == full_text
        assert [
            (
                lp.token,
                lp.logprob,
                [(t.token, t.logprob) for t in (lp.top_logprobs or [])],
            )
            for lp in done_events[0].logprobs
        ] == tokens

        assert len(final_response.output) == 1
        final_msg = final_response.output[0]
        assert final_msg.type == "message"
        final_text = final_msg.content[0]
        assert isinstance(final_text, ResponseOutputText)
        assert final_text.text == full_text
        assert final_text.logprobs is not None
        assert [lp.model_dump() for lp in final_text.logprobs] == wire_logprobs

        # 2. Stream without logprobs preserves empty logprobs lists
        no_lp_deltas: list[Any] = []
        no_lp_dones: list[Any] = []
        async with client.responses.stream(
            model="gpt-4o",
            input="Stream without logprobs",
        ) as stream2:
            async for event in stream2:
                if event.type == "response.output_text.delta":
                    no_lp_deltas.append(event)
                elif event.type == "response.output_text.done":
                    no_lp_dones.append(event)
            final_no_lp = await stream2.get_final_response()

        assert all(e.logprobs == [] for e in no_lp_deltas)
        assert len(no_lp_dones) == 1
        assert no_lp_dones[0].logprobs == []
        final_msg2 = final_no_lp.output[0]
        assert final_msg2.type == "message"
        final_text2 = final_msg2.content[0]
        assert isinstance(final_text2, ResponseOutputText)
        assert final_text2.logprobs == []
    finally:
        if server.server:
            server.server.close()
            await server.server.wait_closed()


@pytest.mark.asyncio
async def test_model_proxy_responses_streaming_split_utf8_logprobs() -> None:
    """Split UTF-8 BPE tokens align via token bytes across chunks, and invalid bytes fall back cleanly."""
    prefix = "Streaming split UTF-8 characters across chunk: "  # 47 chars
    e_acute = "é".encode("utf-8")
    euro = "€".encode("utf-8")
    rocket = "🚀".encode("utf-8")
    suffix = " end!"
    full_text = f"{prefix}é€🚀{suffix}"
    assert len(prefix) == 47

    split_wire_logprobs: list[dict[str, Any]] = [
        {
            "token": prefix,
            "bytes": list(prefix.encode("utf-8")),
            "logprob": -0.1,
            "top_logprobs": [
                {
                    "token": prefix,
                    "bytes": list(prefix.encode("utf-8")),
                    "logprob": -0.1,
                }
            ],
        },
        {"token": "\ufffd", "bytes": [e_acute[0]], "logprob": -0.2, "top_logprobs": []},
        {
            "token": "\ufffd",
            "bytes": [e_acute[1]],
            "logprob": -0.25,
            "top_logprobs": [],
        },
        {"token": "\ufffd", "bytes": [euro[0]], "logprob": -0.3, "top_logprobs": []},
        {"token": "\ufffd", "bytes": [euro[1]], "logprob": -0.35, "top_logprobs": []},
        {"token": "\ufffd", "bytes": [euro[2]], "logprob": -0.4, "top_logprobs": []},
        {"token": "\ufffd", "bytes": [rocket[0]], "logprob": -0.5, "top_logprobs": []},
        {"token": "\ufffd", "bytes": [rocket[1]], "logprob": -0.55, "top_logprobs": []},
        {"token": "\ufffd", "bytes": [rocket[2]], "logprob": -0.6, "top_logprobs": []},
        {"token": "\ufffd", "bytes": [rocket[3]], "logprob": -0.65, "top_logprobs": []},
        {
            "token": suffix,
            "bytes": list(suffix.encode("utf-8")),
            "logprob": -0.7,
            "top_logprobs": [
                {
                    "token": suffix,
                    "bytes": list(suffix.encode("utf-8")),
                    "logprob": -0.7,
                }
            ],
        },
    ]

    responses_queue = [
        {
            "id": "resp_split_utf8",
            "object": "response",
            "created_at": 1700000010,
            "model": "gpt-4o",
            "status": "completed",
            "output": [
                {
                    "id": "msg_split_utf8",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": full_text,
                            "annotations": [],
                            "logprobs": split_wire_logprobs,
                        }
                    ],
                }
            ],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        },
        {
            "id": "resp_bad_bytes",
            "object": "response",
            "created_at": 1700000011,
            "model": "gpt-4o",
            "status": "completed",
            "output": [
                {
                    "id": "msg_bad_bytes",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Fallback",
                            "annotations": [],
                            "logprobs": [
                                {
                                    "token": "\ufffd",
                                    "bytes": [0xFF, 0xFE],
                                    "logprob": -0.5,
                                    "top_logprobs": [],
                                }
                            ],
                        }
                    ],
                }
            ],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        },
    ]

    async def mock_bridge_service(method: str, **params: Any) -> dict[str, Any]:
        assert method == "generate_responses"
        return responses_queue.pop(0)

    server = await model_proxy_server(
        port=0, call_bridge_model_service_async=mock_bridge_service
    )
    server.server = await asyncio.start_server(
        server._handle_client, server.host, server.port
    )
    port = server.server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"

    try:
        client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

        # 1. Split UTF-8 tokens across chunk boundary
        delta_events: list[Any] = []
        done_events: list[Any] = []
        async with client.responses.stream(
            model="gpt-4o",
            input="Stream split UTF-8",
        ) as stream:
            async for event in stream:
                if event.type == "response.output_text.delta":
                    delta_events.append(event)
                elif event.type == "response.output_text.done":
                    done_events.append(event)
            final_response = await stream.get_final_response()

        assert len(delta_events) >= 2
        assert "".join(e.delta for e in delta_events) == full_text
        for event in delta_events:
            assert "\ufffd" not in event.delta
            assert len(event.logprobs) > 0

        expected_pairs = [(lp["token"], lp["logprob"]) for lp in split_wire_logprobs]
        assert [
            (lp.token, lp.logprob) for event in delta_events for lp in event.logprobs
        ] == expected_pairs
        assert len(done_events) == 1
        assert done_events[0].text == full_text
        assert [(lp.token, lp.logprob) for lp in done_events[0].logprobs] == (
            expected_pairs
        )

        final_msg = final_response.output[0]
        assert final_msg.type == "message"
        final_text = final_msg.content[0]
        assert isinstance(final_text, ResponseOutputText)
        assert final_text.text == full_text
        assert final_text.logprobs is not None
        assert [lp.model_dump() for lp in final_text.logprobs] == split_wire_logprobs

        # 2. Invalid UTF-8 bytes fall back cleanly without crashing
        bad_deltas: list[Any] = []
        bad_dones: list[Any] = []
        async with client.responses.stream(
            model="gpt-4o",
            input="Stream invalid bytes",
        ) as stream2:
            async for event in stream2:
                if event.type == "response.output_text.delta":
                    bad_deltas.append(event)
                elif event.type == "response.output_text.done":
                    bad_dones.append(event)
            final2 = await stream2.get_final_response()

        assert "".join(e.delta for e in bad_deltas) == "Fallback"
        assert all(e.logprobs == [] for e in bad_deltas)
        assert len(bad_dones) == 1
        assert bad_dones[0].logprobs == []
        assert final2.output[0].type == "message"
    finally:
        if server.server:
            server.server.close()
            await server.server.wait_closed()


@pytest.mark.asyncio
async def test_model_proxy_responses_with_tool_calls(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API with tool calls using actual OpenAI client."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Make request with tools
    response = await client.responses.create(
        model="gpt-4o",
        input="What's the weather in San Francisco?",
        tools=[
            FunctionToolParam(
                type="function",
                name="get_weather",
                description="Get the current weather",
                parameters={
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                    },
                    "required": ["location"],
                },
                strict=False,
            )
        ],
    )

    # Verify response
    assert response.object == "response"
    assert len(response.output) == 1

    # Check the function call output
    output_item = response.output[0]
    assert output_item.type == "function_call"
    assert output_item.name == "get_weather"
    assert json.loads(output_item.arguments) == {"location": "San Francisco"}


@pytest.mark.asyncio
async def test_model_proxy_responses_streaming_with_tool_calls(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API streaming with tool calls using actual OpenAI client."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Stream response with tools
    # Collect events
    events = []
    function_arguments = ""

    async with client.responses.stream(
        model="gpt-4o",
        input="What's the weather in San Francisco?",
        tools=[
            FunctionToolParam(
                type="function",
                name="get_weather",
                description="Get the current weather",
                parameters={
                    "type": "object",
                    "properties": {
                        "location": {"type": "string"},
                    },
                    "required": ["location"],
                },
                strict=False,
            )
        ],
    ) as stream:
        async for event in stream:
            events.append(event)

            # Collect function arguments from delta events
            if (
                hasattr(event, "type")
                and event.type == "response.function_call_arguments.delta"
            ):
                if hasattr(event, "delta"):
                    function_arguments += event.delta

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "response.created" in event_types
    assert "response.in_progress" in event_types
    assert "response.output_item.added" in event_types
    assert "response.function_call_arguments.delta" in event_types
    assert "response.function_call_arguments.done" in event_types
    assert "response.completed" in event_types

    # Verify the function arguments were streamed correctly
    assert json.loads(function_arguments) == {"location": "San Francisco"}


def _parse_sse_events(body: str) -> list[dict[str, Any]]:
    """Parse raw SSE wire text into a list of decoded `data:` JSON payloads.

    Used where a real client SDK's typed event models would silently drop a
    field they don't declare (as the installed OpenAI SDK's
    ``ResponseCustomToolCall`` does for ``status``), which would mask the
    exact regression this fix addresses.
    """
    events = []
    for chunk in body.split("\n\n"):
        for line in chunk.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[len("data:") :].strip()))
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("input_trigger", "item_type", "item_id", "call_id"),
    [
        ("test_web_search: dispatch me", "function_call", "web_search_1", "call_ws123"),
        (
            "test_custom_tool_call: dispatch me",
            "custom_tool_call",
            "custom_1",
            "call_custom123",
        ),
    ],
)
async def test_model_proxy_responses_streaming_output_item_done_is_completed(
    proxy_server: tuple[AsyncHTTPServer, str],
    input_trigger: str,
    item_type: str,
    item_id: str,
    call_id: str,
) -> None:
    """`response.output_item.done` must carry `status: "completed"` on the wire.

    A streaming client such as opencode's AI SDK requires this field to
    register and dispatch the tool call; without it, the call is silently
    ignored and the agent stalls. The OpenAI Python SDK's typed
    `ResponseCustomToolCall` model has no `status` field, so parsing this
    response through that client would hide a regression here -- this test
    reads the raw SSE payload instead so the actual wire shape is checked,
    for both the function-call and custom-tool-call item types.
    """
    _server, base_url = proxy_server

    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/v1/responses",
            json={"model": "gpt-4o", "input": input_trigger, "stream": True},
        ) as response:
            assert response.status == 200
            body = await response.text()

    events = _parse_sse_events(body)
    done_events = [
        e["item"]
        for e in events
        if e.get("type") == "response.output_item.done"
        and e.get("item", {}).get("type") == item_type
    ]

    assert len(done_events) == 1
    done_item = done_events[0]
    assert done_item["status"] == "completed"
    # Item identity and call_id (used to match the eventual tool result) must
    # survive unchanged -- the completion status is added, not substituted
    # for `call_id` or the item `id`.
    assert done_item["id"] == item_id
    assert done_item["call_id"] == call_id

    if item_type == "custom_tool_call":
        # The custom tool's input must also make it through unmodified so the
        # dispatched call actually runs with the model's real arguments.
        input_done = [
            e for e in events if e.get("type") == "response.custom_tool_call_input.done"
        ]
        assert len(input_done) == 1
        assert input_done[0]["item_id"] == item_id
        assert input_done[0]["input"] == "custom tool input payload"


@pytest.mark.asyncio
async def test_model_proxy_responses_streaming_lifecycle_output_is_empty(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """`response.created`/`in_progress` must not carry the finished output or usage.

    Output items arrive via `response.output_item.added`; openai-python >= 3.31
    raises "Duplicate response output index" if the created snapshot already
    holds them.
    """
    _server, base_url = proxy_server

    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/v1/responses",
            json={"model": "gpt-4o", "input": "Hello streaming!", "stream": True},
        ) as response:
            assert response.status == 200
            body = await response.text()

    events = {e["type"]: e for e in _parse_sse_events(body)}
    for event_type in ("response.created", "response.in_progress"):
        assert events[event_type]["response"]["output"] == []
        assert events[event_type]["response"]["status"] == "in_progress"
        assert events[event_type]["response"]["usage"] is None
    completed = events["response.completed"]["response"]
    assert completed["status"] == "completed"
    assert len(completed["output"]) > 0
    assert completed["usage"] is not None


@pytest.mark.asyncio
async def test_model_proxy_responses_web_search(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API with web_search function call."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Make request that triggers web search response
    response = await client.responses.create(
        model="gpt-4o",
        input="test_web_search: Find latest AI news",
    )

    # Verify response
    assert response.object == "response"
    assert len(response.output) == 1

    # Check the web search output
    output_item = response.output[0]
    assert output_item.type == "function_call"
    assert output_item.name == "web_search"
    assert json.loads(output_item.arguments) == {"query": "latest AI news"}


@pytest.mark.asyncio
async def test_model_proxy_responses_computer_tool(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API with computer tool call."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Make request that triggers computer tool response
    response = await client.responses.create(
        model="gpt-4o",
        input="test_computer: Take a screenshot",
    )

    # Verify response
    assert response.object == "response"
    assert len(response.output) == 1

    # Check the computer tool output
    output_item = response.output[0]
    assert output_item.type == "computer_call"
    assert hasattr(output_item, "function")
    # The function field might be a dict
    if isinstance(output_item.function, dict):
        assert output_item.function["name"] == "computer_tool"
        assert json.loads(output_item.function["arguments"]) == {"action": "screenshot"}
    else:
        assert output_item.function.name == "computer_tool"
        assert json.loads(output_item.function.arguments) == {"action": "screenshot"}


@pytest.mark.asyncio
async def test_model_proxy_responses_reasoning(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API with reasoning output."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Make request that triggers reasoning response
    response = await client.responses.create(
        model="gpt-4o",
        input="test_reasoning: Solve this complex problem",
    )

    # Verify response
    assert response.object == "response"
    assert len(response.output) == 1

    # Check the reasoning output
    output_item = response.output[0]
    assert output_item.type == "reasoning"
    assert hasattr(output_item, "content")
    assert output_item.content is not None
    assert len(output_item.content) > 0
    assert output_item.content[0].type == "reasoning_text"
    assert output_item.content[0].text == "Let me think about this step by step..."

    # Check summary
    assert hasattr(output_item, "summary")
    assert len(output_item.summary) > 0
    assert output_item.summary[0].type == "summary_text"
    assert output_item.summary[0].text == "I analyzed the problem carefully."


@pytest.mark.asyncio
async def test_model_proxy_responses_mcp_call(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API with MCP call."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Make request that triggers MCP call response
    response = await client.responses.create(
        model="gpt-4o",
        input="test_mcp_call: Execute MCP function",
    )

    # Verify response
    assert response.object == "response"
    assert len(response.output) == 1

    # Check the MCP call output
    output_item = response.output[0]
    assert output_item.type == "mcp_call"
    assert hasattr(output_item, "function")
    # The function field might be a dict
    if isinstance(output_item.function, dict):
        assert output_item.function["name"] == "mcp_function"
        assert json.loads(output_item.function["arguments"]) == {"param": "value"}
    else:
        assert output_item.function.name == "mcp_function"
        assert json.loads(output_item.function.arguments) == {"param": "value"}


@pytest.mark.asyncio
async def test_model_proxy_responses_mcp_list_tools(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API with MCP list tools."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Make request that triggers MCP list tools response
    response = await client.responses.create(
        model="gpt-4o",
        input="test_mcp_list_tools: List available MCP tools",
    )

    # Verify response
    assert response.object == "response"
    assert len(response.output) == 1

    # Check the MCP list tools output
    output_item = response.output[0]
    assert output_item.type == "mcp_list_tools"
    # McpListTools doesn't have a status attribute
    assert hasattr(output_item, "tools")


@pytest.mark.asyncio
async def test_model_proxy_responses_streaming_reasoning(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """Test OpenAI Responses API streaming with reasoning output."""
    _server, base_url = proxy_server

    # Use OpenAI client
    client = AsyncOpenAI(base_url=f"{base_url}/v1", api_key="test")

    # Stream response with reasoning
    events = []
    reasoning_text = ""
    summary_text = ""

    try:
        async with client.responses.stream(
            model="gpt-4o",
            input="test_reasoning: Think through this problem",
        ) as stream:
            async for event in stream:
                events.append(event)

                # Collect reasoning text
                if (
                    hasattr(event, "type")
                    and event.type == "response.reasoning_text.delta"
                ):
                    if hasattr(event, "delta"):
                        reasoning_text += event.delta

                # Collect summary text
                if (
                    hasattr(event, "type")
                    and event.type == "response.reasoning_summary_text.delta"
                ):
                    if hasattr(event, "delta"):
                        summary_text += event.delta
    except Exception as e:
        # Print the error for debugging
        print(f"Error during streaming: {e}")
        import traceback

        traceback.print_exc()
        raise

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "response.created" in event_types
    assert "response.in_progress" in event_types
    assert "response.output_item.added" in event_types

    # Check reasoning-specific events
    assert "response.reasoning_text.delta" in event_types
    assert "response.reasoning_text.done" in event_types
    assert "response.reasoning_summary_part.added" in event_types
    assert "response.reasoning_summary_text.delta" in event_types
    assert "response.reasoning_summary_text.done" in event_types
    assert "response.reasoning_summary_part.done" in event_types

    assert "response.completed" in event_types

    # Verify the streamed text
    assert reasoning_text == "Let me think about this step by step..."
    assert summary_text == "I analyzed the problem carefully."


# ============ Anthropic Messages API Tests ============


@pytest.fixture
async def proxy_server_anthropic() -> AsyncGenerator[tuple[AsyncHTTPServer, str], None]:
    """Fixture to create and start the model proxy server for Anthropic testing."""
    from inspect_sandbox_tools._agent_bridge.proxy import model_proxy_server

    # Mock the bridge service for Anthropic
    async def mock_bridge_service_anthropic(
        method: str,
        json_data: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Mock implementation of call_bridge_model_service_async for Anthropic."""
        if method == "generate_anthropic":
            # Get the messages from the request
            messages = json_data.get("messages", [])
            tools = json_data.get("tools", [])

            # Check for special test triggers
            last_message_content = ""
            if messages:
                last_msg = messages[-1]
                if isinstance(last_msg.get("content"), str):
                    last_message_content = last_msg.get("content", "")
                elif isinstance(last_msg.get("content"), list):
                    # Handle content array format
                    for content in last_msg.get("content", []):
                        if content.get("type") == "text":
                            last_message_content = content.get("text", "")
                            break

            # Generate different responses based on content
            if "test_web_search" in last_message_content:
                # Return a web search tool use response
                return {
                    "id": "msg_web_search_test",
                    "type": "message",
                    "role": "assistant",
                    "model": json_data.get("model", "claude-opus-4-1-20250805"),
                    "content": [
                        {
                            "type": "text",
                            "text": "I'll search the web for that information.",
                        },
                        {
                            "type": "server_tool_use",
                            "id": "srvtoolu_test123",
                            "name": "web_search",
                            "input": {"query": "latest AI news"},
                        },
                    ],
                    "stop_reason": "tool_use",
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 25,
                        "output_tokens": 20,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                }
            elif "test_mcp" in last_message_content:
                # Return an MCP tool use response
                return {
                    "id": "msg_mcp_test",
                    "type": "message",
                    "role": "assistant",
                    "model": json_data.get("model", "claude-opus-4-1-20250805"),
                    "content": [
                        {"type": "text", "text": "I'll use the MCP tool for that."},
                        {
                            "type": "tool_use",
                            "id": "toolu_mcp123",
                            "name": "mcp_function",
                            "input": {"param": "value"},
                        },
                    ],
                    "stop_reason": "tool_use",
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 15,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                }
            elif "test_thinking" in last_message_content:
                # Return a thinking response
                return {
                    "id": "msg_thinking_test",
                    "type": "message",
                    "role": "assistant",
                    "model": json_data.get("model", "claude-opus-4-1-20250805"),
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "Let me work through this problem step by step.",
                            "signature": "EqQBCgIYAhIM1gbcDa9GJwZA2b3hGgxBdjrkzLoky3dl1pkiMOYds",
                        },
                        {
                            "type": "text",
                            "text": "Based on my analysis, the answer is 42.",
                        },
                    ],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 20,
                        "output_tokens": 50,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                }
            elif tools and "weather" in last_message_content.lower():
                # Return a tool use response
                return {
                    "id": "msg_tool_test",
                    "type": "message",
                    "role": "assistant",
                    "model": json_data.get("model", "claude-opus-4-1-20250805"),
                    "content": [
                        {"type": "text", "text": "I'll check the weather for you."},
                        {
                            "type": "tool_use",
                            "id": "toolu_test123",
                            "name": "get_weather",
                            "input": {"location": "San Francisco, CA"},
                        },
                    ],
                    "stop_reason": "tool_use",
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 30,
                        "output_tokens": 25,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                }
            else:
                # Default text response
                response_text = (
                    f"You said: {last_message_content}"
                    if last_message_content
                    else "Hello! How can I help you today?"
                )
                return {
                    "id": "msg_test123",
                    "type": "message",
                    "role": "assistant",
                    "model": json_data.get("model", "claude-opus-4-1-20250805"),
                    "content": [{"type": "text", "text": response_text}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 15,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                    },
                }
        else:
            raise ValueError(f"Unknown method: {method}")

    # Create server with mocked bridge service
    server = await model_proxy_server(
        port=0,
        call_bridge_model_service_async=mock_bridge_service_anthropic,
    )

    # Start server manually (not using start() which blocks)
    server.server = await asyncio.start_server(
        server._handle_client, server.host, server.port
    )

    # Get the actual port that was assigned
    port = server.server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"

    try:
        yield server, base_url
    finally:
        # Clean up
        if server.server:
            server.server.close()
            await server.server.wait_closed()


@pytest.mark.asyncio
async def test_anthropic_messages_non_streaming(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API non-streaming endpoint."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Make request
    response = await client.messages.create(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "Hello, Claude!"}],
        max_tokens=256,
    )

    # Verify response
    assert response.type == "message"
    assert response.role == "assistant"
    assert len(response.content) == 1
    assert response.content[0].type == "text"
    assert response.content[0].text == "You said: Hello, Claude!"
    assert response.stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_anthropic_proxy_rejects_missing_model_without_crashing(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Return an Anthropic error while keeping the proxy available."""
    _server, base_url = proxy_server_anthropic

    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/v1/messages",
            json={"messages": [], "max_tokens": 16},
        ) as response:
            assert response.status == 400
            body = await response.json()
            assert body["type"] == "error"
            assert body["error"]["type"] == "invalid_request_error"

        async with session.post(
            f"{base_url}/v1/messages",
            json={"model": "claude-test", "messages": [], "max_tokens": 16},
        ) as response:
            assert response.status == 200


@pytest.mark.asyncio
async def test_anthropic_proxy_rejects_missing_messages_without_crashing(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """A valid model but missing messages is still a bad request, not a crash."""
    _server, base_url = proxy_server_anthropic

    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/v1/messages",
            json={"model": "claude-test", "max_tokens": 16},
        ) as response:
            assert response.status == 400
            body = await response.json()
            assert body["type"] == "error"
            assert body["error"]["type"] == "invalid_request_error"

        async with session.post(
            f"{base_url}/v1/messages",
            json={"model": "claude-test", "messages": [], "max_tokens": 16},
        ) as response:
            assert response.status == 200


@pytest.mark.asyncio
async def test_anthropic_messages_streaming(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API streaming endpoint."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Stream response
    collected_text = ""
    events = []

    async with client.messages.stream(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "Hello streaming!"}],
        max_tokens=256,
    ) as stream:
        async for event in stream:
            events.append(event)

            # Manually collect text from events
            if hasattr(event, "type"):
                if event.type == "content_block_delta":
                    if hasattr(event, "delta") and hasattr(event.delta, "text"):
                        collected_text += event.delta.text

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "message_start" in event_types
    assert "content_block_start" in event_types
    assert "content_block_delta" in event_types
    assert "content_block_stop" in event_types
    assert "message_delta" in event_types
    assert "message_stop" in event_types

    # Verify the streamed text
    assert collected_text == "You said: Hello streaming!"


@pytest.mark.asyncio
async def test_anthropic_messages_with_tool_use(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API with tool use."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Define tool
    tools: list[ToolParam] = [
        ToolParam(
            name="get_weather",
            description="Get the current weather in a given location",
            input_schema={
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "The city and state, e.g. San Francisco, CA",
                    }
                },
                "required": ["location"],
            },
        )
    ]

    # Make request with tools
    response = await client.messages.create(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "What's the weather in San Francisco?"}],
        max_tokens=256,
        tools=tools,
        tool_choice={"type": "any"},
    )

    # Verify response
    assert response.type == "message"
    assert len(response.content) == 2

    # First should be text
    assert response.content[0].type == "text"
    assert "weather" in response.content[0].text.lower()

    # Second should be tool_use
    assert response.content[1].type == "tool_use"
    assert response.content[1].name == "get_weather"
    assert response.content[1].input == {"location": "San Francisco, CA"}
    assert response.stop_reason == "tool_use"


@pytest.mark.asyncio
async def test_anthropic_messages_streaming_with_tool_use(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API streaming with tool use."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Define tool
    tools: list[ToolParam] = [
        ToolParam(
            name="get_weather",
            description="Get the current weather in a given location",
            input_schema={
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "The city and state, e.g. San Francisco, CA",
                    }
                },
                "required": ["location"],
            },
        )
    ]

    # Stream response with tools
    collected_text = ""
    collected_json = ""
    events = []

    async with client.messages.stream(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "What's the weather in San Francisco?"}],
        max_tokens=256,
        tools=tools,
        tool_choice={"type": "any"},
    ) as stream:
        async for event in stream:
            events.append(event)

            # Collect text and JSON from events
            if hasattr(event, "type"):
                if event.type == "content_block_delta":
                    if hasattr(event, "delta"):
                        if hasattr(event.delta, "text"):
                            collected_text += event.delta.text
                        elif hasattr(event.delta, "partial_json"):
                            collected_json += event.delta.partial_json

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "message_start" in event_types
    assert "content_block_start" in event_types
    assert "content_block_delta" in event_types
    assert "content_block_stop" in event_types
    assert "message_delta" in event_types
    assert "message_stop" in event_types

    # Verify the content
    assert "weather" in collected_text.lower()
    assert "San Francisco" in collected_json


@pytest.mark.asyncio
async def test_anthropic_messages_with_thinking(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API with thinking blocks."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Make request that triggers thinking
    response = await client.messages.create(
        model="claude-opus-4-1-20250805",
        messages=[
            {"role": "user", "content": "test_thinking: Solve this complex problem"}
        ],
        max_tokens=256,
    )

    # Verify response
    assert response.type == "message"
    assert len(response.content) == 2

    # First should be thinking block
    assert response.content[0].type == "thinking"
    assert "step by step" in response.content[0].thinking
    assert response.content[0].signature is not None

    # Second should be text
    assert response.content[1].type == "text"
    assert "42" in response.content[1].text


@pytest.mark.asyncio
async def test_anthropic_messages_streaming_with_thinking(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API streaming with thinking blocks."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Stream response with thinking
    thinking_text = ""
    answer_text = ""
    signature = ""
    events = []

    async with client.messages.stream(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "test_thinking: Solve this problem"}],
        max_tokens=256,
    ) as stream:
        async for event in stream:
            events.append(event)

            # Collect thinking, text, and signature from events
            if hasattr(event, "type"):
                if event.type == "content_block_delta":
                    if hasattr(event, "delta"):
                        if hasattr(event.delta, "thinking"):
                            thinking_text += event.delta.thinking
                        elif hasattr(event.delta, "text"):
                            answer_text += event.delta.text
                        elif hasattr(event.delta, "signature"):
                            signature = event.delta.signature

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "message_start" in event_types
    assert "content_block_start" in event_types
    assert "content_block_delta" in event_types
    assert "content_block_stop" in event_types
    assert "message_delta" in event_types
    assert "message_stop" in event_types

    # Verify the content
    assert "step by step" in thinking_text
    assert "42" in answer_text
    assert len(signature) > 0


@pytest.mark.asyncio
async def test_anthropic_messages_content_array_format(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API with content array format in request."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Make request with content array format
    response = await client.messages.create(
        model="claude-opus-4-1-20250805",
        messages=[
            {
                "role": "user",
                "content": [{"type": "text", "text": "Hello from content array!"}],
            }
        ],
        max_tokens=256,
    )

    # Verify response
    assert response.type == "message"
    assert response.role == "assistant"
    assert len(response.content) == 1
    assert response.content[0].type == "text"
    assert response.content[0].text == "You said: Hello from content array!"


@pytest.mark.asyncio
async def test_anthropic_messages_web_search_tool(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API with web search tool."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Make request that triggers web search
    response = await client.messages.create(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "test_web_search: Find latest AI news"}],
        max_tokens=256,
    )

    # Verify response
    assert response.type == "message"
    assert len(response.content) == 2

    # First should be text
    assert response.content[0].type == "text"
    assert "search" in response.content[0].text.lower()

    # Second should be server_tool_use (web search)
    # Note: Anthropic SDK might expose this as a different type
    assert response.content[1].type in ["server_tool_use", "tool_use"]
    if hasattr(response.content[1], "name"):
        assert response.content[1].name == "web_search"
    if hasattr(response.content[1], "input"):
        assert response.content[1].input == {"query": "latest AI news"}


@pytest.mark.asyncio
async def test_anthropic_messages_mcp_tool(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API with MCP tool."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Make request that triggers MCP tool
    response = await client.messages.create(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "test_mcp: Use MCP function"}],
        max_tokens=256,
    )

    # Verify response
    assert response.type == "message"
    assert len(response.content) == 2

    # First should be text
    assert response.content[0].type == "text"
    assert "mcp" in response.content[0].text.lower()

    # Second should be tool_use (MCP)
    assert response.content[1].type == "tool_use"
    assert response.content[1].name == "mcp_function"
    assert response.content[1].input == {"param": "value"}


@pytest.mark.asyncio
async def test_anthropic_messages_streaming_web_search(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API streaming with web search tool."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Stream response with web search
    collected_text = ""
    collected_json = ""
    events = []

    async with client.messages.stream(
        model="claude-opus-4-1-20250805",
        messages=[{"role": "user", "content": "test_web_search: Search for AI"}],
        max_tokens=256,
    ) as stream:
        async for event in stream:
            events.append(event)

            # Collect text and JSON from events
            if hasattr(event, "type"):
                if event.type == "content_block_delta":
                    if hasattr(event, "delta"):
                        if hasattr(event.delta, "text"):
                            collected_text += event.delta.text
                        elif hasattr(event.delta, "partial_json"):
                            collected_json += event.delta.partial_json

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "message_start" in event_types
    assert "content_block_start" in event_types
    assert "content_block_delta" in event_types
    assert "content_block_stop" in event_types

    # Verify the content
    assert "search" in collected_text.lower()
    assert "latest AI news" in collected_json


@pytest.mark.asyncio
async def test_anthropic_messages_streaming_mcp_tool(
    proxy_server_anthropic: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Anthropic Messages API streaming with MCP tool."""
    _server, base_url = proxy_server_anthropic

    # Use Anthropic client
    client = AsyncAnthropic(base_url=base_url, api_key="test")

    # Stream response with MCP tool
    collected_text = ""
    collected_json = ""
    events = []

    async with client.messages.stream(
        model="claude-opus-4-1-20250805",
        messages=[
            {"role": "user", "content": "test_mcp: Use MCP function with streaming"}
        ],
        max_tokens=256,
    ) as stream:
        async for event in stream:
            events.append(event)

            # Collect text and JSON from events
            if hasattr(event, "type"):
                if event.type == "content_block_delta":
                    if hasattr(event, "delta"):
                        if hasattr(event.delta, "text"):
                            collected_text += event.delta.text
                        elif hasattr(event.delta, "partial_json"):
                            collected_json += event.delta.partial_json

    # Verify we received events
    assert len(events) > 0

    # Check key event types were received
    event_types = {e.type for e in events if hasattr(e, "type")}
    assert "message_start" in event_types
    assert "content_block_start" in event_types
    assert "content_block_delta" in event_types
    assert "content_block_stop" in event_types
    assert "message_delta" in event_types
    assert "message_stop" in event_types

    # Verify the content
    assert "mcp" in collected_text.lower()
    assert '"param": "value"' in collected_json or '"param":"value"' in collected_json


# ============ Google generateContent API Tests ============


@pytest.fixture
async def proxy_server_google() -> AsyncGenerator[tuple[AsyncHTTPServer, str], None]:
    """Fixture to create and start the model proxy server for Google testing."""
    from inspect_sandbox_tools._agent_bridge.proxy import model_proxy_server

    # Mock the bridge service for Google
    async def mock_bridge_service_google(
        method: str,
        json_data: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Mock implementation of call_bridge_model_service_async for Google."""
        if method == "generate_google":
            # Get the contents from the request
            contents = json_data.get("contents", [])
            tools = json_data.get("tools", [])

            # Check for special test triggers
            last_user_text = ""
            if contents:
                for content in reversed(contents):
                    if content.get("role") == "user":
                        parts = content.get("parts", [])
                        for part in parts:
                            if "text" in part:
                                last_user_text = part["text"]
                                break
                        if last_user_text:
                            break

            # Generate different responses based on content
            if "test_thinking" in last_user_text:
                # Return a thinking response
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "text": "Let me analyze this problem carefully.",
                                        "thought": True,
                                    },
                                    {"text": "The answer is 42."},
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 20,
                        "candidatesTokenCount": 50,
                        "totalTokenCount": 70,
                        "thoughtsTokenCount": 30,
                    },
                }
            elif "test_web_search" in last_user_text:
                # Return a web search function call response
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "I'll search for that information."},
                                    {
                                        "functionCall": {
                                            "name": "web_search",
                                            "args": {"query": "latest AI news"},
                                        }
                                    },
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 20,
                        "candidatesTokenCount": 15,
                        "totalTokenCount": 35,
                    },
                }
            elif tools and "weather" in last_user_text.lower():
                # Return a tool use response
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {"text": "I'll check the weather for you."},
                                    {
                                        "functionCall": {
                                            "name": "get_weather",
                                            "args": {"location": "San Francisco"},
                                        }
                                    },
                                ],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 25,
                        "candidatesTokenCount": 20,
                        "totalTokenCount": 45,
                    },
                }
            else:
                # Default text response
                response_text = (
                    f"You said: {last_user_text}" if last_user_text else "Hello!"
                )
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [{"text": response_text}],
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 10,
                        "candidatesTokenCount": 15,
                        "totalTokenCount": 25,
                    },
                }
        else:
            raise ValueError(f"Unknown method: {method}")

    # Create server with mocked bridge service
    server = await model_proxy_server(
        port=0,
        call_bridge_model_service_async=mock_bridge_service_google,
    )

    # Start server manually (not using start() which blocks)
    server.server = await asyncio.start_server(
        server._handle_client, server.host, server.port
    )

    # Get the actual port that was assigned
    port = server.server.sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"

    try:
        yield server, base_url
    finally:
        # Clean up
        if server.server:
            server.server.close()
            await server.server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("api_version", ["v1beta", "v1"])
async def test_google_generate_content_non_streaming(
    proxy_server_google: tuple[AsyncHTTPServer, str],
    api_version: str,
) -> None:
    """Test Google generateContent API non-streaming endpoint."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(
        api_key="test",
        http_options=genai.types.HttpOptions(
            base_url=base_url, api_version=api_version
        ),
    )

    # Make request
    response = await client.aio.models.generate_content(
        model="gemini-2.0-flash",
        contents=[{"role": "user", "parts": [{"text": "Hello, Gemini!"}]}],
    )

    # Verify response structure
    assert response.candidates is not None
    assert len(response.candidates) == 1
    candidate = response.candidates[0]
    assert candidate.content.role == "model"
    parts = candidate.content.parts
    assert len(parts) == 1
    assert parts[0].text == "You said: Hello, Gemini!"
    assert candidate.finish_reason == "STOP"

    # Verify usage metadata
    assert response.usage_metadata is not None
    assert response.usage_metadata.total_token_count == 25


@pytest.mark.asyncio
async def test_google_proxy_rejects_missing_model_without_crashing(
    proxy_server_google: tuple[AsyncHTTPServer, str],
) -> None:
    """Return a Google-style error when the model path segment is empty."""
    _server, base_url = proxy_server_google

    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/v1beta/models/:generateContent",
            json={"contents": []},
        ) as response:
            assert response.status == 400
            body = await response.json()
            assert body["error"]["status"] == "INVALID_ARGUMENT"

        async with session.post(
            f"{base_url}/v1beta/models/gemini-test:generateContent",
            json={"contents": []},
        ) as response:
            assert response.status == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("api_version", ["v1beta", "v1"])
async def test_google_generate_content_streaming(
    proxy_server_google: tuple[AsyncHTTPServer, str],
    api_version: str,
) -> None:
    """Test Google generateContent API streaming endpoint."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(
        api_key="test",
        http_options=genai.types.HttpOptions(
            base_url=base_url, api_version=api_version
        ),
    )

    # Stream response
    collected_text = ""
    chunks = []

    # Use generate_content_stream for streaming
    async for chunk in await client.aio.models.generate_content_stream(
        model="gemini-2.0-flash",
        contents=[{"role": "user", "parts": [{"text": "Hello streaming!"}]}],
    ):
        chunks.append(chunk)
        # Collect text from the chunk
        if chunk.candidates:
            for part in chunk.candidates[0].content.parts:
                if part.text:
                    collected_text += part.text

    # Verify we received chunks
    assert len(chunks) > 0

    # Verify the streamed text
    assert "You said: Hello streaming!" in collected_text


@pytest.mark.asyncio
async def test_google_generate_content_with_function_calling(
    proxy_server_google: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Google generateContent API with function calling."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(api_key="test", http_options={"base_url": base_url})

    # Make request with tools
    response = await client.aio.models.generate_content(
        model="gemini-2.0-flash",
        contents=[
            {
                "role": "user",
                "parts": [{"text": "What's the weather in San Francisco?"}],
            }
        ],
        config=genai.types.GenerateContentConfig(
            tools=[
                {
                    "function_declarations": [
                        {
                            "name": "get_weather",
                            "description": "Get the current weather",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "location": {"type": "string"},
                                },
                                "required": ["location"],
                            },
                        }
                    ]
                }
            ],
        ),
    )

    # Verify response structure
    assert response.candidates is not None
    candidate = response.candidates[0]
    parts = candidate.content.parts
    assert len(parts) == 2

    # First part should be text
    assert parts[0].text
    assert "weather" in parts[0].text.lower()

    # Second part should be function call
    assert parts[1].function_call is not None
    function_call = parts[1].function_call
    assert function_call.name == "get_weather"
    assert function_call.args["location"] == "San Francisco"


@pytest.mark.asyncio
async def test_google_generate_content_streaming_with_function_calling(
    proxy_server_google: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Google generateContent API streaming with function calling."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(api_key="test", http_options={"base_url": base_url})

    # Stream response with tools
    collected_text = ""
    function_call_name = ""
    function_call_args = {}
    chunks = []

    async for chunk in await client.aio.models.generate_content_stream(
        model="gemini-2.0-flash",
        contents=[
            {
                "role": "user",
                "parts": [{"text": "What's the weather in San Francisco?"}],
            }
        ],
        config=genai.types.GenerateContentConfig(
            tools=[
                {
                    "function_declarations": [
                        {
                            "name": "get_weather",
                            "description": "Get the current weather",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "location": {"type": "string"},
                                },
                                "required": ["location"],
                            },
                        }
                    ]
                }
            ],
        ),
    ):
        chunks.append(chunk)
        # Collect text and function calls from the chunk
        if chunk.candidates:
            for part in chunk.candidates[0].content.parts:
                if part.text:
                    collected_text += part.text
                elif part.function_call:
                    function_call_name = part.function_call.name
                    function_call_args = part.function_call.args

    # Verify we received chunks
    assert len(chunks) > 0

    # Verify the streamed content
    assert "weather" in collected_text.lower()
    assert function_call_name == "get_weather"
    assert function_call_args["location"] == "San Francisco"


@pytest.mark.asyncio
async def test_google_generate_content_with_thinking(
    proxy_server_google: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Google generateContent API with thinking/reasoning."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(api_key="test", http_options={"base_url": base_url})

    # Make request with thinking configuration
    response = await client.aio.models.generate_content(
        model="gemini-2.5-flash-thinking",
        contents=[
            {
                "role": "user",
                "parts": [{"text": "test_thinking: Solve this complex problem"}],
            }
        ],
        config=genai.types.GenerateContentConfig(
            thinking_config=genai.types.ThinkingConfig(thinking_budget=1024),
        ),
    )

    # Verify response structure
    assert response.candidates is not None
    candidate = response.candidates[0]
    parts = candidate.content.parts

    # Should have thought part and answer part
    assert len(parts) == 2

    # First part should be thought
    thought_part = parts[0]
    assert thought_part.text == "Let me analyze this problem carefully."
    assert thought_part.thought is True

    # Second part should be answer
    answer_part = parts[1]
    assert answer_part.text == "The answer is 42."

    # Verify usage metadata includes thinking tokens
    assert response.usage_metadata is not None
    assert response.usage_metadata.thoughts_token_count == 30


@pytest.mark.asyncio
async def test_google_generate_content_streaming_with_thinking(
    proxy_server_google: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Google generateContent API streaming with thinking/reasoning."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(api_key="test", http_options={"base_url": base_url})

    # Stream response with thinking
    thought_text = ""
    answer_text = ""
    chunks = []

    async for chunk in await client.aio.models.generate_content_stream(
        model="gemini-2.5-flash-thinking",
        contents=[
            {
                "role": "user",
                "parts": [{"text": "test_thinking: Solve this problem"}],
            }
        ],
        config=genai.types.GenerateContentConfig(
            thinking_config=genai.types.ThinkingConfig(thinking_budget=1024),
        ),
    ):
        chunks.append(chunk)
        # Collect text from the chunk, separating thoughts from answers
        if chunk.candidates:
            for part in chunk.candidates[0].content.parts:
                if part.text:
                    if hasattr(part, "thought") and part.thought:
                        thought_text += part.text
                    else:
                        answer_text += part.text

    # Verify we received chunks
    assert len(chunks) > 0

    # Verify the streamed text
    assert "Let me analyze this problem carefully." in thought_text
    assert "The answer is 42." in answer_text


@pytest.mark.asyncio
async def test_google_generate_content_web_search_tool(
    proxy_server_google: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Google generateContent API with web search tool."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(api_key="test", http_options={"base_url": base_url})

    # Make request with web search tool
    response = await client.aio.models.generate_content(
        model="gemini-2.0-flash",
        contents=[
            {
                "role": "user",
                "parts": [{"text": "test_web_search: Find latest AI news"}],
            }
        ],
        config=genai.types.GenerateContentConfig(
            tools=[{"google_search": {}}],
        ),
    )

    # Verify response structure
    assert response.candidates is not None
    candidate = response.candidates[0]
    parts = candidate.content.parts

    # Should have text and function call for web_search
    assert len(parts) == 2
    assert parts[1].function_call is not None
    function_call = parts[1].function_call
    assert function_call.name == "web_search"
    assert function_call.args["query"] == "latest AI news"


@pytest.mark.asyncio
async def test_google_generate_content_streaming_web_search(
    proxy_server_google: tuple[AsyncHTTPServer, str],
) -> None:
    """Test Google generateContent API streaming with web search."""
    _server, base_url = proxy_server_google

    # Use Google client
    client = genai.Client(api_key="test", http_options={"base_url": base_url})

    # Stream response with web search
    collected_text = ""
    function_call_name = ""
    function_call_args = {}
    chunks = []

    async for chunk in await client.aio.models.generate_content_stream(
        model="gemini-2.0-flash",
        contents=[
            {
                "role": "user",
                "parts": [{"text": "test_web_search: Find latest AI news"}],
            }
        ],
        config=genai.types.GenerateContentConfig(
            tools=[{"google_search": {}}],
        ),
    ):
        chunks.append(chunk)
        # Collect text and function calls from the chunk
        if chunk.candidates:
            for part in chunk.candidates[0].content.parts:
                if part.text:
                    collected_text += part.text
                elif part.function_call:
                    function_call_name = part.function_call.name
                    function_call_args = part.function_call.args

    # Verify we received chunks
    assert len(chunks) > 0

    # Verify the streamed content
    assert "search" in collected_text.lower()
    assert function_call_name == "web_search"
    assert function_call_args["query"] == "latest AI news"


# ---------- Forwarded provider errors ----------


@asynccontextmanager
async def _proxy_with_service(mock_service: Any) -> AsyncGenerator[str, None]:
    """Start a proxy backed by a mock bridge service; yield its base URL."""
    server = await model_proxy_server(
        port=0, call_bridge_model_service_async=mock_service
    )
    server.server = await asyncio.start_server(
        server._handle_client, server.host, server.port
    )
    port = server.server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        if server.server:
            server.server.close()
            await server.server.wait_closed()


def _error_service(
    status: int | None,
    message: str,
    body: dict[str, Any] | None = None,
) -> Any:
    """A mock bridge service that always returns a forwarded provider error."""
    payload: dict[str, Any] = {"status": status, "message": message}
    if body is not None:
        payload["body"] = body

    async def mock_service(method: str, **params: Any) -> dict[str, Any]:
        return {PROVIDER_ERROR_KEY: payload}

    return mock_service


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "status", "message", "assert_body"),
    [
        (
            "/v1/responses",
            {"model": "gpt-4o", "input": "hi"},
            503,
            "upstream unavailable",
            lambda b: (
                b["error"]["type"] == "api_error"
                and b["error"]["message"] == "upstream unavailable"
            ),
        ),
        (
            "/v1/chat/completions",
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            429,
            "rate limited",
            lambda b: b["error"]["message"] == "rate limited",
        ),
        (
            "/v1/messages",
            {
                "model": "claude-x",
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}],
            },
            400,
            "Could not process image",
            lambda b: (
                b["type"] == "error"
                and b["error"]["type"] == "invalid_request_error"
                and b["error"]["message"] == "Could not process image"
            ),
        ),
        (
            "/v1beta/models/gemini-2.5-pro:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            500,
            "internal error",
            lambda b: (
                b["error"]["code"] == 500
                and b["error"]["status"] == "INTERNAL"
                and b["error"]["message"] == "internal error"
            ),
        ),
    ],
)
async def test_provider_error_forwarded_non_streaming(
    path: str,
    body: dict[str, Any],
    status: int,
    message: str,
    assert_body: Any,
) -> None:
    """A forwarded provider error becomes a provider-dialect HTTP error, not a crash."""
    async with _proxy_with_service(_error_service(status, message)) as base_url:
        async with ClientSession() as session:
            async with session.post(f"{base_url}{path}", json=body) as response:
                assert response.status == status
                assert assert_body(await response.json())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "request_body"),
    [
        (
            "/v1/chat/completions",
            {"model": "gpt-5.6", "messages": [{"role": "user", "content": "hi"}]},
        ),
        ("/v1/responses", {"model": "gpt-5.6", "input": "hi"}),
    ],
)
async def test_openai_retry_error_forwards_provider_envelope(
    path: str, request_body: dict[str, Any]
) -> None:
    """Codex receives the original insufficient_quota body, not a RetryError repr."""
    from tenacity import Future, RetryError

    message = "You have no credits remaining..."
    body = {
        "message": message,
        "type": "insufficient_quota",
        "code": "credit_balance_exhausted",
    }
    provider_error = RateLimitError(
        message=message,
        response=httpx2.Response(
            429,
            request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
        ),
        body=body,
    )
    attempt = Future(1)
    attempt.set_exception(provider_error)
    retry_error = RetryError(attempt)
    error = retry_error.last_attempt.exception()
    assert isinstance(error, RateLimitError)
    assert isinstance(error.body, dict)

    async with _proxy_with_service(
        _error_service(429, str(retry_error), error.body)
    ) as base_url:
        async with ClientSession() as session:
            async with session.post(f"{base_url}{path}", json=request_body) as response:
                assert response.status == 429
                # the provider's keys win; the dialect's guaranteed keys stay present
                assert await response.json() == {"error": {"param": None, **body}}


@pytest.mark.asyncio
async def test_openai_provider_body_without_message_keeps_the_dialect_keys() -> None:
    """A provider body lacking `message` does not cost the client the recovered one.

    An OpenAI-compatible endpoint (a FastAPI service, a local proxy) can answer a
    429 with `{"detail": ...}`. The host still recovers a message; the client must
    receive it, plus the dialect's `type`, with the provider's keys alongside.
    """
    request_body = {"model": "gpt-5.6", "messages": [{"role": "user", "content": "hi"}]}
    async with _proxy_with_service(
        _error_service(429, "rate limited", {"detail": "Too Many Requests"})
    ) as base_url:
        async with ClientSession() as session:
            async with session.post(
                f"{base_url}/v1/chat/completions", json=request_body
            ) as response:
                assert response.status == 429
                assert await response.json() == {
                    "error": {
                        "message": "rate limited",
                        "type": "invalid_request_error",
                        "param": None,
                        "code": None,
                        "detail": "Too Many Requests",
                    }
                }


@pytest.mark.asyncio
async def test_provider_error_status_none_defaults_to_400() -> None:
    """A forwarded error with no HTTP status (e.g. our own translation error)."""
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    async with _proxy_with_service(_error_service(None, "bad tool")) as base_url:
        async with ClientSession() as session:
            async with session.post(
                f"{base_url}/v1/chat/completions", json=body
            ) as response:
                assert response.status == 400
                assert (await response.json())["error"]["message"] == "bad tool"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [529, 520])
async def test_provider_error_non_standard_status_forwarded_faithfully(
    status: int,
) -> None:
    """A non-standard HTTP status (e.g. Anthropic 529 overloaded) survives.

    `HTTPStatus(529)` raises ValueError, so an unguarded reason-phrase lookup in
    the response writer would be caught and downgraded to a generic 500. The
    status must reach the client unchanged.
    """
    body = {
        "model": "claude-x",
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with _proxy_with_service(_error_service(status, "overloaded")) as base_url:
        async with ClientSession() as session:
            async with session.post(f"{base_url}/v1/messages", json=body) as response:
                assert response.status == status
                assert (await response.json())["error"]["message"] == "overloaded"


@pytest.mark.asyncio
async def test_proxy_survives_provider_error() -> None:
    """After forwarding a provider error the proxy stays up for the next request."""
    calls = {"n": 0}

    async def mock_service(method: str, **params: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return {PROVIDER_ERROR_KEY: {"status": 400, "message": "boom"}}
        return {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "model": "claude-x",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    body = {
        "model": "claude-x",
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with _proxy_with_service(mock_service) as base_url:
        async with ClientSession() as session:
            async with session.post(f"{base_url}/v1/messages", json=body) as first:
                assert first.status == 400
            async with session.post(f"{base_url}/v1/messages", json=body) as second:
                assert second.status == 200
                assert (await second.json())["content"][0]["text"] == "ok"


@pytest.mark.parametrize(
    ("path", "body", "message_of"),
    [
        (
            "/v1/responses",
            {"model": "gpt-4o", "input": "hi"},
            lambda b: b["error"]["message"],
        ),
        (
            "/v1/chat/completions",
            {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            lambda b: b["error"]["message"],
        ),
        (
            "/v1/messages",
            {
                "model": "claude-x",
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}],
            },
            lambda b: b["type"] == "error" and b["error"]["message"],
        ),
        (
            "/v1beta/models/gemini-2.5-pro:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            lambda b: (
                b["error"]["status"] == "INVALID_ARGUMENT" and b["error"]["message"]
            ),
        ),
    ],
)
async def test_failed_request_is_answered_and_the_proxy_keeps_serving(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    body: dict[str, Any],
    message_of: Any,
) -> None:
    """A request that fails in the proxy gets an error response; the next is served."""

    def no_exit(status: int) -> None:
        raise AssertionError(f"model proxy exited with status {status}")

    monkeypatch.setattr(os, "_exit", no_exit)
    calls = 0

    async def mock_service(method: str, **params: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise Exception("service request failed")
        return {"served": True}

    async with _proxy_with_service(mock_service) as base_url:
        async with ClientSession() as session:
            async with session.post(f"{base_url}{path}", json=body) as first:
                assert first.status == 400
                assert message_of(await first.json()) == (
                    "Model proxy error: service request failed"
                )
            async with session.post(f"{base_url}{path}", json=body) as second:
                assert second.status == 200
                assert await second.json() == {"served": True}


@pytest.mark.parametrize(
    ("reply", "written"),
    [("Terminating: Judge flagged the response.", False), ("Unknown method", True)],
)
async def test_failed_request_traceback_is_written_unless_the_sample_is_ending(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reply: str,
    written: bool,
) -> None:
    """An error reply is written to stderr, except one that ends the sample."""
    monkeypatch.setattr(
        proxy_module, "_bridge_model_service_service_dir", lambda subdir: tmp_path
    )
    (tmp_path / "req.json").write_text(json.dumps({"id": "req", "error": reply}))

    async def reply_service(method: str, **params: Any) -> Any:
        return proxy_module._read_bridge_model_service_response("req", method)[1]

    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    async with _proxy_with_service(reply_service) as base_url:
        async with ClientSession() as session:
            async with session.post(
                f"{base_url}/v1/chat/completions", json=body
            ) as response:
                assert response.status == 400
                assert (await response.json())["error"]["message"] == (
                    f"Model proxy error: {reply}"
                )

    assert (reply in capsys.readouterr().err) is written


async def test_request_file_that_cannot_be_written_is_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A partly written request file is removed; the next request is served."""
    for subdir in ("requests", "responses"):
        (tmp_path / subdir).mkdir()
    monkeypatch.setattr(
        proxy_module,
        "_bridge_model_service_service_dir",
        lambda subdir: tmp_path / subdir,
    )
    real_dump = json.dump
    writes = 0

    def dump(obj: Any, fp: Any) -> None:
        nonlocal writes
        writes += 1
        if writes == 1:
            fp.write('{"id": "')
            raise OSError(errno.ENOSPC, "No space left on device")
        real_dump(obj, fp)
        # the service's answer
        response = {"id": obj["id"], "result": {"served": True}}
        (tmp_path / "responses" / f"{obj['id']}.json").write_text(json.dumps(response))

    monkeypatch.setattr(json, "dump", dump)
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    url = "/v1/chat/completions"
    async with _proxy_with_service(
        proxy_module._call_bridge_model_service_async
    ) as base_url:
        async with ClientSession() as session:
            async with session.post(f"{base_url}{url}", json=body) as first:
                assert first.status == 400
            assert list((tmp_path / "requests").iterdir()) == []
            async with session.post(f"{base_url}{url}", json=body) as second:
                assert second.status == 200
                assert await second.json() == {"served": True}

    [request] = (tmp_path / "requests").iterdir()
    assert json.loads(request.read_text())["method"] == "generate_completions"


@pytest.mark.asyncio
async def test_anthropic_streaming_provider_error_emits_sse_error() -> None:
    """The Anthropic streaming path forwards the error as an SSE error event."""
    body = {
        "model": "claude-x",
        "max_tokens": 8,
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    }
    async with _proxy_with_service(_error_service(429, "overloaded")) as base_url:
        async with ClientSession() as session:
            async with session.post(f"{base_url}/v1/messages", json=body) as response:
                assert response.status == 200
                text = await response.text()
    assert "event: message_start" in text
    assert "event: error" in text
    assert "rate_limit_error" in text
    assert "overloaded" in text


# (forwarded provider HTTP status, the Anthropic error type a bridged client must
# observe). 409 conflicts and 504 deadlines were surfacing as `api_error`, i.e. as
# server failures, which a streaming client can only read from this type because
# the HTTP status is already 200 by then. 422 pins the unlisted-4xx fallback; 503
# is the control that a real server error still reports `api_error`.
_ANTHROPIC_WIRE_ERROR_TYPES: list[tuple[int, str]] = [
    (409, "conflict_error"),
    (504, "timeout_error"),
    (402, "billing_error"),
    (422, "invalid_request_error"),
    (503, "api_error"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "expected_type"), _ANTHROPIC_WIRE_ERROR_TYPES)
@pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
async def test_anthropic_sdk_observes_the_providers_error_type(
    status: int, expected_type: str, stream: bool
) -> None:
    """A real Anthropic SDK client reads the provider's own error classification.

    The proxy serializes the error body itself, so the host-side tests cannot see
    what a client is told. Non-streaming clients also see the HTTP status; a
    streaming client has already received a 200 and `message_start`, so the SSE
    `error` event's `type` is the only classification it gets -- an `api_error`
    there turns a conflict or a deadline into a server failure.
    """
    message = f"provider said {status}"
    async with _proxy_with_service(_error_service(status, message)) as base_url:
        client = AsyncAnthropic(api_key="test", base_url=base_url, max_retries=0)
        request: dict[str, Any] = {
            "model": "claude-x",
            "max_tokens": 8,
            "messages": [{"role": "user", "content": "hi"}],
        }
        with pytest.raises(APIStatusError) as exc_info:
            if stream:
                async with client.messages.stream(**request) as events:
                    async for _ in events:
                        pass
            else:
                await client.messages.create(**request)

    body = exc_info.value.body
    assert isinstance(body, dict)
    assert body["error"]["type"] == expected_type
    assert body["error"]["message"] == message
    if not stream:
        assert exc_info.value.status_code == status


# ---------- No cross-origin access ----------


def _assert_no_cross_origin_headers(headers: Any) -> None:
    """The proxy has no browser clients, so no response may grant cross-origin access."""
    offending = [k for k in headers if k.lower().startswith("access-control-")]
    assert offending == [], offending


_BROWSER_HEADERS = {"Origin": "http://example.test"}


@pytest.fixture
async def proxy_server_recording_bridge() -> AsyncGenerator[
    tuple[str, list[tuple[str, dict[str, Any]]]], None
]:
    """The model proxy over a bridge stub that records every call it receives."""
    from inspect_sandbox_tools._agent_bridge.proxy import model_proxy_server

    calls: list[tuple[str, dict[str, Any]]] = []

    async def recording_bridge(method: str, **params: Any) -> dict[str, Any]:
        calls.append((method, params))
        return {"error": {"message": "unexpected bridge call"}}

    server = await model_proxy_server(
        port=0, call_bridge_model_service_async=recording_bridge
    )
    server.server = await asyncio.start_server(
        server._handle_client, server.host, server.port
    )
    port = server.server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", calls
    finally:
        server.server.close()
        await server.server.wait_closed()


_POST_ROUTES = [
    "/v1beta/models/inspect:generateContent",
    "/models/inspect:generateContent",
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/mcp/test-server",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _POST_ROUTES)
async def test_preflight_free_post_never_reaches_the_bridge(
    proxy_server_recording_bridge: tuple[str, list[tuple[str, dict[str, Any]]]],
    path: str,
) -> None:
    """A cross-origin POST a browser sends without a preflight is rejected unserved.

    `fetch(url, {mode: "no-cors", method: "POST", body: "{}"})` arrives with a
    `text/plain` content type. The Google routes take the model from the URL,
    so without this check they would generate on such a request.
    """
    base_url, calls = proxy_server_recording_bridge
    headers = {**_BROWSER_HEADERS, "Content-Type": "text/plain;charset=UTF-8"}
    async with ClientSession() as session:
        async with session.post(
            f"{base_url}{path}", data=b"{}", headers=headers
        ) as response:
            assert response.status == 415
            _assert_no_cross_origin_headers(response.headers)
            body = await response.json()
            assert body["error"]["code"] == 415
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _POST_ROUTES)
@pytest.mark.parametrize("data", [b"", b"[]", b"not json"])
async def test_json_post_without_object_body_never_reaches_the_bridge(
    proxy_server_recording_bridge: tuple[str, list[tuple[str, dict[str, Any]]]],
    path: str,
    data: bytes,
) -> None:
    """A JSON POST whose body is empty, not an object, or unparseable is rejected."""
    base_url, calls = proxy_server_recording_bridge
    headers = {"Content-Type": "application/json"}
    async with ClientSession() as session:
        async with session.post(
            f"{base_url}{path}", data=data, headers=headers
        ) as response:
            assert response.status == 400
            body = await response.json()
            assert body["error"]["code"] == 400
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/mcp/test-server"])
async def test_options_request_is_refused_without_cross_origin_grant(
    proxy_server: tuple[AsyncHTTPServer, str], path: str
) -> None:
    """OPTIONS (a browser preflight) gets 405 naming the served methods, and no grant."""
    _, base_url = proxy_server
    headers = {**_BROWSER_HEADERS, "Access-Control-Request-Method": "POST"}
    async with ClientSession() as session:
        async with session.options(f"{base_url}{path}", headers=headers) as response:
            assert response.status == 405
            assert response.headers["Allow"] == "GET, POST"
            _assert_no_cross_origin_headers(response.headers)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/v1/chat/completions",
            {
                "model": "gpt-4o",
                "messages": [{"role": "user", "content": "Hello"}],
            },
        ),
        (
            "/mcp/test-server",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        ),
    ],
)
async def test_json_post_with_origin_has_no_cross_origin_headers(
    proxy_server: tuple[AsyncHTTPServer, str], path: str, body: dict[str, Any]
) -> None:
    """A JSON POST carrying an Origin header is served without a cross-origin grant."""
    _, base_url = proxy_server
    async with ClientSession() as session:
        async with session.post(
            f"{base_url}{path}", json=body, headers=_BROWSER_HEADERS
        ) as response:
            assert response.status == 200
            _assert_no_cross_origin_headers(response.headers)
            await response.json()


@pytest.mark.asyncio
async def test_streamed_response_has_no_cross_origin_headers(
    proxy_server: tuple[AsyncHTTPServer, str],
) -> None:
    """An SSE response streamed by the proxy carries no cross-origin grant."""
    _, base_url = proxy_server
    body = {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "Hello"}],
        "stream": True,
    }
    async with ClientSession() as session:
        async with session.post(
            f"{base_url}/v1/chat/completions", json=body, headers=_BROWSER_HEADERS
        ) as response:
            assert response.status == 200
            assert response.headers["Content-Type"].startswith("text/event-stream")
            _assert_no_cross_origin_headers(response.headers)
            text = await response.text()
    assert "data: [DONE]" in text


@pytest.mark.asyncio
async def test_relayed_upstream_response_has_no_cross_origin_headers(
    http_server: tuple[AsyncHTTPServer, str],
) -> None:
    """A response relayed verbatim from an upstream carries no cross-origin grant."""
    server, base_url = http_server
    upstream_body = b"relayed body"

    @server.route("/relay", method="GET")
    async def relay_handler(_request: dict[str, Any]) -> dict[str, Any]:
        reader = asyncio.StreamReader()
        reader.feed_data(upstream_body)
        reader.feed_eof()
        return {
            "_relay": {
                "status": 200,
                "reason": "OK",
                "headers_list": [
                    ("Content-Type", "text/plain"),
                    ("Content-Length", str(len(upstream_body))),
                ],
                "reader": reader,
                "content_length": len(upstream_body),
            }
        }

    async with ClientSession() as session:
        async with session.get(
            f"{base_url}/relay", headers=_BROWSER_HEADERS
        ) as response:
            assert response.status == 200
            assert await response.read() == upstream_body
            _assert_no_cross_origin_headers(response.headers)


_CLIENT_HEADERS = {
    "OpenAI-Organization": "org-from-sandbox",
    "OpenAI-Project": "proj-from-sandbox",
    "X-Client-Header": "client-header-value",
    "Accept-Encoding": "br",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "method"),
    [
        (
            "/v1/chat/completions",
            {"model": "inspect", "messages": [{"role": "user", "content": "hi"}]},
            "generate_completions",
        ),
        (
            "/v1/responses",
            {"model": "inspect", "input": "hi"},
            "generate_responses",
        ),
        (
            "/v1/messages",
            {
                "model": "inspect",
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "hi"}],
            },
            "generate_anthropic",
        ),
        (
            "/v1beta/models/inspect:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            "generate_google",
        ),
    ],
)
async def test_proxy_leaves_client_header_policy_to_host(
    proxy_server_recording_bridge: tuple[str, list[tuple[str, dict[str, Any]]]],
    path: str,
    body: dict[str, Any],
    method: str,
) -> None:
    """Client headers go to the host's filter, never into the request body.

    On the host, `filter_sandbox_client_headers` forwards only `Accept-Encoding`
    and the headers the eval lists in `forward_client_headers`, so the tenant
    and custom headers here are dropped there. The Google route passes none.
    """
    base_url, calls = proxy_server_recording_bridge
    async with ClientSession() as session:
        async with session.post(
            f"{base_url}{path}", json=body, headers=_CLIENT_HEADERS
        ) as response:
            await response.read()

    [(call_method, params)] = calls
    assert call_method == method
    body_sent = json.dumps(params["json_data"])
    for name, value in _CLIENT_HEADERS.items():
        assert name.lower() not in body_sent.lower()
        assert value not in body_sent
    if method == "generate_google":
        assert "headers" not in params
    else:
        headers = params["headers"]
        for name, value in _CLIENT_HEADERS.items():
            assert headers[name.lower()] == value
