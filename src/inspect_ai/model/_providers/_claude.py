"""Claude model facts and the thinking decision they imply.

Shared by the providers that reach Claude, so that what a release supports is
stated once. Everything here is a pure function of the model name and the
`GenerateConfig`: no provider state, no request mutation.
"""

import re
from dataclasses import dataclass, replace
from typing import Literal, NamedTuple, TypeAlias, assert_never

from .._generate_config import GenerateConfig
from .._reasoning import effort_to_reasoning_tokens
from ._anthropic_max_tokens import (
    ANTHROPIC_EFFORT_MAX_TOKENS,
    ANTHROPIC_HIGH_EFFORT_MAX_TOKENS,
    ANTHROPIC_MAX_TOKENS,
)

Effort: TypeAlias = Literal["low", "medium", "high", "xhigh", "max"]
ReasoningEffort: TypeAlias = Literal["none", "minimal"] | Effort


# --- the release a model name refers to ------------------------------------


class ClaudeModel(NamedTuple):
    """The Claude release a model name refers to."""

    line: str | None
    """`opus`, `sonnet`, `haiku`, `fable`, `mythos` or another codename. None for Claude 3 names, which put the version first."""

    major: int

    minor: int | None
    """None for a Claude 4 name that could be any 4.x: the newest 4.x of that line.

    `claude-opus-4-latest` is one. So is a name with a label run on to the
    major (`claude-opus-4x`).
    """


# a dot between the digits of a version: claude-sonnet-4.5, claude-3.5-sonnet
_DOTTED_VERSION = re.compile(r"(?<=[0-9])\.(?=[0-9])")
# a Claude 4 version before the line: claude-4-sonnet, claude-4-5-sonnet
_VERSION_FIRST_4 = re.compile(r"claude-4(?:-([0-9]))?-(opus|sonnet|haiku)")
# claude-3-haiku, claude-3-5-sonnet, claude-3-7-sonnet
_CLAUDE_3 = re.compile(r"claude-3-(?:([057])-|(?=[a-zA-Z]))")
# a Claude 3 name with no line: claude-3, claude-3-5, claude-3-0
_CLAUDE_3_NO_LINE = re.compile(r"claude-3(?:-([057]))?(?![-.\w])")
_CLAUDE_LINES = frozenset({"opus", "sonnet", "haiku", "fable", "mythos"})
# claude-<line>-<major>, anywhere in the name (hosting prefixes, deployment names)
_CLAUDE_LINE = re.compile(r"claude-([a-zA-Z]+)-([0-9])")
# a Claude 4 base release: a date (-20250514, @20250514) or nothing after the major
_CLAUDE_4_BASE = re.compile(r"[-@]20\d{6}|(?![-.\w])")
# a Claude 4 minor: -5, -10, or -5 with a deployment label run on (-5prod)
_CLAUDE_4_MINOR = re.compile(r"-([0-9]{1,2})(?![0-9])")
# -latest or @latest after a Claude 4 major: the newest 4.x
_CLAUDE_4_LATEST = re.compile(r"[-@]latest(?![a-z0-9])")
# a point release: -1 or -10, but not a date (-20260101) or a context-window
# suffix (-1m)
_POINT_RELEASE = re.compile(r"-([0-9]|[1-9][0-9])(?![0-9A-Za-z])")


def standard_claude_name(name: str) -> str:
    """`name` in lowercase, with its version dashed and after the line.

    That is how the Claude API writes current ids. Gateways and deployments
    also write `claude-sonnet-4.5`, `claude-4-sonnet` and `Claude-4-0-Sonnet`.
    A version-first name states its whole version, so `claude-4-sonnet`
    becomes `claude-sonnet-4-0` and a suffix after it is not read as a minor.
    A Claude 3 name keeps its version first, as the API has it. For reading
    what a name refers to, never for the name sent.
    """
    name = _DOTTED_VERSION.sub("-", name.lower())
    return _VERSION_FIRST_4.sub(
        lambda match: f"claude-{match.group(2)}-4-{match.group(1) or 0}", name
    )


