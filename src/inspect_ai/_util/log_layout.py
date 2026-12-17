"""Eval log naming and companion-directory paths.

An eval log at ``<dir>/<name>.eval`` has companion directories beside it
whose names derive from ``<name>``: ``<name>.checkpoints/`` (sandbox
checkpoints) and ``<name>.shards/`` (per-worker shard logs). This module is
the single owner of the ``.eval`` / ``-recovered`` suffix rules those
derivations use, and of the ``{created}_{task}_{id}`` log name itself, so
that both the log recorders and the checkpoint package can use them.

Pure path computation — no filesystem side effects. A local checkpoints
dir is made absolute against the directory the eval was launched from
(see :func:`checkpoint_launch_dir`).
"""

import functools
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import ModuleType
from typing import ParamSpec, TypeVar
from urllib.parse import urlparse

from inspect_ai._util.constants import MODEL_NONE
from inspect_ai._util.file import (
    _WINDOWS_DRIVE_AUTHORITY,
    basename,
    clean_filename_component,
    dirname,
    local_path,
    url_protocol,
)
from inspect_ai._util.task import task_display_name

_LOG_SUFFIX = ".eval"
_RECOVERED_SUFFIX = "-recovered"
_SHARDS_SUFFIX = ".shards"

_launch_dir: ContextVar[str | None] = ContextVar("checkpoint_launch_dir", default=None)


@contextmanager
def checkpoint_launch_dir() -> Iterator[None]:
    """Resolve relative checkpoint locations against the current directory.

    Entered by ``eval()``, ``eval_retry()`` and ``eval_set()``; the outermost
    entry wins. Until it exits, a relative local checkpoints location (and
    the prior attempt's, on a retry) resolves against the directory it was
    entered in, so a solver that changes directory, a task added while the
    eval runs and every pass of an eval set all use the same location.
    """
    if _launch_dir.get() is not None:
        yield
        return
    token = _launch_dir.set(os.getcwd())
    try:
        yield
    finally:
        _launch_dir.reset(token)


_P = ParamSpec("_P")
_R = TypeVar("_R")


def in_checkpoint_launch_dir(
    fn: Callable[_P, Awaitable[_R]],
) -> Callable[_P, Awaitable[_R]]:
    """Run the async ``fn`` inside :func:`checkpoint_launch_dir`.

    For an entry point that runs several evals, so that all of them use the
    directory it was called from.
    """

    @functools.wraps(fn)
    async def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with checkpoint_launch_dir():
            return await fn(*args, **kwargs)

    return wrapper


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
    return _strip_log_suffixes(basename(log_location))


def _strip_log_suffixes(base: str) -> str:
    base = base[: -len(_LOG_SUFFIX)] if base.endswith(_LOG_SUFFIX) else base
    if base.endswith(_RECOVERED_SUFFIX):
        base = base[: -len(_RECOVERED_SUFFIX)]
    return base


def eval_checkpoints_dir(log_location: str, override_root: str | None) -> str:
    """Compute the eval checkpoints dir path.

    Strips a trailing ``.eval`` from the log basename and appends
    ``.checkpoints``. Parent is ``override_root`` (the *evals
    checkpoints dir*) if provided, else the log's directory. A local log
    location or override becomes a plain absolute path first (see
    :func:`_plain_local_path`), so checkpoint files, restic and every other
    checkpoint step use the same directory. Other locations are kept as
    given. Any trailing slash on a remote parent is stripped so the join
    never produces an empty path segment (which S3 honors literally as an
    extra "directory").

    The log's file name is used literally. When the log or the checkpoints
    dir is local, a name holding ``%``, ``#``, ``?`` or a backslash is refused:
    the readers, listings and helpers do not agree on what such a name
    means. The default log name holds them only when the task name does.

    Raises:
        ValueError: The log name holds one of those characters; a local
            checkpoints dir path holds ``::``, which fsspec reads as a
            chained URL; a local URI is not ``file://`` or ``local://``,
            names a host or holds an unescaped ``?`` or ``#``; a remote
            log's name is not a single local path component under a local
            checkpoints dir; or an S3 checkpoints dir holds ``?`` or ``#``.
    """
    log_is_local = is_local_location(log_location)
    parent_is_local = is_local_location(override_root or log_location)
    if not log_is_local and not parent_is_local:
        parent = override_root or log_location.rstrip("/").rsplit("/", 1)[0]
        return _remote_checkpoints_dir(
            f"{parent.rstrip('/')}/{log_file_stem(log_location)}.checkpoints"
        )
    log_name = _literal_log_name(log_location)
    default_parent = (
        os.path.dirname(_plain_local_path(log_location)) if log_is_local else ""
    )
    parent = override_root or default_parent
    name = f"{_strip_log_suffixes(log_name)}.checkpoints"
    if not is_local_location(parent):
        return _remote_checkpoints_dir(f"{parent.rstrip('/')}/{name}")
    if not is_single_component(name):
        raise ValueError(
            f"Log name {name!r} is not a single local path component, so its "
            f"checkpoints dir cannot go under {parent}."
        )
    path = os.path.join(_plain_local_path(parent), name)
    if "::" in path:
        raise ValueError(
            f"Checkpoints dir {path} holds '::', which fsspec reads as a chained "
            "URL. Use a log dir or checkpoints_location without '::'."
        )
    return path


