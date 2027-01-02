import functools
import os
from json import dumps, load
from typing import Any, Callable, Literal, cast
from urllib.parse import urlparse

import click
from fsspec.core import split_protocol  # type: ignore
from pydantic_core import to_jsonable_python
from typing_extensions import Unpack

from inspect_ai._cli.common import CommonOptions, common_options, process_common_options
from inspect_ai._cli.log_merge_shards import merge_shards_command
from inspect_ai._cli.log_tamper_check import tamper_check_command
from inspect_ai._cli.log_tamper_store import tamper_store_command
from inspect_ai._cli.util import (
    check_no_eee_options,
    eee_options,
    eee_options_from_cli,
    int_or_bool_flag_callback,
)
from inspect_ai._util.constants import PKG_PATH
from inspect_ai.log import (
    EvalLog,
    EvalStatus,
    IncompleteAction,
    ProvenanceData,
    SampleSelector,
    list_eval_logs,
)
from inspect_ai.log._convert import convert_eval_logs
from inspect_ai.log._file import (
    eval_log_json,
    read_eval_log,
    read_eval_log_headers,
)


@click.group("log")
def log_command() -> None:
    """Query, read, and convert logs.

    Inspect supports two log formats: 'eval' which is a compact, high performance binary format and 'json' which represents logs as JSON.

    The default format is 'eval'. You can change this by setting the INSPECT_LOG_FORMAT environment variable or using the --log-format command line option.

    The 'log' commands enable you to read Inspect logs uniformly as JSON no matter their physical storage format, and also enable you to read only the headers (everything but the samples) from log files, which is useful for very large logs.

    Learn more about managing log files at https://inspect.aisi.org.uk/eval-logs.html.
    """
    return None


def list_logs_options(func: Callable[..., Any]) -> Callable[..., click.Context]:
    @click.option(
        "--status",
        type=click.Choice(
            ["started", "success", "cancelled", "error"], case_sensitive=False
        ),
        help="List only log files with the indicated status.",
    )
    @click.option(
        "--absolute",
        type=bool,
        is_flag=True,
        default=False,
        help="List absolute paths to log files (defaults to relative to the cwd).",
    )
    @click.option(
        "--json",
        type=bool,
        is_flag=True,
        default=False,
        help="Output listing as JSON",
    )
    @click.option(
        "--no-recursive",
        type=bool,
        is_flag=True,
        help="List log files recursively (defaults to True).",
    )
    @common_options
    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> click.Context:
        return cast(click.Context, func(*args, **kwargs))

    return wrapper


def log_list(
    status: EvalStatus | None,
    absolute: bool,
    json: bool,
    no_recursive: bool | None,
    **common: Unpack[CommonOptions],
) -> None:
    process_common_options(common)

    # list the logs
    logs = list_eval_logs(
        log_dir=common["log_dir"],
        filter=(lambda log: log.status == status) if status else None,
        recursive=no_recursive is not True,
    )

    # convert file names
    for log in logs:
        if urlparse(log.name).scheme == "file":
            _, path = split_protocol(log.name)
            log.name = path
            if not absolute:
                log.name = os.path.relpath(log.name, os.path.curdir)

    if json:
        logs_dicts = [log.model_dump() for log in logs]
        print(dumps(logs_dicts, indent=2))

    else:
        for log in logs:
            print(log.name)


def resolve_attachments_callback(
    ctx: click.Context, param: click.Parameter, value: str
) -> bool | Literal["full", "core"]:
    source = ctx.get_parameter_source(param.name) if param.name else ""
    if source == click.core.ParameterSource.DEFAULT:
        return False

    if value is None:
        return False
    elif value == "full":
        return "full"
    elif value == "core":
        return "core"
    else:
        raise click.BadParameter(f"Expected 'full', or 'core'. Got: {value}")


@log_command.command("list")
@list_logs_options
def list_command(
    status: EvalStatus | None,
    absolute: bool,
    json: bool,
    no_recursive: bool | None,
    **common: Unpack[CommonOptions],
) -> None:
    """List all logs in the log directory."""
    log_list(status, absolute, json, no_recursive, **common)


