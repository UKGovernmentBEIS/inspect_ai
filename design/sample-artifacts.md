# Sample Artifacts

## Overview

A sample artifact is a named piece of binary data that code running in a
sample stores with that sample's record in an `.eval` log: a git bundle, a
model checkpoint, a large file the agent produced. While the sample runs, the
code writes, replaces or deletes its artifacts through a sample-scoped handle,
`sample_artifacts()`. Inspect stages them outside the log: beside the log file
for a local log, on the writing machine for a remote one. When the sample's
record is written to the log, its artifacts are written into the `.eval` zip
with it, as members of their own outside the sample's JSON. The record carries
only a small listing (name, size, SHA-256), so reading samples, listing logs
and opening the viewer never load artifact content, and reading a remote log
never downloads it.

After the run the content is read back by name from a sample read from the
log, `sample_artifacts(sample).read(name)`, and while a log is re-scored a
scorer reads the scored sample's artifacts through the same handle. The
eval's own log writes, `write_eval_log` (and so `inspect score` writing back),
retry attempts, exclusion and shard merge keep, copy or drop a record's
artifacts with the record. Crash recovery cannot recover the artifacts of a
sample that had not reached the log, so it marks such a sample invalidated,
and a retry runs it again. Log conversion refuses a log that has artifacts.
`.json` logs cannot hold artifacts, and writing one in a run that logs as
`.json` raises an error the caller can catch. The viewer and `inspect log
artifacts` list a sample's artifacts without showing their content, and the
docs steer users who store large data in sample metadata to artifacts instead.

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
final write whichever way the swarm ends. They record the save's outcome
(`saved`, `unsupported` for a `.json` log, or `error`) in their final event,
and a failure to save does not fail the sample. They read the repository back
through `swarm_diff()` from an `EvalSample` read from the log, or from the
scored sample while a log is re-scored; `swarm_diff()` raises `ValueError`
when no saved history is available (during the sample's own run, a `.json`
log, a failed save). Both designs wait on this one.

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
- Artifacts are stored in the `.eval` zip outside the sample's JSON; sample
  reads, log listings and the viewer never read their content, and full reads
  of a remote log never download it.
- A record and its artifacts are kept, copied or dropped together by the paths
  the eval and its known consumer use: the eval's own writes, `write_eval_log`
  and `inspect score` write-back, retry attempts, exclusion, shard merge.
- Every other path that would separate them refuses or marks the loss: crash
  recovery invalidates a reconstructed sample that had artifacts; conversion
  refuses a log that has them.
- An artifact-specific save failure reaches the code that saved, at the call,
  without failing the sample.
- Clear, catchable refusal where artifacts cannot be kept: `.json` logs, runs
  that do not log samples.
- A listing of artifacts in the viewer and on the command line.
- Guidance away from large metadata.

Non-goals:

- Fast or incremental updates while the sample runs. A write replaces the
  whole artifact; a large artifact written repeatedly is copied each time.
- Reading artifact content while its sample is still running, by the sample
  itself or by any other process.
- Showing or downloading artifact content in the viewer or the CLI.
- Streaming reads, partial reads, or reading into a file without holding the
  content in memory.
- Artifacts in `.json` logs, and converting logs that have artifacts.
- Keeping artifacts across a checkpoint resume (decision: Ransom, 2026-12-14).
- Keeping the artifacts of samples that crash recovery reconstructs.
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

A sample's `invalidation` (`ProvenanceData`: author, reason, metadata) marks it
invalidated; a retry reuses only a logged sample that completed without error
and is not invalidated (`is_reusable_sample()` in
`src/inspect_ai/_eval/task/log.py`; [Checkpointing](../docs/checkpointing.qmd)).

### Who would use it

