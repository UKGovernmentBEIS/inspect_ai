"""`inspect log tamper-store serve`: the folder server."""

from collections.abc import Sequence
from pathlib import Path

from inspect_ai._util.error import PrerequisiteError

from ._app import create_app
from ._backend import FolderBackend, make_dirs_durable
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

    Raises:
       PrerequisiteError: The token file is not valid.
    """
    import uvicorn

    try:
        tokens = read_tokens(tokens_file)
        app = create_app(FolderBackend(root), tokens, max_record_bytes)
    except (OSError, ValueError) as ex:
        raise PrerequisiteError(
            f"Cannot read the token file {tokens_file}: {ex}"
        ) from ex

    make_dirs_durable(root, mode=0o700)
    prepare_root(root, tokens)
    uvicorn.run(
        app,
        host=host,
        port=port,
        ssl_keyfile=ssl_keyfile,
        ssl_certfile=ssl_certfile,
        workers=1,  # one process owns ROOT; WEB_CONCURRENCY would ask for more
    )


def prepare_root(root: Path, tokens: Sequence[Token]) -> FolderBackend:
    """Create ``ROOT/tmp`` and each store's folder, if missing; the store folders durably."""
    backend = FolderBackend(root)
    backend.temp_dir.mkdir(parents=True, exist_ok=True)
    for store in {t.store for t in tokens}:
        make_dirs_durable(backend.store_dir(store))
    return backend
