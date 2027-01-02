import copy
import json
from logging import getLogger
from time import time
from typing import Any, Iterable, Mapping, Sequence, cast

from openai.types.responses import (
    Response,
    ResponseCodeInterpreterToolCall,
    ResponseCodeInterpreterToolCallParam,
    ResponseComputerToolCall,
    ResponseComputerToolCallParam,
    ResponseCustomToolCall,
    ResponseFunctionCallOutputItemListParam,
    ResponseFunctionToolCall,
    ResponseFunctionToolCallParam,
    ResponseFunctionWebSearch,
    ResponseFunctionWebSearchParam,
    ResponseInputContentParam,
    ResponseInputFileParam,
    ResponseInputImageParam,
    ResponseInputItemParam,
    ResponseInputMessageContentListParam,
    ResponseInputTextParam,
    ResponseOutputItem,
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseToolSearchCall,
    ToolParam,
)
from openai.types.responses import (
    Tool as ResponsesTool,
)
from openai.types.responses.response import (
    IncompleteDetails,
)
from openai.types.responses.response import (
    ToolChoice as ResponsesToolChoice,
)
from openai.types.responses.response_create_params import (
    ToolChoice as ResponsesToolChoiceParam,
)
from openai.types.responses.response_custom_tool_call_output_param import (
    OutputOutputContentList,
)
from openai.types.responses.response_function_web_search import (
    Action as WebSearchAction,
)
from openai.types.responses.response_input_item_param import (
    ItemReference,
    Message,
    ToolSearchCall,
)
from openai.types.responses.response_input_item_param import McpCall as McpCallParam
from openai.types.responses.response_input_item_param import (
    McpListTools as McpListToolsParam,
)
from openai.types.responses.response_output_item import (
    McpCall,
    McpListTools,
    McpListToolsTool,
)
from pydantic import JsonValue, TypeAdapter
from shortuuid import uuid

from inspect_ai._util.content import (
    Content,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
)
from inspect_ai._util.images import materialize_media
from inspect_ai._util.json import jsonable_python, to_json_str_safe
from inspect_ai._util.logger import warn_once
from inspect_ai._util.url import is_data_uri
from inspect_ai.agent._bridge._errors import BridgePolicyError
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.model._call_tools import parse_tool_call, repeated_call_ids
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._internal import (
    CONTENT_INTERNAL_TAG,
    content_internal_tag,
    parse_content_with_internal_blocks,
)
from inspect_ai.model._model import (
    Model,
    ModelGenerateError,
    ModelName,
    _check_limits_before_dispatch,
    tools_for_tool_choice,
)
from inspect_ai.model._model_output import StopReason, truncated_stop_reason
from inspect_ai.model._openai_responses import (
    RESPONSES_NAMESPACE,
    RESPONSES_VERBATIM,
    TOOL_SEARCH_NAME,
    TOOL_SEARCH_OPTIONS_MARKER,
    assistant_internal,
    code_interpreter_to_tool_use,
    compaction_from_item,
    content_from_response_input_content_param,
    is_additional_tools,
    is_agent_message,
    is_assistant_message_param,
    is_code_interpreter_tool_param,
    is_compaction_item,
    is_computer_call_output,
    is_computer_tool_param,
    is_custom_tool_call_output,
    is_custom_tool_param,
    is_function_call_output,
    is_function_tool_param,
    is_item_reference,
    is_mcp_tool_param,
    is_namespace_tool_param,
    is_response_code_interpreter_call,
    is_response_computer_tool_call,
    is_response_custom_tool_call,
    is_response_function_tool_call,
    is_response_input_message,
    is_response_mcp_call,
    is_response_mcp_list_tools,
    is_response_output_message,
    is_response_output_refusal,
    is_response_output_text,
    is_response_reasoning_item,
    is_response_tool_search_call,
    is_response_web_search_call,
    is_simple_assistant_message,
    is_tool_search_output,
    is_tool_search_tool_param,
    is_web_search_tool_param,
    maybe_mcp_tool,
    mcp_call_to_tool_use,
    mcp_list_tools_to_tool_use,
    parse_web_search_action,
    reasoning_from_responses_reasoning,
    responses_extra_body_fields,
    responses_model_usage,
    to_inspect_citation,
    tool_call_from_openai_tool_search_call,
    tool_search_output_tools,
    tool_search_results,
    tool_use_to_code_interpreter_param,
    tool_use_to_mcp_call_param,
    tool_use_to_mcp_list_tools_param,
    web_search_to_tool_use,
)
from inspect_ai.model._providers._openai_computer_use import (
    tool_call_arguments_to_actions,
    tool_call_from_openai_computer_tool_call,
)
from inspect_ai.model._reasoning import (
    parse_content_with_reasoning,
    reasoning_to_think_tag,
)
from inspect_ai.tool._mcp._config import MCPServerConfigHTTP
from inspect_ai.tool._tool import Tool
from inspect_ai.tool._tool_call import ToolCall
from inspect_ai.tool._tool_choice import ToolChoice, ToolFunction
from inspect_ai.tool._tool_info import INTERNAL_TOOL_TYPE, ToolInfo
from inspect_ai.tool._tool_params import ToolParams
from inspect_ai.tool._tool_util import tool_to_tool_info
from inspect_ai.tool._tools._code_execution import (
    CodeExecutionProviders,
    code_execution,
)
from inspect_ai.tool._tools._computer._computer import computer, is_computer_tool_info
from inspect_ai.tool._tools._web_search._web_search import (
    WebSearchProviders,
    web_search,
)
from inspect_ai.util._json import JSONSchema

from .util import (
    _warn_redirect,
    apply_message_ids,
    bridge_generate,
    clear_generation_params,
    client_json_schema,
    client_request_object,
    client_request_string,
    client_response_schema,
    client_tool_options,
    drop_client_extra_body_for_google,
    eval_tool_options,
    narrow_to_false,
    relax_tool_choice_for_withheld,
    resolve_bridge_model,
    resolve_generate_config,
    tool_choice_from_openai_string,
    validate_bridge_media,
    validate_client_config,
    warn_ignored_client_setting,
    withheld_bridge_tool,
    withhold_client_request_settings,
)

logger = getLogger(__name__)


def _is_openai_responses_provider(model: Model) -> bool:
    """Whether the resolved model is served by an OpenAI (or OpenAI-derived) provider.

    Matches the literal OpenAI provider and any subclass of ``OpenAIAPI`` (e.g. a
    custom or pre-deployment provider registered under a different name that speaks
    the OpenAI Responses wire format). Such providers accept Responses-only
    features (``tool_search``, custom tools, computer use), so the bridge passes
    those through rather than dropping them. Falls back to the provider-name check
    when the OpenAI provider class can't be imported (e.g. SDK not installed).
    """
    try:
        from inspect_ai.model._providers.openai import OpenAIAPI
    except Exception:
        return ModelName(model).api == "openai"
    return isinstance(model.api, OpenAIAPI)


def _sends_responses_requests(
    model: Model,
    tools: Sequence[ToolInfo | Tool],
    tool_choice: ToolChoice | None,
    config: GenerateConfig,
) -> bool:
    """Whether the resolved model sends this request to the OpenAI Responses API.

    Only those requests carry the fields of a forwarded client `reasoning`
    object that `GenerateConfig` does not model (e.g. `context`); other
    providers receive its effort and summary through `GenerateConfig`. The
    provider decides on the tools `Model.generate()` sends it, so the tool
    choice narrows them first (`tools_for_tool_choice`).
    """
    try:
        from inspect_ai.model._providers.openai import OpenAIAPI
        from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
    except Exception:
        return False
    if not isinstance(model.api, OpenAIAPI | OpenAICompatibleAPI):
        return False
    tool_infos, _ = tools_for_tool_choice(
        model.api,
        [
            tool if isinstance(tool, ToolInfo) else tool_to_tool_info(tool)
            for tool in tools
        ],
        tool_choice if tool_choice is not None else "auto",
    )
    return model.api.uses_responses_api(tool_infos, config)


