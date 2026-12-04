import functools
import json
import os
import re
import time
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, field
from logging import getLogger
from typing import (
    Any,
    Collection,
    Iterable,
    Literal,
    NamedTuple,
    Sequence,
    Tuple,
    TypeGuard,
    Union,
    cast,
)

import anthropic
import httpx2
from anthropic import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncAnthropic,
    AsyncAnthropicBedrock,
    AsyncAnthropicFoundry,
    AsyncAnthropicVertex,
    BadRequestError,
    NotGiven,
)
from anthropic.lib.streaming import AsyncMessageStream
from anthropic.types import (
    AssistantMessageParam,
    Base64PDFSourceParam,
    BrowserStateBlockParam,
    CacheControlEphemeralParam,
    CitationsConfigParam,
    CodeExecutionToolResultBlock,
    CodeExecutionToolResultBlockParam,
    Container,
    ContentBlock,
    ContentBlockParam,
    ContentBlockSourceParam,
    DocumentBlockParam,
    ImageBlockParam,
    Message,
    MessageContentParam,
    MessageParam,
    OutputConfigParam,
    PlainTextSourceParam,
    RedactedThinkingBlock,
    RedactedThinkingBlockParam,
    ServerToolUseBlock,
    ServerToolUseBlockParam,
    SystemMessageParam,
    TextBlock,
    TextBlockParam,
    ThinkingBlock,
    ThinkingBlockParam,
    ToolChoiceAnyParam,
    ToolChoiceAutoParam,
    ToolChoiceNoneParam,
    ToolChoiceParam,
    ToolChoiceToolParam,
    ToolParam,
    ToolReferenceBlockParam,
    ToolResultBlockParam,
    ToolTextEditor20250124Param,
    ToolUseBlock,
    ToolUseBlockParam,
    UserMessageParam,
    WebSearchResultBlock,
    WebSearchTool20250305Param,
    WebSearchTool20260209Param,
    WebSearchToolRequestErrorParam,
    WebSearchToolResultBlock,
    WebSearchToolResultBlockParam,
    WebSearchToolResultError,
)
from anthropic.types.beta import (
    BetaAdvisorTool20260301Param,
    BetaAdvisorToolResultBlock,
    BetaAdvisorToolResultBlockParam,
    BetaBashCodeExecutionResultBlockParam,
    BetaBashCodeExecutionToolResultBlock,
    BetaBashCodeExecutionToolResultBlockParam,
    BetaCodeExecutionTool20250825Param,
    BetaCompact20260112EditParam,
    BetaCompactionBlock,
    BetaCompactionBlockParam,
    BetaComputerToolset20260801Param,
    BetaDirectCaller,
    BetaFallbackBlock,
    BetaFallbackBlockParam,
    BetaInputTokensTriggerParam,
    BetaMCPToolResultBlock,
    BetaMCPToolUseBlock,
    BetaMCPToolUseBlockParam,
    BetaMemoryTool20250818Param,
    BetaRedactedThinkingBlock,
    BetaRequestMCPServerToolConfigurationParam,
    BetaRequestMCPServerURLDefinitionParam,
    BetaRequestMCPToolResultBlockParam,
    BetaServerToolUseBlock,
    BetaServerToolUseBlockParam,
    BetaTextBlock,
    BetaTextBlockParam,
    BetaTextEditorCodeExecutionToolResultBlock,
    BetaTextEditorCodeExecutionToolResultBlockParam,
    BetaThinkingBlock,
    BetaToolBash20250124Param,
    BetaToolComputerUse20250124Param,
    BetaToolComputerUse20251124Param,
    BetaToolTextEditor20241022Param,
    BetaToolTextEditor20250429Param,
    BetaToolTextEditor20250728Param,
    BetaToolUseBlock,
    BetaWebFetchTool20250910Param,
    BetaWebFetchTool20260209Param,
    BetaWebFetchToolResultBlock,
    BetaWebFetchToolResultBlockParam,
    BetaWebSearchToolResultBlock,
)
from anthropic.types.document_block_param import Source
from anthropic.types.web_search_tool_result_block_param_content_param import (
    WebSearchToolResultBlockParamContentParam,
)
from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError
from typing_extensions import override

from inspect_ai._util.constants import BASE_64_DATA_REMOVED, NO_CONTENT
from inspect_ai._util.content import (
    Content,
    ContentData,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
)
from inspect_ai._util.error import PrerequisiteError, exception_message
from inspect_ai._util.hash import mm3_hash
from inspect_ai._util.http import (
    is_retryable_http_status,
    parse_retry_after_from_exception,
)
from inspect_ai._util.http_defaults_httpx2 import (
    DEFAULT_REQUEST_TIMEOUT,
    REQUEST_TIMEOUT_ENV,
    connect_timeout,
    default_async_client,
    default_timeout,
)
from inspect_ai._util.images import inline_media_data, inline_media_data_uri
from inspect_ai._util.json import to_json_str_safe
from inspect_ai._util.logger import warn_once
from inspect_ai._util.trace import trace_message
from inspect_ai._util.url import data_uri_mime_type, data_uri_to_base64
from inspect_ai.log._samples import (
    sample_active,
    set_active_model_event_call,
)
from inspect_ai.model._compaction.edit import (
    TOOL_RESULT_REMOVED,
    is_result_cleared,
)
from inspect_ai.model._internal import (
    CONTENT_INTERNAL_TAG,
    content_internal_tag,
    parse_content_with_internal_blocks,
)
from inspect_ai.model._retry import batch_admin_retry_config
from inspect_ai.tool import ToolCall, ToolChoice, ToolFunction, ToolInfo
from inspect_ai.tool._mcp._config import MCPServerConfigHTTP
from inspect_ai.tool._mcp._remote import (
    is_mcp_server_tool,
    mcp_server_config,
    redact_anthropic_mcp_servers,
    redact_anthropic_sdk_debug_log,
)
from inspect_ai.tool._tools._computer._computer import is_computer_tool_info
from inspect_ai.util._json import (
    JSON_SCHEMA_EXTENDED_FIELDS,
    json_schema_dump,
    set_additional_properties_false,
)
from inspect_ai.util._limit import usage_reported

from ..._util.httpx import httpx_classify_retry
from .._call_tools import TOOL_CALLS_FAIL_FAST, repeated_call_ids
from .._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from .._generate_config import GenerateConfig, normalized_batch_config
from .._model import ModelAPI, RetryDecision
from .._model_call import ModelCall, as_error_response
from .._model_output import (
    ChatCompletionChoice,
    ModelFallback,
    ModelOutput,
    ModelUsage,
    ServedModelUsage,
    StopCategory,
    StopDetails,
    StopReason,
    collect_stop_details,
    sum_usage,
    usage_input_tokens,
)
from .._providers._anthropic_citations import (
    to_anthropic_citation,
    to_inspect_citation,
)
from .._reasoning import effort_to_reasoning_tokens
from .._stream import (
    NoStreamDataError,
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_progress,
    report_model_stream_start,
)
from ._anthropic_batch import AnthropicBatcher
from ._anthropic_max_tokens import (
    ANTHROPIC_HIGH_EFFORT_MAX_TOKENS,
    ANTHROPIC_MAX_TOKENS,
    anthropic_effort_max_tokens,
)
from ._first_party import FRONTIER_MODELS
from .util import (
    check_azure_deployment_mismatch,
    environment_prerequisite_error,
    forced_tool_choice_degraded_metadata,
    is_claude_4_0_model,
    is_claude_fable_5_1_model,
    is_claude_fable_5_2_model,
    is_claude_haiku_5_5_model,
    is_claude_opus_5_5_model,
    is_claude_sonnet_5_5_model,
    is_forced_tool_choice,
    model_base_url,
    normalize_stream_arg,
    rejects_forced_tool_choice,
    require_azure_base_url,
    resolve_api_key,
)
from .util.hooks import HttpxHooks

logger = getLogger(__name__)

ANTHROPIC_GENERATE_TIMEOUT = 1800.0
"""Read deadline (seconds) for generate calls."""

AUTO_STREAMING_MAX_TOKENS = 8192
"""`max_tokens` at or above which generate streams by default."""

ANTHROPIC_API_KEY = "ANTHROPIC_API_KEY"
AZUREAI_ANTHROPIC_API_KEY = "AZUREAI_ANTHROPIC_API_KEY"

_SAMPLING_PARAM_WARNING = (
    "anthropic models do not support the '{parameter}' parameter "
    "(removed in API version 2026-10-21)."
)
_REASONING_TOKENS_UNSUPPORTED_ERROR = (
    "anthropic model '{model}' does not support 'reasoning_tokens' (extended "
    "thinking with an explicit token budget was removed in Claude 4.7). Use "
    "'reasoning_effort' to control reasoning depth instead."
)
_DISABLED_THINKING_EFFORT_WARNING = (
    "anthropic model '{model}' rejects turning thinking off (reasoning_effort="
    "'none') combined with effort above 'high'; clamping effort to 'high'."
)
_FORCED_TOOL_CHOICE_WARNING = (
    "anthropic model '{model}' does not support forced tool choice "
    "(tool_choice 'any' or a specific tool returns a 400 error); using "
    "tool_choice 'auto' instead."
)
_COMPUTER_TOOLSET_TOOL_CHOICE_WARNING = (
    "anthropic model '{model}' declares the computer tool as Anthropic's "
    "computer toolset, which cannot be forced with tool_choice (the API "
    "rejects a tool choice naming the toolset); using tool_choice 'auto' instead."
)
_THINKING_DROPPED_WARNING = (
    "anthropic model '{model}' dropped replayed thinking block(s) from the "
    "request (reason: {reason}), so their reasoning is no longer visible to "
    "the model. A prefix_binding_mismatch reason means earlier conversation "
    "content (system prompt, tools, or messages) changed after the blocks "
    "were produced. Per-request details are recorded in the model output "
    "metadata under extra_body.input_transformations."
)
_MID_CONV_SYSTEM_HOISTED_WARNING = (
    "anthropic: {count} mid-conversation system message(s) were repositioned "
    "to the top-level system field because their placement violated the API "
    "invariants (a mid-conversation system message must immediately follow a "
    "user turn or an assistant turn ending in server tool use, and must "
    "either end the message array or precede an assistant turn)."
)
_REMINDER_SYSTEM_HOISTED_WARNING = (
    "anthropic: {count} mid-conversation system message(s) were hoisted to the "
    "top-level system field because they sit adjacent to a tool result. "
    "Rendering them as user turns would merge them into the tool-result turn "
    "(tool results map to user-role messages), which strips prior thinking and "
    "cache context on tool-use continuations."
)
# A 5m cache entry's TTL clock starts at prefill of the request that wrote or
# read it, so a gap exceeding the TTL means the entry has expired and the next
# request rewrites the full prefix whatever TTL we pick — writing it at 1h then
# costs only the write premium on tokens already being repaid, and protects the
# rest of the sample from further expiry.
CACHE_TTL_ESCALATION_GAP = 300.0  # seconds (= the default 5m cache TTL)

# TTL sent on the request whose usage is currently being recorded, read back by
# cache_write_ttl() for cost accounting: escalation state is sticky and shared,
# so a sibling that escalates mid-flight (or a batched call, which never
# escalates) would otherwise bill this request at a TTL it was not sent with.
# Concurrent calls are separate tasks with their own context copies, and both
# generate() and compact() (which delegates to generate) resolve before the
# caller records usage in that same task.
_cache_write_ttl: ContextVar[Literal["5m", "1h"] | None] = ContextVar(
    "anthropic_cache_write_ttl", default=None
)

# `time.monotonic()` at the start of the most recent request issued in this
# task. pause_turn/server-tool continuations re-send the same cache_control and
# refresh the entry at their own prefill, so the gap baseline must come from the
# last one, not from the start of generate().
_last_request_start: ContextVar[float | None] = ContextVar(
    "anthropic_last_request_start", default=None
)


@dataclass
class _RequestProgress:
    """What one request of a generate call delivered before it ended."""

    output: bool = False
    """Whether it delivered output: a content block, or a whole message."""

    message: Message | None = None
    """The message as far as it arrived: a stream's snapshot once `message_start` arrived."""

    iterations: Any = None
    """The stream's last reported `usage.iterations`, which its snapshot drops."""

    usage_model: str | None = None
    """The model serving the stream when it last reported usage."""


@dataclass
class _ContinuationChain:
    """The requests sent so far for one generate call (a head and its continuations)."""

    requests: int = 0
    """Number of requests that returned a response."""

    usage: ModelUsage | None = None
    """Usage summed over those requests (each one is billed)."""

    input_context_tokens: int | None = None
    """Input size of the head request, the one built from the generate input.

    Later requests also carry the partial turn, which the returned message holds.
    """

    served: list[ServedModelUsage] = field(default_factory=list)
    """Usage of each request, attributed to the model that served it."""

    fallbacks: list[ModelFallback] = field(default_factory=list)
    """Refusal fallbacks of the requests that had one, in request order."""

    produced: bool = False
    """Whether a request returned a message, or delivered output or reported usage before an error."""

    model: str | None = None
    """The model that served the last request that reported usage."""

    def add(self, output: ModelOutput, served: list[ServedModelUsage]) -> None:
        """Add a request's output, and its usage attributed by serving model."""
        self._include(output, served)
        self.requests += 1
        self.produced = True

    def add_failed(
        self,
        output: ModelOutput,
        served: list[ServedModelUsage],
        delivered_output: bool,
    ) -> None:
        """Add what the request that raised delivered before its error.

        Args:
            output: The usage and fallback its message reported so far, as a
                successful request's output would (no usage when no message
                arrived).
            served: That usage attributed by serving model.
            delivered_output: Whether the request delivered any output.
        """
        if output.usage is not None:
            self._include(output, served)
        if delivered_output or usage_reported(output.usage):
            self.produced = True

    def _include(self, output: ModelOutput, served: list[ServedModelUsage]) -> None:
        self.model = output.model
        self.usage = sum_usage(self.usage, output.usage)
        if self.requests == 0:
            self.input_context_tokens = (
                output.input_context_tokens
                if output.input_context_tokens is not None
                else usage_input_tokens(output.usage)
            )
        self.served.extend(served)
        if output.fallback is not None:
            self.fallbacks.append(output.fallback)

    def report_error(self, output: ModelOutput) -> None:
        """Give an output converted from an error the chain's totals.

        The output names the model that served the chain's last request that
        reported usage, as a successful chain's output does, so its usage is
        priced at that model's rates (see `AnthropicAPI.served_model_usage`).
        It is a rejection (`ModelOutput._rejection`) when no request of the
        chain produced anything (see `produced`).
        """
        output._rejection = not self.produced
        if self.model is not None:
            output.model = self.model
        self.report(output)

    def report(self, output: ModelOutput) -> None:
        """Give the output returned for the generate call the chain's totals.

        When a request fell back and the output does not describe that one
        request alone, `output.fallback` describes the chain: `count` is the
        number of requests that fell back, its metadata joins every
        fallback's `handoffs` and `iterations`, and its `served_usage`
        attributes each request's usage to the model that served it (see
        `AnthropicAPI.served_model_usage`). `model` and `fallback_model`
        come from the first and last fallbacks, so a chain that fell back to
        different models names only the last one.
        """
        output.usage = self.usage
        output.input_context_tokens = self.input_context_tokens
        if not self.fallbacks or (self.requests == 1 and output.fallback is not None):
            return
        output.fallback = ModelFallback(
            model=self.fallbacks[0].model,
            fallback_model=self.fallbacks[-1].fallback_model,
            count=len(self.fallbacks),
            metadata={
                key: [
                    item
                    for fallback in self.fallbacks
                    for item in (fallback.metadata or {}).get(key) or []
                ]
                for key in ("handoffs", "iterations")
            }
            | {
                "served_usage": [
                    {"model": part.model, "usage": part.usage.model_dump()}
                    for part in self.served
                ]
            },
        )


@dataclass
class _SampleCacheTtlState:
    last_cached_request_start: float
    """`time.monotonic()` at the start of the last request that read or wrote the prompt cache."""

    escalated: bool = False
    """Sticky flag: sample observed a >5m gap and now uses the 1h TTL."""


class _ResolvedCacheTtl(NamedTuple):
    ttl: Literal["5m", "1h"] | None
    """TTL for this request's cache_control (None omits the ttl key = 5m)."""

    request_start: float | None
    """`time.monotonic()` at resolve time when sample gap tracking applied."""


_CACHE_DIAGNOSIS_BETA = "cache-diagnosis-2026-04-07"
_THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
_CLAUDE_NAME = re.compile(r"claude-[a-zA-Z]")
_KNOWN_CLAUDE_5 = re.compile(r"claude-(?:fable|mythos|opus|sonnet|haiku)-5")
_CACHE_MISS_WARNING = (
    "anthropic cache diagnostics: cache miss detected (reason: {reason})."
)
AZURE_ANTHROPIC_API_KEY = "AZURE_ANTHROPIC_API_KEY"

# Azure base URL environment variables
AZURE_ANTHROPIC_BASE_URL_VARS = [
    "AZUREAI_ANTHROPIC_BASE_URL",
    "AZURE_ANTHROPIC_BASE_URL",
]

INTERNAL_COMPUTER_TOOL_NAME = "computer"

# Anthropic's computer toolset: one `tools` entry (no name, no display
# dimensions) whose members arrive as `tool_use` blocks named for the member
# (e.g. `left_click`) with `toolset_name="computer"`, which every answering
# `tool_result` must echo.
COMPUTER_TOOLSET_TYPE: Literal["computer_toolset_20260801"] = (
    "computer_toolset_20260801"
)
COMPUTER_TOOLSET_NAME = "computer"


class AnthropicAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        streaming: bool | Literal["auto"] = "auto",
        betas: str | list[str] = [],
        cache_ttl: Literal["5m", "1h", "auto"] | None = None,
        computer_toolset: bool | None = None,
        **model_args: Any,
    ):
        redact_anthropic_sdk_debug_log()

        # extract any service prefix from model name
        parts = model_name.split("/")
        if len(parts) > 1:
            self.service: str | None = parts[0]
        else:
            self.service = None

        # record streaming and betas prefs
        self.streaming: bool | None = normalize_stream_arg(streaming, "streaming")
        self.betas = betas if isinstance(betas, list) else [str(betas)]

        # validate and record prompt cache ttl (None is equivalent to "auto")
        if cache_ttl is not None and cache_ttl not in ("5m", "1h", "auto"):
            raise ValueError(
                f"Invalid cache_ttl '{cache_ttl}': valid values are '5m', '1h', "
                "and 'auto'."
            )
        self.cache_ttl = cache_ttl

        # computer use mode override (None selects the mode per model/platform)
        self.computer_toolset = normalize_stream_arg(
            computer_toolset, "computer_toolset"
        )

        # collect generate model_args (then delete them so we can pass the rest on)
        def collect_model_arg(name: str) -> Any | None:
            nonlocal model_args
            value = model_args.get(name, None)
            if value is not None:
                model_args.pop(name)
            return value

        self.extra_body: dict[str, Any] | None = collect_model_arg(EXTRA_BODY)

        # call super
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            api_key_vars=[
                ANTHROPIC_API_KEY,
                AZUREAI_ANTHROPIC_API_KEY,
                AZURE_ANTHROPIC_API_KEY,
            ],
            config=config,
        )

        # check for Azure model/URL mismatch
        if self.is_azure():
            check_azure_deployment_mismatch(
                self.service_model_name(),
                base_url,
                AZURE_ANTHROPIC_BASE_URL_VARS,
                "AZUREAI_ANTHROPIC",
            )

        self.model_args = model_args
        self.initialize()

    def _http_default_args(self) -> dict[str, Any]:
        """Model args with the shared HTTP defaults filled in.

        A caller's own `http_client` is left alone. A caller's `timeout` is
        kept as the request budget but still gets our client, so the connect
        floor and pool settings apply.
        """
        # A copy, so every initialize() builds a fresh client: aclose() then
        # initialize() is the auth-retry path for clients refresh_credentials()
        # can't update in place, and a closed client fails every later request
        # with the error class these defaults exist to prevent.
        model_args = dict(self.model_args)
        if "http_client" in model_args:
            return model_args
        # Handing httpx objects to an httpx2-based SDK is what broke every
        # OpenAI request under openai 3.0.
        sdk_timeout = getattr(anthropic, "DEFAULT_TIMEOUT", None)
        if not isinstance(sdk_timeout, httpx2.Timeout):
            return model_args
        # The SDK gates its "streaming is required for long requests" guard on
        # `client.timeout == DEFAULT_TIMEOUT`, so hand back that exact object
        # unless an operator overrode the budget. Substituting an equivalent
        # timeout turns an immediate ValueError into a request that stalls to
        # the read deadline and then retries. The connect floor still reaches
        # the wire: the event hook raises the deadline the SDK stamps.
        timeout = default_timeout(
            request_timeout=sdk_timeout.read or DEFAULT_REQUEST_TIMEOUT
        )
        model_args.setdefault(
            "timeout", sdk_timeout if timeout.read == sdk_timeout.read else timeout
        )
        model_args["http_client"] = default_async_client()
        return model_args

    def _generate_timeout(
        self, request: dict[str, Any], streaming: bool
    ) -> httpx2.Timeout | anthropic.NotGiven:
        """Request budget for a generate call.

        A non-streaming response sends nothing until the whole message is
        ready, and a proxy that buffers server-sent events does the same to a
        streaming one, so a very long input can outlast the SDK's 10 minute
        read deadline. That timeout is retried, every attempt fails the same
        way, and with Inspect's default unlimited retries the sample never
        finishes, so the read deadline is raised.

        A budget set by the caller (`timeout` model arg or
        `INSPECT_HTTP_REQUEST_TIMEOUT`) is left alone. So is a non-streaming
        request above the auto-streaming threshold: an explicit timeout would
        skip the SDK's check that rejects non-streaming requests whose output
        may take longer than 10 minutes.
        """
        if (
            "timeout" in self.model_args
            or os.environ.get(REQUEST_TIMEOUT_ENV, "").strip()
            or self.client.timeout != anthropic.DEFAULT_TIMEOUT
        ):
            return anthropic.NOT_GIVEN
        if (
            not streaming
            and (request.get("max_tokens") or 0) > AUTO_STREAMING_MAX_TOKENS
        ):
            return anthropic.NOT_GIVEN
        sdk_timeout = anthropic.DEFAULT_TIMEOUT
        return httpx2.Timeout(
            connect=connect_timeout(),
            read=ANTHROPIC_GENERATE_TIMEOUT,
            write=sdk_timeout.write,
            pool=sdk_timeout.pool,
        )

    def _create_client(
        self,
    ) -> (
        AsyncAnthropic
        | AsyncAnthropicBedrock
        | AsyncAnthropicVertex
        | AsyncAnthropicFoundry
    ):
        model_args = self._http_default_args()
        if self.is_bedrock():
            base_url = model_base_url(
                self.base_url,
                ["ANTHROPIC_BEDROCK_BASE_URL", "BEDROCK_ANTHROPIC_BASE_URL"],
            )

            # resolve the default region
            aws_region = None
            base_region = os.environ.get("AWS_REGION", None)
            if base_region is None:
                aws_region = os.environ.get("AWS_DEFAULT_REGION", None)

            try:
                return AsyncAnthropicBedrock(
                    base_url=base_url,
                    aws_region=aws_region,
                    **model_args,
                )
            except ValueError as ex:
                # anthropic >= 1.0 raises when no AWS region is resolvable
                # (older versions silently fell back to us-east-1)
                raise PrerequisiteError(str(ex)) from ex
        elif self.is_vertex():
            base_url = model_base_url(
                self.base_url,
                ["ANTHROPIC_VERTEX_BASE_URL", "VERTEX_ANTHROPIC_BASE_URL"],
            )
            region = os.environ.get("ANTHROPIC_VERTEX_REGION", NotGiven())
            project_id = os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID", NotGiven())
            return AsyncAnthropicVertex(
                region=region,
                project_id=project_id,
                base_url=base_url,
                **model_args,
            )
        elif self.is_azure():
            # resolve base_url (required for Azure)
            base_url = require_azure_base_url(
                self.base_url, AZURE_ANTHROPIC_BASE_URL_VARS, "Anthropic"
            )

            # resolve api_key (required for Azure)
            if not self.api_key:
                self.api_key = resolve_api_key(
                    [AZUREAI_ANTHROPIC_API_KEY, AZURE_ANTHROPIC_API_KEY]
                )
            if not self.api_key:
                raise environment_prerequisite_error(
                    "Anthropic on Azure",
                    [AZUREAI_ANTHROPIC_API_KEY, AZURE_ANTHROPIC_API_KEY],
                )

            return AsyncAnthropicFoundry(
                base_url=base_url,
                api_key=self.api_key,
                **model_args,
            )
        else:
            base_url = model_base_url(self.base_url, "ANTHROPIC_BASE_URL")
            # Support OAuth Bearer auth via ANTHROPIC_AUTH_TOKEN. When set,
            # create the client with auth_token= instead of api_key= (the SDK
            # rejects passing both).
            auth_token = os.environ.get("ANTHROPIC_AUTH_TOKEN")
            if auth_token:
                default_headers = self._oauth_default_headers(model_args)
                return AsyncAnthropic(
                    base_url=base_url,
                    auth_token=auth_token,
                    default_headers=default_headers,
                    **model_args,
                )
            # resolve api_key
            if not self.api_key:
                self.api_key = os.environ.get(ANTHROPIC_API_KEY, None)
            if self.api_key is None:
                raise environment_prerequisite_error("Anthropic", ANTHROPIC_API_KEY)
            return AsyncAnthropic(
                base_url=base_url,
                api_key=self.api_key,
                **model_args,
            )

    @override
    def initialize(self) -> None:
        super().initialize()
        self.client = self._create_client()
        self._http_hooks = HttpxHooks(self.client._client, api=self)
        self._batcher: AnthropicBatcher | None = None

    @override
    async def refresh_credentials(self) -> None:
        # In-flight requests and SDK retries share this client; closing it
        # during credential refresh would also fail other samples. Bedrock,
        # Vertex and ANTHROPIC_AUTH_TOKEN credentials don't come from the key
        # hooks, so those keep the default rebuild.
        if (
            not isinstance(self.client, AsyncAnthropic)
            or self.client.auth_token
            or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        ):
            await super().refresh_credentials()
            return
        super().initialize()
        self.client.api_key = self.api_key

    @override
    async def aclose(self) -> None:
        await self.client.close()

    def is_bedrock(self) -> bool:
        return self.service == "bedrock"

    def is_vertex(self) -> bool:
        return self.service == "vertex"

    def is_azure(self) -> bool:
        return self.service == "azure"

    def _resolve_cache_ttl(self, config: GenerateConfig) -> _ResolvedCacheTtl:
        """Resolve the prompt-cache TTL for this request.

        An explicit `cache_ttl` of "5m" or "1h" pins the TTL unconditionally.
        Otherwise ("auto", the default) requests start on the standard 5m TTL
        (returned as None so the `ttl` key is omitted from `cache_control`) and
        the active sample is escalated to the 1h TTL — permanently, for the
        remainder of the sample — once the gap since its last request that
        actually touched the prompt cache exceeds the 5m TTL. At that point the
        cache has already expired and the full prefix is being rewritten
        regardless, so the 1h write premium applies only to tokens already
        being repaid while protecting the rest of the sample (whose gaps have
        proven able to outlive the 5m TTL).

        Auto mode never escalates on non-first-party services (block-level
        `ttl` support on Bedrock/Vertex/Azure is unverified, and auto is the
        default — explicit "1h" still applies everywhere), when prompt caching
        is disabled, for batched requests (batch queuing has no meaningful
        inter-request gap), or outside a sample context.

        Escalation is sample-wide, so a one-shot call that happens to run in an
        escalated sample (a `model_graded_qa` grader, an approver, a compaction
        summary) writes its unrelated prefix at 1h too. The gap is evidence
        about the sample's pacing rather than about one prompt lineage, and
        tracking lineages separately is not worth the bookkeeping.

        The returned `request_start` is set only when gap tracking applied;
        pass it to `_record_cache_ttl_refresh` with the response usage once the
        request succeeds.
        """
        resolved = self._cache_ttl_for_request(config)
        _cache_write_ttl.set(resolved.ttl)
        return resolved

    def _cache_ttl_state(self) -> dict[str, _SampleCacheTtlState] | None:
        """Escalation state for the active sample, or None outside a sample.

        Lives on the sample's `_AssistantInternal`, so its lifetime is the
        sample's and it needs no pruning. Outside a sample that struct is a
        process-global default instance, hence the `sample_active()` gate.
        """
        if sample_active() is None:
            return None
        return assistant_internal().cache_ttl

    def _cache_ttl_for_request(self, config: GenerateConfig) -> _ResolvedCacheTtl:
        if self.cache_ttl in ("5m", "1h"):
            return _ResolvedCacheTtl(ttl=self.cache_ttl, request_start=None)
        if (
            self.service is not None
            or config.cache_prompt is False
            or normalized_batch_config(config.batch)
        ):
            return _ResolvedCacheTtl(ttl=None, request_start=None)
        sample_state = self._cache_ttl_state()
        if sample_state is None:
            return _ResolvedCacheTtl(ttl=None, request_start=None)

        now = time.monotonic()
        state = sample_state.get(self.service_model_name())
        if state is not None and not state.escalated:
            gap = now - state.last_cached_request_start
            if gap > CACHE_TTL_ESCALATION_GAP:
                state.escalated = True
                logger.info(
                    f"anthropic prompt cache: gap of {gap:.0f}s since the last "
                    f"cached request exceeded the {CACHE_TTL_ESCALATION_GAP:.0f}s "
                    f"cache TTL for {self.service_model_name()}; using the 1h "
                    "cache TTL for the remainder of the sample (cache writes "
                    "billed at 2x base input price rather than 1.25x)."
                )

        return _ResolvedCacheTtl(
            ttl="1h" if state is not None and state.escalated else None,
            request_start=now,
        )

    def _record_cache_ttl_refresh(
        self, resolved: _ResolvedCacheTtl, usage: ModelUsage | None
    ) -> None:
        """Advance the sample's cache baseline after a request that used the cache.

        Only a response reporting a cache read or write proves an entry exists
        whose TTL clock started at this request, so only those establish the
        baseline a later gap is measured against. Requests that never reached
        the API (rate limit, connection error) and those the server declined to
        cache (a prefix below the model's minimum cacheable length, which
        silently reports zero cache tokens) leave the baseline alone —
        otherwise a long retry backoff or a stretch of short prompts would
        escalate a sample whose first real cache write is still ahead of it,
        billing that unavoidable write at 2x rather than 1.25x.

        The cache entry the next request reads is written/refreshed at prefill
        (near request start), so the baseline is a request's start time — and
        specifically the *last* request issued, since pause_turn/server-tool
        continuations each refresh the entry at their own prefill.

        Residual: an attempt cancelled by an attempt/stream-idle timeout unwinds
        before this runs, so a request that did prefill and write leaves the
        baseline where it was and the retry measures its gap from further back
        than it should. Erring that way only over-escalates; there is no usage
        to prove caching happened on a response we never received.
        """
        if resolved.request_start is None:
            return
        if usage is None or not (
            (usage.input_tokens_cache_write or 0)
            or (usage.input_tokens_cache_read or 0)
        ):
            return
        sample_state = self._cache_ttl_state()
        if sample_state is None:
            return
        # a continuation chain's last prefill, when later than resolve time; a
        # value left by an earlier generate in this task is necessarily earlier
        request_start = max(resolved.request_start, _last_request_start.get() or 0.0)
        key = self.service_model_name()
        state = sample_state.get(key)
        if state is None:
            sample_state[key] = _SampleCacheTtlState(
                last_cached_request_start=request_start
            )
        elif request_start > state.last_cached_request_start:
            # ignore out-of-order completions from parallel calls in one sample
            state.last_cached_request_start = request_start

    @override
    def served_model_usage(self, output: ModelOutput) -> list[ServedModelUsage] | None:
        fallback = output.fallback
        if output.usage is None:
            return None
        if fallback is None:
            # a Foundry model name is a deployment name, which need not name
            # the model the deployment serves
            if (
                self.is_azure()
                and output.model
                and output.model != self.service_model_name()
            ):
                return [ServedModelUsage(f"anthropic/{output.model}", output.usage)]
            return None
        # a pause_turn chain in which some request fell back (see
        # `_ContinuationChain.report`)
        served_usage = (fallback.metadata or {}).get("served_usage")
        if isinstance(served_usage, list):
            return [
                ServedModelUsage(
                    part["model"], ModelUsage.model_validate(part["usage"])
                )
                for part in served_usage
            ]
        iterations = (fallback.metadata or {}).get("iterations")
        if isinstance(iterations, list) and any(
            isinstance(it, dict) and it.get("type") == "fallback_message"
            for it in iterations
        ):
            return _fallback_attempts_usage(iterations, self.service_model_name())
        return [ServedModelUsage(f"anthropic/{fallback.fallback_model}", output.usage)]

    def _request_served_usage(self, output: ModelOutput) -> list[ServedModelUsage]:
        """Usage of one request's output, attributed to the model that served it."""
        if output.usage is None:
            return []
        return self.served_model_usage(output) or [
            ServedModelUsage(f"anthropic/{self.service_model_name()}", output.usage)
        ]

    @override
    def cache_write_ttl(self) -> str | None:
        # the TTL this call was sent with, not the sample's current escalation
        # state — a sibling may have escalated while this one was in flight.
        # Residual: server tools insert their own 5m cache write after tool
        # results, which an escalated sample still bills at 1h; only mapping the
        # ephemeral_5m/1h split from response usage would price those exactly.
        if self.cache_ttl in ("5m", "1h"):
            return self.cache_ttl
        return _cache_write_ttl.get()

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> tuple[ModelOutput | Exception, ModelCall]:
        # allocate request_id (so we can see it from ModelCall)
        with self._http_hooks.request() as request_id:
            model_call: ModelCall | None = None

            # an error converted to an output below still reports the usage of
            # the requests before it, and of the failed request up to its error
            chain = _ContinuationChain()

            # generate
            try:
                resolved_cache_ttl = self._resolve_cache_ttl(config)
                cache_ttl = resolved_cache_ttl.ttl

                (
                    system_param,
                    tools_param,
                    mcp_servers_param,
                    messages,
                    auto_cache,
                ) = await self.resolve_chat_input(input, tools, config, cache_ttl)

                # prepare request params (assembled this way so we can log the raw model call)
                request: dict[str, Any] = dict(messages=messages)

                # automatic caching for messages (system/tools use explicit
                # breakpoints; `auto_cache` is False when caching is off or the
                # request has its own explicit breakpoints). Top-level
                # `cache_control` is rejected on Bedrock/Vertex, which fall back
                # to per-block markers instead.
                # ref: https://docs.claude.com/en/docs/build-with-claude/prompt-caching#automatic-caching
                if auto_cache and not (self.is_bedrock() or self.is_vertex()):
                    request["cache_control"] = cache_control_param(cache_ttl)

                # system messages and tools
                if system_param is not None:
                    request["system"] = system_param
                request["tools"] = tools_param
                # extended thinking rejects forced tool choice (400), so
                # tool_choice is omitted entirely with it; adaptive thinking
                # accepts it (the model skips thinking on a forced turn)
                tool_choice_degraded = False
                if len(tools_param) > 0:
                    resolved_choice = self.resolved_tool_choice(tool_choice)
                    # the computer toolset has no tool named `computer` to force
                    # (the API rejects a tool choice naming the toolset or a
                    # member), so degrade a forced computer tool choice to auto
                    if (
                        isinstance(resolved_choice, ToolFunction)
                        and resolved_choice.name == INTERNAL_COMPUTER_TOOL_NAME
                        and any(is_computer_toolset(tool) for tool in tools_param)
                    ):
                        warn_once(
                            logger,
                            _COMPUTER_TOOLSET_TOOL_CHOICE_WARNING.format(
                                model=self.service_model_name()
                            ),
                        )
                        resolved_choice = "auto"
                    tool_choice_degraded = resolved_choice != tool_choice
                    if not self.is_using_extended_thinking(config):
                        request["tool_choice"] = message_tool_choice(
                            resolved_choice, config
                        )
                        if (
                            isinstance(resolved_choice, ToolFunction)
                            and resolved_choice.name == "web_search"
                        ):
                            _allow_direct_web_search(tools_param)

                # additional options
                req, extra_body, headers, betas = self.completion_config(config)
                request = request | req

                # beta param for mcp tools
                if len(mcp_servers_param) > 0:
                    betas.append("mcp-client-2025-04-04")

                # beta param for interleaved thinking
                if self.is_using_thinking(config) and (
                    self.is_claude_4() or self.is_claude_5() or self.is_claude_latest()
                ):
                    betas.append("interleaved-thinking-2025-05-14")

                self.apply_thinking_block_binding(request, betas)

                # extra headers (for time tracker and computer use)
                extra_headers = headers | {HttpxHooks.REQUEST_ID_HEADER: request_id}
                if any(
                    tool.get("type", None) == "computer_20251124"
                    for tool in tools_param
                ):
                    betas.append("computer-use-2025-11-24")
                elif any(
                    tool.get("type", None) == "computer_20250124"
                    for tool in tools_param
                ):
                    # From: https://docs.anthropic.com/en/docs/agents-and-tools/computer-use#claude-3-7-sonnet-beta-flag
                    # Note: The Bash (bash_20250124) and Text Editor (text_editor_20250124)
                    # tools are generally available for Claude 3.5 Sonnet (new) as well and
                    # can be used without the computer use beta header.
                    betas.append("computer-use-2025-01-24")
                if any("20241022" in str(tool.get("type", "")) for tool in tools_param):
                    betas.append("computer-use-2024-10-22")
                if any(
                    tool.get("type", None) == "memory_20250818" for tool in tools_param
                ):
                    betas.append("context-management-2025-06-27")
                if any(
                    tool.get("type", None) == "code_execution_20250825"
                    for tool in tools_param
                ):
                    betas.append("code-execution-2025-08-25")
                if any(
                    tool.get("type", None) == "web_fetch_20250910"
                    for tool in tools_param
                ):
                    betas.append("web-fetch-2025-09-10")
                # replayed advisor blocks need the beta
                if _input_has_advisor(input):
                    _check_no_pending_advisor_call(input)
                    betas.append(ADVISOR_BETA)

                # extra_body
                if len(extra_body) > 0 or self.extra_body is not None:
                    request[EXTRA_BODY] = extra_body | (self.extra_body or {})

                # cache diagnostics: thread the previous response id forward. The
                # SDK only exposes `diagnostics` on client.beta.messages.create,
                # but inspect calls client.messages.create — route via extra_body
                # so the field reaches /v1/messages without SDK kwarg validation.
                if self.cache_diagnostics_enabled(config):
                    prev_id = _previous_assistant_message_id(input)
                    request[EXTRA_BODY] = (request.get(EXTRA_BODY) or {}) | {
                        "diagnostics": {"previous_message_id": prev_id},
                    }

                # add compaction if the input has it and there is no config
                if _input_has_compaction(input) and not _request_has_edit_compaction(
                    request
                ):
                    _add_edit_compaction(
                        request=request,
                        betas=betas,
                        has_1mm_context=self.is_claude_frontier(),
                    )

                # add compaction beta header if required
                if _request_has_edit_compaction(request):
                    betas.append("compact-2026-01-12")

                # add fallback beta header if the input contains fallback blocks
                # (so replayed blocks are accepted even if fallback_models is no
                # longer configured, e.g. on a resumed eval with changed config)
                if FALLBACK_BETA not in betas and _input_has_fallback(input):
                    betas.append(FALLBACK_BETA)

                # resolve betas and extra headers
                if len(betas) > 0:
                    extra_headers["anthropic-beta"] = self._beta_header_value(betas)
                request["extra_headers"] = extra_headers

                # mcp servers
                if len(mcp_servers_param) > 0:
                    if EXTRA_BODY not in request:
                        request[EXTRA_BODY] = dict()
                    request[EXTRA_BODY]["mcp_servers"] = mcp_servers_param

                # resume the prior turn's code execution container if it left
                # work pending (e.g. a client tool call cut the turn short)
                container = _pending_container_for_input(input)
                if container is not None:
                    request["container"] = container

                model_call = set_active_model_event_call(
                    redact_anthropic_mcp_servers(request), model_call_filter
                )

                # stream if the caller passed on_stream or (in auto mode) when
                # using reasoning or >= 8192 max_tokens; an explicit streaming
                # model arg overrides both
                streaming = (
                    (self.auto_streaming(config) or model_stream_requested())
                    if self.streaming is None
                    else self.streaming
                )

                try:
                    response, output = await self._perform_request_and_continuations(
                        request, streaming, tools, config, chain=chain
                    )
                except (BadRequestError, APIStatusError) as ex:
                    ex = _normalize_stream_error(ex)
                    model_call.set_error(
                        as_error_response(ex.body),
                        self._http_hooks.end_request(request_id),
                    )
                    raise ex

                model_call.set_response(
                    response, self._http_hooks.end_request(request_id)
                )

                _warn_refusal_without_fallback(self, config, output)

                if tool_choice_degraded:
                    output.metadata = (
                        output.metadata or {}
                    ) | forced_tool_choice_degraded_metadata(tool_choice)

                self._record_cache_ttl_refresh(resolved_cache_ttl, output.usage)

                return output, model_call

            except BadRequestError as ex:
                handled = self.handle_bad_request(ex)
                if isinstance(handled, ModelOutput):
                    chain.report_error(handled)
                return handled, model_call or ModelCall(request={})

            except APIStatusError as ex:
                if ex.status_code == 413:
                    too_large = ModelOutput.from_content(
                        model=self.service_model_name(),
                        content=ex.message,
                        stop_reason="model_length",
                        error=ex.message,
                    )
                    chain.report_error(too_large)
                    return too_large, model_call or ModelCall(request={})
                # Content-filter errors that arrive mid-stream surface as a plain
                # APIStatusError (the SDK can't infer the 400 subclass once the
                # HTTP response was 200), so route through handle_bad_request to
                # convert them into a content_filter refusal.
                handled = self.handle_bad_request(ex)
                if isinstance(handled, ModelOutput):
                    chain.report_error(handled)
                    return handled, model_call or ModelCall(request={})
                raise ex

    @override
    async def count_tokens(
        self,
        input: str | list[ChatMessage],
        config: GenerateConfig | None = None,
    ) -> int:
        """Estimate token count for an input."""
        # Bedrock rejects /v1/messages/count_tokens (anthropic-sdk-python#1103).
        if self.is_bedrock():
            return await super().count_tokens(input, config)

        # turn system into user for purposes of counting
        if isinstance(input, str):
            input = [ChatMessageUser(content=input)]
        input = [
            ChatMessageUser(content=m.content) if m.role == "system" else m
            for m in input
        ]

        # count_tokens skips the eligibility gate generation uses, so an
        # invalid mark (over budget, or on a tool result) would otherwise
        # reach Anthropic unchanged and get the same 400 generation would
        # (verified live). Caching hints don't affect the counted result.
        if _has_cache_breakpoint_hints(input):
            input = _strip_cache_breakpoints(input)

        # Check for content requiring beta opt-ins before conversion
        has_compaction = _messages_contain_compaction(input)
        has_fallback = _input_has_fallback(input)
        has_advisor = _input_has_advisor(input)

        # Convert to Anthropic message format
        messages = [await message_param(m) for m in input]

        # Collapse consecutive user messages (as Inspect 'tool' messages become
        # Claude 'user' messages, and multiple tool results need to be merged)
        messages = functools.reduce(consecutive_user_message_reducer, messages, [])

        # Anthropic's API validates message structure even for token counting.
        # When counting tokens for individual messages (e.g., for caching in
        # compaction), we may have orphaned tool_use or tool_result blocks.
        # Pad with fake paired items to satisfy API validation.
        messages = pad_tool_messages_for_token_counting(messages)
        messages = pad_server_tool_blocks_for_token_counting(messages)

        # count_tokens applies the same thinking-block validation as generate
        # (non-empty thinking; signatures on the latest assistant message must be
        # unmodified). Compaction counts message subsets, so an older assistant
        # turn can become the "latest" one and trip those checks — neutralize
        # thinking to plain text before counting (see the helper's docstring).
        messages = neutralize_thinking_for_token_counting(messages)
        normalize_document_citations(messages)

        # Honor per-request extra headers (config.extra_headers), mirroring
        # generate — pull any anthropic-beta values out of the headers so
        # they merge with the betas collected below.
        headers: dict[str, str] = (
            (config.extra_headers or {}).copy() if config is not None else {}
        )
        betas: list[str] = self._pull_betas_from_headers(headers)

        # Beta opt-ins required for special content in the history. The API
        # validates content block types for token counting too, so replayed
        # compaction and fallback blocks need the same betas as generate.
        request_extra: dict[str, Any] = {}
        if has_compaction:
            betas.append("compact-2026-01-12")
            request_extra["extra_body"] = {
                "context_management": {"edits": [{"type": "compact_20260112"}]}
            }
        if has_fallback:
            betas.append(FALLBACK_BETA)
        if has_advisor:
            betas.append(ADVISOR_BETA)
        if betas:
            headers["anthropic-beta"] = self._beta_header_value(betas)
        if headers:
            request_extra["extra_headers"] = headers

        response = await self.client.messages.count_tokens(
            model=self.service_model_name(),
            messages=messages,
            **request_extra,
        )
        return response.input_tokens

    @override
    async def compact(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        """Compact messages using provider-native compaction.

        Args:
            input: Chat message input (if a `str` is passed it is converted to a `ChatUserMessage`).
            tools: Tools available for the model to call.
            config: Model configuration.
            instructions: Additional instructions to give the model about compaction

        Returns:
            A tuple of (compacted_messages, usage) where compacted_messages is a
            list containing a single message with compaction metadata, and usage
            contains token counts for the compaction operation.

        Raises:
            NotImplementedError: For providers or models without native compaction support.
        """
        edit = BetaCompact20260112EditParam(
            type="compact_20260112",
            instructions=instructions,
            trigger=BetaInputTokensTriggerParam(
                type="input_tokens", value=MIN_COMPACTION_TOKENS
            ),
            pause_after_compaction=True,
        )

        # delegate to generate with context_management config
        config = config.model_copy(
            update={
                EXTRA_BODY: (config.extra_body or {})
                | {CONTEXT_MANAGEMENT: {EDITS: [edit]}}
            }
        )
        output, _ = await self.generate(input, tools, "auto", config)

        if isinstance(output, ModelOutput):
            # confirm a compaction occurred
            compaction = _compaction_from_message(output.message)
            if compaction is not None and compaction["content"] is not None:
                # Strip reasoning blocks from the compacted output — they're
                # from the compaction inference, not the task, and would waste
                # input tokens on subsequent turns.
                message = _strip_reasoning(output.message)
                return [
                    message,
                    ChatMessageUser(content="Please continue working."),
                ], output.usage
            elif compaction is not None:
                raise NotImplementedError(
                    "Anthropic compaction triggered but failed to compact."
                )
            else:
                raise NotImplementedError("Anthropic compaction did not trigger.")
        elif isinstance(output, BadRequestError):
            # Check if model doesn't support compaction
            error_msg = str(output)
            if "does not support context management" in error_msg or (
                "does not support" in error_msg and "compact" in error_msg
            ):
                raise NotImplementedError(
                    f"Model {self.model_name} does not support native compaction: {error_msg}"
                ) from output
            else:
                raise output from None
        else:
            raise output from None

    async def _perform_request_and_continuations(
        self,
        request: dict[str, Any],
        streaming: bool,
        tools: list[ToolInfo],
        config: GenerateConfig,
        pending_tool_uses: dict[str, ServerToolUseBlock | BetaServerToolUseBlock]
        | None = None,
        pending_mcp_tool_uses: dict[str, BetaMCPToolUseBlock] | None = None,
        span_recorder: "_ServerToolSpanRecorder | None" = None,
        chain: _ContinuationChain | None = None,
    ) -> tuple[dict[str, Any], ModelOutput]:
        """
        This helper function is split out so that it can be easily call itself recursively in cases where the model requires a continuation

        It considers the result from the initial request the "head" and the result
        from the continuation the "tail". The returned output's usage is the sum
        over the head and every continuation, since each one is billed; `chain`
        holds that sum as requests complete, plus the usage a request that
        raises reported before its error, so a caller can still report it.
        """
        # each continuation re-sends the same cache_control, so it refreshes the
        # cache entry at its own prefill -- record it as the gap baseline
        _last_request_start.set(time.monotonic())
        if pending_tool_uses is None:
            pending_tool_uses = dict()
        if pending_mcp_tool_uses is None:
            pending_mcp_tool_uses = dict()
        if span_recorder is None:
            # a server tool span can straddle a pause_turn continuation (use
            # block in the head message, result in the tail) so the recorder
            # is threaded through continuations like pending_tool_uses
            span_recorder = _ServerToolSpanRecorder()
        if chain is None:
            chain = _ContinuationChain()

        # TODO: Bogus that we have to do this on each call. Ideally, it would be
        # done only once and ideally by non-provider specific code.
        batch_config = normalized_batch_config(config.batch)
        progress = _RequestProgress()
        try:
            if batch_config:
                if not self._batcher:
                    self._batcher = AnthropicBatcher(
                        self.client,
                        batch_config,
                        # TODO: In the future, we could pass max_retries and timeout
                        # from batch_config falling back to config
                        batch_admin_retry_config(
                            self.model_name,
                            config,
                            self.should_retry,
                            qualified_model_name=self.qualified_model_name,
                        ),
                    )
                head_message = await self._batcher.generate_for_request(request)
            elif streaming:
                async with self.client.messages.stream(
                    **request, timeout=self._generate_timeout(request, True)
                ) as stream:
                    head_message, _ = await _capture_compaction_from_stream(
                        stream, progress
                    )
            else:
                head_message = await self.client.messages.create(
                    **request,
                    stream=False,
                    timeout=self._generate_timeout(request, False),
                )
            progress.output = True
            progress.message = head_message

            head_model_output, continuation_required = await model_output_from_message(
                self.client,
                self.service_model_name(),
                head_message,
                tools,
                pending_tool_uses=pending_tool_uses,
                pending_mcp_tool_uses=pending_mcp_tool_uses,
                cache_diagnostics=self.cache_diagnostics_enabled(config),
                span_recorder=span_recorder,
            )
        except Exception:
            partial = _partial_output(
                self.service_model_name(),
                progress,
                _requested_fallback_models(request),
            )
            chain.add_failed(
                partial, self._request_served_usage(partial), progress.output
            )
            raise
        chain.add(head_model_output, self._request_served_usage(head_model_output))

        if continuation_required:
            tail_request = dict(request)
            tail_request["messages"] = request["messages"] + [head_message.to_param()]
            # server tool calls (e.g. web search w/ dynamic filtering) may run
            # inside a code execution container -- reuse it for the continuation
            if head_message.container:
                tail_request["container"] = head_message.container.id
            _, tail_model_output = await self._perform_request_and_continuations(
                tail_request,
                streaming,
                tools,
                config,
                pending_tool_uses=pending_tool_uses,
                pending_mcp_tool_uses=pending_mcp_tool_uses,
                span_recorder=span_recorder,
                chain=chain,
            )

            head_content = _content_list(head_model_output.message.content)
            tail_content = _content_list(tail_model_output.message.content)
            tail_model_output.message.content = head_content + tail_content

            # server tool spans were recorded under the head and tail message
            # ids -- the merged content above lives on the tail message so
            # re-key the head message's spans under the tail message id
            merge_server_tool_spans(
                head_model_output.message.id, tail_model_output.message.id
            )

            # TODO:
            # It looks weird to return the head message with the tail output, but
            # the contract for this function is that it returns the head message
            # even when it has needed to recurse. This is because model_call()
            # above doesn't currently support multiple requests
            return head_message.model_dump(warnings="none"), tail_model_output

        # the last request of the chain reports the usage of all of them
        chain.report(head_model_output)

        # NOTE: we do warnings="none" here because we are including beta API message
        # params (for MCP tool use/result) in the payload which causes Message to emit
        # Pydantic UserWarning for. We can remove this when remote MCP is out of beta
        return head_message.model_dump(warnings="none"), head_model_output

    def _client_default_betas(self) -> list[str]:
        """Betas set as client default headers (e.g. oauth-2025-04-20)."""
        # header names are case-insensitive; _custom_headers is a plain dict
        # that preserves the caller's original casing (e.g. 'Anthropic-Beta')
        custom_headers = getattr(self.client, "_custom_headers", {})
        client_beta = next(
            (v for k, v in custom_headers.items() if k.lower() == "anthropic-beta"),
            "",
        )
        return [b.strip() for b in client_beta.split(",") if b.strip()]

    @staticmethod
    def _pull_betas_from_headers(headers: dict[str, str]) -> list[str]:
        """Pop anthropic-beta values out of extra headers.

        Accepts the `anthropic_beta` underscore convention and the literal
        `anthropic-beta` header spelling; header names are case-insensitive,
        so match case-insensitively. Mutates `headers`, removing matched keys.
        """
        beta_keys = [
            k for k in headers if k.lower() in ("anthropic_beta", "anthropic-beta")
        ]
        return [
            beta
            for key in beta_keys
            for b in headers.pop(key).split(",")
            if (beta := b.strip())
        ]

    def _oauth_default_headers(self, model_args: dict[str, Any]) -> dict[str, str]:
        """Default headers for the OAuth client, merging in the caller's own.

        Pops `default_headers` out of `model_args` to avoid passing it twice,
        and merges the OAuth beta with any caller-supplied `anthropic-beta`.
        """
        headers: dict[str, str] = dict(model_args.pop("default_headers", None) or {})
        caller_betas = self._pull_betas_from_headers(headers)
        headers["anthropic-beta"] = ",".join(
            dict.fromkeys(["oauth-2025-04-20", *caller_betas])
        )
        return headers

    def _beta_header_value(self, betas: list[str]) -> str:
        """Value for a per-request anthropic-beta header.

        A per-request anthropic-beta header overrides the client default
        header rather than merging with it, so fold in any client default
        betas (e.g. oauth-2025-04-20 set via ANTHROPIC_AUTH_TOKEN) and
        de-duplicate.
        """
        return ",".join(dict.fromkeys(self._client_default_betas() + betas))

    def completion_config(
        self, config: GenerateConfig
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, str], list[str]]:
        # Claude 4.7+ (including Claude 5) removed extended thinking, so
        # `reasoning_tokens` (sent as `budget_tokens`) is rejected by the API.
        # Fail fast with an actionable error that names `reasoning_tokens` and
        # points to `reasoning_effort`, rather than letting the request 400 with
        # a message about `budget_tokens` the caller never set.
        if config.reasoning_tokens is not None and self.is_claude_4_7_or_later():
            raise PrerequisiteError(
                _REASONING_TOKENS_UNSUPPORTED_ERROR.format(
                    model=self.service_model_name()
                )
            )
        max_tokens = cast(int, config.max_tokens)
        params = dict(model=self.service_model_name(), max_tokens=max_tokens)
        headers: dict[str, str] = (config.extra_headers or {}).copy()
        # anthropic >= 2.0 sends anthropic_version 2026-10-21 in the Bedrock
        # request body, which Bedrock rejects for some models (Sonnet 4.6);
        # send the version anthropic 1.x sent
        extra_body: dict[str, Any] = (
            {"anthropic_version": "bedrock-2023-05-31"} if self.is_bedrock() else {}
        )
        betas: list[str] = self.betas + self._pull_betas_from_headers(headers)

        # API version 2026-10-21 (anthropic >= 2.0) rejects these params on
        # every model
        for parameter, value in (
            ("temperature", config.temperature),
            ("top_p", config.top_p),
            ("top_k", config.top_k),
        ):
            if value is not None:
                warn_once(logger, _SAMPLING_PARAM_WARNING.format(parameter=parameter))

        # effort
        if config.effort is not None:
            betas.append("effort-2025-11-24")
            effort = config.effort
            if effort == "max" and not (self.is_claude_frontier()):
                effort = "high"
            if effort == "xhigh" and not self.is_claude_4_7_or_later():
                effort = "high"
            params["output_config"] = OutputConfigParam(effort=effort)  # type: ignore[typeddict-item] # (no support for 'xhigh' in sdk yet)

        # some thinking-only stuff
        if self.is_using_thinking(config):
            reasoning_effort = self.effort_from_reasoning_effort(config)
            if reasoning_effort is not None:
                thinking: dict[str, Any] = dict(type="adaptive", display="summarized")
                # reasoning_effort takes precedence over effort
                params["output_config"] = OutputConfigParam(effort=reasoning_effort)  # type: ignore[typeddict-item]  # (no support for 'xhigh' in sdk yet)
            else:
                # pre-4.6 Claude: extended thinking with an explicit budget.
                # bridged_reasoning_tokens prefers reasoning_tokens, falling
                # back to a fixed-table translation of reasoning_effort.
                thinking = dict(
                    type="enabled",
                    budget_tokens=self.bridged_reasoning_tokens(config),
                    display="summarized",
                )

            # set thinking (remove 'display' for full-thinking). the beta may
            # arrive via per-request betas or as a client default header.
            full_thinking_beta = "dev-full-thinking-2025-05-14"
            if (
                full_thinking_beta in betas
                or full_thinking_beta in self._client_default_betas()
            ):
                thinking.pop("display", None)
            params["thinking"] = thinking

            if max_tokens > 8192:
                betas.append("output-128k-2025-02-19")

        elif config.reasoning_effort == "none" and self._supports_disabling_thinking():
            # Claude 4.7+ (incl. Sonnet 5, Opus 5, Haiku 5.5) run adaptive thinking by
            # default, so `reasoning_effort="none"` must explicitly disable it.
            # Pre-4.7 models default to no thinking, so omitting the field
            # already suffices. Sonnet 5.5 rejects `disabled` and names
            # `between_tools` (no up-front thinking) as its lowest setting.
            params["thinking"] = {
                "type": "between_tools"
                if self.is_claude_sonnet_5_5_or_later()
                else "disabled"
            }
            # Opus 5, Sonnet 5.5, and Haiku 5.5 return a 400 for turned-off
            # thinking combined with effort above `high` (Opus 4.8 and Sonnet 5
            # accept the combination).
            output_config = params.get("output_config")
            if (
                (
                    self.is_claude_opus_5()
                    or self.is_claude_sonnet_5_5_or_later()
                    or self.is_claude_haiku_5_5_or_later()
                )
                and isinstance(output_config, dict)
                and output_config.get("effort") in ("xhigh", "max")
            ):
                warn_once(
                    logger,
                    _DISABLED_THINKING_EFFORT_WARNING.format(
                        model=self.service_model_name()
                    ),
                )
                params["output_config"] = OutputConfigParam(effort="high")

        # config that applies to all models
        if config.stop_seqs is not None:
            params["stop_sequences"] = config.stop_seqs

        # structured output
        if config.response_schema is not None:
            schema = config.response_schema.json_schema.model_copy(deep=True)
            set_additional_properties_false(schema)
            betas.append("structured-outputs-2025-11-13")
            extra_body["output_format"] = {
                "type": "json_schema",
                "schema": json_schema_dump(schema, exclude=JSON_SCHEMA_EXTENDED_FIELDS),
            }

        # server-side refusal fallback (first-party Claude API only). routed
        # via extra_body as the SDK only exposes `fallbacks` on
        # client.beta.messages.create but inspect calls client.messages.create
        if config.fallback_models:
            if self.is_bedrock() or self.is_vertex() or self.is_azure():
                warn_once(
                    logger,
                    "fallback_models is only supported on the first-party "
                    "Anthropic API (not bedrock/vertex/azure) and will be ignored.",
                )
            elif normalized_batch_config(config.batch):
                warn_once(
                    logger,
                    "fallback_models is not supported with the Anthropic "
                    "Batches API and will be ignored.",
                )
            elif self.is_claude_haiku_5_5_or_later():
                # Haiku 5.5 publishes no allowed_fallback_models and rejects
                # the `fallbacks` param with a 400
                warn_once(
                    logger,
                    f"fallback_models is not supported by the model "
                    f"'{self.service_model_name()}' and will be ignored.",
                )
            else:
                betas.append(FALLBACK_BETA)
                extra_body["fallbacks"] = [
                    {"model": model} for model in config.fallback_models
                ]

        # look for any of our native fields not in GenerateConfig in extra_body
        if config.extra_body is not None:
            for field in anthropic_extra_body_fields():
                if field in config.extra_body and field not in params:
                    params[field] = config.extra_body[field]
            # pass through context_management for compaction
            if CONTEXT_MANAGEMENT in config.extra_body:
                extra_body[CONTEXT_MANAGEMENT] = config.extra_body[CONTEXT_MANAGEMENT]

        # return config
        return params, extra_body, headers, betas

    @override
    def max_tokens(self) -> int | None:
        # Anthropic requires you to explicitly specify max_tokens (most others
        # set it to the maximum allowable output tokens for the model).
        # Claude 4 models currently have maxes of 32k (Opus 4 and 4.1) or
        # 64k (Sonnet 4 and 4.5 and Haiku 4.5). Claude 3.0 maxes at 4k and
        # Claude 3.5 at 8k (3.7 Sonnet can go all the way to 128k since we
        # automatically include the header that enables that features).
        # Therefore, we use 4k as the default for Claude 3 and 3.5 and
        # 32,000 as the default for everything else.
        if self.is_claude_3() or self.is_claude_3_5():
            return 4096
        else:
            return ANTHROPIC_MAX_TOKENS

    @override
    def max_tokens_for_config(self, config: GenerateConfig) -> int | None:
        max_tokens = cast(int, self.max_tokens())
        if self.is_thinking_model():
            reasoning_effort = self.effort_from_reasoning_effort(config)
            if reasoning_effort is not None:
                # xhigh/max sized to reach the migration-guide floor of 64k
                # on top of the 32k base for thinking models.
                max_tokens = max_tokens + anthropic_effort_max_tokens(reasoning_effort)
            else:
                # pre-4.6 path: size for explicit reasoning_tokens, or for
                # the bridged effort->tokens translation when only effort is set.
                bridged = self.bridged_reasoning_tokens(config)
                if bridged is not None:
                    max_tokens = max_tokens + bridged

        # migration-guide floor: xhigh/max effort wants ≥64k max_tokens
        # (model caps below will still clamp on older models)
        if config.effort in ("xhigh", "max"):
            max_tokens = max(max_tokens, ANTHROPIC_HIGH_EFFORT_MAX_TOKENS)

        # apply caps after bumping for reasoning
        if self.is_claude_frontier() and self.is_claude_4_opus():
            # Opus 4.6+ (and future 4.x minor opus versions)
            max_tokens = min(max_tokens, 128000)
        elif self.is_claude_5() or (self.is_claude_latest() and not self.is_claude_4()):
            # Claude 5+ and future major versions: assume opus-class limits
            max_tokens = min(max_tokens, 128000)
        elif self.is_claude_4_5() or self.is_claude_frontier():
            # All other 4.5 / 4.6+ non-opus models (incl. future 4.x minor versions)
            max_tokens = min(max_tokens, 64000)
        elif self.is_claude_4_opus():
            max_tokens = min(max_tokens, 32000)
        elif self.is_claude_3_7():
            max_tokens = min(max_tokens, 128000)
        else:
            max_tokens = min(max_tokens, 64000)

        return max_tokens

    def is_using_thinking(self, config: GenerateConfig) -> bool:
        return self.is_thinking_model() and (
            (self.bridged_reasoning_tokens(config) is not None)
            or (self.effort_from_reasoning_effort(config) is not None)
        )

    def is_using_extended_thinking(self, config: GenerateConfig) -> bool:
        """Whether the request uses extended thinking (`budget_tokens`).

        Pre-4.6 Claude, and 4.6 with `reasoning_tokens` but no
        `reasoning_effort`, use extended thinking; otherwise thinking is
        adaptive (`effort`). Matches the `thinking` type chosen in
        `completion_config`.
        """
        return (
            self.is_using_thinking(config)
            and self.effort_from_reasoning_effort(config) is None
        )

    def _supports_disabling_thinking(self) -> bool:
        """Whether `reasoning_effort="none"` should send a thinking-off config.

        Claude 4.7+ (Opus 4.7/4.8, Sonnet 5, Opus 5, Haiku 5.5) run adaptive
        thinking by default and accept `disabled` to turn it off (on Opus 5 and
        Haiku 5.5 only at effort `high` or below — see completion_config).
        Sonnet 5.5 rejects `disabled`
        but accepts `between_tools`, which turns off up-front thinking.
        Fable/Mythos 5 and Opus 5.5 always think and reject `disabled` (400),
        so `"none"` leaves thinking on for them (the field is omitted).
        """
        if not self.is_claude_4_7_or_later():
            # pre-4.7 models default to no thinking, so `"none"` is honored by
            # simply omitting the `thinking` field
            return False
        if not self.is_claude_5():
            # Opus 4.7 / 4.8 (and future 4.x minors)
            return True
        if self.is_claude_opus_5_5_or_later():
            # unlike Opus 5, Opus 5.5 can't disable thinking at any effort
            return False
        # Claude 5: only tier-named models accept `disabled`. Fable/Mythos also
        # always think but reject `disabled` (400) — as do unknown codename
        # Claude 5 models, which are assumed to follow Fable rather than the
        # tier-named (opus/sonnet) models and Haiku 5.5.
        return (
            self.is_claude_sonnet_5()
            or self.is_claude_opus_5()
            or self.is_claude_haiku_5_5_or_later()
        )

    def apply_thinking_block_binding(
        self, request: dict[str, Any], betas: list[str]
    ) -> None:
        """Opt into dropping prefix-mismatched thinking blocks on bound-thinking models.

        Fable 5.1+, Mythos 5.2, Opus 5.5, Sonnet 5.5, and Haiku 5.5 bind thinking blocks to
        the request prefix that produced them; solvers legitimately edit history, and without
        drop_block such an edit fails the replay with a 400. Applied to every
        request for these models — not only those replaying thinking blocks —
        so the beta header stays uniform across a task's requests (the batcher
        submits a single header set per batch). Mythos 5.1 and
        claude-mythos-preview don't run the binding check but are opted in
        with the rest of their name patterns. Claude names Inspect doesn't
        recognise (a new codename, or a version newer than any known release)
        are assumed to bind as well: models that don't bind accept the opt-in
        (verified live on Claude 4.6 through Fable 5 and on Mythos 5, 5.1,
        and preview). Applied on the
        first-party API and,
        for Sonnet 5.5 (verified live), on Bedrock: the binding-controls beta
        arrives per model on bedrock/vertex and is not offered on foundry, so
        other model/platform pairs stay opted out until verified, and a
        history edit there can still 400. The API accepts `block_binding`
        only with adaptive thinking, so Sonnet 5.5's `between_tools` and Haiku
        5.5's `disabled` (`reasoning_effort="none"`) requests carry the beta
        header but no binding config, and a history edit before a replayed
        thinking block can still 400 there. A caller-supplied
        `extra_body.thinking` shallow-merges over the request body and
        replaces this binding config.
        """
        family = self.model_family()
        binds_thinking = (
            self.is_claude_fable_5_1_or_later()
            or self.is_claude_opus_5_5_or_later()
            or self.is_claude_sonnet_5_5_or_later()
            or self.is_claude_haiku_5_5_or_later()
            or (
                # is_claude_latest() also matches non-Claude names (e.g. a
                # compatible endpoint), which must not have thinking forced on
                _CLAUDE_NAME.search(family) is not None
                and (
                    self.is_claude_latest()
                    or (self.is_claude_5() and _KNOWN_CLAUDE_5.search(family) is None)
                )
            )
        )
        binding_offered = not (
            self.is_bedrock() or self.is_vertex() or self.is_azure()
        ) or (self.is_bedrock() and self.is_claude_sonnet_5_5_or_later())
        if binds_thinking and binding_offered:
            betas.append(_THINKING_BINDING_BETA)
            # adaptive thinking is the server default for these models (assumed
            # for unrecognised names), so sending it explicitly is accepted
            # when the field was omitted
            thinking = request.setdefault("thinking", {"type": "adaptive"})
            if thinking.get("type") == "adaptive":
                thinking["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}

    def resolved_tool_choice(self, tool_choice: ToolChoice) -> ToolChoice:
        """Degrade forced tool choice to auto on models that reject it (400).

        "auto" and "none" pass through unchanged; strict tool use with auto
        remains the schema-enforcement path on Fable/Mythos 5.1, Opus 5.5, and
        Sonnet 5.5.
        """
        if is_forced_tool_choice(tool_choice) and rejects_forced_tool_choice(
            self.model_family()
        ):
            warn_once(
                logger,
                _FORCED_TOOL_CHOICE_WARNING.format(model=self.service_model_name()),
            )
            return "auto"
        return tool_choice

    def bridged_reasoning_tokens(self, config: GenerateConfig) -> int | None:
        """Effective `budget_tokens` for pre-4.6 Claude (uses extended thinking).

        Explicit `reasoning_tokens` wins; otherwise `reasoning_effort` is
        translated via the shared fixed-table bridge. Frontier Claude uses
        adaptive thinking with `effort` and ignores this path (returns None).

        Note: `reasoning_tokens` on Claude 4.7+ (incl. Claude 5) is rejected up
        front in `completion_config` (those models removed `budget_tokens`), so
        this method is never reached with `reasoning_tokens` set on them.
        """
        if config.reasoning_tokens is not None:
            return config.reasoning_tokens
        if (
            not self.is_claude_frontier()
            and config.reasoning_effort is not None
            and config.reasoning_effort != "none"
        ):
            return effort_to_reasoning_tokens(config.reasoning_effort)
        return None

    # see https://github.com/anthropics/anthropic-sdk-python?tab=readme-ov-file#long-requests
    def auto_streaming(self, config: GenerateConfig) -> bool:
        return self.is_using_thinking(config) or (
            config.max_tokens is not None
            and config.max_tokens >= AUTO_STREAMING_MAX_TOKENS
        )

    def is_thinking_model(self) -> bool:
        return not self.is_claude_3() and not self.is_claude_3_5()

    def is_claude_3(self) -> bool:
        return re.search(r"claude-3-[a-zA-Z]", self.model_family()) is not None

    def is_claude_3_5(self) -> bool:
        return "claude-3-5-" in self.model_family()

    def is_claude_3_7(self) -> bool:
        return "claude-3-7-" in self.model_family()

    def is_claude_4(self) -> bool:
        return re.search(r"claude-[a-zA-Z]+-4", self.model_family()) is not None

    def is_claude_4_0(self) -> bool:
        return is_claude_4_0_model(self.model_family())

    def is_claude_4_1(self) -> bool:
        return self._is_claude_4_x(1)

    def is_claude_4_5(self) -> bool:
        return self._is_claude_4_x(5)

    def is_claude_4_6(self) -> bool:
        return self._is_claude_4_x(6)

    def is_claude_4_7(self) -> bool:
        return self._is_claude_4_x(7)

    def is_claude_4_8(self) -> bool:
        return self._is_claude_4_x(8)

    def is_claude_5(self) -> bool:
        return _is_claude_5(self.model_family())

    def is_claude_4_opus(self) -> bool:
        return self.is_claude_4() and "opus" in self.model_family()

    def is_claude_sonnet_5(self) -> bool:
        return self.is_claude_5() and "sonnet" in self.model_family()

    def is_claude_opus_5(self) -> bool:
        return self.is_claude_5() and "opus" in self.model_family()

    def is_claude_fable_5_1_or_later(self) -> bool:
        return is_claude_fable_5_1_model(self.model_family())

    def is_claude_fable_5_2_or_later(self) -> bool:
        """Fable 5.2 or a later Fable 5 point release (a subset of 5.1-or-later)."""
        return is_claude_fable_5_2_model(self.model_family())

    def is_claude_opus_5_5_or_later(self) -> bool:
        """Opus 5.5 or a later point release (a subset of is_claude_opus_5)."""
        return is_claude_opus_5_5_model(self.model_family())

    def is_claude_sonnet_5_5_or_later(self) -> bool:
        """Sonnet 5.5 or a later point release (a subset of is_claude_sonnet_5)."""
        return is_claude_sonnet_5_5_model(self.model_family())

    def is_claude_haiku_5_5_or_later(self) -> bool:
        """Haiku 5.5 or a later Haiku 5 point release."""
        return is_claude_haiku_5_5_model(self.model_family())

    def computer_use_toolset(self) -> bool:
        """Whether the computer tool is declared as Anthropic's computer toolset.

        Auto mode (no `computer_toolset` model arg) uses the toolset where the
        legacy `computer_20251124` tool is rejected (Opus 5.5, Sonnet 5.5, and
        Haiku 5.5 on the Claude API and Vertex; Fable 5.2 everywhere but
        Bedrock) and, where the platform offers
        it, for Fable/Mythos 5.x and other Claude 5 models treated like them. Every other model keeps the
        legacy tool, matching prior behavior; so do Fable/Mythos on Bedrock,
        and Fable before 5.2 and Mythos on Foundry, which offer only the
        legacy tool.
        """
        if self.computer_toolset is not None:
            return self.computer_toolset
        return self.computer_toolset_required() or (
            self.computer_toolset_preferred() and self.computer_toolset_available()
        )

    def computer_toolset_preferred(self) -> bool:
        """Whether the toolset is the default computer use path where offered.

        Fable/Mythos 5.x (and any other Claude 5 model not known to follow
        the Sonnet/Opus 5 or Haiku 5.5 rules) default to the toolset, which is GA for them on the Claude API and
        Vertex; they also accept the legacy tool, so `computer_toolset=false`
        and platforms without the toolset fall back to it.
        """
        return self.is_claude_5() and not (
            self.is_claude_sonnet_5()
            or self.is_claude_opus_5()
            or self.is_claude_haiku_5_5_or_later()
        )

    def computer_toolset_available(self) -> bool:
        """Whether this platform offers the computer toolset for this model.

        Per Anthropic's computer-use docs, platforms other than the Claude API
        and Google Cloud (Vertex) currently offer only the earlier tool
        versions. (Claude Platform on AWS also offers only those, but this
        provider has no client for it, so it needs no case here.) The
        exception is Fable 5.2 on Foundry: it rejects the earlier tool
        everywhere except Bedrock and takes computer use through the toolset.
        """
        if self.is_bedrock():
            return False
        return not self.is_azure() or self.is_claude_fable_5_2_or_later()

    def computer_toolset_required(self) -> bool:
        """Whether the legacy computer tool is rejected for this model/platform.

        Opus 5.5, Sonnet 5.5, and Haiku 5.5 on the Claude API and Vertex
        reject `computer_20251124`; Bedrock and Foundry keep accepting it there.
        Fable 5.2 rejects it on every platform except Bedrock. Every other
        model listed for the legacy tool (Fable 5/5.1 and Mythos included)
        still accepts it.
        """
        if self.is_claude_fable_5_2_or_later():
            return not self.is_bedrock()
        return (
            self.is_claude_opus_5_5_or_later()
            or self.is_claude_sonnet_5_5_or_later()
            or self.is_claude_haiku_5_5_or_later()
        ) and self.computer_toolset_available()

    def _is_claude_4_x(self, x: int) -> bool:
        return (
            re.search(r"claude-[a-zA-Z]+-4-" + str(x), self.model_family()) is not None
        )

    # attempt to not require an inspect package update for new models
    # (assume that all capabilities of claude 4.6 are available in
    # future model versions)
    def is_claude_latest(self) -> bool:
        # future minor version
        if self.is_claude_4() and not (
            self.is_claude_4_0()
            or self.is_claude_4_1()
            or self.is_claude_4_5()
            or self.is_claude_4_6()
            or self.is_claude_4_7()
            or self.is_claude_4_8()
        ):
            return True
        # future major version (newer than Claude 5, which is a known version)
        elif (
            not self.is_claude_3()
            and not self.is_claude_3_5()
            and not self.is_claude_3_7()
            and not self.is_claude_4()
            and not self.is_claude_5()
        ):
            return True
        else:
            return False

    # many feature are 4.6+ which we call "frontier"
    def is_claude_frontier(self) -> bool:
        return (
            self.is_claude_4_6()
            or self.is_claude_4_7()
            or self.is_claude_4_8()
            or self.is_claude_5()
            or self.is_claude_latest()
        )

    # some features (e.g. xhigh effort) require 4.7 or any future minor version
    def is_claude_4_7_or_later(self) -> bool:
        return (
            self.is_claude_4_7()
            or self.is_claude_4_8()
            or self.is_claude_5()
            or self.is_claude_latest()
        )

    def is_claude_4_8_or_later(self) -> bool:
        return self.is_claude_4_8() or self.is_claude_5() or self.is_claude_latest()

    # https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages
    # Claude API and Claude Platform on AWS only; not Bedrock, Vertex, or Foundry.
    def supports_mid_conversation_system(self) -> bool:
        if self.is_bedrock() or self.is_vertex():
            return False
        # claude-mythos-preview falls through is_claude_latest() → True, but
        # the endpoint rejects role:"system" in messages with
        # "role 'system' is not supported on this model" (verified 2026-06-10
        # vs. claude-opus-4-8 which accepts it). Route via <system-reminder>.
        if "mythos-preview" in self.service_model_name():
            return False
        return self.is_claude_4_8_or_later()

    # https://platform.claude.com/docs/en/build-with-claude/cache-diagnostics
    # Claude API only; not Bedrock or Vertex. Enabled when the caller opts
    # in via the cache-diagnosis-2026-04-07 beta header through any of the
    # three caller-controlled paths the provider honors: provider constructor
    # (self.betas), per-request (config.extra_headers), or SDK client default
    # header (set on the underlying AsyncAnthropic). Mirrors the merge done
    # in completion_config + generate so we stay consistent with the headers
    # actually sent to /v1/messages.
    def cache_diagnostics_enabled(self, config: GenerateConfig) -> bool:
        if self.is_bedrock() or self.is_vertex():
            return False
        if _CACHE_DIAGNOSIS_BETA in self.betas:
            return True
        if _CACHE_DIAGNOSIS_BETA in self._client_default_betas():
            return True
        # extraction pops matched keys, so pass a throwaway copy
        return _CACHE_DIAGNOSIS_BETA in self._pull_betas_from_headers(
            dict(config.extra_headers or {})
        )

    @override
    def _client_endpoint(self) -> str | None:
        return str(self.client.base_url)

    @override
    def connection_key(self) -> str:
        """Scope adaptive concurrency per (key, model).

        A pool shared across models lets the faster model's signals push the
        adaptive limit past the slower model's actual ceiling (cram-down).
        Per-model scoping avoids that, at the cost of slight over-fragmentation
        when models actually share an upstream rate-limit budget.
        """
        return f"{self.initial_api_key}:{self.service_model_name()}"

    def service_model_name(self) -> str:
        """Model name without any service prefix."""
        return self.model_name.replace(f"{self.service}/", "", 1)

    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup.

        On Bedrock the cross-region inference profile prefix (us., global.,
        ...) is dropped: the database keys Bedrock ids as `anthropic.claude-...`.
        """
        name = self.service_model_name()
        if self.is_bedrock():
            from ._litellm_proxy_names import strip_bedrock_cross_region

            name = strip_bedrock_cross_region(name)
        return f"anthropic/{name}"

    def input_tokens_name(self) -> str:
        """Model name used for looking up model input tokens."""
        from inspect_ai.model._model_info import _get_model_info_direct

        if "context-1m-2025-08-07" in self.betas:
            return "anthropic/claude-opus-4-6"  # 1MM
        elif self.is_claude_latest():
            # Unknown future version: assume the current 1M frontier.
            return FRONTIER_MODELS["anthropic"]  # 1MM
        elif (
            self.is_claude_5() and _get_model_info_direct(self.canonical_name()) is None
        ):
            # A Claude 5 variant not yet registered in the model-info database
            # (e.g. a tier-named claude-*-5 or a new codename): assume the 1M
            # Claude 5 frontier rather than missing the lookup. Registered
            # Claude 5 models (Opus/Sonnet/Fable/Mythos and their point
            # releases, which fuzzy-match their base entry) fall through to the
            # database below.
            return FRONTIER_MODELS["anthropic"]  # 1MM
        else:
            return super().input_tokens_name()

    @override
    def should_retry(self, ex: BaseException) -> bool | RetryDecision:
        if isinstance(ex, APIStatusError):
            # A mid-stream SSE error event reaches here with the stream's 200
            # status; give it its effective status first (a no-op once
            # generate() has done so) so the rules below classify it.
            ex = _normalize_stream_error(ex)
            retry_after = parse_retry_after_from_exception(ex)
            if ex.status_code == 429:
                # The provider's own classification outranks any message text:
                # a rate_limit_error whose message mentions overload is still a
                # rate limit, and only that kind feeds adaptive concurrency.
                return RetryDecision.rate_limit(retry_after=retry_after)
            if isinstance(ex.body, dict | str):
                # message-based fallback for error bodies without a
                # recognized type (a mid-stream error event whose data fails
                # JSON parsing attaches the raw SSE string as the body)
                body_str = str(ex.body).lower()
                if "overloaded" in body_str or "internal server error" in body_str:
                    return RetryDecision.transient(retry_after=retry_after)
                # TCP interruptions can truncate large request bodies in transit,
                # causing a 400 even though json.dumps() produced valid JSON.
                if (
                    ex.status_code == 400
                    and "not valid json" in body_str
                    and "unexpected end of data" in body_str
                ):
                    return RetryDecision.transient(retry_after=retry_after)

            if isinstance(ex, _UnclassifiedStreamError):
                return RetryDecision.no()

            # standard http status code checking (429 was decided above)
            if not is_retryable_http_status(ex.status_code):
                return RetryDecision.no()
            return RetryDecision.transient(retry_after=retry_after)

        decision = httpx_classify_retry(ex)
        if decision is not None:
            return decision
        if isinstance(ex, APIConnectionError | APITimeoutError):
            return RetryDecision.transient()
        return RetryDecision.no()

    @override
    def is_auth_failure(self, ex: Exception) -> bool:
        if isinstance(ex, APIStatusError):
            return ex.status_code == 401
        return False

    @override
    def collapse_user_messages(self) -> bool:
        return True

    @override
    def collapse_assistant_messages(self) -> bool:
        return True

    @override
    def tools_required(self) -> bool:
        return True

    @override
    def supports_remote_mcp(self) -> bool:
        if self.is_bedrock() or self.is_vertex():
            return False
        else:
            return True

    @override
    def tool_result_images(self) -> bool:
        return True

    @override
    def tool_result_documents(self) -> bool:
        return True

    @override
    def force_reasoning_history(self) -> Literal["none", "all", "last"] | None:
        return "all"

    # convert some common APIStatusError states into 'refusal' model output
    def handle_bad_request(self, ex: APIStatusError) -> ModelOutput | Exception:
        error = exception_message(ex).lower()
        content: str | None = None
        stop_reason: StopReason | None = None

        # NOTE: Using case insensitive matching because the Anthropic Bedrock API seems to capitalize the work 'input' in its error message, other times it doesn't.
        if any(
            message in error.lower()
            for message in [
                "prompt is too long",
                "input is too long",
                "input length and `max_tokens` exceed context limit",
            ]
        ):
            if (
                isinstance(ex.body, dict)
                and "error" in ex.body.keys()
                and isinstance(ex.body.get("error"), dict)
            ):
                error_dict = cast(dict[str, Any], ex.body.get("error"))
                if "message" in error_dict:
                    content = str(error_dict.get("message"))
                else:
                    content = str(error_dict)
            else:
                content = error
            stop_reason = "model_length"
        elif "content filtering" in error:
            content = "Sorry, but I am unable to help with that request."
            stop_reason = "content_filter"

        if content and stop_reason:
            return ModelOutput.from_content(
                model=self.service_model_name(),
                content=content,
                stop_reason=stop_reason,
                error=error,
            )
        else:
            return ex

    async def resolve_chat_input(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        cache_ttl: Literal["5m", "1h"] | None,
    ) -> Tuple[
        list[TextBlockParam] | None,
        list["ToolParamDef"],
        list[BetaRequestMCPServerURLDefinitionParam],
        list[MessageParam],
        bool,
    ]:
        # explicit hints route to _resolve_chat_input_explicit only when
        # caching is enabled and every hint can be honored; otherwise they
        # are stripped and the automatic path below runs instead. An
        # over-budget mark count raises rather than falling back, since
        # falling back would resume caching the tail the marks meant to
        # exclude.
        if _has_cache_breakpoint_hints(input):
            cache_prompt = (
                config.cache_prompt if isinstance(config.cache_prompt, bool) else True
            )
            if cache_prompt:
                model_name = self.model_family()
                if (
                    "claude-3-sonnet" in model_name
                    or "claude-2" in model_name
                    or "claude-instant" in model_name
                ):
                    cache_prompt = False
            if cache_prompt:
                marked = _count_cache_breakpoints(input)
                if marked > MAX_CACHE_BREAKPOINTS:
                    raise ValueError(
                        f"Request has {marked} ContentText.cache_breakpoint marks; "
                        f"Anthropic allows at most {MAX_CACHE_BREAKPOINTS} cache "
                        "breakpoints per request."
                    )
                if _can_honor_cache_breakpoints(input):
                    return await self._resolve_chat_input_explicit(
                        input, tools, config, cache_ttl
                    )
            input = _strip_cache_breakpoints(input)

        # Convert orphaned tool results to text messages before processing
        # (handles case where native compaction summarized away tool_use blocks)
        input = _convert_orphaned_tool_results(input)

        # extract system messages — for Claude 4.8+ (Claude API / Claude
        # Platform on AWS), inline system messages are sent as `role="system"`
        # turns; only the leading contiguous block becomes the top-level
        # `system` param. For other models, only the leading block is hoisted
        # and mid-conversation system messages become `<system-reminder>` user
        # turns (preserving the prompt cache).
        messages: list[ChatMessage]
        if self.supports_mid_conversation_system():
            system_messages, messages = _split_for_mid_conversation_system(input)
        else:
            system_messages, messages = _split_system_as_reminders(input)

        # cleave out MCP servers from tools
        tools, mcp_servers = self.partition_tools(tools)

        # tools
        tools_params = [
            param
            for tool in tools
            for param in self.tool_params_for_tool_info(tool, config)
        ]

        # with the computer toolset declared, every call to the computer tool
        # in the history replays as a toolset member (name = action, with
        # toolset_name) and its result must echo toolset_name -- whichever
        # tool declaration originally produced it
        computer_toolset_call_ids: set[str] = set()
        if any(is_computer_toolset(param) for param in tools_params):
            computer_toolset_call_ids = {
                tool_call.id
                for message in messages
                if isinstance(message, ChatMessageAssistant)
                for tool_call in message.tool_calls or []
                if tool_call.function == INTERNAL_COMPUTER_TOOL_NAME
            }

        # messages
        message_params = [
            (
                await message_param(
                    message, computer_toolset_call_ids=computer_toolset_call_ids
                )
            )
            for message in messages
        ]

        # collapse user messages (as Inspect 'tool' messages become Claude 'user' messages)
        message_params = functools.reduce(
            consecutive_user_message_reducer, message_params, []
        )

        # mcp servers
        mcp_server_params = [
            self.mcp_server_param(mcp_server) for mcp_server in mcp_servers
        ]

        # system messages
        system_param: list[TextBlockParam] | None = None
        if len(system_messages) > 0:
            system_param = [
                TextBlockParam(type="text", text=m.text)
                for m in system_messages
                if m.text
            ]
            if len(system_param) == 0:
                system_param = None
        else:
            system_param = None

        # add caching directives if necessary
        cache_prompt = (
            config.cache_prompt if isinstance(config.cache_prompt, bool) else True
        )

        # only certain claude models qualify
        if cache_prompt:
            model_name = self.model_family()
            if (
                "claude-3-sonnet" in model_name
                or "claude-2" in model_name
                or "claude-instant" in model_name
            ):
                cache_prompt = False

        if cache_prompt:
            # system
            if system_param:
                add_cache_control(system_param[-1], cache_ttl)
            # tools
            if tools_params:
                add_cache_control(tools_params[-1], cache_ttl)
            # mark the second-to-last cacheable block. auto-cache marks the
            # last; this write gives lookback a fallback when that block
            # changes (RAG, scorers, approvers, branching evals). harmless
            # extra write for append-only growth where auto-cache alone
            # suffices. Skip thinking/redacted_thinking blocks — the API
            # rejects cache_control on those.
            if message_params:
                add_lookback_cache_control(message_params, cache_ttl)

        normalize_document_citations(message_params)

        # return chat input
        return (
            system_param,
            tools_params,
            mcp_server_params,
            message_params,
            cache_prompt,
        )

    async def _resolve_chat_input_explicit(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        cache_ttl: Literal["5m", "1h"] | None,
    ) -> Tuple[
        list[TextBlockParam] | None,
        list["ToolParamDef"],
        list[BetaRequestMCPServerURLDefinitionParam],
        list[MessageParam],
        bool,
    ]:
        """Resolve `input` when it carries honorable caller `ContentText.cache_breakpoint` marks.

        Only reached once `resolve_chat_input` has confirmed caching is
        enabled and `_can_honor_cache_breakpoints(input)`. Automatic caching
        (system, tools, message lookback/final markers) is suppressed in
        favor of the caller's own boundaries.
        """
        input = _convert_orphaned_tool_results(input)

        messages: list[ChatMessage]
        if self.supports_mid_conversation_system():
            system_messages, messages = _split_for_mid_conversation_system(input)
        else:
            system_messages, messages = _split_system_as_reminders(input)

        # cleave out MCP servers from tools
        standard_tools, mcp_servers = self.partition_tools(tools)

        # tools
        tools_params = [
            param
            for tool in standard_tools
            for param in self.tool_params_for_tool_info(tool, config)
        ]

        # with the computer toolset declared, every call to the computer tool
        # in the history replays as a toolset member (name = action, with
        # toolset_name) and its result must echo toolset_name -- whichever
        # tool declaration originally produced it
        computer_toolset_call_ids: set[str] = set()
        if any(is_computer_toolset(param) for param in tools_params):
            computer_toolset_call_ids = {
                tool_call.id
                for message in messages
                if isinstance(message, ChatMessageAssistant)
                for tool_call in message.tool_calls or []
                if tool_call.function == INTERNAL_COMPUTER_TOOL_NAME
            }

        message_params = [
            (
                await message_param(
                    message, computer_toolset_call_ids=computer_toolset_call_ids
                )
            )
            for message in messages
        ]

        # collapse user messages (as Inspect 'tool' messages become Claude 'user' messages)
        message_params = functools.reduce(
            consecutive_user_message_reducer, message_params, []
        )

        # mcp servers
        mcp_server_params = [
            self.mcp_server_param(mcp_server) for mcp_server in mcp_servers
        ]

        # preserve per-block boundaries so a stable block isn't flattened
        # together with a varying one into a single cached string
        system_param: list[TextBlockParam] | None = None
        if len(system_messages) > 0:
            system_param = [
                block
                for m in system_messages
                for block in system_content_blocks(m, cache_ttl)
            ]
            if len(system_param) == 0:
                system_param = None
        else:
            system_param = None

        # explicit breakpoints replace the heuristic message/lookback
        # breakpoints, so the caller's chosen boundaries stand alone
        explicit_message_breakpoints = count_message_cache_control(message_params)
        explicit_system_breakpoints = (
            count_block_list_cache_control(system_param) if system_param else 0
        )
        # a native tool (e.g. web_search) can already carry its own
        # cache_control from tool options, before any automatic marking below
        existing_tool_breakpoints = count_block_list_cache_control(tools_params)

        fixed_breakpoints = (
            explicit_message_breakpoints
            + explicit_system_breakpoints
            + existing_tool_breakpoints
        )
        if fixed_breakpoints > MAX_CACHE_BREAKPOINTS:
            raise ValueError(
                f"Request has {fixed_breakpoints} cache breakpoints (explicit "
                "ContentText marks plus native tool cache_control); Anthropic "
                f"allows at most {MAX_CACHE_BREAKPOINTS} per request."
            )

        # auto-mark system/tools only where nothing already marked that
        # scope and there's still budget for it
        room = MAX_CACHE_BREAKPOINTS - fixed_breakpoints
        if system_param and not explicit_system_breakpoints and room > 0:
            add_cache_control(system_param[-1], cache_ttl)
            room -= 1
        if tools_params and not existing_tool_breakpoints and room > 0:
            add_cache_control(tools_params[-1], cache_ttl)

        normalize_document_citations(message_params)

        return (
            system_param,
            tools_params,
            mcp_server_params,
            message_params,
            # explicit breakpoints replace automatic caching entirely
            False,
        )

    def partition_tools(
        self,
        tools: list[ToolInfo],
    ) -> tuple[list[ToolInfo], list[MCPServerConfigHTTP]]:
        standard_tools: list[ToolInfo] = []
        mcp_servers: list[MCPServerConfigHTTP] = []
        for tool in tools:
            if is_mcp_server_tool(tool):
                mcp_servers.append(mcp_server_config(tool))
            else:
                standard_tools.append(tool)
        return standard_tools, mcp_servers

    def tool_params_for_tool_info(
        self, tool: ToolInfo, config: GenerateConfig
    ) -> Sequence["ToolParamDef"]:
        if _ADVISOR_TOOL_OPTION in (tool.options or {}):
            raise PrerequisiteError(
                "Anthropic's advisor tool (advisor_20260301) is not supported by "
                "Inspect's Anthropic provider."
            )
        # Use a native tool implementation when available. Otherwise, use the
        # standard tool implementation
        return self.maybe_native_tool_params(tool, config) or [
            ToolParam(
                name=tool.name,
                description=tool.description,
                input_schema=json_schema_dump(tool.parameters),
            )
        ]

    def mcp_server_param(
        self, mcp_server: MCPServerConfigHTTP
    ) -> BetaRequestMCPServerURLDefinitionParam:
        return BetaRequestMCPServerURLDefinitionParam(
            name=mcp_server.name,
            type="url",
            url=mcp_server.url,
            authorization_token=mcp_server.authorization_token,
            tool_configuration=BetaRequestMCPServerToolConfigurationParam(
                enabled=True, allowed_tools=mcp_server.tools
            )
            if isinstance(mcp_server.tools, list)
            else None,
        )

    def maybe_native_tool_params(
        self, tool: ToolInfo, config: GenerateConfig
    ) -> Sequence["ToolParamDef"] | None:
        if config.internal_tools is not False:
            web_search_params = self.web_search_tool_params(tool)
            if web_search_params is not None:
                return web_search_params
            else:
                param = (
                    self.computer_use_tool_param(tool)
                    or self.text_editor_tool_param(tool)
                    or self.memory_tool_param(tool)
                    or self.code_execution_tool_param(tool)
                )
                if param is not None:
                    return [param]
                else:
                    return None
        else:
            return None

    def computer_use_tool_param(
        self, tool: ToolInfo
    ) -> (
        BetaToolComputerUse20250124Param
        | BetaToolComputerUse20251124Param
        | BetaComputerToolset20260801Param
        | None
    ):
        # check for compatible 'computer' tool
        if is_computer_tool_info(tool):
            if self.is_claude_3_5():
                warn_once(
                    logger,
                    "Use of Anthropic's native computer use support is not enabled in Claude 3.5. Please use 3.7 or later to leverage the native support.",
                )
                return None
            if self.computer_use_toolset():
                # only reachable when forced: auto mode never picks the toolset
                # on a platform that does not offer it
                if not self.computer_toolset_available():
                    raise PrerequisiteError(
                        f"Anthropic's computer toolset (computer_toolset_20260801) "
                        f"is only offered on the Claude API and Vertex, not for "
                        f"'{self.service_model_name()}' on this platform. Remove "
                        "computer_toolset=true to use the legacy computer tool."
                    )
                # the toolset is documented for Opus 4.8, Sonnet 5/5.5, Opus 5/5.5,
                # Haiku 5.5 and Fable/Mythos 5.x (so a forced opt-in on older
                # models errors)
                if not self.is_claude_4_8_or_later():
                    raise PrerequisiteError(
                        f"Anthropic's computer toolset (computer_toolset_20260801) is "
                        f"not supported by the model '{self.service_model_name()}'. "
                        "It requires Claude Opus 4.8, Sonnet 5, Opus 5 or later; "
                        "remove the computer_toolset model arg to use the legacy "
                        "computer tool."
                    )
                # no display dimensions (coordinates are in the pixel space of
                # the screenshots we return); zoom is enabled by default and the
                # inspect computer tool always supports it, so no configs.
                return BetaComputerToolset20260801Param(type=COMPUTER_TOOLSET_TYPE)
            # legacy path forced (computer_toolset=false) where the legacy tool
            # is rejected (Opus/Sonnet/Haiku 5.5 on the Claude API / Vertex;
            # Fable 5.2 everywhere but Bedrock)
            if self.computer_toolset_required():
                raise PrerequisiteError(
                    f"The legacy computer tool (computer_20251124) is not supported "
                    f"by the model '{self.service_model_name()}' on this platform. "
                    "Remove computer_toolset=false to use Anthropic's computer "
                    "toolset (computer_toolset_20260801)."
                )
            # Note: The dimensions passed here for display_width_px and display_height_px
            # should match the dimensions of screenshots returned by the tool. Those
            # dimensions will always be one of the values in MAX_SCALING_TARGETS
            # in _x11_client.py. This default container is currently configured with
            # a native display resolution of 1920x1080 and 1366x768 (FWXGA) as the
            # screenshot/API resolution since this most closely matches that native
            # 16:9 aspect ratio.
            #
            # TODO: enhance this code to calculate the dimensions based on the scaled screen
            # size used by the container.
            # computer_20251124 is supported by Claude Opus 5, Sonnet 5,
            # Opus 4.6/4.7/4.8, Sonnet 4.6, and Opus 4.5 (and by Opus, Sonnet,
            # and Haiku 5.5 on Bedrock and Foundry, where the toolset is not
            # offered)
            if self.is_claude_frontier() or (
                self.is_claude_4_5() and self.is_claude_4_opus()
            ):
                return BetaToolComputerUse20251124Param(
                    type="computer_20251124",
                    name="computer",
                    display_width_px=1366,
                    display_height_px=768,
                    display_number=1,
                    enable_zoom=True,
                )
            else:
                return BetaToolComputerUse20250124Param(
                    type="computer_20250124",
                    name="computer",
                    display_width_px=1366,
                    display_height_px=768,
                    display_number=1,
                )
        # not a computer_use tool
        else:
            return None

    def text_editor_tool_param(
        self, tool: ToolInfo
    ) -> (
        ToolTextEditor20250124Param
        | BetaToolTextEditor20241022Param
        | BetaToolTextEditor20250429Param
        | BetaToolTextEditor20250728Param
        | None
    ):
        # See: https://docs.anthropic.com/en/docs/agents-and-tools/tool-use/text-editor-tool#before-using-the-text-editor-tool
        # TODO: It would be great to enhance our `is_claude_xxx` functions to help here.
        if self.model_family().startswith(("claude-3-5-haiku", "claude-3-opus")):
            return None

        # check for compatible 'text editor' tool
        if tool.name == "text_editor" and (
            sorted(tool.parameters.properties.keys())
            == sorted(
                [
                    "command",
                    "file_text",
                    "insert_line",
                    "new_str",
                    "old_str",
                    "path",
                    "view_range",
                ]
            )
        ):
            return (
                BetaToolTextEditor20250728Param(
                    type="text_editor_20250728", name="str_replace_based_edit_tool"
                )
                if self.is_claude_4() or self.is_claude_5() or self.is_claude_latest()
                else BetaToolTextEditor20241022Param(
                    type="text_editor_20241022", name="str_replace_editor"
                )
                if self.is_claude_3_5()
                else ToolTextEditor20250124Param(
                    type="text_editor_20250124", name="str_replace_editor"
                )
            )
        # not a text_editor tool
        else:
            return None

    def web_search_tool_params(
        self, tool: ToolInfo
    ) -> (
        list[
            WebSearchTool20250305Param
            | BetaWebFetchTool20250910Param
            | WebSearchTool20260209Param
            | BetaWebFetchTool20260209Param
        ]
        | None
    ):
        if (
            tool.name == "web_search"
            and tool.options
            and "anthropic" in tool.options
            and (_supports_web_search(self.model_family()) or self.is_claude_frontier())
        ):
            # do we support dynamic filtering? (claude 4.6 and later; not
            # available on vertex or bedrock)
            # https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool#dynamic-filtering
            web_search_filtering = self.is_claude_frontier() and not (
                self.is_vertex() or self.is_bedrock()
            )
            return _web_search_tool_params(
                tool.options["anthropic"], web_search_filtering
            )
        else:
            return None

    def code_execution_tool_param(
        self, tool: ToolInfo
    ) -> BetaCodeExecutionTool20250825Param | None:
        if (
            tool.name == "code_execution"
            and _supports_code_interpreter(self.model_family())
            and tool.options
            and "anthropic" in tool.options.get("providers", {})
        ):
            return BetaCodeExecutionTool20250825Param(
                name="code_execution", type="code_execution_20250825"
            )
        else:
            return None

    def memory_tool_param(self, tool: ToolInfo) -> BetaMemoryTool20250818Param | None:
        # check for compatible 'memory' tool
        if tool.name == "memory" and (
            sorted(tool.parameters.properties.keys())
            == sorted(
                [
                    "command",
                    "file_text",
                    "insert_line",
                    "insert_text",
                    "new_path",
                    "new_str",
                    "old_path",
                    "old_str",
                    "path",
                    "view_range",
                ]
            )
        ):
            # memory tool supported on Claude 4+ models
            if _supports_memory(self.model_family()):
                return BetaMemoryTool20250818Param(
                    type="memory_20250818",
                    name="memory",
                )
            else:
                return None
        else:
            return None

    def effort_from_reasoning_effort(
        self, config: GenerateConfig
    ) -> Literal["max", "high", "medium", "low", "xhigh"] | None:
        # claude 4.6 supports reasoning effort via type: "adaptive"
        if (
            config.reasoning_effort is not None
            and config.reasoning_effort != "none"
            and (self.is_claude_frontier())
        ):
            match config.reasoning_effort:
                case "low" | "minimal":
                    return "low"
                case "medium":
                    return "medium"
                case "high":
                    return "high"
                case "xhigh":
                    return "xhigh" if self.is_claude_4_7_or_later() else "high"
                case "max":
                    return "max"

        else:
            return None


def _messages_contain_thinking(messages: list[MessageParam]) -> bool:
    """Check if any message contains thinking or redacted_thinking blocks."""
    for msg in messages:
        content = msg.get("content", [])
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    block_type = block.get("type", "")
                    if block_type in ("thinking", "redacted_thinking"):
                        return True
    return False


def _messages_contain_compaction(messages: list[ChatMessage]) -> bool:
    """Check if any message contains compaction blocks."""
    for msg in messages:
        if isinstance(msg.content, list):
            for content in msg.content:
                if _is_compaction_content(content):
                    return True
    return False


def _is_claude_5(model_name: str) -> bool:
    """Check if a model name is a Claude 5 model.

    Claude 5 model names carry no tier word (e.g. claude-fable-5,
    claude-mythos-5); match any claude-<name>-5. This deliberately also matches
    point-release, tier-named, and new-codename variants (claude-fable-5-1,
    claude-opus-5, claude-saga-5) so they are treated as known Claude 5 models
    without requiring a package update. Existing names with a digit before the
    trailing -5 (claude-haiku-4-5, claude-3-5-*) do not match.
    """
    return re.search(r"claude-[a-zA-Z]+-5", model_name) is not None


def _supports_web_search(model_name: str) -> bool:
    """Check if the model supports Anthropic's native web search tool."""
    # https://docs.anthropic.com/en/docs/agents-and-tools/tool-use/web-search-tool#supported-models
    # https://docs.anthropic.com/en/docs/about-claude/models/overview#model-aliases
    # https://docs.anthropic.com/en/docs/about-claude/model-deprecations
    return model_name.startswith(
        ("claude-opus-4", "claude-sonnet-4", "claude-haiku-4", "claude-3-7-sonnet")
    ) or model_name in ("claude-3-5-sonnet-latest", "claude-3-5-haiku-latest")


def _supports_code_interpreter(model_name: str) -> bool:
    # https://platform.claude.com/docs/en/agents-and-tools/tool-use/code-execution-tool#model-compatibility
    # (all Claude 5 models — Opus, Sonnet, Fable, Mythos — support it)
    return model_name.startswith(
        (
            "claude-opus-4",
            "claude-sonnet-4",
            "claude-haiku-4",
            "claude-3-7-sonnet",
            "claude-3-5-haiku-latest",
        )
    ) or _is_claude_5(model_name)


def _supports_memory(model_name: str) -> bool:
    """Check if the model supports Anthropic's native memory tool."""
    # https://docs.claude.com/en/docs/agents-and-tools/tool-use/memory-tool
    return model_name.startswith(
        ("claude-sonnet-4", "claude-opus-4", "claude-haiku-4")
    ) or _is_claude_5(model_name)


_WEB_SEARCH_TOOL_TYPES = ("web_search_20250305", "web_search_20260209")


def _web_search_tool_params(
    maybe_anthropic_options: object,
    web_search_filtering: bool = False,
) -> list[
    WebSearchTool20250305Param
    | BetaWebFetchTool20250910Param
    | WebSearchTool20260209Param
    | BetaWebFetchTool20260209Param
]:
    if maybe_anthropic_options is not None and not isinstance(
        maybe_anthropic_options, dict
    ):
        raise TypeError(
            f"Expected a dictionary for anthropic_options, got {type(maybe_anthropic_options)}"
        )

    # an explicit search tool version (e.g. the one a bridged client declared)
    # selects the matching search/fetch pair
    if maybe_anthropic_options and "type" in maybe_anthropic_options:
        tool_type = maybe_anthropic_options["type"]
        if tool_type not in _WEB_SEARCH_TOOL_TYPES:
            raise ValueError(
                f"Unsupported Anthropic web_search tool type {tool_type!r} "
                f"(supported: {', '.join(_WEB_SEARCH_TOOL_TYPES)})."
            )
        web_search_filtering = tool_type == "web_search_20260209"

    # use the dynamic filtering tool versions when supported (these run web
    # search/fetch inside the code execution sandbox so the model can filter
    # results programmatically before they enter the context window)
    web_fetch_tool: BetaWebFetchTool20250910Param | BetaWebFetchTool20260209Param
    web_search_tool: WebSearchTool20250305Param | WebSearchTool20260209Param
    if web_search_filtering:
        web_fetch_tool = BetaWebFetchTool20260209Param(
            name="web_fetch", type="web_fetch_20260209"
        )
        web_search_tool = WebSearchTool20260209Param(
            name="web_search",
            type="web_search_20260209",
        )
    else:
        web_fetch_tool = BetaWebFetchTool20250910Param(
            name="web_fetch", type="web_fetch_20250910"
        )
        web_search_tool = WebSearchTool20250305Param(
            name="web_search",
            type="web_search_20250305",
        )

    if maybe_anthropic_options:
        if "allowed_domains" in maybe_anthropic_options:
            web_search_tool["allowed_domains"] = maybe_anthropic_options[
                "allowed_domains"
            ]
            web_fetch_tool["allowed_domains"] = web_search_tool["allowed_domains"]
        if "blocked_domains" in maybe_anthropic_options:
            web_search_tool["blocked_domains"] = maybe_anthropic_options[
                "blocked_domains"
            ]
            web_fetch_tool["blocked_domains"] = web_search_tool["blocked_domains"]
        if "cache_control" in maybe_anthropic_options:
            web_search_tool["cache_control"] = maybe_anthropic_options["cache_control"]
        if "max_uses" in maybe_anthropic_options:
            web_search_tool["max_uses"] = maybe_anthropic_options["max_uses"]
            web_fetch_tool["max_uses"] = web_search_tool["max_uses"]
        if "user_location" in maybe_anthropic_options:
            web_search_tool["user_location"] = maybe_anthropic_options["user_location"]
        if "allowed_callers" in maybe_anthropic_options:
            web_search_tool["allowed_callers"] = maybe_anthropic_options[
                "allowed_callers"
            ]
            web_fetch_tool["allowed_callers"] = web_search_tool["allowed_callers"]

        if "citations" in maybe_anthropic_options:
            web_fetch_tool["citations"] = maybe_anthropic_options["citations"]

        if "max_content_tokens" in maybe_anthropic_options:
            web_fetch_tool["max_content_tokens"] = maybe_anthropic_options[
                "max_content_tokens"
            ]

    return [web_fetch_tool, web_search_tool]


# tools can be either a stock tool param or a special Anthropic native use tool param
ToolParamDef = (
    ToolParam
    | BetaToolComputerUse20250124Param
    | BetaToolComputerUse20251124Param
    | BetaComputerToolset20260801Param
    | ToolTextEditor20250124Param
    | BetaToolTextEditor20241022Param
    | BetaToolTextEditor20250429Param
    | BetaToolTextEditor20250728Param
    | WebSearchTool20250305Param
    | WebSearchTool20260209Param
    | BetaMemoryTool20250818Param
    | BetaCodeExecutionTool20250825Param
    | BetaWebFetchTool20250910Param
    | BetaWebFetchTool20260209Param
    | BetaAdvisorTool20260301Param
)


def is_tool_param(param: ToolParamDef) -> TypeGuard[ToolParam]:
    return "input_schema" in param


def is_text_editor_tool(
    param: ToolParamDef,
) -> TypeGuard[
    ToolTextEditor20250124Param
    | BetaToolTextEditor20241022Param
    | BetaToolTextEditor20250429Param
    | BetaToolTextEditor20250728Param
]:
    type = param.get("type", None)
    if type is not None:
        return type.startswith("text_editor") and not is_tool_param(param)
    else:
        return False


def is_computer_tool(
    param: ToolParamDef,
) -> TypeGuard[BetaToolComputerUse20250124Param | BetaToolComputerUse20251124Param]:
    return param.get("name") == "computer" and not is_tool_param(param)


def is_computer_toolset(
    param: ToolParamDef,
) -> TypeGuard[BetaComputerToolset20260801Param]:
    return param.get("type") == COMPUTER_TOOLSET_TYPE


def is_web_search_tool(
    param: ToolParamDef,
) -> TypeGuard[WebSearchTool20250305Param | WebSearchTool20260209Param]:
    return param.get("name") == "web_search" and not is_tool_param(param)


def is_web_fetch_tool(
    param: ToolParamDef,
) -> TypeGuard[BetaWebFetchTool20250910Param | BetaWebFetchTool20260209Param]:
    return param.get("name") == "web_fetch" and not is_tool_param(param)


def _allow_direct_web_search(tools_param: list[ToolParamDef]) -> None:
    """Let a forced tool choice call the dynamic filtering web search.

    `web_search_20260209` defaults `allowed_callers` to the code execution
    caller only, and the API rejects a `tool_choice` naming a tool the model
    cannot call directly. A forced choice is a request for a direct call, so
    add the direct caller unless `allowed_callers` was set explicitly.
    """
    for param in tools_param:
        if (
            is_web_search_tool(param)
            and param["type"] == "web_search_20260209"
            and "allowed_callers" not in param
        ):
            param["allowed_callers"] = ["direct", "code_execution_20260120"]


def is_memory_tool(param: ToolParamDef) -> TypeGuard[BetaMemoryTool20250818Param]:
    return param.get("name") == "memory" and not is_tool_param(param)


def is_bash_tool(
    param: ToolParamDef,
) -> TypeGuard[BetaToolBash20250124Param]:
    return param.get("name") == "bash" and not is_tool_param(param)


def is_code_execution_tool(
    param: ToolParamDef,
) -> TypeGuard[BetaCodeExecutionTool20250825Param]:
    return param.get("name") == "code_execution" and not is_tool_param(param)


ADVISOR_TOOL_TYPE = "advisor_20260301"
ADVISOR_BETA = "advisor-tool-2026-03-01"
_ADVISOR_TOOL_OPTION = "anthropic_advisor"


def is_advisor_tool(param: ToolParamDef) -> TypeGuard[BetaAdvisorTool20260301Param]:
    return param.get("type") == ADVISOR_TOOL_TYPE


def advisor_tool_info(param: BetaAdvisorTool20260301Param) -> ToolInfo:
    """A client's advisor tool declaration, for callers that read declarations.

    The declaration is kept as written in `options`. Inspect does not run the
    advisor: the agent bridges refuse it, and the provider raises if it is
    asked to send it.
    """
    return ToolInfo(
        name="advisor",
        description="Anthropic advisor server tool.",
        options={_ADVISOR_TOOL_OPTION: dict(param)},
    )


# Block types the API rejects `cache_control` on ("Extra inputs are not
# permitted"): thinking blocks, and the server-side `fallback` block that
# records a refused turn being served by a fallback model.
_NON_CACHEABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking", "fallback"})


def add_lookback_cache_control(
    message_params: list[MessageParam], ttl: Literal["5m", "1h"] | None = None
) -> None:
    """Tag the second-to-last cacheable content block across `message_params`.

    Walks blocks in reverse (last message first), skipping
    thinking/redacted_thinking and server-side `fallback` blocks (the API
    rejects `cache_control` on those with `Extra inputs are not permitted`),
    and tags the second cacheable block found. Tagging the *second*-to-last rather than the last gives lookback
    caching a fallback when the final block changes (RAG, scorers, approvers,
    branching) — auto-cache already covers the very last block.

    Bare-string content counts as one cacheable block for position purposes
    (it is the "last block" that auto-cache covers) but cannot itself carry
    a `cache_control` field, so it is counted but never tagged.
    """
    seen_cacheable = 0
    for msg in reversed(message_params):
        content = msg["content"]
        if isinstance(content, str):
            seen_cacheable += 1
            if seen_cacheable >= 2:
                return
        elif isinstance(content, list):
            for block in reversed(content):
                if (
                    isinstance(block, dict)
                    and block.get("type") in _NON_CACHEABLE_BLOCK_TYPES
                ):
                    continue
                seen_cacheable += 1
                if seen_cacheable == 2:
                    add_cache_control(cast(dict[str, Any], block), ttl)
                    return


# Anthropic rejects requests with more cache_control markers than this.
MAX_CACHE_BREAKPOINTS = 4


def count_block_list_cache_control(blocks: Sequence[object]) -> int:
    """Number of blocks in `blocks` carrying `cache_control`."""
    return sum(
        1 for block in blocks if isinstance(block, dict) and "cache_control" in block
    )


def count_message_cache_control(message_params: list[MessageParam]) -> int:
    """Number of top-level content blocks in `message_params` carrying `cache_control`."""
    return sum(
        count_block_list_cache_control(msg["content"])
        for msg in message_params
        if isinstance(msg["content"], list)
    )


def add_cache_control(
    param: TextBlockParam
    | ToolParam
    | BetaToolComputerUse20250124Param
    | BetaToolComputerUse20251124Param
    | BetaComputerToolset20260801Param
    | ToolTextEditor20250124Param
    | BetaToolTextEditor20241022Param
    | BetaToolTextEditor20250429Param
    | BetaToolTextEditor20250728Param
    | WebSearchTool20250305Param
    | WebSearchTool20260209Param
    | BetaMemoryTool20250818Param
    | BetaCodeExecutionTool20250825Param
    | BetaWebFetchTool20250910Param
    | BetaWebFetchTool20260209Param
    | BetaAdvisorTool20260301Param
    | dict[str, Any],
    ttl: Literal["5m", "1h"] | None = None,
) -> None:
    cast(dict[str, Any], param)["cache_control"] = cache_control_param(ttl)


def cache_control_param(ttl: Literal["5m", "1h"] | None) -> CacheControlEphemeralParam:
    cache_control = CacheControlEphemeralParam(type="ephemeral")
    if ttl is not None:
        cache_control["ttl"] = ttl
    return cache_control


def consecutive_user_message_reducer(
    messages: list[MessageParam],
    message: MessageParam,
) -> list[MessageParam]:
    return consecutive_message_reducer(messages, message, "user")


def consecutive_message_reducer(
    messages: list[MessageParam],
    message: MessageParam,
    role: Literal["user", "assistant"],
) -> list[MessageParam]:
    if message["role"] == role and len(messages) > 0 and messages[-1]["role"] == role:
        messages[-1] = combine_messages(messages[-1], message)
    else:
        messages.append(message)
    return messages


def combine_messages(a: MessageParam, b: MessageParam) -> MessageParam:
    # TODO: Fix this code as it currently drops interesting properties when combining
    a_content = a["content"]
    b_content = b["content"]
    content: MessageContentParam
    if isinstance(a_content, str) and isinstance(b_content, str):
        content = f"{a_content}\n{b_content}"
    elif isinstance(a_content, list) and isinstance(b_content, list):
        content = a_content + b_content
    elif isinstance(a_content, str) and isinstance(b_content, list):
        content = [TextBlockParam(type="text", text=a_content)] + b_content
    elif isinstance(a_content, list) and isinstance(b_content, str):
        content = a_content + [TextBlockParam(type="text", text=b_content)]
    else:
        raise ValueError(f"Unexpected content types for messages: {a}, {b}")
    if a["role"] == "assistant":
        return AssistantMessageParam(role="assistant", content=content)
    assert a["role"] == "user"
    return UserMessageParam(role="user", content=content)


def message_tool_choice(
    tool_choice: ToolChoice, config: GenerateConfig
) -> ToolChoiceParam:
    # carve out "none" (it doesn't support disable_parallel_tool_use)
    if tool_choice == "none":
        return ToolChoiceNoneParam(type="none")

    # determine tool_choice_param
    if isinstance(tool_choice, ToolFunction):
        tool_choice_param: (
            ToolChoiceToolParam | ToolChoiceAnyParam | ToolChoiceAutoParam
        ) = ToolChoiceToolParam(
            type="tool",
            name=tool_choice.name,
        )
    elif tool_choice == "any":
        tool_choice_param = ToolChoiceAnyParam(type="any")
    else:
        tool_choice_param = ToolChoiceAutoParam(type="auto")

    # set parallel_tool_calls if specified
    if config.parallel_tool_calls is not None:
        tool_choice_param["disable_parallel_tool_use"] = not config.parallel_tool_calls

    # return
    return tool_choice_param


def _tool_result_to_text(msg: ChatMessageTool) -> str:
    """Convert a tool result message to plain text."""
    function_name = msg.function or "unknown"

    # Extract text content
    if isinstance(msg.content, str):
        content = msg.content
    else:
        # Join text content from list
        content = "\n".join(c.text for c in msg.content if isinstance(c, ContentText))

    # Include error if present
    if msg.error:
        return (
            f"[Tool result for {function_name} (error: {msg.error.message})]\n{content}"
        )
    else:
        return f"[Tool result for {function_name}]\n{content}"


def _convert_orphaned_tool_results(
    messages: list[ChatMessage],
) -> list[ChatMessage]:
    """Convert orphaned tool results to regular user text messages.

    When native compaction summarizes away tool_use blocks, subsequent tool_results
    become "orphaned" (their tool_use_id has no match). This function detects such
    orphans and converts them to regular user text messages so the API doesn't
    reject them.

    Args:
        messages: List of messages to process.

    Returns:
        New list with orphaned tool results converted to user text messages.
    """
    # Collect all tool_use IDs from assistant messages
    tool_use_ids: set[str] = set()
    for msg in messages:
        if isinstance(msg, ChatMessageAssistant) and msg.tool_calls:
            for tc in msg.tool_calls:
                tool_use_ids.add(tc.id)

    # Process messages, converting orphaned tool results to text
    result: list[ChatMessage] = []
    for msg in messages:
        if isinstance(msg, ChatMessageTool) and msg.tool_call_id:
            if msg.tool_call_id not in tool_use_ids:
                # Orphaned tool result - convert to user text message
                text_content = _tool_result_to_text(msg)
                result.append(ChatMessageUser(content=text_content))
            else:
                result.append(msg)
        else:
            result.append(msg)

    return result


def _cache_breakpoint(block: ContentText) -> bool:
    """Whether `block` requests an explicit cache breakpoint.

    Uses `getattr` since Inspect's local response cache persists pickled
    `ModelOutput` objects across version upgrades; unpickling bypasses
    pydantic defaults, so a `ContentText` pickled before this field existed
    genuinely lacks the attribute. A missing attribute means unmarked.
    """
    return bool(getattr(block, "cache_breakpoint", None))


def _message_has_cache_breakpoint(message: ChatMessage) -> bool:
    return isinstance(message.content, list) and any(
        isinstance(block, ContentText) and _cache_breakpoint(block)
        for block in message.content
    )


def _has_cache_breakpoint_hints(messages: list[ChatMessage]) -> bool:
    """Cheap presence check for any `ContentText.cache_breakpoint` mark."""
    return any(_message_has_cache_breakpoint(message) for message in messages)


def _count_cache_breakpoints(messages: list[ChatMessage]) -> int:
    """Number of `ContentText.cache_breakpoint` marks across `messages`."""
    return sum(
        1
        for message in messages
        if isinstance(message.content, list)
        for block in message.content
        if isinstance(block, ContentText) and _cache_breakpoint(block)
    )


def _strip_cache_breakpoints(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Copy of `messages` with every `ContentText.cache_breakpoint` mark removed.

    Non-mutating: only messages that actually carry a mark are copied.
    """
    result: list[ChatMessage] = []
    for message in messages:
        if not _message_has_cache_breakpoint(message):
            result.append(message)
            continue
        content = cast(list[Content], message.content)
        stripped_content: list[Content] = [
            block.model_copy(update={"cache_breakpoint": None})
            if isinstance(block, ContentText) and _cache_breakpoint(block)
            else block
            for block in content
        ]
        result.append(message.model_copy(update={"content": stripped_content}))
    return result


def _can_honor_cache_breakpoints(input: list[ChatMessage]) -> bool:
    """Whether every `ContentText.cache_breakpoint` mark in `input` can be honored.

    Checked once, up front — the whole request falls back to normal
    automatic caching (every mark stripped) rather than honoring some marks
    and not others. Supported: a leading system message, or an ordinary
    non-empty user/assistant block. Not supported: a mid-conversation system
    message, a tool result (no way to mark a boundary inside either), or an
    empty text block (Anthropic rejects those outright and Inspect
    substitutes a placeholder, so a mark there would attach to the
    placeholder instead of real content).
    """
    if _count_cache_breakpoints(input) > MAX_CACHE_BREAKPOINTS:
        return False

    if any(
        isinstance(block, ContentText) and _cache_breakpoint(block) and not block.text
        for message in input
        if isinstance(message.content, list)
        for block in message.content
    ):
        return False

    i = 0
    while i < len(input) and isinstance(input[i], ChatMessageSystem):
        leading = cast(ChatMessageSystem, input[i])
        if isinstance(leading.content, list):
            text_blocks = [
                block for block in leading.content if isinstance(block, ContentText)
            ]
            marked = [
                idx for idx, block in enumerate(text_blocks) if _cache_breakpoint(block)
            ]
            if marked:
                trailing = text_blocks[marked[-1] + 1 :]
                if len(trailing) == 1 and not trailing[0].text:
                    # a lone trailing empty block would be dropped as an
                    # invalid empty text block, losing its separator
                    return False
        i += 1

    return not any(
        isinstance(message, ChatMessageSystem | ChatMessageTool)
        and _message_has_cache_breakpoint(message)
        for message in input[i:]
    )


def _split_system_as_reminders(
    input: list[ChatMessage],
) -> tuple[list[ChatMessageSystem], list[ChatMessage]]:
    """Split system messages for models without mid-conversation support.

    Pulls the leading contiguous block of system messages into the top-level
    `system` field (preserving the cacheable prefix). Any remaining
    mid-conversation system messages are converted to user turns wrapped in
    `<system-reminder>` tags rather than hoisted to the top-level field, which
    would bust the prompt cache on every new injection. The tag matches the
    convention Claude Code uses for pre-4.8 models, so models post-trained on
    those transcripts recognize it as an instruction signal.

    Exception: a system message adjacent to a tool result is hoisted instead.
    Tool results map to user-role wire messages, and the consecutive-user
    reducer merges adjacent user turns, so a reminder placed next to a tool
    result would fold into the tool-result turn. Non-tool-result content in a
    tool-result turn restarts the assistant loop and strips prior thinking /
    cache context on tool-use continuations, so those reminders are hoisted.

    A mid-conversation `cache_breakpoint` mark is disqualified and stripped
    by `_can_honor_cache_breakpoints` before this runs, so none reach here.
    """
    top: list[ChatMessageSystem] = []
    i = 0
    while i < len(input) and isinstance(input[i], ChatMessageSystem):
        top.append(cast(ChatMessageSystem, input[i]))
        i += 1

    rest = input[i:]
    result: list[ChatMessage] = []
    hoisted = 0
    for idx, m in enumerate(rest):
        if not isinstance(m, ChatMessageSystem):
            result.append(m)
            continue

        # neighbors that determine the user-role run this reminder would join:
        # the last already-emitted message, and the next non-system message
        # (consecutive systems are evaluated independently).
        prev_msg = result[-1] if result else None
        next_msg = next(
            (
                later
                for later in rest[idx + 1 :]
                if not isinstance(later, ChatMessageSystem)
            ),
            None,
        )
        if isinstance(prev_msg, ChatMessageTool) or isinstance(
            next_msg, ChatMessageTool
        ):
            top.append(m)
            hoisted += 1
        else:
            result.append(
                ChatMessageUser(
                    content=f"<system-reminder>\n{m.text}\n</system-reminder>"
                )
            )

    if hoisted:
        warn_once(logger, _REMINDER_SYSTEM_HOISTED_WARNING.format(count=hoisted))

    return top, result


def _split_for_mid_conversation_system(
    input: list[ChatMessage],
) -> tuple[list[ChatMessageSystem], list[ChatMessage]]:
    """Split system messages for Claude 4.8+ mid-conversation support.

    Pulls the leading contiguous block of system messages into the top-level
    `system` field. Remaining system messages stay inline (will be serialized
    as `role="system"` turns). Enforces the API's placement invariants by
    merging consecutive mid-conversation systems and hoisting any in invalid
    positions back to the top-level field.

    A mid-conversation `cache_breakpoint` mark is disqualified and stripped
    by `_can_honor_cache_breakpoints` before this runs, so none reach here.
    """
    # 1. Pull leading contiguous block.
    top: list[ChatMessageSystem] = []
    i = 0
    while i < len(input) and isinstance(input[i], ChatMessageSystem):
        top.append(cast(ChatMessageSystem, input[i]))
        i += 1

    # 2. Pre-merge consecutive system messages in the remainder so the
    #    placement check below sees the effective neighbors.
    merged: list[ChatMessage] = []
    for m in input[i:]:
        if (
            isinstance(m, ChatMessageSystem)
            and merged
            and isinstance(merged[-1], ChatMessageSystem)
        ):
            prev_sys = cast(ChatMessageSystem, merged.pop())
            merged.append(ChatMessageSystem(content=f"{prev_sys.text}\n\n{m.text}"))
        else:
            merged.append(m)

    # 3. Walk and classify each system message; hoist invalid ones.
    result: list[ChatMessage] = []
    hoisted = 0
    for j, m in enumerate(merged):
        if not isinstance(m, ChatMessageSystem):
            result.append(m)
            continue
        prev_msg = result[-1] if result else None
        next_msg = merged[j + 1] if j + 1 < len(merged) else None
        if _valid_mid_conv_position(prev_msg, next_msg):
            result.append(m)
        else:
            top.append(m)
            hoisted += 1

    if hoisted:
        warn_once(logger, _MID_CONV_SYSTEM_HOISTED_WARNING.format(count=hoisted))

    return top, result


def _valid_mid_conv_position(
    prev: ChatMessage | None, next_msg: ChatMessage | None
) -> bool:
    # Must immediately follow a user turn or an assistant turn ending in
    # server tool use. ChatMessageTool maps to user-role on the wire.
    if isinstance(prev, ChatMessageUser | ChatMessageTool):
        prev_ok = True
    elif isinstance(prev, ChatMessageAssistant):
        prev_ok = _ends_in_server_tool_use(prev)
    else:
        prev_ok = False
    # Must end the message array or immediately precede an assistant turn.
    next_ok = next_msg is None or isinstance(next_msg, ChatMessageAssistant)
    return prev_ok and next_ok


def _ends_in_server_tool_use(message: ChatMessageAssistant) -> bool:
    if isinstance(message.content, str) or not message.content:
        return False
    return isinstance(message.content[-1], ContentToolUse)


def _previous_assistant_message_id(input: list[ChatMessage]) -> str | None:
    """Return the upstream Anthropic message id of the most recent assistant.

    The id is tagged onto ChatMessageAssistant.metadata["message_id"] in
    `model_output_from_message` whenever the cache-diagnostics beta is on, so
    a subsequent generation can pass it as `diagnostics.previous_message_id`.
    Returns None if no prior assistant message carries an id.
    """
    for m in reversed(input):
        if isinstance(m, ChatMessageAssistant):
            mid = (m.metadata or {}).get("message_id")
            return mid if isinstance(mid, str) else None
    return None


def system_content_blocks(
    message: ChatMessageSystem,
    cache_ttl: Literal["5m", "1h"] | None,
) -> list[TextBlockParam]:
    r"""`message`'s content as text blocks.

    Unmarked requests keep the prior single flattened block. When a
    `cache_breakpoint` mark is present, blocks are split only at the marked
    boundaries — unmarked runs on either side stay joined with `"\n"`, same
    as the flattened representation.
    """
    if isinstance(message.content, str):
        return (
            [TextBlockParam(type="text", text=message.content)]
            if message.content
            else []
        )
    if not any(
        isinstance(block, ContentText) and _cache_breakpoint(block)
        for block in message.content
    ):
        text = message.text
        return [TextBlockParam(type="text", text=text)] if text else []

    blocks: list[TextBlockParam] = []
    run: list[str] = []
    for block in message.content:
        if not isinstance(block, ContentText):
            continue
        run.append(block.text)
        if _cache_breakpoint(block):
            text_block = TextBlockParam(type="text", text="\n".join(run))
            add_cache_control(text_block, cache_ttl)
            blocks.append(text_block)
            run = []
    if run:
        trailing_text = "\n".join(run)
        # the API rejects empty text content parts, so drop a fully-empty
        # trailing run rather than emit one
        if trailing_text:
            blocks.append(TextBlockParam(type="text", text=trailing_text))
    return blocks


async def message_param(
    message: ChatMessage, *, computer_toolset_call_ids: Collection[str] = frozenset()
) -> MessageParam:
    """Convert a chat message to an Anthropic message param.

    `computer_toolset_call_ids` holds the tool call ids that replay as computer
    toolset members (their `tool_use` and `tool_result` blocks carry
    `toolset_name`); it is empty whenever the toolset is not declared.
    """
    # if content is empty that is going to result in an error when we replay
    # this message to claude, so in that case insert a NO_CONTENT message
    if isinstance(message.content, list) and len(message.content) == 0:
        # only do this for non-assistant messages or assistant message with no
        # tool calls (asst. messages w/ tool calls are fine w/ no content)
        if (
            not isinstance(message, ChatMessageAssistant)
            or len(message.tool_calls or []) == 0
        ):
            message = message.model_copy()
            message.content = [ContentText(text=NO_CONTENT)]

    # system role: only reached on Claude 4.8+ where the leading-block
    # split keeps mid-conversation system messages inline. Earlier models
    # have all system messages hoisted to the top-level system field
    # before this function is called, so role=="system" is unreachable
    # there.
    if message.role == "system":
        assert isinstance(message, ChatMessageSystem)
        if isinstance(message.content, str):
            return SystemMessageParam(
                role="system", content=message.content or NO_CONTENT
            )
        text_blocks: list[TextBlockParam] = [
            TextBlockParam(type="text", text=block.text)
            for block in message.content
            if isinstance(block, ContentText) and block.text
        ]
        if not text_blocks:
            text_blocks = [TextBlockParam(type="text", text=NO_CONTENT)]
        return SystemMessageParam(role="system", content=text_blocks)

    # "tool" means serving a tool call result back to claude
    elif message.role == "tool":
        if message.error is not None:
            content: str | list[MessageBlockParam] = message.error.message
            # anthropic requires that content be populated when
            # is_error is true (throws bad_request_error when not)
            # so make sure this precondition is met
            if not content:
                content = message.text
            if not content:
                content = "error"
        elif isinstance(message.content, str):
            content = [TextBlockParam(type="text", text=message.content or NO_CONTENT)]
        else:
            content = [
                _strip_text_block_citations(item)
                for content in message.content
                for item in await message_block_params(content)
            ]

        tool_result = ToolResultBlockParam(
            tool_use_id=str(message.tool_call_id),
            type="tool_result",
            content=cast(list[TextBlockParam | ImageBlockParam], content),
            is_error=message.error is not None,
        )
        if message.tool_call_id in computer_toolset_call_ids:
            tool_result["toolset_name"] = COMPUTER_TOOLSET_NAME
        return UserMessageParam(role="user", content=[tool_result])

    # tool_calls means claude is attempting to call our tools
    elif message.role == "assistant":
        block_params = await assistant_message_block_params(
            message, computer_toolset_call_ids=computer_toolset_call_ids
        )

        return AssistantMessageParam(
            role="assistant",
            content=block_params,  # type: ignore[typeddict-item]
        )

    # normal text content
    elif isinstance(message.content, str):
        return UserMessageParam(role="user", content=message.content or NO_CONTENT)

    # mixed text/images
    else:
        return UserMessageParam(
            role="user",
            content=[
                item  # type: ignore[misc]
                for content in message.content
                for item in await message_block_params(content)
            ],
        )


def normalize_document_citations(messages: list[MessageParam]) -> None:
    documents = _citation_document_blocks(messages)
    if any("citations" in document for document in documents):
        for document in documents:
            document["citations"] = CitationsConfigParam(enabled=True)


def _citation_document_blocks(messages: list[MessageParam]) -> list[DocumentBlockParam]:
    documents: list[DocumentBlockParam] = []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            continue
        for block in content:
            if _is_citation_document_block(block):
                documents.append(block)
            elif _is_tool_result_block(block):
                tool_result_content = block.get("content")
                if tool_result_content is None or isinstance(tool_result_content, str):
                    continue
                documents.extend(
                    content_block
                    for content_block in tool_result_content
                    if _is_citation_document_block(content_block)
                )
    return documents


CitationCandidateBlock = (
    ContentBlock | ContentBlockParam | ToolReferenceBlockParam | BrowserStateBlockParam
)


def _is_citation_document_block(
    block: CitationCandidateBlock,
) -> TypeGuard[DocumentBlockParam]:
    return _is_document_block(block) and block["source"]["type"] != "content"


def _is_document_block(
    block: CitationCandidateBlock,
) -> TypeGuard[DocumentBlockParam]:
    return isinstance(block, dict) and block.get("type") == "document"


def _is_tool_result_block(
    block: CitationCandidateBlock,
) -> TypeGuard[ToolResultBlockParam]:
    return isinstance(block, dict) and block.get("type") == "tool_result"


MessageBlock = Union[
    TextBlock
    | BetaTextBlock
    | ThinkingBlock
    | BetaThinkingBlock
    | RedactedThinkingBlock
    | BetaRedactedThinkingBlock
    | ToolUseBlock
    | BetaToolUseBlock
    | ServerToolUseBlock
    | BetaCompactionBlock
    | BetaServerToolUseBlock
    | WebSearchToolResultBlock
    | BetaWebSearchToolResultBlock
    | BetaMCPToolUseBlock
    | BetaMCPToolResultBlock
    | BetaBashCodeExecutionToolResultBlock
    | BetaTextEditorCodeExecutionToolResultBlock
    | CodeExecutionToolResultBlock
    | BetaWebFetchToolResultBlock
    | BetaFallbackBlock
    | BetaAdvisorToolResultBlock
]

MessageBlockParam = Union[
    TextBlockParam
    | ThinkingBlockParam
    | RedactedThinkingBlockParam
    | DocumentBlockParam
    | ImageBlockParam
    | ToolUseBlockParam
    | ServerToolUseBlockParam
    | BetaCompactionBlockParam
    | BetaServerToolUseBlockParam
    | BetaBashCodeExecutionToolResultBlockParam
    | WebSearchToolResultBlockParam
    | BetaMCPToolUseBlockParam
    | BetaRequestMCPToolResultBlockParam
    | BetaTextEditorCodeExecutionToolResultBlockParam
    | CodeExecutionToolResultBlockParam
    | BetaWebFetchToolResultBlockParam
    | BetaFallbackBlockParam
    | BetaAdvisorToolResultBlockParam
]


def _strip_text_block_citations(block: MessageBlockParam) -> MessageBlockParam:
    """Strip citations from TextBlockParam.

    Citations are not allowed inside tool result blocks — they are only
    valid on top-level text blocks in the message content.
    """
    if isinstance(block, dict) and block.get("type") == "text" and "citations" in block:
        block = cast(TextBlockParam | DocumentBlockParam, block.copy())
        del block["citations"]
    return block


async def assistant_message_blocks(
    message: ChatMessageAssistant, *, beta: bool = False
) -> list[MessageBlock]:
    blocks: list[MessageBlock] = []
    block_params = await assistant_message_block_params(message)
    for block_param in block_params:
        if block_param["type"] == "text":
            text_cls = BetaTextBlock if beta else TextBlock
            blocks.append(text_cls.model_validate(block_param))
        elif block_param["type"] == "thinking":
            thinking_cls = BetaThinkingBlock if beta else ThinkingBlock
            blocks.append(thinking_cls.model_validate(block_param))
        elif block_param["type"] == "redacted_thinking":
            redacted_cls = BetaRedactedThinkingBlock if beta else RedactedThinkingBlock
            blocks.append(redacted_cls.model_validate(block_param))
        elif block_param["type"] == "tool_use":
            if beta:
                blocks.append(
                    BetaToolUseBlock(
                        id=block_param["id"],
                        input=block_param["input"],
                        name=block_param["name"],
                        type=block_param["type"],
                    )
                )
            else:
                blocks.append(ToolUseBlock.model_validate(block_param))
        elif block_param["type"] == "server_tool_use":
            # preserve the caller link (e.g. web search w/ dynamic filtering is
            # called from a code execution block) -- synthesize 'direct' only
            # when the param doesn't carry a caller
            blocks.append(
                BetaServerToolUseBlock.model_validate(
                    {"caller": {"type": "direct"}, **block_param}
                )
            )

        elif block_param["type"] == "web_search_tool_result":
            web_search_cls = (
                BetaWebSearchToolResultBlock if beta else WebSearchToolResultBlock
            )
            blocks.append(web_search_cls.model_validate(block_param))
        elif block_param["type"] == "bash_code_execution_tool_result":
            blocks.append(
                BetaBashCodeExecutionToolResultBlock.model_validate(block_param)
            )
        elif block_param["type"] == "text_editor_code_execution_tool_result":
            blocks.append(
                BetaTextEditorCodeExecutionToolResultBlock.model_validate(block_param)
            )
        elif block_param["type"] == "code_execution_tool_result":
            blocks.append(CodeExecutionToolResultBlock.model_validate(block_param))
        elif block_param["type"] == "mcp_tool_use":
            blocks.append(BetaMCPToolUseBlock.model_validate(block_param))
        elif block_param["type"] == "mcp_tool_result":
            blocks.append(BetaMCPToolResultBlock.model_validate(block_param))
        elif block_param["type"] == "web_fetch_tool_result":
            blocks.append(BetaWebFetchToolResultBlock.model_validate(block_param))
        elif block_param["type"] == "compaction":
            blocks.append(BetaCompactionBlock.model_validate(block_param))
        elif block_param["type"] == "advisor_tool_result":
            blocks.append(BetaAdvisorToolResultBlock.model_validate(block_param))
        elif block_param["type"] == "fallback":
            # BetaFallbackBlock requires a server-side refusal `trigger` (added in
            # anthropic 0.110.0); inspect only round-trips `from`/`to`, so
            # synthesize one when the param doesn't carry it -- mirroring the
            # server_tool_use "synthesize a default caller" pattern above.
            blocks.append(
                BetaFallbackBlock.model_validate(
                    {"trigger": {"type": "refusal"}, **block_param}
                )
            )
        else:
            logger.warning(
                f"Unexpecxted assistant message block type: {block_param['type']}"
            )

    return blocks


async def assistant_message_block_params(
    message: ChatMessageAssistant,
    *,
    computer_toolset_call_ids: Collection[str] = frozenset(),
) -> list[MessageBlockParam]:
    block_params: list[MessageBlockParam] = []
    derive_anthropic_recorded_functions(message)

    # build block params per content item ("segments") so that client tool
    # calls can be spliced back at their original interleaved positions below.
    segments: list[list[MessageBlockParam]] = []
    pending_span_params: list[MessageBlockParam] = []
    if isinstance(message.content, str):
        segments.append(
            [TextBlockParam(type="text", text=message.content or NO_CONTENT)]
        )
    else:
        # server tool spans recorded for this message at generate time. server
        # tool blocks are opaque server artifacts (encrypted content, caller
        # links, nesting) so they are replayed verbatim as a unit, while the
        # editable content (text, reasoning, client tool calls) is still
        # rendered from the content list so that scaffold edits surface.
        record = (
            assistant_internal().server_tool_spans.get(message.id)
            if message.id is not None
            else None
        )
        emitted: set[int] = set()
        for content in message.content:
            segment: list[MessageBlockParam] = []
            span = _server_tool_span_for_content(content, record)
            if span is not None:
                # emit the whole span verbatim at the position of its first
                # content item (subsequent items of the same span emit nothing)
                if id(span) not in emitted:
                    emitted.add(id(span))
                    segment.extend(_span_block_params(span, message))
            else:
                segment.extend(await message_block_params(content))
            segments.append(segment)
        # a span whose results never arrived (the turn ended first, e.g. a
        # client tool call cut in) has no content item to anchor it, so the
        # loop above never emits it. it must still be replayed: the API
        # resumes the pending work and requires its use block (plus the
        # `container` request param) to do so. only spans that never produced
        # content qualify -- a span whose content items were removed by a
        # scaffold edit was deleted deliberately and stays dropped. with no
        # anchor, the span lands after the content-derived blocks rather than
        # at its original wire position (which is not recorded).
        for span in record or []:
            if not span.content_ids and id(span) not in emitted:
                emitted.add(id(span))
                pending_span_params.extend(_span_block_params(span, message))

    # splice client tool_use blocks back at their recorded interleaved
    # positions. a call recorded at position p (p content items preceded it in
    # the original wire order) is emitted right after the first p content items,
    # so a `[thinking, tool_use, thinking, tool_use]` turn round-trips with its
    # thinking blocks still separated -- front-loading them (the result of
    # appending all tool_use blocks last) is rejected on replay with "thinking
    # ... blocks in the latest assistant message cannot be modified". Calls with
    # no recorded position (str content, an older log, or another system's
    # message) default to last, preserving the historical append-last behavior.
    content_len = len(segments)
    # Positions are recorded against a single message's content list. A
    # collapsed message (combine_messages concatenates content and tool_calls,
    # stamping metadata["combined_from"]) invalidates those offsets -- a
    # position from the second message would splice into the first message's
    # items -- so collapsed messages use the historical append-last placement.
    combined = bool(message.metadata and "combined_from" in message.metadata)
    tools_by_position: dict[int, list[MessageBlockParam]] = {}
    for tool_call in message.tool_calls or []:
        position = (
            assistant_internal().client_tool_call_positions.get(
                tool_call.id, content_len
            )
            if not combined and _has_recorded_state(tool_call)
            else content_len
        )
        position = min(max(position, 0), content_len)
        if tool_call.id in computer_toolset_call_ids:
            tool_use = computer_toolset_tool_use_param(tool_call)
        else:
            internal_name = _internal_name_from_tool_call(tool_call)
            tool_use = ToolUseBlockParam(
                type="tool_use",
                id=tool_call.id,
                name=internal_name or tool_call.function,
                input=tool_call.arguments,
            )
        tools_by_position.setdefault(position, []).append(tool_use)
    for position, segment in enumerate(segments):
        block_params.extend(tools_by_position.get(position, []))
        block_params.extend(segment)
    block_params.extend(pending_span_params)
    block_params.extend(tools_by_position.get(content_len, []))

    # move the first instance of thinking to the front (we only need to do this
    # for claude 3 models as we enable interleaved thinking for claude 4)
    if message.model and message.model.startswith("claude-3"):
        for i, c in enumerate(block_params):
            if c["type"] in ["thinking", "redacted_thinking"] and i > 0:
                block_params.pop(i)
                block_params.insert(0, c)
                break

    # filter out empty text content (sometimes claude passes empty text
    # context back with tool calls but won't let us play them back)
    block_params = [
        c for c in block_params if not c["type"] == "text" or len(c["text"]) > 0
    ]

    # Ensure thinking blocks are not the final block in the message.
    # The API rejects messages where the last block is thinking/redacted_thinking.
    # This can happen when the model uses its entire output budget on thinking and
    # produces no text or tool calls, or when a client tool call is spliced earlier
    # in the turn (above) and leaves an interleaved thinking block as the last one.
    if block_params and block_params[-1].get("type") in (
        "thinking",
        "redacted_thinking",
    ):
        block_params.append(TextBlockParam(type="text", text=NO_CONTENT))

    return block_params


# server tool block params recorded for verbatim replay (use blocks and
# result blocks for web_search, web_fetch, and code_execution server tools)
_ServerToolSpanBlockParam = Union[
    ServerToolUseBlockParam
    | BetaServerToolUseBlockParam
    | WebSearchToolResultBlockParam
    | BetaWebFetchToolResultBlockParam
    | BetaBashCodeExecutionToolResultBlockParam
    | BetaTextEditorCodeExecutionToolResultBlockParam
    | CodeExecutionToolResultBlockParam
]


@dataclass
class _ServerToolSpan:
    """A group of server tool blocks recorded in original wire order.

    A span is one top-level server tool call group: it opens with a
    `server_tool_use` block and closes once results have arrived for it and
    for any nested tool uses it issued (e.g. web searches called from a code
    execution block when web search dynamic filtering is enabled). The API
    requires that this structure -- block order, use/result nesting, and
    `caller` source links -- be replayed exactly, so spans are recorded
    verbatim and re-emitted as a unit.
    """

    blocks: list[_ServerToolSpanBlockParam] = field(default_factory=list)
    """Block params in original wire order (callers intact)."""

    content_ids: list[str] = field(default_factory=list)
    """Ids of the ContentToolUse items produced by this span (content order)."""

    open_use_ids: set[str] = field(default_factory=set)
    """Tool use ids awaiting results.

    Used while recording to detect span completion; non-empty on a taken
    span means the turn ended with the work still pending, which is what
    obligates the follow-up request to name the container (see
    `_pending_container_for_input`). Ids stay set even after a later turn's
    result arrives (see `add_prior_turn_result`)."""


class _ServerToolSpanRecorder:
    """Records server tool spans during assistant content parsing.

    A span can remain open across a pause_turn continuation (its use block
    arrives in the head message and its result in the tail), so a single
    recorder is threaded through continuation requests just like
    `pending_tool_uses`.
    """

    def __init__(self) -> None:
        self._spans: list[_ServerToolSpan] = []
        self._open: _ServerToolSpan | None = None

    def add_use(self, block: ServerToolUseBlock | BetaServerToolUseBlock) -> None:
        span = self._open_span()
        span.blocks.append(
            cast(_ServerToolSpanBlockParam, block.model_dump(exclude_none=True))
        )
        span.open_use_ids.add(block.id)

    def add_result(
        self,
        use: ServerToolUseBlock | BetaServerToolUseBlock,
        result: _ServerToolSpanBlockParam,
        content_id: str,
    ) -> None:
        span = self._open_span()
        # defensively ensure the use block is present (results normally arrive
        # within the span that their use block opened)
        if use.id not in span.open_use_ids:
            span.blocks.append(
                cast(_ServerToolSpanBlockParam, use.model_dump(exclude_none=True))
            )
        else:
            span.open_use_ids.discard(use.id)
        span.blocks.append(result)
        span.content_ids.append(content_id)
        # close the span once all of its tool uses have results
        if not span.open_use_ids:
            self._spans.append(span)
            self._open = None

    def add_prior_turn_result(
        self, result: _ServerToolSpanBlockParam, content_id: str
    ) -> None:
        """Record a result whose use block was recorded in a prior turn.

        A turn can end while a server tool call is still running (e.g. a
        client tool call cut it short); the result then arrives in a later
        response. The use block replays with its own (prior) message, so
        only the result is recorded here.

        The prior message's span deliberately stays open (its use id remains
        in `open_use_ids`): whether the work is pending depends on the input
        being replayed, not on this sample-global record. If a scaffold later
        truncates history back to the prior message, the work is pending
        again from the API's perspective and the container must be re-sent;
        when this result's message follows the prior one in the input, the
        prior message is no longer the last assistant message, so
        `_pending_container_for_input` sends no container.
        """
        span = self._open_span()
        span.blocks.append(result)
        span.content_ids.append(content_id)
        if not span.open_use_ids:
            self._spans.append(span)
            self._open = None

    def take_spans(self, include_open: bool) -> list[_ServerToolSpan]:
        """Take all completed spans (and optionally any still-open span)."""
        spans = self._spans
        self._spans = []
        if include_open and self._open is not None:
            spans.append(self._open)
            self._open = None
        return spans

    def _open_span(self) -> _ServerToolSpan:
        if self._open is None:
            self._open = _ServerToolSpan()
        return self._open


@dataclass
class _AssistantInternal:
    thinking_blocks: dict[str, ThinkingBlockParam | RedactedThinkingBlockParam] = field(
        default_factory=dict
    )
    tool_call_internal_names: dict[str, str | None] = field(default_factory=dict)
    client_tool_call_positions: dict[str, int] = field(default_factory=dict)
    """Client tool call position within its assistant message content, keyed by
    tool use id.

    The value is the number of content items (text/reasoning/server tool
    results) that preceded the tool use in the original wire order. Recorded at
    parse time and used by `assistant_message_block_params` to splice client
    tool_use blocks back at their interleaved positions rather than appending
    them last. Front-loading thinking blocks (the result of appending tool uses
    last) is rejected on replay by the API with "thinking ... blocks in the
    latest assistant message cannot be modified" (Claude 4+ interleaves thinking
    with client tool calls in a single turn). Keyed by tool use id (like
    `tool_call_internal_names`) so it survives the agent bridge and log
    round-trip."""
    client_tool_call_functions: dict[str, str] = field(default_factory=dict)
    """The function each tool use id's internal name and position were recorded
    for, keyed by tool use id.

    A call to another function under the id (a filter changed the function
    and kept the id) replays without them (`_has_recorded_state`). An id
    restored from a checkpoint written before this was recorded has none until
    it is derived from the message holding its call
    (`derive_anthropic_recorded_functions`)."""
    server_mcp_tool_uses: dict[
        str, tuple[BetaMCPToolUseBlockParam, BetaRequestMCPToolResultBlockParam]
    ] = field(default_factory=dict)
    server_tool_spans: dict[str, list[_ServerToolSpan]] = field(default_factory=dict)
    """Server tool spans keyed by assistant message id."""
    server_tool_span_index: dict[str, _ServerToolSpan] = field(default_factory=dict)
    """Server tool spans keyed by member tool use id (for replay of messages
    whose id was rewritten, e.g. by the agent bridge -- server tool use ids
    survive the bridge whereas message ids do not)."""
    cache_ttl: dict[str, _SampleCacheTtlState] = field(default_factory=dict)
    """Prompt-cache TTL escalation state for "auto" mode, keyed by service model
    name (two Anthropic models in one sample track their own caches).

    Lives here because this struct is bound per sample, so the state's lifetime
    is the sample's -- no registry, prune or cap needed. Deliberately absent
    from `dump_anthropic_assistant_internal`: `time.monotonic()` is
    process-local and meaningless once restored elsewhere."""
    containers: dict[str, str] = field(default_factory=dict)
    """Code execution container ids keyed by assistant message id.

    Replayed as the `container` request param when a turn left code
    execution pending (see `_pending_container_for_input`).

    Unlike `server_tool_span_index`, there is no content-keyed fallback: a
    pending span has produced no content. An edit of the message, which gets
    an id of its own, is recorded here by `copy_server_tool_state`."""


def assistant_internal() -> _AssistantInternal:
    return _anthropic_assistant_internal.get()


def init_sample_anthropic_assistant_internal(value: JsonValue | None = None) -> None:
    """Initialize (``value is None``) or restore the sample's assistant internal.

    Restore (``value`` from a prior :func:`dump_anthropic_assistant_internal`)
    mutates the current instance in place rather than rebinding the context
    var, so the restored state is visible outside the restoring task — see
    ``inspect_ai.model._assistant_internal``.
    """
    if value is None:
        _anthropic_assistant_internal.set(_AssistantInternal())
        return
    assert isinstance(value, dict)
    internal = assistant_internal()
    internal.thinking_blocks.update(
        cast("dict[str, Any]", value.get("thinking_blocks", {}))
    )
    internal.tool_call_internal_names.update(
        cast("dict[str, str | None]", value.get("tool_call_internal_names", {}))
    )
    internal.client_tool_call_positions.update(
        cast("dict[str, int]", value.get("client_tool_call_positions", {}))
    )
    internal.client_tool_call_functions.update(
        cast("dict[str, str]", value.get("client_tool_call_functions", {}))
    )
    internal.server_mcp_tool_uses.update(
        {
            tool_use_id: (use, result)
            for tool_use_id, (use, result) in cast(
                "dict[str, Any]", value.get("server_mcp_tool_uses", {})
            ).items()
        }
    )
    # Spans were dumped as an identity-deduped table with the two maps
    # holding indices into it; rebuilding from the table restores the
    # object sharing between (and within) the maps.
    spans = [
        _ServerToolSpan(
            blocks=cast("list[_ServerToolSpanBlockParam]", span["blocks"]),
            content_ids=cast("list[str]", span["content_ids"]),
            open_use_ids=set(cast("list[str]", span["open_use_ids"])),
        )
        for span in cast("list[dict[str, Any]]", value.get("spans", []))
    ]
    internal.server_tool_spans.update(
        {
            message_id: [spans[index] for index in indexes]
            for message_id, indexes in cast(
                "dict[str, list[int]]", value.get("server_tool_spans", {})
            ).items()
        }
    )
    internal.server_tool_span_index.update(
        {
            content_id: spans[index]
            for content_id, index in cast(
                "dict[str, int]", value.get("server_tool_span_index", {})
            ).items()
        }
    )
    internal.containers.update(cast("dict[str, str]", value.get("containers", {})))


def dump_anthropic_assistant_internal() -> JsonValue | None:
    """Dump the sample's assistant internal as a JSON value (``None`` if empty).

    Block params are the SDK's ``TypedDict`` request params — plain dicts
    at runtime, so they serialize as-is and restore via cast with no
    validation (corrupt data surfaces at request time, as it would have
    in-memory). ``_ServerToolSpan`` objects are shared between
    ``server_tool_spans`` and ``server_tool_span_index`` (and the index can
    hold spans absent from the message map), so spans are dumped once into
    a table and the maps reference table indices.
    """
    internal = assistant_internal()
    span_table: list[_ServerToolSpan] = []
    span_indexes: dict[int, int] = {}
    for span in (
        *(s for spans in internal.server_tool_spans.values() for s in spans),
        *internal.server_tool_span_index.values(),
    ):
        if id(span) not in span_indexes:
            span_indexes[id(span)] = len(span_table)
            span_table.append(span)

    if not (
        internal.thinking_blocks
        or internal.tool_call_internal_names
        or internal.client_tool_call_positions
        or internal.client_tool_call_functions
        or internal.server_mcp_tool_uses
        or span_table
        or internal.containers
    ):
        return None
    return cast(
        JsonValue,
        {
            "thinking_blocks": dict(internal.thinking_blocks),
            "tool_call_internal_names": dict(internal.tool_call_internal_names),
            "client_tool_call_positions": dict(internal.client_tool_call_positions),
            "client_tool_call_functions": dict(internal.client_tool_call_functions),
            "server_mcp_tool_uses": {
                tool_use_id: list(use_result)
                for tool_use_id, use_result in internal.server_mcp_tool_uses.items()
            },
            "spans": [
                {
                    "blocks": span.blocks,
                    "content_ids": span.content_ids,
                    "open_use_ids": sorted(span.open_use_ids),
                }
                for span in span_table
            ],
            "server_tool_spans": {
                message_id: [span_indexes[id(span)] for span in spans]
                for message_id, spans in internal.server_tool_spans.items()
            },
            "server_tool_span_index": {
                content_id: span_indexes[id(span)]
                for content_id, span in internal.server_tool_span_index.items()
            },
            "containers": dict(internal.containers),
        },
    )


def derive_anthropic_recorded_functions(message: ChatMessageAssistant) -> None:
    """Record the function of the message's calls whose name and position have none.

    A checkpoint written before functions were recorded restores a tool use
    id's internal name and position without one. They are the call's under
    the id in the first message to hold it: an output as generated,
    before a filter can change its calls (`derive_recorded_functions`), or the
    earliest message of a request (`assistant_message_block_params`). An id
    several of the message's calls to different functions share has no
    derivable function, so its name and position are dropped.
    """
    internal = assistant_internal()
    if not (internal.tool_call_internal_names or internal.client_tool_call_positions):
        return
    derived: dict[str, str | None] = {}
    for call in message.tool_calls or []:
        if call.id in internal.client_tool_call_functions or (
            call.id not in internal.tool_call_internal_names
            and call.id not in internal.client_tool_call_positions
        ):
            continue
        if derived.setdefault(call.id, call.function) != call.function:
            derived[call.id] = None
    for call_id, function in derived.items():
        if function is None:
            forget_anthropic_tool_call(call_id)
        else:
            internal.client_tool_call_functions[call_id] = function


def forget_anthropic_tool_call(call_id: str) -> None:
    """Drop the call's internal name and position, so the call replays from itself."""
    assistant_internal().tool_call_internal_names.pop(call_id, None)
    assistant_internal().client_tool_call_positions.pop(call_id, None)
    assistant_internal().client_tool_call_functions.pop(call_id, None)


