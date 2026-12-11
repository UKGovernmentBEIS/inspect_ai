# Log Extras

Status: proposal (user-facing shape only; implementation details TBD)

Log extras are other formats Inspect writes from a completed eval log. Two are
built in:

- `eee`: [Every Eval Ever](https://github.com/evaleval/every_eval_ever) (EEE),
  the EvalEval coalition's shared schema for evaluation results, published to
  HuggingFace.
- `atif`: the [Agent Trajectory Interchange Format](https://github.com/laude-institute/harbor/blob/main/rfcs/0001-trajectory-format.md)
  (ATIF, from Harbor), one agent trajectory per sample and epoch. ATIF adds
  what EEE's 0.3.0 instance rows don't carry: per-call metrics, tool
  definitions, subagents and reasoning. EEE's open PR
  [evaleval/every_eval_ever#374](https://github.com/evaleval/every_eval_ever/pull/374)
  proposes ATIF as the trace format for EEE 0.4.0 (unmerged as of 2026-12-11).

The primary log stays the record of truth. Extras are derived from it, are
lossy, and are never read back by Inspect (retry, resume and the viewer use
only the primary log).

## Scope

The first step is after-the-fact conversion only: `eval_log_to_eee()`,
`write_eee()`, `sample_to_atif()`, `write_atif()`, `inspect log convert --to
eee|atif` and `convert_eval_logs(to=...)`. A completed log goes in; files go
to an output directory the user names. Nothing changes in `eval()`, the log
schema or the files beside logs.

Writing extras during a run, and a registry for third-party extras, are under
[Later](#later-run-time-extras-and-the-registry). They add persisted log
fields, files beside every log and a third-party contract, which are hard to
change once shipped, and several questions about them are open.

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

`convert_eval_logs()` gains the same targets. A string uses default options:

```python
def convert_eval_logs(
    path: str,
    to: Literal["eval", "json", "eee", "atif"] | EEEOptions | ATIFOptions,
    output_dir: str,
    overwrite: bool = False,
    resolve_attachments: bool | Literal["full", "core"] = False,
    stream: int | bool = False,
) -> None: ...
```

Samples are read one at a time from `.eval` logs. A `.json` log is read and
held whole, so converting a large `.json` log needs memory for all of it.

Only logs with `status == "success"` are converted. The conversion functions
raise on other logs; a directory conversion skips them with a
warning naming each file.

Output goes only under `--output-dir`. A file that exists raises unless
`--overwrite` is given. An output is a snapshot of the log when it was
converted: after `inspect log exclude`, re-scoring or other edits, convert
again with `--overwrite`. Each output records the source log's `eval_id`. ATIF
output paths depend only on the log (below), so converting the same log again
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
    source: EEESource | None = None
    """Provenance. If None, read from the eval metadata key `eee_source`;
    conversion raises if neither is present."""

    instances: bool = True
    """Write instance-level rows (`<uuid>_samples.jsonl`)."""

    model_developer: str | None = None
    """Developer of the evaluated model (e.g. "anthropic"). By default
    derived from the model name; required when the provider prefix is not the
    developer (e.g. `openrouter/...`, `bedrock/...`)."""


class EEELog(NamedTuple):
    schema_version: str
    aggregate: dict[str, Any]
    """Aggregate record (eval.schema.json), without
    `detailed_evaluation_results`, which `write_eee()` fills."""
    instances: list[dict[str, Any]] | None


def eval_log_to_eee(log: EvalLog, options: EEEOptions | None = None) -> EEELog:
    """Convert an Inspect log to Every Eval Ever records in memory."""


class EEEFiles(NamedTuple):
    aggregate: str
    instances: str | None


def write_eee(
    log: EvalLog | str,
    output_dir: str,
    options: EEEOptions | None = None,
    overwrite: bool = False,
) -> EEEFiles:
    """Write Every Eval Ever files for a log, in the EEE datastore layout."""
```

### Provenance

EEE requires two facts that are not in an Inspect log: who ran the evaluation,
and their relationship to the model developer. They come from
`EEEOptions.source`, then the eval metadata key `eee_source`. If neither is
set, conversion fails with an error naming both. There is no default: EEE's
current converter falls back to `"unknown"` / `"third_party"`, which records a
relationship nobody stated.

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

A layout named from the log stem, as run-time extras would need beside a log,
cannot set `detailed_evaluation_results`. Its aggregate would omit the link,
checksum and row count to stay valid (see Later).

### Field mapping

| EEE | From Inspect |
|---|---|
| `evaluation_id` | `<task>/<model>/<eval created>`, EEE's convention |
| `source_metadata` | `EEESource`; `source_type: "evaluation_run"` |
| `eval_library` | `inspect_ai` and its version from the log; `eval_id` in `additional_details` |
| `model_info` | Model name and `model_developer` |
| `evaluation_results[]` | One per scorer and metric in `results.scores`, id `<scorer>/<metric>`. `stderr` and `bootstrap_stderr` go in `uncertainty.standard_error`, and `std` in `uncertainty.standard_deviation`, of the scorer's other metrics, not their own entries |
| `metric_config.lower_is_better` | Required by EEE. Inspect metrics have no direction; the built-in point metrics (`accuracy`, `mean`) are higher-is-better. How other metrics get a direction is open (see [EvalEval open questions](#evaleval-eee)) |
| Instance row | One per sample and scorer. EEE 0.3.0 has no epoch field, so the row holds the reduced score from `log.reductions`, which is what the aggregate metrics were computed from. Per-epoch values go in `metadata["epoch_scores"]` |
| `evaluation.score` | `value_to_float()` of the score value (`C`/`I`/`P`/`N`, bool, number, numeric string). A dict value gives one row per key, named `<scorer>/<key>` |
| `evaluation.is_correct` | `true` only when the value is `C`, `True` or exactly 1 from a scorer whose values are all 0 or 1. Continuous scores are always `false` |
| `evaluation_result_id` | The scorer's first metric |
| `interaction_type`, `input`, `output`, `messages` | From the first epoch's sample. `agentic` when the sample has tool calls, `multi_turn` with more than one assistant message, else `single_turn` |
| `error` | The sample's error message |

Lost or omitted:

- Score values that are lists or non-numeric strings, and errored samples with
  no score: no row. The count goes in
  `detailed_evaluation_results.additional_details["skipped_rows"]`.
- Transcripts of epochs after the first.
- Score explanations and metadata, events, store, and sample metadata that is
  not a flat JSON object.

## The `atif` target

Module: `inspect_ai.log.atif`.

```python
class ATIFOptions(BaseModel):
    images: Literal["files", "omit"] = "files"
    """Write images and audio as files beside the trajectories, or omit them."""

    subagents: Literal["embed", "files"] = "embed"
    """Embed subagent trajectories in `subagent_trajectories`, or write each
    as its own file referenced by `trajectory_path`."""

    reasoning_blobs: bool = False
    """Add reasoning signatures and encrypted reasoning to
    `step.extra["reasoning"]` (see Reasoning)."""


def sample_to_atif(sample: EvalSample, header: EvalLog | None = None) -> dict[str, Any]:
    """Convert one sample to an ATIF trajectory in memory.

    Media is left as references; `write_atif()` writes the files.
    """


def write_atif(
    log: EvalLog | str,
    output_dir: str,
    options: ATIFOptions | None = None,
    overwrite: bool = False,
) -> list[str]:
    """Write ATIF files for a log. Returns the paths written."""
```

ATIF is a lossy analysis export: it suits analysis, viewing, SFT and RL
datasets. It cannot replay a conversation to a provider. The converter puts
what it can't map into `extra` rather than dropping it, except where listed
below.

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
`audio/`) beside it. A single JSONL file was considered; it departs from that
convention and would have to drop or inline images.

### Mapping from Inspect

The mapping is defined over `timeline_build(sample.events)`, not raw
`ModelEvent`s. The timeline already separates the agent's own model calls from
scorer calls (model-graded scorers), utility calls (summaries, compaction) and
replayed branches, none of which are agent steps.

| Inspect | ATIF |
|---|---|
| System message, sample input | `source: "system"` / `"user"` steps |
| `ModelEvent` in the root agent span's `content` | `source: "agent"` step: `message`, `reasoning_content`, `tool_calls`, `model_name`, `metrics` |
| `ModelUsage` | `prompt_tokens` = input + cache read + cache write; `cached_tokens` = cache read; `cost_usd`; cache-write tokens in `metrics.extra` |
| `ModelOutput` logprobs | `metrics.logprobs` (the float per token only) |
| `ToolEvent` results | `observation.results[]` on the step that issued the calls, matched by `source_call_id` |
| `ModelEvent.tools` | `agent.tool_definitions` (OpenAI function schema) |
| Nested agent spans (`handoff()`, `as_tool()`) | `subagent_trajectories`, linked by `subagent_trajectory_ref` on the tool result |
| Compaction events in the agent span | `context_management` system step; retained messages marked `is_copied_context` |
| User messages added mid-run | `user` steps, found by diffing successive `ModelEvent` inputs |
| Scores, sample id, epoch, task, eval id | Root `extra` (ATIF has no score field) |
| Sample uuid | `session_id` and root `trajectory_id` (one sample and epoch is one agent run) |
| Span id | `trajectory_id` of a subagent |

Lost:

- Scoring, utility spans and branches (the count of each goes in root
  `extra`); sandbox, state, store and info events.
- Logprob tokens and top alternatives: ATIF's `logprobs` is a list of floats.
- Images other than JPEG, PNG, GIF and WebP, which ATIF does not accept.
- A sample without events falls back to `sample.messages`, losing per-call
  metrics and timestamps; the trajectory's `notes` field says so.

### Provider independence

ATIF is model- and provider-neutral in shape: model names are free-form,
messages are a string or `text` / `image` / `audio` parts, and `prompt_tokens`
always includes cached tokens. It leans on two conventions: tool definitions
use OpenAI's function-calling schema, and tool-call arguments must be a JSON
object (raw-string custom tools are wrapped as `{"input": "..."}`).

It is neutral by simplifying, so some Inspect content has no place in it:

| Inspect | ATIF |
|---|---|
| Reasoning summaries, signatures, redacted or encrypted reasoning | `step.extra["reasoning"]` (see Reasoning) |
| Server-side tool use (`ContentToolUse`) | No equivalent; `extra` or a synthetic tool call |
| Documents and PDFs (`ContentDocument`), video | Not supported |
| Citations, provider data blocks (`ContentData`) | Not supported |

### Reasoning

Inspect keeps each thinking block as an ordered `ContentReasoning` part
(`reasoning`, `summary`, `signature`, `redacted`). ATIF gives a step one string,
`reasoning_content`, plus `reasoning_effort`, and cannot tell raw reasoning
from a summary. SFT and RL users need that distinction, so:

1. `reasoning_content` holds raw readable reasoning only: the `reasoning` text
   of blocks that are not redacted, joined with a blank line. A summary or
   encrypted data never goes here.
2. `step.extra["reasoning"]` is always written, one entry per block:
   `{"kind": "raw" | "summary" | "redacted", "index": 0, "summary": "...",
   "has_signature": true}`. `index` is the block's position among the
   message's content parts; `summary` is set when the block has one.
3. `reasoning_blobs=True` adds `signature` and the encrypted `reasoning` to
   each entry. This keeps the data, but does not make the trajectory
   replayable.
4. `reasoning_effort` comes from the `ModelEvent`'s generate config. A token
   budget goes in `step.extra["reasoning_budget"]`, not the float field (which
   ATIF defines as a score). Reasoning tokens go in
   `metrics.extra["reasoning_tokens"]`; `completion_tokens` already includes
   them.

| Case | `reasoning_content` | `extra["reasoning"]` kind |
|---|---|---|
| Readable thinking (Claude, DeepSeek-R1, Qwen, Gemini) | The text | `raw` |
| Summarized (OpenAI o-series, GPT-5) | Unset | `summary`, with the summary |
| Fully redacted (Anthropic `redacted_thinking`) | Unset | `redacted` |
| Several blocks interleaved with tool calls | Raw blocks joined | One entry per block, with `index` |

## Schema versions

The EEE and ATIF schema models are vendored in Inspect and private: they are
not exported from `inspect_ai.log.eee` or `inspect_ai.log.atif`, and the
conversion functions return JSON-ready dicts. Upstream versions change in ways
Inspect doesn't control (ATIF 1.7 broke 1.6 by making `trajectory_id`, not
`session_id`, the subagent reference key; EEE 0.3.0's `is_correct` rule is
marked interim in EEE's own converter), and private models keep those changes
out of Inspect's API. Callers who want typed records validate the output with
the upstream packages.

- EEE: Inspect writes one pinned schema version (0.3.0 today), set in
  `schema_version`. CI validates output against the vendored JSON schema.
  Moving to a new EEE release is an Inspect change that updates the vendored
  schema and the mapping. EEE 0.4.0, if released as proposed in #374, removes
  `messages` from instance rows and adds a `<uuid>_traces.jsonl` of ATIF
  trajectories; `write_eee()` would then write traces using the ATIF mapping
  above.
- ATIF: Inspect writes one pinned version (`ATIF-v1.8` today), vendored from
  Harbor's pydantic models (`src/harbor/models/trajectories/`). Moving to a
  new version is an Inspect change made after reading the RFC changelog for
  breaking changes.

## Public API

| Name | Module |
|---|---|
| `inspect log convert --to eee\|atif`, `--eee-organization`, `--eee-relationship`, `--eee-model-developer` | CLI |
| `convert_eval_logs(to=...)` | `inspect_ai.log` |
| `EEESource`, `EEEOptions`, `EEELog`, `EEEFiles`, `eval_log_to_eee`, `write_eee` | `inspect_ai.log.eee` |
| `ATIFOptions`, `sample_to_atif`, `write_atif` | `inspect_ai.log.atif` |

## Build order

1. EEE conversion (`eval_log_to_eee`, `write_eee`) and `--to eee`, with schema
   validation in CI.
2. ATIF conversion (`sample_to_atif`, `write_atif`) and `--to atif`.
3. Later, if wanted after 1 and 2 are in use: run-time extras and the
   registry, once the open questions below are settled.

## Later: run-time extras and the registry

Not part of the first step. This keeps the earlier design so it can be
evaluated; the open questions after it must be settled before it is built.

### Shape

`log_extras` on `eval()`, `eval_async()`, `eval_set()`, `eval_retry()` and
`eval_retry_async()` writes extras per task after the primary log is finalized:

```python
eval("gpqa.py", log_extras=eee(source=EEESource(...)))
eval("swe.py", log_extras=["eee", "atif", "mypackage/summary"])

log_extras: str | LogExtra | Sequence[str | LogExtra] | None = None
```

CLI: `--log-extra NAME` (`INSPECT_EVAL_LOG_EXTRA`), `-L NAME.ARG=VALUE`
(`INSPECT_EVAL_LOG_EXTRA_ARGS`) and `--log-extra-config FILE`
(`INSPECT_EVAL_LOG_EXTRA_CONFIG`) on `inspect eval`, `eval-set` and
`eval-retry`. The configured extras are stored in `EvalConfig` so retry and
resume write them again. A failing extra warns and does not fail the eval.

Extras are written beside the log as `<log stem>.<extra name><suffix>`, or in
a `<log stem>.<extra name>/` directory. An extra is a registered factory that
returns an async function of a `LogExtraContext`:

```python
LogExtra = Callable[[LogExtraContext], Awaitable[None]]


@log_extra
def summary(include_scores: bool = True) -> LogExtra:
    async def write(ctx: LogExtraContext) -> None:
        async with ctx.open(".md") as f:
            await f.write(f"# {ctx.header.eval.task}\n\n")
            async for sample in ctx.samples():
                await f.write(f"- {sample.id}: {sample.output.completion[:80]}\n")

    return write
```

`LogExtraContext` has `header` (no samples), `location`, a lazy `samples()`
iterator, `sample_summaries()`, `path(suffix)` and `open(suffix, binary)`.
Extras write only through `path()` / `open()`, so Inspect controls names,
remote storage and overwrite policy. `open()` rather than returning content
lets an extra order its writes (EEE writes samples before the aggregate that
holds their checksum). Third-party extras register through entry points like
other Inspect extensions.

### Open questions

1. **EEE layout beside a log.** The datastore layout cannot be written
   through `path()`, which always returns `<dir>/<log stem>.<name><suffix>`,
   and a stem-named aggregate cannot carry `detailed_evaluation_results`.
   Decide whether run-time EEE omits the link or `path()` allows another
   layout.
2. **Listing exclusion.** `*.eee.json` matches the `.json` rule in
   `is_log_file()`. Exclusion must cover `list_eval_logs()`, the view server,
   the shard walk and the `logs.json` manifest without loading every extra's
   entry point. Older Inspect versions and tools that copied `is_log_file()`
   would still list these files; prefix naming (`eee_<stem>.json`) avoids the
   rule.
3. **Sharding.** In `<name>.shards/<k>/`, a `<stem>.eee.json` is listed as a
   stray JSON log (`src/inspect_ai/log/_shards/_walk.py`), and
   `inspect log merge-shards` then raises `ShardSetError`. Decide whether
   extras are written per shard, after the merge, or not for sharded runs.
4. **Resume and retry cleanup.** `eval_set()` resume skips a finished task,
   so a crash between log and extra leaves the extra missing. Retry cleanup
   deletes older logs but not their extras. Decide how an extra is repaired
   and deleted.
5. **Staleness.** `inspect log exclude`, re-scoring and other log edits leave
   extras written beside the log out of date. Decide whether edits rewrite,
   delete or mark them.
6. **Persisted arguments.** Registry params store a pydantic argument as a
   dict (`src/inspect_ai/_util/registry.py`), so `eee(source=EEESource(...))`
   does not come back as an `EEESource` on retry. Extra arguments must be
   JSON-only, or retry must rebuild them. Storing `log_extras` in
   `EvalConfig` is a log schema change, including ts-mono's generated types.
7. **CLI.** Click splits a `multiple=True` env var on whitespace, so
   `INSPECT_EVAL_LOG_EXTRA_ARGS='eee.organization_name="Acme Labs"'` gives two
   arguments. Decide whether `-L` and its env var are worth adding, or
   provenance comes only from a config file and eval metadata.
8. **Hooks.** Task-end hooks already run at the same point and log failures
   as warnings. Say why extras need their own mechanism rather than a hook.
9. **Failures.** Multi-file writes are not atomic; specify behavior on
   cancellation, a failing writer, `log_samples=False`, and whether a failure
   is recorded in the log (a public log schema change).

## Open questions

### EvalEval (EEE)

1. **Converter ownership.** Does EEE move its converter into Inspect and
   deprecate its copy, or keep it for logs from older Inspect versions?
2. **Evaluation identity.** EEE's `evaluation_id` is `dataset/model/timestamp`.
   Should it include the Inspect `eval_id` so retries and eval sets join
   cleanly?
3. **0.4.0.** Whether #374 lands as proposed, which decides whether ATIF ships
   inside EEE output, beside it, or both.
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
5. **`is_correct`.** Whether EEE settles its interim `is_correct` rule.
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
2. **Agent identity.** Whether `agent.name` / `agent.version` should be the
   Inspect solver or agent name with the Inspect version, or user-supplied.
3. **Handoffs.** `as_tool()` subagents embed cleanly; confirm how handoffs that
   return control mid-conversation should be represented.
