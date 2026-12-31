from contextvars import ContextVar
from copy import deepcopy
from typing import Annotated, Any, Literal, Union

from pydantic import (
    BaseModel,
    Field,
    ValidationInfo,
    WrapSerializer,
    field_validator,
    model_validator,
)
from typing_extensions import TypedDict

from inspect_ai._util.constants import DEFAULT_BATCH_SIZE, DESERIALIZING
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.redact import redact_credentials, redact_url
from inspect_ai.model._cache import CachePolicy
from inspect_ai.util._concurrency import AdaptiveConcurrency
from inspect_ai.util._json import JSONSchema


class ResponseSchema(BaseModel):
    """Schema for model response when using Structured Output."""

    name: str
    """The name of the response schema. Must be a-z, A-Z, 0-9, or contain underscores and dashes, with a maximum length of 64."""

    json_schema: JSONSchema
    """The schema for the response format, described as a JSON Schema object."""

    description: str | None = Field(default=None)
    """A description of what the response format is for, used by the model to determine how to respond in the format."""

    strict: bool | None = Field(default=None)
    """Whether to enable strict schema adherence when generating the output. If set to true, the model will always follow the exact schema defined in the schema field.
    OpenAI and Mistral only."""


class BatchConfig(BaseModel):
    """Batch processing configuration."""

    size: int | None = Field(default=None)
    """Target minimum number of requests to include in each batch. If not specified, uses default of 100. Batches may be smaller if the timeout is reached or if requests don’t fit within size limits."""

    max_size: int | None = Field(default=None)
    """Maximum number of requests to include in each batch. If not specified, falls back to the provider-specific maximum batch size."""

    send_delay: float | None = Field(default=None)
    """Maximum time (in seconds) to wait before sending a partially filled batch. If not specified, uses a default of 15 seconds. This prevents indefinite waiting when request volume is low.
    """

    tick: float | None = Field(default=None)
    """Time interval (in seconds) between checking for new batch requests and batch completion status. If not specified, uses a default of 15 seconds.

    When expecting a very large number of concurrent batches, consider increasing this value to reduce overhead from continuous polling since an http request must be made for each batch on each tick.
    """

    max_batches: int | None = Field(default=None)
    """Maximum number of batches to have in flight at once for a provider (defaults to 100)."""

    max_consecutive_check_failures: int | None = Field(default=None)
    """Maximum number of consecutive check failures before failing a batch (defaults to 1000)."""


class ImageOutput(BaseModel):
    """Image output configuration.

    Use the `options` field to pass provider-specific options directly
    to the underlying API (e.g. OpenAI image_generation tool parameters).
    """

    options: dict[Literal["openai"], dict[str, Any]] | None = Field(default=None)
    """Provider-specific image output options, keyed by provider name."""


OutputModality = Union[Literal["image"], ImageOutput]
"""Output modality type. Either a literal string or an ImageOutput configuration."""


