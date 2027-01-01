"""`inspect log tamper-store serve`: run an HTTP tamper-evident store over a folder."""

from pathlib import Path

import click


@click.group("tamper-store")
def tamper_store_command() -> None:
    """Run an HTTP tamper-evident store."""
    return None


@tamper_store_command.command("serve")
@click.argument("root", type=click.Path(file_okay=False, path_type=Path), required=True)
@click.option(
    "--tokens",
    "tokens_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help='Token file: a JSON list of {"name", "token", "role", "store"}, role '
    '"append" (eval hosts) or "read" (the checker). Read once at start.',
)
@click.option("--host", type=str, default="127.0.0.1", help="Address to listen on.")
@click.option("--port", type=int, default=7577, help="Port to listen on.")
@click.option(
    "--max-record-bytes",
    type=click.IntRange(min=1),
    default=None,
    help="Largest record a write may send (default 64 MiB).",
)
@click.option("--ssl-keyfile", type=str, default=None, help="TLS key file, for https.")
@click.option(
    "--ssl-certfile", type=str, default=None, help="TLS certificate file, for https."
)
def serve_command(
    root: Path,
    tokens_file: Path,
    host: str,
    port: int,
    max_record_bytes: int | None,
    ssl_keyfile: str | None,
    ssl_certfile: str | None,
) -> None:
    """Serve tamper-evident stores from ROOT, one folder per store.

    Eval hosts use http(s)://HOST:PORT/<store> as their --tamper-evident-store,
    with an append token in INSPECT_TAMPER_EVIDENT_TOKEN; the checker uses the
    same URL as --store, with a read token. Records are kept in
    ROOT/stores/<store>/. Run one server per ROOT. Temp files that a killed
    server leaves in ROOT/tmp can be deleted while it is stopped.
    """
    from inspect_ai.log._tamper_evident._server._app import DEFAULT_MAX_RECORD_BYTES
    from inspect_ai.log._tamper_evident._server._serve import serve

    serve(
        root,
        tokens_file,
        host=host,
        port=port,
        max_record_bytes=max_record_bytes or DEFAULT_MAX_RECORD_BYTES,
        ssl_keyfile=ssl_keyfile,
        ssl_certfile=ssl_certfile,
    )
