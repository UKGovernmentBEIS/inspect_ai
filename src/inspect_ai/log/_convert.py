import os
import posixpath
from logging import getLogger
from typing import Literal

import anyio

from inspect_ai._util._async import run_coroutine
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import exists, filesystem
from inspect_ai._util.log_layout import merged_log_for_shard
from inspect_ai.log import resolve_sample_attachments
from inspect_ai.log._condense import condense_sample
from inspect_ai.log._file import (
    contained_log_destination,
    log_files_from_ls,
    read_eval_log,
    read_eval_log_async,
    resolve_local_path,
    without_excluded_dirs,
    write_eval_log,
)
from inspect_ai.log._formats._common import resolve_output_dir
from inspect_ai.log._formats.atif import check_atif_status, write_atif_log
from inspect_ai.log._formats.eee import EEEOptions, check_eee_status, write_eee_async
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
        if exists(output_file) and not overwrite:
            raise FileExistsError(
                f"Output file {output_file} already exists (use --overwrite to overwrite existing files)"
            )

        # do a full read/write (normalized deprecated constructs and adds sample summaries)
        if stream:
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

    fs = filesystem(path)
    if not fs.exists(path):
        raise PrerequisiteError(f"Error: path '{path}' does not exist.")
    output_dir = resolve_output_dir(output_dir)

    # (log, its ATIF directory); EEE writes every log into the output_dir root
    if fs.info(path).type == "file":
        stem = posixpath.splitext(posixpath.basename(path.replace("\\", "/")))[0]
        logs = [(path, f"{output_dir}/{stem}")]
        is_dir = False
    else:
        root_dir = fs.info(path).name
        files = without_excluded_dirs(fs.ls(path, recursive=True), path, fs)
        logs = [
            (
                info.name,
                posixpath.splitext(
                    contained_log_destination(
                        info.name, root_dir, output_dir
                    ).destination
                )[0],
            )
            for info in log_files_from_ls(files, None, True)
        ]
        is_dir = True

    async def convert(log: str, atif_dir: str) -> None:
        if is_dir:
            if merged_log_for_shard(log) is not None:
                logger.warning(
                    f"Skipping shard log {log}: a shard log covers only its own "
                    "samples. Convert the merged log."
                )
                return
            header = await read_eval_log_async(log, header_only=True)
            try:
                if isinstance(to, EEEOptions):
                    check_eee_status(header, log)
                else:
                    check_atif_status(header, log)
            except ValueError as ex:
                logger.warning(f"Skipping log: {ex}")
                return
        if isinstance(to, EEEOptions):
            await write_eee_async(log, output_dir, to, overwrite)
        else:
            await write_atif_log(log, atif_dir, overwrite)

    display().print("Converting log files...")
    with display().progress(total=len(logs)) as p:
        for log, atif_dir in logs:
            run_coroutine(convert(log, atif_dir))
            p.update()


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
    # read before log_init: an in-place conversion flushes over the input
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
