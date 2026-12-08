"""Environment variables that turn on agent telemetry. All of it is off by default."""

import os

EXEC_REGISTRATIONS_ENV = "INSPECT_EXEC_REGISTRATIONS"


def exec_registrations_path() -> str | None:
    """Return the JSONL file that exec registrations are appended to, if set.

    Read on each call, as `INSPECT_DOCKER_EXEC` is.
    """
    return os.environ.get(EXEC_REGISTRATIONS_ENV) or None
