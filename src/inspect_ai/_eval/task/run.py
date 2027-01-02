import contextlib
import sys
import time
from contextvars import Token
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from logging import getLogger
from pathlib import PurePath
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    NamedTuple,
    Protocol,
    Sequence,
    TypeAlias,
)

import anyio
from anyio.abc import TaskGroup
from typing_extensions import Unpack

from inspect_ai._control.eval_state import (
    finalize_eval,
    get_eval_state,
    mark_eval_retry_pending,
    record_sample_cancelled,
    record_sample_completed,
    record_sample_errored,
    record_samples_added,
    register_eval,
    set_sample_requeue,
    set_task_scoring,
    stable_task_id_for_eval,
    task_retry_abandoned,
)
from inspect_ai._control.pause import PauseGatedSemaphore, dispatch_model_name
from inspect_ai._display import (
    TaskCancelled,
    TaskError,
    TaskProfile,
    TaskSuccess,
    display,
)
from inspect_ai._display.core.display import TaskCancel, TaskDisplayMetric
from inspect_ai._eval.task.scan import Scanners
from inspect_ai._sentinel._config import SentinelProxy, SentinelRoot
from inspect_ai._sentinel._context import SentinelFailure
from inspect_ai._sentinel._scope import sentinel_scope, sentinel_solving
from inspect_ai._sentinel._sidecar._call import end_sidecar_sample
from inspect_ai._sentinel._sidecar._endpoint import Sidecar
from inspect_ai._sentinel._sidecar._state import (
    copy_sidecar_monitor_state,
    save_sidecar_monitor_state,
    sidecar_sample_stats,
)
from inspect_ai._sentinel._sidecar._stats import with_sidecar_stats
from inspect_ai._sentinel._sidecar._task import TaskFacts, init_task_sidecars
from inspect_ai._sentinel._stats import (
    init_unlogged_sentinel_stats,
    record_unlogged_sentinel_stats,
    sample_sentinel_stats,
    unlogged_sentinel_stats,
)
from inspect_ai._util._async import Wake, aexit_shielded_when, raise_unwrapped
from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem, get_async_filesystem
from inspect_ai._util.constants import (
    DEFAULT_EPOCHS,
    DEFAULT_MAX_CONNECTIONS,
    DEFAULT_MAX_CONNECTIONS_BATCH,
)
from inspect_ai._util.dateutil import datetime_from_iso_format_safe, iso_now
from inspect_ai._util.error import (
    exception_message,
    is_cancellation_message,
)
from inspect_ai._util.exception import (
    SampleRefusedError,
    TaskRetryAbandonedError,
    TerminateSampleError,
    TerminateTaskError,
)
from inspect_ai._util.json import to_json_str_safe
from inspect_ai._util.notgiven import NOT_GIVEN
from inspect_ai._util.registry import (
    has_registry_params,
    is_registry_object,
    registry_info,
    registry_log_name,
    registry_params,
    registry_unqualified_name,
)
from inspect_ai._util.working import (
    init_sample_working_time,
    sample_clock,
    sample_start_datetime,
    sample_waiting_time,
)
from inspect_ai._view.notify import view_notify_eval
from inspect_ai.dataset import Dataset, Sample
from inspect_ai.dataset._util import SampleIdEpoch
from inspect_ai.event._error import ErrorEvent
from inspect_ai.event._sample_init import SampleInitEvent
from inspect_ai.event._sample_limit import SampleLimitEvent
from inspect_ai.event._score import ScoreEvent
from inspect_ai.log import (
    EvalConfig,
    EvalError,
    EvalLog,
    EvalResults,
    EvalSample,
    EvalScore,
    EvalStats,
    HeadlineMetric,
)
from inspect_ai.log._condense import (
    SampleSerializationError,
    condense_event_calls,
    condense_sample,
    is_log_serializable,
    mark_attachments_resolved,
    resolve_event_calls,
    resolve_events_attachments,
)
from inspect_ai.log._file import (
    EvalLogInfo,
    eval_log_json_str,
    read_eval_log_sample_async,
)
from inspect_ai.log._log import (
    EvalPlan,
    EvalRetryError,
    EvalSampleLimit,
    EvalSampleReductions,
    EvalSampleSummary,
    EvalStatus,
    eval_error,
)
from inspect_ai.log._recorders.buffer.transcript_history_provider import (
    BufferTranscriptHistoryProvider,
)
from inspect_ai.log._recorders.streaming import (
    eval_retry_error_from_history,
    materialize_streaming_sample,
)
from inspect_ai.log._samples import (
    SampleCancelAction,
    active_sample,
)
from inspect_ai.log._sentinel_stats import SentinelStats, eval_sentinel_stats
from inspect_ai.log._tamper_evident import init_sample_record_writer
from inspect_ai.log._transcript import (
    DEFAULT_RESIDENT_TAIL,
    Transcript,
    TranscriptHistoryProvider,
    init_transcript,
    transcript,
    transcript_bounded_enabled,
)
from inspect_ai.model import (
    GenerateConfig,
    GenerateConfigArgs,
    Model,
    ModelAPI,
    ModelName,
)
from inspect_ai.model._assistant_internal import init_sample_assistant_internal
from inspect_ai.model._call_tools import decisive_sentinel_exception
from inspect_ai.model._model import (
    init_model_usage,
    init_role_usage,
    init_sample_model_data,
    sample_model_fallbacks,
    sample_model_usage,
    sample_role_usage,
)
from inspect_ai.model._model_output import ModelOutput, ModelUsage
from inspect_ai.scorer import Scorer, Target
from inspect_ai.scorer._metric import Metric, SampleScore
from inspect_ai.scorer._reducer.types import ScoreReducer
from inspect_ai.scorer._score import init_scoring_context
from inspect_ai.scorer._scorer import unique_scorer_name
from inspect_ai.solver import Generate, Plan, TaskState
from inspect_ai.solver._chain import Chain, unroll
from inspect_ai.solver._fork import set_task_generate
from inspect_ai.solver._solver import Solver
from inspect_ai.solver._task_state import sample_state, set_sample_state, state_jsonable
from inspect_ai.util._anyio import inner_exception
from inspect_ai.util._checkpoint._layout import (
    delete_eval_checkpoints_dir,
    delete_sample_checkpoints_dir,
    eval_checkpoints_dir_from_config,
)
from inspect_ai.util._checkpoint._resume_copy import copy_resume_payloads
from inspect_ai.util._checkpoint._source_seed import seed_from_source
from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint
from inspect_ai.util._checkpoint.checkpointer_factory import create_checkpointer
from inspect_ai.util._checkpoint.config import (
    CheckpointConfig,
    checkpoint_source_from_config,
    merge_checkpoint_configs,
)
from inspect_ai.util._checkpoint.resume import resolve_resume_checkpoint
from inspect_ai.util._early_stopping import (
    EarlyStop,
    EarlyStopping,
    EarlyStoppingSummary,
)
from inspect_ai.util._limit import (
    Limit,
    LimitExceededError,
    check_sample_limits_at_exit,
    first_or_combined_limit,
    monitor_working_limit,
    record_sample_limit_data,
    reset_sample_limit_data,
    token_limit_usage,
    turn_count,
)
from inspect_ai.util._limit import sample_working_limit as create_working_limit
from inspect_ai.util._limit import time_limit as create_time_limit
from inspect_ai.util._limit import turn_limit as create_turn_limit
from inspect_ai.util._limit_overrides import sample_limit_override_scope
from inspect_ai.util._sandbox import SandboxTimeoutError
from inspect_ai.util._sandbox.context import (
    sandbox_connections,
    sandbox_environments_context_var,
)
from inspect_ai.util._sandbox.environment import SandboxEnvironmentSpec
from inspect_ai.util._sandbox.limits import reset_sandbox_limits, set_sandbox_limits
from inspect_ai.util._span import span
from inspect_ai.util._store import init_subtask_store

from ..context import init_task_context
from ..task import Task
from .enqueue import TaskRecord, attempt_scope, get_run_queue
from .error import SampleErrorHandler, _should_eval_fail
from .generate import task_generate
from .images import (
    InputMediaPolicy,
    TaskInputMediaPlan,
    capture_task_input_media,
    materialize_sample_input,
    sample_without_base64_content,
    state_without_base64_content,
)
from .log import (
    TaskLogger,
    collect_eval_data,
    is_reusable_sample,
    plan_to_eval_plan,
)
from .results import eval_results
from .sample_source import (
    EnqueuedSample,
    HandleChannel,
    SampleEnqueuer,
    SampleSource,
    clear_sample_enqueuer,
    get_sample_enqueuer,
    register_sample_enqueuer,
)
from .sandbox import sandboxenv_context
from .scan import (
    resume_scan_previous_sample,
    scan_eval_sample,
    scanned_transcripts_for_resume,
)
from .scheduler import (
    DISCARDED,
    Discarded,
    SampleKey,
    SampleQueueHooks,
    SampleRequeue,
    SampleScheduler,
    _SampleRun,
)
from .store import DiskSampleStore, maybe_page_to_disk
from .task import task_score_names
from .task_source import TaskSource
from .util import (
    sample_id_filter,
    sample_limit_count,
    sample_messages,
    slice_dataset,
    task_run_dir,
)

if TYPE_CHECKING:
    from inspect_sentinel._integration import HostEndpoints

py_logger = getLogger(__name__)


@dataclass
class PreviousError:
    """Prior attempt of a sample that carries genuine error history.

    Unlike a clean reused `EvalSample` (which short-circuits the re-run),
    this signals that the sample must be re-run with its `error_retries`
    seeded from the prior attempt (see `_seed_error_retries`). This unifies
    task-level retries (eval-set / `retry_immediate`, which mint a fresh
    log per attempt) with sample-level `retry_on_error` so both surface a
    retry count and the prior errors on the surviving sample.

    Carries the full prior `sample`: the re-run's seeded `error_retries`
    are taken from it, and its record already sits in the retry attempt's
    log (seeded from the prior log) until the re-run supersedes it.
    """

    sample: EvalSample


@dataclass(frozen=True)
class InvalidatedPrior:
    """The prior sample was invalidated.

    Invalidation means the sample restarts from scratch: the re-run
    neither reuses the prior sample nor resumes from its checkpoints
    (the copied checkpoints are deleted — see `run_sample`).
    """


PriorResolution: TypeAlias = EvalSample | PreviousError | InvalidatedPrior | None
SampleLookup = Callable[[int | str, int], Awaitable[PriorResolution]]
PriorClassifier = Callable[
    [int | str, int, EvalSample | None], Awaitable[PriorResolution]
]


class SeedSource(NamedTuple):
    """How a retry attempt seeds its log from the prior attempt's samples.

    Set on an `EvalSampleSource` only once the prior log passed the reuse
    eligibility checks (see `eval_log_sample_source`), so `task_run` can
    seed the attempt's log before `log_start` — every prior record is then
    in the attempt's log from its first flush, whatever ends the attempt
    (see `design/retry-seeded-attempt-log.md`). `source` is the prior log's
    location (copied as bytes when the recorder's format matches, re-logged
    otherwise) or an in-memory prior log's samples (re-logged). `classify`
    resolves a seeded record read back from the attempt's own log — clean,
    errored, invalidated, or absent — the same way `EvalSampleSource.lookup`
    resolves one read from the prior source. `epochs` is the prior's
    configured epoch count.
    """

    source: str | list[EvalSample]
    classify: PriorClassifier
    epochs: int


class EvalSampleSource(NamedTuple):
    """A prior attempt's sample source.

    `lookup` resolves one planned `(id, epoch)` against the prior source (a
    log file or an in-memory log) to a reusable sample, carried error
    history, or an invalidated prior (checkpoint resume detection is
    separate — `run_sample` resolves it against this attempt's own
    checkpoint dirs). It is the fallback for an attempt whose log was not
    seeded (sample logging off, or no eligible prior); a seeded attempt
    reads each prior record from its own log and resolves it with
    `seed.classify` instead. Limited dynamic feeds copy selected prior records
    during admission, before that local lookup.
    `prior_checkpoints_dir` is the prior attempt's eval checkpoints dir
    (None when checkpointing was off or vetoed) — the source the startup
    copy replicates into this attempt's dir.
    `prior_created` is the prior log's `eval.created` (None with no prior
    log): the attempt's own `created` is made later than it, which keeps
    generated sample ids from repeating (see `dynamic_id_token`).
    `prior_eval_id` is the prior log's eval id: the eval a reused sample
    comes from (the tamper-evident store's start record holds it).
    `prior_score_scorers` maps each score name the prior log's header records
    to the name of the scorer that produced it, so a reused score is
    attributed to its producer whatever the task's scorers are now.
    """

    lookup: SampleLookup
    seed: SeedSource | None = None
    prior_checkpoints_dir: str | None = None
    prior_created: str | None = None
    prior_eval_id: str | None = None
    prior_score_scorers: dict[str, str] = {}


# Bound on concurrent checkpoint-dir probes/deletes in `run_sample` (a retry
# attempt resolves every planned sample's resume state at start, against a
# possibly remote checkpoint store).
CHECKPOINT_PROBE_CONCURRENCY = 25

# how many prior-sample lookups an *unseeded* retry attempt's reuse sweep runs
# at once (see run_sample's fallback branch): each is a remote read of the
# prior log, and every planned sample's run_sample starts at once
PRIOR_LOOKUP_CONCURRENCY = 25

# Units allocated for sample progress - the total units
# represents the total units of progress for an individual sample
# the remainder are increments of progress within a sample (and
# must sum to the total_progress_units when the sample is complete)
SAMPLE_TOTAL_PROGRESS_UNITS = 1

# How one (sample_index, epoch) run ended, as recorded by the eval's terminal
# counters (`record_sample_completed` / `errored` / `cancelled`). Reported via
# `SampleTerminalReporter`'s slot-release callback — unlike the run's return
# value, which conflates outcomes (an errored-but-scored sample returns its
# scores; a scoreless success returns None).
SampleTerminalOutcome = Literal["completed", "errored", "cancelled"]

# One sample run's scores, keyed by scorer name.
ScoresByScorer: TypeAlias = dict[str, SampleScore]


def _single_failure(ex: BaseException) -> bool:
    """Whether `ex` is an exception group that holds exactly one failure, through any groups nested in it."""
    if not isinstance(ex, BaseExceptionGroup):
        return False
    failures = 0
    pending: list[BaseException] = [ex]
    while pending:
        node = pending.pop()
        if isinstance(node, BaseExceptionGroup):
            pending.extend(node.exceptions)
        else:
            failures += 1
    return failures == 1


# A generated id for a dynamic sample added without one:
# dyn-<attempt token>-<admission counter> (see `dynamic_id_token`).


def dynamic_sample_id(token: str, counter: int) -> str:
    """The generated id of an attempt's ``counter``-th anonymous dynamic sample.

    The counter is zero-padded to 4 digits, so ids sort in admission order
    as strings (as ``sort_samples`` and the viewer compare them) up to 9,999
    admissions per attempt; later ones stay unique but sort out of order.
    """
    return f"dyn-{token}-{counter:04d}"


