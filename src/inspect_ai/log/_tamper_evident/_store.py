"""The tamper-evident store: the interface each provider implements.

Tamper-evident logs. See design/tamper-evident-logs-findings.md. A provider
is one subclass of ``TamperEvidentStore`` and one ``case`` in ``store_from_url``.
"""

import abc
from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple
from urllib.parse import quote, urlparse

import anyio.to_thread

from inspect_ai.log._transcript import suppress_events


class TamperEvidentStoreError(Exception):
    """A write to the tamper-evident store failed, or the store is set up wrong.

    Stops the eval: the sample cannot continue past a boundary whose write
    the store did not confirm.
    """


class RecordVersion(NamedTuple):
    """One entry of the store's listing."""

    key: str
    """Relative to the store URL, for example ``<eval-id>/start``."""
    version: str | None
    """Pins the listed value. None only where a key's value never changes."""
    arrival: datetime
    """Set by the store, not by the writer."""
    deleted: bool = False
    """Records a delete; has no body."""


class TamperEvidentStore(abc.ABC):
    """A store that keeps every record an eval adds, with what the checker reads.

    The eval host may add records, and must not read, overwrite or delete
    them. The checker reads, from outside the eval. Methods are
    synchronous: the writer runs them in worker threads, at the same time
    from many samples, so ``write`` must be thread safe.

    The constructor only parses the URL: no client, no network I/O.
    """

    def __init__(self, url: str) -> None:
        self.url = url

    @abc.abstractmethod
    def write(self, key: str, body: bytes) -> None:
        """Create the record. Raise on any failure, also when the key exists."""

    @abc.abstractmethod
    def probe_append_only(self, key: str, body: bytes) -> None:
        """After the start record at ``key``, try what the store must refuse.

        A conditional overwrite of the record (only if absent) must be
        refused, and a read and a delete of it must be denied. The probe does
        not try an overwrite without the condition: a second version written
        that way is reported by the checker afterwards, since every version
        is kept. Raise on a wrong setup. This finds setup mistakes; it is not
        a security check (a compromised host can report anything).
        """

    @abc.abstractmethod
    def setup_problems(self) -> list[str]:
        """One message per problem with the store's settings, and one per setting it cannot read (empty: none)."""

    @abc.abstractmethod
    def versions(self) -> list[RecordVersion]:
        """Every entry under the URL. Each key's non-deleted versions are oldest first."""

    @abc.abstractmethod
    def read(self, key: str, version: str | None) -> bytes:
        """The value pinned by ``version``, or the current value when None.

        Raise on any failure: the checker stops.
        """


async def put(store: TamperEvidentStore, key: str, body: bytes) -> None:
    """``store.write`` in a worker thread.

    Any error becomes ``TamperEvidentStoreError``, which stops the sample with no
    sample retry. Each provider retries in its own SDK.
    """
    await _fail_closed(store.write, key, body)


async def put_start_and_check(store: TamperEvidentStore, key: str, body: bytes) -> None:
    """``put`` the start record, then ``store.probe_append_only`` in a worker thread."""
    await put(store, key, body)
    await _fail_closed(store.probe_append_only, key, body)


async def _fail_closed(
    action: Callable[[str, bytes], None], key: str, body: bytes
) -> None:
    """Run ``action`` in a worker thread, inside ``suppress_events()``.

    A warning that a library logs in the worker thread would otherwise be
    recorded as an event that skips the sample buffer, so the store would
    not have it.
    """
    try:
        with suppress_events():
            await anyio.to_thread.run_sync(action, key, body)
    except TamperEvidentStoreError:
        raise
    except Exception as ex:
        raise TamperEvidentStoreError(
            f"Tamper-evident store failed for '{key}': {ex}"
        ) from ex


def store_from_url(url: str) -> TamperEvidentStore:
    """The provider for the URL's scheme.

    Raises:
       ValueError: No provider has the scheme, or the URL is not valid for it.
    """
    try:
        scheme = urlparse(url).scheme
    except ValueError:
        # never the URL or the parser's message: either may hold a credential
        raise ValueError("The tamper-evident store URL cannot be parsed.") from None
    match scheme:
        case "s3":
            from ._s3 import S3Store

            return S3Store(url)
        case "http" | "https":
            from ._http import HttpStore

            return HttpStore(url)
        case scheme:
            raise ValueError(f"No tamper-evident store for '{scheme}://'.")


def url_path(url: str) -> str:
    """The URL's text after its location, without outer slashes (on S3, the key prefix).

    Taken as is, so ``?`` and ``#`` are part of it.
    """
    return url.partition("://")[2].partition("/")[2].strip("/")


def sample_key_part(sample_id: str | int, epoch: int) -> str:
    """``<sample-id>.<epoch>`` with the sample id URL-encoded."""
    return f"{quote(str(sample_id), safe='')}.{epoch}"