_anthropic_assistant_internal: ContextVar[_AssistantInternal] = ContextVar(
    "anthropic_assistant_internal", default=_AssistantInternal()
)


def record_server_tool_spans(message_id: str, spans: list[_ServerToolSpan]) -> None:
    """Record server tool spans for an assistant message (verbatim replay)."""
    internal = assistant_internal()
    internal.server_tool_spans[message_id] = (
        internal.server_tool_spans.get(message_id, []) + spans
    )
    for span in spans:
        for content_id in span.content_ids:
            internal.server_tool_span_index[content_id] = span


def index_server_tool_spans(spans: list[_ServerToolSpan]) -> None:
    """Register spans in the tool use id index only (no message id record).

    Used when re-parsing conversation history (e.g. via the agent bridge):
    only fills gaps so that spans recorded at generate time -- which have
    full fidelity -- are never overwritten.
    """
    internal = assistant_internal()
    for span in spans:
        if not any(
            content_id in internal.server_tool_span_index
            for content_id in span.content_ids
        ):
            for content_id in span.content_ids:
                internal.server_tool_span_index[content_id] = span


def merge_server_tool_spans(head_id: str | None, tail_id: str | None) -> None:
    """Re-key the head message's spans and container under the tail message id.

    Continuations merge head message content into the tail message, so spans
    (and the container id) recorded under the head message id belong to the
    tail message.
    """
    if head_id is None or tail_id is None or head_id == tail_id:
        return
    internal = assistant_internal()
    head_spans = internal.server_tool_spans.pop(head_id, [])
    if head_spans:
        internal.server_tool_spans[tail_id] = (
            head_spans + internal.server_tool_spans.get(tail_id, [])
        )
    head_container = internal.containers.pop(head_id, None)
    if head_container is not None:
        # the tail response's own container (the same container, re-reported)
        # wins if present
        internal.containers.setdefault(tail_id, head_container)


