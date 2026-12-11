"""Claude model facts and the thinking decision, as tables."""

from dataclasses import replace
from pathlib import Path

import pytest

from inspect_ai._util.error import PrerequisiteError
from inspect_ai.model import GenerateConfig as Config
from inspect_ai.model._model_data.model_data import load_organizations_from_yaml
from inspect_ai.model._providers._claude import (
    NOT_CLAUDE,
    UNRECOGNIZED_CLAUDE,
    Adaptive,
    AdaptiveOnly,
    Budget,
    ClaudeCapabilities,
    ClaudeModel,
    NoThinking,
    Off,
    OptInThinking,
    Thinking,
    ThinkingBinding,
    ThinkingSupport,
    Unset,
    default_max_tokens,
    lacks_text_editor,
    named_claude_capabilities,
    parse_claude_model,
    predates_prompt_cache,
    resolve_thinking,
    takes_mid_conversation_system,
)
from inspect_ai.model._providers.anthropic import AnthropicAPI
from inspect_ai.model._providers.bedrock import BedrockAPI


@pytest.mark.parametrize(
    "name,expected",
    [
        # Claude 3 names put the version first
        ("claude-3-haiku-20240307", ClaudeModel(None, 3, 0)),
        ("claude-3-5-sonnet-latest", ClaudeModel(None, 3, 5)),
        ("anthropic.claude-3-7-sonnet-20250219-v1:0", ClaudeModel(None, 3, 7)),
        # base releases: bare, dated (API, Bedrock, Vertex) and -0
        ("claude-sonnet-4", ClaudeModel("sonnet", 4, 0)),
        ("claude-opus-4-20250514", ClaudeModel("opus", 4, 0)),
        ("us.anthropic.claude-opus-4-20250514-v1:0", ClaudeModel("opus", 4, 0)),
        ("claude-opus-4@20250514", ClaudeModel("opus", 4, 0)),
        ("claude-sonnet-4-0", ClaudeModel("sonnet", 4, 0)),
        ("claude-fable-5", ClaudeModel("fable", 5, 0)),
        ("claude-sonnet-5-20260101", ClaudeModel("sonnet", 5, 0)),
        # minor versions
        ("claude-opus-4-1-20250805", ClaudeModel("opus", 4, 1)),
        ("claude-haiku-4-5@20251001", ClaudeModel("haiku", 4, 5)),
        ("anthropic.claude-opus-4-6-v1", ClaudeModel("opus", 4, 6)),
        ("claude-opus-4-9", ClaudeModel("opus", 4, 9)),
        ("global.anthropic.claude-opus-5-5-20260922-v1:0", ClaudeModel("opus", 5, 5)),
        ("claude-fable-5.2", ClaudeModel("fable", 5, 2)),
        ("claude-opus-6-0", ClaudeModel("opus", 6, 0)),
        # `-latest` on a Claude 4 name is the newest 4.x, which no row lists
        ("claude-opus-4-latest", ClaudeModel("opus", 4, None)),
        ("claude-sonnet-4@latest", ClaudeModel("sonnet", 4, None)),
        # a label run on to the major states no minor either
        ("claude-opus-4x", ClaudeModel("opus", 4, None)),
        ("claude-sonnet-4prod", ClaudeModel("sonnet", 4, None)),
        # any other label after the version leaves the release it names
        ("claude-sonnet-4-prod", ClaudeModel("sonnet", 4, 0)),
        ("claude-opus-4-thinking", ClaudeModel("opus", 4, 0)),
        ("anthropic.claude-sonnet-4-v1:0", ClaudeModel("sonnet", 4, 0)),
        ("claude-sonnet-4-2411", ClaudeModel("sonnet", 4, 0)),
        ("claude-sonnet-4-latestbuild", ClaudeModel("sonnet", 4, 0)),
        ("claude-fable-5-1m", ClaudeModel("fable", 5, 0)),
        # a minor can have two digits
        ("claude-opus-4-10", ClaudeModel("opus", 4, 10)),
        ("claude-sonnet-4-12-20270101", ClaudeModel("sonnet", 4, 12)),
        # dotted versions, as gateways such as OpenRouter write them
        ("claude-sonnet-4.5", ClaudeModel("sonnet", 4, 5)),
        ("claude-opus-4.1", ClaudeModel("opus", 4, 1)),
        ("anthropic/claude-opus-4.8", ClaudeModel("opus", 4, 8)),
        ("claude-3.5-sonnet", ClaudeModel(None, 3, 5)),
        ("anthropic/claude-3.7-sonnet", ClaudeModel(None, 3, 7)),
        # Claude 4 names that put the version first
        ("claude-4-sonnet", ClaudeModel("sonnet", 4, 0)),
        ("claude-4-opus-20250514", ClaudeModel("opus", 4, 0)),
        ("claude-4.5-sonnet", ClaudeModel("sonnet", 4, 5)),
        ("claude-4-5-haiku", ClaudeModel("haiku", 4, 5)),
        # ... where the version is complete, so a suffix is not a minor
        ("claude-4-sonnet-thinking", ClaudeModel("sonnet", 4, 0)),
        ("claude-4-sonnet-6", ClaudeModel("sonnet", 4, 0)),
        # ... and only a Claude 4 line is moved
        ("claude-4-claude-sonnet-4-5", ClaudeModel("sonnet", 4, 5)),
        ("claude-4-prod", None),
        # a deployment label run on to the minor
        ("claude-sonnet-4-5prod", ClaudeModel("sonnet", 4, 5)),
        # any capitalization, as in an Azure deployment name
        ("Claude-4-0-Sonnet-2411", ClaudeModel("sonnet", 4, 0)),
        ("Claude-Opus-4-8", ClaudeModel("opus", 4, 8)),
        # a Claude 3 alias with no line after the version
        ("claude-3-7-20250219", ClaudeModel(None, 3, 7)),
        ("claude-3", ClaudeModel(None, 3, 0)),
        ("claude-3.0", ClaudeModel(None, 3, 0)),
        ("claude-3-5", ClaudeModel(None, 3, 5)),
        ("claude-3.7", ClaudeModel(None, 3, 7)),
        ("claude-3-0-sonnet", ClaudeModel(None, 3, 0)),
        # ... read only when the name has no other token
        ("claude-opus-4-8-migrated-from-claude-3", ClaudeModel("opus", 4, 8)),
        ("claude-saga-5-migrated-from-claude-3-5", ClaudeModel("saga", 5, 0)),
        ("claude-fable-5-2-claude-3-5pool", ClaudeModel("fable", 5, 2)),
        # the last Claude token is the model
        ("claude-code-1/claude-opus-5", ClaudeModel("opus", 5, 0)),
        ("claude-3-migration-claude-fable-5-2", ClaudeModel("fable", 5, 2)),
        ("claude-opus-5-pool/claude-3-5-sonnet", ClaudeModel(None, 3, 5)),
        ("claude-3-claude-3-5-sonnet", ClaudeModel(None, 3, 5)),
        # ... with a known line
        ("claude-fable-5-2-claude-code-1", ClaudeModel("fable", 5, 2)),
        ("claude-fable-5-2-claude-code-5", ClaudeModel("fable", 5, 2)),
        ("claude-code-1-claude-code-2", ClaudeModel("code", 2, 0)),
        ("claude-opus-4-5-pool-claude-opus-4.8", ClaudeModel("opus", 4, 8)),
        # a version-first token with no known line doesn't hide a release
        ("claude-opus-5-5-claude-4-pool", ClaudeModel("opus", 5, 5)),
        # not a release name
        ("claude-mythos-preview", None),
        ("claude-3-6-sonnet", None),
        ("some-other-model", None),
    ],
)
def test_parse_claude_model(name: str, expected: ClaudeModel | None) -> None:
    assert parse_claude_model(name) == expected


