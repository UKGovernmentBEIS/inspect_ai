import math
import os
from collections.abc import Awaitable, Callable
from logging import getLogger
from typing import Any, Literal, cast

import anyio
from openai import (
    APIStatusError,
    AsyncAzureOpenAI,
    AsyncBedrockOpenAI,
    AsyncOpenAI,
    BadRequestError,
    DefaultAsyncHttpxClient,
    NotGiven,
    RateLimitError,
)
from openai._types import NOT_GIVEN  # noqa: PLC2701  # dec-17-2026 baseline
from openai.types.chat import ChatCompletion
from openai.types.responses import Response, ResponseCompactionItem
from typing_extensions import override

from inspect_ai._util.content import Content, ContentReasoning
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.http_defaults_httpx2 import default_client_kwargs
from inspect_ai._util.logger import warn_once
from inspect_ai.log._samples import set_active_model_event_call
from inspect_ai.model._generate_config import has_image_output, normalized_batch_config
from inspect_ai.model._providers._openai_timeout import (
    openai_client_timeout,
    openai_http_timeout,
)
from inspect_ai.model._providers.openai_completions import (
    generate_completions,
)
from inspect_ai.model._providers.openai_responses import (
    generate_responses,
    responses_config_extra_body,
)
from inspect_ai.model._providers.util.hooks import HttpxHooks
from inspect_ai.model._retry import ModelRetryConfig, batch_admin_retry_config
from inspect_ai.tool import ToolChoice, ToolInfo

from .._chat_message import ChatMessage, ChatMessageAssistant
from .._generate_config import GenerateConfig
from .._model import CompactionResponseUnusable, ModelAPI, RetryDecision
from .._model_call import ModelCall, as_error_response
from .._model_output import ModelOutput, ModelUsage, ServedModelUsage
from .._openai import (
    is_latest_model,
    openai_classify_retry,
    openai_media_filter,
    openai_should_retry,
    reasons_by_default_model,
)
from .._openai_models import (
    ReasoningEffort,
    TopEffort,
    accepted_reasoning_effort_model,
    always_reasons_model,
    is_gpt_5_model,
    is_gpt_5_plus_model,
    is_o_series_model,
    openai_gpt_version,
    top_reasoning_effort_model,
)
from .._openai_responses import (
    chat_messages_from_compact_response,
    is_native_tool_configured,
    model_usage_from_compact_response,
    openai_responses_inputs,
    pad_tool_messages_for_token_counting,
    responses_reasoning_from_reasoning,
)
from .._stream import model_stream_requested
from ._first_party import FRONTIER_MODELS
from ._openai_batch import OpenAIBatcher
from .util import (
    check_azure_deployment_mismatch,
    environment_prerequisite_error,
    model_base_url,
    normalize_stream_arg,
    require_azure_base_url,
    resolve_api_key,
    resolve_azure_token_provider,
    resolve_bedrock_base_url,
    resolve_bedrock_region,
    resolve_bedrock_token_provider,
)

logger = getLogger(__name__)

OPENAI_API_KEY = "OPENAI_API_KEY"
OPENAI_SAFETY_IDENTIFIER = "OPENAI_SAFETY_IDENTIFIER"
AZURE_OPENAI_API_KEY = "AZURE_OPENAI_API_KEY"
AZUREAI_OPENAI_API_KEY = "AZUREAI_OPENAI_API_KEY"

# Bedrock environment variables
BEDROCK_OPENAI_API_KEY = "BEDROCK_OPENAI_API_KEY"
AWS_BEARER_TOKEN_BEDROCK = "AWS_BEARER_TOKEN_BEDROCK"

# Azure base URL environment variables
AZURE_OPENAI_BASE_URL_VARS = [
    "AZUREAI_OPENAI_BASE_URL",
    "AZURE_OPENAI_BASE_URL",
    "AZURE_OPENAI_ENDPOINT",
]

# Bedrock base URL environment variables (BEDROCK_OPENAI_BASE_URL is the
# Inspect-convention name; AWS_BEDROCK_BASE_URL is the AWS-standard name, also
# read natively by the OpenAI SDK)
BEDROCK_OPENAI_BASE_URL_VARS = [
    "BEDROCK_OPENAI_BASE_URL",
    "AWS_BEDROCK_BASE_URL",
]


# NOTE: If you are creating a new provider that is OpenAI compatible you should inherit from OpenAICompatibleAPI rather than OpenAIAPI.


# Responses API encrypted reasoning blobs average ~5 UTF-8 bytes per token
# (see #5754).
_ENCRYPTED_REASONING_BYTES_PER_TOKEN = 5


