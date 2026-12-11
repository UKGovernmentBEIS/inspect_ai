# Converting Logs to EEE and ATIF

Status: proposal (user-facing shape only; implementation details TBD)

Inspect converts a completed eval log to two other formats:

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

Conversion is after the fact only: `write_eee()`, `write_atif()`, `inspect
log convert --to eee|atif` and `convert_eval_logs(to=...)`. A log file goes
in; files go to an output directory the user names. Nothing changes in
`eval()`, the log schema or the files beside logs. Writing these formats
during a run, and a registry for third-party formats, are out of scope.

## Why

- EEE adoption: users can produce EEE records from Inspect itself instead of
  finding and running a separate converter.
- Correctness: the converter currently lives in the EEE repo and reads
  Inspect's scores, reductions and model names from outside. Owning it in
  Inspect keeps it in step with log changes.
- Dependencies: the `every-eval-ever` package requires Python 3.12+ and pulls in
  pandas, duckdb, matplotlib and others, so Inspect cannot depend on it. Harbor
  also requires Python 3.12+. Inspect emits schema-conformant JSON itself.

EEE is not stored in the log header: it can be computed from the log, so a
stored copy would duplicate data that can drift, and would tie the header to
EEE's schema version.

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
- **Empty and early-stopped logs.** A log with no samples (`log_samples=False`,
  an empty dataset) gives an EEE aggregate only and no ATIF files. Samples
  that early stopping did not run are not in the log, so they get no rows or
  trajectories.
- **Memory.** An `.eval` log is read one sample at a time: the EEE samples file
  is written and hashed as rows are produced. A `.json` log is read whole.
  The converter iterates the samples stored in the log, not `dataset.sample_ids`.
