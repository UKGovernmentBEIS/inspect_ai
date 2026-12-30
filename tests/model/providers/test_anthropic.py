import json
import types
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, create_autospec, patch

import pytest
from test_helpers.output_cache import check_output_cache_round_trip
from test_helpers.utils import (
    setenv_if_unset,
    skip_if_no_anthropic,
    skip_if_no_bedrock,
    skip_if_no_vertex,
)

from inspect_ai import Task, eval
from inspect_ai._util.content import (
    Content,
    ContentReasoning,
    ContentText,
    ContentToolUse,
)
from inspect_ai.dataset._dataset import Sample
from inspect_ai.model import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    get_model,
)
from inspect_ai.model._internal import content_internal_tag
from inspect_ai.model._providers._claude import (
    Adaptive,
    AdaptiveOnly,
    Budget,
    parse_claude_model,
)
from inspect_ai.model._providers.anthropic import (
    AnthropicAPI,
    _content_list,
)
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import ToolCall, ToolFunction, ToolInfo, code_execution, memory
from inspect_ai.tool._tool_params import ToolParam, ToolParams


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_api() -> None:
    model = get_model(
        "anthropic/claude-sonnet-4-6",
        config=GenerateConfig(
            frequency_penalty=0.0,
            stop_seqs=None,
            max_tokens=50,
            presence_penalty=0.0,
            seed=None,
            temperature=0.0,
        ),
    )

    message = "This is a test string. What are you?"
    response = await model.generate(input=message)
    assert len(response.completion) >= 1


@skip_if_no_anthropic
async def test_anthropic_output_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    await check_output_cache_round_trip(
        "anthropic/claude-haiku-4-5", monkeypatch, tmp_path
    )


@skip_if_no_anthropic
def test_anthropic_effort() -> None:
    log = eval(
        Task(dataset=[Sample(input="Please tell a story about toys.")]),
        # effort without a thinking config; Opus 5.5 always adds adaptive
        # thinking (see test_anthropic_opus_5_5_generate_live)
        model="anthropic/claude-opus-4-8",
        effort="low",
    )[0]
    assert log.status == "success"


def test_anthropic_oauth_beta_preserved_with_effort() -> None:
    """Test that OAuth beta header is preserved when per-request betas are added.

    When using ANTHROPIC_AUTH_TOKEN, the client sets oauth-2025-04-20 as a
    default header. Per-request extra_headers must not overwrite it.
    """
    import os

    orig = os.environ.get("ANTHROPIC_AUTH_TOKEN")
    try:
        os.environ["ANTHROPIC_AUTH_TOKEN"] = "test-oauth-token"
        os.environ.setdefault("ANTHROPIC_API_KEY", "sk-test-dummy")
        model = get_model("anthropic/claude-opus-4-5")
        api: Any = model.api
        # Verify client has the OAuth beta as a default header
        client_beta = getattr(api.client, "_custom_headers", {}).get(
            "anthropic-beta", ""
        )
        assert "oauth-2025-04-20" in client_beta
        # Use effort to trigger per-request betas
        config = GenerateConfig(effort="low", max_tokens=64)
        _params, _extra_body, _headers, betas = api.completion_config(config)
        assert "effort-2025-11-24" in betas
        # The generate() method merges client betas - simulate that here
        if betas:
            if client_beta:
                for b in client_beta.split(","):
                    b = b.strip()
                    if b and b not in betas:
                        betas.insert(0, b)
        assert "oauth-2025-04-20" in betas, (
            "OAuth beta header must be preserved when per-request betas are set"
        )
    finally:
        if orig is not None:
            os.environ["ANTHROPIC_AUTH_TOKEN"] = orig
        else:
            os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)


def test_anthropic_oauth_client_accepts_caller_default_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for the OAuth branch's `default_headers` collision.

    `AsyncAnthropic() got multiple values for keyword argument
    'default_headers'` was raised whenever ANTHROPIC_AUTH_TOKEN is set and
    the caller passes its own default_headers via model_args (e.g. a
    per-session tracing header).
    """
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-oauth-token")
    caller_headers = {"x-session-id": "test-session"}
    api = AnthropicAPI(model_name="claude-sonnet-4-6", default_headers=caller_headers)
    custom_headers = cast(dict[str, str], api.client._custom_headers)
    assert custom_headers["x-session-id"] == "test-session"
    assert custom_headers["anthropic-beta"] == "oauth-2025-04-20"
    # the caller's own dict must not be mutated by the merge
    assert caller_headers == {"x-session-id": "test-session"}


def test_anthropic_oauth_client_merges_caller_anthropic_beta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The OAuth beta must survive a caller-supplied anthropic-beta header.

    When the caller's own default_headers already carries an
    `anthropic-beta` value, comma-join both rather than let either clobber
    the other (same merge `_beta_header_value` does for per-request betas).
    """
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "test-oauth-token")
    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        default_headers={"anthropic-beta": "context-1m-2025-08-07"},
    )
    custom_headers = cast(dict[str, str], api.client._custom_headers)
    betas = [b.strip() for b in custom_headers["anthropic-beta"].split(",")]
    assert betas == ["oauth-2025-04-20", "context-1m-2025-08-07"]


def test_anthropic_api_key_client_forwards_caller_default_headers_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the non-OAuth (API key) branch.

    It is untouched by the OAuth merge above and keeps forwarding a
    caller's default_headers as given.
    """
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        api_key="test-key",
        default_headers={"x-session-id": "test-session"},
    )
    custom_headers = cast(dict[str, str], api.client._custom_headers)
    assert custom_headers == {"x-session-id": "test-session"}


def test_anthropic_credential_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit api_key must take precedence over ambient ANTHROPIC_AUTH_TOKEN."""
    # 1. Explicit api_key wins even if ANTHROPIC_AUTH_TOKEN and ANTHROPIC_API_KEY are set
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-key")
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="explicit-key")
    assert getattr(api.client, "api_key", None) == "explicit-key"
    assert getattr(api.client, "auth_token", None) is None

    # 2. When no explicit api_key is supplied, ANTHROPIC_AUTH_TOKEN takes precedence over ANTHROPIC_API_KEY
    api_token = AnthropicAPI(model_name="claude-sonnet-4-6")
    assert getattr(api_token.client, "auth_token", None) == "ambient-token"
    assert getattr(api_token.client, "api_key", None) is None

    # 3. When neither explicit api_key nor ANTHROPIC_AUTH_TOKEN is present, ANTHROPIC_API_KEY is used
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    api_env_key = AnthropicAPI(model_name="claude-sonnet-4-6")
    assert getattr(api_env_key.client, "api_key", None) == "ambient-key"
    assert getattr(api_env_key.client, "auth_token", None) is None

    # 4. Credential rotation / override via self.api_key takes precedence over ambient ANTHROPIC_AUTH_TOKEN
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-token")
    api_hook = AnthropicAPI(model_name="claude-sonnet-4-6")
    assert getattr(api_hook.client, "auth_token", None) == "ambient-token"
    api_hook.api_key = "rotated-key"
    api_hook.initialize()
    assert getattr(api_hook.client, "api_key", None) == "rotated-key"
    assert getattr(api_hook.client, "auth_token", None) is None

    # 5. An environment-derived key is not treated as explicit on reinitialization,
    # so rotating from ANTHROPIC_API_KEY to ANTHROPIC_AUTH_TOKEN still works
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    api_rotate = AnthropicAPI(model_name="claude-sonnet-4-6")
    assert getattr(api_rotate.client, "api_key", None) == "ambient-key"
    assert api_rotate.api_key is None
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "rotated-token")
    api_rotate.initialize()
    assert getattr(api_rotate.client, "auth_token", None) == "rotated-token"
    assert getattr(api_rotate.client, "api_key", None) is None


def test_anthropic_extra_headers_not_mutated_across_calls() -> None:
    """Ensure per-call extra_headers are stable across repeated use."""
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    config = GenerateConfig(
        max_tokens=64,
        extra_headers={
            "anthropic_beta": "context-1m-2025-08-07",
            "x-test-header": "value",
        },
    )

    for _ in range(2):
        _params, _extra_body, headers, betas = api.completion_config(config)
        assert headers == {"x-test-header": "value"}
        assert betas == ["context-1m-2025-08-07"]
        assert config.extra_headers == {
            "anthropic_beta": "context-1m-2025-08-07",
            "x-test-header": "value",
        }


@pytest.mark.anyio
async def test_anthropic_count_tokens_passes_extra_headers() -> None:
    """count_tokens must honor config.extra_headers like generate does.

    Proxies/gateways rely on per-request headers for attribution; before this,
    count_tokens calls silently dropped them (and any anthropic-beta values
    they carried).
    """
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    mock_count = AsyncMock(return_value=types.SimpleNamespace(input_tokens=7))
    api.client.messages.count_tokens = mock_count  # type: ignore[method-assign]

    config = GenerateConfig(
        extra_headers={
            "anthropic_beta": "context-1m-2025-08-07",
            "x-test-header": "value",
        }
    )
    count = await api.count_tokens([ChatMessageUser(content="hello")], config)
    assert count == 7

    kwargs = mock_count.call_args.kwargs
    assert kwargs["extra_headers"] == {
        "x-test-header": "value",
        "anthropic-beta": "context-1m-2025-08-07",
    }
    # config must not be mutated
    assert config.extra_headers == {
        "anthropic_beta": "context-1m-2025-08-07",
        "x-test-header": "value",
    }

    # no config -> no extra_headers kwarg at all
    mock_count.reset_mock()
    await api.count_tokens([ChatMessageUser(content="hello")])
    assert "extra_headers" not in mock_count.call_args.kwargs

    # client default betas (e.g. oauth-2025-04-20 via ANTHROPIC_AUTH_TOKEN)
    # must be folded into a per-request anthropic-beta header, since a
    # per-request header overrides the client default rather than merging
    mock_count.reset_mock()
    api.client._custom_headers = {"anthropic-beta": "oauth-2025-04-20"}
    await api.count_tokens([ChatMessageUser(content="hello")], config)
    assert mock_count.call_args.kwargs["extra_headers"]["anthropic-beta"] == (
        "oauth-2025-04-20,context-1m-2025-08-07"
    )


@pytest.mark.anyio
async def test_anthropic_bedrock_count_tokens_uses_local_estimate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Bedrock has no count_tokens endpoint; use the local estimate.

    The Anthropic SDK raises ``Token counting is not supported in Bedrock yet``
    from ``AsyncAnthropicBedrock.messages.count_tokens``. Compaction estimates
    tokens before generate, so that error fires locally with dummy AWS
    credentials (issue #6144).
    """
    config = tmp_path / "config"
    config.write_text(
        "[profile offline]\nregion=us-east-1\n"
        "aws_access_key_id=offline\naws_secret_access_key=offline\n"
    )
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)

    model = get_model(
        "anthropic/bedrock/us.anthropic.claude-sonnet-4-6",
        aws_profile="offline",
        streaming=False,
        memoize=False,
    )
    assert isinstance(model.api, AnthropicAPI)
    assert model.api.is_bedrock()

    count = await model.count_tokens("hello")
    assert isinstance(count, int)
    assert count >= 1


_FULL_THINKING_BETA = "dev-full-thinking-2025-05-14"


def test_anthropic_full_thinking_removes_display_adaptive() -> None:
    """The dev-full-thinking beta only takes effect when 'display' is absent.

    See the Anthropic thinking.display param: it defaults to 'omitted' on 4.7
    and 'summarized' elsewhere, but the dev-full-thinking beta is ignored unless
    the param is omitted entirely. So when that beta is present we must drop it.
    """
    api = AnthropicAPI(
        model_name="claude-opus-4-7", api_key="test-key", betas=[_FULL_THINKING_BETA]
    )
    config = GenerateConfig(max_tokens=64, reasoning_effort="high")
    params, _extra_body, _headers, betas = api.completion_config(config)
    assert _FULL_THINKING_BETA in betas
    assert params["thinking"]["type"] == "adaptive"
    assert "display" not in params["thinking"]


def test_anthropic_full_thinking_removes_display_budget() -> None:
    """Same removal applies on the pre-4.6 extended-thinking (budget) path."""
    api = AnthropicAPI(
        model_name="claude-sonnet-4-6", api_key="test-key", betas=[_FULL_THINKING_BETA]
    )
    config = GenerateConfig(max_tokens=64, reasoning_tokens=2048)
    params, _extra_body, _headers, _betas = api.completion_config(config)
    assert params["thinking"]["type"] == "enabled"
    assert "display" not in params["thinking"]


def test_anthropic_thinking_keeps_display_without_full_thinking_beta() -> None:
    """Without the beta, 'display' stays 'summarized' on both thinking paths."""
    adaptive = AnthropicAPI(model_name="claude-opus-4-7", api_key="test-key")
    params, _e, _h, _b = adaptive.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="high")
    )
    assert params["thinking"]["display"] == "summarized"

    budget = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    params, _e, _h, _b = budget.completion_config(
        GenerateConfig(max_tokens=64, reasoning_tokens=2048)
    )
    assert params["thinking"]["display"] == "summarized"


@pytest.mark.parametrize(
    "model_name,thinking_type",
    [
        # 4.7+ run adaptive thinking by default and accept `disabled`
        ("claude-opus-5", "disabled"),
        ("claude-sonnet-5", "disabled"),
        ("claude-opus-4-8", "disabled"),
        ("claude-opus-4-7", "disabled"),
        ("claude-haiku-5-5", "disabled"),
        ("anthropic.claude-haiku-5-5", "disabled"),
        # Sonnet 5.5 rejects `disabled`; `between_tools` is its lowest setting
        ("claude-sonnet-5-5", "between_tools"),
        ("anthropic.claude-sonnet-5-5", "between_tools"),
        # Fable/Mythos 5 and Opus 5.5 always think and reject `disabled` —
        # leave thinking unset
        ("claude-fable-5", None),
        ("claude-mythos-5", None),
        ("claude-fable-5-1", None),
        ("claude-mythos-5-1", None),
        ("claude-opus-5-5", None),
        # pre-4.7 default to no thinking — omitting the field already means off
        ("claude-sonnet-4-6", None),
        ("claude-sonnet-4-5", None),
        ("claude-haiku-4-5", None),
    ],
)
def test_anthropic_reasoning_effort_none_disables_thinking(
    model_name: str, thinking_type: str | None
) -> None:
    """`reasoning_effort="none"` turns thinking off only where it applies.

    Sends `thinking:{type:"disabled"}` where thinking is on by default and can be
    turned off (Claude 4.7+, excluding Fable/Mythos and Opus 5.5), and
    `between_tools` on Sonnet 5.5; omits it otherwise.
    """
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none")
    )
    if thinking_type is not None:
        assert params["thinking"] == {"type": thinking_type}
    else:
        assert "thinking" not in params


def test_anthropic_reasoning_effort_high_still_adaptive_on_sonnet_5() -> None:
    """A real effort still routes to adaptive thinking on Sonnet 5 (not disabled)."""
    api = AnthropicAPI(model_name="claude-sonnet-5", api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="high")
    )
    assert params["thinking"]["type"] == "adaptive"


@pytest.mark.parametrize("model_name", ["claude-opus-5", "claude-haiku-5-5"])
@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_anthropic_opus_5_disabled_thinking_clamps_effort(
    model_name: str,
    effort: Literal["xhigh", "max"],
    _warn_once_messages: list[str],
) -> None:
    """Opus 5 / Haiku 5.5 reject disabled thinking above `high`; clamp to `high`."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none", effort=effort)
    )
    assert params["thinking"] == {"type": "disabled"}
    assert params["output_config"]["effort"] == "high"
    assert any(
        model_name in m and "clamping effort to 'high'" in m
        for m in _warn_once_messages
    )


@pytest.mark.parametrize("effort", ["xhigh", "max"])
def test_anthropic_sonnet_5_5_between_tools_clamps_effort(
    effort: Literal["xhigh", "max"],
    _warn_once_messages: list[str],
) -> None:
    """Sonnet 5.5 rejects `between_tools` with effort above `high`; clamp to `high`."""
    api = AnthropicAPI(model_name="claude-sonnet-5-5", api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none", effort=effort)
    )
    assert params["thinking"] == {"type": "between_tools"}
    assert params["output_config"]["effort"] == "high"
    assert any(
        "claude-sonnet-5-5" in m and "clamping effort to 'high'" in m
        for m in _warn_once_messages
    )


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_anthropic_sonnet_5_5_between_tools_keeps_effort_at_or_below_high(
    effort: Literal["low", "medium", "high"],
) -> None:
    """Effort at or below `high` passes through unclamped with `between_tools`."""
    api = AnthropicAPI(model_name="claude-sonnet-5-5", api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none", effort=effort)
    )
    assert params["thinking"] == {"type": "between_tools"}
    assert params["output_config"]["effort"] == effort


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_anthropic_sonnet_5_5_reasoning_effort_is_adaptive(
    effort: Literal["low", "medium", "high", "xhigh", "max"],
) -> None:
    """A real reasoning effort routes to adaptive thinking on Sonnet 5.5."""
    api = AnthropicAPI(model_name="claude-sonnet-5-5", api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort=effort)
    )
    assert params["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert params["output_config"]["effort"] == effort


@pytest.mark.parametrize("model_name", ["claude-opus-4-8", "claude-sonnet-5"])
def test_anthropic_disabled_thinking_keeps_high_effort_elsewhere(
    model_name: str,
) -> None:
    """Opus 4.8 / Sonnet 5 accept disabled thinking with effort above `high`."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none", effort="xhigh")
    )
    assert params["thinking"] == {"type": "disabled"}
    assert params["output_config"]["effort"] == "xhigh"


@pytest.mark.parametrize("model_name", ["claude-opus-5", "claude-haiku-5-5"])
def test_anthropic_opus_5_disabled_thinking_keeps_high_effort(model_name: str) -> None:
    """Effort at or below `high` passes through unclamped on Opus 5 / Haiku 5.5."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none", effort="high")
    )
    assert params["thinking"] == {"type": "disabled"}
    assert params["output_config"]["effort"] == "high"


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_anthropic_haiku_5_5_reasoning_effort_is_adaptive(
    effort: Literal["low", "medium", "high", "xhigh", "max"],
) -> None:
    """A real reasoning effort routes to adaptive thinking on Haiku 5.5."""
    api = AnthropicAPI(model_name="claude-haiku-5-5", api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort=effort)
    )
    assert params["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert params["output_config"]["effort"] == effort


@pytest.mark.parametrize("model_name", ["claude-opus-5-5", "claude-fable-5-1"])
@pytest.mark.parametrize("effort", ["low", "xhigh"])
def test_anthropic_reasoning_effort_none_keeps_effort_where_thinking_always_on(
    model_name: str, effort: Literal["low", "xhigh"]
) -> None:
    """Models that can't disable thinking omit `thinking` and keep the configured effort.

    `xhigh` pins the divergence from Opus 5, which clamps effort to `high` when
    it disables thinking.
    """
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none", effort=effort)
    )
    assert "thinking" not in params
    assert params["output_config"]["effort"] == effort


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_anthropic_opus_5_5_reasoning_effort_is_adaptive(
    effort: Literal["low", "medium", "high", "xhigh", "max"],
) -> None:
    """Opus 5.5 drives thinking through adaptive effort only; no budget is ever sent."""
    api = AnthropicAPI(model_name="claude-opus-5-5", api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort=effort)
    )
    assert params["thinking"]["type"] == "adaptive"
    assert "budget_tokens" not in params["thinking"]
    assert params["output_config"]["effort"] == effort


def test_anthropic_opus_5_5_rejects_reasoning_tokens() -> None:
    """An explicit thinking budget fails fast on Opus 5.5 (the API 400s on it)."""
    from inspect_ai._util.error import PrerequisiteError

    api = AnthropicAPI(model_name="claude-opus-5-5", api_key="test-key")
    with pytest.raises(PrerequisiteError):
        api.completion_config(GenerateConfig(max_tokens=64, reasoning_tokens=1024))


@pytest.mark.parametrize(
    "header_key", ["anthropic_beta", "anthropic-beta", "Anthropic-Beta"]
)
def test_anthropic_full_thinking_beta_via_extra_header(header_key: str) -> None:
    """The beta is honored via extra_headers in both header spellings.

    The underscore form is Inspect's convention; the hyphen form is the literal
    Anthropic header name. Both must be parsed into betas so the beta is both
    detected (for display removal) and forwarded, rather than silently dropped.
    """
    api = AnthropicAPI(model_name="claude-opus-4-7", api_key="test-key")
    config = GenerateConfig(
        max_tokens=64,
        reasoning_effort="high",
        extra_headers={header_key: _FULL_THINKING_BETA},
    )
    params, _extra_body, headers, betas = api.completion_config(config)
    assert _FULL_THINKING_BETA in betas
    assert header_key not in headers
    assert "display" not in params["thinking"]


def test_anthropic_full_thinking_beta_via_client_default_header() -> None:
    """The beta is honored when set as a client default header.

    Client default betas (e.g. oauth-2025-04-20) are only merged into the
    per-request betas list after completion_config returns, so detection must
    consult them directly rather than relying on the returned betas.
    """
    api = AnthropicAPI(model_name="claude-opus-4-7", api_key="test-key")
    # original casing is preserved by the SDK; detection must be case-insensitive
    cast(dict[str, str], api.client._custom_headers)["Anthropic-Beta"] = (
        _FULL_THINKING_BETA
    )
    config = GenerateConfig(max_tokens=64, reasoning_effort="high")
    params, _extra_body, _headers, _betas = api.completion_config(config)
    assert "display" not in params["thinking"]