async def inspect_responses_api_request_impl(
    json_data: dict[str, Any],
    headers: dict[str, str] | None,
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: AgentBridge,
) -> Response:
    _reject_previous_response_id(json_data)

    # resolve model
    bridge_model_name = str(json_data["model"])
    routing = resolve_bridge_model(
        bridge_model_name,
        model_aliases=bridge.model_aliases,
        model_resolver=bridge.model_resolver,
        model=bridge.model,
        allow_client_model_names=bridge.allow_client_model_names,
        provider="openai",
    )
    model = routing.model
    model_name = model.api.model_name
    is_openai = _is_openai_responses_provider(model)

    # record parallel tool calls
    parallel_tool_calls = json_data.get("parallel_tool_calls", True)

    # validate computer use compatibility
    responses_tools: list[ToolParam] = list(json_data.get("tools", []))

    # some CLI agents (e.g. codex >= 0.144) declare their tools via
    # `additional_tools` input items rather than (or in addition to) the
    # request's top-level `tools` array. Merge those declarations into the
    # tool list so the generate() call carries real tools -- otherwise the
    # model receives no tools at all and cannot emit structured tool calls.
    input: str | list[ResponseInputItemParam] = json_data["input"]
    declared_tool_keys = {
        (tool.get("type"), tool.get("name")) for tool in responses_tools
    }
    if isinstance(input, list):
        for item in input:
            if isinstance(item, dict) and is_additional_tools(item):
                for declared in item.get("tools", []) or []:
                    key = (declared.get("type"), declared.get("name"))
                    if key not in declared_tool_keys:
                        declared_tool_keys.add(key)
                        responses_tools.append(declared)

    # convert openai tools to inspect tools (don't pass custom tools on to
    # non openai models as they don't know how to handle them). Track which
    # tool names belong to a namespace so we can restore the `namespace`
    # field on outgoing ResponseFunctionToolCalls (codex-cli dispatches by
    # (namespace, name) and would reject calls with a missing namespace).
    tools: list[ToolInfo | Tool] = []
    tool_namespaces: dict[str, str] = {}
    for tool in responses_tools:
        if not is_openai and tool["type"] == "custom":
            continue
        # tool_search passthrough is OpenAI-Responses-only; drop for other targets
        if not is_openai and is_tool_search_tool_param(tool):
            continue
        if is_namespace_tool_param(tool):
            _harvest_tool_namespaces(tool, tool_namespaces)
        tools.extend(
            tools_from_responses_tool(
                tool,
                web_search,
                code_execution,
                bridge.allow_remote_mcp,
                bridge=bridge,
            )
        )
    tools = [tool for tool in tools if tool]

    # checked on the converted tools, so a computer tool declared inside a
    # namespace (top-level or in an `additional_tools` item) counts too
    has_computer_use = _has_native_computer_tool(tools)
    if has_computer_use and not is_openai:
        raise RuntimeError(
            f"computer use with the OpenAI Responses agent bridge requires an "
            f"OpenAI model, got '{ModelName(model)}'"
        )
    if has_computer_use and _eval_responses_store(model) is False:
        raise BridgePolicyError(
            "the OpenAI computer tool requires provider-side storage, which this "
            "eval turns off (store=False); enable it with the responses_store model "
            "arg to allow computer use through the agent bridge"
        )

    # client-controlled; validated by tool_choice_from_responses_tool_choice below
    responses_tool_choice: Any = json_data.get("tool_choice", None)
    tool_choice = relax_tool_choice_for_withheld(
        tool_choice_from_responses_tool_choice(responses_tool_choice), tools
    )

    # convert inspect messages (input was read above, before tool merging)

    # deferred namespace tools (e.g. codex multi_agent) are not declared in the
    # top-level `tools` array; they are discovered via tool_search and appear as
    # namespace entries inside tool_search_output items in the conversation.
    # Harvest those too so outgoing function calls carry the right `namespace`.
    # (As declarations for grant resolution they are read from the generation
    # input instead, per attempt: `_declarations_in_input` below.)
    if isinstance(input, list):
        for item in input:
            if isinstance(item, dict) and is_tool_search_output(item):
                for discovered in item.get("tools", []) or []:
                    if isinstance(discovered, dict) and is_namespace_tool_param(
                        discovered
                    ):
                        _harvest_tool_namespaces(discovered, tool_namespaces)

    debug_log("SCAFFOLD INPUT", input)

    messages = messages_from_responses_input(
        input,
        tools,
        model_name,
        output_items=cast(
            Mapping[str, ResponseInputItemParam], bridge._responses_output_items
        ),
    )
    await validate_bridge_media(bridge, messages)
    debug_log("INSPECT MESSAGES", messages)

    # extract generate config (hoist instructions into system_message)
    config = generate_config_from_openai_responses(json_data)
    if not bridge.forward_generation_config:
        clear_generation_params(config)
    withhold_client_request_settings(
        bridge, config, _eval_request_settings(model, has_computer_use)
    )
    validate_client_config(config)
    drop_client_extra_body_for_google(model, config)
    config.extra_headers = headers
    if config.system_message:
        messages.insert(0, ChatMessageSystem(content=config.system_message))
        config.system_message = None

    # try to maintain id stability
    apply_message_ids(bridge, messages)

    # give inspect-level config priority over agent default config
    config = resolve_generate_config(model, config)

    client_reasoning = json_data.get("reasoning", None)

    def with_client_reasoning(
        model: Model,
        tools: Sequence[ToolInfo | Tool],
        tool_choice: ToolChoice | None,
        config: GenerateConfig,
    ) -> GenerateConfig:
        # the Responses provider takes the reasoning fields GenerateConfig does
        # not model from extra_body (other providers would send them on as they
        # are); a `reasoning` object in the Inspect model's own extra_body wins
        if (
            bridge.forward_generation_config
            and isinstance(client_reasoning, dict)
            and _sends_responses_requests(model, tools, tool_choice, config)
        ):
            extra_body = {"reasoning": client_reasoning} | (config.extra_body or {})
            return config.model_copy(update={"extra_body": extra_body})
        return config

    # if there is a bridge filter give it a shot first
    output, c_message = await bridge_generate(
        bridge,
        model,
        messages,
        tools,
        tool_choice,
        config,
        requested_model=bridge_model_name,
        declared_in_input=lambda messages: _declarations_in_input(
            messages, web_search, code_execution, bridge
        ),
        routing=routing,
        finalize_config=with_client_reasoning,
    )
    if c_message is not None:
        messages.append(c_message)

    debug_log("INSPECT OUTPUT", output.message)

    # return response
    response = Response(
        id=output.message.id or uuid(),
        created_at=int(time()),
        incomplete_details=responses_incomplete_details(
            truncated_stop_reason(output.choices[0])
        ),
        model=model_name,
        object="response",
        output=responses_output_items_from_assistant_message(
            output.message, tool_namespaces
        ),
        parallel_tool_calls=parallel_tool_calls,
        tool_choice=responses_tool_choice_param_to_tool_choice(responses_tool_choice),
        tools=responses_tool_params_to_tools(responses_tools),
        usage=responses_model_usage(output.usage),
    )
    debug_log("SCAFFOLD RESPONSE", response)
    output_item_params = [
        cast(
            ResponseInputItemParam,
            item.model_dump(mode="json", exclude_none=True),
        )
        for item in response.output
    ]
    emitted_output_items: list[tuple[str, dict[str, Any]]] = []
    for output_item in output_item_params:
        item_id = output_item.get("id")
        if isinstance(item_id, str) and item_id:
            emitted_output_items.append(
                (item_id, copy.deepcopy(cast(dict[str, Any], output_item)))
            )
    transported = messages_from_responses_input(
        output_item_params,
        tools,
        model_name,
    )

    # update state if we have more messages than the last generation
    await bridge._track_state(messages, output, [transported])

    for item_id, output_item_copy in emitted_output_items:
        bridge._responses_output_items[item_id] = output_item_copy

    return response


_ALPHA_SEARCH_DEFAULTS: dict[str, Any] = {
    "external_web_access": True,
    "allowed_callers": ["direct"],
}

_ALPHA_SEARCH_MEDIA_TYPES = frozenset(
    {"input_image", "input_file", "input_audio", "computer_screenshot"}
)
_ALPHA_SEARCH_MEDIA_URI_KEYS = ("image_url", "file_data", "file_url")


def _alpha_search_access_rank(value: Any) -> int | None:
    """Rank an `external_web_access` value by how broadly it accesses the web."""
    if isinstance(value, bool):
        return 2 if value else 0
    if isinstance(value, str):
        return {"cached": 0, "indexed": 1, "live": 2}.get(value)
    return None


def _alpha_search_value_matches(value: Any, default_value: Any) -> bool:
    """Compare a setting against its default without bool/int equality traps."""
    if isinstance(value, bool) != isinstance(default_value, bool):
        return False
    if default_value is True or default_value == "live":
        return _alpha_search_access_rank(value) == 2
    if default_value is False or default_value == "cached":
        return _alpha_search_access_rank(value) == 0
    return bool(value == default_value)


def _narrow_alpha_search_web_access(current: Any, value: Any) -> Any:
    """Allow a client to restrict `external_web_access`, never widen it."""
    cur_rank = _alpha_search_access_rank(True if current is None else current)
    val_rank = _alpha_search_access_rank(value)
    if cur_rank is not None and val_rank is not None and val_rank < cur_rank:
        return value
    return None


def _validate_alpha_search_content_block(block: Any, location: str) -> None:
    if not isinstance(block, dict):
        raise BridgePolicyError(
            "invalid request field in bridged request "
            f"({location}: input should be an object, got {type(block).__name__})"
        )
    if "type" not in block:
        raise BridgePolicyError(
            "invalid request field in bridged request "
            f"({location}: missing required 'type' field)"
        )
    block_type = block["type"]
    if not isinstance(block_type, str) or not block_type.strip():
        raise BridgePolicyError(
            "invalid request field in bridged request "
            f"({location}.type: expected a non-empty string, got {type(block_type).__name__})"
        )


def _validate_alpha_search_input(
    raw_input: Any,
) -> str | list[dict[str, Any]] | None:
    if raw_input is None:
        return None
    if isinstance(raw_input, str):
        return raw_input
    if isinstance(raw_input, list):
        validated: list[dict[str, Any]] = []
        for index, item in enumerate(raw_input):
            if not isinstance(item, dict):
                raise BridgePolicyError(
                    "invalid request field in bridged request "
                    f"(input[{index}]: input should be an object, got {type(item).__name__})"
                )
            item_type: str | None
            if "type" in item:
                raw_type = item["type"]
                if not isinstance(raw_type, str) or not raw_type.strip():
                    raise BridgePolicyError(
                        "invalid request field in bridged request "
                        f"(input[{index}].type: expected a non-empty string, got {type(raw_type).__name__})"
                    )
                if is_item_reference(cast(ResponseInputItemParam, item)):
                    raise BridgePolicyError(
                        "item_reference is not supported by the agent bridge on "
                        "/v1/alpha/search; send full input items instead"
                    )
                item_type = raw_type
            else:
                role = item.get("role")
                if (
                    not isinstance(role, str)
                    or not role.strip()
                    or "content" not in item
                ):
                    raise BridgePolicyError(
                        "invalid request field in bridged request "
                        f"(input[{index}]: missing required 'type' field)"
                    )
                item_type = None

            if item_type in (None, "message", "agent_message"):
                if item_type in (None, "message") and "role" in item:
                    role = item["role"]
                    if not isinstance(role, str) or not role.strip():
                        raise BridgePolicyError(
                            "invalid request field in bridged request "
                            f"(input[{index}].role: expected a non-empty string, got {type(role).__name__})"
                        )
                content = item.get("content")
                if content is None:
                    if item_type != "agent_message":
                        raise BridgePolicyError(
                            "invalid request field in bridged request "
                            f"(input[{index}].content: input should be a string, object, or list, got NoneType)"
                        )
                elif isinstance(content, str):
                    pass
                elif isinstance(content, list):
                    for part_index, part in enumerate(content):
                        _validate_alpha_search_content_block(
                            part, f"input[{index}].content[{part_index}]"
                        )
                elif isinstance(content, dict):
                    _validate_alpha_search_content_block(
                        content, f"input[{index}].content"
                    )
                else:
                    raise BridgePolicyError(
                        "invalid request field in bridged request "
                        f"(input[{index}].content: input should be a string, object, or list, got {type(content).__name__})"
                    )
            elif item_type in ("function_call_output", "custom_tool_call_output"):
                output = item.get("output")
                if isinstance(output, list):
                    for part_index, part in enumerate(output):
                        _validate_alpha_search_content_block(
                            part, f"input[{index}].output[{part_index}]"
                        )
            elif item_type == "computer_call_output":
                output = item.get("output")
                if isinstance(output, dict):
                    _validate_alpha_search_content_block(
                        output, f"input[{index}].output"
                    )
                elif isinstance(output, list):
                    for part_index, part in enumerate(output):
                        _validate_alpha_search_content_block(
                            part, f"input[{index}].output[{part_index}]"
                        )
            validated.append(item)
        return validated
    raise BridgePolicyError(
        "invalid request field in bridged request "
        f"(input: input should be a string or list, got {type(raw_input).__name__})"
    )


