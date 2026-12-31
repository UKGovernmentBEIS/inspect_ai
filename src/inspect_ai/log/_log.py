from logging import getLogger
from types import TracebackType
from typing import Any, Literal, NamedTuple, Type

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)
from shortuuid import uuid
from typing_extensions import TypedDict

from inspect_ai._sentinel._config import (
    SentinelConfig,
    SentinelEndpointConfig,
    SentinelProxy,
)
from inspect_ai._util.constants import DESERIALIZING
from inspect_ai._util.dateutil import UtcDatetimeStr
from inspect_ai._util.error import EvalError, exception_message
from inspect_ai._util.hash import base57_id_hash
from inspect_ai._util.json import to_json_str_safe
from inspect_ai._util.logger import warn_once
from inspect_ai._util.metadata import MT, metadata_as
from inspect_ai._util.model_validator import model_wrap_validator
from inspect_ai._util.redact import redact_url
from inspect_ai._util.rich import format_traceback
from inspect_ai._util.url import is_http_url
from inspect_ai.approval._policy import ApprovalPolicyConfig
from inspect_ai.event._timeline import Timeline
from inspect_ai.log._config_update import ConfigUpdate
from inspect_ai.log._edit import LogUpdate, MetadataEdit, ProvenanceData, TagsEdit
from inspect_ai.model import (
    ChatMessage,
    GenerateConfig,
    ModelFallback,
    ModelOutput,
    ModelUsage,
)
from inspect_ai.model._generate_config import GenerateConfigForLog
from inspect_ai.model._model_config import (
    ModelArgsForLog,
    ModelConfig,
    base_url_for_log,
)
from inspect_ai.review._policy import ReviewPolicyConfig
from inspect_ai.scorer import Score
from inspect_ai.util._concurrency import LimitChangeReason
from inspect_ai.util._early_stopping import EarlyStoppingSummary
from inspect_ai.util._sandbox.environment import SandboxEnvironmentSpec
from inspect_ai.util._store import Store
from inspect_ai.util._store_model import SMT
from inspect_ai.viewer import ViewerConfig

from ..event._event import DiscriminatedEvent
from ._sentinel_stats import SentinelEvalStats, SentinelStats
from ._util import thin_input, thin_metadata, thin_target, thin_text

logger = getLogger(__name__)


class EventsData(TypedDict):
    """Pooled data extracted by condense_events / condense_sample."""

    messages: list[ChatMessage]
    calls: list[JsonValue]


EvalStatus = Literal["started", "success", "cancelled", "error"]
"""Status of an evaluation run."""

SCORER_PLACEHOLDER = "88F74D2C"


class EvalConfigDefaults(TypedDict):
    epochs: int
    fail_on_error: bool
    continue_on_fail: bool
    score_on_error: bool
    sandbox_cleanup: bool
    sandbox_prebuilt: bool
    log_samples: bool
    log_realtime: bool
    log_images: bool
    score_display: bool


def eval_config_defaults() -> EvalConfigDefaults:
    return {
        "epochs": 1,
        "fail_on_error": True,
        "continue_on_fail": False,
        "score_on_error": False,
        "sandbox_cleanup": True,
        "sandbox_prebuilt": False,
        "log_samples": True,
        "log_realtime": True,
        "log_images": True,
        "score_display": True,
    }


