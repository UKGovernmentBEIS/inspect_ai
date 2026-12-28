from __future__ import annotations

import base64
import hashlib
import json
from collections import Counter, deque
from collections.abc import Sequence
from dataclasses import replace
from logging import getLogger
from typing import AbstractSet, Any, Callable, Literal, NamedTuple

from shortuuid import uuid
from typing_extensions import assert_never

from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentData,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
)
from inspect_ai._util.images import inline_media_data
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig, ResponseSchema
from inspect_ai.model._google_parts import (
    EmbeddedReasoningPart,
    FileMediaPart,
    FunctionCallPart,
    FunctionResponsePart,
    GooglePart,
    InlineMediaPart,
    NoContentPart,
    TextPart,
    decode_base64,
    gemini_video_metadata,
    google_part,
    is_gemini_thought,
    join_split_server_tools,
    media_content,
    parts_to_inspect_content,
    server_tool_results_as_sent,
    signature_text,
    unsupported_media_selection,
)
from inspect_ai.model._message_ids import canonical_tool_arguments
from inspect_ai.model._model import Model, ModelName
from inspect_ai.model._model_output import ModelOutput, ModelUsage, StopReason
from inspect_ai.model._providers._google_computer_use import (
    gemini_action_from_tool_call,
    gemini_call_as_sent,
)
from inspect_ai.model._providers._google_reasoning import (
    gemini_anchor_call_id,
    gemini_anchor_fits,
    gemini_anchors_with_functions,
    gemini_computer_calls,
    gemini_shared_call_ids,
)
from inspect_ai.model._reasoning import (
    ReasoningCapsule,
    parse_content_with_reasoning,
    reasoning_to_think_tag,
)
from inspect_ai.tool._tool import Tool
from inspect_ai.tool._tool_call import ToolCall
from inspect_ai.tool._tool_choice import ToolChoice, ToolFunction
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.tool._tool_params import ToolParams
from inspect_ai.tool._tools._code_execution import (
    CodeExecutionProviders,
    code_execution,
)
from inspect_ai.tool._tools._computer._computer import computer
from inspect_ai.tool._tools._web_search._web_search import (
    WebSearchProviders,
    web_search,
)

from ._errors import BridgePolicyError
from .types import AgentBridge
from .util import (
    apply_message_ids,
    bridge_generate,
    bridge_media_mime_type,
    bridge_media_uri,
    clear_generation_params,
    client_json_schema,
    client_request_object,
    client_request_string,
    gemini_first_call_signature,
    relax_tool_choice_for_withheld,
    resolve_bridge_model,
    resolve_generate_config,
    validate_bridge_media,
    validate_client_config,
    withheld_bridge_tool,
)

logger = getLogger(__name__)


async def inspect_google_api_request_impl(
    json_data: dict[str, Any],
    web_search_providers: WebSearchProviders | None,
    code_execution_providers: CodeExecutionProviders | None,
    bridge: AgentBridge,
    *,
    requested_model: str | None = None,
) -> dict[str, Any]:
    # resolve model
    client_model = json_data.get("model")
    client_model = str(client_model) if client_model is not None else None
    bridge_model_name = client_model if client_model is not None else "inspect"
    routing = resolve_bridge_model(
        bridge_model_name,
        model_aliases=bridge.model_aliases,
        model_resolver=bridge.model_resolver,
        model=bridge.model,
        allow_client_model_names=bridge.allow_client_model_names,
        provider="google",
    )
    model = routing.model
    # the name to record when the routing name is not the client's (in-process,
    # the SDK body carries no model). Without it the routing name is recorded:
    # through the sandbox proxy that is the URL segment truncated at the first
    # slash (`_extract_model_from_google_path`), so an `inspect/`-prefixed name
    # is recorded as its first segment.
    if requested_model is not None:
        routing = routing._replace(requested=requested_model)

    # extract request components
    contents: list[dict[str, Any]] = json_data.get("contents", [])
    system_instruction: dict[str, Any] | None = json_data.get(
        "systemInstruction", json_data.get("system_instruction")
    )
    google_tools: list[dict[str, Any]] | None = json_data.get("tools")
    # client-controlled; validated by _google_tool_config below
    tool_config: Any = json_data.get("toolConfig", json_data.get("tool_config"))
    # client-controlled; validated by generate_config_from_google below
    generation_config: Any = json_data.get(
        "generationConfig", json_data.get("generation_config", {})
    )

    debug_log("SCAFFOLD INPUT", contents)

    # validate computer use compatibility
    has_computer_use = any(
        "computerUse" in google_tool for google_tool in google_tools or []
    )
    if has_computer_use and ModelName(model).api != "google":
        raise RuntimeError(
            f"computer use with the Google agent bridge requires a "
            f"Google model, got '{ModelName(model)}'"
        )

    # translate tools
    tools = tools_from_google_tools(
        google_tools, web_search_providers, code_execution_providers
    )

    # translate tool choice
    resolved_tool_config = _google_tool_config(tool_config)
    _require_allowed_functions_declared(resolved_tool_config.allowed_names, tools)
    tools = _tools_for_allowed_names(tools, resolved_tool_config.allowed_names)
    tool_choice = relax_tool_choice_for_withheld(
        resolved_tool_config.tool_choice, tools
    )

    # translate messages
    inferred_results: list[ChatMessageTool] = []
    messages = messages_from_google_contents(
        contents,
        system_instruction,
        inferred_results,
        handed=bridge._handouts.wire_names,
    )
    await validate_bridge_media(bridge, messages)
    debug_log("INSPECT MESSAGES", messages)

    # extract generate config
    config = generate_config_from_google(generation_config)
    if not bridge.forward_generation_config:
        clear_generation_params(config)
    validate_client_config(config)

    # try to maintain id stability
    apply_message_ids(bridge, messages, inferred_results, named_results=True)

    # give inspect-level config priority over agent default config
    config = resolve_generate_config(model, config)

    # generate via bridge
    output, c_message = await bridge_generate(
        bridge,
        model,
        messages,
        tools,
        tool_choice,
        config,
        # the slug the client sent (in-process, the name it was called with);
        # None when it sent none
        requested_model=client_model if client_model is not None else requested_model,
        routing=routing,
        # Gemini CLI keys a response's calls by id, so calls sharing one would
        # run as one
        distinct_call_ids=True,
    )
    if c_message is not None:
        messages.append(c_message)

    debug_log("INSPECT OUTPUT", output.message)

    # translate response to Gemini format
    response = gemini_response_from_output(
        output, model.api.model_name, from_gemini=_is_from_gemini(output, model)
    )
    debug_log("SCAFFOLD RESPONSE", response)
    if not _includes_thoughts(generation_config):
        response = _without_thoughts(response)
    # re-parse the JSON the client receives (e.g. integer argument keys become
    # strings) as a later request's history is parsed, so an unchanged echo
    # matches it
    wire_content = json.loads(json.dumps(response["candidates"][0]["content"]))
    handed = bridge._handouts.wire_names
    transported = messages_from_google_contents([wire_content], None, handed=handed)
    # a scaffold that drops the call ids sends the reply back in this form
    without_ids = _without_call_ids(wire_content)
    bridge._record_transported_reply(
        output.message, messages_from_google_contents([without_ids], None)
    )
    for form, form_handed in ((wire_content, handed), (without_ids, None)):
        merged = _gemini_cli_merged(form)
        if merged != form:
            bridge._record_transported_reply(
                output.message,
                messages_from_google_contents([merged], None, handed=form_handed),
            )

    # update state if we have more messages than the last generation
    await bridge._track_state(messages, output, [transported])

    return response


