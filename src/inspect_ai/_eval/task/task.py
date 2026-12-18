from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from logging import getLogger
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Mapping,
    NamedTuple,
    Sequence,
    cast,
    overload,
)

from inspect_ai.util._early_stopping import EarlyStopping

if TYPE_CHECKING:
    from inspect_ai.scorer._scorers import NamedScorers, Scorers
    from inspect_ai.util._checkpoint.config import (
        OnCheckpointCallback,
        OnResumeCallback,
    )

from pydantic import BaseModel
from typing_extensions import TypedDict, Unpack

from inspect_ai._sentinel._config import (
    SentinelEndpoints,
    SentinelSpec,
    resolve_sentinel_endpoints,
    resolve_sentinel_spec,
)
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.json import json_equal, jsonable_python
from inspect_ai._util.logger import warn_once
from inspect_ai._util.notgiven import NOT_GIVEN, NotGiven
from inspect_ai._util.registry import (
    RegistryInfo,
    is_registry_object,
    registry_info,
    registry_params,
    registry_unqualified_name,
    set_registry_info,
)
from inspect_ai.agent._agent import Agent, is_agent
from inspect_ai.agent._as_solver import as_solver
from inspect_ai.approval._policy import (
    ApprovalPolicy,
    ApprovalPolicyConfig,
    approval_policies_from_config,
)
from inspect_ai.dataset import Dataset, MemoryDataset, Sample
from inspect_ai.log import EvalLog, EvalLogInfo, HeadlineMetric
from inspect_ai.log._log import EvalScorer
from inspect_ai.model import GenerateConfig
from inspect_ai.model._model import Model, ModelRoles
from inspect_ai.model._util import resolve_model, resolve_model_roles
from inspect_ai.review._policy import (
    ReviewPolicy,
    ReviewPolicyConfig,
    review_policies_from_config,
)
from inspect_ai.scorer import Metric, Scorer
from inspect_ai.scorer._reducer import ScoreReducers, create_reducers
from inspect_ai.scorer._scorer import unique_scorer_name
from inspect_ai.solver import Plan, Solver, generate
from inspect_ai.solver._chain import chain, is_solver_sequence
from inspect_ai.solver._task_state import TaskState
from inspect_ai.util._checkpoint.config import CheckpointConfig, normalize_checkpoint
from inspect_ai.util._limit import TokenLimit, token_limit_fields
from inspect_ai.util._sandbox.environment import (
    SandboxEnvironmentSpec,
    SandboxEnvironmentType,
    resolve_sandbox_environment,
)
from inspect_ai.viewer import ViewerConfig

from .epochs import Epochs
from .sample_source import HANDLE_DATASET_NAME, HandleChannel, SampleSource

logger = getLogger(__name__)


class TaskDeprecatedArgs(TypedDict, total=False):
    plan: Plan | Solver | Sequence[Solver]
    tool_environment: str | SandboxEnvironmentSpec | None
    epochs_reducer: ScoreReducers | None
    max_messages: int | None


