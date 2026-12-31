# Sample Artifacts

## Overview

A sample artifact is a named piece of binary data that code running in a
sample stores with that sample's record in an `.eval` log: a git bundle, a
model checkpoint, a large file the agent produced. While the sample runs, the
code saves an artifact with `sample_artifacts().write(name, data)`, which
hashes the content and keeps a private temporary copy of it. When the
sample's record is logged, the recorder writes the artifacts into the log's
zip as members of their own, outside the sample's JSON, together with the
record, whose small listing (name, size, SHA-256) names them; reading
samples, listing logs and opening the viewer never open artifact content. The
content of an attempt dropped before the recorder starts appending its record
is never written to the log.

After the run, the content is read back by name from a sample read from the
log, `sample_artifacts(sample).read(name)`, and while a log is re-scored a
scorer reads the scored sample's artifacts through the same handle. The eval's
own log writes, `write_eval_log` (and so `inspect score` writing back and
conversion to `.eval`), exclusion and retry attempts keep a record's artifacts
with the record. A completed sample reaches the log at the usual flush; a
crash before that flush is published leaves it to recovery from the sample
buffer, if the run kept one, which can restore its scores but never its
artifacts. A run whose log cannot hold artifacts (a
`.json` log, `log_samples=False`, a shard log) refuses the save at `write()`,
and the `.json` recorder raises when it receives a sample that has artifacts.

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
for the stored data is not important; the known producer writes once per
sample; the public surface is what that producer uses. An artifact is held in
a private temporary file from `write()` and goes into the log's zip with its
record (decision: Ransom, 2026-12-15).

## Goals and non-goals

Goals:

- A public API to save a sample's artifacts from code running in the sample,
  and to list and read them back after the run and while re-scoring.
- Artifacts are stored in the `.eval` zip outside the sample's JSON; sample
  reads, log listings and the viewer never open their content.
- A record and its artifacts are kept, copied or dropped together by the paths
  the eval and its known consumer use: the eval's own writes, `write_eval_log`
  and `inspect score` write-back, conversion to `.eval`, exclusion and
  zeroing, retry attempts, crash recovery of flushed records.
- Writing `.json` (a `.json` retry included) and chunked conversion raise
  rather than drop a record's artifacts.
- An artifact-specific save failure, or a run that cannot keep artifacts
  (`.json` logs, `log_samples=False`, shard logs), raises at the call, where
  the code that saved can catch it and go on; a failure writing the saved
  content into the log with its record is a failure to persist the log.
- Docs that steer large data away from metadata and the store.

Non-goals:

- Fast or incremental updates. A write replaces the whole artifact.
- Deleting an artifact, or listing the saved set, while the sample runs.
- Reading artifact content while its sample is still running, by the sample
  itself or by any other process.
- Reading a remote log fully without downloading its artifacts.
- Showing artifacts, or downloading their content, in the viewer, or a CLI
  command for them. The listing is part of the sample's JSON, so the viewer's
  sample JSON view and download and `inspect log dump` show it as they show
  any sample field, and the viewer's existing whole-log download serves the
  archive, artifact content included, within that download's existing limits
  (larger logs reach them sooner).
- Streaming or partial reads.
- Artifacts in `.json` logs or shard logs.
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
that file to the destination: an atomic local write, a whole upload for remote
filesystems or, for eligible S3 flushes, a composed upload that copies the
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
The streaming path writes the sample member at once. Several operations keep or
drop members by sample: `seed_from_prior_log()` for a retry (copying the prior
log, or, for a restricted seed, rebuilding it with only the kept sample members
through `compact_zip`, `design/retry-seeded-attempt-log.md`),
`prune_samples()`, a re-run's superseding member, and `compact()`, which at a
successful finish rewrites the zip without dead bytes (bytes no directory entry
accounts for) when they exceed a fraction of the file, decompressing and
recompressing every live member (`compact_zip`, `copy_live_members` in
`src/inspect_ai/_util/zipfile.py`). Compaction and a restricted seed's rebuild
also clear the S3 composition prefix, so the next flush uploads the whole log.
A remote header-only rewrite uses the same recompressing copy. Crash recovery
(`log/_recover/_write.py`) copies sample members raw through `RawMemberWriter`.
No member read is pinned to an S3 version today.

A shard log is one whose location follows the shard layout
(`<dir>/<name>.shards/<k>/<file>`), which `merged_log_for_shard()`
(`src/inspect_ai/_util/log_layout.py`) recognizes by returning its merged log.
Shard merge (`inspect log merge-shards`) copies each shard's sample records
into the merged log, and `--delete-shards` deletes every attempt of each shard.
No known producer of artifacts shards its logs.

### How records are written and read

The sample runner (`src/inspect_ai/_eval/task/run.py`) builds the sample's
`EvalSample` after scoring, before the recorder's lock is taken, and logs it
through `TaskLogger.complete_sample()` or `complete_sample_streaming()`, which
call the recorder and, when a sample buffer exists, record the sample's
summary there with its `completed_at`. A failed attempt that `retry_on_error`
retries logs no record; the retried sample's `error_retries` keeps the earlier
attempts' errors. With `log_samples=False` no sample record is written.

A retry seeds its log before any of its samples run, errored and unresolved
records included. Records are selected by the prior's summaries when it is given
by its `.eval` location (eval-set passes and resumes), and by sample body from
an in-memory prior (`eval_retry` reads the log and passes its samples in memory)
or a `.json` prior. The initial seed from an `.eval` location is byte-copied by
`seed_from_prior_log`; every other seeded record is re-logged through
`Recorder.log_seed_samples`: the initial seed from any other prior, and the
later admissions (a limited dynamic feed's selections, and explicit epochs the
initial seed left out) from any prior. The reuse sweep then reads each planned
body and decides which to reuse. Seeded records reach the destination at the
attempt's flushes.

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
and replaces the output only at the end.

### Crash recovery

