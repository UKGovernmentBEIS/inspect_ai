import contextlib
import json
import os
import shlex
import time
from logging import getLogger
from pathlib import Path
from typing import Any, Literal, cast, overload

import yaml
from pydantic import BaseModel

from inspect_ai._util.cpu import effective_cpu_count
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.trace import trace_message
from inspect_ai.util._concurrency import concurrency as concurrency_manager
from inspect_ai.util._display import display_type, display_type_plain
from inspect_ai.util._sandbox._privileged import pinned_command
from inspect_ai.util._sandbox.environment import SandboxUnavailableError
from inspect_ai.util._sandbox.limits import SandboxEnvironmentLimits
from inspect_ai.util._subprocess import (
    ExecResult,
    StdoutReader,
    SubprocessRun,
    run_subprocess,
    subprocess,
)

from .config import auto_compose_dir, is_auto_compose_file
from .failure import classify_exec_failure, raise_for_unsupported_user
from .internet import validate_compose_internet_access
from .mounts import validate_compose_mounts
from .prereqs import (
    DOCKER_COMPOSE_REQUIRED_VERSION_PULL_POLICY,
    validate_docker_compose,
)
from .service import ComposeService, services_healthcheck_time
from .util import (
    TRACE_DOCKER,
    ComposeProject,
    check_project_prefix,
    is_inspect_project,
)

logger = getLogger(__name__)

# How long to wait for compose environment to pass a health check
COMPOSE_WAIT = 600

# Allowance for the work `compose up` does before its health wait starts (creating
# and starting containers, waiting on their dependencies), which Docker does not
# count against the `--wait-timeout` of its health wait (each dependency wait gets
# its own `--wait-timeout`) but which does count against our timeout
COMPOSE_STARTUP_ALLOWANCE = 60


async def compose_up(
    project: ComposeProject, services: dict[str, ComposeService]
) -> ExecResult[str]:
    # compute the maximum amount of time we will
    up_command = ["up", "--detach", "--wait"]

    # are there healthchecks in the service definitions? if so then peg our timeout
    # at the maximum total wait time plus time to start. otherwise, pick a reasonable
    # default
    healthcheck_time = services_healthcheck_time(services)
    if healthcheck_time > 0:
        timeout: int = COMPOSE_STARTUP_ALLOWANCE + healthcheck_time
        trace_message(
            logger,
            TRACE_DOCKER,
            f"Docker services startup timeout: {timeout} (healthcheck estimate {healthcheck_time})",
        )
    else:
        timeout = COMPOSE_WAIT

    # keep docker's wait longer than our timeout, so a service that is still starting
    # when our timeout expires fails with a TimeoutError (the result of `up` is not
    # checked, see below)
    up_command.extend(["--wait-timeout", str(timeout + 1)])

    # Start the environment. Note that we don't check the result because docker will
    # return a non-zero exit code for services that exit (even successfully) when
    # passing the --wait flag (see https://github.com/docker/compose/issues/10596).
    # In practice, we will catch any errors when calling compose_check_running()
    # immediately after we call compose_up().
    result = await compose_command(up_command, project=project, timeout=timeout)
    return result


async def compose_down(project: ComposeProject, quiet: bool = True) -> None:
    # set cwd to config file directory
    cwd = os.path.dirname(project.config) if project.config else None

    # shut down docker containers. default internal timeout is 10 seconds
    # but we've seen reports of this handing, so add a proess timeout
    TIMEOUT = 300
    try:
        result = await compose_command(
            ["down", "--volumes"],
            project=project,
            cwd=cwd,
            timeout=TIMEOUT,
            capture_output=quiet,
            ansi="never",
        )

        if not result.success:
            msg = f"Failed to stop docker service {result.stderr}"
            logger.warning(msg)

    except TimeoutError:
        logger.warning(
            f"Docker compose down for project '{project.name}' timed out after {TIMEOUT} seconds."
        )

    try:
        await compose_cleanup_images(project=project, cwd=cwd, timeout=TIMEOUT)
    except TimeoutError:
        logger.warning(
            f"Docker image cleanup for project '{project.name}' timed out after {TIMEOUT} seconds."
        )


_READ_FILE_TIMEOUT = 600


