import asyncio
import contextlib
import inspect
import os
import posixpath
import re
from collections.abc import Iterable
from functools import partial
from logging import getLogger
from pathlib import Path
from typing import (
    IO,
    Any,
    AsyncIterator,
    BinaryIO,
    Callable,
    Generator,
    Iterator,
    Literal,
    NamedTuple,
    cast,
)

import anyio.to_thread
import fsspec  # type: ignore
from botocore.exceptions import ClientError
from fsspec.asyn import AsyncFileSystem  # type: ignore
from fsspec.core import split_protocol  # type: ignore
from pydantic import (
    BaseModel,
    Field,
)

from inspect_ai._util._async import current_async_backend, run_coroutine, tg_collect
from inspect_ai._util.async_zip import AsyncZipReader
from inspect_ai._util.asyncfiles import AsyncFilesystem, get_async_filesystem
from inspect_ai._util.atomic_write import write_in_place
from inspect_ai._util.azure import AzureAuthError, is_azure_listing_auth_error
from inspect_ai._util.constants import ALL_LOG_FORMATS, EVAL_LOG_FORMAT
from inspect_ai._util.dateutil import UtcDatetimeStr
from inspect_ai._util.error import EvalError, PrerequisiteError
from inspect_ai._util.file import (
    FileInfo,
    FileSystem,
    default_fs_options,
    file,
    filesystem,
    local_path,
    open_file,
    url_protocol,
)
from inspect_ai._util.json import to_json_safe
from inspect_ai._util.path import native_path
from inspect_ai.log._condense import resolve_sample_attachments
from inspect_ai.log._log import EvalSampleSummary
from inspect_ai.log._resolve import rebind_sample_timelines, resolve_sample_events_data

from ._headline import headline_metric
from ._log import EvalLog, EvalMetric, EvalSample, EvalStatus
from ._recorders import (
    recorder_type_for_bytes,
    recorder_type_for_format,
    recorder_type_for_location,
)
from ._recorders.eval import EvalRecorder
from ._recorders.recorder import SampleRecordKey
from ._shard_listing import filter_merged_shards, merged_logs_to_check

logger = getLogger(__name__)


class EvalLogInfo(BaseModel):
    """File info and task identifiers for eval log."""

    name: str
    """Name of file."""

    type: str
    """Type of file (file or directory)"""

    size: int
    """File size in bytes."""

    mtime: float | None
    """File modification time (None if the file is a directory on S3)."""

    task: str
    """Task name."""

    task_id: str
    """Task id."""

    suffix: str | None
    """Log file suffix (e.g. "-scored")"""


class WriteEvalLogResult(BaseModel):
    """Result of writing an evaluation log."""

    etag: str | None
    """ETag of the written S3 object, or None for non-S3 locations."""


class LogOverview(BaseModel):
    """The log overview is a thinned manifest summarizing an evaluation log"""

    eval_id: str
    run_id: str

    task: str
    task_id: str
    task_version: int | str

    version: int
    status: EvalStatus
    invalidated: bool = Field(default=False)
    error: EvalError | None = Field(default=None)

    model: str
    model_roles: dict[str, str] | None = Field(default=None)

    started_at: UtcDatetimeStr | Literal[""]
    completed_at: UtcDatetimeStr | Literal[""]

    primary_metric: EvalMetric | None = Field(default=None)


def _list_log_files(fs: FileSystem, log_dir: str, recursive: bool) -> list[FileInfo]:
    options: dict[str, Any] = {"on_error": "raise"} if recursive else {}
    try:
        return fs.ls(log_dir, recursive=recursive, **options)
    except FileNotFoundError:
        return []


class LogExcludeDirsError(PrerequisiteError):
    """`INSPECT_LOG_EXCLUDE_DIRS` cannot be applied to a listing."""


def excluded_dir_names() -> set[str]:
    """The directory names in `INSPECT_LOG_EXCLUDE_DIRS` (comma separated).

    Raises:
        LogExcludeDirsError: A name is a path. It could never match a
            directory name, which would leave the filter silently off.
    """
    value = os.environ.get("INSPECT_LOG_EXCLUDE_DIRS", "")
    names = {name.strip() for name in value.split(",")} - {""}
    if any(sep in name for name in names for sep in {"/", os.sep}):
        raise LogExcludeDirsError(
            f"INSPECT_LOG_EXCLUDE_DIRS takes directory names, not paths: '{value}'."
        )
    return names


def without_excluded_dirs(
    files: list[FileInfo], log_dir: str, fs: FileSystem
) -> list[FileInfo]:
    """Drop the files below a directory named in `INSPECT_LOG_EXCLUDE_DIRS`.

    A file listed from `log_dir` is dropped when a directory on its path below
    `log_dir`, at any depth, has one of the names in the variable.

    Raises:
        LogExcludeDirsError: A name in the variable is a path, or a listed
            file is not below `log_dir`.
    """
    excluded = excluded_dir_names()
    if not excluded:
        return files
    root = fs.dir_as_uri(log_dir).rstrip(fs.sep)
    prefix = root + fs.sep

    def kept(name: str) -> bool:
        # log_dir itself: a log file passed as log_dir, or a store's folder marker
        if name == root:
            return True
        if not name.startswith(prefix):
            # keeping it would leave the filter silently off for this file
            raise LogExcludeDirsError(
                f"INSPECT_LOG_EXCLUDE_DIRS cannot be applied to '{log_dir}': "
                f"'{name}' is not listed below '{prefix}'."
            )
        return excluded.isdisjoint(name[len(prefix) :].split(fs.sep)[:-1])

    return [file for file in files if kept(file.name)]


def list_eval_logs(
    log_dir: str | None = None,
    formats: list[Literal["eval", "json"]] | None = None,
    filter: Callable[[EvalLog], bool] | None = None,
    recursive: bool = True,
    descending: bool = True,
    fs_options: dict[str, Any] = {},
) -> list[EvalLogInfo]:
    """List all eval logs in a directory.

    Logs below a subdirectory of `log_dir` named in the
    `INSPECT_LOG_EXCLUDE_DIRS` environment variable (comma separated directory
    names) are not listed.

    Args:
      log_dir (str | None): Log directory (defaults to INSPECT_LOG_DIR)
      formats (Literal["eval", "json"]): Formats to list (default
        to listing all formats)
      filter (Callable[[EvalLog], bool]): Filter to limit logs returned.
         Note that the EvalLog instance passed to the filter has only
         the EvalLog header (i.e. does not have the samples or logging output).
      recursive (bool): List log files recursively (defaults to True).
      descending (bool): List in descending order.
      fs_options (dict[str, Any]): Optional. Additional arguments to pass through
          to the filesystem provider (e.g. `S3FileSystem`).

    Returns:
       List of EvalLog Info.

    """
    if log_dir is None:
        log_dir = os.environ.get("INSPECT_LOG_DIR", "./logs")
    # don't mix trio and asyncio (guard only the filter path: it reads log
    # headers via the trio-incompatible sync read_eval_log; unfiltered listing
    # is called from async code and only reads headers as a best-effort
    # fallback for non-conforming filenames, which degrades to empty task
    # fields rather than raising)
    if filter and current_async_backend() == "trio":
        raise RuntimeError(
            "list_eval_logs with a filter cannot be called from a trio async context (please use list_eval_logs_async instead)"
        )

    # get the eval logs
    logger.debug(f"Listing eval logs for {log_dir}")
    fs = filesystem(log_dir, fs_options)
    files = without_excluded_dirs(_list_log_files(fs, log_dir, recursive), log_dir, fs)
    eval_logs = log_files_from_ls(files, formats, descending)
    logger.debug(f"Listing eval logs for {log_dir} completed")

    # apply filter if requested
    if filter:
        return [
            log
            for log in eval_logs
            if filter(read_eval_log(log.name, header_only=True))
        ]
    else:
        return eval_logs