_OFF = AdaptiveOnly(Off("disabled"))
_OFF_TO_HIGH = AdaptiveOnly(Off("disabled", "high"))
_ALWAYS = AdaptiveOnly(off=None)


@pytest.mark.parametrize(
    "name,thinking,top_effort,max_output_tokens",
    [
        ("claude-3-haiku-20240307", NoThinking(), "high", 64_000),
        ("claude-3-5-sonnet-20241022", NoThinking(), "high", 64_000),
        ("claude-3-7-sonnet-20250219", OptInThinking(), "high", 128_000),
        ("claude-sonnet-4-20250514", OptInThinking(), "high", 64_000),
        ("claude-opus-4-20250514", OptInThinking(), "high", 32_000),
        ("claude-opus-4-1", OptInThinking(), "high", 32_000),
        ("claude-opus-4-5", OptInThinking(), "high", 64_000),
        ("claude-haiku-4-5", OptInThinking(), "high", 64_000),
        ("claude-sonnet-4-6", OptInThinking(adaptive=True), "max", 128_000),
        ("claude-opus-4-6", OptInThinking(adaptive=True), "max", 128_000),
        ("claude-opus-4-7", _OFF, "xhigh+max", 128_000),
        ("claude-opus-4-8", _OFF, "xhigh+max", 128_000),
        # dotted and version-first names are the same releases
        ("claude-3.5-sonnet", NoThinking(), "high", 64_000),
        ("claude-3.7-sonnet", OptInThinking(), "high", 128_000),
        ("claude-sonnet-4.5", OptInThinking(), "high", 64_000),
        ("claude-4-opus", OptInThinking(), "high", 32_000),
        ("claude-4.5-sonnet", OptInThinking(), "high", 64_000),
        ("claude-sonnet-4.6", OptInThinking(adaptive=True), "max", 128_000),
        # a 4.x minor or alias not listed is taken for the newest listed 4.x
        # of its line: Opus 4.8, Sonnet 4.6, Haiku 4.5
        ("claude-opus-4-10", _OFF, "xhigh+max", 128_000),
        ("claude-opus-4-latest", _OFF, "xhigh+max", 128_000),
        ("claude-sonnet-4-9", OptInThinking(adaptive=True), "max", 128_000),
        ("claude-sonnet-4@latest", OptInThinking(adaptive=True), "max", 128_000),
        ("claude-haiku-4-latest", OptInThinking(), "high", 64_000),
        ("claude-sonnet-5", _OFF, "xhigh+max", 128_000),
        (
            "claude-sonnet-5-5",
            AdaptiveOnly(Off("between_tools", "high")),
            "xhigh+max",
            128_000,
        ),
        ("claude-opus-5", _OFF_TO_HIGH, "xhigh+max", 128_000),
        ("claude-opus-5-5", _ALWAYS, "xhigh+max", 128_000),
        ("claude-opus-5-6", _ALWAYS, "xhigh+max", 128_000),
        ("claude-haiku-5-5", _OFF_TO_HIGH, "xhigh+max", 128_000),
        ("claude-fable-5", _ALWAYS, "xhigh+max", 128_000),
        ("claude-mythos-5-2", _ALWAYS, "xhigh+max", 128_000),
        # an unknown Claude 5 codename follows Fable, not the tier-named models
        ("claude-saga-5", _ALWAYS, "xhigh+max", 128_000),
    ],
)
def test_claude_capabilities(
    name: str, thinking: ThinkingSupport, top_effort: str, max_output_tokens: int
) -> None:
    caps = named_claude_capabilities(name)
    assert caps.thinking == thinking
    assert (
        caps.top_efforts
        == {
            "high": set(),
            "max": {"max"},
            "xhigh+max": {"xhigh", "max"},
        }[top_effort]
    )
    assert caps.max_output_tokens == max_output_tokens


