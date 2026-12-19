import json
import re
from logging import getLogger
from typing import Any, NamedTuple, cast, get_args

from openai import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    PermissionDeniedError,
)
from openai._types import NOT_GIVEN  # noqa: PLC2701  # dec-17-2026 baseline
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessageParam,
)
from openai.types.responses import (
    Response,
    ResponseFunctionWebSearch,
    ResponseOutputItem,
    ResponseOutputMessage,
    ResponseOutputText,
)
from openai.types.responses.response_function_web_search import Action
from pydantic import JsonValue, TypeAdapter, ValidationError
from typing_extensions import NotRequired, TypedDict, override

from inspect_ai._util.content import ContentReasoning
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.logger import warn_once
from inspect_ai.model import _openrouter_reasoning
from inspect_ai.model._chat_message import ChatMessage, ChatMessageAssistant
from inspect_ai.model._model import RetryDecision
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ServedModelUsage,
    StopDetails,
)
from inspect_ai.model._openai import (
    CompletionsReasoningContent,
    CompletionsReasoningSource,
    OpenAIResponseError,
    chat_choices_from_openai,
    http_status_from_error_code,
    openai_chat_message,
    openai_classify_retry,
)
from inspect_ai.model._openai_responses import RESPONSES_VERBATIM
from inspect_ai.tool import ToolChoice, ToolFunction
from inspect_ai.tool._tool_info import ToolInfo

from .._generate_config import GenerateConfig
from ._claude import predates_prompt_cache, standard_claude_name
from .openai_compatible import OpenAICompatibleAPI
from .openai_responses import generate_responses
from .util import sample_cache_affinity_key

OPENROUTER_API_KEY = "OPENROUTER_API_KEY"

# OpenRouter routes a session back to the provider that served it, keeping that
# provider's prompt cache warm. Without an id it derives the sticky key by
# hashing the opening messages; supplying one also makes routing sticky from the
# first request rather than from the first observed cache hit.
# https://openrouter.ai/docs/guides/best-practices/prompt-caching
SESSION_ID_HEADER = "x-session-id"

# server tool used for web_search() with "openrouter" options
# https://openrouter.ai/docs/guides/features/server-tools/web-search
OPENROUTER_WEB_SEARCH = "openrouter:web_search"

logger = getLogger(__name__)

OPENROUTER_REASONING_DETAILS_SIGNATURE = (
    _openrouter_reasoning.OPENROUTER_REASONING_DETAILS_SIGNATURE
)
openrouter_reasoning_details_to_reasoning = (
    _openrouter_reasoning.openrouter_reasoning_details_to_reasoning
)
reasoning_to_openrouter_reasoning_details = (
    _openrouter_reasoning.reasoning_to_openrouter_reasoning_details
)


class ErrorResponse(TypedDict):
    code: int
    message: str
    metadata: NotRequired[dict[str, Any]]


class OpenRouterError(Exception):
    def __init__(self, response: ErrorResponse) -> None:
        self.response = response

    @property
    def message(self) -> str:
        return f"Error {self.response.get('code')} - {self.response.get('message')}"

    def __str__(self) -> str:
        return self.message + (
            "\n" + json.dumps(self.response["metadata"], indent=2)
            if "metadata" in self.response
            else ""
        )


