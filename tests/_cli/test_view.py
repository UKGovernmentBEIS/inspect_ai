import os
from typing import Any

import click
import pytest
from click.testing import CliRunner

import inspect_ai._cli.view as view_cli
from inspect_ai._cli.main import inspect as root_command
from inspect_ai._util import dotenv
from inspect_ai._view.network import ViewerNetworkPolicyError


def test_view_network_options_are_forwarded(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    def fake_view(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(view_cli, "view", fake_view)
    monkeypatch.setattr(view_cli, "process_common_options", lambda _options: None)

    result = CliRunner().invoke(
        view_cli.view_command,
        [
            "--trusted-origin",
            "http://my-inspect:7575",
            "--trusted-origin",
            "https://inspect.example",
            "--trusted-host",
            "health.internal:7575",
            "--unsafe-allow-unauthenticated",
        ],
        standalone_mode=False,
    )

    assert result.exit_code == 0, result.output
    assert captured["trusted_origins"] == (
        "http://my-inspect:7575",
        "https://inspect.example",
    )
    assert captured["trusted_hosts"] == ("health.internal:7575",)
    assert captured["unsafe_allow_unauthenticated"] is True


def test_view_authorization_environment_is_forwarded(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    def fake_view(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(view_cli, "view", fake_view)
    monkeypatch.setattr(view_cli, "process_common_options", lambda _options: None)

    result = CliRunner().invoke(
        view_cli.view_command,
        [],
        env={"INSPECT_VIEW_AUTHORIZATION_TOKEN": "secret"},
        standalone_mode=False,
    )

    assert result.exit_code == 0, result.output
    assert captured["authorization"] == "secret"
    assert captured["log_level"] == "HTTP"


def test_view_policy_errors_are_usage_errors(monkeypatch: Any) -> None:
    def fake_view(**_kwargs: Any) -> None:
        raise ViewerNetworkPolicyError("unsafe viewer configuration")

    monkeypatch.setattr(view_cli, "view", fake_view)
    monkeypatch.setattr(view_cli, "process_common_options", lambda _options: None)

    result = CliRunner().invoke(
        view_cli.view_command,
        [],
        standalone_mode=False,
    )

    assert isinstance(result.exception, click.UsageError)
    assert "unsafe viewer configuration" in str(result.exception)


@pytest.fixture
def captured_trust(monkeypatch: Any) -> dict[str, dict[str, Any]]:
    """Capture what `inspect view` hands to the viewer, bundler and embedder."""
    calls: dict[str, dict[str, Any]] = {}
    for name in ["view", "bundle_log_dir", "embed_log_dir"]:
        monkeypatch.setattr(
            view_cli,
            name,
            lambda _name=name, **kwargs: calls.__setitem__(_name, kwargs),
        )
    monkeypatch.setattr(view_cli, "process_common_options", lambda _options: None)
    monkeypatch.delenv("INSPECT_VIEW_TRUST_CONTENT", raising=False)
    # the command removes this one from the environment once read
    monkeypatch.delenv("INSPECT_VIEW_AUTHORIZATION_TOKEN", raising=False)
    return calls


@pytest.mark.parametrize(
    "args, env, expected",
    [
        ([], None, None),
        (["--no-trust-content"], None, False),
        (["--trust-content"], None, True),
        ([], "false", False),
        ([], "true", True),
        (["--trust-content"], "false", True),
    ],
)
@pytest.mark.parametrize("command", [[], ["start"]])
def test_view_trust_content(
    captured_trust: dict[str, dict[str, Any]],
    command: list[str],
    args: list[str],
    env: str | None,
    expected: bool | None,
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        command + args,
        env={"INSPECT_VIEW_TRUST_CONTENT": env} if env is not None else {},
    )
    assert result.exit_code == 0, result.output
    assert captured_trust["view"]["trust_content"] is expected


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--no-trust-content", "start"], False),
        # The subcommand's own value wins over one given before it.
        (["--no-trust-content", "start", "--trust-content"], True),
    ],
)
def test_view_trust_content_before_start(
    captured_trust: dict[str, dict[str, Any]], args: list[str], expected: bool
) -> None:
    result = CliRunner().invoke(view_cli.view_command, args)
    assert result.exit_code == 0, result.output
    assert captured_trust["view"]["trust_content"] is expected


@pytest.mark.parametrize(
    "args",
    [
        ["--no-trust-content", "bundle", "--output-dir", "out"],
        ["--trust-content", "embed"],
    ],
)
def test_view_trust_content_rejected_for_bundle_and_embed(
    captured_trust: dict[str, dict[str, Any]], args: list[str]
) -> None:
    """Static viewers rely on each log's setting, so the option would be a no-op."""
    result = CliRunner().invoke(view_cli.view_command, args)
    assert result.exit_code == 2
    assert "does not apply" in result.output
    assert captured_trust == {}


@pytest.mark.parametrize(
    "args, called",
    [
        (["bundle", "--output-dir", "out"], "bundle_log_dir"),
        (["embed"], "embed_log_dir"),
    ],
)
def test_view_trust_content_environment_allowed_for_bundle_and_embed(
    captured_trust: dict[str, dict[str, Any]], args: list[str], called: str
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command, args, env={"INSPECT_VIEW_TRUST_CONTENT": "false"}
    )
    assert result.exit_code == 0, result.output
    assert called in captured_trust


def test_view_trust_content_rejects_invalid_environment(
    captured_trust: dict[str, dict[str, Any]],
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command, [], env={"INSPECT_VIEW_TRUST_CONTENT": "maybe"}
    )
    assert result.exit_code == 2
    assert "view" not in captured_trust


@pytest.mark.parametrize(
    "args, env, expected",
    [
        ([], None, None),
        (["--restrict-log-dir"], None, True),
        (["--no-restrict-log-dir"], None, False),
        ([], "true", True),
        ([], "false", False),
        (["--restrict-log-dir"], "false", True),
    ],
)
@pytest.mark.parametrize("command", [[], ["start"]])
def test_view_restrict_log_dir(
    captured_trust: dict[str, dict[str, Any]],
    monkeypatch: Any,
    command: list[str],
    args: list[str],
    env: str | None,
    expected: bool | None,
) -> None:
    monkeypatch.delenv("INSPECT_VIEW_RESTRICT_LOG_DIR", raising=False)
    result = CliRunner().invoke(
        view_cli.view_command,
        command + args,
        env={"INSPECT_VIEW_RESTRICT_LOG_DIR": env} if env is not None else {},
    )
    assert result.exit_code == 0, result.output
    assert captured_trust["view"]["restrict_to_log_dir"] is expected


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--restrict-log-dir", "start"], True),
        # The subcommand's own value wins over one given before it.
        (["--restrict-log-dir", "start", "--no-restrict-log-dir"], False),
    ],
)
def test_view_restrict_log_dir_before_start(
    captured_trust: dict[str, dict[str, Any]],
    monkeypatch: Any,
    args: list[str],
    expected: bool,
) -> None:
    monkeypatch.delenv("INSPECT_VIEW_RESTRICT_LOG_DIR", raising=False)
    result = CliRunner().invoke(view_cli.view_command, args)
    assert result.exit_code == 0, result.output
    assert captured_trust["view"]["restrict_to_log_dir"] is expected


