import contextlib
import functools
import logging
import math
import os
from contextlib import nullcontext
from contextvars import Token, copy_context
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence, cast

import anyio
import anyio.lowlevel
from anyio.abc import TaskGroup

from inspect_ai._control.eval_state import reset_run_registries
from inspect_ai._control.pause import dispatch_model_name, note_dispatch_models
from inspect_ai._control.server import (
    control_server,
    keep_alive_intent,
    request_keep_alive,
    reset_keep_alive,
    resolve_ctl_server,
    wait_for_shutdown_async,
)
from inspect_ai._eval.handoff import (
    LaunchHandoff,
    emit_launch_handoff,
    print_ctl_pointer,
)
from inspect_ai._util.notgiven import NOT_GIVEN, NotGiven
from inspect_ai.agent._agent import Agent, is_agent
from inspect_ai.agent._as_solver import as_solver
from inspect_ai.model._model_config import (
    ModelConfig,
    model_roles_config_to_model_roles,
)
from inspect_ai.model._model_data.model_data import ModelCost
from inspect_ai.model._model_info import set_model_cost
from inspect_ai.model._util import resolve_model_costs, resolve_model_roles
from inspect_ai.util._anyio import inner_exception

# The imports above must load before _display (circular import).
# isort: split
from shortuuid import uuid
from typing_extensions import Unpack

from inspect_ai._display.core.active import active_display as active_task_display
from inspect_ai._display.core.active import display as task_display
from inspect_ai._eval.task.scan import Scanners, scan_context
from inspect_ai._sentinel._config import (
    SentinelEndpointConfig,
    SentinelEndpoints,
    SentinelProxy,
    SentinelSpec,
    merge_sentinel_endpoints,
    resolve_sentinel_endpoints,
    resolve_sentinel_spec,
    sentinel_config,
)
from inspect_ai._util._async import (
    current_async_backend,
    raise_unwrapped,
    unwrap_exception_group,
)
from inspect_ai._util.asyncfiles import with_async_fs
from inspect_ai._util.config import parse_cli_args, resolve_args
from inspect_ai._util.constants import (
    DEFAULT_EPOCHS,
    DEFAULT_LOG_FORMAT,
    DEFAULT_LOG_SHARED,
    JSON_LOG_FORMAT,
)
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import absolute_file_path, filesystem
from inspect_ai._util.log_context import set_run_shape
from inspect_ai._util.logger import warn_once
from inspect_ai._util.platform import platform_init
from inspect_ai._util.redact import fill_redacted, redacted_names
from inspect_ai._util.registry import registry_lookup, registry_package_name
from inspect_ai.approval._apply import init_tool_approval
from inspect_ai.approval._policy import (
    ApprovalPolicy,
    ApprovalPolicyConfig,
    approval_policies_from_config,
    config_from_approval_policies,
)
from inspect_ai.log import EvalConfig, EvalLog, EvalLogInfo, IncompleteAction
from inspect_ai.log._file import read_eval_log_async
from inspect_ai.log._formats.eee import EEEOptions
from inspect_ai.log._recorders import create_recorder_for_format
from inspect_ai.log._recorders.buffer import cleanup_sample_buffers
from inspect_ai.log._tamper_evident._supported import check_supported
from inspect_ai.model import (
    GenerateConfig,
    GenerateConfigArgs,
    Model,
    ModelRoles,
)
from inspect_ai.model._model import (
    get_model,
    init_active_model,
    init_model_roles,
    resolve_models,
)
from inspect_ai.review._apply import init_tool_review
from inspect_ai.review._policy import (
    ReviewPolicy,
    ReviewPolicyConfig,
    config_from_review_policies,
    review_policies_from_config,
)
from inspect_ai.scorer._reducer import reducer_log_names
from inspect_ai.solver._chain import chain, is_solver_sequence
from inspect_ai.solver._solver import Solver, SolverSpec
from inspect_ai.tool._mcp._config import redacted_mcp_server_names
from inspect_ai.util import SandboxEnvironmentType
from inspect_ai.util._checkpoint import CheckpointConfig, normalize_checkpoint
from inspect_ai.util._concurrency import AdaptiveConcurrency
from inspect_ai.util._display import (
    DisplayType,
    display_type,
    display_type_initialized,
    init_call_display_type,
    init_display_type,
)
from inspect_ai.util._limit import TokenLimit, token_limit_fields
from inspect_ai.util._notify import build_apprise, init_apprise

from .context import init_eval_context
from .eval_set_pruning import is_placeholder
from .loader import resolve_task_file_sandbox, resolve_task_source, resolve_tasks
from .log_convert import resolve_log_convert
from .run import eval_run
from .task import Epochs, PreviousTask, Task, TaskSource
from .task.enqueue import (
    RunQueue,
    attempt_scope,
    bind_run_queue,
    creator_model,
    is_fed,
    unbind_run_queue,
)
from .task.images import InputMediaPolicy
from .task.resolved import ResolvedTask, resolved_model_names
from .task.sample_source import HANDLE_DATASET_NAME
from .task.tasks import Tasks

log = logging.getLogger(__name__)


def eval(
    tasks: Tasks,
    model: str | Model | list[str] | list[Model] | None | NotGiven = NOT_GIVEN,
    model_base_url: str | None = None,
    model_args: dict[str, Any] | str = dict(),
    model_roles: ModelRoles | None = None,
    task_args: dict[str, Any] | str = dict(),
    sandbox: SandboxEnvironmentType | None = None,
    sandbox_cleanup: bool | None = None,
    sandbox_prebuilt: bool | None = None,
    checkpoint: CheckpointConfig | bool | None = None,
    acp_server: bool | int | str | None = None,
    ctl_server: bool | str | None = None,
    solver: Solver | SolverSpec | Agent | Sequence[Solver] | None = None,
    scanner: "Scanners | None" = None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    trace: bool | None = None,
    display: DisplayType | None = None,
    approval: str | list[ApprovalPolicy] | ApprovalPolicyConfig | None = None,
    review: str | list[ReviewPolicy] | ReviewPolicyConfig | None = None,
    notification: bool | str | None = None,
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    log_dir: str | None = None,
    log_format: Literal["eval", "json"] | None = None,
    limit: int | tuple[int, int] | None = None,
    sample_id: str | int | list[str] | list[int] | list[str | int] | None = None,
    sample_shuffle: bool | int | None = None,
    epochs: int | Epochs | None = None,
    fail_on_error: bool | float | None = None,
    continue_on_fail: bool | None = None,
    retry_on_error: int | None = None,
    score_on_error: bool | None = None,
    debug_errors: bool | None = None,
    message_limit: int | None = None,
    token_limit: int | str | TokenLimit | None = None,
    turn_limit: int | None = None,
    time_limit: int | None = None,
    working_limit: int | None = None,
    cost_limit: float | None = None,
    model_cost_config: str | dict[str, ModelCost] | None = None,
    max_samples: int | None = None,
    max_dataset_memory: int | None = None,
    max_tasks: int | None = None,
    max_subprocesses: int | None = None,
    max_sandboxes: int | None = None,
    log_samples: bool | None = None,
    log_realtime: bool | None = None,
    log_images: bool | None = None,
    log_model_api: bool | None = None,
    log_refusals: bool | None = None,
    log_buffer: int | None = None,
    log_shared: bool | int | None = None,
    log_header_only: bool | None = None,
    run_samples: bool = True,
    score: bool = True,
    score_display: bool | None = None,
    eval_set_id: str | None = None,
    eval_set_tasks: list[str] | None = None,
    scan_id: str | None = None,
    task_retry_attempts: int | None = None,
    sentinel: SentinelSpec | None = None,
    sentinel_proxy: SentinelProxy | None = None,
    tamper_evident_store: str | None = None,
    sentinel_endpoints: SentinelEndpoints | None = None,
    *,
    log_convert: list[Literal["atif"] | EEEOptions] | None = None,
    log_convert_dir: str | None = None,
    **kwargs: Unpack[GenerateConfigArgs],
) -> list[EvalLog]:
    r"""Evaluate tasks using a Model.

    Args:
        tasks: Task(s) to evaluate. If None, attempt
            to evaluate a task in the current working directory
        model: Model(s) for evaluation. If not specified use the value of the INSPECT_EVAL_MODEL
            environment variable. Specify `None` to define no default model(s), which will
            leave model usage entirely up to tasks.
        model_base_url: Base URL for communicating
            with the model API.
        model_args: Model creation args
            (as a dictionary or as a path to a JSON or YAML config file)
        model_roles: Named roles for use in `get_model()` (a role can also map to a list of models).
        task_args: Task creation arguments
            (as a dictionary or as a path to a JSON or YAML config file)
        sandbox: Sandbox environment type
            (or optionally a str or tuple with a shorthand spec)
        sandbox_cleanup: Cleanup sandbox environments after task completes
            (defaults to True)
        sandbox_prebuilt: Treat sandbox images as prebuilt, skipping builds
            and failing at task startup when an image is missing
            (defaults to False)
        checkpoint: Checkpoint configuration for this eval, or `True` to
            enable checkpointing with the default trigger (every 500k
            tokens) — equivalent to the bare `--checkpoint` CLI flag.
            Overrides any task- or sample-level `checkpoint` that enables
            checkpointing when set. A task can opt out with
            `Task(checkpoint=False)`, which overrides this enable for that
            task only.
        acp_server: Expose this eval over an Agent Client Protocol server.
            `True` enables a default AF_UNIX socket at `<inspect_data_dir>/acp/<pid>.sock`;
            an integer binds a TCP loopback port; a string is taken as a custom
            UNIX socket path; `None` (default) does not start an ACP server.
        ctl_server: Control-channel server for this eval process.
            `True` or `None` (default) binds the default AF_UNIX socket;
            `False` disables the control endpoint; `"keep"` additionally
            keeps the process running after the eval finishes so external
            clients can still query its state — exit via `inspect ctl process release`
            (or `POST /release`).
        solver: Alternative solver for task(s).
            Optional (uses task solver by default).
        scanner: Scanner(s) to apply to each sample's transcript after the
            sample completes.
        tags: Tags to associate with this evaluation run.
        metadata: Metadata to associate with this evaluation run.
        trace: Trace message interactions with evaluated model to terminal.
        display: Task display type (defaults to 'full').
        approval: Tool use approval policies.
            Either a path to an approval policy config file, an ApprovalPolicyConfig, or a list of approval policies.
            Defaults to no approval policy.
        review: Tool result review policies.
            Either a path to a review policy config file, a ReviewPolicyConfig, or a list of review policies.
            Defaults to no review policy.
        notification: Enable out-of-band notifications when a human-in-the-loop
            interaction (`ask_user`, human approval) is posted. Pass `True` to
            send via the URL(s) in the `INSPECT_EVAL_NOTIFICATION` environment
            variable (single URL, comma-separated list, or path to an Apprise
            config file). Alternatively pass a path to an Apprise YAML/text
            config file. URLs are not accepted directly so secrets never end up
            in source code, shell history, process listings, or eval logs.
            Requires the `apprise` package.
        log_level: Level for logging to the console: "debug", "http", "sandbox",
            "info", "warning", "error", "critical", or "notset" (defaults to "warning")
        log_level_transcript: Level for logging to the log file (defaults to "info")
        log_dir: Output path for logging results
            (defaults to file log in ./logs directory).
        log_format: Format for writing log files (defaults
            to "eval", the native high-performance format).
        limit: Limit evaluated samples
            (defaults to all samples).
        sample_id: Evaluate specific sample(s) from the dataset. Use plain ids or preface with task names as required to disambiguate ids across tasks (e.g. `popularity:10`); a prefix that names no task in the run is part of the id, and an empty list selects no samples.
        sample_shuffle: Shuffle order of samples (pass a seed to make the order deterministic).
        epochs: Epochs to repeat samples for and optional score
            reducer function(s) used to combine sample scores (defaults to "mean")
        fail_on_error: `True` to fail on first sample error
            (default); `False` to never fail on sample errors; Value between 0 and 1
            to fail if a proportion of total samples fails. Value greater than 1 to fail
            eval if a count of samples fails.
        continue_on_fail: `True` to continue running and only fail at the end if the `fail_on_error` condition is met.
            `False` to fail eval immediately when the `fail_on_error` condition is met (default).
        retry_on_error: Number of times to retry samples if they encounter errors
            (by default, no retries occur).
        score_on_error: Score samples that error rather than failing the eval mid-run.
            Errors still count toward the `fail_on_error` threshold for marking the eval
            log as 'error'. Only takes effect after retries (if any) are exhausted.
        debug_errors: Raise task errors (rather than logging them)
            so they can be debugged (defaults to False).
        message_limit: Limit on total messages used for each sample.
        token_limit: Limit on tokens used for each sample. An `int` (or a
            `TokenLimit` with type "all") limits total tokens; a `TokenLimit`
            with a `type` limits by output tokens or an arithmetic formula over
            `input`/`output`. Also accepts strings like "500k", "1m",
            "output:1m", or "(input*0.1)+output:1m".
        turn_limit: Limit on total turns (model generations) used for each sample.
        time_limit: Limit on clock time (in seconds) for samples.
        working_limit: Limit on working time (in seconds) for sample. Working
            time includes model generation, tool calls, etc. but does not include
            time spent waiting on retries or shared resources. While a wait is
            open, only model calls, sandbox commands and tool calls are charged,
            so working time can undercount; set `time_limit` as well to bound
            wall clock time.
        cost_limit: Limit on total cost (in dollars) for each sample.
            Requires model cost data via set_model_cost() or --model-cost-config.
        model_cost_config: YAML or JSON file with model prices for cost tracking
            or dict of model -> `ModelCost`
        max_samples: Maximum number of samples to run in parallel within each task
            (overrides a task's own `max_samples`; default is max_connections)
        max_dataset_memory: Maximum MB of dataset sample data to hold in
            memory per task. When exceeded, samples are paged to a temporary
            file on disk (defaults to None, which keeps all samples in memory).
        max_tasks: Maximum number of tasks to run in parallel
            (defaults to number of models being evaluated). A task cancelled
            before it starts (`inspect ctl task cancel` or `drain`) is started
            outside this limit and ends at once with an error log reporting
            the cancellation, so it never takes a slot.
        max_subprocesses: Maximum number of subprocesses to
            run in parallel (default is the number of processors available to the eval)
        max_sandboxes: Maximum number of sandboxes (per-provider)
            to run in parallel.
        log_samples: Log detailed samples and scores (defaults to True)
        log_realtime: Log events in realtime (enables live viewing of samples in inspect view). Defaults to True.
        log_images: Retain inline image and other media bytes in the log file
            (retained unless `False`; when `False`, inline bytes are replaced with
            a placeholder). Controls retention only, not media fetching: media
            referenced by path or URL in fixed task input is materialized for
            the model (and logged as bytes unless `False`), while unresolved
            references added at runtime stay as given.
        log_model_api: Log raw model api requests and responses. True logs all calls, False logs only errors, None (default) logs the first few calls per model plus errors.
        log_refusals: Log warnings for model refusals.
        log_buffer: Number of samples to buffer before writing log file.
            If not specified, an appropriate default for the format and filesystem is
            chosen (10 for most all cases, 100 for JSON logs on remote filesystems).
        log_shared: Sync sample events to log directory so that users on other systems
            can see log updates in realtime (defaults to no syncing). Specify `True`
            to sync every 10 seconds, otherwise an integer to sync every `n` seconds.
        log_header_only: If `True`, the function should return only log headers rather
            than full logs with samples (defaults to `False`).
        run_samples: Run samples. If `False`, a log with `status=="started"` and an
            empty `samples` list is returned.
        score: Score output (defaults to True)
        score_display: Show scoring metrics in realtime (defaults to True)
        eval_set_id: Unique id for eval set (this is passed from `eval_set()` and should not be specified directly).
        eval_set_tasks: Names of every task in the eval set, so `task:id` sample selectors resolve the same way for a retried subset of tasks (this is passed from `eval_set()` and should not be specified directly).
        scan_id: Override the scan-dir identifier (defaults to `eval_set_id` or `run_id`). Set by `eval_retry` to reuse the original eval's scan dir.
        task_retry_attempts: Number of times to retry tasks (defaults to 0)
        sentinel: Monitors and protocols that watch the agent's steps (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            A protocol, a list or mapping of monitors and protocols with at least one protocol, a config file path or registered protocol name, or a parsed configuration. Monitors alone are an error: wrap them in `observe_only()` to record without acting.
            Overrides the task's sentinel. Defaults to no sentinel.
        sentinel_proxy: Whether to look for a sentinel sidecar behind each model's proxy, which then judges the agent's model calls. Off unless set: `off` (the default) never looks, `auto` uses a sidecar it finds, and `required` fails a task unless one is found. Only an Anthropic, OpenAI, OpenAI-compatible or Google model whose base URL was set is probed. Experimental: not yet a stable API; may change without notice.
        tamper_evident_store: URL of the tamper-evident store (`s3://bucket/prefix`, or `http(s)://host:port/store` with a token in `INSPECT_TAMPER_EVIDENT_TOKEN`). Each sample writes its events there as it runs. Unset (the default) turns tamper-evident logs off. Experimental: not yet a stable API; may change without notice.
        sentinel_endpoints: Named HTTP endpoints the sentinel's monitors may call with `context.host.fetch()` (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            A YAML or JSON file's path, or a mapping of names to a URL, an `inspect_sentinel.SentinelEndpoint` or a dictionary of an endpoint's fields. Merged over the task's endpoints by name. Write a credential as `${NAME}`, which is read from the environment. Defaults to no endpoints.
        log_convert: Convert each task's log when the task ends with a `success`
            log, to each target: `"atif"` (Agent Trajectory Interchange Format)
            or `EEEOptions` (Every Eval Ever), as `convert_eval_logs()` does.
            Other logs, and conversion errors, give a warning.
        log_convert_dir: Directory to write `log_convert` output to (required
            with `log_convert`).
        **kwargs: Model generation options.

    Returns:
        List of EvalLog (one for each task)
    """
    # standard platform init for top level entry points
    platform_init()

    # resolve eval trace
    max_tasks, max_samples = init_eval_display(
        display, trace, max_tasks, max_samples, model, run_samples
    )

    async def run_task_app() -> list[EvalLog]:
        # exceptions can escape when debug_errors is True and that's okay
        with unwrap_exception_group("first" if debug_errors else None):
            return await eval_async(
                tasks=tasks,
                model=model,
                model_base_url=model_base_url,
                model_args=model_args,
                model_roles=model_roles,
                task_args=task_args,
                sandbox=sandbox,
                sandbox_cleanup=sandbox_cleanup,
                sandbox_prebuilt=sandbox_prebuilt,
                checkpoint=checkpoint,
                solver=solver,
                scanner=scanner,
                tags=tags,
                metadata=metadata,
                approval=approval,
                review=review,
                sentinel=sentinel,
                sentinel_proxy=sentinel_proxy,
                tamper_evident_store=tamper_evident_store,
                notification=notification,
                log_level=log_level,
                log_level_transcript=log_level_transcript,
                log_dir=log_dir,
                log_format=log_format,
                limit=limit,
                sample_id=sample_id,
                sample_shuffle=sample_shuffle,
                epochs=epochs,
                fail_on_error=fail_on_error,
                continue_on_fail=continue_on_fail,
                retry_on_error=retry_on_error,
                score_on_error=score_on_error,
                debug_errors=debug_errors,
                message_limit=message_limit,
                token_limit=token_limit,
                turn_limit=turn_limit,
                time_limit=time_limit,
                working_limit=working_limit,
                cost_limit=cost_limit,
                model_cost_config=model_cost_config,
                max_samples=max_samples,
                max_dataset_memory=max_dataset_memory,
                max_tasks=max_tasks,
                max_subprocesses=max_subprocesses,
                max_sandboxes=max_sandboxes,
                log_samples=log_samples,
                log_realtime=log_realtime,
                log_images=log_images,
                log_model_api=log_model_api,
                log_refusals=log_refusals,
                log_buffer=log_buffer,
                log_shared=log_shared,
                log_convert=log_convert,
                log_convert_dir=log_convert_dir,
                log_header_only=log_header_only,
                run_samples=run_samples,
                score=score,
                score_display=score_display,
                acp_server=acp_server,
                ctl_server=ctl_server,
                eval_set_id=eval_set_id,
                eval_set_tasks=eval_set_tasks,
                scan_id=scan_id,
                task_retry_attempts=task_retry_attempts,
                sentinel_endpoints=sentinel_endpoints,
                **kwargs,
            )

    result = task_display().run_task_app(with_async_fs(run_task_app))

    # print scan status after the task display has exited so the
    # message lands AFTER the panel + `Log:` line. Only when eval owns
    # the scan lifecycle (standalone call, not nested in eval_set).
    if scanner is not None and eval_set_id is None:
        from inspect_ai._eval.task.scan import print_scan_status

        resolved_log_dir = absolute_file_path(
            log_dir if log_dir else os.environ.get("INSPECT_LOG_DIR", "./logs")
        )
        print_scan_status(resolved_log_dir, scanner)

    return result


