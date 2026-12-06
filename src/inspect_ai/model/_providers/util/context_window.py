import logging
from collections.abc import Callable
from typing import Any, NamedTuple, Protocol

import anyio

from inspect_ai.model._model_data.model_data import ModelInfo
from inspect_ai.model._model_info import (
    _get_custom_model_info,
    _get_model_info_direct,
    set_model_info,
)

CONTEXT_WINDOW_TIMEOUT: float = 30.0
"""Timeout for the /v1/models fetch that resolves the served context window."""

CONTEXT_WINDOW_MAX_ATTEMPTS: int = 3
"""Attempts to reach /v1/models before settling for the static catalog."""

_registered_context_windows: dict[str, int] = {}
"""Context windows registered from a served endpoint, keyed by model info name.

set_model_info() records no provenance, so this distinguishes a caller's own
registration (which wins) from one discovered here (which a restarted server
serving a different max_model_len needs to replace). Inspect runs on a single
event-loop thread and single dict reads/writes are atomic, so no threading lock
is needed around this registry.
"""


class _ModelsResponse(Protocol):
    """Minimal HTTP response interface needed for ``/v1/models`` discovery."""

    def raise_for_status(self) -> object: ...

    def json(self) -> Any: ...


class _AsyncGetClient(Protocol):
    """Minimal async HTTP client interface needed for ``/v1/models`` discovery."""

    async def get(
        self, url: str, *, headers: dict[str, str], timeout: float
    ) -> _ModelsResponse: ...


class ContextWindowTarget(NamedTuple):
    """Live endpoint connection fields read under the discovery lock."""

    http_client: _AsyncGetClient
    base_url: str | None
    api_key: str | None


def server_root(base_url: str) -> str:
    """Base URL with any trailing ``/v1`` removed.

    ``base_url`` may or may not include ``/v1``; callers append the path
    they need (``/tokenize`` at the root, ``/v1/models`` under ``/v1``).
    """
    return str(base_url).rstrip("/").removesuffix("/v1")


def server_context_length(
    data: dict[str, Any],
    model_id: str,
    base_model_id: str | None = None,
    *,
    provider_label: str = "Server",
    log: logging.Logger | None = None,
) -> int | None:
    """Extract ``max_model_len`` from an OpenAI-compatible ``/v1/models`` response.

    Prefers the entry whose ``id`` matches ``model_id``. Base model cards carry
    ``max_model_len``, while a LoRA adapter card may carry ``parent`` instead,
    so a matched adapter resolves through ``parent`` and then ``base_model_id``.

    With no match at all, falls back to the sole entry only when the endpoint
    lists exactly one model; when several models are listed the window is
    ambiguous, so returns ``None`` rather than risk registering an unrelated
    model's window. Also returns ``None`` when no positive integer
    ``max_model_len`` is present.
    """
    entries_raw = data.get("data") if isinstance(data, dict) else None
    entries: list[dict[str, Any]] = (
        [e for e in entries_raw if isinstance(e, dict)]
        if isinstance(entries_raw, list)
        else []
    )

    def window(entry: dict[str, Any] | None) -> int | None:
        max_model_len = entry.get("max_model_len") if entry else None
        if max_model_len is None or isinstance(max_model_len, bool):
            return None
        try:
            value = int(max_model_len)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def find(id: Any) -> dict[str, Any] | None:
        return next((e for e in entries if e.get("id") == id), None) if id else None

    entry = find(model_id)
    if entry is not None:
        return (
            window(entry)
            or window(find(entry.get("parent")))
            or window(find(base_model_id))
        )

    entry = find(base_model_id)
    if entry is not None:
        return window(entry)

    if len(entries) == 1:
        return window(entries[0])

    if entries and log is not None:
        log.debug(
            f"{provider_label} /v1/models lists {len(entries)} models, none matching "
            f"{model_id}; falling back to the static catalog window."
        )
    return None


