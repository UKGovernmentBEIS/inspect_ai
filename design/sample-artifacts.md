# Sample Artifacts

## Overview

A sample artifact is a named piece of binary data that code running in a
sample stores with that sample's record in an `.eval` log: a git bundle, a
model checkpoint, a large file the agent produced. While the sample runs, the
code writes, replaces or deletes its artifacts through a sample-scoped handle,
`sample_artifacts()`, and Inspect keeps them in a local staging directory
beside the log's sample buffer, not in the log. When the sample's record is
written to the log, its artifacts are written into the `.eval` zip with it, as
members of their own outside the sample's JSON. The record carries only a
small listing (name, size, SHA-256), so reading samples, listing logs and
opening the viewer never load artifact content.

After the run the content is read back by sample and name: from a sample read
from the log, through a log reading function, through `inspect log artifacts`,
or, while a log is re-scored, through the same `sample_artifacts()` handle in
the scorer. Every operation that keeps, copies or drops a sample record (a
retry that reuses it, re-scoring, `write_eval_log`, shard merge, recovery,
exclusion) keeps, copies or drops its artifacts with it. `.json` logs cannot
hold artifacts, and writing one to a run that logs as `.json` raises an error
the caller can catch. The viewer lists a sample's artifacts without showing
their content, and the docs steer users who store large data in sample
metadata to artifacts instead.

## Why

