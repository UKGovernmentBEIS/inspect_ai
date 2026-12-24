import os
import re
from collections.abc import AsyncIterable, AsyncIterator
from contextvars import ContextVar
from logging import getLogger
from typing import Any, Literal, NamedTuple

from openai import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    BadRequestError,
    InternalServerError,
    PermissionDeniedError,
)
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionMessageParam,
    ChatCompletionToolParam,
)
from pydantic import JsonValue
from typing_extensions import override

from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.logger import warn_once
from inspect_ai._util.redact import is_redacted_url, redact_url, redacted_names
from inspect_ai.log._samples import active_model_event_call, sample_active
from inspect_ai.tool import ToolChoice, ToolFunction, ToolInfo
from inspect_ai.tool._tool_info import INTERNAL_TOOL_TYPE
from inspect_ai.tool._tools._computer._computer import is_computer_tool_info
from inspect_ai.util._limit import usage_reported

from .._chat_message import ChatMessage
from .._generate_config import GenerateConfig
from .._model import same_model
from .._model_call import ModelCall, as_error_response
from .._model_data.model_data import ModelInfo
from .._model_info import (
    MODEL_INFO_LOOKUP_API_KEY,
    _get_custom_model_info,
    _get_model_info_direct,
    set_model_info,
)
from .._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
    ServedModelUsage,
    sum_usage,
    usage_input_tokens,
)
from .._openai import (
    CONTEXT_LENGTH_EXCEEDED_MESSAGE,
    OpenAIResponseError,
    chat_choices_from_openai,
    openai_chat_completion_stream_final,
    record_chat_completion_chunks,
)
from .._openai_models import is_gpt_5_model, is_o_series_model
from .._openai_responses import (
    RESPONSES_VERBATIM,
    _maybe_native_tool_param,
    _tool_param_for_tool_info,
)
from .._reasoning import (
    clamp_reasoning_effort_to_minimal_low_medium_high,
)
from .._stream import report_model_stream_restart
from ._anthropic_max_tokens import ANTHROPIC_HIGH_EFFORT_MAX_TOKENS
from ._claude import default_max_tokens, named_claude_capabilities
from ._gemini_function_calling import MAX_TOOL_CALLING_ATTEMPTS
from ._google_reasoning import (
    gemini_3_plus,
    gemini_has_thinking_config,
    gemini_is_latest,
    gemini_thinking_budget,
    gemini_thinking_level,
    gemini_thinking_only,
    is_gemini,
    is_gemini_2_5,
)
from ._grok_cache import GROK_CONV_ID_HEADER
from ._litellm_proxy_caching import (
    cache_write_ttl,
    with_cache_breakpoints,
    with_tool_cache_breakpoint,
)
from ._litellm_proxy_errors import (
    litellm_error_model_output,
    primary_error_details,
    primary_error_message,
    sanitize_litellm_error_response,
    upstream_message,
    with_upstream_refusals,
)
from ._litellm_proxy_gemini import (
    malformed_function_call,
    malformed_function_call_reported,
    malformed_function_retry,
    with_json_tool_results_wrapped,
    with_malformed_function_apology,
    with_tool_call_signatures,
)
from ._litellm_proxy_model_info import (
    ProxyDeployment,
    proxy_aliases,
    proxy_deployments,
    proxy_model_info,
)
from ._litellm_proxy_names import (
    ProxyResolution,
    resolve_deployments,
    resolve_upstream,
    upstream_model,
)
from ._litellm_proxy_reasoning import (
    ThinkingBlocksAccumulator,
    choice_with_litellm_reasoning,
    litellm_messages_to_openai,
    with_streamed_thinking_blocks,
    without_thinking_block_deltas,
)
from ._litellm_proxy_reasoning_effort import (
    next_effort,
    rejected_effort,
    rejected_thinking,
)
from ._litellm_proxy_vendor import (
    VENDOR_NAMES,
    Vendor,
    claude_thinks_adaptively,
    deployment_route,
    frontier_base_model,
    grok_4_or_later,
    is_meta_api_base,
    is_openai_api_base,
    is_xai_api_base,
    upstream_vendor,
)
from ._openai_web_search import maybe_web_search_tool
from .meta import (
    META_CHAT_UNSUPPORTED_PARAMS,
    META_TOOL_CHOICE_WARNING,
    META_UNSUPPORTED_PARAM_WARNING,
    _flag_refusal_stop,
)
from .openai_compatible import ModelInfo as CompatibleModelInfo
from .openai_compatible import OpenAICompatibleAPI
from .util import (
    environment_prerequisite_error,
    forced_tool_choice_degraded_metadata,
    is_forced_tool_choice,
    model_base_url,
)

logger = getLogger(__name__)

LITELLM_PROXY_API_KEY = "LITELLM_PROXY_API_KEY"
LITELLM_PROXY_BASE_URL = "LITELLM_PROXY_BASE_URL"
# base URL variable used by LiteLLM's own SDK; accepted as an alias
LITELLM_PROXY_API_BASE = "LITELLM_PROXY_API_BASE"
# shorter names, accepted when the `LITELLM_PROXY_` ones are unset
LITELLM_API_KEY = "LITELLM_API_KEY"
LITELLM_BASE_URL = "LITELLM_BASE_URL"


_cache_prompt: ContextVar[bool] = ContextVar(
    "litellm_proxy_cache_prompt", default=False
)
"""Whether the current request gets cache breakpoints (set per generate)."""

_cache_write_ttl: ContextVar[Literal["5m", "1h"] | None] = ContextVar(
    "litellm_proxy_cache_write_ttl", default=None
)
"""TTL of the current request's cache writes, from its usage (for cost)."""

_EXTERNAL_SEARCH_PROVIDERS = ("tavily", "exa")

_PREFILL_REJECTED = re.compile(
    r"assistant (message )?prefill|prefill(ing)? (the )?assistant", re.IGNORECASE
)

# Anthropic's rejection of extended thinking (Claude 4.7+ take only adaptive);
# the quotes around the field may arrive JSON-escaped
_ADAPTIVE_THINKING_REQUIRED = re.compile(
    r"thinking\.type\.enabled[\\\"]* is not supported"
)

_ADAPTIVE_THINKING_MODEL_INFO = (
    "        supports_reasoning: true\n        supports_adaptive_thinking: true\n"
)
"""`model_info` lines that give a Claude codename adaptive thinking in LiteLLM."""

_ADAPTIVE_THINKING_NAMES = (
    "LiteLLM uses adaptive thinking only for Claude models it recognizes by "
    "their upstream name, not a codename; base_model does not change this"
)


class _Registration(NamedTuple):
    user: ModelInfo | None
    """The user's registration that was merged in, if any."""

    registered: ModelInfo
    """What this provider registered."""

    base_url: str | None
    """The proxy it was registered from."""