def dynamic_id_token(created: str) -> str:
    """The attempt's token for generated sample ids: its ``eval.created`` second in base 36.

    ``created`` is the timestamp the log file name is built from, to the
    second. A retry attempt's ``created`` is always later than its prior
    log's (see ``TaskLogger``), and every generated id in the prior log or
    its checkpoints, including those carried from earlier attempts, has a
    token at or below the prior's ``created``. A generated id therefore
    never repeats in a later attempt, so retry reuse and checkpoint resume
    (keyed on ``(id, epoch)``) never match it, and a retry's ids sort after
    the prior attempt's while the token keeps its width (6 characters until
    2039).

    Explicit ids are not checked against this shape. An explicit id such as
    ``dyn-<later token>-0001`` can be taken for a later retry's generated id,
    and that retry can reuse its record or checkpoint (accepted: Ransom,
    2026-11-04).
    """
    token = int(datetime_from_iso_format_safe(created).timestamp())
    digits = ""
    while True:
        token, digit = divmod(token, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + digits
        if token == 0:
            return digits


# Global sample index: position in the seed store when < store_len, else an
# injected sample (see `get_sample`). A reading aid only — mypy treats it as
# int, so it doesn't guard against mixing indices with sample ids or epochs.
SampleIndex: TypeAlias = int

# (sample_index, epoch): how the scheduler keys sample runs.
SampleIndexEpoch: TypeAlias = tuple[SampleIndex, int]

# (sample_id, epoch): how progress results and the log key a sample run —
# distinct from the scheduler's `SampleIndexEpoch` keys. Shared with the
# recorders and the id-matching rule in `inspect_ai.dataset._util`.

# What running one sample yields for results aggregation: scores when the run
# was scored (even if it errored), an EarlyStop marker, None (scoreless
# success, unscored error, operator cancel), or the DISCARDED sentinel (an
# abandoned run — queued-sample cancel or task-cancel drain — whose result
# the scheduler must not write; see `scheduler.DISCARDED`). Terminal
# disposition is reported separately via `SampleTerminalReporter` — see
# `SampleTerminalOutcome`.
SampleRunResult: TypeAlias = ScoresByScorer | EarlyStop | Discarded | None


class _SampleUsage(NamedTuple):
    """A finished run's model usage, accumulated into the eval totals."""

    tokens: int
    messages: int


class _RecordSampleTerminal(Protocol):
    """Signature shared by the ``record_sample_*`` eval-state counters."""

    def __call__(
        self,
        eval_id: str,
        *,
        tokens: int = 0,
        messages: int = 0,
        started: float | None = None,
    ) -> None: ...


class SampleTerminalReporter:
    """Side-effects of one sample run reaching a terminal outcome.

    A sample run — one (sample, epoch) slot in the task's fanout — ends in
    exactly one of completed / errored / cancelled (see
    ``design/sample-lifecycle.md``). Whichever path gets it there, the same
    bookkeeping must fire exactly once (a second terminal report on the same
    reporter is asserted against):

    - the metrics callback (``sample_complete``: progress results, display
      metrics, the early-stopping hook), for outcomes that carry scores
    - the eval-state terminal counter (``record_sample_completed`` /
      ``errored`` / ``cancelled``), which lets the eval reach ``total`` and
      be marked finished
    - the injected-sample slot release (``sample_terminal``), so a
      SampleSource-driven task frees a sample's memory once every epoch
      completed

    The counter and slot release fire first, then metrics. Metrics run
    user code (custom metric computations, the
    ``EarlyStopping.complete_sample`` hook) that can raise or suspend
    indefinitely: counting first means a raise there (which still tears
    the task down) cannot leave the run outside every terminal bucket,
    and the control channel's task-finished gates (keyed on
    ``completed_at``) read the task as finished while the last sample's
    hook is suspended, rather than accepting a requeue or cancel of a
    task that is de facto done.

    One reporter is created per run (per ``run_sample`` invocation) and
    shared by every attempt of that run — error retries are re-entries of
    the same run, not new runs, and only the attempt that goes terminal
    reports. The reporter also carries the run's display ``progress`` tick,
    which is *not* part of the terminal methods: only outcomes that put a
    result in the log (or reused one) tick, and they tick before their
    (potentially slow, shielded) log write — abandoned and early-stopped
    runs never tick.
    """

    def __init__(
        self,
        *,
        task_id: str,
        progress: Callable[[int], None],
        sample_complete: Callable[[int | str, int, ScoresByScorer], Awaitable[None]],
        sample_terminal: Callable[[SampleTerminalOutcome], None] | None = None,
    ) -> None:
        self._task_id = task_id
        self._progress = progress
        self._sample_complete = sample_complete
        self._sample_terminal = sample_terminal
        self._reported = False

    def progress(self) -> None:
        """Tick this run's unit of display progress (result written/reused)."""
        self._progress(SAMPLE_TOTAL_PROGRESS_UNITS)

    async def completed(
        self,
        sample_id: int | str,
        epoch: int,
        scores: ScoresByScorer | None = None,
        *,
        started: float | None = None,
        usage: _SampleUsage | None = None,
    ) -> None:
        """The run completed (scored, reused, or halted by early stopping)."""
        await self._report(
            record_sample_completed,
            "completed",
            sample_id,
            epoch,
            scores,
            started=started,
            usage=usage,
        )

    async def errored(
        self,
        sample_id: int | str,
        epoch: int,
        scores: ScoresByScorer | None = None,
        *,
        started: float | None = None,
        usage: _SampleUsage | None = None,
    ) -> None:
        """The run errored terminally (retries exhausted or none configured).

        ``scores`` are reported when the errored sample was still scored
        (``score_on_error``, or scores written before the error) so the log
        and metrics never diverge — pass ``None`` when the error is about to
        be raised (the eval dies with ``results=None``, so scores would have
        nothing to contribute to and notifying metrics/early-stopping for a
        dying task would mislead; they remain in the sample log).
        """
        await self._report(
            record_sample_errored,
            "errored",
            sample_id,
            epoch,
            scores,
            started=started,
            usage=usage,
        )

    def cancelled(
        self,
        *,
        started: float | None = None,
        usage: _SampleUsage | None = None,
    ) -> None:
        """The run was cancelled or abandoned (terminal, never a metric)."""
        self._record_and_release(
            record_sample_cancelled, "cancelled", started=started, usage=usage
        )

    def discarded(self) -> None:
        """The run was discarded after its cancel was already counted.

        A queued-sample cancel counts the sample terminally cancelled at
        accept time (``design/ctl/queued-sample-cancel.md``), so the parked
        coroutine's later discard releases the injected-sample slot without
        recording a second terminal outcome.
        """
        assert not self._reported, "sample run already reported a terminal outcome"
        self._reported = True
        if self._sample_terminal is not None:
            self._sample_terminal("cancelled")

    async def _report(
        self,
        record: _RecordSampleTerminal,
        outcome: SampleTerminalOutcome,
        sample_id: int | str,
        epoch: int,
        scores: ScoresByScorer | None,
        *,
        started: float | None,
        usage: _SampleUsage | None,
    ) -> None:
        """Counter and slot release first, then metrics (when scored)."""
        self._record_and_release(record, outcome, started=started, usage=usage)
        if scores is not None:
            await self._sample_complete(sample_id, epoch, scores)

    def _record_and_release(
        self,
        record: _RecordSampleTerminal,
        outcome: SampleTerminalOutcome,
        *,
        started: float | None,
        usage: _SampleUsage | None,
    ) -> None:
        assert not self._reported, "sample run already reported a terminal outcome"
        self._reported = True
        usage = usage or _SampleUsage(0, 0)
        record(
            self._task_id,
            started=started,
            tokens=usage.tokens,
            messages=usage.messages,
        )
        if self._sample_terminal is not None:
            self._sample_terminal(outcome)


@dataclass(frozen=True)
class SampleAttempt:
    """Retry state one sample run carries across its attempts.

    ``task_run_sample`` runs a sample as a loop of attempts: an attempt that
    errors with retries remaining hands back a `_SampleRetry` and the loop
    advances this record and re-enters. The budget is invariant — remaining
    retries derive from the errors accrued — so budget and history can't
    drift apart.
    """

    retry_limit: int
    """The run's sample-level retry budget (``retry_on_error``)."""

    errors: tuple[EvalRetryError, ...] = ()
    """Errors from this run's earlier attempts, oldest first."""

    sample_uuid: str | None = None
    """Sample uuid minted by the first attempt and reused by retries.

    Ties the attempts of one run together (the control channel keys its
    event cursor on it); ``None`` on the first attempt (the fresh
    ``TaskState`` mints one).
    """

    sample_started: bool = False
    """Whether an earlier attempt of this run emitted sample start.

    Sample start is emitted once per run, by the first attempt that starts;
    an attempt that fails during initialization does not emit it.
    """

    @property
    def number(self) -> int:
        """1-based attempt number."""
        return len(self.errors) + 1

    @property
    def is_first(self) -> bool:
        return not self.errors

    @property
    def retries_remaining(self) -> int:
        return self.retry_limit - len(self.errors)

    def advance(self, retry: "_SampleRetry") -> "SampleAttempt":
        """The next attempt's state after an error-retry."""
        return SampleAttempt(
            retry_limit=self.retry_limit,
            errors=self.errors + (retry.error,),
            sample_uuid=retry.sample_uuid,
            sample_started=self.sample_started or retry.sample_started,
        )


@dataclass(frozen=True)
class _SampleRetry:
    """An attempt's signal that the run should retry (never a run result)."""

    error: EvalRetryError
    """The failure that triggered the retry, for the run's error history."""

    sample_uuid: str
    """The attempt's sample uuid, carried to the retry."""

    sample_started: bool
    """Whether this attempt emitted sample start."""


@dataclass(frozen=True)
class _AttemptError:
    """A sample error recorded during an attempt (see ``handle_error``)."""

    error: EvalError

    raise_error: BaseException | None
    """Set when the error fails the eval (``fail_on_error``)."""


@dataclass(frozen=True)
class _AttemptCancel:
    """A cancellation that ended an attempt, also recorded as its error."""

    cancel: BaseException
    error: EvalError


@dataclass(frozen=True)
class _AttemptRetry:
    """Errored with retries remaining: not logged, re-queued."""

    error: EvalError


@dataclass(frozen=True)
class _AttemptAbandoned:
    """A retry suppressed by an interrupt stamped on the sample.

    Set at the attempt's tail, in place of an `_AttemptRetry`, when an
    interrupt is stamped by then. Usually it landed after the attempt's task
    group exited (as late as the sample's teardown), so it only stamped the
    sample. Not logged, counted cancelled — as the interrupt would have
    resolved the retry at its queue check.
    """


@dataclass(frozen=True)
class _AttemptCancelled:
    """Cancelled: logged, counted cancelled."""

    cancel: BaseException
    """The cancellation, re-raised unless ``sample_scoped``."""

    sample_scoped: bool
    """An operator ``cancel`` interrupt, absorbed by the sample's own task group."""


@dataclass(frozen=True)
class _AttemptCompleted:
    """No error: logged, counted completed."""


@dataclass(frozen=True)
class _AttemptErrored:
    """Errored on the final attempt: logged, counted errored."""

    raise_error: BaseException | None
    """Set when the error fails the eval (``fail_on_error``)."""


_AttemptOutcome = (
    _AttemptRetry
    | _AttemptAbandoned
    | _AttemptCancelled
    | _AttemptCompleted
    | _AttemptErrored
)


def _attempt_outcome(
    *,
    failure: _AttemptError | _AttemptCancel | None,
    handled_interrupt: SampleCancelAction | None,
    retries_remaining: int,
) -> _AttemptRetry | _AttemptCancelled | _AttemptCompleted | _AttemptErrored:
    """Resolve an attempt's outcome once its scoring and cleanup have finished.

    A retry may still become `_AttemptAbandoned` at the attempt's tail.

    Args:
        failure: The attempt's recorded error or cancellation, if any.
        handled_interrupt: The interrupt the solver phase handled.
        retries_remaining: Sample-level retries left after this attempt.
    """
    match failure:
        case None:
            return _AttemptCompleted()
        case _AttemptCancel(cancel=cancel):
            return _AttemptCancelled(
                cancel=cancel, sample_scoped=handled_interrupt == "cancel"
            )
        case _AttemptError() if retries_remaining > 0:
            return _AttemptRetry(failure.error)
        case _AttemptError(raise_error=raise_error):
            return _AttemptErrored(raise_error=raise_error)


def _sample_transcript_config(
    logger: TaskLogger | None, sample_id: str | int, epoch: int
) -> tuple[bool, TranscriptHistoryProvider | None]:
    if logger is not None and logger.buffer_db is not None:
        return (
            transcript_bounded_enabled(),
            BufferTranscriptHistoryProvider(logger.buffer_db, sample_id, epoch),
        )
    else:
        return False, None


@dataclass
class TaskRunOptions:
    task: Task
    model: Model
    model_roles: dict[str, Model | list[Model]] | None
    sandbox: SandboxEnvironmentSpec | None
    checkpoint: CheckpointConfig | None
    """Task-level checkpoint config (raw `task.checkpoint`)."""
    eval_checkpoint: CheckpointConfig | None
    """Eval/CLI-level checkpoint config (overrides task/sample)."""
    logger: TaskLogger
    eval_wd: str
    config: EvalConfig = field(default_factory=EvalConfig)
    sentinel: "SentinelRoot | None" = field(default=None)
    sentinel_proxy: SentinelProxy | None = field(default=None)
    """Resolved root protocol of the task's sentinel."""
    sentinel_endpoints: "HostEndpoints | None" = field(default=None)
    """The endpoints the task's sentinel may call, which `eval_run` closes."""
    solver: Solver | None = field(default=None)
    scanner: "Scanners | None" = field(default=None)
    scan_id: str | None = field(default=None)
    tags: list[str] | None = field(default=None)
    run_samples: bool | None = field(default=True)
    score: bool = field(default=True)
    debug_errors: bool = field(default=False)
    sample_source: EvalSampleSource | None = field(default=None)
    display_name: str | None = field(default=None)
    kwargs: GenerateConfigArgs = field(default_factory=lambda: GenerateConfigArgs())
    initial_model_usage: dict[str, ModelUsage] | None = field(default=None)
    initial_role_usage: dict[str, ModelUsage] | None = field(default=None)
    task_source: "TaskSource | None" = field(default=None)
    """Run-level task source notified as this task's samples/task complete."""
    startup_sandboxes: Callable[[Iterable[Sample]], Awaitable[None]] | None = field(
        default=None
    )
    """Run-level incremental sandbox startup for the seed samples."""
    startup_added_sandboxes: (
        Callable[[Sequence[Sample]], Awaitable[list[Exception | None]]] | None
    ) = field(default=None)
    """Run-level sandbox startup for samples a SampleSource adds; returns each sample's setup error."""
    apply_sandbox_bindings: Callable[[SandboxEnvironmentSpec], None] | None = field(
        default=None
    )
    """Binds the provider state a sample's sandbox configuration's `task_init` bound."""
    input_media_policy: InputMediaPolicy = field(default="inline_only")
    """Authority granted to media references in the sliced seed dataset."""
    record: TaskRecord | None = field(default=None)
    """The run queue's record of this task, told how far its attempts get."""


def resolve_plan(task: Task, solver: Solver | None) -> Plan:
    # resolve the plan (unroll chains)
    solver = solver or task.solver
    if isinstance(solver, Plan):
        plan = solver
    elif isinstance(solver, Chain):
        plan = Plan(list(solver), internal=True)
    else:
        plan = Plan(unroll(solver), internal=True)

    # add setup solver(s) if specified
    if task.setup:
        # avoid mutating a caller-supplied Plan: resolve_plan may run more than
        # once for the same task (e.g. task-identity hashing in evalset, then the
        # run itself), and prepending in place would stack setup steps each time.
        # A shallow copy preserves finish/cleanup/name and registry identity.
        if plan is solver:
            plan = copy(plan)
        plan.steps = unroll(task.setup) + plan.steps

    return plan


def plan_agent_name(plan: Plan) -> str | None:
    """Unqualified name of the plan's terminal step (agent or solver)."""
    if plan.steps:
        last_step = plan.steps[-1]
        if is_registry_object(last_step):
            return registry_unqualified_name(registry_info(last_step).name)
    return None


def eval_plan_agent_name(plan: EvalPlan) -> str | None:
    """Unqualified name of a recorded plan's terminal step (agent or solver).

    The log-header counterpart of `plan_agent_name`. `plan_to_eval_plan`
    records a `finish` solver again as the trailing step, so skip it to
    match the live derivation.
    """
    steps = plan.steps[:-1] if plan.finish else plan.steps
    return registry_unqualified_name(steps[-1].solver) if steps else None


def _enqueue_source_tasks(tasks: list[Task] | None) -> None:
    """Add tasks a TaskSource callback returned to the running eval's queue.

    Adds them as ``enqueue_task`` does, so they start when a ``max_tasks`` slot
    is free. A no-op if the callback returned nothing or there is no active
    run. A callback can run after the run has stopped starting tasks (an
    attempt cancelled by Ctrl-C notifies its source in shielded cleanup); the
    tasks it returns then are dropped with a log line, so an error adding them
    cannot replace the run's outcome.
    """
    if tasks:
        queue = get_run_queue()
        if queue is None:
            return
        if queue.closed:
            py_logger.warning(
                f"Dropping {len(tasks)} task(s) returned by the task source after "
                "the run stopped."
            )
            return
        queue.enqueue(tasks)


async def notify_task_source(options: TaskRunOptions, eval_log: EvalLog) -> None:
    """Report a finished attempt's log to the run's TaskSource (if it has one).

    Adds the follow-up tasks ``TaskSource.task_complete`` returns to the run.
    Called after the attempt's cancel scope has exited: the task's abort or
    retry request cancels that scope, so the callback runs (and can await)
    whether or not the task was cancelled. A preview (``run_samples=False``)
    ran no samples, so it is not reported.

    An exception from the callback is not a task failure: it is logged, the
    attempt keeps its written log and is not retried for it, and no follow-up
    tasks are added (with ``debug_errors`` it propagates). Errors adding the
    tasks the callback returned propagate.
    """
    if options.task_source is not None and options.run_samples:
        with attempt_scope(None):
            try:
                tasks = await options.task_source.task_complete(eval_log)
            except Exception as ex:
                if options.debug_errors:
                    raise
                py_logger.error(
                    "TaskSource.task_complete() raised an error for task "
                    f"'{options.task.name}': {inner_exception(ex)}",
                    exc_info=ex,
                )
                return
            _enqueue_source_tasks(tasks)


ABORTED_LOG_WRITE_TIMEOUT = 10.0
"""Seconds the error-log write may run after the task's abort or retry request."""


def bound_log_write(task_cancel: TaskCancel) -> bool:
    """Give the task's error-log write in progress (if any) a deadline.

    Called when the task's abort or retry request is made, so the write gets
    ``ABORTED_LOG_WRITE_TIMEOUT`` more seconds (see :func:`abort_bounded_write`).
    Returns whether a write is in progress: the request then takes effect
    when the write ends, instead of interrupting it.
    """
    scope = task_cancel.log_write_scope
    if scope is None:
        return False
    scope.deadline = min(
        scope.deadline, anyio.current_time() + ABORTED_LOG_WRITE_TIMEOUT
    )
    return True


@contextlib.contextmanager
def abort_bounded_write(task_cancel: TaskCancel | None) -> Iterator[None]:
    """Keep the task's own abort or retry request from interrupting its error-log write, for a bounded time.

    The write completes, so the task returns the log it wrote and the
    dispatcher ends (or retries) only this task. A request made during the
    write takes effect when the write ends. A request made before the write
    has already cancelled the task, so the write is shielded. Either way,
    once the request is made the write has ``ABORTED_LOG_WRITE_TIMEOUT``
    seconds to finish; past that it raises ``TimeoutError``, which the
    dispatcher handles as a failed log write. The deadline reaches only a
    write that can be cancelled: one waiting on a worker thread runs to its
    end, as it does without the request.

    Without a request the write is neither shielded nor bounded, so a
    run-level cancellation (e.g. ctrl+c) still interrupts it at once.
    """
    if task_cancel is None:
        yield
        return
    pending = task_cancel.cancel_type in ("abort", "retry")
    with anyio.CancelScope(shield=pending) as scope:
        task_cancel.log_write_scope = scope
        if pending:
            bound_log_write(task_cancel)
        try:
            yield
        finally:
            task_cancel.log_write_scope = None
    if scope.cancelled_caught:
        raise TimeoutError(
            f"Log write did not finish within {ABORTED_LOG_WRITE_TIMEOUT:g} "
            "seconds of the task's cancel request"
        )
    if not pending and task_cancel.cancel_type in ("abort", "retry"):
        task_cancel.apply(task_cancel.cancel_type)


def _enqueue_source_samples(samples: list[Sample] | None) -> None:
    """Add samples a SampleSource callback returned to the running task's queue.

    Routes through the task's enqueuer (the same buffer ``enqueue_sample``
    feeds), so the task's dispatch loop starts them as capacity frees up. A
    no-op if the callback returned nothing or there is no active enqueuer.
    """
    if samples:
        enqueuer = get_sample_enqueuer()
        if enqueuer is not None:
            enqueuer.enqueue(samples)


async def task_run(options: TaskRunOptions, task_cancel: TaskCancel | None) -> EvalLog:
    from inspect_ai.hooks._hooks import (
        Hooks,
        emit_task_end,
        emit_task_start,
    )
    from inspect_ai.hooks._legacy import send_telemetry_legacy

    # destructure options
    task = options.task
    model = options.model
    model_roles = options.model_roles
    sandbox = options.sandbox
    checkpoint = options.checkpoint
    eval_checkpoint = options.eval_checkpoint
    logger = options.logger
    eval_wd = options.eval_wd
    config = options.config
    solver = options.solver
    scanner = options.scanner
    scan_id = options.scan_id
    tags = options.tags
    score = options.score
    sample_source = options.sample_source
    kwargs = options.kwargs

    # a SampleSource-driven task generates samples while it runs (`sample_feed`
    # to distinguish it from `sample_source`, the prior-attempt lookup above).
    # A task no `task:id` selector named (sample_id resolved to []) runs no
    # samples, so its source is never consulted: polling it could block forever
    sample_feed: SampleSource | None = (
        task.sample_source if config.sample_id != [] else None
    )

    # resolve default generate_config for task
    generate_config = task.config.merge(GenerateConfigArgs(**kwargs))

    # seed model/role usage from a prior log when this task is a retry
    # (the deepcopy guards against shared dict mutation across attempts).
    # init_task_context's no-arg init_model_usage/init_role_usage will leave
    # these seeded values in place.
    if options.initial_model_usage:
        init_model_usage(deepcopy(options.initial_model_usage))
    if options.initial_role_usage:
        init_role_usage(deepcopy(options.initial_role_usage))

    # init task context
    init_task_context(
        model,
        model_roles,
        generate_config,
        options.task.approval,
        options.task.review,
        options.sentinel,
        options.task.metadata,
        options.task.description,
        options.sentinel_endpoints,
    )

    # an attempt cancelled before it started (its abort was requested before
    # its cancel scope was entered) stops here, before any startup side
    # effect: the recorders' log_init() need not reach a checkpoint. The task
    # context above is set first, so the attempt's report to the TaskSource
    # runs under the task's own model and config whichever way it ends
    await anyio.lowlevel.checkpoint()

    # a task drain/cancel abandoned this queued retry before it started: bail
    # before anything that needs unwinding is set up — the log entry, the
    # paged-to-disk sample store below (its temp file is only unlinked by the
    # close in the finally, which an abandoned attempt never reaches), the
    # log_start destination header (a stray `started` log the retry-cleanup
    # sweep would prefer over the errored attempt's log), and the display
    # task row (an abandoned row with no result would become the last row for
    # this task id and read as incomplete in the rich header for the rest of
    # the run). Best-effort — awaits separate this from register_eval, so the
    # pre-register check below remains the race-free backstop (and the
    # dispatcher's discard removes any header a stamp landing in between
    # still flushed).
    if task_retry_abandoned(logger.eval.task_id):
        raise TaskRetryAbandonedError()

    # the attempt's log starts here: a queued task holds no recorder entry,
    # temporary file or buffer database. A failure escapes task_run, and the
    # dispatcher reports it as an errored attempt (see unwritten_task_log)
    await logger.init()
    location = logger.location
    assert location is not None

    # track stats, results, and log. progress results are keyed by
    # (sample_id, epoch) so a requeued sample's fresh score replaces its
    # prior entry (the log supersedes by the same key — metrics must agree)
    results: EvalResults | None = None
    reductions: list[EvalSampleReductions] | None = None
    progress_results: dict[SampleIdEpoch, ScoresByScorer] = {}
    eval_log: EvalLog | None = None
    stats = EvalStats(started_at=iso_now())

    # resolve some config
    model_name = ModelName(model)
    epochs = config.epochs if config.epochs else DEFAULT_EPOCHS
    sandbox_cleanup = config.sandbox_cleanup is not False
    log_images = config.log_images is not False
    log_model_api = config.log_model_api
    log_samples = config.log_samples is not False
    if not log_samples:
        init_unlogged_sentinel_stats()

    # Reserve every seed id before slicing so a dynamic sample cannot reclaim
    # an excluded id and inherit any identity or authority associated with it.
    seed_ids = {str(sample.id) for sample in task.dataset if sample.id is not None}

    # slice dataset (but don't materialize all sample+state pairs upfront --
    # they are created lazily inside run_sample to keep memory at
    # O(concurrent_samples) instead of O(total_samples * epochs))
    dataset = slice_dataset(
        task.dataset, config.limit, config.sample_id, dynamic=sample_feed is not None
    )
    input_media_plan = (
        capture_task_input_media(dataset)
        if options.input_media_policy == "trusted_pre_run"
        else {}
    )
    total_samples = len(dataset) * epochs

    # capture sample ids now, before `dataset` may be paged to disk and
    # deleted below — used by register_eval and the prior-log seed
    sample_ids = [s.id for s in dataset if s.id is not None]

    # sample id -> fanout index, for the requeue directive's resolution
    # (captured here too so it never reads the paged-to-disk store)
    sample_indexes = {
        str(sample.id): index
        for index, sample in enumerate(dataset)
        if sample.id is not None
    }
    # (sample id, epoch) -> fanout index for samples added with an explicit epoch
    epoch_sample_indexes: dict[SampleKey, int] = {}

    # this attempt's own eval checkpoints dir (None when checkpointing is
    # off or vetoed): the startup copy's destination, and where a retried
    # or requeued sample's checkpoint (if any) is later looked for
    eval_checkpoints_dir = eval_checkpoints_dir_from_config(
        location, checkpoint, eval_checkpoint
    )

    async def finish_task_log(
        status: EvalStatus,
        stats: EvalStats,
        results: EvalResults | None = None,
        reductions: list[EvalSampleReductions] | None = None,
        error: EvalError | None = None,
    ) -> EvalLog:
        """Finish via ``_finish_task_log`` with the run-invariant context.

        Bound once here so every terminal branch finishes with the same
        logger / sample-source / planned-ids context — a new branch can't
        accidentally thread a stale or divergent value.
        """
        # When a graceful cancel/drain abandoned queued samples, record how
        # many samples this attempt actually resolved so eval-set's
        # run-vs-reuse completeness check can see the shortfall
        # (results.total_samples records the planned count, so a drained
        # success log would otherwise read complete and the remainder would
        # silently never re-run). Deliberately scoped to the graceful
        # resolutions: other legitimately fewer-samples success logs (e.g.
        # early stopping) must keep reading complete. With sample logging on
        # the count is what the log holds (the samples a resume can reuse);
        # with it off the log holds nothing, so the count comes from the
        # attempt's terminal counters instead — a drain that landed after the
        # last sample was dispatched resolved every planned sample and its log
        # must keep reading complete rather than re-running the whole task.
        record_logged_samples = task_cancel is not None and task_cancel.cancel_type in (
            "score",
            "error",
            "drain",
        )
        resolved_unlogged_samples: int | None = None
        if record_logged_samples and not log_samples:
            state = get_eval_state(logger.eval.eval_id)
            # completed + errored, not total - cancelled: the queued-abandon
            # and materialization-window cancels are recorded per sample, but
            # any sample still unaccounted for is folded into `cancelled` only
            # by the finalize_eval in the finally below, after this write
            resolved_unlogged_samples = (
                state.completed + state.errored if state is not None else 0
            )
        # An error status the eval-set will retry (budget remaining, and
        # neither an abort nor a graceful resolution — the dispatcher retries
        # exactly on a natural error or a "retry" stamp): flag the retry as
        # pending *before* the log write. completed_at is typically already
        # stamped (the last sample's terminal record), so without the flag a
        # task cancel/drain landing during this write — seconds on a remote
        # log dir — would answer "task already finished" while the retry then
        # dispatched anyway. The dispatcher re-marks at its own decision and
        # unwinds the flag if a stamp landing here supersedes the retry (see
        # clear_eval_retry_pending). Skipped when the retry is already
        # abandoned: a drain/cancel landing on a pending "retry" stamp while
        # the attempt tears down abandons the retry (clearing the flag) before
        # this runs, and re-marking would have the read surface report the
        # task as between attempts for the length of the log write.
        if (
            status == "error"
            and task_cancel is not None
            and task_cancel.can_retry
            and task_cancel.cancel_type in (None, "retry")
            and not task_retry_abandoned(logger.eval.task_id)
        ):
            mark_eval_retry_pending(logger.eval.eval_id)
        eval_log = await _finish_task_log(
            logger=logger,
            status=status,
            stats=stats,
            results=results,
            reductions=reductions,
            error=error,
            record_logged_samples=record_logged_samples,
            resolved_unlogged_samples=resolved_unlogged_samples,
            # a natural success realized its whole plan (the graceful
            # resolutions above abandoned queued samples, whose seeded prior
            # records the next pass reuses): seeded records nothing in this
            # attempt consulted belong to samples outside its plan — a
            # dynamic feed that no longer produces them — and leave the log
            # (see TaskLogger.log_finish)
            prune_unplanned=status == "success" and not record_logged_samples,
            total_samples=total_samples,
        )
        # with retention="delete", an attempt deletes its own eval
        # checkpoints dir after a success in which every planned sample is
        # logged without error (is_reusable_sample). Every other outcome
        # keeps the dir. A deleted dir never fails a retry: a sample that
        # the retry runs again starts from the beginning.
        if (
            status == "success"
            and eval_checkpoints_dir is not None
            and logger.samples_completed >= total_samples
        ):
            await _apply_checkpoint_retention(
                eval_checkpoints_dir, checkpoint, eval_checkpoint
            )
        return eval_log

    # hooks whose on_task_start was entered and that are still owed their
    # on_task_end (see emit_task_start / emit_task_end)
    task_end_pending: list[Hooks] = []

    # handle sample errors (raise as required). use total_samples (sliced
    # dataset * epochs) as the denominator for fractional fail_on_error so
    # the mid-run abort threshold matches the end-of-run check below. for a
    # SampleSource-driven task that denominator grows while the task runs,
    # so fractional thresholds are deferred to the end-of-run check (see
    # SampleErrorHandler).
    sample_error_handler = SampleErrorHandler(
        config.fail_on_error if config.continue_on_fail is not True else False,
        total_samples,
        defer_fractional=sample_feed is not None,
    )

    # seed a retry attempt's log from the prior attempt before anything that
    # needs unwinding is set up (a seed failure fails the attempt without a
    # log, and this precedes the paged sample store and the display row).
    # With sample logging off nothing is seeded (as nothing is re-logged) and
    # the reuse sweep falls back to reading the prior source.
    limited_sample_feed = (
        sample_feed is not None
        and config.limit is not None
        and config.sample_id is None
    )
    if sample_source is not None and sample_source.seed is not None and log_samples:
        await logger.seed_from_prior(
            sample_source.seed.source,
            prior_epochs=sample_source.seed.epochs,
            # A limited feed's later selections are unknown until admission;
            # add_and_start seeds those records before dispatching them.
            keep=None
            if sample_feed is not None and not limited_sample_feed
            else {
                (sample_id, epoch)
                for sample_id in sample_ids
                for epoch in range(1, epochs + 1)
            },
        )
        # the seed can run for minutes (a large prior copied from remote
        # storage), so an abandon landing during it is re-checked here: the
        # pre-register backstop below would still catch it, but only after
        # the checkpoint copy and the log_start flush had uploaded the whole
        # seeded log for the dispatcher's discard to remove. The seeded temp
        # file itself is closed by that discard on either path.
        if task_retry_abandoned(logger.eval.task_id):
            raise TaskRetryAbandonedError()

    dynamic_token = dynamic_id_token(logger.eval.created)

    # a checkpoint source's config errors fail before any copy is made
    checkpoint_source = checkpoint_source_from_config(checkpoint, eval_checkpoint)
    if checkpoint_source is not None:
        if eval_checkpoints_dir is None:
            raise RuntimeError(
                "checkpoint source requires checkpointing, which checkpoint=False "
                "at the task or eval layer disables"
            )
        if checkpoint_source.sample_id not in sample_ids:
            raise RuntimeError(
                f"checkpoint source sample id {checkpoint_source.sample_id!r} "
                f"({checkpoint_source.sample_id.__class__.__name__}) is not among "
                "the samples this eval runs"
            )

    # before `log_start` (see `_resume_copy`), and before the dataset is
    # paged to disk so a failed copy has no temp file to leak
    if (
        sample_source is not None
        and sample_source.prior_checkpoints_dir
        and eval_checkpoints_dir is not None
    ):
        try:
            await copy_resume_payloads(
                source_eval_dir=sample_source.prior_checkpoints_dir,
                destination_eval_dir=eval_checkpoints_dir,
            )
        except Exception as ex:
            raise RuntimeError(
                "checkpoint startup copy failed (from "
                f"{sample_source.prior_checkpoints_dir}): {ex}"
            ) from ex

    # also before `log_start`. A retry's own checkpoints (copied above)
    # supersede the source, so it is not re-seeded
    if (
        checkpoint_source is not None
        and eval_checkpoints_dir is not None
        and (sample_source is None or not sample_source.prior_checkpoints_dir)
    ):
        try:
            await seed_from_source(
                source=checkpoint_source,
                destination_eval_dir=eval_checkpoints_dir,
                epochs=range(1, epochs + 1),
                log_location=location,
            )
        except Exception as ex:
            raise RuntimeError(
                f"checkpoint source copy failed (from {checkpoint_source.log}): {ex}"
            ) from ex

    # bounds run_sample's per-sample checkpoint probes and deletes: every
    # planned sample's run_sample starts at once, and on a remote checkpoint
    # store the unbounded fan-out would exhaust the shared connection pool
    checkpoint_probe_limit = anyio.Semaphore(CHECKPOINT_PROBE_CONCURRENCY)
    prior_lookup_limit = anyio.Semaphore(PRIOR_LOOKUP_CONCURRENCY)

    # optionally page dataset to disk if it exceeds the memory budget
    # whether the seed needs sandbox setup, read before paging so a paged
    # dataset is not read back from disk to find out
    seed_has_sandbox = sandbox is not None or any(
        sample.sandbox is not None for sample in dataset
    )
    sample_store = maybe_page_to_disk(dataset, config.max_dataset_memory)

    # release in-memory samples now that they're paged to disk
    if sample_store is not dataset:
        del dataset

    # samples a SampleSource injects while the task runs, indexed after the
    # seed store (kept in memory — they arrive incrementally, not up front).
    # a slot is released (set to None) once every epoch planned for it has its
    # latest run *completed*, so an open-ended source doesn't accumulate every
    # sample it ever produced. An errored/cancelled epoch keeps the slot
    # resident: the sample is requeueable, and its re-run needs the source data (which,
    # unlike a seed sample's, exists nowhere else — the log record doesn't
    # carry file contents). The converse guards `get_sample`'s assert: a
    # released slot means every epoch completed, and the requeue resolver
    # rejects error-less priors, so an accepted requeue always finds its
    # sample resident.
    store_len = len(sample_store)
    injected_samples: list[Sample | None] = []
    injected_uncompleted_epochs: dict[SampleIndex, set[int]] = {}
    # the sandbox setup error of an injected sample, raised as its error
    sandbox_setup_errors: dict[SampleIndex, Exception] = {}

    def get_sample(sample_index: int) -> Sample:
        if sample_index < store_len:
            return sample_store[sample_index]
        sample = injected_samples[sample_index - store_len]
        assert sample is not None, "sample accessed after all its epochs completed"
        return sample

    def note_injected_terminal(
        sample_index: int, epoch: int, outcome: SampleTerminalOutcome
    ) -> None:
        uncompleted = injected_uncompleted_epochs.get(sample_index)
        if uncompleted is None:
            return
        if outcome == "completed":
            uncompleted.discard(epoch)
        else:
            # a requeued re-run can turn a completed epoch back into an
            # errored one only via a fresh run, which passes through here
            uncompleted.add(epoch)
        if not uncompleted:
            sample = injected_samples[sample_index - store_len]
            assert sample is not None
            run_key = SampleKey(str(sample.id), epoch)
            if epoch_sample_indexes.get(run_key) == sample_index:
                del epoch_sample_indexes[run_key]
            injected_samples[sample_index - store_len] = None
            del injected_uncompleted_epochs[sample_index]
            sandbox_setup_errors.pop(sample_index, None)

    # register the sample enqueuer that buffers additions to a
    # SampleSource-driven task (callback-returned samples / enqueue_sample);
    # ContextVar-scoped so it propagates to this task's samples but not to
    # other tasks running in the process. Reset in the finally below.
    sample_enqueuer: SampleEnqueuer | None = None
    sample_enqueuer_token: Token[SampleEnqueuer | None] | None = None
    if sample_feed is not None:
        sample_enqueuer = SampleEnqueuer()
        sample_enqueuer_token = register_sample_enqueuer(sample_enqueuer)

    # resolve the plan (unroll chains)
    solver = solver or task.solver
    plan = resolve_plan(task, solver)

    # resolve the scorer
    score = score and task.scorer is not None
    scorers: list[Scorer] | None = task.scorer if (score and task.scorer) else None

    # resolve unique scorer names once so sample scoring
    # and aggregation use the same names
    scorer_names: list[str] | None = None
    if scorers:
        scorer_names = task_score_names(task)
        if scorer_names is None:
            scorer_names = []
            for s in scorers:
                scorer_names.append(unique_scorer_name(s, scorer_names))

    # the scorer that produced each named score of the prior log: a reused
    # sample's score is attributed to it (a score the prior header gives no
    # name for keeps its key as the attribution, as before)
    score_scorers = sample_source.prior_score_scorers if sample_source else {}

    scorer_profiles = (
        [registry_log_name(scorer) for scorer in scorers if is_registry_object(scorer)]
        if scorers is not None
        else ["(none)"]
    )

    # compute an eval directory relative log location if we can
    if PurePath(location).is_relative_to(PurePath(eval_wd)):
        log_location = PurePath(location).relative_to(eval_wd).as_posix()
    else:
        log_location = location

    # create task profile for display
    profile = TaskProfile(
        name=options.display_name or task.name,
        file=logger.eval.task_file,
        model=model_name,
        agent=plan_agent_name(plan),
        dataset=task.dataset.name or "(samples)",
        scorer=", ".join(scorer_profiles),
        samples=total_samples,
        steps=total_samples * SAMPLE_TOTAL_PROGRESS_UNITS,
        eval_config=config,
        task_args=logger.eval.task_args_passed,
        generate_config=generate_config,
        tags=tags,
        log_location=log_location,
        task_id=logger.eval.task_id,
        task_cancel=task_cancel,
    )

    # set custom sandbox limits
    limit_tokens = set_sandbox_limits()

    # errors shown on the row release their live exception when the row
    # closes, after a display that logs it there has done so
    with _RowErrors() as row_errors, display().task(profile) as td:
        if options.record is not None:
            options.record.on_row_opened()

        # start the log (do this outside fo the try b/c the try/except assumes
        # that the log is initialized)
        eval_plan = plan_to_eval_plan(plan, generate_config)
        try:
            await logger.log_start(
                eval_plan, sample_source.prior_eval_id if sample_source else None
            )
        except BaseException as ex:
            # the dispatcher reports the task's own abort/retry here as an
            # errored attempt and moves on, so show the task as finished
            if (
                isinstance(ex, anyio.get_cancelled_exc_class())
                and task_cancel
                and task_cancel.cancel_type in ("abort", "retry")
            ):
                cancel_ex = TerminateTaskError(
                    f"Task cancelled by user ({task_cancel.cancel_type})"
                )
                td.complete(
                    row_errors.add(
                        TaskError.from_exception(0, TerminateTaskError, cancel_ex, None)
                    )
                )
            # the close in the finally below is never reached from here
            if isinstance(sample_store, DiskSampleStore):
                sample_store.close()
            raise

        try:
            # deliver a handle's requests once the log has started, inside the
            # try whose finally detaches the buffer again
            if isinstance(sample_feed, HandleChannel):
                assert sample_enqueuer is not None
                sample_feed.attach(sample_enqueuer)

            # return immediately if we are not running samples
            if not options.run_samples:
                return await logger.log_finish(
                    "started", stats, total_samples=total_samples
                )

            sample_semaphore = create_sample_semaphore(
                config,
                model.config.merge(generate_config),
                model.api,
                task_id=logger.eval.task_id,
            )

            # sample dispatch goes through the pause gate wrapped around the
            # semaphore (a stamped cancel escapes the gate so held samples
            # reach the queue-exit abandon check); scan reuse below keeps the
            # raw semaphore — reused samples aren't new work for the gate to
            # hold
            # dispatch_model_name, not str(model): the snapshot keeps the
            # gate's key stable if the provider rewrites its model name
            # mid-run (and register_eval below must store the same name)
            pause_model_name = dispatch_model_name(model)
            gated_sample_semaphore = PauseGatedSemaphore(
                sample_semaphore,
                task_id=logger.eval.task_id,
                escape=lambda: (
                    task_cancel is not None and task_cancel.cancel_type is not None
                ),
                model=pause_model_name,
            )

            # must run immediately before register_eval (see its docstring):
            # catches up on ctl retunes applied between this attempt's logger
            # init and starting here
            await logger.record_inherited_config_updates()

            # A task drain/cancel abandoned this queued retry while the
            # attempt was starting (after the dispatcher's pick, before this
            # registration): bail before registering so the retry never runs
            # after the operator was told it was abandoned. Synchronous with
            # register_eval below (no awaits between), so on the eval's
            # single loop a stamp lands either before this check (caught
            # here) or after registration (the ordinary running-task path).
            # Nothing with an end-side pairing has fired yet (the task-start
            # hook comes after register_eval); the handler below completes
            # the display row opened above as cancelled. The finally below
            # still runs, so the paged sample store's temp file is unlinked.
            if task_retry_abandoned(logger.eval.task_id):
                raise TaskRetryAbandonedError()

            # Register this eval with the process-level state aggregate
            # so the control channel (and other readers) can answer
            # "how many samples queued / running / done?" without
            # polling active_samples() or scanning logs. Paired with
            # the finalize_eval in the finally below.
            register_eval(
                logger.eval.eval_id,
                total_samples,
                task=logger.eval.task,
                task_id=logger.eval.task_id,
                model=pause_model_name,
                solver=profile.agent,
                log_location=location,
                live=logger,
                sample_ids=sample_ids,
                epochs=epochs,
                run_id=logger.eval.run_id,
                # whether a failure of this attempt will be retried — lets the
                # control channel show cancelled samples as pending (re-run
                # coming) vs cancelled (terminal)
                will_retry=task_cancel.can_retry if task_cancel is not None else False,
                # the cancel handle the control channel's task-cancel
                # directive fires (with "abort" — the display's user-cancel)
                task_cancel=task_cancel,
                # a source-driven eval's counters reaching total must not
                # read as "finished": a SampleSource's totals grow while it
                # runs (e.g. blocked in next_samples() with an empty seed),
                # and either source's sample_abandoned callback runs after
                # the run's terminal count -- a task that read finished
                # there could not be cancelled while the callback blocks
                dynamic=sample_feed is not None or options.task_source is not None,
                unregistered_attempts=(
                    options.record.unregistered_attempts
                    if options.record is not None
                    else 0
                ),
            )
            if options.record is not None:
                options.record.on_registered()

            # call hook (after the retry-abandon check above: every task
            # start must be paired with a task end, and an abandoned attempt
            # ends with neither a log nor an end hook)
            await emit_task_start(logger, eval_plan, task_end_pending)

            # set up the seed samples' sandboxes (task_init for configurations
            # not yet set up in the run). A setup error fails this attempt
            # like any task error. The samples are streamed, so a dataset
            # paged to disk is not held in memory again
            if options.startup_sandboxes is not None and seed_has_sandbox:
                await options.startup_sandboxes(
                    sample_store[i] for i in range(len(sample_store))
                )

            # publish the interim-scoring capability (the task's scorers and
            # scoring inputs as resolved at eval start) for the control
            # channel's `task score` directive — see
            # design/ctl/interim-scoring.md. Local import: _control.scoring
            # pulls scorer/metrics machinery that must not load at bootstrap.
            from inspect_ai._control.scoring import TaskScoring

            set_task_scoring(
                logger.eval.eval_id,
                TaskScoring(
                    scorers=scorers or [],
                    scorer_names=scorer_names or [],
                    model=model,
                    model_roles=model_roles,
                    generate_config=generate_config,
                    epochs_reducer=task.epochs_reducer,
                    metrics=task.metrics,
                    score_on_error=config.score_on_error or False,
                ),
            )

            await init_task_sidecars(
                options.sentinel_proxy,
                model,
                TaskFacts(
                    eval_id=logger.eval.eval_id,
                    task=task.name,
                    task_description=task.description,
                    metadata=task.metadata or {},
                    sample_ids=sample_ids,
                    epochs=epochs,
                ),
                in_process_sentinel=options.sentinel is not None,
            )

            # call early stopping if we have it
            stopping_manager: str = ""
            if options.task.early_stopping is not None:
                stopping_manager = await options.task.early_stopping.start_task(
                    logger.eval,
                    samples=[
                        deepcopy(sample_store[i]) for i in range(len(sample_store))
                    ],
                    epochs=epochs,
                )

            with td.progress() as p:
                # forward progress
                def progress(number: int) -> None:
                    p.update(number)

                # provide solvers a function that they can use to generate output
                async def generate(
                    state: TaskState,
                    tool_calls: Literal["loop", "single", "none"] = "loop",
                    **kwargs: Unpack[GenerateConfigArgs],
                ) -> TaskState:
                    return await task_generate(
                        model=model,
                        state=state,
                        tool_calls=tool_calls,
                        cache=kwargs.get("cache", False) or NOT_GIVEN,
                        config=generate_config.merge(kwargs),
                    )

                # set generate for fork module
                set_task_generate(generate)

                scanned_per_scanner = scanned_transcripts_for_resume(
                    scanner, scan_id, profile.log_location
                )

                def update_metrics(metrics: list[TaskDisplayMetric]) -> None:
                    td.update_metrics(metrics)
                    logger.update_metrics(metrics)

                update_metrics_display = update_metrics_display_fn(
                    update_metrics,
                    display_metrics=profile.eval_config.score_display is not False,
                    headline_metric=task.headline_metric,
                )

                async def sample_complete(
                    sample_id: int | str,
                    epoch: int,
                    sample_score: ScoresByScorer,
                ) -> None:
                    # Capture the result (a requeued sample's fresh score
                    # replaces its prior entry)
                    progress_results[(sample_id, epoch)] = sample_score

                    # Increment the segment progress
                    td.sample_complete(
                        complete=len(progress_results), total=total_samples
                    )

                    # Update metrics
                    update_metrics_display(
                        len(progress_results),
                        list(progress_results.values()),
                        scorers,
                        scorer_names,
                        task.epochs_reducer,
                        task.metrics,
                    )

                    # call the early stopping hook
                    if options.task.early_stopping is not None:
                        await options.task.early_stopping.complete_sample(
                            sample_id, epoch, sample_score
                        )

                # initial progress
                td.sample_complete(complete=0, total=total_samples)

                # Update metrics to empty state
                update_metrics_display(
                    len(progress_results),
                    list(progress_results.values()),
                    scorers,
                    scorer_names,
                    task.epochs_reducer,
                    task.metrics,
                )

                async def run_sample(
                    sample_index: int,
                    epoch: int,
                    entry: _SampleRun,
                ) -> SampleRunResult:
                    # a re-run withdrawn (un-requeued) before it first ran:
                    # discard before any seeding side effect (see
                    # design/ctl/queued-sample-cancel.md)
                    if entry.cancelled:
                        return DISCARDED
                    requeue_prior = entry.prior

                    # the run's terminal bookkeeping, shared by the reuse
                    # short-circuit below and every terminal path inside
                    # task_run_sample
                    reporter = SampleTerminalReporter(
                        task_id=logger.eval.eval_id,
                        progress=progress,
                        sample_complete=sample_complete,
                        # injected samples report how each run ended so their
                        # in-memory slot releases only once every epoch has
                        # completed (see note_injected_terminal)
                        sample_terminal=(
                            (
                                lambda outcome: note_injected_terminal(
                                    sample_index, epoch, outcome
                                )
                            )
                            if sample_index >= store_len
                            else None
                        ),
                    )

                    # check for cached result from previous eval (before
                    # materialization to avoid unnecessary deepcopy + image I/O)
                    sample_id = get_sample(sample_index).id

                    # queue-lifecycle hooks (design/ctl/queued-sample-cancel.md):
                    # arrival stamps immediately before the semaphore park,
                    # departure (plus the cancelled-while-parked discard
                    # check) at queue exit — pre-bound here where the key is
                    # known, and forwarded through the retry_on_error
                    # recursion so a re-parked sample reads as at-the-queue
                    queue_hooks = (
                        SampleQueueHooks(
                            requeue=sample_requeue,
                            sample_id=sample_id,
                            epoch=epoch,
                            run=entry,
                        )
                        if sample_id is not None
                        else None
                    )

                    resume_checkpoint: ResumeCheckpoint | None = None
                    checkpoint_sourced = (
                        checkpoint_source is not None
                        and sample_id == checkpoint_source.sample_id
                    )
                    # prior task-attempt errors to seed this re-run's
                    # error_retries (empty unless the sample source reports a
                    # PreviousError); kept distinct from the sample-level
                    # retry list so it doesn't suppress sample init/start emits
                    previous_attempt_errors: list[EvalRetryError] = []
                    previous_sample: PriorResolution = None
                    if requeue_prior is not None:
                        # requeued re-run (design/ctl/sample-requeue.md):
                        # seeded from the prior terminal record exactly as
                        # a task-level retry would be (below; the fresh
                        # sample uuid and retry_on_error budget come with
                        # the fresh TaskState). Drop the prior attempt's
                        # buffered events first, the same call the retry
                        # loop makes; the flushed (id, epoch) log record
                        # is superseded when the re-run logs.
                        if sample_id is not None:
                            logger.remove_sample(sample_id, epoch)
                        previous_sample = PreviousError(sample=requeue_prior)
                    elif sample_source and sample_id is not None:
                        if logger.prior_seeded and sample_source.seed is not None:
                            # the prior record is already in this attempt's
                            # log: read it back locally (never the prior log)
                            # and classify it — the body carries the error /
                            # invalidation state the summary lacks and the
                            # full-size scores and metadata the reporter
                            # needs (summaries are thinned)
                            previous_sample = await sample_source.seed.classify(
                                sample_id,
                                epoch,
                                await logger.read_prior_sample(sample_id, epoch),
                            )
                        else:
                            # an unseeded attempt (sample logging off, or the
                            # prior log gone): the lookup reads the prior log
                            # per sample, so bound the concurrent reads as the
                            # seeded path's read_prior_sample bounds its own —
                            # unbounded, a large remote retry opens one body
                            # read per planned sample at once
                            async with prior_lookup_limit:
                                previous_sample = await sample_source.lookup(
                                    sample_id, epoch
                                )

                    if isinstance(previous_sample, EvalSample):
                        reporter.progress()
                        if logger.prior_seeded:
                            logger.note_reused_sample(previous_sample)
                        elif log_samples:
                            await logger.complete_sample(
                                condense_sample(previous_sample, log_images),
                                flush=True,
                            )
                        else:
                            record_unlogged_sentinel_stats(
                                previous_sample.id,
                                previous_sample.epoch,
                                previous_sample.sentinel_stats,
                            )
                        sample_scores = (
                            {
                                key: SampleScore(
                                    score=score,
                                    sample_id=previous_sample.id,
                                    sample_metadata=previous_sample.metadata,
                                    scorer=score_scorers.get(key, key),
                                )
                                for key, score in previous_sample.scores.items()
                            }
                            if previous_sample.scores
                            else {}
                        )
                        await resume_scan_previous_sample(
                            previous_sample,
                            scanner,
                            scanned_per_scanner,
                            sample_semaphore,
                            scan_id=scan_id,
                            eval_id=logger.eval.eval_id,
                            log_location=profile.log_location,
                            model=str(model),
                            eval_spec=logger.eval,
                        )
                        # reused sample: accumulate its own logged usage
                        await reporter.completed(
                            previous_sample.id,
                            epoch,
                            sample_scores,
                            usage=_SampleUsage(
                                tokens=sum(
                                    u.total_tokens
                                    for u in previous_sample.model_usage.values()
                                ),
                                messages=len(previous_sample.messages),
                            ),
                        )
                        # notify the task's SampleSource of the reused
                        # sample: a completion-driven source regenerates
                        # its follow-ups on retry from these notifications
                        # (the follow-ups are then themselves reused via
                        # this same prior-attempt lookup)
                        if sample_feed is not None:
                            _enqueue_source_samples(
                                await sample_feed.sample_complete(previous_sample)
                            )
                        return sample_scores
                    elif sample_id is not None and (
                        requeue_prior is not None
                        or sample_source is not None
                        or checkpoint_sourced
                    ):
                        # non-clean prior (errored, cancelled, or absent from
                        # the log), or the sample was given a checkpoint source:
                        # resume from a checkpoint in this attempt's
                        # own dir when one exists, else carry the prior
                        # errors and run fresh from an empty dir. An
                        # invalidated prior never resumes. Hydration runs
                        # inside `_CheckpointerSetup.__aenter__`; agent code
                        # can branch on `cp.attempt`. The probes are bounded
                        # so they stay within the shared connection pool.
                        if eval_checkpoints_dir is not None:
                            if not isinstance(previous_sample, InvalidatedPrior):
                                async with checkpoint_probe_limit:
                                    resume_checkpoint = await resolve_resume_checkpoint(
                                        eval_checkpoints_dir, sample_id, epoch
                                    )
                            if resume_checkpoint is None:
                                async with checkpoint_probe_limit:
                                    await delete_sample_checkpoints_dir(
                                        eval_checkpoints_dir,
                                        sample_id,
                                        epoch,
                                    )
                        if resume_checkpoint is None and isinstance(
                            previous_sample, PreviousError
                        ):
                            previous_attempt_errors = _seed_error_retries(
                                previous_sample.sample
                            )

                    # factory to create sample+state lazily (after semaphore)
                    # so only concurrently executing samples consume memory
                    async def create_sample_state(
                        sample_uuid: str | None = None,
                    ) -> tuple[Sample, TaskState]:
                        sample = deepcopy(get_sample(sample_index))
                        state = deepcopy(
                            TaskState(
                                sample_id=sample.id or 0,
                                epoch=epoch,
                                model=model_name,
                                input=sample.input,
                                target=Target(sample.target),
                                choices=sample.choices,
                                messages=sample_messages(sample),
                                message_limit=config.message_limit,
                                token_limit=config.token_limit,
                                token_limit_type=config.token_limit_type or "all",
                                cost_limit=config.cost_limit,
                                completed=False,
                                metadata=sample.metadata if sample.metadata else {},
                                sample_uuid=sample_uuid,
                            )
                        )
                        return sample, state

                    result = await task_run_sample(
                        task=task,
                        task_name=task.name,
                        log_location=profile.log_location,
                        create_sample_state=create_sample_state,
                        # the plan authorizes seed input only: an added
                        # sample can reuse a seed id as a further epoch
                        input_media_plan=input_media_plan
                        if sample_index < store_len
                        else {},
                        sandbox=sandbox,
                        checkpoint=checkpoint,
                        eval_checkpoint=eval_checkpoint,
                        resume_checkpoint=resume_checkpoint,
                        checkpoint_sourced=checkpoint_sourced,
                        max_sandboxes=config.max_sandboxes,
                        sandbox_cleanup=sandbox_cleanup,
                        apply_sandbox_bindings=options.apply_sandbox_bindings,
                        sandbox_setup_error=sandbox_setup_errors.get(sample_index),
                        task_dir=task_run_dir(task, options.eval_wd),
                        plan=plan,
                        scorers=scorers,
                        scorer_names=scorer_names,
                        scanner=scanner,
                        cleanup=task.cleanup,
                        generate=generate,
                        logger=logger if log_samples else None,
                        log_images=log_images,
                        log_model_api=log_model_api,
                        sample_error=sample_error_handler,
                        reporter=reporter,
                        early_stopping=options.task.early_stopping,
                        task_cancel=task_cancel,
                        task_source=options.task_source,
                        sample_feed=sample_feed,
                        fails_on_error=(
                            config.fail_on_error is not False
                            and config.continue_on_fail is not True
                            and config.score_on_error is not True
                        ),
                        retry_on_error=config.retry_on_error or 0,
                        score_on_error=config.score_on_error or False,
                        previous_attempt_errors=previous_attempt_errors,
                        turn_limit=config.turn_limit,
                        time_limit=config.time_limit,
                        working_limit=config.working_limit,
                        semaphore=gated_sample_semaphore,
                        queue_hooks=queue_hooks,
                        eval_set_id=logger.eval.eval_set_id,
                        run_id=logger.eval.run_id,
                        task_id=logger.eval.eval_id,
                        scan_id=options.scan_id,
                    )

                    # a DISCARDED run was cancelled without ever being logged
                    # (cancelled while queued, abandoned at queue exit by a
                    # graceful task cancel, or an interrupt in an errored
                    # attempt's pre-retry drain window), so sample_complete
                    # has nothing to deliver: the run's sources hear it via
                    # sample_abandoned instead -- the task keeps running, and
                    # a source waiting on the sample would otherwise wait
                    # forever. Not while the task is unwinding (no follow-up
                    # could run; the sample_complete delivery rule), and not
                    # for a re-run (a withdrawn or abandoned requeue leaves
                    # the prior, already-reported outcome standing). Runs
                    # here, outside the semaphore and any shield, so user
                    # callback code holds no sample slot and stays
                    # cancellable.
                    task_unwinding = task_cancel is not None and (
                        task_cancel.cancel_type in ("abort", "retry")
                    )
                    if (
                        result is DISCARDED
                        and requeue_prior is None
                        and not task_unwinding
                        and (sample_feed is not None or options.task_source is not None)
                    ):
                        # a copy, as materialization would have handed the
                        # run: the store's own object must not reach user code
                        abandoned = deepcopy(get_sample(sample_index))
                        if sample_feed is not None:
                            _enqueue_source_samples(
                                await sample_feed.sample_abandoned(abandoned, epoch)
                            )
                        if options.task_source is not None:
                            with attempt_scope(None):
                                _enqueue_source_tasks(
                                    await options.task_source.sample_abandoned(
                                        abandoned, epoch, task
                                    )
                                )
                    return result

                async def run_samples_dynamic(
                    feed: SampleSource,
                    enqueuer: SampleEnqueuer,
                    scheduler: SampleScheduler,
                ) -> dict[SampleIndexEpoch, SampleRunResult]:
                    """Run the seed samples plus every sample the source adds.

                    Spawns through the shared ``SampleScheduler`` — the same
                    fanout the requeue directive injects into — with a feeder
                    coroutine inside the scheduler's task group consuming the
                    source: injected samples start immediately (concurrency is
                    bounded by the sample semaphore inside ``run_sample``), and
                    the blocking ``next_samples()`` is only awaited when
                    nothing is in flight or buffered — so no completion can
                    enqueue while it blocks (no lost wakeup).

                    ``--limit`` caps the total samples (seed + added): once the
                    cap is reached new samples are ignored (with a warning)
                    and the feeder finishes without consulting the source
                    again. Further epochs of admitted samples still run when
                    enqueued from callbacks or solvers (the buffer is drained
                    before the cap is checked). ``--sample-id`` filters added
                    samples the same way it filters the seed (the filter and
                    the cap are mutually exclusive, matching
                    ``slice_dataset``).
                    """
                    nonlocal total_samples

                    feeder_wake = Wake()
                    enqueuer.on_enqueue = feeder_wake.set

                    # --sample-id: added samples must also match the filter
                    include_id = (
                        sample_id_filter(config.sample_id).matches
                        if config.sample_id is not None
                        else None
                    )

                    # --limit: cap on total samples (seed + added); the seed
                    # was already sliced above, so the cap's remainder is the
                    # budget for added samples. None when --sample-id is set
                    # (slice_dataset likewise ignores limit then).
                    limit_count = (
                        sample_limit_count(config.limit) if include_id is None else None
                    )
                    remaining = (
                        max(0, limit_count - store_len)
                        if limit_count is not None
                        else None
                    )

                    # ids are compared by their str() form (matching
                    # ensure_unique_ids, since log member names and score
                    # grouping key on it). the seed ids come from the complete
                    # pre-slice seed set, so a filtered-out id cannot be
                    # reclaimed by a dynamic sample.
                    # uniqueness is on (id, epoch): a sample added without an
                    # epoch reserves (id, 1..epochs), one with an epoch (id, epoch)
                    reserved_runs = {
                        SampleKey(id, epoch)
                        for id in seed_ids
                        for epoch in range(1, epochs + 1)
                    }
                    # --limit counts distinct samples: a further epoch of an
                    # admitted id is not counted again
                    admitted_ids = (
                        {str(id) for id in sample_ids}
                        if remaining is not None
                        else set()
                    )

                    class AddedSamples(NamedTuple):
                        samples: list[Sample]
                        indexes: list[int]
                        runs: list[SampleIndexEpoch]
                        run_ids: list[SampleIdEpoch]
                        all_epoch_ids: list[int | str]
                        explicit_epoch_runs: list[SampleIdEpoch]

                    class ReservedRuns(NamedTuple):
                        sample: Sample
                        epochs: list[int]

                    dynamic_count = 0
                    # ids taken in any epoch: a generated id skips them, and
                    # an explicit sample may not reuse a generated id at a
                    # further epoch
                    reserved_ids = set(seed_ids)
                    generated_ids: set[str] = set()

                    def reserve_runs(sample: Sample, epoch: int | None) -> ReservedRuns:
                        """Assign an id if needed and reserve the epochs to run.

                        A sample added without an id runs as a copy with a
                        generated id (``dynamic_sample_id``: the attempt's
                        token and an admission counter), not the next
                        integer. The id stays local to this attempt: it is
                        never written to the source's own object, so a source
                        that returns the same object on a retry adds it
                        without an id again. The token is new each attempt,
                        so an id from one attempt never turns up in another,
                        and a task retry or checkpoint resume (both keyed on
                        ``(id, epoch)``) cannot reuse another sample's prior
                        result. Only samples with explicit ids are reused
                        across attempts. A generated id skips any id already
                        taken by an explicit sample, in any epoch, but not an
                        explicit id from a prior attempt (see
                        ``dynamic_id_token``).
                        """
                        nonlocal dynamic_count
                        if getattr(sample.checkpoint, "source", None) is not None:
                            raise ValueError(
                                f"SampleSource added a sample (id {sample.id!r}) "
                                "with a checkpoint source in its own checkpoint "
                                "config. A source can only be set at the task or "
                                "eval layer."
                            )
                        generated = sample.id is None
                        if generated:
                            generated_id = ""
                            while not generated_id or generated_id in reserved_ids:
                                dynamic_count += 1
                                generated_id = dynamic_sample_id(
                                    dynamic_token, dynamic_count
                                )
                            sample = sample.model_copy(update={"id": generated_id})
                        key = str(sample.id)
                        planned = (
                            list(range(1, epochs + 1)) if epoch is None else [epoch]
                        )
                        runs = {SampleKey(key, e) for e in planned}
                        if not runs.isdisjoint(reserved_runs) or (
                            not generated and key in generated_ids
                        ):
                            for_epoch = "" if epoch is None else f" for epoch {epoch}"
                            raise ValueError(
                                f"SampleSource added a sample with duplicate "
                                f"id '{sample.id}'{for_epoch}. Please ensure each "
                                "sample id is added once per epoch."
                            )
                        reserved_runs.update(runs)
                        reserved_ids.add(key)
                        if generated:
                            generated_ids.add(key)
                        return ReservedRuns(sample, planned)

                    def within_limit(sample: Sample) -> bool:
                        nonlocal remaining
                        key = str(sample.id)
                        if remaining is None or key in admitted_ids:
                            return True
                        if remaining <= 0:
                            return False
                        remaining -= 1
                        admitted_ids.add(key)
                        return True

                    def add_samples(samples: list[EnqueuedSample]) -> AddedSamples:
                        """Admit a batch of samples, counting each run as it is admitted.

                        A later sample in the batch can raise (duplicate id or
                        epoch) after earlier ones were admitted, and the
                        caller awaits a prior-record copy before dispatch, so
                        the attempt's ``total_samples`` advances here rather
                        than after either.
                        """
                        nonlocal total_samples
                        added = AddedSamples([], [], [], [], [], [])
                        over_limit = 0
                        for source_sample, epoch in samples:
                            sample, planned_epochs = reserve_runs(source_sample, epoch)
                            assert sample.id is not None
                            if include_id is not None and not include_id(sample.id):
                                continue
                            if not within_limit(sample):
                                over_limit += 1
                                continue
                            injected_samples.append(sample)
                            index = store_len + len(injected_samples) - 1
                            injected_uncompleted_epochs[index] = set(planned_epochs)
                            added.samples.append(sample)
                            added.indexes.append(index)
                            added.runs.extend((index, e) for e in planned_epochs)
                            added.run_ids.extend((sample.id, e) for e in planned_epochs)
                            total_samples += len(planned_epochs)
                            sample_error_handler.total_samples = total_samples
                            # resolvable by the requeue directive, like a seed
                            if epoch is None:
                                sample_ids.append(sample.id)
                                added.all_epoch_ids.append(sample.id)
                                sample_indexes[str(sample.id)] = index
                            else:
                                added.explicit_epoch_runs.append((sample.id, epoch))
                                epoch_sample_indexes[
                                    SampleKey(str(sample.id), epoch)
                                ] = index
                        if over_limit:
                            py_logger.warning(
                                f"Sample limit ({limit_count}) reached: ignoring "
                                f"{over_limit} sample(s) added to the task."
                            )
                        return added

                    async def add_and_start(samples: list[EnqueuedSample]) -> bool:
                        """Add samples and start them; True if any started.

                        Added samples get the same run-level sandbox startup
                        as the seed (``task_init`` for configs not seen
                        before: image build/pull, validation, cleanup
                        registration) before they spawn; already-started
                        configs are a cheap no-op. A startup failure becomes
                        the error of each sample that needs that setup, so
                        the task and its other samples carry on.
                        """
                        added = add_samples(samples)
                        if (
                            logger.prior_seeded
                            and sample_source is not None
                            and sample_source.seed is not None
                        ):
                            # prior records the upfront seed left out: a
                            # limited feed's selection, and explicit epochs
                            # above `epochs` up to the prior's own count
                            prior_epochs = sample_source.seed.epochs
                            seed_keys = (
                                set(added.run_ids)
                                if limited_sample_feed
                                else {
                                    run
                                    for run in added.explicit_epoch_runs
                                    if epochs < run[1] <= prior_epochs
                                }
                            )
                            if seed_keys:
                                await logger.seed_added_samples(
                                    sample_source.seed.source, seed_keys
                                )
                        if added.runs:
                            record_samples_added(
                                logger.eval.eval_id,
                                len(added.runs),
                                sample_ids=added.all_epoch_ids,
                                sample_epochs=added.explicit_epoch_runs,
                            )
                            td.sample_complete(
                                complete=len(progress_results), total=total_samples
                            )
                        if (
                            added.samples
                            and options.startup_added_sandboxes is not None
                        ):
                            setup_errors = await options.startup_added_sandboxes(
                                added.samples
                            )
                            for index, setup_error in zip(
                                added.indexes, setup_errors, strict=True
                            ):
                                if setup_error is not None:
                                    sandbox_setup_errors[index] = setup_error
                        scheduler.add(added.runs)
                        return bool(added.runs)

                    async def feed_samples() -> None:
                        while True:
                            # checkpoint so a misbehaving source that never
                            # blocks (e.g. next_samples() returning []) keeps
                            # the loop cancellable instead of spinning hot
                            await anyio.lowlevel.checkpoint()
                            # samples buffered since the last cycle (callbacks
                            # returning samples / enqueue_sample) start first
                            buffered = enqueuer.drain()
                            if buffered:
                                await add_and_start(buffered)
                                continue
                            if scheduler.outstanding > 0:
                                await feeder_wake.wait()
                                continue
                            # fully idle: the task is complete once the sample
                            # limit is exhausted (don't consult the source for
                            # samples that could never run)
                            if remaining is not None and remaining <= 0:
                                break
                            # ask the source for more (may block) and finish
                            # when it is exhausted
                            more = await feed.next_samples()
                            if more is None:
                                # run samples enqueued while next_samples()
                                # was finishing rather than dropping them
                                # (enqueue_sample never drops silently); if
                                # any run, the source may be consulted again
                                if not await add_and_start(enqueuer.drain()):
                                    break
                            elif more:
                                await add_and_start(
                                    [EnqueuedSample(sample, None) for sample in more]
                                )

                    return await scheduler.run(
                        seed_plan,
                        run_sample,
                        feeder=feed_samples,
                        on_settle=feeder_wake.set,
                    )

                # the sample fanout: an injectable scheduler rather than a
                # one-shot tg_collect, so the control channel's requeue
                # directive can re-add an errored/cancelled sample to the
                # live run (design/ctl/sample-requeue.md) — including a
                # SampleSource-driven run, whose feeder runs inside the
                # same fanout
                def on_requeue_accept(
                    sample_id: int | str, epoch: int
                ) -> ScoresByScorer | None:
                    # un-tick the prior terminal outcome's progress and drop
                    # its superseded score from the live results so the bar
                    # and metrics reflect the re-opened work (a re-run that
                    # scores re-adds it via sample_complete; a re-run that
                    # ends unscored — e.g. a task cancel — must not leave the
                    # stale score in the metrics display or the cancellation
                    # path's partial eval_results). The popped score is
                    # returned so the handle can stash it for a possible
                    # withdraw (un-requeue).
                    progress(-SAMPLE_TOTAL_PROGRESS_UNITS)
                    return progress_results.pop((sample_id, epoch), None)

                def on_requeue_withdrawn(
                    sample_id: int | str,
                    epoch: int,
                    popped_score: ScoresByScorer | None,
                ) -> None:
                    # restore what on_requeue_accept retracted: the withdrawn
                    # re-run never runs, so the prior outcome's progress tick
                    # and score (present only when the prior scored, e.g.
                    # score_on_error) stand again
                    progress(SAMPLE_TOTAL_PROGRESS_UNITS)
                    if popped_score is not None:
                        progress_results[(sample_id, epoch)] = popped_score

                sample_scheduler = SampleScheduler()
                sample_requeue = SampleRequeue(
                    eval_id=logger.eval.eval_id,
                    scheduler=sample_scheduler,
                    sample_error=sample_error_handler,
                    sample_indexes=sample_indexes,
                    epoch_sample_indexes=epoch_sample_indexes,
                    checkpoints_dir=eval_checkpoints_dir,
                    on_accept=on_requeue_accept,
                    on_withdraw=on_requeue_withdrawn,
                )
                set_sample_requeue(logger.eval.eval_id, sample_requeue)
                seed_plan = [
                    (sample_index, epoch)
                    for epoch in range(1, epochs + 1)
                    for sample_index in range(store_len)
                ]
                if sample_feed is not None:
                    # created together with sample_feed's registration above
                    assert sample_enqueuer is not None
                    keyed_results = await run_samples_dynamic(
                        sample_feed, sample_enqueuer, sample_scheduler
                    )
                else:
                    keyed_results = await sample_scheduler.run(seed_plan, run_sample)
                sample_results = list(keyed_results.values())

            # compute and record metrics if we have scores
            completed_scores = [
                score_dict
                for score_dict in sample_results
                if isinstance(score_dict, dict)
            ]

            early_stops = [
                stopped_sample
                for stopped_sample in sample_results
                if isinstance(stopped_sample, EarlyStop)
            ]

            # call early stopping if we have it
            stopping_summary: EarlyStoppingSummary | None = None
            if options.task.early_stopping is not None:
                stopping_metadata = await options.task.early_stopping.complete_task()
                stopping_summary = EarlyStoppingSummary(
                    manager=stopping_manager,
                    early_stops=early_stops,
                    metadata=stopping_metadata,
                )

            if len(completed_scores) > 0:
                results, reductions = eval_results(
                    samples=total_samples,
                    scores=completed_scores,
                    reducers=task.epochs_reducer,
                    scorers=scorers,
                    metrics=task.metrics,
                    scorer_names=scorer_names,
                    early_stopping=stopping_summary,
                    # see eval_results() for why this isn't len(scores)
                    completed_samples=(
                        logger.samples_completed if log_samples else None
                    ),
                    headline_metric=task.headline_metric,
                )

            # collect eval data
            collect_eval_data(stats)

            # use the SampleErrorHandler's authoritative count (incremented in
            # handle_error() exactly once per sample after retries are
            # exhausted). With score_on_error, an errored sample that was still
            # scored returns a populated score dict rather than None, so counting
            # errors via `result is None` would miss them.
            sample_error_count = sample_error_handler.error_count
            mark_log_as_error = _should_eval_fail(
                sample_error_count, total_samples, config.fail_on_error
            )

            # finish
            eval_log = await finish_task_log(
                status="error" if mark_log_as_error else "success",
                stats=stats,
                results=results,
                reductions=reductions,
            )

            await emit_task_end(logger, eval_log, task_end_pending, raise_limits=True)

            # display task summary
            td.complete(
                TaskSuccess(
                    samples_completed=logger.samples_completed,
                    stats=stats,
                    results=results or EvalResults(),
                )
            )

        except anyio.get_cancelled_exc_class():
            with anyio.CancelScope(shield=True):
                if logger.finished:
                    # the cancellation landed after the log was written (e.g.
                    # in an on_task_end hook): show the task as it ended and
                    # keep that log (the caller returns it for the task's own
                    # abort/retry)
                    td.complete(
                        TaskSuccess(
                            samples_completed=logger.samples_completed,
                            stats=stats,
                            results=results or EvalResults(),
                        )
                    )
                    raise

                # collect eval data
                collect_eval_data(stats)

                # compute partial results from samples that completed. Their
                # later epochs may not have run, and a metric can reject that
                # partial reduction, so a failure leaves the results out
                # rather than leaving the log unwritten
                if len(progress_results) > 0:
                    try:
                        results, reductions = eval_results(
                            samples=total_samples,
                            scores=list(progress_results.values()),
                            reducers=task.epochs_reducer,
                            scorers=scorers,
                            metrics=task.metrics,
                            scorer_names=scorer_names,
                            # see eval_results() for why this isn't len(scores)
                            completed_samples=(
                                logger.samples_completed if log_samples else None
                            ),
                            headline_metric=task.headline_metric,
                        )
                    except Exception as ex:
                        py_logger.warning(
                            "Unable to compute metrics for the cancelled task "
                            f"(results left out of the log): {exception_message(ex)}"
                        )
                        results, reductions = None, None

                if task_cancel and task_cancel.cancel_type in ("abort", "retry"):
                    # User-initiated cancel (abort/retry) — log as error so
                    # eval_set doesn't interpret it as external cancellation.
                    # A stamped graceful resolution (score/error/drain) never
                    # fires the task's cancel scope, so a cancellation
                    # arriving with one pending is external (ctrl+c) and
                    # takes the cancelled path below, preserving its usual
                    # semantics.
                    cancel_ex = TerminateTaskError(
                        f"Task cancelled by user ({task_cancel.cancel_type})"
                    )
                    error = eval_error(cancel_ex, TerminateTaskError, cancel_ex, None)
                    eval_log = await finish_task_log(
                        status="error",
                        stats=stats,
                        results=results,
                        reductions=reductions,
                        error=error,
                    )
                    await emit_task_end(
                        logger, eval_log, task_end_pending, raise_limits=False
                    )
                    td.complete(
                        row_errors.add(
                            TaskError.from_exception(
                                logger.samples_completed,
                                TerminateTaskError,
                                cancel_ex,
                                None,
                            )
                        )
                    )
                else:
                    # External cancellation (ctrl+c)
                    eval_log = await finish_task_log(
                        status="cancelled",
                        stats=stats,
                        results=results,
                        reductions=reductions,
                    )
                    await emit_task_end(
                        logger, eval_log, task_end_pending, raise_limits=False
                    )
                    td.complete(TaskCancelled(logger.samples_completed, stats))

        except TaskRetryAbandonedError:
            # abandoned at attempt start (before register_eval) — propagate
            # to the dispatcher, which maps it to a side-effect-free finalize
            # and discards this attempt's never-started log entry; writing an
            # error log here would supersede the errored prior attempt's log,
            # which must remain the task's final state. The row is completed
            # as cancelled so the display counts it as finished; no samples
            # ran in this attempt, and its log location is cleared because
            # the dispatcher discards that log.
            profile.log_location = ""
            collect_eval_data(stats)
            td.complete(TaskCancelled(0, stats))
            raise

        except BaseException as ex:
            if options.debug_errors:
                raise
            else:
                # get exception info
                type, value, traceback = sys.exc_info()
                type = type if type else BaseException
                value = value if value else ex

                # build eval error
                error = eval_error(ex, type, value, traceback)

                # collect eval data
                collect_eval_data(stats)

                # finish with error status
                try:
                    with abort_bounded_write(task_cancel):
                        eval_log = await finish_task_log(
                            status="error",
                            stats=stats,
                            results=results,
                            reductions=reductions,
                            error=error,
                        )
                except TimeoutError:
                    # the dispatcher reports the attempt as a failed write and
                    # moves on, so the display must still show it finished
                    td.complete(
                        row_errors.add(
                            TaskError.from_exception(
                                logger.samples_completed, type, value, traceback
                            )
                        )
                    )
                    raise
                await emit_task_end(
                    logger, eval_log, task_end_pending, raise_limits=False
                )

                # display it
                td.complete(
                    row_errors.add(
                        TaskError.from_exception(
                            logger.samples_completed, type, value, traceback
                        )
                    )
                )

        finally:
            if sample_enqueuer_token is not None:
                clear_sample_enqueuer(sample_enqueuer_token)
            if isinstance(sample_feed, HandleChannel):
                sample_feed.detach()

            # every sample task has exited by here (the try encloses the task
            # group), so any still-unaccounted samples can no longer record
            finalize_eval(logger.eval.eval_id)

            # cleanup disk sample store if used (here rather than after the
            # `with` so an attempt abandoned before register_eval, which
            # unwinds past the rest of task_run, still unlinks the temp file)
            if isinstance(sample_store, DiskSampleStore):
                sample_store.close()

            # an exception escaping the handlers above (a debug_errors
            # re-raise, a failed log write, a hook raising cancellation)
            # leaves started hooks without their end: give them the written
            # log, or else an errored one. For an exception _run_task
            # converts, that errored log is the result it returns; a
            # cancellation before the write completes can leave eval() with
            # no log for this task
            if task_end_pending and (escaping := sys.exc_info()[1]) is not None:
                await emit_task_end(
                    logger,
                    logger.finished_log or unwritten_task_log(logger, escaping),
                    task_end_pending,
                    raise_limits=False,
                )

    # notify the view module that an eval just completed
    # (in case we have a view polling for new evals)
    view_notify_eval(location)

    assert eval_log is not None

    try:
        # Log file locations are emitted to the "new" hooks via the "task end" event,
        if (
            await send_telemetry_legacy("eval_log_location", eval_log.location)
            == "not_handled"
        ):
            # Converting the eval log to JSON is expensive. Only do so if
            # eval_log_location was not handled.
            await send_telemetry_legacy("eval_log", eval_log_json_str(eval_log))
    except Exception as ex:
        py_logger.warning(f"Error occurred sending telemetry: {exception_message(ex)}")

    # restore sandbox limits
    reset_sandbox_limits(limit_tokens)

    # return eval log (the caller reports it to the run's TaskSource, see
    # notify_task_source)
    return eval_log


def update_metrics_display_fn(
    update_fn: Callable[[list[TaskDisplayMetric]], None],
    initial_interval: float = 0,
    min_interval: float = 0.9,
    display_metrics: bool = True,
    headline_metric: HeadlineMetric | None = None,
) -> Callable[
    [
        int,
        list[ScoresByScorer],
        list[Scorer] | None,
        list[str] | None,
        ScoreReducer | list[ScoreReducer] | None,
        list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]] | None,
    ],
    None,
]:
    next_compute_time = time.perf_counter() + initial_interval

    def compute(
        sample_count: int,
        sample_scores: list[ScoresByScorer],
        scorers: list[Scorer] | None,
        scorer_names: list[str] | None,
        reducers: ScoreReducer | list[ScoreReducer] | None,
        metrics: list[Metric | dict[str, list[Metric]]]
        | dict[str, list[Metric]]
        | None,
    ) -> None:
        # Don't compute metrics if they are not being displayed
        if not display_metrics:
            return None

        nonlocal next_compute_time
        time_start = time.perf_counter()
        if time_start >= next_compute_time:
            # samples may not have run all their epochs yet, and a metric can
            # reject a partial reduction that the final results will accept
            # (the final results still raise on a real error), so a failure
            # here keeps the last metrics shown rather than ending the eval
            results: EvalResults | None
            try:
                results, _ = eval_results(
                    samples=sample_count,
                    scores=sample_scores,
                    reducers=reducers,
                    scorers=scorers,
                    metrics=metrics,
                    scorer_names=scorer_names,
                    headline_metric=headline_metric,
                )
            except Exception as ex:
                py_logger.debug(
                    f"Unable to compute progress metrics: {exception_message(ex)}"
                )
                results = None

            # Name, reducer, value
            task_metrics: list[TaskDisplayMetric] = []
            if results is not None and len(results.scores) > 0:
                # the progress line renders metrics[0], so lead with the
                # headline. Marked here, while the originating EvalScore is
                # still in hand and its full identity is available.
                headline_index = -1
                for score in results.scores:
                    for key, metric in score.metrics.items():
                        # first match only: a scorer declaring both plain and
                        # per-key metrics can emit two scores alike in every
                        # field a reference names, and the resolver took the
                        # first of those
                        is_headline = headline_index < 0 and _is_headline(
                            score, key, results.headline
                        )
                        if is_headline:
                            headline_index = len(task_metrics)
                        task_metrics.append(
                            TaskDisplayMetric(
                                scorer=score.name,
                                scorer_name=score.scorer,
                                name=key,
                                value=metric.value,
                                reducer=score.reducer,
                                params=metric.params,
                                headline=is_headline,
                            )
                        )
                if headline_index > 0:
                    task_metrics.insert(0, task_metrics.pop(headline_index))
                update_fn(task_metrics)

            # determine how long to wait before recomputing metrics
            time_end = time.perf_counter()
            elapsed_time = time_end - time_start
            wait = max(min_interval, elapsed_time * 10)
            next_compute_time = time_end + wait

    return compute


