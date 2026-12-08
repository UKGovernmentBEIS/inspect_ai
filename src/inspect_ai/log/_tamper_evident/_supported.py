"""The setups the tamper-evident store supports, and the one check that refuses the setups it does not support."""

from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal

from inspect_ai._util.error import PrerequisiteError

if TYPE_CHECKING:
    from inspect_ai._sentinel._config import SentinelProxy, Sentinels
    from inspect_ai.tool._mcp._tools_bridge import BridgedToolsSpec
    from inspect_ai.util._checkpoint.config import ResolvedCheckpointConfig

SUPPORTED_SETUPS_DOCS = (
    "https://inspect.aisi.org.uk/tamper-evident-logs.html#supported-setups"
)


def check_supported(
    *,
    log_format: Literal["eval", "json"] = "eval",
    log_samples: bool | None = True,
    log_realtime: bool | None = True,
    checkpoint: "ResolvedCheckpointConfig | None" = None,
    sentinel: "Sentinels | None" = None,
    sentinel_proxy: "SentinelProxy | None" = "off",
    bridged_tools: "Sequence[BridgedToolsSpec] | None" = None,
    in_process_bridge: bool = False,
    rescore_file: str | None = None,
    rescored_log_format: Literal["eval", "json"] = "eval",
) -> None:
    """Refuse a setup the tamper-evident store does not support.

    Each argument defaults to a supported value, so a caller passes only the
    settings known where it runs: eval start, the configuration of each task
    as it enters the run (`configure_task`), rescore start, the start of
    a `sandbox_agent_bridge()` or an `agent_bridge()`, and a
    `write_eval_log()` of a log that a rescore with the store marked. Settings not listed
    here do not change what a sample logs or how it runs, so any value is
    supported. Call it only when the store is on.

    Args:
       log_format: The eval's log format.
       log_samples: The eval's `log_samples` (None is on).
       log_realtime: The eval's `log_realtime` (None is on).
       checkpoint: The task's checkpoint config, merged with the eval's.
       sentinel: The eval's or the task's sentinel.
       sentinel_proxy: The eval's `sentinel_proxy` (None is off).
       bridged_tools: A `sandbox_agent_bridge()`'s `bridged_tools`.
       in_process_bridge: An `agent_bridge()` starts: its agent runs its own
          tools in the Inspect process, outside `execute_tools()`.
       rescore_file: A `.eval` file that a rescore reads or writes.
       rescored_log_format: The format that `write_eval_log()` writes a log
          in, when the log carries a rescore marker.

    Raises:
       PrerequisiteError: One or more settings have a value the store does not
          support. The message names each and links the supported setups.
    """
    requirements = [
        ("log_format", log_format == "eval", 'log_format "eval"'),
        ("log_samples", log_samples is not False, "log_samples on"),
        ("log_realtime", log_realtime is not False, "log_realtime on"),
        ("checkpoint", checkpoint is None, "no checkpointing (eval or task)"),
        ("sentinel", not sentinel, "no sentinel"),
        ("sentinel_proxy", sentinel_proxy in (None, "off"), 'sentinel_proxy "off"'),
        (
            "bridged_tools",
            not bridged_tools,
            "no bridged_tools in sandbox_agent_bridge()",
        ),
        (
            "in_process_bridge",
            not in_process_bridge,
            "no in-process agent_bridge()",
        ),
        (
            "rescore_file",
            rescore_file is None or rescore_file.endswith(".eval"),
            "a .eval file to rescore and to write",
        ),
        (
            "rescored_log_format",
            rescored_log_format == "eval",
            "a .eval file to write a log rescored with the store",
        ),
    ]
    unsupported = [
        f"{name} (requires {requirement})"
        for name, supported, requirement in requirements
        if not supported
    ]
    if unsupported:
        raise PrerequisiteError(
            "The tamper-evident store does not support this setup: "
            f"{'; '.join(unsupported)}. Supported setups: {SUPPORTED_SETUPS_DOCS}"
        )