class EvalConfig(BaseModel):
    """Configuration used for evaluation."""

    limit: int | tuple[int, int] | None = Field(default=None)
    """Sample limit (number of samples or range of samples)."""

    sample_id: str | int | list[str] | list[int] | list[str | int] | None = Field(
        default=None
    )
    """Evaluate specific sample(s)."""

    sample_shuffle: bool | int | None = Field(default=None)
    """Shuffle order of samples."""

    epochs: int | None = Field(default=None)
    """Number of epochs to run samples over."""

    epochs_reducer: list[str] | None = Field(default=None)
    """Reducers for aggregating per-sample scores."""

    approval: ApprovalPolicyConfig | None = Field(default=None)
    """Approval policy for tool use."""

    review: ReviewPolicyConfig | None = Field(default=None)
    """Review policy for tool results."""

    sentinel: SentinelConfig | None = Field(default=None)
    """Sentinel monitors and protocols, as the configuration that rebuilds them.

    One entry (a lone monitor or protocol, which is the root itself), a list of entries, or a mapping of instance names to entries. Logs load without `inspect_sentinel` installed.

    Experimental: not yet a stable API; may change without notice.
    """

    sentinel_proxy: SentinelProxy | None = Field(default=None)
    """Whether to look for a sentinel sidecar behind each model's proxy: `off` (the default when not set) never looks, `auto` uses one it finds, and `required` fails a task unless one is found.

    Experimental: not yet a stable API; may change without notice.
    """

    notification: bool | str | None = Field(default=None)
    """Notification routing for human-in-the-loop interactions.

    `True` means notifications are enabled via the `INSPECT_EVAL_NOTIFICATION`
    environment variable; a string is a path to an Apprise YAML/text config
    file. URLs are never stored here to keep secrets out of eval logs."""

    fail_on_error: bool | float | None = Field(default=None)
    """Fail eval when sample errors occur.

    `True` to fail on first sample error (default); `False` to never
    fail on sample errors; Value between 0 and 1 to fail if a proportion
    of total samples fails. Value greater than 1 to fail eval if a count
    of samples fails.
    """

    continue_on_fail: bool | None = Field(default=None)
    """Continue eval even if the `fail_on_error` condition is met.

    `True` to continue running and only fail at the end if the `fail_on_error` condition is met.
    `False` to fail eval immediately when the `fail_on_error` condition is met (default).
    """

    retry_on_error: int | None = Field(default=None)
    """Number of times to retry samples if they encounter errors."""

    score_on_error: bool | None = Field(default=None)
    """Score samples that error rather than failing the eval mid-run.

    Errors are still counted toward the `fail_on_error` threshold for marking
    the eval log as 'error'. Only takes effect after retries (if any) are
    exhausted.
    """

    message_limit: int | None = Field(default=None)
    """Maximum messages to allow per sample."""

    token_limit: int | None = Field(default=None)
    """Maximum tokens usage per sample."""

    token_limit_type: str | None = Field(default=None)
    """Which tokens `token_limit` meters (None indicates "all").

    Either a keyword ("all" or "output") or an arithmetic formula over `input`
    and `output` (see `TokenLimit`).
    """

    turn_limit: int | None = Field(default=None)
    """Maximum turns (model generations) per sample."""

    time_limit: int | None = Field(default=None)
    """Maximum clock time per sample."""

    working_limit: int | None = Field(default=None)
    """Maximum working time per sample.

    While a wait is open, only model calls, sandbox commands and tool calls
    are charged, so working time can undercount; set `time_limit` as well to
    bound clock time.
    """

    cost_limit: float | None = Field(default=None)
    """Maximum cost (in dollars) per sample."""

    max_samples: int | None = Field(default=None)
    """Maximum number of samples to run in parallel."""

    max_dataset_memory: int | None = Field(default=None)
    """Maximum MB of dataset sample data to hold in memory per task.
    When exceeded, samples are paged to a temporary file on disk."""

    max_tasks: int | None = Field(default=None)
    """Maximum number of tasks to run in parallel."""

    max_subprocesses: int | None = Field(default=None)
    """Maximum number of subprocesses to run concurrently."""

    max_sandboxes: int | None = Field(default=None)
    """Maximum number of sandboxes to run concurrently."""

    sandbox_cleanup: bool | None = Field(default=None)
    """Cleanup sandbox environments after task completes."""

    sandbox_prebuilt: bool | None = Field(default=None)
    """Treat sandbox images as prebuilt (skip builds and fail if an image is missing)."""

    log_samples: bool | None = Field(default=None)
    """Log detailed information on each sample."""

    log_realtime: bool | None = Field(default=None)
    """Log events in realtime (enables live viewing of samples in inspect view)."""

    log_images: bool | None = Field(default=None)
    """Retain inline image and other media bytes in the log file."""

    log_model_api: bool | None = Field(default=None)
    """Log raw model api requests and responses.

    True logs all calls. False logs only errors. None (default) logs the
    first few calls per model plus all errors.
    """

    log_buffer: int | None = Field(default=None)
    """Number of samples to buffer before writing log file."""

    log_shared: int | None = Field(default=None)
    """Interval (in seconds) for syncing sample events to log directory."""

    score_display: bool | None = Field(default=None)
    """Display scoring metrics realtime."""

    acp_server: bool | int | str | None = Field(default=None)
    """Expose this eval over an Agent Client Protocol server.

    `True` enables a default AF_UNIX socket at
    `<inspect_data_dir>/acp/<pid>.sock`; an integer binds a TCP
    loopback port (127.0.0.1:<int>); a string of the form `host:port`
    (e.g. `0.0.0.0:4444`) binds TCP on a specific interface; any other
    string is taken as a custom AF_UNIX socket path; `None` (default)
    does not start an ACP server.
    """

    @property
    def max_messages(self) -> int | None:
        """Deprecated max_messages property."""
        return self.message_limit

    @model_validator(mode="before")
    @classmethod
    def convert_max_messages_to_message_limit(
        cls: Type["EvalConfig"], values: Any
    ) -> Any:
        """Migrate deprecated max_messages property."""
        if not isinstance(values, dict):
            return values
        max_messages = values.get("max_messages", None)
        if max_messages:
            values["message_limit"] = max_messages
        return values


EvalSampleLimitType = Literal[
    "context",
    "time",
    "working",
    "message",
    "token",
    "turn",
    "cost",
    "operator",
    "custom",
]


class EvalSampleLimit(BaseModel):
    """Limit encountered by sample."""

    type: EvalSampleLimitType
    """The type of limit"""

    limit: float
    """The limit value"""

    reason: str | None = Field(default=None)
    """Human-readable reason the limit fired.

    The same text the corresponding `SampleLimitEvent` carries as its `message`
    (e.g. "Tool call approver requested termination.").
    """


class EvalSampleSummary(BaseModel):
    """Summary information (including scoring) for a sample."""

    id: int | str
    """Unique id for sample."""

    epoch: int
    """Epoch number for sample."""

    input: str | list[ChatMessage]
    """Sample input (text inputs only)."""

    choices: list[str] | None = Field(default=None)
    """Sample choices."""

    target: str | list[str]
    """Sample target value(s)"""

    description: str | None = Field(default=None)
    """Short statement of what the sample asks of the agent."""

    metadata: dict[str, Any] = Field(default_factory=dict)
    """Sample metadata (only fields < 1k; strings truncated to 1k)."""

    scores: dict[str, Score] | None = Field(default=None)
    """Scores for sample (only metadata fields < 1k; strings truncated to 1k)."""

    model_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """Model token usage for sample."""

    role_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """Model token usage by role for sample."""

    model_fallbacks: list[ModelFallback] | None = Field(default=None)
    """Model fallbacks that occurred during the sample (None if no fallbacks)."""

    sentinel_stats: dict[str, SentinelStats] | None = Field(default=None)
    """What each sentinel did over the sample, keyed by the sentinel's name.

    Experimental: not yet a stable API; may change without notice.
    """

    started_at: UtcDatetimeStr | None = Field(default=None)
    """Time sample started."""

    completed_at: UtcDatetimeStr | None = Field(default=None)
    """Time sample completed."""

    total_time: float | None = Field(default=None)
    """Total time that the sample was running."""

    working_time: float | None = Field(default=None)
    """Time spent working (model generation, sandbox calls, etc.)

    Clock time minus the time when a wait (retries, rate limits, shared
    resources, approval, human input) was open in the sample and no model
    call, sandbox command or tool call was running (not counting commands run
    with `exec_remote()` or inside `sandbox_agent_bridge()`). Other work done
    during a wait is not counted, so set `time_limit` alongside `working_limit` to
    bound clock time.
    """

    uuid: str | None = Field(default=None)
    """Globally unique identifier for sample run (exists for samples created in Inspect >= 0.3.70)"""

    error: str | None = Field(default=None)
    """Error that halted sample."""

    limit: str | None = Field(default=None)
    """Limit that halted the sample"""

    limit_reason: str | None = Field(default=None)
    """Human-readable reason the limit fired (see `EvalSampleLimit.reason`)."""

    retries: int | None = Field(default=None)
    """Number of retries for the sample."""

    completed: bool = Field(default=False)
    """Is the sample complete."""

    message_count: int | None = Field(default=None)
    """Number of messages in the sample conversation."""

    turn_count: int | None = Field(default=None)
    """Number of turns (top-level model generations) in the sample."""

    token_limit: int | None = Field(default=None)
    """Token limit ceiling the sample ran under (None when no limit); reflects mid-run (`inspect ctl config`) retunes."""

    token_limit_type: str | None = Field(default=None)
    """Which tokens `token_limit` meters ("all", "output", or a formula); None when no limit."""

    token_limit_usage: int | None = Field(default=None)
    """Metered usage for the sample's token limit (respects the limit's type)."""

    message_limit: int | None = Field(default=None)
    """Message limit ceiling the sample ran under (None when no limit); reflects mid-run (`inspect ctl config`) retunes."""

    time_limit: int | None = Field(default=None)
    """Time limit ceiling in seconds the sample ran under (None when no limit); reflects mid-run (`inspect ctl config`) retunes."""

    @model_validator(mode="after")
    def thin_data(self) -> "EvalSampleSummary":
        # thin input
        self.input = thin_input(self.input)

        # thin target
        self.target = thin_target(self.target)

        # thin metadata
        self.metadata = thin_metadata(self.metadata)

        # thin score explanations and metadata
        if self.scores is not None:
            self.scores = {
                key: Score(
                    value=score.value,
                    answer=thin_text(score.answer)
                    if score.answer is not None
                    else None,
                    explanation=thin_text(score.explanation)
                    if score.explanation is not None
                    else None,
                    reason=thin_text(score.reason)
                    if isinstance(score.reason, str)
                    else score.reason,
                    metadata=thin_metadata(score.metadata)
                    if score.metadata is not None
                    else None,
                )
                for key, score in self.scores.items()
            }
        return self

    # allow field model_usage
    model_config = ConfigDict(protected_namespaces=(), ser_json_inf_nan="constants")