async def list_eval_logs_async(
    log_dir: str | None = None,
    formats: list[Literal["eval", "json"]] | None = None,
    filter: Callable[[EvalLog], bool] | None = None,
    recursive: bool = True,
    descending: bool = True,
    fs_options: dict[str, Any] = {},
) -> list[EvalLogInfo]:
    """List all eval logs in a directory (async).

    Async equivalent of `list_eval_logs()`. Prefer this when calling from an
    async context: the listing itself is async for filesystem providers that
    support it (e.g. s3, gcs, azure) rather than blocking the event loop
    (except remote listings under trio other than plain S3, which fall back
    to fsspec's sync API), and log headers (for `filter`, and as a fallback for
    non-conforming filenames) are read with `read_eval_log_async()` — the
    sync version's `read_eval_log()` raises when called from a trio async
    context.

    Args:
      log_dir (str | None): Log directory (defaults to INSPECT_LOG_DIR)
      formats (Literal["eval", "json"]): Formats to list (default
        to listing all formats)
      filter (Callable[[EvalLog], bool]): Filter to limit logs returned.
         Note that the EvalLog instance passed to the filter has only
         the EvalLog header (i.e. does not have the samples or logging output).
      recursive (bool): List log files recursively (defaults to True).
      descending (bool): List in descending order.
      fs_options (dict[str, Any]): Optional. Additional arguments to pass through
          to the filesystem provider (e.g. `S3FileSystem`).

    Returns:
       List of EvalLog Info.

    """
    if log_dir is None:
        log_dir = os.environ.get("INSPECT_LOG_DIR", "./logs")
    logger.debug(f"Listing eval logs for {log_dir}")
    eval_logs = await _list_eval_logs_async(
        log_dir, formats, recursive, descending, fs_options
    )
    logger.debug(f"Listing eval logs for {log_dir} completed")

    # apply filter if requested
    if filter:
        # bound the header-read fan-out (one read per log file otherwise)
        semaphore = anyio.Semaphore(8)

        async def read_header(log: EvalLogInfo) -> EvalLog:
            async with semaphore:
                return await read_eval_log_async(log.name, header_only=True)

        headers = await tg_collect([partial(read_header, log) for log in eval_logs])
        return [log for log, header in zip(eval_logs, headers) if filter(header)]
    else:
        return eval_logs


async def _list_eval_logs_async(
    log_dir: str,
    formats: list[Literal["eval", "json"]] | None,
    recursive: bool,
    descending: bool,
    fs_options: dict[str, Any],
) -> list[EvalLogInfo]:
    # async filesystem if we can
    fs = filesystem(log_dir, fs_options)

    async def resolve(files: list[FileInfo]) -> list[EvalLogInfo]:
        files = without_excluded_dirs(files, log_dir, fs)
        return await log_files_from_ls_async(files, formats, descending)

    if fs.is_s3() and not fs_options:
        # S3: list via the shared async filesystem (one warm aiobotocore client +
        # connection pool, reused across requests when the view server binds it).
        # iter_files(detail=True) is a single list_objects_v2 sweep that returns
        # FileInfo (name/size/mtime) — no separate existence precheck or per-file
        # stat — and a missing prefix simply yields nothing.
        try:
            async with AsyncFilesystem() as afs:
                logs = [
                    info
                    async for info in afs.iter_files(
                        log_dir, recursive=recursive, detail=True
                    )
                ]
        except ClientError as ex:
            # A missing bucket is an empty listing, as in the other branches.
            if ex.response.get("Error", {}).get("Code") in (
                "NoSuchBucket",
                "404",
                "NotFound",
            ):
                return []
            raise
        # resolve to eval logs (async fan-out so header reads on
        # non-conforming filenames don't block the event loop)
        return await resolve(logs)
    elif fs.is_async() and current_async_backend() != "asyncio":
        # fsspec's asynchronous=True mode requires a running asyncio loop, so
        # under trio list via fsspec's sync API instead, which drives its own
        # background event-loop thread and is backend-agnostic. Called
        # directly rather than via to_thread: remote-fsspec sync calls must
        # not run in our threadpool (see the fsspec warning in AGENTS.md).
        try:
            logs = _list_log_files(fs, log_dir, recursive)
        except Exception as ex:  # noqa: BLE001
            if is_azure_listing_auth_error(log_dir, ex):
                # An auth failure is not an empty directory: surface it with
                # remediation guidance instead of silently reporting no logs.
                raise AzureAuthError(log_dir, ex) from ex
            raise
        return await resolve(logs)
    elif fs.is_async():
        async with async_filesystem(log_dir, fs_options=fs_options) as async_fs:
            try:
                async_fs.invalidate_cache(log_dir)
                if recursive:
                    if _walk_supports_detail(async_fs):
                        files = await _walk_with_detail(async_fs, log_dir)
                    else:
                        files = await _walk_without_detail(async_fs, log_dir)
                else:
                    files = cast(
                        list[dict[str, Any]],
                        await async_fs._ls(log_dir, detail=True),
                    )
            except FileNotFoundError:
                return []
            except Exception as ex:  # noqa: BLE001
                if is_azure_listing_auth_error(log_dir, ex):
                    raise AzureAuthError(log_dir, ex) from ex
                raise

            logs = [fs._file_info(file) for file in files]
            return await resolve(logs)
    else:
        # Local recursive listings can be large; keep them off the event loop.
        logs = await anyio.to_thread.run_sync(
            partial(_list_log_files, fs, log_dir, recursive)
        )
        return await resolve(logs)


@contextlib.asynccontextmanager
async def async_filesystem(
    location: str, fs_options: dict[str, Any] = {}
) -> AsyncIterator[AsyncFileSystem]:
    # determine protocol
    protocol, _ = split_protocol(location)
    protocol = protocol or "file"

    # build options
    options = default_fs_options(location)
    options.update(fs_options)

    if protocol == "s3":
        # s3fs is only needed for s3 locations; keep it out of the import graph
        # of `inspect_ai.log` (which is imported by nearly everything).
        from s3fs import S3FileSystem  # type: ignore

        options["skip_instance_cache"] = True
        s3 = S3FileSystem(asynchronous=True, **options)
        session = await s3.set_session()
        try:
            yield s3
        finally:
            with anyio.CancelScope(shield=True):
                await session.close()
    else:
        options.update({"asynchronous": True, "loop": asyncio.get_event_loop()})
        yield fsspec.filesystem(protocol, **options)


