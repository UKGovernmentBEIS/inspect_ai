from pathlib import Path
from typing import Any

import pytest

from inspect_ai._util.redact import (
    fill_redacted,
    is_credential_name,
    is_redacted_url,
    redact_credentials,
    redacted_names,
)
from inspect_ai.tool._tool_info import REDACTED


@pytest.mark.parametrize(
    "name",
    [
        "auth_token",
        "azure_ad_token",
        "api_key",
        "apiKey",
        "APIKEY",
        "X-Api-Key",
        "x-goog-api-key",
        "Authorization",
        "Proxy-Authorization",
        "Cookie",
        "client_secret",
        "password",
        "aws_secret_access_key",
        "key",
        "authtoken",
        "APIToken",
        "HFToken",
        "AuThOrIzAtIoN",
        "redis_cache_password",
        "Cache-Authorization",
        "cached_api_key",
    ],
)
def test_is_credential_name(name: str) -> None:
    assert is_credential_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "prompt_cache_key",
        "x-prompt-cache-isolation-key",
        "cf-aig-cache-key",
        "Idempotency-Key",
        "pad_token",
        "eos_token",
        "stop_token",
        "api_key_var",
        "pad_token_id",
        "aws_access_key_id",
        "azure_ad_token_provider",
        "max_tokens",
        "authority",
        "default_headers",
        "X-Trace-Id",
        "",
    ],
)
def test_is_not_credential_name(name: str) -> None:
    assert not is_credential_name(name)


def test_redact_credentials_replaces_values_under_credential_names() -> None:
    args: dict[Any, Any] = {
        "auth_token": "secret",
        "default_headers": {"Authorization": "Bearer secret", "X-Trace-Id": "trace"},
        "client_secret": ["secret", {"nested": "secret", "count": 3, "ratio": 0.5}],
        "access_token": 1234567890,
        "token": True,
        "password": None,
        "cookie": b"secret",
        "auth": Path("secret"),
        "secret": "",
        "prompt_cache_key": "cache",
        "stop": ("a", {"api_key": "secret"}),
        1: "non-string key",
    }
    redacted = redact_credentials(args)
    assert redacted == {
        "auth_token": REDACTED,
        "default_headers": {"Authorization": REDACTED, "X-Trace-Id": "trace"},
        "client_secret": [
            REDACTED,
            {"nested": REDACTED, "count": REDACTED, "ratio": REDACTED},
        ],
        "access_token": REDACTED,
        "token": True,
        "password": None,
        "cookie": REDACTED,
        "auth": REDACTED,
        "secret": "",
        "prompt_cache_key": "cache",
        "stop": ("a", {"api_key": REDACTED}),
        1: "non-string key",
    }
    assert redact_credentials(redacted) == redacted
    assert args["auth_token"] == "secret"
    assert args["default_headers"]["Authorization"] == "Bearer secret"


def test_redact_credentials_skips_only_top_level_keys() -> None:
    args = {"extra_body": {"token": "kept"}, "nested": {"extra_body": {"token": "x"}}}
    assert redact_credentials(args, skip=("extra_body",)) == {
        "extra_body": {"token": "kept"},
        "nested": {"extra_body": {"token": REDACTED}},
    }


def test_redacted_names_finds_what_redact_credentials_redacted() -> None:
    args = {
        "auth_token": "secret",
        "default_headers": {"X-Api-Key": "secret", "X-Trace-Id": "trace"},
        "extra_body": {"token": "request data"},
        "timeout": 30,
    }
    redacted = redact_credentials(args, skip=("extra_body",))
    names = ["auth_token", "default_headers.X-Api-Key"]
    assert redacted_names(redacted) == names
    assert redacted_names(args) == []
    assert redacted_names(None) == []

    # the marker is a redacted value whatever its name (the name rule can
    # have changed since it was written); text that contains it is not
    assert redacted_names(
        {
            "mask": REDACTED,
            "auth_token": f"Bearer {REDACTED}",
            "extra_body": {"token": REDACTED},
        }
    ) == ["mask", "extra_body.token"]


def test_is_redacted_url() -> None:
    assert is_redacted_url(f"https://{REDACTED}@model-test.invalid/v1")
    assert not is_redacted_url(f"https://model-test.invalid/v1?next=//{REDACTED}@x")
    assert not is_redacted_url(f"https://user:{REDACTED}@model-test.invalid/v1")
    assert not is_redacted_url(None)


def test_fill_redacted() -> None:
    logged = {
        "auth_token": REDACTED,
        "mask": REDACTED,
        "region": "eu",
        "default_headers": {"X-Api-Key": REDACTED, "X-Team": "evals"},
        "password": "",
        "auth": {"user": REDACTED, "verify": True, "realm": ""},
        "cookie": [REDACTED, REDACTED],
        "endpoints": [{"api_key": REDACTED}],
        "sort_key": "name",
    }
    supplied = {
        "AUTH_TOKEN": "a",
        "mask": "m",
        "region": "us",
        "default_headers": {"x-api-key": "b", "X-Team": "other", "X-New-Key": "c"},
        "password": "p",
        "auth": {"user": "u", "verify": False, "realm": "other", "added": "x"},
        "cookie": ["t1", "t2"],
        "endpoints": [{"api_key": "k"}],
        "sort_key": "date",
        "new_token": "n",
    }

    # only a value that is the marker is taken, by its name whatever its case
    # and whether or not the name is a credential's. Lists are not looked at.
    assert fill_redacted(logged, supplied) == {
        "auth_token": "a",
        "mask": "m",
        "region": "eu",
        "default_headers": {"X-Api-Key": "b", "X-Team": "evals"},
        "password": "",
        "auth": {"user": "u", "verify": True, "realm": ""},
        "cookie": [REDACTED, REDACTED],
        "endpoints": [{"api_key": REDACTED}],
        "sort_key": "name",
    }
    assert fill_redacted(logged, None) == logged
    assert fill_redacted(logged, {"default_headers": "text", "auth": "text"}) == logged
