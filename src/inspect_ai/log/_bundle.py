import html
import logging
import math
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from inspect_ai._util.atomic_write import write_in_place
from inspect_ai._util.error import PrerequisiteError, pip_dependency_error
from inspect_ai._util.file import FileSystem, absolute_file_path, filesystem
from inspect_ai._view._csp import read_content_security_policy

from ._file import (
    contained_log_destination,
    log_files_from_ls,
    without_excluded_dirs,
    without_merged_shards,
    write_log_listing,
)

# INSPECT_VIEW_BUNDLE_OUT_DIR

logger = logging.getLogger(__name__)


def _dist_dir() -> str:
    from inspect_ai._view._dist import resolve_dist_directory

    return resolve_dist_directory().as_posix()


def _push_bundle_to_hf(
    working_dir: str,
    repo_id: str,
    fs_options: dict[str, Any] = {},
) -> None:
    from inspect_ai._display import display

    try:
        from huggingface_hub import HfApi
    except ImportError:
        raise pip_dependency_error(
            "HuggingFace Hub upload", ["huggingface_hub"]
        ) from None

    api = HfApi()
    repo_id = hf_repo_id(repo_id)

    api.create_repo(
        repo_id=repo_id,
        repo_type="space",
        space_sdk="static",
        private=fs_options.get("private", True),  # default to Private
        exist_ok=True,
    )

    api.upload_folder(
        folder_path=working_dir,
        repo_id=repo_id,
        repo_type="space",
    )
    display().print(f"View at: https://huggingface.co/spaces/{repo_id}")


def is_hf_target(output_dir: str) -> bool:
    """An 'hf/<user>/<space>' target uploads to a Hugging Face space rather than writing to a filesystem path."""
    return output_dir.startswith("hf/")


def hf_repo_id(output_dir: str) -> str:
    """Extract the Hugging Face repo id from an 'hf/' output target."""
    return output_dir.removeprefix("hf/")


def _check_hf_space_exists(repo_id: str) -> bool:
    from huggingface_hub import HfApi

    api = HfApi()
    try:
        api.repo_info(repo_id=repo_id, repo_type="space")
        return True
    except Exception:
        return False


def bundle_log_dir(
    log_dir: str | None = None,
    output_dir: str | None = None,
    overwrite: bool = False,
    fs_options: dict[str, Any] = {},
) -> None:
    r"""Bundle a log_dir into a statically deployable viewer

    Args:
        log_dir: (str | None): The log_dir to bundle
        output_dir: (str | None): The directory to place bundled output. If no directory
            is specified, the env variable `INSPECT_VIEW_BUNDLE_OUTPUT_DIR` will be used.
            If the path starts with 'hf/', it will be uploaded to HuggingFace Hub.
        overwrite: (bool): Optional. Whether to overwrite files in the output directory.
            Defaults to False.
        fs_options (dict[str, Any]): Optional. Additional arguments to pass through
            to the filesystem provider (e.g. `S3FileSystem`).
    """
    # resolve the log directory
    if not log_dir:
        log_dir = os.getenv("INSPECT_LOG_DIR", "./logs")

    # resolve the output directory
    if not output_dir:
        output_dir = os.getenv("INSPECT_VIEW_BUNDLE_OUTPUT_DIR", "")
    if output_dir == "":
        raise PrerequisiteError("You must provide an 'output_dir'")

    # Bundling copies log_dir into output_dir, so an output_dir inside
    # log_dir would make the bundle part of its own input on the next run.
    # Skip the check for Hugging Face targets: they are assembled in a temp
    # dir and uploaded, so there is no local output path to contain — and
    # resolving 'hf/...' as a relative local path here is what produced the
    # spurious subdirectory error in #4743.
    if not is_hf_target(output_dir):
        log_fs = filesystem(log_dir, fs_options)
        log_dir_abs = absolute_file_path(log_dir).rstrip(log_fs.sep) + log_fs.sep
        output_dir_abs = absolute_file_path(output_dir).rstrip(log_fs.sep) + log_fs.sep
        if output_dir_abs.startswith(log_dir_abs):
            raise PrerequisiteError(
                f"The output directory '{output_dir}' cannot be a subdirectory of the log directory '{log_dir}'"
            )

    # ensure output_dir doesn't exist
    if is_hf_target(output_dir):
        if _check_hf_space_exists(hf_repo_id(output_dir)) and not overwrite:
            raise PrerequisiteError(
                f"The HuggingFace space '{hf_repo_id(output_dir)}' already exists. Choose another output directory or use 'overwrite' to overwrite the directory and contents"
            )
    else:
        if filesystem(output_dir, fs_options).exists(output_dir) and not overwrite:
            raise PrerequisiteError(
                f"The output directory '{output_dir}' already exists. Choose another output directory or use 'overwrite' to overwrite the directory and contents"
            )

    from inspect_ai._display import display

    display().print(f"Creating view bundle in '{output_dir}'")
    with display().progress(total=500) as p:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as working_dir:
            # prepare viewer assets
            log_dir_name = "logs"
            _prepare_viewer(
                working_dir,
                log_dir=log_dir_name,
                abs_log_dir=absolute_file_path(log_dir),
            )
            p.update(25)

            # create a logs dir and copy logs into it
            view_logs_dir = os.path.join(working_dir, log_dir_name)
            os.makedirs(view_logs_dir)
            copy_log_files(log_dir, view_logs_dir, p.update, fs_options)
            p.update(25)

            # the copies' mtimes no longer order shards against their merged
            # log, so covered shards were left out when copying instead
            write_log_listing(view_logs_dir, hide_merged_shards=False)
            p.update(25)

            if is_hf_target(output_dir):
                _push_bundle_to_hf(working_dir, output_dir, fs_options)
            else:
                move_output(working_dir, output_dir, p.update, fs_options)
            p.complete()
    display().print(f"View bundle '{output_dir}' created")