def _validate_alpha_search_response(response: object) -> dict[str, JsonValue]:
    """Validate the upstream `/alpha/search` JSON payload against Codex `SearchResponse`.

    Requires `output: str`, optional `encrypted_output: str | None`, and optional
    `results: list[Any] | None`. Result elements and unknown top-level fields
    are kept opaque for forward compatibility. Error messages omit response
    body values so upstream content is never leaked.
    """
    if not isinstance(response, dict):
        raise ModelGenerateError(
            f"Unexpected /alpha/search response type from provider: {type(response).__name__}",
            status_code=502,
            provider_message=(
                f"Upstream /alpha/search returned {type(response).__name__} instead of a JSON object"
            ),
        )
    if "output" not in response:
        raise ModelGenerateError(
            "Invalid /alpha/search response from provider: missing required field 'output'",
            status_code=502,
            provider_message=(
                "Upstream /alpha/search response is missing required field 'output'"
            ),
        )
    output = response["output"]
    if not isinstance(output, str):
        raise ModelGenerateError(
            f"Invalid /alpha/search response field 'output': expected str, got {type(output).__name__}",
            status_code=502,
            provider_message=(
                f"Upstream /alpha/search response field 'output' must be a string, got {type(output).__name__}"
            ),
        )
    if "encrypted_output" in response:
        encrypted_output = response["encrypted_output"]
        if encrypted_output is not None and not isinstance(encrypted_output, str):
            raise ModelGenerateError(
                "Invalid /alpha/search response field 'encrypted_output': "
                f"expected str or null, got {type(encrypted_output).__name__}",
                status_code=502,
                provider_message=(
                    "Upstream /alpha/search response field 'encrypted_output' must be a string or null, "
                    f"got {type(encrypted_output).__name__}"
                ),
            )
    if "results" in response:
        results = response["results"]
        if results is not None and not isinstance(results, list):
            raise ModelGenerateError(
                "Invalid /alpha/search response field 'results': "
                f"expected list or null, got {type(results).__name__}",
                status_code=502,
                provider_message=(
                    "Upstream /alpha/search response field 'results' must be an array or null, "
                    f"got {type(results).__name__}"
                ),
            )
    return cast(dict[str, JsonValue], response)


async def _validate_alpha_search_media_block(
    bridge: AgentBridge, block: dict[str, Any]
) -> None:
    block_type = block.get("type")
    is_media_type = (
        isinstance(block_type, str) and block_type in _ALPHA_SEARCH_MEDIA_TYPES
    )
    has_media_key = "file_id" in block or any(
        key in block for key in _ALPHA_SEARCH_MEDIA_URI_KEYS
    )
    if not is_media_type and not has_media_key:
        return
    raw_file_id = block.get("file_id")
    if (
        raw_file_id is not None
        and (is_media_type or isinstance(raw_file_id, str))
        and not bridge.allow_remote_media
    ):
        raise BridgePolicyError(
            "Bridged media content in /v1/alpha/search input cannot reference a "
            "provider 'file_id'; send an inline 'data:' URI instead."
        )
    for key in _ALPHA_SEARCH_MEDIA_URI_KEYS:
        if key not in block:
            continue
        raw_uri = block[key]
        if raw_uri is None:
            continue
        if isinstance(raw_uri, dict):
            nested_url = raw_uri.get("url")
            if nested_url is None:
                continue
            if not isinstance(nested_url, str):
                raise BridgePolicyError(
                    "invalid request field in bridged request "
                    f"(input.{key}.url: input should be a string, got {type(nested_url).__name__})"
                )
            uri = nested_url
            is_nested = True
        elif isinstance(raw_uri, str):
            uri = raw_uri
            is_nested = False
        else:
            raise BridgePolicyError(
                "invalid request field in bridged request "
                f"(input.{key}: input should be a string, got {type(raw_uri).__name__})"
            )

        if is_data_uri(uri):
            continue
        if not bridge.allow_remote_media:
            label = block_type if isinstance(block_type, str) else "media"
            raise BridgePolicyError(
                f"Bridged {label} content in /v1/alpha/search input "
                "must be an inline 'data:' URI; the agent bridge will not "
                "dereference a non-inline reference."
            )
        materialized = await materialize_media(uri)
        if is_nested:
            raw_uri["url"] = materialized
        else:
            block[key] = materialized


async def _walk_alpha_search_media(bridge: AgentBridge, node: Any) -> None:
    if isinstance(node, dict):
        await _validate_alpha_search_media_block(bridge, node)
        for value in node.values():
            if isinstance(value, (dict, list)):
                await _walk_alpha_search_media(bridge, value)
    elif isinstance(node, list):
        for entry in node:
            if isinstance(entry, (dict, list)):
                await _walk_alpha_search_media(bridge, entry)


async def _walk_alpha_search_tool_declarations(
    bridge: AgentBridge, tools: list[Any]
) -> None:
    for tool in tools:
        if not isinstance(tool, dict):
            if isinstance(tool, list):
                await _walk_alpha_search_media(bridge, tool)
            continue
        if is_namespace_tool_param(cast(Any, tool)):
            await _validate_alpha_search_media_block(bridge, tool)
            for key, value in tool.items():
                if key == "tools" and isinstance(value, list):
                    await _walk_alpha_search_tool_declarations(bridge, value)
                elif isinstance(value, (dict, list)):
                    await _walk_alpha_search_media(bridge, value)
        elif (
            is_function_tool_param(cast(Any, tool))
            and isinstance(tool.get("name"), str)
            and isinstance(tool.get("parameters"), dict)
        ):
            # A function tool's `parameters` is a JSON Schema describing tool
            # arguments (including `properties`, `examples`, `default`, nested
            # schemas, `items`, and `anyOf`/`oneOf`/`allOf`), not media content.
            await _validate_alpha_search_media_block(bridge, tool)
            for key, value in tool.items():
                if key == "parameters":
                    continue
                if isinstance(value, (dict, list)):
                    await _walk_alpha_search_media(bridge, value)
        else:
            await _walk_alpha_search_media(bridge, tool)


async def _validate_alpha_search_input_media(
    bridge: AgentBridge,
    raw_input: str | list[dict[str, Any]] | None,
) -> str | list[dict[str, Any]] | None:
    if raw_input is None or isinstance(raw_input, str):
        return raw_input
    copied_input = copy.deepcopy(raw_input)
    for item in copied_input:
        if is_additional_tools(
            cast(ResponseInputItemParam, item)
        ) or is_tool_search_output(cast(ResponseInputItemParam, item)):
            await _validate_alpha_search_media_block(bridge, item)
            for key, value in item.items():
                if key == "tools" and isinstance(value, list):
                    await _walk_alpha_search_tool_declarations(bridge, value)
                elif isinstance(value, (dict, list)):
                    await _walk_alpha_search_media(bridge, value)
        else:
            await _walk_alpha_search_media(bridge, item)
    return copied_input


