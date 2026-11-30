# Calls that report no usage under a cost limit

## Overview

A cost limit can only count what a provider reports. Today a model call
whose response carries no usage, or usage of zero, is charged nothing, so
calls of that kind can run on without bound under a cost limit. This design
makes such a call fail under a cost limit: the response is not returned,
and the sample fails with `UnmeteredCallError`, the error the
[limit-handling design](limit-handling.md#unpriced-models) already uses to
refuse unpriced models. Outside a cost limit, and for calls whose cost is
suspended (approval, review, sentinel monitors), nothing changes.

One kind of response is exempt: a *rejection*, an error the provider
delivered before producing anything, such as "context too long" or a
content-policy block, whether as an HTTP status or as the first thing in a
stream. Providers already turn these into a `model_length` or
`content_filter` output so that agents can recover from them, and they mark
a rejection where they receive the error. When a provider sums several
requests into one call (continuations, retries of a malformed function
call), each request is checked before it is added. Usage that providers
lose or overwrite today (Grok streams, Anthropic errors that arrive
mid-stream, OpenAI responses that fail after running) is carried to the
output. Azure AI, whose streams report usage only when asked through a
pass-through parameter, stops streaming automatically under a cost limit;
a user whose deployment honours that parameter turns streaming on
explicitly and asks for usage through it.

## Why

`cost_limit()` is the bound users and runtimes such as inspect_swarm rely
on to cap spend per sample or per agent. It is computed from the usage on
each model output (`record_and_check_model_usage()` in
`src/inspect_ai/model/_model.py`). A response without usage records
nothing, and a response whose usage is all zeros records a charge of zero.
Either way the call leaves the limit where it was, and the next call is
dispatched.

This happens on ordinary paths, not only on broken servers:

- Some streams do not carry usage: Azure AI's streams (Inspect does not
  ask for it, and the `azure-ai-inference` client can ask only through a
  pass-through extra parameter), Mistral streams that
  end without a usage chunk, SageMaker endpoints that ignore
  `stream_options.include_usage`, and OpenAI-compatible servers that do the
  same.
- Grok's stream accumulator replaces the response's usage with each
  chunk's, so a final chunk without usage turns a reported total into
  zeros.
- Providers turn errors into outputs. Some of those errors are rejections
  that cost nothing; others arrive mid-stream, after the model has produced
  output the provider bills, and the converted output carries no usage.
- Providers that sum several requests into one call (Anthropic and Google
  continuations, Google's and the LiteLLM proxy's malformed-function-call
  retries) add a request without usage as nothing, so one unmetered request
  is hidden in a total that looks metered.

The limit-handling design left this out of its scope and carried four
decisions into this one (decision: Ransom, 2026-11-17): a response whose
usage is missing or totals zero (cache fields included) fails its call with
a non-retryable `UnmeteredCallError`, with no mark; when one call sums
several requests, each successful request is checked before it is summed;
only labelled rejections are exempt, classified where the error originates
(a status response before any output, not a failure delivered mid-stream),
so ReAct's overflow recovery keeps working; and Google's converted-error
output carries the usage of every continuation leg that completed. Ransom
widened the third on 2026-11-30: an error delivered in a stream, or as a
terminal response, before any output or usage is a rejection too
("Rejections" says why).

## Goals and non-goals

### Goals

- Under a cost limit, every model call that returns output (a generation
  or native compaction) is either metered by usage its provider reported or
  is a labelled rejection; otherwise it fails with `UnmeteredCallError`.
- One definition of *reported usage*, of *rejection*, and of where each
  request of a multi-request call is checked.
- Each provider path the task names is settled: Azure AI streams, OpenAI
  and Anthropic safety blocks (streamed or terminal), Groq's mid-stream
  context overflow, converted errors that attach earlier requests' usage
  (Anthropic, Google), the LiteLLM proxy's malformed-function-call loop and
  its two converter entries, Grok streams, and Mistral and SageMaker
  streams.
- ReAct's overflow recovery and refusal handling keep working under a cost
  limit for rejections.
- Usage a provider did report for a converted error is not lost on the way
  to the output, with or without a cost limit.

### Non-goals