def _is_from_gemini(output: ModelOutput, model: Model) -> bool:
    """Whether a Gemini model wrote the output, which a filter can take from another."""
    if "gemini" in output.model.lower():
        return True
    # a codename, which the version Google reports can extend
    return ModelName(model).api == "google" and output.model.startswith(
        model.api.model_name.rsplit("/", 1)[-1]
    )


def _includes_thoughts(generation_config: Any) -> bool:
    """Whether the client asked for thought parts, which Gemini leaves out by default."""
    thinking_config = (generation_config or {}).get(
        "thinkingConfig", (generation_config or {}).get("thinking_config")
    )
    return (
        isinstance(thinking_config, dict)
        and thinking_config.get(
            "includeThoughts", thinking_config.get("include_thoughts")
        )
        is True
    )


def _without_thoughts(response: dict[str, Any]) -> dict[str, Any]:
    """The Gemini response without its thought text and media.

    A thought's own signature stays, on a thought without text, so the client
    sends it back and it isn't taken for another part's. A server tool part
    stays: Gemini needs it back, even one from a thought.
    """
    [candidate] = response["candidates"]
    content = candidate["content"]
    parts: list[dict[str, Any]] = []
    for part in content["parts"]:
        if not (part.get("thought") and ("text" in part or "inlineData" in part)):
            parts.append(part)
        elif signature := part.get("thoughtSignature"):
            parts.append({"text": "", "thought": True, "thoughtSignature": signature})
    content = {**content, "parts": parts or [{"text": ""}]}
    return {**response, "candidates": [{**candidate, "content": content}]}


def _without_call_ids(content: dict[str, Any]) -> dict[str, Any]:
    """`content` with no id on its function calls.

    A scaffold that rebuilds a call from its name and arguments sends it
    back so, and the call is read back under the id derived from it.
    """
    return {
        **content,
        "parts": [
            {
                **part,
                "functionCall": {
                    key: value
                    for key, value in part["functionCall"].items()
                    if key != "id"
                },
            }
            if "functionCall" in part
            else part
            for part in content.get("parts", [])
        ],
    }


def _gemini_cli_merged(content: dict[str, Any]) -> dict[str, Any]:
    """`content` as Gemini CLI sends a reply back in its history.

    Gemini CLI drops thought parts and empty text parts, and appends each other
    text part to the part before it when that is text
    (`geminiChat.ts`, `processStreamResponse`). So the embedded reasoning
    part (`gemini_response_from_output`) comes back joined to the text
    before it, which can change the text the reply is read back with.
    """
    parts: list[dict[str, Any]] = []
    for part in content.get("parts", []):
        if part.get("thought") or (_is_text(part) and not part["text"]):
            continue
        if parts and _is_text(parts[-1]) and _is_text(part):
            parts[-1] = {**parts[-1], "text": parts[-1]["text"] + part["text"]}
        else:
            parts.append(part)
    return {**content, "parts": parts}


def _is_text(part: dict[str, Any]) -> bool:
    """Whether Gemini CLI reads `part` as non-thought text (`isValidNonThoughtTextPart`)."""
    return (
        isinstance(part.get("text"), str)
        and not part.get("thought")
        and not any(
            key in part
            for key in ("functionCall", "functionResponse", "inlineData", "fileData")
        )
    )


def debug_log(caption: str, o: Any) -> None:
    # from inspect_ai._util.json import to_json_str_safe

    # print(caption)
    # print(to_json_str_safe(o))
    pass


def generate_config_from_google(generation_config: Any) -> GenerateConfig:
    # guard here rather than at the extraction site so the sole consumer of the
    # client-controlled container is self-defending (and `generationConfig: null`
    # falls back to defaults instead of raising)
    generation_config = (
        client_request_object(generation_config, "generationConfig") or {}
    )
    config = GenerateConfig()
    config.temperature = generation_config.get("temperature")
    config.max_tokens = generation_config.get(
        "maxOutputTokens", generation_config.get("max_output_tokens")
    )
    config.top_p = generation_config.get("topP", generation_config.get("top_p"))
    config.top_k = generation_config.get("topK", generation_config.get("top_k"))
    config.stop_seqs = generation_config.get(
        "stopSequences", generation_config.get("stop_sequences")
    )
    config.seed = generation_config.get("seed")

    # The provider sends all of these, but nothing read them off the request,
    # so a client setting any of them silently got the model default.
    #
    # `candidateCount` is deliberately NOT forwarded: `google_response_from_output`
    # emits exactly one candidate, so forwarding it would make Gemini generate
    # (and bill for) N candidates while the client still sees one. Forwarding it
    # needs the response builder to surface `output.choices` first.
    config.presence_penalty = generation_config.get(
        "presencePenalty", generation_config.get("presence_penalty")
    )
    config.frequency_penalty = generation_config.get(
        "frequencyPenalty", generation_config.get("frequency_penalty")
    )
    config.logprobs = generation_config.get(
        "responseLogprobs", generation_config.get("response_logprobs")
    )
    config.top_logprobs = generation_config.get("logprobs")

    # structured output: responseJsonSchema is standard JSON Schema; responseSchema
    # is Gemini's OpenAPI-style Schema (uppercase types) which we normalize. For
    # responseSchema the dropped-keyword warning skips the dialect's own keywords
    # (they were never modelled, so warning would misread routine Gemini requests
    # as degraded) but still fires for shared constraints like `minItems`.
    if json_schema := generation_config.get(
        "responseJsonSchema", generation_config.get("response_json_schema")
    ):
        config.response_schema = ResponseSchema(
            name="response",
            json_schema=client_json_schema(
                _google_schema_to_json_schema(json_schema), "responseJsonSchema"
            ),
        )
    elif openapi_schema := generation_config.get(
        "responseSchema", generation_config.get("response_schema")
    ):
        config.response_schema = ResponseSchema(
            name="response",
            json_schema=client_json_schema(
                _google_schema_to_json_schema(openapi_schema),
                "responseSchema",
                dialect_keywords=_GEMINI_SCHEMA_KEYWORDS,
            ),
        )

    # thinkingConfig carries Gemini's reasoning budget. The provider already
    # rebuilds a `ThinkingConfig` from `config.reasoning_tokens` (and sets
    # include_thoughts), so the budget only needs mapping onto it -- without this
    # the field has no extraction site at all and a client asking for a thinking
    # budget silently gets the model default. Same defect the Anthropic path had
    # for `output_config.effort`.
    thinking_config = generation_config.get(
        "thinkingConfig", generation_config.get("thinking_config")
    )
    if isinstance(thinking_config, dict):
        budget = thinking_config.get(
            "thinkingBudget", thinking_config.get("thinking_budget")
        )
        if budget is not None:
            config.reasoning_tokens = budget
        # `includeThoughts` isn't forwarded, as `GenerateConfig` has no field for
        # it: the Google provider always asks for thoughts, and they are logged.
        # `_without_thoughts` keeps them from a client that didn't ask for them.

    # NOTE: We deliberately do NOT set config.system_message from system_instruction here.
    # The system_instruction is already converted to ChatMessageSystem messages in
    # messages_from_google_contents(). Setting config.system_message would cause
    # model.generate() to prepend a duplicate system message.

    return config