People want to keep large data with a sample. Today the only per-sample places
for it are `metadata` and the `store`, both part of the sample's JSON, and
users have put hundreds of MB there (Ransom's report, 2026-12-14). Every
reader of the sample then pays for it: `read_eval_log_sample`, the viewer's
sample load, data frames, re-scoring, retries that reuse the record, and the
sample buffer that serves live viewing. Data that is binary (a tarball, a git
bundle) also has to be encoded into JSON to get there.

The first consumer is inspect_swarm. Its git channel
(`design/swarm-git-channel.md`, "The saved hub", step 5) and its git-backed
filesystem (`design/swarm-git-filesystem.md`, "The hub's history is saved with
the sample", step 4) both save the swarm's shared git repository (every
pushed commit, every branch, the push records) with the sample, as one binary
part of the `.eval` log, written by the swarm's host process after the swarm's
final write whichever way the swarm ends. They read it back from an `EvalSample`
read from the log, or from the scored sample while a log is re-scored
(`swarm_diff()`); they need not read it during the sample's own run; a `.json`
log records the outcome `unsupported`; a failure to save does not fail the
sample. Both designs wait on this one.

Ransom's decisions (2026-12-14): the data is stored alongside the log until
the sample completes and then stored in the log, which avoids making frequent
changes perform well; update performance for the stored data is not
important; the mechanism is general, with the git repository as its
motivating instance, not a git feature.

## Goals and non-goals

Goals:

- A public API to write, replace, delete and list a sample's artifacts from
  code running in the sample, and to read them back after the run and while
  re-scoring.
- Artifacts are stored in the `.eval` zip outside the sample's JSON; default
  sample reads, log listings and the viewer never read their content.
- A sample record and its artifacts move as one unit through every path that
  writes, copies, keeps or drops a record.
- Clear, catchable refusal where artifacts cannot be kept: `.json` logs, runs
  that do not log samples.
- A listing of artifacts in the viewer and on the command line.
- Guidance away from large metadata.

Non-goals:

- Fast or incremental updates while the sample runs. A write replaces the
  whole artifact; a large artifact written repeatedly is copied each time.
- Reading an artifact from the log while its sample is still running. Code in
  the sample reads its own staged copy; other processes (the live viewer, the
  control channel) see nothing until the record is written.
- Showing or downloading artifact content in the viewer.
- Streaming reads, partial reads, or reading into a file without holding the
  content in memory.
- Artifacts in `.json` logs.
- Migrating existing large metadata into artifacts.

## Current behaviour

### Where per-sample data goes

`EvalSample` (`src/inspect_ai/log/_log.py`) holds everything Inspect keeps
about a sample in one JSON document: messages, output, scores, `metadata`,
`store`, `events`, and `attachments`, the content-deduplicated strings that
condensing pulls out of events and messages (`attachment://<hash>`
references). Two existing field names rule out obvious names for this
feature: `attachments` (deduplicated strings) and `files` (the dataset's files
copied into the sandbox). Nothing in Inspect stores binary data with a sample.

### Who would use it

In this repo and the satellite checkouts, the only planned use of per-sample
binary data is inspect_swarm's saved git repository, described in its two
designs above: one artifact per sample, written once near the end of the
sample from the host process (not from inside a sandbox), from a file the
swarm creates on the host (a bundle or similar), read back with `git` after
the run. Nothing in inspect_ai, inspect_evals, inspect_scout or inspect_flow
writes binary data per sample today. The design therefore supports content
given as bytes or as a local file path, any number of artifacts per sample up
to a fixed cap, and whole-artifact reads; everything else (streams, sandbox
paths, partial reads) is refused by the signatures.

### The `.eval` writer

An `.eval` log is a zip. During a run, `ZipLogFile`
(`src/inspect_ai/log/_recorders/eval.py`) builds it in a local temporary file
opened in append mode, and each flush copies that file to the destination:
an atomic local write, a whole upload for most remote filesystems, or, on S3,
a composed upload that copies the already-uploaded prefix server-side and
uploads only the new bytes (`design/s3-incremental-log-flush.md`).

Members are written once; a later member under the same name supersedes the
earlier one, and readers resolve a name to its last entry. A sample is the
member `samples/{id}_epoch_{epoch}.json` (`_sample_filename`); the latent
chunked shape (`src/inspect_ai/log/_recorders/chunked/format.py`) reserves the
prefix `samples/{id}_epoch_{epoch}/`. Readers enumerate samples as members
under `samples/` ending in `.json` (`_read_log`, `_recover/_read.py`), shard
planning (`log/_shards/_plan.py`) refuses any `samples/` member that is not a
sample name, and tamper-check (`log/_tamper_evident/_tamper_check.py`) flags
`samples/*.json` members the eval did not write.

Several writer operations keep or drop members by sample:

- `seed_from_prior_log()` copies a prior attempt's log for a retry, prunes
  the samples outside the attempt's keep-set from the central directory, and
  rewrites the copy when excluded sample bodies would otherwise reach the
  destination as dead bytes (`design/retry-seeded-attempt-log.md`).
- `prune_samples()` drops sample members and their summaries.
- A re-run of a sample (a requeue, a seeded sample run again) writes a
  superseding member under the same name.
- `compact()` rewrites the temp zip without dead bytes at a successful finish
  when they are a large enough fraction of the file.

### How records are written and copied

The sample runner (`src/inspect_ai/_eval/task/run.py`) builds the sample's
`EvalSample` after scoring and logs it through `TaskLogger.complete_sample()`
or `complete_sample_streaming()` (`src/inspect_ai/_eval/task/log.py`), which
call the recorder's `log_sample()` or `log_sample_streaming()`. A failed
attempt that `retry_on_error` retries logs no record; its error is carried to
the next attempt, which reuses the sample's uuid. With `log_samples=False`
no sample record is written.

Writing a whole `EvalLog` to an `.eval` file (`write_eval_log`,
`EvalRecorder.write_log`) runs the same recorder: `log_init`, `log_sample` per
sample, `log_finish` (`_write_eval_log_with_recorder`). Header-only writes
(`edit_eval_log` persisted, tag and metadata edits) replace `header.json` and
keep every other member (`_replace_eval_header_in_place`,
`_rewrite_eval_zip_with_new_header`).

Re-scoring (`inspect score`, `src/inspect_ai/_cli/score.py`) reads samples
from the source log and either streams them into a recorder for the output
file (`--stream`) or scores the whole log and writes it with `write_log`; the
output may be the source file itself. `score_async()`
(`src/inspect_ai/_eval/score.py`) builds a `TaskState` from each `EvalSample`,
binds that state's store as the current one (`init_subtask_store`), and runs
the scorers.

### Staging precedent

Inspect already keeps per-sample data beside a log while it is being written:
the sample buffer database, one per process, under Inspect's local data
directory keyed by log location (`resolve_db_dir()`, `sample_buffer_dbs()` in
`log/_recorders/buffer/database.py`), whose files a later process removes when
the owning process has died (`cleanup_sample_buffer_databases`), and the
optional shared filestore under the log directory's `.buffer/`.

### Checkpointing

A checkpoint (`src/inspect_ai/util/_checkpoint/`) writes host-side context
files (tracked agent state, events, store) and backs them up with restic on
the host, alongside the sandbox snapshots; resume and `retry_on_error` restore
the latest committed checkpoint (`docs/checkpointing.qmd`). Data outside those
files and the configured sandbox paths is not restored.

## Design

### Data model

```python
class SampleArtifact(BaseModel):
    """An artifact stored with a sample."""

    name: str
    """Name, unique within the sample."""

    size: int
    """Size of the content in bytes."""

    sha256: str
    """SHA-256 of the content, lowercase hex."""
```

`EvalSample` gains `artifacts: list[SampleArtifact] | None = None`, the
sample's listing, sorted by name, `None` when the sample has none. It is part
of the sample's JSON and of every sample read; the content never is. Both
`SampleArtifact` and the field are exported from `inspect_ai.log`.

An `EvalSample` read from an `.eval` log remembers, outside its serialized
fields, the log it was read from; that source is how its artifacts are read
and copied (below). An `EvalSample` built in memory, parsed from JSON, or read
from a `.json` log has no source.

### The sample-scoped API

In `inspect_ai.util`:

```python
def sample_artifacts(sample: EvalSample | None = None) -> SampleArtifacts:
    """Artifacts of the current sample, or of a sample read from a log."""


class SampleArtifacts:
    def list(self) -> list[SampleArtifact]: ...

    async def read(self, name: str) -> bytes: ...

    async def write(self, name: str, data: bytes | os.PathLike[str]) -> SampleArtifact: ...

    async def delete(self, name: str) -> None: ...


class ArtifactsUnsupportedError(RuntimeError):
    """The current run's log cannot hold sample artifacts."""
```

`sample_artifacts()` with no argument returns the handle of the sample whose
context the caller runs in: a sample being run (its solvers, agents, tools,
scorers and cleanup) or a sample being re-scored. Called outside any sample it
raises `RuntimeError`, as `store()` does. With an `EvalSample` it returns a
read-only handle on that sample's stored artifacts.

| Context | `list()` | `read()` | `write()` / `delete()` |
| --- | --- | --- | --- |
| Sample running, `.eval` log with samples | current set | the latest staged content | allowed |
| Sample running, `.json` log or `log_samples=False` | empty | `KeyError` | `ArtifactsUnsupportedError` |
| Sample being re-scored | stored listing | stored content | `RuntimeError` (read-only) |
| `sample_artifacts(eval_sample)` with a source | stored listing | stored content | `RuntimeError` (read-only) |
| `sample_artifacts(eval_sample)` without a source | stored listing | `ValueError` naming the sample | `RuntimeError` (read-only) |

`write()` stores `data` under `name`, replacing any artifact of that name;
`bytes` are the content, and a path names a local file on the host whose
content is copied at the time of the call (a later change to the file has no
effect). A `str` is refused with `TypeError`, so text and paths are never
confused. `delete()` of a missing name raises `KeyError`, as does `read()`.
`read()` of stored content verifies its size and SHA-256 against the listing
and raises `ValueError` naming the log, sample and artifact on a mismatch.

A write either completes or leaves the artifact as it was: a cancelled or
failed write, or a process killed during one, never leaves partial content
under the name. Writes, deletes and reads from concurrent tasks in one sample
are each atomic; between two writes of one name, the one that completes last
wins.

A sample's artifacts are the ones present when its record is built. A write
after that point (a background task that outlives the sample) raises
`RuntimeError`. A writer that must save on every exit, as the swarm does after
its final write, writes in a cleanup path the sample waits for (a `finally`
under a shielded cancel scope), which runs before the record is built.

A `.json` run raises at the first `write()`, not at the end of the sample, so
a caller can record that artifacts are unsupported, as the swarm's `git_final`
and `fs_final` do, and carry on.

### Names and limits

- A name is 1 to 128 characters from `A-Z a-z 0-9 . _ -`, starting with a
  letter or digit. Other names raise `ValueError` at `write()`. The rule keeps
  every name safe as a file name on any platform for `inspect log artifacts
  --extract`, and names never appear in zip member paths (below).
- At most 1,000 artifacts per sample, which bounds the listing in the sample's
  JSON. The 1,001st `write()` of a new name raises `ValueError`.
- No size limit. Members are written with ZIP64, so an artifact can exceed
  4 GiB; the limits are the staging disk and the log's storage. The cost of
  large artifacts on flushes is under Compatibility.

### Staging while the sample runs

While a sample runs, each artifact is a file in a staging directory on the
local disk of the process running the sample, under Inspect's local data
directory beside the sample buffer database and keyed the same way, by log
location and process id. Within it each sample attempt has a directory of its
own. Nothing about staging is visible in the log, the sample buffer, or the
control channel. (Where staging lives is Open question 1.)

- An attempt starts with no artifacts, unless it resumes from a checkpoint
  (below). A `retry_on_error` retry, a requeued sample's re-run, and a
  re-run in a retry attempt each start a new attempt.
- When the attempt ends, its staging directory is removed, whether or not a
  record was logged.
- When the log is finished or discarded, the process's staging for that log
  is removed.
- Staging left by a process that died is removed by the same stale-process
  cleanup that removes its sample buffer databases.

### Into the log when the record is written

When a sample's record is logged to an `.eval` log, its staged artifacts are
written into the log's temp zip and the record's `artifacts` listing is set
from them. This happens on every path that logs a record, from memory or
streaming, for a successful sample or an errored one, so a sample that fails
still keeps what it saved (the swarm saves "whichever way the swarm ends").
An attempt that ends without a record being logged (a failed attempt that
`retry_on_error` retries, or any other end that writes no record) loses its
staged artifacts with its staging directory.

Moving the content compresses it into the temp zip off the event loop; other
samples keep running meanwhile. The staging directory is removed only after
the content is in the temp zip. If writing an artifact into the zip fails, the
error fails the sample's logging as any recorder write failure does today.

### Stored layout

An artifact's content is a zip member named

```
artifacts/{id}_epoch_{epoch}/{sha256}
```

where `{id}_epoch_{epoch}` is rendered exactly as in the sample's own member
name and `{sha256}` is the content's lowercase hex digest. Members use the
log's normal compression and ZIP64.

- The member lives outside `samples/`, so no existing reader, shard planner
  or tamper check mistakes it for a sample, and the chunked shape's
  per-sample prefix stays free.
- The user's name appears only in the listing, never in a member path, so a
  name cannot reach outside the prefix.
- Naming by digest makes a record's members unambiguous under the format's
  last-entry-wins rule: a re-run that writes different content under the same
  artifact name produces a different member, and a stale member can never be
  read as the new record's content. Two artifacts of one sample with equal
  content share one member.
- The prefix ties every member to one sample key, so every operation that
  selects members by sample (seeding, pruning, compaction) can select a
  sample's artifacts with it.

The set of members a record owns is exactly the members its listing names
under its key. Any other member under `artifacts/` is dead: readers never
serve it, and the writer removes it from the central directory whenever it
writes, supersedes or prunes the record that left it behind, so compaction
reclaims its bytes.

### Paths that write, copy, keep or drop a record

One guarantee covers all of them: **a sample record in an `.eval` log and the
members its listing names are one unit.** Wherever a record is written, its
artifacts are in the same log with the listed sizes; wherever a record is
dropped or superseded, the members only it named leave the central directory
with it; and an operation that must not let excluded sample bodies reach the
destination (a restricted retry seed) does not let their artifacts reach it
either. Concretely:

- **Writing a record to an `.eval` log** (the recorder's `log_sample` and
  `log_sample_streaming`, so `write_eval_log`, re-scoring output, and any
  other whole-log write): each listed member already present in the
  destination's temp zip under the record's key is kept; any other is copied
  from the record's source log, raw, without recompression. A record with a
  non-empty listing and no source, or whose source lacks a listed member,
  raises `ValueError` naming the sample and artifact, and nothing is written
  for that sample. Writing to the file the sample was read from (`inspect
  score` over its input) reads from the source before the destination is
  replaced.
- **Header-only writes** (`edit_eval_log` persisted, tag and metadata edits)
  keep every member, artifacts included.
- **Retry attempts** (`eval_retry`, eval-set passes, in-process task
  retries): a seeded attempt keeps each reused record's artifacts; a restricted
  seed drops the excluded samples' artifacts as it drops their bodies, before
  any destination write; a re-run supersedes the record and its artifacts.
  A prior log in another format or held in memory is re-logged sample by
  sample and follows the first rule.
- **Requeue** (`inspect ctl sample requeue`): the re-run's record supersedes
  the prior record and its artifacts, even if the re-run writes none.
- **Shard merge** (`inspect log merge-shards`): the merged log holds each
  merged record's artifacts.
- **Recovery** (`inspect log recover`): a record already flushed to the log
  keeps its artifacts; a record reconstructed for a sample in flight has none
  (its staging belonged to the dead process).
- **Exclude and zero** (`inspect log exclude`, `inspect log zero`): a record
  that stays keeps its artifacts; an excluded record's are dropped with it.
- **Chunked conversion** (`inspect log convert-chunked`): the chunked record
  keeps the same listing and members.
- **Conversion to `.json`** (`inspect log convert --to json`,
  `write_eval_log` to a `.json` path): a sample with a non-empty listing
  raises `ValueError` naming it, before anything is written. A user who wants
  the `.json` without the artifacts sets `sample.artifacts = None` first.

### Reading after the run

```python
def read_eval_log_sample_artifact(
    log_file: str | Path | EvalLogInfo,
    id: str | int,
    epoch: int,
    name: str,
) -> bytes: ...

async def read_eval_log_sample_artifact_async(...) -> bytes: ...
```

These read one artifact of one sample, reading the sample's listing and then
only the member it names. A missing sample raises `IndexError`, as
`read_eval_log_sample` does; a missing name raises `KeyError`; a size or
digest mismatch raises `ValueError`. They accept local paths, `file://` URIs
and remote URLs like the other log readers.

`sample_artifacts(eval_sample).read(name)` does the same for a sample already
read: from `read_eval_log`, `read_eval_log_sample`, `read_eval_log_samples`,
or the samples of the `EvalLog` that `eval()` returns. Inside a running eval,
the `EvalSample` handed to hooks and scanners has not been written to the
destination yet and has no source; reading through it raises `ValueError`.

### Re-scoring

While `score_async()` (and so `inspect score`) scores a sample, the
no-argument `sample_artifacts()` handle is bound to the `EvalSample` being
scored: `list()` and `read()` serve its stored artifacts from its source log,
and `write()` and `delete()` raise `RuntimeError`. Scorers therefore read
artifacts the same way in the sample's own run (the staged copy) and in a
re-scoring run (the stored copy), which is what `swarm_diff()` needs. The
re-scored record keeps its listing, and the output log carries its artifacts
by the first rule above, whether the output is a new file or the input.

### `.json` logs and runs that do not log samples

A `.json` log never holds artifacts. In a run whose log is `.json`, or that
runs with `log_samples=False`, `write()` raises `ArtifactsUnsupportedError`
and nothing is staged. The listing of a sample read from a `.json` log is
always `None`; a `.json` file whose sample JSON lists artifacts (written by
hand) is refused at read with `ValueError`, since no content can back it.

### Checkpoints

A checkpoint captures the sample's staged artifacts with its host-side context
files, and a resume (including a `retry_on_error` retry that restores a
checkpoint) restores exactly the artifacts present at the committed checkpoint
it restores. Artifacts written after the last committed checkpoint are lost
with the attempt, like any other state written after it. A large artifact
unchanged between checkpoints costs little, since restic stores only changed
data. (Whether this belongs in the design is Open question 2.)

### Viewer and command line

- **Viewer.** The sample view lists the sample's artifacts (name and size)
  with the sample's other details. It does not read or offer their content.
  The viewer reads the listing from the sample JSON it already loads, so the
  generated TypeScript types gain the new field and nothing else.
- **`inspect log artifacts LOG_FILE`** lists every sample's artifacts (sample
  id, epoch, name, size, SHA-256) from the samples' listings, without reading
  content; `--id` and `--epoch` narrow it to one sample. With `--extract NAME
  --id ID --epoch N` it writes one artifact's content to `--output PATH`
  (default `./NAME`), refusing to overwrite an existing file. `--json` prints
  the listing as JSON.
