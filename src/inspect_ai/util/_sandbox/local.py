import os
import tempfile
from logging import getLogger
from pathlib import Path
from typing import Literal, Union, overload

from typing_extensions import override

from .._subprocess import ExecResult, subprocess
from ._cli import SANDBOX_CLI
from .environment import (
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxTimeoutError,
    SandboxUserUnsupportedError,
)
from .limits import (
    OutputLimitExceededError,
    SandboxEnvironmentLimits,
    verify_read_file_size,
)
from .registry import sandboxenv

logger = getLogger(__name__)

# Bytes requested per read once a file turns out longer than stat() reported.
_READ_STEP_SIZE = 1024**2


@sandboxenv(name="local")
class LocalSandboxEnvironment(SandboxEnvironment):
    # Also defined in inspect_sandbox_tools._util.constants — keep in sync.
    _SANDBOX_TOOLS_DIR_ENV = "INSPECT_SANDBOX_TOOLS_DIR"
    # The server allows up to 30s for resource termination plus bounded HTTP
    # shutdown; the CLI waits 45s for its status, leaving this 55s host limit.
    _SANDBOX_TOOLS_STOP_TIMEOUT = 55
    _INTERRUPTED_SANDBOX_TOOLS_STOP_TIMEOUT = 5

    @override
    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        return {"default": LocalSandboxEnvironment()}

    @override
    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        stop_timeout = (
            cls._INTERRUPTED_SANDBOX_TOOLS_STOP_TIMEOUT
            if interrupted
            else cls._SANDBOX_TOOLS_STOP_TIMEOUT
        )
        for environment in environments.values():
            sandbox = environment.as_type(LocalSandboxEnvironment)
            try:
                await sandbox._stop_sandbox_tools(timeout=stop_timeout)
            except Exception as ex:
                logger.warning("Failed to stop local sandbox-tools server: %s", ex)
            finally:
                sandbox.directory.cleanup()

    def __init__(self) -> None:
        super().__init__()
        self.directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._sandbox_tools_dir = Path(self.directory.name) / "sandbox-tools"
        self._sandbox_tools_used = False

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
        if user is not None and not _is_current_user(user):
            raise SandboxUserUnsupportedError(
                f"LocalSandboxEnvironment cannot execute as {user!r}; "
                "only the current effective user is supported."
            )

        final_cwd = Path(self.directory.name if cwd is None else cwd)
        if not final_cwd.is_absolute():
            final_cwd = self.directory.name / final_cwd

        final_env = env
        if cmd and cmd[0] == SANDBOX_CLI:
            self._sandbox_tools_used = True
            final_env = {
                **(env or {}),
                self._SANDBOX_TOOLS_DIR_ENV: str(self._sandbox_tools_dir),
            }

        try:
            result = await subprocess(
                args=cmd,
                input=input,
                cwd=final_cwd,
                env=final_env,
                timeout=timeout,
                output_limit=SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE,
                concurrency=concurrency,
            )
        except TimeoutError as ex:
            # a single timer, on the same machine as the command, which ends
            # the command when it expires: nothing but the command's own
            # running time can explain the expiry.
            raise SandboxTimeoutError(
                f"Command timed out after {timeout} seconds",
                truncated_output=getattr(ex, "truncated_output", None),
                reason="command",
            ) from ex
        except FileNotFoundError as ex:
            # a missing cwd still raises; a missing executable is a failed
            # result (exit 127, as from a shell), per the exec() contract
            if not final_cwd.is_dir():
                raise
            return ExecResult[str](
                success=False,
                returncode=127,
                stdout="",
                stderr=f"{cmd[0]}: {ex.strerror or 'No such file or directory'}\n",
            )
        return result

    async def _stop_sandbox_tools(self, *, timeout: int) -> None:
        if not self._sandbox_tools_used or not self._sandbox_tools_dir.exists():
            return
        if not Path(SANDBOX_CLI).exists():
            raise RuntimeError("Cannot stop local sandbox-tools server: CLI is missing")

        result = await self.exec(
            [SANDBOX_CLI, "stop-server"],
            cwd="/",
            timeout=timeout,
            timeout_retry=False,
        )
        if not result.success:
            raise RuntimeError(
                "Failed to stop local sandbox-tools server: "
                f"{result.stderr or result.stdout}"
            )

    @override
    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        if user is not None and not _is_current_user(user):
            raise SandboxUserUnsupportedError(
                f"Local sandbox cannot write files as user {user!r}."
            )
        # resolve file and ensure the parent dir exists
        file = self._resolve_file(file)
        Path(file).parent.mkdir(parents=True, exist_ok=True)

        if isinstance(contents, str):
            with open(file, "w", encoding="utf-8") as f:
                f.write(contents)
        else:
            with open(file, "wb") as f:
                f.write(contents)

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
    ) -> Union[str | bytes]:
        if user is not None and not _is_current_user(user):
            raise SandboxUserUnsupportedError(
                f"Local sandbox cannot read files as user {user!r}."
            )
        file = self._resolve_file(file)
        verify_read_file_size(file)
        # stat() does not give the length of a device, a /proc entry or a file
        # that grows after the check, so the read itself is bounded too.
        limit = SandboxEnvironmentLimits.MAX_READ_FILE_SIZE
        parts: list[bytes] = []
        remaining = limit + 1
        with open(file, "rb") as f:
            # one request sized for the reported length, then fixed steps for
            # whatever stat() did not account for
            request = os.fstat(f.fileno()).st_size + 1
            while remaining:
                size = min(remaining, request)
                chunk = f.read(size)
                parts.append(chunk)
                remaining -= len(chunk)
                # a short buffered read means end of file; reading again can
                # block on a terminal
                if len(chunk) < size:
                    break
                request = _READ_STEP_SIZE
        if not remaining:
            raise OutputLimitExceededError(
                limit_str=SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR,
                truncated_output=None,
            )
        contents = b"".join(parts)
        return contents.decode("utf-8") if text else contents

    def default_polling_interval(self) -> float:
        return 0.2

    def _resolve_file(self, file: str) -> str:
        path = Path(file)
        if path.is_absolute():
            return file
        else:
            return (Path(self.directory.name) / Path(file)).as_posix()


def _is_current_user(user: str) -> bool:
    if os.name != "posix":
        return False

    import pwd

    try:
        uid = int(user) if user.isdecimal() else pwd.getpwnam(user).pw_uid
    except KeyError:
        return False
    return uid == os.geteuid()
