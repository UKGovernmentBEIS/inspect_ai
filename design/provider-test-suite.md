# Offline provider test suite

## Overview

Every model provider must get a fixed set of hard cases right: a rate limit,
an error that arrives in the middle of a stream, a safety block, a prompt
that is too long, a credential refresh while other requests are in flight,
and a few more. Today each provider is checked against these cases one bug
at a time, and mostly by hand-built SDK exceptions that test what we believe
the SDK raises rather than what it does.

This design adds one offline suite: a table of scenarios, each with the
result Inspect should produce, run for every in-scope provider in ordinary
PR CI. Each scenario plays a provider's real wire response (status, headers,
body or stream events, stored as a fixture file) from a local server on the
loopback interface, through the provider's real SDK and Inspect's real
client setup, and checks what `Model.generate` returns, raises or retries.
Normal responses are recorded once from the live APIs; error responses come
from real failures and provider documentation. When the scheduled live run
finds a bug for one provider, its fix adds a fixture, and when the bug is a
new kind of case it adds a scenario row that every provider must then cover
before the suite passes.

## Why

The analysis behind this design is in meridianlabs-ai/inspect_ai#580: of the
provider bug fixes over two months, about half were provider or SDK
behaviour and most of the rest were Inspect's own handling of it, and the
main finding was that **the same bug is fixed once per provider**:

- Errors that arrive after HTTP 200, mid-stream, failed samples instead of
  being retried, and were fixed provider by provider as streaming spread,
  because each SDK reports them differently (Groq a bare `APIError` with no
  status, Bedrock a lowercase `throttlingException` frame, Azure a plain
  `ValueError`).
- A credential refresh aborted other samples' in-flight requests, fixed for
  one SDK family, then for the next.
- Safety blocks failed samples instead of returning
  `stop_reason="content_filter"`, fixed for OpenAI streaming, Grok and the
  OpenAI biological-risk block separately.
- Per-request state leaked between concurrent requests in three providers,
  in three different ways.

These bugs reach users because nothing checks a fix against the other
providers:

- PR CI has no provider keys, so the live tests (several hundred tests
  marked `skip_if_no_<provider>`) first run after merge, in the
  scheduled live run in `meridianlabs-ai/actions` (newest SDKs, keys for
  eight providers, every two hours).
- Live tests cannot produce the error cases on demand: nobody can make a
  provider rate-limit, drop a stream or expire a credential at a chosen
  moment.
- The offline tests that cover error handling mostly construct SDK exception
  objects by hand and pass them to `should_retry`. When an SDK changes what
  it raises, those tests keep passing; the SDK upgrade breakage in the
  analysis (openai 3.x, anthropic 1.0) is that class.

A fixture holds what the server sent, not what the SDK raised, so the same
fixture tests whichever SDK version is installed: the locked one in PR CI,
the newest in the scheduled live run, which runs the plain test suite too.

## Goals and non-goals

Goals:

- One table of scenarios, each with one expected result stated in terms of
  Inspect's public behaviour, run for every in-scope provider in PR CI with
  no network access beyond loopback and no keys.
- Responses are served as wire bytes through each provider's production
  path: the real SDK, Inspect's own client construction, and the HTTP or
  gRPC library the provider uses in production.
- A complete matrix: every (provider, scenario) cell is a passing fixture,
  a recorded gap, or a recorded "does not apply", and the suite fails when
  a cell is none of these.
- A stored fixture format, a way to record normal fixtures from the live
  APIs, a way to turn a real failure into a fixture, and a rule for
  refreshing them.
- A rule, written where provider contributors read it, that a fix to how a
  provider's response is interpreted lands with a fixture in the suite.

Non-goals:

- Checking that a provider accepts a request. Only the live API can say
  that; the scheduled live run stays the check. The suite checks requests
  only against requests a live API was recorded accepting.
- Replacing provider-specific tests of message translation (tool formats,
  server tools, citations, computer use). Those stay where they are.
- Fixing the provider bugs the suite finds. Each becomes a recorded gap and
  a bug of its own.
- Ideas 2 to 5 of the issue (shared error and stream handling, capabilities
  as config, the live run's gaps, provider tiers) (scope: Ransom,
  2026-12-01). The suite does not depend on any of them; it is the
  regression net the issue says idea 2c should wait for.
