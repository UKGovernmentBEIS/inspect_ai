from logging import getLogger
from typing import Any, NamedTuple

from inspect_ai._util.error import PrerequisiteError

from .config import docker_sandbox_settings

logger = getLogger(__name__)

_SETTING = "allow_internet"

# Tasks already warned. One warning covers a task, which can use a Compose
# file per sample.
_warned: set[str] = set()


class _Finding(NamedTuple):
    """Why a service is not shown to be without internet access."""

    certain: bool
    """True if the config gives internet access, False if it can't be checked."""
    reason: str


class _Project(NamedTuple):
    config: dict[str, Any]
    name: str
    """Compose project name, which prefixes the names of its networks."""


def validate_compose_internet_access(
    config: dict[str, Any],
    project_name: str,
    compose_file: str | None = None,
    task_name: str | None = None,
) -> None:
    """Require an opt-in for services not shown to be without internet access.

    A service is without internet access if it sets ``network_mode: none`` or
    attaches only to internal networks that Compose creates for this project.
    Any other service needs top-level
    ``x-inspect_docker_sandbox.allow_internet: true``. That includes networking
    defined outside the Compose file, which cannot be checked from the config.

    Without the setting this warns once for each task, and a future release
    will raise instead. An explicit ``false`` already raises,
    so that it never runs with internet access.

    This reads the Compose config only. Docker enforces the isolation, and
    explicit grants such as ``privileged`` can undo it.

    Args:
        config: The config as resolved by ``docker compose config``.
        project_name: Compose project name, which prefixes its network names.
        compose_file: The user's Compose file, named in the warning or error.
        task_name: The task whose sample is starting, named when there is no
            Compose file. Without one nothing is logged: a run's tasks share
            their startup, so each task warns when its own samples start.

    Raises:
        PrerequisiteError: ``allow_internet`` is not a literal boolean, or is
            false while a service is not shown to be without internet access.
    """
    if compose_file:
        location = f" in {compose_file}"
    else:
        location = f" of task '{task_name}'" if task_name else ""
    allow = _allow_internet(config, location)
    if allow is True:
        return
    project = _Project(config, project_name)
    findings = {
        service_name: finding
        for service_name in config["services"]
        if (finding := _service_finding(service_name, project, frozenset()))
    }
    if not findings:
        return
    description = _describe(findings, location)
    source = "the Compose file" if compose_file else "the task's Compose configuration"
    if allow is False:
        raise PrerequisiteError(
            f"{description} Because {source} sets {_SETTING}: false, Inspect will "
            "not start this sandbox"
            + _resolutions(findings, f"set {_SETTING} to true.")
        )
    if task_name is None or task_name in _warned:
        return
    _warned.add(task_name)
    logger.warning(
        f"{description} A future release of Inspect will not start this sandbox"
        + _resolutions(
            findings,
            f"add this at the top level of {source}:\n\n"
            f"    x-inspect_docker_sandbox:\n      {_SETTING}: true",
        )
    )


def _resolutions(findings: dict[str, _Finding], accept: str) -> str:
    """Finish a message with the two ways to resolve findings."""
    services = "the service" if len(findings) == 1 else "each of these services"
    return (
        " until you do one of these:\n\n"
        f"- Block internet access: set network_mode: none on {services}, or attach "
        "it only to internal: true networks.\n"
        f"- Accept internet access: {accept}\n\n"
        "See https://inspect.aisi.org.uk/sandboxing.html#internet-access"
    )


def _describe(findings: dict[str, _Finding], location: str) -> str:
    """Describe one service's finding and name the other services with one."""
    # a certain finding is the clearer one to act on
    service_name, finding = next(
        (item for item in findings.items() if item[1].certain),
        next(iter(findings.items())),
    )
    verb = "has" if finding.certain else "may have"
    description = (
        f"Docker service '{service_name}'{location} {verb} internet access: "
        f"{finding.reason}."
    )
    if others := [f"'{name}'" for name in findings if name != service_name]:
        description += f" Other services to check: {', '.join(others)}."
    return description