@log_command.command("dump")
@click.argument("path")
@click.option(
    "--header-only",
    type=bool,
    is_flag=True,
    default=False,
    help="Read and print only the header of the log file (i.e. no samples).",
)
@click.option(
    "--resolve-attachments",
    type=click.Choice(["full", "core"]),
    flag_value="core",
    is_flag=False,
    default=None,
    callback=resolve_attachments_callback,
    help="Resolve attachments (duplicated content blocks) to their full content.",
)
def dump_command(
    path: str, header_only: bool, resolve_attachments: bool | Literal["full", "core"]
) -> None:
    """Print log file contents as JSON."""
    log = read_eval_log(
        path, header_only=header_only, resolve_attachments=resolve_attachments
    )
    click.echo(eval_log_json(log))


@log_command.command("convert")
@click.argument("path")
@click.option(
    "--to",
    type=click.Choice(["eval", "json", "eee", "atif"], case_sensitive=False),
    required=True,
    help="Target format to convert to: 'eval' or 'json' (Inspect logs), 'eee' (Every Eval Ever) or 'atif' (Agent Trajectory Interchange Format).",
)
@click.option(
    "--output-dir",
    required=True,
    help="Directory to write converted log files to.",
)
@click.option(
    "--overwrite",
    type=bool,
    is_flag=True,
    default=False,
    help="Overwrite files in the output directory.",
)
@click.option(
    "--resolve-attachments",
    type=click.Choice(["full", "core"]),
    flag_value="core",
    is_flag=False,
    default=None,
    callback=resolve_attachments_callback,
    help="Resolve attachments (duplicated content blocks) to their full content.",
)
@click.option(
    "--stream",
    flag_value="true",
    type=str,
    is_flag=False,
    default=False,
    callback=int_or_bool_flag_callback(True, false_value=False, is_one_true=False),
    help="Stream the samples through the conversion process instead of reading the entire log into memory. Useful for large logs. Set to an integer to limit the number of concurrent samples being converted.",
)
@eee_options
def convert_command(
    path: str,
    to: Literal["eval", "json", "eee", "atif"],
    output_dir: str,
    overwrite: bool,
    resolve_attachments: bool | Literal["full", "core"],
    eee_organization: str | None,
    eee_relationship: str | None,
    eee_model_developer: str | None,
    eee_no_instances: bool,
    stream: int | bool = False,
) -> None:
    """Convert between log file formats."""
    if to != "eee":
        check_no_eee_options(
            eee_organization,
            eee_relationship,
            eee_model_developer,
            eee_no_instances,
        )
    convert_eval_logs(
        path,
        eee_options_from_cli(
            eee_organization,
            eee_relationship,
            eee_model_developer,
            eee_no_instances,
        )
        if to == "eee"
        else to,
        output_dir,
        overwrite,
        resolve_attachments=resolve_attachments,
        stream=stream,
    )


@log_command.command("convert-chunked", hidden=True)
@click.argument("path")
@click.option(
    "--output-dir",
    required=True,
    help="Directory to write converted .eval log files to.",
)
@click.option(
    "--overwrite",
    type=bool,
    is_flag=True,
    default=False,
    help="Overwrite files in the output directory.",
)
def convert_chunked_command(
    path: str,
    output_dir: str,
    overwrite: bool,
) -> None:
    """Convert .eval log file(s) to .eval files with chunked samples (internal)."""
    from inspect_ai.log._recorders.chunked import convert_eval_logs_to_chunked

    convert_eval_logs_to_chunked(
        path,
        output_dir,
        overwrite=overwrite,
    )


@log_command.command("headers", hidden=True)
@click.argument("files", nargs=-1)
def headers_command(files: tuple[str, ...]) -> None:
    """Print log file headers as JSON."""
    headers(files)


def headers(files: tuple[str, ...]) -> None:
    """Print log file headers as JSON."""
    headers = read_eval_log_headers(list(files))
    print(dumps(to_jsonable_python(headers, exclude_none=True), indent=2))


@log_command.command("schema")
def schema_command() -> None:
    """Print JSON schema for log files."""
    schema()


def schema() -> None:
    print(dumps(log_schema(), indent=2))


def log_schema() -> dict[str, Any]:
    """JSON Schema for log files, rooted at `EvalLog`.

    Derived from the packaged OpenAPI document so it matches the viewer's
    types: the `EvalLog` component is the root and the components it
    references become `$defs`.
    """
    resource = PKG_PATH / "_view" / "inspect-openapi.json"
    with open(resource, "r", encoding="utf-8") as f:
        components: dict[str, Any] = load(f)["components"]["schemas"]

    prefix = "#/components/schemas/"
    root = "EvalLog"
    pending = [root]

    def rewrite(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: rewrite(v) for k, v in node.items()}
        if isinstance(node, list):
            return [rewrite(v) for v in node]
        if isinstance(node, str) and node.startswith(prefix):
            name = node.removeprefix(prefix)
            pending.append(name)
            return "#" if name == root else f"#/$defs/{name}"
        return node

    schemas: dict[str, Any] = {}
    while pending:
        name = pending.pop()
        if name not in schemas:
            schemas[name] = rewrite(components[name])

    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        **schemas.pop(root),
        "$defs": dict(sorted(schemas.items())),
    }


