import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple

import pytest
from _pytest.mark import ParameterSet
from test_helpers.utils import is_docker_installed

import inspect_ai.util._sandbox.self_check as _self_check
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.environment import (
    SandboxEnvironment,
)
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment

# Pull the portable check functions into this module so pytest collects them as
# tests, each driven by the `sandbox_env` fixture below.
from inspect_ai.util._sandbox.self_check import *  # noqa: F401, F403

# conftest wraps tests carrying this attribute in flaky_retry (docker execs
# flake in CI); checks xfail-marked via sandbox_env run once, unretried
for _name in _self_check.__all__:
    getattr(_self_check, _name)._needs_flaky_retry = True


@dataclass
class SandboxConfig:
    """A sandbox to run the self-check suite against.

    Attributes:
        id: pytest parameter id (the `[...]` suffix on each generated case).
        env_type: the SandboxEnvironment implementation under test.
        config: path to a compose file, or None for the provider default.
        requires_docker: skip these cases when Docker isn't installed.
        xfails: check name -> reason, for checks this sandbox can't satisfy.
        skips: check name -> reason, for checks inapplicable to this configuration.
        docker_exec: value of `INSPECT_DOCKER_EXEC` for the checks, so the
            Docker configurations cover both exec paths whatever the shell sets.
            None for the local sandbox.
    """

    id: str
    env_type: type[SandboxEnvironment]
    config: str | None
    requires_docker: bool
    xfails: dict[str, str] = field(default_factory=dict)
    skips: dict[str, str] = field(default_factory=dict)
    docker_exec: str | None = None


def _compose(name: str) -> str:
    return str(Path(__file__).parent / name)


SANDBOX_CONFIGS = [
    SandboxConfig(
        id="local",
        env_type=LocalSandboxEnvironment,
        config=None,
        requires_docker=False,
        xfails={
            "test_exec_as_user": "local sandbox cannot switch users",
            "test_exec_timeout_not_raised_on_fast_signal_death": (
                "local sandbox doesn't wrap commands with in-container `timeout`, so "
                "the signal exit code semantics differ (returns -15 not 143)"
            ),
        },
        skips={
            "test_read_file_as_user": "local sandbox cannot switch users",
            "test_write_file_as_user": "local sandbox cannot switch users",
        },
    ),
    # Default docker-compose runs as root, which can overwrite read-only files.
    SandboxConfig(
        id="docker-root",
        env_type=DockerSandboxEnvironment,
        config=None,
        requires_docker=True,
        xfails={
            "test_write_text_file_without_permissions": "root can overwrite a read-only file",
            "test_write_binary_file_without_permissions": "root can overwrite a read-only file",
        },
        skips={
            "test_read_file_not_allowed": "root can read files without read bits",
        },
        docker_exec="cli",
    ),
    # A non-root user, so read-only/permission semantics hold.
    SandboxConfig(
        id="docker-nonroot",
        env_type=DockerSandboxEnvironment,
        config=_compose("test_sandbox_compose.yaml"),
        requires_docker=True,
        docker_exec="cli",
    ),
    # Alpine's busybox coreutils differ from GNU, and this broke things in the past.
    SandboxConfig(
        id="docker-nonroot-alpine",
        env_type=DockerSandboxEnvironment,
        config=_compose("test_sandbox_compose_alpine.yaml"),
        requires_docker=True,
        docker_exec="cli",
    ),
]


# The Docker configurations again, with exec through the Docker Engine API.
SANDBOX_CONFIGS += [
    replace(cfg, id=f"{cfg.id}-api", docker_exec="api")
    for cfg in SANDBOX_CONFIGS
    if cfg.env_type is DockerSandboxEnvironment
]


def _config_params() -> list[ParameterSet]:
    docker_installed = is_docker_installed()
    params = []
    for cfg in SANDBOX_CONFIGS:
        marks = [pytest.mark.slow]
        if cfg.requires_docker:
            marks.append(
                pytest.mark.skipif(
                    not docker_installed,
                    reason="Test doesn't work without Docker installed.",
                )
            )
        params.append(pytest.param(cfg, id=cfg.id, marks=marks))
    return params


class ConfigAndEnv(NamedTuple):
    cfg: SandboxConfig
    env: SandboxEnvironment