class GenerateConfigArgs(TypedDict, total=False):
    """Type for kwargs that selectively override GenerateConfig."""

    max_retries: int | None
    """Maximum number of times to retry request, so e.g. 1 allows two attempts total (defaults to unlimited)."""

    max_transient_retries: int | None
    """Maximum retries per request for transient failures, excluding rate limits. The overall `max_retries` limit still applies."""

    timeout: int | None
    """Request timeout (in seconds)."""

    attempt_timeout: int | None
    """Timeout (in seconds) for any given attempt (if exceeded, will abandon attempt and retry according to max_retries and max_transient_retries)."""

    stream_idle_timeout: int | None
    """Timeout (in seconds) on silence within a streaming response — if a streaming attempt delivers no chunk for this long, the attempt is abandoned and retried according to max_retries and max_transient_retries. Setting it requests streaming (like on_stream); it has no effect on calls that do not stream."""

    max_connections: int | None
    """Maximum number of concurrent connections to Model API (default is model specific)."""

    adaptive_connections: bool | int | AdaptiveConcurrency | None
    """Adaptive concurrency for model API connections. Defaults to enabled (`None` and `True` both resolve to `AdaptiveConcurrency()` defaults: min=10, start=20, max=100). Pass `False` to opt out (uses static concurrency). Pass an integer `N` as shorthand for `AdaptiveConcurrency(max=N)`. Pass an `AdaptiveConcurrency` to fully customize bounds and tuning (cooldown_seconds, decrease_factor, scale_up_percent). An explicit `max_connections` or `batch=True` takes precedence and uses static concurrency."""

    system_message: str | None
    """Override the default system message."""

    max_tokens: int | None
    """The maximum number of tokens that can be generated in the completion (default is model specific)."""

    top_p: float | None
    """An alternative to sampling with temperature, called nucleus sampling, where the model considers the results of the tokens with top_p probability mass."""

    temperature: float | None
    """What sampling temperature to use, between 0 and 2. Higher values like 0.8 will make the output more random, while lower values like 0.2 will make it more focused and deterministic."""

    stop_seqs: list[str] | None
    """Sequences where the API will stop generating further tokens. The returned text will not contain the stop sequence."""

    best_of: int | None
    """Generates best_of completions server-side and returns the 'best' (the one with the highest log probability per token). vLLM only."""

    frequency_penalty: float | None
    """Number between -2.0 and 2.0. Positive values penalize new tokens based on their existing frequency in the text so far, decreasing the model's likelihood to repeat the same line verbatim. OpenAI, Google, Grok, Groq, and vLLM only."""

    presence_penalty: float | None
    """Number between -2.0 and 2.0. Positive values penalize new tokens based on whether they appear in the text so far, increasing the model's likelihood to talk about new topics. OpenAI, Google, Grok, Groq, and vLLM only."""

    logit_bias: dict[int, float] | None
    """Map token Ids to an associated bias value from -100 to 100 (e.g. "42=10,43=-10"). OpenAI and Grok only."""

    seed: int | None
    """Random seed. OpenAI, Google, Mistral, Groq, HuggingFace, and vLLM only."""

    top_k: int | None
    """Randomly sample the next word from the top_k most likely next words. Google, HuggingFace, vLLM, and SGLang only."""

    num_choices: int | None
    """How many chat completion choices to generate for each input message. OpenAI, Grok, Google, and TogetherAI only."""

    logprobs: bool | None
    """Return log probabilities of the output tokens. OpenAI, Google, Grok, TogetherAI, Huggingface, llama-cpp-python, and vLLM only."""

    top_logprobs: int | None
    """Number of most likely tokens (0-20) to return at each token position, each with an associated log probability. OpenAI, Google, Grok, and Huggingface only."""

    prompt_logprobs: int | None
    """Number of log probabilities to return per prompt token (1-20). When greater than 1, top-N alternative tokens are also returned. vLLM only."""

    parallel_tool_calls: bool | None
    """Whether to enable parallel function calling during tool use (defaults to True). OpenAI and Groq only."""

    internal_tools: bool | None
    """Whether to automatically map tools to model internal implementations (e.g. 'computer' for anthropic)."""

    max_tool_output: int | None
    """Maximum tool output (in bytes). Defaults to 16 * 1024."""

    cache_prompt: Literal["auto"] | bool | None
    """Whether to cache the prompt prefix. Enabled by default. Set to False to disable: on Anthropic and Bedrock Converse (Claude and Nova) this turns off the provider's own automatic caching; on OpenAI it only turns off explicit `cache_breakpoint` marks — the model's own implicit caching still applies regardless. Use `ContentText(cache_breakpoint=True)` to mark an explicit cache boundary (e.g. a fixed rubric ahead of a varying item) instead of relying on automatic caching; Anthropic and OpenAI `gpt-5.6`+ only."""

    fallback_models: list[str] | None
    """Fallback models tried in order when the model's safety classifiers refuse the request. Anthropic Claude API only (not supported on Bedrock/Vertex/Azure or with batch mode)."""

    fail_on_refusal: bool | None
    """Raise a `ModelRefusalError` (failing the sample) when the model returns `stop_reason="content_filter"`. Defaults to False."""

    verbosity: Literal["low", "medium", "high"] | None
    """Constrains the verbosity of the model's response. Lower values will result in more concise responses, while higher values will result in more verbose responses. GPT 5.x models only (defaults to "medium" for OpenAI models)."""

    effort: Literal["low", "medium", "high", "xhigh", "max"] | None
    """Control how many tokens are used for a response, trading off between response thoroughness and token efficiency. Anthropic Claude Opus 4.5+ only (`max` only supported on 4.6 and 4.7, `xhigh` supported only on 4.7)."""

    reasoning_effort: (
        Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None
    )
    """Constrains effort on reasoning. Defaults vary by provider and model and not all models support all values (please consult provider documentation for details)."""

    reasoning_mode: Literal["standard", "pro"] | None
    """Reasoning mode. "pro" performs more model work for greater reliability on difficult tasks, at higher latency and token usage. OpenAI GPT-5.6+ models only ("standard" is the default)."""

    reasoning_tokens: int | None
    """Maximum number of tokens to use for reasoning. Anthropic Claude models only."""

    reasoning_summary: Literal["none", "concise", "detailed", "auto"] | None
    """Provide summary of reasoning steps (OpenAI reasoning models only). Use 'auto' to access the most detailed summarizer available for the current model (defaults to 'auto' if your organization is verified by OpenAI)."""

    reasoning_history: Literal["none", "all", "last", "auto"] | None
    """Include reasoning in chat message history sent to generate."""

    response_schema: ResponseSchema | None
    """Request a response format as JSONSchema (output should still be validated). OpenAI, Google, and Mistral only."""

    extra_headers: dict[str, str] | None
    """Extra headers to be sent with requests. Not supported for AzureAI, Bedrock, and Grok."""

    extra_body: dict[str, Any] | None
    """Extra body to be sent with requests. Supported by Google, OpenAI, vLLM, SGLang, and compatible servers."""

    modalities: list[OutputModality] | None
    """Additional output modalities to enable beyond text (e.g. ["image"]). OpenAI and Google only."""

    cache: bool | CachePolicy | None
    """Policy for caching of model generations."""

    batch: bool | int | BatchConfig | None
    """Use batching API when available. True to enable batching with default configuration, False to disable batching, a number to enable batching of the specified batch size, or a BatchConfig object specifying the batching configuration."""