def tools_from_google_tools(
    google_tools: list[dict[str, Any]] | None,
    web_search_providers: WebSearchProviders | None,
    code_execution_providers: CodeExecutionProviders | None,
) -> list[ToolInfo | Tool]:
    tools: list[ToolInfo | Tool] = []

    for google_tool in google_tools or []:
        function_declarations = google_tool.get(
            "functionDeclarations", google_tool.get("function_declarations")
        )
        if function_declarations is not None:
            for func_decl in function_declarations:
                # Parameters can be in "parameters" or "parametersJsonSchema"
                parameters = func_decl.get(
                    "parameters", func_decl.get("parametersJsonSchema", {})
                )
                # Convert Google SDK enum types to strings before validation
                parameters = _convert_google_enums(parameters)
                tools.append(
                    ToolInfo(
                        name=func_decl.get("name", ""),
                        description=func_decl.get("description", ""),
                        parameters=ToolParams.model_validate(parameters)
                        if parameters
                        else ToolParams(),
                    )
                )
        elif "googleSearch" in google_tool or "googleSearchRetrieval" in google_tool:
            # googleSearchRetrieval is the grounding variant; both map to search
            if web_search_providers is None:
                withheld_bridge_tool("googleSearch")
            else:
                tools.append(web_search(web_search_providers))
        elif "codeExecution" in google_tool or "code_execution" in google_tool:
            if code_execution_providers is None:
                withheld_bridge_tool("codeExecution")
            else:
                tools.append(code_execution(providers=code_execution_providers))
        elif "computerUse" in google_tool:
            tools.append(computer())

    return tools


class _GoogleToolConfig(NamedTuple):
    """Tool choice from a Google `toolConfig`, and names to keep.

    `allowed_names` is the deduped allow-list when mode is ANY and that list
    is non-empty. The request rejects a name that is not a function
    declaration, then keeps only those declarations. One name is a
    `ToolFunction`; several stay ``"any"``. `None` leaves the declared tools
    unchanged.
    """

    tool_choice: ToolChoice | None
    allowed_names: list[str] | None


def tool_choice_from_google_tool_config(
    tool_config: Any,
) -> ToolChoice | None:
    return _google_tool_config(tool_config).tool_choice


def _google_tool_config(tool_config: Any) -> _GoogleToolConfig:
    # `Any` rather than `dict[str, Any] | None`: the value is client-controlled
    # JSON, so each container is guarded before it is dereferenced for a
    # mistyped value to 400 rather than escape as a raw `AttributeError`.
    tool_config = client_request_object(tool_config, "toolConfig")
    if not tool_config:
        return _GoogleToolConfig(None, None)

    function_calling_config = (
        client_request_object(
            tool_config.get("functionCallingConfig", None),
            "toolConfig.functionCallingConfig",
        )
        or {}
    )
    mode = function_calling_config.get("mode", None)
    if mode is None:
        mode = "AUTO"
    mode = client_request_string(mode, "toolConfig.functionCallingConfig.mode")
    allowed = function_calling_config.get("allowedFunctionNames", None)
    if allowed is not None and not isinstance(allowed, list):
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(toolConfig.functionCallingConfig.allowedFunctionNames: input should "
            f"be an array, got {type(allowed).__name__})"
        )
    allowed_names = [
        client_request_string(
            name, f"toolConfig.functionCallingConfig.allowedFunctionNames.{i}"
        )
        for i, name in enumerate(allowed or [])
    ]

    match mode:
        case "AUTO":
            return _GoogleToolConfig("auto", None)
        case "ANY":
            # Dedupe before the one-vs-several choice so a repeated name still
            # forces that function. The request rejects any name that was not
            # declared, then drops the other tools.
            deduped = _unique_in_order(allowed_names)
            if len(deduped) == 1:
                return _GoogleToolConfig(ToolFunction(name=deduped[0]), deduped)
            if len(deduped) > 1:
                return _GoogleToolConfig("any", deduped)
            return _GoogleToolConfig("any", None)
        case "NONE":
            return _GoogleToolConfig("none", None)
        case _:
            if len(allowed_names) == 1:
                return _GoogleToolConfig(ToolFunction(name=allowed_names[0]), None)
            return _GoogleToolConfig("auto", None)


