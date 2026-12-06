# Offline provider test suite

## Overview

Every model provider must get a fixed set of hard cases right: a rate limit,
an error that arrives in the middle of a stream, a safety block, a prompt
that is too long, concurrent requests that must stay separate, and a few
more. Today each provider is checked against these cases one bug
at a time, and mostly by hand-built SDK exceptions that test what we believe
the SDK raises rather than what it does.

This design adds one offline suite: a table of scenarios, each with the
result Inspect should produce, run for every in-scope provider in ordinary
PR CI. Each scenario plays a provider's real wire response (status, headers,
body or stream events, stored as a fixture file) from a local server on the
loopback interface, through the provider's real SDK and Inspect's real
client setup, and checks what `Model.generate` returns, raises or retries.
Normal responses are captured once from the live APIs by a short script
per wire format; error responses come from real failures and provider
documentation. Either way a fixture keeps the payload bytes and protocol
headers the SDK reads to decide what an error means. When the scheduled
live run finds a bug for one provider, its fix adds a fixture, and when
the bug is a new kind of case it adds a scenario row that every other
provider must then cover or record as a tracked gap.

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
  a recorded gap, a tracked missing fixture, or a recorded "does not
  apply", and the suite fails when a cell is none of these.
- A stored fixture format that replays a response as faithfully as the SDK
  needs to interpret it the same way, a guarantee for how normal fixtures
  are captured from the live APIs, a procedure for turning a real failure
  into a fixture, and a rule for refreshing them.
- A rule, written where provider contributors read it, that a change to a
  provider's error, stop-reason, streaming, retry or client-lifecycle
  handling lands with a fixture in the suite.

Non-goals:

- Checking the requests Inspect sends. The suite checks how Inspect reads
  responses; whether a provider accepts a request is for the live API, and
  the scheduled live run stays that check. The issue's "reasoning plus tool
  call, replayed next turn" row is the one row that checks a request; it is
  left to its own later change (see "Not this design"), and replay stays
  covered by the live tests and the existing offline replay tests.
  The player reads requests only for which endpoint they call and how
  many arrived.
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
- Trio: the suite runs on asyncio only (marked `skip_if_trio`). Several
  in-scope SDKs run only on asyncio (aiobotocore, Google's aiohttp path),
  and trio-specific provider failures stay with the existing `--runtrio`
  tests.

## Current behaviour

### Where provider behaviour is decided

- **Retry is central.** `Model.should_retry` (`src/inspect_ai/model/_model.py`)
  retries attempt and stream-idle timeouts, an empty 200 stream
  (`NoStreamDataError`) and a known anyio close race for every provider,
  then asks the provider's `ModelAPI.should_retry`, which returns a
  `RetryDecision` (`rate_limit` or `transient`, with any server-suggested
  `retry_after`). Every retry Inspect makes is reported through
  `report_http_retry` (`src/inspect_ai/_util/retry.py`) with its kind and
  wait. Retries an HTTP SDK makes on its own are reported the same way by
  the HTTP hooks in `src/inspect_ai/model/_providers/util/hooks.py`, with
  two exceptions where an SDK's own retry is not reported today. Grok: the
  xAI SDK retries `UNAVAILABLE` inside native gRPC, and `GrokAPI` installs
  no interceptor that reports it (its `disable_retry` model argument turns
  the native retries off). Google under asyncio: `GoogleGenAIAPI` installs
  its hooks on the SDK's httpx client, but production asyncio requests go
  through aiohttp, and the SDK retries a connection that fails before any
  response arrives on its own there (after a 1 to 10 second sleep, when no
  retry options are configured), outside those hooks. A 5xx response is
  not retried by the SDK and reaches Inspect's classifier directly.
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
- **Idea 2a (credential refresh without disturbing other requests) has
  landed, for API-key refresh, for every provider that shares a client**
  (`OpenAIAPI`,
  `AnthropicAPI`, `GroqAPI`, `OpenAICompatibleAPI` and `VLLMAPI` update
  the key in place; Google, Mistral, Azure AI and Grok build a client per
  call; Bedrock takes no API key). Anthropic's `ANTHROPIC_AUTH_TOKEN`
  path still closes and rebuilds the client on refresh.
  `test_refresh_preserves_concurrent_requests` in
  `tests/model/test_token_refresh.py` checks the OpenAI, OpenAI-compatible,
  Anthropic and Groq providers with their real SDKs and a request in
  flight; vLLM has refresh tests of its own in the same file.
- **Idea 2b (one wrapper for streamed responses) has not landed.** There is
  no shared stream reader; each provider's loop raises and classifies its
  own mid-stream errors.

### Existing offline tests the suite builds on

- `tests/model/test_should_retry_classification.py`: about 60 tests that
  build SDK exceptions by hand (OpenAI, Anthropic, Groq, Mistral, Azure,
  Bedrock, Google, Grok, SageMaker, Together) and check `should_retry`.
- `tests/model/test_token_refresh.py`: the check for credential refresh,
  which the suite leaves to it. It serves 401 then 200 through `httpx2.MockTransport` (or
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
where it says "both", with the mode selected explicitly by the provider's
adapter (providers name the option differently: most take `streaming`, the
OpenAI-compatible provider takes `stream`). The expected result is asserted
only on public outcomes: the `ModelOutput` returned, the exception raised,
the retries reported through `report_http_retry` and their kind,
and, in row 6, the number of requests the player received. A scenario
never reads provider internals.

| # | Scenario | Streaming | Delivery | Expected result |
|---|---|---|---|---|
| 1 | Rate limit | both | `rate_limit` fixture, then `ok` | `generate` returns the `ok` output; the retry is reported as `rate_limit` |
| 2 | Transient status | both | `transient` fixture (5xx or overloaded), then `ok` | returns the `ok` output; retry reported as `transient` |
| 3 | Mid-stream error | streamed | `mid_stream_error` (200, some events, then a transient error event or frame), then `ok` | returns the `ok` output with none of the first attempt's partial content; retry reported as `transient` |
| 4 | Connection dropped | both | the connection closed (part-way through the `ok` body when the error must reach Inspect; before any response headers in the SDK-retry run), then `ok` | returns the `ok` output; retry reported as `transient` |
| 5 | Empty stream | streamed | 200 with stream headers and no events, then `ok` | returns the `ok` output; retried |
| 6 | Bad request | non-streamed | `bad_request` fixture | `generate` raises; exactly one request reached the player (no retry at any layer) |
| 7 | Safety block | both | `content_filter` fixture | returns an output with `stop_reason="content_filter"`; no exception, no retry |
| 8 | Prompt too long | non-streamed | `model_length` fixture | returns an output with `stop_reason="model_length"`; no exception, no retry |
| 9 | Cut off at max tokens | both | `max_tokens` fixture | returns an output with `stop_reason="max_tokens"`, the partial text and the fixture's usage |
| 10 | Concurrent requests stay separate | both | two requests held until both have arrived, one answered `ok` and the other `max_tokens` | the two outputs are one complete `ok` output and one complete `max_tokens` output, in either order, each consistent in content, stop reason and usage |

Rows 1, 3, 7, 8, 9 and 10 are six of the issue's eight. Its replay row is
left out (see "Goals and non-goals"), and so is its credential-refresh
row: only the providers that share a client across requests can fail it,
and among the first wave those are the OpenAI, OpenAI-compatible and
Anthropic providers, which `test_refresh_preserves_concurrent_requests`
already checks with their real SDKs (see "Not this design"). Rows 2, 4,
5 and 6 cost no
provider data beyond the `ok`, `transient` and `bad_request` fixtures, and
cover failures that recurred in the analysis (retries on dropped
connections, an empty stream, and permanent errors that must not loop).
Row 10 checks outputs only, like the rest of the suite. The player does
not tell the two requests apart, so it does not decide which caller gets
which fixture, and the row asserts the pair rather than who received
what. It catches state shared while handling responses (content, stop
reason or usage from one response appearing in the other's output); a
request setting leaked from one call into the other does not change the
player's answer and is not caught here.

Row 1 does not check the reported wait (`retry_after`), because nothing
in Inspect consumes it today. Once `retry_after` feeds request backoff
(`ModelAPI.retry_wait()`), the row should check the wait as well.

Expected results are written as Inspect behaves today by design. Where a
provider does not meet one today, the cell is a gap (below), never a
weaker expectation for that provider.

**Which layer retries.** Several SDKs retry a rate limit, a 5xx or a
dropped connection themselves before Inspect sees anything, and Inspect
reports those retries through its HTTP hooks. Served one error then
`ok`, such an SDK recovers on its own and Inspect's own retry
classification (`ModelAPI.should_retry` on the exception the SDK raises)
never runs, and that classification is what the suite exists to protect.
So every retryable row (1 to 5) guarantees recovery when the error
reaches Inspect: the error gets past the SDK's own retries, Inspect
classifies the exception the SDK raises, retries it with the row's kind,
and returns the `ok` output. Rows 1, 2 and 4 also run with the SDK's
retries left as in production and a single error, where recovery inside
the SDK must report the same kind. Both runs always run; where
an SDK does not retry a case itself, they give the same result. The
adapter decides how an error gets past its SDK, through settings the
provider already reads (a model argument turning the SDK's retries off,
such as `max_retries` for the OpenAI and Anthropic providers or
`disable_retry` for Grok; for Bedrock, botocore's `AWS_MAX_ATTEMPTS`
environment setting set to 1, which applies because the provider's
client config sets the adaptive retry mode but no attempt count) or by
serving the error as many times as the SDK's retry budget. Bedrock takes
no model argument for this: its client config is fixed in
`BedrockAPI.generate`, and a `config` model argument collides with it.
Neither run
uses a hand-built exception or a production change. The two runs are
delivery variants within one cell (see the matrix below). Row 4's
SDK-retry run closes the connection before any response headers, the
drop an SDK retries on its own when it retries connections at all
(Google's aiohttp path retries only that one; a body cut there raises to
Inspect), while its other run cuts the body part-way, which the SDK
hands to Inspect once its retries are off. Where an SDK's own retry goes
unreported today (Grok's native gRPC retries and Google's aiohttp
connection retry, see "Current behaviour"), the reporting assertion
stays and each SDK-retry test that reaches that retry starts as a gap.

Rows 3 and 4 test the retry path, so their fault comes before any point a
provider can resume from natively. Google's streaming protocol marks
checkpoints, and a stream that drops after one is continued from the
checkpoint with the content so far kept and no retry reported; that is
correct behaviour, not a retry. Where a wire has such a protocol, the
mid-stream error and the dropped connection are placed before its first
checkpoint, and resumption after a checkpoint stays with the provider's
own tests.

### The matrix is complete by construction

A cell is a (provider, scenario, streaming mode). A scenario can run
several fixtures in one cell (a case gains fixtures as new error shapes
are added), and
rows 1, 2 and 4 run two delivery variants (the error reaching Inspect, and
the SDK retrying it). Each fixture and variant runs as its own test.
Completeness is checked per cell; outcomes are recorded per test. Every
test a cell runs is in one state:

- **covered**: the scenario passes;
- **gap**: the provider does not meet the expected result with this
  fixture and variant today. Only this test runs as a strict expected
  failure, carrying a link to the bug filed for it, so a fix that makes it
  pass fails the suite until the gap entry is removed, while the cell's
  other tests keep running as ordinary tests and a regression in any
  of them fails as usual. A gap expects only the failure it names: a gap
  that covers a missing retry report (Grok's and Google's SDK retries)
  keeps the recovery and output checks hard, so a failure to recover or
  a wrong output in that test still fails CI.

A cell with no fixture yet is in one of two states:

- **missing**: no fixture yet. The entry links the issue tracking the
  missing fixture (one issue may cover a whole new row) and the cell is
  reported as skipped with that link. A missing cell does not run, so it
  is never counted as passing;
- **does not apply**: the provider cannot produce the case (for example a
  provider with no streaming API, or no server-side safety block), with a
  one-line reason. The entry covers the whole cell, and stays valid when
  another adapter on the same wire has that fixture: fixtures are shared
  per wire, and a wire's fixture fills only the cells of adapters for
  which the case applies.

A fixture is eligible for a cell when it is on the cell's wire and its
mode is the cell's streaming mode or `both`. A wire has one `ok` fixture
per streaming mode, and every row that serves an `ok` uses it: after an
error, beside `max_tokens` in row 10, and as the response rows 4 and 5
cut or replace, so those two rows run once per mode and variant. Each
other row runs once per eligible fixture of the case it names (row 10
of `max_tokens`), so each test is named by that fixture and its variant.
A cell has a runnable test when the case its row names has an eligible
fixture and, where the row serves an `ok`, the cell's mode has one. One
check fails the suite when an applicable cell has no
runnable test and no entry, when a cell has a "missing" entry although
it has a runnable test (so a non-streamed fixture does not conflict with
a streamed cell's "missing" entry, and a streamed `max_tokens` without a
streamed `ok` leaves row 10's streamed cell missing), or when an entry
names a provider, scenario, fixture or variant that does not exist. A
gap entry names one test by its fixture under test and variant, and the
check refuses one that is not a runnable test of that cell; the cell's
other tests keep their hard checks.
Adding a scenario row therefore
turns every provider's cell red until each has a fixture or an entry, and
adding a provider shows its whole row at once. A fix that adds a row
writes the fixture for the provider it fixes and may record the others as
missing under one tracking issue; it need not capture fixtures for every
provider in the same PR. This is how a bug found for one provider becomes
a tracked obligation for all of them, and a check for each as its fixture
lands.

### Fixture format

A fixture is a JSON file at
`tests/model/provider_suite/fixtures/<wire>/<name>.json`, parsed by a
strict schema: an unknown field, an unknown wire, an unknown case or a
response that its wire's codec cannot encode fails test collection, not a
test.

```json
{
  "wire": "anthropic-messages",
  "case": "mid_stream_error",
  "mode": "streamed",
  "source": {
    "kind": "incident",
    "date": "2026-09-04",
    "model": "claude-sonnet-4-6",
    "evidence": "request id req_..., scheduled live run of 2026-09-04: error event overloaded_error after message_start"
  },
  "response": {
    "status": 200,
    "headers": {"content-type": "text/event-stream", "request-id": "req_..."},
    "events": [
      {"event": "message_start", "data": {"type": "message_start", "message": {"...": "..."}}},
      {"event": "error", "data": {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}}
    ]
  }
}
```

- `wire` names the wire format, not the provider, so providers that speak
  the same format share fixtures. An adapter's wire is the API it
  exercises, not its provider class: the first-wave OpenAI-compatible
  adapter is configured for Chat Completions and uses `openai-chat`, while
  an adapter that speaks Responses (the OpenAI-compatible provider with
  Responses selected, or Perplexity, which always uses it) uses
  `openai-responses`. The first-wave wires are `openai-chat`,
  `openai-responses`, `anthropic-messages`, `google-genai`,
  `bedrock-converse` and `xai-grpc`.
- `case` is one of the cases the scenarios use: `ok`, `rate_limit`,
  `transient`, `mid_stream_error`, `bad_request`, `content_filter`,
  `model_length` and `max_tokens`.
- `mode` is `streamed`, `non_streamed` or `both`: the streaming modes
  whose cells the fixture fills. A case whose shape differs by mode has a
  fixture for each mode (OpenAI's biorisk block is a 400 when
  non-streamed and an error event when streamed, so it is two fixtures);
  a shape the server sends before choosing a mode, such as a 429, is one
  fixture with `both`. The mode is a claim about provenance: the request
  modes the fixture's source shows the server sending this response for,
  so `both` needs evidence for both. That an SDK accepts a payload in a
  mode is not evidence that the server sends it in that mode, and where
  the evidence does not show a mode, none is guessed and the cell stays
  missing. Collection refuses a stream payload (`events`, or for
  `xai-grpc` a streamed message list) with any mode but `streamed`.
- The loader reads only the `case` and `mode` fields; the file name is
  a convention the suite's README states (case, then a free label, then
  the mode, as in `content_filter.biorisk.non_streamed.json`), not
  something the schema checks. Collection refuses a second `ok` fixture
  eligible for the same wire and mode; supporting a second normal
  response per wire and mode is future work (see "Not this design").
  Every wire needs a `mid_stream_error` fixture for row 3.
- Collection also refuses a fixture that no scenario runs: one whose mode
  covers none of the streaming modes of the rows that name its case. A
  streamed `model_length` (row 8 is non-streamed only) or a streamed
  `bad_request` (row 6) fails collection rather than looking like
  coverage, and a non-streamed `mid_stream_error` is already refused as
  a stream payload in the wrong mode. This is a property of the fixture
  alone, separate from a test that waits on a missing `ok`: a streamed
  `rate_limit` on a wire with no streamed `ok` is accepted, and row 1's
  streamed cell stays missing until the `ok` lands.
- `source.kind` is `recorded` (captured from the live API, with the date,
  model and SDK version that captured it), `incident` (reconstructed from a
  real failure, with its evidence: request id, log, date) or `documented`
  (from the provider's published error reference, with its URL). There is
  no kind for an invented response: a fixture states where its bytes came
  from.
- A fixture stores nothing about the request: no path, body or header.
  The wire's codec names its generate endpoints (on Bedrock, Google and
  Grok the streaming and non-streaming modes call different ones, so one
  fixture serving both modes could not name one path), and the player
  fails a request to any other endpoint.
- `response` is one response. Its payload is one of: `body` (a JSON
  document), `text` (a literal string served byte for byte, for a body
  that is not JSON or is malformed JSON, such as a truncated document or an
  HTML error page from a proxy), `events` (a stream), or, for `xai-grpc`, a
  gRPC status, details and trailing metadata with a list of messages in
  protobuf JSON form. A stream event is an object in its wire's shape: SSE
  `event`/`data` for the OpenAI, Anthropic and Google wires, where `data`
  is a JSON value or a literal string served as is (so a malformed or
  non-JSON data line replays as it arrived); event type, message type and
  payload for AWS event-stream frames, including exception frames. Each
  wire's codec turns these into wire bytes, so a fixture never stores
  base64 or framing. A body that is not UTF-8 text is refused by the
  schema until a real case needs one.
- `response.headers` (and, for `xai-grpc`, the trailing metadata) holds
  only headers on its wire's allowlist; the schema refuses any other
  header, so neither a capture script nor a hand-written incident fixture
  can carry one. Each wire's allowlist, kept with its codec, names the
  content type, the request-id headers, the retry and rate-limit headers
  its SDK and Inspect's HTTP hooks read, and the protocol headers its SDK
  uses to decide what an error means. Bedrock is the reason the last group
  exists: the same 400 and body parse as a `ThrottlingException`
  (retried) or an `ExpiredTokenException` (an auth failure) only with the
  matching `x-amzn-errortype` header, and as a bare 400 without it, so
  `x-amzn-errortype` is on the `bedrock-converse` allowlist. Adding a
  header to an allowlist is a reviewed change to the suite, made when a
  fixture shows an SDK reads it.
- Payloads are stored decoded and served unencoded. Content and transfer
  encodings (gzip and the like) and framing (content length, chunking) are
  transport concerns: SDKs decode them before they read a body. So
  `content-encoding`, `transfer-encoding` and `content-length` are on no
  allowlist, capture stores the decoded payload, and the codec serves the
  payload uncompressed with the framing headers it needs. A stored payload
  and its headers therefore cannot disagree about encoding. A case where
  the encoding itself is the failure is refused by the schema until a real
  one needs it.

Fixtures hold only what a provider sends. How it is delivered (held until
another request arrives, cut part-way through, repeated, followed by
another response) belongs to the scenario, so one `ok` fixture serves rows
1 to 5 and 10.

### The player

The player is a loopback server the scenario points the provider at. It
guarantees:

- It binds `127.0.0.1` on an ephemeral port, per test, so tests run in
  parallel under xdist, and it never makes an outbound connection.
- It serves each fixture's bytes exactly as its wire codec encodes them:
  HTTP/1.1 with JSON bodies or streamed bodies for the HTTP wires, a gRPC
  server for `xai-grpc`.
- It supports the delivery faults the scenarios need and nothing else:
  close the connection before response headers or part-way through a
  body, and hold responses until
  a given number of requests have arrived. A hold that is never met
  (for example, because a regression sends the requests one after
  another) fails the test within a bounded wait and says how many
  requests arrived, rather than leaving it to the suite-wide timeout.
- It counts the requests it receives, for row 6's assertion. A request
  to an endpoint other than its wire's generate endpoints, or one it has
  no response for, fails the test with the request's path, rather than
  hanging or being answered by a default; the test fails even when the
  provider swallows the error response it gets. With the adapters' call
  setup (see "Provider adapters"), no first-wave provider calls another
  endpoint on the suite's prompts, so there are no standing answers for
  auxiliary endpoints.
- Serving or holding a response never blocks the test's event loop.
- No scenario waits for real backoff intervals or server-suggested waits.
  Sleeps are skipped, by a mechanism the implementation chooses, so a
  test does not wait. One exception is allowed: a retry timer
  inside a native library that Python cannot control (gRPC's own retry
  backoff in the Grok SDK, about 0.1 seconds) may run for real, provided
  the adapter keeps the SDK's production retry settings and each such wait
  stays under a second; the suite never shortens it by changing what the
  SDK retries or how often.

### Provider adapters

An adapter is the only provider-specific code in the suite. It names the
provider's wire format, the model name and model arguments that point it at
the player (`base_url`, `use_insecure_channel` for Grok, `responses_api`
for OpenAI), the credential setup (a fake key, fake AWS credentials and
region), the streaming modes it supports and the model argument that
selects each (`streaming` for most first-wave providers, `stream` for the
OpenAI-compatible provider), how an error gets past its SDK's own
retries (see "Which layer retries"), and the cells that do not apply to
it. It never patches the provider. The model name
is a current model of the family, chosen so the provider takes its
ordinary path.

An adapter's call setup guarantees that every request the provider sends
is the scenario's own: no capability probe or other auxiliary call may
consume a scenario's fixture or enter row 10's barrier. Among the first
wave this concerns two adapters. The OpenAI Responses adapter: with a
reasoning model
and `GenerateConfig.reasoning_summary` unset, `OpenAIAPI.generate` first
probes `/responses` for reasoning-summary support, under a lock shared by
concurrent calls. The adapter therefore passes
`GenerateConfig(reasoning_summary="none")`, public configuration that
skips the probe. The Anthropic adapter: when a response carries a
non-empty thinking block and its usage has no `output_tokens_details`,
the provider counts the thinking text with a `/v1/messages/count_tokens`
request (`model_output_from_message` in
`src/inspect_ai/model/_providers/anthropic.py`). Leaving thinking
unconfigured does not avoid this: current models think adaptively by
default, and some (Opus 5.5) cannot turn thinking off. So a completed
Anthropic fixture carries no thinking block without
`usage.output_tokens_details`, and the player's rule that fails any
request to an endpoint other than its wire's generate endpoints (even
one the provider swallows, as it does a failed `count_tokens`)
enforces this at test time. The call
setup also keeps each request sendable: the
Anthropic adapter sets a small explicit `GenerateConfig.max_tokens`,
consistent with its fixtures, because with the budget unset a current
Claude model's default output limit trips the Anthropic SDK's
long-request guard, which refuses a non-streamed call before it reaches
the player.

First-wave adapters, chosen by where the analysis found bugs and by wire
coverage:

| Adapter | Wire |
|---|---|
| `openai` (Chat Completions) | `openai-chat` |
| `openai` (Responses) | `openai-responses` |
| `openai-api` (OpenAI-compatible, Chat Completions, standing in for its Chat subclasses) | `openai-chat` |
| `anthropic` | `anthropic-messages` |
| `google` (Gemini API) | `google-genai` |
| `bedrock` (Converse) | `bedrock-converse` |
| `grok` | `xai-grpc` |

A later adapter (Groq, Mistral, Azure AI, a hosting variant, a long-tail
OpenAI-compatible subclass such as Perplexity on `openai-responses`) is
one adapter entry plus fixtures for any new wire; its row then appears in the matrix and must be
completed before the suite passes. Which providers join is the tiering
decision the issue leaves for usage data; the suite takes whatever list it
is given.

### Size of the first wave

Each wire format needs about 11 fixture files: `ok`, `content_filter` and
`max_tokens` with mode `streamed` and with mode `non_streamed`, and one file each for
`rate_limit`, `transient`, `mid_stream_error`, `bad_request` and
`model_length`. Six wire formats make about 66 files (fewer where a cell
does not apply; the OpenAI-compatible adapter reuses the `openai-chat`
files). Each adapter
has 16 cells (six rows in both streaming modes, two streamed-only, two
non-streamed), so the seven first-wave adapters have 112 cells. Rows 1, 2
and 4 run two variants in each of their six cells, so an adapter runs 22
tests and the first wave about 154.

### Fixture capture and refresh

**Recorded fixtures.** Normal cases and the error cases a live API
produces on request (`ok`, `max_tokens`, `model_length`, and
`content_filter` where a provider has a reliable trigger) are captured from
the live API by a short script per wire, run by hand with a provider's key
and never in CI. The player only serves; it is never a recording proxy (a
proxy could not forward Bedrock's SigV4-signed requests to another host
without re-signing them). The capture guarantee, whatever the script:

- the response is a live response to one of the suite's fixed prompts;
- no request header is stored, and only response headers on the wire's
  allowlist are kept;
- the payload is stored as it arrived once the transport's content
  encoding is removed: structured JSON or events when they parse, literal
  text otherwise;
- `source` records the date, the model and the SDK version, and the
  fixture's `mode` is the mode of the capture request.

**Incident fixtures.** Error cases that cannot be triggered on demand come
from real failures. The suite's README says which eval-log fields to copy:
the provider's request ids with each attempt's HTTP status
(`ModelEvent.request_ids`), the error text and traceback
(`ModelEvent.error`, `ModelEvent.traceback`), and the raw call
(`ModelCall.response`), which for many errors holds the error body,
and the request's streaming mode, read from evidence about the call
rather than its content (the README says where a log shows it). Only
the derived mode is kept, as the fixture's `mode`. The
author builds the fixture from that evidence (the SDK's error text usually
quotes the body and names the error code), adds the protocol headers the
named error code implies on that wire (Bedrock's `x-amzn-errortype`, for
example), replaces any message content with neutral text, and puts the
request id and log in `source.evidence`. An incident fixture is therefore
a reconstruction, but of wire data that the log shows a server sent, which
does not change when the SDK does.

**Documented fixtures.** Where a provider publishes its error format (status
and body for rate limits, context-length and safety errors) and no incident
exists yet, the fixture is written from that reference and says so.

**Refresh.** Recorded fixtures are re-captured when a provider changes its
response format or a new model family changes the shape of a case (a new
reasoning block, a new usage field); the re-capture is a reviewed diff in a
PR like any other. Incident and documented fixtures are append-only:
servers and proxies keep sending old shapes, so a new error shape is added
as another fixture for the same case (for example
`content_filter.biorisk.non_streamed.json` and
`content_filter.biorisk.streamed.json`) rather than replacing the old one. A case
with several fixtures runs its scenario once per fixture.

### From a live failure to a check for every provider

1. The scheduled live run, or a user, hits a provider failure.
2. The fix PR adds the failing response as an incident fixture for that
   provider's wire. If an existing scenario covers the case, the fixture
   makes that cell fail before the fix and pass after it.
3. If no scenario covers it, the PR adds a scenario row with its expected
   result. The completeness check then fails for every other provider until
   each has a fixture, a "missing" entry under the row's tracking issue, a
   gap entry with a filed bug, or a "does not apply" reason. The class is
   tracked for every provider from the PR that found it, and checked in PR
   CI for each provider as its fixture lands.
4. The rule is written in `AGENTS.md`, next to the model-provider row of
   the gated-tests guidance, and in the suite's README (decision: Ransom,
   2026-12-01): a provider change to error, stop-reason, streaming, retry
   or client-lifecycle handling lands with a suite fixture, not only a
   bespoke unit test. Message-translation fixes are outside the rule.

Because the suite is part of plain `pytest`, the scheduled live run also
runs it against the newest SDKs, without keys, so an SDK release that
changes how it surfaces a stored error shape fails a suite cell there
before it reaches a user.

### Relation to existing tests

The suite does not remove existing tests. `test_should_retry_classification.py`
stays as fast unit coverage; a hand-built-exception test whose case a suite
cell now covers for the same provider may be deleted in a later change.
New provider regressions of the kinds in the table go to the suite. The
existing offline replay tests (for example in
`tests/model/providers/test_anthropic.py` and
`tests/model/providers/test_bedrock_redacted_reasoning.py`) keep covering
replay.
`test_token_refresh.py` stays the check for credential refresh with a
request in flight: the suite's README says that a new provider which
shares a client across requests is added to the parameter list of
`test_refresh_preserves_concurrent_requests`.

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
of the loopback server is a fault vocabulary limited to what a real
server can do, which is intended.

**A recording mode in the player.** The player could act as a reverse
proxy to the live API and write fixtures as it forwards. It lost to a
capture guarantee plus a short script per wire: a proxy adds a second
role to the player and a gRPC interceptor for Grok, and it cannot forward
Bedrock's SigV4-signed requests to another host without re-signing them.
The few normal fixtures per wire do not repay that machinery.

**VCR-style cassettes (vcrpy, pytest-recording).** They record and replay
one fixed sequence. Their interception is per HTTP library, so httpx2 (which
the OpenAI and Anthropic SDKs use, and which is a separate package from
httpx) and gRPC need support of their own, and they cannot express the
scenarios' delivery (holding one response until another request arrives,
cutting a stream, repeating an error past the SDK's retries), which is
where most rows live.

**Keep adding per-provider tests with hand-built exceptions.** Cheapest per
fix, and the state that produced the analysis: each test encodes a belief
about one SDK version and covers one provider.

**Fixtures as Python data inside test modules.** The existing tests do
this. A data file can carry its source, be written by a capture script, and
be validated by one schema; Python constants cannot be written by tools
and drift without review.

**Assert provider internals (`should_retry` decisions, parsed responses)
instead of `Model.generate` outcomes.** Easier to debug, but it ties the
table to each provider's code shape and would not have caught bugs where
the classification was right and the stream loop never reached it.

## Compatibility and migration

None. The change adds tests, fixtures, capture scripts and a paragraph in
`AGENTS.md`; no public API, CLI, stored format, log schema or viewer type
changes. Every first-wave provider is pointed at the player through model
arguments it already accepts (`base_url`, `use_insecure_channel`,
`responses_api`, and `streaming` or `stream` as its adapter names), and
gets an error past its SDK's own retries by one of the routes in "Which
layer retries" (a model argument, Bedrock's `AWS_MAX_ATTEMPTS`
environment setting, or serving the error as many times as the SDK's
retry budget), so no provider needs a test seam.