# single call to eval_async at a time
_eval_async_running = False


async def eval_async(
    tasks: Tasks,
    model: str | Model | list[str] | list[Model] | None | NotGiven = NOT_GIVEN,
    model_base_url: str | None = None,
    model_args: dict[str, Any] | str = dict(),
    model_roles: ModelRoles | None = None,
    task_args: dict[str, Any] | str = dict(),
    sandbox: SandboxEnvironmentType | None = None,
    sandbox_cleanup: bool | None = None,
    sandbox_prebuilt: bool | None = None,
    checkpoint: CheckpointConfig | bool | None = None,
    acp_server: bool | int | str | None = None,
    ctl_server: bool | str | None = None,
    solver: Solver | SolverSpec | Agent | Sequence[Solver] | None = None,
    scanner: "Scanners | None" = None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    approval: str | list[ApprovalPolicy] | ApprovalPolicyConfig | None = None,
    review: str | list[ReviewPolicy] | ReviewPolicyConfig | None = None,
    notification: bool | str | None = None,
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    log_dir: str | None = None,
    log_format: Literal["eval", "json"] | None = None,
    limit: int | tuple[int, int] | None = None,
    sample_id: str | int | list[str] | list[int] | list[str | int] | None = None,
    sample_shuffle: bool | int | None = None,
    epochs: int | Epochs | None = None,
    fail_on_error: bool | float | None = None,
    continue_on_fail: bool | None = None,
    retry_on_error: int | None = None,
    score_on_error: bool | None = None,
    debug_errors: bool | None = None,
    message_limit: int | None = None,
    token_limit: int | str | TokenLimit | None = None,
    turn_limit: int | None = None,
    time_limit: int | None = None,
    working_limit: int | None = None,
    cost_limit: float | None = None,
    model_cost_config: str | dict[str, ModelCost] | None = None,
    max_samples: int | None = None,
    max_dataset_memory: int | None = None,
    max_tasks: int | None = None,
    max_subprocesses: int | None = None,
    max_sandboxes: int | None = None,
    log_samples: bool | None = None,
    log_realtime: bool | None = None,
    log_images: bool | None = None,
    log_model_api: bool | None = None,
    log_refusals: bool | None = None,
    log_buffer: int | None = None,
    log_shared: bool | int | None = None,
    log_header_only: bool | None = None,
    run_samples: bool = True,
    score: bool = True,
    score_display: bool | None = None,
    eval_set_id: str | None = None,
    eval_set_tasks: list[str] | None = None,
    scan_id: str | None = None,
    task_retry_attempts: int | None = None,
    sentinel: SentinelSpec | None = None,
    sentinel_proxy: SentinelProxy | None = None,
    tamper_evident_store: str | None = None,
    sentinel_endpoints: SentinelEndpoints | None = None,
    *,
    log_convert: list[Literal["atif"] | EEEOptions] | None = None,
    log_convert_dir: str | None = None,
    **kwargs: Unpack[GenerateConfigArgs],
) -> list[EvalLog]:
    r"""Evaluate tasks using a Model (async).

    Args:
        tasks: Task(s) to evaluate. If None, attempt
            to evaluate a task in the current working directory
        model: Model(s) for evaluation. If not specified use the value of the INSPECT_EVAL_MODEL
            environment variable. Specify `None` to define no default model(s), which will
            leave model usage entirely up to tasks.
        model_base_url: Base URL for communicating with the model API.
        model_args: Model creation args (as a dictionary or as a path to a JSON or YAML config file
        model_roles: Named roles for use in `get_model()` (a role can also map to a list of models).
        task_args: Task creation arguments (as a dictionary or as a path to a JSON or YAML config file)
        sandbox: Sandbox environment type (or optionally a str or tuple with a shorthand spec)
        sandbox_cleanup: Cleanup sandbox environments after task completes (defaults to True)
        sandbox_prebuilt: Treat sandbox images as prebuilt, skipping builds and failing at task startup when an image is missing (defaults to False)
        checkpoint: Checkpoint configuration for this eval, or `True` to enable checkpointing with the default trigger (every 500k tokens), equivalent to the bare `--checkpoint` CLI flag. Overrides any task- or sample-level `checkpoint` when set.
        acp_server: Expose this eval over an Agent Client Protocol server.
            `True` enables a default AF_UNIX socket at `<inspect_data_dir>/acp/<pid>.sock`;
            an integer binds a TCP loopback port; a string is taken as a custom
            UNIX socket path; `None` (default) does not start an ACP server.
        ctl_server: Control-channel server for this eval process.
            `True` or `None` (default) binds the default AF_UNIX socket;
            `False` disables the control endpoint; `"keep"` additionally
            keeps the process running after the eval finishes so external
            clients can still query its state — exit via `inspect ctl process release`
            (or `POST /release`).
        solver: Alternative solver for task(s).  Optional (uses task solver by default).
        scanner: Scanner(s) to apply to each sample's transcript after the sample completes.
        tags: Tags to associate with this evaluation run.
        metadata: Metadata to associate with this evaluation run.
        approval: Tool use approval policies.
            Either a path to an approval policy config file, an ApprovalPolicyConfig, or a list of approval policies.
            Defaults to no approval policy.
        review: Tool result review policies.
            Either a path to a review policy config file, a ReviewPolicyConfig, or a list of review policies.
            Defaults to no review policy.
        notification: Enable out-of-band notifications when a human-in-the-loop
            interaction (`ask_user`, human approval) is posted. Pass `True` to
            send via the URL(s) in the `INSPECT_EVAL_NOTIFICATION` environment
            variable (single URL, comma-separated list, or path to an Apprise
            config file). Alternatively pass a path to an Apprise YAML/text
            config file. URLs are not accepted directly so secrets never end up
            in source code, shell history, process listings, or eval logs.
            Requires the `apprise` package.
        log_level: Level for logging to the console: "debug", "http", "sandbox",
            "info", "warning", "error", "critical", or "notset" (defaults to "warning")
        log_level_transcript: Level for logging to the log file (defaults to "info")
        log_dir: Output path for logging results (defaults to file log in ./logs directory).
        log_format: Format for writing log files (defaults to "eval", the native high-performance format).
        limit: Limit evaluated samples (defaults to all samples).
        sample_id: Evaluate specific sample(s) from the dataset. Use plain ids or preface with task names as required to disambiguate ids across tasks (e.g. `popularity:10`); a prefix that names no task in the run is part of the id, and an empty list selects no samples.
        sample_shuffle: Shuffle order of samples (pass a seed to make the order deterministic).
        epochs: Epochs to repeat samples for and optional score
            reducer function(s) used to combine sample scores (defaults to "mean")
        fail_on_error: `True` to fail on first sample error
            (default); `False` to never fail on sample errors; Value between 0 and 1
            to fail if a proportion of total samples fails. Value greater than 1 to fail eval if a count of samples fails.
        continue_on_fail: `True` to continue running and only fail at the end if the `fail_on_error` condition is met.
            `False` to fail eval immediately when the `fail_on_error` condition is met (default).
        retry_on_error: Number of times to retry samples if they encounter errors
            (by default, no retries occur).
        score_on_error: Score samples that error rather than failing the eval mid-run.
            Errors still count toward the `fail_on_error` threshold for marking the eval
            log as 'error'. Only takes effect after retries (if any) are exhausted.
        debug_errors: Raise task errors (rather than logging them) so they can be debugged (defaults to False).
        message_limit: Limit on total messages used for each sample.
        token_limit: Limit on tokens used for each sample. An `int` (or a
            `TokenLimit` with type "all") limits total tokens; a `TokenLimit`
            with a `type` limits by output tokens or an arithmetic formula over
            `input`/`output`. Also accepts strings like "500k", "1m",
            "output:1m", or "(input*0.1)+output:1m".
        turn_limit: Limit on total turns (model generations) used for each sample.
        time_limit: Limit on clock time (in seconds) for samples.
        working_limit: Limit on working time (in seconds) for sample. Working
            time includes model generation, tool calls, etc. but does not include
            time spent waiting on retries or shared resources. While a wait is
            open, only model calls, sandbox commands and tool calls are charged,
            so working time can undercount; set `time_limit` as well to bound
            wall clock time.
        cost_limit: Limit on total cost (in dollars) for each sample.
            Requires model cost data via set_model_cost() or --model-cost-config.
        model_cost_config: YAML or JSON file with model prices for cost tracking
            or dict of model -> `ModelCost`
        max_samples: Maximum number of samples to run in parallel within each task
            (overrides a task's own `max_samples`; default is max_connections)
        max_dataset_memory: Maximum MB of dataset sample data to hold in
            memory per task. When exceeded, samples are paged to a temporary
            file on disk (defaults to None, which keeps all samples in memory).
        max_tasks: Maximum number of tasks to run in parallel
            (defaults to number of models being evaluated). A task cancelled
            before it starts (`inspect ctl task cancel` or `drain`) is started
            outside this limit and ends at once with an error log reporting
            the cancellation, so it never takes a slot.
        max_subprocesses: Maximum number of subprocesses to run in parallel (default is the number of processors available to the eval)
        max_sandboxes: Maximum number of sandboxes (per-provider) to run in parallel.
        log_samples: Log detailed samples and scores (defaults to True)
        log_realtime: Log events in realtime (enables live viewing of samples in inspect view). Defaults to True.
        log_images: Retain inline image and other media bytes in the log file (retained unless `False`; when `False`, inline bytes are replaced with a placeholder). Controls retention only, not media fetching: media referenced by path or URL in fixed task input is materialized for the model (and logged as bytes unless `False`), while unresolved references added at runtime stay as given.
        log_model_api: Log raw model api requests and responses. True logs all calls, False logs only errors, None (default) logs the first few calls per model plus errors.
        log_refusals: Log warnings for model refusals.
        log_buffer: Number of samples to buffer before writing log file.
            If not specified, an appropriate default for the format and filesystem is
            chosen (10 for most all cases, 100 for JSON logs on remote filesystems).
        log_shared: Indicate that the log directory is shared, which results in additional syncing of realtime log data for Inspect View.
        log_header_only: If `True`, the function should return only log headers rather than full logs with samples (defaults to `False`).
        run_samples: Run samples. If `False`, a log with `status=="started"` and an empty `samples` list is returned.
        score: Score output (defaults to True)
        score_display: Show scoring metrics in realtime (defaults to True)
        eval_set_id: Unique id for eval set (this is passed from `eval_set()` and should not be specified directly).
        eval_set_tasks: Names of every task in the eval set, so `task:id` sample selectors resolve the same way for a retried subset of tasks (this is passed from `eval_set()` and should not be specified directly).
        scan_id: Override the scan-dir identifier (defaults to `eval_set_id` or `run_id`). Set by `eval_retry` to reuse the original eval's scan dir.
        task_retry_attempts: Number of times to retry tasks (defaults to 0)
        sentinel: Monitors and protocols that watch the agent's steps (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            A protocol, a list or mapping of monitors and protocols with at least one protocol, a config file path or registered protocol name, or a parsed configuration. Monitors alone are an error: wrap them in `observe_only()` to record without acting.
            Overrides the task's sentinel. Defaults to no sentinel.
        sentinel_proxy: Whether to look for a sentinel sidecar behind each model's proxy, which then judges the agent's model calls. Off unless set: `off` (the default) never looks, `auto` uses a sidecar it finds, and `required` fails a task unless one is found. Only an Anthropic, OpenAI, OpenAI-compatible or Google model whose base URL was set is probed. Experimental: not yet a stable API; may change without notice.
        tamper_evident_store: URL of the tamper-evident store (`s3://bucket/prefix`, or `http(s)://host:port/store` with a token in `INSPECT_TAMPER_EVIDENT_TOKEN`). Each sample writes its events there as it runs. Unset (the default) turns tamper-evident logs off. Experimental: not yet a stable API; may change without notice.
        sentinel_endpoints: Named HTTP endpoints the sentinel's monitors may call with `context.host.fetch()` (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            A YAML or JSON file's path, or a mapping of names to a URL, an `inspect_sentinel.SentinelEndpoint` or a dictionary of an endpoint's fields. Merged over the task's endpoints by name. Write a credential as `${NAME}`, which is read from the environment. Defaults to no endpoints.
        log_convert: Convert each task's log when the task ends with a `success`
            log, to each target: `"atif"` (Agent Trajectory Interchange Format)
            or `EEEOptions` (Every Eval Ever), as `convert_eval_logs()` does.
            Other logs, and conversion errors, give a warning.
        log_convert_dir: Directory to write `log_convert` output to (required
            with `log_convert`).
        **kwargs: Model generation options.

    Returns:
        List of EvalLog (one for each task)
    """
    # normalize `checkpoint=True` (enable, defer trigger) to a config;
    # this is the single choke point for the eval layer — `eval`,
    # `eval_set`, `eval_retry`, and `eval_retry_async` all funnel here.
    checkpoint = normalize_checkpoint(checkpoint)

    # validate ctl_server here too (it's resolved where it's consumed, at the
    # control-server bind inside the run) so a bad value fails fast as an
    # argument error rather than after models, tasks, and run-start hooks
    # have already initialized
    resolve_ctl_server(ctl_server)

    # clear a stale keep-alive intent left by a prior run in this process —
    # but only for a standalone eval. When nested in an eval-set (eval_set_id
    # set), eval_set() owns the intent: it sets it BEFORE this inner eval()
    # runs to advertise the impending park, so resetting here would erase it.
    if eval_set_id is None:
        reset_keep_alive()

    result: list[EvalLog] | None = None

    async def run(tg: TaskGroup) -> None:
        try:
            nonlocal result
            result = await _eval_async_inner(
                tg=tg,
                tasks=tasks,
                model=model,
                model_base_url=model_base_url,
                model_args=model_args,
                model_roles=model_roles,
                task_args=task_args,
                sandbox=sandbox,
                sandbox_cleanup=sandbox_cleanup,
                sandbox_prebuilt=sandbox_prebuilt,
                checkpoint=checkpoint,
                solver=solver,
                scanner=scanner,
                tags=tags,
                metadata=metadata,
                approval=approval,
                review=review,
                sentinel=sentinel,
                sentinel_proxy=sentinel_proxy,
                tamper_evident_store=tamper_evident_store,
                notification=notification,
                log_level=log_level,
                log_level_transcript=log_level_transcript,
                log_dir=log_dir,
                log_format=log_format,
                limit=limit,
                sample_id=sample_id,
                sample_shuffle=sample_shuffle,
                epochs=epochs,
                fail_on_error=fail_on_error,
                continue_on_fail=continue_on_fail,
                retry_on_error=retry_on_error,
                score_on_error=score_on_error,
                debug_errors=debug_errors,
                message_limit=message_limit,
                token_limit=token_limit,
                turn_limit=turn_limit,
                time_limit=time_limit,
                working_limit=working_limit,
                cost_limit=cost_limit,
                model_cost_config=model_cost_config,
                max_samples=max_samples,
                max_dataset_memory=max_dataset_memory,
                max_tasks=max_tasks,
                max_subprocesses=max_subprocesses,
                max_sandboxes=max_sandboxes,
                log_samples=log_samples,
                log_realtime=log_realtime,
                log_images=log_images,
                log_model_api=log_model_api,
                log_refusals=log_refusals,
                log_buffer=log_buffer,
                log_shared=log_shared,
                log_convert=log_convert,
                log_convert_dir=log_convert_dir,
                log_header_only=log_header_only,
                run_samples=run_samples,
                score=score,
                score_display=score_display,
                acp_server=acp_server,
                ctl_server=ctl_server,
                eval_set_id=eval_set_id,
                eval_set_tasks=eval_set_tasks,
                scan_id=scan_id,
                task_retry_attempts=task_retry_attempts,
                sentinel_endpoints=sentinel_endpoints,
                **kwargs,
            )
        finally:
            tg.cancel_scope.cancel()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(run, tg)
    except Exception as ex:
        raise_unwrapped(ex, inner_exception(ex))
    except anyio.get_cancelled_exc_class():
        # Cancelled exceptions are expected and handled by _eval_async_inner
        if result is None:
            raise

    assert result is not None, "Eval async did not return a result."

    return result


