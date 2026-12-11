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
likes, passes them to the session, and relays the answers.

The session keeps every restriction and guarantee the sandbox bridge has
today: the same withheld capabilities, model selection, header filtering
and media rules, the sample's approvers, limits and transcript, response
filters, and an approver's `terminate` still ends the sample while the
solver runs; in other phases of a sample the session behaves as the
sandbox bridge does there today. (As
anywhere in Inspect, a generation cancelled mid-call is not counted in
reported usage and cost; see [Cancellation](#cancellation).) That holds
for any transport that keeps the one duty the session gives it, cancelling
and joining its handler tasks before the session closes, and for code
around the session that lets the error it raises propagate. Handlers never
raise a sample-ending error: the session answers the request with an error
response and ends the sample itself by raising the error when its block
exits. The session is built from the same functions
`sandbox_agent_bridge()` uses today, imported from where they are;
`sandbox_agent_bridge()` and the rest of the sandbox bridge's code are not
changed.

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
- `sandbox_agent_bridge()` unchanged; the session reuses the functions it
  is built from rather than copying them.

Non-goals:

- Rebuilding `sandbox_agent_bridge()` on the session (see Not this
  design).
- A `transport=` parameter on `sandbox_agent_bridge()` or a public
  transport interface. The issue leaves this for later; a transport wraps
  the session in its own context manager (see Not this design).
- Server-sent events. The session returns complete responses; a transport
  whose clients stream converts them, as the proxy does, or refuses
  streaming requests.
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
(Responses), and a Google path without a model, sets `parallel_tool_calls=False` on chat
completions (a Codex CLI streaming workaround), turns a
`PROVIDER_ERROR_KEY` result into each API's error body
(`_openai_error_body`, `_anthropic_error_body`, `_google_error_body`, with
400 when the host recovered no status), synthesizes SSE for `stream: true`,
takes the Google model name from the URL path, and implements MCP's
JSON-RPC envelope around `list_tools` and `call_tool`. The host ignores the
`stream` field.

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
    """HTTP status to relay: 200, or the error's status."""

    body: dict[str, JsonValue]
    """Response body in the API's own format, an error body included."""
```

The parameters are `sandbox_agent_bridge()`'s minus `sandbox`, `port`,
`poll_timeout_recovery` and `bridged_tools`, with the same defaults and
meaning. `AgentBridgeSession` instances are made only by
`agent_bridge_session()`.

`headers` are the client's request headers, one string value per name,
as any `Mapping[str, str]` (a `dict`, or a web framework's header mapping
such as `httpx.Headers`); every such mapping gets the same allowlist
filtering and forwarding as a `dict`, so the session forwards only what
`forward_client_headers` allows, as the sandbox bridge does. (The reused
`filter_sandbox_client_headers()` drops any input that is not a `dict`
today, so the session normalizes the mapping first.) The Google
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
are kept and raised, every call is recorded in the sample's transcript)
are for the solver phase. Outside the solver, a session's errors, limits
and recording follow that phase's existing handling, as for
`sandbox_agent_bridge()` today (decision: Ransom, 2026-12-10). Under the
tamper-evident store entry raises the store's `PrerequisiteError` (see
[Compatibility and migration](#compatibility-and-migration)).

### Example: a minimal file-based transport

This sketch illustrates the API; it is not a transport this design builds
(the restricted file-based transport stays in
[Not this design](#not-this-design)). It assumes a small process in the
sandbox that the agent's client uses as its base URL. That process
publishes each request atomically as `requests/<id>.json`, holding
`{"api", "body", "headers"}`: it writes a temporary name the poller
ignores, then renames it, as the example does for responses, so the
poller never reads, refuses and deletes a half-written request. It then
waits for `responses/<id>.json` and relays its status and body.

- The task group is opened inside the session block, so every handler
  task is cancelled and joined before the session closes (see
  [Where handlers run](#where-handlers-run)).
- Each request is its own task, so requests run concurrently.
- The transport does its own format checks (one API, no streaming, a
  non-empty model, header shape), and treats file names from the sandbox
  as untrusted.
- Handler calls are not wrapped in `try`/`except`: a handler raises only
  `RuntimeError` for misuse and cancellation, and both should propagate
  (see [Raised to the transport](#raised-to-the-transport)).
- `_refuse` builds the transport's own refusal; every other response is
  relayed as the session returned it.
- Every queue command runs with `concurrency=False`, and files are read
  and written through `exec()` rather than `read_file()` and
  `write_file()` (which some providers run as throttled commands), so the
  queue keeps working while agent launchers hold the sandbox's subprocess
  slots waiting for responses, as the sandbox service does today.

```python
import json
import re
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
from inspect_ai.util import SandboxEnvironment, sandbox

REQUESTS = "/var/bridge/requests"
RESPONSES = "/var/bridge/responses"
NAME = re.compile(r"^[A-Za-z0-9-]{1,64}\.json$")


@asynccontextmanager
async def file_agent_bridge(
    state: AgentState | None = None, **session_options: Any
) -> AsyncIterator[AgentBridgeSession]:
    """The transport's own context manager, shaped like sandbox_agent_bridge()."""
    async with agent_bridge_session(state, **session_options) as session:
        # The task group is opened inside the session block, so every
        # handler task is cancelled and joined before the session closes.
        async with anyio.create_task_group() as tg:
            tg.start_soon(_poll, session, tg)
            try:
                yield session
            finally:
                tg.cancel_scope.cancel()


async def _run(sbx: SandboxEnvironment, cmd: list[str], input: str | None = None) -> str:
    # Bypass the subprocess limit: launchers hold slots while they wait on us.
    result = await sbx.exec(cmd, input=input, concurrency=False)
    return result.stdout


async def _poll(session: AgentBridgeSession, tg: TaskGroup) -> None:
    sbx = sandbox()
    while True:
        for name in (await _run(sbx, ["ls", "-1", REQUESTS])).split():
            if not NAME.match(name):  # file names come from the sandbox: untrusted
                continue
            path = f"{REQUESTS}/{name}"
            raw = await _run(sbx, ["sh", "-c", 'cat "$1" && rm -f "$1"', "sh", path])
            tg.start_soon(_handle, session, sbx, name, raw)
        await anyio.sleep(0.1)


async def _handle(
    session: AgentBridgeSession, sbx: SandboxEnvironment, name: str, raw: str
) -> None:
    response = await _dispatch(session, raw)
    reply = json.dumps({"status": response.status, "body": response.body})
    # write a temporary name, then rename: the shim never sees a partial file
    tmp, final = f"{RESPONSES}/.{name}.tmp", f"{RESPONSES}/{name}"
    await _run(sbx, ["sh", "-c", 'cat > "$1" && mv "$1" "$2"', "sh", tmp, final], reply)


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
        400, {"error": {"message": message, "type": "invalid_request_error"}}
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
handles, so the transport only relays it. Success is 200 with the API's
response body, as the host returns it to the proxy today (no SSE). Every
error is the error body the proxy builds today for that API from the same
status, message and provider body, with the provider's status or 400 when
none was recovered: a provider error, a policy refusal
(`BridgePolicyError`), a kept limit, a requested failure and a termination
(see [Sample-ending errors](#sample-ending-errors)), and a request
conversion error.

Request conversion errors are returned as API errors: a body the host's
translation cannot convert (a missing `messages`, for example) is
answered with a 400 whose message is the translation's error,
and the host logs a warning with its traceback, as for any non-provider
error. Conversion does not validate the whole request, so transports must
validate their accepted format, including model values and message
shapes (a `messages` of `""` or `{}` converts to an empty conversation). For example, the
host converts a Chat Completions, Responses or Anthropic body whose
`model` is `null`, empty or whitespace (it coerces the value with `str()`)
and generates with whatever model the routing rules resolve that name to,
where the proxy refuses such a body with a 400. The session does not copy
the proxy's checks.

The error bodies live host-side in `ai/agent/_bridge/_errors.py` beside
`provider_error_payload`, mirrored from the proxy's (`_openai_error_body`,
`_anthropic_error_body`, `_google_error_body`) as `PROVIDER_ERROR_KEY`
already is, so a scaffold sees the same error from either transport.

### Raised to the transport

A handler raises only:

- `RuntimeError` for misuse, before doing any work: a handler awaited after
  the session closed, on an event loop other than the one the session was
  entered on (another thread's, say), from a task whose active sample is
  not the one the session was entered in (another sample's, or none), or
  with active limits other than those active when the session was
  entered (see [Limits](#limits)). Each of these has its own message.
- Cancellation, when the caller's scope is cancelled.

So a transport needs no knowledge of Inspect's exception types: it relays
every response and lets the two raises propagate.

### Where handlers run

A handler runs in the task that awaits it. It must be awaited while the
session is open, on the session's event loop, in the sample the session
was entered in; a call that breaks this is refused with a `RuntimeError`
naming the rule. A transport that serves several samples from one
listener routes each request to a task in the right sample.

The transport owns the tasks that await handlers. It cancels and joins all
of them before the session closes, on every path out of its block: normal
exit, an error, and the cancellation the session uses to end the sample.
Starting a task inside the block does not give this by itself (a task
started with `asyncio.create_task()`, or on a task group opened before the
session, outlives the block's cancellation), so a transport starts its
handler tasks on a task group it opens inside the session block, as the
sandbox service does with its own. A handler task that outlives the
session is refused on its next call, but a call already running is not
stopped by the session.

Handlers may be awaited concurrently, as the sandbox service dispatches
each queued request as its own task today.

Approval policies are those of the awaiting task's context, replaced during
each approval by `approval=` when given, as for the sandbox bridge, whose
service task holds the context taken when the bridge was entered.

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

A cancelled generation is an accounting undercount, not a way around the
limits. Inspect records token, cost and turn usage from a generation's
returned output, so a generation cancelled mid-call is not in the reported
usage and cost, although the provider may bill for it. The agent gets no
response for that request, so it gains nothing past its limits. This is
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
  termination in the escaping exception wins today. Mechanism: a handler
  catches the termination `_forward_provider_errors` re-raises, records it
  in the session's own slot and passes it to the existing `request_fail`
  to wake the monitor; the session's exit checks that slot first, so
  `request_fail` keeping the first error it is given changes nothing.
- **A termination wins over an enclosing cancellation.** Once a
  termination is recorded, the session raises it on every way out of the
  block, including an exit by cancellation from an enclosing scope (an
  `apply_limits([time_limit(...)], catch_errors=True)` around the agent
  whose timeout fires during teardown, say), so that scope does not absorb
  the cancellation and carry on with the sample, provided the code between
  them preserves the error (next rule). Today's rule of
  delivering a pending enclosing cancellation before the error the
  session raises (`_deliver_enclosing_cancellation` in
  `_error_after_unwind`) applies to requested failures and kept limits
  only. Mechanism: the session's exit checks its termination slot before
  anything else, on the cancellation path too; no timer.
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
  today.
- **Other errors** from the block propagate unchanged.

The session has one termination route, the failure monitor. The sandbox
dispatcher's route (answer with a `Terminating` reply, then raise out of
the service task) stays in `sandbox_agent_bridge()`, which this design
does not change.

<a id="limits"></a>**Limits.** A limit a generation reaches is answered as
an error response and kept; every later request is refused with it. When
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
Handlers run in the transport's tasks; the transport owns those tasks and
they end before the session closes.

```mermaid
flowchart TB
    subgraph s1["agent_bridge_session() block"]
        BODY1["agent's task: the block body<br/>under untracked_sandbox_execs()"]
        HANDLERS["handlers: chat_completions, responses,<br/>anthropic_messages, google_generate_content<br/>misuse checks, returns AgentBridgeResponse"]
        STATE1["this session's bridge state"]
        MONF1["_monitor_failure task<br/>(session task group)"]
        EXIT1["session exit: termination, then<br/>_error_after_unwind"]
        subgraph custom["custom transport, opened inside the block"]
            RECV["receiver: request format, authentication,<br/>size, rate, timeouts, SSE"]
            TTG["transport task group: one task per request,<br/>awaits a handler; cancelled and joined<br/>before the session closes"]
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
| The session block, the four handlers, error bodies per API, the termination route through the failure monitor and its precedence at exit, the misuse checks on each call, the entry refusals | Session (new module `ai/agent/_bridge/session.py`, error bodies in `ai/agent/_bridge/_errors.py`) |
| Receiving requests, request format checks, authentication, size, rate, concurrency and timeout limits, SSE, owning and joining its handler tasks, process supervision, cleanup | Transport |

`sandbox_agent_bridge()` is not changed, and no file under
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
- Error bodies: three small functions mirrored from the proxy.
- Misuse checks: compare the running event loop, `sample_active()` and
  the innermost limit of each kind with those recorded at entry, and a
  closed flag, all from existing state.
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
today. That would remove the per-call limit check and the
transport's duty to cancel and join its handler tasks, since the session
would cancel and join its own work at exit. It costs a dispatcher and a
result channel per call, with edge cases of their own (a caller cancelled
as its answer arrives, the session closing with calls waiting); a limit or
`approval()` block a transport opens around a call would be silently not
applied rather than refused, and the transport could no longer stop a
generation by cancelling its call; and model events would be recorded
under the session's entry span rather than the caller's. It would not change how a termination
fares under an enclosing caller's cleanup, because the transport's frames
still enclose the session block. Declined (decision: Ransom, 2026-12-09,
confirmed 2026-12-10): with handlers in its own tasks the transport keeps
control of stopping generations (deadlines, concurrency caps, a client
that hangs up); a limit opened around a call is refused and an
`approval()` block opened around it applies (unless `approval=` replaces
it), rather than either being silently ignored; and the only cost of cancelling is
the accounting undercount described under [Cancellation](#cancellation).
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

## Compatibility and migration

No migration required.

- `sandbox_agent_bridge()`: not changed; no file under
  `ai/agent/_bridge/sandbox/` changes. The proxy and its RPC format do not
  change.
- New public names in `inspect_ai.agent`: `agent_bridge_session`,
  `AgentBridgeSession`, `AgentBridgeResponse`. Additive.
- `agent_bridge()` (in-process) is unchanged.
- Working time: a sandbox command that a request or response filter runs
  in a handler task is untracked, where the sandbox bridge counts it as
  known work. While a known wait is open in another task of the same
  sample, that command's time counts as waiting instead of working, so a
  working limit can fire slightly later than under the sandbox bridge;
  with no wait open, the time counts as working either way.
- Logs and checkpoints: no format change. The session records the same
  `ModelEvent`s and `ApprovalEvent`s the sandbox bridge records for model
  requests, and tracks the same checkpoint keys (`bridge_messages`,
  `bridge_output`, `bridge_message_ids`). Client tool calls stay proposals
  in `ModelEvent.output`; the session records no execution `ToolEvent`s,
  which the sandbox bridge records only from its bridged host-tool
  endpoints, outside this session. No viewer type changes.
- Tamper-evident stores: `agent_bridge_session()` refuses to start while
  the store is active, with the store's `PrerequisiteError` naming
  `agent_bridge_session()`, as `agent_bridge()` is refused (decision:
  Ransom, 2026-12-09). The store's Supported Setups documentation lists it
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
  The session processes what it is given. A cancelled handler's
  generation is missing from reported usage and cost, an accounting
  undercount rather than a way past the limits (see
  [Cancellation](#cancellation)).
- **Reply content.** Error bodies carry provider and Inspect messages, as
  the proxy's do; tracebacks stay in the host log, as today.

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
running for the slow tests, and an OpenAI or Anthropic key for the
live-provider cases (without `--runapi` those are skipped even with
`--runslow`). These include the existing sandbox bridge Docker tests
(`test_bridge_tool_grants.py`, `test_bridge_provider_errors.py`,
`test_bridge_refusals.py`, `test_bridge_headers.py`,
`test_bridge_peer_check.py`, and others), which CI does not run. The
session's own tests and the affected bridge tests run a second time with
`--runtrio` as well, as the repository's slow-tests guidance asks for
async plumbing; the Trio run has the same Docker and key prerequisites.

CI coverage is unchanged. The CI `log` slow-test area, which runs a
`sandbox_agent_bridge()` in Docker, is triggered by changes under
`src/inspect_ai/log/_tamper_evident/`, which this change's store
requirement touches; the shared functions stay under
`src/inspect_ai/agent/_bridge/sandbox/`, so its path filter needs no edit.
No new job or secret.

## Implementation plan

1. **Session and handlers.** Add `ai/agent/_bridge/session.py` with
   `agent_bridge_session()`, `AgentBridgeSession` and
   `AgentBridgeResponse`, built from the existing functions
   (`_monitor_failure`, `_error_after_unwind` and its helpers,
   `_forward_provider_errors`, the four generate closures): the misuse
   checks, the active-sample entry requirement, the refusal under a
   tamper-evident store, header mapping normalization, the termination
   route through the failure monitor with its precedence, and the per-API
   error bodies (`ai/agent/_bridge/_errors.py`). Add the store requirement
   naming `agent_bridge_session()` beside the existing ones in
   `ai/log/_tamper_evident/_supported.py`. Export the three names from
   `inspect_ai/agent/__init__.py`. Nothing under `ai/agent/_bridge/sandbox/`
   changes.
2. **Docs.** A "Custom transports" section in `docs/agent-bridge.qmd`
   (handler contract, what the transport owns, task ownership, the limit
   rule, preserving the session's error and shielding cleanup, the
   example), the reference pages, the refused
   `agent_bridge_session()` in the Supported Setups table and prose of
   `docs/tamper-evident-logs.qmd`, the session as a second host-side entry
   point in `design/agent-bridge-trust-model.md`, and every authored working-time
   description that names `sandbox_agent_bridge()` as untracked, which
   gains `agent_bridge_session()`: `working_limit()` and
   `suspend_working_limit()` in `ai/util/_limit.py`, the two working-time
   fields in `ai/log/_log.py`, `ai/event/_subtask.py`,
   `ai/event/_tool.py`, `docs/_working_limits.md`,
   `docs/setting-limits.qmd` (Working Limit) and `docs/dataframe.qmd`
   (`working_time`). The
   `log/_log.py` change is description-only; the repo's schema and type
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
- Stream handling: a public helper that turns a complete
  `AgentBridgeResponse` into its API's server-sent events, taken from the
  proxy's conversion, including Google's `:streamGenerateContent` path. It
  matters because the agent clients a generic transport would serve (Claude
  Code, Codex, the Gemini CLI) stream by default, so without it each such
  transport rewrites the proxy's per-API event synthesis or refuses those
  clients.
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
  session; it stays with the proxy because it is about streaming.
- A restricted file-based transport, as the issue's author plans to build.
- Public `list_tools` and `call_tool` handlers and a `bridged_tools`
  parameter on the session, so a custom transport can serve bridged host
  tools. They need a mapping from each error `execute_host_tool` raises to
  an MCP result or status, which does not exist today (the proxy sends them
  as JSON-RPC errors). Adding them later is additive.
- Per-request Inspect limits opened by a transport around handler calls.
- Thread-safe handler entry for transports that run their server on
  another thread.
