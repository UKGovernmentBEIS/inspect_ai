import functools
from typing import Any, Callable, Literal, cast

import click
import yaml
from pydantic import ValidationError

from inspect_ai._util.config import parse_cli_args, resolve_args
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.flag_values import int_bool_or_str_value, int_or_bool_value
from inspect_ai.log._formats.eee import EEEOptions
from inspect_ai.model import GenerateConfig, Model, ModelRoles, get_model
from inspect_ai.util._limit import TokenLimit, parse_token_limit
from inspect_ai.util._sandbox.environment import SandboxEnvironmentSpec


def int_or_bool_flag_callback(
    true_value: int, false_value: int = 0, is_one_true: bool = True
) -> Callable[[click.Context, click.Parameter, Any], int]:
    def callback(ctx: click.Context, param: click.Parameter, value: Any) -> int:
        """Callback to parse the an option that can either be a boolean flag or integer.

        Desired behavior:
        - Not specified at all -> false_value
        - Specified with no value -> true_value
        - Specified with "true"/"false" -> true_value or false_value respectively
        - Specified with an integer -> that integer

        The last three are `int_or_bool_value`, so that reading this option from
        the environment variable it is bound to reaches the same value. Only the
        first is a question the command line alone can answer.
        """
        source = ctx.get_parameter_source(param.name) if param.name else ""
        if source == click.core.ParameterSource.DEFAULT:
            # Means the user did NOT specify the flag at all
            return false_value

        try:
            return int_or_bool_value(value, true_value, false_value, is_one_true)
        except ValueError:
            raise click.BadParameter(
                f"Expected 'true', 'false', or an integer for --{param.name}. Got: {value}"
            ) from None

    return callback


def token_limit_flag_callback(
    ctx: click.Context, param: click.Parameter, value: Any
) -> int | TokenLimit | None:
    """Parse the ``--token-limit`` option (e.g. ``500000``, ``1m``, ``output:1m``)."""
    if value is None:
        return None
    try:
        return parse_token_limit(str(value))
    except ValueError as ex:
        raise click.BadParameter(str(ex)) from ex


def ctl_server_flag_callback(
    ctx: click.Context, param: click.Parameter, value: Any
) -> bool | str | None:
    """Parse the ``--ctl-server`` option (mirrors the ``--acp-server`` shape).

    Desired behavior:
    - Not specified at all -> None (default: control server on, no park)
    - Specified with no value, or with "true" -> True (on)
    - Specified with "false" -> False (off)
    - Specified with "keep" -> "keep" (on + park after the eval)

    The value grammar lives in :func:`resolve_ctl_server` (the same function
    ``eval()`` / ``eval_set()`` use), so the CLI and the Python API accept
    exactly the same values; this callback just translates its rejection into
    a click usage error. Unlike ``--acp-server`` (whose free strings are
    socket paths), ``--ctl-server`` admits exactly one string value today, so
    anything else is more likely a typo of ``keep`` than an intentional
    choice.
    """
    source = ctx.get_parameter_source(param.name) if param.name else ""
    if source == click.core.ParameterSource.DEFAULT:
        return None
    if value is None:
        return True

    from inspect_ai._control.server import resolve_ctl_server
    from inspect_ai._util.error import PrerequisiteError

    try:
        ctl = resolve_ctl_server(str(value))
    except PrerequisiteError as ex:
        raise click.BadParameter(
            f"Expected 'true', 'false', or 'keep' for --ctl-server. Got: {value}"
        ) from ex
    return "keep" if ctl.keep_alive else ctl.enabled


