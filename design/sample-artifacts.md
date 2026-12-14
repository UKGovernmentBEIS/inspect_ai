# Sample Artifacts

## Overview

A sample artifact is a named piece of binary data that code running in a
sample stores with that sample's record in an `.eval` log: a git bundle, a
model checkpoint, a large file the agent produced. While the sample runs, the
code saves an artifact with `sample_artifacts().write(name, data)`, which
writes the content straight into the log's zip as a member of its own, outside
the sample's JSON. When the sample's record is logged, a small listing in the
record (name, size, SHA-256) names the artifacts it owns, so reading samples,
listing logs and opening the viewer never load artifact content. A saved
artifact that no logged record names (a failed attempt's, or one written over)
is dead space the log's compaction reclaims.

After the run, the content is read back by name from a sample read from the
log, `sample_artifacts(sample).read(name)`, and while a log is re-scored a
scorer reads the scored sample's artifacts through the same handle. The eval's
own log writes, `write_eval_log` (and so `inspect score` writing back), retry
attempts, exclusion and shard merge keep, copy or drop a record's artifacts
with the record. Crash recovery keeps a flushed record's artifacts and treats
a sample that had artifacts but never reached the log as still running at the
crash. Paths that cannot carry artifacts (`.json` logs, log conversion) raise
an error when they reach a sample that has them.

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
part of the `.eval` log, written once by the swarm's host process after the
swarm's final write whichever way the swarm ends. They record the save's
outcome (`saved`, `unsupported` for a `.json` log, or `error`) in their final
event, and a failure to save does not fail the sample. They read the
repository back through `swarm_diff()` from an `EvalSample` read from the log,
or from the scored sample while a log is re-scored; `swarm_diff()` raises
`ValueError` when no saved history is available (during the sample's own run,
a `.json` log, a failed save). Both designs wait on this one.

Ransom's decisions (2026-12-14): the mechanism is general, with the git
repository as its motivating instance, not a git feature; update performance
for the stored data is not important; an artifact goes into the log's zip when
the sample writes it, since the known producer writes once per sample; the
public surface is what that producer uses.

## Goals and non-goals

Goals:

- A public API to save a sample's artifacts from code running in the sample,
  and to list and read them back after the run and while re-scoring.
- Artifacts are stored in the `.eval` zip outside the sample's JSON; sample
  reads, log listings and the viewer never read their content.
- A record and its artifacts are kept, copied or dropped together by the paths
  the eval and its known consumer use: the eval's own writes, `write_eval_log`
  and `inspect score` write-back, retry attempts, exclusion, shard merge,
  crash recovery of flushed records.
- Every other path that would separate them raises or treats the sample as
  unfinished: conversion and `.json` writes raise; crash recovery treats a
  sample whose artifacts it cannot recover as still running.
- An artifact-specific save failure reaches the code that saved, at the call,
  without failing the sample.
- Clear, catchable refusal where artifacts cannot be kept: `.json` logs, runs
  that do not log samples.
- Docs that steer large data away from metadata and the store.

Non-goals:

- Fast or incremental updates. A write replaces the whole artifact; writing
  one name repeatedly leaves the earlier content as dead bytes until
  compaction.
- Deleting an artifact, or listing the saved set, while the sample runs.
- Reading artifact content while its sample is still running, by the sample
  itself or by any other process.
- Reading a remote log without downloading its artifacts: a full read of a
  remote `.eval` log downloads the whole file, as it does today.
- Showing, listing or downloading artifacts in the viewer or the CLI.
- Streaming reads, partial reads, or reading into a file without holding the
  content in memory.
- Artifacts in `.json` logs, and converting logs that have artifacts.
- Keeping artifacts across a checkpoint resume (decision: Ransom, 2026-12-14).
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
`EvalSample` already keeps state outside its serialized fields in private
attributes (`_attachment_state`, `_sample_reductions`).

### Who would use it

In this repo and the satellite checkouts, the only planned use of per-sample
binary data is inspect_swarm's saved git repository, described in its two
designs above: one artifact per sample, written once near the end of the
sample from the host process (not from inside a sandbox), from a file the
swarm creates on the host (a bundle or similar), read back with `git` after
the run. Neither swarm design deletes, lists or rewrites a saved artifact, or
uses checkpoints or log conversion with this data, and inspect_swarm refuses
checkpointing today. Nothing in inspect_ai, inspect_evals, inspect_scout or
inspect_flow writes binary data per sample today. The design therefore
supports content given as bytes or as a local file path, any number of
artifacts per sample up to a fixed cap, and whole-artifact reads; everything
else (streams, sandbox paths, partial reads) is refused by the signatures.

### The `.eval` writer

An `.eval` log is a zip. During a run, `ZipLogFile`
(`src/inspect_ai/log/_recorders/eval.py`) builds it in a local temporary file
opened in append mode, whatever the log's destination, and each flush copies
that file to the destination: an atomic local write, a whole upload for most
remote filesystems, or, on S3, a composed upload that copies the
already-uploaded prefix server-side and uploads only the new bytes
(`design/s3-incremental-log-flush.md`). The S3 whole upload uses 8 MiB parts,
and S3 allows 10,000 parts per upload. Writes, flushes and compaction take the
writer's lock. Appending a member starts at the start of the central
directory, not at the physical end of the file.

Members are written once; a later member under the same name supersedes the
earlier one, and readers resolve a name to its last entry. A sample is the
member `samples/{id}_epoch_{epoch}.json` (`_sample_filename`), with the id
rendered verbatim, so distinct valid ids can produce names where one is a
prefix of another's directory (`a` at epoch 1 and `a_epoch_1/x`). Readers
enumerate samples as members under `samples/` ending in `.json`, shard
planning (`log/_shards/_plan.py`) refuses any `samples/` member that is not a
sample name, and tamper-check flags `samples/*.json` members the eval did not
write.

`log_sample()` queues a completed sample in memory, and the queue is written
into the temp zip at a later flush (`buffer_sample`, `write_buffered_samples`,
which writes the whole queue and then clears it). The streaming path writes
the sample member at once. If writing a member fails, the writer removes it
from the central directory but leaves its bytes in the temp file, so the next
flush copies them as unreferenced bytes. Several operations keep or drop
members by sample: `seed_from_prior_log()` for a retry (copying the prior log,
or, for a restricted seed, rebuilding it with only the kept sample members
through `compact_zip`, `design/retry-seeded-attempt-log.md`),
`prune_samples()`, a re-run's superseding member, and `compact()`, which at a
successful finish rewrites the zip without dead bytes when they exceed a
fraction of the file. Shard merge (`log/_shards/_write.py`) and crash recovery
(`log/_recover/_write.py`) copy sample members raw through `RawMemberWriter`,
which trusts the size and CRC it is given; `AsyncZipReader.open_member_raw`
requests a member's whole byte range, and its version pinning covers only the
central directory.

### How records are written and read

The sample runner (`src/inspect_ai/_eval/task/run.py`) builds the sample's
`EvalSample` after scoring and logs it through `TaskLogger.complete_sample()`
or `complete_sample_streaming()`, which call the recorder and, when a sample
buffer exists, record the sample's summary there with its `completed_at`. A
failed attempt that `retry_on_error` retries logs no record. With
`log_samples=False` no sample record is written.

Writing a whole `EvalLog` to an `.eval` file (`write_eval_log`) runs the same
recorder per sample. `exclude_samples()` and `zero_samples()`
(`src/inspect_ai/log/_disposition.py`) edit a log in memory, which the caller
then writes with `write_eval_log`. Header-only writes (tag and metadata edits)
keep every other member; on remote logs they, and conditional S3 writes, hold
the whole log in memory (`_write_log_s3`,
`_rewrite_eval_zip_with_new_header`).

`EvalRecorder.read_log` downloads a whole remote log before parsing it;
header, summary and single-sample reads read selected members by range through
`AsyncZipReader`. `read_eval_log` also accepts a caller-owned byte stream, and
the result then has no location.

Re-scoring (`inspect score`, `src/inspect_ai/_cli/score.py`) reads samples
from the source log and either streams them into a recorder chosen by the
output path or scores the whole log and writes it with the input's recorder;
the output may be the source file itself. `score_async()`
(`src/inspect_ai/_eval/score.py`) builds a `TaskState` from each `EvalSample`
and runs the scorers. Conversion (`src/inspect_ai/log/_convert.py`) streams or
rewrites a log into another format; converting a local log onto its own
location writes a temporary file and replaces the output only at the end.

### Crash recovery

`inspect log recover` (`src/inspect_ai/log/_recover/`) builds a new log from a
crashed one: it copies the flushed sample members and rebuilds the other
samples from the sample buffer (the SQLite database or the shared filestore).
A buffered sample whose summary has `completed_at` is rebuilt as completed and
can be reused by a later retry; any other is in progress, and
`--incomplete-action` decides it (`retry`, the default, leaves it for a retry;
`error` resolves it as an error).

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
of the sample's JSON and of every sample read; the content never is.
`EvalSampleSummary` gains `artifact_count: int | None = None`, the listing's
length (`None` when there is none), so recovery can tell from a buffered
summary that a sample had artifacts. `SampleArtifact` is exported from
`inspect_ai.log`.

An `EvalSample` read from an `.eval` file or URL remembers, in a private
attribute, the log it was read from and the version it read (the S3 ETag where
there is one); that source is how its artifacts are read and copied. The source
survives `model_copy`. An `EvalSample` built in memory, validated from JSON,
read from a `.json` log, or read from a caller-owned byte stream has no source.

### The sample-scoped API

In `inspect_ai.util`:

```python
def sample_artifacts(sample: EvalSample | None = None) -> SampleArtifacts:
    """Artifacts of the current sample, or of a sample read from a log."""


class SampleArtifacts:
    def list(self) -> list[SampleArtifact]: ...

    async def read(self, name: str) -> bytes: ...

    async def write(self, name: str, data: bytes | os.PathLike[str]) -> SampleArtifact: ...


class ArtifactsUnsupportedError(RuntimeError):
    """The current run's log cannot hold sample artifacts."""
```

`sample_artifacts()` with no argument returns the handle of the sample whose
context the caller runs in: a sample being run (its solvers, agents, tools,
scorers and cleanup) or a sample being re-scored. Called outside any sample it
raises `RuntimeError` (unlike `store()`, which returns a default store there,
since a handle that silently stored nowhere would lose data). With an
`EvalSample` it returns a read-only handle on that sample's stored artifacts.

| Context | `list()` | `read()` | `write()` |
| --- | --- | --- | --- |
| Sample running, `.eval` log with samples | `ValueError` | `ValueError` | allowed |
| Sample running, `.json` log or `log_samples=False` | `ValueError` | `ValueError` | `ArtifactsUnsupportedError` |
| Sample being re-scored, read from an `.eval` log | stored listing | stored content | `RuntimeError` |
| `sample_artifacts(sample)`, sample with a source | stored listing | stored content | `RuntimeError` |
| Re-scored, or `sample_artifacts(sample)`, sample without a source | stored listing | `ValueError` | `RuntimeError` |

A running sample has no stored listing yet, so `list()` and `read()` raise
`ValueError` there. Elsewhere `read()` raises `ValueError` whenever there is
no stored content to read (a sample without a source), whatever the name, and
`KeyError` when the listing has no such name. Stored content is verified
against the listing's size and SHA-256; a mismatch or a listed member missing
from the source raises `ValueError` naming the log, sample and artifact.
`swarm_diff()`'s contract maps onto this: its own `ValueError` cases are the
`ValueError` rules, and a failed save leaves no listing entry, which `read()`
reports as `KeyError` and the companion swarm edit turns into its
`ValueError`.

`write()` stores `data` under `name`, replacing any artifact of that name in
the sample's listing; `bytes` are the content, and a path names a local file
on the host whose content is copied during the call (a later change to the
file has no effect). A `str` is refused with `TypeError`, so text and paths
are never confused. It returns the listing entry the record will carry.

**`write()` puts the content into the log's temp zip.** The content becomes a
zip member that no listing names yet, compressed with the log's compression;
when the sample's record is logged, its listing names the member. So when
`write()` returns, the artifact is already in the zip the next flush copies,
and the swarm's `saved` means exactly that. The swarm's final event, which
records `saved`, is part of the sample JSON written after it, so no log can
hold that event without the artifact. Every failure specific to the artifact
(an unreadable source file, a full temp disk, a compression error, an
unrepresentable member name) raises from `write()` to the code that saved, and
the sample goes on; nothing about the artifact is left to fail when the record
is written. (Cost: the member name holds the content's digest, which is needed
before the content is appended; a path is therefore read twice, once to hash
and once to append, and a file that changes in between fails the write. Update
performance is not a goal.)

A write completes or leaves the log as it was: a write that fails or is
cancelled partway is rolled back, its member removed and the temp file
truncated back to the append position it started from (the start of the
central directory), before the error or cancellation reaches the caller, so no
byte of it reaches a later flush. A write holds the zip writer for its
duration, so flushes, record writes and other samples' writes wait for it, and
a flush never copies a half-written member. Concurrent writes in one sample
are serialized; between two writes of one name, the one that completes last
wins.

A sample's artifacts are the ones written before its record is built. A write
after that point (a background task that outlives the sample) raises
`RuntimeError`. A writer that must save on every exit, as the swarm does after
its final write, writes in a cleanup path the sample waits for (a `finally`
under a shielded cancel scope), which runs before the record is built.

A `.json` run raises at the first `write()`, not at the end of the sample, so
a caller can record that artifacts are unsupported, as the swarm's `git_final`
and `fs_final` do, and carry on.

The read surface is async only, like the sandbox and log APIs used from
running code; inspect_swarm's `swarm_diff()` becomes async in the companion
swarm edit (decision: Ransom, 2026-12-14).

### Names and limits

- A name is 1 to 128 characters from `A-Z a-z 0-9 . _ -`, starting with a
  letter or digit. Other names raise `ValueError` at `write()`. Names appear
  only in the listing, never in a member path.
- At most 1,000 artifacts per sample, which bounds the listing in the sample's
  JSON. The 1,001st `write()` of a new name raises `ValueError`.
- A member name longer than the zip format's filename limit (reached only by
  sample ids far longer than any consumer uses) raises `ValueError` at
  `write()`.