In this repo and the satellite checkouts, the only planned use of per-sample
binary data is inspect_swarm's saved git repository, described in its two
designs above: one artifact per sample, written once near the end of the
sample from the host process (not from inside a sandbox), from a file the
swarm creates on the host (a bundle or similar), read back with `git` after
the run. Neither swarm design uses checkpoints, log conversion or crash
recovery with this data, and inspect_swarm refuses checkpointing today.
Nothing in inspect_ai, inspect_evals, inspect_scout or inspect_flow writes
binary data per sample today. The design therefore supports content given as
bytes or as a local file path, any number of artifacts per sample up to a
fixed cap, and whole-artifact reads; everything else (streams, sandbox paths,
partial reads) is refused by the signatures.

### The `.eval` writer

An `.eval` log is a zip. During a run, `ZipLogFile`
(`src/inspect_ai/log/_recorders/eval.py`) builds it in a local temporary file
opened in append mode, and each flush copies that file to the destination:
an atomic local write, a whole upload for most remote filesystems, or, on S3,
a composed upload that copies the already-uploaded prefix server-side and
uploads only the new bytes (`design/s3-incremental-log-flush.md`). The S3
whole upload uses 8 MiB parts, and S3 allows 10,000 parts per upload.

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
into the temp zip at a later flush (`buffer_sample`, `write_buffered_samples`);
the sample's attempt may end before that. The streaming path writes the
sample member at once. If writing a member fails, the writer removes it from
the central directory but leaves its bytes in the temp file, so the next flush
copies them as unreferenced bytes. Several operations keep or drop members by
sample: `seed_from_prior_log()` for a retry (copying the prior log, or, for a
restricted seed, rebuilding it with only the kept sample members through
`compact_zip`, `design/retry-seeded-attempt-log.md`), `prune_samples()`, a
re-run's superseding member, and `compact()` at a successful finish.
Shard merge (`log/_shards/_write.py`) and crash recovery
(`log/_recover/_write.py`) copy sample members raw through `RawMemberWriter`,
which trusts the size and CRC it is given.

### How records are written and read

The sample runner (`src/inspect_ai/_eval/task/run.py`) builds the sample's
`EvalSample` after scoring and logs it through `TaskLogger.complete_sample()`
or `complete_sample_streaming()`, which call the recorder and, when a sample
buffer database exists, record the sample's summary there. A failed attempt
that `retry_on_error` retries logs no record. With `log_samples=False` no
sample record is written.

Writing a whole `EvalLog` to an `.eval` file (`write_eval_log`) runs the same
recorder per sample. `exclude_samples()` and `zero_samples()`
(`src/inspect_ai/log/_disposition.py`) edit a log in memory, which the caller
then writes with `write_eval_log`. Header-only writes (tag and metadata edits)
keep every other member; on remote logs they, and conditional S3 writes, hold
the whole log in memory (`_write_log_s3`,
`_rewrite_eval_zip_with_new_header`).

`EvalRecorder.read_log` downloads a whole remote log before parsing it, even
for one sample's data; header, summary and single-sample reads read selected
members by range through `AsyncZipReader`, unpinned across members.
`read_eval_log` also accepts a caller-owned byte stream, and the result then
has no location.

Re-scoring (`inspect score`, `src/inspect_ai/_cli/score.py`) reads samples
from the source log and either streams them into a recorder for the output
file or scores the whole log and writes it; the output may be the source file
itself. `score_async()` (`src/inspect_ai/_eval/score.py`) builds a `TaskState`
from each `EvalSample` and runs the scorers.

### Crash recovery

`inspect log recover` (`src/inspect_ai/log/_recover/`) builds a new log from a
crashed one: it copies the flushed sample members and reconstructs samples that
had completed but not reached the zip, and samples in flight, from the sample
buffer (the SQLite database or the shared filestore). A reconstructed completed
sample can carry its scores and events and be reused by a later retry.

### Staging precedent

The shared sample buffer filestore lives beside the log, under
`<log dir>/.buffer/<log stem>` (`sample_buffer_filestore_dir`), opened without
following symlinks below the log directory. The sample buffer database lives in
Inspect's local data directory, keyed by log location and process id; a later
process removes databases more than three days old whose process is gone
(`cleanup_sample_buffer_databases`, which finds them by their file names).
With `log_realtime=False` no database is created. The database's directories
and files get default modes (0755 and 0644 under umask 022).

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
`EvalSampleSummary` gains `artifact_count: int | None = None`, so recovery can
tell from a summary that a sample had artifacts. `SampleArtifact` is exported
from `inspect_ai.log`.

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

    async def delete(self, name: str) -> None: ...