- **`inspect log dump`** prints the listing as part of each sample, as it
  prints every other field.

### Steering away from large metadata

- The docs gain a "Sample Artifacts" section in the eval logs page, and the
  sections on sample metadata and the store say to keep large data out of them
  and point to it.
- When a logged sample's `metadata` or `store` serializes to more than 10 MiB,
  Inspect logs one warning per task naming the sample, the field and its size,
  and pointing to sample artifacts. The record is written unchanged; the
  warning never fails a sample.

### Guarantees

1. Sample JSON never contains artifact content; reading samples, summaries,
   headers or listings never reads an artifact member.
2. A record and the members its listing names are one unit through every path
   above; a reader that finds a record finds its artifacts, with the listed
   size and digest.
3. A record's artifacts are the ones present when the record is built; a
   staged artifact never reaches the log without the record it belongs to.
4. A write is atomic, and staged data never outlives the attempt, the log, or
   (through stale-process cleanup) a dead process.
5. Where artifacts cannot be kept, the API says so with a typed error at the
   first write, never by silently dropping data.
6. Content read back is verified against the listing's size and SHA-256.

## Alternatives considered

**Large data in metadata or the store, made cheaper to read.** Readers could
skip large fields (the chunked shape already splits `metadata.json` out of
the shell). That would keep binary data JSON-encoded, keep it in the sample
buffer and in every streaming write, and still leave readers that want the
whole sample paying for it. A separate member with a listing is simpler and
fits binary data.