async def _eval_async_inner(
    tg: TaskGroup,
    tasks: Tasks,
    model: str | Model | list[str] | list[Model] | None | NotGiven = NOT_GIVEN,
    model_base_url: str | None = None,
    model_args: dict[str, Any] | str = dict(),
    model_roles: ModelRoles | None = None,
    task_args: dict[str, Any] | str = dict(),
    sandbox: SandboxEnvironmentType | None = None,
    sandbox_cleanup: bool | None = None,
    sandbox_prebuilt: bool | None = None,
    checkpoint: CheckpointConfig | None = None,
    acp_server: bool | int | str | None = None,
    ctl_server: bool | str | None = None,
    solver: Solver | SolverSpec | Agent | Sequence[Solver] | None = None,
    scanner: "Scanners | None" = None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    approval: str | list[ApprovalPolicy] | ApprovalPolicyConfig | None = None,
    review: str | list[ReviewPolicy] | ReviewPolicyConfig | None = None,
    sentinel: SentinelSpec | None = None,
    sentinel_proxy: SentinelProxy | None = None,
    tamper_evident_store: str | None = None,
    notification: bool | str | None = None,
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    log_dir: str | None = None,
    log_format: Literal["eval", "json"] | None = None,
    limit: int | tuple[int, int] | None = None,
    sample_id: str | int | list[str] | list[int] | list[str | int] | None = None,
    sample_shuffle: bool | int | None = None,
    epochs: int | Epochs | None = None,
    fail_on_error: bool | float | None = None,
    continue_on_fail: bool | None = None,
    retry_on_error: int | None = None,
    score_on_error: bool | None = None,
    debug_errors: bool | None = None,
    message_limit: int | None = None,
    token_limit: int | str | TokenLimit | None = None,
    turn_limit: int | None = None,
    time_limit: int | None = None,
    working_limit: int | None = None,
    cost_limit: float | None = None,
    model_cost_config: str | dict[str, ModelCost] | None = None,
    max_samples: int | None = None,
    max_dataset_memory: int | None = None,
    max_tasks: int | None = None,
    max_subprocesses: int | None = None,
    max_sandboxes: int | None = None,
    log_samples: bool | None = None,
    log_realtime: bool | None = None,
    log_images: bool | None = None,
    log_model_api: bool | None = None,
    log_refusals: bool | None = None,
    log_buffer: int | None = None,
    log_shared: bool | int | None = None,
    log_convert: list[Literal["atif"] | EEEOptions] | None = None,
    log_convert_dir: str | None = None,
    log_header_only: bool | None = None,
    run_samples: bool = True,
    score: bool = True,
    score_display: bool | None = None,
    eval_set_id: str | None = None,
    eval_set_tasks: list[str] | None = None,
    scan_id: str | None = None,
    task_retry_attempts: int | None = None,
    sentinel_endpoints: SentinelEndpoints | None = None,
    **kwargs: Unpack[GenerateConfigArgs],
) -> list[EvalLog]:
    from inspect_ai.hooks._hooks import emit_run_end, emit_run_start

    # only a single call to eval_async can be active at a time, this used
    # to be due to running tasks switching to the task's directory, however
    # that feature no longer exists so we may be able to revisit this
    # restriction (probably just need to examine if there is *global* state
    # that could have conflicts in the case of multiple eval_async calls)
    global _eval_async_running
    if _eval_async_running:
        raise RuntimeError("Multiple concurrent calls to eval_async are not allowed.")

    # before the running flag, which keeps the display type from changing
    _init_full_display_without_task_app()

    _eval_async_running = True

    # the main try/finally below clears the flag; clear it here if startup
    # fails before reaching it
    try:
        # if we are called outside of eval() then set display type to "plain"
        if not display_type_initialized():
            init_display_type("plain")

        # resolve model and task args
        model_args = resolve_args(model_args)
        task_args = resolve_args(task_args)

        # apply model cost config
        if isinstance(model_cost_config, str):
            cost_data = resolve_args(model_cost_config)
            for cost_model_name, cost in cost_data.items():
                set_model_cost(cost_model_name, ModelCost(**cost))
        elif isinstance(model_cost_config, dict):
            for k, v in model_cost_config.items():
                set_model_cost(k, v)
    except BaseException:
        _eval_async_running = False
        raise

    run_id = uuid()

    queue_token: Token[RunQueue | None] | None = None
    trio_cancelled = False
    try:
        # intialise eval
        model = eval_init(
            model=model,
            model_base_url=model_base_url,
            model_args=model_args,
            max_subprocesses=max_subprocesses,
            log_level=log_level,
            log_level_transcript=log_level_transcript,
            log_refusals=log_refusals,
            task_group=tg,
            **kwargs,
        )

        # A TaskSource drives the run dynamically: its initial_tasks() seed the
        # run (resolved + validated up front like any task list) and become the
        # first batch; next_tasks() then feeds subsequent batches (see the eval
        # loop below). `tasks` may be a TaskSource instance or refer to one (a
        # @task_source function, a registered name, or a file.py@name spec); any
        # other task form resolves directly.
        task_source = resolve_task_source(tasks, task_args)

        # resolve tasks (a TaskSource seeds the run from initial_tasks(),
        # resolved inside eval_resolve_tasks' initialized model/role context)
        resolved_tasks, approval, review = eval_resolve_tasks(
            tasks,
            task_args,
            model,
            model_roles,
            GenerateConfig(**kwargs),
            approval,
            sandbox,
            sample_shuffle,
            checkpoint,
            notification,
            task_source=task_source,
            input_media_policy="trusted_pre_run",
            review=review,
        )
        eval_sentinel = (
            resolve_sentinel_spec(sentinel) if sentinel is not None else None
        )
        eval_sentinel_endpoints = (
            resolve_sentinel_endpoints(sentinel_endpoints)
            if sentinel_endpoints is not None
            else None
        )

        # warn and return empty string if we resolved no tasks
        if len(resolved_tasks) == 0:
            raise PrerequisiteError(
                "Error: No inspect tasks were found at the specified paths."
            )

        resolve_model_costs(resolved_tasks, cost_limit)

        # a model created from a log (eval-retry) can have redacted credentials:
        # refuse them here rather than in every sample. A model passed as a
        # task or solver argument is not checked: it refuses at its first
        # request, which can be after the solver has run. A check here would
        # also refuse a model the run never calls.
        for resolved_task in resolved_tasks:
            resolved_task.model._refuse_redacted_credentials(
                resolved_task.model.config.merge(
                    resolved_task.task.config.merge(GenerateConfig(**kwargs))
                ),
                hint=_retry_hint(resolved_task.model),
            )
            for role_models in (resolved_task.model_roles or {}).values():
                for role_model in (
                    role_models if isinstance(role_models, list) else [role_models]
                ):
                    role_model._refuse_redacted_credentials(
                        role_model.config, hint=_retry_hint(role_model)
                    )

        # make every resolved task's model addressable by the model pause
        # directives up-front, ahead of the dispatcher's own registration
        # (which happens as each batch is prepared, so it lags for tasks fed
        # to later batches). This is also the first dispatch_model_name call,
        # so the latch's name snapshots are taken here — before any generate
        # can rewrite a provider's model name
        note_dispatch_models([dispatch_model_name(t.model) for t in resolved_tasks])

        # if there is no max tasks then base it on unique model names
        if max_tasks is None:
            model_count = len(resolved_model_names(resolved_tasks))
            if model_count > 1:
                max_tasks = model_count

        # apply conversation display constraints
        if display_type() == "conversation":
            # single task at a time
            if max_tasks is not None:
                max_tasks = 1

            # single sample at a time
            max_samples = 1

            # multiple models not allowed in trace mode
            if len(model) > 1:
                raise PrerequisiteError(
                    "Trace mode cannot be used when evaluating multiple models."
                )

        # resolve recorder (confirm writeable)
        log_dir = log_dir if log_dir else os.environ.get("INSPECT_LOG_DIR", "./logs")
        log_dir = absolute_file_path(log_dir)
        recorder = create_recorder_for_format(log_format or DEFAULT_LOG_FORMAT, log_dir)
        if not recorder.is_writeable():
            raise PrerequisiteError(
                f"ERROR: You do not have write permission for the log_dir '{log_dir}'"
            )
        resolved_log_convert = resolve_log_convert(
            log_convert, log_convert_dir, log_dir, log_samples
        )

        # resolve log_shared
        log_shared = DEFAULT_LOG_SHARED if log_shared is True else log_shared

        # resolve header only
        log_header_only = log_header_only is True

        # validate that --log-shared can't use used with 'json' format
        if log_shared and log_format == JSON_LOG_FORMAT:
            raise PrerequisiteError(
                "ERROR: --log-shared is not compatible with the json log format."
            )

        if tamper_evident_store is not None:
            check_supported(
                log_format=log_format or DEFAULT_LOG_FORMAT,
                log_samples=log_samples,
                log_realtime=log_realtime,
                sentinel=eval_sentinel,
                sentinel_proxy=sentinel_proxy,
            )

        # resolve solver
        if is_agent(solver):
            solver = as_solver(solver)
        elif is_solver_sequence(solver):
            solver = chain(solver)
        else:
            solver = cast(Solver | SolverSpec | None, solver)

        # ensure consistency of limit and sample_id/sample_shuffe
        if sample_id is not None and limit is not None:
            raise ValueError("You cannot specify both sample_id and limit.")
        if sample_id is not None and sample_shuffle is not None:
            raise ValueError("You cannot specify both sample_id and sample_shuffle")

        # resolve epochs
        if isinstance(epochs, int):
            epochs = Epochs(epochs)
        if epochs is not None and epochs.epochs < 1:
            raise ValueError("epochs must be a positive integer.")

        # resolve log_model_api from env var if not explicitly set
        if log_model_api is None:
            log_model_api_env = os.environ.get("INSPECT_EVAL_LOG_MODEL_API")
            if log_model_api_env is not None:
                log_model_api = log_model_api_env.lower() in ("true", "1", "yes")

        # create config
        epochs_reducer = epochs.reducer if epochs else None
        token_limit_tokens, token_limit_type = token_limit_fields(token_limit)
        eval_config = EvalConfig(
            limit=limit,
            sample_id=sample_id,
            sample_shuffle=sample_shuffle,
            epochs=epochs.epochs if epochs else None,
            epochs_reducer=reducer_log_names(epochs_reducer)
            if epochs_reducer is not None
            else None,
            approval=config_from_approval_policies(approval) if approval else None,
            review=config_from_review_policies(review) if review else None,
            sentinel=sentinel_config(eval_sentinel, relative_to=os.getcwd())
            if eval_sentinel is not None
            else None,
            sentinel_proxy=sentinel_proxy,
            notification=notification,
            fail_on_error=fail_on_error,
            continue_on_fail=continue_on_fail,
            retry_on_error=retry_on_error,
            score_on_error=score_on_error,
            message_limit=message_limit,
            token_limit=token_limit_tokens,
            token_limit_type=token_limit_type,
            turn_limit=turn_limit,
            cost_limit=cost_limit,
            time_limit=time_limit,
            working_limit=working_limit,
            max_samples=max_samples,
            max_dataset_memory=max_dataset_memory,
            max_tasks=max_tasks,
            max_subprocesses=max_subprocesses,
            max_sandboxes=max_sandboxes,
            sandbox_cleanup=sandbox_cleanup,
            sandbox_prebuilt=sandbox_prebuilt,
            log_samples=log_samples,
            log_realtime=log_realtime,
            log_images=log_images,
            log_model_api=log_model_api,
            log_buffer=log_buffer,
            log_shared=log_shared,
            score_display=score_display,
            acp_server=acp_server,
        )

        # Max concurrently-executing (task × model) units. An explicit
        # max_tasks bounds it directly — including a single task definition
        # fanned across models, so `max_tasks=1` runs model-by-model rather
        # than all at once (see issue #4195). When unset it has already been
        # defaulted above to the model count (run all models in parallel) for
        # the multi-model case, else None → 1 (one task at a time).
        parallel = max_tasks if max_tasks is not None else 1

        # set run shape for log record enhancement
        if eval_config.epochs is not None:
            run_max_epochs = eval_config.epochs
        else:
            run_max_epochs = max(
                (t.task.epochs or DEFAULT_EPOCHS for t in resolved_tasks),
                default=DEFAULT_EPOCHS,
            )
        set_run_shape(
            (t.task.name for t in resolved_tasks),
            run_max_epochs,
        )

        # Bind the run's task queue so additional tasks can be added to this
        # run while it's in progress — imperatively via `enqueue_task`, or
        # declaratively via a `TaskSource`. Both resolve against the run's
        # models / config, and eval_run's dispatcher starts them under this
        # run_id as soon as a slot is free. Bound before the run-start hooks so
        # they see the run as in progress (eval_set_pruning.prune_task_call);
        # tasks they add are held and start after the seed tasks.
        resolve_added_tasks = functools.partial(
            _resolve_enqueued_tasks,
            models=model,
            model_roles=model_roles,
            config=GenerateConfig(**kwargs),
            sandbox=sandbox,
            sample_shuffle=sample_shuffle,
            checkpoint=checkpoint,
            cost_limit=cost_limit,
        )
        # every task name the run has seen, so `task:id` sample selectors
        # resolve against it: the enclosing eval set's tasks (a retry runs a
        # subset), then each task as it is added
        queue = RunQueue(
            run_id,
            resolve_added_tasks,
            list(eval_set_tasks or []),
            results_by_sequence=parallel == 1,
        )
        queue_token = bind_run_queue(queue)

        await emit_run_start(eval_set_id, run_id, resolved_tasks)

        # scan_id is whichever the caller passed explicitly (e.g. eval_retry
        # forwards the prior log's scan_id so the scan dir is reused), else
        # the eval_set_id (when nested inside `eval_set`), else this run's
        # uuid for a standalone eval. eval_set already wraps the run loop
        # in scan_context, so skip the wrap here when eval_set_id is set
        # to avoid double init/finalize.
        scan_id = scan_id or eval_set_id or run_id
        if scanner is not None and eval_set_id is None:
            scan_cm: contextlib.AbstractContextManager[None] = scan_context(
                scanner, scan_id=scan_id, log_dir=log_dir
            )
        else:
            scan_cm = contextlib.nullcontext()

        # Stand up the optional ACP server for this eval's run_id. When
        # `acp_server` (the EvalConfig field / CLI flag value) is falsy
        # the context manager yields None and binds nothing. The server
        # lives for the duration of the eval_run loop so any agent that
        # opens an `acp_session()` can be reached by external clients
        # via the discovery file in `<inspect_data_dir>/acp/`. Nested
        # rather than parenthesized because ``scan_cm`` is a sync
        # context manager and Python disallows mixing in the comma form.
        #
        # The control channel HTTP server is default-on (unlike ACP,
        # which is opt-in; disable with ctl_server=False). It exposes
        # live-eval read / direct / event-subscription operations to
        # `inspect ctl` CLI clients, TUIs, and agents. Bind failures are
        # logged and swallowed — eval correctness never depends on the
        # control channel coming up. See design/ctl/control-channel.md
        # "Implementation notes".
        #
        ctl = resolve_ctl_server(ctl_server)
        # Advertise keep-alive via the process-global latch (the single source
        # of truth the control server reports and the park gates on). A runtime
        # `POST /keep` sets the same latch. An eval-set demotes its inner eval()
        # to a plain on/off server and owns the latch itself, so ctl.keep_alive
        # is only ever set here for a standalone eval.
        if ctl.keep_alive:
            request_keep_alive()

        # Imported here rather than at module level: the ACP server pulls in
        # `acp.schema`, whose pydantic models are the single largest cost of
        # `import inspect_ai` / `inspect` CLI startup.
        from inspect_ai.agent._acp.server import acp_server as _acp_server

        async with (
            control_server(run_id=run_id, enabled=ctl.enabled) as _ctl_server,
            _acp_server(eval_id=run_id, transport=acp_server),
        ):
            # emitted here — after the control-server bind, before any task
            # work — so a listener that has seen the handoff can rely on the
            # control surface existing (or being definitively absent)
            control_socket = (
                str(_ctl_server.socket_path)
                if _ctl_server is not None and _ctl_server.socket_path is not None
                else None
            )
            emit_launch_handoff(
                LaunchHandoff(
                    run_id=run_id,
                    pid=os.getpid(),
                    log_dir=log_dir,
                    control_socket=control_socket,
                    eval_set_id=eval_set_id,
                )
            )
            print_ctl_pointer(control_socket)
            with scan_cm:
                # The one place eval_run is invoked: the seed and every task
                # added during the run (via `enqueue_task` or a `TaskSource`)
                # run under this run_id, through one dispatcher.
                logs = EvalLogs(
                    await eval_run(
                        eval_set_id=eval_set_id,
                        run_id=run_id,
                        queue=queue,
                        tasks=resolved_tasks,
                        parallel=parallel,
                        eval_config=eval_config,
                        eval_checkpoint=checkpoint,
                        recorder=recorder,
                        header_only=log_header_only,
                        log_convert=resolved_log_convert,
                        epochs_reducer=epochs_reducer,
                        approval=approval,
                        review=review,
                        sentinel=eval_sentinel,
                        sentinel_proxy=sentinel_proxy,
                        sentinel_endpoints=eval_sentinel_endpoints,
                        tamper_evident_store=tamper_evident_store,
                        solver=solver,
                        scanner=scanner,
                        scan_id=scan_id,
                        tags=tags,
                        metadata=metadata,
                        run_samples=run_samples,
                        score=score,
                        debug_errors=debug_errors is True,
                        task_retry_attempts=task_retry_attempts,
                        task_source=task_source,
                        **kwargs,
                    )
                )
            logs.run_cancelled = queue.run_cancelled

            # keep-alive: after the body, park while the control / ACP
            # servers are still up so `inspect ctl` can read state and
            # request shutdown. (Standalone eval parks here, inside the
            # task display; eval-set instead parks after the display has
            # closed — so this gate is scoped to standalone via eval_set_id.)
            # The intent covers the launch flag and runtime `POST /keep` /
            # `/release` (last-write-wins). EvalStates are cleared at the run
            # boundary below. Intent off (never asked, or a release won the
            # last word) skips the park and its notice entirely.
            if eval_set_id is None and keep_alive_intent() and _ctl_server is not None:
                import rich

                rich.get_console().print(
                    "Eval finished. Keeping process alive — press Ctrl+C "
                    "or run `inspect ctl process release` to let it exit.",
                    markup=False,
                    highlight=False,
                )
                await wait_for_shutdown_async(_ctl_server)

        # under trio, a Ctrl-C leaves the run's scope cancelled: finish the
        # run shielded (on asyncio, the cancellation ends it as before)
        trio_cancelled = (
            current_async_backend() == "trio"
            and anyio.current_effective_deadline() == -math.inf
        )
        with anyio.CancelScope(shield=True) if trio_cancelled else nullcontext():
            # cleanup sample buffers if required
            await cleanup_sample_buffers(log_dir)

            try:
                await emit_run_end(eval_set_id, run_id, logs)
            except UnboundLocalError:
                await emit_run_end(eval_set_id, run_id, EvalLogs([]))

    except BaseException as e:
        # a second Ctrl-C while finishing a cancelled trio run does not start
        # the hooks again
        if not trio_cancelled:
            with anyio.CancelScope(shield=True):
                await emit_run_end(eval_set_id, run_id, EvalLogs([]), e)
        raise e

    finally:
        _eval_async_running = False
        # Stop accepting task additions for this run.
        if queue_token is not None:
            unbind_run_queue(queue_token)
        # Clear the process-level EvalState registry and the retry-loop
        # config overrides at the run boundary (after any keep-alive park) —
        # but only for a standalone eval. When nested in an eval-set
        # (eval_set_id set) the eval-set owns this, clearing after its own
        # park.
        if eval_set_id is None:
            reset_run_registries()

    # return logs
    return logs


