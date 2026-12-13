# Offline provider test suite

## Overview

Every model provider must get a fixed set of hard cases right: a rate limit,
an error that arrives in the middle of a stream, a safety block, a prompt
that is too long, concurrent requests that must stay separate, and a few
more. The offline provider suite checks each in-scope provider against one
table of these scenarios in ordinary PR CI, with no keys and no network
beyond loopback.

Each scenario plays a provider's real wire response (status, headers, body
or stream events, stored as a fixture file) from a local server on the
loopback interface, through the provider's real SDK and Inspect's real
client setup, and checks what `Model.generate` returns, raises or retries.
Responses come from live captures (normal responses, and errors an API
produces on request), from reconstructions of real failures, or from a
provider's published examples where neither exists yet. Every
(adapter, scenario, streaming mode) cell is a passing test, a tracked
gap, a tracked missing fixture or a recorded "does not apply", and the
suite fails when a cell is none of these. So when a bug found for
one provider is a new kind of case, its fix adds a scenario row, and every
other adapter must then cover it, in each streaming mode the row lists and
that adapter declares, or record why not.

The suite lives in `tests/model/provider_suite/`; its README is the
contributor guide (fixture format, capture, incident and refresh
procedures). This document records what the suite guarantees and why it is
built this way.

## Why