def _is_headline(
    score: EvalScore, metric_key: str, headline: HeadlineMetric | None
) -> bool:
    return (
        headline is not None
        and score.scorer == headline.scorer
        and score.name == headline.score
        and score.reducer == headline.reducer
        and metric_key == headline.metric
    )


def _sample_usage(state: TaskState) -> "_SampleUsage":
    """The just-finished sample's ``tokens`` / ``messages`` for the eval totals.

    Model usage is read from the sample-scoped contextvar (still set on this
    coroutine even though the ``active_sample`` context has exited by the
    terminal block). Passed to the `SampleTerminalReporter` terminal methods,
    which accumulate it into the eval totals.
    """
    return _SampleUsage(
        tokens=sum(u.total_tokens for u in sample_model_usage().values()),
        messages=len(state.messages),
    )


def _sample_started() -> float | None:
    """The just-finished sample's start time, for the eval's running-min start.

    Read from the same sample-scoped timing contextvar that backs the logged
    ``started_at`` (set when the sample began, still in scope in the terminal
    block). Passed to ``record_sample_*`` so the eval's reported start pins to
    its first sample even when that sample finished before any control poll
    (see ``EvalState.started_at``). ``None`` for a sample that never started.
    """
    started = sample_start_datetime()
    return started.timestamp() if started is not None else None