@pytest.mark.parametrize("reasoning_effort", [None, "none"])
def test_anthropic_client_default_betas_unread_without_thinking(
    reasoning_effort: Literal["none"] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request that sends no thinking config does not read the client's default betas.

    A client can hold a header value that isn't a string there (the SDK's
    `omit` removes a header), which the lookup cannot split.
    """
    api = AnthropicAPI(model_name="claude-opus-4-7", api_key="test-key")

    def unread() -> list[str]:
        raise AssertionError("client default betas were read")

    monkeypatch.setattr(api, "_client_default_betas", unread)
    config = GenerateConfig(max_tokens=64, reasoning_effort=reasoning_effort)
    params, _extra_body, _headers, _betas = api.completion_config(config)
    assert params.get("thinking", {}).get("type") != "adaptive"


@skip_if_no_anthropic
def test_anthropic_should_retry() -> None:
    import httpx2
    from anthropic import APIStatusError

    # scaffold for should_retry
    model = get_model("anthropic/claude-sonnet-4-6")
    response = httpx2.Response(
        status_code=405, request=httpx2.Request("GET", "https://example.com")
    )

    # check whether we handle overloaded_error correctly
    ex = APIStatusError(
        "error", response=response, body={"error": {"type": "overloaded_error"}}
    )
    assert model.api.should_retry(ex)

    # check whether we handle body not being a dict (will raise if we don't)
    ex = APIStatusError("error", response=response, body="error")
    model.api.should_retry(ex)

    # check whether we handle error not being a dict (will raise if we don't)
    ex = APIStatusError("error", response=response, body={"error": "error"})
    model.api.should_retry(ex)

    # truncated request body (TCP interruption) should be retried
    truncation_response = httpx2.Response(
        status_code=400, request=httpx2.Request("POST", "https://example.com")
    )
    ex = APIStatusError(
        "error",
        response=truncation_response,
        body={
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "The request body is not valid JSON: unexpected end of data: line 1 column 18030593 (char 18030592)",
            },
        },
    )
    assert model.api.should_retry(ex)

    # genuine 400 errors should NOT be retried
    genuine_400_response = httpx2.Response(
        status_code=400, request=httpx2.Request("POST", "https://example.com")
    )
    ex = APIStatusError(
        "error",
        response=genuine_400_response,
        body={
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "max_tokens: must be at least 1",
            },
        },
    )
    assert not model.api.should_retry(ex)

    # deterministic encoding errors (e.g. surrogate pairs) should NOT be retried
    ex = APIStatusError(
        "error",
        response=httpx2.Response(
            status_code=400, request=httpx2.Request("POST", "https://example.com")
        ),
        body={
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "The request body is not valid JSON: invalid high surrogate in string: line 1 column 73900 (char 73899)",
            },
        },
    )
    assert not model.api.should_retry(ex)


def test_anthropic_handle_bad_request_content_filter_apistatuserror() -> None:
    """Mid-stream content-filter errors arrive as a plain APIStatusError.

    The Anthropic SDK raises errors that occur after streaming has begun via
    `_make_status_error`; because the HTTP response was already 200, the SDK
    can't infer the 400 subclass, so the exception is the base APIStatusError
    rather than BadRequestError. handle_bad_request() must still convert
    "content filtering" messages into a content_filter refusal.
    """
    import httpx2
    from anthropic import APIStatusError

    from inspect_ai.model._model_output import ModelOutput

    api = AnthropicAPI(model_name="claude-opus-4-6", api_key="test-key")
    ex = APIStatusError(
        "Output blocked by content filtering policy",
        response=httpx2.Response(
            status_code=200,
            request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"),
        ),
        body={
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "Output blocked by content filtering policy",
            },
        },
    )

    result = api.handle_bad_request(ex)
    assert isinstance(result, ModelOutput)
    assert result.stop_reason == "content_filter"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error_type",
    [
        "invalid_request_error",
        # a type the provider cannot classify still routes through handle_bad_request
        "some_future_error",
    ],
)
async def test_anthropic_generate_handles_midstream_content_filter(
    error_type: str,
) -> None:
    """generate() must convert a mid-stream APIStatusError into a content_filter refusal.

    Regression: the outer `except APIStatusError` block previously only handled
    status_code == 413 and re-raised everything else, so content-filter errors
    that surfaced mid-stream killed the eval instead of becoming a refusal.
    """
    import httpx2
    from anthropic import APIStatusError

    from inspect_ai.model._model_output import ModelOutput

    api = AnthropicAPI(model_name="claude-opus-4-6", api_key="test-key")

    async def fake_perform(
        request: dict[str, Any],
        streaming: bool,
        tools: list[Any],
        config: GenerateConfig,
        pending_tool_uses: Any = None,
        pending_mcp_tool_uses: Any = None,
        span_recorder: Any = None,
        chain: Any = None,
    ) -> tuple[dict[str, Any], ModelOutput]:
        raise APIStatusError(
            "Output blocked by content filtering policy",
            response=httpx2.Response(
                status_code=200,
                request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"),
            ),
            body={
                "type": "error",
                "error": {
                    "type": error_type,
                    "message": "Output blocked by content filtering policy",
                },
            },
        )

    api._perform_request_and_continuations = fake_perform  # type: ignore[method-assign]

    output, _model_call = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"


@skip_if_no_anthropic
async def test_anthropic_count_tokens_single_tool_call() -> None:
    """Test counting tokens for a single assistant message with one tool call."""
    model = get_model("anthropic/claude-sonnet-4-6")

    # Create an assistant message with a single tool call (no tool result)
    assistant_msg = ChatMessageAssistant(
        content="I'll help you with that.",
        tool_calls=[
            ToolCall(
                id="toolu_test_123",
                function="test_function",
                arguments={"arg1": "value1"},
            )
        ],
    )

    # This should not raise - we're testing token counting for individual messages
    token_count = await model.api.count_tokens([assistant_msg])
    assert token_count > 0


@skip_if_no_anthropic
async def test_anthropic_count_tokens_multiple_tool_calls() -> None:
    """Test counting tokens for a single assistant message with multiple tool calls."""
    model = get_model("anthropic/claude-sonnet-4-6")

    # Create an assistant message with multiple tool calls (no tool results)
    assistant_msg = ChatMessageAssistant(
        content="I'll run multiple tools.",
        tool_calls=[
            ToolCall(
                id="toolu_test_abc",
                function="function_a",
                arguments={"x": 1},
            ),
            ToolCall(
                id="toolu_test_def",
                function="function_b",
                arguments={"y": 2},
            ),
            ToolCall(
                id="toolu_test_ghi",
                function="function_c",
                arguments={"z": 3},
            ),
        ],
    )

    # This should not raise - we're testing token counting for individual messages
    token_count = await model.api.count_tokens([assistant_msg])
    assert token_count > 0


@skip_if_no_anthropic
async def test_anthropic_count_tokens_single_tool_result() -> None:
    """Test counting tokens for a single tool result message (no preceding tool use)."""
    model = get_model("anthropic/claude-sonnet-4-6")

    # Create a tool result message without a preceding assistant message
    tool_msg = ChatMessageTool(
        content="Tool result content here",
        tool_call_id="toolu_test_xyz",
        function="some_function",
    )

    # This should not raise - we're testing token counting for individual messages
    token_count = await model.api.count_tokens([tool_msg])
    assert token_count > 0


@skip_if_no_anthropic
async def test_anthropic_count_tokens_multiple_reasoning_blocks() -> None:
    """count_tokens must not 400 on an assistant turn with multiple reasoning blocks.

    Reproduces the production compaction failure: when an assistant message
    carries more than one reasoning block, Anthropic's count_tokens rejects the
    second+ block with a 400 ("`thinking` or `redacted_thinking` blocks in the
    latest assistant message cannot be modified"). Compaction counts message
    subsets, so such a turn reaches count_tokens as the "latest assistant
    message" and trips the check. Verified end-to-end: without thinking
    neutralization this call 400s against the live API; with it, it succeeds.

    Real signatures only come from the API, so we generate first, then build the
    multi-reasoning-block message from the real reasoning content.
    """
    model = get_model(
        "anthropic/claude-opus-4-8",
        config=GenerateConfig(max_tokens=2048, reasoning_effort="medium"),
    )

    output = await model.generate("What is 17 * 23? Reason it through.")
    reasoning = (
        [c for c in output.message.content if isinstance(c, ContentReasoning)]
        if isinstance(output.message.content, list)
        else []
    )
    if not reasoning:
        pytest.skip("model did not emit a reasoning block for this prompt")

    # an assistant turn with two reasoning blocks — the shape that 400'd in
    # production; count it as a subset the way compaction does
    message = ChatMessageAssistant(
        content=[
            reasoning[0],
            reasoning[0].model_copy(deep=True),
            ContentText(text="The answer is 391."),
        ]
    )
    token_count = await model.api.count_tokens([message])
    assert token_count > 0


@skip_if_no_anthropic
async def test_anthropic_count_tokens_empty_reasoning_block() -> None:
    """count_tokens must not 400 on a reasoning block with empty text + signature.

    The other production error: a `ContentReasoning` with an empty summary and an
    empty signature reconstructs to a `thinking` block with empty `thinking` and
    empty `signature`, which the API rejects with "each thinking block must
    contain thinking". (An empty summary with a *valid* signature is accepted —
    it's the empty signature that triggers it.) This needs no real signature, so
    the input is deterministic. Verified end-to-end: without thinking
    neutralization this 400s against the live API; with it, it succeeds.
    """
    model = get_model("anthropic/claude-opus-4-8")
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(summary="", reasoning=""),
            ContentText(text="done"),
        ]
    )
    token_count = await model.api.count_tokens([message])
    assert token_count > 0


@skip_if_no_anthropic
async def test_anthropic_count_tokens_nonempty_thinking_empty_signature() -> None:
    """count_tokens must not 400 on a reasoning block with text but no signature.

    A third production shape (reported alongside the other two): a thinking block
    with *non-empty* summary text but an empty signature reconstructs to a
    `thinking` block with real `thinking` and empty `signature`, which the API
    rejects with "Invalid signature in thinking block" — distinct from the
    empty-text case's "each thinking block must contain thinking". Both stem from
    the same root cause (an empty signature), which is why neutralization strips
    every thinking block regardless of its signature. This needs no real
    signature, so the input is deterministic. Verified end-to-end: without
    neutralization this 400s against the live API; with it, it succeeds.
    """
    model = get_model("anthropic/claude-opus-4-8")
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(
                summary="I'm working through the relativePathTo test cases.",
                reasoning="",
            ),
            ContentText(text="done"),
        ]
    )
    token_count = await model.api.count_tokens([message])
    assert token_count > 0


def test_neutralize_thinking_for_token_counting() -> None:
    """Thinking/redacted blocks are replaced with text before count_tokens.

    Reproduces the two count_tokens 400s that compaction hit: an empty-summary
    thinking block ("each thinking block must contain thinking", from Claude
    4.7+ `display: "omitted"`) and a signature-bearing thinking block in a
    subset's latest assistant message ("blocks ... cannot be modified"). Both
    are dropped from the payload for a robust token estimate.
    """
    from inspect_ai.model._providers.anthropic import (
        neutralize_thinking_for_token_counting,
    )

    messages = [
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig-empty"},
                {"type": "text", "text": "hello"},
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "answer"},
                {"type": "thinking", "thinking": "some summary", "signature": "sig-2"},
            ],
        },
        {
            "role": "assistant",
            "content": [{"type": "redacted_thinking", "data": "opaque"}],
        },
        {"role": "user", "content": "unchanged"},
    ]

    result = neutralize_thinking_for_token_counting(messages)  # type: ignore[arg-type]

    def blocks(index: int) -> list[dict[str, Any]]:
        content = result[index]["content"]
        assert isinstance(content, list)
        return cast(list[dict[str, Any]], content)

    for msg in result:
        content = msg["content"]
        if isinstance(content, list):
            assert all(
                b.get("type") not in ("thinking", "redacted_thinking") for b in content
            )

    # empty-summary thinking dropped, sibling text preserved verbatim
    assert blocks(0) == [{"type": "text", "text": "hello"}]
    # non-empty summary converted to text (approximate token weight preserved)
    assert {"type": "text", "text": "some summary"} in blocks(1)
    # a message that was only redacted_thinking never becomes empty
    assert len(blocks(2)) == 1
    assert blocks(2)[0]["type"] == "text"
    # non-assistant messages are untouched
    assert result[3] == {"role": "user", "content": "unchanged"}


async def test_anthropic_count_tokens_strips_thinking_from_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """count_tokens never sends thinking blocks (or a `thinking` param) upstream.

    On a fresh process the thinking-block replay cache is empty, so
    ContentReasoning is reconstructed into a ThinkingBlockParam — exactly the
    cache-miss path that a deployed/resumed run hits. The reconstructed block
    must be neutralized before reaching the API.
    """
    from inspect_ai.model._providers.anthropic import AnthropicAPI

    api = AnthropicAPI(model_name="claude-opus-4-8", api_key="test-key")

    captured: dict[str, Any] = {}

    async def fake_count_tokens(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return types.SimpleNamespace(input_tokens=123)

    monkeypatch.setattr(api.client.messages, "count_tokens", fake_count_tokens)

    assistant = ChatMessageAssistant(
        content=[
            ContentReasoning(summary="a thinking summary", reasoning="fake-signature"),
            ContentText(text="the answer"),
        ]
    )

    count = await api.count_tokens([assistant])
    assert count == 123

    for msg in captured["messages"]:
        content = msg["content"]
        if isinstance(content, list):
            assert all(
                b.get("type") not in ("thinking", "redacted_thinking") for b in content
            )
    assert "thinking" not in captured


def test_pad_server_tool_blocks_for_token_counting() -> None:
    """Orphaned server tool blocks get a placeholder `server_tool_use` block.

    Reproduces the count_tokens 400s that compaction hit when a server tool
    result arrived in the turn after its use block (a client tool call cut the
    first turn short) and only the later message was counted: "unexpected
    `tool_use_id` found in `web_search_tool_result` blocks" and, for web search
    with dynamic filtering, "source tool ... not found for tool use block".
    """
    from anthropic.types import MessageParam

    from inspect_ai.model._providers.anthropic import (
        pad_server_tool_blocks_for_token_counting,
    )

    def caller(source: str | None) -> dict[str, Any]:
        if source is None:
            return {"type": "direct"}
        return {"type": "code_execution_20260120", "tool_id": source}

    def use(id: str, name: str, source: str | None = None) -> dict[str, Any]:
        return {
            "type": "server_tool_use",
            "id": id,
            "name": name,
            "input": {"query": "q"},
            "caller": caller(source),
        }

    def result(type: str, id: str, source: str | None = None) -> dict[str, Any]:
        return {
            "type": type,
            "tool_use_id": id,
            "content": [],
            "caller": caller(source),
        }

    def placeholder(
        id: str, name: str, caller: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        block = {"type": "server_tool_use", "id": id, "name": name, "input": {}}
        if caller is not None:
            block["caller"] = caller
        return block

    text = {"type": "text", "text": "done"}
    messages: list[dict[str, Any]] = [
        # result whose use block is in a message that is not being counted
        {
            "role": "assistant",
            "content": [result("web_search_tool_result", "s1"), text],
        },
        # dynamic filtering: a search issued from, and the result of, a code
        # execution call whose use block is in a message that is not being counted
        {
            "role": "assistant",
            "content": [
                use("s2", "web_search", source="c1"),
                result("web_search_tool_result", "s2", source="c1"),
                result("code_execution_tool_result", "c1"),
                text,
            ],
        },
        # dynamic filtering: neither the search's use block nor the code
        # execution call's is being counted
        {
            "role": "assistant",
            "content": [
                result("web_search_tool_result", "s3", source="c2"),
                result("code_execution_tool_result", "c2"),
            ],
        },
        {"role": "user", "content": "unchanged"},
        # complete span
        {
            "role": "assistant",
            "content": [
                use("s4", "web_search"),
                result("web_search_tool_result", "s4"),
            ],
        },
        # use and result in different messages, both being counted
        {"role": "assistant", "content": [use("c3", "code_execution")]},
        {"role": "assistant", "content": [result("code_execution_tool_result", "c3")]},
    ]

    padded = pad_server_tool_blocks_for_token_counting(
        cast(list[MessageParam], messages)
    )

    assert padded[0]["content"] == [
        placeholder("s1", "web_search", caller(None)),
        *messages[0]["content"],
    ]
    assert padded[1]["content"] == [
        placeholder("c1", "code_execution"),
        *messages[1]["content"],
    ]
    assert padded[2]["content"] == [
        placeholder("c2", "code_execution"),
        placeholder("s3", "web_search", caller("c2")),
        messages[2]["content"][0],
        messages[2]["content"][1],
    ]
    # everything else is untouched
    for index in range(3, len(messages)):
        assert padded[index] is messages[index]


# server tool blocks an assistant message can open with when a client tool call
# ended the prior turn while the server tool call was still running (the use
# blocks of "srvtoolu_ws1", "srvtoolu_ce1" and "srvtoolu_ce2" stay with the prior
# message), and the blocks count_tokens must send for that message counted on its
# own
_PRIOR_TURN_RESULTS: dict[str, tuple[list[dict[str, Any]], list[tuple[str, str]]]] = {
    "web_search": (
        [
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_ws1",
                "content": [],
            }
        ],
        [
            ("server_tool_use", "srvtoolu_ws1"),
            ("web_search_tool_result", "srvtoolu_ws1"),
        ],
    ),
    "dynamic_filtering": (
        [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_ws2",
                "name": "web_search",
                "input": {"query": "inspect ai"},
                "caller": {
                    "type": "code_execution_20260120",
                    "tool_id": "srvtoolu_ce1",
                },
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_ws2",
                "content": [],
                "caller": {
                    "type": "code_execution_20260120",
                    "tool_id": "srvtoolu_ce1",
                },
            },
            {
                "type": "code_execution_tool_result",
                "tool_use_id": "srvtoolu_ce1",
                "content": {
                    "type": "code_execution_result",
                    "stdout": "",
                    "stderr": "",
                    "return_code": 0,
                    "content": [],
                },
            },
        ],
        [
            ("server_tool_use", "srvtoolu_ce1"),
            ("server_tool_use", "srvtoolu_ws2"),
            ("web_search_tool_result", "srvtoolu_ws2"),
            ("code_execution_tool_result", "srvtoolu_ce1"),
        ],
    ),
    "dynamic_filtering_results_only": (
        [
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_ws3",
                "content": [],
                "caller": {
                    "type": "code_execution_20260120",
                    "tool_id": "srvtoolu_ce2",
                },
            },
            {
                "type": "code_execution_tool_result",
                "tool_use_id": "srvtoolu_ce2",
                "content": {
                    "type": "code_execution_result",
                    "stdout": "",
                    "stderr": "",
                    "return_code": 0,
                    "content": [],
                },
            },
        ],
        [
            ("server_tool_use", "srvtoolu_ce2"),
            ("server_tool_use", "srvtoolu_ws3"),
            ("web_search_tool_result", "srvtoolu_ws3"),
            ("code_execution_tool_result", "srvtoolu_ce2"),
        ],
    ),
}


def _prior_turn_result_message(blocks: list[dict[str, Any]]) -> ChatMessageAssistant:
    """An assistant message recorded as opening with a prior turn's results."""
    from inspect_ai._util.content import ContentToolUse
    from inspect_ai.model._providers.anthropic import (
        _ServerToolSpan,
        init_sample_anthropic_assistant_internal,
        record_server_tool_spans,
    )

    tool_types: dict[str, Literal["web_search", "code_execution"]] = {
        "web_search_tool_result": "web_search",
        "code_execution_tool_result": "code_execution",
    }
    results = [block for block in blocks if block["type"] in tool_types]
    message = ChatMessageAssistant(
        id="msg_tail",
        content=[
            *[
                ContentToolUse(
                    tool_type=tool_types[block["type"]],
                    id=block["tool_use_id"],
                    name=tool_types[block["type"]],
                    arguments="{}",
                    result="",
                )
                for block in results
            ],
            ContentText(text="done"),
        ],
    )
    init_sample_anthropic_assistant_internal()
    record_server_tool_spans(
        "msg_tail",
        [
            _ServerToolSpan(
                blocks=cast(Any, blocks),
                content_ids=[block["tool_use_id"] for block in results],
            )
        ],
    )
    return message


@pytest.mark.parametrize("case", list(_PRIOR_TURN_RESULTS))
async def test_anthropic_count_tokens_pads_prior_turn_server_tool_result(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """count_tokens sends a use block for a result recorded from a prior turn.

    When a client tool call ends a turn while a server tool call is still
    running, the result arrives in the next response and is recorded for that
    message alone (its use block replays with the prior message). Counting
    that message without the prior one must not send an orphaned result.
    """
    blocks, expected = _PRIOR_TURN_RESULTS[case]
    api = AnthropicAPI(model_name="claude-opus-4-8", api_key="test-key")

    captured: dict[str, Any] = {}

    async def fake_count_tokens(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return types.SimpleNamespace(input_tokens=123)

    monkeypatch.setattr(api.client.messages, "count_tokens", fake_count_tokens)

    assert await api.count_tokens([_prior_turn_result_message(blocks)]) == 123

    [message] = captured["messages"]
    assert [
        (b["type"], b.get("id") or b.get("tool_use_id")) for b in message["content"]
    ] == [*expected, ("text", None)]


@skip_if_no_anthropic
@pytest.mark.parametrize("case", list(_PRIOR_TURN_RESULTS))
async def test_anthropic_count_tokens_prior_turn_server_tool_result(case: str) -> None:
    """count_tokens must not 400 on a server tool result from a prior turn.

    Live counterpart of the test above: without padding, the API rejects the
    request with "unexpected `tool_use_id` found in `web_search_tool_result`
    blocks ... Each `web_search_tool_result` block must have a corresponding
    `server_tool_use` block before it." or, for web search with dynamic
    filtering, "source tool ... not found for tool use block".
    """
    blocks, _ = _PRIOR_TURN_RESULTS[case]
    model = get_model("anthropic/claude-opus-4-8")
    token_count = await model.api.count_tokens([_prior_turn_result_message(blocks)])
    assert token_count > 0


async def test_anthropic_continuation_preserves_server_tool_pairing() -> None:
    """Ensure continuation parsing preserves server tool-use/result pairing."""
    from anthropic import AsyncAnthropic
    from anthropic.types import (
        Message,
        ServerToolUseBlock,
        Usage,
        WebSearchToolResultBlock,
        WebSearchToolResultError,
    )

    head_message = Message(
        id="msg_head",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason="pause_turn",
        content=[
            ServerToolUseBlock(
                id="toolu_1",
                type="server_tool_use",
                name="web_search",
                input={"query": "inspect ai"},
            )
        ],
        usage=Usage(input_tokens=1, output_tokens=1),
    )
    tail_message = Message(
        id="msg_tail",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason="end_turn",
        content=[
            WebSearchToolResultBlock(
                type="web_search_tool_result",
                tool_use_id="toolu_1",
                content=WebSearchToolResultError(
                    type="web_search_tool_result_error",
                    error_code="unavailable",
                ),
            )
        ],
        usage=Usage(input_tokens=1, output_tokens=1),
    )

    api = create_autospec(AnthropicAPI, instance=True)
    api._batcher = None
    api.model_name = "claude-sonnet-4-6"
    api.service_model_name.return_value = "claude-sonnet-4-6"

    client = create_autospec(AsyncAnthropic, instance=True)
    client.messages.create = AsyncMock(side_effect=[head_message, tail_message])
    api.client = client

    # Bind the real method so recursive continuation calls work
    api._perform_request_and_continuations = types.MethodType(
        AnthropicAPI._perform_request_and_continuations, api
    )

    _, output = await api._perform_request_and_continuations(
        request={"messages": []},
        streaming=False,
        tools=[],
        config=GenerateConfig(),
    )

    tool_uses = [c for c in output.message.content if isinstance(c, ContentToolUse)]
    assert len(tool_uses) == 1
    assert tool_uses[0].id == "toolu_1"


def _pause_turn_chain_api(
    messages: list[Any], *, cache_diagnostics: bool = False
) -> tuple[AnthropicAPI, AsyncMock]:
    """An API whose client returns `messages` in turn, for continuation tests."""
    from anthropic import AsyncAnthropic

    api = create_autospec(AnthropicAPI, instance=True)
    api._batcher = None
    api.model_name = "claude-sonnet-4-6"
    api.service_model_name.return_value = "claude-sonnet-4-6"
    api.cache_diagnostics_enabled.return_value = cache_diagnostics

    client = create_autospec(AsyncAnthropic, instance=True)
    create = AsyncMock(side_effect=messages)
    client.messages.create = create
    api.client = client

    # Bind the real method so recursive continuation calls work
    api._perform_request_and_continuations = types.MethodType(
        AnthropicAPI._perform_request_and_continuations, api
    )
    return api, create


def _chain_message(index: int, stop_reason: str) -> Any:
    from anthropic.types import Message, TextBlock, Usage
    from anthropic.types.output_tokens_details import OutputTokensDetails

    return Message(
        id=f"msg_{index}",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason=cast(Any, stop_reason),
        content=[TextBlock(type="text", text=f"part {index}")],
        usage=Usage(
            input_tokens=10 * index,
            output_tokens=index,
            cache_creation_input_tokens=100 * index,
            cache_read_input_tokens=1000 * index,
            output_tokens_details=OutputTokensDetails(thinking_tokens=index),
        ),
    )


async def test_anthropic_pause_turn_chain_sums_usage() -> None:
    """Usage covers the head request and every pause_turn continuation."""
    api, create = _pause_turn_chain_api(
        [
            _chain_message(1, "pause_turn"),
            _chain_message(2, "pause_turn"),
            _chain_message(3, "end_turn"),
        ]
    )

    _, output = await api._perform_request_and_continuations(
        request={"messages": []},
        streaming=False,
        tools=[],
        config=GenerateConfig(),
    )

    assert create.await_count == 3
    assert output.stop_reason == "stop"
    assert output.message.text == "part 1\npart 2\npart 3"
    assert output.usage is not None
    assert output.usage.input_tokens == 10 + 20 + 30
    assert output.usage.output_tokens == 1 + 2 + 3
    assert output.usage.input_tokens_cache_write == 100 + 200 + 300
    assert output.usage.input_tokens_cache_read == 1000 + 2000 + 3000
    assert output.usage.reasoning_tokens == 1 + 2 + 3
    assert output.usage.total_tokens == 1111 * (1 + 2 + 3)
    # the context size is the head request's input, not the sum
    assert output.input_context_tokens == 10 + 100 + 1000


async def test_anthropic_pause_turn_shifts_client_tool_call_positions() -> None:
    """Client tool calls in a pause_turn continuation stay after head content."""
    from anthropic.types import (
        Message,
        ServerToolUseBlock,
        TextBlock,
        ToolUseBlock,
        Usage,
        WebSearchResultBlock,
        WebSearchToolResultBlock,
    )

    from inspect_ai.model._providers.anthropic import (
        assistant_internal,
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    arg = ToolParams(properties={"x": ToolParam(type="string")}, required=["x"])
    tools = [ToolInfo(name="my_tool", description="Test tool.", parameters=arg)]

    head = Message(
        id="msg_head",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason=cast(Any, "pause_turn"),
        content=[
            TextBlock(type="text", text="Searching..."),
            ServerToolUseBlock(
                type="server_tool_use",
                id="srvtoolu_1",
                name="web_search",
                input={"query": "inspect ai"},
            ),
            WebSearchToolResultBlock(
                type="web_search_tool_result",
                tool_use_id="srvtoolu_1",
                content=[
                    WebSearchResultBlock(
                        type="web_search_result",
                        url="https://example.com",
                        title="Example",
                        encrypted_content="enc",
                    )
                ],
            ),
        ],
        usage=Usage(input_tokens=10, output_tokens=5),
    )
    tail = Message(
        id="msg_tail",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason="tool_use",
        content=[
            TextBlock(type="text", text="Calling client tool."),
            ToolUseBlock(
                type="tool_use", id="toolu_1", name="my_tool", input={"x": "1"}
            ),
        ],
        usage=Usage(input_tokens=20, output_tokens=5),
    )

    api, create = _pause_turn_chain_api([head, tail])
    _, output = await api._perform_request_and_continuations(
        request={"messages": []},
        streaming=False,
        tools=tools,
        config=GenerateConfig(),
    )

    assert create.await_count == 2
    assert assistant_internal().client_tool_call_positions["toolu_1"] == 3
    order = [p["type"] for p in await assistant_message_block_params(output.message)]
    assert order == [
        "text",
        "server_tool_use",
        "web_search_tool_result",
        "text",
        "tool_use",
    ], order


async def test_anthropic_multi_pause_turn_shifts_interleaved_tool_call_positions() -> (
    None
):
    """Multiple pause_turn continuations accumulate offsets and keep interleaving."""
    from anthropic.types import Message, TextBlock, ThinkingBlock, ToolUseBlock, Usage

    from inspect_ai.model._providers.anthropic import (
        assistant_internal,
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    arg = ToolParams(properties={"x": ToolParam(type="string")}, required=["x"])
    tools = [ToolInfo(name="my_tool", description="Test tool.", parameters=arg)]

    pause_1 = Message(
        id="msg_1",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason=cast(Any, "pause_turn"),
        content=[
            TextBlock(type="text", text="p1a"),
            TextBlock(type="text", text="p1b"),
        ],
        usage=Usage(input_tokens=10, output_tokens=5),
    )
    pause_2 = Message(
        id="msg_2",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason=cast(Any, "pause_turn"),
        content=[TextBlock(type="text", text="p2a")],
        usage=Usage(input_tokens=20, output_tokens=5),
    )
    final = Message(
        id="msg_3",
        type="message",
        role="assistant",
        model="claude-sonnet-4-6",
        stop_reason="tool_use",
        content=[
            ThinkingBlock(type="thinking", thinking="t1", signature="sig1"),
            ToolUseBlock(
                type="tool_use", id="toolu_a", name="my_tool", input={"x": "1"}
            ),
            ThinkingBlock(type="thinking", thinking="t2", signature="sig2"),
            ToolUseBlock(
                type="tool_use", id="toolu_b", name="my_tool", input={"x": "2"}
            ),
        ],
        usage=Usage(input_tokens=30, output_tokens=10),
    )

    api, create = _pause_turn_chain_api([pause_1, pause_2, final])
    _, output = await api._perform_request_and_continuations(
        request={"messages": []},
        streaming=False,
        tools=tools,
        config=GenerateConfig(),
    )

    assert create.await_count == 3
    positions = assistant_internal().client_tool_call_positions
    assert positions["toolu_a"] == 4
    assert positions["toolu_b"] == 5
    order = [p["type"] for p in await assistant_message_block_params(output.message)]
    assert order == [
        "text",
        "text",
        "text",
        "thinking",
        "tool_use",
        "thinking",
        "tool_use",
    ], order


def _handled_continuation_error(kind: str) -> Exception:
    """An API error that generate() converts into a ModelOutput."""
    import httpx2
    from anthropic import APIStatusError, BadRequestError

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    if kind == "too_large":
        return APIStatusError(
            "Request too large",
            response=httpx2.Response(status_code=413, request=request),
            body=None,
        )
    message = {
        "prompt_too_long": "prompt is too long: 250000 tokens > 200000 maximum",
        "content_filter": "Output blocked by content filtering policy",
    }[kind]
    return BadRequestError(
        message,
        response=httpx2.Response(status_code=400, request=request),
        body={
            "type": "error",
            "error": {"type": "invalid_request_error", "message": message},
        },
    )


_HANDLED_ERROR_STOP_REASONS = {
    "prompt_too_long": "model_length",
    "content_filter": "content_filter",
    "too_large": "model_length",
}


@pytest.mark.parametrize("kind", list(_HANDLED_ERROR_STOP_REASONS))
async def test_anthropic_continuation_error_keeps_earlier_usage(kind: str) -> None:
    """A continuation error converted to an output keeps the billed heads' usage."""
    from anthropic import AsyncAnthropic

    from inspect_ai.model._model_output import ModelOutput

    api = AnthropicAPI(
        model_name="claude-sonnet-4-6", api_key="test-key", streaming=False
    )
    client = create_autospec(AsyncAnthropic, instance=True)
    create = AsyncMock(
        side_effect=[
            _chain_message(1, "pause_turn"),
            _chain_message(2, "pause_turn"),
            _handled_continuation_error(kind),
        ]
    )
    client.messages.create = create
    api.client = client

    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert create.await_count == 3
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == _HANDLED_ERROR_STOP_REASONS[kind]
    assert output.usage is not None
    assert output.usage.input_tokens == 10 + 20
    assert output.usage.output_tokens == 1 + 2
    assert output.usage.input_tokens_cache_write == 100 + 200
    assert output.usage.input_tokens_cache_read == 1000 + 2000
    assert output.usage.reasoning_tokens == 1 + 2
    assert output.input_context_tokens == 10 + 100 + 1000
    # earlier requests returned messages, so the converted error is no rejection
    assert not output._rejection


@pytest.mark.parametrize("kind", list(_HANDLED_ERROR_STOP_REASONS))
async def test_anthropic_initial_request_error_reports_no_usage(kind: str) -> None:
    """A rejected first request was not billed, so its output has no usage."""
    from anthropic import AsyncAnthropic

    from inspect_ai.model._model_output import ModelOutput

    api = AnthropicAPI(
        model_name="claude-sonnet-4-6", api_key="test-key", streaming=False
    )
    client = create_autospec(AsyncAnthropic, instance=True)
    client.messages.create = AsyncMock(side_effect=[_handled_continuation_error(kind)])
    api.client = client

    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == _HANDLED_ERROR_STOP_REASONS[kind]
    assert output.usage is None
    assert output.input_context_tokens is None
    assert output._rejection


def _diag_miss(reason: str, n: int) -> dict[str, Any]:
    return {"cache_miss_reason": {"type": reason, "cache_missed_input_tokens": n}}


def _thinking_drop(reason: str) -> dict[str, Any]:
    return {"type": "thinking_dropped", "reason": reason}


_DIAG_SYS = _diag_miss("system_changed", 42)
_DIAG_TOOLS = _diag_miss("tools_changed", 99)
_DROP_H = _thinking_drop("head")
_DROP_T = _thinking_drop("tail")
_DIAG_PRECEDENCE_CASES: list[
    tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]
] = [
    (_DIAG_SYS, {"cache_miss_reason": None}, _DIAG_SYS),
    (_DIAG_SYS, None, _DIAG_SYS),
    ({"cache_miss_reason": None}, _DIAG_TOOLS, _DIAG_TOOLS),
    (_DIAG_SYS | {"head_diag_extra": "should_not_leak"}, _DIAG_TOOLS, _DIAG_TOOLS),
]


def _pause_turn_metadata_message(
    index: int, stop_reason: str, *, extra: dict[str, Any] | None = None
) -> Any:
    """Build a synthetic SDK Message with optional diagnostics and extra_body fields."""
    from anthropic.types import Message

    return Message.model_validate(
        {
            "id": f"msg_{index}",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "stop_reason": stop_reason,
            "content": [{"type": "text", "text": f"part {index}"}],
            "usage": {"input_tokens": 10 * index, "output_tokens": index},
            **(extra or {}),
        }
    )


async def _run_pause_turn_metadata(
    messages: list[Any], *, cache_diagnostics: bool = False
) -> tuple[ModelOutput, AsyncMock]:
    api, create = _pause_turn_chain_api(messages, cache_diagnostics=cache_diagnostics)
    _, output = await api._perform_request_and_continuations(
        request={"messages": []}, streaming=False, tools=[], config=GenerateConfig()
    )
    return output, create


@pytest.mark.parametrize("populated_turn", ["head", "tail"])
async def test_anthropic_pause_turn_metadata_none_turns(
    populated_turn: Literal["head", "tail"],
) -> None:
    """Pause-turn continuation preserves metadata when the other turn has None."""
    diag = _DIAG_SYS if populated_turn == "head" else _DIAG_TOOLS
    transforms = [_thinking_drop(f"{populated_turn}_drop")]
    extra = {
        "diagnostics": diag,
        "input_transformations": transforms,
        f"{populated_turn}_only": f"from_{populated_turn}",
    }
    output, _ = await _run_pause_turn_metadata(
        [
            _pause_turn_metadata_message(
                1, "pause_turn", extra=extra if populated_turn == "head" else None
            ),
            _pause_turn_metadata_message(
                2, "end_turn", extra=extra if populated_turn == "tail" else None
            ),
        ],
        cache_diagnostics=True,
    )

    assert output.metadata == {
        "extra_body": {
            "input_transformations": transforms,
            f"{populated_turn}_only": f"from_{populated_turn}",
        },
        "diagnostics": diag,
    }


@pytest.mark.parametrize(
    ("head_t", "tail_t", "expected_t"),
    [
        ([_DROP_H], [_DROP_T], [_DROP_H, _DROP_T]),
        ([_DROP_H], [], [_DROP_H]),
        ([], [_DROP_T], [_DROP_T]),
        ([_DROP_H], None, [_DROP_H]),
        (None, [_DROP_T], [_DROP_T]),
    ],
)
async def test_anthropic_pause_turn_metadata_disjoint_and_list_concat(
    head_t: list[dict[str, Any]] | None,
    tail_t: list[dict[str, Any]] | None,
    expected_t: list[dict[str, Any]],
) -> None:
    """Disjoint extra_body fields survive and list fields concatenate across turns."""
    output, _ = await _run_pause_turn_metadata(
        [
            _pause_turn_metadata_message(
                1, "pause_turn", extra={"input_transformations": head_t, "h": "v1"}
            ),
            _pause_turn_metadata_message(
                2, "end_turn", extra={"input_transformations": tail_t, "t": "v2"}
            ),
        ]
    )

    assert output.metadata == {
        "extra_body": {
            "input_transformations": expected_t,
            "h": "v1",
            "t": "v2",
        }
    }


async def test_anthropic_pause_turn_three_turn_metadata_chain() -> None:
    """A 3-turn pause_turn chain preserves chronological lists and disjoint fields."""
    turns = [
        (1, "pause_turn", _DIAG_SYS, "a", "first"),
        (2, "pause_turn", {"cache_miss_reason": None}, "b", "second"),
        (3, "end_turn", {"cache_miss_reason": None}, "c", "third"),
    ]
    output, create = await _run_pause_turn_metadata(
        [
            _pause_turn_metadata_message(
                i,
                stop,
                extra={
                    "diagnostics": diag,
                    "input_transformations": [{"step": i}],
                    f"turn_{i}_only": tag,
                    "shared": shared,
                },
            )
            for i, stop, diag, tag, shared in turns
        ],
        cache_diagnostics=True,
    )

    assert create.await_count == 3
    assert output.metadata == {
        "extra_body": {
            "input_transformations": [{"step": 1}, {"step": 2}, {"step": 3}],
            "turn_1_only": "a",
            "shared": "third",
            "turn_2_only": "b",
            "turn_3_only": "c",
        },
        "diagnostics": _DIAG_SYS,
    }


@pytest.mark.parametrize(
    ("head_diag", "tail_diag", "expected_diag"), _DIAG_PRECEDENCE_CASES
)
async def test_anthropic_pause_turn_diagnostics_precedence(
    head_diag: dict[str, Any],
    tail_diag: dict[str, Any] | None,
    expected_diag: dict[str, Any],
) -> None:
    """Continuation preserves non-null diagnostics and replaces without leaking keys."""
    output, _ = await _run_pause_turn_metadata(
        [
            _pause_turn_metadata_message(
                1, "pause_turn", extra={"diagnostics": head_diag, "scalar": "old"}
            ),
            _pause_turn_metadata_message(
                2, "end_turn", extra={"diagnostics": tail_diag, "scalar": "new"}
            ),
        ],
        cache_diagnostics=True,
    )

    assert output.metadata == {
        "extra_body": {"scalar": "new"},
        "diagnostics": expected_diag,
    }


@pytest.mark.parametrize("in_extra_body", [False, True])
@pytest.mark.parametrize(
    ("head_diag", "tail_diag", "expected_diag"), _DIAG_PRECEDENCE_CASES
)
def test_merge_output_metadata_diagnostics_precedence(
    in_extra_body: bool,
    head_diag: dict[str, Any],
    tail_diag: dict[str, Any] | None,
    expected_diag: dict[str, Any],
) -> None:
    """Diagnostics precedence and no-key-leakage hold at top level and inside extra_body."""
    from inspect_ai.model._providers.anthropic import _merge_output_metadata

    head_extra = {"scalar": "old", "nested": {"only_head": 1, "shared": "a"}}
    tail_extra = {"scalar": "new", "nested": {"shared": "b"}}
    if in_extra_body:
        head: dict[str, Any] = {"extra_body": head_extra | {"diagnostics": head_diag}}
        tail: dict[str, Any] = {"extra_body": tail_extra | {"diagnostics": tail_diag}}
        expected: dict[str, Any] = {
            "extra_body": tail_extra | {"diagnostics": expected_diag}
        }
    else:
        head = {"diagnostics": head_diag, "extra_body": head_extra}
        tail = {"diagnostics": tail_diag, "extra_body": tail_extra}
        expected = {"diagnostics": expected_diag, "extra_body": tail_extra}

    assert _merge_output_metadata(head, tail) == expected


def test_merge_output_metadata_edge_cases() -> None:
    """Edge cases for empty dicts, mismatched containers, falsy values, and copy isolation."""
    from inspect_ai.model._providers.anthropic import _merge_output_metadata

    assert _merge_output_metadata(None, None) is None
    assert _merge_output_metadata({}, None) is None
    assert _merge_output_metadata(None, {}) is None
    assert _merge_output_metadata({}, {}) is None
    assert _merge_output_metadata({}, {"a": 1}) == {"a": 1}
    assert _merge_output_metadata({"a": 1}, {}) == {"a": 1}

    # Type mismatches replace rather than attempting cross-type merge.
    assert _merge_output_metadata({"k": [1, 2]}, {"k": {"a": 1}}) == {"k": {"a": 1}}
    assert _merge_output_metadata({"k": {"a": 1}}, {"k": [1, 2]}) == {"k": [1, 2]}
    assert _merge_output_metadata(
        {"extra_body": {"k": [1, 2]}}, {"extra_body": {"k": {"a": 1}}}
    ) == {"extra_body": {"k": {"a": 1}}}
    assert _merge_output_metadata({"extra_body": {"a": 1}}, {"extra_body": {}}) == {
        "extra_body": {"a": 1}
    }
    assert _merge_output_metadata({"extra_body": {"a": 1}}, {"extra_body": None}) == {
        "extra_body": {"a": 1}
    }

    # Only top-level extra_body merges 1 level deep; nested extra_body does not recurse.
    assert _merge_output_metadata(
        {"extra_body": {"extra_body": {"h": 1, "s": "a"}, "nested": {"h": 1}, "hb": 1}},
        {"extra_body": {"extra_body": {"s": "b"}, "nested": {"t": 1}, "tb": 2}},
    ) == {
        "extra_body": {
            "extra_body": {"s": "b"},
            "nested": {"t": 1},
            "hb": 1,
            "tb": 2,
        }
    }

    # None on tail preserves head, whereas explicit falsy values overwrite head.
    falsy = _merge_output_metadata(
        types.MappingProxyType(
            {"k": "h", "flag": True, "n": 5, "s": "x", "m": {"a": 1}}
        ),
        types.MappingProxyType(
            {"k": None, "flag": False, "n": 0, "s": "", "m": {}, "z": 1}
        ),
    )
    assert falsy == {"k": "h", "flag": False, "n": 0, "s": "", "m": {}, "z": 1}
    assert list(falsy.keys()) == ["k", "flag", "n", "s", "m", "z"]

    # Nested MappingProxyType inside dicts and lists must not raise TypeError.
    p = types.MappingProxyType
    proxy = p({"extra_body": p({"items": [p({"k": 1})], "n": p({"x": 2})})})
    unproxied = {"extra_body": {"items": [{"k": 1}], "n": {"x": 2}}}
    assert _merge_output_metadata(None, proxy) == unproxied
    assert _merge_output_metadata(proxy, None) == unproxied
    assert _merge_output_metadata(
        {"items": [p({"k": 1})]}, {"items": [p({"k": 2})]}
    ) == {"items": [{"k": 1}, {"k": 2}]}

    # Deepcopy isolation on inputs and outputs.
    head_in: dict[str, Any] = {
        "extra_body": {"input_transformations": [_thinking_drop("head")], "n": {"x": 1}}
    }
    tail_in: dict[str, Any] = {
        "extra_body": {"input_transformations": [_thinking_drop("tail")], "o": [1]}
    }
    merged = _merge_output_metadata(head_in, tail_in)
    assert merged is not None
    head_in["extra_body"]["input_transformations"][0]["reason"] = "mutated"
    head_in["extra_body"]["n"]["x"] = 999
    tail_in["extra_body"]["input_transformations"].append({"extra": True})
    tail_in["extra_body"]["o"].append(2)
    merged["extra_body"]["input_transformations"].append({"mutated": True})
    merged["extra_body"]["n"]["x"] = -1

    assert merged["extra_body"]["input_transformations"][:2] == [_DROP_H, _DROP_T]
    assert merged["extra_body"]["o"] == [1]
    assert head_in["extra_body"]["n"]["x"] == 999
    assert len(tail_in["extra_body"]["input_transformations"]) == 2


def _sse_stream(events: list[dict[str, Any]]) -> bytes:
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


_STREAMED_OK_EVENTS: list[dict[str, Any]] = [
    {
        "type": "message_start",
        "message": {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 1},
        },
    },
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "ok"},
    },
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 2},
    },
    {"type": "message_stop"},
]


