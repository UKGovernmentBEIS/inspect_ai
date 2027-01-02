from __future__ import annotations

import abc
import inspect
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import (
    Annotated,
    Any,
    Awaitable,
    Callable,
    Literal,
    NamedTuple,
    Type,
    TypeVar,
    Union,
    cast,
    overload,
)

import anyio
from pydantic import BaseModel, Field, model_validator

from inspect_ai._util.logger import warn_once

from .._subprocess import ExecResult
from .exec_remote import (
    ExecRemoteAwaitableOptions,
    ExecRemoteProcess,
    ExecRemoteStreamingOptions,
    exec_remote_awaitable,
    exec_remote_streaming,
)

logger = logging.getLogger(__name__)


class SandboxUserUnsupportedError(RuntimeError):
    """The sandbox configuration does not support the requested user.

    Raise this **only** when the sandbox configuration makes execution as that
    user impossible. Potentially transient failures, such as timeouts or
    connection errors, and failures of the command itself must **not** raise
    this exception.
    """


class SandboxUnavailableError(RuntimeError):
    """Raised when a provider cannot initiate a sandbox exec request.

    This indicates that the sandbox is not running or provider-required
    execution machinery is unavailable. It is distinct from failure to find
    a caller-specified executable, which is reported through `ExecResult`.
    Callers that surface `ExecResult` output to a model must not present the
    provider's own failure as the command's output.

    Tool calls turn this into a tool error of type `sandbox_unavailable`,
    leaving the sample running. Other callers (scorers, solvers, setup code)
    receive it as an ordinary exception.
    """


SandboxTimeoutReason = Literal["command", "no_response", "unknown"]
"""A provider's classification of a sandbox timeout.

`"command"`: The provider classifies the timeout as expiration of the
command's execution deadline. This is the provider's assessment and may
rely on implementation-specific heuristics.

`"no_response"`: The command's execution deadline is enforced separately,
and the provider's own, later wait for a response to the request expired.
This does not establish whether the command started, completed, or remains
running, and partial output may still have been received.

`"unknown"`: The provider supports this field and declares that it cannot
classify the timeout as either of the above. Providers should report this
rather than guess, for example when a single timer covers both the
command's running time and communication with the sandbox.
"""


class SandboxTimeoutError(TimeoutError):
    """Raised when a sandbox operation times out.

    Providers may raise this directly, supplying `reason` where they can
    classify the timeout. A plain `TimeoutError` raised by a provider is
    wrapped in this class, with `reason` left as `None`, when the sandbox is
    used through `sandbox()`.
    """

    def __init__(
        self,
        message: str,
        truncated_output: str | None = None,
        *,
        reason: SandboxTimeoutReason | None = None,
    ) -> None:
        super().__init__(message)
        self.truncated_output = truncated_output
        """Partial command output captured before the timeout, if available."""
        self.reason = reason
        """The provider's classification of the timeout.

        `None` means unset: no classification was supplied, because the
        provider does not know about this field or raised a plain
        `TimeoutError`. This is distinct from `"unknown"`, where the provider
        supports the field and declares that it cannot classify the timeout.
        """


ST = TypeVar("ST", bound="SandboxEnvironment")

_sandbox_prebuilt: ContextVar[bool] = ContextVar("sandbox_prebuilt", default=False)


def sandbox_prebuilt() -> bool:
    """Whether sandbox images should be treated as prebuilt.

    When `True`, the built-in Docker provider verifies that images exist
    instead of building them, raising `PrerequisiteError` for images that
    don't. Currently internal to the Docker provider (not exported from
    `inspect_ai.util`).
    """
    return _sandbox_prebuilt.get()


def set_sandbox_prebuilt(prebuilt: bool) -> None:
    _sandbox_prebuilt.set(prebuilt)


