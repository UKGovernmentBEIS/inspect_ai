"""The tamper-evident store over HTTP: a server that only creates records, never replaces them.

Tamper-evident logs. See design/tamper-evident-logs-findings.md. The server
is `inspect log tamper-store serve` (``_server``), or a relay built on its
``create_app``.
"""

import ipaddress
import os
import random
import re
import time
from datetime import datetime
from functools import cached_property
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import httpx

from ._store import RecordVersion, TamperEvidentStore, TamperEvidentStoreError

TOKEN_ENV = "INSPECT_TAMPER_EVIDENT_TOKEN"
"""The bearer token: an append token on the eval host, a read token for the checker."""

STORE_NAME = re.compile(r"[A-Za-z0-9_-]+")
"""A store name: the URL's one path segment, and a folder on the server."""

HTTP_MAX_ATTEMPTS = 8
"""Attempts per request on a network error, a timeout or a 5xx."""

HTTP_DEADLINE = 600.0
"""Seconds from the first attempt after which no further attempt starts."""

_BACKOFF_BASE = 0.5
_BACKOFF_MAX = 20.0

_RETRIED = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


def http_client(url: str, token: str) -> httpx.Client:
    """An httpx client for the store's server, with the token on every request.

    No redirects (a ``3xx`` fails). For a loopback host the environment's
    proxy settings are ignored, so no proxy sees the token.
    """
    return httpx.Client(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(60.0, connect=10.0),
        follow_redirects=False,
        trust_env=not _is_loopback(urlsplit(url).hostname or ""),
    )


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class HttpStore(TamperEvidentStore):
    """``http(s)://host[:port]/<store>``: a server whose only write creates a record that does not exist.

    The token is ``token`` or, when None, ``INSPECT_TAMPER_EVIDENT_TOKEN``,
    read when the client is built on first use.
    """

    def __init__(self, url: str, token: str | None = None) -> None:
        super().__init__(url)
        parts = urlsplit(url)
        store = parts.path.removeprefix("/")
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or "?" in url
            or "#" in url
            or not STORE_NAME.fullmatch(store)
        ):
            raise ValueError(
                "Tamper-evident store URL must be http(s)://host[:port]/<store>, "
                f"with a store name of letters, digits, '_' and '-': {url!r}"
            )
        self.store = store
        self._base = f"{parts.scheme}://{parts.netloc}/v1/stores/{store}"
        self._token = token

    @cached_property
    def _client(self) -> httpx.Client:
        """Built on first use, in a put's worker thread."""
        token = self._token if self._token is not None else os.environ.get(TOKEN_ENV)
        if not token:
            raise TamperEvidentStoreError(
                f"The tamper-evident store {self.url} needs a token in {TOKEN_ENV}."
            )
        return http_client(self.url, token)

    def _request(self, method: str, path: str, **kwargs: Any) -> "_Response":
        """``method`` with retries on a network error, a timeout or a 5xx.

        At most ``HTTP_MAX_ATTEMPTS`` attempts, with exponential backoff and
        jitter, and none started after ``HTTP_DEADLINE`` seconds. A ``4xx``
        is not retried.
        """
        deadline = time.monotonic() + HTTP_DEADLINE
        attempt = 0
        while True:
            attempt += 1
            wait = random.uniform(0, min(_BACKOFF_MAX, _BACKOFF_BASE * 2**attempt))
            last = attempt >= HTTP_MAX_ATTEMPTS
            try:
                response = self._client.request(
                    method, f"{self._base}/{path}", **kwargs
                )
            except _RETRIED:
                if last or time.monotonic() + wait > deadline:
                    raise
            else:
                if (
                    response.status_code < 500
                    or last
                    or time.monotonic() + wait > deadline
                ):
                    return _Response(response, attempt)
            time.sleep(wait)

    def write(self, key: str, body: bytes) -> None:
        """Create the record: ``201``. Any ``409`` fails, also one after a retry.

        The host cannot read the store to tell its own write whose reply was
        lost from a record another writer created first.
        """
        r = self._request(
            "PUT",
            "records",
            params={"key": key},
            content=body,
            headers={"Content-Type": "application/octet-stream"},
        )
        if r.status == 201:
            return
        lost_reply = (
            " The record may be this eval's own earlier write whose reply was lost."
            if r.status == 409 and r.attempts > 1
            else ""
        )
        raise TamperEvidentStoreError(
            f"Tamper-evident store refused record '{key}': {r.describe()}.{lost_reply}"
        )

    def probe_append_only(self, key: str, body: bytes) -> None:
        """Try the same write again (``409``), a read (``403``) and a delete (``403`` or ``405``)."""

        def refused(
            action: str, statuses: set[int], method: str, **kwargs: Any
        ) -> None:
            r = self._request(method, "records", params={"key": key}, **kwargs)
            if r.status not in statuses:
                raise TamperEvidentStoreError(
                    f"Tamper-evident store check: {action} got {r.describe()}, "
                    f"expected {sorted(statuses)}"
                )

        refused("write again", {409}, "PUT", content=body)
        refused("read", {403}, "GET")
        refused("delete", {403, 405}, "DELETE")

    def setup_problems(self) -> list[str]:
        """None: the server has no settings that the checker can read."""
        return []

    def versions(self) -> list[RecordVersion]:
        """Every key in the store, each with no version: a key's value never changes."""
        r = self._request("GET", "keys")
        if r.status != 200:
            raise TamperEvidentStoreError(
                f"Tamper-evident store listing failed: {r.describe()}"
            )
        return [
            RecordVersion(entry["key"], None, datetime.fromisoformat(entry["arrival"]))
            for entry in r.response.json()
        ]

    def read(self, key: str, version: str | None) -> bytes:
        """The record's bytes. ``version`` is always None: ``versions()`` lists none."""
        r = self._request("GET", "records", params={"key": key})
        if r.status != 200:
            raise TamperEvidentStoreError(
                f"Tamper-evident store read of '{key}' failed: {r.describe()}"
            )
        return r.response.content


class _Response(NamedTuple):
    response: httpx.Response
    attempts: int

    @property
    def status(self) -> int:
        return self.response.status_code

    def describe(self) -> str:
        """The status, with the server's message for an error; never a record's body."""
        detail = self.response.text[:200].strip() if self.status >= 400 else ""
        return f"HTTP {self.status}" + (f" ({detail})" if detail else "")
