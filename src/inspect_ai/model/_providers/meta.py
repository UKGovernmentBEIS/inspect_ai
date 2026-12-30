import os
import re
from logging import getLogger
from typing import Any

from openai._types import NOT_GIVEN  # noqa: PLC2701  # dec-17-2026 baseline
from typing_extensions import override

from inspect_ai._util.logger import warn_once
from inspect_ai.tool import ToolChoice, ToolFunction, ToolInfo

from .._chat_message import ChatMessage
from .._generate_config import GenerateConfig
from .._model_call import ModelCall
from .._model_output import ModelOutput
from ._first_party import FRONTIER_MODELS
from .openai_compatible import OpenAICompatibleAPI, PromptCacheParams
from .util import (
    environment_prerequisite_error,
    forced_tool_choice_degraded_metadata,
    is_forced_tool_choice,
    sample_cache_affinity_key,
)

logger = getLogger(__name__)

META_BASE_URL = "https://api.meta.ai/v1"

# `MODEL_API_KEY` is the variable Meta's own SDK quickstarts use; `META_API_KEY`
# follows inspect's provider naming convention. Either works.
META_API_KEY_VARS = ("META_API_KEY", "MODEL_API_KEY")

META_TOOL_CHOICE_WARNING = (
    "Forcing tool use ({choice}) is not supported by {model} (the Meta Model "
    'API only accepts tool_choice="auto") and will be submitted as "auto".'
)

META_REASONING_NONE_WARNING = (
    "Reasoning cannot be disabled for {model} (the Meta Model API rejects "
    'reasoning_effort="none"); the model default will be used instead.'
)

META_UNSUPPORTED_PARAM_WARNING = (
    "The {parameter} parameter is not supported by {model} and will be ignored."
)

META_CHAT_CACHE_RETENTION_WARNING = (
    "The prompt_cache_retention parameter is only supported by the Responses "
    "API and will be ignored (responses_api=False)."
)

# Retention requested when the caller does not set one. Retention is a
# Responses-only hint (https://dev.meta.ai/docs/prompt-caching); the API
# default is "in_memory", which is evicted under memory pressure.
META_DEFAULT_CACHE_RETENTION = "24h"
META_CACHE_RETENTION_VALUES = ("in_memory", "24h")

# Chat Completions params the API rejects with a 400 (the Responses path
# already omits these with a warning of its own).
META_CHAT_UNSUPPORTED_PARAMS = ("stop", "logit_bias", "n")


def supports_max_reasoning_effort(model: str) -> bool:
    """Whether Meta accepts `reasoning_effort="max"` for `model`.

    Meta documents `max` for `muse-wonder-1.0`, every Muse Ember version and
    standard-tier `muse-spark-1.3`: not the `-contributor` tier and not older
    Muse Spark versions (https://dev.meta.ai/docs/reasoning,
    https://dev.meta.ai/docs/choose-a-model). Later standard-tier versions are
    assumed to keep it, as are standard-tier models outside the
    `muse-spark-X.Y` naming (e.g. a predeployment codename).
    """
    name = model.lower()
    if "-contributor" in name:
        return False
    match = re.match(r"muse-spark-(\d+)(?:\.(\d+))?", name)
    if match is None:
        return True
    return (int(match[1]), int(match[2] or 0)) >= (1, 3)


def _flag_refusal_stop(output: ModelOutput) -> None:
    """Report a structurally-signalled refusal as a content_filter stop.

    A policy block reaches us three ways depending on protocol and streaming:
    a 400 with `content_policy_violation`, a `content_filter` finish reason,
    or a completed response carrying the API's refusal field (a `refusal`
    output part on Responses, `message.refusal` on Chat Completions). The
    first two already stop as `content_filter`; the last arrives as an
    ordinary `stop` that agent loops would treat as compliance, so promote it
    on both protocols. Keyed on the API's own refusal field, never on message
    text: a decline the model writes itself in prose carries no signal and is
    left as an ordinary `stop`, so evals that care about it must score the
    completion text.
    """
    for choice in output.choices:
        details = choice.stop_details
        if (
            choice.stop_reason == "stop"
            and details is not None
            and details.type == "refusal"
        ):
            choice.stop_reason = "content_filter"


