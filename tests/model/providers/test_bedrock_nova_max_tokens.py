"""Tests for Bedrock Nova maxTokens handling per reasoning effort.

Regression test for https://github.com/UKGovernmentBEIS/inspect_ai/issues/3767

AWS Nova Converse API only requires maxTokens to be unset when reasoning effort
is "high". For "low" and "medium", maxTokens is a normal supported parameter
and previously the code was silently dropping the user's max_tokens for ALL
reasoning effort levels.
"""

from __future__ import annotations

from typing import Any, Literal

import pytest
from test_helpers.utils import skip_if_trio

from inspect_ai.model import ChatMessageUser, ModelInfo, set_model_info
from inspect_ai.model._model_info import clear_model_info_cache
from inspect_ai.model._providers._bedrock_family import NovaReasoningConfig

pytest.importorskip("aiobotocore")
pytest.importorskip("botocore")

from inspect_ai.model._generate_config import GenerateConfig  # noqa: E402
from inspect_ai.model._providers.bedrock import BedrockAPI  # noqa: E402


def _make_nova_api(
    model_name: str = "amazon.nova-2-lite-v1:0",
) -> BedrockAPI:
    """Build a BedrockAPI bound to a Nova model without instantiating a session."""
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = model_name
    return api


def _make_claude_api() -> BedrockAPI:
    """Build a BedrockAPI bound to a Claude model."""
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = "anthropic.claude-3-sonnet-20240229-v1:0"
    return api


def _nova_high_effort_reasoning(api: BedrockAPI, config: GenerateConfig) -> bool:
    """Mirror the gate used in BedrockAPI.generate() for testability."""
    reasoning_cfg = api.reasoning_config(config)
    return (
        isinstance(api.family().effort, NovaReasoningConfig)
        and reasoning_cfg.get("reasoningConfig", {}).get("maxReasoningEffort") == "high"
    )


def test_nova_low_effort_keeps_max_tokens():
    """reasoning_effort='low' on Nova should NOT trigger the maxTokens=None path."""
    api = _make_nova_api()
    config = GenerateConfig(reasoning_effort="low", max_tokens=2048)
    assert _nova_high_effort_reasoning(api, config) is False


def test_nova_medium_effort_keeps_max_tokens():
    """reasoning_effort='medium' on Nova should NOT trigger the maxTokens=None path."""
    api = _make_nova_api()
    config = GenerateConfig(reasoning_effort="medium", max_tokens=2048)
    assert _nova_high_effort_reasoning(api, config) is False


def test_nova_high_effort_drops_max_tokens():
    """reasoning_effort='high' on Nova IS the only case that should drop maxTokens."""
    api = _make_nova_api()
    config = GenerateConfig(reasoning_effort="high", max_tokens=2048)
    assert _nova_high_effort_reasoning(api, config) is True


def test_nova_no_reasoning_keeps_max_tokens():
    """No reasoning_effort on Nova means no reasoningConfig at all → keep maxTokens."""
    api = _make_nova_api()
    config = GenerateConfig(max_tokens=2048)
    assert _nova_high_effort_reasoning(api, config) is False


@pytest.mark.parametrize(
    "model_name",
    [
        "amazon.nova-2-lite-v1:0",
        "us.amazon.nova-2-lite-v1:0",
        "global.amazon.nova-2-lite-v1:0",
        "amazon.nova-lite-1-5-v1:0",
    ],
)
def test_reasoning_capable_nova_models_emit_reasoning_config(model_name: str):
    api = _make_nova_api(model_name)

    assert api.reasoning_config(GenerateConfig(reasoning_effort="medium")) == {
        "reasoningConfig": {
            "type": "enabled",
            "maxReasoningEffort": "medium",
        }
    }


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
def test_nova_reasoning_effort_clamped_to_low_medium_high(
    effort: Literal["minimal", "low", "medium", "high", "xhigh", "max"],
    expected: str,
):
    """Nova 2 accepts only low/medium/high (#5933)."""
    api = _make_nova_api()
    assert api.reasoning_config(GenerateConfig(reasoning_effort=effort)) == {
        "reasoningConfig": {"type": "enabled", "maxReasoningEffort": expected}
    }