def _walk_supports_detail(fs: AsyncFileSystem) -> bool:
    walk = getattr(fs, "_walk", None)
    if walk is None:
        return False
    try:
        signature = inspect.signature(walk)
    except (TypeError, ValueError):
        return False
    parameter = signature.parameters.get("detail")
    if parameter is None:
        return False
    return parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


async def _walk_with_detail(fs: AsyncFileSystem, log_dir: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    async for _, _, filenames in fs._walk(log_dir, detail=True, on_error="raise"):
        files.extend(filenames.values())
    return files


async def _walk_without_detail(
    fs: AsyncFileSystem, log_dir: str
) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    stack: list[str] = [log_dir]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        try:
            entries = await fs._ls(current, detail=True)
        except OSError:
            if current == log_dir:
                raise
            continue
        for entry in entries:
            name = entry.get("name") or entry.get("path")
            if not name:
                continue
            files.append(entry)
            entry_type = entry.get("type")
            if (entry_type == "directory" or name.endswith("/")) and name not in seen:
                seen.add(name)
                stack.append(name)
    return files


def write_eval_log(
    log: EvalLog,
    location: str | Path | FileInfo | None = None,
    format: Literal["eval", "json", "auto"] = "auto",
    if_match_etag: str | None = None,
    header_only: bool = False,
) -> WriteEvalLogResult:
    """Write an evaluation log.

    Args:
       log (EvalLog): Evaluation log to write.
       location (str | FileInfo): Location to write log to.
       format (Literal["eval", "json", "auto"]): Write to format
          (defaults to 'auto' based on `log_file` extension)
       if_match_etag (str | None): ETag for conditional write. If provided
          and writing to S3, will only write if the current ETag matches.
       header_only (bool): If True, only write the header to the log file.
          For .eval files, this appends the header to the existing zip
          without rewriting samples. Defaults to False.

    Returns:
       WriteEvalLogResult containing the post-write S3 ETag (its `etag`
       is None for non-S3 locations).

    Raises:
       WriteConflictError: If if_match_etag is provided and doesn't match
          the current ETag of the file in S3.
    """
    # don't mix trio and asyncio
    if current_async_backend() == "trio":
        raise RuntimeError(
            "write_eval_log cannot be called from a trio async context (please use write_eval_log_async instead)"
        )

    # will use s3fs and is not called from main inspect solver/scorer/tool/sandbox
    # flow, so force the use of asyncio
    return run_coroutine(
        write_eval_log_async(
            log, location, format, if_match_etag, header_only=header_only
        )
    )


async def write_eval_log_async(
    log: EvalLog,
    location: str | Path | FileInfo | None = None,
    format: Literal["eval", "json", "auto"] = "auto",
    if_match_etag: str | None = None,
    header_only: bool = False,
) -> WriteEvalLogResult:
    """Write an evaluation log.

    Args:
       log (EvalLog): Evaluation log to write.
       location (str | FileInfo): Location to write log to.
       format (Literal["eval", "json", "auto"]): Write to format
          (defaults to 'auto' based on `log_file` extension)
       if_match_etag (str | None): ETag for conditional write. If provided
          and writing to S3, will only write if the current ETag matches.
       header_only (bool): If True, only write the header to the log file.
          For .eval files, this appends the header to the existing zip
          without rewriting samples. Defaults to False.

    Returns:
       WriteEvalLogResult containing the post-write S3 ETag (its `etag`
       is None for non-S3 locations).
    """
    # resolve location
    if location is None:
        if log.location:
            location = log.location
        else:
            raise ValueError(
                "EvalLog passe to write_eval_log does not have a location, so you must pass an explicit location"
            )
    location = (
        location
        if isinstance(location, str)
        else location.as_posix()
        if isinstance(location, Path)
        else location.name
    )

    logger.debug(f"Writing eval log to {location}")

    # get recorder type
    if format == "auto":
        recorder_type = recorder_type_for_location(location)
    else:
        recorder_type = recorder_type_for_format(format)
    etag = await recorder_type.write_log(
        location, log, if_match_etag, header_only=header_only
    )

    logger.debug(f"Writing eval log to {location} completed")
    return WriteEvalLogResult(etag=etag)


def write_log_dir_file(path: str, data: bytes, fs_options: dict[str, Any] = {}) -> None:
    """Write a file that Inspect keeps at a fixed name in a log directory."""
    with open_log_dir_file(path, fs_options) as f:
        f.write(data)


@contextlib.contextmanager
def open_log_dir_file(path: str, fs_options: dict[str, Any] = {}) -> Iterator[BinaryIO]:
    """Open for writing a file that Inspect keeps at a fixed name in a log directory.

    The file is the one `file()` opens. Where that is a local file that is not
    compressed, it is opened by `write_in_place`: an existing file keeps its
    owner, group, mode and ACL, and on Linux and macOS a symbolic link at its
    name is refused and never written through (on Windows it is followed). Any
    other file is opened as `file()` opens it.
    """
    opened = open_file(path, "wb", fs_options=fs_options)
    fs = opened.fs
    if (
        not isinstance(fs, fsspec.implementations.local.LocalFileSystem)
        or opened.compression is not None
    ):
        # closed as `file()` closes it
        with opened as f:
            try:
                yield f
            finally:
                f.close()
        return

    # the path and the parent directory handling of the local filesystem's open
    local = str(fs._strip_protocol(opened.path))
    with write_in_place(local, make_parents=fs.auto_mkdir) as f:
        yield f


def write_log_dir_manifest(
    log_dir: str,
    *,
    filename: str = "logs.json",
    output_dir: str | None = None,
    fs_options: dict[str, Any] = {},
) -> None:
    """Write a manifest for a log directory.

    A log directory manifest is a dictionary of EvalLog headers (EvalLog w/o samples)
    keyed by log file names (names are relative to the log directory)

    Args:
      log_dir (str): Log directory to write manifest for.
      filename (str): Manifest filename (defaults to "logs.json")
      output_dir (str | None): Output directory for manifest (defaults to log_dir)
      fs_options (dict[str,Any]): Optional. Additional arguments to pass through
        to the filesystem provider (e.g. `S3FileSystem`).
    """
    # resolve log dir to full path
    fs = filesystem(log_dir)
    log_dir_uri = fs.dir_as_uri(log_dir)
    log_dir = fs.dir_location(log_dir)

    # list eval logs
    logs = list_eval_logs(log_dir)

    # resolve to manifest (make filenames relative to the log dir)
    names = [manifest_eval_log_name(log, log_dir_uri, fs.sep) for log in logs]
    headers = read_eval_log_headers(logs)

    manifest_logs = dict(zip(names, headers))

    # form target path and write
    output_dir = output_dir or log_dir
    fs = filesystem(output_dir)
    manifest = f"{output_dir}{fs.sep}{filename}"
    write_log_dir_file(manifest, to_json_safe(manifest_logs), fs_options)


def read_eval_log(
    log_file: str | Path | EvalLogInfo | IO[bytes],
    header_only: bool = False,
    resolve_attachments: bool | Literal["full", "core"] = False,
    format: Literal["eval", "json", "auto"] = "auto",
    exclude_fields: set[str] | None = None,
) -> EvalLog:
    """Read an evaluation log.

    Args:
       log_file (str | Path | EvalLogInfo | IO[bytes]): Log file to read.
          When providing IO[bytes], the returned EvalLog will have an
          empty location (which can be set manually if needed).
       header_only (bool): Read only the header (i.e. exclude
          the "samples" and "logging" fields). Defaults to False.
       resolve_attachments (bool): Resolve attachments (duplicated content blocks)
          to their full content.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension).
       exclude_fields: Set of EvalSample field names to skip when loading
          samples (e.g. {"messages", "events", "store", "attachments"}).
          Ignored for .json format logs (only applies to .eval logs). Has no
          effect when header_only is True or when log_file is an IO[bytes] stream.

    Returns:
       EvalLog object read from file.
    """
    # don't mix trio and asyncio
    if current_async_backend() == "trio":
        raise RuntimeError(
            "read_eval_log cannot be called from a trio async context (please use read_eval_log_async instead)"
        )

    # will use s3fs and is not called from main inspect solver/scorer/tool/sandbox
    # flow, so force the use of asyncio
    return run_coroutine(
        read_eval_log_async(
            log_file, header_only, resolve_attachments, format, exclude_fields
        )
    )


def read_written_eval_log(location: str) -> EvalLog:
    """Read back a `.eval` log this process wrote, without its reductions.

    For the lazy lists of a log returned by its writer, which holds the
    reductions already (see `_LazyLogData`). Not a way to read someone else's
    log around the summary size limit: the reductions member is not read at
    all, and the returned log has no reductions.
    """
    if current_async_backend() == "trio":
        raise RuntimeError(
            "read_eval_log cannot be called from a trio async context (please use read_eval_log_async instead)"
        )
    return run_coroutine(read_written_eval_log_async(location))


async def read_written_eval_log_async(
    location: str, header_only: bool = False
) -> EvalLog:
    """Async form of `read_written_eval_log`."""
    return await _read_eval_log_async(
        location, header_only, False, "eval", None, read_reductions=False
    )


async def read_eval_log_async(
    log_file: str | Path | EvalLogInfo | IO[bytes],
    header_only: bool = False,
    resolve_attachments: bool | Literal["full", "core"] = False,
    format: Literal["eval", "json", "auto"] = "auto",
    exclude_fields: set[str] | None = None,
) -> EvalLog:
    """Read an evaluation log.

    Args:
       log_file (str | Path | EvalLogInfo | IO[bytes]): Log file to read.
          When providing IO[bytes], the returned EvalLog will have an
          empty location (which can be set manually if needed).
       header_only (bool): Read only the header (i.e. exclude
          the "samples" and "logging" fields). Defaults to False.
       resolve_attachments (bool): Resolve attachments (duplicated content blocks)
          to their full content.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension).
       exclude_fields: Set of EvalSample field names to skip when loading
          samples (e.g. {"messages", "events", "store", "attachments"}).
          Ignored for .json format logs (only applies to .eval logs). Has no
          effect when header_only is True or when log_file is an IO[bytes] stream.

    Returns:
       EvalLog object read from file.
    """
    return await _read_eval_log_async(
        log_file, header_only, resolve_attachments, format, exclude_fields
    )


async def _read_eval_log_async(
    log_file: str | Path | EvalLogInfo | IO[bytes],
    header_only: bool,
    resolve_attachments: bool | Literal["full", "core"],
    format: Literal["eval", "json", "auto"],
    exclude_fields: set[str] | None,
    *,
    read_reductions: bool = True,
) -> EvalLog:
    is_bytes = not isinstance(log_file, (str, Path, EvalLogInfo))
    if is_bytes:
        log_bytes = cast("IO[bytes]", log_file)
        if format == "auto":
            recorder_type = recorder_type_for_bytes(log_bytes)
        else:
            recorder_type = recorder_type_for_format(format)

        logger.debug("Reading eval log from stream")
        log = await recorder_type.read_log_bytes(log_bytes, header_only)
    else:
        # resolve to file path
        log_file = (
            log_file
            if isinstance(log_file, str)
            else log_file.as_posix()
            if isinstance(log_file, Path)
            else log_file.name
        )
        logger.debug(f"Reading eval log from {log_file}")

        # get recorder type
        if format == "auto":
            recorder_type = recorder_type_for_location(log_file)
        else:
            recorder_type = recorder_type_for_format(format)

        exclude_fields = _normalize_excluded_fields(exclude_fields)

        if read_reductions:
            log = await recorder_type.read_log(log_file, header_only, exclude_fields)
        else:
            log = await EvalRecorder.read_log(
                log_file, header_only, exclude_fields, read_reductions=False
            )

    if log.samples:
        log.samples = [
            _resolve_sample_for_read(sample, resolve_attachments)
            for sample in log.samples
        ]

    # provide sample ids if they aren't there
    if log.eval.dataset.sample_ids is None and log.samples is not None:
        sample_ids: dict[str | int, None] = {}
        for sample in log.samples:
            if sample.id not in sample_ids:
                sample_ids[sample.id] = None
        log.eval.dataset.sample_ids = list(sample_ids.keys())

    location = "stream" if is_bytes else log_file
    logger.debug(f"Completed reading eval log from {location}")

    return log


class ReadEvalLogsProgress:
    def before_reading_logs(self, total_files: int) -> None:
        pass

    def after_read_log(self, log_file: str) -> None:
        pass


def read_eval_log_headers(
    log_files: list[str] | list[EvalLogInfo],
    progress: ReadEvalLogsProgress | None = None,
) -> list[EvalLog]:
    # will use s3fs and is not called from main inspect solver/scorer/tool/sandbox
    # flow, so force the use of asyncio
    return run_coroutine(read_eval_log_headers_async(log_files, progress))


async def read_eval_log_headers_async(
    log_files: list[str] | list[Path] | list[EvalLogInfo],
    progress: ReadEvalLogsProgress | None = None,
) -> list[EvalLog]:
    """Read the headers of multiple evaluation logs.

    Args:
       log_files: Log files to read.
       progress: Optional progress callbacks.

    Returns:
       EvalLog objects without the "samples" and "logging" fields.
    """
    if progress:
        progress.before_reading_logs(len(log_files))

    async def _read(lf: str | Path | EvalLogInfo) -> EvalLog:
        log = await read_eval_log_async(lf, header_only=True)
        if progress:
            progress.after_read_log(
                lf.name if isinstance(lf, EvalLogInfo) else str(lf),
            )
        return log

    return await tg_collect([partial(_read, lf) for lf in log_files])


def read_eval_log_sample(
    log_file: str | Path | EvalLogInfo,
    id: int | str | None = None,
    epoch: int = 1,
    uuid: str | None = None,
    resolve_attachments: bool | Literal["full", "core"] = False,
    format: Literal["eval", "json", "auto"] = "auto",
    exclude_fields: set[str] | None = None,
) -> EvalSample:
    """Read a sample from an evaluation log.

    Args:
       log_file (str | FileInfo): Log file to read.
       id (int | str): Sample id to read. Optional, alternatively
          specify `uuid` (you must specify `id` or `uuid`)
       epoch (int): Epoch for sample id (defaults to 1)
       uuid: Sample uuid to read. Optional, alternatively specify
          `id` and `epoch` (you must specify either `uuid` or `id`)
       resolve_attachments (bool): Resolve attachments (duplicated content blocks)
          to their full content.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension)
       exclude_fields (set[str] | None): Set of field names to exclude when reading
          the sample. Useful when reading large samples with fields like
          'store' or 'attachments' that aren't needed.
          Ignored for .json format logs (only applies to .eval logs).

    Returns:
       EvalSample object read from file.

    Raises:
       IndexError: If the passed id and epoch are not found.
    """
    # don't mix trio and asyncio
    if current_async_backend() == "trio":
        raise RuntimeError(
            "read_eval_log_sample cannot be called from a trio async context (please use read_eval_log_sample_async instead)"
        )

    # resolve to file path
    log_file = (
        log_file
        if isinstance(log_file, str)
        else log_file.as_posix()
        if isinstance(log_file, Path)
        else log_file.name
    )

    # will use s3fs and is not called from main inspect solver/scorer/tool/sandbox
    # flow, so force the use of asyncio
    async def do_read() -> EvalSample:
        reader = AsyncZipReader(get_async_filesystem(), log_file)
        return await read_eval_log_sample_async(
            log_file,
            id,
            epoch,
            uuid,
            resolve_attachments,
            format,
            exclude_fields,
            reader,
        )

    return run_coroutine(do_read())


async def read_eval_log_sample_async(
    log_file: str | Path | EvalLogInfo,
    id: int | str | None = None,
    epoch: int = 1,
    uuid: str | None = None,
    resolve_attachments: bool | Literal["full", "core"] = False,
    format: Literal["eval", "json", "auto"] = "auto",
    exclude_fields: set[str] | None = None,
    reader: AsyncZipReader | None = None,
) -> EvalSample:
    """Read a sample from an evaluation log.

    Args:
       log_file (str | FileInfo): Log file to read.
       id (int | str): Sample id to read.
       epoch (int): Epoch for sample id (defaults to 1)
       uuid: Sample uuid to read.
       resolve_attachments (bool): Resolve attachments (duplicated content blocks)
          to their full content.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension)
       exclude_fields (set[str] | None): Set of field names to exclude when reading
          the sample. Useful when reading large samples with fields like
          'store' or 'attachments' that aren't needed.
          Ignored for .json format logs (only applies to .eval logs).
       reader (AsyncZipReader | None): Optional async zip reader to use when reading the sample.

    Returns:
       EvalSample object read from file.

    Raises:
       IndexError: If the passed id and epoch are not found.
    """
    # resolve to file path
    log_file = (
        log_file
        if isinstance(log_file, str)
        else log_file.as_posix()
        if isinstance(log_file, Path)
        else log_file.name
    )

    # validate that either id or uuid is passed
    if id is None and uuid is None:
        raise ValueError(
            "You must specify either a sample 'id' and 'epoch' or a sample 'uuid'"
        )

    if format == "auto":
        recorder_type = recorder_type_for_location(log_file)
    else:
        recorder_type = recorder_type_for_format(format)
    exclude_fields = _normalize_excluded_fields(exclude_fields)

    sample = await recorder_type.read_log_sample(
        log_file, id, epoch, uuid, exclude_fields, reader
    )

    return _resolve_sample_for_read(sample, resolve_attachments)


def read_eval_log_samples_by_id(
    log_file: str | Path | EvalLogInfo,
    samples: Iterable[tuple[str | int, int]],
    *,
    concurrency: int = 8,
    resolve_attachments: bool | Literal["full", "core"] = False,
    format: Literal["eval", "json", "auto"] = "auto",
    exclude_fields: set[str] | None = None,
) -> list[EvalSample]:
    """Read a specific subset of samples from an evaluation log concurrently.

    Fetches only the requested ``(id, epoch)`` samples (rather than reading the
    entire log) and reads them in parallel. This is substantially faster than
    looping over `read_eval_log_sample` when you need a subset of a large log.

    Concurrency model: all reads share a single ``AsyncZipReader``. The zip
    central directory is parsed once and cached (lock-guarded); each requested
    sample is then fetched via an independent byte-range read, so no single
    zipfile handle or cursor is shared across the concurrent reads. ``concurrency``
    bounds the number of in-flight reads (each read is a range fetch plus JSON
    parse plus Pydantic validation); actual speedup depends on the backing
    filesystem I/O and per-sample parse cost and does not necessarily scale
    linearly with ``concurrency``.

    Args:
       log_file (str | FileInfo): Log file to read.
       samples (Iterable[tuple[str | int, int]]): Iterable of ``(id, epoch)``
          tuples identifying the samples to read.
       concurrency (int): Maximum number of samples to read concurrently
          (defaults to 8).
       resolve_attachments (bool): Resolve attachments (duplicated content blocks)
          to their full content.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension)
       exclude_fields (set[str] | None): Set of field names to exclude when reading
          each sample. Useful when reading large samples with fields like
          'store' or 'attachments' that aren't needed.

    Returns:
       List of EvalSample objects in the same order as `samples`.

    Raises:
       IndexError: If any requested id and epoch are not found.
    """
    # don't mix trio and asyncio
    if current_async_backend() == "trio":
        raise RuntimeError(
            "read_eval_log_samples_by_id cannot be called from a trio async context (please use read_eval_log_samples_by_id_async instead)"
        )

    # resolve to file path
    log_file = (
        log_file
        if isinstance(log_file, str)
        else log_file.as_posix()
        if isinstance(log_file, Path)
        else log_file.name
    )

    # will use s3fs and is not called from main inspect solver/scorer/tool/sandbox
    # flow, so force the use of asyncio
    async def do_read() -> list[EvalSample]:
        reader = AsyncZipReader(get_async_filesystem(), log_file)
        return await read_eval_log_samples_by_id_async(
            log_file,
            samples,
            concurrency=concurrency,
            resolve_attachments=resolve_attachments,
            format=format,
            exclude_fields=exclude_fields,
            reader=reader,
        )

    return run_coroutine(do_read())


async def read_eval_log_samples_by_id_async(
    log_file: str | Path | EvalLogInfo,
    samples: Iterable[tuple[str | int, int]],
    *,
    concurrency: int = 8,
    resolve_attachments: bool | Literal["full", "core"] = False,
    format: Literal["eval", "json", "auto"] = "auto",
    exclude_fields: set[str] | None = None,
    reader: AsyncZipReader | None = None,
) -> list[EvalSample]:
    """Read a specific subset of samples from an evaluation log concurrently.

    Fetches only the requested ``(id, epoch)`` samples (rather than reading the
    entire log) and reads them in parallel. This is substantially faster than
    looping over `read_eval_log_sample_async` when you need a subset of a large
    log.

    Concurrency model: all reads share a single ``AsyncZipReader``. The zip
    central directory is parsed once and cached (lock-guarded); each requested
    sample is then fetched via an independent byte-range read, so no single
    zipfile handle or cursor is shared across the concurrent reads. ``concurrency``
    bounds the number of in-flight reads (each read is a range fetch plus JSON
    parse plus Pydantic validation); actual speedup depends on the backing
    filesystem I/O and per-sample parse cost and does not necessarily scale
    linearly with ``concurrency``.

    Args:
       log_file (str | FileInfo): Log file to read.
       samples (Iterable[tuple[str | int, int]]): Iterable of ``(id, epoch)``
          tuples identifying the samples to read.
       concurrency (int): Maximum number of samples to read concurrently
          (defaults to 8).
       resolve_attachments (bool): Resolve attachments (duplicated content blocks)
          to their full content.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension)
       exclude_fields (set[str] | None): Set of field names to exclude when reading
          each sample. Useful when reading large samples with fields like
          'store' or 'attachments' that aren't needed.
       reader (AsyncZipReader | None): Optional async zip reader to share across
          the concurrent reads. A single reader is safe to reuse because each
          member read issues independent byte-range requests; the only shared
          state is the cached central directory. If not provided, one is created.

    Returns:
       List of EvalSample objects in the same order as `samples`.

    Raises:
       IndexError: If any requested id and epoch are not found.
    """
    # resolve to file path
    log_file = (
        log_file
        if isinstance(log_file, str)
        else log_file.as_posix()
        if isinstance(log_file, Path)
        else log_file.name
    )

    # materialise the requested samples so we can preserve order and reuse them
    requested = list(samples)

    # share a single reader across all reads (its central directory is cached
    # and guarded by a lock, and member reads use independent range requests)
    shared_reader = reader or AsyncZipReader(get_async_filesystem(), log_file)

    # bound the number of concurrent reads
    semaphore = anyio.Semaphore(max(1, concurrency))

    async def read_one(id: str | int, epoch: int) -> EvalSample:
        async with semaphore:
            return await read_eval_log_sample_async(
                log_file,
                id,
                epoch,
                resolve_attachments=resolve_attachments,
                format=format,
                exclude_fields=exclude_fields,
                reader=shared_reader,
            )

    # tg_collect preserves the order of the input functions
    return await tg_collect([partial(read_one, id, epoch) for id, epoch in requested])


def read_eval_log_sample_summaries(
    log_file: str | Path | EvalLogInfo,
    format: Literal["eval", "json", "auto"] = "auto",
) -> list[EvalSampleSummary]:
    """Read sample summaries from an eval log.

    Args:
       log_file (str | FileInfo): Log file to read.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension)

    Returns:
       Sample summaries for eval log.
    """
    # don't mix trio and asyncio
    if current_async_backend() == "trio":
        raise RuntimeError(
            "read_eval_log_sample_summaries cannot be called from a trio async context (please use read_eval_log_sample_summaries_async instead)"
        )

    # will use s3fs and is not called from main inspect solver/scorer/tool/sandbox
    # flow, so force the use of asyncio
    return run_coroutine(read_eval_log_sample_summaries_async(log_file, format))


async def read_eval_log_sample_summaries_async(
    log_file: str | Path | EvalLogInfo,
    format: Literal["eval", "json", "auto"] = "auto",
) -> list[EvalSampleSummary]:
    """Read sample summaries from an eval log.

    Args:
       log_file (str | FileInfo): Log file to read.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension)

    Returns:
       Sample summaries for eval log.
    """
    # resolve to file path
    log_file = (
        log_file
        if isinstance(log_file, str)
        else log_file.as_posix()
        if isinstance(log_file, Path)
        else log_file.name
    )

    if format == "auto":
        recorder_type = recorder_type_for_location(log_file)
    else:
        recorder_type = recorder_type_for_format(format)
    return await recorder_type.read_log_sample_summaries(log_file)


def read_eval_log_samples(
    log_file: str | Path | EvalLogInfo,
    all_samples_required: bool = True,
    resolve_attachments: bool | Literal["full", "core"] = False,
    format: Literal["eval", "json", "auto"] = "auto",
    exclude_fields: set[str] | None = None,
) -> Generator[EvalSample, None, None]:
    """Read all samples from an evaluation log incrementally.

    Generator for samples in a log file. Only one sample at a time
    will be read into memory and yielded to the caller.

    Args:
       log_file (str | FileInfo): Log file to read.
       all_samples_required (bool): All samples must be included in
          the file or an IndexError is thrown.
       resolve_attachments (bool): Resolve attachments (duplicated content blocks)
          to their full content.
       format (Literal["eval", "json", "auto"]): Read from format
          (defaults to 'auto' based on `log_file` extension)
       exclude_fields (set[str] | None): Set of field names to exclude when reading
          the sample. Useful when reading large samples with fields like
          'store' or 'attachments' that aren't needed.
          Ignored for .json format logs (only applies to .eval logs).

    Returns:
       Generator of EvalSample objects in the log file.

    Raises:
       IndexError: If `all_samples_required` is `True` and one of the target
          samples does not exist in the log file.
    """
    # read header
    log_header = read_eval_log(log_file, header_only=True, format=format)

    # do we have the list of samples?
    if log_header.eval.dataset.sample_ids is None:
        raise RuntimeError(
            "This log file does not include sample_ids "
            + "(fully reading and re-writing the log will add sample_ids)"
        )

    # if the status is not success and all_samples_required, this is an error
    if all_samples_required and (
        log_header.status != "success" or log_header.invalidated
    ):
        raise RuntimeError(
            f"This log does not have all samples (status={log_header.status}). "
            + "Specify all_samples_required=False to read the samples that exist."
        )

    # the header's sample_ids describe the seed dataset only, so add the
    # samples a SampleSource / enqueue_sample added at runtime from the log.
    # Keyed by string id like the recorders, since a retry can record "1" in
    # the header for a reused sample stored as 1.
    location = (
        log_file
        if isinstance(log_file, str)
        else log_file.as_posix()
        if isinstance(log_file, Path)
        else log_file.name
    )
    recorder_type = (
        recorder_type_for_location(location)
        if format == "auto"
        else recorder_type_for_format(format)
    )
    sample_keys = dict.fromkeys(
        [
            SampleRecordKey(str(sample_id), epoch_id)
            for sample_id in log_header.eval.dataset.sample_ids
            for epoch_id in range(1, (log_header.eval.config.epochs or 1) + 1)
        ]
        + run_coroutine(recorder_type.read_log_sample_keys(location))
    )

    # loop over samples and epochs
    for sample_id, epoch_id in sample_keys:
        try:
            sample = read_eval_log_sample(
                log_file=log_file,
                id=sample_id,
                epoch=epoch_id,
                resolve_attachments=resolve_attachments,
                format=format,
                exclude_fields=exclude_fields,
            )
            yield sample
        except IndexError:
            if all_samples_required:
                raise


def manifest_eval_log_name(info: EvalLogInfo, log_dir: str, sep: str) -> str:
    # ensure that log dir has a trailing seperator
    if not log_dir.endswith(sep):
        log_dir = f"{log_dir}{sep}"

    # slice off log_dir from the front
    log = info.name.replace(log_dir, "")

    # manifests are web artifacts so always use forward slash
    return log.replace("\\", "/")


def _filter_log_files(
    ls: list[FileInfo],
    formats: list[Literal["eval", "json"]] | None,
    descending: bool,
    sort: bool,
) -> list[FileInfo]:
    extensions = [f".{format}" for format in (formats or ALL_LOG_FORMATS)]
    ordered = (
        sorted(
            ls,
            key=lambda file: file.mtime if file.mtime else 0,
            reverse=descending,
        )
        if sort
        else ls
    )
    return [
        file
        for file in ordered
        if file.type == "file" and is_log_file(file.name, extensions)
    ]


def log_files_from_ls(
    ls: list[FileInfo],
    formats: list[Literal["eval", "json"]] | None = None,
    descending: bool = True,
    sort: bool = True,
) -> list[EvalLogInfo]:
    return [log_file_info(f) for f in _filter_log_files(ls, formats, descending, sort)]


async def log_files_from_ls_async(
    ls: list[FileInfo],
    formats: list[Literal["eval", "json"]] | None = None,
    descending: bool = True,
    sort: bool = True,
) -> list[EvalLogInfo]:
    files = _filter_log_files(ls, formats, descending, sort)
    return await tg_collect([partial(log_file_info_async, f) for f in files])


class LogDestination(NamedTuple):
    """A listed log directory entry and where it is written beneath a target."""

    relative: str
    """The entry's name relative to the log directory, with `/` separators."""

    destination: str
    """Where to write the entry (with `extension`, if given).

    For a local target, the resolved native path that was checked; otherwise
    `relative` joined beneath the target URL.
    """


def resolve_local_path(path: str) -> str:
    """Resolve a path on the local filesystem to the native path writers use.

    Applies to every form fsspec opens locally (a plain path, `file://` or
    `local://`). The result is absolute, with `~` expanded, `file://`
    escapes decoded and symlinks resolved, so a containment check and the
    writer that follows it see the same file. Other URLs are returned
    unchanged.
    """
    if not filesystem(path).is_local():
        return path
    if url_protocol(path) == "file":
        path = local_path(path)
    return os.path.realpath(native_path(path))


def contained_log_destination(
    name: str, log_dir: str, target_dir: str, extension: str | None = None
) -> LogDestination:
    """Place a listed log directory entry beneath a target directory.

    Names listed from a remote store can contain `.` or `..` components,
    an empty component (so the rest reads as absolute) or fsspec's `::`
    URL-chain separator. Such a name is refused rather than normalized. The destination must stay beneath
    `target_dir`. For a local target, both are resolved with
    `resolve_local_path()` first and the resolved destination is returned.

    Args:
        name: Entry name as listed (e.g. `FileInfo.name`).
        log_dir: Listed name of the log directory (e.g. `info(log_dir).name`).
        target_dir: Local path or URL of the directory to write beneath.
        extension: Replaces the entry's extension in the destination.

    Raises:
        ValueError: If `name` is not inside `log_dir`, or would be written
            outside `target_dir`.
    """
    from inspect_ai.util._checkpoint._layout._paths import contained_relative

    prefix = log_dir if log_dir.endswith("/") else f"{log_dir}/"
    if not name.startswith(prefix):
        raise ValueError(f"Log file '{name}' is not inside '{log_dir}'.")
    relative = name[len(prefix) :]
    try:
        contained_relative(relative)
    except ValueError as ex:
        raise ValueError(f"Log file '{name}' has an invalid path: {ex}") from ex
    # fsspec reads "::" as a URL chain, so a writer would open a different path
    if "::" in relative:
        raise ValueError(f"Log file '{name}' has an invalid path: it contains '::'.")

    written = (
        relative
        if extension is None
        else f"{posixpath.splitext(relative)[0]}.{extension}"
    )
    destination = posixpath.join(target_dir, written)
    if filesystem(target_dir).is_local():
        root = resolve_local_path(target_dir)
        destination = resolve_local_path(destination)
        try:
            contained = (
                destination != root and os.path.commonpath([root, destination]) == root
            )
        except ValueError:  # different drives on Windows
            contained = False
    else:
        root = posixpath.normpath(target_dir)
        dest = posixpath.normpath(destination)
        contained = dest.startswith(root.rstrip("/") + "/")
    if not contained:
        raise ValueError(f"Log file '{name}' would be written outside '{target_dir}'.")
    return LogDestination(relative=relative, destination=destination)


log_file_pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}[:-]\d{2}[:-]\d{2}.*$"
# Native Inspect filenames always start with a full ISO timestamp
# (date + T + HH[:-]MM[:-]SS); anything shorter must use the header fallback.
_timestamp_prefix_re = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}[:-]\d{2}[:-]\d{2}")


