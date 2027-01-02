"""Tests for Bedrock Claude adaptive thinking + output_config emission.

Regression / behaviour tests for
https://github.com/UKGovernmentBEIS/inspect_ai/issues/3765

The Bedrock provider previously emitted
``additionalModelRequestFields={"reasoning_config": {"type": "enabled",
"budget_tokens": N}}`` for Claude. AWS Bedrock and Anthropic native both
expect the wrapper key to be ``"thinking"``; the prior form was silently
ignored. These tests pin the corrected shape and the adaptive-thinking /
4.7-auto-promotion paths.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Literal

import pytest
from test_helpers.utils import skip_if_trio

from inspect_ai.model._providers._claude import (
    AdaptiveOnly,
    ThinkingBinding,
    thinks_adaptively,
)

pytest.importorskip("aiobotocore")
pytest.importorskip("botocore")

from inspect_ai.model._generate_config import GenerateConfig  # noqa: E402
from inspect_ai.model._providers.bedrock import BedrockAPI  # noqa: E402


def _make_api(model_name: str) -> BedrockAPI:
    """Build a BedrockAPI bound to ``model_name`` without instantiating a session.

    Follows the pattern from ``test_bedrock_nova_max_tokens.py``.
    """
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = model_name
    return api


def _adaptive(api: BedrockAPI) -> bool:
    """Whether the model is a Claude that thinks adaptively (4.6 or later)."""
    caps = api.claude_capabilities()
    return caps is not None and thinks_adaptively(caps.thinking)


def _adaptive_only(api: BedrockAPI) -> bool:
    """Whether the model is a Claude that rejects a thinking budget (4.7 or later)."""
    caps = api.claude_capabilities()
    return caps is not None and isinstance(caps.thinking, AdaptiveOnly)


# Concrete Bedrock model ids.
CLAUDE_47 = "anthropic.claude-opus-4-7-20260101-v1:0"
CLAUDE_46 = "anthropic.claude-sonnet-4-6-20260101-v1:0"
CLAUDE_46_LIVE = "us.anthropic.claude-sonnet-4-6"
CLAUDE_45_LIVE = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
CLAUDE_45 = "anthropic.claude-sonnet-4-5-20250929-v1:0"
CLAUDE_37 = "anthropic.claude-3-7-sonnet-20250219-v1:0"
CLAUDE_3_SONNET = "anthropic.claude-3-sonnet-20240229-v1:0"
NOVA_2_LITE = "amazon.nova-2-lite-v1:0"
# sent with a thinking budget, so Claude thinks again after a tool result
_INTERLEAVED = {"anthropic_beta": ["interleaved-thinking-2025-05-14"]}
GPT_OSS = "openai.gpt-oss-120b-1:0"


# --- adaptive thinking on frontier Claude ---------------------------------


def test_claude_47_reasoning_effort_emits_adaptive_output_config():
    api = _make_api(CLAUDE_47)
    config = GenerateConfig(reasoning_effort="high")
    fields = api.reasoning_config(config)
    assert fields == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }


@pytest.mark.parametrize("family", ["anthropic.claude-sonnet-4.5", "claude-4-5-sonnet"])
def test_bedrock_reads_a_gateway_spelling_of_a_claude_family(family: str) -> None:
    """A family name as `set_model_info` may register it is the release it names."""
    api = _make_api(family)
    config = GenerateConfig(reasoning_effort="high", max_tokens=32_000)
    assert api.reasoning_config(config)["thinking"]["type"] == "enabled"


def test_claude_46_reasoning_effort_emits_adaptive():
    api = _make_api(CLAUDE_46)
    config = GenerateConfig(reasoning_effort="medium")
    fields = api.reasoning_config(config)
    assert fields == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "medium"},
    }


# --- budgeted thinking (reasoning_tokens) on Claude 4.6 and earlier -------


def test_claude_45_reasoning_tokens_emits_budget_tokens():
    api = _make_api(CLAUDE_45)
    config = GenerateConfig(reasoning_tokens=4096)
    fields = api.reasoning_config(config)
    assert (
        fields
        == {
            "thinking": {"type": "enabled", "budget_tokens": 4096},
        }
        | _INTERLEAVED
    )


def test_claude_46_reasoning_tokens_emits_budget_tokens():
    """Pins the request test_bedrock_budget_thinking_tool_round_trip makes live."""
    api = _make_api(CLAUDE_46_LIVE)
    config = GenerateConfig(reasoning_tokens=1024)
    fields = api.reasoning_config(config)
    assert (
        fields
        == {
            "thinking": {"type": "enabled", "budget_tokens": 1024},
        }
        | _INTERLEAVED
    )


def test_claude_37_reasoning_tokens_emits_budget_tokens():
    api = _make_api(CLAUDE_37)
    config = GenerateConfig(reasoning_tokens=2048)
    fields = api.reasoning_config(config)
    assert fields == {
        "thinking": {"type": "enabled", "budget_tokens": 2048},
    }


# --- claude 4.7 auto-promotes reasoning_tokens to adaptive ----------------


def test_claude_47_reasoning_tokens_auto_promoted_to_adaptive():
    """4.7+ deprecates manual budget_tokens thinking; promote to adaptive."""
    api = _make_api(CLAUDE_47)
    config = GenerateConfig(reasoning_tokens=4096)
    fields = api.reasoning_config(config)
    assert fields == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }


# --- effort emission (independent of thinking) ----------------------------


def test_claude_effort_emits_output_config_on_frontier():
    api = _make_api(CLAUDE_47)
    config = GenerateConfig(effort="high")
    fields = api.reasoning_config(config)
    assert fields == {"output_config": {"effort": "high"}}


def test_claude_effort_max_demoted_pre_46():
    api = _make_api(CLAUDE_45)
    config = GenerateConfig(effort="max")
    fields = api.reasoning_config(config)
    assert fields == {"output_config": {"effort": "high"}}


def test_claude_effort_xhigh_demoted_pre_47():
    api = _make_api(CLAUDE_46)
    config = GenerateConfig(effort="xhigh")
    fields = api.reasoning_config(config)
    assert fields == {"output_config": {"effort": "high"}}


def test_claude_effort_xhigh_preserved_on_47():
    api = _make_api(CLAUDE_47)
    config = GenerateConfig(effort="xhigh")
    fields = api.reasoning_config(config)
    assert fields == {"output_config": {"effort": "xhigh"}}


# --- empty / no-config paths ---------------------------------------------


def test_claude_no_config_returns_empty_fields():
    api = _make_api(CLAUDE_47)
    config = GenerateConfig()
    fields = api.reasoning_config(config)
    assert fields == {}


def test_claude_3_sonnet_no_thinking_for_non_thinking_model():
    """Claude 3 is not a thinking model — must not emit a thinking block."""
    api = _make_api(CLAUDE_3_SONNET)
    config = GenerateConfig(reasoning_effort="high")
    fields = api.reasoning_config(config)
    assert "thinking" not in fields


# --- regressions on other branches ---------------------------------------


def test_nova_unaffected():
    api = _make_api(NOVA_2_LITE)
    config = GenerateConfig(reasoning_effort="medium")
    fields = api.reasoning_config(config)
    assert fields == {
        "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "medium"},
    }


def test_gpt_oss_unaffected():
    api = _make_api(GPT_OSS)
    config = GenerateConfig(reasoning_effort="low")
    fields = api.reasoning_config(config)
    assert fields == {"reasoning_effort": "low"}


@pytest.mark.parametrize(
    "effort,expected",
    [
        ("none", {}),
        ("minimal", {"reasoning_effort": "low"}),
        ("medium", {"reasoning_effort": "medium"}),
        ("high", {"reasoning_effort": "high"}),
        ("xhigh", {"reasoning_effort": "high"}),
        ("max", {"reasoning_effort": "high"}),
    ],
)
def test_gpt_oss_reasoning_effort_clamped_to_low_medium_high(
    effort: Literal["none", "minimal", "medium", "high", "xhigh", "max"],
    expected: dict[str, str],
):
    """gpt-oss accepts only low/medium/high; 'none' sends nothing (#5933)."""
    api = _make_api(GPT_OSS)
    assert api.reasoning_config(GenerateConfig(reasoning_effort=effort)) == expected


@pytest.mark.parametrize(
    "model_name,effort,expected",
    [
        ("us.openai.gpt-5.6-sol", "none", "none"),
        ("us.openai.gpt-5.6-sol", "low", "low"),
        ("us.openai.gpt-5.6-sol", "medium", "medium"),
        ("us.openai.gpt-5.6-sol", "high", "high"),
        ("us.openai.gpt-5.6-sol", "xhigh", "xhigh"),
        ("us.openai.gpt-5.6-sol", "max", "max"),
        # Converse rejects `minimal` for every GPT model it serves
        ("us.openai.gpt-5.6-sol", "minimal", "low"),
        # `max` arrived with GPT-5.6
        ("us.openai.gpt-5.5", "max", "xhigh"),
        ("us.openai.gpt-5.4", "max", "xhigh"),
        ("global.openai.gpt-6.2-sol", "max", "max"),
        ("us.openai.gpt-6-luna", "none", "none"),
    ],
)
def test_gpt_reasoning_effort_sent_as_reasoning_effort(
    model_name: str,
    effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"],
    expected: str,
) -> None:
    api = _make_api(model_name)
    config = GenerateConfig(reasoning_effort=effort)
    assert api.reasoning_config(config) == {"reasoning": {"effort": expected}}


def test_gpt_reasoning_effort_unset_sends_nothing() -> None:
    assert _make_api("us.openai.gpt-5.6-sol").reasoning_config(GenerateConfig()) == {}


@pytest.mark.parametrize(
    "model_name",
    [
        "us.openai.gpt-6-astra",
        "us.openai.gpt-6.1-sol",
        "us.openai.gpt-6.2-astra",
        "global.openai.gpt-6.2-sol",
        "us.openai.gpt-6.3-astra",
    ],
)
def test_gpt_that_always_reasons_ignores_none_with_warning(
    model_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """These models reject `none`, so it is not sent."""
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_api(model_name)
    assert api.reasoning_config(GenerateConfig(reasoning_effort="none")) == {}
    assert len(warnings) == 1 and model_name in warnings[0]
    assert api.reasoning_config(GenerateConfig(reasoning_effort="low")) == {
        "reasoning": {"effort": "low"}
    }


# --- reasoning_effort + reasoning_tokens precedence -----------------------


def test_claude_46_reasoning_effort_wins_over_reasoning_tokens():
    """When both are set on a frontier model, adaptive wins (matches anthropic.py)."""
    api = _make_api(CLAUDE_46)
    config = GenerateConfig(reasoning_effort="high", reasoning_tokens=8192)
    fields = api.reasoning_config(config)
    assert fields == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }


# --- helper methods ------------------------------------------------------


def test_no_thinking_on_claude_3():
    api = _make_api(CLAUDE_3_SONNET)
    assert (
        api.reasoning_config(
            GenerateConfig(reasoning_effort="high", reasoning_tokens=4096)
        )
        == {}
    )


def test_thinking_on_4_5_with_reasoning_tokens():
    api = _make_api(CLAUDE_45)
    assert (
        api.reasoning_config(GenerateConfig(reasoning_tokens=4096))
        == {"thinking": {"type": "enabled", "budget_tokens": 4096}} | _INTERLEAVED
    )


def test_adaptive_thinking_from_4_6():
    assert _adaptive(_make_api(CLAUDE_47)) is True
    assert _adaptive(_make_api(CLAUDE_46)) is True
    assert _adaptive(_make_api(CLAUDE_45)) is False
    assert _adaptive(_make_api(CLAUDE_3_SONNET)) is False
    assert _adaptive(_make_api(NOVA_2_LITE)) is False


# --- review-finding regressions (both fixed) -------------------------------
#
# Bug 1: generate() merges `_additional_model_request_fields()` (which carries
# `output_config.format` for response_schema) with `reasoning_config()` via a
# shallow dict union, so a reasoning-produced `output_config` silently dropped
# the structured-output format. Fixed by emitting the format entry from both
# producers (`_output_config_format`).
#
# Bug 2: Claude 4.0 Bedrock ids have no minor version (e.g.
# `anthropic.claude-opus-4-20250514-v1:0`), so the "unrecognised future minor"
# fallback in the 4.6-or-later and 4.7-or-later checks misclassified
# them as 4.6+/4.7+, emitting adaptive thinking on models that are
# budget_tokens-only per the AWS extended-thinking docs (a 400 from Bedrock).
# Fixed by reading the date form as 4.0.

from pydantic import BaseModel  # noqa: E402

from inspect_ai.model import ResponseSchema  # noqa: E402
from inspect_ai.util import json_schema  # noqa: E402

CLAUDE_40_OPUS = "anthropic.claude-opus-4-20250514-v1:0"
CLAUDE_40_SONNET = "anthropic.claude-sonnet-4-20250514-v1:0"


class _Person(BaseModel):
    name: str
    age: int


def _merged_request_fields(api: BedrockAPI, config: GenerateConfig) -> dict:
    """Reproduce the additionalModelRequestFields merge in BedrockAPI.generate()."""
    return api._additional_model_request_fields(config, False) | api.reasoning_config(
        config
    )


def test_response_schema_preserved_with_reasoning_effort():
    api = _make_api(CLAUDE_46)
    config = GenerateConfig(
        reasoning_effort="high",
        response_schema=ResponseSchema(name="person", json_schema=json_schema(_Person)),
    )
    fields = _merged_request_fields(api, config)
    assert fields["output_config"]["effort"] == "high"
    assert "format" in fields["output_config"], (
        "structured-output format clobbered by reasoning output_config"
    )


def test_response_schema_preserved_with_effort():
    api = _make_api(CLAUDE_47)
    config = GenerateConfig(
        effort="medium",
        response_schema=ResponseSchema(name="person", json_schema=json_schema(_Person)),
    )
    fields = _merged_request_fields(api, config)
    assert fields["output_config"]["effort"] == "medium"
    assert "format" in fields["output_config"], (
        "structured-output format clobbered by reasoning output_config"
    )


def test_claude_40_dated_ids_not_classified_as_4_6_or_later():
    assert _adaptive(_make_api(CLAUDE_40_OPUS)) is False
    assert _adaptive(_make_api(CLAUDE_40_SONNET)) is False


def test_claude_40_dated_ids_not_classified_as_4_7_or_later():
    assert _adaptive_only(_make_api(CLAUDE_40_OPUS)) is False
    assert _adaptive_only(_make_api(CLAUDE_40_SONNET)) is False


def test_claude_40_reasoning_effort_does_not_emit_adaptive():
    """Claude 4.0 is budget_tokens-only; adaptive thinking 400s on Bedrock."""
    fields = _make_api(CLAUDE_40_OPUS).reasoning_config(
        GenerateConfig(reasoning_effort="high")
    )
    assert fields.get("thinking", {}).get("type") != "adaptive"


def test_claude_40_reasoning_tokens_not_promoted_to_adaptive():
    """Claude 4.0 is budget_tokens-only; must not be auto-promoted like 4.7+."""
    fields = _make_api(CLAUDE_40_OPUS).reasoning_config(
        GenerateConfig(reasoning_tokens=4096)
    )
    assert (
        fields
        == {"thinking": {"type": "enabled", "budget_tokens": 4096}} | _INTERLEAVED
    )


# --- claude 5 (regression for #5931) ---------------------------------------

CLAUDE_5_IDS = [
    "anthropic.claude-opus-5-v1:0",
    "us.anthropic.claude-opus-5-v1:0",
    "anthropic.claude-sonnet-5-v1:0",
    "eu.anthropic.claude-sonnet-5-v1:0",
    "anthropic.claude-fable-5-v1:0",
    "global.anthropic.claude-fable-5-v1:0",
]


@pytest.mark.parametrize("model", CLAUDE_5_IDS)
def test_claude_5_thinks_adaptively(model: str):
    assert _adaptive(_make_api(model)) is True


@pytest.mark.parametrize("model", CLAUDE_5_IDS)
def test_claude_5_reasoning_effort_emits_adaptive(model: str):
    fields = _make_api(model).reasoning_config(GenerateConfig(reasoning_effort="high"))
    assert fields == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }


@pytest.mark.parametrize("model", CLAUDE_5_IDS)
def test_claude_5_reasoning_effort_max_preserved(model: str):
    fields = _make_api(model).reasoning_config(GenerateConfig(reasoning_effort="max"))
    assert fields == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "max"},
    }


@pytest.mark.parametrize("model", CLAUDE_5_IDS)
def test_claude_5_effort_max_preserved(model: str):
    fields = _make_api(model).reasoning_config(GenerateConfig(effort="max"))
    assert fields == {"output_config": {"effort": "max"}}


# --- thinking blocks bound to the history before them -----------------------

_DROP_MISMATCHED = {
    "thinking": {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    },
    "anthropic_beta": ["thinking-binding-controls-2026-08-01"],
}


@pytest.mark.parametrize(
    "model",
    [
        "us.anthropic.claude-opus-5-5",
        "global.anthropic.claude-sonnet-5-5",
        "us.anthropic.claude-haiku-5-5",
        "us.anthropic.claude-fable-5-1",
        "global.anthropic.claude-fable-5-2",
        "anthropic.claude-mythos-5-1-v1:0",
        "anthropic.claude-mythos-5-2-v1:0",
    ],
)
@pytest.mark.parametrize(
    "config,effort",
    [
        # these releases think adaptively when no thinking field is sent
        (GenerateConfig(), None),
        (GenerateConfig(reasoning_effort="none"), None),
        (GenerateConfig(reasoning_effort="high"), "high"),
        (GenerateConfig(reasoning_tokens=2048), "high"),
        (GenerateConfig(effort="low"), "low"),
    ],
)
def test_claude_that_binds_thinking_drops_a_block_that_no_longer_matches(
    model: str, config: GenerateConfig, effort: str | None
) -> None:
    """Without the setting, an edited history that replays a signed block is a 400."""
    fields = _make_api(model).reasoning_config(config)

    assert fields == _DROP_MISMATCHED | (
        {} if effort is None else {"output_config": {"effort": effort}}
    )


