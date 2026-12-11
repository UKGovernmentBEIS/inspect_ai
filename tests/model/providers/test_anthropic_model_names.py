"""Which release the Anthropic provider reads each model name as.

Covers all known model name formats (API IDs, aliases, Bedrock IDs, Vertex IDs)
across all Claude model generations.
"""

import pytest

from inspect_ai.model._providers._claude import (
    named_claude_capabilities,
    parse_claude_model,
)
from inspect_ai.model._providers.anthropic import AnthropicAPI


def _check_release(model_name: str, major: int, minor: int | None = None) -> None:
    """`model_name` reads as the listed release `major`.`minor` (any minor if None)."""
    model = parse_claude_model(model_name)
    assert model is not None and model.major == major
    if minor is not None:
        assert model.minor == minor
    caps = named_claude_capabilities(model_name)
    assert not caps.unknown_release
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert api.claude_capabilities() is caps


def _check_unknown_release(model_name: str) -> None:
    """The table lists no release for `model_name`, so the provider assumes a row."""
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    assert api.claude_capabilities().unknown_release


# ── Claude 3 (Haiku) ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID
        "claude-3-haiku-20240307",
        # Bedrock
        "anthropic.claude-3-haiku-20240307-v1:0",
        # Vertex
        "claude-3-haiku@20240307",
    ],
)
def test_claude_3_haiku(model_name: str) -> None:
    _check_release(model_name, 3, 0)


# ── Claude 3.5 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # Sonnet API ID
        "claude-3-5-sonnet-20241022",
        # Haiku API ID
        "claude-3-5-haiku-20241022",
    ],
)
def test_claude_3_5(model_name: str) -> None:
    _check_release(model_name, 3, 5)


# ── Claude 3.7 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-3-7-sonnet-20250219",
    ],
)
def test_claude_3_7(model_name: str) -> None:
    _check_release(model_name, 3, 7)


# ── Claude 4.0 Sonnet ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID (dated, no minor version)
        "claude-sonnet-4-20250514",
        # Alias
        "claude-sonnet-4-0",
        # Bedrock
        "anthropic.claude-sonnet-4-20250514-v1:0",
        # Vertex
        "claude-sonnet-4@20250514",
        # Model database base name (e.g. a registered ModelInfo.family)
        "claude-sonnet-4",
    ],
)
def test_claude_4_0_sonnet(model_name: str) -> None:
    _check_release(model_name, 4, 0)


# ── Claude 4.0 Opus ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID (dated, no minor version)
        "claude-opus-4-20250514",
        # Alias
        "claude-opus-4-0",
        # Bedrock
        "anthropic.claude-opus-4-20250514-v1:0",
        # Vertex
        "claude-opus-4@20250514",
        # Model database base name (e.g. a registered ModelInfo.family)
        "claude-opus-4",
    ],
)
def test_claude_4_0_opus(model_name: str) -> None:
    _check_release(model_name, 4, 0)


# ── Claude 4.1 Opus ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID
        "claude-opus-4-1-20250805",
        # Alias
        "claude-opus-4-1",
        # Bedrock
        "anthropic.claude-opus-4-1-20250805-v1:0",
        # Vertex
        "claude-opus-4-1@20250805",
    ],
)
def test_claude_4_1_opus(model_name: str) -> None:
    _check_release(model_name, 4, 1)


# ── Claude 4.5 Sonnet ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID
        "claude-sonnet-4-5-20250929",
        # Alias
        "claude-sonnet-4-5",
        # Bedrock
        "anthropic.claude-sonnet-4-5-20250929-v1:0",
        # Vertex
        "claude-sonnet-4-5@20250929",
    ],
)
def test_claude_4_5_sonnet(model_name: str) -> None:
    _check_release(model_name, 4, 5)


# ── Claude 4.5 Opus ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID
        "claude-opus-4-5-20251101",
        # Alias
        "claude-opus-4-5",
        # Bedrock
        "anthropic.claude-opus-4-5-20251101-v1:0",
        # Vertex
        "claude-opus-4-5@20251101",
    ],
)
def test_claude_4_5_opus(model_name: str) -> None:
    _check_release(model_name, 4, 5)


# ── Claude 4.5 Haiku ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID
        "claude-haiku-4-5-20251001",
        # Alias
        "claude-haiku-4-5",
        # Bedrock
        "anthropic.claude-haiku-4-5-20251001-v1:0",
        # Vertex
        "claude-haiku-4-5@20251001",
    ],
)
def test_claude_4_5_haiku(model_name: str) -> None:
    _check_release(model_name, 4, 5)


# ── Claude 4.6 Sonnet ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID (same as alias for latest)
        "claude-sonnet-4-6",
        # Bedrock
        "anthropic.claude-sonnet-4-6",
    ],
)
def test_claude_4_6_sonnet(model_name: str) -> None:
    _check_release(model_name, 4, 6)


