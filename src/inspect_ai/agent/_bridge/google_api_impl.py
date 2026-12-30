from __future__ import annotations

import base64
import hashlib
import json
from collections import Counter, defaultdict, deque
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
    FileMediaPart,
    FunctionCallPart,
    FunctionResponsePart,
    GooglePart,
    InlineMediaPart,
    InspectParts,
    NoContentPart,
    ServerToolCallPart,
    TextPart,
    decode_base64,
    google_part,
    is_gemini_only,
    is_gemini_thought,
    is_media_signature,
    is_unsigned_final,
    join_streamed_turns,
    mark_gemini_only,
    mark_turn_gemini_only,
    media_content,
    parts_to_inspect_content,
    place_signatures,
    server_tool_parts,
    server_tool_results,
    signature_text,
)
from inspect_ai.model._message_ids import canonical_tool_arguments
from inspect_ai.model._model import Model, ModelName
from inspect_ai.model._model_output import ModelOutput, ModelUsage, StopReason
from inspect_ai.model._providers._google_computer_use import (
    gemini_action_from_tool_call,
)
from inspect_ai.model._providers._google_reasoning import (
    GEMINI_FUNCTION_CALL_ID_KEY,
    gemini_anchor_call_id,
    gemini_anchor_fits,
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
    for_google = ModelName(model).api == "google"
    if has_computer_use and not for_google:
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
        for_google=for_google,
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
    # re-parse the JSON the client receives (e.g. integer argument keys become
    # strings) as a later request's history is parsed, so an unchanged echo
    # matches it
    wire_content = json.loads(json.dumps(response["candidates"][0]["content"]))
    handed = bridge._handouts.wire_names
    transported = messages_from_google_contents(
        [wire_content], None, handed=handed, for_google=for_google
    )
    forms: list[
        tuple[dict[str, Any], Callable[[str], AbstractSet[str] | None] | None]
    ] = [(wire_content, handed)]
    # a scaffold that drops the call ids sends the reply back in this form
    if (without_ids := _without_call_ids(wire_content)) != wire_content:
        forms.append((without_ids, None))
    for form, form_handed in forms:
        merged = _gemini_cli_merged(form)
        for content in [form] if merged == form else [form, merged]:
            # the next request can go to another provider's model
            for next_for_google in (True, False):
                bridge._record_transported_reply(
                    output.message,
                    messages_from_google_contents(
                        [content],
                        None,
                        handed=form_handed,
                        for_google=next_for_google,
                    ),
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
    for_google: bool = True,
) -> list[ChatMessage]:
    """Inspect messages for Google contents.

    Unless they are `for_google`, model turns keep only text, thoughts and
    function calls with their signatures. Other providers reject the rest, such
    as Gemini's server tool calls.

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
    contents = join_streamed_turns(contents)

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
                _has_field(p, "functionCall", "function_call") for p in first_parts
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
            assistant_content, tool_calls = _extract_model_parts(
                other_parts, handed, for_google
            )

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


def _has_field(part: Any, *names: str) -> bool:
    """Whether a part has a value under one of `names`. Some clients send nulls."""
    return isinstance(part, dict) and any(part.get(name) is not None for name in names)


def _is_function_response_part(part: Any) -> bool:
    return _has_field(part, "functionResponse", "function_response")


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
            if (image := media_content(part)) is not None:
                content_parts.append(image)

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


def _bridge_part(part: Any) -> GooglePart:
    """Read a part of a request, undoing `_encode_thought_signature`.

    Raises:
        BridgePolicyError: If the part refers to a file, which the bridge
            doesn't read for a client, or is malformed.
    """
    if isinstance(part, str):
        return TextPart(text=part)
    if not isinstance(part, dict):
        return NoContentPart()
    try:
        read = google_part(part)
    except ValueError as ex:
        raise BridgePolicyError(
            f"invalid request field in bridged request (contents.parts.{ex})"
        ) from ex
    if isinstance(read, FileMediaPart):
        raise BridgePolicyError(
            "The Google agent bridge does not support fileData media; "
            "send the bytes as inlineData instead."
        )
    if isinstance(read, InlineMediaPart) and not read.mime_type.startswith("image/"):
        logger.warning(
            "The Google agent bridge doesn't pass "
            f"'{read.mime_type}' content to the model."
        )
        return NoContentPart()
    if isinstance(read, NoContentPart):
        # no part is left to replay a signature on
        return NoContentPart()
    signature = read.thought_signature
    if isinstance(signature, str) and not isinstance(read, FunctionCallPart):
        # a call's can be another provider's token
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents.parts.thoughtSignature: input should be base64)"
        )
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
                if capsule.redacted
                and capsule.signature is None
                and not isinstance(signature, str)
                else capsule.reasoning,
                signature=capsule.signature,
                redacted=capsule.redacted,
                summary=capsule.summary,
            )
    if signature is None:
        return None
    return ContentReasoning(reasoning=signature_text(signature), redacted=True)


def _require_tool_name_support() -> None:
    """A client can have a newer google-genai than the one that replays its history."""
    from google.genai.types import ToolCall as GeminiToolCall

    if "tool_name" not in GeminiToolCall.model_fields:
        raise BridgePolicyError(
            "invalid request field in bridged request (contents.parts.toolCall."
            "toolName: the bridge's google-genai version doesn't support it)"
        )


def _model_content(parts: list[GooglePart]) -> InspectParts:
    """A model turn's content and calls, with what only Gemini can take back marked."""
    converted = parts_to_inspect_content(parts)
    mark_turn_gemini_only(converted.content, unsigned_media=True)
    return converted


def _is_call_signature(capsule: ReasoningCapsule) -> bool:
    """Whether a tag is the only kind the bridge writes beside a signed image."""
    return (
        isinstance(capsule.internal, dict)
        and GEMINI_FUNCTION_CALL_ID_KEY in capsule.internal
    )


def _extract_model_parts(
    parts: list[dict[str, Any]],
    handed: Callable[[str], AbstractSet[str] | None] | None = None,
    for_google: bool = True,
) -> tuple[list[Content] | None, list[ToolCall]]:
    """Extract assistant content and function calls from model parts.

    Returns content as a list (never simplified to string) for message ID stability.
    """
    model_parts: list[GooglePart] = []
    embedded_capsule: ReasoningCapsule | None = None
    capsule_idx = 0
    read = [_bridge_part(part) for part in parts]
    signed_image = any(
        isinstance(part, InlineMediaPart) and part.thought_signature for part in read
    )
    for part in read:
        signed = isinstance(part, TextPart) and part.thought_signature is not None
        if not for_google and isinstance(part, TextPart):
            part = replace(part, thought_signature=None)
        elif not for_google and not isinstance(part, FunctionCallPart):
            part = NoContentPart()
        # the bridge signs no text that has its tag
        if isinstance(part, TextPart) and not part.thought and not signed:
            text, capsule = parse_content_with_reasoning(
                part.text, _is_call_signature if signed_image else None
            )
            if capsule is not None:
                if embedded_capsule is None and (
                    for_google or not is_gemini_only(capsule)
                ):
                    embedded_capsule, capsule_idx = capsule, len(model_parts)
                part = replace(part, text=text) if text else NoContentPart()
            elif text == "(no content)":
                part = NoContentPart()
        if isinstance(part, ServerToolCallPart) and part.tool_name is not None:
            _require_tool_name_support()
        model_parts.append(part)

    results = server_tool_results(model_parts)
    if len(set(results.values())) < len(results):
        # each call would get its own copy of the result
        raise BridgePolicyError(
            "invalid request field in bridged request "
            "(contents.parts.toolResponse: answers more than one toolCall)"
        )

    if embedded_capsule and not any(
        isinstance(part, FunctionCallPart) for part in model_parts
    ):
        # no call: the reasoning is for the content its text comes before
        reasoning = ContentReasoning(
            reasoning=embedded_capsule.reasoning,
            signature=embedded_capsule.signature,
            redacted=embedded_capsule.redacted,
            summary=embedded_capsule.summary,
            internal=embedded_capsule.internal,
        )
        return [
            *_model_content(model_parts[:capsule_idx]).content,
            reasoning,
            *_model_content(model_parts[capsule_idx:]).content,
        ], []

    # the embedded reasoning is the first signed call's. An unsigned call gets it
    # only from a client that drops signatures
    calls_signed = any(
        isinstance(part, FunctionCallPart) and part.thought_signature
        for part in model_parts
    )
    call_reasoning: ContentReasoning | None = None
    for part_idx, part in enumerate(model_parts):
        if not isinstance(part, FunctionCallPart):
            continue
        signature = part.thought_signature
        if call_reasoning is None:
            capsule = embedded_capsule if signature or not calls_signed else None
            call_reasoning = _first_call_reasoning(signature, capsule)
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

    converted, tool_calls = _model_content(model_parts)

    # Without anchors, replay puts the calls last and the turn's signature on the
    # first. That is wrong if a server tool ran or other content is signed.
    anchored = any(
        isinstance(c, ContentToolUse)
        or (
            isinstance(c, ContentReasoning)
            and c.redacted
            and gemini_anchor_call_id(c) is None
        )
        for c in converted
    )
    content_parts: list[Content] = []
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


def _image_part(image: ContentImage) -> dict[str, Any] | None:
    try:
        data, mime_type = inline_media_data(image.image, expected_kind="image")
    except ValueError as ex:
        _warn_not_sent(image, str(ex))
        return None
    return {
        "inlineData": {"mimeType": mime_type, "data": base64.b64encode(data).decode()}
    }


def _is_native_signature(reasoning: ContentReasoning) -> bool:
    """Whether Gemini's reasoning is a signature as the `google` provider reads it.

    Proxies such as OpenRouter and LiteLLM keep their own record of it with the
    reasoning, and need that back.
    """
    return (
        reasoning.redacted
        and reasoning.signature is None
        and (reasoning.internal is None or isinstance(reasoning.internal, dict))
    )


def _server_tool_parts(tool_use: ContentToolUse) -> list[Any]:
    """The parts Gemini sent for a server tool call. Another provider's has none.

    They have the arguments and result a filter gave the call. A call with another
    edit, which they can't have, is left out.
    """
    parts = server_tool_parts(tool_use)
    if parts is None:
        _warn_not_sent(tool_use)
        return []
    read = parts_to_inspect_content([google_part(part) for part in parts]).content
    if not (
        len(read) == 1
        and isinstance(read[0], ContentToolUse)
        and all(
            getattr(read[0], field) == getattr(tool_use, field)
            for field in ("tool_type", "id", "name", "error")
        )
    ):
        _warn_not_sent(tool_use, "a filter edited it")
        return []
    return [_standard_signature(part) for part in parts]


def _standard_signature(part: Any) -> Any:
    """The part with its signature as standard base64, which some clients require.

    The SDK, which wrote the part, spells it as URL-safe base64.
    """
    signature = part.get("thoughtSignature") if isinstance(part, dict) else None
    decoded = decode_base64(signature) if isinstance(signature, str) else None
    if decoded is None:
        return part
    return {**part, "thoughtSignature": signature_text(decoded)}


def _images_to_send(contents: list[Content], from_gemini: bool) -> list[Content]:
    """The content without the images that a client doesn't get.

    Those are drafts and, in a reply `from_gemini`, images without a signature
    that Gemini didn't send so (`is_unsigned_final`).
    """
    kept: list[Content] = []
    for c in contents:
        if isinstance(c, ContentImage):
            if is_gemini_thought(c):
                continue
            signed = bool(kept) and is_media_signature(kept[-1])
            if from_gemini and not signed and not is_unsigned_final(c):
                _warn_not_sent(c, "it is a draft, or a filter added or changed it")
                continue
        kept.append(c)
    return kept


def _warn_not_sent(content: Content, reason: str | None = None) -> None:
    logger.warning(
        f"The Google agent bridge can't send {content.type} content to its client"
        + (f": {reason}" if reason else "."),
    )


def gemini_response_from_output(
    output: ModelOutput, model_name: str, *, from_gemini: bool = False
) -> dict[str, Any]:
    """The Gemini response for `output`.

    The first call carries the one signature the response hands over, and the
    same reasoning is embedded as a text part (`reasoning_to_think_tag`): that
    of the call's own anchor, or none (`gemini_first_call_signature`). A
    response without calls embeds its last signed reasoning. Each call
    carries its id, which a scaffold that keeps it (Gemini CLI) sends back
    with the call and its response.

    In a response with an image Gemini signed, each text, image and call has its
    own signature instead, which Gemini requires back. An image `from_gemini` that
    has no signature is left out unless Gemini sent it so (`is_unsigned_final`).
    A Gemini server tool call is the parts Gemini sent.
    Thoughts are left out. So is content with no Gemini form, with a warning.
    """
    parts: list[dict[str, Any]] = []
    calls = output.message.tool_calls or []
    has_calls = bool(calls)
    working_reasoning_block = gemini_first_call_signature(output.message)
    # without a call, the reasoning goes before the content it came with
    reasoning_pos: int | None = 0

    calls_sent = 0
    call_positions: dict[str | None, deque[int]] = defaultdict(deque)
    for position, tc in enumerate(calls):
        call_positions[tc.id].append(position)

    def append_calls(end: int) -> None:
        nonlocal calls_sent
        for tc in calls[calls_sent:end]:
            if tc.function == "computer":
                name, args = gemini_action_from_tool_call(tc)
            else:
                name, args = tc.function, tc.arguments
            function_call: dict[str, Any] = {"name": name, "args": args}
            if tc.id:
                function_call = {"id": tc.id, **function_call}
            part: dict[str, Any] = {"functionCall": function_call}
            anchor = anchors.get(tc.id)
            if anchor is not None and gemini_anchor_fits(anchor, tc):
                part["thoughtSignature"] = _encode_thought_signature(anchor.reasoning)
            parts.append(part)
        calls_sent = end

    contents: Sequence[Content] = (
        [ContentText(text=output.message.content)]
        if isinstance(output.message.content, str)
        else output.message.content
    )
    contents = _images_to_send(place_signatures(contents), from_gemini)
    # Without its image, Gemini rejects a signed caption that follows a call
    signed_in_place = any(map(is_media_signature, contents))
    # the signatures of the calls beside a signed image
    anchors: dict[str, ContentReasoning] = {}
    if signed_in_place:
        shared_ids = gemini_shared_call_ids(output.message)
        for c in contents:
            if isinstance(c, ContentReasoning) and c.reasoning:
                call_id = gemini_anchor_call_id(c)
                if call_id is not None and call_id not in shared_ids:
                    anchors[call_id] = c
    part_signature: str | None = None
    for i, c in enumerate(contents):
        match c:
            case ContentText():
                signature, part_signature = part_signature, None
                text_part: dict[str, Any] = {"text": c.text}
                if signature is not None:
                    text_part["thoughtSignature"] = _encode_thought_signature(signature)
                if (
                    signed_in_place
                    and parts
                    and "text" in parts[-1]
                    and not ("thoughtSignature" in parts[-1] and signature is not None)
                ):
                    # Gemini CLI joins texts and keeps only the first one's signature
                    before = parts.pop()
                    text_part = {**before, **text_part, "text": before["text"] + c.text}
                if text_part["text"] or "thoughtSignature" in text_part:
                    parts.append(text_part)
            case ContentReasoning():
                call_id = gemini_anchor_call_id(c)
                positions = call_positions[call_id]
                while positions and positions[0] < calls_sent:
                    positions.popleft()
                following = contents[i + 1] if i + 1 < len(contents) else None
                if positions:
                    # the call goes where the model made it, after any that a
                    # filter put before it
                    append_calls(positions[0] + 1)
                elif not c.redacted or not c.reasoning or call_id is not None:
                    pass
                elif is_media_signature(c) or (
                    signed_in_place and isinstance(following, ContentText)
                ):
                    part_signature = c.reasoning
                elif not has_calls:
                    working_reasoning_block = c
                    reasoning_pos = len(parts)
            case ContentImage():
                signature, part_signature = part_signature, None
                if (image := _image_part(c)) is None:
                    continue
                if signature is not None:
                    image["thoughtSignature"] = _encode_thought_signature(signature)
                parts.append(image)
            case ContentToolUse():
                parts.extend(_server_tool_parts(c))
            case ContentAudio() | ContentVideo() | ContentDocument() | ContentData():
                part_signature = None
                _warn_not_sent(c)
            case _:
                assert_never(c)
    append_calls(len(calls))

    if not has_calls and signed_in_place:
        # each part has its own signature, so this is of a text a filter removed
        working_reasoning_block = None

    # Embed reasoning as a <think> tag text part so it survives the CLI's history
    # reconstruction (which strips API-level thoughtSignature but preserves text).
    if working_reasoning_block is not None:
        think_tag = reasoning_to_think_tag(working_reasoning_block)
        first_call = next((i for i, p in enumerate(parts) if "functionCall" in p), None)
        if first_call is None:
            if from_gemini and _is_native_signature(working_reasoning_block):
                # the client shows the embedded text, so leave out the thought
                marked = working_reasoning_block.model_copy(update={"summary": None})
                mark_gemini_only(marked)
                think_tag = reasoning_to_think_tag(marked)
            # a signature with no content after it goes with the text before it
            if reasoning_pos == len(parts) and parts and "text" in parts[-1]:
                reasoning_pos -= 1
        else:
            parts[first_call]["thoughtSignature"] = _encode_thought_signature(
                working_reasoning_block.reasoning
            )
            # Gemini CLI would join the tag to a signed text next to it
            places = (*range(first_call, len(parts) + 1), *range(first_call))
            reasoning_pos = next(
                (
                    place
                    for place in places
                    if not any(
                        "text" in p and "thoughtSignature" in p
                        for p in parts[max(place - 1, 0) : place + 1]
                    )
                ),
                None,
            )
        if reasoning_pos is not None:
            parts.insert(reasoning_pos, {"text": think_tag})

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
        and ("thoughtSignature" in p or not p["text"].strip().startswith("<think"))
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
