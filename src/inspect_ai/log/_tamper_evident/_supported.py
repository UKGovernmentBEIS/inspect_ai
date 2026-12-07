"""The setups the tamper-evident store supports, and the one check that refuses the rest."""

from typing import Any, Callable, NamedTuple

from inspect_ai._util.error import PrerequisiteError

SUPPORTED_SETUPS_DOCS = (
    "https://inspect.aisi.org.uk/tamper-evident-logs.html#supported-setups"
)


class _Rule(NamedTuple):
    supported: Callable[[Any], bool]
    requirement: str


_RULES: dict[str, _Rule] = {
    "log_format": _Rule(lambda v: v == "eval", 'log_format "eval"'),
    "log_samples": _Rule(lambda v: v is not False, "log_samples on"),
    "log_realtime": _Rule(lambda v: v is not False, "log_realtime on"),
    "checkpoint": _Rule(lambda v: v is None, "no checkpointing (eval or task)"),
    "sample_checkpoint": _Rule(lambda v: v is None, "no Sample(checkpoint=...)"),
    "sentinel": _Rule(lambda v: not v, "no sentinel"),
    "sentinel_proxy": _Rule(lambda v: v in (None, "off"), 'sentinel_proxy "off"'),
    "bridged_tools": _Rule(
        lambda v: not v, "no bridged_tools in sandbox_agent_bridge()"
    ),
    "rescore_files": _Rule(
        lambda v: all(str(f).endswith(".eval") for f in v),
        "a .eval file to rescore and to write",
    ),
}
"""Each setting the store depends on, with the values it supports.

Settings not listed here do not change what a sample logs or how it runs, so
any value is supported.
"""


def check_supported(**settings: Any) -> None:
    """Refuse a setup the tamper-evident store does not support.

    Called with the settings known at each point: eval start, rescore start,
    a `sandbox_agent_bridge()` start and a sample start (where a sample's own
    checkpoint config is known). Call it only when the store is on.

    Args:
       **settings: Settings by name (a key of `_RULES`), with their values.

    Raises:
       PrerequisiteError: One or more settings have a value the store does not
          support. The message names each and links the supported setups.
    """
    unsupported = [
        f"{name} (requires {_RULES[name].requirement})"
        for name, value in settings.items()
        if not _RULES[name].supported(value)
    ]
    if unsupported:
        raise PrerequisiteError(
            "The tamper-evident store does not support this setup: "
            f"{'; '.join(unsupported)}. Supported setups: {SUPPORTED_SETUPS_DOCS}"
        )
