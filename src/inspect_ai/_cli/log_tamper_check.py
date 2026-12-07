"""`inspect log tamper-check`: look for evidence of tampering in .eval files and the tamper-evident store."""

import textwrap

import click

from inspect_ai._util.error import PrerequisiteError
from inspect_ai.log._log import EvalResults


@click.command("tamper-check")
@click.argument("log_dir", type=str, required=False)
@click.option(
    "--store",
    type=str,
    required=True,
    envvar="INSPECT_TAMPER_CHECK_STORE",
    help="URL of the tamper-evident store (s3://bucket/prefix). Taken from this option, "
    "never from a .eval file. Use one prefix per log directory: every eval "
    "under the prefix with no .eval file in LOG_DIR is reported.",
)
@click.option(
    "--nonce",
    "nonce_eval_id",
    type=str,
    default=None,
    metavar="EVAL_ID",
    help="Print only the nonce of eval EVAL_ID, from its start record, and "
    "check nothing (no LOG_DIR). `inspect score --tamper-evident-store` reads "
    "it from the INSPECT_TAMPER_EVIDENT_NONCE environment variable. Anyone "
    "with the nonce can rescore the eval, so give it only to the host that "
    "runs the rescore.",
)
def tamper_check_command(
    log_dir: str | None,
    store: str,
    nonce_eval_id: str | None,
) -> None:
    """Look for evidence of tampering: compare the .eval files in LOG_DIR with the tamper-evident store.

    Also checks the tamper-evident store's settings and records. Prints one of
    three results: no evidence of tampering; no evidence of tampering, but some
    evals or samples inconclusive (stopped before completion); or evidence of tampering
    detected, which exits non-zero. Only each sample's events and which samples
    the .eval files have are checked (see the output). No evidence of tampering
    does not show that the run was honest: records written after a compromise
    match too.
    """
    from inspect_ai.log._tamper_evident import store_from_url
    from inspect_ai.log._tamper_evident._tamper_check import (
        UnreadableRecordError,
        read_eval_nonce,
        tamper_check_store,
    )

    try:
        tamper_evident_store = store_from_url(store)
    except ValueError as ex:
        raise click.BadParameter(str(ex), param_hint="'--store'") from ex

    if nonce_eval_id is not None:
        if log_dir is not None:
            raise click.UsageError("--nonce takes no LOG_DIR.")
        try:
            click.echo(read_eval_nonce(tamper_evident_store, nonce_eval_id))
        except (ValueError, UnreadableRecordError) as ex:
            raise PrerequisiteError(str(ex)) from ex
        return
    if log_dir is None:
        raise click.UsageError("Missing argument 'LOG_DIR'.")

    try:
        report = tamper_check_store(tamper_evident_store, log_dir)
    except UnreadableRecordError as ex:
        raise PrerequisiteError(str(ex)) from ex
    for key in report.stopped:
        click.echo(
            f"stopped {key}: No closing record: cut short, or its host stopped writing."
        )
    for key in report.not_logged:
        click.echo(
            f"not_logged {key}: Closed, not in the .eval file: the eval stopped "
            "before it logged the sample."
        )
    for key in report.inconclusive_evals:
        click.echo(
            f"inconclusive {key}: No eval closing record: the eval stopped, "
            "or its closing write failed."
        )
    for key in report.inconclusive_samples:
        click.echo(
            f"inconclusive {key}: Stopped before completion, or not in the .eval "
            "file of a stopped eval."
        )
    for eval_id, later_ids in report.prior_without_file.items():
        for later_id in later_ids:
            click.echo(
                f"prior_without_file {eval_id}: No .eval file; {later_id} names "
                "it as its prior eval."
            )
    for rescore in report.rescores:
        click.echo(
            f"rescored {rescore.eval_id} by {rescore.rescore_id} at "
            f"{rescore.arrival.isoformat()} ({rescore.action})"
        )
    for eval_id, results in {
        r.eval_id: r.original_results for r in report.rescores
    }.items():
        click.echo(f"original_results {eval_id}: {_results_line(results)}")
    for finding in report.findings:
        click.echo(
            f"{finding.kind} {finding.key or finding.eval_id or ''}: {finding.message}"
        )
        if finding.diff:
            click.echo(textwrap.indent(finding.diff, "    "))
    summary = (
        f"{len(report.evals)} eval(s), {report.samples_compared} sample(s) "
        f"compared, {len(report.findings)} finding(s)."
    )
    if report.findings:
        raise PrerequisiteError(f"{summary}\nEvidence of tampering detected.")
    counts = [
        f"{n} {noun}{'s' if n != 1 else ''}"
        for n, noun in [
            (len(report.inconclusive_evals), "eval"),
            (len(report.inconclusive_samples), "sample"),
        ]
        if n
    ]
    verdict = (
        f"No evidence of tampering, but {' and '.join(counts)} inconclusive."
        if counts
        else "No evidence of tampering."
    )
    click.echo(f"{summary}\n{verdict}\n{CHECKED}")


def _results_line(results: EvalResults | None) -> str:
    """Each scorer's metrics, as ``<scorer> <metric>=<value>``."""
    if results is None:
        return "none (no eval closing record, or it has no results)"
    return ", ".join(
        f"{score.name} {metric.name}={metric.value}"
        for score in results.scores
        for metric in score.metrics.values()
    )


CHECKED = (
    "Checked against the tamper-evident store: each sample's events, and which "
    "samples the .eval files have.\n"
    "Not checked: everything else, including .json logs, the eval header "
    "(status, stats, results and metrics), each sample's scores, messages, "
    "output, error, metadata and tags outside its events, and the sample "
    "summaries.\n"
    "No evidence of tampering does not show that the run was honest."
)
"""What a check with no findings covers (see ``_tamper_check.py``)."""
