import inspect
import json
import warnings
from collections import Counter, deque
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from functools import partial
from logging import getLogger
from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Callable,
    Collection,
    Iterator,
    Literal,
    Mapping,
    NamedTuple,
    Sequence,
    cast,
)
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticSerializationError
from shortuuid import uuid
from typing_extensions import TypeIs

from inspect_ai._sentinel._agent_state import bridge_request
from inspect_ai._sentinel._sidecar._call import INSPECT_HEADERS
from inspect_ai._util._async import raise_unwrapped
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
)
from inspect_ai._util.exception import TerminateSampleError
from inspect_ai._util.images import materialize_media
from inspect_ai._util.json import json_equal, jsonable_python
from inspect_ai._util.logger import warn_once
from inspect_ai._util.url import data_uri_mime_type, is_data_uri
from inspect_ai.agent._bridge._approval import (
    MAX_CONSECUTIVE_REJECTIONS,
    apply_bridge_tool_approval,
    bridge_approval_scope,
    terminate_for_repeated_rejections,
)
from inspect_ai.agent._bridge._errors import (
    CONTEXT_LENGTH_EXCEEDED_MESSAGE,
    BridgeContextLengthError,
    BridgePolicyError,
    ResponseFilterError,
)
from inspect_ai.agent._bridge._sentinel import (
    Produced,
    handed_targets,
    history_ids,
    same_value,
    sentinel_tool_results,
)
from inspect_ai.agent._bridge.types import AgentBridge, message_json_hash
from inspect_ai.model._agent_message import validate_agent_message
from inspect_ai.model._assistant_internal import (
    forget_tool_call,
    hand_tool_call,
    has_pending_assistant_work,
)
from inspect_ai.model._call_tools import get_tools_info, repeated_call_ids
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import (
    GenerateConfig,
    ResponseSchema,
    active_generate_config,
)
from inspect_ai.model._message_ids import (
    canonical_tool_arguments,
    content_hash,
    edit_id,
    with_edited_id,
)
from inspect_ai.model._model import (
    GenerateFilter,
    GenerateInput,
    Model,
    ModelEventSink,
    ModelGenerateFilter,
    ModelName,
    ModelRefusalError,
    ModelResolver,
    ModelResponseFilter,
    _check_limits_before_dispatch,
    _StartingModelEventSink,
    active_model,
    collect_model_events,
    get_model,
    model_roles,
    observe_generations,
    requested_model,
    use_model_event_sink,
)
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._providers._google_reasoning import (
    gemini_anchor_fits,
    gemini_anchor_function,
    gemini_anchors_with_functions,
    gemini_shared_call_ids,
)
from inspect_ai.model._tool_search_policy import tool_search_tools_policy
from inspect_ai.tool._tool import Tool
from inspect_ai.tool._tool_call import ToolCall
from inspect_ai.tool._tool_choice import ToolChoice, ToolFunction
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.tool._tool_util import tool_to_tool_info
from inspect_ai.tool._tools._code_execution import CodeExecutionProviders
from inspect_ai.tool._tools._web_search._web_search import (
    WebSearchProviders,
    _normalize_config,
)
from inspect_ai.util._json import JSONSchema
from inspect_ai.util._limit import LimitExceededError, first_or_combined_limit
from inspect_ai.util._span import current_agent_span_id, current_span_id

if TYPE_CHECKING:
    from inspect_ai.event._model import ModelEvent

from .context import (
    _UNKNOWN_CONTEXT,
    _UTILITY_CONTEXT,
    agent_bridge_context_scope,
    bridged_request_scope,
    set_agent_bridge_context,
)

# Generation-tuning fields a scaffold may set on a bridged request that describe
# *how* the underlying model generates. These are the Inspect model's province
# (the scaffold computes them for its assumed --model, not the model actually
# serving the request), so by default the bridge drops them and lets the model
# config / provider defaults govern generation. Structural fields the scaffold
# legitimately controls (system_message, stop_seqs, response_schema,
# parallel_tool_calls, seed, extra_body/headers) are deliberately NOT listed here.
_GENERATION_PARAM_FIELDS: tuple[str, ...] = (
    "max_tokens",
    "temperature",
    "top_p",
    "top_k",
    "frequency_penalty",
    "presence_penalty",
    "num_choices",
    "logprobs",
    "top_logprobs",
    "prompt_logprobs",
    "logit_bias",
    "effort",
    "reasoning_effort",
    "reasoning_tokens",
    "reasoning_summary",
    "reasoning_mode",
    "verbosity",
)


def clear_generation_params(config: GenerateConfig) -> None:
    """Clear generation-tuning params from a bridged request config (in place).

    Used when a bridge is configured not to forward client generation parameters
    (the default): the dropped fields then fall back to the resolved Inspect model
    config and provider defaults during ``resolve_generate_config``.
    """
    for field in _GENERATION_PARAM_FIELDS:
        setattr(config, field, None)


def validate_client_config(config: GenerateConfig) -> None:
    """Re-validate a config built from a client request, raising on bad values.

    The `generate_config_from_*` extractors assign request values straight onto
    `GenerateConfig`, and pydantic does not validate on assignment, so a client
    can put any value into a typed field. That value is legal in memory, is
    serialized into the `ModelEvent`, and then fails `model_validate` when the
    event is READ back -- which is not a per-event failure: it aborts the read of
    the whole sample transcript (`inspect ctl sample events` returns 500, and any
    log reader hits the same `ValidationError`). One bad request field therefore
    costs the entire sample's transcript.

    Reachable without any bridge configuration: `stop_seqs` and `seed` are not
    generation params, so `stop_sequences: 5` or `seed: "x"` poisons the event
    even when the bridge is dropping generation params. Forwarding them widens it
    to `effort`, `temperature` and the rest.

    Raising `BridgePolicyError` makes the bridge answer 400, which is what the
    real provider APIs answer for these values -- so the client sees the same
    rejection it would have seen unbridged, rather than a 200 whose transcript
    cannot be read afterwards.
    """
    try:
        GenerateConfig.model_validate(config.model_dump(mode="json", warnings=False))
    except PydanticSerializationError as ex:
        # The dump half can fail too, and its escape is worse than a bad value: the
        # sandbox path logs a traceback and forwards status `None`, the in-process
        # path raises into the SDK caller. Unreachable from a real JSON body, but the
        # in-process Anthropic patch merges `options.extra_json` into `json_data`
        # before SDK serialization, so a scaffold can put a live Python object here.
        raise BridgePolicyError(
            f"generation parameter in bridged request is not serializable ({ex})"
        ) from ex
    except ValidationError as ex:
        raise BridgePolicyError(
            "invalid generation parameter in bridged request "
            f"({_validation_error_details(ex)})"
        ) from ex


def _validation_error_details(ex: ValidationError, prefix: str = "") -> str:
    """Render a `ValidationError` as `loc: msg` pairs for a client-facing 400.

    A top-level type failure (e.g. validating a plain string against a model)
    has an empty `loc`; the path segment (and the prefix's trailing joiner) is
    omitted then, rather than rendered as a dangling `:` separator.
    """
    details: list[str] = []
    for err in ex.errors():
        path = (prefix + ".".join(str(p) for p in err["loc"])).rstrip(".")
        details.append(f"{path}: {err['msg']}" if path else err["msg"])
    return "; ".join(details)


# schema-valued positions `JSONSchema` models, i.e. where a nested schema (or a
# collection of them) lives rather than arbitrary client JSON. `default`, `enum`
# and `examples` hold client values that can themselves be objects with
# schema-looking keys, so they are deliberately not walked.
_NESTED_SCHEMA_FIELDS = ("items", "additionalProperties")
_NESTED_SCHEMA_COLLECTIONS = ("properties", "anyOf")

# annotations rather than constraints: dropping them costs the request nothing,
# and `title` in particular is on every field of a pydantic-generated schema, so
# reporting it would fire the warning for schemas that lost nothing at all.
_ANNOTATIVE_SCHEMA_KEYWORDS = frozenset(
    {"title", "$schema", "$id", "$comment", "deprecated", "readOnly", "writeOnly"}
)


def _unmodelled_schema_keywords(schema: Any) -> set[str]:
    """Collect keywords in a client schema that `JSONSchema` does not model.

    `JSONSchema` keeps a keyword it lacks a field for as an extra field rather
    than rejecting it, and `json_schema_dump` leaves extra fields out unless
    asked, so the keyword is dropped from what most providers send.
    Walks the nested schema positions `JSONSchema` itself models; keys under
    `properties` are client-chosen property names rather than keywords, so only
    their values are inspected. Purely annotative keywords are not reported --
    only ones whose loss actually weakens what the model is asked for.
    """
    if not isinstance(schema, dict):
        return set()

    dropped = {
        key
        for key in schema
        if key not in JSONSchema.model_fields and key not in _ANNOTATIVE_SCHEMA_KEYWORDS
    }

    for field in _NESTED_SCHEMA_FIELDS:
        dropped |= _unmodelled_schema_keywords(schema.get(field))
    for field in _NESTED_SCHEMA_COLLECTIONS:
        nested = schema.get(field)
        values = (
            nested.values()
            if isinstance(nested, dict)
            else nested
            if isinstance(nested, list)
            else ()
        )
        for value in values:
            dropped |= _unmodelled_schema_keywords(value)

    return dropped


def client_json_schema(
    schema: Any, dialect_field: str, *, dialect_keywords: frozenset[str] = frozenset()
) -> JSONSchema:
    """Parse a client-supplied JSON Schema, answering 400 rather than escaping.

    `schema` is deliberately `Any`, not `dict`: a non-dict client value is
    in-contract and must reach `model_validate` to produce the 400 -- callers
    must not pre-enforce dict-ness.

    `JSONSchema.model_validate` raises `ValidationError`, and an uncaught one here
    is worse than the bad value that caused it: `provider_error_payload` reports
    `status: None`, which the sandbox service treats as a translation failure --
    traceback in the log, no status for the client. That is the same unreadable
    outcome `validate_client_config` exists to prevent, so route it to the same 400.

    Keywords `JSONSchema` does not model are dropped rather than rejected, so the
    served model is constrained more weakly than the client asked. That is not an
    edge case: pydantic emits `$defs`/`$ref` for any nested model or enum, and a
    dropped `$ref` leaves the property an empty schema (`{}`) while it stays
    `required`. Dropping beats a 400 here -- the real API accepts these keywords,
    so rejecting would be a regression against talking to it unbridged -- but the
    warning is what makes it diagnosable, since the client otherwise just sees a
    response that fails its own validation.

    Pass `dialect_keywords` when the input is not standard JSON Schema (e.g.
    Gemini's OpenAPI-style `responseSchema`): keywords native to that dialect
    appear on routine requests, so a JSON Schema-phrased warning about them
    would misread the request as degraded. Keywords outside the set still warn
    -- a dropped constraint the dialect shares with JSON Schema (e.g.
    `minItems`) weakens the request just as much there.
    """
    if dropped := _unmodelled_schema_keywords(schema) - dialect_keywords:
        warn_once(
            logger,
            f"The bridged request's {dialect_field} uses JSON Schema keywords "
            f"Inspect does not model ({', '.join(sorted(dropped))}); they have "
            "been dropped, so the model is constrained more weakly than the "
            "request asked. A dropped '$ref' in particular leaves that property "
            "unconstrained.",
        )
    try:
        return JSONSchema.model_validate(schema)
    except ValidationError as ex:
        raise BridgePolicyError(
            "invalid response schema in bridged request "
            f"({dialect_field}: {_validation_error_details(ex)})"
        ) from ex


