import asyncio
import json
import os
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from copy import copy
from logging import getLogger
from typing import Any, Literal, cast

import anyio
import grpc
from google.protobuf.json_format import MessageToDict
from pydantic import JsonValue
from tenacity import wait_exponential_jitter
from tenacity.wait import WaitBaseT
from typing_extensions import override
from xai_sdk import AsyncClient  # type: ignore
from xai_sdk.chat import (  # type: ignore
    Chunk,
    Response,
    ToolMode,
    chat_pb2,
    system,
    tool,
    tool_result,
    usage_pb2,
    user,
)
from xai_sdk.tools import (  # type: ignore
    code_execution,
    get_tool_call_type,
    mcp,
    web_search,
)

from inspect_ai._util.citation import UrlCitation
from inspect_ai._util.constants import BASE_64_DATA_REMOVED
from inspect_ai._util.content import (
    Content,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
)
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.images import inline_media_data_uri
from inspect_ai._util.logger import warn_once
from inspect_ai.log._samples import sample_active, set_active_model_event_call
from inspect_ai.model._call_tools import parse_tool_call
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._model import ModelAPI, RetryDecision
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.model._providers.util.util import (
    model_base_url,
    normalize_stream_arg,
)
from inspect_ai.model._retry import batch_admin_retry_config
from inspect_ai.model._stream import (
    NoStreamDataError,
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_progress,
    report_model_stream_start,
)
from inspect_ai.tool._mcp._remote import (
    is_mcp_server_tool,
    mcp_server_config,
    redact_grok_mcp_tools,
)
from inspect_ai.tool._tool_call import ToolCall
from inspect_ai.tool._tool_choice import ToolChoice, ToolFunction
from inspect_ai.tool._tool_info import ToolInfo
from inspect_ai.util._json import json_schema_dump, json_schema_to_base_model
from inspect_ai.util._limit import usage_reported

from .._generate_config import GenerateConfig, normalized_batch_config
from .._model_output import (
    ChatCompletionChoice,
    Logprob,
    Logprobs,
    ModelUsage,
    StopDetails,
    StopReason,
    TopLogprob,
)
from ._first_party import FRONTIER_MODELS
from ._grok_batch import GrokBatcher
from ._grok_cache import GROK_CONV_ID_HEADER

logger = getLogger(__name__)

XAI_API_KEY = "XAI_API_KEY"
XAI_BASE_URL = "XAI_BASE_URL"
GROK_API_KEY = "GROK_API_KEY"
GROK_BASE_URL = "GROK_BASE_URL"

# xAI model-name tokens for non-generative models (image/video generation,
# embeddings) that must never be treated as a "latest" frontier chat model
# by is_latest().
_NON_GENERATIVE_TOKENS = (
    "image",
    "imagine",
    "embedding",
    "tts",
)


def _client_metadata(metadata: Any) -> tuple[tuple[str, str], ...]:
    """Normalize a caller-supplied `metadata` model arg to the SDK's shape.

    `-M metadata=...` arrives as JSON, so it may be a mapping, or pairs may be
    lists rather than the tuples `AsyncClient` expects. A mapping must be
    handled explicitly: iterating one yields bare keys, which would unpack into
    silently wrong header pairs.
    """
    if metadata is None:
        return ()
    if isinstance(metadata, Mapping):
        metadata = metadata.items()
    return tuple((str(key), str(value)) for key, value in metadata)


def _grok_conv_id() -> str | None:
    """Conversation id for xAI's cache server-affinity header.

    A sample is Inspect's unit of conversation: every turn of its agent loop
    shares a growing prefix, so pinning them to one server is what makes the
    cache hit. Outside a sample there is no conversation to key on, so the
    header is omitted and requests are load balanced as before.
    """
    active = sample_active()
    return active.sample_uuid if active is not None else None


def _sdk_supports_xhigh_effort() -> bool:
    """Whether the installed xai_sdk can express reasoning_effort="xhigh".

    The gRPC ReasoningEffort enum gained EFFORT_XHIGH in xai_sdk 1.18
    (shipped alongside grok-4.6); older SDKs reject "xhigh" client-side.
    """
    return "EFFORT_XHIGH" in chat_pb2.ReasoningEffort.keys()