@pytest.mark.parametrize(
    "name,fallbacks",
    [
        ("claude-3-7-sonnet-20250219", False),
        ("claude-opus-4-5", False),
        ("claude-opus-4-8", False),
        ("claude-sonnet-4-9", False),
        ("claude-sonnet-5", False),
        ("claude-sonnet-5-5", True),
        ("claude-opus-5", True),
        ("claude-opus-5-5", True),
        ("claude-haiku-5", True),
        ("claude-haiku-5-5", False),
        ("claude-haiku-5-6", False),
        ("claude-fable-5-2", True),
        ("claude-saga-5", True),
    ],
)
def test_claude_capabilities_fallbacks(name: str, fallbacks: bool) -> None:
    caps = named_claude_capabilities(name)
    assert (caps.fallback is not None) is fallbacks


@pytest.mark.parametrize(
    "name,web_search,code_execution,memory",
    [
        ("claude-3-haiku-20240307", False, False, False),
        ("claude-3-5-haiku-20241022", False, False, False),
        ("claude-3-7-sonnet-20250219", True, True, False),
        ("claude-sonnet-4-20250514", True, True, True),
        ("claude-haiku-4-5", True, True, True),
        ("claude-opus-4-8", True, True, True),
        ("claude-sonnet-5-5", True, True, True),
        ("claude-saga-5", True, True, True),
        # a hosting prefix, a label or no line names the same release
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", True, True, True),
        ("anthropic.claude-sonnet-4-v1:0", True, True, True),
        ("claude-3-7", True, True, False),
        # a name that is no known release is offered web search only
        ("claude-opus-6", True, False, False),
        ("claude-metis", True, False, False),
        ("gpt-4o", True, False, False),
    ],
)
def test_server_tools(
    name: str, web_search: bool, code_execution: bool, memory: bool
) -> None:
    caps = named_claude_capabilities(name)
    assert (caps.web_search, caps.code_execution, caps.memory) == (
        web_search,
        code_execution,
        memory,
    )


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude-opus-4-1", False),
        ("claude-sonnet-4-5", False),
        ("claude-haiku-4-5", False),
        ("claude-sonnet-4-6", True),
        ("claude-opus-4-8", True),
        ("claude-sonnet-5-5", True),
        ("claude-saga-5", True),
        ("claude-opus-6", False),
    ],
)
def test_memory_on_bedrock(name: str, expected: bool) -> None:
    assert named_claude_capabilities(name).memory_on_bedrock is expected


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude-opus-4-8", True),
        ("claude-sonnet-5", True),
        ("claude-opus-5", True),
        ("claude-fable-5", True),
        ("claude-mythos-5", True),
        # Haiku 5.5 takes one, unlike the other 5.5 releases
        ("claude-haiku-5-5", True),
        ("claude-sonnet-5-5", False),
        ("claude-opus-5-5", False),
        ("claude-opus-5-6", False),
        ("claude-fable-5-1", False),
        ("claude-fable-5-2", False),
        ("claude-mythos-5-1", False),
        ("us.anthropic.claude-opus-5-5-20260922-v1:0", False),
        # dotted and capitalized names are the same releases
        ("claude-opus-5.5", False),
        ("Claude-Sonnet-5-5", False),
        # a Claude 5 line or a name this table doesn't list is assumed to take one
        ("claude-saga-5", True),
        ("claude-saga-5-3", True),
        ("claude-metis", True),
        ("claude-opus-6", True),
        ("claude-mythos-preview", True),
    ],
)
def test_forced_tool_choice(name: str, expected: bool) -> None:
    assert named_claude_capabilities(name).forced_tool_choice is expected


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude-3-sonnet-20240229", True),
        ("anthropic.claude-3-sonnet-20240229-v1:0", True),
        ("claude-2.1", True),
        ("claude-instant-1.2", True),
        ("claude-3-5-sonnet-20241022", False),
        ("claude-3-7-sonnet-20250219", False),
        ("claude-3-haiku-20240307", False),
        ("claude-sonnet-4-5", False),
        ("claude-opus-5", False),
    ],
)
def test_predates_prompt_cache(name: str, expected: bool) -> None:
    assert predates_prompt_cache(name) is expected


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude-3-opus-20240229", True),
        ("claude-3-opus@20240229", True),
        ("claude-3-5-haiku-20241022", True),
        # the check never matched a hosting prefix
        ("us.anthropic.claude-3-opus-20240229-v1:0", False),
        ("claude-3-haiku-20240307", False),
        ("claude-3-5-sonnet-20241022", False),
        ("claude-opus-4-8", False),
    ],
)
def test_lacks_text_editor(name: str, expected: bool) -> None:
    assert lacks_text_editor(name) is expected


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude-opus-4-8", True),
        ("claude-sonnet-5", True),
        ("claude-metis", True),
        ("gpt-5", True),
        ("claude-opus-4-7", False),
        ("claude-sonnet-4-5", False),
        # Mythos Preview rejects it, under any name that says so
        ("claude-mythos-preview", False),
        ("anthropic.claude-mythos-preview", False),
        ("mythos-preview", False),
        ("claude-opus-4-8-pool-claude-mythos-preview", False),
        ("claude-mythos-5", True),
    ],
)
def test_takes_mid_conversation_system(name: str, expected: bool) -> None:
    assert takes_mid_conversation_system(name) is expected