def client_response_schema(
    *,
    name: Any,
    json_schema: JSONSchema,
    dialect_field: str,
    description: Any = None,
    strict: Any = None,
) -> ResponseSchema:
    """Construct a `ResponseSchema` from client-supplied fields, answering 400.

    `ResponseSchema` validates on construction, so a non-string `name` or
    `description` (or a non-bool `strict`) read straight off the client request
    escapes as a raw `ValidationError` -- the same status-less failure
    `client_json_schema` exists to prevent for the sibling `schema` field. Route
    it to the same 400 the real API answers.
    """
    try:
        return ResponseSchema(
            name=name, json_schema=json_schema, description=description, strict=strict
        )
    except ValidationError as ex:
        raise BridgePolicyError(
            "invalid response schema in bridged request "
            f"({_validation_error_details(ex, f'{dialect_field}.')})"
        ) from ex


def client_request_object(value: Any, dialect_field: str) -> dict[str, Any] | None:
    """Require a client request field to be a JSON object (or absent).

    A non-dict container dereferenced with `.get` escapes as a raw
    `AttributeError` -- the same status-less failure `client_json_schema`
    prevents for the leaf values inside it -- so answer the 400 the real APIs
    give for a mistyped container.
    """
    if value is None or isinstance(value, dict):
        return value
    raise BridgePolicyError(
        f"invalid request field in bridged request ({dialect_field}: input "
        f"should be an object, got {type(value).__name__})"
    )


def client_request_string(value: Any, dialect_field: str) -> str:
    """Require a client request field to be a string.

    Guards leaf values that feed unvalidated dataclasses such as `ToolFunction`:
    a non-string tool name is legal in memory, serializes into the `ModelEvent`,
    and then fails transcript read-back for the whole sample (a failure
    `validate_client_config` cannot backstop, since `tool_choice` is not on
    `GenerateConfig`). A missing one used to escape as a status-less `KeyError`.
    Answer the 400 the real APIs give instead.
    """
    if isinstance(value, str):
        return value
    raise BridgePolicyError(
        f"invalid request field in bridged request ({dialect_field}: input "
        f"should be a string, got {type(value).__name__})"
    )


def tool_choice_from_openai_string(value: str, dialect_field: str) -> ToolChoice:
    """Map an OpenAI string-form `tool_choice` (`auto`/`none`/`required`) to Inspect's.

    Shared by the Chat Completions and Responses dialects, which accept the same
    string set, so the accepted values and the 400 wording cannot drift apart.
    Callers handle the object form; any other string answers 400.
    """
    match value:
        case "auto":
            return "auto"
        case "none":
            return "none"
        case "required":
            return "any"
        case invalid:
            raise BridgePolicyError(
                f"invalid request field in bridged request ({dialect_field}: expected "
                f"one of 'auto', 'none', 'required' or an object, got {invalid!r})"
            )


_bridge_model_generate: ContextVar[bool] = ContextVar(
    "_bridge_model_generate", default=False
)


@contextmanager
def bridge_model_generate() -> Iterator[None]:
    """Mark the enclosed block as a bridged model generation.

    Installed by `bridge_generate` around its `model.generate()` call so that
    consumers can recognise `ModelEvent`s originating from a bridged agent.
    """
    token = _bridge_model_generate.set(True)
    try:
        yield
    finally:
        _bridge_model_generate.reset(token)


def in_bridge_model_generate() -> bool:
    """Is the current model generation routed through the agent bridge?

    `True` while inside `bridge_generate`'s call to `model.generate()`. Because
    transcript subscriber callbacks fire synchronously in the emitting task's
    context, this is reliably `True` when a bridged `ModelEvent` is observed by
    a subscriber (e.g. the ACP live router) and `False` for ordinary
    react-style generation.

    Bridged scaffolds run their own tool calls, so no `ToolEvent` is emitted
    for them — tool calls live only on `ModelEvent.output.message.tool_calls`.
    Consumers that render tool calls use this to decide whether they must
    synthesize tool-call cards from the `ModelEvent` (rather than wait for a
    `ToolEvent` that will never arrive). The exception is a host tool a sandbox
    bridge runs for the scaffold (`bridged_tools`): Inspect records a
    `ToolEvent` for it, with the proposing call's id when the call was proposed.

    Covers every bridge configuration: in-process `agent_bridge()` and
    `sandbox_agent_bridge()`, with or without a `ModelEventSink`, since all
    route through `bridge_generate`.
    """
    return _bridge_model_generate.get()