async def inspect_alpha_search_request_impl(
    json_data: dict[str, Any],
    headers: dict[str, str] | None,
    web_search: WebSearchProviders | None,
    bridge: AgentBridge,
) -> dict[str, JsonValue]:
    """Forward Codex standalone web search (`POST /v1/alpha/search`) to OpenAI.

    Only direct OpenAI models (`OpenAIAPI`, excluding Azure and Bedrock) are
    supported. Outgoing payloads are built from an explicit allowlist of
    Codex `SearchRequest` fields; `max_output_tokens` is preserved as a
    response-size budget, while `reasoning` is forwarded only when
    `bridge.forward_generation_config` is `True`. Shares the model's connection
    pool (`Model._connection_concurrency`) with `Model.generate()`, disables
    SDK-internal retries per request (`max_retries=0`) so no attempt bypasses
    Inspect's limit checks, and validates responses against Codex
    `SearchResponse`. Because `/v1/alpha/search` returns no token usage and is
    not an assistant turn, this route emits no `ModelEvent` (Codex feeds the
    returned `output` text into the next `/v1/responses` turn as a
    `function_call_output`).
    """
    _reject_previous_response_id(json_data)
    bridge_model_name = client_request_string(json_data.get("model", None), "model")
    if not bridge_model_name.strip():
        raise BridgePolicyError(
            "invalid request field in bridged request (model: must not be empty)"
        )

    request_id = (
        client_request_string(json_data["id"], "id")
        if json_data.get("id") is not None
        else None
    )
    commands = (
        client_request_object(json_data["commands"], "commands")
        if json_data.get("commands") is not None
        else None
    )
    settings = (
        client_request_object(json_data["settings"], "settings")
        if json_data.get("settings") is not None
        else None
    )
    reasoning = (
        client_request_object(json_data["reasoning"], "reasoning")
        if json_data.get("reasoning") is not None
        else None
    )
    max_output_tokens: int | None = None
    if json_data.get("max_output_tokens") is not None:
        raw_max_tokens = json_data["max_output_tokens"]
        if (
            not isinstance(raw_max_tokens, int)
            or isinstance(raw_max_tokens, bool)
            or raw_max_tokens <= 0
        ):
            raise BridgePolicyError(
                "invalid request field in bridged request "
                f"(max_output_tokens: expected a positive integer, got {raw_max_tokens!r})"
            )
        max_output_tokens = raw_max_tokens
    raw_input = _validate_alpha_search_input(json_data.get("input"))

    if web_search is None:
        raise BridgePolicyError(
            "web_search is not enabled on this agent bridge; grant it with the "
            "bridge's web_search option to allow /v1/alpha/search requests"
        )
    if "openai" not in web_search or web_search["openai"] is False:
        raise BridgePolicyError(
            "OpenAI web_search is not enabled in this agent bridge's web_search "
            "configuration; enable the 'openai' web_search provider to allow "
            "/v1/alpha/search requests"
        )

    routing = resolve_bridge_model(
        bridge_model_name,
        model_aliases=bridge.model_aliases,
        model_resolver=bridge.model_resolver,
        model=bridge.model,
        allow_client_model_names=bridge.allow_client_model_names,
        provider="openai",
    )
    if routing.redirected:
        _warn_redirect(routing, bridge.model)
    model = routing.model

    from openai import APIConnectionError, APITimeoutError

    from inspect_ai.model._providers.openai import OpenAIAPI

    if (
        not isinstance(model.api, OpenAIAPI)
        or model.api.is_azure()
        or model.api.is_bedrock()
    ):
        raise BridgePolicyError(
            "standalone web search (/v1/alpha/search) requires a direct OpenAI "
            f"model, got '{ModelName(model)}'"
        )

    validated_input = await _validate_alpha_search_input_media(bridge, raw_input)

    openai_options = web_search.get("openai", None)
    eval_options = dict(openai_options) if isinstance(openai_options, dict) else {}
    client_settings = client_tool_options(settings) if settings is not None else {}

    # Preserve equivalent `external_web_access` aliases (e.g. "live" vs True,
    # "cached" vs False) without triggering a spurious override warning, and
    # avoid Python's 1 == True / 0 == False silently dropping non-bool numbers.
    eval_access = eval_options.get("external_web_access", True)
    client_access = client_settings.get("external_web_access")
    equivalent_access: Any = None
    has_equivalent_access = False
    ignored_numeric_access: dict[str, Any] | None = None
    if "external_web_access" in client_settings:
        if isinstance(client_access, (int, float)) and not isinstance(
            client_access, bool
        ):
            ignored_numeric_access = {
                "external_web_access": client_settings.pop("external_web_access")
            }
        else:
            eval_rank = _alpha_search_access_rank(eval_access)
            client_rank = _alpha_search_access_rank(client_access)
            if (
                eval_rank is not None
                and client_rank is not None
                and eval_rank == client_rank
            ):
                has_equivalent_access = True
                equivalent_access = client_settings.pop("external_web_access")

    if ignored_numeric_access is not None:
        warn_ignored_client_setting(
            bridge,
            "/v1/alpha/search settings.external_web_access",
            ignored_numeric_access,
            {},
            "set them with the bridge's web_search option",
        )

    governed_options = eval_tool_options(
        bridge,
        "/v1/alpha/search settings",
        client_settings,
        eval_options,
        "set them with the bridge's web_search option",
        defaults=_ALPHA_SEARCH_DEFAULTS,
        narrowing={"external_web_access": _narrow_alpha_search_web_access},
        client_settable=("user_location", "search_context_size"),
    )
    effective_settings: dict[str, Any] = {
        key: client_settings[key]
        for key, default_val in _ALPHA_SEARCH_DEFAULTS.items()
        if key in client_settings
        and _alpha_search_value_matches(client_settings[key], default_val)
    }
    effective_settings.update(governed_options)
    if has_equivalent_access and "external_web_access" not in eval_options:
        effective_settings["external_web_access"] = equivalent_access

    payload: dict[str, Any] = {"model": model.api.api_model_name()}
    if request_id is not None:
        payload["id"] = request_id
    if validated_input is not None:
        payload["input"] = validated_input
    if commands is not None:
        payload["commands"] = copy.deepcopy(commands)
    if bridge.forward_generation_config and reasoning is not None:
        payload["reasoning"] = copy.deepcopy(reasoning)
    if max_output_tokens is not None:
        payload["max_output_tokens"] = max_output_tokens
    if effective_settings:
        payload["settings"] = effective_settings

    from inspect_ai._control.pause import wait_generate_dispatch

    merged_headers = resolve_generate_config(
        model, GenerateConfig(extra_headers=headers)
    ).extra_headers
    config = model._resolve_config(GenerateConfig(extra_headers=merged_headers))
    _check_limits_before_dispatch(model)
    model.verify_model_apis()
    model._refuse_redacted_credentials(config)

    async with model._connection_concurrency(config) as connection:
        await wait_generate_dispatch(model, connection)
        await model.api._client_requests.wait_available()
        # A concurrent call can hit a limit while queued for a slot or refresh.
        _check_limits_before_dispatch(model)
        model.verify_model_apis()
        with model.api._client_requests.request():
            try:
                # Disable SDK-internal retries per request (without mutating the
                # shared client) so retries cannot bypass Inspect's limit checks;
                # upstream 429/5xx responses are forwarded directly so any
                # subsequent client retry re-enters bridge checks.
                response = await model.api.client.post(
                    "/alpha/search",
                    cast_to=object,
                    body=payload,
                    options=(
                        {"max_retries": 0, "headers": config.extra_headers}
                        if config.extra_headers
                        else {"max_retries": 0}
                    ),
                )
            except APITimeoutError:
                raise ModelGenerateError(
                    "Upstream /alpha/search request timed out",
                    status_code=504,
                    provider_message="Upstream /alpha/search request timed out",
                ) from None
            except APIConnectionError:
                raise ModelGenerateError(
                    "Upstream /alpha/search connection failed",
                    status_code=502,
                    provider_message="Upstream /alpha/search connection failed",
                ) from None
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise ModelGenerateError(
                    "Invalid /alpha/search response from provider: malformed JSON body",
                    status_code=502,
                    provider_message="Upstream /alpha/search returned malformed JSON",
                ) from None
    return _validate_alpha_search_response(response)


def _reject_previous_response_id(json_data: dict[str, Any]) -> None:
    """Refuse a request that continues from a stored response.

    The bridge keeps no provider-side response state: it generates from the
    request's `input` alone, and the response ids it returns are Inspect message
    ids that the provider never issued. Forwarding the field could only continue
    from a response this bridge did not produce (one stored at the provider under
    the eval's credentials), and dropping it would generate without the earlier
    turns, so the request is refused with a 400.
    """
    if json_data.get("previous_response_id", None) is not None:
        raise BridgePolicyError(
            "previous_response_id is not supported by the agent bridge; "
            "send the full conversation in 'input'"
        )


def _has_native_computer_tool(tools: list[ToolInfo | Tool]) -> bool:
    """Whether the request declares the provider's native computer tool.

    That is Inspect's `computer()` tool, unless it is a verbatim function or
    custom declaration that only shares the name. The provider turns storage on
    when it sends the tool natively. It sends `computer()` as a function tool,
    with storage left off, to a model without native computer use; the bridge
    treats that request as a computer use request all the same.
    """
    for tool in tools:
        info = tool if isinstance(tool, ToolInfo) else tool_to_tool_info(tool)
        if is_computer_tool_info(info) and RESPONSES_VERBATIM not in (
            info.options or {}
        ):
            return True
    return False


def _eval_request_settings(model: Model, has_computer_use: bool) -> dict[str, Any]:
    """The values the eval's configuration gives the Responses fields the bridge withholds.

    Follows the Responses request builder: the `responses_store` model arg of the
    OpenAI and OpenAI-compatible providers, and the OpenAI provider's
    `service_tier` model arg, take precedence over `GenerateConfig.extra_body`.
    When neither sets a field, `store=False` is sent (or `store=True` for a
    request with a native computer tool) and `service_tier` and `truncation` stay
    at the API defaults.
    """
    extra_body = resolve_generate_config(model, GenerateConfig()).extra_body or {}
    service_tier = extra_body.get("service_tier", "auto")
    try:
        from inspect_ai.model._providers.openai import OpenAIAPI
    except ImportError:
        pass
    else:
        if isinstance(model.api, OpenAIAPI):
            service_tier = model.api.service_tier or service_tier
    store = _eval_responses_store(model)
    return {
        "service_tier": service_tier,
        "store": store is True or (has_computer_use and store is None),
        "truncation": extra_body.get("truncation", "disabled"),
    }


def _eval_responses_store(model: Model) -> bool | None:
    """The storage setting the eval's configuration gives Responses requests, if any.

    The `responses_store` model arg of the OpenAI and OpenAI-compatible providers
    takes precedence over `store` in `GenerateConfig.extra_body`. `None` means the
    eval did not set it, in which case the provider sends `store=False` unless the
    request has a computer tool, which turns storage on.
    """
    try:
        from inspect_ai.model._providers.openai import OpenAIAPI
        from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI
    except ImportError:
        pass
    else:
        if (
            isinstance(model.api, (OpenAIAPI, OpenAICompatibleAPI))
            and model.api.responses_store is not None
        ):
            return model.api.responses_store
    extra_body = resolve_generate_config(model, GenerateConfig()).extra_body or {}
    store = extra_body.get("store", None)
    return store if isinstance(store, bool) else None