@pytest.mark.parametrize(
    "model",
    [
        # releases that don't bind
        "us.anthropic.claude-opus-5",
        "us.anthropic.claude-sonnet-5",
        "us.anthropic.claude-fable-5",
        "us.anthropic.claude-opus-4-8",
        CLAUDE_46,
        CLAUDE_45,
        # names the table doesn't list: Bedrock may not offer them the beta
        "anthropic.claude-saga-5-v1:0",
        "anthropic.claude-opus-4-9-v1:0",
        "anthropic.claude-saga-9-v1:0",
        NOVA_2_LITE,
    ],
)
@pytest.mark.parametrize(
    "config",
    [
        GenerateConfig(),
        GenerateConfig(reasoning_effort="high"),
        GenerateConfig(reasoning_tokens=2048),
    ],
)
def test_other_models_get_no_thinking_binding_setting(
    model: str, config: GenerateConfig
) -> None:
    fields = _make_api(model).reasoning_config(config)

    assert "block_binding" not in fields.get("thinking", {})
    assert "thinking-binding-controls-2026-08-01" not in fields.get(
        "anthropic_beta", []
    )


def test_thinking_binding_setting_goes_only_with_adaptive_thinking() -> None:
    """Bedrock takes `block_binding` on adaptive thinking alone, so a budget is sent as it was."""
    api = _make_api(CLAUDE_45)
    caps = api.claude_capabilities()
    assert caps is not None
    config = GenerateConfig(reasoning_tokens=2048)

    fields = api._claude_reasoning_config(
        replace(caps, binding=ThinkingBinding(on_bedrock=True)), config, False
    )

    assert fields == api.reasoning_config(config)
    assert fields["thinking"] == {"type": "enabled", "budget_tokens": 2048}


def test_claude_haiku_4_5_not_classified_as_4_6_or_later():
    api = _make_api("anthropic.claude-haiku-4-5-20251001-v1:0")
    assert _adaptive(api) is False
    assert api.reasoning_config(GenerateConfig(effort="max")) == {
        "output_config": {"effort": "high"}
    }


# --- Fable/Mythos 5.1 forced tool choice ----------------------------------


def test_fable_5_1_degrades_forced_tool_choice():
    """Fable/Mythos 5.1 reject forced tool choice with a 400; degrade to auto."""
    from inspect_ai.tool._tool_choice import ToolFunction

    api = _make_api("anthropic.claude-fable-5-1")
    assert api.resolved_tool_choice("any") == "auto"
    assert api.resolved_tool_choice(ToolFunction(name="get_weather")) == "auto"
    assert api.resolved_tool_choice("auto") == "auto"
    assert api.resolved_tool_choice("none") == "none"


def test_fable_5_base_keeps_forced_tool_choice():
    """The base Fable 5 model keeps forced tool choice as requested."""
    from inspect_ai.tool._tool_choice import ToolFunction

    api = _make_api("anthropic.claude-fable-5")
    assert api.resolved_tool_choice("any") == "any"
    tool_function = ToolFunction(name="get_weather")
    assert api.resolved_tool_choice(tool_function) is tool_function


def test_opus_5_5_degrades_forced_tool_choice():
    """Opus 5.5 rejects forced tool choice with a 400; degrade to auto."""
    from inspect_ai.tool._tool_choice import ToolFunction

    api = _make_api("anthropic.claude-opus-5-5")
    # 4.7+ capability set: adaptive thinking only, sampling params stripped
    assert _adaptive_only(api) is True
    # cross-region inference profile id form
    regional = _make_api("us.anthropic.claude-opus-5-5-20260922-v1:0")
    assert regional.resolved_tool_choice("any") == "auto"
    assert _adaptive_only(regional) is True
    assert api.resolved_tool_choice("any") == "auto"
    assert api.resolved_tool_choice(ToolFunction(name="get_weather")) == "auto"
    assert api.resolved_tool_choice("auto") == "auto"
    assert api.resolved_tool_choice("none") == "none"