def copy_dir_contents(source_dir: str, dest_dir: str) -> None:
    for root, _dirs, files in os.walk(source_dir):
        # Calculate the relative path from the source directory
        relative_path = os.path.relpath(root, source_dir)

        # Create the corresponding directory in the destination
        dest_path = os.path.join(dest_dir, relative_path)
        if not os.path.exists(dest_path):
            os.makedirs(dest_path)

        # Copy all files in the current directory
        for file in files:
            src_file_path = os.path.join(root, file)
            dest_file_path = os.path.join(dest_path, file)
            shutil.copy2(src_file_path, dest_file_path)


_HEAD_OPEN_TAG = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)


def _insert_content_security_policy(index_contents: str, policy: str) -> str:
    """Insert a CSP `<meta>` as the first child of `<head>`.

    It must come first so it governs the inline scripts that follow (the
    theme bootstrap). `frame-ancestors` is not added: a `<meta>` policy
    ignores it.
    """
    head = _HEAD_OPEN_TAG.search(index_contents)
    if head is None:
        raise RuntimeError(
            "Unable to apply the viewer Content-Security-Policy: the viewer "
            "index.html has no <head> element."
        )
    # Escape only what a double-quoted attribute needs: leaving the policy's
    # many `'` literal keeps `<meta charset>` well inside the first 1024
    # bytes, where browsers look for it.
    content = html.escape(policy, quote=False).replace('"', "&quot;")
    meta = f'<meta http-equiv="Content-Security-Policy" content="{content}" />'

    return f"{index_contents[: head.end()]}\n    {meta}{index_contents[head.end() :]}"


def inject_configuration(
    html_file: str,
    log_dir: str,
    abs_log_dir: str | None = None,
    content_security_policy: str | None = None,
) -> None:
    # update the index html to embed the log_dir
    with open(html_file, "r") as file:
        index_contents = file.read()

    if content_security_policy is not None:
        index_contents = _insert_content_security_policy(
            index_contents, content_security_policy
        )

    # inject the log dir information into the viewer html
    # so it will load directly
    context: dict[str, str] = {"log_dir": log_dir}
    if abs_log_dir is not None:
        context["abs_log_dir"] = abs_log_dir
    import json

    context_json = json.dumps(context)
    content = index_contents.replace(
        "</head>",
        f'  <script id="log_dir_context" type="application/json">{context_json}</script>\n  </head>',
    )

    # Open the file for writing to save the updated content
    with open(html_file, "w") as file:
        file.write(content)


def write_robots_txt(dir: str) -> None:
    # Full path to the robots.txt file
    file_path = os.path.join(dir, "robots.txt")

    # Content for the robots.txt file
    content = """User-agent: *
Disallow: /
"""

    # Write the content to the file
    with open(file_path, "w") as f:
        f.write(content)


def _prepare_viewer(
    working_dir: str, log_dir: str, abs_log_dir: str | None = None
) -> None:
    """Prepare viewer assets in a working directory."""
    copy_dir_contents(_dist_dir(), working_dir)
    inject_configuration(
        os.path.join(working_dir, "index.html"),
        log_dir=log_dir,
        abs_log_dir=abs_log_dir,
        content_security_policy=read_content_security_policy(Path(working_dir)),
    )
    write_robots_txt(working_dir)