# ── Claude 4.6 Opus ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID (same as alias for latest)
        "claude-opus-4-6",
        # Bedrock
        "anthropic.claude-opus-4-6-v1",
    ],
)
def test_claude_4_6_opus(model_name: str) -> None:
    _check_release(model_name, 4, 6)


# ── Future models (no listed release) ─────────────────────────────────────────


# ── Claude 5 (any claude-*-5) ─────────────────────────────────────────────────
# Detection matches any claude-<name>-5, so it covers the GA/limited Fable and
# Mythos names AND forward-compat variants: point releases (claude-fable-5-1),
# tier-named (claude-opus-5-0), and new codenames (claude-saga-5). All are
# treated as known Claude 5 releases, not as unlisted ones.


@pytest.mark.parametrize(
    "model_name",
    [
        # GA + limited-release names
        "claude-opus-5",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
        "claude-fable-5",
        "claude-mythos-5",
        # Bedrock
        "anthropic.claude-opus-5",
        "anthropic.claude-opus-5-5",
        "anthropic.claude-sonnet-5-5",
        "anthropic.claude-haiku-5-5",
        "anthropic.claude-fable-5",
        "anthropic.claude-fable-5-1",
        "anthropic.claude-fable-5-2",
        "anthropic.claude-mythos-5-2",
        # Point releases (hyphen + dot forms)
        "claude-fable-5-1",
        "claude-mythos-5-1",
        "claude-fable-5-2",
        "claude-mythos-5-2",
        # The base release, with its minor or a date
        "claude-opus-5-0",
        "claude-sonnet-5-20260101",
    ],
)
def test_claude_5(model_name: str) -> None:
    _check_release(model_name, 5)


@pytest.mark.parametrize(
    "model_name",
    [
        # A later point release, a new codename, a version before the line's first
        "claude-opus-5-6",
        "claude-saga-5",
        "claude-haiku-5",
    ],
)
def test_unlisted_claude_5(model_name: str) -> None:
    model = parse_claude_model(model_name)
    assert model is not None and model.major == 5
    _check_unknown_release(model_name)


# ── Future major versions (newer than Claude 5) ──────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # Genuinely future major version: no listed release
        "claude-opus-6-0",
        "claude-sonnet-6-20270101",
    ],
)
def test_future_major_version(model_name: str) -> None:
    _check_unknown_release(model_name)


@pytest.mark.parametrize(
    "model_name",
    [
        # Future 4.x minor version (non-opus)
        "claude-sonnet-4-9-20260301",
        "claude-haiku-4-9",
    ],
)
def test_future_4_minor_version(model_name: str) -> None:
    model = parse_claude_model(model_name)
    assert model is not None and model.major == 4
    _check_unknown_release(model_name)


@pytest.mark.parametrize(
    "model_name",
    [
        # Future 4.x minor version (opus)
        "claude-opus-4-9",
    ],
)
def test_future_4_minor_version_opus(model_name: str) -> None:
    model = parse_claude_model(model_name)
    assert model is not None and model.major == 4
    _check_unknown_release(model_name)


# ── Claude 4.7 Opus ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID
        "claude-opus-4-7-20260415",
        # Alias
        "claude-opus-4-7",
        # Bedrock
        "anthropic.claude-opus-4-7",
    ],
)
def test_claude_4_7_opus(model_name: str) -> None:
    _check_release(model_name, 4, 7)


# ── Claude 4.8 Opus ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model_name",
    [
        # API ID (dateless, matches 4.6/4.7 convention)
        "claude-opus-4-8",
        # Dated form (if Anthropic introduces one in future)
        "claude-opus-4-8-20260528",
        # Bedrock
        "anthropic.claude-opus-4-8",
        # Vertex
        "claude-opus-4-8@20260528",
    ],
)
def test_claude_4_8_opus(model_name: str) -> None:
    _check_release(model_name, 4, 8)


# ── Claude 4.7 hypothetical non-opus variants ────────────────────────────────
# Sonnet/Haiku 4.7 haven't shipped. The parser reads them as 4.7 (not
# "latest"), and no release is listed for them.


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-sonnet-4-7-20260101",
        "claude-haiku-4-7",
    ],
)
def test_claude_4_7_non_opus(model_name: str) -> None:
    model = parse_claude_model(model_name)
    assert model is not None and (model.major, model.minor) == (4, 7)
    _check_unknown_release(model_name)


@pytest.mark.parametrize(
    "model_name",
    [
        # Unexpected or unrecognized model names
        "claude-foobar",
        "some-other-model",
    ],
)
def test_unknown_model(model_name: str) -> None:
    _check_unknown_release(model_name)