def _resolve_enqueued_tasks(
    tasks: Tasks,
    *,
    models: list[Model],
    model_roles: ModelRoles | None,
    config: GenerateConfig,
    sandbox: SandboxEnvironmentType | None,
    sample_shuffle: bool | int | None,
    checkpoint: CheckpointConfig | None,
    cost_limit: float | None,
) -> list[ResolvedTask]:
    """Resolve tasks added to a running eval (via ``enqueue_task``).

    Bound (via ``functools.partial``) to the run's models / config / roles /
    sandbox, then handed to the run's :class:`RunQueue` so additions resolve
    consistently with the run. Tasks added inside a running task attempt
    resolve once, under that attempt's model (:func:`creator_model`), in place
    of the run's models; elsewhere they resolve once per run model. Raises
    ``ValueError`` if the tasks can't be resolved or a task fed through its
    handle is passed as a ``ResolvedTask`` or ``PreviousTask``, and
    ``RuntimeError`` for a placeholder left by eval-set selection pruning
    (``is_placeholder``).
    """
    attempt_model = creator_model()
    if attempt_model is not None:
        models = [attempt_model]

    def resolve() -> list[ResolvedTask]:
        resolved_roles = resolve_model_roles(model_roles)
        resolved: list[ResolvedTask] = []
        for m in models:
            init_active_model(m, config)
            resolved.extend(
                resolve_tasks(
                    tasks,
                    {},
                    m,
                    resolved_roles,
                    sandbox,
                    sample_shuffle,
                    checkpoint,
                    input_media_policy="inline_only",
                )
            )
        return resolved

    # Resolve in an isolated (copied) context. Unlike the up-front
    # eval_resolve_tasks (which runs once in the eval context before samples
    # fork), this runs synchronously wherever enqueue_task() is called — which
    # may be inside a running solver / scorer / tool, or a sample/task_complete
    # callback. init_active_model() mutates the active-model and active
    # generate-config ContextVars, so running it in the caller's context would
    # swap that sample's active model out from under it; the copy keeps those
    # mutations local to resolution.
    resolved = [
        replace(resolved_task, input_media_policy="inline_only")
        for resolved_task in copy_context().run(resolve)
    ]
    if not resolved:
        raise ValueError("No tasks to enqueue (resolution produced none).")
    first = tasks[0] if isinstance(tasks, list) and tasks else tasks
    if isinstance(first, (ResolvedTask, PreviousTask)) and any(
        is_fed(resolved_task.task) for resolved_task in resolved
    ):
        raise ValueError(
            "Tasks fed through a handle (samples_from_handle()) must start "
            "fresh; pass the Task."
        )
    for resolved_task in resolved:
        if is_placeholder(resolved_task.task):
            raise RuntimeError(
                f"Task '{resolved_task.task.name}' was skipped by eval-set "
                "selection pruning, so it has no dataset, solver or scorer. "
                "Build tasks to add inside the running task (for example, "
                "call enqueue_task(child()) in a solver), or set "
                "INSPECT_EVAL_SET_NO_PRUNE=1."
            )
    resolve_model_costs(resolved, cost_limit)
    return resolved