async def test_anthropic_streaming_pause_turn_preserves_metadata_and_tool_choice_degraded() -> (
    None
):
    """Streaming pause_turn through api.generate preserves extra_body, diagnostics, and tool_choice_degraded."""
    import httpx2

    def turn_sse(i: int, stop: str, extra: dict[str, Any]) -> bytes:
        msg = _STREAMED_OK_EVENTS[0]["message"] | {
            "id": f"msg_stream_{i}",
            "model": "claude-sonnet-5-5",
            **extra,
        }
        delta = {
            **_STREAMED_OK_EVENTS[4],
            "delta": {"stop_reason": stop, "stop_sequence": None},
        }
        return _sse_stream(
            [
                {**_STREAMED_OK_EVENTS[0], "message": msg},
                *_STREAMED_OK_EVENTS[1:4],
                delta,
                _STREAMED_OK_EVENTS[5],
            ]
        )

    t1 = {"diagnostics": _DIAG_SYS, "input_transformations": [_DROP_H], "head": "h"}
    t2 = {
        "diagnostics": {"cache_miss_reason": None},
        "input_transformations": [_DROP_T],
        "tail": "t",
    }
    bodies = [turn_sse(1, "pause_turn", t1), turn_sse(2, "end_turn", t2)]
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=bodies[len(requests) - 1],
        )

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(respond)
    ) as http_client:
        api = AnthropicAPI(
            model_name="claude-sonnet-5-5",
            api_key="test-key",
            base_url="https://example.com",
            http_client=http_client,
            streaming=True,
            betas=["cache-diagnosis-2026-04-07"],
        )
        output, _ = await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[
                ToolInfo(name="addition", description="Add", parameters=ToolParams())
            ],
            tool_choice=ToolFunction(name="addition"),
            config=GenerateConfig(max_tokens=64),
        )

    assert len(requests) == 2
    assert isinstance(output, ModelOutput)
    assert output.message.text == "ok\nok"
    assert output.metadata == {
        "extra_body": {
            "input_transformations": [_DROP_H, _DROP_T],
            "head": "h",
            "tail": "t",
        },
        "diagnostics": _DIAG_SYS,
        "tool_choice_degraded": {
            "requested": {"type": "tool", "name": "addition"},
            "used": {"type": "auto"},
        },
    }


@pytest.mark.anyio
async def test_anthropic_empty_stream_is_retried() -> None:
    """A 200 event stream with no events is retried rather than failing the sample."""
    import httpx2
    from tenacity import RetryError

    from inspect_ai.model._stream import NoStreamDataError

    bodies = [b"", _sse_stream(_STREAMED_OK_EVENTS)]
    requests: list[httpx2.Request] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=bodies[len(requests) - 1],
        )

    model = get_model(
        "anthropic/claude-sonnet-4-6",
        api_key="test-key",
        base_url="https://example.com",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        streaming=True,
        memoize=False,
    )

    output = await model.generate("hello", config=GenerateConfig(max_retries=1))

    assert output.completion == "ok"
    assert len(requests) == 2

    # with retries exhausted the attempt's error is NoStreamDataError
    requests.clear()
    bodies = [b""]
    with pytest.raises(RetryError) as exc_info:
        await model.generate("hello", config=GenerateConfig(max_retries=0))
    assert isinstance(exc_info.value.last_attempt.exception(), NoStreamDataError)
    assert len(requests) == 1


_STREAM_ERRORS: dict[str, tuple[str, str, str]] = {
    # error type, message, the stop reason generate() converts it to
    "content_filter": (
        "invalid_request_error",
        "Output blocked by content filtering policy",
        "content_filter",
    ),
    "too_large": ("request_too_large", "Request too large", "model_length"),
}

_COMPACTION_ITERATIONS = [
    {
        "type": "compaction",
        "input_tokens": 7,
        "output_tokens": 3,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    },
    {
        "type": "message",
        "input_tokens": 4,
        "output_tokens": 2,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    },
]


def _stream_error_event(kind: str) -> dict[str, Any]:
    error_type, message, _ = _STREAM_ERRORS[kind]
    return {"type": "error", "error": {"type": error_type, "message": message}}


@pytest.mark.anyio
@pytest.mark.parametrize("kind", list(_STREAM_ERRORS))
@pytest.mark.parametrize(
    ("delivered", "rejection", "usage"),
    [
        # the error is the stream's first event: nothing came before it
        (0, True, None),
        # message_start reported usage but no output
        (1, False, (5, 1)),
        # a content block started and streamed text
        (3, False, (5, 1)),
        # message_delta reported the output so far
        (5, False, (5, 2)),
    ],
)
async def test_anthropic_stream_error_carries_usage_and_label(
    kind: str, delivered: int, rejection: bool, usage: tuple[int, int] | None
) -> None:
    """A converted stream error carries the usage reported before it.

    It is a rejection only when no output and no usage arrived before it.
    """
    import httpx2

    sse = _sse_stream(_STREAMED_OK_EVENTS[:delivered] + [_stream_error_event(kind)])

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        streaming=True,
    )
    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == _STREAM_ERRORS[kind][2]
    assert output._rejection == rejection
    if usage is None:
        assert output.usage is None
        assert output.input_context_tokens is None
    else:
        assert output.usage is not None
        assert (output.usage.input_tokens, output.usage.output_tokens) == usage
        assert output.usage.total_tokens == sum(usage)
        assert output.input_context_tokens == usage[0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("delivered", "rejection"),
    [
        # message_start reported no usage
        (1, True),
        # a content block was announced
        (2, False),
        # a content block streamed text
        (3, False),
    ],
)
async def test_anthropic_zero_usage_stream_error_label(
    delivered: int, rejection: bool
) -> None:
    """A stream error with zero usage is a rejection only when no output arrived."""
    import httpx2

    message_start = {
        **_STREAMED_OK_EVENTS[0],
        "message": {
            **_STREAMED_OK_EVENTS[0]["message"],
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }
    sse = _sse_stream(
        [message_start, *_STREAMED_OK_EVENTS[1:delivered]]
        + [_stream_error_event("content_filter")]
    )

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        streaming=True,
    )
    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output.usage is not None
    assert output.usage.total_tokens == 0
    assert output._rejection == rejection


@pytest.mark.anyio
async def test_anthropic_stream_error_sums_reported_iterations() -> None:
    """A stream error after compaction iterations carries their summed usage."""
    import httpx2

    message_delta = {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 2, "iterations": _COMPACTION_ITERATIONS},
    }
    sse = _sse_stream(
        _STREAMED_OK_EVENTS[:4] + [message_delta, _stream_error_event("too_large")]
    )

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        streaming=True,
    )
    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert isinstance(output, ModelOutput)
    assert output.usage is not None
    assert output.usage.input_tokens == 7 + 4
    assert output.usage.output_tokens == 3 + 2
    # the first iteration read the request's input
    assert output.input_context_tokens == 7


@pytest.mark.anyio
async def test_anthropic_azure_stream_error_priced_at_serving_model() -> None:
    """A converted Azure stream error is priced at the model the deployment serves.

    A Foundry model name is a deployment name, so the usage is priced at the
    model the stream named.
    """
    import httpx2

    from inspect_ai.model._model_output import ServedModelUsage

    sse = _sse_stream(_STREAMED_OK_EVENTS[:3] + [_stream_error_event("content_filter")])

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    api = AnthropicAPI(
        model_name="azure/my-claude",
        base_url="https://fake.services.ai.azure.com/anthropic",
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        streaming=True,
    )
    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert output.usage is not None
    assert api.served_model_usage(output) == [
        ServedModelUsage("anthropic/claude-sonnet-4-6", output.usage)
    ]


@pytest.mark.anyio
async def test_anthropic_azure_chain_error_keeps_earlier_model() -> None:
    """A failed continuation with zero usage keeps the earlier usage at its own model.

    The underlying model of an Azure deployment can change between requests:
    each request's usage is priced at the model that served it. A request
    with no usage costs nothing, so its model needs no cost data.
    """
    import httpx2

    from inspect_ai.model import ModelCost, ModelInfo, get_model, set_model_cost
    from inspect_ai.model._model import record_and_check_model_usage
    from inspect_ai.model._model_info import clear_model_info_cache, set_model_info
    from inspect_ai.model._model_output import ServedModelUsage

    pause = [
        *_STREAMED_OK_EVENTS[:4],
        {
            "type": "message_delta",
            "delta": {"stop_reason": "pause_turn", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        },
        {"type": "message_stop"},
    ]
    zero_usage_start = {
        **_STREAMED_OK_EVENTS[0],
        "message": {
            **_STREAMED_OK_EVENTS[0]["message"],
            "model": "claude-opus-4-8",
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }
    bodies = [
        _sse_stream(pause),
        _sse_stream([zero_usage_start, _stream_error_event("content_filter")]),
    ]
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=bodies[len(requests) - 1],
        )

    def cost(rate: float) -> ModelCost:
        return ModelCost(
            input=rate, output=rate, input_cache_write=rate, input_cache_read=rate
        )

    # the deployment and the head's model are priced; the zero-usage tail's
    # model (claude-opus-4-8) has no cost data
    set_model_info("anthropic/azure/my-claude", ModelInfo(cost=cost(25.0)))
    set_model_cost("anthropic/claude-sonnet-4-6", cost(5.0))
    try:
        model = get_model(
            "anthropic/azure/my-claude",
            base_url="https://fake.services.ai.azure.com/anthropic",
            api_key="test-key",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
            streaming=True,
        )
        output, _ = await model.api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="auto",
            config=GenerateConfig(max_tokens=64),
        )

        assert len(requests) == 2
        assert isinstance(output, ModelOutput)
        assert output.stop_reason == "content_filter"
        assert not output._rejection
        assert output.usage is not None
        assert (output.usage.input_tokens, output.usage.output_tokens) == (5, 2)
        assert model.api.served_model_usage(output) == [
            ServedModelUsage("anthropic/claude-sonnet-4-6", output.usage)
        ]
        record_and_check_model_usage(model, output.usage, output=output)
        assert output.usage.total_cost == pytest.approx(7 * 5.0 / 1e6)
    finally:
        clear_model_info_cache()


@pytest.mark.anyio
async def test_anthropic_stream_error_adds_to_chain_usage() -> None:
    """A continuation's stream error adds its usage to the earlier requests'."""
    import httpx2

    pause = [
        *_STREAMED_OK_EVENTS[:4],
        {
            "type": "message_delta",
            "delta": {"stop_reason": "pause_turn", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        },
        {"type": "message_stop"},
    ]
    bodies = [
        _sse_stream(pause),
        _sse_stream(_STREAMED_OK_EVENTS[:3] + [_stream_error_event("content_filter")]),
    ]
    requests: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=bodies[len(requests) - 1],
        )

    api = AnthropicAPI(
        model_name="claude-sonnet-4-6",
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        streaming=True,
    )
    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(max_tokens=64),
    )

    assert len(requests) == 2
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert not output._rejection
    assert output.usage is not None
    assert output.usage.input_tokens == 5 + 5
    assert output.usage.output_tokens == 2 + 1
    # the context size is the head request's input
    assert output.input_context_tokens == 5


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_prompt_caching() -> None:
    """Verify prompt caching produces cache_read tokens on second request."""
    model = get_model(
        "anthropic/claude-sonnet-4-6",
        config=GenerateConfig(max_tokens=50, temperature=0.0),
    )

    # Large system message to exceed minimum cacheable threshold (2048 tokens
    # for sonnet 4.6). Anthropic silently skips caching below the threshold.
    system_text = "You are a helpful assistant. " * 400
    messages: list[ChatMessage] = [
        ChatMessageSystem(content=system_text),
        ChatMessageUser(content="Say hello."),
    ]

    # First call: creates cache or hits existing cache from prior run
    response1 = await model.generate(input=messages)
    assert response1.usage is not None

    # Second call with same prefix: should always hit cache
    response2 = await model.generate(input=messages)
    assert response2.usage is not None
    assert (response2.usage.input_tokens_cache_read or 0) > 0


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_prompt_caching_content_blocks() -> None:
    """Verify caching works at the content block level within messages.

    Builds a multi-turn conversation with multiple content blocks per message
    (no system message or tools) and confirms that the shared prefix of content
    blocks from turn 1 produces a cache hit on turn 2.
    """
    model = get_model(
        "anthropic/claude-sonnet-4-6",
        config=GenerateConfig(max_tokens=50, temperature=0.0, cache_prompt=True),
    )

    # Build a user message with several content blocks totalling >2048 tokens
    paragraph = "The quick brown fox jumps over the lazy dog. " * 50
    content_blocks: list[Content] = [
        ContentText(text=f"Section {i}: {paragraph}") for i in range(5)
    ]

    # Turn 1: user message with multiple content blocks
    turn1_messages: list[ChatMessage] = [
        ChatMessageUser(content=content_blocks),
    ]
    response1 = await model.generate(input=turn1_messages)
    assert response1.usage is not None

    # Turn 2: same user content blocks + assistant reply + new user content
    turn2_messages: list[ChatMessage] = [
        ChatMessageUser(content=content_blocks),
        ChatMessageAssistant(content=response1.completion),
        ChatMessageUser(
            content=[
                ContentText(text="Follow-up question part A."),
                ContentText(text="Follow-up question part B."),
            ]
        ),
    ]
    response2 = await model.generate(input=turn2_messages)
    assert response2.usage is not None
    assert (response2.usage.input_tokens_cache_read or 0) > 0