class OpenRouterAPI(OpenAICompatibleAPI):
    """OpenAI-compatible client for the OpenRouter inference router.

    For `openrouter/anthropic/*` models, Anthropic prompt caching is enabled
    by default: this provider inserts per-block `cache_control: {"type":
    "ephemeral"}` markers on the last system block, the last tool definition,
    and the last two non-system text blocks of the conversation (a rolling
    pair of history breakpoints). The markers are accepted by
    OpenRouter across Anthropic-direct, Bedrock, and Vertex routing. Set
    `cache_prompt=False` in `GenerateConfig` to disable. Cache writes returned
    by the upstream provider are surfaced as `ModelUsage.input_tokens_cache_write`.
    Requests sent to the Responses API (with OpenRouter web search, or with
    `responses_api=True`) do not receive these markers.
    """

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        emulate_tools: bool = False,
        **model_args: Any,
    ) -> None:
        # collect known model args that we forward to generate
        def collect_model_arg(name: str) -> Any | None:
            nonlocal model_args
            value = model_args.get(name, None)
            if value is not None:
                model_args.pop(name)
            return value

        # models arg
        self.models = collect_model_arg("models")
        if self.models is not None:
            if not isinstance(self.models, list):
                raise PrerequisiteError("models must be a list of strings")

        # providers arg
        self.provider = collect_model_arg("provider")
        if self.provider is not None:
            if not isinstance(self.provider, dict):
                raise PrerequisiteError("provider must be a dict")

        # transforms arg
        self.transforms = collect_model_arg("transforms")
        if self.transforms is not None:
            if not isinstance(self.transforms, list):
                raise PrerequisiteError("transforms must be a list of strings")

        self.reasoning_enabled = collect_model_arg("reasoning_enabled")
        if self.reasoning_enabled is not None:
            if not isinstance(self.reasoning_enabled, bool):
                raise PrerequisiteError("reasoning_enabled must be a boolean")

        # call super
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            config=config,
            service="OpenRouter",
            service_base_url="https://openrouter.ai/api/v1",
            emulate_tools=emulate_tools,
            **model_args,
        )

    @override
    def collapse_system_messages(self) -> bool:
        # Several OpenRouter inference providers (e.g. AkashML, Parasail)
        # reject requests that contain more than one system message or any
        # system message at a non-zero index, even though the OpenAI Chat
        # Completions API itself is permissive. Coalesce adjacent system
        # messages so the canonical request has a single leading system
        # message regardless of which provider OpenRouter selects.
        return True

    @override
    def uses_responses_api(self, tools: list[ToolInfo], config: GenerateConfig) -> bool:
        # web searches are only returned as Responses API output items, so (as
        # with the OpenAI provider's native tools) they require the Responses API
        return bool(self.responses_api) or any(
            _is_openrouter_web_search(tool, config) for tool in tools
        )

    @override
    def resolve_tools(
        self, tools: list[ToolInfo], tool_choice: ToolChoice, config: GenerateConfig
    ) -> tuple[list[ToolInfo], ToolChoice, GenerateConfig]:
        web_search = any(_is_openrouter_web_search(tool, config) for tool in tools)
        if web_search and self.emulate_tools:
            raise ValueError(
                "emulate_tools is not compatible with OpenRouter's web search server "
                "tool. To use emulated tools, pass an external web_search() provider "
                "(e.g. web_search('tavily'))."
            )
        tools = [_with_openrouter_web_search(tool, config) for tool in tools]
        if isinstance(tool_choice, ToolFunction) and any(
            tool.name == tool_choice.name and _is_openrouter_web_search(tool, config)
            for tool in tools
        ):
            raise ValueError(
                "OpenRouter's web search server tool cannot be forced with "
                f"tool_choice=ToolFunction('{tool_choice.name}'). Use "
                "tool_choice='any' with web_search() as the only tool to make the "
                "model search."
            )
        return super().resolve_tools(tools, tool_choice, config)

    def _responses_config(self, config: GenerateConfig) -> GenerateConfig:
        # the Responses request takes headers from config.extra_headers only,
        # and sets reasoning `effort` from the config, but not OpenRouter's
        # `max_tokens` and `enabled`, which it takes from extra_body
        update: dict[str, Any] = {
            "extra_headers": self.request_headers(config) | (config.extra_headers or {})
        }
        reasoning = self._reasoning(config, effort=False)
        if reasoning:
            extra_body = dict(config.extra_body or {})
            extra_body["reasoning"] = {
                **(extra_body.get("reasoning") or {}),
                **reasoning,
            }
            update["extra_body"] = extra_body
        return config.model_copy(update=update)

    def _reasoning(self, config: GenerateConfig, effort: bool) -> dict[str, Any]:
        # provide openrouter standard reasoning options
        # https://openrouter.ai/docs/use-cases/reasoning-tokens
        reasoning: dict[str, Any] = {}
        # OpenRouter supports one of max_tokens or effort, prefer effort.
        if config.reasoning_effort is not None:
            if effort:
                reasoning["effort"] = config.reasoning_effort
            if config.reasoning_tokens is not None:
                warn_once(
                    logger,
                    "You can only specify `reasoning_effort` or `reasoning_tokens`, not both. Ignoring `reasoning_tokens`.",
                )
        elif config.reasoning_tokens is not None:
            reasoning["max_tokens"] = config.reasoning_tokens
        if self.reasoning_enabled is not None:
            # enabled=false will disable reasoning on hybrid models
            reasoning["enabled"] = self.reasoning_enabled
        return reasoning

    def _responses_extra_body(self, config: GenerateConfig) -> dict[str, Any] | None:
        # routing args, as sent with Chat Completions (see completion_params)
        return {**(config.extra_body or {}), **self._routing()} or None

    def _routing(self) -> dict[str, Any]:
        # pass args if specified
        routing: dict[str, Any] = {}
        if self.models:
            routing["models"] = self.models
        if self.provider:
            routing["provider"] = self.provider
        if self.transforms:
            routing["transforms"] = self.transforms
        return routing

    def _process_responses_response(self, response: Response) -> Response:
        response.output = [
            _without_uncited_annotations(_web_search_call(item))
            for item in response.output
        ]
        return response

    @override
    def should_retry(self, ex: BaseException) -> bool | RetryDecision:
        # Defer to the OpenAI-compatible base classifier (which handles 429 →
        # rate_limit and 5xx/timeouts → transient with header extraction).
        # OpenRouter additionally surfaces malformed-JSON responses; treat
        # those as transient (parsing flake, not a quota issue).
        decision = super().should_retry(ex)
        if isinstance(decision, RetryDecision):
            if decision.retry:
                return decision
        elif decision:
            return RetryDecision.transient()
        if isinstance(ex, json.JSONDecodeError):
            return RetryDecision.transient()
        return RetryDecision.no()

    @override
    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup.

        OpenRouter model names may include provider prefixes like
        'together/meta-llama/Llama-3.1-8B'. For inference providers (together,
        fireworks, etc.), the prefix is stripped. For first-party providers
        (anthropic, openai, etc.), the full name is preserved.

        OpenRouter also supports suffixes like :free, :extended, :nitro,
        :thinking, :online which are stripped for database lookup.
        """
        return _openrouter_canonical_name(self.service_model_name())

    @override
    def supports_max_reasoning_effort(self) -> bool:
        """OpenRouter accepts the ``max`` reasoning effort."""
        return True

    @override
    def served_model_usage(self, output: ModelOutput) -> list[ServedModelUsage] | None:
        # routers (e.g. openrouter/auto) and the `models` fallback list can
        # serve a request with another model, reported in the response
        if output.usage is None or not output.model:
            return None
        served = _openrouter_canonical_name(output.model)
        if served == self.canonical_name():
            return None
        return [ServedModelUsage(served, output.usage)]

    @override
    def chat_choices_from_completion(
        self, completion: ChatCompletion, tools: list[ToolInfo]
    ) -> list[ChatCompletionChoice]:
        # extract reasoning details
        def extract_reasoning_details(
            content: CompletionsReasoningContent,
        ) -> ContentReasoning | None:
            if content.source == "reasoning_details":
                if isinstance(content.reasoning, list):
                    return openrouter_reasoning_details_to_reasoning(
                        cast(list[dict[str, Any]], content.reasoning)
                    )
                else:
                    logger.warning(
                        f"Unexpected type for openrouter reasoning details: f{type(content.reasoning)}"
                    )
                    return None
            else:
                return None

        return chat_choices_from_openai(completion, tools, extract_reasoning_details)

    @override
    async def messages_to_openai(
        self, input: list[ChatMessage]
    ) -> list[ChatCompletionMessageParam]:
        # Reasoning captured as OpenRouter reasoning_details is replayed
        # structurally (see sanitize_reasoning_details_for_replay), never via
        # the assistant text channel. The prior Gemini `<think>`-tag path could
        # be echoed back into a later turn's `content` and stored as model
        # output, and it dropped the encrypted thought signature Gemini needs
        # for multi-turn tool continuity. Reasoning that has no OpenRouter
        # reasoning_details (e.g. replayed cross-model) falls back to a
        # `<think>` tag carrying only its readable text, and to nothing when
        # there is none (a redacted block with no summary, say), so no opaque
        # payload or signature ever enters the assistant text channel.
        family = self.model_family()
        _replay_reasoning_content = _requires_reasoning_content(family)

        # convert reasoning_details to an extra body parameter
        def handle_reasoning_details(
            content: ContentReasoning,
        ) -> dict[str, JsonValue] | str:
            details = reasoning_to_openrouter_reasoning_details(content)
            if details is not None:
                details["reasoning_details"] = (
                    _openrouter_reasoning.sanitize_reasoning_details_for_replay(
                        cast(list[dict[str, Any]], details["reasoning_details"])
                    )
                )
            if _replay_reasoning_content:
                reasoning_content: dict[str, JsonValue] = {
                    "reasoning_content": content.reasoning
                }
                return (details or {}) | reasoning_content
            if details is not None:
                return details
            readable = content.summary if content.redacted else content.reasoning
            if not (readable or "").strip():
                return {}
            # Readable text only. Signature attributes and a redacted block's
            # opaque payload (an Anthropic thinking signature lives in
            # `reasoning`, for instance) mean nothing to another provider's
            # model, and Gemini echoes such blobs back into its output.
            return f"<think>\n{readable}\n</think>"

        return [
            await openai_chat_message(message, "system", handle_reasoning_details)
            for message in input
        ]

    @override
    def on_response(self, response: dict[str, Any]) -> ModelOutput | None:
        """Handle documented OpenRouter error conditions.

        https://openrouter.ai/docs/api-reference/errors
        """
        # check if open-router yielded an error (raise explicit
        # OpenAIResponseError for cases where we should retry)
        choices: list[dict[str, Any]] | None = response.get("choices", None)
        error: ErrorResponse | None = response.get("error", None)
        if error is None:
            error = _choice_error(choices or [])
        if error is not None:
            error_code = error.get("code")
            error_message = error.get("message")
            message_str = error_message if isinstance(error_message, str) else ""
            if error_code == 429:
                raise OpenAIResponseError("rate_limit_exceeded", message_str)
            elif error_code in [408, 500, 502, 504]:
                raise OpenAIResponseError("server_error", message_str)
            elif error_code in (400, 403):
                raw_model = response.get("model")
                model_name = (
                    raw_model
                    if isinstance(raw_model, str) and raw_model
                    else self.service_model_name()
                )
                output = _openrouter_content_filter_output(
                    model_name,
                    error_message,
                    error.get("metadata"),
                    status_code=error_code,
                )
                if output is not None:
                    return output
            raise OpenRouterError(error)

        # check for an empty response (which they document can occur on
        # startup). for this we'll return a "server_error" which will
        # trigger a retry w/ exponential backoff
        elif choices is None:
            raise OpenAIResponseError(
                "server_error",
                "Model is warming up, please retry again after waiting for warmup.",
            )

        # No error code to classify, so treat it as transient
        elif any(choice.get("finish_reason") == "error" for choice in choices):
            raise OpenAIResponseError(
                "server_error",
                'OpenRouter ended a choice with finish_reason "error" and no error code.',
            )

        return None

    @override
    def handle_bad_request(self, ex: APIStatusError) -> ModelOutput | Exception:
        if ex.status_code in (400, 403):
            output = _openrouter_content_filter_from_error(
                self.service_model_name(), ex, status_override=ex.status_code
            )
            if output is not None:
                return output
        return super().handle_bad_request(ex)

    @override
    def handle_stream_error(
        self, ex: APIError | OpenAIResponseError
    ) -> ModelOutput | None:
        if isinstance(ex, PermissionDeniedError) or not isinstance(
            ex, APIStatusError | APIResponseValidationError | APIConnectionError
        ):
            status_override = 403 if isinstance(ex, PermissionDeniedError) else None
            output = _openrouter_content_filter_from_error(
                self.service_model_name(), ex, status_override=status_override
            )
            if output is not None:
                return output
        return super().handle_stream_error(ex)

    @override
    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        # Delegate to the OpenAI-compatible base (or, for the Responses API,
        # send OpenRouter's request fields and adapt its output items) and
        # post-process usage to surface Anthropic-style cache_creation_input_tokens
        # (which OpenRouter passes through for Anthropic-routed models but the
        # base does not parse) and server tool usage.
        if self.uses_responses_api(tools, config):
            result = await self._generate_responses(input, tools, tool_choice, config)
        else:
            result = await super().generate(input, tools, tool_choice, config)
        if isinstance(result, tuple):
            output, call = result
            if isinstance(output, ModelOutput):
                _apply_cache_creation_usage(output, call)
                _add_server_tool_usage(output, call)
        return result

    async def _generate_responses(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        tools, tool_choice, config = self.resolve_tools(tools, tool_choice, config)
        config = self._responses_config(config)
        prompt_cache = self.prompt_cache_params(config)
        return await generate_responses(
            client=self.client,
            http_hooks=self._http_hooks,
            model_name=self.service_model_name(),
            model_family=self.model_family(),
            input=_without_chat_completions_reasoning(input),
            tools=tools,
            tool_choice=tool_choice,
            config=config,
            background=None,
            service_tier=None,
            prompt_cache_key=prompt_cache.key,
            prompt_cache_retention=prompt_cache.retention,
            safety_identifier=NOT_GIVEN,
            responses_store=self.responses_store,
            synthesize_phase=self.responses_phase,
            model_info=self.responses_model_info(),
            batcher=None,
            handle_bad_request=self.handle_bad_request,
            handle_stream_error=self.handle_stream_error,
            streaming=self.resolve_stream(config),
            extra_body=self._responses_extra_body(config),
            process_response=self._process_responses_response,
        )

    @override
    async def _generate_completion(
        self, request: dict[str, Any], config: GenerateConfig
    ) -> ChatCompletion:
        # Inject Anthropic per-block cache_control markers when routing to
        # an anthropic/* model. OpenRouter forwards these markers to all
        # Anthropic-compatible backends (Anthropic-direct, Bedrock, Vertex).
        if self._cache_prompt_enabled(config):
            _add_anthropic_cache_markers(request)
        return await super()._generate_completion(request, config)

    def _cache_prompt_enabled(self, config: GenerateConfig) -> bool:
        # service_model_name() does case-sensitive prefix-strip against
        # self.service ("OpenRouter"), so it does NOT remove the lowercase
        # "openrouter/" prefix from user-supplied model names. Strip manually.
        name = self.service_model_name().removeprefix("openrouter/")
        if not name.startswith("anthropic/"):
            return False
        # Matches direct anthropic provider: only explicit False disables;
        # None, True, and "auto" all enable.
        if config.cache_prompt is False:
            return False
        return not predates_prompt_cache(standard_claude_name(self.model_family()))

    @override
    def auto_streamable(self, config: GenerateConfig) -> bool:
        # OpenRouter returns reasoning as a message-level `reasoning_details`
        # list (including Anthropic signed reasoning blocks that must round-trip
        # intact for multi-turn replay). Whether the SDK stream accumulator
        # reassembles streamed reasoning_details losslessly depends on
        # OpenRouter's exact chunk shapes (unverified against the live API), so
        # a display-only on_stream request declines to stream when the request
        # asks for reasoning — an explicit stream=true still streams.
        if self.reasoning_enabled is False:
            # reasoning explicitly disabled (wins over effort/tokens)
            return super().auto_streamable(config)
        reasoning_requested = (
            config.reasoning_effort is not None
            or config.reasoning_tokens is not None
            or self.reasoning_enabled is True
            # the :thinking model variant enables reasoning without any config
            or ":thinking" in self.model_name
        )
        return super().auto_streamable(config) and not reasoning_requested

    @override
    def request_headers(self, config: GenerateConfig) -> dict[str, str]:
        session_id = sample_cache_affinity_key()
        return {SESSION_ID_HEADER: session_id} if session_id else {}

    @override
    def completion_params(self, config: GenerateConfig, tools: bool) -> dict[str, Any]:
        # default params
        params = super().completion_params(config, tools)

        # remove reasoning_effort it is exists
        if "reasoning_effort" in params:
            del params["reasoning_effort"]

        reasoning = self._reasoning(config, effort=True)

        EXTRA_BODY = "extra_body"
        routing = self._routing()
        if routing or reasoning:
            params[EXTRA_BODY] = params.get(EXTRA_BODY, {}) | routing
            if reasoning:
                params[EXTRA_BODY]["reasoning"] = reasoning

        return params


# Matches upstream Gemini safety/content block messages surfaced through
# OpenRouter (excludes non-safety reasons such as MALFORMED_FUNCTION_CALL and
# ambiguous OTHER, which native google.py maps to "unknown" as a finish reason).
_GEMINI_BLOCK_RE = re.compile(
    r"\bgemini blocked the request:\s*"
    r"(?:PROHIBITED_CONTENT|IMAGE_PROHIBITED_CONTENT|SAFETY|IMAGE_SAFETY|"
    r"RECITATION|IMAGE_RECITATION|BLOCKLIST|SPII|JAILBREAK|MODEL_ARMOR)\b",
    re.IGNORECASE,
)


class _OpenRouterErrorDetails(NamedTuple):
    """Normalized error fields extracted from an OpenAI SDK or Responses error."""

    message: str | None
    metadata: dict[str, Any] | None
    status_code: int | None


def _openrouter_error_details(
    ex: APIError | OpenAIResponseError,
) -> _OpenRouterErrorDetails:
    """Extract message, metadata, and HTTP status code from an OpenRouter error."""
    if isinstance(ex, OpenAIResponseError):
        return _OpenRouterErrorDetails(
            message=ex.message,
            metadata=None,
            status_code=http_status_from_error_code(ex.code),
        )
    status_code = http_status_from_error_code(ex.code)
    body = ex.body
    if isinstance(body, dict):
        nested = body.get("error")
        source = nested if isinstance(nested, dict) else body
        raw_message = source.get("message")
        message = raw_message if isinstance(raw_message, str) else ex.message
        raw_metadata = source.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else None
        if status_code is None:
            status_code = http_status_from_error_code(source.get("code"))
        return _OpenRouterErrorDetails(
            message=message, metadata=metadata, status_code=status_code
        )
    if isinstance(body, str) and body.strip():
        return _OpenRouterErrorDetails(
            message=body.strip(), metadata=None, status_code=status_code
        )
    return _OpenRouterErrorDetails(
        message=ex.message, metadata=None, status_code=status_code
    )


def _extract_raw_message(raw: Any, *, _depth: int = 0) -> str | None:
    """Return the readable error message from OpenRouter's `metadata.raw` field."""
    if _depth > 8:
        return None
    if isinstance(raw, dict):
        nested = raw.get("error")
        if isinstance(nested, str) and nested.strip():
            return _extract_raw_message(nested, _depth=_depth + 1)
        if isinstance(nested, (dict, list)):
            return _extract_raw_message(nested, _depth=_depth + 1)
        msg = raw.get("message")
        if isinstance(msg, str) and msg.strip():
            return _extract_raw_message(msg, _depth=_depth + 1)
        return None
    if isinstance(raw, list):
        for item in raw:
            extracted = _extract_raw_message(item, _depth=_depth + 1)
            if extracted is not None:
                return extracted
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            parsed: Any = json.loads(stripped)
        except json.JSONDecodeError:
            return stripped
        if isinstance(parsed, (dict, list, str)):
            return _extract_raw_message(parsed, _depth=_depth + 1) or stripped
        return stripped
    return None