def eval_retry(
    tasks: str | EvalLogInfo | EvalLog | list[str] | list[EvalLogInfo] | list[EvalLog],
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    log_dir: str | None = None,
    log_format: Literal["eval", "json"] | None = None,
    max_samples: int | None = None,
    max_tasks: int | None = None,
    max_subprocesses: int | None = None,
    max_sandboxes: int | None = None,
    sandbox_cleanup: bool | None = None,
    sandbox_prebuilt: bool | None = None,
    trace: bool | None = None,
    display: DisplayType | None = None,
    fail_on_error: bool | float | None = None,
    continue_on_fail: bool | None = None,
    retry_on_error: int | None = None,
    score_on_error: bool | None = None,
    debug_errors: bool | None = None,
    log_samples: bool | None = None,
    log_realtime: bool | None = None,
    log_images: bool | None = None,
    log_model_api: bool | None = None,
    log_refusals: bool | None = None,
    log_buffer: int | None = None,
    log_shared: bool | int | None = None,
    score: bool = True,
    score_display: bool | None = None,
    acp_server: bool | int | str | None = None,
    ctl_server: bool | str | None = None,
    scanner: "Scanners | None" = None,
    max_retries: int | None = None,
    timeout: int | None = None,
    attempt_timeout: int | None = None,
    stream_idle_timeout: int | None = None,
    max_connections: int | None = None,
    adaptive_connections: bool | int | AdaptiveConcurrency | None = None,
    checkpoint: CheckpointConfig | bool | None = None,
    incomplete_action: IncompleteAction = "retry",
    incomplete_max: int | float | None = None,
    model_cost_config: str | dict[str, ModelCost] | None = None,
    sentinel_proxy: SentinelProxy | None = None,
    extra_headers: dict[str, str] | None = None,
    model_args: dict[str, Any] | str = dict(),
    model_roles: ModelRoles | None = None,
    tamper_evident_store: str | None = None,
    sentinel_endpoints: SentinelEndpoints | None = None,
    max_transient_retries: int | None = None,
    *,
    log_convert: list[Literal["atif"] | EEEOptions] | None = None,
    log_convert_dir: str | None = None,
) -> list[EvalLog]:
    """Retry a previously failed evaluation task.

    Args:
        tasks: Log files for task(s) to retry.
        log_level: Level for logging to the console: "debug", "http", "sandbox",
            "info", "warning", "error", "critical", or "notset" (defaults to "warning")
        log_level_transcript: Level for logging to the log file (defaults to "info")
        log_dir: Output path for logging results
            (defaults to file log in ./logs directory).
        log_format: Format for writing log files (defaults
            to the format of the log being retried, inferred from its `.eval`/`.json`
            extension -- or the first such log when retrying multiple logs --
            otherwise "eval", the native high-performance format).
        max_samples: Maximum number of samples to run in parallel within each task
            (default is max_connections)
        max_tasks: Maximum number of tasks to run in parallel
            (defaults to number of models being evaluated). A task cancelled
            before it starts (`inspect ctl task cancel` or `drain`) is started
            outside this limit and ends at once with an error log reporting
            the cancellation, so it never takes a slot.
        max_subprocesses: Maximum number of subprocesses to
            run in parallel (default is the number of processors available to the eval)
        max_sandboxes: Maximum number of sandboxes (per-provider)
            to run in parallel.
        sandbox_cleanup: Cleanup sandbox environments after task completes
            (defaults to True)
        sandbox_prebuilt: Treat sandbox images as prebuilt, skipping builds
            and failing at task startup when an image is missing
            (defaults to False)
        trace: Trace message interactions with evaluated model to terminal.
        display: Task display type (defaults to 'full').
        fail_on_error: `True` to fail on a sample error
            (default); `False` to never fail on sample errors; Value between 0 and 1
            to fail if a proportion of total samples fails. Value greater than 1 to fail
            eval if a count of samples fails.
        continue_on_fail: `True` to continue running and only fail at the end if the `fail_on_error` condition is met.
            `False` to fail eval immediately when the `fail_on_error` condition is met (default).
        retry_on_error: Number of times to retry samples if they encounter errors
            (by default, no retries occur).
        score_on_error: Score samples that error rather than failing the eval mid-run.
            Errors still count toward the `fail_on_error` threshold for marking the eval
            log as 'error'. Only takes effect after retries (if any) are exhausted.
        debug_errors: Raise task errors (rather than logging them)
            so they can be debugged (defaults to False).
        log_samples: Log detailed samples and scores (defaults to True)
        log_realtime: Log events in realtime (enables live viewing of samples in inspect view). Defaults to True.
        log_images: Retain inline image and other media bytes in the log file
            (defaults to the setting of the log being retried, or retained
            unless `False`; when `False`, inline bytes are replaced with a
            placeholder). Controls retention only, not media fetching: media
            referenced by path or URL in fixed task input is materialized for
            the model (and logged as bytes unless `False`), while unresolved
            references added at runtime stay as given.
        log_model_api: Log raw model api requests and responses. True logs all calls, False logs only errors, None (default) logs the first few calls per model plus errors.
        log_refusals: Log warnings for model refusals.
        log_buffer: Number of samples to buffer before writing log file.
            If not specified, an appropriate default for the format and filesystem is
            chosen (10 for most all cases, 100 for JSON logs on remote filesystems).
        log_shared: Sync sample events to log directory so that users on other systems
            can see log updates in realtime (defaults to no syncing). Specify `True`
            to sync every 10 seconds, otherwise an integer to sync every `n` seconds.
        score: Score output (defaults to True)
        score_display: Show scoring metrics in realtime (defaults to True)
        ctl_server: Control-channel server for this eval process.
            `True` or `None` (default) binds the default AF_UNIX socket;
            `False` disables the control endpoint; `"keep"` additionally
            keeps the process running after the eval finishes so external
            clients can still query its state — exit via `inspect ctl process release`
            (or `POST /release`).
        acp_server: Override the original eval's ACP server transport on retry.
            `True` enables a default AF_UNIX socket; an integer binds a TCP
            loopback port; a string is taken as a custom UNIX socket path;
            `None` (default) replays whatever transport (or no transport) was
            persisted in the original log's `EvalConfig.acp_server`.
        scanner: Scanner(s) to apply to each sample's transcript after the sample
            completes. When provided, the existing scan dir from the original
            eval (keyed by its `eval_set_id` or `run_id`) is reused — same resume
            contract as `eval_set`: matching scanner config attaches, divergent
            config raises `PrerequisiteError`.
        max_retries:
            Maximum number of times to retry request.
        max_transient_retries:
            Maximum retries per request for transient failures, excluding rate limits.
        timeout:
            Request timeout (in seconds)
        attempt_timeout:
            Timeout (in seconds) for any given attempt (if exceeded, will abandon attempt and retry according to max_retries and max_transient_retries).
        stream_idle_timeout:
            Timeout (in seconds) on silence within a streaming response (if a streaming attempt delivers no chunk for this long, will abandon attempt and retry according to max_retries and max_transient_retries).
        max_connections:
            Maximum number of concurrent connections to Model API (default is per Model API)
        adaptive_connections:
            Adaptive concurrency for Model API connections. Defaults to enabled
            (resolves to `AdaptiveConcurrency()` defaults: min=10, start=20, max=100).
            Pass `False` to opt out (uses static concurrency), an integer `N` as
            shorthand for `AdaptiveConcurrency(max=N)`, or an `AdaptiveConcurrency`
            to fully customize bounds and tuning (cooldown_seconds, decrease_factor,
            scale_up_percent). An explicit `max_connections` or `batch=True`
            takes precedence and uses static concurrency.
        checkpoint:
            Checkpoint configuration for this retry, or `True` to enable
            checkpointing with the default trigger (every 500k tokens).
            Must match the config used on the original eval for resume
            detection to find the checkpoint files (the original
            `--checkpoint` is not recorded in the log file).
        incomplete_action: Disposition applied when recovering a crashed log
            before retrying, for samples that were in progress at crash.
            `"retry"` (default) re-runs them; `"error"` resolves them as
            operator terminations — if that leaves every expected sample
            final, the recovered log finalizes as `status="success"` and is
            returned without retrying (unless it has invalidated samples, which
            re-run). A finalized log lives at
            `<name>-recovered.eval` alongside the crashed log rather than in
            `log_dir`, so read its location from `EvalLog.location`.
        sentinel_proxy: Whether to look for a sentinel sidecar behind each model's proxy, as `eval()` takes it. Defaults to what the log records. Experimental: not yet a stable API; may change without notice.
        incomplete_max: Safety threshold for `incomplete_action="error"`
            (count if >= 1, or proportion of expected samples if strictly
            less than 1, so `1.0` means one sample, not 100%): when more
            than this many samples are in progress, fall back to the default
            recover-and-retry behavior. Has no effect (a warning is logged)
            with `incomplete_action="retry"`.
        model_cost_config: YAML or JSON file with model prices for cost tracking
            (or dictionary of model names to ModelCost instances).
        extra_headers: Values for request headers the log has redacted (logs
            don't record credentials). Other headers are not added or changed.
        model_args: Values for model args the log has redacted (a dictionary,
            or a path to a JSON or YAML config file). Other args are not
            added or changed.
        model_roles: Models whose headers and args give the values the log has
            redacted in the role of the same name. Nothing else about a role
            is changed. Not supported for a role with more than one model.
        tamper_evident_store: URL of the tamper-evident store (`s3://bucket/prefix`, or `http(s)://host:port/store` with a token in `INSPECT_TAMPER_EVIDENT_TOKEN`), as `eval()` takes it. The log doesn't record it, so a retry is told again. Experimental: not yet a stable API; may change without notice.
        sentinel_endpoints: Sentinel endpoints, as `eval()` takes them, whose headers give the values the log has redacted (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            An endpoint replaces the logged one of the same name whole, and one the log lacks is added. A logged endpoint with headers must be given again. Otherwise the logged endpoints are used, with each `${NAME}` read from the retry's environment.
        log_convert: Convert each task's log when the task ends with a `success`
            log, to each target: `"atif"` (Agent Trajectory Interchange Format)
            or `EEEOptions` (Every Eval Ever), as `convert_eval_logs()` does.
            Other logs, and conversion errors, give a warning.
        log_convert_dir: Directory to write `log_convert` output to (required
            with `log_convert`).

    Returns:
        List of EvalLog (one for each task)
    """
    # standard platform init for top level entry points
    platform_init()

    # resolve eval trace
    max_tasks, max_samples = init_eval_display(display, trace, max_tasks, max_samples)

    async def run_task_app() -> list[EvalLog]:
        return await eval_retry_async(
            tasks=tasks,
            log_level=log_level,
            log_level_transcript=log_level_transcript,
            log_dir=log_dir,
            log_format=log_format,
            max_samples=max_samples,
            max_tasks=max_tasks,
            max_subprocesses=max_subprocesses,
            max_sandboxes=max_sandboxes,
            sandbox_cleanup=sandbox_cleanup,
            sandbox_prebuilt=sandbox_prebuilt,
            fail_on_error=fail_on_error,
            continue_on_fail=continue_on_fail,
            retry_on_error=retry_on_error,
            score_on_error=score_on_error,
            debug_errors=debug_errors,
            log_samples=log_samples,
            log_realtime=log_realtime,
            log_images=log_images,
            log_model_api=log_model_api,
            log_refusals=log_refusals,
            log_buffer=log_buffer,
            log_shared=log_shared,
            log_convert=log_convert,
            log_convert_dir=log_convert_dir,
            score=score,
            score_display=score_display,
            acp_server=acp_server,
            ctl_server=ctl_server,
            scanner=scanner,
            max_retries=max_retries,
            max_transient_retries=max_transient_retries,
            timeout=timeout,
            attempt_timeout=attempt_timeout,
            stream_idle_timeout=stream_idle_timeout,
            max_connections=max_connections,
            adaptive_connections=adaptive_connections,
            checkpoint=checkpoint,
            incomplete_action=incomplete_action,
            incomplete_max=incomplete_max,
            model_cost_config=model_cost_config,
            sentinel_proxy=sentinel_proxy,
            tamper_evident_store=tamper_evident_store,
            extra_headers=extra_headers,
            model_args=model_args,
            model_roles=model_roles,
            sentinel_endpoints=sentinel_endpoints,
        )

    result = task_display().run_task_app(with_async_fs(run_task_app))

    # print scan status after the task display has exited so the
    # message lands AFTER the panel + `Log:` line. Matches `eval` /
    # `eval_set`'s trailing summary.
    if scanner is not None:
        from inspect_ai._eval.task.scan import print_scan_status

        resolved_log_dir = absolute_file_path(
            log_dir if log_dir else os.environ.get("INSPECT_LOG_DIR", "./logs")
        )
        print_scan_status(resolved_log_dir, scanner)

    return result