def is_log_file(file: str, extensions: list[str]) -> bool:
    parts = file.replace("\\", "/").split("/")
    name = parts[-1]

    if name.endswith(f".{EVAL_LOG_FORMAT}"):
        return True
    else:
        return re.match(log_file_pattern, name) is not None and any(
            [name.endswith(suffix) for suffix in extensions]
        )


def _try_parse_filename(
    parts: list[str],
) -> tuple[str | None, str | None, str | None]:
    """Parse task/task_id/suffix from filename parts.

    Returns (None, None, None) if the filename does not match
    the expected {timestamp}_{task}_{id} pattern.
    """
    if len(parts) < 2:
        return None, None, None

    if not _timestamp_prefix_re.match(parts[0]):
        return None, None, None

    if len(parts) == 2:
        return parts[1], "", None

    # 3+ parts: {ts}_{task}_{id} or {ts}_{task}_{model}_{id}
    last_idx = 3 if len(parts) > 3 else 2
    task = parts[1]
    part3 = parts[last_idx].split("-")
    task_id = part3[0]
    suffix = part3[1] if len(part3) > 1 else None
    return task, task_id, suffix


def _try_read_header(
    name: str,
) -> tuple[str | None, str | None, str | None]:
    """Read task/task_id from the eval log header (sync). Returns (None, None, None) on error."""
    try:
        log = read_eval_log(name, header_only=True)
        return log.eval.task, log.eval.task_id, None
    except Exception as e:
        logger.debug(f"Failed to read header from {name}: {e}")
        return None, None, None


