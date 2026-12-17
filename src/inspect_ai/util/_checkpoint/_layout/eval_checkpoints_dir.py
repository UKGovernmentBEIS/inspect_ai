"""Eval checkpoints dir resolution from checkpoint config.

For an eval log at ``<log>.eval`` with no override, the eval
checkpoints dir lives at ``<log-base>.checkpoints/`` (sibling to the
log; ``.eval`` stripped from the basename). With a ``checkpoints_location``
override on :class:`CheckpointConfig`, the dir lands at
``<override>/<log-base>.checkpoints/`` (the override is the *evals
checkpoints dir*; the per-eval subdir name is unchanged). The path rule
itself is :func:`inspect_ai._util.log_layout.eval_checkpoints_dir`.

Pure path computation — no filesystem side effects.
"""

from __future__ import annotations

import os
from dataclasses import replace
from urllib.parse import urlparse

from inspect_ai._util.file import filesystem, url_protocol

# re-exported: the package facade and checkpoint callers import it from here
from inspect_ai._util.log_layout import eval_checkpoints_dir as eval_checkpoints_dir
from inspect_ai._util.log_layout import resolve_checkpoints_location

from ..config import CheckpointConfig, checkpoint_vetoed


def with_resolved_checkpoints_location(
    config: CheckpointConfig | None,
) -> CheckpointConfig | None:
    """``config`` with a local ``checkpoints_location`` made a plain absolute path.

    Called once per task when its run options are built, so every attempt
    of the task, automatic task retries included, uses the location
    resolved against the launch directory (see ``checkpoint_launch_dir``),
    not one a solver changed to. A location that cannot be resolved is left
    as is:
    the attempt then fails on it with the same error (see
    ``eval_checkpoints_dir``).
    """
    if config is None or not config.checkpoints_location:
        return config
    try:
        location = resolve_checkpoints_location(config.checkpoints_location)
    except ValueError:
        return config
    return replace(config, checkpoints_location=location)


def eval_checkpoints_dir_from_config(
    log_location: str,
    task: CheckpointConfig | None,
    eval_: CheckpointConfig | None,
) -> str | None:
    """Resolve the eval checkpoints dir from task + eval config layers.

    Returns ``None`` if either layer vetoes checkpointing
    (``checkpoint=False``), or if neither layer supplies a config.
    Otherwise computes the dir, honoring an explicit
    ``checkpoints_location`` override (eval layer wins over task;
    sample layer cannot set this field).
    """
    if checkpoint_vetoed(task, eval_):
        return None
    if task is None and eval_ is None:
        return None
    override: str | None = None
    for layer in (task, eval_):
        if layer is not None and layer.checkpoints_location is not None:
            override = layer.checkpoints_location
    return eval_checkpoints_dir(log_location, override)


def prior_eval_checkpoints_dir(
    log_location: str,
    task: CheckpointConfig | None,
    eval_: CheckpointConfig | None,
) -> str | ValueError | None:
    """:func:`eval_checkpoints_dir_from_config` for a prior attempt's log.

    The dir is found beside the file that holds the log (see
    :func:`_prior_log_file`). A refused location is returned rather than
    raised. Retries resolve every prior log before any task runs, so the
    refusal is carried to the task's startup copy and fails only that task.
    """
    if checkpoint_vetoed(task, eval_) or (task is None and eval_ is None):
        return None
    try:
        return eval_checkpoints_dir_from_config(
            _prior_log_file(log_location), task, eval_
        )
    except ValueError as ex:
        return ex


def _prior_log_file(location: str) -> str:
    """``location``, spelled so its checkpoints are found beside the log file.

    A ``file:///`` JSON location can name two files: the JSON writer
    stores the log at the decoded path, while the JSON reader opens the
    path as written, as listings name local logs. The one that holds the
    log is used: the decoded one as ``location`` (``eval_checkpoints_dir``
    decodes it), the literal one as a plain path. Other locations are
    returned as given.

    Raises:
        ValueError: ``location`` is refused by
            :func:`resolve_checkpoints_location`, or both files exist.
    """
    if url_protocol(location) != "file" or not location.endswith(".json"):
        return location
    decoded = resolve_checkpoints_location(location)
    if urlparse(location).netloc:
        return location
    literal: str = filesystem(location).fs._strip_protocol(location)
    if literal == decoded or not os.path.isfile(literal):
        return location
    if os.path.isfile(decoded):
        raise ValueError(
            f"Log {location} names two files, {literal} and {decoded}, so its "
            "checkpoints dir is ambiguous. Retry from a plain path instead."
        )
    return literal
