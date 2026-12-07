# exec_remote stop and output design

This note covers one `exec_remote` job end to end: the host
`ExecRemoteProcess` (`src/inspect_ai/util/_sandbox/exec_remote.py`), and the
guest `Controller`, `Job` and `AckedChunkBuffer`
(`src/inspect_sandbox_tools/src/inspect_sandbox_tools/_remote_tools/_exec_remote/`).

## Guarantee

exec_remote sends no new or re-issued poll after `kill()`. A retry of a failed
poll that was already scheduled is still sent, and a sandbox transport's own
timeout retry of a poll already in flight can still run (Docker re-runs a
timed-out exec up to twice). The iterator ends only after the one shared kill
request has finished and its output has been yielded. After `kill()`, a poll
error ends iteration and is not raised, also when the kill request failed. The
host logs a failed kill as a warning. A poll in flight at the kill can still
report that the command exited, and iteration then yields its `ExecCompleted`.
No caller's cancellation abandons the kill request. The guest reports a
terminal poll, or retires a job, only after termination has finished. Readers
are never cancelled while the leader runs. The host takes each output chunk
once, in order within each stream, and never drops queued output.

After the leader exits, each job buffer gets 4 MiB more room and the readers
get up to 1 s to reach EOF. A reader still blocked after that, for example on
output from a child that outlives the command, is cancelled and its unread
output is lost.

## The five races

| # | Race | Fix |
|---|---|---|
| 1 | Poll or poll retry after a local kill; the iterator ends before the kill's output | The iterator checks queued output and the stop before every poll. No poll retry is scheduled after a stop. A poll error after a stop waits for the stop, then ends iteration through it. The iterator waits for the stop before it ends. |
| 2 | A second `kill()` returns while the first one's request runs; cancelling the first abandons it | One stop operation per process. The first `kill()` starts it, later calls wait for it, and a caller's cancellation does not abandon it. |
| 3 | The guest reports `killed` and retires the job while termination runs | `Job.poll` waits for a termination in progress before its terminal drain. The handler answers from the Job it took. |
| 4 | Overlapping poll, stdin and kill replies duplicate output or lower `_last_seq` | Replies carry each held chunk with its seq. The host takes only chunks above `_last_seq` and never lowers it. |
| 5 | A poll reply replaces output a concurrent reply queued | Every reply's output is appended through one merge path. |