def _openrouter_content_filter_from_error(
    model_name: str,
    ex: APIError | OpenAIResponseError,
    *,
    status_override: int | None = None,
) -> ModelOutput | None:
    """Convert an OpenRouter SDK error into a content_filter ModelOutput if eligible."""
    if status_override is None and openai_classify_retry(ex) is not None:
        return None
    details = _openrouter_error_details(ex)
    status_code = (
        status_override if status_override is not None else details.status_code
    )
    if status_code is not None and status_code not in (400, 403):
        return None
    return _openrouter_content_filter_output(
        model_name, details.message, details.metadata, status_code=status_code
    )


def _openrouter_content_filter_output(
    model_name: str,
    message: str | None,
    metadata: dict[str, Any] | None = None,
    *,
    status_code: int | None = None,
) -> ModelOutput | None:
    """Convert explicit OpenRouter content-block errors to a scorable ModelOutput."""
    content: str | None = None
    if isinstance(message, str) and _GEMINI_BLOCK_RE.search(message):
        content = message
    elif isinstance(metadata, dict):
        raw_message = _extract_raw_message(metadata.get("raw"))
        if raw_message is not None and _GEMINI_BLOCK_RE.search(raw_message):
            content = raw_message
        elif (
            status_code == 403
            and isinstance(metadata.get("reasons"), list)
            and len(metadata["reasons"]) > 0
            and "flagged_input" in metadata
        ):
            content = (
                message
                if isinstance(message, str) and message.strip()
                else f"Moderation flagged input: {', '.join(str(r) for r in metadata['reasons'])}"
            )
    if content is None:
        return None
    return ModelOutput.from_content(
        model=model_name,
        content=content,
        stop_reason="content_filter",
        stop_details=StopDetails(type="refusal", explanation=content),
    )