- Inspect imposes no size limit. Members are written with ZIP64, so an artifact
  can exceed 4 GiB. The limits are the temp zip's disk and the log's
  transport: an S3 whole upload of 8 MiB parts caps a log at about 78 GiB
  compressed, and a composed upload shares that part budget with the copied
  prefix. The cost of large artifacts on flushes and edits is under
  Compatibility.

### When the record is written

When a sample's record is logged to an `.eval` log, from memory or streaming,
for a successful sample or an errored one, its listing is set from the
artifacts the sample wrote, so a sample that fails still keeps what it saved
(the swarm saves "whichever way the swarm ends"). The recorder writes a
**record unit**, the sample member and its summary entry, which commits whole
or not at all: on failure the unit is rolled back to the append position it
started from, as a failed `write()` is, and the failure is a failure to
persist the log, as any recorder write failure is today. Each queued record's
unit commits on its own, so a failure partway through a queue leaves the
committed records committed and only the uncommitted ones queued.
Cancellation during a unit is deferred until it commits or rolls back, as for
the sample member today.

A member that no logged listing names is **dead**: content written in an
attempt that logged no record (a `retry_on_error` retry, a crash), a
replaced artifact's earlier content, or the members of a record that a re-run
superseded. Readers never serve a dead member, the writer drops a superseded
or pruned record's members from the central directory, and compaction at a
successful finish reclaims the bytes. Every write of one name with new content
leaves the previous content dead; no current producer writes a name twice.