def _token_model(token: re.Match[str], name: str) -> ClaudeModel:
    """The release one Claude token of `name` refers to."""
    if token.re in (_CLAUDE_3, _CLAUDE_3_NO_LINE):
        return ClaudeModel(line=None, major=3, minor=int(token.group(1) or 0))
    line, major, rest = token.group(1), int(token.group(2)), name[token.end() :]
    if major == 4:
        if _CLAUDE_4_LATEST.match(rest):
            return ClaudeModel(line, 4, None)
        if _CLAUDE_4_BASE.match(rest):
            return ClaudeModel(line, 4, 0)
        minor = _CLAUDE_4_MINOR.match(rest)
        if minor:
            return ClaudeModel(line, 4, int(minor.group(1)))
        if rest.startswith("-"):
            # a label that is no minor (`-prod`, `-v1:0`, `-2411`) leaves the
            # base release
            return ClaudeModel(line, 4, 0)
        # a label run on to the major (`4x`) could be any 4.x
        return ClaudeModel(line, 4, None)
    point = _POINT_RELEASE.match(rest)
    return ClaudeModel(line, major, int(point.group(1)) if point else 0)


def parse_claude_model(name: str) -> ClaudeModel | None:
    """The release `name` refers to, or None if it names no Claude release.

    Reads the first-party id, alias, Bedrock and Vertex forms
    (`claude-opus-4-5-20251101`, `claude-sonnet-4-6`,
    `us.anthropic.claude-opus-4-5-20251101-v1:0`, `claude-opus-4-5@20251101`).

    Also reads the forms `standard_claude_name` rewrites: a dotted version
    (`claude-sonnet-4.5`, `claude-3.5-sonnet`), a Claude 4 name with the
    version first (`claude-4-sonnet`) and any capitalization.

    It reads one token and takes the line from it: the last with a known line, since a
    deployment name can hold another Claude-like token
    (`claude-code-1/claude-opus-5`), or else the last. An alias with a tier
    word or a second release elsewhere (`opus-pool/claude-sonnet-4`,
    `claude-3-haiku-pool/claude-opus-5`) can therefore be read differently.
    A Claude 3 token with no line (`claude-3-5`) is read only when the name
    has no other token.
    """
    name = standard_claude_name(name)
    tokens = sorted(
        [
            *_CLAUDE_3.finditer(name),
            *_CLAUDE_3_NO_LINE.finditer(name),
            *_CLAUDE_LINE.finditer(name),
        ],
        key=lambda token: token.start(),
    )
    if not tokens:
        return None
    lined = [token for token in tokens if token.re is not _CLAUDE_3_NO_LINE]
    known = [
        token
        for token in lined
        if token.re is _CLAUDE_3 or token.group(1) in _CLAUDE_LINES
    ]
    return _token_model((known or lined or tokens)[-1], name)


# --- what a release supports ------------------------------------------------


@dataclass(frozen=True)
class NoThinking:
    """The model has no thinking mode."""


@dataclass(frozen=True)
class OptInThinking:
    """Thinking is off unless requested, with a token budget."""

    adaptive: bool = False
    """Also accepts adaptive thinking at an effort, which `reasoning_effort` then uses."""


@dataclass(frozen=True)
class Off:
    """Thinking turned off explicitly."""

    type: Literal["disabled", "between_tools"]

    max_effort: Literal["high"] | None = None
    """The highest `effort` the API accepts alongside this (None: any)."""


@dataclass(frozen=True)
class AdaptiveOnly:
    """The model thinks adaptively and rejects a token budget."""

    off: Off | None
    """What `reasoning_effort="none"` sends. None when thinking can't be turned off."""


ThinkingSupport: TypeAlias = NoThinking | OptInThinking | AdaptiveOnly


@dataclass(frozen=True)
class ComputerUse:
    """How a release takes Anthropic's native computer use."""

    tool: Literal["computer_20250124", "computer_20251124"] | None
    """The version of the `computer` tool the model accepts.

    None if the model gets no native computer use.
    """

    toolset: Literal["accepted", "default", "only"] | None = None
    """What the model does with the computer toolset where a platform offers it.

    `accepted`: takes it on request and the `computer` tool otherwise.
    `default`: takes it unless the `computer` tool is asked for. `only`:
    rejects the `computer` tool there. None if the model doesn't support the
    toolset.
    """

    toolset_on_foundry: bool = False
    """Whether Foundry offers the toolset for the model.

    The Claude API and Vertex offer it for every model that supports it, and
    Bedrock for none.
    """