@pytest.mark.parametrize(
    "name,sampling_params",
    [
        ("claude-3-5-sonnet-20241022", True),
        ("claude-sonnet-4-5", True),
        ("claude-opus-4-6", True),
        # 4.7 and every later release rejects them
        ("claude-opus-4-7", False),
        ("claude-opus-4-9", False),
        ("claude-sonnet-5", False),
        ("claude-haiku-5-5", False),
        ("claude-fable-5-2", False),
        ("claude-saga-5", False),
        # a name that is no known release is sent what the config asks for
        ("claude-opus-6", True),
        ("gpt-4o", True),
    ],
)
def test_claude_capabilities_sampling_params(name: str, sampling_params: bool) -> None:
    assert named_claude_capabilities(name).sampling_params is sampling_params


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude-opus-6", UNRECOGNIZED_CLAUDE),
        # a Claude 4 name that follows no listed release: a line Claude 4
        # doesn't have, and a version before the line's first
        ("claude-saga-4-6", UNRECOGNIZED_CLAUDE),
        ("claude-haiku-4", UNRECOGNIZED_CLAUDE),
        ("claude-metis", UNRECOGNIZED_CLAUDE),
        ("claude-mythos-preview", UNRECOGNIZED_CLAUDE),
        ("claude-v2", UNRECOGNIZED_CLAUDE),
        ("claude-2.1", NOT_CLAUDE),
        ("claude-30", NOT_CLAUDE),
        ("claude-3-70", NOT_CLAUDE),
        ("gpt-oss", NOT_CLAUDE),
        ("gpt-4o", NOT_CLAUDE),
        # a provider that does not rewrite the name first, as the LiteLLM proxy
        ("Claude-Metis", UNRECOGNIZED_CLAUDE),
    ],
)
def test_names_that_are_no_release_get_a_fallback_row(
    name: str, expected: ClaudeCapabilities
) -> None:
    assert named_claude_capabilities(name) is expected