def test_sonnet_5_5_degrades_forced_tool_choice():
    """Sonnet 5.5 rejects forced tool choice with a 400; degrade to auto."""
    from inspect_ai.tool._tool_choice import ToolFunction

    for model_name in (
        "anthropic.claude-sonnet-5-5",
        "us.anthropic.claude-sonnet-5-5-20260928-v1:0",
    ):
        api = _make_api(model_name)
        assert _adaptive_only(api) is True
        assert api.resolved_tool_choice("any") == "auto"
        assert api.resolved_tool_choice(ToolFunction(name="get_weather")) == "auto"
        assert api.resolved_tool_choice("auto") == "auto"
        assert api.resolved_tool_choice("none") == "none"

    # the base Sonnet 5 keeps forced tool choice as requested
    base = _make_api("anthropic.claude-sonnet-5")
    assert base.resolved_tool_choice("any") == "any"


@pytest.mark.parametrize(
    "family",
    ["Anthropic.Claude-Opus-5-5", "anthropic.claude-fable-5.1", "CLAUDE-SONNET-5-5"],
)
def test_forced_tool_choice_reads_the_release_not_the_spelling(family: str) -> None:
    """A capitalized or dotted family name is the same release."""
    assert _make_api(family).resolved_tool_choice("any") == "auto"


def test_forced_tool_choice_kept_for_other_releases_and_families() -> None:
    for model_name in (
        "anthropic.claude-haiku-5-5",
        "anthropic.claude-saga-5",
        "anthropic.claude-opus-4-8",
        "us.amazon.nova-2-lite-v1:0",
    ):
        assert _make_api(model_name).resolved_tool_choice("any") == "any"


def test_opus_5_base_keeps_forced_tool_choice():
    """The base Opus 5 model keeps forced tool choice as requested."""
    from inspect_ai.tool._tool_choice import ToolFunction

    api = _make_api("anthropic.claude-opus-5")
    assert api.resolved_tool_choice("any") == "any"
    tool_function = ToolFunction(name="get_weather")
    assert api.resolved_tool_choice(tool_function) is tool_function


@pytest.mark.anyio
@skip_if_trio
@pytest.mark.parametrize(
    "model_name,config,expected_choice,expect_degraded",
    [
        ("anthropic.claude-fable-5-1", GenerateConfig(), {"auto": {}}, True),
        (
            "anthropic.claude-fable-5",
            GenerateConfig(),
            {"tool": {"name": "addition"}},
            False,
        ),
        ("anthropic.claude-opus-5-5", GenerateConfig(), {"auto": {}}, True),
        (
            "anthropic.claude-opus-5",
            GenerateConfig(),
            {"tool": {"name": "addition"}},
            False,
        ),
        ("anthropic.claude-sonnet-5-5", GenerateConfig(), {"auto": {}}, True),
        (
            "anthropic.claude-haiku-5-5",
            GenerateConfig(),
            {"tool": {"name": "addition"}},
            False,
        ),
        # a thinking budget rejects forced tool choice: the choice is kept
        # and the request is sent without thinking
        (
            CLAUDE_45,
            GenerateConfig(reasoning_tokens=2048, temperature=0.5),
            {"tool": {"name": "addition"}},
            False,
        ),
        (
            CLAUDE_45,
            GenerateConfig(reasoning_effort="low", temperature=0.5),
            {"tool": {"name": "addition"}},
            False,
        ),
        # adaptive thinking accepts it
        (
            CLAUDE_46,
            GenerateConfig(reasoning_effort="high"),
            {"tool": {"name": "addition"}},
            False,
        ),
    ],
)
async def test_bedrock_forced_tool_choice_wiring(
    model_name: str,
    config: GenerateConfig,
    expected_choice: dict,
    expect_degraded: bool,
):
    """The degraded tool choice lands in the Converse request and output metadata."""
    from typing import Any
    from unittest.mock import patch

    from inspect_ai.model import ChatMessageUser
    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.tool import ToolInfo
    from inspect_ai.tool._tool_choice import ToolFunction
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    api = BedrockAPI(model_name=model_name, base_url=None)
    captured: dict[str, Any] = {}

    class _FakeClient:
        async def converse(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "output": {
                    "message": {"role": "assistant", "content": [{"text": "ok"}]}
                },
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }

    class _FakeClientContext:
        async def __aenter__(self) -> Any:
            return _FakeClient()

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    with patch.object(
        api.session, "create_client", lambda *args, **kwargs: _FakeClientContext()
    ):
        result = await api.generate(
            input=[ChatMessageUser(content="What is 1 + 1?")],
            tools=[
                ToolInfo(
                    name="addition",
                    description="Add two numbers.",
                    parameters=ToolParams(
                        properties={"x": ToolParam(type="integer")}, required=["x"]
                    ),
                )
            ],
            tool_choice=ToolFunction(name="addition"),
            config=config.merge(GenerateConfig(max_tokens=8192)),
        )

    assert isinstance(result, tuple)
    output = result[0]
    assert isinstance(output, ModelOutput)
    assert captured["toolConfig"]["toolChoice"] == expected_choice
    thinking = captured.get("additionalModelRequestFields", {}).get("thinking")
    if model_name == CLAUDE_46:
        assert thinking == {"type": "adaptive"}
    elif model_name.endswith(("-5-1", "-5-5")):
        assert thinking == _DROP_MISMATCHED["thinking"]
    else:
        assert thinking is None
    # without thinking the request keeps its sampling params
    assert captured["inferenceConfig"].get("temperature") == config.temperature
    if expect_degraded:
        assert output.metadata is not None
        assert output.metadata["tool_choice_degraded"] == {
            "requested": {"type": "tool", "name": "addition"},
            "used": {"type": "auto"},
        }
    else:
        assert not (output.metadata or {}).get("tool_choice_degraded")


# --- thinking + tool use round trip (live) ---------------------------------
#
# Claude signs each thinking block. With a thinking budget it thinks again
# after a tool result only if that block comes back signed and the request
# opts into interleaved thinking. With adaptive thinking it thinks again
# either way. Converse accepts a tool loop with the block left out or sent as
# text, so a provider that drops it sees no error, only no thinking.

from test_helpers.utils import skip_if_no_bedrock  # noqa: E402

from inspect_ai.model import ChatMessageTool, ChatMessageUser, get_model  # noqa: E402
from inspect_ai.tool import ToolChoice, ToolInfo  # noqa: E402
from inspect_ai.tool._tool_params import ToolParam, ToolParams  # noqa: E402


def _weather_tool() -> ToolInfo:
    return ToolInfo(
        name="get_weather",
        description="Get current weather for a location",
        parameters=ToolParams(
            properties={"location": ToolParam(type="string", description="City name")},
            required=["location"],
        ),
    )