# Module-scoped: one env per config, shared by all checks (like the old
# self_check() runner) — a per-check env meant a docker compose up/down per
# check and tripled the slow-tools CI job. Checks must clean up after
# themselves. anyio's default anyio_backend fixture is module-scoped, so this
# works, and setup and teardown share the fixture's async context: the docker
# provider stashes running projects in a ContextVar during init and reads it
# back at cleanup — losing that context is the LookupError that sank
# https://github.com/UKGovernmentBEIS/inspect_ai/pull/347 under pytest-asyncio.
# Setup needs its own retry: conftest's flaky_retry wraps only test functions,
# and pytest caches a module-scoped fixture exception for the whole scope, so
# one transient `compose up` failure would fail all ~44 checks in one go.
async def _init_envs_with_retry(
    cfg: SandboxConfig, task_name: str
) -> dict[str, SandboxEnvironment]:
    attempts = 4  # aligned with conftest's flaky_retry(max_retries=3)
    for attempt in range(1, attempts + 1):
        try:
            await cfg.env_type.task_init(task_name=task_name, config=cfg.config)
            return await cfg.env_type.sample_init(
                task_name=task_name, config=cfg.config, metadata={}
            )
        except Exception:
            # tear down the half-initialized project so the next attempt (and,
            # on the last one, the test session) starts clean
            with contextlib.suppress(Exception):
                await cfg.env_type.task_cleanup(
                    task_name=task_name, config=cfg.config, cleanup=True
                )
            if attempt == attempts:
                raise
    raise AssertionError("unreachable")


@pytest.fixture(scope="module", params=_config_params())
async def _config_and_env(
    request,
) -> AsyncIterator[ConfigAndEnv]:
    cfg: SandboxConfig = request.param
    task_name = f"{__name__}_{cfg.id}"
    envs = await _init_envs_with_retry(cfg, task_name)
    try:
        yield ConfigAndEnv(cfg=cfg, env=envs["default"])
    finally:
        await cfg.env_type.sample_cleanup(
            task_name=task_name, config=cfg.config, environments=envs, interrupted=False
        )
        await cfg.env_type.task_cleanup(
            task_name=task_name, config=cfg.config, cleanup=True
        )


# Must stay function-scoped: skips and xfails apply to individual checks.
@pytest.fixture
def sandbox_env(
    request, monkeypatch: pytest.MonkeyPatch, _config_and_env: ConfigAndEnv
) -> SandboxEnvironment:
    # Known failures vary per sandbox, so apply them here rather than on the
    # (shared, provider-agnostic) check functions. originalname is the check's
    # function name without the parametrize suffix.
    skip_reason = _config_and_env.cfg.skips.get(request.node.originalname)
    if skip_reason is not None:
        pytest.skip(skip_reason)
    reason = _config_and_env.cfg.xfails.get(request.node.originalname)
    if reason is not None:
        request.node.add_marker(pytest.mark.xfail(reason=reason, strict=True))
    if _config_and_env.cfg.docker_exec is not None:
        monkeypatch.setenv("INSPECT_DOCKER_EXEC", _config_and_env.cfg.docker_exec)

    return _config_and_env.env


@pytest.mark.parametrize("user", [None, "root"])
async def test_docker_timeout_ignores_untrusted_path(
    sandbox_env: SandboxEnvironment, user: str | None
) -> None:
    """Timeout uses system utilities while the requested command keeps its PATH."""
    if not isinstance(sandbox_env, DockerSandboxEnvironment):
        pytest.skip("Docker-specific timeout wrapper")

    result = await sandbox_env.exec(["mktemp", "-d"])
    assert result.success, result.stderr
    directory = result.stdout.strip()
    try:
        await sandbox_env.write_file(
            f"{directory}/timeout", "#!/bin/sh\nprintf 'planted timeout ran\\n'\n"
        )
        await sandbox_env.write_file(
            f"{directory}/path-probe", '#!/bin/sh\nprintf "%s" "$1"\n'
        )
        result = await sandbox_env.exec(
            [
                "chmod",
                "755",
                directory,
                f"{directory}/timeout",
                f"{directory}/path-probe",
            ]
        )
        assert result.success, result.stderr

        argument = "literal spaces; $HOME $(id)"
        result = await sandbox_env.exec(
            ["path-probe", argument],
            env={"PATH": directory},
            user=user,
            timeout=10,
        )
        assert result.success, result.stderr
        assert result.stdout == argument
    finally:
        await sandbox_env.exec(["rm", "-rf", directory])