def _choice_error(choices: list[dict[str, Any]]) -> ErrorResponse | None:
    """The first well-formed error on a choice, if any.

    OpenRouter returns a failure mid-generation as HTTP 200 with the error on
    the choice, next to the partial content. An `error` that lacks an int
    `code` and a str `message` is ignored.
    """
    for choice in choices:
        error = choice.get("error")
        if (
            isinstance(error, dict)
            and type(error.get("code")) is int
            and isinstance(error.get("message"), str)
        ):
            return cast(ErrorResponse, error)
    return None


def _with_openrouter_web_search(tool: ToolInfo, config: GenerateConfig) -> ToolInfo:
    if not _is_openrouter_web_search(tool, config) or tool.options is None:
        return tool
    parameters = tool.options["openrouter"]
    if parameters is None:
        parameters = {}
    elif not isinstance(parameters, dict):
        raise TypeError(
            f"Expected a dictionary for openrouter web_search options, got {type(parameters)}"
        )
    server_tool: dict[str, Any] = {"type": OPENROUTER_WEB_SEARCH}
    if parameters:
        server_tool["parameters"] = dict(parameters)
    return tool.model_copy(
        update={"options": {**tool.options, RESPONSES_VERBATIM: server_tool}}
    )


def _is_openrouter_web_search(tool: ToolInfo, config: GenerateConfig) -> bool:
    return (
        config.internal_tools is not False
        and tool.name == "web_search"
        and "openrouter" in (tool.options or {})
    )