class Task:
    r"""Evaluation task.

    Tasks are the basis for defining and running evaluations.
    """

    def __init__(
        self,
        dataset: Dataset | Sequence[Sample] | SampleSource | None = None,
        setup: Solver | Sequence[Solver] | None = None,
        solver: Solver | Agent | Sequence[Solver] = generate(),
        cleanup: Callable[[TaskState], Awaitable[None]] | None = None,
        scorer: "NamedScorers" | None = None,
        metrics: list[Metric | dict[str, list[Metric]]]
        | dict[str, list[Metric]]
        | None = None,
        model: str | Model | None = None,
        config: GenerateConfig = GenerateConfig(),
        model_roles: ModelRoles | None = None,
        sandbox: SandboxEnvironmentType | None = None,
        checkpoint: CheckpointConfig | bool | None = None,
        on_checkpoint: OnCheckpointCallback | None = None,
        on_resume: OnResumeCallback | None = None,
        approval: str | ApprovalPolicyConfig | list[ApprovalPolicy] | None = None,
        review: str | ReviewPolicyConfig | list[ReviewPolicy] | None = None,
        epochs: int | Epochs | None = None,
        fail_on_error: bool | float | None = None,
        continue_on_fail: bool | None = None,
        score_on_error: bool | None = None,
        message_limit: int | None = None,
        token_limit: int | str | TokenLimit | None = None,
        turn_limit: int | None = None,
        time_limit: int | None = None,
        working_limit: int | None = None,
        cost_limit: float | None = None,
        early_stopping: "EarlyStopping" | None = None,
        display_name: str | None = None,
        name: str | None = None,
        version: int | str = 0,
        metadata: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        viewer: ViewerConfig | None = None,
        headline_metric: HeadlineMetric | str | None = None,
        sentinel: SentinelSpec | None = None,
        *,
        description: str | None = None,
        max_samples: int | None = None,
        sentinel_endpoints: SentinelEndpoints | None = None,
        **kwargs: Unpack[TaskDeprecatedArgs],
    ) -> None:
        """Create a task.

        Args:
            dataset: Dataset to evaluate, or a `SampleSource` that generates
                samples dynamically while the task runs.
            setup: Setup step (always run even when the main `solver` is replaced).
            solver: Solver or list of solvers. Defaults to generate(), a normal call to the model.
            cleanup: Optional cleanup function for task. Called after
                all solvers and scorers have run for each sample (including if an
                exception occurs during the run). Not called for an attempt that
                fails during setup (see https://inspect.aisi.org.uk/handling-errors.html).
            scorer: Scorer used to evaluate model output: a scorer, a list of
                scorers, or a dict of scorers keyed by score name. Scores are
                named for their dict key, or for their scorer when no dict is
                passed.
            metrics: Alternative metrics (overrides the metrics provided by the specified scorer).
            model: Default model for task (Optional, defaults to eval model).
            config: Model generation config for default model (does not apply to model roles)
            model_roles: Named roles for use in `get_model()` (a role can also map to a list of models).
            sandbox: Sandbox environment type (or optionally a str or tuple with a shorthand spec)
            checkpoint: Checkpoint configuration for this task. `True` (or a
                `CheckpointConfig`) enables checkpointing with the default
                trigger (every 500k tokens) unless overridden; `None` (default)
                inherits from the eval/CLI level; `False` vetoes checkpointing
                for this task, overriding an eval-set/CLI `--checkpoint` enable.
                When enabled, an eval-level `checkpoint` overrides this task's
                config, which overrides any sample-level `checkpoint`.
            on_checkpoint: Callback invoked before each checkpoint snapshot is
                taken, so state it flushes to the sandbox/store is captured by
                that checkpoint. May fire many times (including the final
                checkpoint on clean completion); must be idempotent.
            on_resume: Callback invoked after a sample is restored on resume,
                before the agent resumes. Receives the TaskState and the resume
                ``attempt`` ('resume', or 'resume_for_scoring' when the agent will
                not run: it had finished, or the restored usage already exceeds
                a limit). At call time ``state.store``, the transcript, and the
                sandbox are restored,
                but ``state.messages``/``state.output`` are NOT yet restored
                (the agent restores those itself) — use ``state.store``/sandbox,
                not ``state.messages``. May return a ``ResumeReport`` (or a
                ``str`` shorthand, or ``None``) surfaced to the agent via
                ``checkpointer().restored``.
            approval: Tool use approval policies.
                Either a path to an approval policy config file, an ApprovalPolicyConfig, or a list of approval policies. Defaults to no approval policy.
            review: Tool result review policies.
                Either a path to a review policy config file, a ReviewPolicyConfig, or a list of review policies. Defaults to no review policy.
            epochs: Epochs to repeat samples for and optional score
                reducer function(s) used to combine sample scores (defaults to "mean")
            fail_on_error: `True` to fail on first sample error
                (default); `False` to never fail on sample errors; Value between 0 and 1
                to fail if a proportion of total samples fails. Value greater than 1 to fail
                eval if a count of samples fails.
            continue_on_fail: `True` to continue running and only fail at the end if the `fail_on_error` condition is met.
                `False` to fail eval immediately when the `fail_on_error` condition is met (default).
            score_on_error: `True` to score samples that error rather than failing the eval mid-run.
                Errors still count toward the `fail_on_error` threshold for marking the eval log
                as 'error'. Only takes effect after retries (if any) are exhausted.
            message_limit: Limit on total messages used for each sample.
            token_limit: Limit on tokens used for each sample. An `int` (or a
                `TokenLimit` with type "all") limits total tokens; a `TokenLimit`
                with a `type` limits by output tokens or an arithmetic formula over `input`/`output`. Also accepts strings like "500k", "1m", "output:1m", or "(input*0.1)+output:1m".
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
            early_stopping: Early stopping callbacks.
            name: Task name. If not specified is automatically
                determined based on the registered name of the task.
            display_name: Task display name (e.g. for plotting). If not specified then defaults to the registered task name.
            description: Short statement of what the task asks of the agent
                (recorded in the eval log).
            max_samples: Maximum number of this task's samples to run in
                parallel. A `max_samples` passed to `eval()`, `eval_set()` or
                the CLI overrides it. If neither is set, the default comes
                from the model's connection limit.
            version: Version of task (to distinguish evolutions
                of the task spec or breaking changes to it)
            metadata:  Additional metadata to associate with the task.
            tags: Tags to associate with the task.
            viewer: Log viewer configuration for this task (how the log's
                samples, scores and scanner results are displayed, and whether
                its content is trusted to render richly).
            headline_metric: Which score/metric best summarises this task (e.g.
                for a leaderboard or log listing). A `str` names the scorer, as
                `"<scorer>"` or `"<scorer>.<score>"` to address one value of a
                scorer returning a dict of scores. Pass a `HeadlineMetric` to
                also name the `metric` or `reducer`. Unset fields resolve by
                convention, so `HeadlineMetric(metric="accuracy")` takes that
                metric from the first score reporting it; the default is the
                first metric of the first score.
            sentinel: Monitors and protocols that watch the agent's steps (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
                A protocol, a list or mapping of monitors and protocols with at least one protocol, a config file path or registered protocol name, or a parsed configuration. Monitors alone are an error: wrap them in `observe_only()` to record without acting. Defaults to no sentinel.
            sentinel_endpoints: Named HTTP endpoints the sentinel's monitors may call with `context.host.fetch()` (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
                A YAML or JSON file's path, or a mapping of names to a URL, an `inspect_sentinel.SentinelEndpoint` or a dictionary of an endpoint's fields. The eval's endpoints are merged over the task's by name. Write a credential as `${NAME}`, which is read from the environment. Defaults to no endpoints.
            **kwargs: Deprecated arguments.
        """
        # handle deprecated args
        for arg, value in kwargs.items():
            newarg = ""
            if arg == "tool_environment":
                newarg = "sandbox"
                sandbox = cast(str | SandboxEnvironmentSpec | None, value)
            elif arg == "epochs_reducer":
                newarg = "epochs"
                if isinstance(epochs, int):
                    epochs = Epochs(
                        epochs, create_reducers(cast(ScoreReducers | None, value))
                    )
            elif arg == "plan":
                # no deprecation warning (yet) as it would affect 100% of evals in the wild
                solver = cast(Solver, value)
            elif arg == "max_messages":
                # no deprecation warning (yet) as many tasks set this
                message_limit = int(cast(int, value))
            if newarg:
                warn_once(
                    logger,
                    f"DEPRECATED: the '{arg}' parameter is deprecated (please use the '{newarg}' parameter instead)",
                )

        resolved_dataset = resolve_dataset_or_source(dataset)
        self.dataset = resolved_dataset.dataset
        self.sample_source = resolved_dataset.sample_source
        self.setup = setup
        self.solver = resolve_solver(solver)
        self.cleanup = cleanup
        self.on_checkpoint = on_checkpoint
        self.on_resume = on_resume
        named_scorers = resolve_named_scorers(scorer)
        self._scorer: list[Scorer] | None = resolve_scorer_metrics(
            named_scorers.scorers, metrics
        )
        self._score_names: list[str] | None = named_scorers.score_names
        self._score_names_scorers = _named_scorers(self._scorer, self._score_names)
        self.metrics = metrics
        self.model = resolve_model(model)
        self.config = config
        self.model_roles = resolve_model_roles(model_roles)
        self.sandbox = resolve_sandbox_environment(sandbox)
        self.checkpoint = normalize_checkpoint(checkpoint)
        self.approval = resolve_approval(approval)
        self.review = resolve_review(review)
        self.sentinel = (
            resolve_sentinel_spec(sentinel) if sentinel is not None else None
        )
        self.sentinel_endpoints = (
            resolve_sentinel_endpoints(sentinel_endpoints)
            if sentinel_endpoints is not None
            else None
        )
        epochs = resolve_epochs(epochs)
        self.epochs = epochs.epochs if epochs else None
        self.epochs_reducer = epochs.reducer if epochs else None
        self.fail_on_error = fail_on_error
        self.continue_on_fail = continue_on_fail
        self.score_on_error = score_on_error
        self.message_limit = message_limit
        self.token_limit, self.token_limit_type = token_limit_fields(token_limit)
        self.turn_limit = turn_limit
        self.time_limit = time_limit
        self.working_limit = working_limit
        self.cost_limit = cost_limit
        self.early_stopping = early_stopping
        self.max_samples = validate_max_samples(max_samples)
        self.version = version
        self._display_name = display_name
        self._name = name
        self.description = description
        self.metadata = metadata
        self.tags = tags
        self.viewer = viewer
        self.headline_metric = resolve_headline_metric_spec(headline_metric)

    @property
    def scorer(self) -> list[Scorer] | None:
        """Scorers for the task, as a list whether passed as a list or a dict.

        The list doesn't carry score names. Assign a dict of scorers to name the
        scores; assigning a scorer or a list of scorers names them for their scorers.
        """
        return self._scorer

    @scorer.setter
    def scorer(self, scorer: "NamedScorers" | None) -> None:
        # A dict names the scores, as in the constructor. Anything else clears
        # the names: they are positional, so they can't describe another list.
        named_scorers = resolve_named_scorers(scorer)
        self._scorer = named_scorers.scorers
        self._score_names = named_scorers.score_names
        self._score_names_scorers = _named_scorers(self._scorer, self._score_names)

    @property
    def name(self) -> str:
        if self._name is not None:
            return self._name
        elif is_registry_object(self):
            return registry_info(self).name
        else:
            return "task"

    @property
    def registry_name(self) -> str | None:
        if is_registry_object(self):
            return registry_info(self).name
        else:
            return None

    @property
    def display_name(self) -> str:
        if self._display_name is not None:
            return self._display_name
        elif self._name is not None:
            return self._name
        elif is_registry_object(self):
            return registry_unqualified_name(self)
        else:
            return "task"

    @property
    def attribs(self) -> dict[str, Any]:
        if is_registry_object(self):
            return cast(dict[str, Any], registry_info(self).metadata.get("attribs", {}))
        else:
            return dict()