TaskInit = Callable[[str, Union["SandboxEnvironmentConfigType", None]], Awaitable[None]]
TaskInitEnvironment = Callable[
    [Union["SandboxEnvironmentConfigType", None], dict[str, str]],
    Awaitable[dict[str, str]],
]
TaskCleanup = Callable[
    [str, Union["SandboxEnvironmentConfigType", None], bool], Awaitable[None]
]

SampleInit = Callable[
    [str, Union["SandboxEnvironmentConfigType", None], dict[str, str]],
    Awaitable[dict[str, "SandboxEnvironment"]],
]
SampleCleanup = Callable[
    [
        str,
        Union["SandboxEnvironmentConfigType", None],
        dict[str, "SandboxEnvironment"],
        bool,
    ],
    Awaitable[None],
]
ConfigDeserialize = Callable[[dict[str, Any]], BaseModel]


class HostMapping(BaseModel):
    host_ip: str
    host_port: int


class PortMapping(BaseModel):
    container_port: int
    protocol: Literal["tcp", "udp"]
    mappings: list[HostMapping]


class SandboxConnection(BaseModel):
    """Information required to connect to sandbox."""

    type: str
    """Sandbox type name (e.g. 'docker', 'local', etc.)"""

    command: str
    """Shell command to connect to sandbox."""

    vscode_command: list[Any] | None = Field(default=None)
    """Optional vscode command (+args) to connect to sandbox."""

    ports: list[PortMapping] | None = Field(default=None)
    """Optional list of port mappings into container"""

    container: str | None = Field(default=None)
    """Optional container name (does not apply to all sandboxes)."""


class SandboxDefaultUser(NamedTuple):
    """The sandbox's default user: who `exec()` runs as when no `user` is given."""

    uid: int
    gid: int
    groups: list[int]
    home: str | None
    """HOME as exec() sees it; None when unset (the passwd home applies)."""


RootAccessState = Literal["usable", "unusable", "ambiguous", "failed"]


@dataclass(frozen=True)
class RootAccess:
    """Whether the injected sandbox tools may run as root in a sandbox.

    Decided once per sandbox at sample init, or on first use outside that
    lifecycle, from a probe of the identity and capabilities a ``user="root"``
    exec actually gets:

    - ``usable``: uid 0 with CAP_SETUID and CAP_SETGID and ``setgroups`` allowed.
    - ``unusable``: the provider raised ``SandboxUserUnsupportedError``, or the
      probe reported insufficient privileges (``cap_drop: [ALL]``, a provider
      that runs ``user="root"`` as another uid).
    - ``ambiguous``: no verdict. The provider raised an unexpected exception, or
      the output lacked valid probe fields. Some providers report "cannot exec as
      root" only this way, so the tools still fall back to the sandbox's default
      user (see ``SandboxDefaultUser``), but warn.
    - ``failed``: the probe could not run (``SandboxUnavailableError``) or timed
      out. That says nothing about root, so the tools surface the error instead.
    """

    state: RootAccessState
    reason: str
    """Why the probe reached ``state``, for traces and error messages."""
    error: Exception | None = None
    """The exception of a ``failed`` probe, which the tools raise as their cause.

    Other outcomes keep only ``reason``."""