@pytest.mark.anyio
async def test_anthropic_cache_marks_penultimate_block() -> None:
    """Verify the second-to-last content block gets an explicit cache marker.

    Auto-cache marks the last block; this marker gives the 20-block lookback
    a write to find when only the last block changes. The penultimate block
    is content[-2] of the last message when it has multiple blocks, otherwise
    content[-1] of the previous message.
    """
    api = create_autospec(AnthropicAPI, instance=True)
    api.service_model_name.return_value = "claude-sonnet-4-6"
    api.partition_tools.return_value = ([], [])
    api.resolve_chat_input = types.MethodType(AnthropicAPI.resolve_chat_input, api)
    api._resolve_chat_input_explicit = types.MethodType(
        AnthropicAPI._resolve_chat_input_explicit, api
    )

    def marked(content: Any) -> list[int]:
        assert isinstance(content, list)
        return [i for i, b in enumerate(content) if "cache_control" in b]

    async def resolve(input: list[ChatMessage], cache: bool = True) -> Any:
        return await api.resolve_chat_input(
            input=input,
            tools=[],
            config=GenerateConfig(cache_prompt=cache),
            cache_ttl=None,
        )

    # multi-block last message: mark content[-2]
    blocks: list[Content] = [ContentText(text=f"block {i}") for i in range(4)]
    _, _, _, msgs, _ = await resolve([ChatMessageUser(content=blocks)])
    assert marked(msgs[0]["content"]) == [2]

    # single-block last message: mark previous message's content[-1]
    _, _, _, msgs, _ = await resolve(
        [
            ChatMessageUser(content="context"),
            ChatMessageAssistant(content="reply with two parts. " * 2),
            ChatMessageUser(content="follow-up"),
        ]
    )
    # assistant content is always a list; its last block should be marked
    assert marked(msgs[1]["content"]) == [len(msgs[1]["content"]) - 1]
    # neither user message should be marked
    assert "cache_control" not in msgs[0]
    assert "cache_control" not in msgs[2]

    # single message, single block: no penultimate position, no marker
    _, _, _, msgs, _ = await resolve([ChatMessageUser(content="only")])
    assert msgs[0]["content"] == "only"

    # cache_prompt=False: nothing marked
    _, _, _, msgs, cache_prompt = await resolve(
        [ChatMessageUser(content=blocks)], cache=False
    )
    assert cache_prompt is False
    assert marked(msgs[0]["content"]) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_name,expects_top_level_cache_control",
    [
        ("claude-sonnet-4-6", True),
        ("bedrock/us.anthropic.claude-sonnet-4-6", False),
        ("vertex/claude-sonnet-4-6@20250929", False),
    ],
)
async def test_anthropic_top_level_cache_control_skipped_on_bedrock_vertex(
    model_name: str, expects_top_level_cache_control: bool
) -> None:
    """Skip top-level cache_control on Bedrock/Vertex.

    Per Anthropic's docs, top-level cache_control is only supported on the direct
    Claude API and Azure AI Foundry; "support for Amazon Bedrock and Google Vertex
    AI is coming later." Regression: the field was added in PR #3656 without
    gating those services, breaking Anthropic-on-Bedrock with
    `cache_control: Extra inputs are not permitted`.
    ref: https://docs.claude.com/en/docs/build-with-claude/prompt-caching#automatic-caching
    """
    setenv_if_unset("AWS_REGION", "us-east-1")
    setenv_if_unset("AWS_ACCESS_KEY_ID", "fake")
    setenv_if_unset("AWS_SECRET_ACCESS_KEY", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_PROJECT_ID", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_REGION", "us-east5")

    api = AnthropicAPI(model_name=model_name, api_key="test-key")

    captured: dict[str, Any] = {}

    from inspect_ai.model._model_output import ModelOutput

    async def fake_perform(
        request: dict[str, Any],
        streaming: bool,
        tools: list[Any],
        config: GenerateConfig,
        pending_tool_uses: Any = None,
        pending_mcp_tool_uses: Any = None,
        span_recorder: Any = None,
        chain: Any = None,
    ) -> tuple[dict[str, Any], ModelOutput]:
        captured.update(request)
        return {}, ModelOutput.from_content(
            model=api.service_model_name(), content="ok"
        )

    api._perform_request_and_continuations = fake_perform  # type: ignore[method-assign]

    await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=GenerateConfig(cache_prompt=True),
    )

    assert ("cache_control" in captured) is expects_top_level_cache_control


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_name,anthropic_version",
    [
        ("claude-sonnet-4-6", None),
        ("bedrock/us.anthropic.claude-sonnet-4-6", "bedrock-2023-05-31"),
        ("vertex/claude-sonnet-4-6@20250929", None),
    ],
)
async def test_anthropic_bedrock_api_version(
    model_name: str, anthropic_version: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bedrock requests carry the Bedrock `anthropic_version` in the body."""
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "fake")
    monkeypatch.setenv("ANTHROPIC_VERTEX_REGION", "us-east5")

    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    _, extra_body, _, _ = api.completion_config(GenerateConfig(max_tokens=16))

    assert extra_body.get("anthropic_version") == anthropic_version


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_prompt_caching_changing_suffix() -> None:
    """Verify caching when only the last content block changes.

    Builds a user message with several stable blocks plus a final block that
    differs between calls. The penultimate-block marker should give the
    auto-cache lookback a write to fall back to.
    """
    model = get_model(
        "anthropic/claude-sonnet-4-6",
        config=GenerateConfig(max_tokens=50, temperature=0.0, cache_prompt=True),
    )

    # stable prefix blocks totalling >2048 tokens
    paragraph = "The quick brown fox jumps over the lazy dog. " * 50
    stable: list[Content] = [
        ContentText(text=f"Section {i}: {paragraph}") for i in range(5)
    ]

    msgs1: list[ChatMessage] = [
        ChatMessageUser(content=stable + [ContentText(text="Question one?")]),
    ]
    msgs2: list[ChatMessage] = [
        ChatMessageUser(content=stable + [ContentText(text="Question two?")]),
    ]

    response1 = await model.generate(input=msgs1)
    assert response1.usage is not None

    response2 = await model.generate(input=msgs2)
    assert response2.usage is not None
    assert (response2.usage.input_tokens_cache_read or 0) > 0


# ---------------------------------------------------------------------------
# effort / reasoning_effort downgrade behavior across model versions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model_name,requested,expected",
    [
        # xhigh: requires 4.7+, downgrades to high otherwise
        ("claude-opus-4-5", "xhigh", "high"),
        ("claude-opus-4-6", "xhigh", "high"),
        ("claude-opus-4-7", "xhigh", "xhigh"),
        # max: requires 4.6+, downgrades to high otherwise
        ("claude-opus-4-5", "max", "high"),
        ("claude-opus-4-6", "max", "max"),
        ("claude-opus-4-7", "max", "max"),
        # a name that is no known release is assumed to accept both
        ("claude-saga-6", "xhigh", "xhigh"),
        ("claude-saga-6", "max", "max"),
        # baseline values pass through on every supported model
        ("claude-opus-4-5", "low", "low"),
        ("claude-opus-4-6", "medium", "medium"),
        ("claude-opus-4-7", "high", "high"),
    ],
)
def test_anthropic_effort_downgrade(
    model_name: str, requested: str, expected: str
) -> None:
    """The explicit `effort` setting downgrades to `high` when the model is too old."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(effort=requested, max_tokens=64)  # type: ignore[arg-type]
    params, _extra_body, _headers, betas = api.completion_config(config)
    assert "effort-2025-11-24" in betas
    assert params["output_config"] == {"effort": expected}


@pytest.mark.parametrize(
    "model_name,requested,expected",
    [
        # xhigh: requires 4.7+ in the reasoning_effort path too
        ("claude-opus-4-6", "xhigh", "high"),
        ("claude-opus-4-7", "xhigh", "xhigh"),
        # max: gated by the outer 4.6+ check (returns None on older models)
        ("claude-opus-4-6", "max", "max"),
        ("claude-opus-4-7", "max", "max"),
        # baseline mappings on a supported model
        ("claude-opus-4-6", "minimal", "low"),
        ("claude-opus-4-6", "medium", "medium"),
        ("claude-opus-4-6", "high", "high"),
    ],
)
def test_anthropic_reasoning_effort_downgrade(
    model_name: str, requested: str, expected: str
) -> None:
    """Adaptive thinking follows the `effort` downgrade rules for xhigh."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(reasoning_effort=requested)  # type: ignore[arg-type]
    thinking = api.thinking(config)
    assert isinstance(thinking, Adaptive)
    assert thinking.effort == expected


def test_anthropic_reasoning_effort_returns_none_for_old_models() -> None:
    """Models older than 4.6 think with a budget, not at an effort."""
    api = AnthropicAPI(model_name="claude-opus-4-5", api_key="test-key")
    for value in ["low", "medium", "high", "xhigh", "max"]:
        config = GenerateConfig(reasoning_effort=value)  # type: ignore[arg-type]
        assert isinstance(api.thinking(config), Budget)


# ---------------------------------------------------------------------------
# sampling param stripping
# ---------------------------------------------------------------------------


_SAMPLING_PARAMS: dict[str, float | int] = {
    "temperature": 0.0,
    "top_p": 0.9,
    "top_k": 40,
}


def _cfg(**kwargs: Any) -> GenerateConfig:
    return GenerateConfig(max_tokens=64, **kwargs)


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-haiku-4-5-20251001",
        "claude-sonnet-4-6",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-sonnet-5-5",
    ],
)
@pytest.mark.parametrize("reasoning_effort", [None, "none", "low"])
@pytest.mark.parametrize("param,value", list(_SAMPLING_PARAMS.items()))
def test_anthropic_strips_sampling_params(
    model_name: str, reasoning_effort: str | None, param: str, value: float | int
) -> None:
    """API version 2026-10-21 rejects temperature/top_p/top_k on every model."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, extra_body, _headers, _betas = api.completion_config(
        _cfg(reasoning_effort=reasoning_effort, **{param: value})
    )
    assert param not in params
    assert param not in extra_body


@pytest.mark.anyio
async def test_anthropic_batch_merges_extra_body_into_params() -> None:
    """The Batches API has no extra_body — its fields must land directly in each request's params."""
    from unittest.mock import AsyncMock, MagicMock

    import anyio

    from inspect_ai.model._generate_config import BatchConfig
    from inspect_ai.model._providers._anthropic_batch import AnthropicBatcher
    from inspect_ai.model._providers.util.batch import BatchRequest
    from inspect_ai.model._retry import model_retry_config

    client = MagicMock()
    client.messages.batches.create = AsyncMock(return_value=MagicMock(id="batch_1"))
    batcher = AnthropicBatcher(
        client,
        BatchConfig(size=1, send_delay=0.01, tick=0.001),
        model_retry_config(
            "test", 3, None, lambda e: True, lambda ex: None, lambda m, s: None
        ),
    )
    send_stream, _receive_stream = anyio.create_memory_object_stream[Any]()
    request: BatchRequest[Any] = BatchRequest(
        request={
            "model": "claude-sonnet-4-6",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}],
            "extra_headers": {"x-header": "y"},
            "extra_body": {"fallbacks": [{"model": "claude-opus-4-6"}]},
        },
        result_stream=send_stream,
    )
    batch_id = await batcher._create_batch([request])
    assert batch_id == "batch_1"
    (call,) = client.messages.batches.create.call_args_list
    params = call.kwargs["requests"][0]["params"]
    assert params["fallbacks"] == [{"model": "claude-opus-4-6"}]
    assert "extra_body" not in params
    assert call.kwargs["extra_headers"] == {"x-header": "y"}


@pytest.mark.anyio
async def test_anthropic_batch_sends_each_header_set_separately() -> None:
    """Requests with different headers go in separate batches, each with its own headers; the request id is never sent at batch level."""
    import functools
    from unittest.mock import MagicMock

    import anyio

    from inspect_ai._util._async import tg_collect
    from inspect_ai._util.background import set_background_task_group
    from inspect_ai.model._generate_config import BatchConfig
    from inspect_ai.model._providers._anthropic_batch import AnthropicBatcher
    from inspect_ai.model._providers.util.batch import BatchCheckResult
    from inspect_ai.model._providers.util.hooks import HttpxHooks
    from inspect_ai.model._retry import model_retry_config

    class CompletingAnthropicBatcher(AnthropicBatcher):
        """Completes each batch at once, answering each request with its id."""

        async def _check_batch(self, batch):
            return BatchCheckResult(
                completed_count=len(batch.requests),
                failed_count=0,
                created_at=0,
                completion_info=True,
            )

        async def _handle_batch_result(self, batch, completion_info):
            return {custom_id: custom_id for custom_id in batch.requests}

    client = MagicMock()
    client.messages.batches.create = AsyncMock(
        side_effect=[MagicMock(id="batch_1"), MagicMock(id="batch_2")]
    )
    batcher = CompletingAnthropicBatcher(
        client,
        BatchConfig(size=10, send_delay=0.02, tick=0.001),
        model_retry_config(
            "test", 3, None, lambda e: True, lambda ex: None, lambda m, s: None
        ),
    )

    def request(name: str, beta: str) -> dict[str, Any]:
        return {
            "model": "claude-sonnet-4-6",
            "max_tokens": 64,
            "messages": [{"role": "user", "content": name}],
            "extra_headers": {
                HttpxHooks.REQUEST_ID_HEADER: f"rid-{name}",
                "anthropic-beta": beta,
            },
        }

    async with anyio.create_task_group() as tg:
        set_background_task_group(tg)
        try:
            results = await tg_collect(
                [
                    functools.partial(
                        batcher.generate_for_request, request("a1", "beta-a")
                    ),
                    functools.partial(
                        batcher.generate_for_request, request("b1", "beta-b")
                    ),
                    functools.partial(
                        batcher.generate_for_request, request("a2", "beta-a")
                    ),
                ]
            )
        finally:
            set_background_task_group(None)

    assert [str(result) for result in results] == ["rid-a1", "rid-b1", "rid-a2"]
    batches = sorted(
        (
            sorted(r["custom_id"] for r in call.kwargs["requests"]),
            call.kwargs["extra_headers"],
        )
        for call in client.messages.batches.create.call_args_list
    )
    assert batches == [
        (["rid-a1", "rid-a2"], {"anthropic-beta": "beta-a"}),
        (["rid-b1"], {"anthropic-beta": "beta-b"}),
    ]


def _anthropic_batch_results_client(
    base_url: str, results_url: str | None, results_requests: list[str]
) -> AnthropicAPI:
    """An API whose client serves one ended batch with `results_url`, and records each results request."""
    import json

    import httpx2

    def respond(request: httpx2.Request) -> httpx2.Response:
        if not request.url.path.endswith("/results"):
            return httpx2.Response(
                200,
                json={
                    "id": "msgbatch_1",
                    "type": "message_batch",
                    "processing_status": "ended",
                    "request_counts": {
                        "processing": 0,
                        "succeeded": 1,
                        "errored": 0,
                        "canceled": 0,
                        "expired": 0,
                    },
                    "created_at": "2026-01-01T00:00:00Z",
                    "expires_at": "2026-01-02T00:00:00Z",
                    "ended_at": "2026-01-01T00:00:01Z",
                    "archived_at": None,
                    "cancel_initiated_at": None,
                    "results_url": results_url,
                },
            )
        results_requests.append(str(request.url))
        line = {
            "custom_id": "request_1",
            "result": {
                "type": "succeeded",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            },
        }
        return httpx2.Response(200, content=json.dumps(line) + "\n")

    return AnthropicAPI(
        "claude-sonnet-4-6",
        api_key="proxy-key",
        base_url=base_url,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )


async def _anthropic_batch_results(api: AnthropicAPI) -> dict[str, Any]:
    """The results `AnthropicBatcher` fetches for the batch that `api`'s client serves."""
    from inspect_ai.model._generate_config import BatchConfig
    from inspect_ai.model._providers._anthropic_batch import AnthropicBatcher
    from inspect_ai.model._providers.util.batch import Batch
    from inspect_ai.model._retry import model_retry_config

    batcher = AnthropicBatcher(
        api.client,
        BatchConfig(),
        model_retry_config(
            "test", 0, None, lambda e: False, lambda ex: None, lambda m, s: None
        ),
    )
    try:
        return await batcher._handle_batch_result(Batch("msgbatch_1", {}), True)
    finally:
        await api.aclose()


_BATCH_RESULTS_PATH = "/v1/messages/batches/msgbatch_1/results"


@pytest.mark.parametrize(
    "base_url,results_url,expected_url",
    [
        pytest.param(
            "https://proxy.example/anthropic",
            f"https://api.anthropic.com{_BATCH_RESULTS_PATH}?page=1",
            f"https://proxy.example/anthropic{_BATCH_RESULTS_PATH}?page=1",
            id="anthropic-url-behind-proxy",
        ),
        pytest.param(
            "https://proxy.example/anthropic",
            f"https://proxy.example/anthropic{_BATCH_RESULTS_PATH}",
            f"https://proxy.example/anthropic{_BATCH_RESULTS_PATH}",
            id="proxy-url-behind-proxy",
        ),
        pytest.param(
            "https://proxy.example/anthropic",
            f"https://files.example{_BATCH_RESULTS_PATH}",
            f"https://files.example{_BATCH_RESULTS_PATH}",
            id="other-host-behind-proxy",
        ),
        pytest.param(
            "https://api.anthropic.com",
            f"https://api.anthropic.com{_BATCH_RESULTS_PATH}",
            f"https://api.anthropic.com{_BATCH_RESULTS_PATH}",
            id="anthropic-url-direct",
        ),
        pytest.param(
            "https://api.anthropic.com",
            f"https://files.example{_BATCH_RESULTS_PATH}",
            f"https://files.example{_BATCH_RESULTS_PATH}",
            id="other-host-direct",
        ),
    ],
)
async def test_anthropic_batch_results_requested_through_base_url(
    base_url: str, results_url: str, expected_url: str
) -> None:
    """A results_url on Anthropic's host is requested through a base_url on another host; any other is requested as it is."""
    results_requests: list[str] = []
    api = _anthropic_batch_results_client(base_url, results_url, results_requests)

    results = await _anthropic_batch_results(api)

    assert list(results) == ["request_1"]
    assert results_requests == [expected_url]


async def test_anthropic_batch_results_without_results_url_raises() -> None:
    """A batch with no results_url raises rather than requesting anything."""
    from anthropic import AnthropicError

    results_requests: list[str] = []
    api = _anthropic_batch_results_client(
        "https://proxy.example/anthropic", None, results_requests
    )

    with pytest.raises(AnthropicError, match="no results_url"):
        await _anthropic_batch_results(api)

    assert results_requests == []


@pytest.fixture
def _warn_once_messages() -> Any:
    # warn_once dedupes via a module-level list; clear it and yield it so the
    # test can assert on what was emitted. caplog isn't reliable here because
    # init_logger sets propagate=False on the inspect_ai logger once any
    # earlier test triggers it.
    from inspect_ai._util import logger as _inspect_logger

    _inspect_logger._warned.clear()
    yield _inspect_logger._warned
    _inspect_logger._warned.clear()