def task_with(
    task: Task,
    *,
    dataset: Dataset | Sequence[Sample] | SampleSource | None | NotGiven = NOT_GIVEN,
    setup: Solver | Sequence[Solver] | None | NotGiven = NOT_GIVEN,
    solver: Solver | Agent | Sequence[Solver] | NotGiven = NOT_GIVEN,
    cleanup: Callable[[TaskState], Awaitable[None]] | None | NotGiven = NOT_GIVEN,
    scorer: "NamedScorers" | None | NotGiven = NOT_GIVEN,
    metrics: list[Metric | dict[str, list[Metric]]]
    | dict[str, list[Metric]]
    | None
    | NotGiven = NOT_GIVEN,
    model: str | Model | NotGiven = NOT_GIVEN,
    config: GenerateConfig | NotGiven = NOT_GIVEN,
    model_roles: ModelRoles | NotGiven = NOT_GIVEN,
    sandbox: SandboxEnvironmentType | None | NotGiven = NOT_GIVEN,
    checkpoint: CheckpointConfig | bool | None | NotGiven = NOT_GIVEN,
    on_checkpoint: OnCheckpointCallback | None | NotGiven = NOT_GIVEN,
    on_resume: OnResumeCallback | None | NotGiven = NOT_GIVEN,
    approval: str
    | ApprovalPolicyConfig
    | list[ApprovalPolicy]
    | None
    | NotGiven = NOT_GIVEN,
    review: str | ReviewPolicyConfig | list[ReviewPolicy] | None | NotGiven = NOT_GIVEN,
    sentinel: SentinelSpec | None | NotGiven = NOT_GIVEN,
    sentinel_endpoints: SentinelEndpoints | None | NotGiven = NOT_GIVEN,
    epochs: int | Epochs | None | NotGiven = NOT_GIVEN,
    fail_on_error: bool | float | None | NotGiven = NOT_GIVEN,
    continue_on_fail: bool | None | NotGiven = NOT_GIVEN,
    score_on_error: bool | None | NotGiven = NOT_GIVEN,
    message_limit: int | None | NotGiven = NOT_GIVEN,
    token_limit: int | str | TokenLimit | None | NotGiven = NOT_GIVEN,
    turn_limit: int | None | NotGiven = NOT_GIVEN,
    time_limit: int | None | NotGiven = NOT_GIVEN,
    working_limit: int | None | NotGiven = NOT_GIVEN,
    cost_limit: float | None | NotGiven = NOT_GIVEN,
    early_stopping: EarlyStopping | None | NotGiven = NOT_GIVEN,
    max_samples: int | None | NotGiven = NOT_GIVEN,
    name: str | None | NotGiven = NOT_GIVEN,
    description: str | None | NotGiven = NOT_GIVEN,
    version: int | str | NotGiven = NOT_GIVEN,
    metadata: dict[str, Any] | None | NotGiven = NOT_GIVEN,
    tags: list[str] | None | NotGiven = NOT_GIVEN,
    viewer: ViewerConfig | None | NotGiven = NOT_GIVEN,
    headline_metric: HeadlineMetric | str | None | NotGiven = NOT_GIVEN,
) -> Task:
    """Task adapted with alternate values for one or more options.

    This function modifies the passed task in place and returns it.
    If you want to create multiple variations of a single task using
    `task_with()` you should create the underlying task multiple times.

    Args:
        task: Task to adapt
        dataset: Dataset to evaluate, or a `SampleSource` that generates
            samples dynamically while the task runs.
        setup: Setup step (always run even when the main `solver` is replaced).
        solver: Solver or list of solvers. Defaults to generate(), a normal call to the model.
        cleanup: Optional cleanup function for task. Called after
            all solvers and scorers have run for each sample (including if an
            exception occurs during the run). Not called for an attempt that
            fails during setup (see https://inspect.aisi.org.uk/handling-errors.html).
        scorer: Scorer used to evaluate model output: a scorer, a list of
            scorers, or a dict of scorers keyed by score name. Scores are
            named for their dict key, or for their scorer when no dict is
            passed.
        metrics: Alternative metrics (overrides the metrics provided by the specified scorer).
        model: Default model for task (Optional, defaults to eval model).
        config: Model generation config for default model (does not apply to model roles)
        model_roles: Named roles for use in `get_model()` (a role can also map to a list of models).
        sandbox: Sandbox environment type (or optionally a str or tuple with a shorthand spec)
        checkpoint: Checkpoint configuration for this task. `True` (or a
            `CheckpointConfig`) enables checkpointing with the default
            trigger (every 500k tokens) unless overridden; `None` (default)
            inherits from the eval/CLI level; `False` vetoes checkpointing
            for this task, overriding an eval-set/CLI `--checkpoint` enable.
            When enabled, an eval-level `checkpoint` overrides this task's
            config, which overrides any sample-level `checkpoint`.
        on_checkpoint: Callback invoked before each checkpoint snapshot is
            taken, so state it flushes to the sandbox/store is captured by
            that checkpoint. May fire many times (including the final
            checkpoint on clean completion); must be idempotent.
        on_resume: Callback invoked after a sample is restored on resume,
            before the agent resumes. Receives the TaskState and the resume
            ``attempt`` ('resume', or 'resume_for_scoring' when the agent will
            not run: it had finished, or the restored usage already exceeds
            a limit). At call time ``state.store``, the transcript, and the
            sandbox are restored,
            but ``state.messages``/``state.output`` are NOT yet restored
            (the agent restores those itself) — use ``state.store``/sandbox,
            not ``state.messages``. May return a ``ResumeReport`` (or a
            ``str`` shorthand, or ``None``) surfaced to the agent via
            ``checkpointer().restored``.
        approval: Tool use approval policies.
            Either a path to an approval policy config file, an ApprovalPolicyConfig, or a list of approval policies. Defaults to no approval policy.
        review: Tool result review policies.
            Either a path to a review policy config file, a ReviewPolicyConfig, or a list of review policies. Defaults to no review policy.
        sentinel: Monitors and protocols that watch the agent's steps (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            A protocol, a list or mapping of monitors and protocols with at least one protocol, a config file path or registered protocol name, or a parsed configuration. Monitors alone are an error: wrap them in `observe_only()` to record without acting. Defaults to no sentinel.
        sentinel_endpoints: Named HTTP endpoints the sentinel's monitors may call with `context.host.fetch()` (requires the `inspect_sentinel` package). Experimental: not yet a stable API; may change without notice.
            A YAML or JSON file's path, or a mapping of names to a URL, an `inspect_sentinel.SentinelEndpoint` or a dictionary of an endpoint's fields. The eval's endpoints are merged over the task's by name. Write a credential as `${NAME}`, which is read from the environment. Defaults to no endpoints.
        epochs: Epochs to repeat samples for and optional score
            reducer function(s) used to combine sample scores (defaults to "mean")
        fail_on_error: `True` to fail on first sample error
            (default); `False` to never fail on sample errors; Value between 0 and 1
            to fail if a proportion of total samples fails. Value greater than 1 to fail
            eval if a count of samples fails.
        continue_on_fail: `True` to continue running and only fail at the end if the `fail_on_error` condition is met.
            `False` to fail eval immediately when the `fail_on_error` condition is met (default).
        score_on_error: `True` to score samples that error rather than failing the eval mid-run.
            Errors still count toward the `fail_on_error` threshold for marking the eval log
            as 'error'. Only takes effect after retries (if any) are exhausted.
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
        early_stopping: Early stopping callbacks.
        max_samples: Maximum number of this task's samples to run in
            parallel. A `max_samples` passed to `eval()`, `eval_set()` or
            the CLI overrides it. If neither is set, the default comes
            from the model's connection limit.
        name: Task name. If not specified is automatically
            determined based on the name of the task directory (or "task")
            if its anonymous task (e.g. created in a notebook and passed to
            eval() directly)
        description: Short statement of what the task asks of the agent
            (recorded in the eval log).
        version: Version of task (to distinguish evolutions
            of the task spec or breaking changes to it)
        metadata:  Additional metadata to associate with the task.
        tags: Tags to associate with the task.
        viewer: Log viewer configuration for this task (how the log's
            samples, scores and scanner results are displayed, and whether
            its content is trusted to render richly).
        headline_metric: Which score/metric best summarises this task (e.g. for a
            leaderboard or log listing).

    Returns:
        Task: Passed `task` with modifications.
    """
    if not isinstance(dataset, NotGiven):
        resolved_dataset = resolve_dataset_or_source(dataset)
        task.dataset = resolved_dataset.dataset
        task.sample_source = resolved_dataset.sample_source
    if not isinstance(setup, NotGiven):
        task.setup = setup
    if not isinstance(solver, NotGiven):
        task.solver = resolve_solver(solver)
    if not isinstance(cleanup, NotGiven):
        task.cleanup = cleanup
    if not isinstance(on_checkpoint, NotGiven):
        task.on_checkpoint = on_checkpoint
    if not isinstance(on_resume, NotGiven):
        task.on_resume = on_resume
    if not isinstance(scorer, NotGiven):
        task.scorer = scorer
    if not isinstance(metrics, NotGiven):
        task.metrics = metrics
    if not isinstance(model, NotGiven):
        task.model = resolve_model(model)
    if not isinstance(config, NotGiven):
        task.config = config
    if not isinstance(model_roles, NotGiven):
        task.model_roles = resolve_model_roles(model_roles)
    if not isinstance(sandbox, NotGiven):
        task.sandbox = resolve_sandbox_environment(sandbox)
    if not isinstance(checkpoint, NotGiven):
        task.checkpoint = normalize_checkpoint(checkpoint)
    if not isinstance(approval, NotGiven):
        task.approval = resolve_approval(approval)
    if not isinstance(review, NotGiven):
        task.review = resolve_review(review)
    if not isinstance(sentinel, NotGiven):
        task.sentinel = (
            resolve_sentinel_spec(sentinel) if sentinel is not None else None
        )
    if not isinstance(sentinel_endpoints, NotGiven):
        task.sentinel_endpoints = (
            resolve_sentinel_endpoints(sentinel_endpoints)
            if sentinel_endpoints is not None
            else None
        )
    if not isinstance(epochs, NotGiven):
        epochs = resolve_epochs(epochs)
        task.epochs = epochs.epochs if epochs else None
        task.epochs_reducer = epochs.reducer if epochs else None
    if not isinstance(fail_on_error, NotGiven):
        task.fail_on_error = fail_on_error
    if not isinstance(continue_on_fail, NotGiven):
        task.continue_on_fail = continue_on_fail
    if not isinstance(score_on_error, NotGiven):
        task.score_on_error = score_on_error
    if not isinstance(message_limit, NotGiven):
        task.message_limit = message_limit
    if not isinstance(token_limit, NotGiven):
        task.token_limit, task.token_limit_type = token_limit_fields(token_limit)
    if not isinstance(turn_limit, NotGiven):
        task.turn_limit = turn_limit
    if not isinstance(time_limit, NotGiven):
        task.time_limit = time_limit
    if not isinstance(working_limit, NotGiven):
        task.working_limit = working_limit
    if not isinstance(cost_limit, NotGiven):
        task.cost_limit = cost_limit
    if not isinstance(early_stopping, NotGiven):
        task.early_stopping = early_stopping
    if not isinstance(max_samples, NotGiven):
        task.max_samples = validate_max_samples(max_samples)
    if not isinstance(version, NotGiven):
        task.version = version
    if not isinstance(name, NotGiven):
        task._name = name
    if not isinstance(description, NotGiven):
        task.description = description
    if not isinstance(metadata, NotGiven):
        task.metadata = metadata
    if not isinstance(tags, NotGiven):
        task.tags = tags
    if not isinstance(viewer, NotGiven):
        task.viewer = viewer
    if not isinstance(headline_metric, NotGiven):
        task.headline_metric = resolve_headline_metric_spec(headline_metric)

    # return modified task
    return task