def _without_chat_completions_reasoning(input: list[ChatMessage]) -> list[ChatMessage]:
    # reasoning returned by Chat Completions (e.g. before web_search() was added),
    # as OpenRouter reasoning_details or as text, cannot be replayed on the
    # Responses API
    def is_chat_completions_reasoning(content: object) -> bool:
        return isinstance(content, ContentReasoning) and (
            (content.signature or "").startswith(OPENROUTER_REASONING_DETAILS_SIGNATURE)
            or content.internal in get_args(CompletionsReasoningSource)
        )

    return [
        message.model_copy(
            update={
                "content": [
                    c for c in message.content if not is_chat_completions_reasoning(c)
                ]
            }
        )
        if isinstance(message, ChatMessageAssistant)
        and not isinstance(message.content, str)
        and any(is_chat_completions_reasoning(c) for c in message.content)
        else message
        for message in input
    ]


_web_search_action: TypeAdapter[Action] = TypeAdapter(Action)
_WEB_SEARCH_STATUSES = ("in_progress", "searching", "completed", "failed")


def _web_search_call(item: ResponseOutputItem) -> ResponseOutputItem:
    """Convert an `openrouter:web_search` item to a `web_search_call`.

    OpenRouter returns OpenAI's native searches as `web_search_call` items, but
    may return other searches (e.g. Anthropic's, or Exa's) as its own item type.
    """
    # the SDK parses an item type it does not know as an output message
    item_type: str = item.type
    if item_type != OPENROUTER_WEB_SEARCH:
        if item_type.startswith("openrouter:"):
            raise ValueError(
                f"Unsupported OpenRouter output item: {item_type} (of OpenRouter's "
                f"server tools, Inspect supports only {OPENROUTER_WEB_SEARCH})"
            )
        return item
    status: str | None = getattr(item, "status", None)
    if status not in _WEB_SEARCH_STATUSES:
        # the items of a returned response are finished searches
        warn_once(logger, f"Unrecognized OpenRouter web search status: {status}")
        status = "completed"
    return ResponseFunctionWebSearch.model_construct(
        type="web_search_call",
        id=getattr(item, "id", None) or "",
        status=status,
        action=_web_search_item_action((item.model_extra or {}).get("action")),
    )