async def compose_read_archive(
    service: str,
    file: str,
    project: ComposeProject,
    read_archive: StdoutReader,
    user: str | None = None,
) -> bytes:
    """Read a file archive as the requested user, without host extraction.

    Tar follows symlinks under that user's permissions. It does not recurse
    into directories; the existing archive reader rejects non-regular files.
    GNU tar's changed-file warning permits a best-effort read; shrinking-file
    and other errors propagate. Cancellation has the same in-container timeout
    fallback as Docker exec.
    """
    command = [
        "exec",
        "-T",
        "--workdir",
        "/",
        "--env",
        "LC_ALL=C",
        "--env",
        "TAR_OPTIONS=",
    ]
    if user is not None:
        command.extend(["--user", user])
    command.extend(
        [
            service,
            "/usr/bin/timeout",
            "-k",
            "5s",
            f"{_READ_FILE_TIMEOUT}s",
            *pinned_command(["tar", "-chf", "-", "--no-recursion", "--", file]),
        ]
    )
    start_time = time.monotonic()
    result = await compose_command(
        command,
        project=project,
        timeout=_READ_FILE_TIMEOUT + 10,
        timeout_retry=False,
        text=False,
        stdout_reader=read_archive,
        output_limit=SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE,
    )
    if result.returncode == 124 or (
        result.returncode in (137, 143)
        and time.monotonic() - start_time >= _READ_FILE_TIMEOUT
    ):
        raise TimeoutError(
            f"Docker read_file timed out after {_READ_FILE_TIMEOUT} seconds"
        )
    if not result.success and not _tar_file_changed(result):
        stderr = result.stderr.decode(errors="replace")
        diagnostic = (
            result.stderr
            or result.stdout[: SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE]
        ).decode(errors="replace")
        raise_for_unsupported_user(diagnostic, user)
        if result.returncode in (126, 127):
            raise SandboxUnavailableError(
                "Docker read_file could not execute its required tools "
                f"(/usr/bin/timeout, /bin/sh and tar): {diagnostic}"
            )
        failure = classify_exec_failure(result, wrapper=None)
        if failure is not None:
            raise failure
        raise RuntimeError(f"Failed to read file '{file}': {stderr}")
    return result.stdout


def _tar_file_changed(result: ExecResult[bytes]) -> bool:
    """Recognize only GNU tar's changed-file warning with complete diagnostics."""
    if (
        result.returncode != 1
        or len(result.stderr) >= SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE
    ):
        return False
    changed = False
    for line in result.stderr.decode(errors="replace").splitlines():
        if line.startswith("tar: ") and line.endswith(": file changed as we read it"):
            changed = True
        elif line not in (
            "tar: Removing leading `/' from member names",
            "tar: Removing leading `/' from hard link targets",
            "tar: Removing leading '/' from member names",
            "tar: Removing leading '/' from hard link targets",
        ):
            return False
    return changed


async def compose_check_running(
    services: list[str], project: ComposeProject
) -> list[str]:
    # Check to ensure that the status of containers is healthy
    running_services = await compose_ps(project=project, status="running")
    exited_services = await compose_ps(project=project, status="exited")
    successful_services = running_services + [
        service for service in exited_services if service["ExitCode"] == 0
    ]

    if len(successful_services) > 0:
        if len(successful_services) != len(services):
            return []
    else:
        return []

    return [service["Service"] for service in running_services]


async def compose_ps(
    project: ComposeProject,
    status: Literal[
        "paused", "restarting", "removing", "running", "dead", "created", "exited"
    ]
    | None = None,
    all: bool = False,
    timeout: int = 300,
) -> list[dict[str, Any]]:
    command = ["ps", "--format", "json"]
    if all:
        command.append("--all")
    if status:
        command = command + ["--status", status]
    result = await compose_command(command, project=project, timeout=timeout)
    if not result.success:
        msg = f"Error querying for running services: {result.stderr}"
        raise RuntimeError(msg)

    output = result.stdout.strip()
    if len(output) > 0:
        return [
            cast(dict[str, Any], json.loads(service)) for service in output.split("\n")
        ]
    else:
        return []


async def compose_build(project: ComposeProject, capture_output: bool = False) -> None:
    result = await compose_command(
        ["build"],
        project=project,
        timeout=None,  # no timeout for build
        capture_output=capture_output,
    )
    if not result.success:
        msg = "Failed to build docker containers"
        raise PrerequisiteError(msg)


async def compose_pull(
    service: str, project: ComposeProject, capture_output: bool = False
) -> ExecResult[str]:
    await validate_docker_compose(DOCKER_COMPOSE_REQUIRED_VERSION_PULL_POLICY)

    return await compose_command(
        ["pull", "--ignore-buildable", "--policy", "missing", service],
        project=project,
        timeout=None,  # no timeout for pull
        capture_output=capture_output,
    )


PREBUILT_IMAGES_ERROR_PREFIX = (
    "Sandbox images are expected to be prebuilt (sandbox_prebuilt is set) but "
)