The fixture format is a stored format inside the test tree only. It is
versioned by the schema in the suite; a format change rewrites the
fixtures in the same PR.

## Security

- **Untrusted input reaching the new code.** None at test time: fixtures
  are committed test data, reviewed in PRs, and the player binds loopback
  only and makes no outbound connection.
- **Capture scripts** handle real API keys. They store no request header,
  so no key reaches a fixture; they run only by hand. Only allowlisted
  response headers are kept, so cookies and account or organization
  headers never reach a fixture, and the schema refuses a fixture that
  carries one.
- **Incident fixtures** start from eval logs, which can hold users' prompts
  and outputs. The README's procedure copies only status, error body,
  error text and identifiers, plus the streaming mode derived from the
  request's stream flag or endpoint; it never copies the request's body,
  headers or message content, and the author replaces any content in the error body with
  neutral text before committing. Provider request ids are kept; they
  identify a request to the provider and carry no credential.
- The suite strengthens existing security fixes only where they are
  scenario-shaped (per-request isolation, row 10); media and bridge
  hardening stay with their own tests.

## Test environment

None new. The suite needs no network beyond loopback, no Docker and no
keys, and runs in the existing PR test job on the locked SDKs and in the
scheduled live run on the newest ones. The capture scripts need a
provider key and run only by hand. The suite must keep its share of the
PR test job small: no real waits apart from the sub-second native retry
backoffs allowed under "The player" (a handful of Grok tests), one player
per test, and fixtures small enough to load at collection.

