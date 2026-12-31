# Offline provider suite

Each scenario serves a provider's real wire response from a loopback server
(the player) through the provider's real SDK and Inspect's own client setup,
then checks what `Model.generate` returns, raises or retries. It runs in
plain `pytest` with no keys and no network beyond `127.0.0.1`; requests to
the player bypass any proxy the environment sets. The design is
`design/provider-test-suite.md`.

| File | What it holds |
|---|---|
| `fixtures/<wire>/*.json` | What a provider sends: one response per file |
| `fixtures.py` | The fixture schema, each wire's endpoints and header allowlist |
| `player.py` | The loopback HTTP server and its delivery faults |
| `grpc_player.py` | The loopback gRPC server for `xai-grpc` and its delivery faults |
| `adapters.py` | How each provider is pointed at the player |
| `scenarios.py` | The scenario table and the completeness check |
| `runner.py` | Each scenario's expected result |
| `matrix.py` | Gap, missing and "does not apply" entries |
| `capture.py` | Captures recorded fixtures from a live API |

Run it with:

```bash
pytest tests/model/provider_suite
```

## The rule

A change to error, stop-reason, streaming, retry or client-lifecycle handling
in a provider that has an adapter here lands with a fixture in this suite,
not only a bespoke unit test. Message-translation fixes are outside the rule.

The providers with adapters are `openai` (Chat Completions and Responses),
`openai-api`, `anthropic`, `google`, `bedrock` and `grok`. Other providers
keep their unit tests. Adding an adapter for one is a separate change, and it
brings the provider's whole matrix row.

- If a scenario covers the case, add the failing response as a fixture on
  the provider's wire (an incident fixture when it came from a real
  failure). The cell fails before the fix and passes after it.
- If no scenario covers it, add a scenario row with its expected result.
  `test_matrix_is_complete` then fails for every other adapter until each
  has a fixture (with a gap entry linking a filed bug if it fails today), a
  missing entry (one tracking issue can cover the whole row), or a "does not
  apply" reason. The PR need not capture fixtures for every provider.

## The matrix

A cell is an (adapter, scenario, streaming mode). Every cell has a passing
test, a gap entry (an expected failure linking the bug), a missing
entry (no fixture yet, linking the tracking issue) or a "does not apply"
entry with a reason. `test_matrix_is_complete` fails otherwise. Adding a
scenario row turns every adapter's cell red until each has a fixture or an
entry; adding an adapter shows its whole row.

A gap names one test by its fixture and variant, and how it fails: either
the exception the provider raises in the call under test, with the package
it comes from, or a named result check (`retry_reported`, for a retry that
works but is not reported). Only that failure makes the test an expected
failure: any other failure, such as a baseline that fails, a wrong output
or a player error, fails the test. When a fix makes the test pass, it fails
until the gap entry is removed. A row records only some failures: rows 6
and 10 take no gap, and only rows 1 to 5 run the `retry_reported` check.
Row 6 passes on any exception, so no failure is left to record. In row 10,
an exception gap could hide the other call's failure or output, so a
provider bug there fails the suite until it is fixed. A gap on row 9 does
not exempt row 10: row 10 first runs the same `max_tokens` fixture alone,
so a bug recorded on row 9 also fails row 10 until it is fixed. The matrix
check refuses a gap its row cannot record, and a second gap or missing
entry for the same test or cell.

## Fixtures

A fixture is `fixtures/<wire>/<case>.<label>.<mode>.json`, for example
`content_filter.biorisk.non_streamed.json`. The loader takes `case`, `mode`
and `extra_ok` from the JSON, not from the name; the file name's stem is the
fixture's name in test ids.

- `mode` is the request modes the source shows the server sending this
  response for: `streamed`, `non_streamed` or `both`. `both` needs evidence
  for both (a status error is sent before any body, in either mode). Where
  the evidence does not show a mode, do not guess: leave the cell missing.
- `source.kind` is `recorded` (captured from the live API), `incident`
  (reconstructed from a real failure) or `documented` (from the provider's
  published reference). There is no kind for an invented response.
- `response.headers` holds only headers on the wire's allowlist in
  `fixtures.py`. Adding a header to an allowlist is a reviewed change, made
  when a fixture shows the SDK or Inspect reads it.