async def _tool_round_trip(
    model_name: str, config: GenerateConfig, tool_choice: ToolChoice | None = None
) -> str:
    model = get_model(model_name, config=config)
    tool = _weather_tool()
    user = ChatMessageUser(
        content="What's the weather in Paris? Use the get_weather tool."
    )
    first = await model.generate(input=[user], tools=[tool], tool_choice=tool_choice)
    assistant = first.message
    assert assistant.tool_calls, "model did not call the tool"
    call = assistant.tool_calls[0]
    tool_result = ChatMessageTool(
        content="Current temperature: 88°F",
        tool_call_id=call.id,
        function=call.function,
    )
    second = await model.generate(input=[user, assistant, tool_result], tools=[tool])
    return second.completion


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_budget_thinking_tool_round_trip():
    """Claude 4.6: enabled+budget_tokens thinking across a tool call.

    Sonnet 4.6 is the newest Claude that still accepts budget_tokens.
    """
    completion = await _tool_round_trip(
        f"bedrock/{CLAUDE_46_LIVE}",
        GenerateConfig(reasoning_tokens=1024, max_tokens=4096),
    )
    assert completion


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_max_effort_default_max_tokens_live():
    """Converse accepts the output limit Inspect asks for at max effort."""
    model = get_model(
        f"bedrock/{CLAUDE_46_LIVE}", config=GenerateConfig(reasoning_effort="max")
    )
    output = await model.generate("Say hello.")
    assert output.completion


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_reasoning_effort_budget():
    """Claude 4.5: `reasoning_effort` turns thinking on, and a forced tool call still works."""
    from inspect_ai._util.content import ContentReasoning

    model = get_model(
        f"bedrock/{CLAUDE_45_LIVE}", config=GenerateConfig(reasoning_effort="low")
    )
    output = await model.generate("What is 17 * 23? Think it through.")
    assert any(isinstance(c, ContentReasoning) for c in output.message.content)

    # a budget rejects forced tool choice, so this request is sent without one
    forced = await model.generate(
        "What's the weather in Paris?", tools=[_weather_tool()], tool_choice="any"
    )
    assert forced.message.tool_calls


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_reasoning_effort_budget_tool_round_trip():
    """Claude 4.5: a `reasoning_effort` budget across a tool call."""
    completion = await _tool_round_trip(
        f"bedrock/{CLAUDE_45_LIVE}", GenerateConfig(reasoning_effort="low")
    )
    assert completion


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_adaptive_thinking_tool_round_trip():
    """Claude 4.6: adaptive thinking + output_config.effort across a tool call."""
    completion = await _tool_round_trip(
        "bedrock/us.anthropic.claude-sonnet-4-6",
        GenerateConfig(reasoning_effort="high", max_tokens=4096),
    )
    assert completion


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_sonnet_5_5_forced_tool_choice_tool_round_trip():
    """Sonnet 5.5: forced tool choice degrades to auto across a tool call."""
    completion = await _tool_round_trip(
        "bedrock/global.anthropic.claude-sonnet-5-5",
        GenerateConfig(reasoning_effort="high", max_tokens=4096),
        tool_choice="any",
    )
    assert completion


_SIGNED_THINKING = {
    "reasoningContent": {"reasoningText": {"text": "plan", "signature": "sig-1"}}
}
_TOOL_USE = {"toolUse": {"toolUseId": "t1", "name": "get_weather", "input": {}}}