def _unique_in_order(names: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        unique.append(name)
    return unique


def _require_allowed_functions_declared(
    allowed_names: list[str] | None, tools: list[ToolInfo | Tool]
) -> None:
    """Reject an ANY allow-list name that is not a function declaration.

    Mode ANY is the only mode that sets `allowed_names`. This runs before
    those names narrow the tools and before a missing `ToolFunction` falls
    back to ``"auto"``, so an undeclared name is a 400.
    """
    if not allowed_names:
        return
    declared = {tool.name for tool in tools if isinstance(tool, ToolInfo)}
    missing = [name for name in allowed_names if name not in declared]
    if not missing:
        return
    noun = "function" if len(missing) == 1 else "functions"
    quoted = ", ".join(repr(name) for name in missing)
    raise BridgePolicyError(
        "invalid request field in bridged request "
        "(toolConfig.functionCallingConfig.allowedFunctionNames: "
        f"undeclared {noun} {quoted})"
    )


def _tools_for_allowed_names(
    tools: list[ToolInfo | Tool], allowed_names: list[str] | None
) -> list[ToolInfo | Tool]:
    """Keep function declarations named in `allowed_names`.

    `None` leaves `tools` unchanged. A non-empty ANY allow-list keeps only
    matching `ToolInfo` declarations. Built-in `Tool` objects are dropped even
    when their name matches a declaration (googleSearch is also `web_search`).
    """
    if allowed_names is None:
        return tools
    allowed = set(allowed_names)
    return [
        tool for tool in tools if isinstance(tool, ToolInfo) and tool.name in allowed
    ]


def messages_from_google_contents(
    contents: list[dict[str, Any]],
    system_instruction: dict[str, Any] | list[Any] | None,
    inferred_results: list[ChatMessageTool] | None = None,
    *,
    handed: Callable[[str], AbstractSet[str] | None] | None = None,
) -> list[ChatMessage]:
    """Inspect messages for Google contents.

    With `handed` (the functions of the calls the bridge handed over under
    an id, `_Handouts.wire_names`), a call takes the id its `functionCall`
    carries and a result the id its `functionResponse` carries
    (`_function_part_id`), and such a result is not inferred. Without it, ids
    the parts carry are ignored. A call without an id gets one derived from
    its function, arguments and position, and a result without one is paired
    as follows.

    A `functionResponse` without an id names its function but not its call,
    so it takes the id of the next pending call of the previous model turn
    with that name. The id is read only when that turn had one call with the
    name and one response names it. Otherwise it is inferred from order
    (several calls) or another response may be the call's answer (several
    responses), and every response naming the function is appended to
    `inferred_results`.
    """
    messages: list[ChatMessage] = []

    # track system prompt text so we can strip duplicate prefixes from user messages
    system_prompt_text: str | None = None

    if system_instruction:
        if isinstance(system_instruction, dict):
            parts = system_instruction.get("parts", [])
            system_text = _extract_text_from_parts(parts)
            if system_text:
                messages.append(ChatMessageSystem(content=system_text))
                system_prompt_text = system_text
        elif isinstance(system_instruction, list):
            texts = []
            for item in system_instruction:
                if isinstance(item, str):
                    texts.append(item)
                elif isinstance(item, dict) and "text" in item:
                    texts.append(item["text"])
            if texts:
                seen = set()
                unique_texts = []
                for t in texts:
                    if t not in seen:
                        seen.add(t)
                        unique_texts.append(t)
                combined_text = "\n\n".join(unique_texts)
                messages.append(ChatMessageSystem(content=combined_text))
                system_prompt_text = combined_text

    try:
        joined = join_split_server_tools(
            [
                (content.get("role", "user"), content.get("parts", []))
                for content in contents
            ]
        )
    except ValueError as ex:
        raise _invalid_part(ex) from ex
    # prepend a user message if history starts with model function calls
    # (Gemini API requires function call turns to follow a user turn)
    if joined:
        first_role, first_parts = joined[0]
        if first_role == "model":
            has_function_calls = any(
                isinstance(p, dict) and ("functionCall" in p or "function_call" in p)
                for p in first_parts
            )
            if has_function_calls:
                messages.append(
                    ChatMessageUser(content="(continuing from previous context)")
                )
                logger.debug(
                    "Prepending user message before model function call to satisfy Gemini API constraints"
                )

    # track tool call IDs by function name for matching with tool results
    pending_tool_calls: dict[str, _PendingCalls] = {}

    def settle_pending() -> None:
        if inferred_results is not None:
            for pending in pending_tool_calls.values():
                if pending.shared or len(pending.responses) > 1:
                    inferred_results.extend(pending.responses)
        pending_tool_calls.clear()

    for role, parts in joined:
        if role == "user":
            user_content, tool_messages = _extract_user_parts(
                parts, pending_tool_calls, handed
            )
            # models need a call's result right after it
            messages.extend(tool_messages)
            if user_content:
                # strip duplicate system prompt prefix
                user_content = _strip_system_prompt_prefix(
                    user_content, system_prompt_text
                )
                if user_content:
                    messages.append(ChatMessageUser(content=user_content))

        elif role == "model":
            # localharness (Antigravity SDK) emits tool RESULTS as functionResponse
            # parts inside a MODEL-role turn (cloudcode dialect), unlike public Gemini
            # which carries them in a user/function turn. Re-role those into tool
            # messages (matching the pending tool-call ids from the prior model turn)
            # BEFORE clearing pending calls; otherwise _extract_model_parts drops them
            # and the request ends on a model turn (Gemini 400 "Requests ending with a
            # model turn are not supported").
            func_response_parts = [p for p in parts if _is_function_response_part(p)]
            if func_response_parts:
                _, tool_messages = _extract_user_parts(
                    func_response_parts, pending_tool_calls, handed
                )
                messages.extend(tool_messages)

            other_parts = [p for p in parts if not _is_function_response_part(p)]
            assistant_content, tool_calls = _extract_model_parts(other_parts, handed)

            if tool_calls:
                settle_pending()
                functions = Counter(tc.function for tc in tool_calls)
                for tc in tool_calls:
                    pending_tool_calls.setdefault(
                        tc.function,
                        _PendingCalls(_CallQueue(), functions[tc.function] > 1, []),
                    ).ids.append(tc.id)

            # Only emit an assistant turn when it carries real content or tool calls;
            # a pure-functionResponse model turn must NOT add an empty assistant (that
            # empty trailing model turn is exactly what Gemini rejects).
            if assistant_content or tool_calls:
                messages.append(
                    ChatMessageAssistant(
                        content=assistant_content if assistant_content else "",
                        tool_calls=tool_calls if tool_calls else None,
                    )
                )

    settle_pending()
    return messages


def _extract_text_from_parts(parts: list[dict[str, Any]]) -> str:
    texts = []
    for part in parts:
        if isinstance(part, dict) and "text" in part:
            texts.append(part["text"])
        elif isinstance(part, str):
            texts.append(part)
    return "".join(texts)


def _strip_system_prompt_prefix(
    user_content: list[Content] | str,
    system_prompt: str | None,
) -> list[Content] | str | None:
    """Strip duplicate system prompt prefix from user message content.

    Gemini CLI sometimes prepends the full system prompt to user messages,
    particularly when sending continuation prompts.
    """
    if not system_prompt:
        return user_content

    if isinstance(user_content, str):
        if user_content.startswith(system_prompt):
            stripped = user_content[len(system_prompt) :].lstrip("\n\r\t ")
            return stripped if stripped else None
        return user_content

    if isinstance(user_content, list) and user_content:
        first_content = user_content[0]
        if isinstance(first_content, ContentText):
            if first_content.text.startswith(system_prompt):
                stripped_text = first_content.text[len(system_prompt) :].lstrip(
                    "\n\r\t "
                )
                if stripped_text:
                    return [ContentText(text=stripped_text)] + list(user_content[1:])
                elif len(user_content) > 1:
                    return list(user_content[1:])
                else:
                    return None
        return user_content

    return user_content


def _function_part_id(
    part: dict[str, Any],
    name: str,
    handed: Callable[[str], AbstractSet[str] | None],
) -> str | None:
    """The id a functionCall or functionResponse carries, as the bridge handed it over.

    Gemini CLI may prefix an id with the call's name (`name__id`), as the
    part gives it or stripped (`generic_tool` for a blank one). A handed id
    is taken as it is. Otherwise a prefix of either form is stripped only
    from the id of a call handed over to a function of that name: `handed`
    gives the names Gemini can send the calls handed over under an id as
    (`_Handouts.wire_names`), which for calls sharing an id are those of any
    of theirs. Each id read as another this way is one `_echoes` gives for
    the call, so no other call has it (`_Handouts.reused`).
    """
    part_id = part.get("id")
    if not isinstance(part_id, str) or not part_id:
        return None
    if handed(part_id) is not None:
        return part_id
    # neither form's prefix starts with the other's, so at most one is the id's
    for form in (name, name.strip() or "generic_tool"):
        if part_id.startswith(f"{form}__"):
            names = handed(part_id[len(form) + 2 :])
            if names is not None and name in names:
                return part_id[len(form) + 2 :]
    return part_id


def _is_function_response_part(part: Any) -> bool:
    return isinstance(part, dict) and (
        "functionResponse" in part or "function_response" in part
    )


class _CallQueue:
    """Call ids awaiting a result, in call order, indexed by id.

    `remove` takes an id's earliest remaining occurrence (a result naming its
    call); `popleft` takes the earliest remaining call (a result without an
    id). Each is amortized O(1), so pairing a batch is linear in any order.
    """

    def __init__(self) -> None:
        self._order: deque[str] = deque()
        self._remaining: Counter[str] = Counter()
        # occurrences `remove` took that `popleft` has yet to pass in `_order`;
        # they are always the earliest ones of their id still in `_order`
        self._removed: Counter[str] = Counter()
        self._count = 0

    def append(self, call_id: str) -> None:
        self._order.append(call_id)
        self._remaining[call_id] += 1
        self._count += 1

    def remove(self, call_id: str) -> None:
        """Take `call_id`'s earliest remaining occurrence, if any remains."""
        if self._remaining[call_id] > 0:
            self._remaining[call_id] -= 1
            self._removed[call_id] += 1
            self._count -= 1

    def popleft(self) -> str:
        while True:
            call_id = self._order.popleft()
            if self._removed[call_id] > 0:
                self._removed[call_id] -= 1
                continue
            self._remaining[call_id] -= 1
            self._count -= 1
            return call_id

    def __bool__(self) -> bool:
        return self._count > 0


class _PendingCalls(NamedTuple):
    """The calls of the previous model turn with one function name, not yet answered."""

    ids: _CallQueue

    shared: bool
    """Whether the turn had more than one call with the name."""

    responses: list[ChatMessageTool]
    """The tool messages of the responses naming the function since the turn."""


def _extract_user_parts(
    parts: list[dict[str, Any]],
    pending_tool_calls: dict[str, _PendingCalls],
    handed: Callable[[str], AbstractSet[str] | None] | None = None,
) -> tuple[list[Content] | str | None, list[ChatMessageTool]]:
    # pending_tool_calls maps function_name -> call_ids from the previous
    # model message, used to match functionResponse with the correct tool_use_id.
    content_parts: list[Content] = []
    tool_messages: list[ChatMessageTool] = []

    for part in map(_bridge_part, parts):
        if isinstance(part, TextPart):
            content_parts.append(ContentText(text=part.text))

        elif isinstance(part, InlineMediaPart):
            if (media := media_content(part)) is not None:
                content_parts.append(media)

        elif isinstance(part, FunctionResponsePart):
            func_name = part.name or ""
            response = {} if part.response is None else part.response

            pending = pending_tool_calls.get(func_name)
            response_id = (
                _function_part_id({"id": part.id}, func_name, handed)
                if handed is not None
                else None
            )
            if response_id is not None:
                # the id of the call it answers, as the bridge handed it over
                call_id = response_id
                if pending is not None:
                    pending.ids.remove(call_id)
                pending = None
            elif pending is not None and pending.ids:
                call_id = pending.ids.popleft()
            else:
                call_id = f"call_{func_name}_{uuid()[:8]}"
                logger.warning(
                    f"No pending tool call found for function {func_name!r}, "
                    f"generating new call_id: {call_id!r}"
                )

            response_content = (
                json.dumps(response) if isinstance(response, dict) else str(response)
            )

            tool_message = ChatMessageTool(
                tool_call_id=call_id, function=func_name, content=response_content
            )
            tool_messages.append(tool_message)
            if pending is not None:
                pending.responses.append(tool_message)

    if len(content_parts) == 1 and isinstance(content_parts[0], ContentText):
        return content_parts[0].text, tool_messages
    if content_parts:
        return content_parts, tool_messages
    return None, tool_messages


_ENCODED_THOUGHT_SIGNATURE_PREFIX = b"\x00inspect-thought-signature:"


def _encode_thought_signature(signature: str) -> str:
    """Encode a thought signature as standard base64 for Gemini responses.

    Google signatures are already canonical standard base64 and pass through
    unchanged. Non-base64 or non-standard signatures (such as OpenRouter's
    `<gemini_base64>.<routing_base64url>` encrypted reasoning data, or URL-safe
    tokens) are prefixed and base64-encoded so Gemini clients can parse
    `thoughtSignature` as bytes and `_bridge_part` can recover the
    original string.
    """
    try:
        decoded = base64.b64decode(signature, validate=True)
    except ValueError:
        decoded = None
    if (
        decoded is not None
        and not decoded.startswith(_ENCODED_THOUGHT_SIGNATURE_PREFIX)
        and base64.b64encode(decoded).decode("ascii") == signature
    ):
        return signature
    payload = _ENCODED_THOUGHT_SIGNATURE_PREFIX + signature.encode("utf-8")
    return base64.b64encode(payload).decode("ascii")


def _invalid_part(error: ValueError) -> BridgePolicyError:
    return BridgePolicyError(
        f"invalid request field in bridged request (contents.parts.{error})"
    )


def _bridge_part(part: Any) -> GooglePart:
    """Read a part of a request.

    Undoes `_encode_thought_signature` on its signature.

    Raises:
        BridgePolicyError: If the part refers to a file, which the bridge
            doesn't read for a client, selects some of its audio or pages, or
            is malformed.
    """
    if isinstance(part, str):
        return TextPart(text=part)
    if not isinstance(part, dict):
        return NoContentPart()
    try:
        read = google_part(part)
    except ValueError as ex:
        raise _invalid_part(ex) from ex
    if isinstance(read, FileMediaPart):
        raise BridgePolicyError(
            "The Google agent bridge does not support fileData media; "
            "send the bytes as inlineData instead."
        )
    if (selection := unsupported_media_selection(part)) is not None:
        raise BridgePolicyError(
            f"The Google agent bridge does not support {selection}; "
            "send only the audio or pages the model should get."
        )
    signature = read.thought_signature
    if isinstance(signature, bytes) and signature.startswith(
        _ENCODED_THOUGHT_SIGNATURE_PREFIX
    ):
        raw = signature[len(_ENCODED_THOUGHT_SIGNATURE_PREFIX) :]
        try:
            return replace(read, thought_signature=raw.decode("utf-8") or signature)
        except UnicodeDecodeError:
            pass
    return read


def _first_call_reasoning(
    signature: bytes | str | None, capsule: ReasoningCapsule | None
) -> ContentReasoning | None:
    """The reasoning for the signature of a turn's first signed call.

    `capsule` is the reasoning embedded in the turn's text. It is the call's
    if the call has the same signature, or has none because the scaffold
    dropped it. Google signatures are redacted reasoning with no provider
    signature and are standard base64. Other capsules (readable reasoning,
    other providers' tokens) and wrapped signatures keep their own spelling.
    """
    if capsule is not None:
        decoded = decode_base64(capsule.reasoning)
        embedded = capsule.reasoning if decoded is None else decoded
        if signature is None or signature in (embedded, capsule.reasoning):
            if not capsule.reasoning:
                return None
            return ContentReasoning(
                reasoning=signature_text(embedded)
                if _is_bare_signature(capsule) and not isinstance(signature, str)
                else capsule.reasoning,
                signature=capsule.signature,
                redacted=capsule.redacted,
                summary=capsule.summary,
            )
    if signature is None:
        return None
    return ContentReasoning(reasoning=signature_text(signature), redacted=True)


def _extract_model_parts(
    parts: list[dict[str, Any]],
    handed: Callable[[str], AbstractSet[str] | None] | None = None,
) -> tuple[list[Content] | None, list[ToolCall]]:
    """Extract assistant content and function calls from model parts.

    Returns content as a list (never simplified to string) for message ID stability.
    """
    model_parts: list[GooglePart] = []
    embedded_capsule: ReasoningCapsule | None = None
    capsule_idx = 0
    for part in map(_bridge_part, parts):
        if isinstance(part, TextPart) and not part.thought:
            text, capsule = parse_content_with_reasoning(part.text)
            if capsule is not None:
                if embedded_capsule is None:
                    embedded_capsule, capsule_idx = capsule, len(model_parts)
                part = replace(part, text=text) if text else NoContentPart()
            elif text == "(no content)":
                part = NoContentPart()
        model_parts.append(part)

    # the embedded reasoning is the first signed call's
    call_reasoning: ContentReasoning | None = None
    for part_idx, part in enumerate(model_parts):
        if not isinstance(part, FunctionCallPart):
            continue
        signature = part.thought_signature
        if call_reasoning is None:
            call_reasoning = _first_call_reasoning(signature, embedded_capsule)
            signature = call_reasoning.reasoning if call_reasoning else None
        name = part.name or ""
        # the id the bridge handed over, which the scaffold sends back;
        # failing that, deterministic for message ID stability, unchanged
        # by a JSON round-trip of the arguments (5.0 sent back as 5);
        # `surrogatepass` encodes a lone surrogate in the name losslessly
        call_id = (
            _function_part_id({"id": part.id}, name, handed)
            if handed is not None
            else None
        )
        if not call_id:
            args_str = canonical_tool_arguments(part.args) if part.args else ""
            call_hash = hashlib.md5(
                f"{name}:{args_str}:{part_idx}".encode("utf-8", "surrogatepass")
            ).hexdigest()[:8]
            call_id = f"call_{name}_{call_hash}"
        model_parts[part_idx] = replace(
            part, id=call_id, name=name, thought_signature=signature
        )

    if embedded_capsule and not any(
        isinstance(part, FunctionCallPart) for part in model_parts
    ):
        # no call: the reasoning is for the content its text comes before
        before_thought = embedded_capsule.internal == _THOUGHT_BEFORE
        reasoning = ContentReasoning(
            reasoning=embedded_capsule.reasoning,
            signature=embedded_capsule.signature,
            redacted=embedded_capsule.redacted,
            summary=embedded_capsule.summary,
            internal=None if before_thought else embedded_capsule.internal,
        )
        model_parts.insert(capsule_idx, EmbeddedReasoningPart(reasoning=reasoning))
        content_parts = parts_to_inspect_content(model_parts).content
        if before_thought:
            at = next(i for i, c in enumerate(content_parts) if c is reasoning)
            thought = content_parts[at - 1] if at > 0 else None
            # a client may have dropped the thought
            if isinstance(thought, ContentReasoning) and not thought.redacted:
                reasoning.summary = thought.reasoning
                del content_parts[at - 1]
        return content_parts, []

    converted, tool_calls = parts_to_inspect_content(model_parts)

    # Replay puts calls after the turn's content and its only signature on the
    # first, so a turn sent that way needs no call anchors. In any other, they
    # say which call each signature is for and where the calls go.
    anchors = [c for c in converted if gemini_anchor_call_id(c) is not None]
    anchored = (
        converted[len(converted) - len(anchors) :] != anchors
        or any(isinstance(c, ContentReasoning) and c.reasoning for c in anchors[1:])
    ) or any(
        isinstance(c, ContentToolUse)
        or (
            isinstance(c, ContentReasoning)
            and c.redacted
            and gemini_anchor_call_id(c) is None
        )
        for c in converted
    )
    content_parts = []
    for c in converted:
        if gemini_anchor_call_id(c) is None:
            content_parts.append(c)
        elif isinstance(c, ContentReasoning) and c.reasoning and call_reasoning:
            content_parts.append(
                call_reasoning.model_copy(
                    update={"internal": c.internal if anchored else None}
                )
            )
            call_reasoning = None
        elif anchored:
            content_parts.append(c)
    return content_parts or None, tool_calls


_THOUGHT_BEFORE = {"gemini_thought_before": True}
"""`internal` of embedded reasoning whose summary is the thought part before it."""


def _is_bare_signature(reasoning: ContentReasoning | ReasoningCapsule) -> bool:
    """Whether the reasoning is only a signature, as Gemini's (and Claude's) is."""
    return reasoning.redacted and reasoning.signature is None


def _native_signature(content: Sequence[Content], index: int) -> str | None:
    """The Gemini signature the content at `index` is sent with, as Gemini sends it.

    That of media, or of text when the reasoning embedded in the turn is not
    the text's: it is the first call's, or the last signed text's.
    """
    signed = content[index - 1] if index > 0 else None
    if (
        isinstance(signed, ContentReasoning)
        and _is_bare_signature(signed)
        and signed.reasoning
        and not is_gemini_thought(signed)
        and gemini_anchor_call_id(signed) is None
        and (
            bridge_media_uri(content[index]) is not None
            or (
                isinstance(content[index], ContentText)
                and (
                    any(gemini_anchor_call_id(c) is not None for c in content)
                    or any(
                        isinstance(c, ContentReasoning)
                        and c.redacted
                        and not is_gemini_thought(c)
                        for c in content[index:]
                    )
                )
            )
        )
    ):
        return _encode_thought_signature(signed.reasoning)
    return None


def _inline_data_part(content: Content) -> dict[str, Any] | None:
    try:
        data, mime_type = inline_media_data(
            bridge_media_uri(content) or "",
            expected_kind="image" if isinstance(content, ContentImage) else None,
            mime_type_hint=bridge_media_mime_type(content),
        )
    except ValueError as ex:
        _warn_not_sent(content, str(ex))
        return None
    part: dict[str, Any] = {
        "inlineData": {"mimeType": mime_type, "data": base64.b64encode(data).decode()}
    }
    if (metadata := gemini_video_metadata(content)) is not None:
        part["videoMetadata"] = metadata
    return part


def _server_tool_parts(tool_use: ContentToolUse) -> list[Any]:
    """The parts Gemini sent for a server tool call. Other providers' have none."""
    if isinstance(tool_use.internal, dict) and isinstance(
        gemini_parts := tool_use.internal.get("gemini_parts"), list
    ):
        return [_standard_signature(part) for part in gemini_parts]
    _warn_not_sent(tool_use)
    return []


def _standard_signature(part: Any) -> Any:
    """The part with its signature as standard base64, which some clients require.

    The SDK, which wrote the part, spells it as URL-safe base64.
    """
    signature = part.get("thoughtSignature") if isinstance(part, dict) else None
    decoded = decode_base64(signature) if isinstance(signature, str) else None
    if decoded is None:
        return part
    return {**part, "thoughtSignature": signature_text(decoded)}


def _warn_not_sent(content: Content, reason: str | None = None) -> None:
    logger.warning(
        f"The Google agent bridge can't send {content.type} content to its client"
        + (f": {reason}" if reason else "."),
    )


def gemini_response_from_output(
    output: ModelOutput, model_name: str, *, from_gemini: bool = False
) -> dict[str, Any]:
    """The Gemini response for `output`.

    Each call carries the signature of its own anchor, or none. That of the
    first call in the response is also embedded as a text part
    (`reasoning_to_think_tag`). A response without calls embeds its last
    signed reasoning. In a response `from_gemini`, the thought that came with it
    is a thought part before it, so that it isn't in the client's answer. Another
    provider's (Claude's thinking) stays with it, as replay needs both. Each call
    carries its id, which a scaffold that keeps it (Gemini CLI) sends back
    with the call and its response.

    Readable reasoning is a thought part, media is inline data, and a Gemini
    server tool call is the parts Gemini sent. In a Gemini output, media has its
    own signature, as does text whose signature isn't the embedded one. Content
    with no Gemini form is left out with a warning.
    """
    parts: list[dict[str, Any]] = []
    message = output.message
    if (derived := gemini_anchors_with_functions(message)) is not None:
        message = message.model_copy(update={"content": derived})
    calls = list(message.tool_calls or [])
    first_call = calls[0] if calls else None
    working_reasoning_block = gemini_first_call_signature(message)
    # without a call, the reasoning goes before the content it came with
    reasoning_pos = 0
    shared_ids = gemini_shared_call_ids(message)
    computer_calls = gemini_computer_calls(message)
    sources: list[tuple[ContentReasoning | ContentToolUse, list[dict[str, Any]]]] = []
    # the signature of each call, in the order sent: a call goes at its anchor,
    # so the first sent isn't always the message's first (a filter reordered them)
    call_signatures: list[ContentReasoning | None] = []

    def append_call(tc: ToolCall, anchor: ContentReasoning | None = None) -> None:
        name: str = tc.function
        args: dict[str, Any] = tc.arguments
        if tc.function == "computer":
            # a client runs the action, so a changed call is that of its arguments
            sent = gemini_call_as_sent(tc, computer_calls.get(tc.id))
            if sent is not None:
                name, args = sent.action, sent.args or {}
            else:
                name, args = gemini_action_from_tool_call(tc)
        function_call: dict[str, Any] = {"name": name, "args": args}
        if tc.id:
            function_call = {"id": tc.id, **function_call}
        fc_part: dict[str, Any] = {"functionCall": function_call}
        if tc is first_call:
            signed = working_reasoning_block
        else:
            signed = anchor if tc.id not in shared_ids else None
        if signed is not None and not signed.reasoning:
            signed = None
        if signed is not None:
            fc_part["thoughtSignature"] = _encode_thought_signature(signed.reasoning)
        call_signatures.append(signed)
        parts.append(fc_part)
        if anchor is not None:
            sources.append((anchor, [fc_part]))

    contents: Sequence[Content] = (
        [ContentText(text=message.content)]
        if isinstance(message.content, str)
        else message.content
    )

    def native_signature(index: int) -> str | None:
        # another provider's token (Claude's thinking) is never a part's own,
        # nor is the first call's
        if not from_gemini or (
            first_call is not None and contents[index - 1] is working_reasoning_block
        ):
            return None
        return _native_signature(contents, index)

    for i, c in enumerate(contents):
        signature = native_signature(i)
        signed = {"thoughtSignature": signature} if signature else {}
        match c:
            case ContentText():
                embedded = i > 0 and contents[i - 1] is working_reasoning_block
                if c.text or signed or embedded:
                    parts.append({"text": c.text, **signed})
            case ContentReasoning(redacted=False):
                if c.reasoning:
                    parts.append({"text": c.reasoning, "thought": True})
            case ContentReasoning() if is_gemini_thought(c):
                parts.append(
                    {
                        "text": c.summary or "",
                        "thought": True,
                        "thoughtSignature": _encode_thought_signature(c.reasoning),
                    }
                )
            case ContentReasoning() if i + 1 < len(contents) and native_signature(
                i + 1
            ):
                if c.summary:
                    parts.append({"text": c.summary, "thought": True})
            case ContentReasoning() if first_call is not None:
                # a call goes where the model made it, among server tool parts
                anchored = next(
                    (tc for tc in calls if tc.id == gemini_anchor_call_id(c)), None
                )
                if anchored is not None and gemini_anchor_fits(c, anchored):
                    calls = [tc for tc in calls if tc is not anchored]
                    append_call(anchored, c)
            case ContentReasoning():
                if c.reasoning:
                    working_reasoning_block = c
                    reasoning_pos = len(parts)
            case ContentImage() | ContentAudio() | ContentVideo() | ContentDocument():
                if (media_part := _inline_data_part(c)) is None:
                    continue
                if is_gemini_thought(c):
                    media_part["thought"] = True
                parts.append({**media_part, **signed})
            case ContentToolUse():
                sources.append((c, _server_tool_parts(c)))
                parts.extend(sources[-1][1])
            case ContentData():
                _warn_not_sent(c)
            case _:
                assert_never(c)

    for tc in calls:
        append_call(tc)

    # Embed reasoning as a <think> tag text part so it survives the CLI's history
    # reconstruction (which strips API-level thoughtSignature but preserves text).
    embedded_reasoning = (
        call_signatures[0] if call_signatures else working_reasoning_block
    )
    if embedded_reasoning is not None:
        summary = embedded_reasoning.summary
        embedded_parts: list[dict[str, Any]] = []
        if from_gemini and summary and _is_bare_signature(embedded_reasoning):
            embedded_reasoning = embedded_reasoning.model_copy(
                update={"summary": None, "internal": _THOUGHT_BEFORE}
            )
            embedded_parts.append({"text": summary, "thought": True})
        embedded_parts.append({"text": reasoning_to_think_tag(embedded_reasoning)})
        insert_pos = next(
            (i for i, p in enumerate(parts) if "functionCall" in p), reasoning_pos
        )
        parts[insert_pos:insert_pos] = embedded_parts
    parts = server_tool_results_as_sent(parts, sources)

    if not parts:
        parts.append({"text": ""})

    response: dict[str, Any] = {
        "candidates": [
            {
                "content": {"parts": parts, "role": "model"},
                "finishReason": gemini_finish_reason(output.stop_reason),
                "index": 0,
                "safetyRatings": [],
            }
        ],
        "usageMetadata": gemini_usage_metadata(output.usage),
        "modelVersion": model_name,
    }

    logprobs = output.choices[0].logprobs
    if logprobs and logprobs.content:
        candidate = response["candidates"][0]
        candidate["logprobsResult"] = {
            "chosenCandidates": [
                {"token": token.token, "logProbability": token.logprob}
                for token in logprobs.content
            ],
            "topCandidates": [
                {
                    "candidates": [
                        {"token": top.token, "logProbability": top.logprob}
                        for top in token.top_logprobs or []
                    ]
                }
                for token in logprobs.content
            ],
        }
        candidate["avgLogprobs"] = sum(
            token.logprob for token in logprobs.content
        ) / len(logprobs.content)

    # Add convenience text field if there's text content (excluding embedded <think> tags)
    text_content = "".join(
        p.get("text", "")
        for p in parts
        if isinstance(p, dict)
        and "text" in p
        and not p.get("thought")
        and not p["text"].strip().startswith("<think")
    )
    if text_content:
        response["text"] = text_content

    return response


def gemini_finish_reason(
    stop_reason: StopReason,
) -> Literal["STOP", "MAX_TOKENS", "SAFETY"]:
    match stop_reason:
        case "stop" | "tool_calls" | "unknown":
            return "STOP"
        case "max_tokens" | "model_length":
            return "MAX_TOKENS"
        case "content_filter":
            return "SAFETY"


def gemini_usage_metadata(usage: ModelUsage | None) -> dict[str, int]:
    if usage is None:
        return {
            "promptTokenCount": 0,
            "candidatesTokenCount": 0,
            "totalTokenCount": 0,
        }
    # Gemini's `candidatesTokenCount` EXCLUDES thinking tokens, while Inspect's
    # `ModelUsage.output_tokens` INCLUDES them and reports the subset separately in
    # `reasoning_tokens` (see model/_providers/google.py). Mapping output_tokens
    # straight across is therefore only correct while nothing reveals the subset --
    # emitting `thoughtsTokenCount` below does reveal it, so subtract here or the
    # two fields sum past `totalTokenCount` and a client reading Gemini's own
    # arithmetic sees an impossible response.
    reasoning = usage.reasoning_tokens or 0
    metadata = {
        # Gemini's prompt total includes cache reads, `input_tokens` doesn't
        "promptTokenCount": usage.input_tokens + (usage.input_tokens_cache_read or 0),
        "candidatesTokenCount": max(usage.output_tokens - reasoning, 0),
        "totalTokenCount": usage.total_tokens,
    }
    # The provider already parses Gemini's `thoughts_token_count` into
    # `reasoning_tokens`; without emitting it here a bridged client cannot see
    # thinking tokens at all, which is the metric reasoning-extraction work
    # measures. Omitted rather than zeroed when absent, so "no thinking" and
    # "not reported" stay distinguishable.
    if usage.reasoning_tokens is not None:
        metadata["thoughtsTokenCount"] = usage.reasoning_tokens
    if usage.input_tokens_cache_read is not None:
        metadata["cachedContentTokenCount"] = usage.input_tokens_cache_read
    return metadata


def _convert_google_enums(obj: Any) -> Any:
    """Convert Google SDK enum types to their string values.

    Google's genai SDK uses enum classes (e.g., Type.OBJECT, Type.STRING) for type
    fields, but ToolParams expects string literals ("object", "string"). This function
    recursively converts enum values to lowercase strings.
    """
    if isinstance(obj, dict):
        return {k: _convert_google_enums(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_convert_google_enums(item) for item in obj]
    elif hasattr(obj, "value"):  # Enum-like object
        return str(obj.value).lower()
    return obj


# keywords specific to Gemini's OpenAPI-style Schema dialect (as opposed to
# constraints it shares with JSON Schema, like `minItems`, whose loss should
# still be warned about). `example` is the dialect's singular counterpart of
# JSON Schema's `examples`.
_GEMINI_SCHEMA_KEYWORDS = frozenset({"nullable", "propertyOrdering", "example"})


def _google_schema_to_json_schema(schema: Any) -> Any:
    """Normalize a Gemini OpenAPI-style Schema into a standard JSON Schema dict."""
    return _lowercase_schema_types(_convert_google_enums(schema))


def _lowercase_schema_types(value: Any) -> Any:
    # Gemini emits uppercase JSON Schema `type` names like "OBJECT" / "STRING".
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            elif k == "type" and isinstance(v, list):
                out[k] = [t.lower() if isinstance(t, str) else t for t in v]
            else:
                out[k] = _lowercase_schema_types(v)
        return out
    if isinstance(value, list):
        return [_lowercase_schema_types(v) for v in value]
    return value