async def compose_verify_prebuilt_images(
    project: ComposeProject, services: dict[str, ComposeService]
) -> None:
    unnamed: list[str] = []
    missing: list[str] = []
    for name, service in services.items():
        if "build" not in service and not service.get("x-local"):
            continue
        image = service.get("image")
        if not image:
            unnamed.append(name)
        elif not await docker_image_exists_locally(image):
            missing.append(f"{name} ({image})")
    problems: list[str] = []
    if unnamed:
        if project.config is not None and is_auto_compose_file(project.config):
            problems.append(
                "the task's sandbox config does not name an 'image' under which a "
                "prebuilt image can be located. Name one via an 'image' key in a "
                "compose.yaml, or via 'image' on the sandbox's ComposeService"
            )
        else:
            problems.append(
                "no prebuilt image can be located for these services because they have a 'build' "
                "section but no 'image' key. Add an explicit 'image' name to the compose file and "
                f"provide the image under that name: {', '.join(unnamed)}"
            )
    if missing:
        problems.append(
            "these services' images are not present in the Docker image store: "
            f"{', '.join(missing)}"
        )
    if problems:
        raise PrerequisiteError(
            PREBUILT_IMAGES_ERROR_PREFIX + ". Additionally, ".join(problems)
        )


async def docker_image_exists_locally(image: str) -> bool:
    """Check whether a docker image is already present in the local daemon."""
    result = await subprocess(
        ["docker", "image", "inspect", image],
        capture_output=True,
    )
    return result.success


async def compose_exec(
    command: list[str],
    *,
    project: ComposeProject,
    timeout: int | None,
    timeout_retry: bool = True,
    concurrency: bool = True,
    input: str | bytes | None = None,
    output_limit: int | None = None,
) -> ExecResult[str]:
    return await compose_command(
        ["exec"] + command,
        project=project,
        timeout=timeout,
        timeout_retry=timeout_retry,
        input=input,
        forward_env=False,
        output_limit=output_limit,
        concurrency=concurrency,
    )


def _user_compose_file(project: ComposeProject) -> str | None:
    """The project's Compose file, unless Inspect generated it."""
    if project.config is None or is_auto_compose_file(project.config):
        return None
    # a generated file's path is resolved, and the data directory may be a link
    if Path(project.config).parent == auto_compose_dir().resolve():
        return None
    return project.config


async def compose_services(project: ComposeProject) -> dict[str, ComposeService]:
    result = await compose_command(["config"], project=project, timeout=300)
    if not result.success:
        raise RuntimeError(f"Error reading docker config: {result.stderr}")
    config = yaml.safe_load(result.stdout)
    await validate_compose_mounts(config, project.name)
    validate_compose_internet_access(
        config, project.name, _user_compose_file(project), project.task_name
    )
    check_project_prefix(config, project.name)
    return cast(dict[str, ComposeService], config["services"])


class Project(BaseModel):
    Name: str
    Status: str
    ConfigFiles: str | None


async def compose_ls() -> list[Project]:
    result = await subprocess(["docker", "compose", "ls", "--all", "--format", "json"])
    if result.success:
        projects: list[dict[str, Any]] = json.loads(result.stdout)
        projects = [
            p for p in projects if is_inspect_project(p["Name"], p.get("ConfigFiles"))
        ]
        return [Project(**project) for project in projects]
    else:
        raise RuntimeError(result.stderr)


async def compose_cleanup_images(
    project: ComposeProject,
    *,
    cwd: str | None = None,
    timeout: int | None,
) -> None:
    # List the images that would be created for this compose
    images_result = await compose_command(
        ["config", "--images"], project=project, timeout=timeout, cwd=cwd
    )

    # Remove those images explicitly
    if images_result.success:
        for image in images_result.stdout.strip().split("\n"):
            # See if this image was created by
            # inspect directly
            if image.startswith(project.name):
                # see if this image is present
                image_result = await subprocess(
                    ["docker", "images", "-q", image],
                    timeout=timeout,
                    capture_output=True,
                )

                remove_image = True
                if image_result.success:
                    remove_image = len(image_result.stdout) != 0

                # remove the image
                if remove_image:
                    result = await subprocess(
                        ["docker", "rmi", image],
                        timeout=timeout,
                        capture_output=True,
                    )
                    if not result.success:
                        msg = f"Failed to cleanup docker image {result.stderr}"
                        logger.warning(msg)


@overload
async def compose_command(
    command: list[str],
    *,
    project: ComposeProject,
    timeout: int | None,
    timeout_retry: bool = True,
    concurrency: bool = True,
    input: str | bytes | None = None,
    cwd: str | Path | None = None,
    forward_env: bool = True,
    capture_output: bool = True,
    output_limit: int | None = None,
    ansi: Literal["never", "always", "auto"] | None = None,
    text: Literal[True] = True,
    stdout_reader: StdoutReader | None = None,
) -> ExecResult[str]: ...


