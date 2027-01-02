"""Tests for shared reasoning_effort utilities and per-provider mapping/clamping.

Covers:
- Unit tests for `effort_to_reasoning_tokens`,
  `clamp_reasoning_effort_to_low_medium_high`, and
  `clamp_reasoning_effort_to_minimal_low_medium_high` in `_reasoning.py`.
- Bridge tests: passing `reasoning_effort` to pre-4.6 Claude / Gemini 2.5 should
  produce a `budget_tokens` / `thinking_budget` via the fixed-table translation.
- Clamp tests: Groq/Ollama/SageMaker/SambaNova/Together should map extended
  effort values (`minimal`/`xhigh`/`max`) down to the `low`/`medium`/`high` tier;
  Ollama passes `none` through (turns thinking off); Perplexity's Agent API
  takes every effort value as given.
- Fireworks is model-conditional (superset schema): `minimal`->`low` on all
  models; `none` is dropped and `xhigh`/`max` clamped to `high` only for gpt-oss and
  MiniMax M2 (which reject them), while other models (deepseek/glm/kimi and MiniMax
  M3) accept and pass through `none`/`xhigh`/`max`.
- OpenRouter: reasoning effort values, including `max`, pass through unchanged.
- OpenAI-compatible providers: `supports_max_reasoning_effort()` recognizes OpenAI
  families by default and a subclass's override reaches the Responses request.
"""

import logging
from typing import Literal

import pytest
from google.genai.types import ThinkingLevel

from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._providers._claude import Adaptive, Budget, Unset
from inspect_ai.model._providers.anthropic import AnthropicAPI
from inspect_ai.model._providers.google import GoogleGenAIAPI
from inspect_ai.model._providers.openrouter import OpenRouterAPI
from inspect_ai.model._reasoning import (
    clamp_reasoning_effort_to_low_medium_high,
    clamp_reasoning_effort_to_minimal_low_medium_high,
    effort_to_reasoning_tokens,
)

# -- _reasoning.py unit tests --


@pytest.mark.parametrize(
    "effort,expected",
    [
        (None, None),
        ("none", None),
        ("minimal", 2048),
        ("low", 4096),
        ("medium", 10000),
        ("high", 16000),
        ("xhigh", 32000),
        ("max", 32000),
    ],
)
def test_effort_to_reasoning_tokens(effort, expected):
    assert effort_to_reasoning_tokens(effort) == expected


