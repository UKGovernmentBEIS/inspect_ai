import asyncio
import base64
import functools
import hashlib
import json
import os
import ssl
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
from logging import getLogger
from typing import Any, Literal, NamedTuple, cast
from urllib.parse import urlsplit
from weakref import WeakSet

# SDK Docs: https://googleapis.github.io/python-genai/
import aiohttp
import anyio
import httpx
from google.genai import Client
from google.genai._extra_utils import (
    StreamContinuation,  # noqa: PLC2701  # google-genai's continuation logic is not public; reusing StreamContinuation keeps continuation requests in step with the SDK's
    merge_continuation_responses,  # noqa: PLC2701  # google-genai's continuation logic is not public; reusing it keeps merged continuation responses in step with the SDK's
)
from google.genai.errors import APIError, ClientError
from google.genai.types import (
    Candidate,
    Content,
    ContentListUnion,
    ContentListUnionDict,
    ContentUnion,
    CountTokensConfig,
    File,
    FinishReason,
    FunctionCall,
    FunctionCallingConfig,
    FunctionCallingConfigMode,
    FunctionDeclaration,
    FunctionResponse,
    GenerateContentConfig,
    GenerateContentResponse,
    GenerateContentResponsePromptFeedback,
    GenerateContentResponseUsageMetadata,
    GoogleSearch,
    HarmBlockThreshold,
    HarmCategory,
    HttpOptions,
    HttpRetryOptions,
    Image,
    Language,
    Outcome,
    Part,
    SafetySetting,
    SafetySettingDict,
    ThinkingConfig,
    ThinkingLevel,
    Tool,
    ToolCodeExecution,
    ToolConfig,
    ToolListUnion,
    ToolType,
)
from pydantic import BaseModel, JsonValue
from shortuuid import uuid
from typing_extensions import override

from inspect_ai._sentinel._sidecar._act import judged_before_next_request
from inspect_ai._sentinel._sidecar._http import SidecarHttpClient
from inspect_ai._sentinel._sidecar._received import (
    current_receiving,
    report_continued,
    report_earlier_usage,
)
from inspect_ai._util.constants import BASE_64_DATA_REMOVED, NO_CONTENT
from inspect_ai._util.content import (
    Content as InspectContent,
)
from inspect_ai._util.content import (
    ContentAudio,
    ContentData,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
)
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.http import (
    is_retryable_http_status,
    is_truncated_aiohttp_payload,
    parse_retry_after_from_exception,
)
from inspect_ai._util.http_defaults import default_async_client, default_timeout
from inspect_ai._util.httpx import httpx_should_retry_no_status_code
from inspect_ai._util.images import inline_media_data
from inspect_ai._util.kvstore import inspect_kvstore
from inspect_ai._util.logger import warn_once
from inspect_ai._util.trace import trace_message
from inspect_ai.log._samples import set_active_model_event_call
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    Logprob,
    Logprobs,
    ModelAPI,
    ModelOutput,
    ModelUsage,
    StopReason,
    TopLogprob,
)
from inspect_ai.model._chat_message import ChatMessageSystem
from inspect_ai.model._generate_config import has_image_output, normalized_batch_config
from inspect_ai.model._model import RetryDecision
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import (
    StopCategory,
    StopDetails,
    collect_stop_details,
    sum_usage,
    usage_input_tokens,
)
from inspect_ai.model._providers._google_batch import (
    GoogleBatcher,
    batch_request_dict,
    normalize_google_key,
)
from inspect_ai.model._providers._google_citations import (
    distribute_citations_to_text_parts,
    get_candidate_citations,
)
from inspect_ai.model._providers._google_computer_use import (
    computer_result_actions as computer_result_actions,
)
from inspect_ai.model._providers._google_computer_use import (
    computer_tool_result_parts,
    gemini_replay_action_name,
    gemini_replay_args,
    maybe_computer_use_tool,
    tool_call_from_gemini_computer_action,
)
from inspect_ai.model._providers._google_computer_use_name import (
    GEMINI_COMPUTER_ACTIONS,
)
from inspect_ai.model._providers._google_reasoning import (
    GEMINI_COMPUTER_ACTION_KEY,
    GEMINI_COMPUTER_ARGS_KEY,
    GEMINI_FUNCTION_CALL_ID_KEY,
    GEMINI_FUNCTION_KEY,
    gemini_3_plus,
    gemini_anchor_fits,
    gemini_anchors_with_functions,
    gemini_computer_calls,
    gemini_is_latest,
    gemini_shared_call_ids,
    gemini_supports_minimal_thinking,
    gemini_supports_xhigh_thinking,
    gemini_thinking_budget,
    gemini_thinking_level,
    gemini_thinking_only,
    gemini_version,
    is_gemini,
    is_gemini_1_5,
    is_gemini_2_0,
    is_gemini_2_5,
    is_gemini_3,
)
from inspect_ai.model._reasoning import (
    reasoning_to_think_tag,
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
    report_model_stream_restart,
    report_model_stream_start,
)
from inspect_ai.tool import (
    ToolCall,
    ToolChoice,
    ToolFunction,
    ToolInfo,
)
from inspect_ai.util._json import json_schema_dump
from inspect_ai.util._limit import usage_reported

from ._first_party import FRONTIER_MODELS
from ._gemini_function_calling import (
    DEFAULT_MALFORMED_FUNCTION_MESSAGE,
    MALFORMED_FUNCTION_RETRY_PROMPT,
    MAX_TOOL_CALLING_ATTEMPTS,
    malformed_function_apology,
    malformed_function_attempt,
)
from .util import (
    OAUTH_PLACEHOLDER_API_KEY,
    GoogleOAuthCredentials,
    model_base_url,
    normalize_stream_arg,
    resolve_google_credentials,
)
from .util.hooks import HttpHooks, HttpxHooks

logger = getLogger(__name__)


GOOGLE_API_KEY = "GOOGLE_API_KEY"
GEMINI_API_KEY = "GEMINI_API_KEY"
VERTEX_API_KEY = "VERTEX_API_KEY"
GOOGLE_CLOUD_QUOTA_PROJECT = "GOOGLE_CLOUD_QUOTA_PROJECT"
GOOGLE_USE_ADC = "GOOGLE_USE_ADC"


def _is_truthy(value: Any) -> bool:
    """Truthy check for boolean model args / env vars (repo convention)."""
    return str(value).lower() in ("true", "1", "yes")


def _parse_optional_bool(value: Any, name: str) -> bool | None:
    """Parse an optional boolean model arg (accepting bool or CLI string)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes"):
            return True
        if norm in ("false", "0", "no"):
            return False
    raise ValueError(f"{name} must be a boolean, got {value!r}.")


def _might_be_interactions_exception(
    ex: BaseException, *, used_interactions: bool
) -> bool:
    """Cheap pre-check avoiding eager import of `google_interactions` on GC errors."""
    mod = type(ex).__module__
    if (
        mod.startswith("google.genai._interactions")
        or mod.endswith(".google_interactions")
        or "._google_interactions_" in mod
    ):
        return True
    if type(ex).__name__ == "ContinuationInterruptedError":
        return True
    return used_interactions and mod.startswith(("httpx", "httpx2"))


_INTERACTIONS_ONLY_HARM_CATEGORIES: frozenset[str] = frozenset(
    {
        "jailbreak",
        "image_hate",
        "image_dangerous_content",
        "image_harassment",
        "image_sexually_explicit",
    }
)
_INTERACTIONS_AUTO_ROUTE_VALUE_KEYS: frozenset[str] = frozenset(
    {
        "previous_interaction_id",
        "agent",
        "agent_config",
        "environment",
        "service_tier",
    }
)
_INTERACTIONS_AUTO_ROUTE_BOOL_KEYS: frozenset[str] = frozenset({"background", "store"})
_INTERACTIONS_BUILTIN_ONLY_TOOLS: frozenset[str] = frozenset(
    {"file_search", "url_context", "google_maps"}
)
_INTERACTIONS_EXCEPTIONS: WeakSet[BaseException] = WeakSet()


def _decode_thought_signature(signature: str) -> bytes | None:
    """Decode a standard or URL-safe base64 thought signature without crashing."""
    cleaned = signature.strip()
    if not cleaned:
        return None
    padded = cleaned + "=" * (-len(cleaned) % 4)
    try:
        return base64.b64decode(
            padded.replace("-", "+").replace("_", "/").encode("ascii"),
            validate=True,
        )
    except (ValueError, UnicodeEncodeError):
        logger.warning("Ignoring invalid base64 thought_signature during replay.")
        return None


class _SentCredentials(NamedTuple):
    """The credentials google-genai sends with a model's requests."""

    kind: Literal["oauth", "api_key", "vertex", "none"]
    """OAuth on the Gemini API, an API key, a token on Vertex AI, or none, as to an API gateway."""
    held: Any = None
    """The OAuth credentials, the API key, or the `credentials` model arg of a Vertex AI model: None where Application Default Credentials are used."""

    @property
    def principal(self) -> tuple[str, object]:
        """What is equal only for models that send the same credentials.

        A sentinel sidecar's answer to a probe depends on the credentials the probe was sent with, so the task keeps one answer for each (`TaskSidecars`).
        """
        held = self.held
        return (self.kind, held if isinstance(held, str) or held is None else id(held))


@asynccontextmanager
async def _closing(client: httpx.AsyncClient | None) -> AsyncIterator[None]:
    """Close the client, if there is one, when the block exits."""
    try:
        yield
    finally:
        if client is not None:
            await client.aclose()


SAFETY_SETTINGS = "safety_settings"
DEFAULT_GOOGLE_HTTP_TIMEOUT = 60 * 60

# Per-document threshold for choosing inline over upload: documents whose
# base64-encoded bytes (a third larger than the raw bytes) are at most this
# size are sent inline; larger ones are uploaded through the Files API, which
# only the Gemini Developer API provides (Vertex AI has none). This is not
# Gemini's request limit: it measures a single document, so a request with
# several inline parts can be larger.
_MAX_INLINE_DOCUMENT_BYTES = 20 * 1024 * 1024


# Key under ContentReasoning.internal that links a redacted reasoning block
# to the function_call whose thought_signature it carries. Used to preserve
# part ordering on replay when a function_call appears at a specific position
# relative to other content blocks (visible thought, server tool calls).
_GEMINI_FUNCTION_CALL_ID_KEY = GEMINI_FUNCTION_CALL_ID_KEY

# Server-side tool_call types that we round-trip as ContentToolUse(tool_type="web_search").
# Anything outside this set is warned-and-skipped by server_tool_use_from_tool_call.
_SUPPORTED_SERVER_TOOL_TYPES: frozenset[ToolType] = frozenset(
    {ToolType.GOOGLE_SEARCH_WEB, ToolType.GOOGLE_SEARCH_IMAGE}
)
DEFAULT_SAFETY_SETTINGS: list[SafetySettingDict] = [
    {
        "category": HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY,
        "threshold": HarmBlockThreshold.BLOCK_NONE,
    },
    {
        "category": HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        "threshold": HarmBlockThreshold.BLOCK_NONE,
    },
    {
        "category": HarmCategory.HARM_CATEGORY_HARASSMENT,
        "threshold": HarmBlockThreshold.BLOCK_NONE,
    },
    {
        "category": HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        "threshold": HarmBlockThreshold.BLOCK_NONE,
    },
    {
        "category": HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        "threshold": HarmBlockThreshold.BLOCK_NONE,
    },
]


@dataclass
class _ContinuationChain:
    """The requests sent so far for one generate call (continuations and retries)."""

    responses: list[GenerateContentResponse] = field(default_factory=list)
    """Response of each request of this call that returned one, in order."""

    usage: ModelUsage | None = None
    """Usage reported by every request of this call so far.

    That includes a stream that failed (its last report). It is summed because
    each request is billed.
    """

    answered_usage: ModelUsage | None = None
    """Usage reported by the requests of this call that returned a response."""

    input_context_tokens: int | None = None
    """Input size of the first request, the one built from the generate input."""

    delivered: bool = False
    """Whether any request of this call so far delivered output or reported usage."""

    http_hooks: HttpHooks | None = None
    """Hooks tracking the requests under `request_id`."""

    request_id: str | None = None
    """Request id the requests are sent with."""

    record_sdk_responses: bool = False
    """Whether to record HTTP status and headers from SDK responses and errors.

    True on the `aiohttp` (`asyncio`) path where `HttpxHooks` sees no traffic,
    and False when `httpx_async_client` or a custom httpx `transport` carries
    requests.
    """

    time: float = 0
    """Time spent on the requests that returned responses."""

    def record_response(self, status: int, headers: Mapping[str, str] | None) -> bool:
        """Record a response's HTTP status and headers when SDK recording is enabled."""
        if (
            not self.record_sdk_responses
            or self.http_hooks is None
            or self.request_id is None
            or not isinstance(headers, Mapping)
        ):
            return False
        self.http_hooks.record_response(self.request_id, status, headers)
        return True

    def record_sdk_response(self, response: GenerateContentResponse) -> bool:
        """Record HTTP 200 status and headers attached to an SDK response.

        `google.genai.types.HttpResponse` carries only headers and body;
        non-200 responses raise `APIError` and go through `record_api_error`.
        """
        sdk_response = response.sdk_http_response
        if sdk_response is None:
            return False
        return self.record_response(200, sdk_response.headers)

    def record_api_error(self, ex: APIError) -> bool:
        """Record HTTP status and headers attached to an SDK `APIError`."""
        headers = getattr(ex.response, "headers", None)
        if not isinstance(headers, Mapping):
            return False
        for raw_status in (
            getattr(ex.response, "status", None),
            getattr(ex.response, "status_code", None),
            ex.code,
        ):
            if isinstance(raw_status, int) and not isinstance(raw_status, bool):
                return self.record_response(raw_status, headers)
        return False

    def add(
        self, response: GenerateContentResponse, delivered: bool | None = None
    ) -> None:
        """Add a request's response.

        Args:
            response: The response.
            delivered: Whether the request delivered output or reported usage
                (by default, whether the response has output, see
                `_has_output`, or reported usage).
        """
        self.responses.append(response)
        usage = usage_metadata_to_model_usage(response.usage_metadata)
        self.usage = sum_usage(self.usage, usage)
        self.answered_usage = sum_usage(self.answered_usage, usage)
        if len(self.responses) == 1:
            self.input_context_tokens = usage_input_tokens(usage)
        # A sentinel sidecar's refusal of a later request, such as a
        # continuation, counts the requests before it too, whatever error the
        # refusal reaches the provider's code as
        report_earlier_usage(self.answered_usage, self.input_context_tokens)
        self.delivered = self.delivered or (
            _has_output(response) or usage_reported(usage)
            if delivered is None
            else delivered
        )
        # the next request (a continuation or a malformed function call retry)
        # is a new one, not an HTTP retry of this one
        if self.http_hooks is not None and self.request_id is not None:
            self.time += self.http_hooks.restart_request(self.request_id)

    def add_failed(self, leg: "_StreamedLeg") -> None:
        """Add a streamed request that ended in an error, with what it received.

        Its usage is the last the stream reported. As the first request, that
        usage gives the call's input size.
        """
        usage = usage_metadata_to_model_usage(leg.usage)
        self.usage = sum_usage(self.usage, usage)
        if not self.responses:
            self.input_context_tokens = usage_input_tokens(usage)
        self.delivered = self.delivered or leg.delivered

    def end_request(self) -> float:
        """End the request id, returning the time spent on all its requests.

        Each request counts from its last attempt, so the SDK's failed
        attempts and retry waits are left out.
        """
        if self.http_hooks is None or self.request_id is None:
            return self.time
        return self.time + self.http_hooks.end_request(self.request_id)

    def model_call_response(self) -> Any:
        """The model call's response: the one response, or all of them.

        A continuation's request is the request before it plus that response's
        `continuation_token`; a malformed function call retry's request adds
        the retry messages to the contents.
        """
        return (
            self.responses[0]
            if len(self.responses) == 1
            else {"responses": self.responses}
        )


