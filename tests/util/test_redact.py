import time
from pathlib import Path
from typing import Any

import pytest

from inspect_ai._util.redact import (
    fill_redacted,
    is_credential_name,
    is_redacted_url,
    redact_credentials,
    redact_url,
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


@pytest.mark.parametrize(
    "url,expected",
    [
        (
            "https://user:SECRET@gateway.example/v1?api-key=SECRET&api-version=2",
            f"https://{REDACTED}@gateway.example/v1?api-key={REDACTED}&api-version=2",
        ),
        ("https://SECRET@h.example/x", f"https://{REDACTED}@h.example/x"),
        ("https://user:p@ss@h.example/x", f"https://{REDACTED}@h.example/x"),
        # a URL that `urllib.parse` refuses
        ("https://user:p[w@h.example/v1", f"https://{REDACTED}@h.example/v1"),
        (
            "http://u:pw@[::1]:8080/f.bin?k=v&token=a%2Fb=c?d#frag",
            f"http://{REDACTED}@[::1]:8080/f.bin?k=v&token={REDACTED}#frag",
        ),
        (
            "https://h.example/cb#state=1&access_token=SECRET",
            f"https://h.example/cb#state=1&access_token={REDACTED}",
        ),
        # signed links: the signature is the credential
        (
            "https://b.s3.amazonaws.com/d.zip?X-Amz-Expires=60&X-Amz-Signature=SECRET",
            f"https://b.s3.amazonaws.com/d.zip?X-Amz-Expires=60&X-Amz-Signature={REDACTED}",
        ),
        (
            "https://a.blob.core.windows.net/c/d.csv?sv=2024-01-01&se=2027&sig=SE%2BCRET",
            f"https://a.blob.core.windows.net/c/d.csv?sv=2024-01-01&se=2027&sig={REDACTED}",
        ),
        (
            "https://d1.cloudfront.net/f?Policy=p&Signature=SECRET&Key-Pair-Id=K",
            f"https://d1.cloudfront.net/f?Policy=p&Signature={REDACTED}&Key-Pair-Id=K",
        ),
        ("https://user:pw@:8443/f.bin", f"https://{REDACTED}@:8443/f.bin"),
        (
            "https://h.example/f.bin?jwt=SECRET&v=2",
            f"https://h.example/f.bin?jwt={REDACTED}&v=2",
        ),
        # other names of a signature, and the short forms of `password`
        (
            "https://cdn.example/f.bin?expires=60&hmac=SECRET&X-Hmac=SECRET",
            f"https://cdn.example/f.bin?expires=60&hmac={REDACTED}&X-Hmac={REDACTED}",
        ),
        (
            "https://h.example/join?user=u&passwd=SECRET&pwd=SECRET&old_pwd=SECRET",
            f"https://h.example/join?user=u&passwd={REDACTED}&pwd={REDACTED}&old_pwd={REDACTED}",
        ),
        # `sign` is a credential only as a parameter's whole name
        (
            "https://cdn.example/f.bin?t=60&Sign=SECRET&design=1&assign=2",
            f"https://cdn.example/f.bin?t=60&Sign={REDACTED}&design=1&assign=2",
        ),
        # `code` is a credential only as a parameter's whole name
        (
            "https://f.azurewebsites.net/api/run?Code=SECRET&postcode=1&error_code=2",
            f"https://f.azurewebsites.net/api/run?Code={REDACTED}&postcode=1&error_code=2",
        ),
        # a name is matched percent-decoded, and kept as it was spelled
        (
            "https://h.example/v1?%74oken=SECRET&token%5B%5D=SECRET&v=2",
            f"https://h.example/v1?%74oken={REDACTED}&token%5B%5D={REDACTED}&v=2",
        ),
        # a fragment starts at the first `#`, so a later one is part of a value
        (
            "https://h.example/cb#access_token=SEC#RET&state=1",
            f"https://h.example/cb#access_token={REDACTED}&state=1",
        ),
        (
            "https://h.example/cb#access_token=#SECRET",
            f"https://h.example/cb#access_token={REDACTED}",
        ),
        (
            "https://h.example/x?token=SECRET#top#more",
            f"https://h.example/x?token={REDACTED}#top#more",
        ),
        # a name starts after the nearest `?`, `#` or `&`, as in a route kept
        # in a fragment
        (
            "https://app.example/#/callback?code=SECRET&state=1",
            f"https://app.example/#/callback?code={REDACTED}&state=1",
        ),
        (
            "https://h.example/cb#status#code=SECRET",
            f"https://h.example/cb#status#code={REDACTED}",
        ),
        ("?a?key=SECRET", f"?a?key={REDACTED}"),
        # a URL with no scheme or host, such as a redirect's target
        ("/files/f.bin?sig=SECRET&v=2", f"/files/f.bin?sig={REDACTED}&v=2"),
        ("h.example/v1?key=SECRET", f"h.example/v1?key={REDACTED}"),
    ],
)
def test_redact_url(url: str, expected: str) -> None:
    assert redact_url(url) == expected
    assert redact_url(expected) == expected
    assert is_redacted_url(expected)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/org/repo/releases/download/v1.2/tool-amd64",
        "https://cdn.example/npm/react@18/index.js",
        "HTTP://Example.COM:8080/Path/",
        "https://h.example/v1?api-version=2&page=3#top",
        "https://h.example/v1?postcode=1&status_code=2&codec=3",
        "https://h.example/v1?design=1&signal=2&signed=3&cwd=/tmp",
        "https://files.example/data.zip?",
        "https://:8443/docs/manual",
        # only a parameter's own name counts, and an empty value is kept
        "https://h.example/x?next=//u:p@h/?key=1&q=key&key=&key",
        # a value ends only at an `&`, so a `#` or `?` in it starts no name
        "https://h.example/cb#state=1#key=2",
        # a name that is cut short by a `#` is not the credential name
        "https://h.example/cb#code#=1234",
        # a credential that has no name, or is not in a URL's own userinfo or
        # parameters, is not recognised
        "https://files.example/data.zip?SECRET",
        "https://files.example/data.zip#SECRET",
        "https://h.example/user:SECRET@files/f.bin",
        # userinfo is recognised only after `//`, and parameters only after
        # the first `?` or `#`
        "user:SECRET@files.example/f.bin",
        "https://h.example/a&key=b/c",
        "/data/date=2026-12-07/key=abc/f.parquet",
        "",
    ],
)
def test_redact_url_returns_other_strings_as_given(url: str) -> None:
    assert redact_url(url) == url
    assert not is_redacted_url(url)