class GenerateConfig(BaseModel):
    """Model generation options."""

    max_retries: int | None = Field(default=None)
    """Maximum number of times to retry request, so e.g. 1 allows two attempts total (defaults to unlimited)."""

    max_transient_retries: int | None = Field(default=None)
    """Maximum retries per request for transient failures, excluding rate limits. The overall `max_retries` limit still applies."""

    timeout: int | None = Field(default=None)
    """Timeout (in seconds) for an entire request (including retries)."""

    attempt_timeout: int | None = Field(default=None)
    """Timeout (in seconds) for any given attempt (if exceeded, will abandon attempt and retry according to max_retries and max_transient_retries)."""

    stream_idle_timeout: int | None = Field(default=None)
    """Timeout (in seconds) on silence within a streaming response — if a streaming attempt delivers no chunk for this long, the attempt is abandoned and retried according to max_retries and max_transient_retries. Setting it requests streaming (like on_stream); it has no effect on calls that do not stream."""

    max_connections: int | None = Field(default=None)
    """Maximum number of concurrent connections to Model API (default is model specific)."""

    adaptive_connections: bool | int | AdaptiveConcurrency | None = Field(default=None)
    """Adaptive concurrency for model API connections. Defaults to enabled (`None` and `True` both resolve to `AdaptiveConcurrency()` defaults: min=10, start=20, max=100). Pass `False` to opt out (uses static concurrency). Pass an integer `N` as shorthand for `AdaptiveConcurrency(max=N)`. Pass an `AdaptiveConcurrency` to fully customize bounds and tuning (cooldown_seconds, decrease_factor, scale_up_percent). An explicit `max_connections` or `batch=True` takes precedence and uses static concurrency."""

    system_message: str | None = Field(default=None)
    """Override the default system message."""

    max_tokens: int | None = Field(default=None)
    """The maximum number of tokens that can be generated in the completion (default is model specific)."""

    top_p: float | None = Field(default=None)
    """An alternative to sampling with temperature, called nucleus sampling, where the model considers the results of the tokens with top_p probability mass."""

    temperature: float | None = Field(default=None)
    """What sampling temperature to use, between 0 and 2. Higher values like 0.8 will make the output more random, while lower values like 0.2 will make it more focused and deterministic."""

    stop_seqs: list[str] | None = Field(default=None)
    """Sequences where the API will stop generating further tokens. The returned text will not contain the stop sequence."""

    best_of: int | None = Field(default=None)
    """Generates best_of completions server-side and returns the 'best' (the one with the highest log probability per token). vLLM only."""

    frequency_penalty: float | None = Field(default=None)
    """Number between -2.0 and 2.0. Positive values penalize new tokens based on their existing frequency in the text so far, decreasing the model's likelihood to repeat the same line verbatim. OpenAI, Google, Grok, Groq, vLLM, and SGLang only."""

    presence_penalty: float | None = Field(default=None)
    """Number between -2.0 and 2.0. Positive values penalize new tokens based on whether they appear in the text so far, increasing the model's likelihood to talk about new topics. OpenAI, Google, Grok, Groq, vLLM, and SGLang only."""

    logit_bias: dict[int, float] | None = Field(default=None)
    """Map token Ids to an associated bias value from -100 to 100 (e.g. "42=10,43=-10"). OpenAI, Grok, Grok, and vLLM only."""

    seed: int | None = Field(default=None)
    """Random seed. OpenAI, Google, Mistral, Groq, HuggingFace, and vLLM only."""

    top_k: int | None = Field(default=None)
    """Randomly sample the next word from the top_k most likely next words. Google, HuggingFace, vLLM, and SGLang only."""

    num_choices: int | None = Field(default=None)
    """How many chat completion choices to generate for each input message. OpenAI, Grok, Google, TogetherAI, vLLM, and SGLang only."""

    logprobs: bool | None = Field(default=None)
    """Return log probabilities of the output tokens. OpenAI, Grok, TogetherAI, Huggingface, llama-cpp-python, vLLM, and SGLang only."""

    top_logprobs: int | None = Field(default=None)
    """Number of most likely tokens (0-20) to return at each token position, each with an associated log probability. OpenAI, Grok, Huggingface, vLLM, and SGLang only."""

    prompt_logprobs: int | None = Field(default=None)
    """Number of log probabilities to return per prompt token (1-20). When greater than 1, top-N alternative tokens are also returned. vLLM only."""

    @field_validator("prompt_logprobs")
    @classmethod
    def _validate_prompt_logprobs(cls, v: int | None) -> int | None:
        if v is not None and (v < 1 or v > 20):
            raise ValueError("prompt_logprobs must be between 1 and 20")
        return v

    parallel_tool_calls: bool | None = Field(default=None)
    """Whether to enable parallel function calling during tool use (defaults to True). OpenAI and Groq only."""

    internal_tools: bool | None = Field(default=None)
    """Whether to automatically map tools to model internal implementations (e.g. 'computer' for anthropic)."""

    max_tool_output: int | None = Field(default=None)
    """Maximum tool output (in bytes). Defaults to 16 * 1024."""

    cache_prompt: Literal["auto"] | bool | None = Field(default=None)
    """Whether to cache the prompt prefix. Enabled by default. Set to False to disable: on Anthropic and Bedrock Converse (Claude and Nova) this turns off the provider's own automatic caching; on OpenAI it only turns off explicit `cache_breakpoint` marks — the model's own implicit caching still applies regardless. Use `ContentText(cache_breakpoint=True)` to mark an explicit cache boundary (e.g. a fixed rubric ahead of a varying item) instead of relying on automatic caching; Anthropic and OpenAI `gpt-5.6`+ only."""

    fallback_models: list[str] | None = Field(default=None)
    """Fallback models tried in order when the model's safety classifiers refuse the request. Anthropic Claude API only (not supported on Bedrock/Vertex/Azure or with batch mode)."""

    fail_on_refusal: bool | None = Field(default=None)
    """Raise a `ModelRefusalError` (failing the sample) when the model returns `stop_reason="content_filter"`. Defaults to False."""

    verbosity: Literal["low", "medium", "high"] | None = Field(default=None)
    """Constrains the verbosity of the model's response. Lower values will result in more concise responses, while higher values will result in more verbose responses. GPT 5.x models only (defaults to "medium" for OpenAI models)."""

    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = Field(
        default=None
    )
    """Control how many tokens are used for a response, trading off between response thoroughness and token efficiency. Anthropic Claude Opus 4.5+ only (`max` only supported on 4.6 and 4.7, `xhigh` supported only on 4.7)."""

    reasoning_effort: (
        Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None
    ) = Field(default=None)
    """Constrains effort on reasoning. Defaults vary by provider and model and not all models support all values (please consult provider documentation for details)."""

    reasoning_mode: Literal["standard", "pro"] | None = Field(default=None)
    """Reasoning mode. "pro" performs more model work for greater reliability on difficult tasks, at higher latency and token usage. OpenAI GPT-5.6+ models only ("standard" is the default)."""

    reasoning_tokens: int | None = Field(default=None)
    """Maximum number of tokens to use for reasoning. Anthropic Claude models only."""

    reasoning_summary: Literal["none", "concise", "detailed", "auto"] | None = Field(
        default=None
    )
    """Provide summary of reasoning steps (OpenAI reasoning models only). Use 'auto' to access the most detailed summarizer available for the current model (defaults to 'auto' if your organization is verified by OpenAI)."""

    reasoning_history: Literal["none", "all", "last", "auto"] | None = Field(
        default=None
    )
    """Include reasoning in chat message history sent to generate."""

    response_schema: ResponseSchema | None = Field(default=None)
    """Request a response format as JSONSchema (output should still be validated). OpenAI, Google, Mistral, vLLM, and SGLang only."""

    extra_headers: dict[str, str] | None = Field(default=None)
    """Extra headers to be sent with requests. Not supported for AzureAI, Bedrock, and Grok."""

    extra_body: dict[str, Any] | None = Field(default=None)
    """Extra body to be sent with requests. Supported by Google, OpenAI, vLLM, SGLang, and compatible servers."""

    modalities: list[OutputModality] | None = Field(default=None)
    """Additional output modalities to enable beyond text (e.g. ["image"]). OpenAI and Google only."""

    cache: bool | CachePolicy | None = Field(default=None)
    """Policy for caching of model generate output."""

    batch: bool | int | BatchConfig | None = Field(default=None)
    """Use batching API when available. True to enable batching with default configuration, False to disable batching, a number to enable batching of the specified batch size, or a BatchConfig object specifying the batching configuration."""

    # reject unknown fields unless we are reading older logs
    @model_validator(mode="before")
    @classmethod
    def handle_unknown_fields(cls, data: Any, info: ValidationInfo) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            extra = set(data) - set(cls.model_fields)
            if extra:
                if isinstance(info.context, dict) and info.context.get(
                    DESERIALIZING, False
                ):
                    data = {
                        key: value
                        for key, value in data.items()
                        if key in cls.model_fields
                    }
                else:
                    fields = ", ".join(sorted(extra))
                    raise ValueError(
                        f"Unknown GenerateConfig field(s): {fields}. "
                        "Use extra_body for provider-specific options."
                    )
        return data

    # migrate reasoning_history as a bool
    @model_validator(mode="before")
    @classmethod
    def migrate_reasoning(cls, data: Any) -> Any:
        if isinstance(data, dict):
            reasoning_history = data.get("reasoning_history", None)
            if reasoning_history is True:
                data["reasoning_history"] = "all"
            elif reasoning_history is False:
                data["reasoning_history"] = "none"

        return data

    def merge(
        self, other: Union["GenerateConfig", GenerateConfigArgs]
    ) -> "GenerateConfig":
        """Merge another model configuration into this one.

        Args:
           other (Union[GenerateConfig, GenerateConfigArgs]):
              Configuration to merge.

        Returns:
           Merged configuration.
        """
        if not isinstance(other, GenerateConfig):
            other = GenerateConfig(**other)
        config_keys = list(GenerateConfigArgs.__mutable_keys__)  # type: ignore
        config = deepcopy(self)
        for key in config_keys:
            value = getattr(other, key, None)
            if value is not None:
                setattr(config, key, deepcopy(value))
        return config