def test_nova_reasoning_effort_none_omits_reasoning_config():
    """reasoning_effort='none' must not enable Nova reasoning (#5933)."""
    api = _make_nova_api()
    config = GenerateConfig(reasoning_effort="none", max_tokens=2048)
    assert api.reasoning_config(config) == {}
    assert _nova_high_effort_reasoning(api, config) is False


@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_nova_effort_above_high_drops_max_tokens(
    effort: Literal["xhigh", "max"],
):
    """xhigh/max are sent as high, so they also require maxTokens to be unset."""
    api = _make_nova_api()
    config = GenerateConfig(reasoning_effort=effort, max_tokens=2048)
    assert _nova_high_effort_reasoning(api, config) is True


@pytest.mark.parametrize(
    "effort,warned",
    [("high", True), ("none", True), (None, False)],
)
def test_ergo_reasoning_effort_ignored_with_warning(
    effort: Literal["none", "high"] | None,
    warned: bool,
    monkeypatch: pytest.MonkeyPatch,
):
    """Converse has no effort control for Ergo, so effort is dropped with a warning."""
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_nova_api("global.amazon.ergo-1.0")

    assert api.reasoning_config(GenerateConfig(reasoning_effort=effort)) == {}
    assert len(warnings) == (1 if warned else 0)


