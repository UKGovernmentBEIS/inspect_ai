"""What each model family supports on Bedrock's Converse API.

The bedrock provider reads the family from the model name with
`bedrock_family`, and reads these records wherever a request depends on it.
A family the provider knows nothing about gets `UNRECOGNIZED`.
"""

import re
from dataclasses import dataclass, replace
from typing import Literal, TypeAlias

from .._openai_models import openai_gpt_version

# --- how a family takes `reasoning_effort` -------------------------------------


@dataclass(frozen=True)
class ClaudeThinking:
    """Claude's thinking settings, which depend on the release (see `_claude.py`)."""


@dataclass(frozen=True)
class EffortField:
    """A `reasoning_effort` request field that takes `low`, `medium` or `high`."""


@dataclass(frozen=True)
class GPTReasoning:
    """OpenAI GPT's `reasoning.effort`, whose accepted levels depend on the model."""


@dataclass(frozen=True)
class NovaReasoningConfig:
    """Nova's `reasoningConfig`, whose `maxReasoningEffort` takes `low`, `medium` or `high`."""


@dataclass(frozen=True)
class NoEffort:
    """The family has no `reasoning_effort` setting over Converse."""

    warning: str
    """Logged when the setting is given. `{model}` is the model name."""

    honors_none: bool = False
    """Whether `none` is what the model does anyway, so it needs no warning."""


Effort: TypeAlias = (
    ClaudeThinking | EffortField | GPTReasoning | NovaReasoningConfig | NoEffort
)


# --- what a family supports -----------------------------------------------------


@dataclass(frozen=True)
class BedrockFamily:
    """What a model family supports over Converse."""

    effort: Effort

    max_tokens: int | None = None
    """Default `max_tokens`.

    None sends no limit, and Bedrock applies its own default for the model.
    No one number suits every family: the output limits Bedrock enforces run
    from 2,048 to over a million tokens, and it rejects a request above the
    model's.
    """

    read_timeout: int = 900
    """Seconds to wait for a response.

    Converse sends nothing until generation finishes, and a response of 8,000
    to 19,000 tokens took 80 to 230 seconds across six families in testing.
    """

    long_read_timeout: int | None = None
    """The read timeout for a request whose `max_tokens` is above 4,096, if longer."""

    prompt_cache: bool = False
    """Whether the family accepts `cachePoint` blocks."""

    cache_tools: bool = False
    """Whether a `cachePoint` can follow the tool definitions."""

    unsigned_reasoning_as_text: bool = False
    """Whether the family signs its reasoning and rejects a block it did not sign.

    Earlier reasoning with no signature of the family's goes back as `<think>`
    text.
    """

    response_schema: Literal["output_config", "text_format"] | None = None
    """Where a response schema goes.

    `output_config`: Claude's `output_config.format`, in the additional model
    request fields. `text_format`: Converse's own `outputConfig.textFormat`.
    None if the family has no structured output.
    """

    top_k: Literal["top_k", "inference_config"] = "top_k"
    """Where `top_k` goes in the additional model request fields."""

    sampling_params: bool = True
    """Whether the family takes `temperature`, `top_p` and `top_k`."""

    stop_seqs: bool = True
    """Whether the family takes stop sequences."""


_NO_EFFORT_SETTING = NoEffort(
    "bedrock model '{model}': the bedrock provider has no 'reasoning_effort' "
    "setting for this model's family, so it is ignored and the model's "
    "default applies. If the model id doesn't name its family (an inference "
    "profile ARN, for example), register its family with "
    "set_model_info('{model}', ModelInfo(family=...))."
)

UNRECOGNIZED = BedrockFamily(_NO_EFFORT_SETTING)
"""A family the provider knows nothing about: every setting at its default."""

# GPT-OSS reasons, and Bedrock's own default of 4,096 tokens stops it before
# it answers. The models accept 128,000 or more. Converse rejects
# `stopSequences` for all of them, the safeguard models included.
GPT_OSS = BedrockFamily(EffortField(), max_tokens=64_000, stop_seqs=False)
# GPT reasons by default. With no limit sent, as on the `openai` provider,
# Bedrock lets it run to its maximum. A 30,000-token response took about 220s
# in testing, so the 128,000-token maximum would take about 940s.
# Converse rejects `temperature`, `topP` and `stopSequences` for every GPT
# model at any effort. GPT-5.6 and later reject `top_k`; GPT-5.4 and 5.5
# ignore it, as they do any field they don't know.
GPT = BedrockFamily(
    GPTReasoning(), read_timeout=1800, sampling_params=False, stop_seqs=False
)

# Claude writes about 90 tokens per second, so a request for 4,096 tokens or
# fewer finishes inside botocore's 60s default, and a hung one fails sooner.
# AWS recommends 3,600s for longer Claude requests. Claude's default
# `max_tokens` comes from the release (`max_tokens_for_config`).
CLAUDE = BedrockFamily(
    ClaudeThinking(),
    read_timeout=60,
    long_read_timeout=3600,
    prompt_cache=True,
    cache_tools=True,
    unsigned_reasoning_as_text=True,
    response_schema="output_config",
)
CLAUDE_WITHOUT_PROMPT_CACHE = replace(CLAUDE, prompt_cache=False)