def generate_config_dict(config: GenerateConfig) -> dict[str, Any]:
    """Dump a generate config without its None fields, except a cache's expiry.

    A cache policy with no ``expiry`` validates with the "1W" default, so a
    cache that never expires keeps an explicit None.
    """
    config_dict = config.model_dump(exclude_none=True)
    if isinstance(config.cache, CachePolicy) and config.cache.expiry is None:
        config_dict["cache"]["expiry"] = None
    return config_dict


def _redact_extra_body_for_log(extra_body: dict[str, Any]) -> dict[str, Any]:
    """Return `extra_body` with credentials in `webhook_config.uris` redacted."""
    webhook_config = extra_body.get("webhook_config")
    if isinstance(webhook_config, dict):
        uris = webhook_config.get("uris")
    elif isinstance(webhook_config, BaseModel):
        uris = getattr(webhook_config, "uris", None)
    else:
        return extra_body
    if not isinstance(uris, (list, tuple)):
        return extra_body
    new_uris_list = [redact_url(u) if isinstance(u, str) else u for u in uris]
    new_uris: list[Any] | tuple[Any, ...] = (
        tuple(new_uris_list) if isinstance(uris, tuple) else new_uris_list
    )
    if new_uris == uris:
        return extra_body
    redacted_webhook: Any = (
        {**webhook_config, "uris": new_uris}
        if isinstance(webhook_config, dict)
        else webhook_config.model_copy(update={"uris": new_uris})
    )
    return {**extra_body, "webhook_config": redacted_webhook}


