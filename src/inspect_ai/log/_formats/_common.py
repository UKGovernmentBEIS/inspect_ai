"""Reading a log and writing files for the `eee` and `atif` conversions."""

import json
import math
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, BinaryIO, NamedTuple

from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem
from inspect_ai._util.file import filesystem
from inspect_ai.log._file import (
    read_eval_log_async,
    read_eval_log_sample_async,
    resolve_local_path,
)
from inspect_ai.log._log import EvalLog, EvalSample
from inspect_ai.log._recorders.create import recorder_type_for_location


class UnsupportedLogStatus(ValueError):
    """A log's status is one the target cannot convert; raised before any write."""


def output_path(output_dir: str, path: str) -> str:
    """`path` under `output_dir`, which keeps its root and scheme (`/`, `memory://`)."""
    output_dir = resolve_local_path(output_dir)
    separator = "" if output_dir.endswith(("/", "\\")) else "/"
    return f"{output_dir}{separator}{path}"


class LogSamples(NamedTuple):
    """A log's header and its samples."""

    header: EvalLog
    samples: Callable[[], AsyncIterator[EvalSample]]


@asynccontextmanager
async def open_log_samples(
    log: str, check_status: Callable[[EvalLog, str], None]
) -> AsyncIterator[LogSamples]:
    """Open a log for conversion, with its attachments resolved in full.

    `check_status` gets the log's header before any sample is read, so a log
    the target does not convert is refused even if its samples are invalid.
    An `.eval` log is read one sample at a time, over the samples stored in
    it (not `dataset.sample_ids`). A `.json` log is read whole.
    """
    header = await read_eval_log_async(log, header_only=True)
    check_status(header, log)
    if log.endswith(".json"):
        full = await read_eval_log_async(log, resolve_attachments="full")
        stored = full.samples or []

        async def json_samples() -> AsyncIterator[EvalSample]:
            for sample in stored:
                yield sample

        yield LogSamples(full.model_copy(update={"samples": None}), json_samples)
        return

    recorder = recorder_type_for_location(log)
    keys = await recorder.read_log_sample_keys(log)
    async with AsyncFilesystem() as fs:
        reader = AsyncZipReader(fs, log)

        async def eval_samples() -> AsyncIterator[EvalSample]:
            for key in keys:
                yield await read_eval_log_sample_async(
                    log,
                    id=key.sample_id,
                    epoch=key.epoch,
                    resolve_attachments="full",
                    reader=reader,
                )

        yield LogSamples(header, eval_samples)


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


def _make_parent_dir(path: str) -> None:
    fs = filesystem(path)
    if fs.is_local():
        os.makedirs(os.path.dirname(path), exist_ok=True)


async def write_file(fs: AsyncFilesystem, path: str, content: bytes) -> None:
    """Write `content` to `path`, making its local parent directory."""
    _make_parent_dir(path)
    await fs.write_file(path, content)


async def write_file_streaming(
    fs: AsyncFilesystem, path: str, source: BinaryIO
) -> None:
    """Write `source` from its start to `path`, making its local parent directory."""
    _make_parent_dir(path)
    source.seek(0)
    await fs.write_file_streaming(path, source)