@dataclass(frozen=True)
class Fallback:
    """The release accepts the `fallbacks` param."""

    target: str | None = None
    """A model the release permits as a fallback target, if one is known."""


@dataclass(frozen=True)
class ThinkingBinding:
    """The provider opts the release into dropping thinking blocks that no longer match.

    The newest releases bind each thinking block to the request prefix that
    produced it and return a 400 when an edited history replays one. The
    binding-controls beta drops such a block instead. A release that doesn't
    bind accepts the opt-in (verified live on Claude 4.6 through Fable 5 and
    on Mythos 5, 5.1 and preview).
    """

    on_bedrock: bool = False
    """Whether Bedrock offers the beta for the model.

    AWS documents it for Fable 5.1 and 5.2, Mythos 5.2 and the 5.5 releases
    (verified live on the 5.5 releases), and says the setting has no effect on
    Mythos 5.1. The Claude API offers it for every model. Vertex and Foundry
    offer it for none that has been verified.
    """


@dataclass(frozen=True)
class ClaudeCapabilities:
    """What a Claude release supports."""

    thinking: ThinkingSupport

    max_output_tokens: int
    """Ceiling for the default `max_tokens`, and the default at `xhigh` or `max` effort."""

    computer: ComputerUse

    top_efforts: frozenset[Literal["xhigh", "max"]] = frozenset()
    """Which of the `xhigh` and `max` efforts the model accepts.

    The other is lowered to `high`. Lower levels are sent as given.
    """

    max_tokens: int = ANTHROPIC_MAX_TOKENS
    """Default `max_tokens`, before room for thinking is added."""

    interleaved_thinking: bool = True
    """Whether a thinking request opts into the interleaved thinking beta."""

    fallback: Fallback | None = None
    """Set if the Claude API accepts the `fallbacks` param for the model.

    Only a model that publishes `allowed_fallback_models` does. The others
    return a 400 for it.
    """

    binding: ThinkingBinding | None = None
    """Set if the provider opts the release into thinking-block binding controls."""

    text_editor: Literal[
        "text_editor_20250124", "text_editor_20241022", "text_editor_20250728"
    ] = "text_editor_20250728"
    """The version of the text editor tool the model takes."""

    context_1m: bool = False
    """Whether the model's context window is 1M tokens."""

    web_search: bool = False
    """Whether the model takes the web search and web fetch tools."""

    web_search_filtering: bool = False
    """Whether the model takes the web search and web fetch tools with dynamic filtering."""

    code_execution: bool = False
    """Whether the model takes the code execution tool."""

    memory: bool = False
    """Whether the model takes the memory tool."""

    memory_on_bedrock: bool = False
    """Whether Bedrock takes the memory tool for the model.

    Verified live for Sonnet 4.6, Opus 4.6 to 4.8, Sonnet 5, Sonnet 5.5 and
    Opus 5.5. AWS documents that Sonnet 4.5 and Opus 4.1 reject it.
    """

    mid_conversation_system: bool = False
    """Whether the model takes a `system` message after the first turn."""

    forced_tool_choice: bool = True
    """Whether the model takes a `tool_choice` that requires a tool call.

    The others return a 400 for `any` and for a named tool.
    """

    sampling_params: bool = True
    """Whether the model takes `temperature`, `top_p` and `top_k`.

    One that does still rejects them while it thinks. Read by the Bedrock
    provider: the anthropic provider sends them to no model.
    """

    unknown_release: bool = False
    """Whether the name is one `_RELEASES` doesn't list."""


_COMPUTER_2025_01 = ComputerUse("computer_20250124")
_COMPUTER_2025_11 = ComputerUse("computer_20251124")
_TOOLSET_ACCEPTED = ComputerUse("computer_20251124", toolset="accepted")
_TOOLSET_DEFAULT = ComputerUse("computer_20251124", toolset="default")
_TOOLSET_ONLY = ComputerUse("computer_20251124", toolset="only")