async def task_run_sample(
    *,
    task: Task,
    task_name: str,
    log_location: str,
    create_sample_state: Callable[[str | None], Awaitable[tuple[Sample, TaskState]]],
    input_media_plan: TaskInputMediaPlan,
    sandbox: SandboxEnvironmentSpec | None,
    checkpoint: CheckpointConfig | None,
    eval_checkpoint: CheckpointConfig | None,
    resume_checkpoint: ResumeCheckpoint | None,
    checkpoint_sourced: bool,
    max_sandboxes: int | None,
    sandbox_cleanup: bool,
    apply_sandbox_bindings: Callable[[SandboxEnvironmentSpec], None] | None,
    sandbox_setup_error: Exception | None,
    task_dir: str,
    plan: Plan,
    scorers: list[Scorer] | None,
    scorer_names: list[str] | None,
    scanner: "Scanners | None",
    cleanup: Callable[[TaskState], Awaitable[None]] | None,
    generate: Generate,
    logger: TaskLogger | None,
    log_images: bool,
    log_model_api: bool | None,
    sample_error: SampleErrorHandler,
    reporter: SampleTerminalReporter,
    fails_on_error: bool,
    early_stopping: EarlyStopping | None,
    task_cancel: TaskCancel | None,
    task_source: TaskSource | None,
    sample_feed: SampleSource | None,
    retry_on_error: int,
    score_on_error: bool,
    previous_attempt_errors: list[EvalRetryError],
    turn_limit: int | None,
    time_limit: int | None,
    working_limit: int | None,
    semaphore: contextlib.AbstractAsyncContextManager[Any],
    eval_set_id: str | None,
    run_id: str,
    task_id: str,
    scan_id: str | None = None,
    queue_hooks: SampleQueueHooks | None = None,
) -> SampleRunResult:
    """Run one sample run as a loop of error-retry attempts.

    An attempt that errors with retries remaining returns a `_SampleRetry`
    (after releasing the sample semaphore), and the loop advances the
    `SampleAttempt` — error history, carried sample uuid — and re-enters;
    the retry re-acquires the semaphore, so it goes to the back of the
    sample queue. Each retry resolves the latest committed checkpoint so
    progress from the preceding attempt is restored. Any other attempt
    outcome is the run's result (terminal exceptions — cancellation,
    fail-on-error — propagate as exceptions).
    See design/sample-lifecycle.md for the run's full state diagram.
    """
    attempt = SampleAttempt(retry_limit=retry_on_error)
    while True:
        result = await _task_run_sample_attempt(
            task=task,
            task_name=task_name,
            log_location=log_location,
            create_sample_state=create_sample_state,
            input_media_plan=input_media_plan,
            sandbox=sandbox,
            checkpoint=checkpoint,
            eval_checkpoint=eval_checkpoint,
            resume_checkpoint=resume_checkpoint,
            checkpoint_sourced=checkpoint_sourced,
            max_sandboxes=max_sandboxes,
            sandbox_cleanup=sandbox_cleanup,
            apply_sandbox_bindings=apply_sandbox_bindings,
            sandbox_setup_error=sandbox_setup_error,
            task_dir=task_dir,
            plan=plan,
            scorers=scorers,
            scorer_names=scorer_names,
            scanner=scanner,
            cleanup=cleanup,
            generate=generate,
            logger=logger,
            log_images=log_images,
            log_model_api=log_model_api,
            sample_error=sample_error,
            reporter=reporter,
            fails_on_error=fails_on_error,
            early_stopping=early_stopping,
            task_cancel=task_cancel,
            task_source=task_source,
            sample_feed=sample_feed,
            score_on_error=score_on_error,
            attempt=attempt,
            previous_attempt_errors=previous_attempt_errors,
            turn_limit=turn_limit,
            time_limit=time_limit,
            working_limit=working_limit,
            semaphore=semaphore,
            eval_set_id=eval_set_id,
            run_id=run_id,
            task_id=task_id,
            scan_id=scan_id,
            # forward the queue-lifecycle hooks: a retry re-park re-stamps
            # arrival, so the re-parked sample reads as at-the-queue
            # (cancellable) rather than permanently departed
            queue_hooks=queue_hooks,
        )
        if isinstance(result, _SampleRetry):
            attempt = attempt.advance(result)
            continue
        return result