def _declarations_in_input(
    messages: list[ChatMessage],
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: AgentBridge,
) -> list[ToolInfo]:
    """The tools declared to the model by native `tool_search` results in `messages`.

    `messages_from_responses_input` carries each `tool_search_output` item as a
    `ChatMessageTool` whose content is the discovered tools as JSON; this reads
    them back (`_discovered_tool_declarations`). `bridge_generate` calls it on
    the input of each generation attempt, so the declarations are the ones the
    model saw after compaction and any filter rewrite, not the request's.

    A result counts as native discovery only when the Responses encoder replays
    it as a `tool_search_output` item (`tool_search_results`): the call it
    answers is cached as a ``tool_search_call`` (the bridge seeds that cache
    from the inbound item) and replays from that cache. An ordinary tool's result is never one, however the tool
    is named, so a function called ``tool_search`` cannot declare a host tool
    through its output. The discovered tools are exactly the list the encoder
    replays to the model (`tool_search_output_tools`): validated as a whole, so
    a result with any invalid entry (a filter's or the scaffold's rewrite)
    declares nothing, just as the model is then told nothing; no entry is
    salvaged for grants alone. Of those, only the client-run entries can declare
    a tool, and they are the ones `granted_discovered_tools` replays as sent;
    the provider-run entries it converts or withholds are skipped here, since
    the target may not be sent Responses requests at all.
    """
    declarations: list[ToolInfo] = []
    for message in tool_search_results(messages):
        if message.error is not None:
            continue
        for discovered in tool_search_output_tools(message):
            if discovered.get("type") not in _CLIENT_RUN_TOOL_TYPES:
                continue
            declarations.extend(
                _discovered_tool_declarations(
                    discovered, web_search, code_execution, bridge
                )
            )
    return declarations


def _discovered_tool_declarations(
    discovered: Any,
    web_search: WebSearchProviders | None,
    code_execution: CodeExecutionProviders | None,
    bridge: AgentBridge,
) -> list[ToolInfo]:
    """The declarations a `tool_search_output` entry makes to the model.

    A tool discovered through `tool_search` is declared to the model by this
    entry rather than by the request's tools array, so the grant resolver must
    see it too (`_declarations_in_input`, through
    `bridge_generate(declared_in_input=)`), carrying the served description, the
    schema and the namespace (`RESPONSES_NAMESPACE`) exactly as a top-level
    declaration would. Conversion goes through
    `tools_from_responses_tool`, which needs a schema: entries listed by name
    only (Codex's deferred ``multi_agent`` tools) declare nothing a call could
    be matched to and are skipped. Nothing here reaches the model or changes
    what the scaffold receives.
    """

    def declarable(entry: Any) -> bool:
        return isinstance(entry, dict) and "parameters" in entry

    if is_namespace_tool_param(discovered):
        inner = [
            {**entry, "description": entry.get("description")}
            for entry in discovered.get("tools", []) or []
            if declarable(entry)
        ]
        if not inner:
            return []
        discovered = {**discovered, "tools": inner}
    elif declarable(discovered):
        discovered = {**discovered, "description": discovered.get("description")}
    else:
        return []
    return [
        tool
        for tool in tools_from_responses_tool(
            cast(ToolParam, discovered),
            web_search,
            code_execution,
            bridge.allow_remote_mcp,
            bridge=bridge,
        )
        if isinstance(tool, ToolInfo)
    ]


_CLIENT_RUN_TOOL_TYPES = ("function", "custom", "namespace")
"""Tool types the scaffold runs itself, which a tool search result may carry as sent."""


def granted_discovered_tools(
    discovered: list[Any], allow_remote_mcp: bool
) -> list[Any]:
    """The tools of a `tool_search` result that the agent bridge grants.

    OpenAI serves the tools a `tool_search_output` lists as if they were in the
    request's `tools`, including provider-run tools such as `mcp`. Every bridge
    dialect replays tool search results through the same encoder, so
    `bridge_generate` applies this to each result it reads
    (`tool_search_tools_policy`), whichever request produced the message.

    `discovered` is the validated list. Function, custom and namespace entries
    are kept. An `mcp` entry goes through `tool_from_responses_tool`, the rule
    (and warning) of the `tools` path: it is dropped there unless
    `allow_remote_mcp`, and otherwise replaced by the declaration that path
    sends for it. Other tools are withheld even when the bridge grants them,
    since their eval-governed options are applied only to tools in `tools`.
    """
    granted: list[Any] = []
    for entry in discovered:
        tool_type = entry.get("type") if isinstance(entry, dict) else None
        if tool_type in _CLIENT_RUN_TOOL_TYPES:
            granted.append(entry)
        elif tool_type == "mcp":
            tool = tool_from_responses_tool(
                cast(ToolParam, entry), None, None, allow_remote_mcp
            )
            mcp = maybe_mcp_tool(tool) if isinstance(tool, ToolInfo) else None
            if mcp is not None:
                granted.append(mcp)
        else:
            warn_once(
                logger,
                f"The bridged agent returned a '{tool_type}' tool from tool search. "
                "The agent bridge serves only function, custom, namespace and "
                "granted mcp tools from a tool search result, so it has been "
                "withheld from the model.",
            )
    return granted


def _harvest_tool_namespaces(
    namespace_tool: Any, tool_namespaces: dict[str, str]
) -> None:
    """Map each inner tool name to its namespace (codex dispatches by (namespace, name))."""
    ns_name = namespace_tool.get("name")
    if not isinstance(ns_name, str):
        return
    for inner in namespace_tool.get("tools", []) or []:
        inner_name = cast(dict[str, Any], inner).get("name")
        if isinstance(inner_name, str):
            tool_namespaces[inner_name] = ns_name


def _seed_function_call_namespace(param: ResponseFunctionToolCallParam) -> bool:
    """Cache an inbound namespaced function call for verbatim replay to the real model.

    Only seeds when the call carries a `namespace` and isn't already cached
    (in-sample generations are cached by the provider with richer detail, so we
    never clobber those). Returns whether it seeded.
    """
    namespace = param.get("namespace")
    if not namespace:
        return False
    call_id = param["call_id"]
    cache = assistant_internal().tool_calls
    if call_id in cache:
        return False
    cache[call_id] = ResponseFunctionToolCallParam(
        type="function_call",
        call_id=call_id,
        name=param["name"],
        arguments=param["arguments"],
        namespace=namespace,
    )
    return True


def _seed_tool_search_call(call_id: str, arguments: dict[str, Any]) -> bool:
    """Cache an inbound tool_search call so cross-process replay stays native.

    Within a sample the provider already caches the parsed call; seeding only
    matters when replaying scaffold-provided history in a fresh process (e.g.
    codex --resume), so the result replays as a native tool_search_output rather
    than a function_call_output. The `call_id in cache` guard ensures we never
    clobber a richer in-sample entry. Returns whether it seeded.
    """
    cache = assistant_internal().tool_calls
    if call_id in cache:
        return False
    cache[call_id] = ToolSearchCall(
        type="tool_search_call",
        id=call_id,
        call_id=call_id,
        arguments=arguments,
        execution="client",
        status="completed",
    )
    return True


def debug_log(caption: str, o: Any) -> None:
    # from inspect_ai._util.json import to_json_str_safe

    # print(caption)
    # print(to_json_str_safe(o))
    pass


def tool_choice_from_responses_tool_choice(
    tool_choice: Any,
) -> ToolChoice | None:
    # `Any` rather than `ResponsesToolChoiceParam`: the value is client-controlled
    # JSON, so its shape is guarded before the first subscript for a mistyped
    # value to 400 rather than escape as a raw `TypeError`/`KeyError`.
    if tool_choice is None:
        return None
    if isinstance(tool_choice, str):
        return tool_choice_from_openai_string(tool_choice, "tool_choice")
    tool_choice = client_request_object(tool_choice, "tool_choice")
    tool_type = client_request_string(tool_choice.get("type", None), "tool_choice.type")
    match tool_type:
        case "function":
            return ToolFunction(
                name=client_request_string(
                    tool_choice.get("name", None), "tool_choice.name"
                )
            )
        case "mcp":
            # `name` is optional on the API (any tool on the server) but the
            # bridge can only force a single named tool.
            if tool_choice.get("name", None) is None:
                raise BridgePolicyError(
                    "invalid request field in bridged request (tool_choice.name: "
                    "MCP server tool choice requires 'name' for the agent bridge)"
                )
            return ToolFunction(
                name=client_request_string(tool_choice["name"], "tool_choice.name")
            )
        case "allowed_tools" | "custom":
            raise BridgePolicyError(
                "invalid request field in bridged request (tool_choice.type: "
                f"{tool_type!r} is not supported by the agent bridge)"
            )
        case "web_search_preview" | "web_search_preview_2025_03_11":
            return ToolFunction(name="web_search")
        case "code_interpreter":
            return ToolFunction(name="code_execution")
        case _:
            return ToolFunction(name=tool_type)


tool_choice_adapter = TypeAdapter[ResponsesToolChoice](ResponsesToolChoice)


def responses_tool_choice_param_to_tool_choice(
    tool_choice: ResponsesToolChoiceParam | None,
) -> ResponsesToolChoice:
    if tool_choice is None:
        return "auto"
    else:
        return tool_choice_adapter.validate_python(tool_choice)


_AUTO_CONTAINER = {"type": "auto"}
"""The code interpreter container the OpenAI provider uses when the eval names none."""