@log_command.command("types", hidden=True)
def types_command() -> None:
    """Print TS declarations for log files."""
    types()


def types() -> None:
    print(view_type_resource("generated.ts"))


@log_command.command("export-config")
@click.argument("log_file")
@click.option(
    "--output",
    type=str,
    default=None,
    help="Write output to this file instead of stdout.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["yaml", "json"], case_sensitive=False),
    default="yaml",
    show_default=True,
    help="Output format.",
)
def export_config_command(log_file: str, output: str | None, fmt: str) -> None:
    """Export the run configuration from a log file.

    Reads LOG_FILE and writes a YAML (or JSON) file that can be passed directly
    to 'inspect eval --run-config' to reproduce the run.

    Example:
        inspect log export-config logs/my_run.eval > run.yaml

        inspect eval --run-config run.yaml
    """
    import yaml

    from inspect_ai.log._config import eval_log_to_run_config_dict
    from inspect_ai.log._file import read_eval_log

    log = read_eval_log(log_file, header_only=True)
    d = eval_log_to_run_config_dict(log)

    if fmt == "json":
        from json import dumps

        text = dumps(d, indent=2)
    else:
        text = yaml.dump(
            d, default_flow_style=False, sort_keys=False, allow_unicode=True
        )

    if output:
        with open(output, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text, end="")


