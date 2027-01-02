from __future__ import annotations

import base64
import hashlib
import json
import re
from collections import Counter, deque
from logging import getLogger
from typing import AbstractSet, Any, Callable, Literal, NamedTuple

from shortuuid import uuid

from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentAudioFormat,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentVideo,
    ContentVideoFormat,
)
from inspect_ai._util.images import as_data_uri
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig, ResponseSchema
from inspect_ai.model._message_ids import canonical_tool_arguments
from inspect_ai.model._model import ModelName
from inspect_ai.model._model_output import (
    ModelOutput,
    ModelUsage,
    StopReason,
    truncated_stop_reason,
)
from inspect_ai.model._providers._google_computer_use import (
    gemini_action_from_tool_call,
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
    response = gemini_response_from_output(output, model.api.model_name)
    debug_log("SCAFFOLD RESPONSE", response)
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

    Gemini CLI drops thought parts and appends each non-thought text part to
    the part before it when that is non-empty non-thought text
    (`geminiChat.ts`, `processStreamResponse`). So the embedded reasoning
    part (`gemini_response_from_output`) comes back joined to the text
    before it, which can change the text the reply is read back with.
    """
    parts: list[dict[str, Any]] = []
    for part in content.get("parts", []):
        if part.get("thought"):
            continue
        if parts and parts[-1].get("text") and _is_text(parts[-1]) and _is_text(part):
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
        # KNOWN GAP: `includeThoughts` is not honoured. Forwarding the budget above
        # makes the Google provider build a ThinkingConfig, and it hardcodes
        # `include_thoughts=True` (see model/_providers/google.py), so a client
        # sending `includeThoughts: false` alongside a budget still gets thought
        # parts. Not a regression -- the whole `thinkingConfig` was ignored before
        # this change -- and not closed here because `GenerateConfig` has no slot for
        # it, so honouring it means adding a core config field rather than mapping an
        # existing one, which is a separate change with its own justification.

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
                    "parameters", func_decl.get("parametersJsonSchema")
                )
                # Convert Google SDK enum types to strings before validation
                parameters = _convert_google_enums(parameters)
                if parameters is None:
                    # The Google SDK's name for "parametersJsonSchema". Not converted:
                    # a Python function's enum default in it is case-sensitive.
                    parameters = func_decl.get("parameters_json_schema")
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

    # prepend a user message if history starts with model function calls
    # (Gemini API requires function call turns to follow a user turn)
    if contents:
        first_content = contents[0]
        first_role = first_content.get("role", "user")
        if first_role == "model":
            first_parts = first_content.get("parts", [])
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

    for content in contents:
        role = content.get("role", "user")
        parts = content.get("parts", [])

        if role == "user":
            user_content, tool_messages = _extract_user_parts(
                parts, pending_tool_calls, handed
            )
            if user_content:
                # strip duplicate system prompt prefix
                user_content = _strip_system_prompt_prefix(
                    user_content, system_prompt_text
                )
                if user_content:
                    messages.append(ChatMessageUser(content=user_content))
            messages.extend(tool_messages)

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

    for part in parts:
        if not isinstance(part, dict):
            if isinstance(part, str):
                content_parts.append(ContentText(text=part))
            continue

        if "text" in part:
            content_parts.append(ContentText(text=part["text"]))

        elif "inlineData" in part or "inline_data" in part:
            inline_data = part.get("inlineData", part.get("inline_data", {}))
            content_parts.append(_content_from_inline_data(inline_data))

        elif "inlineData" in part or "inline_data" in part:
            inline_data = part.get("inlineData", part.get("inline_data", {}))
            content_parts.append(_content_from_inline_data(inline_data))

        elif "fileData" in part or "file_data" in part:
            raise BridgePolicyError(
                "The Google agent bridge does not support fileData media; "
                "send the bytes as inlineData instead."
            )

        elif _is_function_response_part(part):
            func_response = part.get(
                "functionResponse", part.get("function_response", {})
            )
            func_name = func_response.get("name", "")
            response = func_response.get("response", {})

            pending = pending_tool_calls.get(func_name)
            response_id = (
                _function_part_id(func_response, func_name, handed)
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


_ASCII_WHITESPACE_RE = re.compile(r"[ \t\r\n]+")
_MIME_TYPE_RE = re.compile(r"^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$")

_AUDIO_INLINE_FORMATS: dict[str, ContentAudioFormat] = {
    "wav": "wav",
    "x-wav": "wav",
    "wave": "wav",
    "mp3": "mp3",
    "mpeg": "mp3",
}

_VIDEO_INLINE_FORMATS: dict[str, ContentVideoFormat] = {
    "mp4": "mp4",
    "mpeg": "mpeg",
    "quicktime": "mov",
}


def _encode_inline_data_payload(inline_data: dict[str, Any]) -> str:
    if "data" not in inline_data:
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents[].parts[].inlineData.data: field required)"
        )
    raw_data = inline_data["data"]
    if isinstance(raw_data, bytes):
        decoded = raw_data
    elif isinstance(raw_data, str):
        cleaned = _ASCII_WHITESPACE_RE.sub("", raw_data)
        if not cleaned:
            raise BridgePolicyError(
                "invalid request field in bridged request "
                "(contents[].parts[].inlineData.data: input should not be empty)"
            )
        # Accept both standard (+/) and URL-safe (-_) base64 (e.g. google-genai
        # Part.from_bytes) without permitting a corrupted mix of both alphabets.
        is_urlsafe = "-" in cleaned or "_" in cleaned
        if is_urlsafe and ("+" in cleaned or "/" in cleaned):
            raise BridgePolicyError(
                "invalid request field in bridged request "
                "(contents[].parts[].inlineData.data: invalid base64 payload)"
            )
        altchars = b"-_" if is_urlsafe else None
        padded = cleaned if "=" in cleaned else cleaned + "=" * (-len(cleaned) % 4)
        try:
            decoded = base64.b64decode(padded, altchars=altchars, validate=True)
        except (ValueError, UnicodeEncodeError) as ex:
            raise BridgePolicyError(
                "invalid request field in bridged request "
                "(contents[].parts[].inlineData.data: invalid base64 payload)"
            ) from ex
    else:
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents[].parts[].inlineData.data: input should be a string, "
            f"got {type(raw_data).__name__})"
        )
    if not decoded:
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents[].parts[].inlineData.data: input should not be empty)"
        )
    return base64.b64encode(decoded).decode("ascii")


def _content_from_inline_data(inline_data: Any) -> Content:
    if not isinstance(inline_data, dict):
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents[].parts[].inlineData: input should be an object, "
            f"got {type(inline_data).__name__})"
        )
    mime_type = inline_data.get("mimeType", inline_data.get("mime_type"))
    if mime_type is None:
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents[].parts[].inlineData.mimeType: field required)"
        )
    if not isinstance(mime_type, str):
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents[].parts[].inlineData.mimeType: input should be a string, "
            f"got {type(mime_type).__name__})"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in mime_type) or "," in mime_type:
        raise BridgePolicyError(
            f"Unsupported inlineData MIME type {mime_type!r} in the Google agent bridge."
        )

    base_mime = mime_type.split(";", 1)[0].strip().lower()
    if not _MIME_TYPE_RE.fullmatch(base_mime):
        raise BridgePolicyError(
            f"Unsupported inlineData MIME type {mime_type!r} in the Google agent bridge."
        )

    encoded = _encode_inline_data_payload(inline_data)
    data_uri = as_data_uri(base_mime, encoded)
    media_type, _, subtype = base_mime.partition("/")
    if media_type == "image":
        return ContentImage(image=data_uri)
    if media_type in ("application", "text"):
        return ContentDocument(document=data_uri, mime_type=base_mime)
    if media_type == "audio":
        audio_fmt = _AUDIO_INLINE_FORMATS.get(subtype)
        if audio_fmt is None:
            raise BridgePolicyError(
                f"Unsupported inlineData audio MIME type {mime_type!r} "
                "in the Google agent bridge."
            )
        return ContentAudio(audio=data_uri, format=audio_fmt)
    if media_type == "video":
        video_fmt = _VIDEO_INLINE_FORMATS.get(subtype)
        if video_fmt is None:
            raise BridgePolicyError(
                f"Unsupported inlineData video MIME type {mime_type!r} "
                "in the Google agent bridge."
            )
        return ContentVideo(video=data_uri, format=video_fmt)

    raise BridgePolicyError(
        f"Unsupported inlineData MIME type {mime_type!r} in the Google agent bridge."
    )


_ENCODED_THOUGHT_SIGNATURE_PREFIX = b"\x00inspect-thought-signature:"


def _decode_base64(value: str | bytes) -> bytes | None:
    if isinstance(value, bytes):
        return value
    try:
        return base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
    except ValueError:
        return None


def _encode_thought_signature(signature: str) -> str:
    """Encode a thought signature as standard base64 for Gemini responses.

    Google signatures are already canonical standard base64 and pass through
    unchanged. Non-base64 or non-standard signatures (such as OpenRouter's
    `<gemini_base64>.<routing_base64url>` encrypted reasoning data, or URL-safe
    tokens) are prefixed and base64-encoded so Gemini clients can parse
    `thoughtSignature` as bytes and `_unwrap_thought_signature` can recover the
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


def _unwrap_thought_signature(signature: str | bytes) -> str | None:
    """Return the original string if `signature` was wrapped by `_encode_thought_signature`."""
    decoded = _decode_base64(signature)
    if decoded is None or not decoded.startswith(_ENCODED_THOUGHT_SIGNATURE_PREFIX):
        return None
    raw = decoded[len(_ENCODED_THOUGHT_SIGNATURE_PREFIX) :]
    if not raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _canonical_thought_signature(signature: str | bytes) -> str:
    """Return standard base64 for a Google thought signature.

    The SDK uses URL-safe base64 for bytes, while other Google clients send
    standard base64. Either form may omit padding. A string that doesn't
    decode is not a signature and is returned unchanged.
    """
    if isinstance(signature, bytes):
        return base64.b64encode(signature).decode()
    decoded = _decode_base64(signature)
    return signature if decoded is None else base64.b64encode(decoded).decode()


# Google signatures are redacted reasoning with no provider signature and are
# canonicalized. Other capsules (readable reasoning, other providers' tokens) keep
# their own spelling and match verbatim or by decoded bytes, since the SDK
# re-encodes thoughtSignature as URL-safe base64.
def _capsule_signature_reasoning(
    signature: str | bytes, capsule: ReasoningCapsule
) -> str | None:
    if capsule.redacted and capsule.signature is None:
        canonical = _canonical_thought_signature(signature)
        if _canonical_thought_signature(capsule.reasoning) == canonical:
            return canonical
        return None
    if capsule.reasoning == signature:
        return capsule.reasoning
    decoded = _decode_base64(signature)
    if decoded is not None and decoded == _decode_base64(capsule.reasoning):
        return capsule.reasoning
    return None


def _extract_model_parts(
    parts: list[dict[str, Any]],
    handed: Callable[[str], AbstractSet[str] | None] | None = None,
) -> tuple[list[Content] | None, list[ToolCall]]:
    """Extract assistant content and function calls from model parts.

    Returns content as a list (never simplified to string) for message ID stability.
    """
    content_parts: list[Content] = []
    tool_calls: list[ToolCall] = []
    first_fc_signature_captured = False

    embedded_capsule = None
    for part in parts:
        if isinstance(part, dict) and "text" in part:
            _, capsule = parse_content_with_reasoning(part["text"])
            if capsule is not None:
                embedded_capsule = capsule
                break

    for part_idx, part in enumerate(parts):
        if not isinstance(part, dict):
            if isinstance(part, str):
                content_parts.append(ContentText(text=part))
            continue

        if "text" in part:
            text = part["text"]
            remaining_text, capsule = parse_content_with_reasoning(text)
            if capsule is not None:
                if remaining_text:
                    content_parts.append(ContentText(text=remaining_text))
                continue
            if text == "(no content)":
                continue
            content_parts.append(ContentText(text=text))

        elif "inlineData" in part or "inline_data" in part:
            inline_data = part.get("inlineData", part.get("inline_data", {}))
            content_parts.append(_content_from_inline_data(inline_data))

        elif "fileData" in part or "file_data" in part:
            raise BridgePolicyError(
                "The Google agent bridge does not support fileData media; "
                "send the bytes as inlineData instead."
            )

        elif "functionCall" in part or "function_call" in part:
            func_call = part.get("functionCall", part.get("function_call", {}))
            func_name = func_call.get("name", "")
            args = func_call.get("args", {})

            raw_thought_sig = part.get(
                "thoughtSignature", part.get("thought_signature")
            )
            unwrapped_sig = (
                _unwrap_thought_signature(raw_thought_sig) if raw_thought_sig else None
            )
            thought_sig = (
                unwrapped_sig if unwrapped_sig is not None else raw_thought_sig
            )

            if not thought_sig and not first_fc_signature_captured:
                if embedded_capsule:
                    thought_sig = embedded_capsule.reasoning

            if thought_sig and not first_fc_signature_captured:
                if unwrapped_sig is not None:
                    capsule_reasoning = (
                        embedded_capsule.reasoning
                        if embedded_capsule
                        and embedded_capsule.reasoning == unwrapped_sig
                        else None
                    )
                else:
                    capsule_reasoning = (
                        _capsule_signature_reasoning(thought_sig, embedded_capsule)
                        if embedded_capsule
                        else None
                    )
                if embedded_capsule and capsule_reasoning is not None:
                    content_parts.append(
                        ContentReasoning(
                            reasoning=capsule_reasoning,
                            signature=embedded_capsule.signature,
                            redacted=embedded_capsule.redacted,
                            summary=embedded_capsule.summary,
                        )
                    )
                else:
                    content_parts.append(
                        ContentReasoning(
                            reasoning=(
                                unwrapped_sig
                                if unwrapped_sig is not None
                                else _canonical_thought_signature(thought_sig)
                            ),
                            redacted=True,
                        )
                    )
                first_fc_signature_captured = True

            if not isinstance(args, dict):
                args = {"value": args}

            # the id the bridge handed over, which the scaffold sends back;
            # failing that, deterministic for message ID stability, unchanged
            # by a JSON round-trip of the arguments (5.0 sent back as 5);
            # `surrogatepass` encodes a lone surrogate in the name losslessly
            call_id = (
                _function_part_id(func_call, func_name, handed)
                if handed is not None
                else None
            ) or ""
            if not call_id:
                args_str = canonical_tool_arguments(args) if args else ""
                call_hash = hashlib.md5(
                    f"{func_name}:{args_str}:{part_idx}".encode(
                        "utf-8", "surrogatepass"
                    )
                ).hexdigest()[:8]
                call_id = f"call_{func_name}_{call_hash}"

            tool_calls.append(
                ToolCall(
                    id=call_id,
                    function=func_name,
                    arguments=args,
                    type="function",
                )
            )

    if embedded_capsule and not tool_calls:
        content_parts.insert(
            0,
            ContentReasoning(
                reasoning=embedded_capsule.reasoning,
                signature=embedded_capsule.signature,
                redacted=embedded_capsule.redacted,
                summary=embedded_capsule.summary,
                internal=embedded_capsule.internal,
            ),
        )

    if content_parts:
        return content_parts, tool_calls
    return None, tool_calls


def gemini_response_from_output(output: ModelOutput, model_name: str) -> dict[str, Any]:
    """The Gemini response for `output`.

    The first call carries the one signature the response hands over, and the
    same reasoning is embedded as a text part (`reasoning_to_think_tag`): that
    of the call's own anchor, or none (`gemini_first_call_signature`). A
    response without calls embeds its last signed reasoning. Each call
    carries its id, which a scaffold that keeps it (Gemini CLI) sends back
    with the call and its response.
    """
    parts: list[dict[str, Any]] = []
    working_reasoning_block: ContentReasoning | None = None

    if output.message.content:
        if isinstance(output.message.content, str):
            parts.append({"text": output.message.content})
        else:
            for c in output.message.content:
                if isinstance(c, ContentText):
                    if c.text:
                        parts.append({"text": c.text})
                elif isinstance(c, ContentReasoning):
                    if c.redacted and c.reasoning:
                        working_reasoning_block = c

    if output.message.tool_calls:
        working_reasoning_block = gemini_first_call_signature(output.message)
        for idx, tc in enumerate(output.message.tool_calls):
            if tc.function == "computer":
                name, args = gemini_action_from_tool_call(tc)
            else:
                name, args = tc.function, tc.arguments
            function_call: dict[str, Any] = {"name": name, "args": args}
            if tc.id:
                function_call = {"id": tc.id, **function_call}
            fc_part: dict[str, Any] = {"functionCall": function_call}

            if idx == 0 and working_reasoning_block is not None:
                fc_part["thoughtSignature"] = _encode_thought_signature(
                    working_reasoning_block.reasoning
                )

            parts.append(fc_part)

    # Embed reasoning as a <think> tag text part so it survives the CLI's history
    # reconstruction (which strips API-level thoughtSignature but preserves text).
    if working_reasoning_block is not None:
        think_tag = reasoning_to_think_tag(working_reasoning_block)
        insert_pos = next((i for i, p in enumerate(parts) if "functionCall" in p), 0)
        parts.insert(insert_pos, {"text": think_tag})

    if not parts:
        parts.append({"text": ""})

    response: dict[str, Any] = {
        "candidates": [
            {
                "content": {"parts": parts, "role": "model"},
                "finishReason": gemini_finish_reason(
                    truncated_stop_reason(output.choices[0])
                ),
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
