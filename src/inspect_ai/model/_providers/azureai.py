import functools
import json
import os
import re
from collections.abc import Mapping
from copy import copy
from logging import getLogger
from typing import Any, AsyncIterator, Literal, cast

import aiohttp
from azure.ai.inference.aio import ChatCompletionsClient
from azure.ai.inference.models import (
    AssistantMessage,
    AsyncStreamingChatCompletions,
    ChatChoice,
    ChatCompletions,
    ChatCompletionsNamedToolChoice,
    ChatCompletionsNamedToolChoiceFunction,
    ChatCompletionsToolCall,
    ChatCompletionsToolChoicePreset,
    ChatCompletionsToolDefinition,
    ChatRequestMessage,
    ChatResponseMessage,
    CompletionsFinishReason,
    CompletionsUsage,
    ContentItem,
    FunctionCall,
    FunctionDefinition,
    ImageContentItem,
    ImageUrl,
    StreamingChatCompletionsUpdate,
    SystemMessage,
    TextContentItem,
    ToolMessage,
    UserMessage,
)
from azure.core.credentials import AzureKeyCredential
from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    IncompleteReadError,
    ServiceRequestError,
    ServiceResponseError,
)

# azure.core.pipeline.transport resolves this name lazily, which hides its type
from azure.core.pipeline.transport._aiohttp import AioHttpTransport  # noqa: PLC2701  # dec-17-2026 baseline
from typing_extensions import override

from inspect_ai._util.constants import DEFAULT_MAX_TOKENS
from inspect_ai._util.content import Content, ContentImage, ContentText
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.http import (
    is_retryable_http_status,
    parse_retry_after_from_exception,
)
from inspect_ai._util.images import inline_media_data_uri
from inspect_ai._util.logger import warn_once
from inspect_ai.log._samples import set_active_model_event_call
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.tool._tool_call import ToolCall
from inspect_ai.tool._tool_choice import ToolFunction
from inspect_ai.util._json import JSON_SCHEMA_EXTENDED_FIELDS, json_schema_dump

from .._call_tools import parse_tool_call
from .._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from .._generate_config import GenerateConfig
from .._model import ModelAPI, RetryDecision
from .._model_call import ModelCall
from .._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
    ServedModelUsage,
    StopReason,
    collect_stop_details,
)
from .._openai import (
    needs_max_completion_tokens,
    openai_media_filter,
    openai_stop_details,
)
from .._response_headers import record_response_headers
from .._stream import (
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_progress,
    report_model_stream_start,
)
from .util import (
    environment_prerequisite_error,
    model_base_url,
    normalize_stream_arg,
)
from .util.chatapi import ChatAPIHandler
from .util.llama31 import Llama31Handler

logger = getLogger(__name__)


async def _record_headers(
    session: aiohttp.ClientSession,
    context: object,
    params: aiohttp.TraceRequestEndParams | aiohttp.TraceRequestRedirectParams,
) -> None:
    record_response_headers(params.response.headers)


_header_trace = aiohttp.TraceConfig()
_header_trace.on_request_end.append(_record_headers)
# a redirect is a response too, and following it may get no response
_header_trace.on_request_redirect.append(_record_headers)
_header_trace.freeze()


class _HeaderRecordingTransport(AioHttpTransport):
    """Records each response's headers as they arrive.

    The SDK's own response hook runs after the transport has read a
    non-streaming body, so it never runs for a response whose body can't be
    read.
    """

    async def open(self) -> None:
        # untyped in the SDK
        await cast(Any, super()).open()
        if self.session is not None and (
            _header_trace not in self.session.trace_configs
        ):
            self.session.trace_configs.append(_header_trace)


AZUREAI_API_KEY = "AZUREAI_API_KEY"
AZUREAI_BASE_URL = "AZUREAI_BASE_URL"
AZUREAI_ENDPOINT_URL = "AZUREAI_ENDPOINT_URL"
AZUREAI_AUDIENCE = "AZUREAI_AUDIENCE"

# legacy vars for migration
AZURE_API_KEY = "AZURE_API_KEY"
AZURE_ENDPOINT_URL = "AZURE_ENDPOINT_URL"