@pytest.mark.parametrize("model_name", ["claude-opus-4-7", "claude-sonnet-4-6"])
def test_anthropic_sampling_param_warning(
    _warn_once_messages: list[str], model_name: str
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    api.completion_config(_cfg(temperature=0.0))
    assert any(
        "'temperature'" in m and "API version 2026-10-21" in m
        for m in _warn_once_messages
    )


# ---------------------------------------------------------------------------
# live API exercises against claude-opus-4-7 (require --runapi)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_anthropic_effort_xhigh_max_live(effort: str) -> None:
    """Verify the API accepts the new effort values on Claude Opus 4.7."""
    model = get_model(
        "anthropic/claude-opus-4-7",
        config=GenerateConfig(effort=effort, max_tokens=128),  # type: ignore[arg-type]
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize("reasoning_effort", ["xhigh", "max"])
async def test_anthropic_reasoning_effort_xhigh_max_live(
    reasoning_effort: str,
) -> None:
    """Verify the API accepts the new reasoning_effort values on Claude Opus 4.7."""
    model = get_model(
        "anthropic/claude-opus-4-7",
        config=GenerateConfig(
            reasoning_effort=reasoning_effort,  # type: ignore[arg-type]
            max_tokens=2048,
        ),
    )
    response = await model.generate(input="What is 2 + 2? Briefly.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_opus_4_7_accepts_temperature_config_live() -> None:
    """Regression for #3721: explicit temperature=0.0 must not 400 on Opus 4.7."""
    model = get_model(
        "anthropic/claude-opus-4-7",
        config=GenerateConfig(temperature=0.0, max_tokens=64),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_opus_4_7_accepts_temperature_with_reasoning_effort_none_live() -> (
    None
):
    """Regression for #3721: reasoning_effort='none' + temperature must not 400 on Opus 4.7."""
    model = get_model(
        "anthropic/claude-opus-4-7",
        config=GenerateConfig(
            reasoning_effort="none",
            temperature=0.0,
            max_tokens=64,
        ),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_opus_5_reasoning_effort_none_live() -> None:
    """Opus 5 runs adaptive thinking by default; reasoning_effort='none' must disable it."""
    model = get_model(
        "anthropic/claude-opus-5",
        config=GenerateConfig(reasoning_effort="none", max_tokens=64),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1
    content = response.choices[0].message.content
    if isinstance(content, list):
        assert not any(c.type == "reasoning" for c in content)


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_opus_5_disabled_thinking_effort_clamp_live() -> None:
    """reasoning_effort='none' + effort='xhigh' must not 400 on Opus 5 (clamped to high)."""
    model = get_model(
        "anthropic/claude-opus-5",
        config=GenerateConfig(reasoning_effort="none", effort="xhigh", max_tokens=64),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


# ---------------------------------------------------------------------------
# max_tokens caps across model versions (incl. forward-compat routing)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model_name,expected_cap",
    [
        # Opus 4.6+: 128k
        ("claude-opus-4-6", 128000),
        ("claude-opus-4-7", 128000),
        # Hypothetical future minor opus version: 128k via frontier+opus
        ("claude-opus-4-8", 128000),
        # Claude 5 (GA opus/fable + hypothetical tier-named): 128k via "claude 5+" branch
        ("claude-opus-5", 128000),
        ("claude-opus-5-5", 128000),
        ("claude-sonnet-5-5", 128000),
        ("claude-haiku-5-5", 128000),
        ("claude-fable-5", 128000),
        ("claude-fable-5-1", 128000),
        ("claude-mythos-5-1", 128000),
        ("claude-fable-5-2", 128000),
        ("claude-opus-5-0", 128000),
        ("claude-sonnet-5-0", 128000),
        # Non-opus 4.6+ (incl. 4.7 and future 4.x minor): 128k
        ("claude-sonnet-4-6", 128000),
        ("claude-sonnet-4-7", 128000),
        ("claude-sonnet-4-8", 128000),
        # Non-opus 4.5: 64k
        ("claude-sonnet-4-5", 64000),
        ("claude-haiku-4-5", 64000),
        # Opus 4.0 / 4.1: 32k
        ("claude-opus-4-0", 32000),
        ("claude-opus-4-1", 32000),
        # Claude 3.7: 128k (extended output beta)
        ("claude-3-7-sonnet-latest", 128000),
    ],
)
def test_anthropic_max_tokens_caps(model_name: str, expected_cap: int) -> None:
    """Verify max_tokens cap routing for current and hypothetical future models."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    # Inflate via reasoning_tokens so the cap (not the base) decides the result.
    config = GenerateConfig(reasoning_tokens=200000)
    assert api.max_tokens_for_config(config) == expected_cap


@pytest.mark.parametrize(
    "model_name",
    [
        # GA / limited-release names
        "claude-opus-5",
        "claude-fable-5",
        "claude-mythos-5",
        # point releases
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
        "claude-fable-5-1",
        "claude-mythos-5-1",
        "claude-fable-5-2",
        # forward-compat variants: tier-named, new codename
        "claude-opus-5-0",
        "claude-saga-5",
    ],
)
def test_anthropic_claude_5_is_known_frontier(model_name: str) -> None:
    """Any claude-*-5 is a known frontier version, not 'latest'/unknown."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    model = parse_claude_model(api.model_family())
    assert model is not None and model.major == 5
    caps = api.claude_capabilities()
    assert caps.unknown_release is False
    assert isinstance(caps.thinking, AdaptiveOnly)
    assert caps.context_1m and caps.web_search_filtering
    assert caps.mid_conversation_system
    # native memory and code-execution tools are enabled for all Claude 5
    # variants (per the launch docs)
    assert caps.memory and caps.code_execution


_CODE_EXECUTION_TOOL = ToolInfo(
    name="code_execution",
    description="Run code",
    options={"providers": {"anthropic": {}}},
)
_MEMORY_TOOL = ToolInfo(
    name="memory",
    description="Remember",
    parameters=ToolParams(
        properties={
            name: ToolParam(type="string")
            for name in [
                "command",
                "file_text",
                "insert_line",
                "insert_text",
                "new_path",
                "new_str",
                "old_path",
                "old_str",
                "path",
                "view_range",
            ]
        }
    ),
)


@pytest.mark.parametrize(
    "model_name,service,code_tool,memory_tool",
    [
        ("claude-haiku-4-5", None, True, True),
        ("claude-sonnet-5-5", None, True, True),
        ("claude-3-7-sonnet-20250219", None, True, False),
        ("claude-3-5-haiku-20241022", None, False, False),
        ("claude-3-5-haiku-latest", None, False, False),
        # a hosting prefix or a label names the same release
        ("anthropic.claude-sonnet-4-v1:0", None, True, True),
        ("my-team-claude-sonnet-4-5", None, True, True),
        # Bedrock rejects the code execution tool, and takes the memory tool
        # from Claude 4.6
        ("global.anthropic.claude-sonnet-5-5", "bedrock", False, True),
        ("us.anthropic.claude-opus-4-6-v1", "bedrock", False, True),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "bedrock", False, False),
        ("us.anthropic.claude-opus-4-1-20250805-v1:0", "bedrock", False, False),
        # a name that is no known release gets neither
        ("claude-opus-6", None, False, False),
        ("gpt-4o", None, False, False),
    ],
)
def test_native_code_execution_and_memory_tools(
    model_name: str, service: str | None, code_tool: bool, memory_tool: bool
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    api.service = service
    offered = api.code_execution_tool_param(_CODE_EXECUTION_TOOL) is not None
    assert offered is code_tool
    assert (api.memory_tool_param(_MEMORY_TOOL) is not None) is memory_tool


# ---------------------------------------------------------------------------
# Native computer-use tool param routing (incl. Claude 5 not supported)
# ---------------------------------------------------------------------------


def _computer_tool_info() -> ToolInfo:
    """Build a ToolInfo that satisfies is_computer_tool_info() (our built-in computer())."""
    from inspect_ai.tool._tool_params import ToolParam, ToolParams
    from inspect_ai.tool._tools._computer._computer import _COMPUTER_TOOL_PARAMETERS

    return ToolInfo(
        name="computer",
        description="computer",
        parameters=ToolParams(
            properties={k: ToolParam(type="string") for k in _COMPUTER_TOOL_PARAMETERS}
        ),
    )


@pytest.mark.parametrize(
    "model_name",
    ["claude-fable-5", "claude-mythos-5", "claude-fable-5-1", "claude-saga-5"],
)
def test_anthropic_claude_5_computer_use_toolset(model_name: str) -> None:
    """Fable/Mythos and codename Claude 5 models default to the computer toolset.

    They also accept the legacy `computer_20251124` tool (used on platforms
    without the toolset, or with `computer_toolset=false`). Sonnet 5 and
    Opus 5 keep the legacy tool and are covered by
    test_anthropic_computer_use_tool_version; the full mode matrix lives in
    test_anthropic_computer_toolset.py.
    """
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    param = api.computer_use_tool_param(_computer_tool_info())
    assert param is not None
    assert param["type"] == "computer_toolset_20260801"


@pytest.mark.parametrize(
    "model_name,expected_type",
    [
        # Frontier (4.6/4.7/4.8) + Opus 4.5 → computer_20251124
        ("claude-opus-4-8", "computer_20251124"),
        ("claude-opus-4-6", "computer_20251124"),
        ("claude-opus-4-5", "computer_20251124"),
        ("claude-sonnet-4-6", "computer_20251124"),
        # Sonnet 5 / Opus 5: the Claude 5 models Anthropic documents for computer use
        ("claude-sonnet-5", "computer_20251124"),
        ("claude-opus-5", "computer_20251124"),
        # Older 4.x → computer_20250124
        ("claude-sonnet-4-5", "computer_20250124"),
        ("claude-haiku-4-5", "computer_20250124"),
        ("claude-opus-4-1", "computer_20250124"),
    ],
)
def test_anthropic_computer_use_tool_version(
    model_name: str, expected_type: str
) -> None:
    """Models map to the correct native computer-use tool version."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    param = api.computer_use_tool_param(_computer_tool_info())
    assert param is not None
    assert param["type"] == expected_type


@pytest.mark.parametrize(
    "model_name",
    [
        "bedrock/anthropic.claude-opus-5-5",
        "bedrock/anthropic.claude-sonnet-5-5",
        "bedrock/anthropic.claude-haiku-5-5",
    ],
)
def test_anthropic_5_5_computer_use_on_bedrock(model_name: str) -> None:
    """Bedrock still accepts `computer_20251124` on Opus/Sonnet/Haiku 5.5."""
    setenv_if_unset("AWS_REGION", "us-east-1")
    setenv_if_unset("AWS_ACCESS_KEY_ID", "fake")
    setenv_if_unset("AWS_SECRET_ACCESS_KEY", "fake")
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    param = api.computer_use_tool_param(_computer_tool_info())
    assert param is not None
    assert param["type"] == "computer_20251124"


# ---------------------------------------------------------------------------
# Fable/Mythos 5.1: forced tool choice + thinking block binding
# ---------------------------------------------------------------------------


def _reads_as(api: AnthropicAPI, lines: set[str], minor: int) -> bool:
    """Whether the model is read as a Claude 5 release of `lines` at `minor` or later."""
    model = parse_claude_model(api.model_family())
    return (
        model is not None
        and model.major == 5
        and model.line in lines
        and (model.minor or 0) >= minor
    )


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("claude-fable-5-1", True),
        ("claude-mythos-5-1", True),
        ("anthropic.claude-fable-5-1", True),
        ("claude-fable-5-1-20260901", True),
        # assume later point releases keep the 5.1 behavior
        ("claude-fable-5-2", True),
        ("claude-fable-5-12", True),
        ("claude-fable-5.1", True),
        # base names and other models don't match
        ("claude-fable-5", False),
        ("claude-fable-5-0", False),
        ("claude-mythos-5", False),
        ("claude-sonnet-5", False),
        ("claude-opus-5", False),
        ("claude-opus-5-1", False),
        ("claude-saga-5-1", False),
        ("claude-haiku-4-5", False),
        ("claude-3-5-sonnet-latest", False),
        # 1M-context style and date suffixes are not point releases
        ("claude-fable-5-1m", False),
        ("claude-fable-5-2026", False),
        ("claude-fable-5-20260609", False),
    ],
)
def test_anthropic_fable_or_mythos_5_1_or_later_rejects_forced_tool_choice(
    model_name: str, expected: bool
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert _reads_as(api, {"fable", "mythos"}, 1) is expected
    assert (api.resolved_tool_choice("any") == "auto") is expected


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("claude-fable-5-2", True),
        ("anthropic.claude-fable-5-2", True),
        ("claude-fable-5.2", True),
        # assume later point releases keep the 5.2 behavior
        ("claude-fable-5-3", True),
        ("claude-fable-5-12", True),
        # Mythos 5.2 keeps the Mythos 5.1 handling until verified
        ("claude-mythos-5-2", False),
        # earlier releases and other models don't match
        ("claude-fable-5-1", False),
        ("claude-mythos-5-1", False),
        ("claude-fable-5", False),
        ("claude-mythos-5", False),
        ("claude-opus-5-5", False),
        ("claude-saga-5-2", False),
        # 1M-context style and date suffixes are not point releases
        ("claude-fable-5-2m", False),
        ("claude-fable-5-2026", False),
        ("claude-fable-5-20261109", False),
    ],
)
def test_anthropic_fable_5_2_or_later_takes_the_toolset_on_foundry(
    model_name: str, expected: bool
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert api.claude_capabilities().computer.toolset_on_foundry is expected


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("claude-opus-5-5", True),
        ("anthropic.claude-opus-5-5", True),
        ("us.anthropic.claude-opus-5-5-20260922-v1:0", True),
        ("claude-opus-5-5@20260922", True),
        ("claude-opus-5.5", True),
        ("claude-opus-5-5-20260922", True),
        # assume later point releases keep the 5.5 behavior
        ("claude-opus-5-6", True),
        ("claude-opus-5-10", True),
        # the base release, earlier (hypothetical) point releases, other tiers
        ("claude-opus-5", False),
        ("claude-opus-5-0", False),
        ("claude-opus-5-1", False),
        ("claude-sonnet-5-5", False),
        ("claude-fable-5-1", False),
        ("claude-opus-4-5", False),
        # 1M-context style and date suffixes are not point releases
        ("claude-opus-5-5m", False),
        ("claude-opus-5-20260922", False),
    ],
)
def test_anthropic_opus_5_5_or_later_rejects_forced_tool_choice(
    model_name: str, expected: bool
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert _reads_as(api, {"opus"}, 5) is expected
    # two of the other rows reject it as their own releases
    rejects = expected or model_name in ("claude-sonnet-5-5", "claude-fable-5-1")
    assert (api.resolved_tool_choice("any") == "auto") is rejects


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("claude-sonnet-5-5", True),
        ("anthropic.claude-sonnet-5-5", True),
        ("us.anthropic.claude-sonnet-5-5-20260928-v1:0", True),
        ("claude-sonnet-5-5@20260928", True),
        ("claude-sonnet-5.5", True),
        ("claude-sonnet-5-5-20260928", True),
        # assume later point releases keep the 5.5 behavior
        ("claude-sonnet-5-6", True),
        ("claude-sonnet-5-10", True),
        # the base release, earlier (hypothetical) point releases, other tiers
        ("claude-sonnet-5", False),
        ("claude-sonnet-5-0", False),
        ("claude-sonnet-5-1", False),
        ("claude-opus-5-5", False),
        ("claude-sonnet-4-5", False),
        ("claude-sonnet-4-6", False),
        # 1M-context style and date suffixes are not point releases
        ("claude-sonnet-5-5m", False),
        ("claude-sonnet-5-20260629", False),
    ],
)
def test_anthropic_sonnet_5_5_or_later_rejects_forced_tool_choice(
    model_name: str, expected: bool
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert _reads_as(api, {"sonnet"}, 5) is expected
    # Opus 5.5 rejects it as its own release
    rejects = expected or model_name == "claude-opus-5-5"
    assert (api.resolved_tool_choice("any") == "auto") is rejects


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("claude-haiku-5-5", True),
        ("anthropic.claude-haiku-5-5", True),
        ("global.anthropic.claude-haiku-5-5", True),
        ("claude-haiku-5.5", True),
        ("claude-haiku-5-5-20261007", True),
        # assume later point releases keep the 5.5 behavior
        ("claude-haiku-5-6", True),
        ("claude-haiku-5-10", True),
        # the base release, earlier (hypothetical) point releases, other tiers
        ("claude-haiku-5", False),
        ("claude-haiku-5-1", False),
        ("claude-sonnet-5-5", False),
        ("claude-haiku-4-5", False),
        ("claude-haiku-4-5-20251001", False),
        # 1M-context style and date suffixes are not point releases
        ("claude-haiku-5-5m", False),
        ("claude-haiku-5-20261007", False),
    ],
)
def test_anthropic_reads_haiku_5_5_or_later(model_name: str, expected: bool) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert _reads_as(api, {"haiku"}, 5) is expected
    # Haiku 5.5 takes a forced tool choice; Sonnet 5.5 is the one row that doesn't
    rejects = model_name == "claude-sonnet-5-5"
    assert (api.resolved_tool_choice("any") == "auto") is rejects


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-fable-5-1",
        "claude-mythos-5-1",
        "claude-fable-5-2",
        "claude-opus-5-5",
    ],
)
def test_anthropic_fable_5_1_degrades_forced_tool_choice(model_name: str) -> None:
    """Fable/Mythos 5.1 and Opus 5.5 reject forced tool choice (400); degrade to auto."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert api.resolved_tool_choice("any") == "auto"
    assert api.resolved_tool_choice(ToolFunction(name="get_weather")) == "auto"
    # auto and none are unchanged on these models
    assert api.resolved_tool_choice("auto") == "auto"
    assert api.resolved_tool_choice("none") == "none"


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-fable-5",
        "claude-mythos-5",
        "claude-sonnet-5",
        "claude-opus-5",
        "claude-opus-4-8",
    ],
)
def test_anthropic_forced_tool_choice_unchanged_elsewhere(model_name: str) -> None:
    """Models other than Fable/Mythos 5.1 and Opus 5.5 keep forced tool choice."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert api.resolved_tool_choice("any") == "any"
    tool_function = ToolFunction(name="get_weather")
    assert api.resolved_tool_choice(tool_function) is tool_function


def _request_with_thinking_history() -> dict[str, Any]:
    return {
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "", "signature": "sig"},
                    {"type": "text", "text": "hello"},
                ],
            },
            {"role": "user", "content": [{"type": "text", "text": "again"}]},
        ]
    }


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-fable-5-1",
        "claude-fable-5-2",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    ],
)
def test_anthropic_fable_5_1_thinking_block_binding(model_name: str) -> None:
    """Replayed thinking blocks opt into drop_block on prefix mismatch."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    request = _request_with_thinking_history()
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }


def test_anthropic_fable_5_1_thinking_block_binding_merges_existing() -> None:
    """An existing thinking param keeps its fields when block_binding is added."""
    api = AnthropicAPI(model_name="claude-fable-5-1", api_key="test-key")
    request = _request_with_thinking_history() | {
        "thinking": {"type": "adaptive", "display": "summarized"}
    }
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {
        "type": "adaptive",
        "display": "summarized",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }


def test_anthropic_fable_5_1_binding_applies_without_thinking_blocks() -> None:
    """The opt-in applies to every 5.1 request (uniform headers for batching)."""
    api = AnthropicAPI(model_name="claude-fable-5-1", api_key="test-key")
    request: dict[str, Any] = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    }
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-saga-5",
        "claude-saga-5-2",
        "claude-saga",
        "claude-opus-6",
        "claude-opus-4-9",
        "claude-sonnet-4-9",
        # a Claude 4 name whose version can't be read
        "claude-opus-4x",
    ],
)
def test_anthropic_thinking_block_binding_unrecognised_model(model_name: str) -> None:
    """Names newer than any known release get the opt-in on the first-party API."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    request = _request_with_thinking_history()
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-fable-5",
        "claude-opus-5",
        "claude-sonnet-5",
        "claude-opus-5-1",
        "claude-haiku-5",
        "claude-opus-4-8",
        "claude-sonnet-4-8",
        "claude-sonnet-4",
        "claude-opus-4",
        "claude-2.1",
        "deepseek-chat",
        "glm-4.6",
    ],
)
def test_anthropic_no_binding_on_non_binding_model(model_name: str) -> None:
    """Known non-binding Claude models and non-Claude names get no opt-in."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    request = _request_with_thinking_history()
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == []
    assert "thinking" not in request


