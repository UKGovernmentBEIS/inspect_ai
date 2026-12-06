"""Provider adapters: how to point each provider at the player.

An adapter names its wire, the model and model arguments that reach the
player, its credentials, the streaming modes it supports, and how an error
gets past its SDK's own retries. It never patches the provider.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from inspect_ai.model import GenerateConfig

from .fixtures import Mode


def _skip_sdk_retry_sleep(
    client_class: type[Any],
) -> Callable[[pytest.MonkeyPatch], None]:
    """Make an SDK's own retry backoff (including server-suggested waits) zero."""

    def install(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            client_class, "_calculate_retry_timeout", lambda *args, **kwargs: 0.0
        )

    return install


def _openai_no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    from openai._base_client import BaseClient

    _skip_sdk_retry_sleep(BaseClient)(monkeypatch)


def _anthropic_no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    from anthropic._base_client import BaseClient

    _skip_sdk_retry_sleep(BaseClient)(monkeypatch)


@dataclass(frozen=True)
class Adapter:
    name: str
    wire: str
    model: str
    """Model name passed to `get_model`."""

    base_url_path: str
    """Appended to the player's address to make the provider's `base_url`."""

    stream_arg: str
    """The model argument that selects the streaming mode."""

    no_sdk_retries: dict[str, Any]
    """Model arguments that turn the SDK's own retries off."""

    no_sdk_sleep: Callable[[pytest.MonkeyPatch], None]
    """Make the SDK's own retry waits zero, so no test waits."""

    modes: tuple[Mode, ...] = ("streamed", "non_streamed")
    env: dict[str, str] = field(default_factory=dict)
    unset_env: tuple[str, ...] = ()
    model_args: dict[str, Any] = field(default_factory=dict)
    config: GenerateConfig = field(default_factory=GenerateConfig)


ADAPTERS: dict[str, Adapter] = {
    adapter.name: adapter
    for adapter in [
        Adapter(
            name="openai",
            wire="openai-chat",
            model="openai/gpt-4.1",
            base_url_path="/v1",
            stream_arg="streaming",
            no_sdk_retries={"max_retries": 0},
            no_sdk_sleep=_openai_no_sleep,
            env={"OPENAI_API_KEY": "test-key"},
            model_args={"responses_api": False},
        ),
        Adapter(
            name="openai-api",
            wire="openai-chat",
            model="openai-api/suite/gpt-4.1",
            base_url_path="/v1",
            stream_arg="stream",
            no_sdk_retries={"max_retries": 0},
            no_sdk_sleep=_openai_no_sleep,
            env={"SUITE_API_KEY": "test-key"},
        ),
        Adapter(
            name="anthropic",
            wire="anthropic-messages",
            model="anthropic/claude-sonnet-4-6",
            base_url_path="",
            stream_arg="streaming",
            no_sdk_retries={"max_retries": 0},
            no_sdk_sleep=_anthropic_no_sleep,
            env={"ANTHROPIC_API_KEY": "test-key"},
            # an OAuth token would take the place of the key
            unset_env=("ANTHROPIC_AUTH_TOKEN",),
            # A small explicit budget keeps a non-streamed request under the
            # SDK's long-request guard, which refuses it before it is sent.
            config=GenerateConfig(max_tokens=256),
        ),
    ]
}
