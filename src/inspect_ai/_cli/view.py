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


def resolve_trust_content(trust_content: bool | None) -> bool | None:
    """A subcommand's --trust-content, else one given before the subcommand.

    `inspect view` itself accepts the start options, so without this
    `inspect view --no-trust-content start` would silently drop the setting.
    The subcommand's own command-line value wins; otherwise the environment
    (or default) value it already has applies.
    """
    return _start_or_group_flag("trust_content", trust_content)


def resolve_restrict_log_dir(restrict_log_dir: bool | None) -> bool | None:
    """A subcommand's --restrict-log-dir, else one given before the subcommand.

    As `resolve_trust_content()`, so `inspect view --restrict-log-dir start`
    does not silently drop the setting.
    """
    return _start_or_group_flag("restrict_log_dir", restrict_log_dir)


def _start_or_group_flag(name: str, value: bool | None) -> bool | None:
    ctx = click.get_current_context()
    if ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE:
        return value
    parent = ctx.parent
    if (
        parent is not None
        and parent.get_parameter_source(name) == ParameterSource.COMMANDLINE
    ):
        parent_value: bool | None = parent.params[name]
        return parent_value
    return value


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
        help="Serve only paths inside the log directory. Always on without request authorization and when binding beyond loopback. With authorization on a loopback bind, on by default only when a trusted origin or host is given.",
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
    # read common options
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
            recursive=recursive,
            host=host,
            port=port,
            trusted_origins=trusted_origin,
            trusted_hosts=trusted_host,
            authorization=authorization,
            unsafe_allow_unauthenticated=unsafe_allow_unauthenticated,
            restrict_to_log_dir=resolve_restrict_log_dir(restrict_log_dir),
            log_level=common["log_level"],
            show_shards=show_shards,
            trust_content=resolve_trust_content(trust_content),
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