- **Paths.** Output goes only under `--output-dir`, a local path or any fsspec
  URL. EEE writes every log into that one datastore root (see [Layout](#layout)).
  For ATIF, a directory conversion places each log's output with
  `contained_log_destination()`, so logs in subdirectories keep their relative
  paths and no output leaves the output directory; two logs with one stem in
  a directory raise.
- **Failures.** In a directory conversion the first log that fails raises,
  as `convert_eval_logs()` does today. A failed log's output may be
  incomplete or partly written.
- **Overwrite.** A file that exists raises unless `--overwrite` is given. With
  `--overwrite`, the converter replaces only the files it writes; it never
  deletes a file or directory. A failed EEE conversion with `--overwrite` can
  leave a new samples file beside the old aggregate; the pair can then fail
  EEE's companion checks (row count, ids) until the log is converted again.
- **Staleness.** An output is a snapshot of the log when it was converted:
  after `inspect log exclude`, re-scoring or other edits, convert again with
  `--overwrite`. ATIF files of samples that left the log, EEE files under an
  earlier uuid (see [EvalEval open questions](#evaleval-eee)), and a samples
  file the new aggregate no longer references stay until the user removes them.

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
    """Developer of the evaluated model (e.g. "Anthropic"). Used only when the
    lookup for direct providers gives none (see Model identity)."""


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
conversion, `--eee-model-developer` is the fallback for each log whose lookup
gives no developer.

### Provenance

EEE requires two facts that are not in an Inspect log: who ran the evaluation,
and their relationship to the model developer. They come only from
`EEEOptions`. There is no default: EEE's current converter falls back to
`"unknown"` / `"third_party"`, which records a relationship nobody stated.

### Model identity

`model_info.id` is the model name without the provider prefix and any service
segment after it (`azure`, `bedrock`, `vertex`, the `openai-api/<service>`
segment, Fireworks' `accounts/<x>/models/`) when what remains has a `/`
(`together/meta-llama/Llama-3.3-70B` gives `meta-llama/Llama-3.3-70B`), else
the lowercased developer and that name (`openai/azure/gpt-4o` gives
`openai/gpt-4o`). `model_info.developer` is, for a provider that is the
model's developer (`openai`, `anthropic`, `google` and similar), the
`organization` from a model database lookup that does not instantiate the
provider; else `model_developer`; else it is unset. A flat name with no
developer (for example `ollama/llama3:8b`) raises and asks for `--eee-model-developer`. The
datastore directory comes from `model_info.id` by EEE's own path rule
(`datastore_path_components`), which flattens extra `/` and replaces `:`.

### Layout

`write_eee()` writes the EEE datastore layout under `output_dir`:

```
eee-out/
  data/<task>/<developer>/<model>/<uuid>.json
  data/<task>/<developer>/<model>/<uuid>_samples.jsonl
```

This is the only layout that gives a schema-valid aggregate with instance
rows: EEE requires `detailed_evaluation_results.file_path` to match
`data/<a>/<b>/<c>/<uuid4>_samples.jsonl`. `<uuid>` must be UUID4-shaped; how
it is chosen is open (see [EvalEval open questions](#evaleval-eee)).
`output_dir` is the root of a datastore checkout, ready to submit as a PR.

The samples file is written first, then the aggregate with its path, sha256
checksum and row count. An output with a samples file and no aggregate is an
incomplete conversion.

EEE rejects a samples file with no rows. A log that gives no rows (no
samples, no usable scores or `instances=False`) gets the aggregate only: no
samples file and no `detailed_evaluation_results`, with a warning unless
`instances=False`.

### Field mapping

Every `metadata`, `additional_details` and tool-call argument value in EEE is
a string. Inspect values that are not strings are JSON-encoded. EEE files are
strict JSON: a metric whose value is NaN or infinite gives no result, with a
warning.

| EEE | From Inspect |
|---|---|
| `evaluation_id` | `<task>/<model id with / replaced by _>/<eval_id>`; `<task>` is the task name without its package prefix (`inspect_evals/gpqa` gives `gpqa`) |
| `retrieved_timestamp` | Conversion time, Unix seconds, as a string |
| `evaluation_timestamp` | Eval `created` |
| `source_metadata` | `EEEOptions`; `source_type: "evaluation_run"` |
| `eval_library` | `inspect_ai` and its version from the log; `eval_id` in `additional_details` |
| `model_info` | `name` is the Inspect model name; `id` and `developer` as in [Model identity](#model-identity); `additional_details` has `deployment_type` and `model_availability`, both `"unknown"` |
| `evaluation_results[]` | One per metric of each entry in `results.scores`, except the uncertainty metrics below. `evaluation_name` is the task name. `evaluation_result_id` is `<scorer>[/<key>][/<reducer>]/<metric>`: `<key>` is the entry name when it differs from the scorer (a dict-valued score), `<reducer>` is set when the entry has one. Duplicate ids raise |
| `score_details.uncertainty` | `stderr` (method `analytic`), else `bootstrap_stderr` (method `bootstrap`), as `standard_error`, and `std` as `standard_deviation`, of the entry's `accuracy` or `mean` result. An entry with neither gives them as their own results |
| `evaluation_results[].source_data` | `source_type: "other"`; `dataset_name` is `eval.dataset.name`, else the task name; the dataset location in `additional_details` |
| `metric_config` | `metric_name` is the Inspect metric name. `lower_is_better` is required by EEE. Inspect metrics have no direction; the built-in point metrics (`accuracy`, `mean`) are higher-is-better. How other metrics get a direction is open (see [EvalEval open questions](#evaleval-eee)) |
| Instance row | One per sample, epoch and evaluation result: that epoch's own score for the entry's scorer, its transcript, and `metadata.epoch`. For a dict value, the row takes the entry's key. Each row carries `schema_version`, the aggregate's `evaluation_id` and `model_info.id` (as `model_id`), the result's `evaluation_result_id` and `evaluation_name`, and the sample id as a string. Rows are per epoch and need not average to the aggregate |
| `evaluation.score` | The value as a float: `C`/`I`/`P`/`N`, a bool, a number, or a numeric string. Other values (dicts with no entry key, lists, NaN, other strings) give no row |
| `evaluation.is_correct` | `true` only for `C`, `True`, or the number 1 in a binary entry; else `false`. The binary test reads the entry's score values first |
| `interaction_type` | `agentic` when the sample has tool calls, `multi_turn` with more than one assistant message, else `single_turn` |
| `input` | `raw` is the sample input as text; `reference` is the target as a list; `choices` from the sample |
| `output`, `messages` | `single_turn`: `output.raw` is `[completion]` and `output.reasoning_trace` `[readable reasoning]`; `messages` is null. Otherwise `messages`, each with its `turn_idx` and `reasoning_trace`, and `output` is null. Reasoning text is chosen as for ATIF (see [Reasoning](#reasoning)) |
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
    images/<sample uuid>/<sha256>.png
```

One directory per log, named from the log stem, with one file per sample and
epoch. Files are named by sample uuid, not sample id: ids can contain `/` or
other characters unsafe in paths, and a timestamp-shaped id could produce a
name that matches Inspect's log file rule. A sample without a uuid (logs
before Inspect 0.3.70), or whose uuid is not `[A-Za-z0-9_-]+`, raises. A
sample that gives no step (ATIF requires at least one) gets no file, with a
warning. The sample id and epoch are in the trajectory's root `extra`.

This follows ATIF's convention of a trajectory file with `images/` beside it.
Images held inline in the log are written there, named by content hash. An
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
compaction) and replayed branches. None of those give steps. The timeline
keeps a bridged call that its agent marked as utility (`ModelEvent.utility`)
as an agent turn; the converter drops it too, unless it issued tool calls (as
the viewer does). A utility call that neither detects becomes an agent step.

| Inspect | ATIF |
|---|---|
| A system or user message, the first time its id is in a call's input | `source: "system"` / `"user"` step |
| `ModelEvent` in an agent span's `content` | `source: "agent"` step: `message`, `reasoning_content`, `reasoning_effort`, `tool_calls`, `model_name`, `metrics` |
| `ModelUsage` | `prompt_tokens` = input + cache read + cache write; `cached_tokens` = cache read; `completion_tokens` (includes reasoning tokens); `cost_usd` |
| Tool call ids | The id the agent received: `ModelEvent.agent_tool_call_ids` where the bridge set it, else the model's |
| `ToolEvent` results | `observation.results[]` on the step that issued the calls, with `source_call_id`. A result joins its call by the call id on the proposing turn, by `agent_span_id` for `as_tool()`, and by the enclosing tool span for a handoff; an ambiguous match gives no result |
| A tool call with no `ToolEvent` (a bridged agent's own tools) | The `ChatMessageTool` with the call's id in the first later call's input; none if no later call has it |
| `ModelEvent.tools` | `agent.tool_definitions` (OpenAI function schema), by tool name; the last definition of a name wins |
| An agent span a tool started (`as_tool()`, `handoff()`; the timeline replaces its `ToolEvent`) | A `subagent_trajectories` entry; the call's result is the span's `agent_result`, with `subagent_trajectory_ref` |
| An agent span no tool started | A `subagent_trajectories` entry, referenced from an `agent` step with `llm_call_count: 0` |
| `CompactionEvent` in the agent span | A `system` step (below) |
| Scores, sample id, epoch, eval id, error, limit | Root `extra` (ATIF has no score field). NaN and infinite values are written as `null` |
| Sample uuid | `session_id` and root `trajectory_id` (one sample and epoch is one agent run) |
| Span id, span name | `trajectory_id` and `agent.name` of a subagent |
| `eval.solver`, else the last `log.plan` step's solver, else `inspect_ai` | Root `agent.name`; `agent.version` is Inspect's version |

A compaction that succeeded gives a `system` step whose `message` names the
strategy, with ATIF's `extra.context_management`: `type: "compaction"` for a
summary, `type: "pruning"` for an edit or trim. When a later call exists, a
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

- Scorer calls, utility calls without tool calls and replayed branches;
  sandbox, state, store and info events.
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
- An input rewrite that no compaction explains (later steps do not show it),
  and, in logs before Inspect 0.3.290, where a message can change id between
  calls, steps repeated for those messages.
- A sample without events falls back to `sample.messages`, losing per-call
  metrics and timestamps; the trajectory's `notes` field says so.

Known limits (EEE and ATIF): symlinks under the output directory are not checked for containment,
replacing two files on a remote store is not atomic, and the finish hook can
stand in as the root `agent.name` through the last-plan-step fallback.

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
- EEE 0.4.0, as #374 proposes it (open, unmerged): adds a traces file of ATIF
  rows, one per rollout (an Inspect epoch), at
  `flat/objects/<aa>/<bb>/<run_uuid>_traces.jsonl.zst`; renames the samples
  file `<uuid>_items.jsonl.zst` and removes `messages` and
  `answer_attribution[].turn_idx` from its rows, adding `rollout_id` and
  `step_id`; drops `evaluation.is_correct`; and adds a `run_uuid`. This
  design targets 0.3.0. Whether and how Inspect writes 0.4.0 is undecided.
- ATIF: Inspect writes one pinned version (`ATIF-v1.8` today), vendored from
  Harbor's pydantic models (`src/harbor/models/trajectories/`). Moving to a
  new version is an Inspect change made after reading the RFC changelog for
  breaking changes. CI checks fixture outputs with Harbor's
  `trajectory_validator` at a pinned Harbor version, in the same Python 3.12
  job.
- Licenses: Harbor is Apache-2.0 and EEE is MIT. The vendored files keep
  their upstream copyright and license text, and say where they came from and
  that Inspect changed them, as both licenses require.

## Public API

| Name | Module |
|---|---|
| `inspect log convert --to eee\|atif`, `--eee-organization`, `--eee-relationship`, `--eee-model-developer`, `--eee-no-instances` | CLI |
| `convert_eval_logs(to=...)` | `inspect_ai.log` |
| `EEEOptions`, `EEEFiles`, `write_eee`, `write_atif` | `inspect_ai.log` |

## Build order

1. EEE conversion (`write_eee`) and `--to eee`, with EEE validation in CI.
2. ATIF conversion (`write_atif`) and `--to atif`, with ATIF validation in CI.

## Open questions

### EvalEval (EEE)

1. **Converter ownership.** Does EEE move its converter into Inspect and
   deprecate its copy, or keep it for logs from older Inspect versions? And is
   the collection directory the task name, or the HuggingFace dataset name?
2. **0.4.0.** Whether #374 lands as proposed, whether Inspect then writes
   0.4.0, 0.3.0 or both, and whether the datastore still accepts 0.3.0
   records after it moves to 0.4.0.
3. **Metric direction.** EEE requires `metric_config.lower_is_better` for
   every result, and Inspect knows the direction only for its built-in
   metrics. Options:
   - Default to higher-is-better, with an `EEEOptions.lower_is_better` list of
     `<scorer>/<metric>` names. Evals with only higher-is-better metrics need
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
5. **EEE file uuid.** The aggregate and samples files are named by a
   UUID4-shaped `<uuid>`. Options:
   - Derive it from the log's `eval_id`. Converting the same log again
     overwrites the same files, so `--overwrite` works as it does for ATIF and
     no stale pair is left behind. But the value is not random: converting
     one log with different options (another organization) gives the same
     name, and two people converting the same shared log submit files with
     the same name to the datastore. An aggregate-only reconversion beside an
     old samples file fails validation, and a failed overwrite can leave a
     mixed pair.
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