def int_bool_or_str_retry_flag_callback(
    true_value: Any = True,
) -> Callable[[click.Context, click.Parameter, Any], Any]:
    """Variant of :func:`int_bool_or_str_flag_callback` for retry-time flags.

    Distinguishes "user did not pass the flag" (returns ``None`` so the
    retry path falls back to the logged value) from "user explicitly
    passed ``--flag=false``" (returns ``False`` so the retry forces the
    feature off, overriding whatever was in the original log).

    Use this for retry/replay flags where ``None`` must mean "no
    override" rather than "disabled".
    """

    def callback(ctx: click.Context, param: click.Parameter, value: Any) -> Any:
        source = ctx.get_parameter_source(param.name) if param.name else ""
        if source == click.core.ParameterSource.DEFAULT:
            # Flag not provided — leave as None so the retry path
            # replays whatever was in the original log.
            return None
        if value is None:
            # Bare flag, e.g. `--flag` with no value.
            return true_value
        lower_val = value.lower()
        if lower_val in ("true", "yes", "1"):
            return true_value
        if lower_val in ("false", "no", "0"):
            return False
        try:
            return int(value)
        except ValueError:
            return str(value)

    return callback


def int_bool_or_str_flag_callback(
    true_value: int, false_value: int | None = None
) -> Callable[[click.Context, click.Parameter, Any], int | str | None]:
    """Callback to parse an option that can be a boolean flag, integer, or string.

    This is an extended version of int_or_bool_flag_callback that also supports
    string values when the input cannot be parsed as a boolean or integer.

    Args:
        true_value: Value to return when flag is specified without argument or with "true"
        false_value: Value to return when flag is not specified or with "false"

    Returns:
        A click callback function that returns int, str, or None
    """

    def callback(
        ctx: click.Context, param: click.Parameter, value: Any
    ) -> int | str | None:
        """Callback to parse an option that can be a boolean flag, integer, or string.

        Desired behavior:
        - Not specified at all -> false_value
        - Specified with no value -> true_value
        - Specified with "true"/"false" -> true_value or false_value respectively
        - Specified with an integer -> that integer
        - Specified with any other string -> that string

        All but the first are `int_bool_or_str_value`, shared with the reader
        that takes these options from their environment variables.
        """
        source = ctx.get_parameter_source(param.name) if param.name else ""
        if source == click.core.ParameterSource.DEFAULT:
            # Means the user did NOT specify the flag at all
            return false_value

        return int_bool_or_str_value(value, true_value, false_value)

    return callback


def parse_cli_config(
    args: tuple[str, ...] | list[str] | None, config: str | None
) -> dict[str, Any]:
    # start with file if any
    cli_config: dict[str, Any] = {}
    if config is not None:
        cli_config = cli_config | resolve_args(config)

    # merge in cli args
    cli_args = parse_cli_args(args)
    cli_config.update(**cli_args)
    return cli_config


def parse_model_role_bindings(
    model_roles: tuple[str, ...] | None,
) -> dict[str, Any]:
    try:
        return parse_cli_args(model_roles, force_str=False)
    except Exception as e:
        raise ValueError(
            "Could not parse model role arguments. Should be key-value pairs or valid YAML/JSON."
        ) from e


