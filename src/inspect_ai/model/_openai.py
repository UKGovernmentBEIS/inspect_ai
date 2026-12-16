import functools
import json
import logging
from collections.abc import AsyncIterable, AsyncIterator, Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, NamedTuple, TypeAlias, cast

if TYPE_CHECKING:
    from inspect_ai.model._model import RetryDecision

from openai import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    ContentFilterFinishReasonError,
    LengthFinishReasonError,
    OpenAIError,
    RateLimitError,
)
from openai.lib.streaming.chat import ChatCompletionStreamState
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionAssistantMessageParam,
    ChatCompletionChunk,
    ChatCompletionContentPartImageParam,
    ChatCompletionContentPartInputAudioParam,
    ChatCompletionContentPartParam,
    ChatCompletionContentPartRefusalParam,
    ChatCompletionContentPartTextParam,
    ChatCompletionDeveloperMessageParam,
    ChatCompletionFunctionToolParam,
    ChatCompletionMessage,
    ChatCompletionMessageFunctionToolCall,
    ChatCompletionMessageFunctionToolCallParam,
    ChatCompletionMessageParam,
    ChatCompletionMessageToolCallParam,
    ChatCompletionMessageToolCallUnion,
    ChatCompletionNamedToolChoiceParam,
    ChatCompletionSystemMessageParam,
    ChatCompletionToolChoiceOptionParam,
    ChatCompletionToolMessageParam,
    ChatCompletionToolParam,
    ChatCompletionUserMessageParam,
)
from openai.types.chat.chat_completion import Choice, ChoiceLogprobs
from openai.types.chat.chat_completion_content_part_param import File, FileFile
from openai.types.chat.chat_completion_message_function_tool_call import Function
from openai.types.completion_usage import CompletionUsage, PromptTokensDetails
from openai.types.shared_params.function_definition import FunctionDefinition
from pydantic import JsonValue

from inspect_ai._util.constants import BASE_64_DATA_REMOVED, NO_CONTENT
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentVideo,
)
from inspect_ai._util.http import (
    is_retryable_http_status,
    parse_retry_after_from_exception,
)
from inspect_ai._util.images import as_data_uri, inline_media_data_uri
from inspect_ai.model._call_tools import parse_tool_call
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._internal import (
    CONTENT_INTERNAL_TAG,
    content_internal_tag,
    parse_content_with_internal_blocks,
)
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    Logprob,
    Logprobs,
    TopLogprob,
)
from inspect_ai.model._openrouter_reasoning import (
    openrouter_reasoning_details_to_reasoning,
)
from inspect_ai.model._reasoning import (
    ReasoningCapsule,
    parse_content_with_reasoning,
    reasoning_to_think_tag,
    split_content_with_reasoning,
)
from inspect_ai.tool import ToolCall, ToolChoice, ToolFunction, ToolInfo
from inspect_ai.util._json import json_schema_dump
from inspect_ai.util._limit import usage_reported

from ._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from ._model_output import (
    ModelOutput,
    ModelUsage,
    StopCategory,
    StopDetails,
    StopReason,
    as_stop_reason,
    collect_stop_details,
    truncated_stop_reason,
)
from ._openai_models import is_gpt_5_model, is_o_series_model, openai_gpt_version
from ._stream import (
    NoStreamDataError,
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_progress,
    report_model_stream_start,
)

logger = logging.getLogger(__name__)


class OpenAIResponseError(OpenAIError):
    def __init__(self, code: str, message: str, response_id: str | None = None) -> None:
        self.code = code
        self.message = message
        self.response_id = response_id

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def supports_explicit_prompt_cache(model_name: str) -> bool:
    """Explicit (marked) prompt-cache breakpoints shipped with gpt-5.6; earlier models are implicit-only."""
    version = openai_gpt_version(model_name)
    return version is not None and version >= (5, 6)


# Roles this provider emits `prompt_cache_breakpoint` for in Chat Completions
# (user, system/developer). Keep in sync with `_openai_system_content` and
# `openai_chat_completion_part`; `resolve_explicit_prompt_cache` uses this to
# detect a mark in an unsupported position.
_CACHE_BREAKPOINT_SUPPORTED_ROLES = {"user", "system"}
# Responses API also emits `prompt_cache_breakpoint` on tool-result text parts
# (`_openai_responses_function_call_output`, `_openai_responses_custom_tool_call_output`);
# tool errors and native-replay bypasses are excluded separately in
# `resolve_explicit_prompt_cache` and `has_bypassed_cache_breakpoint`.
_RESPONSES_CACHE_BREAKPOINT_SUPPORTED_ROLES = {"user", "system", "tool"}


def _cache_breakpoint(block: ContentText) -> bool:
    """Whether `block` requests an explicit cache breakpoint.

    Uses `getattr` since Inspect's local response cache persists pickled
    `ModelOutput` objects across version upgrades; unpickling bypasses
    pydantic defaults, so a `ContentText` pickled before this field existed
    genuinely lacks the attribute. A missing attribute means unmarked.
    """
    return bool(getattr(block, "cache_breakpoint", None))


def count_cache_breakpoints(
    messages: list[ChatMessage],
    roles: Collection[str] | None = None,
    require_text: bool = False,
) -> int:
    """Number of `ContentText.cache_breakpoint` marks across `messages`.

    Args:
        messages: Messages to scan.
        roles: If given, count marks only on messages with one of these roles.
        require_text: If True, only count marks on blocks with non-empty
            text (an empty text block can't itself carry the marker — the
            API rejects empty text content parts — so a mark on one can't be
            represented at all).
    """
    return sum(
        1
        for message in messages
        if (roles is None or message.role in roles)
        if isinstance(message.content, list)
        for content in message.content
        if isinstance(content, ContentText) and _cache_breakpoint(content)
        if not require_text or content.text
    )


def resolve_explicit_prompt_cache(
    messages: list[ChatMessage],
    model_name: str,
    cache_prompt: Literal["auto"] | bool | None,
    *,
    responses_api: bool = False,
) -> bool:
    """Whether `messages` should switch this request to OpenAI's explicit prompt-cache mode.

    True only when every `ContentText.cache_breakpoint` mark in `messages` is
    in a supported position (non-empty user/system text blocks, plus non-error
    tool result text blocks when `responses_api` is True), the model is
    gpt-5.6+, and `cache_prompt` hasn't disabled caching. Any mark in an
    unsupported position (assistant, tool content on Chat Completions, errored
    tool result, empty text block) forces the whole request back to normal
    implicit caching, rather than honoring some marks and silently dropping
    others.

    No cap is applied on the number of marks: OpenAI documents a per-request
    write budget but not a hard limit on `prompt_cache_breakpoint` count.
    """
    if cache_prompt is False:
        return False
    if not supports_explicit_prompt_cache(model_name):
        return False
    total_marks = count_cache_breakpoints(messages)
    if total_marks == 0:
        return False
    supported_roles = (
        _RESPONSES_CACHE_BREAKPOINT_SUPPORTED_ROLES
        if responses_api
        else _CACHE_BREAKPOINT_SUPPORTED_ROLES
    )
    representable_messages = (
        [
            m
            for m in messages
            if not (isinstance(m, ChatMessageTool) and m.error is not None)
        ]
        if responses_api
        else messages
    )
    representable_marks = count_cache_breakpoints(
        representable_messages, roles=supported_roles, require_text=True
    )
    return representable_marks == total_marks