def _without_uncited_annotations(item: ResponseOutputItem) -> ResponseOutputItem:
    # OpenRouter also returns the pages a search found but the text does not
    # cite as `uncited` annotations (they are the search's sources)
    if isinstance(item, ResponseOutputMessage):
        for content in item.content:
            if isinstance(content, ResponseOutputText):
                content.annotations = [
                    annotation
                    for annotation in content.annotations
                    if not (annotation.model_extra or {}).get("uncited")
                ]
    return item


def _web_search_item_action(action: Any) -> Action | None:
    if action is None:
        return None
    try:
        return _web_search_action.validate_python(action)
    except ValidationError:
        warn_once(logger, f"Unrecognized OpenRouter web search action: {action}")
        return None


def _add_server_tool_usage(output: ModelOutput, call: ModelCall | None) -> None:
    """Record OpenRouter's search count and reported cost in the output metadata.

    The reported cost includes per-search fees, which Inspect's cost (priced
    from token rates) does not.
    """
    raw = call.response if call is not None else None
    usage = raw.get("usage") if isinstance(raw, dict) else None
    if not isinstance(usage, dict):
        return
    details = usage.get("server_tool_use_details")
    if not isinstance(details, dict):
        return
    output.metadata = output.metadata or {}
    searches = details.get("web_search_requests")
    if isinstance(searches, int) and not isinstance(searches, bool):
        output.metadata["num_search_queries"] = searches
    cost = usage.get("cost")
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        output.metadata["openrouter_cost"] = cost