_registrations: dict[str, _Registration] = {}
"""Model info this provider registered, keyed by model string.

set_model_info() records no provenance, so this tells a registration of ours
(merged again from the user's original when a model is constructed again)
from the user's own.
"""


class LiteLLMProxyAPI(OpenAICompatibleAPI):
    """Provider for models served by a LiteLLM proxy.

    The proxy is self-hosted, so the base URL has no default and must be
    passed as `base_url` or set in `LITELLM_PROXY_BASE_URL` (or
    `LITELLM_PROXY_API_BASE`, or `LITELLM_BASE_URL`). The API key is read
    from `LITELLM_PROXY_API_KEY`, or `LITELLM_API_KEY` when that is unset.

    Construction reads the proxy's `/model/info` listing and the API key's
    key and team aliases (see `_litellm_proxy_model_info`), and fails if it
    cannot read the listing. An alias is resolved to the model name it
    routes to before its deployments are looked up. It then registers
    model info for `litellm-proxy/<alias>`: Inspect's entry for the resolved
    upstream model, with fields it lacks (often cost) filled from the proxy's
    metadata. A registration the user made for `litellm-proxy/<alias>` is
    kept instead.

    Construction fails unless that model info has a context window. Pass
    `require_model_info=False` to allow it anyway, or `model_info=False` to
    skip the listing, the registration and the check.

    When `responses_api` is not passed, GPT-5, o-series and Codex models
    served directly by OpenAI, Grok 4+ models served directly by xAI, and
    models served by the Meta Model API use the Responses API, as with the
    native `openai`, `grok` and `meta` providers; everything else uses Chat
    Completions.

    Chat Completions requests to Claude 4.6+ that carry a `reasoning_effort`
    ask for summarized thinking (`-M thinking_display=omitted` to not).
    """

    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig = GenerateConfig(),
        **model_args: Any,
    ) -> None:
        base_url_vars = [
            LITELLM_PROXY_BASE_URL,
            LITELLM_PROXY_API_BASE,
            LITELLM_BASE_URL,
        ]
        base_url = model_base_url(base_url, base_url_vars)
        if not base_url:
            raise environment_prerequisite_error("LiteLLM Proxy", base_url_vars)
        fetch_model_info = model_args.pop("model_info", True)
        if not isinstance(fetch_model_info, bool):
            raise ValueError("model_info must be a bool")
        require_model_info = model_args.pop("require_model_info", True)
        if not isinstance(require_model_info, bool):
            raise ValueError("require_model_info must be a bool")
        thinking_display = model_args.pop("thinking_display", "summarized")
        if thinking_display not in ("summarized", "omitted"):
            raise ValueError("thinking_display must be 'summarized' or 'omitted'")
        self._thinking_display: str = thinking_display
        # set when the proxy rejects the `thinking` parameter (see generate)
        self._thinking_unsupported = False
        super().__init__(
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            config=config,
            service="LiteLLM Proxy",
            api_key_var=(
                LITELLM_API_KEY
                if LITELLM_PROXY_API_KEY not in os.environ
                and LITELLM_API_KEY in os.environ
                else LITELLM_PROXY_API_KEY
            ),
            **model_args,
        )

        # get_model_info() constructs providers with a placeholder key, which
        # the proxy would reject
        self._deployments: list[ProxyDeployment] | None = None
        # every deployment the proxy lists, to identify a fallback's deployment
        self._proxy_deployments: list[ProxyDeployment] = []
        # the model name a key or team alias routes to, and why aliases
        # couldn't be read
        self._alias_target: str | None = None
        self._alias_error: str | None = None
        headers = dict(self.model_args.get("default_headers") or {})
        # headers and a base URL read back from an eval log are redacted, and
        # can't authenticate the lookup either
        if (
            fetch_model_info
            and self.api_key != MODEL_INFO_LOOKUP_API_KEY
            and not redacted_names(headers)
            and not is_redacted_url(self.base_url)
        ):
            assert self.base_url is not None and self.api_key is not None
            deployments = proxy_deployments(self.base_url, self.api_key, headers)
            aliases = proxy_aliases(self.base_url, self.api_key, headers)
            alias = self.service_model_name()
            target = aliases.resolve(alias)
            self._alias_target = target if target != alias else None
            self._alias_error = aliases.error
            if aliases.error:
                warn_once(
                    logger,
                    "Could not read the key and team model aliases from the "
                    f"LiteLLM proxy ({aliases.error}). Model names are looked up "
                    "as listed, so a name that is also an alias of your key or "
                    "team gets the model info of the listed model.",
                )
            self._deployments = [d for d in deployments if d.model_name == target]
            self._proxy_deployments = deployments
        self._resolution: ProxyResolution | None = resolve_deployments(
            self.service_model_name(), self._deployments or []
        )
        self._vendor: Vendor | None = upstream_vendor(
            [
                self._resolution.upstream if self._resolution else None,
                self._resolution.db_key if self._resolution else None,
                self._alias_target,
                self.service_model_name(),
            ]
        )
        if self._deployments is not None:
            self._register_model_info()
            if require_model_info:
                self._check_model_info()

        routes = {_responses_route(d) for d in self._deployments or []}
        self._responses_route = routes.pop() if len(routes) == 1 else None
        if (
            self.responses_api is None
            and self._responses_route is not None
            and self._responses_preferred()
            and config.num_choices is None
            and not self.emulate_tools
        ):
            self.responses_api = True

        # reasoning_effort values the proxy rejected for this model (see generate)
        self._rejected_efforts: set[str] = set()
        self._effort_unsupported = False

    def _model_info_key(self) -> str:
        """The `str(model)` key that model lookups for this model check first."""
        return f"litellm-proxy/{self.service_model_name()}"

    def _register_model_info(self) -> None:
        """Register model info, merged field by field.

        Precedence: the user's registration for this key, then Inspect's
        entry for the resolved model (which includes the user's registration
        for that name, e.g. from `set_model_cost`), then the proxy's metadata.
        An alias that resolves to nothing still gets an (empty) entry, so
        lookups stop there rather than fuzzy matching the alias.
        """
        key = self._model_info_key()
        current = _get_custom_model_info(key)
        previous = _registrations.get(key)
        user = _user_model_info(key)
        db_key = self._resolution.db_key if self._resolution else None
        db = _get_model_info_direct(db_key) if db_key else None
        proxy = proxy_model_info(self._deployments or [])
        info = merged_model_info(user, merged_model_info(db, proxy))
        if (
            previous is not None
            and current is previous.registered
            and previous.base_url != self.base_url
            and previous.registered != info
        ):
            # the model info key is the model name, which has no proxy URL
            warn_once(
                logger,
                f"LiteLLM proxy model '{self.service_model_name()}' is served "
                f"by more than one proxy "
                f"({', '.join(sorted(redact_url(str(url)) for url in (previous.base_url, self.base_url)))}) "
                "with different model info; models with this name use the "
                "info from the one created last.",
            )
        set_model_info(key, info)
        _registrations[key] = _Registration(
            user=user, registered=info, base_url=self.base_url
        )

    @override
    def served_model_usage(self, output: ModelOutput) -> list[ServedModelUsage] | None:
        """The deployment that served the request, when the response names one.

        The proxy reports the model either as an alias (the requested one, or
        the fallback's for streamed Chat Completions) or as the serving
        deployment's upstream model id (the fallback's, or the called
        deployment's for streamed Responses). An upstream id identifies one
        deployment, which is priced on its own; an alias stands for all of
        its deployments, and the requested alias keeps its price.
        """
        if output.usage is None or not output.model:
            return None
        called = self._routed_name()
        reported = output.model
        if reported in (self.service_model_name(), called):
            return None
        serving = self._serving_deployments(reported)
        if serving is None:
            # an upstream id of no listed deployment
            resolution = resolve_upstream(reported)
            if self._resolution is not None and same_model(
                _db_model_info(resolution.db_key),
                _db_model_info(self._resolution.db_key),
            ):
                return None
            served = resolution.db_key or resolution.upstream or reported
            return [ServedModelUsage(served, output.usage)]
        alias, deployments = serving
        key = self._model_info_key() if alias == called else f"litellm-proxy/{alias}"
        return [_deployment_usage(key, alias, deployments, reported, output.usage)]

    def _serving_deployments(
        self, reported: str
    ) -> tuple[str, list[ProxyDeployment]] | None:
        """The listed alias and deployments a reported model name names.

        An alias name names all of its deployments; an upstream id (raw, or a
        snapshot the model database identifies) names one. The called alias's
        deployments take precedence.
        """
        deployments = self._proxy_deployments
        named = [d for d in deployments if d.model_name == reported]
        if named:
            return reported, named
        called = self._routed_name()
        ordered = sorted(deployments, key=lambda d: d.model_name != called)
        for deployment in ordered:
            ids = {deployment.model, upstream_model(deployment)} - {None}
            if reported in ids | {i.split("/", 1)[-1] for i in ids if i}:
                return deployment.model_name, [deployment]
        reported_info = _db_model_info(resolve_upstream(reported).db_key)
        for deployment in ordered:
            resolution = resolve_deployments(deployment.model_name, [deployment])
            if resolution is not None and same_model(
                reported_info, _db_model_info(resolution.db_key)
            ):
                return deployment.model_name, [deployment]
        return None

    def _routed_name(self) -> str:
        """The model name requests are routed to (the alias target, if any)."""
        return self._alias_target or self.service_model_name()

    def _check_model_info(self) -> None:
        info = _get_custom_model_info(self._model_info_key())
        if info is not None and info.input_tokens is not None:
            return
        alias = self.service_model_name()
        about = (
            f" (a key or team alias for '{self._alias_target}')"
            if self._alias_target
            else ""
        )
        db_key = self._resolution.db_key if self._resolution else None
        upstream = self._resolution.upstream if self._resolution else None
        if not self._deployments and self._alias_target:
            found = (
                "The proxy's /model/info listing has no deployment for "
                f"'{self._alias_target}'."
            )
        elif not self._deployments:
            found = (
                "The proxy's /model/info listing has no deployment for it (it "
                "lists only the models the API key may use), and it is not an "
                "alias of the API key or its team."
            )
            if self._alias_error:
                found += f" (The aliases could not be read: {self._alias_error})"
        elif db_key:
            found = (
                f"Inspect's model database has no context window for its upstream "
                f"model '{db_key}' and the proxy reports no max_input_tokens for it."
            )
        elif upstream:
            found = (
                f"Its upstream model '{upstream}' is not in Inspect's model "
                "database and the proxy reports no max_input_tokens for it."
            )
        else:
            found = (
                "The proxy reports neither its upstream model nor "
                "max_input_tokens for it."
            )
        raise PrerequisiteError(
            f"No model info (context window) for LiteLLM proxy model "
            f"'{alias}'{about}. {found}\n\n"
            "Inspect uses it for the context window (compaction) and cost. "
            "To fix, do one of:\n\n"
            f"{self._model_info_fix()}\n"
            f'- call set_model_info("{self._model_info_key()}", '
            "ModelInfo(context_length=...)) before creating the model;\n"
            "- pass -M require_model_info=false."
        )

    def _model_info_fix(self) -> str:
        """The error's first fix: `model_info` to add to the proxy config."""
        alias = self._routed_name()
        if self._vendor == "anthropic":
            return (
                f"- add model_info to the '{alias}' deployment in the proxy "
                "config, naming the model it is closest to as base_model. For "
                "the current frontier Anthropic model:\n\n"
                "      model_info:\n"
                f"        base_model: {frontier_base_model(self._vendor)}\n"
                f"{_ADAPTIVE_THINKING_MODEL_INFO}\n"
                "  base_model also lets LiteLLM accept parameters such as "
                "reasoning_effort for a model it doesn't know. The supports_ "
                "lines are for Claude 4.6 and later: "
                f"{_ADAPTIVE_THINKING_NAMES};"
            )
        if self._vendor is not None:
            return (
                f"- add model_info to the '{alias}' deployment in the proxy "
                "config, naming the model it is closest to as base_model. For "
                f"the current frontier {VENDOR_NAMES[self._vendor]} model:\n\n"
                "      model_info:\n"
                f"        base_model: {frontier_base_model(self._vendor)}\n\n"
                "  base_model also gives LiteLLM the model's capabilities "
                "(e.g. reasoning effort, prompt caching), which it otherwise "
                "lacks for a model it doesn't know;"
            )
        return (
            f"- add model_info to the '{alias}' deployment in the proxy "
            "config, naming the model it is closest to as base_model (e.g. "
            "openai/gpt-5), or its limits:\n\n"
            "      model_info:\n"
            "        max_input_tokens: <context window>\n"
            "        max_output_tokens: <output limit>\n\n"
            "  base_model also gives LiteLLM the model's capabilities;"
        )

    def _responses_preferred(self) -> bool:
        """Whether the upstream model family is better served by Responses.

        OpenAI: GPT-5 or later, o-series and Codex models, for which the
        native `openai` provider uses the Responses API. On Chat Completions,
        OpenAI returns none of their reasoning, so it can't be carried to the
        next turn. Unlike the native provider, unrecognized names are not
        treated as frontier codenames: a proxy can send every `openai/`
        deployment to another server (`OPENAI_API_BASE`) without listing an
        `api_base`. A codename gets the default through
        `model_info.base_model`, which the model info check asks for.

        xAI: Grok 4 or later. On Chat Completions, xAI returns only a summary
        of the reasoning; on Responses, its encrypted reasoning is carried to
        the next turn, as the native `grok` provider does.

        Meta: every model (the Muse models all reason). On Chat Completions,
        the Meta Model API returns no reasoning; the native `meta` provider
        uses the Responses API by default.
        """
        family = self.model_family()
        if self._responses_route == "meta":
            return True
        if self._responses_route == "xai":
            return grok_4_or_later(family)
        return is_gpt_5_model(family) or is_o_series_model(family) or "codex" in family

    def _is_claude(self) -> bool:
        return self._vendor == "anthropic"

    @property
    @override
    def schema_exclude_fields(self) -> set[str] | None:
        """None (keep every field) for Claude, which takes full JSON schemas."""
        return None if self._is_claude() else super().schema_exclude_fields

    @override
    def should_stream(self, config: GenerateConfig) -> bool:
        """Stream unless the request can't be streamed.

        Long generations (e.g. high reasoning effort) otherwise hit client
        and proxy timeouts, and a streamed reply keeps its thinking blocks.
        `-M stream=false` opts out. Responses requests are streamed only to
        OpenAI and xAI, whose own Responses APIs LiteLLM passes them to
        (LiteLLM #43010 affects its conversion for other upstreams).
        """
        return (
            not self.responses_api or self._responses_route is not None
        ) and self.auto_streamable(config)

    @override
    def max_tokens_for_config(self, config: GenerateConfig) -> int | None:
        """For Claude, the native provider's default for the reasoning effort.

        Anthropic requires max_tokens, and LiteLLM sends 4096 when it lacks
        one for the model. The model's registered output limit caps it, and
        so does the limit the proxy reports for its deployments. Only
        `reasoning_effort` counts, because it is the only thinking setting
        this provider sends.

        An alias need not name its model, so a name that is no known release
        gets at most 64k, where the native provider assumes a 128k limit.
        """
        if not self._is_claude():
            return super().max_tokens_for_config(config)
        caps = named_claude_capabilities(self.model_family())
        max_tokens = default_max_tokens(
            caps, GenerateConfig(reasoning_effort=config.reasoning_effort)
        )
        if caps.unknown_release:
            max_tokens = min(max_tokens, ANTHROPIC_HIGH_EFFORT_MAX_TOKENS)
        # the registered limit can be Inspect's entry for the model, which
        # wins over a lower one the proxy reports for the deployment
        for info in (
            _get_custom_model_info(self._model_info_key()),
            proxy_model_info(self._deployments or []),
        ):
            if info is not None and info.output_tokens:
                max_tokens = min(max_tokens, info.output_tokens)
        return max_tokens

    @override
    def tools_to_openai(self, tools: list[ToolInfo]) -> list[ChatCompletionToolParam]:
        openai_tools = super().tools_to_openai(tools)
        return (
            with_tool_cache_breakpoint(openai_tools)
            if _cache_prompt.get()
            else openai_tools
        )

    @override
    def on_response(self, response: dict[str, Any]) -> None:
        usage = response.get("usage")
        if isinstance(usage, dict):
            self._record_cache_write_ttl(usage)

    def _record_cache_write_ttl(self, usage: dict[str, Any]) -> None:
        """Record the TTL of the cache writes a Claude response's usage reports."""
        if not self._is_claude():
            return
        ttl = cache_write_ttl(usage)
        _cache_write_ttl.set(ttl)
        details = usage.get("prompt_tokens_details") or {}
        if ttl is None and details.get("cache_write_tokens"):
            warn_once(
                logger,
                f"The LiteLLM proxy does not report the TTL of cache writes for "
                f"model '{self.service_model_name()}'; they are costed at the "
                "5-minute rate, which undercounts if the proxy uses a 1-hour TTL.",
            )

    @override
    def cache_write_ttl(self) -> str | None:
        """The TTL the current request's usage reports for its cache writes."""
        return _cache_write_ttl.get()

    @override
    def resolve_tools(
        self, tools: list[ToolInfo], tool_choice: ToolChoice, config: GenerateConfig
    ) -> tuple[list[ToolInfo], ToolChoice, GenerateConfig]:
        for tool in tools:
            self._check_web_search(tool, config)
        if self.responses_api:
            tools = [self._as_function_tool(tool, config) for tool in tools]
        tools, tool_choice, config = super().resolve_tools(tools, tool_choice, config)
        if self._vendor == "meta":
            tools, tool_choice, config = self._meta_request(tools, tool_choice, config)
        return tools, tool_choice, config

    def _meta_request(
        self, tools: list[ToolInfo], tool_choice: ToolChoice, config: GenerateConfig
    ) -> tuple[list[ToolInfo], ToolChoice, GenerateConfig]:
        """Tools, tool choice and config the Meta Model API accepts.

        As in the native `meta` provider: a forced tool choice is sent as
        `auto` (with a warning, and `tool_choice_degraded` in the output
        metadata; see `generate`), and `logprobs` / `top_logprobs` are
        dropped with a warning (see `completion_params` for the Chat
        Completions parameters). The API also rejects `tool_choice="none"`,
        so for it no tools are sent, which keeps the model from calling them.
        """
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
        elif tool_choice == "none":
            tools = []
        updates: dict[str, Any] = {}
        for parameter in ("logprobs", "top_logprobs"):
            if getattr(config, parameter) is not None:
                warn_once(
                    logger,
                    META_UNSUPPORTED_PARAM_WARNING.format(
                        parameter=parameter, model=model
                    ),
                )
                updates[parameter] = None
        return tools, tool_choice, config.model_copy(update=updates)

    @override
    def completion_params(self, config: GenerateConfig, tools: bool) -> dict[str, Any]:
        """For Meta models, without the Chat Completions parameters the API rejects."""
        params = super().completion_params(config, tools)
        if self._vendor == "meta":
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

    def _as_function_tool(self, tool: ToolInfo, config: GenerateConfig) -> ToolInfo:
        """`tool`, sent as a function tool if OpenAI would otherwise host it.

        Of OpenAI's hosted tools, only web search has been verified through
        the proxy. The others (code interpreter, computer use, remote MCP,
        tool search) are sent as function tools, as on Chat Completions.
        `computer()` is marked as sent verbatim for every model, also one
        without native computer use, where it is a function tool already.
        """
        options = tool.options or {}
        if (
            options.get(INTERNAL_TOOL_TYPE) == "web_search"
            or RESPONSES_VERBATIM in options
        ):
            return tool
        family = self.model_family()
        is_latest = self.responses_model_info().is_latest()
        if _maybe_native_tool_param(
            tool, family, config, is_latest
        ) is None and not is_computer_tool_info(tool):
            return tool
        param = _tool_param_for_tool_info(
            tool, family, config.model_copy(update={"internal_tools": False}), is_latest
        )
        return tool.model_copy(update={"options": {RESPONSES_VERBATIM: dict(param)}})

    def _check_web_search(self, tool: ToolInfo, config: GenerateConfig) -> None:
        """Fail before sending a `web_search()` that has no provider here.

        Of the built-in providers, only OpenAI's (on the Responses API) is
        sent to the proxy as a hosted tool. Otherwise the tool goes out as a
        function tool, whose execution fails when there is no external
        provider to run the search.
        """
        options = tool.options or {}
        if options.get(INTERNAL_TOOL_TYPE) != "web_search":
            return
        if any(provider in options for provider in _EXTERNAL_SEARCH_PROVIDERS):
            return
        if (
            self.responses_api
            and config.internal_tools is not False
            and maybe_web_search_tool(self.model_family(), tool) is not None
        ):
            return
        fixes = [
            'add an external provider, e.g. web_search("tavily") or '
            'web_search(["anthropic", "tavily"]) ("exa" also works).'
        ]
        if self._vendor == "openai" and not self.responses_api:
            fixes.append(
                "pass -M responses_api=true to use OpenAI's built-in search "
                '(with the "openai" provider).'
            )
        raise PrerequisiteError(
            f"web_search() has no provider for LiteLLM proxy model "
            f"'{self.service_model_name()}'. Built-in search providers other "
            "than OpenAI's (on the Responses API) are not supported through a "
            "LiteLLM proxy. "
            + ("To fix, do one of:\n\n" if len(fixes) > 1 else "To fix:\n\n")
            + "\n".join(f"- {fix}" for fix in fixes)
        )

    @override
    def input_tokens_name(self) -> str:
        """The registered key, when there is one, so lookups stop there."""
        key = self._model_info_key()
        if _get_custom_model_info(key) is not None:
            return key
        return super().input_tokens_name()

    @override
    def canonical_name(self) -> str:
        """The Inspect database key of the upstream model, when it resolves.

        Otherwise the normalized upstream model name, or the model name
        requests are routed to (the alias, or its target for a key or team
        alias) when the proxy listed no deployment for it or model info was
        not fetched.
        """
        resolution = self._resolution
        if resolution is not None:
            name = resolution.db_key or resolution.upstream
            if name:
                return name
        return self._routed_name()

    @override
    def model_family(self) -> str:
        """The upstream model's name, so request shaping follows the model.

        A `family` registered with `set_model_info` (under the alias, the
        `litellm-proxy/<alias>` model string, or the canonical name) wins.
        The organization is dropped from the canonical name: family checks
        such as `is_o_series_model` match patterns anywhere in the name.
        """
        alias = self.service_model_name()
        canonical = self.canonical_name()
        for name in (alias, self._model_info_key(), canonical):
            info = _get_model_info_direct(name)
            if info is not None and info.family:
                return info.family
        if self._resolution is None:
            return self._routed_name()
        return canonical.split("/")[-1]

    @override
    def chat_choices_from_completion(
        self, completion: ChatCompletion, tools: list[ToolInfo]
    ) -> list[ChatCompletionChoice]:
        completion = with_upstream_refusals(completion)
        # chat_choices_from_openai returns choices ordered by index
        sources = sorted(completion.choices, key=lambda choice: choice.index)
        return [
            choice_with_litellm_reasoning(choice, source.message)
            for choice, source in zip(
                chat_choices_from_openai(completion, tools), sources, strict=True
            )
        ]

    @override
    async def messages_to_openai(
        self, input: list[ChatMessage]
    ) -> list[ChatCompletionMessageParam]:
        messages = await litellm_messages_to_openai(input)
        if self._vendor in (None, "google"):
            messages = with_tool_call_signatures(messages)
        if self._vendor == "google":
            messages = with_json_tool_results_wrapped(messages)
        return with_cache_breakpoints(messages) if _cache_prompt.get() else messages

    @override
    async def stream_completion(
        self, stream: AsyncIterable[ChatCompletionChunk]
    ) -> ChatCompletion:
        accumulators: dict[int, ThinkingBlocksAccumulator] = {}
        completion = await openai_chat_completion_stream_final(
            without_thinking_block_deltas(
                self._with_cache_write_ttl(record_chat_completion_chunks(stream)),
                accumulators,
            )
        )
        return with_streamed_thinking_blocks(completion, accumulators)

    async def _with_cache_write_ttl(
        self, stream: AsyncIterable[ChatCompletionChunk]
    ) -> AsyncIterator[ChatCompletionChunk]:
        """Pass chunks through, recording the cache-write TTL their usage reports.

        `on_response()` records it from a completed response; this also covers
        usage carried to an error converted after the usage chunk, so that it
        is priced at the same rate.
        """
        async for chunk in stream:
            if chunk.usage is not None:
                self._record_cache_write_ttl(chunk.usage.model_dump())
            yield chunk

    @override
    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput | tuple[ModelOutput | Exception, ModelCall]:
        """Generate, lowering or dropping a `reasoning_effort` the proxy rejects.

        Chat completions requests to Claude models get prompt cache
        breakpoints unless `cache_prompt` is false (see
        `_litellm_proxy_caching`).

        Gemini efforts and Grok's `max` are first mapped as in the native
        providers (see `_mapped_effort`). A rejection (see
        `_litellm_proxy_reasoning_effort`)
        is remembered for this model, a warning names the value used instead,
        and the request is retried. Later requests use the lowered value
        directly. A rejected `thinking` parameter (see `_thinking_for`) is
        dropped the same way.

        A turn from a Gemini upstream that comes back as a malformed function
        call is retried with a corrective exchange (see
        `_litellm_proxy_gemini`).
        """
        if config.reasoning_tokens is not None:
            warn_once(
                logger,
                "reasoning_tokens is not sent to LiteLLM proxy models (only "
                "reasoning_effort is), so it is ignored.",
            )
        _cache_prompt.set(self._is_claude() and config.cache_prompt is not False)
        _cache_write_ttl.set(None)
        config = self._with_grok_conv_id(config)
        requested = config.reasoning_effort
        gemini_tools = self._vendor == "google" and len(tools) > 0
        tool_calling_attempts = 0
        discarded_usage: ModelUsage | None = None
        discarded_output = False
        # the prompt of the first attempt that reports usage
        input_context_tokens: int | None = None
        # ends: each rejection is recorded, so the next attempt sends a value
        # not yet rejected, no effort, or no thinking; malformed function
        # calls are bounded by MAX_TOOL_CALLING_ATTEMPTS
        while True:
            mapped = self._mapped_effort(requested, config)
            effort = self._effort_for(mapped)
            thinking = self._thinking_for(requested, effort, config)
            update: dict[str, Any] = {"reasoning_effort": effort}
            if thinking is not None:
                update["extra_body"] = (config.extra_body or {}) | {
                    "thinking": thinking
                }
            try:
                result = await super().generate(
                    input, tools, tool_choice, config.model_copy(update=update)
                )
            except InternalServerError as ex:
                if not gemini_tools or not malformed_function_call_reported(
                    _error_message(ex)
                ):
                    raise
                # an output with no choice is a malformed function call; the
                # model generated this one, so the call is not a rejection
                result = ModelOutput(model=self.service_model_name())
                discarded_output = True
                failed_call = active_model_event_call()
                if failed_call is not None:
                    failed_call.set_error(as_error_response(ex.body))
                    result = (result, failed_call)
            output = result[0] if isinstance(result, tuple) else result
            if isinstance(output, BadRequestError):
                details = primary_error_details(
                    _error_message(output), fallback_param=output.param
                )
                message, param = details.message, details.param
            else:
                message, param = None, None
            rejection = (
                rejected_effort(message, effort, param)
                if effort is not None and message is not None
                else None
            )
            if (
                rejection is None
                and thinking is not None
                and message is not None
                and rejected_thinking(message)
            ):
                self._thinking_unsupported = True
                consequence = (
                    "so its thinking may not be summarized"
                    if self._is_claude()
                    else "sending reasoning_effort instead"
                )
                warn_once(
                    logger,
                    f"LiteLLM proxy model '{self.service_model_name()}' does not "
                    f"accept thinking={thinking}; sending no thinking parameter, "
                    f"{consequence}.",
                )
                continue
            if rejection is None:
                # a mapping in _mapped_effort is expected, so only a lowering
                # after a rejection warns
                if requested is not None and effort != mapped:
                    instead = (
                        f"using '{effort}'" if effort else "sending no reasoning_effort"
                    )
                    warn_once(
                        logger,
                        f"LiteLLM proxy model '{self.service_model_name()}' does "
                        f"not accept reasoning_effort='{requested}'; {instead}."
                        + self._effort_unsupported_fix(),
                    )
                if gemini_tools and isinstance(output, ModelOutput):
                    call = result[1] if isinstance(result, tuple) else None
                    malformed = malformed_function_call(
                        output, call.response if call is not None else None
                    )
                    if malformed is not None:
                        tool_calling_attempts += 1
                        if input_context_tokens is None:
                            input_context_tokens = usage_input_tokens(output.usage)
                        if tool_calling_attempts < MAX_TOOL_CALLING_ATTEMPTS:
                            # the retry regenerates the turn, so streamed output
                            # of this attempt is stale
                            await report_model_stream_restart()
                            discarded_usage = sum_usage(discarded_usage, output.usage)
                            discarded_output = (
                                discarded_output
                                or not output.empty
                                or usage_reported(output.usage)
                            )
                            input = input + malformed_function_retry(malformed)
                            if tool_choice == "auto":
                                tool_choice = "any"
                            continue
                        output = with_malformed_function_apology(output, malformed)
                    if tool_calling_attempts:
                        output = output.model_copy(
                            update={
                                "usage": sum_usage(discarded_usage, output.usage),
                                "input_context_tokens": input_context_tokens,
                                "metadata": (output.metadata or {})
                                | {
                                    "malformed_function_call_attempts": tool_calling_attempts
                                },
                            }
                        )
                        # a discarded attempt that delivered a choice or
                        # reported usage means the call is not a rejection,
                        # whatever its last attempt was
                        if discarded_output:
                            output._rejection = False
                        result = (output, call) if call is not None else output
                if self._vendor == "meta" and isinstance(output, ModelOutput):
                    _flag_refusal_stop(output)
                    if tools and is_forced_tool_choice(tool_choice):
                        output.metadata = (
                            output.metadata or {}
                        ) | forced_tool_choice_degraded_metadata(tool_choice)
                return result
            if rejection.kind == "parameter":
                self._effort_unsupported = True
            else:
                assert effort is not None
                self._rejected_efforts.add(effort)

    def _with_grok_conv_id(self, config: GenerateConfig) -> GenerateConfig:
        """For xAI models, send the sample id as xAI's cache affinity header.

        As the native `grok` provider does (see `_grok_cache`). The proxy
        forwards it only with `forward_client_headers_to_llm_api: true` in
        its `general_settings`, and drops it otherwise. A caller-supplied
        header wins.
        """
        active = sample_active()
        headers = config.extra_headers or {}
        if (
            self._vendor != "grok"
            or active is None
            or any(name.lower() == GROK_CONV_ID_HEADER for name in headers)
        ):
            return config
        return config.model_copy(
            update={
                "extra_headers": {GROK_CONV_ID_HEADER: active.sample_uuid} | headers
            }
        )

    def _effort_unsupported_fix(self) -> str:
        """The proxy config fix for a Claude 4.6+ model that takes no effort.

        LiteLLM refuses `reasoning_effort` for a Claude model it doesn't know
        by name (e.g. a codename configured with only `max_input_tokens`), so
        the model runs at its default effort. Empty for other models.
        """
        if not (
            self._effort_unsupported
            and self._is_claude()
            and claude_thinks_adaptively(self.model_family())
        ):
            return ""
        # on Bedrock, LiteLLM accepts the effort only with base_model as well
        bedrock = any(
            deployment_route(d.model, d.custom_llm_provider) == "bedrock"
            for d in self._deployments or []
        )
        base_model = (
            f"        base_model: {frontier_base_model('anthropic')}\n"
            if bedrock
            else ""
        )
        return (
            f" {_ADAPTIVE_THINKING_NAMES}. To send it, add to the "
            f"'{self._routed_name()}' deployment in the proxy config:\n\n"
            "      model_info:\n"
            f"{base_model}{_ADAPTIVE_THINKING_MODEL_INFO}"
        )

    def _mapped_effort(
        self, requested: str | None, config: GenerateConfig
    ) -> str | None:
        """The effort to ask for, before any rejections.

        `requested`, except for Google models (see `_gemini_effort`) and for
        `max` on Grok, which becomes `xhigh` as in the native provider: xAI
        accepts `max` but documents no level above `xhigh`.
        """
        if requested is None:
            return None
        if self._vendor == "grok":
            return "xhigh" if requested == "max" else requested
        if self._vendor != "google":
            return requested
        return self._gemini_effort(requested, config)

    def _gemini_effort(self, requested: str, config: GenerateConfig) -> str | None:
        """The effort for a Gemini model, mapped as the native provider does.

        Gemini 1.5 and 2.0 take none, and thinking-only (Pro) models cannot
        turn thinking off. Gemini 3 and later (including codenames) take
        `minimal` (where supported) to `high`, and `xhigh` for `xhigh` and
        `max` on models that take it (see `gemini_thinking_level`). A model
        that gets `high` for `xhigh` or `max` is warned about once. A proxy
        or model that rejects `xhigh` gets the next lower effort on retry
        (see `generate`). Gemini 2.5 gets a thinking budget instead (see
        `_thinking_for`), or, if the proxy rejects that, the effort with
        `xhigh` and `max` lowered to `high`. Other Google models (e.g. Gemma)
        get `requested`.
        """
        family = self._gemini_family()
        latest = gemini_is_latest(family)
        if not is_gemini(family, latest):
            return requested
        if not gemini_has_thinking_config(family, latest):
            return None
        if requested == "none":
            if gemini_thinking_only(family, latest):
                warn_once(
                    logger,
                    f"Thinking cannot be disabled for model "
                    f"{self.service_model_name()}.",
                )
                return None
            return requested
        if gemini_3_plus(family, latest):
            level = gemini_thinking_level(requested, family)
            if requested == "minimal" and level == "low":
                warn_once(
                    logger,
                    f"Model {self.service_model_name()} does not support "
                    "minimal thinking; using low instead.",
                )
            if requested in ("xhigh", "max") and level == "high":
                warn_once(
                    logger,
                    "Inspect maps xhigh and max to high for model "
                    f"{self.service_model_name()}.",
                )
            return level
        if self._gemini_thinking_budget(requested, config) is not None:
            return None
        return clamp_reasoning_effort_to_minimal_low_medium_high(requested)

    def _gemini_thinking_budget(
        self, requested: str | None, config: GenerateConfig
    ) -> int | None:
        """The thinking budget to send to a Gemini 2.5 model, if any.

        Inspect's budget for the effort (see `gemini_thinking_budget`), as
        the native provider sends, rather than LiteLLM's smaller ones. None if the proxy rejected the `thinking`
        parameter or `extra_body` has one.
        """
        if (
            self._vendor != "google"
            or self._thinking_unsupported
            or "thinking" in (config.extra_body or {})
            or not is_gemini_2_5(self._gemini_family())
        ):
            return None
        return gemini_thinking_budget(requested, self._gemini_family())

    def _gemini_family(self) -> str:
        """The model family without a route (e.g. `gemini/` on an alias)."""
        return self.model_family().rsplit("/", 1)[-1]

    def _effort_for(self, requested: str | None) -> str | None:
        """The effort to send for `requested`, given the rejections so far."""
        if requested is None or self._effort_unsupported:
            return None
        if requested in self._rejected_efforts:
            return next_effort(requested, self._rejected_efforts)
        return requested

    def _thinking_for(
        self, requested: str | None, effort: str | None, config: GenerateConfig
    ) -> dict[str, Any] | None:
        """The `thinking` parameter to send with `effort`, if any.

        For Gemini 2.5, a thinking budget for the `requested` effort (see
        `_gemini_thinking_budget`).

        Claude 4.7+ omits thinking text unless asked for a summary, and then
        streams nothing until its reply. LiteLLM sends `display: summarized`
        itself for the models its map marks as adaptive thinking models, but
        older versions (e.g. 1.96) do not. With summaries, the stream has
        data during thinking, so request and stream idle timeouts detect a
        stalled upstream rather than a long think.

        Sent only on Chat Completions with an effort (which LiteLLM maps to
        `output_config.effort`), and only for Claude 4.6+: LiteLLM turns an
        adaptive `thinking` for an earlier model into a fixed thinking budget,
        replacing the one it derives from the effort. A `thinking` in
        `extra_body` is sent instead.
        """
        budget = self._gemini_thinking_budget(requested, config)
        if budget is not None:
            return {"type": "enabled", "budget_tokens": budget}
        if (
            effort is None
            or effort == "none"
            or self.responses_api
            or self._thinking_unsupported
            or not self._is_claude()
            or not claude_thinks_adaptively(self.model_family())
            or "thinking" in (config.extra_body or {})
        ):
            return None
        return {"type": "adaptive", "display": self._thinking_display}

    @override
    def supports_max_reasoning_effort(self) -> bool:
        """Always true: `generate` maps `max` or lowers it if rejected.

        The base check recognizes only OpenAI models, so it would lower `max`
        for other upstreams (e.g. Claude) that accept it.
        """
        return True

    @override
    def responses_model_info(self) -> CompatibleModelInfo:
        # LiteLLM converts Responses reasoning items to each upstream
        # provider's format: reasoning with no encrypted content (open models)
        # must be sent back as text, and some upstreams reject empty text
        return CompatibleModelInfo(
            self.model_family(),
            supports_max_reasoning_effort=self.supports_max_reasoning_effort(),
            replays_reasoning_text=True,
            omits_empty_tool_call_text=True,
        )

    @override
    def handle_bad_request(self, ex: APIStatusError) -> ModelOutput | Exception:
        message = _error_message(ex)
        primary = primary_error_message(message)
        if _ADAPTIVE_THINKING_REQUIRED.search(primary):
            return self._adaptive_thinking_error(message)
        if _PREFILL_REJECTED.search(primary):
            return PrefillNotSupportedError(self.service_model_name(), message)
        is_denied = isinstance(ex, PermissionDeniedError)
        has_psf = _has_provider_specific_fields(ex)
        output = litellm_error_model_output(
            self.service_model_name(),
            message,
            xai=self._vendor == "grok",
            code=None if (is_denied or has_psf) else ex.code,
            error_type=(
                None
                if is_denied
                else (
                    "invalid_request_error"
                    if has_psf and ex.type == "invalid_request_error"
                    else (None if has_psf else ex.type)
                )
            ),
            openai_classification=not is_denied,
        )
        return output if output is not None else ex

    @override
    def sanitize_error_response(
        self, response: dict[str, JsonValue], handled: ModelOutput | Exception
    ) -> dict[str, JsonValue]:
        if isinstance(handled, ModelOutput):
            fallback = (
                CONTEXT_LENGTH_EXCEEDED_MESSAGE
                if handled.stop_reason == "model_length"
                else None
            )
            return sanitize_litellm_error_response(response, fallback=fallback)
        return response

    def _adaptive_thinking_error(self, message: str) -> PrerequisiteError:
        """The upstream Claude model rejected the extended thinking LiteLLM sent.

        LiteLLM maps `reasoning_effort` to adaptive thinking only for model
        names matching its Claude version patterns, so a codename (even with
        `base_model`) gets extended thinking, which Claude 4.7+ rejects. Every
        request with an effort would fail, so the error names the proxy
        config fix rather than being retried or lowered.
        """
        return PrerequisiteError(
            f"LiteLLM proxy model '{self.service_model_name()}' takes only "
            "adaptive thinking, but the proxy sent it extended thinking "
            f"(thinking.type.enabled) for its reasoning_effort. "
            f"{_ADAPTIVE_THINKING_NAMES}.\n\n"
            f"To fix, add to the '{self._routed_name()}' deployment in the "
            "proxy config:\n\n"
            "      model_info:\n"
            f"{_ADAPTIVE_THINKING_MODEL_INFO}\n"
            "or send no reasoning_effort. (A thinking parameter of type "
            "'enabled' in extra_body is rejected the same way; use 'adaptive'.)"
            "\n\n"
            f"Proxy error: {upstream_message(message)}"
        )

    @override
    def handle_stream_error(
        self, ex: APIError | OpenAIResponseError
    ) -> ModelOutput | None:
        openai_classification = True
        if isinstance(ex, OpenAIResponseError):
            message, code, error_type = ex.message, ex.code, None
        elif isinstance(ex, PermissionDeniedError):
            # Responses sends HTTP 403 here. Only match LiteLLM/xAI markers:
            # a blocked API key, for example, is not a refusal.
            message, code, error_type = _error_message(ex), None, None
            openai_classification = False
        elif isinstance(
            ex, APIStatusError | APIResponseValidationError | APIConnectionError
        ):
            # Keep the SDK's retry handling for these errors.
            return None
        else:
            has_psf = _has_provider_specific_fields(ex)
            message = _error_message(ex)
            code = None if has_psf else ex.code
            error_type = (
                (
                    "invalid_request_error"
                    if ex.type == "invalid_request_error"
                    else None
                )
                if has_psf
                else ex.type
            )
        return litellm_error_model_output(
            self.service_model_name(),
            message,
            xai=self._vendor == "grok",
            code=code,
            error_type=error_type,
            openai_classification=openai_classification,
        )