**Write artifacts into the log as soon as the sample writes them.** Each write
would add a member to the temp zip, which every later flush copies, and a
frequently updated artifact would leave a dead member per update. Ransom
ruled this out (2026-12-14): staging until the record is written avoids
making updates perform well.

**Stage in the log directory, beside the log file** (as the shared buffer
filestore's `.buffer/` does). It would survive a crash of the machine and be
visible to other machines. For a remote log directory every write would be an
upload and every completion a download back into the local temp zip, and
crashed runs would leave remote objects to clean up. Local staging does
neither; it is lost only with the process, and checkpointing covers the
process loss that matters (Open question 1).

**Name members by the artifact's name** (`artifacts/{id}_epoch_{epoch}/{name}`).
Readable in a zip tool, but a re-run with different content under the same
name would rely on last-entry-wins, and user text would reach zip paths. Digest
names avoid both, and the listing gives the names.

**One log-wide, content-addressed pool** (`artifacts/{sha256}`), deduplicating
across samples. Pruning, seeding and compaction would then need reference
counts over every live record's listing instead of selecting by sample key.
Equal content across samples is not a case the known use has.

**Keep the listing out of the sample JSON, in a per-sample sidecar member.**
Readers would need a second member to know a sample has artifacts, and every
path that copies or drops records would have two members to keep in step. A
listing of at most 1,000 short entries is small enough to live in the record.

**Accept streams and sandbox paths in `write()`.** The known use writes a file
it created on the host; a stream or a sandbox path adds surface nobody uses
yet. A caller with data in a sandbox reads it out first.

**Name the feature "attachments" or "blobs".** `attachments` is an existing
`EvalSample` field with another meaning; "blob" collides with git's object
type in the motivating use. "Artifact" is the term users know from CI and
experiment trackers for a run's stored outputs.

**Store `.json` logs' artifacts beside the file.** A `.json` log is one
self-contained document; a companion directory would break that and every tool
that copies the file. The swarm designs already expect `unsupported`.

## Compatibility and migration

No migration required: existing logs have no listing, and every reader treats
a missing listing as no artifacts.

- **Log format.** `.eval` gains `artifacts/` members and `EvalSample` gains an
  optional field; no format version change. An older Inspect reading a newer
  log ignores the field (the sample model ignores unknown fields) and the
  members (it enumerates only `samples/`, `_journal/` and the known
  top-level members). An older Inspect that rewrites such a log through its
  recorder (re-scoring, `write_eval_log`) drops the listing and the members,
  since it does not know them; a retry it seeds from such a log by byte copy
  keeps reused records verbatim and keeps every `artifacts/` member, those of
  excluded samples included, because it selects only `samples/` members by
  sample. That is the limitation any newer format element has under an older
  writer. Header-only edits by an older Inspect keep the members.
- **JSON schema and TypeScript types.** `inspect log schema` and the viewer's
  generated types gain `SampleArtifact` and `EvalSample.artifacts`; the change
  lands in the ts-mono submodule with the viewer listing.
- **Public API.** New: `sample_artifacts`, `SampleArtifacts`,
  `ArtifactsUnsupportedError` in `inspect_ai.util`; `SampleArtifact` and
  `read_eval_log_sample_artifact[_async]` in `inspect_ai.log`; the
  `inspect log artifacts` command. Changed behaviour: converting or writing an
  `.eval`-sourced sample with artifacts to `.json` raises instead of writing.
- **Cost of large artifacts.** Once an artifact is in the temp zip, each later
  flush of the log carries it: a local log's flush copies the whole temp file,
  most remote filesystems upload the whole log, and S3 uploads only bytes
  added since the last flush. A run with many large artifacts on a local or
  non-S3 remote log directory pays that copy on every flush; raising
  `log_buffer` lowers it. Reading an artifact reads only its member.
- **Downstream.** inspect_swarm's saved-hub and saved-history steps use the new
  API and raise their `inspect-ai` floor to the release that has it. Data
  frames, Scout and the viewer's sample list are unchanged.

## Security

- **Content** comes from code in the sample, which may write model output or
  sandbox output into an artifact. Inspect never parses, decompresses as an
  archive, or executes it; it copies bytes and computes a digest. The viewer
  does not render it. `--extract` writes it to a file the user names and
  refuses to overwrite.
- **Names** come from the same code. The name rule keeps them to a safe
  character set, and names never form zip member paths or staging paths
  beyond a single validated file name, so a name cannot escape the staging
  directory, the member prefix, or `--extract`'s default output directory.
- **Paths given to `write()`** are read with the host process's permissions,
  as any file the sample's own code opens is; Inspect adds no access the
  caller did not already have. Sandbox paths are not accepted.
- **Logs from others.** A log's listing and members are untrusted on read:
  readers verify size and digest before returning content, refuse a listing
  entry whose name breaks the name rule or whose digest is not 64 lowercase
  hex characters, and resolve members only by the digest the listing gives,
  under the record's own key. A crafted log can make a read fail but cannot
  make it return content other than what the listing's digest names.
- **Tamper evidence.** Tamper-evident logs protect a sample's events and the
  set of samples, not other sample fields ([What Is Not
  Protected](../docs/tamper-evident-logs.qmd#what-is-not-protected)), so they
  protect neither the listing nor the content. The digest detects corruption,
  not a coordinated edit of a member and its listing.
- **Staging** is under the user's local data directory, created with the same
  permissions as the sample buffer's files.
- **Size.** Nothing caps artifact size; a sample can fill the staging disk or
  the log's storage, as it can today with metadata.

## Test environment

No new CI job or secret. Remote-log behaviour is tested against the existing
`mock_s3` fixture (moto, no network). Checkpoint capture and restore of
artifacts are tested with the existing checkpoint tests under
`tests/checkpoint/`, which the `slow-tests` job's `checkpoint` area already
runs when `src/inspect_ai/util/_checkpoint/**` or `tests/checkpoint/**`
change. No model provider or Docker test is needed beyond those.

## Implementation plan

1. **Format and readers.** `SampleArtifact`, `EvalSample.artifacts`, the
   member layout and name rule, a sample's source on read, read-only
   `sample_artifacts(eval_sample)`, `read_eval_log_sample_artifact[_async]`,
   `.json` refusal of a listing at read, digest verification; regenerate the
   JSON schema and TypeScript types. Files: `src/inspect_ai/log/_log.py`,
   `src/inspect_ai/log/_recorders/eval.py`, `src/inspect_ai/log/_recorders/json.py`,
   `src/inspect_ai/log/_file.py`, `src/inspect_ai/log/__init__.py`,
   `src/inspect_ai/util/_artifacts.py`, `src/inspect_ai/util/__init__.py`,
   the ts-mono submodule (types only), tests under `tests/log/`.
2. **Writing in a sample.** Staging and its cleanup (attempt end, log end,
   stale processes), `write`/`delete`/`list`/`read` in a running sample,
   `ArtifactsUnsupportedError`, moving staged artifacts into the temp zip when
   a record is logged (memory and streaming paths), superseding and pruning
   a record's members, seeded retries and compaction. Files:
   `src/inspect_ai/util/_artifacts.py`, `src/inspect_ai/_eval/task/run.py`,
   `src/inspect_ai/_eval/task/log.py`, `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/log/_recorders/recorder.py`,
   `src/inspect_ai/log/_recorders/buffer/database.py`, tests in
   `tests/log/` and `tests/test_eval.py`.
3. **Carrying records.** Copying members from a record's source on write
   (`write_eval_log`, re-scoring output), binding `sample_artifacts()` while
   re-scoring, `.json` conversion refusal, shard merge, recovery, exclude and
   zero, chunked conversion. Files: `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/_eval/score.py`, `src/inspect_ai/_cli/score.py`,
   `src/inspect_ai/_cli/log.py`, `src/inspect_ai/log/_shards/`,
   `src/inspect_ai/log/_recover/`, `src/inspect_ai/log/_disposition.py`,
   `src/inspect_ai/log/_recorders/chunked/convert.py`, tests.
4. **Checkpoints.** Capturing staged artifacts in the host context and
   restoring them on resume. Files: `src/inspect_ai/util/_checkpoint/checkpointer_impl.py`,
   `src/inspect_ai/util/_checkpoint/hydrate.py`,
   `src/inspect_ai/util/_checkpoint/_layout/host_context.py`,
   `tests/checkpoint/`.
5. **Surfaces and guidance.** `inspect log artifacts`, the viewer listing
   (ts-mono, landed with the land-ts-mono procedure), docs
   (`docs/eval-logs.qmd` and the metadata and store sections), and the large
   metadata/store warning. Files: `src/inspect_ai/_cli/log.py`, ts-mono,
   `docs/`, `src/inspect_ai/_eval/task/log.py`.

Steps 1 to 3 are what inspect_swarm needs; 4 and 5 can follow in either order.

## Open questions

1. **Where should artifacts be staged while the sample runs?**

   What I found: the `.eval` log is assembled in a local temp file whatever
   the log directory, so staged content ends up on local disk anyway. Inspect
   already keeps per-log, per-process data locally (the sample buffer
   database, cleaned up after a dead process) and optionally in the log
   directory (`.buffer/`, for live viewing across machines).

   Options:
   - (a) Local, beside the sample buffer database (this design). No remote
     traffic until the record is written; lost if the machine dies, as the
     in-flight sample is, unless checkpointed.
   - (b) In the log directory beside the log file. Survives the machine; costs
     an upload per write and a download per completion on remote log
     directories, and leaves remote objects after a crash.

   Recommendation: (a). "Alongside the file" is read here as "beside the log
   being written, not in it"; (b) adds transfer and cleanup for no reader.

   Confidence: low, because your wording ("stored alongside the file") may
   have meant the log directory, option (b).

2. **Should checkpoints capture staged artifacts?**

   What I found: checkpoints restore the store and events; without capture, a
   resumed sample silently loses artifacts written before its checkpoint. The
   swarm writes its artifact once at the end, so it would not notice either
   way. Restic stores unchanged content once.

   Options:
   - (a) Capture and restore them (this design, step 4).
   - (b) Do not; document that a resumed sample starts with no artifacts.

   Recommendation: (a), as its own step after the three the swarm needs, so a
   resume never drops data the sample saved.

   Confidence: high.

## Not this design

- Recovering staged artifacts of a crashed process into `inspect log recover`'s
  reconstructed records.
- Artifact content in the viewer (download, preview) and a content type in the
  listing.
- Streaming or ranged reads, and reading an artifact straight into a file.
- Writing artifacts while re-scoring.
- A cap on artifact size, per sample or per log.
- Avoiding the whole-file copy that local and non-S3 remote flushes make,
  which large artifacts make more expensive.
- Artifact columns in data frames.
- Moving large existing metadata into artifacts in old logs.