`inspect log recover` (`src/inspect_ai/log/_recover/`) builds a new log from a
crashed one: it copies the flushed sample members and rebuilds the other
samples from the sample buffer (the SQLite database or the shared filestore).
A buffered sample whose summary has `completed_at` is rebuilt as completed,
with its scores, and can be reused by a later retry; any other is in progress,
and `--incomplete-action` decides it (`retry`, the default, leaves it for a
retry; `error` resolves it as an error). Before writing anything, a resolving
disposition counts the in-progress samples against `--incomplete-max`.
Recovery enumerates the buffer's summaries; buffered data that no summary
names is not recovered. For a key both the crashed log and the buffer hold,
the log's record wins unless the buffered sample started after the end time
the log's stored summary gives that key (`_superseded_by_buffer` in
`src/inspect_ai/log/_recover/_api.py`). A successful flush releases the
buffer's data for each sample key it wrote (`TaskLogger._flush_pending_samples`
removes the pending `(id, epoch)` pairs), whichever attempt of that key the
rows belong to.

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
sample's listing. A record an attempt logs lists its sealed set sorted by name,
or `None` when the set is empty; any other record keeps the listing accepted
for its write as the caller passed it (below), its order and an empty list
included. It is part of the sample's JSON and of every sample read; the
content never is.
`EvalSampleSummary` is unchanged: a summary carries no listing, so the
summary payload of sample summaries, log listings and the viewer's sample list
is as today; each distinct artifact member adds an entry to the zip directory
those reads parse (Compatibility).
A record's listing is the one in its sample body (the last `samples/` entry
under its key). Members present in the central directory say nothing about
what a record lists (a superseded record's member, a legacy listing without
its member).

A sample read with `artifacts` in `exclude_fields`, by a read that applies the
exclusion, has no listing, and writing it back drops its artifacts, as
excluding `events` drops its events today.
`SampleArtifact` is exported from
`inspect_ai.log`; it is immutable, so a value `write()` returns cannot change
a listing. A record the eval logs lists exactly the members its attempt
wrote (the sealed set), whatever a hook or sample source did to the sample's
`artifacts` list before the record was written. That sealed-set rule covers
attempts that ran. Every other record (a record written back, and a prior record
the eval re-logs without running it: a seed or later admission through
`Recorder.log_seed()` or `Recorder.log_seed_samples()`, or a prior record that
an unseeded retry's reuse sweep accepts and logs through `complete_sample()`) is
written with the listing accepted for that write, the sample's `artifacts` as
the caller passed it, a cleared or trimmed one included; that one listing both
selects the members copied, as in "Paths that keep, copy or drop a record", and
is serialized whole in the body, so a listed member its source no longer held is
missing from the destination (unless the zip being written already holds it
under the key), and its `read()` raises `ValueError`.

An `EvalSample` read from an `.eval` file or URL remembers, in a private
attribute, its **source**: the log's absolute location and the record key it
was read under. A location containing `::`, such as `simplecache::log.eval`, is
saved exactly as given, so a relative path in it stops working when the process
changes directory. Changing directory while a read is in progress is not
supported. Artifacts cannot be read from a log passed inline as a `data:` URL,
or from a log opened by a relative path in a directory whose name contains
`::`. That source is how its artifacts are read and copied; it
survives `model_copy`. A pydantic private attribute takes part in model
equality, so `EvalSample` gets an `__eq__` that leaves out only the source and
compares everything else as today, its existing private attributes included;
samples then compare as they do today. Every copy from a source reads members
under the source's key and writes them under the key of the record being
written, so a copy whose id or epoch was changed still finds its members. A
parsed record written back or re-logged copies the members its listing names;
with no listing (or an empty one) it copies nothing and needs no source. Raw
copies carry every member under the key; choosing them reads no body or
listing beyond what the copy already reads today. Artifact reads and copies
open the source location with Inspect's default filesystem access,
whatever reader the sample was read with. An `EvalSample` built in memory,
validated from JSON, read from a `.json` log, or read from a caller-owned byte
stream has no source.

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
raises `RuntimeError`, since a handle that stored nowhere would lose data.
Interim scoring through the control channel runs scorers against a live
sample without its write context: there `list()` and `read()` raise
`ValueError`, as in the sample's own run, and `write()` raises
`RuntimeError`. With an `EvalSample` it returns a read-only handle on that
sample's stored artifacts.

| Context | `list()` | `read()` | `write()` |
| --- | --- | --- | --- |
| Sample running, `.eval` log with samples | `ValueError` | `ValueError` | allowed |
| Sample running, `.json` log, `log_samples=False` or a shard log | `ValueError` | `ValueError` | `ArtifactsUnsupportedError` |
| Sample being re-scored, read from an `.eval` log | stored listing | stored content | `RuntimeError` |
| `sample_artifacts(sample)`, sample with a source | stored listing | stored content | `RuntimeError` |
| Re-scored, or `sample_artifacts(sample)`, sample without a source | stored listing | `ValueError` | `RuntimeError` |

Elsewhere than a running sample, `read()` raises `ValueError` whenever there is
no stored content to read (a sample without a source), whatever the name, and
`KeyError` when the listing has no such name. Stored content is verified
against the listing's size and SHA-256; a mismatch or a listed member missing
from the source raises `ValueError` naming the sample and artifact. A
decompression error during the read counts as damaged content and raises the
same `ValueError`, whichever layer raised it. A log that cannot be reached
(deleted, denied, timed out) raises the storage error instead, and
`swarm_diff()` must allow for it.
`swarm_diff()`'s `ValueError` cases are these, plus a failed save of a name
with no earlier successful write in the attempt (a failed replacement leaves
the earlier entry): `read()` reports it as `KeyError`, and the companion
swarm edit turns that into its `ValueError`.

`write()` stores `data` under `name`, replacing any artifact of that name in
the sample's listing; `bytes` are the content, and a path names a regular local
file on the host whose content is copied during the call (a later change to the
file has no effect). A path that is not a regular file (a pipe, a device)
raises `ValueError`. The producer keeps the file unchanged until `write()`
returns; the digest names exactly the bytes copied. A `str` is refused with
`TypeError`, so text and paths are never confused. It returns the listing entry
the record will carry. An empty artifact is valid; it is stored, copied and
read like any other.

**`write()` keeps a private copy until the record is logged.** It hashes the
content while copying it to the local temporary storage the recorder's temp zip
uses. The copy is private to the process's user, made in bounded memory off the
event loop, and held from `write()` until the call that logs the attempt's
record returns, the attempt drops it, or the process exits; a successful
replacement of a name releases the copy it supersedes, and a failed one keeps
the earlier entry and its copy. Its layout
is the implementer's choice, provided it holds no open file per artifact. When
`write()` returns, the content is held for the attempt, and the swarm's `saved`
means that the artifact will be in the attempt's record, written with it into
the log. A `saved` event describes the attempt that recorded it: events of an
earlier attempt kept in `error_retries`, or kept by a retry, can say `saved` for
content that attempt dropped, and a transcript recovered after a crash that came
before the attempt's record was published can hold the attempt's own `saved`
event while its record has no listing, so the surviving record's listing is what
says an artifact is available. Every failure specific to the artifact (an
invalid name or type, the count limit, an unreadable source file, a full temp
disk while copying) raises from `write()` to
the code that saved, which can catch it and go on, as the swarm does; uncaught,
it fails the solver or scorer as any exception does. A write that fails or is
cancelled keeps nothing, and an earlier entry of the same name stays. `write()`
does not touch the log or its zip writer, so it never waits for the zip writer
or holds it from a flush, a record write or another sample. Between two writes
of one name, the one that completes last wins.

**A sample attempt's artifacts are sealed once, when the attempt ends**:
before its record is built, or when it ends without a record. A write that
returned before the seal is in the set; a write still in progress at the seal
fails with `RuntimeError` and keeps nothing, and a write started after it (a
background task that outlives the sample) raises `RuntimeError`. A writer that
must save on every exit, as the swarm does after its final write, writes in a
cleanup path the sample waits for (a `finally` under a shielded cancel scope),
which completes before the seal. An attempt that logs a record keeps what it
saved, a cancelled sample whose cancellation record is logged included (with
saves from its shielded cleanup); an attempt that ends without a record (a
`retry_on_error` retry, an abandoned attempt) drops its copies, so its
content never reaches the log.

**A record with artifacts is written into the temp zip when it is logged.** A
record is written at once when its listing is non-empty, when it replaces an
earlier record of its key whose listing is non-empty (even one whose members are
missing), or when its key already has artifact members in the zip being written
(an earlier record's listed members, or members a record carried raw keeps
without listing them); a requeue or a seeded sample run again can meet the last
two with no artifacts of its own. Such a record is never held in the recorder's
in-memory queue: `log_sample()` for it takes the write-at-once path that
streaming and retry seeding already use, and live streamed completion
(`complete_sample_streaming()`) appends the members in the same step as the
streamed body, whose transcript streaming is unchanged. Either way the recorder
appends, as one append that supersedes any earlier record of the same key, the
members the record carries, then the record and its summary journal entry. For
an attempt's record those members are one per distinct digest of its sealed set
(two names with equal content share it); for a parsed copy they are the members
the copy rules below supply or retain, which can be fewer than its listing
names. Other records keep their existing write paths: queued, streamed, or
written through as a re-logged seed is today. This writes only into the local
temp zip and adds no flush: the record is published by the next existing flush
that includes it, routinely the batch or the 60-second timer, and sooner when
another existing flush (a config update, for example) runs first (decision:
Ransom, 2026-12-16). An attempt's write and a parsed copy add members only with
the record that lists them, and a raw copy (below) only with the record whose
key holds them, so a flush never copies a record without the members its write
carried: an attempt's sealed members, for a parsed copy the listed members its
source held, and for a raw copy every member under its key. A record written at
once stays readable through the recorder's buffered-sample read until it is
flushed, as a queued record is today. Compressing and copying the members runs
off the event loop in bounded chunks; what holds the zip writer meanwhile (other
record writes, flushes, and the recorder-served reads) waits for it, as it waits
for a large flush today. A failure in that step (a full disk while appending, a
compression error) is a failure to persist the log, as a failure writing the
record is today, not an artifact error the sample can record: by then the sample
has finished (decision: Ransom, 2026-12-15).

**Appending a record the rule above selects is all or nothing.** That is every
such record, including one that only replaces an earlier record's listing or
removes the artifact entries already under its key that its own listing does not
name. The append either commits the record, its members and its summary journal
entry, which a successful flush that includes the record then publishes (below),
or, when it fails or is interrupted before it commits, leaves the log, the
summary journal, the summaries the recorder serves during the run and writes at
finish, and the recorder's buffered reads as they were before it started: an
earlier record of the same sample, flushed or not, keeps its body, its members
and its summary; bytes it wrote into the temp file are dead until compaction, as
after a failed sample write today (decision: Ransom, 2026-12-17). A record
written at once for any other reason (a streamed completion or a re-logged seed
without artifacts) keeps today's failure behaviour. An append that has committed
stays committed, even when its caller observes a cancellation afterwards. When
it is a sample's own completion (the record an attempt logs as the sample
finishes), the task logger treats the sample as complete: live reads and the
ordinary flush schedule (the batch count and the stale-flush timer) count it as
they count any completed sample, and a seeded record it supersedes is resolved.
A committed seed or later admission (a record `log_seed()` or
`log_seed_samples()` writes) is not a completion: it stays withheld from live
reads, as today, until the reuse sweep accepts it or a re-run supersedes it. A
prior record an unseeded retry's reuse sweep accepts and logs through
`complete_sample()` is accepted when it is logged and counts as that sample's
completion, as today. How the recorder and the logger achieve this is the
implementation's; the cases the guarantee covers, which the implementation
tests, include:

- a cancellation during the streamed write;
- zip work still running after its task is cancelled;
- a failed summary journal entry;
- a failed replacement of an earlier record of the same sample, flushed or
  not, including by a record that has no artifacts, whether the earlier record
  has members under its key or only a listing whose members are missing.

The read surface is async only, like the sandbox and log APIs used from
running code; inspect_swarm's `swarm_diff()` becomes async in the companion
swarm edit (decision: Ransom, 2026-12-14).

### Names and limits

- A name is 1 to 128 characters from `A-Z a-z 0-9 . _ -`, starting with a
  letter or digit. Other names raise `ValueError` at `write()`. Names appear
  only in the listing, never in a member path.
- At most 1,000 artifacts per sample, which bounds the listing in the sample's
  JSON. The 1,001st `write()` of a new name raises `ValueError`.
- Inspect imposes no size limit; members use ZIP64. A log with artifacts is
  larger, and every existing size, upload, download, memory and disk limit
  applies to it as to any log of that size, as do the costs of flushing,
  compacting and reading a log that size; the private copies add each
  pending artifact's size to the local temp disk until its record is written.
  Raising `log_buffer` lowers the number of flushes that copy a large log, and
  keeping artifacts modest keeps the log within those limits (decision:
  Ransom, 2026-12-16).

### When the record is written

A sample's record is logged for a successful sample or an errored one, at once
into the temp zip when the rule above selects it and otherwise by its existing
path, and its listing is the attempt's sealed set, so a sample that fails still
keeps what it saved (the swarm saves "whichever way the swarm ends"). Sample
members and summaries are written as they are today, after the artifact members,
and for a record the rule selects within the one append unit above.

**Flush cadence is unchanged.** Writing into the temp zip at log time adds no
flush: a completed sample with artifacts is published by the next existing flush
that includes it, routinely the batch or the 60-second stale-flush timer,
whichever comes first, as any sample is today, and the sample buffer's data is
released as today (decision: Ransom, 2026-12-15). The window lasts until a flush
holding the record is published, which can take longer than the timer when that
flush waits, uploads slowly, or fails and is retried. A crash in that window
leaves the sample to recovery's ordinary rules (with `log_realtime=False` there
is no buffer, and the sample is lost as today): if recovery selects a surviving
completed buffered row, the sample is rebuilt completed with its scores but no
listing, so its `read(name)` raises `KeyError`; otherwise it is in progress, or
absent, as today. A published local snapshot survives a crash of the writer
process; intermediate local snapshots are written without `fsync`, so a host or
power loss can lose the latest one, as today.

