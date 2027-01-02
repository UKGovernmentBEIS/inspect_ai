import base64
import json
from logging import getLogger
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Literal,
    Tuple,
    Union,
    assert_never,
    cast,
)

from pydantic import BaseModel, Field
from typing_extensions import override

if TYPE_CHECKING:
    from botocore.exceptions import ClientError

from inspect_ai._util._async import current_async_backend
from inspect_ai._util.constants import NO_CONTENT
from inspect_ai._util.content import (
    Content,
    ContentImage,
    ContentReasoning,
    ContentText,
)
from inspect_ai._util.error import PrerequisiteError, pip_dependency_error
from inspect_ai._util.http import is_truncated_aiohttp_payload
from inspect_ai._util.images import inline_media_data
from inspect_ai._util.logger import warn_once
from inspect_ai._util.version import verify_required_version
from inspect_ai.log._samples import set_active_model_event_call
from inspect_ai.model._openai_models import (
    always_reasons_model,
    supports_native_max_reasoning_effort,
)
from inspect_ai.model._reasoning import (
    clamp_reasoning_effort_to_low_medium_high,
    reasoning_to_think_tag,
)
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.tool._tool_call import ToolCall
from inspect_ai.tool._tool_choice import ToolFunction
from inspect_ai.util._json import (
    JSON_SCHEMA_EXTENDED_FIELDS,
    JSONSchema,
    json_schema_dump,
)
from inspect_ai.util._limit import usage_reported

from .._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from .._generate_config import GenerateConfig, ResponseSchema
from .._model import ModelAPI, RetryDecision
from .._model_call import ModelCall, as_error_response
from .._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
    ServedModelUsage,
    StopCategory,
    StopDetails,
    collect_stop_details,
)
from .._stream import (
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_progress,
    report_model_stream_start,
)
from ._bedrock_family import (
    BedrockFamily,
    ClaudeThinking,
    EffortField,
    GPTReasoning,
    NoEffort,
    NovaReasoningConfig,
    bedrock_family,
)
from ._claude import (
    Adaptive,
    AdaptiveOnly,
    Budget,
    ClaudeCapabilities,
    Off,
    Thinking,
    Unset,
    accepted_effort,
    default_max_tokens,
    is_thinking,
    named_claude_capabilities,
    resolve_thinking,
)
from .util import (
    forced_tool_choice_degraded_metadata,
    is_forced_tool_choice,
    model_base_url,
    normalize_stream_arg,
)
from .util.hooks import ConverseHooks, header_recording_config

logger = getLogger(__name__)

# Key under ContentReasoning.internal that carries the base64 of a Converse
# `redactedContent` blob (an opaque, provider-encrypted reasoning trace).
# `internal` is the same carrier the Google provider uses to round-trip
# Gemini's redacted thinking. See `redacted_content_bytes`.
REDACTED_CONTENT_KEY = "bedrock_redacted_content"

# Keys under ContentReasoning.internal for reasoning from a family that signs
# it (Claude): the signature on a thinking block, and a mark on a redacted one.
# Claude rejects a block that is not its own, so only reasoning recorded with
# one of these goes back to it as a reasoning block.
REASONING_SIGNATURE_KEY = "bedrock_reasoning_signature"
SIGNING_FAMILY_KEY = "bedrock_signing_family"

# Lets Claude think again after a tool result when thinking has a budget.
# Adaptive thinking does that without it.
_INTERLEAVED_THINKING_BETA = "interleaved-thinking-2025-05-14"

# Takes `thinking.block_binding` (see `ThinkingBinding`).
_THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"

# Model for Bedrock Converse API (Response)
# generated from: https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/bedrock-runtime/client/converse.html#converse

ConverseRole = Literal["user", "assistant"]
ConverseImageFormat = Literal["png", "jpeg", "gif", "webp"]
ConverseDocumentFormat = Literal[
    "pdf", "csv", "doc", "docx", "xls", "xlsx", "html", "txt", "md"
]
ConverseToolResultStatus = Literal["success", "error"]
ConverseStopReason = Literal[
    "end_turn",
    "tool_use",
    "max_tokens",
    "stop_sequence",
    "guardrail_intervened",
    "content_filtered",
    "malformed_model_output",
    "malformed_tool_use",
    "invalid_query",
    "max_tool_invocations",
    "model_context_window_exceeded",
]
ConverseGuardContentQualifier = Literal["grounding_source", "query", "guard_content"]
ConverseFilterType = Literal[
    "INSULTS", "HATE", "SEXUAL", "VIOLENCE", "MISCONDUCT", "PROMPT_ATTACK"
]
ConverseFilterConfidence = Literal["NONE", "LOW", "MEDIUM", "HIGH"]
ConverseFilterStrength = Literal["NONE", "LOW", "MEDIUM", "HIGH"]


class ConverseImageSource(BaseModel):
    bytes: bytes


class ConverseDocumentSource(BaseModel):
    bytes: bytes


class ConverseImage(BaseModel):
    format: ConverseImageFormat
    source: ConverseImageSource


class ConverseDocument(BaseModel):
    format: ConverseDocumentFormat
    name: str
    source: ConverseDocumentSource


class ConverseToolUse(BaseModel):
    toolUseId: str
    name: str
    input: Union[dict[str, Any], list[Any], int, float, str, bool, None]


class ConverseToolResultContent(BaseModel):
    json_content: Union[dict[str, Any], list[Any], int, float, str, bool, None] = Field(
        default=None, alias="json"
    )
    text: str | None = None
    image: ConverseImage | None = None
    document: ConverseDocument | None = None


class ConverseToolResult(BaseModel):
    toolUseId: str
    content: list[ConverseToolResultContent]
    status: ConverseToolResultStatus


class ConverseGuardContentText(BaseModel):
    text: str
    qualifiers: list[ConverseGuardContentQualifier]


class ConverseGuardContent(BaseModel):
    text: ConverseGuardContentText


class ConverseReasoningText(BaseModel):
    text: str
    signature: str | None = None


class ConverseReasoningContent(BaseModel):
    """A Converse API reasoningContent block.

    `ReasoningContentBlock` is a tagged union: `reasoningText` carries
    plaintext reasoning, `redactedContent` carries an opaque
    provider-encrypted trace with no plaintext to surface (the only shape
    OpenAI's GPT-5.6 family returns on Bedrock), and exactly one is set.
    botocore enforces that on the way out -- setting both raises
    `ParamValidationError` before the request is signed.

    Both members are optional here rather than enforced as a union, because
    this class parses responses as well as building requests: an unrecognised
    response shape must land as an empty block for
    `model_output_from_response` to record as redacted reasoning, not raise.
    Requests are kept valid on the way out instead --
    `converse_reasoning_content` emits exactly one member or None, and
    botocore refuses both members and an empty block alike.
    """

    reasoningText: ConverseReasoningText | None = None
    redactedContent: bytes | None = None


class ConverseCachePoint(BaseModel):
    type: Literal["default"] = "default"


class ConverseMessageContent(BaseModel):
    text: str | None = None
    image: ConverseImage | None = None
    document: ConverseDocument | None = None
    toolUse: ConverseToolUse | None = None
    toolResult: ConverseToolResult | None = None
    guardContent: ConverseGuardContent | None = None
    reasoningContent: ConverseReasoningContent | None = None
    cachePoint: ConverseCachePoint | None = None


class ConverseMessage(BaseModel):
    role: ConverseRole
    content: list[ConverseMessageContent]


class ConverseOutput(BaseModel):
    message: ConverseMessage


class ConverseUsage(BaseModel):
    inputTokens: int
    outputTokens: int
    totalTokens: int
    # absent entirely on some models (e.g. claude-haiku-4-5) when nothing was
    # cached, and reported as 0 on others (e.g. claude-sonnet-4-6)
    cacheReadInputTokens: int | None = None
    cacheWriteInputTokens: int | None = None


class ConverseMetrics(BaseModel):
    latencyMs: int


class ConverseTraceGuardrailFilter(BaseModel):
    type: ConverseFilterType
    confidence: ConverseFilterConfidence
    filterStrength: ConverseFilterStrength
    action: str


class ConverseAdditionalModelResponseFields(BaseModel):
    value: Union[dict[str, Any], list[Any], int, float, str, bool, None]


class ConverseResponse(BaseModel):
    output: ConverseOutput
    stopReason: ConverseStopReason
    usage: ConverseUsage
    metrics: ConverseMetrics
    additionalModelResponseFields: ConverseAdditionalModelResponseFields | None = None
    trace: dict[str, Any] | None = None


# Model for Bedrock Converse API (Request)
# generated from: https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/bedrock-runtime/client/converse.html#converse
class ConverseSource(BaseModel):
    bytes: bytes


