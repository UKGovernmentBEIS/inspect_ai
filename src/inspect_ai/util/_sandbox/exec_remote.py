"""ExecRemote - Asynchronous command execution with streaming output.

This module provides the host-side implementation for exec_remote, enabling
long-running commands in sandbox environments with streaming output.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
import time
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypeVar, Union, cast

import anyio
import anyio.lowlevel
from pydantic import BaseModel
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential_jitter,
)

from inspect_ai._util._async import current_async_backend
from inspect_ai._util._json_rpc import GenericJSONRPCErrorMapper, exec_model_request
from inspect_ai._util.retry import backoff_multiplier

from ._cli import tools_user_param
from ._json_rpc_transport import SandboxJSONRPCTransport

if TYPE_CHECKING:
    from .._subprocess import ExecResult
    from .environment import SandboxEnvironment

logger = logging.getLogger(__name__)


# ============================================================================
# Event Types
# ============================================================================


@dataclass
class ExecStdout:
    """A chunk of stdout data from the running process."""

    type: ClassVar[str] = "stdout"
    """Event type discriminator."""

    data: str
    """The stdout data."""


@dataclass
class ExecStderr:
    """A chunk of stderr data from the running process."""

    type: ClassVar[str] = "stderr"
    """Event type discriminator."""

    data: str
    """The stderr data."""


@dataclass
class ExecCompleted:
    """Process completed (successfully or with error)."""

    type: ClassVar[str] = "completed"
    """Event type discriminator."""

    exit_code: int
    """The process exit code (0 = success)"""

    @property
    def success(self) -> bool:
        """True if the process exited successfully (exit code 0)."""
        return self.exit_code == 0


ExecOutput = Union[ExecStdout, ExecStderr, ExecCompleted]
"""Union type for all events that can be yielded by ExecRemoteProcess.events."""


# ============================================================================
# Options
# ============================================================================


@dataclass
class ExecRemoteCommonOptions:
    """Common options for exec_remote() command execution.

    This base class contains options valid for both streaming and awaitable
    modes. Use ExecRemoteStreamingOptions or ExecRemoteAwaitableOptions for
    mode-specific options.
    """

    input: str | bytes | None = None
    """Standard input to send to the command"""

    cwd: str | None = None
    """Working directory for command execution"""

    env: dict[str, str] | None = None
    """Additional environment variables"""

    user: str | None = None
    """User to run the command as"""

    poll_interval: float | None = None
    """Interval between poll requests in seconds. The minimum is 5 seconds; 0 or
    `None` uses the sandbox default (also at least 5 seconds). For the first 10
    seconds after the start, sandbox tools that support it hold each poll on the
    server until the command exits or produces output, instead of sleeping
    between polls (not when `stdin_open` is set)."""

    poll_timeout: float | None = None
    """Timeout for individual RPC poll requests in seconds. Defaults to 120 seconds.

    A poll that times out raises `TimeoutError` unless `poll_timeout_recovery` is
    set."""

    poll_timeout_retry: bool | None = None
    """Retry individual RPC requests (start, poll, stdin) when they time out.
    Requests will be retried up to twice, with a timeout of no greater
    than 60 seconds for the first retry and 30 for the second. `False` cannot be
    combined with `poll_timeout_recovery`."""

    concurrency: bool = True
    """For sandboxes that run locally, request that the `concurrency()`
    function be used to throttle concurrent subprocesses."""

    poll_timeout_recovery: float | None = field(default=None, kw_only=True)
    """Seconds to keep re-issuing a poll after it times out. Defaults to `None`.

    Unset, a poll that times out raises `TimeoutError`. When set, a poll that
    times out is re-issued 5 seconds later, until the sandbox answers or a poll
    times out this many seconds or more after the first timeout, when that
    timeout is raised. The deadline is checked only when a poll times out, and a
    re-issued poll waits its full `poll_timeout` (plus any `poll_timeout_retry`),
    so recovery can run past this value by the 5-second pause plus one re-issued
    poll, including that poll's retries. While the command is running, a
    re-issued poll replays any output the lost response carried; if the command
    ended during the stall, its exit status is lost and `RuntimeError` is raised.
    Only polls are re-issued, and none once `kill()` has been called: iteration
    then ends with the kill's output once the kill request finishes. A poll in
    flight at the kill can still report that the command exited, and iteration
    then yields its ExecCompleted. If the kill request failed (for example, it
    also timed out), the error of a poll in flight at the kill is raised; with
    no poll in flight, iteration ends without raising.
    A caller's `timeout` (awaitable mode) or cancellation still ends the wait at
    once. Raises `ValueError` with `poll_timeout_retry=False`, which asks for
    timed-out requests not to be retried.
    """

    def __post_init__(self) -> None:
        if self.poll_timeout_recovery is not None and self.poll_timeout_retry is False:
            raise ValueError(
                "poll_timeout_recovery re-issues timed-out polls, which "
                "poll_timeout_retry=False asks not to retry; set only one of them."
            )


@dataclass
class ExecRemoteStreamingOptions(ExecRemoteCommonOptions):
    """Options for exec_remote() in streaming mode (stream=True)."""

    stdin_open: bool = False
    """If True, keep stdin open after writing initial input, enabling write_stdin()
    and close_stdin() on the returned ExecRemoteProcess. If False (default), stdin
    is closed immediately after writing initial input (or not opened at all)"""


@dataclass
class ExecRemoteAwaitableOptions(ExecRemoteCommonOptions):
    """Options for exec_remote() in awaitable mode (stream=False)."""

    timeout: float | None = None
    """Maximum execution time in seconds. On timeout, the process is killed and
    TimeoutError is raised"""


# ============================================================================
# JSON-RPC Response Types (mirrors server-side types)
# ============================================================================


class _StartResult(BaseModel):
    """Result from exec_remote_start."""

    pid: int
    poll_wait: bool = False
    """The server supports the poll `wait` param. Older servers omit it."""


class _OutputChunk(BaseModel):
    """Output the server buffered for one request, with its sequence number."""

    seq: int
    stdout: str
    stderr: str


class _OutputResult(BaseModel):
    """Result from exec_remote_kill, exec_remote_write_stdin and exec_remote_close_stdin."""

    chunks: list[_OutputChunk]


class _PollResult(_OutputResult):
    """Result from exec_remote_poll."""

    state: Literal["running", "completed", "killed"]
    exit_code: int | None = None


class _KillKeyResult(BaseModel):
    """Result from exec_remote_kill_key."""

    killed: bool


# ============================================================================
# Constants
# ============================================================================

MIN_POLL_INTERVAL = 5

RPC_TIMEOUT = 120
"""Timeout for individual JSON-RPC calls in seconds."""

POLL_TIMEOUT_RECOVERY_WAIT_SECONDS: float = 5.0
"""Pause before re-issuing a timed-out poll (see `poll_timeout_recovery`)."""

KILL_KEY_TIMEOUT = 30
"""Bound in seconds on killing a job whose start got no reply."""

KILL_TIMEOUT = 30
"""Bound in seconds on the kill request sent by `kill()`."""

SERVER_WAIT_WINDOW_SECONDS: float = 10.0
"""Time after the start reply during which polls wait on the server."""

T = TypeVar("T", bound=BaseModel)


async def _complete_before_cancelling(
    work: Callable[[], Coroutine[Any, Any, None]],
) -> None:
    """Run `work` to completion, then raise any cancellation of the caller.

    An AnyIO shield does not stop asyncio's `Task.cancel()` (which
    `asyncio.timeout()` and `asyncio.wait_for()` also use), so under asyncio
    `work` runs in its own task and the caller waits for it. `work` shields
    itself from AnyIO cancellation.
    """
    if current_async_backend() == "asyncio":
        task = asyncio.ensure_future(work())
        cancelled: asyncio.CancelledError | None = None
        # the shield stops AnyIO from re-delivering its own cancellation
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError as ex:
                    cancelled = ex
        task.result()
        if cancelled is not None:
            raise cancelled
    else:
        await work()
    await anyio.lowlevel.checkpoint_if_cancelled()


class ExecRemoteProcess:
    r"""Handle to a running exec_remote process.

    This class is an async iterator that yields events as they arrive.
    It can only be iterated once (single-use iterator pattern).

    Usage patterns:

    1. Streaming: iterate over the process directly
       ```python
       proc = await sandbox.exec_remote(["cmd"])
       async for event in proc:
           match event:
               case ExecStdout(data=data): print(data)
               case ExecCompleted(exit_code=code): print(f"Done: {code}")
       ```

    2. Fire-and-forget with explicit kill:
       ```python
       proxy = await sandbox.exec_remote(["./proxy"])
       # ... do other work ...
       await proxy.kill()  # terminate when done
       ```

    3. Interactive stdin (requires stdin_open=True):
       ```python
       opts = ExecRemoteStreamingOptions(stdin_open=True)
       proc = await sandbox.exec_remote(["cat"], opts)
       await proc.write_stdin("hello\n")
       await proc.write_stdin("world\n")
       await proc.close_stdin()  # signal EOF
       async for event in proc:
           ...
       ```
    """

    def __init__(
        self,
        sandbox: SandboxEnvironment,
        cmd: list[str],
        options: ExecRemoteStreamingOptions | ExecRemoteCommonOptions,
        sandbox_default_poll_interval: float,
    ) -> None:
        """Initialize an ExecRemoteProcess.

        Args:
            sandbox: The sandbox environment where the process will run.
            cmd: Command and arguments to execute.
            options: Execution options.
            sandbox_default_poll_interval: Default poll interval in seconds,
                provided by the sandbox (e.g. from _default_poll_interval()).
        """
        self._sandbox = sandbox
        self._cmd = cmd
        self._options = options
        self._poll_interval = max(
            MIN_POLL_INTERVAL, options.poll_interval or sandbox_default_poll_interval
        )
        self._pid: int | None = None
        self._job_key = uuid.uuid4().hex
        self._server_wait_end: float | None = None
        self._last_seq: int = 0
        # Created by the first kill(); set once its kill request has finished.
        self._stop: anyio.Event | None = None
        # The sandbox reported the job killed (a poll, or the reply to our kill).
        self._killed = False
        self._completed = False
        self._iteration_started = False
        self._pending_events: list[ExecOutput] = []
        self._transport = SandboxJSONRPCTransport(sandbox)

    @property
    def pid(self) -> int:
        """Return the process ID."""
        if self._pid is None:
            raise RuntimeError("Process has not been submitted yet")
        return self._pid

    # -------------------------------------------------------------------------
    # RPC helpers
    # -------------------------------------------------------------------------

    @property
    def _rpc_timeout(self) -> float:
        return (
            RPC_TIMEOUT
            if self._options.poll_timeout is None
            else self._options.poll_timeout
        )

    def _server_wait(self) -> float:
        """Seconds the next poll asks the server to wait for exit or output.

        Nonzero only within `SERVER_WAIT_WINDOW_SECONDS` of the start reply of a
        server that supports it. Capped at half the RPC timeout so that the poll
        replies well before it times out.
        """
        if self._server_wait_end is None:
            return 0
        remaining = self._server_wait_end - time.monotonic()
        return max(0, min(remaining, self._rpc_timeout / 2))

    async def _rpc(
        self,
        method: str,
        params: dict[str, object],
        result_type: type[T],
        **overrides: object,
    ) -> T:
        """Make an RPC call to the sandbox.

        `overrides` replace the transport arguments derived from the options
        (timeout, timeout_retry, user, concurrency).
        """
        extra_args: dict[str, object] = dict(
            timeout=self._rpc_timeout,
            # Run the CLI wrapper as the same user that started the server.
            # When root is available, this is "root" (needed to access the
            # server's private state directory inside the 0700 tools tree).
            # When root isn't available, this is None (sandbox default user).
            user=self._sandbox._tools_user,
            concurrency=self._options.concurrency,
        )
        if self._options.poll_timeout_retry is not None:
            extra_args["timeout_retry"] = self._options.poll_timeout_retry
        extra_args.update(overrides)
        return await exec_model_request(
            method=method,
            params=params,
            result_type=result_type,
            transport=self._transport,
            error_mapper=GenericJSONRPCErrorMapper,
            **extra_args,
        )

    async def _start(self) -> None:
        """Submit the job to the sandbox.

        The start carries a job key. If the start does not return a PID
        (cancelled, timed out or failed), the job may still have started in
        the sandbox, so it is killed by key before the error propagates.
        """
        # Build params, converting bytes input to string if needed
        params: dict[str, object] = {
            "command": shlex.join(self._cmd),
            "job_key": self._job_key,
        }
        if self._options.input is not None:
            if isinstance(self._options.input, bytes):
                params["input"] = self._options.input.decode("utf-8")
            else:
                params["input"] = self._options.input
        stdin_open = (
            isinstance(self._options, ExecRemoteStreamingOptions)
            and self._options.stdin_open
        )
        if stdin_open:
            params["stdin_open"] = True
        if self._options.env:
            params["env"] = self._options.env
        from .identity import sandbox_operation_cwd

        if cwd := sandbox_operation_cwd(self._sandbox, self._options.cwd):
            params["cwd"] = cwd
        user = tools_user_param(self._sandbox, self._options.user, operation=True)
        if user is not None:
            params["user"] = user

        try:
            result = await self._rpc("exec_remote_start", params, _StartResult)
        except BaseException:
            await self._kill_key()
            raise
        self._pid = result.pid
        # A waiting poll that overlaps a stdin write (same ack_seq) can return
        # output twice, so stdin_open processes do not wait on the server.
        if result.poll_wait and not stdin_open:
            self._server_wait_end = time.monotonic() + SERVER_WAIT_WINDOW_SECONDS

    async def _kill_key(self) -> None:
        """Kill the job by key, or make the sandbox refuse its start.

        Runs to completion even if the caller is cancelled, bounded by
        `KILL_KEY_TIMEOUT`, and outside sandbox concurrency limits so it
        cannot wait behind other commands. A failure is logged, as the job
        may then still be running.
        """
        await _complete_before_cancelling(self._kill_key_bounded)

    async def _kill_key_bounded(self) -> None:
        error: BaseException | None = None
        with anyio.move_on_after(KILL_KEY_TIMEOUT, shield=True):
            try:
                await self._rpc(
                    "exec_remote_kill_key",
                    {"job_key": self._job_key},
                    _KillKeyResult,
                    timeout=KILL_KEY_TIMEOUT,
                    timeout_retry=False,
                    concurrency=False,
                )
                return
            except Exception as ex:
                error = ex
        logger.warning(
            "exec_remote could not kill job %s after its start failed (%s); "
            "the command may still be running in the sandbox",
            self._job_key,
            error or f"timed out after {KILL_KEY_TIMEOUT}s",
        )

    # -------------------------------------------------------------------------
    # Async Iterator Protocol
    # -------------------------------------------------------------------------

    def __aiter__(self) -> "ExecRemoteProcess":
        """Return self as the async iterator.

        This class implements the async iterator protocol directly.
        It can only be iterated once - subsequent iterations will raise RuntimeError.
        """
        if self._iteration_started:
            raise RuntimeError("ExecRemoteProcess can only be iterated once")
        self._iteration_started = True
        return self

    async def __anext__(self) -> ExecOutput:
        """Return the next event from the process.

        Yields ExecStdout and ExecStderr events as output becomes available,
        then a final ExecCompleted event when the process exits on its own.

        After `kill()`, iteration yields any output returned by the kill
        request and then ends without an ExecCompleted event. A poll in flight
        at the kill can still report that the process exited, and iteration
        then yields its ExecCompleted.

        Note: After the ExecCompleted event is yielded, the job is automatically
        cleaned up on the server side.

        If cancelled, the process will be killed before re-raising the exception.

        Raises:
            StopAsyncIteration: After ExecCompleted has been yielded, or after
                `kill()` once the kill's output has been yielded.
            RuntimeError: If the process has not been submitted yet.
        """
        if self._pid is None:
            raise RuntimeError("Process has not been submitted yet")

        try:
            while True:
                if self._pending_events:
                    return self._pending_events.pop(0)

                # After kill(), never poll again: end once the kill request
                # has finished and its output has been yielded.
                if self._stop is not None:
                    if self._stop.is_set():
                        raise StopAsyncIteration
                    await self._stop.wait()
                    continue

                if self._completed or self._killed:
                    raise StopAsyncIteration

                try:
                    result = await self._poll()
                except Exception:
                    if self._stop is None:
                        raise
                    # kill() was called while this poll was in flight: the job
                    # may be gone, so end through the kill if it succeeded.
                    await self._stop.wait()
                    if not self._killed:
                        raise
                    continue

                self._merge_output(result.chunks)
                if result.state == "completed":
                    self._completed = True
                    if result.exit_code is None:
                        raise RuntimeError(
                            "Server returned completed state without exit_code"
                        )
                    self._pending_events.append(
                        ExecCompleted(exit_code=result.exit_code)
                    )
                elif result.state == "killed":
                    # Killed by another call to kill() or in the sandbox. No
                    # ExecCompleted is yielded for a killed process.
                    self._killed = True

                if (
                    self._pending_events
                    or self._completed
                    or self._killed
                    or self._stop is not None
                ):
                    continue

                # Still running with no output. Inside the server wait window
                # the next poll waits on the server, so poll again at once.
                if self._server_wait() == 0:
                    await anyio.sleep(self._poll_interval)

        except anyio.get_cancelled_exc_class():
            # Kill the process on cancellation to avoid leaving orphaned processes.
            with anyio.CancelScope(shield=True):
                await self.kill()
            raise

    async def _poll(self) -> _PollResult:
        recovery_deadline: float | None = None
        retried_error: RuntimeError | None = None

        def retryable(ex: BaseException) -> bool:
            nonlocal retried_error
            # a poll is not retried once kill() has been called
            if not isinstance(ex, RuntimeError) or self._stop is not None:
                return False
            retried_error = ex
            return True

        @retry(
            wait=wait_exponential_jitter(**backoff_multiplier(2)),
            stop=(stop_after_attempt(5) | stop_after_delay(30)),
            retry=retry_if_exception(retryable),
            # reraise the underlying RuntimeError on exhaustion so callers and
            # eval logs see the sandbox's own message instead of an opaque
            # RetryError wrapping a Future
            reraise=True,
        )
        async def poll() -> _PollResult:
            from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy

            # tenacity decides to retry before it backs off, so kill() can be
            # called during the backoff: raise the error again instead of polling
            if retried_error is not None and self._stop is not None:
                raise retried_error

            params: dict[str, object] = {"pid": self._pid, "ack_seq": self._last_seq}
            if wait := self._server_wait():
                params["wait"] = wait
            sandbox_proxy = cast(SandboxEnvironmentProxy, self._transport.sandbox)
            with sandbox_proxy.no_events():
                return await self._rpc("exec_remote_poll", params, _PollResult)

        # A timed-out poll lost a response, not the process: the server keeps each
        # output chunk until the host acknowledges it (ack_seq), so re-issuing the
        # poll replays what the lost response carried. Each poll() call above is a
        # fresh RuntimeError retry sequence.
        while True:
            try:
                return await poll()
            except TimeoutError as ex:
                recovery = self._options.poll_timeout_recovery
                if recovery is None or self._stop is not None:
                    raise
                now = time.monotonic()
                if recovery_deadline is None:
                    recovery_deadline = now + recovery
                if now >= recovery_deadline:
                    raise
                logger.warning(
                    "exec_remote poll for pid %s timed out (%s); re-polling with "
                    "ack_seq=%s for up to %.0fs more",
                    self._pid,
                    ex,
                    self._last_seq,
                    recovery_deadline - now,
                )
                await anyio.sleep(POLL_TIMEOUT_RECOVERY_WAIT_SECONDS)
                if self._stop is not None:
                    raise
            except RuntimeError as ex:
                if (
                    recovery_deadline is not None
                    and self._stop is None
                    and f"No job found with pid {self._pid}" in str(ex)
                ):
                    raise RuntimeError(
                        f"exec_remote process {self._pid} is no longer tracked by the "
                        "sandbox after a poll timed out: it most likely ended during "
                        "the stall, and its final output and exit status were lost "
                        "with the timed-out response (a restart of the sandbox's tool "
                        "server looks the same)."
                    ) from ex
                raise

    @property
    def _terminated(self) -> bool:
        """Completed or killed, or kill() has been called."""
        return self._completed or self._killed or self._stop is not None

    def _merge_output(self, chunks: list[_OutputChunk]) -> None:
        """Queue the output of every chunk not taken yet, and acknowledge it.

        Replies to overlapping requests (poll, kill, stdin) can carry the same
        chunks and arrive in any order, so only chunks past `_last_seq` are
        taken, and `_last_seq` never decreases. Output is appended, never
        replacing events already queued.
        """
        new = [chunk for chunk in chunks if chunk.seq > self._last_seq]
        self._last_seq = max([self._last_seq, *(chunk.seq for chunk in new)])
        if stdout := "".join(chunk.stdout for chunk in new):
            self._pending_events.append(ExecStdout(data=stdout))
        if stderr := "".join(chunk.stderr for chunk in new):
            self._pending_events.append(ExecStderr(data=stderr))

    async def write_stdin(self, data: str | bytes) -> None:
        """Write data to the process's stdin.

        Requires that the process was started with stdin_open=True in
        ExecRemoteStreamingOptions.

        Args:
            data: Data to write. Bytes are decoded to UTF-8.

        Raises:
            RuntimeError: If stdin_open was not set, the process has not
                been started yet, or the process has already terminated.
        """
        if not (
            isinstance(self._options, ExecRemoteStreamingOptions)
            and self._options.stdin_open
        ):
            raise RuntimeError(
                "write_stdin() requires stdin_open=True in ExecRemoteStreamingOptions"
            )
        if self._pid is None:
            raise RuntimeError("Process has not been submitted yet")
        if self._terminated:
            raise RuntimeError("Cannot write to stdin: process has terminated")

        if isinstance(data, bytes):
            data = data.decode("utf-8")

        result = await self._rpc(
            "exec_remote_write_stdin",
            {"pid": self._pid, "data": data, "ack_seq": self._last_seq},
            _OutputResult,
        )
        self._merge_output(result.chunks)

    async def close_stdin(self) -> None:
        """Close the process's stdin to signal EOF.

        Requires that the process was started with stdin_open=True in
        ExecRemoteStreamingOptions. Idempotent: calling after stdin is already
        closed is a no-op.

        Raises:
            RuntimeError: If stdin_open was not set, or the process has not
                been started yet.
        """
        if not (
            isinstance(self._options, ExecRemoteStreamingOptions)
            and self._options.stdin_open
        ):
            raise RuntimeError(
                "close_stdin() requires stdin_open=True in ExecRemoteStreamingOptions"
            )
        if self._pid is None:
            raise RuntimeError("Process has not been submitted yet")
        if self._terminated:
            return

        result = await self._rpc(
            "exec_remote_close_stdin",
            {"pid": self._pid, "ack_seq": self._last_seq},
            _OutputResult,
        )
        self._merge_output(result.chunks)

    async def kill(self) -> None:
        """Terminate the process.

        Any output buffered since the last poll is enqueued as pending events
        so the async iterator can yield them before StopAsyncIteration.

        The first call sends the kill request; later calls wait for it. The
        request runs to completion even if the calling task is cancelled (the
        first caller's cancellation is raised once it finishes), bounded by
        `KILL_TIMEOUT`, and outside sandbox concurrency limits. A failed or
        timed-out request is logged, not raised. After a failed request,
        iteration raises the error of a poll that was in flight when kill()
        was called; with no poll in flight, it ends without raising. A no-op
        once a poll has reported that the process completed.
        """
        if self._pid is None:
            return
        if self._stop is not None:
            await self._stop.wait()
            return
        if self._completed:
            return
        self._stop = anyio.Event()
        await _complete_before_cancelling(self._send_kill)

    async def _send_kill(self) -> None:
        assert self._stop is not None
        error: BaseException | None = None
        try:
            with anyio.move_on_after(KILL_TIMEOUT, shield=True):
                try:
                    result = await self._rpc(
                        "exec_remote_kill",
                        {"pid": self._pid, "ack_seq": self._last_seq},
                        _OutputResult,
                        timeout=KILL_TIMEOUT,
                        timeout_retry=False,
                        concurrency=False,
                    )
                    self._killed = True
                    self._merge_output(result.chunks)
                    return
                except Exception as ex:
                    error = ex
            logger.debug(
                "exec_remote kill RPC failed for pid %s (%s)",
                self._pid,
                error or f"timed out after {KILL_TIMEOUT}s",
                exc_info=error,
            )
        finally:
            self._stop.set()


# ============================================================================
# Factory Functions
# ============================================================================


async def exec_remote_streaming(
    sandbox: SandboxEnvironment,
    cmd: list[str],
    sandbox_default_poll_interval: float,
    options: ExecRemoteStreamingOptions | ExecRemoteCommonOptions | None = None,
) -> ExecRemoteProcess:
    """Create and start an exec_remote process for streaming.

    Submits the start command to the sandbox and returns only after the process
    has been successfully launched (i.e. after the exec_remote_start RPC completes
    and a PID has been assigned). If the start is cancelled, times out or fails,
    the command is killed in the sandbox before the error propagates.

    Args:
        sandbox: The sandbox environment to run the command in.
        cmd: Command and arguments to execute.
        sandbox_default_poll_interval: Default poll interval in seconds,
            provided by the sandbox (e.g. from _default_poll_interval()).
        options: Execution options.

    Returns:
        ExecRemoteProcess handle that can be iterated for events, or killed.
        The process is guaranteed to have been started when this returns.
    """
    proc = ExecRemoteProcess(
        sandbox,
        cmd,
        options or ExecRemoteCommonOptions(),
        sandbox_default_poll_interval,
    )
    await proc._start()
    return proc


async def exec_remote_awaitable(
    sandbox: SandboxEnvironment,
    cmd: list[str],
    sandbox_default_poll_interval: float,
    options: ExecRemoteAwaitableOptions | ExecRemoteCommonOptions | None = None,
) -> ExecResult[str]:
    """Run a command and return the result without streaming.

    Submits the command, polls until completion, and returns ExecResult.
    If cancelled or timed out, the process will be killed.

    Each output stream (stdout and stderr) is limited to 10 MiB. If output
    exceeds this limit, only the most recent 10 MiB is kept.

    Args:
        sandbox: The sandbox environment to run the command in.
        cmd: Command and arguments to execute.
        sandbox_default_poll_interval: Default poll interval in seconds,
            provided by the sandbox (e.g. from _default_poll_interval()).
        options: Execution options.

    Returns:
        ExecResult[str] with success, returncode, stdout, and stderr. If the
        process is killed (iteration ends without ExecCompleted), returns
        `success=False` and `returncode=-1`; `-1` is a sentinel for the kill,
        not an exit code reported by the process.

    Raises:
        TimeoutError: If options.timeout is set and the command exceeds it.
            The process is killed before the error is raised.
    """
    from .._subprocess import CircularByteBuffer
    from .._subprocess import ExecResult as ExecResultClass
    from .limits import SandboxEnvironmentLimits

    opts = options or ExecRemoteCommonOptions()
    proc = await exec_remote_streaming(
        sandbox, cmd, sandbox_default_poll_interval, opts
    )

    # Accumulate output chunks with memory limiting
    output_limit = SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE
    stdout_buffer = CircularByteBuffer(output_limit)
    stderr_buffer = CircularByteBuffer(output_limit)

    timeout = opts.timeout if isinstance(opts, ExecRemoteAwaitableOptions) else None

    try:
        with anyio.fail_after(timeout):
            async for event in proc:
                if isinstance(event, ExecStdout):
                    stdout_buffer.write(event.data.encode("utf-8"))
                elif isinstance(event, ExecStderr):
                    stderr_buffer.write(event.data.encode("utf-8"))
                elif isinstance(event, ExecCompleted):
                    return ExecResultClass[str](
                        success=event.success,
                        returncode=event.exit_code,
                        stdout=stdout_buffer.getvalue().decode(
                            "utf-8", errors="replace"
                        ),
                        stderr=stderr_buffer.getvalue().decode(
                            "utf-8", errors="replace"
                        ),
                    )
    except TimeoutError:
        # Kill the process (the cancellation handler in __anext__ already
        # does this, but we call it explicitly in case the timeout fires
        # between iterations rather than inside __anext__)
        with anyio.CancelScope(shield=True):
            await proc.kill()
        raise

    # If we get here, the process was killed (no Completed event)
    return ExecResultClass[str](
        success=False,
        returncode=-1,
        stdout=stdout_buffer.getvalue().decode("utf-8", errors="replace"),
        stderr=stderr_buffer.getvalue().decode("utf-8", errors="replace"),
    )