async def _try_read_header_async(
    name: str,
) -> tuple[str | None, str | None, str | None]:
    """Read task/task_id from the eval log header (async). Returns (None, None, None) on error."""
    try:
        log = await read_eval_log_async(name, header_only=True)
        return log.eval.task, log.eval.task_id, None
    except Exception as e:
        logger.debug(f"Failed to read header from {name}: {e}")
        return None, None, None


def _filename_parts(info: FileInfo) -> list[str]:
    basename = os.path.splitext(info.name)[0]
    return basename.split("/").pop().split("_")


def _build_log_info(
    info: FileInfo,
    task: str | None,
    task_id: str | None,
    suffix: str | None,
) -> "EvalLogInfo":
    return EvalLogInfo(
        name=info.name,
        type=info.type,
        size=info.size,
        mtime=info.mtime,
        task=task or "",
        task_id=task_id or "",
        suffix=suffix,
    )


def log_file_info(info: FileInfo) -> "EvalLogInfo":
    parts = _filename_parts(info)
    task, task_id, suffix = _try_parse_filename(parts)
    if task is None:
        task, task_id, suffix = _try_read_header(info.name)
    return _build_log_info(info, task, task_id, suffix)


async def log_file_info_async(info: FileInfo) -> "EvalLogInfo":
    parts = _filename_parts(info)
    task, task_id, suffix = _try_parse_filename(parts)
    if task is None:
        task, task_id, suffix = await _try_read_header_async(info.name)
    return _build_log_info(info, task, task_id, suffix)


