from logging import getLogger
from typing import Any

from openai import APIStatusError
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam
from typing_extensions import override

from inspect_ai._util.http import parse_retry_after_from_exception, status_code_of
from inspect_ai._util.logger import warn_once
from inspect_ai.tool import ToolChoice, ToolFunction, ToolInfo

from .._chat_message import ChatMessage
from .._generate_config import GenerateConfig
from .._model import RetryDecision
from .._model_output import ChatCompletionChoice, ModelOutput
from .._openai import fill_empty_assistant_content, openai_error_body_message
from .openai_compatible import OpenAICompatibleAPI

logger = getLogger(__name__)

# Sampling parameters that Kimi models reject: the API pins each to a fixed
# value and 400s on any other value (e.g. "invalid temperature: only 1 is
# allowed for this model"). The pin applies whether thinking is enabled or
# disabled — only the pinned temperature depends on the thinking mode
# (1 enabled, 0.6 disabled). Legacy moonshot-v1-* models accept them.
# https://platform.kimi.ai/docs/guide/use-thinking-effort
KIMI_FIXED_SAMPLING_PARAMS = (
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
)

KIMI_FIXED_SAMPLING_WARNING = (
    "The {parameter} parameter is not supported by {model} (Kimi models use "
    "fixed sampling) and will be ignored."
)

KIMI_K3_REASONING_EFFORT = {
    "none": "low",
    "minimal": "low",
}

KIMI_TOOL_CHOICE_WARNING = (
    "Forcing use of the {name!r} tool is not supported by {model} (a named "
    "tool_choice is incompatible with thinking, which is enabled by default) "
    'and will be submitted as "required".'
)

KIMI_TOOL_CHOICE_DROPPED_WARNING = (
    "Forcing use of the {name!r} tool is not supported by {model} (a named "
    "tool_choice is incompatible with thinking, which is enabled by default). "
    'The request will be submitted as "auto" and the model may choose not to '
    "call the tool at all."
)

KIMI_ANY_TOOL_CHOICE_WARNING = (
    'A tool_choice of "any" is not supported by {model} (tool_choice '
    "'required' is incompatible with thinking, which is enabled by default). "
    'The request will be submitted as "auto" and the model may choose not to '
    "call a tool at all."
)

# As first seen on 2026-12-14, the Moonshot API returns the arguments of a call to a tool
# with no parameters as two concatenated empty objects on non-streaming
# requests (streaming requests return "{}"). That isn't valid JSON, so the
# call fails to parse and the tool never runs. Remove this once Moonshot
# returns "{}" again.
KIMI_DOUBLED_EMPTY_ARGUMENTS = "{}{}"


