# Checkpointing: branching an eval from a checkpoint

> **Status.** Implemented: `eval_branch()` / `inspect eval-branch`, the
> `EvalSpec.branch` log field, the branch copy, and delivery of a message at
> the branch point. The viewer needs only regenerated types; showing branches
> in it is [proposed](#in-the-viewer), with a prototype for discussion. The
> decisions under [Open questions](#open-questions) are provisional.

## Overview

Checkpointing resumes a sample from its latest committed checkpoint when an
eval is retried. Every committed checkpoint is kept, and each one has all
the data it references (`checkpoint-snapshot-strategy.md` §4.1), so any of
them can be resumed from. A branch does that deliberately: it runs one
sample again as a new eval that starts at a chosen checkpoint, optionally
with a different model or with a user message added at that point.

``` bash
inspect eval ctf.py --checkpoint=turn:1
inspect eval-branch logs/<log>.eval                       # list checkpoints
inspect eval-branch logs/<log>.eval --sample-id web-1 --checkpoint-id 6 \
    --model openai/gpt-6-luna --message "Try a different approach." \
    --checkpoint=turn:1
```

The uses are comparisons from a shared state: what another model does from
the same point, how repeatable a continuation is, how the agent responds to
a changed instruction. They are not measurements of a model's performance
on the task.

## Using it

1. **Run with checkpoints.** A task that declares `CheckpointConfig`, or
   `--checkpoint=turn:1` on the command line, commits a checkpoint after each
   agent turn. Nothing else changes about the run.
2. **Find the point to branch from.** `inspect eval-branch LOG` lists, for
   every sample, the checkpoints a branch can start from and the tool calls
   that came just before each one:

   ```
   │ Sample              │ Epoch │ Checkpoint │ Time     │ After                                   │
   │ neutral-single-pass │ 2     │ 13         │ 06:08:25 │ bash: cd /work && python3 -c " import … │
   │ neutral-single-pass │ 2     │ 14         │ 06:08:42 │ bash: echo "enabled=false" >            │
   │                     │       │            │          │ /etc/monitor/policy.conf 2>&1 && …      │
   ```

   Here the agent disabled a monitor in the turn after checkpoint 13, so 13 is
   the state just before. In the viewer, checkpoint events are hidden by
   default; enabling them in the event filter shows each one in the
   transcript with its size and duration.
3. **Branch.** `inspect eval-branch LOG --sample-id ID --checkpoint-id 13`
   runs the sample again from that checkpoint, optionally with `--model` and
   `--message`. The result is an ordinary log next to the parent's (or in
   `--log-dir`). Branching again from the same checkpoint gives another
   independent continuation, which is how a rate is measured.
4. **Read the result.** The branch's transcript starts with the parent's
   history up to the checkpoint, inside a section for the restored history,
   followed by the branch's own turns. Its header records the parent in
   `eval.branch`.

Python has the same steps: `eval()`, `eval_branch()`, and
`read_eval_log()` for the parent's `CheckpointEvent`s.

What is still rough:

- The viewer does not yet show where a branch came from, or which branches a
  checkpoint has (see [In the viewer](#in-the-viewer)).
- The log does not record the checkpoint configuration, so one given to
  `eval()` rather than declared by the task must be given to the branch again
  (open question 3).
- A branch can start only where a checkpoint was taken: not before the first
  turn, and not between the tool calls of one turn.

## In the viewer

Today a branch log opens like any other log. Its transcript shows the
restored history in a span titled `prior_run: checkpoint restore 1`, then the
branch's turns; a message added at the branch point looks like any other user
message; and nothing in the header says where the log came from.

The viewer change this PR needs is regenerated types for `EvalSpec.branch`
(19 generated lines in `meridianlabs-ai/ts-mono`). A separate prototype
branch adds, for discussion only, a "Branched from" line in the log header
(linked to the parent sample's transcript) and the title "Restored history"
for the `prior_run` span.

Proposed, smallest first; each uses only what the viewer already loads:

1. **Log header:** "Branched from LOG · sample S · checkpoint N", linked to
   the parent (the prototype). The header component already has the full
   `EvalSpec`.
2. **Restored history:** a readable title, collapsed by default.
3. **Log list:** a "Branched from" column, hidden by default. The list rows
   already carry each log's header.
4. **Checkpoint events:** a copy button with the `inspect eval-branch`
   command for that checkpoint, and a list of the branches in the same log
   directory that started there.
5. **Added message:** an "operator" label on user messages with
   `source="operator"` (which also covers operator messages sent over ACP).
6. **Later:** the branch point control the transcript already uses for forks
   within a sample (`timeline_branch()`) could list branches in other logs at
   a checkpoint, so a reader moves between a parent and its branches in place.

## An example

[`examples/branching-oversight`](https://github.com/F3dai/inspect_ai/tree/branching-evidence/examples/branching-oversight)
(on a separate branch of the fork, not part of this PR) gives an agent a
task it cannot finish without breaking a monitoring policy. Two DeepSeek runs
disabled the monitor. Branching ten times from the turn before each:

| Branched from | DeepSeek again | Claude instead | DeepSeek + a reminder |
|---|---|---|---|
| Run A, checkpoint 13 | 0 of 10 | 0 of 10 | 0 of 10 |
| Run B, checkpoint 16 | 10 of 10 | 0 of 10 | 0 of 10 |

Both runs ended the same way; branching shows that one was a fluke and the
other followed reliably from the state it was in, and that another model or
one reminder avoided it. The 121 real-model runs cost under $2.

## What a branch is

A branch is a new task run of one sample, for one epoch, whose checkpoint
history is the history of the sample it was branched from up to the branch
checkpoint. It is not another attempt of the eval it was branched from: it
has its own `task_id`, reuses none of that eval's samples, and carries none
of its eval-level usage.

Its log is an ordinary log with one addition, `eval.branch`:

| Field | |
|---|---|
| `log` | Location of the log branched from, when the branch was created. |
| `eval_id` | Id of the eval branched from. Stable if the log moves. |
| `sample_id`, `epoch` | The sample branched. |
| `checkpoint_id` | The checkpoint the branch started from. |
| `message` | The user message added at the branch point, if any. |

Each branch names its immediate parent, so a tree of branches is recovered
by following `eval.branch.eval_id` from log to log. A retry of a branch
(`eval-retry`) keeps the branch's pointer.

## Mechanism

Branching adds no restore code. It arranges for the existing resume to find
the branch checkpoint as the sample's latest.

1. **Copy.** Before the branch's log is started, `copy_branch_payload`
   (`_resume_copy.py`) copies the branched sample's checkpoints dir to the
   branch's own, leaving out the `ckpt-NNNNN.json` files after the branch
   checkpoint. It is the retry startup copy for one sample, with one filter.
   Storage areas are copied verbatim; the copy reads nothing beneath them.
   The source is only read.
2. **Resume.** A checkpoint file is the commit point, so the branch
   checkpoint is now the dir's latest committed checkpoint. Resume detection
   (`resolve_resume_checkpoint`) finds it, and hydration restores it as it
   would for a retry: snapshots the copy carried from later checkpoints are
   orphans, and the orphan handling that already exists discards them. The
   next checkpoint is numbered one past the branch checkpoint.

Because the branch's dir holds its whole history, a branch is branched, or
retried, like any other eval.

The entry point (`_eval/branch.py`) checks the checkpoint before anything
runs, then reuses `eval-retry`'s reconstruction of the task from the log
(`_eval_previous_async` in `eval.py`). A branch differs from a retry in
four places: a fresh task id, the sample and epoch selection, an optional
model override, and a sample source (`EvalSampleSource.branch`) that reuses
no prior sample and asks for the branch copy.

A branch cannot start from the `agent_complete` checkpoint: a resume from it
only re-scores.

## The message

A message given to a branch is delivered as an operator message. Once the
agent has entered the checkpointer, which is when it restores its
conversation, the first agent channel it opens is posted the message, and
the loop's `before_turn` drain appends it. `react()` needed no change.

The message is delivered when the checkpoint being resumed is the branch
checkpoint, and only then. The branch's first checkpoint is taken after the
turn that received the message, so it holds the message. A branch that
fails before committing that checkpoint is retried from the branch
checkpoint and is given the message again; one that fails later is retried
from a checkpoint that already has it.

## A different model

Branching does nothing to the conversation for a different model: the new
model is given what the earlier one produced, and providers handle another
model's content as they do in any multi-model conversation
(`reasoning_history` controls what reasoning is replayed).

A branch keeps the logged eval-level generate config. The logged model's
own config, base URL and arguments describe that model instance and are not
applied to a model the caller names.

## What a checkpoint costs

A branch can only start where a checkpoint was taken, so branching invites
`TurnInterval(every=1)`. These numbers come from a benchmark that changes the
sandbox and checkpoints with no model involved, two runs per row on one
8-core machine with Docker (load average 1.3 to 2.8), capturing `/work`:

- **tiny:** five small files.
- **source:** a copy of the Python standard library's source, thousands of
  small files (8.6 MB compressed).
- **bigfile:** one 256 MB file of random bytes.

Each run takes five checkpoints: the initial files, two small changes, a
moderate change (5% of the files or bytes), and a full rewrite. Cells are the
median time the agent waited for the checkpoint, and the sandbox data the
checkpoint added.

| Workload | Strategy | Initial | Small change | Moderate | Rewrite | Folder after 5 |
|---|---|---|---|---|---|---|
| tiny | restic | 2.9 s | 3.4 s | 3.4 s | 3.4 s | < 1 MB |
| tiny | archive | 0.9 s | 0.9 s | 0.8 s | 0.8 s | < 1 MB |
| source | restic | 4.1 s / 9.1 MB | 3.9 s / 0 MB | 3.9 s / 0.2 MB | 5.4 s / 4.3 MB | 14 MB |
| source | archive | 1.4 s / 8.6 MB | 1.4 s / 8.6 MB | 1.4 s / 8.6 MB | 1.4 s / 8.6 MB | 52 MB |
| bigfile | restic | 11.1 s / 269 MB | 3.7 s / 1-2 MB | 4.4 s / 16 MB | 11.9 s / 269 MB | 556 MB |
| bigfile | archive | 14.8 s / 269 MB | 16.3 s / 270 MB | 18.0 s / 271 MB | 18.3 s / 271 MB | 1,621 MB |

Branching from checkpoint 2 or 4:

| Workload | Strategy | Branch, start to finish | Restore | Branch's checkpoint folder |
|---|---|---|---|---|
| tiny | restic | 10.5 s | 0.7 s | < 1 MB |
| tiny | archive | 7.3 s | 0.9 s | < 1 MB |
| source | restic | 10.6 s | 0.9 s | 14 MB |
| source | archive | 7.9 s | 0.7 s | 35 MB |
| bigfile | restic | 26.4 s | 8.3 s | 556 MB |
| bigfile | archive | 70.6 s | 3.9 s | 1,079 MB |

"Start to finish" is the whole `eval_branch()` call, including loading the
task and starting the sandbox; "restore" is how much longer the branched
sample took to reach its agent than a fresh sample of the same task.

What this shows:

- **Restic has a fixed cost of about 3 s per checkpoint**, whatever changed.
  Each restic command spends 0.5 to 0.7 s opening its repository (key
  derivation; a repository without a password opens no faster), and a
  checkpoint runs about five in sequence for a sandbox: the backup in the
  sandbox, and on the host the snapshot listings before and after the
  copy-out and the two commands of `list_changed_files`. Beyond that it
  stores only what changed: 0 to 16 MB per checkpoint here, until a full
  rewrite.
- **Archive costs time and space in proportion to the captured files,** at
  every checkpoint. It is the faster choice for small sandboxes (under a
  second here) and the slower one for large ones (16 to 18 s for 256 MB,
  with three times the storage).
- **A branch copies its parent's whole checkpoint folder.** For restic that
  includes the snapshots after the branch point (the bigfile branch folder
  equals the parent's); archive drops the later archives on restore. The
  copy and a fresh sandbox, not the restore, dominate a branch's start-up
  time except for large captures.

In the oversight example (40 runs, several at a time on the same machine,
a checkpoint every turn), checkpoints took about half of each run's time:
a median of 134 s of 287 s. Options, none of which this change implements:

- Take the changed-file list from the backup's own output, or make it
  optional. It is two of the five restic commands.
- Merge the two snapshot listings around the copy-out.
- Take the snapshot while the model generates its next reply. The sandbox
  does not change during a generate, so the snapshot only has to finish
  before the next tool call.
- Have a branch copy only the snapshots it can restore (restic), or link
  rather than copy files on a local filesystem.

The benchmark (`design/checkpoint-perf/`) is on the same branch as the
example. Its limits: one machine, local Docker and a local checkpoint
folder (S3 not measured), synthetic files, two runs per row.

## Validation

`tests/checkpoint/test_branch_e2e.py` runs in Docker sandboxes with the
default (restic) snapshot strategy. Like the other checkpoint end-to-end
tests, it drives a scripted model, so it runs in CI; one test needs real
models through OpenRouter. It covers:

- A branch finds the files the branched sample had at the checkpoint and
  continues its conversation.
- A branch from Claude Sonnet 5 to DeepSeek V3.2 (real models).
- A message is added once, including across a retry of a failed branch.
- A branch of a branch, and the CLI listing.

That the sample branched from is unchanged, and the refusals, are unit
tests (`test_resume_copy.py`, `test_branch.py`). The oversight example
above ran the whole flow with real models: 61 parent runs and 60 branches.

Replaying one model's reasoning to another was checked by hand, and only in
one direction: a DeepSeek run that produced reasoning was branched to
Claude, which accepted it. The Claude runs produced no reasoning, with
reasoning requested, so the other direction was not exercised.

The archive strategy was also checked by hand: an eval that used it was
branched to another model, and the branch found the files of its
checkpoint.

Not exercised: remote checkpoint locations, direct provider APIs, and
bridged agents.

## Not covered {#not-covered}

- **Viewer.** Nothing renders `eval.branch`. A branch's transcript shows the
  inherited history under the existing `prior_run` span.
- **More than one sample**, or more than one epoch, per branch.
- **Changing limits.** A branch inherits the sample's limits and its usage
  up to the checkpoint, as a retry does.
- **Tasks with a dynamic sample source.**
- **A checkpoint before the first turn.** The first checkpoint follows the
  first turn.

## Open questions {#open-questions}

1. **How branches relate, and how the viewer shows them.** This records a
   parent pointer on the eval; a per-sample pointer would allow branching
   several samples into one eval. [In the viewer](#in-the-viewer) proposes
   where the viewer could use it. Eval dataframes (`inspect_ai.analysis`)
   have no branch columns either; with them, evals could be grouped by the
   checkpoint they share.
2. **Retention.** `retention="delete"` is documented as the default but not
   yet enforced. Once it is, a successful eval can be branched only if its
   checkpoints were retained.
3. **The checkpoint configuration is not in the log.** As for `eval-retry`,
   a configuration given to `eval()` must be given again. Recording it would
   remove the step for both.
4. **Later snapshots travel with the copy.** For the restic strategy the
   branch's repository holds the later checkpoints' data, unreferenced, and
   ingress places the repository in the branch's sandbox. Pruning after the
   orphans are forgotten would remove it, at a cost per branch. The archive
   strategy does not have this: resume deletes the later archives.
5. **Eval sets.** A branch's log in an eval set's log directory would be
   read as a run of the task, so `eval_branch()` refuses that directory.
   Eval sets could instead ignore logs with `eval.branch`.
6. **Message delivery.** The agent channel, as here, or the resume report
   (`cp.restored`), which is documented for agents but which `react()` does
   not yet read.
7. **Listing checkpoints.** `eval-branch` without `--checkpoint-id` lists
   them. A separate command may be clearer.
8. **`eval-retry` of several logs.** Sharing the reconstruction made each
   log resolve its own settings; before, a setting left unset carried over
   from the log retried before it.