- Payloads are stored decoded: `body` (JSON), `text` (served byte for byte)
  or `events` (a stream). The player adds the framing. On an SSE wire an
  event is `event` (where the wire names events) and `data`. On an AWS
  event-stream wire (`bedrock-converse`) an event is `message_type` (`event`
  or `exception`), `event` (the event or exception type, such as
  `contentBlockDelta` or `modelStreamErrorException`) and `data` (the
  frame's JSON object); the player encodes each one as a frame with its
  CRCs.
- On the gRPC wire (`xai-grpc`) the payload is `grpc`: `status` (a gRPC
  status name such as `OK` or `UNAVAILABLE`), `details`, `trailers` (the
  trailing metadata, on the allowlist like headers) and either `message`
  (the one response of a non-streamed call) or `chunks` (the messages of a
  streamed call), each in protobuf JSON form. `response.headers` is the
  initial metadata, and `response.status` is always 200. An error status
  can follow chunks, for an error part-way through a stream. An error with
  no messages is trailers-only, so its metadata goes in `trailers`.
- A fixture stores nothing about the request.

A wire has one main `ok` fixture per mode. A normal response with a shape
the main `ok` lacks is an extra `ok`: an `ok` fixture with `"extra_ok": true`
and its own label, such as `ok.vertex_missing_index.streamed.json`. Rows 4,
5 and 10 run each extra `ok` as a test of its own, in addition to their test
of the main `ok`. The other rows serve only the main `ok`, so an extra `ok`
needs the main `ok` of each of its modes.

### Recorded fixtures

Normal responses and the errors a live API produces on request (`ok`,
`max_tokens`, `model_length`) are captured by `capture.py` with a provider
key, never in CI. With the key in the environment (`OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`, `XAI_API_KEY`, or AWS credentials and
a region for Bedrock), from the `tests` directory:

```bash
uv run python -m model.provider_suite.capture openai-chat ok streamed
uv run python -m model.provider_suite.capture anthropic-messages max_tokens non_streamed
uv run python -m model.provider_suite.capture bedrock-converse ok streamed
uv run python -m model.provider_suite.capture xai-grpc bad_request non_streamed
```

The script sends one of the suite's fixed prompts through the provider's SDK
with its retries off, keeps only allowlisted response headers, stores the
payload as it arrived once the content encoding is removed, and records the
date, model and SDK version. The Google script posts to the Gemini REST
endpoint over httpx instead, since the SDK does not return the raw
response, and splits a stream with the SDK's own parser. Its `max_tokens`
capture asks for low thinking, so the token limit cuts text rather than
thoughts. The xAI script calls the SDK's gRPC stub directly, so it keeps
the status, details and metadata the server sent. On `xai-grpc` the script
also captures `bad_request`, by sending an out-of-range temperature.
`model_length` sends a prompt of `--context-tokens` words; set it
above the model's context window (the current fixtures used 1,100,000 for
`gpt-4.1` and `gemini-3.8-flash`, and 1,500,000 for `claude-sonnet-4-6`). The script writes nothing when the response is not
what the case asks for: a 200 with text that ends normally for `ok`, a 200
with text cut at the token limit for `max_tokens` (each with its reported
usage), the wire's prompt-too-long rejection, with HTTP 400, for
`model_length`. A stream is split into events by the wire's own SDK decoder
(botocore's parser for an AWS event stream), so a fixture holds the events
the SDK read. The script also writes nothing
for a payload that is not valid UTF-8 or cannot be stored as UTF-8, or an
event whose data is a JSON string (the fixture format would serve it without
its quotes). A wire has one main `ok` per mode, so delete the main `ok` a
capture replaces.

### Incident fixtures

For an error that cannot be triggered on demand, build the fixture from the
eval log of a real failure. Copy only:

- the provider request ids and each attempt's HTTP status
  (`ModelEvent.request_ids`);
- the error text and traceback (`ModelEvent.error`, `ModelEvent.traceback`);
- the raw call (`ModelCall.response`), which for many errors holds the
  error body;
- the request's streaming mode, read from the `stream` field of
  `ModelCall.request` or from the endpoint it called. Keep only the mode.

Never copy the request's body, headers or message content. Add the protocol
headers the named error code implies on that wire, replace any message
content in the error body with neutral text, and put the request id and the
log in `source.evidence`.

A normal response that a real failure shows the server sending, such as the
Vertex stream captured in issue 6512, is an incident fixture too (usually an
extra `ok`). Copy its payload from the report as captured, with the report's
own shortenings, keep its content only when it is neutral (otherwise replace
it with neutral text), and link the report in `source.evidence`.

### Documented fixtures

Where a provider publishes its error format and no incident exists yet,
write the fixture from that reference, with its URL in `source.url`, and say
in `source.evidence` which fields are verbatim.

### Refresh

Re-capture recorded fixtures when a provider changes its response format or
a new model family changes the shape of a case (a new reasoning block or
usage field). The re-capture is a reviewed diff. Incident and documented
fixtures are append-only: add a new error shape as another fixture for the
same case rather than replacing the old one. A case with several fixtures
runs its scenario once per fixture.

## Adapters

An adapter points a provider at the player through model arguments it
already accepts (`base_url`, the streaming argument, `max_retries` to turn
the SDK's own retries off). It never patches the provider. Bedrock's retry
count is set only by the environment, so its adapter sets
`AWS_MAX_ATTEMPTS=1` instead. Grok turns gRPC's own retries off with
`disable_retry`, and Inspect's own retry wait for that setting is skipped;
in the `sdk` variant gRPC's native retry backoff (about 0.1 seconds) runs
for real. Google's SDK retries no HTTP status as Inspect
configures it, so its adapter has nothing to turn off. Every request the
provider sends must be the scenario's own: the player fails a request to any
endpoint other than its wire's generate endpoints, even one the provider
swallows. So an Anthropic fixture with a thinking block carries
`usage.output_tokens_details` (otherwise the provider counts the thinking
text with a `count_tokens` request).

The gRPC player's `cut` closes the connection after half the response
messages' bytes. gRPC can fail the call before it hands the client messages
that had fully arrived, so a streamed Grok call may see no chunk before the
error.

Credential refresh with a request in flight is checked by
`test_refresh_preserves_concurrent_requests` in
`tests/model/test_token_refresh.py`, not here. Add a new provider that
shares a client across requests to its parameter list.
