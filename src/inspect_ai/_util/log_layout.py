"""Eval log naming and companion-directory paths.

An eval log at ``<dir>/<name>.eval`` has companion directories beside it
whose names derive from ``<name>``: ``<name>.checkpoints/`` (sandbox
checkpoints) and ``<name>.shards/`` (per-worker shard logs). This module is
the single owner of the ``.eval`` / ``-recovered`` suffix rules those
derivations use, and of the ``{created}_{task}_{id}`` log name itself, so
that both the log recorders and the checkpoint package can use them.

Pure path computation — no filesystem side effects.
"""

import os
import re
from pathlib import Path
from types import ModuleType
from urllib.parse import urlparse

from inspect_ai._util.constants import MODEL_NONE
from inspect_ai._util.file import (
    _WINDOWS_DRIVE_AUTHORITY,
    basename,
    clean_filename_component,
    dirname,
    local_path,
    to_uri,
    url_protocol,
)
from inspect_ai._util.task import task_display_name

_LOG_SUFFIX = ".eval"
_RECOVERED_SUFFIX = "-recovered"
_SHARDS_SUFFIX = ".shards"


def eval_log_name(*, task: str, task_id: str, created: str, model: str) -> str:
    """Return the eval log file name, without directory or suffix.

    The name is ``<created>_`` followed by ``INSPECT_EVAL_LOG_FILE_PATTERN``
    (default ``{task}_{id}``), with ``{task}``, ``{id}`` and ``{model}``
    substituted. Each component is passed through
    :func:`clean_filename_component`, and ``{model}`` is empty for the
    ``none`` model.

    Args:
        task: Task registry name (as in ``EvalSpec.task``); any package
            prefix is removed.
        task_id: Task id.
        created: Creation time as an ISO 8601 string (as in
            ``EvalSpec.created``).
        model: Model name (as in ``EvalSpec.model``).
    """
    log_file_pattern = os.getenv("INSPECT_EVAL_LOG_FILE_PATTERN", "{task}_{id}")
    log_file_name = f"{clean_filename_component(created)}_" + log_file_pattern
    log_file_name = log_file_name.replace(
        "{task}", clean_filename_component(task_display_name(task))
    )
    log_file_name = log_file_name.replace("{id}", clean_filename_component(task_id))
    model = clean_filename_component(model) if model != MODEL_NONE else ""
    log_file_name = log_file_name.replace("{model}", model)
    return log_file_name


def merged_log_task_id(name: str, *, task: str, model: str) -> str:
    """Return the ``task_id`` of the merged log ``<name>.eval`` of a shard set.

    The id in ``<name>``'s ``{id}`` slot when it can be read back: the file
    name pattern in effect contains ``{id}``, the id parsed from ``<name>``
    is not empty, and :func:`eval_log_name` with that id, ``task``,
    ``model`` and ``<name>``'s own timestamp rebuilds ``<name>`` exactly.
    Otherwise a name-based UUID of ``<name>``, so the id is the same each
    time it is computed for the same name. Either way the id is stable only
    while ``INSPECT_EVAL_LOG_FILE_PATTERN`` is unchanged.

    Args:
        name: The merged log's name, without directory or ``.eval`` suffix.
        task: Task registry name of the shards (``EvalSpec.task``).
        model: Model name of the shards (``EvalSpec.model``).
    """
    from shortuuid import uuid

    from inspect_ai.log._file import _try_parse_filename

    pattern = os.getenv("INSPECT_EVAL_LOG_FILE_PATTERN", "{task}_{id}")
    parts = name.split("_")
    _, parsed_id, _ = _try_parse_filename(parts)
    if (
        "{id}" in pattern
        and parsed_id
        and eval_log_name(task=task, task_id=parsed_id, created=parts[0], model=model)
        == name
    ):
        return parsed_id
    return uuid(name=name)


def merged_log_name(log_location: str) -> str:
    """Return the log's basename with its ``.eval`` suffix stripped.

    The name of a merged log, from which its ``<name>.shards/`` directory
    and merge lock derive. A ``-recovered`` suffix is kept: a
    ``<name>-recovered.eval`` is an ordinary log, not a merged log of
    ``<name>.shards/``.
    """
    base = basename(log_location)
    return base[: -len(_LOG_SUFFIX)] if base.endswith(_LOG_SUFFIX) else base


