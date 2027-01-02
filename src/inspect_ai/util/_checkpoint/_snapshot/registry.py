"""Strategy name registry and config → instance construction.

The registry is internal: strategy configs are dataclasses
(:class:`ResticSnapshots` / :class:`ArchiveSnapshots`), and this module
maps them to instances and to the stable names recorded in checkpoint
files and the per-sample strategy pin (§4.7 of the design).
"""

from __future__ import annotations

from .._layout._paths import contained_component
from ..config import ArchiveSnapshots, ResticSnapshots, SnapshotStrategyConfig
from .archive import ArchiveStrategy
from .restic import ResticIncrementalStrategy
from .types import DEFAULT_STRATEGY_NAME, SandboxSnapshotStrategy

STRATEGY_RESTIC = DEFAULT_STRATEGY_NAME
STRATEGY_ARCHIVE = ArchiveStrategy.name

KNOWN_STRATEGY_NAMES: frozenset[str] = frozenset({STRATEGY_RESTIC, STRATEGY_ARCHIVE})


def strategy_config_name(config: SnapshotStrategyConfig) -> str:
    """Stable strategy name for a strategy config."""
    return config.name


def create_strategy(config: SnapshotStrategyConfig) -> SandboxSnapshotStrategy:
    """Construct a strategy instance from its config (one per sandbox)."""
    if isinstance(config, ResticSnapshots):
        return ResticIncrementalStrategy()
    if isinstance(config, ArchiveSnapshots):
        return ArchiveStrategy()
    raise ValueError(f"unknown snapshot strategy config: {config!r}")


def create_strategy_named(name: str) -> SandboxSnapshotStrategy:
    """Construct a strategy instance from its recorded name.

    Raises:
        ValueError: ``name`` is not in ``KNOWN_STRATEGY_NAMES``.
    """
    if name == STRATEGY_RESTIC:
        return ResticIncrementalStrategy()
    if name == STRATEGY_ARCHIVE:
        return ArchiveStrategy()
    raise ValueError(f"unknown snapshot strategy {name!r}")


def strategy_storage_subpath(strategy_name: str, sandbox_name: str) -> str:
    """Storage-area subpath under the sample root for one (sandbox, strategy).

    The core maps strategy → storage area in one place (here);
    strategies never compute sample-dir paths themselves. The restic
    strategy keeps ``restic/sandboxes/<name>`` verbatim so existing
    checkpoint dirs resume unchanged; other strategies use
    ``sandboxes/<name>/<strategy>``.

    The sandbox name is a live sandbox environment's name (a compose
    service name, or the provider's default), which the eval user
    controls, or, in the checkpoint source seed, a name read from the
    source's checkpoint file. It is required to be a single path
    component, and a name that would escape the sample root raises
    ``ValueError``. ``resolve_sandbox_backup_paths`` iterates the
    running sandboxes, so a ``sandbox_paths`` key with no matching
    environment is dropped before this point, not validated.
    """
    try:
        contained_component(sandbox_name)
    except ValueError as exc:
        raise ValueError(
            f"sandbox name {sandbox_name!r} cannot be used as a checkpoint "
            f"storage path component: {exc}"
        ) from exc
    if strategy_name == STRATEGY_RESTIC:
        return f"restic/sandboxes/{sandbox_name}"
    return f"sandboxes/{sandbox_name}/{strategy_name}"
