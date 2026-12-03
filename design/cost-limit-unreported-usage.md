# Calls that report no usage under a cost limit

## Overview

A cost limit can only count what a provider reports. Today a model call
whose response carries no usage, or usage of zero, is charged nothing, so
calls of that kind can run on without bound under a cost limit. This design
makes such a call fail under a cost limit: the response is not returned,
and the sample fails with `UnmeteredCallError`, the error the
[limit-handling design](limit-handling.md#unpriced-models) already uses to
refuse unpriced models. The usage check does not run outside a cost
limit or while cost is suspended (approval, review, sentinel monitors).

One kind of response is exempt: a *rejection*, an error the provider
delivered before producing anything, such as "context too long" or a
content-policy block, whether as an HTTP status or as the first thing in a
stream. Providers already turn these into a `model_length` or
`content_filter` output so that agents can recover from them, and they mark
a rejection where they receive the error. The check runs in one place,
the model layer, on the usage of the whole call: when a provider sums
several requests into one call (continuations, retries of a malformed
function call), their total is checked. Usage that providers lose or
overwrite today (Grok streams, Anthropic errors that arrive mid-stream,
OpenAI responses that fail after running) is carried to the output and
priced at the rates of the model that served it. A stream that ends
without usage fails under a cost limit like any other unreported call, and
the error says how to turn streaming off.

## Why

`cost_limit()` is the bound users and runtimes such as inspect_swarm rely
on to cap spend per sample or per agent. It is computed from the usage on
each model output (`record_and_check_model_usage()` in
`src/inspect_ai/model/_model.py`). A response without usage records
nothing, and a response whose usage is all zeros records a charge of zero.
Either way the call leaves the limit where it was, and the next call is
dispatched.

This happens on ordinary paths, not only on broken servers:

- Some streams end without usage: the server does not send it (an
  OpenAI-compatible server that ignores `include_usage`, an Azure AI
  deployment, which Inspect does not ask), or the provider fills in zeros
  when no usage chunk arrives (Mistral, SageMaker).
- Grok's stream accumulator replaces the response's usage with each
  chunk's, so a final chunk without usage turns a reported total into
  zeros.
- Providers turn errors into outputs. Some of those errors are rejections
  that cost nothing; others arrive mid-stream, after the model has produced
  output the provider bills, and the converted output carries no usage.
- Providers that sum several requests into one call (Anthropic and Google
  continuations, Google's and the LiteLLM proxy's malformed-function-call
  retries) drop usage when a converted error ends the call: Anthropic
  replaces the failing request's usage with the earlier requests' sum, and
  Google keeps only the completed attempts' usage.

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
("Rejections" says why). He replaced the second the same day: only the
call's total is checked ("Requests summed into one call" says why).

## Goals and non-goals

### Goals

- Under a cost limit, every provider output a model call returns (a
  generation or native compaction) is either metered by usage its provider
  reported or is a labelled rejection; otherwise the call fails with
  `UnmeteredCallError`. Outputs that are not provider replies are outside
  this goal: a cache hit, and a sentinel sidecar's output, which is charged
  the billed usage the sidecar reports, or nothing without it ("Where the
  check runs", "The error").
- One definition of *reported usage* and of *rejection*, and one place
  where the check runs, for single- and multi-request calls alike.
- Each provider path the task names is settled by a rule, and each
  provider's settlement is one row of a table ("Provider settlements"):
  Azure AI streams, OpenAI and Anthropic safety blocks (streamed or
  terminal), Groq's mid-stream context overflow, converted errors that
  attach earlier requests' usage (Anthropic, Google), the LiteLLM proxy's
  malformed-function-call loop and its two converter entries, Grok streams,
  and Mistral and SageMaker streams.
- ReAct's overflow recovery and refusal handling keep working under a cost
  limit for rejections.
- Usage a provider did report for a converted error is not lost on the way
  to the output, and is priced at the rates of the model that served it,
  with or without a cost limit.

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

Each provider converts in the `except` blocks of its `generate()`, through
handlers such as `handle_bad_request()` and `handle_stream_error()` (and
their overrides in OpenAI-compatible subclasses) that receive only the
exception. The error can arrive as a status response before any output,
inside a stream after it has started, or as a finished response whose
error is set (OpenAI Responses, after streaming, background polling or a
batch). The provider's own request and stream code sees whether any output
or usage arrived before the error; nothing records it today.

Usage reported before an error is dropped:

- Anthropic streams report usage as they go (`message_start`, then
  `message_delta` updates), and `_capture_compaction_from_stream()`
  assembles the usage a successful stream reports once the stream is
  exhausted. After an `error` event the converted output has no usage.
- A terminal OpenAI Responses error carries the `Response`, whose `usage`
  can be set; the converted output does not read it.
- Streamed Chat Completions (native OpenAI and every OpenAI-compatible
  provider) accumulate through the OpenAI SDK's `ChatCompletionStreamState`
  in `_openai.py`, which sets the snapshot's usage from each chunk, `None`
  included. A usage-less chunk after the usage chunk returns `usage=None`,
  and a stream error after the usage chunk is converted without it.

### Requests summed into one call

- **Anthropic.** `_ContinuationChain` sums each request's usage with
  `sum_usage()`, which skips a `None`, and `chain.report()` replaces the
  returned output's usage with that sum, for a successful chain and for a
  converted error alike. `add()` runs only for requests that returned a
  message, so a converted error's own usage never enters the sum: it ends
  with the earlier requests' sum, `None` for a single-request call.
- **Google.** `_ContinuationChain.add()` sums each response's usage,
  including streamed legs cut off at a checkpoint, which the SDK's stream
  continuation resumes (`_StreamedLeg`; `_cut_off_usage()` gives `None`
  when the leg reported no usage before it was cut off). The malformed-function-call loop resends up to
  `MAX_TOOL_CALLING_ATTEMPTS` times. When a `ClientError` is converted,
  the output gets `attempts_usage`, the usage of the loop's completed
  attempts, which leaves out the legs of the attempt that failed, and the
  input-context size recorded when an attempt completes, unset until one
  does. `Model._generate()` derives an unset input-context size from
  the output's usage, which for a chain sums every leg's prompt.
- **LiteLLM proxy.** For Gemini deployments with tools, a malformed
  function call is retried, and the discarded attempts' usage is summed
  into the final output, whatever that output is.

### Streams that lose usage

A stream that ends without usage returns `usage=None` or zeros: the server
sent no usage (an OpenAI-compatible server that ignores `include_usage`, a
Responses stream whose terminal response carries none, an Azure AI
deployment, which Inspect does not ask), or the provider fabricates zeros
(Mistral, SageMaker), or the SDK's accumulator overwrites reported usage
with a later chunk's (Grok's, which leaves proto3 zeros). Azure AI can ask
only through a pass-through `stream_options` model argument, which the
`azure-ai-inference` client sends on every request, streamed or not. Which
providers stream by default and how each turns streaming off are in
[Model Providers](../docs/providers.qmd).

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
   rejection. The check does not run outside a cost limit or while cost is
   suspended.
2. **Reported usage.** Usage is *reported* when it is present and at least
   one of its input, output, total, cache-read or cache-write counts is
   above zero. `None` and all-zero usage are unreported (decision: Ransom,
   2026-11-17).
3. **Rejections are exempt.** A *rejection* is an output a provider
   converts from an error when Inspect received no output and no usage from
   that request before the error. Every converted error from a provider in
   this repository is labelled by that one test, applied once where the
   provider's `generate()` catches the error; the conversion handlers stay
   as they are. A call that sends several requests returns a rejection only
   when none of its requests produced output or usage (decision: Ransom,
   2026-11-30). Every other converted error is checked like a reply. A
   rejection's usage, if it has any, is still charged.
4. **The call's total is checked.** A provider that sums several requests
   into one call returns their total, and only that total is checked, in
   the model layer like any other call. Providers read no cost-limit state:
   they label rejections and carry usage, with or without a cost limit.
5. **Reported usage reaches the output.** A converted error carries the
   usage its own request reported before the error, where the provider's
   code holds it (an Anthropic stream, a Chat Completions stream, a
   provider's own stream accumulator, an OpenAI terminal response), and, in
   a provider that sums requests, the usage of every request that completed
   before it. Usage carried this way is priced at the rates of the model
   that served its request, like the usage of a completed request. Usage
   that is not carried is missing from the total: a single-request call
   without it fails under a cost limit (the safe direction), and a
   multi-request call whose other requests reported usage passes ("What a
   cost limit still does not see"). Usage a stream reported is kept when
   later chunks carry none. Recovering a chain's usage keeps the call's
   original input-context size when the first request reported usage.
   When it did not (a first Google leg cut off before reporting usage and
   resumed by the SDK), the size stays unset and the model layer derives it
   from the summed usage, as it already does when such a chain succeeds: an
   overestimate, which can only make compaction trigger early (decision:
   Ransom, 2026-12-01).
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
error arrived does not matter. Each provider applies it once, where its
`generate()` catches the error, from what its own request or stream code
has seen. The conversion handlers receive only the exception and are
unchanged, so an OpenAI-compatible subclass that builds its own
`model_length` output in an override is labelled where the shared
`generate()` catches the error.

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
  rejection, such as a mid-stream context overflow that comes first.
- The test covers the whole request, so a terminal OpenAI Responses error
  is a rejection only when neither its response nor anything earlier in the
  request's stream carried output or usage; a terminal response with usage
  is metered by it (rule 5).
- An error after output or usage is not a rejection. Under a cost limit it
  passes only if it carries reported usage (rule 5).

This widens the carried-over decision, which exempted only status
responses (decision: Ransom, 2026-11-30). The exemption exists so that
ReAct's overflow recovery and refusal handling keep working, and a status
response is exempt because nothing was produced before it. Providers
also deliver the same rejection inside a stream once it has started (a
mid-stream context overflow, a stream-body error from a proxy, a streamed
policy block); a status-only rule would fail those samples under a cost
limit, and overflow recovery would not work for them. The google-genai SDK draws the same line: its stream continuation
(`StreamContinuation.end_hop()`) treats "a request the server rejected
before streaming anything (an HTTP error status, or an error as the first
event)" as one case.

The label is held on the `ModelOutput` in memory only. It is not a field of
the log schema, is not shown in the viewer, and is not part of the cache
key; nothing outside Inspect's own providers sets it. It does not affect
whether an output is cached: the cache's check that an output reads back
unchanged from JSON ignores it, so a labelled rejection is cached exactly
as an unlabelled one is today. A cache hit does not carry the label, which
the check does not need, since cache hits are not checked. An extension
provider's converted errors are therefore checked like replies: under a
cost limit, one without usage fails loudly with `UnmeteredCallError`, which
names the model, rather than passing unmetered.

Labelling is independent of the cost limit: providers label every
rejection they convert, and only the check reads the label.

The exemption belongs to the call, because the check judges the call. A
provider that sends several requests for one call (the LiteLLM proxy's
malformed-function-call retries, Google's and Anthropic's chains) keeps
the label on the output it returns only when no request of the call
produced output or usage; once any request has, a final rejection is
returned unlabelled. A rejection after metered requests still passes, on
their usage. A rejection after a request that produced output without
usage (a malformed function call the LiteLLM proxy discarded, for example)
leaves the call unreported, so under a cost limit it fails rather than
being exempt: otherwise repeated calls of that shape would spend without
advancing the limit. Providers keep this fact across their internal
retries without reading cost-limit state.

### Requests summed into one call

A multi-request call is checked once, on the total its provider returns,
where every other call is checked (decision: Ransom, 2026-11-30). The
providers that sum requests check nothing themselves; they carry every
request's reported usage to the output (rule 5):

- **Anthropic.** `chain.report()` adds the converted request's usage to
  the chain's total instead of replacing it, for an error converted at any
  of `generate()`'s three conversion sites. The output carries the
  converted request's usage plus every earlier request's: a rejection
  carries the earlier requests' usage, and a stream error carries the usage
  a successful stream would report from the events received so far, plus
  the earlier requests'. So a streamed "content filtering" block is
  metered by the usage Anthropic reported for it. The converted request's
  usage is attributed to the model that served it and priced at that
  model's rates, as a completed request's is, also when an earlier request
  of the chain fell back to another model: a chain with a fallback is
  priced from its per-request served-usage breakdown, and the converted
  request's usage joins that breakdown rather than only the total.
- **Google.** The converted-error branch gives the output the usage of
  every leg that completed, in every attempt of the malformed-function-call
  loop (the chain's total, not the completed attempts' total) (decision:
  Ransom, 2026-11-17), and the failing leg's own usage where Google's
  stream code holds it (rule 5). A leg cut off mid-stream and resumed by the
  SDK adds its usage when it reported some, as today. A leg can stream
  partial output and then fail with an error the branch converts, so the
  converted output is a rejection only when no leg of the call, the failing
  leg included, produced output or usage (rule 3). The converted output
  keeps the call's original input-context size, the head request's, as a
  completed chain's output does, when the head reported usage (rule 5).
- **LiteLLM proxy.** The final output carries the discarded attempts'
  usage, as today, whatever that output is. A final rejection keeps its
  label only when no earlier attempt produced output or usage
  ("Rejections").

This replaces the carried-over decision to check each request before it is
summed (2026-11-17), which guarded against an unreported request hidden in
a metered total. The cases it rested on have closed: a successful
Anthropic message carries usage, and a converted Anthropic error carries
its own usage once `message_start` has arrived (before it, the error is a
rejection); and a Google leg cut off mid-stream was exempted from the
check (decision: Ransom, 2026-11-30). What remains is one class, stated
under "What a cost limit still does not see". Checking the total keeps
cost-limit state out of providers and leaves one place that enforces the
rule.

### Where the check runs

- **Generation.** In the retried inner generation of `Model._generate()`,
  after the provider returns an output and before it is completed into the
  `ModelEvent` as a success. A call that fails the check completes its
  attempt's `ModelEvent` with the error and the `ModelCall` the model layer
  holds: for this check, the provider's request and its response without
  usage. It records no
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
> for OpenAI-compatible providers and SageMaker) where the provider accepts
> it, or see the cost limit documentation for providers that do not.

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
compaction, which is metered, but it tries native compaction again on every
compaction pass, and one trigger can run several passes while the result
stays above the threshold. An unmetered native compaction therefore costs
one native call per pass, bounded by the passes a trigger allows.

### Provider settlements

The rules settle every provider; the table says which part of them each
provider's code carries and which implementation step does it. Every
provider is also subject to the check itself (step 6).

| Provider | What it carries | Step |
|---|---|---|
| OpenAI (Chat Completions, Responses, background, batch) | The rejection label where `generate()` catches the error. A terminal Responses error carries its response's usage. A Chat Completions stream keeps the last usage it reported, across later usage-less chunks and on a converted stream error | 2 |
| OpenAI-compatible and its subclasses | The label and Chat Completions usage through the shared `generate()` and stream helper, including errors converted in a subclass's own handler | 2 |
| LiteLLM proxy | As OpenAI-compatible; its malformed-function-call loop sums every attempt's usage and keeps the label only when no attempt produced output or usage | 2 |
| Anthropic | The label where `generate()` catches the error, across its three conversion sites. A stream error carries the usage the stream reported; `chain.report()` adds the converted request's usage to the chain's total, priced at its serving model's rates | 3 |
| Google | The label, judged over the whole call, the failing leg included. The converted output carries the chain's total and the failing leg's usage where the stream code holds it, and the call's original input-context size when the head was measured | 4 |
| Grok | The label and held usage, as below; the last reported stream usage instead of the accumulator's last chunk | 5 |
| Groq, Bedrock, Mistral, Azure AI | The label where `generate()` catches the error, and held usage, as below | 5 |
| SageMaker, and any provider that converts no errors | Nothing; the check alone | 6 |

A provider with its own stream accumulator (Groq, and Bedrock and Grok
where they hold counts) carries the usage that accumulator holds to an
output it converts from a later stream error, as well as labelling it
(rule 5). Labelling alone would fail such a call under a cost limit
despite the usage it reported.

Safety blocks and context overflows follow the rules whatever the
provider: one that arrives before any output or usage is a rejection, and
one after output is metered by the usage its request reported before it
(rule 5), failing the call when there is none. Anthropic's streamed
"content filtering" block arrives after `message_start`, so it carries the
stream's usage and is metered.

A stream that ends without reported usage fails under a cost limit like
any other unreported call: a Chat Completions stream whose server ignores
`include_usage`, a Responses stream whose terminal response carries none,
or a provider that fabricates zeros or requests no usage. Each provider's
documentation gives its opt-out ([Model Providers](../docs/providers.qmd)),
including, for a provider that takes no streaming argument, how to avoid
streaming; step 6 adds that guidance where it is missing.
Azure AI's usage opt-in is the pass-through `stream_options`, which goes on
every request, so it is documented as a pair: `-M streaming=true` with
`-M stream_options='{"include_usage": true}'`.

### What a cost limit still does not see

Unchanged from the limit-handling design: failed attempts, calls cancelled
in flight, and requests a provider's SDK retried inside one call. New
here, and stated so users can judge them:

- A rejection is trusted as unbilled. A provider may bill some: Anthropic's
  non-streamed 400 says "Output blocked by content filtering policy",
  which suggests output was produced before it was blocked.
- Usage a provider reports before a stream error is the provider's count
  at that point; output produced after it is not counted.
- In a call that sends several requests, a request that reports no usage
  goes uncounted when the others reported some: the call's total is
  metered, so the call passes. Examples are a LiteLLM proxy Gemini call
  whose malformed-function-call retries were metered and whose final
  attempt ends in a stream-body error after output, with no usage; a Google
  leg cut off mid-stream before it reported usage and resumed by the SDK;
  and a final Google leg that streams partial output without usage and
  then ends in a converted error after metered legs.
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

**Check each request before it is summed.** The carried-over decision as
first written (decision: Ransom, 2026-11-17): each multi-request provider
would run the check where it adds a request, failing the call at the first
unreported request before later ones are sent. It puts cost-limit state in
three providers, records a provider-raised failure without the provider's
responses, and needs rules of its own for a cut-off Google leg and for the
converted Anthropic request. With the usage those providers now carry
(rule 5) it would catch only the class of requests under "What a cost
limit still does not see", so the call's total is checked instead
(decision: Ransom, 2026-11-30).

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
context overflow or policy block that arrives first in a stream would fail
the sample, so ReAct's overflow recovery would not work for it, and cyber
evals that stream would fail on blocks that a non-streamed call survives. The decision was widened instead (decision: Ransom,
2026-11-30).

**Refuse streamed calls before dispatch.** A provider cannot tell before
sending whether a server will report usage for a stream.

**Send `stream_options` from Azure AI.** A deployment that rejects
unknown pass-through parameters would then fail every streamed call, with
or without a cost limit, so the user opts in instead.

**Stop Azure AI's auto-streaming under a cost limit.** In auto mode Azure
AI could decline to stream a call under a cost limit, so a call that asks
for chunks only for a live view or stall detection is not failed. It would
be the only provider whose request depends on cost-limit state, and it
would silently stop `stream_idle_timeout` from applying to those calls. A
usage-less Azure AI stream fails like Mistral's and SageMaker's instead,
and the error names the flag that turns streaming off (decision: Ransom,
2026-11-30).

## Compatibility and migration

No migration is required for calls outside a cost limit, for suspended
calls, or for providers and servers that report usage.

Users who run under a cost limit:

- A call whose response has no reported usage now fails the sample with
  `UnmeteredCallError`, where it was charged nothing: a stream that ends
  without usage, including streams a provider starts by default when no
  caller asked for chunks; any response with all-zero usage; a streamed
  policy block after output when the stream reported no usage before it;
  an extension provider that returns usage-less output, its converted
  errors included. The message says how to turn streaming off.
- A multi-request call passes when its total is metered, even if one of
  its requests reported no usage ("What a cost limit still does not see").
  It is exempt as a rejection only when none of its requests produced
  output or usage, so a call with an earlier request that produced output
  without usage and a rejected final request (a LiteLLM proxy Gemini
  malformed-function retry, for example) now fails the sample, and ReAct's
  overflow recovery does not run for it.
- Converted errors delivered in a stream before any output or usage are
  rejections, as status responses are, so ReAct's overflow recovery and
  refusal handling work for them under a cost limit.
- Native compaction that returns no usage fails instead of being uncharged.
- Tests that give `mockllm` outputs explicit zero usage under a cost limit
  now fail; outputs without usage still get `mockllm`'s default usage.

Everyone (with or without a cost limit):

- Usage that providers drop today reaches the output (rule 5 and the
  "Provider settlements" table), so sample and eval usage, token limits and
  cost increase by usage that was billed but dropped. Google's converted
  output keeps the call's original input-context size when its first leg
  reported usage.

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

Enforcement lands last. Steps 1 to 5 prepare the providers (labels and
recovered usage) while no call is checked, so no converted rejection fails
before its provider labels it. Recovered usage can already change at those
heads.

1. **Scaffolding.** `src/inspect_ai/util/_limit.py`: the under-a-cost-limit
   test shared with the unpriced-model refusal, the reported-usage test
   (rule 2), and the check that raises `UnmeteredCallError` with the second
   message, called from nowhere yet. `src/inspect_ai/model/_model_output.py`:
   the in-memory rejection label on `ModelOutput`, which leaves cache
   eligibility unchanged (`src/inspect_ai/model/_cache.py`).
2. **OpenAI family.** `src/inspect_ai/model/_providers/openai_completions.py`,
   `openai_responses.py`, `openai_compatible.py`, `src/inspect_ai/model/_openai.py`:
   the rejection label where each `generate()` catches an error, which
   covers every OpenAI-compatible subclass that inherits it; terminal
   response usage on
   the converted output; and the shared Chat Completions stream helper
   keeping the last reported usage across later usage-less chunks and on
   converted stream errors. `litellm_proxy.py`: the label kept on the final
   output only when no attempt of the malformed-function-call loop produced
   output or usage.
3. **Anthropic.** `src/inspect_ai/model/_providers/anthropic.py`: the
   rejection label where `AnthropicAPI.generate()` catches an error, which
   covers its three conversion sites (the 413 output it builds directly
   among them) and normalized stream errors; on converted stream
   errors the usage a successful stream would report from the events
   received so far; and `chain.report()` adding the converted request's
   usage to the chain's total instead of replacing it, attributed to its
   serving model in the chain's served-usage breakdown when the chain fell
   back. A converted error after a request of the chain that returned a
   message is not labelled.
4. **Google.** `src/inspect_ai/model/_providers/google.py`: the
   converted-error branch uses the chain's total plus the failing leg's
   usage where the stream code holds it, keeps the call's original
   input-context size when the head reported usage, and labels a converted
   `ClientError` a rejection only when no leg of the call, the failing leg
   included, produced output or usage.
5. **Other providers.** `grok.py`: the last reported stream usage. In
   `grok.py`, `groq.py`, `bedrock.py`, `mistral.py`,
   `mistral_conversation.py` and `azureai.py`: the rejection label where
   each `generate()` catches an error, and the usage a provider's own
   stream accumulator holds carried to an output converted from a later
   stream error.
6. **Enforcement.** `src/inspect_ai/model/_model.py`: the check in
   `Model._generate()` (provider outputs only; sidecar-produced outputs and
   cache hits exempt) and in `Model.compact()`. `docs/setting-limits.qmd`
   and `docs/_cost_limits.md`: a cost limit requires reported usage, which
   responses are exempt, and that a stream ending without usage fails,
   pointing to each provider's documentation for turning streaming off and
   to Azure AI's `-M streaming=true` with
   `-M stream_options='{"include_usage": true}'` for deployments that
   honour it. `docs/providers.qmd`: wherever a provider that can stream has
   no guidance on turning streaming off or avoiding it, add it; this
   includes providers whose constructors take no `stream` argument, where
   the guidance is how to avoid streaming instead of a flag.

## Not this design

- Validating prices, converted usage and token formulas
  (UKGovernmentBEIS/inspect_ai#6846). Rule 2 only tells reported usage from
  unreported; a negative or NaN count is that change's concern.
- Calls without usage under a token limit. They are equally invisible to a
  token limit; requiring usage there would be a separate decision.
- Charging the metered requests of a failed attempt. They stay uncharged
  with every other failed attempt.
- A public way for extension providers to label rejections. Until one
  exists, an extension provider's converted errors are checked like
  replies.
- Mistral's and SageMaker's fabricated zero usage for streams without a
  usage chunk could be `None`. Rule 2 treats both alike, so only the logged
  usage differs.
- Recording the requests of a multi-request call separately in the log
  (each Anthropic or Google request's usage), which the check does not
  need.
