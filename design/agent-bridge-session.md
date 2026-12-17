# Agent Bridge Sessions: Caller-Supplied Transports for the Sandbox Bridge

## Overview

`sandbox_agent_bridge()` does two jobs today: it is Inspect's side of the
bridge (model routing, filters, approval, limits, recording, the tracked
agent state) and it is one particular transport (an HTTP proxy in the
sandbox that relays requests through a file queue). This design makes the
Inspect side available on its own. A new public async context manager, `agent_bridge_session()`,
opens the Inspect side alone and yields a session whose methods each take
one parsed model request body (an OpenAI Chat Completions, OpenAI
Responses, Anthropic Messages or Google `generateContent` body) and return
the response to send back, success or error, in that API's own format. A caller-supplied transport receives requests however it
likes, passes them to the session, and relays the answers. For clients
that ask for a streamed reply, a public helper turns a complete successful
response into that API's server-sent events, as the sandbox proxy does
today.

The session keeps every restriction and guarantee the sandbox bridge has
today: the same withheld capabilities, model selection, header filtering
and media rules, the sample's approvers, limits and transcript, response
filters, and an approver's `terminate` still ends the sample while the
solver runs; in other phases of a sample the session behaves as the
sandbox bridge does there today. (As
anywhere in Inspect, a generation cancelled mid-call is not counted in
reported usage and cost; see [Cancellation](#cancellation).) That holds
for any transport, provided code around the session lets the error it
raises propagate: the session tracks the handler calls in flight, and when
its block exits it cancels them and waits for them before deciding what to
raise. Handlers never raise a sample-ending error: the session answers the
request with an error response and ends the sample itself by raising the
error when its block exits. The session is built from the same functions
`sandbox_agent_bridge()` uses today, imported from where they are. The
host side of `sandbox_agent_bridge()` is not changed; its proxy takes its
error bodies and event synthesis from a module it now shares with the
session, unchanged in behaviour, which needs a sandbox-tools release.

## Why

[UKGovernmentBEIS/inspect_ai#6485](https://github.com/UKGovernmentBEIS/inspect_ai/issues/6485)
asks to reuse the bridge through another transport: first a more
restrictive file-based one that shrinks what runs in the sandbox, later
perhaps an HTTP transport whose request parsing runs outside the sandbox.

Today that means building on private functions. The request processing is
reachable only through `SandboxAgentBridge` (`ai/agent/_bridge/sandbox/types.py`)
plus the method closures in `ai/agent/_bridge/sandbox/service.py`
(`_forward_provider_errors`, `generate_completions`, ...), and the parts
that make the bridge safe to use in an eval are in
`sandbox_agent_bridge()` itself: the failure monitor, the kept-limit
handling after the agent unwinds, the termination path. A transport
author who copies that plumbing gets it wrong or falls behind it, and an
approver's `terminate` or a `fail_on_refusal` refusal that the copy
mishandles silently stops ending the sample.

## Goals and non-goals

Goals:

- A public `agent_bridge_session()` that sets up the bridge's host side
  without starting a transport, configured with every
  `sandbox_agent_bridge()` parameter that is not about the proxy or about
  bridged host tools.
- One handler per model API the proxy serves today, taking a parsed body
  and returning the response (status and JSON body) to relay, errors
  included.
- The same restrictions, recording and sample-ending behaviour for every
  transport, owned by the session rather than by each transport.
- A public helper that turns a complete response into its API's
  server-sent events for all four APIs, so a transport can serve clients
  that stream by default (Claude Code, Codex, the Gemini CLI) with no
  proxy in the sandbox.
- `sandbox_agent_bridge()` unchanged in behaviour; the session reuses the
  functions it is built from rather than copying them, and the proxy and
  the host share one copy of the per-API error bodies and event synthesis.

Non-goals:

- Rebuilding `sandbox_agent_bridge()` on the session (see Not this
  design).
- A `transport=` parameter on `sandbox_agent_bridge()` or a public
  transport interface. The issue leaves this for later; a transport wraps
  the session in its own context manager (see Not this design).
- Token-by-token streaming. Handlers return complete responses, and the
  stream helper builds its events from them, as the proxy does today.
- Authentication, request size limits, timeouts and concurrency limits:
  these are the transport's job (see Security).
- A file-based or any other new transport.
- Public handlers for bridged host tools (`list_tools`, `call_tool`) and a
  `bridged_tools` parameter on the session; see Not this design.
- Request-format checks beyond what the host's translation already does
  (the issue gives format checks to the transport, model values
  included).
- Limit scopes opened by the transport around handler calls; they are
  refused (see [Limits](#limits)).
- Custom transports under a tamper-evident log store; a session refuses to
  start while one is active (see
  [Compatibility and migration](#compatibility-and-migration)).
- Calling handlers from another thread or event loop.

## Current behaviour

### What `sandbox_agent_bridge()` does

The architecture, components and lifecycle are described in
[agent-bridge-trust-model.md](agent-bridge-trust-model.md#components) and
[its Lifecycle section](agent-bridge-trust-model.md#lifecycle). The
diagram shows how the pieces are put together today and which task each
runs in. The model processing is reachable through private functions or
the file queue, and the supervision runs only inside
`sandbox_agent_bridge()`:

```mermaid
flowchart TB
    subgraph sandbox["sandbox"]
        AGENT["bridged agent<br/>(process started with sandbox().exec())"]
        PROXY["model proxy, tools user<br/>(exec_remote process)<br/>HTTP, SSE, per-API error bodies"]
        QUEUE[("file queue<br/>requests/ responses/")]
    end
    subgraph host["Inspect host: sandbox_agent_bridge() block"]
        BODY["agent's task: the block body<br/>under untracked_sandbox_execs()"]
        subgraph tg["bridge task group"]
            SVC["sandbox_service task<br/>polls the queue"]
            REQ["one task per request (service task group)<br/>_forward_provider_errors(generate_*)<br/>list_tools, call_tool"]
            MONP["_monitor_proxy task"]
            MONF["_monitor_failure task"]
        end
        BRIDGE["SandboxAgentBridge<br/>routing, header and media rules, translation,<br/>filters, approval, limits, recording"]
        EXIT["block exit: _error_after_unwind<br/>requested failure or kept limits,<br/>termination wins"]
    end
    AGENT -->|"HTTP: model APIs, MCP"| PROXY
    PROXY -->|"write request, poll response"| QUEUE
    SVC -->|"exec: read and write files"| QUEUE
    SVC -->|"start"| REQ
    REQ --> BRIDGE
    REQ -.->|"request_fail"| MONF
    REQ -.->|"termination, raised out of the service task"| BODY
    MONF -.->|"cancel the block"| BODY
    MONP -.->|"watches"| PROXY
    MONP -.->|"proxy exits with a failure, or (inside an identity scope) before listening: raises, cancels the block"| BODY
    BODY -.->|"unwinds into"| EXIT
```

Its host-side work, apart from the sandbox, proxy and file queue
(`ai/agent/_bridge/sandbox/bridge.py`, `sandbox/service.py`,
`sandbox/types.py`, `sandbox/host_tool.py`):

- Refuses bridged tools under a tamper-evident store
  (`sample_record_writer().check_supported`). The in-process
  `agent_bridge()` is refused there outright (`in_process_bridge=True`),
  because an in-process agent runs its own tools outside `execute_tools()`
  and the boundary records the store relies on (see
  [tamper-evident-logs-findings.md](tamper-evident-logs-findings.md#supported-setups) and
  [Supported Setups](../docs/tamper-evident-logs.qmd#supported-setups)).
- Resolves the withheld-by-default capabilities (`resolve_bridge_web_search`,
  `resolve_bridge_code_execution`, `client_mcp_servers`), and constructs the
  `SandboxAgentBridge`, whose `AgentBridge` base keeps
  `allow_client_model_names` and `allow_remote_media` closed and whose
  constructor resolves `forward_client_headers`.
- Registers bridged tools (duplicate names refused, indistinct descriptions
  warned).
- Serves four generate methods, each wrapped in `_forward_provider_errors`:
  it runs the pre-dispatch limit check, refuses every request once a limit
  is kept, returns provider errors, kept limits and requested failures as a
  `{PROVIDER_ERROR_KEY: payload}` result, calls `bridge.request_fail` for
  errors that must end the sample (`ModelRefusalError`,
  `ResponseFilterError`, the sentinel sidecar's sample failures and
  `UnmeteredCallError`; the shared approval code in
  `agent/_bridge/_approval.py` also requests a `RuntimeError` failure for an
  invalid approver modification), and re-raises a termination. The
  completions, responses and anthropic methods filter client headers with
  `filter_sandbox_client_headers`; Google forwards none.
- Serves `list_tools` and `call_tool` (`execute_host_tool`, which consumes
  execution grants, records `ToolEvent`s and requests a failure for a tool
  bug).
- Runs the failure monitor (`_monitor_failure`) in its task group, so a
  requested failure cancels the agent; after the block, raises a requested
  failure or the kept limits in place of what the agent unwound with
  (`_error_after_unwind`); a termination that Inspect's control-flow
  search (`find_control_flow()` in `ai/util/_sandbox/service.py`) finds in
  the escaping exception wins over both. That search follows exception
  group leaves, explicit causes (`raise ... from`) and implicit context, so
  a termination survives a cleanup error raised while it was handled.
- Yields inside `untracked_sandbox_execs()`, so sandbox commands in the
  block are not known work.

A kept limit is raised only once the block exits. A limit scope opened
inside the block, around a request, has closed by then, so its owner never
sees the limit: a probe in review wrapped `_forward_provider_errors` calls
in `apply_limits([turn_limit(1)], catch_errors=True)` and found the scope
closed with `limit_error is None`, later requests refused, and the closed
scope's limit returned by `_error_after_unwind`. The sandbox service runs
its methods in tasks started before any such scope, so the sandbox bridge
never meets this case.

The proxy (`inspect_sandbox_tools/_agent_bridge/proxy.py`, shipped in the
sandbox tools binary) does the HTTP side: it refuses with a 400 a body without
`model`, or without `messages` (Chat Completions, Anthropic) or `input`
(Responses), and a Google path without a model, sets `parallel_tool_calls=False` on every chat
completions request, streaming or not (a workaround for the Codex CLI,
which concatenates the arguments of parallel tool calls it receives as a
stream), turns a
`PROVIDER_ERROR_KEY` result into each API's error body
(`_openai_error_body`, `_anthropic_error_body`, `_google_error_body`, with
400 when the host recovered no status), takes the Google model name from
the URL path, and implements MCP's JSON-RPC envelope around `list_tools`
and `call_tool`. The host ignores the `stream` field.

Streaming is synthesized in the proxy from the complete host response
(`model_proxy_server()`, one nested event generator per API), for a body
with `stream: true` and for Google's `:streamGenerateContent` path:
Chat Completions chunks ending in `[DONE]`, with a usage chunk when the
request's `stream_options.include_usage` asks for one; the Responses
event sequence through `response.completed`; one Google chunk; and the
Anthropic event sequence. For Chat Completions, Responses and Google an
error is answered as the JSON error body with its status, not as events.
Anthropic alone starts the stream before the host answers: it sends
`message_start` (with the request's `model`) at once and a `ping` every
five seconds while it waits, so a forwarded error result arrives as an
SSE `error` event after a 200. (A request missing a required field is
answered with a 400 before the stream starts, and an RPC failure that
ends the stream after `message_start` sends no `error` event.)

The proxy is part of the separately built sandbox-tools binary
(`src/inspect_sandbox_tools`, Python 3.10, standard library only) and
cannot import `inspect_ai`, which is why `PROVIDER_ERROR_KEY` is mirrored
as a literal in `ai/agent/_bridge/_errors.py`. The inspect_ai wheel
contains only `inspect_ai*` packages, and the sandbox-tools package is a
separate, unpublished project with its own dependencies (aiohttp, httpx,
jsonrpcserver, pydantic). The binary's builder (`build_executable.py` in
`ai/tool/_sandbox_tools_utils/`, run inside a container with the whole
repository mounted) copies `src/inspect_sandbox_tools` to `/tmp` and
installs that copy, but passes the bundler the package's entry script
from the mounted checkout. The repository identifies the binary's build
inputs in several places (`injectable_paths.txt`, provenance lists, CI
path filters); a change to any of them needs a
`sandbox_tools_version.txt` bump and published binaries, and CI refuses
symlinks inside the build inputs. The proxy's own
tests (`src/inspect_sandbox_tools/tests/agent_bridge/`) run from source,
with no build: CI's `sandbox-tools-unit` job checks out the repository,
installs the package with `uv pip install --no-deps
./src/inspect_sandbox_tools` into its own environment, without inspect_ai,
and runs them.

### Processing needs no sandbox

A throwaway spike (in the scratch directory, not committed) ran an eval on
`mockllm` whose solver constructed a `SandboxAgentBridge` with an
approval policy and called
`_forward_provider_errors(generate_completions(bridge), bridge)` directly
from the solver's task, with no sandbox, proxy or service. A plain request
returned a Chat Completions body and recorded a `ModelEvent`; a body whose
`messages` was a string returned a `PROVIDER_ERROR_KEY` result with no
status (the proxy would send it as a 400); a request whose response held a
tool call ran the approver, whose `terminate` decision was raised to the
solver and ended the sample with an `approval` event. So the processing
already runs from any task in the sample; what a transport cannot reach
today is the supervision around it.

## Design

### Public API

Exported from `inspect_ai.agent`:

```python
@contextlib.asynccontextmanager
async def agent_bridge_session(
    state: AgentState | None = None,
    *,
    model: str | None = None,
    model_aliases: dict[str, str | Model] | None = None,
    model_resolver: ModelResolver | None = None,
    filter: GenerateFilter | None = None,
    retry_refusals: int | None = None,
    compaction: CompactionStrategy | None = None,
    web_search: WebSearchProviders | bool | None = None,
    code_execution: CodeExecutionProviders | bool | None = None,
    client_mcp_servers: bool | None = None,
    model_event_sink: ModelEventSink | None = None,
    forward_generation_config: bool = False,
    approval: list[ApprovalPolicy] | None = None,
    checkpointer: Checkpointer | None = None,
    forward_client_headers: Mapping[str, Sequence[str]] | None = None,
    response_filter: ModelResponseFilter | None = None,
) -> AsyncIterator[AgentBridgeSession]: ...


class AgentBridgeSession:
    state: AgentState
    """The agent state tracked from traffic over the session."""

    def note_operator_message(self, message: ChatMessageUser) -> None: ...

    async def chat_completions(
        self, body: dict[str, JsonValue], headers: Mapping[str, str] | None = None
    ) -> AgentBridgeResponse: ...

    async def responses(
        self, body: dict[str, JsonValue], headers: Mapping[str, str] | None = None
    ) -> AgentBridgeResponse: ...

    async def anthropic_messages(
        self, body: dict[str, JsonValue], headers: Mapping[str, str] | None = None
    ) -> AgentBridgeResponse: ...

    async def google_generate_content(
        self, model: str, body: dict[str, JsonValue]
    ) -> AgentBridgeResponse: ...


@dataclass(frozen=True)
class AgentBridgeResponse:
    status: int
    """HTTP status to send: 200 on success, else an error status in 400-599."""

    body: dict[str, JsonValue]
    """Response body in the API's own format, an error body included."""

    @property
    def ok(self) -> bool:
        """True for a successful response (status 200)."""
        return self.status == 200


def agent_bridge_sse(
    api: Literal[
        "chat_completions", "responses", "anthropic_messages", "google_generate_content"
    ],
    request: dict[str, JsonValue],
    response: AgentBridgeResponse,
) -> Iterator[bytes]:
    """Server-sent events for a successful response to a streaming request."""
```

The parameters are `sandbox_agent_bridge()`'s minus `sandbox`, `port`,
`poll_timeout_recovery` and `bridged_tools`, with the same defaults and
meaning. `AgentBridgeSession` instances are made only by
`agent_bridge_session()`. `note_operator_message()` is the bridge's
existing `AgentBridge.note_operator_message()`, which the session
delegates to unchanged: a scaffold that forwards a human operator's
message through its own CLI calls it, and the next request the bridge
processes has its latest user message recorded with `source="operator"`,
as for any bridge. The method counts pending notifications and does not
match the message it is given: the next request consumes them all, and
several notifications before one request mark only its latest user
message. So the caller orders the notification just before the request
that carries the operator's message, with no other request in between
(a title request the scaffold sends first would take the mark). Without
the call the message is recorded with no source, as today.

`headers` are the client's request headers, one string value per name,
as any `Mapping[str, str]` (a `dict`, or a web framework's header mapping
such as `httpx.Headers`); every such mapping gets the same allowlist
filtering and forwarding as a `dict`, so the session forwards what the
sandbox bridge forwards: the headers and values `forward_client_headers`
allows, and the `Accept-Encoding` codings the host can decode (gzip, for
example), which `filter_sandbox_client_headers()` forwards even with an
empty allowlist and which `forward_client_headers` may not list. (The reused
`filter_sandbox_client_headers()` drops any input that is not a `dict`
today, so the session normalizes the mapping first.) The shared header
code's diagnostics, such as the warning for a dropped header value, name
the `forward_client_headers` option without naming
`sandbox_agent_bridge()`, so a session user is pointed at the option they
configure; today `bridge.py` hardcodes the sandbox bridge's name there,
and `bridge.py` is outside `ai/agent/_bridge/sandbox/`. The Google
handler's `model` argument is the model name the client put in the URL
path. That argument decides routing and the requested model the session
records, even when the body names a different `model`, as the proxy makes
the path's model authoritative today. The Google handler forwards no
headers, as today.

A transport is used like this, and wraps it in a context manager of its
own for eval authors, with the shape of `sandbox_agent_bridge()`:

```python
async with agent_bridge_session(approval=policies) as session:
    async with serve_my_transport(session) as endpoint:
        await sandbox().exec(["my-agent", "--base-url", endpoint.url])
    state = session.state
```

Entering the session requires an active eval sample: outside one
(`sample_active()` returns `None`), entry raises `RuntimeError` saying
`agent_bridge_session()` must be entered inside a sample, so a transport
cannot open a session at process or listener startup. Any phase of a
running sample is allowed.

The guarantees this design states (a termination ends the sample, limits
are kept and raised, requests are recorded as the sandbox bridge records
them) are for the solver phase. Recording is the existing bridge's
contract, not an event per handler call: the bridge's own generation
records a `ModelEvent` in the sample's transcript, or through
`model_event_sink` when one is given; a generation a request filter
makes itself records its `ModelEvent` in the transcript, outside the
sink, as the filter's own call; and a request refused before generation,
or one a request filter answers with a substitute output without
generating, records none. Outside the solver, a session's errors, limits
and recording follow that phase's existing handling, as for
`sandbox_agent_bridge()` today (decision: Ransom, 2026-12-10). Under the
tamper-evident store entry raises the store's `PrerequisiteError` (see
[Compatibility and migration](#compatibility-and-migration)).

### Example: a minimal file-based transport

This sketch illustrates the API: it is not hardened, it is not a transport
this design builds (the restricted file-based transport stays in
[Not this design](#not-this-design)), and it is not copied into the user
docs. It assumes a small process in the sandbox that the agent's client
uses as its base URL and that passes each request, as
`{"api", "body", "headers"}`, through a file queue. The queue I/O is left
as two placeholders, `receive_requests()` and `send_response()`, whose
docstrings say what a real transport must guarantee.

- The task group is opened inside the session block, so the transport's
  tasks end with the block. The session's guarantees do not depend on
  this: it cancels and waits for its own in-flight calls at exit (see
  [Where handlers run](#where-handlers-run)).
- Each request is its own task, so requests run concurrently.
- The transport does its own format checks (one API, no streaming, a
  non-empty model, header shape). A transport that serves streaming
  clients would pass a response whose `ok` is true through
  `agent_bridge_sse()` instead, and relay any other as JSON
  (see [Streaming](#streaming)).
- Handler calls are not wrapped in `try`/`except`: a handler raises only
  `RuntimeError` for misuse and cancellation, and both should propagate
  (see [Raised to the transport](#raised-to-the-transport)).
- `_refuse` builds the transport's own refusal; every other response is
  relayed as the session returned it.

```python
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import anyio
from anyio.abc import TaskGroup

from inspect_ai.agent import (
    AgentBridgeResponse,
    AgentBridgeSession,
    AgentState,
    agent_bridge_session,
)


def receive_requests() -> AsyncIterator[tuple[str, str]]:
    """Yield (id, raw text) for whole requests only; queue I/O never waits on the agent's subprocess slots."""
    ...


async def send_response(id: str, status: int, body: dict[str, Any]) -> None:
    """Write the reply for `id` atomically; queue I/O never waits on the agent's subprocess slots."""
    ...


@asynccontextmanager
async def file_agent_bridge(
    state: AgentState | None = None, **session_options: Any
) -> AsyncIterator[AgentBridgeSession]:
    """The transport's own context manager, shaped like sandbox_agent_bridge()."""
    async with agent_bridge_session(state, **session_options) as session:
        # Opened inside the session block, so the transport's tasks end with it.
        async with anyio.create_task_group() as tg:
            tg.start_soon(_poll, session, tg)
            try:
                yield session
            finally:
                tg.cancel_scope.cancel()


async def _poll(session: AgentBridgeSession, tg: TaskGroup) -> None:
    async for id, raw in receive_requests():
        tg.start_soon(_handle, session, id, raw)


async def _handle(session: AgentBridgeSession, id: str, raw: str) -> None:
    response = await _dispatch(session, raw)
    await send_response(id, response.status, response.body)


async def _dispatch(session: AgentBridgeSession, raw: str) -> AgentBridgeResponse:
    # Format checks are the transport's job; this one accepts one API, no streaming.
    try:
        request = json.loads(raw)
        api, body = request["api"], request["body"]
        headers = request.get("headers")
    except (ValueError, KeyError, TypeError):
        return _refuse("malformed request file")
    if api != "chat_completions":
        return _refuse(f"unsupported API: {api!r}")
    if not isinstance(body, dict) or body.get("stream"):
        return _refuse("expected a non-streaming request body")
    if not isinstance(body.get("model"), str) or not body["model"].strip():
        return _refuse("model is required")
    if headers is not None and not (
        isinstance(headers, dict) and all(isinstance(v, str) for v in headers.values())
    ):
        return _refuse("headers must map names to strings")

    # Not wrapped in try/except: a handler raises only RuntimeError for
    # misuse and cancellation, and both should propagate.
    return await session.chat_completions(body, headers)


def _refuse(message: str) -> AgentBridgeResponse:
    return AgentBridgeResponse(
        status=400,
        body={"error": {"message": message, "type": "invalid_request_error"}},
    )
```

Eval authors use it as they use `sandbox_agent_bridge()`:

```python
@agent
def my_agent() -> Agent:
    async def execute(state: AgentState) -> AgentState:
        async with file_agent_bridge(state, model="inspect") as bridge:
            await sandbox().exec(["my-agent", "--base-url", "http://localhost:8765/v1"])
        return bridge.state

    return execute
```

### Responses

Each handler returns one `AgentBridgeResponse` for every request it
handles, so the transport only relays it. Its `body` is detached and
JSON-normalized for all four APIs: a fresh value made only of JSON types
(string keys, lists, numbers, strings, booleans, `None`), sharing no
object with the bridge's tracked state, as the file queue's JSON round
trip guarantees the proxy today. The Chat Completions, Responses and
Anthropic translations already return `model_dump(mode="json")` output;
Google's returns a raw dictionary whose `functionCall.args` are the tool
call's own argument objects, so the session normalizes every body before
returning it.

A transport sends `status` as the HTTP status and `body` as JSON, as
given. Success is 200 with the API's response body, as the host returns
it to the proxy today (events for a streaming client come from
[the stream helper](#streaming)). Every error is the error body the proxy
builds today for that API from the same message and provider body, with
an error status in 400–599: the provider's status when it recovered one
in that range, 400 when none was recovered, and 502 (Bad Gateway) for any
other recovered value. A provider error can carry a status that is not an
HTTP error status: a native OpenAI `APIResponseValidationError` keeps the
200 of the response it could not parse, and the integer the forwarding
recovers can be 0 (an aiohttp redirect error) or 8 (a Google error code).
Sent as is, a 2xx error is read by the OpenAI and Anthropic SDKs as an
empty response or an empty stream, and other values make an invalid or
misleading status line (`HTTP/1.1 8`, a 101 or a 302) that some HTTP
servers refuse to send; the session maps them once, so `status == 200` (the `ok`
property) is the success signal and every status is safe to send. The
error body is built with the status the session returns, and the host's
warning for a mapped error keeps the provider's original value. The errors
are a provider error, a policy refusal (`BridgePolicyError`), a kept
limit, a requested failure and a termination (see
[Sample-ending errors](#sample-ending-errors)), a request conversion
error, and the closed session's 503.

The OpenAI and Anthropic SDKs retry a 408, 409, 429 or 5xx answer by
default (two retries, so up to three requests), and each retry is a fresh
bridged generation with its own usage, approval and recording, as when
the proxy relays such a provider status today. The session's answers differ from the proxy's in
two cases. A provider error whose recovered status is outside 400–599 is
sent by the proxy as is when it is nonzero (a 2xx, which is not retried,
or an invalid or misleading value) and as 400 when it is 0, where the
session sends 502, which is retried; the error body's type follows the
status, so it can differ too. And a forwarded Anthropic error result for
a streaming request is sent by the proxy as an SSE `error` event after a
200, which the SDK does not retry, where the session answers with the
error's own status, retried when it is one of those (a rate-limit 429 or
an overloaded 529, say). A
transport that does not want those retries sends
`x-should-retry: false` with its error responses; a 503 from a closed
session generates nothing when retried.

Request conversion errors are returned as API errors: a body the host's
translation cannot convert (a missing `messages`, for example) is
answered with a 400 whose message is the translation's error,
and the host logs a warning with its traceback, as for any non-provider
error. Conversion may change the body it is given (the Responses
translation fills in missing item IDs, for example), so a transport that
keeps the parsed body for logging or a retry passes the handler a copy.
Conversion does not validate the whole request, so transports must
validate their accepted format, including model values and message
shapes (a `messages` of `""` or `{}` converts to an empty conversation). For example, the
host converts a Chat Completions, Responses or Anthropic body whose
`model` is `null`, empty or whitespace (it coerces the value with `str()`)
and generates with whatever model the routing rules resolve that name to,
where the proxy refuses such a body with a 400. The session does not copy
the proxy's checks.

The error bodies come from the module the session shares with the proxy
(see [Streaming](#streaming)), so a scaffold sees the same error from
either transport.

### Streaming

`agent_bridge_sse()` turns a complete successful response into the
server-sent events the proxy sends today for the same response, for all
four APIs, no more: it inherits the proxy's known stream defects, whose
correction is separate work (see [Not this design](#not-this-design)). The transport decides that a request streams, as the proxy
does: a body with `stream: true` for Chat Completions, Responses and
Anthropic, and the `:streamGenerateContent` path for Google. It passes the
body to the handler unchanged (the host ignores `stream`), and then:

- when `response.ok` is true, sends status 200 with `Content-Type:
  text/event-stream; charset=utf-8` and `Cache-Control: no-cache`, and the
  bytes the helper yields, given the API, the request body it passed to
  the handler and the response;
- otherwise relays the JSON error response with its status, as for a
  non-streaming request. The helper raises `ValueError` if given an error
  response, so an error is never synthesized into a success stream.

The helper reads two things from the request body, as the proxy does:
Chat Completions' `stream_options.include_usage`, and Anthropic's `model`
for `message_start`. It does no I/O and calls no model; the events are
built only when the response is complete, so a client receives nothing
until the generation finishes (no keepalive events; see
[Not this design](#not-this-design)). For Anthropic this differs from the
proxy, which starts the stream and pings while it waits on the file queue:
through the helper, an Anthropic error is answered with its status and
JSON body before any event is sent.

**One copy, shared with the proxy.** The per-API error bodies and event
synthesis move out of `proxy.py` into one regular file in inspect_ai,
`ai/agent/_bridge/_wire.py` (decision: Ransom, 2026-12-17). It imports
only the standard library and runs on Python 3.10, so it is valid in both
packages; the session imports it as an ordinary inspect_ai module. The
proxy imports it as `inspect_sandbox_tools._agent_bridge.wire` and keeps
everything else (validation, the Codex workaround, its Anthropic early
start and pings, the HTTP server); its behaviour does not change. The
module reaches the proxy in two ways, and neither leaves a second copy in
the repository:

- **The binary.** The sandbox-tools build copies `_wire.py` into its
  staged copy of the package as
  `inspect_sandbox_tools/_agent_bridge/wire.py`, and the binary is
  bundled so that it holds the module (how the entry script and the
  staged copy agree is the implementing PR's), and a build whose bundle
  lacks it fails
  rather than shipping a proxy that cannot import. The file is a
  sandbox-tools build input, so every list and filter that identifies
  those inputs (injectable paths, provenance, CI triggers, the builder's
  source) includes it, and a change confined to it runs the same checks,
  version bump and release as a change to the proxy. The implementing PR
  makes those edits.
- **Source-level tests.** The proxy's source tests run without a build
  and without inspect_ai installed, so their `conftest.py` copies
  `_wire.py` from the checkout into the installed package as
  `_agent_bridge/wire.py`, a file on disk because some tests start the
  package's CLI as a subprocess. The in-tree path of that copy is
  gitignored. Running the package from source outside its tests is not
  supported: the proxy runs in a sandbox only as the built binary.

A published binary carries the module as of its release and inspect_ai as
of its own; the two never exchange these bodies or events, so a
difference between them changes nothing at runtime.

**The Codex workaround stays out of the session and the helper.** The
helper runs after the generation, so it cannot set
`parallel_tool_calls=False` on the request, and setting it in the session
would change the generation for every client of every transport. A
transport that serves the Codex CLI over Chat Completions sets it on the
body before calling the handler, as the proxy does; the user docs say so
beside the helper.

### Raised to the transport

A handler raises only:

- `RuntimeError` for misuse, before doing any work: a handler awaited on
  an event loop other than the one the session was entered on (another
  thread's, say), from a task whose active sample is not the one the
  session was entered in (another sample's, or none), or, on an open
  session, with active limits other than those active when the session
  was entered (see [Limits](#limits)), or with a model-call origin other
  than the one at entry (see [Where handlers run](#where-handlers-run)).
  Each of these has its own message.
- Cancellation, when the caller's scope is cancelled.

A closed session answers instead of raising: a call that the session
cancels when its block exits, and a call made after the session closed,
both return the same 503 error response (see
[Where handlers run](#where-handlers-run)). The checks run in this order:
event loop and sample, then closed, then limits and origin. So a stale session used
from another sample still raises, and a straggler from the session's own
sample gets the 503 rather than a limit error about scopes that closed
with the session.
So a transport needs no knowledge of Inspect's exception types: it relays
every response and lets the two raises propagate.

### Where handlers run

A handler runs in the task that awaits it. It must be awaited while the
session is open, on the session's event loop, in the sample the session
was entered in; a call on the wrong loop or from the wrong sample is
refused with a `RuntimeError` naming the rule, and a call after the
session closed gets the 503 response described below. A transport that serves several samples from one
listener routes each request to a task in the right sample.

A call is monitored as a call from the session's block would be. A
sentinel checks agent generations by the model-call origin of the code
making them (an agent turn while the solver runs, setup outside it), and
a task started before the solve (say, a listener started from an
`on_sample_start` hook) carries the setup origin even when its sample and
limits match the session's. The session records the origin at entry, and
a call whose origin differs is refused with a `RuntimeError` saying the
call must come from a task that has the context the session was entered
in (one started inside the session block), like the limit check; so no
call is generated in a phase the session's own block is not in. Matching
origin is a phase guard only: a sentinel's conversation history and the
prior decisions it sees follow the awaiting task's innermost agent span,
as approval policies and spans do, unless a `model_event_sink` selects
another span for the generation in its `on_start`, as it can natively;
so without such a sink a call from a task in another agent
span (a listener started before a nested `run()`, say) is checked against
that span's conversation, not the block's. A check of a tool result is
the exception: the bridge attributes it to the span that produced the
call, as it does for any bridge. Sentinel replay pairs a bridged result
with its call within one conversation, so a transport whose replay must
be complete keeps an agent's requests in one agent span; a conversation
whose requests move between spans is checked live but can lose those
result steps on replay.

The transport owns the tasks that await handlers; the session owns the
calls. Each call runs its work inside a cancel scope that the session
records while the call is in flight, nested in the awaiting task's own
context, so approval policies, limit checks, spans and the transport's
ability to cancel the call are as described here. On every path out of
the session block (normal exit, an error, the cancellation the session
uses to end the sample, an enclosing cancellation, native asyncio
cancellation included) the session, in order:

1. marks itself closed, so a later call gets the 503 response below;
2. cancels the calls still in flight;
3. waits, shielded from cancellation, until every one of them has
   finished, cleanup included;
4. only then checks its termination slot and applies the exit rules of
   [Sample-ending errors](#sample-ending-errors).

The guarantee is that every call has finished, and any termination it
recorded or that its escaping exception still holds is in the session's
slot, before the exit rules run; no call outlives the session and no such
termination is lost. The session takes these steps when
the block's unwinding reaches its exit, so cleanup the transport runs
inside the block comes first: a transport whose cleanup waits for its own
requests (a shielded graceful shutdown, say) delays the cutoff until they
end, and their results are recorded as usual.

A call cut off this way returns, rather than raises, an
`AgentBridgeResponse` with status 503 and the API's error body
saying the agent bridge session closed before the request completed; the
transport relays it if its own task is still running. A termination or
requested failure the call recorded before or during its cancellation is
in the session's state by step 4, so the exit rules apply to it: a
termination is raised, and a requested failure is raised when the block
is already unwinding with it and otherwise yields to a pending enclosing
cancellation (see [Sample-ending errors](#sample-ending-errors)). That includes a
termination that never reached the forwarder's own catch. Whenever a
call's work ends with an exception, cancellation included and whoever
cancelled it (the session at exit, a transport deadline, a client that
went away), the session searches that exception with
`find_control_flow()` before the call unregisters, records a termination
it finds in its slot and wakes the failure monitor, as for any other
termination (a request filter that raised `TerminateSampleError` and was
cancelled while awaiting cleanup leaves the termination in the
`CancelledError`'s context, say). The search finds only what that
history holds: a filter that runs work in nested tasks must let a
termination propagate out of them, because a task-group boundary that
answers the cancellation with a fresh `CancelledError` leaves the session
nothing to find, as it would leave nothing for the sample runner. The caller's own cancellation then
propagates as usual; only the session's cancellation is absorbed into
the 503. The termination and
requested-failure guarantees therefore hold for any transport, including
one whose handler tasks run on a server's own task group opened before
the session; they do not depend on how the transport cancels or joins its
tasks. A call whose cancelled work runs shielded cleanup (an approver's,
say) delays the session's exit until that cleanup finishes, as joining a
task group would. A transport still ends its own tasks when it closes, as
any async component does; a leftover task's next call gets the 503.

Handlers may be awaited concurrently, as the sandbox service dispatches
each queued request as its own task today.

Approval policies are those of the awaiting task's context, replaced
during each approval by `approval=` when it is a non-empty list, as for
the sandbox bridge (`bridge_approval_scope()`), whose service task holds
the context taken when the bridge was entered. `None` or an empty list
leaves the awaiting task's policies, or their absence, in force.

Working-time tracking during a handler call follows the awaiting task's
context, as approval policies, limit suspension and spans do. The session
yields inside `untracked_sandbox_execs()`, as the sandbox bridge does, so
sandbox commands the block body runs (the agent's launcher, say) are not
known work, and neither are sandbox commands a request or response filter
runs in a handler task started inside the block (see
[Compatibility and migration](#compatibility-and-migration) for the
cost). Generations are still known work, because they do not read that
flag. Approvers and sentinel monitors run inside `suspend_limits()` as
they do natively, and a suspension already active in the awaiting task
stays in force (see [Limits](#limits)).

### Cancellation

Cancelling a handler (a transport's own timeout, a client that went away)
cancels its generation as cancelling any sample subtask does, the same
path an in-process `agent_bridge()` takes when the scaffold's own task is
cancelled. What the bridge recorded before the cancellation stays, as it
does today for a response lost before it reached the scaffold. (Execution
grants for bridged host tools belong to `sandbox_agent_bridge()`, which
does not cancel its handlers this way.) A transport that
wants today's sandbox behaviour, where the proxy giving up does not stop
the host's work, does not cancel the handler.

Cancelling ends the handler's wait for its generation; provider work
already handed off keeps its native lifetime, as for any cancelled
generation. With `batch=True`, for example, a queued request can still be
submitted to the provider after its caller was cancelled. So a
transport's deadlines and concurrency caps bound the calls awaiting
generations, not provider work already queued or submitted.

A generation cancelled before it returns is an accounting undercount, not
a way around the limits. Inspect records token, cost and turn usage from
a generation's returned output, so a generation cancelled mid-call is not
in the reported usage and cost, although the provider may bill for it.
The agent gets no response for that request, so it gains nothing past its
limits. Once the generation has returned, its usage and turn are
recorded before the bridge runs its response filter and approvals, so a
call cancelled during those (a client that went away, say) is fully
charged although the client gets no response, and can use up the
allowance its next request would have had. This is
an existing limitation of Inspect's generation path, not new with the
session: a `time_limit` that cancels a generation mid-call leaves its
usage unrecorded the same way. With a custom transport the likely cause
is an ordinary scaffold's client-side timeouts and retries.

### Sample-ending errors

The session, not the transport, ends the sample. It owns a task group
around its `yield`, as `sandbox_agent_bridge()` does today, and these
rules hold for every transport:

- **Requested failures and terminations.** Every failure the reused
  request processing requests through `request_fail` (for example a refusal
  under `fail_on_refusal`, a `ResponseFilterError`, a sentinel sidecar's
  sample failure, an `UnmeteredCallError` or an approver's invalid
  modification), and a termination (an approver's `terminate`, too many
  consecutive rejections, a filter that terminates), are answered to the transport as an error response and cancel the block
  at once through the session's failure monitor; the session then raises
  the error in place of what the block unwound with, even when the agent
  returned normally first. That cancellation can cut off the transport's
  reply, as it can a requested failure's reply today. When both happen, a
  termination wins over a requested failure, whichever came first, as a
  termination in the escaping exception wins today. Calls still in
  flight are cut off at the exit as described in
  [Where handlers run](#where-handlers-run). Mechanism: a handler
  catches the termination `_forward_provider_errors` re-raises, records it
  in the session's own slot and passes it to the existing `request_fail`
  to wake the monitor; the session's exit, once its in-flight calls have
  finished, checks that slot first, so `request_fail` keeping the first
  error it is given changes nothing.
- **A termination wins over an enclosing cancellation.** Once a
  termination is recorded, the session raises it on every way out of the
  block, including an exit by cancellation from an enclosing scope (an
  `apply_limits([time_limit(...)], catch_errors=True)` around the agent
  whose timeout fires during teardown, say), so that scope does not absorb
  the cancellation and carry on with the sample, provided the code between
  them preserves the error (next rule). Today's rule of
  delivering a pending enclosing cancellation before the error the
  session raises (`_deliver_enclosing_cancellation` in
  `_error_after_unwind`) applies to kept limits and to a requested
  failure the monitor has not yet raised; a requested failure the block
  is already unwinding with is raised, as today. Mechanism: once its in-flight calls have finished, the session's
  exit checks its termination slot before anything else, on the
  cancellation path too; no timer.
- **A termination from the block wins too.** When no handler recorded a
  termination, an exception leaving the block in which Inspect's
  control-flow search (`find_control_flow()`) finds one (raised by native
  tool approval or a sentinel in the agent's own code, say) has that
  termination raised in place of requested failures and kept limits,
  wherever the search finds it: the exception itself, an exception group
  leaf, an explicit cause or an implicit context. This is the recognition
  `sandbox_agent_bridge()` applies to its escaping exception today.
- **Callers preserve the error.** The session ends the sample the way an
  agent does today: the error escapes as an ordinary exception and the
  sample runner handles it when it arrives (`TerminateSampleError` in
  `ai/_eval/task/run.py`); nothing else records it. Code between the
  session and the runner (the transport, agent wrappers) must not catch
  it, and must shield any cleanup that awaits in a `finally` or `except`
  while a cancellation may be pending: an unshielded await there lets the
  pending cancellation replace the exception, under asyncio and Trio
  alike, and an enclosing `apply_limits(..., catch_errors=True)` then
  catches its time limit and the sample continues. The session's guarantee
  stops at that boundary; where an enclosing caller replaces the
  exception, the sample is not ended, as for a `TerminateSampleError` an
  agent raises today. The sample runner does not enforce termination
  separately (decision: Ransom, 2026-12-09).
- **Enclosing cancellation** otherwise passes through unchanged, as
  today. That includes one that became pending while the session waited
  for its in-flight calls on an otherwise clean exit (an enclosing time
  limit that expires during the shielded wait, say): after the rules
  above, the session delivers it, so its owner sees it rather than the
  block returning normally.
- **Other errors** from the block propagate unchanged.

The session has one termination route, the failure monitor. The sandbox
dispatcher's route (answer with a `Terminating` reply, then raise out of
the service task) stays in `sandbox_agent_bridge()`, which this design
does not change.

<a id="limits"></a>**Limits.** When a generation raises a limit error, the
error is answered as an error response and kept; every later request is
refused with it. As natively, the generation that exactly uses up a
token, cost or turn allowance succeeds, and the next generation attempt
raises the limit error. That attempt can be inside the same handler call
(a refusal retry under `retry_refusals`, say), in which case that
request is answered with the limit error rather than the last permitted
generation's output; a time limit's deadline cancels instead (see
[Cancellation](#cancellation)). When
the block exits, the session raises the combined error of the kept limits,
with any limit the block unwound with added, so the scope that set each
limit (`run()`, the sample, an `apply_limits()` around the session) handles
it as for a native agent. This is `_error_after_unwind`'s rule today,
reused by the session.

That rule only reaches owners whose scopes are still open when the block
exits, so a handler runs only under the limit owners the session was
entered under. At entry the session records the innermost active limit
of each kind (token, cost, message, turn, time, working), none for a kind
with no active limit; a handler call whose innermost active limit of any kind is
not the recorded one raises `RuntimeError` before doing any work, saying
that limits for a bridged agent are set around the session. This holds whatever
task or listener the call comes through: a limit scope the transport
opened around the call is refused, and so is a call from a task started
before the session (say, a listener's) that lacks the session's limits,
which would not apply to it. A call from another sample, or from outside
any sample, is refused by the separate sample check (see
[Raised to the transport](#raised-to-the-transport)). A transport that wants per-request limits applies them as
its own checks before calling the handler. A limit entered inside the
session and closed before the call is not detected, and needs not be: it
was never active around the call, so nothing can keep it. Mechanism: each
limit kind's tree already holds its innermost node in the context
(`_Tree.get()` in `ai/util/_limit.py`); the check compares those six nodes
by identity. The entry check validates limit-node ownership only.
Suspension (`suspend_limits()` and the per-kind suspensions) follows the
awaiting task's ordinary Inspect context and is not compared with the
entry state, as for any other code that task runs.

### Ownership

The diagram shows the same view with the session: a session served by a
custom transport, beside an unchanged `sandbox_agent_bridge()`. Each
block has its own bridge state, failure monitor and exit; both call the
same existing code, which the session imports rather than copies, each
with its own state, so a requested failure reaches the monitor of the
block whose state recorded it.
Handlers run in the transport's tasks, wherever the transport started
them; the session tracks the calls in flight and cancels and waits for
them at exit.

```mermaid
flowchart TB
    subgraph s1["agent_bridge_session() block"]
        BODY1["agent's task: the block body<br/>under untracked_sandbox_execs()"]
        HANDLERS["handlers: chat_completions, responses,<br/>anthropic_messages, google_generate_content<br/>misuse checks, in-flight call tracking,<br/>returns AgentBridgeResponse"]
        STATE1["this session's bridge state"]
        MONF1["_monitor_failure task<br/>(session task group)"]
        EXIT1["session exit: termination, then<br/>_error_after_unwind"]
        subgraph custom["custom transport, opened inside the block"]
            RECV["receiver: request format, authentication,<br/>size, rate, timeouts, SSE through agent_bridge_sse()"]
            TTG["transport tasks: one per request,<br/>awaits a handler"]
        end
    end
    subgraph shared["existing functions, shared"]
        FWD["_forward_provider_errors(generate_*)<br/>and the bridge's processing code: routing, header<br/>and media rules, translation, filters, approval,<br/>limits, recording"]
    end
    subgraph s2["sandbox_agent_bridge() block, unchanged"]
        BODY2["agent's task: the block body<br/>under untracked_sandbox_execs()"]
        SSVC["sandbox_service dispatcher task<br/>and per-request tasks"]
        SMON["proxy injection, _monitor_proxy,<br/>identity-scope wait"]
        STOOLS["bridged tools: list_tools, call_tool"]
        STATE2["this bridge's state"]
        MONF2["_monitor_failure task"]
        EXIT2["block exit: _error_after_unwind,<br/>termination wins"]
    end
    CLIENT["client of the custom transport<br/>(agent in a sandbox, or elsewhere)"]
    SPROXY["model proxy and file queue<br/>in the sandbox"]
    CLIENT --> RECV
    BODY1 -->|"opens"| RECV
    RECV --> TTG
    TTG -->|"await handler"| HANDLERS
    HANDLERS -->|"calls, with its state"| FWD
    FWD -.->|"requested failure"| STATE1
    STATE1 -.-> MONF1
    HANDLERS -.->|"termination"| MONF1
    MONF1 -.->|"cancel the block"| BODY1
    BODY1 -.->|"unwinds into"| EXIT1
    SPROXY --> SSVC
    SSVC -->|"calls, with its state"| FWD
    SSVC --> STOOLS
    SSVC -.->|"termination, raised after the Terminating reply"| BODY2
    FWD -.->|"requested failure"| STATE2
    STATE2 -.-> MONF2
    MONF2 -.->|"cancel the block"| BODY2
    SMON -.->|"proxy exits with a failure, or (inside an identity scope) before listening"| BODY2
    BODY2 -.->|"unwinds into"| EXIT2
```

| Work | Owner |
|---|---|
| Model routing, header and media rules, withheld capabilities, translation, filters, approval, limits, recording, tracked state, checkpointing; provider-error forwarding, the four generate closures, the failure monitor and the exit rules | Existing code, shared: the bridge state classes, the bridge's `util` and per-API modules, and the standalone functions in `ai/agent/_bridge/sandbox/` (`_forward_provider_errors`, `generate_completions` and the other three, `_monitor_failure`, `_error_after_unwind`) |
| The session block, the four handlers, tracking and cancelling in-flight calls at exit, the termination route through the failure monitor and its precedence at exit, the misuse checks on each call, the entry refusals, `agent_bridge_sse()` | Session (new module `ai/agent/_bridge/session.py`) |
| Per-API error bodies and event synthesis, one copy | Shared module `ai/agent/_bridge/_wire.py`, imported by the session, and copied into the sandbox-tools binary by its build as `inspect_sandbox_tools/_agent_bridge/wire.py` for the proxy |
| Receiving requests, request format checks, authentication, size, rate, concurrency and timeout limits, deciding that a request streams and sending the events, the Codex workaround where it serves Codex, owning its tasks, process supervision, cleanup | Transport |

The host side of `sandbox_agent_bridge()` is not changed, and no file under
`ai/agent/_bridge/sandbox/` changes: it keeps its proxy wire format,
bridged tools, termination route and every entry context it has today. The
session imports the shared functions from where they are and uses a
`SandboxAgentBridge` as its bridge state, with its sandbox-only attributes
unused (the spike constructed one with no sandbox). So the session module
imports private names from the sandbox package; moving them to a shared
module belongs to the later rebuild of `sandbox_agent_bridge()` (see Not
this design).

### Cost check

- Handlers in the caller's task: no new mechanism; the spike shows the
  processing already runs there.
- Failure monitor, kept limits, exit rules, provider-error forwarding and
  the generate closures: the existing functions, reused unchanged. A
  termination from a public handler is kept in the session's own slot and
  wakes the same monitor through `request_fail`; the exit checks the slot
  first, so the monitor needs no change for a termination to win over an
  earlier requested failure.
- The session block itself: about the size of the supervision part of
  `sandbox_agent_bridge()`'s body (a task group, the monitor task, the
  exit handling), without the sandbox, proxy and bridged-tool parts.
- In-flight call tracking: a cancel scope per call in a set the session
  holds, and a shielded wait at exit. A throwaway spike (scratch
  directory, not committed) ran it under asyncio and Trio with the
  calling task on a task group opened before the session and an
  enclosing cancellation pending at exit: the call returned the cut-off
  response, a termination recorded in the call's shielded cleanup was in
  the slot when the wait ended, and a later call was refused (the spike
  predates the closed-session 503, which only changes what that later
  call gets). Retaining a termination from a cut-off call's escaping
  exception is one `find_control_flow()` call on that exception.
- Error bodies and streaming: no new synthesis. The proxy's existing code
  moves into the shared module and the session and the helper call it.
  The build gains one file copy, the build-input lists and filters one
  entry each, and the sandbox-tools tests' `conftest.py` one copy step
  (see [Streaming](#streaming)). The cost is a sandbox-tools release for a
  change that does not alter the proxy's behaviour.
- Response status: one mapping of the recovered error status into
  400–599, applied where the session builds the error body.
- Misuse checks: compare the running event loop and `sample_active()`
  with those recorded at entry, check a closed flag (answered with the
  503), then compare the innermost limit of each kind and the model-call
  origin, all from existing state.
- Response bodies: one JSON round trip per response, which the file
  queue already costs the sandbox bridge.
- Header diagnostics: one wording change in `bridge.py`.
- Entry refusals: a `sample_active()` check, and for the tamper-evident
  store one `check_supported` call at session entry, with
  a requirement of its own that names `agent_bridge_session()` in the
  refusal, as the existing ones name `agent_bridge()` and
  `sandbox_agent_bridge()`.

## Alternatives considered

**Run handlers in the session's own task group.** A handler would hand the
work to a dispatcher task the session starts at entry and wait for its
result, so every request runs with the session's entry context: its
sample, limits and approval policies, as the sandbox service's requests do
today. That would remove the per-call limit check. (Cancelling and
waiting for calls at exit does not need it: the chosen design does that
for calls running in the transport's tasks.) It costs a dispatcher and a
result channel per call, with edge cases of their own (a caller cancelled
as its answer arrives, the session closing with calls waiting); a limit a
transport opens around a call would be silently ignored rather than
refused, an `approval()` block around it would be ignored rather than
applied, and the transport could no longer stop a
generation by cancelling its call; and model events would be recorded
under the session's entry span rather than the caller's. It would not change how a termination
fares under an enclosing caller's cleanup, because the transport's frames
still enclose the session block. Declined (decision: Ransom, 2026-12-09,
confirmed 2026-12-10): with handlers in its own tasks the transport keeps
control of stopping its calls' generations (deadlines, concurrency caps,
a client that hangs up), within the provider path's own lifetime (see
[Cancellation](#cancellation)); a limit opened around a call is refused and an
`approval()` block opened around it applies (unless `approval=` replaces
it), rather than either being silently ignored; and the cost of cancelling
is the accounting described under [Cancellation](#cancellation) (an
undercount for a generation cancelled mid-call, a full charge for one
cancelled after it returned).
Which task runs a handler is public behaviour, so switching later changes
which approvers, limits and spans apply to existing transports.

**Rebuild `sandbox_agent_bridge()` on the session now.** One host-side
block for both, with the sandbox bridge reaching the session through a
private path. The rebuilt sandbox bridge would skip almost every public
feature: it needs the shipped proxy's wire format, bridged tools, its own
termination reply, and entry contexts the public session refuses (the
tamper-evident store, interim scoring, tests with no active sample). The
two would share only about 25 lines of skeleton beyond the functions both
already call, while the private path and its list of bypassed checks drew
review findings of their own. Deferred (decision: Ransom, 2026-12-10;
see Not this design).

**Raise a termination to the transport and keep it.** The handler would
raise `TerminateSampleError` so the transport could answer before letting
it propagate, as the sandbox dispatcher does; since a transport can catch
it (it is a `RuntimeError`), the session would also keep it, re-raise it on
later calls, cancel the block after a grace period and raise it at exit.
That is a second supervision mechanism beside the failure monitor, for a
cleaner last reply to a scaffold whose sample is ending. The failure
monitor already handles errors the transport cannot be trusted to
propagate.

**Raise a limit to an open handler-local scope.** The handler would raise
a limit entered within the session block to its caller, so the
transport's `apply_limits()` sees it. It adds a raise transports must
handle, and a limit error mixing local and outer limits would need
splitting between two owners. No transport needs per-request Inspect
limits, so the session refuses the case instead.

**Support custom transports under the tamper-evident store.** It would keep
the store available to sandboxed custom clients, but the session would need
a transport contract saying where the agent runs, enforcing the store's
refusal of in-process agents. That is interface and obligations beyond a
model-only session, for a combination no transport uses yet.

**Copy the proxy's required-field checks into the session.** Tidier 400
messages for transports that skip format checks, at the cost of three more
mirrored bodies; the host already answers such bodies with a 400.

**Return a structured error and let the transport format it.** Simpler for
the session, but every transport would re-implement four error formats
(the Anthropic one maps statuses to error types the SDK checks). The
session already knows the API, so it formats once.

**Raise provider errors as a typed exception.** Matches Python habits, but
the issue asks for errors returned for relay, and a returned value cannot
be confused with the sample-ending raises.

**Publish `SandboxAgentBridge` and the service closures as is.** No new
API, but transports would still have to rebuild the supervision, which is
the part they get wrong.

**A `transport=` parameter on `sandbox_agent_bridge()`.** Needs a public
transport protocol, and `sandbox`, `port` and `poll_timeout_recovery` do
not apply to every transport. It can be added later on top of the session.

**Leave stream handling to each transport.** Each transport whose clients
stream would rewrite the proxy's per-API event synthesis (most of
`model_proxy_server()`) or refuse those clients, and the HTTP transport
outside the sandbox that prompted the helper needs it from the outset.
Declined (decision: Ransom, 2026-12-17).

**A host-side copy of the event synthesis.** No sandbox-tools release, but
two copies of the same per-API code that drift apart; Ransom chose one
copy shared by both packages (decision: Ransom, 2026-12-17). A copy kept
identical by a CI check is still two files to edit.

Other ways to share the one module were weighed (decision: Ransom,
2026-12-17, choosing the copy into the binary at build time):

- **A git symlink in inspect_ai to a file in the sandbox-tools package.**
  The wheel stores the target's content, but a checkout made without
  symlink support (Git for Windows' default) gets a text file instead of
  the module, so the session would need a lazy import and contributors a
  setup step. A symlink the other way, inside the sandbox-tools package,
  is refused by CI's build-input check.
- **A byte-identical copy in each package, with a test that they are
  equal.** Simpler mechanics, but two files to edit for every change.
- **A setuptools `package-dir` mapping of the sandbox-tools file into the
  inspect_ai wheel.** Works in built wheels only, not in source runs
  (`PYTHONPATH=src`, uv's editable install).
- **Loading the file by its path at runtime.** Works in source checkouts
  only, not in an installed wheel.
- **inspect_ai importing `inspect_sandbox_tools` directly.** It is an
  unpublished separate project, the inspect_ai wheel ships only
  `inspect_ai*`, and it would bring aiohttp, httpx, jsonrpcserver and
  pydantic for a standard-library module.

**The Codex workaround in the helper or the session.** The helper runs
after the generation, so it cannot change the request. In the session it
would silently change the generation of every client, including clients
that handle parallel tool calls correctly; only the transport knows it
serves Codex.

## Compatibility and migration

No migration required.

- `sandbox_agent_bridge()`: the host side is not changed; no file under
  `ai/agent/_bridge/sandbox/` changes. The proxy's error bodies and event
  synthesis move into the shared module without a change in behaviour,
  and its RPC format does not change. This needs a sandbox-tools version
  bump and release; an inspect_ai that uses an older published binary
  behaves as today.
  Its header diagnostics name the `forward_client_headers` option without
  the function's name; the rule they report does not change.
- `AgentBridgeResponse.status` is always 200 or an error status in
  400–599, where the proxy relays a provider's recovered status as is;
  a provider error whose status was outside that range reaches a session
  client as 502, and a forwarded Anthropic streaming error as its HTTP status
  rather than an SSE event after 200, both of which SDKs retry when the
  status is 408, 409, 429 or 5xx (see [Responses](#responses)). New API, so no existing
  caller is affected.
- New public names in `inspect_ai.agent`: `agent_bridge_session`,
  `AgentBridgeSession`, `AgentBridgeResponse`, `agent_bridge_sse`.
  Additive.
- `agent_bridge()` (in-process) is unchanged.
- Working time: a sandbox command that a request or response filter runs
  in a handler task started inside the session block, which inherits
  `untracked_sandbox_execs()`, is untracked, where the sandbox bridge
  counts it as known work. A handler task started before the session (a
  listener, say) keeps its own context, so its filters' commands stay
  known work, as under the sandbox bridge. While a known wait is open in another task of the same
  sample, that command's time counts as waiting instead of working, so a
  working limit can fire slightly later than under the sandbox bridge;
  with no wait open, the time counts as working either way.
- Logs and checkpoints: no format change. The session records the same
  `ModelEvent`s and `ApprovalEvent`s the sandbox bridge records for model
  requests, and tracks the same checkpoint state, because it uses the
  same bridge state class, whose constructor registers every bridge
  checkpoint key (`bridge_messages` and `bridge_output` among them). Client tool calls stay proposals
  in `ModelEvent.output`; the session records no execution `ToolEvent`s,
  which the sandbox bridge records only from its bridged host-tool
  endpoints, outside this session. No viewer type changes.
- Tamper-evident stores: `agent_bridge_session()` refuses to start while
  the store is active, with the store's `PrerequisiteError` naming
  `agent_bridge_session()`, as `agent_bridge()` is refused (decision:
  Ransom, 2026-12-09). The refusal has `agent_bridge()`'s scope: it
  applies while the store's sample writer is present in the entering
  context. That rule and the active-sample entry requirement (see
  [Public API](#public-api)) are independent: where a sample is active
  but its writer has been cleared after the sample's closing record (the
  final sample end hooks, say), a session is not refused, as
  `agent_bridge()` is not. The store's Supported Setups documentation lists it
  with the other refused bridge setups. A session can
  serve an agent that runs its own tools in-process, outside the records
  the store relies on, and nothing in the session can tell where its
  transport's agent runs; supporting the store would need a transport
  contract for that. Adding support later is additive.
  `sandbox_agent_bridge()` keeps its store support, refusing only
  `bridged_tools`, as today.

## Security

The session's handlers take untrusted input: everything in a body, the
headers and the Google model name. All of
it reaches the same translation, routing and policy code the proxy's
requests reach today, so the session keeps the guarantees in
[agent-bridge-trust-model.md](agent-bridge-trust-model.md#what-it-guarantees):
the bridge does on the agent's behalf only what host configuration grants
(withheld web search, code execution and client MCP servers; model names
resolved by the routing rules with client-chosen names closed; only
allowed headers forwarded; no host fetch of non-inline media), every
generation goes through `bridge_generate()`, and approval runs before a
response is returned. A session runs no host tools, so a custom transport
adds no host tool execution. Request conversion errors are answered as
API errors and never end the sample or the session. Conversion does not
validate the whole request: a body it accepts that the proxy would refuse,
such as one with a `null` or empty `model`, is still served only by a
model the routing rules allow, so it widens nothing the host does, but a
transport that promises its clients a format must check that format
itself.

What the session does not do, and a transport must:

- **Authentication.** The session cannot tell who sent a request. Anyone
  the transport lets through drives the eval's model with the eval's
  credentials, within the configuration above. The sandbox bridge's
  peer check is described in
  [Sandbox identity scopes and the peer check](agent-bridge-trust-model.md#sandbox-identity-scopes-and-the-peer-check).
- **Resource limits.** Body size, request rate, concurrency and timeouts.
  The session processes what it is given. A handler cancelled mid-call
  leaves its generation out of reported usage and cost, an accounting
  undercount rather than a way past the limits; one cancelled after its
  generation returned is charged in full (see
  [Cancellation](#cancellation)).
- **Reply content.** Error bodies carry provider and Inspect messages, as
  the proxy's do; tracebacks stay in the host log, as today.

`agent_bridge_sse()` reads only the host's response and two fields of the
client's own request (`stream_options.include_usage` and Anthropic's
`model`, echoed back to that client in `message_start`, as the proxy does),
does no I/O and reaches no host processing.

A transport may refuse more than the session does (text-only requests, one
API), which narrows the surface further.

The trust model document gains the session as a second host-side entry
point beside `sandbox_agent_bridge()`, sharing its processing, with the
transport's duties above.

## Test environment

The session's own behaviour needs no network, Docker or provider: it can
be exercised inside an eval on `mockllm`, in the ordinary test job.

The implementation is agent code, so it runs the gated agent tests
locally with `pytest --runslow --runapi tests/agent/`, as AGENTS.md's
gated-test table says: Docker
running for the slow tests, and the provider keys the live cases check:
`OPENAI_API_KEY` and `ANTHROPIC_API_KEY` (some cases need both), and
`GOOGLE_API_KEY` for the Google bridge cases (without `--runapi` those
are skipped even with `--runslow`, and a missing key skips its cases).
The run's skip summary is checked, so a skipped API or provider path is
reported as not run rather than as validated. These include the existing sandbox bridge tests
(`test_bridge_tool_grants.py`, `test_bridge_provider_errors.py`,
`test_bridge_refusals.py`, `test_bridge_headers.py`,
`test_bridge_peer_check.py`, and others), whose Docker cases CI does not
run. The
session's own tests and the affected bridge tests run a second time with
`--runtrio` as well, as the repository's slow-tests guidance asks for
async plumbing; the Trio run has the same Docker and key prerequisites.

Moving the proxy's code into the shared module changes sandbox-tools
build inputs, so that step follows the sandbox-tools release process
([RELEASING.md](../src/inspect_sandbox_tools/design/RELEASING.md)): build
the `-dev` binaries (glibc and musl) and run
`pytest --runslow -m slow tests/tools/ -x` with Docker, as AGENTS.md's
table says. None of the existing bridge tests streams through a built
proxy (their Docker cases send non-streaming requests, and the provider
error, refusal and header cases use host-side or mocked paths), so the
validation of the rebuilt proxy also runs a `sandbox_agent_bridge()` in
Docker on those binaries with a streaming request for each of the four
APIs and a forwarded provider error, locally, like the other bridge
Docker tests. CI runs its existing jobs for such a change: the
sandbox-tools unit tests (the proxy's source-level tests in
`src/inspect_sandbox_tools/tests/agent_bridge/`, which cover the event
synthesis without a build, through the `conftest.py` copy), the
version-bump check, the slow tool tests on CI-built `-dev` binaries, and
the release check against the published binaries.

No new CI job or secret: the shared file joins the existing build-input
filters (see [Streaming](#streaming)), and which binary each existing
slow-test job uses for each step is settled in the implementing PRs.

## Implementation plan

1. **Shared wire module (sandbox-tools release).** Move the per-API error
   bodies and the event synthesis out of `proxy.py` into
   `ai/agent/_bridge/_wire.py` (standard library only, Python 3.10), as
   functions of the complete response and the request body, with the
   pieces the proxy needs for its Anthropic early start and pings. The
   proxy imports them as `inspect_sandbox_tools._agent_bridge.wire`; its
   behaviour does not change. The sandbox-tools build copies the file
   into its staged copy under that name; every list and filter that
   identifies sandbox-tools build inputs includes it; the sandbox-tools
   tests' `conftest.py` copies it into the installed package; and
   `.gitignore` covers the in-tree copy's path. Bump
   `sandbox_tools_version.txt`, add the package's changelog fragment, and
   land it with the release-sandbox-tools process.
2. **Session, handlers and stream helper.** Add
   `ai/agent/_bridge/session.py` with `agent_bridge_session()`,
   `AgentBridgeSession`, `AgentBridgeResponse` and `agent_bridge_sse()`,
   built from the existing functions (`_monitor_failure`,
   `_error_after_unwind` and its helpers, `_forward_provider_errors`, the
   four generate closures): the misuse checks, in-flight call tracking and
   its exit order, the active-sample entry requirement, the refusal under
   a tamper-evident store, header mapping normalization, the termination
   route through the failure monitor with its precedence, the origin
   check, detached JSON bodies, the status mapping,
   `note_operator_message()` delegated to the bridge, and the error bodies and events from
   the shared module. Reword the header diagnostics in
   `ai/agent/_bridge/bridge.py` to name the option without
   `sandbox_agent_bridge()`. Add the store
   requirement naming `agent_bridge_session()`
   beside the existing ones in `ai/log/_tamper_evident/_supported.py`.
   Export the four names from `inspect_ai/agent/__init__.py`. Nothing under
   `ai/agent/_bridge/sandbox/` changes, and no sandbox-tools build input.
3. **Docs.** A "Custom transports" section in `docs/agent-bridge.qmd`
   (handler contract, what the transport owns, in-flight calls cut off at
   exit, the limit rule, preserving the session's error and shielding
   cleanup, streaming with `agent_bridge_sse()` and the Codex workaround,
   and the short usage snippet from [Public API](#public-api), not the
   example transport sketch), the reference pages, the refused
   `agent_bridge_session()` in the Supported Setups table and prose of
   `docs/tamper-evident-logs.qmd`, the session as a second host-side entry
   point in `design/agent-bridge-trust-model.md`, and every authored
   working-time description (docstrings, field descriptions, docs pages)
   that names `sandbox_agent_bridge()` as untracked, which gains
   `agent_bridge_session()`. A change to a log field's description is
   description-only; the repo's schema and type
   generation process governs whether generated files follow.

## Open questions

None.

## Not this design

- Rebuilding `sandbox_agent_bridge()` on the session, as a later change
  that preserves behaviour and has its own Docker run. That change must
  say how the sandbox transport keeps a termination that arrives after the
  agent completes: today one `except` block in `sandbox_agent_bridge()`
  applies a termination first, then a requested failure or kept limit,
  then swallows a cleanup error after the agent completed, and splitting
  those across two layers can swallow a late termination.
- A `transport=` parameter on `sandbox_agent_bridge()` and a public
  transport protocol.
- Keepalive events while a streaming request waits: the proxy's
  Anthropic early `message_start` and pings, for a transport whose
  clients time out before a long generation finishes. The helper takes a
  complete response; a variant that takes the pending handler call is
  additive.
- An optional path-routing helper: a public function that maps a client's
  HTTP request path to the session method that serves it
  (`/v1/chat/completions`, `/v1/responses`, `/v1/messages`, and Google's
  `/v1beta/models/<model>:generateContent` with the model taken from the
  path), so a transport serving any of the four APIs can relay requests
  without its own routing table. It is not the session's own entry point:
  a single path-keyed `handle()` replacing the four methods would make a
  transport serve every API unless it filters paths, where the four methods
  are closed by default and a minimal transport's security argument relies
  on that, and it would put HTTP path conventions (base-URL prefixes, query
  strings) into a session that takes parsed bodies. As an optional helper
  beside the four methods it is additive.
- Moving the proxy's `parallel_tool_calls=False` Codex workaround into the
  session or the stream helper. The proxy keeps it, and a transport that
  serves the Codex CLI applies it (see [Streaming](#streaming)).
- A restricted file-based transport, as the issue's author plans to build.
- Public `list_tools` and `call_tool` handlers and a `bridged_tools`
  parameter on the session, so a custom transport can serve bridged host
  tools. They need a mapping from each error `execute_host_tool` raises to
  an MCP result or status, which does not exist today (the proxy sends them
  as JSON-RPC errors). Adding them later is additive.
- Per-request Inspect limits opened by a transport around handler calls.
- Thread-safe handler entry for transports that run their server on
  another thread.
- The proxy's relay of an error that carries a 2xx provider status: its
  Chat Completions and Responses error branches send that status, so a
  streaming OpenAI client reads the error as an empty stream. Sending
  such errors as 502, as the session does (see [Responses](#responses)),
  would change the proxy's behaviour, which this design keeps.
- Correcting the shared event synthesis's known stream defects, for the
  proxy and `agent_bridge_sse()` together (one copy fixes both), in a
  separate change with its own SDK tests. Until then a custom transport
  streams exactly what sandbox-bridge users receive today. The known
  defects: Anthropic block indices keep their original positions after a
  skipped block (a `redacted_thinking` block, say), so the SDK fails on
  the next delta; Chat Completions repeats a tool call's `id` in every
  argument delta, so the SDK assembles it several times over; Responses
  `output_item.added` carries the content its deltas repeat, doubling the
  SDK's intermediate snapshots; Responses reports incomplete responses and
  failed items as completed (the correction must keep the `completed`
  marker on successful tool calls whose status is null, which clients
  such as opencode depend on); citations and logprobs are dropped; and
  stream metadata (Anthropic's early `message_start` model and ID, Chat
  usage when not requested) differs from the complete response.
- Keeping cutoff prompt when a transport's cleanup inside the session
  block waits for its own requests (see
  [Where handlers run](#where-handlers-run)).