def apply_initial_system_checkpoint(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Add an automatic checkpoint at the end of the initial system/developer block.

    Only called once a request has already switched to explicit mode. The
    caller's own mark(s) place their boundary, but the leading
    system/developer block plus preceding tools form a cumulative prefix
    with no boundary of its own — marking the end of that block gives it
    one.

    Does nothing when there's no leading system/developer block, nothing
    follows it, or it already carries a caller mark. Returns a new list;
    never mutates the input.
    """
    i = 0
    while i < len(messages) and isinstance(messages[i], ChatMessageSystem):
        i += 1
    if i == 0 or i >= len(messages):
        return messages
    leading = messages[:i]
    if count_cache_breakpoints(leading) > 0:
        return messages

    last = cast(ChatMessageSystem, leading[-1])
    if isinstance(last.content, str):
        if not last.content:
            return messages
        marked_last: ChatMessage = last.model_copy(
            update={"content": [ContentText(text=last.content, cache_breakpoint=True)]}
        )
    else:
        blocks = list(last.content)
        mark_at: int | None = None
        for j in range(len(blocks) - 1, -1, -1):
            block = blocks[j]
            if isinstance(block, ContentText) and block.text:
                mark_at = j
                break
        if mark_at is None:
            return messages
        marked_block = cast(ContentText, blocks[mark_at])
        blocks[mark_at] = marked_block.model_copy(update={"cache_breakpoint": True})
        marked_last = last.model_copy(update={"content": blocks})

    return [*messages[: i - 1], marked_last, *messages[i:]]


def reasons_by_default_model(model_name: str) -> bool:
    """gpt-5.5+ reason at the server default effort when none is requested.

    In that state the API rejects sampling params (`temperature`, `top_p`,
    logprobs); gpt-5.1 through gpt-5.4 accept them when no effort is set.
    """
    version = openai_gpt_version(model_name)
    return version is not None and version >= (5, 5)


def needs_max_completion_tokens(model_name: str) -> bool:
    return is_gpt_5_model(model_name) or is_o_series_model(model_name)


# OpenAI model-name tokens that identify non-generative models (embeddings,
# audio, image, moderation). These must never be treated as a "latest"/frontier
# chat model by is_latest_model().
_NON_GENERATIVE_TOKENS = (
    "embedding",
    "whisper",
    "dall-e",
    "tts",
    "moderation",
    "image-1",
    "sora",
)


def is_latest_model(model_name: str) -> bool:
    """Detect an OpenAI predeployment/codename model as the current frontier.

    OpenAI sometimes exposes pre-release models under internal code names (e.g.
    `foo-bar-22`) that match none of the known naming conventions. Treat any such
    unrecognized name as the latest model so it gets frontier behavior. The
    Anthropic provider does the same for a Claude release it doesn't list.
    """
    name = model_name.lower().removeprefix("openai.")  # bedrock api_model_name prefix
    if any(token in name for token in _NON_GENERATIVE_TOKENS):
        return False
    if is_gpt_5_model(name) or is_o_series_model(name):
        return False
    if "gpt" in name or "codex" in name or "deep-research" in name:
        return False
    return True


def openai_chat_tool_call(tool_call: ToolCall) -> ChatCompletionMessageToolCallUnion:
    return ChatCompletionMessageFunctionToolCall(
        type="function",
        id=tool_call.id,
        function=Function(
            name=tool_call.function, arguments=json.dumps(tool_call.arguments)
        ),
    )


def openai_chat_tool_call_param(
    tool_call: ToolCall,
) -> ChatCompletionMessageToolCallParam:
    return ChatCompletionMessageFunctionToolCallParam(
        id=tool_call.id,
        function=dict(
            name=tool_call.function, arguments=json.dumps(tool_call.arguments)
        ),
        type="function",
    )


async def _openai_system_content(
    message: ChatMessage, cache_breakpoints: bool
) -> str | list[ChatCompletionContentPartTextParam]:
    r"""`message`'s content for a Chat Completions system/developer/user-role message.

    Keeps the flattened-string wire shape unless a breakpoint is actually
    honored. When honored, blocks are split only at the marked boundaries —
    unmarked runs on either side stay joined with `"\n"`, same as the
    flattened representation.
    """
    if isinstance(message.content, str) or not cache_breakpoints:
        return message.text
    if not any(
        isinstance(c, ContentText) and _cache_breakpoint(c) for c in message.content
    ):
        return message.text
    parts: list[ChatCompletionContentPartTextParam] = []
    run: list[str] = []
    for c in message.content:
        if not isinstance(c, ContentText):
            continue
        run.append(c.text)
        if _cache_breakpoint(c) and run:
            part = ChatCompletionContentPartTextParam(type="text", text="\n".join(run))
            part["prompt_cache_breakpoint"] = {"mode": "explicit"}
            parts.append(part)
            run = []
    if run:
        trailing_text = "\n".join(run)
        if trailing_text:
            parts.append(
                ChatCompletionContentPartTextParam(type="text", text=trailing_text)
            )
        elif parts:
            # an empty text part can't stand on its own (the API rejects
            # it), so fold its separator(s) into the previous part instead
            parts[-1]["text"] += "\n" * len(run)
    return parts


async def openai_chat_completion_part(
    content: Content,
    cache_breakpoints: bool = False,
) -> ChatCompletionContentPartParam:
    if content.type == "text":
        part = ChatCompletionContentPartTextParam(type="text", text=content.text)
        if (
            cache_breakpoints
            and isinstance(content, ContentText)
            and _cache_breakpoint(content)
        ):
            part["prompt_cache_breakpoint"] = {"mode": "explicit"}
        return part
    elif content.type == "image":
        image_url = inline_media_data_uri(content.image, "image")
        detail = content.detail

        return ChatCompletionContentPartImageParam(
            type="image_url",
            image_url=dict(
                url=image_url, detail="high" if detail == "original" else detail
            ),
        )
    elif content.type == "audio":
        audio_data_uri = inline_media_data_uri(
            content.audio,
            "audio",
            mime_type_hint=("audio/mpeg" if content.format == "mp3" else "audio/wav"),
        )
        audio_data = audio_data_uri.split("base64,")[1]

        return ChatCompletionContentPartInputAudioParam(
            type="input_audio", input_audio=dict(data=audio_data, format=content.format)
        )
    elif content.type == "document":
        document_data_uri = inline_media_data_uri(
            content.document, "document", mime_type_hint=content.mime_type
        )

        return File(
            type="file",
            file=FileFile(file_data=document_data_uri, filename=content.filename),
        )
    else:
        raise RuntimeError(
            "Video content is not currently supported by Open AI chat models."
        )


async def openai_chat_message(
    message: ChatMessage,
    system_role: Literal["user", "system", "developer"] = "system",
    reasoning_handler: Callable[[ContentReasoning], dict[str, JsonValue] | str]
    | None = None,
    cache_breakpoints: bool = False,
    *,
    video_handler: Callable[[ContentVideo], ChatCompletionContentPartParam]
    | None = None,
) -> ChatCompletionMessageParam:
    if message.role == "system":
        match system_role:
            case "user":
                return ChatCompletionUserMessageParam(
                    role="user",
                    content=await _openai_system_content(message, cache_breakpoints),
                )
            case "system":
                return ChatCompletionSystemMessageParam(
                    role=message.role,
                    content=await _openai_system_content(message, cache_breakpoints),
                )
            case "developer":
                return ChatCompletionDeveloperMessageParam(
                    role="developer",
                    content=await _openai_system_content(message, cache_breakpoints),
                )
    elif message.role == "user":
        return ChatCompletionUserMessageParam(
            role=message.role,
            content=(
                message.content
                if isinstance(message.content, str)
                else [
                    video_handler(content)
                    if isinstance(content, ContentVideo) and video_handler is not None
                    else await openai_chat_completion_part(content, cache_breakpoints)
                    for content in message.content
                ]
            ),
        )
    elif message.role == "assistant":
        # create param
        content, extra_body = openai_assistant_content(message, reasoning_handler)
        if message.tool_calls:
            assistant_param = ChatCompletionAssistantMessageParam(
                role=message.role,
                content=content,
                tool_calls=[
                    openai_chat_tool_call_param(call) for call in message.tool_calls
                ],
            )
        else:
            assistant_param = ChatCompletionAssistantMessageParam(
                role=message.role, content=content
            )

        # apply extra_body
        if extra_body:
            assistant_param = cast(
                ChatCompletionAssistantMessageParam, assistant_param | extra_body
            )

        # return param
        return assistant_param
    elif message.role == "tool":
        return ChatCompletionToolMessageParam(
            role=message.role,
            content=(
                f"Error: {message.error.message}" if message.error else message.text
            ),
            tool_call_id=str(message.tool_call_id),
        )
    else:
        raise ValueError(f"Unexpected message role {message.role}")


async def messages_to_openai(
    messages: list[ChatMessage],
    system_role: Literal["user", "system", "developer"] = "system",
    cache_breakpoints: bool = False,
) -> list[ChatCompletionMessageParam]:
    """Convert messages to OpenAI Completions API compatible messages.

    Args:
       messages: List of messages to convert
       system_role: Role to use for system messages (newer OpenAI models use "developer" rather than "system").
       cache_breakpoints: Honor `ContentText.cache_breakpoint` on user message text parts (gpt-5.6+ explicit prompt caching only; the caller is responsible for model/layout gating).
    """
    return [
        await openai_chat_message(
            message, system_role, cache_breakpoints=cache_breakpoints
        )
        for message in messages
    ]


def fill_empty_assistant_content(
    messages: list[ChatCompletionMessageParam],
) -> list[ChatCompletionMessageParam]:
    """Replace empty assistant message content with NO_CONTENT.

    Some services (e.g. Moonshot, and CloudFlare gateway-hosted models)
    reject requests that replay an assistant message with empty content.
    """
    for message in messages:
        if message["role"] == "assistant" and not message.get("content"):
            message["content"] = NO_CONTENT
    return messages


def openai_completion_params(
    model: str,
    config: GenerateConfig,
    tools: bool,
    schema_exclude: set[str] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = dict(model=model)
    if config.max_tokens is not None:
        params["max_tokens"] = config.max_tokens
    if config.frequency_penalty is not None:
        params["frequency_penalty"] = config.frequency_penalty
    if config.stop_seqs is not None:
        params["stop"] = config.stop_seqs
    if config.presence_penalty is not None:
        params["presence_penalty"] = config.presence_penalty
    if config.logit_bias is not None:
        params["logit_bias"] = config.logit_bias
    if config.seed is not None:
        params["seed"] = config.seed
    if config.temperature is not None:
        params["temperature"] = config.temperature
    if config.top_p is not None:
        params["top_p"] = config.top_p
    if config.num_choices is not None:
        params["n"] = config.num_choices
    if config.logprobs is not None:
        params["logprobs"] = config.logprobs
    if config.top_logprobs is not None:
        params["top_logprobs"] = config.top_logprobs
    if tools and config.parallel_tool_calls is not None:
        params["parallel_tool_calls"] = config.parallel_tool_calls
    if config.reasoning_effort is not None:
        params["reasoning_effort"] = config.reasoning_effort
    if config.response_schema is not None:
        params["response_format"] = dict(
            type="json_schema",
            json_schema=dict(
                name=config.response_schema.name,
                schema=json_schema_dump(
                    config.response_schema.json_schema, exclude=schema_exclude
                ),
                description=config.response_schema.description,
                strict=config.response_schema.strict,
            ),
        )
    # Build extra_body: user-supplied entries first, then prompt_logprobs.
    # "metadata" is excluded (never supported for completions as it requires 'store').
    extra_body: dict[str, Any] = {}
    if config.extra_body:
        extra_body.update(
            {k: v for k, v in config.extra_body.items() if k != "metadata"}
        )
    if config.prompt_logprobs is not None:
        extra_body["prompt_logprobs"] = config.prompt_logprobs
    if extra_body:
        params["extra_body"] = extra_body

    return params


def openai_assistant_content(
    message: ChatMessageAssistant,
    reasoning_handler: Callable[[ContentReasoning], dict[str, JsonValue] | str]
    | None = None,
) -> tuple[str, dict[str, JsonValue]]:
    # In agent bridge scenarios, we could encounter concepts such as reasoning and
    # .internal use in the ChatMessageAssistant that are not supported by the OpenAI
    # choices API. This code smuggles that data into the plain text so that it
    # survives multi-turn round trips.

    # resolve reasoning handler -- sometimes reasoning should be represented by
    # extra_body (e.g. reasoning_details for openrouter). the reasoning_handler
    # provides a hook for this
    reasoning_handler = reasoning_handler or default_reasoning_handler

    if isinstance(message.content, str):
        return message.content, {}
    else:
        content = ""
        extra_body: dict[str, JsonValue] = {}
        for c in message.content:
            if c.type == "reasoning":
                c_reasoning = reasoning_handler(c)
                if isinstance(c_reasoning, dict):
                    extra_body = {**extra_body, **c_reasoning}
                else:
                    content = f"{content}\n{c_reasoning}\n"

            elif c.type == "text":
                content = f"{content}\n{c.text}"
                if c.internal is not None:
                    content = f"{content}\n<{content_internal_tag(c.internal)}>\n"

    return content, extra_body


def default_reasoning_handler(
    reasoning: ContentReasoning,
) -> dict[str, JsonValue] | str:
    # check for an internal field with a source
    if str(reasoning.internal) in [
        "reasoning",
        "reasoning_content",
        "reasoning_details",
    ]:
        extra_body: dict[str, JsonValue] = {}
        extra_body[str(reasoning.internal)] = reasoning.reasoning
        return extra_body
    else:
        return reasoning_to_think_tag(reasoning)


def openai_chat_choices(choices: list[ChatCompletionChoice]) -> list[Choice]:
    oai_choices: list[Choice] = []

    for index, choice in enumerate(choices):
        content, _ = openai_assistant_content(choice.message)
        if choice.message.tool_calls:
            tool_calls = [openai_chat_tool_call(tc) for tc in choice.message.tool_calls]
        else:
            tool_calls = None
        message = ChatCompletionMessage(
            role="assistant", content=content, tool_calls=tool_calls
        )
        oai_choices.append(
            Choice(
                finish_reason=openai_finish_reason(truncated_stop_reason(choice)),
                index=index,
                message=message,
                logprobs=ChoiceLogprobs(**choice.logprobs.model_dump())
                if choice.logprobs is not None
                else None,
            )
        )

    return oai_choices


def openai_completion_usage(usage: ModelUsage) -> CompletionUsage:
    input_tokens_cache_read = usage.input_tokens_cache_read or 0
    input_tokens_cache_write = usage.input_tokens_cache_write or 0
    prompt_tokens_details = (
        PromptTokensDetails(
            cached_tokens=input_tokens_cache_read,
            cache_write_tokens=input_tokens_cache_write,
        )
        if usage.input_tokens_cache_read is not None
        or usage.input_tokens_cache_write is not None
        else None
    )
    return CompletionUsage(
        completion_tokens=usage.output_tokens,
        prompt_tokens=(
            usage.input_tokens + input_tokens_cache_read + input_tokens_cache_write
        ),
        prompt_tokens_details=prompt_tokens_details,
        total_tokens=usage.total_tokens,
    )


def openai_finish_reason(
    stop_reason: StopReason,
) -> Literal["stop", "length", "tool_calls", "content_filter", "function_call"]:
    match stop_reason:
        case "stop" | "tool_calls" | "content_filter":
            return stop_reason
        case "max_tokens" | "model_length":
            return "length"
        case _:
            return "stop"


def openai_chat_tool_param(
    tool: ToolInfo, exclude: set[str] | None = None
) -> ChatCompletionToolParam:
    function = FunctionDefinition(
        name=tool.name,
        description=tool.description,
        parameters=json_schema_dump(tool.parameters, exclude=exclude),
    )
    return ChatCompletionFunctionToolParam(type="function", function=function)


def openai_chat_tools(
    tools: list[ToolInfo], exclude: set[str] | None = None
) -> list[ChatCompletionToolParam]:
    return [openai_chat_tool_param(tool, exclude=exclude) for tool in tools]


def openai_chat_tool_choice(
    tool_choice: ToolChoice,
) -> ChatCompletionToolChoiceOptionParam:
    if isinstance(tool_choice, ToolFunction):
        return ChatCompletionNamedToolChoiceParam(
            type="function", function=dict(name=tool_choice.name)
        )
    # openai supports 'any' via the 'required' keyword
    elif tool_choice == "any":
        return "required"
    else:
        return tool_choice


def chat_tool_calls_from_openai(
    message: ChatCompletionMessage, tools: list[ToolInfo]
) -> list[ToolCall] | None:
    if message.tool_calls:
        return [
            parse_tool_call(call.id, call.function.name, call.function.arguments, tools)
            for call in message.tool_calls
            # TODO: For now, we don't yet support "custom" tool calls
            if call.type == "function"
        ]
    else:
        return None


async def messages_from_openai(
    messages: list[ChatCompletionMessageParam],
    model: str | None = None,
) -> list[ChatMessage]:
    """Convert OpenAI Completions API messages into Inspect messages.

    Args:
        messages: OpenAI Completions API Messages
        model: Optional model name to tag assistant messages with.
    """
    # some cleanup operations to compensate for various scaffolds
    messages = functools.reduce(openai_assistant_message_reducer, messages, [])

    # track tool names by id
    tool_names: dict[str, str] = {}

    chat_messages: list[ChatMessage] = []

    for message in messages:
        content: str | list[Content] = []
        if message["role"] == "system" or message["role"] == "developer":
            sys_content = message["content"]
            if isinstance(sys_content, str):
                chat_messages.append(ChatMessageSystem(content=sys_content))
            else:
                content = []
                for sc in sys_content:
                    content.extend(content_from_openai(sc))
                chat_messages.append(ChatMessageSystem(content=content))
        elif message["role"] == "user":
            user_content = message["content"]
            if isinstance(user_content, str):
                chat_messages.append(ChatMessageUser(content=user_content))
            else:
                content = []
                for uc in user_content:
                    content.extend(content_from_openai(uc))
                chat_messages.append(ChatMessageUser(content=content))
        elif message["role"] == "assistant":
            # resolve content
            refusal: Literal[True] | None = None
            smuggled_content = None
            parsed_reasoning_content = False
            asst_content = message.get("content", None)
            if isinstance(asst_content, str):
                smuggled_content = content_from_smuggled_reasoning(asst_content)
                if smuggled_content is not None:
                    content = smuggled_content
                else:
                    internal_blocks = parse_content_with_internal_blocks(
                        asst_content, CONTENT_INTERNAL_TAG
                    )
                    text_content: list[Content] = [
                        ContentText(text=block.text, internal=block.internal)
                        for block in internal_blocks
                        if block.text or block.internal is not None
                    ]
                    block = internal_blocks[0]
                    content = (
                        block.text
                        if len(internal_blocks) == 1 and block.internal is None
                        else text_content
                    )
            elif asst_content is None:
                content = message.get("refusal", None) or ""
                if content:
                    refusal = True
            else:
                content = []
                for ac in asst_content:
                    parsed_content = content_from_openai(ac, parse_reasoning=True)
                    parsed_reasoning_content = parsed_reasoning_content or any(
                        isinstance(c, ContentReasoning) for c in parsed_content
                    )
                    content.extend(parsed_content)
                if parsed_reasoning_content:
                    content = [
                        c
                        for c in content
                        if not (
                            isinstance(c, ContentText)
                            and c.text == ""
                            and c.internal is None
                        )
                    ]

            # resolve reasoning (OpenAI doesn't suport this however OpenAI-compatible
            # interfaces e.g. DeepSeek do include this field so we pluck it out)
            # note that we already handled <think> tags so we only care about the
            # other sources
            parse_result = parse_reasoning_content(
                message,
                parse_think=smuggled_content is None and not parsed_reasoning_content,
            )
            if parse_result is not None:
                reasoning: ContentReasoning | None = (
                    content_reasoning_from_openai_reasoning(parse_result[0])
                )
            else:
                reasoning = None

            if reasoning is not None:
                # normalize content to an array
                if isinstance(content, str):
                    content = [ContentText(text=content, refusal=refusal)]

                # insert reasoning
                content.insert(0, reasoning)

            # return message
            if "tool_calls" in message:
                tool_calls: list[ToolCall] = []
                for call in message["tool_calls"]:
                    # TODO: For now, we don't yet support "custom" tool calls
                    if call["type"] != "function":
                        continue
                    tool_calls.append(tool_call_from_openai(call))
                    tool_names[call["id"]] = call["function"]["name"]

            else:
                tool_calls = []

            chat_messages.append(
                ChatMessageAssistant(
                    content=content,
                    tool_calls=tool_calls or None,
                    model=model,
                    source="generate",
                )
            )
        elif message["role"] == "tool":
            tool_content = message.get("content", None) or ""
            if isinstance(tool_content, str):
                # If tool_content is a simple str, it could be the result of some
                # sub-agent tool call that has <think> or <internal> smuggled inside
                # of it to support agent bridge scenarios. We have to strip that
                # data. To be clear, if it's <think>, we'll strip the <think> tag,
                # but the reasoning summary itself will remain in the content.
                content, _ = parse_content_with_reasoning(tool_content)
            else:
                content = []
                for tc in tool_content:
                    content.extend(content_from_openai(tc))
            chat_messages.append(
                ChatMessageTool(
                    content=content,
                    tool_call_id=message["tool_call_id"],
                    function=tool_names.get(message["tool_call_id"], ""),
                )
            )
        else:
            raise ValueError(f"Unexpected message param type: {type(message)}")

    return chat_messages


def openai_assistant_message_reducer(
    messages: list[ChatCompletionMessageParam], message: ChatCompletionMessageParam
) -> list[ChatCompletionMessageParam]:
    # some scaffolds (e.g. codex cli) split assistant messages with
    # content and tool calls into:
    #
    #    assistant[tool_calls] -> tool -> assistant[content].
    #
    # unfortunately for the case of assistant messages that have
    # reasoning embedded w/ <think> this breaks GPT-5 (which always
    # wants the reasoning before tool calls). fix this up as required.
    if (
        # dealing with at least 2 existing messages
        len(messages) >= 2
        # new message is an assistant message w/ content and no tool calls
        and message["role"] == "assistant"
        and "tool_calls" not in message
        and "content" in message
        # last existing message is a tool result
        and messages[-1]["role"] == "tool"
        # second to last existing message is an assistant message w/ tool
        # calls and no content
        and messages[-2]["role"] == "assistant"
        and "tool_calls" in messages[-2]
        and messages[-2].get("content", None) is None
    ):
        # move content from new assistant message (which is not appended)
        # to previous assistant message
        messages[-2]["content"] = message["content"]
    else:
        messages.append(message)

    return messages


def tool_call_from_openai(tool_call: ChatCompletionMessageToolCallParam) -> ToolCall:
    assert tool_call["type"] == "function", '"custom" tool calls are not supported'
    return parse_tool_call(
        tool_call["id"],
        tool_call["function"]["name"],
        tool_call["function"]["arguments"],
    )


def content_from_smuggled_reasoning(text: str) -> list[Content] | None:
    """Rebuild assistant content from text with smuggled `<think>` blocks.

    `openai_assistant_content` serializes each reasoning block of a message as a
    `<think>` tag between its text. This restores every block as a
    `ContentReasoning`, including its `internal` (the Google provider reads the
    `gemini_function_call_id` there to replay thought signatures), and the text
    around the blocks as `ContentText` with its smuggled `internal`, in their
    original order.

    Returns None when the text has no `<think>` block.
    """
    segments = split_content_with_reasoning(text)
    if not any(isinstance(segment, ReasoningCapsule) for segment in segments):
        return None

    content: list[Content] = []
    for segment in segments:
        if isinstance(segment, ReasoningCapsule):
            content.append(
                ContentReasoning(
                    reasoning=segment.reasoning,
                    signature=segment.signature,
                    redacted=segment.redacted,
                    summary=segment.summary,
                    internal=segment.internal,
                )
            )
        else:
            for block in parse_content_with_internal_blocks(
                segment, CONTENT_INTERNAL_TAG
            ):
                if block.text or block.internal is not None:
                    content.append(
                        ContentText(text=block.text, internal=block.internal)
                    )
    return content


def content_from_openai(
    content: ChatCompletionContentPartParam | ChatCompletionContentPartRefusalParam,
    parse_reasoning: bool = False,
) -> list[Content]:
    # Some providers omit the type tag and use "object-with-a-single-field" encoding
    if "type" not in content and len(content) == 1:
        content["type"] = list(content.keys())[0]  # type: ignore[arg-type]
    if content["type"] == "text":
        text = content["text"]
        if parse_reasoning:
            smuggled_content = content_from_smuggled_reasoning(text)
            if smuggled_content is not None:
                return smuggled_content
        return [
            ContentText(text=block.text, internal=block.internal)
            for block in parse_content_with_internal_blocks(text, CONTENT_INTERNAL_TAG)
        ]
    elif content["type"] == "reasoning":  # type: ignore[comparison-overlap]
        return [ContentReasoning(reasoning=content["reasoning"])]
    elif content["type"] == "image_url":
        return [
            ContentImage(
                image=content["image_url"]["url"],
                detail=content["image_url"].get("detail", "auto"),
            )
        ]
    elif content["type"] == "input_audio":
        audio_format = content["input_audio"]["format"]
        mime_type = "audio/mpeg" if audio_format == "mp3" else "audio/wav"
        return [
            ContentAudio(
                audio=as_data_uri(mime_type, content["input_audio"]["data"]),
                format=audio_format,
            )
        ]
    elif content["type"] == "refusal":
        return [ContentText(text=content["refusal"], refusal=True)]
    elif content["type"] == "file":
        return [_content_document_from_openai_file(content["file"])]
    else:
        content_type = content["type"]
        raise ValueError(f"Unexpected content type '{content_type}' in message.")


def _content_document_from_openai_file(file: FileFile) -> ContentDocument:
    """Read a Chat Completions `file` content part as a `ContentDocument`.

    Only inline `file_data` can be read. A `file_id` refers to a file uploaded
    to the provider's Files API, which Inspect has no way to resolve, so it is
    rejected with an error that says so.
    """
    file_data = file.get("file_data")
    if not file_data:
        if file.get("file_id"):
            raise ValueError(
                "A 'file' content part that references an uploaded file "
                f"(file_id={file['file_id']!r}) is not supported; send the "
                "file inline as 'file_data' (a base64 'data:' URI) instead."
            )
        raise ValueError("A 'file' content part must include 'file_data'.")
    filename = file.get("filename")
    if filename:
        return ContentDocument(document=file_data, filename=filename)
    return ContentDocument(document=file_data)


CompletionsReasoningSource: TypeAlias = Literal[
    "think", "reasoning", "reasoning_content", "reasoning_details"
]


@dataclass
class CompletionsReasoningContent:
    source: CompletionsReasoningSource
    reasoning: JsonValue


def content_reasoning_from_openai_reasoning(
    reasoning_content: CompletionsReasoningContent,
) -> ContentReasoning:
    if reasoning_content.source == "reasoning_details" and isinstance(
        reasoning_content.reasoning, list
    ):
        return openrouter_reasoning_details_to_reasoning(
            cast(list[dict[str, Any]], reasoning_content.reasoning)
        )

    return ContentReasoning(
        reasoning=str(reasoning_content.reasoning),
        internal=reasoning_content.source,
    )


ReasoningExtractor: TypeAlias = Callable[
    [CompletionsReasoningContent], ContentReasoning | None
]


def chat_message_assistant_from_openai(
    model: str,
    message: ChatCompletionMessage,
    tools: list[ToolInfo],
    reasoning_extractor: ReasoningExtractor | None = None,
) -> ChatMessageAssistant:
    # determine message content (might be refusal)
    refusal = getattr(message, "refusal", None)
    msg_content = str(refusal or message.content or "")

    # look for reasoning
    parse_result = parse_reasoning_content(message)
    if parse_result is not None:
        reasoning_content, remaining_content = parse_result
        reasoning: ContentReasoning | None = None
        if reasoning_extractor is not None:
            reasoning = reasoning_extractor(reasoning_content)
        if reasoning is None:
            reasoning = content_reasoning_from_openai_reasoning(reasoning_content)

        # an empty remainder means the reply was only a <think> block: keep
        # it empty unless there is a refusal string to show instead
        if remaining_content is None or (not remaining_content and refusal):
            text = msg_content
        else:
            text = remaining_content
        content: str | list[Content] = [
            reasoning,
            ContentText(text=text, refusal=True if refusal else None),
        ]

    elif refusal is not None:
        content = [ContentText(text=msg_content, refusal=True)]
    else:
        content = msg_content

    return ChatMessageAssistant(
        content=content,
        model=model,
        source="generate",
        tool_calls=chat_tool_calls_from_openai(message, tools),
    )


def parse_reasoning_content(
    message: ChatCompletionMessage | ChatCompletionAssistantMessageParam,
    parse_think: bool = True,
) -> tuple[CompletionsReasoningContent, str | None] | None:
    # look in various fields where reasoning lives
    for source in cast(
        list[CompletionsReasoningSource],
        ["reasoning_details", "reasoning_content", "reasoning"],
    ):
        if isinstance(message, dict):
            reasoning = message.get(source, None)
        else:
            reasoning = getattr(message, source, None)
        if reasoning:
            return (
                CompletionsReasoningContent(
                    source=source, reasoning=cast(JsonValue, reasoning)
                ),
                None,
            )

    if not parse_think:
        return None

    # not found, look for <think> tag
    content = (
        message.content
        if isinstance(message, ChatCompletionMessage)
        else str(message.get("content") or "")
    )
    content_text, reasoning = parse_content_with_reasoning(content or "")
    if reasoning:
        return CompletionsReasoningContent(
            source="think", reasoning=reasoning.reasoning
        ), content_text

    # no reasoning found
    return None


def model_output_from_openai(
    completion: ChatCompletion,
    choices: list[ChatCompletionChoice],
) -> ModelOutput:
    return ModelOutput(
        model=completion.model,
        choices=choices,
        usage=model_usage_from_openai(completion.usage),
        response_id=completion.id,
    )


def model_usage_from_openai(usage: CompletionUsage | None) -> ModelUsage | None:
    """Convert Chat Completions usage to `ModelUsage` (`None` when absent)."""
    if usage is None:
        return None
    cached_tokens = (
        usage.prompt_tokens_details.cached_tokens
        if usage.prompt_tokens_details is not None
        and usage.prompt_tokens_details.cached_tokens is not None
        else 0
    )
    cache_write_tokens = (
        usage.prompt_tokens_details.cache_write_tokens
        if usage.prompt_tokens_details is not None
        and usage.prompt_tokens_details.cache_write_tokens is not None
        else 0
    )
    return ModelUsage(
        input_tokens=(usage.prompt_tokens - cached_tokens - cache_write_tokens),
        output_tokens=usage.completion_tokens,
        input_tokens_cache_read=(
            usage.prompt_tokens_details.cached_tokens
            if usage.prompt_tokens_details is not None
            else None
        ),
        input_tokens_cache_write=(
            usage.prompt_tokens_details.cache_write_tokens
            if usage.prompt_tokens_details is not None
            else None
        ),
        reasoning_tokens=(
            usage.completion_tokens_details.reasoning_tokens
            if usage.completion_tokens_details is not None
            else None
        ),
        total_tokens=usage.total_tokens,
    )


@dataclass
class ChatCompletionStreamReceipt:
    """What a Chat Completions stream delivered, for an error that ends it."""

    output: bool = False
    """Whether any chunk carried output (see `_chunk_has_output()`)."""

    usage: CompletionUsage | None = None
    """The last non-zero usage a chunk carried, or the last usage if no non-zero usage was reported yet."""

    model: str | None = None
    """The last model a chunk named: the model that served the request."""

    _zero_usage_after_usage: bool = field(default=False, init=False, repr=False)
    _zero_usage_model: str | None = field(default=None, init=False, repr=False)

    def record(self, chunk: ChatCompletionChunk) -> None:
        """Record a chunk's output, usage and model."""
        if chunk.model:
            self.model = chunk.model
        if chunk.usage is not None:
            if usage_reported(model_usage_from_openai(chunk.usage)):
                self.usage = chunk.usage
                self._zero_usage_after_usage = False
                self._zero_usage_model = None
            elif usage_reported(model_usage_from_openai(self.usage)):
                # Some providers (e.g. Cloudflare) emit an intermediate 0-usage
                # chunk before a final chunk with the real totals; keep the
                # prior non-zero usage and validate at stream end instead.
                self._zero_usage_after_usage = True
                self._zero_usage_model = chunk.model or self.model
            else:
                self.usage = chunk.usage
        if not self.output and _chunk_has_output(chunk):
            self.output = True

    def validate(self) -> None:
        """Raise if the stream ended with zero usage after reporting usage.

        Raises:
            ValueError: If a chunk reported zero usage after an earlier chunk
                reported usage and no subsequent chunk reported non-zero usage.
        """
        if self._zero_usage_after_usage:
            raise ValueError(
                f"A Chat Completions stream from '{self._zero_usage_model}' reported "
                "usage and then reported zero usage. Inspect does not "
                "support streams whose usage goes back to zero."
            )

    def settle(self, output: ModelOutput | Exception) -> None:
        """Settle an output converted from an error that ended this request (see `settle_converted_error()`).

        Raises:
            ValueError: If the usage to carry reports cache writes only as
                `cache_creation_input_tokens`, which this conversion cannot
                count (an unsupported shape).
        """
        if (
            isinstance(output, ModelOutput)
            and output.usage is None
            and self.usage is not None
        ):
            details = self.usage.prompt_tokens_details
            cache_creation = (self.usage.model_extra or {}).get(
                "cache_creation_input_tokens"
            )
            if (
                isinstance(cache_creation, int)
                and cache_creation > 0
                and not (details is not None and details.cache_write_tokens)
            ):
                raise ValueError(
                    f"A Chat Completions stream from '{self.model}' reported "
                    "cache writes only as cache_creation_input_tokens before an "
                    "error. Inspect cannot count them for the converted error."
                )
        settle_converted_error(
            output, self.output, model_usage_from_openai(self.usage), self.model
        )


_chat_completion_stream_receipt: ContextVar[ChatCompletionStreamReceipt | None] = (
    ContextVar("_chat_completion_stream_receipt", default=None)
)


@contextmanager
def chat_completion_stream_receipt() -> Iterator[ChatCompletionStreamReceipt]:
    """Record what `openai_chat_completion_stream_final()` receives in this context.

    A provider's `generate()` holds the receipt around one request so that an
    error it converts can be settled with `settle_converted_error()`. A
    context variable carries it because subclasses consume the stream through
    their own overrides (`stream_completion()`, `_generate_completion()`).
    """
    receipt = ChatCompletionStreamReceipt()
    token = _chat_completion_stream_receipt.set(receipt)
    try:
        yield receipt
    finally:
        _chat_completion_stream_receipt.reset(token)


async def record_chat_completion_chunks(
    stream: AsyncIterable[ChatCompletionChunk],
) -> AsyncIterator[ChatCompletionChunk]:
    """Pass `stream` through, recording each chunk in the current receipt.

    For a provider that removes content from chunks before
    `openai_chat_completion_stream_final()` sees them, so that the receipt
    still counts that content as output.
    """
    receipt = _chat_completion_stream_receipt.get()
    async for chunk in stream:
        if receipt is not None:
            receipt.record(chunk)
        yield chunk


def settle_converted_error(
    output: ModelOutput | Exception,
    received_output: bool,
    usage: ModelUsage | None,
    model: str | None,
) -> None:
    """Settle an output a provider converted from an error, for a cost limit.

    The output carries `usage` (what the request reported before the error)
    unless it has usage of its own, and then names `model`, the model that
    served the request when the provider reported one, so the usage is priced
    at that model's rates. It is labelled a rejection when the request
    delivered no output (`received_output`) and no reported usage before the
    error. An `Exception` (an error not converted) is left as is.
    """
    if not isinstance(output, ModelOutput):
        return
    if output.usage is None and usage is not None:
        output.usage = usage
        if model:
            output.model = model
    output._rejection = not received_output and not usage_reported(output.usage)


async def openai_chat_completion_stream_final(
    stream: AsyncIterable[ChatCompletionChunk],
) -> ChatCompletion:
    """Consume a raw chat-completions chunk stream and return the final completion.

    Accumulates chunks with the SDK's `ChatCompletionStreamState` rather than
    the resource-level `.stream()` helper: the helper validates tools before
    sending anything and raises `ValueError` for any function tool without
    `strict: true`, which would fail every tool-using generate (inspect does
    not set `strict` by default).

    Reports each chunk once to the model layer's stream observer
    (`inspect_ai.model._stream`), which fans out to the caller's `on_stream`
    callback and the pending event's progress record.

    The SDK's final parse raises on length-truncated and content-filtered
    completions rather than returning them; both are recovered here so they
    are handled like the non-streaming path (stop_reason "max_tokens" /
    "content_filter").
    """
    # no input_tools/response_format: parsed arguments aren't used (choices
    # are read from the raw completion), and parseable input would make the
    # accumulator raise mid-stream on length/content_filter finish reasons
    state: ChatCompletionStreamState[Any] = ChatCompletionStreamState()
    receipt = _chat_completion_stream_receipt.get() or ChatCompletionStreamReceipt()
    report_model_stream_start()
    tool_calls: dict[int, _StreamToolCallInfo] = {}
    saw_chunk = False
    async for chunk in stream:
        saw_chunk = True
        state.handle_chunk(chunk)
        receipt.record(chunk)
        await _report_chat_completion_chunk(chunk, tool_calls)
    if not saw_chunk:
        # get_final_completion() would fail on a bare assert; raise a
        # descriptive, retryable error instead (misbehaving server: 200 with
        # empty body)
        raise NoStreamDataError(
            "Streaming response ended without delivering any chunks."
        )
    receipt.validate()
    completion: ChatCompletion
    try:
        completion = state.get_final_completion()
    except LengthFinishReasonError as ex:
        completion = ex.completion
    except ContentFilterFinishReasonError:
        # the SDK raises without a payload; the snapshot carries
        # finish_reason and any partial content
        completion = state.current_completion_snapshot
    # the accumulator takes each chunk's usage, so a usage-less chunk after
    # the usage chunk would drop it
    if completion.usage is None:
        completion.usage = receipt.usage
    return completion


def _chunk_has_output(chunk: ChatCompletionChunk) -> bool:
    """Whether a chunk carries output: any delta field but the role, a finish reason or logprobs.

    Empty values do not count, so a first chunk that carries only the
    assistant role (often with empty content or empty logprobs) is not output.
    """
    for choice in chunk.choices:
        if choice.finish_reason is not None:
            return True
        if choice.logprobs is not None and (
            choice.logprobs.content or choice.logprobs.refusal
        ):
            return True
        delta = choice.delta.model_dump(exclude={"role"}, exclude_none=True)
        if any(value not in ("", [], {}) for value in delta.values()):
            return True
    return False


class _StreamToolCallInfo(NamedTuple):
    """Attribution for a streamed tool call, remembered across fragments."""

    id: str | None
    function: str | None


async def _report_chat_completion_chunk(
    chunk: ChatCompletionChunk, tool_calls: dict[int, _StreamToolCallInfo]
) -> None:
    """Report one streamed chunk to the model layer's stream observer.

    `tool_calls` remembers each call's id/function by index across chunks:
    OpenAI streams them only on a call's first fragment, but reported deltas
    attribute every fragment (matching the other providers' reporters).
    Content deltas are gated on `model_stream_requested()` (see
    `report_model_stream_delta`); the usage/heartbeat progress channel runs
    regardless.
    """
    # cumulative usage arrives on the final chunk when the server reports it
    # (e.g. via stream_options.include_usage)
    if chunk.usage is not None:
        report_model_stream_progress(chunk.usage.completion_tokens)

    # report content deltas from the first choice only — interleaving multiple
    # choices' fragments into the single delta stream would corrupt
    # accumulating consumers (num_choices > 1)
    delta = next((c.delta for c in chunk.choices if c.index == 0), None)
    reported = False
    if delta is not None and model_stream_requested():
        # openai-compatible servers surface chain-of-thought as a
        # reasoning_content/reasoning extra field on the delta
        reasoning = getattr(delta, "reasoning_content", None) or getattr(
            delta, "reasoning", None
        )
        if isinstance(reasoning, str) and reasoning:
            await report_model_stream_delta(StreamReasoningEvent(reasoning=reasoning))
            reported = True
        if delta.content:
            await report_model_stream_delta(StreamTextEvent(text=delta.content))
            reported = True
        for tool_call in delta.tool_calls or []:
            function = tool_call.function
            info = tool_calls.get(tool_call.index, _StreamToolCallInfo(None, None))
            info = _StreamToolCallInfo(
                id=tool_call.id or info.id,
                function=(function.name if function is not None else None)
                or info.function,
            )
            tool_calls[tool_call.index] = info
            await report_model_stream_delta(
                StreamToolCallEvent(
                    id=info.id,
                    function=info.function,
                    arguments=(function.arguments or "")
                    if function is not None
                    else "",
                )
            )
            reported = True
    if not reported and chunk.usage is None:
        report_model_stream_progress()


def openai_stop_details(choice: Any) -> StopDetails | None:
    """Extract refusal/content-filter detail from an OpenAI-style `Choice`.

    Covers the OpenAI SDK family (OpenAI, Azure OpenAI, DeepSeek, vLLM, LM Studio,
    Together, Groq). Refusal text comes from `message.refusal`; Azure adds a
    `content_filter_results` object (a declared field on some SDK versions,
    otherwise under `model_extra`).
    """
    message = getattr(choice, "message", None)
    explanation = getattr(message, "refusal", None) if message is not None else None

    # Azure content filtering: declared field, else under model_extra (OpenAI SDK)
    # or additional_properties (azure.ai.inference SDK)
    filter_results = getattr(choice, "content_filter_results", None)
    if filter_results is None:
        extra = getattr(choice, "model_extra", None) or getattr(
            choice, "additional_properties", None
        )
        if isinstance(extra, dict):
            filter_results = extra.get("content_filter_results")
    # azure.ai.inference models are dict-backed and don't expose undeclared
    # fields as attributes — read the raw mapping directly
    if filter_results is None and isinstance(choice, Mapping):
        filter_results = choice.get("content_filter_results")

    # Only categories that actually triggered filtering count — `detected` alone
    # (e.g. protected-material/jailbreak flagged but not blocked) can appear on a
    # normal `stop` completion and must not be reported as a stop reason.
    categories: list[StopCategory] = []
    if isinstance(filter_results, dict):
        for name, info in filter_results.items():
            if isinstance(info, dict) and info.get("filtered"):
                level = info.get("severity")
                categories.append(
                    StopCategory(
                        category=str(name),
                        level=str(level) if level is not None else None,
                    )
                )

    if not categories and not explanation:
        return None

    finish_reason = getattr(choice, "finish_reason", None)
    return StopDetails(
        type="content_filter" if finish_reason == "content_filter" else "refusal",
        explanation=explanation,
        categories=categories,
    )


def chat_choices_from_openai(
    response: ChatCompletion,
    tools: list[ToolInfo],
    reasoning_extractor: ReasoningExtractor | None = None,
) -> list[ChatCompletionChoice]:
    choices = list(response.choices)
    choices.sort(key=lambda c: c.index)
    # Parse prompt logprobs from the response top level (vLLM places them
    # there, not inside individual choices).
    prompt_lps = _parse_prompt_logprobs(response)
    return [
        ChatCompletionChoice(
            message=chat_message_assistant_from_openai(
                response.model, choice.message, tools, reasoning_extractor
            ),
            stop_reason=as_stop_reason(choice.finish_reason),
            stop_details=collect_stop_details(
                "openai", logger, functools.partial(openai_stop_details, choice)
            ),
            logprobs=(
                Logprobs(**choice.logprobs.model_dump())
                if choice.logprobs and choice.logprobs.content is not None
                else None
            ),
            prompt_logprobs=prompt_lps,
        )
        for choice in choices
    ]


def parse_vllm_prompt_logprobs_raw(raw: list[Any]) -> Logprobs | None:
    """Parse a vLLM prompt_logprobs list into a :class:`Logprobs` object.

    vLLM format: each position is either ``None`` (BOS) or a dict mapping
    ``token_id -> {decoded_token, logprob, rank}``.  The first entry in
    each dict is the actual prompt token (by vLLM's insertion-order
    contract); subsequent entries are the top-N alternatives
    (when ``prompt_logprobs > 1``).

    This is the shared parsing logic used by both the chat completions
    path (``_parse_prompt_logprobs``) and the ``vllm-completions`` provider.
    """
    result: list[Logprob] = []
    for entry in raw:
        # First token has None logprob (no left context)
        if entry is None:
            continue
        if not isinstance(entry, dict):
            continue
        items = list(entry.items())
        if not items:
            continue
        # vLLM's Sampler places the actual prompt token as the first dict
        # entry (by insertion order), followed by top-N alternatives sorted
        # by logprob.  This contract holds in all vLLM versions through
        # v0.8.x.  With prompt_logprobs=1 (the common case for perplexity
        # evals), there is only one entry per position, so ordering is
        # irrelevant.
        first_id, first_info = items[0]
        if not isinstance(first_info, dict):
            continue
        # Remaining items are top-N alternatives (only present when
        # prompt_logprobs > 1).
        # We use dict["logprob"] (not .get()) so a malformed response
        # raises KeyError immediately rather than injecting NaN that
        # silently poisons the perplexity metrics.
        top_lps: list[TopLogprob] | None = None
        if len(items) > 1:
            logger.debug(
                "prompt_logprobs: position has %d entries; treating first "
                "entry (token=%r, logprob=%s) as actual prompt token",
                len(items),
                first_info.get("decoded_token", str(first_id)),
                first_info.get("logprob"),
            )
            top_lps = [
                TopLogprob(
                    token=alt_info.get("decoded_token", str(alt_id)),
                    logprob=alt_info["logprob"],
                )
                for alt_id, alt_info in items[1:]
                if isinstance(alt_info, dict)
            ]
        result.append(
            Logprob(
                token=first_info.get("decoded_token", str(first_id)),
                logprob=first_info["logprob"],
                top_logprobs=top_lps,
            )
        )
    return Logprobs(content=result) if result else None


def _parse_prompt_logprobs(response: Any) -> Logprobs | None:
    """Parse prompt logprobs from a vLLM chat completions response.

    vLLM places prompt_logprobs at the response top level (not inside choices).
    This function locates the raw list and delegates to
    :func:`parse_vllm_prompt_logprobs_raw` for parsing.
    """
    raw: list[Any] | None = None
    if hasattr(response, "prompt_logprobs") and response.prompt_logprobs is not None:
        raw = response.prompt_logprobs
    elif hasattr(response, "model_extra") and response.model_extra:
        raw = response.model_extra.get("prompt_logprobs")

    if not raw:
        return None

    return parse_vllm_prompt_logprobs_raw(raw)


def parse_completion_logprobs(sdk_logprobs: Any) -> Logprobs | None:
    """Parse ``/v1/completions`` logprobs into :class:`Logprobs`.

    The completions endpoint returns logprobs as parallel arrays::

        {
            "tokens": [" Paris", "."],
            "token_logprobs": [-0.595, -0.837],
            "top_logprobs": [{" Paris": -0.595}, {".": -0.837}]
        }

    This differs from chat completions which uses a list of objects.
    """
    if sdk_logprobs is None:
        return None

    tokens = getattr(sdk_logprobs, "tokens", None)
    token_logprobs = getattr(sdk_logprobs, "token_logprobs", None)
    if not tokens or not token_logprobs:
        return None

    sdk_top = getattr(sdk_logprobs, "top_logprobs", None)

    result: list[Logprob] = []
    for i, (token, logprob) in enumerate(zip(tokens, token_logprobs)):
        if logprob is None:
            continue
        top_lps: list[TopLogprob] | None = None
        if sdk_top and i < len(sdk_top) and sdk_top[i]:
            top_lps = [TopLogprob(token=t, logprob=lp) for t, lp in sdk_top[i].items()]
        result.append(Logprob(token=token, logprob=logprob, top_logprobs=top_lps))
    return Logprobs(content=result) if result else None


def openai_should_retry(ex: BaseException) -> bool:
    return openai_classify_retry(ex) is not None


def openai_classify_retry(ex: BaseException) -> "RetryDecision | None":
    """Classify an OpenAI SDK exception as rate_limit / transient / not retryable.

    Returns None when the exception isn't retryable. Reads `Retry-After` and
    `x-ratelimit-reset-*` from the response headers when available.
    """
    from inspect_ai.model._model import RetryDecision

    if isinstance(ex, RateLimitError):
        return RetryDecision.rate_limit(
            retry_after=parse_retry_after_from_exception(ex)
        )
    if isinstance(ex, APIStatusError):
        status = ex.status_code
        retry_after = parse_retry_after_from_exception(ex)
        if status == 429:
            return RetryDecision.rate_limit(retry_after=retry_after)
        if is_retryable_http_status(status):
            return RetryDecision.transient(retry_after=retry_after)
        return None
    if isinstance(ex, OpenAIResponseError):
        # OpenAIResponseError is the structured error from the Responses API.
        # `rate_limit_exceeded` is the explicit rate-limit code; `server_error`
        # is a generic backend failure (treat as transient).
        if ex.code == "rate_limit_exceeded":
            return RetryDecision.rate_limit()
        if ex.code == "server_error":
            return RetryDecision.transient()
        return None
    if isinstance(ex, APIConnectionError | APITimeoutError):
        return RetryDecision.transient()
    if isinstance(ex, APIError):
        # a failure delivered mid-stream (after HTTP 200) is raised by the
        # SDK as a bare APIError with no status code, so only the body's
        # `code`/`type` are available
        return classify_error_body(ex.code, ex.type)
    return None


def classify_error_body(
    code: object, error_type: object, transient_names: Collection[str] = ()
) -> "RetryDecision | None":
    """Classify an error body's `code`/`type` as rate_limit / transient / None.

    For errors that carry no HTTP status (an error payload delivered
    mid-stream after HTTP 200). A numeric HTTP status in `code` classifies
    through the standard status rules: OpenAI-compatible servers often put one
    there (vLLM/SGLang: `{"type": "InternalServerError", "code": 500}`,
    OpenRouter: `{"code": 502}`). Otherwise the `code`/`type` spellings are
    normalized (`rate_limit_error`/`RateLimitError`/... all compare equal) and
    matched against the OpenAI vocabulary (`rate_limit_exceeded`,
    `server_error`) plus the common server-error variants; `transient_names`
    adds a provider's own transient spellings, given already normalized
    (lowercase, no underscores). Anything unrecognized returns None so the
    caller can apply further provider-specific checks or leave it unretried.
    """
    from inspect_ai.model._model import RetryDecision

    status = http_status_from_error_code(code)
    if status is not None:
        if status == 429:
            return RetryDecision.rate_limit()
        if is_retryable_http_status(status):
            return RetryDecision.transient()
        return None
    names = {
        v.lower().replace("_", "") for v in (code, error_type) if isinstance(v, str)
    }
    if names & {"ratelimitexceeded", "ratelimiterror"}:
        return RetryDecision.rate_limit()
    if names & (
        {
            "servererror",
            "internalservererror",
            "internalerror",
            "serviceunavailable",
            "serviceunavailableerror",
        }
        | set(transient_names)
    ):
        return RetryDecision.transient()
    return None


def http_status_from_error_code(code: object) -> int | None:
    """Coerce an error body `code` to an HTTP status when it is one.

    OpenAI-compatible servers often put a numeric HTTP status in `code`
    (as an int or a digit string). The SDK annotates `APIError.code` as
    `Optional[str]` but passes body values through unconverted, so an int
    arrives as an int at runtime. Providers whose own `code` vocabulary is
    numeric but not an HTTP status (Mistral's 4-digit ids) get None.
    """
    if isinstance(code, int) or (isinstance(code, str) and code.isdecimal()):
        status = int(code)
        return status if 100 <= status <= 599 else None
    return None


def openai_refusal_model_output(
    model_name: str,
    code: str | None,
    error_type: str | None,
    message: str,
    content: str | None = None,
) -> ModelOutput | None:
    """Map an OpenAI refusal/limit error to model output, or None if unrecognized.

    `message` is the SDK error message (used for heuristic matching); `content`
    is the text recorded as the model output when it differs (e.g. the error
    body's message), defaulting to `message`.
    """
    content = content if content is not None else message

    # narrow stop_reason
    stop_reason: StopReason | None = None
    stop_details: StopDetails | None = None
    if code == "context_length_exceeded":
        stop_reason = "model_length"
    elif (
        code == "invalid_prompt"  # seems to happen for o1/o3
        or code == "content_policy_violation"  # seems to happen for vision
        or code == "content_filter"  # seems to happen on azure
        or code == "bio_policy"
        or code == "cyber_policy"  # seems to happen for 5.4
        or error_type == "content_filter"  # moonshot (type, numeric code)
        or (error_type == "invalid_request_error" and "blocked" in message)
    ):
        stop_reason = "content_filter"
        if code == "cyber_policy":
            stop_details = StopDetails(
                type="refusal",
                category="cyber",
                explanation=content,
                categories=[StopCategory(category="cyber")],
            )
        else:
            stop_details = StopDetails(type="refusal", explanation=content)

    if stop_reason:
        return ModelOutput.from_content(
            model=model_name,
            content=content,
            stop_reason=stop_reason,
            stop_details=stop_details,
            error=content if stop_reason == "model_length" else None,
        )
    else:
        return None


CONTEXT_LENGTH_EXCEEDED_MESSAGE = "Context length exceeded."


def openai_error_body_message(
    ex: APIError, fallback: str = CONTEXT_LENGTH_EXCEEDED_MESSAGE
) -> str:
    """Extract the structured error message from an OpenAI-SDK exception body."""
    body = ex.body
    if isinstance(body, dict):
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            return message
        error = body.get("error")
        if isinstance(error, dict):
            nested = error.get("message")
            if isinstance(nested, str) and nested.strip():
                return nested
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict):
                nested = first.get("message")
                if isinstance(nested, str) and nested.strip():
                    return nested
    return fallback