@pytest.mark.parametrize(
    "name,same_as",
    [
        ("Claude-Sonnet-4.5", "claude-sonnet-4-5"),
        # a label run on to the major could be any 4.x: the newest of the line
        ("claude-opus-4x", "claude-opus-4-latest"),
        ("anthropic.claude-sonnet-4x-v1:0", "claude-sonnet-4-latest"),
        ("Claude-Opus-4x", "claude-opus-4-latest"),
        ("claude-haiku-4x", "claude-haiku-4-latest"),
    ],
)
def test_a_release_name_gets_its_row(name: str, same_as: str) -> None:
    caps = named_claude_capabilities(name)
    assert caps == named_claude_capabilities(same_as)
    assert caps not in (UNRECOGNIZED_CLAUDE, NOT_CLAUDE)


@pytest.mark.parametrize(
    "name,follows",
    [
        ("claude-fable-5-3", "claude-fable-5-2"),
        ("claude-opus-5-6", "claude-opus-5-5"),
        # between two listed releases: the earlier one
        ("claude-opus-5-1", "claude-opus-5"),
        ("claude-opus-4-9", "claude-opus-4-8"),
        ("claude-opus-4-latest", "claude-opus-4-8"),
        # by line, not by version: no Sonnet 4.7 or Haiku 4.6 is listed
        ("claude-sonnet-4-7", "claude-sonnet-4-6"),
        ("claude-sonnet-4-latest", "claude-sonnet-4-6"),
        ("claude-haiku-4-6", "claude-haiku-4-5"),
    ],
)
def test_an_unlisted_name_gets_the_row_of_the_release_it_follows(
    name: str, follows: str
) -> None:
    listed = named_claude_capabilities(follows)
    assert not listed.unknown_release
    assert named_claude_capabilities(name) == replace(listed, unknown_release=True)


