"""Tests for OpenAIAPI model-name feature detection, focused on is_latest().

is_latest() recognizes OpenAI predeployment/codename models (names matching no
known family) as the current frontier, mirroring the Anthropic provider's
unlisted releases. Folding it into is_gpt_5()/is_gpt_5_plus() means a codename
gets full frontier behavior (responses API, reasoning options, etc.).
"""

import pytest

from inspect_ai.model._openai import is_latest_model
from inspect_ai.model._openai_models import (
    always_reasons_model,
    is_gpt_5_model,
    is_gpt_5_plus_model,
    is_gpt_6_model,
    openai_gpt_version,
)
from inspect_ai.model._providers.openai import OpenAIAPI


def _api(model_name: str) -> OpenAIAPI:
    return OpenAIAPI(model_name=model_name, api_key="test-key")


# Known families and non-generative models must NOT be treated as latest.
KNOWN_MODELS = [
    "gpt-4o",
    "gpt-4o-mini",
    "gpt-4.1",
    "chatgpt-4o-latest",
    "gpt-oss-120b",
    "gpt-5",
    "gpt-5-mini",
    "gpt-5.5",
    "gpt-5.6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-5-chat",
    "o1",
    "o1-preview",
    "o3-mini",
    "o4-mini",
    "o3-deep-research",
    "codex-mini",
]

NON_GENERATIVE_MODELS = [
    "text-embedding-3-large",
    "whisper-1",
    "dall-e-3",
    "tts-1",
    "omni-moderation-latest",
    "gpt-image-1",
]

# Codename / predeployment names matching no known family.
CODENAME_MODELS = [
    "foo-bar-22",
    "jellyfish",
    "bluejay-preview",
    "summit-2026",
]


@pytest.mark.parametrize("model_name", KNOWN_MODELS + NON_GENERATIVE_MODELS)
def test_known_models_not_latest(model_name: str) -> None:
    assert _api(model_name).is_latest() is False


@pytest.mark.parametrize("model_name", CODENAME_MODELS)
def test_codename_models_are_latest(model_name: str) -> None:
    api = _api(model_name)
    assert api.is_latest() is True
    # folded into the GPT-5 predicates ("gpt-5 or greater")
    assert api.is_gpt_5() is True
    assert api.is_gpt_5_plus() is True
    # frontier behavior follows automatically
    assert api.has_reasoning_options() is True
    assert api.responses_api is True
    # codename has no "-pro"/"-chat" substring
    assert api.is_gpt_5_pro() is False
    assert api.is_gpt_5_chat() is False


@pytest.mark.parametrize("model_name", CODENAME_MODELS)
def test_codename_aliases_to_frontier_context_window(model_name: str) -> None:
    # input_tokens_name() aliases to the current frontier so the context window
    # resolves correctly instead of falling back to the 128K default.
    assert _api(model_name).input_tokens_name() == "openai/gpt-6-astra"


def test_known_model_input_tokens_name_unchanged() -> None:
    assert _api("gpt-4o").input_tokens_name() == "openai/gpt-4o"


def test_latest_scoped_to_direct_openai() -> None:
    # azure/bedrock-hosted models use customer deployment names / fixed catalogs,
    # so the residual detector must not fire for them.
    api = _api("foo-bar-22")
    assert api.is_latest() is True
    api.service = "azure"
    assert api.is_latest() is False
    api.service = "bedrock"
    assert api.is_latest() is False


def test_is_latest_model_helper_handles_bedrock_prefix() -> None:
    # api_model_name() prepends "openai." for bedrock; the string helper strips it
    assert is_latest_model("openai.foo-bar-22") is True
    assert is_latest_model("openai.gpt-5.5") is False


# -- GPT-6 (gpt-6-astra, gpt-6-sol, gpt-6-luna, gpt-6.1-sol, gpt-6.1-terra,
# gpt-6.2-astra, gpt-6.2-sol, gpt-6.3-astra) --
#
# Family detection is version-based ("gpt-5 or greater"), so a new major version
# inherits frontier behavior without a code change per release.

# gpt-7 does not exist; it guards that the next major version needs no code change
GPT_6_MODELS = [
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.3-astra",
    "gpt-6",
    "GPT-6-Astra",
    "gpt-7",
]


@pytest.mark.parametrize("model_name", GPT_6_MODELS)
def test_gpt_6_models_are_frontier(model_name: str) -> None:
    api = _api(model_name)
    assert api.is_latest() is False
    assert api.is_gpt_5() is True
    assert api.is_gpt_5_plus() is True
    assert is_gpt_6_model(model_name) is True
    assert api.has_reasoning_options() is True
    assert api.responses_api is True
    assert api.top_reasoning_effort() == "max"
    assert api.bedrock_mantle_path() == "openai/v1"
    assert api.is_gpt_5_pro() is False
    assert api.is_gpt_5_chat() is False


@pytest.mark.parametrize(
    "model_name",
    [
        "gpt-5",
        "gpt-5.6-sol",
        "gpt-4o",
        "chatgpt-4o-latest",
        "o3",
        "computer-use-preview",
    ],
)
def test_pre_gpt_6_models_are_not_gpt_6(model_name: str) -> None:
    assert is_gpt_6_model(model_name) is False