def copy_file_to_bundle(
    file_path: str, base_log_dir: str, target_dir: str, log_fs: Any
) -> None:
    """Copy a single file to the bundle target directory."""
    output_path = contained_log_destination(
        file_path, base_log_dir, target_dir
    ).destination

    # Make directories containing output_path if they don't exist.
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    # Copy log to output_path
    log_fs.get_file(file_path, output_path)


def _local_real_path(path: str, log_fs: FileSystem) -> str:
    """The file a local filesystem opens for `path`, with links resolved.

    The name is read the way the filesystem's own copy reads it (fsspec's
    `_strip_protocol`), which keeps `#`, `?` and `%` in a name as written.
    """
    return os.path.realpath(str(log_fs.fs._strip_protocol(path)))


def _inside_log_dir(file_path: str, log_dir: str, log_fs: FileSystem) -> bool:
    """Whether a file listed from a local log directory really is inside it.

    A symbolic link (or, on Windows, a junction) in a log directory can point
    anywhere, and copying through it would put a file from outside the log
    directory into the bundle. Both paths are compared after links are
    resolved, so a link that stays inside the log directory is fine, as is a
    log directory that is itself a link. Both are resolved with the log
    directory's own filesystem, the one that does the copy. Remote stores
    have no links, so their files are always inside.
    """
    if not log_fs.is_local():
        return True
    root = os.path.normcase(_local_real_path(log_dir, log_fs))
    resolved = os.path.normcase(_local_real_path(file_path, log_fs))
    try:
        return os.path.commonpath([root, resolved]) == root
    except ValueError:
        # different drives on Windows
        return False


def _without_files_outside_log_dir(
    file_paths: list[str], log_dir: str, log_fs: FileSystem
) -> list[str]:
    """Drop files that a link leads out of the log directory, with a warning."""
    inside = []
    for file_path in file_paths:
        if _inside_log_dir(file_path, log_dir, log_fs):
            inside.append(file_path)
        else:
            logger.warning(
                f"Leaving '{file_path}' out of the bundle: it is a link to a "
                f"file outside the log directory '{log_dir}'."
            )
    return inside


def copy_log_files(
    log_dir: str,
    target_dir: str,
    p: Callable[[int], None],
    fs_options: dict[str, Any] = {},
) -> None:
    log_fs = filesystem(log_dir, fs_options)
    if log_fs.exists(log_dir):
        files = without_excluded_dirs(
            log_fs.ls(log_dir, recursive=True), log_dir, log_fs
        )
        # before anything reads a listed file (finding the logs can read a
        # log's header): a link could lead outside log_dir
        candidates = [
            file.name
            for file in files
            if file.type != "directory" and file.name.endswith((".json", ".eval"))
        ]
        outside = set(candidates) - set(
            _without_files_outside_log_dir(candidates, log_dir, log_fs)
        )
        files = [file for file in files if file.name not in outside]
        eval_logs = log_files_from_ls(files, ["json", "eval"], False)
        if len(eval_logs) == 0:
            raise PrerequisiteError(
                f"The log directory {log_dir} doesn't contain any log files."
            )

        eval_logs = without_merged_shards(eval_logs, fs_options)

        # find any eval-set files and move those as well
        eval_set_paths = {
            f"{os.path.dirname(eval_log.name)}/eval-set.json" for eval_log in eval_logs
        }
        eval_set_files = _without_files_outside_log_dir(
            sorted(path for path in eval_set_paths if log_fs.exists(path)),
            log_dir,
            log_fs,
        )

        base_log_dir = log_fs.info(log_dir).name
        with progress_adapter(p, 200, len(eval_logs) + len(eval_set_files)) as tick:
            for eval_log in eval_logs:
                copy_file_to_bundle(eval_log.name, base_log_dir, target_dir, log_fs)
                tick()
            for eval_set_file in eval_set_files:
                copy_file_to_bundle(eval_set_file, base_log_dir, target_dir, log_fs)
                tick()

    else:
        raise PrerequisiteError(f"The log directory {log_dir} doesn't exist.")


