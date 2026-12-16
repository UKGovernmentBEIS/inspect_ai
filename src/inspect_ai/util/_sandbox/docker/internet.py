import json
from logging import getLogger
from typing import Any, NamedTuple

import semver

from inspect_ai._util.error import PrerequisiteError
from inspect_ai.util._subprocess import subprocess

from .config import docker_sandbox_settings
from .prereqs import DockerVersion

logger = getLogger(__name__)

_SETTING = "allow_internet"
_GUIDANCE = (
    f"To allow internet access, set top-level x-inspect_docker_sandbox.{_SETTING} "
    "to true. To block it, set network_mode: none on the service, or attach it "
    "only to internal networks (internal: true) without a custom name, driver, "
    "driver options or external definition.\n\n"
    "See https://inspect.aisi.org.uk/sandboxing.html#internet-access"
)

# Engines before these fixes can forward DNS lookups from internal networks to
# the host's resolver, so a container can send data out in them (CVE-2024-29018):
# https://github.com/moby/moby/security/advisories/GHSA-mq39-4gv4-mvpx
_DNS_FIXED = semver.Version(25, 0, 5)
_DNS_FIXED_26 = semver.Version(26, 0, 0, "rc3")
_DNS_FIXES = f"{_DNS_FIXED} and {_DNS_FIXED_26.finalize_version()}"

# keyed without the Compose file, as a task can write one file per sample
_warned: set[str] = set()


class _Finding(NamedTuple):
    """Why a service is not shown to be without internet access."""

    certain: bool
    """True if the config gives internet access, False if it can't be checked."""
    reason: str


class _Project(NamedTuple):
    config: dict[str, Any]
    name: str
    internal_caveat: str | None
    """Why this Docker Engine's internal networks are not isolated, if so."""


async def validate_compose_internet_access(
    config: dict[str, Any], project_name: str, compose_file: str | None = None
) -> None:
    """Require an opt-in for services not shown to be without internet access.

    A service is without internet access if it sets ``network_mode: none`` or
    attaches only to internal networks that Compose creates for this project.
    Any other service needs top-level
    ``x-inspect_docker_sandbox.allow_internet: true``. That includes networking
    defined outside the Compose file, which cannot be checked from the config.

    Without the setting this warns once for each distinct finding, and a
    future release will raise instead. An explicit ``false`` already raises, so
    that it never runs with internet access.

    This reads the Compose config only. Docker enforces the isolation, and
    explicit grants such as ``privileged`` can undo it.

    Args:
        config: The config as resolved by ``docker compose config``.
        project_name: Compose project name, which prefixes its network names.
        compose_file: The user's Compose file, named in the warning or error.

    Raises:
        PrerequisiteError: ``allow_internet`` is not a literal boolean, or is
            false while a service is not shown to be without internet access.
    """
    allow = _allow_internet(config)
    if allow is True:
        return
    has_internal_network = any(
        isinstance(network, dict) and network.get("internal") is True
        for network in (config.get("networks") or {}).values()
    )
    project = _Project(
        config,
        project_name,
        await _internal_network_caveat() if has_internal_network else None,
    )
    findings = {
        service_name: finding
        for service_name in config["services"]
        if (finding := _service_finding(service_name, project, frozenset()))
    }
    if not findings:
        return
    # one service is described: a certain finding is the clearer one to act on
    service_name, finding = next(
        (item for item in findings.items() if item[1].certain),
        next(iter(findings.items())),
    )
    location = f" in {compose_file}" if compose_file else ""
    description = (
        f"Docker service '{service_name}'{location} has internet access: "
        f"{finding.reason}."
        if finding.certain
        else f"Inspect can't verify that Docker service '{service_name}'{location} "
        f"has no internet access: {finding.reason}."
    )
    if others := [f"'{name}'" for name in findings if name != service_name]:
        description += (
            f" Also not shown to be without internet access: {', '.join(others)}."
        )
    if allow is False:
        raise PrerequisiteError(
            f"{description} This is not permitted because "
            f"x-inspect_docker_sandbox.{_SETTING} is false. {_GUIDANCE}"
        )
    key = description.replace(location, "", 1)
    if key not in _warned:
        _warned.add(key)
        logger.warning(
            f"{description} A future release of Inspect will not start this "
            f"sandbox unless its Compose file allows internet access. {_GUIDANCE}"
        )


def _allow_internet(config: dict[str, Any]) -> bool | None:
    """Read the opt-in, distinguishing an explicit false from an absent setting.

    Compose preserves extension value types: interpolation produces a string,
    so only a literal boolean is accepted.
    """
    settings = docker_sandbox_settings(config)
    if _SETTING not in settings:
        return None
    allow = settings[_SETTING]
    if type(allow) is not bool:
        raise PrerequisiteError(
            f"x-inspect_docker_sandbox.{_SETTING} must be a literal boolean (true "
            "or false), without environment or sample metadata interpolation."
        )
    return allow