class _StreamedLeg:
    """The chunks of one streamed request, accumulated into one response."""

    def __init__(self) -> None:
        self.parts: dict[int, list[Part]] = {}
        self.candidates: dict[int, Candidate] = {}
        self.finish_reasons: dict[int, FinishReason] = {}
        # the latest checkpoint token of each candidate and how many of its
        # parts it covers
        self.checkpoints: dict[int, tuple[bytes, int]] = {}
        self.usage: GenerateContentResponseUsageMetadata | None = None
        self.checkpoint_usage: GenerateContentResponseUsageMetadata | None = None
        self.prompt_feedback: GenerateContentResponsePromptFeedback | None = None
        self.last_chunk: GenerateContentResponse | None = None
        # whether a chunk carried output or reported usage
        self.delivered = False

    @property
    def finished(self) -> bool:
        """Whether the stream ended with a finish reason or prompt feedback."""
        return 0 in self.finish_reasons or self.prompt_feedback is not None

    @property
    def discarded(self) -> bool:
        """Whether parts after the last checkpoint were reported to observers."""
        checkpoint = self.checkpoints.get(0)
        return len(self.parts.get(0, [])) > (checkpoint[1] if checkpoint else 0)

    async def add(self, chunk: GenerateContentResponse) -> None:
        """Add a chunk, reporting its progress and content to stream observers."""
        self.last_chunk = chunk
        if chunk.usage_metadata is not None:
            self.usage = chunk.usage_metadata
        if _has_output(chunk) or usage_reported(
            usage_metadata_to_model_usage(chunk.usage_metadata)
        ):
            self.delivered = True
        if chunk.prompt_feedback is not None:
            self.prompt_feedback = chunk.prompt_feedback

        # report cumulative output tokens when the chunk carries usage
        # (candidates + thoughts, matching usage_metadata_to_model_usage's
        # output_tokens convention), else a bare heartbeat
        output_tokens: int | None = None
        if chunk.usage_metadata is not None:
            output_tokens = _output_token_count(chunk.usage_metadata) or None
        report_model_stream_progress(output_tokens)

        for candidate in chunk.candidates or []:
            if candidate.index is None:
                continue
            idx = candidate.index
            parts = self.parts.setdefault(idx, [])
            self.candidates[idx] = candidate
            if candidate.finish_reason is not None:
                self.finish_reasons[idx] = candidate.finish_reason
            if candidate.content and candidate.content.parts:
                parts.extend(candidate.content.parts)
                # report content deltas for the first candidate only —
                # interleaving multiple candidates' fragments into the
                # single delta stream would corrupt accumulating
                # consumers
                if idx == 0:
                    for part in candidate.content.parts:
                        await _report_stream_part_delta(part)
            if candidate.continuation_token:
                self.checkpoints[idx] = (candidate.continuation_token, len(parts))
                self.checkpoint_usage = self.usage

        # usage that arrives before any part after the checkpoint (on the
        # checkpoint's chunk or a later metadata-only one) is the checkpoint's
        if (
            chunk.usage_metadata is not None
            and 0 in self.checkpoints
            and not self.discarded
        ):
            self.checkpoint_usage = self.usage

    def response(
        self, cut_off: bool, continued: bool
    ) -> GenerateContentResponse | None:
        """The response streamed so far, or None if no chunk arrived.

        The response of a request in a continued turn (`continued`) keeps a
        thought signature with no output text before it in the request as its
        own part, as the continuation's merge keeps parts.

        A cut-off response keeps only the parts up to the last checkpoint (the
        next request resumes from there). Its usage and metadata are
        approximate, as an interrupted stream is rare: see `_cut_off_usage`,
        and a trimmed candidate drops its grounding and citation metadata, as
        it may cite the discarded text.
        """
        if self.last_chunk is None:
            return None
        candidates: list[Candidate] = []
        for idx in sorted(self.parts):
            parts = self.parts[idx]
            checkpoint = self.checkpoints.get(idx)
            kept = parts[: checkpoint[1] if checkpoint else 0] if cut_off else parts
            trimmed = len(kept) < len(parts)
            last = self.candidates[idx]
            candidates.append(
                Candidate(
                    content=Content(
                        parts=_merge_streamed_parts(kept, continued), role="model"
                    ),
                    finish_reason=None if cut_off else self.finish_reasons.get(idx),
                    safety_ratings=last.safety_ratings,
                    citation_metadata=None if trimmed else last.citation_metadata,
                    token_count=last.token_count,
                    grounding_metadata=None if trimmed else last.grounding_metadata,
                    avg_logprobs=last.avg_logprobs,
                    continuation_token=checkpoint[0] if checkpoint else None,
                    index=idx,
                )
            )
        return GenerateContentResponse(
            candidates=candidates,
            usage_metadata=self._cut_off_usage() if cut_off else self.usage,
            prompt_feedback=self.prompt_feedback,
            model_version=self.last_chunk.model_version,
            response_id=self.last_chunk.response_id,
        )

    def _cut_off_usage(self) -> GenerateContentResponseUsageMetadata | None:
        """Usage of a cut-off request, approximate when it discarded output.

        The request is billed the usage it reported, with its prompt wherever
        that report arrived. When it discarded output, its output tokens are
        those reported at the checkpoint, or none if no usage came by then.
        """
        if self.usage is None or not self.discarded:
            return self.usage
        if self.checkpoint_usage is not None:
            return self.checkpoint_usage
        return self.usage.model_copy(
            update={
                "candidates_token_count": None,
                "candidates_tokens_details": None,
                "thoughts_token_count": None,
                "total_token_count": (self.usage.total_token_count or 0)
                - _output_token_count(self.usage),
            }
        )


def _has_output(response: GenerateContentResponse) -> bool:
    """Whether a response or chunk has output: a candidate's part or finish reason.

    A candidate with neither only announces the message.
    """
    return any(
        (candidate.content is not None and bool(candidate.content.parts))
        or candidate.finish_reason is not None
        for candidate in response.candidates or []
    )


def _output_token_count(usage: GenerateContentResponseUsageMetadata | None) -> int:
    """Output tokens of a usage report: candidates and thoughts."""
    if usage is None:
        return 0
    return (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)


def _merge_streamed_parts(
    accumulated_parts: list[Part], keep_unattached_signatures: bool = False
) -> list[Part]:
    """Join a streamed candidate's text and thought fragments into whole parts.

    A signed image, code execution result or server tool call or response is
    kept as it came. Any other signed part without text is taken as a bare
    signature (metadata such as `part_metadata` is not content): it goes on
    the output text before it; with no such text it is dropped, unless
    `keep_unattached_signatures`, which keeps its part as it came.
    """
    merged_parts: list[Part] = []
    thinking_texts: list[str] = []
    output_texts: list[str] = []

    for part in accumulated_parts:
        if part.thought_signature:
            if thinking_texts:
                merged_parts.append(Part(thought=True, text="".join(thinking_texts)))
                thinking_texts = []

            if part.text:
                combined_text = "".join(output_texts) + part.text
                merged_parts.append(
                    Part(
                        thought_signature=part.thought_signature,
                        text=combined_text,
                    )
                )
                output_texts = []
            elif part.function_call or part.executable_code:
                if output_texts:
                    merged_parts.append(Part(text="".join(output_texts)))
                    output_texts = []

                if part.function_call:
                    merged_parts.append(
                        Part(
                            thought_signature=part.thought_signature,
                            function_call=part.function_call,
                        )
                    )
                elif part.executable_code:
                    merged_parts.append(
                        Part(
                            thought_signature=part.thought_signature,
                            executable_code=part.executable_code,
                        )
                    )
            elif (
                part.inline_data
                or part.code_execution_result
                or part.tool_call
                or part.tool_response
            ):
                if output_texts:
                    merged_parts.append(Part(text="".join(output_texts)))
                    output_texts = []
                merged_parts.append(part)
            else:
                if output_texts:
                    merged_parts.append(
                        Part(
                            thought_signature=part.thought_signature,
                            text="".join(output_texts),
                        )
                    )
                    output_texts = []
                elif keep_unattached_signatures:
                    merged_parts.append(part)

        elif part.thought is True and part.text:
            if output_texts:
                merged_parts.append(Part(text="".join(output_texts)))
                output_texts = []
            thinking_texts.append(part.text)
        elif part.text:
            if thinking_texts:
                merged_parts.append(Part(thought=True, text="".join(thinking_texts)))
                thinking_texts = []
            output_texts.append(part.text)
        else:
            if thinking_texts:
                merged_parts.append(Part(thought=True, text="".join(thinking_texts)))
                thinking_texts = []
            if output_texts:
                merged_parts.append(Part(text="".join(output_texts)))
                output_texts = []
            merged_parts.append(part)

    if thinking_texts:
        merged_parts.append(Part(thought=True, text="".join(thinking_texts)))
    if output_texts:
        merged_parts.append(Part(text="".join(output_texts)))
    return merged_parts


class CategorizedTools(NamedTuple):
    google_search: GoogleSearch | None
    code_execution: ToolCodeExecution | None
    computer_use: Tool | None
    function_declarations: list[FunctionDeclaration]