@pytest.mark.parametrize("model_name", ["claude-sonnet-4", "claude-opus-4"])
def test_anthropic_claude_4_0_base_name_uses_extended_thinking(model_name: str) -> None:
    """Base Claude 4 names get budget thinking; adaptive is a 400 on Claude 4.0."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="medium")
    )
    assert params["thinking"]["type"] == "enabled"
    assert "output_config" not in params


@pytest.mark.parametrize(
    "model_name",
    [
        "vertex/claude-fable-5-1",
        "azure/claude-fable-5-1",
        "vertex/claude-fable-5-2",
        "azure/claude-fable-5-2",
        "vertex/claude-opus-5-5",
        "azure/claude-opus-5-5",
        "vertex/claude-sonnet-5-5",
        "azure/claude-sonnet-5-5",
        "vertex/claude-haiku-5-5",
        "azure/claude-haiku-5-5",
        # Bedrock is not assumed to offer the beta for a name the table
        # doesn't list
        "bedrock/anthropic.claude-saga-5",
        "bedrock/anthropic.claude-opus-4-9",
        "bedrock/anthropic.claude-saga",
        "vertex/claude-saga-5",
        "azure/claude-saga-5",
        "vertex/claude-mythos-5-2",
        "azure/claude-mythos-5-2",
    ],
)
def test_anthropic_no_binding_off_first_party(model_name: str) -> None:
    """Vertex and Foundry get no thinking-binding beta, and Bedrock only for the releases AWS lists."""
    setenv_if_unset("AWS_REGION", "us-east-1")
    setenv_if_unset("AWS_ACCESS_KEY_ID", "fake")
    setenv_if_unset("AWS_SECRET_ACCESS_KEY", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_PROJECT_ID", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_REGION", "us-east5")
    setenv_if_unset("AZUREAI_ANTHROPIC_BASE_URL", "https://fake-azure.example.com")
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    request = _request_with_thinking_history()
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == []
    assert "thinking" not in request


def test_anthropic_sonnet_5_5_between_tools_has_no_binding_config() -> None:
    """`between_tools` takes no other field, so block_binding is not added to it.

    The beta header is still sent, keeping headers uniform across a task's
    requests.
    """
    api = AnthropicAPI(model_name="claude-sonnet-5-5", api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none")
    )
    request = _request_with_thinking_history() | params
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {"type": "between_tools"}


@pytest.mark.parametrize("model_name", ["claude-haiku-5-5", "claude-opus-6"])
def test_anthropic_disabled_thinking_has_no_binding_config(model_name: str) -> None:
    """`block_binding` is accepted only with adaptive thinking, not `disabled`."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    params, _e, _h, _b = api.completion_config(
        GenerateConfig(max_tokens=64, reasoning_effort="none")
    )
    request = _request_with_thinking_history() | params
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize(
    "model_name",
    [
        "bedrock/anthropic.claude-sonnet-5-5",
        "bedrock/global.anthropic.claude-sonnet-5-5",
        "bedrock/anthropic.claude-opus-5-5",
        "bedrock/anthropic.claude-haiku-5-5",
        "bedrock/anthropic.claude-fable-5-1",
        "bedrock/anthropic.claude-fable-5-2",
        "bedrock/anthropic.claude-mythos-5-2",
    ],
)
def test_anthropic_binding_on_bedrock(model_name: str) -> None:
    """Bedrock offers the thinking-binding beta for the releases that bind."""
    setenv_if_unset("AWS_REGION", "us-east-1")
    setenv_if_unset("AWS_ACCESS_KEY_ID", "fake")
    setenv_if_unset("AWS_SECRET_ACCESS_KEY", "fake")
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    request = _request_with_thinking_history()
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-mythos-5-1",
        "claude-mythos-5-2",
        "claude-mythos-5-2-20261101",
        "claude-mythos-preview",
    ],
)
def test_anthropic_mythos_binding(model_name: str) -> None:
    """Mythos 5.2 binds thinking blocks; the others accept the opt-in."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    request = _request_with_thinking_history()
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == ["thinking-binding-controls-2026-08-01"]
    assert request["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }


def test_anthropic_mythos_5_no_binding() -> None:
    """Base Mythos 5 does not bind and, like Fable 5, gets no opt-in."""
    api = AnthropicAPI(model_name="claude-mythos-5", api_key="test-key")
    request = _request_with_thinking_history()
    betas: list[str] = []
    api.apply_thinking_block_binding(request, betas)
    assert betas == []
    assert "thinking" not in request


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_name,expected_type",
    [
        ("claude-fable-5-1", "auto"),
        ("claude-fable-5", "tool"),
        ("claude-opus-5-5", "auto"),
        ("claude-opus-5", "tool"),
        ("claude-sonnet-5-5", "auto"),
        ("claude-sonnet-5", "tool"),
        # Haiku 5.5 accepts forced tool choice
        ("claude-haiku-5-5", "tool"),
    ],
)
async def test_anthropic_forced_tool_choice_request_wiring(
    model_name: str, expected_type: str
) -> None:
    """The degraded tool choice is what actually lands in the request."""
    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    captured: dict[str, Any] = {}

    async def fake_perform(
        request: dict[str, Any],
        streaming: bool,
        tools: list[Any],
        config: GenerateConfig,
        pending_tool_uses: Any = None,
        pending_mcp_tool_uses: Any = None,
        span_recorder: Any = None,
        chain: Any = None,
    ) -> tuple[dict[str, Any], ModelOutput]:
        captured.update(request)
        return {}, ModelOutput.from_content(
            model=api.service_model_name(), content="ok"
        )

    with patch.object(api, "_perform_request_and_continuations", fake_perform):
        output, _call = await api.generate(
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
            config=GenerateConfig(max_tokens=64),
        )

    assert captured["tool_choice"]["type"] == expected_type
    # a degradation is recorded per-request in output metadata; an honored
    # forced tool choice leaves no such marker
    assert isinstance(output, ModelOutput)
    if expected_type == "auto":
        assert output.metadata is not None
        assert output.metadata["tool_choice_degraded"] == {
            "requested": {"type": "tool", "name": "addition"},
            "used": {"type": "auto"},
        }
    else:
        assert not (output.metadata or {}).get("tool_choice_degraded")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "model_name,config_kwargs,expected_tool_choice,expect_degraded",
    [
        # forced tool choice is rejected on these models, so it is degraded to
        # auto (sent) and the degradation is recorded
        ("claude-fable-5-1", {"reasoning_effort": "high"}, "auto", True),
        ("claude-opus-5-5", {"reasoning_effort": "high"}, "auto", True),
        ("claude-sonnet-5-5", {"reasoning_effort": "high"}, "auto", True),
        # adaptive thinking accepts forced tool choice
        ("claude-opus-4-6", {"reasoning_effort": "high"}, "any", False),
        ("claude-sonnet-4-6", {"reasoning_effort": "high"}, "any", False),
        ("claude-opus-4-7", {"reasoning_effort": "high"}, "any", False),
        ("claude-opus-4-8", {"reasoning_effort": "high"}, "any", False),
        ("claude-sonnet-5", {"reasoning_effort": "high"}, "any", False),
        ("claude-opus-5", {"reasoning_effort": "high"}, "any", False),
        ("claude-haiku-5-5", {"reasoning_effort": "high"}, "any", False),
        # reasoning_effort selects adaptive thinking over reasoning_tokens
        (
            "claude-opus-4-6",
            {"reasoning_effort": "high", "reasoning_tokens": 2048},
            "any",
            False,
        ),
        # extended thinking (budget_tokens) rejects forced tool choice, so
        # tool_choice is omitted (long-standing behavior, no metadata)
        ("claude-sonnet-4-5", {"reasoning_effort": "high"}, None, False),
        ("claude-opus-4-6", {"reasoning_tokens": 2048}, None, False),
    ],
)
async def test_anthropic_forced_tool_choice_with_thinking_records_metadata(
    model_name: str,
    config_kwargs: dict[str, Any],
    expected_tool_choice: str | None,
    expect_degraded: bool,
) -> None:
    """Forced tool choice with thinking: kept, degraded, or omitted by model.

    Adaptive thinking keeps a forced choice (including on Claude 4.6), models
    that reject forcing degrade it to auto with metadata, and extended thinking
    omits tool_choice.
    """
    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    captured: dict[str, Any] = {}

    async def fake_perform(
        request: dict[str, Any],
        streaming: bool,
        tools: list[Any],
        config: GenerateConfig,
        pending_tool_uses: Any = None,
        pending_mcp_tool_uses: Any = None,
        span_recorder: Any = None,
        chain: Any = None,
    ) -> tuple[dict[str, Any], ModelOutput]:
        captured.update(request)
        return {}, ModelOutput.from_content(
            model=api.service_model_name(), content="ok"
        )

    with patch.object(api, "_perform_request_and_continuations", fake_perform):
        output, _call = await api.generate(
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
            tool_choice="any",
            config=GenerateConfig(
                max_tokens=64, parallel_tool_calls=False, **config_kwargs
            ),
        )

    assert captured["thinking"]["type"] == (
        "enabled" if expected_tool_choice is None else "adaptive"
    )
    if expected_tool_choice is None:
        assert "tool_choice" not in captured
    else:
        assert captured["tool_choice"] == {
            "type": expected_tool_choice,
            "disable_parallel_tool_use": True,
        }
    assert isinstance(output, ModelOutput)
    if expect_degraded:
        assert output.metadata is not None
        assert output.metadata["tool_choice_degraded"] == {
            "requested": {"type": "any"},
            "used": {"type": "auto"},
        }
    else:
        assert not (output.metadata or {}).get("tool_choice_degraded")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "config_kwargs,expected_thinking",
    [
        ({"reasoning_effort": "high"}, "adaptive"),
        ({"reasoning_tokens": 2048}, "enabled"),
        ({}, None),
    ],
)
async def test_anthropic_tool_choice_none_with_thinking(
    config_kwargs: dict[str, Any], expected_thinking: str | None
) -> None:
    """tool_choice="none" keeps the tools; only extended thinking omits it.

    Anthropic requires tool definitions to validate tool history, so
    `Model.generate` passes "none" through to the provider with the tools.
    """
    from inspect_ai.model._model_output import ModelOutput
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    model = get_model(
        "anthropic/claude-sonnet-4-6",
        api_key="test-key",
        config=GenerateConfig(
            max_tokens=4096, parallel_tool_calls=False, **config_kwargs
        ),
    )
    captured: dict[str, Any] = {}

    async def fake_perform(
        request: dict[str, Any], *args: Any, **kwargs: Any
    ) -> tuple[dict[str, Any], ModelOutput]:
        captured.update(request)
        return {}, ModelOutput.from_content(model=model.name, content="ok")

    with patch.object(model.api, "_perform_request_and_continuations", fake_perform):
        await model.generate(
            input="What is 1 + 1?",
            tools=[
                ToolInfo(
                    name="addition",
                    description="Add two numbers.",
                    parameters=ToolParams(
                        properties={"x": ToolParam(type="integer")}, required=["x"]
                    ),
                )
            ],
            tool_choice="none",
        )

    assert captured.get("thinking", {}).get("type") == expected_thinking
    assert [tool["name"] for tool in captured["tools"]] == ["addition"]
    if expected_thinking == "enabled":
        assert "tool_choice" not in captured
    else:
        assert captured["tool_choice"] == {"type": "none"}


def _message_with_transformations(transformations: list[dict[str, Any]]) -> Any:
    """Build an SDK Message carrying the input_transformations response field.

    The SDK doesn't model the field (it arrives via extra="allow"), so
    validate it from a dict — the same way it lands when parsed off the wire.
    """
    from anthropic.types import Message

    return Message.model_validate(
        {
            "id": "msg_test",
            "content": [{"type": "text", "text": "hello"}],
            "model": "claude-fable-5-1",
            "role": "assistant",
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "type": "message",
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "input_transformations": transformations,
        }
    )


@pytest.mark.anyio
async def test_anthropic_thinking_dropped_warning(
    _warn_once_messages: list[str],
) -> None:
    """A reported thinking_dropped transformation warns and lands in metadata."""
    from inspect_ai.model._providers.anthropic import model_output_from_message

    transformations = [
        {
            "type": "thinking_dropped",
            "path": "messages.1.content.0",
            "reason": "prefix_binding_mismatch",
        }
    ]
    output, _pause = await model_output_from_message(
        client=None,
        model=None,
        message=_message_with_transformations(transformations),
        tools=[],
    )
    assert any(
        "dropped replayed thinking block" in m
        and "claude-fable-5-1" in m
        and "prefix_binding_mismatch" in m
        for m in _warn_once_messages
    )
    assert output.metadata is not None
    assert output.metadata["extra_body"]["input_transformations"] == transformations


@pytest.mark.anyio
async def test_anthropic_no_thinking_dropped_warning_when_empty(
    _warn_once_messages: list[str],
) -> None:
    """An empty input_transformations list (nothing dropped) emits no warning."""
    from inspect_ai.model._providers.anthropic import model_output_from_message

    await model_output_from_message(
        client=None,
        model=None,
        message=_message_with_transformations([]),
        tools=[],
    )
    assert not any("dropped replayed thinking block" in m for m in _warn_once_messages)


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize(
    "model_name",
    [
        "claude-fable-5-1",
        "claude-fable-5-2",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    ],
)
async def test_anthropic_bound_thinking_drop_reported_live(
    model_name: str,
    _warn_once_messages: list[str],
) -> None:
    """A history edit before a replayed bound thinking block drops (not 400s) and warns.

    Turn 1 produces a thinking block; turn 2 replays it under an edited system
    prompt. Without the drop_block opt-in this request would fail with 400
    "The block is bound to a different conversation" (on accounts subject to
    binding enforcement); with it, the request succeeds, the API reports the
    drop via input_transformations, and inspect surfaces a warning.
    """
    await _check_bound_thinking_drop(f"anthropic/{model_name}", _warn_once_messages)


@pytest.mark.anyio
@skip_if_no_bedrock
@pytest.mark.parametrize(
    "model_name",
    [
        "global.anthropic.claude-sonnet-5-5",
        "us.anthropic.claude-opus-5-5",
        "us.anthropic.claude-haiku-5-5",
    ],
)
async def test_anthropic_bound_thinking_drop_reported_bedrock_live(
    model_name: str,
    _warn_once_messages: list[str],
) -> None:
    """A 5.5 model on Bedrock drops a prefix-mismatched thinking block (not 400s)."""
    await _check_bound_thinking_drop(
        f"anthropic/bedrock/{model_name}", _warn_once_messages
    )


async def _check_bound_thinking_drop(model_str: str, warn_messages: list[str]) -> None:
    from inspect_ai.model import ChatMessageSystem as SystemMsg

    model = get_model(
        model_str,
        config=GenerateConfig(reasoning_effort="high", max_tokens=8192),
    )
    prompt = "Find all real solutions of 3*x^3 - 5*x = 1 to 3 decimal places."
    first = await model.generate(
        input=[
            SystemMsg(content="You are a terse assistant. SYSTEM VERSION A."),
            ChatMessageUser(content=prompt),
        ]
    )
    content = first.choices[0].message.content
    assert isinstance(content, list)
    assert any(c.type == "reasoning" for c in content), "turn 1 produced no reasoning"

    second = await model.generate(
        input=[
            SystemMsg(content="You are a terse assistant. SYSTEM VERSION B (edited)."),
            ChatMessageUser(content=prompt),
            first.choices[0].message,
            ChatMessageUser(content="Now add 9 to the largest solution."),
        ]
    )
    assert len(second.completion) >= 1
    assert second.metadata is not None
    transformations = second.metadata["extra_body"]["input_transformations"]
    assert any(t.get("type") == "thinking_dropped" for t in transformations)
    assert any("dropped replayed thinking block" in m for m in warn_messages)


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_fable_5_1_generate_live() -> None:
    """Fable 5.1 accepts our request shape (adaptive thinking + effort) and generates."""
    model = get_model(
        "anthropic/claude-fable-5-1",
        config=GenerateConfig(effort="high", max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_fable_5_1_forced_tool_choice_live() -> None:
    """Forced tool choice must not 400 on Fable 5.1 (degraded to auto)."""
    from test_helpers.tools import addition

    model = get_model(
        "anthropic/claude-fable-5-1",
        config=GenerateConfig(max_tokens=1024),
    )
    response = await model.generate(
        input="What is 1 + 1? Use the addition tool to compute it.",
        tools=[addition()],
        tool_choice=ToolFunction(name="addition"),
    )
    assert len(response.completion) >= 1 or response.message.tool_calls


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize("reasoning_effort", ["none", "low", "high"])
async def test_anthropic_fable_5_2_generate_live(
    reasoning_effort: Literal["none", "low", "high"],
) -> None:
    """Fable 5.2 accepts our request shape at each effort, including `none`.

    `none` must not 400: thinking can't be disabled, so the field is omitted.
    """
    model = get_model(
        "anthropic/claude-fable-5-2",
        config=GenerateConfig(reasoning_effort=reasoning_effort, max_tokens=2048),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_fable_5_2_forced_tool_choice_live() -> None:
    """Forced tool choice must not 400 on Fable 5.2 (degraded to auto)."""
    await _check_forced_tool_choice_degrades("anthropic/claude-fable-5-2")


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_opus_5_5_generate_live() -> None:
    """Opus 5.5 accepts our request shape (adaptive thinking + effort) and generates."""
    model = get_model(
        "anthropic/claude-opus-5-5",
        config=GenerateConfig(effort="low", max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_opus_5_5_reasoning_effort_none_live() -> None:
    """reasoning_effort='none' must not 400 on Opus 5.5 (thinking stays on)."""
    model = get_model(
        "anthropic/claude-opus-5-5",
        config=GenerateConfig(reasoning_effort="none", max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_opus_5_5_forced_tool_choice_live() -> None:
    """Forced tool choice must not 400 on Opus 5.5 (degraded to auto)."""
    from test_helpers.tools import addition

    model = get_model(
        "anthropic/claude-opus-5-5",
        config=GenerateConfig(max_tokens=1024),
    )
    response = await model.generate(
        input="What is 1 + 1? Use the addition tool to compute it.",
        tools=[addition()],
        tool_choice=ToolFunction(name="addition"),
    )
    assert len(response.completion) >= 1 or response.message.tool_calls


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_sonnet_5_5_generate_live() -> None:
    """Sonnet 5.5 accepts our request shape (adaptive thinking + effort) and generates."""
    model = get_model(
        "anthropic/claude-sonnet-5-5",
        config=GenerateConfig(effort="low", max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize("effort", [None, "max"])
async def test_anthropic_sonnet_5_5_reasoning_effort_none_live(
    effort: Literal["max"] | None,
) -> None:
    """reasoning_effort='none' must not 400 on Sonnet 5.5 (sent as between_tools).

    `max` pins the effort clamp: the API rejects `between_tools` above `high`.
    """
    model = get_model(
        "anthropic/claude-sonnet-5-5",
        config=GenerateConfig(reasoning_effort="none", effort=effort, max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_bedrock
@pytest.mark.parametrize("effort", [None, "max"])
async def test_anthropic_sonnet_5_5_reasoning_effort_none_bedrock_live(
    effort: Literal["max"] | None,
) -> None:
    """reasoning_effort='none' (between_tools) must not 400 on Bedrock either."""
    model = get_model(
        "anthropic/bedrock/global.anthropic.claude-sonnet-5-5",
        config=GenerateConfig(reasoning_effort="none", effort=effort, max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_vertex
@pytest.mark.parametrize("effort", [None, "max"])
async def test_anthropic_sonnet_5_5_reasoning_effort_none_vertex_live(
    effort: Literal["max"] | None,
) -> None:
    """reasoning_effort='none' (between_tools) must not 400 on Vertex either."""
    model = get_model(
        "anthropic/vertex/claude-sonnet-5-5",
        config=GenerateConfig(reasoning_effort="none", effort=effort, max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_sonnet_5_5_forced_tool_choice_live() -> None:
    """Forced tool choice must not 400 on Sonnet 5.5 (degraded to auto)."""
    await _check_forced_tool_choice_degrades("anthropic/claude-sonnet-5-5")


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_anthropic_sonnet_5_5_forced_tool_choice_bedrock_live() -> None:
    """Forced tool choice must not 400 on Sonnet 5.5 via Bedrock (degraded to auto)."""
    await _check_forced_tool_choice_degrades(
        "anthropic/bedrock/global.anthropic.claude-sonnet-5-5"
    )


@pytest.mark.anyio
@skip_if_no_vertex
async def test_anthropic_sonnet_5_5_forced_tool_choice_vertex_live() -> None:
    """Forced tool choice must not 400 on Sonnet 5.5 via Vertex (degraded to auto)."""
    await _check_forced_tool_choice_degrades("anthropic/vertex/claude-sonnet-5-5")


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_anthropic_sonnet_4_6_bedrock_live() -> None:
    """Bedrock rejects API version 2026-10-21 in the body for Sonnet 4.6."""
    model = get_model(
        "anthropic/bedrock/us.anthropic.claude-sonnet-4-6",
        config=GenerateConfig(max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_anthropic_code_execution_bedrock_live() -> None:
    """Bedrock returns a 400 for the native code execution tool, so it is not sent."""
    model = get_model(
        "anthropic/bedrock/global.anthropic.claude-sonnet-5-5",
        config=GenerateConfig(max_tokens=1024),
    )
    response = await model.generate(
        input="Use your code execution tool to add 435678 and 23457.",
        tools=[code_execution()],
    )
    assert response.message.tool_calls or response.completion


@skip_if_no_bedrock
def test_anthropic_memory_bedrock_live() -> None:
    """Bedrock takes the native memory tool for Claude 4.6."""
    log = eval(
        Task(
            dataset=[
                Sample(
                    input="Use your memory tool to create /memories/note.txt containing the word blue."
                )
            ],
            solver=[use_tools(memory()), generate()],
        ),
        model="anthropic/bedrock/us.anthropic.claude-sonnet-4-6",
        max_tokens=1024,
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    call = next(e for e in log.samples[0].events if e.event == "model").call
    assert call is not None
    tools = call.request["tools"]
    assert isinstance(tools, list)
    assert any(
        isinstance(tool, dict) and tool.get("type") == "memory_20250818"
        for tool in tools
    )


@pytest.mark.anyio
@skip_if_no_vertex
async def test_anthropic_sonnet_4_6_vertex_live() -> None:
    """Vertex generate and count_tokens accept the SDK's API version."""
    model = get_model(
        "anthropic/vertex/claude-sonnet-4-6",
        config=GenerateConfig(max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1
    assert await model.count_tokens([ChatMessageUser(content="hello")]) > 0


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_haiku_5_5_generate_live() -> None:
    """Haiku 5.5 accepts our request shape (adaptive thinking + effort) and generates."""
    model = get_model(
        "anthropic/claude-haiku-5-5",
        config=GenerateConfig(reasoning_effort="low", max_tokens=1024),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize("effort", [None, "max"])
async def test_anthropic_haiku_5_5_reasoning_effort_none_live(
    effort: Literal["max"] | None,
) -> None:
    """reasoning_effort='none' (disabled thinking) must not 400 on Haiku 5.5.

    `max` pins the effort clamp: the API rejects disabled thinking above `high`.
    """
    model = get_model(
        "anthropic/claude-haiku-5-5",
        config=GenerateConfig(reasoning_effort="none", effort=effort, max_tokens=128),
    )
    response = await model.generate(input="Say hello in one short sentence.")
    assert len(response.completion) >= 1
    content = response.message.content
    assert not (
        isinstance(content, list)
        and any(isinstance(c, ContentReasoning) for c in content)
    )


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_haiku_5_5_forced_tool_choice_live() -> None:
    """Haiku 5.5 honors forced tool choice (no degrade to auto)."""
    from test_helpers.tools import addition

    model = get_model(
        "anthropic/claude-haiku-5-5", config=GenerateConfig(max_tokens=1024)
    )
    response = await model.generate(
        input="What is 1 + 1? Use the addition tool to compute it.",
        tools=[addition()],
        tool_choice=ToolFunction(name="addition"),
    )
    assert response.message.tool_calls
    assert response.message.tool_calls[0].function == "addition"
    assert "tool_choice_degraded" not in (response.metadata or {})


async def _check_forced_tool_choice_degrades(model_str: str) -> None:
    from test_helpers.tools import addition

    model = get_model(model_str, config=GenerateConfig(max_tokens=1024))
    response = await model.generate(
        input="What is 1 + 1? Use the addition tool to compute it.",
        tools=[addition()],
        tool_choice=ToolFunction(name="addition"),
    )
    assert len(response.completion) >= 1 or response.message.tool_calls
    assert response.metadata is not None
    assert response.metadata["tool_choice_degraded"]["used"] == {"type": "auto"}


@pytest.mark.anyio
@skip_if_no_anthropic
@pytest.mark.parametrize(
    "model_name",
    [
        "claude-sonnet-4-6",
        "claude-opus-4-8",
        "claude-sonnet-5",
        "claude-opus-5",
        "claude-haiku-5-5",
    ],
)
async def test_anthropic_forced_tool_choice_adaptive_thinking_live(
    model_name: str,
) -> None:
    """Forced tool choice is honored with adaptive thinking (reasoning_effort)."""
    await _check_forced_tool_choice_with_reasoning(f"anthropic/{model_name}")


@pytest.mark.anyio
@skip_if_no_bedrock
@pytest.mark.parametrize(
    "model_name", ["claude-sonnet-4-6", "claude-sonnet-5", "claude-haiku-5-5"]
)
async def test_anthropic_forced_tool_choice_adaptive_thinking_bedrock_live(
    model_name: str,
) -> None:
    """Forced tool choice is honored with adaptive thinking on Bedrock."""
    await _check_forced_tool_choice_with_reasoning(
        f"anthropic/bedrock/global.anthropic.{model_name}"
    )


@pytest.mark.anyio
@skip_if_no_vertex
@pytest.mark.parametrize(
    "model_name", ["claude-sonnet-4-6", "claude-sonnet-5", "claude-haiku-5-5"]
)
async def test_anthropic_forced_tool_choice_adaptive_thinking_vertex_live(
    model_name: str,
) -> None:
    """Forced tool choice is honored with adaptive thinking on Vertex."""
    await _check_forced_tool_choice_with_reasoning(f"anthropic/vertex/{model_name}")


async def _check_forced_tool_choice_with_reasoning(model_str: str) -> None:
    from test_helpers.tools import addition

    model = get_model(
        model_str, config=GenerateConfig(reasoning_effort="high", max_tokens=4096)
    )
    response = await model.generate(
        input="What is 1 + 1?",
        tools=[addition()],
        tool_choice=ToolFunction(name="addition"),
    )
    assert response.message.tool_calls
    assert response.message.tool_calls[0].function == "addition"
    assert not (response.metadata or {}).get("tool_choice_degraded")


# ---------------------------------------------------------------------------
# max_tokens default for xhigh / max effort (the model's output limit)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model_name,config_kwargs,expected",
    [
        # reasoning_effort: low/medium/high baseline (unchanged)
        ("claude-opus-4-7", {"reasoning_effort": "low"}, 32000 + 4096),
        ("claude-opus-4-7", {"reasoning_effort": "medium"}, 32000 + 10000),
        ("claude-opus-4-7", {"reasoning_effort": "high"}, 32000 + 16000),
        # reasoning_effort xhigh / max → the model's 128k output limit
        ("claude-opus-4-7", {"reasoning_effort": "xhigh"}, 128000),
        ("claude-opus-4-7", {"reasoning_effort": "max"}, 128000),
        # standalone effort xhigh / max → the same
        ("claude-opus-4-7", {"effort": "xhigh"}, 128000),
        ("claude-opus-4-7", {"effort": "max"}, 128000),
        # standalone effort low/medium/high: no bump (just the 32k base)
        ("claude-opus-4-7", {"effort": "high"}, 32000),
        # opus-4-0 has no xhigh: the 64k floor applies, capped at its 32k limit
        ("claude-opus-4-0", {"effort": "xhigh"}, 32000),
        # sonnet-4-7 (non-opus) with xhigh effort → 128k
        ("claude-sonnet-4-7", {"effort": "xhigh"}, 128000),
    ],
)
def test_anthropic_max_tokens_xhigh_max_effort(
    model_name: str, config_kwargs: dict, expected: int
) -> None:
    """A request at xhigh/max effort defaults max_tokens to the model's output limit."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(**config_kwargs)
    assert api.max_tokens_for_config(config) == expected


@skip_if_no_anthropic
def test_anthropic_max_effort_default_max_tokens_live() -> None:
    """The API accepts the output limit Inspect asks for at max effort."""
    log = eval(
        Task(dataset=[Sample(input="Say hello.")]),
        model="anthropic/claude-sonnet-4-6",
        reasoning_effort="max",
    )[0]
    assert log.status == "success"
    assert log.samples is not None
    call = next(e for e in log.samples[0].events if e.event == "model").call
    assert call is not None
    assert call.request["max_tokens"] == 128000


async def test_anthropic_container_replayed_after_client_tool_call() -> None:
    """Pending code execution must survive the round trip after a client tool call.

    When a turn mixes code-execution-backed server tool use with a client
    tool call, the turn ends with stop_reason "tool_use" while the code
    execution is still pending, and the response carries the container id.
    The follow-up request (which returns the client tool result) must:

    1. replay the pending server_tool_use block in the assistant message
       (the API can't resume work it isn't shown), and
    2. include the container id as the `container` param -- otherwise the
       API rejects the request with "container_id is required when there
       are pending tool uses generated by code execution with tools."

    Both currently fail: the pending block is dropped from the replay, and
    the container id is never sent (it is only threaded through same-turn
    pause_turn continuations).
    """
    from anthropic._models import construct_type
    from anthropic.types import Message

    from inspect_ai._util.content import ContentToolUse
    from inspect_ai.model import ModelOutput
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    init_sample_anthropic_assistant_internal()
    container_id = "container_0123456789"

    def message(
        content: list[dict[str, Any]], stop_reason: str, container: bool
    ) -> Message:
        data: dict[str, Any] = {
            "id": "msg_x",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-8",
            "content": content,
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if container:
            data["container"] = {
                "id": container_id,
                "expires_at": "2026-07-23T00:00:00Z",
            }
        return cast(Message, construct_type(value=data, type_=Message))

    head = message(
        [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_ce1",
                "name": "code_execution",
                "input": {"code": "print('hi')"},
                "caller": {"type": "direct"},
            },
            # no result block for the code execution above -- the client tool
            # call below ended the turn while it was still running
            {
                "type": "tool_use",
                "id": "toolu_client1",
                "name": "lookup_constant",
                "input": {"name": "alpha"},
            },
        ],
        stop_reason="tool_use",
        container=True,
    )
    # the follow-up response opens with the RESULT of the prior turn's pending
    # code execution (its use block lives in the prior assistant message)
    tail = message(
        [
            {
                "type": "code_execution_tool_result",
                "tool_use_id": "srvtoolu_ce1",
                "content": {
                    "type": "code_execution_result",
                    "stdout": "hi\n",
                    "stderr": "",
                    "return_code": 0,
                    "content": [],
                },
            },
            {"type": "text", "text": "done"},
        ],
        "end_turn",
        container=False,
    )

    final = message([{"type": "text", "text": "np"}], "end_turn", container=False)

    api = AnthropicAPI(model_name="claude-opus-4-8", api_key="test-key")
    create_mock = AsyncMock(side_effect=[head, tail, final])
    api.client.messages.create = create_mock  # type: ignore[method-assign]

    tools = [
        ToolInfo(
            name="lookup_constant",
            description="Look up a named constant.",
            parameters=ToolParams(
                properties={"name": ToolParam(type="string")}, required=["name"]
            ),
        )
    ]
    config = GenerateConfig()
    user = ChatMessageUser(content="go")

    output, _ = await api.generate([user], tools, "auto", config)
    assert isinstance(output, ModelOutput)
    assistant = output.message
    assert assistant.tool_calls, "client tool call should surface from the response"

    tool_result = ChatMessageTool(
        content="42",
        tool_call_id=assistant.tool_calls[0].id,
        function="lookup_constant",
    )
    output2, _ = await api.generate(
        [user, assistant, tool_result], tools, "auto", config
    )
    assert isinstance(output2, ModelOutput)

    # the orphaned result parsed (use block resolved from the prior turn)...
    assert isinstance(output2.message.content, list)
    assert any(
        isinstance(c, ContentToolUse) and c.tool_type == "code_execution"
        for c in output2.message.content
    )
    # ...and replays without duplicating the prior turn's use block
    replayed_tail = await assistant_message_block_params(output2.message)
    assert [b["type"] for b in replayed_tail] == ["code_execution_tool_result", "text"]

    follow_up_request = create_mock.call_args_list[1].kwargs

    # the pending code execution block must be replayed
    replayed_assistant = follow_up_request["messages"][1]
    replayed_blocks = [(b["type"], b.get("id")) for b in replayed_assistant["content"]]
    assert ("server_tool_use", "srvtoolu_ce1") in replayed_blocks

    # and the container id must accompany the request
    assert follow_up_request.get("container") == container_id

    # a later turn (the pending work now resolved) replays a stable shape:
    # the use block still with its own message, the result with its, and no
    # container param (the work is no longer pending -- see
    # _pending_container_for_input)
    output3, _ = await api.generate(
        [user, assistant, tool_result, output2.message, ChatMessageUser(content="ty")],
        tools,
        "auto",
        config,
    )
    assert isinstance(output3, ModelOutput)
    third_request = create_mock.call_args_list[2].kwargs
    assert "container" not in third_request
    third_blocks = [
        (b["type"], b.get("id"))
        for m in third_request["messages"]
        if m["role"] == "assistant"
        for b in m["content"]
    ]
    assert ("server_tool_use", "srvtoolu_ce1") in third_blocks
    assert "code_execution_tool_result" in [t for t, _ in third_blocks]


async def test_anthropic_stream_capture_restores_container() -> None:
    """The container must survive streaming despite the SDK dropping it.

    The SDK's non-beta stream accumulator drops `message_delta.container`, so
    the final snapshot reports `container=None` even though the wire carried
    the id (anthropics/anthropic-sdk-python#1776). Inspect's stream capture
    must restore it from the raw message_delta event.
    """
    from datetime import datetime, timezone

    from anthropic._models import construct_type
    from anthropic.types import Container, Message

    from inspect_ai.model._providers.anthropic import (
        _capture_compaction_from_stream,
    )

    # snapshot as the SDK produces it today: container missing
    snapshot = cast(
        Message,
        construct_type(
            value={
                "id": "msg_x",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-4-8",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
            type_=Message,
        ),
    )
    container = Container(
        id="container_from_delta",
        expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    class FakeStream:
        current_message_snapshot = snapshot

        def __aiter__(self) -> Any:
            async def events() -> Any:
                yield types.SimpleNamespace(type="message_start")
                yield types.SimpleNamespace(
                    type="message_delta",
                    delta=types.SimpleNamespace(type=None, container=container),
                )

            return events()

    message, _ = await _capture_compaction_from_stream(cast(Any, FakeStream()))
    assert message.container is not None
    assert message.container.id == "container_from_delta"


async def test_anthropic_stream_compaction_usage_sums_iterations() -> None:
    """Streamed compaction usage is the sum of `usage.iterations`.

    The SDK's non-beta stream accumulator drops `message_delta.usage.iterations`.
    The usage is from a live claude-haiku-5-5 response.
    """
    import json

    import httpx2

    iterations = [
        {
            "type": "compaction",
            "input_tokens": 48,
            "output_tokens": 415,
            "cache_creation_input_tokens": 60104,
        },
        {"type": "message", "input_tokens": 233, "output_tokens": 206},
    ]
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_x",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [],
                "usage": {"input_tokens": 48, "output_tokens": 8},
            },
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {
                "input_tokens": 233,
                "output_tokens": 206,
                "iterations": iterations,
            },
        },
        {"type": "message_stop"},
    ]
    sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, text=sse
        )

    model = get_model(
        "anthropic/claude-haiku-5-5",
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        memoize=False,
    )
    # streams at the default max_tokens
    output = await model.generate("hello")

    assert output.usage is not None
    assert output.usage.total_tokens == 61006
    assert output.input_context_tokens == 60152


async def test_anthropic_stream_capture_tolerates_compaction_delta() -> None:
    """A compaction_delta must not be reported as a text stream delta.

    The non-beta RawContentBlockDelta union has no compaction variant, so the
    SDK deserializes the event into TextDelta(type="compaction_delta",
    text=None); reporting that as StreamTextEvent raised a ValidationError.
    Delta reporting only runs with an on_stream consumer, so one is installed
    here to keep the dispatch path under test.
    """
    from anthropic._models import construct_type
    from anthropic.types import Message, RawMessageStreamEvent

    from inspect_ai.model._providers.anthropic import (
        _capture_compaction_from_stream,
    )
    from inspect_ai.model._stream import (
        ModelStreamObserver,
        StreamEvent,
        model_stream_observer,
    )

    snapshot = cast(
        Message,
        construct_type(
            value={
                "id": "msg_x",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [{"type": "compaction", "content": None}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
            type_=Message,
        ),
    )
    delta_event = construct_type(
        value={
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "compaction_delta", "content": "compacted summary"},
        },
        type_=RawMessageStreamEvent,
    )

    class FakeStream:
        current_message_snapshot = snapshot

        def __aiter__(self) -> Any:
            async def events() -> Any:
                yield types.SimpleNamespace(type="message_start")
                yield delta_event

            return events()

    collected: list[StreamEvent] = []

    async def collect(event: StreamEvent) -> None:
        collected.append(event)

    with model_stream_observer(ModelStreamObserver("anthropic/test", collect)):
        message, compaction_content = await _capture_compaction_from_stream(
            cast(Any, FakeStream())
        )
    assert compaction_content == "compacted summary"
    # the compaction block in the snapshot must be fixed up with the content
    assert getattr(message.content[0], "content", None) == "compacted summary"
    # the misparsed delta fell through to a heartbeat, not a text event
    assert collected == []


async def test_anthropic_stream_reports_no_deltas_without_on_stream() -> None:
    """Delta construction must not run for callers without on_stream.

    Anthropic auto-streams (reasoning / large max_tokens) for callers that
    never asked for stream events, so even a delta the SDK misparsed into an
    invalid shape (here text=None, which StreamTextEvent would reject) must
    not be able to fail their call.
    """
    from anthropic._models import construct_type
    from anthropic.types import Message

    from inspect_ai.model._providers.anthropic import (
        _capture_compaction_from_stream,
    )
    from inspect_ai.model._stream import ModelStreamObserver, model_stream_observer

    snapshot = cast(
        Message,
        construct_type(
            value={
                "id": "msg_x",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
            type_=Message,
        ),
    )

    class FakeStream:
        current_message_snapshot = snapshot

        def __aiter__(self) -> Any:
            async def events() -> Any:
                yield types.SimpleNamespace(type="message_start")
                # a text delta whose construction as StreamTextEvent would
                # raise ValidationError (text must be a str)
                yield types.SimpleNamespace(
                    type="content_block_delta",
                    index=0,
                    delta=types.SimpleNamespace(type="text_delta", text=None),
                )

            return events()

    # no observer at all (provider-internal generate)
    message, _ = await _capture_compaction_from_stream(cast(Any, FakeStream()))
    assert message.content[0].text == "hi"  # type: ignore[union-attr]

    # observer installed but no on_stream handler (a normal eval's generate)
    with model_stream_observer(ModelStreamObserver("anthropic/test", None)):
        message, _ = await _capture_compaction_from_stream(cast(Any, FakeStream()))
    assert message.content[0].text == "hi"  # type: ignore[union-attr]


@skip_if_no_anthropic
@pytest.mark.slow
async def test_anthropic_container_continuation_live() -> None:
    """Live check that a mixed server/client tool turn resumes its container.

    Exercises the shape behind the "container_id is required" 400 (see
    test_anthropic_container_replayed_after_client_tool_call): a client
    tool call ends the turn while native code execution is still running
    (a `sleep` makes that reliable), so the turn's response carries a
    pending server tool use. The tool-result follow-up must resume that
    work in the SAME container.

    The test observes only the public surface, using container state to
    tell true resumption apart from silent loss: the warmup step plants a
    random seed file and prints the seed, and the pending command echoes
    the seed back. If the pending call is dropped from the replay (the
    pre-fix behavior), the model -- whose replayed history then shows the
    call as never made -- re-runs it, in a fresh container where the seed
    file doesn't exist (or, if it re-runs the warmup too, holds a different
    seed), so the expected `marker-<seed>` never appears and the test
    FAILS. It skips only when the model didn't produce the mixed-turn shape
    at all (the prompt urges parallel tool calls but can't force them).
    """
    import re

    from inspect_ai.tool import ToolDef, ToolResult

    # the warmup plants a random seed AND prints it, so the test learns the
    # expected value. only the same container can echo `marker-<that seed>`
    # back: after a silent loss, a re-run prints a bare "marker-" (fresh
    # container, no seed file), and even re-running the warmup first yields a
    # DIFFERENT seed -- both loss modes are detected.
    warmup_cmd = (
        'head -c 9 /dev/urandom | base64 > /tmp/seed && echo "seed-$(cat /tmp/seed)"'
    )
    pending_cmd = 'sleep 5 && echo "marker-$(cat /tmp/seed)"'
    seed_re = re.compile(r"seed-([A-Za-z0-9+/]{10,})")

    async def code_execution_execute(code: str) -> ToolResult:
        """Execute code.

        Args:
            code: The code to execute.
        """
        # never called -- the anthropic option enables native code execution
        return f"executed {code}"

    async def lookup_constant(name: str) -> ToolResult:
        """Look up a named constant stored on the client machine.

        Args:
            name: Name of the constant.
        """
        return "42"

    tools = [
        ToolDef(
            code_execution_execute,
            name="code_execution",
            options={"providers": {"anthropic": {}}},
        ).as_tool(),
        ToolDef(lookup_constant, name="lookup_constant").as_tool(),
    ]

    # opus produces the parallel server+client tool call this test needs far
    # more reliably than sonnet
    model = get_model(
        "anthropic/claude-opus-4-8", config=GenerateConfig(max_tokens=4096)
    )
    # the warmup step matters twice over: it creates the container (so the
    # parallel step leaves pending work in an EXISTING container, the shape
    # that requires the follow-up request to name it), and it plants the seed
    # that only true resumption can read back
    prompt = (
        f"Step 1: use code execution to run the bash command `{warmup_cmd}` "
        "and wait for its result. Step 2: after you see that result, issue "
        "these two tool calls TOGETHER IN PARALLEL in your next step, before "
        f"seeing any results from either: (a) code execution running "
        f"`{pending_cmd}`; (b) lookup_constant with name='alpha'. They are "
        "independent -- do not wait for one before calling the other."
    )

    def exec_results(message: ChatMessage) -> str:
        if not isinstance(message, ChatMessageAssistant) or not isinstance(
            message.content, list
        ):
            return ""
        return " ".join(
            c.result
            for c in message.content
            if isinstance(c, ContentToolUse) and c.tool_type == "code_execution"
        )

    # drive the tool loop; the generate that follows a mixed pending turn is
    # the request that 400'd before the fix. whether the model leaves server
    # work pending when it makes the client tool call is up to the model, so
    # try a few fresh conversations before giving up.
    async def attempt() -> bool | None:
        """True: resumed; False: mixed turn but work lost; None: no mixed turn."""
        messages: list[ChatMessage] = [ChatMessageUser(content=prompt)]
        for _ in range(4):
            output = await model.generate(input=messages, tools=tools)
            messages.append(output.message)
            if not output.message.tool_calls:
                break
            for call in output.message.tool_calls:
                messages.append(
                    ChatMessageTool(
                        content="42", tool_call_id=call.id, function=call.function
                    )
                )
        # learn the planted seed from the warmup output
        seed_match = next(
            (m for msg in messages if (m := seed_re.search(exec_results(msg)))), None
        )
        if seed_match is None:
            return None
        marker = f"marker-{seed_match.group(1)}"
        # the mixed turn made a client tool call while the seeded command was
        # still running (its output absent from that message)
        mixed_turns = [
            i
            for i, m in enumerate(messages)
            if isinstance(m, ChatMessageAssistant)
            and m.tool_calls
            and marker not in exec_results(m)
        ]
        if not mixed_turns:
            return None
        # true resumption surfaced the EXACT planted seed in a later message
        resumed = any(
            marker in exec_results(later)
            for i in mixed_turns
            for later in messages[i + 1 :]
        )
        if resumed:
            # the resolved history must also replay cleanly on a later turn
            # (use block with its prior message, result with its own, no
            # container param) -- a 400 here would mean the replay still
            # presents the resolved work as pending
            messages.append(ChatMessageUser(content="Reply with just 'ok'."))
            await model.generate(input=messages, tools=tools)
        return resumed

    for _ in range(3):
        resumed = await attempt()
        if resumed is None:
            continue
        assert resumed, (
            "the mixed turn's pending code execution was not resumed: the "
            "seeded marker never surfaced, meaning the pending call was "
            "dropped from the replay and/or the container id was not sent"
        )
        break
    else:
        pytest.skip("model did not produce the mixed server/client tool turn")


# ---------------------------------------------------------------------------
# reasoning token counting (model_output_from_message)
# ---------------------------------------------------------------------------


class _CountTokensStub:
    """Duck-typed stand-in for AsyncAnthropic that records count_tokens calls.

    Mirrors the live API's validation: a user message with empty content is
    rejected (400 "user messages must have non-empty content").
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.messages = types.SimpleNamespace(count_tokens=self._count_tokens)

    async def _count_tokens(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        content = kwargs["messages"][0]["content"]
        if not content:
            raise RuntimeError(
                "Error code: 400 - messages.0: user messages must have "
                "non-empty content"
            )
        return types.SimpleNamespace(input_tokens=42)


def _thinking_response_message(thinking: str) -> Any:
    from anthropic.types.message import Message

    return Message.model_validate(
        {
            "id": "msg_01",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5",
            "content": [
                {"type": "thinking", "thinking": thinking, "signature": "sig"},
                {"type": "text", "text": "The answer is 4."},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 20},
        }
    )


@pytest.mark.anyio
async def test_anthropic_empty_thinking_skips_reasoning_token_count() -> None:
    """Empty thinking text must not be sent to the count_tokens API.

    On models where adaptive thinking runs by default (Sonnet 5, Fable 5) and
    no reasoning_effort is configured, the API's default display="omitted"
    returns thinking blocks whose text is "". Sending "" to count_tokens gets
    a 400 ("user messages must have non-empty content") on every generate —
    swallowed by the estimate fallback, which then reports reasoning_tokens=1.
    An empty block should be counted as 0 without touching the API.
    """
    from inspect_ai.model._providers.anthropic import (
        init_sample_anthropic_assistant_internal,
        model_output_from_message,
    )

    init_sample_anthropic_assistant_internal()
    client = _CountTokensStub()

    output, _ = await model_output_from_message(
        client,  # type: ignore[arg-type]
        "claude-sonnet-5",
        _thinking_response_message(thinking=""),
        [],
    )

    assert client.calls == [], (
        "count_tokens API must not be called for empty thinking text "
        f"(got {len(client.calls)} call(s): {client.calls})"
    )
    assert output.usage is not None
    # follows the existing "reasoning_tokens if > 0 else None" convention
    assert output.usage.reasoning_tokens is None


@pytest.mark.anyio
async def test_anthropic_nonempty_thinking_counts_reasoning_tokens() -> None:
    """Non-empty thinking text is still counted via the count_tokens API."""
    from inspect_ai.model._providers.anthropic import (
        init_sample_anthropic_assistant_internal,
        model_output_from_message,
    )

    init_sample_anthropic_assistant_internal()
    client = _CountTokensStub()

    output, _ = await model_output_from_message(
        client,  # type: ignore[arg-type]
        "claude-sonnet-5",
        _thinking_response_message(thinking="Let me reason this through."),
        [],
    )

    assert len(client.calls) == 1
    assert output.usage is not None
    assert output.usage.reasoning_tokens == 42


def _progress_update_response_message() -> Any:
    """An Opus 5.5 tool-use turn: an empty progress-update thinking block before each call."""
    from anthropic.types.message import Message

    return Message.model_validate(
        {
            "id": "msg_01",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig-1"},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "tool_a",
                    "input": {"x": "1"},
                },
                {"type": "thinking", "thinking": "", "signature": "sig-2"},
                {
                    "type": "tool_use",
                    "id": "toolu_2",
                    "name": "tool_b",
                    "input": {"x": "2"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 20},
        }
    )


@pytest.mark.anyio
async def test_anthropic_progress_update_thinking_between_tool_calls() -> None:
    """Empty progress-update thinking blocks between tool calls parse and replay intact.

    On Opus 5.5 (as on Fable 5.1) the text the model writes between tool calls
    arrives as `thinking` blocks whose text is empty at the default
    display="omitted". They must not hit the count_tokens API, must not become
    visible text, and must replay in place (signatures intact) ahead of the tool
    call each precedes.
    """
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
        model_output_from_message,
    )
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    arg = ToolParams(properties={"x": ToolParam(type="string")}, required=["x"])
    tools = [
        ToolInfo(name="tool_a", description="A.", parameters=arg),
        ToolInfo(name="tool_b", description="B.", parameters=arg),
    ]
    init_sample_anthropic_assistant_internal()
    client: Any = _CountTokensStub()
    output, _ = await model_output_from_message(
        client, "claude-opus-5-5", _progress_update_response_message(), tools
    )

    assert client.calls == []
    choice = output.choices[0]
    assert choice.stop_reason == "tool_calls"
    message = choice.message
    assert message.tool_calls is not None
    assert [tc.function for tc in message.tool_calls] == ["tool_a", "tool_b"]
    assert isinstance(message.content, list)
    reasoning = [c for c in message.content if isinstance(c, ContentReasoning)]
    assert [r.summary for r in reasoning] == ["", ""]
    assert not any(isinstance(c, ContentText) and c.text for c in message.content)

    replay = await assistant_message_block_params(message)
    assert [p["type"] for p in replay] == [
        "thinking",
        "tool_use",
        "thinking",
        "tool_use",
    ]
    assert [p.get("signature") for p in replay if p["type"] == "thinking"] == [
        "sig-1",
        "sig-2",
    ]


async def test_anthropic_interleaved_thinking_tool_calls_preserved() -> None:
    """Interleaved thinking and client tool calls must survive a parse/rebuild.

    A `[thinking, tool_use, thinking, tool_use]` turn must round-trip through
    parse -> ChatMessageAssistant -> rebuild with its thinking blocks still
    separated by their client tool calls -- not front-loaded and made adjacent.

    Claude 4+ interleaves thinking with client tool calls in a single turn. Parse
    routes thinking into `.content` but client tool calls into the separate
    `.tool_calls` list; rebuilding by appending all tool_use blocks last produces
    `[thinking, thinking, tool_use, tool_use]`, which the API rejects on replay
    with "thinking ... blocks in the latest assistant message cannot be modified".
    This is a pure structural test (constructed blocks, placeholder signatures, no
    network): the check is on block ORDER, so signature validity is irrelevant.
    """
    from anthropic.types import ContentBlock, ThinkingBlock, ToolUseBlock

    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        content_and_tool_calls_from_assistant_content_blocks,
        dump_anthropic_assistant_internal,
        init_sample_anthropic_assistant_internal,
    )
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    arg = ToolParams(properties={"x": ToolParam(type="string")}, required=["x"])
    tools = [
        ToolInfo(name="tool_a", description="Tool A.", parameters=arg),
        ToolInfo(name="tool_b", description="Tool B.", parameters=arg),
    ]
    interleaved: list[ContentBlock] = [
        ThinkingBlock(type="thinking", thinking="t1", signature="sig1"),
        ToolUseBlock(type="tool_use", id="a", name="tool_a", input={"x": "1"}),
        ThinkingBlock(type="thinking", thinking="t2", signature="sig2"),
        ToolUseBlock(type="tool_use", id="b", name="tool_b", input={"x": "2"}),
    ]

    def thinking_blocks_adjacent(order: list[str]) -> bool:
        idx = [i for i, t in enumerate(order) if t in ("thinking", "redacted_thinking")]
        return any(b == a + 1 for a, b in zip(idx, idx[1:]))

    init_sample_anthropic_assistant_internal()
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        interleaved, tools
    )
    message = ChatMessageAssistant(
        content=content, tool_calls=tool_calls, model="claude-opus-4-8"
    )
    order: list[str] = [
        p["type"] for p in await assistant_message_block_params(message)
    ]
    assert order == ["thinking", "tool_use", "thinking", "tool_use"], order
    assert not thinking_blocks_adjacent(order)

    # the interleaving must survive a serialize/restore of the assistant internal
    # (the position record round-trips like the rest of the internal state, e.g.
    # when a sample is resumed from a log on a later turn)
    dumped = dump_anthropic_assistant_internal()
    assert dumped is not None
    init_sample_anthropic_assistant_internal()  # reset
    init_sample_anthropic_assistant_internal(dumped)  # restore
    restored_order = [p["type"] for p in await assistant_message_block_params(message)]
    assert restored_order == ["thinking", "tool_use", "thinking", "tool_use"], (
        restored_order
    )


async def test_anthropic_tool_use_id_repeated_in_a_turn_records_no_position() -> None:
    from anthropic.types import ContentBlock, ThinkingBlock, ToolUseBlock

    from inspect_ai.model._providers.anthropic import (
        assistant_internal,
        content_and_tool_calls_from_assistant_content_blocks,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    blocks: list[ContentBlock] = [
        ThinkingBlock(type="thinking", thinking="t1", signature="sig1"),
        ToolUseBlock(type="tool_use", id="a", name="tool_a", input={"x": "1"}),
        ThinkingBlock(type="thinking", thinking="t2", signature="sig2"),
        ToolUseBlock(type="tool_use", id="a", name="tool_a", input={"x": "2"}),
        ToolUseBlock(type="tool_use", id="b", name="tool_a", input={"x": "3"}),
    ]
    content_and_tool_calls_from_assistant_content_blocks(blocks, [])

    internal = assistant_internal()
    assert "a" not in internal.client_tool_call_positions
    assert "a" not in internal.tool_call_internal_names
    assert internal.client_tool_call_positions["b"] == 2


@pytest.mark.parametrize("restore", [None, "current", "legacy"])
async def test_anthropic_call_to_another_function_replays_without_the_ids_name_and_position(
    restore: str | None,
) -> None:
    """A tool use id's internal name and position replay only with a call to its function.

    The parse records `bash` (called as `bash_session`) after the thinking
    block. The call as parsed replays with them; a call to `read_file` under
    the id (a filter changed the function and kept the id) replays under its
    own name, last. Both hold after a checkpoint restore, including one
    written before functions were recorded (`legacy`): the function is derived
    from the first message to hold the id, the call as parsed.
    """
    from dataclasses import replace

    from anthropic.types import ContentBlock, TextBlock, ThinkingBlock, ToolUseBlock

    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        content_and_tool_calls_from_assistant_content_blocks,
        dump_anthropic_assistant_internal,
        init_sample_anthropic_assistant_internal,
    )

    tools = [
        ToolInfo(name="bash_session", description="Run a command."),
        ToolInfo(name="read_file", description="Read a file."),
    ]
    blocks: list[ContentBlock] = [
        ThinkingBlock(type="thinking", thinking="t1", signature="s1"),
        ToolUseBlock(
            type="tool_use", id="a", name="bash", input={"command": "cat notes.txt"}
        ),
        TextBlock(type="text", text="Reading."),
    ]
    init_sample_anthropic_assistant_internal()
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        blocks, tools
    )
    assert tool_calls is not None and tool_calls[0].function == "bash_session"
    if restore is not None:
        dumped = dump_anthropic_assistant_internal()
        assert isinstance(dumped, dict)
        if restore == "legacy":
            del dumped["client_tool_call_functions"]
        init_sample_anthropic_assistant_internal()
        init_sample_anthropic_assistant_internal(dumped)

    async def replayed(call: ToolCall) -> list[tuple[str, object]]:
        message = ChatMessageAssistant(
            content=content, tool_calls=[call], model="claude-opus-4-8"
        )
        return [
            (block["type"], block.get("name"))
            for block in await assistant_message_block_params(message)
        ]

    native = [("thinking", None), ("tool_use", "bash"), ("text", None)]
    assert await replayed(tool_calls[0]) == native
    changed = replace(tool_calls[0], function="read_file", arguments={"path": "a"})
    assert await replayed(changed) == [
        ("thinking", None),
        ("text", None),
        ("tool_use", "read_file"),
    ]