def _requires_reasoning_content(model_name: str) -> bool:
    name = model_name.removeprefix("openrouter/").lower()
    return name.startswith("deepseek/deepseek-v4")


def _ephemeral() -> dict[str, str]:
    return {"type": "ephemeral"}


def _add_anthropic_cache_markers(request: dict[str, Any]) -> None:
    """Insert Anthropic per-block cache_control markers in an OpenAI-format request.

    Breakpoints: last system block, last tool definition, and the last two
    non-system text blocks of the conversation (see
    `_add_history_cache_markers`). Anthropic enforces a maximum of 4
    cache_control breakpoints per request; this scheme uses at most 4.

    Note: the OpenAI-compatible base snapshots the ModelCall request before
    _generate_completion runs, so cache_control markers will NOT appear in the
    request as logged to ``.eval`` files even when they are sent on the wire.
    Verify caching via the returned usage line (CW/CR > 0) or the OpenRouter
    dashboard's Generation viewer, not the Inspect log.
    """
    messages = request.get("messages")
    if isinstance(messages, list) and messages:
        # mark the last system message's last content block
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "system":
                _mark_last_content_block(msg)
                break

        _add_history_cache_markers(messages)

    # mark the last tool definition (cache_control at the top of the tool dict,
    # alongside "type": "function" — empirically verified against OpenRouter;
    # nesting inside tool["function"] is silently tokenized as schema content).
    tools = request.get("tools")
    if isinstance(tools, list) and tools:
        last_tool = tools[-1]
        if isinstance(last_tool, dict):
            last_tool["cache_control"] = _ephemeral()


