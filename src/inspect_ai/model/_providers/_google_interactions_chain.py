"""Stateful chaining, scope hashing, and store-mode resolution for Google Interactions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from enum import Enum
from logging import getLogger
from typing import Any, NamedTuple

from inspect_ai._util.logger import warn_once
from inspect_ai._util.redact import redact_url
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
)

from ._google_interactions_common import (
    INTERACTIONS_CHAIN_STATE_KEY,
    INTERACTIONS_RESPONSE_ID_KEY,
    is_google_model_name,
)

logger = getLogger(__name__)


class StatefulChainSlice(NamedTuple):
    """Resolved `previous_interaction_id` and unsent trailing messages."""

    previous_interaction_id: str | None
    messages: list[ChatMessage]
    resumed_from_index: int | None


class ResolvedStoreMode(NamedTuple):
    """Resolved effective `store` and `background` settings for a request."""

    store: bool | None
    background: bool
    previous_interaction_id: str | None


def _optional_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def build_chain_scope(client: Any, model_name: str) -> str:
    """Build a SHA-256 scope digest binding stateful chains to model, endpoint, and account.

    Redacts any URL credentials before hashing and returns only the hex digest so
    raw endpoint URLs, proxies, or credentials never appear in message metadata.
    """
    api_client = getattr(client, "_api_client", None)
    http_opts = getattr(api_client, "_http_options", None)
    raw_base_url = _optional_str(getattr(http_opts, "base_url", None))
    safe_base_url = redact_url(raw_base_url) if raw_base_url else ""
    api_version = _optional_str(getattr(http_opts, "api_version", None))
    headers = getattr(http_opts, "headers", None)
    quota_project = (
        _optional_str(headers.get("x-goog-user-project"))
        if isinstance(headers, Mapping)
        else ""
    )
    api_key = _optional_str(getattr(api_client, "api_key", None))
    project = _optional_str(getattr(api_client, "project", None))
    location = _optional_str(getattr(api_client, "location", None))
    backend = "vertex" if bool(getattr(client, "vertexai", False)) else "gemini"
    scope = [
        backend,
        model_name,
        api_version,
        project,
        location,
        safe_base_url,
        quota_project,
        api_key,
    ]
    return hashlib.sha256(json.dumps(scope).encode("utf-8")).hexdigest()


def _normalize_mapping_key(key: Any) -> str:
    return str(key.value if isinstance(key, Enum) else key)


def _update_digest(hasher: Any, value: Any) -> None:
    """Feed normalized Python values directly into `hasher` without string copies."""
    if value is None:
        hasher.update(b"N;")
    elif isinstance(value, Enum):
        _update_digest(hasher, value.value)
    elif isinstance(value, bool):
        hasher.update(b"T;" if value else b"F;")
    elif isinstance(value, int):
        hasher.update(f"I{value};".encode("ascii"))
    elif isinstance(value, float):
        hasher.update(f"D{value!r};".encode("ascii"))
    elif isinstance(value, str):
        encoded = value.encode("utf-8", errors="surrogatepass")
        hasher.update(f"S{len(encoded)}:".encode("ascii"))
        hasher.update(encoded)
        hasher.update(b";")
    elif isinstance(value, (bytes, bytearray)):
        hasher.update(f"B{len(value)}:".encode("ascii"))
        hasher.update(value)
        hasher.update(b";")
    elif isinstance(value, Mapping):
        items = sorted(
            ((_normalize_mapping_key(k), v) for k, v in value.items()),
            key=lambda kv: kv[0],
        )
        hasher.update(f"M{len(items)}:".encode("ascii"))
        for k_str, v in items:
            _update_digest(hasher, k_str)
            _update_digest(hasher, v)
        hasher.update(b";")
    elif isinstance(value, (set, frozenset)):
        # Deterministic across runs and colliding str() values such as {1, "1"}.
        ordered = sorted(value, key=lambda item: (type(item).__qualname__, repr(item)))
        _update_digest(hasher, ordered)
    elif isinstance(value, (list, tuple)):
        hasher.update(f"L{len(value)}:".encode("ascii"))
        for item in value:
            _update_digest(hasher, item)
        hasher.update(b";")
    else:
        _update_digest(hasher, str(value))


def compute_messages_chain_hash(messages: Sequence[ChatMessage]) -> str:
    """Compute a deterministic digest of wire-visible message history.

    Includes `ChatMessageSystem` so mid-run system prompt edits invalidate
    `previous_interaction_id`, while excluding Inspect-only envelope and
    display fields (`id`, `source`, `model`, `metadata`, `execution_id`,
    `tool_call.view`, and `ContentText.cache_breakpoint`) that are never sent
    on the wire or may be populated after provider return (matching
    `_cache._cache_key`). Uses zero-copy `model_dump(mode="python")` streamed
    straight into SHA-256 to avoid copying multi-MB base64 payloads.
    """
    hasher = hashlib.sha256()
    for msg in messages:
        # `Model._generate()` populates `tool_call.view` after provider return,
        # and the agent bridge may rewrite `execution_id`; exclude both plus
        # `cache_breakpoint` (unused on Google Interactions) so chains stay
        # intact when only non-wire fields change.
        dumped = msg.model_dump(
            mode="python",
            exclude={
                "id": True,
                "source": True,
                "model": True,
                "metadata": True,
                "execution_id": True,
                "tool_calls": {"__all__": {"view"}},
                "content": {"__all__": {"cache_breakpoint"}},
            },
        )
        if isinstance(msg, ChatMessageAssistant) and isinstance(msg.metadata, dict):
            stored_id = msg.metadata.get(INTERACTIONS_RESPONSE_ID_KEY)
            if isinstance(stored_id, str) and stored_id:
                dumped["_stored_id"] = stored_id
        _update_digest(hasher, dumped)
        hasher.update(b"\n")
    return hasher.hexdigest()


def stamp_stored_interaction_message(
    message: ChatMessageAssistant,
    *,
    interaction_id: str,
    prior_messages: Sequence[ChatMessage],
    chain_scope: str | None = None,
) -> None:
    """Record a stored `interaction_id` and verified prefix state on `message`."""
    metadata = dict(message.metadata) if isinstance(message.metadata, dict) else {}
    metadata[INTERACTIONS_RESPONSE_ID_KEY] = interaction_id
    message.metadata = metadata
    prefix_hash = compute_messages_chain_hash([*prior_messages, message])
    chain_state: dict[str, str] = {"prefix_hash": prefix_hash}
    if chain_scope:
        chain_state["scope"] = chain_scope
    metadata[INTERACTIONS_CHAIN_STATE_KEY] = chain_state
    message.metadata = metadata


def _message_interaction_id(message: ChatMessage) -> str | None:
    """Extract a non-empty stored `google_interactions_id` from an assistant message."""
    if not isinstance(message, ChatMessageAssistant) or not isinstance(
        message.metadata, dict
    ):
        return None
    val = message.metadata.get(INTERACTIONS_RESPONSE_ID_KEY)
    if not isinstance(val, str) or not val:
        return None
    if message.model:
        # Reject foreign-provider messages even if metadata was copied across turns,
        # while allowing custom Google/Vertex model names stamped with chain state.
        has_chain_state = isinstance(
            message.metadata.get(INTERACTIONS_CHAIN_STATE_KEY), Mapping
        )
        if not has_chain_state and not is_google_model_name(message.model):
            return None
    return val


def _chain_state_valid(
    messages: Sequence[ChatMessage],
    idx: int,
    *,
    chain_scope: str | None,
) -> bool:
    """Verify prefix integrity and endpoint/model scope for `messages[idx]`."""
    msg = messages[idx]
    if not isinstance(msg, ChatMessageAssistant) or not isinstance(msg.metadata, dict):
        return False
    raw_state = msg.metadata.get(INTERACTIONS_CHAIN_STATE_KEY)
    if raw_state is None:
        # Unstamped ID (for example caller-supplied metadata): require Google model name.
        return is_google_model_name(msg.model)
    if not isinstance(raw_state, Mapping):
        return False
    stored_hash = raw_state.get("prefix_hash")
    if not isinstance(stored_hash, str) or not stored_hash:
        return False
    if chain_scope is not None:
        stored_scope = raw_state.get("scope")
        if (
            not isinstance(stored_scope, str)
            or not stored_scope
            or stored_scope != chain_scope
        ):
            return False
    expected_hash = compute_messages_chain_hash(messages[: idx + 1])
    return stored_hash == expected_hash


def _has_trailing_non_system_messages(
    messages: Sequence[ChatMessage], after_index: int
) -> bool:
    """Return True if at least one non-system message follows `after_index`."""
    return after_index + 1 < len(messages) and any(
        not isinstance(m, ChatMessageSystem) for m in messages[after_index + 1 :]
    )


def resolve_stateful_chain(
    messages: Sequence[ChatMessage],
    *,
    explicit_previous_interaction_id: str | None = None,
    chain_scope: str | None = None,
) -> StatefulChainSlice:
    """Resolve `previous_interaction_id` and slice trailing unsent messages.

    For automatic chaining (`explicit_previous_interaction_id is None`), inspects
    only the most recent assistant message and verifies prefix hash (including
    system messages) plus scope digest so compacted, edited, injected, or
    cross-model histories fall back cleanly to full stateless replay.

    For explicit `previous_interaction_id`, slices after the matching assistant
    message when present with trailing turns and valid prefix state; warns once
    and falls back to full stateless replay if the ID cannot be applied safely;
    and forwards external IDs (absent from `messages`) for delta-only callers
    with no prior assistant messages.
    """
    msg_list = list(messages)
    if explicit_previous_interaction_id is not None:
        if not explicit_previous_interaction_id:
            return StatefulChainSlice(None, msg_list, None)
        for idx in range(len(msg_list) - 1, -1, -1):
            if (
                _message_interaction_id(msg_list[idx])
                == explicit_previous_interaction_id
            ):
                if _has_trailing_non_system_messages(
                    msg_list, idx
                ) and _chain_state_valid(msg_list, idx, chain_scope=chain_scope):
                    return StatefulChainSlice(
                        previous_interaction_id=explicit_previous_interaction_id,
                        messages=msg_list[idx + 1 :],
                        resumed_from_index=idx,
                    )
                warn_once(
                    logger,
                    "Explicit previous_interaction_id could not be applied (prefix "
                    "changed, scope mismatched, or no trailing turn follows); "
                    "falling back to full stateless replay.",
                )
                return StatefulChainSlice(None, msg_list, None)
        if not any(isinstance(m, ChatMessageAssistant) for m in msg_list):
            return StatefulChainSlice(
                previous_interaction_id=explicit_previous_interaction_id,
                messages=msg_list,
                resumed_from_index=None,
            )
        warn_once(
            logger,
            "Explicit previous_interaction_id was not found in message history "
            "containing prior assistant turns; falling back to full stateless replay.",
        )
        return StatefulChainSlice(None, msg_list, None)

    for idx in range(len(msg_list) - 1, -1, -1):
        if isinstance(msg_list[idx], ChatMessageAssistant):
            prev_id = _message_interaction_id(msg_list[idx])
            if (
                prev_id is not None
                and _has_trailing_non_system_messages(msg_list, idx)
                and _chain_state_valid(msg_list, idx, chain_scope=chain_scope)
            ):
                return StatefulChainSlice(
                    previous_interaction_id=prev_id,
                    messages=msg_list[idx + 1 :],
                    resumed_from_index=idx,
                )
            break
    return StatefulChainSlice(None, msg_list, None)


def resolve_store_mode(
    *,
    interactions_store: bool | None,
    background: bool | None,
    previous_interaction_id: str | None,
    is_agent: bool = False,
) -> ResolvedStoreMode:
    """Resolve effective `store` and `background` settings without backend shims."""
    effective_prev_id = previous_interaction_id or None
    effective_background = bool(background)
    if (
        interactions_store is True
        or effective_background
        or effective_prev_id is not None
    ):
        store: bool | None = True
    elif interactions_store is False:
        store = False
    elif is_agent:
        store = None
    else:
        store = False
    return ResolvedStoreMode(
        store=store,
        background=effective_background,
        previous_interaction_id=effective_prev_id,
    )