- Batch mode, hosting variants (Azure OpenAI, Claude on Bedrock or Vertex,
  Gemini on Vertex) and the long tail of native providers in the first
  wave. The design admits them later without change (see "Provider
  adapters").
- Trio. Several in-scope SDKs run only on asyncio (aiobotocore, the Mistral
  SDK, Google's aiohttp path); the suite follows the repo's trio convention
  and skips a provider whose SDK cannot run under trio.

## Current behaviour

### Where provider behaviour is decided

- **Retry is central.** `Model.should_retry` (`src/inspect_ai/model/_model.py`)
  retries attempt and stream-idle timeouts, an empty 200 stream
  (`NoStreamDataError`) and a known anyio close race for every provider,
  then asks the provider's `ModelAPI.should_retry`, which returns a
  `RetryDecision` (`rate_limit` or `transient`, with any server-suggested
  `retry_after`). With an API-key override hook installed, an auth failure
  (`ModelAPI.is_auth_failure`) is retried and `Model.before_retry` calls
  `ModelAPI.refresh_credentials` first. Every retry is reported through
  `report_http_retry` (`src/inspect_ai/_util/retry.py`) with its kind and
  wait; retries an SDK makes on its own are reported the same way by the
  HTTP hooks in `src/inspect_ai/model/_providers/util/hooks.py`.
- **Error classification, stop reasons and stream reading are per
  provider.** Each provider converts its own "prompt too long" and safety
  rejections into a `ModelOutput` with `stop_reason="model_length"` or
  `"content_filter"` (for example `openai_handle_bad_request` in
  `src/inspect_ai/model/_openai.py`, `AnthropicAPI.handle_bad_request`, and
  the 400 handling in `GoogleGenAIAPI`), and classifies mid-stream errors in
  its own streaming loop (`_openai.py` for Chat Completions, the SSE error
  handling in `anthropic.py`, the mid-stream classifier in `groq.py`,
  `ClientPayloadError` handling in `google.py`, exception frames in
  `bedrock.py`).
- **Idea 2a (credential refresh in place) has partly landed.**
  `OpenAIAPI`, `AnthropicAPI`, `GrokAPI`, `GroqAPI`, `OpenAICompatibleAPI`
  (and so its subclasses) and `VLLMAPI` override `refresh_credentials` to
  update the key without closing their client. The `ModelAPI` default still
  closes and re-initializes, and Google, Bedrock, Mistral, Azure AI and
  SageMaker inherit it.
- **Idea 2b (one wrapper for streamed responses) has not landed.** There is
  no shared stream reader; each provider's loop raises and classifies its
  own mid-stream errors.

### Existing offline tests the suite builds on

- `tests/model/test_should_retry_classification.py`: about 60 tests that
  build SDK exceptions by hand (OpenAI, Anthropic, Groq, Mistral, Azure,
  Bedrock, Google, Grok, SageMaker, Together) and check `should_retry`.
- `tests/model/test_token_refresh.py`: the closest thing to a suite row
  today. It serves 401 then 200 through `httpx2.MockTransport` (or
  `httpx.MockTransport` for Groq) to eight provider configurations with a
  concurrent request in flight, and runs a local `grpc.aio` server for the
  Grok batch client.
- `tests/model/test_response_headers.py`: one table of five providers
  (Anthropic, OpenAI, OpenAI-compatible, Groq, Mistral) driven through mock
  transports, with hand-written wire responses including a body cut short.
- `tests/model/providers/test_bedrock_hooks.py`: a loopback HTTP server
  that real aiobotocore talks to through `base_url`, including responses
  cut short. `tests/model/providers/test_bedrock_streaming.py` encodes AWS
  event-stream frames by hand.
- `tests/model/test_chatapi_retry.py`: `httpx.MockTransport` for the shared
  REST helper.

Each of these covers one behaviour for the providers its author touched;
none is a matrix, and none records where its response bodies came from.

### How each in-scope provider reaches the network

| Provider (wire format) | SDK | Transport in production | Accepts a loopback endpoint |
|---|---|---|---|
| OpenAI Chat Completions, OpenAI Responses | `openai` | httpx2, client built by Inspect | `base_url` |
| OpenAI-compatible (`openai-api/...` and subclasses) | `openai` | httpx2, client built by Inspect | `base_url` |
| Anthropic Messages | `anthropic` | httpx2, client built by Inspect | `base_url` |
| Google Gemini API | `google-genai` | aiohttp under asyncio (httpx under trio) | `base_url` |
| Bedrock Converse / ConverseStream | `aiobotocore` | aiohttp, SigV4 signed | `base_url` (endpoint URL) |
| Grok | `xai_sdk` | gRPC (`grpc.aio`) | `base_url` with `use_insecure_channel=True` |

`httpx.MockTransport` reaches only the first three, and only by replacing
the client Inspect builds with one the test supplies. Google's injection
point (`HttpOptions.httpx_async_client`) switches the SDK from aiohttp to
its httpx path, which production uses only under trio. botocore's
`Stubber` works on parsed operation dictionaries, below HTTP parsing and
event-stream decoding. A loopback server reaches all six through their
production path. A spike for this design confirmed it for the two that
`MockTransport` cannot reach: the unmodified Google provider (aiohttp path)
retried a served 429 and turned a served 400 "exceeds the maximum number of
tokens" into `stop_reason="model_length"`, and the unmodified Anthropic
provider retried a streamed `overloaded_error` event that followed
`message_start`. The Bedrock and Grok tests above already do the same.

All six SDKs are in the `dev` extra and the locked environment the PR test
job installs.

## Design

The suite has four parts: **fixtures** (what a provider sends), a **player**
(a loopback server that sends it), **provider adapters** (how to point a
provider at the player) and **scenarios** (the table: how a fixture is
delivered and what Inspect must do). Fixtures and adapters are per
provider; scenarios are written once and know nothing about any provider.
It lives under `tests/model/provider_suite/` and runs as part of plain
`pytest`.

### Scenarios and expected results

Each scenario runs once per in-scope provider, and once per streaming mode
where it says "both", with the provider's `streaming` model argument set
explicitly. The expected result is asserted only on public outcomes: the
`ModelOutput` returned, the exception raised, the retries reported through
`report_http_retry` (kind and `retry_after`), and the requests the player
received. A scenario never reads provider internals.

| # | Scenario | Streaming | Delivery | Expected result |
|---|---|---|---|---|
| 1 | Rate limit | both | `rate_limit` fixture, then `ok` | `generate` returns the `ok` output; the retry is reported as `rate_limit` with `retry_after` equal to the wait the fixture names |
| 2 | Transient status | both | `transient` fixture (5xx or overloaded), then `ok` | returns the `ok` output; retry reported as `transient` |
| 3 | Mid-stream error | streamed | `mid_stream_error.transient` (200, some events, then an error event or frame), then `ok`; likewise `mid_stream_error.rate_limit` | returns the `ok` output with none of the first attempt's partial content; retry reported with the same kind as scenarios 1 and 2 |
| 4 | Connection dropped | both | `ok` with the connection closed part-way through the body, then `ok` | returns the `ok` output; retry reported as `transient` |
| 5 | Empty stream | streamed | 200 with stream headers and no events, then `ok` | returns the `ok` output; retried |
| 6 | Stalled response | both | `ok` with headers sent and the body held, with `attempt_timeout` set; then `ok` | the first attempt ends as an attempt timeout and is retried; returns the `ok` output |
| 7 | Bad request | non-streamed | `bad_request` fixture | `generate` raises; exactly one request reached the player (no retry at any layer) |
| 8 | Safety block | both | `content_filter` fixture | returns an output with `stop_reason="content_filter"`; no exception, no retry |
| 9 | Prompt too long | non-streamed | `model_length` fixture | returns an output with `stop_reason="model_length"`; no exception, no retry |
| 10 | Cut off at max tokens | both | `max_tokens` fixture | returns an output with `stop_reason="max_tokens"`, the partial text and the fixture's usage |
| 11 | Credential refresh with a request in flight | non-streamed | with an API-key override hook installed: request A is held; request B gets `auth_failure` (401); B's retry must carry the new key; then A is answered `ok` | B succeeds with the new key; A completes normally on the connection it started on; no request after the refresh carries the old key |
| 12 | Concurrent requests stay separate | both | two requests with different generate settings, held until both have arrived, answered `ok` and `ok.alt` | each request body carries only its own settings; each output carries only its own content and usage |
| 13 | Reasoning and tool call replayed | both | `reasoning_replay` (two recorded exchanges): turn 1 returns reasoning plus a tool call; the scenario sends the tool result | the turn-2 request carries the turn-1 reasoning (signatures or encrypted content) unchanged and in the positions of the recorded turn-2 request that the live API accepted |

Rows 1, 3, 8, 9, 10, 11, 12 and 13 are the issue's eight. Rows 2, 4, 5, 6
and 7 cost no provider data beyond the `ok`, `transient` and `bad_request`
fixtures, and cover failures that recurred in the analysis (retries on
dropped connections, an empty stream, a timed-out call failing with a bare
cancellation, and permanent errors that must not loop).

Expected results are written as Inspect behaves today by design. Where a
provider does not meet one today, the cell is a gap (below), never a
weaker expectation for that provider.

### The matrix is complete by construction

Every (provider, scenario, streaming mode) cell is in exactly one state:

- **covered**: its fixture exists and the scenario passes;
- **gap**: the provider does not meet the expected result today. The cell
  runs as a strict expected failure carrying a link to the bug filed for
  it, so a fix that makes it pass fails the suite until the gap entry is
  removed;
- **does not apply**: the provider cannot produce the case (for example a
  provider with no streaming API, or no server-side safety block), with a
  one-line reason.

One check fails the suite when a cell has no fixture and no entry, or when
an entry names a provider or scenario that does not exist. Adding a
scenario row therefore turns every provider's cell red until each has a
fixture or an entry, and adding a provider shows its whole row at once.
This is how a bug found for one provider becomes a check for all of them.

### Fixture format

A fixture is a JSON file at
`tests/model/provider_suite/fixtures/<wire>/<case>.json`, parsed by a
strict schema: an unknown field, an unknown wire, an unknown case or a body
that does not match its wire's codec fails test collection, not a test.

```json
{
  "wire": "anthropic-messages",
  "case": "mid_stream_error.transient",
  "source": {
    "kind": "incident",
    "date": "2026-09-04",
    "model": "claude-sonnet-4-6",
    "evidence": "request id req_..., scheduled live run of 2026-09-04: error event overloaded_error after message_start"
  },
  "exchanges": [
    {
      "request": {"method": "POST", "path": "/v1/messages", "body": null},
      "response": {
        "status": 200,
        "headers": {"content-type": "text/event-stream", "request-id": "req_..."},
        "events": [
          {"event": "message_start", "data": {"type": "message_start", "message": {"...": "..."}}},
          {"event": "error", "data": {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}}
        ]
      }
    }
  ]
}
```

- `wire` names the wire format, not the provider, so providers that speak
  the same format share fixtures (every OpenAI-compatible adapter uses
  `openai-chat`). The first-wave wires are `openai-chat`,
  `openai-responses`, `anthropic-messages`, `google-genai`,
  `bedrock-converse` and `xai-grpc`.
- `case` is one of the cases the scenarios use: `ok`, `ok.alt`,
  `rate_limit`, `transient`, `mid_stream_error.transient`,
  `mid_stream_error.rate_limit`, `bad_request`, `auth_failure`,
  `content_filter`, `model_length`, `max_tokens` and `reasoning_replay`.
  A case that differs by streaming mode has a `.streamed` and a
  `.non_streamed` file (`ok.streamed.json`); a case with one file serves
  both modes.
- `source.kind` is `recorded` (captured from the live API by record mode,
  with the SDK version that captured it), `incident` (reconstructed from a
  real failure, with its evidence: request id, log, date) or `documented`
  (from the provider's published error reference, with its URL). There is
  no kind for an invented response: a fixture states where its bytes came
  from.
- `exchanges` is one request/response pair, or several for a multi-turn
  case (`reasoning_replay`). `request.body` is the request the live API
  received, kept only when a scenario compares against it (row 13) and
  otherwise `null`; `request.path` lets the player refuse a request to an
  endpoint the fixture does not expect.
- A response is one of: `body` (a JSON document), `events` (a stream, each
  event an object in its wire's shape: SSE `event`/`data` for the OpenAI,
  Anthropic and Google wires; event type, message type and payload for
  AWS event-stream frames, including exception frames), or, for
  `xai-grpc`, a gRPC status, details and a list of messages in protobuf
  JSON form. Each wire's codec turns these into exact wire bytes, so a
  fixture never stores base64 or framing.
- Headers are stored from an allowlist: content type, request ids, and the
  retry and rate-limit headers the providers read. Request headers are not
  stored.

Fixtures hold only what a provider sends. How it is delivered (held until
another request arrives, cut part-way through, stalled, followed by
another response) belongs to the scenario, so one `ok` fixture serves rows
1 to 6, 11 and 12.

### The player

The player is a loopback server the scenario points the provider at. It
guarantees:

- It binds `127.0.0.1` on an ephemeral port, per test, so tests run in
  parallel under xdist, and it never makes an outbound connection.
- It serves each fixture's bytes exactly as its wire codec encodes them:
  HTTP/1.1 with JSON bodies or streamed bodies for the HTTP wires, a gRPC
  server for `xai-grpc`.
- It supports the delivery faults the scenarios need and nothing else:
  close the connection part-way through a body, send headers and hold the
  body until the scenario ends, hold a response until named requests have
  arrived or been answered.
- It records every request it receives (path, headers, body) for the
  scenario's assertions. A request it has no response for fails the test
  with the request's path, rather than hanging or being answered by a
  default. An adapter may declare standing answers for auxiliary endpoints
  its provider calls around a generate (token counting, model listing).
- It runs on its own thread with its own event loop, so a held or stalled
  response never blocks the test's loop and the same player serves asyncio
  SDKs and aiobotocore alike.
- No scenario waits for real backoff intervals or server-suggested waits.
  The reported `retry_after` must still equal the wait the fixture names;
  how the wait is skipped (the repo's existing retry-wait patching, a patched
  SDK sleep) is the implementation's choice.

### Provider adapters

An adapter is the only provider-specific code in the suite. It names the
provider's wire format, the model name and model arguments that point it at
the player (`base_url`, `use_insecure_channel` for Grok, `responses_api`
for OpenAI), the credential setup (a fake key, fake AWS credentials and
region), the streaming modes it supports, and any auxiliary-endpoint
answers. It never patches the provider. The model name is a current model
of the family, chosen so the provider takes its ordinary path (a reasoning
model for `reasoning_replay`).

First-wave adapters, chosen by where the analysis found bugs and by wire
coverage:

| Adapter | Wire |
|---|---|
| `openai` (Chat Completions) | `openai-chat` |
| `openai` (Responses) | `openai-responses` |
| `openai-api` (OpenAI-compatible, standing in for its subclasses) | `openai-chat` |
| `anthropic` | `anthropic-messages` |
| `google` (Gemini API) | `google-genai` |
| `bedrock` (Converse) | `bedrock-converse` |
| `grok` | `xai-grpc` |

A later adapter (Groq, Mistral, Azure AI, a hosting variant, a long-tail
OpenAI-compatible subclass such as Perplexity) is one adapter entry plus
fixtures for any new wire; its row then appears in the matrix and must be
completed before the suite passes. Which providers join is the tiering
decision the issue leaves for usage data; the suite takes whatever list it
is given.

### Fixture capture and refresh

**Recorded fixtures.** A record mode, run by hand with a provider's key and
never in CI, points the provider at the player acting as a recording
reverse proxy to that provider's real endpoint (for Grok, a recording gRPC
interceptor), runs the scenario's request, and writes the exchange in the
fixture format. It records `ok`, `ok.alt`, `max_tokens`, `model_length`,
`reasoning_replay`, and `content_filter` where a provider has a reliable
trigger. Record mode drops every request header and every response header
outside the allowlist, sends only the suite's own fixed prompts, and writes
`source` with the date, model and SDK version.

**Incident fixtures.** Error cases that cannot be triggered on demand come
from real failures. An eval log keeps, for every model call, the provider's
request ids with each attempt's HTTP status (`ModelEvent.request_ids`), the
error text and traceback, and the raw call (`ModelCall`), which for many
errors holds the parsed error body. A helper script reads one model event
from a log and writes a fixture skeleton: wire, status, error body when the
call holds one, and `source` filled from the request ids and error text.
The author completes the body from that evidence (the SDK's error text
usually quotes it) and replaces any message content with neutral text. An
incident fixture is therefore a reconstruction, but of wire data that the
log shows a server sent, which does not change when the SDK does.

**Documented fixtures.** Where a provider publishes its error format (status
and body for rate limits, context-length and safety errors) and no incident
exists yet, the fixture is written from that reference and says so.

**Refresh.** Recorded fixtures are re-recorded when a provider changes its
response format or a new model family changes the shape of a case (a new
reasoning block, a new usage field); the re-record is a reviewed diff in a
PR like any other. Incident and documented fixtures are append-only:
servers and proxies keep sending old shapes, so a new error shape is added
as another fixture for the same case (for example
`content_filter.biorisk.json`) rather than replacing the old one. A case
with several fixtures runs its scenario once per fixture.

### From a live failure to a check for every provider

1. The scheduled live run, or a user, hits a provider failure.
2. The fix PR adds the failing response as an incident fixture for that
   provider's wire. If an existing scenario covers the case, the fixture
   makes that cell fail before the fix and pass after it.
3. If no scenario covers it, the PR adds a scenario row with its expected
   result. The completeness check then fails for every other provider until
   each has a fixture, a gap entry with a filed bug, or a "does not apply"
   reason, so the class is checked for every provider in PR CI from the
   PR that found it.
4. The rule is written in `AGENTS.md`, next to the model-provider row of
   the gated-tests guidance, and in the suite's README: a provider change
   that alters how a response is interpreted (errors, stop reasons, stream
   reading, retries, client lifecycle) lands with a suite fixture, not only
   a bespoke unit test.

Because the suite is part of plain `pytest`, the scheduled live run also
runs it against the newest SDKs, without keys, so an SDK release that
changes how it surfaces a stored error shape fails a suite cell there
before it reaches a user.

### Relation to existing tests

The suite does not remove existing tests. `test_should_retry_classification.py`
stays as fast unit coverage; a hand-built-exception test whose case a suite
cell now covers for the same provider may be deleted in a later change.
New provider regressions of the kinds in the table go to the suite.
`test_token_refresh.py` keeps its provider-specific cases (vLLM managed
servers, Azure AD tokens, Grok batch), which row 11 does not replace.

## Alternatives considered

**`httpx.MockTransport` for every provider, with separate hooks for Google
and Bedrock (the issue's sketch).** This is what the existing tests do and
it runs inside the test's event loop. It lost because it reaches only three
of the six transports, and for those only by replacing the client Inspect
builds with the test's own: the construction code (timeouts, default
clients, HTTP hooks) is where some of the analysis's bugs were, and a
`MockTransport` test cannot see it. Google would need its trio-only httpx
path or an aiohttp mock, and Bedrock a botocore `Stubber` that skips event-
stream decoding, so the suite would maintain three injection mechanisms
instead of one server that every SDK already knows how to talk to. The cost
of the loopback server is a thread per test and a fault vocabulary limited
to what a real server can do; the second is intended.

**VCR-style cassettes (vcrpy, pytest-recording).** They record and replay
one fixed sequence. Their interception is per HTTP library, so httpx2 (which
the OpenAI and Anthropic SDKs use, and which is a separate package from
httpx) and gRPC need support of their own, and they cannot express the
scenarios' delivery (holding one response until another request arrives,
cutting a stream, stalling), which is where most rows live.

**Keep adding per-provider tests with hand-built exceptions.** Cheapest per
fix, and the state that produced the analysis: each test encodes a belief
about one SDK version and covers one provider.

**Fixtures as Python data inside test modules.** The existing tests do
this. A data file can carry its source, be written by record mode and the
log helper, and be validated by one schema; Python constants cannot be
written by tools and drift without review.

**Assert provider internals (`should_retry` decisions, parsed responses)
instead of `Model.generate` outcomes.** Easier to debug, but it ties the
table to each provider's code shape and would not have caught bugs where
the classification was right and the stream loop never reached it.

## Compatibility and migration

None. The change adds tests, fixtures, a helper script and a paragraph in
`AGENTS.md`; no public API, CLI, stored format, log schema or viewer type
changes. Every first-wave provider is pointed at the player through model
arguments it already accepts (`base_url`, `use_insecure_channel`,
`streaming`, `responses_api`), so no provider needs a test seam.

The fixture format is a stored format inside the test tree only. It is
versioned by the schema in the suite; a format change rewrites the
fixtures in the same PR.

## Security

- **Untrusted input reaching the new code.** None at test time: fixtures
  are committed test data, reviewed in PRs, and the player binds loopback
  only and makes no outbound connection.
- **Record mode** handles real API keys. It writes no request header, so no
  key reaches a fixture; it forwards only to the provider endpoint its
  adapter names, not to a URL taken from the request; it runs only by
  hand.
- **Incident fixtures** start from eval logs, which can hold users' prompts
  and outputs. The helper copies only status, error body and identifiers,
  never message content from the call's request, and the author replaces
  any content in the error body with neutral text before committing.
  Provider request ids are kept; they identify a request to the provider
  and carry no credential.
- The suite strengthens existing security fixes only where they are
  scenario-shaped (per-request isolation, row 12); media and bridge
  hardening stay with their own tests.

## Test environment

None new. The suite needs no network beyond loopback, no Docker and no
keys, and runs in the existing PR test job on the locked SDKs and in the
scheduled live run on the newest ones. Record mode needs a provider key
and runs only by hand. The suite must keep its share of the PR test job
small: no real waits, one player per test, and fixtures small enough to
load at collection.

## Implementation plan

1. **Framework and the first two wires.** Fixture schema and loader, the
   HTTP player with the JSON and SSE codecs and the delivery faults, the
   completeness check with gap and "does not apply" entries, the scenario
   table for rows 1 to 10, and adapters for `openai` (Chat Completions),
   `openai-api` and `anthropic`. Record mode for HTTP wires, and recorded
   `ok`, `ok.alt`, `max_tokens` and `model_length` fixtures for these
   wires; error fixtures from incidents and documentation. Current
   failures become gap entries with filed bugs. Files:
   `tests/model/provider_suite/` (fixtures, player, adapters, scenarios,
   README).
2. **OpenAI Responses, Google and Bedrock.** Their adapters and fixtures;
   the AWS event-stream codec (exception frames included).
3. **Concurrency and replay rows.** Rows 11, 12 and 13 for every adapter
   so far, with recorded `reasoning_replay` fixtures.
4. **Grok.** The gRPC player and codec, the record interceptor, the
   adapter and its fixtures.
5. **Capture from logs and the rule.** The helper that writes a fixture
   skeleton from an eval log's model event (`scripts/`), the suite README's
   capture and refresh procedure, and the `AGENTS.md` rule.

Each step leaves a passing suite: a cell a step does not reach yet is not
in the matrix until its adapter or row lands.

## Open questions

- **Should Grok be in the first wave?**

  What I found: Grok had nine fixes in the analysis, the most after OpenAI
  and Anthropic, but it is the only gRPC provider: it needs a second player
  (a `grpc.aio` server, already used in `test_token_refresh.py`), a protobuf
  codec and a record interceptor, roughly a step on its own.

  Options:
  - (a) First wave, as step 4 (the plan above).
  - (b) Later, with the other adapters, once usage data sets the tiers.

  Recommendation: (a). The gRPC error surface (status codes, details
  strings, cancellations under `attempt_timeout`) is where its bugs were,
  and nothing else in the suite covers it.

  Confidence: high

- **Should the "provider fix lands with a fixture" rule go in `AGENTS.md`,
  which binds external contributors too?**

  What I found: `AGENTS.md` already tells provider contributors which gated
  tests to run. A rule there makes the fixture part of every provider PR;
  a rule only in the suite's README reaches only people who open it.

  Options:
  - (a) `AGENTS.md` and the README (the design as written).
  - (b) The README only, applied by maintainers in review.

  Recommendation: (a), worded as a requirement for changes to error, stop
  reason, streaming, retry or client-lifecycle handling, so translation
  fixes are not caught by it.

  Confidence: low (it adds a requirement to the contribution policy, which
  is a maintainer call)

## Not this design

- Keep the raw bytes of an error response (status, headers, body) in the
  `ModelCall` of a failed call, so an incident fixture can be cut from a log
  instead of reconstructed.
- A drift check in the scheduled live run: re-record the recorded fixtures
  with keys and compare their structure (fields and types, not values) to
  the committed ones.
- Have `triage-test-failures.yml` in `meridianlabs-ai/actions` propose the
  incident fixture when it triages a provider failure.
- Ideas 2 to 5 of the issue: a shared stream wrapper, provider error kinds
  mapped by the base, the remaining in-place credential refreshes (Google,
  Bedrock, Mistral, Azure AI, SageMaker still close and rebuild), capability
  config, the live run's skip key and missing credentials, provider tiers.
  The suite's gap entries are the evidence for which of these to do first.