async def _tool_loop_requests(
    model_name: str,
    config: GenerateConfig,
    first_turn: list[dict],
    tool_choice: ToolChoice = "auto",
) -> list[dict]:
    """The two Converse requests of a tool loop whose first response is `first_turn`."""
    from typing import Any
    from unittest.mock import patch

    api = BedrockAPI(model_name=model_name, base_url=None)
    requests: list[dict[str, Any]] = []

    class _FakeClient:
        async def converse(self, **kwargs: Any) -> dict[str, Any]:
            requests.append(kwargs)
            content = first_turn if len(requests) == 1 else [{"text": "88F"}]
            return {
                "output": {"message": {"role": "assistant", "content": content}},
                "stopReason": "tool_use" if len(requests) == 1 else "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }

    class _FakeClientContext:
        async def __aenter__(self) -> Any:
            return _FakeClient()

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    user = ChatMessageUser(content="What's the weather in Paris?")
    with patch.object(
        api.session, "create_client", lambda *args, **kwargs: _FakeClientContext()
    ):
        result = await api.generate(
            input=[user],
            tools=[_weather_tool()],
            tool_choice=tool_choice,
            config=config,
        )
        assert isinstance(result, tuple)
        first, _ = result
        assert not isinstance(first, Exception)
        tool_result = ChatMessageTool(
            content="88F", tool_call_id="t1", function="get_weather"
        )
        await api.generate(
            input=[user, first.message, tool_result],
            tools=[_weather_tool()],
            tool_choice="auto",
            config=config,
        )
    return requests


@skip_if_trio
@pytest.mark.parametrize(
    "model,config",
    [
        (CLAUDE_45, GenerateConfig(reasoning_effort="low")),
        (CLAUDE_46, GenerateConfig(reasoning_tokens=2048)),
        (CLAUDE_46, GenerateConfig(reasoning_effort="high")),
        ("anthropic.claude-sonnet-5", GenerateConfig(reasoning_effort="high")),
        # thinking off on this request: Converse still takes the signed block
        (CLAUDE_45, GenerateConfig()),
    ],
)
@pytest.mark.parametrize(
    "thinking",
    [
        _SIGNED_THINKING,
        # Claude 4.7 and later leave the text out unless asked for a summary
        {"reasoningContent": {"reasoningText": {"text": "", "signature": "sig-1"}}},
        {"reasoningContent": {"redactedContent": b"opaque"}},
    ],
)
async def test_claude_tool_loop_sends_thinking_back_as_returned(
    model: str, config: GenerateConfig, thinking: dict
) -> None:
    requests = await _tool_loop_requests(model, config, [thinking, _TOOL_USE])

    sent = requests[1]["messages"][1]
    assert sent["role"] == "assistant"
    assert [c for c in sent["content"] if "cachePoint" not in c] == [
        thinking,
        _TOOL_USE,
    ]


@skip_if_trio
@pytest.mark.parametrize(
    "model,config,tool_choice,beta",
    [
        # a thinking budget needs the beta to think after a tool result
        (CLAUDE_45, GenerateConfig(reasoning_effort="low"), "auto", True),
        (CLAUDE_45, GenerateConfig(reasoning_tokens=2048), "auto", True),
        (CLAUDE_40_OPUS, GenerateConfig(reasoning_tokens=2048), "auto", True),
        (CLAUDE_46, GenerateConfig(reasoning_tokens=2048), "auto", True),
        # adaptive thinking interleaves by itself
        (CLAUDE_46, GenerateConfig(reasoning_effort="high"), "auto", False),
        (CLAUDE_47, GenerateConfig(reasoning_tokens=2048), "auto", False),
        ("anthropic.claude-sonnet-5", GenerateConfig(), "auto", False),
        # not thinking
        (CLAUDE_45, GenerateConfig(), "auto", False),
        (CLAUDE_45, GenerateConfig(reasoning_effort="low"), "any", False),
        # Claude 3.7 has no interleaved thinking
        (CLAUDE_37, GenerateConfig(reasoning_tokens=2048), "auto", False),
    ],
)
async def test_claude_budget_thinking_opts_into_interleaved_thinking(
    model: str, config: GenerateConfig, tool_choice: ToolChoice, beta: bool
) -> None:
    requests = await _tool_loop_requests(
        model, config, [_SIGNED_THINKING, _TOOL_USE], tool_choice
    )

    fields = requests[0].get("additionalModelRequestFields") or {}
    assert fields.get("anthropic_beta") == (
        _INTERLEAVED["anthropic_beta"] if beta else None
    )


@skip_if_trio
async def test_claude_that_binds_thinking_sends_the_setting_with_the_signed_block() -> (
    None
):
    requests = await _tool_loop_requests(
        "us.anthropic.claude-opus-5-5", GenerateConfig(), [_SIGNED_THINKING, _TOOL_USE]
    )

    assert _SIGNED_THINKING in requests[1]["messages"][1]["content"]
    for request in requests:
        assert request["additionalModelRequestFields"] == _DROP_MISMATCHED


@skip_if_trio
async def test_other_families_do_not_get_a_signature() -> None:
    """Only Claude signs reasoning, and Nova takes the text alone."""
    requests = await _tool_loop_requests(
        NOVA_2_LITE,
        GenerateConfig(reasoning_effort="low"),
        [_SIGNED_THINKING, _TOOL_USE],
    )

    assert requests[1]["messages"][1]["content"][0] == {
        "reasoningContent": {"reasoningText": {"text": "plan"}}
    }
    assert "anthropic_beta" not in requests[1]["additionalModelRequestFields"]


@skip_if_trio
async def test_claude_does_not_get_a_signature_another_family_returned() -> None:
    """A signature is Claude's only when a Claude response carried it."""
    from inspect_ai.model._providers.bedrock import (
        ConverseResponse,
        converse_contents,
        model_output_from_response,
    )

    response = ConverseResponse.model_validate(
        {
            "output": {"message": {"role": "assistant", "content": [_SIGNED_THINKING]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
            "metrics": {"latencyMs": 1},
        }
    )
    output = model_output_from_response(NOVA_2_LITE, response, [])

    blocks = await converse_contents(output.message.content, emulate_reasoning=True)

    assert [b.model_dump(exclude_none=True) for b in blocks] == [
        {"text": "<think>\nplan\n</think>"}
    ]


@skip_if_trio
async def test_another_family_does_not_get_claude_signature() -> None:
    """A Claude turn replayed to a family that takes reasoning text alone."""
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._providers.bedrock import (
        REASONING_SIGNATURE_KEY,
        converse_contents,
    )

    reasoning = ContentReasoning(
        reasoning="plan", internal={REASONING_SIGNATURE_KEY: "sig-1"}
    )

    blocks = await converse_contents([reasoning])

    assert [b.model_dump(exclude_none=True) for b in blocks] == [
        {"reasoningContent": {"reasoningText": {"text": "plan"}}}
    ]


@pytest.mark.anyio
@skip_if_no_bedrock
@pytest.mark.parametrize(
    "model_name,config",
    [
        (CLAUDE_45_LIVE, GenerateConfig(reasoning_effort="low")),
        (CLAUDE_46_LIVE, GenerateConfig(reasoning_tokens=4000)),
        (CLAUDE_46_LIVE, GenerateConfig(reasoning_effort="high")),
    ],
)
async def test_bedrock_claude_thinks_after_a_tool_result(
    model_name: str, config: GenerateConfig
) -> None:
    """The second request of a tool loop returns a thinking block."""
    from inspect_ai._util.content import ContentReasoning

    model = get_model(f"bedrock/{model_name}", config=config)
    tool = ToolInfo(
        name="secret_number",
        description="Returns the secret number for a key.",
        parameters=ToolParams(
            properties={"key": ToolParam(type="string", description="The key")},
            required=["key"],
        ),
    )
    user = ChatMessageUser(
        content="Call secret_number with key 'a'. Then, with the number N it "
        "returns, find the smallest prime p greater than N such that p + 2 is "
        "also prime, and tell me p. Do not guess."
    )
    first = await model.generate(input=[user], tools=[tool])
    assert first.message.tool_calls, "model did not call the tool"
    call = first.message.tool_calls[0]
    tool_result = ChatMessageTool(
        content="7919", tool_call_id=call.id, function=call.function
    )
    second = await model.generate(
        input=[user, first.message, tool_result], tools=[tool]
    )

    assert any(isinstance(c, ContentReasoning) for c in second.message.content)


@pytest.mark.anyio
@skip_if_no_bedrock
@pytest.mark.parametrize(
    "model_name",
    [
        "us.anthropic.claude-opus-5-5",
        "us.anthropic.claude-sonnet-5-5",
        "us.anthropic.claude-haiku-5-5",
    ],
)
async def test_bedrock_claude_accepts_an_edited_history_before_a_thinking_block(
    model_name: str,
) -> None:
    """A tool loop whose system prompt changed replays its signed block without a 400.

    An account AWS enforces the binding for gets the 400 unless the request
    names `drop_block`. Every account gets one if the setting goes without its
    beta.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model import ChatMessageSystem

    model = get_model(
        f"bedrock/{model_name}",
        config=GenerateConfig(reasoning_effort="high", max_tokens=6000),
    )
    tool = ToolInfo(
        name="report",
        description="Report a number.",
        parameters=ToolParams(
            properties={"n": ToolParam(type="integer", description="The number")},
            required=["n"],
        ),
    )
    user = ChatMessageUser(
        content="Find all real solutions of 3*x^3 - 5*x = 1 to 3 decimal "
        "places. Then call the report tool with the number of real solutions."
    )
    first = await model.generate(
        input=[ChatMessageSystem(content="You are a terse assistant."), user],
        tools=[tool],
    )
    assert first.message.tool_calls, "model did not call the tool"
    assert any(isinstance(c, ContentReasoning) for c in first.message.content)
    results = [
        ChatMessageTool(content="recorded", tool_call_id=c.id, function=c.function)
        for c in first.message.tool_calls
    ]

    second = await model.generate(
        input=[
            ChatMessageSystem(content="You are a terse assistant. (edited)"),
            user,
            first.message,
            *results,
        ],
        tools=[tool],
    )

    assert second.stop_reason in ("stop", "tool_calls")


# Ergo's reasoning comes back encrypted and replays as `redactedContent`, not
# through the `<think>` emulation the Claude tests above exercise.
@pytest.mark.anyio
@skip_if_no_bedrock
@skip_if_trio
async def test_bedrock_ergo_tool_round_trip() -> None:
    """Amazon Ergo with default settings across a tool call.

    Covers the request the provider sends Ergo by default (no output limit)
    and the encrypted reasoning Bedrock returns: the first turn must keep its
    bytes, and the second turn sends them back, which Bedrock rejects if they
    are altered. That the bytes are replayed at all is pinned offline by
    test_binary_reasoning_replays_verbatim_through_the_provider.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._providers.bedrock import redacted_content_bytes

    model = get_model("bedrock/global.amazon.ergo-1.0")
    tool = _weather_tool()
    user = ChatMessageUser(
        content=(
            "What's the temperature in Paris in Fahrenheit? Use the get_weather tool."
        )
    )
    first = await model.generate(input=[user], tools=[tool])
    assistant = first.message
    assert assistant.tool_calls, "model did not call the tool"
    reasoning = [c for c in assistant.content if isinstance(c, ContentReasoning)]
    assert reasoning, "Ergo returned no reasoning"
    assert all(r.redacted and redacted_content_bytes(r) for r in reasoning)

    tool_results = [
        ChatMessageTool(
            content="Current temperature: 88°F",
            tool_call_id=call.id,
            function=call.function,
        )
        for call in assistant.tool_calls
    ]
    second = await model.generate(input=[user, assistant, *tool_results], tools=[tool])
    assert second.stop_reason == "stop"
    assert "88" in second.completion


# --- structured output + reasoning: live confirmation -----------------------

from pydantic import ValidationError  # noqa: E402

from inspect_ai.model import ResponseSchema as _ResponseSchema  # noqa: E402


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_response_schema_honoured_with_reasoning_effort():
    """Reasoning output_config must not clobber structured output (bug 1).

    Before the fix, reasoning_effort alongside response_schema made the
    shallow additionalModelRequestFields merge drop output_config.format,
    so the model returned prose instead of schema-conforming JSON.
    """
    model = get_model(
        "bedrock/us.anthropic.claude-sonnet-4-6",
        config=GenerateConfig(
            reasoning_effort="high",
            max_tokens=4096,
            response_schema=_ResponseSchema(
                name="person", json_schema=json_schema(_Person)
            ),
        ),
    )
    output = await model.generate(
        input=[ChatMessageUser(content="Invent a person and give their name and age.")]
    )
    try:
        _Person.model_validate_json(output.completion)
    except ValidationError as ex:
        pytest.fail(
            f"completion did not conform to response_schema "
            f"(structured output clobbered by reasoning output_config): "
            f"{output.completion!r} ({ex})"
        )


@pytest.mark.parametrize(
    "model",
    [
        "anthropic.claude-3-7-sonnet-20250219-v1:0",
        "anthropic.claude-sonnet-4-20250514-v1:0",
        "anthropic.claude-opus-4-1-20250805-v1:0",
        CLAUDE_45,
    ],
)
def test_reasoning_effort_before_claude_46_sends_a_budget(model: str):
    """Models that think with a budget get `reasoning_effort` as one (#5934)."""
    api = _make_api(model)
    fields = api.reasoning_config(GenerateConfig(reasoning_effort="high"))
    assert fields["thinking"] == {"type": "enabled", "budget_tokens": 16000}


def test_reasoning_effort_budget_gets_room_in_max_tokens():
    api = _make_api(CLAUDE_45)
    assert api.max_tokens_for_config(GenerateConfig()) == 32000
    assert api.max_tokens_for_config(GenerateConfig(reasoning_effort="high")) == 48000


def test_reasoning_tokens_win_over_reasoning_effort_before_claude_46():
    api = _make_api(CLAUDE_45)
    config = GenerateConfig(reasoning_effort="high", reasoning_tokens=4096)
    assert (
        api.reasoning_config(config)
        == {"thinking": {"type": "enabled", "budget_tokens": 4096}} | _INTERLEAVED
    )


def _warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect the provider's `warn_once` messages."""
    from inspect_ai.model._providers import bedrock as bedrock_mod

    warnings: list[str] = []
    monkeypatch.setattr(
        bedrock_mod, "warn_once", lambda logger, message: warnings.append(message)
    )
    return warnings


def test_reasoning_effort_budget_must_fit_under_max_tokens(
    monkeypatch: pytest.MonkeyPatch,
):
    """Converse rejects a budget that is not below `max_tokens`."""
    warnings = _warnings(monkeypatch)
    api = _make_api(CLAUDE_45)
    assert (
        api.reasoning_config(GenerateConfig(reasoning_effort="high", max_tokens=16001))
        == {"thinking": {"type": "enabled", "budget_tokens": 16000}} | _INTERLEAVED
    )
    assert warnings == []
    # no room: the request runs without thinking, as it did before
    assert (
        api.reasoning_config(GenerateConfig(reasoning_effort="high", max_tokens=16000))
        == {}
    )
    assert len(warnings) == 1
    assert "reasoning_effort='high'" in warnings[0] and "16000" in warnings[0]
    # a budget the caller set is sent as given
    assert (
        api.reasoning_config(GenerateConfig(reasoning_tokens=8000, max_tokens=4096))
        == {"thinking": {"type": "enabled", "budget_tokens": 8000}} | _INTERLEAVED
    )


def test_opus_41_top_effort_does_not_fit_its_output_limit(
    monkeypatch: pytest.MonkeyPatch,
):
    """`xhigh` maps to 32,000 tokens, which is all Opus 4.1 can output."""
    warnings = _warnings(monkeypatch)
    api = _make_api("anthropic.claude-opus-4-1-20250805-v1:0")
    for effort, expected in [
        (
            "high",
            {"thinking": {"type": "enabled", "budget_tokens": 16000}} | _INTERLEAVED,
        ),
        ("xhigh", {}),
    ]:
        config = GenerateConfig().model_copy(update={"reasoning_effort": effort})
        config.max_tokens = api.max_tokens_for_config(config)
        assert config.max_tokens == 32000
        assert api.reasoning_config(config) == expected
    assert len(warnings) == 1 and "reasoning_effort='xhigh'" in warnings[0]


@pytest.mark.parametrize(
    "config",
    [GenerateConfig(reasoning_effort="low"), GenerateConfig(reasoning_tokens=2048)],
)
def test_forced_tool_choice_is_sent_without_a_thinking_budget(
    config: GenerateConfig, monkeypatch: pytest.MonkeyPatch
):
    """A budget rejects forced tool choice, so the forced request doesn't think."""
    warnings = _warnings(monkeypatch)
    api = _make_api(CLAUDE_45)
    assert "thinking" in api.reasoning_config(config)
    assert api.reasoning_config(config, forced_tool_choice=True) == {}
    assert len(warnings) == 1 and "forced tool choice" in warnings[0]


def test_forced_tool_choice_keeps_adaptive_thinking():
    api = _make_api(CLAUDE_46)
    config = GenerateConfig(reasoning_effort="high")
    assert api.reasoning_config(config, forced_tool_choice=True) == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }


def test_reasoning_effort_none_sends_no_budget_before_claude_46():
    api = _make_api(CLAUDE_45)
    assert api.reasoning_config(GenerateConfig(reasoning_effort="none")) == {}


@pytest.mark.parametrize(
    "model",
    ["anthropic.claude-opus-6", "anthropic.claude-mythos-preview", "anthropic.claude"],
)
def test_unrecognized_claude_name_thinks_adaptively(model: str):
    """A name the table can't place is sent what the native provider would send it."""
    api = _make_api(model)
    adaptive = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}}
    assert api.reasoning_config(GenerateConfig(reasoning_effort="max")) == adaptive
    assert api.reasoning_config(GenerateConfig(reasoning_tokens=4096)) == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }
    assert api.reasoning_config(GenerateConfig()) == {}


