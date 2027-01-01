# Calls that report no usage under a cost limit

## Overview

A cost limit can only count the usage a provider reports. Under a cost
limit, a model call whose provider reply carries no usage, or usage of zero,
fails: the reply is not returned, and the sample fails with
`UnmeteredCallError`, the error the
[limit-handling design](limit-handling.md#unpriced-models) uses to refuse
unpriced models, unless a sentinel sidecar replaces the error with a
refusal of its own. The check does not run outside a cost limit or while cost
is suspended (approval, review, sentinel monitors).

One kind of reply is exempt: a *rejection*, an error the provider delivered
before producing anything, such as "context too long" or a content-policy
block, whether as an HTTP status or as the first thing in a stream.
Providers turn these into a `model_length` or `content_filter` output so
that agents can recover from them, and they label a rejection where they
receive the error. The check runs in one place, the model layer, on the
usage of the whole call: when a provider sums several requests into one call
(continuations, retries of a malformed function call), their total is
checked. Usage a provider reported before an error is carried to the
converted output and priced like a completed request's usage. A
stream that ends without usage fails under a cost limit like any other
unreported call, and the error says how to turn streaming off.

User documentation: [Usage Reporting](../docs/setting-limits.qmd#cost-limit-usage)
in Setting Limits, and each provider's section of
[Model Providers](../docs/providers.qmd) for turning streaming off.

## Why

`cost_limit()` is the bound users and runtimes such as inspect_swarm rely
on to cap spend per sample or per agent, and it is computed from the usage
on each model output. A reply without usage would record nothing, and a
reply whose usage is all zeros would record a charge of zero; either way the
call would leave the limit where it was, and an agent could keep calling
without bound. This happens on ordinary paths, not only on broken servers:

- Some streams end without usage: the server does not send it (an
  OpenAI-compatible server that ignores `include_usage`, an Azure AI
  deployment, which Inspect does not ask), or the provider fills in zeros
  when no usage chunk arrives (Mistral, SageMaker).
- Providers turn errors into outputs. Some of those errors are rejections
  that cost nothing; others arrive mid-stream, after the model has produced
  output the provider bills.
- SDK stream accumulators can overwrite reported usage with a later chunk's
  (`None` from a Chat Completions chunk, proto3 zeros from Grok).

## How it works

### The rules

1. **A call under a cost limit must be metered.** A call is *under a cost
   limit* when cost is not suspended and an active cost node has a limit
   (`under_cost_limit()` in `src/inspect_ai/util/_limit.py`, shared with
   the unpriced-model refusal). Under a cost limit, a generation or native
   compaction whose provider reply has no reported usage fails with
   `UnmeteredCallError`, unless the reply is a rejection.
2. **Reported usage.** Usage is *reported* when it is present and at least
   one of its input, output, total, cache-read or cache-write counts is
   above zero (`usage_reported()`). `None` and all-zero usage are
   unreported. The cache fields count, so a reply served entirely from a
   provider's prompt cache is reported; `reasoning_tokens` (part of output)
   and `total_cost` (computed by Inspect) are not read.
3. **Rejections are exempt.** A *rejection* is an output a provider
   converts from an error when Inspect received no output and no usage from
   the call before the error. A rejection's usage, if it has any, is still
   charged.
4. **The call's total is checked.** A provider that sums several requests
   into one call returns their total, and only that total is checked, in
   the model layer like any other call. Providers read no cost-limit state:
   they label rejections and carry usage, with or without a cost limit.
5. **Reported usage reaches the output.** A converted error carries the
   usage its own request reported before the error, wherever the provider's
   code holds it, and, in a provider that sums requests, the usage of every
   earlier request. That usage is priced as a completed request's is: at
   the rates of the model that served it, with the usual fallback to the
   called model's rates when a serving model has no cost data
   ([Model Cost](../docs/setting-limits.qmd#model-cost)).
6. **No mark.** A failed check marks nothing on the limit. The next call is
   dispatched and checked like any other.

`check_usage_reported()` in `src/inspect_ai/util/_limit.py` applies rules
1 to 3; its tests are in `tests/util/test_limit_cost.py`.

### Rejections

*Received output* means any output the request delivered: a delta or chunk
of text, reasoning or tool-call arguments, or an output item or content
block announced in the stream, even one with no text yet. Events that only
describe the request or announce the message, with no content and no usage,
are not output (OpenAI Responses' `response.created` and
`response.in_progress`, a Chat Completions first chunk that carries only
the assistant role, Anthropic's `message_start` apart from its usage,
Bedrock's `messageStart`). How the error arrived does not matter:

- An error raised from an HTTP or gRPC status response, before any body, is
  a rejection, as is a request inside an OpenAI batch whose result is a
  status error.
- An error delivered in a stream before any output or usage is a
  rejection, such as a mid-stream context overflow that comes first.
- A terminal OpenAI Responses error is a rejection only when neither its
  response nor anything earlier in the stream carried output or usage; a
  terminal response with usage is metered by it.
- An error after output or usage is not a rejection. Under a cost limit it
  passes only if it carries reported usage.

Each provider applies this test once, where its `generate()` catches the
error, from what its own request or stream code has seen. The conversion
handlers (`handle_bad_request()`, `handle_stream_error()` and their
overrides in OpenAI-compatible subclasses) receive only the exception and
do not label, so a subclass that builds its own `model_length` output is
labelled where the shared `generate()` catches the error.

The exemption belongs to the call. A provider that sends several requests
for one call keeps the label on the output it returns only when no request
of the call produced output or usage. A rejection after metered requests
passes on their usage. A rejection after a request that produced output
without usage (a malformed function call the LiteLLM proxy discarded, for
example) leaves the call unreported, so under a cost limit it fails:
otherwise repeated calls of that shape would spend without advancing the
limit.

The label lives on `ModelOutput` (`src/inspect_ai/model/_model_output.py`)
in memory only, and only Inspect's own providers set it. It is not
serialized, so it is not in the log schema, the viewer or the cache key. A
labelled rejection is cached as an unlabelled one is
(`src/inspect_ai/model/_cache.py`), and a cache hit carries no label, which
the check does not need. Pickles of `ModelOutput` made before the label
existed still load. Tests: `tests/model/test_model_output.py`,
`tests/model/test_cache.py`.

### Provider settlements

Every provider that converts errors labels rejections and carries the usage
it holds, as the rules require. Each row is what that provider's code
carries; its tests are in the matching file under `tests/model/providers/`.

| Provider | What it carries |
|---|---|
| OpenAI Chat Completions and every OpenAI-compatible provider | `ChatCompletionStreamReceipt` in `src/inspect_ai/model/_openai.py` records what the stream delivered: whether any chunk carried output, the last non-zero usage reported (kept across later usage-less or intermediate zero-usage chunks) and the serving model. The shared `generate()` settles a converted error from it through `settle_converted_error()`, so subclasses that convert in their own handlers are covered. A provider that strips content from chunks before the final accumulation records them first (`record_chat_completion_chunks()`) |
| OpenAI Responses (streaming, background, batch) | `_StreamState` in `openai_responses.py`: a converted error carries the usage of the request's last `Response`, with that response's model, and is a rejection only when neither the stream nor that response carried output or usage |
| LiteLLM proxy | As OpenAI-compatible; its malformed-function-call loop sums every attempt's usage into the final output and clears the label when a discarded attempt delivered a choice or reported usage |
| Anthropic | `_ContinuationChain` in `anthropic.py`: a converted error from any of `generate()`'s conversion sites carries the usage the failing stream reported so far plus every earlier request's, attributed per serving model (`metadata["served_usage"]`) so a chain that fell back is priced per serving model as a completed chain is, and is a rejection only when no request of the chain produced anything |
| Google | `_ContinuationChain` in `google.py`: a converted `ClientError` carries the usage of every leg of every malformed-function-call attempt, the failing streamed leg's last report included, keeps the call's original input-context size, and is a rejection only when no leg delivered output or usage |
| Grok | The last usage a stream reported, rather than the SDK accumulator's last chunk; a converted error carries it |
| Groq, Bedrock | The usage their own stream accumulators hold, carried to an output converted from a later stream error |
| Mistral, Mistral conversations | Errors are converted only from a status response, so a converted output is always a rejection; stream errors are not converted |
| Azure AI | An output converted from an error status response is a rejection; one converted from an error that broke off a response body carries no label; stream errors are not converted |
| SageMaker, and any provider that converts no errors | Nothing; the check alone |

Recovering a chain's usage keeps the call's original input-context size
when the first request reported usage. When it did not (a first Google leg
cut off before reporting usage and resumed by the SDK), the size stays
unset and the model layer derives it from the summed usage, as it does when
such a chain succeeds: an overestimate, which can only make compaction
trigger early (decision: Ransom, 2026-12-01).

Two Chat Completions stream shapes are refused, with or without a cost
limit: a completed stream that reports usage and ends on zero usage without
a subsequent non-zero usage (a converted mid-stream error after a zero-usage
chunk still settles with the prior non-zero usage), and a stream that
reports cache writes before an error in a form the conversion cannot count.
Each fails the call with an error that names the model
(`ChatCompletionStreamReceipt` in `src/inspect_ai/model/_openai.py`).

### Where the check runs

- **Generation.** In `Model._generate()` in `src/inspect_ai/model/_model.py`,
  after the provider returns and before the output is completed into the
  `ModelEvent` as a success. A call that fails the check completes its
  attempt's `ModelEvent` with the error and the provider's `ModelCall`,
  drops any partial streamed output from the event, records no usage and no
  turn, reaches no usage hook or telemetry, is not cached and is not
  returned. This holds for every caller of `Model.generate()`: agents,
  scorers, bridged requests (in-process and sandbox), and calls made inside
  tools.
- **Native compaction.** In `Model.compact()`, after the provider returns.
  Compaction has no rejections: a provider that cannot compact raises.
- **Not checked.** A cache hit (nothing was dispatched); calls with cost
  suspended; and an output a sentinel sidecar produces in place of a
  provider reply, either when the sidecar answers the request with its
  refusal (`refused_output()`, from `Model._generate()`) or in place of an
  error that ended a sent call (`refusal_after_error()`, from
  `Model._generate_prepared()`; both in
  `src/inspect_ai/_sentinel/_sidecar/_act.py`), whose billed usage is
  charged when the sidecar reports it and otherwise nothing. The reply a
  provider returns to a paused call that the sidecar resends is a provider
  reply and is checked.
- **Order.** The check runs before usage is recorded, so a call that would
  also have crossed a token limit fails with `UnmeteredCallError`: an
  unreported call has nothing to record into the token tree.

### The error

`UnmeteredCallError` is the private `PrerequisiteError` subclass in
`src/inspect_ai/util/_limit.py` that the unpriced-model refusal also
raises. Its message for an unreported reply (`check_usage_reported()`)
names the model, says its cost is unknown, and ends with fixed guidance on
turning streaming off, which
[Usage Reporting](../docs/setting-limits.qmd#cost-limit-usage) gives in
full. It never quotes the provider's response.

Its routes are the limit-handling design's: `Model.should_retry()` never
retries it, it fails the sample as a sample error when it reaches the
runner (a sample configured with `retry_on_error` is retried, as for any
sample error), and a bridged generation that raises it fails the sample. It
is not a `LimitExceededError`, so no limit owner catches it.

Unlike the unpriced-model refusal, it is raised after the request was sent,
so a generation through a sentinel sidecar meets it as it meets any
provider error that ends a sent call, and the sidecar's outcome stands:

- If the sidecar cannot say what it decided, its `SidecarNotJudgedError`
  replaces the error (with `UnmeteredCallError` as its cause) and fails the
  sample.
- If the sidecar refused a native call and withheld a turn, its refusal
  output (`refusal_after_error()`) replaces the error and the agent
  continues; that output is not checked ("Where the check runs"), so when
  the sidecar reports no billed usage the call goes on unmetered.
- For a bridged call, a sidecar rejection leaves the error standing.

Native compaction does not pass through the sidecar's recovery, so its
`UnmeteredCallError` always stands. Tests: `tests/util/test_limit_cost.py`,
`tests/sentinel/test_sentinel_sidecar.py`,
`tests/sentinel/test_sentinel_sidecar_review.py`.

## Guarantees and limits

- **Under a cost limit, every provider reply is metered or a labelled
  rejection.** This covers generations and native compaction from every
  provider in this repository; an extension provider's converted errors
  carry no label and are checked like replies, so one without usage fails
  with `UnmeteredCallError` rather than passing unmetered. One route lets
  an unmetered native call continue: a sentinel sidecar that refused the
  call can replace the error with its own refusal output ("The error"),
  which is charged only the billed usage the sidecar reports.
- **Recovery from rejections keeps working.** ReAct's overflow recovery and
  refusal handling see the same `model_length` and `content_filter` outputs
  under a cost limit as without one, for rejections delivered as a status
  or first in a stream.
- **Converted errors keep their usage**, with or without a cost limit, and
  are priced as completed requests are (rule 5), including the fallback to
  the called model's rates when a serving model has no cost data. The
  pre-dispatch refusal of unpriced models checks only the called model.
- **Not seen by a cost limit**, as in the limit-handling design: failed
  attempts, calls cancelled in flight, and requests a provider's SDK
  retried inside one call.
- **A rejection is trusted as unbilled.** A provider may bill some:
  Anthropic's non-streamed 400 "Output blocked by content filtering policy"
  suggests output was produced before it was blocked.
- **Usage reported before a stream error is the provider's count at that
  point**; output produced after it is not counted.
- **A multi-request call passes on its total.** A request that reports no
  usage goes uncounted when the call's other requests reported some: a
  LiteLLM proxy Gemini call whose malformed-function-call retries were
  metered and whose final attempt ends in a stream-body error after output
  without usage; a Google leg cut off mid-stream before it reported usage
  and resumed by the SDK; a final Google leg that streams partial output
  without usage and then ends in a converted error after metered legs.
- **Each swallowed `UnmeteredCallError` is one unmetered call.** Handlers
  that catch every exception between a model call and its owner (listed in
  [limit-handling.md](limit-handling.md#not-this-design)) swallow it as
  they swallow other errors, and, unlike an unpriced-model refusal, the call
  was made and may be billed. `CompactionAuto` falls back from native to
  summary compaction, which is metered, but retries native compaction on
  every pass, so an unmetered native compaction costs one native call per
  pass, bounded by the passes a trigger allows.
- **Token limits do not require usage.** A call without usage is also
  invisible to a token limit; only a cost limit requires it. Token limits
  do count the usage providers now carry to converted errors.
- **A model whose cost data is zero must still report usage.** No provider
  here returns usage-less output for a model likely to be priced at zero
  under a cost limit, and the error says what is missing.

## Decisions

- **Fail, without a mark.** A reply whose usage is missing or totals zero
  (cache fields included) fails its call with a non-retryable
  `UnmeteredCallError`, and nothing is marked on the limit (decision:
  Ransom, 2026-11-17).
- **Only labelled rejections are exempt**, classified where the error
  originates, so ReAct's overflow recovery keeps working (decision: Ransom,
  2026-11-17). An error delivered in a stream, or as a terminal response,
  before any output or usage is a rejection too, and a multi-request call
  is a rejection only when none of its requests produced output or usage
  (decision: Ransom, 2026-11-30).
- **Check the call's total**, in the model layer, rather than each request
  before it is summed (decision: Ransom, 2026-11-30).
- **Google's converted error carries the usage of every completed leg**
  (decision: Ransom, 2026-11-17), and keeps the derived input-context size
  when the head leg reported none (decision: Ransom, 2026-12-01).
- **Azure AI's streaming does not depend on the cost limit.** A usage-less
  Azure AI stream fails like Mistral's and SageMaker's, and the error names
  the flag that turns streaming off (decision: Ransom, 2026-11-30).

## Alternatives considered

- **Estimate unreported usage** with local token counting. It keeps samples
  running but misses output, usually the expensive part for reasoning
  models (decision: Ransom, 2026-11-17: fail instead).
- **Mark the cost limit after an unmetered call**, so later calls are
  refused and a handler that swallows the error gains nothing. It needs a
  mark every check honours (decision: Ransom, 2026-11-17: no mark).
- **Check each request before it is summed.** It puts cost-limit state in
  three providers, records a provider-raised failure without the provider's
  responses, and, once providers carry every request's usage, catches only
  the multi-request class listed under "Guarantees and limits".
- **A serialized field for the label.** It would let extension providers
  label rejections and put the label in the log, at the cost of a log
  schema and viewer-type change no reader needs: the `ModelCall`'s error
  already records what the provider returned.
- **Exempt every converted `model_length` or `content_filter` output.** A
  block delivered after output would then be unmetered, without bound for
  an agent that keeps calling.
- **Classify only status responses as rejections.** No stream bookkeeping,
  but a context overflow or policy block that arrives first in a stream
  would fail the sample, and overflow recovery would not work for it.
- **Refuse streamed calls before dispatch.** A provider cannot tell before
  sending whether a server will report usage for a stream.
- **Send `stream_options` from Azure AI.** A deployment that rejects
  unknown pass-through parameters would then fail every streamed call, so
  the user opts in instead
  ([Usage Reporting](../docs/setting-limits.qmd#cost-limit-usage)).
- **Stop Azure AI's auto-streaming under a cost limit.** It would be the
  only provider whose request depends on cost-limit state, and it would
  silently stop `stream_idle_timeout` from applying to those calls.

## Compatibility

The requirement for reported usage applies only under a cost limit, so it
changes nothing for calls outside one, for suspended calls, or for
providers and servers that report usage. Under a cost limit:

- A call whose reply has no reported usage fails the sample with
  `UnmeteredCallError`: a stream that ends without usage (including streams
  a provider starts by default), any reply with all-zero usage, a streamed
  policy block after output when the stream reported no usage before it,
  and an extension provider's usage-less output, its converted errors
  included. Native compaction that returns no usage fails the same way. A
  native call that a sentinel sidecar refused goes on with the sidecar's
  refusal output instead ("The error").
- A multi-request call with an earlier request that produced output without
  usage and a rejected final request (a LiteLLM proxy Gemini
  malformed-function retry, for example) fails the sample, and ReAct's
  overflow recovery does not run for it.
- Tests that give `mockllm` outputs explicit zero usage under a cost limit
  fail; outputs without usage still get `mockllm`'s default usage
  (`_ensure_default_usage()`).

With or without a cost limit:

- Usage that providers reported before a converted error reaches the
  output, so sample and eval usage, token limits and cost include it.
- A completed Chat Completions stream that reports usage and ends on zero
  usage without a subsequent non-zero usage, or a stream that reports
  cache writes before an error in a form the conversion cannot count, fails
  the call ("Provider settlements").

Stored data and public API: no log, schema, viewer-type or cache-format
change; the rejection label is not serialized, and the `ModelEvent` of a
failed check looks like any other failed attempt (an error and the
`ModelCall`). `UnmeteredCallError` stays private. inspect_swarm's caps are
cost limits, so a member's unmetered call fails its sample; its ledger's
`no_usage` count keeps counting completed calls without usage (rejections,
and calls outside a cost limit).

## Security

Untrusted input reaches the check from provider responses: usage counts,
stream events, error bodies and their status codes. A user-configured
server (an OpenAI-compatible endpoint, a LiteLLM proxy) is the user's own
choice of provider; the check does not defend against a server that lies
about usage (see "Not this design").

- A server cannot make Inspect treat a reply as a rejection by its content:
  the label comes from whether Inspect's own code received output or usage
  from the request before the error, not from response text.
- The error message names the model and is otherwise fixed text; it never
  quotes the provider's response.
- The only new state is the in-memory label on an output; nothing new is
  written to the log or the cache.

## Not this design

- Validating prices, converted usage and token formulas
  (UKGovernmentBEIS/inspect_ai#6846). Rule 2 only tells reported usage from
  unreported; a negative or NaN count is that change's concern.
- Calls without usage under a token limit. Requiring usage there would be a
  separate decision.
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