def _requalify_sample_ids(
    task: str, sample_id: str | int | list[str] | list[int] | list[str | int] | None
) -> str | int | list[str] | list[int] | list[str | int] | None:
    """Re-qualify a log's `sample_id` with its task name for a retry.

    A log records the selection already resolved for its task (a `task:`
    prefix stripped), and the retry resolves it again — so an id that itself
    begins with `<task>:` would be stripped twice. Prefixing each string id
    with the task name makes the second resolution return exactly what ran.
    """
    if isinstance(sample_id, list):
        return [f"{task}:{id}" if isinstance(id, str) else id for id in sample_id]
    elif isinstance(sample_id, str):
        return f"{task}:{sample_id}"
    else:
        return sample_id


_RETRY_CREDENTIALS_HINT = (
    " A retry can take headers and model args again, in `extra_headers`, "
    "`model_args` or `model_roles` (`--extra-headers`, `-M`, `--model-role`)."
)
_RETRY_BASE_URL_HINT = (
    " A retry cannot take a base URL again: run the eval again, or use an eval "
    "set, which takes its models from the call."
)


def _retry_hint(model: Model) -> str:
    """How to give a model its redacted credentials again, for its refusal."""
    if "base_url" in model._redacted:
        return _RETRY_BASE_URL_HINT
    return _RETRY_CREDENTIALS_HINT


def _fill_headers(
    config: GenerateConfig, extra_headers: Mapping[str, str] | None
) -> GenerateConfig:
    """Copy of a config from a log, with redacted headers taken from `extra_headers`."""
    headers = config.extra_headers
    return config.model_copy(
        update={"extra_headers": fill_redacted(headers, extra_headers)}
        if headers
        else None
    )


def _fill_model_roles(
    logged: dict[str, ModelConfig | list[ModelConfig]] | None,
    supplied: ModelRoles | None,
) -> dict[str, ModelConfig | list[ModelConfig]] | None:
    """Model roles from a log, with redacted credentials taken from `supplied`.

    A role with nothing redacted is left as it is: what is supplied for it is
    not used, so several models are not an error.
    """
    if not logged or not supplied:
        return logged
    filled = dict(logged)
    for role, config in logged.items():
        configs = config if isinstance(config, list) else [config]
        if role not in supplied or not any(
            redacted_names(c.config.extra_headers) or redacted_names(c.args)
            for c in configs
        ):
            continue
        model = (resolve_model_roles({role: supplied[role]}) or {})[role]
        if isinstance(config, list) or isinstance(model, list):
            raise PrerequisiteError(
                f"Credentials can't be supplied for model role '{role}': a role "
                "with more than one model is not supported."
            )
        filled[role] = config.model_copy(
            update={
                "config": _fill_headers(config.config, model.config.extra_headers),
                "args": fill_redacted(config.args, model.model_args),
            }
        )
    return filled


def _retry_sentinel_endpoints(
    logged: dict[str, SentinelEndpointConfig] | None, supplied: SentinelEndpoints | None
) -> dict[str, Any] | None:
    """The sentinel endpoints a retry runs with: the log's, with those in `supplied` in place of the logged one of the same name.

    The log keeps the names of an endpoint's headers but not their values, so
    a logged endpoint with headers must be in `supplied`, or the retry would
    call it without them. Each logged `${NAME}` is left to be read from the
    retry's environment.
    """
    if not logged and supplied is None:
        return None
    given = resolve_sentinel_endpoints(supplied) if supplied is not None else {}
    missing = [
        f"'{name}' ({', '.join(endpoint.headers)})"
        for name, endpoint in (logged or {}).items()
        if endpoint.headers and name not in given
    ]
    if missing:
        raise PrerequisiteError(
            f"The log records sentinel endpoints with headers, whose values it "
            f"does not keep: {', '.join(missing)}. Give each of these endpoints "
            "again, with its headers, in `sentinel_endpoints` "
            "(`--sentinel-endpoints`)."
        )
    return merge_sentinel_endpoints(
        {
            name: endpoint.model_dump(exclude={"headers"})
            for name, endpoint in (logged or {}).items()
        },
        given,
    )


def _check_merged_log_retry(eval_log: EvalLog) -> None:
    """Refuse a retry of a merged shard log whose selection a retry cannot express.

    A merged log leaves `config.sample_id` unset, so a retry runs the whole
    dataset. That is right only for a merge with no selection; an id or count
    selection would run samples outside it.
    """
    shards = eval_log.eval.shards
    if shards is not None and shards.selection != "none":
        form = "ids" if shards.selection == "ids" else "count"
        raise ValueError(
            f"Cannot retry {eval_log.location or 'the log'}: it was merged from "
            f"shards with a selection by sample {form}, which a retry cannot "
            "reproduce. Re-run the incomplete shards and merge them again."
        )