# One row for each release, in the order they were released. Each row is
# written out in full, so it can be read without another row. A field a row
# leaves out has the default `ClaudeCapabilities` gives it. The Claude 3 rows
# are keyed by version, because a Claude 3 name is not read for its line.
_RELEASES: dict[ClaudeModel, ClaudeCapabilities] = {
    # Claude 3. The ceiling of 3.0 and 3.5 is above their real output
    # limits (4k and 8k) and is reached only through the 64k floor for
    # `xhigh`/`max` effort.
    ClaudeModel(None, 3, 0): ClaudeCapabilities(
        NoThinking(),
        max_output_tokens=64_000,
        computer=_COMPUTER_2025_01,
        max_tokens=4096,
        text_editor="text_editor_20250124",
    ),
    # native computer use is not enabled for 3.5
    ClaudeModel(None, 3, 5): ClaudeCapabilities(
        NoThinking(),
        max_output_tokens=64_000,
        computer=ComputerUse(tool=None),
        max_tokens=4096,
        text_editor="text_editor_20241022",
    ),
    # 3.7 Sonnet reaches 128k with the output-128k beta, which thinking
    # requests send
    ClaudeModel(None, 3, 7): ClaudeCapabilities(
        OptInThinking(),
        max_output_tokens=128_000,
        computer=_COMPUTER_2025_01,
        interleaved_thinking=False,
        text_editor="text_editor_20250124",
        web_search=True,
        code_execution=True,
    ),
    # Claude 4.0 to 4.5: thinking on request, with a token budget. Opus 4
    # and 4.1 stop at 32k output tokens.
    ClaudeModel("opus", 4, 0): ClaudeCapabilities(
        OptInThinking(),
        max_output_tokens=32_000,
        computer=_COMPUTER_2025_01,
        web_search=True,
        code_execution=True,
        memory=True,
    ),
    ClaudeModel("sonnet", 4, 0): ClaudeCapabilities(
        OptInThinking(),
        max_output_tokens=64_000,
        computer=_COMPUTER_2025_01,
        web_search=True,
        code_execution=True,
        memory=True,
    ),
    ClaudeModel("opus", 4, 1): ClaudeCapabilities(
        OptInThinking(),
        max_output_tokens=32_000,
        computer=_COMPUTER_2025_01,
        web_search=True,
        code_execution=True,
        memory=True,
    ),
    ClaudeModel("sonnet", 4, 5): ClaudeCapabilities(
        OptInThinking(),
        max_output_tokens=64_000,
        computer=_COMPUTER_2025_01,
        web_search=True,
        code_execution=True,
        memory=True,
    ),
    ClaudeModel("haiku", 4, 5): ClaudeCapabilities(
        OptInThinking(),
        max_output_tokens=64_000,
        computer=_COMPUTER_2025_01,
        web_search=True,
        code_execution=True,
        memory=True,
    ),
    # Opus 4.5 was the first to take the `computer_20251124` tool
    ClaudeModel("opus", 4, 5): ClaudeCapabilities(
        OptInThinking(),
        max_output_tokens=64_000,
        computer=_COMPUTER_2025_11,
        web_search=True,
        code_execution=True,
        memory=True,
    ),
    # 4.6 added adaptive thinking and the `max` effort, and still accepts
    # a budget. It also brought the 128k output limit, the 1M context
    # window and web search with dynamic filtering.
    ClaudeModel("opus", 4, 6): ClaudeCapabilities(
        OptInThinking(adaptive=True),
        max_output_tokens=128_000,
        computer=_COMPUTER_2025_11,
        top_efforts=frozenset({"max"}),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
    ),
    ClaudeModel("sonnet", 4, 6): ClaudeCapabilities(
        OptInThinking(adaptive=True),
        max_output_tokens=128_000,
        computer=_COMPUTER_2025_11,
        top_efforts=frozenset({"max"}),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
    ),
    # 4.7 removed `budget_tokens`, leaving adaptive thinking, and the
    # sampling parameters. It added the `xhigh` effort.
    ClaudeModel("opus", 4, 7): ClaudeCapabilities(
        AdaptiveOnly(off=Off("disabled")),
        max_output_tokens=128_000,
        computer=_COMPUTER_2025_11,
        top_efforts=frozenset({"xhigh", "max"}),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        sampling_params=False,
    ),
    # 4.8 added the computer toolset and mid-conversation system messages
    ClaudeModel("opus", 4, 8): ClaudeCapabilities(
        AdaptiveOnly(off=Off("disabled")),
        max_output_tokens=128_000,
        computer=_TOOLSET_ACCEPTED,
        top_efforts=frozenset({"xhigh", "max"}),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        sampling_params=False,
    ),
    # Claude 5. Fable, Mythos and Opus 5.5 always think and reject
    # `disabled` with a 400. Claude 5 added server-side fallback; Sonnet 5
    # and Haiku 5.5 don't offer it. Each release permits its own targets:
    # Opus 4.8 for Fable, Opus 5 and Opus 5.5, and Sonnet 5 for Sonnet
    # 5.5, which rejects Opus 4.8. No target is assumed for Mythos, which
    # is unverified. The toolset is GA for Fable and Mythos, so they use
    # it where it is offered.
    ClaudeModel("fable", 5, 0): ClaudeCapabilities(
        AdaptiveOnly(off=None),
        max_output_tokens=128_000,
        computer=_TOOLSET_DEFAULT,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback("claude-opus-4-8"),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        sampling_params=False,
    ),
    ClaudeModel("mythos", 5, 0): ClaudeCapabilities(
        AdaptiveOnly(off=None),
        max_output_tokens=128_000,
        computer=_TOOLSET_DEFAULT,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback(),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        sampling_params=False,
    ),
    ClaudeModel("sonnet", 5, 0): ClaudeCapabilities(
        AdaptiveOnly(off=Off("disabled")),
        max_output_tokens=128_000,
        computer=_TOOLSET_ACCEPTED,
        top_efforts=frozenset({"xhigh", "max"}),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        sampling_params=False,
    ),
    # Opus 5, Sonnet 5.5 and Haiku 5.5 return a 400 for turned-off
    # thinking with an effort above `high` (Opus 4.8 and Sonnet 5 accept
    # the combination)
    ClaudeModel("opus", 5, 0): ClaudeCapabilities(
        AdaptiveOnly(off=Off("disabled", "high")),
        max_output_tokens=128_000,
        computer=_TOOLSET_ACCEPTED,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback("claude-opus-4-8"),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        sampling_params=False,
    ),
    # Fable 5.1 and Mythos 5.2 bind thinking blocks. Mythos 5.1 doesn't,
    # and is opted in with them. From 5.1, both lines reject a forced tool
    # choice.
    ClaudeModel("fable", 5, 1): ClaudeCapabilities(
        AdaptiveOnly(off=None),
        max_output_tokens=128_000,
        computer=_TOOLSET_DEFAULT,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback("claude-opus-4-8"),
        binding=ThinkingBinding(on_bedrock=True),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        forced_tool_choice=False,
        sampling_params=False,
    ),
    ClaudeModel("mythos", 5, 1): ClaudeCapabilities(
        AdaptiveOnly(off=None),
        max_output_tokens=128_000,
        computer=_TOOLSET_DEFAULT,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback(),
        binding=ThinkingBinding(on_bedrock=True),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        forced_tool_choice=False,
        sampling_params=False,
    ),
    # The 5.5 releases reject `computer_20251124` on the Claude API and
    # Vertex, and bind thinking blocks. Opus 5.5 and Sonnet 5.5 reject a
    # forced tool choice; Haiku 5.5 takes one.
    ClaudeModel("opus", 5, 5): ClaudeCapabilities(
        AdaptiveOnly(off=None),
        max_output_tokens=128_000,
        computer=_TOOLSET_ONLY,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback("claude-opus-4-8"),
        binding=ThinkingBinding(on_bedrock=True),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        forced_tool_choice=False,
        sampling_params=False,
    ),
    # Sonnet 5.5 rejects `disabled` and names `between_tools` (no up-front
    # thinking) as its lowest setting
    ClaudeModel("sonnet", 5, 5): ClaudeCapabilities(
        AdaptiveOnly(off=Off("between_tools", "high")),
        max_output_tokens=128_000,
        computer=_TOOLSET_ONLY,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback("claude-sonnet-5"),
        binding=ThinkingBinding(on_bedrock=True),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        forced_tool_choice=False,
        sampling_params=False,
    ),
    ClaudeModel("haiku", 5, 5): ClaudeCapabilities(
        AdaptiveOnly(off=Off("disabled", "high")),
        max_output_tokens=128_000,
        computer=_TOOLSET_ONLY,
        top_efforts=frozenset({"xhigh", "max"}),
        binding=ThinkingBinding(on_bedrock=True),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        sampling_params=False,
    ),
    # Fable 5.2 rejects `computer_20251124` everywhere but Bedrock, so
    # Foundry offers it the toolset. Mythos 5.2 is documented alike but
    # keeps the Mythos 5.1 handling until that is verified live.
    ClaudeModel("fable", 5, 2): ClaudeCapabilities(
        AdaptiveOnly(off=None),
        max_output_tokens=128_000,
        computer=ComputerUse(
            "computer_20251124", toolset="only", toolset_on_foundry=True
        ),
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback("claude-opus-4-8"),
        binding=ThinkingBinding(on_bedrock=True),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        forced_tool_choice=False,
        sampling_params=False,
    ),
    ClaudeModel("mythos", 5, 2): ClaudeCapabilities(
        AdaptiveOnly(off=None),
        max_output_tokens=128_000,
        computer=_TOOLSET_DEFAULT,
        top_efforts=frozenset({"xhigh", "max"}),
        fallback=Fallback(),
        binding=ThinkingBinding(on_bedrock=True),
        context_1m=True,
        web_search=True,
        web_search_filtering=True,
        code_execution=True,
        memory=True,
        memory_on_bedrock=True,
        mid_conversation_system=True,
        forced_tool_choice=False,
        sampling_params=False,
    ),
}