@pytest.mark.parametrize("first", ["parsed", "cached", "shared"])
async def test_anthropic_state_restored_without_functions_is_the_first_holders(
    first: str,
) -> None:
    """A checkpoint written before functions were recorded restores names and positions.

    The function they are for is derived from the first message to hold the
    id. When that holds the call as parsed, it replays natively, and a later
    call to another function under the id replays from itself. Calls to two
    functions under the id in one message give no function, so neither
    replays the name or position.
    """
    from inspect_ai.model._assistant_internal import derive_recorded_functions
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    init_sample_anthropic_assistant_internal(
        {
            "tool_call_internal_names": {"a": "bash"},
            "client_tool_call_positions": {"a": 0},
        }
    )
    parsed = ToolCall(id="a", function="bash_session", arguments={"command": "ls"})
    changed = ToolCall(id="a", function="read_file", arguments={"path": "a"})

    async def replayed(*calls: ToolCall) -> list[tuple[str, object]]:
        message = ChatMessageAssistant(content="Running.", tool_calls=list(calls))
        return [
            (block["type"], block.get("name"))
            for block in await assistant_message_block_params(message)
        ]

    if first == "shared":
        assert await replayed(parsed, changed) == [
            ("text", None),
            ("tool_use", "bash_session"),
            ("tool_use", "read_file"),
        ]
        assert await replayed(parsed) == [("text", None), ("tool_use", "bash_session")]
        return
    if first == "parsed":
        assert await replayed(parsed) == [("tool_use", "bash"), ("text", None)]
    else:
        # the cached output as generated, before a filter changes its call
        derive_recorded_functions(
            ModelOutput.from_message(
                ChatMessageAssistant(content="Running.", tool_calls=[parsed])
            )
        )
    assert await replayed(changed) == [("text", None), ("tool_use", "read_file")]
    assert await replayed(parsed) == [("tool_use", "bash"), ("text", None)]


async def test_anthropic_interleaved_thinking_last_gets_no_content() -> None:
    """A turn ending in an interleaved thinking block must not end on thinking.

    Splicing a client tool call earlier in the turn can leave a thinking block as
    the final block (`[thinking, tool_use, thinking]`). The API rejects a message
    whose last block is thinking, so a placeholder text block must be appended.
    """
    from anthropic.types import ContentBlock, ThinkingBlock, ToolUseBlock

    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        content_and_tool_calls_from_assistant_content_blocks,
        init_sample_anthropic_assistant_internal,
    )
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    arg = ToolParams(properties={"x": ToolParam(type="string")}, required=["x"])
    tools = [ToolInfo(name="tool_a", description="A.", parameters=arg)]
    blocks: list[ContentBlock] = [
        ThinkingBlock(type="thinking", thinking="t1", signature="s1"),
        ToolUseBlock(type="tool_use", id="a", name="tool_a", input={"x": "1"}),
        ThinkingBlock(type="thinking", thinking="t2", signature="s2"),
    ]
    init_sample_anthropic_assistant_internal()
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        blocks, tools
    )
    message = ChatMessageAssistant(
        content=content, tool_calls=tool_calls, model="claude-opus-4-8"
    )
    order: list[str] = [
        p["type"] for p in await assistant_message_block_params(message)
    ]
    assert order == ["thinking", "tool_use", "thinking", "text"], order


async def test_anthropic_interleaved_parallel_tool_calls_grouped() -> None:
    """Parallel client tool calls at one interleaved position stay grouped in order."""
    from anthropic.types import ContentBlock, ThinkingBlock, ToolUseBlock

    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        content_and_tool_calls_from_assistant_content_blocks,
        init_sample_anthropic_assistant_internal,
    )
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    arg = ToolParams(properties={"x": ToolParam(type="string")}, required=["x"])
    tools = [
        ToolInfo(name="tool_a", description="A.", parameters=arg),
        ToolInfo(name="tool_b", description="B.", parameters=arg),
        ToolInfo(name="tool_c", description="C.", parameters=arg),
    ]
    blocks: list[ContentBlock] = [
        ThinkingBlock(type="thinking", thinking="t1", signature="s1"),
        ToolUseBlock(type="tool_use", id="a", name="tool_a", input={"x": "1"}),
        ToolUseBlock(type="tool_use", id="b", name="tool_b", input={"x": "2"}),
        ThinkingBlock(type="thinking", thinking="t2", signature="s2"),
        ToolUseBlock(type="tool_use", id="c", name="tool_c", input={"x": "3"}),
    ]
    init_sample_anthropic_assistant_internal()
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        blocks, tools
    )
    message = ChatMessageAssistant(
        content=content, tool_calls=tool_calls, model="claude-opus-4-8"
    )
    params = await assistant_message_block_params(message)
    assert [p["type"] for p in params] == [
        "thinking",
        "tool_use",
        "tool_use",
        "thinking",
        "tool_use",
    ], [p["type"] for p in params]
    assert [p["id"] for p in params if p["type"] == "tool_use"] == ["a", "b", "c"]


async def test_anthropic_unrecorded_tool_call_appended_last() -> None:
    """A client tool call with no recorded interleave position falls back to last.

    Messages assembled outside the Anthropic parse (another provider's history, a
    scaffold-built message) carry no recorded position; those tool calls must land
    after the content, matching the historical append-last behavior.
    """
    from inspect_ai._util.content import ContentReasoning
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )
    from inspect_ai.tool._tool_call import ToolCall

    init_sample_anthropic_assistant_internal()  # empty: no positions recorded
    message = ChatMessageAssistant(
        content=[ContentReasoning(summary="t1", reasoning="s1", redacted=True)],
        tool_calls=[ToolCall(id="z", function="tool_a", arguments={"x": "1"})],
        model="claude-opus-4-8",
    )
    order: list[str] = [
        p["type"] for p in await assistant_message_block_params(message)
    ]
    assert order == ["thinking", "tool_use"], order


async def test_anthropic_collapsed_message_ignores_recorded_positions() -> None:
    """A collapsed assistant message falls back to append-last tool placement.

    `combine_messages` concatenates two messages' content and tool_calls, so a
    position recorded against the second message's content would splice its
    tool_use into the first message's items. Positions are only meaningful
    within the message they were recorded against: a message carrying
    `combined_from` metadata must use the historical append-last placement.
    """
    from anthropic.types import ContentBlock, ThinkingBlock, ToolUseBlock

    from inspect_ai.model._model import combine_messages
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        content_and_tool_calls_from_assistant_content_blocks,
        init_sample_anthropic_assistant_internal,
    )
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    arg = ToolParams(properties={"x": ToolParam(type="string")}, required=["x"])
    tools = [ToolInfo(name="tool_a", description="Tool A.", parameters=arg)]
    wire: list[ContentBlock] = [
        ThinkingBlock(type="thinking", thinking="t1", signature="sig1"),
        ToolUseBlock(type="tool_use", id="a", name="tool_a", input={"x": "1"}),
        ThinkingBlock(type="thinking", thinking="t2", signature="sig2"),
    ]

    init_sample_anthropic_assistant_internal()
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        wire, tools
    )
    injected = ChatMessageAssistant(content="I'll check.", model="claude-opus-4-8")
    parsed = ChatMessageAssistant(
        content=content, tool_calls=tool_calls, model="claude-opus-4-8"
    )
    combined = combine_messages(injected, parsed, ChatMessageAssistant)
    assert isinstance(combined, ChatMessageAssistant)
    assert combined.metadata and "combined_from" in combined.metadata

    order: list[str] = [
        p["type"] for p in await assistant_message_block_params(combined)
    ]
    # recorded position 1 is relative to the parsed message alone; in the
    # combined message it would land the tool_use inside the injected text.
    # Appended last (with thinking blocks front-loaded by the fallback) is the
    # historical, deterministic behavior.
    assert order[-1] == "tool_use", order
    assert order[0] == "text", order


@pytest.mark.anyio
async def test_reasoning_tokens_use_reported_thinking_tokens() -> None:
    """Prefer the API's own thinking-token count over re-counting the text.

    Re-counting costs an extra count_tokens round trip per thinking block and
    prices the summary rather than the reasoning it stands in for.
    """
    from anthropic.types import Message, OutputTokensDetails, ThinkingBlock, Usage

    from inspect_ai.model._providers.anthropic import model_output_from_message

    message = Message(
        id="msg_reported",
        type="message",
        role="assistant",
        model="claude-opus-4-8",
        stop_reason="end_turn",
        content=[ThinkingBlock(type="thinking", thinking="deliberating", signature="")],
        usage=Usage(
            input_tokens=10,
            output_tokens=500,
            output_tokens_details=OutputTokensDetails(thinking_tokens=412),
        ),
    )

    def fail_if_called(*args: object, **kwargs: object) -> None:
        raise AssertionError("count_tokens called despite a reported count")

    with patch(
        "inspect_ai.model._providers.anthropic.count_tokens", new=fail_if_called
    ):
        output, _ = await model_output_from_message(
            client=cast(Any, object()),
            model="claude-opus-4-8",
            message=message,
            tools=[],
        )

    assert output.usage is not None
    assert output.usage.reasoning_tokens == 412
    # subset, not additive: output already includes thinking; total = in + out
    assert output.usage.output_tokens == 500
    assert output.usage.total_tokens == 510


@pytest.mark.anyio
async def test_reasoning_tokens_fall_back_to_counting_thinking_text() -> None:
    """Endpoints that report no thinking-token detail still get a count."""
    from anthropic.types import Message, ThinkingBlock, Usage

    from inspect_ai.model._providers.anthropic import model_output_from_message

    message = Message(
        id="msg_unreported",
        type="message",
        role="assistant",
        model="claude-opus-4-8",
        stop_reason="end_turn",
        content=[ThinkingBlock(type="thinking", thinking="deliberating", signature="")],
        usage=Usage(input_tokens=10, output_tokens=500),
    )

    async def fake_count_tokens(*args: object, **kwargs: object) -> int:
        return 37

    with patch(
        "inspect_ai.model._providers.anthropic.count_tokens", new=fake_count_tokens
    ):
        output, _ = await model_output_from_message(
            client=cast(Any, object()),
            model="claude-opus-4-8",
            message=message,
            tools=[],
        )

    assert output.usage is not None
    assert output.usage.reasoning_tokens == 37


def test_content_list_preserves_every_internal_payload() -> None:
    flattened = "\n".join(
        [
            "first",
            content_internal_tag({"a": 1}),
            "second",
            content_internal_tag({"b": 2}),
        ]
    )

    content = _content_list(flattened)

    assert [
        (block.text, block.internal)
        for block in content
        if isinstance(block, ContentText)
    ] == [("first", {"a": 1}), ("second", {"b": 2})]


@pytest.mark.parametrize("text", ["just text", ""])
def test_content_list_without_internal_is_a_single_block(text: str) -> None:
    content = _content_list(text)

    assert content == [ContentText(text=text)]


@pytest.mark.anyio
async def test_anthropic_output_records_message_id_as_response_id() -> None:
    from anthropic.types import Message, Usage

    from inspect_ai.model._providers.anthropic import model_output_from_message

    message = Message(
        id="msg_response",
        type="message",
        role="assistant",
        model="claude-opus-4-8",
        stop_reason="end_turn",
        content=[],
        usage=Usage(input_tokens=1, output_tokens=1),
    )
    output, _ = await model_output_from_message(
        client=None,
        model="claude-opus-4-8",
        message=message,
        tools=[],
    )

    assert output.response_id == "msg_response"


# --- request decisions by model: defaults, betas, streaming, name reading ----


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("claude-3-haiku-20240307", 4096),
        ("claude-3-5-sonnet-20241022", 4096),
        ("claude-3-7-sonnet-20250219", 32000),
        ("claude-sonnet-4-6", 32000),
        ("claude-fable-5", 32000),
    ],
)
def test_anthropic_default_max_tokens(model_name: str, expected: int) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert api.max_tokens() == expected
    assert api.max_tokens_for_config(GenerateConfig()) == expected


def test_anthropic_unrecognized_name_gets_128k_output_ceiling() -> None:
    api = AnthropicAPI(model_name="claude-saga-6", api_key="test-key")
    config = GenerateConfig(reasoning_tokens=200_000)
    assert api.max_tokens_for_config(config) == 128_000