def log_basename(log_location: str) -> str:
    """Return the log's basename with recovery and log suffixes stripped.

    Used to derive the checkpoints directory beside the log
    (``<log-base>.checkpoints/``) and the matching per-eval checkpoint
    working dir under ``inspect_cache_dir("checkpoints")/`` (ephemeral, host
    cache), which a log and its ``-recovered`` copy share.
    """
    base = merged_log_name(log_location)
    if base.endswith(_RECOVERED_SUFFIX):
        base = base[: -len(_RECOVERED_SUFFIX)]
    return base


def eval_checkpoints_dir(
    log_location: str, override_root: str | None, base_dir: str | None = None
) -> str:
    """Compute the eval checkpoints dir path.

    Strips a trailing ``.eval`` from the log basename (see
    :func:`log_basename`) and appends ``.checkpoints``. Parent is
    ``override_root`` (the *evals checkpoints dir*) if provided, else the
    log's directory. A local log location or override becomes a plain
    absolute path first (see :func:`_plain_local_path`; a relative one is
    resolved against ``base_dir``, or the current directory), so checkpoint
    files, restic and every other checkpoint step use the same directory.
    The log's name is taken from ``log_location`` as written and decoded
    only when the checkpoints dir's parent is a ``file://`` URI too (see
    :func:`decodes_log_location`), as earlier versions did. Other locations
    are kept as given. Any trailing slash on a remote parent is stripped so
    the join never produces an empty path segment (which S3 honors
    literally as an extra "directory").

    Raises:
        ValueError: A local checkpoints dir path holds ``::``, which fsspec
            reads as a chained URL; a local URI is not ``file://`` or
            ``local://``, or names a host; or a remote log's name is not a
            single local path component under a local checkpoints dir.
    """
    log = (
        _plain_local_path(log_location, base_dir)
        if is_local_location(log_location)
        else log_location
    )
    decoded = decodes_log_location(log_location, override_root)
    name = f"{log_basename(log if decoded else log_location)}.checkpoints"
    parent = override_root or _log_dir(log)
    if not is_local_location(parent):
        return f"{parent.rstrip('/')}/{name}"
    if not is_single_component(name):
        raise ValueError(
            f"Log name {name!r} is not a single local path component, so its "
            f"checkpoints dir cannot go under {parent}."
        )
    path = os.path.join(_plain_local_path(parent, base_dir), name)
    if "::" in path:
        raise ValueError(
            f"Checkpoints dir {path} holds '::', which fsspec reads as a chained "
            "URL. Use a log dir or checkpoints_location without '::'."
        )
    return path


def decodes_log_location(log_location: str, override_root: str | None) -> bool:
    """Whether the checkpoints dir decodes the log's ``file://`` name.

    Earlier versions decoded the joined checkpoints path when it was a
    ``file://`` URI: for a ``file://`` log, with no override or a
    ``file://`` one. Elsewhere the log's name is kept as written.
    """
    return url_protocol(log_location) == "file" and (
        not override_root or url_protocol(override_root) == "file"
    )


def is_local_location(location: str) -> bool:
    """Whether ``location`` is a local path or a ``file://`` or ``local://`` URI.

    Decided from the spelling alone; no filesystem is created.
    """
    return url_protocol(location) in (None, "file", "local")


def is_single_component(name: str, pathmod: ModuleType = os.path) -> bool:
    """Whether ``name`` joins onto a directory as one entry (``pathmod`` rules).

    Not empty, ``.`` or ``..``, with no separator and no drive.
    """
    separators = [sep for sep in (pathmod.sep, pathmod.altsep) if sep]
    return (
        not pathmod.splitdrive(name)[0]
        and name not in ("", ".", "..")
        and not any(sep in name for sep in separators)
    )


def _log_dir(log: str) -> str:
    """The directory of ``log``, a plain absolute path or a remote URI.

    As :func:`dirname`, which also splits a POSIX name at a backslash, so
    the companion stays where earlier versions put it. A log at a
    filesystem root keeps that root.
    """
    if url_protocol(log) is None and basename(log) == os.path.basename(log):
        return os.path.dirname(log)
    return dirname(log)