def copy_server_tool_state(source_id: str, edited_id: str) -> None:
    """Record the spans and container of message `source_id` under its edit too.

    An edit of a turn (approved arguments, a scaffold's changed copy) is still
    the turn that left work pending, so it replays that work; `source_id` keeps
    its own record.
    """
    internal = assistant_internal()
    spans = internal.server_tool_spans.get(source_id)
    if spans:
        internal.server_tool_spans.setdefault(edited_id, list(spans))
    container = internal.containers.get(source_id)
    if container is not None:
        internal.containers.setdefault(edited_id, container)


def _prior_turn_server_tool_use(tool_use_id: str) -> BetaServerToolUseBlock | None:
    """Server tool use block recorded in a prior turn's span (if any).

    A turn can end while a server tool call is still running (e.g. a client
    tool call cut it short); the result then arrives in a later response
    with no use block of its own. The use block lives in the prior
    assistant message's recorded span.
    """
    internal = assistant_internal()
    for spans in internal.server_tool_spans.values():
        for span in spans:
            if tool_use_id not in span.open_use_ids:
                continue
            for block in span.blocks:
                block_dict = cast("dict[str, Any]", block)
                if (
                    block_dict.get("type") == "server_tool_use"
                    and block_dict.get("id") == tool_use_id
                ):
                    return BetaServerToolUseBlock.model_validate(
                        {"caller": {"type": "direct"}, **block_dict}
                    )
    return None