An attempt starts with an empty listing: a `retry_on_error` retry, a requeued
sample's re-run, a re-run in a retry attempt, and a sample resumed from a
checkpoint each start with none. Checkpoints do not capture artifacts
(decision: Ransom, 2026-12-14), and the checkpointing docs say so.

### Stored layout

An artifact's content is a zip member named

```
artifacts/{key}/{sha256}
```

`{key}` is `{encoded id}_epoch_{epoch}`, where the encoded id is the sample id
as rendered in its member name with every character outside
`A-Z a-z 0-9 . _ -` percent-encoded (`%` included), so it is one path segment,
and distinct ids that render to distinct member names give distinct keys.
`{sha256}` is the content's lowercase hex digest. Members use the log's normal
compression and ZIP64.

- The member lives outside `samples/`, so no existing reader, shard planner
  or tamper check mistakes it for a sample, and the chunked shape's
  per-sample prefix stays free.
- A member's owner is decided by **exact equality of its key segment** with a
  record's key, never by prefix; every operation that selects members by
  sample (seeding, pruning, superseding, compaction, shard merge, exclusion,
  recovery) uses that rule.
- Naming by digest makes a record's members unambiguous under the format's
  last-entry-wins rule: a re-run that writes different content under the same
  artifact name produces a different member. Two artifacts of one sample with
  equal content share one member, and a write whose content is already a
  member under the sample's key appends nothing.