@pytest.mark.parametrize(
    "effort,expected",
    [
        (None, None),
        ("none", None),
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_clamp_reasoning_effort_to_low_medium_high(effort, expected):
    assert clamp_reasoning_effort_to_low_medium_high(effort) == expected


@pytest.mark.parametrize(
    "effort,expected",
    [
        (None, None),
        ("none", None),
        ("minimal", "minimal"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_clamp_reasoning_effort_to_minimal_low_medium_high(effort, expected):
    assert clamp_reasoning_effort_to_minimal_low_medium_high(effort) == expected


# -- Anthropic bridge: pre-4.6 Claude with reasoning_effort only --


@pytest.mark.parametrize(
    "effort,expected_budget",
    [
        ("minimal", 2048),
        ("low", 4096),
        ("medium", 10000),
        ("high", 16000),
        ("xhigh", 32000),
        ("max", 32000),
    ],
)
def test_anthropic_effort_bridge_pre_4_6(effort, expected_budget):
    """Pre-4.6 Claude with reasoning_effort but no reasoning_tokens.

    Should use the fixed-table translation for budget_tokens.
    """
    api = AnthropicAPI(model_name="claude-sonnet-4-5", api_key="test-key")
    # the effort becomes a budget even though reasoning_tokens is unset
    assert api.thinking(GenerateConfig(reasoning_effort=effort)) == Budget(
        expected_budget
    )
    # the budget should flow into the thinking param
    params, _extra_body, _headers, _betas = api.completion_config(
        GenerateConfig(reasoning_effort=effort, max_tokens=64000)
    )
    assert params["thinking"]["type"] == "enabled"
    assert params["thinking"]["budget_tokens"] == expected_budget


def test_anthropic_effort_none_does_not_trigger_thinking():
    api = AnthropicAPI(model_name="claude-sonnet-4-5", api_key="test-key")
    assert api.thinking(GenerateConfig(reasoning_effort="none")) == Unset()


def test_anthropic_explicit_reasoning_tokens_wins_over_effort():
    api = AnthropicAPI(model_name="claude-sonnet-4-5", api_key="test-key")
    cfg = GenerateConfig(reasoning_effort="high", reasoning_tokens=2048)
    assert api.thinking(cfg) == Budget(2048)


def test_anthropic_frontier_does_not_use_bridge():
    """Claude 4.6 / 4.7 use adaptive thinking with effort, not budget_tokens."""
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    assert api.thinking(GenerateConfig(reasoning_effort="high")) == Adaptive("high")


def test_anthropic_claude_4_6_still_honors_reasoning_tokens():
    """Claude 4.6 still accepts `budget_tokens` (deprecated), so honor it."""
    api = AnthropicAPI(model_name="claude-opus-4-6", api_key="test-key")
    cfg = GenerateConfig(reasoning_tokens=2048)
    assert api.thinking(cfg) == Budget(2048)


@pytest.mark.parametrize(
    "model_name", ["claude-opus-4-7", "claude-opus-4-8", "claude-fable-5"]
)
def test_anthropic_reasoning_tokens_errors_on_4_7_plus(model_name):
    """Claude 4.7+ / Claude 5 removed `budget_tokens`; reasoning_tokens errors.

    Sending `{type: "enabled", budget_tokens}` to these models 400s, so Inspect
    fails fast with an actionable error pointing at `reasoning_effort` rather
    than emitting a request the API rejects.
    """
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    cfg = GenerateConfig(reasoning_tokens=2048, max_tokens=64000)
    with pytest.raises(PrerequisiteError, match="reasoning_tokens"):
        api.completion_config(cfg)


def test_anthropic_reasoning_effort_supported_on_claude_5():
    """`reasoning_effort` is the supported control on Claude 5 (no error)."""
    api = AnthropicAPI(model_name="claude-fable-5", api_key="test-key")
    params, _extra_body, _headers, _betas = api.completion_config(
        GenerateConfig(reasoning_effort="high", max_tokens=64000)
    )
    assert params["thinking"]["type"] == "adaptive"
    assert params["output_config"]["effort"] == "high"


# -- Google Gemini 2.5 bridge --


def _google_api(model_name: str) -> GoogleGenAIAPI:
    vertex = model_name.startswith("vertex/")
    return GoogleGenAIAPI(
        model_name=model_name,
        base_url=None,
        api_key="test-key",
        project="test-project" if vertex else None,
        location="us-central1" if vertex else None,
    )


@pytest.mark.parametrize(
    "model_name,effort,expected_budget",
    [
        ("gemini-2.5-flash", "minimal", 2048),
        ("gemini-2.5-flash", "low", 4096),
        ("gemini-2.5-flash", "medium", 10000),
        ("gemini-2.5-flash", "high", 16000),
        # capped at the model's maximum budget
        ("gemini-2.5-flash", "xhigh", 24576),
        ("gemini-2.5-flash", "max", 24576),
        ("gemini-2.5-flash-lite", "max", 24576),
        ("gemini-2.5-pro", "xhigh", 32000),
        ("gemini-2.5-pro", "max", 32000),
    ],
)
def test_google_gemini_2_5_effort_bridge(model_name, effort, expected_budget):
    api = _google_api(model_name)
    thinking_config = api.chat_thinking_config(GenerateConfig(reasoning_effort=effort))
    assert thinking_config is not None
    assert thinking_config.thinking_budget == expected_budget


def test_google_gemini_2_5_reasoning_tokens_wins_over_effort():
    api = _google_api("gemini-2.5-flash")
    cfg = GenerateConfig(reasoning_effort="high", reasoning_tokens=1024)
    thinking_config = api.chat_thinking_config(cfg)
    assert thinking_config is not None
    assert thinking_config.thinking_budget == 1024


@pytest.mark.parametrize(
    "model_name,expected_level",
    [
        ("gemini-3.6-flash", ThinkingLevel.MINIMAL),
        ("gemini-3.5-flash-lite", ThinkingLevel.MINIMAL),
        ("gemini-3.7-flash", ThinkingLevel.LOW),
        ("gemini-3.8-flash", ThinkingLevel.LOW),
        ("gemini-3.1-pro-preview", ThinkingLevel.LOW),
        ("gemini-4-argon", ThinkingLevel.LOW),
        ("gemini-4-carbon", ThinkingLevel.LOW),
        ("gemini-4-hydrogen", ThinkingLevel.LOW),
        ("gemini-4-neon", ThinkingLevel.LOW),
        ("gemini-helium", ThinkingLevel.MINIMAL),
        ("gemini-4-helium", ThinkingLevel.MINIMAL),
    ],
)
def test_google_gemini_3_minimal_effort(
    model_name: str,
    expected_level: ThinkingLevel,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Minimal maps to MINIMAL only where the API accepts it (3.7+ Flash, Gemini 4 reject it)."""
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    api = _google_api(model_name)
    with caplog.at_level(logging.WARNING):
        thinking_config = api.chat_thinking_config(
            GenerateConfig(reasoning_effort="minimal")
        )
    assert thinking_config is not None
    assert thinking_config.thinking_level == expected_level
    assert thinking_config.thinking_budget is None
    downgraded = expected_level is ThinkingLevel.LOW
    assert ("does not support minimal thinking" in caplog.text) is downgraded


@pytest.mark.parametrize("effort", ["xhigh", "max"])
@pytest.mark.parametrize(
    "model_name,expected_level",
    [
        ("gemini-4-hydrogen", ThinkingLevel.XHIGH),
        ("gemini-helium", ThinkingLevel.XHIGH),
        ("gemini-4-helium", ThinkingLevel.XHIGH),
        ("gemini-4-example", ThinkingLevel.XHIGH),
        ("gemini-5-example", ThinkingLevel.XHIGH),
        ("gemini-example-preview", ThinkingLevel.XHIGH),
        ("nimbus-preview", ThinkingLevel.XHIGH),
        ("gemini-3-pro", ThinkingLevel.HIGH),
        ("gemini-3.8-flash", ThinkingLevel.HIGH),
        ("gemini-4-argon", ThinkingLevel.HIGH),
        ("gemini-4-carbon", ThinkingLevel.HIGH),
        ("gemini-flash-latest", ThinkingLevel.HIGH),
        ("gemini-nano-banana-3", ThinkingLevel.HIGH),
    ],
)
def test_google_gemini_3_xhigh_effort(
    model_name: str,
    effort: Literal["xhigh", "max"],
    expected_level: ThinkingLevel,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    api = _google_api(model_name)
    with caplog.at_level(logging.WARNING):
        thinking_config = api.chat_thinking_config(
            GenerateConfig(reasoning_effort=effort)
        )
    assert thinking_config is not None
    assert thinking_config.thinking_level == expected_level
    warned = [r.getMessage() for r in caplog.records]
    assert warned == (
        [f"Inspect maps xhigh and max to high for model {model_name}."]
        if expected_level is ThinkingLevel.HIGH
        else []
    )


@pytest.mark.parametrize("efforts", [("xhigh", "max"), ("max", "xhigh")])
def test_google_xhigh_lowered_warns_once_per_model(
    efforts: tuple[Literal["xhigh", "max"], ...],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    with caplog.at_level(logging.WARNING):
        for model_name in ("gemini-4-carbon", "gemini-4-argon", "gemini-4-carbon"):
            for effort in efforts:
                _google_api(model_name).chat_thinking_config(
                    GenerateConfig(reasoning_effort=effort)
                )
    assert [r.getMessage() for r in caplog.records] == [
        "Inspect maps xhigh and max to high for model gemini-4-carbon.",
        "Inspect maps xhigh and max to high for model gemini-4-argon.",
    ]


def test_google_gemini_3_uses_thinking_level_not_bridge():
    """Gemini 3+ uses thinking_level directly, not the token bridge."""
    api = _google_api("gemini-3.1-pro-preview")
    thinking_config = api.chat_thinking_config(
        GenerateConfig(reasoning_effort="medium")
    )
    assert thinking_config is not None
    # thinking_level is set, thinking_budget is not
    assert thinking_config.thinking_level is not None
    assert thinking_config.thinking_budget is None


@pytest.mark.parametrize(
    "model_name,effort,expected_level",
    [
        (model_name, effort, level)
        for model_name in ["gemini-4-argon", "gemini-4-carbon"]
        for effort, level in [
            ("low", ThinkingLevel.LOW),
            ("medium", ThinkingLevel.MEDIUM),
            ("high", ThinkingLevel.HIGH),
            ("xhigh", ThinkingLevel.HIGH),
            ("max", ThinkingLevel.HIGH),
        ]
    ]
    + [
        (model_name, effort, level)
        for model_name in [
            "gemini-4-hydrogen",
            "gemini-4-neon",
            "gemini-helium",
            "gemini-4-helium",
        ]
        for effort, level in [
            ("low", ThinkingLevel.LOW),
            ("medium", ThinkingLevel.MEDIUM),
            ("high", ThinkingLevel.HIGH),
            ("xhigh", ThinkingLevel.XHIGH),
            ("max", ThinkingLevel.XHIGH),
        ]
    ],
)
def test_google_gemini_4_thinking_level(
    model_name: str,
    effort: Literal["low", "medium", "high", "xhigh", "max"],
    expected_level: ThinkingLevel,
) -> None:
    thinking_config = _google_api(model_name).chat_thinking_config(
        GenerateConfig(reasoning_effort=effort)
    )
    assert thinking_config is not None
    assert thinking_config.thinking_level == expected_level
    assert thinking_config.thinking_budget is None


@pytest.mark.parametrize(
    "model_name,thinking_only",
    [
        ("gemini-4-argon", False),
        (
            "vertex/projects/my-project/locations/us-central1/publishers/google/models/gemini-4-argon",
            False,
        ),
        ("gemini-4-carbon", False),
        ("gemini-4-hydrogen", True),
        (
            "vertex/projects/my-project/locations/us-central1/publishers/google/models/gemini-4-hydrogen",
            True,
        ),
        ("gemini-4-neon", True),
        (
            "vertex/projects/my-project/locations/us-central1/publishers/google/models/gemini-4-neon",
            True,
        ),
        ("gemini-helium", True),
        (
            "vertex/projects/my-project/locations/us-central1/publishers/google/models/gemini-helium",
            True,
        ),
        ("gemini-4-helium", True),
        (
            "vertex/projects/my-project/locations/us-central1/publishers/google/models/gemini-4-helium",
            True,
        ),
        ("gemini-3.8-flash", False),
        ("gemini-3.1-pro-preview", True),
        ("gemini-4-pro", True),
    ],
)
def test_google_reasoning_effort_none(
    model_name: str,
    thinking_only: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`none` disables thinking except on Pro models, Hydrogen, Neon and Helium, which warn instead."""
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    api = _google_api(model_name)
    with caplog.at_level(logging.WARNING):
        thinking_config = api.chat_thinking_config(
            GenerateConfig(reasoning_effort="none")
        )
    assert thinking_config is not None
    if thinking_only:
        assert thinking_config.thinking_budget is None
        assert "Thinking cannot be disabled" in caplog.text
    else:
        assert thinking_config.thinking_budget == 0
        assert "Thinking cannot be disabled" not in caplog.text


@pytest.mark.parametrize(
    "config",
    [GenerateConfig(reasoning_effort="none"), GenerateConfig(reasoning_tokens=0)],
)
@pytest.mark.parametrize(
    "model_name,expected_budget,expected_level",
    [
        ("gemini-3.5-flash-lite", None, ThinkingLevel.MINIMAL),
        (
            "vertex/projects/my-project/locations/us-central1/publishers/google/models/gemini-3.5-flash-lite",
            None,
            ThinkingLevel.MINIMAL,
        ),
        ("gemini-3.5-flash", 0, None),
        ("gemini-3.1-flash-lite", 0, None),
        (
            "vertex/projects/gemini-3.5-flash-lite/locations/us-central1/publishers/google/models/gemini-3.5-flash",
            0,
            None,
        ),
    ],
)
def test_google_disable_thinking_flash(
    model_name: str,
    config: GenerateConfig,
    expected_budget: int | None,
    expected_level: ThinkingLevel | None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini 3.5 Flash-Lite rejects a zero thinking budget."""
    monkeypatch.setattr("inspect_ai._util.logger._warned", [])
    api = _google_api(model_name)
    with caplog.at_level(logging.WARNING):
        thinking_config = api.chat_thinking_config(config)
        api.chat_thinking_config(config)
    assert thinking_config is not None
    assert thinking_config.include_thoughts is False
    assert thinking_config.thinking_budget == expected_budget
    assert thinking_config.thinking_level == expected_level
    if expected_level is ThinkingLevel.MINIMAL:
        assert len(caplog.records) == 1
        assert "minimal" in caplog.text.lower()
    else:
        assert caplog.records == []


# -- Groq / Ollama / SageMaker / SambaNova / Together clamping --


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_groq_clamps_extended_effort_values(effort, expected):
    from inspect_ai.model._providers.groq import GroqAPI

    api = GroqAPI(model_name="qwen-3-32b", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort))
    assert params.get("reasoning_effort") == expected


def test_groq_effort_none_omitted():
    from inspect_ai.model._providers.groq import GroqAPI

    api = GroqAPI(model_name="qwen-3-32b", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort="none"))
    assert "reasoning_effort" not in params


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_ollama_clamps_extended_effort_values(effort, expected):
    from inspect_ai.model._providers.ollama import OllamaAPI

    api = OllamaAPI(model_name="qwen3:8b")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort), tools=False)
    assert params["extra_body"]["reasoning"] == {"effort": expected}


def test_ollama_effort_none_sent():
    from inspect_ai.model._providers.ollama import OllamaAPI

    api = OllamaAPI(model_name="qwen3:8b")
    params = api.completion_params(GenerateConfig(reasoning_effort="none"), tools=False)
    assert params["extra_body"]["reasoning"] == {"effort": "none"}


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_sambanova_clamps_extended_effort_values(effort, expected):
    from inspect_ai.model._providers.sambanova import SambaNovaAPI

    api = SambaNovaAPI(model_name="gpt-oss-120b", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort), tools=False)
    assert params.get("reasoning_effort") == expected


def test_sambanova_effort_none_omitted():
    from inspect_ai.model._providers.sambanova import SambaNovaAPI

    api = SambaNovaAPI(model_name="gpt-oss-120b", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort="none"), tools=False)
    assert "reasoning_effort" not in params


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_together_clamps_extended_effort_values(effort, expected):
    from inspect_ai.model._providers.together import TogetherAIAPI

    api = TogetherAIAPI(model_name="openai/gpt-oss-120b", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort), tools=False)
    assert params.get("reasoning_effort") == expected


def test_together_effort_none_omitted():
    from inspect_ai.model._providers.together import TogetherAIAPI

    api = TogetherAIAPI(model_name="openai/gpt-oss-120b", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort="none"), tools=False)
    assert "reasoning_effort" not in params


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "max"),
    ],
)
def test_together_frontier_model_preserves_xhigh_max(effort, expected):
    from inspect_ai.model._providers.together import TogetherAIAPI

    # Non-gpt-oss Together models (e.g. DeepSeek V4 Pro) accept xhigh/max, so only
    # `minimal` is clamped and the top-end values pass through.
    api = TogetherAIAPI(model_name="deepseek-ai/DeepSeek-V4-Pro", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort), tools=False)
    assert params.get("reasoning_effort") == expected


def test_together_frontier_model_effort_none_omitted():
    from inspect_ai.model._providers.together import TogetherAIAPI

    api = TogetherAIAPI(model_name="deepseek-ai/DeepSeek-V4-Pro", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort="none"), tools=False)
    assert "reasoning_effort" not in params


# -- Fireworks clamping (model-conditional: gpt-oss and MiniMax M2 accept only
#    low/medium/high; other models -- incl. MiniMax M3 -- accept none/xhigh/max) --


@pytest.mark.parametrize(
    "model_name",
    [
        "accounts/fireworks/models/gpt-oss-120b",
        "accounts/fireworks/models/minimax-m2p7",
    ],
)
@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_fireworks_low_medium_high_models_clamp_extended(model_name, effort, expected):
    from inspect_ai.model._providers.fireworks import FireworksAIAPI

    api = FireworksAIAPI(model_name=model_name, api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort), tools=False)
    assert params.get("reasoning_effort") == expected


@pytest.mark.parametrize(
    "model_name",
    [
        "accounts/fireworks/models/gpt-oss-120b",
        "accounts/fireworks/models/minimax-m2p7",
    ],
)
def test_fireworks_low_medium_high_models_omit_none(model_name):
    from inspect_ai.model._providers.fireworks import FireworksAIAPI

    # gpt-oss and MiniMax M2 reject `none`, so it is omitted (provider/model default).
    api = FireworksAIAPI(model_name=model_name, api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort="none"), tools=False)
    assert "reasoning_effort" not in params


@pytest.mark.parametrize(
    "model_name",
    [
        "accounts/fireworks/models/deepseek-v4-pro",
        "accounts/fireworks/models/minimax-m3",
    ],
)
@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "max"),
        ("none", "none"),
    ],
)
def test_fireworks_non_restrictive_models_preserve_extended(
    model_name, effort, expected
):
    from inspect_ai.model._providers.fireworks import FireworksAIAPI

    # DeepSeek and MiniMax M3 accept none/xhigh/max, so only `minimal` is clamped.
    api = FireworksAIAPI(model_name=model_name, api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort), tools=False)
    assert params.get("reasoning_effort") == expected


# -- Perplexity (the Agent API accepts every effort value) --


@pytest.mark.parametrize(
    "effort", ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
)
def test_perplexity_passes_effort_through(effort):
    from openai._types import NOT_GIVEN

    from inspect_ai.model._providers.openai_responses import (
        completion_params_responses,
    )
    from inspect_ai.model._providers.perplexity import PerplexityAPI

    api = PerplexityAPI(model_name="sonar", api_key="test-key")
    params = completion_params_responses(
        api.service_model_name(),
        model_info=api.responses_model_info(),
        config=GenerateConfig(reasoning_effort=effort),
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        tools=False,
        tool_params=[],
        has_computer_tool=False,
    )
    assert params["reasoning"]["effort"] == effort


# -- OpenAI Responses path max -> xhigh clamp --


def _openai_responses_params(effort, supports_max):
    from unittest.mock import MagicMock

    from openai._types import NOT_GIVEN

    from inspect_ai.model._providers.openai_responses import (
        completion_params_responses,
    )

    model_info = MagicMock()
    # Reasoning-capable model
    model_info.has_reasoning_options.return_value = True
    model_info.reasoning_only_fallback.return_value = False
    model_info.is_gpt.return_value = True
    model_info.is_gpt_5.return_value = True
    model_info.is_gpt_5_plus.return_value = True
    model_info.always_reasons.return_value = False
    model_info.is_gpt_5_pro.return_value = False
    model_info.is_gpt_5_chat.return_value = False
    model_info.is_o_series.return_value = False
    model_info.is_o1.return_value = False
    model_info.is_o3_mini.return_value = False
    model_info.is_deep_research.return_value = False
    model_info.is_codex.return_value = False
    model_info.is_latest.return_value = False
    model_info.top_reasoning_effort.return_value = "max" if supports_max else "xhigh"
    model_info.accepted_reasoning_effort.side_effect = lambda effort: effort
    model_info.reasons_by_default.return_value = False

    return completion_params_responses(
        "gpt-5",
        model_info=model_info,
        config=GenerateConfig(reasoning_effort=effort),
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        tools=False,
        tool_params=[],
        has_computer_tool=False,
    )


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "minimal"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "xhigh"),  # pre-5.6 models top out at xhigh
    ],
)
def test_openai_responses_max_clamped_to_xhigh(effort, expected):
    params = _openai_responses_params(effort, supports_max=False)
    assert params["reasoning"]["effort"] == expected


def test_openai_responses_max_passed_through_when_supported():
    params = _openai_responses_params("max", supports_max=True)
    assert params["reasoning"]["effort"] == "max"


_AZURE_URL = "https://test.openai.azure.com"


def _responses_params_for(model_name, config):
    from openai._types import NOT_GIVEN

    from inspect_ai.model._providers.openai import OpenAIAPI
    from inspect_ai.model._providers.openai_responses import (
        completion_params_responses,
    )

    api = OpenAIAPI(
        model_name=model_name,
        api_key="test-key",
        base_url=_AZURE_URL if model_name.startswith("azure/") else None,
    )
    return completion_params_responses(
        model_name,
        model_info=api,
        config=config,
        service_tier=None,
        prompt_cache_key=NOT_GIVEN,
        prompt_cache_retention=NOT_GIVEN,
        safety_identifier=NOT_GIVEN,
        responses_store=None,
        tools=False,
        tool_params=[],
        has_computer_tool=False,
    )


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("gpt-5.6", "max"),
        ("gpt-5.6-sol", "max"),
        ("gpt-5.5", "xhigh"),
        ("gpt-5.2", "xhigh"),
        # o-series, gpt-5.0 and gpt-5.1 top out at `high`
        ("gpt-5.1", "high"),
        ("gpt-5", "high"),
        ("gpt-5-mini", "high"),
        ("o3", "high"),
        # an Azure deployment name need not name its model
        ("azure/gpt-5.1", "xhigh"),
        ("azure/o3", "xhigh"),
        ("azure/gpt-5.6-sol", "max"),
        ("gpt-6-astra", "max"),
        ("gpt-6-sol", "max"),
        ("gpt-6-luna", "max"),
        ("gpt-6.1-sol", "max"),
        ("gpt-6.1-terra", "max"),
        ("gpt-6.2-astra", "max"),
        ("gpt-6.2-sol", "max"),
        ("gpt-6.3-astra", "max"),
    ],
)
def test_openai_responses_max_effort_by_model(model_name, expected):
    params = _responses_params_for(model_name, GenerateConfig(reasoning_effort="max"))
    assert params["reasoning"]["effort"] == expected


@pytest.mark.parametrize(
    "model_name,effort,expected",
    [
        ("gpt-5.1", "xhigh", "high"),
        ("o3", "xhigh", "high"),
        ("gpt-5.1", "high", "high"),
        ("gpt-5.1", "low", "low"),
        ("gpt-5.2", "xhigh", "xhigh"),
        ("gpt-5.6-sol", "xhigh", "xhigh"),
    ],
)
def test_openai_responses_effort_above_model_top(
    model_name: str, effort: Literal["low", "high", "xhigh"], expected: str
) -> None:
    params = _responses_params_for(model_name, GenerateConfig(reasoning_effort=effort))
    assert params["reasoning"]["effort"] == expected


@pytest.mark.parametrize(
    "model_name,effort,expected",
    [
        # from gpt-5.1 no model takes `minimal`
        ("gpt-5.1", "minimal", "low"),
        ("gpt-5.4-mini", "minimal", "low"),
        ("gpt-5.3-codex", "minimal", "low"),
        ("gpt-6-sol", "minimal", "low"),
        ("gpt-6.3-astra", "minimal", "low"),
        ("bedrock/gpt-5.5", "minimal", "low"),
        # a `-pro` model takes nothing below `medium`
        ("gpt-5.4-pro", "minimal", "medium"),
        ("gpt-5.5-pro", "low", "medium"),
        ("gpt-5.5-pro", "high", "high"),
        ("gpt-5.4-pro-2026-03-05", "low", "medium"),
        ("gpt-5.4-prod", "low", "low"),
        ("gpt-5.4", "none", "none"),
        ("gpt-6.1-terra", "none", "none"),
        # a model that always reasons does not take `none`
        ("gpt-6-astra", "none", None),
        ("gpt-6.2-sol-healthcare", "none", None),
        ("gpt-5.4-pro", "none", None),
        ("bedrock/gpt-6.2-sol", "none", None),
        ("gpt-5", "none", None),
        ("o3", "none", None),
        # sent as given: gpt-5.0, which takes `minimal`, and names that need
        # not name the model
        ("gpt-5", "minimal", "minimal"),
        ("azure/gpt-5.4", "minimal", "minimal"),
        ("azure/gpt-6-astra", "none", "none"),
        ("foo-bar-22", "minimal", "minimal"),
    ],
)
def test_openai_responses_effort_the_model_does_not_take(
    model_name: str,
    effort: Literal["none", "minimal", "low", "high"],
    expected: str | None,
) -> None:
    from unittest.mock import patch

    with patch("inspect_ai.model._openai_responses.warn_once") as mock_warn:
        params = _responses_params_for(
            model_name, GenerateConfig(reasoning_effort=effort)
        )

    assert params["reasoning"].get("effort") == expected
    # only leaving `none` out warns: the model reasons when asked not to
    ignored = [call for call in mock_warn.call_args_list if "ignored" in call.args[1]]
    assert len(ignored) == (1 if expected is None else 0)


def test_openai_responses_none_effort_for_a_model_with_no_reasoning_options() -> None:
    # gpt-5.0 `-chat` names are read as always reasoning but take no reasoning
    # options, so the only warning is that the options are ignored
    from unittest.mock import patch

    with patch("inspect_ai.model._openai_responses.warn_once") as mock_warn:
        params = _responses_params_for(
            "gpt-5-chat-latest", GenerateConfig(reasoning_effort="none")
        )

    assert "reasoning" not in params
    assert not mock_warn.called


# -- OpenAI Responses reasoning.mode (pro mode) --


# reasoning_mode is passed through for all models (the API accepts "pro"
# wherever it can be honored — gpt-5.6+ and legacy -pro models — and rejects
# it with a clear param-naming error otherwise)
@pytest.mark.parametrize("model_name", ["gpt-5.6-sol", "gpt-5.5", "gpt-5-pro"])
@pytest.mark.parametrize("mode", ["pro", "standard"])
def test_openai_responses_reasoning_mode_passed_through(model_name, mode):
    params = _responses_params_for(model_name, GenerateConfig(reasoning_mode=mode))
    assert params["reasoning"]["mode"] == mode


def test_openai_responses_reasoning_mode_omitted_by_default():
    params = _responses_params_for(
        "gpt-5.6-sol", GenerateConfig(reasoning_effort="low")
    )
    assert "mode" not in params["reasoning"]


def test_openai_responses_reasoning_mode_composes_with_effort():
    params = _responses_params_for(
        "gpt-5.6-sol", GenerateConfig(reasoning_mode="pro", reasoning_effort="high")
    )
    assert params["reasoning"]["mode"] == "pro"
    assert params["reasoning"]["effort"] == "high"


@pytest.mark.parametrize("model_name,sent", [("gpt-5.4", False), ("gpt-4.1", True)])
def test_openai_responses_pro_mode_drops_sampling_params(
    model_name: str, sent: bool
) -> None:
    # from gpt-5.1, pro mode reasons whatever the effort
    params = _responses_params_for(
        model_name,
        GenerateConfig(reasoning_mode="pro", reasoning_effort="none", top_p=0.9),
    )
    assert ("top_p" in params) is sent


def test_openai_responses_sampling_params_kept_before_gpt_5_1() -> None:
    # an effort does not make a model before gpt-5.1 reason, unless it always does
    params = _responses_params_for(
        "gpt-4.1", GenerateConfig(reasoning_effort="low", top_p=0.9)
    )
    assert params["top_p"] == 0.9


# -- OpenAI Responses `reasoning` object in extra_body --


def test_openai_responses_extra_body_reasoning_adds_unmodelled_fields():
    # e.g. attached by the agent bridge for a forwarded client request; `context`
    # has no GenerateConfig representation and is sent as given, while the
    # fields GenerateConfig models come from the config
    params = _responses_params_for(
        "gpt-5.6-sol",
        GenerateConfig(
            reasoning_effort="high",
            reasoning_summary="none",
            extra_body={
                "reasoning": {
                    "context": "all_turns",
                    "effort": "low",
                    "summary": "detailed",
                    "generate_summary": "detailed",
                    "mode": "pro",
                }
            },
        ),
    )
    assert params["reasoning"] == {"effort": "high", "context": "all_turns"}


def test_openai_responses_extra_body_reasoning_does_not_enable_reasoning():
    params = _responses_params_for(
        "gpt-5.4",
        GenerateConfig(
            reasoning_effort="none",
            temperature=0.7,
            extra_body={"reasoning": {"effort": "high", "context": "all_turns"}},
        ),
    )
    assert params["reasoning"] == {
        "effort": "none",
        "summary": "auto",
        "context": "all_turns",
    }
    assert params["temperature"] == 0.7


def test_openai_responses_pro_mode_suppresses_sampling_params():
    params = _responses_params_for(
        "gpt-5.6-sol", GenerateConfig(reasoning_mode="pro", temperature=0.7)
    )
    assert "temperature" not in params


# -- gpt-5.5+ reason at the server default effort when none is requested, and
# reject sampling params in that state --


@pytest.mark.parametrize("model_name", ["gpt-5.5", "gpt-5.5-pro", "gpt-5.6-sol"])
def test_openai_responses_reasons_by_default_drops_sampling_params(model_name):
    params = _responses_params_for(
        model_name,
        GenerateConfig(temperature=0.7, top_p=0.9, logprobs=True, top_logprobs=3),
    )
    assert "temperature" not in params
    assert "top_p" not in params
    assert "top_logprobs" not in params
    assert "message.output_text.logprobs" not in params["include"]


@pytest.mark.parametrize("model_name", ["gpt-5.1", "gpt-5.4", "gpt-5.4-mini"])
def test_openai_responses_none_default_keeps_sampling_params(model_name):
    params = _responses_params_for(model_name, GenerateConfig(temperature=0.7))
    assert params["temperature"] == 0.7


def test_openai_responses_explicit_none_effort_keeps_sampling_params():
    params = _responses_params_for(
        "gpt-5.5", GenerateConfig(reasoning_effort="none", temperature=0.7)
    )
    assert params["temperature"] == 0.7


@pytest.mark.parametrize(
    "model_name,api_expected,compat_expected",
    [
        ("gpt-5.4", False, False),
        ("gpt-5.4-mini", False, False),
        ("gpt-5.5", True, True),
        ("gpt-5.5-pro", True, True),
        ("gpt-5.6-sol", True, True),
        ("gpt-6-astra", True, True),
        ("gpt-6-sol", True, True),
        ("gpt-6-luna", True, True),
        ("gpt-6.1-sol", True, True),
        ("gpt-6.1-terra", True, True),
        ("gpt-6.2-astra", True, True),
        ("gpt-6.2-sol", True, True),
        ("gpt-6.3-astra", True, True),
        ("gpt-5.6-chat", False, False),  # -chat variants don't reason
        ("gpt-4o", False, False),
        ("o3", False, False),
        ("computer-use-preview", False, False),
        ("foo-bar-22", False, False),  # codename: strict version check only
        ("openai.gpt-5.5", True, True),  # bedrock api_model_name prefix
    ],
)
def test_openai_reasons_by_default(model_name, api_expected, compat_expected):
    from inspect_ai.model._providers.openai import OpenAIAPI
    from inspect_ai.model._providers.openai_compatible import ModelInfo

    api = OpenAIAPI(model_name=model_name, api_key="test-key")
    assert api.reasons_by_default() is api_expected
    assert ModelInfo(model_family=model_name).reasons_by_default() is compat_expected


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("gpt-5", "high"),
        ("gpt-5-pro", "high"),
        ("gpt-5.1", "high"),
        ("gpt-5.2", "xhigh"),
        ("gpt-5.3-codex", "xhigh"),
        ("gpt-5.5", "xhigh"),
        ("gpt-5.5-pro", "xhigh"),
        ("azure/gpt-5.1", "xhigh"),
        ("bedrock/gpt-5.5", "xhigh"),
        ("gpt-5.6", "max"),
        ("gpt-5.6-sol", "max"),
        ("gpt-5.6-terra", "max"),
        ("gpt-5.6-luna", "max"),
        ("gpt-6", "max"),
        ("gpt-4o", "xhigh"),
        ("o3", "high"),
        ("o3-pro", "high"),
        ("foo-bar-22", "max"),  # codename frontier
    ],
)
def test_openai_top_reasoning_effort(model_name: str, expected: str) -> None:
    from inspect_ai.model._providers.openai import OpenAIAPI

    api = OpenAIAPI(
        model_name=model_name,
        api_key="test-key",
        base_url=_AZURE_URL if model_name.startswith("azure/") else None,
    )
    assert api.top_reasoning_effort() == expected


# -- OpenAI-compatible providers: `max` support hook reaches the Responses request --


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("gpt-5.6", True),
        ("gpt-5.5", False),
        ("foo-bar-22", False),  # no codename/latest detection for compatible services
        ("muse-spark-1.3", False),
    ],
)
def test_openai_compatible_supports_max_reasoning_effort(model_name, expected):
    from inspect_ai.model._providers.openai_compatible import (
        ModelInfo,
        OpenAICompatibleAPI,
    )

    api = OpenAICompatibleAPI(
        model_name=f"svc/{model_name}",
        base_url="https://example.invalid/v1",
        api_key="test-key",
    )
    assert api.supports_max_reasoning_effort() is expected
    assert ModelInfo(model_name).supports_max_reasoning_effort() is expected
    assert ModelInfo(model_name).top_reasoning_effort() == (
        "max" if expected else "xhigh"
    )


@pytest.mark.parametrize(
    "model_name,effort",
    [("gpt-5.4", "minimal"), ("gpt-6-astra", "none"), ("gpt-5.4-pro", "low")],
)
def test_openai_compatible_sends_low_efforts_as_given(
    model_name: str, effort: Literal["none", "minimal", "low"]
) -> None:
    # what a compatible service takes for a model is not known from its name
    from inspect_ai.model._providers.openai_compatible import ModelInfo

    assert ModelInfo(model_name).accepted_reasoning_effort(effort) == effort


@pytest.mark.parametrize("supports_max", [True, False])
def test_openai_compatible_model_info_max_override(supports_max):
    from inspect_ai.model._providers.openai_compatible import ModelInfo

    info = ModelInfo("gpt-5.5", supports_max_reasoning_effort=supports_max)
    assert info.supports_max_reasoning_effort() is supports_max
    info = ModelInfo("gpt-5.6", supports_max_reasoning_effort=supports_max)
    assert info.supports_max_reasoning_effort() is supports_max


@pytest.mark.parametrize(
    "override,expected",
    [(True, "max"), (False, "xhigh")],
)
async def test_openai_compatible_max_support_reaches_responses_request(
    monkeypatch, override, expected
):
    """A subclass's `supports_max_reasoning_effort()` decides what is sent."""
    from unittest.mock import AsyncMock

    from openai.types.responses import Response

    from inspect_ai.model import ChatMessageUser
    from inspect_ai.model._providers.openai_compatible import OpenAICompatibleAPI

    class SupportsMaxAPI(OpenAICompatibleAPI):
        def supports_max_reasoning_effort(self) -> bool:
            return override

    api = SupportsMaxAPI(
        model_name="svc/some-model",
        base_url="https://example.invalid/v1",
        api_key="test-key",
        responses_api=True,
        stream=False,
    )
    create = AsyncMock(
        return_value=Response.model_construct(
            id="resp_test",
            model="some-model",
            created_at=0.0,
            object="response",
            status="completed",
            output=[],
            tools=[],
        )
    )
    monkeypatch.setattr(api.client.responses, "create", create)
    try:
        await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(reasoning_effort="max"),
        )
    finally:
        await api.aclose()
    assert create.call_args.kwargs["reasoning"]["effort"] == expected


# -- OpenRouter reasoning effort --


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "minimal"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "max"),
    ],
)
def test_openrouter_preserves_reasoning_effort(effort, expected):
    api = OpenRouterAPI(model_name="anthropic/claude-3.7-sonnet", api_key="test-key")
    params = api.completion_params(GenerateConfig(reasoning_effort=effort), tools=False)
    assert params["extra_body"]["reasoning"]["effort"] == expected


async def test_openrouter_max_reaches_responses_request(monkeypatch):
    from unittest.mock import AsyncMock

    from openai.types.responses import Response

    from inspect_ai.model import ChatMessageUser

    api = OpenRouterAPI(
        model_name="anthropic/claude-3.7-sonnet",
        api_key="test-key",
        responses_api=True,
        stream=False,
    )
    create = AsyncMock(
        return_value=Response.model_construct(
            id="resp_test",
            model="anthropic/claude-3.7-sonnet",
            created_at=0.0,
            object="response",
            status="completed",
            output=[],
            tools=[],
        )
    )
    monkeypatch.setattr(api.client.responses, "create", create)
    try:
        await api.generate(
            input=[ChatMessageUser(content="hi")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(reasoning_effort="max"),
        )
    finally:
        await api.aclose()

    assert create.call_args.kwargs["reasoning"]["effort"] == "max"


# -- Grok mapping --

# xhigh/max pass through as "xhigh" for grok-4-or-later variants: xhigh is a
# real effort level from grok-4.6, and xAI documents that grok-4-family models
# without xhigh support (e.g. grok-4.5) treat it as high, so passing it
# through preserves user intent on models that honor it. Requires xai_sdk >=
# 1.18 (the dev extra's floor); older SDKs clamp to "high" (covered
# by test_grok_xhigh_clamped_on_older_sdk below).


@pytest.mark.parametrize("model_name", ["grok-4.3", "grok-4.5", "grok-4.6", "grok-4.7"])
@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "xhigh"),
    ],
)
def test_grok_effort_mapping(model_name, effort, expected) -> None:
    from inspect_ai.model._providers.grok import GrokAPI

    api = GrokAPI(model_name=model_name, api_key="test-key")
    gconfig = api._grok_params(GenerateConfig(reasoning_effort=effort))
    assert gconfig.get("reasoning_effort") == expected


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("none", None),
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_grok_5_effort_mapping(effort, expected) -> None:
    """Grok 5 has no xhigh, and xai_sdk can't send its max."""
    from unittest.mock import patch

    from inspect_ai.model._providers.grok import GrokAPI

    api = GrokAPI(model_name="grok-5-beta", api_key="test-key")
    with patch("inspect_ai.model._providers.grok.warn_once") as mock_warn:
        gconfig = api._grok_params(GenerateConfig(reasoning_effort=effort))
    assert gconfig.get("reasoning_effort") == expected
    # only max is a level the model takes and the request loses
    assert mock_warn.called == (effort == "max")


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        # grok-3-mini documents only low/high effort; xhigh/max clamp to high
        ("xhigh", "high"),
        ("max", "high"),
    ],
)
def test_grok_3_mini_effort_mapping(effort, expected) -> None:
    from inspect_ai.model._providers.grok import GrokAPI

    api = GrokAPI(model_name="grok-3-mini", api_key="test-key")
    gconfig = api._grok_params(GenerateConfig(reasoning_effort=effort))
    assert gconfig.get("reasoning_effort") == expected