async def _task_run_sample_attempt(
    *,
    task: Task,
    task_name: str,
    log_location: str,
    create_sample_state: Callable[[str | None], Awaitable[tuple[Sample, TaskState]]],
    input_media_plan: TaskInputMediaPlan,
    sandbox: SandboxEnvironmentSpec | None,
    checkpoint: CheckpointConfig | None,
    eval_checkpoint: CheckpointConfig | None,
    resume_checkpoint: ResumeCheckpoint | None,
    checkpoint_sourced: bool,
    max_sandboxes: int | None,
    sandbox_cleanup: bool,
    apply_sandbox_bindings: Callable[[SandboxEnvironmentSpec], None] | None,
    sandbox_setup_error: Exception | None,
    task_dir: str,
    plan: Plan,
    scorers: list[Scorer] | None,
    scorer_names: list[str] | None,
    scanner: "Scanners | None",
    cleanup: Callable[[TaskState], Awaitable[None]] | None,
    generate: Generate,
    logger: TaskLogger | None,
    log_images: bool,
    log_model_api: bool | None,
    sample_error: SampleErrorHandler,
    reporter: SampleTerminalReporter,
    fails_on_error: bool,
    early_stopping: EarlyStopping | None,
    task_cancel: TaskCancel | None,
    task_source: TaskSource | None,
    sample_feed: SampleSource | None,
    score_on_error: bool,
    attempt: SampleAttempt,
    previous_attempt_errors: list[EvalRetryError],
    turn_limit: int | None,
    time_limit: int | None,
    working_limit: int | None,
    semaphore: contextlib.AbstractAsyncContextManager[Any],
    eval_set_id: str | None,
    run_id: str,
    task_id: str,
    scan_id: str | None = None,
    queue_hooks: SampleQueueHooks | None = None,
) -> SampleRunResult | _SampleRetry:
    from inspect_ai.event import Event
    from inspect_ai.hooks._hooks import (
        drain_sample_events,
        emit_sample_attempt_end,
        emit_sample_attempt_start,
        emit_sample_end,
        emit_sample_event,
        emit_sample_init,
        emit_sample_scoring,
        emit_sample_start,
        start_sample_event_emitter,
    )

    # stamp queue arrival immediately before the park: the accept side of a
    # queued-sample cancel requires the key to be exactly *at the queue*
    # (design/ctl/queued-sample-cancel.md)
    if queue_hooks is not None:
        queue_hooks.enter()

    # execute under sample semaphore
    async with semaphore:
        # queued-sample cancel: stamp departure (every run — the accept-side
        # at-the-queue gate reads it) and discard a run cancelled while
        # parked. Ordered before the task-cancel drain check below: the
        # cancel accept already counted the sample, so the drain's own
        # record_sample_cancelled would double-count it.
        if queue_hooks is not None and queue_hooks.exit():
            reporter.discarded()
            return DISCARDED

        # a task cancel with a graceful sample resolution (score/error) — or a
        # task drain — is in flight: this sample never started, so it is
        # abandoned rather than resolved — terminal 'cancelled' for the eval's
        # counters, absent from the log (matching an abort's treatment of
        # still-queued samples). DISCARDED (not None) so an abandoned re-run
        # can't clobber its prior attempt's keyed score dict in the results.
        if task_cancel is not None and task_cancel.cancel_type in (
            "score",
            "error",
            "drain",
        ):
            # mark the key cancelled so the outcome is readable (the listing,
            # and the cancel resolver's idempotent no-op — without it a
            # departed key with no record reads "initializing" forever)
            if queue_hooks is not None:
                queue_hooks.abandon()
            reporter.cancelled()
            return DISCARDED

        # materialize sample+state lazily (deferred until semaphore acquired)
        sample, state = await create_sample_state(attempt.sample_uuid)

        # reset at the top of the attempt (not just before the limit scopes
        # open) so that an attempt failing during init doesn't log the prior
        # attempt's snapshot
        reset_sample_limit_data()

        # validate that we have sample_id (mostly for the typechecker)
        sample_id = sample.id
        if sample_id is None:
            raise ValueError("sample must have id to run")

        sample_record_writer = (
            logger.tamper_evident.sample_writer(
                logger.buffer_db, sample_id, state.epoch, attempt.number
            )
            if logger and logger.tamper_evident and logger.buffer_db
            else None
        )

        def on_sample_event_buffered(
            event: Event, call_attachments: Mapping[str, str]
        ) -> None:
            if logger:
                logger.log_sample_event(sample_id, state.epoch, event, call_attachments)

        def on_sample_event(event: Event) -> None:
            emit_sample_event(
                eval_set_id=eval_set_id,
                run_id=run_id,
                eval_id=task_id,
                sample_id=state.uuid,
                event=event,
            )

        # initialise subtask and scoring context
        init_sample_model_data()
        set_sample_state(state)
        sample_transcript_bounded, history_provider = _sample_transcript_config(
            logger, sample_id, state.epoch
        )
        sample_transcript = Transcript(
            log_model_api=log_model_api,
            bounded=sample_transcript_bounded,
            resident_tail=DEFAULT_RESIDENT_TAIL,
            history_provider=history_provider,
        )
        init_transcript(sample_transcript)
        init_subtask_store(state.store)
        sample_transcript._subscribe_store(on_sample_event_buffered)
        sample_transcript._subscribe(on_sample_event)
        init_sample_record_writer(sample_record_writer)
        if scorers:
            init_scoring_context(scorers, Target(sample.target), scorer_names)
        init_sample_assistant_internal()

        # use sandbox if provided
        #
        # The sandbox CM's `__aexit__` is wrapped only after the sample's own
        # cancel was caught upstream. A cancel that first arrives during
        # cleanup can interrupt it; once scoring has finished, the outer
        # cancellation handler below records that cancel and continues to log
        # the in-flight sample.
        sandboxenv_cm = (
            aexit_shielded_when(
                sandboxenv_context(
                    task_name,
                    sandbox,
                    max_sandboxes,
                    sandbox_cleanup,
                    sample,
                    task_dir,
                    apply_setup_bindings=apply_sandbox_bindings,
                ),
                lambda: isinstance(failure, _AttemptCancel),
            )
            if sandbox or sample.sandbox is not None
            else contextlib.nullcontext()
        )

        # resolve checkpoint config across all three levels with
        # precedence eval > sample > task (per-field merge — see
        # `merge_checkpoint_configs`).
        resolved_checkpoint = merge_checkpoint_configs(
            checkpoint,
            sample.checkpoint,
            eval_checkpoint,
            on_checkpoint=task.on_checkpoint,
            on_resume=task.on_resume,
        )

        # set once this attempt has counted toward fail_on_error
        error_counted = False

        # helper to handle exceptions (will throw if we've exceeded the limit)
        def handle_error(ex: BaseException) -> _AttemptError:
            nonlocal attempt, score_on_error, error_counted

            # report the sentinel's own error, from the solver or scorers
            inner = inner_exception(ex) if isinstance(ex, Exception) else ex
            if isinstance(inner, SentinelFailure):
                ex = decisive_sentinel_exception(inner.error)

            # a failed tamper-evident store write stops the eval: no retry, no
            # score (also when the solver raised a different error in its place)
            if sample_record_writer is not None and sample_record_writer.failed:
                attempt = replace(attempt, retry_limit=len(attempt.errors))
                score_on_error = False

            # a refused sample would be refused again, and never ran
            if isinstance(inner, SampleRefusedError):
                attempt = replace(attempt, retry_limit=len(attempt.errors))
                score_on_error = False

            # helper to log sample error
            def log_sample_error() -> None:
                msg = f"Sample error (id: {sample.id}, epoch: {state.epoch}): {exception_message(ex)})"
                # a stamped interrupt suppresses the retry (the attempt is
                # abandoned as cancelled instead — see the retry decision at
                # the tail), so promise neither a retry nor a score
                if attempt.retries_remaining > 0:
                    if active.interrupt_action is None:
                        msg = f"{msg}. Sample will be retried."
                    else:
                        msg = f"{msg}. Sample will be cancelled."
                elif score_on_error:
                    msg = f"{msg}. Sample will be scored."
                py_logger.warning(msg)

            # if we have retries left then return EvalError
            if attempt.retries_remaining > 0:
                log_sample_error()
                return _AttemptError(
                    eval_error(ex, type(ex), ex, ex.__traceback__), None
                )
            else:
                err = sample_error(ex, counted=error_counted)
                error_counted = True
                # with score_on_error, suppress the raise so we can score the
                # sample; the sample still counted toward error_count on
                # sample_error() above, so the eval-level fail_on_error
                # threshold continues to apply.
                if score_on_error:
                    log_sample_error()
                    transcript()._event(ErrorEvent(error=err[0]))
                    return _AttemptError(err[0], None)
                # if we aren't raising the error then print a warning
                if err[1] is None:
                    log_sample_error()
                transcript()._event(ErrorEvent(error=err[0]))
                return _AttemptError(*err)

        # Derive agent name for the ACP picker / TUI meta row.
        agent_name = plan_agent_name(plan)

        async with (
            aexit_shielded_when(AsyncFilesystem(), lambda: True),
            active_sample(
                task=task_name,
                log_location=log_location,
                model=str(state.model),
                sample=sample,
                epoch=state.epoch,
                message_limit=state.message_limit,
                token_limit=state.token_limit,
                # the metering type is only meaningful when a ceiling is configured
                token_limit_type=state.token_limit_type
                if state.token_limit is not None
                else None,
                cost_limit=state.cost_limit,
                time_limit=time_limit,
                working_limit=working_limit,
                fails_on_error=fails_on_error or (attempt.retries_remaining > 0),
                transcript=sample_transcript,
                checkpoint=resolved_checkpoint,
                resume_checkpoint=resume_checkpoint,
                checkpoint_sourced=checkpoint_sourced,
                eval_set_id=eval_set_id,
                run_id=run_id,
                eval_id=task_id,
                agent_name=agent_name,
                # prior failed attempts (task-level seed + sample-level retries),
                # surfaced as the running sample's error history by the control channel
                error_retries=previous_attempt_errors + list(attempt.errors),
                # the uuid the logged EvalSample will carry — lets the control
                # channel keep one event cursor valid across running→terminal
                sample_uuid=state.uuid,
            ) as active,
        ):
            # check for early stopping
            if early_stopping is not None and logger is not None:
                early_stop = await early_stopping.schedule_sample(
                    state.sample_id, state.epoch
                )
                if early_stop is not None:
                    # the halt is terminal 'completed' (not an error)
                    await reporter.completed(state.sample_id, state.epoch)
                    return early_stop

            start_time: float | None = None
            failure: _AttemptError | _AttemptCancel | None = None
            solver_cancel: BaseException | None = None
            solvers_returned = False
            scoring_finished = False
            monitor_state_copied = False
            # the interrupt the solver phase handled; one stamped later (the
            # run task group already exited) only stamps the sample
            handled_interrupt: SampleCancelAction | None = None
            results: ScoresByScorer = {}
            limit: EvalSampleLimit | None = None
            sample_summary: EvalSampleSummary | None = None
            attempt_started = False
            sample_start_emitted = False
            sample_row_started = False
            # the realtime row's start is the sample's admission; the flushed
            # record's `started_at` is taken later, after sandbox init, and
            # falls back to this when init itself failed. Crash recovery dates
            # the sample from these (see `_recover._api`), comparing against
            # a prior record's completion, so full precision matters
            sample_admitted_at = datetime.now(timezone.utc)
            sample_time_limit: Limit | None = None

            def make_sample_summary() -> EvalSampleSummary:
                return EvalSampleSummary(
                    id=sample_id,
                    epoch=state.epoch,
                    uuid=state.uuid,
                    input=sample.input,
                    choices=sample.choices,
                    target=sample.target,
                    description=sample.description,
                    metadata=sample.metadata or {},
                    started_at=sample_admitted_at.isoformat(),
                )

            def record_error(ex: BaseException) -> None:
                """Record a sample error; a recorded cancellation stays the outcome."""
                nonlocal failure
                recorded = handle_error(ex)
                if isinstance(failure, _AttemptCancel):
                    failure = _AttemptCancel(
                        cancel=failure.cancel, error=recorded.error
                    )
                else:
                    failure = recorded

            def deciding_sentinel_failure() -> Exception | None:
                """The sentinel failure that decides the attempt's outcome, if any.

                The failure cancelled the attempt (`ActiveSample.sentinel_failed`)
                and is raised in place of whatever the solvers then did. An
                operator interrupt or a working limit the solver phase handled
                keeps its precedence.
                """
                if handled_interrupt is None and limit is None:
                    return active.sentinel_failure
                return None

            def record_cancel(ex: BaseException) -> None:
                nonlocal failure
                error = eval_error(ex, type(ex), ex, ex.__traceback__)
                transcript()._event(ErrorEvent(error=error))
                failure = _AttemptCancel(cancel=ex, error=error)

            async def emit_attempt_end(will_retry: bool) -> None:
                if sample_summary is None or not attempt_started:
                    return
                await emit_sample_attempt_end(
                    eval_set_id,
                    run_id,
                    task_id,
                    state.uuid,
                    summary=sample_summary,
                    attempt=attempt.number,
                    error=failure.error if failure else None,
                    will_retry=will_retry,
                )

            # begin init
            init_span = span("init", type="init")
            await init_span.__aenter__()
            cleanup_span: contextlib.AbstractAsyncContextManager[None] | None = (
                init_span
            )

            try:
                # Open the realtime sample row before media I/O so a
                # materialization failure can be logged and retried normally.
                sample_summary = make_sample_summary()
                if logger is not None and sample_id in input_media_plan:
                    await logger.start_sample(sample_summary)
                    sample_row_started = True

                # Probe inside the attempt's error boundary so storage failures
                # follow the same retry policy as other initialization errors.
                if not attempt.is_first and resolved_checkpoint is not None:
                    checkpoints_dir = eval_checkpoints_dir_from_config(
                        log_location, checkpoint, eval_checkpoint
                    )
                    resume_checkpoint = await resolve_resume_checkpoint(
                        checkpoints_dir,
                        sample_id,
                        state.epoch,
                    )
                    if resume_checkpoint is None and checkpoints_dir is not None:
                        # No committed checkpoint: packs a prior attempt
                        # uploaded without its record landing must not
                        # mix with the fresh repository provisioned in
                        # the same prefix.
                        await delete_sample_checkpoints_dir(
                            checkpoints_dir,
                            sample_id,
                            state.epoch,
                        )
                    active.checkpointer = create_checkpointer(
                        config=resolved_checkpoint,
                        log_location=log_location,
                        sample_id=sample_id,
                        epoch=state.epoch,
                        resume_checkpoint=resume_checkpoint,
                    )
                if checkpoint_sourced and resume_checkpoint is None:
                    raise RuntimeError(
                        "sample was given a checkpoint source but has no "
                        "committed checkpoint to restore"
                    )

                materialized_sample = await materialize_sample_input(
                    sample, input_media_plan
                )
                sample.input = materialized_sample.input
                state = deepcopy(
                    TaskState(
                        sample_id=state.sample_id,
                        epoch=state.epoch,
                        model=state.model,
                        input=sample.input,
                        target=state.target,
                        choices=sample.choices,
                        messages=sample_messages(sample),
                        message_limit=state.message_limit,
                        token_limit=state.token_limit,
                        token_limit_type=state.token_limit_type,
                        cost_limit=state.cost_limit,
                        completed=False,
                        metadata=state.metadata,
                        sample_uuid=state.uuid,
                    )
                )
                set_sample_state(state)
                init_subtask_store(state.store)
                sample_summary = make_sample_summary()

                # sample init event (remove file bodies as they have content or absolute paths)
                event_sample = sample.model_copy(
                    update=dict(files={k: "" for k in sample.files.keys()})
                    if sample.files
                    else None
                )
                transcript()._event(
                    SampleInitEvent(sample=event_sample, state=state_jsonable(state))
                )

                # emit sample init before sandbox creation
                # (only on the first attempt; not re-emitted when the sample is retried after an error)
                if attempt.is_first:
                    await emit_sample_init(
                        eval_set_id,
                        run_id,
                        task_id,
                        state.uuid,
                        sample_summary,
                    )

                if sandbox_setup_error is not None:
                    raise RuntimeError(
                        "Sandbox setup failed: "
                        f"{exception_message(sandbox_setup_error)}"
                    ) from sandbox_setup_error

                async with sandboxenv_cm:
                    try:
                        # update active sample wth sandboxes now that we are initialised
                        # (ensure that we still exit init context in presence of sandbox error)
                        try:
                            # publish the environments (the interim-scoring
                            # pass binds them into its scoring context —
                            # design/ctl/interim-scoring.md) and derive the
                            # VS Code connection info from that same
                            # publication so the two fields can't drift
                            active.sandbox_environments = (
                                sandbox_environments_context_var.get({}) or {}
                            )
                            active.sandboxes = await sandbox_connections(
                                active.sandbox_environments
                            )
                        finally:
                            await init_span.__aexit__(None, None, None)
                            cleanup_span = None

                        # record start time
                        start_time = time.monotonic()
                        init_sample_working_time(start_time)

                        # run sample w/ optional limits. This function's
                        # `task_id` param carries the per-attempt eval id;
                        # the override store wants the stable task id.
                        # Resolved through the eval registry rather than
                        # `logger` — the per-sample logger is None under
                        # --no-log-samples while the control channel stays
                        # fully targetable.
                        override_task_id = stable_task_id_for_eval(task_id)
                        time_limit_node = create_time_limit(time_limit)
                        sample_time_limit = time_limit_node
                        with (
                            sample_limit_override_scope(
                                override_task_id,
                                time=time_limit_node,
                                token=state._token_limit,
                                message=state._message_limit,
                            ),
                            state._token_limit,
                            state._cost_limit,
                            state._message_limit,
                            create_turn_limit(turn_limit),
                            time_limit_node,
                            create_working_limit(working_limit),
                        ):

                            async def run(tg: TaskGroup) -> None:
                                # access to state, limit, and errors
                                nonlocal state, limit, solver_cancel
                                nonlocal handled_interrupt, solvers_returned

                                try:
                                    # start the sample
                                    active.start(tg)

                                    # a task cancel arrived while this sample
                                    # was initializing (after it left the
                                    # queue, before it started — so the
                                    # control layer's interrupt of in-flight
                                    # samples missed it) — resolve it now
                                    # rather than running the plan. A
                                    # per-sample intent stamped in that window
                                    # already fired in start(), and interrupt()
                                    # keeps the first resolution.
                                    resolution = (
                                        task_cancel.cancel_type
                                        if task_cancel is not None
                                        else None
                                    )
                                    if resolution == "drain":
                                        # drain never interrupts in-flight
                                        # samples, but this one is not yet in
                                        # flight — it left the queue before
                                        # the stamp landed and must not start
                                        # new work: resolve it as cancelled
                                        # (transcript preserved, not counted
                                        # as an error; bypasses handle_error /
                                        # fail_on_error, so no downgrade is
                                        # needed)
                                        active.interrupt("cancel")
                                    elif resolution == "score" or resolution == "error":
                                        # an "error" resolution can slip past
                                        # the control layer's fails-on-error
                                        # gate while this sample materializes
                                        # (it is not yet registered in
                                        # active_samples()) — downgrade to
                                        # "score" so the auto-fail the gate
                                        # exists to prevent doesn't fire
                                        if (
                                            resolution == "error"
                                            and active.fails_on_error
                                        ):
                                            resolution = "score"
                                        active.interrupt(resolution)

                                    # monitor working limit in the background
                                    monitor_working_limit()

                                    # start background sample event emitter
                                    start_sample_event_emitter()

                                    # set progress for plan then run it
                                    async with span("solvers"):
                                        with sentinel_solving():
                                            state = await plan(state, generate)
                                    solvers_returned = True

                                # some 'cancel' exceptions are actually user interrupts or the
                                # result of monitor_working_limit() - for these exceptions we
                                # want to intercept them and apply the appropriate control flow
                                # so they can continue on and be scored.
                                except anyio.get_cancelled_exc_class() as ex:
                                    if active.interrupt_action:
                                        handled_interrupt = active.interrupt_action
                                        # record event
                                        interrupt_reason = (
                                            "Sample completed: interrupted by operator"
                                        )
                                        transcript()._event(
                                            SampleLimitEvent(
                                                type="operator",
                                                message=interrupt_reason,
                                            )
                                        )

                                        # handle the action
                                        match active.interrupt_action:
                                            case "score":
                                                # continue to scoring (capture the most recent state)
                                                state = sample_state() or state
                                                limit = EvalSampleLimit(
                                                    type="operator",
                                                    limit=1,
                                                    reason=interrupt_reason,
                                                )
                                            case "error":
                                                # default error handling — but
                                                # with a distinct exception:
                                                # this terminal is counted in
                                                # the *errored* bucket, and
                                                # recording the cancellation
                                                # exception's repr would make
                                                # message-based classification
                                                # (sample show/list, requeue
                                                # reconciliation, retry
                                                # seeding) treat it as
                                                # cancelled
                                                operator_error = RuntimeError(
                                                    "Sample errored: interrupted by operator"
                                                )
                                                operator_error.__cause__ = ex
                                                record_error(operator_error)
                                            case "cancel":
                                                # resolve as an external cancel
                                                # would: transcript preserved,
                                                # no scoring, and not counted
                                                # as a genuine error (bypasses
                                                # handle_error / fail_on_error)
                                                record_cancel(ex)

                                    elif active.limit_exceeded_error:
                                        err = active.limit_exceeded_error
                                        # Record a SampleLimitEvent ONLY for a working-time
                                        # limit. `sample.limit_exceeded()` (which set
                                        # `limit_exceeded_error` and cancelled us) has two
                                        # callers: monitor_working_limit(), which records no
                                        # event of its own — so here we are its sole recorder
                                        # — and the sandbox service, which surfaces a bridged
                                        # message/token/cost limit that ALREADY recorded its
                                        # own event at its detection point (e.g.
                                        # check_message_limit). Recording the latter here would
                                        # both duplicate that event and mislabel it "working".
                                        if err.type == "working":
                                            transcript()._event(
                                                SampleLimitEvent(
                                                    type=err.type,
                                                    message=err.message,
                                                    limit=err.limit,
                                                )
                                            )

                                        # capture most recent state for scoring
                                        state = sample_state() or state
                                        limit = EvalSampleLimit(
                                            type=err.type,
                                            limit=err.limit
                                            if err.limit is not None
                                            else -1,
                                            reason=err.message,
                                        )

                                    # not an interrupt or a limit: either an external cancel
                                    # (which the task group re-raises) or a cancellation nothing
                                    # in inspect is delivering (which the group absorbs)
                                    else:
                                        solver_cancel = ex
                                        raise
                                finally:
                                    # ensures that monitor_working_limit() and any coroutines
                                    # created w/ background() are cancelled
                                    tg.cancel_scope.cancel()

                            try:
                                # emit/log sample start
                                if logger is not None and not sample_row_started:
                                    await logger.start_sample(sample_summary)

                                # once per run, by the first attempt that
                                # gets here
                                if not attempt.sample_started:
                                    sample_start_emitted = True
                                    await emit_sample_start(
                                        eval_set_id,
                                        run_id,
                                        task_id,
                                        state.uuid,
                                        sample_summary,
                                    )

                                await emit_sample_attempt_start(
                                    eval_set_id,
                                    run_id,
                                    task_id,
                                    state.uuid,
                                    sample_summary,
                                    attempt=attempt.number,
                                )
                                attempt_started = True

                                async with anyio.create_task_group() as tg:
                                    tg.start_soon(run, tg)
                                if (
                                    solver_cancel is not None
                                    and deciding_sentinel_failure() is None
                                ):
                                    # the group exited normally, so no enclosing scope was
                                    # cancelled: nothing inspect issued cancelled the solver
                                    raise RuntimeError(
                                        "Sample errored: solver cancelled by an unattributed "
                                        "cancellation (not a sample limit, an operator "
                                        "interrupt, or an eval cancel)"
                                    ) from solver_cancel
                                # a limit swallowed by the solvers or by work
                                # that finished in the group's cleanup; a
                                # resume for scoring restores spent budgets
                                # on purpose
                                if solvers_returned and not (
                                    resume_checkpoint is not None
                                    and resume_checkpoint.attempt
                                    == "resume_for_scoring"
                                ):
                                    check_sample_limits_at_exit()
                            except Exception as ex:
                                if deciding_sentinel_failure() is None:
                                    raise_unwrapped(ex, first_or_combined_limit(ex))
                            finally:
                                # capture sample limits
                                record_sample_limit_data(
                                    len((sample_state() or state).messages)
                                )
                            # raised outside the handler: the error it replaces
                            # may have the failure as its cause
                            sentinel_failure = deciding_sentinel_failure()
                            if sentinel_failure is not None:
                                raise sentinel_failure

                    except SandboxTimeoutError as ex:
                        # leaves past the marker below, and the end hooks
                        # still run
                        active.solve_ended()
                        raise RuntimeError(str(ex)) from ex

                    except TimeoutError:
                        # Scoped time limits manifest themselves as LimitExceededError, not
                        # TimeoutError.
                        py_logger.warning(
                            "Unexpected timeout error reached top of sample stack. Are you handling TimeoutError when applying timeouts?"
                        )

                        # capture most recent state for scoring
                        state = sample_state() or state

                    except LimitExceededError as ex:
                        # capture most recent state for scoring
                        state = sample_state() or state
                        limit = EvalSampleLimit(
                            type=ex.type,
                            limit=ex.limit if ex.limit is not None else -1,
                            reason=ex.message,
                        )

                    except TerminateSampleError as ex:
                        # emit event
                        transcript()._event(
                            SampleLimitEvent(
                                type="operator", limit=1, message=ex.reason
                            )
                        )

                        # capture most recent state for scoring
                        state = sample_state() or state
                        limit = EvalSampleLimit(
                            type="operator", limit=1, reason=ex.reason
                        )

                    except anyio.get_cancelled_exc_class() as ex:
                        with anyio.CancelScope(shield=True):
                            record_cancel(ex)

                    except Exception as ex:
                        # A task group's errors are unwrapped where the group
                        # ends, above. A single error still in a group here
                        # left that handler beside a cancellation, which an
                        # enclosing scope has since taken, as when it is
                        # raised under Trio once the sample's time limit has
                        # run out. It is recorded as on asyncio, where it
                        # arrives on its own. A group of several failures is
                        # recorded whole, so none is lost from the traceback.
                        if _single_failure(ex):
                            try:
                                raise_unwrapped(ex, inner_exception(ex))
                            except Exception as unwrapped:
                                record_error(unwrapped)
                        else:
                            record_error(ex)

                    # every solver exit that reaches scoring (a return, a
                    # limit, an operator score interrupt) passes here; the
                    # checkpointer is the attempt's own (a sample retry
                    # replaces it above). `Model.generate` refuses a model
                    # call before this; it catches an agent that calls none
                    if (
                        failure is None
                        and checkpoint_sourced
                        and not active.checkpointer.was_entered
                    ):
                        record_error(
                            RuntimeError(
                                "sample was given a checkpoint source but its "
                                "agent never entered checkpointer(); nothing "
                                "was restored"
                            )
                        )

                    # mark completed
                    state.completed = True
                    active.solve_ended()

                    # set timeout for scoring. if the original timeout was hit we still
                    # want to provide opportunity for scoring, but we don't necessarily
                    # want to wait the full timeout again (especially in the case where
                    # the cause of the timeout is a hung container and scoring requires
                    # interacting with the container). as a middle ground we use half
                    # of the original timeout value for scoring.
                    scoring_time_limit = time_limit / 2 if time_limit else None

                    set_sample_state(state)
                    if state.scores is None:
                        state.scores = {}
                    solver_score_names = [*state.scores]

                    # scoring
                    with anyio.CancelScope(shield=isinstance(failure, _AttemptCancel)):
                        await emit_sample_scoring(
                            eval_set_id,
                            run_id,
                            task_id,
                            state.uuid,
                        )
                        try:
                            # timeout during scoring will result in an ordinary sample error
                            with create_time_limit(scoring_time_limit):
                                # score on success, or when score_on_error is on
                                # for the final attempt (no retries left, not cancelled)
                                if failure is None or (
                                    score_on_error
                                    and attempt.retries_remaining == 0
                                    and isinstance(failure, _AttemptError)
                                ):
                                    # once, even when the copy fails the sample
                                    monitor_state_copied = True
                                    await copy_sidecar_monitor_state(state, final=True)
                                    async with span(name="scorers"):
                                        for scorer_idx, scorer in enumerate(
                                            scorers or []
                                        ):
                                            scorer_name = (
                                                scorer_names[scorer_idx]
                                                if scorer_names
                                                else unique_scorer_name(
                                                    scorer,
                                                    list(
                                                        {*solver_score_names, *results}
                                                    ),
                                                )
                                            )
                                            async with span(
                                                name=scorer_name, type="scorer"
                                            ):
                                                if not scorer:
                                                    continue
                                                with sentinel_scope(
                                                    "scorer", final=True
                                                ):
                                                    score_result = await scorer(
                                                        state, Target(sample.target)
                                                    )
                                                if scorer_name in state.scores:
                                                    raise RuntimeError(
                                                        f"Scorer {scorer_name} has modified state.scores"
                                                    )
                                                if score_result is not None:
                                                    state.scores[scorer_name] = (
                                                        score_result
                                                    )

                                                    transcript()._event(
                                                        ScoreEvent(
                                                            score=score_result,
                                                            target=sample.target,
                                                            scorer=scorer_name,
                                                            scorer_args=registry_params(
                                                                scorer
                                                            )
                                                            if has_registry_params(
                                                                scorer
                                                            )
                                                            else None,
                                                            model_usage=sample_model_usage()
                                                            or None,
                                                            role_usage=sample_role_usage()
                                                            or None,
                                                        )
                                                    )

                                                    results[scorer_name] = SampleScore(
                                                        score=score_result,
                                                        sample_id=sample.id,
                                                        sample_metadata=state.metadata,
                                                        scorer=registry_unqualified_name(
                                                            scorer
                                                        ),
                                                    )

                                for name in solver_score_names:
                                    score = state.scores[name]
                                    transcript()._event(
                                        ScoreEvent(
                                            score=score,
                                            target=sample.target,
                                            scorer=name,
                                            model_usage=sample_model_usage() or None,
                                            role_usage=sample_role_usage() or None,
                                        )
                                    )
                                    results[name] = SampleScore(
                                        score=score,
                                        sample_id=state.sample_id,
                                        sample_metadata=state.metadata,
                                    )

                        except anyio.get_cancelled_exc_class() as ex:
                            with anyio.CancelScope(shield=True):
                                if active.interrupt_action:
                                    transcript()._event(
                                        SampleLimitEvent(
                                            type="operator",
                                            message="Unable to score sample due to operator interruption",
                                        )
                                    )

                                record_cancel(ex)

                        except Exception as ex:
                            if handled_interrupt is not None:
                                # Operator-interrupted: log to transcript but
                                # don't propagate to error/retry. The operator
                                # EvalSampleLimit is set in the run() handler.
                                scorer_error = eval_error(
                                    ex, type(ex), ex, ex.__traceback__
                                )
                                transcript()._event(ErrorEvent(error=scorer_error))
                            else:
                                record_error(ex)
                        finally:
                            scoring_finished = True

                            # run task cleanup if required (inside sandbox context)
                            if cleanup is not None:
                                with anyio.CancelScope(shield=True):
                                    try:
                                        await cleanup(state)
                                    except Exception as ex:
                                        py_logger.warning(
                                            f"Exception occurred during task cleanup: {ex}",
                                            exc_info=ex,
                                        )

            except anyio.get_cancelled_exc_class() as ex:
                if not scoring_finished:
                    raise
                with anyio.CancelScope(shield=True):
                    record_cancel(ex)

            except Exception as ex:
                record_error(ex)
            finally:
                # cleanup the task init span if required
                if cleanup_span is not None:
                    with anyio.CancelScope(shield=isinstance(failure, _AttemptCancel)):
                        await cleanup_span.__aexit__(None, None, None)

            # the sample to deliver to the run's sources (SampleSource /
            # TaskSource) once the completion block below has exited (see there)
            source_sample: EvalSample | None = None

            # complete the sample if there is no error or if there is no retry_on_error in play
            with anyio.CancelScope(shield=isinstance(failure, _AttemptCancel)):
                # drain sample events for both completion and retry paths
                await drain_sample_events()

                outcome: _AttemptOutcome = _attempt_outcome(
                    failure=failure,
                    handled_interrupt=handled_interrupt,
                    retries_remaining=attempt.retries_remaining,
                )

                if not isinstance(outcome, _AttemptRetry):
                    reporter.progress()

                    # a sample saved without being scored keeps its monitor
                    # state too, as in process, for `inspect score` to read
                    if not monitor_state_copied:
                        await save_sidecar_monitor_state(
                            state, cancelled=isinstance(outcome, _AttemptCancelled)
                        )

                    if sample_record_writer is not None:
                        await sample_record_writer.close(results)

                    sidecar_stats = sidecar_sample_stats(
                        state.uuid, cancelled=isinstance(outcome, _AttemptCancelled)
                    )

                    # ensure there are no base64 images in sample or messages
                    if not log_images:
                        sample = sample_without_base64_content(sample)
                        state = state_without_base64_content(state)

                    # emit/log sample end
                    def make_eval_sample(include_events: bool = True) -> EvalSample:
                        # the effective time limit, read off the sample's root
                        # time node so it resolves a live retune exactly as the
                        # message/token ceilings do through the state's limit
                        # nodes; a sample that failed before its limit scopes
                        # were created stamps the launch value (as the other
                        # ceilings do)
                        if sample_time_limit is not None:
                            effective_time_limit = (
                                round(sample_time_limit.limit)
                                if sample_time_limit.limit is not None
                                else None
                            )
                        else:
                            effective_time_limit = time_limit
                        return create_eval_sample(
                            start_time=start_time,
                            sample=sample,
                            state=state,
                            scores=results,
                            error=failure.error if failure else None,
                            limit=limit,
                            # the logged sample carries the full retry history:
                            # prior task attempts followed by this eval's
                            # sample-level retries
                            error_retries=previous_attempt_errors
                            + list(attempt.errors),
                            time_limit=effective_time_limit,
                            started_at=sample_start_datetime() or sample_admitted_at,
                            include_events=include_events,
                            sidecar_stats=sidecar_stats,
                        )

                    with anyio.CancelScope(
                        shield=not isinstance(outcome, _AttemptCompleted)
                    ):
                        if logger:
                            # When the full event history is still resident in
                            # memory we can log the sample directly from memory
                            # rather than reading every event back out of the
                            # realtime buffer DB and re-validating it. This is the
                            # case whenever realtime logging is off (no buffer DB)
                            # OR the transcript was not bounded-evicted (events
                            # never exceeded the resident tail — the common case for
                            # high-throughput runs). Only fall back to the streaming
                            # read-back when events were actually evicted.
                            log_from_memory = (
                                logger.buffer_db is None
                                or not sample_transcript.history.resident_events_truncated
                            )
                            materialize_full_sample = (
                                log_from_memory
                                or _finalization_consumes_events(
                                    scanning=scanner is not None
                                    and scan_id is not None,
                                    sample_feed=sample_feed,
                                    task_source=task_source,
                                )
                            )
                            eval_sample = await log_sample(
                                eval_sample=make_eval_sample(
                                    include_events=log_from_memory
                                ),
                                logger=logger,
                                log_images=log_images,
                                from_memory=log_from_memory,
                                materialize_full_sample=materialize_full_sample,
                            )
                            results = scores_as_logged(results, eval_sample)
                        else:
                            eval_sample = make_eval_sample()
                            record_unlogged_sentinel_stats(
                                eval_sample.id,
                                eval_sample.epoch,
                                eval_sample.sentinel_stats,
                            )
                        # a boundary in a scanner or hook below would add a
                        # record after the closing record
                        init_sample_record_writer(None)
                        await scan_eval_sample(
                            eval_sample,
                            scanner,
                            scan_id=scan_id,
                            eval_id=task_id,
                            log_location=log_location,
                            model=str(state.model),
                            eval_spec=logger.eval if logger else None,
                        )
                        await emit_attempt_end(will_retry=False)
                        await emit_sample_end(
                            eval_set_id, run_id, task_id, state.uuid, eval_sample
                        )
                        await end_sidecar_sample(
                            state.uuid, cancelled=isinstance(outcome, _AttemptCancelled)
                        )
                    # deliver the sample to the run's sources (below) unless
                    # the TASK is unwinding (abort/retry cancel, ^C,
                    # fail_on_error teardown: any follow-ups could never run).
                    # a per-sample `ctl sample cancel --action cancel` also
                    # arrives as a cancellation, but the task keeps running, so
                    # the sources are still told (a source waiting on that
                    # sample's completion would otherwise wait forever). a
                    # graceful task-level score/error stamp doesn't cancel the
                    # task scope, so a sample cancelled individually under one
                    # is delivered like any other sample completing under it.
                    task_unwinding = task_cancel is not None and (
                        task_cancel.cancel_type in ("abort", "retry")
                    )
                    if not isinstance(outcome, _AttemptCancelled) or (
                        outcome.sample_scoped and not task_unwinding
                    ):
                        source_sample = eval_sample

            # notify the task's SampleSource and the run's TaskSource (if any)
            # as each sample completes, so they can react in real time (and add
            # samples / tasks). runs after the completion block so that user
            # callback code is never run under its shield (uncancellable): on
            # both delivered paths the enclosing scope is live -- a per-sample
            # cancel's CancelledError came from the sample's own (already
            # exited) task group. a task-level cancel landing while a callback
            # is suspended unwinds from here, before the terminal report
            # below: accepted, since the task is ending and the eval finishes
            # errored/cancelled regardless (design/sample-lifecycle.md)
            if source_sample is not None:
                if sample_feed is not None:
                    _enqueue_source_samples(
                        await sample_feed.sample_complete(source_sample)
                    )
                if task_source is not None:
                    with attempt_scope(None):
                        _enqueue_source_tasks(
                            await task_source.sample_complete(source_sample, task)
                        )

    # an interrupt stamped since the attempt's task group exited, up to the
    # sample's teardown just above, suppresses the retry
    if isinstance(outcome, _AttemptRetry) and active.interrupt_action is not None:
        outcome = _AttemptAbandoned()

    match outcome:
        # returned outside the semaphore scope above so the retry re-acquires
        # the semaphore (it goes to the back of the sample queue)
        case _AttemptRetry(error=retry_cause):
            await emit_attempt_end(will_retry=True)

            retry_error = _eval_retry_error(
                retry_cause, logger, state.sample_id, state.epoch
            )

            # remove any buffered sample events
            if logger is not None:
                logger.remove_sample(state.sample_id, state.epoch)

            # hand the error back to the task_run_sample loop, which advances
            # the attempt (appending the error, carrying the uuid) and re-enters
            return _SampleRetry(
                error=retry_error,
                sample_uuid=state.uuid,
                sample_started=sample_start_emitted,
            )

        case _AttemptAbandoned():
            await emit_attempt_end(will_retry=False)

            # remove any buffered sample events
            if logger is not None:
                logger.remove_sample(state.sample_id, state.epoch)

            # mark the key cancelled: this attempt was never logged, so without
            # the stamp no read surface would ever see the outcome (the departed
            # key would read "initializing" forever)
            if queue_hooks is not None:
                queue_hooks.abandon()
            reporter.cancelled(started=_sample_started(), usage=_sample_usage(state))
            # DISCARDED (not None): the attempt was never logged, so a re-run
            # abandoned here must not clobber its prior attempt's keyed score
            # dict in the results
            return DISCARDED

        case _AttemptCancelled(cancel=cancel, sample_scoped=sample_scoped):
            # a cancelled sample is terminal but not a genuine error — count it
            # so the eval can reach `total` and be marked finished (eg. a
            # final-attempt failure that cancels an in-flight sibling)
            reporter.cancelled(started=_sample_started(), usage=_sample_usage(state))
            # re-raise to preserve structured concurrency, unless the
            # cancellation came from this sample's own (already exited) task
            # group: re-raising that would tear down the whole task
            if sample_scoped:
                return None
            raise cancel

        case _AttemptCompleted():
            await reporter.completed(
                state.sample_id,
                state.epoch,
                results,
                started=_sample_started(),
                usage=_sample_usage(state),
            )
            return results

        case _AttemptErrored(raise_error=propagate) if propagate is not None:
            # no scores reported even if the sample was scored: raising fails
            # the whole eval, whose log finishes with results=None (metrics are
            # never computed), so there is nothing for the scores to contribute
            # to — and notifying early stopping/progress for a dying task would
            # mislead. the scores are still in the sample log written above.
            await reporter.errored(
                state.sample_id,
                state.epoch,
                started=_sample_started(),
                usage=_sample_usage(state),
            )
            raise propagate

        case _AttemptErrored():
            # the sample may have scores despite the error: score_on_error
            # scoring of its partial state, scores a solver wrote to
            # state.scores before a later error, or scores from scorers that
            # completed before another raised. those scores are already in the
            # sample log, so surface them here too — the log and metrics should
            # never diverge (mirrors _AttemptCompleted and matches
            # docs/handling-errors.qmd)
            await reporter.errored(
                state.sample_id,
                state.epoch,
                results or None,
                started=_sample_started(),
                usage=_sample_usage(state),
            )
            return results if results else None