class MetaAPI(OpenAICompatibleAPI):
    """Provider for Muse models on the Meta Model API.

    Uses the Responses API by default (Chat Completions redacts reasoning and
    cannot carry it across turns) with streaming enabled (the model reasons
    before emitting any visible output). Pass `responses_api=False` or
    `stream=False` as model args to override.

    Requests within a sample carry its id as `prompt_cache_key` and, on the
    Responses API, ask for 24 hour cache retention. Override these with the
    `prompt_cache_key` and `prompt_cache_retention` model args.
    """

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        responses_api: bool = True,
        strict_tools: bool = False,
        prompt_cache_key: str | None = None,
        prompt_cache_retention: str | None = None,
        **model_args: Any,
    ) -> None:
        from inspect_ai.hooks._hooks import has_api_key_override

        self.prompt_cache_key = prompt_cache_key
        if prompt_cache_retention is not None:
            if prompt_cache_retention not in META_CACHE_RETENTION_VALUES:
                raise ValueError(
                    f"Invalid prompt_cache_retention {prompt_cache_retention!r} "
                    f"(expected one of {', '.join(META_CACHE_RETENTION_VALUES)})."
                )
            if not responses_api:
                warn_once(logger, META_CHAT_CACHE_RETENTION_WARNING)
        self.prompt_cache_retention = (
            prompt_cache_retention
            if prompt_cache_retention is not None
            else META_DEFAULT_CACHE_RETENTION
        )

        # name the env var the key came from; with neither set, defer to the
        # base class only if an api_key hook may still supply one
        api_key_var = next(
            (var for var in META_API_KEY_VARS if os.environ.get(var)), None
        )
        if not api_key and api_key_var is None and not has_api_key_override():
            raise environment_prerequisite_error("Meta", list(META_API_KEY_VARS))

        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            config=config,
            service="Meta",
            service_base_url=META_BASE_URL,
            api_key_var=api_key_var or META_API_KEY_VARS[0],
            responses_api=responses_api,
            strict_tools=strict_tools,
            **model_args,
        )

    @override
    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        result = await super().generate(input, tools, tool_choice, config)
        output = result[0] if isinstance(result, tuple) else result
        if isinstance(output, ModelOutput):
            _flag_refusal_stop(output)
            if tools and is_forced_tool_choice(tool_choice):
                output.metadata = (
                    output.metadata or {}
                ) | forced_tool_choice_degraded_metadata(tool_choice)
        return result

    @override
    def canonical_name(self) -> str:
        """Muse models are keyed under the `meta` organization in the model info database."""
        return f"meta/{self.service_model_name()}"

    @override
    def input_tokens_name(self) -> str:
        """Model name used for looking up model input tokens (context window).

        Models not yet in the model info database (new versions, predeployment
        codenames) alias to the current frontier so the context window and
        compaction match. Mirrors the other providers' input_tokens_name().
        """
        from inspect_ai.model._model_info import _get_model_info_direct

        if _get_model_info_direct(self.canonical_name()) is None:
            return FRONTIER_MODELS["meta"]
        return super().input_tokens_name()

    @override
    def should_stream(self, config: GenerateConfig) -> bool:
        return True

    @override
    def supports_max_reasoning_effort(self) -> bool:
        return supports_max_reasoning_effort(self.service_model_name())

    def resolve_config(self, config: GenerateConfig) -> GenerateConfig:
        """Drop or remap generation options the API rejects with a 400.

        Dropped options warn; `max` remapped to `xhigh` does not, matching the
        OpenAI and OpenRouter providers.
        """
        model = self.service_model_name()
        updates: dict[str, Any] = {}
        if config.reasoning_effort == "none":
            warn_once(logger, META_REASONING_NONE_WARNING.format(model=model))
            updates["reasoning_effort"] = None
        elif (
            config.reasoning_effort == "max"
            and not self.supports_max_reasoning_effort()
        ):
            updates["reasoning_effort"] = "xhigh"
        for parameter in ("logprobs", "top_logprobs"):
            if getattr(config, parameter) is not None:
                warn_once(
                    logger,
                    META_UNSUPPORTED_PARAM_WARNING.format(
                        parameter=parameter, model=model
                    ),
                )
                updates[parameter] = None
        return config.model_copy(update=updates) if updates else config

    @override
    def resolve_tools(
        self, tools: list[ToolInfo], tool_choice: ToolChoice, config: GenerateConfig
    ) -> tuple[list[ToolInfo], ToolChoice, GenerateConfig]:
        tools, tool_choice, config = super().resolve_tools(tools, tool_choice, config)
        config = self.resolve_config(config)
        model = self.service_model_name()
        if is_forced_tool_choice(tool_choice):
            choice = (
                f'"{tool_choice.name}"'
                if isinstance(tool_choice, ToolFunction)
                else '"any"'
            )
            warn_once(
                logger, META_TOOL_CHOICE_WARNING.format(choice=choice, model=model)
            )
            tool_choice = "auto"
        return tools, tool_choice, config

    def resolve_prompt_cache_key(self, config: GenerateConfig) -> str | None:
        """The `prompt_cache_key` to send, or None to leave it to the caller.

        The `prompt_cache_key` model arg wins, then the running sample's id
        (see `sample_cache_affinity_key()`). A key already in
        `config.extra_body` (e.g. from a bridged agent) is left in place.
        """
        if config.extra_body and "prompt_cache_key" in config.extra_body:
            return None
        return self.prompt_cache_key or sample_cache_affinity_key()

    @override
    def prompt_cache_params(self, config: GenerateConfig) -> PromptCacheParams:
        key = self.resolve_prompt_cache_key(config)
        retention_in_extra_body = (
            config.extra_body is not None
            and "prompt_cache_retention" in config.extra_body
        )
        return PromptCacheParams(
            key=key if key is not None else NOT_GIVEN,
            retention=NOT_GIVEN
            if retention_in_extra_body
            else self.prompt_cache_retention,
        )

    @override
    def completion_params(self, config: GenerateConfig, tools: bool) -> dict[str, Any]:
        params = super().completion_params(config, tools)
        prompt_cache_key = self.resolve_prompt_cache_key(config)
        if prompt_cache_key is not None:
            params["prompt_cache_key"] = prompt_cache_key
        # the API documents max_completion_tokens (not the legacy max_tokens)
        if "max_tokens" in params:
            params["max_completion_tokens"] = params.pop("max_tokens")
        for parameter in META_CHAT_UNSUPPORTED_PARAMS:
            if parameter in params:
                del params[parameter]
                warn_once(
                    logger,
                    META_UNSUPPORTED_PARAM_WARNING.format(
                        parameter=parameter, model=self.service_model_name()
                    ),
                )
        return params