def test_grok_xhigh_clamped_on_older_sdk(monkeypatch) -> None:
    """SDKs predating the EFFORT_XHIGH enum value (< 1.18) clamp to high."""
    import inspect_ai.model._providers.grok as grok_module

    monkeypatch.setattr(grok_module, "_sdk_supports_xhigh_effort", lambda: False)
    api = grok_module.GrokAPI(model_name="grok-4.6", api_key="test-key")
    gconfig = api._grok_params(GenerateConfig(reasoning_effort="xhigh"))
    assert gconfig.get("reasoning_effort") == "high"


def test_grok_4_original_excluded_from_reasoning_effort():
    """The deprecated grok-4 reasons but does not accept reasoning_effort."""
    from inspect_ai.model._providers.grok import GrokAPI

    for name in ("grok-4", "grok-4-latest", "grok-4-0709"):
        api = GrokAPI(model_name=name, api_key="test-key")
        assert api.is_grok_4_original(), f"{name} should be detected as original"
    # grok-4.3 / 4-fast / 4.20 / 4.5 / 4.6 / 4.7 are NOT the original
    for name in (
        "grok-4.3",
        "grok-4-fast-reasoning",
        "grok-4.20",
        "grok-4.5",
        "grok-4.6",
        "grok-4.7",
    ):
        api = GrokAPI(model_name=name, api_key="test-key")
        assert not api.is_grok_4_original(), f"{name} must not be original"