class ArtifactsUnsupportedError(RuntimeError):
    """The current run's log cannot hold sample artifacts."""
```

`sample_artifacts()` with no argument returns the handle of the sample whose
context the caller runs in: a sample being run (its solvers, agents, tools,
scorers and cleanup) or a sample being re-scored. Called outside any sample it
raises `RuntimeError` (unlike `store()`, which returns a default store there,
since a handle that silently stored nowhere would lose data). With an
`EvalSample` it returns a read-only handle on that sample's stored artifacts.

| Context | `list()` | `read()` | `write()` / `delete()` |
| --- | --- | --- | --- |
| Sample running, `.eval` log with samples | current staged set | `ValueError` | allowed |
| Sample running, `.json` log or `log_samples=False` | empty | `ValueError` | `ArtifactsUnsupportedError` |
| Sample being re-scored, read from an `.eval` log | stored listing | stored content | `RuntimeError` |
| `sample_artifacts(sample)`, sample with a source | stored listing | stored content | `RuntimeError` |
| Re-scored, or `sample_artifacts(sample)`, sample without a source | stored listing | `ValueError` | `RuntimeError` |

`read()` raises `ValueError` whenever there is no stored content to read (a
running sample, a sample without a source), whatever the name, and `KeyError`
when the listing has no such name. Stored content is verified against the
listing's size and SHA-256; a mismatch or a listed member missing from the
source raises `ValueError` naming the log, sample and artifact. `swarm_diff()`'s
contract maps onto this: its own `ValueError` cases are the first rule, and a
failed save leaves no listing entry, which `KeyError` reports.

`write()` stores `data` under `name`, replacing any artifact of that name;
`bytes` are the content, and a path names a local file on the host whose
content is copied at the time of the call (a later change to the file has no
effect). A `str` is refused with `TypeError`, so text and paths are never
confused. `delete()` of a missing name raises `KeyError`.

**A write's outcome is final when it returns.** `write()` returns only after
the content is staged in the form it will have in the log: compressed with the
log's compression, with its size, CRC and digest computed. Every failure
specific to the artifact (an unreadable source file, a full staging disk, a
compression error) raises from `write()`, to the code that saved, and leaves
the artifact as it was; the sample goes on. What remains when the record is
written is a raw copy of those prepared bytes into the log's temp zip, the
same kind of write as the record's own JSON; if it fails, writing the record
fails, as any recorder write failure does today, and that is a failure to
persist the log, not an artifact failure. (Cost: compression moves from record
time to write time, which repeated writes pay each time; update performance is
not a goal. Raw member copies with given size and CRC already exist for shard
merge.)

A write either completes or leaves the artifact as it was: a cancelled or
failed write, or a process killed during one, never leaves partial content
under the name. Writes and deletes from concurrent tasks in one sample are each
atomic; between two writes of one name, the one that completes last wins.

A sample's artifacts are the ones present when its record is built. A write
after that point (a background task that outlives the sample) raises
`RuntimeError`. A writer that must save on every exit, as the swarm does after
its final write, writes in a cleanup path the sample waits for (a `finally`
under a shielded cancel scope), which runs before the record is built.

A `.json` run raises at the first `write()`, not at the end of the sample, so
a caller can record that artifacts are unsupported, as the swarm's `git_final`
and `fs_final` do, and carry on.

The read surface is async only, like the sandbox and log APIs used from
running code. inspect_swarm's `swarm_diff()` is declared synchronous; this
design asks for it to become async (Open question 1).

### Names and limits

- A name is 1 to 128 characters from `A-Z a-z 0-9 . _ -`, starting with a
  letter or digit. Other names raise `ValueError` at `write()`. Names appear
  only in the listing: never in a member path or a staging file name.
- At most 1,000 artifacts per sample, which bounds the listing in the sample's
  JSON. The 1,001st `write()` of a new name raises `ValueError`.
- Inspect imposes no size limit. Members are written with ZIP64, so an artifact
  can exceed 4 GiB. The limits are the staging disk, the temp zip's disk, and
  the log's transport: an S3 whole upload of 8 MiB parts caps a log at about
  78 GiB compressed, and a composed upload shares that part budget with the
  copied prefix. The cost of large artifacts on flushes and edits is under
  Compatibility.

### Staging while the sample runs

While a sample runs, each artifact is a prepared file in a staging directory
outside the log:

- **Local logs** (plain paths and `file://`): beside the log file, under
  `<log dir>/.artifacts/<log stem>/`, opened without following symlinks below
  the log directory, as the shared buffer's `.buffer/` is (decision: Ransom,
  2026-12-14).