def tool_from_responses_tool(
    tool_param: ToolParam,
    web_search_providers: WebSearchProviders | None,
    code_execution_providers: CodeExecutionProviders | None,
    allow_remote_mcp: bool,
    *,
    bridge: AgentBridge | None = None,
) -> ToolInfo | Tool | None:
    """Convert a responses ToolParam into an inspect tool, or None to skip it.

    The eval's `web_search` and `code_execution` configuration governs the
    options of a declared web search or code interpreter tool. The client may
    set a web search `user_location` or `search_context_size` the eval leaves
    unset (they shape results without widening what can be searched), and may
    turn `external_web_access` off. Other differing options are ignored, with a
    warning once per `bridge`. Without a bridge (a caller that only observes
    the declarations) the same options are used and nothing is logged.
    """
    if is_function_tool_param(tool_param):
        # stash the original param so the OpenAI Responses provider can re-emit
        # it verbatim: ToolParams validation is lossy (drops schema extensions
        # like `encrypted: true`, normalizes `required`) and models with
        # reserved tool schemas (e.g. codex collaboration tools) reject drift.
        return ToolInfo(
            name=tool_param["name"],
            description=tool_param["description"] or tool_param["name"],
            parameters=ToolParams.model_validate(tool_param["parameters"]),
            options={RESPONSES_VERBATIM: dict(tool_param)},
        )
    elif is_custom_tool_param(tool_param):
        return ToolInfo(
            name=tool_param["name"],
            description=tool_param["description"] or tool_param["name"],
            parameters=ToolParams(
                properties={"input": JSONSchema(type="string", description="Input.")},
                required=["input"],
            ),
            options={
                "custom_format": tool_param["format"],
                RESPONSES_VERBATIM: dict(tool_param),
            },
        )
    elif is_web_search_tool_param(tool_param):
        if web_search_providers is None:
            withheld_bridge_tool("web_search")
            return None
        openai_options = web_search_providers.get("openai", None)
        options = eval_tool_options(
            bridge,
            "web_search options",
            client_tool_options(tool_param, "type"),
            openai_options if isinstance(openai_options, dict) else {},
            "set them with the bridge's web_search option",
            defaults={"external_web_access": True},
            narrowing={"external_web_access": narrow_to_false},
            client_settable=("user_location", "search_context_size"),
        )
        if isinstance(openai_options, dict) and options != openai_options:
            web_search_providers = cast(
                WebSearchProviders, {**web_search_providers, "openai": options}
            )
        return web_search(web_search_providers)
    elif is_code_interpreter_tool_param(tool_param):
        if code_execution_providers is None:
            withheld_bridge_tool("code_interpreter")
            return None
        openai_options = code_execution_providers.get("openai", None)
        warn_ignored_client_setting(
            bridge,
            "code_interpreter container",
            tool_param.get("container", None),
            openai_options.get("container", _AUTO_CONTAINER)
            if isinstance(openai_options, dict)
            else _AUTO_CONTAINER,
            "set it with the bridge's code_execution option",
        )
        return code_execution(providers=code_execution_providers)
    elif is_computer_tool_param(tool_param):
        return computer()
    elif is_mcp_tool_param(tool_param):
        if not allow_remote_mcp:
            withheld_bridge_tool("mcp")
            return None
        server_url = tool_param.get("server_url")
        if server_url is None:
            warn_once(
                logger,
                "MCP connectors (an mcp tool without server_url) are not supported "
                "by the agent bridge; ignoring this tool.",
            )
            return None
        allowed_tools = tool_param.get("allowed_tools")
        if isinstance(allowed_tools, dict):
            raise RuntimeError(
                "McpAllowedToolsMcpAllowedToolsFilter not supported by agent bridge"
            )
        config = MCPServerConfigHTTP(
            type="sse" if "sse" in server_url else "http",
            name=tool_param["server_label"],
            tools=allowed_tools if isinstance(allowed_tools, list) else "all",
            url=server_url,
            headers=tool_param.get("headers"),
        )
        return ToolInfo(
            name=f"mcp_server_{config.name}",
            description=f"mcp_server_{config.name}",
            options={INTERNAL_TOOL_TYPE: "mcp_call", **config.model_dump()},
        )
    elif is_tool_search_tool_param(tool_param):
        # client-resolved tool discovery (e.g. codex-cli). Preserve the native
        # tool fields in options so the OpenAI Responses provider can re-emit the
        # ToolSearchToolParam verbatim; the scaffold resolves the calls locally.
        return ToolInfo(
            name=TOOL_SEARCH_NAME,
            description=tool_param.get("description") or TOOL_SEARCH_NAME,
            options={
                TOOL_SEARCH_OPTIONS_MARKER: True,
                "description": tool_param.get("description"),
                "execution": tool_param.get("execution"),
                "parameters": tool_param.get("parameters"),
            },
        )
    else:
        # Unsupported tool type: skip it rather than failing the entire request
        # so the model can still run with the tools we do support.
        warn_once(
            logger,
            f"ToolParam of type '{tool_param.get('type')}' not supported by the "
            "agent bridge; ignoring this tool.",
        )
        return None


def tools_from_responses_tool(
    tool_param: ToolParam,
    web_search_providers: WebSearchProviders | None,
    code_execution_providers: CodeExecutionProviders | None,
    allow_remote_mcp: bool,
    *,
    bridge: AgentBridge | None = None,
) -> list[ToolInfo | Tool]:
    """Convert a responses ToolParam into zero or more inspect tools.

    NamespaceToolParam groups multiple function/custom tools under one
    logical container; it is flattened into its constituent tools. The
    enclosing namespace name is tracked separately by the caller and
    restored on outgoing ResponseFunctionToolCall.namespace so that
    scaffolds (e.g. codex-cli) which dispatch by (namespace, name) can
    locate the tool on the return trip.
    """
    if is_namespace_tool_param(tool_param):
        ns_name = tool_param.get("name")
        ns_desc = tool_param.get("description") or ns_name
        flattened: list[ToolInfo | Tool] = []
        for inner in tool_param.get("tools", []):
            inner_param = cast(ToolParam, inner)
            inner_tool = tool_from_responses_tool(
                inner_param,
                web_search_providers,
                code_execution_providers,
                allow_remote_mcp,
                bridge=bridge,
            )
            if inner_tool is not None:
                # Stash the namespace so openai_responses_tools can re-group
                # into a NamespaceToolParam on the outgoing request. Without
                # this the tool reaches the API flat as functions.<name>,
                # which OpenAI rejects on models that reserve those names for
                # encrypted tool use (e.g. codex's multi_agent_v1.spawn_agent).
                if isinstance(inner_tool, ToolInfo) and ns_name:
                    inner_tool.options = {
                        **(inner_tool.options or {}),
                        RESPONSES_NAMESPACE: (ns_name, ns_desc),
                    }
                flattened.append(inner_tool)
        return flattened
    tool = tool_from_responses_tool(
        tool_param,
        web_search_providers,
        code_execution_providers,
        allow_remote_mcp,
        bridge=bridge,
    )
    return [tool] if tool is not None else []


tool_list_adapter = TypeAdapter(list[ResponsesTool])


def responses_incomplete_details(stop_reason: StopReason) -> IncompleteDetails | None:
    match stop_reason:
        case "content_filter":
            return IncompleteDetails(reason="content_filter")
        case "max_tokens":
            return IncompleteDetails(reason="max_output_tokens")
        case _:
            return None


def responses_tool_params_to_tools(tool_params: list[ToolParam]) -> list[ResponsesTool]:
    return tool_list_adapter.validate_python(tool_params)


def generate_config_from_openai_responses(json_data: dict[str, Any]) -> GenerateConfig:
    # warn for unsupported params
    def warn_unsupported(param: str) -> None:
        if param in json_data:
            warn_once(logger, f"'{param}' option not supported for agent bridge")

    warn_unsupported("background")  # we don't proxy background polling requests
    warn_unsupported("prompt")  # prompt template

    # capture include if it exists
    include = cast(list[str], json_data.get("include", []))

    config = GenerateConfig()
    config.system_message = json_data.get("instructions", None)
    config.max_tokens = json_data.get("max_output_tokens", None)
    if "message.output_text.logprobs" in include:
        config.logprobs = True
    config.top_logprobs = json_data.get("top_logprobs", None)
    config.parallel_tool_calls = json_data.get("parallel_tool_calls", None)
    reasoning = json_data.get("reasoning", None)
    if reasoning:
        if "effort" in reasoning:
            config.reasoning_effort = reasoning["effort"]
        if "summary" in reasoning:
            config.reasoning_summary = reasoning["summary"]
        elif "generate_summary" in reasoning:
            # deprecated name for `summary`
            config.reasoning_summary = reasoning["generate_summary"]
        if "mode" in reasoning:
            config.reasoning_mode = reasoning["mode"]
    config.temperature = json_data.get("temperature", None)
    config.top_p = json_data.get("top_p", None)

    # response format
    text = client_request_object(json_data.get("text", None), "text")
    if text is not None:
        format = client_request_object(text.get("format", None), "text.format")
        if format is not None:
            if format.get("type", None) == "json_schema":
                config.response_schema = client_response_schema(
                    name=format.get("name", "schema"),
                    description=format.get("description", None),
                    json_schema=client_json_schema(
                        format.get("schema", {}), "text.format.schema"
                    ),
                    strict=format.get("strict", None),
                    dialect_field="text.format",
                )

        # `text.verbosity` has a GenerateConfig slot and the provider already
        # sends it (`params["text"]["verbosity"]`), but nothing read it off the
        # request, so a client asking for terse output silently got the model
        # default.
        verbosity = text.get("verbosity", None)
        if verbosity is not None:
            config.verbosity = verbosity

    # extra_body params (i.e. passthrough for native responses)
    extra_body: dict[str, Any] = {}
    for field in responses_extra_body_fields():
        if field in json_data:
            extra_body[field] = json_data[field]
    if len(extra_body) > 0:
        config.extra_body = extra_body

    # return config
    return config


def _resolve_item_reference(
    item: ItemReference,
    output_items: Mapping[str, ResponseInputItemParam] | None,
) -> ResponseInputItemParam:
    """Resolve an `item_reference` against output items emitted by this bridge."""
    item_id = item.get("id")
    if (
        isinstance(item_id, str)
        and item_id
        and output_items is not None
        and item_id in output_items
    ):
        return copy.deepcopy(output_items[item_id])
    raise BridgePolicyError(
        f"item_reference id {item_id!r} is unknown to this agent bridge; "
        "set store: false so the client resends full input items"
    )