def _is_model_filter(fn: GenerateFilter) -> TypeIs[ModelGenerateFilter]:
    """True when *fn* accepts a ``Model`` as its first parameter (new-style).

    Returns ``False`` for legacy filters whose first parameter is ``str``, and
    emits a deprecation warning for them. Not cached by ``id(fn)``: a freed
    filter's id can be reused by a filter of the other style.
    """
    sig = inspect.signature(fn)  # type: ignore[arg-type]
    first = next(iter(sig.parameters.values()), None)
    annotation = first.annotation if first is not None else None
    if annotation is str or (isinstance(annotation, str) and annotation == "str"):
        warnings.warn(
            "GenerateFilter with 'str' as the first parameter is "
            "deprecated. Update your filter to accept a 'Model' "
            "instance instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return False
    return True


async def _apply_response_filter(
    response_filter: ModelResponseFilter,
    model: Model,
    output: ModelOutput,
    generate_input: GenerateInput,
    on_filtered_output: Callable[[ModelOutput], None] | None = None,
    generated: Callable[[], Sequence[ModelOutput]] = list,
) -> ModelOutput:
    """Apply `response_filter` under the `ModelResponseFilter` contract.

    The copy is taken before the `try`, so a failure copying the output is not
    blamed on the filter. A returned output is re-validated because its models do
    not validate assignment, so values edited in place are otherwise unchecked.

    Exceptions are classified after unwrapping by hand, not with `inner_exception`,
    which follows `__context__` and can pick the exception already being handled.
    A group of only limits, terminations and refusals (e.g. concurrent judges
    through `collect()`) counts as its first leaf, or as the combined error of
    its limits when that leaf is a limit. A group mixing them with any other
    exception is a filter failure. Single-exception groups are unwrapped first only
    so that the `ResponseFilterError` message names the underlying exception.

    Only tool calls the filter changed have their arguments checked for JSON: a
    provider's own arguments (e.g. `parse_tool_call`'s YAML fallback yields dates)
    are not the filter's to answer for. A call is unchanged if its arguments equal
    (`json_equal`) those of the call with its id in the output or in a generation
    of the bridged model's client (`_same_client`, `_same_request_config`),
    whatever else of the message the filter edited.
    """
    candidate = output.model_copy(deep=True)
    # resolved before the filter runs, as it may change its config in place
    bridged_configs = (
        model._resolve_config(generate_input.config),
        model._resolve_config(None),
    )
    try:
        with collect_model_events() as filter_events:
            filtered = await response_filter(model, candidate, generate_input)
    except Exception as ex:
        control_flow = (LimitExceededError, TerminateSampleError, ModelRefusalError)
        inner: Exception = ex
        while isinstance(inner, ExceptionGroup) and len(inner.exceptions) == 1:
            inner = inner.exceptions[0]
        if isinstance(inner, ExceptionGroup):
            control, rest = inner.split(control_flow)
            if control is not None and rest is None:
                inner = cast(Exception, first_or_combined_limit(inner))
        if isinstance(inner, control_flow):
            raise_unwrapped(ex, inner)
        raise ResponseFilterError(f"{type(inner).__name__}: {inner}") from ex
    if filtered is None:
        return output
    if not isinstance(filtered, ModelOutput):
        raise ResponseFilterError(
            f"response_filter returned {type(filtered).__name__}, "
            "expected a ModelOutput or None"
        )
    try:
        # completion is excluded so validation re-derives it from the message
        filtered = ModelOutput.model_validate(
            filtered.model_dump(exclude={"completion"}, warnings=False)
        )
    except ValidationError as ex:
        raise ResponseFilterError(
            "response_filter returned an invalid ModelOutput: "
            f"{_validation_error_details(ex)}"
        ) from ex
    # only the bridged model's client: another client's output (another
    # model, or the same name at another endpoint or account) is rendered by
    # this model's dialect, so its provider items stay subject to the checks
    generations = [
        choice.message
        for generation in filter_events
        if _same_client(generation.model, model)
        and any(
            _same_request_config(generation.event.config, bridged)
            for bridged in bridged_configs
        )
        for choice in generation.event.output.choices
    ]
    provider_arguments: dict[str, list[dict[str, Any]]] = {}
    for message in [*(choice.message for choice in output.choices), *generations]:
        for call in message.tool_calls or []:
            provider_arguments.setdefault(call.id, []).append(call.arguments)
    try:
        # the one Any-typed field the dialect converters json.dumps
        for choice in filtered.choices:
            for call in choice.message.tool_calls or []:
                if not any(
                    json_equal(call.arguments, arguments)
                    for arguments in provider_arguments.get(call.id, [])
                ):
                    json.dumps(call.arguments)
    except (TypeError, ValueError, RecursionError) as ex:
        raise ResponseFilterError(
            "response_filter returned tool call arguments that are not "
            f"JSON-serializable: {ex}"
        ) from ex
    if not filtered.choices:
        raise ResponseFilterError(
            "response_filter returned a ModelOutput with no choices"
        )
    if output.choices and filtered.choices[0].message == output.choices[0].message:
        # the provider's completion can differ from message.text (e.g. Gemini
        # text continued across requests is joined with no separator)
        filtered.completion = output.completion
    _check_provider_owned_content(output, filtered, generations)
    _hold_signatures_in_place(output, filtered, generated())
    if on_filtered_output is not None:
        on_filtered_output(filtered)
    _settle_message_ids(output, filtered, generations)
    return filtered


def _hold_signatures_in_place(
    received: ModelOutput, output: ModelOutput, generated: Sequence[ModelOutput] = ()
) -> None:
    """Keep Google's thought signatures off calls their anchors don't name.

    Google replays an anchor's signature on the call it names
    (`gemini_function_call_id`), and any other signature (e.g. a signed text
    part's) on the part after it. The serializer gives a call no anchor names
    the signature still pending at the end of the content; with no anchor
    left, it takes the message for one logged before anchors and gives the
    first call the signature pending before it. So, when the output the filter
    received had anchors:

    - Anchors naming none of their message's calls (calls the filter removed
      or renamed), or only calls to another function (`gemini_anchor_fits`),
      are removed, so their signatures go on no other part.
    - A message with a call no anchor names (or more calls under an ID than
      anchors naming it) ends with an anchor without a signature, naming no
      call, so no signature is pending for that call.
    - Anchors naming an ID shared in the output the filter received or in a
      generation of the request (`generated`; `gemini_shared_call_ids`) lose
      their signatures, which can't be told apart by call: a filter keeping
      one of the calls leaves the ID unshared.
    """
    if not any(
        _anchor_call_id(part)
        for choice in received.choices
        if isinstance(choice.message.content, list)
        for part in choice.message.content
    ):
        return
    shared = {
        call_id
        for source in [received, *generated]
        for choice in source.choices
        for call_id in gemini_shared_call_ids(choice.message)
    }
    for choice in output.choices:
        message = choice.message
        if isinstance(message.content, str):
            continue
        calls: Counter[str] = Counter()
        fitting: set[tuple[str, str | None]] = set()
        for call in message.tool_calls or []:
            calls[call.id] += 1
            if call.type == "function":
                fitting.add((call.id, call.function))
        anchors: Counter[str] = Counter()
        content: list[Content] = []
        for part in message.content:
            call_id = _anchor_call_id(part)
            if call_id is not None:
                assert isinstance(part, ContentReasoning)
                if (call_id, gemini_anchor_function(part)) not in fitting:
                    continue
                anchors[call_id] += 1
                if call_id in shared:
                    part = part.model_copy(update={"reasoning": ""})
            content.append(part)
        if calls - anchors:
            content.append(
                ContentReasoning(
                    reasoning="",
                    redacted=True,
                    internal={"gemini_function_call_id": uuid()},
                )
            )
        message.content = content


def gemini_first_call_signature(
    message: ChatMessageAssistant,
) -> ContentReasoning | None:
    """The reasoning whose signature Google replays with the message's first call.

    The rule the Google provider serializer follows, which a filtered output is
    held to (`_hold_signatures_in_place`). When the message has reasoning
    anchors, the call takes the signature of the anchor naming it, and an
    anchor without a signature (an unsigned call), an anchor for another
    function (`gemini_anchor_fits`), an ID several calls or anchors share
    (`gemini_shared_call_ids`) or no anchor naming it means the call is
    unsigned: a signature that came with
    another part (a signed text part) is never a call's. A message without
    anchors (logged before them, or rebuilt from a scaffold's history) gives
    its last signature to its first call. None for no call or no signature.
    """
    calls = message.tool_calls or []
    if not calls:
        return None
    content = (
        []
        if isinstance(message.content, str)
        else gemini_anchors_with_functions(message) or message.content
    )
    if not any(_anchor_call_id(part) is not None for part in content):
        return next(
            (
                part
                for part in reversed(content)
                if isinstance(part, ContentReasoning)
                and part.redacted
                and part.reasoning
            ),
            None,
        )
    # the first call takes the first anchor naming its ID, unless it is shared
    if calls[0].id in gemini_shared_call_ids(message):
        return None
    anchor = next(
        (part for part in content if _anchor_call_id(part) == calls[0].id), None
    )
    if (
        isinstance(anchor, ContentReasoning)
        and anchor.reasoning
        and gemini_anchor_fits(anchor, calls[0])
    ):
        return anchor
    return None


def _anchor_call_id(content: Content) -> str | None:
    """The call a Google reasoning anchor names, or None for other content."""
    if isinstance(content, ContentReasoning) and isinstance(content.internal, dict):
        call_id = content.internal.get("gemini_function_call_id")
        if isinstance(call_id, str):
            return call_id
    return None


def _same_client(a: Model, b: Model) -> bool:
    """Whether `a` and `b` call the same provider model at the same endpoint and account.

    The endpoint is the one each client resolved (`ModelAPI._client_endpoint`),
    so an explicit default or environment base URL is the same endpoint as
    none. Provider arguments (`model_args`, e.g. an OpenAI organization or a
    cloud region) are part of the client. Generation config, which can also change
    the account (`extra_headers`), is checked by `_same_request_config`.
    """
    if a.api is b.api:
        return True
    return (
        type(a.api) is type(b.api)
        and a.api.model_name == b.api.model_name
        and a.api.api_key == b.api.api_key
        and a.model_args == b.model_args
        and _normalized_endpoint(a.api._client_endpoint())
        == _normalized_endpoint(b.api._client_endpoint())
    )


def _normalized_endpoint(url: str | None) -> str | None:
    """`url` with scheme and host lowercased, the scheme's default port and trailing slashes removed."""
    if url is None:
        return None
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    userinfo, _, _ = parts.netloc.rpartition("@")
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is not None and port != {"http": 80, "https": 443}.get(scheme):
        host = f"{host}:{port}"
    netloc = f"{userinfo}@{host}" if userinfo else host
    return urlunsplit((scheme, netloc, parts.path.rstrip("/"), parts.query, ""))


_CLIENT_NEUTRAL_CONFIG_FIELDS = frozenset(
    {
        # sampling
        "temperature",
        "top_p",
        "top_k",
        "seed",
        "stop_seqs",
        "frequency_penalty",
        "presence_penalty",
        "logit_bias",
        "best_of",
        "num_choices",
        # length and reasoning budget
        "max_tokens",
        "effort",
        "reasoning_effort",
        "reasoning_tokens",
        "verbosity",
        # what the model is sent or returns, not where the request goes
        "system_message",
        "parallel_tool_calls",
        "internal_tools",
        "max_tool_output",
        "cache_prompt",
        "response_schema",
        "logprobs",
        "top_logprobs",
        "prompt_logprobs",
        "reasoning_summary",
        "reasoning_history",
        # Inspect's own retries, timeouts and concurrency, never sent
        "max_retries",
        "max_transient_retries",
        "timeout",
        "attempt_timeout",
        "stream_idle_timeout",
        "max_connections",
        "adaptive_connections",
        "fail_on_refusal",
    }
)
"""`GenerateConfig` fields in which a generation may differ from the bridged request
and still be the bridged client's own (`_same_request_config`)."""


def _same_request_config(generation: GenerateConfig, bridged: GenerateConfig) -> bool:
    """Whether a generation's effective config is `bridged`, apart from neutral fields.

    `bridged` is the bridged model's effective config (its own and the eval's
    config merged in) for the bridged request, or for a call with no config
    (`model.generate(input)`, which runs under the model's configured account
    and leaves out what the agent sent). Only fields that cannot change the
    account, endpoint or model answering may differ
    (`_CLIENT_NEUTRAL_CONFIG_FIELDS`). Any other difference, e.g.
    `extra_headers` carrying another API key, `extra_body`, `fallback_models`,
    `batch` or `GenerateConfig.cache`, makes the generation another client's,
    as does a difference in a field added to `GenerateConfig` later.

    Headers Inspect adds to the call itself (`INSPECT_HEADERS`, e.g. a
    sidecar's `x-inspect-context`) are not compared; any other header is.

    An in-process agent's headers can route the bridged request to another
    tenant (e.g. `OpenAI-Organization`); a call with no config is then still
    taken as the bridged client's.
    """
    return json_equal(_client_config(generation), _client_config(bridged))


def _client_config(config: GenerateConfig) -> dict[str, Any]:
    """`config` as `_same_request_config` compares it."""
    compared = config.model_dump(exclude=set(_CLIENT_NEUTRAL_CONFIG_FIELDS))
    headers = {
        name: value
        for name, value in (config.extra_headers or {}).items()
        if name.lower() not in INSPECT_HEADERS
    }
    compared["extra_headers"] = headers or None
    return compared


def _is_unchanged(
    message: ChatMessage, messages: Sequence[ChatMessageAssistant]
) -> bool:
    """Whether `message` is one of `messages`, id and content alike.

    Metadata is not content (`ChatMessage.id`), so a filter may annotate the
    message. Other fields, provider-internal ones included, must be equal
    (`_json_equal_models`).
    """
    return any(
        message.id == m.id and _json_equal_models(message, m, exclude={"metadata"})
        for m in messages
    )


def _json_equal_models(
    a: BaseModel, b: BaseModel, exclude: set[str] | None = None
) -> bool:
    """Whether `a` and `b` are equal by `json_equal`, `exclude` aside.

    Pydantic equality takes `0` for `False`, which serialize differently, also in
    fields `content_hash` leaves out (e.g. `internal`).
    """
    return json_equal(a.model_dump(exclude=exclude), b.model_dump(exclude=exclude))


def _settle_message_ids(
    original: ModelOutput,
    filtered: ModelOutput,
    generations: Sequence[ChatMessageAssistant] = (),
) -> None:
    """Give each returned message an id: an edit of the original gets an id of its own.

    A message a generation of the bridged model made during the filter produced
    (`generations`), returned unchanged, is that generation's reply: it keeps
    its id, and with it the replay state recorded under it.

    A changed or new message replaces an original: the one whose server tool
    items it keeps (they are kept all or none, `_check_provider_owned_content`),
    else the one whose id it had, else the choice at its index. It gets an id
    derived from that original's and its own content (`with_edited_id`), so the
    same edit is the same message. An unchanged message keeps its id; one
    keeping server tool items takes their message's id.

    The exception is a message keeping the server tool items of an Anthropic
    turn that ended with server work still running. That work, and the code
    execution container to resume it, is replayed from state recorded under
    the turn's id, with no content item to find it by, so the message keeps the
    turn's id. A changed message that keeps no server tool items drops that
    work. Other replay state (completed server tool items, signed thinking,
    OpenAI items) is found by content, whatever the message id.
    """
    owners = {
        content.id: choice.message
        for choice in original.choices
        if isinstance(choice.message.content, list)
        for content in choice.message.content
        if isinstance(content, ContentToolUse)
    }
    original_messages = [choice.message for choice in original.choices]
    for index, choice in enumerate(filtered.choices):
        message = choice.message
        if _is_unchanged(message, generations):
            continue
        kept_owners = (
            [
                owners[content.id]
                for content in message.content
                if isinstance(content, ContentToolUse)
            ]
            if isinstance(message.content, list)
            else []
        )
        if len({owner.id for owner in kept_owners}) > 1:
            raise ResponseFilterError(
                "response_filter combined server tool items from different "
                "choices in one message"
            )
        if kept_owners:
            owner = kept_owners[0]
            if owner.id is None:
                continue
            if has_pending_assistant_work(owner.id):
                message.id = owner.id
            else:
                with_edited_id(owner, message, keep_provider_state=False)
        elif not any(_json_equal_models(message, m) for m in original_messages):
            source = next(
                (m for m in original_messages if m.id == message.id),
                original_messages[index] if index < len(original_messages) else None,
            )
            if source is not None:
                with_edited_id(source, message, keep_provider_state=False)


def _request_filter_edits(generated: ModelOutput, output: ModelOutput) -> ModelOutput:
    """Give a returned reply sharing a generated reply's id but not its content an edit id.

    The edit keeps the generated reply's provider state (Anthropic's pending
    server work and its container) when only its text changed, since its calls
    and server items are still the turn's, or when it keeps server tool items of
    the generated reply, as a response filter's reply does (`_settle_message_ids`).
    """
    sources: dict[str | None, ChatMessageAssistant] = {
        choice.message.id: choice.message
        for choice in generated.choices
        if choice.message.id is not None
    }
    choices = [
        choice.model_copy(
            update={
                "message": with_edited_id(
                    source,
                    choice.message.model_copy(),
                    keep_provider_state=_keeps_provider_state(source, choice.message),
                )
            }
        )
        if (source := sources.get(choice.message.id)) is not None
        and content_hash(source) != content_hash(choice.message)
        else choice
        for choice in output.choices
    ]
    # unchanged, the reply is still the generation's own (the sentinel's tool
    # steps tell its producer by the object)
    if all(new is old for new, old in zip(choices, output.choices)):
        return output
    return output.model_copy(update={"choices": choices})


def _keeps_provider_state(source: ChatMessageAssistant, edited: ChatMessage) -> bool:
    def items(message: ChatMessage) -> list[Content]:
        return [] if isinstance(message.content, str) else message.content

    def without_text(message: ChatMessageAssistant) -> ChatMessageAssistant:
        return message.model_copy(
            update={
                "content": [
                    item for item in items(message) if not isinstance(item, ContentText)
                ]
            }
        )

    if not isinstance(edited, ChatMessageAssistant):
        return False
    source_rest, edited_rest = without_text(source), without_text(edited)
    server_ids = {
        item.id for item in items(source_rest) if isinstance(item, ContentToolUse)
    }
    # Pydantic equality takes 0 for False, which serialize differently
    return (
        source_rest.content == edited_rest.content
        and source.tool_calls == edited.tool_calls
        and content_hash(source_rest) == content_hash(edited_rest)
    ) or any(
        isinstance(item, ContentToolUse) and item.id in server_ids
        for item in items(edited)
    )


def _selected_generated_message_id(
    generated: ModelOutput | None, output: ModelOutput
) -> str | None:
    """Identify the generated choice selected by a response filter before approval.

    A text edit gives the selected reply an id derived from its source choice.
    Approval may edit the reply again, so recover the source while this id is
    still available. Ambiguous or synthetic choices have no known source.
    """
    if generated is None or output.message.id is None:
        return None
    selected_id = output.message.id
    exact = [
        choice.message.id
        for choice in generated.choices
        if choice.message.id == selected_id
    ]
    if exact:
        return exact[0] if len(exact) == 1 else None
    selected_content = content_hash(output.message)
    matches = [
        choice.message.id
        for choice in generated.choices
        if choice.message.id is not None
        and (
            choice.message.id == selected_id
            or edit_id(choice.message.id, selected_content) == selected_id
        )
    ]
    return matches[0] if len(matches) == 1 else None


def _verified_generated_calls(
    generated: ModelOutput, filtered: ModelOutput
) -> list[bool]:
    """Match each returned call to one recorded call before ID settlement."""
    calls = filtered.message.tool_calls or []
    source_id = _selected_generated_message_id(generated, filtered)
    if source_id is None:
        return [False] * len(calls)
    sources = [
        choice.message for choice in generated.choices if choice.message.id == source_id
    ]
    if len(sources) != 1:
        return [False] * len(calls)

    def key(call: ToolCall) -> tuple[str, str, str]:
        return (
            call.id,
            call.function,
            canonical_tool_arguments(call.arguments),
        )

    generated_counts = Counter(
        key(call)
        for choice in generated.choices
        for call in choice.message.tool_calls or []
    )
    filtered_counts = Counter(key(call) for call in calls)
    source_keys = {key(call) for call in sources[0].tool_calls or []}
    return [
        key(call) in source_keys
        and generated_counts[key(call)] == 1
        and filtered_counts[key(call)] == 1
        for call in calls
    ]


def _check_provider_owned_content(
    original: ModelOutput,
    filtered: ModelOutput,
    generations: Sequence[ChatMessageAssistant] = (),
) -> None:
    """Reject edits a dialect would silently undo when rendering for the agent.

    Dialects replay provider artifacts by identity rather than from the edited
    values: Anthropic replays signed thinking by its `reasoning`, and server
    tool blocks as whole recorded spans (a span can cover several
    `ContentToolUse` items). So reasoning and server tool items may only be
    kept unchanged or removed, and server tool items are kept all or none. A
    call keeping an original id keeps its function (one of the functions of
    the calls under that id, as parallel calls can share one), as a sentinel
    or approval `modify` must: a call to another function is a new call. (The
    providers replay a call's by-id state only with a call to the function it
    was recorded for, so a call changed by another route replays from itself.)
    A message a generation of the bridged model made during the filter produced, returned
    unchanged (`generations`), is the provider's own and renders as such.
    """
    original_content = [
        content
        for choice in original.choices
        if isinstance(choice.message.content, list)
        for content in choice.message.content
    ]
    original_tool_uses = {
        c.id: c for c in original_content if isinstance(c, ContentToolUse)
    }
    original_reasoning = [
        c for c in original_content if isinstance(c, ContentReasoning)
    ]
    original_functions: dict[str, list[str]] = {}
    for choice in original.choices:
        for call in choice.message.tool_calls or []:
            original_functions.setdefault(call.id, []).append(call.function)
    kept_tool_uses: set[str] = set()
    for choice in filtered.choices:
        if _is_unchanged(choice.message, generations):
            continue
        for call in choice.message.tool_calls or []:
            functions = original_functions.get(call.id)
            if functions is not None and call.function not in functions:
                raise ResponseFilterError(
                    f"response_filter changed the function of tool call '{call.id}' "
                    f"from '{' or '.join(dict.fromkeys(functions))}' to "
                    f"'{call.function}'; give a call to a different function a new id"
                )
        if not isinstance(choice.message.content, list):
            continue
        for content in choice.message.content:
            if isinstance(content, ContentToolUse):
                kept = original_tool_uses.get(content.id)
                if kept is None or not _json_equal_models(kept, content):
                    raise ResponseFilterError(
                        f"response_filter edited or added server tool use '{content.id}'; "
                        "server tool items can only be kept unchanged or removed"
                    )
                kept_tool_uses.add(content.id)
            elif isinstance(content, ContentReasoning):
                if not any(_json_equal_models(content, r) for r in original_reasoning):
                    raise ResponseFilterError(
                        "response_filter edited or added reasoning content; "
                        "reasoning can only be kept unchanged or removed"
                    )
    if kept_tool_uses and kept_tool_uses != original_tool_uses.keys():
        raise ResponseFilterError(
            "response_filter removed some server tool items but kept others; "
            "keep all of them or none"
        )


def _operator_message_key(message: ChatMessageUser) -> str:
    """Content key for an operator user message (identity- and source-independent).

    Hashes the message with ``id`` and ``source`` cleared so the key depends only
    on the content the scaffold replays identically across turns — independent of
    the per-instance ``id`` and of whether the source has been restored yet. Uses
    the same ``message_json_hash`` the bridge uses elsewhere.
    """
    keyed = message.model_copy(update={"id": None, "source": None})
    return message_json_hash(json.dumps(jsonable_python(keyed)))


def _restore_operator_message_source(
    bridge: AgentBridge, input: list[ChatMessage]
) -> None:
    """Restore ``source="operator"`` on operator messages re-entering via a bridge.

    A bridged scaffold (claude_code, codex, …) round-trips operator interventions
    through its own conversation store, so an operator message comes back as a
    plain ``ChatMessageUser`` (``source=None``) — losing the provenance the ACP
    transport stamped at submit time. We restore it here, at the single
    ``bridge_generate`` chokepoint shared by every bridged agent, mutating the
    messages in place so the restored source persists in BOTH the recorded
    ``ModelEvent`` input and ``bridge.state.messages`` (and thus the eval log and
    the ACP TUI).

    The signal is entirely on the ``bridge`` object — the only thing reliably
    threaded into ``bridge_generate`` for both in-process and sandbox bridges. The
    scaffold calls :meth:`AgentBridge.note_operator_message` when it injects an
    operator message (incrementing ``_pending_operator``); we never reach into the
    ACP transport or the agent channel.

    Two parts:

    - **First recognition** (positional): when an injection is pending, the
      operator turn is the LATEST user message (queued sends coalesce into one).
      Stamp it, record its content key, and consume all pending. Positional
      recognition is robust to the scaffold reformatting the content on re-emit
      (multiblock / coalescing / whitespace) — we never match the originally
      submitted text.
    - **Carry-forward** (re-recognition): the round-trip drops ``source`` every
      turn, and the final logged conversation is taken from a later turn where the
      operator sits mid-history. So on every turn we re-stamp any user message
      whose content key was recorded. This keys on the bridge's own stable
      content hash (reconstructed-to-reconstructed, stable because the scaffold
      replays a past turn identically) — the same content-stability the bridge's
      id allocation already relies on. Skipped (no hashing) when no operator has
      ever been seen.
    """
    # carry-forward: re-stamp previously-recognized operators
    if bridge._operator_keys:
        for message in input:
            if (
                isinstance(message, ChatMessageUser)
                and message.source != "operator"
                and _operator_message_key(message) in bridge._operator_keys
            ):
                message.source = "operator"

    # first recognition: stamp the latest user message and consume all pending.
    # Stop at the latest user message regardless of its source: if carry-forward
    # already stamped it (operator re-sent identical content), there is nothing
    # new to stamp — falling through to an earlier turn would wrongly stamp the
    # task.
    if bridge._pending_operator > 0:
        for message in reversed(input):
            if isinstance(message, ChatMessageUser):
                if message.source != "operator":
                    bridge._operator_keys.add(_operator_message_key(message))
                    message.source = "operator"
                break
        bridge._pending_operator = 0


def _routing_context(
    routing: "BridgeModelResolution | None",
) -> AbstractContextManager[None]:
    # a fresh context manager per attempt: a @contextmanager object is single-use
    return requested_model(routing.requested) if routing else nullcontext()


def withhold_client_request_settings(
    bridge: AgentBridge, config: GenerateConfig, eval_values: dict[str, Any]
) -> None:
    """Remove the request fields the eval's configuration governs (in place).

    These fields change billing, provider-side storage or context truncation, so
    they are the eval author's decision, not the bridged agent's. `eval_values`
    maps each such field of the client's API to the value the eval's
    configuration gives it. The
    fields are removed from `config.extra_body`, so the eval's `GenerateConfig` or
    the provider's model args govern them. A client value that differs from the
    eval's is logged once per field per bridge, since the client cannot otherwise
    tell that it was ignored.
    """
    if config.extra_body is None:
        return
    for field, eval_value in eval_values.items():
        warn_ignored_client_setting(
            bridge,
            field,
            config.extra_body.pop(field, None),
            eval_value,
            "set it with GenerateConfig extra_body or a provider model arg",
        )
    if not config.extra_body:
        config.extra_body = None


def drop_client_extra_body_for_google(model: Model, config: GenerateConfig) -> None:
    """Drop foreign dialect `extra_body` fields before calling a Google model.

    Non-Google bridge dialects copy dialect-specific client fields (such as
    `metadata` or `prompt_cache_key`) into `config.extra_body`. Because the
    Google provider forwards `extra_body` into `GenerateContentRequest`, those
    fields fail with HTTP 400. Clearing them before `resolve_generate_config()`
    preserves any `extra_body` configured by the eval.
    """
    if config.extra_body is None:
        return
    try:
        from inspect_ai.model._providers.google import GoogleGenAIAPI
    except Exception:
        return
    if isinstance(model.api, GoogleGenAIAPI):
        config.extra_body = None


def warn_ignored_client_setting(
    bridge: AgentBridge | None,
    setting: str,
    client_value: Any,
    eval_value: Any,
    how_to_set: str,
) -> None:
    """Warn, once per setting per bridge, that the client's value was ignored.

    Nothing is logged when the client sent no value or the eval's value is the
    same, or when there is no bridge (a caller converting declarations it only
    observes). `how_to_set` tells the eval author where the setting is
    configured.
    """
    if (
        bridge is None
        or client_value is None
        or client_value == eval_value
        or setting in bridge._warned_request_settings
    ):
        return
    bridge._warned_request_settings.add(setting)
    logger.warning(
        f"The agent bridge ignored the agent's {setting}={client_value!r}: "
        f"the eval's configuration governs {setting} ({how_to_set})."
    )


def client_tool_options(tool_param: Mapping[str, Any], *keys: str) -> dict[str, Any]:
    """The options a client set on a provider tool declaration, without `keys`."""
    return {
        key: value
        for key, value in tool_param.items()
        if key not in keys and value is not None
    }


ToolOptionNarrowing = Callable[[Any, Any], Any]
"""Given the eval's value (or `None`) and the client's, the narrower value, or `None`."""


def eval_tool_options(
    bridge: AgentBridge | None,
    setting: str,
    client_options: dict[str, Any],
    eval_options: dict[str, Any],
    how_to_set: str,
    defaults: Mapping[str, Any] | None = None,
    narrowing: Mapping[str, ToolOptionNarrowing] | None = None,
    client_settable: Collection[str] = (),
) -> dict[str, Any]:
    """The options to use for a provider tool the client declared.

    The eval's options govern. A client option is applied only when the eval
    leaves it unset and it is in `client_settable` (options that shape results
    without widening what the tool may reach), or when a `narrowing` for it
    yields a value, which it does only when the client asks for less than the
    eval allows (fewer searches, no live web access). Every other client option
    that differs from the eval's value, or from the provider default in
    `defaults` when the eval sets none, is ignored and warned about once per
    bridge (`warn_ignored_client_setting`).
    """
    options = dict(eval_options)
    ignored: dict[str, Any] = {}
    for key, value in client_options.items():
        current = options.get(key, (defaults or {}).get(key, None))
        if value == current:
            continue
        if key in client_settable and key not in eval_options:
            options[key] = value
            continue
        narrow = (narrowing or {}).get(key, None)
        narrowed = narrow(current, value) if narrow is not None else None
        if narrowed is not None:
            options[key] = narrowed
        else:
            ignored[key] = value
    warn_ignored_client_setting(bridge, setting, ignored or None, {}, how_to_set)
    return options


def narrow_max_uses(current: Any, value: Any) -> Any:
    """A client's lower cap on tool uses (Anthropic `max_uses`)."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        if current is None or (isinstance(current, int) and value < current):
            return value
    return None


def narrow_to_false(current: Any, value: Any) -> Any:
    """A client turning an enabled option off (OpenAI `external_web_access`)."""
    return False if value is False and current is not False else None


def _granted_discovered_tools(tools: list[Any], *, allow_remote_mcp: bool) -> list[Any]:
    # imported here: it needs the OpenAI SDK, which only the Responses encoder
    # that applies this policy requires
    from inspect_ai.agent._bridge.responses_impl import granted_discovered_tools

    return granted_discovered_tools(tools, allow_remote_mcp)


def granted_tool_search_tools(allow_remote_mcp: bool) -> AbstractContextManager[None]:
    """Serve only the granted tools of a tool search result, as bridged generations do.

    Bound to the grant, not the bridge, so a retained context keeps no bridge
    alive. The grant is part of the model-output cache key, so a cached answer
    is not served under another grant, nor outside a bridge.
    """
    return tool_search_tools_policy(
        partial(_granted_discovered_tools, allow_remote_mcp=allow_remote_mcp),
        cache_key=f"allow_remote_mcp={allow_remote_mcp}",
    )


async def bridge_generate(
    bridge: AgentBridge,
    model: Model,
    input: list[ChatMessage],
    tools: Sequence[ToolInfo | Tool],
    tool_choice: ToolChoice | None,
    config: GenerateConfig,
    requested_model: str | None,
    declared_in_input: Callable[[list[ChatMessage]], Sequence[ToolInfo]] | None = None,
    *,
    routing: "BridgeModelResolution | None" = None,
    finalize_config: Callable[
        [Model, Sequence[ToolInfo | Tool], ToolChoice | None, GenerateConfig],
        GenerateConfig,
    ]
    | None = None,
    distinct_call_ids: bool = False,
) -> tuple[ModelOutput, ChatMessageUser | None]:
    """Generate model output through the agent bridge.

    `declared_in_input` extracts the tools a scaffold declared to the model inside
    the conversation rather than the request's tools array (Responses tools
    discovered through `tool_search`, which the model sees in a
    `tool_search_output` result). It is applied to the input the model actually
    generated from on each attempt, after compaction and any filter rewrite, so a
    declaration the filter removed cannot authorize a host call and one it added
    can; the result takes part only in resolving execution grants and is never
    sent to the model.

    If a filter is configured, it will be called on each attempt (including retries).
    The filter can either return a ModelOutput directly or modify the generation inputs.
    Refusals (stop_reason="content_filter") from either the filter or model will trigger
    retries up to bridge.retry_refusals times, with inputs reset to original values for
    each retry to ensure clean state. A `response_filter`, if configured, runs on each
    attempt's output before that refusal check (see `_apply_response_filter`).

    The entire call executes within a `bridged_request_scope`: the ambient
    `AgentBridgeContext` defaults to unknown, `current_bridge_request()` carries
    `requested_model` (the scaffold's pre-alias-resolution model slug), or
    returns None when the scaffold sent no model, and both reset when the
    request completes.

    Tool calls in the output are approved before it is handed back to the scaffold. A
    rejected call is not edited out of the response — instead the model is told it was
    rejected and generation is retried, so the scaffold sees only the replacement (see
    `_approval.apply_bridge_tool_approval`).

    `routing` is how the dialect resolved `model`. Its requested name is recorded
    on the `ModelEvent` of the client's request (whether the filter or the default
    generation makes it), and a redirect is warned about once per name. Compaction
    and approval calls are not the client's request and are not labelled.

    `finalize_config` adjusts the config of the bridge's own generation call for
    the model, tools, tool choice and config it is made with, after any filter
    rewrite. It is not applied to a generation the filter makes itself.

    With `distinct_call_ids`, the calls of the response are handed over under
    distinct ids (`_fresh_call_ids`).

    A request is refused once a token or cost limit has been reached, before
    compaction (which can make its own model call), the filter and the
    generation's cache lookup, so a scaffold that retries after a limit's
    error reply makes no further model call.
    """
    if routing is not None and routing.redirected:
        _warn_redirect(routing, bridge.model)

    generations = _Generations()
    with (
        bridged_request_scope(requested_model),
        bridge_request(),
        # every dialect's history can reach the Responses encoder's replay of a
        # tool search result, which declares its tools to the model
        granted_tool_search_tools(bridge.allow_remote_mcp),
        # for what produced the response (the sentinel's tool steps), and the
        # calls the request's generations made (`_hold_replay_state`)
        observe_generations(generations.record),
    ):
        try:
            return await _bridge_generate_impl(
                bridge,
                model,
                input,
                tools,
                tool_choice,
                config,
                declared_in_input,
                routing,
                finalize_config,
                generations,
                distinct_call_ids,
            )
        finally:
            generations.close()


async def _bridge_generate_impl(
    bridge: AgentBridge,
    model: Model,
    input: list[ChatMessage],
    tools: Sequence[ToolInfo | Tool],
    tool_choice: ToolChoice | None,
    config: GenerateConfig,
    declared_in_input: Callable[[list[ChatMessage]], Sequence[ToolInfo]] | None,
    routing: "BridgeModelResolution | None",
    finalize_config: Callable[
        [Model, Sequence[ToolInfo | Tool], ToolChoice | None, GenerateConfig],
        GenerateConfig,
    ]
    | None,
    generations: "_Generations",
    distinct_call_ids: bool,
) -> tuple[ModelOutput, ChatMessageUser | None]:
    """Implementation of bridge_generate (see wrapper)."""
    # restore operator provenance lost to a bridged scaffold's round-trip (e.g.
    # claude_code re-emits an operator message as a plain user message). Done
    # before compaction/recording so the restored source persists in both the
    # ModelEvent input and state.messages (and thus the eval log).
    _restore_operator_message_source(bridge, input)
    request_ids = history_ids(input)
    bridge._handouts.reserve(request_ids)

    _check_limits_before_dispatch()
    await sentinel_tool_results(bridge, input)

    # get compaction function and run compaction once before retry loop
    compact = bridge.compaction(tools, model)
    if compact is not None:
        # compaction is the canonical "utility" kind — its own model.generate
        # call (e.g. a summarization strategy) should read as utility rather
        # than the ambient default.
        with agent_bridge_context_scope(_UTILITY_CONTEXT):
            input_messages, c_message = await compact.compact_input(input)
    else:
        input_messages = input
        c_message = None

    # Store original inputs for potential retries (using compacted input)
    original_input = input_messages
    original_tools = tools
    original_tool_choice = tool_choice
    original_config = config

    refusals = 0
    rejections = 0
    while True:
        # Re-stamp the ambient context to the default so a filter-set context
        # from a refused attempt doesn't leak into the next retry — attempt
        # N+1 starts clean, same as attempt 1.
        set_agent_bridge_context(_UNKNOWN_CONTEXT)

        # Reset to original inputs for each retry
        input_messages = original_input
        tools = original_tools
        tool_choice = original_tool_choice
        config = original_config

        sink = (
            _span_capturing_sink(bridge.model_event_sink)
            if bridge.model_event_sink is not None
            else None
        )
        with _routing_context(routing):
            # Apply filter if we have it (can either return output or alternate inputs)
            output: ModelOutput | None = None
            generated_output: ModelOutput | None = None
            if bridge.filter:
                # get_tools_info (via ToolDef) preserves `options` — including the
                # INTERNAL_TOOL_TYPE marker — so the filter sees the same ToolInfo
                # the model provider would. parse_tool_info re-derives from the
                # function signature and drops options.
                tool_info = get_tools_info(tools)
                # under the bridge's approval policies, as a filter may generate
                with (
                    bridge_approval_scope(bridge.approval),
                    collect_model_events() as filter_events,
                ):
                    try:
                        if _is_model_filter(bridge.filter):
                            result = await bridge.filter(
                                model, input_messages, tool_info, tool_choice, config
                            )
                        else:
                            result = await bridge.filter(
                                model.name,
                                input_messages,
                                tool_info,
                                tool_choice,
                                config,
                            )
                    except ModelRefusalError as ex:
                        # a filter may generate itself; its refusal reaches the
                        # response filter as the default generation's does
                        if bridge.response_filter is None:
                            raise
                        result = ex.output
                if isinstance(result, ModelOutput):
                    generated_output = next(
                        (
                            generation.event.output
                            for generation in reversed(filter_events)
                            if any(
                                choice.message.id == result.message.id
                                for choice in generation.event.output.choices
                            )
                        ),
                        None,
                    )
                    output = (
                        _request_filter_edits(generated_output, result)
                        if generated_output is not None
                        else result
                    )
                    # the calls of a reply whose text the filter edited are
                    # not verified against the generation
                    if output.message.id != result.message.id:
                        generated_output = None
                elif isinstance(result, GenerateInput):
                    # Update the inputs that will be used for generation
                    input_messages, tools, tool_choice, config = result

            # Run the generation if the filter didn't. If the bridge has a
            # model_event_sink installed, route ModelEvent emissions through it
            # (instead of going straight to the transcript) so the caller can
            # control when / under which span events appear.
            if output is None:
                # under the bridge's approval policies, so remote MCP servers are refused
                with (
                    bridge_model_generate(),
                    use_model_event_sink(sink),
                    bridge_approval_scope(bridge.approval),
                ):
                    # with fail_on_refusal set a refusal raises rather than
                    # returning; it still gets its retries, the last one propagates.
                    # A response filter still gets the refused output, and the
                    # refusal check below then retries or raises.
                    try:
                        output = await model.generate(
                            input=input_messages,
                            tool_choice=tool_choice,
                            tools=tools,
                            config=finalize_config(model, tools, tool_choice, config)
                            if finalize_config is not None
                            else config,
                        )
                        generated_output = output
                    except ModelRefusalError as ex:
                        if bridge.response_filter is not None:
                            output = ex.output
                            generated_output = ex.output
                        elif (
                            bridge.retry_refusals is not None
                            and refusals < bridge.retry_refusals
                        ):
                            refusals += 1
                            continue
                        else:
                            raise

        generated = generated_output

        # Update the compaction baseline with the actual input token count
        # from the generate call (most accurate source of truth). Record it
        # before the response filter: a replacement (e.g.
        # `ModelOutput.from_content()`) may carry no usage.
        if compact is not None:
            await compact.record_output(input_messages, output)

        # Inside the refusal-retry loop so a content_filter replacement is retried.
        verified_calls: list[bool] | None = None
        verified_source_id: str | None = None
        # what produced the response, by the object handed over: the
        # generation's output, or what the response filter returned
        produced: ModelOutput | None = output
        if bridge.response_filter is not None:

            def check_proposal(
                filtered: ModelOutput, source: ModelOutput | None = generated
            ) -> None:
                nonlocal verified_calls, verified_source_id
                if source is not None and filtered.message.tool_calls:
                    verified_source_id = _selected_generated_message_id(
                        source, filtered
                    )
                    verified_calls = _verified_generated_calls(source, filtered)

            # under the bridge's approval policies, as a filter may generate
            with bridge_approval_scope(bridge.approval):
                filtered = await _apply_response_filter(
                    generations.tracking(bridge.response_filter, output),
                    model,
                    output,
                    GenerateInput(
                        input_messages, get_tools_info(tools), tool_choice, config
                    ),
                    on_filtered_output=check_proposal,
                    generated=generations.outputs,
                )
            if filtered is not output:
                produced = generations.returned
            output = filtered
        if verified_calls is None and generated is not None:
            verified_calls = _verified_generated_calls(generated, output)
            verified_source_id = _selected_generated_message_id(generated, output)

        # Check for refusal and retry if needed
        if not output.empty and output.stop_reason == "content_filter":
            if bridge.retry_refusals is not None and refusals < bridge.retry_refusals:
                refusals += 1
                continue
            # a refusal from a filter, or one a response filter kept, did not
            # raise from model.generate(), so fail_on_refusal is applied here
            if model._resolve_config(config).fail_on_refusal:
                raise ModelRefusalError(output, str(model), model.role)

        # A provider-identified input context-window rejection is converted to a
        # `model_length` output with `error` set for Inspect's native agents,
        # whereas sandbox scaffolds speak a provider dialect where `model_length`
        # renders as an output-token limit (`max_tokens` / `length` / `MAX_TOKENS`)
        # and stops scaffolds such as Claude Code from compacting. Surface input
        # context-window rejections as a 400 context-length error on sandbox
        # bridges; in-process bridges and other `model_length` results that leave
        # `error` unset (request-size-in-bytes rejections such as Anthropic HTTP
        # 413 and Google `"size exceeds the limit"`, output-parameter validation
        # errors, and in-band `max_tokens` or context-window stops) continue to
        # return normally. If a response filter cleared the reply text, fall back
        # to a generic message rather than raw `output.error`.
        if (
            bridge.forward_context_overflow
            and output.stop_reason == "model_length"
            and output.error is not None
        ):
            detail = output.message.text.strip()
            raise BridgeContextLengthError(detail or CONTEXT_LENGTH_EXCEEDED_MESSAGE)

        # Approve the tool calls the scaffold is about to run. A rejection comes back
        # as the messages to replay to the model (the rejected call plus a result for
        # every call in the response) so it can propose something else; the scaffold
        # never sees the rejected response. The calls in the response handed over
        # are the only ones the scaffold may run as host tools, once each; they
        # resolve against the declarations this attempt generated with (tools and
        # in-input declarations alike), which a filter may have rewritten. Approval
        # resolves the calls against the same declarations, so it reviews the tool
        # each grant binds. Approval review is "utility" work — an approver's own
        # model calls should read as utility, not as the agent whose calls are
        # under review.
        declarations: list[ToolInfo | Tool] = list(tools)
        if declared_in_input is not None:
            declarations.extend(declared_in_input(input_messages))
        producer = generations.producer(produced)
        model_ids = [call.id for call in output.message.tool_calls or []]
        fresh = _fresh_call_ids(bridge, output, request_ids, distinct_call_ids)
        if producer is not None and fresh is not output:
            # a copy the steps share, as approval and the scaffold get `fresh`
            producer = replace(producer, handed=fresh.message.model_copy(deep=True))
            _record_agent_tool_call_ids(producer.event, fresh)
        output = fresh
        bridge._handouts.propose(output.message.tool_calls or [])
        # each call's handout, named before review so its approvals and
        # `tool_call` steps record it
        execution_ids = [uuid() for _ in output.message.tool_calls or []]
        with agent_bridge_context_scope(_UTILITY_CONTEXT):
            reviewed = await apply_bridge_tool_approval(
                bridge,
                output,
                input_messages,
                declarations,
                producer=producer,
                execution_ids=execution_ids,
                span_ids=_grant_spans(sink, verified_calls, len(execution_ids)),
            )
        if reviewed.rejection is None:
            handed = reviewed.output.message.tool_calls or []
            _hold_replay_state(reviewed.output, generations.outputs())
            bridge._handouts.hand_over(
                output.message.tool_calls or [],
                handed,
                reviewed.sentinel,
                handed_targets(bridge, handed, declarations)
                if reviewed.sentinel is None
                else None,
                execution_ids,
            )
            # executions are placed in the proposing ModelEvent's span; only one
            # a sink chose is stored, so a rotating checkpoint span is followed
            # a call the model proposed names its output, though a response
            # filter or an approver may have changed the message handed over,
            # and a call handed over under a fresh id is the model's call
            proposing = (
                _proposing_message_ids(
                    generated,
                    [
                        replace(call, id=model_id)
                        for call, model_id in zip(handed, model_ids)
                    ],
                    verified_source_id,
                )
                if generated is not None
                else {}
            )
            bridge._proposing_message_ids = {
                call.id: proposing[model_id]
                for call, model_id in zip(handed, model_ids)
                if model_id in proposing
            }
            bridge._proposing_reply_id = reviewed.output.message.id
            bridge._proposing_call_verified = verified_calls
            bridge._proposing_model_ids = model_ids
            bridge._proposing_execution_ids = execution_ids
            try:
                bridge.register_tool_execution_grants(
                    handed,
                    declarations,
                    span_id=sink.span_id if sink is not None else None,
                )
            finally:
                bridge._proposing_message_ids = {}
                bridge._proposing_reply_id = None
                bridge._proposing_call_verified = None
                bridge._proposing_model_ids = None
                bridge._proposing_execution_ids = None
            return reviewed.output, c_message

        rejections += 1
        if rejections >= MAX_CONSECUTIVE_REJECTIONS:
            terminate_for_repeated_rejections(bridge, rejections)

        _hold_replay_state(output, generations.outputs())

        # accumulate onto original_input (rather than input_messages) since that is
        # what the top of the loop resets to, and any filter rewrite is per-attempt
        original_input = original_input + reviewed.rejection


def _fresh_call_ids(
    bridge: AgentBridge,
    output: ModelOutput,
    history: AbstractSet[str],
    distinct: bool = False,
) -> ModelOutput:
    """`output` with a fresh id for each call whose model id names another call.

    The model's id names another call when it is empty, or the bridge has
    seen it in a request (`history`, the ids in this one) or the conversation
    it started with, or handed it over or rejected it for another call
    (`_Handouts.reused`), or, with `distinct`, several of `output`'s calls
    share it. Inspect's providers don't reuse ids, but
    OpenAI-compatible servers can, and Claude Code drops a call under a
    repeated id, and its result. The provider state recorded under the id is
    the new call's or another's, so it is dropped (`forget_tool_call`), and
    the call under its fresh id replays from itself, but for its Google
    reasoning anchors, which are its own (`_renamed_anchors`). A copy, as
    `output` may be the object the `ModelEvent` recorded; the event keeps the
    model's ids, and the copy's message is an edit with its own id
    (`with_edited_id`).
    """
    calls: dict[str, list[ToolCall]] = {}
    for call in output.message.tool_calls or []:
        calls.setdefault(call.id, []).append(call)
    kept: set[str] = set()
    reused: set[str] = set()
    for call_id, under_id in calls.items():
        if bridge._handouts.reused(call_id, under_id, history, kept, distinct):
            reused.add(call_id)
        else:
            kept.add(call_id)
    if not reused:
        return output
    for call_id in reused:
        forget_tool_call(call_id)
    ids = [
        f"call_{uuid()}" if call.id in reused else call.id
        for call in output.message.tool_calls or []
    ]
    renamed = output.model_copy(deep=True)
    renamed.choices[0].message = with_agent_tool_call_ids(output.message, ids)
    return renamed


def with_agent_tool_call_ids(
    message: ChatMessageAssistant,
    ids: Sequence[str],
    keep_provider_state: bool = True,
) -> ChatMessageAssistant:
    """`message` as the agent receives it, with its tool calls under `ids` in order.

    The message the bridge hands over when it gives calls fresh ids
    (`_fresh_call_ids`), and the one replay rebuilds from a logged output and
    its `ModelEvent.agent_tool_call_ids`, so the two can't differ. A call
    keeps its Google reasoning anchors (`_renamed_anchors`). A copy, under an
    id derived from `message`'s (`with_edited_id`); a reader of a log passes
    `keep_provider_state=False`, as it must not copy the provider state
    recorded under `message`'s id.
    """
    renamed = message.model_copy(deep=True)
    fresh: dict[str, list[str]] = {}
    for call, call_id in zip(renamed.tool_calls or [], ids, strict=True):
        if call.id != call_id:
            fresh.setdefault(call.id, []).append(call_id)
            call.id = call_id
    if not isinstance(renamed.content, str):
        renamed.content = _renamed_anchors(renamed.content, fresh)
    return with_edited_id(message, renamed, keep_provider_state)


def _record_agent_tool_call_ids(event: "ModelEvent", fresh: ModelOutput) -> None:
    """Record on `event` the id the agent receives for each of its output's calls (`ModelEvent.agent_tool_call_ids`).

    `fresh` is the event's output with fresh call ids (`_fresh_call_ids`),
    its calls in the same order, since the bridge records this only for a
    response it passes to the agent as the event logged it
    (`_Generations.producer`). Set before approval, as a rejected turn's
    replayed results carry these ids too. The event has completed, so the
    update is written as the bridge's other late updates are
    (`_link_result_messages`); a model event sink that has not yet emitted
    the event writes it with the ids.
    """
    from inspect_ai.log._transcript import transcript

    event.agent_tool_call_ids = [call.id for call in fresh.message.tool_calls or []]
    transcript()._event_updated(event)


def _renamed_anchors(
    content: list[Content], fresh: dict[str, list[str]]
) -> list[Content]:
    """`content` with Google's reasoning anchors naming the calls' fresh ids.

    An anchor is the call's own state, in its message, so it follows the call,
    keeping its position and signature. Anchors of an id several calls or
    anchors shared take the fresh ids in order without their signatures, which
    can't be told apart by call; any left over are removed.
    """
    anchored = Counter(_anchor_call_id(part) for part in content)
    pending = {call_id: deque(ids) for call_id, ids in fresh.items()}
    renamed: list[Content] = []
    for part in content:
        call_id = _anchor_call_id(part)
        if call_id is None or call_id not in pending:
            renamed.append(part)
            continue
        if not pending[call_id]:
            continue
        assert isinstance(part, ContentReasoning) and isinstance(part.internal, dict)
        shared = len(fresh[call_id]) > 1 or anchored[call_id] > 1
        renamed.append(
            part.model_copy(
                update={
                    "internal": {
                        **part.internal,
                        "gemini_function_call_id": pending[call_id].popleft(),
                    },
                    **({"reasoning": ""} if shared else {}),
                }
            )
        )
    return renamed


def _hold_replay_state(output: ModelOutput, generations: Sequence[ModelOutput]) -> None:
    """Hold the providers' replay state for `output`'s calls to the calls as handed on.

    A provider replays a call with the state its parse recorded under the
    call's id (a Responses item, Anthropic's name and position): that of the
    call as generated, and only with a call to the function it was recorded
    for. Each call's state is held to the call as handed on
    (`hand_tool_call`); the provider replays it with the arguments of the
    call in each message. A call under an id `output` repeats, or that several
    generations of the request (`generations`) made different calls under,
    keeps no state (`forget_tool_call`), as the state under it can't be told
    apart by call, and replays from itself.

    For the response handed to the scaffold and for a rejected turn, which is
    replayed to the model.
    """
    calls = output.message.tool_calls or []
    ids = {call.id for call in calls}
    generated: dict[str, set[tuple[str, str]]] = {}
    for generation in generations:
        for choice in generation.choices:
            for call in choice.message.tool_calls or []:
                if call.id in ids:
                    generated.setdefault(call.id, set()).add(
                        (call.function, canonical_tool_arguments(call.arguments))
                    )
    shared = repeated_call_ids(calls)
    for call_id in ids:
        if call_id in shared or len(generated.get(call_id, ())) > 1:
            forget_tool_call(call_id)
    for call in calls:
        if call.id not in shared and len(generated.get(call.id, ())) <= 1:
            hand_tool_call(call)


class _Generations:
    """The generations of one bridged request, by the output object each returned.

    The sentinel's tool steps take what the model was sent from the generation
    that produced the response handed over. Messages from different
    generations can be equal and share an id (a response filter that
    regenerates, or concurrent bridges), so only the object identifies the
    generation. A response filter's argument is a copy of the generation's
    output, so it is recorded as that generation too.

    An output has a producer only while its response is unchanged since its
    generation (`_same_response` to the event's snapshot of it): one a filter
    edited, or grafted another generation's message or calls into, no longer
    answers that input.
    Nor does an output that is no recorded generation's (a filter's copy or
    replacement), or one two generations returned, or one whose event kept a
    live message (one it could not serialize), since an edit to that message
    changes the snapshot too. Nor does one recorded without an event (a
    recovered refusal), as no event records what the model was sent for it.

    Each generation is recorded with the agent span current while it ran (a
    model event sink's `on_start` can choose it), so the call's steps are in
    the conversation its generation's stages were.

    Recorded with or without a sentinel: the calls the request's generations
    made decide which calls' replay state can be told apart (`outputs`,
    `_hold_replay_state`, `_hold_signatures_in_place`).
    """

    def __init__(self) -> None:
        # the outputs are held, so their ids are not reused while recorded; an
        # output two generations returned is recorded without a producer
        self._producers: dict[int, tuple[ModelOutput, Produced | None]] = {}
        self._generated: list[ModelOutput] = []
        self._closed = False
        self.returned: ModelOutput | None = None
        """What the response filter last returned, before it is validated."""

    def close(self) -> None:
        """Stop recording, and let go of what was recorded.

        A task the request started (a response filter's monitor) inherits the
        observer and may generate after the request returns.
        """
        self._closed = True
        self._producers.clear()
        self._generated.clear()
        self.returned = None

    def record(self, output: ModelOutput, event: "ModelEvent | None") -> None:
        if self._closed:
            return
        recorded = self._producers.get(id(output))
        twice = recorded is not None and recorded[0] is output
        produced = (
            Produced(event, current_agent_span_id()) if event is not None else None
        )
        self._producers[id(output)] = (output, None if twice else produced)
        if not twice:
            self._generated.append(output)

    def outputs(self) -> list[ModelOutput]:
        """The outputs `generate()` returned, in order (not the copies a response filter is given)."""
        return list(self._generated)

    def producer(self, output: ModelOutput | None) -> Produced | None:
        recorded = self._producers.get(id(output)) if output is not None else None
        if recorded is None or recorded[0] is not output or recorded[1] is None:
            return None
        produced = recorded[1]
        logged = produced.event.output
        if any(
            ours.message is theirs.message
            for ours, theirs in zip(output.choices, logged.choices)
        ):
            return None
        return produced if _same_response(output, logged) else None

    def tracking(
        self, response_filter: ModelResponseFilter, generated: ModelOutput
    ) -> ModelResponseFilter:
        """`response_filter`, recording its argument as `generated` and what it returns."""

        async def tracked(
            model: Model, output: ModelOutput, input: GenerateInput
        ) -> ModelOutput | None:
            produced = self.producer(generated)
            if produced is not None:
                self._producers[id(output)] = (output, produced)
            self.returned = None
            self.returned = await response_filter(model, output, input)
            return self.returned

        return tracked


def _proposing_message_ids(
    generated: ModelOutput,
    calls: list[ToolCall],
    verified_source_id: str | None,
) -> dict[str, str]:
    """Map each handed call's id to the generated choice that proposed it, when known.

    A call is attributed to the choice a response filter selected only when no
    other choice proposed it with the same arguments; otherwise to the one
    choice proposing a call with its id and function. Generated calls are
    indexed once, so calls sharing an id and function (as every malformed
    call from the Llama parser does) are attributed in linear time.
    """
    proposals: dict[tuple[str, str], list[tuple[str | None, ToolCall]]] = {}
    for choice in generated.choices:
        for call in choice.message.tool_calls or []:
            proposals.setdefault((call.id, call.function), []).append(
                (choice.message.id, call)
            )

    def source(key: tuple[str, str]) -> str | None:
        keyed = proposals.get(key, [])
        sources = {source_id for source_id, _ in keyed}
        if verified_source_id not in sources:
            return next(iter(sources)) if len(sources) == 1 else None
        args = [canonical_tool_arguments(call.arguments) for _, call in keyed]
        selected_args = {
            arguments
            for (source_id, _), arguments in zip(keyed, args)
            if source_id == verified_source_id
        }
        matching_sources = {
            source_id
            for (source_id, _), arguments in zip(keyed, args)
            if arguments in selected_args
        }
        return verified_source_id if matching_sources == {verified_source_id} else None

    attributed: dict[tuple[str, str], str | None] = {}
    proposing: dict[str, str] = {}
    for call in calls:
        key = (call.id, call.function)
        if key not in attributed:
            attributed[key] = source(key)
        if (source_id := attributed[key]) is not None:
            proposing[call.id] = source_id
    return proposing


class _SpanCapturingSink:
    """Forward to a bridge's `ModelEventSink`, remembering the span it placed the event in.

    A sink can place a generation in a span other than the current one (a
    sub-agent's), through `on_start` or by moving the event in `on_pending`.
    Host tool events pair with their proposing `ModelEvent` by being recorded
    in that same span, so `bridge_generate` reads it here. `span_id` is that
    span, or `None` when the event is in the span current outside the
    generation: decided here, since a checkpoint span can rotate while the
    calls await approval. That span is read per attempt, and when the
    generation starts for a sink with `on_start` (`_StartingSpanCapturingSink`)
    unless `on_start` chose another span, which the attempts then run in. A sink
    without `on_start` is wrapped without one, so the generation is run as that
    sink would have it.
    """

    def __init__(self, inner: ModelEventSink) -> None:
        self.inner = inner
        self.span_id: str | None = None
        self._current: str | None = None
        self._started: str | None = None

    def on_pending(self, event: "ModelEvent") -> None:
        if self._started is None:
            self._current = current_span_id()
        self.inner.on_pending(event)

    def on_complete(self, event: "ModelEvent") -> None:
        self.inner.on_complete(event)
        if self._started is not None and event.span_id == self._started:
            self.span_id = self._started
        else:
            current = (self._current, current_span_id())
            self.span_id = event.span_id if event.span_id not in current else None


class _StartingSpanCapturingSink(_SpanCapturingSink):
    def __init__(self, inner: _StartingModelEventSink) -> None:
        super().__init__(inner)
        self.starting = inner

    def on_start(self, input: list[ChatMessage]) -> str | None:
        self._current = current_span_id()
        span_id = self.starting.on_start(input)
        self._started = span_id if span_id != self._current else None
        return span_id


def _grant_spans(
    sink: _SpanCapturingSink | None, verified: Sequence[bool] | None, calls: int
) -> list[str | None]:
    """The span each call's host tool runs are recorded in (`register_tool_execution_grants`): the sink's span for a call the response filter left as generated, else `None` (the current span)."""
    span_id = sink.span_id if sink is not None else None
    return [
        span_id if verified is None or verified[index] else None
        for index in range(calls)
    ]


def _span_capturing_sink(inner: ModelEventSink) -> _SpanCapturingSink:
    if isinstance(inner, _StartingModelEventSink):
        return _StartingSpanCapturingSink(inner)
    return _SpanCapturingSink(inner)


def resolve_generate_config(
    model: Model, bridge_config: GenerateConfig
) -> GenerateConfig:
    # give config built into the model instance priority over
    # bridged agent default
    config = bridge_config.merge(model.config)
    extra_headers = merge_extra_headers(
        bridge_config.extra_headers, model.config.extra_headers
    )

    # apply active model config if appropriate
    is_active_model = model is active_model()
    if is_active_model:
        active_config = active_generate_config()
        config = config.merge(active_config)
        extra_headers = merge_extra_headers(extra_headers, active_config.extra_headers)

    config.extra_headers = extra_headers
    return config


def merge_extra_headers(
    client_headers: dict[str, str] | None, headers: dict[str, str] | None
) -> dict[str, str] | None:
    """Merge model or eval `extra_headers` over the headers a bridged client sent.

    `GenerateConfig.merge` replaces `extra_headers` whole, which would drop every
    forwarded client header whenever the model or eval sets any. Here names are
    matched case-insensitively and `headers` wins on the same name, except that
    `anthropic-beta` lists are combined.
    """
    if not client_headers:
        return dict(headers) if headers else None
    merged = dict(client_headers)
    for name, value in (headers or {}).items():
        existing = [key for key in merged if key.lower() == name.lower()]
        if name.lower() == "anthropic-beta":
            betas = [beta for key in existing for beta in merged[key].split(",")]
            betas.extend(value.split(","))
            value = ",".join(dict.fromkeys(b.strip() for b in betas if b.strip()))
        for key in existing:
            del merged[key]
        merged[name] = value
    return merged


BridgeModelRoute = Literal[
    "alias", "resolver", "inspect", "model", "active", "role", "passthrough", "default"
]
"""How the bridge chose the model for a request ("role" and "passthrough" only
with `allow_client_model_names`)."""


class BridgeModelResolution(NamedTuple):
    """The model a bridged request is served by, and how it was chosen."""

    model: Model
    """Model that serves the request."""

    route: BridgeModelRoute
    """Resolution step that chose `model`."""

    requested: str
    """Model name the client requested."""

    redirected: bool
    """Whether `model` is not the model the requested name denotes."""


def resolve_bridge_model(
    requested: str,
    *,
    model_aliases: dict[str, str | Model] | None,
    model_resolver: ModelResolver | None,
    model: str | None,
    allow_client_model_names: bool,
    provider: str = "",
) -> BridgeModelResolution:
    """Resolve the model that serves a bridged request.

    In order: an alias for the requested name, the `model_resolver`'s result,
    `"inspect"` (the active model), the pinned `model`, then the active model when
    the name denotes it. Any other name goes to the active model (route
    `"default"`), unless `allow_client_model_names` is set, in which case a model
    role or the model the name implies serves it, as for the in-process bridge.

    Args:
       requested: Model name the client sent.
       model_aliases: Exact-name aliases.
       model_resolver: Routing policy called with the provider-qualified name.
       model: Model pin (`None` or `"inspect"` means no pin).
       allow_client_model_names: Let a name reach the role or model it names.
       provider: Provider of the endpoint the request arrived on, used to qualify
          a bare name.
    """
    if model_aliases and requested in model_aliases:
        return BridgeModelResolution(
            get_model(model_aliases[requested]), "alias", requested, False
        )

    # A bare model name on a provider-specific bridge endpoint resolves to that provider (the
    # endpoint implies it); otherwise get_model rejects the unqualified name.
    qualified = requested
    if (
        provider
        and "/" not in requested
        and requested != "inspect"
        and requested not in model_roles()
    ):
        qualified = f"{provider}/{requested}"

    # Dynamic routing policy: checked after explicit aliases, before the pin.
    # Returning None defers to the resolution below.
    if model_resolver is not None:
        resolved = model_resolver(qualified)
        if resolved is not None:
            return BridgeModelResolution(
                resolved if isinstance(resolved, Model) else get_model(resolved),
                "resolver",
                requested,
                False,
            )

    if requested == "inspect":
        return BridgeModelResolution(get_model(), "inspect", requested, False)

    stripped = qualified.removeprefix("inspect/")

    # An explicitly configured pin overrides whatever the client asked for; it
    # wins over roles and the active-model match below.
    if model is not None and model != "inspect":
        pinned = _resolve_pinned_model(model)
        pinned_names = {str(pinned), ModelName(pinned).name}
        return BridgeModelResolution(
            pinned,
            "model",
            requested,
            stripped not in pinned_names and requested not in pinned_names,
        )

    if allow_client_model_names and stripped in model_roles():
        return BridgeModelResolution(get_model(role=stripped), "role", requested, False)

    # Prefer the eval's own Model instance when the client names it.
    #
    # A bridged client may send the concrete model id instead of asking for
    # "inspect" (claude_code sends e.g. "claude-fable-5"). get_model() memoizes on a
    # key that includes the config JSON, so resolving by name alone handed back a
    # DIFFERENT instance than the eval's active model -- and resolve_generate_config
    # only applies the eval's GenerateConfig to the active model, so eval-level
    # options were silently dropped before the provider request. Returning the active
    # instance also avoids a second Model (and its connection pool) for one model.
    #
    # A bare name is also matched against the raw pre-qualification request:
    # provider qualification above widens e.g. "gpt-4o" to "openai/gpt-4o", which no
    # longer matches an active model on a different provider (e.g. "azureai/gpt-4o")
    # even though the client meant the eval's own model.
    active = active_model()
    if active is not None and (
        stripped in (str(active), ModelName(active).name)
        or requested == ModelName(active).name
    ):
        return BridgeModelResolution(active, "active", requested, False)

    if allow_client_model_names:
        return BridgeModelResolution(
            get_model(stripped), "passthrough", requested, False
        )

    # the client's name never reaches get_model(): only host-side
    # configuration decides which model serves a request
    return BridgeModelResolution(get_model(), "default", requested, True)


def _resolve_pinned_model(model: str) -> Model:
    spec = model.removeprefix("inspect/")
    if spec in model_roles():
        return get_model(role=spec)
    active = active_model()
    if active is not None and spec in (str(active), ModelName(active).name):
        return active
    return get_model(spec)


def resolve_inspect_model(
    model_name: str,
    model_aliases: dict[str, str | Model] | None = None,
    fallback_model: str | None = None,
    *,
    model_resolver: ModelResolver | None = None,
    provider: str = "",
) -> Model:
    """Resolve the model for a sandbox bridge request (see `resolve_bridge_model`)."""
    return resolve_bridge_model(
        model_name,
        model_aliases=model_aliases,
        model_resolver=model_resolver,
        model=fallback_model,
        allow_client_model_names=False,
        provider=provider,
    ).model


_MAX_REDIRECT_WARNINGS = 64
_redirect_warned: set[str] = set()


def _warn_redirect(routing: BridgeModelResolution, pin: str | None) -> None:
    """Warn once per process for each requested name the bridge redirected.

    A set rather than `warn_once`, whose history is a list scanned per message;
    capped because the requested names come from the client.
    """
    if routing.requested in _redirect_warned:
        return
    if len(_redirect_warned) >= _MAX_REDIRECT_WARNINGS:
        if len(_redirect_warned) == _MAX_REDIRECT_WARNINGS:
            _redirect_warned.add(routing.requested)
            logger.warning(
                f"Agent bridge redirected requests for {_MAX_REDIRECT_WARNINGS} "
                "different model names; further redirects are not reported. "
                "Each model event records the requested name in requested_model."
            )
        return
    _redirect_warned.add(routing.requested)

    name = _display_model_name(routing.requested)
    if routing.route == "model":
        message = (
            f"Agent bridge routed a request for model {name} to the model "
            f"'{routing.model}'."
        )
        hint = f"to route it elsewhere; it was pinned by model={pin!r}."
    else:
        message = (
            f"Agent bridge routed a request for model {name} to the eval model "
            f"'{routing.model}'."
        )
        hint = "to route it to a model of your choice."
    role = routing.requested.removeprefix("inspect/")
    if role in model_roles():
        message += (
            f" {name} is a model role; expose it with "
            f"model_aliases={{{name}: get_model(role={role!r})}}."
        )
    else:
        message += f" Add {name} to model_aliases {hint}"
    logger.warning(message)


def _display_model_name(name: str) -> str:
    return repr(name if len(name) <= 200 else name[:200] + "...")


def internal_web_search_providers() -> WebSearchProviders:
    return WebSearchProviders(
        openai=True, anthropic=True, grok=True, gemini=True, perplexity=True
    )


def default_code_execution_providers() -> CodeExecutionProviders:
    return CodeExecutionProviders(
        openai={}, anthropic=True, google=True, grok=True, python={}
    )


logger = getLogger(__name__)


def withheld_bridge_tool(tool_type: str) -> None:
    """Drop a client-declared tool this bridge does not grant.

    Dropping rather than erroring keeps the rest of the request serviceable. The
    warning is what makes the omission diagnosable: an absent tool is otherwise
    indistinguishable from the model simply choosing not to call it.
    """
    warn_once(
        logger,
        f"The bridged agent declared a '{tool_type}' tool, which this bridge does "
        "not grant; it has been withheld from the model. Grant it via the "
        "corresponding agent_bridge() option if the evaluation intends it.",
    )
    return None


def relax_tool_choice_for_withheld(
    tool_choice: ToolChoice | None, tools: Sequence[ToolInfo | Tool]
) -> ToolChoice | None:
    """Fall back to "auto" when `tool_choice` names a tool this bridge withheld.

    Forcing a tool that isn't in the list makes the model layer purge *every* tool
    for the turn, so one withheld capability would take the agent's own function
    tools down with it.
    """
    if not isinstance(tool_choice, ToolFunction):
        return tool_choice
    names = {
        (tool.name if isinstance(tool, ToolInfo) else tool_to_tool_info(tool).name)
        for tool in tools
    }
    return tool_choice if tool_choice.name in names else "auto"


def resolve_bridge_web_search(
    providers: WebSearchProviders | bool | None,
    *,
    default_grant: bool,
) -> WebSearchProviders | None:
    """Resolve a bridge `web_search` option, returning `None` to withhold it.

    `None` defers to the bridge's own posture. A config that leaves no provider
    enabled also withholds: otherwise "turn every provider off" would still serve
    search through whichever provider the config neglected to name.

    Note an *empty* config is the opposite of an all-`False` one — it enables the
    default provider set, and callers rely on that to grant without pinning a list.
    """
    if providers is None:
        providers = default_grant
    if providers is False:
        return None
    if providers is True:
        providers = internal_web_search_providers()
    return cast(WebSearchProviders, _normalize_config(providers)) or None


def resolve_bridge_code_execution(
    providers: CodeExecutionProviders | bool | None,
    *,
    default_grant: bool,
) -> CodeExecutionProviders | None:
    """Resolve a bridge `code_execution` option, returning `None` to withhold it."""
    if providers is None:
        providers = default_grant
    if providers is False:
        return None
    if providers is True:
        return default_code_execution_providers()
    return providers


def _bridge_media_uri(content: Content) -> str | None:
    match content:
        case ContentImage():
            return content.image
        case ContentDocument():
            return content.document
        case ContentAudio():
            return content.audio
        case ContentVideo():
            return content.video
        case _:
            return None


def _bridge_media_mime_type(content: Content) -> str | None:
    if isinstance(content, ContentAudio):
        return "audio/mpeg" if content.format == "mp3" else "audio/wav"
    elif isinstance(content, ContentVideo):
        return {
            "mp4": "video/mp4",
            "mpeg": "video/mpeg",
            "mov": "video/quicktime",
        }[content.format]
    elif isinstance(content, ContentDocument):
        return content.mime_type or None
    else:
        return None


def _set_bridge_media_uri(content: Content, uri: str) -> None:
    match content:
        case ContentImage():
            content.image = uri
        case ContentDocument():
            content.document = uri
            content.mime_type = data_uri_mime_type(uri) or content.mime_type
        case ContentAudio():
            content.audio = uri
        case ContentVideo():
            content.video = uri


async def validate_bridge_media(
    bridge: AgentBridge, messages: Sequence[ChatMessage]
) -> None:
    """Reject or explicitly materialize inbound bridge media.

    Media content carries a URI that gets resolved outside the sandbox: an http(s)
    URL may be fetched and anything else may be read from the host filesystem via
    fsspec. For a sandboxed agent that is a confused deputy — it turns an ordinary
    model request into an arbitrary read performed by a process the sandbox is not
    supposed to reach. Only inline `data:` URIs are accepted by default.

    When remote media is enabled, the bridge itself materializes each reference
    before the request reaches the model. This keeps provider serialization
    inline-only while preserving the explicitly granted host access.
    """
    for message_index, message in enumerate(messages):
        if isinstance(message.content, str):
            continue
        for content_index, content in enumerate(message.content):
            if isinstance(content, ContentText):
                if (
                    isinstance(content.internal, dict)
                    and "agent_message" in content.internal
                ):
                    try:
                        validate_agent_message(content.internal["agent_message"])
                    except ValueError as ex:
                        raise BridgePolicyError(str(ex)) from ex
                continue
            uri = _bridge_media_uri(content)
            if uri is None or is_data_uri(uri):
                continue
            if not bridge.allow_remote_media:
                raise BridgePolicyError(
                    f"Bridged {content.type} content at message index "
                    f"{message_index}, content index {content_index} must be an "
                    "inline 'data:' URI; the agent bridge will not dereference "
                    "a non-inline reference."
                )
            _set_bridge_media_uri(
                content,
                await materialize_media(
                    uri, mime_type=_bridge_media_mime_type(content)
                ),
            )


def apply_message_ids(
    bridge: AgentBridge,
    messages: list[ChatMessage],
    inferred_results: Sequence[ChatMessageTool] = (),
    named_results: bool = False,
) -> None:
    """Replace the ids made up while rebuilding a request with the ids the bridge knows.

    `inferred_results` are tool messages whose call id the dialect inferred
    from order rather than read from the request. With `named_results`, the
    dialect's results name their function rather than their call (Google).
    """
    bridge._assign_message_ids(messages, inferred_results, named_results)


def _same_response(output: ModelOutput, logged: ModelOutput) -> bool:
    """Whether `output` hands over the response `logged` recorded, as the model gave it.

    Display-only annotations a model event sink may add to the logged snapshot
    are not compared: a tool call's `view` (inspect_swe's consumers attach
    their own renderings in `on_complete`), and a message's `metadata` and
    `source`, which never reach a model. Everything else in each choice's
    message is, exactly (`same_value`): its id, content and tool calls, so
    arguments changed to ones JSON carries alike (1.0 to 1) are another
    response.
    """
    return len(output.choices) == len(logged.choices) and all(
        same_value(_handed(ours.message), _handed(theirs.message))
        for ours, theirs in zip(output.choices, logged.choices)
    )


def _handed(message: ChatMessageAssistant) -> dict[str, Any]:
    return message.model_dump(
        exclude={"metadata": True, "source": True, "tool_calls": {"__all__": {"view"}}}
    )
