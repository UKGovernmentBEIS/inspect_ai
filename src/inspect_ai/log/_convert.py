import os
import re
import shutil
import tempfile
from logging import getLogger
from typing import Any, Literal

import anyio
from rich.markup import escape

from inspect_ai._util._async import run_coroutine
from inspect_ai._util.asyncfiles import is_s3_filename, s3_bucket_and_key
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import (
    chained_url_target,
    exists,
    filesystem,
    local_path,
)
from inspect_ai._util.path import native_path
from inspect_ai.log import resolve_sample_attachments
from inspect_ai.log._condense import condense_sample
from inspect_ai.log._file import (
    contained_log_destination,
    list_eval_logs,
    log_files_from_ls,
    read_eval_log,
    read_eval_log_async,
    resolve_local_path,
    without_excluded_dirs,
    without_merged_shards,
    write_eval_log,
)
from inspect_ai.log._formats._common import UnsupportedLogStatus, source_path
from inspect_ai.log._formats.atif import atif_dir, write_atif_async
from inspect_ai.log._formats.eee import EEEOptions, write_eee_async
from inspect_ai.log._recorders import create_recorder_for_location
from inspect_ai.log._recorders.create import recorder_type_for_location
from inspect_ai.log._resolve import resolve_sample_events_data

logger = getLogger(__name__)


def convert_eval_logs(
    path: str,
    to: Literal["eval", "json", "atif"] | EEEOptions,
    output_dir: str,
    overwrite: bool = False,
    resolve_attachments: bool | Literal["full", "core"] = False,
    stream: int | bool = False,
) -> None:
    """Convert between log file formats.

    Convert log file(s) to a target format.

    Args:
        path (str): Path to source log file(s). Should be either a single
            log file or a directory containing log files.
        to (Literal["eval", "json", "atif"] | EEEOptions): Format to convert to.
            For `"eval"` and `"json"`, every log is read and rewritten in this
            format (including a log already in it), which updates logs from
            older Inspect versions to the current format (e.g. normalizing
            deprecated constructs and, for `.eval` output, adding sample
            summaries) rather than copying them byte-for-byte. `"atif"` writes
            Agent Trajectory Interchange Format files (see `write_atif()`), and
            an `EEEOptions` writes Every Eval Ever files (see `write_eee()`).
            A directory conversion to `"atif"` or EEE skips logs whose status
            the target does not convert, with a warning.
        output_dir (str): Output directory to write converted log file(s) to.
        overwrite (bool): Overwrite existing log files (defaults to `False`,
            raising an error if the output file path already exists).
        resolve_attachments (bool): Resolve attachments (duplicated content blocks)
            to their full content. Not used with `"atif"` or EEE (which always
            resolve attachments in full).
        stream (int | bool): Stream samples through the conversion process instead of
            reading the entire log into memory. Useful for large logs. Not used
            with `"atif"` or EEE (which convert samples one at a time).
    """
    from inspect_ai._display import display

    if isinstance(to, EEEOptions) or to == "atif":
        if resolve_attachments or stream:
            raise ValueError(
                "resolve_attachments and stream do not apply to the 'atif' and "
                "'eee' targets."
            )
        _convert_to_format(path, to, output_dir, overwrite)
        return

    # confirm that path exists
    fs = filesystem(path)
    if not fs.exists(path):
        raise PrerequisiteError(f"Error: path '{path}' does not exist.")

    # normalise output dir and ensure it exists
    output_dir = resolve_local_path(output_dir)
    output_fs = filesystem(output_dir)
    if output_dir.endswith(fs.sep):
        output_dir = output_dir[:-1]
    output_fs.mkdir(output_dir, exist_ok=True)

    # convert a single file (input file is relative to the 'path')
    def convert_file(input_file: str, output_file: str | None = None) -> None:
        # compute input and ensure output dir exists
        input_name, _ = os.path.splitext(input_file)
        input_dir = os.path.dirname(input_name.replace("\\", "/"))

        # Compute paths, handling directories being converted
        # and files being converted specially
        path_is_dir = fs.info(path).type == "directory"
        if path_is_dir:
            target_dir = f"{output_dir}{output_fs.sep}{input_dir}"
            input_file = f"{path}{fs.sep}{input_file}"
            output_file_basename = input_name
        else:
            target_dir = output_dir
            output_file_basename = os.path.basename(input_name)

        output_fs.mkdir(target_dir, exist_ok=True)

        # compute full output file and enforce overwrite
        if output_file is None:
            output_file = f"{output_dir}{output_fs.sep}{output_file_basename}.{to}"
        _refuse_linked_output(input_file, output_file, stream)
        if exists(output_file) and not overwrite:
            raise FileExistsError(
                f"Output file {output_file} already exists (use --overwrite to overwrite existing files)"
            )

        # do a full read/write (normalized deprecated constructs and adds sample summaries)
        if stream:
            if _is_same_log_file(input_file, output_file):
                _stream_convert_file_in_place(
                    input_file, output_file, resolve_attachments, stream
                )
            else:
                run_coroutine(
                    _stream_convert_file(
                        input_file,
                        output_file,
                        output_dir,
                        resolve_attachments,
                        stream,
                    )
                )
        else:
            log = read_eval_log(input_file, resolve_attachments=resolve_attachments)
            write_eval_log(log, output_file)

    if fs.info(path).type == "file":
        convert_file(path)
    else:
        root_dir = fs.info(path).name
        files = without_excluded_dirs(fs.ls(path, recursive=True), path, fs)
        eval_logs = log_files_from_ls(files, None, True)
        destinations = [
            contained_log_destination(eval_log.name, root_dir, output_dir, extension=to)
            for eval_log in eval_logs
        ]
        display().print("Converting log files...")
        with display().progress(total=len(destinations)) as p:
            for destination in destinations:
                convert_file(destination.relative, destination.destination)
                p.update()