class TaskInfo(BaseModel):
    """Task information (file, name, and attributes)."""

    file: str
    """File path where task was loaded from."""

    name: str
    """Task name (defaults to function name)"""

    attribs: dict[str, Any]
    """Task attributes (arguments passed to `@task`)"""

    def __str__(self) -> str:
        return f"{self.file}@{self.name}"

    def __hash__(self) -> int:
        return hash(
            (self.file, self.name)
            + tuple(self.attribs.keys())
            + tuple(self.attribs.values())
        )


@dataclass
class PreviousTask:
    id: str
    task: str | Task
    task_args: dict[str, Any]
    model: Model | None
    model_roles: dict[str, Model | list[Model]] | None
    # the sandbox to resume in: eval-set's resolved task sandbox, never the
    # log's; eval-retry's from the log, which records a --sandbox override
    sandbox: SandboxEnvironmentSpec | None
    log: EvalLog
    log_info: EvalLogInfo | None


def resolve_approval(
    approval: str | ApprovalPolicyConfig | list[ApprovalPolicy] | None,
) -> list[ApprovalPolicy] | None:
    return (
        approval_policies_from_config(approval)
        if isinstance(approval, str | ApprovalPolicyConfig)
        else approval
    )


def resolve_review(
    review: str | ReviewPolicyConfig | list[ReviewPolicy] | None,
) -> list[ReviewPolicy] | None:
    return (
        review_policies_from_config(review)
        if isinstance(review, str | ReviewPolicyConfig)
        else review
    )