class GoogleGenAIAPI(ModelAPI):
    # Class-level default so should_retry() is safe on bare instances that
    # bypass __init__ (tests probe retry classification via __new__).
    _oauth = False

    def __init__(
        self,
        model_name: str,
        base_url: str | None,
        api_key: str | None,
        config: GenerateConfig = GenerateConfig(),
        api_version: str | None = None,
        interactions_api: bool | None = None,
        interactions_store: bool | None = None,
        background: bool | None = None,
        service_tier: str | None = None,
        **model_args: Any,
    ) -> None:
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            api_key_vars=[GOOGLE_API_KEY, VERTEX_API_KEY],
            config=config,
        )

        # record api version
        self.api_version = api_version

        # Interactions API protocol toggles (mirroring OpenAIAPI responses_api)
        self.interactions_api: bool | None = _parse_optional_bool(
            interactions_api, "interactions_api"
        )
        self.interactions_store: bool | None = _parse_optional_bool(
            interactions_store, "interactions_store"
        )
        self.background: bool | None = _parse_optional_bool(background, "background")
        if service_tier is None:
            self.service_tier: str | None = None
        else:
            from ._google_interactions_common import normalize_service_tier

            self.service_tier = normalize_service_tier(service_tier)
        if self.interactions_api is False:
            for ignored_name, ignored_val in (
                ("interactions_store", self.interactions_store),
                ("background", self.background),
                ("service_tier", self.service_tier),
            ):
                if ignored_val is not None:
                    warn_once(
                        logger,
                        f"Google '{ignored_name}' only applies to the Interactions API "
                        "and is ignored when interactions_api=False.",
                    )
        elif self.background is True and self.interactions_store is False:
            raise ValueError(
                "Interactions API background=True requires store=True "
                "(cannot combine background=True with interactions_store=False)."
            )

        # the endpoint a client of this model resolves (`_client_endpoint`)
        self._resolved_endpoint: str | None = None

        # set when the countTokens endpoint returns 404 (no route for this
        # configuration); later counts use the local estimate
        self._count_tokens_unavailable = False

        # record streaming preference (unset/"auto" streams when the caller
        # passes on_stream to generate; an explicit True/False overrides)
        self.streaming: bool | None = normalize_stream_arg(
            model_args.pop("streaming", None), "streaming"
        )

        # pick out user-provided safety settings and merge against defaults.
        # Keep raw Interactions overrides without importing Interactions modules
        # on default GenerateContent initialization.
        self.safety_settings: list[SafetySettingDict] = [
            setting.copy() for setting in DEFAULT_SAFETY_SETTINGS
        ]
        self._has_interactions_safety = False
        self._raw_interactions_safety_overrides: dict[str, str] = {}
        if SAFETY_SETTINGS in model_args:

            def update_safety_setting(
                category: HarmCategory, threshold: HarmBlockThreshold
            ) -> None:
                for setting in self.safety_settings:
                    if setting["category"] == category:
                        setting["threshold"] = threshold
                        break

            raw_safety = model_args.get(SAFETY_SETTINGS)
            if isinstance(raw_safety, str):
                raw_safety = json.loads(raw_safety)
            if not isinstance(raw_safety, dict):
                raise ValueError(f"{SAFETY_SETTINGS} must be dictionary.")

            standard_safety: dict[str, Any] = {}
            interactions_overrides: dict[str, str] = {}
            for key, value in raw_safety.items():
                if not isinstance(key, str):
                    raise ValueError(f"Unexpected type for harm category: {key}")
                if not isinstance(value, str):
                    raise ValueError(
                        f"Unexpected type for harm block threshold: {value}"
                    )
                norm_key = key.strip().lower().removeprefix("harm_category_")
                interactions_overrides[key] = value
                if (
                    self.interactions_api is not False
                    and norm_key in _INTERACTIONS_ONLY_HARM_CATEGORIES
                ):
                    self._has_interactions_safety = True
                elif self.interactions_api is not True:
                    standard_safety[key] = value

            if standard_safety and not self._always_uses_interactions_api():
                user_safety_settings = parse_safety_settings(standard_safety)
                for safety_setting in user_safety_settings:
                    if safety_setting["category"] and safety_setting["threshold"]:
                        update_safety_setting(
                            safety_setting["category"], safety_setting["threshold"]
                        )
            elif self._always_uses_interactions_api() and interactions_overrides:
                from ._google_interactions_input import interactions_safety_settings

                interactions_safety_settings(interactions_overrides)

            if self.interactions_api is not False and interactions_overrides:
                self._raw_interactions_safety_overrides = interactions_overrides

            del model_args[SAFETY_SETTINGS]

        # extract any service prefix from model name
        parts = model_name.split("/")
        if len(parts) > 1:
            self.service: str | None = parts[0]
        else:
            self.service = None

        # vertex can also be forced by the GOOGLE_GENAI_USE_VERTEX_AI flag
        if self.service is None:
            if os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "").lower() == "true":
                self.service = "vertex"

        # ensure we haven't specified an invalid service
        if self.service is not None and self.service != "vertex":
            raise RuntimeError(
                f"Invalid service name for google: {self.service}. "
                + "Currently 'vertex' is the only supported service."
            )

        # raise if we are using trio (google-genai's Vertex async token refresh
        # and Interactions async hook adapters rely on asyncio)
        self._check_trio_supported()

        # OAuth / ADC state — only used on the Gemini Developer API path (set in
        # the standard-endpoint branch below, along with the class-level _oauth
        # default). Initialized here so the vertex path also carries these
        # attributes.
        self._credentials: GoogleOAuthCredentials | None = None
        self._quota_project_id: str | None = None

        # handle auth (vertex or standard google api key)
        if self.is_vertex():
            if _is_truthy(model_args.pop("use_adc", False)):
                raise PrerequisiteError(
                    "The `use_adc` model arg applies only to the Gemini Developer "
                    "API endpoint. Vertex AI authenticates with Application Default "
                    "Credentials natively (optionally pass `credentials` as a model "
                    "arg to use an explicit credentials object)."
                )

            # see if we are running in express mode (propagate api key if we are)
            # https://cloud.google.com/vertex-ai/generative-ai/docs/start/express-mode/overview
            vertex_api_key = os.environ.get(VERTEX_API_KEY, None)
            if vertex_api_key and not self.api_key:
                self.api_key = vertex_api_key

            # When not using express mode the GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION
            # environment variables should be set, OR the 'project' and 'location' should be
            # passed within the model_args.
            # https://cloud.google.com/vertex-ai/generative-ai/docs/gemini-v2
            if not vertex_api_key:
                if not os.environ.get(
                    "GOOGLE_CLOUD_PROJECT", None
                ) and not model_args.get("project", None):
                    raise PrerequisiteError(
                        "Google provider requires either the GOOGLE_CLOUD_PROJECT environment variable "
                        + "or the 'project' custom model arg (-M) when running against vertex."
                    )
                if not os.environ.get(
                    "GOOGLE_CLOUD_LOCATION", None
                ) and not model_args.get("location", None):
                    raise PrerequisiteError(
                        "Google provider requires either the GOOGLE_CLOUD_LOCATION environment variable "
                        + "or the 'location' custom model arg (-M) when running against vertex."
                    )

            # custom base_url
            self.base_url = model_base_url(
                self.base_url, ["GOOGLE_VERTEX_BASE_URL", "VERTEX_BASE_URL"]
            )

        # normal google endpoint (Gemini Developer API)
        else:
            # OAuth / ADC support for the dev endpoint. Opted into per-model
            # via `-M use_adc` (so a run can mix OAuth and API-key models),
            # with the GOOGLE_USE_ADC environment variable providing the
            # default (so an environment can switch to OAuth without editing
            # commands).
            use_adc_arg = model_args.pop("use_adc", None)
            if use_adc_arg is not None:
                use_adc = _is_truthy(use_adc_arg)
            else:
                # An explicitly supplied API key takes precedence over the
                # ambient environment default. Keep an explicit use_adc=true
                # opt-in authoritative so callers can deliberately choose ADC.
                use_adc = (
                    _is_truthy(os.environ.get(GOOGLE_USE_ADC, "")) and not self.api_key
                )
            scopes = model_args.pop("scopes", None)
            quota_project_id = model_args.pop("quota_project_id", None)

            # Explicit credentials objects are deliberately unsupported:
            # get_model() memoization serializes object-valued model args as
            # None in its cache key, so two models with different credentials
            # would silently share one cached instance (and principal).
            if "credentials" in model_args:
                raise PrerequisiteError(
                    "Explicit `credentials` objects are not supported for the "
                    "Gemini Developer API endpoint. Use `-M use_adc=true` with "
                    "Application Default Credentials instead (e.g. `gcloud auth "
                    "application-default login` or GOOGLE_APPLICATION_CREDENTIALS)."
                )

            if use_adc:
                # OAuth: load ADC and carry the bearer token + quota header
                # ourselves (genai's dev client can't take credentials).
                self._oauth = True
                self._credentials = resolve_google_credentials(scopes)
                self._quota_project_id = quota_project_id or os.environ.get(
                    GOOGLE_CLOUD_QUOTA_PROJECT
                )
            elif not self.api_key:
                # read api key from env
                self.api_key = os.environ.get(GOOGLE_API_KEY, None)
                # fail fast, with pointers to both auth paths, when there is no
                # auth at all (GEMINI_API_KEY is honored by the genai SDK)
                if not self.api_key and not os.environ.get(GEMINI_API_KEY, None):
                    raise PrerequisiteError(
                        "No authentication for the Google provider: set the "
                        f"{GOOGLE_API_KEY} (or {GEMINI_API_KEY}) environment "
                        "variable, or use OAuth / Application Default Credentials "
                        f"via `-M use_adc=true` or {GOOGLE_USE_ADC}=true."
                    )

            # custom base_url
            self.base_url = model_base_url(self.base_url, "GOOGLE_BASE_URL")

        # save model args
        self.model_args = model_args

        # initialize batcher
        self._batcher: GoogleBatcher | None = None

        # made when a sentinel sidecar is first looked for (`proxy_endpoint`)
        self._sidecar_client: SidecarHttpClient | None = None
        self._vertex_credentials: GoogleOAuthCredentials | None = None

    def is_vertex(self) -> bool:
        return self.service == "vertex"

    def _always_uses_interactions_api(self) -> bool:
        """Whether this model instance routes every call to the Interactions API."""
        if self.interactions_api is False:
            return False
        if self.interactions_api is True:
            return True
        return bool(
            self.interactions_store is True
            or self.background is True
            or self.service_tier is not None
            or self._has_interactions_safety
        )

    def _check_trio_supported(self, *, for_interactions: bool = False) -> None:
        """Raise when Vertex AI or the Interactions API runs under Trio."""
        from inspect_ai._util._async import current_async_backend

        if current_async_backend() != "trio":
            return
        if self.is_vertex():
            raise PrerequisiteError(
                "ERROR: The Google Vertex AI provider does not work with the trio async backend."
            )
        if for_interactions or self._always_uses_interactions_api():
            raise PrerequisiteError(
                "ERROR: The Gemini Interactions API does not work with the trio async backend."
            )

    def uses_interactions_api(
        self, tools: list[ToolInfo], config: GenerateConfig
    ) -> bool:
        """Whether `generate()` dispatches this request to the Interactions API.

        Explicit `interactions_api=False` always stays on GenerateContent.
        Explicit `interactions_api=True` always uses Interactions API.
        When unset (`None`), auto-routes only when an Interactions-only feature
        is configured (`interactions_store=True`, `background=True`,
        `service_tier`, Interactions-only safety settings or `extra_body`, or
        active Interactions-only built-in tools). Remote MCP execution requires
        explicit `interactions_api=True` and does not auto-route.
        """
        if self.interactions_api is False:
            return False
        if self._always_uses_interactions_api():
            return True
        if isinstance(config.extra_body, Mapping) and config.extra_body:
            for key in _INTERACTIONS_AUTO_ROUTE_VALUE_KEYS:
                val = config.extra_body.get(key)
                if val is not None and val != "":
                    return True
            if any(
                config.extra_body.get(key) is True
                for key in _INTERACTIONS_AUTO_ROUTE_BOOL_KEYS
            ):
                return True
        if not tools or config.internal_tools is False:
            return False
        if not (self.is_gemini() and not self.is_gemini_1_5()):
            return False

        for tool in tools:
            options = tool.options if isinstance(tool.options, Mapping) else {}
            opt_type = options.get("type")
            if opt_type in _INTERACTIONS_BUILTIN_ONLY_TOOLS or any(
                (val := options.get(key)) is True or isinstance(val, Mapping)
                for key in _INTERACTIONS_BUILTIN_ONLY_TOOLS
            ):
                return True
        return False

    def _effective_api_version(self) -> str | None:
        """API version to pass to the SDK.

        Default the Gemini Developer API to `v1beta` (the SDK defaults to `v1`).
        Return `None` for Vertex or when `GOOGLE_GENAI_API_VERSION` is set so the
        SDK resolves the version itself.
        """
        if self.api_version is not None:
            return self.api_version
        if self.is_vertex() or os.environ.get("GOOGLE_GENAI_API_VERSION"):
            return None
        return "v1beta"

    def _http_options(self, config: GenerateConfig | None = None) -> HttpOptions:
        """HTTP options for a client that sends requests.

        `retry_options` with one attempt turns off google-genai's own retries:
        without it, the SDK's aiohttp transport retries a failed connection
        once, after a sleep, where Inspect's retry loop never sees it.
        `should_retry()` handles the connection error instead.
        """
        http_options = HttpOptions(
            base_url=self.base_url,
            api_version=self._effective_api_version(),
            retry_options=HttpRetryOptions(attempts=1),
        )

        if config is not None and config.timeout is not None:
            http_options.timeout = config.timeout * 1000
        elif http_options.timeout is None:
            http_options.timeout = DEFAULT_GOOGLE_HTTP_TIMEOUT * 1000

        return http_options

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        extra_body = _google_config_extra_body(config)
        use_interactions = self.uses_interactions_api(tools, config)
        self._check_trio_supported(for_interactions=use_interactions)

        await self._ensure_oauth_token()

        if use_interactions:
            if normalized_batch_config(config.batch):
                raise NotImplementedError(
                    "Batch inference is not supported with the Gemini Interactions API."
                )
            from .google_interactions import generate_interactions

            interactions_config = (
                config.model_copy(update={"extra_body": extra_body})
                if extra_body is not None
                else config
            )
            http_options = self._http_options(interactions_config)
            chain_scope = self._interactions_chain_scope(
                http_options, interactions_config
            )
            async with self._managed_client(
                http_options, for_interactions=True
            ) as client:
                async_httpx_client = _client_async_httpx(client)
                interactions_hooks: HttpHooks = (
                    HttpxHooks(async_httpx_client, api=self)
                    if async_httpx_client is not None
                    else HttpHooks(api=self)
                )
                try:
                    return await generate_interactions(
                        client=client,
                        http_hooks=interactions_hooks,
                        model_name=self.service_model_name(),
                        input=input,
                        tools=tools,
                        tool_choice=tool_choice,
                        config=interactions_config,
                        model_info=self,
                        explicit_safety_settings=self._raw_interactions_safety_overrides,
                        interactions_store=self.interactions_store,
                        background=self.background,
                        service_tier=self.service_tier,
                        streaming=self.streaming,
                        refresh_oauth=(
                            self._refresh_oauth_token
                            if self._oauth and self._credentials is not None
                            else None
                        ),
                        chain_scope=chain_scope,
                        async_httpx_client=async_httpx_client,
                    )
                except Exception as ex:
                    with suppress(TypeError):
                        _INTERACTIONS_EXCEPTIONS.add(ex)
                    raise

        # http options
        http_options = self._http_options(config)

        # resolve batcher as required
        self._resolve_batcher(config, http_options)

        # An agent call through a sentinel sidecar is sent with httpx: the
        # hooks that sign its requests and make sure of the sample's
        # registration at the sidecar (`HttpxHooks`) run on httpx only, and
        # google-genai sends with aiohttp under asyncio unless it is given an
        # httpx client. google-genai doesn't close a client it was given. An
        # httpx client the options already carry is kept, as `model_client`
        # keeps one under trio.
        sidecar_transport = (
            default_async_client(verify=self._ssl_context())
            if current_receiving() is not None
            and http_options.httpx_async_client is None
            else None
        )
        if sidecar_transport is not None:
            http_options.httpx_async_client = sidecar_transport

        # create client and manage its lifetime to this call
        async with (
            _closing(sidecar_transport),
            self._managed_client(http_options) as client,
        ):
            # create hooks and allocate request
            async_httpx_client = _client_async_httpx(client)
            if async_httpx_client is not None:
                http_hooks: HttpHooks = HttpxHooks(async_httpx_client, api=self)
            else:
                http_hooks = HttpHooks(api=self)
            with http_hooks.request() as request_id:
                # Create google-genai types.
                gemini_contents = await as_chat_messages(
                    client, input, emulate_reasoning=not self.is_gemini_thinking()
                )
                has_native_tools, gemini_tools = (
                    self.chat_tools(tools) if len(tools) > 0 else (False, None)
                )
                if gemini_native_tool_combination(gemini_tools):
                    gemini_tool_config = gemini_native_tool_combination_config(
                        tool_choice
                    )
                elif not has_native_tools and len(tools) > 0:
                    gemini_tool_config = chat_tool_config(tool_choice)
                else:
                    gemini_tool_config = None
                system_instruction = await extract_system_message_as_parts(
                    client, input
                )
                # Map modalities to Google's response_modalities
                response_modalities = None
                if config.modalities:
                    if has_image_output(config.modalities):
                        response_modalities = ["TEXT", "IMAGE"]
                    else:
                        raise PrerequisiteError(
                            f"Unsupported modalities for Google: {config.modalities}"
                        )

                parameters = GenerateContentConfig(
                    http_options=HttpOptions(
                        headers={HttpHooks.REQUEST_ID_HEADER: request_id}
                        | (config.extra_headers or {}),
                        extra_body=extra_body,
                    ),
                    temperature=config.temperature,
                    top_p=config.top_p,
                    top_k=config.top_k,
                    max_output_tokens=config.max_tokens,
                    stop_sequences=config.stop_seqs,
                    candidate_count=config.num_choices,
                    presence_penalty=config.presence_penalty,
                    frequency_penalty=config.frequency_penalty,
                    seed=config.seed,
                    response_logprobs=config.logprobs,
                    logprobs=config.top_logprobs,
                    safety_settings=safety_settings_to_list(self.safety_settings),
                    tools=gemini_tools,
                    tool_config=gemini_tool_config,
                    system_instruction=system_instruction,  # type: ignore[arg-type]
                    thinking_config=self.chat_thinking_config(config),
                    response_modalities=response_modalities,
                    # continuations are sent by `_generate_with_continuations`
                    # so that every leg is billed and logged
                    automatic_continuation=False,
                )
                if config.response_schema is not None:
                    parameters.response_mime_type = "application/json"
                    parameters.response_json_schema = json_schema_dump(
                        config.response_schema.json_schema
                    )

                model_call = start_model_call(
                    contents=gemini_contents,  # type: ignore[arg-type]
                    safety_settings=self.safety_settings,
                    generation_config=parameters,
                    tools=gemini_tools,
                    tool_config=gemini_tool_config,
                    system_instruction=system_instruction,
                )

                response: GenerateContentResponse | None = None
                legs: list[GenerateContentResponse] = []
                # every request of the retry loop below (and every continuation
                # of each) is billed; the first one is the request built from
                # the input
                record_sdk_responses = (
                    http_options.httpx_async_client is None
                    and (http_options.async_client_args or {}).get("transport") is None
                )
                chain = _ContinuationChain(
                    http_hooks=http_hooks,
                    request_id=request_id,
                    record_sdk_responses=record_sdk_responses,
                )

                try:
                    # google sometimes requires retries for malformed function calls
                    # (see https://github.com/googleapis/python-genai/issues/430#issuecomment-3592369131)
                    tool_calling_attempts = 0
                    while tool_calling_attempts < MAX_TOOL_CALLING_ATTEMPTS:
                        legs = await self._generate_with_continuations(
                            client, gemini_contents, parameters, chain
                        )
                        response = _merge_continuation_legs(legs)
                        # retry for MALFORMED_FUNCTION_CALL
                        if (
                            response.candidates
                            and response.candidates[0].finish_reason
                            == FinishReason.MALFORMED_FUNCTION_CALL
                            and not has_native_tools
                        ):
                            # tick retries
                            tool_calling_attempts += 1

                            # the retried request regenerates the response, so any
                            # output already streamed to observers is stale — but
                            # only announce a restart when a retry will actually
                            # run; on exhaustion the malformed response *is* the
                            # returned output, so its deltas must not be discarded
                            if tool_calling_attempts < MAX_TOOL_CALLING_ATTEMPTS:
                                await report_model_stream_restart()
                                # a sentinel sidecar is asked about the
                                # malformed reply before the retry replaces it
                                await judged_before_next_request(continues=False)

                            # apply retry context
                            retry_contents, retry_tool_config = (
                                _malformed_function_retry(response, tool_choice)
                            )
                            gemini_contents.extend(retry_contents)
                            if retry_tool_config is not None:
                                parameters.tool_config = retry_tool_config

                        # otherwise we are done
                        else:
                            break
                except ClientError as ex:
                    model_call.set_error(
                        {"error": {"message": str(ex.message), "code": ex.code}},
                        chain.end_request(),
                    )
                    handled = self.handle_client_error(ex)
                    if isinstance(handled, ModelOutput):
                        # every request of the call is billed, the failed one
                        # included; it is a rejection only if none of them
                        # delivered output or usage
                        handled.usage = chain.usage
                        handled.input_context_tokens = chain.input_context_tokens
                        handled._rejection = not chain.delivered
                    return handled, model_call

                assert response is not None  # mypy confused by retry loop

                model_call.set_response(
                    chain.model_call_response(), chain.end_request()
                )

                model_name = response.model_version or self.service_model_name()
                has_computer_use = gemini_tools is not None and any(
                    isinstance(tool, Tool) and tool.computer_use is not None
                    for tool in gemini_tools
                )
                choices = completion_choices_from_candidates(
                    model_name, response, has_computer_use
                )
                # a continuation blocked with no candidate: keep the earlier
                # legs' content, but report the block
                if (
                    len(legs) > 1
                    and not legs[-1].candidates
                    and (prompt_feedback := legs[-1].prompt_feedback) is not None
                ):
                    for choice in choices:
                        choice.stop_reason = "content_filter"
                        choice.stop_details = collect_stop_details(
                            "google",
                            logger,
                            lambda: prompt_feedback_stop_details(prompt_feedback),
                        )
                output = ModelOutput(
                    model=model_name,
                    choices=choices,
                    usage=chain.usage,
                    input_context_tokens=chain.input_context_tokens,
                    response_id=response.response_id,
                )
                # a leg boundary can split a text (or JSON) anywhere, so a
                # continued turn's text is not its text parts joined by lines
                if len(legs) > 1 and (text := _output_text(response)):
                    output.completion = text

                return output, model_call

    async def _generate_with_continuations(
        self,
        client: Client,
        contents: list[Content],
        parameters: GenerateContentConfig,
        chain: _ContinuationChain,
    ) -> list[GenerateContentResponse]:
        """Send a request, then a continuation for as long as Gemini asks for one.

        A response that stops with finish reason `CONTINUATION` carries a
        `continuation_token`; the next leg resends the same contents and config
        with that token (https://ai.google.dev/api/generate-content). Each leg
        is added to `chain` as it completes. As in the SDK, an error in a later
        leg propagates.

        Returns:
            The response of every leg, in order.
        """
        if not self._batcher and (
            self.streaming is True
            or (self.streaming is None and model_stream_requested())
        ):
            return await self._stream_with_continuations(
                client, contents, parameters, chain
            )

        legs: list[GenerateContentResponse] = []
        leg_parameters = parameters
        while True:
            # for a sentinel sidecar, which judges each request on its own:
            # it is asked about the request just answered before the next
            # one continues its reply
            if legs:
                await judged_before_next_request(continues=True)
            report_continued(bool(legs))
            if self._batcher:
                response = await self._batcher.generate_for_request(
                    batch_request_dict(leg_parameters, contents)
                )
            else:
                try:
                    response = await client.aio.models.generate_content(
                        model=self.service_model_name(),
                        contents=contents,  # type: ignore[arg-type]
                        config=leg_parameters,
                    )
                except APIError as ex:
                    chain.record_api_error(ex)
                    raise
                chain.record_sdk_response(response)
            legs.append(response)
            chain.add(response)
            continuation_token = _continuation_token(response, parameters)
            # the batch API has no continuations: it rejects max_output_tokens
            # above one request's cap
            if continuation_token is None or self._batcher:
                return legs
            leg_parameters = parameters.model_copy(
                update={"continuation_token": continuation_token}
            )

    async def _stream_with_continuations(
        self,
        client: Client,
        contents: list[Content],
        parameters: GenerateContentConfig,
        chain: _ContinuationChain,
    ) -> list[GenerateContentResponse]:
        """Stream a request and its continuations, one leg per streamed request.

        The SDK's own `StreamContinuation` decides whether to send another
        request and with which token: after `CONTINUATION`, and after a stream
        that ended or dropped without a finish reason once it passed a
        checkpoint. A leg cut off that way keeps only its parts up to the
        checkpoint (the next leg resumes from there), and stream observers are
        reset to the kept output.

        Returns:
            The response of every leg, in order.
        """
        # the state continues on its own (automatic_continuation unset), while
        # each request turns it off so that the SDK does not continue it too
        state = StreamContinuation(
            parameters.model_copy(update={"automatic_continuation": None})
        )
        legs: list[GenerateContentResponse] = []
        sent = False
        error: Exception | None = None
        while True:
            # for a sentinel sidecar, which judges each request on its own:
            # it is asked about the request just sent before the next one
            # continues its reply, or resumes it after the error it ended on
            if sent:
                await judged_before_next_request(continues=True, failed=error)
            sent = True
            report_continued(bool(legs))
            request_config = state.start_hop()
            assert isinstance(request_config, GenerateContentConfig)
            leg = _StreamedLeg()
            error = await self._stream_leg(
                client,
                contents,
                request_config.model_copy(update={"automatic_continuation": False}),
                state,
                leg,
                chain,
            )
            try:
                # several candidates are never continued (see
                # `_continuation_token`), so a stream that drops or ends early is
                # not resumed either
                if len(leg.parts) > 1 or (parameters.candidate_count or 1) > 1:
                    if error is not None:
                        raise error
                    resume = False
                else:
                    resume = state.end_hop(error)
            except Exception:
                chain.add_failed(leg)
                raise
            cut_off = resume and not leg.finished
            response = leg.response(cut_off=cut_off, continued=resume or bool(legs))
            if response is None:
                if resume:
                    continue
                raise NoStreamDataError(
                    "No response chunks received from streaming API for model "
                    f"{self.service_model_name()}"
                )
            legs.append(response)
            chain.add(response, delivered=leg.delivered)
            if not resume:
                _continuation_token(response, parameters)
                return legs
            if cut_off and leg.discarded:
                await report_model_stream_restart()
                for kept in legs:
                    if kept.candidates and kept.candidates[0].content:
                        for part in kept.candidates[0].content.parts or []:
                            await _report_stream_part_delta(part)
                # restore the kept output's token count, when every leg has one
                if all(kept.usage_metadata for kept in legs):
                    report_model_stream_start()
                    report_model_stream_progress(
                        sum(_output_token_count(kept.usage_metadata) for kept in legs)
                    )

    async def _stream_leg(
        self,
        client: Client,
        contents: list[Content],
        config: GenerateContentConfig,
        state: StreamContinuation,
        leg: _StreamedLeg,
        chain: _ContinuationChain,
    ) -> Exception | None:
        """Stream one request into `leg`, returning the error that ended it (if any)."""
        recorded_response = False
        try:
            stream = await client.aio.models.generate_content_stream(
                model=self.service_model_name(),
                contents=contents,  # type: ignore[arg-type]
                config=config,
            )
            iterator = aiter(stream)
        except Exception as ex:
            if isinstance(ex, APIError):
                chain.record_api_error(ex)
            return ex

        report_model_stream_start()
        while True:
            try:
                chunk = await anext(iterator)
            except StopAsyncIteration:
                return None
            except Exception as ex:
                if not recorded_response and isinstance(ex, APIError):
                    chain.record_api_error(ex)
                return ex
            if not recorded_response and chain.record_sdk_response(chunk):
                recorded_response = True
            state.observe(chunk)
            await leg.add(chunk)

    @override
    async def count_tokens(
        self,
        input: str | list[ChatMessage],
        config: GenerateConfig | None = None,
    ) -> int:
        """Count tokens using the native countTokens endpoint.

        Falls back to the local tiktoken-based estimate when the endpoint
        fails with a non-retryable API error (e.g. 400). A 404 means the
        endpoint isn't available for this configuration, so it is not called
        again for this model. Retryable and auth errors propagate so that
        `Model.count_tokens` can retry them.
        """
        self._check_trio_supported()
        if self._count_tokens_unavailable:
            return await super().count_tokens(input, config)

        extra_headers = config.extra_headers if config is not None else None
        await self._ensure_oauth_token()
        async with self._managed_client(self._http_options(config)) as client:
            # normalize to messages
            if isinstance(input, str):
                input = [ChatMessageUser(content=input)]

            # turn system into user for purposes of counting
            count_messages = [
                ChatMessageUser(content=m.content)
                if isinstance(m, ChatMessageSystem)
                else m
                for m in input
            ]
            try:
                count_contents = [
                    await content(
                        client, m, not self.is_gemini_thinking(), computer_action
                    )
                    for m, computer_action in zip(
                        count_messages, computer_result_actions(count_messages)
                    )
                ]
                acknowledge_safety_decisions(count_contents)
            except ValueError as ex:
                is_vertex_files_error = (
                    "only supported in the gemini developer client" in str(ex).lower()
                )
                if not is_vertex_files_error or not self.uses_interactions_api(
                    [], config or GenerateConfig()
                ):
                    raise
                # Vertex AI rejects Files API calls in GenerateContent media
                # conversion; Interactions sends media inline, so fall back to
                # the local token estimate rather than crashing count_tokens.
                warn_once(
                    logger,
                    f"Gemini countTokens input conversion failed for "
                    f"{self.service_model_name()} ({ex}); using local token estimate.",
                )
                return await super().count_tokens(input, config)
            contents: list[ContentUnion] = list(count_contents)
            count_config = (
                CountTokensConfig(http_options=HttpOptions(headers=extra_headers))
                if extra_headers
                else None
            )
            try:
                response = await client.aio.models.count_tokens(
                    model=self.service_model_name(),
                    contents=contents,
                    config=count_config,
                )
            except APIError as ex:
                # leave retryable and auth errors to Model.count_tokens' retry
                # handling (backoff, OAuth refresh, api-key rotation)
                decision = self.should_retry(ex)
                retryable = (
                    decision.retry if isinstance(decision, RetryDecision) else decision
                )
                if retryable or self.is_auth_failure(ex):
                    raise
                if ex.code == 404:
                    self._count_tokens_unavailable = True
                    warn_once(
                        logger,
                        "Gemini countTokens endpoint not available for "
                        f"{self.service_model_name()}; using local token "
                        "estimates.",
                    )
                else:
                    warn_once(
                        logger,
                        f"Gemini countTokens failed for {self.service_model_name()} "
                        f"({ex.code}: {ex.message}); using local token estimate.",
                    )
                return await super().count_tokens(input, config)
            if response.total_tokens is not None:
                return response.total_tokens
            else:
                logger.warning("Gemini token count returned None")
                return await super().count_tokens(input, config)

    def service_model_name(self) -> str:
        """Model name without any service prefix."""
        return self.model_name.replace(f"{self.service}/", "", 1)

    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup."""
        return f"google/{self.service_model_name()}"

    @override
    def input_tokens_name(self) -> str:
        """Model name used for looking up model input tokens (context window)."""
        from inspect_ai.model._model_info import _get_model_info_direct

        # Codename/predeployment models (is_latest() folds into is_gemini())
        # and gemini-named models not yet in the model-info database (future
        # versions, unknown snapshots) alias to the current frontier so the
        # context window / compaction match. Bump when a newer frontier ships.
        # Mirrors OpenAI's and Anthropic's input_tokens_name() aliasing.
        if self.is_gemini() and _get_model_info_direct(self.canonical_name()) is None:
            return FRONTIER_MODELS["google"]
        return super().input_tokens_name()

    def is_latest(self) -> bool:
        # predeployment/codename models are treated as the current frontier;
        # restricted to the dev endpoint (vertex custom endpoints/deployments
        # have arbitrary names that say nothing about the model behind them).
        # Mirrors OpenAI's is_latest_model() and Anthropic's unlisted releases.
        if self.is_vertex():
            return False
        return gemini_is_latest(self.model_family())

    def is_gemini(self) -> bool:
        return is_gemini(self.model_family(), self.is_latest())

    def is_gemini_flash(self) -> bool:
        return "flash" in self.model_family()

    def is_gemini_1_5(self) -> bool:
        return is_gemini_1_5(self.model_family())

    def is_gemini_2_0(self) -> bool:
        return is_gemini_2_0(self.model_family())

    def is_gemini_2_5(self) -> bool:
        return is_gemini_2_5(self.model_family())

    def is_gemini_3(self) -> bool:
        return is_gemini_3(self.model_family())

    def gemini_version(self) -> tuple[int, ...] | None:
        return gemini_version(self.model_family())

    def supports_minimal_thinking(self) -> bool:
        return gemini_supports_minimal_thinking(self.model_family())

    def supports_xhigh_thinking(self) -> bool:
        return gemini_supports_xhigh_thinking(self.model_family())

    def is_gemini_3_plus(self) -> bool:
        return gemini_3_plus(self.model_family(), self.is_latest())

    def is_gemini_thinking(self) -> bool:
        return not self.is_gemini_1_5() and not self.is_gemini_2_0()

    def is_gemini_thinking_only(self) -> bool:
        return gemini_thinking_only(self.model_family(), self.is_latest())

    @override
    def should_retry(self, ex: BaseException) -> bool | RetryDecision:
        # An OAuth bearer token can be invalidated mid-flight; retrying routes
        # through before_retry() -> initialize(), which invalidates the local
        # token so the next attempt mints a fresh one. API-key 401s stay
        # non-retryable here — they are retried only when an api-key override
        # hook can rotate the key (see Model.should_retry).
        if self._oauth and isinstance(ex, Exception) and self.is_auth_failure(ex):
            return RetryDecision.transient()
        from_interactions = ex in _INTERACTIONS_EXCEPTIONS or (
            hasattr(self, "interactions_api") and self._always_uses_interactions_api()
        )
        if _might_be_interactions_exception(ex, used_interactions=from_interactions):
            from .google_interactions import should_retry_interactions_error

            interactions_decision = should_retry_interactions_error(ex)
            if interactions_decision is not None:
                return interactions_decision
        # HTTP 429 is always a rate-limit signal regardless of SDK status text.
        # 503 needs a guard: Google sometimes returns 503 RESOURCE_EXHAUSTED
        # for sustained capacity pressure on Gemini (rate-limit), while plain
        # 503 UNAVAILABLE is infra unavailability (transient).
        if isinstance(ex, APIError) and ex.code is not None:
            if not is_retryable_http_status(ex.code):
                return RetryDecision.no()
            retry_after = parse_retry_after_from_exception(ex)
            if ex.code == 429:
                return RetryDecision.rate_limit(retry_after=retry_after)
            status = getattr(ex, "status", "") or ""
            if ex.code == 503 and "RESOURCE_EXHAUSTED" in status.upper():
                return RetryDecision.rate_limit(retry_after=retry_after)
            return RetryDecision.transient(retry_after=retry_after)
        # connection errors on genai's aiohttp transport; its own retry of
        # them is off (see _http_options), so they are retried here
        if isinstance(
            ex,
            (
                aiohttp.ClientConnectorError,
                aiohttp.ClientOSError,
                aiohttp.ServerDisconnectedError,
                asyncio.TimeoutError,
            ),
        ):
            return RetryDecision.transient()
        if is_truncated_aiohttp_payload(ex):
            return RetryDecision.transient()
        # the same errors on genai's httpx transport, which calls through a
        # sentinel sidecar use under asyncio (see generate); other calls
        # under trio keep the classification they had
        if (
            current_receiving() is not None
            and httpx_should_retry_no_status_code(ex)
            # a request httpx can't send as it is, such as one with a header
            # value that isn't legal, fails the same way each time
            and not isinstance(ex, httpx.LocalProtocolError)
        ):
            return RetryDecision.transient()
        return RetryDecision.no()

    def proxy_endpoint(self) -> SidecarHttpClient | None:
        """The client for a sentinel sidecar behind the model's base URL, or None where the model is called at Google's own address.

        The base URL is the one someone set (`GOOGLE_BASE_URL`, `GOOGLE_VERTEX_BASE_URL`, the model's base URL, or on the Gemini API `GOOGLE_GEMINI_BASE_URL`, which google-genai reads), on the Gemini API or on Vertex AI. The client is the same on every call, as the sidecar client tells one model's way to the sidecar from another's by it, until the base URL or the credentials change: google-genai reads its base URL and `GEMINI_API_KEY` from the environment again for each client it makes, and an API key override replaces the key (`initialize`).
        """
        self._check_trio_supported()
        base_url = self._custom_base_url()
        if base_url is None:
            return None
        sent = self._sent_credentials(base_url)
        client = self._sidecar_client
        if client is None or (client.base_url, client.principal) != (
            base_url,
            sent.principal,
        ):
            client = self._sidecar_client = SidecarHttpClient(
                base_url,
                functools.partial(self._credential_headers, base_url, sent),
                verify=self._ssl_context(),
                principal=sent.principal,
            )
        return client

    def _custom_base_url(self) -> str | None:
        """The base URL google-genai sends the model's requests to in place of Google's own address, or None.

        It is Inspect's, or else the one google-genai reads from the environment where it is given none: `GOOGLE_VERTEX_BASE_URL` on Vertex AI, and `GOOGLE_GEMINI_BASE_URL` on the Gemini API. Inspect reads the first itself, but only as the model is made, which is before `eval()` loads a `.env` file for a model made ahead of it. A default set in google-genai with `set_default_base_urls()` isn't seen, as the SDK keeps it private.
        """
        # an empty base URL, as Inspect's is where INSPECT_EVAL_MODEL_BASE_URL
        # is exported empty, makes google-genai fall back to the environment
        # variable below
        if self.base_url:
            return self.base_url
        variable = (
            "GOOGLE_VERTEX_BASE_URL" if self.is_vertex() else "GOOGLE_GEMINI_BASE_URL"
        )
        return os.environ.get(variable) or None

    def _vertex_gateway(self, base_url: str) -> bool:
        """Whether google-genai sends the model's Vertex AI requests to an API gateway at the base URL, with no credentials of its own.

        It does where the base URL isn't Google's own and it was given neither an API key nor both a project and a location; a project or location it reads from the environment doesn't count, and it drops them.
        """
        return (
            self.is_vertex()
            and not self.api_key
            and not base_url.endswith(".googleapis.com")
            and not (self.model_args.get("project") and self.model_args.get("location"))
        )

    def _sent_credentials(self, base_url: str) -> _SentCredentials:
        """The credentials google-genai sends with the model's requests to the base URL.

        It sends an API key wherever it has one. On Vertex AI without one, it sends a token for the `credentials` model arg, or else for Application Default Credentials, unless it sends the requests to an API gateway (`_vertex_gateway`), which takes its credentials from headers someone configured.
        """
        if self._oauth and self._credentials is not None:
            return _SentCredentials("oauth", self._credentials)
        # Given no key, google-genai reads GOOGLE_API_KEY and then
        # GEMINI_API_KEY, for each client it makes. On Vertex AI it sets aside
        # a key from the environment for the project and location, which
        # Inspect requires of a model with no key.
        api_key = self.api_key or (
            None
            if self.is_vertex()
            else os.environ.get(GOOGLE_API_KEY) or os.environ.get(GEMINI_API_KEY)
        )
        if api_key:
            return _SentCredentials("api_key", api_key.strip())
        if not self.is_vertex() or self._vertex_gateway(base_url):
            return _SentCredentials("none")
        return _SentCredentials("vertex", self.model_args.get("credentials"))

    async def _credential_headers(
        self,
        base_url: str,
        made_with: _SentCredentials,
        refused: Mapping[str, str] | None,
    ) -> dict[str, str]:
        """The headers that carry the model's credentials, as google-genai sends them with its requests to the base URL.

        A request to a sentinel sidecar carries them, as the proxy checks them as it checks a model request. They are the model's credentials as they are now, so that an API key replaced since the sidecar was found (`initialize`) isn't sent. Once the model's base URL is another, they are the ones the sidecar's client was made with, which aren't another proxy's.

        Args:
            base_url: The base URL the sidecar's client was made for.
            made_with: The credentials it was made with.
            refused: The headers a request was just refused with (a 401), or None. A token that is still the one refused is replaced, as a model request's is after a 401 (`should_retry`): the proxy may refuse a token that hasn't expired, such as a revoked one. A token of the `credentials` model arg is left alone. Those credentials are the caller's, google-genai sends the model's requests with them, and they may hold nothing to get another token with.
        """
        sent = (
            self._sent_credentials(base_url)
            if self._custom_base_url() == base_url
            else made_with
        )
        if sent.kind == "api_key":
            return {"x-goog-api-key": sent.held}
        if sent.kind == "none":
            return {}
        if sent.kind == "oauth":
            credentials: GoogleOAuthCredentials = sent.held
            quota_project = self._quota_project_id
        else:
            if self._vertex_credentials is None:
                self._vertex_credentials = (
                    GoogleOAuthCredentials(sent.held)
                    if sent.held is not None
                    else await anyio.to_thread.run_sync(
                        resolve_google_credentials, None
                    )
                )
            credentials = self._vertex_credentials
            quota_project = getattr(credentials.credentials, "quota_project_id", None)
        renewable = sent.kind == "oauth" or sent.held is None
        if renewable and credentials.headers(quota_project) == refused:
            token = credentials.credentials.token
            credentials.invalidate()
            try:
                await credentials.ensure_valid()
            except BaseException:
                # the model's requests may still be accepted with the token
                if credentials.credentials.token is None:
                    credentials.credentials.token = token
                raise
        await credentials.ensure_valid()
        return credentials.headers(quota_project)

    @override
    def _client_endpoint(self) -> str | None:
        # a client is constructed per call; one constructed here only reads
        # the endpoint it resolves, and sends nothing
        if self._resolved_endpoint is None:
            client = self.model_client()
            self._resolved_endpoint = client._api_client._http_options.base_url  # noqa: SLF001  # google-genai has no public accessor for the endpoint it resolves; the bridge compares endpoints to tell whether two models share a client
            client.close()
        return self._resolved_endpoint

    @override
    def connection_key(self) -> str:
        """Scope adaptive concurrency per (key, model).

        A pool shared across models lets the faster model's signals push the
        adaptive limit past the slower model's actual ceiling (cram-down).
        Per-model scoping avoids that, at the cost of slight over-fragmentation
        when models actually share an upstream rate-limit budget.
        """
        return f"{self.initial_api_key}:{self.model_name}"

    @override
    def supports_remote_mcp(self) -> bool:
        return self.interactions_api is True

    @override
    def tools_required(self) -> bool:
        return self._always_uses_interactions_api()

    @override
    def tool_result_images(self) -> bool:
        return True

    @override
    def tool_result_documents(self) -> bool:
        return self._always_uses_interactions_api()

    @override
    def is_auth_failure(self, ex: Exception) -> bool:
        from_interactions = ex in _INTERACTIONS_EXCEPTIONS or (
            hasattr(self, "interactions_api") and self._always_uses_interactions_api()
        )
        if _might_be_interactions_exception(ex, used_interactions=from_interactions):
            from .google_interactions import is_interactions_auth_failure

            if is_interactions_auth_failure(ex):
                return True
        if isinstance(ex, APIError):
            return ex.code == 401
        return False

    @override
    def initialize(self) -> None:
        super().initialize()
        # Reactive backstop for the 401 -> aclose() -> initialize() -> retry
        # loop (should_retry classifies OAuth 401s as retryable): invalidate
        # the local token — no network I/O here — so the retried request mints
        # a fresh bearer via _ensure_oauth_token().
        if self._oauth and self._credentials is not None:
            self._credentials.invalidate()

    async def _ensure_oauth_token(self) -> None:
        if self._oauth and self._credentials is not None:
            await self._credentials.ensure_valid()

    async def _refresh_oauth_token(self) -> None:
        if self._oauth and self._credentials is not None:
            self._credentials.invalidate()
            await self._credentials.ensure_valid()

    @staticmethod
    @functools.cache
    def _ssl_context() -> ssl.SSLContext:
        """The shared SSL context for genai clients, built once per process.

        `Client()` is constructed per `generate()` call (deliberately — a shared client
        would share a principal). Each construction otherwise rebuilds a default context
        from `certifi.where()`, synchronously on the event loop. A context carries only
        CA trust, not credentials, so unlike the client itself it is safe to share across
        principals.
        """
        import certifi

        return ssl.create_default_context(
            cafile=os.environ.get("SSL_CERT_FILE", certifi.where()),
            capath=os.environ.get("SSL_CERT_DIR"),
        )

    @staticmethod
    @functools.lru_cache
    def _ssl_context_for_path(path: str) -> ssl.SSLContext:
        """An SSLContext built from a caller-supplied CA-bundle path.

        httpx's `verify` legally accepts a CA-bundle path (`str` or `os.PathLike`), but
        aiohttp's `ssl` param only accepts `SSLContext | bool | Fingerprint | None` —
        `aiohttp.client_reqrep` raises `TypeError` on a bare path. Cached per path since
        `model_client()` is constructed per `generate()` call.
        """
        return ssl.create_default_context(cafile=path)

    def model_client(
        self,
        http_options: HttpOptions | None = None,
        *,
        for_interactions: bool = False,
    ) -> Client:
        from inspect_ai._util._async import current_async_backend

        self._check_trio_supported(for_interactions=for_interactions)

        http_options = http_options or HttpOptions(
            base_url=self.base_url,
            api_version=self._effective_api_version(),
        )
        # Seed both `client_args` and `async_client_args`: genai's SSL-context
        # resolution reads only the sync dict when it is non-empty, ignoring the
        # async dict entirely, so a value supplied on one side must be copied to
        # the other explicitly to keep sync and async verification consistent.
        # Never override a value the caller already supplied.
        context = self._ssl_context()
        client_args = dict(http_options.client_args or {})
        async_client_args = dict(http_options.async_client_args or {})
        if "verify" in client_args:
            verify = client_args["verify"]
        elif "verify" in async_client_args:
            verify = async_client_args["verify"]
        else:
            verify = context
        if "verify" not in client_args:
            client_args["verify"] = verify
        if "verify" not in async_client_args:
            async_client_args["verify"] = verify
        if "ssl" not in async_client_args:
            if isinstance(verify, (str, os.PathLike)):
                async_client_args["ssl"] = self._ssl_context_for_path(os.fspath(verify))
            else:
                async_client_args["ssl"] = verify
        http_options.client_args = client_args
        http_options.async_client_args = async_client_args
        # aiohttp requires asyncio; use httpx under trio for compatibility.
        # Interactions API always uses httpx inside google-genai's _gaos client,
        # so supplying an httpx.AsyncClient ensures HttpxHooks attaches and
        # shares the cached SSL context.
        if http_options.httpx_async_client is None:
            if for_interactions:
                timeout_s = (
                    http_options.timeout / 1000.0
                    if http_options.timeout is not None
                    else float(DEFAULT_GOOGLE_HTTP_TIMEOUT)
                )
                httpx_overrides = {
                    k: v
                    for k, v in async_client_args.items()
                    if k not in ("ssl", "verify", "timeout")
                }
                # Do not follow redirects by default so Interactions requests
                # (including OAuth bearer headers) stay on the target origin.
                httpx_overrides.setdefault("follow_redirects", False)
                http_options.httpx_async_client = default_async_client(
                    verify=verify,
                    timeout=async_client_args.get(
                        "timeout", default_timeout(timeout_s)
                    ),
                    **httpx_overrides,
                )
                # Let _gaos inherit httpx_async_client's per-phase timeout (keeping
                # default_timeout's 60s connect timeout); explicit config.timeout is
                # passed per request by generate_interactions().
                http_options.timeout = None
            elif current_async_backend() == "trio":
                http_options.httpx_async_client = default_async_client()
        api_key = self.api_key
        credentials = self._credentials
        oauth = self._oauth and credentials is not None
        if oauth:
            assert credentials is not None
            # google-genai refuses a Gemini Developer API client without an API
            # key, even when a bearer token is supplied. It therefore needs a
            # placeholder at construction time, but Google rejects that
            # placeholder when it is sent as x-goog-api-key alongside OAuth.
            # Remove the SDK-added header after construction below.
            api_key = OAUTH_PLACEHOLDER_API_KEY
            http_options.headers = {
                **(http_options.headers or {}),
                **credentials.headers(self._quota_project_id),
            }
        client = Client(
            vertexai=self.is_vertex(),
            api_key=api_key,
            http_options=http_options,
            **self.model_args,
        )
        if oauth:
            api_client = client._api_client  # noqa: SLF001  # google-genai cannot omit the placeholder API key or its header; Google rejects the placeholder next to OAuth, so OAuth calls would fail
            assert api_client._http_options.headers is not None
            del api_client._http_options.headers["x-goog-api-key"]
            if for_interactions:
                # `client.aio.interactions` builds its own Security header from
                # `api_client.api_key`; clear the placeholder so OAuth requests
                # send only the Bearer token and quota-project headers.
                api_client.api_key = None
                async_httpx = _client_async_httpx(client)
                if (
                    async_httpx is not None
                    and isinstance(getattr(async_httpx, "event_hooks", None), Mapping)
                    and isinstance(async_httpx.event_hooks.get("request"), list)
                ):
                    assert credentials is not None
                    creds = credentials
                    quota_project = self._quota_project_id
                    expected_origin = _url_origin(api_client._http_options.base_url)

                    async def _inject_fresh_oauth(request: Any) -> None:
                        # Guard against cross-origin redirects on caller-supplied
                        # httpx clients that enable follow_redirects (httpx runs
                        # request hooks after stripping Authorization).
                        req_url = getattr(request, "url", None)
                        if (
                            expected_origin is None
                            or _url_origin(
                                str(req_url) if req_url is not None else None
                            )
                            != expected_origin
                        ):
                            return
                        await creds.ensure_valid()
                        for hk, hv in creds.headers(quota_project).items():
                            request.headers[hk] = hv

                    async_httpx.event_hooks["request"].append(_inject_fresh_oauth)
        return client

    def _interactions_chain_scope(
        self, http_options: HttpOptions, config: GenerateConfig
    ) -> str:
        """Compute the stateful Interactions chain scope without reading SDK internals."""
        from ._google_interactions_chain import build_chain_scope

        vertex = self.is_vertex()
        raw_agent = (
            config.extra_body.get("agent")
            if isinstance(config.extra_body, Mapping)
            else None
        )
        target_name = (
            raw_agent.strip()
            if isinstance(raw_agent, str) and raw_agent.strip()
            else self.service_model_name()
        )
        oauth = self._oauth and self._credentials is not None
        base_url = http_options.base_url or self._custom_base_url()
        api_version = http_options.api_version or os.environ.get(
            "GOOGLE_GENAI_API_VERSION"
        )
        project = (
            self.model_args.get("project") or os.environ.get("GOOGLE_CLOUD_PROJECT")
            if vertex
            else None
        )
        location = (
            self.model_args.get("location") or os.environ.get("GOOGLE_CLOUD_LOCATION")
            if vertex
            else None
        )
        if oauth:
            api_key: str | None = None
        elif vertex:
            api_key = self.api_key
        else:
            api_key = (
                self.api_key
                or os.environ.get(GOOGLE_API_KEY)
                or os.environ.get(GEMINI_API_KEY)
            )
        headers = (
            http_options.headers if isinstance(http_options.headers, Mapping) else {}
        )
        # Match model_client(): OAuth credentials headers override http_options.headers.
        quota_project: str | None = None
        if oauth and self._credentials is not None:
            quota_project = self._credentials.headers(self._quota_project_id).get(
                "x-goog-user-project"
            )
        if not quota_project:
            quota_project = headers.get("x-goog-user-project")
        if not quota_project:
            quota_project = self._quota_project_id
        return build_chain_scope(
            target_name,
            vertex=vertex,
            api_version=api_version,
            project=project,
            location=location,
            base_url=base_url,
            quota_project=quota_project,
            api_key=api_key,
        )

    @asynccontextmanager
    async def _managed_client(
        self,
        http_options: HttpOptions | None = None,
        *,
        for_interactions: bool = False,
    ) -> AsyncIterator[Client]:
        """Manage a per-call `Client` and close any `httpx.AsyncClient` Inspect created."""
        effective_options = http_options or HttpOptions(
            base_url=self.base_url,
            api_version=self._effective_api_version(),
        )
        caller_httpx = effective_options.httpx_async_client
        had_httpx = caller_httpx is not None
        caller_req_hooks = (
            caller_httpx.event_hooks["request"]
            if caller_httpx is not None
            and isinstance(getattr(caller_httpx, "event_hooks", None), Mapping)
            and isinstance(caller_httpx.event_hooks.get("request"), list)
            else None
        )
        prior_req_hooks = list(caller_req_hooks) if caller_req_hooks is not None else []
        added_req_hooks: list[Any] = []
        try:
            client = (
                self.model_client(effective_options, for_interactions=True)
                if for_interactions
                else self.model_client(effective_options)
            )
            if caller_req_hooks is not None:
                added_req_hooks = [
                    h for h in caller_req_hooks if h not in prior_req_hooks
                ]
            async with client.aio:
                yield client
        finally:
            if caller_req_hooks is not None and added_req_hooks:
                for hook in added_req_hooks:
                    if hook in caller_req_hooks:
                        caller_req_hooks.remove(hook)
            owned_httpx = None if had_httpx else effective_options.httpx_async_client
            if owned_httpx is not None:
                with anyio.move_on_after(5, shield=True):
                    await owned_httpx.aclose()

    def handle_client_error(self, ex: ClientError) -> ModelOutput | Exception:
        # exceeding a quota with a limit of 0 means no access to model or capability,
        # for these cases convert to a runtime error so the sample fails.
        if (
            ex.code == 429
            and ex.message
            and "quota" in ex.message
            and "limit: 0" in ex.message
        ):
            return RuntimeError(ex.message)

        # detect context overflow and convert to ModelOutput
        if (
            ex.code == 400
            and ex.message
            and (
                "maximum number of tokens" in ex.message
                or "size exceeds the limit" in ex.message
            )
        ):
            return ModelOutput.from_content(
                self.service_model_name(),
                content=ex.message,
                stop_reason="model_length",
            )
        elif ex.code == 400:
            return ex
        else:
            raise ex

    def chat_thinking_config(self, config: GenerateConfig) -> ThinkingConfig | None:
        # thinking_config is only supported for gemini 2.5 above
        has_thinking_config = (
            self.is_gemini() and not self.is_gemini_1_5() and not self.is_gemini_2_0()
        )
        if has_thinking_config:
            # user is attempting to turn off reasoning, this only works for some models
            # so we warn for those models where it can't be done.
            if config.reasoning_tokens == 0 or config.reasoning_effort == "none":
                if self.model_family().rsplit("/", 1)[-1] == "gemini-3.5-flash-lite":
                    warn_once(
                        logger,
                        f"Model {self.service_model_name()} does not support "
                        "a zero thinking budget. Using minimal thinking instead.",
                    )
                    return ThinkingConfig(
                        include_thoughts=False,
                        thinking_level=ThinkingLevel.MINIMAL,
                    )
                if self.is_gemini_thinking_only():
                    # When reasoning_tokens is set to 0 and it's a thinking only model we don't
                    # bother trying to shut down thinking as this is not possible:
                    #   https://ai.google.dev/gemini-api/docs/thinking#set-budget
                    # warn and return include_thoughts=True so the user sees what is happening
                    warn_once(
                        logger,
                        f"Thinking cannot be disabled for model {self.service_model_name()}.",
                    )
                    return ThinkingConfig(include_thoughts=True)
                else:
                    # otherwise do the disable
                    return ThinkingConfig(include_thoughts=False, thinking_budget=0)

            # thinking_level is now the preferred way of setting reasoning (thinking_budget is deprecated)
            # consult it first for gemini 3+ models, otherwise fall through to tokens for other models
            elif config.reasoning_effort is not None and self.is_gemini_3_plus():
                tier = gemini_thinking_level(
                    config.reasoning_effort, self.model_family()
                )
                if config.reasoning_effort == "minimal" and tier == "low":
                    warn_once(
                        logger,
                        f"Model {self.service_model_name()} does not "
                        "support minimal thinking; using low instead.",
                    )
                elif config.reasoning_effort in ("xhigh", "max") and tier == "high":
                    warn_once(
                        logger,
                        "Inspect maps xhigh and max to high for model "
                        f"{self.service_model_name()}.",
                    )
                return ThinkingConfig(
                    include_thoughts=True,
                    thinking_level=ThinkingLevel(tier.upper()) if tier else None,
                )

            # enable thinking_budget if specified
            elif config.reasoning_tokens is not None:
                return ThinkingConfig(
                    include_thoughts=True, thinking_budget=config.reasoning_tokens
                )

            # gemini 2.5 bridge: translate reasoning_effort to a thinking_budget
            # via the fixed-table mapping (thinking_level / effort isn't accepted
            # by 2.5 itself, but users sweeping across model versions expect
            # --reasoning-effort to do *something* on 2.5).
            elif config.reasoning_effort is not None and self.is_gemini_2_5():
                budget = gemini_thinking_budget(
                    config.reasoning_effort, self.model_family()
                )
                if budget is not None:
                    return ThinkingConfig(include_thoughts=True, thinking_budget=budget)
                return ThinkingConfig(include_thoughts=True)

            # generic thinking with defaults
            else:
                return ThinkingConfig(include_thoughts=True)
        else:
            if (
                self.is_vertex()
                and not self.is_gemini()
                and (
                    config.reasoning_effort is not None
                    or config.reasoning_tokens is not None
                )
            ):
                warn_once(
                    logger,
                    "Ignoring reasoning_effort and reasoning_tokens for "
                    f"{self.service_model_name()}, which is not recognized as a "
                    "Gemini model. If it is one, call "
                    f'set_model_info("{self.canonical_name()}", '
                    'ModelInfo(family="<gemini model name>")), and include any other '
                    "model info it needs, such as context_length.",
                )
            return None

    def _use_native_search(self, tool: ToolInfo) -> bool:
        return (
            tool.name == "web_search"
            and tool.options is not None
            and "gemini" in tool.options
            # Support "starts with" Gemini 2.0
            and (self.is_gemini() and not self.is_gemini_1_5())
        )

    def _use_native_code_execution(self, tool: ToolInfo) -> bool:
        return (
            tool.name == "code_execution"
            and tool.options is not None
            and "google" in tool.options.get("providers", {})
            # Support "starts with" Gemini 2.0
            and (self.is_gemini() and not self.is_gemini_1_5())
        )

    def _categorize_tool(
        self,
        acc: CategorizedTools,
        tool: ToolInfo,
    ) -> CategorizedTools:
        """Reducer function that categorizes tools into native search vs function declarations.

        Returns:
            Tuple of (has_native_search, function_declarations) where has_native_search
            is True if any tool uses native search, and function_declarations contains
            all non-native-search tools converted to FunctionDeclaration objects.
        """
        if tool.options and self._use_native_search(tool):
            return acc._replace(google_search=self._google_search_options(tool.options))
        elif tool.options and self._use_native_code_execution(tool):
            return acc._replace(code_execution=ToolCodeExecution())
        else:
            computer_use = maybe_computer_use_tool(self.model_family(), tool)
            if computer_use is not None:
                return acc._replace(computer_use=computer_use)
            else:
                return acc._replace(
                    function_declarations=acc.function_declarations
                    + [
                        FunctionDeclaration(
                            name=tool.name,
                            description=tool.description,
                            parameters_json_schema=json_schema_dump(tool.parameters)
                            if len(tool.parameters.properties) > 0
                            else None,
                        )
                    ],
                )

    def _google_search_options(self, options: dict[str, Any]) -> GoogleSearch:
        gemini_options = options.get("gemini", None)
        if isinstance(gemini_options, dict):
            return GoogleSearch.model_validate(gemini_options)
        else:
            return GoogleSearch()

    def chat_tools(self, tools: list[ToolInfo]) -> tuple[bool, ToolListUnion]:
        # categorize tools into native tools vs function declarations
        google_search, code_execution, computer_use, function_declarations = (
            functools.reduce(
                self._categorize_tool,
                tools,
                CategorizedTools(
                    google_search=None,
                    code_execution=None,
                    computer_use=None,
                    function_declarations=[],
                ),
            )
        )

        # native search/code execution tools
        if google_search or code_execution:
            if function_declarations:
                if not self.is_gemini_3_plus():
                    raise ValueError(
                        f"Combining native web search or code execution with custom function tools requires Gemini 3 or later. The model '{self.model_name}' does not support this combination."
                    )
                combined_native_tools: ToolListUnion = [
                    Tool(function_declarations=function_declarations)
                ]
                if google_search:
                    combined_native_tools.append(Tool(google_search=google_search))
                if code_execution:
                    combined_native_tools.append(Tool(code_execution=code_execution))
                return (
                    True,
                    combined_native_tools,
                )
            native_tools: ToolListUnion = []
            if google_search:
                native_tools.append(Tool(google_search=google_search))
            if code_execution:
                native_tools.append(Tool(code_execution=code_execution))
            return (True, native_tools)

        # computer use (can coexist with function declarations)
        if computer_use is not None:
            native_tools = [computer_use]
            if function_declarations:
                native_tools.append(Tool(function_declarations=function_declarations))
            return (True, native_tools)

        # client tools only
        return (False, [Tool(function_declarations=function_declarations)])

    def _resolve_batcher(
        self, config: GenerateConfig, http_options: HttpOptions
    ) -> None:
        if self._batcher or not (batch_config := normalized_batch_config(config.batch)):
            return

        # verify we aren't trying to use the batcher with vertex
        if self.is_vertex():
            raise NotImplementedError(
                "Cannot use batch inference with Vertex AI (GCS-based batch jobs not supported)"
            )

        # OAuth/ADC is unsupported for batch: the batcher holds a single
        # long-lived client across submit + poll, which cannot refresh the
        # bearer token the way per-request client creation does.
        if self._oauth:
            raise NotImplementedError(
                "Cannot use batch inference with OAuth/ADC credentials for the "
                "Gemini Developer API (the long-lived batch client cannot refresh "
                "the bearer token). Use an API key for batch inference."
            )

        # create a dedicated client instance for the batcher
        client = Client(
            vertexai=self.is_vertex(),
            api_key=self.api_key,
            http_options=http_options,
            **self.model_args,
        )

        self._batcher = GoogleBatcher(
            client,
            batch_config,
            batch_admin_retry_config(
                self.model_name,
                config,
                self.should_retry,
                qualified_model_name=self.qualified_model_name,
            ),
            self.service_model_name(),
        )


def _extra_body_json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_unset=True, mode="json", by_alias=True)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _has_remote_mcp_tool(extra_body: Mapping[str, Any]) -> bool:
    for key, value in extra_body.items():
        if normalize_google_key(key) != "tools":
            continue
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            if isinstance(entry, Mapping) and any(
                (normalize_google_key(k) == "mcpservers" and v not in (None, []))
                or (normalize_google_key(k) == "type" and v == "mcp_server")
                for k, v in entry.items()
            ):
                return True
    return False


def _google_config_extra_body(config: GenerateConfig) -> dict[str, Any] | None:
    """`config.extra_body` normalized to JSON and checked for blocked fields.

    Normalizing before passing to the SDK ensures the logged model call matches
    what is checked and sent, and avoids mutating the caller's mapping. Remote
    MCP server definitions in `tools` are rejected because they bypass Inspect's
    tool approval policies and header redaction in logs.

    Raises:
        ValueError: If `extra_body` is not a mapping, is not JSON-serializable,
            contains NaN or infinity, sets `continuation_token` or
            `extra_headers`, or defines remote MCP servers in `tools`.
    """
    if config.extra_body is None:
        return None
    if not isinstance(config.extra_body, Mapping):
        raise ValueError("extra_body must be a JSON object mapping.")
    if not config.extra_body:
        return None
    try:
        extra_body: dict[str, Any] = json.loads(
            json.dumps(
                config.extra_body, default=_extra_body_json_default, allow_nan=False
            )
        )
    except (TypeError, ValueError) as ex:
        raise ValueError(f"extra_body can't be serialized to JSON: {ex}") from ex
    if any(normalize_google_key(k) == "continuationtoken" for k in extra_body):
        raise ValueError(
            "Inspect manages continuation_token internally; do not pass it in "
            "extra_body."
        )
    if any(normalize_google_key(k) == "extraheaders" for k in extra_body):
        raise ValueError(
            "Pass extra HTTP headers via GenerateConfig.extra_headers, not extra_body."
        )
    if _has_remote_mcp_tool(extra_body):
        raise ValueError(
            "Inspect blocks remote MCP servers in extra_body['tools'] because "
            "they bypass approval policies and auth header redaction in logs. "
            "Pass the server using mcp_server_http() instead (default local "
            'execution, execution="local", or execution="remote" with '
            "interactions_api=True and no active approval policy)."
        )
    return extra_body


def safety_settings_to_list(
    safety_settings: list[SafetySettingDict],
) -> list[SafetySetting]:
    settings: list[SafetySetting] = []
    for setting in safety_settings:
        settings.append(
            SafetySetting(category=setting["category"], threshold=setting["threshold"])
        )
    return settings


def start_model_call(
    contents: ContentListUnion | ContentListUnionDict,
    generation_config: GenerateContentConfig,
    safety_settings: list[SafetySettingDict],
    tools: ToolListUnion | None,
    tool_config: ToolConfig | None,
    system_instruction: list[File | Part | Image | str] | None,
) -> ModelCall:
    return set_active_model_event_call(
        request=dict(
            contents=contents,
            # the excluded fields are passed to the Python API as part of
            # GenerateContentConfig however they are passed separately in
            # the actual http request body, so reflect that here
            generation_config=generation_config.model_copy(
                update={
                    "safety_settings": None,
                    "tools": None,
                    "tool_config": None,
                    "system_instruction": None,
                }
            ),
            safety_settings=safety_settings,
            tools=tools if tools is not None else None,
            tool_config=tool_config if tool_config is not None else None,
            system_instruction=system_instruction,
        ),
        filter=model_call_filter,
    )


def model_call_filter(key: JsonValue | None, value: JsonValue) -> JsonValue:
    if key == "inline_data" and isinstance(value, dict) and "data" in value:
        value = copy(value)
        value.update(data=BASE_64_DATA_REMOVED)
    return value


async def as_chat_messages(
    client: Client, messages: list[ChatMessage], emulate_reasoning: bool = False
) -> list[Content]:
    # There is no "system" role in the `google-genai` package. Instead, system messages
    # are included in the `GenerateContentConfig` as a `system_instruction`. Strip any
    # system messages out.
    supported_messages = [message for message in messages if message.role != "system"]

    # build google chat messages
    chat_messages = [
        await content(client, message, emulate_reasoning, action)
        for message, action in zip(
            supported_messages, computer_result_actions(supported_messages)
        )
    ]

    # combine consecutive tool messages
    chat_messages = functools.reduce(
        consecutive_tool_message_reducer, chat_messages, []
    )

    acknowledge_safety_decisions(chat_messages)

    # return messages
    return chat_messages


def acknowledge_safety_decisions(contents: list[Content]) -> None:
    """Acknowledge results of replayed calls that carry a `safety_decision`.

    The API rejects a result without `safety_acknowledgement` when its call
    carries a `safety_decision`. Calls read from a Gemini response have it
    removed, but histories imported with `messages_from_google()` or through
    the agent bridge keep it. Results are matched to calls of the latest
    model turn by id, then by name, since imported results need not carry
    their call's id.
    """
    unanswered: list[FunctionCall] = []
    for content in contents:
        if content.role == "model":
            unanswered = []
        for part in content.parts or []:
            if part.function_call is not None:
                unanswered.append(part.function_call)
            elif part.function_response is not None:
                response = part.function_response
                call = next(
                    (c for c in unanswered if response.id and c.id == response.id),
                    None,
                ) or next((c for c in unanswered if c.name == response.name), None)
                if call is None:
                    continue
                unanswered.remove(call)
                if "safety_decision" in (call.args or {}):
                    response.response = (response.response or {}) | {
                        "safety_acknowledgement": "true"
                    }


def consecutive_tool_message_reducer(
    messages: list[Content],
    message: Content,
) -> list[Content]:
    if is_tool_message(message) and len(messages) > 0 and is_tool_message(messages[-1]):
        messages[-1] = Content(
            role="user", parts=(messages[-1].parts or []) + (message.parts or [])
        )
    else:
        messages.append(message)
    return messages


def is_tool_message(message: Content) -> bool:
    return (
        message.role == "user"
        and message.parts is not None
        and len(message.parts) > 0
        and message.parts[0].function_response is not None
    )


async def content(
    client: Client,
    message: ChatMessageUser | ChatMessageAssistant | ChatMessageTool,
    emulate_reasoning: bool = False,
    computer_action: str | None = None,
) -> Content:
    """The Gemini content for a message.

    `computer_action` is the action of the computer call a result answers
    (`computer_result_actions`), which names its response.
    """
    working_reasoning_block = None
    if isinstance(message, ChatMessageUser):
        if isinstance(message.content, str):
            return Content(
                role="user", parts=[await content_part(client, message.content)]
            )
        return Content(
            role="user",
            parts=(
                [await content_part(client, content) for content in message.content]
            ),
        )
    elif isinstance(message, ChatMessageAssistant):
        if (derived := gemini_anchors_with_functions(message)) is not None:
            message = message.model_copy(update={"content": derived})
        content_parts: list[Part] = []
        # by object, as calls can share an id: an anchor takes the next call
        # under its id, and one naming an id several calls or anchors share
        # gives it no signature, as the signatures can't be told apart by call
        emitted_tool_calls: set[int] = set()
        shared_ids = gemini_shared_call_ids(message)
        sent_calls = gemini_computer_calls(message)

        def part_from_tool_call(tool_call: ToolCall) -> Part:
            if tool_call.function == "computer":
                sent = sent_calls.get(tool_call.id)
                action_name = gemini_replay_action_name(
                    tool_call, sent.action if sent else None
                )
                return Part(
                    function_call=FunctionCall(
                        id=tool_call.id,
                        name=action_name,
                        args=gemini_replay_args(action_name, tool_call, sent),
                    )
                )
            else:
                return Part(
                    function_call=FunctionCall(
                        id=tool_call.id,
                        name=tool_call.function,
                        args=tool_call.arguments,
                    )
                )

        def apply_reasoning_signature(
            part: Part, reasoning_block: ContentReasoning
        ) -> None:
            # Position-only anchors carry empty reasoning — they mark a function_call's
            # original position without a signature.
            if not reasoning_block.reasoning:
                return
            if reasoning_block.redacted:
                decoded = _decode_thought_signature(reasoning_block.reasoning)
                if decoded is not None:
                    part.thought_signature = decoded
            else:
                logger.warning(
                    "Reasoning block must have a reasoning signature to set thought_signature."
                )

        if isinstance(message.content, str):
            content_parts.append(Part(text=message.content or NO_CONTENT))
        else:
            # function calls anchored in place carry their own signatures, so a
            # signature before other content is that content's; without anchors
            # (older logs) it goes on the first tool call
            signatures_in_place = message.tool_calls is None or any(
                isinstance(c, ContentReasoning)
                and isinstance(c.internal, dict)
                and _GEMINI_FUNCTION_CALL_ID_KEY in c.internal
                for c in message.content
            )
            for i, content in enumerate(message.content):
                if isinstance(content, ContentReasoning):
                    if emulate_reasoning:
                        # Gemini position anchors are protocol state (a function_call
                        # ID + an optional thought_signature), not human-readable
                        # reasoning text. Skip them under emulate_reasoning so they
                        # don't leak into the prompt as empty <think> tags on older
                        # models (Gemini 1.5/2.0) that rely on text emulation.
                        if (
                            isinstance(content.internal, dict)
                            and _GEMINI_FUNCTION_CALL_ID_KEY in content.internal
                        ):
                            continue
                        content_parts.append(Part(text=reasoning_to_think_tag(content)))
                    else:
                        # if this is encrypted reasoning, save it for applying the thought_signature
                        # to the next part (don't emit a separate thought part during replay)
                        if content.redacted:
                            function_call_id = (
                                content.internal.get(_GEMINI_FUNCTION_CALL_ID_KEY)
                                if isinstance(content.internal, dict)
                                else None
                            )
                            if isinstance(function_call_id, str):
                                tool_call = next(
                                    (
                                        tool_call
                                        for tool_call in message.tool_calls or []
                                        if tool_call.id == function_call_id
                                        and id(tool_call) not in emitted_tool_calls
                                    ),
                                    None,
                                )
                                # an anchor's signature and position are its
                                # call's: with no call to its function under
                                # its id, they go on no part, and no signature
                                # before it is pending
                                if tool_call is None or not gemini_anchor_fits(
                                    content, tool_call
                                ):
                                    working_reasoning_block = None
                                    continue
                                part = part_from_tool_call(tool_call)
                                if content.reasoning and tool_call.id not in shared_ids:
                                    apply_reasoning_signature(part, content)
                                # else: an unsigned call is a parallel
                                # sibling of the step's first (signed) call.
                                # Gemini accepts it unsigned at its original
                                # position and rejects any borrowed
                                # signature ("Corrupted thought signature",
                                # "Tool type of function_call part does not
                                # match with tool call context").
                                content_parts.append(part)
                                emitted_tool_calls.add(id(tool_call))
                                working_reasoning_block = None
                                continue
                            working_reasoning_block = content
                        else:
                            # unencrypted reasoning (for older models or debugging)
                            content_parts.append(
                                Part(text=content.reasoning, thought=True)
                            )

                else:
                    # server side tool use
                    if isinstance(content, ContentToolUse):
                        parts_to_append = parts_from_server_tool_use(content)

                    # an empty text that carries a signature (as Gemini sends
                    # one) is replayed as it came, not as placeholder text
                    elif (
                        isinstance(content, ContentText)
                        and not content.text
                        and working_reasoning_block is not None
                        and working_reasoning_block.redacted
                        and signatures_in_place
                    ):
                        parts_to_append = [Part(text="")]

                    # other content
                    else:
                        parts_to_append = [await content_part(client, content)]

                    if not parts_to_append:
                        continue

                    # If previously there was a reasoning block, we need to set the "thought_signature"
                    # using the reasoning from that block.
                    # However, if there are unanchored tool calls in this message, the signature
                    # should go on the first tool call instead, not on text or server tool use
                    # parts (per Gemini API docs).
                    if working_reasoning_block is not None and signatures_in_place:
                        if (
                            working_reasoning_block.reasoning is not None
                            and working_reasoning_block.redacted
                        ):
                            decoded = _decode_thought_signature(
                                working_reasoning_block.reasoning
                            )
                            if decoded is not None:
                                parts_to_append[0].thought_signature = decoded
                        else:
                            logger.warning(
                                "Reasoning block must have a reasoning signature to set thought_signature."
                            )
                        # Now, reset the previous reasoning block.
                        working_reasoning_block = None
                    content_parts.extend(parts_to_append)
            content_parts = _replay_server_tool_responses_after_unsigned_calls(
                content_parts
            )

        # Now handle tool calls
        if message.tool_calls is not None:
            # New captures anchor every function_call by id in the content list,
            # so this loop is a fallback path for tool_calls that did NOT get
            # an anchor — typically legacy eval logs from before
            # anchors-for-all, any captured function_call without a name, or a
            # call whose anchor is for another function (`gemini_anchor_fits`).
            #
            # If a working_reasoning_block is in flight (visible thought-text
            # consolidation), its signature goes on the first call; the rest
            # stay unsigned, as Gemini sends parallel calls.
            for tool_call in message.tool_calls:
                if id(tool_call) in emitted_tool_calls:
                    continue

                part = part_from_tool_call(tool_call)

                # handle reasoning block if available
                if working_reasoning_block is not None:
                    apply_reasoning_signature(part, working_reasoning_block)
                    working_reasoning_block = None

                content_parts.append(part)
        return Content(role="model", parts=content_parts)

    elif isinstance(message, ChatMessageTool):
        if message.function == "computer":
            response_dict: dict[str, object] = {
                "content": message.error.message
                if message.error is not None
                else message.text,
                "safety_acknowledgement": "true",
                "url": "",
            }
            response_name = computer_action or (
                message.tool_call_id.rsplit("_", 1)[0]
                if message.tool_call_id
                else "computer"
            )
            # Computer-use models support multimodal function responses.
            fn_response_parts = await computer_tool_result_parts(message)
        else:
            response_dict = function_response_body(message)
            response_name = message.function or ""
            fn_response_parts = None
        response = FunctionResponse(
            id=message.tool_call_id,
            name=response_name,
            response=response_dict,
            parts=fn_response_parts,
        )
        parts: list[Part] = [Part(function_response=response)]
        # For non-computer tools, include images as sibling content parts
        # since most models don't support multimodal function responses.
        #
        # KNOWN LIMITATION: Gemini 3 docs prefer multimodal function responses
        # to be nested inside FunctionResponse.parts (FunctionResponsePart with
        # inline_data) rather than emitted as siblings. This sibling-Part path
        # is a deliberate workaround for Gemini 2.x and predates the Gemini 3
        # mixed-tools work. A follow-up PR should gate on is_gemini_3_plus()
        # and convert ContentImage / ContentDocument into FunctionResponsePart
        # values for newer models, falling back to siblings on Gemini 2.x.
        if message.function != "computer" and isinstance(message.content, list):
            for item in message.content:
                if isinstance(item, ContentImage):
                    parts.append(await content_part(client, item))
        return Content(role="user", parts=parts)


def function_response_body(message: ChatMessageTool) -> dict[str, object]:
    """The `FunctionResponse.response` for a non-computer tool result.

    Uses the keys the Gemini API documents: `output` for the result and
    `error` for a failed call. The older `{"content": ...}` body made
    gemini-2.5-pro repeat tool calls after a result, sometimes without end.

    No `safety_acknowledgement`: the API requires one only when the replayed
    call carries a `safety_decision` (see `acknowledge_safety_decisions()`).
    """
    if message.error is not None:
        return {"error": message.error.message}
    return {"output": message.text}


async def content_part(client: Client, content: InspectContent | str) -> Part:
    if isinstance(content, str):
        return Part.from_text(text=content or NO_CONTENT)
    elif isinstance(content, ContentText):
        return Part.from_text(text=content.text or NO_CONTENT)
    elif isinstance(content, ContentReasoning):
        raise RuntimeError("content_part should never encounter ContentReasoning")
    elif isinstance(content, ContentData):
        raise RuntimeError("Google provider should never encounter ContentData")
    elif isinstance(content, ContentToolUse):
        raise RuntimeError("Google provider should never encounter ContentToolUse")
    else:
        return await chat_content_to_part(client, content)


async def chat_content_to_part(
    client: Client,
    content: ContentImage | ContentAudio | ContentVideo | ContentDocument,
) -> Part:
    if isinstance(content, ContentImage):
        content_bytes, mime_type = inline_media_data(content.image, "image")
        return Part.from_bytes(mime_type=mime_type, data=content_bytes)
    elif isinstance(content, ContentDocument):
        media = _content_media_data(content)
        if client.vertexai or _document_fits_inline(media.content_bytes):
            return Part.from_bytes(mime_type=media.mime_type, data=media.content_bytes)
        file = await _upload_file(client, media.content_bytes, media.mime_type)
    else:
        file = await file_for_content(client, content)
    if file.uri is None:
        raise RuntimeError(f"Failed to get URI for file: {file.display_name}")
    return Part.from_uri(file_uri=file.uri, mime_type=file.mime_type)


async def extract_system_message_as_parts(
    client: Client,
    messages: list[ChatMessage],
) -> list[File | Part | Image | str] | None:
    system_parts: list[File | Part | Image | str] = []
    for message in messages:
        if message.role == "system":
            content = message.content
            if isinstance(content, str):
                system_parts.append(Part.from_text(text=content))
            elif isinstance(content, list):  # list[InspectContent]
                system_parts.extend(
                    [await content_part(client, content) for content in content]
                )
            else:
                raise ValueError(f"Unsupported system message content: {content}")

    # if every part is text then return list[str] rather than list[Part]
    # works around issue w/ open-telemetry not expecting parts
    if system_parts:
        text_parts: list[File | Part | Image | str] = []
        for p in system_parts:
            if isinstance(p, str):
                text_parts.append(p)
            elif isinstance(p, Part) and p.text is not None:
                text_parts.append(p.text)
            else:
                break

        if len(text_parts) == len(system_parts):
            return text_parts
        else:
            return system_parts

    else:
        # google-genai raises "ValueError: content is required." if the list is empty.
        return None


def chat_tool_config(tool_choice: ToolChoice) -> ToolConfig:
    if isinstance(tool_choice, ToolFunction):
        return ToolConfig(
            function_calling_config=FunctionCallingConfig(
                mode=FunctionCallingConfigMode.ANY,
                allowed_function_names=[tool_choice.name],
            )
        )
    else:
        return ToolConfig(
            function_calling_config=FunctionCallingConfig(
                mode=cast(FunctionCallingConfigMode, tool_choice.upper())
            )
        )


def gemini_native_tool_combination(tools: ToolListUnion | None) -> bool:
    """Check whether Gemini tools combine function declarations and native tools."""
    if tools is None:
        return False
    has_function_declarations = any(
        isinstance(tool, Tool) and bool(tool.function_declarations) for tool in tools
    )
    has_builtin_tool = any(
        isinstance(tool, Tool)
        and (tool.google_search is not None or tool.code_execution is not None)
        for tool in tools
    )
    return has_function_declarations and has_builtin_tool


def gemini_native_tool_combination_config(tool_choice: ToolChoice) -> ToolConfig:
    """Build ToolConfig for Gemini 3 native tools plus function declarations."""
    if isinstance(tool_choice, ToolFunction):
        function_calling_config = FunctionCallingConfig(
            mode=FunctionCallingConfigMode.ANY,
            allowed_function_names=[tool_choice.name],
        )
    else:
        # Gemini 3 requires VALIDATED rather than AUTO when a request combines
        # native server-side tools with custom function declarations.
        function_calling_config = FunctionCallingConfig(
            mode=(
                FunctionCallingConfigMode.VALIDATED
                if tool_choice == "auto"
                else cast(FunctionCallingConfigMode, tool_choice.upper())
            )
        )
    return ToolConfig(
        include_server_side_tool_invocations=True,
        function_calling_config=function_calling_config,
    )


def _consolidate_thought_signature(
    signature: bytes,
    working_reasoning_block: ContentReasoning | None,
    content: list[
        ContentText
        | ContentReasoning
        | ContentImage
        | ContentToolUse
        | ContentAudio
        | ContentVideo
        | ContentData
        | ContentDocument
    ],
) -> ContentReasoning | None:
    """Consolidate a thought_signature into the working reasoning block or create a new one.

    Returns the updated working_reasoning_block (None after consolidation).
    """
    if working_reasoning_block is None:
        content.append(
            ContentReasoning(
                reasoning=base64.b64encode(signature).decode(),
                redacted=True,
            )
        )
    else:
        working_reasoning_block.summary = working_reasoning_block.reasoning
        working_reasoning_block.reasoning = base64.b64encode(signature).decode()
        working_reasoning_block.redacted = True
    return None


def completion_choice_from_candidate(
    model: str, candidate: Candidate, computer_use: bool = False
) -> ChatCompletionChoice:
    # content we'll return
    content: list[
        ContentText
        | ContentReasoning
        | ContentImage
        | ContentToolUse
        | ContentAudio
        | ContentVideo
        | ContentData
        | ContentDocument
    ] = []

    # google distributes reasoning text and thought_signature across multiple
    # content parts -- we need to consolidate this into a single ContentReasoning
    # to match our schema (we'll unroll it back into parts on replay)
    working_reasoning_block: ContentReasoning | None = None
    function_call_ids: dict[int, str] = {}

    # content can be None when the finish_reason is SAFETY
    # content.parts can be None when the finish_reason is MALFORMED_FUNCTION_CALL
    if candidate.content is not None and candidate.content.parts is not None:
        # traverse parts
        parts = candidate.content.parts
        for i, part in enumerate(parts):
            if part.tool_response is not None:
                continue  # We pickup tool responses with part.tool_call

            if part.function_call is not None:
                # Anchor every function_call (signed AND unsigned) so replay
                # preserves the exact original part ordering. Empty-string
                # reasoning marks the anchor as position-only with no signature
                # of its own.
                #
                # Empirically (gemini-3.1-pro-preview): unsigned function_calls
                # are accepted by the verifier when emitted at their ORIGINAL
                # position (matching Google's documented "first parallel call
                # only" rule); reordering an unsigned function_call to a
                # different position produces a 400 "missing thought_signature".
                # That is what anchor-all guards against — the anchor pins the
                # position so the unsigned sibling is replayed where the model
                # emitted it, never with a borrowed signature, which Gemini
                # rejects. A server tool's response comes after the unsigned
                # calls of its step; replay restores that order.
                if part.function_call.name:
                    function_call_id = part.function_call.id or (
                        f"{part.function_call.name}_{uuid()}"
                    )
                    function_call_ids[i] = function_call_id
                    signature_b64 = (
                        base64.b64encode(part.thought_signature).decode()
                        if part.thought_signature is not None
                        else ""
                    )
                    internal: dict[str, JsonValue] = {
                        _GEMINI_FUNCTION_CALL_ID_KEY: function_call_id,
                        GEMINI_FUNCTION_KEY: part.function_call.name,
                    }
                    if (
                        computer_use
                        and part.function_call.name in GEMINI_COMPUTER_ACTIONS
                    ):
                        internal[GEMINI_FUNCTION_KEY] = "computer"
                        # the Inspect call can't tell some actions apart
                        # (`go_back`, `search`), so the anchor keeps the one sent
                        internal[GEMINI_COMPUTER_ACTION_KEY] = part.function_call.name
                        # and its arguments, with fields the Inspect call drops
                        # (`intent`), for replay (`gemini_replay_args`); as for
                        # other calls read from a response, not `safety_decision`
                        internal[GEMINI_COMPUTER_ARGS_KEY] = {
                            key: value
                            for key, value in (part.function_call.args or {}).items()
                            if key != "safety_decision"
                        }
                    content.append(
                        ContentReasoning(
                            reasoning=signature_b64,
                            redacted=True,
                            internal=internal,
                        )
                    )
                    working_reasoning_block = None
                continue

            if part.tool_call is not None:
                tool_response_part = next(
                    (
                        candidate_part
                        for candidate_part in parts[i + 1 :]
                        if candidate_part.tool_response is not None
                        and candidate_part.tool_response.id == part.tool_call.id
                    ),
                    None,
                )
                server_tool_use = server_tool_use_from_tool_call(
                    part, tool_response_part
                )
                if server_tool_use is not None:
                    content.append(server_tool_use)
                    working_reasoning_block = None
                continue

            if part.text is None and part.executable_code is None:
                # Handle inline_data parts (images, audio)
                if part.inline_data is not None:
                    # Process thought_signature before appending media content
                    # so that the ContentReasoning precedes the media in the list
                    # (on replay, the signature is applied to the next part)
                    if part.thought_signature is not None:
                        working_reasoning_block = _consolidate_thought_signature(
                            part.thought_signature, working_reasoning_block, content
                        )
                    blob = part.inline_data
                    if blob.data is not None:
                        b64 = base64.b64encode(blob.data).decode()
                        data_uri = f"data:{blob.mime_type};base64,{b64}"
                        mime = blob.mime_type or ""
                        if mime.startswith("image/"):
                            content.append(ContentImage(image=data_uri))
                        elif mime.startswith("audio/"):
                            if "wav" in mime:
                                fmt: Literal["wav", "mp3"] = "wav"
                            elif "mp3" in mime or "mpeg" in mime:
                                fmt = "mp3"
                            else:
                                logger.warning(
                                    f"Unsupported audio MIME type '{mime}', "
                                    f"skipping audio content."
                                )
                                continue
                            content.append(ContentAudio(audio=data_uri, format=fmt))
                    else:
                        logger.warning(
                            f"Received inline_data part with mime_type "
                            f"'{blob.mime_type}' but data was None — "
                            f"content dropped (intermittent API issue)."
                        )
                continue  # Skip other non-text/non-executable_code parts

            if part.code_execution_result is not None:
                continue  # We pickup code execution results with part.executable_code

            if part.text is not None and part.thought is True:
                # we'll create and append a reasoning block, saving a reference
                # to it so that we can ammend it with a thought signature if/when
                # one arrives later in the stream (note that multiple reasoning
                # parts without a signature can occur)
                working_reasoning_block = ContentReasoning(
                    reasoning=part.text,
                    redacted=False,
                )
                content.append(working_reasoning_block)
            else:
                # executable_code is its own branch: the originating Parts (and
                # their thought_signature, in mixed mode) are serialized into
                # ContentToolUse.internal["gemini_parts"] so replay can re-attach
                # the signature directly to the executable_code part. Mirrors
                # how function_call anchors are handled, and avoids overwriting
                # any preceding visible thought-text via _consolidate_thought_signature.
                if part.executable_code is not None:
                    # lookahead for execution result Part (carries its own signature)
                    result_part = (
                        parts[i + 1]
                        if i + 1 < len(parts)
                        and parts[i + 1].code_execution_result is not None
                        else None
                    )
                    content.append(
                        server_tool_use_from_executable_code(part, result_part)
                    )
                    working_reasoning_block = None
                    continue

                # Check if this block has an associated thought_signature and
                # whether it corresponds to the previous ContentReasoning block.
                if part.thought_signature is not None:
                    working_reasoning_block = _consolidate_thought_signature(
                        part.thought_signature, working_reasoning_block, content
                    )

                if part.text is not None:
                    content.append(ContentText(text=part.text))
                    # a signature after this text is not the earlier reasoning's
                    working_reasoning_block = None

    # distribute citations to individual ContentText parts with adjusted indexes
    citations = get_candidate_citations(candidate)
    if citations:
        distribute_citations_to_text_parts(content, citations)

    # now tool calls
    tool_calls: list[ToolCall] = []
    if candidate.content is not None and candidate.content.parts is not None:
        for i, part in enumerate(candidate.content.parts):
            if part.function_call:
                if (
                    part.function_call is None
                    or part.function_call.name is None
                    or part.function_call.args is None
                ):
                    raise ValueError(f"Incomplete function call: {part.function_call}")

                # If the part has a thought_signature, try and associate it with the previous working block
                if part.thought_signature and i not in function_call_ids:
                    function_call_reasoning = ContentReasoning(
                        reasoning=base64.b64encode(part.thought_signature).decode(),
                        redacted=True,
                    )
                    if working_reasoning_block is None:
                        # We make the assumption that tool calls don't have independent reasoning
                        # blocks unless they are preceded by a reasoning block.
                        content.append(function_call_reasoning)
                    elif not working_reasoning_block.redacted:
                        # Preserve visible thought text as a thought part on replay.
                        # The function_call signature still needs to be returned
                        # with the function_call part itself, so store it as a
                        # separate redacted reasoning carrier.
                        content.append(function_call_reasoning)
                        working_reasoning_block = None
                    else:
                        # attach the thought_signature to the previous reasoning block
                        working_reasoning_block.summary = (
                            working_reasoning_block.reasoning
                        )
                        working_reasoning_block.reasoning = base64.b64encode(
                            part.thought_signature
                        ).decode()
                        working_reasoning_block.redacted = True
                        working_reasoning_block = None

                if computer_use and part.function_call.name in GEMINI_COMPUTER_ACTIONS:
                    tool_calls.append(
                        tool_call_from_gemini_computer_action(
                            part.function_call, function_call_ids.get(i)
                        )
                    )
                else:
                    if part.function_call.args:
                        part.function_call.args.pop("safety_decision", None)
                    function_call_id = function_call_ids.get(i) or (
                        part.function_call.id or f"{part.function_call.name}_{uuid()}"
                    )
                    tool_calls.append(
                        ToolCall(
                            id=function_call_id,
                            function=part.function_call.name,
                            arguments=part.function_call.args,
                        )
                    )

    # stop reason
    stop_reason = finish_reason_to_stop_reason(
        candidate.finish_reason or FinishReason.STOP
    )
    # Gemini also ends a turn that calls tools with STOP. A turn with no finish
    # reason was cut off, so its calls may be incomplete.
    if tool_calls and candidate.finish_reason == FinishReason.STOP:
        stop_reason = "tool_calls"

    # if finish reason is MALFORMED_FUNCTION_CALL then we should put words the model's
    # mouth indicating that it had trouble calling a tool
    # (see https://github.com/googleapis/python-genai/issues/430#issuecomment-3592369131)
    if candidate.finish_reason == FinishReason.MALFORMED_FUNCTION_CALL:
        content.append(
            ContentText(
                text=malformed_function_apology(_malformed_function_message(candidate))
            )
        )

    # build choice
    choice = ChatCompletionChoice(
        message=ChatMessageAssistant(
            content=content if len(content) > 0 else "",
            tool_calls=tool_calls if len(tool_calls) > 0 else None,
            model=model,
            source="generate",
        ),
        stop_reason=stop_reason,
        stop_details=collect_stop_details(
            "google", logger, lambda: google_stop_details(candidate)
        ),
    )

    # add logprobs if provided
    if candidate.logprobs_result:
        logprobs: list[Logprob] = []
        if (
            candidate.logprobs_result.chosen_candidates
            and candidate.logprobs_result.top_candidates
        ):
            for chosen, top in zip(
                candidate.logprobs_result.chosen_candidates,
                candidate.logprobs_result.top_candidates,
            ):
                if chosen.token and chosen.log_probability:
                    logprobs.append(
                        Logprob(
                            token=chosen.token,
                            logprob=chosen.log_probability,
                            top_logprobs=[
                                TopLogprob(token=c.token, logprob=c.log_probability)
                                for c in (top.candidates or [])
                                if c.token and c.log_probability
                            ],
                        )
                    )
            choice.logprobs = Logprobs(content=logprobs)

    return choice


def completion_choices_from_candidates(
    model: str,
    response: GenerateContentResponse,
    computer_use: bool = False,
) -> list[ChatCompletionChoice]:
    candidates = response.candidates
    if candidates:
        candidates_list = sorted(candidates, key=lambda c: c.index or 0)
        return [
            completion_choice_from_candidate(model, candidate, computer_use)
            for candidate in candidates_list
        ]
    elif response.prompt_feedback:
        prompt_feedback = response.prompt_feedback
        return [
            ChatCompletionChoice(
                message=ChatMessageAssistant(
                    content=prompt_feedback_to_content(prompt_feedback),
                    model=model,
                    source="generate",
                ),
                stop_reason="content_filter",
                stop_details=collect_stop_details(
                    "google",
                    logger,
                    lambda: prompt_feedback_stop_details(prompt_feedback),
                ),
            )
        ]
    else:
        return [
            ChatCompletionChoice(
                message=ChatMessageAssistant(
                    content=NO_CONTENT,
                    model=model,
                    source="generate",
                ),
                stop_reason="stop",
            )
        ]


def prompt_feedback_to_content(
    feedback: GenerateContentResponsePromptFeedback,
) -> str:
    content: list[str] = []
    block_reason = str(feedback.block_reason) if feedback.block_reason else "UNKNOWN"
    content.append(f"BLOCKED: {block_reason}")

    if feedback.block_reason_message is not None:
        content.append(feedback.block_reason_message)
    if feedback.safety_ratings is not None:
        content.extend(
            [rating.model_dump_json(indent=2) for rating in feedback.safety_ratings]
        )
    return "\n".join(content)


async def _report_stream_part_delta(part: Part) -> None:
    """Report one streamed content part to the model layer's stream observer.

    Text and thought parts stream as fragments; a function call arrives whole
    in a single part, so it is reported as one tool-call delta with complete
    arguments. Parts carrying neither (executable code, inline data, ...)
    already produced a heartbeat via the per-chunk progress report. No-op
    without an on_stream consumer (see `report_model_stream_delta`).
    """
    if not model_stream_requested():
        return
    if part.thought is True and part.text:
        await report_model_stream_delta(StreamReasoningEvent(reasoning=part.text))
    elif part.text:
        await report_model_stream_delta(StreamTextEvent(text=part.text))
    elif part.function_call is not None:
        await report_model_stream_delta(
            StreamToolCallEvent(
                id=part.function_call.id,
                function=part.function_call.name,
                arguments=(
                    json.dumps(part.function_call.args)
                    if part.function_call.args is not None
                    else ""
                ),
            )
        )


def usage_metadata_to_model_usage(
    metadata: GenerateContentResponseUsageMetadata | None,
) -> ModelUsage | None:
    if metadata is None:
        return None
    # Gemini reports `prompt_token_count` as the full prompt size including
    # any cached portion. To match the convention used by the OpenAI and
    # Anthropic providers — where `input_tokens` is fresh (uncached) input
    # and `input_tokens_cache_read` is the cache hit — subtract out the
    # cached count from `input_tokens` and surface it separately.
    cached = metadata.cached_content_token_count or 0
    prompt = metadata.prompt_token_count or 0
    # Prompt tokens from built-in tool results (search, code execution, URL
    # context) are reported outside `prompt_token_count` but are input the
    # model read, and are part of `total_token_count`.
    tool_use_prompt = metadata.tool_use_prompt_token_count or 0
    # Gemini also reports thoughts separately from candidates. Fold them into
    # `output_tokens` to match the OpenAI/Anthropic convention — reasoning is
    # included in output (Gemini bills thinking at the output rate), with
    # `reasoning_tokens` as the detail subset. This also keeps output-metered
    # token limits (`token_limit(type="output")`) counting thinking tokens.
    thoughts = metadata.thoughts_token_count or 0
    return ModelUsage(
        input_tokens=max(prompt - cached, 0) + tool_use_prompt,
        output_tokens=(metadata.candidates_token_count or 0) + thoughts,
        total_tokens=metadata.total_token_count or 0,
        input_tokens_cache_read=cached or None,
        reasoning_tokens=thoughts,
    )


def server_tool_use_from_executable_code(
    executable_code_part: Part, result_part: Part | None
) -> ContentToolUse:
    executable_code = executable_code_part.executable_code
    assert executable_code is not None
    result = result_part.code_execution_result if result_part is not None else None

    # parse out output and error
    if result is not None:
        result_output = result.output or ""
        if result.outcome is not None and result.outcome != Outcome.OUTCOME_OK:
            result_error: str | None = result.outcome
        else:
            result_error = None
    else:
        result_output = ""
        result_error = None

    # serialize the originating Parts so we can replay them verbatim — this
    # preserves any thought_signature carried on either part, which Gemini 3
    # mixed-mode requires on the next turn (mirrors the web_search path).
    internal_parts = [
        executable_code_part.model_dump(exclude_none=True, by_alias=True, mode="json")
    ]
    if result_part is not None:
        internal_parts.append(
            result_part.model_dump(exclude_none=True, by_alias=True, mode="json")
        )

    return ContentToolUse(
        tool_type="code_execution",
        id="",
        name=executable_code.language or Language.LANGUAGE_UNSPECIFIED,
        arguments=executable_code.code or "",
        result=result_output,
        error=result_error,
        internal={"gemini_parts": cast(JsonValue, internal_parts)},
    )


def server_tool_use_from_tool_call(
    tool_call_part: Part, tool_response_part: Part | None
) -> ContentToolUse | None:
    """Convert a Gemini server-side tool call into Inspect content."""
    assert tool_call_part.tool_call is not None
    tool_call = tool_call_part.tool_call
    tool_response = (
        tool_response_part.tool_response if tool_response_part is not None else None
    )
    internal_parts = [
        tool_call_part.model_dump(exclude_none=True, by_alias=True, mode="json")
    ]
    if tool_response_part is not None:
        internal_parts.append(
            tool_response_part.model_dump(exclude_none=True, by_alias=True, mode="json")
        )
    if tool_call.tool_type not in _SUPPORTED_SERVER_TOOL_TYPES:
        warn_once(
            logger,
            f"Skipping unsupported Google server-side tool call type: {tool_call.tool_type!r}.",
        )
        return None
    return ContentToolUse(
        tool_type="web_search",
        id=tool_call.id or "",
        name=tool_call.tool_type.value,
        arguments=json.dumps(tool_call.args or {}),
        result=json.dumps(tool_response.response if tool_response else {}),
        internal={"gemini_parts": cast(JsonValue, internal_parts)},
    )


def _replay_server_tool_responses_after_unsigned_calls(parts: list[Part]) -> list[Part]:
    """Move each server tool response after the unsigned function calls that follow it.

    Gemini sends a step that runs a server tool (such as search) and calls
    functions in parallel as `[tool_call (signed), function_call (unsigned),
    ..., tool_response (signed)]`. Inspect stores the server tool's call and
    response together in one `ContentToolUse`, so they are rebuilt next to each
    other. Gemini rejects an unsigned function_call placed after the response
    ("Function call is missing a thought_signature") and one given the server
    tool's signature ("Tool type of function_call part does not match with tool
    call context"). This restores the order Gemini sent.

    A run ends at any part other than an unsigned function_call: a signed
    function_call starts a new step, and text, thoughts and other tool parts
    came after the response.
    """
    replayed: list[Part] = []
    held_responses: list[Part] = []
    for part in parts:
        if part.function_call is not None and part.thought_signature is None:
            replayed.append(part)
        elif part.tool_response is not None:
            held_responses.append(part)
        else:
            replayed.extend(held_responses)
            held_responses.clear()
            replayed.append(part)
    replayed.extend(held_responses)
    return replayed


def parts_from_server_tool_use(tool: ContentToolUse) -> list[Part]:
    """Reconstruct Gemini request parts from server-side tool use."""
    if tool.tool_type == "web_search":
        if (
            isinstance(tool.internal, dict)
            and (gemini_parts := tool.internal.get("gemini_parts")) is not None
            and isinstance(gemini_parts, list)
        ):
            gemini_request_parts = [Part.model_validate(part) for part in gemini_parts]
            missing_signature = any(
                part.tool_call is not None and part.thought_signature is None
                for part in gemini_request_parts
            )
            if not missing_signature:
                return gemini_request_parts
            warn_once(
                logger,
                "Skipping Gemini server-side web search replay because the saved tool call is missing a thought_signature.",
            )
        return []

    if tool.tool_type != "code_execution":
        return []

    # Prefer the verbatim parts captured at response time — they preserve any
    # thought_signature carried on executable_code / code_execution_result,
    # which Gemini 3 mixed-mode requires on the next turn.
    if (
        isinstance(tool.internal, dict)
        and (gemini_parts := tool.internal.get("gemini_parts")) is not None
        and isinstance(gemini_parts, list)
    ):
        return [Part.model_validate(part) for part in gemini_parts]

    # Cross-replay support for `code_execution` captured via the Interactions API.
    if (
        isinstance(tool.internal, dict)
        and (interactions_steps := tool.internal.get("interactions_steps")) is not None
        and isinstance(interactions_steps, list)
    ):
        from inspect_ai.model._compaction.edit import (
            TOOL_RESULT_REMOVED,
            is_result_cleared,
        )

        result_cleared = is_result_cleared(tool)
        parts_out: list[Part] = []
        for raw_step in interactions_steps:
            if not isinstance(raw_step, dict):
                continue
            step_type = raw_step.get("type")
            if step_type == "code_execution_call":
                args = raw_step.get("arguments")
                raw_code = (
                    args.get("code") if isinstance(args, dict) else tool.arguments
                )
                code = "" if raw_code is None else str(raw_code)
                lang_val = args.get("language") if isinstance(args, dict) else None
                raw_lang = (
                    str(lang_val).upper()
                    if lang_val is not None and str(lang_val)
                    else "PYTHON"
                )
                try:
                    lang = Language(raw_lang)
                except ValueError:
                    lang = Language.LANGUAGE_UNSPECIFIED
                exec_part = Part.from_executable_code(code=code, language=lang)
                raw_sig = raw_step.get("signature")
                if isinstance(raw_sig, str) and raw_sig:
                    decoded_sig = _decode_thought_signature(raw_sig)
                    if decoded_sig is not None:
                        exec_part.thought_signature = decoded_sig
                parts_out.append(exec_part)
            elif step_type == "code_execution_result":
                outcome = (
                    Outcome.OUTCOME_FAILED
                    if raw_step.get("is_error")
                    else Outcome.OUTCOME_OK
                )
                res_val = raw_step.get("result")
                output_str = (
                    TOOL_RESULT_REMOVED
                    if result_cleared
                    else (res_val if isinstance(res_val, str) else tool.result)
                )
                parts_out.append(
                    Part.from_code_execution_result(outcome=outcome, output=output_str)
                )
        return parts_out

    # Legacy fallback for eval logs captured before signatures were preserved
    # on executable_code: reconstruct from the typed fields. No signature is
    # available, so this only round-trips correctly in single-tool (non-mixed)
    # mode where Gemini does not require a signature on these parts.
    code_execution_parts: list[Part] = [
        Part.from_executable_code(code=tool.arguments, language=Language(tool.name))
    ]
    if tool.result or tool.error:
        code_execution_parts.append(
            Part.from_code_execution_result(
                outcome=Outcome(tool.error) if tool.error else Outcome.OUTCOME_OK,
                output=tool.result,
            )
        )
    return code_execution_parts


def finish_reason_to_stop_reason(finish_reason: FinishReason) -> StopReason:
    match finish_reason:
        case FinishReason.STOP:
            return "stop"
        case FinishReason.MAX_TOKENS | FinishReason.CONTINUATION:
            # CONTINUATION reaches an output only when it cannot be continued
            # (see `_continuation_token`), which leaves it cut at a token limit
            return "max_tokens"
        case (
            FinishReason.SAFETY
            | FinishReason.RECITATION
            | FinishReason.BLOCKLIST
            | FinishReason.PROHIBITED_CONTENT
            | FinishReason.SPII
            | FinishReason.IMAGE_SAFETY
            | FinishReason.IMAGE_PROHIBITED_CONTENT
            | FinishReason.IMAGE_RECITATION
        ):
            return "content_filter"
        case _:
            # Note: to avoid adding another option to StopReason,
            # this includes FinishReason.MALFORMED_FUNCTION_CALL
            return "unknown"


def _enum_name(value: Any) -> str:
    """Plain string for a genai enum (or any value)."""
    return getattr(value, "name", None) or str(value)


def _google_safety_categories(safety_ratings: Any) -> list[StopCategory]:
    """Build StopCategory entries from the blocked safety ratings."""
    categories: list[StopCategory] = []
    for rating in safety_ratings or []:
        if not getattr(rating, "blocked", None):
            continue
        category = getattr(rating, "category", None)
        if category is None:
            continue
        probability = getattr(rating, "probability", None)
        categories.append(
            StopCategory(
                category=_enum_name(category),
                level=_enum_name(probability) if probability is not None else None,
            )
        )
    return categories


def google_stop_details(candidate: Candidate) -> StopDetails | None:
    """Extract safety/refusal detail from a Gemini candidate."""
    finish_reason = candidate.finish_reason
    categories = _google_safety_categories(candidate.safety_ratings)
    is_safety = (
        finish_reason is not None
        and finish_reason_to_stop_reason(finish_reason) == "content_filter"
    )
    if not categories and not is_safety:
        return None
    return StopDetails(
        type=_enum_name(finish_reason) if finish_reason is not None else None,
        explanation=getattr(candidate, "finish_message", None),
        categories=categories,
    )


def prompt_feedback_stop_details(
    feedback: GenerateContentResponsePromptFeedback,
) -> StopDetails | None:
    """Extract safety detail from a prompt-level block (no candidates)."""
    block_reason = getattr(feedback, "block_reason", None)
    categories = _google_safety_categories(feedback.safety_ratings)
    explanation = getattr(feedback, "block_reason_message", None)
    if explanation is None and block_reason is not None:
        explanation = f"Blocked: {_enum_name(block_reason)}"
    return StopDetails(
        type=_enum_name(block_reason) if block_reason is not None else None,
        explanation=explanation,
        categories=categories,
    )


def parse_safety_settings(
    safety_settings: Any,
) -> list[SafetySettingDict]:
    # ensure we have a dict
    if isinstance(safety_settings, str):
        safety_settings = json.loads(safety_settings)
    if not isinstance(safety_settings, dict):
        raise ValueError(f"{SAFETY_SETTINGS} must be dictionary.")

    parsed_settings: list[SafetySettingDict] = []
    for key, value in safety_settings.items():
        if not isinstance(key, str):
            raise ValueError(f"Unexpected type for harm category: {key}")
        if not isinstance(value, str):
            raise ValueError(f"Unexpected type for harm block threshold: {value}")
        key = str_to_harm_category(key)
        value = str_to_harm_block_threshold(value)
        parsed_settings.append({"category": key, "threshold": value})
    return parsed_settings


def str_to_harm_category(category: str) -> HarmCategory:
    category = category.upper()
    # `in` instead of `==` to allow users to pass in short version e.g. "HARASSMENT" or
    # long version e.g. "HARM_CATEGORY_HARASSMENT" strings.
    if "CIVIC_INTEGRITY" in category:
        return HarmCategory.HARM_CATEGORY_CIVIC_INTEGRITY
    if "DANGEROUS_CONTENT" in category:
        return HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT
    if "HATE_SPEECH" in category:
        return HarmCategory.HARM_CATEGORY_HATE_SPEECH
    if "HARASSMENT" in category:
        return HarmCategory.HARM_CATEGORY_HARASSMENT
    if "SEXUALLY_EXPLICIT" in category:
        return HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT
    if "UNSPECIFIED" in category:
        return HarmCategory.HARM_CATEGORY_UNSPECIFIED
    raise ValueError(f"Unknown HarmCategory: {category}")


def str_to_harm_block_threshold(threshold: str) -> HarmBlockThreshold:
    threshold = threshold.upper()
    if "LOW" in threshold:
        return HarmBlockThreshold.BLOCK_LOW_AND_ABOVE
    if "MEDIUM" in threshold:
        return HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE
    if "HIGH" in threshold:
        return HarmBlockThreshold.BLOCK_ONLY_HIGH
    if "NONE" in threshold:
        return HarmBlockThreshold.BLOCK_NONE
    if "OFF" in threshold:
        return HarmBlockThreshold.OFF
    raise ValueError(f"Unknown HarmBlockThreshold: {threshold}")


def _url_origin(url: str | None) -> tuple[str, str, int | None] | None:
    """Return normalized `(scheme, host, port)` origin for a URL, or None."""
    if not url:
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if not parsed.scheme or not parsed.hostname:
        return None
    scheme = parsed.scheme.lower()
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return (scheme, parsed.hostname.lower(), port)


def _client_async_httpx(client: Client) -> Any:
    """Return the SDK client's active async httpx client, or None (e.g. Vertex mTLS)."""
    return client._api_client._async_httpx_client  # noqa: SLF001  # google-genai has no public accessor for the active async httpx client; needed to attach HTTP hooks and skip them when the SDK clears it (e.g. Vertex mTLS)


def _files_cache_key(client: Client, content_bytes: bytes, mime_type: str) -> str:
    """Key for the Files API upload cache.

    An upload is reused only for the same bytes and MIME type, on the same
    backend, endpoint and account (API key or quota project; project and
    location on Vertex). The API key is only mixed into a sha256 digest, so it
    is never stored. Keys from the older format (the sha256 of the bytes alone)
    never match, so their entries are not reused.
    """
    api_client = client._api_client  # noqa: SLF001  # google-genai has no public accessor for the client's endpoint, project, location or key; without them an upload could be reused across accounts
    headers = api_client._http_options.headers or {}
    scope = [
        "vertex" if client.vertexai else "gemini",
        api_client._http_options.base_url,
        api_client.project,
        api_client.location,
        api_client.api_key,
        headers.get("x-goog-user-project"),
        mime_type,
        hashlib.sha256(content_bytes).hexdigest(),
    ]
    digest = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    return f"v2:{digest}"


def _document_fits_inline(content_bytes: bytes) -> bool:
    """Whether a document's base64-encoded bytes are within the inline threshold.

    Documents that fit are sent inline: Vertex AI has no Files API, and a
    generateContent proxy need not expose one either. Larger documents are
    uploaded through the Files API, which only the Gemini Developer API has.
    """
    encoded_bytes = 4 * ((len(content_bytes) + 2) // 3)
    return encoded_bytes <= _MAX_INLINE_DOCUMENT_BYTES


class _MediaData(NamedTuple):
    content_bytes: bytes
    mime_type: str


def _content_media_data(
    content: ContentAudio | ContentVideo | ContentDocument,
) -> _MediaData:
    """Decode audio, video or document content to its bytes and MIME type."""
    if isinstance(content, ContentAudio):
        file = content.audio
    elif isinstance(content, ContentVideo):
        file = content.video
    else:
        file = content.document
    content_bytes, mime_type = inline_media_data(
        file,
        "audio"
        if isinstance(content, ContentAudio)
        else "video"
        if isinstance(content, ContentVideo)
        else "document",
        mime_type_hint=(
            ("audio/mpeg" if content.format == "mp3" else "audio/wav")
            if isinstance(content, ContentAudio)
            else {
                "mp4": "video/mp4",
                "mpeg": "video/mpeg",
                "mov": "video/quicktime",
            }[content.format]
            if isinstance(content, ContentVideo)
            else content.mime_type
        ),
    )
    return _MediaData(content_bytes, mime_type)


async def file_for_content(
    client: Client, content: ContentAudio | ContentVideo | ContentDocument
) -> File:
    media = _content_media_data(content)
    return await _upload_file(client, media.content_bytes, media.mime_type)


async def _upload_file(client: Client, content_bytes: bytes, mime_type: str) -> File:
    # helper to write trace messages
    def trace(message: str) -> None:
        trace_message(logger, "Google Files", message)

    cache_key = _files_cache_key(client, content_bytes, mime_type)
    # we cache uploads for re-use, open the db where we track that
    # (track up to 1 million previous uploads)
    with inspect_kvstore("google_files", 1000000) as files_db:
        # can we serve from existing uploads?
        uploaded_file = files_db.get(cache_key)
        if uploaded_file:
            try:
                upload: File = client.files.get(name=uploaded_file)
                assert upload.state
                if upload.state.name == "ACTIVE":
                    trace(f"Using uploaded file: {uploaded_file}")
                    return upload
                else:
                    trace(
                        f"Not using uploaded file '{uploaded_file} (state was {upload.state})"
                    )
            except Exception as ex:
                trace(f"Error attempting to access uploaded file: {ex}")
                files_db.delete(cache_key)
        # do the upload (and record it)
        upload = client.files.upload(
            file=BytesIO(content_bytes), config=dict(mime_type=mime_type)
        )
        while upload.state.name == "PROCESSING":  # type: ignore[union-attr]
            await anyio.sleep(3)
            assert upload.name
            upload = client.files.get(name=upload.name)
        if upload.state.name == "FAILED":  # type: ignore[union-attr]
            trace(f"Failed to upload file '{upload.name}: {upload.error}")
            raise ValueError(f"Google file upload failed: {upload.error}")
        # trace and record it
        trace(f"Uploaded file: {upload.name}")
        files_db.put(cache_key, str(upload.name))
        # return the file
        return upload


def _malformed_function_retry(
    response: GenerateContentResponse, tool_choice: ToolChoice
) -> tuple[list[Content], ToolConfig | None]:
    content = [
        Content(
            role="model",
            parts=[
                Part(
                    text=malformed_function_attempt(
                        _malformed_function_message(response)
                    )
                )
            ],
        ),
        Content(role="user", parts=[Part(text=MALFORMED_FUNCTION_RETRY_PROMPT)]),
    ]

    # force tool calling if it was 'auto'
    tool_config = chat_tool_config("any") if tool_choice == "auto" else None

    return content, tool_config


def _malformed_function_message(candidate: Candidate | GenerateContentResponse) -> str:
    # resolve candidate
    if isinstance(candidate, GenerateContentResponse):
        if not candidate.candidates:
            return DEFAULT_MALFORMED_FUNCTION_MESSAGE

        candidate = candidate.candidates[0]

    if candidate.finish_message:
        return candidate.finish_message
    else:
        return DEFAULT_MALFORMED_FUNCTION_MESSAGE


def _continuation_token(
    response: GenerateContentResponse, parameters: GenerateContentConfig
) -> bytes | None:
    """The token to continue a response with, or None if it is complete.

    Only a request for a single candidate is continued: a continuation
    resumes the request, not one candidate of several. Otherwise the
    `CONTINUATION` candidates are returned as they are, with stop reason
    `max_tokens`.
    """
    candidates = response.candidates or []
    if not any(c.finish_reason == FinishReason.CONTINUATION for c in candidates):
        return None
    if len(candidates) != 1 or (parameters.candidate_count or 1) > 1:
        warn_once(
            logger,
            "Gemini returned a CONTINUATION response with several candidates, "
            "which Inspect does not continue. The truncated candidates are "
            "returned with stop reason 'max_tokens'.",
        )
        return None
    if not candidates[0].continuation_token:
        warn_once(
            logger,
            "Gemini returned a CONTINUATION response without a continuation "
            "token. The truncated response is returned with stop reason "
            "'max_tokens'.",
        )
        return None
    return candidates[0].continuation_token


def _merge_continuation_legs(
    legs: list[GenerateContentResponse],
) -> GenerateContentResponse:
    """Merge the legs of a continued response into one response.

    `merge_continuation_responses` keeps each leg's parts apart, signatures
    included, and shifts grounding chunk and part indices. Two more things are
    needed for the merged response to convert like a single one:

    - Grounding segment offsets are read as offsets into the response's
      output text (see `get_candidate_citations`), so a later leg's segments
      are moved past the output text of the legs before it.
    - A part with only a thought signature becomes signed empty text, so that
      it converts and replays in its place, and an empty part without one is
      dropped (it has nothing to replay).
    """
    if len(legs) == 1:
        return legs[0]

    shifted_legs: list[GenerateContentResponse] = []
    text_length = 0
    for leg in legs:
        candidate = leg.candidates[0] if leg.candidates else None
        if candidate is not None and text_length > 0:
            leg = leg.model_copy(
                update={
                    "candidates": [_shift_grounding_segments(candidate, text_length)]
                }
            )
        shifted_legs.append(leg)
        text_length += len(_output_text(leg).encode("utf-8"))

    merged = merge_continuation_responses(shifted_legs)
    if not merged.candidates:
        return merged
    candidate = merged.candidates[0]
    if candidate.content is None or not candidate.content.parts:
        return merged

    parts = [
        continued
        for part in candidate.content.parts
        if (continued := _continued_part(part)) is not None
    ]
    return merged.model_copy(
        update={
            "candidates": [
                candidate.model_copy(
                    update={
                        "content": candidate.content.model_copy(update={"parts": parts})
                    }
                ),
                *merged.candidates[1:],
            ]
        }
    )


def _continued_part(part: Part) -> Part | None:
    """A part of a continued response as it converts (see `_merge_continuation_legs`)."""
    if part.text or _part_fields(part) - {"text", "thought_signature"}:
        return part
    if part.thought_signature:
        return Part(text="", thought_signature=part.thought_signature)
    return None


def _part_fields(part: Part) -> set[str]:
    """The fields a part sets, counting `thought=False` as unset."""
    return {
        name
        for name, value in part.model_dump(exclude_none=True).items()
        if not (name == "thought" and value is False)
    }


def _output_text(response: GenerateContentResponse) -> str:
    """The first candidate's output text, as the SDK's `response.text` reads it.

    Its text parts other than thoughts, with nothing between them.
    """
    candidate = response.candidates[0] if response.candidates else None
    parts = (candidate.content.parts if candidate and candidate.content else None) or []
    return "".join(part.text or "" for part in parts if not part.thought)


def _shift_grounding_segments(candidate: Candidate, offset: int) -> Candidate:
    """Move a candidate's grounding segment offsets later by `offset`."""
    metadata = candidate.grounding_metadata
    if metadata is None or not metadata.grounding_supports:
        return candidate
    supports = [
        support.model_copy(
            update={
                "segment": support.segment.model_copy(
                    update={
                        "start_index": (support.segment.start_index or 0) + offset,
                        "end_index": support.segment.end_index + offset
                        if support.segment.end_index is not None
                        else None,
                    }
                )
            }
        )
        if support.segment is not None
        else support
        for support in metadata.grounding_supports
    ]
    return candidate.model_copy(
        update={
            "grounding_metadata": metadata.model_copy(
                update={"grounding_supports": supports}
            )
        }
    )