# -- GPT-6: every member reasons by default (sampling params dropped when no
# effort is set); only Astra can't turn reasoning off with `none` --

_SAMPLING_CONFIG = GenerateConfig(
    temperature=0.7, top_p=0.9, logprobs=True, top_logprobs=3
)


def _assert_sampling_params_dropped(params):
    assert "temperature" not in params
    assert "top_p" not in params
    assert "top_logprobs" not in params
    assert "message.output_text.logprobs" not in params["include"]


def _assert_sampling_params_sent(params):
    assert params["temperature"] == 0.7
    assert params["top_p"] == 0.9
    assert params["top_logprobs"] == 3
    assert "message.output_text.logprobs" in params["include"]


@pytest.mark.parametrize(
    "model_name",
    [
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.3-astra",
        "gpt-6",
    ],
)
def test_openai_responses_gpt_6_drops_sampling_params_without_effort(model_name):
    params = _responses_params_for(model_name, _SAMPLING_CONFIG)
    _assert_sampling_params_dropped(params)
    assert "reasoning" not in params or "effort" not in params["reasoning"]


@pytest.mark.parametrize("model_name", ["gpt-5.4", "computer-use-preview"])
def test_openai_responses_non_gpt_6_keeps_sampling_params_without_effort(model_name):
    params = _responses_params_for(model_name, GenerateConfig(temperature=0.7))
    assert params["temperature"] == 0.7


