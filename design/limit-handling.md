# Limit precedence and ownership

## Overview

Inspect's token, cost, turn and message limits are nodes in per-kind trees,
and each node is stamped with a global entry number when it is entered. A
model call is recorded into every node that meters it, its turn included,
and then one check over the token, cost and turn trees raises every limit
that has been reached, whatever its kind. When several limits are reached
together (by one call, by concurrent calls in a task group, or by a sandbox
bridge's requests), Inspect does not choose among them: it raises one
`LimitExceededError` whose `limits` attribute lists every one of them, the
earliest entered first. Its ordinary fields (type, value, limit, message,
source) are the first one's, and single-valued records such as the sample's
recorded limit read them.

A limit error is handled only by code that owns every limit in it: the
scope or call that entered every limit in it (tools and handoffs also own
message limits). Any other limit error passes on whole to an owner of all
of it: an enclosing `run()`, the sample, or a runtime such as inspect_swarm.
Approval, review and sentinel calls run with token, turn and cost limits
suspended, so those limits neither charge nor check them.

The limit nodes' own state, not the errors they raise, is the record of what
happened. A reached token, cost or turn limit refuses every later provider
call in its scope, and each owner (an `apply_limits()` scope, the sample)
raises its own exceeded limits when it ends normally, so a limit error that
some handler swallows usually comes back one step later. Under a cost limit,
a call to a model with no price of its own is refused before dispatch.

Together these rules let a runtime that runs several agents catch the
sample's limit error, stop its agents in an orderly way, and re-raise it.

User documentation: [Limit Errors](../docs/setting-limits.qmd#limit-errors),
[Scoped Limits](../docs/setting-limits.qmd#scoped-limits) and
[Agent Limits](../docs/setting-limits.qmd#agent-limits) in Setting Limits,
and the turn and cost limit sections there. Calls that report no usage under
a cost limit are covered by
[cost-limit-unreported-usage.md](cost-limit-unreported-usage.md).

## Why

inspect_swarm builds its cost caps, cost shares, member limits and stop
levers as nodes in Inspect's limit trees. A runtime like that needs limits
of different kinds, entered at different depths and in different tasks, to
behave predictably together. Without a single rule, each interaction is a
case of its own:

- **Kinds have no order between them.** Inside one tree the outermost
  reached node raises, but trees do not know about each other. Checking one
  kind before another makes a call that crosses an inner token limit and an
  outer cost limit end on the inner one, and the outer limit waits for the
  next call.
- **Reducing several limits to one loses one.** A task group, a bridge
  that keeps one limit, or a tool that picks one leaf drops the others. If
  the inner limit survives, its owner catches it and continues while an
  outer budget is spent; if the outer survives, an inner owner never learns
  its own limit was reached.
- **Limit errors are consumed by code that does not own them.** A tool that
  maps every limit error to a tool error hides a sample limit from the
  sample until the next model call, and if none follows, the sample
  completes with no limit recorded.
- **Unpriced calls cannot be metered.** A model with no cost data adds
  nothing to a cost limit, so it can be called without bound under one.

The aim is a small set of rules a consumer can rely on.

## How it works

### The rules

1. **Trees, entry numbers and scope markers.** Token, cost, turn and message
   limits are nodes of per-kind trees (`_Tree` in
   [`util/_limit.py`](../src/inspect_ai/util/_limit.py)), and entering one
   stamps it with a global entry number, increasing across kinds and tasks.
   Every node of all six kinds also records the scope markers current when
   it is entered (`limit_scope_marker()`, `entered_inside()`). Each
   `apply_limits()` scope, tool call, handoff and bridged host tool opens a
   marker that tasks started inside it inherit and nested scopes keep, so a
   node entered in an inner scope is inside every enclosing scope. Sibling
   tasks keep their common enclosing scopes, but a node is outside any scope
   opened only in another sibling.
2. **Record, then check.** After a provider call, Inspect records the call
   into every token and cost node that meters it, and a generation's turn
   into every turn node, then runs one check. Before each model attempt
   (each `generate()` or native compaction attempt of the model layer) it
   runs the same check with `>=` in place of `>`. A provider's own
   continuation requests within an attempt (Anthropic's pause-turn chain,
   Google's continuation and malformed-function-call retry loops) belong
   to that admitted attempt: they are not checked one by one, and their
   usage is checked when it returns. A native cache hit is served before
   the pre-dispatch check ("Recording and checking").
3. **One check.** The check walks the token, cost and turn trees root to
   leaf, skipping suspended kinds, and raises every node that has been
   reached, as one error. After a call it uses `>`, so an outer node the
   call only brought to its budget raises at the next pre-dispatch check.
   Message limits keep their own check.
4. **Combine, don't choose.** Wherever several limit errors meet, Inspect
   raises or records one combined `LimitExceededError` whose `limits` lists
   all of them. The order only sets the combined error's primary fields;
   it never decides who handles the error.
5. **A suspended kind is invisible.** Inside `suspend_token_limit()`,
   `suspend_turn_limit()`, `suspend_cost_limit()` or `suspend_limits()`,
   limits of that kind neither record nor check the calls made in the
   block, including nodes entered inside it, and the unpriced-model refusal
   (rule 9) does not apply while cost is suspended. Message limits are
   still checked.
6. **The owner handles its error, all of it.** Code turns a limit error
   (bare, combined, or a group of limit errors) into a message, a tool
   error, a reply or a return value only when it owns every limit in it.
   Otherwise the whole error propagates.
7. **Each owner checks its own limits at exit.** A limit error that reaches
   its owner stands. When an `apply_limits()` scope ends normally, it raises
   the token, cost and turn limits it entered that are exceeded; the sample
   does the same for its own limits once all its work has joined.
8. **The bridge keeps the limits it does not own.** A sandbox bridge keeps
   every limit its generation requests reach, and the limits of a host-tool
   error the call does not own. Once it has kept one, no later request runs
   a model call or a tool, and it raises their combined error when the agent
   has unwound.
9. **A cost limit refuses an unpriced model.** While a cost limit with a
   budget is active and cost is not suspended, a call to a model with no
   cost data of its own is refused before dispatch.

Rules 3 and 7 make node state the record of limits. A swallowed token, cost
or turn limit error costs time, not budget: the next call under the limit
that would reach a provider is refused before dispatch, and if no limit error reaches the limit's owner,
that owner's exit check finds it if it is exceeded. The cases where neither
happens are listed once, under "Recovery boundaries". Inspect's own error
paths (rules 4, 6 and 8) are shaped so that the right owner hears of every
limit reached, not so that every error survives every handler.

### Combined errors

`LimitExceededError` takes an optional keyword-only `limits` argument and
exposes a `limits` property: every limit the error stands for, `[self]` for
one limit. A combined error lists each limit once (one per source node,
combined members flattened), ordered by entry number, the earliest first,
then the limits with no entry number (a time or working limit, or an error
with no `source`) in arrival order. Its type, value, limit, message and
source are the first one's (its *primary* fields). `EvalSample.limit`, the
error `run()` returns, a tool or handoff error's text and inspect_swarm's
`ended_by` read those primary fields. Nothing serialized becomes a list.

Building a combined error raises nothing and emits no event; each node that
raised emitted its own `SampleLimitEvent`. The errors it was built from
become its `__cause__` (an exception group), so a `TerminateSampleError` in
any member's history is still found by `find_control_flow()` on the
combined error, including when `run()` returns it and the caller raises it
later. A caller that keeps the returned error without raising it (as
deepagent's dispatchers do when they turn it into a result string) ends
that termination there.

The helpers are in `util/_limit.py`: `combined_limit_error()` turns a limit
error or a group into one error, and `first_or_combined_limit()` reduces a
group to its first leaf, or to the combined error of all its limits when
that first leaf is a limit. The sites that reduce a group by its first leaf
keep that rule for a leading non-limit error and combine the group's limits
when the first leaf is a limit: the sample runner
(`_task_run_sample_attempt()` in
[`_eval/task/run.py`](../src/inspect_ai/_eval/task/run.py)), the bridge's
response filter (`_apply_response_filter()` in
[`agent/_bridge/util.py`](../src/inspect_ai/agent/_bridge/util.py)) and
the bridge's unwind. Each site keeps its existing ranking of limits against
non-limit errors; only several limits are combined instead of reduced to
one.

Generic first-error reductions are not limit-aware: `tg_collect()` and
`unwrap_exception_group("first")` still raise a group's first member, and
`decisive_sentinel_exception()` still reduces errors escaping a sentinel
monitor, whose calls can reach only a message limit ("Policy calls"). A
limit such a reduction drops stays reached in node state.

The sample's own limits are entered first (token, cost, message, turn, time,
working), so a call that crosses both the sample's token and cost limits
raises an error whose primary fields are the token limit's, with the cost
limit in `limits` too.

### Recording and checking

`record_and_check_model_usage()` in
[`model/_model.py`](../src/inspect_ai/model/_model.py) records a call, then
calls `check_limits()` once. Every model call goes through it:

- **A generation** records its usage and its turn, then checks, in the
  retried inner call, before usage hooks, telemetry and the cache store see
  the output. A generation that crosses any token, cost or turn limit
  therefore reaches none of them, and a generation that crosses a child
  limit still counts as a turn of every enclosing turn limit. The active
  sample's turn count, which the control channel reports, includes the turn
  that tripped a limit.
- **A cache hit** records its turn, then checks, and is never refused
  before it is served: it records no usage, so it raises a token or cost
  limit only when one is already exceeded.
- **Native compaction** (`Model.compact()`) records the usage it returns
  and no turn, then checks.
- **A sentinel sidecar's recovery of a failed call as a refusal**
  (`refusal_after_error()`, reached from `Model._generate_prepared()` after
  Inspect stopped retrying) records and checks only when the sidecar
  supplies billed usage, and records no turn. A refusal recovered inside the
  generation itself is recorded as an ordinary generation, its turn
  included.

The pre-dispatch check (`_check_limits_before_dispatch()`) runs the same
check with a limit at exactly its budget counted as reached, so equality
refuses dispatch. It runs on every generate and compaction attempt, after
the cache lookup, so a request that waited for a connection
slot, the pause gate or a retry while another call reached a limit is
refused with every limit reached at that moment. The sandbox bridge runs it
at the start of every generation request as its admission check; host-tool
requests have no such check ("The sandbox bridge").

`turn_limit(N)` allows N generations: the (N+1)th is refused before it is
dispatched with "Turn limit reached" (decision: Ransom, 2026-11-12), and
native compaction and bridged generation requests are refused once a turn
limit is
reached.

`check_token_limit()`, `check_cost_limit()` and `check_turn_limit()` remain
per-kind checks for where one value changes (the `TaskState.token_limit` and
`cost_limit` setters) and for the checkpoint restore ("Checkpoints").

Message limits check only the innermost message node, against the length of
the conversation being checked (`check_message_limit()`), at the start of
`generate()` and on every append to a limited conversation. A message limit
and a reached token limit at the same `generate()` raise the message limit
first; the token limit stays reached and refuses the next dispatch.

Tests: `tests/util/test_limit.py` and the per-kind
`tests/util/test_limit_*.py` files, and `tests/test_sample_limits.py`.

### Suspension

Approval (`approval/_apply.py`), tool result review (`review/_apply.py`),
in-process sentinel dispatch (`_sentinel/_dispatch.py`) and the wait for a
sentinel sidecar's result run under `suspend_limits()`, which suspends cost,
token, turn and working limits. Their model calls record into and are
checked by no token, turn or cost limit, are not subject to the
unpriced-model refusal, and are still recorded in model and role usage and
in the sample's reported cost. A consumer's own check on a node of a
suspended kind (such as an inspect_swarm stop gate) is skipped with it.
Message limits stay active under suspension (decision: Ransom, 2026-11-17).

### Ownership

A limit error is owned by a scope or call only when every limit in it
(every member of `limits`) is its own.

**`apply_limits()` and `run()`.** `apply_limits()` handles an exception
escaping its body in one test, a *covered exit* (`_covered_limit_error()`):
every leaf is a `LimitExceededError`, and every limit in it is one of the
scope's own limits (of any kind, a time or working limit included) or a node
entered inside the scope (rule 1). A sourceless limit is never covered. On a
covered exit `limit_scope.limit_error` is the combined error and, with
`catch_errors=True`, the exception is swallowed; with `catch_errors=False`
(`as_tool()`, `as_solver()`, handoffs) it propagates unchanged, a group as a
group. Anything else propagates unchanged: an unrelated error, a
termination, a cancellation, or an error holding any enclosing, sibling or
sourceless limit, even beside the scope's own.

A caught error is always returned, never dropped. `run()`
([`agent/_run.py`](../src/inspect_ai/agent/_run.py)) with a `limits` list,
empty or not, returns `(state, error)` and reads the scope's error after the
block, so an error raised by the exit check is returned rather than lost.
`run(limits=None)` returns only the state, so it enters its scope with
`catch_errors=False` and every limit error propagates. A deepagent
background subagent (`_run_background()` in
[`agent/_deepagent/agent_tool.py`](../src/inspect_ai/agent/_deepagent/agent_tool.py))
catches only when it has limits of its own, matching `_dispatch()`, which
calls `run(limits=None)` for a subagent without limits; one with limits
reports a limit entered inside it as its `stopped` result.

**Tool calls, handoffs and bridged host tools.** A call enters no limits of
its own. A limit is the call's own when it was entered inside the call (its
node carries the call's scope marker), when it is a message limit (it
measured the call's own conversation, whichever node raised it), or when it
has no source (decision: Ransom, 2026-11-23). `owned_by_call()` in
[`model/_call_tools.py`](../src/inspect_ai/model/_call_tools.py) is the
test, and the call maps an error it owns as a tool error always has; an
error it does not own propagates whole.

- **Native tools.** `decisive_tool_exception()` returns, for a group whose
  deciding leaf is a limit, the combined error of every limit in it (a
  termination and an unexpected error still decide first). An owned error
  becomes the `limit` tool error, whose text names the primary limit. An
  error not owned is handled like a termination raised in a tool: its
  `ToolEvent` is completed, its siblings in the stage are cancelled, and it
  propagates out of `execute_tools()` as one combined
  `LimitExceededError`.
- **Handoffs.** `agent_handoff()` catches a bare limit error and re-raises
  one it does not own; an owned one keeps the handoff result (the
  handed-off agent's new messages followed by an "exceeded its <type>
  limit" message, with the primary type). A group propagates through the
  handoff's `apply_limits()` unchanged and reaches the enclosing tool's
  test.
- **Bridged host tools.** `_raised()` in
  [`agent/_bridge/sandbox/host_tool.py`](../src/inspect_ai/agent/_bridge/sandbox/host_tool.py)
  applies the same test. Either way the scaffold receives the mapped
  `ToolError` text; the limits of an error the call does not own are added
  to the bridge's kept limits ("The sandbox bridge").

The mapping covers the errors that reach the call's own handler: its body's
and its approver's. A message limit inside a tool stays a tool error even
when it is the sample's, so the calling agent can recover; but when a
message limit and a foreign token, cost or turn limit meet in one error, the
call does not own all of it, and the whole error propagates. `apply_limits()`
owns only the message limits it, or a node inside it, entered: a `run()`
agent is not a tool call, and the sample's message limit reached in its
conversation is the sample's.

**Why message limits count as a tool's own.** Token, cost and turn usage
only grows, so a tool error that hid a foreign one would only delay it to
the next provider call. A message limit measures one conversation's length and
accumulates nothing: reaching it inside an `as_tool()` agent means that
sub-conversation got too long, not that the sample is out of budget.

**Policy calls.** Approval, tool result review and sentinel monitors run
model calls of their own around a tool or generation. An approver runs
inside the tool call before the body, so its error is mapped with the
body's. An in-process sentinel wraps an error escaping a monitor or protocol
in `SentinelFailure`, unwrapped where it always was, and a result-review
error propagates out of the call after the tool has run; the call maps
neither. Once policy handling has left a bare limit error, the rules apply
to it as to any other. Because these calls run with token, turn and cost
suspended, the only limit their own model calls can reach is a message
limit; limits that policy code enters itself (a `time_limit()` in a review
callback) are ordinary nodes.

**The sample runner** records an escaping limit error, reduced with
`first_or_combined_limit()`, as the sample's limit, `EvalSample.limit` from
its primary fields. A group whose first leaf is not a limit goes to error
handling, so an error outranks a limit there. Terminations, operator
interrupts and limits delivered by cancellation (the working limit, or a
limit a sandbox service routes to the sample with
`ActiveSample.limit_exceeded()`) keep their own handling.

Tests: `tests/util/test_limit.py` (`apply_limits()` and `run()`),
`tests/tools/test_call_tools.py`, `tests/agent/test_agent_execute.py`
(`as_tool()` and handoff nesting), `tests/agent/test_agent_handoff.py`,
`tests/tools/test_tools_bridge.py`.

### The owner's exit check

A limit error that reaches its owner stands: `apply_limits()` and the sample
runner record the error they receive and do not compare it with node state
(decision: Ransom, 2026-11-16). The exit check covers the other case, where
no limit error reaches the owner because a handler swallowed it. It raises
each of the owner's own token, cost and turn nodes that is exceeded (`>`,
under the budget in force at exit), combined (`check_limits_at_exit()`).
Message limits are not checked: they keep no state.

- **`apply_limits()`**, on a normal return, checks the limits it was given,
  and no enclosing ones (decision: Ransom, 2026-11-17). One that raises is
  caught when `catch_errors=True` and propagates otherwise, as if raised in
  the body.
- **The sample** checks its token, cost and turn limits
  (`check_sample_limits_at_exit()`) after its task group has joined, so
  usage that `background()` work recorded in its cancellation cleanup
  counts, and only when its solvers returned normally and the attempt is not
  a resume for scoring. It reads the limits from the roots of the trees, as
  `sample_limits()` does, not from the nodes on `TaskState`, which a solver
  can replace.

The check is strict: a sample that used exactly its token budget, or took
exactly its N turns, and returned is not recorded as limited (decision:
Ransom, 2026-11-19).

**Plain `with` blocks** (`with token_limit(...)` entered directly) get no
exit check (decision: Ransom, 2026-11-17). Their author may catch the
block's error inside it on purpose, which an exit check would raise again,
and inspect_swarm enters its member nodes this way and handles their errors
itself. While the block is open its reached limit refuses every provider
call under it. An author who needs the outcome either way reads the node after the
block (`limit.usage` against `limit.limit`) or uses `apply_limits()`.

**A resume for scoring** restores a spent budget on purpose and runs no
agent work, so the runner skips the sample's exit check on that attempt
(`_task_run_sample_attempt()`), and the `apply_limits()` scope around the agent checks only its own limits.
Pre-dispatch checks still apply: a call made under a spent restored root is
refused.

Tests: `tests/util/test_limit.py`, `tests/test_eval.py`,
`tests/agent/test_agent_overflow_compaction.py`,
`tests/checkpoint/test_sample_runtime.py`.

### The sandbox bridge

The bridge's request handling is `_forward_provider_errors()` in
[`agent/_bridge/sandbox/service.py`](../src/inspect_ai/agent/_bridge/sandbox/service.py),
its kept limits are `SandboxAgentBridge.keep_limits()` in
[`agent/_bridge/sandbox/types.py`](../src/inspect_ai/agent/_bridge/sandbox/types.py),
and the raise at unwind is `_error_after_unwind()` in
[`agent/_bridge/sandbox/bridge.py`](../src/inspect_ai/agent/_bridge/sandbox/bridge.py).

- **Admission.** Each generation request first runs the pre-dispatch check,
  so a newly reached token, cost or turn limit raises and is kept. Then, if
  the bridge has kept any limit, the request gets the kept error's reply
  with no compaction, filter or generation, whatever is suspended, so a
  kept message limit still refuses a fresh request with a shorter prompt.
- **Failures.** A termination is handled as for any bridged request. A
  sample failure (a sentinel sidecar's, or an `UnmeteredCallError`) fails
  the sample through `bridge.request_fail()`, selected ahead of any limit in
  the same group. Otherwise every limit the request's error holds is kept
  (a group of only limits and refusals led by a refusal still fails with
  the refusal), other errors in the group are logged, and the scaffold gets
  the combined kept error's reply.
- **The kept limits.** The bridge keeps every limit its generation requests
  reach. From a host tool it keeps only the limits of an error the call does
  not own ("Ownership"): an owned error stays a tool error and later
  requests go on. Kept errors accumulate, once per limit node; none is
  replaced or dropped.
- **Host-tool requests** run no pre-dispatch check. They are refused once a
  limit is kept: nothing the call would run (the tool, its input
  validation, any model call of its own) runs, and the scaffold gets a
  `limit` tool error
  ([bridge-host-tool-events.md](bridge-host-tool-events.md#errors-limits-and-cancellation)).
  A host-tool request made after a limit is reached but before the bridge
  keeps it still runs its tool; the tool's own model calls that would reach
  a provider are refused by the reached limit as any call is (a native cache
  hit is served at exactly a token or cost budget, as under "Recording and
  checking").
- **At unwind.** `sandbox_agent_bridge()` raises the kept limits only once
  the agent has unwound or returned. Limit errors the agent unwound with
  are added to them, so a kept cost limit owned by an enclosing `run()` and
  an escaping sample token limit both reach their owner. With nothing kept, a group led by a
  limit is reduced to the combined error of its limits. A termination, a
  requested sample failure and a pending enclosing cancellation decide
  ahead of the limits; a cancellation delivered first drops them, and node
  state and the exit checks then carry them.

**After a limit is kept**, this is what still runs:

- every new generation and host-tool request is refused at entry and runs
  no model call or tool (a host-tool request's ordinary server, tool, depth
  and grant rejections still come first);
- a generation request admitted before the limit was kept makes its
  remaining model attempts under node state alone: each that would reach a
  provider refuses a reached token, cost or turn node on its own path (a
  native cache hit is served at exactly a token or cost budget, still
  raises one already exceeded and counts its turn), and each checks its own
  conversation's message limit, so it continues when the kept limit is a
  message limit, a sourceless limit, or a limit entered only on another
  request's path (decision: Ransom, 2026-11-19);
- a host tool admitted before then runs on, and its child `run()` agent can
  keep generating until its own limits or a reached limit on its path stop
  it;
- suspended approval, review and monitor calls for admitted work run under
  suspended token, cost, turn and working limits; message limits and time
  limits still apply to them;
- a kept limit whose budget a `limit` setter or a live override has since
  raised no longer refuses admitted work; the entry refusal still uses it.

Spend after a kept limit is bounded by the work already in flight
(including provider continuations within an admitted attempt) and the
limits on its own path. Because kept limits accumulate, the order in which
requests reach them does not change what the bridge raises, and a bridge
inside a tool hands the tool's ownership test every limit it kept.

Tests: `tests/agent/test_bridge_provider_errors.py`,
`tests/tools/test_tools_bridge.py`.

### Unpriced models

Under a cost limit, a call to a model with no cost data of its own is
refused before dispatch (decision: Ransom, 2026-11-12), with one error and
no mark on any limit (decision: Ransom, 2026-11-17).

**When.** In `_check_limits_before_dispatch(model)`, after the limit check:
the call is refused when `under_cost_limit()` (cost is not suspended and an
active cost node has a budget that is not `None`) and the called model has
no cost data of its own (`unpriced_model_message()`). It runs per attempt,
for `generate()` and native compaction, for any model. It does not run at
bridge admission, where a request may be served from the cache or by a
filter without a provider call, nor for a cache hit. Cost nodes with no
budget (inspect_swarm's meters and levers) do not trigger it.

**Routers need their own price.** The test reads only the called model's
cost data, not the serving models a provider reports (decision: Ransom,
2026-11-17). A router such as `openrouter/auto`, an Azure deployment name, a
Bedrock routing or inference-profile name, a Fireworks router or a LiteLLM
alias with no called-model price is refused under a cost limit until it has
a price of its own ([Model Cost](../docs/setting-limits.qmd#model-cost)). Its
calls are still priced from their serving models where those have
cost data, with the router's own price as the fallback
(`model_usage_cost()`). A priced model whose provider reports an unpriced
serving model is priced at the called model's rates with a warning.

**At start.** `resolve_model_costs()` in
[`model/_util.py`](../src/inspect_ai/model/_util.py) requires cost data for
each task's own model when the task has a cost limit, so the common
misconfiguration fails before any sample runs. It does not check model-role
models: a role may serve only suspended calls (a sentinel's `monitor`
role, an approver), and neither the role's name nor the start-time check
says how it will be used. An unpriced role model called unsuspended under
the limit is refused at that call.

**The error.** `UnmeteredCallError`, a `PrerequisiteError` defined in
`util/_limit.py`. Its message names the model and how to price it; the
start-time check uses the same text. It is raised before the request is
sent, so nothing is spent, and `Model.should_retry()` never retries it as a
model attempt. A sample with `retry_on_error` is still retried. It is not a
`LimitExceededError`, so no limit owner catches it: native tools do not map
it, a bridged host tool treats it as an unexpected error, a bridged
generation fails the sample through `bridge.request_fail()`, and at the
sample runner the sample fails with it. Nothing is marked, so code that
catches it and calls the same model again is refused again, with nothing
spent. The same error refuses a reply without usage under a cost limit
([cost-limit-unreported-usage.md](cost-limit-unreported-usage.md)).

After a call, the check runs whatever the call's cost. An unpriced call that
is admitted (cost suspended, or no budgeted cost node) records whatever cost
`model_usage_cost()` resolves into the sample's usage and into every
unsuspended cost node, so a node whose own check raises without a budget,
such as an inspect_swarm lever, raises after such a call.

Tests: `tests/util/test_limit_cost.py`, `tests/model/test_model_info.py`,
`tests/test_eval.py`, `tests/test_enqueue_task.py`,
`tests/agent/test_bridge_provider_errors.py`.

### Checkpoints

A checkpoint stores only the sample roots' token usage, cost and turns, with
the elapsed and working time (`dump_sample_runtime()` in
[`util/_checkpoint/sample_runtime.py`](../src/inspect_ai/util/_checkpoint/sample_runtime.py));
scoped limits (`run()`, a swarm's nodes) are entered fresh by the resumed
agents. `restore_sample_runtime()` assigns the stored values to the roots
rather than adding them (decision: Ransom, 2026-11-18). Work the attempt
charged before the restore (start hooks, solvers before the agent) is
overwritten, so a limit it reached and swallowed can be reopened: a resume
can spend about one extra budget at worst, per entry of the checkpointer.

A normal resume over a spent budget lets the agent restore its tracked
state, then raises a `LimitExceededError` to the limit's owner as any limit
error does (the checkpointer, in
[`util/_checkpoint/checkpointer_impl.py`](../src/inspect_ai/util/_checkpoint/checkpointer_impl.py)).
A spent time or working budget is reported this way too, not by
cancellation. The restore checks token, cost, turn, working and time in that
order, and the first kind that fails raises alone: the one exception to
combined checking. A restored token, cost or turn limit at exactly its
budget refuses the next call that would reach a provider; at a token or
cost budget a native cache hit still goes through, while a turn limit
counts it. The message limit is not checked at restore;
a restored conversation longer than it raises when the agent assigns it to
its state. A resume for scoring restores reported usage and checks nothing.

Tests: `tests/checkpoint/test_sample_runtime.py`.

### Other limit kinds

- **Time.** No entry number; its node records the scope marker, so a time
  limit entered inside a `run()` scope or a tool call is that owner's. It
  raises where it was entered, from its cancel scope's exit, and
  `apply_limits()` catches it there as its own. In a combined error it
  comes after every limit with an entry number.
- **Working.** No entry number; records the scope marker. The sample's
  working limit is enforced by the monitor's cancellation. A scoped
  `working_limit()` inside a sample's solvers is checked by the same monitor
  and, like a time limit, cancels its block and raises its
  `LimitExceededError` where it was entered, so the scope that entered it
  (an `apply_limits()` or `run()` scope, a tool call) owns it. Outside a
  sample (a standalone `run()`, a script) it enforces wall-clock time
  directly. Where it may be entered within a sample, and where it is not
  enforced, are in `working_limit()` and `monitor_working_limit()` in
  `util/_limit.py`, `tests/util/test_limit_working.py` and Working Limit
  under [Scoped Limits](../docs/setting-limits.qmd#scoped-limits).
- **Message.** Ordered by entry number like token, cost and turn limits,
  with its own check, and out of the owners' exit checks.

## Guarantees and limits

### What a runtime can rely on

For a runtime such as inspect_swarm, which runs several agents inside the
sample's limits, Inspect guarantees the following, given one prerequisite.

**Prerequisite: the runtime owns its agents' tasks.** Limit errors travel
with tasks, not with the trees. Work started with `background()` runs in
the background target in effect, by default the sample's task group, and its
errors go to the sample runner, not to the `run()` or runtime that started
it, even though it inherits their limits; deepagent's default background
children run there and can end the sample with a limit of the parent's
`run()`. A runtime whose agents' background work must report to it installs
its own target for that scope (`background_target` in
[`util/_background.py`](../src/inspect_ai/util/_background.py)), as
inspect_swarm does for each member.

1. **A sample limit reaches the runtime.** A sample token, cost or turn
   limit that raises for any of its agents' model calls, native or bridged,
   in a tool, a handoff, a subagent or a filter, reaches the runtime as a
   `LimitExceededError` whose `limits` include the sample node's error, bare
   or in a group. No Inspect code between the call and the runtime converts
   it, except the handlers that catch every exception (MCP sampling and the
   others under "Not this design"), and no other limit reached with it
   removes it, while it remains the
   deciding outcome under each site's ranking of limits against other errors
   (a termination, an unexpected tool error, a response-filter group mixing
   it with an ordinary error, or a sample failure the bridge selects decides
   first). Rule 3's exceptions apply: a call that only brings the sample
   limit to its budget raises it at the next pre-dispatch check, or not at
   all if no call follows, and a message limit is checked first. A limit
   one of those handlers swallows relies on a later dispatch or the owner's
   exit check ("Recovery boundaries"). For a bridged agent the error arrives
   when its CLI exits.
2. **A reached limit stays reached under its current budget.** Within the
   attempt, every later model attempt under the node that would call a
   provider, including the runtime's own model calls, native compaction and
   bridged generation requests, is refused with its error or one holding it and every
   other node since reached. A native cache hit is not refused before it is
   served: it records a turn and no usage, so it raises an exceeded token or
   cost limit and a turn limit it takes past its budget, but passes a token
   or cost limit at exactly its budget. The bridge's admission check refuses
   a generation request at the budget whatever it would be served from; a
   host-tool request is refused only once the bridge has kept a limit.
   Suspended approval, review and sentinel calls are not refused. Raising or
   removing the budget (a `limit` setter, a live override) lets dispatch
   through again, except at a sandbox bridge that has already kept the
   limit, which refuses new requests until it unwinds. Attempts already
   admitted complete, with any provider continuations, are recorded, and
   run the post-call check against the nodes' current totals, raising every
   node past its budget whichever call put it there; a call that adds no
   usage has no exemption. A failed call that a sentinel sidecar recovers
   as a refusal after Inspect stopped retrying records and checks only
   billed usage it supplies.
3. **The runtime may hold the error.** It can catch it, stop its agents,
   write its ledger and re-raise it, bare or in a group whose first leaf is
   a limit error; the runner records the combined error's primary fields
   as the sample's limit. During the stop no unsuspended provider call can
   succeed under the reached limit (only a cache hit under a token or cost
   limit at exactly its budget is served), so the runtime's final step must
   make none.
4. **Losing it is not silent.** When the solvers return normally, the
   sample's exit check records the sample limits exceeded at exit, after
   background cleanup, covering a runtime or a cancelled bridged agent that
   dropped the error. An exit decided by a non-limit error, a termination
   or an operator interrupt keeps that outcome.
5. **No unpriced model runs under an active cost limit.** While cost is not
   suspended and an active cost node has a budget, no model without cost
   data of its own is dispatched.

A runtime that subclasses the private node classes must keep its
`_check_self()` overrides' signature in step with the base class's, since the
combined and pre-dispatch checks call them, and must decide ownership over every member of `limits`,
not by `source` alone, which names only the primary limit. A runtime can ask a
token, cost or turn node for a snapshot of the base class's limit decision on
its current usage and budget, without raising it or logging an event, through
its `_reached(raise_for_equal)`: it returns the `LimitExceededError` the base
`_check_self(raise_for_equal)` would build at that moment (same comparison,
type, value, limit, message and source), or `None`. An override of
`_check_self()` may apply more policy, which `_reached()` does not report. A
token formula's metering failure propagates from `_reached()` as from
`_check_self()`, for example the `ValueError` of a division by zero or a
non-finite result. The base `_check_self()` logs the `SampleLimitEvent` for
that error and then raises it with the limit read again after the event is
delivered, and for cost and turn the value too; the token value and the
message stay as the snapshot measured them. A transcript subscriber that
changes the node during delivery is therefore reflected in those fields. If a
subscriber clears the budget during delivery, the check fails with
`TypeError` before visiting later nodes.

The sample's time limit (a cancel scope) and working limit (a sample-wide
cancellation) are outside these guarantees: they end the sample by
cancellation, which the runtime cannot hold, except when a checkpoint
restore finds either already spent.

Message limits are per conversation. A sample message limit reached in a
member's own conversation outside a tool or handoff reaches the runtime like
any foreign error. Inside a tool or handoff, alone, it stays a tool error or
handoff message; beside a foreign token, cost or turn limit the whole error
propagates. Likewise a member whose requests reach both the sample message
limit and its own `run()` budget raises an error `run()` does not own, so
the runtime, or the runner, receives both.

### Recovery boundaries

Within an attempt, a token, cost or turn limit error that a handler swallowed
(such as MCP sampling, which returns it to the MCP server as a sampling
error) comes back at the next call under the limit that would reach a
provider, refused before dispatch, or, if the limit is exceeded, at its
owner's normal exit. Native cache hits return before the pre-dispatch check
and add no token or cost usage, so a token or cost limit swallowed at
exactly its budget does not come back at a cache hit; one already exceeded
still raises at the hit's post-call check, a turn limit still counts the
hit, and the bridge's admission check still refuses a generation request at
the budget. A limit can still be lost in these
cases, each with spend still bounded by the reached limit refusing later
provider calls under it:

- **A limit at exactly its budget** whose refusal was swallowed, with no
  later call that would reach a provider (for a token or cost limit, only
  cache hits after it): exit checks raise only exceeded limits. That is
  mainly a swallowed turn refusal (decision: Ransom, 2026-11-19: "if someone
  swallows a turn refusal I'm not too worried that it is unrecorded").
- **A plain `with` block**, which has no exit check (for example ReAct's
  forced-compaction fallback consuming the block's limit before the agent
  returns).
- **Background work that outlives its owner**: a scope's limit reached and
  swallowed by `background()` work after the scope's exit check. A caller
  that needs the outcome joins the work inside the scope.
- **A resume for scoring**, which has no sample exit check: a limit
  swallowed there by a start hook or `on_resume` is not recorded (decision:
  Ransom, 2026-11-17).
- **A checkpoint restore**, which assigns stored usage and can reopen a
  limit that work before it reached ("Checkpoints").
- **A raised or removed budget**: a node counts as reached only under its
  current budget.
- **Message limits** keep no state: a shorter conversation under the same
  limit can still dispatch.
- **An owner that does not end normally**: an exceeded limit swallowed
  before a later non-limit failure, termination or cancellation. So is a
  limit a checkpoint restore found spent when another error leaves the
  agent's checkpointer first; its `SampleLimitEvent` stays in the
  transcript.

A limit error that does reach its owner can leave out another limit reached
at the same time, because the error that arrives stands: a sibling's
in-flight call pushing another limit over during cleanup while the first
limit unwinds; `as_solver()`'s copy of the agent's messages, after the
agent's own limits have exited, raising the sample message limit with the
agent's token error as its context; and a spent restored limit displaced by
another error (decision: Ransom, 2026-11-16).

### Premises

- **Metered usage does not decrease.** The exit checks and pre-dispatch
  refusal rely on a reached limit staying reached. Turns only grow. Cost
  grows when every rate is finite and non-negative and every converted usage
  count is non-negative. Token usage grows when, in addition, the token
  limit's `type` formula does not decrease as `input` and `output` grow:
  `all`, `output`, `input` and non-negative weighted sums such as
  `(input * 0.1) + output` qualify. Inspect validates none of these.
- **An eval is not run inside an enclosing limit.** The sample's token, cost
  and turn limits are the roots of their trees, as `sample_limits()` and the
  checkpoint code assume. An eval run inside a caller's own scoped limit of
  one of these kinds has its exit check and checkpoint restore target the
  enclosing node.

## Decisions

- 2026-11-12: `turn_limit(N)` allows N generations and refuses the (N+1)th
  before dispatch.
- 2026-11-12: a cost limit refuses a call to an unpriced model rather than
  warning.
- 2026-11-16: failed attempts and calls cancelled in flight are charged
  only for the billed usage they report (native compaction that compacted
  nothing records the usage it returns), with the retry policy as their
  bound; no mark for possibly billed failures that report none.
- 2026-11-16: a limit error that reaches its owner stands; it is not
  reconciled with node state.
- 2026-11-16: a sentinel monitor's limit keeps the `SentinelFailure`
  handling.
- 2026-11-17: each owner checks only its own limits at exit; plain `with`
  blocks get no exit check.
- 2026-11-17: message limits stay active under suspension.
- 2026-11-17: an unpriced-model refusal is one error with no mark; routers
  need their own price.
- 2026-11-17: a limit swallowed during a resume for scoring is not recorded.
- 2026-11-17: failing calls that report no usage is its own design
  ([cost-limit-unreported-usage.md](cost-limit-unreported-usage.md)).
- 2026-11-18: a checkpoint restore assigns stored usage; the extra spend
  this allows is accepted and bounded by a caller's retries.
- 2026-11-19: the exit check is strict (`>`); a swallowed refusal at
  exactly the budget is an accepted loss.
- 2026-11-19: a bridged request admitted before a limit was kept continues
  under node state.
- 2026-11-20: every node of all six kinds records the scope marker; only a
  sourceless error carries none.
- 2026-11-23: a sourceless limit at a tool, handoff or host tool is the
  call's own.

## Alternatives considered

- **Check cost before token.** Swaps which kind is late; fixes nothing
  structurally.
- **Choose one limit at every reduction.** Innermost first lets an inner
  owner continue while an outer budget is spent; outermost first needs an
  order that every site must keep, puts message limits after budgets, and
  still records the sample's message limit nowhere when an inner budget
  limit wins. Combining lets ownership be one test over every limit.
- **Raise every reached limit as an exception group.** Loses nothing, but
  every consumer that catches `LimitExceededError` bare would have to learn
  groups.
- **One node carrying several kinds.** A new public API that still needs an
  order between nodes; entry numbers already give one.
- **One chain of every kind per execution context.** More mechanism than
  ownership (scope markers) and ordering (entry numbers) need.
- **`apply_limits()` checks every enclosing limit at exit.** Every scope
  would raise limits it does not own: a deepagent background child would
  end the sample with a parent limit the parent had caught.
- **Every node checks itself at exit.** Would raise errors a block's author
  caught on purpose and inspect_swarm's handled levers.
- **A non-strict exit check (`>=`).** Would record every sample that used
  exactly its budget as limited.
- **Carry every limit error intact to its owner.** The handlers that can
  catch one are open-ended; node state is the record instead.
- **Reconcile an escaped limit with node state at its owner.** Each attempt
  found another exit path to cover.
- **Restore adds to what the attempt charged.** A retried checkpointer
  entry would add the snapshot twice.
- **Exempt role models at start by name.** A role's name does not say how it
  is used; per-call suspension does.
- **Mark the cost limit when a call cannot be priced, or for failed
  attempts that may have been billed.** Needed a mark every check honours
  and ended samples on transient failures; refusing before dispatch spends
  nothing.
- **Admit a router priced by its serving models.** Would need to predict
  before dispatch whether the serving model is priced.
- **Route background work to the `run()` that started it.** Changes the
  sample-scoped lifetime that `background()` documents and deepagent relies
  on.
- **Warn about unpriced calls instead of refusing them.** The cost limit
  would not bound that spend.

## Compatibility

- **API.** `LimitExceededError.limits` and the constructor's keyword-only
  `limits` argument are public. Code that reads only the existing fields
  sees the primary limit. Code that decides whether a limit error is its own
  must look at every member of `limits`; matching `source` alone can swallow
  a foreign limit held beside its own
  ([Limit Errors](../docs/setting-limits.qmd#limit-errors)).
- **Logs.** `EvalSampleLimit`, `SampleLimitEvent` and the `EvalConfig` limit
  fields keep their shapes. A check that raises several nodes records one
  `SampleLimitEvent` for each. Log recovery takes the last limit event of
  the recorded type, so when several limits of one kind fire together, a
  recovered log can name a different one of them than the live run did.
  The checkpoint sample-runtime payload keeps its shape; combined errors,
  entry numbers and scope markers are not persisted. No
  generated TypeScript type is involved.

## Security

- **What reaches this code.** Usage numbers and prices from providers, which
  set how far a node advances, and requests and host-tool calls from a
  sandboxed CLI through the bridge, which are untrusted and can arrive in
  any number and order. No model output or tool argument decides precedence
  or ownership.
- **A sandboxed agent cannot change the outcome.** The trees, entry numbers,
  scope markers, kept limits and the ownership test live in the host process
  and depend only on which scopes host code entered. A CLI that floods
  requests after a limit is kept gets the kept error's reply with no model call or
  tool run. The kept set holds one entry per limit node (sourceless errors
  by identity). Work admitted before the first kept limit can add to it, and
  so can a later generation request's admission check when a limit is
  newly reached there (a lowered budget); that request still dispatches no
  model call. A host-tool request made before any limit is kept runs, as
  under "The sandbox bridge".
- **Error text.** A refused generation request's reply is the provider-error
  payload (`provider_error_payload()` in `agent/_bridge/_errors.py`): a
  status and the limit error's message, for a combined error the primary
  limit's; the built-in token, cost and turn checks put the current usage
  and the budget in that message. There are no structured limit fields. A
  host-tool request refused because a limit is kept gets a `limit` tool
  error saying the tool was not run and naming the kept primary limit's
  type and budget; a host tool that itself raises a limit gets the mapped
  `ToolError` text for the primary limit (`tool_call_error()`).
- **Spend.** The unpriced-model check runs on the model a bridged request
  resolves to, whatever name the CLI sent. Suspension is set by host code,
  not by a sandboxed agent or model output. Outside the cost bound are
  failed attempts that report no usage, calls cancelled in flight,
  admitted bridged work after a
  kept limit, and the unmetered cases in
  [cost-limit-unreported-usage.md](cost-limit-unreported-usage.md#guarantees-and-limits).

## Not this design

- Validating prices, converted usage, charges and token formulas (see
  "Premises"): a NaN or negative rate, a converter that subtracts cached
  tokens from input without a floor (OpenAI Completions, Responses, Grok),
  or a formula such as `input - output` can leave a reached limit that
  refuses nothing.
- An eval run inside an enclosing scoped limit: pointing the sample's exit
  check and checkpoint dump and restore at the nodes the runner entered
  rather than the tree roots.
- Where a policy call's error ends up. A sentinel stage's, tool result
  review's or approval's error takes routes that differ by stage and
  between native and bridged execution.
- `SampleLimitEvent` is emitted by every token, cost, turn and message node
  that raises, scoped or not, so the viewer shows an agent's limit as a
  sample limit. inspect_swarm subclasses nodes to avoid it.
- Ranking limits against non-limit errors in groups differs by site (tools
  rank unexpected errors first, the runner takes the first leaf).
- A public extension point for custom limit nodes (owner, message, no
  sample event), which inspect_swarm builds by subclassing private classes.
- The generic sandbox service's routing of a raw limit error to the sample
  with `ActiveSample.limit_exceeded()`, which ignores the error's owner.
  Only the human agent's service reaches it.
- Message limits' leaf-only check, which lets an inner `message_limit()`
  replace an outer one for a conversation.
- Handlers that catch every exception between a model call and its owner:
  ReAct's overflow recovery (`_handle_overflow()` in `agent/_react.py`),
  `CompactionAuto`'s native-to-summary fallback (`model/_compaction/auto.py`),
  hooks run through `_call_hook_safely()` (`hooks/_hooks.py`), MCP sampling
  (`sampling_fn()` in `tool/_mcp/sampling.py`, which returns any error to the
  MCP server as `ErrorData`), and `tg_collect()`'s first-error reduction.
  A limit error swallowed there surfaces at the next provider call under the
  limit or at the owner's exit check, except under "Recovery boundaries";
  an unpriced-model refusal swallowed there is refused again at the next
  uncached call to that model.
- Routing `background()` work to the `run()` or runtime that started it.
