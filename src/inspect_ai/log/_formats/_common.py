"""Reading a log and writing files for the `eee` and `atif` conversions."""

import json
import math
import os
from collections.abc import AsyncIterator
from typing import Any

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import (
    AsyncFilesystem,
    is_s3_filename,
    s3_bucket_and_key,
)
from inspect_ai._util.file import local_path, url_protocol
from inspect_ai._util.path import native_path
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


def source_path(log: str) -> str:
    """The location of a log to convert: a `file://` URI decoded to a local path.

    `list_eval_logs()` names a local log with a URI it does not escape, so
    `file:///logs/run%20a.eval` names `run%20a.eval` there and `run a.eval`
    once decoded, and `file:///logs/a#b/run.eval` names `/logs/a` once
    parsed. When both exist, the URI raises rather than choosing one. The
    forms are compared normalized, since on Windows one file's two forms
    differ in their separators.

    Raises:
        ValueError: The URI names two existing files, or `log` is an S3 URL
            with an unsupported name (see `check_s3_location()`).
    """
    path = local_path(log)
    if log.startswith("file://"):
        literal = native_path(log)
        if (
            os.path.normpath(literal) != os.path.normpath(path)
            and os.path.exists(literal)
            and os.path.exists(path)
        ):
            raise ValueError(
                f"Log {log} names two files, {literal} and {path}: "
                "pass the native path of the one to convert."
            )
    if (
        is_s3_filename(path)
        and not path.endswith("/")
        and not s3_bucket_and_key(path)[1]
    ):
        # a bucket root: S3 reads `s3://bucket` as `s3://bucket/`
        path = f"{path}/"
    check_s3_location(path)
    return path


def output_path(output_dir: str, path: str) -> str:
    """`path` under `output_dir`, which keeps its root and scheme (`/`, `memory://`).

    A local directory is joined natively (on POSIX a trailing backslash is part
    of its name); a URL is joined with `/`.

    Raises:
        ValueError: The result is an S3 URL with an unsupported name (see
            `check_s3_location()`).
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
    """Raise `FileExistsError` for the first of `paths` that exists, unless `overwrite`."""
    if overwrite:
        return
    for path in paths:
        if await fs.exists(path):
            raise FileExistsError(
                f"Output file {path} already exists (convert with overwrite to replace it)"
            )
