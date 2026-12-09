# Agent Bridge Sessions: Caller-Supplied Transports for the Sandbox Bridge

## Overview

`sandbox_agent_bridge()` does two jobs today: it is Inspect's side of the
bridge (model routing, filters, approval, limits, recording, the tracked
agent state) and it is one particular transport (an HTTP proxy in the
sandbox that relays requests through a file queue). This design separates
the two. A new public async context manager, `agent_bridge_session()`,
opens the Inspect side alone and yields a session whose methods each take
one parsed request body (an OpenAI Chat Completions, OpenAI Responses,
Anthropic Messages or Google `generateContent` body, or an MCP tool
request) and return the response to send back, success or error, in that
API's own format. A caller-supplied transport receives requests however it
likes, passes them to the session, and relays the answers.

The session keeps every restriction and guarantee the sandbox bridge has
today: the same withheld capabilities, model selection, header filtering
and media rules, the sample's approvers, limits and transcript, response
filters and execution grants, and an approver's `terminate` still ends the
sample whatever the transport does with it. `sandbox_agent_bridge()`
becomes the session plus its existing proxy transport, with an unchanged
signature and unchanged behaviour.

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
handling after the agent unwinds, the termination path, the tamper-evident
store check. A transport author who copies that plumbing gets it wrong or
falls behind it, and an approver's `terminate` or a `fail_on_refusal`
refusal that the copy mishandles silently stops ending the sample.

## Goals and non-goals

Goals:

- A public `agent_bridge_session()` that sets up the bridge's host side
  without starting a transport, configured with every
  `sandbox_agent_bridge()` parameter that is not about the proxy.
- One handler per API the proxy serves today, taking a parsed body and
  returning the response (status and JSON body) to relay, errors included.
- The same restrictions, recording and sample-ending behaviour for every
  transport, owned by the session rather than by each transport.
- `sandbox_agent_bridge()` rebuilt on the session with no change a caller,
  a log reader or the shipped sandbox proxy can see.

Non-goals:

- A `transport=` parameter on `sandbox_agent_bridge()` or a public
  transport interface. The issue leaves this for later; a transport wraps
  the session in its own context manager (see Not this design).
- Server-sent events. The session returns complete responses; a transport
  whose clients stream converts them, as the proxy does, or refuses
  streaming requests.
- Authentication, request size limits, timeouts and concurrency limits:
  these are the transport's job (see Security).
- A file-based or any other new transport.
- Calling handlers from another thread or event loop.

## Current behaviour

### Callers

Every caller enters `sandbox_agent_bridge()` and reads three attributes of
the yielded `SandboxAgentBridge`. In inspect_swe (`src/inspect_swe/`:
`_claude_code`, `_codex_cli`, `_gemini_cli`, `_opencode`, `_pi`,
`_kimi_code`, `_mini_swe_agent`, `_deepseek_harness`, `_antigravity` and
the three `acp/_agents`), uses are `bridge.state` (27), `bridge.port` (15)
and `bridge.mcp_server_configs` (17), plus one read of
`bridge.bridged_tools`. The repo's own uses are `examples/evals_in_eval/claude.py`
(`examples/http_proxy/remap.py` relays HTTP to the proxy) and tests under
`tests/agent/` and `tests/log/`. Nothing outside Inspect calls
the service closures or `SandboxAgentBridge`'s constructor.

### What `sandbox_agent_bridge()` does