# --- behavior this provider keeps that the native anthropic provider doesn't --


@pytest.mark.parametrize("model", [CLAUDE_47, "anthropic.claude-opus-5"])
def test_reasoning_effort_none_sends_no_thinking(model: str):
    api = _make_api(model)
    assert api.reasoning_config(GenerateConfig(reasoning_effort="none")) == {}


def test_dotted_claude_4_version_is_not_read_as_a_newer_release():
    api = _make_api("anthropic.claude-sonnet-4.5")
    assert (
        api.reasoning_config(GenerateConfig(reasoning_tokens=4096))
        == {"thinking": {"type": "enabled", "budget_tokens": 4096}} | _INTERLEAVED
    )


def test_claude_47_promoted_reasoning_tokens_keep_configured_effort():
    api = _make_api(CLAUDE_47)
    fields = api.reasoning_config(GenerateConfig(reasoning_tokens=4096, effort="max"))
    assert fields == {
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "max"},
    }


async def _converse_request(model_name: str, config: GenerateConfig) -> dict:
    """The Converse request `generate()` sends."""
    from typing import Any
    from unittest.mock import patch

    from inspect_ai.model import ChatMessageUser

    api = BedrockAPI(model_name=model_name, base_url=None)
    captured: dict[str, Any] = {}

    class _FakeClient:
        async def converse(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "output": {
                    "message": {"role": "assistant", "content": [{"text": "ok"}]}
                },
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }

    class _FakeClientContext:
        async def __aenter__(self) -> Any:
            return _FakeClient()

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    with patch.object(
        api.session, "create_client", lambda *args, **kwargs: _FakeClientContext()
    ):
        await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="auto",
            config=config,
        )
    return captured