class MoonshotAPI(OpenAICompatibleAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        emulate_tools: bool = False,
        **model_args: Any,
    ) -> None:
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            config=config,
            service="Moonshot",
            service_base_url="https://api.moonshot.ai/v1",
            emulate_tools=emulate_tools,
            **model_args,
        )

    def is_kimi(self) -> bool:
        return self.service_model_name().lower().startswith("kimi")

    def is_kimi_k3(self) -> bool:
        return self.service_model_name().lower().startswith("kimi-k3")

    @staticmethod
    def thinking_disabled(config: GenerateConfig) -> bool:
        """Whether the request explicitly disables Kimi thinking.

        Kimi models think by default; passing `thinking: {"type": "disabled"}`
        via extra_body turns it off, which also lifts the named-tool_choice
        restriction (fixed sampling stays pinned in both modes).

        The k2.7-code models have no disabled mode and reject the field
        outright ("invalid thinking: only type=enabled is allowed for this
        model"), so a request that sets it 400s whatever else it carries.
        extra_body is forwarded verbatim and that error surfaces as-is.
        """
        thinking = (config.extra_body or {}).get("thinking")
        return isinstance(thinking, dict) and thinking.get("type") == "disabled"

    @override
    def canonical_name(self) -> str:
        """Canonical model name for model info database lookup.

        Kimi models are keyed under the `moonshotai` organization in the
        model info database (matching OpenRouter/HuggingFace naming).
        """
        return f"moonshotai/{self.service_model_name()}"

    @override
    def resolve_tools(
        self, tools: list[ToolInfo], tool_choice: ToolChoice, config: GenerateConfig
    ) -> tuple[list[ToolInfo], ToolChoice, GenerateConfig]:
        tools, tool_choice, config = super().resolve_tools(tools, tool_choice, config)
        if self.is_kimi() and not self.thinking_disabled(config):
            # with thinking enabled, K3 rejects only a named tool_choice
            # (accepting 'required'), while other Kimi models reject both a
            # named tool_choice and 'required' — for those the best available
            # fallback is "auto", which drops the forcing entirely
            if isinstance(tool_choice, ToolFunction):
                if self.is_kimi_k3():
                    warn_once(
                        logger,
                        KIMI_TOOL_CHOICE_WARNING.format(
                            name=tool_choice.name, model=self.service_model_name()
                        ),
                    )
                    tool_choice = "any"
                else:
                    warn_once(
                        logger,
                        KIMI_TOOL_CHOICE_DROPPED_WARNING.format(
                            name=tool_choice.name, model=self.service_model_name()
                        ),
                    )
                    tool_choice = "auto"
            elif tool_choice == "any" and not self.is_kimi_k3():
                warn_once(
                    logger,
                    KIMI_ANY_TOOL_CHOICE_WARNING.format(
                        model=self.service_model_name()
                    ),
                )
                tool_choice = "auto"
        return tools, tool_choice, config

    # the service returns 503 when overloaded -- classify as a rate limit so
    # the adaptive concurrency controller scales down (checked before the
    # base classifier, which would treat an SDK-shaped 503 as transient,
    # pausing scale-up without backing off)
    @override
    def should_retry(self, ex: BaseException) -> bool | RetryDecision:
        if status_code_of(ex) == 503:
            return RetryDecision.rate_limit(
                retry_after=parse_retry_after_from_exception(ex)
            )
        return super().should_retry(ex)

    # the API rejects assistant messages with empty content
    @override
    async def messages_to_openai(
        self, input: list[ChatMessage]
    ) -> list[ChatCompletionMessageParam]:
        return fill_empty_assistant_content(await super().messages_to_openai(input))

    @override
    def chat_choices_from_completion(
        self, completion: ChatCompletion, tools: list[ToolInfo]
    ) -> list[ChatCompletionChoice]:
        return super().chat_choices_from_completion(
            undouble_empty_tool_arguments(completion), tools
        )

    @override
    def handle_bad_request(self, ex: APIStatusError) -> ModelOutput | Exception:
        # Moonshot signals context window overflow with a plain
        # invalid_request_error (no code field), e.g. "Invalid request: Your
        # request exceeded model token limit: 262144 (requested: 425573)"
        if ex.status_code == 400 and "exceeded model token limit" in ex.message:
            content = openai_error_body_message(ex)
            return ModelOutput.from_content(
                model=self.model_name,
                content=content,
                stop_reason="model_length",
                error=content,
            )
        return super().handle_bad_request(ex)

    @override
    def completion_params(self, config: GenerateConfig, tools: bool) -> dict[str, Any]:
        params = super().completion_params(config, tools)
        if self.is_kimi():
            for param in KIMI_FIXED_SAMPLING_PARAMS:
                if param in params:
                    del params[param]
                    warn_once(
                        logger,
                        KIMI_FIXED_SAMPLING_WARNING.format(
                            parameter=param, model=self.service_model_name()
                        ),
                    )
        if self.is_kimi_k3() and "reasoning_effort" in params:
            params = self.k3_reasoning_effort_params(params)
        return params

    def k3_reasoning_effort_params(self, params: dict[str, Any]) -> dict[str, Any]:
        """Replace `none` and `minimal`, which no Kimi K3 model documents.

        Moonshot documents `low`, `high`, and `max` for K3 and K3.1 Pro, and those
        plus `medium` and `xhigh` for K3.2 Flash. The API runs `medium` as `high`
        and `xhigh` as `max` on K3 and K3.1 Pro (undocumented, observed
        2026-12-22), so both pass through for every K3 model. `none` maps to `low`
        because Moonshot documents K3 models as always reasoning, and omitting the
        field gives the default, `max`.
        """
        effort = params["reasoning_effort"]
        params["reasoning_effort"] = KIMI_K3_REASONING_EFFORT.get(effort, effort)
        return params


def undouble_empty_tool_arguments(completion: ChatCompletion) -> ChatCompletion:
    """Read tool call arguments of `{}{}` as `{}`.

    Returns the completion unchanged when no tool call is affected, and a copy
    otherwise (the original is what gets recorded in the log).
    """

    def doubled(arguments: str | None) -> bool:
        return (arguments or "").strip() == KIMI_DOUBLED_EMPTY_ARGUMENTS

    if not any(
        tool_call.type == "function" and doubled(tool_call.function.arguments)
        for choice in completion.choices
        for tool_call in choice.message.tool_calls or []
    ):
        return completion

    completion = completion.model_copy(deep=True)
    for choice in completion.choices:
        for tool_call in choice.message.tool_calls or []:
            if tool_call.type == "function" and doubled(tool_call.function.arguments):
                tool_call.function.arguments = "{}"
    return completion