def create_eval_sample(
    start_time: float | None,
    sample: Sample,
    state: TaskState,
    scores: ScoresByScorer,
    error: EvalError | None,
    limit: EvalSampleLimit | None,
    error_retries: list[EvalRetryError],
    time_limit: int | None,
    started_at: datetime | None = None,
    include_events: bool = True,
    sidecar_stats: list[tuple[Sidecar, SentinelStats]] | None = None,
) -> EvalSample:
    # sample must have id to be logged
    id = sample.id
    if id is None:
        raise ValueError(
            f"Samples without IDs cannot be logged: {to_json_str_safe(sample)}"
        )

    # construct sample for logging

    # compute total time if we can
    end_time = sample_clock()
    total_time = end_time - start_time if start_time is not None else None

    # retry events arrive with raw calls; a "core" sample holds them condensed
    attachments = dict(transcript().attachments)
    error_retries = [
        retry.model_copy(
            update={"events": condense_event_calls(retry.events, attachments)}
        )
        if retry.events is not None
        else retry
        for retry in error_retries
    ]

    eval_sample = EvalSample(
        id=id,
        epoch=state.epoch,
        input=sample.input,
        choices=sample.choices,
        target=sample.target,
        description=sample.description,
        metadata=state.metadata or {},
        sandbox=sample.sandbox,
        files=list(sample.files.keys()) if sample.files else None,
        setup=sample.setup,
        messages=state.messages,
        output=state.output,
        scores={k: v.score for k, v in scores.items()},
        store=dict(state.store.items()),
        uuid=state.uuid,
        events=list(transcript().events) if include_events else [],
        timelines=list(transcript().timelines) or None,
        attachments=attachments,
        model_usage=sample_model_usage(),
        role_usage=sample_role_usage(),
        sentinel_stats=with_sidecar_stats(sample_sentinel_stats(), sidecar_stats or []),
        model_fallbacks=sample_model_fallbacks() or None,
        turn_count=turn_count(),
        token_limit=state.token_limit,
        token_limit_type=state.token_limit_type
        if state.token_limit is not None
        else None,
        token_limit_usage=token_limit_usage(),
        message_limit=state.message_limit,
        time_limit=time_limit,
        started_at=started_at.isoformat() if started_at is not None else None,
        completed_at=datetime.now(timezone.utc).isoformat(),
        total_time=round(total_time, 3) if total_time is not None else None,
        working_time=round(total_time - sample_waiting_time(start_time, end_time), 3)
        if total_time is not None
        else None,
        error=error,
        error_retries=error_retries,
        limit=limit,
    )
    return mark_attachments_resolved(eval_sample, "core")


