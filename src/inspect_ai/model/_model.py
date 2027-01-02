import abc
import contextlib
import dataclasses
import functools
import hashlib
import json
import logging
import os
import weakref
from contextvars import ContextVar
from copy import copy, deepcopy
from datetime import datetime, timezone
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Literal,
    Mapping,
    NamedTuple,
    Protocol,
    Sequence,
    Type,
    TypeAlias,
    TypeVar,
    cast,
    runtime_checkable,
)

if TYPE_CHECKING:
    from inspect_ai.event._model import ModelEvent
    from inspect_ai.tool import ToolInfo

import anyio
from pydantic import BaseModel
from pydantic_core import to_jsonable_python
from shortuuid import uuid
from tenacity import (
    RetryCallState,
    retry,
)
from tenacity.wait import WaitBaseT

from inspect_ai._sentinel._context import is_agent_generate
from inspect_ai._sentinel._scope import current_origin, solving
from inspect_ai._sentinel._sidecar._act import (
    act_on_judgment,
    continued_reply_changed,
    end_if_terminated,
    refusal_after_error,
    refused_output,
)
from inspect_ai._sentinel._sidecar._judging import (
    count_judging_as_waiting,
    time_of_sends,
)
from inspect_ai._sentinel._sidecar._lookup import (
    SAMPLE_FAILURES,
    UnfinishedCallError,
    request_result,
    unjudged_reply,
)
from inspect_ai._sentinel._sidecar._received import (
    ReceivedCall,
    begin_attempt,
    call_stopped,
    current_receiving,
    receiving_call,
    sending,
)
from inspect_ai._util.constants import (
    DEFAULT_MAX_CONNECTIONS,
    DEFAULT_MAX_CONNECTIONS_BATCH,
    HTTP,
)
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentVideo,
)
from inspect_ai._util.error import PrerequisiteError, exception_message
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai._util.http import status_code_of
from inspect_ai._util.images import UnresolvedMediaError, inline_media_data_uri
from inspect_ai._util.logger import warn_once
from inspect_ai._util.notgiven import NOT_GIVEN, NotGiven
from inspect_ai._util.platform import platform_init
from inspect_ai._util.redact import is_redacted_url, redacted_names
from inspect_ai._util.registry import (
    RegistryInfo,
    is_registry_object,
    registry_find,
    registry_info,
    registry_unqualified_name,
    set_registry_info,
)
from inspect_ai._util.retry import report_http_retry
from inspect_ai._util.rich import format_traceback
from inspect_ai._util.trace import trace_action
from inspect_ai._util.working import (
    ModelAttempts,
    add_sample_wait,
    sample_clock,
    sample_wait,
    sample_working_time,
)
from inspect_ai.model._generate_overrides import generate_config_override_for_attempt
from inspect_ai.model._retry import AUTH_FAILURE_MAX_WAIT, model_retry_config
from inspect_ai.tool import Tool, ToolChoice, ToolFunction, ToolInfo
from inspect_ai.tool._mcp._remote import is_mcp_server_tool
from inspect_ai.tool._tool import ToolSource
from inspect_ai.tool._tool_call import ToolCallModelInputHints
from inspect_ai.tool._tool_def import ToolDef
from inspect_ai.util import concurrency
from inspect_ai.util._json import json_schema_dump
from inspect_ai.util._limit import (
    LimitExceededError,
    UnmeteredCallError,
    check_limits,
    check_message_limit,
    check_usage_reported,
    record_model_cost,
    record_model_usage,
    record_turn,
    token_limit_usage,
    turn_count,
    under_cost_limit,
)
from inspect_ai.util._span import (
    current_agent_span_id,
    current_span_id,
    in_agent_span,
    in_span,
)

from ._agent_message import validate_agent_message
from ._assistant_internal import derive_recorded_functions
from ._cache import (
    CacheEntry,
    CachePolicy,
    cache_fetch,
    cache_model_args_key,
    cache_store,
    epoch,
)
from ._call_tools import (
    copy_tools_info,
    execute_tools,
    prepare_tools,
    snapshot_tools_for_event,
    tool_call_view,
    tools_info_equal,
)
from ._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    logged_json,
)
from ._display import (
    display_conversation_assistant,
    display_conversation_assistant_error,
)
from ._generate_config import (
    GenerateConfig,
    active_generate_config,
    refuse_batch_transient_retries,
    set_active_generate_config,
)
from ._message_ids import content_hash, edited_message, with_edited_id
from ._model_call import ModelCall, as_error_response
from ._model_data.model_data import ModelCost, ModelInfo
from ._model_output import (
    ModelFallback,
    ModelOutput,
    ModelUsage,
    ServedModelUsage,
    usage_input_tokens,
)
from ._response_headers import ResponseHeaders, track_response_headers
from ._stream import (
    ModelStreamObserver,
    NoStreamDataError,
    StreamHandler,
    model_stream_observer,
)
from ._throughput import record_generate, throughput_view
from ._tokens import count_media_tokens, count_text_tokens, count_tokens

logger = logging.getLogger(__name__)


def _validate_model_input_media(messages: Sequence[ChatMessage]) -> None:
    """Require all media to be inline at the model API boundary."""
    for message_index, message in enumerate(messages):
        if isinstance(message.content, str):
            continue
        for content_index, content in enumerate(message.content):
            if isinstance(content, ContentText):
                if (
                    isinstance(content.internal, dict)
                    and "agent_message" in content.internal
                ):
                    validate_agent_message(content.internal["agent_message"])
            elif isinstance(content, ContentImage):
                _validate_inline_media(
                    content.image, "image", message_index, content_index
                )
            elif isinstance(content, ContentAudio):
                _validate_inline_media(
                    content.audio,
                    "audio",
                    message_index,
                    content_index,
                    mime_type_hint=(
                        "audio/mpeg" if content.format == "mp3" else "audio/wav"
                    ),
                )
            elif isinstance(content, ContentVideo):
                _validate_inline_media(
                    content.video,
                    "video",
                    message_index,
                    content_index,
                    mime_type_hint={
                        "mp4": "video/mp4",
                        "mpeg": "video/mpeg",
                        "mov": "video/quicktime",
                    }[content.format],
                )
            elif isinstance(content, ContentDocument):
                _validate_inline_media(
                    content.document,
                    "document",
                    message_index,
                    content_index,
                    mime_type_hint=content.mime_type,
                )


def _validate_inline_media(
    reference: str,
    kind: Literal["image", "audio", "video", "document"],
    message_index: int,
    content_index: int,
    mime_type_hint: str | None = None,
) -> None:
    try:
        inline_media_data_uri(reference, kind, mime_type_hint=mime_type_hint)
    except ValueError as ex:
        message = (
            f"{ex} Invalid model input at message index {message_index}, "
            f"content index {content_index}: non-inline or invalid {kind} content."
        )
        if isinstance(ex, UnresolvedMediaError):
            raise UnresolvedMediaError(message) from ex
        raise ValueError(message) from ex


class GenerateInput(NamedTuple):
    """Input parameters for generate function."""

    input: list[ChatMessage]
    """Chat message input."""

    tools: list[ToolInfo]
    """Tools available for the model to call."""

    tool_choice: ToolChoice | None
    """Directives to the model as to which tools to prefer."""

    config: GenerateConfig
    """Model configuration."""


class _PreparedInput(NamedTuple):
    input: list[ChatMessage]
    tdefs: list[ToolDef]
    tools: list[ToolInfo]
    tool_choice: ToolChoice


@dataclasses.dataclass
class _CallEvent:
    """The `ModelEvent` of a call's latest attempt, held from when the attempt records it.

    The caller has the event on every path, including where `_generate` raises
    after recording it, as on a reply that takes the sample past a limit.
    """

    event: BaseModel | None = None


@dataclasses.dataclass(frozen=True)
class RetryDecision:
    """Classification of a retryable exception for `ModelAPI.should_retry`.

    `should_retry()` may return either a plain `bool` (legacy: any True
    is treated as a generic transient retry) or a `RetryDecision` to
    additionally classify the retry kind for the adaptive concurrency
    controller and separately record any server-suggested wait time.

    `RetryDecision` is truthy iff `retry` is True, so existing callers
    written against the `bool` return (`if api.should_retry(ex): ...`)
    keep working unchanged.

    Use the `no()`, `transient()`, and `rate_limit()` factory methods
    rather than constructing directly.
    """

    retry: bool
    """Whether to retry the request."""

    kind: Literal["rate_limit", "transient"] = "transient"
    """How to account for the retry against the adaptive controller.

    `rate_limit` triggers a scale-down. `transient` (5xx, timeouts,
    network errors) only marks the request as retried so the eventual
    success won't count toward scale-up — it does not shrink the limit.
    """

    retry_after: float | None = None
    """Recommended seconds to wait before retrying, if the server provided one (e.g. via `Retry-After`).

    Exposed and reserved for future use: nothing currently consumes it — it
    affects neither Inspect's retry backoff nor the adaptive concurrency cooldown.
    """

    def __bool__(self) -> bool:
        return self.retry

    def _report(self, model: str | None) -> None:
        if self.retry:
            report_http_retry(kind=self.kind, retry_after=self.retry_after, model=model)

    @classmethod
    def no(cls) -> "RetryDecision":
        """Don't retry."""
        return cls(retry=False)

    @classmethod
    def transient(cls, retry_after: float | None = None) -> "RetryDecision":
        """Retry as a transient error (pauses scale-up but doesn't scale down)."""
        return cls(retry=True, kind="transient", retry_after=retry_after)

    @classmethod
    def rate_limit(cls, retry_after: float | None = None) -> "RetryDecision":
        """Retry as a rate-limit error (scales the adaptive controller down)."""
        return cls(retry=True, kind="rate_limit", retry_after=retry_after)


# Child tasks inherit their caller's request markers. A marker denotes
# ownership only while it is still active on the same client.
_client_request_context: ContextVar[tuple[object, ...]] = ContextVar(
    "model_client_requests", default=()
)


class _ModelClientRequests:
    """Keep a provider's default close/reinitialize out of active requests."""

    def __init__(self) -> None:
        self._active: set[object] = set()
        self._rebuilds = 0
        self._available: anyio.Event | None = None
        self._drained: anyio.Event | None = None

    @property
    def rebuilding(self) -> bool:
        return self._available is not None

    async def wait_available(self) -> None:
        while self._available is not None:
            # A nested request can use the client its parent is already holding.
            if self._in_active_request():
                return
            with sample_wait():
                await self._available.wait()

    def _in_active_request(self) -> bool:
        return not self._active.isdisjoint(_client_request_context.get())

    @contextlib.contextmanager
    def request(self) -> Iterator[None]:
        marker = object()
        token = _client_request_context.set((*_client_request_context.get(), marker))
        self._active.add(marker)
        try:
            yield
        finally:
            self._active.remove(marker)
            _client_request_context.reset(token)
            if not self._active and self._drained is not None:
                self._drained.set()

    @contextlib.asynccontextmanager
    async def rebuild(self) -> AsyncIterator[None]:
        if self._in_active_request():
            raise RuntimeError(
                "Cannot refresh credentials inside an active request on the same model client. "
                "Retry the nested call after the outer request finishes."
            )
        # Stop admitting independent requests until queued rebuilds finish.
        if self._rebuilds == 0:
            self._available = anyio.Event()
            self._drained = anyio.Event() if self._active else None
            self._lock = anyio.Lock()
        self._rebuilds += 1
        try:
            if self._drained is not None:
                with sample_wait():
                    await self._drained.wait()
            async with self._lock:
                yield
        finally:
            self._rebuilds -= 1
            if self._rebuilds == 0:
                assert self._available is not None
                self._available.set()
                self._available = self._drained = None


_constructing_modelapi: ContextVar[tuple[type["ModelAPI"], RegistryInfo] | None] = (
    ContextVar("_constructing_modelapi", default=None)
)


@contextlib.contextmanager
def constructing_modelapi(
    model_type: type["ModelAPI"], info: RegistryInfo
) -> Iterator[None]:
    """Let `ModelAPI.__init__` tag a `model_type` instance with its registry info.

    `@modelapi` tags the instance once it is constructed, but a provider can
    call `model_family()`, which needs the provider's name, before then.
    """
    token = _constructing_modelapi.set((model_type, info))
    try:
        yield
    finally:
        _constructing_modelapi.reset(token)