def _plain_local_path(location: str, base_dir: str | None) -> str:
    """``location`` as a plain absolute path.

    A ``file://`` URI becomes the path it names (see
    :func:`_file_uri_path`), a ``local://`` prefix is removed, and a leading ``~`` is expanded. A relative path is
    made absolute against ``base_dir``, or the current directory. A
    ``file://`` URI naming a host other than ``localhost`` (or, on Windows,
    a drive), and any other ``file:`` or ``local:`` spelling, raise
    ``ValueError``.
    """
    if location.startswith("local://"):
        location = location.removeprefix("local://")
    elif location.startswith("file://"):
        host = urlparse(location).netloc
        drive = os.name == "nt" and _WINDOWS_DRIVE_AUTHORITY.fullmatch(host)
        if host not in ("", "localhost") and not drive:
            raise ValueError(
                f"Unsupported file URI {location}: a host ({host}) is not "
                "supported; use a local path."
            )
        location = _file_uri_path(location)
    elif location.startswith(("file:", "local:")):
        raise ValueError(
            f"Unsupported local URI {location}: use a file:// URI or a plain path."
        )
    base = base_dir or os.getcwd()
    return os.path.abspath(os.path.join(base, os.path.expanduser(location)))


_WINDOWS_DRIVE_PATH = re.compile(r"/[A-Za-z]:")
"""A drive after the empty authority of ``file:///C:/...``."""


def _file_uri_path(uri: str) -> str:
    """The local path a ``file://`` URI names.

    A URI spelled as :func:`to_uri` or ``Path.as_uri()`` writes it (with
    or without ``localhost``) is decoded (see ``local_path``). Any other
    spelling, such as a log listing's ``file://`` prefix on a path as
    written, is taken as written: decoding it could drop a ``#`` or ``?``
    part or turn ``%41`` into ``A`` and so name another log's directory.
    """
    path = uri.removeprefix("file://")
    if path.startswith("localhost/"):
        path = path.removeprefix("localhost")
    decoded = local_path(uri)
    if f"file://{path}" in (to_uri(decoded), _as_uri(decoded)):
        return decoded
    if os.name == "nt" and _WINDOWS_DRIVE_PATH.match(path):
        path = path.removeprefix("/")
    return path


def _as_uri(path: str) -> str | None:
    try:
        return Path(path).as_uri()
    except ValueError:
        return None


def eval_shards_dir(log_location: str) -> str:
    """Compute the shards dir path for a merged eval log.

    ``<dir>/<name>.eval`` maps to ``<dir>/<name>.shards``. The inverse is
    :func:`eval_log_for_shards_dir`.
    """
    return _with_basename(
        log_location, f"{merged_log_name(log_location)}{_SHARDS_SUFFIX}"
    )


def eval_log_for_shards_dir(shards_dir: str) -> str:
    """Compute the merged eval log path for a shards dir.

    ``<dir>/<name>.shards`` (with or without a trailing slash) maps to
    ``<dir>/<name>.eval``. The inverse of :func:`eval_shards_dir`.

    Raises:
        ValueError: If the directory name does not end in ``.shards``.
    """
    base = basename(shards_dir)
    if not base.endswith(_SHARDS_SUFFIX) or base == _SHARDS_SUFFIX:
        raise ValueError(
            f"Not a shards directory (expected '<name>{_SHARDS_SUFFIX}'): {shards_dir}"
        )
    return _with_basename(shards_dir, f"{base[: -len(_SHARDS_SUFFIX)]}{_LOG_SUFFIX}")


def merged_log_for_shard(shard_location: str) -> str | None:
    """Return the merged log location a shard log belongs to.

    A shard is a log file at ``<dir>/<name>.shards/<k>/<file>``. Its merged
    log is ``<dir>/<name>.eval``. Returns ``None`` when the location does not
    follow the shard layout.
    """
    shards_dir = dirname(dirname(shard_location))
    base = basename(shards_dir)
    if not base.endswith(_SHARDS_SUFFIX) or base == _SHARDS_SUFFIX:
        return None
    return eval_log_for_shards_dir(shards_dir)


def _with_basename(location: str, name: str) -> str:
    """Replace the last path component of ``location`` with ``name``.

    Everything before that component is kept verbatim, so a bare relative
    name stays relative and a ``file:///`` or ``s3://bucket/`` prefix keeps
    its separators. Trailing forward or back slashes are dropped, as
    :func:`basename` treats both as separators.
    """
    location = location.rstrip("/\\")
    return location[: len(location) - len(basename(location))] + name
