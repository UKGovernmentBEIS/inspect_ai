import math
from dataclasses import dataclass
from logging import getLogger
from typing import Awaitable, Callable, Literal, Type, TypeVar, cast

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream

from inspect_ai._eval.eval import EvalLogs
from inspect_ai._eval.task.log import TaskLogger
from inspect_ai._eval.task.resolved import ResolvedTask
from inspect_ai._util.error import EvalError
from inspect_ai._util.registry import (
    RegistryInfo,
    registry_add,
    registry_find,
    registry_name,
)
from inspect_ai.event import Event
from inspect_ai.hooks._legacy import override_api_key_legacy
from inspect_ai.log._log import (
    EvalLog,
    EvalPlan,
    EvalSample,
    EvalSampleSummary,
    EvalSpec,
)
from inspect_ai.log._samples import ActiveSample, sample_active
from inspect_ai.model._chat_message import ChatMessage
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_output import ModelUsage
from inspect_ai.tool._tool_choice import ToolChoice
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.util._limit import LimitExceededError

logger = getLogger(__name__)


@dataclass(frozen=True)
class EvalSetStart:
    """Eval set start hook event data."""

    eval_set_id: str
    """The globally unique identifier for the eval set.  Note that the `eval_set_id` will be stable across multiple invocations of `eval_set()` for the same log directory
    """

    log_dir: str
    """The log directory for the eval set."""


@dataclass(frozen=True)
class EvalSetEnd:
    """Eval set end event data."""

    eval_set_id: str
    """The globally unique identifier for the eval set.  Note that the `eval_set_id` will be stable across multiple invocations of `eval_set()` for the same log directory
    """

    log_dir: str
    """The log directory for the eval set."""


@dataclass(frozen=True)
class RunStart:
    """Run start hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    task_names: list[str]
    """The names of the tasks which will be used in the run."""


@dataclass(frozen=True)
class RunEnd:
    """Run end hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    exception: BaseException | None
    """The exception that occurred during the run, if any. If None, the run completed
    successfully."""
    logs: EvalLogs
    """All eval logs generated during the run. Can be headers only if the run was an
    `eval_set()`."""


@dataclass(frozen=True)
class TaskStart:
    """Task start hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for this task execution."""
    spec: EvalSpec
    """Specification of the task.

    Do not mutate: this is the object the recorder holds until the final log
    write, so changing it here corrupts the written log header.
    """
    plan: EvalPlan
    """All solvers that will be run, in order.

    Note that a ``finish`` solver is reported both in ``finish`` and as the
    last entry of ``steps``, so read one or the other, not both.

    Do not mutate: this is the object the recorder holds until the final log
    write, so changing it here corrupts the written log header.
    """


@dataclass(frozen=True)
class TaskEnd:
    """Task end hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    log: EvalLog
    """The log generated for the task. Can be header only if the run was an
    `eval_set()`"""


@dataclass(frozen=True)
class SampleInit:
    """Sample init hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    sample_id: str
    """The globally unique identifier for the sample execution."""
    summary: EvalSampleSummary
    """Summary of the sample to be initialized."""


@dataclass(frozen=True)
class SampleStart:
    """Sample start hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    sample_id: str
    """The globally unique identifier for the sample execution."""
    summary: EvalSampleSummary
    """Summary of the sample to be run."""


@dataclass(frozen=True)
class SampleEvent:
    """Sample event hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    sample_id: str
    """The globally unique identifier for the sample execution."""
    event: Event
    """Sample events."""


