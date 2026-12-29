import json
from typing import Any

import pytest
from test_helpers.utils import skip_if_no_docker

from inspect_ai import Task, eval
from inspect_ai.agent import sandbox_agent_bridge
from inspect_ai.dataset import Sample
from inspect_ai.model import (
    ChatMessage,
    GenerateConfig,
    GenerateInput,
    Model,
    ModelOutput,
)
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.util import sandbox

# Longer than one text delta (48 characters).
REPLY = "The reply is long enough to be split over several text deltas: é."

# Posts each [path, body] in argv[2] to the proxy at argv[1] and prints each
# response as [status, content type, text]. The bridge does not wait for the
# proxy to listen, so refused connections are retried for up to 15 seconds.
_CLIENT = """
import json, sys, time, urllib.error, urllib.request
deadline = time.monotonic() + 15

def send(request):
    while True:
        try:
            return urllib.request.urlopen(request)
        except urllib.error.HTTPError as ex:
            return ex
        except urllib.error.URLError as ex:
            refused = isinstance(ex.reason, ConnectionRefusedError)
            if not refused or time.monotonic() > deadline:
                raise
            time.sleep(0.1)

results = []
for path, body in json.loads(sys.argv[2]):
    response = send(
        urllib.request.Request(
            f"http://127.0.0.1:{sys.argv[1]}{path}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
    )
    results.append(
        [response.status, response.headers["Content-Type"], response.read().decode()]
    )
print(json.dumps(results))
"""


class _OverloadedError(Exception):
    status_code = 529


async def _reply_or_fail(
    model: Model,
    messages: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice | None,
    config: GenerateConfig,
) -> ModelOutput | GenerateInput | None:
    if messages[-1].text == "fail":
        raise _OverloadedError("provider overloaded")
    return ModelOutput.from_content("mockllm/model", REPLY)


def _requests(text: str) -> list[tuple[str, dict[str, Any]]]:
    messages = [{"role": "user", "content": text}]
    return [
        (
            "/v1/chat/completions",
            {"model": "inspect", "stream": True, "messages": messages},
        ),
        ("/v1/responses", {"model": "inspect", "stream": True, "input": messages}),
        (
            "/v1/messages",
            {
                "model": "inspect",
                "stream": True,
                "max_tokens": 100,
                "messages": messages,
            },
        ),
        (
            "/v1beta/models/inspect:streamGenerateContent",
            {"contents": [{"role": "user", "parts": [{"text": text}]}]},
        ),
    ]


def _events(stream: str) -> list[Any]:
    """The JSON payloads of a server-sent event stream (`[DONE]` kept as text)."""
    data = [
        line.removeprefix("data: ")
        for line in stream.splitlines()
        if line.startswith("data: ")
    ]
    return [item if item == "[DONE]" else json.loads(item) for item in data]


@skip_if_no_docker
@pytest.mark.slow
def test_sandbox_bridge_streams_each_api_and_forwards_provider_errors() -> None:
    """The proxy in the built sandbox-tools binary streams and formats errors."""
    results: list[tuple[int, str, str]] = []

    @solver
    def bridge_solver() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            async with sandbox_agent_bridge(filter=_reply_or_fail) as bridge:
                requests = json.dumps([*_requests("hi"), *_requests("fail")])
                result = await sandbox().exec(
                    ["python3", "-c", _CLIENT, str(bridge.port), requests], timeout=60
                )
                assert result.success, result.stderr
                results.extend(json.loads(result.stdout))
            return state

        return solve

    log = eval(
        Task(dataset=[Sample(input="x")], solver=bridge_solver(), sandbox="docker"),
        model="mockllm/model",
    )[0]
    assert log.status == "success", log.error

    chat, responses, anthropic, google, *errors = results
    for status, content_type, _ in (chat, responses, anthropic, google):
        assert status == 200
        assert content_type == "text/event-stream; charset=utf-8"

    *chunks, done = _events(chat[2])
    assert done == "[DONE]"
    deltas = [chunk["choices"][0]["delta"].get("content", "") for chunk in chunks]
    assert "".join(deltas) == REPLY

    events = _events(responses[2])
    assert events[0]["type"] == "response.created"
    assert events[-1]["type"] == "response.completed"
    deltas = [e["delta"] for e in events if e["type"] == "response.output_text.delta"]
    assert len(deltas) > 1 and "".join(deltas) == REPLY

    events = _events(anthropic[2])
    assert events[0]["type"] == "message_start"
    assert events[-1]["type"] == "message_stop"
    deltas = [e["delta"]["text"] for e in events if e["type"] == "content_block_delta"]
    assert len(deltas) > 1 and "".join(deltas) == REPLY

    [chunk] = _events(google[2])
    assert chunk["candidates"][0]["content"]["parts"][0]["text"] == REPLY

    # Anthropic's stream has started by the time the error is known, so its error
    # is an event after a 200; the other APIs answer with the provider's status.
    chat, responses, anthropic, google = errors
    for status, _, body in (chat, responses):
        assert status == 529
        assert json.loads(body)["error"]["type"] == "api_error"
        assert "provider overloaded" in json.loads(body)["error"]["message"]
    assert anthropic[0] == 200
    # A slow reply puts pings between the two.
    start, *pings, error = _events(anthropic[2])
    assert start["type"] == "message_start"
    assert all(ping["type"] == "ping" for ping in pings)
    assert error["type"] == "error"
    assert error["error"]["type"] == "overloaded_error"
    assert google[0] == 529
    assert json.loads(google[2])["error"]["code"] == 529