def generate_config_for_log(config: GenerateConfig) -> GenerateConfig:
    """`config` as logs record it, with credentials redacted.

    Redacts `extra_headers` and URL credentials in
    `extra_body.webhook_config.uris`. Types that record a config serialize it
    through this function. The config itself keeps its original values, which
    are sent with requests.
    """
    update: dict[str, Any] = {}
    if config.extra_headers:
        update["extra_headers"] = redact_credentials(config.extra_headers)
    if config.extra_body:
        redacted_body = _redact_extra_body_for_log(config.extra_body)
        if redacted_body is not config.extra_body:
            update["extra_body"] = redacted_body
    if not update:
        return config
    return config.model_copy(update=update)


GenerateConfigForLog = Annotated[
    GenerateConfig,
    # a lambda has no return annotation, which keeps the field's schema
    WrapSerializer(lambda config, handler: handler(generate_config_for_log(config))),
]
"""A `GenerateConfig` field of a type that logs record (see `generate_config_for_log()`)."""


def active_generate_config() -> GenerateConfig:
    return active_generate_config_context_var.get()


def set_active_generate_config(config: GenerateConfig) -> None:
    active_generate_config_context_var.set(config)


active_generate_config_context_var: ContextVar[GenerateConfig] = ContextVar(
    "generate_config", default=GenerateConfig()
)