def _finalization_consumes_events(
    *,
    scanning: bool,
    sample_feed: SampleSource | None,
    task_source: TaskSource | None,
) -> bool:
    """Whether a finalization consumer needs the sample's event history."""
    from inspect_ai.hooks._hooks import any_hook_needs_full_sample

    # Hook enablement must stay stable until on_sample_end dispatch.
    return (
        scanning
        or sample_feed is not None
        or task_source is not None
        or any_hook_needs_full_sample()
    )


async def log_sample(
    eval_sample: EvalSample,
    logger: TaskLogger,
    log_images: bool,
    *,
    from_memory: bool,
    materialize_full_sample: bool,
) -> EvalSample:
    """Log a sample, returning the data needed by finalization consumers.

    With ``from_memory=True``, ``eval_sample`` must contain the full history.
    On buffer readback, ``materialize_full_sample=False`` returns a sample
    without events, attachments or timelines; the written log remains complete.
    """
    try:
        # Avoid reading resident events back from the buffer. complete_sample
        # still finalizes the buffer for live viewing.
        if logger.buffer_db is None or from_memory:
            await logger.complete_sample(
                condense_sample(eval_sample, log_images), flush=True
            )
            return eval_sample

        # Events were bounded-evicted from memory: stream them back from the buffer
        # DB (the only place the full history still lives) without re-materializing
        # the whole sample in memory at once.
        logging_sample = condense_sample(
            eval_sample.model_copy(update={"events": [], "events_data": None}),
            log_images,
        )
        with logger.buffer_db.open_sample_history(
            eval_sample.id, eval_sample.epoch
        ) as sample_history:
            # Restored attachments may exist only in eval_sample, so retain
            # them in logging_sample. Clear timelines only in the reduced
            # return value: their event references also retain history.
            materialized_sample = (
                materialize_streaming_sample(eval_sample, sample_history)
                if materialize_full_sample
                else eval_sample.model_copy(
                    update={"attachments": {}, "timelines": None}
                )
            )
            await logger.complete_sample_streaming(
                logging_sample, sample_history, flush=True
            )
        return materialized_sample
    except SampleSerializationError as ex:
        # A sample whose content defeats condensation/serialization (e.g.
        # structures nested beyond pydantic-core's serialization depth limit)
        # must not abort the whole eval: this code runs after the
        # fail_on_error decision, so an escaping exception here would tear
        # down the scheduler task group (cancelling in-flight sibling
        # samples) and lose this sample's record entirely. Degrade instead:
        # strip the sample content and log an error record in its place.
        # Only the condensation error is caught: any other failure here — in
        # particular a transient recorder/flush I/O error on a healthy sample —
        # must propagate to normal error handling rather than silently strip
        # the sample's content.
        py_logger.warning(
            f"Unable to serialize sample for logging "
            f"(id: {eval_sample.id}, epoch: {eval_sample.epoch}): {ex}. "
            f"Logging the sample with its content removed."
        )
        fallback_sample = sample_serialization_fallback(eval_sample, ex)
        await logger.complete_sample(
            condense_sample(fallback_sample, log_images), flush=True
        )
        return fallback_sample