**Logging or pruning a record replaces its key's members.** In the same step
that appends a record, artifact entries under its key that its listing does not
name leave the central directory, and `prune_samples()` drops a key's artifact
entries with the sample member it removes, and only then. So a re-run that
supersedes a record (a requeue, a seeded sample run again) supersedes that
record's members, even if the re-run writes none. A replacing write that fails
leaves the record it would supersede, with its members, as it was (the
all-or-nothing rule above). A record carried raw from a prior log or by recovery
keeps every member under its key; a parsed record re-logged or written back has
the members its listing names that its source held, and keeps a listed member
the zip being written already held under its key when the source lacked it
(members are named by digest and verified by `read()`). The destination is
always the zip the recorder is writing: a whole-log write starts a new zip, so
an earlier output file at that location supplies no members. A dropped entry's
bytes are dead for compaction, which reclaims them at a successful finish above
its threshold; otherwise they stay in the file. A sample read earlier from the
same location that lists a dropped member raises `ValueError` at `read()`.

An attempt starts with an empty set: a `retry_on_error` retry, a requeued
sample's re-run, a re-run in a retry attempt, and a sample resumed from a
checkpoint each start with none. Checkpoints do not capture artifacts
(decision: Ransom, 2026-12-14), and the checkpointing docs say so.

### Stored layout

An artifact's content is a zip member named

```
artifacts/{key}/{sha256}
```