@pytest.mark.parametrize(
    "name",
    [
        "claude-saga-5",
        "claude-saga-5-3",
        # the first Haiku 5 listed is 5.5
        "claude-haiku-5",
        "claude-haiku-5-4",
    ],
)
def test_a_claude_5_name_that_follows_no_release_gets_the_claude_5_fallback(
    name: str,
) -> None:
    caps = named_claude_capabilities(name)
    assert caps is named_claude_capabilities("claude-saga-5")
    assert caps.unknown_release and caps.binding == ThinkingBinding()
    assert caps not in (UNRECOGNIZED_CLAUDE, NOT_CLAUDE)


@pytest.mark.parametrize(
    "name,config,expected",
    [
        # no thinking mode: nothing is sent whatever the config asks
        ("claude-3-5-sonnet-20241022", Config(reasoning_effort="high"), Unset()),
        ("claude-3-5-sonnet-20241022", Config(reasoning_tokens=4096), Unset()),
        # budget only: effort becomes a token budget, explicit tokens win
        ("claude-sonnet-4-5", Config(), Unset()),
        ("claude-sonnet-4-5", Config(reasoning_effort="none"), Unset()),
        ("claude-sonnet-4-5", Config(reasoning_effort="minimal"), Budget(2048)),
        ("claude-sonnet-4-5", Config(reasoning_effort="high"), Budget(16000)),
        ("claude-sonnet-4-5", Config(reasoning_tokens=4096), Budget(4096)),
        (
            "claude-sonnet-4-5",
            Config(reasoning_effort="high", reasoning_tokens=4096),
            Budget(4096),
        ),
        # budget or adaptive: effort wins over tokens, xhigh is lowered
        ("claude-opus-4-6", Config(reasoning_effort="minimal"), Adaptive("low")),
        ("claude-opus-4-6", Config(reasoning_effort="xhigh"), Adaptive("high")),
        ("claude-opus-4-6", Config(reasoning_effort="max"), Adaptive("max")),
        ("claude-opus-4-6", Config(reasoning_tokens=4096), Budget(4096)),
        (
            "claude-opus-4-6",
            Config(reasoning_effort="low", reasoning_tokens=4096),
            Adaptive("low"),
        ),
        ("claude-opus-4-6", Config(reasoning_effort="none"), Unset()),
        # adaptive only: `none` turns thinking off where the model allows it
        ("claude-opus-4-8", Config(), Unset()),
        ("claude-opus-4-8", Config(reasoning_effort="xhigh"), Adaptive("xhigh")),
        ("claude-opus-4-8", Config(reasoning_effort="none"), Off("disabled")),
        ("claude-opus-5", Config(reasoning_effort="none"), Off("disabled", "high")),
        (
            "claude-sonnet-5-5",
            Config(reasoning_effort="none"),
            Off("between_tools", "high"),
        ),
        ("claude-opus-5-5", Config(reasoning_effort="none"), Unset()),
        ("claude-fable-5-2", Config(reasoning_effort="none"), Unset()),
        # a budget the model rejects still resolves: providers decide what to do
        ("claude-opus-4-8", Config(reasoning_tokens=4096), Budget(4096)),
    ],
)
def test_resolve_thinking(name: str, config: Config, expected: Thinking) -> None:
    caps = named_claude_capabilities(name)
    assert resolve_thinking(caps, config) == expected