@log_command.command("recover")
@click.argument("log_file", required=False)
@click.option(
    "--output",
    type=str,
    default=None,
    help="Output path for the recovered log file.",
)
@click.option(
    "--overwrite",
    type=bool,
    is_flag=True,
    default=False,
    help="Overwrite the crashed log file in-place instead of creating a new file.",
)
@click.option(
    "--no-cleanup",
    type=bool,
    is_flag=True,
    default=False,
    help="Don't remove the sample buffer database after recovery.",
)
@click.option(
    "--no-events",
    type=bool,
    is_flag=True,
    default=False,
    help="Exclude event transcript from recovered samples (reduces output size).",
)
@click.option(
    "--incomplete-action",
    type=click.Choice(["retry", "error"]),
    default="retry",
    help="Disposition for samples that were in progress at crash: 'retry' "
    "(default) marks them as cancelled errors that a later eval-retry re-runs; "
    "'error' resolves them as operator terminations, finalizing the recovered "
    "log with status 'success' when every expected sample is final (nothing "
    "will retry it).",
)
@click.option(
    "--incomplete-max",
    type=click.FloatRange(min=0),
    default=None,
    help="Safety threshold for --incomplete-action error (count if >= 1, or "
    "proportion of expected samples if strictly less than 1): refuse to recover "
    "when more than this many samples are in progress. Has no effect (a warning "
    "is logged) with --incomplete-action retry.",
)
@click.option(
    "--trust-log",
    type=bool,
    is_flag=True,
    default=False,
    help="Import the log's task file to load metrics that are not registered, "
    "and rebuild metric options that hold models or other objects. This runs "
    "the task file's code, so use it only for logs you trust.",
)
@click.option(
    "--list",
    "list_mode",
    type=bool,
    is_flag=True,
    default=False,
    help="List recoverable logs instead of recovering.",
)
@click.option(
    "--json",
    "json_output",
    type=bool,
    is_flag=True,
    default=False,
    help="Output listing as JSON (only with --list).",
)
@common_options
def recover_command(
    log_file: str | None,
    output: str | None,
    overwrite: bool,
    no_cleanup: bool,
    no_events: bool,
    incomplete_action: IncompleteAction,
    incomplete_max: float | None,
    trust_log: bool,
    list_mode: bool,
    json_output: bool,
    **common: Unpack[CommonOptions],
) -> None:
    """Recover crashed eval logs from sample buffer databases."""
    from json import dumps as json_dumps

    from inspect_ai._util.platform import platform_init
    from inspect_ai.log._recover import (
        recover_eval_log,
        recoverable_eval_logs,
    )

    process_common_options(common)
    platform_init()

    if list_mode:
        logs = recoverable_eval_logs(log_dir=common["log_dir"])

        if not logs:
            print("No recoverable logs found.")
            return

        if json_output:
            print(
                json_dumps(
                    [
                        {
                            "name": r.log.name,
                            "task": r.log.task,
                            "total_samples": r.total_samples,
                            "flushed_samples": r.flushed_samples,
                            "completed_samples": r.completed_samples,
                            "in_progress_samples": r.in_progress_samples,
                            "source": r.source,
                        }
                        for r in logs
                    ],
                    indent=2,
                )
            )
        else:
            import rich

            from inspect_ai._util.path import pretty_path

            console = rich.get_console()
            for r in logs:
                print()
                console.print(
                    f"[bold]log:[/bold] {pretty_path(r.log.name)}", highlight=False
                )
                console.print(f"  [dim]source:[/dim] {r.source}", highlight=False)
                print(
                    f"  ({r.total_samples} total, "
                    f"{r.flushed_samples} flushed, "
                    f"{r.completed_samples} completed, "
                    f"{r.in_progress_samples} in-progress)"
                )
            print()

    else:
        if log_file is None:
            raise click.UsageError("LOG_FILE is required when not using --list.")

        from inspect_ai._util.registry import (
            DisallowedRegistryArg,
            RegistryNameNotFound,
        )
        from inspect_ai.log._recover import (
            RecoveryNotAvailable,
            RecoveryStats,
            RecoveryThresholdExceeded,
        )

        stats = RecoveryStats()
        try:
            log = recover_eval_log(
                log_file,
                output=output,
                overwrite=overwrite,
                cleanup=not no_cleanup,
                no_events=no_events,
                incomplete_action=incomplete_action,
                incomplete_max=incomplete_max,
                trust_log=trust_log,
                _stats=stats,
            )
        except RecoveryNotAvailable as e:
            raise click.UsageError(str(e))
        except (
            RecoveryThresholdExceeded,
            RegistryNameNotFound,
            DisallowedRegistryArg,
        ) as e:
            raise click.ClickException(str(e))
        output_path = log.location or output
        # keep the historical success line intact (scripts may anchor on its
        # shape); report the status on its own line
        print(f"Recovered {stats.sample_count} samples to {output_path}")
        print(f"  status: {log.status}")
        if incomplete_action == "error" and stats.in_progress_count > 0:
            print(
                f"  {stats.in_progress_count} in-progress samples resolved "
                f"as errors (stalled at crash)"
            )
        if stats.not_finalized_reason is not None:
            print(f"  not finalized: {stats.not_finalized_reason}")

        if stats.failed_count > 0 and log.status == "error":
            print(f"\nTo re-run the {stats.failed_count} failed/cancelled samples:")
            print(f"  inspect eval-retry {output_path}")


@log_command.command("exclude")
@click.argument("log_file")
@click.option(
    "--sample",
    "sample_ids",
    multiple=True,
    required=True,
    help="Id of a sample to exclude (every epoch, unless --epoch is given). "
    "Repeat for more samples.",
)
@click.option(
    "--epoch",
    type=click.IntRange(min=1),
    default=None,
    help="Exclude only this epoch of each named sample.",
)
@click.option("--reason", type=str, required=True, help="Why the samples are excluded.")
@click.option(
    "--author",
    type=str,
    default=None,
    help="Author of the exclusion (default: the git identity, else the user name).",
)
def exclude_command(
    log_file: str,
    sample_ids: tuple[str, ...],
    epoch: int | None,
    reason: str,
    author: str | None,
) -> None:
    """Exclude samples of a finished log from its metrics.

    Each score of the sample becomes an unscored NaN with the reason
    'excluded', recording the author and reason; the earlier score stays in
    its history. A sample with no score gets one under the log's first
    scorer. Metrics are recomputed and LOG_FILE is rewritten in place.

    The sample's transcript and error are not changed, so eval-retry still
    re-runs an errored sample, which replaces the exclusion.

    Metrics and epoch reducers must be registered in Inspect or an installed
    package; the log's task file is not imported.
    """
    from inspect_ai.log._disposition import exclude_samples

    _run_disposition(
        "excluded",
        exclude_samples,
        log_file,
        sample_ids,
        epoch,
        reason,
        author,
    )