_CLAUDE_5_UNLISTED = ClaudeCapabilities(
    AdaptiveOnly(off=None),
    max_output_tokens=128_000,
    computer=_TOOLSET_DEFAULT,
    top_efforts=frozenset({"xhigh", "max"}),
    fallback=Fallback(),
    binding=ThinkingBinding(),
    context_1m=True,
    web_search=True,
    web_search_filtering=True,
    code_execution=True,
    memory=True,
    memory_on_bedrock=True,
    mid_conversation_system=True,
    sampling_params=False,
    unknown_release=True,
)
"""What a provider assumes of a Claude 5 name that follows no listed release.

A new line (`claude-saga-5`) is one. It is the Mythos 5 row (always thinking,
the toolset by default, no fallback target, a forced tool choice) and is also
assumed to bind thinking blocks. Bedrock is not assumed to offer it the
binding beta.
"""

UNRECOGNIZED_CLAUDE = ClaudeCapabilities(
    AdaptiveOnly(off=Off("disabled")),
    max_output_tokens=128_000,
    computer=_TOOLSET_ACCEPTED,
    top_efforts=frozenset({"xhigh", "max"}),
    fallback=Fallback(),
    binding=ThinkingBinding(),
    context_1m=True,
    web_search=True,
    web_search_filtering=True,
    mid_conversation_system=True,
    unknown_release=True,
)
"""What a provider assumes of any other Claude name that follows no listed release.

A new major (`claude-opus-6`) is one. It is no release's row. The model is
assumed to think adaptively, as every release since 4.7 does, and to accept
each option such a model can be sent: `disabled`, the top efforts, fallbacks
and the computer toolset. A new model therefore works before this table lists
it, and the API rejects what the model doesn't support. It is also assumed to
bind thinking blocks. Of the server tools it is offered web search, and not
code execution or memory.
"""