def _pending_container_for_input(input: list[ChatMessage]) -> str | None:
    """Container id to resume when the last assistant turn left work pending.

    A turn that mixes code-execution-backed server tool use (including web
    search with dynamic filtering) with a client tool call ends with
    stop_reason "tool_use" while the container work is still running. The
    follow-up request must name the container or the API rejects it with
    "container_id is required when there are pending tool uses generated by
    code execution with tools."

    Only pending work triggers this -- a container from fully-completed work
    is not replayed, since unconditionally reusing containers across turns
    would change behavior (state carry-over) and risk naming an expired
    container.
    """
    last_assistant = next(
        (m for m in reversed(input) if isinstance(m, ChatMessageAssistant)), None
    )
    if last_assistant is None or last_assistant.id is None:
        return None
    container = assistant_internal().containers.get(last_assistant.id)
    if container is None or not has_pending_server_work(last_assistant.id):
        return None
    return container


def has_pending_server_work(message_id: str) -> bool:
    """Whether message `message_id` ended its turn with server tool work still running.

    That work is replayed from the spans recorded under the message id (and
    resumed in the container recorded under it): a span with no results yet
    has no content item to be found by.
    """
    spans = assistant_internal().server_tool_spans.get(message_id, [])
    return any(span.open_use_ids for span in spans)


