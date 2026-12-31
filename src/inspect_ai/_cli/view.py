import functools
import os
from typing import Any, Callable, cast

import click
from click.core import ParameterSource
from typing_extensions import Unpack

from inspect_ai._util.constants import DEFAULT_SERVER_HOST, DEFAULT_VIEW_PORT
from inspect_ai._view.network import ViewerNetworkPolicyError
from inspect_ai._view.view import view
from inspect_ai.log._bundle import bundle_log_dir, embed_log_dir

from .common import CommonOptions, common_options, process_common_options

TRUST_CONTENT_HELP = (
    "Whether log content may be rendered richly (markdown, math, highlighting, "
    "media, links). --no-trust-content shows the content of every log as plain "
    "text, whatever the log's own ViewerConfig(trust_content=...). "
    "--trust-content, like leaving the option unset, defers to each log; it "
    "never shows an untrusted log richly."
)


_FLAG_ENVIRONMENT = {
    "restrict_log_dir": "INSPECT_VIEW_RESTRICT_LOG_DIR",
    "trust_content": "INSPECT_VIEW_TRUST_CONTENT",
}


def _on_command_line(ctx: click.Context | None, name: str) -> bool:
    return (
        ctx is not None
        and ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
    )


def start_or_group_options(options: dict[str, Any]) -> dict[str, Any]:
    """`start`'s options, with those given before the subcommand filled in.

    `inspect view` itself accepts the start options, so without this
    `inspect view --log-dir shared --restrict-log-dir start` would serve the
    default log directory with the settings given for another. An option on
    the subcommand's own command line wins; otherwise one given on the
    command line before it applies. An option that can be repeated (such as
    `--trusted-origin` or `--env`) keeps every value given: those before the
    subcommand, then its own.
    """
    ctx = click.get_current_context()
    parent = ctx.parent
    if parent is None:
        return options
    resolved = dict(options)
    for param in ctx.command.params:
        name = param.name
        if name not in options or not _on_command_line(parent, name):
            continue
        if not _on_command_line(ctx, name):
            resolved[name] = parent.params[name]
        elif param.multiple:
            resolved[name] = (*parent.params[name], *options[name])
    return resolved


def flag_or_environment(
    name: str, value: bool | None, env_option: tuple[str, ...] | None
) -> bool | None:
    """A flag's command-line value, else its environment variable as it is now.

    Click read the variable before `--env` was applied, so a value given with
    `--env` is only seen by reading it again. `env_option` is the `--env`
    values: an empty value given there is an error, not the default. With no
    value in the variable, the value Click resolved stands.
    """
    ctx = click.get_current_context()
    if _on_command_line(ctx, name) or _on_command_line(ctx.parent, name):
        return value
    variable = _FLAG_ENVIRONMENT[name]
    raw = os.environ.get(variable)
    param = next(param for param in ctx.command.params if param.name == name)
    if not raw:
        if raw == "" and any(
            arg.partition("=")[0].replace("-", "_") == variable
            for arg in env_option or ()
        ):
            raise click.BadParameter(
                f"--env {variable}= gives no value. Use true or false, or leave "
                "the variable out.",
                ctx=ctx,
                param=param,
            )
        return value
    converted: bool = click.BOOL.convert(raw, param, ctx)
    return converted


def start_options(func: Callable[..., Any]) -> Callable[..., click.Context]:
    @click.option(
        "--recursive",
        type=bool,
        is_flag=True,
        default=True,
        help="Include all logs in log_dir recursively.",
    )
    @click.option(
        "--show-shards",
        type=bool,
        is_flag=True,
        default=False,
        help="List shard logs that their merged log already covers (hidden by default).",
    )
    @click.option(
        "--host",
        default=DEFAULT_SERVER_HOST,
        help="TCP/IP bind host. Non-loopback binds require authorization or an explicit unsafe acknowledgement.",
    )
    @click.option("--port", default=DEFAULT_VIEW_PORT, help="TCP/IP port")
    @click.option(
        "--trusted-origin",
        multiple=True,
        help="Exact browser origin allowed to use the viewer. Repeat for multiple origins.",
    )
    @click.option(
        "--trusted-host",
        multiple=True,
        help="Additional exact HTTP authority allowed for non-browser clients.",
    )
    @click.option(
        "--unsafe-allow-unauthenticated",
        is_flag=True,
        help="Acknowledge unauthenticated access when binding beyond loopback.",
    )
    @click.option(
        "--restrict-log-dir/--no-restrict-log-dir",
        type=bool,
        default=None,
        is_flag=True,
        help="Restrict requests to paths inside the log directory. Always on without request authorization or when binding beyond loopback, where --no-restrict-log-dir is an error. On loopback with authorization, on by default only when a trusted host or origin is given; this option overrides that default there.",
        envvar="INSPECT_VIEW_RESTRICT_LOG_DIR",
    )
    @click.option(
        "--trust-content/--no-trust-content",
        type=bool,
        default=None,
        is_flag=True,
        help=TRUST_CONTENT_HELP,
        envvar="INSPECT_VIEW_TRUST_CONTENT",
    )
    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> click.Context:
        return cast(click.Context, func(*args, **kwargs))

    return wrapper


