import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from logging import getLogger
from typing import Any

import anyio
from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    AsyncAzureOpenAI,
    AsyncOpenAI,
    BadRequestError,
    NotGiven,
    UnprocessableEntityError,
)
from openai._types import NOT_GIVEN  # noqa: PLC2701  # dec-17-2026 baseline
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCreatedEvent,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseFormatTextJSONSchemaConfigParam,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
    ResponseIncompleteEvent,
    ResponseInProgressEvent,
    ResponseOutputItemAddedEvent,
    ResponseQueuedEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseReasoningTextDeltaEvent,
    ResponseTextDeltaEvent,
    ToolParam,
)
from pydantic import BaseModel, JsonValue
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from inspect_ai._util.httpx import log_httpx_retry_attempt
from inspect_ai._util.logger import warn_once
from inspect_ai.log._samples import set_active_model_event_call
from inspect_ai.model._generate_config import has_image_output
from inspect_ai.model._providers._openai_batch import OpenAIBatcher
from inspect_ai.tool import ToolChoice, ToolInfo
from inspect_ai.tool._mcp._remote import redact_responses_mcp_tools
from inspect_ai.util._json import json_schema_dump

from .._chat_message import ChatMessage
from .._generate_config import GenerateConfig
from .._model_call import ModelCall, as_error_response
from .._model_output import ModelOutput, ModelUsage
from .._openai import (
    OpenAIResponseError,
    apply_initial_system_checkpoint,
    openai_handle_bad_request,
    openai_handle_stream_error,
    openai_media_filter,
    resolve_explicit_prompt_cache,
    settle_converted_error,
)
from .._openai_models import cap_reasoning_effort
from .._openai_responses import (
    ResponsesModelInfo,
    has_bypassed_cache_breakpoint,
    is_computer_tool_param,
    model_usage_from_response_usage,
    openai_responses_chat_choices,
    openai_responses_inputs,
    openai_responses_tool_choice,
    openai_responses_tools,
    reasoning_effort_to_send,
    reasons_at_effort,
    responses_extra_body_fields,
    should_swap_todo_write,
    substitute_update_plan_tools,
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
from .util.hooks import HttpxHooks, polling

logger = getLogger(__name__)


_REASONING_REMOVED_WARNING = (
    "The Responses API removed replayed reasoning item(s) for model '{model}' "
    "(reason: {reason}), so the model no longer sees that reasoning and may "
    "redo it. A prefix_mismatch reason means earlier conversation content "
    "or the tool list changed after the reasoning was produced (for example, "
    "CompactionEdit clearing old tool results). Run with --log-model-api "
    "(log_model_api=True) to record each response's input_transformations."
)


def _warn_reasoning_removed(model: str, response: dict[str, Any]) -> None:
    """Warn when the API removed replayed reasoning items from the input.

    Reads the dumped response because openai SDKs before 3.50.0 don't declare
    `input_transformations` and pass its items through as plain dicts.

    Skips `turn_boundary`: models that use only current-turn reasoning drop
    earlier turns' reasoning on every request, so it isn't a sign of a problem.
    """
    reasons = {
        t.get("reason")
        for t in response.get("input_transformations") or []
        if t.get("action") == "removed" and t.get("reason") != "turn_boundary"
    }
    for reason in sorted(str(r) for r in reasons):
        warn_once(logger, _REASONING_REMOVED_WARNING.format(model=model, reason=reason))


def _fix_function_tool_parameters(response: Response) -> None:
    """Fix string parameters in FunctionTool objects.

    Some OpenAI-compatible providers (e.g., xAI) return FunctionTool.parameters
    as JSON strings instead of dicts. This causes Pydantic serialization warnings.
    This function parses those strings to dicts in-place.
    """
    from openai.types.responses import FunctionTool

    for tool in response.tools if response.tools is not None else []:
        if isinstance(tool, FunctionTool) and isinstance(tool.parameters, str):
            try:
                tool.parameters = json.loads(tool.parameters)
            except json.JSONDecodeError:
                pass  # Leave as-is if not valid JSON


async def generate_responses(
    client: AsyncAzureOpenAI | AsyncOpenAI,
    http_hooks: HttpxHooks,
    model_name: str,
    input: list[ChatMessage],
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    config: GenerateConfig,
    background: bool | None,
    service_tier: str | None,
    prompt_cache_key: str | NotGiven,
    prompt_cache_retention: str | NotGiven,
    safety_identifier: str | NotGiven,
    responses_store: bool | None,
    synthesize_phase: bool,
    model_info: ResponsesModelInfo,
    batcher: OpenAIBatcher[Response] | None,
    handle_bad_request: Callable[[APIStatusError], ModelOutput | Exception]
    | None = None,
    handle_stream_error: Callable[[APIError | OpenAIResponseError], ModelOutput | None]
    | None = None,
    sanitize_error_response: Callable[
        [dict[str, JsonValue], ModelOutput | Exception], dict[str, JsonValue]
    ]
    | None = None,
    model_family: str | None = None,
    streaming: bool = False,
    supports_explicit_prompt_cache: bool = False,
    extra_body: dict[str, Any] | None = None,
    process_response: Callable[[Response], Response] | None = None,
) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
    """Generate a model output through the Responses API.

    `extra_body` adds fields to the request body as given, except those that
    Inspect sets itself (see `_raw_extra_body()`). `process_response`
    receives each successful response after it is recorded on the model call
    and before it is converted to model output, so a compatible service can
    consume output items or usage fields that the OpenAI conversion does not
    understand.
    """
    # background in extra_body should be applied
    if background is None and config.extra_body:
        background = config.extra_body.get("background", None)

    # pro mode requests can run for several minutes — default to background
    # processing like the gpt-5-pro model line
    if background is None and config.reasoning_mode == "pro":
        background = True

    # batch mode and background are incompatible
    if batcher:
        background = None

    # allocate request_id (so we can see it from ModelCall)
    with http_hooks.request() as request_id:
        # present inspect's todo_write tool to the model under OpenAI's native update_plan
        # name/schema (the model is post-trained on update_plan); todo_write remains the tool
        # that is actually executed. Decided once here and threaded to outbound tools + replay.
        swap_todo_write = should_swap_todo_write(tools, config)
        wire_tools = substitute_update_plan_tools(tools, swap_todo_write)

        # prepare request (we do this so we can log the ModelCall)
        tool_params = (
            openai_responses_tools(
                wire_tools,
                model_family or model_name,
                config,
                is_latest=model_info.is_latest(),
            )
            if len(tools) > 0 or has_image_output(config.modalities)
            else NOT_GIVEN
        )

        # explicit cache breakpoints (ContentText.cache_breakpoint): any
        # ineligible condition falls back to normal implicit caching for the
        # whole request. Also reject a mark on a message that bypasses content
        # conversion; resolve_explicit_prompt_cache only inspects roles and
        # tool errors. supports_explicit_prompt_cache gates callers other than
        # the direct OpenAI provider (e.g. OpenRouter), whose endpoints'
        # support for these fields is unverified.
        explicit_cache = (
            supports_explicit_prompt_cache
            and resolve_explicit_prompt_cache(
                input, model_name, config.cache_prompt, responses_api=True
            )
            and not has_bypassed_cache_breakpoint(input)
        )
        if explicit_cache:
            # retain a checkpoint at the end of the initial system/developer
            # block (cumulatively covering preceding tools) when the caller left
            # it unmarked — see `apply_initial_system_checkpoint`.
            input = apply_initial_system_checkpoint(input)

        request = dict(
            input=await openai_responses_inputs(
                input,
                model_info,
                synthesize_phase=synthesize_phase,
                swap_todo_write=swap_todo_write,
                cache_breakpoints=explicit_cache,
            ),
            tools=tool_params,
            tool_choice=openai_responses_tool_choice(tool_choice, tool_params)
            if isinstance(tool_params, list)
            and tool_choice != "auto"
            and len(tools) > 0
            else NOT_GIVEN,
            extra_headers={HttpxHooks.REQUEST_ID_HEADER: request_id}
            | (config.extra_headers or {}),
            **completion_params_responses(
                model_name,
                model_info=model_info,
                config=config,
                service_tier=service_tier,
                prompt_cache_key=prompt_cache_key,
                prompt_cache_retention=prompt_cache_retention,
                safety_identifier=safety_identifier,
                responses_store=responses_store,
                tools=len(tools) > 0,
                tool_params=[] if isinstance(tool_params, NotGiven) else tool_params,
                # only OpenAI's computer tool requires store, not a computer()
                # tool that is sent as a function tool
                has_computer_tool=isinstance(tool_params, list)
                and any(is_computer_tool_param(param) for param in tool_params),
            ),
        )
        if isinstance(background, bool):
            request["background"] = background
        if explicit_cache:
            request["prompt_cache_options"] = {"mode": "explicit"}

        # stream goes into the request pre-snapshot so the logged ModelCall
        # matches the wire request (batched and background requests can't stream)
        if streaming and not background and batcher is None:
            request["stream"] = True
        raw_extra_body = _raw_extra_body(extra_body or {}, request)
        if raw_extra_body:
            request["extra_body"] = raw_extra_body

        model_call = set_active_model_event_call(
            request=redact_responses_mcp_tools(request),
            filter=openai_media_filter,
        )
        stream_state = _StreamState()

        try:
            # generate response
            model_response: Response
            if batcher:
                model_response = await batcher.generate_for_request(request)
            elif request.get("stream"):
                model_response = await _generate_responses_stream(
                    client, request, stream_state
                )
            else:
                model_response = await client.responses.create(**request)
            # model_response is `Response | Any`. The lazy type inference engine
            # threw up its hands because of the `**request`.
            assert isinstance(model_response, Response)
            stream_state.response = model_response

            # if this is a background request then poll for status until we get it
            if background:
                model_response = await wait_for_background_response(
                    client, model_response
                )
                stream_state.response = model_response

            # check for error (recognized block codes, including invalid_prompt,
            # convert to model output in the handler below)
            if model_response.error is not None:
                # the converted error carries this response's usage, normalized
                # as a completed response's is; output items the processing
                # removes still count as received
                stream_state.output = (
                    stream_state.output or len(model_response.output) > 0
                )
                if process_response is not None:
                    stream_state.response = process_response(model_response)
                raise OpenAIResponseError(
                    code=model_response.error.code,
                    message=model_response.error.message,
                    response_id=model_response.id,
                )

            # save response for model_call
            _fix_function_tool_parameters(model_response)
            # Use warnings=False to suppress Pydantic serialization warnings for
            # action types the SDK may not yet support.
            # See: https://github.com/pydantic/pydantic-ai/issues/3653
            response_dump = model_response.model_dump(warnings=False)
            model_call.set_response(response_dump, http_hooks.end_request(request_id))
            if process_response is not None:
                model_response = process_response(model_response)

            # parse out choices
            choices = openai_responses_chat_choices(model_name, model_response, tools)
            _warn_reasoning_removed(model_response.model or model_name, response_dump)

            # surface response-level `metadata` (echoed request metadata, which
            # some models augment with additional fields) so callers can read it
            # without parsing the raw model call
            response_metadata = getattr(model_response, "metadata", None)

            # `model` is typed as required but compatible services can omit it
            # (Meta's streamed refusal has a null model); fall back to the request
            return ModelOutput(
                model=model_response.model or model_name,
                choices=choices,
                usage=model_usage_from_response(model_response),
                metadata=dict(response_metadata) if response_metadata else None,
                response_id=model_response.id,
            ), model_call
        except (BadRequestError, UnprocessableEntityError) as e:
            duration = http_hooks.end_request(request_id)
            handled = (
                handle_bad_request(e)
                if handle_bad_request
                else openai_handle_bad_request(model_name, e)
            )
            error_response = as_error_response(e.body)
            if sanitize_error_response is not None:
                error_response = sanitize_error_response(error_response, handled)
            model_call.set_error(error_response, duration)
            stream_state.settle(handled)
            return handled, model_call
        except (APIError, OpenAIResponseError) as e:
            if isinstance(e, APIStatusError) and e.status_code == 413:
                duration = http_hooks.end_request(request_id)
                handled = (
                    handle_bad_request(e)
                    if handle_bad_request
                    else openai_handle_bad_request(model_name, e)
                )
                error_response = as_error_response(e.body)
                if sanitize_error_response is not None:
                    error_response = sanitize_error_response(error_response, handled)
                model_call.set_error(error_response, duration)
                stream_state.settle(handled)
                return handled, model_call
            # intentionally also catches the terminal `model_response.error` raise
            # above, so recognized block codes convert on every path (streaming,
            # non-streaming, background, batch); unrecognized codes return None
            # and re-raise with their retry classification intact
            output = (
                handle_stream_error(e)
                if handle_stream_error
                else openai_handle_stream_error(model_name, e)
            )
            if output is None:
                raise
            response_id = (
                e.response_id if isinstance(e, OpenAIResponseError) else None
            ) or stream_state.response_id
            if response_id is not None:
                output.response_id = response_id
            error_body = (
                e.body
                if isinstance(e, APIError)
                else dict(code=e.code, message=e.message)
            )
            error_response = as_error_response(error_body)
            if sanitize_error_response is not None:
                error_response = sanitize_error_response(error_response, output)
            model_call.set_error(error_response, http_hooks.end_request(request_id))
            stream_state.settle(output)
            return output, model_call


@dataclass
class _StreamState:
    response_id: str | None = None
    """Id from `response.created`, for errors that end the stream early."""

    output: bool = False
    """Whether the request delivered output: a stream event other than those that only describe the response (see `_DESCRIBES_RESPONSE`), or an output item of a terminal response with an error."""

    response: Response | None = None
    """The request's last `Response`: a terminal event's, or the one returned by create, background polling or a batch."""

    def settle(self, output: ModelOutput | Exception) -> None:
        """Settle an output converted from an error that ended the request.

        The output carries the usage of the request's last response, with
        the model that response names, and is a rejection only when neither
        that response nor the stream carried output or usage (see
        `settle_converted_error()`).
        """
        response = self.response
        settle_converted_error(
            output,
            received_output=self.output
            or (response is not None and len(response.output) > 0),
            usage=model_usage_from_response(response) if response is not None else None,
            model=response.model if response is not None else None,
        )


_DESCRIBES_RESPONSE = (
    ResponseCreatedEvent,
    ResponseQueuedEvent,
    ResponseInProgressEvent,
    ResponseCompletedEvent,
    ResponseIncompleteEvent,
    ResponseFailedEvent,
    ResponseErrorEvent,
)
"""Stream events that carry no output of their own: they announce or end the response, whose own output and usage are judged from the response."""


async def _generate_responses_stream(
    client: AsyncAzureOpenAI | AsyncOpenAI,
    request: dict[str, Any],
    state: _StreamState | None = None,
) -> Response:
    """Stream a Responses API request, reporting chunks to the stream observer.

    `request` must already carry `stream=True` (injected before the ModelCall
    snapshot so the logged request matches the wire request). Content deltas
    are reported by kind (text / reasoning / tool-call argument fragments,
    attributed to their call via the announcing output_item event) and only
    when an on_stream consumer is present (bare heartbeats otherwise); usage
    arrives only on the terminal event, so intermediate chunks report bare
    heartbeats. Returns the complete `Response` carried by the terminal
    event, so downstream response handling matches the non-streaming path.
    The response id from `response.created` is recorded on `state`.
    """
    if state is None:
        state = _StreamState()
    report_model_stream_start()
    # function_call items by item id, so argument fragments can be attributed
    # to their call id / function when reported as stream deltas
    tool_items: dict[str, ResponseFunctionToolCall] = {}
    model_response: Response | None = None
    stream = await client.responses.create(**request)
    # async with so the connection closes on non-exhaustion exits too
    # (error events raise below; cancellation can land mid-iteration)
    async with stream:
        async for event in stream:
            if not isinstance(event, _DESCRIBES_RESPONSE):
                state.output = True
            if isinstance(
                event,
                (ResponseCompletedEvent, ResponseIncompleteEvent, ResponseFailedEvent),
            ):
                # failed/incomplete responses flow through the same error
                # handling as their non-streaming equivalents
                # (model_response.error checks)
                model_response = event.response
                state.response = event.response
                report_model_stream_progress(
                    event.response.usage.output_tokens
                    if event.response.usage is not None
                    else None
                )
            elif isinstance(event, ResponseErrorEvent):
                raise OpenAIResponseError(
                    code=event.code or "server_error", message=event.message
                )
            elif isinstance(event, ResponseCreatedEvent):
                state.response_id = event.response.id
                report_model_stream_progress()
            elif not model_stream_requested():
                # content deltas are gated on an on_stream consumer (see
                # report_model_stream_delta); heartbeat only
                report_model_stream_progress()
            elif isinstance(event, ResponseTextDeltaEvent):
                await report_model_stream_delta(StreamTextEvent(text=event.delta))
            elif isinstance(
                event,
                (
                    ResponseReasoningTextDeltaEvent,
                    ResponseReasoningSummaryTextDeltaEvent,
                ),
            ):
                await report_model_stream_delta(
                    StreamReasoningEvent(reasoning=event.delta)
                )
            elif isinstance(event, ResponseOutputItemAddedEvent):
                if isinstance(event.item, ResponseFunctionToolCall) and event.item.id:
                    tool_items[event.item.id] = event.item
                report_model_stream_progress()
            elif isinstance(event, ResponseFunctionCallArgumentsDeltaEvent):
                item = tool_items.get(event.item_id)
                await report_model_stream_delta(
                    StreamToolCallEvent(
                        id=item.call_id if item is not None else None,
                        function=item.name if item is not None else None,
                        arguments=event.delta,
                    )
                )
            else:
                report_model_stream_progress()
    if model_response is None:
        raise OpenAIResponseError(
            code="server_error",
            message="Streaming response ended without a terminal response event.",
        )
    return model_response


def model_usage_from_response(model_response: Response) -> ModelUsage | None:
    return model_usage_from_response_usage(model_response.usage)


async def wait_for_background_response(
    client: AsyncAzureOpenAI | AsyncOpenAI, model_response: Response
) -> Response:
    # do some retrying so we don't waste expensive background work
    # because of transient networking issues
    @retry(
        wait=wait_exponential_jitter(),
        stop=stop_after_attempt(5) | stop_after_delay(60),
        retry=retry_if_exception_type(APIConnectionError),
        reraise=True,
        before_sleep=log_httpx_retry_attempt(
            f"background polling: {model_response.model}"
        ),
    )
    async def check_model_response(model_response: Response) -> Response:
        # a poll carries no request id (each one would count as a retry), so
        # the HTTP hooks are told to record the headers of its responses
        with polling():
            return await client.responses.retrieve(model_response.id)

    try:
        # keep checking status until we get "complete", "incomplete", of "failed"
        while model_response.status in {"queued", "in_progress"}:
            await anyio.sleep(5)
            model_response = await check_model_response(model_response)
        return model_response
    except anyio.get_cancelled_exc_class():
        # if the entire sample is cancelled then let the provider know
        # so we can stop racking up token costs
        with anyio.move_on_after(5, shield=True):
            try:
                await client.responses.cancel(model_response.id)
            except BaseException as ex:
                logger.warning(
                    f"Error while attempting to cancel background request: {ex}"
                )
                pass
        raise


# Responses `reasoning` fields that come from GenerateConfig (`generate_summary`
# is the deprecated name for `summary`), never from a `reasoning` object in
# `extra_body`.
_GENERATE_CONFIG_REASONING_FIELDS = frozenset(
    ["effort", "mode", "summary", "generate_summary"]
)


# `config.extra_body` fields that the request reads, besides
# `responses_extra_body_fields()`.
_REQUEST_EXTRA_BODY_FIELDS = frozenset(["background", "reasoning"])


def _raw_extra_body(
    extra_body: dict[str, Any], request: dict[str, Any]
) -> dict[str, Any]:
    """Fields of `extra_body` to send as given.

    The SDK merges `extra_body` over the request with its fields winning, so a
    field the request already reads or sets (`reasoning`, `include`, `text`)
    would replace Inspect's value. Those fields are left out, with a warning
    for the ones Inspect sets from `GenerateConfig` or the input.
    """
    read = _REQUEST_EXTRA_BODY_FIELDS.union(responses_extra_body_fields())
    built = {k for k, v in request.items() if not isinstance(v, NotGiven)}
    built.add("stream")
    ignored = sorted(k for k in extra_body if k in built and k not in read)
    if ignored:
        warn_once(
            logger,
            f"extra_body fields {ignored} are set by Inspect and are not sent as given.",
        )
    return {k: v for k, v in extra_body.items() if k not in read and k not in built}


def responses_config_extra_body(config: GenerateConfig) -> dict[str, Any] | None:
    """`config.extra_body` for a Responses request, in the JSON form it is sent in.

    The fields are serialized as the OpenAI SDK serializes `extra_body`
    (Pydantic models by alias without unset fields, datetimes in ISO format), so
    that the tools checked here are the tools sent, and the logged model call
    records them as sent.

    A remote MCP server in `extra_body["tools"]` would bypass the approval
    policy check and the redaction of its headers from the logged model call,
    which Inspect applies only to servers passed as tools.

    Raises:
        ValueError: If `extra_body` can't be serialized to JSON, or
            `extra_body["tools"]` has a remote MCP server.
    """
    if not config.extra_body:
        return config.extra_body
    try:
        extra_body: dict[str, Any] = json.loads(
            json.dumps(config.extra_body, default=_sdk_json_default, allow_nan=False)
        )
    except (TypeError, ValueError) as ex:
        raise ValueError(f"extra_body can't be serialized to JSON: {ex}") from ex
    tools = extra_body.get("tools")
    if isinstance(tools, list) and any(
        isinstance(tool, dict) and tool.get("type") == "mcp" for tool in tools
    ):
        raise ValueError(
            "Inspect blocks remote MCP servers in extra_body['tools'] because they "
            "bypass approval policies and auth header redaction in logs. Pass the "
            "server as a tool using mcp_server_http() instead. By default, Inspect "
            "calls the MCP server itself, so any approval policy applies to those "
            "calls. To have the model provider call the server instead, set "
            'execution="remote". This works only if the provider\'s API can call '
            "MCP servers itself and no approval policy is active."
        )
    return extra_body


def _sdk_json_default(value: Any) -> Any:
    """JSON for the non-JSON values the OpenAI SDK serializes in a request body."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_unset=True, mode="json", by_alias=True)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def completion_params_responses(
    model_name: str,
    *,
    model_info: ResponsesModelInfo,
    config: GenerateConfig,
    service_tier: str | None,
    prompt_cache_key: str | NotGiven,
    prompt_cache_retention: str | NotGiven,
    safety_identifier: str | NotGiven,
    responses_store: bool | None,
    tools: bool,
    tool_params: list[ToolParam],
    has_computer_tool: bool,
) -> dict[str, Any]:
    def unsupported_warning(param: str) -> None:
        warn_once(
            logger,
            f"OpenAI Responses API does not support the '{param}' parameter.",
        )

    params: dict[str, Any] = dict(model=model_name, include=[])
    if service_tier is not None:
        params["service_tier"] = service_tier
    if isinstance(prompt_cache_key, str):
        params["prompt_cache_key"] = prompt_cache_key
    if isinstance(prompt_cache_retention, str):
        params["prompt_cache_retention"] = prompt_cache_retention
    if isinstance(safety_identifier, str):
        params["safety_identifier"] = safety_identifier

    # responses_store may have been specified in config.extra_body
    # (e.g. by a client talking to us through the agent bridge)
    if responses_store is None and config.extra_body and "store" in config.extra_body:
        responses_store = config.extra_body["store"]

    if has_computer_tool and responses_store is not True:
        warn_once(
            logger,
            "OpenAI computer use tool requires store=True; overriding store setting.",
        )
        responses_store = True

    if responses_store is not True:
        params["store"] = False
        if model_info.has_reasoning_options():
            params["include"].append("reasoning.encrypted_content")

    if config.max_tokens is not None:
        params["max_output_tokens"] = config.max_tokens
    if config.frequency_penalty is not None:
        unsupported_warning("frequency_penalty")
    if config.stop_seqs is not None:
        unsupported_warning("stop_seqs")
    if config.presence_penalty is not None:
        unsupported_warning("presence_penalty")
    if config.logit_bias is not None:
        unsupported_warning("logit_bias")
    if config.seed is not None:
        unsupported_warning("seed")

    # models with reasoning enabled don't do sampling params
    reasoning_enabled = reasons_at_effort(model_info, config.reasoning_effort) or (
        model_info.is_gpt_5_plus() and config.reasoning_mode == "pro"
    )

    if config.temperature is not None:
        if reasoning_enabled:
            warn_once(
                logger,
                "Models with reasoning enabled do not support the 'temperature' parameter (temperature is always 1).",
            )
        else:
            params["temperature"] = config.temperature
    if config.top_p is not None:
        if reasoning_enabled:
            warn_once(
                logger,
                "Models with reasoning enabled do not support the 'top_p' parameter.",
            )
        else:
            params["top_p"] = config.top_p
    if config.num_choices is not None:
        unsupported_warning("num_choices")
    if config.logprobs is not None:
        if reasoning_enabled:
            warn_once(
                logger,
                "Models with reasoning enabled do not support the 'logprobs' parameter.",
            )
        else:
            params["include"].append("message.output_text.logprobs")
    if config.top_logprobs is not None:
        if reasoning_enabled:
            warn_once(
                logger,
                "Models with reasoning enabled do not support the 'top_logprobs' parameter.",
            )
        else:
            params["top_logprobs"] = config.top_logprobs
    if (
        tools
        and config.parallel_tool_calls is not None
        and not model_info.is_o_series()
    ):
        params["parallel_tool_calls"] = config.parallel_tool_calls

    reasoning: dict[str, Any] = {}
    if config.reasoning_effort is not None:
        effort = reasoning_effort_to_send(
            model_info, model_name, config.reasoning_effort
        )
        if effort is not None:
            reasoning["effort"] = cap_reasoning_effort(
                effort, model_info.top_reasoning_effort()
            )
    if config.reasoning_mode is not None:
        # passed through for all models: the API accepts "pro" wherever it can
        # be honored (gpt-5.6+ and legacy -pro models) and rejects it with a
        # clear param-naming error otherwise.
        reasoning["mode"] = config.reasoning_mode
    if config.reasoning_summary != "none":
        reasoning["summary"] = config.reasoning_summary or "auto"
    # A `reasoning` object in config.extra_body (e.g. from a client talking to us
    # through the agent bridge) contributes the fields GenerateConfig does not
    # model (e.g. `context`); the fields it does model come from config above.
    extra_reasoning = (config.extra_body or {}).get("reasoning")
    if isinstance(extra_reasoning, dict):
        for key, value in extra_reasoning.items():
            if key not in _GENERATE_CONFIG_REASONING_FIELDS:
                reasoning[key] = value
    if len(reasoning) > 0:
        if model_info.has_reasoning_options():
            params["reasoning"] = reasoning
        else:
            warn_once(
                logger,
                f"reasoning options ignored for non-reasoning model {model_name}",
            )
    if config.response_schema is not None:
        params["text"] = dict(
            format=ResponseFormatTextJSONSchemaConfigParam(
                type="json_schema",
                name=config.response_schema.name,
                schema=json_schema_dump(config.response_schema.json_schema),
                description=config.response_schema.description
                or config.response_schema.name,
                strict=config.response_schema.strict,
            )
        )
    if config.verbosity is not None:
        if "text" not in params:
            params["text"] = {}
        params["text"]["verbosity"] = config.verbosity

    if any(tp.get("type") == "code_interpreter" for tp in tool_params):
        params["include"].append("code_interpreter_call.outputs")

    # look for any of our native fields not in GenerateConfig in extra_body
    if config.extra_body is not None:
        for field in responses_extra_body_fields():
            if field in config.extra_body and field not in params:
                params[field] = config.extra_body[field]

    # remove metadata if store is true
    if responses_store is True:
        params.pop("metadata", None)

    return params