def _convert_to_format(
    path: str,
    to: Literal["atif"] | EEEOptions,
    output_dir: str,
    overwrite: bool,
) -> None:
    from inspect_ai._display import display

    path = source_path(path)
    fs = filesystem(path)
    if not fs.exists(path):
        raise PrerequisiteError(f"Error: path '{path}' does not exist.")

    is_dir = fs.info(path).type != "file"
    logs = (
        [native_path(info.name) for info in without_merged_shards(list_eval_logs(path))]
        if is_dir
        else [path]
    )

    if to == "atif":
        _check_atif_dirs(logs, output_dir)

    async def convert(log: str) -> None:
        try:
            if isinstance(to, EEEOptions):
                await write_eee_async(log, output_dir, to, overwrite)
            else:
                await write_atif_async(log, output_dir, overwrite)
        except UnsupportedLogStatus as ex:
            if not is_dir:
                raise
            logger.warning(f"Skipping log: {ex}")

    display().print("Converting log files...")
    with display().progress(total=len(logs)) as p:
        for log in logs:
            run_coroutine(convert(log))
            p.update()


def _check_atif_dirs(logs: list[str], output_dir: str) -> None:
    """Raise when two logs would write to one ATIF directory (logs with one stem)."""
    by_dir: dict[str, list[str]] = {}
    for log in logs:
        by_dir.setdefault(atif_dir(log, output_dir), []).append(log)
    shared = {target: names for target, names in by_dir.items() if len(names) > 1}
    if shared:
        raise ValueError(
            "These logs would write to one ATIF directory, since a log's ATIF "
            "directory is named from its file name: "
            + "; ".join(
                f"{target}: {', '.join(names)}" for target, names in shared.items()
            )
            + ". Convert them separately, to different output directories."
        )


def _refuse_linked_output(
    input_file: str, output_file: str, stream: int | bool
) -> None:
    """Report a symbolic link at a local output file before the log is converted.

    The write does not go through a link: it refuses one made before it
    starts and replaces one made later. So this check only saves converting
    the log first. It runs before the check for an existing output, since
    `--overwrite` does not get past a link.

    Not checked, and unchanged: a streamed conversion that is treated as
    writing a log onto its own location (see `_is_same_log_file()`), which
    replaces the file the link points to; and the directory form, where each
    output path is resolved before it gets here, so a link is written through.
    """
    if not (
        filesystem(output_file).is_local() and os.path.islink(local_path(output_file))
    ):
        return
    if stream and _is_same_log_file(input_file, output_file):
        return
    raise PrerequisiteError(
        f"The output path {escape(output_file)} is a symbolic link."
    )


