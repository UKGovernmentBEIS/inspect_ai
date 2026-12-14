"""Every Eval Ever (EEE) conversion target."""

from typing import Literal, NamedTuple

from pydantic import BaseModel, Field

from inspect_ai._util._async import run_coroutine
from inspect_ai.log._log import EvalLog

from ._common import UnsupportedLogStatus

EEEEvaluatorRelationship = Literal[
    "first_party", "third_party", "collaborative", "other"
]
"""Relationship of the organization that ran an evaluation to the model developer."""


class EEEOptions(BaseModel):
    """Options for the `eee` (Every Eval Ever) conversion target."""

    organization_name: str
    """Who ran the evaluation. Required."""

    evaluator_relationship: EEEEvaluatorRelationship
    """Their relationship to the model developer. Required."""

    instances: bool = True
    """Write instance-level rows (`<uuid>_samples.jsonl`)."""

    model_developer: str | None = None
    """Developer of the evaluated model (e.g. "Anthropic"), for a flat model name under a hosting or local provider."""

    lower_is_better: list[str] = Field(default_factory=list)
    """`evaluation_result_id` values of metrics for which a lower value is better.

    Inspect metrics carry no direction, and EEE requires one: other metrics are
    recorded as higher-is-better, except built-in ones with a fixed direction.
    """


class EEEFiles(NamedTuple):
    """Files written by `write_eee()`."""

    aggregate: str
    """Aggregate file (`<uuid>.json`)."""

    instances: str | None
    """Instance-level rows (`<uuid>_samples.jsonl`), if any were written."""


def write_eee(
    log: str,
    output_dir: str,
    options: EEEOptions,
    overwrite: bool = False,
) -> EEEFiles:
    """Write Every Eval Ever files for a log file, in the EEE datastore layout.

    Writes `data/<task>/<developer>/<model>/<uuid>.json` and, when the log gives
    instance rows, `<uuid>_samples.jsonl` beside it, under `output_dir`.

    Args:
        log: Log file to convert. It must have `success` status and results, and not be invalidated.
        output_dir: Root of an EEE datastore checkout (local path or fsspec URL).
        options: Provenance and other EEE options.
        overwrite: Replace files that exist (by default an existing file raises).

    Returns:
        The files written.
    """
    return run_coroutine(write_eee_async(log, output_dir, options, overwrite))


async def write_eee_async(
    log: str,
    output_dir: str,
    options: EEEOptions,
    overwrite: bool = False,
) -> EEEFiles:
    """`write_eee()` for use on an event loop."""
    from ._eee_mapping import convert_eee

    return await convert_eee(log, output_dir, options, overwrite)


def check_eee_status(header: EvalLog, log: str) -> None:
    """Raise unless the log is a `success` log with results that is not invalidated."""
    if header.status != "success" or header.results is None or header.invalidated:
        state = "invalidated" if header.invalidated else f"status '{header.status}'"
        if header.status == "success" and header.results is None:
            state = "no results"
        raise UnsupportedLogStatus(
            f"Log {log} has {state}: EEE converts only a 'success' log that has "
            "results and is not invalidated."
        )