def _server_tool_span_for_content(
    content: Content, record: list[_ServerToolSpan] | None
) -> _ServerToolSpan | None:
    """Resolve the recorded server tool span for a content item (if any)."""
    if not isinstance(content, ContentToolUse) or content.tool_type == "mcp_call":
        return None
    # match within the message's own record
    if record is not None:
        for span in record:
            if content.id in span.content_ids:
                return span
    # fall back to the sample-wide index (handles message ids rewritten by
    # the agent bridge -- server tool use ids survive the bridge)
    return assistant_internal().server_tool_span_index.get(content.id)


def _span_block_params(
    span: _ServerToolSpan, message: ChatMessageAssistant
) -> list[MessageBlockParam]:
    """Block params for a span (with compaction result-clearing applied)."""
    # determine which of the span's results were cleared during compaction
    cleared_ids = (
        {
            c.id
            for c in message.content
            if isinstance(c, ContentToolUse)
            and c.id in span.content_ids
            and is_result_cleared(c)
        }
        if isinstance(message.content, list)
        else set()
    )
    if not cleared_ids:
        return cast(list[MessageBlockParam], list(span.blocks))

    # deep copy so the recorded blocks are never mutated
    blocks = deepcopy(list(span.blocks))
    for i, block in enumerate(blocks):
        if cast(dict[str, Any], block).get("tool_use_id") in cleared_ids:
            blocks[i] = _cleared_result_block_param(block)
    return cast(list[MessageBlockParam], blocks)


def _cleared_result_block_param(
    block_param: _ServerToolSpanBlockParam,
) -> _ServerToolSpanBlockParam:
    """Copy of a server tool result block param with its result content removed."""
    block = cast(dict[str, Any], block_param)
    cleared: dict[str, Any]
    match block.get("type"):
        case "web_search_tool_result":
            cleared = {
                **block,
                "content": {
                    "type": "web_search_tool_result_error",
                    "error_code": "unavailable",
                },
            }
        case "web_fetch_tool_result":
            original_content = block.get("content", {})
            url = (
                str(original_content.get("url", ""))
                if isinstance(original_content, dict)
                else ""
            )
            cleared = {
                **block,
                "content": {
                    "type": "web_fetch_result",
                    "url": url,
                    "content": {
                        "type": "document",
                        "source": {
                            "type": "text",
                            "media_type": "text/plain",
                            "data": TOOL_RESULT_REMOVED,
                        },
                    },
                },
            }
        case "bash_code_execution_tool_result":
            cleared = {
                **block,
                "content": {
                    "type": "bash_code_execution_result",
                    "return_code": 0,
                    "stdout": TOOL_RESULT_REMOVED,
                    "stderr": "",
                    "content": [],
                },
            }
        case "text_editor_code_execution_tool_result":
            # use a view result with placeholder for text editor
            cleared = {
                **block,
                "content": {
                    "type": "text_editor_code_execution_view_result",
                    "content": TOOL_RESULT_REMOVED,
                    "file_type": "text",
                },
            }
        case "code_execution_tool_result":
            cleared = {
                **block,
                "content": {
                    "type": "code_execution_result",
                    "return_code": 0,
                    "stdout": TOOL_RESULT_REMOVED,
                    "stderr": "",
                    "content": [],
                },
            }
        case _:
            # not a result block (e.g. server_tool_use) -- leave as-is
            cleared = block
    return cast(_ServerToolSpanBlockParam, cleared)


async def model_output_from_message(
    client: AsyncAnthropic | AsyncAnthropicBedrock | AsyncAnthropicVertex | None,
    model: str | None,
    message: Message,
    tools: list[ToolInfo],
    pending_tool_uses: dict[str, ServerToolUseBlock | BetaServerToolUseBlock]
    | None = None,
    pending_mcp_tool_uses: dict[str, BetaMCPToolUseBlock] | None = None,
    cache_diagnostics: bool = False,
    span_recorder: _ServerToolSpanRecorder | None = None,
) -> tuple[ModelOutput, bool]:
    # record server tool spans for verbatim replay on subsequent turns
    if span_recorder is None:
        span_recorder = _ServerToolSpanRecorder()

    # extract content and tool calls
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        message.content,
        tools,
        pending_tool_uses=pending_tool_uses,
        pending_mcp_tool_uses=pending_mcp_tool_uses,
        span_recorder=span_recorder,
    )

    # reasoning tokens: prefer the count the API reports. Falling back to
    # counting the thinking text costs an extra count_tokens round trip per
    # thinking block, and undercounts -- it prices the summary rather than the
    # reasoning it stands in for. (Skip empty thinking text: omitted summaries
    # come back as "" and count_tokens rejects empty content with a 400.)
    reported_details = message.usage.output_tokens_details
    if reported_details is not None:
        reasoning_tokens = reported_details.thinking_tokens
    else:
        reasoning_tokens = 0
        if client and model:
            for content_block in message.content:
                if isinstance(content_block, ThinkingBlock) and content_block.thinking:
                    reasoning_tokens += await count_tokens(
                        client, model, content_block.thinking
                    )

    # cache-diagnostics: tag the assistant message with the upstream id so a
    # subsequent turn can pass it as `diagnostics.previous_message_id`.
    # The `diagnostics` response field itself is captured below onto the
    # ModelOutput metadata, not the assistant message. Only when the beta
    # is on.
    asst_metadata: dict[str, Any] = {}
    if cache_diagnostics:
        msg_id = getattr(message, "id", None)
        if msg_id:
            asst_metadata["message_id"] = msg_id

    # computer toolset members in one response form a batch that stops at
    # the first failure (Anthropic's batch contract); tell execute_tools
    fail_fast_tools = _computer_toolset_fail_fast_tools(message, tool_calls)
    if fail_fast_tools:
        asst_metadata[TOOL_CALLS_FAIL_FAST] = fail_fast_tools

    accounting = _message_accounting(message, model, reasoning_tokens)

    # resolve choice
    stop_reason, pause_turn = message_stop_reason(message)
    choice = ChatCompletionChoice(
        message=ChatMessageAssistant(
            content=content,
            tool_calls=tool_calls,
            model=accounting.serving_model,
            source="generate",
            metadata=asst_metadata or None,
        ),
        stop_reason=stop_reason,
        stop_details=collect_stop_details(
            "anthropic", logger, lambda: message_stop_details(message)
        ),
    )

    # record server tool spans under the assistant message id for verbatim
    # replay on subsequent turns. when pause_turn, an in-flight span may still
    # be open (its result arrives in the continuation) -- leave it in the
    # recorder so it completes during the continuation parse.
    spans = span_recorder.take_spans(include_open=not pause_turn)
    if spans and choice.message.id is not None:
        record_server_tool_spans(choice.message.id, spans)

    # record the code execution container id so a follow-up request can name
    # it when this turn left container work pending
    if message.container is not None and choice.message.id is not None:
        assistant_internal().containers[choice.message.id] = message.container.id

    # Capture any undeclared fields on the Message (SDK uses extra="allow")
    # so callers can read response fields we don't model explicitly.
    extra_body = getattr(message, "model_extra", None) or {}
    metadata: dict[str, Any] | None = (
        {"extra_body": dict(extra_body)} if extra_body else None
    )

    # thinking block binding (Fable 5.1, Mythos 5.2, Opus/Sonnet/Haiku 5.5): with the
    # thinking-binding beta, replayed thinking blocks the server dropped (e.g.
    # after a history edit) are reported via input_transformations. Warn so callers know
    # reasoning context was lost; the raw entries (including the message path
    # of each dropped block) are captured under metadata["extra_body"] above.
    for transformation in extra_body.get("input_transformations") or []:
        if (
            isinstance(transformation, dict)
            and transformation.get("type") == "thinking_dropped"
        ):
            warn_once(
                logger,
                _THINKING_DROPPED_WARNING.format(
                    model=message.model,
                    reason=transformation.get("reason", "unspecified"),
                ),
            )

    # Cache diagnostics: surface the `diagnostics` response field as a
    # top-level metadata key (in addition to its automatic capture under
    # extra_body), and emit a one-time warning when a cache miss is named.
    # Routed through ModelOutput.metadata rather than the assistant message
    # because diagnostics is per-response, not part of the next-turn input.
    if cache_diagnostics:
        diagnostics = getattr(message, "diagnostics", None)
        if diagnostics is not None:
            diag_dict = (
                diagnostics.model_dump()
                if hasattr(diagnostics, "model_dump")
                else dict(diagnostics)
            )
            metadata = (metadata or {}) | {"diagnostics": diag_dict}
            reason = diag_dict.get("cache_miss_reason")
            reason_type = reason.get("type") if isinstance(reason, dict) else None
            if reason_type:
                warn_once(logger, _CACHE_MISS_WARNING.format(reason=reason_type))

    return (
        ModelOutput(
            model=accounting.serving_model,
            choices=[choice],
            usage=accounting.usage,
            input_context_tokens=accounting.input_context_tokens,
            fallback=accounting.fallback,
            metadata=metadata,
            response_id=message.id,
        ),
        pause_turn,
    )


def _message_handoffs(message: Message) -> tuple[list[dict[str, Any]], str]:
    """A message's refusal-fallback handoffs, in content order, and the model serving it."""
    # server-side refusal fallback: collect handoffs (in content order) so we
    # can surface the serving model and a structured metadata entry. on a
    # streaming mid-output decline `message.model` names the *requested* model,
    # so the serving model is the final handoff's `to` model.
    fallback_handoffs: list[dict[str, Any]] = [
        {"from": from_model, "to": to_model}
        for block in message.content
        if getattr(block, "type", None) == "fallback"
        for from_model, to_model in [_fallback_block_models(block)]
    ]
    serving_model = (
        fallback_handoffs[-1]["to"] or message.model
        if fallback_handoffs
        else message.model
    )
    return fallback_handoffs, serving_model


def _is_fallback_iterations(iterations: Any) -> bool:
    """Whether `usage.iterations` holds a server-side fallback's per-attempt usage."""
    return isinstance(iterations, list) and any(
        isinstance(it, dict) and it.get("type") == "fallback_message"
        for it in iterations
    )


class _MessageAccounting(NamedTuple):
    serving_model: str
    usage: ModelUsage
    input_context_tokens: int | None
    fallback: ModelFallback | None


def _message_accounting(
    message: Message, model: str | None, reasoning_tokens: int
) -> _MessageAccounting:
    """The serving model, usage, input context size and refusal fallback a message reports.

    Args:
        message: The message, complete or as far as a stream delivered it.
        model: The requested model.
        reasoning_tokens: Reasoning tokens of the message's output.
    """
    fallback_handoffs, serving_model = _message_handoffs(message)

    usage = message.usage.model_dump()
    input_tokens_cache_write = usage.get("cache_creation_input_tokens", None)
    input_tokens_cache_read = usage.get("cache_read_input_tokens", None)

    # When compaction occurs, the top-level usage excludes compaction iteration
    # tokens, so we aggregate the per-iteration usage for accuracy. Server-side
    # fallback also populates `iterations` (a `fallback_message` entry for the
    # serving attempt plus a `message` entry per declined attempt), but there
    # the top-level usage already describes the serving (billed) attempt and an
    # unbilled refused attempt must NOT be summed in — so detect fallback by
    # the `fallback_message` marker and use the top-level usage as-is.
    iterations = usage.get("iterations", None)
    is_fallback_iterations = _is_fallback_iterations(iterations)
    input_context_tokens: int | None = None
    if (
        isinstance(iterations, list)
        and len(iterations) > 0
        and not is_fallback_iterations
    ):
        # Aggregate tokens from all iterations
        input_tokens = sum(
            it.get("input_tokens", 0) for it in iterations if isinstance(it, dict)
        )
        output_tokens = sum(
            it.get("output_tokens", 0) for it in iterations if isinstance(it, dict)
        )
        cache_writes = [
            it.get("cache_creation_input_tokens")
            for it in iterations
            if isinstance(it, dict)
        ]
        cache_reads = [
            it.get("cache_read_input_tokens")
            for it in iterations
            if isinstance(it, dict)
        ]
        if any(v is not None for v in cache_writes):
            input_tokens_cache_write = sum(v or 0 for v in cache_writes)
        if any(v is not None for v in cache_reads):
            input_tokens_cache_read = sum(v or 0 for v in cache_reads)
        # the first iteration read the request's input (later ones read a
        # compacted or extended version of it)
        first = next((it for it in iterations if isinstance(it, dict)), None)
        if first is not None:
            input_context_tokens = (
                (first.get("input_tokens") or 0)
                + (first.get("cache_read_input_tokens") or 0)
                + (first.get("cache_creation_input_tokens") or 0)
            )
    else:
        input_tokens = message.usage.input_tokens
        output_tokens = message.usage.output_tokens

    total_tokens = (
        input_tokens
        + (input_tokens_cache_write or 0)
        + (input_tokens_cache_read or 0)
        + output_tokens  # includes reasoning tokens
    )

    # server-side refusal fallback: record a typed ModelFallback so log
    # analysis can detect a fallback without parsing assistant content. the
    # handoff chain and per-attempt `usage.iterations` are surfaced as
    # diagnostics on ModelFallback.metadata. a turn that sticky routing sent
    # straight to the fallback model has no handoff, only the
    # `fallback_message` iteration.
    fallback: ModelFallback | None = None
    if fallback_handoffs:
        requested_model = fallback_handoffs[0]["from"]
    elif is_fallback_iterations and model != serving_model:
        requested_model = model
    else:
        requested_model = None
    if requested_model and serving_model:
        fallback = ModelFallback(
            model=requested_model,
            fallback_model=serving_model,
            metadata={"handoffs": fallback_handoffs, "iterations": iterations},
        )

    return _MessageAccounting(
        serving_model=serving_model,
        usage=ModelUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            input_tokens_cache_write=input_tokens_cache_write,
            input_tokens_cache_read=input_tokens_cache_read,
            reasoning_tokens=reasoning_tokens if reasoning_tokens > 0 else None,
        ),
        input_context_tokens=input_context_tokens,
        fallback=fallback,
    )