class SandboxEnvironment(abc.ABC):
    """Environment for executing arbitrary code from tools.

    Sandbox environments provide both an execution environment as well as a per-sample
    filesystem context to copy samples files into and resolve relative paths to.
    """

    # Whether the injected sandbox tools may run as root here; recorded once at
    # sample init (or on first use outside an eval) by `resolve_root_access` in
    # `inspect_ai.tool._sandbox_tools_utils.sandbox`. A class-level default rather
    # than an `__init__` assignment because several providers do not call
    # `SandboxEnvironment.__init__`.
    _root_access: RootAccess | None = None

    def __init__(self) -> None:
        self._inject_lock = anyio.Lock()
        self._tools_injected: bool = False
        self._tools_user: str | None = None
        # True once the sandbox-tools user has been recorded for this object (root
        # or, for a rootless sandbox, the default user), so the detector checks as
        # that user without re-deriving it on every tool call. `_tools_user is
        # None` alone cannot say this because None also means "default user".
        self._tools_user_resolved: bool = False
        self._tools_default_user: SandboxDefaultUser | None = None

    @abc.abstractmethod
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
        """Execute a command within a sandbox environment.

        The current working directory for execution will be the per-sample
        filesystem context.

        By default, each output stream (stdout and stderr) is limited to 10 MiB. You can override this by setting the `INSPECT_SANDBOX_MAX_EXEC_OUTPUT_SIZE` environment variable (specified in bytes).

        Behaviour above this limit depends on the sandbox provider. A provider may
        raise `OutputLimitExceededError`, or return only the trailing portion of
        the output with the beginning discarded. Callers should therefore not
        assume that returned output is complete or rely on an exception to detect
        overflow. This is particularly important when parsing structured output
        such as JSON. For large output, write to a file and use `read_file()`,
        which always raises `OutputLimitExceededError` when the limit is exceeded.

        Cancelling the call does not guarantee that the command is stopped: this
        depends on the sandbox provider. If command termination is essential,
        consider using `exec_remote()`.

        Provider requirement: `cmd[0]` is resolved through the sandbox's own
        `PATH` (with `env` applied first, when the provider can), which is what
        the agent's commands expect. Any command the provider itself inserts
        ahead of `cmd` (a `timeout`, `runuser`, `su`, or `env` wrapper) runs
        with `user`'s authority before `cmd` does, so it must be launched by
        absolute path or resolved through a fixed system `PATH`, never through
        the image's: an image whose `PATH` puts a directory the default user can
        write to ahead of the system directories would otherwise let that user
        supply the wrapper root runs. The same applies to how `env` is applied:
        a provider must set variables through its exec API (as `docker exec
        --env` does), not by prefixing a bare `env K=V` resolved through the
        image's `PATH`. Inspect's own privileged commands go through
        `inspect_ai.util._sandbox._privileged`, which launches the shell by
        absolute path, pins `PATH` inside it, and passes the pinned `PATH` in
        `env` for providers that honour it when resolving their wrapper.

        Args:
          cmd: Command or command and arguments to execute.
          input: Standard input (optional).
          cwd: Current working dir (optional). If relative, will be relative to the per-sample filesystem context.
          env: Environment variables for execution.
          user: Optional username or UID to run the command as.
          timeout: Optional execution timeout (seconds).
          timeout_retry: Allow provider-specific retries for sandbox operation
            timeouts. Docker does not retry a known command timeout; host
            operations may be retried up to twice, with timeouts of at most
            60 seconds for the first retry and 30 for the second.
          concurrency: For sandboxes that run locally, request that the `concurrency()`
            function be used to throttle concurrent subprocesses.

        Returns:
          Execution result (status code, stderr/stdout, etc.)

        Raises:
          SandboxUserUnsupportedError: If the sandbox configuration does not
            support execution as the requested user.
          SandboxUnavailableError: If the provider cannot initiate the exec
            request because the sandbox is not running or provider-injected
            execution machinery is unavailable. A missing caller-specified
            executable is returned as an ordinary failed `ExecResult`.
          SandboxTimeoutError: If the command or the sandbox operation times
            out. `reason` carries the provider's classification where it
            has one: `"command"` for the command's own deadline,
            `"no_response"` when the provider's later wait for a response
            expired, `"unknown"` when it cannot tell, and `None` when the
            provider does not classify timeouts. A plain `TimeoutError`
            raised by a provider is wrapped as `SandboxTimeoutError` with
            `reason=None` when called through `sandbox()`.
          UnicodeDecodeError: May be raised if the sandbox provider
            cannot decode the command output to UTF-8 and does not
            support using the UTF-8 replacement character for
            characters which cannot be decoded.
          PermissionError: If the user does not have
            permission to execute the command.
          OutputLimitExceededError: May be raised if an output stream
            exceeds the limit.
        """
        ...

    @abc.abstractmethod
    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        """Write a file into the sandbox environment.

        If the parent directories of the file path do not exist they
        should be automatically created.

        Args:
          file: Path to file (relative file paths will resolve to the
            per-sample working directory).
          contents: Text or binary file contents.
          user: User whose permissions to enforce. Defaults to the sandbox's
            default execution user. Providers must enforce an explicit user
            or raise SandboxUserUnsupportedError.

        Raises:
          TimeoutError: If the operation times out.
          PermissionError: If the current user does not have permission to
            write to the specified path.
          IsADirectoryError: If the file exists already and
            is a directory.
          SandboxUserUnsupportedError: If the requested user is not supported.
        """
        ...

    @overload
    async def read_file(
        self, file: str, text: Literal[True] = True, *, user: str | None = None
    ) -> str: ...

    @overload
    async def read_file(
        self, file: str, text: Literal[False], *, user: str | None = None
    ) -> bytes: ...

    @abc.abstractmethod
    async def read_file(
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> Union[str | bytes]:
        """Read a file from the sandbox environment.

        By default, file size is limited to 100 MiB. You may change this by setting the `INSPECT_SANDBOX_MAX_READ_FILE_SIZE` environment variable (specified in bytes). If exceeded, an `OutputLimitExceededError` will be raised.

        When reading text files, implementations should preserve newline constructs
        (e.g. crlf should be preserved not converted to lf). This is equivalent
        to specifying `newline=""` in a call to the Python `open()` function.

        Args:
          file: Path to file (relative file paths will resolve to the
            per-sample working directory).
          text: Read as a utf-8 encoded text file.
          user: User whose permissions to enforce. Defaults to the sandbox's
            default execution user. Providers must enforce an explicit user
            or raise SandboxUserUnsupportedError.

        Returns:
          Contents of file (as str or bytes for binary files)

        Raises:
          TimeoutError: If the operation times out.
          FileNotFoundError: If the file does not exist.
          SandboxUnavailableError: If provider-required file-reading tools
            cannot be executed.
          UnicodeDecodeError: If an encoding error occurs
            while reading the file.
            (only applicable when `text = True`)
          PermissionError: If the user does not have
            permission to read from the specified path.
          IsADirectoryError: If the file is a directory.
          OutputLimitExceededError: If the file size
            exceeds the limit.
          SandboxUserUnsupportedError: If the requested user is not supported.
        """
        ...

    def _supports_file_user(
        self, operation: Literal["read_file", "write_file"]
    ) -> bool:
        """Whether the provider declares a keyword-capable ``user`` parameter.

        ``**kwargs`` alone is not a declaration of permission enforcement:
        older providers may accept and ignore unknown keywords.
        """
        parameter = inspect.signature(getattr(self, operation)).parameters.get("user")
        return parameter is not None and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )

    async def connection(self, *, user: str | None = None) -> SandboxConnection:
        """Information required to connect to sandbox environment.

        Args:
          user: User to login as.

        Returns:
           SandboxConnection: connection information.

        Raises:
           NotImplementedError: For sandboxes that don't provide connections
           ConnectionError: If sandbox is not currently running.
        """
        raise NotImplementedError("connection not implemented")

    @overload
    async def exec_remote(
        self,
        cmd: list[str],
        options: ExecRemoteStreamingOptions | None = None,
        *,
        stream: Literal[True] = True,
    ) -> ExecRemoteProcess: ...

    @overload
    async def exec_remote(
        self,
        cmd: list[str],
        options: ExecRemoteAwaitableOptions | None = None,
        *,
        stream: Literal[False],
    ) -> ExecResult[str]: ...

    async def exec_remote(
        self,
        cmd: list[str],
        options: ExecRemoteStreamingOptions | ExecRemoteAwaitableOptions | None = None,
        *,
        stream: bool = True,
    ) -> ExecRemoteProcess | ExecResult[str]:
        """Start a command and return a process handle or result.

        In streaming mode (stream=True), the function returns only after the
        process has been successfully launched in the sandbox. The returned
        ExecRemoteProcess handle can then be iterated for output events or
        killed later.

        Both modes support automatic cleanup on cancellation: if the calling
        task is cancelled (e.g., via task group cancellation), the subprocess
        is automatically killed before the cancellation exception propagates.

        Usage patterns:

        1. Streaming (stream=True, default): iterate over events
           ```python
           proc = await sandbox.exec_remote(["pytest", "-v"])
           async for event in proc:
               match event:
                   case ExecStdout(data=data): print(data, end="")
                   case ExecStderr(data=data): print(data, end="", file=sys.stderr)
                   case ExecCompleted(exit_code=code): print(f"Done: {code}")
           ```

        2. Fire-and-forget with explicit kill:
           ```python
           proxy = await sandbox.exec_remote(["./model-proxy"])
           # ... do other work ...
           await proxy.kill()  # terminate when done
           ```

        3. Simple await (stream=False): get result without streaming
           ```python
           result = await sandbox.exec_remote(["pytest", "-v"], stream=False)
           if result.success:
               print(result.stdout)
           ```

        4. Long-running process with automatic cleanup via task cancellation:
           ```python
           async with anyio.create_task_group() as tg:
               tg.start_soon(run_server)  # uses exec_remote(..., stream=False)
               yield  # do work while server runs
               tg.cancel_scope.cancel()  # server killed automatically
           ```

        Args:
            cmd: Command and arguments to execute.
            options: Execution options (see ExecRemoteOptions).
            stream: If True (default), returns ExecRemoteProcess for streaming.
                If False, returns ExecResult[str] directly.

        Returns:
            If stream=True: ExecRemoteProcess handle with events iterator and kill() method.
                The process is guaranteed to have been started in the sandbox when this returns.
            If stream=False: ExecResult[str] with success, returncode, stdout, and stderr.

        Raises:
            TimeoutError: If `timeout` is specified in ExecRemoteAwaitableOptions and the command exceeds it (only applicable when `stream=False`).
        """
        from inspect_ai.tool._sandbox_tools_utils.sandbox import (
            sandbox_with_injected_tools,
        )

        # inject tools (use flag for fast path)
        if not self._tools_injected:
            await sandbox_with_injected_tools(sandbox=self)
            self._tools_injected = True

        return await (exec_remote_streaming if stream else exec_remote_awaitable)(
            self, cmd, self.default_polling_interval(), options
        )

    def as_type(self, sandbox_cls: Type[ST]) -> ST:
        """Verify and return a reference to a subclass of SandboxEnvironment.

        Args:
           sandbox_cls: Class of sandbox (subclass of SandboxEnvironment)

        Returns:
           Reference to the sandbox using the requested type.

        Raises:
           TypeError: If the sandbox is not of the requested type.
        """
        if isinstance(self, sandbox_cls):
            return self
        else:
            raise TypeError(
                f"Expected instance of {sandbox_cls.__name__}, got {type(self).__name__}"
            )

    def default_polling_interval(self) -> float:
        """Polling interval for sandbox service requests."""
        return 2

    @classmethod
    def default_concurrency(cls) -> int | None:
        """Default max_sandboxes for this provider (`None` means no maximum)"""
        return None

    @classmethod
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        """Called at task startup initialize resources.

        Called once for each sandbox configuration in a run, when the first
        task that needs it starts, while other tasks may be running. Runs in
        the directory the eval was launched from, with the process's own
        environment, as `sample_init` does. A relative config path that
        exists under the task's directory (a string config, or a build
        context in a `ComposeConfig`) arrives as an absolute path.

        If a call raises, it gets no `task_cleanup`, so release whatever it
        allocated before raising. If the call was for a task's seed samples,
        the failure ends that task attempt, and `task_init` can be called
        again for the same configuration in the same run (the task's retry,
        or another task that needs it). If it was for samples added to a
        running task, each of those samples gets an ordinary sample error,
        and `task_init` is not called again for that configuration in the
        run, including for later tasks' seed samples.

        Args:
          task_name: Name of task using the sandbox environment.
          config: Implementation defined configuration (optional).
        """
        pass

    @classmethod
    async def task_init_environment(
        cls, config: SandboxEnvironmentConfigType | None, metadata: dict[str, str]
    ) -> dict[str, str]:
        """Called at task startup to identify environment variables required by task_init for a sample.

        Return 1 or more environment variables to request a dedicated call to task_init
        for samples that have exactly these environment variables (by default there is
        only one call to task_init for all of the samples in a task if they share a
        sandbox configuration).

        This is useful for situations where config files are dynamic (e.g. through
        sample metadata variable interpolation) and end up yielding different images
        that need their own init (e.g. 'docker pull').

        The variables are not set in the process environment. Inspect passes them
        only to the Docker provider's `task_init` (and its subclasses'). Any other
        provider that returns variables fails setup with a `PrerequisiteError`:
        put what `task_init` needs in the sandbox config instead, and pass
        environment variables to the subprocesses it starts with
        `subprocess(env=...)`.

        Runs in the directory the eval was launched from.

        Args:
            config: Implementation defined configuration (optional).
            metadata: metadata: Sample `metadata` field

        Returns:
            Environment variables for the call to task_init.
        """
        return {}

    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, "SandboxEnvironment"]:
        """Initialize sandbox environments for a sample.

        Args:
          task_name: Name of task using the sandbox environment.
          config: Implementation defined configuration (optional).
          metadata: Sample `metadata` field

        Returns:
          Dictionary of named sandbox environments. The environment which represents
          the default environment (resolved by `sandbox("default")` or `sandbox()`) must
          be the first key/value pair in the dictionary.
        """
        return {}

    @classmethod
    @abc.abstractmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, "SandboxEnvironment"],
        interrupted: bool,
    ) -> None:
        """Cleanup sandbox environments.

        Args:
          task_name: Name of task using the sandbox environment.
          config: Implementation defined configuration (optional).
          environments: Sandbox environments created for this sample.
          interrupted: Was the task interrupted by an error or cancellation
        """
        ...

    @classmethod
    async def task_cleanup(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None, cleanup: bool
    ) -> None:
        """Called at task exit as a last chance to cleanup resources.

        Runs in the directory the eval was launched from, with the process's
        own environment.

        Args:
          task_name: Name of task using the sandbox environment.
          config: Implementation defined configuration (optional).
          cleanup: Whether to actually cleanup environment resources
            (False if `--no-sandbox-cleanup` was specified)
        """
        pass

    @classmethod
    async def cli_cleanup(cls, id: str | None) -> None:
        """Handle a cleanup invoked from the CLI (e.g. inspect sandbox cleanup).

        Args:
          id: Optional ID to limit scope of cleanup.
        """
        pass

    @classmethod
    def config_files(cls) -> list[str]:
        """Standard config files for this provider (used for automatic discovery)"""
        return []

    @classmethod
    def is_docker_compatible(cls) -> bool:
        """Is the provider docker compatible (accepts Dockerfile and compose.yaml)"""
        return any(["compose.yaml" in f for f in cls.config_files()])

    @classmethod
    def config_deserialize(cls, config: dict[str, Any]) -> BaseModel:
        """Deserialize a sandbox-specific configuration model from a dict.

        Override this method if you support a custom configuration model.

        A basic implementation would be: `return MySandboxEnvironmentConfig(**config)`

        Args:
          config: Configuration dictionary produced by serializing the configuration
            model.

        Returns:
          The sandbox-specific configuration model.
        """
        raise NotImplementedError(
            "The SandboxEnvironment provider has not implemented config_deserialize."
        )