def move_output(
    from_dir: str,
    to_dir: str,
    p: Callable[[int], None],
    fs_options: dict[str, Any] = {},
) -> None:
    output_fs = filesystem(to_dir, fs_options)

    # remove any existing target directory
    if output_fs.exists(to_dir):
        output_fs.rm(to_dir, recursive=True)

    # Now copy the files
    dir_contents = list(os.walk(from_dir))

    # count the title files to copy
    total_count = 0
    for root, dirs, files in dir_contents:
        total_count += len(dirs) + len(files)

    with progress_adapter(p, 200, total_count) as tick:
        for root, _dirs, files in dir_contents:
            # The relative path of the file to move
            relative_dir = os.path.relpath(root, from_dir)

            # make sure the directory exists
            dir_path = os.path.join(to_dir, relative_dir)
            if not output_fs.exists(dir_path):
                output_fs.mkdir(dir_path)
            tick()

            # Copy the files, preserving relative mtime ordering
            for _, working_file in sorted(
                (os.stat(os.path.join(root, f)).st_mtime, f) for f in files
            ):
                target_path = (
                    os.path.join(relative_dir, working_file)
                    if relative_dir != "."
                    else working_file
                )

                src = os.path.join(root, working_file)
                dest = os.path.join(to_dir, target_path)
                output_fs.put_file(src, dest)
                tick()


@contextmanager
def progress_adapter(
    p: Callable[[int], None], units: int, total_ticks: int
) -> Iterator[Callable[[], None]]:
    # Allocate 'units' ticks to represent the progress in
    # in 'total_ticks', adjusting the size of the increments based
    # upon the total ticks
    ticks = 0.0
    increment = units / total_ticks

    def tick() -> None:
        nonlocal ticks
        ticks = ticks + increment
        tick_value = math.floor(ticks)
        if tick_value >= 1:
            # increment the count
            p(tick_value)

            # hang on to 'leftover' ticks to accumulate with the next increment
            ticks = ticks - tick_value

    yield tick


def _copy_viewer_to_log_dir(from_dir: str, to_dir: str, output_fs: Any) -> None:
    """Copy viewer files from a local temp directory into the log directory.

    Unlike move_output, this does not remove existing files in the target
    directory, so log files are preserved.
    """
    for root, _dirs, files in os.walk(from_dir):
        relative_dir = os.path.relpath(root, from_dir)

        # ensure target subdirectory exists
        if relative_dir != ".":
            dir_path = os.path.join(to_dir, relative_dir)
            if not output_fs.exists(dir_path):
                output_fs.mkdir(dir_path)

        # copy files
        for file in files:
            src = os.path.join(root, file)
            target = os.path.join(relative_dir, file) if relative_dir != "." else file
            dest = os.path.join(to_dir, target)
            if output_fs.is_local():
                # read before the open empties an existing file
                data = Path(src).read_bytes()
                # the path and the parent directory handling of `put_file`
                local = str(output_fs.fs._strip_protocol(dest))
                # `put_file` made this check, as the open would wait for a reader;
                # a pipe put there after the check is still waited on, as before
                if _is_named_pipe(local):
                    raise shutil.SpecialFileError(f"`{local}` is a named pipe")
                with write_in_place(local, make_parents=output_fs.fs.auto_mkdir) as f:
                    f.write(data)
            else:
                output_fs.put_file(src, dest)


def _is_named_pipe(path: str) -> bool:
    try:
        return stat.S_ISFIFO(os.stat(path).st_mode)
    except OSError:
        return False


def embed_log_dir(
    log_dir: str | None = None,
    fs_options: dict[str, Any] = {},
) -> None:
    r"""Embed a log viewer into a log_dir.

    Places the viewer HTML, assets, listing.json, and robots.txt directly
    in the log_dir alongside the log files. The viewer is configured with
    log_dir="." to read logs from the same directory.
    Requires an HTTP server to function (file:// won't work due to CORS).

    Args:
        log_dir: (str | None): The log_dir to embed the viewer in.
        fs_options (dict[str, Any]): Optional. Additional arguments to pass through
            to the filesystem provider (e.g. `S3FileSystem`).
    """
    from inspect_ai._display import display

    # resolve the log directory
    if not log_dir:
        log_dir = os.getenv("INSPECT_LOG_DIR", "./logs")

    # resolve paths
    log_dir = absolute_file_path(log_dir)
    log_fs = filesystem(log_dir, fs_options)

    # check that log_dir exists
    if not log_fs.exists(log_dir):
        raise PrerequisiteError(f"The log directory '{log_dir}' doesn't exist.")

    display().print(f"Embedding viewer in '{log_dir}'")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as working_dir:
        _prepare_viewer(working_dir, log_dir=".", abs_log_dir=log_dir)
        write_log_listing(log_dir, output_dir=working_dir)
        _copy_viewer_to_log_dir(working_dir, log_dir, log_fs)

    if log_fs.is_local():
        display().print(f"Run: cd '{log_dir}' && python -m RangeHTTPServer")
        display().print("View: http://localhost:8000/index.html")