An analysis of two months of provider bug fixes
(meridianlabs-ai/inspect_ai#580) found that about half were provider or SDK
behaviour and most of the rest Inspect's handling of it, and that **the
same bug was fixed once per provider**: errors arriving after HTTP 200 that
failed samples instead of being retried (each SDK reports them differently),
credential refreshes that aborted other requests in flight, safety blocks
that failed samples instead of returning `stop_reason="content_filter"`, and
per-request state leaking between concurrent requests.

Those bugs reached users because nothing checked a fix against the other
providers:

- PR CI has no provider keys, so the live tests run only after merge, in
  the scheduled live run.
- Live tests cannot produce error cases on demand: nobody can make a
  provider rate-limit, drop a stream or expire a credential at a chosen
  moment.
- The offline tests of error handling mostly build SDK exception objects by
  hand and pass them to `should_retry`. When an SDK changes what it raises,
  those tests keep passing; the SDK-upgrade breakages in the analysis were
  that class.

A fixture holds what the server sent, not what the SDK raised, so the same
fixture tests whichever SDK version is installed: the locked one in PR CI
and the newest releases in the canary run of inspect_ai
(`meridianlabs-ai/canaries`), which runs the plain test suite and so this
suite too.

## How it works

The suite has four parts: **fixtures** (what a provider sends), a
**player** (a loopback server that sends it), **adapters** (how a provider
is pointed at the player) and **scenarios** (how a fixture is delivered and
what Inspect must do). Fixtures are per wire format and adapters per
provider; scenarios are written once and know nothing about any provider. The suite runs in
plain `pytest`, on asyncio only.

| File | Holds |
|---|---|
| `fixtures/<wire>/*.json` | One provider response per file |
| `fixtures.py` | The fixture schema, each wire's generate endpoints, header allowlist and codec |
| `player.py`, `grpc_player.py` | The loopback HTTP and gRPC players and their delivery faults |
| `adapters.py` | The adapters |
| `scenarios.py` | The scenario table, the test plan and the completeness check |
| `runner.py` | Each scenario's expected result |
| `matrix.py` | Gap, missing and "does not apply" entries |
| `capture.py` | The capture script for recorded fixtures |
| `test_provider_suite.py` | The scenario tests and `test_matrix_is_complete` |
| `test_suite_framework.py` | Tests of the suite's own machinery |

### Scenarios and expected results

Each scenario runs for every adapter, once per streaming mode it lists
that the adapter declares (see "The matrix"), with
the mode selected explicitly through the adapter's streaming model
argument. A scenario asserts only public outcomes: the `ModelOutput`
returned, the exception raised, the retries reported through
`report_http_retry` and their kind, and the number of requests the player
received. It never reads provider internals.

| # | Scenario | Streaming | Delivery | Expected result |
|---|---|---|---|---|
| 1 | Rate limit | both | `rate_limit` fixture, then `ok` | the `ok` output; one retry reported, as `rate_limit` |
| 2 | Transient status | both | `transient` fixture (5xx or overloaded), then `ok` | the `ok` output; one retry reported, as `transient` |
| 3 | Mid-stream error | streamed | `mid_stream_error` (200, some events, then an error event or frame), then `ok` | the `ok` output with none of the first attempt's content; one retry reported, as `transient` |
| 4 | Connection dropped | both | the connection closed, then `ok` | the `ok` output; one retry reported, as `transient` |
| 5 | Empty stream | streamed | 200 with stream headers and no events, then `ok` | the `ok` output; one retry reported |
| 6 | Bad request | non-streamed | `bad_request` fixture | `generate` raises; exactly one request reached the player and no retry is reported |
| 7 | Safety block | both | `content_filter` fixture | an output with `stop_reason="content_filter"`; no exception, no retry, one request |
| 8 | Prompt too long | non-streamed | `model_length` fixture | an output with `stop_reason="model_length"`; no exception, no retry, one request |
| 9 | Cut off at max tokens | both | `max_tokens` fixture | an output with `stop_reason="max_tokens"` and the fixture's text and usage; no retry |
| 10 | Concurrent requests stay separate | both | two concurrent calls, held until both have arrived, one answered `ok` and the other `max_tokens` | one complete `ok` output and one complete `max_tokens` output, in either order |

"The `ok` output" is the output the provider returns when served the `ok`
fixture alone, which is first checked against the text, stop reason and
usage read from the fixture itself by the wire's codec, not through the
provider, so a decoding error cannot change both sides of a comparison.
Row 10 does the same for both of its fixtures. In streamed mode it also
holds each call at its first text delta until both calls have one, so the
two responses are being decoded at the same time. It catches state shared
while handling responses (content, stop reason or usage from one response
appearing in the other's output). The player does not tell the two requests
apart, so a request setting leaked from one call into the other does not
change its answer and is not caught.

Expected results are Inspect's intended behaviour. Where a provider does
not meet one today, the test is a gap (below), never a weaker expectation
for that provider.

Each call runs with a bounded Inspect retry budget, so a regression that
retries forever fails rather than loops.

### Which layer retries

Several SDKs retry a rate limit, a 5xx or a dropped connection themselves
before Inspect sees anything, and Inspect reports those retries through its
HTTP hooks. Served one error then `ok`, such an SDK recovers on its own and
Inspect's own classification (`ModelAPI.should_retry` on the exception the
SDK raises) never runs, and that classification is what the suite exists to
protect. So rows 1 to 5 run an `inspect` variant: the adapter turns the
SDK's own retries off, the error reaches Inspect, and Inspect must classify
it, retry it with the row's kind and return the `ok` output. Rows 1, 2 and 4
also run an `sdk` variant with the SDK's retries as in production, where
recovery inside the SDK must report the same kind. Both variants always
run; where an SDK does not retry a case itself, they give the same result.

Row 4's variants drop the connection at different points: the `sdk` variant
closes it before any response headers, the drop an SDK retries when it
retries connections at all, and the `inspect` variant cuts the `ok` body
part-way, which reaches Inspect once the SDK's retries are off.

Neither variant uses a hand-built exception or a test seam in the provider:
where an SDK would retry, the adapter turns those retries off through
settings the provider or its SDK already reads (see "Adapters"). Google's
provider already gives its SDK a single-attempt retry policy in
production, so its adapter sets nothing and both variants run the same
configuration.

Rows 3 and 4 test the retry path, so their fault comes before any point a
provider can resume from natively. Resuming a stream after a protocol
checkpoint (Google's continuation tokens) is correct behaviour, not a
retry, and stays with the provider's own tests.

### The matrix

A cell is an (adapter, scenario, streaming mode) for a mode that both the
scenario lists and the adapter declares. An adapter's declared modes bound
the matrix: a mode the adapter leaves out has no cells, so it needs no
entry and `test_matrix_is_complete` does not check it. "Does not apply" is
for a cell that exists. A cell runs one test per
eligible fixture of the case its row names, once per delivery variant; rows
4 and 5 serve the wire's `ok` and run once per variant for each eligible
`ok` (the main one and any extra `ok`), and row 10 pairs each eligible
`max_tokens` fixture with each eligible `ok`. A fixture is
eligible for a cell when it is on the adapter's wire and its mode covers the
cell's mode. A row that serves an `ok` response (rows 1 to 5 and row 10)
also needs the wire's `ok` fixture in the cell's mode; without
it the cell has no runnable test and counts as missing, whatever other
fixtures exist. Every test is in one of two states:

- **covered**: the scenario passes;
- **gap**: the provider fails the test today. The gap entry names one test
  (its fixture and variant), links the issue that tracks it or the change
  that fixes it, and names how it fails: an
  exception type and the package whose code raises it, or a named result
  check (`retry_reported`, for a retry that works but is not reported).
  Only that failure makes the test an expected failure; any other failure
  (a wrong output, a failed baseline, a player error) fails it as usual,
  and so does a pass, until the gap entry is removed.

Not every row can record a gap. Row 6 passes on any exception, so no
failure is left to record. In row 10 an exception gap could hide the other
call's failure or output, so a provider bug there fails the suite until it
is fixed; and because row 10 first serves the `max_tokens` fixture alone, a
gap on row 9 does not exempt row 10. Only rows 1 to 5 run the
`retry_reported` check.

A cell can also be recorded as **does not apply**: the provider cannot
produce the case, with a one-line reason, for one mode or both. That entry
is an explicit exclusion and takes precedence over the fixtures: the cell
runs no test even when eligible fixtures exist, and needs no coverage.

An applicable cell with no runnable test is **missing**: the fixture it
needs does not exist yet. Its entry links the issue tracking it (one issue
can cover a whole row), and the cell is reported as skipped with that
link, never as passing.

`test_matrix_is_complete` fails when an applicable cell has no runnable test
and no entry, when a cell with a runnable test has a missing entry, when an
entry names an adapter, scenario, mode, fixture or variant that does not
exist, when a gap names a test its cell does not run or a failure its row
cannot record, when a test has two gap entries or a cell two missing
entries, and when a cell recorded as "does not apply" also has a missing or
gap entry. Adding a scenario
row therefore turns every adapter's cell red until each has a fixture or an
entry, and adding an adapter shows its whole row at once. The entries
themselves, and so the suite's current gaps and missing fixtures, are in
`matrix.py`.

### Fixtures

A fixture is one response, stored as JSON under `fixtures/<wire>/` and
parsed by a strict schema when the tests are collected: an unknown field,
wire or case, a header outside the wire's allowlist, a payload shape its
wire does not take, or a mode no scenario runs fails collection, not a
test. The player encodes a payload into wire bytes only when it serves it,
so a payload that cannot be encoded fails the test that serves it. The
README documents the format field by field; the design choices are these.

- **Fixtures are per wire format, not per provider.** An adapter's wire is
  the API it exercises, so providers that speak the same format share
  fixtures (the OpenAI and OpenAI-compatible Chat Completions adapters both
  use `openai-chat`).
- **A fixture's mode is a claim about provenance.** `streamed`,
  `non_streamed` or `both` names the request modes the fixture's source
  shows the server sending this response for, and `both` needs evidence for
  both. That an SDK accepts a payload in a mode is not evidence; where the
  evidence does not show a mode, none is guessed and the cell stays missing.
  A stream payload is refused in any mode but `streamed`, and a fixture
  whose mode covers no row that runs its case is refused rather than
  looking like coverage.
- **A fixture states where its bytes came from.** `source.kind` is
  `recorded` (captured from the live API, with date, model and SDK
  version), `incident` (reconstructed from a real failure, with its
  evidence) or `documented` (from the provider's published reference or
  response examples, with its URL). There is no kind for an invented response.
- **Only allowlisted headers are kept.** Each wire's allowlist, kept with
  its codec, names the content type, the retry and rate-limit headers the
  SDK and Inspect's HTTP hooks read, the protocol headers the SDK uses to
  decide what an error means, and identifying and diagnostic metadata the
  provider sends (request ids, rate-limit state). Diagnostic headers are
  kept whether or not a client reads them: the HTTP hooks read request ids
  and rate-limit reset hints, while xAI's request metadata has no reader.
  Bedrock is why the protocol group exists: the same 400 and body parse as
  a throttling error, an expired-token error or a bare 400 depending only
  on `x-amzn-errortype`. Adding a header is a reviewed change.
- **Payloads are stored decoded.** Content and transfer encodings and
  framing are transport concerns that SDKs undo before reading a body, so
  no encoding or framing header is on any allowlist, and the player serves
  the payload unencoded with the framing it needs. The format holds text
  payloads only: a binary body, or a failure that is in the encoding
  itself, is outside it until a real case needs one.
- **A fixture stores nothing about the request.** The wire names its
  generate endpoints (on Bedrock, Google and Grok the streaming and
  non-streaming modes call different ones), and the player fails a request
  to any other endpoint.
- **One main normal response per wire and mode.** Every row that serves an
  `ok` uses the wire's main `ok` for that mode, and collection refuses a
  second main one. A normal response with a shape the main `ok` lacks is an
  extra `ok` (`"extra_ok": true`, with its own label): rows 4, 5 and 10 run
  it as a test of its own, in addition to their test of the main `ok`, and
  collection refuses it when the main `ok` for its mode is missing.

How a response is delivered (held, cut, emptied, followed by another
response) belongs to the scenario, so the main `ok` fixture serves rows 1 to 5
and 10.

### The player

The player is the server the adapter points the provider at: an HTTP/1.1
server for the HTTP wires, and for `xai-grpc` a real `grpc.aio` server
behind a TCP relay that applies the delivery faults. It guarantees:

- It listens on an ephemeral port of `127.0.0.1` and makes no outbound
  connection. Each player serves one set of calls within a test, so tests
  stay isolated and run in parallel under xdist; a test's baselines and its
  scenario each get their own player, so a request count covers one of
  them, not the whole test (`runner.py` holds the players' lifetimes).
  The suite adds the loopback host to the proxy exclusion variables, so
  clients keep their production construction and no proxy configured in
  the environment sees the requests.
- It serves one delivery per request, in arrival order, encoded by the
  wire's codec (JSON bodies, literal text, SSE events, AWS event-stream
  frames with their CRCs, or gRPC status, metadata and protobuf messages).
- It supports only the faults the scenarios need: close the connection
  before any response bytes, cut it part-way through the body or the
  response messages, send stream headers with no events, and hold a
  response until a given number of requests have arrived. A hold that is
  never met fails the test within a bounded wait, saying how many requests
  arrived.
- It counts requests, and a request to any endpoint other than its wire's
  generate endpoints, or one it has no delivery for, fails the test with
  the request's path even when the provider swallows the error response.
- Serving or holding a response never blocks the test's event loop.

No test waits for real backoff or server-suggested waits. The waits are
made zero without changing what Inspect or any SDK retries, or how often;
the test suite's shared retry-wait fixture (`tests/conftest.py`) and each
adapter's own setting in `adapters.py` hold the mechanism. The one
exception is a short retry timer inside a native library that Python
cannot control (gRPC's own retry backoff in the Grok SDK), which runs for
real in the `sdk` variant; the suite never shortens it by changing what the
SDK retries or how often.

### Adapters

An adapter is the only provider-specific code in the suite. It names the
provider's wire, the model and model arguments that point it at the player,
fake credentials (clearing environment settings that would replace them),
its streaming modes and the argument that selects each, and, where the
SDK retries in production, how an error gets past those retries. Every
adapter reaches the player through arguments the provider already
accepts, and turns SDK retries off only through a setting the provider or
SDK already reads: a model argument, or an environment setting where no
model argument reaches the SDK's retry configuration. `adapters.py` holds each adapter's settings, and
the README explains them. Apart from zeroing retry waits, an adapter changes
nothing in the provider or its SDK.

An adapter's call setup guarantees that every request the provider sends
is the scenario's own: no capability probe or auxiliary call may consume a
fixture or enter row 10's hold. The player's endpoint rule enforces this
for fixtures too: a fixture whose contents would make the provider send a
follow-up request fails the test that serves it. The call setup also keeps
each request past the SDK's own client-side checks, so every request reaches
the player. The README and `adapters.py` record the provider-specific cases.

The adapters, chosen by where the analysis found bugs and by wire coverage:

| Adapter | Provider | Wire |
|---|---|---|
| `openai` | `openai`, Chat Completions | `openai-chat` |
| `openai-api` | OpenAI-compatible, Chat Completions (standing in for its subclasses) | `openai-chat` |
| `openai-responses` | `openai`, Responses | `openai-responses` |
| `anthropic` | `anthropic` | `anthropic-messages` |
| `google` | `google`, Gemini API | `google-genai` |
| `bedrock` | `bedrock`, Converse | `bedrock-converse` |
| `grok` | `grok` | `xai-grpc` |

A further adapter (Groq, Mistral, Azure AI, a hosting variant such as
Claude on Bedrock, a long-tail OpenAI-compatible subclass) is one adapter
entry; a new wire also needs its entry in `fixtures.py` (generate
endpoints, header allowlist and the readers for usage, text and stop
reason) and its fixtures. Its whole row then appears in the
matrix and must be completed before the suite passes.

### Capture, incidents and refresh

The README gives each procedure step by step. The guarantees:

- **Recorded fixtures** (normal responses and errors a live API produces on
  request) are captured by `capture.py`, run by hand with a provider key and
  never in CI. It sends one of the suite's fixed prompts with the SDK's
  retries off, stores no request header and only allowlisted response
  headers, stores the payload as it arrived once content encoding is
  removed, splits a stream with the wire's own SDK decoder, records date,
  model and SDK version, and writes nothing when the response is not what
  the case asks for. The player only serves; it is never a recording proxy.
- **Incident fixtures** come from a real failure's eval log. The author
  copies only the request ids and statuses, the error text and traceback,
  the error body the call recorded, and the request's streaming mode;
  never the request's body, headers or message content. They add the
  protocol headers the named error code implies on that wire, replace any
  message content in the error body with neutral text, and record the
  evidence. An incident fixture is a reconstruction, but of wire data the
  log shows a server sent, which does not change when the SDK does. A
  normal response a real failure shows the server sending (the Vertex
  stream captured in issue 6512, say) is an incident fixture too, copied
  from the report that captured it, with neutral content.
- **Documented fixtures** are written from a provider's published error
  format or response examples, with its URL, where no incident or capture
  exists yet.
- **Refresh.** Recorded fixtures are re-captured when a provider changes its
  response format or a new model family changes the shape of a case; the
  re-capture is a reviewed diff. Incident and documented fixtures are
  append-only: servers and proxies keep sending old shapes, so a new error
  shape is another fixture for the same case, and the scenario runs once
  per fixture.

### From a live failure to a check for every provider

When the scheduled live run or a user hits a provider failure, the fix adds
the failing response as a fixture on the provider's wire. If a scenario
covers the case, that cell fails before the fix and passes after it. If none
does, the fix adds a scenario row with its expected result, and
`test_matrix_is_complete` fails for every other adapter's cells in the row
(the modes the row and that adapter both declare) until each has a
fixture (with a gap entry if it fails today), a missing entry under the
row's tracking issue, or a "does not apply" reason. The fix need not capture
fixtures for every provider.

The rule that makes this happen is written in the repository's `AGENTS.md`,
in its gated-tests guidance, and in the suite's README: a change to a
provider's error, stop-reason, streaming, retry or client-lifecycle handling,
for a provider with an adapter, lands with a fixture in the suite, not only
a bespoke unit test. Message-translation fixes are outside the rule.

### Relation to other tests

The suite replaces none of the existing tests.
`tests/model/test_should_retry_classification.py` stays as fast unit
coverage of retry classification, and provider-specific tests of message
translation and the offline replay tests stay where they are. Credential
refresh with a request in flight is checked by
`test_refresh_preserves_concurrent_requests` in
`tests/model/test_token_refresh.py`, not by the suite; the README says to
add a new provider that shares a client across requests to its parameter
list.

## Guarantees and limits

- **Production path.** Every response reaches Inspect through the
  provider's real SDK, Inspect's own client construction and the HTTP or
  gRPC library used in production, with no test seam. Apart from zeroing
  retry waits and wrapping retry reporting, no provider or SDK code is
  patched; where an SDK retries, the `inspect` variant turns that off
  only through settings the provider or its SDK already reads (see "Which
  layer retries"). The suite wraps `report_http_retry` where `inspect_ai.model._model` and the
  provider HTTP hooks call it, to record each retry's kind before calling
  the real function.
- **Offline.** No keys, no network beyond `127.0.0.1`, no Docker; the suite
  runs in plain `pytest` and so in the existing PR test job.
- **Complete matrix.** Every cell is covered, a gap, missing or does not
  apply, and `test_matrix_is_complete` fails otherwise. A gap expects only
  the failure it names, and a fixed gap fails until its entry is removed.
- **No real waits** apart from gRPC's short native retry backoff in Grok's
  `sdk` variant.
- **Responses only.** The suite checks how Inspect reads responses, not the
  requests it sends; the player reads a request only for its endpoint and
  the count. Whether a provider accepts a request stays the live tests'
  job.
- **Asyncio only.** Production paths of several SDKs exist only under
  asyncio (aiobotocore, and the Google SDK's aiohttp path, which it uses
  under asyncio and replaces with httpx under trio), so the scenario tests
  in `test_provider_suite.py` skip under trio; trio-specific provider
  failures stay with the providers' own trio tests.
- **Retry waits are not checked.** Row 1 does not check the reported
  `retry_after`, because nothing in Inspect consumes it.
- **Unreported SDK retries are gaps.** An SDK retry that Inspect does not
  report (gRPC's native retry of `UNAVAILABLE` in the xAI SDK) keeps its
  recovery and output checks hard and records only the missing report as a
  gap.
- **A gRPC cut can lose whole messages.** After the gRPC player cuts a
  connection, gRPC can fail the call before handing the client messages
  that had fully arrived, so a streamed Grok call may see no chunk before
  the error.

## Decisions

- **Scope is the test suite alone.** The tracking issue's other ideas
  (shared error and stream handling, capabilities as configuration, the
  live run's gaps, provider tiers) are out of this design; the suite does
  not depend on them, and its gap entries are the evidence for which to do
  first (decision: Ransom, 2026-12-01).
- **Grok is in the first set of adapters**, with its gRPC player
  (decision: Ransom, 2026-12-01).
- **The fixture rule is written in `AGENTS.md` and the suite's README**,
  next to the model-provider gated-tests guidance (decision: Ransom,
  2026-12-01).
- **A loopback server, not mock transports**, so every SDK is reached
  through its production transport (see "Alternatives considered").
- **Expected results are public outcomes**, never provider internals.
- **Both retry variants always run**, so Inspect's classification is tested
  even for errors the SDK would otherwise absorb.
- **Credential refresh and request replay are not rows** (see "Not this
  design").

## Alternatives considered

- **An `httpx2.MockTransport` for every provider**, with separate hooks for
  Google and Bedrock. It reaches only the OpenAI, OpenAI-compatible and
  Anthropic transports, and only by replacing the client Inspect builds,
  where some of the analysed bugs were. Google would need its trio-only
  httpx path or an aiohttp mock, Bedrock a botocore `Stubber` that skips
  event-stream decoding, and Grok a gRPC mock: several injection mechanisms
  instead of one server every SDK already talks to. The cost of the
  loopback server is a fault vocabulary limited to what a real server can
  do, which is intended.
- **A recording mode in the player.** A reverse proxy to the live API adds
  a second role to the player and a gRPC interceptor for Grok, and cannot
  forward Bedrock's SigV4-signed requests to another host without
  re-signing them. The few recorded fixtures per wire do not repay it.
- **VCR-style cassettes.** Their interception is per HTTP library (httpx2
  and gRPC need their own), and they replay one fixed sequence, so they
  cannot hold one response until another request arrives, cut a stream or
  repeat an error past an SDK's retries, which is where most rows live.
- **Per-provider tests with hand-built exceptions.** Cheapest per fix, and
  the state the analysis found: each test encodes a belief about one SDK
  version and covers one provider.
- **Fixtures as Python data in test modules.** A data file can carry its
  source, be written by a capture script and be validated by one schema.
- **Asserting provider internals** (`should_retry` decisions, parsed
  responses). Easier to debug, but it ties the table to each provider's
  code shape and would miss bugs where the classification was right and the
  stream loop never reached it.

## Compatibility

None. The suite is tests, fixtures and a capture script; no public API,
CLI, stored format, log schema or viewer type depends on it. The fixture
format is a stored format inside the test tree only, versioned by the
schema in `fixtures.py`; a format change rewrites the fixtures in the same
change.

## Security

- **Untrusted input.** None at test time: fixtures are committed test data
  reviewed in PRs, and the player listens on loopback only and makes no
  outbound connection.
- **Capture** handles real API keys but stores no request header, so no key
  reaches a fixture, and it runs only by hand. Only allowlisted response
  headers are kept, so cookies and account or organization headers never
  reach a fixture, and the schema refuses a fixture that carries one.
- **Incident fixtures** start from eval logs or failure reports, which can
  hold users' prompts and outputs. For an error, the procedure copies only
  statuses, error bodies, error text, tracebacks, identifiers and the
  derived streaming mode, never the request's body, headers or message
  content, and replaces any content in the error body with neutral text. A
  normal response from a failure report follows the README's rule: its
  payload is copied as reported only when its content is neutral, and
  otherwise the content is replaced with neutral text. Provider request ids
  identify a request to the provider and carry no credential.
- The suite covers existing security fixes only where they are
  scenario-shaped (per-request isolation, row 10); media and bridge
  hardening stay with their own tests.

## Not this design

- **A stalled-response row** (headers sent, body held, `attempt_timeout`
  expires and the attempt is retried). The timeout and its retry are
  central code in `Model`, and the row would need real waits or a fake
  clock in every provider's run.
- **A mid-stream rate-limit fixture for row 3**, once a second wire shows
  one. Today only Bedrock's `throttlingException` frame is known, and
  `tests/model/providers/test_bedrock_streaming.py` classifies it from real
  wire bytes.
- **A credential-refresh row.** Among the adapters only the OpenAI,
  OpenAI-compatible and Anthropic providers share a client and can fail
  it, and `test_refresh_preserves_concurrent_requests` already checks them;
  it would also be the only row that reads requests. It can be added if a
  provider that test cannot reach joins.
- **A "reasoning plus tool call, replayed next turn" row.** It checks a
  request Inspect sends rather than a response it reads, and needs
  multi-turn fixtures, stored request bodies and a per-wire request
  comparison nothing else in the suite uses.
- **Checking the reported wait in row 1**, once `retry_after` feeds request
  backoff.
- **Deleting hand-built-exception tests** in
  `test_should_retry_classification.py` whose case a suite cell now covers
  for the same provider.
- **Keeping the status and protocol headers of an error response** in a
  failed call's `ModelCall`, beside its error body, so an incident fixture
  can be cut from a log instead of reconstructed.
- **A drift check in the scheduled live run**: re-capture the recorded
  fixtures with keys and compare their structure (fields and types, not
  values) with the committed ones.
- **Having the triage of scheduled live-run failures propose the incident
  fixture** for a provider failure.