def eval_log_json(log: EvalLog) -> bytes:
    # serialize to json (ignore values that are unserializable)
    # these values often result from solvers using metadata to
    # pass around 'live' objects -- this is fine to do and we
    # don't want to prevent it at the serialization level
    return to_json_safe(log)


def eval_log_json_str(log: EvalLog) -> str:
    return eval_log_json(log).decode()


def without_merged_shards(
    logs: list[EvalLogInfo], fs_options: dict[str, Any] = {}
) -> list[EvalLogInfo]:
    """Leave out shard logs that a finished merged log already covers.

    Reads the header of each merged log that could hide a shard; see
    :func:`~inspect_ai.log._shard_listing.filter_merged_shards` for the rule.

    Args:
        logs: The listing.
        fs_options: Options for the filesystem the logs were listed from
            (e.g. credentials, anonymous access, or an endpoint), used to
            read the merged logs' headers.
    """
    merged = merged_logs_to_check(logs)
    if fs_options:
        headers = [_read_header(log.name, fs_options) for log in merged]
    else:
        headers = read_eval_log_headers(merged)
    finished = {
        log.name for log, header in zip(merged, headers) if header.status == "success"
    }
    return filter_merged_shards(logs, finished).logs


def _read_header(location: str, fs_options: dict[str, Any]) -> EvalLog:
    with file(location, "rb", fs_options=fs_options) as f:
        return read_eval_log(f, header_only=True)


