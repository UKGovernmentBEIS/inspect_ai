"""Environment variables that turn on agent telemetry. All of it is off by default."""

import os

from inspect_ai._util.error import PrerequisiteError

AGENT_TELEMETRY_ENV = "INSPECT_AGENT_TELEMETRY"
EXEC_REGISTRATIONS_ENV = "INSPECT_EXEC_REGISTRATIONS"
CORRELATOR_ENV = "INSPECT_CORRELATOR"


def agent_telemetry_enabled() -> bool:
    """Whether `INSPECT_AGENT_TELEMETRY` is `1`, `true` or `yes`.

    It turns on exec markers, `TRACEPARENT`, container labels, sandbox event
    metadata and, with `INSPECT_EXEC_REGISTRATIONS`, registrations. Read on
    each call, as `INSPECT_DOCKER_EXEC` is.
    """
    return _switch_on(AGENT_TELEMETRY_ENV)


def exec_registrations_path() -> str | None:
    """Return the JSONL file that exec registrations are appended to, if set.

    Read on each call, as `INSPECT_DOCKER_EXEC` is.
    """
    return os.environ.get(EXEC_REGISTRATIONS_ENV) or None


def correlator_enabled() -> bool:
    """Whether `INSPECT_CORRELATOR` is `1`, `true` or `yes`.

    It starts the live correlator as a child process for each eval run.
    """
    return _switch_on(CORRELATOR_ENV)


def check_telemetry_settings() -> None:
    """Raise if a telemetry setting is set but can't take effect.

    Called at eval startup, so a run stops before any sample starts.

    Raises:
        PrerequisiteError: `INSPECT_EXEC_REGISTRATIONS` or `INSPECT_CORRELATOR`
            is set without `INSPECT_AGENT_TELEMETRY`.
    """
    if correlator_enabled() and not agent_telemetry_enabled():
        raise PrerequisiteError(
            f"{CORRELATOR_ENV} is set, but {AGENT_TELEMETRY_ENV} isn't. The "
            "correlator needs the exec markers and registrations it turns on. Set "
            f"{AGENT_TELEMETRY_ENV}=1, or unset {CORRELATOR_ENV}."
        )
    if exec_registrations_path() is not None and not agent_telemetry_enabled():
        raise PrerequisiteError(
            f"{EXEC_REGISTRATIONS_ENV} is set, but {AGENT_TELEMETRY_ENV} isn't, so "
            f"no exec registrations would be written. Set {AGENT_TELEMETRY_ENV}=1, "
            f"or unset {EXEC_REGISTRATIONS_ENV}."
        )


def _switch_on(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true", "yes")