NOT_CLAUDE = ClaudeCapabilities(
    AdaptiveOnly(off=Off("disabled")),
    max_output_tokens=128_000,
    computer=_TOOLSET_ACCEPTED,
    top_efforts=frozenset({"xhigh", "max"}),
    fallback=Fallback(),
    context_1m=True,
    web_search=True,
    web_search_filtering=True,
    mid_conversation_system=True,
    unknown_release=True,
)
"""What a provider assumes of a name with no `claude-<letter>` in it.

A compatible endpoint serving another model is one. It is `UNRECOGNIZED_CLAUDE`
without the binding opt-in, because the opt-in sends a `thinking` setting.
"""


_CLAUDE_NAME = re.compile(r"claude-[a-z]")


def named_claude_capabilities(name: str) -> ClaudeCapabilities:
    """What the model `name` supports, whatever the name is.

    A release `_RELEASES` lists gets its row. Any other name is marked
    `unknown_release` and gets a row by what it follows:

    - A listed release of its line and major: that release's row.
      `claude-fable-5-3` is taken for Fable 5.2.
    - No listed release, in Claude 5: `_CLAUDE_5_UNLISTED`.
    - Neither: `UNRECOGNIZED_CLAUDE`, so new models work without a package
      update, or `NOT_CLAUDE` for a name with no `claude-<letter>` in it.
    """
    model = parse_claude_model(name)
    if model is not None:
        if model in _RELEASES:
            return _RELEASES[model]
        followed = _followed_release(model)
        if followed is not None:
            return replace(followed, unknown_release=True)
        if model.major == 5:
            return _CLAUDE_5_UNLISTED
    if _CLAUDE_NAME.search(standard_claude_name(name)):
        return UNRECOGNIZED_CLAUDE
    return NOT_CLAUDE


