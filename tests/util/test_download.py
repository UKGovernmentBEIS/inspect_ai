"""Tests for inspect_ai._util.download."""

from __future__ import annotations

import hashlib
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Iterator
from unittest.mock import MagicMock, PropertyMock, patch

import httpx
import pytest
from tenacity import RetryError

from inspect_ai._util.constants import HTTP
from inspect_ai._util.download import download, gdrive_download
from inspect_ai._util.error import PrerequisiteError


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip tenacity retry sleeps so retry-exercising tests are fast."""
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _seconds: None)


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class _FakeStream:
    """Drop-in replacement for the context manager returned by httpx.stream."""

    def __init__(
        self,
        status_code: int,
        content: bytes,
        *,
        raise_during_iter: BaseException | None = None,
    ):
        self._response = httpx.Response(
            status_code, request=httpx.Request("GET", "http://test.example")
        )
        self._content = content
        self._raise_during_iter = raise_during_iter

    def __enter__(self) -> _FakeStream:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def __getattr__(self, name: str) -> Any:
        # status, URL and redirect history come from a real response
        return getattr(self._response, name)

    def iter_bytes(self, chunk_size: int | None = None) -> Iterator[bytes]:
        if self._raise_during_iter is not None:
            raise self._raise_during_iter
        size = chunk_size or 1024
        for start in range(0, len(self._content), size):
            yield self._content[start : start + size]


def _stream_factory(*responses: _FakeStream) -> MagicMock:
    """Return a mock for httpx.stream that yields the given responses in order.

    Captures kwargs (headers, follow_redirects) from each call on `mock.calls`.
    """
    iterator = iter(responses)
    mock = MagicMock()
    mock.calls = []

    def stream(method: str, url: str, **kwargs: object) -> _FakeStream:
        mock.calls.append({"method": method, "url": url, **kwargs})
        return next(iterator)

    mock.side_effect = stream
    return mock


def test_skip_when_file_exists_with_matching_checksum(tmp_path: Path) -> None:
    content = b"already cached"
    dest = tmp_path / "cached.bin"
    dest.write_bytes(content)

    stream_mock = _stream_factory()  # no responses; should not be called
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        result = download("http://example.com/x", _sha256(content), dest)

    assert result == dest
    assert dest.read_bytes() == content
    stream_mock.assert_not_called()


def test_redownload_when_file_exists_with_wrong_checksum(tmp_path: Path) -> None:
    correct = b"the real bytes"
    dest = tmp_path / "f.bin"
    dest.write_bytes(b"stale junk")

    stream_mock = _stream_factory(_FakeStream(200, correct))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(correct), dest)

    assert dest.read_bytes() == correct


def test_successful_download_writes_bytes_and_verifies(tmp_path: Path) -> None:
    content = b"hello world" * 100
    dest = tmp_path / "out.bin"

    stream_mock = _stream_factory(_FakeStream(200, content))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        result = download("http://example.com/x", _sha256(content), dest)

    assert result == dest
    assert dest.read_bytes() == content
    assert list(tmp_path.iterdir()) == [dest]


def test_checksum_mismatch_raises_and_cleans_up(tmp_path: Path) -> None:
    content = b"actual bytes"
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(_FakeStream(200, content))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        with pytest.raises(ValueError, match="Checksum mismatch"):
            download("http://example.com/x", "0" * 64, dest)

    assert list(tmp_path.iterdir()) == []


def test_atomic_write_cleans_partial_on_mid_stream_failure(tmp_path: Path) -> None:
    dest = tmp_path / "f.bin"

    # ReadError is retryable; supply enough failures to exhaust retries (5 attempts).
    stream_mock = _stream_factory(
        *[
            _FakeStream(
                200, b"x" * 100, raise_during_iter=httpx.ReadError("connection dropped")
            )
            for _ in range(5)
        ]
    )
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        with pytest.raises(RetryError):
            download("http://example.com/x", _sha256(b""), dest)

    assert list(tmp_path.iterdir()) == []


def test_5xx_retried_then_succeeds(tmp_path: Path) -> None:
    content = b"finally"
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(
        _FakeStream(503, b""),
        _FakeStream(200, content),
    )
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(content), dest)

    assert dest.read_bytes() == content
    assert len(stream_mock.calls) == 2


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_long_download_retried_after_stream_failure(
    tmp_path: Path, error: type[httpx.TransportError]
) -> None:
    content = b"complete download"
    dest = tmp_path / "f.bin"
    stream_mock = _stream_factory(
        _FakeStream(200, b"", raise_during_iter=error("connection interrupted")),
        _FakeStream(200, content),
    )
    with (
        patch("inspect_ai._util.download.httpx.stream", stream_mock),
        patch(
            "tenacity.RetryCallState.seconds_since_start",
            new_callable=PropertyMock,
            return_value=61.0,
        ),
    ):
        download("http://example.com/x", _sha256(content), dest)

    assert dest.read_bytes() == content
    assert len(stream_mock.calls) == 2
    assert list(tmp_path.iterdir()) == [dest]


def test_long_download_stops_after_five_attempts(tmp_path: Path) -> None:
    dest = tmp_path / "f.bin"
    stream_mock = _stream_factory(*[_FakeStream(503, b"") for _ in range(5)])
    with (
        patch("inspect_ai._util.download.httpx.stream", stream_mock),
        patch(
            "tenacity.RetryCallState.seconds_since_start",
            new_callable=PropertyMock,
            return_value=61.0,
        ),
        pytest.raises(RetryError),
    ):
        download("http://example.com/x", _sha256(b""), dest)

    assert len(stream_mock.calls) == 5
    assert list(tmp_path.iterdir()) == []


def test_404_not_retried(tmp_path: Path) -> None:
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(_FakeStream(404, b""))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        with pytest.raises(httpx.HTTPStatusError):
            download("http://example.com/x", "0" * 64, dest)

    assert len(stream_mock.calls) == 1
    assert not dest.exists()


def test_429_retried(tmp_path: Path) -> None:
    content = b"ok"
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(
        _FakeStream(429, b""),
        _FakeStream(200, content),
    )
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(content), dest)

    assert len(stream_mock.calls) == 2


def test_github_618_retried_then_succeeds(tmp_path: Path) -> None:
    content = b"ok"
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(
        _FakeStream(618, b""),
        _FakeStream(200, content),
    )
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(content), dest)

    assert dest.read_bytes() == content
    assert [c["url"] for c in stream_mock.calls] == ["http://example.com/x"] * 2


def test_custom_headers_forwarded(tmp_path: Path) -> None:
    content = b"data"
    dest = tmp_path / "f.bin"
    headers = {"Authorization": "Bearer secret", "X-Custom": "1"}

    stream_mock = _stream_factory(_FakeStream(200, content))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(content), dest, headers=headers)

    assert stream_mock.calls[0]["headers"] == headers


def test_default_timeout_forwarded(tmp_path: Path) -> None:
    content = b"data"
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(_FakeStream(200, content))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(content), dest)

    assert stream_mock.calls[0]["timeout"] == 5.0


def test_custom_timeout_forwarded(tmp_path: Path) -> None:
    content = b"data"
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(_FakeStream(200, content))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(content), dest, timeout=30)

    assert stream_mock.calls[0]["timeout"] == 30


def test_creates_parent_directory(tmp_path: Path) -> None:
    content = b"nested"
    dest = tmp_path / "deep" / "nested" / "f.bin"

    stream_mock = _stream_factory(_FakeStream(200, content))
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", _sha256(content), dest)

    assert dest.read_bytes() == content


def test_gdrive_download_missing_gdown_raises_prerequisite_error(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "g.bin"
    with patch.dict(sys.modules, {"gdown": None}):
        with pytest.raises(PrerequisiteError):
            gdrive_download("file-id", "0" * 64, dest)


def test_gdrive_download_happy_path(tmp_path: Path) -> None:
    content = b"google drive bytes"
    dest = tmp_path / "g.bin"

    fake_gdown = MagicMock()

    def fake_download(*, id: str, output: str, quiet: bool) -> None:
        Path(output).write_bytes(content)

    fake_gdown.download = fake_download

    with patch.dict(sys.modules, {"gdown": fake_gdown}):
        result = gdrive_download("file-id", _sha256(content), dest)

    assert result == dest
    assert dest.read_bytes() == content


def test_gdrive_download_skip_when_checksum_matches(tmp_path: Path) -> None:
    content = b"already there"
    dest = tmp_path / "g.bin"
    dest.write_bytes(content)

    fake_gdown = MagicMock()
    fake_gdown.download = MagicMock(side_effect=AssertionError("should not be called"))

    with patch.dict(sys.modules, {"gdown": fake_gdown}):
        gdrive_download("file-id", _sha256(content), dest)

    fake_gdown.download.assert_not_called()


def test_gdrive_download_checksum_mismatch_cleans_up(tmp_path: Path) -> None:
    dest = tmp_path / "g.bin"

    fake_gdown = MagicMock()

    def fake_download(*, id: str, output: str, quiet: bool) -> None:
        Path(output).write_bytes(b"wrong content")

    fake_gdown.download = fake_download

    with patch.dict(sys.modules, {"gdown": fake_gdown}):
        with pytest.raises(ValueError, match="Checksum mismatch"):
            gdrive_download("file-id", "0" * 64, dest)

    assert list(tmp_path.iterdir()) == []


def test_overlapping_downloads_of_same_dest_both_succeed(tmp_path: Path) -> None:
    content = b"shared artefact" * 100
    dest = tmp_path / "f.bin"
    sha = _sha256(content)

    class _OverlappingStream(_FakeStream):
        """Runs a second, complete download of `dest` partway through this one."""

        def iter_bytes(self, chunk_size: int | None = None) -> Iterator[bytes]:
            chunks = super().iter_bytes(chunk_size)
            yield next(chunks)
            download("http://example.com/x", sha, dest)
            yield from chunks

    stream_mock = _stream_factory(
        _OverlappingStream(200, content), _FakeStream(200, content)
    )
    with patch("inspect_ai._util.download.httpx.stream", stream_mock):
        download("http://example.com/x", sha, dest)

    assert dest.read_bytes() == content
    assert list(tmp_path.iterdir()) == [dest]


def test_overlapping_gdrive_downloads_of_same_dest_both_succeed(
    tmp_path: Path,
) -> None:
    content = b"google drive bytes"
    dest = tmp_path / "g.bin"
    sha = _sha256(content)
    calls = 0

    def fake_download(*, id: str, output: str, quiet: bool) -> None:
        nonlocal calls
        calls += 1
        Path(output).write_bytes(content)
        if calls == 1:
            # Second, complete download of `dest` before the first renames.
            gdrive_download("file-id", sha, dest)

    fake_gdown = MagicMock()
    fake_gdown.download = fake_download

    with patch.dict(sys.modules, {"gdown": fake_gdown}):
        gdrive_download("file-id", sha, dest)

    assert dest.read_bytes() == content
    assert list(tmp_path.iterdir()) == [dest]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.parametrize(
    "umask,expected", [(0o022, 0o644), (0o002, 0o664)], ids=["umask022", "umask002"]
)
def test_download_respects_umask(tmp_path: Path, umask: int, expected: int) -> None:
    content = b"shared cache"
    dest = tmp_path / "f.bin"

    stream_mock = _stream_factory(_FakeStream(200, content))
    previous = os.umask(umask)
    try:
        with patch("inspect_ai._util.download.httpx.stream", stream_mock):
            download("http://example.com/x", _sha256(content), dest)
    finally:
        os.umask(previous)

    assert dest.stat().st_mode & 0o777 == expected


_SECRETS = ("USERSECRET", "QUERYSECRET", "TARGETSECRET")
_SECRET_URL = "https://user:USERSECRET@files.example/data/f.bin?sig=QUERYSECRET"
_SHOWN_URL = "https://<redacted>@files.example/data/f.bin?sig=<redacted>"


def _transport_stream(
    handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[..., Any]:
    """A stand-in for `httpx.stream` that answers real requests from `handler`."""
    return httpx.Client(transport=httpx.MockTransport(handler)).stream


def _assert_no_secrets(text: str) -> None:
    assert not [secret for secret in _SECRETS if secret in text], text


def _error_text(ex: BaseException) -> str:
    return "".join([str(ex), repr(ex), *traceback.format_exception(ex)])


def test_retry_log_omits_url_credentials(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    content = b"ok"
    statuses = iter([503, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses), content=content)

    with (
        patch("inspect_ai._util.download.httpx.stream", _transport_stream(handler)),
        caplog.at_level(HTTP, logger="inspect_ai._util.httpx"),
    ):
        download(_SECRET_URL, _sha256(content), tmp_path / "f.bin")

    retries = [r.getMessage() for r in caplog.records if "retry" in r.getMessage()]
    assert len(retries) == 1
    assert f"download {_SHOWN_URL} connection retry 1" in retries[0]
    # httpx logs the request URL itself at INFO, so check only Inspect's records
    _assert_no_secrets(
        "\n".join(
            r.getMessage() for r in caplog.records if r.name.startswith("inspect_ai")
        )
    )


def test_checksum_mismatch_omits_url_credentials(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"actual bytes")

    with patch("inspect_ai._util.download.httpx.stream", _transport_stream(handler)):
        with pytest.raises(ValueError, match="Checksum mismatch") as excinfo:
            download(_SECRET_URL, "0" * 64, tmp_path / "f.bin")

    assert f"Checksum mismatch for {_SHOWN_URL}: expected" in str(excinfo.value)
    _assert_no_secrets(_error_text(excinfo.value))


def test_status_error_omits_url_credentials(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    with patch("inspect_ai._util.download.httpx.stream", _transport_stream(handler)):
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            download(_SECRET_URL, "0" * 64, tmp_path / "f.bin")

    assert excinfo.value.response.status_code == 403
    assert f"Client error '403 Forbidden' for url '{_SHOWN_URL}'" in str(excinfo.value)
    _assert_no_secrets(_error_text(excinfo.value))


def test_status_error_omits_server_reason_phrase(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        reason = b"No object at " + request.url.raw_path
        return httpx.Response(404, extensions={"reason_phrase": reason})

    with patch("inspect_ai._util.download.httpx.stream", _transport_stream(handler)):
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            download(_SECRET_URL, "0" * 64, tmp_path / "f.bin")

    assert b"QUERYSECRET" in excinfo.value.response.extensions["reason_phrase"]
    assert f"Client error '404 Not Found' for url '{_SHOWN_URL}'" in str(excinfo.value)
    _assert_no_secrets(_error_text(excinfo.value))


def test_status_error_after_exhausted_retries_omits_url_credentials(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    with patch("inspect_ai._util.download.httpx.stream", _transport_stream(handler)):
        with pytest.raises(RetryError) as excinfo:
            download(_SECRET_URL, "0" * 64, tmp_path / "f.bin")

    # the status error is chained, so its message is in the traceback
    text = _error_text(excinfo.value)
    assert f"Server error '503 Service Unavailable' for url '{_SHOWN_URL}'" in text
    _assert_no_secrets(text)


@pytest.mark.parametrize(
    "location,target",
    [
        (
            "https://u:TARGETSECRET@cdn.example:8443/x/f.bin?jwt=TARGETSECRET&v=2",
            "https://<redacted>@cdn.example:8443/x/f.bin?jwt=<redacted>&v=2",
        ),
        (
            "/x/f.bin?sig=TARGETSECRET",
            "https://<redacted>@files.example/x/f.bin?sig=<redacted>",
        ),
    ],
)
def test_status_error_after_redirect_omits_target_url_credentials(
    tmp_path: Path, location: str, target: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/data/f.bin":
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(403)

    with patch("inspect_ai._util.download.httpx.stream", _transport_stream(handler)):
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            download(_SECRET_URL, "0" * 64, tmp_path / "f.bin")

    assert f"for url '{_SHOWN_URL}' (redirected to {target})\n" in str(excinfo.value)
    _assert_no_secrets(_error_text(excinfo.value))


def test_status_error_for_url_without_credentials_keeps_httpx_wording(
    tmp_path: Path,
) -> None:
    url = "https://files.example/data/f.bin"
    with pytest.raises(httpx.HTTPStatusError) as expected:
        httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with patch("inspect_ai._util.download.httpx.stream", _transport_stream(handler)):
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            download(url, "0" * 64, tmp_path / "f.bin")

    assert str(excinfo.value) == str(expected.value)
