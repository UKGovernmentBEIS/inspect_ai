"""Reading a log and writing files for the `eee` and `atif` conversions."""

import io
import json
import math
import os
import shutil
from collections.abc import AsyncIterator
from typing import Any, BinaryIO

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem, is_s3_filename
from inspect_ai._util.error import WriteConflictError
from inspect_ai._util.file import filesystem, url_protocol
from inspect_ai.log._file import (
    read_eval_log_async,
    read_eval_log_sample_async,
    resolve_local_path,
)
from inspect_ai.log._log import EvalSample
from inspect_ai.log._recorders.create import recorder_type_for_location
from inspect_ai.log._shards._walk import check_s3_location


class UnsupportedLogStatus(ValueError):
    """A log's status is one the target cannot convert; raised before any write."""


def output_path(output_dir: str, path: str) -> str:
    """`path` under `output_dir`, which keeps its root and scheme (`/`, `memory://`).

    A local directory is joined natively (on POSIX a trailing backslash is part
    of its name); a URL is joined with `/`.

    Raises:
        ValueError: The result is an S3 URL whose key S3 would read as another
            (see `check_s3_location()`).
    """
    output_dir = resolve_local_path(output_dir)
    if url_protocol(output_dir) is None:
        return os.path.join(output_dir, path)
    separator = "" if output_dir.endswith("/") else "/"
    joined = f"{output_dir}{separator}{path}"
    check_s3_location(joined)
    return joined


async def log_samples(log: str, fs: AsyncFilesystem) -> AsyncIterator[EvalSample]:
    """A log's samples, with their attachments resolved in full.

    An `.eval` log is read one sample at a time, over the samples stored in
    it (not `dataset.sample_ids`). A `.json` log is read whole.
    """
    if log.endswith(".json"):
        full = await read_eval_log_async(log, resolve_attachments="full")
        for sample in full.samples or []:
            yield sample
        return

    reader = AsyncZipReader(fs, log)
    for key in await recorder_type_for_location(log).read_log_sample_keys(log):
        yield await read_eval_log_sample_async(
            log,
            id=key.sample_id,
            epoch=key.epoch,
            resolve_attachments="full",
            reader=reader,
        )


def json_string(value: Any) -> str:
    """A string as is; any other value JSON-encoded."""
    return value if isinstance(value, str) else json.dumps(value, default=str)


def finite(value: float | None) -> float | None:
    """`value` when it is finite; else None."""
    return value if value is not None and math.isfinite(value) else None


async def check_writable(
    fs: AsyncFilesystem, paths: list[str], overwrite: bool
) -> None:
    """Raise `FileExistsError` for the first of `paths` that exists, unless `overwrite`.

    Fails a conversion before it writes anything; `write_output()` still
    refuses a file that another conversion creates after this check.
    """
    if overwrite:
        return
    for path in paths:
        if await fs.exists(path):
            raise _exists(path)


async def write_output(
    fs: AsyncFilesystem, path: str, data: bytes | BinaryIO, overwrite: bool
) -> None:
    """Write `path`, or, unless `overwrite`, create it only if it does not exist.

    Creation is exclusive for a local file and conditional for S3, so of two
    conversions to one path, one fails. Other filesystems have no such write:
    there the file is checked for first, which narrows the race but does not
    close it.

    Raises:
        FileExistsError: `path` exists and `overwrite` is false.
    """
    source = io.BytesIO(data) if isinstance(data, bytes) else data
    if overwrite:
        await fs.write_file_streaming(path, source)
    elif is_s3_filename(path):
        try:
            await fs.write_file_conditional(path, source, if_none_match=True)
        except WriteConflictError as ex:
            raise _exists(path) from ex
    elif filesystem(path).is_local():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "xb") as f:
                shutil.copyfileobj(source, f)
        except FileExistsError as ex:
            raise _exists(path) from ex
    else:
        if await fs.exists(path):
            raise _exists(path)
        await fs.write_file_streaming(path, source)


def _exists(path: str) -> FileExistsError:
    return FileExistsError(
        f"Output file {path} already exists (convert with overwrite to replace it)"
    )