@pytest.mark.parametrize(
    "model_name",
    [
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-6.1-terra",
        "openai.gpt-6-sol",
        "my-gpt-6-luna-deployment",
        "openai.gpt-6.1-terra",
        "my-gpt-6.1-terra-deployment",
    ],
)
def test_openai_responses_gpt_6_none_effort_sends_sampling_params(
    model_name,
):
    # `none` is sent through as-is (not clamped or dropped) and, as for
    # gpt-5.5+ with `none`, sampling params are sent
    params = _responses_params_for(
        model_name, _SAMPLING_CONFIG.merge(GenerateConfig(reasoning_effort="none"))
    )
    assert params["reasoning"]["effort"] == "none"
    _assert_sampling_params_sent(params)


@pytest.mark.parametrize("model_name", ["gpt-6-sol", "gpt-6-luna", "gpt-6.1-terra"])
@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_openai_responses_gpt_6_effort_drops_sampling_params(model_name, effort):
    params = _responses_params_for(
        model_name, _SAMPLING_CONFIG.merge(GenerateConfig(reasoning_effort=effort))
    )
    assert params["reasoning"]["effort"] == effort
    _assert_sampling_params_dropped(params)


@pytest.mark.parametrize("model_name", ["o3", "gpt-5", "gpt-5.4-pro"])
@pytest.mark.parametrize("effort", [None, "none"])
def test_openai_responses_always_reasoning_models_drop_sampling_params(
    model_name, effort
):
    # o-series, gpt-5.0 and `-pro` models can't turn reasoning off either; they
    # share the always_reasons() gate with Astra, GPT-6.1 Sol, and GPT-6.2
    params = _responses_params_for(
        model_name, _SAMPLING_CONFIG.merge(GenerateConfig(reasoning_effort=effort))
    )
    _assert_sampling_params_dropped(params)