def _is_llama_model(name: str) -> bool:
    return "llama" in name.lower()


def _is_llama3_model(name: str) -> bool:
    return "llama-3" in name.lower()


def _is_mistral_model(name: str) -> bool:
    return "mistral" in name.lower()


def _is_openai_model(name: str) -> bool:
    """Check for OpenAI model naming conventions."""
    name = name.lower()
    return (
        name.startswith("gpt-")
        or name.startswith("o1")
        or name.startswith("o3")
        or name.startswith("o4")
    )


class AzureAIStreamError(Exception):
    """A chat-completions stream failed or ended before completing.

    `azure-ai-inference` does no error-event handling: a non-`data:` SSE line
    (e.g. an `event: error` frame) raises a bare `ValueError` from the update
    iterator, and an OpenAI-style `data: {"error": ...}` frame is parsed and
    then silently dropped, so the accumulator only sees a stream that ends
    without a finish reason. Both are raised as this error and classified as
    transient by `should_retry`: auto-streaming enabled by a display-only
    `on_stream` callback must not turn a retried condition into a permanently
    failed sample, nor into a successful but truncated output.
    """


class AzureAIAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        streaming: bool | Literal["auto"] = "auto",
        **model_args: Any,
    ):
        # record streaming preference (unset/"auto" streams when the caller
        # passes on_stream to generate; an explicit True/False overrides)
        self.streaming: bool | None = normalize_stream_arg(streaming, "streaming")

        # Check for explicit org prefix: azureai/moonshotai/kimi-k2.5 -> org=moonshotai
        # We keep the full model_name (including prefix) so it appears in logs
        # but use service_model_name() for actual API calls
        self.org_prefix: str | None = None
        if "/" in model_name:
            self.org_prefix = model_name.split("/", 1)[0]

        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            api_key_vars=[AZURE_API_KEY, AZUREAI_API_KEY],
            config=config,
        )

        # collect known model_args (then delete them so we can pass the rest on)
        def collect_model_arg(name: str) -> Any | None:
            nonlocal model_args
            value = model_args.get(name, None)
            if value is not None:
                model_args.pop(name)
            return value

        emulate_tools = collect_model_arg("emulate_tools")
        self.emulate_tools = (
            not not emulate_tools if emulate_tools is not None else None
        )

        # resolve api_key or managed identity (for Azure)
        self.token_provider = None
        if not self.api_key:
            self.api_key = os.environ.get(
                AZURE_API_KEY, os.environ.get(AZUREAI_API_KEY, None)
            )
        if not self.api_key:
            # try managed identity (Microsoft Entra ID)
            try:
                from azure.identity import (
                    DefaultAzureCredential,
                    get_bearer_token_provider,
                )

                self.token_provider = get_bearer_token_provider(
                    DefaultAzureCredential(),
                    os.environ.get(
                        AZUREAI_AUDIENCE,
                        "https://cognitiveservices.azure.com/.default",
                    ),
                )
            except ImportError:
                raise PrerequisiteError(
                    "ERROR: The AzureAI provider requires the `azure-identity` package for managed identity support."
                )
        if not self.api_key and not self.token_provider:
            raise environment_prerequisite_error(
                "AzureAI",
                [
                    AZURE_API_KEY,
                    AZUREAI_API_KEY,
                    "or managed identity (Entra ID)",
                ],
            )
        # resolve base url
        endpoint_url = model_base_url(
            base_url,
            [
                AZURE_ENDPOINT_URL,
                AZUREAI_ENDPOINT_URL,
                AZUREAI_BASE_URL,
            ],
        )
        if not endpoint_url:
            raise environment_prerequisite_error("AzureAI", AZUREAI_BASE_URL)
        self.endpoint_url = endpoint_url
        self.model_args = model_args

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        # emulate tools (auto for llama, opt-in for others)
        if self.emulate_tools is None and self.is_llama():
            self.emulate_tools = True
            handler: ChatAPIHandler | None = Llama31Handler(self.model_name)
        elif self.emulate_tools:
            handler = Llama31Handler(self.model_name)
        else:
            handler = None

        # resolve input
        if handler:
            input = handler.input_with_tools(input, tools)

        # prepare request (resolve streaming while building it, so the
        # ModelCall snapshot below matches the wire request)
        streaming = self.resolve_streaming()
        request = dict(
            messages=await chat_request_messages(input, handler, self.is_mistral()),
            **self.completion_params(config),
        )
        if streaming:
            request["stream"] = True
        # newer versions of vllm reject requests with tools or tool_choice if the
        # server hasn't been started explicitly with the --tool-call-parser and
        # --enable-auto-tool-choice flags
        if (not self.emulate_tools) and len(tools) > 0:
            request["tools"] = chat_tools(tools)
            request["tool_choice"] = chat_tool_choice(tool_choice)

        # create client (note the client needs to be created and closed
        # with each call so it can be cleaned up and not end up on another
        # event loop in a subsequent pass of eval)
        if self.api_key is not None:
            credential = AzureKeyCredential(self.api_key)
        elif self.token_provider is not None:
            credential = AzureKeyCredential(self.token_provider())
        else:
            raise PrerequisiteError(
                "Azure AI must have either an API key or token provider."
            )
        client = ChatCompletionsClient(
            endpoint=self.endpoint_url,
            credential=credential,
            model=self.service_model_name(),
            model_extras=self.model_args,
            transport=_HeaderRecordingTransport(),
        )

        model_call = set_active_model_event_call(
            request=request
            | dict(
                messages=[message.as_dict() for message in request["messages"]],
                tools=[tool.as_dict() for tool in request["tools"]]
                if request.get("tools", None) is not None
                else None,
            ),
            filter=openai_media_filter,
        )

        # make call
        try:
            if streaming:
                updates = cast(
                    AsyncStreamingChatCompletions,
                    await client.complete(**request),
                )
                try:
                    response = await azureai_completion_from_stream(updates)
                finally:
                    await updates.aclose()
            else:
                response = cast(
                    ChatCompletions,
                    await client.complete(**request),
                )

            model_call.set_response(response.as_dict())

            # a streamed response may end without a usage chunk (e.g. servers
            # that only report usage when stream_options.include_usage is
            # set, which the azure-ai-inference API does not expose) — warn
            # rather than under-count silently
            if streaming and response.usage is None:
                warn_once(
                    logger,
                    f"azureai model '{self.model_name}' reported no token "
                    "usage for a streamed response; pass -M streaming=false "
                    "if you require usage reporting.",
                )

            return ModelOutput(
                model=response.model,
                choices=chat_completion_choices(
                    response.model, response.choices, tools, handler
                ),
                usage=_azureai_model_usage(response.usage)
                if response.usage is not None
                else None,
                response_id=response.id or None,
            ), model_call

        except AzureError as ex:
            model_call.set_error({"error": {"message": str(ex.message)}})
            converted = self.handle_azure_error(ex)
            if (
                isinstance(converted, ModelOutput)
                and isinstance(ex, HttpResponseError)
                and ex.status_code is not None
            ):
                # an error status arrives before any output or usage; an error
                # without one (IncompleteReadError) broke off a response body
                converted._rejection = True
            return converted, model_call
        except AzureAIStreamError as ex:
            model_call.set_error({"error": {"message": str(ex)}})
            raise
        finally:
            await client.close()

    def completion_params(self, config: GenerateConfig) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if config.frequency_penalty is not None:
            params["frequency_penalty"] = config.frequency_penalty
        if config.presence_penalty is not None:
            params["presence_penalty"] = config.presence_penalty
        if config.temperature is not None:
            params["temperature"] = config.temperature
        if config.top_p is not None:
            params["top_p"] = config.top_p
        if config.max_tokens is not None:
            if needs_max_completion_tokens(self.model_family()):
                # complete() has no max_completion_tokens argument, so it goes in
                # the body via model_extras (which replaces the client's)
                params["model_extras"] = self.model_args | {
                    "max_completion_tokens": config.max_tokens
                }
            else:
                params["max_tokens"] = config.max_tokens
        if config.stop_seqs is not None:
            params["stop"] = config.stop_seqs
        if config.seed is not None:
            params["seed"] = config.seed

        return params

    def resolve_streaming(self) -> bool:
        """Whether to use the streaming API for this generate call.

        An explicit `streaming` model arg wins; when unset ("auto"), stream
        when the caller passed `on_stream` to `Model.generate()`. Unlike the
        openai provider's Azure chat-completions path (which never
        auto-streams because the SDK accumulator only keeps the first chunk's
        `content_filter_results`), the hand-rolled accumulation here
        preserves the last filter annotation seen per choice — the update
        that carries `finish_reason="content_filter"` also carries the
        results for the filtered content — so stop details survive
        streaming. (No config-based decline rules apply: this provider does
        not request features the streamed accumulation would be lossy for.)
        """
        if self.streaming is not None:
            return self.streaming
        return model_stream_requested()

    @override
    def max_tokens(self) -> int | None:
        if self.is_llama():
            return 2048  # llama2 and llama3 on azureai have context windows of 4096

        # Mistral uses a default of 8192 which is fine, so we don't mess with it
        # see: https://learn.microsoft.com/en-us/azure/ai-studio/how-to/deploy-models-mistral#request-schema
        elif self.is_mistral():
            return None

        # Not sure what do to about other model types... (there aren't currently any others)
        else:
            return DEFAULT_MAX_TOKENS

    @override
    def should_retry(self, ex: Exception) -> bool | RetryDecision:
        if isinstance(ex, AzureAIStreamError | IncompleteReadError):
            # the stream failed after HTTP 200: an in-band error (see
            # AzureAIStreamError) or the connection dropped mid-body
            # (IncompleteReadError is an HttpResponseError with no status)
            return RetryDecision.transient()
        if isinstance(ex, HttpResponseError) and ex.status_code is not None:
            if not is_retryable_http_status(ex.status_code):
                return RetryDecision.no()
            retry_after = parse_retry_after_from_exception(ex)
            if ex.status_code == 429:
                return RetryDecision.rate_limit(retry_after=retry_after)
            return RetryDecision.transient(retry_after=retry_after)
        if isinstance(ex, ServiceResponseError | ServiceRequestError):
            # connection-level failures (azure-core maps a server disconnect
            # while streaming the body to ServiceRequestError)
            return RetryDecision.transient()
        return RetryDecision.no()

    @override
    def is_auth_failure(self, ex: Exception) -> bool:
        if isinstance(ex, HttpResponseError):
            return ex.status_code == 401
        return False

    @override
    def collapse_user_messages(self) -> bool:
        return True

    @override
    def connection_key(self) -> str:
        return f"{self.initial_api_key}:{self.model_name}"

    def service_model_name(self) -> str:
        """Model name without any org prefix, for API calls."""
        if self.org_prefix:
            return self.model_name.replace(f"{self.org_prefix}/", "", 1)
        return self.model_name

    def is_llama(self) -> bool:
        return _is_llama_model(self.model_family())

    def is_llama3(self) -> bool:
        return _is_llama3_model(self.model_family())

    def is_mistral(self) -> bool:
        return _is_mistral_model(self.model_family())

    def is_openai_model(self) -> bool:
        """Check if this is an OpenAI model (gpt-*, o1, o3, o4, etc.)."""
        return _is_openai_model(self.model_family())

    @override
    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup.

        Maps AzureAI model names to their organization's canonical format.
        Users can explicitly specify org: azureai/moonshotai/kimi-k2.5 → moonshotai/kimi-k2.5
        Otherwise auto-detects for known models: azureai/gpt-4o → openai/gpt-4o
        """
        return self._canonical_model_name(self.service_model_name())

    @override
    def served_model_usage(self, output: ModelOutput) -> list[ServedModelUsage] | None:
        # an Azure AI model name is a deployment name, which need not name the
        # model the deployment serves
        if (
            output.usage is not None
            and output.model
            and output.model != self.service_model_name()
        ):
            return [
                ServedModelUsage(self._canonical_model_name(output.model), output.usage)
            ]
        return None

    def _canonical_model_name(self, base_name: str) -> str:
        # Explicit org prefix takes precedence
        if self.org_prefix:
            return f"{self.org_prefix}/{base_name}"
        # Auto-detect organization from model name
        if _is_openai_model(base_name):
            return f"openai/{base_name}"
        elif _is_mistral_model(base_name):
            return f"mistral/{base_name}"
        # For other models, return as-is and rely on fuzzy matching
        return base_name

    def handle_azure_error(self, ex: AzureError) -> ModelOutput | Exception:
        if isinstance(ex, HttpResponseError):
            response = str(ex.message)
            if "maximum context length" in response.lower():
                return ModelOutput.from_content(
                    model=self.model_name,
                    content=response,
                    stop_reason="model_length",
                )
            elif ex.status_code == 400:
                return ex

        raise ex


class _StreamChoice:
    """Accumulated state for one streamed choice."""

    def __init__(self) -> None:
        self.content: list[str] = []
        # keyed by wire index (or synthesized slot); each entry:
        # {"id", "function": {"name", "arguments": [fragments]}}
        self.tool_calls: dict[int, dict[str, Any]] = {}
        self.finish_reason: str | None = None
        self.content_filter_results: dict[str, Any] | None = None

    def tool_call_slot(self, fragment: dict[str, Any]) -> int:
        """Resolve which accumulated call a tool-call fragment belongs to.

        OpenAI-compatible servers attribute fragments with an `index`
        (azure-ai-inference doesn't declare the field, but the raw mapping
        carries it through). Without one, a fragment bearing an `id` starts
        a new call and bare argument fragments extend the latest.
        """
        index = fragment.get("index")
        if isinstance(index, int):
            return index
        if fragment.get("id") or not self.tool_calls:
            return max(self.tool_calls) + 1 if self.tool_calls else 0
        return max(self.tool_calls)


def _stream_read_failure(ex: ValueError) -> str | None:
    """Describe an SDK read failure that means the stream failed, else None.

    The SDK raises `ValueError` for anything it cannot parse; its "SSE event
    not supported" rejection of an `event: error` line is how a server-sent
    error event surfaces (the SDK stops before reading the event's data, so
    the server's message is lost). Any other rejected line (an SSE comment,
    `id:`, a non-error `event:` name, malformed JSON) is an endpoint the SDK
    cannot read at all — a permanent condition that must not be retried as
    transient.
    """
    message = str(ex)
    if "SSE event not supported" in message and re.search(
        r"\(line `b['\"]event:\s*error\b", message
    ):
        return f"server sent an error event ({message})"
    return None


async def _stream_updates(
    updates: AsyncIterator[StreamingChatCompletionsUpdate],
) -> AsyncIterator[StreamingChatCompletionsUpdate]:
    """Iterate an update stream, raising SDK read failures as `AzureAIStreamError`.

    Only failures raised by the iterator itself, and only those that indicate
    a failed stream (see `_stream_read_failure`), are converted; the
    accumulator's own errors propagate unchanged.
    """
    iterator = updates.__aiter__()
    while True:
        try:
            update = await iterator.__anext__()
        except StopAsyncIteration:
            return
        except ValueError as ex:
            failure = _stream_read_failure(ex)
            if failure is None:
                raise
            raise AzureAIStreamError(
                f"Streaming response could not be read: {failure}"
            ) from ex
        yield update


async def azureai_completion_from_stream(
    updates: AsyncIterator[StreamingChatCompletionsUpdate],
) -> ChatCompletions:
    """Consume an Azure AI chat-completions update stream into a completion.

    Reports each update once to the model layer's stream observer
    (`inspect_ai.model._stream`), which fans out to the caller's `on_stream`
    callback and the pending event's progress record. Accumulates all
    choices, but reports content deltas from the first choice only —
    interleaving multiple choices' fragments into the single delta stream
    would corrupt accumulating consumers. Content deltas are gated on
    `model_stream_requested()` (see `report_model_stream_delta`); the
    usage/heartbeat progress channel runs regardless.

    Updates are read through their raw mapping form (`azure.ai.inference`
    models are dict-backed) so undeclared fields — notably the per-choice
    `content_filter_results` Azure attaches — carry into the synthesized
    response for stop-details extraction. Tool-call fragments carry no index;
    a fragment bearing an `id` starts a new call and bare argument fragments
    extend the latest one.
    """
    report_model_stream_start()
    completion_id: str | None = None
    created: int | None = None
    model: str | None = None
    usage: dict[str, Any] | None = None
    choices: dict[int, _StreamChoice] = {}

    async for update in _stream_updates(updates):
        completion_id = completion_id or update.get("id")
        created = created if created is not None else update.get("created")
        model = model or update.get("model")
        update_usage = update.get("usage")
        if update_usage is not None:
            usage = update_usage
            report_model_stream_progress(update_usage.get("completion_tokens"))

        # report deltas from the first choice only, and only when an
        # on_stream consumer is present (see report_model_stream_delta) —
        # accumulation into the completion always runs
        deltas_requested = model_stream_requested()
        reported = False
        for update_choice in update.get("choices") or []:
            index = update_choice.get("index", 0)
            choice = choices.setdefault(index, _StreamChoice())
            if update_choice.get("finish_reason") is not None:
                choice.finish_reason = update_choice["finish_reason"]
            filter_results = update_choice.get("content_filter_results")
            if filter_results:
                choice.content_filter_results = filter_results
            delta = update_choice.get("delta") or {}
            report = index == 0 and deltas_requested
            content = delta.get("content")
            if content:
                choice.content.append(content)
                if report:
                    await report_model_stream_delta(StreamTextEvent(text=content))
                    reported = True
            for tool_call in delta.get("tool_calls") or []:
                function = tool_call.get("function") or {}
                arguments = function.get("arguments") or ""
                slot = choice.tool_call_slot(tool_call)
                current = choice.tool_calls.setdefault(
                    slot,
                    {"id": None, "function": {"name": None, "arguments": []}},
                )
                current["id"] = current["id"] or tool_call.get("id")
                current_function = current["function"]
                current_function["name"] = current_function["name"] or function.get(
                    "name"
                )
                if arguments:
                    current_function["arguments"].append(arguments)
                if report:
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=current["id"],
                            function=current_function["name"],
                            arguments=arguments,
                        )
                    )
                    reported = True
        if not reported and update_usage is None:
            report_model_stream_progress()

    # an error frame the SDK dropped (see AzureAIStreamError) leaves a stream
    # with no choices, or choices that never reached a finish reason — fail
    # rather than return a successful, silently truncated completion
    if not choices:
        raise AzureAIStreamError(
            "Streaming response ended without delivering any choices."
        )
    if any(choice.finish_reason is None for choice in choices.values()):
        raise AzureAIStreamError(
            "Streaming response ended without delivering a finish reason "
            "(an in-band error frame may have been dropped by the SDK)."
        )

    response: dict[str, Any] = {
        "id": completion_id or "",
        "created": created or 0,
        "model": model or "",
        "object": "chat.completion",
        "choices": [
            {
                "index": index,
                "finish_reason": choice.finish_reason,
                "message": {
                    "role": "assistant",
                    "content": "".join(choice.content),
                }
                | (
                    {
                        "tool_calls": [
                            {
                                "id": tool_call["id"] or f"tool_call_{index}_{slot}",
                                "type": "function",
                                "function": {
                                    "name": tool_call["function"]["name"] or "",
                                    "arguments": "".join(
                                        tool_call["function"]["arguments"]
                                    ),
                                },
                            }
                            for slot, tool_call in sorted(choice.tool_calls.items())
                        ]
                    }
                    if choice.tool_calls
                    else {}
                ),
            }
            | (
                {"content_filter_results": choice.content_filter_results}
                if choice.content_filter_results
                else {}
            )
            for index, choice in sorted(choices.items())
        ],
    }
    if usage is not None:
        response["usage"] = usage
    return ChatCompletions(response)


async def chat_request_messages(
    messages: list[ChatMessage],
    handler: ChatAPIHandler | None,
    is_mistral: bool = False,
) -> list[ChatRequestMessage]:
    chat_messages = [
        await chat_request_message(message, handler) for message in messages
    ]
    if is_mistral:
        chat_messages = functools.reduce(mistral_message_reducer, chat_messages, [])

    return chat_messages


def mistral_message_reducer(
    messages: list[ChatRequestMessage],
    message: ChatRequestMessage,
) -> list[ChatRequestMessage]:
    """Fold any user messages found immediately after tool messages into the last tool message."""
    if (
        len(messages) > 0
        and isinstance(messages[-1], ToolMessage)
        and isinstance(message, UserMessage)
    ):
        messages[-1] = fold_user_message_into_tool_message(messages[-1], message)
    else:
        messages.append(message)

    return messages


def fold_user_message_into_tool_message(
    tool_message: ToolMessage,
    user_message: UserMessage,
) -> ToolMessage:
    def convert_content_items_to_string(list_content: list[ContentItem]) -> str:
        if not all(
            isinstance(item, (TextContentItem | ImageContentItem))
            for item in list_content
        ):
            raise TypeError(
                "Expected all items to be TextContentItem or ImageContentItem"
            )

        parts = []
        for item in list_content:
            if isinstance(item, TextContentItem):
                parts.append(item.text)
            elif isinstance(item, ImageContentItem):
                parts.append(f"[Image: {item.image_url.url}]")
            else:
                raise ValueError("Unexpected content item type")
        return "".join(parts)

    def normalise_content(
        content: str | list[ContentItem] | None,
    ) -> str | None:
        return (
            None
            if content is None
            else convert_content_items_to_string(content)
            if isinstance(content, list)
            else content
        )

    tool_content = normalise_content(tool_message.content)
    user_content = normalise_content(user_message.content)

    return ToolMessage(
        content=(tool_content or "") + (user_content or ""),
        tool_call_id=tool_message.tool_call_id,
    )


async def chat_request_message(
    message: ChatMessage, handler: ChatAPIHandler | None
) -> ChatRequestMessage:
    if isinstance(message, ChatMessageSystem):
        return SystemMessage(content=message.text)
    elif isinstance(message, ChatMessageUser):
        return UserMessage(
            content=message.content
            if isinstance(message.content, str)
            else [await chat_content_item(item) for item in message.content]
        )
    elif isinstance(message, ChatMessageTool):
        return ToolMessage(
            content=(
                f"Error: {message.error.message}" if message.error else message.text
            ),
            tool_call_id=str(message.tool_call_id),
        )
    else:
        if message.tool_calls:
            if handler:
                return AssistantMessage(
                    content=handler.assistant_message(message)["content"]
                )
            else:
                return AssistantMessage(
                    content=message.text or None,
                    tool_calls=[chat_tool_call(call) for call in message.tool_calls],
                )
        else:
            return AssistantMessage(content=message.text)


async def chat_content_item(content: Content) -> ContentItem:
    if isinstance(content, ContentText):
        return TextContentItem(text=content.text)
    elif isinstance(content, ContentImage):
        return ImageContentItem(
            image_url=ImageUrl(
                url=inline_media_data_uri(content.image, "image"),
                detail=content.detail,
            )
        )
    else:
        raise RuntimeError("Azure AI models do not support audio or video inputs.")


def chat_tool_call(tool_call: ToolCall) -> ChatCompletionsToolCall:
    return ChatCompletionsToolCall(
        id=tool_call.id,
        function=FunctionCall(
            name=tool_call.function, arguments=json.dumps(tool_call.arguments)
        ),
    )


def chat_tools(tools: list[ToolInfo]) -> list[ChatCompletionsToolDefinition]:
    return [chat_tool_definition(tool) for tool in tools]


def chat_tool_definition(tool: ToolInfo) -> ChatCompletionsToolDefinition:
    return ChatCompletionsToolDefinition(
        function=FunctionDefinition(
            name=tool.name,
            description=tool.description,
            parameters=json_schema_dump(
                tool.parameters, exclude=JSON_SCHEMA_EXTENDED_FIELDS
            ),
        )
    )


def chat_tool_choice(
    tool_choice: ToolChoice,
) -> str | ChatCompletionsToolChoicePreset | ChatCompletionsNamedToolChoice:
    if isinstance(tool_choice, ToolFunction):
        return ChatCompletionsNamedToolChoice(
            function=ChatCompletionsNamedToolChoiceFunction(name=tool_choice.name)
        )
    elif tool_choice == "auto":
        return ChatCompletionsToolChoicePreset.AUTO
    elif tool_choice == "none":
        return ChatCompletionsToolChoicePreset.NONE
    elif tool_choice == "any":
        return ChatCompletionsToolChoicePreset.REQUIRED


def chat_completion_choices(
    model: str,
    choices: list[ChatChoice],
    tools: list[ToolInfo],
    handler: ChatAPIHandler | None,
) -> list[ChatCompletionChoice]:
    choices = copy(choices)
    choices.sort(key=lambda c: c.index)
    return [
        chat_complection_choice(model, choice, tools, handler) for choice in choices
    ]


def chat_complection_choice(
    model: str,
    choice: ChatChoice,
    tools: list[ToolInfo],
    handler: ChatAPIHandler | None,
) -> ChatCompletionChoice:
    return ChatCompletionChoice(
        message=chat_completion_assistant_message(
            model, choice.message, tools, handler
        ),
        stop_reason=chat_completion_stop_reason(choice.finish_reason),
        # best-effort: azure.ai.inference may surface content_filter_results
        stop_details=collect_stop_details(
            "azureai", logger, lambda: openai_stop_details(choice)
        ),
    )


def chat_completion_assistant_message(
    model: str,
    response: ChatResponseMessage,
    tools: list[ToolInfo],
    handler: ChatAPIHandler | None,
) -> ChatMessageAssistant:
    if handler:
        return handler.parse_assistant_response(response.content, tools)
    else:
        return ChatMessageAssistant(
            content=response.content or "",
            tool_calls=[
                chat_completion_tool_call(call, tools) for call in response.tool_calls
            ]
            if response.tool_calls is not None
            else None,
            model=model,
        )


def chat_completion_tool_call(
    tool_call: ChatCompletionsToolCall, tools: list[ToolInfo]
) -> ToolCall:
    return parse_tool_call(
        tool_call.id, tool_call.function.name, tool_call.function.arguments, tools
    )


def chat_completion_stop_reason(reason: str) -> StopReason:
    match reason:
        case CompletionsFinishReason.STOPPED:
            return "stop"

        case CompletionsFinishReason.TOKEN_LIMIT_REACHED:
            return "max_tokens"

        case CompletionsFinishReason.CONTENT_FILTERED:
            return "content_filter"

        case CompletionsFinishReason.TOOL_CALLS:
            return "tool_calls"

        case _:
            return "unknown"


def _azureai_model_usage(usage: CompletionsUsage) -> ModelUsage:
    """Convert Azure AI inference usage to `ModelUsage`.

    `CompletionsUsage` does not declare the `prompt_tokens_details` /
    `completion_tokens_details` fields, so the SDK keeps them as mapping
    entries. Cached prompt tokens are included in `prompt_tokens` and are
    moved to `input_tokens_cache_read`, as `model_usage_from_openai()` does.
    """
    cached_tokens = _azureai_usage_detail(
        usage, "prompt_tokens_details", "cached_tokens"
    )
    reasoning_tokens = _azureai_usage_detail(
        usage, "completion_tokens_details", "reasoning_tokens"
    )
    return ModelUsage(
        input_tokens=usage.prompt_tokens - (cached_tokens or 0),
        output_tokens=usage.completion_tokens,
        input_tokens_cache_read=cached_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=usage.total_tokens,
    )


def _azureai_usage_detail(
    usage: CompletionsUsage, details: str, field: str
) -> int | None:
    """Read a token count from a usage details mapping (`None` when absent)."""
    value: Any = usage.get(details)
    if isinstance(value, Mapping):
        count = value.get(field)
    else:
        count = getattr(value, field, None)
    return count if isinstance(count, int) else None