@dataclass
class SandboxEnvironments:
    """Collection of sandbox environments used for an evaluation."""

    environments: dict[str, SandboxEnvironment]
    """Sandbox environments by name."""

    cleanup: Callable[[bool], Awaitable[None]] | None = field(default=None)
    """Optional global cleanup function.

    Called with a boolean indicating whether the sample was cancelled.
    """


class SandboxEnvironmentSpec(BaseModel, frozen=True):
    """Specification of a SandboxEnvironment."""

    type: str
    """Sandbox type (e.g. 'local', 'docker')"""

    # Any is used to prevent Pydantic from trying to initialise a BaseModel.
    config: Annotated[Any, "BaseModel, str or None"] = None
    """Sandbox configuration (filename or config object)."""

    def __init__(self, type: str, config: BaseModel | str | None = None):
        super().__init__(type=type, config=config)

    @model_validator(mode="before")
    @classmethod
    def load_config_model(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        type = data["type"]
        config = data.get("config")
        # Pydantic won't know what concrete type to instantiate for config, so
        # ask the relevant sandbox environment to deserialize it.
        if isinstance(config, dict) and len(config) > 0:
            data["config"] = deserialize_sandbox_specific_config(type, config)
        return data


SandboxEnvironmentConfigType = BaseModel | str

SandboxEnvironmentType = str | tuple[str, str] | SandboxEnvironmentSpec
"""SandboxEnvironmentSpec and str and tuple shorthands for it.

A plain str, e.g. "docker", is equivalent to SandboxEnvironmentSpec("docker")
A tuple, e.g. ("docker", "compose.yaml"), is equivalent to SandboxEnvironmentSpec("docker", "compose.yaml")
"""


def resolve_sandbox_environment(
    sandbox: SandboxEnvironmentType | list[Any] | dict[str, Any] | None,
) -> SandboxEnvironmentSpec | None:
    """Resolve a sandbox and its shorthands to a `SandboxEnvironmentSpec`.

    Also reads the serialized forms found in logs: the dict a
    `SandboxEnvironmentSpec` serializes to, and the list that logs written
    while it was a `NamedTuple` contain.

    Raises:
        ValueError: If `sandbox` is not one of these forms.
    """
    if sandbox is None:
        return None
    elif isinstance(sandbox, str):
        return SandboxEnvironmentSpec(type=sandbox)
    elif isinstance(sandbox, SandboxEnvironmentSpec):
        return sandbox
    elif isinstance(sandbox, (tuple, list)) and len(sandbox) == 2:
        return SandboxEnvironmentSpec(sandbox[0], sandbox[1])
    elif isinstance(sandbox, dict):
        return SandboxEnvironmentSpec.model_validate(sandbox)
    else:
        raise ValueError(f"Invalid sandbox specification: {sandbox!r}")


def deserialize_sandbox_specific_config(
    type: str, config: dict[str, Any]
) -> BaseModel | dict[str, Any]:
    # Avoid circular import
    from inspect_ai.util._sandbox.registry import registry_find_sandboxenv

    try:
        sandboxenv_type = registry_find_sandboxenv(type)
    except ValueError:
        warn_once(
            logger,
            f"Could not find sandbox environment plugin for type '{type}'. "
            "Ensure the plugin is installed in your environment.",
        )
        return config
    # If the provider is docker compatible and the config is a valid
    # ComposeConfig, deserialize it automatically so providers don't
    # need to handle this case in config_deserialize.
    is_docker_compatible_fn = cast(
        Callable[..., bool], getattr(sandboxenv_type, "is_docker_compatible")
    )
    if is_docker_compatible_fn():
        from pydantic import ValidationError

        from inspect_ai.util._sandbox.compose import ComposeConfig

        try:
            return ComposeConfig.model_validate(config)
        except ValidationError:
            pass

    config_deserialize = cast(
        ConfigDeserialize, getattr(sandboxenv_type, "config_deserialize")
    )
    return config_deserialize(config)