The architecture, components and lifecycle are described in
[agent-bridge-trust-model.md](agent-bridge-trust-model.md#components) and
[its Lifecycle section](agent-bridge-trust-model.md#lifecycle). Split by
whether the work depends on the transport:

Transport-independent (`ai/agent/_bridge/sandbox/bridge.py`,
`sandbox/service.py`, `sandbox/types.py`, `sandbox/host_tool.py`):

- Refuses bridged tools under a tamper-evident store
  (`sample_record_writer().check_supported`).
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
  `ModelRefusalError`, `ResponseFilterError`, the sentinel sidecar's sample
  failures and `UnmeteredCallError`, and re-raises a termination. The
  completions, responses and anthropic methods filter client headers with
  `filter_sandbox_client_headers`; Google forwards none.
- Serves `list_tools` and `call_tool` (`execute_host_tool`, which consumes
  execution grants, records `ToolEvent`s and requests a failure for a tool
  bug).
- Runs the failure monitor (`_monitor_failure`) in its task group, so a
  requested failure cancels the agent; after the block, raises a requested
  failure or the kept limits in place of what the agent unwound with
  (`_error_after_unwind`); a termination found anywhere in the escaping
  exception wins.
- Yields inside `untracked_sandbox_execs()`, so sandbox commands in the
  block are not known work.

Transport-specific:

- Injects the sandbox tools, makes the queue instance id, and runs
  `sandbox_service()` (`ai/util/_sandbox/service.py`) as the tools user,
  which polls the file queue, rejects malformed RPC envelopes, routes a
  `LimitExceededError` raised by a method to the active sample, and on a
  termination writes a `Terminating` reply (bounded by
  `TERMINATING_REPLY_TIMEOUT`, 30 seconds) before raising it.
- Starts the proxy with `exec_remote`, monitors it (`_monitor_proxy`,
  `_ProxyStderr`), waits for it to listen inside a sandbox identity scope,
  and kills it on exit; logs instead of raising a cleanup error after the
  agent completed.
- Builds `mcp_server_configs` with `http://localhost:<port>/mcp/<name>`.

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
    bridged_tools: Sequence[BridgedToolsSpec] | None = None,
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

    async def list_tools(self, server: str) -> AgentBridgeResponse: ...

    async def call_tool(
        self, server: str, tool: str, arguments: dict[str, JsonValue]
    ) -> AgentBridgeResponse: ...


@dataclass(frozen=True)
class AgentBridgeResponse:
    status: int
    """HTTP status to relay: 200, or the error's status."""

    body: dict[str, JsonValue]
    """Response body in the API's own format, an error body included."""
```

The parameters are `sandbox_agent_bridge()`'s minus `sandbox`, `port` and
`poll_timeout_recovery`, with the same defaults and meaning; their
docstrings are shared so the two cannot drift. `AgentBridgeSession`
instances are made only by `agent_bridge_session()`.

`headers` are the client's request headers; the session forwards only what
`forward_client_headers` allows, as the sandbox bridge does. The Google
handler takes the model name the client put in the URL path and forwards
no headers, as today.

A transport is used like this, and wraps it in a context manager of its
own for eval authors, with the shape of `sandbox_agent_bridge()`:

```python
async with agent_bridge_session(approval=policies) as session:
    async with serve_my_transport(session) as endpoint:
        await sandbox().exec(["my-agent", "--base-url", endpoint.url])
    state = session.state
```

### Responses

Each handler returns one `AgentBridgeResponse` for every request it
accepts or refuses, so the transport only relays it:

- **Model endpoints.** Success is 200 with the API's response body, as the
  host returns it to the proxy today (no SSE). Every error the scaffold is
  meant to see is the error body the proxy builds today for that API, with
  the provider's status or 400 when none was recovered: a provider error, a
  policy refusal (`BridgePolicyError`), a malformed body, a kept limit, and
  a requested failure (below). A body missing the API's required fields
  (`model`, and `messages` for Chat Completions and Anthropic or `input`
  for Responses; for Google, an empty `model` argument) is refused with the
  400 the proxy sends today, so every transport gets it.
- **Tool endpoints.** `list_tools` returns the MCP `tools/list` result
  (`{"tools": [...]}`); `call_tool` returns the MCP `tools/call` result
  (`{"content": [...], "isError": ...}`), with a tool error the model would
  see natively, a denied call without a grant, or a kept limit as
  `isError: true` carrying the message the scaffold sees today. An unknown
  server or tool is a 404 with `{"error": {"message": ...}}`. The JSON-RPC
  envelope is the transport's.

The error bodies are the same functions of (API, status, message, provider
body) as the proxy's. They live host-side in `ai/agent/_bridge/_errors.py`
beside `provider_error_payload`, mirrored in the proxy as
`PROVIDER_ERROR_KEY` already is, and a test keeps the two equal.

The session does not answer anything with a raise except the cases below,
so a transport needs no knowledge of Inspect's exception types to relay
errors.

### Raised to the transport

A handler raises only:

- `TerminateSampleError`, when an approver terminates, too many
  consecutive rejections accumulate, or a filter terminates (see
  [Termination](#termination)). The transport may answer its client before
  letting it propagate.
- `RuntimeError` for misuse: a handler awaited after the session closed, or
  from a task whose active sample is not the one the session was entered
  in.
- Cancellation, when the caller's scope is cancelled.

### Where handlers run

A handler runs in the task that awaits it. It must be awaited while the
session is open, on the session's event loop, in the sample the session
was entered in; a call that breaks this is refused with a `RuntimeError`
naming the rule. A transport therefore runs its request handling in tasks
started inside the `async with agent_bridge_session()` block, so a
requested failure or termination that ends the block (below) cancels them
too. A transport that serves several samples from one listener routes each
request to a task inside the right sample's block.

Handlers may be awaited concurrently, as the sandbox service dispatches
each queued request as its own task today.

Approval policies are those of the awaiting task's context, replaced during
each approval by `approval=` when given, as for the sandbox bridge, whose
service task holds the context taken when the bridge was entered.

Sandbox commands run inside the block are not known work, as for the
sandbox bridge: the session yields inside `untracked_sandbox_execs()`. The
generations and host tool calls the handlers make are known work, as today.

### Cancellation

Cancelling a handler (a transport's own timeout, a client that went away)
cancels its generation or tool call as cancelling any sample subtask
does, the same path an in-process `agent_bridge()` takes when the
scaffold's own task is cancelled. What the bridge recorded before the
cancellation stays: a grant minted for a response the transport never
delivered persists until consumed or evicted, as it does today for a
response lost before it reached the scaffold. A transport that wants
today's sandbox behaviour, where the proxy giving up does not stop the
host's work, does not cancel the handler.

### Sample-ending errors

The session, not the transport, ends the sample. It owns a task group
around its `yield`, as `sandbox_agent_bridge()` does today, and these
rules hold for every transport:

- **Requested failures.** A refusal under `fail_on_refusal`, a
  `ResponseFilterError`, a sentinel sidecar's sample failure, an
  `UnmeteredCallError`, or a bug in a bridged host tool is answered to the
  transport as an error response and cancels the block at once through the
  session's failure monitor; the session then raises it in place of what
  the block unwound with. The transport's reply can be pre-empted by that
  cancellation, as today.
- **Limits.** A limit a generation reaches, or one a host tool reaches that
  the call does not own, is answered as an error response and kept; every
  later request is refused with it. When the block exits, the session
  raises the combined error of the kept limits, with any limit the block
  unwound with added, so the scope that set each limit handles it as for a
  native agent. This is `_error_after_unwind`'s rule today, moved into the
  session.
- **Enclosing cancellation** passes through unchanged, as today.
- **Other errors** from the block propagate unchanged.

<a id="termination"></a>**Termination.** A termination ends the sample
whatever the transport does with the raised error, including catching it
as the `RuntimeError` it is:

- The handler raises it to the transport, as the sandbox service's methods
  raise it to its dispatcher today.
- The session keeps it. Every later handler call raises it again without
  doing any work.
- If the block has not unwound with it within `TERMINATING_REPLY_TIMEOUT`
  (the bound the sandbox service gives its terminating reply), the session
  cancels the block.
- When the block exits, by any route, the session raises the kept
  termination, even when the agent returned normally first (a scaffold can
  read the error reply and exit before the termination arrives, as today).

Mechanism: the session wraps each handler to record a termination found by
`find_control_flow`, and a monitor task in its task group waits for one
plus the timeout. For the sandbox transport the dispatcher re-raises the
termination right after its reply, so the block unwinds before the
timeout, as today.

### Ownership

| Work | Owner |
|---|---|
| Model routing, header and media rules, withheld capabilities, translation, filters, approval, grants, limits, recording, tracked state, checkpointing | Session (the existing `AgentBridge`/`SandboxAgentBridge` code and the bridge's `util` and per-API modules) |
| Required-field checks, error bodies per API, failure monitor, kept limits and termination at exit, the tamper-evident store check, the sample check on each call | Session (new module `ai/agent/_bridge/session.py`) |
| Receiving requests, authentication, size, rate, concurrency and timeout limits, SSE, JSON-RPC envelopes, MCP server URLs, process supervision, cleanup | Transport |

`sandbox_agent_bridge()` becomes `agent_bridge_session()` plus the
sandbox transport in `ai/agent/_bridge/sandbox/`: tool injection,
`sandbox_service()`, the proxy and its monitors, the identity-scope wait,
and `mcp_server_configs`. Its `SandboxAgentBridge` keeps every public
attribute (`state`, `port`, `mcp_server_configs`, `bridged_tools`), and the
service keeps the RPC result format the shipped proxy reads
(`PROVIDER_ERROR_KEY` payloads, RPC errors for tool failures): the sandbox
transport calls the session's processing and encodes its answers as today,
so no sandbox tools release is needed. Which class holds which attribute,
and how the sandbox transport reaches the session's processing below the
public handlers, is the implementation's choice, provided the public
attributes and the proxy's wire format stay.

### Cost check

- Handlers in the caller's task: no new mechanism; the spike shows the
  processing already runs there.
- Failure monitor, kept limits, termination at exit: moved from
  `sandbox_agent_bridge()`, not new.
- Termination kept and its timeout: one wrapper and one monitor task.
- Error bodies: three small functions mirrored from the proxy, with an
  equality test.
- Sample check: compare `sample_active()` with the one at entry.

## Alternatives considered

**Run handlers in the session's own task group.** A handler would hand the
work to a task the session started and wait for its result. The caller's
cancellation would not cancel the work (today's sandbox semantics), and a
handler could be called from any task on the loop. It loses on cost: it
needs a result channel per call, and a termination raised in the session's
group would cancel the transport before it could answer, so it needs its
own reply grace logic for every transport, where the chosen design reuses
the existing raise-then-reply path. A transport that wants work to outlive
its callers can already get that by not cancelling the handler.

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

- `sandbox_agent_bridge()`: same signature, yields the same
  `SandboxAgentBridge` with the same attributes; same requests served,
  replies, errors, events, limits and sample-ending behaviour. The proxy and
  its RPC format do not change.
- New public names in `inspect_ai.agent`: `agent_bridge_session`,
  `AgentBridgeSession`, `AgentBridgeResponse`. Additive.
- `agent_bridge()` (in-process) is unchanged.
- Logs and checkpoints: no format change. The session records the same
  `ModelEvent`, `ApprovalEvent` and `ToolEvent`s and tracks the same
  checkpoint keys (`bridge_messages`, `bridge_output`,
  `bridge_message_ids`). No viewer type changes.
- Tamper-evident stores: the session refuses `bridged_tools` as the
  sandbox bridge does.

## Security

The session's handlers take untrusted input: everything in a body, the
headers, the Google model name, the MCP server, tool and arguments. All of
it reaches the same translation, routing and policy code the proxy's
requests reach today, so the session keeps the guarantees in
[agent-bridge-trust-model.md](agent-bridge-trust-model.md#what-it-guarantees):
the bridge does on the agent's behalf only what host configuration grants
(withheld web search, code execution and client MCP servers; model names
resolved by the routing rules with client-chosen names closed; only
allowed headers forwarded; no host fetch of non-inline media), every
generation goes through `bridge_generate()`, and a host tool runs only on a
consumed grant unless its server opted out. Malformed bodies are answered
as errors and never end the sample or the session.

What the session does not do, and a transport must:

- **Authentication.** The session cannot tell who sent a request. Anyone
  the transport lets through drives the eval's model with the eval's
  credentials, within the configuration above. The sandbox transport's
  peer check is described in
  [Sandbox identity scopes and the peer check](agent-bridge-trust-model.md#sandbox-identity-scopes-and-the-peer-check).
- **Resource limits.** Body size, request rate, concurrency and timeouts.
  The session processes what it is given.
- **Reply content.** Error bodies carry provider and Inspect messages, as
  the proxy's do; tracebacks stay in the host log, as today.

A transport may refuse more than the session does (text-only requests, one
API), which narrows the surface further.

The trust model document gains the session/transport split: the session is
the host-side boundary for every transport, and the sandbox proxy and
service queue become the sandbox transport's components.

## Test environment

The session's tests need no network, Docker or provider: an in-process
fake transport calls the handlers inside an eval on `mockllm`, so they run
in the ordinary test job.

The `sandbox_agent_bridge()` refactor is covered by the existing Docker
tests in `tests/agent/` (`test_bridge_tool_grants.py`,
`test_bridge_provider_errors.py`, `test_bridge_refusals.py`,
`test_bridge_headers.py`, `test_bridge_peer_check.py`, and others), which
CI does not run; they are run locally with `--runslow` as AGENTS.md's
gated-test table says for agent code, and some also need an OpenAI or
Anthropic key. The CI `log` slow-test area runs on changes under
`src/inspect_ai/agent/_bridge/sandbox/` and exercises a
`sandbox_agent_bridge()` in Docker. No new job or secret.

## Implementation plan

1. **Move the supervision into a session, privately.** Add
   `ai/agent/_bridge/session.py` with the session context manager, the
   handler wrapper (termination record, sample check), the failure monitor
   and the exit rules moved from `sandbox/bridge.py`
   (`_monitor_failure`, `_error_after_unwind` and its helpers), and move
   the transport-independent generate methods and `_forward_provider_errors`
   out of `sandbox/service.py`. Rebuild `sandbox_agent_bridge()` on it.
   Files: `ai/agent/_bridge/session.py`, `sandbox/bridge.py`,
   `sandbox/service.py`, `sandbox/types.py`, `sandbox/host_tool.py` as
   needed. Run the gated `tests/agent/` and `tests/log/` Docker tests.
2. **Public handlers and responses.** Add `AgentBridgeSession`,
   `AgentBridgeResponse`, the required-field checks and the per-API error
   bodies (`ai/agent/_bridge/_errors.py`, with the proxy-equality test),
   the tool-endpoint results, and export the three names from
   `inspect_ai/agent/__init__.py`. Tests with an in-process fake transport
   in `tests/agent/`.
3. **Docs.** A "Custom transports" section in `docs/agent-bridge.qmd`
   (handler contract, what the transport owns, the example), the reference
   pages, and the session/transport split in
   `design/agent-bridge-trust-model.md`.

## Open questions

None.

## Not this design

- A `transport=` parameter on `sandbox_agent_bridge()` and a public
  transport protocol.
- A host-side helper that turns a complete response into SSE events, which
  would let transports stream without copying the proxy's synthesis.
- Moving the proxy's `parallel_tool_calls=False` Codex workaround into the
  session; it stays with the proxy because it is about streaming.
- A restricted file-based transport, as the issue's author plans to build.
- Thread-safe handler entry for transports that run their server on
  another thread.
