"""Where the server keeps records: the ``Backend`` interface and the folder backend."""

import abc
import contextlib
import os
import tempfile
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

    @abc.abstractmethod
    def create(self, store: str, key: str, body: bytes) -> bool:
        """Create the record, durably. False: the key exists."""

    @abc.abstractmethod
    def read(self, store: str, key: str) -> bytes | None:
        """The record's bytes, or None if there is no record at ``key``."""

    @abc.abstractmethod
    def list(self, store: str) -> list[Entry]:
        """Every record in the store, in any order.

        Raises:
           OSError: Part of the store cannot be read. Never a partial list:
              the checker would miss the records left out.
        """


class FolderBackend(Backend):
    """``ROOT/stores/<store>/<key>``: one file per record, with temp files in ``ROOT/tmp``.

    ``os.link`` creates a record only if its key does not exist, so writes of
    one key at once need no lock. Each key segment is a folder or file name.
    A temp file outlives its write only if the server is killed during it;
    such files can be deleted while the server is stopped.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.temp_dir = root / "tmp"

    def store_dir(self, store: str) -> Path:
        return self.root / "stores" / store

    def create(self, store: str, key: str, body: bytes) -> bool:
        """Write and fsync a temp file, link it to the key, then fsync each folder from the key's up to the store's.

        Every ancestor, not only those this write made: two first writes into
        a new folder at once each need its entry on disk before ``201``.
        """
        store_dir = self.store_dir(store)
        path = store_dir / key
        fd, name = tempfile.mkstemp(dir=self.temp_dir)
        temp_path = Path(name)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(temp_path, path)
        except (FileExistsError, NotADirectoryError):
            # NotADirectoryError: a record above the key's parent
            return False
        finally:
            temp_path.unlink(missing_ok=True)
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
            # a valid key with no record can name a folder, or pass through a record
            return None

    def list(self, store: str) -> list[Entry]:
        """Every record; raises ``OSError`` if any folder cannot be read, never a partial list."""
        store_dir = self.store_dir(store)
        return [
            Entry(
                (path := Path(folder, name)).relative_to(store_dir).as_posix(),
                datetime.fromtimestamp(path.stat().st_mtime, timezone.utc),
            )
            for folder, _, names in os.walk(store_dir, onerror=_raise)
            for name in names
        ]


def make_dirs_durable(path: Path, mode: int = 0o777) -> None:
    """``mkdir -p``, then fsync ``path`` and every folder above it, up to the filesystem root.

    Every one, also those that existed: a start stopped between making a
    folder and fsyncing its parent leaves the folder's entry not yet on
    disk, at any level it created. ``path`` is resolved first, so a relative
    one still reaches the filesystem root. An ancestor the server cannot
    open is skipped: a folder it made itself it can open, so an earlier
    start of this server did not leave that one unsynced.
    """
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    path = path.resolve()
    _fsync_dir(path)
    for folder in path.parents:
        with contextlib.suppress(PermissionError):
            _fsync_dir(folder)


def _raise(ex: OSError) -> None:
    raise ex


def _fsync_dir(path: Path) -> None:
    """Make the folder's entries durable. Windows cannot open a folder to fsync it."""
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