The members a record owns are exactly those its listing names under its key.

### Paths that keep, copy or drop a record

**A sample record in an `.eval` log and the members its listing names are one
unit on these paths:** the eval's own writes, `write_eval_log` and `inspect
score` write-back, retry attempts, exclusion, shard merge, and crash recovery
of flushed records. Wherever one of them writes a record, its listed members
are in the same log at the listed sizes; wherever it drops or supersedes a
record, the members only that record named leave the central directory; where
it must not let excluded sample bodies reach the destination (a restricted
retry seed), their artifacts do not reach it either.

**Inherited members are checked and copied whole.** A member a writer keeps
or copies rather than receives from `write()` (in a prior attempt's log, in
the record's source, in a shard, in a crashed log) is accepted only if it is
present under the record's key, named by the listed digest, with the listed
uncompressed size in its zip entry, and the copy fails unless it receives
exactly the entry's compressed size. On S3 the entry, its local header and its
body are read pinned to one version of the source (the version the sample was
read from, or the version whose central directory the writer parsed); other
backends read unpinned, as single-sample reads do today. Copies read the source
in bounded ranges, so peak memory and each backend request are bounded
independently of the member's size, on both async backends. Content is not
decompressed and hashed on copy; the digest is checked when the content is
read, and `read()` never returns bytes that fail it. So a published listing
always names present members of the listed size, and a copy that mixed
versions or was corrupted is detected at read.

- **The eval's own writes.** Each logged record names the members its sample
  wrote. A re-run of a sample (requeue, a seeded sample run again) supersedes
  the prior record and its members, even if the re-run writes none.
- **`write_eval_log` and re-scoring output** (the recorder's `log_sample` and
  `log_sample_streaming` on any whole-log write): each listed member already
  present in the destination's temp zip is kept; any other is copied raw from
  the record's source. A record with a non-empty listing and no source, or
  whose source fails the inherited-member check, raises `ValueError` naming
  the sample and artifact, and nothing is written for that sample. Writing to
  the file the sample was read from (`inspect score` over its input) reads from
  the source before the destination is replaced.
- **Retry attempts** (`eval_retry`, eval-set passes, in-process task
  retries): a seeded attempt keeps each reused record's members; a restricted
  seed keeps only the reused records' listed members, so excluded samples'
  members and every dead member are left out, before any destination write. A
  prior log in another format or held in memory is re-logged sample by sample
  and follows the previous rule.
- **Exclude and zero**: `exclude_samples()` and `zero_samples()` keep each
  remaining sample's source, so `write_eval_log` carries the remaining records'
  artifacts and leaves out the excluded ones'.
- **Shard merge** (`inspect log merge-shards`): copies each merged record's
  members with its sample member, by the record's key.
- **Header-only writes** keep every member.
- **Crash recovery** (`inspect log recover`): a flushed record is copied with
  the members its listing names, by the same raw copy and check. A flushed
  record whose listed member is missing or fails the check is treated as a
  sample in progress at the crash. A sample rebuilt from the buffer whose
  completed summary has a non-zero `artifact_count` is treated the same way,
  since its members, even if some reached the crashed log, are named by no
  flushed record; a buffered sample without a completed summary is in
  progress already. `--incomplete-action` then decides each of them, as for
  any sample in progress; recovery never publishes a completed record whose
  artifacts it lost. Recovering members that no flushed record names is not
  this design.

Paths that cannot carry artifacts raise `ValueError` naming the sample and
artifact when they reach a sample with a non-empty listing, as they would for
any other failure partway through:

- **Conversion** (`inspect log convert`, streamed or whole, to any format, and
  `inspect log convert-chunked`).
- **`write_eval_log` to a `.json` path.** A user who wants the `.json` without
  the artifacts sets `sample.artifacts = None` first.
- **`inspect score` to an output file named `.json`**, streamed or not.

A streamed write to a new destination may leave a partial output, as it does
today on any error; converting a local log onto itself already writes a
temporary file and replaces the output only at the end, so the input is left
as it was.

### Reading after the run

`sample_artifacts(sample).read(name)` reads one artifact of a sample read from
an `.eval` log (`read_eval_log`, `read_eval_log_sample`, `read_eval_log_samples`,
or the samples of the `EvalLog` that `eval()` returns): it reads only that
member from the sample's source, pinned on S3 to the version the sample was
read from, so a replaced log raises `ValueError` rather than serving another
version's bytes; other backends read unpinned, as single-sample reads do
today. Inside a running eval, the `EvalSample` handed to hooks and scanners has
not been written to the destination yet and has no source.

A full read of a remote `.eval` log downloads the whole file, artifacts
included, as it does today; header, summary and single-sample reads never read
an artifact member.

### Re-scoring

While `score_async()` (and so `inspect score`) scores a sample, the
no-argument `sample_artifacts()` handle is bound to the `EvalSample` being
scored: `list()` and `read()` serve its stored artifacts from its source, and
`write()` raises `RuntimeError`. A scorer that re-scores a sample therefore
reads its artifacts without needing the `EvalSample`; in the sample's own run
the same call raises `ValueError`, which is `swarm_diff()`'s contract. The
re-scored record keeps its listing, and the output log carries its artifacts
by the write-back rule, whether the output is a new `.eval` file or the input.

### Older Inspect versions

An older Inspect reading a newer log ignores the listing (the sample model
ignores unknown fields) and the members (it enumerates only `samples/`,
`_journal/` and the known top-level members). Writing such a log with an older
Inspect loses artifacts:

- a whole rewrite through its recorder (re-scoring, `write_eval_log`) drops the
  listing and the members;
- a retry it seeds by copying the prior log keeps every `artifacts/` member,
  excluded samples' and dead ones included;
- a restricted seed, which rebuilds the log with only the kept sample members,
  keeps the reused records' listings and drops all their members.

So retrying, re-scoring or rewriting a log that has artifacts needs the release
that introduces them or later; the docs say so. A newer reader of a record left
with a dangling listing raises `ValueError` at `read()` naming the log, sample
and artifact, and a newer writer refuses to copy that record, by the
inherited-member check.

### `.json` logs and runs that do not log samples

A `.json` log never holds artifacts. In a run whose log is `.json`, or that
runs with `log_samples=False`, `write()` raises `ArtifactsUnsupportedError`
and writes nothing. A sample read from a `.json` log has no source, so a
listing written there by hand reads as a listing whose `read()` raises
`ValueError`, and writing it to an `.eval` log raises by the write-back rule.

### Documentation

The docs gain a "Sample Artifacts" section in the eval logs page: the API, the
contexts table, the cost of large artifacts, `.json` and checkpoint limits,
and the older-version boundary. The sections on sample metadata and the store
say to keep large data out of them and point to it. The generated TypeScript
types gain the new fields; the viewer shows nothing new. `inspect log dump`
prints the listing as part of each sample, as it prints every other field.

### Guarantees

1. Sample JSON never contains artifact content; reading samples, summaries or
   headers never reads an artifact member.
2. On the paths listed above, a record and the members its listing names are
   one unit: a published listing names present members of the listed sizes,
   and a record unit commits whole or not at all.
3. Where a path cannot keep a record's artifacts, it raises (conversion,
   `.json` writes) or treats the sample as in progress (crash recovery); it
   never publishes a completed record whose artifacts it lost.
4. When `write()` returns, the artifact is in the log's temp zip; every
   artifact-specific failure raises from `write()`, and a failed or cancelled
   write leaves no bytes for a flush to copy.
5. A record's artifacts are the ones written before the record is built; a
   member that no logged listing names is never served.
6. Where artifacts cannot be kept, the API says so with a typed error at the
   first write, never by silently dropping data.
7. Content read back is verified against the listing's size and SHA-256.

## Alternatives considered

**Large data in metadata or the store, made cheaper to read.** Readers could
skip large fields (the chunked shape already splits `metadata.json` out of
the shell). That would keep binary data JSON-encoded, keep it in the sample
buffer and in every streaming write, and still leave readers that want the
whole sample paying for it. A separate member with a listing is simpler and
fits binary data.

**Stage artifacts outside the log until the record is written** (beside a
local log, on the writing host for a remote one). Repeated writes of one name
would not leave dead members in the log. It needs a staging directory per
attempt with private permissions, a hand-over from the sample to the recorder,
collection of abandoned staging across processes and hosts, and a second
failure point when staged content is copied into the zip after the producer
recorded `saved`. The known producer writes once per sample, so writing into
the zip at once is simpler and makes `saved` final (decision: Ransom,
2026-12-14).

**Read only the non-artifact members of a remote log on a full read.** It
would keep large artifacts out of full remote reads, at the cost of a
classification request, ranged reads pinned to one version, and handling of
dead artifact bytes. Logs are already large with transcripts, so this is not
a new cost; it can follow if a code path needs it (decision: Ransom,
2026-12-14).

**Invalidate a recovered sample that lost its artifacts.** An invalidated
sample is not reused, but a recovered log can still look complete to eval
sets and `--incomplete-action error`. Treating the sample as in progress uses
the disposition recovery already has.

**Refuse conversion and `.json` writes before opening any output.** It would
need a probe of every listing (and the members behind it) before the first
write. Raising when a sample with a listing is reached matches every other
failure partway through, and in-place conversion already protects its input.

**Carry artifacts through conversion.** `.json` cannot hold them, and the
streamed and chunked converters would each need artifact member handling;
nobody converts these logs yet.

**Capture artifacts in checkpoints.** A resumed sample would keep what it
saved before its checkpoint. It would add artifacts to the host context,
bounded by the 8 GiB restore limit, and nothing uses it: inspect_swarm refuses
checkpointing (decision: Ransom, 2026-12-14).

**A synchronous read, so `swarm_diff()` keeps its declared signature.** A sync
read inside a scorer blocks the event loop for the whole transfer, and
Inspect's sync log readers refuse under trio (decision: Ransom, 2026-12-14).

**Name members by the artifact's name** (`artifacts/{key}/{name}`), or by a
random write id. A name-keyed member relies on last-entry-wins and puts user
text in zip paths; a write id would avoid reading a path twice but needs a
member id in the public listing. Digest names avoid both.

**One log-wide, content-addressed pool** (`artifacts/{sha256}`), deduplicating
across samples. Pruning, seeding and compaction would then need reference
counts over every live record's listing instead of selecting by sample key.

**Name the feature "attachments" or "blobs".** `attachments` is an existing
`EvalSample` field with another meaning; "blob" collides with git's object
type in the motivating use.

## Compatibility and migration

No migration required: existing logs have no listing, and every reader treats
a missing listing as no artifacts.

- **Log format.** `.eval` gains `artifacts/` members, `EvalSample` gains
  `artifacts` and `EvalSampleSummary` gains `artifact_count`; no format version
  change. Older Inspect versions read these logs and lose artifacts when they
  write them ([Older Inspect versions](#older-inspect-versions)).
- **JSON schema and TypeScript types.** `inspect log schema` and the viewer's
  generated types gain `SampleArtifact`, `EvalSample.artifacts` and
  `EvalSampleSummary.artifact_count`; the types change lands in the ts-mono
  submodule.
- **Public API.** New: `sample_artifacts`, `SampleArtifacts`,
  `ArtifactsUnsupportedError` in `inspect_ai.util`; `SampleArtifact` in
  `inspect_ai.log`. Changed behaviour only for logs that have artifacts:
  converting them, writing them to `.json`, and `inspect score` to a `.json`
  output raise; recovery treats a sample whose artifacts it cannot recover as
  in progress.
- **Cost of large artifacts.** Once an artifact is in the temp zip, each later
  flush of the log carries it: a local log's flush copies the whole temp file,
  most remote filesystems upload the whole log, and S3 uploads only bytes
  added since the last flush. Raising `log_buffer` lowers the flush count.
  A large `write()` holds the zip writer, so other samples' record writes and
  flushes wait for it. Dead members stay in the file until compaction at a
  successful finish. A full read of a remote log downloads its artifacts.
  Header-only edits of a remote log (viewer tag and metadata edits) and
  conditional S3 writes hold the whole log in memory today, so a remote log
  with artifacts must fit in memory for them.
- **Downstream.** inspect_swarm's saved-hub and saved-history steps use the new
  API and raise their `inspect-ai` floor to the release that has it; the
  companion swarm edit makes `swarm_diff()` async and maps `read()`'s
  `KeyError` for a missing artifact to its own `ValueError`. Data frames, Scout
  and the viewer are unchanged beyond the generated types.

## Security

- **Content** comes from code in the sample, which may write model output or
  sandbox output into an artifact. Inspect never parses, decompresses as an
  archive, or executes it; it copies bytes and computes a digest. The viewer
  does not render it, and no command writes it to a file.
- **Names** come from the same code. The name rule keeps them to a safe
  character set, and names never form member paths.
- **Sample ids** reach member paths only through the key encoding, which leaves
  one path segment of safe characters.
- **Paths given to `write()`** are read with the host process's permissions,
  as any file the sample's own code opens is; Inspect adds no access the
  caller did not already have. Sandbox paths are not accepted.
- **Logs from others.** A log's listing and members are untrusted on read:
  readers verify size and digest before returning content, refuse a listing
  entry whose name breaks the name rule or whose digest is not 64 lowercase
  hex characters, and resolve members only by the digest the listing gives,
  under the record's own key. A crafted log can make a read fail but cannot
  make it return content other than what the listing's digest names.
- **Dead content.** Content a sample replaced, or wrote in an attempt that
  logged no record, stays in the log file's bytes until compaction, as a
  superseded sample member does today. A restricted retry seed keeps only
  listed members, so it carries no dead or excluded content forward.
- **Tamper evidence.** Tamper-evident logs protect a sample's events and the
  set of samples, not other sample fields ([What Is Not
  Protected](../docs/tamper-evident-logs.qmd#what-is-not-protected)), so they
  protect neither the listing nor the content. The digest detects corruption,
  not a coordinated edit of a member and its listing.
- **Size.** Nothing caps artifact size; a sample can fill the temp disk or the
  log's storage, as it can today with metadata.

## Test environment

No new CI job or secret. Remote-log behaviour (pinned reads, write-back
copies) is tested against the existing `mock_s3` fixture (moto, no network).
No model provider or Docker test is needed.

## Implementation plan

1. **Format and reading.** `SampleArtifact`, `EvalSample.artifacts`,
   `EvalSampleSummary.artifact_count`, the member layout and key encoding, a
   sample's source on read, the read-only `sample_artifacts(sample)` handle
   with digest verification; regenerate the JSON schema and TypeScript types.
   Files: `src/inspect_ai/log/_log.py`, `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/log/_file.py`, `src/inspect_ai/log/__init__.py`,
   `src/inspect_ai/util/_artifacts.py`, `src/inspect_ai/util/__init__.py`, the
   ts-mono submodule (types only, landed with the land-ts-mono procedure),
   tests under `tests/log/`.
2. **Writing in a sample.** `write()` in a running sample appending into the
   recorder's temp zip with its rollback, `ArtifactsUnsupportedError`, the
   listing on every logged record, the record unit with per-record commits in
   a queue, superseding, pruning, seeded retries and compaction by exact key.
   Files: `src/inspect_ai/util/_artifacts.py`,
   `src/inspect_ai/_eval/task/run.py`, `src/inspect_ai/_eval/task/log.py`,
   `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/log/_recorders/recorder.py`,
   `src/inspect_ai/_util/zipfile.py`, tests in `tests/log/` and
   `tests/test_eval.py`.
3. **Carrying records.** Inherited copies with the member check and bounded,
   pinned reads (`write_eval_log`, re-scoring output, seeding, shard merge,
   recovery), binding `sample_artifacts()` while re-scoring, exclude and zero
   keeping sources, recovery's in-progress rule, and the `ValueError` in
   conversion, `.json` writes and `inspect score` to `.json`. Files:
   `src/inspect_ai/log/_recorders/eval.py`, `src/inspect_ai/_util/async_zip.py`,
   `src/inspect_ai/_eval/score.py`, `src/inspect_ai/_cli/score.py`,
   `src/inspect_ai/log/_disposition.py`, `src/inspect_ai/log/_shards/`,
   `src/inspect_ai/log/_recover/`, `src/inspect_ai/log/_convert.py`,
   `src/inspect_ai/log/_recorders/chunked/convert.py`,
   `src/inspect_ai/log/_recorders/json.py`, tests.
4. **Docs.** The "Sample Artifacts" section in `docs/eval-logs.qmd`, the
   pointers from the metadata and store sections, the checkpointing note.

Steps 1 to 3 are what inspect_swarm needs; step 4 lands with step 3.

## Open questions

None.

## Not this design

- Deleting an artifact, and listing the saved set while the sample runs.
- An `inspect log artifacts` command, the viewer's listing of a sample's
  artifacts, and a warning when a sample's metadata or store is large.
- Reading a remote log fully without downloading its artifacts, if a code path
  needs it.
- Capturing artifacts in checkpoints, so a resumed sample keeps what it saved
  before its checkpoint (decision: Ransom, 2026-12-14).
- Recovering artifacts that no flushed record names.
- Converting logs that have artifacts, to `.json` or chunked form.
- Artifact content in the viewer (download, preview), extraction on the
  command line, and a content type in the listing.
- Streaming or ranged reads, and reading an artifact straight into a file.
- Writing artifacts while re-scoring.
- A cap on artifact size, per sample or per log.
- Avoiding the whole-file copy that local and non-S3 remote flushes make, and
  the whole-log memory use of remote header-only edits and conditional S3
  writes, both of which large artifacts make more expensive.
- Server-side copies of artifact members when an S3 log is written back to S3.
- Artifact columns in data frames.
- Moving large existing metadata into artifacts in old logs.