def has_image_output(modalities: list[OutputModality] | None) -> bool:
    """Check if modalities include image output."""
    return image_output_config(modalities) is not None


def image_output_config(
    modalities: list[OutputModality] | None,
) -> ImageOutput | None:
    """Return the last ImageOutput from modalities.

    Returns a default ImageOutput if only string "image" entries exist,
    or None if no image output is present.
    """
    if modalities is None:
        return None
    last: ImageOutput | None = None
    found = False
    for m in modalities:
        if m == "image" or isinstance(m, ImageOutput):
            found = True
            if isinstance(m, ImageOutput):
                last = m
    if not found:
        return None
    return last if last is not None else ImageOutput()


def normalized_batch_config(
    batch: bool | int | BatchConfig | None,
) -> BatchConfig | None:
    return (
        batch
        if isinstance(batch, BatchConfig)
        else None
        if not batch
        else BatchConfig(size=DEFAULT_BATCH_SIZE if batch is True else batch)
    )


def refuse_batch_transient_retries(config: GenerateConfig) -> None:
    """Refuse a transient retry limit together with batch mode.

    Batch processing doesn't apply `max_transient_retries`.

    Raises:
        PrerequisiteError: If the config sets both.
    """
    if (
        config.max_transient_retries is not None
        and normalized_batch_config(config.batch) is not None
    ):
        raise PrerequisiteError(
            "max_transient_retries doesn't apply to batch mode. Use one or the other."
        )