def _allow_internet(config: dict[str, Any], location: str) -> bool | None:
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
            f"x-inspect_docker_sandbox.{_SETTING}{location} must be a literal "
            "boolean (true or false), without environment or sample metadata "
            "interpolation."
        )
    return allow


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
        return _Finding(certain=True, reason="it sets network_mode: host")
    if mode in ("bridge", "default"):
        return _Finding(
            certain=True,
            reason=f"it sets network_mode: {mode}, which joins Docker's shared "
            "bridge network",
        )
    if isinstance(mode, str) and mode.startswith("service:"):
        target = mode.removeprefix("service:")
        if target in visited or target not in services:
            return _Finding(
                certain=False, reason=f"network_mode: {mode} can't be resolved"
            )
        finding = _service_finding(target, project, visited | {service_name})
        if finding is None:
            return None
        return _Finding(
            certain=finding.certain,
            reason=f"it shares the network of service '{target}' ({finding.reason})",
        )
    if isinstance(mode, str) and mode.startswith("container:"):
        return _Finding(
            certain=False,
            reason=f"network_mode: {mode} shares another container's network, "
            "which Inspect can't check",
        )
    return _Finding(
        certain=False,
        reason=f"network_mode: {mode} joins a network by name, which Inspect can't "
        "check",
    )


def _networks_finding(attached: Any, project: _Project) -> _Finding | None:
    """Classify a service's network attachments, preferring a certain finding."""
    if not attached:
        # `docker compose config` adds the default network when neither key is
        # set, so a service with neither is unexpected: don't assume it is offline
        return _Finding(
            certain=False, reason="it has no network settings in the resolved config"
        )
    networks = project.config.get("networks") or {}
    unverified: _Finding | None = None
    for key in attached:
        finding = _network_finding(key, networks.get(key), project)
        if finding is not None and finding.certain:
            return finding
        attachment = attached[key] if isinstance(attached, dict) else None
        if (
            finding is None
            and isinstance(attachment, dict)
            and attachment.get("driver_opts")
        ):
            finding = _Finding(
                certain=False,
                reason=f"its attachment to network '{key}' sets driver options",
            )
        unverified = unverified or finding
    return unverified


def _network_finding(key: str, network: Any, project: _Project) -> _Finding | None:
    """Classify a network, or return None if it is internal to this project.

    Only a network Compose creates for this project is trusted to be internal:
    an external or custom-named network may already exist with other settings,
    and another driver or driver options may connect it elsewhere. For the
    same reasons, only such a network is known to reach the internet when it
    is not internal.
    """
    if not isinstance(network, dict):
        return _Finding(
            certain=False, reason=f"network '{key}' is not defined in the Compose file"
        )
    if network.get("external"):
        return _Finding(
            certain=False,
            reason=f"network '{key}' is external, so it is defined outside the file",
        )
    unverifiable = _unverifiable_setting(network, f"{project.name}_{key}")
    if network.get("internal") is not True:
        if unverifiable is None:
            return _Finding(
                certain=True,
                reason=f"it is attached to network '{key}', which is not internal",
            )
        return _Finding(
            certain=False, reason=f"network '{key}' is not internal and {unverifiable}"
        )
    if unverifiable is not None:
        return _Finding(certain=False, reason=f"network '{key}' {unverifiable}")
    return None


def _unverifiable_setting(network: dict[str, Any], default_name: str) -> str | None:
    """Describe a setting that stops Inspect knowing how a network behaves."""
    if network.get("name", default_name) != default_name:
        return "has a custom name, so it may already exist with other settings"
    driver = network.get("driver") or "bridge"
    if driver != "bridge":
        return f"uses the '{driver}' driver"
    if network.get("driver_opts"):
        return "sets driver options"
    return None