def _is_same_log_file(input_file: str, output_file: str) -> bool:
    """Whether writing `output_file` would replace `input_file`.

    Local paths are resolved with `resolve_local_path()` (so `~`, `file://`
    and `local://` spellings and symlinks are handled) and compared with
    `os.path.samefile()`, which also detects hard links. Remote paths are
    the same file when they use the same fsspec filesystem class (which
    covers protocol aliases such as `s3://` and `s3a://`), the backend
    normalizes them to the same path (so `memory://logs/x` and
    `memory:///logs/x` match) up to repeated, leading and trailing slashes,
    and they reach the same store (see `_same_remote_store()`). An S3 URL
    also matches on the bucket and key inspect's own S3 I/O reads and writes
    (see `_remote_paths()`). A chained URL such as `simplecache::s3://b/x`
    is compared by the filesystem and path fsspec resolves it to (see
    `chained_url_target()`).
    """
    chained = "::" in input_file + output_file
    try:
        input_file = chained_url_target(input_file)
        output_file = chained_url_target(output_file)
        input_fs = filesystem(input_file)
        output_fs = filesystem(output_file)
    except Exception:
        if not chained:
            raise
        # a chain whose target can't be opened on its own (its rebuilt URL
        # loses an Azure account or a WebHDFS host) may still name the input
        return True
    if input_fs.is_local() and output_fs.is_local():
        output_path = resolve_local_path(output_file)
        return os.path.exists(output_path) and os.path.samefile(
            resolve_local_path(input_file), output_path
        )
    if type(input_fs.fs) is not type(output_fs.fs):
        return False
    if not _remote_paths(input_file, input_fs.fs) & _remote_paths(
        output_file, output_fs.fs
    ):
        return False
    return _same_remote_store(input_file, input_fs.fs, output_file, output_fs.fs)


def _remote_paths(url: str, fs: Any) -> set[str]:
    """The paths a remote URL may name, compared with `_comparable_path()`.

    One is the path fsspec reads and writes. For S3 there is also the bucket
    and key from `s3_bucket_and_key()`, which inspect's own S3 I/O uses and
    which leaves out a query or fragment that fsspec keeps (so
    `s3://bucket/x#` and `s3://bucket/x` are one object to that I/O). URLs
    that share any path count as the same file.
    """
    paths = {_comparable_path(fs._strip_protocol(url))}
    if is_s3_filename(url):
        paths.add(_comparable_path("/".join(s3_bucket_and_key(url))))
    return paths


def _comparable_path(path: str) -> str:
    """A remote path with repeated, leading and trailing slashes removed.

    fsspec keeps an extra slash that inspect's own I/O does not:
    `s3_bucket_and_key()` drops the slashes at the start of an S3 key, so
    `s3://bucket//logs/x` and `s3://bucket/logs/x` are one object. Paths that
    differ only in slashes count as the same file on every backend, even
    where `//x` is a key of its own (as on Azure or in memory). That can
    refuse a separate destination but never replaces the input.
    """
    return re.sub("/+", "/", path).strip("/")


# Filesystem options that pick the endpoint whatever the URL names: adlfs
# connects with a connection string whenever one is set, and to account_host
# when given, so the account in the URL no longer says which store is used.
_ENDPOINT_OPTIONS = ("connection_string", "account_host")

# URL parts that say who connects rather than where. They do not change which
# object a path names, so the store comparison leaves them out.
_URL_CREDENTIAL_OPTIONS = frozenset({"user", "username", "password", "token"})


def _same_remote_store(
    input_file: str, input_fs: Any, output_file: str, output_fs: Any
) -> bool:
    """Whether two URLs for one fsspec filesystem class may reach the same store.

    Some backends keep part of the store's location out of the stripped path
    and read it from the URL with `_get_kwargs_from_urls()` instead: adlfs
    reads the storage account this way, and WebHDFS the host and port. The
    URLs reach different stores when both state such an option with
    different values. Host and account names are compared without case or a
    trailing dot, as DNS compares them. An option only one URL states can't
    tell them apart, so they count as the same store, and an in-place
    conversion is refused rather than risked. The URLs can't tell the stores
    apart either when a filesystem option picks the endpoint (see
    `_ENDPOINT_OPTIONS`), such as an Azure connection string. Two names for
    one host (a DNS alias, or a name and its IP address) can't be recognised
    from the URLs.
    """
    if any(
        getattr(fs, option, None) or fs.storage_options.get(option)
        for fs in (input_fs, output_fs)
        for option in _ENDPOINT_OPTIONS
    ):
        return True
    fs_class = type(input_fs)
    input_options = url_store_options(fs_class, input_file)
    output_options = url_store_options(fs_class, output_file)
    shared = (input_options.keys() & output_options.keys()) - _URL_CREDENTIAL_OPTIONS
    for option in shared:
        input_value = input_options[option]
        output_value = output_options[option]
        if None not in (input_value, output_value) and input_value != output_value:
            return False
    return True


