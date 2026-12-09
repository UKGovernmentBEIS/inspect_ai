import base64
import errno
import functools
import io
import json
import posixpath
import shlex
import tarfile
import time
from collections.abc import Awaitable, Callable
from logging import getLogger
from pathlib import Path, PurePosixPath
from typing import Literal, NamedTuple, Union, overload

import anyio
from anyio.abc import ByteReceiveStream
from typing_extensions import override

from inspect_ai._telemetry._context import ExecContext, current_exec_context
from inspect_ai._telemetry._event_metadata import report_exec_telemetry
from inspect_ai._telemetry._ids import (
    EXEC_MARKER_ENV,
    TRACEPARENT_ENV,
    new_exec_marker,
    traceparent,
)
from inspect_ai._telemetry._labels import sample_container_labels
from inspect_ai._telemetry._registrations import (
    exec_finished,
    exec_started,
    register_exec,
    registrations_active,
)
from inspect_ai._telemetry._settings import agent_telemetry_enabled
from inspect_ai._util.cpu import effective_cpu_count
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.trace import trace_action
from inspect_ai.util._subprocess import ExecResult, subprocess

from .._privileged import pinned_command, pinned_shell_command
from ..compose import COMPOSE_FILES, DOCKERFILE, ComposeConfig
from ..environment import (
    HostMapping,
    PortMapping,
    SandboxConnection,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxTimeoutError,
    SandboxUnavailableError,
    SandboxUserUnsupportedError,
    sandbox_prebuilt,
)
from ..limits import OutputLimitExceededError, SandboxEnvironmentLimits
from ..registry import sandboxenv
from ..setup import current_task_init_env
from ._engine_api import (
    DaemonUnreachableError,
    EngineAPIError,
    EngineExecResult,
    docker_endpoint,
    docker_exec_mode,
    exec_in_container,
    find_container,
)
from .cleanup import (
    cli_cleanup,
    project_cleanup,
    project_cleanup_shutdown,
    project_cleanup_startup,
    project_discard_auto_compose,
    project_record_auto_compose,
    project_startup,
)
from .compose import (
    PREBUILT_IMAGES_ERROR_PREFIX,
    compose_build,
    compose_check_running,
    compose_cleanup_images,
    compose_exec,
    compose_ps,
    compose_pull,
    compose_read_archive,
    compose_services,
    compose_up,
    compose_verify_prebuilt_images,
    docker_image_exists_locally,
)
from .diagnostics import sandbox_unavailable_diagnostics, service_dead
from .failure import (
    InjectedWrapper,
    classify_exec_failure,
    raise_for_unsupported_user,
)
from .prereqs import validate_prereqs
from .util import ComposeProject, compose_project_prefix, task_project_name

logger = getLogger(__name__)

# Room for the tar headers, padding and end-of-archive blocks around a file at
# the read size limit.
_READ_FILE_ARCHIVE_OVERHEAD = 64 * 1024