_engine_version: semver.Version | None = None


async def _internal_network_caveat() -> str | None:
    """Say why this Docker Engine's internal networks are not isolated, if so.

    The version is read once per process. A failed read is not cached and
    counts as not isolated. Concurrent first calls may each read the version,
    which is harmless, so the cache needs no lock.
    """
    global _engine_version
    if _engine_version is None:
        try:
            result = await subprocess(
                ["docker", "version", "--format", "json"], timeout=30
            )
            if not result.success:
                raise OSError(result.stderr.strip() or f"exit {result.returncode}")
            server = DockerVersion(**json.loads(result.stdout)).Server
            _engine_version = semver.Version.parse((server and server.Version) or "")
        except (OSError, TimeoutError, TypeError, ValueError) as ex:
            return (
                "Inspect could not read the Docker Engine version "
                f"({str(ex) or type(ex).__name__}), and versions before {_DNS_FIXES} "
                "can forward DNS lookups from internal networks to the internet"
            )
    if _engine_version < _DNS_FIXED or (
        _DNS_FIXED_26.finalize_version() == _engine_version.finalize_version()
        and _engine_version < _DNS_FIXED_26
    ):
        return (
            f"Docker Engine {_engine_version} can forward DNS lookups from internal "
            f"networks to the internet (fixed in {_DNS_FIXES})"
        )
    return None


def _service_finding(
    service_name: str, project: _Project, visited: frozenset[str]
) -> _Finding | None:
    """Classify a service's networking, or return None if it has no internet access."""
    services = project.config["services"]
    service = services[service_name]
    mode = service.get("network_mode")
    if not mode:
        return _networks_finding(service.get("networks"), project)
    if mode == "none":
        return None
    if mode == "host":
        return _Finding(True, "it sets network_mode: host")
    if mode in ("bridge", "default"):
        return _Finding(
            True,
            f"it sets network_mode: {mode}, which joins Docker's shared bridge network",
        )
    if isinstance(mode, str) and mode.startswith("service:"):
        target = mode.removeprefix("service:")
        if target in visited or target not in services:
            return _Finding(False, f"network_mode: {mode} can't be resolved")
        finding = _service_finding(target, project, visited | {service_name})
        if finding is None:
            return None
        return _Finding(
            finding.certain,
            f"it shares the network of service '{target}' ({finding.reason})",
        )
    if isinstance(mode, str) and mode.startswith("container:"):
        return _Finding(
            False,
            f"network_mode: {mode} shares the network of a container defined "
            "outside the Compose file",
        )
    return _Finding(
        False,
        f"network_mode: {mode} joins a network defined outside the Compose file",
    )


def _networks_finding(attached: Any, project: _Project) -> _Finding | None:
    """Classify a service's network attachments, preferring a certain finding."""
    if not attached:
        # `docker compose config` adds the default network when neither key is
        # set, so a service with neither is unexpected: don't assume it is offline
        return _Finding(False, "it has no network settings in the resolved config")
    networks = project.config.get("networks") or {}
    unverified: _Finding | None = None
    for key in attached:
        finding = _network_finding(key, networks.get(key), project)
        if finding is not None and finding.certain:
            return finding
        unverified = unverified or finding
    return unverified


def _network_finding(key: str, network: Any, project: _Project) -> _Finding | None:
    """Classify a network, or return None if it is internal to this project.

    Only a network Compose creates for this project is trusted to be internal:
    an external or custom-named network may already exist with other settings,
    and another driver or driver options may connect it elsewhere.
    """
    if not isinstance(network, dict):
        return _Finding(False, f"network '{key}' is not defined in the Compose file")
    if network.get("external"):
        return _Finding(
            False, f"network '{key}' is external, so it is defined outside the file"
        )
    if network.get("internal") is not True:
        return _Finding(
            True, f"it is attached to network '{key}', which is not internal"
        )
    default_name = f"{project.name}_{key}"
    if network.get("name", default_name) != default_name:
        return _Finding(
            False,
            f"network '{key}' has a custom name, so it may already exist with "
            "other settings",
        )
    driver = network.get("driver") or "bridge"
    if driver != "bridge":
        return _Finding(False, f"network '{key}' uses the '{driver}' driver")
    if network.get("driver_opts"):
        return _Finding(False, f"network '{key}' sets driver options")
    if project.internal_caveat:
        return _Finding(
            False, f"network '{key}' is internal, but {project.internal_caveat}"
        )
    return None