def sample_serialization_fallback(eval_sample: EvalSample, ex: Exception) -> EvalSample:
    """Copy of `eval_sample` with content fields stripped so it can be logged.

    Used when condensing/serializing the full sample for logging fails.
    Framework-generated scalar fields (ids, timing, usage, limits) are
    retained, and so are the scores whenever the stripped record still
    serializes with them: the headline results were already computed from
    them, so dropping them would leave the sample's record disagreeing with
    `log.results`. When the scores are what defeats serialization, only their
    `metadata` — the one score field of unbounded shape — is removed first, so
    the values, answers and explanations survive; the scores are dropped
    altogether only if the record still cannot be written. The remaining
    content that may have defeated serialization (messages, output, events,
    store, metadata) is removed. The removal is always recorded in the
    sample's error — appended to the existing error's message when the sample
    already has one — so a reader of the log can tell why the record is empty.

    The caller must carry any change to the scores over to the sample's
    results (see `scores_as_logged`): the same `Score` objects are written
    again as reductions at log finish, where the removed content would fail
    serialization a second time.
    """
    stripped = eval_sample.model_copy(
        update=dict(
            metadata={},
            messages=[],
            output=ModelOutput(model=eval_sample.output.model),
            store={},
            events=[],
            events_data=None,
            attachments={},
            error_retries=[
                retry.model_copy(update=dict(events=None))
                for retry in eval_sample.error_retries
            ]
            if eval_sample.error_retries is not None
            else None,
        )
    )
    removed = ["messages", "output", "events", "store", "metadata"]
    if stripped.scores is not None and not is_log_serializable(stripped):
        stripped = stripped.model_copy(
            update=dict(
                scores={
                    name: score.model_copy(update=dict(metadata=None))
                    for name, score in stripped.scores.items()
                }
            )
        )
        removed.append("score metadata")
        if not is_log_serializable(stripped):
            stripped = stripped.model_copy(update=dict(scores=None))
            removed.append("scores")
    note = (
        f"Sample content ({', '.join(removed)}) was removed from the eval log "
        f"because it could not be serialized: {ex}"
    )
    if eval_sample.error is not None:
        error = eval_sample.error.model_copy(
            update=dict(message=f"{eval_sample.error.message}\n\n{note}")
        )
    else:
        error = eval_error(ex, type(ex), ex, ex.__traceback__).model_copy(
            update=dict(message=note)
        )
    return stripped.model_copy(update=dict(error=error))


def scores_as_logged(
    results: ScoresByScorer, eval_sample: EvalSample
) -> ScoresByScorer:
    """`results` with each score replaced by the one logged in `eval_sample`.

    The logged scores are normally the very `Score` objects in `results`, so
    this is a no-op. They differ only when the sample was written through
    `sample_serialization_fallback`, which may have removed score metadata or
    the scores altogether because they could not be serialized. The results
    feed the metrics, early stopping and the reductions written at log finish,
    so they must follow the record: the reductions would otherwise fail on the
    same content the sample record already refused (aborting the eval at
    finish, after every sample was logged) and `log.results` would disagree
    with the sample's own record.
    """
    logged = eval_sample.scores or {}
    return {
        name: (
            sample_score
            if sample_score.score is logged[name]
            else sample_score.model_copy(update=dict(score=logged[name]))
        )
        for name, sample_score in results.items()
        if name in logged
    }


# we can reuse samples from a previous eval_log if and only if:
#   - The datasets have not been shuffled OR the samples in the dataset have unique ids
#   - The datasets have the exact same length
def eval_log_sample_source(
    eval_log: EvalLog | None,
    eval_log_info: EvalLogInfo | None,
    dataset: Dataset,
    eval_checkpoints_dir: str | None = None,
) -> EvalSampleSource:
    # return dummy function for no sample source
    async def no_sample_source(id: int | str, epoch: int) -> None:
        return None

    def _seed_retry(
        sample: EvalSample | None,
    ) -> PreviousError | InvalidatedPrior | None:
        """Resolve a non-clean prior sample (errored, invalidated, or absent).

        An invalidated prior sample yields `InvalidatedPrior` — the
        re-run starts from scratch and discards the sample's copied
        checkpoints. An errored one yields a `PreviousError` so the
        re-run seeds its `error_retries` with the prior attempt's
        history; an absent sample yields `None`. (Checkpoint resume —
        which outranks the error seed — is resolved by `run_sample`
        against the on-disk checkpoint dirs, not by the lookup.)
        """
        if sample is not None and sample.invalidation is not None:
            return InvalidatedPrior()
        if (
            sample is not None
            and sample.error is not None
            and _seed_error_retries(sample)
        ):
            return PreviousError(sample=sample)
        return None

    async def classify(
        id: int | str, epoch: int, sample: EvalSample | None
    ) -> PriorResolution:
        """Resolve a prior record: clean → reuse it, otherwise seed the re-run."""
        if sample is not None and is_reusable_sample(sample):
            return sample
        return _seed_retry(sample)

    # take care of no log at all
    if not eval_log:
        return EvalSampleSource(no_sample_source)

    # determine whether all samples in the dataset have ids (if not, then we can't
    # provide a sample source in the case where either dataset is shuffled, as the ids
    # will be auto-assigned based on position, and therefore not stable)
    samples_have_ids = (
        next((sample for sample in dataset if sample.id is None), None) is None
    )

    # A dataset that GREW since the prior run (a strict superset) with stable
    # sample ids is a safe resume rather than a reason to discard prior work:
    # samples are reused by (id, epoch), so a newly added sample simply has no
    # prior record and runs fresh while every existing sample is reused. This
    # lets `eval_set` top up a completed log in place when the dataset is
    # extended (e.g. a corpus that grows over time) instead of re-running
    # everything. Only growth qualifies: a SHRUNK dataset would drop scored
    # samples from the successor log (no longer a superset), and growth without
    # stable ids can map position-assigned ids onto different samples — so both
    # of those stay a full re-run.
    prior_dataset_samples = eval_log.eval.dataset.samples
    dataset_grew_with_stable_ids = (
        prior_dataset_samples is not None
        and len(dataset) > prior_dataset_samples
        and samples_have_ids
    )

    # the stability guards below deliberately withhold `prior_checkpoints_dir`
    # too: checkpoint resume keys purely on (id, epoch), so unstable ids or a
    # changed dataset could restore a prior sample's state onto a different
    # sample
    if (eval_log.eval.dataset.shuffled or dataset.shuffled) and not samples_have_ids:
        py_logger.warning(
            "Unable to re-use samples from retry log file because the dataset was shuffled "
            + "and some samples in the dataset do not have an 'id' field."
        )
        return EvalSampleSource(no_sample_source, prior_created=eval_log.eval.created)

    if (
        eval_log.eval.dataset.samples != len(dataset)
        and not dataset_grew_with_stable_ids
    ):
        py_logger.warning(
            "Unable to re-use samples from retry log file because the dataset size changed "
            + f"(log samples {eval_log.eval.dataset.samples}, dataset samples {len(dataset)})"
        )
        return EvalSampleSource(no_sample_source, prior_created=eval_log.eval.created)

    if dataset_grew_with_stable_ids:
        py_logger.info(
            "Dataset grew since the prior run "
            + f"(log samples {prior_dataset_samples}, dataset samples {len(dataset)}); "
            + "reusing prior samples by id and running only the newly added samples."
        )

    prior_score_scorers = {
        eval_scorer.score_name: eval_scorer.name
        for eval_scorer in eval_log.eval.scorers or []
        if eval_scorer.score_name is not None
    }

    if eval_log_info:
        reader: AsyncZipReader | None = None

        async def read_from_file(id: int | str, epoch: int) -> PriorResolution:
            nonlocal reader
            if not reader:
                reader = AsyncZipReader(get_async_filesystem(), eval_log_info.name)
            try:
                sample = await read_eval_log_sample_async(
                    eval_log_info, id, epoch, reader=reader
                )
            except (IndexError, FileNotFoundError):
                # IndexError: sample not present in the log. FileNotFoundError:
                # the log file itself was never written (the prior attempt
                # failed before its first flush, e.g. an errored log_start()).
                # Either way there is no prior sample to reuse.
                return None
            return await classify(id, epoch, sample)

        return EvalSampleSource(
            read_from_file,
            SeedSource(
                source=eval_log_info.name,
                classify=classify,
                epochs=eval_log.eval.config.epochs or 1,
            ),
            prior_checkpoints_dir=eval_checkpoints_dir,
            prior_created=eval_log.eval.created,
            prior_eval_id=eval_log.eval.eval_id,
            prior_score_scorers=prior_score_scorers,
        )
    else:

        async def read_from_memory(id: int | str, epoch: int) -> PriorResolution:
            match = next(
                (
                    sample
                    for sample in (eval_log.samples or [])
                    if sample.id == id and sample.epoch == epoch
                ),
                None,
            )
            return await classify(id, epoch, match)

        return EvalSampleSource(
            read_from_memory,
            SeedSource(
                source=list(eval_log.samples or []),
                classify=classify,
                epochs=eval_log.eval.config.epochs or 1,
            ),
            prior_checkpoints_dir=eval_checkpoints_dir,
            prior_created=eval_log.eval.created,
            prior_eval_id=eval_log.eval.eval_id,
            prior_score_scorers=prior_score_scorers,
        )


def create_sample_semaphore(
    config: EvalConfig,
    generate_config: GenerateConfig,
    modelapi: ModelAPI | None = None,
    task_id: str | None = None,
) -> contextlib.AbstractAsyncContextManager[Any]:
    """Create (or reuse) the task's sample-concurrency semaphore.

    Bounds how many samples run at once so setup work (sandboxes, state)
    stays proportional to what the model can actually serve: an explicit
    ``max_samples`` is honored as a user setpoint; otherwise the adaptive
    path follows the model's connection controller, and the static path
    defaults from ``max_connections`` (so the connection pool always
    saturates).

    ``generate_config`` must be the model-composed config
    (``model.config.merge(task_config)``, the same composition
    ``Model._resolve_config`` applies) — classifying from the task-level
    config alone would disagree with the generate path when the model
    carries its own ``max_connections`` / ``adaptive_connections``,
    coupling sample concurrency to a controller generates never use (see
    ``ensure_model_controller`` for the same contract on the eager side).

    Semaphores are task-scoped, not attempt-scoped: they're registered under
    ``task_id`` and an in-process retry reuses its predecessor's semaphore,
    so a mid-flight ``ctl config --max-samples`` retune survives the retry
    rather than silently reverting to the config value (see the registry's
    rationale in ``_concurrency.py``). The control channel's modify-limits
    directive reads and retunes ``max_samples`` through this same registry
    entry.
    """
    from inspect_ai.model._model import model_concurrency_key
    from inspect_ai.util._concurrency import (
        DynamicSampleLimiter,
        ResizableLimiter,
        adaptive_active,
        register_task_sample_semaphore,
        resolve_adaptive,
        task_sample_semaphore,
    )

    # sample semaphores are task-scoped, not attempt-scoped: an in-process
    # retry reuses its predecessor's semaphore so a mid-flight `ctl config
    # --max-samples` retune survives the retry rather than silently reverting
    # to the config value (see the registry's rationale in _concurrency.py)
    if task_id is not None:
        existing = task_sample_semaphore(task_id)
        if existing is not None:
            return existing

    semaphore: "ResizableLimiter | DynamicSampleLimiter"
    if config.max_samples is not None:
        # explicit max_samples wins silently — under default-on
        # adaptive_connections, warning when max_samples < adaptive.max
        # would fire for nearly every deliberate max_samples setting.
        # ResizableLimiter (not a fixed Semaphore) so the control channel can
        # retune max_samples mid-eval (see design/ctl/control-channel.md phase 3).
        semaphore = ResizableLimiter(config.max_samples)
    elif adaptive_active(
        generate_config.adaptive_connections,
        generate_config.max_connections,
        generate_config.batch,
    ):
        # adaptive: dynamic limiter that tracks this model's controller —
        # sample concurrency grows with the controller's current limit so setup
        # work (sandboxes etc.) stays proportional to actual model concurrency.
        # The connection-pool key scopes the limiter to the task's own model's
        # controller: controllers for other models in the process (graders,
        # eval-set siblings) must not drive it. Without a ModelAPI (tests) the
        # sentinel key matches no controller and the limiter stays at its
        # initial value.
        # Both explicit max_connections and batch mode silently override
        # adaptive (matches the precedence in Model._connection_concurrency).
        semaphore = DynamicSampleLimiter(
            resolve_adaptive(generate_config.adaptive_connections),
            model_concurrency_key(modelapi) if modelapi else "<no-model>",
        )
    else:
        # static path (default max_samples derived from max_connections).
        # ResizableLimiter so the control channel can retune it mid-eval.
        max_samples = (
            generate_config.max_connections
            if generate_config.max_connections is not None
            else DEFAULT_MAX_CONNECTIONS_BATCH
            if generate_config.batch
            else modelapi.max_connections()
            if modelapi
            else DEFAULT_MAX_CONNECTIONS
        )
        semaphore = ResizableLimiter(max_samples)

    if task_id is not None:
        register_task_sample_semaphore(task_id, semaphore)
    return semaphore


def _eval_retry_error(
    error: EvalError,
    logger: TaskLogger | None = None,
    sample_id: str | int | None = None,
    epoch: int | None = None,
) -> EvalRetryError:
    """Create retry error with events from the most recent ModelEvent onward.

    The events come from the transcript when it still holds them all, and
    otherwise from the sample buffer, with their attachments resolved, model
    calls included.
    """
    from inspect_ai.event._model import ModelEvent

    sample_transcript = transcript()
    transcript_history = sample_transcript.history
    if (
        transcript_history.resident_events_truncated
        and logger is not None
        and logger.buffer_db is not None
        and sample_id is not None
    ):
        if epoch is None:
            raise ValueError(
                "epoch is required when reading retry events from buffer DB"
            )
        with logger.buffer_db.open_sample_history(sample_id, epoch) as sample_history:
            return eval_retry_error_from_history(error, sample_history)

    recent_events = (
        resolve_event_calls(
            transcript_history.events_since_last(ModelEvent),
            sample_transcript.attachments,
        )
        if transcript_history.full_history_available
        else []
    )
    return EvalRetryError(
        message=error.message,
        traceback=error.traceback,
        traceback_ansi=error.traceback_ansi,
        events=recent_events,
    )


def _eval_retry_error_from_sample(sample: EvalSample) -> EvalRetryError:
    """Build an `EvalRetryError` from a prior attempt's errored sample.

    Mirrors `_eval_retry_error` (events back to the last ModelEvent) but
    sources the error and events from a stored sample read via the sample
    source rather than the live transcript.
    """
    from inspect_ai.event._model import ModelEvent

    assert sample.error is not None
    events = sample.events or []
    recent_events = list(events)
    for i in range(len(events) - 1, -1, -1):
        if isinstance(events[i], ModelEvent):
            recent_events = list(events[i:])
            break
    recent_events = resolve_events_attachments(
        recent_events, sample.attachments, "full"
    )
    return EvalRetryError(
        message=sample.error.message,
        traceback=sample.error.traceback,
        traceback_ansi=sample.error.traceback_ansi,
        events=recent_events,
    )


def _is_cancellation_error(error: EvalError) -> bool:
    # A sample cancelled because a sibling errored (the task was torn down
    # for a task-level retry) never genuinely failed, so it must not count
    # as a retry when the task is re-run.
    return is_cancellation_message(error.message)


def _seed_error_retries(sample: EvalSample) -> list[EvalRetryError]:
    """Prior-attempt retry history to seed a re-run's `error_retries`.

    Carries forward the sample's own `error_retries` (genuine failures from
    earlier attempts) and appends the terminal error — but only when that
    error is a genuine failure. A cancellation (sibling failure tore the
    task down) is skipped so it doesn't inflate the retry count. Events come
    back with their attachments resolved, as in the live sample, which is
    marked "core" for `condense_sample`.
    """
    seed = [
        retry.model_copy(
            update={
                "events": resolve_events_attachments(
                    retry.events, sample.attachments, "full"
                )
            }
        )
        if retry.events is not None
        else retry
        for retry in sample.error_retries or []
    ]
    if sample.error is not None and not _is_cancellation_error(sample.error):
        seed.append(_eval_retry_error_from_sample(sample))
    return seed


class _RowErrors(contextlib.AbstractContextManager["_RowErrors"]):
    """The errors a task's display row shows, released when the row closes.

    Entered before the row, so it exits after it: a display that logs the
    error when the row closes (the log display) has the live exception, and
    the row then keeps only the frame-free snapshot.
    """

    def __init__(self) -> None:
        self._errors: list[TaskError] = []

    def add(self, error: TaskError) -> TaskError:
        self._errors.append(error)
        return error

    def __exit__(self, *excinfo: Any) -> None:
        for error in self._errors:
            error.release_exception()
        self._errors.clear()


def unwritten_task_log(logger: TaskLogger, ex: BaseException) -> EvalLog:
    """An errored log for a task whose final log was not written.

    Used when starting or writing the log failed (``_run_task`` returns it to
    the dispatcher) and as the task-end hook's log when no final log exists.
    Its ``location`` is the log file the write was destined for, which may not
    exist or may hold a partial log, or empty when the attempt's log was
    never initialised.
    """
    inner = inner_exception(ex) if isinstance(ex, Exception) else ex
    return EvalLog(
        status="error",
        eval=logger.eval,
        error=eval_error(inner, type(inner), inner, inner.__traceback__),
        location=logger.location or "",
    )


async def _apply_checkpoint_retention(
    eval_checkpoints_dir: str,
    task_checkpoint: CheckpointConfig | None,
    eval_checkpoint: CheckpointConfig | None,
) -> None:
    """Delete the eval checkpoints dir when the resolved ``retention`` is ``"delete"``.

    Called once the eval's success log is written. A failure only logs a
    warning: the eval has succeeded and its log is final.
    """
    try:
        resolved = merge_checkpoint_configs(task_checkpoint, eval_=eval_checkpoint)
        if resolved is not None and resolved.retention == "delete":
            await delete_eval_checkpoints_dir(eval_checkpoints_dir)
    except Exception as ex:
        py_logger.warning(
            f"Unable to delete checkpoints dir {eval_checkpoints_dir} after the "
            f"eval succeeded: {exception_message(ex)}"
        )


async def _finish_task_log(
    *,
    logger: TaskLogger,
    status: EvalStatus,
    stats: EvalStats,
    results: EvalResults | None = None,
    reductions: list[EvalSampleReductions] | None = None,
    error: EvalError | None = None,
    record_logged_samples: bool = False,
    resolved_unlogged_samples: int | None = None,
    prune_unplanned: bool = False,
    total_samples: int | None = None,
) -> EvalLog:
    """Finish the task log.

    ``record_logged_samples`` stamps ``results.logged_samples`` (the count
    eval-set's completeness check prefers over the planned total) from the
    logger's distinct-sample count — or, when sample logging is off and the
    logger therefore saw no samples, from ``resolved_unlogged_samples``, the
    attempt's resolved count per its terminal counters.

    ``total_samples`` is the attempt's running count of accepted sample/epoch
    runs (seed plus everything a SampleSource injected before the finish);
    it lands on the log header so a denominator survives even when the
    aggregate ``results`` is absent (#5814).

    The single finish chokepoint for ``task_run``'s terminal branches. A
    non-success finish may be a teardown that left planned samples unrun
    this attempt, and this attempt's log seeds the next attempt — that log
    is nonetheless complete, because the attempt's log was seeded with every
    prior record before its first write (see ``TaskLogger.seed_from_prior``),
    so nothing needs carrying forward here.
    """
    # a log that holds no samples has its sentinel totals added up here, from
    # the stats kept as each sample finished; one that holds them adds them up
    # as it finishes
    unlogged = unlogged_sentinel_stats()
    if unlogged is not None:
        stats.sentinel_stats = eval_sentinel_stats(unlogged)
    # log_samples_complete (_eval/evalset.py) prefers this count over the
    # planned total_samples. A seeded prior record counts only once the reuse
    # sweep accepts it; a seeded errored record awaiting its re-run does not
    # (see TaskLogger.seed_from_prior).
    if results is not None and record_logged_samples:
        results.logged_samples = (
            logger.samples_logged
            if resolved_unlogged_samples is None
            else resolved_unlogged_samples
        )
    return await logger.log_finish(
        status,
        stats,
        results,
        reductions,
        error,
        prune_unplanned=prune_unplanned,
        total_samples=total_samples,
    )