def _partial_output(
    model: str, progress: _RequestProgress, fallback_models: list[str]
) -> ModelOutput:
    """The usage and fallback a request reported before it raised, as an output.

    Usage is what a successful request would report from the message as far
    as it arrived (none when no message arrived). Reasoning tokens are only
    the count the API reported.

    A turn that sticky routing sent straight to a fallback model names that
    model in `message_start`, but only the final `message_delta` reports the
    `fallback_message` iteration that marks it as a fallback. Before it, a
    message from one of the request's fallback models is taken as that
    fallback, so its usage is priced at the model that served it.

    Until that final `message_delta` reports each attempt's usage, the usage
    a stream holds is the count last reported, attributed to the model
    serving the stream then (`progress.usage_model`), not to a fallback it
    handed off to afterwards.

    Args:
        model: The requested model.
        progress: What the request delivered before it raised.
        fallback_models: The fallback models the request named.
    """
    message = progress.message
    if message is None:
        return ModelOutput(model=model)
    _patch_snapshot_iterations(message, progress.iterations)
    details = message.usage.output_tokens_details
    accounting = _message_accounting(
        message, model, details.thinking_tokens if details is not None else 0
    )
    fallback = accounting.fallback
    if (
        fallback is None
        and accounting.serving_model != model
        and accounting.serving_model in fallback_models
    ):
        fallback = ModelFallback(
            model=model,
            fallback_model=accounting.serving_model,
            metadata={
                "handoffs": [],
                "iterations": message.usage.model_dump().get("iterations"),
            },
        )
    if (
        fallback is not None
        and progress.usage_model is not None
        and not _is_fallback_iterations(message.usage.model_dump().get("iterations"))
    ):
        fallback = fallback.model_copy(
            update={
                "metadata": (fallback.metadata or {})
                | {
                    "served_usage": [
                        {
                            "model": f"anthropic/{progress.usage_model}",
                            "usage": accounting.usage.model_dump(),
                        }
                    ]
                }
            }
        )
    return ModelOutput(
        model=accounting.serving_model,
        usage=accounting.usage,
        input_context_tokens=accounting.input_context_tokens,
        fallback=fallback,
    )


def _requested_fallback_models(request: dict[str, Any]) -> list[str]:
    """The fallback models a request names (see `AnthropicAPI.completion_config`)."""
    fallbacks = (request.get(EXTRA_BODY) or {}).get("fallbacks") or []
    return [
        fallback["model"]
        for fallback in fallbacks
        if isinstance(fallback, dict) and isinstance(fallback.get("model"), str)
    ]


content_block_adapter = TypeAdapter[
    BetaCompactionBlock
    | BetaServerToolUseBlock
    | BetaBashCodeExecutionToolResultBlock
    | BetaTextEditorCodeExecutionToolResultBlock
    | BetaWebFetchToolResultBlock
    | ContentBlock,
](
    BetaCompactionBlock
    | BetaServerToolUseBlock
    | BetaBashCodeExecutionToolResultBlock
    | BetaTextEditorCodeExecutionToolResultBlock
    | BetaWebFetchToolResultBlock
    | ContentBlock,
)


def content_and_tool_calls_from_assistant_content_blocks(
    content_blocks_input: Sequence[
        BetaCompactionBlockParam
        | BetaServerToolUseBlockParam
        | BetaBashCodeExecutionToolResultBlockParam
        | BetaTextEditorCodeExecutionToolResultBlock
        | ContentBlockParam
        | ContentBlock
    ],
    tools: list[ToolInfo],
    pending_tool_uses: dict[str, ServerToolUseBlock | BetaServerToolUseBlock]
    | None = None,
    pending_mcp_tool_uses: dict[str, BetaMCPToolUseBlock] | None = None,
    span_recorder: _ServerToolSpanRecorder | None = None,
) -> tuple[list[Content], list[ToolCall] | None]:
    # when no span recorder is provided (e.g. parsing scaffold conversation
    # history via the agent bridge) record spans locally and register them in
    # the tool use id index at the end (gap-filling only -- see
    # index_server_tool_spans)
    local_span_recorder = span_recorder is None
    if span_recorder is None:
        span_recorder = _ServerToolSpanRecorder()

    # resolve params to blocks
    content_blocks: list[
        BetaCompactionBlock
        | BetaServerToolUseBlock
        | BetaBashCodeExecutionToolResultBlock
        | BetaTextEditorCodeExecutionToolResultBlock
        | BetaWebFetchToolResultBlock
        | BetaFallbackBlock
        | ContentBlock
        | ContentData
    ] = []
    for block in content_blocks_input:
        advisor_block = _advisor_block(block)
        if advisor_block is not None:
            content_blocks.append(_content_data_for_advisor(advisor_block))
        elif isinstance(block, dict):
            # server_tool_use blocks may come back without a 'caller' field
            # (e.g., from message history in multi-turn conversations).
            # BetaServerToolUseBlock requires 'caller', so add a default.
            if block.get("type") == "server_tool_use" and "caller" not in block:
                content_blocks.append(
                    BetaServerToolUseBlock(
                        **block, caller=BetaDirectCaller(type="direct")
                    )
                )
            elif block.get("type") == "fallback":  # type: ignore[comparison-overlap]
                # the fallback block is not in the content block union, so
                # validate it explicitly (e.g. echoed scaffold history via the
                # agent bridge arrives as a dict). tolerate `from_` — the
                # reserved-keyword `from` alias is mangled when a message is
                # dumped without by_alias (e.g. the sandbox bridge).
                fb = dict(block)
                if "from_" in fb and "from" not in fb:
                    fb["from"] = fb.pop("from_")
                # BetaFallbackBlock requires a server-side refusal `trigger`
                # (added in anthropic 0.110.0); scaffold-echoed history doesn't
                # carry it, so synthesize one. inspect never reads `trigger`.
                fb.setdefault("trigger", {"type": "refusal"})
                content_blocks.append(BetaFallbackBlock.model_validate(fb))
            else:
                content_blocks.append(content_block_adapter.validate_python(block))
        else:
            content_blocks.append(block)

    # extract content and tool calls
    content: list[Content] = []
    tool_calls: list[ToolCall] | None = None

    if pending_tool_uses is None:
        pending_tool_uses = dict()
    if pending_mcp_tool_uses is None:
        pending_mcp_tool_uses = dict()

    # server-side fallback: a declined attempt's content precedes the final
    # `fallback` handoff block. The API forbids replaying thinking and unpaired
    # client tool_use from the declined attempt, so drop them at conversion
    # time (the raw blocks remain in the ModelCall log for analysis). Text and
    # paired server tool blocks before the boundary are kept.
    last_fallback_index = -1
    for i, content_block in enumerate(content_blocks):
        if getattr(content_block, "type", None) == "fallback":
            last_fallback_index = i

    for index, content_block in enumerate(content_blocks):
        before_fallback_boundary = index < last_fallback_index
        if before_fallback_boundary and isinstance(
            content_block, (ThinkingBlock, RedactedThinkingBlock, ToolUseBlock)
        ):
            continue
        if isinstance(content_block, ContentData):
            content.append(content_block)
        elif content_block.type == "mcp_tool_use":  # type: ignore[comparison-overlap]
            tool_use_block = BetaMCPToolUseBlock.model_validate(
                content_block.model_dump()
            )
            pending_mcp_tool_uses[tool_use_block.id] = tool_use_block
        elif content_block.type == "mcp_tool_result":  # type: ignore[comparison-overlap]
            tool_result_block = BetaMCPToolResultBlock.model_validate(
                content_block.model_dump()
            )
            pending_mcp_tool_use = pending_mcp_tool_uses.pop(
                tool_result_block.tool_use_id, None
            )
            if pending_mcp_tool_use is None:
                raise RuntimeError(
                    "MCPToolResultBlock without previous MCPToolUseBlock"
                )

            # record in internal
            assistant_internal().server_mcp_tool_uses[tool_result_block.tool_use_id] = (
                pending_mcp_tool_use.model_dump(exclude_none=True),
                tool_result_block.model_dump(exclude_none=True),
            )

            content.append(
                ContentToolUse(
                    tool_type="mcp_call",
                    id=tool_result_block.tool_use_id,
                    name=pending_mcp_tool_use.name,
                    context=pending_mcp_tool_use.server_name,
                    arguments=to_json_str_safe(pending_mcp_tool_use.input),
                    result=tool_result_block.content
                    if isinstance(tool_result_block.content, str)
                    else to_json_str_safe(
                        [
                            c.model_dump(exclude_none=True)
                            for c in tool_result_block.content
                        ]
                    ),
                    error="error" if tool_result_block.is_error else None,
                )
            )
        elif content_block.type == "web_fetch_tool_result":
            # confirm that there is a pending tool use
            pending_tool_use = pending_tool_uses.pop(content_block.tool_use_id, None)
            prior_turn_use = (
                _prior_turn_server_tool_use(content_block.tool_use_id)
                if pending_tool_use is None
                else None
            )
            if pending_tool_use is None:
                if prior_turn_use is None:
                    raise RuntimeError(
                        "BetaWebFetchToolResultBlock without previous ServerToolUseBlock"
                    )
                pending_tool_use = prior_turn_use

            # record span block params for verbatim replay
            fetch_result_param = cast(
                BetaWebFetchToolResultBlockParam,
                content_block.model_dump(exclude_none=True),
            )
            if prior_turn_use is not None:
                span_recorder.add_prior_turn_result(
                    fetch_result_param, pending_tool_use.id
                )
            else:
                span_recorder.add_result(
                    pending_tool_use, fetch_result_param, pending_tool_use.id
                )

            # append content
            content.append(
                ContentToolUse(
                    tool_type="web_search",
                    id=pending_tool_use.id,
                    name="web_fetch",
                    arguments=to_json_str_safe(pending_tool_use.input),
                    result=to_json_tool_result_safe(content_block),
                )
            )

        elif (
            content_block.type == "bash_code_execution_tool_result"
            or content_block.type == "text_editor_code_execution_tool_result"
            or content_block.type == "code_execution_tool_result"
        ):
            # confirm that there is a pending tool use (falling back to a use
            # block recorded in a prior turn -- the turn can end with the call
            # still running, its result arriving in a later response)
            pending_tool_use = pending_tool_uses.pop(content_block.tool_use_id, None)
            prior_turn_use = (
                _prior_turn_server_tool_use(content_block.tool_use_id)
                if pending_tool_use is None
                else None
            )
            if pending_tool_use is None:
                if prior_turn_use is None:
                    raise RuntimeError(
                        "CodeExecutionToolResultBlock without previous ServerToolUseBlock"
                    )
                pending_tool_use = prior_turn_use

            # record span block params for verbatim replay
            code_result_param = cast(
                BetaBashCodeExecutionToolResultBlockParam
                | BetaTextEditorCodeExecutionToolResultBlockParam
                | CodeExecutionToolResultBlockParam,
                content_block.model_dump(exclude_none=True),
            )
            if prior_turn_use is not None:
                span_recorder.add_prior_turn_result(
                    code_result_param, pending_tool_use.id
                )
            else:
                span_recorder.add_result(
                    pending_tool_use, code_result_param, pending_tool_use.id
                )

            # append to content
            content.append(
                ContentToolUse(
                    tool_type="code_execution",
                    id=pending_tool_use.id,
                    name=pending_tool_use.name,
                    arguments=to_json_str_safe(pending_tool_use.input),
                    result=to_json_tool_result_safe(content_block),
                )
            )
        elif content_block.type == "compaction":
            content.append(_content_data_for_compaction(content_block))

        elif content_block.type == "fallback":
            # server-side refusal fallback handoff marker. wrap as ContentData
            # (mirroring compaction) so it round-trips replay and the bridge.
            # NOTE: this must precede the TextBlock branch — the non-beta SDK
            # client parses the unknown block as a loose TextBlock.
            content.append(_content_data_for_fallback(content_block))

        elif isinstance(content_block, TextBlock):
            if content_block.text is None:
                continue
            # if this was a tool call then remove <result></result> tags that
            # claude sometimes likes to insert!
            content_text = content_block.text
            if len(tools) > 0:
                content_text = content_text.replace("<result>", "").replace(
                    "</result>", ""
                )

            for parsed_block in parse_content_with_internal_blocks(
                content_text, CONTENT_INTERNAL_TAG
            ):
                content.append(
                    ContentText(
                        type="text",
                        text=parsed_block.text,
                        internal=parsed_block.internal,
                        citations=(
                            [
                                to_inspect_citation(citation)
                                for citation in content_block.citations
                            ]
                            if content_block.citations
                            else None
                        ),
                    )
                )
        elif isinstance(content_block, ToolUseBlock):
            tool_calls = tool_calls or []
            arguments: dict[str, Any] = content_block.model_dump().get("input", {})
            if getattr(content_block, "toolset_name", None) == COMPUTER_TOOLSET_NAME:
                # computer toolset member: dispatch to the inspect computer
                # tool with the member name as its `action`
                tool_name, internal_name = _names_for_computer_toolset_call(
                    content_block.name, tools
                )
                # the member name is authoritative for `action`
                arguments = arguments | {"action": content_block.name}
            else:
                (tool_name, internal_name) = _names_for_tool_call(
                    content_block.name, tools
                )
            assistant_internal().tool_call_internal_names[content_block.id] = (
                internal_name
            )
            # record where this client tool call sits in the content stream so
            # the rebuild can splice it back at its interleaved position rather
            # than front-loading the surrounding thinking blocks (see
            # `_AssistantInternal.client_tool_call_positions`)
            assistant_internal().client_tool_call_positions[content_block.id] = len(
                content
            )
            assistant_internal().client_tool_call_functions[content_block.id] = (
                tool_name
            )
            tool_calls.append(
                ToolCall(
                    id=content_block.id,
                    function=tool_name,
                    arguments=arguments,
                )
            )
        elif isinstance(content_block, (ServerToolUseBlock, BetaServerToolUseBlock)):
            pending_tool_uses[content_block.id] = content_block
            span_recorder.add_use(content_block)
        elif isinstance(
            content_block, (WebSearchToolResultBlock, BetaWebSearchToolResultBlock)
        ):
            pending_tool_use = pending_tool_uses.pop(content_block.tool_use_id, None)
            prior_turn_use = (
                _prior_turn_server_tool_use(content_block.tool_use_id)
                if pending_tool_use is None
                else None
            )
            if pending_tool_use is None:
                if prior_turn_use is None:
                    raise RuntimeError(
                        "WebSearchToolResultBlock without previous ServerToolUseBlock"
                    )
                pending_tool_use = prior_turn_use

            # record span block params for verbatim replay
            search_result_param = cast(
                WebSearchToolResultBlockParam,
                content_block.model_dump(exclude_none=True),
            )
            if prior_turn_use is not None:
                span_recorder.add_prior_turn_result(
                    search_result_param, pending_tool_use.id
                )
            else:
                span_recorder.add_result(
                    pending_tool_use, search_result_param, pending_tool_use.id
                )

            content.append(
                ContentToolUse(
                    tool_type="web_search",
                    id=pending_tool_use.id,
                    name=pending_tool_use.name,
                    arguments=to_json_str_safe(pending_tool_use.input),
                    result=web_search_result_block_adapter.dump_json(
                        content_block.content, exclude_none=True
                    ).decode(),
                    error=content_block.content.error_code
                    if isinstance(content_block.content, WebSearchToolResultError)
                    else None,
                )
            )

        elif isinstance(content_block, ThinkingBlock):
            # anthropic reasoning is now always a summary (save for Sonnet 3.7):
            # https://platform.claude.com/docs/en/build-with-claude/extended-thinking#differences-in-thinking-across-model-versions
            content.append(
                ContentReasoning(
                    summary=content_block.thinking,
                    reasoning=content_block.signature,
                    redacted=True,
                )
            )

            # reasoning won't round trip through bridges w/ simplistic handling
            # (e.g. OpenAI completions) so we also save for replay)
            assistant_internal().thinking_blocks[mm3_hash(content_block.signature)] = (
                cast(ThinkingBlockParam, content_block.model_dump(exclude_none=True))
            )

        elif isinstance(content_block, RedactedThinkingBlock):
            # redacted reasoning has no summary
            content.append(
                ContentReasoning(reasoning=content_block.data, redacted=True)
            )

            # reasoning won't round trip through bridges w/ simplistic handling
            # (e.g. OpenAI completions) so we also save for replay
            assistant_internal().thinking_blocks[mm3_hash(content_block.data)] = cast(
                RedactedThinkingBlockParam, content_block.model_dump(exclude_none=True)
            )

    # locally recorded spans (history re-parse) fill gaps in the tool use id
    # index (spans recorded at generate time are keyed by message id by our
    # caller and take precedence)
    if local_span_recorder:
        index_server_tool_spans(span_recorder.take_spans(include_open=True))

    # an id the content repeats keeps no name or position, so no call replays
    # another's
    for call_id in repeated_call_ids(tool_calls or []):
        forget_anthropic_tool_call(call_id)

    return content, tool_calls


# deal with tool results that may have been created with
# model_construct b/c of the bridge
def to_json_tool_result_safe(result: Any) -> str:
    if isinstance(result, BaseModel):
        result = result.model_dump(exclude_none=True)
    return to_json_str_safe(result)


EDITS = "edits"
EDIT_TYPE = "type"
COMPACT_20260112 = "compact_20260112"
EXTRA_BODY = "extra_body"
CONTEXT_MANAGEMENT = "context_management"
MIN_COMPACTION_TOKENS = 50000  # Anthropic API minimum trigger value
FALLBACK_BETA = "server-side-fallback-2026-06-01"


def _add_edit_compaction(
    request: dict[str, Any], betas: list[str], has_1mm_context: bool = False
) -> None:
    """Add compaction edit to request without triggering new compaction.

    When messages already contain compaction blocks, we need to include
    context_management for the API to accept them. We set trigger just
    below the context window limit to prevent automatic compaction
    (user controls compaction via their own threshold).
    """
    # Determine max trigger based on context window
    if ("context-1m-2025-08-07" in betas) or has_1mm_context:
        max_trigger = 990_000  # Just below 1M context
    else:
        max_trigger = 190_000  # Just above default 150k trigger

    extra_body = request.setdefault(EXTRA_BODY, {})
    context_mgmt = extra_body.setdefault(CONTEXT_MANAGEMENT, {})
    context_mgmt.setdefault(EDITS, []).append(
        {
            EDIT_TYPE: COMPACT_20260112,
            "trigger": {"type": "input_tokens", "value": max_trigger},
        }
    )


def _request_has_edit_compaction(request: dict[str, Any]) -> bool:
    edits = request.get(EXTRA_BODY, {}).get(CONTEXT_MANAGEMENT, {}).get(EDITS, [])
    return isinstance(edits, list) and any(
        isinstance(e, dict) and e.get(EDIT_TYPE) == COMPACT_20260112 for e in edits
    )


def _input_has_compaction(input: list[ChatMessage]) -> bool:
    return any(
        [
            _message_has_compaction(m)
            for m in input
            if isinstance(m, ChatMessageAssistant)
        ]
    )


def _message_has_compaction(message: ChatMessageAssistant) -> bool:
    return _compaction_from_message(message) is not None


def _content_data_for_compaction(block: BetaCompactionBlock) -> ContentData:
    return ContentData(
        data={
            "compaction_metadata": {
                "type": "anthropic_compact",
                "content": block.content,
            }
        }
    )


def _compaction_from_content_data(
    content: ContentData,
) -> BetaCompactionBlockParam | None:
    compaction_metadata = content.data.get("compaction_metadata", None)
    if isinstance(compaction_metadata, dict):
        if compaction_metadata.get("type") == "anthropic_compact":
            compaction_content = compaction_metadata.get("content", None)
            if compaction_content is not None and not isinstance(
                compaction_content, str
            ):
                logger.warning(
                    f"Unexpected compaction content type: {type(compaction_content).__name__}"
                )
                compaction_content = None
            return BetaCompactionBlockParam(
                type="compaction",
                content=compaction_content,
            )

    return None


def _compaction_from_message(
    message: ChatMessageAssistant,
) -> BetaCompactionBlockParam | None:
    if isinstance(message.content, list):
        for c in message.content:
            if isinstance(c, ContentData):
                result = _compaction_from_content_data(c)
                if result is not None:
                    return result

    return None


def _is_compaction_content(content: Content) -> bool:
    """Check if content is a compaction block."""
    if isinstance(content, ContentData):
        return _compaction_from_content_data(content) is not None
    return False


def _fallback_block_models(block: Any) -> tuple[str | None, str | None]:
    """Extract (from_model, to_model) from a server-side fallback block.

    Handles both the typed BetaFallbackBlock (from the bridge dict path) and
    the lenient TextBlock the non-beta SDK client produces for an unknown
    `fallback` block (with `from`/`to` carried in `model_extra`).
    """

    def info_model(info: Any) -> str | None:
        if info is None:
            return None
        if isinstance(info, dict):
            return info.get("model")
        return getattr(info, "model", None)

    from_info = getattr(block, "from_", None)
    to_info = getattr(block, "to", None)
    extra = getattr(block, "model_extra", None) or {}
    if from_info is None:
        from_info = extra.get("from")
    if to_info is None:
        to_info = extra.get("to")
    return info_model(from_info), info_model(to_info)


def _fallback_attempts_usage(
    iterations: list[Any], requested_model: str
) -> list[ServedModelUsage]:
    """Billable usage of each attempt of a server-side fallback request.

    Each attempt is billed at the rates of the model that ran it. An attempt
    that declined before any output is billed only for some refusal
    categories, which a fallback response does not report, so it is left out.
    """
    attempts: list[ServedModelUsage] = []
    for it in iterations:
        if not isinstance(it, dict):
            continue
        if it.get("type") == "message" and not it.get("output_tokens"):
            continue
        input_tokens = it.get("input_tokens") or 0
        output_tokens = it.get("output_tokens") or 0
        cache_write = it.get("cache_creation_input_tokens")
        cache_read = it.get("cache_read_input_tokens")
        attempts.append(
            ServedModelUsage(
                model=f"anthropic/{it.get('model') or requested_model}",
                usage=ModelUsage(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    total_tokens=input_tokens
                    + output_tokens
                    + (cache_write or 0)
                    + (cache_read or 0),
                    input_tokens_cache_write=cache_write,
                    input_tokens_cache_read=cache_read,
                ),
            )
        )
    return attempts


def _content_data_for_fallback(block: Any) -> ContentData:
    from_model, to_model = _fallback_block_models(block)
    return ContentData(
        data={
            "fallback_metadata": {
                "type": "anthropic_fallback",
                "from": {"model": from_model},
                "to": {"model": to_model},
            }
        }
    )


def _advisor_block(block: Any) -> dict[str, Any] | None:
    """The block as a dict when it is one of the advisor tool's blocks.

    The advisor's call (`server_tool_use` named `advisor`) and its result
    (`advisor_tool_result`) are kept verbatim: the redacted result carries
    encrypted advice that the API requires back unchanged.
    """
    if isinstance(block, dict):
        block_type, name = block.get("type"), block.get("name")
    else:
        block_type, name = getattr(block, "type", None), getattr(block, "name", None)
    if block_type == "advisor_tool_result" or (
        block_type == "server_tool_use" and name == "advisor"
    ):
        advisor_block = (
            deepcopy(dict(block))
            if isinstance(block, dict)
            else block.model_dump(mode="json", exclude_none=True)
        )
        # its blocks would replay ahead of the code execution block that
        # issued them, which the API rejects
        caller = advisor_block.get("caller")
        if isinstance(caller, dict) and caller.get("type") != "direct":
            raise RuntimeError(
                f"An advisor call made by {caller.get('type')} is not supported: "
                "Inspect replays advisor calls only when the model makes them "
                "directly."
            )
        # the provider places its own cache marks
        advisor_block.pop("cache_control", None)
        # validated, but kept as given (the encrypted advice is opaque)
        if block_type == "advisor_tool_result":
            BetaAdvisorToolResultBlock.model_validate(advisor_block)
        else:
            BetaServerToolUseBlock.model_validate(
                {"caller": {"type": "direct"}, **advisor_block}
            )
        return advisor_block
    return None


def _content_data_for_advisor(block: dict[str, Any]) -> ContentData:
    return ContentData(
        data={"advisor_metadata": {"type": "anthropic_advisor", "block": block}}
    )


def _advisor_from_content(content: Content) -> dict[str, Any] | None:
    if isinstance(content, ContentData):
        meta = content.data.get("advisor_metadata", None)
        if isinstance(meta, dict) and meta.get("type") == "anthropic_advisor":
            block = meta.get("block")
            if isinstance(block, dict):
                return block
    return None


def _check_no_pending_advisor_call(input: list[ChatMessage]) -> None:
    """Refuse history holding an advisor call with no result.

    The API resumes a pending advisor call only with the advisor tool
    declared, and Inspect doesn't send that declaration.
    """
    blocks = [
        block
        for m in input
        if isinstance(m, ChatMessageAssistant) and not isinstance(m.content, str)
        for c in m.content
        if (block := _advisor_from_content(c)) is not None
    ]
    answered = {
        b.get("tool_use_id") for b in blocks if b["type"] == "advisor_tool_result"
    }
    pending = [
        b["id"]
        for b in blocks
        if b["type"] == "server_tool_use" and b["id"] not in answered
    ]
    if pending:
        raise PrerequisiteError(
            f"The input holds an advisor call with no result ({', '.join(pending)}). "
            "Inspect doesn't send the advisor tool, so the call can't be resumed: "
            "remove the incomplete assistant turn."
        )


def _input_has_advisor(input: list[ChatMessage]) -> bool:
    return any(
        _advisor_from_content(c) is not None
        for m in input
        if isinstance(m, ChatMessageAssistant) and not isinstance(m.content, str)
        for c in m.content
    )


def _fallback_from_content_data(
    content: ContentData,
) -> BetaFallbackBlockParam | None:
    fallback_metadata = content.data.get("fallback_metadata", None)
    if isinstance(fallback_metadata, dict):
        if fallback_metadata.get("type") == "anthropic_fallback":
            from_info = fallback_metadata.get("from")
            to_info = fallback_metadata.get("to")
            to_model = to_info.get("model") if isinstance(to_info, dict) else None
            from_model = from_info.get("model") if isinstance(from_info, dict) else None
            # a plain dict: `from` is a reserved keyword, and the SDK marks
            # it Required, so the TypedDict constructor can't express it
            param: dict[str, Any] = {"type": "fallback", "to": {"model": to_model}}
            if from_model is not None:
                param["from"] = {"model": from_model}
            return cast(BetaFallbackBlockParam, param)

    return None


def _fallback_from_content(content: Content) -> dict[str, Any] | None:
    if isinstance(content, ContentData):
        meta = content.data.get("fallback_metadata", None)
        if isinstance(meta, dict) and meta.get("type") == "anthropic_fallback":
            return meta
    return None


def _input_has_fallback(input: list[ChatMessage]) -> bool:
    return any(
        _fallback_from_content(c) is not None
        for m in input
        if isinstance(m, ChatMessageAssistant) and isinstance(m.content, list)
        for c in m.content
    )


def _warn_refusal_without_fallback(
    api: "AnthropicAPI", config: GenerateConfig, output: ModelOutput
) -> None:
    """Suggest fallback_models when a rescuable classifier refusal occurs.

    Fires only when fallback could actually have been used: fallback_models
    not configured, first-party non-batch API, and a Claude 5+ requested model
    (the `fallbacks` param is only accepted for models publishing
    allowed_fallback_models -- Opus 4.7/4.8 emit the same refusal stop_details
    but cannot fall back, and Haiku 5.5 publishes an empty list and rejects
    the param).
    """
    if config.fallback_models:
        return
    if api.is_bedrock() or api.is_vertex() or api.is_azure():
        return
    if normalized_batch_config(config.batch):
        return
    if not (api.is_claude_5() or api.is_claude_latest()):
        return
    if api.is_claude_haiku_5_5_or_later():
        return
    # classifier refusal (stop_details.type == "refusal") distinguishes
    # rescuable safety-classifier declines from other content_filter stops
    choice = output.choices[0] if output.choices else None
    if choice is None or choice.stop_reason != "content_filter":
        return
    details = choice.stop_details
    if details is None or details.type != "refusal":
        return
    category = f" (category: {details.category})" if details.category else ""
    warn_once(
        logger,
        f"{output.model} declined this request with a safety classifier "
        f"refusal{category}. Such requests can usually be served by a "
        "fallback model — set the fallback_models generate config "
        "(e.g. --fallback-models claude-opus-4-8) to retry refused "
        "requests automatically. Learn more at "
        "https://inspect.aisi.org.uk/fallbacks.html.",
    )


# The HTTP status Anthropic sends with each error type on the Messages API. Batch
# results classify some of these types differently (`_anthropic_batch.py`): a batch
# result carries no HTTP response, so it borrows each SDK subclass's own status
# (a billing error becomes a 403 PermissionDeniedError there). These are the wire
# statuses, and the sandbox proxy's inverse table must invert exactly this one.
_ANTHROPIC_ERROR_TYPE_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "billing_error": 402,
    "permission_error": 403,
    "not_found_error": 404,
    "conflict_error": 409,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}


class _UnclassifiedStreamError(APIStatusError):
    """A mid-stream SSE error event this provider could not classify.

    Its type is absent from `_ANTHROPIC_ERROR_TYPE_STATUS`, its `error` is not a
    mapping, or its body did not decode. It carries a 500 so the failure is
    reported as one rather than escaping as the stream's 200, but nothing says
    the failure is transient, so `should_retry` exempts this type from the
    status rules; only the message-text fallback can retry it. An ordinary HTTP
    500 is never this type.
    """