def parse_model_role_cli_args(
    model_roles: tuple[str, ...] | None,
) -> ModelRoles:
    """Parse model roles from CLI args. Supports key-value, YAML, and JSON formats.

    Args:
        model_roles: Tuple of strings to parse as model roles.

    Returns:
        Dictionary of role names to model names or model instances (or lists
        thereof for roles with multiple models).

    Examples:
        ("grader=mockllm/model",) -> {'grader': 'mockllm/model'}
        ("grader=mockllm/model_a,mockllm/model_b",) -> {'grader': ['mockllm/model_a', 'mockllm/model_b']}
        ("grader={model: mockllm/model, temperature: 0.5}",) -> {'grader': <Model>}
        ('grader={"model": "mockllm/model", "temperature": 0.5}',) -> {'grader': <Model>}
    """
    parsed_args = parse_model_role_bindings(model_roles)

    def resolve_role_value(role_name: str, params: Any) -> str | Model:
        # if value is a dict, create a model instance
        if isinstance(params, dict):
            model_name = params.pop("model", None)
            model_args = params.pop("model_args", {})
            if not isinstance(model_args, dict):
                raise TypeError("model_args must be a dict")
            try:
                config = GenerateConfig(**params)
            except ValidationError as e:
                raise ValueError(
                    f"Invalid config for model role '{role_name}': {e}"
                ) from e
            # memoize=False so that each role gets a distinct Model instance;
            # otherwise roles sharing the same model/config/args collapse onto one
            # cached object and per-role usage is misattributed (see #4450). This
            # mirrors the string-role path in resolve_model_roles().
            return get_model(model_name, config=config, memoize=False, **model_args)
        # else assume it is just a model name and leave it as a string
        return cast(str, params)

    # concrete dict type (ModelRoles is a read-only Mapping alias)
    resolved_args: dict[str, str | Model | list[str | Model]] = {}
    for role_name, params in parsed_args.items():
        # comma-separated model names (or a YAML list) yield a list of models
        if isinstance(params, list):
            # strip whitespace and drop empty tokens (e.g. a trailing comma),
            # mirroring how --model treats comma-separated names
            items = [p.strip() if isinstance(p, str) else p for p in params]
            resolved_args[role_name] = [
                resolve_role_value(role_name, param) for param in items if param != ""
            ]
        else:
            resolved_args[role_name] = resolve_role_value(role_name, params)
    return resolved_args


def parse_model_spec_cli_args(
    model_spec: tuple[str, ...] | None,
) -> list[Model] | None:
    """Parse model specs from CLI args. Each spec is one YAML or JSON mapping.

    A spec holds `model` (required), `base_url`, `model_args` (native provider
    arguments), and any generate config field at the top level. This is the
    shape `--model-role` takes, plus `base_url`. One spec sets the parameters of
    one model, so an eval can run the same model twice under a different
    generate config. `--model` cannot do this, because it applies one shared
    parameter set to every model it names.

    Args:
        model_spec: Tuple of strings to parse as model specs.

    Returns:
        One model per spec, in the order given. None if there are no specs.

    Raises:
        PrerequisiteError: A spec is not a mapping, does not name a model, or
            holds a field that is neither a model field nor a generate config
            field. The message names the spec by its position, because a spec
            can hold a credential.

    Examples:
        ("{model: openai/gpt-4o}",) -> [<Model>]
        ("{model: openai/gpt-4o, temperature: 0}",) -> [<Model>]
        ('{"model": "openai/gpt-4o", "temperature": 0}',) -> [<Model>]
        ("{model: google/gemini-2.5-pro, model_args: {location: us-east5}}",) -> [<Model>]
        ("{model: openai/gpt-4o, base_url: http://localhost:8000/v1}",) -> [<Model>]
        ("{model: openai/gpt-4o, temperature: 0}",
         "{model: openai/gpt-4o, temperature: 1}") -> [<Model>, <Model>]
    """
    if not model_spec:
        return None

    models: list[Model] = []
    for index, spec in enumerate(model_spec, start=1):
        # Name a spec by its position and never by its content. The model args
        # of a spec can hold an api key, and its extra_headers can hold a token.
        # An error message reaches a terminal, a CI log, or a bug report.
        # (A log records model args and extra_headers with credentials dropped
        # or redacted; see model_args_for_log() and generate_config_for_log().)
        label = f"--model-spec #{index}"

        try:
            params = yaml.safe_load(spec)
        except yaml.YAMLError:
            params = None
        # a field name that YAML did not read as text also breaks the keyword
        # expansion below
        if not isinstance(params, dict) or any(
            not isinstance(field, str) for field in params
        ):
            raise PrerequisiteError(
                f"Invalid {label}: expected a YAML or JSON mapping with text "
                "field names, e.g. '{model: openai/gpt-6-luna, reasoning_effort: low}'."
            )

        model_name = params.pop("model", None)
        base_url = params.pop("base_url", None)
        if base_url is not None and not isinstance(base_url, str):
            raise PrerequisiteError(f"Invalid {label}: base_url must be a string.")
        model_args = params.pop("model_args", {})
        if not isinstance(model_args, dict):
            raise PrerequisiteError(f"Invalid {label}: model_args must be a mapping.")

        # Whatever is left is generate config, which rejects a name it does not
        # define, so a misspelled option fails instead of running at its
        # default. Check it before the model name: that way a misspelled 'model'
        # key reports the name it read rather than a missing model.
        try:
            config = GenerateConfig(**params)
        except ValidationError as e:
            # keep the field and the reason; the rendered message of pydantic
            # quotes the offending input beside them
            detail = "; ".join(
                ": ".join(
                    filter(None, [".".join(map(str, error["loc"])), error["msg"]])
                )
                for error in e.errors()
            )
            raise PrerequisiteError(f"Invalid {label}: {detail}") from e

        # A model role may omit its model to inherit the ambient one, but a spec
        # exists to state a model. Without a name, get_model() below resolves
        # INSPECT_EVAL_MODEL, or raises a bare ValueError when that is unset too.
        if not isinstance(model_name, str):
            raise PrerequisiteError(f"Invalid {label}: needs a 'model' name.")

        # memoize=False so each spec gets a distinct Model instance; two specs
        # for one model at the same config would otherwise collapse onto one
        # cached object (see parse_model_role_cli_args)
        models.append(
            get_model(
                model_name,
                config=config,
                base_url=base_url,
                memoize=False,
                **model_args,
            )
        )

    return models