class PrefillNotSupportedError(RuntimeError):
    """The model rejected a conversation that ends with an assistant message."""

    def __init__(self, model: str, message: str) -> None:
        super().__init__(
            f"LiteLLM proxy model '{model}' does not accept a conversation that "
            "ends with an assistant message (assistant prefill). The last "
            "message sent to generate() must be a user or tool message.\n\n"
            f"Proxy error: {upstream_message(message)}"
        )


def _has_provider_specific_fields(ex: APIError) -> bool:
    """Whether the SDK error body carries non-empty `provider_specific_fields`."""
    if not isinstance(ex.body, dict):
        return False
    if ex.body.get("provider_specific_fields"):
        return True
    for key in ("error", "detail"):
        nested = ex.body.get(key)
        if isinstance(nested, dict) and nested.get("provider_specific_fields"):
            return True
    return False


def _error_message(ex: APIError) -> str:
    """The proxy's error message (the SDK's `message` prefixes the status)."""
    if isinstance(ex.body, dict):
        message = ex.body.get("message")
        if isinstance(message, str):
            return message
        error = ex.body.get("error")
        if isinstance(error, dict):
            nested = error.get("message")
            if isinstance(nested, str):
                return nested
    return ex.message


def _responses_route(
    deployment: ProxyDeployment,
) -> Literal["openai", "xai", "meta"] | None:
    """The vendor whose own Responses API serves a deployment, if any.

    LiteLLM passes Responses requests for the `openai`, `xai` and `meta`
    routes to the vendor's API unconverted. Another `api_base` is usually a
    compatible server, which may not serve the Responses API.
    """
    route = deployment_route(deployment.model, deployment.custom_llm_provider)
    if route == "openai" and is_openai_api_base(deployment.api_base):
        return "openai"
    if route == "xai" and is_xai_api_base(deployment.api_base):
        return "xai"
    if route == "meta" and is_meta_api_base(deployment.api_base):
        return "meta"
    return None


