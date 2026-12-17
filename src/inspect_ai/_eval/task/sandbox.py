import base64
import contextlib
import os
from contextvars import Context, ContextVar, copy_context
from logging import getLogger
from random import random
from typing import Any, AsyncGenerator, Callable, NamedTuple, cast

import anyio
import httpx
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from inspect_ai._eval.task.task import Task
from inspect_ai._eval.task.util import task_run_dir, task_sandbox_dir
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.file import FileSystem, file, filesystem
from inspect_ai._util.httpx import (
    httpx_raise_for_status,
    httpx_should_retry,
    log_httpx_retry_attempt,
)
from inspect_ai._util.logger import warn_once
from inspect_ai._util.redact import redact_url
from inspect_ai._util.registry import registry_unqualified_name
from inspect_ai._util.url import (
    data_uri_to_base64,
    is_data_uri,
    is_http_url,
)
from inspect_ai.dataset import Sample
from inspect_ai.util._concurrency import (
    concurrency,
    get_or_create_semaphore,
    register_sandbox_limiter,
)
from inspect_ai.util._sandbox.compose import (
    is_docker_compatible_config,
    is_docker_compatible_sandbox_type,
)
from inspect_ai.util._sandbox.context import (
    cleanup_sandbox_environments_sample,
    init_sandbox_environments_sample,
)
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.environment import (
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxEnvironmentSpec,
    TaskInitEnvironment,
)
from inspect_ai.util._sandbox.paths import resolve_config_paths
from inspect_ai.util._sandbox.registry import registry_find_sandboxenv

logger = getLogger(__name__)


async def ensure_sandbox_limiter(
    sandboxenv_type: type[SandboxEnvironment],
    sandbox_type: str,
    max_sandboxes: int | None,
) -> int | None:
    """Resolve a sandbox type's concurrency limit and pre-register its limiter.

    The effective limit is ``max_sandboxes`` (the eval config value) or the
    provider's ``default_concurrency()``; when one is in effect, the
    process-global ``sandboxes/<type>`` semaphore is created (or fetched — the
    registry coalesces on key) and tracked for the control channel. Called
    *eagerly* by the run-level sandbox startup — before ``task_init``'s image
    pulls — so a ``ctl config --max-sandboxes`` issued during startup lands
    instead of being dropped, and idempotently by the per-sample acquire path
    (covering per-sample sandbox overrides the startup pass can't see).
    Returns the resolved limit, or ``None`` when no limit is in effect.
    """
    if max_sandboxes is None:
        default_concurrency_fn = cast(
            Callable[[], int | None], getattr(sandboxenv_type, "default_concurrency")
        )
        max_sandboxes = default_concurrency_fn()
    if max_sandboxes is not None:
        semaphore = await get_or_create_semaphore(
            sandbox_type,
            max_sandboxes,
            f"sandboxes/{sandbox_type}",
            True,
            resizable=True,
        )
        register_sandbox_limiter(sandbox_type, semaphore)
    return max_sandboxes