def test_redact_url_takes_time_linear_in_the_length_of_a_url() -> None:
    # no pattern may search the rest of the string again from every position
    for run in ("?", "&", "=", "@", "#", "/", ":", "a=b&", "?a", "a@", "//", "#a="):
        for prefix in ("", "https://", "https://h.example/x?"):
            url = prefix + run * 100_000
            start = time.perf_counter()
            redact_url(url)
            is_redacted_url(url)
            assert time.perf_counter() - start < 5, (prefix, run)


def test_signature_is_a_credential_name_only_in_a_url() -> None:
    assert not is_credential_name("signature")
    args = {"signature": "kept", "sig": "kept"}
    assert redact_credentials(args) == args


def test_is_redacted_url() -> None:
    assert is_redacted_url(f"https://{REDACTED}@model-test.invalid/v1")
    # the marker is a redacted value whatever the parameter's name
    assert is_redacted_url(f"https://model-test.invalid/v1?a=1&mask={REDACTED}")
    assert is_redacted_url(f"https://model-test.invalid/v1#mask={REDACTED}")
    # a normalised URL has the marker percent-encoded
    assert is_redacted_url("https://%3Credacted%3E@model-test.invalid/v1")
    assert is_redacted_url("https://model-test.invalid/v1?a=1&mask=%3credacted%3e")
    assert not is_redacted_url(f"https://model-test.invalid/v1?mask=x{REDACTED}")
    assert not is_redacted_url(f"https://model-test.invalid/v1?{REDACTED}")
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