def _prepare_responses_fallback_input(
    messages: list[ChatMessage],
    *,
    include_earlier_turns: bool,
) -> tuple[list[ChatMessage], int]:
    """Prepare messages and estimate encrypted reasoning tokens for fallback counting.

    Clears `summary` on redacted `ContentReasoning` items across all assistant
    messages without mutating caller objects so `count_tokens()` matches
    `responses_reasoning_from_reasoning()`, which drops summaries when
    `redacted=True`. Sums UTF-8 byte lengths of encrypted blobs within the replay
    window and rounds up once across the total.
    """
    start_index = (
        0
        if include_earlier_turns
        else max((i for i, m in enumerate(messages) if m.role == "user"), default=-1)
        + 1
    )

    prepared_messages: list[ChatMessage] = []
    total_blob_bytes = 0

    for index, message in enumerate(messages):
        if isinstance(message, ChatMessageAssistant) and isinstance(
            message.content, list
        ):
            new_content: list[Content] | None = None
            in_replay_window = index >= start_index
            for part_index, part in enumerate(message.content):
                if isinstance(part, ContentReasoning):
                    if in_replay_window:
                        encrypted = responses_reasoning_from_reasoning(part).get(
                            "encrypted_content"
                        )
                        if isinstance(encrypted, str) and encrypted:
                            total_blob_bytes += len(
                                encrypted.encode("utf-8", errors="replace")
                            )
                    if part.redacted and part.summary:
                        if new_content is None:
                            new_content = list(message.content)
                        new_content[part_index] = part.model_copy(
                            update={"summary": None}
                        )
            if new_content is not None:
                message = message.model_copy(update={"content": new_content})
        prepared_messages.append(message)

    reasoning_tokens = (
        math.ceil(total_blob_bytes / _ENCRYPTED_REASONING_BYTES_PER_TOKEN)
        if total_blob_bytes
        else 0
    )
    return prepared_messages, reasoning_tokens


def _is_stream_rejected_error(
    response: ModelOutput | tuple[ModelOutput | Exception, ModelCall],
) -> bool:
    """Whether *response* is a 400 that names `stream` as the offending param.

    This is how the API rejects streaming per se (rather than something else
    about the request) — e.g. streaming a reasoning model from an
    organization that hasn't completed verification.
    """
    if not isinstance(response, tuple):
        return False
    error = response[0]
    return isinstance(error, BadRequestError) and error.param == "stream"


def _unavailable_token_provider() -> str:
    """Stand in for the token provider of a model created from an eval log.

    Logs record the function as `None`. Refusing here, when a request is about to
    be sent, keeps the model from using another credential but still lets a log be
    scored by scorers that don't call it.
    """
    raise PrerequisiteError(
        "This model can't send requests: azure_ad_token_provider is None. Eval logs "
        "don't record the function, so a model created from a log doesn't have it. "
        "Run the eval again with the function, or resume it as an eval set."
    )


class OpenAIAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        responses_api: bool | None = None,
        responses_store: bool | None = None,
        service_tier: str | None = None,
        client_timeout: float | None = None,
        background: bool | None = None,
        streaming: bool | Literal["auto"] = "auto",
        **model_args: Any,
    ) -> None:
        # record streaming preference (unset/"auto" streams when the caller
        # passes on_stream to generate; an explicit True/False overrides)
        self.streaming: bool | None = normalize_stream_arg(streaming, "streaming")
        # extract azure service prefix from model name (other providers
        # that subclass from us like together expect to have the qualifier
        # in the model name e.g. google/gemma-2b-it)
        parts = model_name.split("/")
        if parts[0] in ("azure", "bedrock") and len(parts) > 1:
            self.service: str | None = parts[0]
        else:
            self.service = None

        # extract prompt_cache_key model arg if provided
        self.prompt_cache_key: str | NotGiven = model_args.pop(
            "prompt_cache_key", NOT_GIVEN
        )

        # extract prompt_cache_retention model arg if provided
        self.prompt_cache_retention: str | NotGiven = model_args.pop(
            "prompt_cache_retention", NOT_GIVEN
        )

        # extract safety_identifier model arg if provided, falling back to
        # the OPENAI_SAFETY_IDENTIFIER environment variable
        self.safety_identifier: str | NotGiven = model_args.pop(
            "safety_identifier", NOT_GIVEN
        )
        if self.safety_identifier is NOT_GIVEN:
            env_safety_identifier = os.environ.get(OPENAI_SAFETY_IDENTIFIER, None)
            if env_safety_identifier:
                self.safety_identifier = env_safety_identifier

        # explicit prompt caching is only verified against the direct OpenAI
        # endpoint by default (see `generate()`), so a configured base URL
        # turns it off. This opt-in lets callers keep it for endpoints known
        # to forward `prompt_cache_options` and per-part cache breakpoints
        # (e.g. a proxy in front of api.openai.com). Azure and Bedrock remain
        # excluded regardless of this flag.
        explicit_prompt_cache = model_args.pop("explicit_prompt_cache", False)
        if not isinstance(explicit_prompt_cache, bool):
            raise ValueError("explicit_prompt_cache must be a bool")
        self.explicit_prompt_cache: bool = explicit_prompt_cache

        # OpenAI recommends preserving `phase` on replayed Responses API
        # assistant messages:
        # https://developers.openai.com/api/docs/guides/reasoning#phase-parameter
        #
        # Inspect already preserves API-returned phase metadata by default.
        # This model arg only opts in to synthesizing phase for assistant
        # messages that were constructed without one.
        responses_phase = model_args.pop("responses_phase", False)
        if not isinstance(responses_phase, bool):
            raise ValueError("responses_phase must be a bool")
        self.responses_phase: bool = responses_phase

        # an Azure AD credential passed as a model arg is the only one used (see
        # `_apply_api_key_overrides()`, which the super constructor calls)
        self.token_provider: Callable[[], str | Awaitable[str]] | None = None
        if self.is_azure() and "azure_ad_token_provider" in model_args:
            token_provider = model_args.pop("azure_ad_token_provider")
            if token_provider is None:
                token_provider = _unavailable_token_provider
            elif not callable(token_provider):
                raise PrerequisiteError(
                    "azure_ad_token_provider must be a function that returns a token."
                )
            self.token_provider = token_provider
        self._azure_ad_auth = self.is_azure() and (
            self.token_provider is not None
            or model_args.get("azure_ad_token") is not None
        )

        # call super
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            api_key_vars=[
                OPENAI_API_KEY,
                AZURE_OPENAI_API_KEY,
                AZUREAI_OPENAI_API_KEY,
                BEDROCK_OPENAI_API_KEY,
                AWS_BEARER_TOKEN_BEDROCK,
            ],
            config=config,
        )

        # check for Azure model/URL mismatch
        if self.is_azure():
            check_azure_deployment_mismatch(
                self.service_model_name(),
                base_url,
                AZURE_OPENAI_BASE_URL_VARS,
                "AZUREAI_OPENAI",
            )

        # set background bit (automatically use background for deep research)
        if background is None and (self.is_deep_research() or self.is_gpt_5_pro()):
            background = True
        self.background = background

        # is this a model we use responses api by default for?
        responses_preferred = (
            self.is_o_series() or self.is_codex() or self.is_gpt_5()
        ) and config.num_choices is None

        # resolve whether we are forcing the responses api
        self.responses_api = (
            background
            or has_image_output(config.modalities)
            or (responses_api if responses_api is not None else responses_preferred)
        )

        # resolve whether we are using the responses store
        self.responses_store = responses_store

        # set service tier if specified
        self.service_tier = service_tier

        # bump up default client timeout to 15 minutes for service_tier=="flex"
        resolved_timeout = openai_client_timeout(
            client_timeout or None, model_args.pop("timeout", None)
        )
        self.client_timeout = (
            resolved_timeout
            if resolved_timeout is not None
            else (900.0 if self.service_tier == "flex" else None)
        )

        # resolve the AWS region for Bedrock (also pop the aws_region model arg
        # so it isn't double-passed to AsyncBedrockOpenAI via **model_args)
        self.aws_region: str | None = None
        if self.is_bedrock():
            self.aws_region = resolve_bedrock_region(model_args.pop("aws_region", None))

        # resolve api_key, managed identity (Azure), or AWS credentials (Bedrock)
        if not self.api_key and not self._azure_ad_auth:
            if self.is_azure():
                self.api_key = resolve_api_key(
                    [AZUREAI_OPENAI_API_KEY, AZURE_OPENAI_API_KEY]
                )
                if not self.api_key:
                    # try managed identity (Microsoft Entra ID)
                    self.token_provider = resolve_azure_token_provider("OpenAI")
            elif self.is_bedrock():
                self.api_key = resolve_api_key(
                    [BEDROCK_OPENAI_API_KEY, AWS_BEARER_TOKEN_BEDROCK]
                )
                if not self.api_key:
                    # generate short-lived bearer tokens from AWS credentials
                    self.token_provider = resolve_bedrock_token_provider(
                        self.aws_region
                    )
            else:
                self.api_key = os.environ.get(OPENAI_API_KEY, None)

            if not self.api_key and not self.token_provider:
                raise environment_prerequisite_error(
                    "OpenAI",
                    [
                        OPENAI_API_KEY,
                        AZUREAI_OPENAI_API_KEY,
                        "managed identity (Entra ID)",
                    ],
                )

        # extract http_client and api_version before storing model_args
        self.http_client = model_args.pop("http_client", None) or (
            DefaultAsyncHttpxClient(
                **default_client_kwargs(
                    timeout=openai_http_timeout(self.client_timeout)
                )
            )
        )
        if self.is_azure():
            # resolve version
            if model_args.get("api_version") is not None:
                self.api_version = model_args.pop("api_version")
            else:
                self.api_version = os.environ.get(
                    "AZUREAI_OPENAI_API_VERSION",
                    os.environ.get("OPENAI_API_VERSION", "2025-03-01-preview"),
                )

        # set initial reasoning_summaries bit (requires organizational verifification
        # so we will probe for it on-demand if a request w/ reasoning summaries comes in)
        self._reasoning_summaries: bool | None = None
        self._reasoning_summaries_lock = anyio.Lock()

        # store remaining model_args after extraction
        self.model_args = model_args
        self.initialize()

    def _create_client(self) -> AsyncAzureOpenAI | AsyncBedrockOpenAI | AsyncOpenAI:
        # azure client
        if self.is_azure():
            # resolve base_url (required for Azure)
            base_url = require_azure_base_url(
                self.base_url, AZURE_OPENAI_BASE_URL_VARS, "OpenAI"
            )

            # the client rejects more than one of api_key, azure_ad_token (in
            # model_args) and azure_ad_token_provider
            return AsyncAzureOpenAI(
                api_key=self.api_key,
                azure_ad_token_provider=self.token_provider,
                api_version=self.api_version,
                azure_endpoint=base_url,
                http_client=self.http_client,
                timeout=self.client_timeout
                if self.client_timeout is not None
                else NOT_GIVEN,
                **self.model_args,
            )
        elif self.is_bedrock():
            # exactly one of api_key / bedrock_token_provider is set; pass
            # api_key as None (not "") when using the token provider so we
            # don't trip the SDK's mutually-exclusive credentials check
            return AsyncBedrockOpenAI(
                api_key=self.api_key or None,
                bedrock_token_provider=self.token_provider,
                aws_region=self.aws_region,
                base_url=resolve_bedrock_base_url(
                    self.base_url,
                    BEDROCK_OPENAI_BASE_URL_VARS,
                    self.aws_region or "",
                    self.bedrock_mantle_path(),
                ),
                http_client=self.http_client,
                timeout=self.client_timeout
                if self.client_timeout is not None
                else NOT_GIVEN,
                **self.model_args,
            )
        else:
            return AsyncOpenAI(
                api_key=self.api_key,
                base_url=model_base_url(self.base_url, "OPENAI_BASE_URL"),
                http_client=self.http_client,
                timeout=self.client_timeout
                if self.client_timeout is not None
                else NOT_GIVEN,
                **self.model_args,
            )

    @override
    def _apply_api_key_overrides(self) -> None:
        # a key from a hook would conflict with the caller's Azure AD credential
        if not self._azure_ad_auth:
            super()._apply_api_key_overrides()

    def initialize(self) -> None:
        super().initialize()

        if self.http_client.is_closed:
            self.http_client = DefaultAsyncHttpxClient(
                **default_client_kwargs(
                    timeout=openai_http_timeout(self.client_timeout)
                )
            )

        self.client = self._create_client()

        # TODO: Although we could enhance OpenAIBatcher to support requests with
        # homogenous endpoints (e.g. some going to completions and some going to
        # responses), the code would have to be more complex to retain type safety.
        # We'd have to track the endpoint and ResultCls for each request and also
        # cast? the result when resolving the generate promise. For now, we'll
        # side step that complexity and just use two different batchers.
        self._completions_batcher: OpenAIBatcher[ChatCompletion] | None = None
        self._responses_batcher: OpenAIBatcher[Response] | None = None
        self._http_hooks = HttpxHooks(self.client._client, api=self)

    @override
    async def refresh_credentials(self) -> None:
        # In-flight requests and SDK retries share this client; closing it
        # during credential refresh would also fail other samples. Token
        # providers run per request and need no update.
        super().initialize()
        if self.api_key:
            self.client.api_key = self.api_key

    @override
    async def count_text_tokens(self, text: str) -> int:
        import tiktoken

        try:
            enc = tiktoken.encoding_for_model(self.model_family())
        except KeyError:
            enc = tiktoken.get_encoding("o200k_base")  # fallback

        tokens = enc.encode(text, disallowed_special=())
        return len(tokens)

    @override
    async def count_tokens(
        self,
        input: str | list[ChatMessage],
        config: GenerateConfig | None = None,
    ) -> int:
        """Count tokens using native API for messages, tiktoken for text.

        For messages, uses OpenAI's input_tokens endpoint which can accurately
        count encrypted reasoning blocks. If the native endpoint is unavailable,
        falls back to tiktoken plus a byte-based estimate for encrypted
        reasoning blocks. All other failures propagate unchanged.
        """
        if isinstance(input, str):
            return await self.count_text_tokens(input)

        # Use native counting for responses API (required for accurate counting)
        if self.responses_api:
            try:
                return await self._count_tokens_native(input)
            except APIStatusError as ex:
                # 404 means the endpoint has no route. 405 can mean the real
                # GET /responses/{response_id} route matched "input_tokens"
                # when the POST /responses/input_tokens route is unavailable.
                if ex.status_code not in (404, 405):
                    raise
                # Endpoint unavailable (e.g. Azure); fall back to tiktoken plus
                # an estimate for replayed encrypted reasoning blocks.
                from .._tokens import count_tokens

                fallback_input, reasoning_tokens = _prepare_responses_fallback_input(
                    input,
                    include_earlier_turns=self._replays_earlier_reasoning(),
                )
                return (
                    await count_tokens(
                        fallback_input, self.count_text_tokens, self.count_media_tokens
                    )
                    + reasoning_tokens
                )

        # For non-responses API, use tiktoken-based counting
        from .._tokens import count_tokens

        return await count_tokens(
            input, self.count_text_tokens, self.count_media_tokens
        )

    async def _count_tokens_native(
        self,
        messages: list[ChatMessage],
    ) -> int:
        """Count tokens using OpenAI's input_tokens endpoint.

        This endpoint can accurately count encrypted reasoning blocks
        that cannot be counted using tiktoken. Uses padding to handle
        orphaned tool calls/outputs for per-message counting.
        """
        # Convert messages to OpenAI input format
        input_items = await openai_responses_inputs(
            messages, self, synthesize_phase=self.responses_phase
        )

        # Apply padding to handle orphaned tool calls for per-message counting
        padded_items = pad_tool_messages_for_token_counting(input_items)

        response = await self.client.responses.input_tokens.count(
            model=self.api_model_name(),
            # openai>=3.67 types `input` as a narrower item union that does
            # not exist in earlier versions.
            input=cast(Any, padded_items),
        )

        return response.input_tokens

    def is_azure(self) -> bool:
        return self.service == "azure"

    def is_bedrock(self) -> bool:
        return self.service == "bedrock"

    def bedrock_mantle_path(self) -> str:
        """Mantle API path for this model.

        Frontier OpenAI models (gpt-5 and later, codex) are served on the `/openai/v1`
        path; open-weight models (e.g. gpt-oss) and others use `/v1`.
        """
        return "openai/v1" if (self.is_gpt_5() or self.is_codex()) else "v1"

    def has_reasoning_options(self) -> bool:
        return (
            self.is_o_series()
            or (self.is_gpt_5() and not self.is_gpt_5_chat())
            or self.is_codex()
        )

    def reasoning_only_fallback(self) -> bool:
        return False

    def replays_reasoning_text(self) -> bool:
        return False

    def omits_empty_tool_call_text(self) -> bool:
        return False

    def is_o_series(self) -> bool:
        return is_o_series_model(self.model_family())

    def is_deep_research(self) -> bool:
        return "deep-research" in self.model_family()

    def is_latest(self) -> bool:
        # predeployment/codename models are treated as the current frontier;
        # restricted to the direct OpenAI service (azure uses customer
        # deployment names and bedrock has a fixed catalog).
        if self.is_azure() or self.is_bedrock():
            return False
        return is_latest_model(self.model_family())

    def is_gpt_5(self) -> bool:
        # "gpt-5 or greater" — includes predeployment/codename frontier models
        return is_gpt_5_model(self.model_family()) or self.is_latest()

    def is_gpt_5_plus(self) -> bool:
        return is_gpt_5_plus_model(self.model_family()) or self.is_latest()

    def _replays_earlier_reasoning(self) -> bool:
        """Whether this model keeps encrypted reasoning across user turns."""
        if self.is_latest():
            return True
        version = openai_gpt_version(self.model_family())
        return version is not None and version >= (5, 6)

    def always_reasons(self) -> bool:
        return always_reasons_model(self.model_family())

    def is_gpt_5_pro(self) -> bool:
        name = self.model_family()
        return self.is_gpt_5() and "-pro" in name

    def top_reasoning_effort(self) -> TopEffort:
        if self.is_latest():
            return "max"
        top = top_reasoning_effort_model(self.model_family())
        # an Azure deployment name need not say which model it serves, so
        # nothing is lowered below `xhigh` there
        return "xhigh" if top == "high" and self.is_azure() else top

    def accepted_reasoning_effort(
        self, effort: ReasoningEffort
    ) -> ReasoningEffort | None:
        # an Azure deployment name need not say which model it serves
        if self.is_azure():
            return effort
        return accepted_reasoning_effort_model(effort, self.model_family())

    def reasons_by_default(self) -> bool:
        # strict version check, no codename fold-in: whether a codename reasons
        # by default is unknown, and is_latest() also matches computer-use-preview
        return (
            reasons_by_default_model(self.model_family()) and not self.is_gpt_5_chat()
        )

    def is_gpt_5_chat(self) -> bool:
        name = self.model_family()
        return self.is_gpt_5() and "-chat" in name

    def is_o1(self) -> bool:
        name = self.model_family()
        return "o1" in name

    def is_o3_mini(self) -> bool:
        name = self.model_family()
        return "o3-mini" in name

    def is_codex(self) -> bool:
        name = self.model_family()
        return "codex" in name

    def is_gpt(self) -> bool:
        name = self.model_family()
        return "gpt" in name

    @override
    async def aclose(self) -> None:
        await self.client.close()

    @override
    def supports_remote_mcp(self) -> bool:
        # the OpenAI-on-Bedrock endpoint does not support remote MCP servers
        return not self.is_bedrock()

    @override
    def tool_result_images(self) -> bool:
        if self.responses_api:
            return True
        else:
            return False

    @override
    def disable_computer_screenshot_truncation(self) -> bool:
        # Because ComputerCallOutput has a required output field of type
        # ResponseComputerToolCallOutputScreenshot, we must have an image in
        # order to provide a valid tool call response. Therefore, we cannot
        # support image truncation.
        return True

    def uses_responses_api(self, tools: list[ToolInfo], config: GenerateConfig) -> bool:
        """Whether `generate()` sends a request with these tools to the Responses API.

        Image output and native tools need the Responses API even when
        `responses_api` is off.
        """
        return (
            self.responses_api
            or has_image_output(config.modalities)
            or is_native_tool_configured(
                tools, self.model_family(), config, is_latest=self.is_latest()
            )
        )

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        use_responses = self.uses_responses_api(tools, config)
        self._resolve_batcher(config, use_responses)

        # if reasoning summaries are unset then try to auto-detect
        if config.reasoning_summary is None:
            if not await self.reasoning_summaries():
                config = config.model_copy(update={"reasoning_summary": "none"})

        streaming = self._resolve_streaming(use_responses)

        # explicit prompt caching is only verified against the unconfigured,
        # direct OpenAI endpoint; Azure, Bedrock, and any custom base URL
        # (explicit base_url, OPENAI_BASE_URL, or INSPECT_EVAL_MODEL_BASE_URL)
        # are unverified — a resolved base_url means the request is going
        # somewhere other than api.openai.com. The `explicit_prompt_cache`
        # model arg opts back in when that endpoint is known to forward the
        # explicit fields; Azure and Bedrock can never opt in.
        supports_explicit_prompt_cache = (
            not self.is_azure()
            and not self.is_bedrock()
            and (
                self.explicit_prompt_cache
                or model_base_url(self.base_url, "OPENAI_BASE_URL") is None
            )
        )

        async def generate_once(
            streaming: bool,
        ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
            return await (
                generate_responses(
                    client=self.client,
                    http_hooks=self._http_hooks,
                    model_name=self.api_model_name(),
                    model_family=self.model_family(),
                    input=input,
                    tools=tools,
                    tool_choice=tool_choice,
                    config=config,
                    background=self.background,
                    service_tier=self.service_tier,
                    prompt_cache_key=self.prompt_cache_key,
                    prompt_cache_retention=self.prompt_cache_retention,
                    safety_identifier=self.safety_identifier,
                    responses_store=self.responses_store,
                    synthesize_phase=self.responses_phase,
                    model_info=self,
                    batcher=self._responses_batcher,
                    streaming=streaming,
                    supports_explicit_prompt_cache=supports_explicit_prompt_cache,
                    extra_body=responses_config_extra_body(config),
                )
                if use_responses
                else generate_completions(
                    client=self.client,
                    http_hooks=self._http_hooks,
                    model_name=self.api_model_name(),
                    input=input,
                    tools=tools,
                    tool_choice=tool_choice,
                    config=config,
                    prompt_cache_key=self.prompt_cache_key,
                    prompt_cache_retention=self.prompt_cache_retention,
                    safety_identifier=self.safety_identifier,
                    openai_api=self,
                    batcher=self._completions_batcher,
                    streaming=streaming,
                    supports_explicit_prompt_cache=supports_explicit_prompt_cache,
                )
            )

        response = await generate_once(streaming)

        # a display-only on_stream request must not degrade results: some
        # models/deployments reject streaming outright (e.g. reasoning models
        # on unverified organizations 400 with param="stream"), so when
        # streaming was enabled by on_stream alone, retry non-streamed rather
        # than failing a generate that succeeds without streaming (an
        # explicit streaming=true opt-in still fails loudly)
        if (
            streaming
            and not isinstance(self.streaming, bool)
            and _is_stream_rejected_error(response)
        ):
            warn_once(
                logger,
                f"{self.model_name}: server rejected the streaming request; "
                "retrying without streaming (on_stream events will not be "
                "delivered)",
            )
            response = await generate_once(False)

        return response

    def _resolve_streaming(self, use_responses: bool) -> bool:
        """Whether to stream this generate call.

        An explicit `streaming` model arg wins; "auto" streams when the
        caller passed `on_stream` to `Model.generate()` — except for Azure
        chat completions: Azure annotates every streamed choice chunk with
        `content_filter_results`, but the SDK stream accumulator keeps
        choice-level extras only from the chunk that first creates a choice
        snapshot, so an accumulated completion would report stale (or lose)
        content-filter stop details. A display-only stream request must not
        degrade results, so auto mode declines to stream there (explicit
        `streaming=true` still streams; the responses path returns the
        terminal event's complete Response and is unaffected).
        """
        if isinstance(self.streaming, bool):
            return self.streaming
        if self.is_azure() and not use_responses:
            return False
        return model_stream_requested()

    def service_model_name(self) -> str:
        """Model name without any service prefix."""
        return self.model_name.replace(f"{self.service}/", "", 1)

    def api_model_name(self) -> str:
        """Model id to send to the API.

        Bedrock requires an `openai.` prefix on the model id (e.g.
        `openai.gpt-5.5`); we add it here so model-family detection and the
        model-info canonical name can keep operating on the plain name.
        """
        name = self.service_model_name()
        if self.is_bedrock() and not name.startswith("openai."):
            return f"openai.{name}"
        return name

    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup."""
        return f"openai/{self.service_model_name()}"

    @override
    def served_model_usage(self, output: ModelOutput) -> list[ServedModelUsage] | None:
        # an Azure model name is a deployment name, which need not name the
        # model the deployment serves
        if (
            self.is_azure()
            and output.usage is not None
            and output.model
            and output.model != self.service_model_name()
        ):
            return [ServedModelUsage(f"openai/{output.model}", output.usage)]
        return None

    @override
    def input_tokens_name(self) -> str:
        """Model name used for looking up model input tokens (context window)."""
        # codename/predeployment models alias to the current frontier so the
        # context window / token accounting match (bump when a newer frontier
        # ships). The Anthropic provider does the same for an unlisted release.
        if self.is_latest():
            return FRONTIER_MODELS["openai"]
        return super().input_tokens_name()

    @override
    def should_retry(self, ex: BaseException) -> bool | RetryDecision:
        if isinstance(ex, RateLimitError):
            # quota-exceeded is a permanent monthly-quota error, not a transient
            # rate limit — do not retry.
            if "You exceeded your current quota" in ex.message:
                warn_once(logger, f"OpenAI quota exceeded, not retrying: {ex.message}")
                return RetryDecision.no()
        decision = openai_classify_retry(ex)
        return decision if decision is not None else RetryDecision.no()

    @override
    def is_auth_failure(self, ex: Exception) -> bool:
        if isinstance(ex, APIStatusError):
            return ex.status_code == 401
        return False

    @override
    def _client_endpoint(self) -> str | None:
        return str(self.client.base_url)

    @override
    def connection_key(self) -> str:
        """Scope adaptive concurrency per (key, model).

        A pool shared across models lets the faster model's signals push the
        adaptive limit past the slower model's actual ceiling (cram-down).
        Per-model scoping avoids that, at the cost of slight over-fragmentation
        when models actually share an upstream rate-limit budget.
        """
        return f"{self.initial_api_key}:{self.model_name}"

    async def reasoning_summaries(self) -> bool:
        # validate that reasoning summaries are supported for this account
        # (needs to be a 'verified organization'). we do this by making a
        # simple request with reasoning summaries and if it succeeds we
        # set the reasoning_summaries bit (we do this once for the lifetime
        # of the model provider instance). use the lock to guard against
        # multiple samples doing this concurrently at startup.
        #
        # fast path: once cached, return without touching the lock. this
        # method is awaited on every generate() call (when
        # config.reasoning_summary is None), so under high concurrency the
        # uncontested-but-serialised lock acquire becomes a measurable
        # bottleneck. the read is a sync attribute lookup of a bool so it is
        # safe outside the lock.
        if self._reasoning_summaries is not None:
            return self._reasoning_summaries
        async with self._reasoning_summaries_lock:
            if self._reasoning_summaries is None:
                if self.responses_api and self.has_reasoning_options():
                    try:
                        await self.client.responses.create(
                            model=self.api_model_name(),
                            input="Please say 'hello, world'",
                            reasoning={"effort": "low", "summary": "auto"},
                        )
                        self._reasoning_summaries = True
                    except Exception as ex:
                        # A transient failure (timeout, dropped connection,
                        # rate limit, 5xx) tells us nothing about whether
                        # summaries are supported. Don't cache it, otherwise a
                        # blip at startup would disable summaries for the rest
                        # of the run; leave the bit unset so a later sample
                        # re-probes. A deterministic rejection (e.g. the account
                        # isn't a verified organization) does mean they aren't
                        # available, so cache that.
                        if openai_should_retry(ex):
                            return False
                        self._reasoning_summaries = False
                else:
                    self._reasoning_summaries = False

            return self._reasoning_summaries

    def _resolve_batcher(self, config: GenerateConfig, for_responses_api: bool) -> None:
        def _resolve_retry_config() -> ModelRetryConfig:
            return batch_admin_retry_config(
                self.model_name,
                config,
                self.should_retry,
                qualified_model_name=self.qualified_model_name,
            )

        # TODO: Bogus that we have to do this on each call. Ideally, it would be
        # done only once and ideally by non-provider specific code.
        batch_config = normalized_batch_config(config.batch)
        if batch_config:
            # Select the appropriate batcher based on API type
            if for_responses_api:
                if not self._responses_batcher:
                    self._responses_batcher = OpenAIBatcher(
                        self.client,
                        batch_config,
                        _resolve_retry_config(),
                        Response,
                        endpoint="/v1/responses",
                    )
            else:
                if not self._completions_batcher:
                    self._completions_batcher = OpenAIBatcher(
                        self.client,
                        batch_config,
                        _resolve_retry_config(),
                        ChatCompletion,
                        endpoint="/v1/chat/completions",
                    )

    @override
    def _native_compaction_available(self) -> bool:
        # compact() refuses a model off the Responses API before any request
        return self.responses_api

    @override
    async def compact(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        config: GenerateConfig,
        instructions: str | None = None,
    ) -> tuple[list[ChatMessage], ModelUsage | None]:
        """Compact messages using client.responses.compact().

        input: Chat message input (if a `str` is passed it is converted to a `ChatUserMessage`).
            tools: Tools available for the model to call.
            config: Model configuration.

        Returns:
            A tuple of (compacted messages, usage info).

        Raises:
            NotImplementedError: If the model is not using the Responses API or
                the native compaction endpoint is unavailable.
            CompactionResponseUnusable: If the response has no compaction item
                (a `ValueError`).
        """
        if not self.responses_api:
            raise NotImplementedError(
                f"Native compaction requires the Responses API for {self.service_model_name()}"
            )

        # Convert messages to OpenAI format
        input_params = await openai_responses_inputs(
            input, self, synthesize_phase=self.responses_phase
        )

        # Call compact endpoint (note: compact() doesn't accept reasoning params)
        with self._http_hooks.request() as request_id:
            request: dict[str, Any] = dict(
                model=self.api_model_name(),
                input=input_params,
                extra_headers={HttpxHooks.REQUEST_ID_HEADER: request_id},
            )
            if instructions is not None:
                request["instructions"] = instructions
            model_call = set_active_model_event_call(request, openai_media_filter)
            try:
                response = await self.client.responses.compact(**request)
            except APIStatusError as ex:
                model_call.set_error(
                    as_error_response(ex.body),
                    self._http_hooks.end_request(request_id),
                )
                # 404 means the endpoint has no route. 405 can mean the real
                # GET /responses/{response_id} route matched "compact" when the
                # POST /responses/compact route is unavailable.
                if ex.status_code not in (404, 405):
                    raise
                raise NotImplementedError(
                    f"Native compaction endpoint not available for {self.service_model_name()}"
                ) from None
            model_call.set_response(
                response.model_dump(warnings=False),
                self._http_hooks.end_request(request_id),
            )

        usage = model_usage_from_compact_response(response)
        if not any(
            isinstance(item, ResponseCompactionItem) for item in response.output
        ):
            raise CompactionResponseUnusable(
                "No ResponseCompactionItem found in CompactedResponse output", usage
            )

        # Extract compaction item and create ChatMessage with ContentData
        compacted_messages = chat_messages_from_compact_response(
            response, model=self.service_model_name()
        )

        return compacted_messages, usage
