# Converting Logs to EEE and ATIF

Status: proposal (user-facing shape only; implementation details TBD)

Inspect converts eval logs to two other formats, first from a finished log
(phase 1) and then at the end of each task during a run (phase 2):

- `eee`: [Every Eval Ever](https://github.com/evaleval/every_eval_ever) (EEE),
  the EvalEval coalition's shared schema for evaluation results, published to
  HuggingFace.
- `atif`: the [Agent Trajectory Interchange Format](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
  (ATIF, from Harbor), one agent trajectory per sample and epoch. ATIF adds
  what EEE's 0.3.0 instance rows don't carry: per-call metrics, tool
  definitions and subagents. EEE's open PR
  [evaleval/every_eval_ever#374](https://github.com/evaleval/every_eval_ever/pull/374)
  proposes ATIF as the trace format for EEE 0.4.0 (unmerged as of 2026-12-11).

The primary log stays the record of truth. Converted files are derived from
it, are lossy, and are never read back by Inspect (retry, resume and the
viewer use only the primary log).

## Scope

- **Phase 1, after the fact:** `write_eee()`, `write_atif()`, `inspect log
  convert --to eee|atif` and `convert_eval_logs(to=...)`. A log file goes in;
  files go to an output directory the user names. Nothing changes in
  `eval()`, the log schema or the files beside logs.
- **Phase 2, during a run:** `eval()`, `eval_set()` and `eval_retry()` take
  `log_convert` and `log_convert_dir`, and run the phase 1 converters on each
  task's log when the task ends (see [Phase 2](#phase-2-converting-during-a-run)).
  The mapping, the layout and the rules are phase 1's.

A registry for third-party formats is out of scope (see
[Phase 2](#phase-2-converting-during-a-run)).

## Why

- EEE adoption: users can produce EEE records from Inspect itself instead of
  finding and running a separate converter.
- Correctness: the converter currently lives in the EEE repo and reads
  Inspect's scores, reductions and model names from outside. Owning it in
  Inspect keeps it in step with log changes.
- Dependencies: the `every-eval-ever` package requires Python 3.12+ and pulls in
  pandas, duckdb, matplotlib and others, so Inspect cannot depend on it. Harbor
  also requires Python 3.12+. Inspect emits schema-conformant JSON itself.

## Converting logs

```bash
inspect log convert logs/ --to eee --output-dir eee-out \
  --eee-organization "Acme Labs" --eee-relationship third_party

inspect log convert logs/ --to atif --output-dir atif-out
```

`convert_eval_logs()` gains the same targets. EEE needs provenance, so its
target is an `EEEOptions`:

```python
def convert_eval_logs(
    path: str,
    to: Literal["eval", "json", "atif"] | EEEOptions,
    output_dir: str,
    overwrite: bool = False,
    resolve_attachments: bool | Literal["full", "core"] = False,
    stream: int | bool = False,
) -> None: ...
```

Rules for the `eee` and `atif` targets:

- **Options.** `resolve_attachments` and `stream` do not apply: attachments
  are always resolved in full, and samples are converted one at a time.
  Setting either raises.
- **Status.** EEE converts only a `success` log that has `results` and is not
  `invalidated`, since its aggregate needs the log's valid results. ATIF also
  converts `error` and `cancelled` logs: each trajectory stands alone. The
  writers raise on other logs; a directory conversion skips them with a
  warning naming each file.
- **Early-stopped logs.** Samples that early stopping did not run are not in
  the log, so they get no rows or trajectories.
- **Memory.** An `.eval` log is read one sample at a time: the EEE samples file
  is written and hashed as rows are produced. A `.json` log is read whole.
  The converter iterates the samples stored in the log, not `dataset.sample_ids`.
- **Paths.** Output goes only under `--output-dir`, a local path or an fsspec
  URL that Inspect can write. EEE writes every log into that one datastore root (see [Layout](#layout)).
  An S3 log or output URL whose key S3 would read as another key (a `#` or
  `?` in it, as `check_s3_location()` defines) raises. A `file://` log URI is
  decoded; one that names two existing files, decoded and as written (as
  `list_eval_logs()` names `run%20a.eval` beside `run a.eval`, or
  `a#b/run.eval` beside a directory `a`), raises and asks for the native path. This holds for the writers and for
  `convert_eval_logs()`.
- **Failures.** In a directory conversion the first log that fails raises,
  as `convert_eval_logs()` does today. A failed log's output may be
  incomplete or partly written.
- **Overwrite.** A file that exists raises unless `--overwrite` is given.
  With `--overwrite`, the converter replaces only the files
  it writes; it never deletes a file or directory. An EEE conversion that
  writes the aggregate only (`instances=False`, or no rows) raises when a
  samples file exists at its path, with or without `--overwrite`. A failed EEE conversion with `--overwrite` can
  leave a new aggregate beside the old samples file; the pair can then fail
  EEE's companion checks (row count, ids) until the log is converted again.
  Concurrent conversions of one eval are last writer wins for
  each file, so they can leave an aggregate and a samples file from different
  conversions; do not run them at once.
- **Source changes.** A conversion reads its log more than once (the header,
  then the samples), so replacing the log while it converts (for example an
  in-place rescore) can give an output that mixes the two versions. Convert a
  log that is not being rewritten.
- **Staleness.** An output is a snapshot of the log when it was converted:
  after `inspect log exclude`, re-scoring or other edits, convert again with
  `--overwrite`. ATIF files of samples that left the log, EEE files under an
  earlier uuid (see [EvalEval open questions](#evaleval-eee), 5) stay until
  the user removes them.

## The `eee` target

Exported from `inspect_ai.log`.

```python
EEEEvaluatorRelationship = Literal[
    "first_party", "third_party", "collaborative", "other"
]


class EEEOptions(BaseModel):
    organization_name: str
    """Who ran the evaluation. Required."""

    evaluator_relationship: EEEEvaluatorRelationship
    """Their relationship to the model developer. Required."""

    instances: bool = True
    """Write instance-level rows (`<uuid>_samples.jsonl`)."""

    model_developer: str | None = None
    """Developer of the evaluated model (e.g. "Anthropic"), for a flat name under
    a hosting or local provider (see Model identity)."""


class EEEFiles(NamedTuple):
    aggregate: str
    instances: str | None


def write_eee(
    log: str,
    output_dir: str,
    options: EEEOptions,
    overwrite: bool = False,
) -> EEEFiles:
    """Write Every Eval Ever files for a log file, in the EEE datastore layout."""
```

CLI: `--eee-organization` and `--eee-relationship` (both required with
`--to eee`), `--eee-model-developer` and `--eee-no-instances`. In a directory
conversion, `--eee-model-developer` applies to each log with no developer.

### Provenance

EEE requires two facts that are not in an Inspect log: who ran the evaluation,
and their relationship to the model developer. They come only from
`EEEOptions`. There is no default: EEE's current converter falls back to
`"unknown"` / `"third_party"`, which records a relationship nobody stated.

### Model identity

`model_info.id` is the model name without the provider prefix and any service
segment after it (`azure`, `bedrock`, `vertex`, the `openai-api/<service>`
segment, Fireworks' `accounts/<x>/models/` or `accounts/<x>/routers/`) when what remains has a `/`
(`together/meta-llama/Llama-3.3-70B` gives `meta-llama/Llama-3.3-70B`), else
the lowercased developer and that name (`openai/azure/gpt-4o` gives
`openai/gpt-4o`). `model_info.developer` is, for a provider that is the
model's developer (`openai`, `anthropic`, `google` and similar), taken from a
fixed provider-to-developer table; else, for a flat name, `model_developer`; else it is unset. A flat name with no
developer (for example `ollama/llama3:8b`) raises and asks for `--eee-model-developer`. The
datastore directory comes from `model_info.id` by EEE's own path rule
(`datastore_path_components`), which flattens extra `/` and replaces `:`.

### Layout

`write_eee()` writes the EEE datastore layout under `output_dir`:

```
eee-out/
  data/<collection>/<developer>/<model>/<uuid>.json
  data/<collection>/<developer>/<model>/<uuid>_samples.jsonl
```

`<collection>` is the task name without its package prefix, with each `/`
replaced by `_` (decided pending Eric's OK; see
[EvalEval open questions](#evaleval-eee), 1).

This is the only layout that gives a schema-valid aggregate with instance
rows: EEE requires `detailed_evaluation_results.file_path` to match
`data/<a>/<b>/<c>/<uuid4>_samples.jsonl`. `<uuid>` must be UUID4-shaped: it
is the first 16 bytes of the SHA-256 of the log's `eval_id`, with the UUID4
version and variant bits set, so converting one log again names the same files
(decided pending Eric's OK; see [EvalEval open questions](#evaleval-eee), 5).
`output_dir` is the root of a datastore checkout, ready to submit as a PR.

The aggregate is written first, with the samples file's path, sha256
checksum and row count, then the samples file. An aggregate
whose declared samples file is missing is an incomplete conversion.

EEE rejects a samples file with no rows. A log that gives no rows (no
samples, no usable scores or `instances=False`) gets the aggregate only: no
samples file and no `detailed_evaluation_results`, with a warning unless
`instances=False`.

### Field mapping

Every `metadata`, `additional_details` and tool-call argument value in EEE is
a string. Inspect values that are not strings are JSON-encoded. EEE files are
strict JSON: a metric whose value is NaN or infinite gives no result, with a
warning. Its uncertainty estimates then become their own results.

| EEE | From Inspect |
|---|---|
| `evaluation_id` | `<task>/<model id with / replaced by _>/<eval_id>`; `<task>` is the task name without its package prefix (`inspect_evals/gpqa` gives `gpqa`) |
| `retrieved_timestamp` | Conversion time, Unix seconds, as a string |
| `evaluation_timestamp` | Eval `created` |
| `source_metadata` | `EEEOptions`; `source_type: "evaluation_run"` |
| `eval_library` | `inspect_ai` and its version from the log; `eval_id` in `additional_details` |
| `model_info` | `name` is the Inspect model name; `id` and `developer` as in [Model identity](#model-identity); `additional_details` has `deployment_type` and `model_availability`, both `"unknown"` |
| `evaluation_results[]` | One per metric of each entry in `results.scores`, except the uncertainty metrics below. `evaluation_name` is the task name. `evaluation_result_id` is `<scorer>[/<key>][/<reducer>]/<metric>`: `<key>` is the entry name when it differs from the scorer (a dict-valued score), `<reducer>` is set when the entry has one. Duplicate ids raise |
| `score_details.uncertainty` | `stderr` (method `analytic`), else `bootstrap_stderr` (method `bootstrap`), as `standard_error`, and `std` as `standard_deviation`, of the entry's `accuracy` or `mean` result when that result is finite, each the first of its name. Other estimates (a second `stderr`, such as `stderr(cluster=...)`, or a `bootstrap_stderr` beside `stderr`) are their own results, as are all of them in an entry with neither |
| `evaluation_results[].source_data` | `source_type: "other"`; `dataset_name` is `eval.dataset.name`, else the task name; the dataset location in `additional_details` |
| `metric_config` | `metric_name` is the Inspect metric name. `lower_is_better` is required by EEE, but Inspect metrics carry no direction. It is `true` only when the metric that computes the value (inside `aggregate()` or `grouped()`) is `perplexity_per_token` or `perplexity_per_seq`, else `false` (decided pending Eric's OK; see [EvalEval open questions](#evaleval-eee), 3) |
| Instance row | One per sample, epoch and `results.scores` entry, under the entry's first result that covers all of its samples (an entry with no such result gives no rows): that epoch's own score for the entry's scorer, its transcript, and `metadata.epoch`. For a dict value, the row takes the key that the result's `aggregate()` metric records (alone, inside `grouped()` or around it), else the entry's key; a sample whose score lacks that key gets no row for the result, with a warning that names the result. Each row carries `schema_version`, the aggregate's `evaluation_id` and `model_info.id` (as `model_id`), the result's `evaluation_result_id` and `evaluation_name`, and the sample id as a string. Rows are per epoch and need not average to the aggregate |
| `evaluation.score` | The value as a float: `C`/`I`/`P`/`N`, a bool, a number, or a numeric string. Other values (dicts with no entry key, lists, NaN, other strings) give no row |
| `evaluation.is_correct` | `true` only for `C`, `True`, or the number 1 when an `accuracy` metric of the entry (alone or wrapped by `aggregate()` and `grouped()`, in either order) reads the row's field; else `false` |
| `interaction_type` | `agentic` when the sample has tool calls, `multi_turn` with more than one assistant message, else `single_turn` |
| `input` | `raw` is the sample input as text; `reference` is the target as a list; `choices` from the sample |
| `output`, `messages` | `single_turn`: `output.raw` is `[completion]` and `output.reasoning_trace` `[readable reasoning]`; `messages` is null. Otherwise `messages`, each with its `turn_idx` and `reasoning_trace`, and `output` is null. A tool message with no text gives its error message, as the model saw it. Reasoning text is chosen as for ATIF (see [Reasoning](#reasoning)) |
| `answer_attribution` | One entry when `Score.answer` is set and the transcript shows it: `source: "output.raw"` and `turn_idx` 0 for `single_turn`; else `source: "messages[<i>].content"` and `turn_idx` `<i>` for the last assistant message whose text contains the answer. `extracted_value` is `Score.answer`, `extraction_method` the scorer name, `is_terminal: true`. Else `[]` |
| `metadata` | Sample metadata and `epoch` |
| `error` | The sample's error message, for an errored sample that has a score |

Lost:

- Rows for scores that are not numeric or not finite, and for errored samples
  with no score. The count goes in
  `detailed_evaluation_results.additional_details["skipped_rows"]`.
- HuggingFace and URL dataset links as EEE source types (`source_type` is
  always `other`; the location is in `additional_details`).
- Generation config, sandbox, tools, token usage and timing (EEE fields left
  unset).
- Images and other media in messages (EEE message content is a string).
- Score explanations and metadata, events and store.
- The served model's identity: `model_info` publishes the requested model
  name, and an Azure deployment name can differ from the served model.

## The `atif` target

Exported from `inspect_ai.log`.

```python
def write_atif(
    log: str,
    output_dir: str,
    overwrite: bool = False,
) -> list[str]:
    """Write ATIF files for a log file. Returns the paths written."""
```

ATIF is a lossy analysis export: it suits analysis, viewing, SFT and RL
datasets. It cannot replay a conversation to a provider. Data that has no ATIF
field is dropped (see [Lost](#lost)); `extra` holds only join keys and status.

### Output files

```
atif-out/
  2026-12-10T10-00-00+00-00_swe_AbC123/
    <sample uuid>.json
    images/<sha256>.png
```

One directory per log, named from the log stem, with one file per sample and
epoch. On Windows, a stem with a drive (`D:run`, from a remote log name) and a
local output directory (a path, `file://` or `local://`) raise, since the join would place the directory on
that drive. Files are named by sample uuid, not sample id: ids can contain `/` or
other characters unsafe in paths, and a timestamp-shaped id could produce a
name that matches Inspect's log file rule. A sample without a uuid (logs
before Inspect 0.3.70), or whose uuid is not `[A-Za-z0-9_-]+`, raises. A
sample that gives no step (ATIF requires at least one) gets no file, with a
warning. Logs that have spans but no solvers span (before Inspect 0.3.100)
give no steps, so each of their samples gets that warning. The sample id and epoch are in the trajectory's root `extra`.

This follows ATIF's convention of a trajectory file with `images/` beside it.
Images held inline in the log are written there, named by content hash; an
image file this conversion already wrote is not written again. An
image URL with a JPEG, PNG, GIF or WebP extension is referenced by its URL.
Other media references (local paths, removed-data placeholders) are dropped:
the converter never reads a path or fetches a URL (see
[media authority](media-authority.md)).
Subagent trajectories are embedded in `subagent_trajectories`. A single JSONL
file was considered; it departs from ATIF's convention and would have to drop
or inline images.

### Mapping from Inspect

The mapping is defined over `timeline_build(sample.events)`, not raw
`ModelEvent`s. The timeline separates the agent's own model calls from scorer
calls (model-graded scorers), utility calls with a foreign prompt (summaries,
compaction) and branches. Scorer and utility calls give no steps, and
branches follow the rule below. The timeline keeps a bridged call that its agent marked as utility (`ModelEvent.utility`)
as an agent turn; the converter drops it too, unless it issued tool calls (as
the viewer does). A utility call that neither detects becomes an agent step.

The converter corrects the timeline in four ways:

- Steps follow the transcript. The timeline puts a solver's own events
  before the agents the solver chain runs, so with a critic agent between two
  `generate()` solvers the revision came before the critique.
- When the solvers hold a single agent, the timeline makes that agent the
  root and leaves out the events of the solver spans around it, such as a
  solver's own model calls before and after `run()`. The converter adds them
  back to the root, except the calls the timeline would mark utility (by
  their origin, or as a cache warmup), under the rule below.
- The converter keeps a call the timeline marks utility when its answer is in
  the sample's messages. The timeline takes a model call with `max_tokens=1`
  and a one-word prompt for a cache warmup, so this keeps a real one-token
  answer and still drops a warmup. It also keeps any other utility call whose
  answer the conversation holds.
- A branch (`timeline_branch()`) is read with the agent that holds it. Its
  turns are an alternative and give no steps when that agent has model calls
  outside branches that can give steps (not scorer calls, cache warmups,
  other utility calls or failed calls, so a retry in a branch after a failed
  call is the conversation). Otherwise the branch is the agent's conversation, as for
  a forked background deepagent subagent, which opens its span before the
  branch. An agent run inside a branch is a subagent like any other. The
  converter reads the spans of the log, because the timeline unrolls a
  branch inside a solver span into the agent.

| Inspect | ATIF |
|---|---|
| A system or user message, the first time its id is in a call's input | `source: "system"` / `"user"` step. A provider that takes no media in tool results moves each image or document to a user message with `tool_call_id` and leaves a placeholder (`tool_result_media_as_user_message()`). The converter puts the media back in place of the placeholders, so a tool result keeps them, and the user message gives a step only for the content the user wrote, which Bedrock can merge into it |
| `ModelEvent` in an agent span's `content` | `source: "agent"` step: `message`, `reasoning_content`, `reasoning_effort`, `tool_calls`, `model_name`, `metrics`. `model_name` is the requested model, except for a model the response names as serving the call: an Anthropic fallback (`output.fallback`), or `output.model` when the requested name is a route or a deployment (a Bedrock prompt router, OpenRouter, a Fireworks router, an Azure OpenAI, Azure AI or Anthropic Foundry deployment). It keeps the requested provider and service prefix |
| `ModelUsage` | `prompt_tokens` = input + cache read + cache write; `cached_tokens` = cache read; `completion_tokens` (includes reasoning tokens); `cost_usd`, except for a read from Inspect's model output cache (`ModelEvent.cache == "read"`), which made no provider call |
| Tool call ids | The id the agent received: `ModelEvent.agent_tool_call_ids` where the bridge set it, else the model's |
| `ToolEvent` results | `observation.results[]` on the step that issued the calls, with `source_call_id`. A result joins the latest open call with its call id. A failed call's content is its partial output (such as before a timeout), then its error message |
| A tool call with no `ToolEvent` (a bridged agent's own tools) | The `ChatMessageTool` with the call's id in the first later call's input (its text, then its error message); none if no later call has it |
| `ModelEvent.tools` | `agent.tool_definitions` (OpenAI function schema), by tool name; the last definition of a name wins |
| An agent span a tool started (`as_tool()`, `handoff()`) | A `subagent_trajectories` entry; the call's result is its `ToolEvent` result, with `subagent_trajectory_ref` when the `ToolEvent` names the span in `agent_span_id` (`as_tool()`). A handoff's `ToolEvent` names no span: its result is the transfer acknowledgment, with no reference, and nothing references the handoff's entry |
| An agent span no tool started | A `subagent_trajectories` entry, referenced from an `agent` step with `llm_call_count: 0`. A span that a `ToolEvent` names in `agent_span_id` counts as started by that tool, as for a forked deepagent subagent |
| `CompactionEvent` in the agent span | A `system` step (below) |
| Scores, sample id, epoch, eval id, error, limit | Root `extra` (ATIF has no score field). NaN and infinite values are written as `null` |
| Sample uuid | `session_id` and root `trajectory_id` (one sample and epoch is one agent run) |
| Span id, span name | `trajectory_id` and `agent.name` of a subagent |
| `eval.solver`, else the last `log.plan` step's solver other than `finish` (as `eval_plan_agent_name()`), else `inspect_ai` | Root `agent.name`; `agent.version` is Inspect's version |

A compaction that succeeded gives a `system` step whose `message` names the
strategy, with ATIF's `extra.context_management`: `type: "compaction"` for a
summary, `type: "pruning"` for an edit or trim. The later call is the next
agent call of the compaction's model role. When one exists, a
summary gets `boundary: "replace"` and an observation with that call's input,
one result per message with its role in `extra.role`, and those messages give
no other step; a trim gets `boundary: "truncate"`. An edit, and any
compaction with no later call, gives an informational step with no
`boundary`. A failed compaction gives no step.

ATIF is model- and provider-neutral in shape: model names are free-form,
messages are a string or `text` / `image` / `audio` parts, and `prompt_tokens`
always includes cached tokens. It leans on two conventions: tool definitions
use OpenAI's function-calling schema, and tool-call arguments must be a JSON
object (raw-string custom tools are wrapped as `{"input": "..."}`).

### Reasoning

Inspect keeps each thinking block as a `ContentReasoning` part. Where its
readable text is depends on the provider:

| Provider | `reasoning` | `summary` | `redacted` |
|---|---|---|---|
| Unencrypted thinking (DeepSeek-R1, Qwen, unsigned Gemini) | Readable text | Unset | `False` |
| Anthropic thinking, signed Gemini thinking | Signature | Readable text | `True` |
| OpenAI reasoning | Encrypted, or readable text when not encrypted | Readable summary, if any | `True` if encrypted |
| Anthropic `redacted_thinking` | Encrypted | Unset | `True` |

`reasoning_content` is one string per step: for each block in order, its
`reasoning` if it is not redacted and not empty, else its `summary` if set,
joined with a blank line. An OpenRouter block whose details failed to parse
holds the raw details JSON in `reasoning` and adds nothing. A block with no
readable text adds nothing, and a step with none has no `reasoning_content`.
Signatures and encrypted reasoning are not written. Inspect does not record
whether readable text is the full reasoning or a provider's summary
(Anthropic returns summarized thinking for current models), so
`reasoning_content` does not either.

`reasoning_effort` comes from the `ModelEvent`'s generate config.

### Lost

- Scorer calls, utility calls without tool calls (except those whose answer
  is in the sample's messages) and the turns a branch tried;
  sandbox, state, store and info events.
- The trajectory of an `as_tool()` agent that a solver's own model calls run,
  when that solver also runs the single agent the timeline makes the root.
  The tool call keeps its result.
- Attempts before a sample's last error retry (`sample.error_retries`).
- Cache-write tokens and reasoning tokens as separate counts; reasoning token
  budgets.
- Logprobs.
- Reasoning signatures and encrypted reasoning.
- Audio (ATIF 1.8 accepts it; not mapped yet), video, server-side tool use
  (`ContentToolUse`), documents and PDFs (`ContentDocument`), citations and
  provider data blocks (`ContentData`).
- Images other than JPEG, PNG, GIF and WebP, which ATIF does not accept, and
  images held only as a local path or a placeholder.
- Choices other than the first a model call generated: a step records the
  first, even when a bridge `response_filter` chose another or edited it.
- An input rewrite that no compaction explains (later steps do not show it),
  and, in logs before Inspect 0.3.290, where a message can change id between
  calls, steps repeated for those messages.

Known limits (EEE and ATIF): paths below a log's destination, and symlinks
under the output directory, are not checked for containment, and replacing
two files on a remote store is not atomic.

## Schema versions

The EEE and ATIF schema models are vendored in Inspect and private, as are the
in-memory conversion functions: only the writers above are exported. Upstream
versions change in ways Inspect doesn't control (ATIF 1.7 broke 1.6 by making
`trajectory_id`, not `session_id`, the subagent reference key; EEE 0.3.0's
`is_correct` rule is marked interim in EEE's own converter), and private
models keep those changes out of Inspect's API. Callers who want typed records
read the files with the upstream packages.

- EEE: Inspect writes one pinned schema version (0.3.0), set in
  `schema_version`. Moving to a new EEE release is an Inspect change that
  updates the vendored schema and the mapping. CI converts fixture logs and
  checks each output with EEE's own validator (`every_eval_ever validate`,
  which runs schema and semantic checks) in a Python 3.12 job with a pinned
  `every-eval-ever` version; Inspect itself does not depend on it.
- EEE 0.4.0 (#374, unmerged) adds ATIF traces and changes the samples file;
  this design targets 0.3.0 (see [EvalEval open questions](#evaleval-eee), 2).
- ATIF: Inspect writes one pinned version (`ATIF-v1.8` today), vendored from
  Harbor's pydantic models (`src/harbor/models/trajectories/`). Moving to a
  new version is an Inspect change made after reading the RFC changelog for
  breaking changes. CI checks fixture outputs with Harbor's
  `trajectory_validator` at a pinned Harbor version, in the same Python 3.12
  job.
- Licenses: Harbor is Apache-2.0 and EEE is MIT. The vendored files keep
  their upstream copyright and license text, and say where they came from and
  that Inspect changed them, as both licenses require.

## Phase 2: converting during a run

```python
eval(
    "swe.py",
    log_convert=[
        "atif",
        EEEOptions(organization_name="Acme Labs", evaluator_relationship="third_party"),
    ],
    log_convert_dir="converted",
)
```

```bash
inspect eval swe.py --log-convert atif --log-convert eee \
  --log-convert-dir converted \
  --eee-organization "Acme Labs" --eee-relationship third_party
```

`eval()`, `eval_async()`, `eval_set()`, `eval_retry()` and `eval_retry_async()` take
`log_convert`, a list of the `eee` and `atif` targets that
`convert_eval_logs(to=)` takes, and `log_convert_dir`, which is required with
it. The `--eee-*` flags are the ones `inspect log convert` takes. When the
run ends a task with a written `success` log, after it decides not to retry
the task and outside the task's cancel scope, it awaits the phase 1
converter for each target on that log with `overwrite=False`. The files are
the ones `inspect log convert` writes for that log.

Phase 2 adds only this call site and the option, because phase 1 has one
async single-log converter per target that both phases call. It reads the
log one sample at a time and writes through `AsyncFilesystem`, so phase 2
can await it on the eval's event loop, where `to_thread` over a remote
fsspec store can deadlock. `write_eee()`, `write_atif()` and
`convert_eval_logs()` run it with `run_coroutine()`. The mapping inside it
stays private.

### Run-time rules

- **Status.** Phase 2 converts only a written `success` log that the run
  does not retry. Other logs get a warning. An error or cancelled task can
  be retried later into a new log (`eval_set()`, `eval_retry()`, or within
  the run with `task_retry_attempts` for an error). That log is seeded with the samples the earlier
  attempt completed ([seeded retry logs](retry-seeded-attempt-log.md)), so
  converting the final log covers them. Convert an earlier attempt's log
  with phase 1 if you want it.
- **Snapshots.** Each output is a snapshot of one log, as in phase 1. A
  later `eval_set()` call can re-run a `success` log that it judges
  incomplete (more epochs, a larger sample selection, a drained remainder)
  into a new log, and retry cleanup (on by default) then deletes the old log. The old log's
  output stays until you remove it.
- **Resume.** Phase 2 converts only logs that the call's tasks write. A log
  that the call reuses or recovers without running its task gets no output.
  Convert it with phase 1.
- **Shards.** A shard log (in `<name>.shards/<k>/`, as `inspect log
  merge-shards` defines it) gets no output, with one warning at the start,
  since its results cover only its own samples. Convert the merged log after
  `merge-shards`.
- **`log_samples=False`.** `atif` raises before any task runs when the
  effective `log_samples` (a retry inherits it) is `False`, because the log
  will hold no samples. `eval_retry()` of several logs checks as each retry
  starts, so it can raise after earlier retries ran. `eee` writes the aggregate only, as for any log that
  gives no rows.
- **Failures.** A conversion error, an output file that exists, or a
  `log_convert_dir` whose filesystem cannot be opened (such as `gs://` without
  `gcsfs`), gives a warning that names the log, the target and the error. Conversion never
  changes the log, its status, whether the task is retried or what `eval()`
  returns. A run cancellation during conversion still cancels the run; a
  cancellation that only the conversion raised gives a warning, and the run
  goes on.
  `inspect log convert --overwrite` writes the output again.
- **Partial writes.** A failed or cancelled conversion can leave partial
  output. An EEE aggregate without its declared samples file shows it (see
  [Layout](#layout)). An ATIF directory has no such marker.
- **Listing.** Output goes only under `log_convert_dir`, in phase 1's layout.
  Its file names are uuids and hashes that `is_log_file()` never matches, so
  a `log_convert_dir` inside the log directory adds no logs to listings, the
  viewer or `eval_set()`.
- **Not in the log.** `log_convert` and `log_convert_dir` are run options,
  as `log_dir` is, not `EvalConfig` fields. No log records them (or the
  organization name), and the log format does not change. Each `eval_set()`
  and `eval_retry()` call takes them again.

Known limits: on remote stores other than S3, `AsyncFilesystem` writes are
blocking fsspec calls on the event loop, and the mapping is CPU work there
too, so conversion briefly stalls other tasks of the run.

Phase 2 does not write a trajectory when each sample completes. A seeded
sample never completes in a retry attempt, so that call site would miss it,
and errored or cancelled attempts would leave files for samples that the
final log replaces.

Phase 2 needs no registry: it chooses between two built-in targets by name.
An `on_task_end` hook already gets each finished log's location, so a format
outside Inspect can be written at the same point today. A registry would add
a public plugin contract that no user has asked for.

## Public API and one-way doors

Changing any of these later breaks users:

1. The names in the table.
2. The output layout: the ATIF directory per log stem, file per sample uuid
   and `images/<sha256>`, and the EEE datastore layout with its collection
   and file uuid rules (see [EvalEval open questions](#evaleval-eee), 1 and 5).
3. The identifiers inside the files that users join on: `evaluation_id`, the
   `evaluation_result_id` format, ATIF `session_id` and `trajectory_id`, and
   the ATIF root `extra` keys. Inspect changes them only when it moves to a
   new pinned schema version.

Phase 2 writes phase 1's layout and identifiers, so it adds only its names.
It adds no `EvalConfig` field, no file beside a log and no registry. The
schema models and the mapping stay private.

| Name | Module | Phase |
|---|---|---|
| `inspect log convert --to eee\|atif`, `--eee-organization`, `--eee-relationship`, `--eee-model-developer`, `--eee-no-instances` | CLI | 1 |
| `convert_eval_logs(to=...)`, `EEEOptions`, `EEEFiles`, `write_eee`, `write_atif` | `inspect_ai.log` | 1 |
| `--log-convert`, `--log-convert-dir` and the `--eee-*` flags on `inspect eval`, `eval-set` and `eval-retry` | CLI | 2 |
| `log_convert`, `log_convert_dir` on `eval()`, `eval_async()`, `eval_set()`, `eval_retry()`, `eval_retry_async()` | `inspect_ai` | 2 |

## Build order

1. EEE conversion (`write_eee`) and `--to eee`, with EEE validation in CI.
2. ATIF conversion (`write_atif`) and `--to atif`, with ATIF validation in CI.
3. Phase 2: `log_convert` and `log_convert_dir`, with tests for the
   run-time rules above.

## Open questions

### EvalEval (EEE)

1. **Converter ownership.** Does EEE move its converter into Inspect and
   deprecate its copy, or keep it for logs from older Inspect versions?
   *Decided pending Eric's OK:* the collection directory is the task name
   (see [Layout](#layout)), not the HuggingFace dataset name.
2. **0.4.0.** Whether #374 lands as proposed, whether Inspect then writes
   0.4.0, 0.3.0 or both, and whether the datastore still accepts 0.3.0
   records after it moves to 0.4.0.
3. **Metric direction.** *Decided pending Eric's OK:* the first option
   below, without the `EEEOptions.lower_is_better` list. Every metric is
   higher-is-better except `perplexity_per_token` and `perplexity_per_seq`
   (see [Field mapping](#field-mapping)). The options as considered: EEE requires `metric_config.lower_is_better` for
   every result, and Inspect metrics carry no direction. A few built-in
   metrics have a fixed one: `accuracy` (C is correct) and
   `krippendorff_alpha` are higher-is-better, `perplexity_per_token` and
   `perplexity_per_seq` lower-is-better. Each option below starts from a
   table of those that Inspect keeps. Other metrics, built-in ones included,
   take their direction from the score: `mean` of an error count is
   lower-is-better, and `std`, `stderr` and categorical counts have none.
   For those:
   - Default to higher-is-better, with an `EEEOptions.lower_is_better` list of
     `evaluation_result_id` values. Evals with only higher-is-better metrics need
     no option, but an unlisted lower-is-better metric (an error rate, a
     loss) is recorded with the wrong direction and nothing reports it.
   - Require a direction for each metric Inspect doesn't know, and raise
     naming the metrics that lack one. No direction is guessed, as with
     provenance, but every custom metric needs an option before conversion
     succeeds.
   - Let an Inspect metric declare its direction, with one of the above as
     the fallback. The direction comes from the metric's author, but this
     changes Inspect's metric API, and logs written before it carry no
     direction.
   - Ask EEE to accept a missing direction. Nothing is guessed, but it waits
     on an EEE schema change.
4. **`is_correct`.** Whether EEE settles its interim `is_correct` rule (0.4.0,
   as proposed, drops the field).
5. **EEE file uuid.** *Decided pending Eric's OK:* the first option below,
   derived from `eval_id` (see [Layout](#layout)). The aggregate and samples
   files are named by a UUID4-shaped `<uuid>`. Options:
   - Derive it from the log's `eval_id`. Converting the same log again
     overwrites the same files, so `--overwrite` works as it does for ATIF and
     no stale pair is left behind. But the value is not random: converting
     one log with different options (another organization) gives the same
     name, and two people converting the same shared log submit files with
     the same name to the datastore. An aggregate-only overwrite refuses while
     the old samples file exists, and a failed overwrite can leave a mixed pair.
   - Generate a random UUID4 for each conversion. Each conversion gets its
     own files and never collides, but converting again leaves the earlier
     pair beside the new one, `--overwrite` has nothing to replace, and
     resubmitting puts duplicate records in the datastore.
6. **Reconversion.** EEE's duplicate check ignores `evaluation_id` and
   `retrieved_timestamp`, so it flags a second conversion of one log only when
   every other field matches. How should a corrected conversion replace an
   earlier record in the datastore?
7. **Publication.** Rows carry sample inputs, targets and metadata, and
   `additional_details` can hold local paths (the dataset location). Should
   conversion offer to leave these out before a public submission?

### Harbor (ATIF)

1. **Interleaved reasoning.** Propose a `reasoning` content-part type so block
   order survives.
2. **Agent identity.** Whether `agent.name` should also be settable by the
   user, for agents the solver name does not identify (e.g. a bridged agent).
3. **Handoffs.** `as_tool()` subagents embed cleanly; confirm how handoffs that
   return control mid-conversation should be represented.
4. **Invalidated and excluded samples.** Write them with their status in root
   `extra`, or leave them out?