async def eval_retry_async(
    tasks: str | EvalLogInfo | EvalLog | list[str] | list[EvalLogInfo] | list[EvalLog],
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    log_dir: str | None = None,
    log_format: Literal["eval", "json"] | None = None,
    max_samples: int | None = None,
    max_tasks: int | None = None,
    max_subprocesses: int | None = None,
    max_sandboxes: int | None = None,
    sandbox_cleanup: bool | None = None,
    sandbox_prebuilt: bool | None = None,
    fail_on_error: bool | float | None = None,
    continue_on_fail: bool | None = None,
    retry_on_error: int | None = None,
    score_on_error: bool | None = None,
    debug_errors: bool | None = None,
    log_samples: bool | None = None,
    log_realtime: bool | None = None,
    log_images: bool | None = None,
    log_model_api: bool | None = None,
    log_refusals: bool | None = None,
    log_buffer: int | None = None,
    log_shared: bool | int | None = None,
    score: bool = True,
    score_display: bool | None = None,
    acp_server: bool | int | str | None = None,
    ctl_server: bool | str | None = None,
    scanner: "Scanners | None" = None,
    max_retries: int | None = None,
    timeout: int | None = None,
    attempt_timeout: int | None = None,
    stream_idle_timeout: int | None = None,
    max_connections: int | None = None,
    adaptive_connections: bool | int | AdaptiveConcurrency | None = None,
    checkpoint: CheckpointConfig | bool | None = None,
    incomplete_action: IncompleteAction = "retry",
    incomplete_max: int | float | None = None,
    model_cost_config: str | dict[str, ModelCost] | None = None,
    sentinel_proxy: SentinelProxy | None = None,
    extra_headers: dict[str, str] | None = None,
    model_args: dict[str, Any] | str = dict(),
    model_roles: ModelRoles | None = None,
    tamper_evident_store: str | None = None,
    sentinel_endpoints: SentinelEndpoints | None = None,
    max_transient_retries: int | None = None,
    *,
    log_convert: list[Literal["atif"] | EEEOptions] | None = None,
    log_convert_dir: str | None = None,
) -> list[EvalLog]:
    """Retry a previously failed evaluation task.

    Args:
        tasks: Log files for task(s) to retry.
        log_level: Level for logging to the console: "debug", "http", "sandbox",
          "info", "warning", "error", "critical", or "notset" (defaults to "warning")
        log_level_transcript: Level for logging to the log file (defaults to "info")
        log_dir: Output path for logging results (defaults to file log in ./logs directory).
        log_format: Format for writing log files (defaults to the format of the log being retried, inferred from its `.eval`/`.json` extension -- or the first such log when retrying multiple logs -- otherwise "eval", the native high-performance format).
        max_samples: Maximum number of samples to run in parallel within each task
           (default is max_connections)
        max_tasks: Maximum number of tasks to run in parallel (default is 1).
            A task cancelled before it starts (`inspect ctl task cancel` or
            `drain`) is started outside this limit and ends at once with an
            error log reporting the cancellation, so it never takes a slot.
        max_subprocesses: Maximum number of subprocesses to run in parallel (default is the number of processors available to the eval)
        max_sandboxes: Maximum number of sandboxes (per-provider) to run in parallel.
        sandbox_cleanup: Cleanup sandbox environments after task completes
           (defaults to True)
        sandbox_prebuilt: Treat sandbox images as prebuilt, skipping builds
           and failing at task startup when an image is missing
           (defaults to False)
        fail_on_error: `True` to fail on first sample error
           (default); `False` to never fail on sample errors; Value between 0 and 1
           to fail if a proportion of total samples fails. Value greater than 1 to fail
           eval if a count of samples fails.
        continue_on_fail: `True` to continue running and only fail at the end if the `fail_on_error` condition is met.
            `False` to fail eval immediately when the `fail_on_error` condition is met (default).
        retry_on_error: Number of times to retry samples if they encounter errors
           (by default, no retries occur).
        score_on_error: Score samples that error rather than failing the eval mid-run.
            Errors still count toward the `fail_on_error` threshold for marking the eval
            log as 'error'. Only takes effect after retries (if any) are exhausted.
        debug_errors: Raise task errors (rather than logging them)
           so they can be debugged (defaults to False).
        log_samples: Log detailed samples and scores (defaults to True)
        log_realtime: Log events in realtime (enables live viewing of samples in inspect view). Defaults to True.
        log_images: Retain inline image and other media bytes in the log file
           (defaults to the setting of the log being retried, or retained
           unless `False`; when `False`, inline bytes are replaced with a
           placeholder). Controls retention only, not media fetching: media
           referenced by path or URL in fixed task input is materialized for
           the model (and logged as bytes unless `False`), while unresolved
           references added at runtime stay as given.
        log_model_api: Log raw model api requests and responses. True logs all calls, False logs only errors, None (default) logs the first few calls per model plus errors.
        log_refusals: Log warnings for model refusals.
        log_buffer: Number of samples to buffer before writing log file.
           If not specified, an appropriate default for the format and filesystem is
           chosen (10 for most all cases, 100 for JSON logs on remote filesystems).
        log_shared: Indicate that the log directory is shared, which results in
            additional syncing of realtime log data for Inspect View.
        score: Score output (defaults to True)
        score_display: Show scoring metrics in realtime (defaults to True)
        ctl_server: Control-channel server for this eval process.
            `True` or `None` (default) binds the default AF_UNIX socket;
            `False` disables the control endpoint; `"keep"` additionally
            keeps the process running after the eval finishes so external
            clients can still query its state — exit via `inspect ctl process release`
            (or `POST /release`).
        acp_server: Override the original eval's ACP server transport on retry.
            `True` enables a default AF_UNIX socket; an integer binds a TCP
            loopback port; a string is taken as a custom UNIX socket path;
            `None` (default) replays whatever transport (or no transport) was
            persisted in the original log's `EvalConfig.acp_server`.
        scanner: Scanner(s) to apply to each sample's transcript after the sample
            completes. When provided, the existing scan dir from the original
            eval (keyed by its `eval_set_id` or `run_id`) is reused — same resume
            contract as `eval_set`: matching scanner config attaches, divergent
            config raises `PrerequisiteError`.
        max_retries: Maximum number of times to retry request.
        max_transient_retries: Maximum retries per request for transient failures, excluding rate limits.
        timeout: Request timeout (in seconds)
        attempt_timeout: Timeout (in seconds) for any given attempt (if exceeded, will abandon attempt and retry according to max_retries and max_transient_retries).
        stream_idle_timeout: Timeout (in seconds) on silence within a streaming response (if a streaming attempt delivers no chunk for this long, will abandon attempt and retry according to max_retries and max_transient_retries).
        max_connections: Maximum number of concurrent connections to Model API (default is per Model API)
        adaptive_connections: Adaptive concurrency for Model API connections. Defaults to enabled (resolves to `AdaptiveConcurrency()` defaults: min=10, start=20, max=100). Pass `False` to opt out, an integer `N` as shorthand for `AdaptiveConcurrency(max=N)`, or an `AdaptiveConcurrency` to fully customize bounds and tuning (cooldown_seconds, decrease_factor, scale_up_percent). An explicit `max_connections` or `batch=True` takes precedence and uses static concurrency.
        checkpoint: Checkpoint configuration for this retry, or `True` to enable checkpointing with the default trigger (every 500k tokens). Must match the config used on the original eval for resume detection to find the checkpoint files (the original `--checkpoint` is not recorded in the log file).
        incomplete_action: Disposition applied when recovering a crashed log
            before retrying, for samples that were in progress at crash.
            `"retry"` (default) re-runs them; `"error"` resolves them as
            operator terminations — if that leaves every expected sample
            final, the recovered log finalizes as `status="success"` and is
            returned without retrying (unless it has invalidated samples, which
            re-run). A finalized log lives at
            `<name>-recovered.eval` alongside the crashed log rather than in
            `log_dir`, so read its location from `EvalLog.location`.
        sentinel_proxy: Whether to look for a sentinel sidecar behind each model's proxy, as `eval()` takes it. Defaults to what the log records. Experimental: not yet a stable API; may change without notice.
        incomplete_max: Safety threshold for `incomplete_action="error"`
            (count if >= 1, or proportion of expected samples if strictly
            less than 1, so `1.0` means one sample, not 100%): when more
            than this many samples are in progress, fall back to the default
            recover-and-retry behavior. Has no effect (a warning is logged)
            with `incomplete_action="retry"`.
        model_cost_config: YAML or JSON file with model prices for cost tracking
            (or dictionary of model names to ModelCost instances).
        extra_headers: Values for request headers the log has redacted (logs
            don't record credentials). Other headers are not added or changed.
        model_args: Values for model args the log has redacted (a dictionary,
            or a path to a JSON or YAML config file). Other args are not
            added or changed.
        model_roles: Models whose headers and args give the values the log has
            redacted in the role of the same name. Nothing else about a role
            is changed. Not supported for a role with more than one model.
        tamper_evident_store: URL of the tamper-evident store (`s3://bucket/prefix`, or `http(s)://host:port/store` with a token in `INSPECT_TAMPER_EVIDENT_TOKEN`), as `eval()` takes it. The log doesn't record it, so a retry is told again. Experimental: not yet a stable API; may change without notice.
        sentinel_endpoints: Sentinel endpoints, as `eval()` takes them, whose headers give the values the log has redacted (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            An endpoint replaces the logged one of the same name whole, and one the log lacks is added. A logged endpoint with headers must be given again. Otherwise the logged endpoints are used, with each `${NAME}` read from the retry's environment.
        log_convert: Convert each task's log when the task ends with a `success`
            log, to each target: `"atif"` (Agent Trajectory Interchange Format)
            or `EEEOptions` (Every Eval Ever), as `convert_eval_logs()` does.
            Other logs, and conversion errors, give a warning.
        log_convert_dir: Directory to write `log_convert` output to (required
            with `log_convert`).

    Returns:
        List of EvalLog (one for each task)
    """
    # resolve into a list of eval logs
    if isinstance(tasks, EvalLogInfo):
        tasks = [tasks]
    elif isinstance(tasks, EvalLog):
        tasks = [tasks]
    elif isinstance(tasks, str):
        tasks = [tasks]
    retry_eval_logs = [
        (
            task
            if isinstance(task, EvalLog)
            else (
                await read_eval_log_async(task.name)
                if isinstance(task, EvalLogInfo)
                else await read_eval_log_async(task)
            )
        )
        for task in tasks
    ]
    for eval_log in retry_eval_logs:
        _check_merged_log_retry(eval_log)
        # everything the retry rebuilds from arguments saved in the log: when
        # it rebuilds something else from them, add it here
        redacted_servers = redacted_mcp_server_names(
            [
                eval_log.eval.task_args_passed,
                eval_log.eval.solver_args_passed,
                eval_log.eval.config.approval.model_dump()
                if eval_log.eval.config.approval
                else None,
                eval_log.eval.config.review.model_dump()
                if eval_log.eval.config.review
                else None,
                eval_log.eval.config.sentinel.model_dump()
                if eval_log.eval.config.sentinel
                else None,
            ]
        )
        if redacted_servers:
            names = ", ".join(dict.fromkeys(redacted_servers))
            raise PrerequisiteError(
                f"Log '{eval_log.location}' can't be retried: the credentials of "
                f"its MCP servers are redacted ({names}). Run the eval again with "
                "the servers' credentials, or use an eval set, which takes its "
                "configuration from the call instead of the log."
            )
    # opportunistically recover crashed logs before retrying
    from inspect_ai.log._recover import (
        RecoveryNotAvailable,
        RecoveryThresholdExceeded,
        recover_eval_log_async,
        resolve_incomplete_max,
    )

    incomplete_max = resolve_incomplete_max(incomplete_action, incomplete_max)
    recovered_files: dict[int, str] = {}
    finalized_indexes: set[int] = set()
    for i, eval_log in enumerate(retry_eval_logs):
        if eval_log.status == "started" and eval_log.location:
            try:
                try:
                    # the buffer stays as a safety net while resolved samples
                    # re-run; a finalized recovery is the final log, so sweep it
                    recovered = await recover_eval_log_async(
                        eval_log.location,
                        cleanup="finalized",
                        incomplete_action=incomplete_action,
                        incomplete_max=incomplete_max,
                        # the retry imports the task file and runs it next
                        trust_log=True,
                    )
                except RecoveryThresholdExceeded as ex:
                    log.warning(
                        f"Recovery for {eval_log.location} exceeded "
                        f"incomplete_max; falling back to recover-and-retry: {ex}"
                    )
                    recovered = await recover_eval_log_async(
                        eval_log.location, cleanup=False, trust_log=True
                    )
                retry_eval_logs[i] = recovered
                if recovered.status == "success" and not recovered.invalidated:
                    # recovery resolved every in-progress sample and finalized
                    # the log — there is nothing left to retry (and the
                    # recovered file is the final log, so don't clean it up).
                    # An invalidated sample still has to re-run.
                    finalized_indexes.add(i)
                elif recovered.location:
                    recovered_files[i] = recovered.location
            except RecoveryNotAvailable:
                pass  # no recovery data available — proceed with flushed samples
            except Exception as ex:
                log.warning(f"Recovery failed for {eval_log.location}: {ex}")

    # a task fed through its handle ran only the samples its creator sent
    for eval_log in retry_eval_logs:
        if eval_log.eval.dataset.name == HANDLE_DATASET_NAME:
            raise PrerequisiteError(
                f"Task '{eval_log.eval.task}' took its samples through its "
                "handle (samples_from_handle()), so it cannot be retried on "
                "its own; retry the task that added it."
            )

    # eval them in turn
    supplied_model_args = resolve_args(model_args)
    eval_logs = EvalLogs()
    for i, eval_log in enumerate(retry_eval_logs):
        # don't start another retry once the caller is cancelled (under trio
        # a Ctrl-C leaves the scope cancelled after the interrupted eval)
        await anyio.lowlevel.checkpoint_if_cancelled()
        if i in finalized_indexes:
            eval_logs.append(eval_log)
            continue
        # the task needs to be either filesystem or registry
        # based in order to do a retry (we don't have enough
        # context to reconstruct ephemeral Task instances)
        task: str | None
        task_id = eval_log.eval.task_id
        task_name = eval_log.eval.task_registry_name or eval_log.eval.task
        task_file = eval_log.eval.task_file
        if task_file:
            if not Path(task_file).exists():
                raise FileNotFoundError(f"Task file '{task_file}' not found")
            task = f"{task_file}@{task_name}"
        else:
            if registry_lookup("task", task_name) is None and not task_name.startswith(
                "hf/"
            ):
                # if this object is in a package then let the user know
                # that they need to register it to work with eval-retry
                package_name = registry_package_name(task_name)
                if package_name is not None:
                    raise FileNotFoundError(
                        f"Task '{task_name}' is located in package '{package_name}' but has not been registered so cannot be retried. See https://inspect.aisi.org.uk/tasks.html#packaging for additional details on registering tasks in packages."
                    )
                else:
                    raise FileNotFoundError(f"Task '{task_name}' not found.")
            task = task_name

        # see if there is solver spec in the eval log
        solver = (
            SolverSpec(
                eval_log.eval.solver,
                eval_log.eval.solver_args or {},
                eval_log.eval.solver_args_passed or {},
            )
            if eval_log.eval.solver
            else None
        )

        # resolve the model. Redacted credentials come only from the caller:
        # one the reloaded task sets itself (a header in its config, a role
        # model) is not used, because the log does not record whether a value
        # came from the task or from the caller of the eval, and the task's
        # could be sent in place of one the caller chose.
        model = get_model(
            model=eval_log.eval.model,
            config=_fill_headers(eval_log.eval.model_generate_config, extra_headers),
            base_url=eval_log.eval.model_base_url,
            **fill_redacted(eval_log.eval.model_args, supplied_model_args),
        )

        # resolve model roles
        retry_model_roles = model_roles_config_to_model_roles(
            _fill_model_roles(eval_log.eval.model_roles, model_roles)
        )

        # collect the rest of the params we need for the eval
        task_args = eval_log.eval.task_args_passed
        tags = eval_log.eval.tags
        metadata = eval_log.eval.metadata
        limit = eval_log.eval.config.limit
        # try to match log format of retried log
        if log_format is None and eval_log.location:
            ext = os.path.splitext(eval_log.location)[1]
            match ext:
                case ".eval":
                    log_format = "eval"
                case ".json":
                    log_format = "json"
        sample_id = _requalify_sample_ids(
            eval_log.eval.task, eval_log.eval.config.sample_id
        )
        sample_shuffle = eval_log.eval.config.sample_shuffle
        epochs = (
            Epochs(eval_log.eval.config.epochs, eval_log.eval.config.epochs_reducer)
            if eval_log.eval.config.epochs
            else None
        )
        approval = eval_log.eval.config.approval
        review = eval_log.eval.config.review
        sentinel = eval_log.eval.config.sentinel
        retry_sentinel_endpoints = _retry_sentinel_endpoints(
            eval_log.eval.sentinel_endpoints, sentinel_endpoints
        )
        retry_sentinel_proxy = (
            sentinel_proxy
            if sentinel_proxy is not None
            else eval_log.eval.config.sentinel_proxy
        )
        notification: bool | str | None = eval_log.eval.config.notification
        message_limit = eval_log.eval.config.message_limit
        config_token_limit = eval_log.eval.config.token_limit
        config_token_limit_type = eval_log.eval.config.token_limit_type
        token_limit: int | TokenLimit | None = (
            TokenLimit(tokens=config_token_limit, type=config_token_limit_type)
            if config_token_limit is not None
            and config_token_limit_type is not None
            and config_token_limit_type != "all"
            else config_token_limit
        )
        turn_limit = eval_log.eval.config.turn_limit
        time_limit = eval_log.eval.config.time_limit
        working_limit = eval_log.eval.config.working_limit
        cost_limit = eval_log.eval.config.cost_limit
        max_dataset_memory = eval_log.eval.config.max_dataset_memory
        # per log: one run's tasks can record different values
        retry_max_samples = max_samples or eval_log.eval.config.max_samples
        max_tasks = max_tasks or eval_log.eval.config.max_tasks
        max_subprocesses = max_subprocesses or eval_log.eval.config.max_subprocesses
        max_sandboxes = max_sandboxes or eval_log.eval.config.max_sandboxes
        sandbox_cleanup = (
            sandbox_cleanup
            if sandbox_cleanup is not None
            else eval_log.eval.config.sandbox_cleanup
        )
        sandbox_prebuilt = (
            sandbox_prebuilt
            if sandbox_prebuilt is not None
            else eval_log.eval.config.sandbox_prebuilt
        )
        fail_on_error = (
            fail_on_error
            if fail_on_error is not None
            else eval_log.eval.config.fail_on_error
        )
        continue_on_fail = (
            continue_on_fail
            if continue_on_fail is not None
            else eval_log.eval.config.continue_on_fail
        )
        retry_on_error = (
            retry_on_error
            if retry_on_error is not None
            else eval_log.eval.config.retry_on_error
        )
        score_on_error = (
            score_on_error
            if score_on_error is not None
            else eval_log.eval.config.score_on_error
        )
        log_samples = (
            log_samples if log_samples is not None else eval_log.eval.config.log_samples
        )
        log_realtime = (
            log_realtime
            if log_realtime is not None
            else eval_log.eval.config.log_realtime
        )
        log_images = (
            log_images if log_images is not None else eval_log.eval.config.log_images
        )
        # resolve log_model_api from env var if not explicitly set
        if log_model_api is None:
            log_model_api_env = os.environ.get("INSPECT_EVAL_LOG_MODEL_API")
            if log_model_api_env is not None:
                log_model_api = log_model_api_env.lower() in ("true", "1", "yes")
        log_model_api = (
            log_model_api
            if log_model_api is not None
            else eval_log.eval.config.log_model_api
        )
        # resolve log_refusals from env var if not explicitly set
        if log_refusals is None:
            log_refusals_env = os.environ.get("INSPECT_EVAL_LOG_REFUSALS")
            if log_refusals_env is not None:
                log_refusals = log_refusals_env.lower() in ("true", "1", "yes")
        log_buffer = (
            log_buffer if log_buffer is not None else eval_log.eval.config.log_buffer
        )
        log_shared = (
            log_shared if log_shared is not None else eval_log.eval.config.log_shared
        )
        score_display = (
            score_display
            if score_display is not None
            else eval_log.eval.config.score_display
        )
        # ACP server: explicit retry-time value wins; otherwise replay
        # whatever transport the original eval used.
        acp_server = (
            acp_server if acp_server is not None else eval_log.eval.config.acp_server
        )

        config = _fill_headers(eval_log.plan.config, extra_headers)
        config.max_retries = (
            max_retries if max_retries is not None else config.max_retries
        )
        if max_transient_retries is not None:
            config.max_transient_retries = max_transient_retries
        config.timeout = timeout or config.timeout
        config.attempt_timeout = attempt_timeout or config.attempt_timeout
        config.stream_idle_timeout = stream_idle_timeout or config.stream_idle_timeout
        config.max_connections = max_connections or config.max_connections
        if adaptive_connections is not None:
            config.adaptive_connections = adaptive_connections

        # model_usage / role_usage are rolled forward per-task inside task_run
        # via PreviousTask.log.stats -> ResolvedTask.initial_*_usage; nothing
        # to seed here.

        # When the user passes scanners on retry, reuse the prior log's
        # scan_id so the existing scan dir is attached to (rather than a
        # fresh one being created from the new run_id). scan_init's
        # _verify_scanner_config_unchanged then enforces the same resume
        # contract eval_set uses — matching config attaches, divergent
        # config raises before any samples run.
        retry_scan_id = (
            (eval_log.eval.eval_set_id or eval_log.eval.run_id)
            if scanner is not None
            else None
        )

        # run the eval
        retried_logs = await eval_async(
            tasks=PreviousTask(
                id=task_id,
                task=task,
                task_args=task_args,
                model=None,
                model_roles=None,
                sandbox=resolve_task_file_sandbox(
                    eval_log.eval.task_file, eval_log.eval.sandbox
                ),
                log=eval_log,
                log_info=None,
            ),
            model=model,
            model_roles=retry_model_roles,
            task_args=task_args,
            sandbox=eval_log.eval.sandbox,
            sandbox_cleanup=sandbox_cleanup,
            sandbox_prebuilt=sandbox_prebuilt,
            solver=solver,
            scanner=scanner,
            scan_id=retry_scan_id,
            tags=tags,
            metadata=metadata,
            approval=approval,
            review=review,
            sentinel=sentinel,
            sentinel_proxy=retry_sentinel_proxy,
            tamper_evident_store=tamper_evident_store,
            sentinel_endpoints=retry_sentinel_endpoints,
            notification=notification,
            log_level=log_level,
            log_level_transcript=log_level_transcript,
            log_dir=log_dir,
            log_format=log_format,
            limit=limit,
            sample_id=sample_id,
            sample_shuffle=sample_shuffle,
            epochs=epochs,
            fail_on_error=fail_on_error,
            continue_on_fail=continue_on_fail,
            retry_on_error=retry_on_error,
            score_on_error=score_on_error,
            debug_errors=debug_errors,
            message_limit=message_limit,
            token_limit=token_limit,
            turn_limit=turn_limit,
            time_limit=time_limit,
            working_limit=working_limit,
            cost_limit=cost_limit,
            model_cost_config=model_cost_config,
            max_samples=retry_max_samples,
            max_dataset_memory=max_dataset_memory,
            max_tasks=max_tasks,
            max_subprocesses=max_subprocesses,
            max_sandboxes=max_sandboxes,
            log_samples=log_samples,
            log_realtime=log_realtime,
            log_images=log_images,
            log_model_api=log_model_api,
            log_refusals=log_refusals,
            log_buffer=log_buffer,
            log_shared=log_shared,
            log_convert=log_convert,
            log_convert_dir=log_convert_dir,
            score=score,
            score_display=score_display,
            checkpoint=checkpoint,
            acp_server=acp_server,
            ctl_server=ctl_server,
            **dict(config),
        )

        # a run-level cancellation (ctrl+c) can end the retry before it writes
        # a log: stop retrying rather than indexing an empty result
        if not retried_logs:
            eval_logs.run_cancelled = True
            break
        retried_log = retried_logs[0]

        # add it to our results
        eval_logs.append(retried_log)

        # don't start another retry once this one was cancelled by the run
        if evals_cancelled(retried_logs):
            eval_logs.run_cancelled = True
            break

    # Clean up recovered files only for retries that succeeded. On failure,
    # the recovered file serves as a safety net with samples that would
    # otherwise be lost.
    for idx, recovered_file in recovered_files.items():
        if idx >= len(eval_logs):
            # the retry loop stopped before this log (run cancelled)
            continue
        if eval_logs[idx].status == "success":
            try:
                filesystem(recovered_file).rm(recovered_file)
            except Exception:
                pass

    return eval_logs


