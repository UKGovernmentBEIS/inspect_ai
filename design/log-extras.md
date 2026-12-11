# Converting Logs to EEE and ATIF

Status: proposal (user-facing shape only; implementation details TBD)

Inspect converts a completed eval log to two other formats:

- `eee`: [Every Eval Ever](https://github.com/evaleval/every_eval_ever) (EEE),
  the EvalEval coalition's shared schema for evaluation results, published to
  HuggingFace.
- `atif`: the [Agent Trajectory Interchange Format](https://github.com/laude-institute/harbor/blob/main/rfcs/0001-trajectory-format.md)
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
log convert --to eee|atif` and `convert_eval_logs(to=...)`. A completed log
goes in; files go to an output directory the user names. Nothing changes in
`eval()`, the log schema or the files beside logs. Writing these formats
during a run, and a registry for third-party formats, are out of scope.

## Why

- EEE adoption: users can produce EEE records from Inspect itself instead of
  finding and running a separate converter.
- Correctness: the converter currently lives in the EEE repo and infers Inspect
  internals (sandbox, tools, model name, retries) from the log. Owning it in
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

For EEE and ATIF, `resolve_attachments` and `stream` do not apply: attachments
are always resolved, and samples are converted one at a time.

Rules for every conversion:

- **Status.** Only logs with `status == "success"` are converted. `write_eee()`
  and `write_atif()` raise on other logs; a directory conversion skips them
  with a warning naming each file.
- **Empty and early-stopped logs.** A log with no samples (`log_samples=False`,
  an empty dataset) gives an EEE aggregate without instance rows and no ATIF
  files. Samples that early stopping did not run are not in the log, so they
  get no rows or trajectories.
- **Memory.** An `.eval` log is read one sample at a time: the EEE samples file
  is written and hashed as rows are produced, and the aggregate needs only the
  header. A `.json` log is read whole.
- **Failures.** In a directory conversion, a log that fails to convert does
  not stop the others. The call raises at the end, naming each failed log and
  its error. A failed log's output may be incomplete.
- **Overwrite.** Output goes only under `--output-dir`. A file that exists
  raises unless `--overwrite` is given. Two logs that map to the same output
  path raise before any file is written. With `--overwrite`, a log's ATIF
  directory is replaced whole, so no trajectory of a sample that left the log
  remains.
- **Staleness.** An output is a snapshot of the log when it was converted:
  after `inspect log exclude`, re-scoring or other edits, convert again with
  `--overwrite`. ATIF paths depend only on the log, so converting again
  replaces the same files. Whether EEE paths do depends on how the EEE file
  uuid is chosen, which is open (see [EvalEval open questions](#evaleval-eee)).

## The `eee` target

Module: `inspect_ai.log.eee`.

```python
EEEEvaluatorRelationship = Literal[
    "first_party", "third_party", "collaborative", "other"
]


class EEESource(BaseModel):
    """Who produced the evaluation."""

    organization_name: str
    evaluator_relationship: EEEEvaluatorRelationship
    organization_url: str | None = None
    organization_logo_url: str | None = None


class EEEOptions(BaseModel):
    source: EEESource
    """Provenance. Required."""

    instances: bool = True
    """Write instance-level rows (`<uuid>_samples.jsonl`)."""

    model_developer: str | None = None
    """Developer of the evaluated model (e.g. "anthropic"). By default
    derived from the model name; required when the provider prefix is not the
    developer (e.g. `openrouter/...`, `bedrock/...`)."""


class EEEFiles(NamedTuple):
    aggregate: str
    instances: str | None


def write_eee(
    log: EvalLog | str,
    output_dir: str,
    options: EEEOptions,
    overwrite: bool = False,
) -> EEEFiles:
    """Write Every Eval Ever files for a log, in the EEE datastore layout."""
```

### Provenance

EEE requires two facts that are not in an Inspect log: who ran the evaluation,
and their relationship to the model developer. They come only from
`EEEOptions.source` (CLI: `--eee-organization` and `--eee-relationship`, both
required with `--to eee`). There is no default: EEE's current converter falls
back to `"unknown"` / `"third_party"`, which records a relationship nobody
stated.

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

### Field mapping

Every `metadata` and `additional_details` value in EEE is a string. Inspect
values that are not strings are JSON-encoded.

| EEE | From Inspect |
|---|---|
| `evaluation_id` | `<task>/<model id>/<retrieved_timestamp>`, the form EEE's schema asks for |
| `retrieved_timestamp` | Conversion time, Unix seconds |
| `evaluation_timestamp` | Eval `created` |
| `source_metadata` | `EEESource`; `source_type: "evaluation_run"` |
| `eval_library` | `inspect_ai` and its version from the log; `eval_id` in `additional_details` |
| `model_info` | `name` is the Inspect model name, `id` is `<developer>/<model>`, `developer` is `model_developer`; `additional_details` empty |
| `evaluation_results[]` | One per metric of each entry in `results.scores`. Inspect writes one entry per scorer and reducer. `evaluation_result_id` is `<score name>/<metric>`, or `<score name>/<reducer>/<metric>` when the entry has a reducer, so `max` and `mean` of one scorer are separate results. `stderr` and `bootstrap_stderr` go in `uncertainty.standard_error`, and `std` in `uncertainty.standard_deviation`, of the other metrics in the same entry, not their own results |
| `evaluation_results[].source_data` | `source_type: "other"`; `dataset_name` is `eval.dataset.name`, else the task name; the dataset location in `additional_details` |
| `metric_config.lower_is_better` | Required by EEE. Inspect metrics have no direction; the built-in point metrics (`accuracy`, `mean`) are higher-is-better. How other metrics get a direction is open (see [EvalEval open questions](#evaleval-eee)) |
| Instance row | One per sample and entry in `log.reductions` (one per scorer and reducer). It holds that entry's reduced value and the `evaluation_result_id` of the entry's first metric. EEE 0.3.0 has no epoch field. Per-epoch values are in each epoch's ATIF trajectory, joined by sample id. A log with more than one epoch and epoch reduction disabled has no reduced values: conversion raises unless `instances=False` |
| `evaluation.score` | `value_to_float()` of the score value (`C`/`I`/`P`/`N`, bool, number, numeric string). A dict value gives one row per key, named `<scorer>/<key>` |
| `evaluation.is_correct` | `score == 1` |
| `answer_attribution` | One entry when `Score.answer` is set: `extracted_value` is the answer, `source: "output.raw"`, `extraction_method` is the scorer name, `turn_idx` is the last assistant message (0 for `single_turn`), `is_terminal: true`. Else `[]` |
| `interaction_type`, `input`, `output`, `messages` | From the first epoch's sample, which may not be the epoch the reduced value came from. `agentic` when the sample has tool calls, `multi_turn` with more than one assistant message, else `single_turn` |
| `messages[].reasoning_trace` | The readable reasoning text, as for ATIF's `reasoning_content` (see [Reasoning](#reasoning)) |
| `metadata` | Sample metadata |
| `error` | The sample's error message |

Lost:

- Score values that are lists, NaN or non-numeric strings, and errored samples
  with no score: no row. The count goes in
  `detailed_evaluation_results.additional_details["skipped_rows"]`.
- Instance rows for metric results computed over unreduced scores.
- Per-epoch scores, and transcripts of epochs after the first.
- Images and other media in messages (EEE message content is a string).
- Score explanations and metadata, events and store.

## The `atif` target

Module: `inspect_ai.log.atif`.

```python
def write_atif(
    log: EvalLog | str,
    output_dir: str,
    overwrite: bool = False,
) -> list[str]:
    """Write ATIF files for a log. Returns the paths written."""
```

ATIF is a lossy analysis export: it suits analysis, viewing, SFT and RL
datasets. It cannot replay a conversation to a provider. Data that has no ATIF
field is dropped (see [Lost](#lost)); `extra` holds only join keys.

### Output files

```
atif-out/
  2026-12-10T10-00-00+00-00_swe_AbC123/
    <sample uuid>.json
    images/<sample uuid>_step_7.png
```

One directory per log, named from the log stem, with one file per sample and
epoch. Files are named by sample uuid, not sample id: ids can contain `/` or
other characters unsafe in paths, and a timestamp-shaped id could produce a
name that matches Inspect's log file rule. The sample id and epoch are in the
trajectory's root `extra`.

This follows ATIF's convention of a trajectory file with `images/` (and
`audio/`) beside it. Images and audio stored in the log are written there;
media given by URL is referenced by its URL. Subagent trajectories are
embedded in `subagent_trajectories`. A single JSONL file was considered; it
departs from ATIF's convention and would have to drop or inline images.

### Mapping from Inspect

The mapping is defined over `timeline_build(sample.events)`, not raw
`ModelEvent`s. The timeline separates the agent's own model calls from scorer
calls (model-graded scorers), utility calls with a foreign prompt (summaries,
compaction) and replayed branches. None of those give steps. The timeline
keeps a bridged call that its agent marked as utility (`ModelEvent.utility`)
as an agent turn; the converter drops those too. A utility call that neither
detects becomes an agent step.

| Inspect | ATIF |
|---|---|
| System message, sample input | `source: "system"` / `"user"` steps |
| `ModelEvent` in the root agent span's `content` | `source: "agent"` step: `message`, `reasoning_content`, `reasoning_effort`, `tool_calls`, `model_name`, `metrics` |
| `ModelUsage` | `prompt_tokens` = input + cache read + cache write; `cached_tokens` = cache read; `completion_tokens` (includes reasoning tokens); `cost_usd` |
| `ModelOutput` logprobs | `metrics.logprobs`: the first choice's float per token |
| `ToolEvent` results | `observation.results[]` on the step that issued the calls, matched by `source_call_id` |
| A tool call with no `ToolEvent` (a bridged agent's own tools) | The `ChatMessageTool` with the call's id in a later call's input; none if no later call has it |
| `ModelEvent.tools` | `agent.tool_definitions` (OpenAI function schema), the union over calls by tool name |
| Nested agent spans (`handoff()`, `as_tool()`) | `subagent_trajectories`, linked by `subagent_trajectory_ref` on the tool result |
| `CompactionEvent` in the agent span | A `system` step (below) |
| User messages added mid-run | `user` steps, found by diffing successive `ModelEvent` inputs |
| Scores, sample id, epoch, eval id | Root `extra` (ATIF has no score field) |
| Sample uuid | `session_id` and root `trajectory_id` (one sample and epoch is one agent run) |
| Span id | `trajectory_id` of a subagent |
| `eval.solver`, Inspect version | `agent.name` (`inspect_ai` if no solver is recorded), `agent.version` |

A compaction that succeeded gives a `system` step with ATIF's
`extra.context_management`: `type: "compaction"` and `boundary: "replace"` for
a summary, `type: "pruning"` and `boundary: "truncate"` for an edit or trim.
For a summary, the step's observation holds the next call's input. Diffing
restarts from that input, so no earlier step is repeated and
`is_copied_context` is not used. A failed compaction gives no step.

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
| OpenAI reasoning | Encrypted or empty | Readable summary, if any | `True` if encrypted |
| Anthropic `redacted_thinking` | Encrypted | Unset | `True` |

`reasoning_content` is one string per step: for each block in order, its
`reasoning` if it is not redacted and not empty, else its `summary` if set,
joined with a blank line. A block with no readable text adds nothing, and a step with none
has no `reasoning_content`. Signatures and encrypted reasoning are not
written. Inspect does not record whether readable text is the full reasoning
or a provider's summary (Anthropic returns summarized thinking for current
models), so `reasoning_content` does not either.

`reasoning_effort` comes from the `ModelEvent`'s generate config.

### Lost

- Scorer calls, utility calls and replayed branches; sandbox, state, store and
  info events.
- Cache-write tokens and reasoning tokens as separate counts; reasoning token
  budgets.
- Logprob tokens, top alternatives, and logprobs of choices after the first.
- Reasoning signatures and encrypted reasoning.
- Server-side tool use (`ContentToolUse`), documents and PDFs
  (`ContentDocument`), video, citations and provider data blocks
  (`ContentData`).
- Images other than JPEG, PNG, GIF and WebP, which ATIF does not accept.
- A sample without events falls back to `sample.messages`, losing per-call
  metrics and timestamps; the trajectory's `notes` field says so.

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
  which runs schema and semantic checks) in a Python 3.12 job with
  `every-eval-ever` installed; Inspect itself does not depend on it.
- EEE 0.4.0, as #374 proposes it (open, unmerged): adds a
  `<uuid>_traces.jsonl` of ATIF rows, one per rollout (an Inspect epoch);
  removes `messages` and `answer_attribution[].turn_idx` from samples rows and
  adds `rollout_id` and `step_id`; drops `evaluation.is_correct`; and changes
  publication (a `run_uuid`, a `flat/objects` layout, zstd compression). This
  design targets 0.3.0. Whether and how Inspect writes 0.4.0 is undecided.
- ATIF: Inspect writes one pinned version (`ATIF-v1.8` today), vendored from
  Harbor's pydantic models (`src/harbor/models/trajectories/`). Moving to a
  new version is an Inspect change made after reading the RFC changelog for
  breaking changes.

## Public API

| Name | Module |
|---|---|
| `inspect log convert --to eee\|atif`, `--eee-organization`, `--eee-relationship`, `--eee-model-developer` | CLI |
| `convert_eval_logs(to=...)` | `inspect_ai.log` |
| `EEESource`, `EEEOptions`, `EEEFiles`, `write_eee` | `inspect_ai.log.eee` |
| `write_atif` | `inspect_ai.log.atif` |

## Build order

1. EEE conversion (`write_eee`) and `--to eee`, with EEE validation in CI.
2. ATIF conversion (`write_atif`) and `--to atif`.

## Open questions

### EvalEval (EEE)

1. **Converter ownership.** Does EEE move its converter into Inspect and
   deprecate its copy, or keep it for logs from older Inspect versions?
2. **Evaluation identity.** EEE's `evaluation_id` ends in the retrieval time,
   so each conversion of one log gets a new id. Should it include the Inspect
   `eval_id` so conversions, retries and eval sets join cleanly?
3. **0.4.0.** Whether #374 lands as proposed, and whether Inspect then writes
   0.4.0, 0.3.0 or both.
4. **Metric direction.** EEE requires `metric_config.lower_is_better` for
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
5. **`is_correct`.** Whether EEE settles its interim `is_correct` rule (0.4.0,
   as proposed, drops the field).
6. **EEE file uuid.** The aggregate and samples files are named by a
   UUID4-shaped `<uuid>`. Options:
   - Derive it from the log's `eval_id`. Converting the same log again
     overwrites the same files, so `--overwrite` works as it does for ATIF and
     no stale pair is left behind. But the value is not random: converting
     one log with different options (another `source`) gives the same name,
     and two people converting the same shared log submit files with the
     same name to the datastore.
   - Generate a random UUID4 for each conversion. Each conversion gets its
     own files and never collides, but converting again leaves the earlier
     pair beside the new one, `--overwrite` has nothing to replace, and
     resubmitting puts duplicate records in the datastore.
7. **Publishing.** A later `inspect log publish eee` that opens the datastore
   PR on HuggingFace. Explicit and opt-in only; out of scope here.

### Harbor (ATIF)

1. **Interleaved reasoning.** Propose a `reasoning` content-part type so block
   order survives.
2. **Agent identity.** Whether `agent.name` should also be settable by the
   user, for agents the solver name does not identify (e.g. a bridged agent).
3. **Handoffs.** `as_tool()` subagents embed cleanly; confirm how handoffs that
   return control mid-conversation should be represented.