@pytest.mark.parametrize(
    "model_name",
    [
        "us.deepseek.r1-v1:0",
        "us.meta.llama3-3-70b-instruct-v1:0",
        "mistral.mistral-large-2407-v1:0",
    ],
)
@pytest.mark.parametrize(
    "effort,warned",
    [("high", True), ("none", True), (None, False)],
)
def test_unrecognized_family_reasoning_effort_ignored_with_warning(
    model_name: str,
    effort: Literal["none", "high"] | None,
    warned: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A family the provider has no effort mapping for says so (#5302)."""
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_nova_api(model_name)

    assert api.reasoning_config(GenerateConfig(reasoning_effort=effort)) == {}
    assert len(warnings) == (1 if warned else 0)
    assert all(model_name in w and "reasoning_effort" in w for w in warnings)


def test_gpt_oss_reasoning_effort_none_does_not_warn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recognized family that sends nothing for `none` is not an ignored setting."""
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_nova_api("openai.gpt-oss-120b-1:0")

    assert api.reasoning_config(GenerateConfig(reasoning_effort="none")) == {}
    assert warnings == []


def test_registered_family_gets_its_effort_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model id that doesn't name its family uses the one registered for it."""
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    arn = "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123"
    api = _make_nova_api(arn)
    config = GenerateConfig(reasoning_effort="high")

    assert api.reasoning_config(config) == {}
    assert len(warnings) == 1 and f"set_model_info('{arn}'" in warnings[0]

    set_model_info(arn, ModelInfo(family="openai.gpt-oss-120b-1:0"))
    try:
        assert api.reasoning_config(config) == {"reasoning_effort": "high"}
        assert len(warnings) == 1
    finally:
        clear_model_info_cache()


def test_unsupported_nova_reasoning_effort_none_does_not_warn(
    monkeypatch: pytest.MonkeyPatch,
):
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_nova_api("us.amazon.nova-pro-v1:0")

    assert api.reasoning_config(GenerateConfig(reasoning_effort="none")) == {}
    assert warnings == []


@pytest.mark.parametrize(
    "model_name",
    [
        "amazon.nova-lite-v1:0",
        "us.amazon.nova-pro-v1:0",
        "amazon.nova-micro-v1:0",
        "amazon.nova-premier-v1:0",
    ],
)
def test_unsupported_nova_models_omit_reasoning_config_with_warning(
    model_name: str, monkeypatch: pytest.MonkeyPatch
):
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_nova_api(model_name)

    assert api.reasoning_config(GenerateConfig(reasoning_effort="high")) == {}
    assert warnings == [
        f"bedrock model '{model_name}' does not support "
        "'reasoning_effort'; ignoring it."
    ]
    assert (
        _nova_high_effort_reasoning(
            api, GenerateConfig(reasoning_effort="high", max_tokens=2048)
        )
        is False
    )


def test_unsupported_nova_without_reasoning_effort_does_not_warn(
    monkeypatch: pytest.MonkeyPatch,
):
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_nova_api("us.amazon.nova-pro-v1:0")

    assert api.reasoning_config(GenerateConfig()) == {}
    assert warnings == []


def test_claude_high_effort_keeps_max_tokens():
    """Claude is not Nova, so the Nova-specific high-effort path never fires."""
    api = _make_claude_api()
    config = GenerateConfig(reasoning_effort="high", max_tokens=2048)
    assert _nova_high_effort_reasoning(api, config) is False


def test_nova_top_k_uses_nova_inference_config_extension():
    api = _make_nova_api()
    config = GenerateConfig(top_k=50)
    fields = api._additional_model_request_fields(config, False)
    assert fields == {"inferenceConfig": {"topK": 50}}


def test_claude_top_k_keeps_existing_bedrock_shape():
    api = _make_claude_api()
    config = GenerateConfig(top_k=50)
    fields = api._additional_model_request_fields(config, False)
    assert fields == {"top_k": 50}


def test_adaptive_thinking_model_omits_top_k():
    api = _make_claude_api()
    config = GenerateConfig(top_k=50)
    fields = api._additional_model_request_fields(config, True)
    assert fields == {}


@pytest.mark.parametrize(
    "model_name,effort,expected_reasoning,expected_max_tokens",
    [
        ("us.amazon.nova-pro-v1:0", "high", False, 2048),
        ("us.amazon.nova-pro-v1:0", "low", False, 2048),
        ("amazon.nova-lite-v1:0", "high", False, 2048),
        ("amazon.nova-micro-v1:0", "high", False, 2048),
        ("amazon.nova-premier-v1:0", "high", False, 2048),
        ("global.amazon.nova-2-lite-v1:0", "high", True, None),
        ("us.amazon.nova-2-lite-v1:0", "low", True, 2048),
        ("amazon.nova-lite-1-5-v1:0", "medium", True, 2048),
        ("custom-nova-test", "medium", True, 2048),
        ("amazon.nova-future-test-v1:0", "medium", True, 2048),
        ("amazon.nova-pro-v2:0", "high", True, None),
        ("amazon.nova-2-lite-v1:0", "minimal", "low", 2048),
        ("amazon.nova-2-lite-v1:0", "xhigh", "high", None),
        ("amazon.nova-2-lite-v1:0", "max", "high", None),
        ("amazon.nova-2-lite-v1:0", "none", False, 2048),
        (
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-2-lite-v1:0",
            "medium",
            True,
            2048,
        ),
        (
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0",
            "high",
            False,
            2048,
        ),
    ],
)
@skip_if_trio
async def test_nova_generate_request(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    model_name: str,
    effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"],
    expected_reasoning: bool | str,
    expected_max_tokens: int | None,
) -> None:
    captured: dict[str, Any] = {}

    class Client:
        async def converse(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "output": {
                    "message": {"role": "assistant", "content": [{"text": "4"}]}
                },
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

    if model_name == "custom-nova-test":
        set_model_info(model_name, ModelInfo(family="amazon.nova-2-lite-v1:0"))
        request.addfinalizer(clear_model_info_cache)
    api = BedrockAPI(model_name=model_name, base_url=None, streaming=False)
    monkeypatch.setattr(api.session, "create_client", lambda **kwargs: Client())
    result = await api.generate(
        input=[ChatMessageUser(content="What is 2 + 2?")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(reasoning_effort=effort, max_tokens=2048),
    )
    assert isinstance(result, tuple)
    assert not isinstance(result[0], Exception)
    assert result[0].completion == "4"
    assert captured["modelId"] == model_name
    assert captured["inferenceConfig"].get("maxTokens") == expected_max_tokens
    fields = captured["additionalModelRequestFields"]
    if expected_reasoning:
        assert fields["reasoningConfig"] == {
            "type": "enabled",
            "maxReasoningEffort": effort
            if expected_reasoning is True
            else expected_reasoning,
        }
    else:
        assert "reasoningConfig" not in fields


@pytest.mark.parametrize(
    "model_name,model_args,max_tokens,expected_max_tokens,expected_read_timeout",
    [
        ("global.amazon.ergo-1.0", {}, None, None, 900),
        ("us.amazon.ergo-1.0", {}, None, None, 900),
        ("global.amazon.ergo-1.0", {"read_timeout": 30}, 4096, 4096, 30),
        # Nova gets a limit, because Bedrock's own default for it is 1,000 to 2,000
        ("amazon.nova-pro-v1:0", {}, None, 10_000, 900),
        ("us.amazon.nova-2-lite-v1:0", {}, None, 32_000, 900),
        # GPT-OSS reasons, and Bedrock's own default for it is 4,096
        ("openai.gpt-oss-120b-1:0", {}, None, 64_000, 900),
        # a family the provider doesn't know gets no limit and a long wait
        ("deepseek.v3.2", {}, None, None, 900),
        ("qwen.qwen3-32b-v1:0", {}, None, None, 900),
        ("deepseek.v3.2", {"read_timeout": 30}, 4096, 4096, 30),
        ("us.anthropic.claude-sonnet-4-6", {}, None, 32_000, 3600),
        # GPT reasons by default, so it gets no limit and a longer wait too
        ("us.openai.gpt-5.6-sol", {}, None, None, 1800),
        ("global.openai.gpt-6.2-sol", {"read_timeout": 30}, 4096, 4096, 30),
        # opaque profile ids identified as Ergo after the model is created
        ("custom-ergo-profile", {}, None, None, 900),
        ("custom-ergo-canonical", {}, None, None, 900),
    ],
)
@skip_if_trio
async def test_ergo_default_max_tokens_and_read_timeout(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    model_name: str,
    model_args: dict[str, Any],
    max_tokens: int | None,
    expected_max_tokens: int | None,
    expected_read_timeout: int,
) -> None:
    """The defaults each model's request reaches the client with.

    Ergo sends no output limit, so Bedrock applies the model's maximum; Claude
    gets the anthropic provider's default. Explicit max_tokens and
    read_timeout override them; each other family has its own defaults.
    """
    from inspect_ai.model import get_model

    captured: dict[str, Any] = {}
    client_kwargs: dict[str, Any] = {}

    class Client:
        async def converse(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "output": {
                    "message": {"role": "assistant", "content": [{"text": "4"}]}
                },
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

    def create_client(**kwargs: Any) -> Client:
        client_kwargs.update(kwargs)
        return Client()

    model = get_model(f"bedrock/{model_name}", streaming=False, **model_args)
    api = model.api
    assert isinstance(api, BedrockAPI)
    monkeypatch.setattr(api.session, "create_client", create_client)
    families = {
        "custom-ergo-profile": "global.amazon.ergo-1.0",
        "custom-ergo-canonical": "amazon/ergo-1.0",
    }
    if model_name in families:
        set_model_info(model_name, ModelInfo(family=families[model_name]))
        request.addfinalizer(clear_model_info_cache)
    output = await model.generate(
        "What is 2 + 2?", config=GenerateConfig(max_tokens=max_tokens, cache=False)
    )
    assert output.completion == "4"
    assert captured["inferenceConfig"].get("maxTokens") == expected_max_tokens
    assert client_kwargs["config"].read_timeout == expected_read_timeout


def test_explicit_null_read_timeout_is_rejected() -> None:
    """An explicit None is invalid, not a request for the default."""
    with pytest.raises(ValueError):
        BedrockAPI(
            model_name="global.amazon.ergo-1.0", base_url=None, read_timeout=None
        )


@pytest.mark.parametrize(
    "model_name,config,expected",
    [
        # the anthropic provider's 32k default, or 4k for Claude 3 and 3.5
        ("us.anthropic.claude-sonnet-4-6", GenerateConfig(), 32_000),
        ("anthropic.claude-3-5-sonnet-20241022-v2:0", GenerateConfig(), 4096),
        ("anthropic.claude-3-haiku-20240307-v1:0", GenerateConfig(), 4096),
        ("global.anthropic.claude-opus-5-5", GenerateConfig(), 32_000),
        # adaptive thinking adds room for the effort, capped per model
        (
            "us.anthropic.claude-sonnet-4-6",
            GenerateConfig(reasoning_effort="high"),
            48_000,
        ),
        (
            "global.anthropic.claude-opus-5-5",
            GenerateConfig(reasoning_effort="max"),
            128_000,
        ),
        (
            "us.anthropic.claude-sonnet-4-6",
            GenerateConfig(reasoning_effort="max"),
            128_000,
        ),
        # a thinking budget adds the budget
        (
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            GenerateConfig(reasoning_tokens=4096),
            36_096,
        ),
        (
            "anthropic.claude-opus-4-1-20250805-v1:0",
            GenerateConfig(reasoning_tokens=8000),
            32_000,
        ),
        # a request at xhigh/max effort gets the model's output limit
        ("us.anthropic.claude-opus-4-7", GenerateConfig(effort="max"), 128_000),
        # this provider does not turn thinking off, so the effort is not lowered
        (
            "us.anthropic.claude-opus-5",
            GenerateConfig(reasoning_effort="none", effort="max"),
            128_000,
        ),
        # reasoning_effort is sent as a budget before 4.6
        (
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            GenerateConfig(reasoning_effort="high"),
            48_000,
        ),
        # where this provider's thinking differs from the anthropic provider's:
        # reasoning_tokens becomes adaptive thinking on 4.7+
        (
            "us.anthropic.claude-opus-4-7",
            GenerateConfig(reasoning_tokens=2048),
            48_000,
        ),
        (
            "us.anthropic.claude-opus-4-7",
            GenerateConfig(reasoning_tokens=2048, effort="max"),
            128_000,
        ),
        # other families have their own default
        ("amazon.nova-pro-v1:0", GenerateConfig(reasoning_effort="high"), 10_000),
    ],
)
def test_claude_default_max_tokens(
    model_name: str, config: GenerateConfig, expected: int
) -> None:
    """Claude on Bedrock gets the anthropic provider's default max_tokens.

    The 2048 fallback cut off thinking and long tool calls (#5569). Sizes
    follow the thinking this provider sends.
    """
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = model_name
    # resolved the way Model.generate() resolves an unset max_tokens
    resolved = api.max_tokens_for_config(config)
    if resolved is None:
        resolved = api.max_tokens()
    assert resolved == expected


_PARITY_MODELS = [
    ("us.anthropic.claude-sonnet-4-6", "claude-sonnet-4-6"),
    ("global.anthropic.claude-opus-5-5", "claude-opus-5-5"),
    ("anthropic.claude-opus-4-1-20250805-v1:0", "claude-opus-4-1-20250805"),
    ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5-20250929"),
]


@pytest.mark.parametrize(
    "bedrock_id,anthropic_name,config",
    [
        (bedrock_id, anthropic_name, config)
        for bedrock_id, anthropic_name in _PARITY_MODELS
        for config in [
            GenerateConfig(),
            GenerateConfig(effort="high"),
            GenerateConfig(effort="max"),
        ]
    ]
    + [
        # a thinking budget, on models that accept one
        (bedrock_id, anthropic_name, GenerateConfig(reasoning_tokens=4096))
        for bedrock_id, anthropic_name in _PARITY_MODELS
        if "opus-5" not in bedrock_id
    ]
    + [
        # adaptive thinking, on models that have it
        (bedrock_id, anthropic_name, GenerateConfig(reasoning_effort="high"))
        for bedrock_id, anthropic_name in _PARITY_MODELS[:2]
    ],
)
def test_claude_default_max_tokens_match_anthropic_provider(
    bedrock_id: str, anthropic_name: str, config: GenerateConfig
) -> None:
    """Where both providers send the same thinking, they size it the same."""
    from inspect_ai.model._providers.anthropic import AnthropicAPI

    bedrock = BedrockAPI.__new__(BedrockAPI)
    bedrock.model_name = bedrock_id
    anthropic = AnthropicAPI(model_name=anthropic_name, api_key="test-key")
    assert bedrock.max_tokens_for_config(config) == anthropic.max_tokens_for_config(
        config
    )


@pytest.mark.parametrize(
    "model_name,model_args,max_tokens,expected",
    [
        ("us.anthropic.claude-sonnet-4-6", {}, 32_000, 3600),
        ("us.anthropic.claude-sonnet-4-6", {}, 8000, 3600),
        ("us.anthropic.claude-sonnet-4-6", {}, 2048, 60),
        ("us.anthropic.claude-sonnet-4-6", {"read_timeout": 120}, 32_000, 120),
        ("amazon.nova-pro-v1:0", {}, 8000, 900),
        ("openai.gpt-oss-120b-1:0", {}, None, 900),
        ("deepseek.v3.2", {}, 2048, 900),
        ("global.amazon.ergo-1.0", {}, None, 900),
    ],
)
def test_claude_read_timeout(
    model_name: str,
    model_args: dict[str, Any],
    max_tokens: int | None,
    expected: int,
) -> None:
    """Converse sends nothing until Claude finishes, so long requests wait longer.

    Claude writes about 90 tokens per second on Bedrock: 8,000 tokens timed
    out at 60s, while 4,096 or fewer finish inside it.
    """
    api = BedrockAPI(model_name=model_name, base_url=None, **model_args)
    config = GenerateConfig(max_tokens=max_tokens)
    assert api.resolved_read_timeout(config) == expected


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("meta.llama3-1-405b-instruct-v1:0", 4096),
        ("us.meta.llama3-2-90b-instruct-v1:0", 4096),
        # Bedrock accepts 8,192 for these three
        ("meta.llama3-1-8b-instruct-v1:0", 8192),
        ("meta.llama3-1-70b-instruct-v1:0", 8192),
        ("us.meta.llama3-3-70b-instruct-v1:0", 8192),
        # the 8B and 70B Llama 3 models can output no more than 2,048 tokens
        ("meta.llama3-70b-instruct-v1:0", 2048),
        ("meta.llama3-8b-instruct-v1:0", 2048),
        ("mistral.mistral-large-2402-v1:0", 8192),
        ("mistral.mistral-large-2407-v1:0", 8192),
        ("amazon.nova-lite-v1:0", 10_000),
        ("us.amazon.nova-2-lite-v1:0", 32_000),
        # a Nova name that doesn't say which model it is may be a first Nova
        ("amazon/nova-pro", 10_000),
        (
            "arn:aws:bedrock:us-east-1:123456789012:default-prompt-router/amazon.nova:1",
            10_000,
        ),
        ("openai.gpt-oss-20b-1:0", 64_000),
        ("us.meta.llama4-scout-17b-instruct-v1:0", 8192),
        ("mistral.mistral-7b-instruct-v0:2", 8192),
        ("mistral.mixtral-8x7b-instruct-v0:1", 4096),
        ("writer.palmyra-x4-v1:0", 8192),
        ("us.writer.palmyra-x5-v1:0", 8192),
        # no limit is sent for a family the provider doesn't know
        ("mistral.mistral-small-2402-v1:0", None),
        ("us.deepseek.r1-v1:0", None),
        ("writer.palmyra-vision-7b", None),
        # Mistral Large 3 accepts far more than the 2024 models' 8,192 tokens
        ("mistral.mistral-large-3-675b-instruct", None),
    ],
)
def test_default_max_tokens_by_family(model_name: str, expected: int | None) -> None:
    assert _make_nova_api(model_name).max_tokens() == expected


@pytest.mark.parametrize(
    "model_name,expected",
    [
        # Claude gets earlier reasoning back as text
        (
            "us.anthropic.claude-sonnet-4-6",
            {"text": "<think>\nthinking it over\n</think>"},
        ),
        (
            "amazon.nova-2-lite-v1:0",
            {"reasoningContent": {"reasoningText": {"text": "thinking it over"}}},
        ),
    ],
)
@skip_if_trio
async def test_reasoning_replay_by_family(
    monkeypatch: pytest.MonkeyPatch, model_name: str, expected: dict[str, Any]
) -> None:
    from inspect_ai._util.content import ContentReasoning, ContentText
    from inspect_ai.model import ChatMessageAssistant

    captured: dict[str, Any] = {}

    class Client:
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

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

    api = BedrockAPI(model_name=model_name, base_url=None, streaming=False)
    monkeypatch.setattr(api.session, "create_client", lambda **kwargs: Client())
    await api.generate(
        input=[
            ChatMessageUser(content="hello"),
            ChatMessageAssistant(
                content=[
                    ContentReasoning(reasoning="thinking it over"),
                    ContentText(text="hi"),
                ]
            ),
            ChatMessageUser(content="and again"),
        ],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=2048, cache_prompt=False),
    )
    assert captured["messages"][1]["content"][0] == expected