def resolve_headline_metric_spec(
    headline_metric: HeadlineMetric | str | None,
) -> HeadlineMetric | None:
    """Expand the `"<scorer>.<score>"` shorthand accepted for a headline metric.

    Split on the first dot: the trailing part addresses one value of a scorer
    returning a dict of scores. A scorer whose own name contains a dot is named
    by passing a `HeadlineMetric`, whose fields are matched literally.
    """
    if not isinstance(headline_metric, str):
        return headline_metric
    scorer, _, score = headline_metric.partition(".")
    return HeadlineMetric(scorer=scorer, score=score or None)


def resolve_epochs(epochs: int | Epochs | None) -> Epochs | None:
    if isinstance(epochs, int):
        epochs = Epochs(epochs)
    if epochs is not None and epochs.epochs < 1:
        raise ValueError("epochs must be a positive integer.")
    return epochs


def validate_max_samples(max_samples: int | None) -> int | None:
    if max_samples is not None and max_samples < 1:
        raise ValueError(f"max_samples must be a positive integer (got {max_samples}).")
    return max_samples


def resolve_task_epochs(task: Task, epochs: Epochs | None = None) -> Epochs:
    """Epochs a task effectively runs with, given an optional eval-level override.

    Mirrors the runner's merge: an eval-level count replaces the task's, but a
    bare count (no reducer) keeps the task's reducer, and the recorded log
    config reflects that merge.
    """
    if epochs is None:
        return Epochs(task.epochs or 1, task.epochs_reducer)
    if epochs.reducer is None:
        return Epochs(epochs.epochs, task.epochs_reducer)
    return epochs


