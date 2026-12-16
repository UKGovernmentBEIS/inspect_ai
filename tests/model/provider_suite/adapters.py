"""Provider adapters: how to point each provider at the player.

An adapter names its wire, the model and model arguments that reach the
player, its credentials, the streaming modes it supports, and how an error
gets past its SDK's own retries. It never patches the provider.
"""

from __future__ import annotations

import asyncio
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


async def _no_sleep(delay: float, result: Any = None) -> Any:
    await asyncio.sleep(0)
    return result


class _AsyncioWithoutSleep:
    """The asyncio module, except that `sleep` returns at once."""

    sleep = staticmethod(_no_sleep)

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)


def _google_no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the wait before the SDK's one retry of a failed connection."""
    import google.genai._api_client as api_client

    monkeypatch.setattr(api_client, "asyncio", _AsyncioWithoutSleep())


def _bedrock_no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip botocore's retry backoff and its adaptive rate limiter's waits."""
    from aiobotocore.endpoint import AioEndpoint
    from aiobotocore.retries.bucket import AsyncTokenBucket

    monkeypatch.setattr(AioEndpoint, "_sleep", lambda self, amount: _no_sleep(amount))
    monkeypatch.setattr(AsyncTokenBucket, "_sleep_amount", lambda self, amount: 0)


def _grok_no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip Inspect's own retry wait for Grok with `disable_retry`.

    With the SDK's retries off, `GrokAPI.retry_wait` returns its own
    exponential wait, which the suite-wide no-wait fixture does not reach.
    gRPC's native retry backoff (about 0.1 seconds) runs for real: it is
    inside the native library, and the adapter keeps the SDK's production
    retry settings.
    """
    from tenacity.wait import wait_none

    import inspect_ai.model._providers.grok as grok

    monkeypatch.setattr(
        grok, "wait_exponential_jitter", lambda *args, **kwargs: wait_none()
    )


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

    no_sdk_retries_env: dict[str, str] = field(default_factory=dict)
    """Environment that turns the SDK's own retries off, for an SDK whose
    retries no model argument reaches."""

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
        Adapter(
            name="openai-responses",
            wire="openai-responses",
            model="openai/gpt-4.1",
            base_url_path="/v1",
            stream_arg="streaming",
            no_sdk_retries={"max_retries": 0},
            no_sdk_sleep=_openai_no_sleep,
            env={"OPENAI_API_KEY": "test-key"},
            model_args={"responses_api": True},
        ),
        Adapter(
            name="google",
            wire="google-genai",
            model="google/gemini-3.8-flash",
            base_url_path="",
            stream_arg="streaming",
            # the SDK retries no HTTP status unless retry options are set,
            # which the provider never sets
            no_sdk_retries={},
            no_sdk_sleep=_google_no_sleep,
            env={"GOOGLE_API_KEY": "test-key"},
            unset_env=(
                "GEMINI_API_KEY",
                "GOOGLE_GENAI_USE_VERTEXAI",
                "GOOGLE_USE_ADC",
                "GOOGLE_GENAI_API_VERSION",
            ),
        ),
        Adapter(
            name="bedrock",
            wire="bedrock-converse",
            model="bedrock/amazon.nova-pro-v1:0",
            base_url_path="",
            stream_arg="streaming",
            # the provider sets the retry mode; the attempt count comes from
            # the environment
            no_sdk_retries={},
            no_sdk_retries_env={"AWS_MAX_ATTEMPTS": "1"},
            no_sdk_sleep=_bedrock_no_sleep,
            env={
                "AWS_ACCESS_KEY_ID": "test-key",
                "AWS_SECRET_ACCESS_KEY": "test-secret",
                "AWS_DEFAULT_REGION": "us-east-1",
                # no profile or setting from the developer's own files
                "AWS_CONFIG_FILE": "/nonexistent/aws-config",
                "AWS_SHARED_CREDENTIALS_FILE": "/nonexistent/aws-credentials",
            },
            unset_env=(
                "AWS_PROFILE",
                "AWS_DEFAULT_PROFILE",
                "AWS_SESSION_TOKEN",
                "AWS_REGION",
                "AWS_MAX_ATTEMPTS",
                "AWS_RETRY_MODE",
                "AWS_BEARER_TOKEN_BEDROCK",
            ),
        ),
        Adapter(
            name="grok",
            wire="xai-grpc",
            model="grok/grok-4.3",
            base_url_path="",
            stream_arg="streaming",
            # gRPC's own retry of UNAVAILABLE
            no_sdk_retries={"disable_retry": True},
            no_sdk_sleep=_grok_no_sleep,
            env={"XAI_API_KEY": "test-key"},
            unset_env=("GROK_API_KEY",),
            # the player serves gRPC in plaintext
            model_args={"use_insecure_channel": True},
        ),
    ]
}