def write_log_listing(
    log_dir: str,
    *,
    logs: list[EvalLogInfo] | None = None,
    filename: str = "listing.json",
    output_dir: str | None = None,
    fs_options: dict[str, Any] = {},
    hide_merged_shards: bool = True,
) -> None:
    """Write a listing file for a log directory.

    A listing file is a thinned manifest summarizing the logs in the directory (but with much less information than a full manifest of headers).

    Args:
      log_dir (str): Log directory to write overview for.
      logs (list[EvalLogInfo] | None): Pre-fetched log list (defaults to listing log_dir).
      filename (str): Manifest filename (defaults to "overview.json")
      output_dir (str | None): Output directory for manifest (defaults to log_dir)
      fs_options (dict[str,Any]): Optional. Additional arguments to pass through
        to the filesystem provider (e.g. `S3FileSystem`).
      hide_merged_shards (bool): Leave out shard logs that a finished merged
        log already covers, as the view server's listing does.
    """
    # resolve log dir to full path
    fs = filesystem(log_dir)
    log_dir_uri = fs.dir_as_uri(log_dir)
    log_dir = fs.dir_location(log_dir)

    # list eval logs
    if logs is None:
        logs = list_eval_logs(log_dir)

    if hide_merged_shards:
        logs = without_merged_shards(logs)
    headers = dict(zip([log.name for log in logs], read_eval_log_headers(logs)))

    # resolve to overview (make filenames relative to the log dir)
    file_overviews = {
        manifest_eval_log_name(log, log_dir_uri, fs.sep): to_overview(headers[log.name])
        for log in logs
    }

    # form target path and write
    output_dir = output_dir or log_dir
    fs = filesystem(output_dir)
    manifest = f"{output_dir}{fs.sep}{filename}"
    write_log_dir_file(manifest, to_json_safe(file_overviews), fs_options)