@sandboxenv(name="docker")
class DockerSandboxEnvironment(SandboxEnvironment):
    @classmethod
    def config_files(cls) -> list[str]:
        return COMPOSE_FILES + [DOCKERFILE]

    @classmethod
    def is_docker_compatible(cls) -> bool:
        return True

    @classmethod
    def default_concurrency(cls) -> int | None:
        # `effective_cpu_count()` rather than `os.cpu_count()`: an eval running
        # inside a CPU-limited container would otherwise size its sandbox
        # concurrency off the host's processors and oversubscribe its own quota
        return 2 * effective_cpu_count()

    @classmethod
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        # validate prereqs
        await validate_prereqs()

        # intialize project cleanup
        project_cleanup_startup()

        project: ComposeProject | None = None
        owns_auto_compose = False
        try:
            # create project
            project = await ComposeProject.create(
                name=task_project_name(task_name, compose_project_prefix(config)),
                config=config,
                env=current_task_init_env(),
            )

            # record auto compose
            owns_auto_compose = project_record_auto_compose(project)

            services = await compose_services(project)

            prebuilt = sandbox_prebuilt()
            if prebuilt:
                await compose_verify_prebuilt_images(project, services)
            else:
                # build containers which are out of date
                await compose_build(project)

                # cleanup images created during build
                await compose_cleanup_images(project, timeout=300)

            for name, service in services.items():
                # if the service has an explicit container_name then
                # error (as this won't work w/ epochs > 1)
                container_name = service.get("container_name", None)
                if container_name:
                    raise PrerequisiteError(
                        f"ERROR: Docker service '{name}' includes an explicitly configured container_name ('{container_name}'). This is not permitted, as container names should be provisioned by Docker compose and an explicit container_name will not work with epochs > 1."
                    )

                # pull any remote images
                image = service.get("image", None)
                if service.get("build", None) is None and not service.get("x-local"):
                    # skip the pull if the image is already available locally
                    # (avoids noisy errors for images loaded via 'docker load')
                    if image and await docker_image_exists_locally(image):
                        print(f"Service {name}: using local image '{image}'.")
                        continue
                    pull_result = await compose_pull(name, project)
                    if not pull_result.success:
                        image = service.get("image", "(unknown)")
                        if prebuilt:
                            raise PrerequisiteError(
                                PREBUILT_IMAGES_ERROR_PREFIX
                                + f"the image '{image}' for service '{name}' is not present in the Docker image store and could not be pulled."
                            )
                        logger.error(
                            f"Failed to pull docker image '{image}' from remote registry. If this is a locally built image add 'x-local: true' to the the service definition to prevent this error."
                        )

        except BaseException as ex:
            # the registry is shared with the batch's live samples and other
            # configs, so release only a file this startup alone registered;
            # the batch's final task_cleanup still runs for everything else
            if project is not None and owns_auto_compose:
                project_discard_auto_compose(project)
            raise ex

    @override
    @classmethod
    async def task_init_environment(
        cls, config: SandboxEnvironmentConfigType | None, metadata: dict[str, str]
    ) -> dict[str, str]:
        # get interpolated environment variables and underlying config path and text
        resolved = resolve_config_environment(config, metadata)

        # don't even consider sample-specific environment if there are no sample metadata refs
        if resolved and len(resolved.env) > 0:
            # resolve images using our env vars
            result = await subprocess(
                ["docker", "compose", "-f", resolved.config_file, "config", "--images"],
                env=resolved.env,
            )
            if result.success:
                # look through the images, if one of them doesn't apper in the the
                # config text then this compose file requires its own sample specific
                # environment for resolution
                images = result.stdout.strip().splitlines()
                for image in images:
                    if image not in resolved.config_text:
                        return resolved.env
            else:
                logger.warning(
                    f"Unexpected error reading compose file '{resolved.config_file}': {result.stderr}"
                )

        # no per-sample environment required
        return {}

    @override
    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        # create environment variables for sample metadata
        resolved = resolve_config_environment(config, metadata)
        env = resolved.env if resolved is not None else {}

        # create project
        from inspect_ai.log._samples import sample_active

        sample = sample_active()
        labels = (
            sample_container_labels(current_exec_context())
            if agent_telemetry_enabled()
            else {}
        )
        project = await ComposeProject.create(
            name=task_project_name(task_name, compose_project_prefix(config)),
            config=config,
            sample_id=sample.sample.id if sample is not None else None,
            epoch=sample.epoch if sample is not None else None,
            env=env,
            labels=labels or None,
        )

        # note that the project is running
        project_startup(project)

        try:
            # enumerate the services that will be created
            services = await compose_services(project)

            # start the services
            result = await compose_up(project, services)

            # check to ensure that the services are running
            running_services = await compose_check_running(
                list(services.keys()), project=project
            )

            if not running_services:
                raise RuntimeError(
                    f"No services started.\nCompose up stderr: {result.stderr}"
                )

            # create sandbox environments for all running services
            default_service: str | None = None
            environments: dict[str, SandboxEnvironment] = {}
            for service, service_info in services.items():
                if service in running_services:
                    # update the project w/ the working directory
                    working_dir = await container_working_dir(service, project)

                    # create the docker sandbox environemnt
                    docker_env = DockerSandboxEnvironment(service, project, working_dir)

                    # save reference to default service if requested
                    if service_info.get("x-default", False):
                        default_service = service

                    # record service => environment
                    environments[service] = docker_env

            # confirm that we have a 'default' environemnt
            if environments.get("default", None) is None and default_service is None:
                raise RuntimeError(
                    "No 'default' service found in Docker compose file. "
                    + "You should either name a service 'default' or add "
                    + "'x-default: true' to one of your service definitions."
                )

            # ensure that the default service is first in the dictionary
            default_service = default_service or "default"
            default_environment = environments[default_service]
            del environments[default_service]
            environments = {default_service: default_environment} | environments

        except BaseException as ex:
            await project_cleanup(project, True)
            raise ex

        return environments

    @override
    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        # if we were interrupted then wait unil the end of the task to cleanup
        # (this enables us to show output for the cleanup operation)
        if not interrupted:
            # extract project from first environment
            project = (
                next(iter(environments.values()))
                .as_type(DockerSandboxEnvironment)
                ._project
            )
            # cleanup the project
            await project_cleanup(project=project, quiet=True)

    @classmethod
    async def task_cleanup(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None, cleanup: bool
    ) -> None:
        await project_cleanup_shutdown(cleanup)

    @classmethod
    async def cli_cleanup(cls, id: str | None) -> None:
        await cli_cleanup(id)

    def __init__(self, service: str, project: ComposeProject, working_dir: str) -> None:
        super().__init__()
        self._service = service
        self._project = project
        self._working_dir = working_dir
        self._unavailable_diagnostics_logged = False
        self._container_id: str | None = None

    @override
    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        # additional args
        args = []

        final_cwd = PurePosixPath(self._working_dir if cwd is None else cwd)
        if not final_cwd.is_absolute():
            final_cwd = self._working_dir / final_cwd

        args.append("--workdir")
        args.append(str(final_cwd))

        if user:
            args.append("--user")
            args.append(user)

        marker: str | None = None
        context: ExecContext | None = None
        exec_env = env
        if agent_telemetry_enabled():
            # The marker replaces a caller's value, since it identifies this
            # exec to telemetry.
            marker = new_exec_marker()
            exec_env = {**(env or {}), EXEC_MARKER_ENV: marker}
            context = current_exec_context()
            if context.sample_uuid is not None and context.span_id is not None:
                # A caller's TRACEPARENT is kept, since it may belong to an
                # agent's own trace.
                exec_env.setdefault(
                    TRACEPARENT_ENV, traceparent(context.sample_uuid, context.span_id)
                )

        # Forward environment commands to docker compose exec so they
        # will be available to the bash command
        if exec_env:
            for key, value in exec_env.items():
                args.append("--env")
                args.append(f"{key}={value}")

        # wrap with in-container `timeout` so the actual process tree
        # is killed when the timeout fires (docker exec detaches on
        # signal rather than forwarding it, so a host-level timeout
        # alone leaves orphaned processes inside the container).
        in_container_cmd = cmd
        if timeout is not None:
            # Absolute path: the wrapper runs as `user` (root for privileged
            # commands) before anything of ours, so it must not be resolved
            # through the image's possibly user-writable PATH. The requested
            # command keeps whatever PATH the caller gave it (see the `exec`
            # contract in `environment.py`).
            in_container_cmd = ["/usr/bin/timeout", "-k", "5s", f"{timeout}s", *cmd]

        # add a buffer to the host timeout so the in-container timeout
        # fires first under normal conditions. the in-container timeout
        # takes up to {timeout + 5}s to complete (timeout + SIGKILL grace),
        # so add 10s for slack and daemon round-trip. the existing host
        # timeout retry mechanism in compose_command only fires on host
        # TimeoutError (genuine daemon hangs); when the in-container
        # timeout fires we get exit 124 returned cleanly and no retry.
        host_timeout = timeout + 10 if timeout is not None else None

        socket_path = await _engine_api_socket()
        if marker is not None and context is not None:
            register_exec(
                marker,
                context,
                sandbox="docker",
                project=self._project.name,
                service=self._service,
                exec_path="cli" if socket_path is None else "api",
            )
        started_pid: int | None = None

        def report_started(pid: int, exec_id: str, container_id: str) -> None:
            nonlocal started_pid
            assert marker is not None
            started_pid = pid
            exec_started(marker, pid=pid, exec_id=exec_id, container_id=container_id)

        start_time = time.monotonic()
        try:
            if socket_path is None:
                outcome = _ExecOutcome(
                    await compose_exec(
                        args + [self._service] + in_container_cmd,
                        project=self._project,
                        timeout=host_timeout,
                        timeout_retry=timeout_retry,
                        input=input,
                        output_limit=SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE,
                        concurrency=concurrency,
                    )
                )
            else:
                outcome = await self._engine_api_exec(
                    socket_path,
                    in_container_cmd,
                    input=input,
                    cwd=str(final_cwd),
                    env=exec_env,
                    user=user,
                    timeout=host_timeout,
                    timeout_retry=timeout_retry,
                    on_started=report_started
                    if marker is not None and registrations_active()
                    else None,
                )
        except TimeoutError as ex:
            if marker is not None:
                exec_finished(marker, error=type(ex).__name__)
            # the host-side timeout expired: the in-container timeout had its
            # chance to end the command and return cleanly, and did not, so
            # the daemon or the container stopped answering. whether the
            # command is still running is unknown.
            raise SandboxTimeoutError(str(ex), reason="no_response") from ex
        except BaseException as ex:
            if marker is not None:
                exec_finished(marker, error=type(ex).__name__)
            raise
        exec_result = outcome.result
        if marker is not None:
            if (
                outcome.pid is not None
                and outcome.pid != started_pid
                and outcome.exec_id is not None
                and outcome.container_id is not None
            ):
                # The exec ended before its PID was seen while it ran.
                report_started(outcome.pid, outcome.exec_id, outcome.container_id)
            exec_finished(
                marker,
                exit_code=exec_result.returncode,
                pid=outcome.pid,
                exec_id=outcome.exec_id,
                container_id=outcome.container_id,
            )
            report_exec_telemetry(marker, outcome.pid)

        # In-container timeouts return exit codes without triggering host retries.
        # Timeout exit codes vary by implementation:
        #   124: GNU timeout, command killed by SIGTERM (the normal case)
        #   137: SIGKILL escalation via -k (command ignored SIGTERM)
        #   143: BusyBox timeout, command killed by SIGTERM (128 + 15)
        #
        # all three are ambiguous: the command can exit 124 itself (e.g. a
        # script ending in its own `timeout 10 pytest`), OOM kills also
        # produce 137, and any SIGTERM from any source produces 143. the
        # in-container timeout cannot fire before `timeout` seconds have
        # passed since this call started, so we use wall-clock time to
        # disambiguate these from actual timeouts.
        elapsed = time.monotonic() - start_time
        if timeout is not None and exec_result.returncode in (124, 137, 143):
            if elapsed >= timeout:
                partial_output = (exec_result.stdout or "") + (exec_result.stderr or "")
                raise SandboxTimeoutError(
                    f"Command timed out after {timeout} seconds",
                    truncated_output=partial_output or None,
                    reason="command",
                )
            # else: the command's own exit code or a signal death that came
            # too fast to be a timeout (e.g. OOM kill) — fall through and
            # return the ExecResult

        failure = classify_exec_failure(
            exec_result,
            wrapper=InjectedWrapper(binary=in_container_cmd[0], target=cmd[0])
            if in_container_cmd is not cmd and cmd
            else None,
        )

        # a container dying mid-command is invisible to the classifier: docker
        # reports nothing at all, just the signal-death exit code (#264).
        # ordinary commands exit silently with small codes constantly
        # (`grep -q` without a match), so only signal-death exits (> 128) pay
        # the `compose ps` confirmation, and only a positively dead container
        # escalates.
        if (
            failure is None
            and not exec_result.success
            and exec_result.returncode > 128
            and not exec_result.stdout.strip()
            and not exec_result.stderr.strip()
            and await service_dead(self._service, self._project)
        ):
            failure = SandboxUnavailableError(
                "The sandbox is not running and cannot execute: command "
                f"exited with code {exec_result.returncode} and no output, "
                f'and the container for service "{self._service}" has exited '
                "(container diagnostics logged as a warning)"
            )

        if failure is not None:
            if isinstance(failure, SandboxUnavailableError):
                await self._log_unavailable_diagnostics()
            raise failure

        return exec_result

    async def _engine_api_exec(
        self,
        socket_path: str,
        cmd: list[str],
        *,
        input: str | bytes | None,
        cwd: str,
        env: dict[str, str] | None,
        user: str | None,
        timeout: int | None,
        timeout_retry: bool,
        on_started: Callable[[int, str, str], None] | None = None,
    ) -> "_ExecOutcome":
        """Run `cmd` through the Docker Engine API instead of `docker compose exec`.

        Returns what `docker compose exec` returns, so `exec`'s classification
        of the result applies to both paths, with the exec's PID and IDs when
        it started. An error the daemon reports
        becomes exit code 1 with the CLI's message on stderr. A service with no
        running container
        raises the `SandboxUnavailableError` that the classifier raises for the
        CLI's message. When the cached container is gone or stopped, the
        container is looked up again and the exec retried once, since
        `docker compose exec` looks it up on every call. The host timeout is
        retried as `compose_command` retries it.

        Raises:
            SandboxUnavailableError: The service has no running container.
            TimeoutError: The host timeout expired on every attempt.
            EngineAPIProtocolError: A failure the daemon did not report, such
                as a malformed or cut-off response. The command's outcome is
                unknown.

        `on_started` is called with the host PID, exec ID and container ID
        once each attempt's process has started.
        """
        input_bytes = input.encode() if isinstance(input, str) else input

        async def run(container_id: str) -> EngineExecResult:
            return await exec_in_container(
                socket_path,
                container_id,
                cmd,
                input=input_bytes,
                env=env,
                user=user,
                workdir=cwd,
                output_limit=SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE,
                on_started=(
                    (lambda pid, exec_id: on_started(pid, exec_id, container_id))
                    if on_started is not None
                    else None
                ),
            )

        async def attempt() -> EngineExecResult | None:
            if self._container_id is not None:
                try:
                    return await run(self._container_id)
                except EngineAPIError as ex:
                    if not _container_not_running(ex):
                        raise
                # The service's container may have been replaced since the
                # lookup (`docker compose up --force-recreate`).
                self._container_id = None
            self._container_id = await find_container(
                socket_path, self._project.name, self._service
            )
            if self._container_id is None:
                return None
            return await run(self._container_id)

        with trace_action(
            logger,
            "Docker exec",
            f"{self._project.name} {self._service}: {shlex.join(cmd)}",
        ):
            try:
                result = await _with_host_timeout(
                    attempt, cmd, timeout=timeout, timeout_retry=timeout_retry
                )
            except DaemonUnreachableError as ex:
                return _ExecOutcome(
                    ExecResult(
                        success=False,
                        returncode=1,
                        stdout="",
                        stderr=f"{ex}. Is the docker daemon running?\n",
                    )
                )
            except EngineAPIError as ex:
                if not _container_not_running(ex):
                    # The docker CLI's wordings for an error response and for
                    # an error frame in the output stream.
                    prefix = (
                        "Error response from daemon"
                        if ex.status is not None
                        else "error from daemon in stream"
                    )
                    return _ExecOutcome(
                        ExecResult(
                            success=False,
                            returncode=1,
                            stdout="",
                            stderr=f"{prefix}: {ex.message}\n",
                        )
                    )
                result = None

        if result is None:
            self._container_id = None
            await self._log_unavailable_diagnostics()
            raise SandboxUnavailableError(
                "The sandbox is not running and cannot execute: "
                f'service "{self._service}" is not running'
            )
        return _ExecOutcome(
            ExecResult(
                success=result.returncode == 0,
                returncode=result.returncode,
                stdout=result.stdout.decode(errors="replace"),
                stderr=result.stderr.decode(errors="replace"),
            ),
            # 0 means the process never started.
            pid=result.pid or None,
            exec_id=result.exec_id,
            container_id=self._container_id,
        )

    async def _log_unavailable_diagnostics(self) -> None:
        """Log post-mortem evidence for this environment's dead container.

        Logged (not embedded in the error): the audience is the human/CI
        post-mortem, and error text reaches the model as tool output — up to
        ~12KB of agent-writable container logs per call. Collected once per
        environment: a dead sandbox fails every subsequent exec identically,
        and repeating the probes only loads a daemon that may already be
        struggling.
        """
        if self._unavailable_diagnostics_logged:
            return
        self._unavailable_diagnostics_logged = True
        logger.warning(
            await sandbox_unavailable_diagnostics(self._service, self._project)
        )

    @override
    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        if user == "":
            raise SandboxUserUnsupportedError("Docker file user must not be empty.")
        # defualt timeout for write_file operations
        TIMEOUT = 600

        # resolve relative file paths
        file = self.container_file(file)

        # The requested user may be root, so utilities must not come from the
        # image's PATH. The commands run from "/", as `read_file()`'s do: the
        # path is absolute, and the user may be unable to enter the default
        # working directory.
        parent = Path(file).parent.as_posix()
        if parent != ".":
            result = await self.exec(
                pinned_command(["mkdir", "-p", parent]), cwd="/", user=user
            )
            if not result.success:
                raise_for_unsupported_user(result.stderr or result.stdout, user)
                if "permission denied" in result.stderr.casefold():
                    raise PermissionError(errno.EACCES, "Permission denied.", file)
                msg = f"Failed to create container directory {parent}: {result.stderr}"
                raise RuntimeError(msg)

        # write the file
        if isinstance(contents, str):
            result = await self.exec(
                pinned_shell_command('set -e\ntee -- "$1" > /dev/null', file),
                input=contents,
                cwd="/",
                timeout=TIMEOUT,
                user=user,
            )
        else:
            base64_contents = base64.b64encode(contents).decode("US-ASCII")
            result = await self.exec(
                pinned_shell_command(
                    'set -e\nbase64 -d | tee -- "$1" > /dev/null', file
                ),
                input=base64_contents,
                cwd="/",
                timeout=TIMEOUT,
                user=user,
            )
        if result.returncode != 0:
            raise_for_unsupported_user(result.stderr or result.stdout, user)
            if "permission denied" in result.stderr.casefold():
                ls_result = await self.exec(
                    pinned_command(["ls", "-la", "--", parent]), cwd="/", user=user
                )
                error_string = f"Permission was denied. Error details: {result.stderr}; ls -la: {ls_result.stdout}"
                raise PermissionError(error_string)
            elif (
                "cannot overwrite directory" in result.stderr.casefold()
                or "is a directory" in result.stderr.casefold()
            ):
                raise IsADirectoryError(
                    f"Failed to write file: {file} because it is a directory already"
                )
            else:
                raise RuntimeError(f"failed to copy during write_file: {result}")

    @overload
    async def read_file(
        self, file: str, text: Literal[True] = True, *, user: str | None = None
    ) -> str: ...

    @overload
    async def read_file(
        self, file: str, text: Literal[False], *, user: str | None = None
    ) -> bytes: ...

    @override
    async def read_file(
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> Union[str, bytes]:
        if user == "":
            raise SandboxUserUnsupportedError("Docker file user must not be empty.")
        original_file = file
        if _is_directory_alias(file):
            raise _is_directory_error(original_file)

        # resolve relative file paths
        file = self.container_file(file)

        try:
            archive = await compose_read_archive(
                service=self._service,
                file=file,
                user=user,
                project=self._project,
                read_archive=functools.partial(
                    _read_archive,
                    limit=SandboxEnvironmentLimits.MAX_READ_FILE_SIZE
                    + _READ_FILE_ARCHIVE_OVERHEAD,
                    original_file=original_file,
                ),
            )
        except (SandboxUserUnsupportedError, SandboxUnavailableError):
            raise
        except RuntimeError as ex:
            # extract the message and normalise case
            message = str(ex).lower()

            # FileNotFoundError
            if (
                "could not find the file" in message
                or "no such file or directory" in message
            ):
                raise FileNotFoundError(
                    errno.ENOENT, "No such file or directory.", original_file
                ) from ex

            # PermissionError
            elif "permission denied" in message:
                raise PermissionError(
                    errno.EACCES, "Permission denied.", original_file
                ) from ex
            else:
                raise

        contents = _read_archived_file(archive, original_file)
        return contents.decode("utf-8") if text else contents

    @override
    async def connection(self, *, user: str | None = None) -> SandboxConnection:
        # find container for service
        services = await compose_ps(project=self._project)
        container = next(
            (
                service["Name"]
                for service in services
                if service["Service"] == self._service
            ),
            None,
        )

        # vscode doesn't support attaching to a container as a specific user,
        # so don't include the vscode command if a user is specified
        vscode_command = (
            [
                "remote-containers.attachToRunningContainer",
                container,
            ]
            if user is None
            else None
        )

        # return container connection
        if container:
            return SandboxConnection(
                type="docker",
                command=shlex.join(
                    [
                        "docker",
                        "exec",
                        "-it",
                        *(["--user", user] if user else []),
                        container,
                        "bash",
                        "-l",
                    ]
                ),
                vscode_command=vscode_command,
                ports=await get_ports_info(container),
                container=container,
            )
        # error (not currently running)
        else:
            raise ConnectionError(
                f"Service '{self._service} is not currently running.'"
            )

    def default_polling_interval(self) -> float:
        return 0.2

    def container_file(self, file: str) -> str:
        path = Path(file)
        if not path.is_absolute():
            path = Path(self._working_dir) / path
        return path.as_posix()


class _ExecOutcome(NamedTuple):
    """An exec's result, and the process and container it ran in when known."""

    result: ExecResult[str]
    pid: int | None = None
    """Host PID of the exec's first process (Engine API path only)."""
    exec_id: str | None = None
    container_id: str | None = None


async def _engine_api_socket() -> str | None:
    """Daemon socket to run exec through, or `None` to use `docker compose exec`."""
    if docker_exec_mode() == "cli":
        return None
    return await docker_endpoint()


async def _with_host_timeout(
    attempt: Callable[[], Awaitable[EngineExecResult | None]],
    cmd: list[str],
    *,
    timeout: int | None,
    timeout_retry: bool,
) -> EngineExecResult | None:
    """Run `attempt` with the retries `compose_command` makes after a timeout."""
    if timeout is None:
        return await attempt()
    MAX_RETRIES = 2
    retries = 0
    while True:
        attempt_timeout = max(
            timeout if retries == 0 else (min(timeout, 60) // retries), 1
        )
        try:
            with anyio.fail_after(attempt_timeout):
                return await attempt()
        except TimeoutError as ex:
            retries += 1
            if timeout_retry and retries <= MAX_RETRIES:
                logger.info(f"Retrying Docker exec after timeout: {shlex.join(cmd)}")
                continue
            raise TimeoutError(
                f"Docker exec of '{shlex.join(cmd)}' timed out after {timeout} seconds"
            ) from ex


def _container_not_running(error: EngineAPIError) -> bool:
    """Whether the daemon refused an exec because the container is gone or stopped."""
    return (error.status == 404 and "No such container" in error.message) or (
        error.status == 409 and "is not running" in error.message
    )


def _is_directory_alias(file: str) -> bool:
    return posixpath.basename(file.rstrip("/")) in (".", "..")


def _is_directory_error(file: str) -> IsADirectoryError:
    return IsADirectoryError(errno.EISDIR, "Is a directory.", file)


async def _read_archive(
    stream: ByteReceiveStream, limit: int, original_file: str
) -> bytes:
    """Read a file archive, stopping the copy once it exceeds `limit`."""
    archive = bytearray()
    async for chunk in stream:
        archive += chunk
        if len(archive) > limit:
            head = bytes(archive[:_READ_FILE_ARCHIVE_OVERHEAD])
            if _archive_starts_with_directory(head):
                raise _is_directory_error(original_file)
            raise _read_file_size_error()
    return bytes(archive)


def _read_archived_file(archive: bytes, original_file: str) -> bytes:
    """Return the contents of the single regular file in a container archive.

    The archive is built from container state the agent may control, so it is
    parsed in memory and never extracted. Anything other than exactly one
    regular file is rejected.
    """
    if _archive_is_empty(archive):
        raise _not_regular_file_error(original_file)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            member = tar.next()
            if member is not None and member.isdir():
                raise _is_directory_error(original_file)
            if member is None or not member.isreg() or tar.next() is not None:
                raise _not_regular_file_error(original_file)
            if member.size > SandboxEnvironmentLimits.MAX_READ_FILE_SIZE:
                raise _read_file_size_error()
            contents = tar.extractfile(member)
            if contents is None:
                raise _not_regular_file_error(original_file)
            return contents.read()
    except tarfile.TarError as ex:
        raise RuntimeError(
            f"Docker read_file received an invalid archive for '{original_file}'."
        ) from ex


def _archive_starts_with_directory(head: bytes) -> bool:
    """Whether the first entry of a truncated file archive is a directory."""
    if _archive_is_empty(head):
        return False
    try:
        with tarfile.open(fileobj=io.BytesIO(head), mode="r:") as tar:
            member = tar.next()
    except tarfile.TarError:
        return False
    return member is not None and member.isdir()


def _archive_is_empty(archive: bytes) -> bool:
    """Whether a tar archive has no entries (its first block is all zeros).

    Tar emits an empty archive for a socket. Checked before parsing because
    `tarfile` on Python 3.10 raises `ValueError` when asked for the next entry
    of an empty archive.
    """
    return not any(archive[: tarfile.BLOCKSIZE])


def _not_regular_file_error(file: str) -> OSError:
    return OSError(
        errno.EINVAL, "Docker read_file did not produce a regular file.", file
    )


def _read_file_size_error() -> OutputLimitExceededError:
    return OutputLimitExceededError(
        limit_str=SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR,
        # The potentially large, and potentially binary content is not included.
        truncated_output=None,
    )


async def container_working_dir(
    service: str, project: ComposeProject, default: str = "/"
) -> str:
    result = await compose_exec(
        [service, *pinned_shell_command("pwd")], timeout=60, project=project
    )
    if result.success:
        return result.stdout.strip()
    else:
        logger.warning(
            f"Failed to get working directory for docker container '{service}': "
            + f"{result.stderr}"
        )
        return default


async def get_ports_info(container: str) -> list[PortMapping] | None:
    try:
        result = await subprocess(
            [
                "docker",
                "inspect",
                container,
                "--format",
                "{{json .NetworkSettings.Ports}}",
            ],
            timeout=60,
        )

        if not result.success:
            raise RuntimeError(result.stderr)

        return parse_docker_inspect_ports(result.stdout)

    # It's currently a policy decision to let docker timeouts to be silent.
    except TimeoutError:
        return None


def parse_docker_inspect_ports(json_str: str) -> list[PortMapping] | None:
    """
    Parses the JSON output from `docker inspect {container_name} --format='{{json .NetworkSettings.Ports}}'` to extract port mappings.

    Args:
        json_str (str): A JSON string representing the `NetworkSettings.Ports` output of `docker inspect`. e.g.
          ```
          {
              "5900/tcp": [{"HostIp": "0.0.0.0", "HostPort": "54023"}],
              "8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "54024"}]
          }
          ```

    Returns:
        list[PortMapping] | None: A list of PortMapping objects if any port mappings are found,
                                   otherwise None.
    """
    data = json.loads(json_str)
    port_mappings = []
    for port_protocol, mappings in data.items():
        if mappings is None:
            continue
        container_port, protocol = port_protocol.split("/")
        host_mappings = [
            HostMapping(host_ip=mapping["HostIp"], host_port=int(mapping["HostPort"]))
            for mapping in mappings
        ]
        port_mapping = PortMapping(
            container_port=int(container_port),
            protocol=protocol,
            mappings=host_mappings,
        )
        port_mappings.append(port_mapping)
    return port_mappings if port_mappings else None


class ConfigEnvironment(NamedTuple):
    config_file: str
    config_text: str
    env: dict[str, str]


def resolve_config_environment(
    config: SandboxEnvironmentConfigType | None,
    metadata: dict[str, str],
) -> ConfigEnvironment | None:
    # create environment variables for sample metadata
    if isinstance(config, str) and Path(config).exists():
        # read the config file
        config_file = config
        with open(config, "r") as f:
            config_text = f.read()

        # only add metadata files if the key is in the file
        env: dict[str, str] = {}
        for key, value in metadata.items():
            key = f"SAMPLE_METADATA_{key.replace(' ', '_').upper()}"
            if key in config_text:
                env[key] = str(value)

        # return resolved
        return ConfigEnvironment(config_file, config_text, env)
    elif isinstance(config, ComposeConfig):
        # ComposeConfig objects don't support metadata interpolation
        # (they are already fully resolved)
        return None
    else:
        return None