@pytest.mark.parametrize(
    "model_name",
    [
        "gpt-6-astra",
        "openai.gpt-6-astra",
        "my-gpt-6-astra-deployment",
        "gpt-6.1-sol",
        "openai.gpt-6.1-sol",
        "my-gpt-6.1-sol-deployment",
        "gpt-6.2-astra",
        "openai.gpt-6.2-astra",
        "my-gpt-6.2-astra-deployment",
        "gpt-6.2-sol",
        "openai.gpt-6.2-sol",
        "my-gpt-6.2-sol-deployment",
        "gpt-6.3-astra",
        "openai.gpt-6.3-astra",
        "my-gpt-6.3-astra-deployment",
    ],
)
@pytest.mark.parametrize("effort", [None, "none", "low", "max"])
def test_openai_responses_always_reasoning_gpt_6_drops_sampling_params_regardless_of_effort(
    model_name, effort
):
    # Astra, GPT-6.1 Sol, and GPT-6.2 reject sampling params at any effort, and
    # reject `none`, which is left out
    params = _responses_params_for(
        model_name, _SAMPLING_CONFIG.merge(GenerateConfig(reasoning_effort=effort))
    )
    _assert_sampling_params_dropped(params)
    assert params["reasoning"].get("effort") == (None if effort == "none" else effort)