class ConverseContent(BaseModel):
    text: str | None = None
    image: ConverseImage | None = None
    document: ConverseDocument | None = None
    toolUse: ConverseToolUse | None = None
    toolResult: ConverseToolResult | None = None
    guardContent: ConverseGuardContent | None = None


class ConverseSystemContent(BaseModel):
    text: str | None = None
    guardContent: ConverseGuardContent | None = None
    cachePoint: ConverseCachePoint | None = None


class ConverseInferenceConfig(BaseModel):
    maxTokens: int | None = None
    temperature: float | None = None
    topP: float | None = None
    stopSequences: list[str] | None = None


class ConverseToolSpec(BaseModel):
    name: str
    description: str | None = None
    inputSchema: (
        Union[dict[str, Any], list[Any], int, float, str, bool, None] | None
    ) = None


class ConverseTool(BaseModel):
    toolSpec: ConverseToolSpec


class ConverseToolCachePoint(BaseModel):
    """A `cachePoint` entry in `toolConfig.tools`.

    Modelled separately from `ConverseTool` rather than making `toolSpec`
    optional, so an ordinary tool entry is still statically guaranteed to
    carry a spec.
    """

    cachePoint: ConverseCachePoint


ConverseToolsEntry = Union[ConverseTool, ConverseToolCachePoint]


class ConverseToolChoice(BaseModel):
    auto: dict[str, Any] | None = None
    any: dict[str, Any] | None = None
    tool: dict[str, str] | None = None


class ConverseToolConfig(BaseModel):
    tools: list[ConverseToolsEntry] | None = None
    toolChoice: ConverseToolChoice | None = None


class ConverseGuardrailConfig(BaseModel):
    guardrailIdentifier: str | None = None
    guardrailVersion: str | None = None
    trace: str | None = None


class ConversePromptVariable(BaseModel):
    text: str


class ConverseClientConverseRequest(BaseModel):
    modelId: str
    messages: list[ConverseMessage]
    system: list[ConverseSystemContent] | None = None
    inferenceConfig: ConverseInferenceConfig | None = None
    toolConfig: ConverseToolConfig | None = None
    guardrailConfig: ConverseGuardrailConfig | None = None
    outputConfig: dict[str, Any] | None = None
    additionalModelRequestFields: (
        Union[dict[str, Any], list[Any], int, float, str, bool, None] | None
    ) = None
    additionalModelResponseFieldPaths: list[str] = []


def _lock_object_additional_properties(schema: JSONSchema) -> None:
    """Set `additionalProperties: false` on object nodes only.

    Bedrock's structured-output grammar compiler requires objects to forbid
    extra properties, but rejects `additionalProperties` on `anyOf` nodes (how
    optional/union fields are expressed). Setting it only on objects keeps
    optional fields working. This matches the object-only handling in the
    OpenAI and Anthropic SDKs; it is done locally here rather than via the
    shared `set_additional_properties_false` (which stamps every node) because
    only Bedrock's compiler is strict enough to reject the looser shape.
    """
    if schema.type == "object" or schema.properties:
        schema.additionalProperties = False
    if schema.items:
        _lock_object_additional_properties(schema.items)
    if schema.properties:
        for prop_schema in schema.properties.values():
            _lock_object_additional_properties(prop_schema)
    if schema.anyOf:
        for any_schema in schema.anyOf:
            _lock_object_additional_properties(any_schema)


def _response_json_schema(response_schema: ResponseSchema) -> dict[str, Any]:
    """Prepare a response schema for Bedrock structured output.

    Bedrock requires objects to forbid additional properties and doesn't
    accept Inspect's extended schema fields.
    """
    schema = response_schema.json_schema.model_copy(deep=True)
    _lock_object_additional_properties(schema)
    return json_schema_dump(schema, exclude=JSON_SCHEMA_EXTENDED_FIELDS)


_BEDROCK_MODEL_LENGTH_MARKERS = (
    "too many input tokens",
    "is too long",
    # input plus max_tokens over Claude's window
    "exceed context limit",
    # input over Nova's window
    "input tokens exceeded",
)

_BEDROCK_CONTENT_FILTER_MARKERS = (
    # Anthropic on Bedrock Converse / ConverseStream (e.g.
    # "Output blocked by content filtering policy")
    "blocked by content filter",
    # Amazon Nova input content-filter deflection (documented ValidationException:
    # "This request has been blocked by our content filters...")
    "blocked by our content filter",
)


def bedrock_error_code(ex: "ClientError") -> str:
    """The AWS error code of a `ClientError`, in shape-name (PascalCase) form.

    A non-streaming error carries the exception shape name
    (`ThrottlingException`). An error delivered on a ConverseStream event
    stream is raised by botocore as an `EventStreamError` (a `ClientError`)
    whose code is the frame's `:exception-type` header — the event union's
    member name, which is lowercase-first (`throttlingException`) — so the
    first letter is upper-cased to make both paths comparable.
    """
    code = str(ex.response.get("Error", {}).get("Code", "") or "")
    return code[:1].upper() + code[1:]


def _bedrock_validation_error_output(
    model_name: str, ex: "ClientError"
) -> ModelOutput | None:
    """Convert a terminal Bedrock ValidationException into a ModelOutput, if recognized.

    Returns None for non-validation errors and ordinary validation errors
    (invalid parameters, malformed schemas, unknown model IDs, etc.) so they
    continue to raise as errors.
    """
    if bedrock_error_code(ex) != "ValidationException":
        return None
    raw_message = str(ex.response.get("Error", {}).get("Message") or "")
    error_message = raw_message.lower()
    if any(marker in error_message for marker in _BEDROCK_MODEL_LENGTH_MARKERS):
        return ModelOutput.from_content(
            model=model_name,
            content=error_message,
            stop_reason="model_length",
        )
    if any(marker in error_message for marker in _BEDROCK_CONTENT_FILTER_MARKERS):
        content = raw_message.strip()
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason="content_filter",
            stop_details=StopDetails(type="refusal", explanation=content),
        )
    return None


class BedrockAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        streaming: bool | Literal["auto"] = "auto",
        **model_args: Any,
    ):
        super().__init__(
            model_name=model_name,
            base_url=model_base_url(base_url, "BEDROCK_BASE_URL"),
            api_key=api_key,
            api_key_vars=[],
            config=config,
        )

        # raise if we are using trio
        if current_async_backend() == "trio":
            raise PrerequisiteError(
                "ERROR: The bedrock provider does not work with the trio async backend."
            )

        # record streaming preference (unset/"auto" uses ConverseStream when
        # the caller passes on_stream to generate; an explicit True/False
        # overrides — see resolve_streaming)
        self.streaming: bool | None = normalize_stream_arg(streaming, "streaming")

        # extract timeout settings from model_args (coerce CLI strings to int);
        # an unset read_timeout is resolved per request (see resolved_read_timeout)
        self.read_timeout: int | None = (
            int(str(model_args.pop("read_timeout")))
            if "read_timeout" in model_args
            else None
        )
        self.connect_timeout: int = int(str(model_args.pop("connect_timeout", 60)))

        # save model_args (filter out inference params that shouldn't go to session.create_client)
        _CLIENT_EXCLUDED_KEYS = {
            "max_tokens",
            "temperature",
            "top_p",
            "top_k",
            "stop_seqs",
            "reasoning_tokens",
            "reasoning_effort",
        }
        self.model_args = {
            k: v for k, v in model_args.items() if k not in _CLIENT_EXCLUDED_KEYS
        }

        # import aiobotocore on demand
        try:
            from aiobotocore.session import get_session

            verify_required_version("Bedrock API", "aiobotocore", "2.18.0")

            # Create a shared session to be used when generating
            self.session = get_session()

            # create time tracker
            self._http_hooks = ConverseHooks(self.session, api=self)

        except ImportError:
            raise pip_dependency_error("Bedrock API", ["aiobotocore"])

    @override
    def connection_key(self) -> str:
        return self.model_name

    def resolved_read_timeout(self, config: GenerateConfig) -> int:
        """Read timeout for the Bedrock client.

        Resolved per request, like `max_tokens`, so it follows the request's
        size and a family registered after construction.
        """
        if self.read_timeout is not None:
            return self.read_timeout
        family = self.family()
        if family.long_read_timeout is not None and (config.max_tokens or 0) > 4096:
            return family.long_read_timeout
        return family.read_timeout

    @override
    def max_tokens(self) -> int | None:
        return self.family().max_tokens

    @override
    def max_tokens_for_config(self, config: GenerateConfig) -> int | None:
        """Claude gets the anthropic provider's default, sized for its thinking.

        The 2048 fallback cut off thinking and long tool calls. Sizes follow
        the thinking this provider sends (see `claude_thinking`).
        """
        caps = self.claude_capabilities()
        if caps is None:
            return None
        return default_max_tokens(caps, config, self.claude_thinking(caps, config))

    # Bedrock returns AWS-specific error codes; the throttling-family codes
    # are documented as the 429 equivalent and indicate true capacity
    # throttling. The infra-family codes (RequestTimeout, ServiceUnavailable)
    # are retryable but represent AWS-side issues, not client over-saturation —
    # so they're classified as transient (pause scale-up, don't scale down).
    _BEDROCK_THROTTLE_CODES = frozenset(
        [
            "ThrottlingException",
            "RequestLimitExceeded",
            "Throttling",
            "RequestThrottled",
            "TooManyRequestsException",
            "ProvisionedThroughputExceededException",
        ]
    )
    _BEDROCK_TRANSIENT_CODES = frozenset(
        [
            "TransactionInProgressException",
            "RequestTimeout",
            "ServiceUnavailable",
            "ServiceUnavailableException",
            # stream-only (ConverseStream error event, HTTP 424); AWS documents
            # it as "Retry your request."
            "ModelStreamErrorException",
        ]
    )

    @override
    def should_retry(self, ex: Exception) -> bool | RetryDecision:
        from botocore.exceptions import ClientError

        from .util.botocore_retry import BOTOCORE_TRANSPORT_ERRORS

        if isinstance(ex, ClientError):
            error_code = bedrock_error_code(ex)
            if error_code in self._BEDROCK_THROTTLE_CODES:
                # AWS doesn't include Retry-After on ThrottlingException.
                return RetryDecision.rate_limit()
            if error_code in self._BEDROCK_TRANSIENT_CODES:
                return RetryDecision.transient()
        elif isinstance(ex, (*BOTOCORE_TRANSPORT_ERRORS, BedrockStreamEndedError)):
            return RetryDecision.transient()
        elif is_truncated_aiohttp_payload(ex):
            # a stream cut off part-way through its body on aiobotocore's
            # aiohttp transport, which botocore does not wrap or retry
            return RetryDecision.transient()
        return RetryDecision.no()

    @override
    def collapse_user_messages(self) -> bool:
        return True

    @override
    def collapse_assistant_messages(self) -> bool:
        return True

    @override
    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup.

        Bedrock model names use the format: provider.model-name-version:variant
        e.g., anthropic.claude-3-5-sonnet-20241022-v2:0, optionally with a
        cross-region inference profile prefix (us., eu., global., ...)

        Returns the canonical format: provider/model-name
        e.g., anthropic/claude-3-5-sonnet-20241022
        """
        return _bedrock_canonical_name(self.model_name)

    @override
    def served_model_usage(self, output: ModelOutput) -> list[ServedModelUsage] | None:
        # a prompt router serves a request with one of its models, reported
        # as the output model (see model_output_from_response)
        if output.usage is None or output.model == self.model_name:
            return None
        model_id = output.model.split("/")[-1]
        return [ServedModelUsage(_bedrock_canonical_name(model_id), output.usage)]

    @override
    def is_auth_failure(self, ex: Exception) -> bool:
        from botocore.exceptions import ClientError

        if isinstance(ex, ClientError):
            return bedrock_error_code(ex) in [
                "UnrecognizedClientException",
                "ExpiredTokenException",
                "InvalidSignatureException",
            ]
        return False

    def family(self) -> BedrockFamily:
        """What the model's family supports over Converse."""
        return bedrock_family(self.model_family())

    def cache_prompt_enabled(self, config: GenerateConfig) -> bool:
        # "auto" and None both mean enabled, matching anthropic.py
        cache_prompt = (
            config.cache_prompt if isinstance(config.cache_prompt, bool) else True
        )
        return cache_prompt and self.family().prompt_cache

    def claude_capabilities(self) -> ClaudeCapabilities | None:
        """What the model supports, if it is Claude."""
        if not isinstance(self.family().effort, ClaudeThinking):
            return None
        return named_claude_capabilities(self.model_family())

    def claude_thinking(
        self,
        caps: ClaudeCapabilities,
        config: GenerateConfig,
        forced_tool_choice: bool = False,
    ) -> Thinking:
        """The native anthropic provider's thinking decision, less what this provider doesn't send.

        Two budgets Converse would reject are not sent, and a warning says
        so: any budget on a request that forces a tool, and one that comes
        from `reasoning_effort` and is not below `max_tokens`.
        """
        thinking = resolve_thinking(caps, config)
        match thinking:
            case Budget() if isinstance(caps.thinking, AdaptiveOnly):
                # the model rejects a budget (the native provider raises)
                effort = accepted_effort(caps, config.effort)
                return Adaptive("high" if effort is None else effort)
            case Budget() if forced_tool_choice:
                # a budget rejects forced tool choice (400). Adaptive thinking
                # accepts it, and the model then skips thinking for the turn
                warn_once(
                    logger,
                    f"bedrock model '{self.model_name}' does not support a "
                    "thinking budget with a forced tool choice (tool_choice "
                    "'any' or a specific tool); requests that force a tool "
                    "are sent without thinking.",
                )
                return Unset()
            case Budget(tokens=tokens) if (
                config.reasoning_tokens is None
                and config.max_tokens is not None
                and tokens >= config.max_tokens
            ):
                # Converse rejects a budget that is not below `max_tokens`
                # unless the request has the interleaved thinking beta. Not
                # every model takes the beta, so a budget from
                # `reasoning_effort` is left out for all of them alike.
                warn_once(
                    logger,
                    f"bedrock model '{self.model_name}': reasoning_effort="
                    f"'{config.reasoning_effort}' asks for a thinking budget "
                    f"of {tokens} tokens, which must be less than max_tokens "
                    f"({config.max_tokens}); ignoring reasoning_effort. Lower "
                    "reasoning_effort, set reasoning_tokens, or raise "
                    "max_tokens if the model allows more.",
                )
                return Unset()
            case Off():
                # `reasoning_effort="none"` does not turn thinking off here
                return Unset()
            case _:
                return thinking

    def resolved_tool_choice(self, tool_choice: ToolChoice) -> ToolChoice:
        """Mirrors `resolved_tool_choice` in the native anthropic provider."""
        caps = self.claude_capabilities()
        if (
            is_forced_tool_choice(tool_choice)
            and caps is not None
            and not caps.forced_tool_choice
        ):
            warn_once(
                logger,
                f"bedrock model '{self.model_name}' does not support forced "
                "tool choice (tool_choice 'any' or a specific tool returns a "
                "400 error); using tool_choice 'auto' instead.",
            )
            return "auto"
        return tool_choice

    def resolve_streaming(self, config: GenerateConfig) -> bool:
        """Whether to use the ConverseStream API for this generate call.

        An explicit `streaming` model arg wins; when unset ("auto"), stream
        when the caller passed `on_stream` to `Model.generate()`. Auto mode
        declines to stream requests carrying a `response_schema`: structured
        output (`output_config.format`) under ConverseStream is unverified,
        and a display-only `on_stream` request must not risk degrading
        results (an explicit `streaming=true` opt-in still streams).
        """
        if self.streaming is not None:
            return self.streaming
        return model_stream_requested() and config.response_schema is None

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        from botocore.exceptions import ClientError

        # The bedrock client
        with self._http_hooks.request() as request_id:
            async with self.session.create_client(
                service_name="bedrock-runtime",
                endpoint_url=self.base_url,
                config=header_recording_config(
                    read_timeout=self.resolved_read_timeout(config),
                    connect_timeout=self.connect_timeout,
                    retries=dict(mode="adaptive"),
                    user_agent_extra=self._http_hooks.user_agent_extra(request_id),
                ),
                **self.model_args,
            ) as client:
                # Process the tools
                resolved_tools = converse_tools(tools)
                tool_config = None
                tool_choice_degraded = False
                forced_tool_choice = False
                if resolved_tools is not None:
                    resolved_choice = self.resolved_tool_choice(tool_choice)
                    tool_choice_degraded = resolved_choice != tool_choice
                    forced_tool_choice = is_forced_tool_choice(resolved_choice)
                    choice = converse_tool_choice(resolved_choice)
                    tool_config = ConverseToolConfig(
                        tools=resolved_tools, toolChoice=choice
                    )

                # Resolve the input messages into converse messages
                family = self.family()
                system, messages = await converse_messages(
                    input, emulate_reasoning=family.unsigned_reasoning_as_text
                )

                if self.cache_prompt_enabled(config):
                    add_cache_points(
                        system,
                        messages,
                        tool_config,
                        tools_supported=family.cache_tools,
                    )

                # Some families take no sampling parameters. Claude 4.7+ runs
                # adaptive-thinking-only and rejects them; other thinking-enabled
                # Claude models reject them while thinking is on. See issues
                # #3765, #3766.
                caps = self.claude_capabilities()
                forbid_sampling_params = not family.sampling_params or (
                    caps is not None
                    and (
                        not caps.sampling_params
                        or is_thinking(
                            self.claude_thinking(caps, config, forced_tool_choice)
                        )
                    )
                )

                # additional model request fields
                additionalModelRequestFields = self._additional_model_request_fields(
                    config, forbid_sampling_params
                )
                reasoning_cfg = self.reasoning_config(config, forced_tool_choice)
                additionalModelRequestFields = (
                    additionalModelRequestFields | reasoning_cfg
                )

                # Nova with reasoning at "high" effort requires maxTokens to be unset.
                # Lower effort levels ("low", "medium") still accept maxTokens, so we
                # must only omit it for the "high" case. See issue #3767.
                nova_high_effort_reasoning = (
                    isinstance(family.effort, NovaReasoningConfig)
                    and reasoning_cfg.get("reasoningConfig", {}).get(
                        "maxReasoningEffort"
                    )
                    == "high"
                )

                if forbid_sampling_params and config.temperature is not None:
                    warn_once(logger, self._sampling_param_warning("temperature"))
                    inference_temperature: float | None = None
                else:
                    inference_temperature = config.temperature

                if forbid_sampling_params and config.top_p is not None:
                    warn_once(logger, self._sampling_param_warning("top_p"))
                    inference_top_p: float | None = None
                else:
                    inference_top_p = config.top_p

                stop_seqs = config.stop_seqs
                if stop_seqs is not None and not family.stop_seqs:
                    warn_once(logger, self._converse_param_warning("stop_seqs"))
                    stop_seqs = None

                # Make the request
                request = ConverseClientConverseRequest(
                    modelId=self.model_name,
                    messages=messages,
                    system=system,
                    inferenceConfig=ConverseInferenceConfig(
                        maxTokens=None
                        if nova_high_effort_reasoning
                        else config.max_tokens,
                        temperature=inference_temperature,
                        topP=inference_top_p,
                        stopSequences=stop_seqs,
                    ),
                    additionalModelRequestFields=additionalModelRequestFields,
                    toolConfig=tool_config,
                    outputConfig=self._converse_output_config(config),
                )

                streaming = self.resolve_streaming(config)

                model_call = set_active_model_event_call(
                    # "stream" marks use of the ConverseStream operation (it is
                    # not a request field on either operation)
                    request=replace_bytes_with_placeholder(
                        request.model_dump(exclude_none=True)
                        | ({"stream": True} if streaming else {}),
                    ),
                )

                progress = _StreamProgress()
                try:
                    # Process the response
                    response: dict[str, Any] | None = None
                    converse_response: ConverseResponse | None = None
                    if streaming:
                        try:
                            stream_response = await client.converse_stream(
                                **request.model_dump(exclude_none=True)
                            )
                            converse_response = await converse_response_from_stream(
                                stream_response["stream"], progress
                            )
                            # exclude_none keeps the logged shape consistent
                            # with the raw boto response of a non-streamed call
                            response = converse_response.model_dump(exclude_none=True)
                        except ClientError as ex:
                            # ConverseStream needs the separate
                            # bedrock:InvokeModelWithResponseStream permission;
                            # when streaming was enabled by on_stream alone, a
                            # display-only request must not fail a generate that
                            # succeeds without streaming — retry non-streamed
                            # (an explicit streaming=true opt-in still fails loudly)
                            if (
                                self.streaming is None
                                and bedrock_error_code(ex) == "AccessDeniedException"
                            ):
                                warn_once(
                                    logger,
                                    f"bedrock model '{self.model_name}': access "
                                    "denied for ConverseStream; retrying without "
                                    "streaming (on_stream events will not be "
                                    "delivered). Grant "
                                    "bedrock:InvokeModelWithResponseStream or "
                                    "pass -M streaming=false.",
                                )
                                self._http_hooks.restart_request(request_id)
                                model_call = set_active_model_event_call(
                                    request=replace_bytes_with_placeholder(
                                        request.model_dump(exclude_none=True)
                                    ),
                                )
                            else:
                                raise
                    if converse_response is None or response is None:
                        response = await client.converse(
                            **request.model_dump(exclude_none=True)
                        )
                        converse_response = ConverseResponse(**response)

                    # `redactedContent` is a blob, so an encrypted reasoning
                    # trace can be arbitrary bytes; recording it raw fails the
                    # log's utf-8 serialization. The bytes replay from
                    # ContentReasoning.internal, which is built from
                    # `converse_response` above, so placeholdering them here
                    # costs nothing (matches the request side).
                    model_call.set_response(
                        replace_bytes_with_placeholder(response),
                        self._http_hooks.end_request(request_id),
                    )

                except ClientError as ex:
                    model_call.set_error(
                        as_error_response(ex.response),
                        self._http_hooks.end_request(request_id),
                    )
                    # Look for an explicit validation exception
                    if bedrock_error_code(ex) == "ValidationException":
                        converted = _bedrock_validation_error_output(
                            self.model_name, ex
                        )
                        if converted is not None:
                            return progress.settle(converted), model_call
                        return ex, model_call
                    else:
                        raise ex

        # create a model output from the response
        output = model_output_from_response(
            self.model_name,
            converse_response,
            tools,
            signs_reasoning=self.family().unsigned_reasoning_as_text,
        )

        if tool_choice_degraded:
            output.metadata = (
                output.metadata or {}
            ) | forced_tool_choice_degraded_metadata(tool_choice)

        # return
        return output, model_call

    def _sampling_param_warning(self, parameter: str) -> str:
        if not self.family().sampling_params:
            return self._converse_param_warning(parameter)
        return (
            f"bedrock model '{self.model_name}' does not support the "
            f"'{parameter}' parameter (thinking is on, or the model thinks "
            "adaptively only); ignoring it."
        )

    def _converse_param_warning(self, parameter: str) -> str:
        return (
            f"bedrock model '{self.model_name}' does not support the "
            f"'{parameter}' parameter over the Converse API; ignoring it."
        )

    def _additional_model_request_fields(
        self, config: GenerateConfig, forbid_sampling_params: bool
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {}

        if config.top_k:
            if forbid_sampling_params:
                warn_once(logger, self._sampling_param_warning("top_k"))
            elif self.family().top_k == "inference_config":
                fields["inferenceConfig"] = {"topK": config.top_k}
            else:
                fields["top_k"] = config.top_k

        if config.response_schema is not None:
            schema_format = self._output_config_format(config)
            if schema_format is not None:
                fields.setdefault("output_config", {})["format"] = schema_format
            elif self.family().response_schema is None:
                warn_once(
                    logger,
                    f"bedrock model '{self.model_name}' does not support "
                    "structured output (response_schema); ignoring it.",
                )

        return fields

    def _output_config_format(self, config: GenerateConfig) -> dict[str, Any] | None:
        """Build `output_config.format` from `config.response_schema`.

        Claude on Bedrock honours `output_config.format`, the Converse-API
        analogue of the native Anthropic provider's `output_format`. Other
        Bedrock models don't support it, so None is returned for them (and for
        a config carrying no schema) and the caller warns rather than silently
        dropping the user's schema.

        `output_config` is also where reasoning writes `effort`, and the two
        field dicts are combined with a shallow union in `generate()`. Both
        producers therefore emit the format entry so that neither wins the
        union at the other's expense. See issue #4097 and PR #4020.
        """
        if (
            config.response_schema is None
            or self.family().response_schema != "output_config"
        ):
            return None

        return {
            "type": "json_schema",
            "schema": _response_json_schema(config.response_schema),
        }

    def _converse_output_config(self, config: GenerateConfig) -> dict[str, Any] | None:
        """Build the Converse API's top-level `outputConfig` for Ergo.

        Ergo accepts Claude's `output_config.format` but ignores it and
        returns free text; it honours Converse's own `outputConfig.textFormat`,
        which carries the schema as a JSON string. Returns None for other
        models and for a config carrying no schema. Raises PrerequisiteError if
        the installed botocore predates `outputConfig`.
        """
        response_schema = config.response_schema
        if response_schema is None or self.family().response_schema != "text_format":
            return None
        # older botocore rejects outputConfig as an unknown parameter
        verify_required_version("Structured output for Ergo", "botocore", "1.42.42")

        json_schema: dict[str, Any] = {
            "name": response_schema.name,
            "schema": json.dumps(_response_json_schema(response_schema)),
        }
        if response_schema.description is not None:
            json_schema["description"] = response_schema.description
        return {
            "textFormat": {
                "type": "json_schema",
                "structure": {"jsonSchema": json_schema},
            }
        }

    def reasoning_config(
        self, config: GenerateConfig, forced_tool_choice: bool = False
    ) -> dict[str, Any]:
        effort = self.family().effort
        match effort:
            case ClaudeThinking():
                caps = self.claude_capabilities()
                assert caps is not None
                return self._claude_reasoning_config(caps, config, forced_tool_choice)
            case EffortField():
                level = clamp_reasoning_effort_to_low_medium_high(
                    config.reasoning_effort
                )
                return {} if level is None else {"reasoning_effort": level}
            case GPTReasoning():
                return self._gpt_reasoning_config(config)
            case NovaReasoningConfig():
                level = clamp_reasoning_effort_to_low_medium_high(
                    config.reasoning_effort
                )
                if level is None:
                    return {}
                return {
                    "reasoningConfig": {"type": "enabled", "maxReasoningEffort": level}
                }
            case NoEffort(warning=warning, honors_none=honors_none):
                ignored = config.reasoning_effort is not None and not (
                    honors_none and config.reasoning_effort == "none"
                )
                if ignored:
                    warn_once(logger, warning.format(model=self.model_name))
                return {}
            case _:
                assert_never(effort)

    def _gpt_reasoning_config(self, config: GenerateConfig) -> dict[str, Any]:
        """The `reasoning.effort` field for an OpenAI GPT model.

        Converse takes the levels the OpenAI API does for each model, apart
        from `minimal`, which it rejects for every GPT model it serves.
        """
        level = config.reasoning_effort
        family = self.model_family()
        if level is None:
            return {}
        if level == "none" and always_reasons_model(family):
            warn_once(
                logger,
                f"bedrock model '{self.model_name}' always reasons, so "
                "reasoning_effort='none' is ignored and the model's default applies.",
            )
            return {}
        if level == "minimal":
            level = "low"
        elif level == "max" and not supports_native_max_reasoning_effort(family):
            level = "xhigh"
        return {"reasoning": {"effort": level}}

    def _claude_reasoning_config(
        self, caps: ClaudeCapabilities, config: GenerateConfig, forced_tool_choice: bool
    ) -> dict[str, Any]:
        """Build the Claude `additionalModelRequestFields` for thinking + effort.

        Whenever an `output_config` is emitted it also carries the structured
        output `format`, since `output_config` is shared with
        `_additional_model_request_fields` and the two are shallow-merged.

        The wrapper key is `"thinking"` (not `"reasoning_config"`).
        AWS Bedrock's Anthropic passthrough expects `"thinking"`; the prior
        `"reasoning_config"` wrapper was silently ignored. See issue #3765.
        """
        fields: dict[str, Any] = {}

        # effort (the effort adaptive thinking runs at replaces it)
        effort = accepted_effort(caps, config.effort)

        thinking = self.claude_thinking(caps, config, forced_tool_choice)
        match thinking:
            case Adaptive(effort=adaptive):
                fields["thinking"] = {"type": "adaptive"}
                effort = adaptive
            case Budget(tokens=tokens):
                fields["thinking"] = {"type": "enabled", "budget_tokens": tokens}
                if caps.interleaved_thinking:
                    fields["anthropic_beta"] = [_INTERLEAVED_THINKING_BETA]
            case Off() | Unset():
                pass
            case _:
                assert_never(thinking)

        if caps.binding is not None and caps.binding.on_bedrock:
            # the provider sends signed thinking blocks back, and a solver may
            # have edited the history before one. These releases think
            # adaptively when the field is omitted, so stating it changes
            # nothing else. Bedrock takes the setting with adaptive thinking
            # only.
            bound = fields.setdefault("thinking", {"type": "adaptive"})
            if bound["type"] == "adaptive":
                bound["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
                fields["anthropic_beta"] = [_THINKING_BINDING_BETA]

        if effort is not None:
            fields["output_config"] = {"effort": effort}
            schema_format = self._output_config_format(config)
            if schema_format is not None:
                fields["output_config"]["format"] = schema_format

        return fields


class BedrockStreamEndedError(RuntimeError):
    """A ConverseStream response ended early.

    A well-formed stream delivers `messageStop` and then a `metadata` event
    with its usage. One that ends without either was cut short by the server
    or the connection, so `BedrockAPI.should_retry` retries it as transient.
    A stream missing only its usage already delivered a complete answer, so
    the retry generates (and bills) that answer again.
    """


class _StreamProgress:
    """What a stream delivered before it ended or failed.

    `converse_response_from_stream` records whether any output arrived, the
    last usage reported and the model a prompt router invoked, so that
    `generate()` can settle an error it converts from a failed stream.
    """

    def __init__(self) -> None:
        self.output = False
        self.usage: ConverseUsage | None = None
        self.model: str | None = None

    def settle(self, converted: ModelOutput) -> ModelOutput:
        """Give an output converted from an error the stream's usage and label.

        The output carries the usage the stream reported before the error,
        attributed to the model a prompt router invoked when it named one. It
        is a rejection when nothing (no output, no reported usage) came first.
        """
        usage = _converse_model_usage(self.usage) if self.usage is not None else None
        converted.usage = usage
        converted._rejection = not self.output and not usage_reported(usage)
        if self.model is not None:
            converted.model = self.model
            for choice in converted.choices:
                choice.message.model = self.model
        return converted


class _StreamContentBlock:
    """Accumulated state for one streamed content block."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.signature: list[str] = []
        self.redacted_content: list[bytes] = []
        self.tool_use_id: str | None = None
        self.tool_name: str | None = None
        self.tool_input: list[str] = []


async def converse_response_from_stream(
    stream: AsyncIterator[dict[str, Any]],
    progress: _StreamProgress | None = None,
) -> ConverseResponse:
    """Consume a ConverseStream event stream into a Converse response.

    Reports each event once to the model layer's stream observer
    (`inspect_ai.model._stream`), which fans out to the caller's `on_stream`
    callback and the pending event's progress record. Content blocks
    accumulate by `contentBlockIndex` (tool-use input arrives as partial-JSON
    string fragments, parsed once the stream completes; redacted-reasoning
    and reasoning-signature deltas accumulate into the block's
    `redactedContent` and `signature`, so both paths yield the same response
    model). Each block yields one `reasoningContent` union member, never both.
    Usage, metrics, and any guardrail trace arrive on the trailing
    `metadata` event. Exception members of the event union never arrive here
    as events: botocore raises them from the iterator as `EventStreamError`
    (a `ClientError`) whose code is the member name — see
    `bedrock_error_code` for how retry classification reconciles that with
    the non-streaming codes. Content deltas are gated on
    `model_stream_requested()` (see `report_model_stream_delta`); the
    usage/heartbeat progress channel runs regardless. `progress`, when given,
    records what arrived, for an error that ends the stream.
    """
    report_model_stream_start()
    progress = progress if progress is not None else _StreamProgress()
    blocks: dict[int, _StreamContentBlock] = {}
    role: ConverseRole = "assistant"
    stop_reason: ConverseStopReason | None = None
    additional_fields: Any | None = None
    latency_ms: int | None = None
    trace: dict[str, Any] | None = None

    async for event in stream:
        if "messageStart" in event:
            role = event["messageStart"].get("role", "assistant")
            report_model_stream_progress()
        elif "contentBlockStart" in event:
            progress.output = True
            index = event["contentBlockStart"].get("contentBlockIndex", 0)
            block = blocks.setdefault(index, _StreamContentBlock())
            tool_use = (event["contentBlockStart"].get("start") or {}).get("toolUse")
            if tool_use is not None:
                block.tool_use_id = tool_use.get("toolUseId")
                block.tool_name = tool_use.get("name")
            report_model_stream_progress()
        elif "contentBlockDelta" in event:
            progress.output = True
            index = event["contentBlockDelta"].get("contentBlockIndex", 0)
            block = blocks.setdefault(index, _StreamContentBlock())
            delta = event["contentBlockDelta"].get("delta") or {}
            reasoning_delta = delta.get("reasoningContent") or {}
            text = delta.get("text")
            reasoning = reasoning_delta.get("text")
            redacted = reasoning_delta.get("redactedContent")
            signature = reasoning_delta.get("signature")
            tool_input = (delta.get("toolUse") or {}).get("input")
            if text:
                block.text.append(text)
            elif reasoning:
                block.reasoning.append(reasoning)
            elif signature:
                block.signature.append(signature)
            elif redacted:
                block.redacted_content.append(redacted)
            elif tool_input:
                block.tool_input.append(tool_input)
            if not model_stream_requested() or not (text or reasoning or tool_input):
                # bare heartbeat: no on_stream consumer to report deltas to
                # (see report_model_stream_delta), or a delta with no
                # reportable content (e.g. reasoning signature/
                # redacted-content or citation deltas)
                report_model_stream_progress()
            elif text:
                await report_model_stream_delta(StreamTextEvent(text=text))
            elif reasoning:
                await report_model_stream_delta(
                    StreamReasoningEvent(reasoning=reasoning)
                )
            elif tool_input:
                await report_model_stream_delta(
                    StreamToolCallEvent(
                        id=block.tool_use_id,
                        function=block.tool_name,
                        arguments=tool_input,
                    )
                )
        elif "messageStop" in event:
            stop_reason = event["messageStop"].get("stopReason")
            additional_fields = event["messageStop"].get(
                "additionalModelResponseFields"
            )
            report_model_stream_progress()
        elif "metadata" in event:
            metadata = event["metadata"]
            event_usage = metadata.get("usage")
            if event_usage is not None:
                input_tokens = event_usage.get("inputTokens", 0)
                output_tokens = event_usage.get("outputTokens", 0)
                reported = ConverseUsage(
                    inputTokens=input_tokens,
                    outputTokens=output_tokens,
                    totalTokens=event_usage.get(
                        "totalTokens", input_tokens + output_tokens
                    ),
                    cacheReadInputTokens=event_usage.get("cacheReadInputTokens"),
                    cacheWriteInputTokens=event_usage.get("cacheWriteInputTokens"),
                )
                # a later update without usage does not erase reported usage
                if progress.usage is None or usage_reported(
                    _converse_model_usage(reported)
                ):
                    progress.usage = reported
            metrics = metadata.get("metrics")
            if metrics is not None:
                latency_ms = metrics.get("latencyMs")
            if metadata.get("trace") is not None:
                trace = metadata["trace"]
                progress.model = _prompt_router_model(trace)
            report_model_stream_progress(
                progress.usage.outputTokens if progress.usage is not None else None
            )

    if stop_reason is None:
        raise BedrockStreamEndedError(
            "Streaming response ended without delivering a stop reason."
        )
    usage = progress.usage
    if usage is None:
        # the metadata event trails messageStop on every well-formed stream;
        # fabricating zero usage here would silently under-count tokens
        raise BedrockStreamEndedError(
            "Streaming response ended without delivering usage."
        )

    content: list[ConverseMessageContent] = []
    for index in sorted(blocks):
        block = blocks[index]
        if block.tool_use_id is not None:
            tool_input_json = "".join(block.tool_input)
            try:
                parsed_input = json.loads(tool_input_json) if tool_input_json else {}
            except json.JSONDecodeError:
                logger.warning(
                    "bedrock: streamed tool use input was not valid JSON "
                    f"(tool: {block.tool_name})"
                )
                parsed_input = {}
            content.append(
                ConverseMessageContent(
                    toolUse=ConverseToolUse(
                        toolUseId=block.tool_use_id,
                        name=block.tool_name or "",
                        input=parsed_input,
                    )
                )
            )
        elif block.reasoning or block.signature:
            content.append(
                ConverseMessageContent(
                    reasoningContent=ConverseReasoningContent(
                        reasoningText=ConverseReasoningText(
                            text="".join(block.reasoning),
                            signature="".join(block.signature) or None,
                        )
                    )
                )
            )
        elif block.redacted_content:
            content.append(
                ConverseMessageContent(
                    reasoningContent=ConverseReasoningContent(
                        redactedContent=b"".join(block.redacted_content)
                    )
                )
            )
        elif block.text:
            content.append(ConverseMessageContent(text="".join(block.text)))

    return ConverseResponse(
        output=ConverseOutput(message=ConverseMessage(role=role, content=content)),
        stopReason=stop_reason,
        usage=usage,
        metrics=ConverseMetrics(latencyMs=latency_ms or 0),
        additionalModelResponseFields=additional_fields,
        trace=trace,
    )


async def converse_messages(
    messages: list[ChatMessage], emulate_reasoning: bool = False
) -> Tuple[list[ConverseSystemContent] | None, list[ConverseMessage]]:
    # Split up system messages and input messages
    system_messages: list[ChatMessage] = []
    non_system_messages: list[ChatMessage] = []
    for message in messages:
        if message.role == "system":
            system_messages.append(message)
        else:
            non_system_messages.append(message)

    # input messages
    non_system: list[ConverseMessage] = await as_converse_chat_messages(
        non_system_messages, emulate_reasoning
    )

    # system messages
    system: list[ConverseSystemContent] = as_converse_system_messages(system_messages)

    return system if len(system) > 0 else None, non_system


def add_cache_points(
    system: list[ConverseSystemContent] | None,
    messages: list[ConverseMessage],
    tool_config: ConverseToolConfig | None,
    *,
    tools_supported: bool,
) -> None:
    """Mark the cacheable prefixes of a Converse request.

    Emits up to three `cachePoint` blocks, against Bedrock's limit of four for
    Claude (a fifth is a hard ValidationException):

    1. End of `system` — the static prefix. Converse renders
       `tools` -> `system` -> `messages`, so this covers the tool definitions
       too; tools only need their own point when there is no system prompt.
    2. End of the penultimate message — a lookback point that still hits when
       the final message differs between otherwise-identical requests (RAG,
       scorers, approvers, branching evals). Mirrors
       `add_lookback_cache_control` in the native anthropic provider.
    3. End of the final message — so the next turn of an agent loop reads the
       whole history instead of re-paying for this turn. The native provider
       gets this from top-level automatic caching, which Bedrock doesn't
       support; on Converse we can place it explicitly.

    Points go at message boundaries, never between content blocks, so a
    parallel tool-call turn's `toolResult` group is never split. A message
    that ends in a reasoning block gets none: Converse rejects a cache point
    after one.
    """

    def mark(message: ConverseMessage) -> None:
        if message.content[-1].reasoningContent is None:
            message.content.append(
                ConverseMessageContent(cachePoint=ConverseCachePoint())
            )

    if system:
        system.append(ConverseSystemContent(cachePoint=ConverseCachePoint()))
    elif tools_supported and tool_config is not None and tool_config.tools:
        # Nova rejects a cachePoint inside toolConfig.tools outright
        # ("Malformed input request: #/toolConfig/tools/0"), hence the gate.
        tool_config.tools.append(
            ConverseToolCachePoint(cachePoint=ConverseCachePoint())
        )

    # With a single message there is no earlier request whose cache this could
    # serve, and that message is the volatile part (a per-sample question or
    # document), so caching it would pay a write premium that is never read.
    if len(messages) >= 2:
        mark(messages[-2])
        mark(messages[-1])


def _bedrock_canonical_name(name: str) -> str:
    """Model info database name for a Bedrock model id."""
    from ._litellm_proxy_names import strip_bedrock_cross_region

    provider: str | None = None
    name = strip_bedrock_cross_region(name)

    # Extract provider prefix (e.g., "anthropic." or "meta.")
    if "." in name:
        provider, name = name.split(".", 1)

    # Strip variant suffix (e.g., ":0")
    if ":" in name:
        name = name.split(":")[0]

    # Strip version suffix like -v1, -v2
    if name.endswith(("-v1", "-v2", "-v3")):
        name = name[:-3]

    # Return with provider prefix for database lookup
    return f"{provider}/{name}" if provider else name


def model_output_from_response(
    model: str,
    response: ConverseResponse,
    tools: list[ToolInfo],
    signs_reasoning: bool = False,
) -> ModelOutput:
    """Convert a Converse response to a model output.

    `signs_reasoning` says the model's family signs its reasoning (see
    `BedrockFamily.unsigned_reasoning_as_text`), so each reasoning block is
    recorded as one that can go back to that family.
    """
    # extract content and tool calls
    content: list[Content] = []
    tool_calls: list[ToolCall] = []

    # process the content in the response message
    for c in response.output.message.content:
        if c.text is not None:
            content.append(ContentText(type="text", text=c.text))
        elif c.image is not None:
            base64_image = base64.b64encode(c.image.source.bytes).decode("utf-8")
            content.append(
                ContentImage(image=f"data:image/{c.image.format};base64,{base64_image}")
            )
        elif c.toolUse is not None:
            tool_calls.append(
                ToolCall(
                    id=c.toolUse.toolUseId,
                    function=c.toolUse.name,
                    arguments=cast(dict[str, Any], c.toolUse.input or {}),
                )
            )
        elif c.reasoningContent is not None:
            reasoning_text = c.reasoningContent.reasoningText
            redacted_content = c.reasoningContent.redactedContent
            if reasoning_text is None and redacted_content is None:
                # An unmodeled reasoningContent shape. Recording it as
                # redacted beats raising: crashing on an unrecognised
                # reasoning shape is the bug this branch exists to fix.
                warn_once(
                    logger,
                    "bedrock: reasoningContent block carried neither "
                    "reasoningText nor redactedContent; recording it as "
                    "redacted reasoning.",
                )
            content.append(
                ContentReasoning(
                    reasoning=reasoning_text.text if reasoning_text is not None else "",
                    # no plaintext means the whole trace is redacted
                    redacted=reasoning_text is None,
                    # the bytes and the signature are opaque but must go back
                    # verbatim on the next turn, so carry them (see
                    # converse_reasoning_content and signed_reasoning_content)
                    internal=(
                        {
                            REDACTED_CONTENT_KEY: base64.b64encode(
                                redacted_content
                            ).decode()
                        }
                        | ({SIGNING_FAMILY_KEY: True} if signs_reasoning else {})
                        if redacted_content is not None
                        else {REASONING_SIGNATURE_KEY: reasoning_text.signature}
                        if signs_reasoning
                        and reasoning_text is not None
                        and reasoning_text.signature
                        else None
                    ),
                )
            )
        else:
            raise ValueError("Unexpected message response in Bedrock provider")

    model = _prompt_router_model(response.trace) or model

    # resolve choice
    choice = ChatCompletionChoice(
        message=ChatMessageAssistant(
            content=content, tool_calls=tool_calls, model=model, source="generate"
        ),
        stop_reason=message_stop_reason(response.stopReason),
        stop_details=collect_stop_details(
            "bedrock", logger, lambda: bedrock_stop_details(response)
        ),
    )

    # return ModelOutput
    return ModelOutput(
        model=model, choices=[choice], usage=_converse_model_usage(response.usage)
    )


def _prompt_router_model(trace: dict[str, Any] | None) -> str | None:
    """The model a prompt router reports it invoked (an ARN), if any."""
    prompt_router = (trace or {}).get("promptRouter")
    if isinstance(prompt_router, dict) and prompt_router.get("invokedModelId"):
        return str(prompt_router["invokedModelId"])
    return None


def _converse_model_usage(usage: ConverseUsage) -> ModelUsage:
    """Convert Converse usage to `ModelUsage`.

    Converse reports cache reads/writes separately from inputTokens, matching
    ModelUsage's convention that input_tokens excludes both and total_tokens
    sums all four.
    """
    return ModelUsage(
        input_tokens=usage.inputTokens,
        input_tokens_cache_read=usage.cacheReadInputTokens,
        input_tokens_cache_write=usage.cacheWriteInputTokens,
        output_tokens=usage.outputTokens,
        total_tokens=usage.inputTokens
        + (usage.cacheReadInputTokens or 0)
        + (usage.cacheWriteInputTokens or 0)
        + usage.outputTokens,
    )


def message_stop_reason(
    reason: ConverseStopReason,
) -> Literal[
    "stop", "max_tokens", "model_length", "tool_calls", "content_filter", "unknown"
]:
    match reason:
        case "end_turn" | "stop_sequence":
            return "stop"
        case "tool_use":
            return "tool_calls"
        case "max_tokens":
            return reason
        case "content_filtered":
            return "content_filter"
        case "guardrail_intervened":
            return "content_filter"
        case "model_context_window_exceeded":
            return "model_length"
        # these are basically server errors which we don't have a way to encode right now
        case (
            "malformed_model_output"
            | "malformed_tool_use"
            | "invalid_query"
            | "max_tool_invocations"
        ):
            return "unknown"
        case _:
            return "unknown"


def _bedrock_guardrail_assessments(trace: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten guardrail input/output assessments from a Converse `trace`."""
    guardrail = trace.get("guardrail")
    if not isinstance(guardrail, dict):
        return []
    assessments: list[dict[str, Any]] = []
    # inputAssessment: {guardrailId: assessment}
    input_assessment = guardrail.get("inputAssessment")
    if isinstance(input_assessment, dict):
        assessments.extend(v for v in input_assessment.values() if isinstance(v, dict))
    # outputAssessments: {guardrailId: [assessment, ...]}
    output_assessments = guardrail.get("outputAssessments")
    if isinstance(output_assessments, dict):
        for value in output_assessments.values():
            if isinstance(value, list):
                assessments.extend(a for a in value if isinstance(a, dict))
            elif isinstance(value, dict):
                assessments.append(value)
    return assessments


def bedrock_stop_details(response: ConverseResponse) -> StopDetails | None:
    """Extract guardrail/content-filter detail from a Converse response.

    The guardrail `trace` is only populated when a guardrail was configured with
    tracing enabled; otherwise there is no per-category detail to report.
    """
    if response.stopReason not in ("guardrail_intervened", "content_filtered"):
        return None
    trace = response.trace or {}
    categories: list[StopCategory] = []
    for assessment in _bedrock_guardrail_assessments(trace):
        # content policy: harm categories with a confidence level
        content_policy = assessment.get("contentPolicy")
        if isinstance(content_policy, dict):
            for f in content_policy.get("filters", []) or []:
                if isinstance(f, dict) and (
                    f.get("action") == "BLOCKED" or f.get("detected")
                ):
                    confidence = f.get("confidence")
                    categories.append(
                        StopCategory(
                            category=str(f.get("type", "unknown")),
                            level=str(confidence) if confidence else None,
                        )
                    )
        # topic policy: named denied topics
        topic_policy = assessment.get("topicPolicy")
        if isinstance(topic_policy, dict):
            for t in topic_policy.get("topics", []) or []:
                if isinstance(t, dict) and (
                    t.get("action") == "BLOCKED" or t.get("detected")
                ):
                    name = t.get("name")
                    if name:
                        categories.append(StopCategory(category=str(name)))
    if not categories:
        return None
    return StopDetails(type=response.stopReason, categories=categories)


def as_converse_system_messages(
    messages: list[ChatMessage],
) -> list[ConverseSystemContent]:
    return [
        ConverseSystemContent(text=message.text) for message in messages if message.text
    ]


async def as_converse_chat_messages(
    messages: list[ChatMessage], emulate_reasoning: bool = False
) -> list[ConverseMessage]:
    result: list[ConverseMessage] = []
    for message in messages:
        converse_message = await converse_chat_message(message, emulate_reasoning)
        if converse_message is not None:
            result.extend(converse_message)
    return collapse_consecutive_messages(result)


async def converse_chat_message(
    message: ChatMessage, emulate_reasoning: bool = False
) -> list[ConverseMessage] | None:
    if isinstance(message, ChatMessageSystem):
        raise ValueError("System messages should be processed separately for Converse")
    if isinstance(message, ChatMessageUser):
        # Simple user message
        return [
            ConverseMessage(
                role="user", content=await converse_contents(message.content)
            )
        ]
    elif isinstance(message, ChatMessageAssistant):
        if message.tool_calls:
            # The assistant is calling tools. Preserve any text/reasoning the
            # model emitted in the same turn (mirroring the native Anthropic
            # provider) rather than dropping it, then append the toolUse blocks
            # in a single assistant message. The Converse API accepts text and
            # toolUse content blocks side by side.
            content: list[ConverseMessageContent] = []
            if message.content:
                content = [
                    c
                    for c in await converse_contents(message.content, emulate_reasoning)
                    if c.text != NO_CONTENT
                ]
            for tool_call in message.tool_calls:
                content.append(
                    ConverseMessageContent(
                        toolUse=ConverseToolUse(
                            toolUseId=tool_call.id,
                            name=tool_call.function,
                            input=tool_call.arguments,
                        )
                    )
                )
            return [ConverseMessage(role="assistant", content=content)]
        else:
            # Simple assistant message
            return [
                ConverseMessage(
                    role="assistant",
                    content=await converse_contents(message.content, emulate_reasoning),
                )
            ]
    elif isinstance(message, ChatMessageTool):
        # Process tool message
        if message.tool_call_id is None:
            raise ValueError(
                "Tool call is missing a tool call id, which is required for Converse API"
            )
        if message.function is None:
            print(message)
            raise ValueError(
                "Tool call is missing a function, which is required for Converse API"
            )

        status: Literal["success", "error"] = (
            "success" if message.error is None else "error"
        )

        # process the tool response content
        tool_result_content: list[ConverseToolResultContent] = []
        if message.error is not None:
            # Converse marks the result failed with status="error" but does not
            # carry the reason, so send it as the result: otherwise a model whose
            # tool call failed cannot tell a timeout from a bad path and cannot
            # recover. Like the Anthropic provider, the error message replaces
            # the content rather than joining it, since the content of a failed
            # call is usually the truncated output the error already describes.
            # A tool message must have content, so an empty error still sends a
            # placeholder.
            tool_result_content.append(
                ConverseToolResultContent(
                    text=message.error.message or message.text or "error"
                )
            )
        elif isinstance(message.content, str):
            tool_result_content.append(ConverseToolResultContent(text=message.content))
        else:
            for c in message.content:
                if c.type == "text":
                    tool_result_content.append(ConverseToolResultContent(text=c.text))
                elif c.type == "image":
                    image_data, image_type = inline_media_data(c.image, "image")
                    tool_result_content.append(
                        ConverseToolResultContent(
                            image=ConverseImage(
                                format=converse_image_type(image_type),
                                source=ConverseImageSource(bytes=image_data),
                            )
                        )
                    )
                else:
                    raise ValueError(
                        "Unsupported tool content type in Bedrock provider."
                    )

        # return the tool result
        tool_result = ConverseToolResult(
            toolUseId=message.tool_call_id,
            status=status,
            content=tool_result_content,
        )
        return [
            ConverseMessage(
                role="user",
                content=[ConverseMessageContent(toolResult=tool_result)],
            )
        ]
    else:
        raise ValueError(f"Unexpected message role {message.role}")


def redacted_content_bytes(reasoning: ContentReasoning) -> bytes | None:
    """Recover the Converse `redactedContent` blob a reasoning block carries.

    Returns None when the block carries none: reasoning captured from another
    provider, or from a log written before the bytes were preserved.
    """
    if not isinstance(reasoning.internal, dict):
        return None
    encoded = reasoning.internal.get(REDACTED_CONTENT_KEY)
    if not isinstance(encoded, str):
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError:
        # ValueError, not binascii.Error: a non-ASCII string raises the base
        # class, and binascii.Error is the subclass, so catching the subclass
        # alone lets that through
        logger.warning(
            "bedrock: reasoning block carried an unreadable "
            f"{REDACTED_CONTENT_KEY}; dropping it from the replayed history."
        )
        return None


def converse_reasoning_content(
    reasoning: ContentReasoning,
) -> ConverseReasoningContent | None:
    """Rebuild the Converse reasoningContent block a ContentReasoning came from.

    Exactly one union member is set: a redacted trace replays as the
    `redactedContent` bytes stashed on `internal` at parse time (`internal`
    being the same carrier the Google provider uses for Gemini's redacted
    thinking), and plaintext reasoning replays as `reasoningText`.

    Returns None when there is no payload to send, which is the only safe
    outcome -- botocore rejects an empty block ("Must set one of the following
    keys for tagged union structure") and the models that emit redacted
    reasoning reject a substitute empty `reasoningText` ("This model doesn't
    support the reasoningContent.reasoningText.text field for assistant
    messages"), while both accept the block's absence. Reachable when a
    redacted block's bytes aren't recoverable (reasoning captured from another
    provider, or read from a log written before they were preserved).
    """
    if reasoning.redacted:
        redacted_content = redacted_content_bytes(reasoning) or None
        if redacted_content is None:
            warn_once(
                logger,
                "bedrock: dropping a redacted reasoning block with no "
                "replayable content from the message history.",
            )
            return None
        return ConverseReasoningContent(redactedContent=redacted_content)
    if not reasoning.reasoning:
        return None
    return ConverseReasoningContent(
        reasoningText=ConverseReasoningText(text=reasoning.reasoning)
    )


def signed_reasoning_content(
    reasoning: ContentReasoning,
) -> ConverseReasoningContent | None:
    """The reasoningContent block to send back to a family that signs reasoning.

    Claude signs each thinking block and rejects one whose signature is
    missing or is not its own. A block recorded with a signature goes back
    with it, whatever its text: Claude 4.7 and later leave the text empty.
    Redacted reasoning goes back when it was recorded from a signing family.

    Returns None for any other reasoning: another provider's, another
    family's, or a log written before signatures were kept.
    """
    internal = reasoning.internal if isinstance(reasoning.internal, dict) else {}
    if reasoning.redacted:
        if internal.get(SIGNING_FAMILY_KEY) is not True:
            return None
        redacted_content = redacted_content_bytes(reasoning)
        if not redacted_content:
            return None
        return ConverseReasoningContent(redactedContent=redacted_content)
    signature = internal.get(REASONING_SIGNATURE_KEY)
    if not isinstance(signature, str) or not signature:
        return None
    return ConverseReasoningContent(
        reasoningText=ConverseReasoningText(
            text=reasoning.reasoning, signature=signature
        )
    )


async def converse_contents(
    content: list[Content] | str, emulate_reasoning: bool = False
) -> list[ConverseMessageContent]:
    """Convert message content to Converse content blocks.

    With `emulate_reasoning`, reasoning the target family can't verify goes
    back as `<think>` text (see `signed_reasoning_content`).
    """
    if isinstance(content, str):
        return [ConverseMessageContent(text=content)]
    else:
        result: list[ConverseMessageContent] = []
        for c in content:
            if c.type == "image":
                image_data, image_type = inline_media_data(c.image, "image")
                result.append(
                    ConverseMessageContent(
                        image=ConverseImage(
                            format=converse_image_type(image_type),
                            source=ConverseImageSource(bytes=image_data),
                        )
                    )
                )
            elif c.type == "text":
                result.append(ConverseMessageContent(text=c.text))
            elif c.type == "reasoning":
                signed = signed_reasoning_content(c) if emulate_reasoning else None
                if signed is not None:
                    result.append(ConverseMessageContent(reasoningContent=signed))
                elif emulate_reasoning:
                    # a redacted block has no plaintext to emulate, only
                    # opaque state that would reach the model as base64
                    # attributes on an empty <think> tag
                    if not c.redacted:
                        # reasoning_to_think_tag renders `signature` and
                        # `internal` as tag attributes, so both would reach
                        # the model as literal prompt text. Reasoning replayed
                        # from another provider carries them.
                        emulated = (
                            c.model_copy(update={"internal": None, "signature": None})
                            if c.internal is not None or c.signature is not None
                            else c
                        )
                        result.append(
                            ConverseMessageContent(
                                text=reasoning_to_think_tag(emulated)
                            )
                        )
                else:
                    reasoning_content = converse_reasoning_content(c)
                    if reasoning_content is not None:
                        result.append(
                            ConverseMessageContent(reasoningContent=reasoning_content)
                        )
            else:
                raise RuntimeError(f"Unsupported content type {c.type}")

        # if result is empty converse will reject the api call so insert
        # a dummy 'no content' as required
        if len(result) == 0:
            result = [ConverseMessageContent(text=NO_CONTENT)]

        return result


def collapse_consecutive_messages(
    messages: list[ConverseMessage],
) -> list[ConverseMessage]:
    if not messages:
        return []

    collapsed_messages = [messages[0]]

    for message in messages[1:]:
        last_message = collapsed_messages[-1]
        if message.role == last_message.role:
            last_content = last_message.content[-1]
            if last_content.toolResult is not None:
                # Special case tool results since conversation blocks and tool result
                # blocks cannot be provided in the same turn. If the last block was a
                # tool result, we'll need to merge the subsequent blocks into the content
                # itself
                for c in message.content:
                    if (
                        c.text is not None
                        or c.image is not None
                        or c.document is not None
                    ):
                        last_content.toolResult.content.append(
                            ConverseToolResultContent(
                                text=c.text, image=c.image, document=c.document
                            )
                        )
                    else:
                        last_message.content.extend(message.content)
            else:
                last_message.content.extend(message.content)
        else:
            collapsed_messages.append(message)

    return collapsed_messages


def converse_image_type(type: str) -> ConverseImageFormat:
    match type:
        case "image/png":
            return "png"
        case "image/gif":
            return "gif"
        case "image/png":
            return "png"
        case "image/webp":
            return "webp"
        case "image/jpeg":
            return "jpeg"
        case _:
            raise ValueError(
                f"Image mime type {type} is not supported for Bedrock Converse models."
            )


def converse_tools(tools: list[ToolInfo]) -> list[ConverseToolsEntry] | None:
    if len(tools) == 0:
        return None

    result: list[ConverseToolsEntry] = []
    for tool in tools:
        tool_spec = ConverseToolSpec(
            name=tool.name,
            description=tool.description,
            inputSchema={
                "json": json_schema_dump(
                    tool.parameters,
                    exclude={"additionalProperties"},
                )
            },
        )
        result.append(ConverseTool(toolSpec=tool_spec))
    return result


def converse_tool_choice(
    tool_choice: ToolChoice,
) -> ConverseToolChoice | None:
    match tool_choice:
        case "auto":
            return ConverseToolChoice(auto={})
        case "any":
            return ConverseToolChoice(any={})
        case "none":
            return ConverseToolChoice(auto={})
        case ToolFunction(name=name):
            return ConverseToolChoice(tool={"name": name})
        case _:
            raise ValueError(
                f"Tool choice {tool_choice} is not supported for Bedrock Converse models."
            )


def replace_bytes_with_placeholder(data: Any, placeholder: Any = "<bytes>") -> Any:
    if isinstance(data, bytes):
        return placeholder
    elif isinstance(data, dict):
        return {
            k: replace_bytes_with_placeholder(v, placeholder) for k, v in data.items()
        }
    elif isinstance(data, list):
        return [replace_bytes_with_placeholder(item, placeholder) for item in data]
    elif isinstance(data, tuple):
        return tuple(replace_bytes_with_placeholder(item, placeholder) for item in data)
    return data