## Implementation plan

1. **Framework and the first two wire formats.** Fixture schema and
   loader, the HTTP player with the JSON, literal-text and SSE codecs and
   the delivery faults, the completeness check with gap, missing and "does
   not apply" entries, the whole scenario table (both retry variants), and
   adapters
   for `openai` (Chat Completions), `openai-api` and `anthropic`. Capture
   scripts for these wires and captured `ok`, `max_tokens` and
   `model_length` fixtures; error fixtures from incidents and
   documentation. Current failures become gap entries with filed bugs.
   Files: `tests/model/provider_suite/` (fixtures, player, adapters,
   scenarios, capture scripts, README with the capture, incident and
   refresh procedures, the pointer to
   `test_refresh_preserves_concurrent_requests` and the note on a second
   `ok`).
2. **OpenAI Responses, Google and Bedrock.** Their adapters, capture
   scripts and fixtures; the AWS event-stream codec (exception frames
   included).
3. **Grok** (decision: Ransom, 2026-12-01: first wave). The gRPC player
   and codec, its capture script, the adapter and its fixtures, with its
   SDK-retry reporting recorded as gaps.
4. **The rule.** The `AGENTS.md` paragraph and the README's statement of
   it, scoped to error, stop-reason, streaming, retry and client-lifecycle
   changes.