class ResolvedDataset(NamedTuple):
    """A task's dataset plus the `SampleSource` that seeded it (if any)."""

    dataset: Dataset
    sample_source: SampleSource | None


def resolve_dataset_or_source(
    dataset: Dataset | Sequence[Sample] | SampleSource | None,
) -> ResolvedDataset:
    """Resolve a task's `dataset` argument, which may be a `SampleSource`.

    A `SampleSource` contributes its (possibly empty) `initial_samples()` as
    the task's up-front dataset — the empty-dataset check doesn't apply since
    the source can produce samples while the task runs. Consumers that treat
    a dataset as the complete sample set (e.g. `slice_dataset` validating
    `--sample-id`) learn that more samples may be produced at runtime via
    their `dynamic` flag, passed by callers that hold the task.

    A task fed through its handle (`samples_from_handle()`) gets an empty
    dataset with the reserved name `samples_from_handle`, which its log
    records; any other dataset with that name is refused.
    """
    if isinstance(dataset, HandleChannel):
        return ResolvedDataset(MemoryDataset([], name=HANDLE_DATASET_NAME), dataset)
    if isinstance(dataset, Dataset) and dataset.name == HANDLE_DATASET_NAME:
        raise ValueError(
            f"The dataset name '{HANDLE_DATASET_NAME}' is reserved for tasks fed "
            "through a handle."
        )
    if isinstance(dataset, SampleSource):
        return ResolvedDataset(MemoryDataset(list(dataset.initial_samples())), dataset)
    else:
        return ResolvedDataset(resolve_dataset(dataset), None)