- **Remote logs**: on the writing host, under Inspect's local data directory,
  keyed by log location (decision: Ransom, 2026-12-14).

Within that root, each writing process has a directory recording its host name
and process id, and each sample attempt has a directory of its own inside it.
Staged files are named by content digest, not by artifact name; the mapping
from names to staged files is held by the sample's handle in memory. Staging is
never visible in the log, the sample buffer, the viewer's log listing, or the
control channel.

Staging is **owner-private**: every staging directory is created with mode
0700 and every file with 0600, at creation, whatever the umask, through
cleanup. On Windows the files inherit the directory's access control list.

Staging is removed:

- **On attempt end** without a hand-over (below): an attempt that ends without
  a record being logged (a failed attempt that `retry_on_error` retries, or
  any other end that writes no record) loses its staged artifacts.
- **By the recorder**, for a handed-over set, once the set's record unit is in
  the temp zip, or when the queued record is superseded or discarded before
  that.
- **When the log is finished or discarded**: the process's directory for that
  log.
- **When abandoned** (the process died): collected when any Inspect process on
  the same host starts writing a log under the same staging root (the same log
  directory, or the local data directory for remote logs), and by `inspect log
  recover` for the log it recovers. Collection reads the owner record, not the
  sample buffer database, so it works when no database was ever created
  (`log_realtime=False`). It removes a process directory only when its owner is
  on this host, is not running, and the directory is older than the buffer
  databases' stale age, so a live process in another pid namespace is never
  mistaken for a dead one. Staging left by a process on another host is
  collected by a later process on that host, or removed by hand.

An attempt always starts with no artifacts: a `retry_on_error` retry, a
requeued sample's re-run, a re-run in a retry attempt, and a sample resumed
from a checkpoint each start with none. Checkpoints do not capture staged
artifacts (decision: Ransom, 2026-12-14), and the checkpointing docs say so.

### Into the log when the record is written