# Define the base command group
@click.group(name="view", invoke_without_command=True)
@start_options
@common_options
@click.pass_context
def view_command(ctx: click.Context, **kwargs: Unpack[CommonOptions]) -> None:
    """Inspect log viewer.

    Learn more about using the log viewer at https://inspect.aisi.org.uk/log-viewer.html.

    Options given before 'start' apply to it. An option given in both places
    takes the value after 'start'; a repeatable option keeps every value.
    """
    if ctx.invoked_subcommand is None:
        ctx.invoke(start, **kwargs)
    elif (
        ctx.invoked_subcommand != "start"
        and ctx.get_parameter_source("trust_content") == ParameterSource.COMMANDLINE
    ):
        raise click.UsageError(
            f"--trust-content/--no-trust-content does not apply to "
            f"'inspect view {ctx.invoked_subcommand}'. Set "
            "ViewerConfig(trust_content=False) in the task so each log records it."
        )
    elif (
        ctx.invoked_subcommand != "start"
        and ctx.get_parameter_source("restrict_log_dir") == ParameterSource.COMMANDLINE
    ):
        raise click.UsageError(
            "--restrict-log-dir/--no-restrict-log-dir does not apply to "
            f"'inspect view {ctx.invoked_subcommand}', which serves no requests."
        )
    else:
        pass


@view_command.command("start")
@start_options
@common_options
def start(
    recursive: bool,
    show_shards: bool,
    host: str,
    port: int,
    trusted_origin: tuple[str, ...],
    trusted_host: tuple[str, ...],
    unsafe_allow_unauthenticated: bool,
    restrict_log_dir: bool | None,
    trust_content: bool | None,
    **common: Unpack[CommonOptions],
) -> None:
    """View evaluation logs."""
    # options given before the subcommand, then the common options (--env)
    options = start_or_group_options(
        dict(
            recursive=recursive,
            show_shards=show_shards,
            host=host,
            port=port,
            trusted_origin=trusted_origin,
            trusted_host=trusted_host,
            unsafe_allow_unauthenticated=unsafe_allow_unauthenticated,
            restrict_log_dir=restrict_log_dir,
            trust_content=trust_content,
        )
    )
    common = cast(CommonOptions, start_or_group_options(dict(common)))
    process_common_options(common)

    # resolve optional auth token
    INSPECT_VIEW_AUTHORIZATION_TOKEN = "INSPECT_VIEW_AUTHORIZATION_TOKEN"
    authorization = os.environ.get(INSPECT_VIEW_AUTHORIZATION_TOKEN, None)
    if authorization:
        # this indicates we are in vscode -- we want to set the log level to HTTP
        # in vscode, updated versions of the extension do this but we set it
        # manually here as a temporary bridge for running against older versions
        common["log_level"] = "HTTP"
        del os.environ[INSPECT_VIEW_AUTHORIZATION_TOKEN]
        os.unsetenv(INSPECT_VIEW_AUTHORIZATION_TOKEN)

    # run the viewer
    try:
        view(
            log_dir=common["log_dir"],
            recursive=options["recursive"],
            host=options["host"],
            port=options["port"],
            trusted_origins=options["trusted_origin"],
            trusted_hosts=options["trusted_host"],
            authorization=authorization,
            unsafe_allow_unauthenticated=options["unsafe_allow_unauthenticated"],
            restrict_to_log_dir=flag_or_environment(
                "restrict_log_dir", options["restrict_log_dir"], common["env"]
            ),
            log_level=common["log_level"],
            show_shards=options["show_shards"],
            trust_content=flag_or_environment(
                "trust_content", options["trust_content"], common["env"]
            ),
        )
    except ViewerNetworkPolicyError as ex:
        raise click.UsageError(str(ex)) from ex


@view_command.command("bundle")
@common_options
@click.option(
    "--output-dir",
    required=True,
    help="The directory where bundled output will be placed.",
)
@click.option(
    "--overwrite",
    type=bool,
    is_flag=True,
    default=False,
    help="Overwrite files in the output directory.",
)
def bundle_command(
    output_dir: str,
    overwrite: bool,
    **common: Unpack[CommonOptions],
) -> None:
    """Bundle evaluation logs"""
    # process common options
    process_common_options(common)

    bundle_log_dir(
        output_dir=output_dir, log_dir=common["log_dir"], overwrite=overwrite
    )


@view_command.command("embed")
@common_options
def embed_command(
    **common: Unpack[CommonOptions],
) -> None:
    """Embed a lightweight viewer into a log directory."""
    process_common_options(common)

    embed_log_dir(log_dir=common["log_dir"])