def resolve_dataset(dataset: Dataset | Sequence[Sample] | None) -> Dataset:
    # this is a convenience for tests that don't want to define a dummy sample
    if dataset is None:
        dataset = [Sample(input="prompt")]

    # raise error if the dataset is empty
    if len(dataset) == 0:
        raise ValueError("The specified dataset is empty (has no samples)")

    # resolve sequence to dataset if necessary
    return dataset if isinstance(dataset, Dataset) else MemoryDataset(list(dataset))


def resolve_solver(
    solver: Solver | Agent | Sequence[Solver],
) -> Solver:
    if is_agent(solver):
        return as_solver(solver)
    elif is_solver_sequence(solver):
        return chain(solver)
    else:
        return cast(Solver, solver)


@overload
def resolve_scorer(scorer: "Scorers") -> list[Scorer]: ...


@overload
def resolve_scorer(scorer: None) -> None: ...


def resolve_scorer(
    scorer: "Scorers" | None = None,
) -> list[Scorer] | None:
    if scorer is None:
        return scorer
    scorers = list(scorer) if isinstance(scorer, Sequence) else [scorer]
    return [to_scorer(s) for s in scorers]


class NamedScorerList(NamedTuple):
    """Scorers resolved from a `NamedScorers` value."""

    scorers: list[Scorer] | None
    score_names: list[str] | None
    """Score name of each scorer when passed as a dict, otherwise `None`."""


def resolve_named_scorers(scorer: "NamedScorers" | None) -> NamedScorerList:
    """Resolve the scorers for a task, splitting a dict into scorers and score names.

    Raises `ValueError` for a dict key that isn't a non-empty string.
    """
    if not isinstance(scorer, Mapping):
        return NamedScorerList(scorers=resolve_scorer(scorer), score_names=None)

    # score.py imports this module, so the shared name check is imported here
    from inspect_ai._eval.score import _validate_score_names

    score_names = list(scorer.keys())
    _validate_score_names(score_names, existing=set())
    return NamedScorerList(
        scorers=resolve_scorer(list(scorer.values())), score_names=score_names
    )


def _named_scorers(
    scorers: list[Scorer] | None, score_names: list[str] | None
) -> list[Scorer] | None:
    """The scorers that `score_names` were given to, in order (`None` without names)."""
    return list(scorers or []) if score_names is not None else None


def task_score_names(task: Task) -> list[str] | None:
    """Score name of each of the task's scorers, if they were passed as a dict.

    Names are in `task.scorer` order. `None` means the scorers were passed as a
    scorer or list (or there are none), so their score names are generated.

    Raises `ValueError` if `task.scorer` was changed in place and no longer has
    each named scorer in its position, rather than pairing the names with the
    wrong scorers.
    """
    score_names = task._score_names
    if score_names is None:
        return None
    scorers = task.scorer or []
    named = task._score_names_scorers or []
    if len(scorers) != len(named):
        problem = f"has {len(scorers)} scorers but {len(score_names)} score names"
    elif any(a is not b for a, b in zip(scorers, named, strict=True)):
        problem = "no longer has each named scorer in its position for its score names"
    else:
        return score_names
    raise ValueError(
        f"Task '{task.name}' {problem} ({', '.join(score_names)}): task.scorer "
        "was changed in place after a dict of scorers was passed. Assign the "
        "new scorers to task.scorer instead."
    )


def _generated_names(scorers: list[Scorer]) -> list[str]:
    score_names: list[str] = []
    for scorer in scorers:
        score_names.append(unique_scorer_name(scorer, score_names))
    return score_names


