"""Agent Trajectory Interchange Format (ATIF) conversion target."""

import posixpath

from inspect_ai._util._async import run_coroutine
from inspect_ai._util.file import local_path
from inspect_ai.log._shards._walk import check_s3_location

from ._common import output_path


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

    log = local_path(log)
    check_s3_location(log)
    return await convert_atif(log, atif_dir(log, output_dir), overwrite)


def atif_dir(log: str, output_dir: str) -> str:
    """The directory under `output_dir` that a log's ATIF files go to, named from its stem."""
    stem = posixpath.splitext(posixpath.basename(log.replace("\\", "/")))[0]
    return output_path(output_dir, stem)
