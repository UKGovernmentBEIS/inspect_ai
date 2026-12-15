# Sample Artifacts

## Overview

A sample artifact is a named piece of binary data that code running in a
sample stores with that sample's record in an `.eval` log: a git bundle, a
model checkpoint, a large file the agent produced. While the sample runs, the
code saves an artifact with `sample_artifacts().write(name, data)`, which
writes the content straight into the log's zip as a member of its own, outside
the sample's JSON. When the sample's record is logged, a small listing in the
record (name, size, SHA-256) names the artifacts it owns, so reading samples,
listing logs and opening the viewer never open artifact content. A saved
artifact that no logged record names (a failed attempt's, or one written over)
is dropped from the log when it finishes.

After the run, the content is read back by name from a sample read from the
log, `sample_artifacts(sample).read(name)`, and while a log is re-scored a
scorer reads the scored sample's artifacts through the same handle. The eval's
own log writes, `write_eval_log` (and so `inspect score` writing back),
exclusion and retry attempts keep a record's artifacts with the record. Crash
recovery keeps a flushed record's artifacts and treats a sample that had
artifacts but never reached the log as still running at the crash. Writing a
log as `.json`, which cannot hold artifacts, converting a log and merging
shards raise an error when they reach a sample that has them.

## Why

People want to keep large data with a sample. Today the only per-sample places
for it are `metadata` and the `store`, both in the sample's JSON, and users
have put hundreds of MB there (Ransom's report, 2026-12-14). Every reader of
the sample then pays for it (sample reads, the viewer, data frames,
re-scoring, retries, the live sample buffer), and binary data must be encoded
into JSON.

The first consumer is inspect_swarm. Its git channel
(`design/swarm-git-channel.md`, "The saved hub", step 5) and its git-backed
filesystem (`design/swarm-git-filesystem.md`, "The hub's history is saved with
the sample", step 4) both save the swarm's shared git repository with the
sample, written once by the swarm's host process after its final write
whichever way the swarm ends, and record the outcome (`saved`, `unsupported`
for a `.json` log, or `error`) in their final event; a failed save does not
fail the sample. `swarm_diff()` reads it back from a sample read from the log
or being re-scored, and raises `ValueError` when no saved history is available
(the sample's own run, a `.json` log, a failed save).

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
  reads, log listings and the viewer never open their content.
- A record and its artifacts are kept, copied or dropped together by the paths
  the eval and its known consumer use: the eval's own writes, `write_eval_log`
  and `inspect score` write-back, exclusion and zeroing, retry attempts,
  crash recovery of flushed records.
- Every other path that would separate them raises or treats the sample as
  unfinished: writing `.json`, conversion and shard merge raise; crash
  recovery treats a sample that had artifacts but never reached the log as
  still running.
- An artifact-specific save failure, or a run that cannot keep artifacts
  (`.json` logs, `log_samples=False`), reaches the code that saved at the
  call, without failing the sample.
- Docs that steer large data away from metadata and the store.

Non-goals:

- Fast or incremental updates. A write replaces the whole artifact; writing
  one name repeatedly leaves the earlier content as dead bytes until
  compaction.
- Deleting an artifact, or listing the saved set, while the sample runs.
- Reading artifact content while its sample is still running, by the sample
  itself or by any other process.
- Reading a remote log fully without downloading its artifacts.
- Showing, listing or downloading artifacts in the viewer or the CLI.
- Streaming or partial reads.
- Artifacts in `.json` logs, and converting or merging logs that have
  artifacts.
- Keeping artifacts across a checkpoint resume (decision: Ransom, 2026-12-14).
- Migrating existing large metadata into artifacts.

## Current behaviour

### Where per-sample data goes

`EvalSample` (`src/inspect_ai/log/_log.py`) holds everything Inspect keeps
about a sample in one JSON document: messages, output, scores, `metadata`,
`store`, `events`, and `attachments` (content-deduplicated strings). Two
existing field names rule out obvious names for this feature: `attachments`
and `files` (the dataset's files copied into the sandbox). `EvalSample`
already keeps state outside its serialized fields in private attributes
(`_attachment_state`).

### Who would use it

In this repo and the satellite checkouts, the only planned use of per-sample
binary data is inspect_swarm's saved git repository: one artifact per sample,
written once near the end of the sample by the host process from a file it
created, read back with `git` after the run. Neither swarm design deletes,
lists or rewrites a saved artifact, or uses checkpoints, conversion or shards
with it. Nothing in inspect_ai, inspect_evals, inspect_scout or inspect_flow
writes binary data per sample. The design therefore takes bytes or a local
file path, up to a fixed count per sample, and reads whole artifacts; streams,
sandbox paths and partial reads are refused by the signatures.

### The `.eval` writer

An `.eval` log is a zip. During a run, `ZipLogFile`
(`src/inspect_ai/log/_recorders/eval.py`) builds it in a local temporary file
opened in append mode, whatever the log's destination, and each flush copies
that file to the destination: an atomic local write, a whole upload for most
remote filesystems, or, on S3, a composed upload that copies the
already-uploaded prefix server-side and uploads only the new bytes
(`design/s3-incremental-log-flush.md`). Writes, flushes and compaction take
the writer's lock.

A later member under the same name supersedes an earlier one. A sample is the
member `samples/{id}_epoch_{epoch}.json` (`_sample_filename`), with the id
rendered verbatim, so one sample's name can prefix another's (`a` at epoch 1
and `a_epoch_1/x`). Readers, shard planning and tamper-check all treat
`samples/` members as sample records.

`log_sample()` queues a completed sample in memory, and the queue is written
into the temp zip at a later flush (`buffer_sample`, `write_buffered_samples`):
the sample members first, then the queue is cleared, then one summary journal
member. A journal write that fails is not retried, so a body can be newer than
every summary of its key, in the run's later flushes and in the finished log.
The streaming path writes the sample member at once. Several operations keep
or drop members by sample: `seed_from_prior_log()` for a retry (copying the
prior log, or, for a restricted seed, rebuilding it with only the kept sample
members through `compact_zip`, `design/retry-seeded-attempt-log.md`),
`prune_samples()`, a re-run's superseding member, and `compact()`, which at a
successful finish rewrites the zip without dead bytes (bytes no directory
entry accounts for) when they exceed a fraction of the file, decompressing and
recompressing every live member (`compact_zip`, `copy_live_members` in
`src/inspect_ai/_util/zipfile.py`). That copy reads in chunks, but its zstd
decompressor ignores the output bound it is given, so one chunk can expand to
many times its size. Compaction and a restricted seed's rebuild also clear the
S3 composition prefix, so the next flush uploads the whole log. A remote
header-only rewrite uses the same recompressing copy. Shard merge
(`log/_shards/_write.py`) and crash recovery (`log/_recover/_write.py`) copy
sample members raw through `RawMemberWriter`, which trusts the size and CRC it
is given. No member read is pinned to an S3 version today.

Shard merge (`inspect log merge-shards`, `merge_eval_log_shards()`) plans the
merge from the shards' headers and summaries, reuses an existing merged
output whose ledger and selection match the current shards, and with
`--delete-shards` deletes every attempt of each shard, superseded ones
included; its CLI reports a `ShardSetError` as a
structured refusal. No known producer of artifacts shards its logs, and
`eval_set()` refuses shard directories.

### How records are written and read

The sample runner (`src/inspect_ai/_eval/task/run.py`) builds the sample's
`EvalSample` after scoring, before the recorder's lock is taken, and logs it
through `TaskLogger.complete_sample()` or `complete_sample_streaming()`, which
call the recorder and, when a sample buffer exists, record the sample's
summary there with its `completed_at`. A failed attempt that `retry_on_error`
retries logs no record; the retried sample's `error_retries` keeps the earlier
attempts' errors. With `log_samples=False` no sample record is written.

A retry seeds its log before any of its samples run, selecting the prior's
records by their summaries, errored and unresolved ones included
(`seed_from_prior_log`; `Recorder.log_seed_samples` for an in-memory or
`.json` prior and for a limited dynamic feed's later admissions); the reuse
sweep then reads each planned body and decides which to reuse. Seeded records
reach the destination at the attempt's flushes.

Writing a whole `EvalLog` (`write_eval_log`) runs the recorder chosen by the
`format` argument or the file's extension. `exclude_samples()` and
`zero_samples()` (`src/inspect_ai/log/_disposition.py`) edit scores of samples
in memory and keep every sample, and the caller then writes the log with
`write_eval_log`. Header-only writes (tag and metadata edits) keep every other
member; on remote logs they, and conditional S3 writes, hold the whole log in
memory (`_write_log_s3`, `_rewrite_eval_zip_with_new_header`).

`EvalRecorder.read_log` downloads a whole remote log before parsing it;
header, summary and single-sample reads read selected members by range through
`AsyncZipReader`. `read_eval_log` also accepts a caller-owned byte stream, and
the result then has no location.

Re-scoring (`inspect score`, `src/inspect_ai/_cli/score.py`) either streams
samples, by the ids in the input's summaries, into a recorder chosen by the
output path (scheduling by the header's sample count), or scores the whole
log and writes it with the input's recorder, whatever the output's name; the
output may be the input. `score_async()` (`src/inspect_ai/_eval/score.py`)
builds a `TaskState` from each `EvalSample` and runs the scorers. Conversion
(`src/inspect_ai/log/_convert.py`) streams or rewrites a log into another
format; converting a local log onto its own location writes a temporary file
and replaces the output only at the end. Streamed scoring and streamed
conversion open their `.eval` output without `clean`, so an existing
destination's summaries are carried into the new output.

### Crash recovery

`inspect log recover` (`src/inspect_ai/log/_recover/`) builds a new log from a
crashed one: it copies the flushed sample members and rebuilds the other
samples from the sample buffer (the SQLite database or the shared filestore).
A buffered sample whose summary has `completed_at` is rebuilt as completed,
with its scores, and can be reused by a later retry; any other is in progress,
and `--incomplete-action` decides it (`retry`, the default, leaves it for a
retry; `error` resolves it as an error). Before writing anything, a resolving
disposition counts the in-progress samples against `--incomplete-max`.
Recovery enumerates the buffer's summaries, and with none (a filestore crash
before its first manifest) finds no buffer. Buffered data can exist for a
sample no summary names: the SQLite database logs a sample's init events
before its sample row, and the shared filestore writes a segment before the
manifest that lists it. A completed, flushed sample's rows are removed from
the database, while the filestore keeps its published segments after the
manifest retires the sample.

## Design

### Data model

```python
class SampleArtifact(BaseModel, frozen=True):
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
`EvalSampleSummary` gains the same `artifacts` listing, for log listings,
the viewer and recovery's buffered samples.

**A record's listing is the one in its winning sample body** (the last
`samples/` entry under its key). A summary can be older than that body (a
failed journal write, an older release's rewrite), so every path that acts on
a stored record's artifacts (the finish sweep, retry seeding, recovery of
flushed records) uses a listing known to belong to the winning body: a
recorder knows the listing of each body it writes itself and of each record
it seeded (from the seed's check below); a listing taken from another log (a
prior attempt's, a crashed log) is read from the body of every record that has
an `artifacts/` member under its key or a non-empty summary listing. Any
other record can list artifacts only after an older release dropped its
members ([Older Inspect versions](#older-inspect-versions)); such a record is
carried as it is and its `read()` raises `ValueError`. Logs with no
`artifacts/` member and no summary listing therefore cost no extra body
reads.

**Every summary a writer publishes carries its key's winning body's
listing.** The recorder keeps the summaries of the bodies it has written until
a journal holding them is written, so a failed journal write is retried at the
next flush and no flush or finish publishes a body beside an older summary of
its key; a seed or recovery that read a record's body sets the re-emitted
summary's listing from it.

A sample read with `artifacts` in `exclude_fields` has an unknown listing, not
an empty one: `sample_artifacts(sample)` raises `ValueError`, and writing that
sample to a log raises `ValueError` rather than dropping its artifacts.
`SampleArtifact` is exported from
`inspect_ai.log`; it is immutable, so a value `write()` returns cannot change
a listing, and the listing the recorder logs is its own copy of the sealed
set, so a hook or sample source that edits a sample's `artifacts` list before
the record is written does not change it.

An `EvalSample` read from an `.eval` file or URL remembers, in a private
attribute, its **source**: the log's absolute location and the record key it
was read under. That source is how its artifacts are read and copied; it
survives `model_copy`, and it takes no part in model equality, so samples
compare as they do today. Write-back derives the destination key from the
record being written, so a copy whose id or epoch was changed still finds its
members under the source's key. An `EvalSample` built in memory, validated
from JSON, read from a `.json` log, or read from a caller-owned byte stream
has no source.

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
raises `RuntimeError`, since a handle that stored nowhere would lose data. With
an `EvalSample` it returns a read-only handle on that sample's stored
artifacts.

| Context | `list()` | `read()` | `write()` |
| --- | --- | --- | --- |
| Sample running, `.eval` log with samples | `ValueError` | `ValueError` | allowed |
| Sample running, `.json` log or `log_samples=False` | `ValueError` | `ValueError` | `ArtifactsUnsupportedError` |
| Sample being re-scored, read from an `.eval` log | stored listing | stored content | `RuntimeError` |
| `sample_artifacts(sample)`, sample with a source | stored listing | stored content | `RuntimeError` |
| Re-scored, or `sample_artifacts(sample)`, sample without a source | stored listing | `ValueError` | `RuntimeError` |

Elsewhere than a running sample, `read()` raises `ValueError` whenever there is
no stored content to read (a sample without a source), whatever the name, and
`KeyError` when the listing has no such name. Stored content is verified
against the listing's size and SHA-256; a mismatch or a listed member missing
from the source raises `ValueError` naming the log, sample and artifact.
`swarm_diff()`'s `ValueError` cases are these, plus a failed save, which
leaves no listing entry: `read()` reports it as `KeyError`, and the companion
swarm edit turns that into its `ValueError`.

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
records `saved`, is part of the sample JSON written after it, so a logged
record never carries that event without its own listing naming the artifact.
That ordering holds in the eval that wrote the record; elsewhere events can
outlive their attempt's artifacts (an earlier attempt's events kept by a retry,
a `saved` event in a sample recovery rebuilds without its listing), so the
listing is what says an artifact is available. Every failure specific to the
artifact (an unreadable source file, a source file that changes during the
write, a full temp disk, a compression error, a member name the zip format
cannot hold) raises from `write()` to the code that saved, and the sample goes
on. Failures that are not the artifact's (closing the zip, uploading the log)
stay failures to persist the log, as today. Hashing, compression and copying
run off the event loop in bounded memory, so a file larger than memory can be
written; the bytes appended are the bytes the member name's digest was computed
over, or the write fails.

A write completes or leaves nothing a later flush publishes: a write that
fails or is cancelled partway restores the temp zip's length, append
position and central directory to their state before it, so none of its bytes
reach a later flush. A write
holds the zip writer for its duration, so flushes, record writes, other
writes and recorder-served reads wait for it, and a flush never copies a
half-written member. Between two writes of one name, the one that completes
last wins. Every write appends a new member, even when its content equals a
member already in the zip.

**A sample attempt's artifacts are sealed once, when the attempt ends**:
before its record is built, or when it ends without a record. A write that
returned before the seal is in the set; a write still in progress at the seal
fails with `RuntimeError` and leaves nothing, and a write started after it (a
background task that outlives the sample) raises `RuntimeError`. A writer that
must save on every exit, as the swarm does after its final write, writes in a
cleanup path the sample waits for (a `finally` under a shielded cancel scope),
which completes before the seal.

The read surface is async only, like the sandbox and log APIs used from
running code; inspect_swarm's `swarm_diff()` becomes async in the companion
swarm edit (decision: Ransom, 2026-12-14).

### Names and limits

- A name is 1 to 128 characters from `A-Z a-z 0-9 . _ -`, starting with a
  letter or digit. Other names raise `ValueError` at `write()`. Names appear
  only in the listing, never in a member path.
- At most 1,000 artifacts per sample, which bounds the listing in the sample's
  JSON. The 1,001st `write()` of a new name raises `ValueError`.
- Inspect imposes no size limit; members use ZIP64. The limits are the temp
  zip's disk and the transport: S3's whole-file upload of 10,000 parts of
  8 MiB caps a log at about 78 GiB compressed. A composed S3 flush can grow a
  log past that, and a later whole upload of it (after a compaction, a
  rebuild, or a failed composition) then fails. Costs are under
  Compatibility.

### When the record is written

A sample's record is logged as today, from memory or streaming, for a
successful sample or an errored one, and its listing is the attempt's sealed
set, so a sample that fails still keeps what it saved (the swarm saves
"whichever way the swarm ends"). Sample members and summaries are written as
they are today; the artifacts are already in the zip.

A member that no logged listing names is **dead**: content written in an
attempt that logged no record (a `retry_on_error` retry, a crash), a
replaced artifact's earlier content, or the members of a record that a re-run
superseded or a retry pruned, and members inherited from a prior log that
crashed or finished without its sweep. A record read from the current log
never resolves to a dead member; a sample read earlier keeps reading its own
member, at its source location and verified by digest, until the sweep removes
it. **When the log finishes, its central directory holds an artifact member
only if a sample record stored in the log lists it, and only the last entry
under each member name.** The writer takes each stored record's listing from
the body it wrote or the seed's check of the record it inherited (Data
model), and drops every other artifact entry, inherited ones included. A
dropped entry's bytes are dead for compaction, which reclaims them at a
successful finish above its threshold; otherwise they stay in the file. Until
the finish, dead members stay in the central directory and reach flushed
copies, so no running attempt can lose a member it was told it saved.

An attempt starts with an empty set: a `retry_on_error` retry, a requeued
sample's re-run, a re-run in a retry attempt, and a sample resumed from a
checkpoint each start with none. Checkpoints do not capture artifacts
(decision: Ransom, 2026-12-14), and the checkpointing docs say so.

### Stored layout

An artifact's content is a zip member named

```
artifacts/{key}/{sha256}
```

`{key}` is `{encoded id}_epoch_{epoch}`, where the encoded id is the sample id
as rendered in its member name, UTF-8 encoded, with every byte outside
`A-Z a-z 0-9 . _ -` percent-encoded in uppercase hex (`%` and `~` included),
so it is one path segment,
and distinct ids that render to distinct member names give distinct keys.
`{sha256}` is the content's lowercase hex digest. Members use the log's normal
compression and ZIP64.

- The member lives outside `samples/`, so no existing reader, shard planner
  or tamper check mistakes it for a sample, and sample ids reach member paths
  only as one encoded segment of safe characters.
- A member's owner is decided by **exact equality of its key segment** with a
  record's key, never by prefix; every operation that selects members by
  sample (seeding, recovery, the sweep) uses that rule.
- Naming by digest makes a record's members unambiguous under the format's
  last-entry-wins rule: a re-run that writes different content under the same
  artifact name produces a different member, so a prior record's content is
  never overwritten before the re-run is logged. Two artifacts of one sample
  with equal content share one member name.

The members a record owns are exactly those its listing names under its key.

### Paths that keep, copy or drop a record

**A sample record in an `.eval` log and the members its listing names are one
unit on the paths in the goals:** wherever one of them writes a record, its
listed members are in the same log; wherever it drops or supersedes a record,
the members only that record named are dead; where excluded sample bodies
must not reach the destination (a restricted retry seed), neither do their
artifacts.

**Inherited members.** A writer that keeps or copies a member rather than
receiving it from `write()` (from a prior attempt's log, the record's source,
a crashed log) never publishes a listing entry whose member is absent or whose
size differs from the listing; content is verified by digest when it is read,
and `read()` never returns bytes that fail it. A record whose listed member
cannot meet that is refused: retry seeding leaves the record out (below), and
every other path raises `ValueError` naming the log, sample and artifact,
crash recovery of a flushed record included. The implementation chooses the
checks.

**Copies use bounded memory.** No path holds an artifact member in memory to
copy it. Every whole-archive rewrite (compaction, a restricted seed's
rebuild, a remote header-only rewrite) copies artifact members as their stored
compressed bytes rather than through today's recompressing copy, whose zstd
decoder does not bound its output. The accepted whole-archive buffering of
remote header-only edits and conditional S3 writes holds the compressed
archive, not decoded artifacts (Compatibility).

- **The eval's own writes.** Each logged record names the members its sample
  wrote. A re-run of a sample (requeue, a seeded sample run again) supersedes
  the prior record and its members, even if the re-run writes none.
- **`write_eval_log` and re-scoring output** (the recorder's `log_sample` and
  `log_sample_streaming` on any whole-log write to `.eval`): each listed
  member is copied raw from the record's own source, and the copy is the last
  entry under its name, so a member left in the destination by an earlier or
  superseded record is never what the listing resolves to. A record with a
  non-empty listing and no source raises `ValueError` naming the sample and
  artifact. Writing to the object the sample was read from (`inspect score`
  over its input, under any spelling of its location) reads from the source
  before the destination is replaced.
- **Streamed re-scoring and streamed conversion** visit the records they
  visit today (by the input's summaries and the header's sample count); a
  stored record they skip is left out of the output with only its own
  artifacts. Both start their output empty: they never carry an existing
  destination's summaries or members into it (with `--overwrite`, or when
  scoring onto another log), so every summary they publish describes a record
  they wrote. An in-place score keeps today's replacement timing.
- **Exclude and zero**: `exclude_samples()` and `zero_samples()` keep every
  sample and its source, so `write_eval_log` carries every record's artifacts.
- **Retry attempts** into an `.eval` log (`eval_retry`, eval-set passes,
  in-process task retries; from a prior `.eval` file or an in-memory prior;
  by the byte-copy seed or by re-logging; at the initial seed or a later
  admission of a limited dynamic feed): before any flush that could publish
  it, every seeded record (one the attempt will reuse, and an errored or
  unresolved one it will run again) is checked under the inherited-member
  rule against the listing of its winning body (Data model); a listed
  artifact with no source to copy from fails. A record that fails is left out
  of the seeded log, without raising, and its sample runs again as a sample
  with no prior record does. Seeded records keep their members; a restricted
  seed keeps only the members under the kept records' keys, so excluded
  samples' members never reach the destination. A retry into a `.json`
  attempt follows the `.json` rule below.
- **Header-only writes** keep every member.
- **Crash recovery** (`inspect log recover`): a flushed record is copied with
  the members the listing of its winning body names (Data model), under the
  inherited-member rule, and whether a flushed record or the buffer's data
  wins for a key is decided by the winning body's own completion, never by an
  older summary of the key. The writer puts a sample's artifacts in the file
  before its record, and flushes copy the file in order, so a flushed
  record's members are in the crashed log.
  - A sample rebuilt from the buffer whose completed summary has a non-empty
    listing is in progress at the crash, since no flushed record names its
    members: it is rebuilt with its scores, completion and listing cleared, as
    any sample in progress is, and `--incomplete-action` decides it.
  - Buffered data that no summary covers also marks its key's sample in
    progress: SQLite events for a key with no sample row, and filestore
    segment entries the manifest does not list (including when there is no
    manifest yet). It does not when a flushed record of that key completed
    after the data began. Segments the manifest lists are committed history
    and never do. With `error`, such a sample is resolved as an errored
    record built from its buffered init event, as other in-progress samples
    are built; with only its key known, it stays unresolved under both
    dispositions.
  - `--incomplete-max` counts all of these with the other in-progress samples
    before anything is written, and `recover --list` counts them as in
    progress. An unresolved sample keeps the recovered log retryable (its
    status is not `success`), even when every key its header names is
    present.

  Recovery never publishes a completed record whose artifacts it lost.
  Recovering members that no flushed record names is not this design.

**Shard merge raises.** `inspect log merge-shards` and
`merge_eval_log_shards()` raise `ShardSetError`, reported as the CLI's
structured refusal, before writing or deleting anything, when any log the
operation would read, reuse, replace or delete holds a stored record that
lists artifacts: each shard's current and superseded attempts, the shards a
resumed deletion would remove, and an existing merged output it would reuse
or rebuild over. Listings are found by the Data model rule (members under a
key and summary listings locate the bodies to read), so an unlisted member
left by an abandoned attempt does not refuse. The refusal names the log, the
sample and the artifact. Merging shards that hold artifacts is not this
design.

**Writing `.json` raises.** The `.json` recorder raises `ValueError` naming
the sample and artifact when it receives a sample with a non-empty listing,
record by record or as a whole log, so every path that writes `.json` refuses:
`write_eval_log` to a `.json` path or with `format="json"`, streamed
`inspect score` to a `.json` output, and `inspect log convert` to `.json`. A
`.json` retry attempt seeded from an `.eval` prior checks every prior record
within its sample and epoch filters at startup, before its log is first
written, and raises if any lists artifacts, so no later admission refuses
after a partial log reached the destination. The attempt fails at startup
with an errored result in memory and no log written; the prior stays the
newest log, eligible for retry and kept by eval-set cleanup. A user who wants
the `.json` without the artifacts sets `sample.artifacts = None` first.

**Conversion raises.** `inspect log convert`, to any format (`--to eval`
included), streamed or whole, and `inspect log convert-chunked` raise the same
`ValueError` when they reach a record whose body or summary lists artifacts,
since converting logs that have artifacts is a non-goal; so no conversion
publishes a stale summary listing. Conversion surfaces the error as a
`ValueError`, not wrapped in an exception group. A streamed write may leave a
partial output on error, as it does today; converting a local log onto
itself already writes a temporary file and replaces the output only at the
end, so the input is left as it was.

### Reading after the run

`sample_artifacts(sample).read(name)` reads one artifact of a sample read from
an `.eval` log (`read_eval_log`, `read_eval_log_sample`,
`read_eval_log_samples`, or the samples of the `EvalLog` that `eval()`
returns): it reads only that member from the sample's source and accepts no
more content than the listed size (the decoder's temporary output is bounded,
though it may produce a chunk past that size before the read stops), then
verifies length and digest. The returned content needs memory proportional to
the artifact's size, which the log declares; the listed size is not an
independent memory budget. It succeeds when the member now at the source
location, under the source key, matches the listing, even if the log was
rewritten since (an in-place re-score keeps the member); if the member is
absent or fails verification, `read()` raises `ValueError`. It never returns
content other than what the listing's digest names. Inside a running eval, the
`EvalSample` handed to hooks and scanners is the in-process sample and has no
source, whether or not a flush has already published its record; the same
sample read back from the log follows the rules above.

A full read of a remote `.eval` log downloads the whole file, artifacts
included, as it does today; header, summary and single-sample reads never open
an artifact member (a range read may fetch a few bytes past the member it
wants, as today).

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

An older Inspect reading a newer log ignores the listing and the members.
Writing or merging such logs with an older Inspect loses artifacts: a whole
rewrite (re-scoring, `write_eval_log`) drops listing and members; a seed that
copies the prior log keeps every `artifacts/` member, excluded and dead ones
included; a seed that rebuilds the log keeps the listings and drops the
members; `merge-shards` copies records without their members, and with
`--delete-shards` deletes the only copies.

So retrying, re-scoring or rewriting logs that have artifacts needs this
release or later, and their shards must not be merged with an older release
(this one refuses); the docs say so, and nothing enforces it for older
releases: logs keep format version 2 (decision: Ransom, 2026-12-14). A newer
reader or writer refuses a record left with a dangling listing by the
inherited-member rule.

### `.json` logs and runs that do not log samples

A `.json` log never holds artifacts. In a run whose log is `.json`, or that
runs with `log_samples=False`, `write()` raises `ArtifactsUnsupportedError`
and writes nothing. A sample read from a `.json` log has no source, so a
listing written there by hand reads as a listing whose `read()` raises
`ValueError`, and writing it to an `.eval` log raises by the write-back rule.

### Documentation

The eval logs page gains a "Sample Artifacts" section (API, contexts, costs,
limits, the older-version boundary, and that logs with artifacts cannot be
merged from shards), the metadata and store sections point to it for large
data, and the sharding docs say that shard logs with artifacts cannot be
merged in this release. The viewer shows nothing new; `inspect log dump`
prints the listing with each sample.

## Alternatives considered

**Large data in metadata or the store, made cheaper to read.** Binary data
would stay JSON-encoded, in the sample buffer and in every streaming write,
and readers that want the whole sample would still pay for it.

**Stage artifacts outside the log until the record is written.** Repeated
writes would leave no dead members, but it needs private staging directories,
a hand-over to the recorder, collection of abandoned staging, and a second
failure point after the producer recorded `saved`. The known producer writes
once per sample (decision: Ransom, 2026-12-14).

**Commit each record's sample member and summary as one unit.** With
artifacts in the zip before their record, ordering alone keeps a record's
`saved` event with its artifact. Today's batch write does not retry a failed
summary journal (it clears its queue first), so a summary can be older than
its body; retrying the journal keeps published summaries in step, and the
paths that act on artifacts take the listing from the winning body, without
making body and journal writes atomic (decisions: Ransom, 2026-12-14 and
2026-12-15).

**Read every inherited body before carrying it forward.** It would also catch
a record an older release left with a dangling listing in a log with no
artifact members, but it adds a full body read to every retry and recovery of
every log; such a record already lost its artifacts to the older release
(a loss Ransom accepted when he kept format version 2 on 2026-12-14), and
carrying it adds none.

**Pin artifact reads and copies to the S3 version the sample was read from.**
Members are named by digest and verified on read, so a replaced log gives a
missing member or a digest mismatch, never other content; pinning would add
version plumbing to every sample-read path for an earlier error on S3 only
(decision: Ransom, 2026-12-14).

**Drop dead members during the run.** A running attempt can share a digest
with the record it supersedes; dropping at finish, when no attempt runs, needs
no reference tracking.

**Raise the format version so older releases refuse these logs.** An older
merger reuses an existing output before it checks versions, and an older
retry can carry new content under an older header, so a bump would not
enforce the boundary (decision: Ransom, 2026-12-14).

**Merge shards that hold artifacts.** Merge would copy each record's members
and delete a shard only once the output provably holds every record and
artifact binding of that shard, for reused outputs, partial deletions and
superseded attempts. No known producer shards its logs, that gate is large,
and a merger that refuses never deletes or discards anything (decision:
Ransom, 2026-12-15).

**A synchronous read for `swarm_diff()`.** It would block the event loop for
the whole transfer and fail under trio (decision: Ransom, 2026-12-14).

**Name members by the artifact's name** (`artifacts/{key}/{name}`). A re-run's
`write()` would replace a prior record's member before the re-run is logged,
so a retry that then failed would leave the prior record naming other
content, and user text would reach zip paths. Digest names avoid both.

**One log-wide, content-addressed pool** (`artifacts/{sha256}`). Seeding and
the sweep would need reference counts across records instead of selecting by
sample key.

## Compatibility and migration

No migration required: existing logs have no listing, and every reader treats
a missing listing as no artifacts.

- **Log format.** `.eval` gains `artifacts/` members, and `EvalSample` and
  `EvalSampleSummary` gain `artifacts`; the format version stays 2. Older
  Inspect versions read these logs and lose artifacts when they rewrite,
  retry or merge them, including deleting shards that hold the only copies
  (this release refuses to merge them); nothing enforces the boundary
  ([Older Inspect versions](#older-inspect-versions)).
- **JSON schema and TypeScript types.** `inspect log schema` and the viewer's
  generated types gain `SampleArtifact`, `EvalSample.artifacts` and
  `EvalSampleSummary.artifacts`; the types change lands in the ts-mono
  submodule.
- **Public API.** New: `sample_artifacts`, `SampleArtifacts`,
  `ArtifactsUnsupportedError` in `inspect_ai.util`; `SampleArtifact` in
  `inspect_ai.log`. Changed behaviour for logs that have artifacts: writing
  them as `.json`, converting them (chunked included) and merging their shards
  raise; a retry leaves out a seeded record whose listed members are missing
  or the wrong size and runs its sample again; recovery treats an unflushed
  sample with artifacts as in progress, and raises `ValueError` for a flushed
  record whose listed members are missing or the wrong size. For every log,
  streamed conversion and streamed `inspect score` no longer carry an
  existing destination's summaries into their output, a failed summary
  journal write is retried at the next flush, and recovery counts buffered
  data that no summary covers as an in-progress sample.
- **Cost of large artifacts.** Each flush after a write carries the artifact:
  local flushes copy the whole temp file, most remote filesystems upload the
  whole log, and S3 uploads only new bytes except on its first upload or when
  composition is unsupported or fails. Raising `log_buffer` lowers the flush
  count. A large `write()` holds the zip writer, so other samples' record
  writes, flushes and recorder-served reads wait. Dead bytes stay below the
  compaction threshold; a compaction, a restricted seed's rebuild and a
  remote header rewrite copy every live member (artifacts as their stored
  bytes), and on S3 the flush after a compaction or rebuild uploads the whole
  log. A full remote read downloads the artifacts, on S3 into memory first
  (whole-log `inspect score` included). Remote header-only edits and
  conditional S3 writes (exclusion, zeroing, viewer edits) hold the whole log
  in memory, and a conditional S3 write is one upload of at most 5 GiB.
- **Downstream.** inspect_swarm's saved-hub and saved-history steps use the new
  API and raise their `inspect-ai` floor to the release that has it; the
  companion swarm edit changes the swarm design's synchronous `swarm_diff()`
  to async (decision: Ransom, 2026-12-14) and maps `read()`'s
  `KeyError` for a missing artifact to its own `ValueError`; a sample can hold
  several swarm invocations, so it gives each its own artifact name and binds
  the saved outcome to that name. Data frames, Scout
  and the viewer are unchanged beyond the generated types.

## Security

- **Content** comes from code in the sample and may hold model or sandbox
  output. Inspect never parses or executes it, and nothing renders it or
  writes it to a file.
- **Names** follow the name rule and never form member paths.
- **Paths given to `write()`** are read with the host process's permissions,
  as any file the sample's code opens; sandbox paths are not accepted.
- **Logs from others.** A log's listing and members are untrusted on read:
  `read()` accepts no more content than the listed size, with bounded decoder
  output, and verifies length and digest before returning content; it refuses
  a listing entry whose name breaks the name rule or whose digest is not 64
  lowercase hex characters, and resolves members only by the listed digest
  under the record's own key. A crafted log can make a read fail, or allocate
  the size its listing declares, but cannot make it return other content or
  decode past that size without bound.
- **Dead content** (replaced, or from an attempt that logged no record)
  reaches flushed copies during the run and stays in the file's bytes until
  compaction, as a superseded sample member does today. A restricted retry
  seed carries no excluded sample's content forward.
- **Tamper evidence.** Tamper-evident logs protect a sample's events and the
  set of samples, not other sample fields ([What Is Not
  Protected](../docs/tamper-evident-logs.qmd#what-is-not-protected)), so they
  protect neither the listing nor the content. The digest detects corruption,
  not a coordinated edit of a member and its listing.
- **Size.** Nothing caps artifact size; a sample can fill the temp disk or the
  log's storage, as it can today with metadata.

## Test environment

No new CI job or secret. Remote-log behaviour (write-back copies, reads from
S3) is tested against the existing `mock_s3` fixture (moto, no network). No
model provider or Docker test is needed.

## Implementation plan

1. **Format and reading.** `SampleArtifact`, `EvalSample.artifacts`,
   `EvalSampleSummary.artifacts`, the member layout and key encoding, a
   sample's source on read, the read-only
   `sample_artifacts(sample)` handle with bounded decompression and digest
   verification; regenerate the JSON schema and TypeScript types. Files:
   `src/inspect_ai/log/_log.py`,
   `src/inspect_ai/log/_recorders/eval.py`, `src/inspect_ai/log/_file.py`,
   `src/inspect_ai/log/__init__.py`, `src/inspect_ai/util/_artifacts.py`,
   `src/inspect_ai/util/__init__.py`, the ts-mono submodule (types only,
   landed with the land-ts-mono procedure), tests under `tests/log/`.
2. **Writing in a sample.** `write()` in a running sample appending into the
   recorder's temp zip, leaving no entry on failure, the seal on every attempt
   exit, `ArtifactsUnsupportedError`, the listing on every logged record, the
   finish sweep of unlisted members by the winning bodies' listings, and
   artifact members copied as stored bytes by compaction. Files:
   `src/inspect_ai/util/_artifacts.py`, `src/inspect_ai/_eval/task/run.py`,
   `src/inspect_ai/_eval/task/log.py`, `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/log/_recorders/recorder.py`,
   `src/inspect_ai/_util/zipfile.py`, tests in `tests/log/` and
   `tests/test_eval.py`.
3. **Carrying records.** Inherited copies under the inherited-member rule
   (`write_eval_log`, re-scoring output, seeding, recovery), binding
   `sample_artifacts()` while re-scoring, exclude and zero keeping sources,
   the seed's check of every seeded record before any flush in every `.eval`
   retry path, recovery's in-progress rules (including filestore samples with
   no summary) and its threshold and listing counts, streamed conversion
   starting its output empty, and the `.json`, conversion and shard-merge
   refusals. Files: `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/_util/async_zip.py`, `src/inspect_ai/_eval/score.py`,
   `src/inspect_ai/_cli/score.py`, `src/inspect_ai/log/_disposition.py`,
   `src/inspect_ai/log/_shards/`, `src/inspect_ai/log/_recover/`,
   `src/inspect_ai/log/_convert.py`,
   `src/inspect_ai/log/_recorders/chunked/convert.py`,
   `src/inspect_ai/log/_recorders/json.py`, tests.
4. **Docs.** The "Sample Artifacts" section in `docs/eval-logs.qmd`, the
   pointers from the metadata and store sections, the checkpointing note,
   and the shard-merge refusal in the sharding docs.

Steps 1 to 3 are what inspect_swarm needs; step 4 lands with step 3.

## Open questions

**Should recovery keep counting buffered data that no summary covers as an
in-progress sample?**

What I found: that rule (Crash recovery above) needs its own evidence for each
buffer backend, attempt ordering against flushed records, a disposition for
key-only samples and a retryable status, and drew five blocking findings in
one review. It protects no artifact: recovery publishes no record for such a
sample either way, so its artifacts are dead in both cases. Today recovery
does not see these samples at all.

Options:
- (a) Keep the rule as written above.
- (b) Drop it: recovery keeps today's treatment of buffered data with no
  summary, listed under Not this design as a recovery fix of its own.

Recommendation: (b). It is a recovery gap unrelated to artifacts, and keeping
it here keeps recovery mechanics in this design's review.

Confidence: low, because the rule came from the round-5 action Ransom took.

## Not this design

- Deleting an artifact, and listing the saved set while the sample runs.
- An `inspect log artifacts` command, the viewer's listing of a sample's
  artifacts, and a warning when a sample's metadata or store is large.
- Reading a remote log fully without downloading its artifacts, if a code path
  needs it (decision: Ransom, 2026-12-14).
- Recovering artifacts that no flushed record names.
- Artifact content in the viewer (download, preview), extraction on the
  command line, and a content type in the listing.
- Writing artifacts while re-scoring.
- A cap on artifact size, per sample or per log.
- Avoiding the whole-file copy that local and non-S3 remote flushes make, and
  the whole-log memory use of remote header-only edits and conditional S3
  writes, both of which large artifacts make more expensive.
- Server-side copies of artifact members when an S3 log is written back to S3.
- Artifact columns in data frames.
- Merging shards that hold artifacts, a later step if sharded runs that save
  artifacts appear.
- Streamed `inspect score` and streamed and chunked conversion visiting every
  stored record rather than those their summaries and sample count name.
- Non-streaming `inspect score` writing an `.eval` file under a `.json` name
  when its input is `.eval`.