async def _inference_config(model_name: str, config: GenerateConfig) -> dict:
    """The `inferenceConfig` of the Converse request `generate()` sends."""
    return (await _converse_request(model_name, config))["inferenceConfig"]


@skip_if_trio
@pytest.mark.parametrize(
    "model,config,sampling_sent",
    [
        # 4.7 and later reject sampling params whether or not they think
        (CLAUDE_47, GenerateConfig(), False),
        ("anthropic.claude-opus-5", GenerateConfig(), False),
        # a name that is no known release is sent what the config asks for
        ("anthropic.claude-opus-6", GenerateConfig(), True),
        ("anthropic.claude-opus-6", GenerateConfig(reasoning_effort="high"), False),
        # a 4.x minor or a Claude 5 line the table doesn't list is a later model
        ("anthropic.claude-opus-4-9", GenerateConfig(), False),
        ("anthropic.claude-saga-5", GenerateConfig(), False),
        # earlier models reject them only while thinking
        (CLAUDE_45, GenerateConfig(reasoning_tokens=2048), False),
        (CLAUDE_46, GenerateConfig(reasoning_effort="high"), False),
        (CLAUDE_45, GenerateConfig(reasoning_effort="minimal"), False),
        (CLAUDE_45, GenerateConfig(), True),
        (NOVA_2_LITE, GenerateConfig(), True),
    ],
)
async def test_claude_sampling_params_dropped_when_rejected(
    model: str, config: GenerateConfig, sampling_sent: bool
):
    sampling = GenerateConfig(temperature=0.5, top_p=0.9, max_tokens=4096)
    inference = await _inference_config(model, config.merge(sampling))
    assert ("temperature" in inference) is sampling_sent
    assert ("topP" in inference) is sampling_sent


_SAMPLING_AND_STOP = GenerateConfig(
    temperature=0.5, top_p=0.9, top_k=40, stop_seqs=["END"], max_tokens=256
)


@skip_if_trio
@pytest.mark.parametrize(
    "model,config",
    [
        ("us.openai.gpt-5.4", GenerateConfig()),
        ("us.openai.gpt-5.6-sol", GenerateConfig(reasoning_effort="none")),
        ("global.openai.gpt-6.2-sol", GenerateConfig(reasoning_effort="high")),
    ],
)
async def test_gpt_sampling_params_and_stop_seqs_dropped_with_warning(
    model: str, config: GenerateConfig, monkeypatch: pytest.MonkeyPatch
):
    """Converse rejects them for GPT at any effort, unlike the OpenAI API."""
    warnings = _warnings(monkeypatch)
    request = await _converse_request(model, config.merge(_SAMPLING_AND_STOP))
    assert request["inferenceConfig"] == {"maxTokens": 256}
    assert "top_k" not in request["additionalModelRequestFields"]
    assert len(warnings) == 4
    for parameter in ("temperature", "top_p", "top_k", "stop_seqs"):
        assert any(
            f"'{parameter}' parameter over the Converse API" in warning
            for warning in warnings
        )


@skip_if_trio
async def test_gpt_oss_stop_seqs_dropped_with_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Converse rejects `stopSequences` for GPT-OSS, which takes the sampling params."""
    warnings = _warnings(monkeypatch)
    request = await _converse_request(GPT_OSS, _SAMPLING_AND_STOP)
    assert request["inferenceConfig"] == {
        "maxTokens": 256,
        "temperature": 0.5,
        "topP": 0.9,
    }
    assert request["additionalModelRequestFields"]["top_k"] == 40
    assert len(warnings) == 1
    assert "'stop_seqs' parameter over the Converse API" in warnings[0]


@skip_if_trio
@pytest.mark.parametrize("model", [CLAUDE_45, NOVA_2_LITE])
async def test_stop_seqs_sent_to_other_families(
    model: str, monkeypatch: pytest.MonkeyPatch
):
    warnings = _warnings(monkeypatch)
    request = await _converse_request(model, _SAMPLING_AND_STOP)
    assert request["inferenceConfig"]["stopSequences"] == ["END"]
    assert warnings == []


@pytest.mark.anyio
@skip_if_trio
@skip_if_no_bedrock
@pytest.mark.parametrize("model_name", ["us.openai.gpt-5.4", "us.openai.gpt-6.2-sol"])
async def test_bedrock_gpt_accepts_request_with_sampling_params_and_stop_seqs(
    model_name: str,
) -> None:
    """Converse returns a 400 if `temperature`, `topP` or `stopSequences` is sent."""
    model = get_model(
        f"bedrock/{model_name}",
        config=GenerateConfig(
            temperature=0.5,
            top_p=0.9,
            top_k=40,
            stop_seqs=["END"],
            reasoning_effort="low",
        ),
    )
    output = await model.generate("Reply with the single word: ok")
    assert output.completion


@pytest.mark.anyio
@skip_if_trio
@skip_if_no_bedrock
async def test_bedrock_gpt_oss_accepts_request_with_stop_seqs() -> None:
    """Converse returns a 400 if `stopSequences` is sent, and takes the sampling params."""
    model = get_model(
        f"bedrock/{GPT_OSS}",
        config=GenerateConfig(
            temperature=0.5,
            top_p=0.9,
            top_k=40,
            stop_seqs=["END"],
            reasoning_effort="low",
        ),
    )
    output = await model.generate("Reply with the single word: ok")
    # GPT-OSS can put its whole response in reasoning, leaving no completion text
    assert output.usage is not None
    assert output.usage.output_tokens > 0


@pytest.mark.anyio
@skip_if_trio
@skip_if_no_bedrock
async def test_bedrock_gpt_reasoning_effort_none_turns_reasoning_off() -> None:
    """Converse reads the field: this problem takes over 1,000 output tokens at the default effort."""
    model = get_model(
        "bedrock/us.openai.gpt-5.6-sol",
        config=GenerateConfig(reasoning_effort="none"),
    )
    output = await model.generate(
        "Count the ordered triples (a, b, c) of positive integers with a < b < c, "
        "a + b + c = 60, gcd(a, b, c) = 1 and abc divisible by 7. "
        "Reply with only the number."
    )
    assert output.usage is not None and output.usage.output_tokens < 100


@pytest.mark.anyio
@skip_if_trio
@skip_if_no_bedrock
@pytest.mark.parametrize(
    "model_name,effort",
    [
        ("us.openai.gpt-5.6-sol", "none"),
        ("us.openai.gpt-5.6-sol", "minimal"),
        ("us.openai.gpt-5.6-sol", "max"),
        ("us.openai.gpt-5.4", "max"),
        ("us.openai.gpt-6.2-sol", "none"),
    ],
)
async def test_bedrock_gpt_reasoning_effort_accepted(
    model_name: str, effort: Literal["none", "minimal", "max"]
) -> None:
    """Converse accepts what the provider sends at the edges of each model's range."""
    model = get_model(
        f"bedrock/{model_name}",
        config=GenerateConfig(reasoning_effort=effort),
    )
    output = await model.generate("Reply with the single word: ok")
    assert output.completion