def messages_from_responses_input(
    input: str | list[ResponseInputItemParam],
    tools: list[ToolInfo | Tool],
    model_name: str | None = None,
    *,
    output_items: Mapping[str, ResponseInputItemParam] | None = None,
    read_compactions: bool = False,
) -> list[ChatMessage]:
    # enture input is a list
    if isinstance(input, str):
        input = [
            Message(
                type="message",
                role="user",
                content=[ResponseInputTextParam(type="input_text", text=input)],
            )
        ]

    # resolve tools to tool info
    tools_info = [
        tool_to_tool_info(tool) if not isinstance(tool, ToolInfo) else tool
        for tool in tools
    ]

    messages: list[ChatMessage] = []
    function_calls_by_id: dict[str, str] = {}
    pending_assistant_message_params: list[ResponseInputItemParam] = []

    def collect_pending_assistant_message() -> None:
        # codex treats many id fields that are required in the openai sdk types
        # as optional (https://github.com/openai/codex/blob/main/codex-rs/protocol/src/models.rs#L67)
        # this is likely correct for store=False (which codex uses by default).
        # consequently, we provide some ids automatically so that validation succeeds.
        def ensure_id(
            param: ResponseFunctionWebSearchParam
            | ResponseComputerToolCallParam
            | ResponseCodeInterpreterToolCallParam
            | McpListToolsParam
            | McpCallParam
            | ToolSearchCall,
            prefix: str = "id",
        ) -> None:
            if "id" not in param:
                param["id"] = f"{prefix}_{uuid()}"

        if len(pending_assistant_message_params) > 0:
            content: list[Content] = []
            content_groups: list[tuple[str | None, list[Content]]] = []
            tool_calls: list[ToolCall] = []
            seeded: set[str] = set()
            for param in pending_assistant_message_params:
                content_start = len(content)
                # convert simple assistant message to standard format
                if is_simple_assistant_message(param):
                    if isinstance(param["content"], str):
                        param_content: ResponseInputMessageContentListParam = [
                            ResponseInputTextParam(
                                text=param["content"], type="input_text"
                            )
                        ]
                    else:
                        param_content = param["content"]
                    for c in param_content:
                        if c["type"] == "input_text":
                            for block in parse_content_with_internal_blocks(
                                c["text"], CONTENT_INTERNAL_TAG
                            ):
                                asst_content, content_internal = block
                                # Check for serialized <think> tags and restore as ContentReasoning
                                remaining_text, reasoning_capsule = (
                                    parse_content_with_reasoning(asst_content)
                                )
                                if reasoning_capsule is not None:
                                    content.append(
                                        ContentReasoning(
                                            reasoning=reasoning_capsule.reasoning,
                                            signature=reasoning_capsule.signature,
                                            redacted=reasoning_capsule.redacted,
                                            summary=reasoning_capsule.summary,
                                            # Preserve the stashed encrypted_content
                                            # blob so it can be replayed next turn.
                                            internal=reasoning_capsule.internal,
                                        )
                                    )
                                    asst_content = remaining_text
                                if asst_content or content_internal is not None:
                                    content.append(
                                        ContentText(
                                            text=asst_content, internal=content_internal
                                        )
                                    )
                        elif c["type"] == "input_image" and c["image_url"] is not None:
                            content.append(
                                ContentImage(image=c["image_url"], detail=c["detail"])
                            )
                        elif c["type"] == "input_file":
                            content.append(
                                ContentDocument(
                                    document=c["file_data"],
                                    filename=c["filename"],
                                    # mime_type auto-detected from file_data URI
                                )
                            )

                elif is_response_output_message(param):
                    for output in param["content"]:
                        text = str(output.get("text", output.get("refusal", "")))

                        for block in parse_content_with_internal_blocks(
                            text, CONTENT_INTERNAL_TAG
                        ):
                            asst_content, content_internal = block
                            if is_response_output_text(output):
                                # Check for serialized <think> tags and restore as ContentReasoning
                                remaining_text, reasoning_capsule = (
                                    parse_content_with_reasoning(asst_content)
                                )
                                if reasoning_capsule is not None:
                                    content.append(
                                        ContentReasoning(
                                            reasoning=reasoning_capsule.reasoning,
                                            signature=reasoning_capsule.signature,
                                            redacted=reasoning_capsule.redacted,
                                            summary=reasoning_capsule.summary,
                                            # Preserve the stashed encrypted_content
                                            # blob so it can be replayed next turn.
                                            internal=reasoning_capsule.internal,
                                        )
                                    )
                                    asst_content = remaining_text
                                if asst_content or content_internal is not None:
                                    content.append(
                                        ContentText(
                                            text=asst_content,
                                            internal=content_internal,
                                            citations=(
                                                [
                                                    to_inspect_citation(annotation)
                                                    for annotation in output[
                                                        "annotations"
                                                    ]
                                                ]
                                                if output.get("annotations", None)
                                                else None
                                            ),
                                        )
                                    )
                            elif is_response_output_refusal(output):
                                content.append(
                                    ContentText(
                                        text=asst_content,
                                        refusal=True,
                                        internal=content_internal,
                                    )
                                )

                elif is_response_function_tool_call(param):
                    function_calls_by_id[param["call_id"]] = param["name"]
                    # Preserve the call's `namespace` for verbatim replay to the
                    # real model. The provider replays from assistant_internal
                    # (keyed by call_id) but only caches calls it generated this
                    # sample; externally-sourced history (e.g. codex --resume on
                    # checkpoint restore) arrives with an empty cache, so the
                    # namespace would otherwise be dropped. Seed the cache here
                    # when missing so the existing warm-path replay carries it.
                    if _seed_function_call_namespace(param):
                        seeded.add(param["call_id"])
                    tool_calls.append(
                        parse_tool_call(
                            id=param["call_id"],
                            function=param["name"],
                            arguments=param["arguments"],
                            tools=tools_info,
                        )
                    )
                elif is_response_custom_tool_call(param):
                    function_calls_by_id[param["call_id"]] = param["name"]
                    tool_call = ToolCall(
                        id=param["call_id"],
                        function=param["name"],
                        arguments={"input": param["input"]},
                        type="custom",
                    )
                    tool_calls.append(tool_call)
                elif is_response_computer_tool_call(param):
                    ensure_id(param)
                    # The API writes a call without `pending_safety_checks`, and
                    # a call replays without `status`. Neither is read here, and
                    # the item is left as it came.
                    computer_call = ResponseComputerToolCall.model_validate(
                        {"pending_safety_checks": [], "status": "completed", **param}
                    )
                    tool_calls.append(
                        tool_call_from_openai_computer_tool_call(computer_call)
                    )
                elif is_response_tool_search_call(param):
                    ensure_id(param, "ts")
                    tool_search_call = ResponseToolSearchCall.model_validate(param)
                    tool_call = tool_call_from_openai_tool_search_call(tool_search_call)
                    # record so the following tool_search_output recovers the name
                    function_calls_by_id[tool_call.id] = TOOL_SEARCH_NAME
                    # seed the provider cache so replay (incl. fresh-process
                    # resume) emits native tool_search items, not function calls
                    if _seed_tool_search_call(tool_call.id, tool_call.arguments):
                        seeded.add(tool_call.id)
                    tool_calls.append(tool_call)

                elif is_response_reasoning_item(param):
                    content.append(reasoning_from_responses_reasoning(param))
                elif is_response_web_search_call(param):
                    ensure_id(param, "ws")
                    # Backwards compat: older SDK data may use "find" instead of
                    # "find_in_page". https://github.com/openai/openai-java/issues/526
                    action = param["action"]
                    if action["type"] == "find":  # type: ignore[comparison-overlap]
                        action["type"] = "find_in_page"
                    web_search = ResponseFunctionWebSearch.model_validate(param)
                    content.append(web_search_to_tool_use(web_search))
                elif is_response_code_interpreter_call(param):
                    ensure_id(param)
                    code_execution = ResponseCodeInterpreterToolCall.model_validate(
                        param
                    )
                    content.append(code_interpreter_to_tool_use(code_execution))
                elif is_response_mcp_list_tools(param):
                    ensure_id(param)
                    mcp_list_tools = McpListTools.model_validate(param)
                    content.append(mcp_list_tools_to_tool_use(mcp_list_tools))
                elif is_response_mcp_call(param):
                    ensure_id(param)
                    mcp_call = McpCall.model_validate(param)
                    content.append(mcp_call_to_tool_use(mcp_call))
                else:
                    raise RuntimeError(
                        f"Unexpected assitant message type: {param['type']}"
                    )

                item_id = param.get("id")
                content_groups.append(
                    (
                        item_id if isinstance(item_id, str) else None,
                        content[content_start:],
                    )
                )

            # some scaffolds (e.g. codex) can present duplicate assistant content
            content = filter_duplicate_assistant_content(content_groups)

            # an id the message repeats keeps no seeded item, as the provider's
            # parse keeps none, so no call replays another's
            for call_id in repeated_call_ids(tool_calls) & seeded:
                assistant_internal().tool_calls.pop(call_id, None)

            messages.append(
                ChatMessageAssistant(
                    content=content,
                    tool_calls=tool_calls,
                    model=model_name,
                )
            )

            pending_assistant_message_params.clear()

    for item in input:
        if is_item_reference(item):
            item = _resolve_item_reference(item, output_items)

        # accumulate assistant message params until we clear the assistant message
        if is_assistant_message_param(item):
            pending_assistant_message_params.append(item)
            continue

        # see if we need to collect a pending assistant message
        collect_pending_assistant_message()

        if is_agent_message(item):
            # Codex Multi-Agent V2 delivers inter-agent messages as input items.
            # Render an author-attributed user message (Codex's own downgrade
            # convention, so the recipient never mistakes another agent's words
            # for the user's) and stash the original item on ContentText.internal
            # so the OpenAI Responses provider can replay it natively --
            # encrypted_content parts are undecryptable here but decryptable
            # by OpenAI server-side. Checked before is_response_input_message
            # (an exact type match vs. a loose keys-based one) so a future
            # Codex adding a "role" key to agent_message items can't silently
            # reroute them into the plain-message branch.
            agent_message = cast(dict[str, Any], item)
            author = str(agent_message.get("author") or "agent")
            agent_message_parts = agent_message.get("content", []) or []
            text_parts = [
                part["text"]
                for part in agent_message_parts
                if isinstance(part, dict)
                and part.get("type") == "input_text"
                and isinstance(part.get("text"), str)
            ]
            if not text_parts:
                if any(
                    isinstance(part, dict) and part.get("type") == "encrypted_content"
                    for part in agent_message_parts
                ):
                    warn_once(
                        logger,
                        "agent_message item carries only encrypted content: it "
                        "replays natively to OpenAI Responses targets, but other "
                        "targets see only a placeholder.",
                    )
                    text_parts = ["[encrypted content: readable only by OpenAI]"]
                else:
                    warn_once(
                        logger,
                        "agent_message item carries no readable content: "
                        "rendering a placeholder.",
                    )
                    text_parts = ["[no readable content]"]
            messages.append(
                ChatMessageUser(
                    content=[
                        ContentText(
                            text=f"Agent message from {author}:\n"
                            + "\n".join(text_parts),
                            internal={"agent_message": agent_message},
                        )
                    ]
                )
            )
        elif read_compactions and is_compaction_item(item):
            messages.append(ChatMessageUser(content=[compaction_from_item(item)]))
        elif is_response_input_message(item):
            # normalize item content
            item_content: list[ResponseInputContentParam] = (
                [ResponseInputTextParam(type="input_text", text=item["content"])]
                if isinstance(item["content"], str)
                else item["content"]
                if isinstance(item["content"], list)
                else cast(
                    list[
                        ResponseInputTextParam
                        | ResponseInputImageParam
                        | ResponseInputFileParam
                    ],
                    [item["content"]],
                )
            )

            # create inspect content
            content = [
                content_from_response_input_content_param(c) for c in item_content
            ]
            if item["role"] == "user":
                messages.append(ChatMessageUser(content=content))
            elif item["role"] == "assistant":
                messages.append(ChatMessageAssistant(content=content))
            else:
                messages.append(ChatMessageSystem(content=content))
        elif is_function_call_output(item):
            call_id = item.get("call_id")
            messages.append(
                ChatMessageTool(
                    tool_call_id=call_id,
                    function=function_calls_by_id.get(call_id) if call_id else None,
                    content=_tool_content_from_openai_tool_output(item["output"]),
                )
            )
        elif is_custom_tool_call_output(item):
            messages.append(
                ChatMessageTool(
                    tool_call_id=item["call_id"],
                    function=function_calls_by_id.get(item["call_id"]),
                    content=_tool_content_from_openai_tool_output(item["output"]),
                )
            )
        elif is_computer_call_output(item):
            messages.append(
                ChatMessageTool(
                    tool_call_id=item["call_id"],
                    function=function_calls_by_id.get(item["call_id"]),
                    content=[ContentImage(image=item["output"]["image_url"])],
                )
            )
        elif is_tool_search_output(item):
            # client-resolved tool discovery result: carry the discovered tools
            # as JSON in the tool message content (replayed natively by the
            # OpenAI Responses provider as a tool_search_output item)
            messages.append(
                ChatMessageTool(
                    tool_call_id=item.get("call_id"),
                    function=TOOL_SEARCH_NAME,
                    content=to_json_str_safe(item.get("tools", [])),
                )
            )
        elif is_additional_tools(item):
            # developer-declared tool availability (e.g. codex CLI declaring
            # its tools via input items for newer OpenAI models, see
            # https://github.com/UKGovernmentBEIS/inspect_ai/issues/4490).
            # These declarations are merged into the generate() call's real
            # tool list by inspect_responses_api_request_impl, so nothing is
            # added to message history. (Rendering them as text is actively
            # harmful: some model backends fail on tool-declaration text and
            # the model cannot call text-declared tools anyway.)
            pass
        else:
            # ImageGenerationCall
            # McpApprovalRequest
            # McpApprovalResponse
            # LocalShellCall
            # LocalShellCallOutput
            # ResponseFileSearchToolCallParam
            raise RuntimeError(
                f"Type {item['type']} is not supported by the agent bridge"
            )

    # final collect of pending assistant message
    collect_pending_assistant_message()

    return messages


