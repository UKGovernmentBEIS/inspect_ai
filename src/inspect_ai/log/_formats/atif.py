"""Agent Trajectory Interchange Format (ATIF) conversion target."""

import ntpath
import posixpath
import sys

from inspect_ai._util._async import run_coroutine
from inspect_ai._util.file import url_protocol

from ._common import output_path, source_path

_WINDOWS = sys.platform == "win32"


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
    from ._atif_mapping import convert_atif

    log = source_path(log)
    return await convert_atif(log, atif_dir(log, output_dir), overwrite)


def atif_dir(log: str, output_dir: str) -> str:
    """The directory under `output_dir` that a log's ATIF files go to, named from its stem.

    Raises:
        ValueError: On Windows, a local `output_dir` (a path, `file://` or
            `local://`) and a stem with a drive
            (`D:run`, from a remote log name): the join would place the
            directory on that drive, outside `output_dir`.
    """
    stem = posixpath.splitext(posixpath.basename(log.replace("\\", "/")))[0]
    if _WINDOWS and _local(output_dir) and ntpath.splitdrive(stem)[0]:
        raise ValueError(
            f"Log {log} has a file name with a drive, {stem!r}, which Windows "
            f"would join outside {output_dir}: rename it."
        )
    return output_path(output_dir, stem)


def _local(output_dir: str) -> bool:
    """`output_dir` is a local path or URL, which `output_path()` joins natively."""
    return url_protocol(output_dir) in (None, "file", "local")