def eval_init(
    model: str | Model | list[str] | list[Model] | None | NotGiven = NOT_GIVEN,
    model_base_url: str | None = None,
    model_args: dict[str, Any] | str = dict(),
    max_subprocesses: int | None = None,
    log_level: str | None = None,
    log_level_transcript: str | None = None,
    log_refusals: bool | None = None,
    task_group: TaskGroup | None = None,
    **kwargs: Unpack[GenerateConfigArgs],
) -> list[Model]:
    # init eval context
    init_eval_context(
        log_level, log_level_transcript, log_refusals, max_subprocesses, task_group
    )

    # resolve model and task args
    model_args = resolve_args(model_args)

    # resolve model args from environment if not specified
    if len(model_args) == 0:
        env_model_args = os.environ.get("INSPECT_EVAL_MODEL_ARGS", None)
        if env_model_args:
            args = [arg.strip() for arg in env_model_args.split(" ")]
            model_args = parse_cli_args(args)

    # resolve and return models
    generate_config = GenerateConfig(**kwargs)
    models = resolve_models(model, model_base_url, model_args, generate_config)
    return models


def eval_resolve_tasks(
    tasks: Tasks,
    task_args: dict[str, Any] | str,
    models: list[Model],
    model_roles: ModelRoles | None,
    config: GenerateConfig,
    approval: str | list[ApprovalPolicy] | ApprovalPolicyConfig | None,
    sandbox: SandboxEnvironmentType | None,
    sample_shuffle: bool | int | None,
    eval_checkpoint: CheckpointConfig | None = None,
    notification: bool | str | None = None,
    task_source: TaskSource | None = None,
    input_media_policy: InputMediaPolicy = "inline_only",
    review: str | list[ReviewPolicy] | ReviewPolicyConfig | None = None,
) -> tuple[list[ResolvedTask], list[ApprovalPolicy] | None, list[ReviewPolicy] | None]:
    # resolve model roles and initialize them in the eval context -- this
    # will enable tasks that reference model roles in their initialization
    # to pickup these mappings
    resolved_model_roles = resolve_model_roles(model_roles)
    init_model_roles(resolved_model_roles or {})

    task_args = resolve_args(task_args)
    # To support inspect-flow using this method directly, make sure not to create the display if it does not already exist.
    active_display = active_task_display()
    with active_display.suspend_task_app() if active_display else nullcontext():
        resolved_tasks: list[ResolvedTask] = []
        # A TaskSource's seed comes from initial_tasks() rather than `tasks`;
        # produce it once, here, so it runs inside the same initialized
        # model/role context as normal task creation (a seed that calls
        # get_model() then behaves like a @task factory resolved here). The
        # same seed tasks are then fanned out across all models below.
        seed: list[Task] | None = None
        for i, m in enumerate(models):
            init_active_model(m, config)
            if task_source is not None:
                if seed is None:
                    with attempt_scope(None):
                        seed = task_source.initial_tasks()
                batch: Tasks = seed
            else:
                batch = tasks
            resolved_tasks.extend(
                resolve_tasks(
                    batch,
                    task_args,
                    m,
                    resolved_model_roles,
                    sandbox,
                    sample_shuffle,
                    eval_checkpoint,
                    # warn once (not per model) if args can't be applied. A
                    # TaskSource already consumed task_args to build its seed
                    # (resolve_task_source), so don't warn for that path.
                    warn_unconsumed_task_args=(i == 0 and task_source is None),
                    input_media_policy=input_media_policy,
                )
            )

    for resolved_task in resolved_tasks:
        if is_fed(resolved_task.task):
            raise PrerequisiteError(
                f"Task '{resolved_task.task.name}' takes its samples through its "
                "handle (samples_from_handle()), so it cannot be run or retried "
                "on its own; run or retry the task that adds it."
            )

    if isinstance(approval, str | ApprovalPolicyConfig):
        approval = approval_policies_from_config(approval)
    init_tool_approval(approval)
    if isinstance(review, str | ReviewPolicyConfig):
        review = review_policies_from_config(review)
    init_tool_review(review)

    # install Apprise notification target for the eval scope
    init_apprise(build_apprise(notification))

    # return tasks, approval, and review
    return resolved_tasks, approval, review


def _init_full_display_without_task_app() -> None:
    """Use "rich" in place of "full" when no textual task app is running.

    The full (textual) display needs the task app that eval() runs. An
    eval_async() or eval_retry_async() called outside eval() has none, so it
    uses "rich". If that change is refused because other Rich output uses a
    textual display, raises PrerequisiteError rather than run without the app.
    """
    from inspect_ai._display.core.active import active_display, display
    from inspect_ai._display.textual.display import TextualDisplay

    if not display_type_initialized() or display_type() != "full":
        return

    # "full" uses the textual display only on a terminal; its app stays on
    # the display after eval() returns, so check that it is running
    active = display()
    if not isinstance(active, TextualDisplay):
        return
    app = getattr(active, "app", None)
    if app is not None and app.is_running:
        return

    if init_display_type("rich") == "full" and isinstance(
        active_display(), TextualDisplay
    ):
        raise PrerequisiteError(
            "eval_async() can't use the 'full' display outside eval(), and "
            "can't change to the 'rich' display while other Rich output is "
            "open. Set INSPECT_DISPLAY to 'rich' or 'plain', or call "
            "eval_async() after that output closes."
        )


def init_eval_display(
    display: DisplayType | None,
    trace: bool | None,
    max_tasks: int | None,
    max_samples: int | None,
    model: Any = None,
    run_samples: bool = True,
) -> tuple[int | None, int | None]:
    # propagate any trace value to display_type
    if trace:
        warn_once(
            log,
            "WARNING: The --trace flag is deprecated (use --display=conversation instead)",
        )
        display = "conversation"

    # apply default and init
    if not run_samples:
        display = "none"
    if display is None:
        # the project .env can set INSPECT_DISPLAY
        from inspect_ai._util.dotenv import init_dotenv

        init_dotenv()
    init_call_display_type(display)

    # adapt task/samples as required if we are in conversation mode
    if display_type() == "conversation":
        # single task at a time
        if max_tasks is not None:
            max_tasks = 1

        # single sample at a time
        max_samples = 1

        # multiple models not allowed in trace mode
        if isinstance(model, list) and len(model) > 1:
            raise PrerequisiteError(
                "Conversation mode cannot be used when evaluating multiple models."
            )

    return max_tasks, max_samples


def evals_cancelled(logs: list[EvalLog]) -> bool:
    """Whether the run was interrupted, including before a log was started."""
    return (isinstance(logs, EvalLogs) and logs.run_cancelled) or any(
        log.status == "cancelled" for log in logs
    )


# A list of eval logs is returned from eval(). We've already displayed
# all of the output we need to to though, so we make the return
# value 'invisible'
class EvalLogs(list[EvalLog]):
    run_cancelled: bool = False
    """Run-level cancellation is independent of individual task outcomes."""

    def _ipython_display_(self) -> None:
        pass

    def __repr__(self) -> str:
        return ""

    def __str__(self) -> str:
        return list.__repr__(self)