def _followed_release(model: ClaudeModel) -> ClaudeCapabilities | None:
    """The row of the release an unlisted `model` follows, if it follows one.

    That is the newest listed release of its line and major that is no later
    than it: Opus 4.8 for `claude-opus-4-9` and for `claude-opus-4-latest`,
    and Sonnet 4.6 for `claude-sonnet-4-7`. `claude-haiku-5` follows none,
    because the first Haiku 5 listed is 5.5.
    """
    line = {
        release.minor or 0: row
        for release, row in _RELEASES.items()
        if (release.line, release.major) == (model.line, model.major)
    }
    earlier = [minor for minor in line if model.minor is None or minor <= model.minor]
    return line[max(earlier)] if earlier else None


# --- models the rows don't tell apart ---------------------------------------
#
# The Claude 3 rows have no line, and Claude 2, Claude Instant and Claude
# Mythos Preview have no row. What is known of them by name is stated here.
# Every service has retired the Claude 2 and 3 models. A retired model can
# still be served, as Bedrock does under a private arrangement, so each rule
# decides what it always has. Each function takes a name in the form
# `standard_claude_name` gives.

_PREDATES_PROMPT_CACHE = ("claude-3-sonnet", "claude-2", "claude-instant")
_NO_TEXT_EDITOR = ("claude-3-5-haiku", "claude-3-opus")


def predates_prompt_cache(name: str) -> bool:
    """Whether `name` is a Claude model from before prompt caching."""
    return any(model in name for model in _PREDATES_PROMPT_CACHE)


def lacks_text_editor(name: str) -> bool:
    """Whether `name` is a Claude 3 model with no native text editor tool.

    Matches a name that starts with the model's id, so not a Bedrock id.
    """
    return name.startswith(_NO_TEXT_EDITOR)


def takes_mid_conversation_system(name: str) -> bool:
    """Whether the model takes a `system` message after the first turn.

    Claude Mythos Preview returns a 400 for one ("role 'system' is not
    supported on this model"). It has no version in its name, so it is read
    as a name that is no known release, whose row says yes.
    """
    return (
        "mythos-preview" not in name
        and named_claude_capabilities(name).mid_conversation_system
    )


# --- what a request does ----------------------------------------------------


@dataclass(frozen=True)
class Unset:
    """Send no `thinking` field: the model's default applies."""


@dataclass(frozen=True)
class Budget:
    """Extended thinking with a token budget."""

    tokens: int


@dataclass(frozen=True)
class Adaptive:
    """Adaptive thinking at an effort."""

    effort: Effort


Thinking: TypeAlias = Unset | Budget | Adaptive | Off


