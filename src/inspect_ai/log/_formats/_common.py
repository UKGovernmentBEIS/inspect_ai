"""Reading a log and writing files for the `eee` and `atif` conversions."""

import json
import math
from collections.abc import AsyncIterator
from typing import Any

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai.log._file import (
    read_eval_log_async,
    read_eval_log_sample_async,
    resolve_local_path,
)
from inspect_ai.log._log import EvalSample
from inspect_ai.log._recorders.create import recorder_type_for_location


class UnsupportedLogStatus(ValueError):
    """A log's status is one the target cannot convert; raised before any write."""


def output_path(output_dir: str, path: str) -> str:
    """`path` under `output_dir`, which keeps its root and scheme (`/`, `memory://`)."""
    output_dir = resolve_local_path(output_dir)
    separator = "" if output_dir.endswith(("/", "\\")) else "/"
    return f"{output_dir}{separator}{path}"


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