def to_overview(header: EvalLog) -> LogOverview:
    """Convert an EvalLog header to a thinned overview."""
    # Get the primary metric if it exists
    resolved_headline = headline_metric(header)
    primary_metric: EvalMetric | None = (
        resolved_headline.metric if resolved_headline else None
    )

    # a role bound to a list of models is shown as comma-separated names
    # (LogOverview keeps a flat string per role)
    model_roles = (
        {
            role: ",".join(mc.model for mc in (cfg if isinstance(cfg, list) else [cfg]))
            for role, cfg in header.eval.model_roles.items()
        }
        if header.eval.model_roles
        else None
    )

    return LogOverview(
        eval_id=header.eval.eval_id,
        run_id=header.eval.run_id,
        task=header.eval.task,
        task_id=header.eval.task_id,
        task_version=header.eval.task_version,
        version=header.version,
        status=header.status,
        invalidated=header.invalidated,
        error=header.error,
        model=header.eval.model,
        model_roles=model_roles,
        started_at=header.stats.started_at,
        completed_at=header.stats.completed_at,
        primary_metric=primary_metric,
    )


def _normalize_excluded_fields(exclude_fields: set[str] | None) -> set[str] | None:
    if exclude_fields:
        if "events" not in exclude_fields:
            # events_data is needed to resolve refs in events
            exclude_fields = exclude_fields - {"events_data"}
        else:
            # no events means events_data is useless, and timelines cannot be
            # resolved (their event references point back into the events)
            exclude_fields = exclude_fields | {"events_data", "timelines"}
    return exclude_fields


def _resolve_sample_for_read(
    sample: "EvalSample",
    resolve_attachments: bool | Literal["full", "core"],
) -> "EvalSample":
    """Apply read-time event resolution and bind timelines to final events."""
    if resolve_attachments:
        sample = resolve_sample_attachments(sample, resolve_attachments)
    else:
        sample = resolve_sample_events_data(sample)
    return rebind_sample_timelines(sample)
