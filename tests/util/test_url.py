import pytest

from inspect_ai._util.url import (
    data_uri_mime_type,
    data_uri_to_base64,
    is_data_uri,
    url_for_display,
)


@pytest.mark.parametrize(
    "data_url,expected",
    [
        ("data:image/png;base64,iVBORw0KAAAA", "image/png"),
        ("data:text/html;charset=utf-8;base64,PGh0bWw+", "text/html"),
        ("data:text/plain;charset=utf-8,hello", "text/plain"),
        ("data:image/png,iVBORw0KAAAA", "image/png"),
        ("data:image/svg+xml,%3Csvg%3E%3C/svg%3E", "image/svg+xml"),
        ("data:text/plain,hello", "text/plain"),
        ("data:text/plain,hello;world", "text/plain"),
        ("data:text/plain,", "text/plain"),
        ("data:;base64,SGVsbG8=", None),
        ("data:;charset=utf-8,hello", None),
        ("data:,hello", None),
        ("data:,hello;world", None),
        ("data:image/png", None),
        ("https://example.com/image.png", None),
        ("", None),
    ],
)
def test_data_uri_mime_type(data_url: str, expected: str | None) -> None:
    assert data_uri_mime_type(data_url) == expected


def test_is_data_uri_simple_base64() -> None:
    assert is_data_uri("data:image/png;base64,iVBORw0KAAAA")


def test_is_data_uri_with_media_type_parameters() -> None:
    # media-type parameters (e.g. charset, name) before ";base64," are valid
    assert is_data_uri("data:text/html;charset=utf-8;base64,PGh0bWw+")
    assert is_data_uri("data:image/svg+xml;charset=utf-8;base64,PHN2Zz4=")
    assert is_data_uri("data:image/jpeg;name=a.jpg;base64,QQ==")


def test_is_data_uri_empty_media_type() -> None:
    # RFC 2397 permits an omitted media type (defaults to text/plain)
    assert is_data_uri("data:;base64,SGVsbG8=")


def test_is_data_uri_rejects_non_base64_and_urls() -> None:
    assert not is_data_uri("data:text/plain,hello")
    assert not is_data_uri("data:text/plain;charset=utf-8,hello")
    assert not is_data_uri("https://example.com/x.png")


def test_data_uri_to_base64() -> None:
    assert data_uri_to_base64("data:image/png;base64,iVBORw0KAAAA") == "iVBORw0KAAAA"
    assert (
        data_uri_to_base64("data:text/html;charset=utf-8;base64,PGh0bWw+") == "PGh0bWw+"
    )
    assert data_uri_to_base64("data:;base64,SGVsbG8=") == "SGVsbG8="
    assert data_uri_to_base64("data:,SGVsbG8=") == "SGVsbG8="


@pytest.mark.parametrize(
    "url,expected",
    [
        (
            "https://bkt.example/evals/data.zip?X-Sig=abc&X-Expires=60",
            "https://bkt.example/evals/data.zip?<redacted>",
        ),
        (
            "https://deploy:token@git.example/assets/data.zip",
            "https://<redacted>@git.example/assets/data.zip",
        ),
        ("https://token@git.example/x", "https://<redacted>@git.example/x"),
        ("https://user:p@ss@git.example/x", "https://<redacted>@git.example/x"),
        (
            "https://files.example/data.zip?token",
            "https://files.example/data.zip?<redacted>",
        ),
        (
            "https://files.example/data.zip#key",
            "https://files.example/data.zip#<redacted>",
        ),
        (
            "http://u:pw@[::1]:8080/f.bin?k=v#frag",
            "http://<redacted>@[::1]:8080/f.bin?<redacted>#<redacted>",
        ),
        ("https://user:pw@:8443/f.bin", "https://<redacted>@:8443/f.bin"),
    ],
)
def test_url_for_display_redacts_userinfo_query_and_fragment(
    url: str, expected: str
) -> None:
    assert url_for_display(url) == expected
    assert url_for_display(expected) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/org/repo/releases/download/v1.2/tool-amd64",
        "https://cdn.example/npm/react@18/index.js",
        "HTTP://Example.COM:8080/Path/",
        "https://files.example/data.zip?",
        "https://:8443/docs/manual",
        "files.example/data.zip",
        "",
    ],
)
def test_url_for_display_returns_other_urls_as_given(url: str) -> None:
    assert url_for_display(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://u:pw@[::1/f?k=v",
        "user:pw@files.example/f.bin",
        "https:/user:pw@files.example/f.bin",
        "https://:8443/user:pw@files.example/f.bin",
        "https://user:p@/w@files.example/f.bin",
        "user:pa?ss@files.example/f.bin",
        "user:pa#ss@files.example/f.bin",
    ],
)
def test_url_for_display_replaces_a_malformed_url_whole(url: str) -> None:
    assert url_for_display(url) == "<redacted>"
