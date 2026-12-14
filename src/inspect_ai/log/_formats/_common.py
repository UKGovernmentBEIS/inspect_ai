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
from inspect_ai.log._log import EvalLog, EvalSample, EvalSampleSummary
from inspect_ai.log._recorders.create import recorder_type_for_location

_SHARDS_SUFFIX = ".shards"


class UnsupportedLogStatus(ValueError):
    """A log's status is one the target cannot convert; raised before any write."""


def resolve_output_dir(output_dir: str) -> str:
    """Resolve `output_dir` and refuse one inside a `<name>.shards/` directory.

    `inspect log merge-shards --delete-shards` deletes everything in a
    `<name>.shards/` directory, converted files included.
    """
    resolved = resolve_local_path(output_dir).rstrip("/\\")
    components = resolved.replace("\\", "/").split("/")
    if any(c.endswith(_SHARDS_SUFFIX) and c != _SHARDS_SUFFIX for c in components):
        raise ValueError(
            f"Output directory '{output_dir}' is inside a '<name>{_SHARDS_SUFFIX}' "
            "directory, which 'inspect log merge-shards --delete-shards' deletes."
        )
    return resolved


class LogSamples(NamedTuple):
    """A log's header, the summaries of its stored samples, and its samples."""

    header: EvalLog
    summaries: list[EvalSampleSummary]
    samples: Callable[[], AsyncIterator[EvalSample]]


@asynccontextmanager
async def open_log_samples(log: str) -> AsyncIterator[LogSamples]:
    """Open a log for conversion, with its attachments resolved in full.

    An `.eval` log is read one sample at a time, over the samples stored in
    it (not `dataset.sample_ids`). A `.json` log is read whole.
    """
    if log.endswith(".json"):
        full = await read_eval_log_async(log, resolve_attachments="full")
        stored = full.samples or []

        async def json_samples() -> AsyncIterator[EvalSample]:
            for sample in stored:
                yield sample

        yield LogSamples(
            full.model_copy(update={"samples": None}),
            [sample.summary() for sample in stored],
            json_samples,
        )
        return

    recorder = recorder_type_for_location(log)
    header = await read_eval_log_async(log, header_only=True)
    summaries = await recorder.read_log_sample_summaries(log)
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

        yield LogSamples(header, summaries, eval_samples)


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