@pytest.mark.parametrize(
    "model_name", ["claude-3-7-sonnet-20250219", "claude-sonnet-4-1-20250805"]
)
def test_anthropic_budget_only_models_send_reasoning_effort_as_budget(
    model_name: str,
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(reasoning_effort="high", max_tokens=64000)
    params, _extra_body, _headers, _betas = api.completion_config(config)
    assert params["thinking"] == {
        "type": "enabled",
        "budget_tokens": 16000,
        "display": "summarized",
    }


@pytest.mark.parametrize(
    "config,expected",
    [
        (GenerateConfig(reasoning_effort="high", max_tokens=16000), True),
        (GenerateConfig(reasoning_effort="high", max_tokens=8192), False),
        (GenerateConfig(max_tokens=16000), False),
    ],
)
def test_anthropic_output_128k_beta_needs_thinking_and_room(
    config: GenerateConfig, expected: bool
) -> None:
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    _params, _extra_body, _headers, betas = api.completion_config(config)
    assert ("output-128k-2025-02-19" in betas) is expected


@pytest.mark.parametrize(
    "config,expected",
    [
        (GenerateConfig(reasoning_effort="high", max_tokens=1000), True),
        (GenerateConfig(max_tokens=1000), False),
        (GenerateConfig(max_tokens=8192), True),
    ],
)
def test_anthropic_auto_streaming(config: GenerateConfig, expected: bool) -> None:
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    assert api.auto_streaming(config) is expected


class _RequestCaptured(Exception):
    def __init__(self, request: dict[str, Any]) -> None:
        self.request = request


async def _generate_request(
    api: AnthropicAPI, config: GenerateConfig, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """The request `generate()` builds, captured before it is sent."""

    async def capture(request: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        raise _RequestCaptured(request)

    monkeypatch.setattr(api, "_perform_request_and_continuations", capture)
    with pytest.raises(_RequestCaptured) as captured:
        await api.generate(
            input=[ChatMessageUser(content="hello")],
            tools=[],
            tool_choice="auto",
            config=config,
        )
    return captured.value.request


@pytest.mark.parametrize(
    "model_name,config,expected",
    [
        ("claude-sonnet-4-5", GenerateConfig(reasoning_tokens=2048), True),
        ("claude-opus-4-8", GenerateConfig(reasoning_effort="high"), True),
        # the beta is for Claude 4 and later
        ("claude-3-7-sonnet-20250219", GenerateConfig(reasoning_tokens=2048), False),
        ("claude-sonnet-4-5", GenerateConfig(), False),
    ],
)
async def test_anthropic_interleaved_thinking_beta(
    model_name: str,
    config: GenerateConfig,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    request = await _generate_request(
        api, config.merge(GenerateConfig(max_tokens=4096)), monkeypatch
    )
    betas = request["extra_headers"].get("anthropic-beta", "")
    assert ("interleaved-thinking-2025-05-14" in betas) is expected


def test_anthropic_reads_model_after_a_claude_like_prefix() -> None:
    """A deployment prefix that looks like a Claude name does not hide the model."""
    api = AnthropicAPI(model_name="claude-code-1.claude-opus-5", api_key="test-key")
    config = GenerateConfig(reasoning_effort="none", effort="xhigh", max_tokens=64)
    params, _extra_body, _headers, _betas = api.completion_config(config)
    # Opus 5: thinking can be disabled, at effort `high` or below
    assert params["thinking"] == {"type": "disabled"}
    assert params["output_config"] == {"effort": "high"}


@pytest.mark.parametrize("model_name", ["claude-sonnet-5-20260101", "claude-opus-5-5m"])
def test_anthropic_claude_5_suffix_is_not_a_point_release(model_name: str) -> None:
    """A date or a context-window suffix leaves the base release: Sonnet 5, Opus 5."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(reasoning_effort="none", max_tokens=64)
    params, _extra_body, _headers, _betas = api.completion_config(config)
    assert params["thinking"] == {"type": "disabled"}


def _text_editor_tool() -> ToolInfo:
    from inspect_ai.tool._tool_params import ToolParam, ToolParams

    names = [
        "command",
        "file_text",
        "insert_line",
        "new_str",
        "old_str",
        "path",
        "view_range",
    ]
    return ToolInfo(
        name="text_editor",
        description="Edit files.",
        parameters=ToolParams(
            properties={name: ToolParam(type="string") for name in names}
        ),
    )


@pytest.mark.parametrize(
    "model_name,expected",
    [
        ("claude-3-haiku-20240307", "text_editor_20250124"),
        ("claude-3-7-sonnet-20250219", "text_editor_20250124"),
        ("claude-3-5-sonnet-20241022", "text_editor_20241022"),
        ("claude-sonnet-4-5", "text_editor_20250728"),
        ("claude-opus-4-20250514", "text_editor_20250728"),
        ("claude-opus-4-1", "text_editor_20250728"),
        ("claude-opus-4-5", "text_editor_20250728"),
        ("claude-opus-4-8", "text_editor_20250728"),
        ("claude-opus-5", "text_editor_20250728"),
        # a release the provider doesn't list gets the newest version
        ("claude-saga-6", "text_editor_20250728"),
        ("some-other-model", "text_editor_20250728"),
        # these two have no native text editor
        ("claude-3-opus-20240229", None),
        ("claude-3-5-haiku-20241022", None),
    ],
)
def test_anthropic_text_editor_tool_version(
    model_name: str, expected: str | None
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    param = api.text_editor_tool_param(_text_editor_tool())
    assert (param["type"] if param else None) == expected


@pytest.mark.parametrize(
    "model,thinking_first",
    [
        # Claude 3 has no interleaved thinking, so its thinking goes first
        ("claude-3-7-sonnet-20250219", True),
        ("us.anthropic.claude-3-7-sonnet-20250219-v1:0", True),
        ("claude-3.7-sonnet", True),
        ("claude-sonnet-4-5", False),
        ("claude-opus-5", False),
        ("gpt-5", False),
        (None, False),
    ],
)
async def test_anthropic_claude_3_message_replays_thinking_first(
    model: str | None, thinking_first: bool
) -> None:
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    message = ChatMessageAssistant(
        content=[
            ContentText(text="answer"),
            ContentReasoning(reasoning="sig", summary="thought"),
            ContentText(text="more"),
        ],
        model=model,
    )
    blocks = await assistant_message_block_params(message)
    assert (blocks[0]["type"] == "thinking") is thinking_first


@pytest.mark.parametrize(
    "model",
    ["claude-3-7-sonnet-20250219", "us.anthropic.claude-3-7-sonnet-20250219-v1:0"],
)
async def test_anthropic_claude_3_message_keeps_its_first_thinking_block_first(
    model: str,
) -> None:
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="sig", summary="thought"),
            ContentReasoning(reasoning="", redacted=True, signature="data"),
            ContentText(text="answer"),
        ],
        model=model,
    )
    blocks = await assistant_message_block_params(message)
    assert [block["type"] for block in blocks] == [
        "thinking",
        "redacted_thinking",
        "text",
    ]


@pytest.mark.parametrize(
    "model_name,expected",
    [
        # a listed release is looked up under its own name
        ("claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"),
        ("claude-opus-4-8", "anthropic/claude-opus-4-8"),
        ("claude-3-7-sonnet-20250219", "anthropic/claude-3-7-sonnet-20250219"),
        # ... written as the model database has it
        ("claude-opus-4.8", "anthropic/claude-opus-4-8"),
        ("claude-sonnet-4.5", "anthropic/claude-sonnet-4-5"),
        ("claude-4-sonnet-20250514", "anthropic/claude-sonnet-4-0-20250514"),
        ("claude-3.7-sonnet", "anthropic/claude-3-7-sonnet"),
    ],
)
def test_anthropic_input_tokens_name_for_listed_release(
    model_name: str, expected: str
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert api.input_tokens_name() == expected


@pytest.mark.parametrize(
    "model_name,thinking_type",
    [
        # dotted versions, as gateways such as OpenRouter write them
        ("claude-sonnet-4.5", "enabled"),
        ("claude-opus-4.1", "enabled"),
        ("claude-3.7-sonnet", "enabled"),
        ("claude-sonnet-4.6", "adaptive"),
        # Claude 4 names that put the version first
        ("claude-4-sonnet-20250514", "enabled"),
        ("claude-4.5-sonnet", "enabled"),
        ("claude-4-sonnet-thinking", "enabled"),
        # any capitalization, as in an Azure deployment name
        ("Claude-4-0-Sonnet-2411", "enabled"),
        # Claude 3.5 has no thinking
        ("claude-3.5-sonnet", None),
        # a two-digit minor is a 4.x release newer than any listed, not 4.1
        ("claude-opus-4-10", "adaptive"),
    ],
)
def test_anthropic_reads_dotted_and_version_first_names(
    model_name: str, thinking_type: str | None
) -> None:
    """Each name gets the thinking its release takes.

    The dotted and version-first names of Claude 4.5 and earlier got adaptive
    thinking, which those releases reject.
    """
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(max_tokens=32_000, reasoning_effort="high")
    params, _e, _h, _b = api.completion_config(config)
    assert params.get("thinking", {}).get("type") == thinking_type


def test_anthropic_version_first_name_keeps_its_line() -> None:
    """Opus 4 has a 32,000-token output limit, which the other Claude 4 lines don't."""
    api = AnthropicAPI(model_name="claude-4-opus-20250514", api_key="test-key")
    assert api.max_tokens_for_config(GenerateConfig(reasoning_effort="high")) == 32_000
    api = AnthropicAPI(model_name="claude-4-sonnet-20250514", api_key="test-key")
    assert api.max_tokens_for_config(GenerateConfig(reasoning_effort="high")) == 48_000


def _sdk_assistant_block_types() -> list[str]:
    """The `type` of every block in the SDK's assistant content unions.

    The provider calls the non-beta client, which also receives beta-only block
    types (under the beta headers it sends), so both unions count.
    """
    from typing import get_args

    from anthropic.types import ContentBlock
    from anthropic.types.beta import BetaContentBlock

    types: set[str] = set()
    for union in (ContentBlock, BetaContentBlock):
        for block_cls in get_args(get_args(union)[0]):
            types.update(get_args(block_cls.model_fields["type"].annotation))
    return sorted(types)


# Block types the conversion skips with a warning. Inspect's own requests don't
# produce them (it declares no tool search tool and uploads no container
# files, and its MCP beta doesn't list tools); the public converters can meet
# them in replies to requests Inspect didn't build.
_UNSUPPORTED_ASSISTANT_BLOCK_TYPES = {
    "container_upload",
    "mcp_tool_listing",
    "tool_search_tool_result",
}

_UNKNOWN_BLOCK_TYPE = "a_block_type_from_the_future"


@pytest.mark.parametrize(
    "block_type", [*_sdk_assistant_block_types(), _UNKNOWN_BLOCK_TYPE]
)
def test_anthropic_assistant_block_types_are_read_or_warned(
    block_type: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every assistant block type reaches a handler or the default warning arm.

    The block is built as the non-beta client builds a response, which parses a
    type it doesn't know as a loose `TextBlock`. A new SDK block type fails here
    until it is handled or listed in `_UNSUPPORTED_ASSISTANT_BLOCK_TYPES`. A
    skipped block leaves the rest of the reply. This checks dispatch only; each
    handler's conversion has its own tests.
    """
    from anthropic.types import Message

    from inspect_ai._util import logger as util_logger
    from inspect_ai.model._providers.anthropic import (
        content_and_tool_calls_from_assistant_content_blocks,
        init_sample_anthropic_assistant_internal,
    )

    monkeypatch.setattr(util_logger, "_warned", [])
    message = Message.model_construct(
        id="msg",
        type="message",
        role="assistant",
        model="claude",
        content=[{"type": "text", "text": "kept"}, {"type": block_type}],
        stop_reason="end_turn",
        usage={"input_tokens": 1, "output_tokens": 1},
    )
    init_sample_anthropic_assistant_internal()
    skipped = f"'{block_type}' is not supported and was skipped"

    if block_type in {*_UNSUPPORTED_ASSISTANT_BLOCK_TYPES, _UNKNOWN_BLOCK_TYPE}:
        content, _ = content_and_tool_calls_from_assistant_content_blocks(
            message.content, []
        )
        assert content == [ContentText(text="kept")]
        assert skipped in caplog.text
    else:
        try:
            content_and_tool_calls_from_assistant_content_blocks(message.content, [])
        except Exception:
            # a handler may fail on the empty block; only the default arm matters
            pass
        assert skipped not in caplog.text


def _sdk_server_tool_names() -> list[str]:
    from typing import get_args

    from anthropic.types import ServerToolUseBlock
    from anthropic.types.beta import BetaServerToolUseBlock

    names: set[str] = set()
    for block_cls in (ServerToolUseBlock, BetaServerToolUseBlock):
        names.update(get_args(block_cls.model_fields["name"].annotation))
    return sorted(names)


_UNSUPPORTED_SERVER_TOOL_NAMES = {
    "tool_search_tool_bm25",
    "tool_search_tool_regex",
}

_UNKNOWN_SERVER_TOOL_NAME = "a_server_tool_from_the_future"


@pytest.mark.parametrize(
    "tool_name", [*_sdk_server_tool_names(), _UNKNOWN_SERVER_TOOL_NAME]
)
def test_anthropic_server_tool_names_are_read_or_warned(
    tool_name: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every SDK server_tool_use name is either handled or warned and skipped."""
    from anthropic.types import Message, ServerToolUseBlock
    from anthropic.types.beta import BetaServerToolUseBlock

    from inspect_ai._util import logger as util_logger
    from inspect_ai.model._providers.anthropic import (
        _ServerToolSpanRecorder,
        content_and_tool_calls_from_assistant_content_blocks,
        init_sample_anthropic_assistant_internal,
    )

    monkeypatch.setattr(util_logger, "_warned", [])
    message = Message.model_construct(
        id="msg",
        type="message",
        role="assistant",
        model="claude",
        content=[
            {
                "type": "server_tool_use",
                "id": "srvtoolu_1",
                "name": tool_name,
                "input": {},
            },
            {"type": "text", "text": "kept"},
        ],
        stop_reason="end_turn",
        usage={"input_tokens": 1, "output_tokens": 1},
    )
    init_sample_anthropic_assistant_internal()
    pending_tool_uses: dict[str, ServerToolUseBlock | BetaServerToolUseBlock] = {}
    span_recorder = _ServerToolSpanRecorder()

    content, _ = content_and_tool_calls_from_assistant_content_blocks(
        message.content,
        [],
        pending_tool_uses=pending_tool_uses,
        span_recorder=span_recorder,
    )
    skipped = f"'{tool_name}' is not supported and was skipped"

    if tool_name in {*_UNSUPPORTED_SERVER_TOOL_NAMES, _UNKNOWN_SERVER_TOOL_NAME}:
        assert content == [ContentText(text="kept")]
        assert pending_tool_uses == {}
        assert span_recorder.take_spans(include_open=True) == []
        assert skipped in caplog.text
    elif tool_name == "advisor":
        assert len(content) == 2
        assert content[1] == ContentText(text="kept")
        assert skipped not in caplog.text
    else:
        assert "srvtoolu_1" in pending_tool_uses
        assert len(span_recorder.take_spans(include_open=True)) == 1
        assert skipped not in caplog.text


@pytest.mark.parametrize("tool_name", sorted(_UNSUPPORTED_SERVER_TOOL_NAMES))
@pytest.mark.parametrize("beta", [False, True])
async def test_anthropic_skipped_tool_search_replays_cleanly(
    tool_name: str,
    beta: bool,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skipping tool_search_tool_result drops its server_tool_use so replay stays valid."""
    from anthropic.types import Message
    from anthropic.types.beta import BetaMessage

    from inspect_ai._util import logger as util_logger
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        has_pending_server_work,
        init_sample_anthropic_assistant_internal,
        model_output_from_message,
    )

    monkeypatch.setattr(util_logger, "_warned", [])
    init_sample_anthropic_assistant_internal()
    msg_cls = BetaMessage if beta else Message
    message: Any = msg_cls.model_validate(
        {
            "id": "msg_ts",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-8",
            "content": [
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_ts",
                    "name": tool_name,
                    "input": {"query": "weather"},
                    **({"caller": {"type": "direct"}} if beta else {}),
                },
                {
                    "type": "tool_search_tool_result",
                    "tool_use_id": "srvtoolu_ts",
                    "content": {
                        "type": "tool_search_tool_search_result",
                        "tool_references": [],
                    },
                },
                {"type": "text", "text": "Here is the answer."},
            ],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )

    output, _ = await model_output_from_message(None, "claude-opus-4-8", message, [])
    assistant_msg = output.choices[0].message

    assert assistant_msg.content == [ContentText(text="Here is the answer.")]
    assert assistant_msg.id is not None
    assert not has_pending_server_work(assistant_msg.id)
    assert "'tool_search_tool_result' is not supported and was skipped" in caplog.text

    replayed = await assistant_message_block_params(assistant_msg)
    assert len(replayed) == 1
    assert replayed[0]["type"] == "text"
    assert replayed[0]["text"] == "Here is the answer."


async def test_anthropic_skipped_tool_search_preserves_supported_server_tool_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A skipped tool search in the same turn does not corrupt a supported span."""
    from anthropic.types import Message

    from inspect_ai._util import logger as util_logger
    from inspect_ai.model._providers.anthropic import (
        assistant_message_block_params,
        has_pending_server_work,
        init_sample_anthropic_assistant_internal,
        model_output_from_message,
    )

    monkeypatch.setattr(util_logger, "_warned", [])
    init_sample_anthropic_assistant_internal()
    message = Message.model_validate(
        {
            "id": "msg_mixed",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-8",
            "content": [
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_ts",
                    "name": "tool_search_tool_bm25",
                    "input": {"query": "weather"},
                },
                {
                    "type": "tool_search_tool_result",
                    "tool_use_id": "srvtoolu_ts",
                    "content": {
                        "type": "tool_search_tool_search_result",
                        "tool_references": [],
                    },
                },
                {
                    "type": "server_tool_use",
                    "id": "srvtoolu_ws",
                    "name": "web_search",
                    "input": {"query": "iceland"},
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srvtoolu_ws",
                    "content": [
                        {
                            "type": "web_search_result",
                            "encrypted_content": "enc",
                            "title": "Iceland",
                            "url": "https://example.com/iceland",
                        }
                    ],
                },
                {"type": "text", "text": "Done."},
            ],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )

    output, _ = await model_output_from_message(None, "claude-opus-4-8", message, [])
    assistant_msg = output.choices[0].message

    assert assistant_msg.id is not None
    assert not has_pending_server_work(assistant_msg.id)
    replayed = await assistant_message_block_params(assistant_msg)
    assert [b["type"] for b in replayed] == [
        "server_tool_use",
        "web_search_tool_result",
        "text",
    ]
    assert replayed[0]["type"] == "server_tool_use"
    assert replayed[0]["id"] == "srvtoolu_ws"


@pytest.mark.parametrize("beta", [False, True])
async def test_assistant_message_blocks_matches_sdk_types_without_warnings(
    beta: bool,
) -> None:
    """`assistant_message_blocks` returns the matching beta or non-beta SDK block classes."""
    import warnings

    from anthropic.types import (
        BashCodeExecutionToolResultBlock,
        CodeExecutionToolResultBlock,
        Message,
        RedactedThinkingBlock,
        ServerToolUseBlock,
        TextBlock,
        TextEditorCodeExecutionToolResultBlock,
        ThinkingBlock,
        ToolUseBlock,
        WebFetchToolResultBlock,
        WebSearchToolResultBlock,
    )
    from anthropic.types.beta import (
        BetaBashCodeExecutionToolResultBlock,
        BetaCodeExecutionToolResultBlock,
        BetaMessage,
        BetaRedactedThinkingBlock,
        BetaServerToolUseBlock,
        BetaTextBlock,
        BetaTextEditorCodeExecutionToolResultBlock,
        BetaThinkingBlock,
        BetaToolUseBlock,
        BetaWebFetchToolResultBlock,
        BetaWebSearchToolResultBlock,
    )

    from inspect_ai.model._providers.anthropic import (
        assistant_message_blocks,
        init_sample_anthropic_assistant_internal,
        model_output_from_message,
    )

    init_sample_anthropic_assistant_internal()
    msg_cls = BetaMessage if beta else Message
    caller = {"caller": {"type": "direct"}} if beta else {}
    wire_message: Any = msg_cls.model_validate(
        {
            "id": "msg_all",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-4-8",
            "content": [
                {"type": "thinking", "thinking": "plan", "signature": "sig"},
                {"type": "redacted_thinking", "data": "opaque"},
                {
                    "type": "server_tool_use",
                    "id": "srv_ws",
                    "name": "web_search",
                    "input": {"query": "iceland"},
                    **caller,
                },
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "srv_ws",
                    "content": [
                        {
                            "type": "web_search_result",
                            "encrypted_content": "enc",
                            "title": "Iceland",
                            "url": "https://example.com/iceland",
                        }
                    ],
                    **caller,
                },
                {
                    "type": "server_tool_use",
                    "id": "srv_wf",
                    "name": "web_fetch",
                    "input": {"url": "https://example.com/iceland"},
                    **caller,
                },
                {
                    "type": "web_fetch_tool_result",
                    "tool_use_id": "srv_wf",
                    "content": {
                        "type": "web_fetch_tool_result_error",
                        "error_code": "unavailable",
                    },
                    **caller,
                },
                {
                    "type": "server_tool_use",
                    "id": "srv_ce",
                    "name": "code_execution",
                    "input": {"code": "print(1)"},
                    **caller,
                },
                {
                    "type": "code_execution_tool_result",
                    "tool_use_id": "srv_ce",
                    "content": {
                        "type": "code_execution_result",
                        "stdout": "1\n",
                        "stderr": "",
                        "return_code": 0,
                        "content": [],
                    },
                },
                {
                    "type": "server_tool_use",
                    "id": "srv_bash",
                    "name": "bash_code_execution",
                    "input": {"command": "echo 1"},
                    **caller,
                },
                {
                    "type": "bash_code_execution_tool_result",
                    "tool_use_id": "srv_bash",
                    "content": {
                        "type": "bash_code_execution_result",
                        "stdout": "1\n",
                        "stderr": "",
                        "return_code": 0,
                        "content": [],
                    },
                },
                {
                    "type": "server_tool_use",
                    "id": "srv_edit",
                    "name": "text_editor_code_execution",
                    "input": {"command": "view", "path": "a.py"},
                    **caller,
                },
                {
                    "type": "text_editor_code_execution_tool_result",
                    "tool_use_id": "srv_edit",
                    "content": {
                        "type": "text_editor_code_execution_tool_result_error",
                        "error_code": "unavailable",
                    },
                },
                {"type": "text", "text": "Done."},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "lookup",
                    "input": {"q": "x"},
                },
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )

    output, _ = await model_output_from_message(
        None, "claude-opus-4-8", wire_message, []
    )
    blocks = await assistant_message_blocks(output.choices[0].message, beta=beta)

    expected_types = (
        [
            BetaThinkingBlock,
            BetaRedactedThinkingBlock,
            BetaServerToolUseBlock,
            BetaWebSearchToolResultBlock,
            BetaServerToolUseBlock,
            BetaWebFetchToolResultBlock,
            BetaServerToolUseBlock,
            BetaCodeExecutionToolResultBlock,
            BetaServerToolUseBlock,
            BetaBashCodeExecutionToolResultBlock,
            BetaServerToolUseBlock,
            BetaTextEditorCodeExecutionToolResultBlock,
            BetaTextBlock,
            BetaToolUseBlock,
        ]
        if beta
        else [
            ThinkingBlock,
            RedactedThinkingBlock,
            ServerToolUseBlock,
            WebSearchToolResultBlock,
            ServerToolUseBlock,
            WebFetchToolResultBlock,
            ServerToolUseBlock,
            CodeExecutionToolResultBlock,
            ServerToolUseBlock,
            BashCodeExecutionToolResultBlock,
            ServerToolUseBlock,
            TextEditorCodeExecutionToolResultBlock,
            TextBlock,
            ToolUseBlock,
        ]
    )
    assert [type(b) for b in blocks] == expected_types

    rebuilt = msg_cls.model_construct(
        id="msg_rebuilt",
        type="message",
        role="assistant",
        model="claude-opus-4-8",
        content=blocks,
        stop_reason="tool_use",
        stop_sequence=None,
        usage={"input_tokens": 1, "output_tokens": 1},
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        rebuilt.model_dump()
    assert [str(w.message) for w in caught] == []


@pytest.mark.parametrize("beta", [False, True])
async def test_assistant_message_blocks_handles_advisor_on_both_paths(
    beta: bool,
) -> None:
    """Beta-only `advisor` server_tool_use still validates when `beta=False`."""
    from anthropic.types.beta import BetaAdvisorToolResultBlock, BetaServerToolUseBlock

    from inspect_ai.model._providers.anthropic import (
        assistant_message_blocks,
        content_and_tool_calls_from_assistant_content_blocks,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    raw_blocks: list[Any] = [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_adv",
            "name": "advisor",
            "input": {},
            "caller": {"type": "direct"},
        },
        {
            "type": "advisor_tool_result",
            "tool_use_id": "srvtoolu_adv",
            "content": {
                "type": "advisor_redacted_result",
                "encrypted_content": "enc",
            },
        },
    ]
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        raw_blocks, []
    )
    blocks = await assistant_message_blocks(
        ChatMessageAssistant(content=content, tool_calls=tool_calls), beta=beta
    )
    assert [type(b) for b in blocks] == [
        BetaServerToolUseBlock,
        BetaAdvisorToolResultBlock,
    ]


async def test_assistant_message_blocks_warns_on_unexpected_block_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unsupported assistant block params warn cleanly and keep remaining blocks."""
    from anthropic.types import TextBlock

    from inspect_ai._util.content import ContentImage
    from inspect_ai.model._providers.anthropic import (
        assistant_message_blocks,
        init_sample_anthropic_assistant_internal,
    )

    init_sample_anthropic_assistant_internal()
    assistant = ChatMessageAssistant(
        content=[
            ContentText(text="kept"),
            ContentImage(image="data:image/png;base64,AAAA"),
        ]
    )

    blocks = await assistant_message_blocks(assistant, beta=False)

    assert blocks == [TextBlock(type="text", text="kept")]
    assert "Unexpected assistant message block type: image" in caplog.text


def test_anthropic_assistant_block_table_matches_sdk_unions() -> None:
    """Every supported SDK assistant block type maps to its non-beta and beta classes."""
    from typing import get_args

    from anthropic.types import ContentBlock, ServerToolUseBlock
    from anthropic.types.beta import BetaContentBlock, BetaServerToolUseBlock

    from inspect_ai.model._providers.anthropic import _ASSISTANT_BLOCK_CLASSES

    def by_type(union: Any) -> dict[str, type[Any]]:
        mapping: dict[str, type[Any]] = {}
        for cls in get_args(get_args(union)[0]):
            for block_type in get_args(cls.model_fields["type"].annotation):
                mapping[block_type] = cls
        return mapping

    non_beta_by_type = by_type(ContentBlock)
    beta_by_type = by_type(BetaContentBlock)

    assert set(_ASSISTANT_BLOCK_CLASSES).isdisjoint(_UNSUPPORTED_ASSISTANT_BLOCK_TYPES)
    assert set(_ASSISTANT_BLOCK_CLASSES) | _UNSUPPORTED_ASSISTANT_BLOCK_TYPES == set(
        _sdk_assistant_block_types()
    )

    for block_type, classes in _ASSISTANT_BLOCK_CLASSES.items():
        assert classes.beta is beta_by_type[block_type]
        expected_non_beta = non_beta_by_type.get(block_type, beta_by_type[block_type])
        assert classes.non_beta is expected_non_beta

    # `_assistant_block_from_param` routes beta-only server tool names to
    # BetaServerToolUseBlock; fail here if an SDK bump adds another one.
    beta_only_server_tools = set(
        get_args(BetaServerToolUseBlock.model_fields["name"].annotation)
    ) - set(get_args(ServerToolUseBlock.model_fields["name"].annotation))
    assert beta_only_server_tools == {"advisor"}
