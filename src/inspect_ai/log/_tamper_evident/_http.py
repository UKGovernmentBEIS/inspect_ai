"""The tamper-evident store over HTTP: a server that only creates records, never replaces them.

Tamper-evident logs. See design/tamper-evident-logs-findings.md. The server
is `inspect log tamper-store serve` (``_server``), or a relay built on its
``create_app``.
"""

import ipaddress
import os
import random
import re
import ssl
import time
from functools import cached_property
from typing import Any, NamedTuple
from urllib.parse import SplitResult, urlsplit

import httpx
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter, ValidationError

from ._store import RecordVersion, TamperEvidentStore, TamperEvidentStoreError

TOKEN_ENV = "INSPECT_TAMPER_EVIDENT_TOKEN"
"""The bearer token: an append token on the eval host, a read token for the checker."""

TOKEN_CHARS = re.compile(r"[A-Za-z0-9._~+/=-]+")
"""The characters of a bearer token (RFC 6750 ``b64token``)."""

STORE_NAME = re.compile(r"[a-z0-9_-]+")
"""A store name: the URL's one path segment, and a folder on the server.

Lowercase only, so two names never share a folder on a case-insensitive
filesystem.
"""

HTTP_MAX_ATTEMPTS = 8
"""Attempts per request on a network error, a timeout or a 5xx."""

HTTP_DEADLINE = 600.0
"""Seconds from the first attempt after which no attempt or wait starts.

Not a hard bound: an attempt that starts before it can end after it, by up
to its timeouts.
"""

_BACKOFF_BASE = 0.5
_BACKOFF_MAX = 20.0

_RETRIED = httpx.TransportError

_JITTER = random.Random()
"""Backoff jitter, apart from the module RNG that evals may seed and use."""


def http_client(url: str, token: str) -> httpx.Client:
    """An httpx client for the store's server, with the token on every request.

    No redirects (a ``3xx`` fails). For a loopback host the environment's
    proxy settings are ignored, so no proxy sees the token;
    ``SSL_CERT_FILE`` and ``SSL_CERT_DIR`` still apply.
    """
    return httpx.Client(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(60.0, connect=10.0),
        follow_redirects=False,
        verify=httpx.create_ssl_context(),
        trust_env=not _is_loopback(httpx.URL(url).host),
    )


