# Log Extras

Status: proposal (user-facing shape only; implementation details TBD)

Log extras are additional formats Inspect writes from a completed eval log,
alongside the primary `.eval` / `.json` log. Two extras are built in:

- `eee`: [Every Eval Ever](https://github.com/evaleval/every_eval_ever) (EEE),
  the EvalEval coalition's shared schema for evaluation results, published to
  HuggingFace.
- `atif`: the [Agent Trajectory Interchange Format](https://github.com/laude-institute/harbor/blob/main/rfcs/0001-trajectory-format.md)
  (ATIF, from Harbor), one full agent trajectory per sample and epoch. EvalEval
  plans to adopt ATIF for trajectories, which EEE's instance-level rows don't
  cover.

The primary log stays the record of truth. Extras are derived from it, are
usually lossy, and are never read back by Inspect (retry, resume and the viewer
use only the primary log).

## Why

- EEE adoption: users can produce EEE records as part of a normal run instead
  of finding and running a separate converter.
- Correctness: the converter currently lives in the EEE repo and infers Inspect
  internals (sandbox, tools, model name, retries) from the log. Owning it in
  Inspect keeps it in step with log changes.
- Dependencies: the `every-eval-ever` package requires Python 3.12+ and pulls in
  pandas, duckdb, matplotlib and others, so Inspect cannot depend on it. Harbor
  also requires Python 3.12+. Inspect emits schema-conformant JSON itself.
- Generality: one mechanism covers EEE, ATIF and third-party formats.

EEE is not stored in the log header: it can be computed from the log, so a
stored copy would duplicate data that can drift, and would tie the header to
EEE's schema version.

## Using log extras

### Python

```python
from inspect_ai import eval
from inspect_ai.log.eee import EEESource, eee

eval(
    "gpqa.py",
    model="openai/gpt-5",
    log_extras=eee(
        source=EEESource(
            organization_name="Acme Labs",
            evaluator_relationship="third_party",
        )
    ),
)
```

Extras can also be named by string, using default arguments:

```python
eval("gpqa.py", log_extras="eee")
eval("swe.py", log_extras=["eee", "atif", "mypackage/summary"])
```

The same argument is available on `eval()`, `eval_async()`, `eval_set()`,
`eval_retry()` and `eval_retry_async()`:

```python
log_extras: str | LogExtra | Sequence[str | LogExtra] | None = None
```

### CLI

```bash
inspect eval gpqa.py --model openai/gpt-5 \
  --log-extra eee \
  -L eee.organization_name="Acme Labs" \
  -L eee.evaluator_relationship=third_party
```

| Option | Env var | Description |
|---|---|---|
| `--log-extra NAME` | `INSPECT_EVAL_LOG_EXTRA` | Log extra to write. Repeatable. |
| `-L NAME.ARG=VALUE` | `INSPECT_EVAL_LOG_EXTRA_ARGS` | Argument for a log extra. Repeatable. Namespaced by extra name so several extras can be configured at once. |
| `--log-extra-config FILE` | `INSPECT_EVAL_LOG_EXTRA_CONFIG` | YAML or JSON file of arguments, keyed by extra name. |

`-L` follows the existing `-M` / `-S` / `-T` pattern. Env vars let a team set
provenance once (e.g. in `.env`) rather than on every command.

## Output files

Extras are written next to the primary log, named from the log's file stem:

```
logs/
  2026-11-30T10-00-00+00-00_gpqa_AbC123.eval
  2026-11-30T10-00-00+00-00_gpqa_AbC123.eee.json
  2026-11-30T10-00-00+00-00_gpqa_AbC123.eee_samples.jsonl
```

An extra that writes many files (ATIF) uses one directory per log,
`<log stem>.<extra name>/`.

Inspect excludes extras' files from log listings (`list_eval_logs()`, the
viewer, `inspect log list`). Without that, `*.eee.json` matches the `.json`
log filename rule in `is_log_file()`. `.jsonl` files and files inside a
`<log stem>.<extra name>/` directory don't match it. See open questions for the
compatibility concern with older Inspect versions.

## When extras are written

- Per task, after the primary log is finalized (including on error or
  cancellation, if a log was written).
- Extras receive the log header and a lazy sample iterator, so the same extra
  works in `eval()`, `eval_set()` (where the task-end log is header-only) and
  `inspect log convert`.
- The configured extras (name and arguments) are stored in the log's
  `EvalConfig`, so `eval_retry()` and `eval_set()` resume write them again
  without being told. Passing `log_extras` to `eval_retry()` overrides the
  stored value.
- Failure: an extra that fails does not fail the eval. Inspect shows a warning
  in the task display and logs the error. The extra can be regenerated later
  with `inspect log convert`.

## Converting existing logs

Any registered extra is a valid `--to` target for `inspect log convert`:

```bash
inspect log convert logs/ --to eee --output-dir eee-out \
  -L eee.organization_name="Acme Labs" \
  -L eee.evaluator_relationship=third_party
```

For EEE, `-L eee.layout=datastore` writes the EEE datastore layout
(`dataset/developer/model/<uuid>.json` plus `<uuid>_samples.jsonl`), ready to
submit as a PR to the EEE datastore.

`convert_eval_logs()` gains the same targets:

```python
def convert_eval_logs(
    path: str,
    to: Literal["eval", "json"] | str | LogExtra,
    output_dir: str,
    overwrite: bool = False,
    resolve_attachments: bool | Literal["full", "core"] = False,
    stream: int | bool = False,
) -> None: ...
```

## The `eee` extra

Module: `inspect_ai.log.eee`.

### Descriptor

```python
@log_extra(name="eee")
def eee(
    source: EEESource | None = None,
    instances: bool = True,
    model_developer: str | None = None,
    layout: Literal["flat", "datastore"] = "flat",
) -> LogExtra:
    """Every Eval Ever records for each task.

    Args:
        source: Provenance of the evaluation. If None, read from the eval
            metadata key `eee_source`; raises if neither is present.
        instances: Write instance-level records (one JSONL row per sample,
            epoch and scorer result) in addition to the aggregate record.
        model_developer: Developer of the evaluated model (e.g. "anthropic").
            By default derived from the model name; required when the provider
            prefix is not the developer (e.g. `openrouter/...`, `bedrock/...`)
            and Inspect cannot resolve it.
        layout: "flat" names files from the log stem; "datastore" uses the EEE
            datastore layout. Runtime writes use "flat".
    """
```

### Provenance

EEE requires two facts that are not in an Inspect log: who ran the evaluation,
and their relationship to the model developer.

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
```

Resolution order: the `source` argument, then the eval metadata key
`eee_source`. If neither is set, the extra fails with an error naming both.
There is no default: EEE's current converter falls back to `"unknown"` /
`"third_party"`, which records a relationship nobody stated.

### Conversion functions

For users who want the records without writing files, or who post-process them:

```python
class EEELog(NamedTuple):
    schema_version: str
    """EEE schema version this output conforms to."""

    aggregate: EEEEvaluationLog
    """Aggregate record (eval.schema.json). `detailed_evaluation_results` is
    unset, because it holds the path and checksum of the instance file;
    `write_eee()` fills it."""

    instances: list[EEEInstanceLevelLog] | None
    """Instance-level records (instance_level_eval.schema.json). None if
    `instances=False` or the log was read without samples."""


def eval_log_to_eee(
    log: EvalLog,
    source: EEESource | None = None,
    *,
    instances: bool = True,
    model_developer: str | None = None,
) -> EEELog:
    """Convert an Inspect log to Every Eval Ever records in memory."""


class EEEFiles(NamedTuple):
    aggregate: str
    instances: str | None


def write_eee(
    log: EvalLog | str,
    output_dir: str,
    source: EEESource | None = None,
    *,
    instances: bool = True,
    model_developer: str | None = None,
    layout: Literal["flat", "datastore"] = "flat",
    overwrite: bool = False,
) -> EEEFiles:
    """Write Every Eval Ever files for a log.

    When `log` is a path, samples are streamed from the file rather than loaded
    at once.
    """
```

The `eee` extra is a thin wrapper over the same code:

```python
@log_extra(name="eee")
def eee(source: EEESource | None = None, instances: bool = True, ...) -> LogExtra:
    async def write(ctx: LogExtraContext) -> None:
        resolved = resolve_source(source, ctx.header)  # raises if missing
        if instances:
            async with ctx.open("_samples.jsonl") as f:  # hashes as it writes
                async for sample in ctx.samples():
                    ...
        async with ctx.open(".json") as f:
            ...  # aggregate from ctx.header, with samples checksum and row count

    return write
```

`EEEEvaluationLog` and `EEEInstanceLevelLog` are pydantic models generated from
EEE's JSON schema and vendored in Inspect at a pinned schema version. CI
validates Inspect's output against the vendored JSON schema.

## Writing a log extra

Log extras follow the same factory pattern as scorers and solvers: a decorated
factory takes the user's arguments and returns an async function that does the
work. Third-party packages register extras like other Inspect extensions, so
`"mypackage/atif"` resolves through the package's entry point.

```python
from inspect_ai.log import LogExtra, LogExtraContext, log_extra


@log_extra
def summary(include_scores: bool = True) -> LogExtra:
    async def write(ctx: LogExtraContext) -> None:
        async with ctx.open(".md") as f:
            await f.write(f"# {ctx.header.eval.task}\n\n")
            async for sample in ctx.samples():
                await f.write(f"- {sample.id}: {sample.output.completion[:80]}\n")

    return write
```

This writes `<log stem>.summary.md` next to the log.

### Types

```python
LogExtra = Callable[[LogExtraContext], Awaitable[None]]
"""Writes one extra's files for one task's log."""


class LogExtraContext(ABC):
    """Everything a log extra needs to generate its files for one log."""

    header: EvalLog
    """Log header. Samples are not loaded (`header.samples` is None); use
    `samples()`."""

    location: str
    """Location of the primary log file."""

    @abstractmethod
    def samples(self) -> AsyncIterator[EvalSample]:
        """All samples (every epoch), in log order (sample id, then epoch).

        Lazy: nothing is read until iteration starts, and samples are loaded
        one at a time. Served from memory when the run still holds them,
        otherwise streamed from `location`. Each call starts a new iteration
        and reads the samples again.
        """

    @abstractmethod
    async def sample_summaries(self) -> list[EvalSampleSummary]:
        """Sample summaries, without reading full samples."""

    @abstractmethod
    def path(self, suffix: str) -> str:
        """Output path for `suffix`: `<dir>/<log stem>.<extra name><suffix>`.

        `<dir>` is the primary log's directory at runtime, or `--output-dir`
        for `inspect log convert`. e.g. suffix ".json" ->
        "logs/2026-..._gpqa_AbC123.eee.json". A suffix may contain "/" to
        write into a per-log directory: "/1_epoch_1.json" ->
        "logs/2026-..._gpqa_AbC123.atif/1_epoch_1.json".
        """

    @overload
    def open(
        self, suffix: str, binary: Literal[False] = False
    ) -> AsyncContextManager[AsyncTextWriter]: ...
    @overload
    def open(
        self, suffix: str, binary: Literal[True]
    ) -> AsyncContextManager[AsyncBinaryWriter]: ...
    @abstractmethod
    def open(self, suffix: str, binary: bool = False) -> AsyncContextManager[Any]:
        """Open `path(suffix)` for writing (binary for images and audio).

        Supports local paths, file:// URIs and s3://. Raises if the file exists
        and overwriting is off (e.g. `inspect log convert` without
        `--overwrite`).
        """


@overload
def log_extra(func: Callable[P, LogExtra]) -> Callable[P, LogExtra]: ...
@overload
def log_extra(
    *, name: str | None = None
) -> Callable[[Callable[P, LogExtra]], Callable[P, LogExtra]]: ...
def log_extra(...):
    """Register a log extra factory.

    The registered name defaults to the function name. Factory arguments are
    recorded in the registry, which is how `log_extras` is stored in the log
    for retry and resume.
    """
```

### Design notes

- **One context argument.** Fields can be added to `LogExtraContext` later
  (e.g. a `warn()` that reaches the task display) without breaking existing
  extras. Hooks follow the same pattern with one data object per event.
- **Lazy samples.** An extra that only needs the header reads no sample data.
  Extras get one code path whether samples are in memory (`eval()`) or on disk
  (`eval_set()`, `inspect log convert`), and large logs don't have to fit in
  memory.
- **Inspect owns output paths.** Extras write only through `path()` / `open()`,
  so every file follows the `<log stem>.<extra name>...` convention that log
  listings rely on, and remote storage and overwrite policy are handled in one
  place.
- **Registration is required.** A plain undecorated function can't be passed
  to `log_extras`, because Inspect could not record it in the log for retry.
- **Why `open()` rather than returning content.** An extra that returned
  `{suffix: content}` couldn't express ordering between its files. EEE needs
  it: the aggregate record includes the checksum and row count of the samples
  file, so the samples file must be fully written first.

## The `atif` extra

Module: `inspect_ai.log.atif`. Writes one ATIF trajectory per sample and epoch,
built from the sample's events. `ATIFTrajectory` is vendored from Harbor's
pydantic models (`src/harbor/models/trajectories/`) and pinned to an ATIF
version (currently v1.8). Harbor has no Inspect converter today.

### Output files

```
logs/
  2026-12-10T10-00-00+00-00_swe_AbC123.eval
  2026-12-10T10-00-00+00-00_swe_AbC123.atif/
    django-1234_epoch_1.json
    django-1234_epoch_2.json
    images/django-1234_epoch_1_step_7.png
```

This follows ATIF's convention of a trajectory file with `images/` (and
`audio/`) beside it. A single `<stem>.atif.jsonl` with one trajectory per line
was considered; it departs from ATIF's file-per-trajectory convention and would
have to drop or inline images.

### API

```python
@log_extra(name="atif")
def atif(
    images: Literal["files", "omit"] = "files",
    subagents: Literal["embed", "files"] = "embed",
    reasoning_blobs: bool = False,
) -> LogExtra:
    """ATIF trajectory per sample and epoch, in `<log stem>.atif/`.

    Args:
        images: Write images and audio as files beside the trajectories, or
            omit them.
        subagents: Embed subagent trajectories in `subagent_trajectories`, or
            write each as its own file referenced by `trajectory_path`.
        reasoning_blobs: Include reasoning signatures and encrypted reasoning
            in `step.extra["reasoning"]` (see Reasoning).
    """


def sample_to_atif(
    sample: EvalSample, header: EvalLog | None = None
) -> ATIFTrajectory:
    """Convert one sample to an ATIF trajectory in memory.

    Media is left as references; `write_atif()` writes the files.
    """


def write_atif(
    log: EvalLog | str,
    output_dir: str,
    *,
    images: Literal["files", "omit"] = "files",
    subagents: Literal["embed", "files"] = "embed",
    reasoning_blobs: bool = False,
    overwrite: bool = False,
) -> list[str]:
    """Write ATIF files for a log. Returns the paths written."""
```

### Mapping from Inspect

Each `ModelEvent` becomes one agent step, which matches ATIF's
one-LLM-call-per-step convention.

| Inspect | ATIF |
|---|---|
| System message, sample input | `source: "system"` / `"user"` steps |
| `ModelEvent` | `source: "agent"` step: `message`, `reasoning_content`, `tool_calls`, `model_name`, `metrics` |
| `ModelUsage` | `prompt_tokens` = input + cache read + cache write; `cached_tokens` = cache read; `cost_usd`; cache-write tokens in `metrics.extra` |
| `ModelOutput` logprobs | `metrics.logprobs` |
| `ToolEvent` results | `observation.results[]` on the step that issued the calls, matched by `source_call_id` |
| `ModelEvent.tools` | `agent.tool_definitions` (OpenAI function schema) |
| Agent spans (`handoff()`, `as_tool()`) | `subagent_trajectories`, linked by `subagent_trajectory_ref` on the tool result |
| Compaction events | `context_management` system step; retained messages marked `is_copied_context` |
| User messages added mid-run | `user` steps, found by diffing successive `ModelEvent` inputs |
| Scores, sample id, epoch, task | Root `extra` (ATIF has no score field) |
| Eval id, sample uuid | `session_id`, `trajectory_id` |

Sandbox, scoring, state, store and info events are dropped. A sample without
events falls back to `sample.messages`, losing per-call metrics and timestamps;
the trajectory's `notes` field says so.

### Provider independence

ATIF is model- and provider-neutral in shape: model names are free-form,
messages are a string or `text` / `image` / `audio` parts, and `prompt_tokens`
always includes cached tokens. It leans on two conventions: tool definitions
use OpenAI's function-calling schema, and tool-call arguments must be a JSON
object (raw-string custom tools are wrapped as `{"input": "..."}`).

It is neutral by simplifying, so some Inspect content has no place in it:

| Inspect | ATIF |
|---|---|
| Reasoning signatures, redacted or encrypted reasoning | Plain-string `reasoning_content` only (see Reasoning) |
| Server-side tool use (`ContentToolUse`) | No equivalent; `extra` or a synthetic tool call |
| Documents and PDFs (`ContentDocument`), video | Not supported |
| Citations, provider data blocks (`ContentData`) | Not supported |

ATIF suits analysis, viewing, SFT and RL datasets; it cannot replay a
conversation to a provider exactly. The converter puts what it can't map into
`extra` rather than dropping it.

### Reasoning

Inspect keeps each thinking block as an ordered `ContentReasoning` part
(`reasoning`, `summary`, `signature`, `redacted`). ATIF gives a step one string,
`reasoning_content`, plus `reasoning_effort`, and has no reasoning content
part.

| Case | Inspect holds | `reasoning_content` | Lost unless kept in `extra` |
|---|---|---|---|
| Readable thinking (Claude, DeepSeek-R1, Qwen, Gemini) | `reasoning` text, often a `signature` | The text | Signature |
| Summarized (OpenAI o-series, GPT-5) | `redacted=True`, encrypted `reasoning`, readable `summary` | The summary, never the blob | Blob; that it is a summary |
| Fully redacted (Anthropic `redacted_thinking`) | `redacted=True`, blob, no summary | Unset | That reasoning happened |
| Several blocks interleaved with tool calls | Ordered blocks | All blocks joined | Boundaries and positions |

Rules:

1. `reasoning_content` holds readable text only: `reasoning` if not redacted,
   else `summary`, else unset. Blocks are joined with a blank line. Encrypted
   data never goes here.
2. `step.extra["reasoning"]` is always written, one entry per block:
   `{"kind": "raw" | "summary" | "redacted", "index": 0, "has_signature": true}`.
   `index` is the block's position among the message's content parts.
3. `reasoning_blobs=True` adds `signature` and the encrypted `reasoning` to
   each entry, for exact provider replay.
4. `reasoning_effort` comes from the `ModelEvent`'s generate config. A token
   budget goes in `step.extra["reasoning_budget"]`, not the float field (which
   ATIF defines as a score). Reasoning tokens go in
   `metrics.extra["reasoning_tokens"]`; `completion_tokens` already includes
   them.

## Public API summary

| Name | Module |
|---|---|
| `log_extras` argument | `eval`, `eval_async`, `eval_set`, `eval_retry`, `eval_retry_async` |
| `--log-extra`, `-L`, `--log-extra-config` | `inspect eval`, `inspect eval-set`, `inspect eval-retry` |
| `inspect log convert --to <extra>` | CLI |
| `LogExtra`, `LogExtraContext`, `log_extra` | `inspect_ai.log` |
| `eee`, `EEESource`, `EEELog`, `EEEFiles`, `eval_log_to_eee`, `write_eee`, `EEEEvaluationLog`, `EEEInstanceLevelLog` | `inspect_ai.log.eee` |
| `atif`, `ATIFTrajectory`, `sample_to_atif`, `write_atif` | `inspect_ai.log.atif` |

## Build order

1. EEE conversion (`eval_log_to_eee`, `write_eee`) with schema validation in
   CI. No runtime changes.
2. `LogExtraContext`, `@log_extra`, the registry, and
   `inspect log convert --to <extra>`.
3. `log_extras` on `eval()` / `eval_set()` / `eval_retry()`, CLI flags, storage
   in `EvalConfig`, listing exclusion.
4. The `atif` extra, once EvalEval confirms ATIF for trajectories.

## Open questions

### Inspect

1. **Older readers.** Older Inspect versions (and tools that copied
   `is_log_file()`) would list `*.eee.json` as logs. Check whether they skip an
   unreadable `.json` file or error. If they error, consider prefix naming
   (`eee_<stem>.json`), which no Inspect version matches.
2. **Listing exclusion.** `LogExtraContext.path()` guarantees the
   `<log stem>.<extra name>...` naming, but listings still need to recognize
   those files without loading every extra's entry point (e.g. treat a `.json`
   file as an extra when its name is a sibling log's stem plus `.<name>`).
3. **Streaming `.json` logs.** `.eval` files support per-sample reads. Check
   whether `.json` logs can stream samples; if not, `samples()` on a `.json`
   log costs a full read when iteration starts.
4. **Recording failures.** Whether a failed extra is recorded in the log
   (a public log schema change) or only reported as a warning.
5. **CLI config.** Whether `-L` is worth adding, or provenance comes only from
   eval metadata and env vars.

### EvalEval (EEE)

1. **Converter ownership.** Does EEE move its converter into Inspect and
   deprecate its copy, or keep it for logs from older Inspect versions?
2. **Schema versioning.** How often EEE's schema changes and whether it is
   backward compatible. Decides whether Inspect pins one version or supports
   several.
3. **Evaluation identity.** EEE's `evaluation_id` is `dataset/model/timestamp`.
   Should it include the Inspect `eval_id` so retries and eval sets join
   cleanly?
4. **Instance content.** Do instance rows carry full message lists, or only
   input, output and score, leaving full trajectories to ATIF?
5. **Linking rows to trajectories.** EEE's instance schema has no field that
   references an ATIF file.
6. **Publishing.** A later `inspect log publish eee` that opens the datastore
   PR on HuggingFace. Explicit and opt-in only; out of scope here.

### Harbor (ATIF)

1. **Summary vs raw reasoning.** ATIF can't tell full reasoning from a summary,
   which matters for SFT and RL data. Propose `reasoning_kind: "raw" |
   "summary"` on the step.
2. **Interleaved reasoning.** Propose a `reasoning` content-part type so block
   order survives.
3. **Agent identity.** Whether `agent.name` / `agent.version` should be the
   Inspect solver or agent name with the Inspect version, or user-supplied.
4. **Handoffs.** `as_tool()` subagents embed cleanly; confirm how handoffs that
   return control mid-conversation should be represented.