def _normalize_stream_error(ex: APIStatusError) -> APIStatusError:
    """Give a mid-stream SSE error event its effective HTTP status and message.

    The SDK raises `APIStatusError` for an SSE `error` event with the stream's
    own status (200) and the event's data as `body`: the error envelope when it
    parsed, the raw string when it did not. The real status is only implied by
    the envelope's `type`. Returns the exception every downstream reader --
    retry classification, bad-request handling, the agent bridge -- should see:
    `ex` itself, rewritten in place with the status the provider meant, or a
    `_UnclassifiedStreamError` built from it when the event cannot be
    classified. Callers raise or classify the returned exception, not `ex`;
    `ex` is nonetheless left consistent (a 500 on both `status_code` and its
    `response`), since it survives as the raised error's `__context__`. The
    body is left as the SDK captured it so the diagnostic survives.

    A 200 here is never a success: the SDK raised, so the provider reported a
    failure. Returns an ordinary HTTP error or an already-normalized exception
    unchanged.
    """
    if ex.status_code != 200:
        return ex
    status: int | None = None
    error = ex.body.get("error") if isinstance(ex.body, dict) else None
    if isinstance(error, dict):
        error_type = error.get("type")
        if isinstance(error_type, str):
            status = _ANTHROPIC_ERROR_TYPE_STATUS.get(error_type)
        message = error.get("message")
        if isinstance(message, str):
            ex.message = message
            ex.args = (message,)
    if status is None:
        ex.status_code = ex.response.status_code = 500
        return _UnclassifiedStreamError(ex.message, response=ex.response, body=ex.body)
    ex.status_code = ex.response.status_code = status
    return ex


def _strip_reasoning(message: ChatMessageAssistant) -> ChatMessageAssistant:
    """Strip reasoning blocks from a compacted assistant message.

    The compaction generate call may include reasoning (thinking) blocks
    that reflect the model's thinking about compaction, not the task itself.
    These should be removed so they don't waste input tokens on subsequent turns.
    """
    if not isinstance(message.content, list):
        return message
    stripped = [c for c in message.content if not isinstance(c, ContentReasoning)]
    if len(stripped) == len(message.content):
        return message  # nothing to strip
    return message.model_copy(update={"content": stripped})


async def _capture_compaction_from_stream(
    stream: AsyncMessageStream,
    progress: _RequestProgress | None = None,
) -> tuple[Message, str | None]:
    """Consume a streaming response and capture content the SDK drops.

    The Anthropic SDK's streaming doesn't properly accumulate compaction_delta
    events into the final message snapshot. This function iterates through all
    streaming events, captures any compaction_delta content, and returns the
    final message with the compaction content properly set.

    It also captures the code execution `container` from the message_delta
    event, which the SDK likewise drops (see the WORKAROUND comment below).

    Args:
        stream: The Anthropic AsyncMessageStream from messages.stream().
        progress: Updated with the output and message snapshot received so
            far, so that a caller can read them when the stream raises.

    Returns:
        A tuple of (message, compaction_content) where message is the final
        message snapshot with compaction blocks fixed up, and compaction_content
        is the raw content captured from compaction_delta events (or None).

    Raises:
        NoStreamDataError: The stream ended without delivering any events.
    """
    compaction_content: str | None = None
    container: Container | None = None
    # tool_use blocks by content index, so input_json_delta fragments can be
    # attributed to their call id / function when reported as stream deltas
    tool_blocks: dict[int, Any] = {}

    report_model_stream_start()

    if progress is None:
        progress = _RequestProgress()

    saw_event = False
    # Iterate through all streaming events to capture compaction_delta content
    async for event in stream:
        saw_event = True
        _record_stream_progress(stream, event, progress)
        # WORKAROUND for an Anthropic python SDK bug: the non-beta stream
        # accumulator drops `message_delta.container`, so the final snapshot
        # always reports container=None even though the wire delivered the id
        # (breaking code execution container continuations). Capture it from
        # the raw event and patch the snapshot below. Remove this (and the
        # patch below) once the upstream fix lands:
        # https://github.com/anthropics/anthropic-sdk-python/pull/1776
        if event.type == "message_delta":
            container = getattr(event.delta, "container", None) or container
        if (
            hasattr(event, "delta")
            and getattr(event.delta, "type", None) == "compaction_delta"
        ):
            compaction_content = getattr(event.delta, "content", None)

        # report the chunk to the model layer's stream observer: content
        # deltas by kind (gated on model_stream_requested() — see
        # report_model_stream_delta), cumulative output tokens from
        # message_delta usage, and a bare heartbeat for everything else
        if event.type == "content_block_start":
            # tool_use / server_tool_use / mcp_tool_use all carry id + name
            # and stream their input as input_json_delta fragments
            if str(getattr(event.content_block, "type", "")).endswith("tool_use"):
                tool_blocks[event.index] = event.content_block
            report_model_stream_progress()
        elif event.type == "content_block_delta":
            if not model_stream_requested():
                report_model_stream_progress()
            # dispatch on the wire discriminator, not isinstance: the non-beta
            # RawContentBlockDelta union has no compaction variant, so the SDK
            # misparses compaction_delta as TextDelta(type="compaction_delta",
            # text=None) -- an isinstance check would report it as text
            elif event.delta.type == "text_delta":
                await report_model_stream_delta(StreamTextEvent(text=event.delta.text))
            elif event.delta.type == "thinking_delta":
                await report_model_stream_delta(
                    StreamReasoningEvent(reasoning=event.delta.thinking)
                )
            elif event.delta.type == "input_json_delta":
                tool_block = tool_blocks.get(event.index)
                await report_model_stream_delta(
                    StreamToolCallEvent(
                        id=getattr(tool_block, "id", None),
                        function=getattr(tool_block, "name", None),
                        arguments=event.delta.partial_json,
                    )
                )
            else:
                report_model_stream_progress()
        elif event.type == "message_delta":
            usage = getattr(event, "usage", None)
            report_model_stream_progress(
                getattr(usage, "output_tokens", None) if usage is not None else None
            )
        else:
            report_model_stream_progress()

    if not saw_event:
        # the SDK's snapshot would fail on a bare assert; raise the retryable
        # error the other providers raise for a 200 stream with no data
        raise NoStreamDataError(
            "Streaming response ended without delivering any events."
        )

    # Get the final message snapshot
    message = stream.current_message_snapshot
    # WORKAROUND (see above): patch the container the SDK snapshot dropped
    if message.container is None and container is not None:
        message.container = container

    # patch the usage.iterations the SDK snapshot dropped
    _patch_snapshot_iterations(message, progress.iterations)

    # Fix up compaction blocks with captured content
    if compaction_content is not None:
        for block in message.content:
            if getattr(block, "type", None) == "compaction":
                setattr(block, "content", compaction_content)
                break

    return message, compaction_content


def _record_stream_progress(
    stream: AsyncMessageStream, event: Any, progress: _RequestProgress
) -> None:
    """Record the output, message snapshot and usage iterations a stream event delivered.

    Events that only announce the message (`message_start`) or describe it
    (`message_delta`) are not output; their usage is in the snapshot.
    """
    if event.type in ("content_block_start", "content_block_delta"):
        progress.output = True
    elif event.type == "message_delta":
        usage = getattr(event, "usage", None)
        progress.iterations = getattr(usage, "iterations", None) or progress.iterations
    # the SDK keeps a snapshot from `message_start` on
    if event.type == "message_start" or progress.message is not None:
        progress.message = stream.current_message_snapshot
        if event.type in ("message_start", "message_delta"):
            progress.usage_model = _message_handoffs(progress.message)[1]


def _patch_snapshot_iterations(message: Message, iterations: Any) -> None:
    """Patch the `usage.iterations` the SDK's stream snapshot drops."""
    if iterations is not None and getattr(message.usage, "iterations", None) is None:
        setattr(message.usage, "iterations", iterations)


def _internal_name_from_tool_call(tool_call: ToolCall) -> str | None:
    if not _has_recorded_state(tool_call):
        return None
    return assistant_internal().tool_call_internal_names.get(tool_call.id, None)


def _has_recorded_state(tool_call: ToolCall) -> bool:
    """Whether the internal name and position under the call's id are the call's.

    They are when they were recorded for its function
    (`client_tool_call_functions`). A call to another function under the id,
    or under an id whose function is unknown, replays from itself, with its
    own name, last in its message.
    """
    function = assistant_internal().client_tool_call_functions.get(tool_call.id)
    return tool_call.type == "function" and function == tool_call.function


def _computer_toolset_fail_fast_tools(
    message: Message, tool_calls: list[ToolCall] | None
) -> list[str]:
    """Names of the tools called through computer toolset members in `message`."""
    member_ids = {
        block.id
        for block in message.content
        if isinstance(block, ToolUseBlock)
        and getattr(block, "toolset_name", None) == COMPUTER_TOOLSET_NAME
    }
    if not member_ids:
        return []
    return sorted({call.function for call in tool_calls or [] if call.id in member_ids})


def _names_for_computer_toolset_call(
    member: str, tools: list[ToolInfo]
) -> tuple[str, str | None]:
    """Return the tool to call for a computer toolset member `tool_use`.

    Members dispatch to inspect's computer tool (the only tool the toolset is
    declared for). The member name is carried in the call's `action` argument
    rather than as an internal name, so replay derives the wire shape from the
    logged arguments (see `computer_toolset_tool_use_param`).
    """
    if any(tool.name == INTERNAL_COMPUTER_TOOL_NAME for tool in tools):
        return INTERNAL_COMPUTER_TOOL_NAME, None
    return member, None


def computer_toolset_tool_use_param(tool_call: ToolCall) -> ToolUseBlockParam:
    """Replay a computer tool call as a computer toolset member `tool_use`.

    The member name is the call's `action` and the member input is the rest of
    the arguments. Calls recorded under the legacy `computer` tool replay the
    same way, so a conversation can move onto a toolset-only model.
    """
    arguments = dict(tool_call.arguments)
    member = str(arguments.pop("action", tool_call.function))
    return ToolUseBlockParam(
        type="tool_use",
        id=tool_call.id,
        name=member,
        toolset_name=COMPUTER_TOOLSET_NAME,
        input=arguments,
    )


def _names_for_tool_call(
    tool_called: str, tools: list[ToolInfo]
) -> tuple[str, str | None]:
    """
    Return the name of the tool to call and potentially an internal name.

    Anthropic prescribes names for their native tools - `computer`, `bash`, and
    `str_replace_editor`. For a variety of reasons, Inspect's tool names to not
    necessarily conform to internal names. Anthropic also provides specific tool
    types for these built-in tools.
    """
    mappings = (
        (INTERNAL_COMPUTER_TOOL_NAME, "computer_20250124", "computer"),
        ("str_replace_editor", "text_editor_20241022", "text_editor"),
        ("str_replace_editor", "text_editor_20250124", "text_editor"),
        ("str_replace_based_edit_tool", "text_editor_20250429", "text_editor"),
        ("bash", "bash_20250124", "bash_session"),
    )

    return next(
        (
            (entry[2], entry[0])
            for entry in mappings
            if entry[0] == tool_called and any(tool.name == entry[2] for tool in tools)
        ),
        (tool_called, None),
    )


def message_stop_reason(message: Message) -> tuple[StopReason, bool]:
    match message.stop_reason:
        case "end_turn" | "stop_sequence":
            return "stop", False
        case "tool_use":
            return "tool_calls", False
        case "max_tokens":
            return message.stop_reason, False
        case "refusal":
            return "content_filter", False
        case _:
            return "unknown", message.stop_reason == "pause_turn"


def message_stop_details(message: Message) -> StopDetails | None:
    """Extract refusal detail from an Anthropic `Message.stop_details` (Opus 4.7+).

    Anthropic reports a single named category (`cyber`/`bio`/`reasoning_extraction`);
    it is mirrored into `categories` so callers can read the list uniformly across
    providers.
    """
    details = getattr(message, "stop_details", None)
    if details is None:
        return None
    category = getattr(details, "category", None)
    return StopDetails(
        type=getattr(details, "type", None),
        category=category,
        explanation=getattr(details, "explanation", None),
        categories=[StopCategory(category=category)] if category else [],
    )


web_search_result_block_param_adapter = TypeAdapter[
    WebSearchToolResultBlockParamContentParam
](WebSearchToolResultBlockParamContentParam)


web_search_result_block_adapter = TypeAdapter[
    WebSearchToolResultError | list[WebSearchResultBlock]
](WebSearchToolResultError | list[WebSearchResultBlock])


beta_text_block_param_adapter = TypeAdapter[Union[str, Iterable[BetaTextBlockParam]]](
    Union[str, Iterable[BetaTextBlockParam]]
)


async def message_block_params(
    content: Content,
) -> list[MessageBlockParam]:
    if isinstance(content, ContentText):
        text = content.text or NO_CONTENT
        if content.internal:
            text = f"{text}\n{content_internal_tag(content.internal)}"

        citations = (
            [
                citation
                for citation in (
                    to_anthropic_citation(citation) for citation in content.citations
                )
                if citation is not None
            ]
            if content.citations
            else None
        )

        text_block = TextBlockParam(type="text", text=text, citations=citations)
        if _cache_breakpoint(content):
            add_cache_control(text_block, _cache_write_ttl.get())
        return [text_block]
    elif isinstance(content, ContentImage):
        return [await image_block_param(content.image)]

    elif isinstance(content, ContentReasoning):
        # lookup in assistant internal
        thinking_block_param = assistant_internal().thinking_blocks.get(
            mm3_hash(content.reasoning), None
        )
        if thinking_block_param is not None:
            return [thinking_block_param]
        else:
            # reconstruct reasoning
            if content.summary is not None:
                return [
                    ThinkingBlockParam(
                        type="thinking",
                        thinking=content.summary,
                        signature=content.reasoning,
                    )
                ]
            elif content.redacted and content.signature is not None:
                return [
                    RedactedThinkingBlockParam(
                        type="redacted_thinking", data=content.signature
                    )
                ]

        # if it's not in there then this is reasoning that is coming from another
        # system (e.g. in an agent handoff) so we turn it into normal text
        return [TextBlockParam(type="text", text=content.text)]

    elif isinstance(content, ContentToolUse):
        # Check if result was cleared during compaction
        result_cleared = is_result_cleared(content)

        # Try to use cached blocks, creating copies if result needs to be cleared
        # (web_search/web_fetch/code_execution are resolved against recorded
        # server tool spans in assistant_message_block_params before reaching
        # here, so a non-mcp ContentToolUse below is from another system)
        if content.id in assistant_internal().server_mcp_tool_uses:
            mcp_use, mcp_result = assistant_internal().server_mcp_tool_uses[content.id]
            if result_cleared:
                # Create a copy to avoid mutating the cached version
                mcp_result = cast(
                    BetaRequestMCPToolResultBlockParam,
                    {**mcp_result, "content": TOOL_RESULT_REMOVED},
                )
            return [mcp_use, mcp_result]

        # Fall through to reconstruction if not in cache
        if content.tool_type == "web_search":
            # we might be parsing an openai web search result so defend ourselves accordingly
            # note that if this is a native anthropic web_search or web_fetch it will have
            # been handled by replaying its recorded server tool span. therefore, this is
            # a web_search from another system which we need to normalize to the
            # anthropic schema
            if result_cleared:
                result_content: WebSearchToolResultBlockParamContentParam = (
                    WebSearchToolRequestErrorParam(
                        type="web_search_tool_result_error", error_code="unavailable"
                    )
                )
            else:
                try:
                    result_content = (
                        web_search_result_block_param_adapter.validate_json(
                            content.result
                        )
                    )
                except ValidationError:
                    result_content = WebSearchToolRequestErrorParam(
                        type="web_search_tool_result_error", error_code="unavailable"
                    )

            return [
                ServerToolUseBlockParam(
                    id=content.id,
                    input=json.loads(content.arguments),
                    type="server_tool_use",
                    name="web_search",
                ),
                WebSearchToolResultBlockParam(
                    content=result_content,
                    tool_use_id=content.id,
                    type="web_search_tool_result",
                ),
            ]
        elif content.tool_type == "mcp_call":
            # we might be parsing an openai mcp tool result so defend ourselves accordingly
            # Handle cleared results gracefully
            mcp_result_content: str | Iterable[BetaTextBlockParam]
            if result_cleared:
                mcp_result_content = content.result
            else:
                try:
                    mcp_result_content = beta_text_block_param_adapter.validate_json(
                        content.result
                    )
                except ValidationError:
                    mcp_result_content = content.result

            return [
                BetaMCPToolUseBlockParam(
                    id=content.id,
                    input=json.loads(content.arguments),
                    name=content.name,
                    server_name=content.context or "",
                    type="mcp_tool_use",
                ),
                BetaRequestMCPToolResultBlockParam(
                    tool_use_id=content.id,
                    type="mcp_tool_result",
                    content=mcp_result_content,
                    is_error=content.error is not None and len(content.error) > 0,
                ),
            ]
        elif content.tool_type == "code_execution":
            # if this is a native anthropic code execution it will have been handled
            # by replaying its recorded server tool span. therefore, this is a code
            # execution from another system which we need to normalize to the
            # anthropic schema (i.e. we can't just parse its arguments and result
            # or rely on its name to match one of our tools)
            return [
                BetaServerToolUseBlockParam(
                    type="server_tool_use",
                    id=content.id,
                    name="bash_code_execution",
                    input={"input": content.arguments},
                ),
                BetaBashCodeExecutionToolResultBlockParam(
                    type="bash_code_execution_tool_result",
                    tool_use_id=content.id,
                    content=BetaBashCodeExecutionResultBlockParam(
                        type="bash_code_execution_result",
                        return_code=0,
                        stdout=content.result,
                        stderr=content.error or "",
                        content=[],
                    ),
                ),
            ]

        else:
            raise RuntimeError(
                f"Unexpected tool use: {content.tool_type}/{content.name}"
            )
    elif isinstance(content, ContentDocument):
        if content.mime_type == "application/pdf":
            pdf_data_uri = inline_media_data_uri(
                content.document, "document", mime_type_hint=content.mime_type
            )
            pdf_data = data_uri_to_base64(pdf_data_uri)
            source: Source = Base64PDFSourceParam(
                type="base64", data=pdf_data, media_type="application/pdf"
            )
        elif is_image_type(content.mime_type):
            source = ContentBlockSourceParam(
                type="content",
                content=[
                    await image_block_param(
                        content.document, mime_type_hint=content.mime_type
                    )
                ],
            )
        else:
            file_bytes, _ = inline_media_data(
                content.document, "document", mime_type_hint=content.mime_type
            )
            source = PlainTextSourceParam(
                type="text", media_type="text/plain", data=file_bytes.decode()
            )
        document_block = DocumentBlockParam(
            type="document", source=source, title=content.filename
        )
        if content.citations and not is_image_type(content.mime_type):
            document_block["citations"] = CitationsConfigParam(enabled=True)
        return [document_block]

    elif isinstance(content, ContentData):
        compaction_param = _compaction_from_content_data(content)
        if compaction_param:
            return [compaction_param]
        fallback_param = _fallback_from_content_data(content)
        if fallback_param:
            return [fallback_param]
        advisor_block = _advisor_from_content(content)
        if advisor_block is not None:
            # a copy: the request may add cache_control to the block
            return [cast(MessageBlockParam, deepcopy(advisor_block))]
        raise RuntimeError(f"Unexpected data block: {content.data}")

    else:
        raise RuntimeError(
            "Anthropic models do not currently support audio or video inputs."
        )


async def count_tokens(
    client: AsyncAnthropic | AsyncAnthropicBedrock | AsyncAnthropicVertex,
    model: str,
    text: str,
) -> int:
    try:
        response = await client.messages.count_tokens(
            model=model,
            messages=[{"role": "user", "content": text}],
        )
        return response.input_tokens
    except Exception as ex:
        warn_once(
            logger,
            f"Unable to call count_tokens API for model {model} (falling back to estimated tokens)",
        )
        trace_message(
            logger,
            "Anthropic",
            f"Unable to call count_tokens API for model {model} ({ex})",
        )
        estimated_tokens = int(max(1, len(text) / 4))
        return estimated_tokens


def pad_tool_messages_for_token_counting(
    messages: list[MessageParam],
) -> list[MessageParam]:
    """Pad tool messages to satisfy Anthropic's API validation for token counting.

    Anthropic's count_tokens API validates message structure and requires:
    - Every tool_use block must have a corresponding tool_result in the next message
    - Every tool_result block must have a corresponding tool_use in the previous message

    When counting tokens for individual messages (e.g., for caching in compaction),
    we may have orphaned tool_use or tool_result blocks. This function pads with
    minimal fake paired items to satisfy API validation.

    This slightly overcounts tokens but that's acceptable for compaction triggering.
    """
    if not messages:
        return messages

    result: list[MessageParam] = []

    for i, msg in enumerate(messages):
        # Check for tool_result blocks without preceding tool_use
        if msg["role"] == "user":
            content = msg.get("content", [])
            if isinstance(content, list):
                tool_result_ids: list[str] = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        tool_result_ids.append(block.get("tool_use_id", ""))

                if tool_result_ids:
                    # Check if previous message has corresponding tool_use blocks
                    prev_tool_use_ids: set[str] = set()
                    if result and result[-1]["role"] == "assistant":
                        prev_content = result[-1].get("content", [])
                        if isinstance(prev_content, list):
                            for block in prev_content:
                                if (
                                    isinstance(block, dict)
                                    and block.get("type") == "tool_use"
                                ):
                                    prev_tool_use_ids.add(block.get("id", ""))

                    # Add fake assistant message with tool_use for orphaned results
                    orphaned_ids = [
                        tid for tid in tool_result_ids if tid not in prev_tool_use_ids
                    ]
                    if orphaned_ids:
                        fake_tool_uses = [
                            ToolUseBlockParam(
                                type="tool_use",
                                id=tid,
                                name="placeholder",
                                input={},
                            )
                            for tid in orphaned_ids
                        ]
                        result.append(
                            AssistantMessageParam(
                                role="assistant", content=fake_tool_uses
                            )
                        )

        result.append(msg)

        # Check for tool_use blocks without following tool_result
        if msg["role"] == "assistant":
            content = msg.get("content", [])
            if isinstance(content, list):
                tool_use_ids: list[str] = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_use_ids.append(block.get("id", ""))

                if tool_use_ids:
                    # Check if next message has corresponding tool_result blocks
                    next_tool_result_ids: set[str] = set()
                    if i + 1 < len(messages) and messages[i + 1]["role"] == "user":
                        next_content = messages[i + 1].get("content", [])
                        if isinstance(next_content, list):
                            for block in next_content:
                                if (
                                    isinstance(block, dict)
                                    and block.get("type") == "tool_result"
                                ):
                                    next_tool_result_ids.add(
                                        block.get("tool_use_id", "")
                                    )

                    # Add fake user message with tool_result for orphaned uses
                    orphaned_ids = [
                        tid for tid in tool_use_ids if tid not in next_tool_result_ids
                    ]
                    if orphaned_ids:
                        fake_tool_results = [
                            ToolResultBlockParam(
                                type="tool_result",
                                tool_use_id=tid,
                                content="",
                            )
                            for tid in orphaned_ids
                        ]
                        result.append(
                            UserMessageParam(role="user", content=fake_tool_results)
                        )

    return result


# server tool result block types mapped to the server tool that produces them
_SERVER_TOOL_RESULT_TOOL_NAMES: dict[
    str,
    Literal[
        "advisor",
        "web_search",
        "web_fetch",
        "code_execution",
        "bash_code_execution",
        "text_editor_code_execution",
    ],
] = {
    "web_search_tool_result": "web_search",
    "web_fetch_tool_result": "web_fetch",
    "code_execution_tool_result": "code_execution",
    "bash_code_execution_tool_result": "bash_code_execution",
    "text_editor_code_execution_tool_result": "text_editor_code_execution",
    "advisor_tool_result": "advisor",
}


def pad_server_tool_blocks_for_token_counting(
    messages: list[MessageParam],
) -> list[MessageParam]:
    """Pad server tool blocks to satisfy Anthropic's API validation for token counting.

    Anthropic's count_tokens API validates server tool structure the same way
    generate does:
    - Every server tool result block (e.g. `web_search_tool_result`) must have
      its `server_tool_use` block earlier in the request
    - Every server tool block issued from inside code execution (web search
      with dynamic filtering) must have the code execution `server_tool_use`
      block named by its `caller.tool_id` earlier in the request

    A turn can end while a server tool call is still running (a client tool call
    cut it short), in which case its result arrives at the start of a later
    assistant message (see `_ServerToolSpanRecorder.add_prior_turn_result`).
    Compaction counts message *subsets*, so that later message can be counted
    without the earlier one holding the use block, which the API rejects
    ("unexpected `tool_use_id` found in `web_search_tool_result` blocks", "source
    tool ... not found for tool use block"). Insert a minimal placeholder
    `server_tool_use` block ahead of each such block, in the order a real
    response would have them (code execution first, then the nested call).

    This slightly overcounts tokens but that's acceptable for compaction triggering.

    Mirrors `pad_tool_messages_for_token_counting`: a count-time-only fixup for
    Anthropic's message-structure validation.
    """
    seen_use_ids: set[str] = set()
    result: list[MessageParam] = []
    for msg in messages:
        content = msg.get("content")
        if msg["role"] != "assistant" or not isinstance(content, list):
            result.append(msg)
            continue

        padded: list[Any] = []
        changed = False
        for block in content:
            if isinstance(block, dict) and (
                block["type"] == "server_tool_use"
                or block["type"] in _SERVER_TOOL_RESULT_TOOL_NAMES
            ):
                caller = block.get("caller")
                source_id = caller.get("tool_id") if caller else None
                if source_id and source_id not in seen_use_ids:
                    seen_use_ids.add(source_id)
                    changed = True
                    padded.append(
                        ServerToolUseBlockParam(
                            type="server_tool_use",
                            id=source_id,
                            name="code_execution",
                            input={},
                        )
                    )
                if block["type"] == "server_tool_use":
                    seen_use_ids.add(block["id"])
                elif block["tool_use_id"] not in seen_use_ids:
                    seen_use_ids.add(block["tool_use_id"])
                    changed = True
                    placeholder = BetaServerToolUseBlockParam(
                        type="server_tool_use",
                        id=block["tool_use_id"],
                        name=_SERVER_TOOL_RESULT_TOOL_NAMES[block["type"]],
                        input={},
                    )
                    if caller:
                        placeholder["caller"] = caller
                    padded.append(placeholder)
            padded.append(block)

        if changed:
            result.append(AssistantMessageParam(role="assistant", content=padded))
        else:
            result.append(msg)

    return result


def neutralize_thinking_for_token_counting(
    messages: list[MessageParam],
) -> list[MessageParam]:
    """Replace thinking/redacted_thinking blocks with text for token counting.

    Anthropic's count_tokens API validates thinking blocks the same way generate
    does, and a block whose signature is empty or altered is rejected several
    ways depending on its text: empty text + empty signature -> "each thinking
    block must contain thinking"; non-empty text + empty signature -> "Invalid
    signature in thinking block"; and any thinking/redacted_thinking block in the
    *latest* assistant message must match the original response's signature or it
    "cannot be modified". An empty signature is the common thread across the
    reported failures.

    None of these invariants hold here. Compaction counts message *subsets*, so
    an older assistant turn becomes the "latest" one and gets the strict signature
    check it escaped in generate; and those blocks may carry empty summary text
    (Claude 4.7+ default `display: "omitted"`) or be reconstructed on a fresh
    process where the verbatim-replay cache is empty (leaving an empty signature).
    For a token estimate we don't need valid signatures — replacing every thinking
    block with equivalent text keeps the approximate token weight while sidestepping
    all of these validations. Redacted blocks carry no readable text to substitute,
    so they're dropped.

    This can slightly undercount reasoning tokens (a summary is shorter than the
    reasoning it stands in for; a dropped redacted block counts as zero), which is
    acceptable: compaction calibrates against generate's real `usage.input_tokens`
    baseline and this priced count typically covers only the delta since that
    baseline, and the compaction threshold has iteration headroom.

    Mirrors `pad_tool_messages_for_token_counting`: a count-time-only fixup for
    Anthropic's message-structure validation.
    """
    result: list[MessageParam] = []
    for msg in messages:
        content = msg.get("content")
        if msg["role"] != "assistant" or not isinstance(content, list):
            result.append(msg)
            continue

        neutralized: list[Any] = []
        changed = False
        for block in content:
            block_type = block.get("type") if isinstance(block, dict) else None
            if block_type == "thinking":
                changed = True
                thinking = block.get("thinking") or ""
                if thinking:
                    neutralized.append(TextBlockParam(type="text", text=thinking))
            elif block_type == "redacted_thinking":
                changed = True
            else:
                neutralized.append(block)

        if not changed:
            result.append(msg)
            continue

        # never emit an empty assistant message (the API rejects it)
        if not neutralized:
            neutralized = [TextBlockParam(type="text", text=NO_CONTENT)]
        result.append(AssistantMessageParam(role="assistant", content=neutralized))

    return result


def model_call_filter(key: JsonValue | None, value: JsonValue) -> JsonValue:
    # remove base64 encoded images
    if (
        key == "source"
        and isinstance(value, dict)
        and value.get("type", None) == "base64"
    ):
        value = copy(value)
        value.update(data=BASE_64_DATA_REMOVED)
    return value


def _content_list(input: str | list[Content]) -> list[Content]:
    if isinstance(input, str):
        blocks = parse_content_with_internal_blocks(input, CONTENT_INTERNAL_TAG)
        return [
            ContentText(text=block.text, internal=block.internal)
            for block in blocks
            if block.text or block.internal is not None
        ] or [ContentText(text="", internal=None)]
    else:
        return input


async def image_block_param(
    image: str, mime_type_hint: str | None = None
) -> ImageBlockParam:
    image = inline_media_data_uri(image, "image", mime_type_hint=mime_type_hint)

    # resolve mime type and base64 content
    media_type = data_uri_mime_type(image) or "image/png"
    image = data_uri_to_base64(image)

    if not is_image_type(media_type):
        raise ValueError(f"Unable to read image of type {media_type}")

    return ImageBlockParam(
        type="image",
        source=dict(type="base64", media_type=cast(Any, media_type), data=image),
    )


def is_image_type(media_type: str) -> bool:
    return media_type in [
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/bmp",
    ]


def anthropic_extra_body_fields() -> list[str]:
    return ["metadata", "service_tier"]