_HISTORY_CACHE_BREAKPOINTS = 2


def _add_history_cache_markers(messages: list[Any]) -> None:
    """Tag the last `_HISTORY_CACHE_BREAKPOINTS` text blocks of the conversation.

    Walks messages in reverse, skipping system messages (marked separately),
    non-text parts and blank text. The direct anthropic provider tags only the
    second-to-last block because it also sends Anthropic's top-level
    (request-level) `cache_control`, whose automatic caching covers the last
    one. OpenRouter supports that top-level field across its Anthropic
    backends, but this provider does not send it today, so both history
    markers must be explicit: without one on the last block the growing
    conversation history is never written to the cache. The second marker
    gives prefix lookback a fallback when the final block changes between
    calls.

    Inspect emits bare strings for text-only user/tool/assistant messages. A
    string cannot carry `cache_control`, so it is converted to a single text
    part (valid for all three roles; OpenRouter translates it to the native
    block form).
    """
    tagged = 0
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") == "system":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if not content.strip():
                continue
            content = [{"type": "text", "text": content}]
            msg["content"] = content
        if not isinstance(content, list):
            continue
        for block in reversed(content):
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and block["text"].strip()
            ):
                block["cache_control"] = _ephemeral()
                tagged += 1
                if tagged >= _HISTORY_CACHE_BREAKPOINTS:
                    return


def _mark_last_content_block(msg: dict[str, Any]) -> None:
    """Mark the last content block of a message with cache_control.

    If content is a plain string, convert to a single-block list so we can
    attach the marker.
    """
    content = msg.get("content")
    if isinstance(content, list) and content:
        last_block = content[-1]
        if isinstance(last_block, dict):
            last_block["cache_control"] = _ephemeral()
    elif isinstance(content, str) and content:
        msg["content"] = [
            {"type": "text", "text": content, "cache_control": _ephemeral()}
        ]


def _apply_cache_creation_usage(output: ModelOutput, call: ModelCall | None) -> None:
    """Surface Anthropic's cache_creation_input_tokens in ModelUsage.

    OpenRouter passes this field through on the raw response usage object for
    Anthropic-routed models; the OpenAI-compatible base does not parse it.
    Mirrors the input_tokens accounting convention used by the base for cache
    reads: the count is subtracted from input_tokens so the usage line reads
    `input + cache_write + cache_read = total tokens charged this turn`.
    """
    if call is None or output.usage is None:
        return
    raw = call.response if isinstance(call.response, dict) else None
    usage = raw.get("usage") if raw else None
    if not isinstance(usage, dict):
        return
    # Prefer Anthropic-native key for future-proofing; fall back to the
    # OpenAI-extension shape that OpenRouter currently uses in practice.
    cw = usage.get("cache_creation_input_tokens")
    if not isinstance(cw, int) or cw <= 0:
        ptd = usage.get("prompt_tokens_details")
        cw = ptd.get("cache_write_tokens") if isinstance(ptd, dict) else None
    if not isinstance(cw, int) or cw <= 0:
        return
    # Guard against double-application (e.g. if a future base parses cache
    # writes natively): only set when the field hasn't been populated yet.
    if output.usage.input_tokens_cache_write is not None:
        return
    output.usage.input_tokens_cache_write = cw
    output.usage.input_tokens = max(0, output.usage.input_tokens - cw)


def _openrouter_canonical_name(name: str) -> str:
    """Model info database name for an OpenRouter model name."""
    from ._first_party import FIRST_PARTY_PROVIDERS

    # Strip OpenRouter suffixes (:free, :extended, :nitro, :thinking, :online)
    if ":" in name:
        name = name.split(":")[0]

    parts = name.split("/")
    if len(parts) >= 2:
        first_part = parts[0].lower()
        # If first part is a known first-party provider, keep the full name
        if first_part in FIRST_PARTY_PROVIDERS:
            return name
        # Otherwise strip the inference provider prefix (e.g., together/)
        if len(parts) >= 3:
            return "/".join(parts[1:])
    return name