# Bedrock's own default for Nova is 1,000 to 2,000 tokens. The first Nova
# models can output no more than 10,000, so that is the default for a Nova
# name that doesn't say which it is (a prompt router, for example).
NOVA = BedrockFamily(
    NovaReasoningConfig(),
    max_tokens=10_000,
    prompt_cache=True,
    top_k="inference_config",
)
# the first Nova models don't reason
NOVA_1 = replace(
    NOVA,
    effort=NoEffort(
        "bedrock model '{model}' does not support 'reasoning_effort'; ignoring it.",
        honors_none=True,
    ),
)
# Nova 2 reasons, and used 16,000 tokens at `medium` effort in testing. Nova 2
# Lite accepts 65,535.
NOVA_2 = replace(NOVA, max_tokens=32_000)

# Ergo always reasons. With no limit sent, Bedrock applies the model's
# 131,072-token maximum. A response of that size took about 300s in testing.
ERGO = BedrockFamily(
    NoEffort(
        "bedrock model '{model}' does not support 'reasoning_effort' over the "
        "Converse API; ignoring it."
    ),
    response_schema="text_format",
)

LLAMA_3 = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=4096)
# the 8B and 70B Llama 3 models can output no more than 2,048 tokens
LLAMA_3_8B_70B = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=2048)
# Bedrock accepts 8,192 for Llama 3.1 8B and 70B and Llama 3.3 70B
LLAMA_3_1_AND_3_3 = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=8192)
# Mistral Large 2402 and 2407 can output no more than 8,192 tokens. Other
# Mistral Large names keep that limit: one may name a 2024 model, or Mistral
# Large 3 registered under a name its own rule doesn't match.
MISTRAL_LARGE = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=8192)
# Mistral Large 3 accepts 262,144. Requests are not streamed by default, so
# an uncapped answer can pass the read timeout and be sent again. AWS's model
# card lists 32K.
MISTRAL_LARGE_3 = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=32_768)
# AWS documents a default of 512 tokens for Llama 4, Mistral 7B and Mixtral,
# and of 16 for Writer Palmyra X4 and X5. None could be tested, so each is
# sent the most it can output.
LLAMA_4 = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=8192)
MISTRAL_7B = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=8192)
MIXTRAL = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=4096)
WRITER_PALMYRA = BedrockFamily(_NO_EFFORT_SETTING, max_tokens=8192)

# Claude models AWS documents as not supporting Converse prompt caching. Every
# other Claude is assumed to support it, so a new release keeps caching
# without a change here.
_CLAUDE_WITHOUT_PROMPT_CACHE = (
    # Bedrock spells Claude 2 `claude-v2` / `claude-v2:1`; the native anthropic
    # provider's list uses the `claude-2` form, so match both.
    "claude-2",
    "claude-v2",
    "claude-instant",
    "claude-3-sonnet",
    "claude-3-haiku",
    "claude-3-opus",
    # only the 20241022 (v2) 3.5 sonnet supports caching, not the 20240620 v1
    "claude-3-5-sonnet-20240620",
)
_NOVA_1 = re.compile(r"(?:^|[./])amazon\.nova-(?:micro|lite|pro|premier)-v1(?::|$)")
_LLAMA_3_8B_70B = ("llama3-70", "llama3-8", "llama-3-70", "llama-3-8")
_LLAMA_3_1_AND_3_3 = re.compile(r"llama-?3[-.](?:1-(?:8|70)b|3-70b)")
_MISTRAL_LARGE_3 = re.compile(r"mistral-large-(?:3|2512)")


def bedrock_family(name: str) -> BedrockFamily:
    """The family a model name belongs to. The first match wins."""
    name = name.lower()
    if "gpt-oss" in name:
        return GPT_OSS
    # Bedrock serves GPT-5.4 and later
    if (openai_gpt_version(name) or (0, 0)) >= (5, 4):
        return GPT
    if "claude" in name:
        if any(model in name for model in _CLAUDE_WITHOUT_PROMPT_CACHE):
            return CLAUDE_WITHOUT_PROMPT_CACHE
        return CLAUDE
    if "amazon.ergo" in name or "amazon/ergo" in name:
        return ERGO
    if "nova" in name:
        if _NOVA_1.search(name):
            return NOVA_1
        return NOVA_2 if "nova-2-" in name else NOVA
    if any(model in name for model in _LLAMA_3_8B_70B):
        return LLAMA_3_8B_70B
    if _LLAMA_3_1_AND_3_3.search(name):
        return LLAMA_3_1_AND_3_3
    if "llama3" in name or "llama-3" in name:
        return LLAMA_3
    if "llama4" in name or "llama-4" in name:
        return LLAMA_4
    if _MISTRAL_LARGE_3.search(name):
        return MISTRAL_LARGE_3
    if "mistral-large" in name:
        return MISTRAL_LARGE
    if "mistral-7b" in name:
        return MISTRAL_7B
    if "mixtral" in name:
        return MIXTRAL
    if "palmyra-x4" in name or "palmyra-x5" in name:
        return WRITER_PALMYRA
    return UNRECOGNIZED