@asynccontextmanager
async def _scope_cancellation_restored() -> AsyncIterator[None]:
    """Let an enclosing anyio cancel scope own the cancellation of a unary gRPC call.

    grpc.aio runs a unary RPC in its own task: when the awaiting task is
    cancelled, that task swallows the (anyio-marked) CancelledError and the
    await raises a fresh, message-less one that anyio does not recognise as its
    own. Left alone, `fail_after` leaks a bare CancelledError instead of
    TimeoutError and `attempt_timeout` never becomes AttemptTimeoutError. The
    checkpoint lets an already-cancelled enclosing scope re-deliver its marked
    cancellation (chained to grpc's); any other cancellation re-raises unchanged.
    Streaming calls re-raise the original exception and need no guard.
    """
    try:
        yield
    except asyncio.CancelledError:
        await anyio.lowlevel.checkpoint()
        raise


class GrokAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        streaming: bool | Literal["auto"] = "auto",
        disable_retry: bool = False,
        service_tier: str | None = None,
        **model_args: Any,
    ) -> None:
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            api_key_vars=[XAI_API_KEY, GROK_API_KEY],
            config=config,
        )

        # raise if we are using trio (gRPC is asyncio-only)
        from inspect_ai._util._async import current_async_backend

        if current_async_backend() == "trio":
            raise PrerequisiteError(
                "ERROR: The grok provider does not work with the trio async backend."
            )

        # resolve api key
        if self.api_key is None:
            self.api_key = os.environ.get(
                XAI_API_KEY, os.environ.get(GROK_API_KEY, None)
            )
        if self.api_key is None:
            raise PrerequisiteError(
                f"No {XAI_API_KEY} defined in environment and no api_key expliictly provided to grok provider"
            )

        # resolve base url
        self.base_url = (
            model_base_url(self.base_url, [XAI_BASE_URL, GROK_BASE_URL]) or "api.x.ai"
        )

        # save model args (streaming unset/"auto" streams when the caller
        # passes on_stream to generate; an explicit True/False overrides)
        self.streaming: bool | None = normalize_stream_arg(streaming, "streaming")
        self.disable_retry = disable_retry
        # fail fast when the SDK can't express service_tier rather than
        # TypeError-ing on every generate
        if service_tier is not None and not hasattr(usage_pb2, "ServiceTier"):
            raise PrerequisiteError(
                "ERROR: The service_tier model arg requires xai_sdk >= 1.17 "
                "(pip install --upgrade xai-sdk)."
            )
        self.service_tier = service_tier
        if self.disable_retry:
            # retrying may be disabled so we can accurately track waiting time
            # (challenging to track GRPC internal retries w/o monkey patching).
            # we also implement a custom retry_wait method which retries a bit
            # more aggressively (the default is for an outer retry which is is
            # presumed is only being hit after many internal retries)
            model_args["channel_options"] = [
                ("grpc.enable_retries", 0),
                ("grpc.service_config", "{}"),
            ]
        # held apart from model_args so model_client() can extend rather than
        # collide with it when adding the conversation id header
        self.client_metadata = _client_metadata(model_args.pop("metadata", None))
        self.model_args = model_args

        # initialize batcher
        self._batcher: GrokBatcher | None = None
        self._batch_client: AsyncClient | None = None
        self._batch_api_key: str | None = None

        # create client
        self.initialize()

    def is_grok_2(self) -> bool:
        return "grok-2" in self.model_family()

    def is_grok_3(self) -> bool:
        return "grok-3" in self.model_family()

    def is_grok_3_mini(self) -> bool:
        return "grok-3-mini" in self.model_family()

    def is_grok_4(self) -> bool:
        return "grok-4" in self.model_family()

    def is_grok_4_original(self) -> bool:
        """The original grok-4 release (deprecated 2026-05-15).

        Distinct from grok-4-fast / grok-4-1 / grok-4.20 / grok-4.3, which all
        contain "grok-4" in their name but accept `reasoning_effort`. The
        original grok-4 has reasoning but does NOT accept the parameter — the
        xAI API returns an error when it's set.
        https://docs.x.ai/developers/model-capabilities/text/reasoning
        """
        family = self.model_family()
        return (
            family == "grok-4"
            or family == "grok-4-latest"
            or family.startswith("grok-4-0709")
        )

    def is_grok_5(self) -> bool:
        return "grok-5" in self.model_family()

    def is_at_least_grok_4(self) -> bool:
        """Grok 4 or greater, including future versions and codename models."""
        return not self.is_grok_2() and not self.is_grok_3()

    def is_latest(self) -> bool:
        """Detect an xAI predeployment/codename model as the current frontier.

        xAI sometimes exposes pre-release models under internal code names
        (e.g. `sherlock-think`) that match none of the known naming
        conventions. Treat any such unrecognized name as the latest model so it
        gets frontier behavior. Mirrors OpenAI's `is_latest_model()` and
        the Anthropic provider's unlisted releases.
        """
        name = self.model_family().lower()
        if any(token in name for token in _NON_GENERATIVE_TOKENS):
            return False
        # known family naming — future grok versions are already covered by
        # is_at_least_grok_4() and the DB-miss branch of input_tokens_name()
        return "grok" not in name

    def model_client(self, conv_id: str | None = None) -> AsyncClient:
        metadata = self.client_metadata
        if conv_id is not None:
            metadata += ((GROK_CONV_ID_HEADER, conv_id),)
        return AsyncClient(
            api_key=self.api_key,
            api_host=self.base_url,
            timeout=3600,
            metadata=metadata or None,
            **self.model_args,
        )

    @override
    async def count_text_tokens(self, text: str) -> int:
        async with self.model_client() as client, _scope_cancellation_restored():
            tokens = await client.tokenize.tokenize_text(
                text=text, model=self.service_model_name()
            )
            return len(tokens)

    @override
    async def refresh_credentials(self) -> None:
        # Other requests build a client per call. The batcher shares one
        # client that its in-flight batch operations are using, so it gets a
        # new client rather than having this one closed under it.
        self.initialize()
        if self._batcher and self.api_key != self._batch_api_key:
            self._batch_client = self.model_client()
            self._batch_api_key = self.api_key
            await self._batcher.replace_client(self._batch_client)

    @override
    async def aclose(self) -> None:
        if self._batch_client:
            await self._batch_client.close()

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        # Batch mode is request-scoped via GenerateConfig, so resolve lazily here.
        self._resolve_batcher(config)

        # set start time
        start_time = time.monotonic()

        # prepare input for chat call
        grok_messages = await _grok_messages(input)
        grok_tools = [self._grok_tool(tool) for tool in tools]
        grok_tool_choice = (
            self._grok_tool_choice(tool_choice) if len(tools) > 0 else None
        )
        grok_params = self._grok_params(config)

        request = dict(
            model=self.service_model_name(),
            messages=[MessageToDict(m) for m in grok_messages],
            tools=[MessageToDict(t) for t in grok_tools],
            tool_choice=MessageToDict(grok_tool_choice)
            if isinstance(grok_tool_choice, chat_pb2.ToolChoice)
            else grok_tool_choice,
            **grok_params,
        )
        # batch requests share one long-lived client, so they can't carry a
        # per-conversation header (and aren't multi-turn conversations anyway)
        conv_id = None if self._batcher else _grok_conv_id()
        if conv_id is not None:
            request["metadata"] = {GROK_CONV_ID_HEADER: conv_id}

        if self._batcher and config.response_schema is not None:
            schema_model = json_schema_to_base_model(config.response_schema.json_schema)
            # Batch queue payloads are dict-shaped; encode full schema here so the
            # batcher can rehydrate protobuf ResponseFormat before submission.
            request["response_format"] = MessageToDict(
                chat_pb2.ResponseFormat(
                    format_type=chat_pb2.FormatType.FORMAT_TYPE_JSON_SCHEMA,
                    schema=json.dumps(schema_model.model_json_schema()),
                )
            )

        model_call = set_active_model_event_call(
            request=redact_grok_mcp_tools(request),
            filter=_grok_media_filter,
        )

        # what a stream delivered before it ended or failed: whether any output
        # arrived, and the last usage it reported (xai_sdk's accumulator copies
        # every chunk's usage, so a later chunk without usage would zero it)
        stream_output = False
        stream_usage: ModelUsage | None = None
        try:
            if self._batcher:
                # Batch requests carry response_format/schema to xAI; parse() is only
                # used in the direct path below.
                chat_response = await self._batcher.generate_for_request(request)
            else:
                async with self.model_client(conv_id) as client:
                    # chat call
                    chat = client.chat.create(
                        model=self.service_model_name(),
                        messages=grok_messages,
                        tools=grok_tools,
                        tool_choice=grok_tool_choice,
                        **grok_params,
                    )

                    # handle structured output
                    if config.response_schema is not None:
                        async with _scope_cancellation_restored():
                            chat_response, _ = await chat.parse(
                                json_schema_to_base_model(
                                    config.response_schema.json_schema
                                )
                            )
                    # stream the reponse for improved connectivity for long requests
                    elif self._resolve_streaming(config):
                        report_model_stream_start()
                        streamed_response: Response | None = None
                        async for streamed_response, chunk in chat.stream():
                            await _report_grok_stream_chunk(chunk)
                            stream_output = stream_output or _grok_chunk_has_output(
                                chunk
                            )
                            chunk_usage = _model_usage_from_sampling_usage(
                                chunk.proto.usage
                            )
                            if usage_reported(chunk_usage):
                                stream_usage = chunk_usage
                        if streamed_response is None:
                            raise NoStreamDataError(
                                "No response chunks received from streaming "
                                f"API for model {self.service_model_name()}"
                            )
                        chat_response = streamed_response
                    else:
                        async with _scope_cancellation_restored():
                            chat_response = await chat.sample()

            model_call.set_response(
                MessageToDict(chat_response._proto),  # noqa: SLF001  # dec-17-2026 baseline
                time.monotonic() - start_time,
            )

            output = self._model_output_from_response(chat_response, tools)
            if stream_usage is not None:
                output.usage = stream_usage
            return output, model_call
        except grpc.RpcError as ex:
            model_call.set_error(
                {"error": {"code": str(ex.code()), "details": ex.details()}},
                time.monotonic() - start_time,
            )
            converted: ModelOutput | Exception
            if ex.code() == grpc.StatusCode.PERMISSION_DENIED:
                handled = self._handle_grpc_permission_denied(ex)
                if handled:
                    converted = handled
                else:
                    raise ex
            elif ex.code() == grpc.StatusCode.INVALID_ARGUMENT:
                converted = self._handle_grpc_bad_request(ex)
            else:
                raise ex
            if isinstance(converted, ModelOutput):
                converted.usage = stream_usage
                converted._rejection = not stream_output and stream_usage is None
            return converted, model_call

    def _resolve_streaming(self, config: GenerateConfig) -> bool:
        """Whether to stream this generate call.

        An explicit `streaming` model arg wins; "auto" streams when the
        caller passed `on_stream` to `Model.generate()` — except when
        logprobs are requested: xai_sdk's stream accumulator never carries
        logprobs into the final response, so a display-only stream request
        must not degrade results (explicit `streaming=true` keeps its
        pre-existing lossy behavior).
        """
        if isinstance(self.streaming, bool):
            return self.streaming
        return model_stream_requested() and not config.logprobs

    def _resolve_batcher(self, config: GenerateConfig) -> None:
        if self._batcher or not (batch_config := normalized_batch_config(config.batch)):
            return

        if not self._batch_client:
            self._batch_client = self.model_client()
            self._batch_api_key = self.api_key

        self._batcher = GrokBatcher(
            self._batch_client,
            batch_config,
            batch_admin_retry_config(
                self.model_name,
                config,
                self.should_retry,
                qualified_model_name=self.qualified_model_name,
            ),
        )

    def is_auth_failure(self, ex: Exception) -> bool:
        return (
            isinstance(ex, grpc.RpcError)
            and ex.code() == grpc.StatusCode.UNAUTHENTICATED
        )

    @override
    def connection_key(self) -> str:
        """Scope adaptive concurrency per (key, model).

        A pool shared across models lets the faster model's signals push the
        adaptive limit past the slower model's actual ceiling (cram-down).
        Per-model scoping avoids that, at the cost of slight over-fragmentation
        when models actually share an upstream rate-limit budget.
        """
        return f"{self.initial_api_key}:{self.service_model_name()}"

    def should_retry(self, ex: BaseException) -> bool | RetryDecision:
        if isinstance(ex, grpc.RpcError):
            code = ex.code()
            # RESOURCE_EXHAUSTED is the gRPC equivalent of HTTP 429 — the only
            # one that indicates rate-limiting. UNKNOWN / UNAVAILABLE /
            # DEADLINE_EXCEEDED are infrastructure transients.
            if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
                return RetryDecision.rate_limit()
            if code in {
                grpc.StatusCode.UNKNOWN,
                grpc.StatusCode.UNAVAILABLE,
                grpc.StatusCode.DEADLINE_EXCEEDED,
            }:
                return RetryDecision.transient()
        return RetryDecision.no()

    @override
    def retry_wait(self) -> WaitBaseT | None:
        if self.disable_retry:
            return wait_exponential_jitter(max=(30 * 60))
        else:
            return None

    @override
    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup."""
        return f"grok/{self.service_model_name()}"

    @override
    def input_tokens_name(self) -> str:
        """Model name used for looking up model input tokens (context window)."""
        from inspect_ai.model._model_info import _get_model_info_direct

        # Codename/predeployment models (is_latest() folds into
        # is_at_least_grok_4()) and grok-named models not yet in the model-info
        # database (future versions, unknown snapshots) alias to the current
        # frontier so the context window / compaction match. Bump when a newer
        # frontier ships. Mirrors the other providers' input_tokens_name().
        if (
            self.is_at_least_grok_4()
            and _get_model_info_direct(self.canonical_name()) is None
        ):
            return FRONTIER_MODELS["grok"]
        return super().input_tokens_name()

    def _handle_grpc_bad_request(self, ex: grpc.RpcError) -> ModelOutput | Exception:
        """Map an INVALID_ARGUMENT context-overflow error to a model_length output.

        xAI's wording has varied ("prompt length" historically, the structured
        code "[input_too_large]" currently). Don't match "exceeds budget" alone:
        xAI uses budget language for reasoning-token limits too.
        """
        details = ex.details() or ""
        details_lower = details.lower()
        if any(
            marker in details_lower for marker in ("prompt length", "input_too_large")
        ):
            return ModelOutput.from_content(
                model=self.model_name, content=details, stop_reason="model_length"
            )
        else:
            return ex

    def _handle_grpc_permission_denied(self, ex: grpc.RpcError) -> ModelOutput | None:
        details = ex.details() or ""
        normalized_details = details.casefold()
        if (
            "safety_check" in normalized_details
            or "can't help with that request" in normalized_details
        ):
            return ModelOutput.from_content(
                model=self.model_name,
                content=details,
                stop_reason="content_filter",
                # xAI has no structured category; surface the error text as explanation
                stop_details=StopDetails(type="refusal", explanation=details),
            )
        else:
            return None

    def _grok_tool_choice(
        self, tool_choice: ToolChoice
    ) -> ToolMode | chat_pb2.ToolChoice:
        match tool_choice:
            case "any":
                return "required"
            case "auto":
                return "auto"
            case "none":
                return "none"
            case ToolFunction(name=name):
                return chat_pb2.ToolChoice(
                    mode="TOOL_MODE_REQUIRED", function_name=name
                )

    def _grok_tool(self, tool_info: ToolInfo) -> chat_pb2.Tool:
        web_search_options = self._get_grok_web_search_options(tool_info)
        if web_search_options is not None:
            return web_search(**web_search_options)
        elif self._is_internal_code_execution_tool(tool_info):
            return code_execution()
        elif is_mcp_server_tool(tool_info):
            mcp_config = mcp_server_config(tool_info)
            return mcp(
                server_url=mcp_config.url,
                server_label=mcp_config.name,
                server_description=mcp_config.name,
                allowed_tool_names=mcp_config.tools
                if isinstance(mcp_config.tools, list)
                else None,
                authorization=mcp_config.authorization_token,
                extra_headers=mcp_config.headers,
            )
        else:
            return tool(
                name=tool_info.name,
                description=tool_info.description,
                parameters=json_schema_dump(tool_info.parameters),
            )

    def _grok_params(self, config: GenerateConfig) -> dict[str, Any]:
        gconfig: dict[str, Any] = {}

        if config.max_tokens is not None:
            gconfig["max_tokens"] = config.max_tokens
        if config.seed is not None:
            gconfig["seed"] = config.seed
        # grok reasoning models (>= grok3) don't support these options
        if self.is_grok_2():
            if config.stop_seqs is not None:
                gconfig["stop"] = config.stop_seqs
            if config.frequency_penalty is not None:
                gconfig["frequency_penalty"] = config.frequency_penalty
            if config.presence_penalty is not None:
                gconfig["presence_penalty"] = config.presence_penalty
        if config.temperature is not None:
            gconfig["temperature"] = config.temperature
        if config.top_p is not None:
            gconfig["top_p"] = config.top_p
        if config.logprobs is not None:
            gconfig["logprobs"] = config.logprobs
        if config.top_logprobs is not None:
            gconfig["top_logprobs"] = config.top_logprobs
        if config.parallel_tool_calls is not None:
            gconfig["parallel_tool_calls"] = config.parallel_tool_calls

        if config.response_schema is not None:
            # we'll call chat.parse() above w/ the schema
            gconfig["response_format"] = "json_object"

        # grok-3-mini and grok-4-or-later variants (4-fast, 4.1, 4.20, 4.3,
        # 4.5, 4.6, 4.7, 5, plus future/codename models) accept reasoning_effort.
        # The *original* grok-4 reasons but rejects the parameter and must be
        # excluded.
        if config.reasoning_effort is not None and (
            self.is_grok_3_mini()
            or (self.is_at_least_grok_4() and not self.is_grok_4_original())
        ):
            match config.reasoning_effort:
                case "minimal" | "low":
                    gconfig["reasoning_effort"] = "low"
                case "medium":
                    gconfig["reasoning_effort"] = "medium"
                case "high":
                    gconfig["reasoning_effort"] = "high"
                case "xhigh" | "max" if self.is_grok_5():
                    # Grok 5 documents low/medium/high/max: `high` is the highest
                    # level at or below xhigh, and no xai_sdk release (as of
                    # 1.21) can send max
                    # https://docs.grok.com/developers/grok-5-beta
                    if config.reasoning_effort == "max":
                        warn_once(
                            logger,
                            "The xai_sdk package cannot send 'max' reasoning effort; sending 'high' for model "
                            f"{self.service_model_name()}.",
                        )
                    gconfig["reasoning_effort"] = "high"
                case "xhigh" | "max":
                    # passthrough is safe: the service downgrades xhigh to
                    # high on models that don't support it
                    if _sdk_supports_xhigh_effort() and not self.is_grok_3_mini():
                        gconfig["reasoning_effort"] = "xhigh"
                    else:
                        gconfig["reasoning_effort"] = "high"

        # batch requests are processed on xAI's own batch tier, so a
        # synchronous processing tier doesn't apply there
        if self.service_tier is not None and not self._batcher:
            gconfig["service_tier"] = self.service_tier

        # return encrypted reasoning blocks
        gconfig["use_encrypted_content"] = True

        return gconfig

    def _model_output_from_response(
        self, response: Response, tools: list[ToolInfo]
    ) -> ModelOutput:
        return ModelOutput(
            model=self.model_name,
            choices=[self._completion_choice_from_response(response, tools)],
            completion=response.content,
            usage=_model_usage_from_sampling_usage(response.usage),
            response_id=response.id or None,
        )

    def _completion_choice_from_response(
        self, response: Response, tools: list[ToolInfo]
    ) -> ChatCompletionChoice:
        # reasoning (use encrypted content if available)
        content: list[Content] = []
        if response.reasoning_content or response.encrypted_content:
            if response.encrypted_content:
                content.append(
                    ContentReasoning(
                        reasoning=response.encrypted_content,
                        redacted=True,
                        summary=response.reasoning_content
                        if response.reasoning_content
                        else None,
                    )
                )
            else:
                content.append(ContentReasoning(reasoning=response.reasoning_content))

        # partition tool calls into server and client
        server_tool_calls: list[chat_pb2.ToolCall] = []
        client_tool_calls: list[chat_pb2.ToolCall] = []
        for tool_call in response.tool_calls:
            if self._is_client_tool_call(tool_call, tools):
                client_tool_calls.append(tool_call)
            else:
                server_tool_calls.append(tool_call)

        # render server tool calls
        for tool_call in server_tool_calls:
            content.append(
                ContentToolUse(
                    tool_type=_tool_type_for_server_tool_call(tool_call),
                    id=tool_call.id,
                    name=tool_call.function.name,
                    arguments=tool_call.function.arguments,
                    result="",
                )
            )

        # content + citations
        if response.content or response.citations:
            response_content = ContentText(text=response.content)
            if response.citations:
                response_content.citations = [
                    UrlCitation(url=url) for url in response.citations
                ]
            content.append(response_content)

        # tool calls
        tool_calls: list[ToolCall] | None = None
        if client_tool_calls:
            tool_calls = [
                _tool_call_from_grok_call(tc, tools) for tc in client_tool_calls
            ]

        # logprobs
        logprobs = _logprobs_from_grok_logprobs(response.logprobs)

        return ChatCompletionChoice(
            message=ChatMessageAssistant(
                source="generate",
                content=content,
                tool_calls=tool_calls,
                model=self.model_name,
            ),
            stop_reason=_stop_reason_from_finish_reason(response.finish_reason),
            logprobs=logprobs,
        )

    def _get_grok_web_search_options(self, tool: ToolInfo) -> dict[str, object] | None:
        """Check if a tool is a Grok web search tool and return its options."""
        return (
            cast(dict[str, object], grok_options)
            if (
                self.is_at_least_grok_4()
                and tool.name == "web_search"
                and tool.options is not None
                and (grok_options := tool.options.get("grok", None)) is not None
            )
            else None
        )

    def _is_internal_web_search_tool(self, tool: ToolInfo) -> bool:
        return self._get_grok_web_search_options(tool) is not None

    def _is_internal_code_execution_tool(self, tool: ToolInfo) -> bool:
        if tool.name == "code_execution" and tool.options is not None:
            return "grok" in tool.options.get("providers", {})
        else:
            return False

    def _is_client_tool_call(
        self, tool_call: chat_pb2.ToolCall, tools: list[ToolInfo]
    ) -> bool:
        """Whether a returned tool call is for a client-side function tool.

        xAI sometimes types a call to a client function named
        `code_execution` as its built-in code execution tool, even though
        the request declared it as a plain function and the server did not
        run it. Trusting the reported type would render the call as a
        completed server tool use and never execute it. So when the request
        sent no native code execution tool, a code-execution-typed call whose
        name matches a tool sent as a function is treated as a call to that
        function. Other server types keep their reported type: a native web
        search call, for example, may legitimately share a name with a
        client function.
        """
        tool_call_type = get_tool_call_type(tool_call)
        if tool_call_type == "client_side_tool":
            return True
        if tool_call_type != "code_execution_tool" or any(
            self._is_internal_code_execution_tool(tool) for tool in tools
        ):
            return False
        return any(
            tool.name == tool_call.function.name
            and self._grok_tool(tool).HasField("function")
            for tool in tools
        )


async def _report_grok_stream_chunk(chunk: Chunk) -> None:
    """Report one streamed chunk to the model layer's stream observer.

    Text and reasoning stream as fragments; tool calls arrive whole (id, name
    and complete arguments in one chunk). Chunks carry the server's cumulative
    usage; report it when present (a proto3 zero means "not reported"), else a
    bare heartbeat for chunks with no content. Content deltas are gated on
    `model_stream_requested()` (see `report_model_stream_delta`); the
    usage/heartbeat progress channel runs regardless.
    """
    reported = False
    if model_stream_requested():
        if chunk.reasoning_content:
            await report_model_stream_delta(
                StreamReasoningEvent(reasoning=chunk.reasoning_content)
            )
            reported = True
        if chunk.content:
            await report_model_stream_delta(StreamTextEvent(text=chunk.content))
            reported = True
        for tool_call in chunk.tool_calls:
            await report_model_stream_delta(
                StreamToolCallEvent(
                    id=tool_call.id,
                    function=tool_call.function.name,
                    arguments=tool_call.function.arguments,
                )
            )
            reported = True
    completion_tokens = chunk.proto.usage.completion_tokens
    if completion_tokens > 0:
        report_model_stream_progress(completion_tokens)
    elif not reported:
        report_model_stream_progress()


def _grok_chunk_has_output(chunk: Chunk) -> bool:
    """Whether a streamed chunk delivered any output, in any of its outputs.

    Text, reasoning (plain or encrypted), tool calls and citations (inline or
    on the chunk) count; a chunk that only carries the role, a finish reason
    or usage does not.
    """
    return bool(chunk.proto.citations) or any(
        output.delta.content
        or output.delta.reasoning_content
        or output.delta.encrypted_content
        or output.delta.tool_calls
        or output.delta.citations
        for output in chunk.proto.outputs
    )


def _tool_call_from_grok_call(
    tool_call: chat_pb2.ToolCall, tools: list[ToolInfo]
) -> ToolCall:
    return parse_tool_call(
        id=tool_call.id,
        function=tool_call.function.name,
        arguments=tool_call.function.arguments,
        tools=tools,
    )


def _tool_type_for_server_tool_call(
    tool_call: chat_pb2.ToolCall,
) -> Literal["web_search", "code_execution"]:
    tool_call_type = get_tool_call_type(tool_call)
    if tool_call_type == "web_search_tool":
        return "web_search"
    elif tool_call_type == "code_execution_tool":
        return "code_execution"
    else:
        raise RuntimeError(f"Unexpcted server tool call type: {tool_call_type}")


def _stop_reason_from_finish_reason(finish_reason: str) -> StopReason:
    match finish_reason:
        case "REASON_STOP":
            return "stop"
        case "REASON_TOOL_CALLS":
            return "tool_calls"
        case "REASON_MAX_CONTEXT":
            return "model_length"
        case "REASON_MAX_LEN":
            return "max_tokens"
        case _:
            return "unknown"


def _logprobs_from_grok_logprobs(grok_logprobs: chat_pb2.LogProbs) -> Logprobs | None:
    if len(grok_logprobs.content) == 0:
        return None

    content = [
        Logprob(
            token=lp.token,
            logprob=lp.logprob,
            bytes=list(lp.bytes),
            top_logprobs=[
                TopLogprob(token=tlp.token, logprob=tlp.logprob, bytes=list(tlp.bytes))
                for tlp in lp.top_logprobs
            ],
        )
        for lp in grok_logprobs.content
    ]

    return Logprobs(content=content)


def _model_usage_from_sampling_usage(usage: usage_pb2.SamplingUsage) -> ModelUsage:
    cached = usage.cached_prompt_text_tokens or 0
    # xAI has been observed to report reasoning outside completion_tokens
    # (total = prompt + completion + reasoning). Fold it into output_tokens, as
    # for Google, so output limits and cost count it; the total check leaves
    # usage that already includes it (or reports no total) unchanged.
    reasoning = usage.reasoning_tokens or 0
    output_tokens = usage.completion_tokens
    if (
        reasoning > 0
        and usage.total_tokens >= usage.prompt_tokens + output_tokens + reasoning
    ):
        output_tokens += reasoning
    return ModelUsage(
        input_tokens=usage.prompt_tokens - cached,
        output_tokens=output_tokens,
        total_tokens=usage.total_tokens,
        input_tokens_cache_read=usage.cached_prompt_text_tokens,
        reasoning_tokens=usage.reasoning_tokens,
    )


async def _grok_messages(messages: list[ChatMessage]) -> list[chat_pb2.Message]:
    return [await _grok_message(message) for message in messages]


async def _grok_message(message: ChatMessage) -> chat_pb2.Message:
    match message:
        case ChatMessageSystem():
            return system(*(await _grok_content(message.content)))
        case ChatMessageUser():
            return user(*(await _grok_content(message.content)))
        case ChatMessageAssistant():
            return await _grok_assistant_message(message)
        case ChatMessageTool():
            return tool_result(
                f"Error: {message.error.message}" if message.error else message.text,
                tool_call_id=message.tool_call_id,
            )


async def _grok_assistant_message(message: ChatMessageAssistant) -> chat_pb2.Message:
    # assistant content and reasoning
    content: list[chat_pb2.Content] = []
    tool_calls: list[chat_pb2.ToolCall] = []
    reasoning_content: str | None = None
    encrypted_content: str | None = None
    if isinstance(message.content, str):
        content.append(chat_pb2.Content(text=message.content))
    else:
        for c in message.content:
            if isinstance(c, ContentReasoning):
                if c.redacted:
                    encrypted_content = c.reasoning
                else:
                    reasoning_content = c.reasoning
            elif isinstance(c, ContentToolUse):
                tool_calls.append(
                    chat_pb2.ToolCall(
                        id=c.id,
                        type=_grok_tool_call_type(c.tool_type),
                        function=chat_pb2.FunctionCall(
                            name=c.name, arguments=c.arguments
                        ),
                    )
                )
            else:
                content.append(await _grok_content_item(c))

    # tool calls
    if message.tool_calls is not None:
        for tool_call in message.tool_calls:
            tool_calls.append(
                chat_pb2.ToolCall(
                    id=tool_call.id,
                    type=chat_pb2.ToolCallType.TOOL_CALL_TYPE_CLIENT_SIDE_TOOL,
                    function=chat_pb2.FunctionCall(
                        name=tool_call.function,
                        arguments=json.dumps(tool_call.arguments),
                    ),
                )
            )

    # if content and tool calls are empty then fill with an empty assistant message
    if len(content) == 0 and len(tool_calls) == 0:
        content.append(chat_pb2.Content(text=""))

    # return message
    return chat_pb2.Message(
        role=chat_pb2.MessageRole.ROLE_ASSISTANT,
        content=content,
        reasoning_content=reasoning_content,
        encrypted_content=encrypted_content,
        tool_calls=tool_calls if len(tool_calls) > 0 else None,
    )


async def _grok_content(content: str | list[Content]) -> list[str | chat_pb2.Content]:
    if isinstance(content, str):
        return [content]
    else:
        return [await _grok_content_item(c) for c in content]


async def _grok_content_item(content: Content) -> chat_pb2.Content:
    if isinstance(content, ContentText):
        return chat_pb2.Content(text=content.text)
    elif isinstance(content, ContentImage):
        match content.detail:
            case "auto":
                detail = "DETAIL_AUTO"
            case "low":
                detail = "DETAIL_LOW"
            case "high" | "original":
                detail = "DETAIL_HIGH"
            case _:
                detail = "DETAIL_AUTO"

        return chat_pb2.Content(
            image_url={
                "image_url": inline_media_data_uri(content.image, "image"),
                "detail": detail,
            }
        )
    elif isinstance(content, ContentToolUse):
        return chat_pb2.Content(text=f"{content.name}: {content.arguments}")
    else:
        raise ValueError(f"Unexpected content type for grok api: {type(content)}")


def _grok_tool_call_type(
    tool_type: Literal["web_search", "mcp_call", "code_execution"],
) -> chat_pb2.ToolCallType:
    match tool_type:
        case "web_search":
            return chat_pb2.ToolCallType.TOOL_CALL_TYPE_WEB_SEARCH_TOOL
        case "mcp_call":
            return chat_pb2.ToolCallType.TOOL_CALL_TYPE_MCP_TOOL
        case "code_execution":
            return chat_pb2.ToolCallType.TOOL_CALL_TYPE_CODE_EXECUTION_TOOL


def _grok_media_filter(key: JsonValue | None, value: JsonValue) -> JsonValue:
    # remove images from raw api call
    if isinstance(value, dict) and "image_url" in value:
        value = copy(value)
        value.update(image_url=BASE_64_DATA_REMOVED)
    return value