def _is_recorded_scorer(scorer: Scorer, eval_scorer: EvalScorer) -> bool:
    """Whether `scorer` is the scorer a log header entry records: same scorer and options."""
    if not is_registry_object(scorer):
        return False
    if registry_unqualified_name(scorer) != eval_scorer.name:
        return False
    # options reach the header through JSON, so compare them in that form
    # (where True and 1 differ)
    return json_equal(
        jsonable_python(registry_params(scorer)),
        jsonable_python(eval_scorer.options or {}),
    )


def with_previous_score_names(task: Task, previous_log: EvalLog) -> Task:
    """`task` with the score names of the run recorded in `previous_log`.

    A retried log carries the previous run's samples, and their scores keep the
    names they were recorded under. Scores of the remaining samples are reduced
    and aggregated with them only under the same names. The task's own names
    can differ: a retry reloads the task from its definition, which loses names
    applied with `task_with()`, and the definition may have changed. The previous
    names (generated ones, if the log records none) therefore replace them.

    Names are positional, so they are kept only when the task has the scorers
    the previous log's header records: the same scorers with the same options,
    in order. Otherwise the task's own names are used, as they are when scorers
    change between a run and its retry.

    Raises `PrerequisiteError` when the task then names a score as the previous
    log does but for another scorer: the scores of the two would be aggregated
    as one.

    Returns a copy when the names change. The task object can be shared with
    other evals (another model in an eval set, a later `eval()`), which keep
    the task's own names.
    """
    header_scorers = previous_log.eval.scorers
    if not header_scorers or not task.scorer:
        return task

    # score.py imports this module, so the header name helpers are imported here
    from inspect_ai._eval.score import (
        _header_score_names,
        score_names_from_log_header,
    )

    recorded_names = score_names_from_log_header(previous_log)
    previous_names = _header_score_names(header_scorers)
    own_names = task_score_names(task) or _generated_names(task.scorer)

    same_scorers = len(task.scorer) == len(header_scorers) and all(
        _is_recorded_scorer(scorer, eval_scorer)
        for scorer, eval_scorer in zip(task.scorer, header_scorers, strict=True)
    )
    if not same_scorers:
        # explicit names can put two different scorers under one name; generated
        # names follow the scorer, as they did before scores could be named
        if recorded_names is not None or task._score_names is not None:
            previous_scorers = dict(zip(previous_names, header_scorers, strict=True))
            reused = [
                name
                for name, scorer in zip(own_names, task.scorer, strict=True)
                if name in previous_scorers
                and not _is_recorded_scorer(scorer, previous_scorers[name])
            ]
            if reused:
                raise PrerequisiteError(
                    f"Task '{task.name}' can't be retried: the previous log records "
                    f"the score names {', '.join(reused)} for other scorers (or "
                    "the same scorers with other options), so the scores of this "
                    "retry would be combined with theirs. Use other score names, "
                    "or run the task again with eval()."
                )
        dropped = [name for name in recorded_names or [] if name not in own_names]
        if dropped:
            logger.warning(
                f"Task '{task.name}' is retried with scorers that differ from "
                "those in the previous log, so its score names "
                f"({', '.join(dropped)}) are not kept. Scores recorded "
                "under those names are not included in the results of this retry."
            )
        return task

    # a recorded name stays recorded when the task generates the same name
    if previous_names == own_names and (
        recorded_names is None or task._score_names is not None
    ):
        return task

    task = copy(task)
    task._score_names = recorded_names
    task._score_names_scorers = _named_scorers(task._scorer, recorded_names)
    # the headline metric addresses a score by the name this run gives it: as
    # its scorer, or as the score of that scorer (another `score` is a value
    # key of a scorer that returns a dict, which a score name doesn't change)
    headline = task.headline_metric
    if headline is not None:
        renamed = dict(zip(own_names, previous_names, strict=True))
        update: dict[str, str] = {}
        if headline.scorer in renamed:
            update["scorer"] = renamed[headline.scorer]
        if headline.score in renamed and headline.scorer in (None, headline.score):
            update["score"] = renamed[headline.score]
        if update:
            task.headline_metric = headline.model_copy(update=update)
    return task


def to_scorer(s: Any) -> Scorer:
    if is_registry_object(s, type="scanner"):
        from inspect_scout import as_scorer

        return as_scorer(s)
    elif is_registry_object(s, type="scorer"):
        return cast(Scorer, s)
    else:
        raise TypeError(f"Unexpected scorer type: {type(s)}")


AGENT_DESCRIPTION = "description"


def resolve_scorer_metrics(
    scorers: list[Scorer] | None,
    metrics: list[Metric | dict[str, list[Metric]]] | dict[str, list[Metric]] | None,
) -> list[Scorer] | None:
    if scorers is not None and metrics is not None:
        for scorer in scorers:
            scorer_info = registry_info(scorer)
            new_metadata = {**scorer_info.metadata, "metrics": metrics}
            new_info = RegistryInfo(
                type=scorer_info.type, name=scorer_info.name, metadata=new_metadata
            )
            set_registry_info(scorer, new_info)
    return scorers
