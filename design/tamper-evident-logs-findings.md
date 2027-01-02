# Tamper-evident logs: design and findings

This note describes the tamper-evident logs prototype on branch
`epatey/tamper-evident-logs-prototype`: what the store and the checker do,
what they guarantee, why the design is as it is, and where it stops. The
user docs are `docs/tamper-evident-logs.qmd`. The feature is experimental.

The tests run against a local S3 emulator (moto server, in a subprocess with
IAM enforcement on). Real S3 behavior that moto cannot show is marked as
such below.

## Summary

An eval writes each sample's events to a tamper-evident store while it runs. The
store is an S3 bucket in a separate account where the eval host can add
objects but cannot read, change or delete them. The `.eval` file is then a
copy, and `inspect log tamper-check` compares the copy with the store.

The plan asked four questions. The answers, with the runs that back them,
are in [Probe results](#probe-results).

| Question | Answer |
| --- | --- |
| 1. No legitimate event version is written after a boundary stored the event complete | False for bridged host tools that a scaffold calls one at a time, and for a sentinel `human()` decision at a bridged host tool. Both are refused with the store (see [Supported setups](#supported-setups)). True for every other path that was run. |
| 2. Every buffered event has a uuid | True. |
| 3. A sample rebuilt from buffer rows matches the sample logged from memory | True, when no code other than the store logs a warning from a worker thread during the sample. |
| 4. Time per boundary write | Against local moto: median 4.5 ms with 1 sample, 34 ms with 10 samples at once. Real S3 is not measured. |

## The store

All keys are under the store prefix:

```
<eval-id>/start
<eval-id>/closing
<eval-id>/<sample-id>.<epoch>/<attempt>/<seq>
<eval-id>/<sample-id>.<epoch>/<attempt>/checkpoint-<n>
<eval-id>/<sample-id>.<epoch>/<attempt>/resume
<eval-id>/<sample-id>.<epoch>/<attempt>/closing
rescores/<eval-id>/<rescore-id>/start
rescores/<eval-id>/<rescore-id>/<sample-id>.<epoch>
rescores/<eval-id>/<rescore-id>/closing
```

The records are JSON models in `src/inspect_ai/log/_tamper_evident/_records.py`.
Each record holds the eval's nonce, a secret that the eval makes at start and
keeps only in memory, and `version`, the store format version that wrote it
(`STORE_VERSION`, now 2: version 2 added the checkpoint and resume records,
and every record a version 2 host writes says 2).

Compatibility: the checker reads every store format version from 1 to its
own `STORE_VERSION`, record by record, so one store (and one rescore chain)
can hold records of several versions. A change to a record's format raises
`STORE_VERSION` and keeps the reading of the earlier versions. A record with
a later version is an `unreadable_record` finding (`NewerStoreVersionError`;
the message says to upgrade inspect_ai), since the checker cannot read it,
as with any record it cannot read or parse (see
[What the checker checks](#what-the-checker-checks)).
`test_store_version_1_has_no_findings` checks saved
version 1 records and their `.eval` file
(`tests/log/test_tamper_evident_store_v1/`) on every run.

- `StartRecord`: the eval id, the nonce, and `prior_eval_id` (the eval that a
  retry copied samples from).
- `SampleRecord`: one attempt's sample buffer rows since its previous record
  (events, attachments, message and call pools), with its sequence number.
- `SampleClosingRecord`: the number of sample records the attempt wrote, and
  the sample's scores. Checkpoint and resume records are not counted.
- `CheckpointRecord` (`checkpoint-<n>`, `n` = 1, 2, ... in the attempt):
  written before a checkpoint commit, with the checkpoint id, the SHA-256
  of the checkpoint file's bytes (`digest`) and the host snapshot id. The
  file names the host restic snapshot and each sandbox's restic snapshot
  or archive SHA-256, and restic checks that a snapshot hashes to its id,
  so the digest covers the whole checkpoint.
- `ResumeRecord` (`resume`): the checkpoint id and digest that a resume
  selected, written before anything is restored. It does not show that the
  restore succeeded.
- `EvalClosingRecord`: the eval's status, stats and results, every sample
  attempt the eval started (`samples`), and `logged`, the
  `<sample-id>.<epoch>` of each sample in its `.eval` file when the eval
  finished.
- `RescoreStartRecord`, `RescoreSampleRecord` and `RescoreClosingRecord`: see
  [How a rescore writes](#how-a-rescore-writes).

A sample id in a key is URL-encoded with `quote(safe="")`, so a `/` in the id
cannot add a key level. The epoch is the digits after the last `.`, so a `.`
in the id needs no encoding.

## How an eval writes

The eval writes to the store when it gets `tamper_evident_store` (`eval()`,
`eval_set()`, `eval_retry()`) or `--tamper-evident-store` (`inspect eval`,
`eval-set`, `eval-retry`). Without the option, it writes nothing to the
store.

### Supported setups

`check_supported()` (`log/_tamper_evident/_supported.py`) holds the settings
that the store depends on, each with the values it supports, and refuses any
other value with one `PrerequisiteError` that names each setting and links
the docs table. It runs at five points, each with the settings known there:

- Eval start, in `_eval_async_inner`, before any sample runs or any store
  write: `log_format` (`.eval` only), `log_samples` and `log_realtime` (the
  records come from the sample buffer), `sentinel` and `sentinel_proxy`.
- Each task, when `RunQueue.add` configures it (`configure_task` in
  `_eval/run.py`), before it runs or writes to the store: its own
  `sentinel`. Every task enters the run
  there: the seed tasks, a task held from a run-start hook, and a task
  that `enqueue_task()` or a `TaskSource` adds. A refusal raises at the
  call that added the task; what happens next depends on the caller's error
  handling. A task held from a run-start hook is configured when the run
  opens, so its refusal stops the eval. A refusal at an `enqueue_task()` in
  a later hook (`on_task_end`, for example) is logged as a hook error, and
  the eval goes on.
- Rescore start (`score_async`, and the output file in `inspect score`): the
  input and output must be `.eval` files.
- A `sandbox_agent_bridge()` start with `bridged_tools` and the store on.
- An `agent_bridge()` start with the store on (`in_process_bridge`). Its
  agent runs its own function tools in the Inspect process, outside
  `execute_tools()`, so no tool stage writes a boundary record.

The two bridge refusals raise inside a running sample, through
`SampleRecordWriter.check_supported()`. The writer keeps the refusal as it
keeps a failed write, so the eval stops with it: no retry, no score unless
the solver caught it, and `close()` raises it whatever `fail_on_error` and
`continue_on_fail` say (`test_bridge_refusal_stops_eval`).
`SampleRefusedError` is not used: it stops only the sample and counts toward
`fail_on_error`. A task retry (`task_retry_attempts`, or an `eval_set()`
retry, 10 by default) runs the eval again, and the bridge refuses it again.

The refused setups are the ones that an honest run cannot pass: a `.json` log
is not read by the checker, bridged host tools and the sentinel update events after a
boundary stored them (`late_event_version`), and an in-process agent's tool
calls have no boundary of their own.

Two supported setups get a weaker guarantee, and the check does not refuse
them. A tool or `sandbox().exec()` that solver code calls directly has no
boundary before it: the response that asked for it is stored at the next
model request or at the sample end. A `.json` copy of a store-run log that
`write_eval_log()` or `inspect log convert` writes, rescored with the store
or not, is not checked, and the `.eval` file still is.

### Checkpoints

A fire runs: capture, `SampleRecordWriter.checkpoint()` (the record,
awaited), commit (`write_checkpoint_file`), `CheckpointEvent`,
`SampleRecordWriter.committed()` (the boundary write that stores the
event). The checkpoint file is written from the bytes that were hashed
(`checkpoint_file_bytes`). A crash leaves at worst a record with no stored
event; a commit never lacks a record. `_fire` tolerates a failed fire, but
re-raises when the store writer has failed, so a failed or cancelled record
put stops the sample at once, as any failed write does (the puts are
shielded, `_put_kept`).

A resume reads the checkpoint file once (`scan_latest_committed`, which
returns the parsed checkpoint and the digest of the bytes read). That one
read gives the `ResumeRecord`, the scoring mode, the host restore (by the
full snapshot id; `restore_repo` refuses `latest` and prefixes), each
sandbox restore (a sandbox the file does not list is refused) and the
synthesized trailing `CheckpointEvent`, the resume validation and the
first span name. The orphan scan reads only the files with lower ids.
`hydrate()` writes the record before Phase 1. When the agent enters
`checkpointer()` again in the same attempt after a failed hydrate, the same
id and digest write no second record.

Same-process check: `CheckpointLineage`, on the `TaskLogger` and kept
across `reinit()`, holds what this logger wrote (confirmed by its
`committed()` call) and restored (confirmed), by sample. So
`retry_on_error`, task retries and `eval_set()` immediate retries check a
resume before they restore it. A sample the logger has neither written nor
restored has no lineage, and its first resume is recorded and not checked
(`eval_retry()`, a later `eval_set()` call). A failed check is kept as a
failed write (`SampleRecordWriter.resume()`): no retry, and the eval stops.
The refused checkpoint never enters the lineage, so each immediate retry
stops again.

`check_resume` (`log/_tamper_evident/_lineage.py`) is the one rule, used by
the eval host and the checker: no entry with the restored id and digest is
`mismatch`; a confirmed entry after the last match is `rollback` (storage
that lost the file gives the same answer; no record tells the two apart),
also with an unreadable eval between them; otherwise an unreadable eval
after the last match is `unknown`.

### Start

`TaskLogger.log_start` calls `EvalRecordWriter.start` before any sample
starts. It writes the start record, then runs the store check
(`put_start_and_check`, which calls `S3Store.probe_append_only`):

1. The same put again must get 412.
2. A read and a delete of the record must get `AccessDenied`.
3. The Object Lock settings must be enabled, with default retention in
   COMPLIANCE mode.

If any step fails, the eval fails. The check finds setup mistakes. It is not
a security check, because a compromised host can report anything.

### Boundaries

A sample writes to the store at these points, and waits until S3 confirms
each write:

- Before each generate request, inside the `send()` that `Model._generate`
  defines, so a retry or a resend of the request also writes first
  (`model/_model.py`).
- Before each stage of tool calls (`model/_call_tools.py`).
- At sample end, after scoring (`_eval/task/run.py`): the last rows, then the
  sample closing record.

`SampleRecordWriter.write` reads the rows the sample inserted since its last
record, and takes the next sequence number, with no `await` between the two
steps. So numbers follow row order without a lock. It then puts the record,
and waits until every record numbered up to the last one taken is
confirmed. Sub-agents of one sample share the writer, so their puts overlap.
A boundary with no new rows puts nothing, but it still waits for the numbers
already taken, because a record in flight can hold rows that its own agent
recorded.

### Failures

A put uses `If-None-Match: *`. Botocore's standard retries try it up to 8
times (`S3_MAX_ATTEMPTS`) on a network error, throttling or a server error.
Any 412 fails the write, also a 412 after a retried put: the host cannot read
the store to tell its own lost put from a record that another writer added.
When botocore retried the put, the error message says that the record may be
the eval's own earlier put (`_put_error` reads
`ResponseMetadata.RetryAttempts`).

The failure policy has one rule for a sample's records and one exception:

- A failed write of a sample's records stops the eval, and the sample is not
  in the `.eval` file. The checker lists the sample as inconclusive. The
  writer keeps the failure: later boundaries raise it, and
  `SampleRecordWriter.close()` raises it at sample end and writes no closing
  record. The sample end runs `close()` before the sample is logged, and the
  error leaves the sample task, so the eval stops whatever `fail_on_error`
  and `score_on_error` say, also when a solver caught the error. The error
  handler in `_task_run_sample_attempt` gives an attempt whose writer failed
  no retry (`SampleRecordWriter.failed`), also when the solver raised
  another error in its place. Without this, a retry would end the attempt
  without `close()`. A sample whose solver caught the error and returned
  may be scored, but it is never logged. A
  bridged agent is the usual case: `sandbox_agent_bridge()` turns the store
  error into an error reply to the agent CLI.
- When a sample's closing put reaches S3 and its response is lost, the
  retried put gets a 412 and the write fails. The closing record exists and
  the sample is not logged, so the checker lists it as `not_logged` and
  inconclusive (`test_lost_reply_to_closing_put_is_not_logged`).
- The eval closing record is written after the `.eval` file is finished, so
  when its write cannot be confirmed, `TaskLogger.log_finish` logs a warning
  with the eval id and the error, and keeps the eval's status. The checker
  lists the eval as `stopped` and inconclusive if the record is absent,
  also after a retry of the eval closes. After
  a lost response (the put reached S3 and the retry got a 412), the record
  exists and the checker reports nothing.

A rescore's failed write raises from `score_async`, so the rescore stops
with no closing record and is listed as `stopped`, not `inconclusive`.

An event that the sample buffer cannot insert does not reach the store. The
transcript logs the error and the sample goes on, and the checker then
reports `event_mismatch`.

### Retry time

If every try of a put reaches the 60 s connect and read timeouts, a failing
write takes about 17 minutes, the waits between tries included. The user
docs give this bound ("Errors and Cancellation"). The figure is for
botocore 1.43.117 and changes with its retry behavior.

### Cancellation

`SampleRecordWriter._put` shields each put. Without the shield, a cancel
already pending when a put starts (another sample's error, the sample's
own time limit, or a sample interrupt) stops the put after its sequence
number was taken. The writer then keeps the cancel as a failed write and the
eval stops (`test_eval_retry_after_cancel_at_boundary_has_no_findings`,
`test_time_limit_at_boundary_has_no_findings`). A cancel can otherwise stop
a sample at any point, as without the store. A sample stopped before its
closing record is listed as `stopped`. A sample stopped after its closing
record and before it is logged is `not_logged`: the eval closing record does
not list it (`test_eval_retry_after_cancel_in_close_has_no_findings`). The
cost is that an eval stopped during an S3 outage waits while botocore
retries a put already started.

### End

The sample closing record is written after scoring and before the sample is
written to the `.eval` file, for every outcome except a retry of the
attempt. A sample that `sample_serialization_fallback` logs with its content
removed (content nested about 250 deep) has no events in the `.eval` file,
so it gives `event_mismatch`. Sample or score metadata about 251 deep or more
fails the closing record's write, and the eval stops with an error. Once
the sample is logged, `_task_run_sample_attempt` clears the
sample's writer (`init_sample_record_writer(None)`), so a model call in a
scanner or an `on_sample_end` hook adds no record after the closing record
(`test_model_call_in_sample_end_hook_has_no_findings`). `TaskLogger.log_finish`
writes the eval closing record after the `.eval` file is finished, so a
store outage still leaves a finished copy.

The eval closing record's `logged` list is the key of each sample in
`recorder.sample_summaries(eval)`, read under the flush lock after any prune.
So a pruned record, and an admission copy that failed or was cancelled
before its summary, are not listed.

## How a rescore writes

`inspect score` and `score()` take `--tamper-evident-store` and
`tamper_evident_store`. A rescore writes with the eval's nonce, which it
takes from the `INSPECT_TAMPER_EVIDENT_NONCE` environment variable, never
from a CLI option. It fails before it scores when the option is set and the
variable is not. `inspect log tamper-check --nonce <eval-id> --store ...` reads the
nonce from the eval's start record with one `get_object`, using the
checker's read access. So the rescorer needs only add rights, like the
eval host.

A rescore has its own id and writes:

- `start`: eval id, rescore id, nonce and action (`append` or `overwrite`),
  with the same store check as an eval's start record.
- One record per sample, written after the sample's scorers finish and
  before the sample is logged: its new scores, the events its scorers added
  (attachments resolved), and `built_on`, the sample's latest rescore before
  this one.
- `closing`: the new results.

Before its scorers run, the rescore adds an info event to each sample's new
scorers span (`source="tamper_evident_rescore"`, a `RescoreMarker`). The
marker names the eval id and the rescore id, and holds `chain_length`, the
number of rescores in the sample's chain including this one. The rescorer
takes the latest marker from its input (`latest_marker`, the one with the
longest chain) for the sample record's `built_on` and the new marker's
length.

A failed store write or scorer stops the rescore with the error, with no
closing record and the input `.eval` file unchanged; the checker lists it
as `stopped`. A new output file that `inspect score --stream` flushed
before the failure gets findings and must be deleted.

## What the checker checks

`inspect log tamper-check LOG_DIR --store s3://bucket/prefix` (or
`INSPECT_TAMPER_CHECK_STORE`) runs `tamper_check_store`. It takes the store location
from its own configuration, never from a `.eval` file. It exits non-zero on
any finding.

Store checks:

- `settings`: Object Lock in COMPLIANCE mode. The checker does not read
  the bucket policy: an overwrite that the policy should have refused is a
  second version, which `overwrite` reports.
- `overwrite`: a key with more than one version, or a delete marker. The
  checker reads the earliest version (S3 lists versions newest first).
- `missing_start`, `nonce`, `malformed_record` (a key the eval never
  writes; it is not read), `unlisted_attempt` (an attempt the eval closing
  record does not list), `record_count` (a closed attempt's records not
  numbered 1 to its count), and `late_event_version`.
- `unreadable_record`: a record that the checker cannot read or parse (an
  S3 refusal or server error, a body that is not JSON, a record of the
  wrong type or with no valid or a later `version`), or an attempt whose
  events cannot be rebuilt from its records. The finding names the key or
  the attempt, and the reason. The checker checks nothing else of that eval
  or rescore (its `.eval` file is not compared; a sample that names the
  rescore gets `missing_rescore`), and goes on with the other evals, so
  one record added with eval-host keys (for example in an archive storage
  class or under another KMS key) does not leave the other evals under the
  prefix unchecked. A readable start record's `prior_eval_id` and nonce
  are kept, so the eval's retries stay linked (`prior_without_file`,
  reused samples, settled samples) and its rescores are checked against
  the nonce. Its readable sample closing records with that nonce still
  settle stopped samples of earlier evals. A later retry's copy of a
  sample that the eval closed itself (it has a sample closing key) is
  `unstored_sample`, naming the eval.
  The docs' bucket policy has a statement (`DenyEncryptionHeaders`) that
  refuses a put naming SSE-S3, SSE-KMS or DSSE-KMS encryption, so each
  record gets the bucket's default encryption.

`.eval` checks, for every `.eval` file in the log directory with the eval's
id:

- `unstored_eval` and `missing_eval_file`.
- `unstored_sample`: a `.eval` sample with no closed attempt in the eval, or
  in the prior evals it copied from, or one that the eval closing record's
  `logged` list does not have. Also a `samples/*.json` zip member whose
  name is not `_sample_filename` of the id and epoch it parses to (or does
  not parse): a full read returns every `samples/*.json` member, and the
  checker reads samples by their canonical names.
  Also a sample member whose own `id` and `epoch` differ, as JSON, from
  the stored attempt's (the member is found by its name).
- `missing_sample`: a sample in the eval closing record's `logged` list
  that is not in the `.eval` file. A closed sample that is not in the
  `.eval` file and not in the list is `not_logged`, not a finding.
- `event_mismatch`: the sample's events against the records, after the
  rescores the sample names, with a unified diff of the first event that
  differs.
- `missing_rescore` and `rescore_mismatch`.

A sample summary with no sample member is `unstored_sample` or
`missing_sample`. The checker compares nothing else in the `.eval` file:
not the sample `scores` field, the summaries, or the eval's status, stats
and results. A finding on one of those fields would make its absence read
as a claim that the field is right, and the store does not protect them.

The checker parses each record with `json.loads` and then validates it:
pydantic's JSON parser stops at about 200 nested containers, fewer than the
writer serializes (about 250), so deep sample or score metadata in a closing
record would otherwise stop the checker.

The checker rebuilds a sample's events with the code that logs a sample
whose events were evicted: it inserts the stored rows into a new sample
buffer and reads them back with `open_sample_history` and
`materialize_streaming_sample`. It reads the `.eval` sample with attachments
resolved in full, and compares JSON text (`_same_json`), so NaN equals NaN
and `1` differs from `true`. It finds `.eval` samples by summary and by zip
member name, so a member added under a new name is reported, whether or
not the name is one the eval writes.

Checkpoint checks, for each `resume` record of a checked eval: the lineage
is the checkpoint records of the sample's earlier attempts in the eval and
of each eval along its prior-eval chain, oldest first (an eval whose records
are not checked stands as unknown). A record is confirmed only by a
`CheckpointEvent` with the same checkpoint and host snapshot ids in its own
attempt's stored events; a replayed or synthesized event in a later attempt
confirms nothing in it.

- `checkpoint_mismatch`: no record has the resumed id and digest.
- `checkpoint_rollback`: a confirmed record comes after the last match.
- `checkpoint_unrecorded`: a mismatch where the oldest eval of the chain
  names a prior eval that the store does not have (it ran without the
  store, or its id was changed in the prior log).
- An unknown result makes the sample inconclusive.

These lines are listed before the count and do not change the exit code:
`stopped`, `not_logged`, `inconclusive`, `prior_without_file`,
`rescored` and `original_results`. The last line gives one of three
results: no evidence of tampering; no evidence of tampering, but N samples
inconclusive; or evidence of tampering detected (exit 1).

## Guarantees

Every record under the prefix is checked, whether or not its attempt or
eval closed. Every sample in a `.eval` file must match a closed attempt of
its own eval or, if it has none, of the nearest earlier eval along the
prior-eval chain that closed it, after each rescore it names. The
comparison covers the sample's events only. Every sample in the eval
closing record's `logged` list must be in the `.eval` file. A closed sample
that is not in the `.eval` file and not in the list is `not_logged`.
When the eval has a closing record, every sample in the `.eval` file must be
in its `logged` list. The checker does not compare the sample summaries,
the sample `scores` field, or the eval's status, stats and results with the
closing records. An
attempt, eval or rescore with no closing record is listed as `stopped`, not
reported as a finding. A sample with a stopped attempt and no closed
attempt in its eval, or a `not_logged` sample, is listed as `inconclusive`,
unless a later eval whose prior-eval chain includes its eval closed it. An
eval with no closing record is inconclusive, also after a retry closes.

## Design decisions

1. **The store location is an eval option, and the log does not record it.**
   A retry needs the option again. The checker takes `--store`, never a
   value from a `.eval` file, so an editor of the file cannot point the
   checker at another store.
2. **One store prefix per log directory.** The checker reports every eval
   under its prefix that has no `.eval` file, so this scope needs no new
   option. The listing matches `prefix/`, so `evals` does not match `evalsx`
   (`test_prefix_per_log_dir_scopes_tamper_check`).
3. **A synchronous boto3 client in a worker thread**, from a new boto3
   session per eval. It works under asyncio and trio, and avoids fsspec. A
   new session is needed because the default session keeps the first
   credentials it found. The pool has 50 connections, the value
   `AsyncFilesystem` uses, so urllib3 does not discard connections and warn
   that the pool is full. Events that the writer's own work records are
   dropped (see
   [Events lost when a worker thread logs a warning](#events-lost-when-a-worker-thread-logs-a-warning)).
4. **Botocore's standard retries, with any 412 a failure.** One retry
   mechanism, with known bounds. The plan leaves the time limit open.
5. **No lock in the writer.** Rows and number are taken together, puts
   overlap, and each boundary waits for every earlier number. A lock per
   sample made sub-agents wait for each other's puts.
6. **A failed write stops the eval.** A sample cannot go past a boundary
   that the store did not confirm. A failed buffer insert does not stop the
   sample. Eric accepted this on Nov-27 as a rare case, and the checker
   reports the result as `event_mismatch`.
7. **The eval closing record comes after the `.eval` file is finished**, so
   an outage at the end still leaves a finished copy. When that last write
   fails, the checker lists the eval as `stopped`. The failure is a
   warning, and the eval keeps its status.
8. **Events are the record.** The checker compares events and which
   samples exist, and nothing else (Eric and Charles, Dec-4). Messages are a
   copy of what the model events hold, so they are not compared. Eric kept
   events as the record.
9. **A stopped attempt or eval is listed, not a finding.** Eric, Nov-25: "I'd
   like the checker to record that it stopped rather than failed
   validation. How to interpret what that means is a separate issue". A
   sample in a `.eval` file still needs a closed attempt, so a compromised
   process cannot skip a closing record and then edit the sample's confirmed
   events in its copy. A sample with a stopped attempt and no closed
   attempt in its eval, and a `not_logged` sample, make the result
   inconclusive, not a finding (Eric and Charles, Dec-4). A closed sample
   that is not in the `.eval` file and not in the eval closing record's
   `logged` list is `not_logged`, also when the eval has a closing record,
   and an eval with no closing record stays inconclusive after a retry
   closes (Eric, Dec-7).
10. **A retry names one prior eval.** Every sample that one eval copies
    comes from the same earlier eval, so the start record's
    `prior_eval_id` is enough. The checker follows the chain of start
    records to the nearest eval that closed each copied sample.
11. **The eval closing record lists the samples in the `.eval` file.** The
    `logged` list states what the `.eval` file must hold, so the checker
    does not infer a retry's copies from its selection. The list holds every
    sample in the log, so the logger does not track which samples it copied.
    The list is per attempt, so `task_retry_attempts` and `eval_set` retries
    need no prior eval id on the logger.
12. **A copy that a stopped retry kept is compared with the nearest earlier
    eval that closed it.** A retry seeds its `.eval` file with the prior
    eval's samples, also the errored ones it runs again. When it stops
    while it runs one again, the copy stays in the file, so comparing it
    with the retry's own attempt would fail an honest run.
13. **A missing `.eval` file that a later eval names is listed, not a
    finding.** `eval_set`'s `retry_cleanup` deletes the failed attempt's
    file (Eric's decision). The eval shows as `prior_without_file`, because
    eval-host keys can forge the later eval.
14. **Rescore authority is the eval's nonce** (Eric, Nov-25). A separate
    rescorer role is not needed, and a rescore record without the nonce is
    a `nonce` finding.
15. **The rescore marker is an event, and the latest marker has the longest
    chain.** An event reaches the `.eval` file with no log schema change,
    with append, overwrite and `--stream`. Event order does not show the
    latest rescore in a log that an earlier release appended to: that append
    left its events under the old scorers span with the span ids of the
    dropped new one, so a later overwrite does not remove its marker.
16. **`built_on` is in each rescore sample record, not in the start
    record.** With `--stream`, the rescorer has only the log header when it
    writes the start record. The closing record does not list the rescored
    samples, because the nonce covers forged records and `rescore_mismatch`
    covers a sample put back to its copy from before a rescore.
17. **A rescore in a sample's chain must be of an eval the sample's copy
    came through**, from the file's eval back to the eval that closed the
    attempt. Otherwise a rescore copied from another eval in the same store
    would give no finding (`test_rescore_of_another_eval`).
18. **The checker applies rescores with `inspect score`'s own functions**
    (`_get_updated_scores`, `_get_updated_events`), so the event order that
    a rescore produces is reproduced, not checked against a second
    implementation.
19. **Arrival times are only printed.** No check uses them. For a record
    uploaded in parts, S3 lists the time its upload started (AWS docs, not
    testable on moto). Such a record still needs the nonce.
20. **The checker does not check bucket versioning.** Object Lock turns
    versioning on, and real S3 refuses to suspend it on an Object Lock
    bucket.
21. **Rescore records under an eval id with no other records give no
    `nonce` finding.** They cannot affect a comparison, because a sample can
    name only rescores of evals that its copy came through, and there is no
    eval start record to check their nonce against. Each rescore is still
    read: one with no rescore start record gives `missing_start`, and an
    unreadable record gives `unreadable_record`.
22. **A provider interface, with S3 and HTTP as its providers.** `TamperEvidentStore`
    in `log/_tamper_evident/_store.py` is an ABC with five synchronous methods:
    `write` and `probe_append_only` for the eval host, and `setup_problems`, `versions`
    and `read` for the checker. A provider is one subclass and one `case`
    in `store_from_url`, which picks it by the URL scheme and imports it
    only then. The writer calls the module functions `put` and
    `put_start_and_check`, not the methods. They run the methods in a
    worker thread and turn every error into `TamperEvidentStoreError`, so no
    provider can make a failed write a normal sample error. The provider
    builds its client on the first write, in that worker thread. The
    checker reads each key at the version that `versions()` lists, oldest
    first, and shows keys under the store URL's path. Every provider runs
    `tests/log/test_tamper_evident_store_contract.py` on its emulator. An emulator
    cannot prove the WORM property, so a provider also needs a run against
    the real service before it ships.
23. **An HTTP store whose only write creates a record**
    (`log/_tamper_evident/_http.py`, server in `_server/`).
    `http(s)://host[:port]/<store>`, one path segment. The token is in
    `INSPECT_TAMPER_EVIDENT_TOKEN`, never in the URL or an option: an
    append token for the eval host, a read token for the checker. The key
    is a query parameter, so it is encoded once. There is no overwrite or
    delete request, so no precondition header and no versions:
    `versions()` lists each key with version None. The probe expects `409`
    for the write again, `403` for a read and `403` or `405` for a delete;
    `setup_problems()` is empty.
24. **The HTTP server does not check the nonce** (Eric). It never parses a
    record body; the checker reports a wrong nonce. A later server can
    refuse a record whose nonce differs from its eval's start record with no
    client change, since a refusal is a failed write.
25. **A token covers one exact store, and each store has its own folder.**
    Nested or empty prefixes would let two stores' keys collide. A token
    for store `a` cannot list or read store `ab`. Store names are lowercase,
    so two names never share a folder on a case-insensitive filesystem.
26. **The HTTP client: no redirects, no proxy for a loopback URL, its own
    retries.** Up to 8 attempts on a network error, a timeout or a 5xx,
    with exponential backoff and jitter (at most 20 s a wait). No attempt
    or wait starts after 10 minutes. This is not a hard bound: each network
    operation of a slow attempt (the connect 10 s, and each read or write
    60 s) can take up to its timeout, so the attempt can end after the 10
    minutes. There is no whole-request
    watchdog: it is not worth its machinery. The jitter comes from its own
    `random.Random`, drawn only before a retry, so store writes do not
    change the module RNG that an eval may seed and use. `SSL_CERT_FILE`
    and `SSL_CERT_DIR` apply also when proxies are ignored. Loopback is
    the host as httpx parses it: `localhost`, a name under `.localhost`, or
    a loopback IP, IPv4-mapped included. Any `409` fails, also after a
    retry, as any `412` does on S3; after a retry the error says the record
    may be the eval's own write. The status decides once the headers
    arrive: only a `200` read or listing reads the body, so a body cut off
    after a `201` or a refusal does not repeat the request. A transport failure, after any
    retries, is a store error that names only the request and the
    exception class, with a fixed hint and no retry when a certificate
    check failed. An explicit port must be 1–65535: a server may take
    `0` as any free port, and the client would send to the scheme's
    default.
27. **The folder server: `os.link` for create-once, fsync to the store
    folder.** The app collects the body under the size cap (64 MiB by
    default); the folder backend writes and fsyncs a temp file in
    `ROOT/tmp`; `os.link` to the key fails if the key exists, so
    concurrent writes need no lock; then the key's folder and every
    ancestor up to the store folder are fsynced before `201`, and the temp
    file is removed. Temp files are outside the record tree, so a key
    segment that starts with a dot works. There is no root lock and no
    cleanup at start (Eric): a temp file is left only when the server is
    killed during a write, and can be deleted while it is stopped. Key segments must match `[A-Za-z0-9_.~%-]{1,255}` (the
    output alphabet of `quote(safe="")`, within the usual file name
    limit) and not be `.` or `..`. A key has at most four segments, the depth of Inspect's deepest keys, so a token holder cannot make deeper folders.
28. **One `Backend` and `create_app(backend, tokens)` for relays.** Auth,
    key rules and the size cap are in the app; a backend has
    `create(store, key, body)`, `read(store, key)` and `list(store)`. A relay is its own script in an
    extension package that calls `create_app` and runs uvicorn.

## Honest runs with no findings

The store tests run each of these end to end against moto and check them with
0 findings:

- Each supported setup, once honestly and once with a failed store write at
  each of its boundaries (`test_supported_setup_has_no_findings`,
  `test_supported_setup_failed_write_stops_or_is_inconclusive`). With
  `retry_on_error`, the failed attempt has no closing record and is listed
  as `stopped`.
- `task_retry_attempts`, `eval_retry`, and a retry of a retry
  (`test_supported_setup_has_no_findings`, `test_eval_retry_has_no_findings`).
  The matrix asserts the retry eval's `logged` list, the count of `.eval`
  files and the compared counts for each retry row (`eval_set` retry
  included). The retry-of-a-retry test asserts each eval's `logged` list.
- `eval_set` retries with and without `retry_cleanup`, narrower retries by
  `sample_id` or epochs, a limited dynamic feed, a pruned prior record, and
  an admission copy that fails or is cancelled
  (`test_supported_setup_has_no_findings`, `test_eval_set_retry_without_cleanup_has_no_findings`, `test_eval_set_narrower_retry_has_no_findings`,
  `test_eval_set_limited_feed_retry_has_no_findings`,
  `test_eval_set_retry_pruned_sample_not_copied`,
  `test_eval_set_limited_feed_retry_interrupted_copy_has_no_findings`).
- Rescores: append, overwrite, chains of both, `--stream`, and a retry of a
  rescored log (`test_rescore_has_no_findings`,
  `test_eval_retry_of_rescored_log_has_no_findings`).
- Stopped runs: a cancel while a hook waits, a retry that waits for a sample
  slot, a retry that stops while it runs a sample again, and a host that
  crashes before its first `.eval` write or with samples still buffered
  (`test_eval_stopped_while_hook_waits_lists_stopped`,
  `test_eval_stopped_while_retry_waits_lists_stopped`,
  `test_retry_stopped_while_hook_waits_has_no_findings`,
  `test_eval_host_crash_lists_stopped`). These list `stopped` or
  `not_logged` lines.

## Paths that write or change a log

Each path that writes a stored eval's `.eval` file or its store records, or
changes them later, and what `inspect log tamper-check` gives on an honest run.
"Known gap" means no store test runs the path; "undetermined" means it is
not yet known whether the path gives a finding.

| Path | Code | Honest run gives | Test |
|---|---|---|---|
| Each supported setup (plain, host tools, sandbox tools, `sandbox_agent_bridge()` with no bridged tools, `retry_on_error`, `task_retry_attempts`, `eval_set()`, `eval_retry`, `eval_set` retry, rescore append and overwrite with `inspect score` and with `score()`) | see [Supported setups](#supported-setups) | nothing; `retry_on_error` lists the failed attempt as `stopped` | `test_supported_setup_has_no_findings`, `test_agent_eval_has_no_findings` |
| Deep content (sample or score metadata nested about 200 deep, logged whole) | `_eval/task/run.py`, `_tamper_evident/_tamper_check.py` | nothing | `test_deep_metadata_has_no_findings` |
| Serialization fallback in `log_sample` (content nested about 250 deep: tool call arguments, `store().set()`, sample or score metadata) | `_eval/task/run.py` (`log_sample`, `sample_serialization_fallback`) | `event_mismatch`; with sample or score metadata about 251 deep, an eval error (the closing record cannot be written) | none |
| Deep tool call arguments with bounded transcripts (`INSPECT_TRANSCRIPT_BOUNDED`, events evicted; arguments nested 235 to 245 deep) | `_tamper_evident/_tamper_check.py` (`rebuild_events`), `log/_condense.py` (`MAX_JSON_VALUE_DEPTH`) | `event_mismatch` in the model event's `call`: the rebuild replaces content nested past `MAX_JSON_VALUE_DEPTH` with `<max nesting depth exceeded>`, and the streaming `.eval` write keeps it. The same run with bounded transcripts off gives no finding | none: one manual run (MockLLM, 60 tool calls; 234 gives no finding) |
| Failed store write, at each boundary of each supported setup | `_tamper_evident/_writer.py`, `_eval/task/run.py` | nothing: the eval stops and the sample is inconclusive; for the eval closing record, the eval is inconclusive; a rescore stops | `test_supported_setup_failed_write_stops_or_is_inconclusive`, `test_failed_write_stops_eval_whatever_fail_on_error` |
| Unsupported setup (`log_format="json"`, `log_samples` or `log_realtime` off, sentinel, bridged tools) | `log/_tamper_evident/_supported.py` | refused with one error | `test_unsupported_setup_refused` |
| Cancel (control, during the eval closing write, while a hook waits, during a sample closing write) | `_control/cancel.py:211` | nothing; lists `stopped` or `not_logged` | `test_eval_retry_after_cancel_*`, `test_eval_stopped_while_hook_waits_lists_stopped`, `test_cancel_during_eval_closing_write_has_no_findings` |
| Host crash, no recovery | none | nothing; lists `stopped`, `not_logged` | `test_eval_host_crash_lists_stopped` |
| Crash recovery: `eval_retry`, `eval_set`, `inspect log recover` | `_eval/eval.py:1770`, `_eval/evalset.py:1688`, `_cli/log.py:347`, `log/_recover/_api.py:129` | nothing when the recovered file is removed (an `eval_retry` that succeeds; `eval_set` with `retry_cleanup`, whether the retry succeeds or fails); `unstored_sample` (and the eval `stopped`) when it stays | `test_eval_retry_of_crashed_log` |
| `eval_retry` | `_eval/eval.py:1349` | nothing | `test_eval_retry_has_no_findings` |
| Checkpoint resume (each retry path, a scoring-only resume, a resume with no checkpoint of its own, a crash before or after a commit) | `util/_checkpoint/hydrate.py`, `checkpointer_impl.py` | nothing | `test_supported_setup_has_no_findings` (`checkpoint_*` rows), `test_checkpoint_*_has_no_findings`, `test_checkpoint_resume_records_name_each_commit` |
| Changed or rolled-back checkpoint file | the checkpoint dir | the same process stops the eval; `checkpoint_mismatch` or `checkpoint_rollback` | `test_checkpoint_edited_*`, `test_checkpoint_rollback_stops_in_process_resume`, `test_checkpoint_refused_stops_every_immediate_retry` |
| `task_retry_attempts` | `_eval/task/` | nothing; after a failed write stops the first eval, its attempt is listed as `stopped` and the retry settles the sample | `test_supported_setup_has_no_findings`, `test_task_retry_attempts_after_failed_write_has_no_findings` |
| `eval_set` retry | `_eval/evalset.py` | nothing; lists `prior_without_file` with `retry_cleanup` | `test_supported_setup_has_no_findings`, `test_eval_set_retry_without_cleanup_has_no_findings`, `test_eval_set_narrower_retry_has_no_findings`, `test_eval_set_limited_feed_retry_has_no_findings` |
| Rescore with the store | `_eval/score.py:259` | nothing | `test_rescore_has_no_findings`, `test_eval_retry_of_rescored_log_has_no_findings`, `tests/_cli/test_score.py` |
| Rescore without the store | `_eval/score.py:259` | `event_mismatch` (the new scorers span) | `test_rescore_without_store_has_findings` |
| `inspect log exclude`, `inspect log zero`, `edit_score()` and `write_eval_log` | `_cli/log.py:567`, `_cli/log.py:630`, `log/_disposition.py`, `log/_score.py:13` | `event_mismatch` (the score edit event) per changed sample | `test_log_change_after_run` |
| `invalidate_samples()`, `uninvalidate_samples()` and `write_eval_log` | `log/_edit.py:202`, `log/_edit.py:229` | nothing: invalidation is not compared | `test_log_change_after_run[invalidate]`; uninvalidate none: known gap |
| Viewer edit (`edit_eval_log`, tags and metadata, header only) | `_view/common.py:387` | nothing expected: changes only `log_updates`, which is not compared | none: known gap |
| Viewer delete (`delete_log`) | `_view/common.py:520` | `missing_eval_file` | `test_delete_eval_file[viewer]` |
| Mid-run config update (`inspect ctl config`) | `_eval/task/log.py:1111`, `log/_recorders/eval.py:285` | nothing expected: `config_updates` is written before the eval closing record and is not compared | none: known gap |
| `inspect log convert` `.eval` to `.eval` | `log/_convert.py:104` | nothing expected | none: known gap |
| `inspect log convert-chunked` | `_cli/log.py:232`, `log/_recorders/chunked/convert.py:170` | `unstored_sample` for each chunk member, `missing_sample` for each sample | `test_convert_chunked_has_findings` |
| Shard merge (`merge_eval_log_shards()`, `inspect log merge-shards`) | `log/_shards/_api.py:77`, `_cli/log_merge_shards.py` | `unstored_eval`: the merged log has an eval id of its own (see Not handled in [Known limits](#known-limits)); with `delete_shards` (`--delete-shards`, which `eval_set()` tells users to run), also `missing_eval_file` for each deleted shard | `test_shard_merge_has_findings` |

`Transcript._event_updated` callers. A caller that updates a pending event
gives nothing; one that updates a complete event can give
`late_event_version` (see [Answers, 1](#1-no-legitimate-late-event-versions)).

| Caller | Honest run gives | Test |
|---|---|---|
| `model/_model.py:1403` (timing) | nothing: same record | `test_agent_eval_has_no_findings`, `test_samples_at_once_have_no_findings` |
| `model/_model.py:1455` (sidecar `act_on_judgment`) | undetermined | none |
| `_sentinel/_sidecar/_judging.py:98` | undetermined | none |
| `_sentinel/_dispatch.py:411` (`covered_message`) | refused: the sentinel is not a supported setup | none |
| `agent/_bridge/types.py:728` (`message_id`) | refused: bridged tools are not a supported setup | none |
| `agent/_bridge/util.py:1866` (`agent_tool_call_ids`) | undetermined | none |
| `agent/_bridge/sandbox/host_tool.py:451` | refused: bridged tools are not a supported setup | none |
| `model/_call_tools.py:595, 643, 732, 787, 855` | nothing: pending | 643: `test_agent_eval_has_no_findings`; others (cancel, timeout) none: known gap |
| `model/_model.py:2759` (an error clears pending) | nothing expected | none: known gap |
| `model/_stream.py:396, 509` | nothing: pending | `test_streaming_eval_has_no_findings` |
| `log/_samples.py:796` | nothing: pending | every store eval |
| `util/_subtask.py:149` | nothing expected: pending | none: known gap |
| `agent/_acp/transport_live.py:1374` | nothing expected | none: known gap |

## Tamper-check edge cases

The user docs (`docs/tamper-evident-logs.qmd`) give one line for each of
these cases. This section has the full text.

### Lost samples and closing records

- **Lost samples.** Each sample attempt writes a closing record at its end, and each eval writes one after it finishes its `.eval` file. A sample in the `.eval` file must have an attempt with a closing record, or the checker reports `unstored_sample`. A sample in the eval closing record's `logged` list must be in the `.eval` file, or the checker reports `missing_sample`. A closed sample that is not in the `.eval` file and not in the list is `not_logged`. Each attempt and eval with no closing record is also listed as `stopped`, and the checker still checks every record that it wrote.

- **Honest runs with a missing closing record.** A sample stops writing without a closing record when its write to the store fails. The sample is not logged and the eval stops with status `error` (see [Failures](#failures)). Its eval closing record is written, and the checker lists the attempt as `stopped` and the sample as inconclusive, with no finding. If the failed write was the closing put and the record reached S3 (a lost response), the sample is `not_logged` and inconclusive. An eval that finishes its `.eval` file and then cannot write its eval closing record (for example during an S3 outage) is listed as `stopped` and inconclusive.

- **Recovered logs of a crashed eval.** `eval_retry`, an `eval_set` retry and `inspect log recover` all call `recover_eval_log`, which writes `<name>-recovered.eval` from the sample buffer, with the crashed eval's id, and writes nothing to the store. The crashed eval wrote no eval closing record, and no closing record for the samples that were running when it crashed. So the recovered file gives `unstored_sample` for each of those samples, and the crashed eval is listed as `stopped`. These findings are accurate: the file was finished outside the store's closing path. The file stays when `inspect log recover` writes it, when an `eval_retry` fails (status `error`), when `incomplete_action="error"` makes it the final log (status `success`), and after an `eval_set` retry with `retry_cleanup=False`. An `eval_retry` that succeeds removes it. So does the final sweep of `eval_set` with `retry_cleanup` (the default), whether its retry succeeds or fails. The log directory then gives no finding (`test_eval_retry_of_crashed_log`).

### Attempts and evals that stop

- **An attempt or eval that stops writing.** A compromised process can stop writing a sample attempt before its closing record. The checker lists the attempt as `stopped` and does not compare its events with the `.eval` file. If the sample is not in the `.eval` file, or the process writes a later attempt of the sample with a closing record, the stopped attempt's events show only in the store. In the same way, an eval with no closing record and a `.eval` file that is not finished is listed as `stopped`, and its status, stats and results are not compared.

```
stopped LdM2ww.../s0.1/1: No closing record: cut short, or its host stopped writing.
```

The line means that the store has no closing record for the attempt or the eval. The attempt or the eval was cut short, for example by a cancel, an error in another sample, a crash or a retry, or its host stopped writing. The checker still checks every record that it wrote. An eval that stopped before it wrote its `.eval` file has only this line.

- **A sample that a retry stopped running.** A retry copies the samples that the earlier eval completed with an error into its `.eval` file before it runs them again. If the retry stops writing such a sample, its `.eval` file can keep the earlier eval's copy. The checker compares that copy with the records of the nearest earlier eval that closed the sample, so the retry's own stored events for the sample are not compared. The retry's attempt is listed as `stopped`.

- **What a `stopped` line means.** How to interpret a stopped attempt or eval is an open question. It can come from an honest cancel or crash, but a compromised host can also stop writing to hide what a sample did. The checker lists it and does not decide. The same applies to a `not_logged` line.

### Samples not logged

- **Samples deleted from the `.eval` file and not in the eval closing record.** Inspect writes samples to the `.eval` file in groups of several samples (the `log_buffer` option), not one at a time. So when an honest eval host dies, the store usually has closed samples that are not in the file. A cancel, or a failed closing write whose record reached S3, also leaves a closed sample out of the file. The checker lists each closed sample that is not in the file, and not in the eval closing record's `logged` list, as `not_logged`. So if someone deletes such a sample from the `.eval` file, the checker shows a `not_logged` line, not a finding. For an eval with no closing record, a sample that the eval copied from an earlier eval's log shows no line at all, because only the eval closing record lists those samples. An eval with no closing record, no closed sample attempt and no `.eval` file is listed only as `stopped`. An eval with a closed sample attempt and no `.eval` file is a `missing_eval_file` finding, because an honest eval writes its `.eval` file before any sample runs.

```
not_logged LdM2ww.../s0.1/1: Closed, not in the .eval file: the eval stopped, or the sample failed, before the sample was logged.
```

The line means that the sample attempt wrote its closing record, and the sample is not in the `.eval` file. The eval has no closing record, or its closing record does not list the sample.

### Evals with no `.eval` file that a later eval names

- **A deleted `.eval` file of an eval that a later eval names.** When a later eval's start record names an eval as the one it retried, the checker does not report a missing `.eval` file for the earlier eval. It lists the eval as `prior_without_file`, which does not change the exit code. Eval-host keys can forge a later eval that names any eval. So when someone deletes the `.eval` file of any eval, successful or not, and forges such an eval, the deletion shows only in this list, not as a finding. If the forged eval has its own records of the same samples, the checker compares the samples with these records, not with the records of the earlier eval. The earlier eval's records stay in the store.

An eval with no `.eval` file that a later eval names as its prior eval also shows as one line before the count. It is not a finding. Make sure that you ran the later eval as a retry of the eval, because eval-host keys can forge the later eval:

```
prior_without_file MBjNiQ...: No .eval file; EMhV3K... names it as its prior eval.
```

`eval_set()` deletes the `.eval` file of a failed attempt after its retry (`retry_cleanup`, on by default). This does not cause a finding: the retry's records name the failed attempt's eval, and the checker still uses that eval's records to check the samples that the retry reused. The checker lists the failed attempt's eval as `prior_without_file`.

### Samples a retry copied

- **Samples a retry copied.** A retry copies the samples that it selects from the earlier eval's log into its own before it runs any sample, with or without an error. A dataset that adds samples while it runs, with `limit` set, copies each one when it admits it. The retry's eval closing record lists each sample in its `.eval` file when it finished, the copies included, and each one must still be in that file, or the checker reports `missing_sample`. A sample in the file that the list does not have, such as one of the earlier eval's samples that a narrower retry did not select, is an `unstored_sample` finding. A copy that the retry ran again and closed is compared through that attempt instead. A retry with no eval closing record has no list, so a copied sample deleted from its `.eval` file, or added to it, is not reported.

## Known limits

What no findings shows:

- No findings shows that the `.eval` file matches what was stored. It does not
  show that the run was honest.
- A process compromised while the eval runs knows the nonce. It can write
  false events, a later attempt, a fake retry that names a real eval, or a
  rescore. Events that a sample recorded after its last confirmed write and
  before the compromise are not protected.
- A compromised eval host can write the records of an eval that never ran.
  The checker reports it only if no `.eval` file has its eval id.
- A retry's `prior_eval_id` is a claim by the retry's eval host. The earlier
  eval's records are protected, so a wrong id gives a finding for each
  reused sample.
- The checker compares only each sample's events and which samples the
  `.eval` file has. It does not compare the sample `scores` field, the
  sample summaries, the eval's status, stats and results, the eval spec
  and plan, each sample's messages, output and error, the score
  reductions, invalidation, `log_updates`, or the eval's error.
- The checker reads only `.eval` files (`_eval_files` lists
  `formats=["eval"]`). A `.json` log in the log directory, such as a copy
  with edited scores, is not checked and gives no finding.

Stopped runs:

- A `stopped` line can be an honest cancel or crash, or a compromised host
  that stopped writing. The checker does not decide, and the same applies
  to `not_logged`. A failed store write, and a failed write of the eval
  closing record, also leave the sample or the eval inconclusive. A stopped attempt's events, and a stopped eval's status,
  stats and results, are not compared with the `.eval` file.
- A retry that stops while it runs a sample again can keep the earlier
  eval's copy. The checker compares that copy with the nearest earlier
  eval that closed the sample, so the retry's own stored events for the
  sample are not compared.
- A sample deleted from the `.eval` file of an eval that stopped (no eval
  closing record, status `started`) gives a `not_logged` line, not a
  finding. A sample that such an eval copied from its prior log gives no
  line.
- A retry with no eval closing record has no `logged` list, so a copied
  sample deleted from its `.eval` file, or a prior eval's sample added to
  it, is not reported.

Retries:

- A deleted `.eval` file of an eval that a later eval names gives a
  `prior_without_file` line, not a finding. Eval-host keys can forge such a
  later eval.

Rescores:

- A rescore is a claim by whoever held the eval's nonce and could add to the
  store. A nonce once handed out works for every later rescore of the eval.
  The checker lists each rescore and does not vouch for it.
- If a retry was not rescored, a sample it reused can be replaced with the
  earlier eval's copy from before or after one of that eval's rescores, and
  the checker finds nothing. `rescore_mismatch` compares only the rescores of
  the file's own eval, because the store does not record which rescores a
  retry's copy came with.
- A nonce holder's rescore sample record whose events are not one top-level
  scorers span, or an overwrite whose sample has a scorers span with a
  parent that is not in the events, stops the checker with an error in
  `_get_updated_events` when a `.eval` sample names that rescore. Removing
  that marker from the `.eval` sample clears it.
- A rescored `.eval` file put back to its copy from before the rescore
  gives no finding: that copy names no rescore (or an earlier one), and matches the
  original run's records. The rescore shows only as a `rescored` line. The
  store does not record which rescore a `.eval` file must name.
- A rescore without the store option gives `event_mismatch`, as any other
  change to the events does.
- The rescore does not check its input. An input edited before the
  rescore still gives a finding when it changed an event, because the
  checker checks the sample's other events against the original records. An edit that
  the rescore replaces, such as a score that an overwrite drops, leaves
  nothing in the output to report.

Honest runs that give a finding:

- A recovered log of a crashed eval that stays (`inspect log recover`, a
  failed `eval_retry`, `incomplete_action="error"`, or an `eval_set` retry
  with `retry_cleanup=False`) gives `unstored_sample` for the samples
  running at the crash (see
  [Lost samples and closing records](#lost-samples-and-closing-records)).
- `logged` comes from the recorder's sample summaries. If an admission copy
  writes the sample to the `.eval` file and then fails to write its summary,
  and the retry still finishes, the sample is not listed, and the checker
  reports `unstored_sample`. A review found the failed summary write with
  fault injection.
- An event that the sample buffer cannot insert (a full disk, a database
  error), or that skips the buffer because a worker thread logged a warning
  during the sample, never reaches the store. The checker reports
  `event_mismatch`.
- `inspect log exclude`, `inspect log zero` and `edit_score()` give
  `event_mismatch` (the score edit event) for each sample they change
  (`test_log_change_after_run`).
- `inspect log convert-chunked` gives `unstored_sample` for each chunk
  member and `missing_sample` for each sample
  (`test_convert_chunked_has_findings`).
- A merged shard log gives `unstored_eval`, and with `delete_shards`
  (`inspect log merge-shards --delete-shards`) also `missing_eval_file` for
  each deleted shard (`test_shard_merge_has_findings`).

Not handled:

- Merged shard logs, and samples removed during the run.
- Cost of a check: the checker reads every record of every eval under the
  prefix, with one request per record.
- The sentinel sidecar's output and timing updates can be late versions when
  sub-agents of one sample run at once (code reading, not run).

HTTP store:

- The folder server's operator, and anyone who controls its folder or token
  file, can change any record. The server has no equivalent of COMPLIANCE
  retention, and no versions, so the checker cannot report an overwrite or
  a delete there.
- Each key segment is a file name: the server refuses a segment over 255
  bytes (about 29 CJK characters of sample id), which fails the write and
  stops the eval. On a case-insensitive filesystem, two sample ids that
  differ only in case map to one file, and the second write gets `409`.
  On Windows, a sample id that is a reserved device name (`con`, `nul`,
  ...) cannot be stored.
- `ROOT/tmp` and `ROOT/stores` must be on one filesystem with hard links.
  On Windows the server does not fsync folders, so a power loss can lose a
  confirmed record there.
- A local process that listens on the loopback port before the server
  starts receives the tokens sent to it. `https` on loopback prevents this.
- One maximum record size; no quotas. A full disk fails writes and stops
  evals. The app holds each body in memory, so server memory can reach the
  maximum record size times the number of writes at once, and briefly
  twice that for a write while it copies the received body into the
  record.
- A key segment is a file or a folder: an append-token holder can create a
  record where a later key (a rescore's, say) needs a folder, and that
  write fails. Denial of service within one store, like creating another
  eval's keys first; it stays after the token is removed.
- A stolen append token can add keys to its store until it is removed from
  the token file and the server restarts. Rotation is manual.
- Plain `http` across a network sends tokens and nonces in clear text.

## Probe results

### Answers

#### 1. No legitimate late event versions

The checker flags any version of an event that comes in a later record
than one where the event was stored complete (not `pending`).
`test_late_event_version_flagged` shows that the rule flags a late version
and accepts pending-then-complete and several versions in one record.

No late version was found in:

- `test_agent_eval_has_no_findings`: a react agent with two sub-agents run as
  tools in one parallel stage, 1 sample. The test also asserts that some
  tool events were stored pending and completed in a later record.
- `test_samples_at_once_have_no_findings`: the same agent, 3 samples x 2 epochs
  run at once.
- `test_streaming_eval_has_no_findings`: pending model versions with partial
  output, then the complete version.
- `test_supported_setup_has_no_findings[bridge]`: an agent in a Docker
  sandbox that sends two chat completions through `sandbox_agent_bridge()`.
- A timing script, not in the branch: 40 samples per run.

The model event's second complete version (timing fields set and the event
sent again) was in the same record as the first in every run.

Five callers update an event after it may have been stored complete. Two
give `late_event_version` in an honest run, and the store refuses both
setups (see [Supported setups](#supported-setups)). Three are undetermined
(the sidecar bullet covers two of them):

- **Bridge `message_id`** (refused: bridged tools). `agent/_bridge/types.py`
  sets the tool event's `message_id` when the scaffold's next request
  arrives. When the scaffold calls bridged host tools one at a time, a
  boundary before the second call stores the first call complete, and the
  update comes in the next record: one `late_event_version` per round.
  Parallel calls finish before the next request, so the update is in the
  same record.
- **Sentinel `covered_message`** (refused: the sentinel). `_record_covered`
  (`_sentinel/_dispatch.py`) sets `covered_message` on a `human()`
  decision's `SentinelEvent` at an agent bridge's `tool_call` stage when a
  later request carries the tool's result. A `SentinelEvent` has no pending
  state, so a boundary before the bridged host tool stores it complete, and
  the update comes in a later record.
- **Sentinel sidecar updates** (refused: the sentinel;
  `_sentinel/_sidecar/_judging.py:98`, and the output update after
  `act_on_judgment` in `model/_model.py:1455`). Not run.
  `count_judging_as_waiting` and the sidecar output update run after the
  generate call awaits the sidecar's decision. No boundary of the same agent
  falls in between, but a boundary of another sub-agent of the same sample
  can, and it stores the model event complete.
- **Bridge `agent_tool_call_ids`.** `_record_agent_tool_call_ids`
  (`agent/_bridge/util.py:1866`) updates a completed model event when the bridge
  gives the agent fresh tool-call ids. No run checked whether a boundary
  can store the event before this update.

The other callers of `Transcript._event_updated` complete a pending event
(the ACP cancel at `agent/_acp/transport_live.py:1374` clears the pending
flag of cancelled events), or, as the timing re-emit at
`model/_model.py:1403` does, update a complete event before any boundary
stores it, so both versions are in the same record. See the
`_event_updated` table in
[Paths that write or change a log](#paths-that-write-or-change-a-log).

#### 2. Every buffered event has a uuid

True. The only writer of sample event rows is the transcript subscriber
(`on_sample_event_buffered` in `_eval/task/run.py`). Each event gets its uuid before
any subscriber sees it: `BaseEvent.model_post_init` sets it unless the event
is read from a log, `Transcript._event` calls `_ensure_event_key` before it
notifies subscribers, and restored checkpoint events get uuids in
`_normalize_seeded_events`. So the `event.event.uuid or uuid()` fallback in
`SampleBufferDatabase` does not fire for sample events. A checker check
that each row's `event_id` equals the event's `uuid` found no case in any
run. The rebuild and the late-version check go by row id, so the checker
does not check this.

#### 3. Rebuilt samples match samples logged from memory

True for every sample run. None of these evals evicted events, so every
`.eval` sample was logged from memory and compared with the rebuild.

##### Events lost when a worker thread logs a warning

With overlapping puts, about one timing run in 17 had one `event_mismatch`:
a tool event's completion was in the `.eval` file, and the store had only its
pending version. The sample buffer never got the completion row. The cause:

1. With more than 10 puts in flight on one boto3 client (its default pool
   size), urllib3 logs "Connection pool is full, discarding connection" in
   the put's worker thread.
2. `anyio.to_thread.run_sync` copies the context, so `transcript()` in that
   thread is the sample's transcript, and Inspect's log handler records the
   warning there as a `LoggerEvent` from the worker thread.
3. `Transcript._notify_subscribers` skips a subscriber that is already being
   notified (`_notifying_subscribers`). The set is per transcript, not per
   thread. While the worker thread is inside the buffer subscriber, an event
   that the event loop thread records at the same time skips the buffer,
   with no error.

Evidence: the pool warnings showed as `LoggerEvent`s in 6 of 20 samples of
one timing run, the mismatched sample's records had two of them next to the
missing completion, and a short script with two threads showed the skip.

`_fail_closed` (`log/_tamper_evident/_store.py`), which runs each store
call (a put, the start check) in a worker thread, runs it inside
`suppress_events()` (`log/_transcript.py`). It sets a context variable that
makes the transcript drop every event recorded or updated while it is set.
The worker thread copies the context, so the warnings that boto3 and
urllib3 log there (the client is built there too) are not recorded. The
writer's work on the event loop thread (the buffer reads, the waits, the
serialization) records no events; an event recorded there would reach the
buffer and the `.eval` file the same way. With the pool set to botocore's default
(10 connections), 5 runs of the 20 x 2 eval had 59 to 83 pool warnings as
`LoggerEvent`s each and 7 to 11 `event_mismatch` findings each with the
context turned off, and none of either with it on. Any other warning logged from a worker thread during a
sample can still make the buffer skip an event. The same loss affects the
sample buffer that live viewing reads.

#### 4. Time per boundary write

Against a local moto server on the same host (8 cores), not real S3. "Wait"
is the time the sample waits at a boundary: reading rows from SQLite, JSON,
the put, and waiting for earlier records of the same sample. The runs used
the current writer, with overlapping puts. The store client then had its own
retry loop in place of botocore's retries. No put failed, so retries did not
affect the times.

| Run | Writes | Wait median / p95 / max | Put median / p95 | Record size median / max |
| --- | --- | --- | --- | --- |
| 1 sample | 15 | 4.5 / 15.6 / 16.3 ms | 3.9 / 7.1 ms | 5.8 / 10.6 KiB |
| 20 samples x 2 epochs, 10 at once | 600 | 34.4 / 65.3 / 90.4 ms | 27.2 / 49.9 ms | 6.5 / 10.6 KiB |

Wall time for the larger eval: 1.96 s without the store, 3.23 s with it.
mockllm answers at once, so the difference is the whole cost of the writes.
In that run, 175 of 600 sample record puts started while another put of the
same sample was in flight. Real S3 put latency is not measured.

### What moto does and does not enforce

From a moto probe script, not in the branch:

```
action                                                       real S3 (docs)                moto
host: put new key, If-None-Match                             allowed                       allowed
host: put same key, If-None-Match                            refused (412)                 refused (PreconditionFailed)
host: put same key, no If-None-Match (no bucket policy)      allowed, adds a version       allowed
host: get                                                    refused (role)                refused (AccessDenied)
host: delete                                                 refused (role)                refused (AccessDenied)
host: list (moto setup grants s3:ListBucket)                 refused (role)                allowed
host: read Object Lock settings (moto: needs s3:ListBucket)  allowed                       allowed
admin: delete a locked version                               refused (compliance)          refused (AccessDenied)
admin: delete a locked version, bypass governance            refused (compliance)          refused (AccessDenied)
admin: shorten compliance retention                          refused (compliance)          allowed
admin: delete that version after shortening                  refused (never shortened)     allowed
admin: suspend versioning on an Object Lock bucket           refused (InvalidBucketState)  allowed
policy Deny if s3:if-none-match is Null: put without header  refused (403)                 refused (403)
policy Deny if s3:if-none-match is Null: put with header     allowed                       refused (403)
checker: list versions, Prefix with '/'                    allowed                       refused (SignatureDoesNotMatch)
host: put key with '%' in it                                 allowed                       refused (SignatureDoesNotMatch)
```

- `If-None-Match: *` on PutObject is enforced (412), also on
  CompleteMultipartUpload.
- Compliance-mode Object Lock is enforced only in part. moto refuses to
  delete a locked version, but lets anyone shorten compliance retention and
  then delete the version, and lets versioning be suspended. Real S3 refuses
  both. So moto cannot show that compliance mode keeps originals.
- moto applies a Deny with the `s3:if-none-match` condition key to every
  put, with or without the header, so the tests run with no bucket policy.
- With IAM on, moto enforces user policies on S3 actions, so the start check
  is real under moto: the eval host user can put, and cannot get, delete or
  change settings. moto files the Object Lock settings read under
  `s3:ListBucket`, so the moto eval host user can also list.
- moto's signature check fails for a `/` in a list Prefix and for a `%` in a
  key. The checker lists without the trailing `/` and filters. The moto
  tests use sample ids that need no encoding, and a unit test covers the
  encoding. The same check fails on a paginated listing once a prefix holds
  more than 1,000 versions, so tests use a new prefix per run.

The plan's assumption that AWS enforces compliance mode and the
If-None-Match policy can only be checked on real AWS.

## Not tested

- Real S3 in this note's runs. The PR description records separate real-S3
  runs.
- The `--tamper-evident-store` flag of `inspect eval`: it is passed through
  and type-checked, but no test runs a CLI eval with it. The rescore tests
  run `inspect score --tamper-evident-store`.
- Large model inputs. The sentinel and bridged tools are refused with the
  store, so no test runs them with it.
- Checkpoints with a remote checkpoints location and the S3 store in one
  test: the S3 store's fixture points the AWS environment at a moto server
  whose eval host keys may only put. The S3 location runs with the HTTP
  store.
- The cross-account setup in the user docs.
- The known gaps in [Paths that write or change a log](#paths-that-write-or-change-a-log),
  each expected to give nothing: `uninvalidate_samples()`, the viewer's
  tags and metadata edit, a mid-run `inspect ctl config` update,
  `inspect log convert` from `.eval` to `.eval`, and the
  `_event_updated` callers for a tool call's cancel and timeout
  (`model/_call_tools.py`), an error that clears a pending model event
  (`model/_model.py:2759`), `util/_subtask.py:149` and
  `agent/_acp/transport_live.py:1374`.
- The undetermined `_event_updated` callers: `model/_model.py:1455`,
  `_sentinel/_sidecar/_judging.py:98` and `agent/_bridge/util.py:1866`.

Run the tests from the repo root:

```bash
pytest tests/log/test_tamper_evident_store.py tests/log/test_tamper_evident_store_contract.py
pytest --runslow -k bridge tests/log/test_tamper_evident_store.py  # needs Docker
INSPECT_ASYNC_BACKEND=trio pytest tests/log/test_tamper_evident_store.py
pytest tests/log/test_tamper_evident_store.py tests/log/test_tamper_evident_store_contract.py --runtrio
```