class SectionedCommand(click.Command):
    """Click command that renders options grouped into named sections.

    Each option can be tagged with a section by calling
    `mark_section(option_name, section)` after registration. Tagged
    options render together under a separate header in `--help`;
    untagged options render under the default "Options" header.
    """

    SECTIONS: dict[str, set[str]] = {}
    """Subclasses populate as `{section_title: {option_name, ...}}`."""

    def format_options(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        # bucket each param into its section (or the default group)
        default: list[tuple[str, str]] = []
        sectioned: dict[str, list[tuple[str, str]]] = {
            title: [] for title in self.SECTIONS
        }

        for param in self.get_params(ctx):
            record = param.get_help_record(ctx)
            if record is None:
                continue
            for title, names in self.SECTIONS.items():
                if param.name in names:
                    sectioned[title].append(record)
                    break
            else:
                default.append(record)

        if default:
            with formatter.section("Options"):
                formatter.write_dl(default)
        for title, records in sectioned.items():
            if records:
                with formatter.section(title):
                    formatter.write_dl(records)


def parse_sandbox(sandbox: str | None) -> SandboxEnvironmentSpec | None:
    if sandbox is not None:
        parts = sandbox.split(":", maxsplit=1)
        if len(parts) == 1:
            return SandboxEnvironmentSpec(sandbox)
        else:
            return SandboxEnvironmentSpec(parts[0], parts[1])
    else:
        return None


def default_provenance_author() -> str:
    """Default provenance author: the git identity, else the OS username.

    Follows the convention inspect_flow's tag/metadata steps use for
    `log_updates` provenance — `git config user.name` + `user.email`
    rendered `Name <email>` (the bare name when there is no email).
    Resolved in the CLI process: for `inspect ctl`, the server process has
    no view of who invoked the CLI.
    """
    import getpass
    import subprocess

    def git_config(key: str) -> str:
        try:
            result = subprocess.run(
                ["git", "config", key],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.stdout.strip() if result.returncode == 0 else ""
        except Exception:
            return ""

    name = git_config("user.name")
    email = git_config("user.email")
    if name and email:
        return f"{name} <{email}>"
    if name:
        return name
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def eee_options(func: Callable[..., Any]) -> Callable[..., Any]:
    """The `--eee-*` options of the `eee` conversion target."""
    options = [
        click.option(
            "--eee-organization",
            type=str,
            default=None,
            help="Every Eval Ever: who ran the evaluation (required with the eee target).",
        ),
        click.option(
            "--eee-relationship",
            type=click.Choice(["first_party", "third_party", "collaborative", "other"]),
            default=None,
            help="Every Eval Ever: relationship of the organization that ran the evaluation to the model developer (required with the eee target).",
        ),
        click.option(
            "--eee-model-developer",
            type=str,
            default=None,
            help="Every Eval Ever: developer of the evaluated model (e.g. 'Anthropic'), for a model name with no developer in it. Applies to each log with no developer.",
        ),
        click.option(
            "--eee-no-instances",
            type=bool,
            is_flag=True,
            default=False,
            help="Every Eval Ever: do not write instance-level rows.",
        ),
        click.option(
            "--eee-lower-is-better",
            type=str,
            multiple=True,
            help="Every Eval Ever: evaluation_result_id of a metric for which a lower value is better (may be given more than once).",
        ),
    ]
    for option in reversed(options):
        func = option(func)
    return func


def eee_options_from_cli(
    eee_organization: str | None,
    eee_relationship: str | None,
    eee_model_developer: str | None,
    eee_no_instances: bool,
    eee_lower_is_better: tuple[str, ...],
) -> EEEOptions:
    """`EEEOptions` from the `--eee-*` options; raise if a required one is missing."""
    if eee_organization is None or eee_relationship is None:
        raise click.UsageError(
            "The eee target requires --eee-organization and --eee-relationship."
        )
    return EEEOptions.model_validate(
        {
            "organization_name": eee_organization,
            "evaluator_relationship": eee_relationship,
            "instances": not eee_no_instances,
            "model_developer": eee_model_developer,
            "lower_is_better": list(eee_lower_is_better),
        }
    )


def check_no_eee_options(*values: Any) -> None:
    """Raise if any `--eee-*` option is set, for a command with no eee target."""
    if any(values):
        raise click.UsageError("The --eee-* options apply only to the eee target.")


def log_convert_options(func: Callable[..., Any]) -> Callable[..., Any]:
    """The `--log-convert` options of `inspect eval`, `eval-set` and `eval-retry`.

    The decorated function gets `log_convert` (the targets, or `None`) and
    `log_convert_dir` in place of the options.
    """

    @click.option(
        "--log-convert",
        type=click.Choice(["eee", "atif"], case_sensitive=False),
        multiple=True,
        help="Convert each task's log when the task ends with a 'success' log: 'eee' (Every Eval Ever) or 'atif' (Agent Trajectory Interchange Format). May be given more than once. Requires --log-convert-dir.",
    )
    @click.option(
        "--log-convert-dir",
        type=str,
        default=None,
        help="Directory to write --log-convert output to.",
    )
    @eee_options
    @functools.wraps(func)
    def wrapper(
        *args: Any,
        log_convert: tuple[str, ...],
        eee_organization: str | None,
        eee_relationship: str | None,
        eee_model_developer: str | None,
        eee_no_instances: bool,
        eee_lower_is_better: tuple[str, ...],
        **kwargs: Any,
    ) -> Any:
        def target(name: str) -> Literal["atif"] | EEEOptions:
            if name == "atif":
                return "atif"
            return eee_options_from_cli(
                eee_organization,
                eee_relationship,
                eee_model_developer,
                eee_no_instances,
                eee_lower_is_better,
            )

        if "eee" not in log_convert:
            check_no_eee_options(
                eee_organization,
                eee_relationship,
                eee_model_developer,
                eee_no_instances,
                eee_lower_is_better,
            )
        if bool(log_convert) != (kwargs["log_convert_dir"] is not None):
            raise click.UsageError(
                "--log-convert and --log-convert-dir must be given together."
            )
        return func(
            *args,
            log_convert=[target(name) for name in dict.fromkeys(log_convert)] or None,
            **kwargs,
        )

    return wrapper