def openai_handle_bad_request(model_name: str, e: APIError) -> ModelOutput | Exception:
    """Convert a refusal/limit error into model output where possible.

    Accepts the `APIError` base (not just `APIStatusError`): only `body`,
    `message`, `code`, and `type` are read, and mid-stream errors (see
    `openai_handle_stream_error`) carry those without a status code.
    """
    # extract message
    if isinstance(e.body, dict) and "message" in e.body.keys():
        content = str(e.body.get("message"))
    else:
        content = e.message

    output = openai_refusal_model_output(model_name, e.code, e.type, e.message, content)
    return output if output is not None else e


def openai_handle_stream_error(
    model_name: str, e: APIError | OpenAIResponseError
) -> ModelOutput | None:
    """Convert a mid-stream safeguard/content-filter block into model output.

    With streaming enabled the server returns HTTP 200 and then delivers
    safeguard blocks as an error event in the stream body, bypassing the
    bad-request handling that converts blocks into `content_filter` output on
    the non-streaming path. Depending on the error's shape the SDK raises it
    from the stream iterator as a plain `APIError` (with no error status it
    cannot infer a `BadRequestError`), or yields it as an error event that
    inspect raises as `OpenAIResponseError` (responses API). Returns the
    converted `ModelOutput` for recognized blocks, or None when the caller
    should re-raise: either the error is a status/validation/connection error
    (which must keep their existing retry semantics) or it isn't a recognized
    refusal.
    """
    if isinstance(e, OpenAIResponseError):
        return openai_refusal_model_output(model_name, e.code, None, e.message)
    if isinstance(e, APIStatusError | APIResponseValidationError | APIConnectionError):
        return None
    handled = openai_handle_bad_request(model_name, e)
    return handled if isinstance(handled, ModelOutput) else None


def openai_media_filter(key: JsonValue | None, value: JsonValue) -> JsonValue:
    # remove images from raw api call
    if key == "output" and isinstance(value, dict) and "image_url" in value:
        value = copy(value)
        value.update(image_url=BASE_64_DATA_REMOVED)
    if key == "output" and isinstance(value, list):
        for v in value:
            if isinstance(v, dict) and "image_url" in v:
                v.update(image_url=BASE_64_DATA_REMOVED)
    if key in ("image_url", "video_url") and isinstance(value, dict) and "url" in value:
        url = str(value.get("url"))
        if url.startswith("data:"):
            value = copy(value)
            value.update(url=BASE_64_DATA_REMOVED)
    elif key == "input_audio" and isinstance(value, dict) and "data" in value:
        value = copy(value)
        value.update(data=BASE_64_DATA_REMOVED)
    return value