def _tool_content_from_openai_tool_output(
    output: str
    | ResponseFunctionCallOutputItemListParam
    | Iterable[OutputOutputContentList],
) -> str | list[Content]:
    if isinstance(output, str):
        return output
    else:
        content: list[Content] = []
        for o in output:
            if o["type"] == "input_text":
                content.append(ContentText(text=o["text"]))
            elif o["type"] == "input_image" and "image_url" in o:
                content.append(
                    ContentImage(
                        image=o.get("image_url", "") or "",
                        detail=o.get("detail", "auto") or "auto",
                    )
                )

        return content


def filter_duplicate_assistant_content(
    input: list[tuple[str | None, list[Content]]],
) -> list[Content]:
    """Remove copied input items while preserving distinct output items.

    Output item IDs distinguish repeated text runs separated by reasoning or
    tool use. Remove copies of the complete sequence before comparing individual
    items so that copies with only some IDs retain their original content order.
    """
    if all(group for _, group in input) and any(
        c.type == "text" and c.internal for _, group in input for c in group
    ):
        group_keys = [
            (item_id, tuple(json.dumps(jsonable_python(c)) for c in group))
            for item_id, group in input
        ]
        for size in range(1, len(input) // 2 + 1):
            if len(input) % size == 0 and group_keys == group_keys[:size] * (
                len(input) // size
            ):
                input = input[:size]
                break

    filtered_groups: list[list[Content]] = []
    seen_groups: set[tuple[str, ...]] = set()
    for item_id, group in reversed(input):
        if item_id is not None:
            key = (item_id or "", *(json.dumps(jsonable_python(c)) for c in group))
            if key in seen_groups:
                continue
            seen_groups.add(key)
        filtered_groups.append(group)
    return [c for group in reversed(filtered_groups) for c in group]


output_item_adapter = TypeAdapter(list[ResponseOutputItem])

mcp_tool_adapter = TypeAdapter(list[McpListToolsTool])


def responses_output_items_from_assistant_message(
    message: ChatMessageAssistant,
    tool_namespaces: dict[str, str] | None = None,
) -> list[ResponseOutputItem]:
    output: list[ResponseOutputItem] = []
    # normalize message content to list
    message_content = (
        [ContentText(text=message.content)]
        if isinstance(message.content, str)
        else message.content
    )
    pending_text_message: ResponseOutputMessage | None = None
    for content in message_content:
        if not isinstance(content, ContentText):
            pending_text_message = None
        if isinstance(content, ContentText):
            # check for content.internal
            if content.internal:
                internal: str = f"\n{content_internal_tag(content.internal)}\n"
            else:
                internal = ""

            # apply internal to content
            content_text = f"{content.text}{internal}"

            output_content = (
                ResponseOutputRefusal(type="refusal", refusal=content_text)
                if content.refusal
                else ResponseOutputText(
                    type="output_text",
                    text=content_text,
                    annotations=[],
                    logprobs=[],
                )
            )
            if pending_text_message is None:
                pending_text_message = ResponseOutputMessage(
                    type="message",
                    id=uuid(),
                    role="assistant",
                    content=[],
                    status="completed",
                )
                output.append(pending_text_message)
            pending_text_message.content.append(output_content)
        elif isinstance(content, ContentReasoning):
            # Serialize reasoning as <think> tag with full attributes (signature, redacted, summary)
            # so it travels through the scaffold as opaque text and can be restored on the way back
            think_tag = reasoning_to_think_tag(content)
            output.append(
                ResponseOutputMessage(
                    type="message",
                    id=uuid(),
                    role="assistant",
                    content=[
                        ResponseOutputText(
                            type="output_text",
                            text=think_tag,
                            annotations=[],
                            logprobs=[],
                        )
                    ],
                    status="completed",
                )
            )

        elif isinstance(content, ContentToolUse):
            if content.tool_type == "web_search":
                output.append(
                    ResponseFunctionWebSearch(
                        type="web_search_call",
                        id=content.id or uuid(),
                        action=cast(
                            WebSearchAction,
                            parse_web_search_action(content.arguments),
                        ),
                        status="failed" if content.error else "completed",
                    )
                )
            elif content.tool_type == "code_execution":
                code_interpreter_param = tool_use_to_code_interpreter_param(content)
                code_interpreter_param["id"] = code_interpreter_param["id"] or uuid()
                output.append(
                    ResponseCodeInterpreterToolCall.model_validate(
                        code_interpreter_param
                    )
                )

            elif content.name == "mcp_list_tools":
                # currently this is only ever done by OpenAI Responses so
                # it is safe to read in a validated way (unlike web search)
                mcp_list_tools = tool_use_to_mcp_list_tools_param(content)
                output.append(McpListTools.model_validate(mcp_list_tools))
            else:
                mcp_call = tool_use_to_mcp_call_param(content)
                output.append(McpCall.model_validate(mcp_call))

    for tool_call in message.tool_calls or []:
        if tool_call.function == "computer":
            output.append(
                ResponseComputerToolCall(
                    id=uuid(),
                    type="computer_call",
                    actions=tool_call_arguments_to_actions(tool_call.arguments),
                    call_id=tool_call.id,
                    pending_safety_checks=[],
                    status="completed",
                )
            )
        elif tool_call.function == TOOL_SEARCH_NAME:
            # client-resolved tool discovery: hand the call back to the scaffold
            output.append(
                ResponseToolSearchCall(
                    type="tool_search_call",
                    id=uuid(),
                    call_id=tool_call.id,
                    arguments=tool_call.arguments,
                    execution="client",
                    status="completed",
                )
            )
        elif tool_call.type == "custom":
            output.append(
                ResponseCustomToolCall(
                    # See note on `id` for function_call below: Responses output
                    # items need a non-null item id for streaming clients.
                    id=uuid(),
                    type="custom_tool_call",
                    call_id=tool_call.id,
                    name=tool_call.function,
                    input=next(iter(tool_call.arguments.values())),
                    namespace=(tool_namespaces or {}).get(tool_call.function),
                )
            )
        else:
            namespace = (tool_namespaces or {}).get(tool_call.function)
            output.append(
                ResponseFunctionToolCall(
                    # A Responses output item must carry a non-null `id` (the
                    # item id, distinct from `call_id`). Streaming clients such
                    # as opencode's AI SDK key the emitted tool call on this
                    # item id; when it is null the tool call is never registered
                    # and the turn ends with `finish_reason=stop`, so the agent
                    # stalls after one model call. Match the id convention used
                    # by the other tool-call item types above.
                    id=uuid(),
                    type="function_call",
                    call_id=tool_call.id,
                    name=tool_call.function,
                    arguments=json.dumps(tool_call.arguments),
                    namespace=namespace,
                )
            )

    return output
