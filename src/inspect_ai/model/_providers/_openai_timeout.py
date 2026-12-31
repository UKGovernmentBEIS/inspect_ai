from __future__ import annotations

import math
import os
from typing import Any

import httpx2
import openai

from ..._util.http_defaults_httpx2 import (
    REQUEST_TIMEOUT_ENV,
    connect_timeout,
    default_timeout,
)

DEFAULT_OPENAI_REQUEST_TIMEOUT = 1800.0


def openai_client_timeout(
    client_timeout: float | None, model_timeout: Any
) -> float | None:
    """Resolve the `client_timeout` and `timeout` model args.

    An explicit `client_timeout` wins. Otherwise the documented `timeout`
    model arg is the request budget.
    """
    if client_timeout is not None or model_timeout is None:
        return client_timeout
    if isinstance(model_timeout, bool):
        raise ValueError("timeout model arg must be a positive number of seconds")
    try:
        timeout = float(model_timeout)
    except (TypeError, ValueError):
        raise ValueError(
            "timeout model arg must be a positive number of seconds"
        ) from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout model arg must be a positive number of seconds")
    return timeout


def openai_http_timeout(client_timeout: float | None) -> httpx2.Timeout:
    """HTTP timeout for the OpenAI family.

    A non-streaming response sends nothing until the whole message is ready,
    so a long request can outlast the SDK's 10 minute read deadline. That
    timeout is retried, every attempt fails the same way, and with Inspect's
    default unlimited retries the sample never finishes. Raise the read
    deadline unless the caller or the environment set a budget.
    """
    if client_timeout is not None:
        return httpx2.Timeout(
            timeout=client_timeout,
            connect=max(client_timeout, connect_timeout()),
        )
    if os.environ.get(REQUEST_TIMEOUT_ENV, "").strip():
        return default_timeout(request_timeout=DEFAULT_OPENAI_REQUEST_TIMEOUT)
    sdk_timeout = openai.DEFAULT_TIMEOUT
    return httpx2.Timeout(
        connect=connect_timeout(),
        read=DEFAULT_OPENAI_REQUEST_TIMEOUT,
        write=sdk_timeout.write,
        pool=sdk_timeout.pool,
    )