def _remote_checkpoints_dir(path: str) -> str:
    """``path``, refused if it is an S3 address holding ``?`` or ``#``.

    The S3 key parser drops everything from either character on, so
    different checkpoint files would address one object.
    """
    if path.startswith("s3://") and ("?" in path or "#" in path):
        raise ValueError(
            f"Checkpoints dir {path} holds '?' or '#', which S3 object keys "
            "cannot hold here. Use a log name and checkpoints_location without "
            "them."
        )
    return path


def resolve_checkpoints_location(location: str) -> str:
    """A checkpoints location as :func:`eval_checkpoints_dir` uses it.

    A local location becomes a plain absolute path (see
    :func:`_plain_local_path`); any other location is returned as given.

    Raises:
        ValueError: A local URI that is not a supported ``file://`` or
            ``local://`` URI.
    """
    return _plain_local_path(location) if is_local_location(location) else location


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


_UNSUPPORTED_LOG_NAME_CHARS = ("%", "#", "?", "\\")


def log_file_stem(location: str) -> str:
    """The log's file name as written in ``location``, log suffixes stripped.

    A plain local path's name is its native basename; a URI's is its last
    ``/`` segment, undecoded. Distinct stored names give distinct stems.
    """
    return _strip_log_suffixes(_log_file_name(location))


def _log_file_name(location: str) -> str:
    if url_protocol(location) is None:
        return os.path.basename(location.rstrip(os.sep))
    return location.rstrip("/").rsplit("/", 1)[-1]


def _literal_log_name(location: str) -> str:
    """The log's file name as written in ``location``, refused if ambiguous.

    Raises:
        ValueError: The name holds ``%``, ``#``, ``?`` or a backslash.
    """
    name = _log_file_name(location)
    bad = [c for c in _UNSUPPORTED_LOG_NAME_CHARS if c in name]
    if bad:
        raise ValueError(
            f"Log file name {name!r} holds {', '.join(repr(c) for c in bad)}, "
            "which checkpointing does not support. Rename the log, or use a "
            "log file name pattern without '%', '#', '?' or '\\'."
        )
    return name


def _plain_local_path(location: str) -> str:
    """``location`` as a plain absolute path.

    A ``file://`` URI is decoded, a ``local://`` prefix is removed, and a
    leading ``~`` is expanded. A relative path is made absolute against the
    launch directory (see :func:`checkpoint_launch_dir`), or the current
    directory outside an eval. A ``file://`` URI naming a host other than
    ``localhost`` (or, on Windows, a drive), a ``file://`` URI holding an
    unescaped ``?`` or ``#``, and any other ``file:`` or ``local:`` spelling
    raise ``ValueError``.
    """
    if location.startswith("local://"):
        location = location.removeprefix("local://")
    elif location.startswith("file://"):
        if "?" in location or "#" in location:
            raise ValueError(
                f"Unsupported file URI {location}: '?' and '#' start a query or "
                "fragment; percent-encode them (%3F, %23) or use a plain path."
            )
        host = urlparse(location).netloc
        drive = os.name == "nt" and _WINDOWS_DRIVE_AUTHORITY.fullmatch(host)
        if host not in ("", "localhost") and not drive:
            raise ValueError(
                f"Unsupported file URI {location}: a host ({host}) is not "
                "supported; use a local path."
            )
        location = local_path(location)
    elif location.startswith(("file:", "local:")):
        raise ValueError(
            f"Unsupported local URI {location}: use a file:// URI or a plain path."
        )
    base = _launch_dir.get() or os.getcwd()
    return os.path.abspath(os.path.join(base, os.path.expanduser(location)))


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