@contextlib.asynccontextmanager
async def sandboxenv_context(
    task_name: str,
    sandbox: SandboxEnvironmentSpec | None,
    max_sandboxes: int | None,
    cleanup: bool,
    sample: Sample,
    task_dir: str,
    apply_setup_bindings: Callable[[SandboxEnvironmentSpec], None] | None = None,
) -> AsyncGenerator[None, None]:
    # resolve sandbox
    sandbox = await resolve_sandbox(sandbox, sample, task_name, task_dir=task_dir)
    if not sandbox:
        raise ValueError("sandboxenv_context called with no sandbox specified")

    # the provider state its configuration's task_init bound
    if apply_setup_bindings is not None:
        apply_setup_bindings(sandbox)

    # get sandboxenv_type
    sandboxenv_type = registry_find_sandboxenv(sandbox.type)

    # per-sample sandbox overrides aren't visible to the run-level startup
    # pass, so they get their limiter registered here on first use
    max_sandboxes = await ensure_sandbox_limiter(
        sandboxenv_type, sandbox.type, max_sandboxes
    )

    # if we are enforcing max_sandboxes, then when samples are scheduled they may
    # not get interleaved properly across tasks (because the first task will come
    # in and grab all of the sandboxes). Therefore, in this case we wait a random
    # delay so that all tasks/samples have an equal shot at getting scheduled.
    if max_sandboxes is not None:
        await anyio.sleep(random())

    # enforce concurrency if required. `resizable=True` backs it with a
    # ResizableLimiter so the control channel's modify-limits directive can
    # retune max_sandboxes mid-eval (see design/ctl/control-channel.md phase 3).
    sandboxes_cm = (
        concurrency(
            sandbox.type,
            max_sandboxes,
            f"sandboxes/{sandbox.type}",
            resizable=True,
        )
        if max_sandboxes is not None
        else contextlib.nullcontext()
    )

    async with sandboxes_cm:
        # read files from sample
        files: dict[str, bytes] = {}
        if sample.files:
            resolved_files = resolve_sample_files(sample.files)
            for path, contents in resolved_files.items():
                files[path] = await read_sandboxenv_file(contents)

        # read setup script from sample (add bash shebang if necessary)
        setup: bytes | None = None
        if sample.setup:
            setup = await read_sandboxenv_file(sample.setup)
            setup_str = setup.decode(encoding="utf-8")
            if not setup_str.strip().startswith("#!"):
                setup_str = f"#!/usr/bin/env bash\n\n{setup_str}"
                setup = setup_str.encode(encoding="utf-8")

        interrupted = False
        environments: dict[str, SandboxEnvironment] | None = None
        try:
            # initialize sandbox environment
            metadata = dict(sample.metadata) if sample.metadata else {}
            metadata["__sample_id__"] = sample.id

            environments = await init_sandbox_environments_sample(
                sandboxenv_type=sandboxenv_type,
                task_name=registry_unqualified_name(task_name),
                config=sandbox.config,
                files=files,
                setup=setup,
                metadata=metadata,
            )

            # run sample
            yield

        except anyio.get_cancelled_exc_class() as ex:
            interrupted = True
            raise ex

        finally:
            # cleanup sandbox environment
            if environments and cleanup:
                with anyio.CancelScope(shield=interrupted):
                    await cleanup_sandbox_environments_sample(
                        type=sandbox.type,
                        task_name=task_name,
                        config=sandbox.config,
                        environments=environments,
                        interrupted=interrupted,
                    )


def resolve_sample_files(files: dict[str, str]) -> dict[str, str]:
    # if the source path is a directory then add its files recursively
    resolved_files: dict[str, str] = dict()
    for key, contents in files.items():
        fs = filesystem_for_file(contents)
        if (
            fs is not None
            and fs.exists(contents)
            and fs.info(contents).type == "directory"
        ):
            root_uri = fs.path_as_uri(contents)
            for file in fs.ls(contents, recursive=True):
                if file.type == "file":
                    file_uri = fs.path_as_uri(file.name)
                    file_relative = file_uri.removeprefix(root_uri)[1:]
                    resolved_files[os.path.join(key, file_relative)] = file.name
        else:
            resolved_files[key] = contents

    return resolved_files


async def read_sandboxenv_file(contents: str) -> bytes:
    if is_data_uri(contents):
        contents_base64 = data_uri_to_base64(contents)
        file_bytes = base64.b64decode(contents_base64)
    elif is_http_url(contents):
        file_bytes = await _retrying_httpx_get(contents)
    else:
        # try to read as a file (if it doesn't exist or has a path not cool w/
        # the filesystem then we fall back to contents). an empty string is
        # always contents (fsspec resolves "" to the cwd)
        try:
            fs = filesystem(contents)
            if contents != "" and fs.exists(contents):
                with file(contents, "rb") as f:
                    file_bytes = f.read()
            else:
                file_bytes = contents.encode("utf-8")
        except Exception:
            file_bytes = contents.encode("utf-8")

    return file_bytes


def filesystem_for_file(contents: str) -> FileSystem | None:
    # an empty string is literal file contents, never a path (fsspec
    # resolves "" to the cwd, so treating it as a path would copy the
    # entire working directory into the sandbox)
    if contents == "":
        return None
    elif is_data_uri(contents):
        return None
    elif is_http_url(contents):
        return None
    else:
        try:
            return filesystem(contents)
        except Exception:
            return None