def _is_loopback(host: str) -> bool:
    """Whether ``host`` (as httpx parsed it: lowercase, no brackets) is loopback."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        name = host.removesuffix(".")
        return name == "localhost" or name.endswith(".localhost")
    # an IPv4-mapped address: ``is_loopback`` differs across Python versions
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    return (mapped or ip).is_loopback


def _wait_to_retry(attempt: int, deadline: float) -> bool:
    """Sleep before another attempt; False if there is none (the last attempt, or no time left)."""
    if attempt >= HTTP_MAX_ATTEMPTS:
        return False
    wait = _JITTER.uniform(0, min(_BACKOFF_MAX, _BACKOFF_BASE * 2**attempt))
    if time.monotonic() + wait >= deadline:
        return False
    time.sleep(wait)
    return time.monotonic() < deadline


def _is_cert_failure(ex: BaseException) -> bool:
    """Whether ``ex`` came from a failed certificate check: not retried, since another attempt fails the same way."""
    seen: set[int] = set()
    cause: BaseException | None = ex
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False


def _url_problem(url: str, parts: SplitResult) -> str | None:
    """What makes ``url`` not a store URL (None: nothing). Never quotes the URL: it may hold a credential."""
    if parts.scheme not in ("http", "https"):
        return "the scheme must be http or https"
    if parts.username is not None or parts.password is not None:
        return "it must not have a user name or password"
    if "?" in url or "#" in url:
        return "it must not have a query or fragment"
    if not parts.hostname:
        return "it has no host"
    if not parts.netloc.isascii() or any(
        c.isspace() or c in "\\%" for c in parts.netloc
    ):
        # each can send a request to a proxy despite NO_PROXY or loopback
        return (
            "the host must be ASCII with no whitespace, '\\' or '%' "
            "(use the punycode xn-- form of an international name)"
        )
    try:
        port = parts.port
    except ValueError:
        port = 0
    if port == 0 or parts.netloc.endswith(":"):
        # an empty or zero port would go to the scheme's default port
        return "the port must be a number from 1 to 65535"
    if not STORE_NAME.fullmatch(parts.path.removeprefix("/")):
        return (
            "the store name must be one path segment of lowercase letters, "
            "digits, '_' and '-'"
        )
    return None


class HttpStore(TamperEvidentStore):
    """``http(s)://host[:port]/<store>``: a server whose only write creates a record that does not exist.

    The token is ``token`` or, when None, ``INSPECT_TAMPER_EVIDENT_TOKEN``,
    read when the client is built on first use.
    """

    def __init__(self, url: str, token: str | None = None) -> None:
        super().__init__(url)
        url_format = "Tamper-evident store URL must be http(s)://host[:port]/<store>"
        try:
            parts = urlsplit(url)
            base = f"{parts.scheme}://{parts.netloc}/v1/stores/{parts.path.removeprefix('/')}"
            httpx.URL(url)
            _ = httpx.URL(base).host  # an xn-- host is decoded only on this read
        except (ValueError, httpx.InvalidURL):
            # never the parser's message: it may quote the URL's credentials
            raise ValueError(f"{url_format}: it cannot be parsed.") from None
        problem = _url_problem(url, parts)
        if problem is not None:
            raise ValueError(f"{url_format}: {problem}.")
        self._base = base
        self._token = token

    @cached_property
    def _client(self) -> httpx.Client:
        """Built on first use, in a put's worker thread."""
        token = self._token if self._token is not None else os.environ.get(TOKEN_ENV)
        if not token:
            raise TamperEvidentStoreError(
                f"The tamper-evident store needs a token in {TOKEN_ENV}."
            )
        if not TOKEN_CHARS.fullmatch(token):
            raise TamperEvidentStoreError(
                f"The tamper-evident store token has characters a bearer token "
                f"cannot have (allowed: letters, digits and ._~+/=-). Check "
                f"{TOKEN_ENV} for a trailing newline or space."
            )
        return http_client(self._base, token)

    def _request(
        self, method: str, path: str, read_body: bool = False, **kwargs: Any
    ) -> "_Response":
        """``method`` with retries on a network error, a timeout or a 5xx.

        At most ``HTTP_MAX_ATTEMPTS`` attempts, with exponential backoff and
        jitter. No attempt or wait starts after ``HTTP_DEADLINE`` seconds, but
        an attempt that starts before it can end after it, by up to its
        timeouts. A ``4xx`` is not retried.

        The status decides once the headers arrive. The body is read only for
        a ``200`` when ``read_body``; any other response is closed unread, so
        a body cut off after a ``201`` or a refusal does not repeat the request.

        Raises:
           TamperEvidentStoreError: A transport failure, after any retries. Its
              message names only the request and the exception class: httpx
              messages can quote what the server sent.
        """
        deadline = time.monotonic() + HTTP_DEADLINE
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._client.send(
                    self._client.build_request(
                        method, f"{self._base}/{path}", **kwargs
                    ),
                    stream=True,
                )
                try:
                    if read_body and response.status_code == 200:
                        response.read()
                finally:
                    response.close()
            except httpx.HTTPError as ex:
                cert_failure = _is_cert_failure(ex)
                if cert_failure or not (
                    isinstance(ex, _RETRIED) and _wait_to_retry(attempt, deadline)
                ):
                    hint = (
                        " The certificate verification failed: check SSL_CERT_FILE "
                        "or the server's certificate."
                        if cert_failure
                        else ""
                    )
                    raise TamperEvidentStoreError(
                        f"Tamper-evident store request {method} {path} failed: "
                        f"{type(ex).__name__}.{hint}"
                    ) from None
            else:
                if response.status_code < 500 or not _wait_to_retry(attempt, deadline):
                    return _Response(response, attempt)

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
        r = self._request("GET", "keys", read_body=True)
        if r.status != 200:
            raise TamperEvidentStoreError(
                f"Tamper-evident store listing failed: {r.describe()}"
            )
        try:
            listed = _LISTING.validate_json(r.response.content)
        except ValidationError:
            raise TamperEvidentStoreError(
                "Tamper-evident store listing is not a JSON array of keys and arrival times."
            ) from None
        return [RecordVersion(entry.key, None, entry.arrival) for entry in listed]

    def read(self, key: str, version: str | None) -> bytes:
        """The record's bytes. ``version`` is always None: ``versions()`` lists none."""
        r = self._request("GET", "records", read_body=True, params={"key": key})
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
        """The status and its standard phrase, never anything the server sent.

        A record's body holds the nonce, and a server's or gateway's error
        body or reason phrase can echo the request, token included.
        """
        phrase = httpx.codes.get_reason_phrase(self.status)
        return f"HTTP {self.status}" + (f" ({phrase})" if phrase else "")


class ListedKey(BaseModel):
    """One record in a store's listing, as the server sends it and the client reads it."""

    key: str = Field(description="The record's key.")
    arrival: AwareDatetime = Field(
        description="When the server stored the record: an RFC 3339 time with "
        "an offset, for example `2026-01-31T12:00:00Z`."
    )


_LISTING = TypeAdapter(list[ListedKey])