@pytest.fixture
def captured_view(monkeypatch: Any, fresh_display: None) -> dict[str, Any]:
    """Capture what `inspect view` hands to the viewer, with the real common options.

    Those options set the process display, which `fresh_display` restores.
    """
    call: dict[str, Any] = {}
    monkeypatch.setattr(view_cli, "view", lambda **kwargs: call.update(kwargs))
    # `--env` writes to the process environment; undo it after the test
    monkeypatch.setattr(dotenv, "_cli_env", {})
    for name in [
        "INSPECT_VIEW_RESTRICT_LOG_DIR",
        "INSPECT_VIEW_TRUST_CONTENT",
        # the command removes this one from the environment once read
        "INSPECT_VIEW_AUTHORIZATION_TOKEN",
        # more `--env` values, which would be written to the environment
        "INSPECT_EVAL_ENV",
        # settings the common options act on or rewrite
        "INSPECT_DEBUG",
        "INSPECT_TRACEBACK_LOCALS",
        "INSPECT_NO_ANSI",
    ]:
        # set first so that the variable is removed again after the test
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    return call


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--env", "INSPECT_VIEW_RESTRICT_LOG_DIR=true"], True),
        (["--env", "INSPECT_VIEW_RESTRICT_LOG_DIR=false"], False),
        (["start", "--env", "INSPECT_VIEW_RESTRICT_LOG_DIR=true"], True),
        (["--env", "INSPECT_VIEW_RESTRICT_LOG_DIR=true", "start"], True),
        # a flag on the command line wins over the variable
        (
            ["--env", "INSPECT_VIEW_RESTRICT_LOG_DIR=true", "--no-restrict-log-dir"],
            False,
        ),
        (
            ["--restrict-log-dir", "start", "--env", "INSPECT_VIEW_RESTRICT_LOG_DIR=0"],
            True,
        ),
    ],
)
def test_view_restrict_log_dir_from_env_option(
    captured_view: dict[str, Any], args: list[str], expected: bool
) -> None:
    result = CliRunner().invoke(view_cli.view_command, args)
    assert result.exit_code == 0, result.output
    assert captured_view["restrict_to_log_dir"] is expected


@pytest.mark.parametrize("command", [[], ["start"]])
def test_view_trust_content_from_env_option(
    captured_view: dict[str, Any], command: list[str]
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        command + ["--env", "INSPECT_VIEW_TRUST_CONTENT=false"],
    )
    assert result.exit_code == 0, result.output
    assert captured_view["trust_content"] is False


