"""What an OpenAI model name says about the model.

Kept free of the `openai` package so providers that reach GPT models another
way (Bedrock) can read the same facts.
"""

import re
from typing import Literal

# single-digit major so Azure's dot-less `gpt-35-turbo` doesn't parse as major 35
# (a future `gpt-10` would need this widened)
_GPT_VERSION_RE = re.compile(r"gpt-(\d)(?!\d)(?:\.(\d+))?")


def openai_gpt_version(model_name: str) -> tuple[int, int] | None:
    """(major, minor) of the `gpt-N[.M]` token in a model name, or None.

    Searches rather than anchors so hosting prefixes (`openai.gpt-6-astra`) and
    Azure deployment names (`my-gpt-6-deployment`) resolve too.
    """
    match = _GPT_VERSION_RE.search(model_name.lower())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2) or 0))


def is_gpt_5_model(model_name: str) -> bool:
    """gpt-5 or any later major version (frontier request shape and reasoning)."""
    version = openai_gpt_version(model_name)
    return version is not None and version >= (5, 0)


def is_gpt_5_plus_model(model_name: str) -> bool:
    """gpt-5.1 or later: reasoning can be turned off with `none` effort (except the models in `always_reasons_model`)."""
    version = openai_gpt_version(model_name)
    return version is not None and version >= (5, 1)


def is_gpt_6_model(model_name: str) -> bool:
    """gpt-6 or any later major version (family detection only; see `always_reasons_model` for which members can't disable reasoning)."""
    version = openai_gpt_version(model_name)
    return version is not None and version >= (6, 0)


# `-pro` right after the version and as a whole part of the name, so a label
# such as `-prod` or `team-pro-` is not one
_PRO_RE = re.compile(_GPT_VERSION_RE.pattern + r"-pro(?![a-z])")


def is_gpt_pro_model(model_name: str) -> bool:
    """A `-pro` model from gpt-5 (gpt-5.4-pro, for example)."""
    return is_gpt_5_model(model_name) and bool(_PRO_RE.search(model_name.lower()))


def always_reasons_model(model_name: str) -> bool:
    """Models whose reasoning can't be turned off with `none` effort.

    The API rejects `none` and, since reasoning is always on, rejects sampling
    params (`temperature`, `top_p`, logprobs) outright: o-series, gpt-5.0, the
    `-pro` models, GPT-6 Astra, GPT-6.1 Sol, GPT-6.2 Astra, GPT-6.2 Sol, and
    GPT-6.3 Astra.
    GPT-6 Sol, GPT-6 Luna, and GPT-6.1 Terra accept `none` like gpt-5.1+ (see
    https://developers.openai.com/api/docs/guides/latest-model). The GPT-6
    checks are substring matches so hosting prefixes and Azure deployment names
    resolve. Codenames don't match, so they keep the gpt-5.x sampling-param
    behavior.
    """
    name = model_name.lower()
    return (
        is_o_series_model(model_name)
        or (is_gpt_5_model(model_name) and not is_gpt_5_plus_model(model_name))
        or is_gpt_pro_model(model_name)
        or "gpt-6-astra" in name
        or "gpt-6.1-sol" in name
        or "gpt-6.2-astra" in name
        or "gpt-6.2-sol" in name
        or "gpt-6.3-astra" in name
    )


def is_o_series_model(model_name: str) -> bool:
    name = model_name.lower()
    if bool(re.match(r"^o\d+", name)):
        return True
    return "gpt" not in name and bool(re.search(r"o\d+", name))


def supports_native_max_reasoning_effort(model_name: str) -> bool:
    """`max` reasoning effort shipped with gpt-5.6."""
    version = openai_gpt_version(model_name)
    return version is not None and version >= (5, 6)


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
TopEffort = Literal["high", "xhigh", "max"]
_EFFORTS_ABOVE: dict[TopEffort, tuple[str, ...]] = {
    "high": ("xhigh", "max"),
    "xhigh": ("max",),
    "max": (),
}


def top_reasoning_effort_model(model_name: str) -> TopEffort:
    """The highest reasoning effort the Responses API takes for an OpenAI model.

    `max` shipped with gpt-5.6 and `xhigh` with gpt-5.2. The o-series, gpt-5.0
    and gpt-5.1 top out at `high`. A name with no version is read as `xhigh`.
    """
    if supports_native_max_reasoning_effort(model_name):
        return "max"
    version = openai_gpt_version(model_name)
    if is_o_series_model(model_name) or (
        version is not None and (5, 0) <= version < (5, 2)
    ):
        return "high"
    return "xhigh"


def cap_reasoning_effort(effort: ReasoningEffort, top: TopEffort) -> ReasoningEffort:
    """`effort`, or `top` when `effort` is above it."""
    return top if effort in _EFFORTS_ABOVE[top] else effort


def accepted_reasoning_effort_model(
    effort: ReasoningEffort, model_name: str
) -> ReasoningEffort | None:
    """The effort to send to an OpenAI model for `effort`, or None to send none.

    A model that always reasons does not take `none`, so nothing is sent and
    its default applies. From gpt-5.1, no model takes `minimal` and a `-pro`
    model takes nothing below `medium`: those get the lowest effort the model
    takes. Earlier models get `minimal` and `low` unchanged.
    """
    if effort == "none":
        return None if always_reasons_model(model_name) else effort
    version = openai_gpt_version(model_name)
    if version is not None and version >= (5, 1):
        if is_gpt_pro_model(model_name) and effort in ("minimal", "low"):
            return "medium"
        if effort == "minimal":
            return "low"
    return effort