@overload
async def compose_command(
    command: list[str],
    *,
    project: ComposeProject,
    timeout: int | None,
    timeout_retry: bool = True,
    concurrency: bool = True,
    input: str | bytes | None = None,
    cwd: str | Path | None = None,
    forward_env: bool = True,
    capture_output: bool = True,
    output_limit: int | None = None,
    ansi: Literal["never", "always", "auto"] | None = None,
    text: Literal[False],
    stdout_reader: StdoutReader | None = None,
) -> ExecResult[bytes]: ...


async def compose_command(
    command: list[str],
    *,
    project: ComposeProject,
    timeout: int | None,
    timeout_retry: bool = True,
    concurrency: bool = True,
    input: str | bytes | None = None,
    cwd: str | Path | None = None,
    forward_env: bool = True,
    capture_output: bool = True,
    output_limit: int | None = None,
    ansi: Literal["never", "always", "auto"] | None = None,
    text: bool = True,
    stdout_reader: StdoutReader | None = None,
) -> ExecResult[str] | ExecResult[bytes]:
    # The base docker compose command
    compose_command = ["docker", "compose"]

    # env to forward
    env = project.env if (project.env and forward_env) else {}

    # ansi (apply global override)
    if display_type_plain():
        ansi = "never"
    if ansi:
        compose_command = compose_command + ["--ansi", ansi]

    # quiet if display is none
    if display_type() == "none":
        compose_command = compose_command + ["--progress", "quiet"]

    # add project scope
    compose_command = compose_command + ["--project-name", project.name]

    # add config file if specified
    if project.config:
        compose_command = compose_command + ["-f", project.config]

    # build final command
    compose_command = compose_command + command

    # set a concurrency limit for docker CLI invocations.
    # this should help with running more containers in parallel while avoiding hangs on some systems
    # (sized off the processors this process may use, not the host's — see
    # `effective_cpu_count`)
    DEFAULT_CLI_CONCURRENCY = max(effective_cpu_count() * 2, 4)
    docker_cli_concurrency = int(
        os.environ.get("INSPECT_DOCKER_CLI_CONCURRENCY", DEFAULT_CLI_CONCURRENCY)
    )

    # function to run command (wrapped in concurrency limiter)
    async def run_command(
        command_timeout: int | None,
    ) -> SubprocessRun[str] | SubprocessRun[bytes]:
        concurrency_ctx = (
            concurrency_manager("docker-cli", docker_cli_concurrency, visible=False)
            if concurrency
            else contextlib.nullcontext()
        )
        async with concurrency_ctx:
            return await run_subprocess(
                compose_command,
                text=text,
                input=input,
                cwd=cwd,
                env=env,
                timeout=command_timeout,
                capture_output=capture_output,
                output_limit=output_limit,
                concurrency=concurrency,
                stdout_reader=stdout_reader,
            )

    # we have observed underlying unreliability in docker compose in some linux
    # environments on EC2 -- this exhibits in very simple commands (e.g. compose config)
    # simply never returning. this tends to happen when we know there is a large
    # number of commands in flight (task/sample init) so could be some sort of
    # timing issue / race condition in the docker daemon. we've also observed that
    # these same commands succeed if you just retry them. therefore, we add some
    # extra resiliance by retrying commands with a timeout once. we were observing
    # commands hanging at a rate of ~ 1/1000, so we retry up to twice (tweaking the
    # retry time down) to make the odds of hanging vanishingly small.
    # under the same conditions we have also seen the compose CLI process exit
    # before reading its stdin when dockerd fails the exec attach (its exit
    # status and output are not a reliable signal of this, so we key on the
    # unread stdin). retry that too; when retries are exhausted the CLI's own
    # result is returned so the caller sees what the command did.

    if timeout is not None:
        MAX_RETRIES = 2
        retries = 0
        while True:
            command_timeout = max(
                timeout if retries == 0 else (min(timeout, 60) // retries), 1
            )
            try:
                run = await run_command(command_timeout)
            except TimeoutError as e:
                retries += 1
                if timeout_retry and (retries <= MAX_RETRIES):
                    logger.info(
                        f"Retrying docker compose command after timeout: "
                        f"{shlex.join(compose_command)}"
                    )
                    continue
                raise TimeoutError(
                    f"Docker compose command '{command}' timed out after {timeout} seconds"
                ) from e
            if run.stdin_written:
                return run.result
            retries += 1
            if timeout_retry and (retries <= MAX_RETRIES):
                logger.info(
                    f"Retrying docker compose command that exited before reading "
                    f"its stdin: {shlex.join(compose_command)}"
                )
                continue
            logger.warning(
                f"Docker compose command exited before reading its stdin; "
                f"giving up after {retries} attempt(s): {shlex.join(compose_command)}"
            )
            return run.result

    else:
        return (await run_command(timeout)).result
