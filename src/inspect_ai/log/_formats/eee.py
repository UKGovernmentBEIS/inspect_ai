"""Every Eval Ever (EEE) conversion target."""

from typing import Literal, NamedTuple

from pydantic import BaseModel

from inspect_ai._util._async import run_coroutine


class EEEOptions(BaseModel):
    """Options for the `eee` (Every Eval Ever) conversion target."""

    organization_name: str
    """Who ran the evaluation. Required."""

    evaluator_relationship: Literal[
        "first_party", "third_party", "collaborative", "other"
    ]
    """Their relationship to the model developer. Required."""

    instances: bool = True
    """Write instance-level rows (`<uuid>_samples.jsonl`)."""

    model_developer: str | None = None
    """Developer of the evaluated model (e.g. "Anthropic"), for a flat model name under a hosting or local provider."""


class EEEFiles(NamedTuple):
    """Files written by `write_eee()`."""

    aggregate: str
    """Aggregate file (`<uuid>.json`)."""

    instances: str | None
    """Instance-level rows (`<uuid>_samples.jsonl`), if any were written."""

    traces: str | None = None
    """Traces file. Always `None`: Inspect writes EEE 0.3.0, which has no traces file."""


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
    from ._common import source_path
    from ._eee_mapping import convert_eee

    return await convert_eee(source_path(log), output_dir, options, overwrite)