class TaskSandboxEnvironment(NamedTuple):
    sandbox: SandboxEnvironmentSpec
    run_dir: str
    env: tuple[tuple[str, str], ...]


class SandboxSetupBindings:
    """The `ContextVar` values each sandbox configuration's `task_init` bound.

    Providers keep state in `ContextVar`s that `task_init` binds and
    `sample_init` and `task_cleanup` read. Each `task_init` runs in its own
    task, so its bindings reach nothing by themselves; they are recorded here
    against the run's root context (the context every task and sample of the
    run starts from) and applied to the samples of the same configuration.
    """

    def __init__(self, root: Context) -> None:
        self._root = root
        self._bindings: dict[
            tuple[SandboxEnvironmentSpec, str], dict[ContextVar[Any], Any]
        ] = {}

    def record(self, sandboxenv: TaskSandboxEnvironment, context: Context) -> None:
        """Record what `context` binds differently from the root context.

        `context` is the one `task_init` returned in, so this is the
        configuration's whole provider state, including what earlier setups
        bound and this one inherited. Setups of one spec and task directory
        that differ only in their `task_init_environment` share an entry.
        """
        self._bindings[(sandboxenv.sandbox, sandboxenv.run_dir)] = {
            var: value
            for var, value in context.items()
            if var not in self._root or self._root[var] is not value
        }

    def apply(self, sandbox: SandboxEnvironmentSpec, task_dir: str) -> None:
        """Bind the configuration's recorded values in the current context.

        A variable is bound only while its current value is still its value in
        the root context (the same object, or unset in both), so a value the
        sample bound itself is kept.
        """
        bindings = self._bindings.get((sandbox, task_dir))
        if not bindings:
            return
        current = copy_context()
        for var, value in bindings.items():
            if var in self._root:
                unchanged = var in current and current[var] is self._root[var]
            else:
                unchanged = var not in current
            if unchanged:
                var.set(value)


async def resolve_sandbox_for_task_and_sample(
    sandbox: SandboxEnvironmentSpec | None,
    task: Task,
    sample: Sample,
    launch_dir: str | None = None,
) -> TaskSandboxEnvironment | None:
    # `sandbox` is the task's already-resolved sandbox (i.e. `ResolvedTask.sandbox`),
    # which has had any eval-level override (`--sandbox <provider>`) and implicit
    # config-file resolution applied by resolve_task_sandbox(). We layer the
    # per-sample sandbox on top exactly as the execution path does
    # (sandboxenv_context() -> resolve_sandbox()), so that the set of sandboxes we
    # initialize here matches what each sample actually uses at runtime -- including
    # docker-compatible per-sample configs (e.g. a per-sample ComposeConfig).
    #
    # Relative configs resolve against the task's sandbox dir (the module
    # directory for an installed package task), but setup is shared per run
    # dir: installed package tasks all run in the launch directory, so the
    # same resolved config gets one task_init()/task_cleanup() across them.
    sandbox = await resolve_sandbox(
        sandbox, sample, task.name, task_dir=task_sandbox_dir(task, launch_dir)
    )
    run_dir = task_run_dir(task, launch_dir)
    if sandbox is not None:
        # see if there are environment variables required for init of this sample
        sandboxenv_type = registry_find_sandboxenv(sandbox.type)
        task_init_environment = cast(
            TaskInitEnvironment, getattr(sandboxenv_type, "task_init_environment")
        )
        env = await task_init_environment(sandbox.config, sample.metadata or {})
        if env and not issubclass(sandboxenv_type, DockerSandboxEnvironment):
            raise PrerequisiteError(
                f"sandbox provider '{sandbox.type}' returned environment variables "
                "from task_init_environment(); Inspect no longer sets them in the "
                "process environment and passes them only to Docker's task_init. "
                "Put what task_init needs in the sandbox config, and pass "
                "environment variables to the subprocesses it starts with "
                "subprocess(env=...); return {} from task_init_environment"
            )

        return TaskSandboxEnvironment(
            sandbox=sandbox, run_dir=run_dir, env=tuple(sorted(env.items()))
        )
    else:
        return None


