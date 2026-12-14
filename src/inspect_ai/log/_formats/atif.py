"""Agent Trajectory Interchange Format (ATIF) conversion target."""

import posixpath

from inspect_ai._util._async import run_coroutine
from inspect_ai.log._log import EvalLog

from ._common import UnsupportedLogStatus, resolve_output_dir

_ATIF_STATUSES = ("success", "error", "cancelled")


def write_atif(
    log: str,
    output_dir: str,
    overwrite: bool = False,
) -> list[str]:
    """Write ATIF files for a log file. Returns the paths written.

    Writes one trajectory file per sample and epoch, named by sample uuid, to
    a directory under `output_dir` named from the log file's stem, with images
    held inline in the log in an `images/` directory beside them.

    Args:
        log: Log file to convert. It must have `success`, `error` or `cancelled` status.
        output_dir: Directory to write to (local path or fsspec URL).
        overwrite: Replace files that exist (by default an existing file raises).

    Returns:
        The paths written.
    """
    return run_coroutine(write_atif_async(log, output_dir, overwrite))


async def write_atif_async(
    log: str,
    output_dir: str,
    overwrite: bool = False,
) -> list[str]:
    """`write_atif()` for use on an event loop."""
    stem = posixpath.splitext(posixpath.basename(log.replace("\\", "/")))[0]
    return await write_atif_log(
        log, f"{resolve_output_dir(output_dir)}/{stem}", overwrite
    )


async def write_atif_log(log: str, log_dir: str, overwrite: bool) -> list[str]:
    """Write a log's ATIF files into `log_dir`."""
    from ._atif_mapping import convert_atif

    return await convert_atif(log, log_dir, overwrite)


def check_atif_status(header: EvalLog, log: str) -> None:
    """Raise unless the log has `success`, `error` or `cancelled` status."""
    if header.status not in _ATIF_STATUSES:
        raise UnsupportedLogStatus(
            f"Log {log} has status '{header.status}': ATIF converts only "
            "'success', 'error' and 'cancelled' logs."
        )