`{key}` is `{encoded id}_epoch_{epoch}`, where the encoded id is the record's
sample id as a string (`str(id)`, as `SampleRecordKey` renders it), UTF-8
encoded, with every byte outside `A-Z a-z 0-9 . _ -` percent-encoded in
uppercase hex (`%` and `~` included), so it is one path segment and distinct
rendered ids give distinct keys for an epoch (an integer id and the string of
its digits render alike and share a key, as they share a sample member name
today). The key comes from the record's id and epoch (its summary or body),
never from its sample member's name, so a rewrite that normalizes member names
(a separator change when a zip is rewritten on Windows) leaves the record and
its artifacts associated; every operation that selects members by key (record
writes, pruning, seeding, recovery) takes the id and epoch from the record. Two
distinct ids whose sample member names become one under that normalization
collide as their sample bodies do today, and nothing checks for it; `read()`
reports a listing whose members are not under its key. Finding a sample body
by a name rebuilt from its id (published single-sample reads, a restricted
seed's selection) misses a body whose name was normalized, even with one id,
as today; its artifacts stay under its key. `{sha256}` is the
content's lowercase hex digest. Members use the log's normal compression and
ZIP64.

- The member lives outside `samples/`, so no existing reader, shard planner
  or tamper check mistakes it for a sample, and sample ids reach member paths
  only as one encoded segment of safe characters.
- A member's owner is decided by **exact equality of its key segment** with a
  record's key, never by prefix; every operation that selects members by
  sample (record writes, pruning, seeding, recovery) uses that rule.
- Naming by digest makes a record's members unambiguous under the format's
  last-entry-wins rule: a re-run that writes different content under the same
  artifact name produces a different member, so a record that a copy carries
  with every member under its key never resolves a listed digest to other
  content. Two artifacts of one sample with equal content share one member
  name.

The members a record owns are exactly those its listing names under its key;
a listed member the log does not hold is reported by `read()`.

### Paths that keep, copy or drop a record

**A sample record in an `.eval` log and the members its listing names are one
unit on the paths in the goals:** wherever one of them writes a record, its
listed members that its source held are in the same log (a missing one surfacing
at `read()`); wherever it drops or supersedes a record, its members leave the
central directory with it; where excluded sample bodies must not reach the
destination (a restricted retry seed), neither do their artifacts: the seed
selects only the kept records' keys, which keeps excluded content out of the new
log when the source is a structurally valid archive that does not change during
the transfer and no normalized name collision (see "Stored layout") made the
seed keep another body's key (decision: Ransom, 2026-12-16), and `read()` still
verifies what was kept. Members are copied as the source holds them; content is
verified by `read()`, not by the copy. The source can change between the
sample's read and the copy, or during it; whatever a copy wrote, `read()`
returns only content that matches the listing's digest.

**Raw copies carry by key; parsed records copy by listing.** A raw copy (the
byte-copy retry seed, recovery's raw copy) copies every member under the
record's exact key as the source held them; choosing them adds no body or
listing read, and recovery's raw copy processes the sample member as it does
today. A parsed record with a source, whether re-logged through the recorder's
`log_sample()` (a seed or later admission re-logged, recovery's parse-and-relog
fallback) or written back (`write_eval_log`, `inspect score`, conversion to
`.eval`), copies the members its listing names from that source. Neither kind
checks the members it copies: a listed member the source does not hold is left
out, a listing entry whose digest string is not 64 lowercase hex characters
names no member and is left out the same way (a listing that fails the sample's
schema, such as a missing digest, fails validation as today), and a member whose
content no longer matches its listing is copied as it is. Artifact names are
checked at `write()` only; they never form a member path. The members are in the
destination before the record can be published. A parsed record with a non-empty
listing and no source raises `ValueError` naming the sample and artifact before
that record is published. A listed member the source holds but that cannot be
read (a zip structure or read error, or a transfer that ends before the member's
stored size) fails the write before the record is published, as any I/O error on
the source does. A source that no longer exists holds none of the members, so
they are left out and the listing is carried (a retry whose prior log was
deleted re-logs the samples it still holds in memory this way); any other error
opening a source fails the write as any I/O error does, an access denial
included (on S3, a missing key read without list permission is a denial).
`read()` verifies size and digest and raises `ValueError` naming the sample and
artifact when a member is missing or wrong, so a record left without its
member (an older release's rewrite, outside damage, or a source location that
now holds another generation of the log) reads its listing as before and fails
at `read(name)`, and a log with an absent artifact, or one whose bytes are
wrong, can still be retried, recovered and re-scored (decisions: Ransom,
2026-12-15 and 2026-12-16).

**Remote header edits and conditional S3 writes buffer the whole log.** They
hold the whole log in memory, including its artifacts, as they do today; a
streaming rewrite is not this design. Elsewhere Inspect's own member copies use
bounded buffers, compaction and a restricted seed's rebuild included; a
filesystem that materializes the archive to serve a range still holds it in
memory ("Reading after the run").

- **The eval's own writes.** Each logged record of an attempt that ran names
  the members that attempt wrote, appended with it. A re-run of a sample
  (requeue, a seeded sample run again) supersedes the prior record and its
  members, even if the re-run writes none. A prior record re-logged without
  running is inherited and keeps its listing, with its members copied by the
  rule above.
- **`write_eval_log` and re-scoring output** (the recorder's `log_sample` and
  `log_sample_streaming` on any whole-log write to `.eval`): each record copies
  its listed members from its own source by the rule above into the new zip it
  writes, so no member of an earlier output file at that location answers the
  listing, and each copy is the last entry under its name. When a
  record raises, streamed re-scoring may already have published earlier
  batches, which stay, as on any error today. Copies open each source with
  Inspect's default filesystem access, so a sample read through a
  caller-supplied reader or credentials the default access lacks reads fine
  and then fails to copy. Because sources are not pinned, a sample read from
  one generation of a log whose location now holds another copies the listed
  members that location holds now, and `read()` reports any that are missing
  or changed. Writing to the object the
  sample was read from (`inspect score` over its input, under any spelling of
  its location) reads from the source before the destination is replaced.
  Writing back into a merged shard output keeps today's behaviour: a later
  `merge-shards` rebuild replaces the output's samples from the shards, so
  artifacts written into a merged output can be lost, while a separate log
  keeps them (decision: Ransom, 2026-12-15).
- **Streamed re-scoring and streamed conversion** visit the records they
  visit today (re-scoring by the input's summaries and the header's sample
  count, conversion by the keys the input recorder's `read_log_sample_ids()`
  returns); a stored record they skip is left out of the output with only its
  own artifacts.
- **Exclude and zero**: `exclude_samples()` and `zero_samples()` keep every
  sample and its source, so `write_eval_log` carries every record's artifacts.
- **Retry attempts** into an `.eval` log (`eval_retry`, eval-set passes,
  in-process task retries): the initial seed from a prior given by its `.eval`
  location (eval-set passes and resumes) is a byte copy, which carries each
  seeded record's members by key from the prior log. A prior record re-logged
  through `Recorder.log_seed_samples()` (the initial seed from an in-memory
  prior, which is how `eval_retry` passes it after reading the log, or from a
  `.json` prior; and every later admission, a limited dynamic feed's selection
  or an explicit epoch the initial seed left out, from any prior) is a parsed
  copy: it copies its listed members from its source by the rule above, so
  members under its key that its listing does not name stay behind. Selection is
  separate from copying: records are selected by the prior's summaries when it
  is given by its `.eval` location, so a body the summaries do not name is
  skipped, and by sample body otherwise, so such a body can be re-logged; a
  record with a non-empty listing and no source (a `.json` prior, including one
  written by `inspect log dump`, or a log read from a byte stream) raises
  `ValueError` naming the sample and artifact before that record is published.
  At seeding the attempt then fails as a seed failure does today, with no log
  written; at a later admission it fails as an admission failure does today, and
  records an earlier flush published stay in the errored log (a source deleted
  mid-retry leaves listed members missing, which `read()` reports). A restricted
  byte-copy seed keeps only the members under the kept records' keys, so
  excluded samples' members never reach the destination, orphan members under
  keys with no flushed body included, even when every existing sample body is
  kept. A byte-copy seed that drops a body (an unrestricted one drops bodies the
  prior's summaries do not name) drops that key's artifact entries with it, by
  the pruning rule; their bytes stay until compaction, and every member under a
  kept key is carried. An `.eval` retry with `log_samples=False` re-logs no
  records; its new log holds no samples, and eval-set's default cleanup can then
  remove the prior that held the artifacts, as it removes any superseded prior
  today (`retry_cleanup=False` keeps it). A retry into a `.json` log follows the
  `.json` rule below.
- **Header-only writes** keep every member.
- **Crash recovery** (`inspect log recover`): a flushed record copied raw
  carries every member under its key; one that recovery parses and re-logs (it
  has no usable summary, or the raw copy fails validation) copies the members
  its listing names, and none when it has no listing, so members under its key
  that no record lists stay behind. Recovery treats buffered samples as it does
  today; a sample with artifacts is normally recovered from its published
  record, and one the crash caught before that publication follows the rule in
  "When the record is written". Recovery chooses between a flushed record and
  the buffer's copy of the same key as it does today, so recovery with
  `--overwrite` can discard the only flushed copy of a record and its artifacts:
  after a failed journal write and a crash, or when a crash interrupts a newer
  re-run (a requeue) that had reached the buffer. Recovery to a separate output
  keeps the original (decision: Ransom, 2026-12-15). Recovering members that no
  flushed record names, and buffered data that no summary names, are not this
  design.

**Sharded runs cannot save artifacts.** When `merged_log_for_shard()` says the
running eval's log is a shard log, `write()` raises `ArtifactsUnsupportedError`
and the swarm records `unsupported`; that is the only shard check (decision:
Ransom, 2026-12-15). It reads the layout of the log path it is given, so a path
that reaches a shard directory under another spelling (a symlink, an alias) can
hide the layout; `write()` then saves, and a later merge with `--delete-shards`
loses those artifacts. Shard merge, which copies sample records without other
members, is unchanged. An artifact log written or copied into a shard directory
by other means (`write_eval_log`, `inspect score` to a shard path, a retry or
recovery whose output is a shard, a copy by hand) is not refused; the docs say
that a merge leaves its artifacts behind and that `--delete-shards` then deletes
them.

**The `.json` recorder refuses artifacts.** `JSONRecorder.log_sample()` (eval
runs, retry seeding, later admissions) and `JSONRecorder.write_log()`
(`write_eval_log()`, `inspect score`, conversion to `.json`) raise
`ValueError` naming the sample when a sample it writes has a non-empty
listing, including samples a header-only write takes from the existing
destination. That is the only `.json` check (decision: Ransom, 2026-12-15): a
`.json` retry from a prior with artifacts fails when the first such sample
reaches the recorder, possibly after the new log has started, and the outcome
follows today's failed-attempt handling, eval-set's retry selection and
cleanup included, so the prior is not guaranteed to be kept beside the newer
failed attempt. Swarm logs are `.eval`, so this refuses nothing a known user
does. A user who wants a `.json` log without the artifacts sets
`sample.artifacts = None` on each sample before writing it.

**Conversion.** `inspect log convert --to eval` writes through
`write_eval_log` or the `.eval` recorder's `log_sample`, so it carries a
sourced sample's listed members by the write-back rule; conversion to `.json`
refuses through the `.json` recorder (decision: Ransom, 2026-12-15).
`inspect log convert-chunked` bypasses the recorder and raises `ValueError`
naming the sample and artifact when a record it splits lists artifacts in its
body. A refusal or copy error inside a streamed conversion can reach
`convert_eval_logs()` callers inside an `ExceptionGroup`, as any per-sample
error does today, and with `--overwrite` a distinct destination may already
hold a partial log; converting a local log onto itself writes a temporary
file and replaces the output only at the end.

### Reading after the run

`sample_artifacts(sample).read(name)` reads one artifact of a sample read from
an `.eval` log (`read_eval_log`, `read_eval_log_sample`,
`read_eval_log_samples`, or the samples of the `EvalLog` that `eval()`
returns): where the filesystem serves ranges without fetching the whole file,
it opens and decodes only that member from the sample's source, with the
metadata reads every single-member read makes today (a directory read can
fetch incidental bytes of neighbouring members), returns no more
than the listed size, and verifies length and digest. The returned content
needs memory proportional to the artifact's size, which the log declares; the
listed size is not an independent memory budget. It succeeds when the member
now at the source location, under the source key, matches the listing, even if
the log was rewritten since (an in-place re-score keeps the member); if the
member is absent or fails verification, `read()` raises `ValueError`. It never
returns content other than what the listing's digest names. Inside a running
eval, the `EvalSample` handed to hooks and scanners is the in-process sample
and has no source, whether or not a flush has already published its record; the
same sample read back from the log follows the rules above.

Artifact reads and copies reopen the source location with Inspect's default
filesystem access and read the member by range, as single-sample reads do, so
they need that access and random access to the location even when the sample
was read through a caller-supplied reader or came from a full read that
downloaded the log. Header, summary and single-sample reads never open an
artifact member; reads that fetch the whole log (a full remote read, a
filesystem that materializes the archive to serve a range) fetch the artifacts
with it, as they fetch every sample today.

### Re-scoring

While `score_async()` (and so `inspect score`) scores a sample, the
no-argument `sample_artifacts()` handle is bound to the `EvalSample` being
scored: `list()` and `read()` serve its stored artifacts from its source, and
`write()` raises `RuntimeError`. A scorer that re-scores a sample therefore
reads its artifacts without needing the `EvalSample`; in the sample's own run
the same call raises `ValueError`, which is `swarm_diff()`'s contract. The
re-scored record keeps its listing, and the output log carries its artifacts
by the write-back rule, whether the output is a new `.eval` file or the input.
Each `read()` returns the whole artifact in memory, so scorers running
concurrently hold every artifact they have read.

### Older Inspect versions

An older Inspect reading a newer log ignores the listing and the members.
Writing such logs with an older Inspect loses artifacts: a whole rewrite
(re-scoring, `write_eval_log`) drops listing and members; a seed that copies
the prior log keeps every `artifacts/` member, excluded ones included; a seed
that rebuilds the log keeps the listings and drops the members; and
`inspect log recover` either copies a flushed sample body raw, keeping its
listing without its members, so `read(name)` raises `ValueError`, or, in its
parse-and-relog fallback, drops the listing with the older sample schema, so
`read(name)` raises `KeyError`.

So retrying, recovering, re-scoring or rewriting logs that have artifacts needs
this release or later; the docs say so, and nothing enforces it for older
releases: logs keep format version 2 (decision: Ransom, 2026-12-14). This
release carries a record left with a dangling listing as it is: its listing
reads as before, `read(name)` raises `ValueError`, and writing it back keeps the
listing without the member.

### Runs that cannot keep artifacts

In a run whose log is `.json`, that runs with `log_samples=False`, or whose
log is a shard log (the shard rule above), `write()` raises
`ArtifactsUnsupportedError` and writes nothing, and the swarm records
`unsupported`. A sample read from a `.json` log has no source, so a listing
written there by hand reads as a listing whose `read()` raises `ValueError`,
and copying it to an `.eval` log raises.

### Documentation

The eval logs page gains a "Sample Artifacts" section (API, contexts, costs,
limits, the older-version boundary, and the runs that cannot keep
artifacts), the metadata and store sections point to it for large data, and
the sharding docs say that a sharded run cannot save artifacts. The section
also states the documented loss cases: a merge of an artifact log written into
a shard directory leaves its artifacts behind and `--delete-shards` deletes
them, a later `merge-shards` rebuild drops artifacts written into a merged
output, and a `.json` retry fails when a record it re-logs carries a
non-empty listing (not when the retry runs with `log_samples=False` or selects
only records without artifacts) and then does not guarantee the prior is kept,
and that a sample recovered after a crash before its record
was published can keep its scores and its `saved` events without a listing.
The listing is the stored reference to an artifact, and a successful `read()`
is what confirms its content is available, since an inherited listing can
name a member that is missing. The viewer has no dedicated display: the
listing appears in the sample's JSON view and download, as any sample field
does, and `inspect log dump` prints it with each sample.

## Alternatives considered

**Large data in metadata or the store, made cheaper to read.** Binary data
would stay JSON-encoded, in the sample buffer and in every streaming write,
and readers that want the whole sample would still pay for it.

**Append each artifact into the log's zip at `write()`.** `saved` would mean
the content is already in the zip, and no artifact failure could happen after
the producer recorded it. But a failed or cancelled write would have to undo
its append, with a rule for when that undo fails; members of attempts that log
no record, and replaced content, would reach mid-run flushes and need a finish
sweep that tells this run's records from carried ones; and every write would
hold the zip writer, stalling other samples' records and flushes. A private
temporary copy costs one extra local copy, and a failure appending it at record
time is a log persistence failure rather than an artifact error the swarm can
record (decision: Ransom, 2026-12-15). Named staging directories that outlive
the process were also considered; they need a published layout and
collection of abandoned files, which a copy released with the process does
not.

**Treat an unflushed sample with artifacts as in progress at recovery.** The
buffer's summary would carry the listing, and recovery would rebuild a
completed sample that had artifacts but never reached the log as in
progress, counted by `recover --list` and `--incomplete-max`, so it re-runs
rather than losing its artifacts. That needs a listing in every summary, per
backend reclassification and counting, and a re-run of what is usually a
completed sample (decision: Ransom, 2026-12-15).

**Flush the log as soon as a sample with artifacts is logged.** It would
narrow the crash window from up to a minute to the flush itself, but each
such sample would add a flush (a whole-file copy on local logs and most
remote filesystems), admission of other samples would wait while it
completes, and releasing buffer data while a requeued attempt of the same
sample starts would need attempt-scoped removal in both buffer backends. The
loss is a completed sample that keeps its scores and loses its listing
(decision: Ransom, 2026-12-15).

**Check inherited members at seeding and recovery.** A seed or recovery would
read each inherited body and leave out (and re-run) a record whose member is
missing. A record can lose its member through an older release's rewrite or
recovery, outside damage, a source that disappeared before a copy, or a shard
merge, losses the design accepts, and discarding a completed, scored record
re-runs it, which for a swarm is a whole swarm run.
Copying members without checking them and verifying on `read()` adds no body
reads (decision: Ransom, 2026-12-15).

**Raise at write-back when a listed member is missing or the wrong size.**
`write_eval_log` and `inspect score` would fail early on a damaged log
rather than carry its dangling listing. But re-logged retry and recovery
records must not raise, and every caller reaches the recorder through the
same `log_sample()`, so the recorder would need a strict-or-lenient mode; and
a log with one damaged artifact could not be re-scored from the command line
at all. One rule for every parsed record, with `read()` reporting the missing
member, is simpler (decision: Ransom, 2026-12-15).

**Pin artifact reads and copies to the S3 version the sample was read from.**
Members are named by digest and verified on read, so a replaced log gives a
missing member or a digest mismatch, never other content; pinning would add
version plumbing to every sample-read path for an earlier error on S3 only
(decision: Ransom, 2026-12-14).

**Raise the format version so older releases refuse these logs.** An older
retry can carry new content under an older header, so a bump would not
enforce the boundary (decision: Ransom, 2026-12-14).

**Allow artifacts in sharded runs and refuse at shard merge.** Merge would
have to check every log it reads, reuses, replaces or deletes, and act only
on the generations it checked, across superseded attempts, reused outputs and
deletions on local files and S3, while workers may still write. Refusing at
`write()` has no such race, and no known producer shards its logs (decision:
Ransom, 2026-12-15). Merging shards that hold artifacts would need the same
gate before any deletion.

**Also refuse artifact records in the `.eval` recorder for a shard
destination.** It would catch `write_eval_log`, re-scoring and retries into a
shard path, but needs a rule for which destination counts in staged and
conditional writes, and still misses raw copies and copies by hand. No known
producer writes artifact logs into shard directories, so the docs say what a
merge does to them instead (decision: Ransom, 2026-12-15).

**Refuse a `.json` retry at startup.** Retry orchestration would inspect the
prior (its archive's directory, or a location-less prior's listings) before
loading it, recovering it or writing anything, so the prior always stays
beside a refused attempt. It needs ordering against recovery and format
resolution in mixed batches; `.json` is a legacy format, and refusing in the
recorder is enough (decision: Ransom, 2026-12-15).

**Choose between a flushed record and its buffered copy by the flushed
body.** Recovery would read the flushed body's completion time rather than
the stored summary's. A raw copy carries members by key, so the choice no longer
separates a record from its artifacts; the wrong choice needs a failed
journal write followed by a crash and exists without artifacts (decision:
Ransom, 2026-12-15).

**A synchronous read for `swarm_diff()`.** It would block the event loop for
the whole transfer and fail under trio (decision: Ransom, 2026-12-14).

**Name members by the artifact's name** (`artifacts/{key}/{name}`). Records
of different attempts under one key (a carried prior and its re-run, the
members a copy carries by key) would share member names for different
content, so the last entry could resolve a listing to another attempt's
content, and user text would reach zip paths. Digest names keep different
contents apart and member paths free of user text.

**One log-wide, content-addressed pool** (`artifacts/{sha256}`). Seeding,
pruning and replacing a record would need reference counts across records
instead of selecting by sample key.

## Compatibility and migration

No migration required: existing logs have no listing, and every reader treats
a missing listing as no artifacts.

- **Log format.** `.eval` gains `artifacts/` members, and `EvalSample` gains
  `artifacts`; `EvalSampleSummary` is unchanged; the format version stays 2.
  Older Inspect versions read these logs, but can break artifact access when
  they rewrite, retry or recover them, while a retry that copies the prior
  archive can keep artifact bytes, excluded samples' included; nothing enforces
  the boundary ([Older Inspect versions](#older-inspect-versions)).
- **JSON schema and TypeScript types.** `inspect log schema` and the viewer's
  generated types gain `SampleArtifact` and `EvalSample.artifacts`; the types
  change lands in the ts-mono submodule.
- **Public API.** New: `sample_artifacts`, `SampleArtifacts`,
  `ArtifactsUnsupportedError` in `inspect_ai.util`; `SampleArtifact` in
  `inspect_ai.log`. Changed behaviour only for logs that have artifacts: writing
  them as `.json` and chunked conversion raise `ValueError`; conversion to
  `.eval` carries them; a log with artifacts merged from a shard directory loses
  them. A retry that hits one of these, or re-logs a listed sample with no
  source, fails as today's failed attempts do: with no log written when it fails
  at seeding, otherwise with an errored log, and a `.json` retry's prior is not
  guaranteed to be kept beside it. A sample with artifacts that a crash caught
  before a flush holding its record was published is left to recovery as today:
  when recovery selects its surviving completed buffer row, it keeps its scores
  without its listing, and with `log_realtime=False` it is lost. A failure
  writing an artifact into the log when its record is logged fails the log's
  persistence, as a failed record write does. Retry, recovery and write-back
  carry a record's members as the source held them; an absent member, or one
  whose bytes fail verification, surfaces at `read()`, so `write_eval_log`
  writes such a log back rather than raise, and `inspect score` does too when
  its scorers do not read that artifact or handle its read failure. A member
  the source holds but cannot read (a zip structure or read error) fails the
  write. In a sharded run, `write()` raises
  `ArtifactsUnsupportedError`. A sample read with `artifacts` excluded is
  written back without them, as with `events` today.
- **Cost of large artifacts.** Existing limits apply to the larger log as in
  [Names and limits](#names-and-limits). Specific to artifacts: each one's
  private copy uses local temp disk from `write()` until its record is logged,
  and while the record is appended the private copy and the compressed member
  coexist; each artifact member adds a central-directory entry, and appending
  large members, or copying a remote source's members for a later admission,
  holds the zip writer while it runs.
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
  output. Inspect never parses or executes it and nothing renders it;
  `inspect view bundle` copies whole logs, so a shared bundle carries their
  artifacts. A log produced by a restricted retry seed holds no excluded
  sample's body or artifact members only under the conditions in "Paths that
  keep, copy or drop a record" (a structurally valid source archive that did
  not change during the transfer, and no normalized name collision); check
  that before sharing it in place of the prior. The promise covers sample
  bodies and artifact members, not the prior's other metadata: summaries
  (which can hold sample input, targets and metadata) can stay in the file's
  bytes, out of the directory, until a rewrite such as compaction removes
  them. It also covers excluded keys only: a kept key
  is carried with every member under it, which can include members its
  surviving listing does not name (one an older writer left behind, for
  example).
- **Names** follow the name rule, checked at `write()`, and never form member
  paths.
- **Paths given to `write()`** are read with the host process's permissions,
  as any file the sample's code opens; sandbox paths are not accepted.
- **Logs from others.** A log's listing and members are untrusted on read:
  `read()` accepts no more content than the listed size, with bounded decoder
  output, and verifies length and digest before returning content; a listing
  entry whose digest is not 64 lowercase hex characters names no member and
  reads as missing, and members resolve only by the listed digest under the
  record's own key. A crafted log can make a read fail, or allocate
  the size its listing declares, but cannot make it return other content or
  decode past that size without bound.
- **Superseded content.** Content of an attempt dropped before the recorder
  starts appending its record is never written to the log; its temporary copy is
  private to the process's user and released with the attempt. A failed or
  cancelled append leaves the entries it introduced out of the central
  directory, while an entry the record it would replace already held stays; a
  replacement drops the entries its listing no longer names and keeps those it
  still names, and a prune drops all of its key's entries; the bytes of
  unindexed entries can stay in the file, and in snapshots flushed from it,
  until compaction, as a superseded sample member does today, so a shared
  archive can hold unindexed bytes of a failed or cancelled append. A restricted
  retry seed carries no excluded sample's body or artifact members forward under
  the conditions above.
- **Tamper evidence.** Tamper-evident logs protect a sample's events and the
  set of samples, not other sample fields ([What Is Not
  Protected](../docs/tamper-evident-logs.qmd#what-is-not-protected)), so they
  protect neither the listing nor the content. The digest detects corruption,
  not a coordinated edit of a member and its listing.
- **Size.** Nothing caps artifact size; a sample can fill the temp disk (its
  private copies, plus the compressed members while they are appended) or the
  log's storage, as it can today with
  metadata.

## Test environment

No new CI job or secret. Remote-log behaviour (write-back copies, reads from
S3) is tested against the existing `mock_s3` fixture (moto, no network). No
model provider or Docker test is needed.

## Implementation plan

1. **Format and reading.** `SampleArtifact`, `EvalSample.artifacts`, the
   member layout and key encoding, a
   sample's source on read, the read-only
   `sample_artifacts(sample)` handle with bounded decompression and digest
   verification; regenerate the JSON schema and TypeScript types. Files:
   `src/inspect_ai/log/_log.py`,
   `src/inspect_ai/log/_recorders/eval.py`, `src/inspect_ai/log/_file.py`,
   `src/inspect_ai/log/__init__.py`, `src/inspect_ai/util/_artifacts.py`,
   `src/inspect_ai/util/__init__.py`, the ts-mono submodule (types only,
   landed with the land-ts-mono procedure), tests under `tests/log/`.
2. **Writing in a sample.** `write()` in a running sample copying into the
   attempt's temporary copies, the seal on every attempt exit,
   `ArtifactsUnsupportedError` (shard logs included), appending the members
   with each logged record and replacing the key's other members, pruning a
   key's members, publishing only complete appends, and bounded-memory copies
   in compaction. Files:
   `src/inspect_ai/util/_artifacts.py`, `src/inspect_ai/_eval/task/run.py`,
   `src/inspect_ai/_eval/task/log.py`, `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/log/_recorders/recorder.py`,
   `src/inspect_ai/_util/zipfile.py`, tests in `tests/log/` and
   `tests/test_eval.py`.
3. **Carrying records.** Parsed records copying their listed members from
   their source (write-back, re-scoring output, re-logged seeds and admissions,
   recovery's parsed fallback), raw copies carrying members by key (the
   byte-copy seed, recovery's raw copy), binding `sample_artifacts()` while
   re-scoring, exclude and zero keeping sources, and the `.json` recorder and
   chunked-conversion refusals. Files: `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/_util/async_zip.py`, `src/inspect_ai/_eval/score.py`,
   `src/inspect_ai/_cli/score.py`, `src/inspect_ai/log/_disposition.py`,
   `src/inspect_ai/log/_recover/`, `src/inspect_ai/log/_convert.py`,
   `src/inspect_ai/log/_recorders/chunked/convert.py`,
   `src/inspect_ai/log/_recorders/json.py`, tests.
4. **Docs.** The "Sample Artifacts" section in `docs/eval-logs.qmd`, the
   pointers from the metadata and store sections, the checkpointing note,
   the sharded-run refusal in the sharding docs, and the loss cases listed in
   "Documentation".

Steps 1 to 3 are what inspect_swarm needs; step 4 lands with step 3.

## Open questions

None.

## Not this design

- Deleting an artifact, and listing the saved set while the sample runs.
- An `inspect log artifacts` command, a dedicated viewer display of a
  sample's artifacts, and a warning when a sample's metadata or store is large.
- Reading a remote log fully without downloading its artifacts, if a code path
  needs it (decision: Ransom, 2026-12-14).
- Recovering artifacts that no flushed record names.
- A flush releasing a requeued attempt's buffer data: a flush removes the
  buffer data of every sample key it wrote, so a requeued attempt of the same
  sample that starts while that flush is in flight, or whose removal a read
  lease defers, can lose its own rows and events, an existing recovery bug
  with or without artifacts.
- Recovering buffered data that no summary names (an SQLite sample's init
  events before its row, a filestore segment written before its manifest),
  a recovery fix of its own (decision: Ransom, 2026-12-15).
- Recovery to an explicit output that resolves to its own source (a
  `file://` alias of it, for example), which today writes over the source
  while reading it, with or without artifacts.
- Artifact content in the viewer (download, preview), extraction on the
  command line, and a content type in the listing.
- Writing artifacts while re-scoring.
- A cap on artifact size, per sample or per log.
- Avoiding the whole-file copy that local and non-S3 remote flushes make, and
  the whole-log memory use of remote header-only edits and conditional S3
  writes, both of which large artifacts make more expensive. A header edit of
  a remote log (the viewer's tag and metadata edits, inspect_flow's
  `write_dirty`) holds the log's artifacts in memory; a streaming rewrite is a
  later step.
- Server-side copies of artifact members when an S3 log is written back to S3.
- Artifact columns in data frames.
- Artifacts in sharded runs, merging shards that hold artifacts, and refusing
  artifact logs written into shard directories, a later step if sharded runs
  that save artifacts appear.
- Keeping artifacts written into a merged shard output across a later
  `merge-shards` rebuild.
- Chunked conversion carrying artifacts.
- Recovery choosing the older of a flushed record and its buffered copy when
  a failed journal write leaves the stored summary older than the body and
  the run then crashes, an existing recovery bug with or without artifacts,
  and refusing `--overwrite` when that choice displaces a flushed record.
- Streamed `inspect score` and streamed and chunked conversion visiting every
  stored record rather than those their own enumeration names.
- Non-streaming `inspect score` writing an `.eval` file under a `.json` name
  when its input is `.eval`.