@log_command.command("zero")
@click.argument("log_file")
@click.option(
    "--from",
    "empty_log",
    required=True,
    help="Log of an eval of the same task run with the solver "
    "inspect_ai/empty_attempt.",
)
@click.option(
    "--sample",
    "sample_ids",
    multiple=True,
    required=True,
    help="Id of a sample to zero (every epoch, unless --epoch is given). "
    "Repeat for more samples.",
)
@click.option(
    "--epoch",
    type=click.IntRange(min=1),
    default=None,
    help="Zero only this epoch of each named sample.",
)
@click.option("--reason", type=str, required=True, help="Why the samples are zeroed.")
@click.option(
    "--author",
    type=str,
    default=None,
    help="Author of the zero (default: the git identity, else the user name).",
)
def zero_command(
    log_file: str,
    empty_log: str,
    sample_ids: tuple[str, ...],
    epoch: int | None,
    reason: str,
    author: str | None,
) -> None:
    """Score samples of a finished log as empty attempts.

    First run the samples again with 'inspect eval TASK --solver
    inspect_ai/empty_attempt --sample-id ID', a solver that does nothing, and
    write that log to a log directory of its own. Then pass it with --from. Each score of its sample is copied into
    the sample of LOG_FILE with the reason 'zeroed', recording the author and
    reason; the earlier score stays in its history. Metrics are recomputed
    and LOG_FILE is rewritten in place.

    Only samples with string ids, and verdicts that count in metrics (a single
    value that is not NaN), can be zeroed. Exclude other samples instead.

    The sample's transcript and error are not changed, so eval-retry still
    re-runs an errored sample, which replaces the zero.

    Metrics and epoch reducers must be registered in Inspect or an installed
    package; the log's task file is not imported.
    """
    from inspect_ai.log._disposition import zero_samples

    empty = read_eval_log(empty_log)
    _run_disposition(
        "zeroed",
        lambda log, selectors, provenance: zero_samples(
            log, empty, selectors, provenance
        ),
        log_file,
        sample_ids,
        epoch,
        reason,
        author,
    )


def _run_disposition(
    verb: str,
    apply: Callable[[EvalLog, list[SampleSelector], ProvenanceData], None],
    log_file: str,
    sample_ids: tuple[str, ...],
    epoch: int | None,
    reason: str,
    author: str | None,
) -> None:
    """Apply a disposition to LOG_FILE, write it back and print the result."""
    from inspect_ai._cli.util import default_provenance_author
    from inspect_ai._util.atomic_write import LinkRefusedError
    from inspect_ai._util.error import WriteConflictError
    from inspect_ai.log import write_eval_log
    from inspect_ai.log._disposition import _select_samples
    from inspect_ai.log._headline import headline_metric

    log = read_eval_log(log_file)
    selectors: list[SampleSelector] = [
        (sample_id, epoch) if epoch is not None else sample_id
        for sample_id in sample_ids
    ]
    provenance = ProvenanceData(
        author=author or default_provenance_author(), reason=reason
    )
    try:
        apply(log, selectors, provenance)
        count = len(_select_samples(log, selectors))
        write_eval_log(log, log_file, if_match_etag=log.etag)
    except (ValueError, LookupError, WriteConflictError, LinkRefusedError) as ex:
        raise click.ClickException(str(ex)) from ex

    print(f"{verb} {count} sample{'s' if count != 1 else ''}")
    headline = headline_metric(log)
    if headline is not None:
        print(f"{headline.score.name}/{headline.name}: {headline.metric.value}")


log_command.add_command(merge_shards_command)
log_command.add_command(tamper_check_command)
log_command.add_command(tamper_store_command)


_TS_MONO_APP = PKG_PATH / "_view" / "ts-mono" / "apps" / "inspect"

_SUBMODULE_MSG = (
    "ts-mono submodule not initialized. Run 'git submodule update --init' to set it up."
)


def _require_submodule() -> None:
    if not (_TS_MONO_APP / "src").exists():
        raise RuntimeError(_SUBMODULE_MSG)


def view_resource(file: str) -> str:
    _require_submodule()
    resource = _TS_MONO_APP / file
    with open(resource, "r", encoding="utf-8") as f:
        return f.read()


_TS_MONO_INSPECT_COMMON = PKG_PATH / "_view" / "ts-mono" / "packages" / "inspect-common"


def view_type_resource(file: str) -> str:
    _require_submodule()
    resource = _TS_MONO_INSPECT_COMMON / "src" / "types" / file
    with open(resource, "r", encoding="utf-8") as f:
        return f.read()