- Validating prices, converted usage and token formulas (see "Not this
  design").
- Charging failed attempts or calls cancelled in flight. They stay
  uncharged, as the limit-handling design states.
- Estimating usage that a provider did not report.
- Token limits. A call without usage is also invisible to a token limit;
  this design changes only what a cost limit requires.
- A marker on the limit that would refuse later calls (decision: Ransom,
  2026-11-17: no mark).
- A public API for extension providers to label rejections.

## Current behaviour

### How a call reaches a cost limit

- After a provider returns an output, the retried inner generation in
  `Model._generate()` records usage only when `output.usage` is set: it
  prices the usage (`model_usage_cost()`), adds it to the sample's and the
  eval's usage, records it into the token and cost trees and checks them
  (`record_and_check_model_usage()`). `ModelUsage` has no `__bool__`, so a
  `ModelUsage()` of zeros is recorded as a call that cost nothing.
- Native compaction (`Model.compact()`) does the same with the usage the
  provider's `compact()` returns.
- *Spike* (a script in the scratch directory, against this branch's base):
  a `mockllm/model` priced at \$10 per million input and output tokens,
  three outputs each with `ModelUsage()`, under `cost_limit(0.001)`: all
  three calls return, and the limit's usage stays `0.0`.
- Before each provider attempt, `_check_limits_before_dispatch()` refuses a
  reached token or cost limit. The limit-handling design adds to it the
  unpriced-model refusal: under an active, unsuspended cost limit (a cost
  node with a limit that is not `None`), a model without cost data of its
  own is refused with `UnmeteredCallError` before dispatch. That design
  also routes `UnmeteredCallError`: `Model.should_retry()` never retries
  it, it fails the sample as a sample error, and a bridged generation fails
  the sample through the bridge ("Unpriced models" and "The sandbox
  bridge" in [limit-handling.md](limit-handling.md)).
- A cache hit is never dispatched and records no usage.
- A sentinel sidecar can replace a provider error with a refusal output
  (`refused_output()` in `src/inspect_ai/_sentinel/_sidecar/_act.py`). That
  output's usage is what the sidecar reports the provider billed, or
  `None`.

### Errors that become outputs

Providers turn recognised errors into outputs so that agents can act on
them: a context overflow becomes `stop_reason="model_length"` (ReAct's
overflow recovery reads it) and a policy block becomes
`stop_reason="content_filter"` (refusal handling and `fail_on_refusal`
read it). These outputs have no usage. The provider returns the output
with its `ModelCall`, whose error records the provider's error body.

Where each provider receives such errors:

| Provider | Status response (before any output) | Error delivered in the stream or a finished response |
|---|---|---|
| OpenAI Chat Completions (`openai_completions.py`) | `BadRequestError` and `UnprocessableEntityError`, converted by `openai_handle_bad_request()`; other status errors (a 403, a 413) reach `openai_handle_stream_error()`, which declines them, so they are raised | A plain `APIError` (the OpenAI SDK raises stream error events without a status), converted by `openai_handle_stream_error()` |
| OpenAI-compatible (`openai_compatible.py` and its subclasses) | `BadRequestError`, `UnprocessableEntityError`, `PermissionDeniedError`, a 413 `APIStatusError`, converted by `handle_bad_request()` | A plain `APIError`, converted by `handle_stream_error()` |
| OpenAI Responses (`generate_responses()` in `openai_responses.py`, used by OpenAI and OpenAI-compatible providers) | `BadRequestError` to `handle_bad_request()`; every other `APIStatusError` (a 403, for example) to `handle_stream_error()` | A stream `error` event (`OpenAIResponseError`), and a *terminal* response whose `error` is set (streamed `response.failed`, non-streamed, background or batch), both to `handle_stream_error()` |
| LiteLLM proxy (`litellm_proxy.py`) | `handle_bad_request()` (context window and policy markers); `handle_stream_error()` for a 403 on the Responses path (an xAI refusal) | `handle_stream_error()` for a stream-body `APIError` or `OpenAIResponseError` |
| Anthropic (`anthropic.py`) | `AnthropicAPI.generate()` converts in three places: a `BadRequestError` goes to `handle_bad_request()`; a 413 `APIStatusError` is built directly into a `model_length` output with `ModelOutput.from_content()`; any other `APIStatusError` goes to `handle_bad_request()` | The Anthropic SDK raises a stream `error` event as an `APIStatusError` with the stream's status 200; `_normalize_stream_error()` gives it the status its type implies, after which it takes the same three places (a `request_too_large` event becomes the 413 output, others reach `handle_bad_request()` through the last), and `handle_bad_request()` converts "content filtering" and prompt-length errors |
| Google (`google.py`) | `ClientError` from the request, to `handle_client_error()` (context overflow) | A `ClientError` raised while reading a stream takes the same branch |
| Groq (`groq.py`) | `APIStatusError` 400, to `handle_bad_request()` | A plain `APIError` mid-stream; context overflow is converted by the same `handle_bad_request()` |
| Grok (`grok.py`) | gRPC `PERMISSION_DENIED` (safety check) and `INVALID_ARGUMENT` (prompt length) | The same gRPC errors raised while iterating `chat.stream()` |
| Bedrock (`bedrock.py`) | `ClientError` `ValidationException` (too many input tokens) | The same exception delivered as a ConverseStream exception frame (botocore's `EventStreamError`, a `ClientError`) |
| Azure AI (`azureai.py`) | `HttpResponseError` with "maximum context length" | Stream failures raise `AzureAIStreamError` and are not converted |
| Mistral (`mistral.py`, `mistral_conversation.py`) | `SDKError` | Stream errors raise `MistralStreamError` and are not converted |

Each provider's own request and stream code sees whether any output or
usage arrived before the error. Nothing records it today.

Usage reported before an error is dropped:

- Anthropic streams report usage as they go (`message_start`, then
  `message_delta` updates), and `_capture_compaction_from_stream()`
  assembles the usage a successful stream reports once the stream is
  exhausted. After an `error` event the converted output has no usage.
- A terminal OpenAI Responses error carries the `Response`, whose `usage`
  can be set; the converted output does not read it.

### Requests summed into one call

- **Anthropic.** `_ContinuationChain` sums each request's output usage with
  `sum_usage()`, which skips a `None`. `chain.report()` gives the returned
  output the chain's sum, both for a successful chain and for an error
  converted in any of `generate()`'s three conversion branches, so a
  converted error after a `pause_turn` continuation carries the earlier
  requests' usage. `report()` replaces `output.usage` with that sum, and
  `_ContinuationChain.add()` runs only for requests that returned a
  message, so the failing request's own usage never enters it: a converted
  error ends with the earlier requests' sum, `None` for a single-request
  call.
- **Google.** `_ContinuationChain.add()` sums each response's usage,
  including streamed legs cut off at a checkpoint, which the SDK's stream
  continuation resumes (`_StreamedLeg`; `_cut_off_usage()` gives `None`
  when the leg reported no usage before it was cut off). The malformed-function-call loop resends up to
  `MAX_TOOL_CALLING_ATTEMPTS` times. When a `ClientError` is converted,
  the output gets `attempts_usage`, the usage of the loop's completed
  attempts, which leaves out the legs of the attempt that failed.
- **LiteLLM proxy.** For Gemini deployments with tools, a malformed
  function call is retried; the discarded attempts' usage is summed with
  `sum_usage()` into the final output, whatever that output is (a reply or
  an error converted by `super().generate()`).

### Streams that lose usage

- **Azure AI.** Streams only when `streaming=true` or when the call asks
  for chunks (`model_stream_requested()`: an `on_stream` consumer or a
  `stream_idle_timeout`). The `azure-ai-inference` client has no typed
  field for `stream_options`. Model args the provider does not recognise
  become the client's `model_extras`, which the SDK merges into the request
  body with the `extra-parameters: pass-through` header, so
  `-M stream_options='{"include_usage": true}'` reaches the deployment; a
  deployment that honours it sends a usage chunk, which
  `azureai_completion_from_stream()` keeps. Whether a deployment honours
  it is up to the deployment. A stream without usage warns once and returns
  `usage=None`.
- **Mistral.** `mistral_completion_from_stream()` fabricates a zero
  `UsageInfo` when no usage chunk arrives, with a warning.
- **SageMaker.** `_invoke_endpoint_streaming()` requests
  `stream_options.include_usage` and fabricates zeros when no usage chunk
  arrives.
- **Grok.** xai_sdk's stream accumulator copies each chunk's usage over the
  response's (`self._proto.usage.CopyFrom(chunk.usage)` in xai_sdk's
  `chat.py`), so a final chunk without usage leaves proto3 zeros, which
  `_model_usage_from_sampling_usage()` converts to a zero `ModelUsage`.
- **OpenAI and OpenAI-compatible.** Streamed Chat Completions request
  `include_usage`; a server that ignores it returns `usage=None`.
- **Bedrock.** A ConverseStream that ends without usage raises a
  `RuntimeError` (a failed attempt), so it never returns unmetered.
- **Groq.** Usage arrives on the final chunk; a stream without it warns
  once and returns `usage=None`.

The LiteLLM proxy streams by default (`should_stream()`); Anthropic
streams by default when thinking is on or `max_tokens` is large
(`auto_streaming()`). Every other provider listed streams only when asked
for chunks or configured to.

### Who relies on this

- inspect_swarm's cost caps are cost nodes with limits; its meters have
  none. Its ledger counts calls that completed with output but no usage
  (`no_usage` in `inspect_swarm/_ledger.py`) as making its reported cost a
  lower bound.
- Among the satellite repositories, only an inspect_sentinel benchmark
  defines a `ModelAPI` of its own, outside any cost limit.
- `mockllm` fills in usage for an output that has none
  (`_ensure_default_usage()`), so tests see usage unless they set it.
- Local providers without usage (`transformer_lens`) are unpriced, so the
  limit-handling design already refuses them under a cost limit unless the
  user gives them a price.

## Design

### The rules

1. **A call under a cost limit must be metered.** A call is *under a cost
   limit* when cost is not suspended and an active cost node has a limit
   (the test limit-handling's unpriced-model refusal uses). Under a cost
   limit, a generation or native compaction whose output has no reported
   usage fails with `UnmeteredCallError`, unless the output is a
   rejection. Nothing else changes outside a cost limit or while cost is
   suspended.
2. **Reported usage.** Usage is *reported* when it is present and at least
   one of its input, output, total, cache-read or cache-write counts is
   above zero. `None` and all-zero usage are unreported (decision: Ransom,
   2026-11-17).
3. **Rejections are exempt.** A *rejection* is an output a provider
   converts from an error when Inspect received no output and no usage from
   that request before the error. The provider that converts the error
   labels it. Every other converted error is checked like a reply. A
   rejection's usage, if it has any, is still charged.
4. **Each request is checked on its own.** A provider that sums several
   requests into one call checks each request's own usage before adding it,
   including the request whose converted error ends the call. A request
   that was interrupted and resumed (a Google leg cut off mid-stream) is a
   failed request, not a completed one: its usage is added when it was
   reported, and not required. A request that fails the check fails the
   call at once; later requests are not sent.
5. **Reported usage reaches the output.** A converted error carries the
   usage its own request reported before the error, where the provider's
   code holds it (an Anthropic stream, an OpenAI terminal response), and, in a provider that sums requests, the usage of every
   request that completed before it. A request whose reported usage is not
   carried is checked as unreported, so under a cost limit it fails the
   call: the safe direction.
6. **No mark.** A failed check marks nothing. The next call is dispatched
   and checked like any other.

### Reported usage

Rule 2 counts the cache fields, so a response served entirely from a
provider's prompt cache is reported. `reasoning_tokens` is part of output
and `total_cost` is computed by Inspect, so neither is read. A model whose
cost data is zero is still required to report usage: no provider in this
repository returns usage-less output for a model that is likely to be
priced at zero under a cost limit, and the error says what is missing.

### Rejections

A converted error is a rejection when Inspect received no output and no
usage from that request before the error. That is the whole test; how the
error arrived does not matter. Each converting provider applies it where it
catches the error, from what its own request or stream code has seen.

*Received output* means any output the request delivered: a delta or
chunk of text, reasoning or tool-call arguments, or an output item or
content block announced in the stream, even one with no text yet, such as
a bare reasoning item. Events that only describe the request or announce
the message, with no content and no usage, are not output: OpenAI
Responses' `response.created` and `response.in_progress`, a Chat
Completions first chunk that carries only the assistant role, Anthropic's
`message_start` apart from its usage, and Bedrock's `messageStart`.
Usage is any usage the request reported (rule 2's counts above zero).


- An error raised from an HTTP or gRPC status response, before any body, is
  a rejection: nothing came before it. A request inside an OpenAI batch
  whose result is a status error is one too.
- An error delivered in a stream before any output or usage is a
  rejection. This covers Groq's mid-stream
  context overflow, OpenAI's and the LiteLLM proxy's stream-body errors
  when they come first, and an Anthropic error event before
  `message_start`.
- The test covers the whole request, so a terminal OpenAI Responses error
  is a rejection only when neither its response nor anything earlier in the
  request's stream carried output or usage; a terminal response with usage
  is metered by it (rule 5).
- An error after output or usage is not a rejection. Under a cost limit it
  passes only if it carries reported usage (rule 5).

This widens the carried-over decision, which exempted only status
responses (decision: Ransom, 2026-11-30). The exemption exists so that
ReAct's overflow recovery and refusal handling keep working, and a status
response is exempt because nothing was produced before it. Several
providers deliver the same rejection inside a stream once it has started:
the LiteLLM proxy streams by default and delivers upstream errors (Gemini
routes, the Responses path) in the stream body, Groq delivers context
overflow as a plain mid-stream error, and OpenAI delivers streamed policy
blocks as stream error events. A status-only rule would fail those samples
under a cost limit, and overflow recovery would not work for them. The
google-genai SDK draws the same line: its stream continuation
(`StreamContinuation.end_hop()`) treats "a request the server rejected
before streaming anything (an HTTP error status, or an error as the first
event)" as one case.

The label is held on the `ModelOutput` in memory only. It is not a field of
the log schema, is not shown in the viewer, and is not part of the cache
key; nothing outside Inspect's own providers sets it. An extension
provider's converted errors are therefore checked like replies: under a
cost limit, one without usage fails loudly with `UnmeteredCallError`, which
names the model, rather than passing unmetered.

Labelling is independent of the cost limit: providers label every
rejection they convert, and only the check reads the label.

### Requests summed into one call

Each multi-request provider checks every request at the point where it
adds the request to its total, with the same check the call uses (rules 1
to 3), so under a cost limit an unreported request raises
`UnmeteredCallError` from inside the provider and no further request is
sent. A raised `UnmeteredCallError` is a failed attempt: it is not retried,
and nothing of the call is charged, including the requests that were
metered before it, as for any failed attempt.

- **Anthropic.** Each request of the head-and-continuation chain is checked
  as it is added. A converted error, from any of `generate()`'s three
  conversion sites, is checked as its own request, with its own usage,
  before `chain.report()` runs. `chain.report()` then adds the converted
  request's usage to the chain's total instead of replacing it, so the
  output carries the converted request's usage plus every earlier
  request's (rule 5): a rejection passes and carries the earlier requests'
  usage; a stream error carries the usage a successful stream would report
  from the events received so far, plus the earlier requests'. So a
  streamed "content filtering" block is charged the usage Anthropic
  reported for it.
- **Google.** Each leg that completes is checked as it is added. A leg cut
  off mid-stream that the SDK resumes from a checkpoint is a failed request
  (rule 4): its usage is added when it reported some (`_cut_off_usage()`),
  and a leg that reported none does not fail the call (decision: Ransom,
  2026-11-30). The converted-error branch gives the output the usage of every leg that
  completed, in every attempt of the malformed-function-call loop (the
  chain's total, not the completed attempts' total) (decision: Ransom,
  2026-11-17). The failing leg's own partial usage is not captured: the
  errors Google's branch converts (input too large) arrive before
  generation, so no known path has a failed leg with usage, and if one
  appears it is checked as unreported and fails under a cost limit.
- **LiteLLM proxy.** Each attempt of the malformed-function-call loop is
  checked before its usage joins the discarded total, and so is the final
  attempt's output, rejection or not, before it is summed with the
  discarded attempts. A final rejection after metered attempts passes and
  carries their usage; a final stream-body error without usage after
  output fails the call even though the total would be metered.

A provider that sends one request per call needs no check of its own:
`Model._generate()` checks the output.

### Where the check runs

- **Generation.** In the retried inner generation of `Model._generate()`,
  after the provider returns an output and before it is completed into the
  `ModelEvent` as a success. A call that fails the check completes its
  attempt's `ModelEvent` with the error and the `ModelCall` the model layer
  holds: for this check, the provider's request and its response without
  usage. A check raised inside a provider (a request of a multi-request
  call) is a provider error like any other, so its `ModelEvent` records the
  request and the error, not the provider's responses. It records no
  usage and no turn, reaches no usage hook or telemetry, is not cached, and
  is not returned. This holds for every caller of `Model.generate()`:
  agents, scorers, bridged requests (in-process and sandbox), and calls
  made inside tools.
- **Native compaction.** In `Model.compact()`, after the provider returns:
  compaction under a cost limit that returns no reported usage fails with
  `UnmeteredCallError` and records nothing. Compaction has no rejections:
  a provider that cannot compact raises, as today.
- **Not checked.** A cache hit (nothing was dispatched). An output a
  sentinel sidecar produces in place of a provider reply: its billed usage
  is charged when the sidecar reports it, as today, and a sidecar refusal
  of an unsent request has nothing to meter. The reply a provider returns
  to a paused call that the sidecar resends is a provider reply and is
  checked. Calls with cost suspended.
- **Order.** The check runs before usage is recorded, so a call that would
  also have crossed a token limit fails with `UnmeteredCallError`, not the
  limit: an unreported call has nothing to record into the token tree
  anyway.

### The error

`UnmeteredCallError` is the private `PrerequisiteError` subclass the
limit-handling design defines in `src/inspect_ai/util/_limit.py`, with a
second message:

> cost_limit requires usage for every model call made under it. The
> provider returned a response from '<model>' without usage, so its cost is
> unknown.

It always ends with one fixed sentence:

> If the model streams its responses, its provider may not report usage
> for streams; turn streaming off with -M streaming=false (-M stream=false
> for OpenAI-compatible providers and SageMaker).

The message is the same for every provider and never quotes the
provider's response.

Its routes are the limit-handling design's: never retried as a model
attempt, a sample error when it reaches the runner (a sample configured
with `retry_on_error` is retried, as for any sample error), and a sample
failure when a bridged generation raises it. It is not a
`LimitExceededError`, so no limit owner catches it.

Unlike the unpriced-model refusal, which is raised before the request is
sent and so is never shown to a sentinel sidecar, this error is raised
after the request was sent. A generation through a sidecar therefore meets
it the way it meets any provider error that ends a sent call
(`refusal_after_error()`, called from `Model._generate_prepared()`), and
the sidecar's outcome stands, as for those errors:

- If the sidecar cannot say what it decided, its `SidecarNotJudgedError`
  replaces the error (with `UnmeteredCallError` as its cause) and fails the
  sample.
- If the sidecar refused a native call and withheld a turn, the refusal
  output it produces replaces the error and the agent continues. That
  output is a sidecar output, not a provider reply, so it is not checked
  ("Where the check runs"): the usage the sidecar reports as billed is
  recorded as today, and without it nothing is charged.
- For a bridged call, a sidecar rejection leaves the error standing, so
  `UnmeteredCallError` fails the sample as above.

Native compaction does not pass through the sidecar's recovery, so its
`UnmeteredCallError` always stands.

Handlers that catch every exception between a model call and its owner
(listed in [limit-handling.md](limit-handling.md#not-this-design):
ReAct's overflow recovery, `CompactionAuto`'s native-to-summary fallback,
hooks, `tg_collect()`) swallow it as they swallow other errors. Unlike an
unpriced-model refusal, the call was made and billed, so each swallowed
failure is one more unmetered call. `CompactionAuto` falls back to summary
compaction, which is metered, so an unmetered native compaction costs at
most one native call each time compaction triggers.

### Provider settlements

- **Azure AI streams.** In auto mode (no `streaming` model arg), Azure AI
  never streams a call under a cost limit, even when the call asks for
  chunks: its stream asks for no usage, and a display-only request for
  chunks must not fail the sample. Inspect does not send `stream_options`
  itself, because it reaches the deployment only as a pass-through extra
  parameter, which a deployment may reject. A user whose deployment
  honours it sets `-M streaming=true` with
  `-M stream_options='{"include_usage": true}'`. `stream_idle_timeout` has no chunks to watch for a call that
  does not stream; `attempt_timeout` still applies. With `streaming=true`,
  the call streams, and a response without usage fails under the cost
  limit. Its `HttpResponseError` context overflow is a rejection.
- **OpenAI safety blocks.** A non-streamed block (`cyber_policy`,
  `invalid_prompt`, `content_policy_violation` in a 400) is a rejection. A
  streamed block (a Chat Completions stream `APIError`, a Responses `error`
  event) is a rejection when it comes before any output or usage, and
  otherwise fails the call: the model produced output that OpenAI did not
  report. A terminal block (a Responses response whose `error` is set,
  after streaming, background polling or a batch) carries that response's
  usage when reported and is metered by it; when the whole request
  delivered no output or usage it is a rejection. OpenAI streams only when asked for chunks or configured to,
  and uses background mode by default only for deep-research and
  `gpt-5-pro` models.
- **Anthropic safety blocks.** A refusal Anthropic returns as a message
  (`stop_reason` `refusal`) has usage and is metered as today. A
  non-streamed "content filtering" 400 is a rejection. A streamed one,
  which Anthropic sends whenever thinking is on or `max_tokens` is large,
  arrives after `message_start` and carries the latest usage the stream
  accumulated, which `chain.report()` adds to the earlier requests' usage
  (rule 5), so it is metered and does not fail the call.
- **Groq's mid-stream context overflow** arrives before any output and is
  a rejection, so ReAct's overflow recovery works for streamed Groq calls.
- **Converted errors after earlier requests** (Anthropic's
  `chain.report()`, Google's converted-error branch) follow "Requests
  summed into one call": the converted request is checked on its own, then
  carries every completed request's usage, and on Anthropic its own usage
  as well.
- **The LiteLLM proxy.** Its malformed-function-call loop checks each
  attempt and the final output before summing. Both converter entries
  apply the one test: a 403 xAI refusal that `handle_stream_error()`
  receives as a status response is a rejection, and so is a stream-body
  error before any output or usage; a stream-body error after output is
  not.
- **Grok streams.** The Grok provider keeps the most recent chunk usage
  that is reported (rule 2) and uses it for the response, instead of the
  accumulator's last chunk. A stream with no reported usage, or a
  non-streamed response whose usage is all zeros, fails under a cost
  limit.
- **Mistral and SageMaker streams without a usage chunk** keep their
  fabricated zeros, which are unreported (rule 2): under a cost limit the
  call fails. Both stream only when asked for
  chunks or configured to; SageMaker already requests usage.
- **OpenAI-compatible servers that ignore `include_usage`** fail the same
  way. This includes the LiteLLM proxy, which
  streams by default and requests `include_usage` like any
  OpenAI-compatible provider.

### What a cost limit still does not see

Unchanged from the limit-handling design: failed attempts, calls cancelled
in flight, and requests a provider's SDK retried inside one call. New
here, and stated so users can judge them:

- A rejection is trusted as unbilled. A provider may bill some: Anthropic's
  non-streamed 400 says "Output blocked by content filtering policy",
  which suggests output was produced before it was blocked.
- Usage a provider reports before a stream error is the provider's count
  at that point; output produced after it is not counted.
- A call that fails the check is not charged, including the metered
  requests of a multi-request call before the one that failed.
- Each `UnmeteredCallError` that a catch-all handler swallows is one
  unmetered call.

## Alternatives considered

**Estimate unreported usage.** Inspect can count input tokens locally
(`count_tokens()`) and could charge an estimate instead of failing. It
would keep samples running, but the estimate misses output, which is
usually the expensive part for reasoning models, and the decision is to
fail (decision: Ransom, 2026-11-17).

**Mark the cost limit after an unmetered call.** A durable mark would
refuse every later call under the limit, so a handler that swallows the
error gains nothing. It needs a mark every check honours, as the
limit-handling design found for unpriced models; the decision is no mark
(decision: Ransom, 2026-11-17).

**Check only the summed output.** One check in `Model._generate()` would
need nothing from providers, but a request without usage disappears into a
total that other requests made non-zero (decision: Ransom, 2026-11-17).

**Providers record, `Model._generate()` raises.** Providers could note an
unreported request on the output and leave the decision to one place,
keeping the cost-limit test out of providers. Later requests of the chain
would still be sent and billed before the call fails. Checking where the
request is added stops the chain at the request that failed.

**A serialized field for the label.** A public `ModelOutput` field would
let extension providers label rejections and put the label in the log. It
changes the log schema and the viewer's generated types, and no reader
needs it after the call: the `ModelCall`'s error already records what the
provider returned.

**Exempt every converted `model_length` or `content_filter` output.** One
rule, no classification. A block delivered after output would then be
unmetered, without bound for an agent that keeps calling; that is the case
the carried-over decision excludes.

**Classify only status responses as rejections.** The carried-over
decision as first written. Simpler, with no stream bookkeeping, but a
streamed Groq context overflow, a LiteLLM proxy error delivered in the
stream body (the proxy streams by default) and an OpenAI policy block that
arrives first in a stream would fail the sample, so ReAct's overflow
recovery would not work for them, and cyber evals that stream (for a live
view or `stream_idle_timeout`) would fail on blocks that a non-streamed
call survives. The decision was widened instead (decision: Ransom,
2026-11-30).

**Refuse streamed calls before dispatch.** A provider cannot tell before
sending whether a server will report usage for a stream. Azure AI, which
asks for none, is handled by declining auto-streaming.

**Send `stream_options` from Azure AI.** The provider could add
`stream_options.include_usage` to every Azure AI stream through the
client's pass-through extra parameters. A deployment that rejects unknown
parameters would then fail every streamed call, with or without a cost
limit, so the user opts in with `streaming=true` and `stream_options`
instead. Letting auto mode keep streaming when the user's `stream_options`
asks for usage would have the provider inspect its own pass-through
arguments and send `stream_options` on requests that end up not
streamed.

**Stop auto-streaming for every provider under a cost limit.** It would
avoid streams that lose usage, but it also disables stall detection and
live views for providers whose streams report usage. Only Azure AI does
not request it.

## Compatibility and migration

No migration is required for calls outside a cost limit, for suspended
calls, or for providers and servers that report usage.

Users who run under a cost limit:

- A call whose response has no reported usage now fails the sample with
  `UnmeteredCallError`, where it was charged nothing. Configurations that
  meet it: Azure AI with `streaming=true`; Mistral, SageMaker or
  OpenAI-compatible streams whose server sends no usage; Grok or any
  provider returning all-zero usage; a streamed OpenAI policy block after
  output; an extension provider that returns usage-less output, its
  converted errors included. The message says how to turn streaming off.
- Azure AI no longer streams in auto mode under a cost limit, so
  `on_stream` consumers receive no chunks from it and `stream_idle_timeout`
  does not apply to its calls. A deployment that honours
  `stream_options` streams with `-M streaming=true`.
- A Google leg cut off mid-stream and resumed by the SDK is not required to
  report usage, so its unreported spend goes uncounted, as for any failed
  request.
- Converted errors delivered in a stream before any output or usage are
  rejections, as status responses are, so ReAct's overflow recovery and
  refusal handling work for them under a cost limit.
- Native compaction that returns no usage fails instead of being uncharged.
- Tests that give `mockllm` outputs explicit zero usage under a cost limit
  now fail; outputs without usage still get `mockllm`'s default usage.

Everyone (with or without a cost limit):

- Grok streams report the last usage the stream reported instead of zeros.
- Google's converted context-overflow output carries the usage of every
  completed leg, Anthropic's streamed converted errors report the usage
  a successful stream would report from the events received so far, and OpenAI's terminal response errors carry the
  response's usage. Sample and eval usage, token limits and cost increase
  by usage that was billed but dropped.

Stored data, public API and downstream consumers:

- No log, schema, viewer-type or cache-format change. The rejection label
  is not serialized. `ModelEvent`s of failed checks look like other failed
  attempts: an error and the `ModelCall`.
- `UnmeteredCallError` stays private, a `PrerequisiteError`.
- inspect_swarm: a swarm cap is a cost limit, so a member's unmetered call
  now fails the sample. The ledger's `no_usage` count keeps counting
  completed calls without usage: rejections, and calls outside a cost
  limit.

## Security

Untrusted input reaches the check from provider responses: usage counts,
stream events, error bodies and their status codes. A user-configured
server (an OpenAI-compatible endpoint, a LiteLLM proxy) is the user's own
choice of provider; the check does not defend against a server that lies
about usage, and validating usage is out of scope (see "Not this design").

- A server cannot make Inspect treat a reply as a rejection by its content:
  the label comes from whether Inspect's own code received output or usage
  from the request before the error, not from response text. A rejection carries no model output an agent could act on
  beyond the converted error text, as today.
- The error message names the model and is otherwise fixed text; it never
  quotes the provider's response, so response text does not reach the
  sample error or the console through it.
- The only new state is the in-memory label on an output; nothing new is
  written to the log or the cache.

## Test environment

None. Every path can be exercised with the providers' mocked HTTP and
stream transports and `mockllm`, which the existing provider tests already
use; no network, Docker or provider credentials are needed, and no CI job
changes.

## Implementation plan

The limit-handling design's step 2 ("Unpriced models", which defines
`UnmeteredCallError`, its routes and the pre-dispatch cost-limit test)
comes first. Each step below is one PR and keeps the suite green.

Enforcement lands last. Steps 1 to 5 prepare the providers (labels,
recovered usage, Azure AI's streaming choice) while no call is checked, so
no call is newly rejected before step 6: no converted rejection fails
before its provider labels it, and no Azure AI auto-stream fails before
Azure AI declines it. Recovered usage and Azure AI's streaming choice under
a cost limit can already change at those heads.

1. **Scaffolding.** `src/inspect_ai/util/_limit.py`: the under-a-cost-limit
   test shared with the unpriced-model refusal, the reported-usage test
   (rule 2), and the check that raises `UnmeteredCallError` with the second
   message, called from nowhere yet. `src/inspect_ai/model/_model_output.py`:
   the in-memory rejection label on `ModelOutput`.
2. **OpenAI family.** `src/inspect_ai/model/_providers/openai_completions.py`,
   `openai_responses.py`, `openai_compatible.py`, `src/inspect_ai/model/_openai.py`:
   the rejection label at each conversion site, from whether the request
   delivered output or usage before the error, and terminal response usage
   on the converted output.
3. **Anthropic.** `src/inspect_ai/model/_providers/anthropic.py`: the
   rejection label at all three conversion sites in `AnthropicAPI.generate()`
   (a `BadRequestError` to `handle_bad_request()`, the 413 output built with
   `ModelOutput.from_content()`, and any other `APIStatusError`, normalized
   stream errors included, to `handle_bad_request()`); on converted stream
   errors the usage a successful stream would report from the events
   received so far; and `chain.report()` adding the converted request's
   usage to the chain's total instead of replacing it.
4. **Google.** `src/inspect_ai/model/_providers/google.py`: the
   converted-error branch uses the chain's total, and the rejection label
   on converted `ClientError`s.
5. **Other providers.** `grok.py`: the last reported stream usage and the
   rejection label. `groq.py`, `bedrock.py`, `mistral.py`,
   `mistral_conversation.py`: the rejection label. `azureai.py`: auto mode
   never streams under a cost limit, and the rejection label on
   `handle_azure_error()`.
6. **Enforcement.** `src/inspect_ai/model/_model.py`: the check in
   `Model._generate()` (provider outputs only; sidecar-produced outputs and
   cache hits exempt) and in `Model.compact()`. The per-request checks in
   `anthropic.py` (each request of `_ContinuationChain`, and the converted
   request from any of the three conversion sites, on its own usage, before
   `chain.report()` adds that usage to the chain's total), `google.py`
   (each completed leg, not resumed cut-off legs) and `litellm_proxy.py` (each attempt of the
   malformed-function-call loop and the final output). `docs/setting-limits.qmd`
   and `docs/_cost_limits.md`: a cost limit requires reported usage, which
   responses are exempt, how to turn off streaming for providers whose
   streams do not report it, and Azure AI's `streaming=true` with
   `stream_options` for deployments that honour it.

## Not this design

- Validating prices, converted usage and token formulas
  (UKGovernmentBEIS/inspect_ai#6846). Rule 2 only tells reported usage from
  unreported; a negative or NaN count is that change's concern.
- Calls without usage under a token limit. They are equally invisible to a
  token limit; requiring usage there would be a separate decision.
- Charging the metered requests of a call that fails the check, or of a
  failed attempt. Both stay uncharged with every other failed attempt.
- A public way for extension providers to label rejections. Until one
  exists, an extension provider's converted errors are checked like
  replies.
- Mistral's and SageMaker's fabricated zero usage for streams without a
  usage chunk could be `None`. Rule 2 treats both alike, so only the logged
  usage differs.
- Recording the requests of a multi-request call separately in the log
  (each Anthropic or Google request's usage), which the check does not
  need.