def test_view_env_option_rejects_an_invalid_flag_value(
    captured_view: dict[str, Any],
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command, ["--env", "INSPECT_VIEW_RESTRICT_LOG_DIR=maybe"]
    )
    assert result.exit_code == 2
    assert captured_view == {}


def test_view_options_before_start_apply_to_it(captured_view: dict[str, Any]) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        [
            "--log-dir",
            "shared-logs",
            "--restrict-log-dir",
            "--trusted-host",
            "proxy.example",
            "--trusted-origin",
            "https://proxy.example",
            "--port",
            "8001",
            "start",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured_view["log_dir"] == "shared-logs"
    assert captured_view["restrict_to_log_dir"] is True
    assert captured_view["trusted_hosts"] == ("proxy.example",)
    assert captured_view["trusted_origins"] == ("https://proxy.example",)
    assert captured_view["port"] == 8001


def test_view_start_options_win_over_those_before_it(
    captured_view: dict[str, Any],
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        [
            "--log-dir",
            "shared-logs",
            "--trusted-host",
            "proxy.example",
            "--port",
            "8001",
            "start",
            "--log-dir",
            "other-logs",
            "--port",
            "8002",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured_view["log_dir"] == "other-logs"
    assert captured_view["port"] == 8002
    assert captured_view["trusted_hosts"] == ("proxy.example",)


def test_view_env_option_rejects_an_empty_flag_value(
    captured_view: dict[str, Any], monkeypatch: Any
) -> None:
    # an empty value given on purpose is not "use the default"
    monkeypatch.setenv("INSPECT_VIEW_RESTRICT_LOG_DIR", "true")
    result = CliRunner().invoke(
        view_cli.view_command, ["--env", "INSPECT_VIEW_RESTRICT_LOG_DIR="]
    )
    assert result.exit_code == 2
    assert "gives no value" in result.output
    assert captured_view == {}


@pytest.mark.parametrize(
    "option, values",
    [
        ("--trusted-origin", ["https://a.example", "https://b.example"]),
        ("--trusted-host", ["a.example", "b.example"]),
    ],
)
def test_view_repeatable_option_before_and_after_start_keeps_every_value(
    captured_view: dict[str, Any], option: str, values: list[str]
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command, [option, values[0], "start", option, values[1]]
    )
    assert result.exit_code == 0, result.output
    name = option.removeprefix("--").replace("-", "_") + "s"
    assert captured_view[name] == tuple(values)


def test_view_env_before_and_after_start_keeps_every_value(
    captured_view: dict[str, Any], monkeypatch: Any
) -> None:
    for name in ["VIEW_TEST_BEFORE", "VIEW_TEST_AFTER"]:
        monkeypatch.setenv(name, "")
    result = CliRunner().invoke(
        view_cli.view_command,
        ["--env", "VIEW_TEST_BEFORE=a", "start", "--env", "VIEW_TEST_AFTER=b"],
    )
    assert result.exit_code == 0, result.output
    assert os.environ["VIEW_TEST_BEFORE"] == "a"
    assert os.environ["VIEW_TEST_AFTER"] == "b"


def test_view_repeatable_option_is_repeated_in_one_place(
    captured_view: dict[str, Any],
) -> None:
    result = CliRunner().invoke(
        view_cli.view_command,
        ["--trusted-host", "a.example", "--trusted-host", "b.example", "start"],
    )
    assert result.exit_code == 0, result.output
    assert captured_view["trusted_hosts"] == ("a.example", "b.example")


@pytest.mark.parametrize("flag", ["--restrict-log-dir", "--no-restrict-log-dir"])
@pytest.mark.parametrize("command", [["bundle", "--output-dir", "out"], ["embed"]])
def test_view_restrict_log_dir_rejected_for_bundle_and_embed(
    captured_trust: dict[str, dict[str, Any]], command: list[str], flag: str
) -> None:
    result = CliRunner().invoke(view_cli.view_command, [flag] + command)
    assert result.exit_code == 2
    assert "does not apply" in result.output
    assert captured_trust == {}


@pytest.mark.parametrize(
    "variable, option",
    [
        ("INSPECT_VIEW_START_TRUST_CONTENT", "trust_content"),
        ("INSPECT_VIEW_START_RESTRICT_LOG_DIR", "restrict_to_log_dir"),
    ],
)
def test_view_start_keeps_the_value_of_its_own_prefixed_variable(
    captured_view: dict[str, Any], variable: str, option: str
) -> None:
    result = CliRunner().invoke(
        root_command,
        ["view", "start"],
        env={variable: "false"},
        auto_envvar_prefix="INSPECT",
    )
    assert result.exit_code == 0, result.output
    assert captured_view[option] is False