@pytest.mark.parametrize(
    "model_name",
    [
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.3-astra",
    ],
)
def test_openai_compatible_model_info_gpt_6_is_gpt_5_plus(model_name):
    from inspect_ai.model._providers.openai_compatible import ModelInfo

    info = ModelInfo(model_family=model_name)
    assert info.is_gpt_5() is True
    assert info.is_gpt_5_plus() is True


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("gpt-6-astra", True),
        ("GPT-6-Astra", True),
        ("openai.gpt-6-astra", True),  # bedrock api_model_name prefix
        ("my-gpt-6-astra-deployment", True),  # azure deployment name
        ("gpt-6-sol", False),
        ("gpt-6-luna", False),
        ("openai.gpt-6-sol", False),
        ("my-gpt-6-luna-deployment", False),
        ("gpt-6.1-sol", True),
        ("openai.gpt-6.1-sol", True),  # bedrock api_model_name prefix
        ("my-gpt-6.1-sol-deployment", True),  # azure deployment name
        ("gpt-6.1-terra", False),
        ("openai.gpt-6.1-terra", False),
        ("my-gpt-6.1-terra-deployment", False),
        ("gpt-6.2-astra", True),
        ("openai.gpt-6.2-astra", True),  # bedrock api_model_name prefix
        ("my-gpt-6.2-astra-deployment", True),  # azure deployment name
        ("gpt-6.2-sol", True),
        ("openai.gpt-6.2-sol", True),
        ("my-gpt-6.2-sol-deployment", True),
        ("gpt-6.3-astra", True),
        ("openai.gpt-6.3-astra", True),  # bedrock api_model_name prefix
        ("my-gpt-6.3-astra-deployment", True),  # azure deployment name
        ("gpt-6", False),
        ("gpt-5.6-sol", False),
        ("gpt-5.5", False),
        ("gpt-5.1", False),
        ("gpt-5", True),  # gpt-5.0 has no `none` effort
        ("o3", True),
        ("gpt-4o", False),
        ("computer-use-preview", False),
        ("foo-bar-22", False),  # codename: strict name check only
    ],
)
def test_openai_always_reasons(model_name, expected):
    from inspect_ai.model._providers.openai import OpenAIAPI
    from inspect_ai.model._providers.openai_compatible import ModelInfo

    api = OpenAIAPI(model_name=model_name, api_key="test-key")
    assert api.always_reasons() is expected
    assert ModelInfo(model_family=model_name).always_reasons() is expected