@pytest.mark.parametrize(
    "name,config,expected",
    [
        ("claude-3-5-sonnet-20241022", Config(), 4096),
        ("claude-sonnet-4-5", Config(), 32_000),
        ("claude-sonnet-4-5", Config(reasoning_tokens=10_000), 42_000),
        ("claude-sonnet-4-5", Config(reasoning_effort="high"), 48_000),
        ("claude-opus-4-1", Config(reasoning_effort="high"), 32_000),
        ("claude-opus-4-8", Config(reasoning_effort="low"), 36_096),
        ("claude-opus-4-8", Config(reasoning_effort="none"), 32_000),
        ("claude-opus-4-5", Config(reasoning_tokens=60_000), 64_000),
        ("claude-opus-5-5", Config(reasoning_tokens=120_000), 128_000),
        # a request that runs at `xhigh` or `max` effort gets the output limit
        ("claude-opus-4-8", Config(effort="xhigh"), 128_000),
        ("claude-opus-4-8", Config(reasoning_effort="max", effort="max"), 128_000),
        ("claude-sonnet-4-6", Config(reasoning_effort="max"), 128_000),
        ("claude-opus-4-6", Config(reasoning_effort="max"), 128_000),
        ("claude-opus-4-7", Config(reasoning_effort="xhigh"), 128_000),
        ("claude-sonnet-5", Config(reasoning_effort="max"), 128_000),
        ("claude-haiku-5-5", Config(reasoning_effort="xhigh"), 128_000),
        ("claude-fable-5-2", Config(effort="max"), 128_000),
        ("claude-opus-4-6", Config(reasoning_tokens=10_000, effort="max"), 128_000),
        # thinking turned off, where the model accepts any effort with it
        ("claude-opus-4-8", Config(reasoning_effort="none", effort="max"), 128_000),
        # below `xhigh` nothing changes
        ("claude-opus-4-8", Config(reasoning_effort="high"), 48_000),
        ("claude-fable-5-2", Config(reasoning_effort="high"), 48_000),
        # 4.6 has no `xhigh`, so it thinks at `high`
        ("claude-sonnet-4-6", Config(reasoning_effort="xhigh"), 48_000),
        # an `effort` the model lowers to `high` keeps the 64k floor: 4.6 has no
        # `xhigh`, and Opus 5 takes no more than `high` with thinking off
        ("claude-opus-4-6", Config(effort="xhigh"), 64_000),
        ("claude-opus-5", Config(reasoning_effort="none", effort="max"), 64_000),
        ("claude-sonnet-5-5", Config(reasoning_effort="none", effort="xhigh"), 64_000),
        # adaptive thinking runs at its own effort, whatever `effort` says
        ("claude-opus-4-8", Config(reasoning_effort="low", effort="max"), 64_000),
        # releases with no `xhigh` or `max` are unchanged
        ("claude-sonnet-4-5", Config(reasoning_effort="max"), 64_000),
        ("claude-opus-4-5", Config(effort="max"), 64_000),
        ("claude-opus-4-1", Config(reasoning_effort="max"), 32_000),
        ("claude-3-7-sonnet-20250219", Config(reasoning_effort="max"), 64_000),
        ("claude-3-5-sonnet-20241022", Config(reasoning_effort="max"), 4096),
    ],
)
def test_default_max_tokens(name: str, config: Config, expected: int) -> None:
    caps = named_claude_capabilities(name)
    assert default_max_tokens(caps, config) == expected