def test_gpt_5_helpers_are_version_based() -> None:
    assert is_gpt_5_model("gpt-6-astra") is True
    assert is_gpt_5_model("openai.gpt-6-astra") is True  # bedrock api_model_name
    assert is_gpt_5_model("my-gpt-6-deployment") is True  # azure deployment name
    assert is_gpt_5_model("gpt-4o") is False
    assert is_gpt_5_model("chatgpt-4o-latest") is False
    assert is_gpt_5_model("gpt-oss-120b") is False
    # azure's dot-less gpt-3.5 deployment names must not parse as major 35
    assert is_gpt_5_model("gpt-35-turbo") is False
    assert is_gpt_5_model("gpt-35-turbo-16k") is False
    assert is_gpt_5_plus_model("gpt-35-turbo") is False
    assert is_gpt_6_model("gpt-35-turbo") is False
    assert _api("gpt-35-turbo").is_gpt_5() is False
    assert is_gpt_5_plus_model("gpt-5") is False
    assert is_gpt_5_plus_model("gpt-5.1") is True
    assert is_gpt_5_plus_model("gpt-6") is True
    assert is_gpt_6_model("gpt-5.6-sol") is False
    assert is_gpt_6_model("gpt-6-astra") is True
    assert is_gpt_6_model("gpt-6-sol") is True
    assert is_gpt_6_model("gpt-6-luna") is True
    assert is_gpt_6_model("gpt-6.1-sol") is True
    assert openai_gpt_version("gpt-6.1-sol") == (6, 1)
    assert openai_gpt_version("openai.gpt-6.1-sol") == (6, 1)
    assert is_gpt_6_model("gpt-6.1-terra") is True
    assert openai_gpt_version("gpt-6.1-terra") == (6, 1)
    assert is_gpt_6_model("gpt-6.2-astra") is True
    assert openai_gpt_version("gpt-6.2-astra") == (6, 2)
    assert is_gpt_6_model("gpt-6.2-sol") is True
    assert openai_gpt_version("gpt-6.2-sol") == (6, 2)
    assert is_gpt_6_model("gpt-6.3-astra") is True
    assert openai_gpt_version("gpt-6.3-astra") == (6, 3)


# -- always_reasons_model: o-series, gpt-5.0, `-pro` models, GPT-6 Astra, GPT-6.1 Sol, GPT-6.2
# Astra, GPT-6.2 Sol, and GPT-6.3 Astra can't turn reasoning off with `none`; GPT-6 Sol, Luna,
# and GPT-6.1 Terra can. OpenAIAPI / ModelInfo
# .always_reasons() delegate to it (covered in tests/model/test_reasoning_effort.py) --


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("o3", True),
        ("o4-mini", True),
        ("gpt-5", True),
        ("gpt-5-mini", True),
        ("gpt-5.1", False),
        ("gpt-4o", False),
        ("computer-use-preview", False),
        ("gpt-6-astra", True),
        ("GPT-6-Astra", True),
        ("openai.gpt-6-astra", True),  # bedrock api_model_name prefix
        ("my-gpt-6-astra-deployment", True),  # azure deployment name
        ("gpt-6-sol", False),
        ("gpt-6-luna", False),
        ("GPT-6-Sol", False),
        ("openai.gpt-6-luna", False),
        ("my-gpt-6-sol-deployment", False),
        ("gpt-6.1-sol", True),
        ("GPT-6.1-Sol", True),
        ("openai.gpt-6.1-sol", True),  # bedrock api_model_name prefix
        ("my-gpt-6.1-sol-deployment", True),  # azure deployment name
        ("gpt-6.1-terra", False),
        ("openai.gpt-6.1-terra", False),
        ("my-gpt-6.1-terra-deployment", False),
        ("gpt-6.2-astra", True),
        ("GPT-6.2-Astra", True),
        ("openai.gpt-6.2-astra", True),  # bedrock api_model_name prefix
        ("my-gpt-6.2-astra-deployment", True),  # azure deployment name
        ("gpt-6.2-sol", True),
        ("openai.gpt-6.2-sol", True),
        ("my-gpt-6.2-sol-deployment", True),
        ("gpt-6.3-astra", True),
        ("GPT-6.3-Astra", True),
        ("openai.gpt-6.3-astra", True),  # bedrock api_model_name prefix
        ("my-gpt-6.3-astra-deployment", True),  # azure deployment name
        ("gpt-6", False),
        ("gpt-7", False),
        ("gpt-5.6-sol", False),
        ("gpt-5.6-luna", False),
        ("gpt-5-pro", True),
        ("gpt-5.2-pro", True),
        ("gpt-5.4-pro", True),
        ("gpt-5.5-pro", True),
        ("gpt-5.4-pro-2026-03-05", True),
        ("gpt-5.4-prod", False),  # a deployment label, not the Pro model
        ("my-gpt-5.4-production", False),
        ("team-pro-gpt-5.4", False),
        ("ft:gpt-5.4:acme-pro:x:1", False),
    ],
)
def test_always_reasons_model_helper(model_name: str, expected: bool) -> None:
    assert always_reasons_model(model_name) is expected


@pytest.mark.parametrize("model_name", CODENAME_MODELS)
def test_codename_models_do_not_always_reason(model_name: str) -> None:
    # whether a codename rejects sampling params is unknown, so codenames keep
    # the gpt-5.x behavior (`none` effort re-enables sampling params)
    assert _api(model_name).always_reasons() is False


def test_gpt_6_input_tokens_name_unchanged() -> None:
    assert _api("gpt-6-astra").input_tokens_name() == "openai/gpt-6-astra"