def is_thinking(thinking: Thinking) -> bool:
    """Whether the request asks the model to think."""
    return isinstance(thinking, Budget | Adaptive)


def thinks_adaptively(support: ThinkingSupport) -> bool:
    """Whether the model accepts adaptive thinking at an effort."""
    match support:
        case NoThinking():
            return False
        case OptInThinking(adaptive=adaptive):
            return adaptive
        case AdaptiveOnly():
            return True
        case _:
            assert_never(support)


def accepted_effort(caps: ClaudeCapabilities, effort: Effort | None) -> Effort | None:
    """`effort`, with `xhigh` or `max` lowered to `high` if the model doesn't accept it."""
    if effort in ("xhigh", "max") and effort not in caps.top_efforts:
        return "high"
    return effort


def adaptive_effort(
    caps: ClaudeCapabilities, reasoning_effort: ReasoningEffort | None
) -> Effort | None:
    """The effort adaptive thinking runs at for a `reasoning_effort`.

    None when the model doesn't think adaptively or no reasoning was asked for.
    """
    if not thinks_adaptively(caps.thinking):
        return None
    match reasoning_effort:
        case "minimal" | "low":
            return "low"
        case "medium" | "high":
            return reasoning_effort
        case "xhigh" | "max":
            return accepted_effort(caps, reasoning_effort)
        case _:
            return None


def budget_tokens(caps: ClaudeCapabilities, config: GenerateConfig) -> int | None:
    """The thinking budget a config asks for.

    `reasoning_tokens` when set. Otherwise `reasoning_effort` as a token
    count, on models that don't think adaptively.
    """
    if config.reasoning_tokens is not None:
        return config.reasoning_tokens
    match caps.thinking:
        case OptInThinking(adaptive=False) | NoThinking():
            return effort_to_reasoning_tokens(config.reasoning_effort)
        case _:
            return None


def resolve_thinking(caps: ClaudeCapabilities, config: GenerateConfig) -> Thinking:
    """What a config asks of the model's thinking. The first matching case wins.

    `reasoning_tokens` on a model that rejects a budget (`AdaptiveOnly`)
    still resolves to `Budget`: each provider decides whether to refuse it or
    send something else.
    """
    effort = adaptive_effort(caps, config.reasoning_effort)
    tokens = budget_tokens(caps, config)
    match caps.thinking:
        case NoThinking():
            return Unset()
        case _ if effort is not None:
            return Adaptive(effort)
        case _ if tokens is not None:
            return Budget(tokens)
        case AdaptiveOnly(off=Off() as off) if config.reasoning_effort == "none":
            return off
        case _:
            return Unset()


def default_max_tokens(
    caps: ClaudeCapabilities, config: GenerateConfig, thinking: Thinking | None = None
) -> int:
    """`max_tokens` for a config that sets none.

    The model's output limit for a request that runs at `xhigh` or `max`
    effort, where thinking can use more than the 64k Anthropic's migration
    guide gives as a minimum. Otherwise the model's default plus room for the
    thinking the config asks for, capped at that limit. A config whose
    `effort` is `xhigh`/`max` gets at least 64k when the request runs lower.

    Args:
        caps: What the model supports.
        config: The request's generate config.
        thinking: The thinking the provider sends, when it differs from
            `resolve_thinking` (the Bedrock provider's does).
    """
    max_tokens = caps.max_tokens
    effort = accepted_effort(caps, config.effort)
    if thinking is None:
        thinking = resolve_thinking(caps, config)
    match thinking:
        case Adaptive(effort=adaptive):
            max_tokens += ANTHROPIC_EFFORT_MAX_TOKENS[adaptive]
            effort = adaptive
        case Budget(tokens=tokens):
            max_tokens += tokens
        case Off(max_effort=max_effort) if max_effort is not None:
            effort = max_effort
        case Off() | Unset():
            pass
        case _:
            assert_never(thinking)
    if effort in ("xhigh", "max"):
        return caps.max_output_tokens
    if config.effort in ("xhigh", "max"):
        max_tokens = max(max_tokens, ANTHROPIC_HIGH_EFFORT_MAX_TOKENS)
    return min(max_tokens, caps.max_output_tokens)