class ServerContextWindowDiscovery:
    """Coordinates lazy once-per-server ``max_model_len`` discovery from ``/v1/models``."""

    def __init__(self) -> None:
        self.registered: bool = False
        self.attempts: int = 0
        self.generation: int = 0
        self._lock = anyio.Lock()

    def reset(self) -> None:
        """Let the next ``register()`` fetch the served context window again.

        Bumping the generation stops a ``/v1/models`` request that is already
        in flight from latching discovery when its response arrives.
        """
        self.registered = False
        self.attempts = 0
        self.generation += 1

    async def register(
        self,
        *,
        target: Callable[[], ContextWindowTarget],
        model_id: str,
        model_info_name: str,
        provider_label: str,
        base_model_id: str | None = None,
        log: logging.Logger,
    ) -> None:
        """Fetch ``/v1/models`` once and register ``max_model_len`` via ``set_model_info``.

        ``target`` is evaluated inside the discovery lock so callers queued
        behind an in-flight probe pick up rotated credentials or a restarted
        endpoint after ``reset()`` rather than sending stale values.
        """
        if self.registered:
            return
        # Double-checked under a dedicated lock so concurrent generate() calls
        # don't each fetch /v1/models or race on set_model_info.
        async with self._lock:
            if self.registered:
                return
            conn = target()
            if not conn.base_url:
                return
            generation = self.generation

            headers: dict[str, str] = {}
            if conn.api_key:
                headers["Authorization"] = f"Bearer {conn.api_key}"
            try:
                resp = await conn.http_client.get(
                    f"{server_root(conn.base_url)}/v1/models",
                    headers=headers,
                    timeout=CONTEXT_WINDOW_TIMEOUT,
                )
            except Exception as ex:
                if generation != self.generation:
                    return
                # Count attempts only on failure rather than before awaiting get()
                # so mid-request task cancellation neither burns retries nor latches.
                self.attempts += 1
                if self.attempts >= CONTEXT_WINDOW_MAX_ATTEMPTS:
                    self.registered = True
                log.debug(f"Could not reach {provider_label} /v1/models: {ex}")
                return

            if generation != self.generation:
                # sent before a credential refresh or server restart
                return
            # A response settles the question for this server, whatever it says.
            self.registered = True
            try:
                resp.raise_for_status()
                max_model_len = server_context_length(
                    resp.json(),
                    model_id,
                    base_model_id,
                    provider_label=provider_label,
                    log=log,
                )
                if max_model_len:
                    custom = _get_custom_model_info(model_info_name)
                    if (
                        custom is not None
                        and _registered_context_windows.get(model_info_name)
                        != custom.context_length
                    ):
                        # an explicit set_model_info() is the caller stating the
                        # window they want, sometimes deliberately below the
                        # served one
                        log.debug(
                            f"{provider_label} server reports max_model_len={max_model_len} for "
                            f"{model_info_name}; keeping the context window registered with "
                            f"set_model_info()."
                        )
                        return
                    # direct (non provider-resolving) lookup: resolving would
                    # instantiate whichever provider shares the model's org
                    # prefix (e.g. "openai/gpt-oss-120b") just for metadata.
                    existing = _get_model_info_direct(model_info_name)
                    previous = existing.context_length if existing is not None else None
                    if existing is not None:
                        # rebuild from public fields rather than model_copy():
                        # a copy carries over the private _input_tokens override
                        # that ModelInfo.input_tokens prefers over context_length,
                        # so the served window would be registered but not used.
                        # Dropping it also caps input capacity at max_model_len,
                        # which bounds input and output together.
                        fields = existing.model_dump()
                        fields["context_length"] = max_model_len
                        info = ModelInfo(**fields)
                    else:
                        info = ModelInfo(context_length=max_model_len)
                    set_model_info(model_info_name, info)
                    _registered_context_windows[model_info_name] = max_model_len
                    if previous is None:
                        log.info(
                            f"{provider_label} server reports max_model_len={max_model_len} for "
                            f"{model_info_name}; using it as the context window "
                            f"(model not in catalog)."
                        )
                    elif previous != max_model_len:
                        log.info(
                            f"{provider_label} server reports max_model_len={max_model_len} for "
                            f"{model_info_name}; using it as the context window "
                            f"(catalog had {previous})."
                        )
                    else:
                        log.debug(
                            f"Registered context window {max_model_len} for {model_info_name} "
                            f"from {provider_label} /v1/models."
                        )
            except Exception as ex:
                log.debug(
                    f"Could not read context window from {provider_label} /v1/models: {ex}"
                )