def test_default_max_tokens_at_top_effort_is_the_release_limit() -> None:
    caps = named_claude_capabilities("claude-opus-4-8")
    smaller = replace(caps, max_output_tokens=100_000)
    assert default_max_tokens(smaller, Config(reasoning_effort="max")) == 100_000


def _database_names() -> list[tuple[str, bool]]:
    """Every Claude id and alias in the model database, with its `reasoning` flag."""
    data = Path(__file__).parents[3] / "src/inspect_ai/model/_model_data/anthropic.yml"
    models = load_organizations_from_yaml(data)["anthropic"].models
    return [
        (name, bool(model.reasoning))
        for key, model in models.items()
        for name in [key]
        + [
            name
            for version, definition in (model.versions or {}).items()
            for name in [version, *(definition.aliases or [])]
        ]
    ]


@pytest.mark.parametrize("name,reasoning", _database_names())
def test_capabilities_agree_with_model_database(name: str, reasoning: bool) -> None:
    caps = named_claude_capabilities(name)
    if reasoning:
        assert not isinstance(caps.thinking, NoThinking)
    # the table lists every Claude 3, 4 and 5 release the database registers
    if parse_claude_model(name) is not None:
        assert not caps.unknown_release


def _bedrock(model_name: str) -> BedrockAPI:
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = model_name
    return api


@pytest.mark.parametrize(
    "name,config,native,bedrock",
    [
        # `none` does not turn thinking off on Bedrock
        (
            "claude-opus-4-8",
            Config(reasoning_effort="none"),
            Off("disabled"),
            Unset(),
        ),
        # a rejected budget: the native provider raises, Bedrock thinks adaptively
        ("claude-opus-4-8", Config(reasoning_tokens=4096), None, Adaptive("high")),
        (
            "claude-opus-4-8",
            Config(reasoning_tokens=4096, effort="max"),
            None,
            Adaptive("max"),
        ),
    ],
)
def test_bedrock_thinking_differs_from_native(
    name: str,
    config: Config,
    native: Thinking | None,
    bedrock: Thinking,
) -> None:
    api = AnthropicAPI(model_name=name, api_key="test-key")
    if native is None:
        with pytest.raises(PrerequisiteError, match="reasoning_tokens"):
            api.completion_config(config.merge(Config(max_tokens=1)))
    else:
        assert api.thinking(config) == native

    bedrock_api = _bedrock(f"anthropic.{name}")
    caps = bedrock_api.claude_capabilities()
    assert caps is not None
    assert bedrock_api.claude_thinking(caps, config) == bedrock


@pytest.mark.parametrize("effort", ["hgh", ""])
def test_unvalidated_effort_is_sent_unchanged(effort: str) -> None:
    """An `effort` that bypassed validation reaches the API, which rejects it.

    Only `xhigh` and `max` are lowered to `high`.
    """
    config = Config(max_tokens=1, reasoning_tokens=4096).model_copy(
        update={"effort": effort}
    )

    api = AnthropicAPI(model_name="claude-opus-4-6", api_key="test-key")
    params, _extra_body, _headers, _betas = api.completion_config(config)
    assert params["output_config"] == {"effort": effort}

    # on a model that rejects the budget, Bedrock thinks adaptively at the effort
    fields = _bedrock("anthropic.claude-opus-4-8").reasoning_config(config)
    assert fields["output_config"] == {"effort": effort}