@dataclass(frozen=True)
class SampleEnd:
    """Sample end hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    sample_id: str
    """The globally unique identifier for the sample execution."""
    sample: EvalSample
    """Completed sample; see ``Hooks.needs_full_sample`` for optional history reduction."""


@dataclass(frozen=True)
class SampleAttemptStart:
    """Sample attempt start hook event data.

    Fired at the beginning of every attempt (including the first).
    Unlike on_sample_start which fires once per sample, this fires on retries too.
    """

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    sample_id: str
    """The globally unique identifier for the sample execution."""
    summary: EvalSampleSummary
    """Summary of the sample to be run."""
    attempt: int
    """1-based attempt number."""


@dataclass(frozen=True)
class SampleAttemptEnd:
    """Sample attempt end hook event data.

    Fired at the end of every attempt (including the last).
    Unlike on_sample_end which fires once per sample, this fires on retries too.
    """

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    sample_id: str
    """The globally unique identifier for the sample execution."""
    summary: EvalSampleSummary
    """Summary of the sample."""
    attempt: int
    """1-based attempt number."""
    error: EvalError | None
    """The error from this attempt, if any."""
    will_retry: bool
    """Whether the sample will be retried after this attempt."""


@dataclass(frozen=True)
class ModelUsageData:
    """Model usage hook event data."""

    model_name: str
    """The name of the model that was used."""
    usage: ModelUsage
    """The model usage metrics."""
    call_duration: float
    """The duration of the model call in seconds. If HTTP retries were made, this is the
    time taken for the successful call. This excludes retry waiting (e.g. exponential
    backoff) time."""
    eval_set_id: str | None = None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str | None = None
    """The globally unique identifier for the run (if any)."""
    eval_id: str | None = None
    """The globally unique identifier for the task execution (if any)."""
    task_name: str | None = None
    """The name of the task that generated this usage (if any)."""
    retries: int = 0
    """The number of HTTP retries made within the attempt that reported this usage.

    Retries made by Inspect's outer retry loop, and those made within the
    call's other attempts, are not counted -- so this plus the number of
    `on_model_retry` firings is not the call's total.
    """
    event_id: str | None = None
    """The `uuid` of the `ModelEvent` for the call attempt that reported this usage.

    Each attempt of a retried call has its own event; this is the successful one's.
    """


@dataclass(frozen=True)
class ModelCacheUsageData:
    """Model cache usage hook event data.

    Like ModelUsageData, but without the call_duration field, since no external call is made when the cache is hit.
    """

    model_name: str
    """The name of the model that was used."""
    usage: ModelUsage
    """The model usage metrics."""


@dataclass(frozen=True)
class BeforeModelGenerate:
    """Data provided before a model generate() call or native compaction request."""

    model_name: str
    """The name of the model about to be called."""
    input: list[ChatMessage]
    """The chat messages about to be sent to the model."""
    tools: list[ToolInfo]
    """The tools available for the model to call."""
    tool_choice: ToolChoice
    """Directives to the model as to which tools to prefer."""
    config: GenerateConfig
    """The generation configuration."""
    cache: Literal["write"] | None
    """Cache mode: 'write' if caching is enabled, None otherwise."""
    eval_set_id: str | None = None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str | None = None
    """The globally unique identifier for the run (if any)."""
    eval_id: str | None = None
    """The globally unique identifier for the task execution (if any)."""
    sample_id: str | None = None
    """The globally unique identifier for the sample execution (if any)."""
    task_name: str | None = None
    """The name of the task that triggered this generate call (if any)."""


@dataclass(frozen=True)
class BeforeModelCountTokens:
    """Data provided before a model token counting request."""

    model_name: str
    """The name of the model whose tokens are about to be counted."""
    config: GenerateConfig
    """The generation configuration."""
    eval_set_id: str | None = None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str | None = None
    """The globally unique identifier for the run (if any)."""
    eval_id: str | None = None
    """The globally unique identifier for the task execution (if any)."""
    sample_id: str | None = None
    """The globally unique identifier for the sample execution (if any)."""
    task_name: str | None = None
    """The name of the task that triggered this token count (if any)."""


@dataclass(frozen=True)
class ModelRetry:
    """Model retry hook event data."""

    model_name: str
    """The name of the model whose call is being retried."""
    attempt: int
    """The number of the attempt that just failed (1 for the first failure)."""
    wait_time: float
    """The time in seconds that will be waited (backoff) before the next attempt. This is
    the time attributable to rate limiting and other transient retries."""
    eval_set_id: str | None = None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str | None = None
    """The globally unique identifier for the run (if any)."""
    eval_id: str | None = None
    """The globally unique identifier for the task execution (if any)."""
    sample_id: str | None = None
    """The globally unique identifier for the sample execution (if any)."""
    task_name: str | None = None
    """The name of the task whose model call is being retried (if any)."""
    exception_type: str | None = None
    """The type name of the exception that triggered the retry (e.g. "RateLimitError"), if known."""
    status_code: int | None = None
    """The HTTP status code of the failure that triggered the retry (e.g. 429 or 503), if any."""


@dataclass(frozen=True)
class SampleScoring:
    """Sample scoring hook event data."""

    eval_set_id: str | None
    """The globally unique identifier for the eval set (if any)."""
    run_id: str
    """The globally unique identifier for the run."""
    eval_id: str
    """The globally unique identifier for the task execution."""
    sample_id: str
    """The globally unique identifier for the sample execution."""


@dataclass(frozen=True)
class ApiKeyOverride:
    """Api key override hook event data."""

    env_var_name: str
    """The name of the environment var containing the API key (e.g. OPENAI_API_KEY)."""
    value: str
    """The original value of the environment variable."""


class Hooks:
    """Base class for hooks.

    Note that whenever hooks are called, they are wrapped in a try/except block to
    catch any exceptions that may occur. This is to ensure that a hook failure does not
    affect the overall execution of the eval. If a hook fails, a warning will be logged.

    #### Hook lifecycle

    The ``@hooks`` decorator instantiates your class once, at import time, and
    registers that single instance. Inspect never creates a second instance and
    never destroys it: the registry holds it for the lifetime of the process, and
    there is no teardown event. Do per-run cleanup in ``on_run_end`` or
    ``on_eval_set_end``.

    Because there is exactly one instance, ``self`` is shared by every eval set,
    run, task, sample and epoch in the process:

    - State stored on ``self`` by one sample is visible to all the others. Key
      per-sample state by ``data.sample_id`` and remove it in ``on_sample_end``,
      otherwise it accumulates for the life of the process.
    - Samples run concurrently on a single event loop, so a call for one sample
      can begin at any ``await`` in an in-flight call for another. Don't assume
      one call completes before the next begins. (Within a single sample,
      ``on_sample_event`` calls are serialized.)

    #### Ownership of hook event data

    Event objects passed via ``on_sample_event`` and the ``EvalSample`` passed
    via ``on_sample_end`` are owned by the framework. Hook implementations may
    read these objects and may retain references for inspection, but **must
    not mutate them in place**. The framework retains references to these
    objects and may serialize, copy, or further transform them after the
    hook returns; in-place mutation is undefined behavior. If a hook needs a
    mutable working copy, call ``data.event.model_copy(deep=True)`` (or the
    equivalent on the sample) inside the hook and operate on that copy.
    """

    def enabled(self) -> bool:
        """Check if the hook should be enabled.

        Default implementation returns True.

        Hooks may wish to override this to e.g. check the presence of an environment
        variable or a configuration setting.

        Will be called frequently, so consider caching the result if the computation is
        expensive. Keep the value stable during a sample so finalization can determine
        whether the hook needs the full sample before dispatching ``on_sample_end``.
        """
        return True

    def needs_full_sample(self) -> bool:
        """Whether ``on_sample_end`` requires the fully materialized sample.

        Defaults to ``True``. Summary-only hooks may return ``False`` to allow
        empty ``events`` and ``attachments`` and ``timelines=None``. They must
        also accept a full sample when another consumer needs its history.
        Hooks using the default ``Hooks.on_sample_end`` never require full history.
        """
        return True

    async def on_eval_set_start(self, data: EvalSetStart) -> None:
        """On eval set start.

        A "eval set" is an invocation of `eval_set()` for a log directory. Note
        that the `eval_set_id` will be stable across multiple invocations of
        `eval_set()` for the same log directory.

        Args:
           data: Eval set start data.
        """
        pass

    async def on_eval_set_end(self, data: EvalSetEnd) -> None:
        """On eval set end.

        Args:
           data: Eval set end data.
        """
        pass

    async def on_run_start(self, data: RunStart) -> None:
        """On run start.

        A "run" is a single invocation of `eval()` or `eval_retry()` which may contain
        many Tasks, each with many Samples and many epochs. Note that `eval_retry()`
        can be invoked multiple times within an `eval_set()`.

        Args:
           data: Run start data.
        """
        pass

    async def on_run_end(self, data: RunEnd) -> None:
        """On run end.

        Args:
           data: Run end data.
        """
        pass

    async def on_task_start(self, data: TaskStart) -> None:
        """On task start.

        Args:
           data: Task start data.
        """
        pass

    async def on_task_end(self, data: TaskEnd) -> None:
        """On task end.

        Called once for every `on_task_start` call (each task retry attempt
        has its own pair), with the task's final log: on success, and also
        when the task errors or is cancelled. `data.log.status` is then
        `"error"` or `"cancelled"`, and `data.log.results` may be partial or
        missing. If the final log could not be written, or `debug_errors`
        re-raised an exception before it was written, `data.log` is an
        errored log that was not written to the log directory. A log that
        was written is passed as is.

        Args:
           data: Task end data.
        """
        pass

    async def on_sample_init(self, data: SampleInit) -> None:
        """On sample init.

        Called when a sample has been scheduled and is about to begin
        initialization, before sandbox environments are created. This hook can
        be used to gate sandbox resource provisioning.

        If the sample errors and retries, this will not be called again.

        If a sample is run for multiple epochs, this will be called once per epoch.

        Args:
           data: Sample init data.
        """
        pass

    async def on_sample_start(self, data: SampleStart) -> None:
        """On sample start.

        Called when a sample is about to start, after its sandbox environments
        are created. Called once, by the first attempt that starts: an attempt
        that fails before it starts (for example, in sandbox setup) does not call
        it, and a retry after an attempt that started does not call it again. A
        sample whose every attempt fails before it starts never calls it.

        If a sample is run for multiple epochs, this will be called once per epoch.

        Args:
           data: Sample start data.
        """
        pass

    async def on_sample_event(self, data: SampleEvent) -> None:
        """On sample event.

        Called when a sample event is emmitted. Pending events are not
        logged here (i.e. ToolEvent and ModelEvent are not logged until
        they are complete).

        Args:
           data: Sample event.
        """
        pass

    async def on_sample_end(self, data: SampleEnd) -> None:
        """On sample end.

        Called when a sample has either completed successfully, or when a sample has
        errored and has no retries remaining.

        If a sample is run for multiple epochs, this will be called once per epoch.

        Args:
           data: Sample end data.
        """
        pass

    async def on_before_model_generate(self, data: BeforeModelGenerate) -> None:
        """Called before a model's generate() method is invoked.

        This is called before cache lookup and before model API access
        verification, so hook mutations to inputs/tools/config are reflected in
        cache keys and in the actual API call.

        Also called before a provider's native compaction request (see
        `Model.compact()`), with `tool_choice="none"`. That request is never
        cached, and a provider may not use every setting in `data.config`.
        Token counting has its own hook, `on_before_model_count_tokens()`.

        Note that this fires inside the retry wrapper, so it will be called
        on each retry attempt, not just the first.

        Args:
           data: Pre-generation data including input messages, tools, and config.
        """
        pass

    async def on_before_model_count_tokens(self, data: BeforeModelCountTokens) -> None:
        """Called before a model's tokens are counted (see `Model.count_tokens()`).

        The provider gets the changed `data.config`, so a hook that adds
        `extra_headers` to generate calls can add them here too. Not every
        provider sends them with a count. An agent that compacts its context
        counts tokens on most turns, so keep this fast.

        Called on each retry attempt, not just the first, and also when the
        provider counts locally and sends no request.

        Args:
           data: The model and config for the count.
        """
        pass

    async def on_model_retry(self, data: ModelRetry) -> None:
        """Called before a model call is retried after a transient failure.

        Fires once per retry (i.e. not for the initial attempt), before the
        backoff sleep. Useful for surfacing how much time is spent in rate
        limiting and other retries (see `data.wait_time` for the upcoming
        backoff duration).

        Args:
           data: Model retry data.
        """
        pass

    async def on_sample_attempt_start(self, data: SampleAttemptStart) -> None:
        """On sample attempt start.

        Fired at the beginning of every attempt that starts (including the first).
        Unlike on_sample_start which fires once per sample, this fires on retries too.
        Not fired for an attempt that fails before it starts (for example, in
        sandbox setup).

        Args:
           data: Sample attempt start data.
        """
        pass

    async def on_sample_attempt_end(self, data: SampleAttemptEnd) -> None:
        """On sample attempt end.

        Fired at the end of every attempt that started (including the last).
        Unlike on_sample_end which fires once per sample, this fires on retries too.

        Args:
           data: Sample attempt end data.
        """
        pass

    async def on_model_usage(self, data: ModelUsageData) -> None:
        """Called when a call to a model's generate() method completes successfully without hitting Inspect's local cache.

        Note that this is not called when Inspect's local cache is used and is a cache
        hit (i.e. if no external API call was made). Provider-side caching will result
        in this being called.

        Args:
           data: Model usage data.
        """
        pass

    async def on_model_cache_usage(self, data: ModelCacheUsageData) -> None:
        """Called when a call to a model's generate() method completes successfully by hitting Inspect's local cache.

        Args:
           data: Cached model usage data.
        """
        pass

    async def on_sample_scoring(self, data: SampleScoring) -> None:
        """Called before the sample is scored.

        Can be used by hooks to demarcate the end of solver execution and the start of scoring.

        Args:
           data: Sample scoring data.
        """
        pass

    def override_api_key(self, data: ApiKeyOverride) -> str | None:
        """Optionally override an API key.

        When overridden, this method may return a new API key value which will be used
        in place of the original one during the eval.

        Args:
            data: Api key override data.

        Returns:
            str | None: The new API key value to use, or None to use the original value.
        """
        return None


T = TypeVar("T", bound=Hooks)


def hooks(
    name: str, description: str
) -> Callable[[Type[T] | Callable[[], Type[T]]], Type[T]]:
    """Decorator for registering a hook subscriber.

    Either decorate a subclass of `Hooks`, or a function which returns the type
    of a subclass of `Hooks`. This decorator will instantiate the hook class
    and store it in the registry.

    Instantiation happens eagerly, when the decorator runs (i.e. when the
    defining module is imported), and the resulting instance is reused for every
    event for the lifetime of the process. See `Hooks` for what that implies for
    instance state.

    Args:
        name (str): Name of the subscriber (e.g. "audit logging").
        description (str): Short description of the hook (e.g. "Copies eval files to
            S3 bucket for auditing.").
    """

    def wrapper(hook_type: Type[T] | Callable[[], Type[T]]) -> Type[T]:
        # Resolve the hook type if it's a function.
        if not isinstance(hook_type, type):
            hook_type = hook_type()
        if not issubclass(hook_type, Hooks):
            raise TypeError(f"Hook must be a subclass of Hooks, got {hook_type}")

        # Instantiate an instance of the Hooks class.
        hook_instance = hook_type()
        hook_name = registry_name(hook_instance, name)
        registry_add(
            hook_instance,
            RegistryInfo(
                type="hooks", name=hook_name, metadata={"description": description}
            ),
        )
        return hook_type

    return wrapper


async def emit_eval_set_start(eval_set_id: str, log_dir: str) -> None:
    data = EvalSetStart(eval_set_id=eval_set_id, log_dir=log_dir)
    await _emit_to_all(lambda hook: hook.on_eval_set_start(data))


async def emit_eval_set_end(eval_set_id: str, log_dir: str) -> None:
    data = EvalSetEnd(eval_set_id=eval_set_id, log_dir=log_dir)
    await _emit_to_all(lambda hook: hook.on_eval_set_end(data))


async def emit_run_start(
    eval_set_id: str | None, run_id: str, tasks: list[ResolvedTask]
) -> None:
    data = RunStart(
        eval_set_id=eval_set_id,
        run_id=run_id,
        task_names=[task.task.name for task in tasks],
    )
    await _emit_to_all(lambda hook: hook.on_run_start(data))


async def emit_run_end(
    eval_set_id: str | None,
    run_id: str,
    logs: EvalLogs,
    exception: BaseException | None = None,
) -> None:
    data = RunEnd(
        eval_set_id=eval_set_id, run_id=run_id, logs=logs, exception=exception
    )
    await _emit_to_all(lambda hook: hook.on_run_end(data))


async def emit_task_start(
    logger: TaskLogger, plan: EvalPlan, started: list[Hooks]
) -> None:
    """Call `on_task_start` on every enabled hook.

    Each hook is appended to `started` before its `on_task_start` is called,
    so the hooks that were entered are known even when a hook raises or the
    call is cancelled. Pass the same list to `emit_task_end`.
    """
    data = TaskStart(
        eval_set_id=logger.eval.eval_set_id,
        run_id=logger.eval.run_id,
        eval_id=logger.eval.eval_id,
        spec=logger.eval,
        plan=plan,
    )

    async def start(hook: Hooks) -> None:
        started.append(hook)
        await hook.on_task_start(data)

    await _emit_to_all(start)


async def emit_task_end(
    logger: TaskLogger, log: EvalLog, pending: list[Hooks], *, raise_limits: bool
) -> None:
    """Call `on_task_end` on each hook in `pending`, removing it first.

    `pending` holds the hooks `emit_task_start` entered, so each gets exactly
    one end, even when this is called again after an interrupted call.

    With `raise_limits=False` (the error, cancel and fallback paths), the
    calls run shielded, so an abort cannot discard a log already written, and
    a `LimitExceededError` or cancellation exception raised by one hook is
    logged and the remaining hooks are still called. Under the shield such a
    cancellation can only come from the hook; a cancelled enclosing scope is
    delivered again after the shield exits.
    """
    data = TaskEnd(
        eval_set_id=logger.eval.eval_set_id,
        run_id=logger.eval.run_id,
        eval_id=logger.eval.eval_id,
        log=log,
    )
    with anyio.CancelScope(shield=not raise_limits):
        while pending:
            await _call_hook_safely(
                pending.pop(0),
                lambda hook: hook.on_task_end(data),
                raise_limits,
                contain_cancellation=not raise_limits,
            )


async def emit_sample_init(
    eval_set_id: str | None,
    run_id: str,
    eval_id: str,
    sample_id: str,
    summary: EvalSampleSummary,
) -> None:
    data = SampleInit(
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
        summary=summary,
    )
    await _emit_to_all(lambda hook: hook.on_sample_init(data))


async def emit_sample_start(
    eval_set_id: str | None,
    run_id: str,
    eval_id: str,
    sample_id: str,
    summary: EvalSampleSummary,
) -> None:
    data = SampleStart(
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
        summary=summary,
    )
    await _emit_to_all(lambda hook: hook.on_sample_start(data))


def emit_sample_event(
    eval_set_id: str | None,
    run_id: str,
    eval_id: str,
    sample_id: str,
    event: Event,
) -> None:
    active = sample_active()
    if active is None or active.event_send is None:
        return
    if event.pending:
        return
    data = SampleEvent(
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
        event=event,
    )
    try:
        active.event_send.send_nowait(data)
    except (anyio.ClosedResourceError, anyio.BrokenResourceError):
        pass


def start_sample_event_emitter() -> None:
    """Start the background coroutine that emits sample events to hooks.

    Must be called after active.start(tg) so that the task group is available.
    The emitter owns a receiver clone so cancelling a drain does not discard
    events still queued for a live emitter. The original receiver remains
    available for the drain after the emitter's task group is cancelled.
    Start once per sample, or after a drain closes the prior sender. A drain
    retains ownership of its captured handles when a new emitter starts.
    """
    active = sample_active()
    if active is None or active.tg is None:
        return

    send_stream, receive_stream = anyio.create_memory_object_stream[SampleEvent](
        math.inf
    )
    done = anyio.Event()
    emitter_receive = receive_stream.clone()

    async def _emit_loop(
        receive: MemoryObjectReceiveStream[SampleEvent],
        done: anyio.Event,
    ) -> None:
        try:
            async for data in receive:
                try:

                    async def _call_hook(hook: Hooks, d: SampleEvent = data) -> None:
                        await hook.on_sample_event(d)

                    await _emit_to_all(_call_hook)
                except Exception as ex:
                    logger.warning(f"Exception in sample event emitter: {ex}")
        finally:
            receive.close()
            done.set()

    try:
        active.tg.start_soon(_emit_loop, emitter_receive, done)
    except BaseException:
        emitter_receive.close()
        receive_stream.close()
        send_stream.close()
        raise
    active.event_send = send_stream
    active.event_receive = receive_stream
    active.event_done = done


def _close_sample_event_streams(active: ActiveSample) -> None:
    """Close the sample's handles even when cancellation skips the drain.

    The emitter closes its own receiver clone when its loop ends.
    Sample teardown owns the remaining sender and original receiver.
    """
    if active.event_send is not None:
        active.event_send.close()
    if active.event_receive is not None:
        active.event_receive.close()
    active.event_send = None
    active.event_receive = None
    active.event_done = None


async def drain_sample_events() -> None:
    """Drain all queued sample events and wait for the emitter to finish.

    Must be called before emit_sample_end() to ensure all queued events are
    delivered before the sample end hook fires. A timed-out callback may
    finish later; the emitter closes its receiver clone when its loop ends.
    """
    active = sample_active()
    if active is None:
        return
    send_stream = active.event_send
    receive_stream = active.event_receive
    done = active.event_done

    try:
        # Close the send stream to signal no more events
        if send_stream is not None:
            await send_stream.aclose()

        # Wait for the background emitter to finish processing
        if done is not None:
            with anyio.move_on_after(5):
                await done.wait()
            if not done.is_set():
                logger.warning("Timed out waiting for sample event emitter to drain")

        # Process any remaining events the background emitter didn't get to
        # (e.g. scoring events queued after the solver task group was cancelled)
        if receive_stream is not None:
            try:
                while True:
                    data = receive_stream.receive_nowait()

                    async def _emit_event(hook: Hooks, d: SampleEvent = data) -> None:
                        await hook.on_sample_event(d)

                    await _emit_to_all(_emit_event)
            except (anyio.WouldBlock, anyio.EndOfStream, anyio.ClosedResourceError):
                pass
    except Exception as ex:
        logger.warning(f"Exception draining sample events: {ex}")
    finally:
        if send_stream is not None:
            send_stream.close()
        if receive_stream is not None:
            receive_stream.close()
        if active.event_done is done:
            active.event_send = None
            active.event_receive = None
            active.event_done = None


async def emit_sample_end(
    eval_set_id: str | None,
    run_id: str,
    eval_id: str,
    sample_id: str,
    sample: EvalSample,
) -> None:
    data = SampleEnd(
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
        sample=sample,
    )
    await _emit_to_all(lambda hook: hook.on_sample_end(data))


async def emit_before_model_generate(
    model_name: str,
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
    cache: Literal["write"] | None,
) -> None:
    from inspect_ai.log._samples import sample_active

    active = sample_active()

    data = BeforeModelGenerate(
        model_name=model_name,
        input=input,
        tools=tools,
        tool_choice=tool_choice,
        config=config,
        cache=cache,
        eval_set_id=active.eval_set_id if active else None,
        run_id=active.run_id if active else None,
        eval_id=active.eval_id if active else None,
        sample_id=active.id if active else None,
        task_name=active.task if active else None,
    )
    await _emit_to_all(lambda hook: hook.on_before_model_generate(data))


async def emit_before_model_count_tokens(
    model_name: str, config: GenerateConfig
) -> None:
    from inspect_ai.log._samples import sample_active

    active = sample_active()

    data = BeforeModelCountTokens(
        model_name=model_name,
        config=config,
        eval_set_id=active.eval_set_id if active else None,
        run_id=active.run_id if active else None,
        eval_id=active.eval_id if active else None,
        sample_id=active.id if active else None,
        task_name=active.task if active else None,
    )
    await _emit_to_all(lambda hook: hook.on_before_model_count_tokens(data))


async def emit_sample_attempt_start(
    eval_set_id: str | None,
    run_id: str,
    eval_id: str,
    sample_id: str,
    summary: EvalSampleSummary,
    attempt: int,
) -> None:
    data = SampleAttemptStart(
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
        summary=summary,
        attempt=attempt,
    )
    await _emit_to_all(lambda hook: hook.on_sample_attempt_start(data))


async def emit_sample_attempt_end(
    eval_set_id: str | None,
    run_id: str,
    eval_id: str,
    sample_id: str,
    summary: EvalSampleSummary,
    attempt: int,
    error: EvalError | None,
    will_retry: bool,
) -> None:
    data = SampleAttemptEnd(
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
        summary=summary,
        attempt=attempt,
        error=error,
        will_retry=will_retry,
    )
    await _emit_to_all(lambda hook: hook.on_sample_attempt_end(data))


async def emit_model_usage(
    model_name: str,
    usage: ModelUsage,
    call_duration: float,
    retries: int,
    event_id: str | None = None,
) -> None:
    from inspect_ai.log._samples import sample_active

    # Read eval context from the active sample contextvar (if available).
    active = sample_active()
    eval_set_id: str | None = None
    run_id: str | None = None
    eval_id: str | None = None
    task_name: str | None = None
    if active is not None:
        eval_set_id = active.eval_set_id
        run_id = active.run_id
        eval_id = active.eval_id
        task_name = active.task

    data = ModelUsageData(
        model_name=model_name,
        usage=usage,
        call_duration=call_duration,
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        task_name=task_name,
        retries=retries,
        event_id=event_id,
    )
    await _emit_to_all(lambda hook: hook.on_model_usage(data))


async def emit_model_cache_usage(model_name: str, usage: ModelUsage) -> None:
    data = ModelCacheUsageData(model_name=model_name, usage=usage)
    await _emit_to_all(lambda hook: hook.on_model_cache_usage(data))


async def emit_model_retry(
    model_name: str,
    attempt: int,
    wait_time: float,
    exception_type: str | None = None,
    status_code: int | None = None,
) -> None:
    # Read eval context from the active sample contextvar (if available).
    active = sample_active()
    eval_set_id: str | None = None
    run_id: str | None = None
    eval_id: str | None = None
    sample_id: str | None = None
    task_name: str | None = None
    if active is not None:
        eval_set_id = active.eval_set_id
        run_id = active.run_id
        eval_id = active.eval_id
        sample_id = active.sample_uuid
        task_name = active.task

    data = ModelRetry(
        model_name=model_name,
        attempt=attempt,
        wait_time=wait_time,
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
        task_name=task_name,
        exception_type=exception_type,
        status_code=status_code,
    )
    await _emit_to_all(lambda hook: hook.on_model_retry(data))


async def emit_sample_scoring(
    eval_set_id: str | None, run_id: str, eval_id: str, sample_id: str
) -> None:
    data = SampleScoring(
        eval_set_id=eval_set_id,
        run_id=run_id,
        eval_id=eval_id,
        sample_id=sample_id,
    )

    await _emit_to_all(lambda hook: hook.on_sample_scoring(data))


def has_api_key_override() -> bool:
    """Check if any hooks have implemented `override_api_key()`."""
    for hook in get_all_hooks():
        for cls in type(hook).mro():
            if "override_api_key" in cls.__dict__:
                if cls is not Hooks:
                    return True
                break
    return False


def override_api_key(env_var_name: str, value: str) -> str | None:
    data = ApiKeyOverride(env_var_name=env_var_name, value=value)
    for hook in get_all_hooks():
        if not hook.enabled():
            continue
        try:
            overridden = hook.override_api_key(data)
            if overridden is not None:
                return overridden
        except Exception as ex:
            logger.warning(
                f"Exception calling override_api_key on hook '{hook.__class__.__name__}': {ex}"
            )
    # If none have been overridden, fall back to legacy behaviour.
    return override_api_key_legacy(env_var_name, value)


_hooks_cache: list[Hooks] = []
_hooks_cache_state: tuple[int, int] = (-1, -1)


def get_all_hooks() -> list[Hooks]:
    """Get all registered hooks.

    Cached against (registry_version, len(registry)): the first call (or
    any call after the registry mutates) does the full `registry_find`
    walk; subsequent calls with no change return the cached list directly.

    The version counter is bumped by `registry_add`. The length is tracked
    in addition so direct deletions from `_registry` (used by some tests)
    also invalidate the cache — an add+delete sequence bumps both, a pure
    delete changes only length, and a pure add changes both.

    `_emit_to_all` calls this on every hook emission, and a typical eval
    fires ~50 emissions per sample (one per Event, plus per-generate /
    per-attempt / per-sample lifecycle hooks). The un-cached scan walks the
    entire process-wide registry — Tasks, Solvers, Scorers, Models, etc. —
    which dominates loop CPU at high concurrency.
    """
    from inspect_ai._util import registry as _registry_mod

    global _hooks_cache, _hooks_cache_state
    state = (_registry_mod._registry_version, len(_registry_mod._registry))
    if state != _hooks_cache_state:
        _hooks_cache = cast(
            list[Hooks],
            registry_find(lambda info: info.type == "hooks"),
        )
        _hooks_cache_state = state
    return _hooks_cache


def _implements_on_sample_end(hook: Hooks) -> bool:
    for cls in type(hook).mro():
        if "on_sample_end" in cls.__dict__:
            return cls is not Hooks
    return False


def any_hook_needs_full_sample() -> bool:
    """Whether any enabled hook needs full history, assuming it does on error."""
    for hook in get_all_hooks():
        if not _implements_on_sample_end(hook):
            continue
        try:
            if hook.enabled() and hook.needs_full_sample():
                return True
        except Exception as ex:
            logger.warning(
                f"Exception consulting enabled()/needs_full_sample() on hook "
                f"'{hook.__class__.__name__}': {ex}"
            )
            return True
    return False


async def _emit_to_all(callable: Callable[[Hooks], Awaitable[None]]) -> None:
    for hook in get_all_hooks():
        if not hook.enabled():
            continue
        await _call_hook_safely(hook, callable)


async def _call_hook_safely(
    hook: Hooks,
    callable: Callable[[Hooks], Awaitable[None]],
    raise_limits: bool = True,
    contain_cancellation: bool = False,
) -> None:
    try:
        await callable(hook)
    except LimitExceededError as ex:
        # We propagate LimitExceededError so that limits can be enforced via hooks.
        if raise_limits:
            raise
        logger.warning(f"Limit exceeded in hook '{hook.__class__.__name__}': {ex}")
    except anyio.get_cancelled_exc_class():
        if not contain_cancellation:
            raise
        logger.warning(f"Cancellation raised in hook '{hook.__class__.__name__}'")
    except Exception as ex:
        logger.warning(f"Exception calling hook '{hook.__class__.__name__}': {ex}")