async def resolve_sandbox(
    sandbox: SandboxEnvironmentSpec | None,
    sample: Sample,
    task_name: str | None = None,
    *,
    task_dir: str,
) -> SandboxEnvironmentSpec | None:
    """Resolve a sample's sandbox from the task's sandbox and its own.

    The resolved config's relative paths are made absolute against
    `task_dir` (see `resolve_config_paths()`), so a sample's own relative
    config resolves the same way for setup and at sample start.
    """
    # resolved sandbox
    resolved_sandbox: SandboxEnvironmentSpec | None = None

    # resolve sandbox (task type overrides sample type, but sample config
    # file overrides task config file if they have the same type or if
    # the sample has a docker compatible config)
    task_sandbox = sandbox
    if task_sandbox is not None:
        if (
            sample.sandbox
            and sample.sandbox.config is not None
            and (
                # share the same type
                (sample.sandbox.type == task_sandbox.type)
                # have a docker compatible config => docker compatible sandbox type
                or (
                    is_docker_compatible_config(sample.sandbox.config)
                    and is_docker_compatible_sandbox_type(task_sandbox.type)
                )
            )
        ):
            sandbox_config: SandboxEnvironmentConfigType | None = sample.sandbox.config
        else:
            sandbox_config = task_sandbox.config
            # a sample config only reaches this branch when it is declared for
            # another sandbox type and is not carried over. The message leaves
            # out the file name, as warn_once dedupes on the message text.
            if sample.sandbox is not None and sample.sandbox.config is not None:
                subject = f"A sample in task '{task_name}'" if task_name else "A sample"
                if is_docker_compatible_sandbox_type(task_sandbox.type):
                    warn_once(
                        logger,
                        f"{subject} declares sandbox '{sample.sandbox.type}' with a "
                        f"configuration that the '{task_sandbox.type}' sandbox will "
                        "not use. A configuration declared for a different sandbox "
                        "type is carried over only when it is a Dockerfile, a "
                        "compose file with a recognized name (such as "
                        "'compose.yaml' or '*-compose.yaml'), or a ComposeConfig. "
                        "Rename a compose file to a recognized name, or declare a "
                        f"native '{task_sandbox.type}' configuration with sandbox "
                        f"type '{task_sandbox.type}'.",
                    )
                elif is_docker_compatible_config(sample.sandbox.config):
                    warn_once(
                        logger,
                        f"{subject} declares sandbox '{sample.sandbox.type}' with a "
                        "Dockerfile/compose.yaml configuration, but the effective "
                        f"sandbox type is '{task_sandbox.type}', which does not "
                        "support that configuration. The sample's compose services, "
                        "packages, and tools will not be available in the "
                        f"'{task_sandbox.type}' sandbox.",
                    )
                else:
                    warn_once(
                        logger,
                        f"{subject} declares sandbox '{sample.sandbox.type}' with a "
                        f"configuration that the '{task_sandbox.type}' sandbox does "
                        "not support, so it will not be used.",
                    )
        resolved_sandbox = SandboxEnvironmentSpec(task_sandbox.type, sandbox_config)
    elif sample.sandbox is not None:
        resolved_sandbox = sample.sandbox

    if resolved_sandbox is not None:
        resolved_sandbox = SandboxEnvironmentSpec(
            resolved_sandbox.type,
            resolve_config_paths(resolved_sandbox.config, task_dir),
        )

    return resolved_sandbox


async def _retrying_httpx_get(
    url: str,
    client: httpx.AsyncClient | None = None,
    timeout: int = 30,  # per-attempt timeout
    max_retries: int = 10,
    total_timeout: int = 120,  #  timeout for the whole retry loop. not for an individual attempt
) -> bytes:
    client = client or httpx.AsyncClient()
    async with client:

        @retry(
            wait=wait_exponential_jitter(),
            stop=(stop_after_attempt(max_retries) | stop_after_delay(total_timeout)),
            retry=retry_if_exception(httpx_should_retry),
            before_sleep=log_httpx_retry_attempt(redact_url(url)),
        )
        async def do_get() -> bytes:
            response = await client.get(
                url=url,
                follow_redirects=True,
                timeout=(timeout, timeout, timeout, timeout),
            )
            httpx_raise_for_status(response)
            return response.content

        return await do_get()
