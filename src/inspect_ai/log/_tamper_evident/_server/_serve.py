"""`inspect log tamper-store serve`: the folder server."""

import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import IO

from inspect_ai._util.error import PrerequisiteError

from ._app import create_app
from ._backend import FolderBackend
from ._tokens import Token, read_tokens


def serve(
    root: Path,
    tokens_file: Path,
    host: str,
    port: int,
    max_record_bytes: int,
    ssl_keyfile: str | None = None,
    ssl_certfile: str | None = None,
) -> None:
    """Serve the stores in ``root`` until stopped.

    Takes an exclusive lock on ``ROOT/lock`` (a second serve on the root
    exits) before ``prepare_root`` empties ``ROOT/tmp``, so only this
    process owns the temp files it removes.

    Raises:
       PrerequisiteError: The token file is not valid, or another serve
          holds the root.
    """
    import uvicorn

    try:
        tokens = read_tokens(tokens_file)
    except (OSError, ValueError) as ex:
        raise PrerequisiteError(
            f"Cannot read the token file {tokens_file}: {ex}"
        ) from ex

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = open(root / "lock", "a")
    if not _try_lock(lock):
        lock.close()
        raise PrerequisiteError(f"Another tamper-store server is serving {root}.")

    try:
        uvicorn.run(
            create_app(prepare_root(root, tokens), tokens, max_record_bytes),
            host=host,
            port=port,
            ssl_keyfile=ssl_keyfile,
            ssl_certfile=ssl_certfile,
        )
    finally:
        lock.close()


def prepare_root(root: Path, tokens: Sequence[Token]) -> FolderBackend:
    """Empty ``ROOT/tmp`` and create each store's folder. Only the process that serves the root may call it."""
    backend = FolderBackend(root)
    shutil.rmtree(backend.temp_dir, ignore_errors=True)
    backend.temp_dir.mkdir(parents=True)
    for store in {t.store for t in tokens}:
        backend.store_dir(store).mkdir(parents=True, exist_ok=True)
    return backend


def _try_lock(f: IO[str]) -> bool:
    """An exclusive lock on the open file, held until it is closed. False: another process holds it."""
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True