def url_store_options(fs_class: Any, url: str) -> dict[str, Any]:
    """The filesystem options `fs_class` reads from `url`, such as an Azure account.

    Values are as `store_option_value()` gives them.
    """
    options: dict[str, Any] = fs_class._get_kwargs_from_urls(url)  # noqa: SLF001  # dec-17-2026 baseline
    return {name: store_option_value(name, value) for name, value in options.items()}


def store_option_value(name: str, value: Any) -> Any:
    """A filesystem option's value in the form two of them are compared in.

    Host and account names are folded as DNS compares them (no case, no
    trailing dot), so two spellings of one name are equal. A user name,
    password or token is kept exactly as given.
    """
    if isinstance(value, str) and name not in _URL_CREDENTIAL_OPTIONS:
        return value.casefold().rstrip(".")
    return value


def _stream_convert_file_in_place(
    input_file: str,
    output_file: str,
    resolve_attachments: bool | Literal["full", "core"],
    stream: int | Literal[True],
) -> None:
    """Stream-convert a log onto its own location.

    Streaming flushes the output every few samples, while later samples are
    still read from the input. So the conversion is written to a temporary
    file next to the output, and the output is replaced only once the
    conversion has finished. A failed or cancelled conversion leaves the
    input as it was.

    Remote logs are refused, as the filesystem layer offers no atomic
    replace for every remote store.
    """
    if not filesystem(output_file).is_local():
        raise PrerequisiteError(
            f"Error: cannot convert log '{input_file}' in place with "
            f"--stream, as the output '{output_file}' is, or may be, the same "
            "object. Write the converted log to a different --output-dir, "
            "or convert without --stream."
        )

    # resolved the same way as in _is_same_log_file(); a symlink resolves to
    # its referent, which is replaced rather than the link
    target = resolve_local_path(output_file)
    # a temporary directory keeps the log file name (and so its format) and
    # sits on the same filesystem as the target, so os.replace() is atomic
    temp_dir = tempfile.mkdtemp(prefix=".inspect_convert_", dir=os.path.dirname(target))
    try:
        temp_file = os.path.join(temp_dir, os.path.basename(local_path(output_file)))
        run_coroutine(
            _stream_convert_file(
                input_file, temp_file, temp_dir, resolve_attachments, stream
            )
        )
        shutil.copymode(target, temp_file)
        os.replace(temp_file, target)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


async def _stream_convert_file(
    input_file: str,
    output_file: str,
    output_dir: str,
    resolve_attachments: bool | Literal["full", "core"],
    stream: int | Literal[True],
) -> None:
    input_recorder = recorder_type_for_location(input_file)
    output_recorder = create_recorder_for_location(output_file, output_dir)

    sample_map = await input_recorder.read_log_sample_ids(input_file)

    concurrent_limit = len(sample_map) if stream is True else stream
    semaphore = anyio.Semaphore(concurrent_limit)
    samples_processed = 0

    async def _convert_sample(sample_id: str | int, epoch: int) -> None:
        async with semaphore:
            sample = await input_recorder.read_log_sample(input_file, sample_id, epoch)
            if resolve_attachments:
                sample = resolve_sample_attachments(sample, resolve_attachments)
            else:
                # Must resolve message pool refs before re-condensing,
                # otherwise condense_sample will overwrite pools with empty lists
                sample = resolve_sample_events_data(sample)
            sample = condense_sample(sample)
            await output_recorder.log_sample(
                log_header.eval,
                sample,
            )

            nonlocal samples_processed
            samples_processed += 1
            # Flush periodically to avoid too much buffering
            if samples_processed % concurrent_limit == 0:
                await output_recorder.flush(log_header.eval)

    log_header = await read_eval_log_async(
        input_file, header_only=True, resolve_attachments=resolve_attachments
    )
    reductions = await input_recorder.read_log_reductions(input_file)
    await output_recorder.log_init(log_header.eval, location=output_file)
    await output_recorder.log_start(log_header.eval, log_header.plan)

    async with anyio.create_task_group() as tg:
        for sample_id, epoch in sample_map:
            tg.start_soon(_convert_sample, sample_id, epoch)

    await output_recorder.log_finish(
        log_header.eval,
        log_header.status,
        log_header.stats,
        log_header.results,
        reductions,
        error=log_header.error,
        invalidated=log_header.invalidated,
        log_updates=log_header.log_updates,
        config_updates=log_header.config_updates,
        total_samples=log_header.total_samples,
    )