def merged_model_info(
    primary: ModelInfo | None, secondary: ModelInfo | None
) -> ModelInfo:
    """`primary`, with the fields it lacks taken from `secondary`."""
    if primary is None:
        return secondary or ModelInfo()
    if secondary is None:
        return primary
    fill = {
        name: getattr(secondary, name)
        for name in ModelInfo.model_fields
        if getattr(primary, name) is None and getattr(secondary, name) is not None
    }
    merged = primary.model_copy(update=fill)
    # an input limit below the context window (e.g. gpt-5) comes with it
    if primary.input_tokens is None and "context_length" in fill:
        merged = ModelInfo(_input_tokens=secondary.input_tokens, **merged.model_dump())
    return merged


def _db_model_info(db_key: str | None) -> ModelInfo | None:
    return _get_model_info_direct(db_key) if db_key else None


def _user_model_info(key: str) -> ModelInfo | None:
    """The user's own registration for a model info key, if any.

    Model info this provider registered under the key is not the user's; the
    user's registration it merged in is.
    """
    current = _get_custom_model_info(key)
    previous = _registrations.get(key)
    if previous is not None and current is previous.registered:
        return previous.user
    return current


def _deployment_usage(
    key: str,
    alias: str,
    deployments: list[ProxyDeployment],
    reported: str,
    usage: ModelUsage,
) -> ServedModelUsage:
    """Usage served by these deployments of an alias, for pricing.

    The same precedence as registered model info: the user's registration
    for the alias, then Inspect's entry for the model, then the proxy's
    metadata. An alias reported by name with several deployments does not
    say which one served the call, so it is priced as the alias, the way
    the alias is priced when called. An identified deployment is priced by
    its own model (its resolved model, the reported snapshot, or its
    upstream id, as registered or in Inspect's database). Without a price,
    the deployment's model is reported so that pricing falls back to the
    called model and warns, rather than using another deployment's rates.
    """
    user = _user_model_info(key)
    if user is not None and user.cost is not None:
        return ServedModelUsage(key, usage, user.cost)
    if len(deployments) > 1:
        resolution = resolve_deployments(alias, deployments)
        db = _db_model_info(resolution.db_key if resolution else None)
        if db is not None and db.cost is not None:
            return ServedModelUsage(key, usage, db.cost)
        proxy = proxy_model_info(deployments)
        return ServedModelUsage(key, usage, proxy.cost if proxy is not None else None)
    names = _deployment_names(alias, deployments, reported)
    for name in names:
        info = _get_model_info_direct(name)
        if info is not None and info.cost is not None:
            return ServedModelUsage(name, usage)
    proxy = proxy_model_info(deployments)
    cost = proxy.cost if proxy is not None else None
    return ServedModelUsage(names[0] if names else reported, usage, cost)


def _deployment_names(
    alias: str, deployments: list[ProxyDeployment], reported: str
) -> list[str]:
    """Model info names for deployments, most specific identity first."""
    resolution = resolve_deployments(alias, deployments)
    names = [resolution.db_key if resolution else None]
    reported_upstream = None
    if reported != alias:
        reported_resolution = resolve_upstream(reported)
        names.append(reported_resolution.db_key)
        reported_upstream = reported_resolution.upstream
    for deployment in deployments:
        for upstream in (deployment.model, upstream_model(deployment)):
            if upstream:
                names += [upstream, upstream.split("/", 1)[-1]]
    names.append(resolution.upstream if resolution else None)
    if reported != alias:
        names += [reported, reported_upstream]
    return list(dict.fromkeys(n for n in names if n))