When a sample's record is logged to an `.eval` log, its listing is set from the
staged set and the set is **handed over to the recorder**: the attempt's
staging directory moves (a rename within the staging root) to the recorder,
and the attempt's end no longer removes it. From then on the recorder owns the
bytes until it releases them as above. This happens on every path that logs a
record, from memory or streaming, for a successful sample or an errored one,
so a sample that fails still keeps what it saved (the swarm saves "whichever
way the swarm ends").

The recorder writes a **record unit** into the temp zip: the record's new
artifact members, its sample member, and its summary entry. A unit commits
whole or not at all. Before the unit the writer notes the temp zip's central
directory and end offset; if any part fails, both are restored and the temp
file is truncated to that offset, so no byte of a failed unit reaches a later
flush, and the prior complete version of the log stays as it was.
Cancellation during the unit is deferred until it commits or rolls back, as
for the sample member today. The unit is written when the record is: at once
on the streaming and write-through paths, at the flush for a queued record.
The raw copy runs off the event loop; other samples keep running meanwhile.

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
  sample (seeding, pruning, superseding, compaction, shard merge, exclusion)
  uses that rule.
- The user's name appears only in the listing, never in a member path.
- Naming by digest makes a record's members unambiguous under the format's
  last-entry-wins rule: a re-run that writes different content under the same
  artifact name produces a different member. Two artifacts of one sample with
  equal content share one member.

The members a record owns are exactly those its listing names under its key.
Any other member under `artifacts/` is dead: readers never serve it, and the
writer removes it from the central directory whenever it writes, supersedes or
prunes the record that left it behind, so compaction reclaims its bytes.

### Paths that keep, copy or drop a record

**A sample record in an `.eval` log and the members its listing names are one
unit on these paths:** the eval's own writes, `write_eval_log` and `inspect
score` write-back, retry attempts, exclusion, and shard merge. Wherever one of
them writes a record, its listed members are in the same log at the listed
sizes; wherever it drops or supersedes a record, the members only that record
named leave the central directory; where it must not let excluded sample bodies
reach the destination (a restricted retry seed), their artifacts do not reach
it either.

**Inherited members are checked, not trusted.** A member a writer keeps or
copies rather than writes from staging (already in the destination's temp zip,
in a prior attempt's log, in the record's source, in a shard) is accepted only
if it is present under the record's key, named by the listed digest, with the
listed uncompressed size in its zip entry. Content is not decompressed and
hashed on copy; the digest is checked when the content is read, and `read()`
never returns bytes that fail it. So a published listing always names present
members of the listed size, and content corruption is detected at read.

- **The eval's own writes.** Each logged record carries its staged set (above).
  A re-run of a sample (requeue, a seeded sample run again) supersedes the
  prior record and its members, even if the re-run writes none.
- **`write_eval_log` and re-scoring output** (the recorder's `log_sample` and
  `log_sample_streaming` on any whole-log write): each listed member already
  present in the destination's temp zip is kept; any other is copied raw from
  the record's source, streamed in bounded chunks. A record with a non-empty
  listing and no source, or whose source fails the inherited-member check,
  raises `ValueError` naming the sample and artifact, and nothing is written
  for that sample. Writing to the file the sample was read from (`inspect
  score` over its input) reads from the source before the destination is
  replaced.
- **Retry attempts** (`eval_retry`, eval-set passes, in-process task
  retries): a seeded attempt keeps each reused record's members; a restricted
  seed drops excluded samples' members as it drops their bodies, before any
  destination write. A prior log in another format or held in memory is
  re-logged sample by sample and follows the previous rule.
- **Exclude and zero**: `exclude_samples()` and `zero_samples()` keep each
  remaining sample's source, so `write_eval_log` carries the remaining records'
  artifacts and leaves out the excluded ones'.
- **Shard merge** (`inspect log merge-shards`): copies each merged record's
  members with its sample member, by the record's key.
- **Header-only writes** keep every member.

Other paths refuse or mark the loss:

- **Crash recovery** (`inspect log recover`): a flushed record is copied with
  its members, by its key. A sample that recovery reconstructs from the sample
  buffer has no members to copy, since its handed-over staging belonged to the
  dead process. When its summary's `artifact_count` is non-zero, recovery
  drops its listing and sets its `invalidation` (author `inspect log recover`,
  reason "sample artifacts lost in crash recovery", the lost names in its
  metadata), so the loss is visible and a retry runs the sample again.
- **Conversion** (`inspect log convert`, streamed or whole, to any format, and
  `inspect log convert-chunked`): refuses with `ValueError` before opening any
  output when the source's central directory has an `artifacts/` member, so an
  existing destination is untouched.
- **`write_eval_log` to a `.json` path**: refuses with `ValueError` naming the
  first sample with a non-empty listing, before opening the output. A user who
  wants the `.json` without the artifacts sets `sample.artifacts = None` first.

### Reading after the run

`sample_artifacts(sample).read(name)` reads one artifact of a sample read from
an `.eval` log (`read_eval_log`, `read_eval_log_sample`, `read_eval_log_samples`,
or the samples of the `EvalLog` that `eval()` returns): it reads only that
member from the sample's source, pinned on S3 to the version the sample was
read from, so a replaced log raises `ValueError` rather than serving another
version's bytes. Inside a running eval, the `EvalSample` handed to hooks and
scanners has not been written to the destination yet and has no source.

**Full reads of a remote `.eval` log never download artifact members.** A full
read first reads the central directory; when it lists `artifacts/` members, the
read fetches the other members by range, adjacent members coalesced, instead of
downloading the whole file; on S3 every range is pinned to the ETag of the
central directory it parsed, and other remote filesystems read unpinned, as
single-sample reads do today. A log without artifact members keeps today's
single download, after one ranged read of its central directory.

### Re-scoring

While `score_async()` (and so `inspect score`) scores a sample, the
no-argument `sample_artifacts()` handle is bound to the `EvalSample` being
scored: `list()` and `read()` serve its stored artifacts from its source, and
`write()` and `delete()` raise `RuntimeError`. A scorer that re-scores a
sample therefore reads its artifacts without needing the `EvalSample`; in the
sample's own run the same call raises `ValueError`, which is `swarm_diff()`'s
contract. The re-scored record keeps its listing, and the output log carries
its artifacts by the write-back rule, whether the output is a new file or the
input. Streamed scoring reads only sample members; writing the output copies
each artifact member once.

### Older Inspect versions

An older Inspect reading a newer log ignores the listing (the sample model
ignores unknown fields) and the members (it enumerates only `samples/`,
`_journal/` and the known top-level members). Writing such a log with an older
Inspect loses artifacts:

- a whole rewrite through its recorder (re-scoring, `write_eval_log`) drops the
  listing and the members;
- a retry it seeds by copying the prior log keeps every `artifacts/` member,
  excluded samples' included;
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
and nothing is staged. A sample read from a `.json` log has no source, so a
listing written there by hand reads as a listing whose `read()` raises
`ValueError`, and writing it to an `.eval` log raises by the write-back rule.

### Viewer and command line

- **Viewer.** The sample view lists the sample's artifacts (name and size)
  with the sample's other details. It does not read or offer their content.
  The viewer reads the listing from the sample JSON it already loads, so the
  generated TypeScript types gain the new fields and nothing else.
- **`inspect log artifacts LOG_FILE`** lists every sample's artifacts (sample
  id, epoch, name, size, SHA-256) from the samples' listings, without reading
  content; `--id` and `--epoch` narrow it to one sample, and `--json` prints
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
   headers or listings never reads an artifact member, and a full read of a
   remote log never downloads one.
2. On the paths listed above, a record and the members its listing names are
   one unit: a published listing names present members of the listed sizes,
   and a record unit commits whole or not at all.
3. Where a path cannot keep a record's artifacts, it refuses before writing
   output (conversion, `.json` writes) or invalidates the record (crash
   recovery); it never publishes a reusable record whose artifacts it lost.
4. A record's artifacts are the ones present when the record is built; a
   staged artifact never reaches the log without the record it belongs to.
5. Every artifact-specific failure raises from `write()`; once `write()`
   returns, only a failure to write the log itself can stop the artifact
   reaching it.
6. A write is atomic. Staged data is owner-private and never outlives its
   attempt, its handed-over record, its log, or (through collection on its
   host) a dead process.
7. Where artifacts cannot be kept, the API says so with a typed error at the
   first write, never by silently dropping data.
8. Content read back is verified against the listing's size and SHA-256.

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

**Stage remote logs' artifacts under the remote log directory.** It would
survive the loss of the writing machine. Every write would be an upload and
every completion a download back into the local temp zip, crashed runs would
leave remote objects to collect, and recovery still could not tie them to a
record. Ransom chose the writing host (2026-12-14).

**Stage local logs' artifacts in Inspect's data directory, beside the sample
buffer database.** An eval writing to a large mounted volume would fill the
home volume first, and Ransom's instruction places staging beside the log.

**Compress at record time instead of at `write()`.** Cheaper for repeated
writes of one name, but an artifact-specific failure would then surface after
the producer had recorded its outcome, when the only place left to report it
is the record write, which would fail the sample or lose the record.

**Keep artifacts through crash recovery.** Recovery would need the dead
process's staging, which exists only for local logs, on the host that ran the
sample, and only until collection. Invalidating the sample is simple and
always correct; the cost is re-running a crashed sample that had saved
artifacts.

**Carry artifacts through conversion.** `.json` cannot hold them, and the
streamed and chunked converters would each need artifact member handling and
deferred publication; nobody converts these logs yet.

**Capture staged artifacts in checkpoints.** A resumed sample would keep what
it saved before its checkpoint. It would add artifacts to the host context,
bounded by the 8 GiB restore limit, and nothing uses it: inspect_swarm refuses
checkpointing (decision: Ransom, 2026-12-14).

**A post-run log reading function** (`read_eval_log_sample_artifact`). A
second path to the same read; `sample_artifacts(sample).read()` is the one
read path (decision: Ransom, 2026-12-14).

**Read staged content while the sample runs, and `inspect log artifacts
--extract`.** No known writer reads its own staged artifact, and extraction
adds output handling for content the read API already returns.

**Name members by the artifact's name** (`artifacts/{key}/{name}`). A re-run
with different content under the same name would rely on last-entry-wins, and
user text would reach zip paths. Digest names avoid both.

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
  `EvalSampleSummary.artifact_count`; the change lands in the ts-mono submodule
  with the viewer listing.
- **Public API.** New: `sample_artifacts`, `SampleArtifacts`,
  `ArtifactsUnsupportedError` in `inspect_ai.util`; `SampleArtifact` in
  `inspect_ai.log`; the `inspect log artifacts` command. Changed behaviour:
  writing a sample with artifacts to `.json`, and converting a log that has
  artifacts, raise instead of writing; recovery invalidates a reconstructed
  sample that had artifacts.
- **Remote reads.** A full read of a remote `.eval` log makes one extra ranged
  request for its central directory; a log with artifacts is read by range
  instead of downloaded whole.
- **Cost of large artifacts.** Once an artifact is in the temp zip, each later
  flush of the log carries it: a local log's flush copies the whole temp file,
  most remote filesystems upload the whole log, and S3 uploads only bytes
  added since the last flush. Raising `log_buffer` lowers the flush count.
  Header-only edits of a remote log (viewer tag and metadata edits) and
  conditional S3 writes hold the whole log in memory today, so a remote log
  with artifacts must fit in memory for them.
- **Downstream.** inspect_swarm's saved-hub and saved-history steps use the new
  API, raise their `inspect-ai` floor to the release that has it, and make
  `swarm_diff()` async (Open question 1). Data frames, Scout and the viewer's
  sample list are unchanged.

## Security

- **Content** comes from code in the sample, which may write model output or
  sandbox output into an artifact. Inspect never parses, decompresses as an
  archive, or executes it; it copies bytes and computes a digest. The viewer
  does not render it, and no command writes it to a file.
- **Names** come from the same code. The name rule keeps them to a safe
  character set, and names never form member paths or staging file names.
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
- **Tamper evidence.** Tamper-evident logs protect a sample's events and the
  set of samples, not other sample fields ([What Is Not
  Protected](../docs/tamper-evident-logs.qmd#what-is-not-protected)), so they
  protect neither the listing nor the content. The digest detects corruption,
  not a coordinated edit of a member and its listing.
- **Staging** is owner-private from creation through cleanup, whatever the
  umask, so another local account cannot read staged content even under a
  shared log directory or data directory. Local logs' staging is opened
  without following symlinks below the log directory, so a link planted there
  cannot redirect it. A failed record unit is truncated out of the temp zip,
  so its bytes never reach the destination.
- **Size.** Nothing caps artifact size; a sample can fill the staging disk or
  the log's storage, as it can today with metadata.

## Test environment

No new CI job or secret. Remote-log behaviour (selective reads, pinning,
write-back copies) is tested against the existing `mock_s3` fixture (moto, no
network). No model provider or Docker test is needed.

## Implementation plan

1. **Format and reading.** `SampleArtifact`, `EvalSample.artifacts`,
   `EvalSampleSummary.artifact_count`, the member layout and key encoding, a
   sample's source on read, read-only `sample_artifacts(sample)` with digest
   verification, selective full reads of remote logs; regenerate the JSON
   schema and TypeScript types. Files: `src/inspect_ai/log/_log.py`,
   `src/inspect_ai/log/_recorders/eval.py`, `src/inspect_ai/log/_file.py`,
   `src/inspect_ai/log/__init__.py`, `src/inspect_ai/util/_artifacts.py`,
   `src/inspect_ai/util/__init__.py`, the ts-mono submodule (types only),
   tests under `tests/log/`.
2. **Writing in a sample.** Staging (location, privacy, collection), `write`,
   `delete` and `list` in a running sample, `ArtifactsUnsupportedError`,
   hand-over to the recorder, the record unit with its rollback, superseding,
   pruning, seeded retries and compaction by exact key. Files:
   `src/inspect_ai/util/_artifacts.py`, `src/inspect_ai/_eval/task/run.py`,
   `src/inspect_ai/_eval/task/log.py`, `src/inspect_ai/log/_recorders/eval.py`,
   `src/inspect_ai/log/_recorders/recorder.py`, `src/inspect_ai/_util/zipfile.py`,
   tests in `tests/log/` and `tests/test_eval.py`.
3. **Carrying records.** Write-back copies with the inherited-member check
   (`write_eval_log`, re-scoring output), binding `sample_artifacts()` while
   re-scoring, exclude and zero keeping sources, shard merge, recovery (copying
   flushed records' members, invalidating reconstructed samples), and the
   refusals in conversion and `.json` writes. Files:
   `src/inspect_ai/log/_recorders/eval.py`, `src/inspect_ai/_eval/score.py`,
   `src/inspect_ai/_cli/score.py`, `src/inspect_ai/log/_disposition.py`,
   `src/inspect_ai/log/_shards/`, `src/inspect_ai/log/_recover/`,
   `src/inspect_ai/log/_convert.py`,
   `src/inspect_ai/log/_recorders/chunked/convert.py`,
   `src/inspect_ai/log/_recorders/json.py`, tests.
4. **Surfaces and guidance.** `inspect log artifacts`, the viewer listing
   (ts-mono, landed with the land-ts-mono procedure), docs
   (`docs/eval-logs.qmd`, the metadata and store sections, the checkpointing
   note, the older-version boundary), and the large metadata/store warning.
   Files: `src/inspect_ai/_cli/log.py`, ts-mono, `docs/`,
   `src/inspect_ai/_eval/task/log.py`.

Steps 1 to 3 are what inspect_swarm needs; step 4 can follow.

## Open questions

1. **Should inspect_swarm's `swarm_diff()` become async so it can read the
   saved repository?**

   What I found: the swarm filesystem design declares `swarm_diff(source:
   TaskState | EvalSample) -> bytes | None` synchronous, and its step 4 is not
   built. A re-scored `TaskState` carries no log; the bound `sample_artifacts()`
   handle reaches the artifact, and its `read()` is async. Inspect's sync log
   readers (`read_eval_log`) re-enter a running asyncio loop through
   `nest_asyncio` and refuse under trio.

   Options:
   - (a) Make `swarm_diff()` async in the swarm design (a companion edit there).
     One read surface; a scorer awaits it without blocking other samples.
   - (b) Add a sync `read_sync()` to `SampleArtifacts`, like `read_eval_log`.
     `swarm_diff()` stays as declared; a sync read inside a scorer blocks the
     event loop for the whole transfer and fails under trio.

   Recommendation: (a).

   Confidence: low, because you may prefer to keep the swarm's declared API
   unchanged and accept (b)'s blocking read.

## Not this design

- Capturing staged artifacts in checkpoints, so a resumed sample keeps what it
  saved before its checkpoint (decision: Ransom, 2026-12-14).
- Recovering the artifacts of samples that crash recovery reconstructs.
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