class ModelAPI(abc.ABC):
    """Model API provider.

    If you are implementing a custom ModelAPI provider your `__init__()`
    method will also receive a `**model_args` parameter that will carry
    any custom `model_args` (or `-M` arguments from the CLI) specified
    by the user. You can then pass these on to the approriate place in
    your model initialisation code (for example, here is what many
    of the built-in providers do with the `model_args` passed to them:
    https://inspect.aisi.org.uk/models.html#model-args)
    """

    _served_context_window: int | None = None
    """Input capacity discovered from this endpoint, independent of the catalog."""

    async def _prepare_context_window(
        self,
        input: list[ChatMessage] | None = None,
        *,
        attempt_timeout: int | None = None,
    ) -> float:
        """Discover the context window and return startup time charged to the attempt."""
        return 0.0

    qualified_model_name: str | None = None
    """Full `provider/model` name (the string `Model.__str__` renders).

    Stamped by `get_model()` right after construction — `model_name` is the
    provider-stripped name, and process registries keyed by model (e.g. the
    throughput registry) need the qualified form. None for a ModelAPI
    constructed outside `get_model()`, in which case such registries simply
    don't attribute this instance's traffic.
    """

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        api_key_vars: list[str] = [],
        config: GenerateConfig = GenerateConfig(),
    ) -> None:
        """Create a model API provider.

        Args:
           model_name (str): Model name.
           base_url (str | None): Alternate base URL for model.
           api_key (str | None): API key for model.
           api_key_vars (list[str]): Environment variables that
              may contain keys for this provider (used for override)
           config (GenerateConfig): Model configuration.
        """
        constructing = _constructing_modelapi.get()
        if constructing is not None and isinstance(self, constructing[0]):
            # only this instance: `__init__` may construct others
            _constructing_modelapi.set(None)
            set_registry_info(self, constructing[1])
        self.model_name = model_name
        self.base_url = base_url
        self.api_key = api_key
        self.api_key_vars = api_key_vars
        self._init_client_requests()
        # Stable pooling identity for connection_key(). Captured from the
        # constructor before _apply_api_key_overrides() runs and never mutated
        # afterwards, so it survives api_key rotation (e.g. a credential hook
        # refreshing self.api_key via initialize()). See connection_key().
        self.initial_api_key = api_key
        self._apply_api_key_overrides()

    def _init_client_requests(self) -> None:
        """Create the tracker before requests, even if client setup is deferred.

        Keep the same tracker across reinitialization so active requests and
        pending rebuilds remain coordinated.
        """
        if not hasattr(self, "_client_requests"):
            self._client_requests = _ModelClientRequests()

    def _apply_api_key_overrides(self) -> None:
        from inspect_ai.hooks._hooks import has_api_key_override, override_api_key

        # apply api key override
        api_key = self.api_key
        for key in self.api_key_vars:
            # if there is an explicit api_key passed then it
            # overrides anything in the environment so use it
            if api_key is not None:
                override = override_api_key(key, api_key)
                if override is not None:
                    api_key = override
            # otherwise look it up in the environment and
            # override it if it has a value
            else:
                value = os.environ.get(key, None)
                if value is not None:
                    override = override_api_key(key, value)
                    if override is not None:
                        os.environ[key] = override
                # When a hook is registered but no API key exists anywhere,
                # still call the hook so it can provide credentials from its
                # own source (e.g. OAuth tokens, vault, etc.)
                elif has_api_key_override():
                    override = override_api_key(key, "")
                    if override is not None:
                        api_key = override

        # set any explicitly specified api key
        self.api_key = api_key

    def initialize(self) -> None:
        """Reinitialize the model API client.

        This can be used to reinitialize the API keys.
        """
        self._apply_api_key_overrides()

    async def refresh_credentials(self) -> None:
        """Refresh credentials after an authentication failure.

        The default waits for ongoing provider requests before rebuilding.
        Providers that can update credentials in place can avoid this wait.
        """
        async with self._client_requests.rebuild():
            # Waiting for the client is cancellable. Once closing starts,
            # finish installing its replacement before admitting other calls.
            with anyio.CancelScope(shield=True):
                await self.aclose()
                self.initialize()
        await anyio.lowlevel.checkpoint_if_cancelled()

    async def aclose(self) -> None:
        """Async close method for closing any client allocated for the model."""
        self.close()

    def close(self) -> None:
        """Sync close method for closing any client allocated for the model."""
        # if this is is called and aclose is implemented by a subclass then
        # raise a runtime error (as this model reuqires async close)
        aclose_method = getattr(self.__class__, "aclose")
        base_aclose_method = getattr(ModelAPI, "aclose")
        if aclose_method != base_aclose_method:
            raise RuntimeError(
                f"{self.__class__.__name__} models require an async close / context manager."
            )

    def canonical_name(self) -> str:
        """Canonical model name for querying results."""
        return self.model_name

    def service_model_name(self) -> str:
        """Model name used by the provider service."""
        return self.model_name

    def input_tokens_name(self) -> str:
        """Model name used for looking up model input tokens."""
        return self.canonical_name()

    def model_family(self) -> str:
        """Model name used only for capability and request-shape detection.

        Returns :attr:`ModelInfo.family` if one has been registered for this
        model via :func:`set_model_info` under the full `provider/model` name,
        the configured name or the canonical name, otherwise falls back to the
        model name sent to the provider service. The returned name must not be
        used as the wire model identifier.
        """
        from inspect_ai.model._model_info import (
            _get_custom_model_info,
            _get_model_info_direct,
        )

        # not `qualified_model_name`, which is unset while `__init__` runs
        if is_registry_object(self, "modelapi"):
            full_name = f"{registry_unqualified_name(self)}/{self.model_name}"
            info = _get_custom_model_info(full_name)
            if info is not None and info.family:
                return info.family

        for name in (self.model_name, self.canonical_name()):
            info = _get_model_info_direct(name)
            if info is not None and info.family:
                return info.family
        return self.service_model_name()

    def cache_write_ttl(self) -> str | None:
        """Prompt-cache TTL billed for cache writes in the current call context.

        Consulted when recording usage after each generate/compact call ("1h"
        bills cache writes at a higher rate than the default 5m). Providers
        that bill cache writes at a TTL-dependent rate override this; the
        TTL may vary per call, so it is a method rather than an attribute.
        """
        return None

    def served_model_usage(self, output: ModelOutput) -> list[ServedModelUsage] | None:
        """Usage of a generate call split by the model that served it.

        Used to price a call that the provider served with a model other than
        the one called (a refusal fallback, a router, or a deployment whose
        name differs from its model). Each entry is priced at the rates of its
        model; if any entry's model has no cost data, the whole call is priced
        at the called model's rates. Return `None` (the default) when the
        called model served the call.

        Args:
           output: Output of the generate call.
        """
        return None

    @abc.abstractmethod
    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        """Generate output from the model.

        Args:
          input: Chat message input (if a `str` is passed it is converted to a `ChatUserMessage`).
          tools: Tools available for the model to call.
          tool_choice: Directives to the model as to which tools to prefer.
          config: Model configuration.

        Returns:
           ModelOutput or tuple[ModelOutput,ModelCall], the latter being
           useful if you want the underlying model API call logged as
           part of the ModelEvent.
        """
        ...

    async def count_tokens(
        self,
        input: str | list[ChatMessage],
        config: GenerateConfig | None = None,
    ) -> int:
        """Estimate token count for input.

        This default implementation uses character-based heuristics for text
        and size-based estimates for media. Model providers can override
        `count_text_tokens()` and `count_media_tokens()` for more accurate results,
        or override this method entirely to use their native token counting APIs.

        Args:
            input: Input to count tokens for.
            config: Optional generation config for provider-specific counting
                (e.g., reasoning parameters that affect token allocation).
        """
        if isinstance(input, str):
            return await self.count_text_tokens(input)
        else:
            return await count_tokens(
                input, self.count_text_tokens, self.count_media_tokens
            )

    async def count_text_tokens(self, text: str) -> int:
        """Estimate tokens from text using tiktoken (o200k_base with 10% buffer).

        Override this method to use model-specific tokenizers.

        Args:
            text: Text to count.
        """
        return count_text_tokens(text)

    async def count_media_tokens(
        self, media: ContentImage | ContentAudio | ContentVideo | ContentDocument
    ) -> int:
        """Estimate tokens for media content (images, audio, video, documents).

        For data URIs, estimates are based on decoded size. For URLs/file paths,
        uses conservative fixed fallbacks. Override this method for provider-specific
        media token calculations.

        Args:
            media: Media content to count tokens for.
        """
        return count_media_tokens(media)

    async def tokenize(self, text: str) -> list[int]:
        """Tokenize text into token IDs using the model's tokenizer.

        Override in providers that support server-side tokenization
        (e.g. vLLM's ``/tokenize`` endpoint).

        Args:
            text: Text to tokenize.

        Returns:
            List of token IDs.

        Raises:
            NotImplementedError: If the provider does not support
                tokenization.
        """
        raise NotImplementedError(f"{type(self).__name__} does not support tokenize().")

    def max_tokens(self) -> int | None:
        """Default max_tokens."""
        return None

    def max_tokens_for_config(self, config: GenerateConfig) -> int | None:
        """Default max_tokens for a given config.

        Args:
           config: Generation config.

        Returns:
           Default maximum tokens for specified configuration.
        """
        return None

    def max_connections(self) -> int:
        """Default max_connections."""
        return DEFAULT_MAX_CONNECTIONS

    def connection_key(self) -> str:
        """Scope for enforcement of max_connections (and adaptive concurrency).

        Two instances of the *same provider* that return the same key share one
        connection pool. This method only needs to distinguish accounts/models
        within a provider; the model layer adds the provider namespace on top
        (see `_connection_pool_key`), so distinct providers never collide even
        when their `connection_key()` values coincide.

        Providers that scope by API key should use `self.initial_api_key` here,
        NOT the live `self.api_key`: the live key can rotate mid-eval (e.g. a
        credential hook refreshing it via `initialize()`), and keying on it
        would discard all learned pool/adaptive state on every rotation.
        ``initial_api_key`` is fixed at construction, so the scope stays stable.
        """
        return "default"

    def _client_endpoint(self) -> str | None:
        """The endpoint the provider's client sends requests to.

        A provider whose SDK client resolves its endpoint (from a default or the
        environment) returns the one the client resolved, so that a base URL
        naming that endpoint and none at all are the same endpoint. Others
        return the base URL given.
        """
        return self.base_url

    def should_retry(self, ex: Exception) -> bool | RetryDecision:
        """Should this exception be retried?

        Returns either a plain `bool` (any True is treated as a transient
        retry by the adaptive controller) or a `RetryDecision` to
        additionally classify the retry as `rate_limit` vs `transient`
        and to pass through any server-suggested `retry_after`. Built-in
        providers return `RetryDecision` so the adaptive controller scales
        only on real rate-limit signals.

        Args:
           ex: Exception to check for retry
        """
        return False

    def retry_wait(self) -> WaitBaseT | None:
        return None

    def is_auth_failure(self, ex: Exception) -> bool:
        """Check if this exception indicates an authentication failure.

        Args:
           ex: Exception to check for authentication failure

        Returns:
           True if this is an authentication error (e.g., 401 Unauthorized)
        """
        return False

    def collapse_user_messages(self) -> bool:
        """Collapse consecutive user messages into a single message."""
        return False

    def collapse_assistant_messages(self) -> bool:
        """Collapse consecutive assistant messages into a single message."""
        return False

    def collapse_system_messages(self) -> bool:
        """Collapse consecutive system messages into a single message."""
        return False

    def tools_required(self) -> bool:
        """Any tool use in a message stream means that tools must be passed."""
        return False

    def supports_remote_mcp(self) -> bool:
        """Does this provider support remote execution of MCP tools?."""
        return False

    def tool_result_images(self) -> bool:
        """Tool results can contain images"""
        return False

    def tool_result_documents(self) -> bool:
        """Tool results can be replayed to the model with documents."""
        return False

    def disable_computer_screenshot_truncation(self) -> bool:
        """Some models do not support truncation of computer screenshots."""
        return False

    def force_reasoning_history(self) -> Literal["none", "all", "last"] | None:
        """Force a specific reasoning history behavior for this provider."""
        return None

    def auto_reasoning_history(self) -> Literal["none", "all", "last"]:
        """Behavior to use for reasoning_history='auto'"""
        return "all"

    def compact_reasoning_history(self) -> bool:
        """Is reasoning history eligible for compation for this provider?"""
        return True

    async def compact(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        """Compact messages using provider-native compaction.

        Some model providers (e.g., OpenAI Codex models) support native context
        compaction, which reduces the token count of a conversation while preserving
        semantic meaning. This is useful for long conversations that approach the
        context window limit.

        Args:
            input: Chat message input (if a `str` is passed it is converted to a `ChatUserMessage`).
            tools: Tools available for the model to call.
            config: Model configuration.
            instructions: Additional instructions to give the model about compaction
                (e.g. "Focus on preserving code snippets, variable names, and technical decisions.")

        Returns:
            A tuple of (compacted_messages, usage) where compacted_messages is a
            list containing a single message with compaction metadata, and usage
            contains token counts for the compaction operation.

        Raises:
            NotImplementedError: For providers without native compaction support.
        """
        raise NotImplementedError(
            f"{self.__class__.__name__} does not support native compaction."
        )

    def _native_compaction_available(self) -> bool:
        """Whether `compact()` makes a request for this model.

        When False, `compact()` raises `NotImplementedError` without making a
        request, and `Model.compact()` calls it without recording a
        `ModelEvent`: `CompactionAuto` tries native compaction at every
        compaction before it falls back. By default, whether the provider
        overrides `compact()`; a provider whose `compact()` refuses some
        models before sending anything overrides this too.
        """
        return getattr(self.compact, "__func__", None) is not ModelAPI.compact


class CompactionNotApplied(NotImplementedError):
    """A provider's compaction request succeeded but compacted nothing.

    Raised by `ModelAPI.compact()` when the provider answered (and billed) the
    request but its response holds no usable compaction, so `Model.compact()`
    can record the response's usage before the error propagates.
    """

    def __init__(self, message: str, usage: ModelUsage | None) -> None:
        super().__init__(message)
        self.usage = usage


class CompactionResponseUnusable(ValueError):
    """A provider's compaction response was billed but holds no compaction.

    A `ValueError`, as such a response raised before its usage was recorded,
    so callers that catch `ValueError` still do. `Model.compact()` records the
    response's usage before the error propagates.
    """

    def __init__(self, message: str, usage: ModelUsage | None) -> None:
        super().__init__(message)
        self.usage = usage


def _check_remote_mcp_approval(tools: Sequence[ToolInfo]) -> None:
    """Refuse remote MCP servers while an approval policy is active.

    The provider runs a remote server's tools during generation, so Inspect never
    sees those calls and cannot approve them. An active policy decides every tool
    call (one it does not match is rejected), so it covers the server's tools too.
    Providers can't honour every decision (Anthropic's MCP connector has no
    approval hook and OpenAI's can't apply `modify`), so the server is refused
    rather than sent with approval waived.
    """
    from inspect_ai.approval._apply import have_tool_approval

    if not have_tool_approval():
        return
    for tool in tools:
        if is_mcp_server_tool(tool):
            name = tool.name.removeprefix("mcp_server_")
            raise RuntimeError(
                f"Remote MCP server '{name}' cannot be used while an approval policy "
                "is active: the model provider would run its tools without approval. "
                'Use execution="local" so its tool calls go through the approval '
                "policy."
            )


def _connection_pool_key(api: ModelAPI) -> str:
    """Provider-namespaced connection-pool key for the model layer.

    Prefixes the provider's `connection_key()` with the provider class so two
    providers serving the same model don't share a pool (e.g. `openai/gpt-5`
    and `azureai/gpt-5`, whose `connection_key()` both reduce to `None:gpt-5`
    when their api keys are elided).
    """
    return f"{type(api).__name__}:{api.connection_key()}"


def model_concurrency_key(api: ModelAPI) -> str:
    """Registry key of the model's generate-concurrency context.

    The single definition of the key under which `_connection_concurrency`
    registers a model's semaphore / adaptive controller — also computed by
    `create_sample_semaphore` to scope a task's `DynamicSampleLimiter` to its
    own model's controller, so the two sides can't drift.
    """
    return f"Model{_connection_pool_key(api)}"


async def ensure_model_controller(model: "Model", config: GenerateConfig) -> None:
    """Create the model's adaptive-connections controller if adaptive is active.

    The controller is normally created lazily inside the model's first
    generate; the run startup calls this ahead of time (before sandbox
    startup, whose image pulls can take minutes) so the control channel can
    observe its controller from the start of the run.

    ``config`` is the task's would-be active generate config; it is composed
    with the model's own config here exactly as ``_resolve_config`` does for
    the active model, so this and the generate path cannot disagree on
    whether adaptive is active or on the controller's bounds. That agreement
    is load-bearing: the registry coalesces on key with first-created bounds
    winning, so a controller created here from a divergent config would
    silently override the bounds generates resolve (and a controller created
    for a model whose generates take the static path would be a phantom —
    reported and "retuned" by ``ctl config`` while gating nothing).

    A no-op for the ``NoModel`` sentinel (nothing will generate) and when the
    composed config says adaptive isn't active (explicit ``max_connections``,
    batch mode, or ``adaptive_connections=False``).
    """
    from inspect_ai.model._providers.none import NoModel
    from inspect_ai.util._concurrency import (
        adaptive_active,
        get_or_create_semaphore,
        resolve_adaptive,
    )

    if isinstance(model.api, NoModel):
        return
    effective = model.config.merge(config)
    if adaptive_active(
        effective.adaptive_connections, effective.max_connections, effective.batch
    ):
        adaptive = resolve_adaptive(effective.adaptive_connections)
        await get_or_create_semaphore(
            str(ModelName(model)),
            adaptive.start,
            model_concurrency_key(model.api),
            True,
            adaptive,
        )


class ConnectionSlot:
    """A held connection-semaphore slot that can be relinquished mid-call.

    Wraps the connection pool's async-CM semaphore with explicit
    acquire/release plus a held flag. ``wait_generate_dispatch`` uses it to
    release the slot while a generate attempt is parked at the hard-pause
    gate and reacquire it before the attempt resumes — a parked call must not
    pin its connection slot, or a held sample's outstanding calls could
    starve the very grader (or sibling task) the pause made room for. The
    held flag makes the owning context's final release safe under any
    interleaving: if a cancellation lands during the reacquire, the slot
    simply is not held and the final release no-ops (never a double release,
    never releasing a slot another call now holds).
    """

    def __init__(self, semaphore: contextlib.AbstractAsyncContextManager[Any]) -> None:
        self._semaphore = semaphore
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    async def acquire(self) -> None:
        """Acquire the slot, tracking the wait as sample waiting time."""
        if not self._held:
            with sample_wait():
                await self._semaphore.__aenter__()
            self._held = True

    async def reacquire(self) -> None:
        """Reacquire after a gate release (the gate reports the wait itself)."""
        if not self._held:
            await self._semaphore.__aenter__()
            self._held = True

    async def release(self) -> None:
        """Release the slot if held (no-op otherwise)."""
        if self._held:
            self._held = False
            await self._semaphore.__aexit__(None, None, None)


@contextlib.asynccontextmanager
async def _held_connection_slot(
    semaphore: contextlib.AbstractAsyncContextManager[Any],
) -> AsyncIterator[ConnectionSlot]:
    """Hold a connection slot for the enclosed block, yielding its handle."""
    slot = ConnectionSlot(semaphore)
    try:
        await slot.acquire()
        yield slot
    finally:
        await slot.release()


class _RetryCredentialRefresh:
    """Refresh immediately before a retry dispatch, using call-local state."""

    def __init__(self, model: "Model") -> None:
        self._model = model
        self._retry_error: BaseException | None = None
        self._refresh_error: Exception | None = None
        self._refresh_interval: tuple[float, float] | None = None

    @property
    def pending(self) -> bool:
        return (
            self._retry_error is not None or self._model.api._client_requests.rebuilding
        )

    @property
    def duration(self) -> float:
        if self._refresh_interval is None:
            return 0.0
        start, end = self._refresh_interval
        return end - start

    def record_retry_wait(self, start: float, end: float) -> None:
        """Record provider retry waits on either side of credential refresh."""
        if self._refresh_interval is not None:
            refresh_start, refresh_end = self._refresh_interval
            add_sample_wait(start, min(end, refresh_start), completed=False)
            start = max(start, refresh_end)
        add_sample_wait(start, end, completed=False)

    def defer(self, ex: BaseException) -> None:
        self._retry_error = ex
        self._refresh_interval = None

    def failed(self, ex: BaseException) -> bool:
        return ex is self._refresh_error

    def should_retry(self, ex: BaseException) -> bool:
        return not self.failed(ex) and self._model.should_retry(ex)

    def is_rate_limit(self, ex: BaseException) -> bool:
        # The public should_retry() returns only a bool, so ask the model's own
        # classifier which kind of retry it was.
        try:
            decision = self._model._retry_decision(ex)
        except Exception as classify_error:
            raise RuntimeError(
                "max_transient_retries needs the model API's should_retry() to "
                "classify each retried error, but it raised an error."
            ) from classify_error
        return decision.kind == "rate_limit"

    async def refresh(self) -> None:
        error, self._retry_error = self._retry_error, None
        requests = self._model.api._client_requests
        if error is not None or requests.rebuilding:
            start = sample_clock()
            try:
                if error is not None:
                    await self._model.before_retry(error)
                await requests.wait_available()
            except Exception as ex:
                # Refresh errors used to escape the retry loop from before_sleep.
                self._refresh_error = ex
                raise
            finally:
                self._refresh_interval = start, sample_clock()


class Model:
    """Model interface.

    Use `get_model()` to get an instance of a model. Model provides an
    async context manager for closing the connection to it after use.
    For example:

    ```python
    async with get_model("openai/gpt-6-luna") as model:
        response = await model.generate("Say hello")
    ```
    """

    api: ModelAPI
    """Model API."""

    config: GenerateConfig
    """Generation config."""

    def __init__(
        self,
        api: ModelAPI,
        config: GenerateConfig,
        model_args: dict[str, Any] | None = None,
    ) -> None:
        """Create a model.

        Args:
           api: Model API provider.
           config: Model configuration.
           model_args: Optional model args
        """
        self.api = api
        self.config = config
        self.model_args = model_args if model_args is not None else {}
        self._cache_instance_key = uuid()
        self._role: str | None = None
        self._explicit_base_url: str | None = None
        self._redacted: list[str] = []

        # state indicating whether our lifetime is bound by a context manager
        self._context_bound = False
        self._closed = False

        # if using the Model API standalone in a notebook this will
        # get hit before score() or eval() so we activate nest_asyncio
        platform_init()

    def __enter__(self: "Model") -> "Model":
        self._context_bound = True
        return self

    async def __aenter__(self: "Model") -> "Model":
        return self.__enter__()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if not self._closed:
            self.api.close()
            self._closed = True

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if not self._closed:
            await self.api.aclose()
            self._closed = True

    @property
    def name(self) -> str:
        """Model name."""
        return self.api.model_name

    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup."""
        return self.api.canonical_name()

    def input_tokens_name(self) -> str:
        """Model name used for looking up model input tokens."""
        return self.api.input_tokens_name()

    @property
    def explicit_base_url(self) -> str | None:
        """Base URL explicitly provided by the user (not resolved from env/defaults)."""
        return self._explicit_base_url

    @property
    def role(self) -> str | None:
        """Model role."""
        return self._role

    def _set_role(self, role: str) -> None:
        self._role = role

    def __str__(self) -> str:
        return f"{ModelName(self)}"

    async def generate(
        self,
        input: str | list[ChatMessage],
        tools: Sequence[Tool | ToolDef | ToolInfo | ToolSource] | ToolSource = [],
        tool_choice: ToolChoice | None = None,
        config: GenerateConfig = GenerateConfig(),
        cache: bool | CachePolicy | NotGiven = NOT_GIVEN,
        on_stream: StreamHandler | None = None,
    ) -> ModelOutput:
        """Generate output from the model.

        Args:
          input: Chat message input (if a `str` is passed it is converted
            to a `ChatMessageUser`).
          tools: Tools available for the model to call.
          tool_choice: Directives to the model as to which tools to prefer.
          config: Model configuration.
          cache: Caching behavior for generate responses (defaults to no caching).
          on_stream: Optional async callback receiving incremental
            `StreamEvent`s (text / reasoning / tool-call deltas, plus retry
            boundaries) while the response streams — a side-channel for UI
            display; the final result is still the returned `ModelOutput`.
            Passing a callback is itself a request to stream: providers
            that support streaming stream the response without any
            provider-level streaming flag (an explicit provider streaming
            opt-out still wins). Providers or calls that don't stream
            never invoke it (a cache hit, for example, produces no
            content deltas — though a cache hit on a retry attempt still
            delivers the retry boundary), and the callback is best treated
            as display-only: on retry a `StreamRetryEvent` signals that
            deltas received so far belong to a failed attempt and should
            be discarded. A callback that raises never fails the model
            call: the exception is logged and the callback is detached
            for the remainder of that call (the next call tries it
            again).

        Returns:
           ModelOutput
        """
        _check_checkpoint_source_restored()

        # if we have a TaskState then update the epoch. without this, it's possible
        # we'd cache the same response for every single epoch
        from inspect_ai.solver._task_state import sample_state

        state = sample_state()
        if state is not None:
            epoch.set(state.epoch)

        # if we are the default model then update the displayed message count
        is_active_model = self == active_model()
        if is_active_model:
            set_total_messages(input)

        # check message limit, raise exception if we're already at the limit to prevent
        # a wasteful generate()
        conversation_length = len(input) if isinstance(input, list) else 1
        check_message_limit(conversation_length, raise_for_equal=True)

        # resolve config
        config = self._resolve_config(config)
        self._refuse_redacted_credentials(config)
        refuse_batch_transient_retries(config)

        # resolve cache (prefer arg, fall back to config)
        if isinstance(cache, NotGiven):
            if config.cache is not None:
                cache = config.cache
            else:
                cache = False

        # provide max_tokens from the model api if required
        if config.max_tokens is None:
            config.max_tokens = self.api.max_tokens_for_config(config)
            if config.max_tokens is None:
                config.max_tokens = self.api.max_tokens()

        # normalize input to chat
        if isinstance(input, str):
            input = [ChatMessageUser(content=input)]

        # insert any system message provided in config
        if config.system_message:
            input = [_configured_system_message(config.system_message)] + input

        prepared = await self._prepare_input(input, tools, tool_choice, config)

        with _model_event_sink_span(prepared.input):
            return await self._generate_prepared(prepared, config, cache, on_stream)

    async def _generate_prepared(
        self,
        prepared: "_PreparedInput",
        config: GenerateConfig,
        cache: bool | CachePolicy | NotGiven,
        on_stream: StreamHandler | None,
    ) -> ModelOutput:
        # the uuid of this generate's first ModelEvent, minted before the
        # sentinel runs so that its generate stages are identified by it
        generate_id = uuid()

        # outside the connection slot, since a monitor may call this model too
        generate_step = None
        if is_agent_generate():
            from inspect_ai._sentinel._dispatch import sentinel_before_generate

            generate_step = await sentinel_before_generate(
                generate_id=generate_id,
                model=str(self),
                input=prepared.input,
                tools=prepared.tools,
                tool_choice=prepared.tool_choice,
                config=config,
            )

        # after an in-process sentinel, which judges a request before the
        # proxy does; a cached reply would skip the sidecar's judging
        from inspect_ai._sentinel._sidecar._call import sidecar_call

        through_sidecar = await sidecar_call(self)
        if through_sidecar is not None:
            config = through_sidecar.config(config)
            if cache:
                warn_once(
                    logger,
                    "Inspect's model output cache is bypassed for an agent's model "
                    "calls that go through a sentinel sidecar, so that the sidecar "
                    "judges each one. Other model calls, such as a scorer's, follow "
                    "their own cache settings. The provider's own prompt caching is "
                    "unaffected.",
                )
            cache = False

        # enforce concurrency limits
        start_time = datetime.now(timezone.utc)
        working_start = sample_working_time()
        # a refusal the sample fails on, which a call through a sidecar raises
        # only once the sidecar's judgment of it is in
        refused = False
        # a call through a sidecar leaves its attempts to be committed here,
        # once the sidecar has said how long it spent judging the call
        attempts = ModelAttempts() if through_sidecar is not None else None
        # the call's event, which the sidecar's judging time is taken out of
        # even where `_generate` raises after recording it
        call_event = _CallEvent() if through_sidecar is not None else None
        judged_for = 0.0
        receiving: ReceivedCall | None = None
        event: BaseModel | None = None
        try:
            async with self._connection_concurrency(config) as connection:
                # generate
                with (
                    receiving_call(
                        through_sidecar.sidecar,
                        through_sidecar.registration,
                        through_sidecar.mode,
                        prepared.input,
                        config.timeout,
                        connection,
                        _bridged(),
                    )
                    if through_sidecar is not None
                    else contextlib.nullcontext()
                ) as receiving:
                    try:
                        output, event = await self._generate(
                            prepared=prepared,
                            config=config,
                            cache=cache,
                            connection=connection,
                            on_stream=on_stream,
                            event_uuid=generate_id,
                            attempts=attempts,
                            call_event=call_event,
                        )
                    except LimitExceededError:
                        # The sidecar judged the reply before Inspect counted its
                        # usage, and keeps what it saw, so what it decided is
                        # recorded, though the sample ends on the limit before
                        # any of it is acted on. Its usage was counted already.
                        if receiving is not None and through_sidecar is not None:
                            from inspect_ai._sentinel._sidecar._events import (
                                record_reports_past_limit,
                            )

                            await record_reports_past_limit(
                                receiving, through_sidecar.sidecar, generate_id
                            )
                        raise
                    except (TerminateSampleError, ModelRefusalError):
                        # Inspect's own outcomes, never a provider's error: a
                        # refusal that reached one was acted on and counted there
                        raise
                    except Exception as ex:
                        if receiving is None:
                            raise
                        # an error Inspect stopped retrying may still have been
                        # a refusal for a sidecar's decision
                        from inspect_ai._sentinel._sidecar._events import (
                            count_billed_usage_then_record,
                        )

                        sidecar = (
                            through_sidecar.sidecar
                            if through_sidecar is not None
                            else None
                        )
                        try:
                            recovered = await refusal_after_error(
                                receiving, str(self), ex, _bridged()
                            )
                        except Exception as failed:
                            if isinstance(failed, UnfinishedCallError):
                                # a call Inspect can't finish still has what
                                # the sidecar decided of the request it failed
                                # at recorded: a refusal of a continued reply,
                                # or what a person approved of a later request
                                record = receiving.judgment is not None
                            elif isinstance(failed, SAMPLE_FAILURES):
                                # the sample fails on a call the sidecar
                                # couldn't judge, and the log says which
                                # stages it didn't
                                record = receiving.stopped_by is None
                            else:
                                # any other error: a refusal's decisions
                                # are recorded
                                decided = receiving.judgment
                                record = (
                                    decided is not None and decided.outcome == "reject"
                                )
                            # the call fails, but the requests of it that the
                            # provider answered, and one it refused, were
                            # billed, and count
                            count_billed_usage_then_record(
                                self,
                                receiving,
                                sidecar,
                                generate_id,
                                record=record,
                                record_past_limit=record,
                            )
                            raise
                        # The reply the sidecar refused was billed: its usage
                        # counts, as a model call's does in process. A refusal
                        # that stands as the error, as a bridged agent's does,
                        # still has its decisions recorded. One the agent is
                        # handed has them recorded as its turn is acted on,
                        # which a limit its usage crosses comes before.
                        count_billed_usage_then_record(
                            self,
                            receiving,
                            sidecar,
                            generate_id,
                            record=recovered is None,
                            record_past_limit=True,
                        )
                        if recovered is None:
                            raise
                        output, event = recovered, None

                # update the most recent ModelEvent with the actual start/completed
                # times as well as a computation of working time (events are
                # created _after_ the call to _generate, potentially in response
                # to retries, so they need their timestamp updated so it accurately
                # reflects the full start/end time which we know here)
                from inspect_ai.event._model import ModelEvent
                from inspect_ai.log._transcript import transcript

                # a refusal recovered after the error has no event of its own: the
                # call's event records the error
                if event is not None:
                    assert isinstance(event, ModelEvent)
                    event.timestamp = start_time
                    event.working_start = working_start
                    completed = datetime.now(timezone.utc)
                    event.completed = completed
                    event.working_time = (
                        output.time
                        if output.time is not None
                        else (completed - start_time).total_seconds()
                    )

                    # re-emit so subscribers (e.g. the sample buffer, which
                    # serializes a snapshot at emission time) pick up the timing
                    # fields set above
                    transcript()._event_updated(event)

                # before a refusal is raised, which carries this same output
                observer = _generation_observer.get()
                if observer is not None:
                    observer(output, event)

                # fail the sample on a refusal if requested. Raised here, after the
                # ModelEvent is complete (so the transcript shows the refusal and
                # then the error) and after usage/refusal accounting has run.
                refused = bool(
                    config.fail_on_refusal
                    and not output.empty
                    and output.stop_reason == "content_filter"
                )
                if refused and through_sidecar is None:
                    raise ModelRefusalError(output, str(self), self.role)

            # what the sidecar decided of the call, which a reply never carries:
            # asked after every call through it, unless a refusal was already asked
            from inspect_ai._sentinel._sidecar._events import record_sidecar_reports

            judgment = None
            if through_sidecar is not None and receiving is not None:
                looked = receiving.looked
                if looked is None:
                    looked = await request_result(receiving, replied=True)
                if looked.state == "decided" and looked.judgment is not None:
                    judgment = looked.judgment
                else:
                    record_sidecar_reports(
                        receiving, looked, through_sidecar.sidecar, generate_id
                    )
                    unjudged_reply(looked, through_sidecar.mode, receiving.request_id)

            # before an in-process sentinel, which judges the reply after the
            # proxy did
            if (
                judgment is not None
                and through_sidecar is not None
                and receiving is not None
                and receiving.looked is not None
            ):
                if continued_reply_changed(receiving, judgment, _bridged()):
                    from inspect_ai._sentinel._sidecar._review import (
                        CONTINUED_REPLY_CHANGED,
                    )

                    record_sidecar_reports(
                        receiving,
                        receiving.looked,
                        through_sidecar.sidecar,
                        generate_id,
                    )
                    raise UnfinishedCallError(CONTINUED_REPLY_CHANGED)
                output = act_on_judgment(judgment, output, _bridged())
                if event is not None:
                    from inspect_ai.log._transcript import transcript

                    # The proxy hands Inspect the turn with the sidecar's decisions
                    # applied. The event records the model's turn as the eval
                    # holds it, which act_on_judgment put back, as an in-process
                    # sentinel leaves it, with the calls taken out redacted.
                    event.output = _snapshot_output(output)
                    transcript()._event_updated(event)
                record_sidecar_reports(
                    receiving, receiving.looked, through_sidecar.sidecar, generate_id
                )
                end_if_terminated(judgment, output, _bridged())
        finally:
            if receiving is not None and through_sidecar is not None:
                from inspect_ai._sentinel._sidecar._events import (
                    record_cancelled_call,
                    record_earlier_requests,
                )
                from inspect_ai._sentinel._sidecar._review import log_reviews

                record_cancelled_call(receiving, through_sidecar.sidecar, generate_id)
                # of a call that ended before its reports were written
                record_earlier_requests(receiving, through_sidecar.sidecar, generate_id)
                log_reviews(receiving)
            if attempts is not None:
                judged_for = count_judging_as_waiting(
                    receiving,
                    attempts,
                    call_event.event if call_event is not None else None,
                )
                attempts.commit()
        if judged_for and output.time is not None:
            output.time = max(output.time - judged_for, 0.0)

        # a call through a sidecar fails on its refusal once the judgment is
        # recorded and acted on, so a sentinel's terminate comes first
        if refused:
            raise ModelRefusalError(output, str(self), self.role)

        if generate_step is not None:
            from inspect_ai._sentinel._dispatch import sentinel_after_generate

            await sentinel_after_generate(generate_step, output, generate_id)

        return output

    async def generate_loop(
        self,
        input: str | list[ChatMessage],
        tools: Sequence[Tool | ToolDef | ToolSource] | ToolSource = [],
        config: GenerateConfig = GenerateConfig(),
        cache: bool | CachePolicy | NotGiven = NOT_GIVEN,
        on_stream: StreamHandler | None = None,
    ) -> tuple[list[ChatMessage], ModelOutput]:
        """Generate output from the model, looping as long as the model calls tools.

        Similar to `generate()`, but runs in a loop resolving model tool calls.
        The loop terminates when the model stops calling tools. The final `ModelOutput`
        as well the message list for the conversation are returned as a tuple.

        Args:
          input: Chat message input (if a `str` is passed it is converted
            to a `ChatMessageUser`).
          tools: Tools available for the model to call.
          config: Model configuration.
          cache: Caching behavior for generate responses (defaults to no caching).
          on_stream: Optional async callback receiving incremental
            `StreamEvent`s (see `generate()`). Invoked for each generate
            call in the loop; attempt numbers in `StreamRetryEvent`s are
            per-call, not cumulative across the loop.

        Returns:
           Tuple of list[ChatMessage], ModelOutput
        """
        # initialise messages
        input = [ChatMessageUser(content=input)] if isinstance(input, str) else input
        messages = copy(input)
        while True:
            # call model
            output = await self.generate(
                input=messages,
                tools=tools,  # type:ignore[arg-type]
                config=config,
                cache=cache,
                on_stream=on_stream,
            )

            # append to new messages
            messages.append(output.message)

            # make tool calls or terminate if there are none
            if output.message.tool_calls:
                tools_messages, tools_output = await execute_tools(
                    messages, tools, config.max_tool_output
                )
                messages.extend(tools_messages)
                if tools_output is not None:
                    output = tools_output
            else:
                return messages[len(input) :], output

    async def count_tokens(
        self,
        input: str | list[ChatMessage],
        config: GenerateConfig | None = None,
    ) -> int:
        """Estimate token count for input.

        Args:
           input: Input to count tokens for.
           config: Optional generation config for provider-specific counting
               (e.g., reasoning parameters that affect token allocation).
        """
        if not isinstance(input, str):
            _validate_model_input_media(input)

        config = self._resolve_config(config)
        self._refuse_redacted_credentials(config)

        attempts = ModelAttempts()
        retry_refresh = _RetryCredentialRefresh(self)

        # Retry handler for token counting (429/timeouts retried with the
        # same backoff as `generate`). Count-token calls still need a
        # concurrency bound -- a caller can fan out many counts inside one
        # sample -- but token counting hits a different provider rate-limit
        # bucket than inference, so it gets its own pool rather than sharing
        # the generate() connection limiter.
        @retry(
            **model_retry_config(
                self.api.model_name,
                self.config.max_retries,
                self.config.timeout,
                retry_refresh.should_retry,
                retry_refresh.defer,
                functools.partial(
                    log_model_retry,
                    qualified_model_name=self.api.qualified_model_name,
                    is_auth_failure=self.api.is_auth_failure,
                ),
                sample_waits=True,
                wait=self.api.retry_wait(),
                is_auth_failure=self.api.is_auth_failure,
                qualified_model_name=self.api.qualified_model_name,
                attempts=attempts,
                record_attempt_wait=retry_refresh.record_retry_wait,
                max_transient_retries=self.config.max_transient_retries,
                is_rate_limit=retry_refresh.is_rate_limit,
            )
        )
        async def _count_tokens_retried(
            input: str | list[ChatMessage], config: GenerateConfig | None
        ) -> int:
            await retry_refresh.refresh()
            with self.api._client_requests.request(), attempts.attempt():
                return await self.api.count_tokens(input, config)

        async def _count_tokens(
            input: str | list[ChatMessage], config: GenerateConfig | None
        ) -> int:
            try:
                return await _count_tokens_retried(input, config)
            finally:
                attempts.commit()

        model_name = ModelName(self)
        key = f"ModelCountTokens({_connection_pool_key(self.api)})"

        from inspect_ai.log._samples import cleared_retry_wait
        from inspect_ai.util._concurrency import (
            AdaptiveConcurrencyController,
            _active_controller,
            _request_had_retry,
            adaptive_active,
            resolve_adaptive,
        )

        # Adaptive path mirrors `_connection_concurrency`: the count pool gets
        # its own controller (kept distinct from generate's by the key above)
        # that shrinks on count-endpoint 429s and grows past the static cap
        # when the endpoint allows, so the bound learns the endpoint's real
        # capacity instead of a fixed number that re-creates queueing.
        if adaptive_active(
            config.adaptive_connections, config.max_connections, config.batch
        ):
            adaptive = resolve_adaptive(config.adaptive_connections)
            async with concurrency(
                f"{model_name}_count_tokens",
                adaptive.start,
                key,
                adaptive=adaptive,
                visible=False,
            ) as sem:
                if not isinstance(sem, AdaptiveConcurrencyController):
                    with cleared_retry_wait():
                        return await _count_tokens(input, config)
                token_c = _active_controller.set(sem)
                token_r = _request_had_retry.set(False)
                try:
                    with cleared_retry_wait():
                        result = await _count_tokens(input, config)
                    # counts are never cached, so a retry-free call always
                    # exercised the endpoint and counts as a clean success
                    if not _request_had_retry.get():
                        sem.notify_success()
                    return result
                finally:
                    _active_controller.reset(token_c)
                    _request_had_retry.reset(token_r)

        # static fallback (explicit max_connections or batch mode)
        async with concurrency(f"{model_name}_count_tokens", 10, key, visible=False):
            with cleared_retry_wait():
                return await _count_tokens(input, config)

    async def count_tool_tokens(self, tools: Sequence[ToolInfo]) -> int:
        """Count tokens for tool definitions.

        Args:
            tools: List of tool definitions.

        Returns:
            Total token count for all tool definitions.
        """
        # create a message with the tool tokens embedded and count that
        tool_json = ""
        for tool in tools:
            tool_json += json.dumps(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": json_schema_dump(tool.parameters),
                    },
                }
            )
        return await self.count_tokens([ChatMessageUser(content=tool_json)])

    async def compact(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        """Compact messages using provider-native compaction.

        Delegates to the model provider's native compaction API when available.
        Automatically tracks token usage and enforces token and cost limits.
        Once a token, cost or turn limit has been reached, the call is refused
        before it reaches the provider. Compaction counts no turn. Under a
        cost limit, compaction whose provider reports no usage fails.

        Each attempt is recorded as a `ModelEvent` with `origin="compaction"`
        (inside a scorer, approver or other region whose origin is fixed, the
        region's origin), as a summary compaction's generate is, so the
        transcript's model events account for the call's usage. The event's
        output holds only usage and time: what the provider returned is not an
        assistant turn, so it is left to the event's `call`, and readers that
        rebuild the conversation from model events do not take it for one. A
        response that compacted nothing (`CompactionNotApplied`, or
        `CompactionResponseUnusable` for a response with no compaction) has its
        usage recorded before the error propagates. A provider that cannot make
        a native compaction request for the model (it does not implement
        `ModelAPI.compact()`, or an OpenAI model is not on the Responses API)
        makes no request and records no event.

        Args:
          input: Chat message input (if a `str` is passed it is converted to a `ChatUserMessage`).
          tools: Tools available for the model to call.
          instructions: Additional instructions to give the model about compaction
               (e.g. "Focus on preserving code snippets, variable names, and technical decisions.")

        Returns:
          A tuple of (compacted_messages, usage) where compacted_messages is
          a list of compacted messages and usage contains token counts.

        Raises:
            NotImplementedError: For providers without native compaction support.
        """
        _check_checkpoint_source_restored()

        _validate_model_input_media(input)
        config = self._resolve_config(None)
        self._refuse_redacted_credentials(config)
        refuse_batch_transient_retries(config)

        if not self.api._native_compaction_available():
            # raises the provider's NotImplementedError
            return await self.api.compact(input, tools, config, instructions)

        # provide max_tokens from the model api if required (same as generate)
        if config.max_tokens is None:
            config.max_tokens = self.api.max_tokens_for_config(config)
            if config.max_tokens is None:
                config.max_tokens = self.api.max_tokens()

        model_name = ModelName(self)
        key = f"ModelCompact({_connection_pool_key(self.api)})"

        # Local import: model is imported very early and the pause gate is
        # only consulted per attempt (see wait_generate_dispatch's fast path).
        from inspect_ai._control.pause import wait_generate_dispatch
        from inspect_ai._sentinel._scope import sentinel_scope
        from inspect_ai.event._model import ModelEvent
        from inspect_ai.hooks._hooks import emit_model_usage
        from inspect_ai.hooks._legacy import send_telemetry_legacy
        from inspect_ai.log._samples import (
            cleared_retry_wait,
            track_active_model_event,
        )
        from inspect_ai.util._concurrency import get_or_create_semaphore

        async def record_usage(
            usage: ModelUsage | None, elapsed: float, event: ModelEvent
        ) -> None:
            record_and_check_model_usage(self, usage, role=self.role)
            if usage is not None:
                await emit_model_usage(
                    model_name=str(self),
                    usage=usage,
                    call_duration=elapsed,
                    retries=event.retries or 0,
                    event_id=event.uuid,
                )
                await send_telemetry_legacy(
                    "model_usage",
                    json.dumps(dict(model=str(self), usage=usage.model_dump())),
                )

        compact_sem = await get_or_create_semaphore(
            f"{model_name}_compact", 10, key, False
        )
        async with _held_connection_slot(compact_sem.semaphore) as slot:
            attempts = ModelAttempts()
            retry_refresh = _RetryCredentialRefresh(self)

            @retry(
                **model_retry_config(
                    self.api.model_name,
                    self.config.max_retries,
                    self.config.timeout,
                    retry_refresh.should_retry,
                    retry_refresh.defer,
                    functools.partial(
                        log_model_retry,
                        qualified_model_name=self.api.qualified_model_name,
                        is_auth_failure=self.api.is_auth_failure,
                    ),
                    sample_waits=True,
                    wait=self.api.retry_wait(),
                    is_auth_failure=self.api.is_auth_failure,
                    qualified_model_name=self.api.qualified_model_name,
                    attempts=attempts,
                    record_attempt_wait=retry_refresh.record_retry_wait,
                    max_transient_retries=self.config.max_transient_retries,
                    is_rate_limit=retry_refresh.is_rate_limit,
                )
            )
            async def _compact(
                messages: list[ChatMessage],
            ) -> tuple[list[ChatMessage], ModelOutput, float, ModelEvent]:
                await wait_generate_dispatch(self, slot)
                await retry_refresh.refresh()
                # a concurrent call can reach a limit while this one waits for
                # its slot, the pause gate, a retry or a caller's lock
                _check_limits_before_dispatch(self)

                complete, event = self._record_model_interaction(
                    input=messages,
                    tools=tools,
                    tool_choice="none",
                    config=config,
                    cache=None,
                    # no placeholder assistant message: from its first
                    # emission the event is not a turn, and a failed attempt
                    # has no message
                    pending_output=ModelOutput(model=str(self)),
                )
                assert isinstance(event, ModelEvent)
                time_start = sample_clock()
                calls: list[ModelCall] = []
                try:
                    with (
                        trace_action(logger, "Model", f"compact ({str(self)})"),
                        self.api._client_requests.request(),
                        attempts.attempt(),
                        track_active_model_event(event) as calls,
                    ):
                        compacted, usage = await self.api.compact(
                            messages, tools, config, instructions
                        )
                        # a reply without usage under a cost limit fails the
                        # attempt, as in generate()
                        check_usage_reported(self, usage)
                except Exception as ex:
                    elapsed = sample_clock() - time_start
                    billed = (
                        ex.usage
                        if isinstance(
                            ex, (CompactionNotApplied, CompactionResponseUnusable)
                        )
                        else None
                    )
                    if billed is not None:
                        event.output = ModelOutput(
                            model=str(self), usage=billed, time=elapsed
                        )
                    call = calls[-1] if calls else None
                    if call is not None:
                        # a billed failure has the provider's response, which
                        # alone doesn't mark the call failed; error calls are
                        # logged whatever `log_model_api` keeps
                        call.error = True
                    complete(ex, call)
                    if billed is not None:
                        await record_usage(billed, elapsed, event)
                    raise
                except anyio.get_cancelled_exc_class():
                    if event.pending:
                        complete(RuntimeError("model call cancelled"), None)
                    raise

                elapsed = sample_clock() - time_start
                output = ModelOutput(model=str(self), usage=usage, time=elapsed)
                event.completed = datetime.now(timezone.utc)
                event.working_time = elapsed
                complete(output, calls[-1] if calls else None)
                return compacted, output, elapsed, event

            # Call compact with retry handling
            with cleared_retry_wait(), sentinel_scope("compaction", final=True):
                try:
                    compacted_messages, output, elapsed, event = await _compact(input)
                finally:
                    attempts.commit()

            # checked also without usage: a concurrent call may have taken a
            # limit past its budget
            await record_usage(output.usage, elapsed, event)
            return compacted_messages, output.usage

    async def _prepare_input(
        self,
        input: list[ChatMessage],
        tools: Sequence[Tool | ToolDef | ToolInfo | ToolSource] | ToolSource,
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> "_PreparedInput":
        # default to 'auto' for tool_choice (same as underlying model apis)
        tool_choice = tool_choice if tool_choice is not None else "auto"

        prepared_tools = await prepare_tools(tools)
        tdefs = prepared_tools.tdefs
        base_tools = prepared_tools.base_tools

        # raise error if we don't support remote_mcp and we have an mcp server
        if not self.api.supports_remote_mcp():
            for tool in base_tools:
                if is_mcp_server_tool(tool):
                    raise RuntimeError(
                        f"Remote MCP execution is not supported for {self}. "
                        + 'Please use "local" execution instead.'
                    )

        _check_remote_mcp_approval(base_tools)

        base_tools, tool_choice = tools_for_tool_choice(
            self.api, base_tools, tool_choice
        )

        # handle reasoning history
        input = resolve_reasoning_history(input, config, self.api)

        # apply any tool model_input handlers
        input = resolve_tool_model_input(
            tdefs,
            input,
            ToolCallModelInputHints(
                disable_computer_screenshot_truncation=self.api.disable_computer_screenshot_truncation()
            ),
        )

        extract_types: list[type] = []
        if not self.api.tool_result_images():
            extract_types.append(ContentImage)
        if not self.api.tool_result_documents():
            extract_types.append(ContentDocument)
        if extract_types:
            input = tool_result_media_as_user_message(input, tuple(extract_types))

        input = collapse_consecutive_messages_for_api(input, self.api)
        _validate_model_input_media(input)
        return _PreparedInput(input, tdefs, base_tools, tool_choice)

    async def _generate(
        self,
        prepared: "_PreparedInput",
        config: GenerateConfig,
        cache: bool | CachePolicy | NotGiven = NOT_GIVEN,
        connection: ConnectionSlot | None = None,
        on_stream: StreamHandler | None = None,
        event_uuid: str | None = None,
        attempts: ModelAttempts | None = None,
        call_event: _CallEvent | None = None,
    ) -> tuple[ModelOutput, BaseModel]:
        """Generate, retrying as the model's retry config says.

        Args:
            prepared: The prepared input, tools and tool choice.
            config: Generation configuration.
            cache: Caching behavior.
            connection: The connection slot the call holds.
            on_stream: Handler for streamed output.
            event_uuid: The `uuid` for the first attempt's `ModelEvent`.
            attempts: The call's attempts, when the caller commits them, as a
                call through a sentinel sidecar's does once the sidecar has
                said how long it spent judging the call. Otherwise the
                attempts are made and committed here.
            call_event: Set to each attempt's `ModelEvent` as soon as it is
                recorded, for a caller that needs the event when this raises.
        """
        from inspect_ai.event._model import ModelEvent
        from inspect_ai.hooks._hooks import (
            emit_before_model_generate,
            emit_model_cache_usage,
            emit_model_usage,
            get_all_hooks,
        )
        from inspect_ai.hooks._legacy import send_telemetry_legacy
        from inspect_ai.log._refusal import report_refusal
        from inspect_ai.log._samples import (
            cleared_retry_wait,
            track_active_model_event,
        )
        from inspect_ai.log._tamper_evident import store_boundary
        from inspect_ai.model._model_config import model_args_without_auth

        input, tdefs, base_tools, tool_choice = prepared

        # resolve cache policy
        if isinstance(cache, NotGiven):
            cache_policy: bool | CachePolicy | None = config.cache
        else:
            cache_policy = cache
        hooks_enabled = any(hook.enabled() for hook in get_all_hooks())
        cache_mode: Literal["write"] | None = "write" if cache_policy else None

        # stream observer for this generate call: installed around each
        # provider attempt so provider streaming loops can report chunks; it
        # spans attempts so it can emit retry boundaries to `on_stream`
        # (see ModelStreamObserver). Partial-output snapshots are suppressed
        # when a ModelEventSink is installed: the pending event is routed to
        # the sink rather than emitted to the transcript, so notifying the
        # transcript of updates would insert a phantom pending event into its
        # sidecar and realtime buffer.
        stream_observer = ModelStreamObserver(
            model=str(self),
            on_stream=on_stream,
            publish_partial=_model_event_sink.get() is None,
        )

        # Local import: model is imported very early and the pause gate is
        # only consulted per attempt (see wait_generate_dispatch's fast path).
        from inspect_ai._control.pause import wait_generate_dispatch

        commit = attempts is None
        if attempts is None:
            attempts = ModelAttempts()

        # the first attempt's event takes event_uuid; a retry's mints its own
        first_uuid = [event_uuid]

        def attempt_uuid() -> str | None:
            minted, first_uuid[0] = first_uuid[0], None
            return minted

        # the last response received (served or from the cache), whose model
        # fallback is recorded once below, also when the check after it raises
        received: list[ModelOutput] = []
        retry_refresh = _RetryCredentialRefresh(self)

        @retry(
            **model_retry_config(
                self.api.model_name,
                config.max_retries,
                config.timeout,
                retry_refresh.should_retry,
                retry_refresh.defer,
                functools.partial(
                    log_model_retry,
                    qualified_model_name=self.api.qualified_model_name,
                    is_auth_failure=self.api.is_auth_failure,
                ),
                sample_waits=True,
                wait=self.api.retry_wait(),
                is_auth_failure=self.api.is_auth_failure,
                qualified_model_name=self.api.qualified_model_name,
                attempts=attempts,
                record_attempt_wait=retry_refresh.record_retry_wait,
                max_transient_retries=config.max_transient_retries,
                is_rate_limit=retry_refresh.is_rate_limit,
            )
        )
        async def generate() -> tuple[ModelOutput, BaseModel]:
            # the last attempt's sidecar request is forgotten before anything
            # can end this one, so a limit tripped here looks up no stale id
            begin_attempt()
            await wait_generate_dispatch(self, connection)

            # type-checker can't see that we made sure tool_choice is not none in the outer frame
            assert tool_choice is not None

            call_tools = copy_tools_info(base_tools)

            await emit_before_model_generate(
                model_name=str(self),
                input=input,
                tools=call_tools,
                tool_choice=tool_choice,
                config=config,
                cache=cache_mode,
            )
            _validate_model_input_media(input)

            event_tools = (
                snapshot_tools_for_event(call_tools, base_tools)
                if hooks_enabled and not tools_info_equal(call_tools, base_tools)
                else base_tools
            )

            cache_entry: CacheEntry | None
            if cache_policy:
                if isinstance(cache_policy, CachePolicy):
                    policy = cache_policy
                else:
                    policy = CachePolicy()

                # per attempt and after the hooks: providers read nested
                # constructor args per request, and a hook, a retry or the
                # provider (Anthropic compaction edits) can change them.
                # Leave out `api_key` and `aws_*`, so a rotated key or a
                # retry from the log still hits.
                model_args = model_args_without_auth(self.model_args)
                model_args_key = cache_model_args_key(model_args)
                if model_args_key is None:
                    warn_once(
                        logger,
                        "Model output caching is scoped to this model instance: "
                        "constructor arguments contain values without a reliable "
                        "persistent identity.",
                    )
                    model_args_key = cache_model_args_key(
                        model_args, instance_key=self._cache_instance_key
                    )

                cache_entry = CacheEntry(
                    base_url=self.api.base_url,
                    config=deepcopy(config),
                    input=input,
                    model=str(self),
                    policy=policy,
                    tool_choice=tool_choice,
                    tools=event_tools,
                    model_args_key=model_args_key,
                )
                existing = cache_fetch(cache_entry)
                if isinstance(existing, ModelOutput):
                    existing = derive_recorded_functions(existing)
                    _, event = self._record_model_interaction(
                        input=input,
                        tools=event_tools,
                        tool_choice=tool_choice,
                        config=config,
                        cache="read",
                        output=existing,
                        call=None,
                        event_uuid=attempt_uuid(),
                    )
                    if call_event is not None:
                        call_event.event = event
                    # announce the attempt even though no provider call runs:
                    # a cache hit on a *retry* attempt (a concurrent identical
                    # call cached between attempts) must still deliver the
                    # boundary that invalidates the failed attempt's deltas
                    assert isinstance(event, ModelEvent)
                    await stream_observer.begin_attempt(event)
                    # mark this request as a cache hit so the post-call
                    # adaptive-controller success notification is suppressed —
                    # cache hits don't exercise the rate limit
                    from inspect_ai.util._concurrency import _request_was_cache_hit

                    _request_was_cache_hit.set(True)
                    received[:] = [existing]
                    # a hit records no usage, but it is a generation: it
                    # counts a turn and raises a limit already exceeded
                    record_and_check_model_usage(self, None, turn=True)
                    if existing.usage:
                        await emit_model_cache_usage(
                            model_name=str(self), usage=existing.usage
                        )
                    return existing, event
            else:
                cache_entry = None

            # checked before the ModelEvent is recorded so that a call refused
            # here leaves no event behind
            _check_limits_before_dispatch(self)

            # verify that model apis are allowed
            self.verify_model_apis()

            # record the interaction before the call to generate
            # (we'll update it with the results once we have them)
            complete, event = self._record_model_interaction(
                input=input,
                tools=event_tools,
                tool_choice=tool_choice,
                config=config,
                cache=cache_mode,
                event_uuid=attempt_uuid(),
            )
            if call_event is not None:
                call_event.event = event

            attempt_timeout = generate_config_override_for_attempt(
                "attempt_timeout", config
            )

            # stall-detection scope (see design/stream-idle-timeout.md): the
            # deadline starts infinite and the stream observer arms/bumps it
            # on each reported chunk, so an attempt that never streams can
            # never fire
            stream_idle_timeout = generate_config_override_for_attempt(
                "stream_idle_timeout", config
            )
            idle_scope = (
                anyio.CancelScope() if stream_idle_timeout is not None else None
            )
            response_headers = ResponseHeaders()

            async def send(
                attempt_scope: contextlib.ExitStack,
                idle_scope: anyio.CancelScope | None,
            ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
                # Send the attempt's request once, under the timeouts given.
                # `send_again` below calls this again when a sentinel sidecar
                # has paused the call for a person.
                assert isinstance(event, ModelEvent)
                idle_cm = (
                    idle_scope if idle_scope is not None else contextlib.nullcontext()
                )

                attempt_scope.enter_context(attempts.attempt())
                await stream_observer.begin_attempt(event)
                if retry_refresh.pending:
                    # Refresh after the stream boundary, outside model work time.
                    attempt_scope.close()
                    await retry_refresh.refresh()
                    attempt_scope.enter_context(attempts.attempt())
                # Another call may reach a limit while this attempt waits for
                # the stream retry boundary or for credentials.
                paused_call = current_receiving()
                # A fetch gets what the sidecar holds for this paused attempt,
                # which was admitted when sent; it calls no provider, so it
                # needs no price.
                fetching = paused_call is not None and paused_call.fetching
                _check_limits_before_dispatch(None if fetching else self)
                # the response can compromise the process (eg. while the
                # provider SDK parses it), so store what precedes the request
                await store_boundary()
                if idle_scope is not None:
                    assert stream_idle_timeout is not None
                    stream_observer.arm_stall_scope(idle_scope, stream_idle_timeout)

                with (
                    self.api._client_requests.request(),
                    track_active_model_event(event),
                    track_response_headers(response_headers),
                    _observer.track_model_event(event),
                    model_stream_observer(stream_observer),
                ):
                    # Count startup against the attempt, excluding metadata discovery.
                    startup_elapsed = 0.0
                    if not fetching:
                        startup_elapsed = await self.api._prepare_context_window(
                            input, attempt_timeout=attempt_timeout
                        )

                    # innermost: a call through a sentinel sidecar that is
                    # stopped as its request is sent ends there, on the error
                    # that stopped it, and the attempt's timeout stops while
                    # the request registers its sample with the sidecar
                    # move_on_after sets its deadline on creation. Give each
                    # send its remaining budget after startup.
                    timeout_cm = (
                        anyio.move_on_after(attempt_timeout - startup_elapsed)
                        if attempt_timeout is not None
                        else contextlib.nullcontext()
                    )
                    with timeout_cm, idle_cm, sending(timeout_cm, idle_scope):
                        sent = await self.api.generate(
                            input=input,
                            tools=call_tools,
                            tool_choice=tool_choice,
                            config=config,
                        )
                    # inner scope first: when both fired, the idle scope's
                    # sharper diagnosis wins
                    if idle_scope is not None and idle_scope.cancel_called:
                        raise StreamIdleTimeoutError(stream_idle_timeout)
                    if (
                        isinstance(timeout_cm, anyio.CancelScope)
                        and timeout_cm.cancel_called
                    ):
                        raise AttemptTimeoutError(attempt_timeout)
                return sent

            # The error that the latest `send_again` raised, if it raised one.
            # It replaces the first send's error as the attempt's error.
            sent_again_error: Exception | None = None
            # What the latest `send_again` returned: the provider's reply to a
            # paused call, where a sidecar's refusal output is not one.
            sent_again_result: list[
                ModelOutput | tuple[ModelOutput | Exception, ModelCall]
            ] = []

            async def send_again() -> (
                ModelOutput | tuple[ModelOutput | Exception, ModelCall]
            ):
                # Called only through `refused_output`, one or more times, for
                # an agent call that a sentinel sidecar paused for a person.
                # Each call drops what the earlier send streamed, and the
                # earlier send's error.
                nonlocal sent_again_error
                sent_again_error = None
                sent_again_result.clear()
                # An operator's hard pause holds this send, as it holds an
                # attempt's first send, because a person may answer while the
                # pause is in effect.
                await wait_generate_dispatch(self, connection)
                stream_observer.discard_partial_output()
                try:
                    # The first send used up its timeouts, so this send gets
                    # its own. It is also counted as an attempt in flight,
                    # because the attempt's own `attempts.attempt()` block
                    # has already ended if the provider returned its error
                    # without raising it.
                    with contextlib.ExitStack() as resend_scope:
                        sent_again_result[:] = [
                            await send(
                                resend_scope,
                                anyio.CancelScope()
                                if stream_idle_timeout is not None
                                else None,
                            )
                        ]
                        return sent_again_result[0]
                except Exception as ex:
                    sent_again_error = ex
                    raise
                finally:
                    # the attempt lasts from its first send to the end of
                    # this send
                    attempts.last_attempt = (time_start, sample_clock())

            # whether the output is the provider's reply, not a sidecar's
            from_provider = True
            with (
                trace_action(logger, "Model", f"generate ({str(self)})"),
                contextlib.ExitStack() as attempt_scope,
            ):
                time_start = sample_clock()
                try:
                    assert isinstance(event, ModelEvent)
                    # Local import to avoid an import cycle (agent → model → agent).
                    from inspect_ai.agent._channel import null_execution_observer
                    from inspect_ai.log._samples import sample_active

                    _sample = sample_active()
                    _observer = (
                        _sample.execution_observer
                        if _sample is not None
                        else null_execution_observer()
                    )

                    result = await send(attempt_scope, idle_scope)
                except Exception as ex:
                    if retry_refresh.failed(ex):
                        stream_observer.discard_partial_output()
                        complete(ex, None)
                        raise
                    # A sidecar's refusal of an agent call is acted on as the
                    # model's turn, as an in-process sentinel's decision is.
                    # If the sidecar paused the call for a person, the paused
                    # call's result replaces the error.
                    raised = ex
                    refused = await _refused_or_complete(
                        refused_output(
                            str(self),
                            lambda: _would_retry(self.api, raised),
                            _bridged,
                            send_again,
                            response_headers,
                        ),
                        stream_observer,
                        event,
                        lambda: complete(sent_again_error or raised, None),
                    )
                    if refused is None:
                        # Mark event as failed for uncaught provider exceptions
                        # (dropping any partial streamed output first — it
                        # belongs to the failed attempt)
                        stream_observer.discard_partial_output()
                        complete(ex, None)
                        raise
                    stream_observer.discard_partial_output()
                    result = refused
                    from_provider = _is_sent_again(refused, sent_again_result)
                except anyio.get_cancelled_exc_class():
                    # Cancellation is a BaseException, so the handler above
                    # misses it — but the event must not stay pending forever
                    # on a live transcript (an interim-scoring deadline
                    # cancelling a grader call mid-flight would otherwise pin
                    # phantom model activity on the held sample and serialize
                    # a pending event into the log). A published partial
                    # streamed snapshot belongs to the cancelled attempt and
                    # must not survive into the log as if it were a response —
                    # discard it before completing. An intervention producer
                    # (ACP operator-cancel) may already have completed the
                    # event with its own marker — leave that alone.
                    stream_observer.discard_partial_output()
                    if isinstance(event, ModelEvent) and event.pending:
                        complete(RuntimeError("model call cancelled"), None)
                    raise
                except BaseException:
                    # other BaseExceptions (KeyboardInterrupt, shutdown): the
                    # event's finalization stays with the interrupt machinery,
                    # but a published partial snapshot must not survive into
                    # the log as if it were a response
                    stream_observer.discard_partial_output()
                    raise
                finally:
                    time_end = sample_clock()
                    time_elapsed = time_end - time_start

            if isinstance(result, tuple):
                output, call = result
            else:
                output = result
                call = None

            if isinstance(output, Exception):
                failed = output
                failed_call = call
                refused = await _refused_or_complete(
                    refused_output(
                        str(self),
                        lambda: _would_retry(self.api, failed),
                        _bridged,
                        send_again,
                        response_headers,
                    ),
                    stream_observer,
                    event,
                    lambda: (
                        complete(sent_again_error, None)
                        if sent_again_error is not None
                        else complete(failed, failed_call)
                    ),
                )
                if refused is not None:
                    stream_observer.discard_partial_output()
                    from_provider = _is_sent_again(refused, sent_again_result)
                    if isinstance(refused, tuple):
                        # The paused call's result, with the `ModelCall` of
                        # the send that returned it. The attempt ends when
                        # that send ended.
                        output, call = refused
                        time_end = sample_clock()
                        time_elapsed = time_end - time_start
                    else:
                        output = refused

            # raise error
            if isinstance(output, Exception):
                stream_observer.discard_partial_output()
                complete(output, call)

                # Wrap the error in a ModelGenerateError which will show the
                # request which caused the error (truncated to last
                # 200 lines if larger to avoid overflowing terminal). The
                # subclass preserves the provider status_code/message so the
                # agent bridge can forward a faithful provider error rather
                # than crashing the model proxy.
                error = repr(output)
                request = json.dumps(call.request, indent=2) if call is not None else ""
                max_lines = 200
                request_lines = request.splitlines()
                if len(request_lines) > max_lines:
                    request = "\n".join(
                        [f"... ({len(request_lines) - max_lines} lines truncated) ..."]
                        + request_lines[-max_lines:]
                    )
                error_message = f"\nRequest:\n{request}\n\n{error}"
                raise ModelGenerateError(
                    error_message,
                    status_code=status_code_of(output),
                    provider_message=str(output),
                ) from output

            if from_provider:
                try:
                    check_usage_reported(self, output.usage, output._rejection)
                except UnmeteredCallError as ex:
                    stream_observer.discard_partial_output()
                    complete(ex, call)
                    raise

            output = derive_recorded_functions(output)

            # a provider whose generate makes one request leaves the context
            # size to be read from its usage
            if output.input_context_tokens is None:
                output.input_context_tokens = usage_input_tokens(output.usage)

            # A call that was paused for a person is timed by its sends
            # (`time_of_sends` returns None for any other call). As far as
            # Inspect can tell, the time outside the sends is not the model's.
            # It went to the person, to the sidecar, and to asking the sidecar
            # about a call that the provider still had after Inspect's own
            # send timed out. That last part can undercount the provider's
            # work.
            sends_took = time_of_sends()

            # update output with time (call.time captures time spent
            # on the actual request that succeeds w/ status 200)
            if sends_took is not None:
                output.time = sends_took
            elif call and call.time is not None:
                output.time = call.time
                # the attempt's time before its successful request went to
                # the provider SDK's own failed requests and retry sleeps
                # (zero means the provider did not measure the request)
                if call.time > 0:
                    request_start = time_end - call.time
                    retry_refresh.record_retry_wait(time_start, request_start)
                    attempts.exclude_before(request_start)
            else:
                output.time = time_elapsed - retry_refresh.duration

            # add views to tool calls
            for choice in output.choices:
                for tool_call in choice.message.tool_calls or []:
                    tool_call.view = tool_call_view(tool_call, tdefs)

            # complete the transcript event
            complete(output, call)
            received[:] = [output]

            # record usage and the turn, then check, before the usage hooks,
            # telemetry and the cache see the output
            record_and_check_model_usage(
                self, output.usage, role=self.role, output=output, turn=True
            )
            if output.usage:
                # send telemetry to hooks
                assert isinstance(event, ModelEvent)
                await emit_model_usage(
                    model_name=str(self),
                    usage=output.usage,
                    call_duration=output.time,
                    retries=event.retries or 0,
                    event_id=event.uuid,
                )
                await send_telemetry_legacy(
                    "model_usage",
                    json.dumps(dict(model=str(self), usage=output.usage.model_dump())),
                )

            if cache_policy and cache_entry:
                cache_store(entry=cache_entry, output=output)

            return output, event

        # call the model (this will do retries, etc.)
        with cleared_retry_wait():
            try:
                model_output, event = await generate()
            finally:
                # the last attempt, successful or failed without a retry
                if commit:
                    attempts.commit()
                # record any model fallback against the active sample, once per
                # call and including cache hits (a cached response originally
                # served by a fallback is still a fallback-served response)
                if received:
                    record_sample_model_fallback(received[0])

        # notify the adaptive controller of a clean success (no retries during
        # this logical request, AND not a cache hit since cache hits don't
        # exercise the rate limit). Successful-after-retry and cache hits are
        # both treated as neutral.
        from inspect_ai.util._concurrency import (
            _active_controller,
            _request_had_retry,
            _request_was_cache_hit,
        )

        controller = _active_controller.get()
        if (
            controller is not None
            and not _request_had_retry.get()
            and not _request_was_cache_hit.get()
        ):
            controller.notify_success()

        # report refusal
        if not model_output.empty and model_output.stop_reason == "content_filter":
            report_refusal(model_output.completion)

        # return results
        return model_output, event

    def should_retry(self, ex: BaseException) -> bool:
        """Report a retryable failure and return whether to retry it."""
        decision = self._retry_decision(ex)
        decision._report(self.api.qualified_model_name)
        return decision.retry

    def _retry_decision(self, ex: BaseException) -> RetryDecision:
        """Classify a failure: whether to retry it, and as a rate limit or transient error."""
        # a call a cost limit cannot meter: refused before dispatch, or a
        # reply without usage
        if isinstance(ex, UnmeteredCallError):
            return RetryDecision.no()
        # a call through a sentinel sidecar that was stopped, as when the
        # sidecar can't take its sample's registration, fails on the error
        # that stopped it, which a retry would meet again
        if call_stopped():
            return RetryDecision.no()
        if isinstance(ex, Exception):
            # attempt/stream-idle timeouts are always retried (we rely on
            # `timeout` and/or `max_retries` for termination). Classified as
            # transient: _request_had_retry still flips so the eventual
            # success won't count toward adaptive scale-up, but the
            # controller doesn't scale down for what's essentially infra
            # noise (a stalled connection included).
            if isinstance(ex, (AttemptTimeoutError, StreamIdleTimeoutError)):
                return RetryDecision.transient()

            # a 200 stream that ended with zero chunks (see NoStreamDataError)
            # is retried for any provider: there is no error payload to
            # classify from, and a retry against a healthy server succeeds
            if isinstance(ex, NoStreamDataError):
                return RetryDecision.transient()

            # anyio asyncio-backend race: SocketStream.aclose() calls
            # transport.abort() after connection_lost already ran (nulling
            # transport._loop). Fires during response close, i.e. after the
            # request completed — pure cleanup noise, so retry regardless of
            # provider. The name/obj check keeps this working if CPython
            # rewords the message: interpreter-raised AttributeError carries
            # name="call_soon", obj=None for this race, without matching
            # call_soon failures on non-None receivers.
            # See https://github.com/agronholm/anyio/issues/1250
            # See https://github.com/meridianlabs-ai/inspect_ai/issues/177
            if isinstance(ex, AttributeError) and (
                "'NoneType' object has no attribute 'call_soon'" in str(ex)
                or (ex.name == "call_soon" and ex.obj is None)
            ):
                return RetryDecision.transient()

            # check standard should_retry() method — may return bool or RetryDecision
            decision = self.api.should_retry(ex)
            if isinstance(decision, RetryDecision):
                if decision.retry:
                    return decision
            elif decision:
                # legacy bool-True path: provider didn't classify, treat as transient
                return RetryDecision.transient()

            from inspect_ai.hooks._hooks import has_api_key_override

            if has_api_key_override():
                if self.api.is_auth_failure(ex):
                    return RetryDecision.transient()

            # see if the API implements legacy is_rate_limit() method
            is_rate_limit = getattr(self.api, "is_rate_limit", None)
            if is_rate_limit:
                warn_once(
                    logger,
                    f"provider '{self.name}' implements deprecated is_rate_limit() method, "
                    + "please change to should_retry()",
                )
                if cast(bool, is_rate_limit(ex)):
                    # legacy method's name says it all — treat as rate-limit
                    return RetryDecision.rate_limit()

        # no retry
        return RetryDecision.no()

    async def before_retry(self, ex: BaseException) -> None:
        if isinstance(ex, Exception) and self.api.is_auth_failure(ex):
            await self.api.refresh_credentials()

    # function to verify that its okay to call model apis
    def verify_model_apis(self) -> None:
        if (
            os.getenv("INSPECT_DISABLE_MODEL_API", None) is not None
            and ModelName(self).api != "mockllm"
        ):
            raise RuntimeError("Model APIs disabled by INSPECT_DISABLE_MODEL_API")

    # semaphore for model generate requests. these can be shared across
    # instances of Model.  This is so that each distinct model endpoint/account
    # combination shares the semaphore -- i.e. if you had 3 instances
    # of a model class (e.g. attacker model, evaluated model, and grader
    # model) in an eval, they won't each get the full max_connections allocated
    # (which would likely cause the rate limit to be exceeded). conversely if
    # you are using distinct models/endpoints/accounts within an eval you should
    # be able get the full max_connections for each of them. subclasses can
    # override connection_key() to provide a scope within which to enforce
    # max_connections (e.g. by account/api_key, by endpoint, etc.)

    @contextlib.asynccontextmanager
    async def _connection_concurrency(
        self, config: GenerateConfig
    ) -> AsyncIterator[ConnectionSlot]:
        """Hold a slot in this model's connection pool for the enclosed call.

        Yields the slot's handle so the hard-pause gate can release it while
        an attempt is parked and reacquire it before the attempt resumes
        (see :class:`ConnectionSlot`).
        """
        from inspect_ai._eval import eval as eval_module
        from inspect_ai.util._concurrency import (
            AdaptiveConcurrencyController,
            _active_controller,
            _request_had_retry,
            _request_was_cache_hit,
            adaptive_active,
            get_or_create_semaphore,
            request_static_limit,
            resolve_adaptive,
        )

        model_name = ModelName(self)
        key = model_concurrency_key(self.api)

        # adaptive path: controller-managed CapacityLimiter. Two precedence
        # rules — both silent — keep deliberate overrides working under
        # default-on adaptive:
        #   * Explicit max_connections wins (existing behavior).
        #   * Batch mode wins. Batch APIs run on a separate quota, the per-
        #     request concurrency model doesn't bind (DEFAULT_MAX_CONNECTIONS_BATCH
        #     is a sentinel ceiling), and the worker's background-task
        #     ContextVars don't propagate retry/success signals back to
        #     awaiting generates — so adaptive's success/retry accounting
        #     would be incorrect anyway. See docs/parallelism.qmd.
        if adaptive_active(
            config.adaptive_connections, config.max_connections, config.batch
        ):
            adaptive = resolve_adaptive(config.adaptive_connections)
            adaptive_sem = await get_or_create_semaphore(
                str(model_name), adaptive.start, key, True, adaptive
            )
            async with _held_connection_slot(adaptive_sem.semaphore) as slot:
                # Scout's multiprocessing registry only supports fixed limits.
                if not isinstance(adaptive_sem, AdaptiveConcurrencyController):
                    yield slot
                    return
                token_c = _active_controller.set(adaptive_sem)
                token_r = _request_had_retry.set(False)
                token_h = _request_was_cache_hit.set(False)
                try:
                    yield slot
                finally:
                    _active_controller.reset(token_c)
                    _request_had_retry.reset(token_r)
                    _request_was_cache_hit.reset(token_h)
        else:
            # static path
            max_connections = (
                config.max_connections
                if config.max_connections
                else DEFAULT_MAX_CONNECTIONS_BATCH
                if config.batch
                else self.api.max_connections()
            )
            static_sem = await get_or_create_semaphore(
                str(model_name), max_connections, key, True
            )
            request_static_limit(
                key,
                static_sem,
                config.max_connections or None,
                eval_module._eval_async_running,
            )
            async with _held_connection_slot(static_sem.semaphore) as slot:
                yield slot

    def _resolve_config(self, config: GenerateConfig | None) -> GenerateConfig:
        # base config for this model
        base_config = self.config

        # if we are the active_model then merge active generate config
        active_config = active_generate_config()
        if self == active_model():
            base_config = base_config.merge(active_config)

        # otherwise merge operational config so its inherited everywhere
        else:
            inherited = GenerateConfig(
                max_connections=active_config.max_connections,
                adaptive_connections=active_config.adaptive_connections,
                max_retries=active_config.max_retries,
                max_transient_retries=active_config.max_transient_retries,
                timeout=active_config.timeout,
                cache=active_config.cache,
            )
            # fail_on_refusal is also inherited from the active (task/eval-wide)
            # config, but unlike the operational fields above the role's own
            # setting wins, so a role can opt out of an eval-wide setting.
            if base_config.fail_on_refusal is None:
                inherited.fail_on_refusal = active_config.fail_on_refusal
            base_config = base_config.merge(inherited)

        # merge passed config
        resolved = base_config.merge(config or GenerateConfig())

        # without a sentinel sidecar's header reused from an agent call's
        # recorded config, before any provider sees it; an agent call through
        # a sidecar gets its own afterwards (`SidecarCall.config`)
        from inspect_ai._sentinel._sidecar._call import without_reused_context

        return without_reused_context(resolved)

    def _refuse_redacted_credentials(
        self, config: GenerateConfig, hint: str = ""
    ) -> None:
        """Refuse to send requests with redacted credentials.

        Args:
            config: The config a request would be sent with.
            hint: How to supply the credentials, added to the error.

        Raises:
            PrerequisiteError: If the config's `extra_headers`, or the base URL
                or args the model was created with, hold the redaction marker
                in place of a credential (they were read from an eval log).
        """
        # not the config's `extra_body`: the agent bridge copies fields of a
        # sandboxed agent's request into it, and those must not be able to
        # stop a request (the headers it forwards are ones the eval lists)
        redacted = self._redacted + [
            f"extra_headers.{name}" for name in redacted_names(config.extra_headers)
        ]
        if redacted:
            # a list of redacted values has one name
            names = ", ".join(dict.fromkeys(redacted))
            raise PrerequisiteError(
                f"Model '{self}' can't send requests: its credentials are redacted "
                f"({names}). Eval logs don't record credentials.{hint}"
            )

    def _record_model_interaction(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
        cache: Literal["read", "write"] | None,
        output: ModelOutput | None = None,
        call: ModelCall | None = None,
        event_uuid: str | None = None,
        pending_output: ModelOutput | None = None,
    ) -> tuple[
        Callable[[ModelOutput | Exception, ModelCall | None], None],
        BaseModel,
    ]:
        from inspect_ai._sentinel._scope import classified_utility, current_origin
        from inspect_ai.event._model import ModelEvent
        from inspect_ai.log._transcript import transcript

        # create event and add it to the transcript (or hand off to the
        # installed model-event sink, if any)
        model = str(self)
        snapshot = _snapshot_messages(input)
        event = ModelEvent(
            uuid=event_uuid,
            model=model,
            role=self.role,
            requested_model=_requested_model.get(),
            origin=current_origin(),
            utility=classified_utility() or None,
            input=snapshot,
            tools=tools,
            tool_choice=tool_choice,
            config=config,
            output=output or pending_output or ModelOutput.from_content(model, ""),
            cache=cache,
            call=call,
            pending=output is None,
        )
        # at creation, so a request still in flight counts as sent; the
        # snapshot, so history keeps a message as sent, as the log does
        if is_agent_generate():
            from inspect_ai._sentinel._dispatch import record_agent_turn

            record_agent_turn(snapshot, model)
        sink = _model_event_sink.get()
        collectors = _model_event_collectors.get()
        if sink is None:
            transcript()._event(event)
        else:
            sink.on_pending(event)

        # callable that can be used to update the interaction w/ output
        def complete(
            result: ModelOutput | Exception, updated_call: ModelCall | None
        ) -> None:
            # Note on operator-cancel: ``AcpTransport.cancel_current_turn``
            # stamps ``event.error = OPERATOR_CANCEL_ERROR`` on the
            # in-flight event. The model API can still return inside the
            # cancellation propagation window; we deliberately let the
            # natural completion run so ``event.output`` / ``event.call``
            # capture the real response for forensic logging. The
            # success branch below does not overwrite ``event.error``,
            # so the cancel marker stays sticky and downstream
            # renderers (TUI + inspect view) discriminate on it to
            # suppress display.

            # trace
            if isinstance(result, ModelOutput):
                if result.choices:
                    display_conversation_assistant(input, result.choices[0].message)
                event.output = _snapshot_output(result)
            else:
                display_conversation_assistant_error(result)
                event.error = exception_message(result)
                traceback_text, traceback_ansi = format_traceback(
                    type(result), result, result.__traceback__
                )
                event.traceback = traceback_text
                event.traceback_ansi = traceback_ansi

            if updated_call is not None:
                event.call = updated_call

            if (
                isinstance(result, Exception)
                and event.call is not None
                and event.call.response is None
            ):
                # We try to set these in the individual providers' error handling, but we make a last
                # ditch effort here to set them if we don't have a response.
                event.call.error = True
                if hasattr(result, "body"):
                    event.call.response = as_error_response(result.body)
                elif hasattr(result, "response"):
                    event.call.response = as_error_response(result.response)
                else:
                    event.call.response = as_error_response(str(result))

            event.pending = None
            if sink is None:
                transcript()._event_updated(event)
            else:
                sink.on_complete(event)
            for collector in collectors:
                if collector.events is not None:
                    collector.events.append(CollectedGeneration(event, self))

        # if we have output then complete it now
        if output:
            complete(output, call)

        return complete, event


ModelGenerateFilter: TypeAlias = Callable[
    [Model, list[ChatMessage], list[ToolInfo], ToolChoice | None, GenerateConfig],
    Awaitable[ModelOutput | GenerateInput | None],
]
"""Filter that receives the resolved ``Model`` instance as its first argument."""

StrGenerateFilter: TypeAlias = Callable[
    [str, list[ChatMessage], list[ToolInfo], ToolChoice | None, GenerateConfig],
    Awaitable[ModelOutput | GenerateInput | None],
]
"""Deprecated filter that receives a model name ``str`` as its first argument."""

GenerateFilter: TypeAlias = ModelGenerateFilter | StrGenerateFilter
"""Filter a model generation.

The first argument is the resolved ``Model`` instance.  Filters that
accept a ``str`` as the first argument are still supported but
deprecated and will receive ``model.name`` instead.

A filter may substitute for the default model generation by returning a
``ModelOutput``, modify the input parameters by returning a ``GenerateInput``,
or return ``None`` to allow default processing to continue.
"""


ModelResponseFilter: TypeAlias = Callable[
    [Model, ModelOutput, GenerateInput], Awaitable[ModelOutput | None]
]
"""Filter that can replace a model's output after generation.

Receives the resolved ``Model``, a deep copy of the attempt's ``ModelOutput``,
and a ``GenerateInput`` with the messages, tools, tool choice and config sent to
the model. The output comes from ``model.generate()``, or is the one a request
``filter`` substituted (then there is no ``model.generate()`` call and no
``ModelEvent``). The ``GenerateInput`` holds the bridge's live objects, which are
recorded in the ``ModelEvent`` and bridge state: do not mutate them.

Return ``None`` to keep the output, or a ``ModelOutput`` with at least one choice
to replace it. A replacement is rebuilt from its ``model_dump()`` and validated,
including values edited in place: valid plain dicts become models, models or
dataclasses stored in ``metadata`` or tool-call ``arguments`` come back as plain
dicts, and ``completion`` is re-derived from the message (unless the first
choice's message is unchanged, which keeps the original ``completion``). Reasoning
(``ContentReasoning``) and server tool items (``ContentToolUse``) can only be
kept unchanged or removed, and server tool items are kept all or none. A tool
call that keeps an original call's ``id`` keeps its ``function``; give a call to
a different function a new ``id``. A changed message gets an ``id`` derived from
the message it replaces and its own content. The exception is server work still
pending at the end of an Anthropic turn, which is replayed by message ``id``: a
response-filter output that keeps server tool items from an Anthropic turn with
unfinished server work keeps the generated message's ``id`` and that work; other
edits get a derived ``id``, and one that keeps no server tool items drops the
work. The filter also receives a model refusal
under ``fail_on_refusal`` (from the default generation or a request ``filter``
that generates), before it is retried or raised, and can replace it. An output
still ``stop_reason="content_filter"``
after the filter is handled like a model refusal (``retry_refusals``,
``fail_on_refusal``). The ``ModelEvent`` keeps the model's
own output; the replacement is what the agent, bridge state and later turns see.
Model calls the filter makes run under the bridge's approval policies. A message
that a ``generate()`` call of the bridged model made during the filter produced,
returned unchanged (``metadata`` aside), is that generation's reply: it keeps its
``id`` and replays as the provider returned it, server tool items and pending
server work included. The call must use the bridged model's endpoint and account,
and its effective config (with the model's and the eval's config merged in) must
be the bridged model's for the request (``GenerateInput.config``) or for no
config, apart from settings that only shape the request or Inspect's retries
and concurrency (e.g. ``temperature``, ``max_tokens``, ``reasoning_effort``,
``system_message``, ``timeout``).
Another model's output, or a call that changes other settings (e.g.
``extra_headers`` or ``extra_body``), is held to the rules above.

An exception fails the sample as a ``ResponseFilterError``, except that a
``LimitExceededError``, ``TerminateSampleError`` or ``ModelRefusalError`` keeps
its normal outcome. A task group raising only such errors ends the sample with the
first; one mixing them with any other exception is a ``ResponseFilterError``. A
replacement is also a ``ResponseFilterError`` if it fails ``ModelOutput``
validation, has no choices, has tool-call ``arguments`` the filter changed that
are not JSON-serializable, or breaks the rules above for reasoning, server tool
items and tool-call functions. Other failures to render a replacement for the agent
behave as they would without a filter: on the sandbox bridge they reach the agent
as an error reply it may retry, and in-process they raise from the agent's model
call.
"""


ModelResolver: TypeAlias = Callable[[str], "Model | str | None"]
"""Dynamic per-request model resolver for the agent bridge.

Receives the requested model name and returns the ``Model`` (or model spec
string) to use instead, or ``None`` to defer to the bridge's normal resolution
(aliases / fallback / ``get_model``). On a provider-specific bridge endpoint the
name is first qualified by that provider, so the resolver receives e.g.
``openai/gpt-5.1`` rather than a bare ``gpt-5.1``. Lets a bridge express a routing
*policy* (e.g. route every request to the model under test) without enumerating
every possible model name as an alias.
"""


class AttemptTimeoutError(RuntimeError):
    def __init__(self, timeout: int | None) -> None:
        super().__init__(f"attempt_timeout '{timeout or 0}' exceeded.")


class StreamIdleTimeoutError(RuntimeError):
    """A streaming attempt delivered no chunk for `stream_idle_timeout` seconds.

    Retried exactly like `AttemptTimeoutError` (transient — see
    `Model.should_retry` and design/stream-idle-timeout.md).
    """

    def __init__(self, timeout: int | None) -> None:
        super().__init__(
            f"stream_idle_timeout '{timeout or 0}' exceeded (streaming "
            "response stalled)."
        )


class ModelGenerateError(RuntimeError):
    """A model generation failed with a provider error.

    Subclass of `RuntimeError` (so existing `except RuntimeError` / `except
    Exception` handling and retry classification are unchanged) that
    additionally preserves the originating provider HTTP `status_code` and a
    clean `provider_message`. The agent bridge uses these to forward a faithful
    provider error response to the proxied agent rather than crashing.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        provider_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.provider_message = provider_message


class ModelRefusalError(Exception):
    """A model refused a request and `fail_on_refusal` is set.

    Raised by `Model.generate()` after a generation ends with
    `stop_reason="content_filter"` when the resolved `GenerateConfig` has
    `fail_on_refusal=True`. It is a plain `Exception` rather than a limit so
    the sample runner records it as a sample error (the sample is not scored
    and counts toward `fail_on_error`).

    The message has a stable `Model refusal` prefix, then the model, role and
    refusal category when known, then the start of the refusal text.
    """

    def __init__(
        self, output: ModelOutput, model: str, role: str | None = None
    ) -> None:
        self.output = output
        """The refused generation (its `stop_details` carry the category)."""
        self.model = model
        """Model that refused."""
        self.role = role
        """Model role, if the model was resolved via a role."""
        super().__init__(_model_refusal_message(output, model, role))


def _model_refusal_message(
    output: ModelOutput, model: str, role: str | None, max_completion: int = 200
) -> str:
    details = [model]
    if role:
        details.append(f"role {role}")
    stop_details = output.choices[0].stop_details if not output.empty else None
    if stop_details is not None and stop_details.category:
        details.append(f"category {stop_details.category}")
    completion = output.completion.strip()
    if len(completion) > max_completion:
        completion = completion[:max_completion].rstrip() + "..."
    return f"Model refusal ({', '.join(details)}): {completion}"


async def _refused_or_complete(
    lookup: Awaitable[ModelOutput | tuple[ModelOutput | Exception, ModelCall] | None],
    stream_observer: ModelStreamObserver,
    event: BaseModel,
    complete_with_error: Callable[[], None],
) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall] | None:
    """A sidecar's refusal of a failed attempt, or a paused call's result.

    Completes the attempt's event with its error if the lookup is cancelled or fails.

    The lookup can wait on a sidecar still judging, so the sample's time limit or an interim-scoring deadline can cancel it, and an unauthorized eval raises: either way the event must not stay pending in the live transcript and the log. It records the attempt's own error; what interrupted the lookup propagates as the sample's. An event an intervention producer (ACP operator-cancel) already completed is left alone.
    """
    from inspect_ai.event._model import ModelEvent

    try:
        return await lookup
    except BaseException:
        # the partial streamed output belongs to the failed attempt
        stream_observer.discard_partial_output()
        if isinstance(event, ModelEvent) and event.pending:
            complete_with_error()
        raise


def _is_sent_again(
    refused: ModelOutput | tuple[ModelOutput | Exception, ModelCall],
    sent_again_result: list[ModelOutput | tuple[ModelOutput | Exception, ModelCall]],
) -> bool:
    """Whether a sidecar's result for a failed attempt is the provider's reply to a resend of a paused call, rather than a refusal output the sidecar produced."""
    return bool(sent_again_result) and refused is sent_again_result[0]


def _bridged() -> bool:
    """Whether the current model call is a bridged agent's, which runs its own tools.

    Any generate made while a bridge handles the scaffold's request counts, a filter's as much as the bridge's own, since its output goes back to the scaffold.
    """
    from inspect_ai.agent._bridge.context import current_agent_bridge_context
    from inspect_ai.agent._bridge.util import in_bridge_model_generate

    return in_bridge_model_generate() or current_agent_bridge_context() is not None


def _would_retry(api: ModelAPI, ex: BaseException) -> bool:
    """Whether Inspect retries an error of a model call, as `Model.should_retry` decides, without counting a retry."""
    if not isinstance(ex, Exception) or isinstance(
        ex, (AttemptTimeoutError, StreamIdleTimeoutError, NoStreamDataError)
    ):
        return True
    decision = api.should_retry(ex)
    return decision.retry if isinstance(decision, RetryDecision) else bool(decision)


def _redacted_settings(base_url: str | None, model_args: dict[str, Any]) -> list[str]:
    """Names of the settings a model is created with that hold a redacted credential."""
    return (["base_url"] if is_redacted_url(base_url) else []) + [
        f"model_args.{name}" for name in redacted_names(model_args)
    ]


class ModelName:
    r"""Model name (api and specific model served by the api).

    Can be used for structural pattern matching of models against
    various string specifications of models. Used primarily by
    tasks to allow them to condition their behavior on models or
    model families.

    String specifications can be fully specified (e.g. openai/gpt-4),
    partially specified by model name only (e.g. gpt-4) or even
    partially specified by a substring of model name (e.g. gpt).
    """

    def __init__(self, model: str | Model) -> None:
        """Create a ModelName.

        Args:
           model: Model to create name for.
        """
        if isinstance(model, str):
            (api, name) = self._parse_model(model)
            if api is None:
                raise ValueError("API not specified for model name")
            self.api = api
            self.name = name
        else:
            # registry names have a package prefix, strip it off
            name = registry_info(model.api).name
            parts = name.split("/")
            self.api = "/".join(parts[1:]) if len(parts) > 1 else name
            self.name = model.name

    def __eq__(self, pattern: object) -> bool:
        if isinstance(pattern, str):
            (api, name) = self._parse_model(pattern)
            if (api and api in self.api) and name in self.name:
                return True
            else:
                return name in self.name
        else:
            return False

    def __str__(self) -> str:
        return f"{self.api}/{self.name}"

    def _parse_model(self, model: str) -> tuple[str | None, str]:
        parts = model.split("/")
        if len(parts) > 1:
            return (parts[0], "/".join(parts[1:]))
        else:
            return (None, model)


def get_model(
    model: str | Model | None = None,
    *,
    role: str | None = None,
    required: bool = False,
    default: str | Model | None = None,
    config: GenerateConfig | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    memoize: bool = True,
    **model_args: Any,
) -> Model:
    """Get an instance of a model.

    Calls to get_model() are memoized (i.e. a call with the same arguments
    will return an existing instance of the model rather than creating a
    new one). You can disable this with `memoize=False`.

    If you prefer to immediately close models after use (as well as
    prevent caching) you can employ the async context manager built in
    to the `Model` class. For example:

    ```python
    async with get_model("openai/gpt-6-luna") as model:
        response = await model.generate("Say hello")
    ```

    In this case, the model client will be closed at the end of the
    context manager and will not be available in the get_model() cache.

    Args:
       model: Model specification.
          If `Model` is passed it is returned unmodified,
          if `None` is passed then the model currently being
          evaluated is returned (or if there is no evaluation
          then the model referred to by `INSPECT_EVAL_MODEL`).
       role: Optional named role for model (e.g. for roles specified
          at the task or eval level). Provide a `default` as a fallback
          in the case where the `role` hasn't been externally specified.
          Pass `required` to raise an error if the role has not been specified.
          If the role is bound to a list of models, the first model in the
          list is returned (use `model_roles()` to access all of them).
       required: If a model role is specified, is it required? If required
          and not present, an error is raised. Otherwise, the current
          default model is returned.
       default: Optional. Fallback model in case the specified
          `model` or `role` is not found.
       config: Configuration for model.
       base_url: Optional. Alternate base URL for model.
       api_key: Optional. API key for model.
       memoize: Use/store a cached version of the model based on
          the parameters to `get_model()`
       **model_args: Additional args to
          pass to model constructor.

    Returns:
        Model instance.

    """
    from inspect_ai.hooks._startup import init_hooks

    config = config or GenerateConfig()

    # start with seeing if a model was passed
    if isinstance(model, Model):
        return model

    # next see if this is the special "none" model
    if model == "none":
        model = "none/none"

    # resolve model role (a role bound to a list of models resolves to the
    # first model in the list -- callers that want all of the models for a
    # role should use model_roles() directly)
    if role is not None:
        models_for_role = model_roles().get(role, None)
        model_for_role = (
            models_for_role[0] if isinstance(models_for_role, list) else models_for_role
        )
        if model_for_role is not None:
            if config.model_dump(exclude_none=True):
                model_for_role = copy(model_for_role)
                model_for_role.config = config.merge(model_for_role.config)
                model_for_role._set_role(role)
            return model_for_role

        # raise if required and not found
        elif required is True and default is None:
            raise PrerequisiteError(
                f"Model role '{role}' is required and was not specified."
            )

    # if a default was specified then use it as the model if
    # no model was passed
    if model is None:
        if isinstance(default, Model):
            if role is not None:
                # shallow-copy so we don't mutate the caller's Model
                # (e.g. a shared instance held in model_roles())
                default = copy(default)
                default._set_role(role)
            return default
        else:
            model = default

    # now try finding an 'ambient' model (active or env var)
    if model is None:
        # return active_model if there is one
        active = active_model()
        if active:
            return active

        # return based on env var if there is one
        # (handle lists by taking the first model)
        model = os.getenv("INSPECT_EVAL_MODEL", None)
        if model is not None:
            model = model.split(",")[0]
        else:
            raise ValueError(
                "No model specified (and no model environment variable defined)"
            )

    # see if we can return a memoized model instance
    # (exclude mockllm since custom_outputs is an infinite generator)
    model_cache_key: str = ""  # for mypy below
    if model.startswith("mockllm/"):
        memoize = False
    # the key is the same for any two functions, so models with different token
    # providers would share an entry
    if model.startswith("openai/azure/") and callable(
        model_args.get("azure_ad_token_provider")
    ):
        memoize = False
    if memoize:
        model_cache_key = (
            model
            + str(role)
            + config.model_dump_json(exclude_none=True)
            + str(base_url)
            + str(api_key)
            + str(to_jsonable_python(model_args, fallback=lambda _: None))
        )
        cached = cached_model(model_cache_key)
        if cached is not None:
            return cached

    # split model into api name and model name if necessary
    api_name = None
    original_model = model
    parts = model.split("/")
    if len(parts) > 1:
        api_name = parts[0]
        model = "/".join(parts[1:])

    # check for api_name matching unqualified name (package prefix not
    # required as modelapi providers are registred globally for ease of
    # use from the command line and .env files)
    def match_modelapi_type(info: RegistryInfo) -> bool:
        if info.type == "modelapi" and registry_unqualified_name(info) == api_name:
            return True
        else:
            return False

    # find a matching model type
    modelapi_types = registry_find(match_modelapi_type)
    if len(modelapi_types) > 0:
        # create the model (init_hooks here in case the model api
        # is being used as a stadalone model interface outside of evals)
        init_hooks()
        modelapi_type = cast(type[ModelAPI], modelapi_types[0])
        modelapi_instance = modelapi_type(
            model_name=model,
            base_url=base_url,
            api_key=api_key,
            config=config,
            **model_args,
        )
        m = Model(modelapi_instance, config, model_args)
        # stamp the qualified `provider/model` name for registries keyed by it
        modelapi_instance.qualified_model_name = str(m)
        m._explicit_base_url = base_url
        m._redacted = _redacted_settings(base_url, model_args)
        if role is not None:
            m._set_role(role)
        if memoize:
            _models[model_cache_key] = m
        return m
    else:
        if api_name is None:
            raise ValueError(
                f"Model name {original_model!r} should be in the format of <api_name>/<model_name>."
            )
        else:
            raise ValueError(
                f"Model API {api_name} of model {original_model!r} not recognized."
            )


# cache for memoization of get_model
_models: dict[str, Model] = {}


def cached_model(key: str) -> Model | None:
    # clean out context bound models before accessing the cache
    for k in list(_models.keys()):
        if _models[k]._context_bound:
            del _models[k]

    # read from the cache
    return _models.get(key, None)


def resolve_models(
    model: str | Model | list[str] | list[Model] | None | NotGiven = NOT_GIVEN,
    model_base_url: str | None = None,
    model_args: dict[str, Any] | None = None,
    config: GenerateConfig | None = None,
) -> list[Model]:
    model_args = model_args or {}
    config = config or GenerateConfig()

    # resolve NotGiven to current INSPECT_EVAL_MODEL
    if isinstance(model, NotGiven):
        model = os.getenv("INSPECT_EVAL_MODEL", None)

    # resolve None to NoModel
    if model is None:
        return [get_model("none")]

    # reflect back a plain model
    if isinstance(model, Model):
        return [model]

    # helper to resolve model of various types
    def resolve_model(m: str | Model) -> Model:
        return get_model(
            model=m,
            base_url=model_base_url,
            config=config,
            **model_args,
        )

    # str to list
    if isinstance(model, str):
        model = [m.strip() for m in model.split(",")]

    # resolve models
    return [resolve_model(m) for m in model]


def resolve_reasoning_history(
    messages: list[ChatMessage],
    config: GenerateConfig,
    model_api: ModelAPI,
) -> list[ChatMessage]:
    # determine up front if we have any reasoning content
    have_reasoning = any(
        [
            isinstance(m, ChatMessageAssistant)
            and isinstance(m.content, list)
            and any([c for c in m.content if isinstance(c, ContentReasoning)])
            for m in messages
        ]
    )
    if not have_reasoning:
        return messages

    # determine reasoning history configuration
    reasoning_history = (
        config.reasoning_history if config.reasoning_history is not None else "auto"
    )

    # see if the provider is forcing a reasoning history
    force = model_api.force_reasoning_history()
    if force is not None:
        reasoning_history = force
    # if it's 'auto' then defer to the provider
    elif reasoning_history == "auto":
        reasoning_history = model_api.auto_reasoning_history()

    # generate a version of message history with the correct history
    if reasoning_history == "all":
        resolved_messages: list[ChatMessage] = messages
    else:
        found_last = False
        resolved_messages = []
        for message in reversed(messages):
            if isinstance(message, ChatMessageAssistant) and isinstance(
                message.content, list
            ):
                # is there reasoning in this message?
                has_reasoning = any(
                    isinstance(c, ContentReasoning) for c in message.content
                )
                # remove it unless we are in "last" mode and haven't yet found last
                if has_reasoning:
                    if reasoning_history == "none" or found_last:
                        filtered = [
                            content
                            for content in message.content
                            if not isinstance(content, ContentReasoning)
                        ]
                        if len(filtered) != len(message.content):
                            message = edited_message(message, content=filtered)
                    found_last = True

            resolved_messages.append(message)

        # reverse them back
        resolved_messages.reverse()

    # return messages
    return resolved_messages


def resolve_tool_model_input(
    tdefs: list[ToolDef], messages: list[ChatMessage], hints: ToolCallModelInputHints
) -> list[ChatMessage]:
    # filter on tooldefs that have a model input handler
    tdefs = [tdef for tdef in tdefs if tdef.model_input is not None]

    # bail if there are no handlers
    if len(tdefs) == 0:
        return messages

    # don't mutate the original messages
    messages = list(messages)

    # extract tool messages
    tool_messages = [
        (position, message)
        for position, message in enumerate(messages)
        if isinstance(message, ChatMessageTool)
    ]
    # run model_input handlers over all tool_messages with the same function name
    for tdef in tdefs:
        assert tdef.model_input
        # filter messages down to just this tool
        tdef_tool_messages = [
            (position, message)
            for position, message in tool_messages
            if message.function == tdef.name
        ]
        # call the function for each tool, passing the index, total, and content
        for index, (position, message) in enumerate(tdef_tool_messages):
            # a copy, so a handler editing items in place changes neither the
            # conversation nor what its result is compared against
            content = (
                message.content
                if isinstance(message.content, str)
                else [item.model_copy(deep=True) for item in message.content]
            )
            model_input_content = tdef.model_input(
                index, len(tdef_tool_messages), content, hints
            )
            messages[position] = edited_message(message, content=model_input_content)

    # return modified messages
    return messages


MEDIA_PLACEHOLDERS: dict[type, str] = {
    ContentImage: "Image content is included below.",
    ContentDocument: "Document content is included below.",
}

MediaContentAccumulator: TypeAlias = tuple[list[Content], list[Content]]


def tool_result_media_as_user_message(
    messages: list[ChatMessage],
    extract_types: tuple[type, ...],
) -> list[ChatMessage]:
    """Move media content out of tool results into fabricated user messages.

    Tool responses will have matching media replaced with placeholder text,
    and the extracted content will appear in a new user message.
    """
    content_reducer = _make_content_reducer(extract_types)
    chat_messages: list[ChatMessage] = []
    pending_content: list[Content] = []
    tool_call_ids: list[str] = []
    source_ids: list[str] = []
    for message in messages:
        if (
            isinstance(message, ChatMessageTool)
            and isinstance(message.content, list)
            and any(isinstance(c, extract_types) for c in message.content)
        ):
            new_user_message_content, edited_tool_message_content = functools.reduce(
                content_reducer,
                message.content,
                (list[Content](), list[Content]()),
            )
            chat_messages.append(
                with_edited_id(
                    message,
                    ChatMessageTool(
                        content=edited_tool_message_content,
                        tool_call_id=message.tool_call_id,
                        function=message.function,
                    ),
                )
            )
            pending_content.extend(new_user_message_content)
            if message.tool_call_id:
                tool_call_ids.append(message.tool_call_id)
            if message.id:
                source_ids.append(message.id)
        elif isinstance(message, ChatMessageTool):
            chat_messages.append(message)
        else:
            if pending_content:
                chat_messages.append(
                    _media_user_message(pending_content, tool_call_ids, source_ids)
                )
            pending_content = []
            tool_call_ids = []
            source_ids = []
            chat_messages.append(message)
    if pending_content:
        chat_messages.append(
            _media_user_message(pending_content, tool_call_ids, source_ids)
        )
    return chat_messages


def _media_user_message(
    content: list[Content], tool_call_ids: list[str], source_ids: list[str]
) -> ChatMessageUser:
    message = ChatMessageUser(content=content, tool_call_id=tool_call_ids)
    return _with_derived_id("media", source_ids, message)


def _check_checkpoint_source_restored() -> None:
    """Refuse a sourced sample's model call in the solve until its agent has restored.

    A sample given a checkpoint source must not run from the start, and an
    agent that never enters ``checkpointer()`` would otherwise run (and pay
    for) the whole task before the end-of-run check fails it. Scorers, and
    anything outside the solve, are not refused.
    """
    from inspect_ai.log._samples import sample_active

    active = sample_active()
    if (
        active is not None
        and active.checkpoint_sourced
        and not active.checkpointer.was_entered
        and solving()
        and current_origin() != "scorer"
    ):
        raise RuntimeError(
            "sample was given a checkpoint source but its agent did not restore "
            "from it: a model was called before the agent entered checkpointer()"
        )


def _configured_system_message(content: str) -> ChatMessageSystem:
    """The configured system message, under one id per sample for each content."""
    from inspect_ai.log._samples import sample_active

    sample = sample_active()
    key = [sample.sample_uuid if sample is not None else None, content]
    return ChatMessageSystem(
        id=uuid(name=f"inspect-system-message:{json.dumps(key)}"), content=content
    )


_DerivedT = TypeVar("_DerivedT", bound=ChatMessage)


def _with_derived_id(kind: str, source_ids: list[str], message: _DerivedT) -> _DerivedT:
    """Give a message rebuilt on every model call an id from its sources and content.

    The same on every call, so the message is one message across a sample's
    model events (and one entry in the log's message pool), and different
    content from the same sources (another model's media support) is another.
    """
    if source_ids:
        message.id = uuid(
            name=f"inspect-{kind}:{json.dumps([source_ids, content_hash(message)])}"
        )
    return message


def _make_content_reducer(
    extract_types: tuple[type, ...],
) -> Callable[[MediaContentAccumulator, Content], MediaContentAccumulator]:
    """Return a content-level reducer that extracts the given media types."""

    def reducer(
        acc: MediaContentAccumulator, content: Content
    ) -> MediaContentAccumulator:
        new_user_message_content, edited_tool_message_content = acc
        for media_type, placeholder in MEDIA_PLACEHOLDERS.items():
            if isinstance(content, media_type) and media_type in extract_types:
                return new_user_message_content + [
                    content
                ], edited_tool_message_content + [ContentText(text=placeholder)]
        return new_user_message_content, edited_tool_message_content + [content]

    return reducer


# Functions to reduce consecutive user messages to a single user message -> required for some models
def tools_for_tool_choice(
    api: ModelAPI, tools: list[ToolInfo], tool_choice: ToolChoice
) -> tuple[list[ToolInfo], ToolChoice]:
    """The tools and tool choice `Model.generate()` sends to the provider.

    A `ToolFunction` choice keeps only the selected tool. With `"none"`, or no
    tools left, the tools are purged (unless the provider's `tools_required()`
    says otherwise) and the choice becomes `"none"`: some models (e.g. OpenAI
    and Mistral) get confused by tool definitions alongside `"none"` and 'semi'
    use them by placing the arguments in JSON in their output, while Anthropic
    errors if there are tools anywhere in the message stream and none defined.
    """
    if isinstance(tool_choice, ToolFunction):
        tools = [tool for tool in tools if tool.name == tool_choice.name]
    if tool_choice == "none" or len(tools) == 0:
        if not api.tools_required():
            tools = []
        tool_choice = "none"
    return tools, tool_choice


def collapse_consecutive_messages_for_api(
    messages: list[ChatMessage], api: ModelAPI
) -> list[ChatMessage]:
    # optionally collapse *consecutive* messages into one -
    # (some apis e.g. anthropic require this)
    if api.collapse_user_messages():
        messages = collapse_consecutive_user_messages(messages)

    if api.collapse_assistant_messages():
        messages = collapse_consecutive_assistant_messages(messages)

    if api.collapse_system_messages():
        messages = collapse_consecutive_system_messages(messages)

    return messages


def collapse_consecutive_user_messages(
    messages: list[ChatMessage],
) -> list[ChatMessage]:
    return functools.reduce(user_message_reducer, messages, [])


# Functions to reduce consecutive assistant messages to a single user message -> required for some models
def collapse_consecutive_assistant_messages(
    messages: list[ChatMessage],
) -> list[ChatMessage]:
    return functools.reduce(assistant_message_reducer, messages, [])


# Functions to reduce consecutive system messages to a single system message ->
# required for OpenRouter inference providers (e.g. AkashML, Parasail) that
# reject requests containing more than one system message.
def collapse_consecutive_system_messages(
    messages: list[ChatMessage],
) -> list[ChatMessage]:
    return functools.reduce(system_message_reducer, messages, [])


def user_message_reducer(
    messages: list[ChatMessage],
    message: ChatMessage,
) -> list[ChatMessage]:
    return consecutive_message_reducer(messages, message, ChatMessageUser)


def assistant_message_reducer(
    messages: list[ChatMessage],
    message: ChatMessage,
) -> list[ChatMessage]:
    return consecutive_message_reducer(messages, message, ChatMessageAssistant)


def system_message_reducer(
    messages: list[ChatMessage],
    message: ChatMessage,
) -> list[ChatMessage]:
    return consecutive_message_reducer(messages, message, ChatMessageSystem)


def consecutive_message_reducer(
    messages: list[ChatMessage],
    message: ChatMessage,
    message_type: Type[ChatMessage],
) -> list[ChatMessage]:
    if (
        isinstance(message, message_type)
        and len(messages) > 0
        and isinstance(messages[-1], message_type)
    ):
        messages[-1] = combine_messages(messages[-1], message, message_type)
    else:
        messages.append(message)
    return messages


def combine_messages(
    a: ChatMessage, b: ChatMessage, message_type: Type[ChatMessage]
) -> ChatMessage:
    # merge content
    if isinstance(a.content, str) and isinstance(b.content, str):
        content: str | list[Content] = f"{a.content}\n{b.content}"
    elif isinstance(a.content, list) and isinstance(b.content, list):
        content = a.content + b.content
    elif isinstance(a.content, str) and isinstance(b.content, list):
        content = [ContentText(text=a.content), *b.content]
    elif isinstance(a.content, list) and isinstance(b.content, str):
        content = a.content + [ContentText(text=b.content)]
    else:
        raise TypeError(
            f"Cannot combine messages with invalid content types: {a.content!r}, {b.content!r}"
        )

    # merge metadata (later message wins on conflicts)
    merged_metadata: dict[str, Any] = {}
    if a.metadata:
        merged_metadata.update(a.metadata)
    if b.metadata:
        merged_metadata.update(b.metadata)

    # track which messages were combined
    merged_metadata["combined_from"] = [a.id, b.id]

    # type-specific field merging
    if isinstance(a, ChatMessageAssistant) and isinstance(b, ChatMessageAssistant):
        merged_tool_calls = (a.tool_calls or []) + (b.tool_calls or [])
        combined: ChatMessage = ChatMessageAssistant(
            content=content,
            tool_calls=merged_tool_calls or None,
            model=b.model or a.model,
            source=b.source or a.source,
            metadata=merged_metadata or None,
        )
    elif isinstance(a, ChatMessageUser) and isinstance(b, ChatMessageUser):
        merged_tool_call_id = (a.tool_call_id or []) + (b.tool_call_id or [])
        combined = ChatMessageUser(
            content=content,
            tool_call_id=merged_tool_call_id or None,
            source=b.source or a.source,
            metadata=merged_metadata or None,
        )
    else:
        combined = message_type(
            content=content,
            source=b.source or a.source,
            metadata=merged_metadata or None,
        )
    return _with_derived_id(
        "combined", [id for id in (a.id, b.id) if id is not None], combined
    )


async def log_model_retry(
    model_name: str,
    retry_state: RetryCallState,
    qualified_model_name: str | None = None,
    is_auth_failure: Callable[[Exception], bool] | None = None,
) -> None:
    from inspect_ai._util.retry import (
        retry_error_summary,
        retry_error_type_status,
        sample_context_prefix,
    )

    prefix = sample_context_prefix()
    error = retry_error_summary(retry_state)
    # append the model's current window throughput so an operator watching
    # retries scroll by can gauge effective rate without a second surface
    # (`model_name` stays the bare display name; the registry is keyed by
    # the qualified name — see design/model-throughput.md)
    throughput = ""
    if qualified_model_name is not None:
        view = throughput_view(qualified_model_name)
        if view is not None:
            throughput = (
                f" [{view.output_tokens_per_second:,.0f} out-tok/s, "
                f"{view.retry_waits_active} in backoff]"
            )
    # a key that stays refused: its waits stop at their cap, so warn from there
    ex = retry_state.outcome.exception() if retry_state.outcome else None
    auth_failure = (
        is_auth_failure is not None
        and isinstance(ex, Exception)
        and is_auth_failure(ex)
    )
    warn_from = AUTH_FAILURE_MAX_WAIT if auth_failure else 60 * 20
    level = logging.WARNING if retry_state.upcoming_sleep >= warn_from else HTTP
    logger.log(
        level,
        f"{prefix}-> {model_name} retry {retry_state.attempt_number} "
        f"(retrying in {retry_state.upcoming_sleep:,.0f} seconds){error}{throughput}",
    )

    # notify hooks of the retry (useful for surfacing time spent in rate limiting)
    from inspect_ai.hooks._hooks import emit_model_retry

    exception_type, status_code = retry_error_type_status(retry_state)
    await emit_model_retry(
        model_name=model_name,
        attempt=retry_state.attempt_number,
        wait_time=retry_state.upcoming_sleep,
        exception_type=exception_type,
        status_code=status_code,
    )


def init_active_model(model: Model, config: GenerateConfig) -> None:
    active_model_context_var.set(model)
    set_active_generate_config(config)


def active_model() -> Model | None:
    """The model currently being evaluated.

    Returns:
       The model currently being evaluated.
    """
    return active_model_context_var.get(None)


# Mapping (not dict) so that pre-typed user dicts like dict[str, list[str]]
# type-check — dict is invariant in its value type, Mapping is covariant
ModelRoles: TypeAlias = Mapping[str, str | Model | Sequence[str | Model]]
"""Assignment of models to named roles (e.g. the `model_roles` argument to `eval()` or `Task`).

Maps a role name to a model (name or `Model` instance) or to a list of
models. Assigned roles are looked up with `get_model(role=...)` or
`model_roles()` (to *reference* a role, e.g. from a scorer, see `ModelRole`).
"""


def init_model_roles(roles: dict[str, Model | list[Model]]) -> None:
    _model_roles.set(roles)


def model_roles() -> dict[str, Model | list[Model]]:
    """Model roles.

    Get the model roles defined for the current task. A role maps to a single
    `Model`, or to a list of models when a list was assigned to the role (e.g.
    via the `model_roles` argument to `eval()`). Call this method only within a
    running solver or agent execution (it's not available during task
    construction).
    """
    return _model_roles.get()


def active_model_event_id() -> str | None:
    """The `uuid` of the `ModelEvent` for the model call attempt in progress.

    For code running inside a model call (e.g. a `ModelAPI` that wraps
    another provider) to link its own records to that call's event. Each
    attempt has its own event, so a retry gets a new id.

    Returns:
        The event's `uuid`, or `None` outside a model call attempt.
    """
    from inspect_ai.log._samples import _active_model_event

    event = _active_model_event.get()
    return event.uuid if event is not None else None


active_model_context_var: ContextVar[Model | None] = ContextVar("active_model")

_model_roles: ContextVar[dict[str, Model | list[Model]]] = ContextVar(
    "model_roles", default={}
)


class ModelEventSink(Protocol):
    """Recipient of `ModelEvent` emissions when installed via `use_model_event_sink`.

    A sink decides under which span each `generate()` runs, and when each of its `ModelEvent`s reaches the transcript:

    - `on_start(input) -> str | None` (optional): called once per `generate()`, after its input is prepared and before a sentinel's `BeforeGenerate` stage. It returns the span the whole generate runs under (`None` for the current span, which then gives the conversation as the current span's id would). The span's `SpanBeginEvent` must already be in the transcript when `on_start` returns; an unknown span, or a value that is neither `None` nor a span id, fails the generate with a `ValueError` before any event is recorded. Each attempt's `ModelEvent` is created in that span, and a live sentinel takes the generate's conversation from it: the innermost `agent` span at or above it, as replay does from the log. Bookkeeping a sink does once per generate (rather than once per attempt) belongs here.
    - `on_pending(event)` and `on_complete(event)`: called once per attempt (retries included), when its event is created and when it completes. The sink emits the event to the transcript (`_event` and `_event_updated`) when it chooses.

    A sink may still place an event in another span by setting `event.span_id` in `on_pending`. The log keeps that placement, but a live sentinel follows the `on_start` span (or the span current when `generate()` was called, without `on_start`), so its history can differ from what replay rebuilds from the log. To keep the two consistent, implement `on_start` and do not move the event afterwards.

    A sentinel's own model calls (its monitors, while a generate stage runs) are not routed to the sink. All other `_record_model_interaction` behavior (call recording, usage accounting, retry handling, the active-model-event context) is unaffected.
    """

    def on_pending(self, event: "ModelEvent") -> None:
        """Called immediately after the pending event is constructed (before generation)."""
        ...

    def on_complete(self, event: "ModelEvent") -> None:
        """Called after generation completes (output / error / call populated, `pending=None`)."""
        ...


@runtime_checkable
class _StartingModelEventSink(ModelEventSink, Protocol):
    def on_start(self, input: list[ChatMessage]) -> str | None: ...


_model_event_sink: ContextVar[ModelEventSink | None] = ContextVar(
    "_model_event_sink", default=None
)


class CollectedGeneration(NamedTuple):
    """A generation collected by `collect_model_events`."""

    event: "ModelEvent"
    model: "Model"
    """The model that made it (models sharing a name can differ in endpoint or account)."""


class _ModelEventCollector:
    """A `collect_model_events` block's events; `None` once the block exits.

    Tasks the block starts inherit the collector and may outlive it, as may an
    attempt in flight when it exits. Closing it lets their later events go
    uncollected and unreferenced.
    """

    def __init__(self, events: list[CollectedGeneration]) -> None:
        self.events: list[CollectedGeneration] | None = events


_model_event_collectors: ContextVar[tuple[_ModelEventCollector, ...]] = ContextVar(
    "_model_event_collectors", default=()
)


class _Snapshot(NamedTuple):
    message: weakref.ReferenceType[ChatMessage]
    hash: bytes
    """SHA-256 of the message's `logged_json()`."""


_message_snapshots: dict[str | int, _Snapshot] = {}
"""Latest snapshot of each message, held while a logged event holds it.

Keyed by message id, or by `id()` of the live message when it has none.
Each hit is confirmed against the serialization hash, so an address reused
by another message can only find a copy that serializes the same.
"""


def _snapshot_messages(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Copy messages so later in-place edits do not change a logged input.

    Each message is deep copied unless the last copy made for it still
    serializes the same (as the log records it), in which case that copy is
    reused. Successive events then share the objects of unchanged messages,
    which keeps memory proportional to message versions and lets the log's
    message pool dedup them by identity. A completed event's output messages
    are copied the same way (`_snapshot_output`), so an agent that edits the
    assistant message it appended does not change the earlier event's
    output, and the next input reuses that copy. This holds while a message
    keeps its id (or, without one, is the same live object); preparation
    that creates new messages with fresh ids each generation
    (reasoning-history filtering, tool `model_input` rewriting, media
    extraction) still copies them every time. Only the latest copy for an id
    is reused, so alternating different versions with the same id (handoff
    filters, concurrent epochs) copies on each switch. The comparison
    serializes every message on each call, so its cost grows with the inline
    media (base64 data URIs) in the history and can exceed deep copying,
    which shares those strings.

    A message that can't be serialized or deep copied (a numpy array or a
    lock in its metadata, nesting past the recursion limit) is logged as the
    live message, as before snapshots, so later edits to it still show in
    the event. Serializing must leave values unchanged: an iterator in a
    message is consumed by the comparison, as writing the log consumes it.
    """
    return [_snapshot_message(message) for message in messages]


def _snapshot_output(output: ModelOutput) -> ModelOutput:
    """Copy of `output` whose choice messages are snapshots (`_snapshot_messages`)."""
    return output.model_copy(
        update={
            "choices": [
                choice.model_copy(update={"message": _snapshot_message(choice.message)})
                for choice in output.choices
            ]
        }
    )


_MessageT = TypeVar("_MessageT", bound=ChatMessage)


def _snapshot_message(message: _MessageT) -> _MessageT:
    key = message.id if message.id is not None else id(message)
    # any value can fail to serialize or copy, in any way: log it live
    try:
        logged = logged_json(message)
        if logged is None:
            return message
        digest = hashlib.sha256(logged).digest()
        entry = _message_snapshots.get(key)
        snapshot = entry.message() if entry and entry.hash == digest else None
        # the logged JSON includes the role, so a hit has the message's type
        if isinstance(snapshot, type(message)):
            return snapshot
        copied = deepcopy(message)
    except Exception:
        return message
    _message_snapshots[key] = _Snapshot(
        weakref.ref(copied, _forget_snapshot(key)), digest
    )
    return copied


def _forget_snapshot(
    key: str | int,
) -> Callable[[weakref.ReferenceType[ChatMessage]], None]:
    def forget(ref: weakref.ReferenceType[ChatMessage]) -> None:
        entry = _message_snapshots.get(key)
        if entry is not None and entry.message is ref:
            del _message_snapshots[key]

    return forget


@contextlib.contextmanager
def use_model_event_sink(sink: ModelEventSink | None) -> Iterator[None]:
    """Route `ModelEvent` emissions to *sink* for the duration of the block.

    Passing `None` is a no-op (transcript emission continues as usual).
    """
    if sink is None:
        yield
        return
    token = _model_event_sink.set(sink)
    try:
        yield
    finally:
        _model_event_sink.reset(token)


@contextlib.contextmanager
def collect_model_events() -> Iterator[list[CollectedGeneration]]:
    """Collect the `ModelEvent` of each attempt that completes in the block.

    Only generations started in the block's context (including tasks it starts)
    are collected, wherever their events are emitted (transcript or
    `ModelEventSink`), so finding them does not visit other concurrent model
    calls in the sample. Blocks nest: an outer block also collects the
    generations of an inner one. Collection ends when the block exits: an
    attempt completing later, in a task outliving the block or in flight when
    it exits, is not collected.
    """
    events: list[CollectedGeneration] = []
    collector = _ModelEventCollector(events)
    token = _model_event_collectors.set((*_model_event_collectors.get(), collector))
    try:
        yield events
    finally:
        collector.events = None
        _model_event_collectors.reset(token)


@contextlib.contextmanager
def suspend_model_event_sink() -> Iterator[None]:
    """Emit `ModelEvent`s straight to the transcript for the block, whatever sink is installed."""
    token = _model_event_sink.set(None)
    try:
        yield
    finally:
        _model_event_sink.reset(token)


@contextlib.contextmanager
def _model_event_sink_span(input: list[ChatMessage]) -> Iterator[None]:
    sink = _model_event_sink.get()
    if not isinstance(sink, _StartingModelEventSink):
        yield
        return
    span_id = sink.on_start(input)
    if span_id is not None and (not isinstance(span_id, str) or not span_id):
        raise ValueError(
            f"ModelEventSink.on_start must return None or a span id, not {span_id!r}."
        )
    from inspect_ai.log._transcript import transcript

    current = current_span_id()
    named = span_id if span_id is not None else current
    agent_span_id = transcript()._agent_span(named) if named is not None else None
    if span_id is not None and span_id != current:
        with in_span(span_id, agent_span_id):
            yield
    elif agent_span_id != current_agent_span_id():
        # the current span can be set apart from its agent span (`parent_span()`);
        # keeping it keeps a rotating checkpoint span followed
        with in_agent_span(agent_span_id):
            yield
    else:
        yield


_generation_observer: ContextVar[
    Callable[[ModelOutput, "ModelEvent | None"], None] | None
] = ContextVar("_generation_observer", default=None)


@contextlib.contextmanager
def observe_generations(
    observer: Callable[[ModelOutput, "ModelEvent | None"], None],
) -> Iterator[None]:
    """Call `observer` with each output `generate()` returns and its `ModelEvent`.

    For the duration of the block, in this context and tasks started from it.
    The output is the object `generate()` returns (or a `ModelRefusalError`
    carries), so a caller can tell which generation produced an output it is
    handed by identity. The event is None for an output with no event of its
    own (a refusal a sidecar decided, recovered after the provider's error,
    whose call's event records the error). An inner block replaces the
    observer for its duration.
    """
    token = _generation_observer.set(observer)
    try:
        yield
    finally:
        _generation_observer.reset(token)


_requested_model: ContextVar[str | None] = ContextVar("_requested_model", default=None)


@contextlib.contextmanager
def requested_model(name: str) -> Iterator[None]:
    """Record `name` as `ModelEvent.requested_model` for every generation in the block.

    Not part of the public API.
    """
    token = _requested_model.set(name)
    try:
        yield
    finally:
        _requested_model.reset(token)


# shared contexts for asyncio tasks
def set_total_messages(input: str | list[ChatMessage]) -> None:
    from inspect_ai.log._samples import set_active_sample_total_messages

    total_messages = 1 if isinstance(input, str) else len(input)

    # set total messages
    set_active_sample_total_messages(total_messages)


def init_model_usage(initial_usage: dict[str, ModelUsage] | None = None) -> None:
    # explicit intialization
    if initial_usage is not None:
        model_usage_context_var.set(initial_usage)

    # default initialization (ignore if we've already been explicitly intialized)
    elif len(model_usage_context_var.get()) == 0:
        model_usage_context_var.set({})


def init_sample_model_usage(
    initial_usage: dict[str, ModelUsage] | None = None,
) -> None:
    sample_model_usage_context_var.set(
        dict(initial_usage) if initial_usage is not None else {}
    )


def init_sample_model_data(
    initial_model_usage: dict[str, ModelUsage] | None = None,
    initial_role_usage: dict[str, ModelUsage] | None = None,
    initial_model_fallbacks: dict[tuple[str, str], int] | None = None,
) -> None:
    """Initialize all per-sample model accumulators (usage, role usage, fallbacks)."""
    init_sample_model_usage(initial_model_usage)
    init_sample_role_usage(initial_role_usage)
    init_sample_model_fallbacks(initial_model_fallbacks)


def init_sample_model_fallbacks(
    initial_fallbacks: dict[tuple[str, str], int] | None = None,
) -> None:
    sample_model_fallbacks_context_var.set(
        dict(initial_fallbacks) if initial_fallbacks is not None else {}
    )


def init_role_usage(initial_usage: dict[str, ModelUsage] | None = None) -> None:
    if initial_usage is not None:
        role_usage_context_var.set(initial_usage)
    elif len(role_usage_context_var.get()) == 0:
        role_usage_context_var.set({})


def init_sample_role_usage(
    initial_usage: dict[str, ModelUsage] | None = None,
) -> None:
    sample_role_usage_context_var.set(
        dict(initial_usage) if initial_usage is not None else {}
    )


def _check_limits_before_dispatch(model: Model | None = None) -> None:
    """Refuse a provider dispatch once a token, cost or turn limit has been reached.

    A further call could only exceed a reached limit. Raises every reached
    limit (see `check_limits()`). Called on every attempt (a concurrent call
    can reach a limit while a retry waits), after the cache lookup (a cache
    hit sends nothing, so it is never refused).

    Args:
        model: The model about to be called. When given, a call to a model
            with no cost data of its own is refused under a cost limit (see
            `under_cost_limit()`), since the limit could not meter it. The
            sandbox bridge's admission check passes none: a request it admits
            may be served without a provider call. So does a fetch of what a
            sentinel sidecar holds for a paused call: it calls no provider,
            and the attempt it fetches for was checked when it was sent. A
            continuation the provider's code sends after the fetched reply
            belongs to that attempt, as it does when nothing is paused.

    Raises:
        LimitExceededError: If a token, cost or turn limit has been reached.
        UnmeteredCallError: If `model` has no cost data under a cost limit.
    """
    check_limits(raise_for_equal=True)
    if model is not None and under_cost_limit():
        message = unpriced_model_message(model)
        if message is not None:
            raise UnmeteredCallError(message)


def unpriced_model_message(model: Model) -> str | None:
    """Why a cost limit cannot meter calls to `model`, or `None` when it has cost data of its own.

    Only the model's own cost data counts, not that of the models a provider
    reports served a call (as for a router).
    """
    from inspect_ai.model._model_info import _get_model_info_direct

    # direct (non provider-resolving) lookup: the model is already
    # instantiated, so resolving a provider would re-instantiate it
    # (reloading local weights)
    info = _get_model_info_direct(model)
    if info is not None and info.cost is not None:
        return None
    return (
        "cost_limit requires cost data for every model called under it. "
        f"No cost data for '{model}'. "
        f"{_how_to_price(in_database=info is not None)} to configure pricing."
    )


def _how_to_price(in_database: bool) -> str:
    """How to give a model cost data: `set_model_cost()` (and so `--model-cost-config`) accepts only models the model database knows."""
    return (
        "Use set_model_cost() or --model-cost-config"
        if in_database
        else "It is not in the model database, so use "
        "set_model_info() with a ModelInfo that includes cost"
    )


def record_and_check_model_usage(
    model: Model,
    usage: ModelUsage | None,
    role: str | None = None,
    output: ModelOutput | None = None,
    *,
    turn: bool = False,
) -> None:
    """Record a model call into the limits that meter it, then check them once.

    The call is recorded into every token and cost limit (when it has usage)
    and, for a generation, every turn limit, before one check raises every
    limit the call exceeded (see `check_limits()`).

    Args:
        model: The model called.
        usage: The call's usage, or `None` when it reported none (a cache
            hit, or a compaction without usage).
        role: The model's role, for role usage.
        output: The call's output, used to price it.
        turn: Whether the call is a generation, which counts a turn.
    """
    from inspect_ai.log._samples import set_active_sample_total_turns

    total_cost: float | None = None
    if usage is not None:
        # full "provider/model" identifier, used as the usage-bookkeeping dict key
        model_name = f"{model}"

        # compute cost and set on usage before recording (so ModelUsage.__add__
        # accumulates it in the per-model usage dicts)
        total_cost = model_usage_cost(model, usage, output)
        if total_cost is not None:
            usage.total_cost = total_cost

        _add_model_usage(model_name, usage, role)

        # record into the process-global throughput registry (cache hits pass
        # no usage, which keeps cached reads, which consume no provider
        # capacity, out of the reported rate)
        record_generate(model_name, usage)

        record_model_usage(usage)
        if total_cost is not None:
            record_model_cost(total_cost)

        # before the check, so the control channel sees the usage that
        # tripped a limit
        _show_sample_usage(cost=total_cost is not None)

    if turn:
        record_turn()
        # before the check, so the control channel counts the turn that
        # tripped a limit
        set_active_sample_total_turns(turn_count() or 0)

    check_limits()


def record_sidecar_judging_usage(model: str, role: str, usage: ModelUsage) -> None:
    """Record a sentinel sidecar's judge-model usage in the sample's and the eval's usage, by model and by role.

    The sidecar made the calls on its own key, so they count toward no token
    or cost limit and toward none of this process's model throughput. Usage
    the sidecar didn't price is priced from this process's cost data for the
    model, where it has some, as the call would be in process. Cache writes
    are priced at the standard rate, as the sidecar doesn't say how long its
    cache entries were written to last.
    """
    from inspect_ai.model._model_info import _get_model_info_direct

    if usage.total_cost is None:
        # by the model's name only: no provider is loaded for a model this
        # process never calls
        info = _get_model_info_direct(model)
        if info is not None and info.cost is not None:
            usage = usage.model_copy(
                update={"total_cost": compute_model_cost(info.cost, usage)}
            )
    _add_model_usage(model, usage, role)
    _show_sample_usage(cost=usage.total_cost is not None)


def _add_model_usage(model_name: str, usage: ModelUsage, role: str | None) -> None:
    """Add a call's usage to the sample's and the eval's usage, by model, and by role where it has one."""
    set_model_usage(model_name, usage, sample_model_usage_context_var.get(None))
    set_model_usage(model_name, usage, model_usage_context_var.get(None))
    if role is not None:
        set_model_usage(role, usage, sample_role_usage_context_var.get(None))
        set_model_usage(role, usage, role_usage_context_var.get(None))


def _show_sample_usage(cost: bool) -> None:
    """Show the running sample's usage, and its cost where the call was priced, to the control channel."""
    from inspect_ai.log._samples import (
        set_active_sample_token_limit_usage,
        set_active_sample_total_cost,
        set_active_sample_total_tokens,
    )

    set_active_sample_total_tokens(sample_total_tokens())
    set_active_sample_token_limit_usage(token_limit_usage())
    if cost:
        set_active_sample_total_cost(sample_total_cost())


def model_usage_cost(
    model: Model, usage: ModelUsage, output: ModelOutput | None = None
) -> float | None:
    """Cost of a call's usage, priced by the model that served it.

    When the provider reports that another model served the call (see
    `ModelAPI.served_model_usage()`), each part is priced at its serving
    model's rates (the cost the provider gives, else the model's cost data). A serving model with no cost data that the model database
    identifies as the called model (e.g. a dated snapshot of it) is priced at
    the called model's rates. Otherwise, if a serving model has no cost data,
    the whole call is priced at the called model's rates and a warning is
    logged once.

    Model info lookups are direct (not provider-resolving): the model is
    already instantiated, so resolving a provider would re-instantiate it
    (reloading local weights).

    Returns:
        Cost in dollars, or `None` when there is no cost data.
    """
    from inspect_ai.model._model_info import _get_model_info_direct

    # providers with a configurable prompt-cache TTL (currently Anthropic)
    # report the billed TTL; longer TTLs bill cache writes at a higher rate
    cache_ttl = model.api.cache_write_ttl()

    # info is None for models with no database entry (e.g. mock models)
    info = _get_model_info_direct(model)
    called_cost = info.cost if info is not None else None

    served = model.api.served_model_usage(output) if output is not None else None
    if served:
        served_cost = 0.0
        for part in served:
            part_info = _get_model_info_direct(part.model)
            part_cost = part.cost
            if part_cost is None and part_info is not None:
                part_cost = part_info.cost
            if part_cost is None and same_model(part_info, info):
                part_cost = called_cost
            if part_cost is None:
                if called_cost is not None:
                    how = _how_to_price(in_database=part_info is not None)
                    warn_once(
                        logger,
                        f"No cost data for model '{part.model}', which served a "
                        f"request to '{model}'. Pricing the request at the rates "
                        f"of '{model}'. {how} to add pricing for '{part.model}'.",
                    )
                break
            served_cost += compute_model_cost(part_cost, part.usage, cache_ttl)
        else:
            return served_cost

    if called_cost is None:
        return None
    return compute_model_cost(called_cost, usage, cache_ttl)


def same_model(a: ModelInfo | None, b: ModelInfo | None) -> bool:
    """Whether two model info entries describe the same model (e.g. two snapshots)."""
    return (
        a is not None
        and b is not None
        and a.model is not None
        and (a.organization, a.model) == (b.organization, b.model)
    )


def set_model_usage(
    model: str, usage: ModelUsage, model_usage: dict[str, ModelUsage] | None
) -> None:
    if model_usage is not None:
        total_usage = model_usage.get(model, ModelUsage())
        total_usage += usage
        model_usage[model] = total_usage


def model_usage() -> dict[str, ModelUsage]:
    return model_usage_context_var.get()


model_usage_context_var: ContextVar[dict[str, ModelUsage]] = ContextVar(
    "model_usage", default={}
)


def sample_model_usage() -> dict[str, ModelUsage]:
    return sample_model_usage_context_var.get()


def role_usage() -> dict[str, ModelUsage]:
    return role_usage_context_var.get()


def sample_role_usage() -> dict[str, ModelUsage]:
    return sample_role_usage_context_var.get()


def sample_total_tokens() -> int:
    total_tokens = [usage.total_tokens for usage in iter(sample_model_usage().values())]
    return sum(total_tokens)


sample_model_usage_context_var: ContextVar[dict[str, ModelUsage]] = ContextVar(
    "sample_model_usage", default={}
)


def record_sample_model_fallback(output: ModelOutput) -> None:
    """Accumulate a model fallback from a generate call into the active sample."""
    from inspect_ai.log._samples import set_active_sample_fallback_models

    if output.fallback is None:
        return
    fallbacks = sample_model_fallbacks_context_var.get(None)
    if fallbacks is not None:
        key = (output.fallback.model, output.fallback.fallback_model)
        fallbacks[key] = fallbacks.get(key, 0) + output.fallback.count

        # surface serving models on the active sample for realtime display
        set_active_sample_fallback_models(
            list(dict.fromkeys(fallback_model for _, fallback_model in fallbacks))
        )


def sample_model_fallbacks() -> list[ModelFallback]:
    """Model fallbacks accumulated for the active sample.

    Rollup entries carry (model, fallback_model, count) only — per-call
    diagnostics remain on each ModelEvent's `output.fallback.metadata`.
    """
    return [
        ModelFallback(model=model, fallback_model=fallback_model, count=count)
        for (
            model,
            fallback_model,
        ), count in sample_model_fallbacks_context_var.get().items()
    ]


sample_model_fallbacks_context_var: ContextVar[dict[tuple[str, str], int]] = ContextVar(
    "sample_model_fallbacks", default={}
)


role_usage_context_var: ContextVar[dict[str, ModelUsage]] = ContextVar(
    "role_usage", default={}
)


sample_role_usage_context_var: ContextVar[dict[str, ModelUsage]] = ContextVar(
    "sample_role_usage", default={}
)


# Anthropic bills 1-hour cache writes at 2x the base input price, against 1.25x
# for the default 5-minute writes, so a 1-hour write costs 2 / 1.25 times what
# `ModelCost.input_cache_write` (the 5-minute rate) records.
# https://platform.claude.com/docs/en/build-with-claude/prompt-caching#pricing
CACHE_WRITE_1H_MULTIPLIER = 2.0 / 1.25


def compute_model_cost(
    cost_data: ModelCost, usage: ModelUsage, cache_ttl: str | None = None
) -> float:
    """Compute cost for a model call based on usage and cost data.

    Args:
        cost_data: Per-token pricing for the model.
        usage: Token counts for the call.
        cache_ttl: Prompt cache TTL used for the call (e.g. `"1h"`), for
            providers that bill longer-lived cache writes at a higher rate.
            `None` (the default) bills cache writes at `input_cache_write`.

    Returns:
        Cost in dollars.
    """
    cost = usage.input_tokens * cost_data.input / 1_000_000
    cost += usage.output_tokens * cost_data.output / 1_000_000

    if usage.input_tokens_cache_write is not None:
        input_cache_write = cost_data.input_cache_write
        if cache_ttl == "1h":
            input_cache_write *= CACHE_WRITE_1H_MULTIPLIER
        cost += usage.input_tokens_cache_write * input_cache_write / 1_000_000
    if usage.input_tokens_cache_read is not None:
        cost += usage.input_tokens_cache_read * cost_data.input_cache_read / 1_000_000

    return cost


def sample_total_cost() -> float:
    """Get total cost across all models for the current sample."""
    return sum(
        usage.total_cost
        for usage in sample_model_usage().values()
        if usage.total_cost is not None
    )
