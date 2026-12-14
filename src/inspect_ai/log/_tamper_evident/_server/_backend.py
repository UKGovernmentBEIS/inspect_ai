"""Where the server keeps records: the ``Backend`` interface and the folder backend."""

import abc
import errno
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple


class Entry(NamedTuple):
    """One record in a store's listing."""

    key: str
    arrival: datetime
    """When the record was created, set by the backend."""


class Backend(abc.ABC):
    """Keeps each store's records. Every write creates a record; none replaces one.

    The app has checked the token, the store name and the key before it
    calls a method, so a backend needs no checks of its own. Methods are
    synchronous and run in worker threads, at the same time.
    """

    temp_dir: Path
    """A local folder that the app streams each request body into before ``create``."""

    @abc.abstractmethod
    def create(self, store: str, key: str, temp_path: Path) -> bool:
        """Create the record from the file at ``temp_path``, durably. False: the key exists.

        The app removes ``temp_path`` afterwards.

        Raises:
           ValueError: The backend can never store this key (the app answers
              ``400``, which the client does not retry).
        """

    @abc.abstractmethod
    def read(self, store: str, key: str) -> bytes | None:
        """The record's bytes, or None if there is no record at ``key``."""

    @abc.abstractmethod
    def list(self, store: str) -> list[Entry]:
        """Every record in the store, in any order."""


class FolderBackend(Backend):
    """``ROOT/stores/<store>/<key>``: one file per record, with temp files in ``ROOT/tmp``.

    ``os.link`` creates a record only if its key does not exist, so writes of
    one key at once need no lock. Each key segment is a folder or file name.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.temp_dir = root / "tmp"

    def store_dir(self, store: str) -> Path:
        return self.root / "stores" / store

    def create(self, store: str, key: str, temp_path: Path) -> bool:
        """Link the temp file to the key, then fsync each folder from the key's up to the store's.

        Every ancestor, not only those this write made: two first writes into
        a new folder at once each need its entry on disk before ``201``.
        """
        store_dir = self.store_dir(store)
        path = store_dir / key
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(temp_path, path)
        except (FileExistsError, NotADirectoryError):
            # the key, or a folder or record on its path, exists
            return False
        except OSError as ex:
            if ex.errno == errno.ENAMETOOLONG:
                raise ValueError(
                    "A key segment is longer than the server's filesystem allows."
                ) from ex
            raise
        folder = path.parent
        while True:
            _fsync_dir(folder)
            if folder == store_dir:
                return True
            folder = folder.parent

    def read(self, store: str, key: str) -> bytes | None:
        path = self.store_dir(store) / key
        try:
            return path.read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None

    def list(self, store: str) -> list[Entry]:
        store_dir = self.store_dir(store)
        return [
            Entry(
                (path := Path(folder, name)).relative_to(store_dir).as_posix(),
                datetime.fromtimestamp(path.stat().st_mtime, timezone.utc),
            )
            for folder, _, names in os.walk(store_dir)
            for name in names
        ]


def _fsync_dir(path: Path) -> None:
    """Make the folder's entries durable. Windows cannot open a folder to fsync it."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