class EvalRetryError(BaseModel):
    """Error from a retried sample attempt."""

    message: str
    """Error message."""

    traceback: str
    """Error traceback."""

    traceback_ansi: str
    """Error traceback with ANSI color codes."""

    events: list[DiscriminatedEvent] | None = Field(default=None)
    """Events prior to error (goes back to last ModelEvent)."""


class SampleArtifact(BaseModel, frozen=True):
    """An artifact stored with a sample."""

    name: str
    """Name, unique within the sample."""

    size: int
    """Size of the content in bytes."""

    sha256: str
    """SHA-256 of the content, lowercase hex."""


class ArtifactSource(NamedTuple):
    """The `.eval` log and record key a sample's artifacts are stored under."""

    location: str
    """Absolute location of the log."""

    sample_id: str
    """Id of the record the sample was read from."""

    epoch: int
    """Epoch of the record the sample was read from."""


class EvalSample(BaseModel):
    """Sample from evaluation task.

    A sample remembers whether its attachment references have been resolved:
    `resolve_sample_attachments()` (and reading a log with
    `resolve_attachments`) marks the sample it returns, and writing a log
    uses the mark to tell literal text that begins with `attachment://` or
    `tc://` from a reference. The mark is not serialized. A sample without
    it (built by hand, or passed through `model_dump()` and
    `model_validate()`) is taken to hold references, as read from a log
    without resolving attachments.
    """

    id: int | str
    """Unique id for sample."""

    epoch: int
    """Epoch number for sample."""

    input: str | list[ChatMessage]
    """Sample input."""

    choices: list[str] | None = Field(default=None)
    """Sample choices."""

    target: str | list[str]
    """Sample target value(s)"""

    description: str | None = Field(default=None)
    """Short statement of what the sample asks of the agent."""

    sandbox: SandboxEnvironmentSpec | None = Field(default=None)
    """Sandbox environment type and optional config file."""

    files: list[str] | None = Field(default=None)
    """Files that go along with the sample (copied to SandboxEnvironment)"""

    setup: str | None = Field(default=None)
    """Setup script to run for sample (run within default SandboxEnvironment)."""

    messages: list[ChatMessage] = Field(default_factory=list)
    """Chat conversation history for sample."""

    output: ModelOutput = Field(default_factory=ModelOutput)
    """Model output from sample."""

    scores: dict[str, Score] | None = Field(default=None)
    """Scores for sample."""

    metadata: dict[str, Any] = Field(default_factory=dict)
    """Additional sample metadata."""

    def metadata_as(self, metadata_cls: Type[MT]) -> MT:
        """Pydantic model interface to metadata.

        Args:
          metadata_cls: Pydantic model type

        Returns:
          BaseModel: Instance of metadata_cls bound to sample metadata.
        """
        return metadata_as(self.metadata, metadata_cls)

    store: dict[str, Any] = Field(default_factory=dict)
    """State at end of sample execution."""

    def store_as(self, model_cls: Type[SMT], instance: str | None = None) -> SMT:
        """Pydantic model interface to the store.

        Args:
          model_cls: Pydantic model type (must derive from StoreModel)
          instance: Optional instances name for store (enables multiple instances
            of a given StoreModel type within a single sample)

        Returns:
          StoreModel: model_cls bound to sample store data.
        """
        # un-namespace names for creation
        data = {
            k.replace(f"{model_cls.__name__}:", "", 1): v for k, v in self.store.items()
        }

        # since we are reading from the log provide a fully detached store
        data["store"] = Store()

        # provide instance if specified
        if instance is not None:
            data["instance"] = instance

        # create the model
        return model_cls.model_validate(data)

    events: list[DiscriminatedEvent] = Field(default_factory=list)
    """Events that occurred during sample execution."""

    timelines: list[Timeline] | None = Field(default=None)
    """Custom timelines for this sample."""

    model_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """Model token usage for sample."""

    role_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """Model token usage by role for sample."""

    model_fallbacks: list[ModelFallback] | None = Field(default=None)
    """Model fallbacks that occurred during the sample (None if no fallbacks).

    Includes fallbacks from all generate calls in the sample (solvers,
    subagents, and scorers alike), aggregated by (model, fallback_model).
    """

    sentinel_stats: dict[str, SentinelStats] | None = Field(default=None)
    """What each sentinel did over the sample, keyed by the sentinel's name.

    Experimental: not yet a stable API; may change without notice.
    """

    started_at: UtcDatetimeStr | None = Field(default=None)
    """Time sample started."""

    completed_at: UtcDatetimeStr | None = Field(default=None)
    """Time sample completed."""

    total_time: float | None = Field(default=None)
    """Total time that the sample was running."""

    working_time: float | None = Field(default=None)
    """Time spent working (model generation, sandbox calls, etc.)

    Clock time minus the time when a wait (retries, rate limits, shared
    resources, approval, human input) was open in the sample and no model
    call, sandbox command or tool call was running (not counting commands run
    with `exec_remote()` or inside `sandbox_agent_bridge()`). Other work done
    during a wait is not counted, so set `time_limit` alongside `working_limit` to
    bound clock time.
    """

    uuid: str | None = Field(default=None)
    """Globally unique identifier for sample run (exists for samples created in Inspect >= 0.3.70)"""

    invalidation: ProvenanceData | None = Field(default=None)
    """Provenance data for invalidation."""

    error: EvalError | None = Field(default=None)
    """Error that halted sample."""

    error_retries: list[EvalRetryError] | None = Field(default=None)
    """Errors that were retried for this sample."""

    attachments: dict[str, str] = Field(default_factory=dict)
    """Attachments referenced from messages and events.

    Resolve attachments for a sample (replacing attachment://* references with
    attachment content) by passing `resolve_attachments=True` to log reading functions.
    """

    artifacts: list[SampleArtifact] | None = Field(default=None)
    """Artifacts stored with the sample.

    Lists each artifact's name, size and digest. Read the content with
    `sample_artifacts()`.
    """

    events_data: EventsData | None = Field(default=None)
    """Pooled dedup data for condensed events (messages and calls)."""

    limit: EvalSampleLimit | None = Field(default=None)
    """The limit that halted the sample"""

    turn_count: int | None = Field(default=None)
    """Number of turns (top-level model generations) in the sample."""

    token_limit: int | None = Field(default=None)
    """Token limit ceiling the sample ran under (None when no limit); reflects mid-run (`inspect ctl config`) retunes."""

    token_limit_type: str | None = Field(default=None)
    """Which tokens `token_limit` meters ("all", "output", or a formula); None when no limit."""

    token_limit_usage: int | None = Field(default=None)
    """Metered usage for the sample's token limit (respects the limit's type)."""

    message_limit: int | None = Field(default=None)
    """Message limit ceiling the sample ran under (None when no limit); reflects mid-run (`inspect ctl config`) retunes."""

    time_limit: int | None = Field(default=None)
    """Time limit ceiling in seconds the sample ran under (None when no limit); reflects mid-run (`inspect ctl config`) retunes."""

    _attachment_state: Literal["condensed", "core", "full"] = PrivateAttr(
        default="condensed"
    )
    """How far attachment references have been resolved: "condensed" (not
    at all), "core" (all but `ModelEvent.call` and the call pool) or "full".
    Set by `resolve_sample_attachments()`; read when condensing."""

    _artifact_source: ArtifactSource | None = PrivateAttr(default=None)
    """Where the sample's artifacts are stored (`None` unless the sample was
    read from an `.eval` file or URL)."""

    def __eq__(self, other: Any) -> bool:
        # pydantic compares private attributes: where a sample was read from
        # does not make it a different sample
        if (
            isinstance(other, EvalSample)
            and self._artifact_source != other._artifact_source
        ):
            other = other.model_copy()
            other._artifact_source = self._artifact_source
        return super().__eq__(other)

    def summary(self) -> EvalSampleSummary:
        """Summary of sample.

        The summary excludes potentially large fields like messages, output,
        events, store, and metadata so that it is always fast to load.

        If there are images, audio, or video in the input, they are
        replaced with a placeholder.

        Returns:
           Summary of sample.
        """
        return EvalSampleSummary(
            id=self.id,
            epoch=self.epoch,
            input=self.input,
            choices=self.choices,
            target=self.target,
            description=self.description,
            metadata=self.metadata,
            scores=self.scores,
            model_usage=self.model_usage,
            role_usage=self.role_usage,
            model_fallbacks=self.model_fallbacks,
            sentinel_stats=self.sentinel_stats,
            started_at=self.started_at,
            completed_at=self.completed_at,
            total_time=self.total_time,
            working_time=self.working_time,
            uuid=self.uuid,
            error=self.error.message if self.error is not None else None,
            limit=f"{self.limit.type}" if self.limit is not None else None,
            limit_reason=self.limit.reason if self.limit is not None else None,
            retries=len(self.error_retries) if self.error_retries is not None else None,
            completed=True,
            message_count=len(self.messages),
            turn_count=self.turn_count,
            token_limit=self.token_limit,
            token_limit_type=self.token_limit_type,
            token_limit_usage=self.token_limit_usage,
            message_limit=self.message_limit,
            time_limit=self.time_limit,
        )

    # deprecated properties

    @property
    def score(self) -> Score | None:
        """Score for sample (deprecated)."""
        warn_once(
            logger,
            "The 'score' field is deprecated. Access sample scores through 'scores' instead.",
        )

        return list(self.scores.values())[0] if self.scores else None

    @property
    def transcript(self) -> "EvalEvents":
        """Transcript of sample events (deprecated)."""
        warn_once(
            logger,
            "EvalSample 'transcript' field is deprecated. Please use 'events' and 'attachments' fields instead.",
        )
        return EvalEvents(events=self.events, content=self.attachments)

    @model_validator(mode="before")
    @classmethod
    def migrate_deprecated(cls: Type["EvalSample"], values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        if "score" in values:
            # There cannot be a scorers property too
            if "scores" in values:
                raise TypeError(
                    "Unexpected value `scores` present when `score` has already been specified."
                )

            # Convert the scorer to the new schema
            score = values["score"]
            values["scores"] = {SCORER_PLACEHOLDER: score}

            # Get rid of the 'scorer' property
            del values["score"]

        if "transcript" in values:
            # promote 'transcript' up to 'events' and 'attachments' (left
            # unvalidated so they are validated with this read's context)
            transcript = values["transcript"]
            values["events"] = transcript.get("events", [])
            values["attachments"] = transcript.get("content", {})

            # get rid of transcript (property accessor w/ deprecation
            # warning will handle this)
            del values["transcript"]

        return migrate_values(values)

    @model_wrap_validator
    @classmethod
    def _resolve_timelines(
        cls, data: Any, handler: Any, info: ValidationInfo
    ) -> "EvalSample":
        raw_timelines = None
        if isinstance(data, dict) and data.get("timelines"):
            raw_timelines = data.pop("timelines")

        sample: EvalSample = handler(data)

        if raw_timelines:
            events_by_uuid = {e.uuid: e for e in sample.events if e.uuid}
            ctx: dict[str, Any] = {"events_by_uuid": events_by_uuid}
            if info.context:
                ctx.update(info.context)
            sample.timelines = [
                Timeline.model_validate(t, context=ctx) for t in raw_timelines
            ]

        return sample

    # allow field model_usage
    model_config = ConfigDict(protected_namespaces=(), ser_json_inf_nan="constants")


class EvalEvents(BaseModel):
    events: list[DiscriminatedEvent] = Field(default_factory=list)
    """List of events."""

    content: dict[str, str] = Field(default_factory=dict)
    """Content references."""


class EvalPlanStep(BaseModel):
    """Solver step."""

    solver: str
    """Name of solver."""

    params: dict[str, Any] = Field(default_factory=dict)
    """Parameters used to instantiate solver."""

    params_passed: dict[str, Any] = Field(default_factory=dict)
    """Parameters explicitly passed to the eval plan."""

    @model_validator(mode="before")
    @classmethod
    def read_params(cls: Type["EvalPlanStep"], values: Any) -> Any:
        if not isinstance(values, dict):
            return values

        if "params_passed" not in values:
            values["params_passed"] = values.get("params", {})
        return values


class EvalPlan(BaseModel):
    """Plan (solvers) used in evaluation."""

    name: str = Field(default="plan")
    """Plan name."""

    steps: list[EvalPlanStep] = Field(default=[])
    """Steps in plan."""

    finish: EvalPlanStep | None = Field(default=None)
    """Step to always run at the end."""

    config: GenerateConfigForLog = Field(default=GenerateConfig())
    """Generation config."""


class HeadlineMetric(BaseModel):
    """Reference to the headline metric of an eval.

    The headline metric is the single number that best summarises an eval (e.g.
    for a leaderboard or log listing). Set fields narrow ``EvalResults.scores``
    in turn; unset ones resolve by convention. A ``metric`` on its own selects
    the first score *carrying* that metric, so ``HeadlineMetric(metric="accuracy")``
    skips scores that don't report one. With no ``metric``, the first metric of
    the first remaining score is used — the default when nothing is declared.

    Fields are matched literally. ``Task(headline_metric=...)`` additionally
    accepts a ``"<scorer>.<score>"`` shorthand string, which is split into these
    fields before it reaches the model — scorer names may themselves contain a
    dot (``@scorer(name="judge.v2")``), so the shorthand is only applied where
    it is unambiguously requested.
    """

    scorer: str | None = Field(default=None)
    """Scorer to read, matched against `EvalScore.scorer`."""

    score: str | None = Field(default=None)
    """Score to read, matched against `EvalScore.name`. Only meaningful for
    scorers returning a dict of scores, where one scorer yields several scores
    named for its value keys."""

    metric: str | None = Field(default=None)
    """Metric to read (a key of `EvalScore.metrics`)."""

    reducer: str | None = Field(default=None)
    """Reducer view to select, in its logged form (e.g. "pass_at_5"). Only
    required when epochs declare more than one reducer."""


class EvalMetric(BaseModel):
    """Metric for evaluation score."""

    name: str
    """Metric name."""

    group: str | None = Field(default=None)
    """Group name when this metric is one of several values produced by a
    single metric function (e.g. one category from ``frequency()``). Metrics
    sharing a ``group`` within an ``EvalScore`` should be displayed together;
    ``name`` is then the leaf label within the group."""

    value: int | float
    """Metric value."""

    params: dict[str, Any] = Field(default_factory=dict)
    """Params specified when creating metric."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional metadata associated with metric."""


class EvalScore(BaseModel):
    """Score for evaluation task."""

    name: str
    """Score name."""

    scorer: str
    """Scorer name."""

    reducer: str | None = Field(default=None)
    """Reducer name."""

    scored_samples: int | None = Field(default=None)
    """Number of samples scored by this scorer."""

    unscored_samples: int | None = Field(default=None)
    """Number of samples not scored by this scorer."""

    params: dict[str, Any] = Field(default_factory=dict)
    """Parameters specified when creating scorer."""

    metrics: dict[str, EvalMetric] = Field(default_factory=dict)
    """Metrics computed for this scorer."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional scorer metadata."""


class EvalSampleScore(Score):
    """Score and sample_id scored."""

    sample_id: str | int | None = Field(default=None)
    """Sample ID."""


class EvalSampleReductions(BaseModel):
    """Score reductions."""

    scorer: str
    """Name the of scorer"""

    reducer: str | None = Field(default=None)
    """Name the of reducer"""

    samples: list[EvalSampleScore]
    """List of reduced scores"""

    model_config = ConfigDict(ser_json_inf_nan="constants")


class EvalResults(BaseModel):
    """Scoring results from evaluation."""

    total_samples: int = Field(default=0)
    """Total samples in eval (dataset samples * epochs)"""

    completed_samples: int = Field(default=0)
    """Samples completed without error.

    Will be equal to total_samples except when --fail-on-error is enabled
    or when there is early stopping.
    """

    logged_samples: int | None = Field(default=None)
    """Samples this log actually resolved (present in the log and not
    cancelled), when a graceful task cancel or drain abandoned queued samples.

    `total_samples` records the *planned* count, so a log finished by
    `inspect ctl task drain` or `inspect ctl task cancel --action score|error`
    would otherwise read complete to an eval set; the eval set's run-vs-reuse
    check prefers this count when present so the abandoned remainder is
    re-run by a later invocation. None on ordinary logs (and logs written by
    older versions), which classify by `total_samples` as before.
    """

    early_stopping: EarlyStoppingSummary | None = Field(default=None)
    """Early stopping summary (if an early stopping manager was present)."""

    @property
    def scorer(self) -> EvalScore | None:
        """Scorer used to compute results (deprecated)."""
        warn_once(
            logger,
            "The 'scorer' field is deprecated. Use 'scores' instead.",
        )
        return self.scores[0] if self.scores else None

    @property
    def metrics(self) -> dict[str, EvalMetric]:
        """Metrics computed (deprecated)."""
        warn_once(
            logger,
            "The 'metrics' field is deprecated. Access metrics through 'scores' instead.",
        )
        return self.scores[0].metrics if self.scores else {}

    scores: list[EvalScore] = Field(default=[])
    """Scorers used to compute results"""

    headline: HeadlineMetric | None = Field(default=None)
    """Resolved headline metric — which entry of `scores` and which of its
    `metrics` best summarises this eval. Resolved from the task's declared
    `EvalSpec.headline_metric`, falling back to the first metric of the first
    score."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional results metadata."""

    _sample_reductions: list[EvalSampleReductions] | None = PrivateAttr(default=None)
    """Private member to hold sample reductions"""

    @property
    def sample_reductions(self) -> list[EvalSampleReductions] | None:
        """List of per sample scores reduced across epochs"""
        warn_once(
            logger,
            "The 'sample_reductions' field is deprecated. Access reductions through the 'reductions' field on EvalLog instead.",
        )
        return self._sample_reductions

    @sample_reductions.setter
    def sample_reductions(self, value: list[EvalSampleReductions] | None) -> None:
        """Set list of per sample scores reduced across epochs"""
        self._sample_reductions = value

    @model_validator(mode="before")
    @classmethod
    def convert_scorer_to_scorers(cls: Type["EvalResults"], values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        if "scorer" in values:
            # There cannot be a scorers property too
            if "scores" in values:
                raise TypeError(
                    "Unexpected value `scores` present when `scorer` has already been specified."
                )

            # Gather metrics
            if "metrics" in values:
                metrics = values["metrics"]
                del values["metrics"]
            else:
                metrics = None
            # Convert the scorer to the new schema
            score = values["scorer"]
            if metrics:
                score["metrics"] = metrics
            score["scorer"] = score["name"]
            values["scores"] = [score]

            # Get rid of the 'scorer' property
            del values["scorer"]

        return values


def dataset_location_for_log(location: str | None) -> str | None:
    """`location` as an eval log records it: an HTTP URL has its credentials redacted.

    Any other location is recorded as given. In a path, or in a URL of another
    protocol (`abfs://container@account/data.csv`), an `@`, `?` or `#` need not
    mean what it does in an HTTP URL.
    """
    if location and is_http_url(location.lower()):
        return redact_url(location)
    return location


class EvalDataset(BaseModel):
    """Dataset used for evaluation."""

    name: str | None = Field(default=None)
    """Dataset name."""

    location: str | None = Field(default=None)
    """Dataset location (file path or remote URL)"""

    @field_serializer("location")
    def _serialize_location(self, location: str | None) -> str | None:
        return dataset_location_for_log(location)

    samples: int | None = Field(default=None)
    """Number of samples in the dataset."""

    sample_ids: list[str] | list[int] | list[str | int] | None = Field(default=None)
    """IDs of samples in the dataset."""

    shuffled: bool | None = Field(default=None)
    """Was the dataset shuffled after reading."""


class EvalMetricDefinition(BaseModel):
    name: str
    """Metric name"""

    options: dict[str, Any] | None = Field(default=None)


class EvalScorer(BaseModel):
    name: str
    """Scorer name"""

    score_name: str | None = Field(default=None)
    """Name of this scorer's scores, if recorded: its key in a dict of scorers passed to `Task` or `score()`, or the name generated for it when appended to a log that records names."""

    options: dict[str, Any] | None = Field(default=None)
    """Scorer arguments"""

    metrics: (
        list[EvalMetricDefinition | dict[str, list[EvalMetricDefinition]]]
        | dict[str, list[EvalMetricDefinition]]
        | None
    ) = Field(default=None)

    metadata: dict[str, Any] | None = Field(default=None)
    """Scorer metadata"""


class EvalRevision(BaseModel):
    """Git revision for evaluation."""

    type: Literal["git"]
    """Type of revision (currently only "git")"""

    origin: str
    """Revision origin server"""

    commit: str
    """Revision commit."""

    dirty: bool | None = Field(default=None)
    """Working tree has uncommitted changes or untracked files."""


class EvalShardEntry(BaseModel):
    """Ledger entry for one shard, as of the merge that last read it."""

    shard: str
    """Name of the shard's directory (`<k>`) in the companion."""

    log: str
    """File name of the shard's current attempt (the newest `.eval` in `<k>/`)."""

    eval_set_id: str | None = Field(default=None)
    """`eval_set_id` of the current attempt."""

    status: EvalStatus
    """Status of the current attempt when it was read."""

    error: EvalError | None = Field(default=None)
    """Error of the current attempt when its status is `error` or `cancelled`."""

    samples: int
    """Number of `(id, epoch)` records the current attempt held when read (all merged)."""

    started_at: UtcDatetimeStr | Literal[""] = Field(default_factory=str)
    """`stats.started_at` of the current attempt."""

    completed_at: UtcDatetimeStr | Literal[""] = Field(default_factory=str)
    """`stats.completed_at` of the current attempt (empty while it runs)."""

    model_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """`stats.model_usage` of the current attempt."""

    role_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """`stats.role_usage` of the current attempt."""

    size: int
    """Size in bytes of the current attempt when it was read."""

    etag: str | None = Field(default=None)
    """ETag of the bytes read (object stores that report one)."""

    mtime: float | None = Field(default=None)
    """Modification time of the current attempt when it was read."""


class EvalShards(BaseModel):
    """Provenance of a merged log: its shards and the ledger of the last merge."""

    selection: Literal["ids", "count", "none"]
    """Form of the intended selection the last merge had; the ids are `eval.dataset.sample_ids`."""

    sample_count: int | None = Field(default=None)
    """Intended selection as a count, when `selection` is `"count"`."""

    ledger: list[EvalShardEntry]
    """One entry per shard with a current attempt, in shard order."""


class EvalSpec(BaseModel):
    """Eval target and configuration."""

    eval_set_id: str | None = Field(default=None)
    """Globally unique id for eval set (if any)."""

    eval_id: str = Field(default_factory=str)
    """Globally unique id for eval."""

    run_id: str = Field(default_factory=str)
    """Unique run id"""

    created: UtcDatetimeStr
    """Time created."""

    task: str
    """Task name."""

    task_id: str = Field(default_factory=str)
    """Unique task id."""

    task_version: int | str = Field(default=0)
    """Task version."""

    task_file: str | None = Field(default=None)
    """Task source file."""

    task_display_name: str | None = Field(default=None)
    """Task display name."""

    task_description: str | None = Field(default=None)
    """Short statement of what the task asks of the agent."""

    task_registry_name: str | None = Field(default=None)
    """Task registry name."""

    task_attribs: dict[str, Any] = Field(default_factory=dict)
    """Attributes of the @task decorator."""

    task_args: dict[str, Any] = Field(default_factory=dict)
    """Arguments used for invoking the task (including defaults)."""

    task_args_passed: dict[str, Any] = Field(default_factory=dict)
    """Arguments explicitly passed by caller for invoking the task."""

    solver: str | None = Field(default=None)
    """Solver name."""

    solver_args: dict[str, Any] | None = Field(default=None)
    """Arguments used for invoking the solver."""

    solver_args_passed: dict[str, Any] | None = Field(default=None)
    """Arguments explicitly passed by caller for invoking the solver."""

    tags: list[str] | None = Field(default=None)
    """Tags associated with evaluation run."""

    dataset: EvalDataset
    """Dataset used for eval."""

    sandbox: SandboxEnvironmentSpec | None = Field(default=None)
    """Sandbox environment type and optional config file."""

    model: str
    """Model used for eval."""

    model_generate_config: GenerateConfigForLog = Field(default_factory=GenerateConfig)
    """Generate config specified for model instance."""

    model_base_url: str | None = Field(default=None)
    """Optional override of model base url"""

    model_args: ModelArgsForLog = Field(default_factory=dict)
    """Model specific arguments."""

    model_roles: dict[str, ModelConfig | list[ModelConfig]] | None = Field(default=None)
    """Model roles (a role bound to a list of models holds a list of configs)."""

    sentinel_endpoints: dict[str, SentinelEndpointConfig] | None = Field(default=None)
    """The endpoints the eval's own host let sentinel monitors call through `Host.fetch`, by name. A sidecar's endpoints are in its record log, not here.

    Experimental: not yet a stable API; may change without notice.
    """

    config: EvalConfig
    """Configuration values for eval."""

    revision: EvalRevision | None = Field(default=None)
    """Source revision of eval."""

    packages: dict[str, str] = Field(default_factory=dict)
    """Package versions for eval."""

    metadata: dict[str, Any] | None = Field(default=None)
    """Additional eval metadata."""

    viewer: ViewerConfig | None = Field(default=None)
    """Log viewer configuration — controls how scanner results are rendered
    in the sidebar. Authored via `Task(viewer=...)`."""

    scorers: list[EvalScorer] | None = Field(default=None)
    """Scorers and args for this eval"""

    metrics: (
        list[EvalMetricDefinition | dict[str, list[EvalMetricDefinition]]]
        | dict[str, list[EvalMetricDefinition]]
        | None
    ) = Field(default=None)
    """metrics and args for this eval"""

    headline_metric: HeadlineMetric | None = Field(default=None)
    """Headline metric declared by the task — which score/metric best summarises
    this eval. Authored via `Task(headline_metric=...)`. When unset, readers fall
    back to the first metric of the first score."""

    shards: EvalShards | None = Field(default=None)
    """Shards merged into this log (merged logs only)."""

    # allow field model_args
    model_config = ConfigDict(protected_namespaces=())

    @field_serializer("model_base_url")
    def _serialize_model_base_url(self, model_base_url: str | None) -> str | None:
        return base_url_for_log(model_base_url)

    def model_post_init(self, __context: Any) -> None:
        # check if deserializing
        is_deserializing = isinstance(__context, dict) and __context.get(
            DESERIALIZING, False
        )

        # Generate eval_id if needed
        if self.eval_id == "":
            if is_deserializing:
                # we want the eval_id to be stable across reads of the eval log so we compose it
                # as a hash that matches the size/apperance of shortuuid-based uuids
                self.eval_id = base57_id_hash(self.run_id + self.task_id + self.created)
            else:
                self.eval_id = uuid()

    @model_validator(mode="before")
    @classmethod
    def read_sandbox_spec(cls: Type["EvalSpec"], values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        return migrate_values(values)


def migrate_values(values: dict[str, Any]) -> dict[str, Any]:
    if "sandbox" in values:
        sandbox = values.get("sandbox")
        if isinstance(sandbox, list):
            values["sandbox"] = SandboxEnvironmentSpec(
                type=sandbox[0], config=sandbox[1]
            )
    if "task_args_passed" not in values:
        values["task_args_passed"] = values.get("task_args", {})
    if "solver_args_passed" not in values:
        values["solver_args_passed"] = values.get("solver_args", {})
    return values


def eval_error(
    exception: BaseException,
    exc_type: Type[Any],
    exc_value: BaseException,
    exc_traceback: TracebackType | None,
) -> EvalError:
    traceback_text, traceback_ansi = format_traceback(
        exc_type, exc_value, exc_traceback
    )

    return EvalError(
        message=exception_message(exception),
        traceback=traceback_text,
        traceback_ansi=traceback_ansi,
    )


class ConnectionLimitChange(BaseModel):
    """Record of an adaptive-connections controller scale change."""

    timestamp: float
    """Unix timestamp (seconds since epoch) of the change."""

    model: str
    """Display name of the model whose connection limit changed (e.g. `openai/gpt-4o`)."""

    old_limit: int
    """Concurrency limit before the change."""

    new_limit: int
    """Concurrency limit after the change."""

    reason: LimitChangeReason
    """Why the change occurred: an adaptive-scaling decision (`slow_start` /
    `steady_state_up` / `rate_limit`) or a `manual` control-channel retune."""


class EvalStats(BaseModel):
    """Timing and usage statistics."""

    started_at: UtcDatetimeStr | Literal[""] = Field(default_factory=str)
    """Evaluation start time. Empty string if eval interrupted before start time set."""

    completed_at: UtcDatetimeStr | Literal[""] = Field(default_factory=str)
    """Evaluation completion time. Recorded when the evaluation ends, including
    when it succeeds, is cancelled, or fails; the viewer and throughput figures
    rely on it. Empty string only if no completion time has been written yet
    (for example, while the evaluation is still running or after an abrupt
    termination before finalization)."""

    model_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """Model token usage for evaluation."""

    role_usage: dict[str, ModelUsage] = Field(default_factory=dict)
    """Model token usage by role for evaluation."""

    connection_limit_history: list[ConnectionLimitChange] = Field(default_factory=list)
    """History of adaptive-connections controller scale changes (empty unless `adaptive_connections` was enabled)."""

    sentinel_stats: dict[str, SentinelEvalStats] | None = Field(default=None)
    """What each sentinel did over the eval, keyed by the sentinel's name: its samples' stats added up, where they are complete.

    Experimental: not yet a stable API; may change without notice.
    """

    # allow field model_usage
    model_config = ConfigDict(protected_namespaces=())


class EvalLog(BaseModel):
    """Evaluation log."""

    # WARNING: The order of these fields is important for the log file format.
    # Do not change the order of these fields without incrementing the version number,
    # updating the log file read/write functionality (such as read_eval_log),
    # and updating the tests.
    version: int = Field(default=2)
    """Eval log file format version."""

    status: EvalStatus = Field(default="started")
    """Status of evaluation (did it succeed or fail)."""

    eval: EvalSpec
    """Eval identity and configuration."""

    plan: EvalPlan = Field(default_factory=EvalPlan)
    """Eval plan (solvers and config)"""

    results: EvalResults | None = None
    """Eval results (scores and metrics)."""

    stats: EvalStats = Field(default_factory=EvalStats)
    """Eval stats (runtime, model usage)"""

    error: EvalError | None = Field(default=None)
    """Error that halted eval (if status=="error")"""

    invalidated: bool = Field(default=False)
    """Whether any samples were invalidated."""

    log_updates: list[LogUpdate] | None = Field(default=None)
    """Post-eval edits to tags and metadata."""

    config_updates: list[ConfigUpdate] | None = Field(default=None)
    """Mid-run configuration changes applied via the control channel (`inspect ctl config`)."""

    total_samples: int | None = Field(default=None)
    """Sample/epoch runs accepted for this attempt, saved when the eval finishes.

    Includes the selected seed runs and runs accepted later, even when they
    never start. Equals ``results.total_samples`` when evaluation results are
    written; later rescoring can change the results count. Does not predict
    what a source adds later. ``None`` means unknown, including logs from
    older versions and running, crashed and recovered logs."""

    tags: list[str] = Field(default_factory=list)
    """Current tags (eval-time + edits). Do not set directly; use edit_eval_log()."""

    metadata: dict[str, Any] = Field(default_factory=dict)
    """Current metadata (eval-time + edits). Do not set directly; use edit_eval_log()."""

    samples: list[EvalSample] | None = Field(default=None)
    """Samples processed by eval."""

    reductions: list[EvalSampleReductions] | None = Field(default=None)
    """Reduced sample values"""

    location: str = Field(default_factory=str, exclude=True)
    """Location that the log file was read from."""

    etag: str | None = Field(default=None, exclude=True)
    """ETag from S3 for conditional writes."""

    model_config = ConfigDict(ser_json_inf_nan="constants")

    @model_validator(mode="after")
    def _validate_tags_and_metadata(self) -> "EvalLog":
        self.recompute_tags_and_metadata()
        return self

    def recompute_tags_and_metadata(self) -> None:
        """Recompute tags and metadata from eval-time values + log_updates."""
        tags = set(self.eval.tags or [])
        metadata = dict(self.eval.metadata or {})
        for update in self.log_updates or []:
            for edit in update.edits:
                if isinstance(edit, TagsEdit):
                    tags -= set(edit.tags_remove)
                    tags |= set(edit.tags_add)
                elif isinstance(edit, MetadataEdit):
                    for key in edit.metadata_remove:
                        metadata.pop(key, None)
                    metadata.update(edit.metadata_set)
        self.tags = sorted(tags)
        self.metadata = metadata

    @model_validator(mode="after")
    def populate_scorer_name_for_samples(self) -> "EvalLog":
        if self.samples and self.results and self.results.scores:
            scorer_name = self.results.scores[0].name
            for sample in self.samples:
                if sample.scores and SCORER_PLACEHOLDER in sample.scores:
                    sample.scores[scorer_name] = sample.scores[SCORER_PLACEHOLDER]
                    del sample.scores[SCORER_PLACEHOLDER]

        return self

    @field_validator("samples", "reductions", mode="before")
    @classmethod
    def _validate_lazy_list(cls, value: object) -> object:
        """Materialize lazy lists before Pydantic reads their list storage."""
        if value is None:
            return value
        from ._recorders.eval import LazyList

        if isinstance(value, LazyList):
            value._ensure_loaded()
        return value

    @field_serializer("samples")
    @classmethod
    def _serialize_samples(
        cls, value: list[EvalSample] | None
    ) -> list[EvalSample] | None:
        """Ensure LazyList is materialized before Pydantic serializes.

        Pydantic v2's Rust serializer accesses the C-level list array directly,
        bypassing Python __len__/__iter__ overrides. For empty LazyList instances
        (not yet loaded), this means Pydantic sees an empty list and never
        triggers the lazy load. Calling _ensure_loaded() here populates the
        underlying C array in-place — no copy needed.
        """
        if value is None:
            return value
        from ._recorders.eval import LazyList

        if isinstance(value, LazyList):
            value._ensure_loaded()
        return value

    @field_serializer("reductions")
    @classmethod
    def _serialize_reductions(
        cls, value: list[EvalSampleReductions] | None
    ) -> list[EvalSampleReductions] | None:
        """Ensure LazyList is materialized before Pydantic serializes."""
        if value is None:
            return value
        from ._recorders.eval import LazyList

        if isinstance(value, LazyList):
            value._ensure_loaded()
        return value

    @model_validator(mode="before")
    @classmethod
    def resolve_sample_reductions(cls: Type["EvalLog"], values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        has_reductions = "reductions" in values
        has_results = values.get("results", None) is not None
        has_sample_reductions = has_results and (
            "sample_reductions" in values["results"]
        )

        if has_sample_reductions and not has_reductions:
            values["reductions"] = values["results"]["sample_reductions"]
        elif has_reductions and (has_results and not has_sample_reductions):
            values["results"]["sample_reductions"] = values["reductions"]
        return values

    def __repr__(self) -> str:
        return to_json_str_safe(
            self.model_dump(
                exclude={"samples", "reductions"},
                exclude_none=True,
                fallback=lambda _: None,
            )
        )


def sort_samples(samples: list[EvalSample]) -> None:
    # convert into string zfilled so order is preserved
    samples.sort(
        key=lambda sample: (
            sample.epoch,
            (sample.id if isinstance(sample.id, str) else str(sample.id).zfill(20)),
        )
    )