Each step leaves a passing suite: a cell a step does not reach yet is not
in the matrix until its adapter or row lands.

## Open questions

None.

## Not this design

- A stalled-response row (headers sent, body held, `attempt_timeout`
  expires and the attempt is retried). The timeout and its retry are
  central code in `Model`, the one provider bug of that kind (Grok's
  bare cancellation) has its own test, and the row would need real waits
  or a fake clock in every provider's run.
- A mid-stream rate-limit case for row 3, to come back when a second wire
  shows one. Today only Bedrock's `throttlingException` frame is known,
  and `test_bedrock_stream_exception_frame_retries` in
  `tests/model/providers/test_bedrock_streaming.py` already classifies
  it from real wire bytes.
- A second normal (`ok`) response per wire and mode, for an adapter
  whose normal response has a shape the main `ok` lacks (Perplexity's
  citations, say). The suite's README carries the likely route as a
  note: a labelled extra `ok` fixture that runs only in rows 4, 5 and 10,
  while the error rows keep the wire's main `ok`.
- The issue's credential-refresh row (a refresh while another request is
  in flight). Among the first wave only the OpenAI, OpenAI-compatible and
  Anthropic providers share a client and can fail it, and
  `test_refresh_preserves_concurrent_requests` already checks them with
  real SDKs; Google and Grok build a client per call and Bedrock takes no
  API key. It would also be the suite's only row that reads requests (the
  key each carried). If a provider whose refresh that test cannot reach
  joins, the row can be added then.
- The issue's "reasoning plus tool call, replayed next turn" row, in its
  own change: it checks a request Inspect sends rather than a response it
  reads, and needs multi-turn fixtures, stored request bodies and a
  per-wire request comparison that nothing else in this suite uses.
- Keep the raw bytes of an error response (status, headers, body) in the
  `ModelCall` of a failed call, so an incident fixture can be cut from a log
  instead of reconstructed.
- A drift check in the scheduled live run: re-capture the recorded fixtures
  with keys and compare their structure (fields and types, not values) to
  the committed ones.
- Have `triage-test-failures.yml` in `meridianlabs-ai/actions` propose the
  incident fixture when it triages a provider failure.
- Ideas 2 to 5 of the issue: a shared stream wrapper, provider error kinds
  mapped by the base, capability
  config, the live run's skip key and missing credentials, provider tiers.
  The suite's gap entries are the evidence for which of these to do first.
