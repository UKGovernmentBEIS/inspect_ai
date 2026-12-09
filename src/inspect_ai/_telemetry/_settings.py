"""Environment variables that turn on agent telemetry. All of it is off by default."""

import os
from logging import getLogger

from inspect_ai._util.logger import warn_once

logger = getLogger(__name__)

AGENT_TELEMETRY_ENV = "INSPECT_AGENT_TELEMETRY"
EXEC_REGISTRATIONS_ENV = "INSPECT_EXEC_REGISTRATIONS"


def agent_telemetry_enabled() -> bool:
    """Whether `INSPECT_AGENT_TELEMETRY` is `1`, `true` or `yes`.

    It turns on exec markers, `TRACEPARENT`, container labels, sandbox event
    metadata and, with `INSPECT_EXEC_REGISTRATIONS`, registrations. A
    registrations path alone doesn't turn it on, so that this one variable
    decides whether Inspect changes execs, containers and events. Read on each
    call, as `INSPECT_DOCKER_EXEC` is.
    """
    if os.environ.get(AGENT_TELEMETRY_ENV, "").lower() in ("1", "true", "yes"):
        return True
    if exec_registrations_path() is not None:
        warn_once(
            logger,
            f"{EXEC_REGISTRATIONS_ENV} is ignored unless {AGENT_TELEMETRY_ENV} is set.",
        )
    return False


def exec_registrations_path() -> str | None:
    """Return the JSONL file that exec registrations are appended to, if set.

    Read on each call, as `INSPECT_DOCKER_EXEC` is.
    """
    return os.environ.get(EXEC_REGISTRATIONS_ENV) or None
