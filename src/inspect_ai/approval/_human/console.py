import errno
import io
import os
import select
import stat
import sys
import time
import weakref
from concurrent.futures import Future
from functools import partial
from threading import Thread
from typing import NamedTuple, TextIO, TypeVar, cast

import anyio
from rich.console import Console
from rich.prompt import InvalidResponse, Prompt

from inspect_ai._util.platform import is_windows, running_in_notebook
from inspect_ai._util.transcript import transcript_panel
from inspect_ai.tool._tool_call import ToolCall, ToolCallView
from inspect_ai.util._console import (
    _console_prompt,
    _mark_console_prompt_withdrawn,
    _stream_fd,
    input_screen,
)

from .._approval import Approval, ApprovalDecision
from .util import (
    HUMAN_APPROVED,
    HUMAN_ESCALATED,
    HUMAN_REJECTED,
    HUMAN_TERMINATED,
    render_tool_approval,
)

_EXPLANATIONS: dict[ApprovalDecision, str] = {
    "approve": HUMAN_APPROVED,
    "reject": HUMAN_REJECTED,
    "terminate": HUMAN_TERMINATED,
    "escalate": HUMAN_ESCALATED,
}


async def console_approval(
    message: str,
    view: ToolCallView,
    choices: list[ApprovalDecision],
    call: ToolCall,
) -> Approval:
    """Ask one question at a time and withdraw the visible prompt on cancellation."""
    async with _console_prompt():
        with input_screen(width=None) as console:
            console.print(
                transcript_panel(
                    title="Approve Tool",
                    content=render_tool_approval(message, view, call.arguments, call),
                )
            )

            by_key = {choice[0]: choice for choice in choices}
            prompt_text = " / ".join(
                f"{choice.capitalize()} ({key})" for key, choice in by_key.items()
            )
            prompt = Prompt(
                prompt_text, choices=list(by_key), show_choices=False, console=console
            )
            while True:
                console.print(prompt.make_prompt(...), end="")
                try:
                    line = await _read_answer(console)
                except anyio.get_cancelled_exc_class():
                    _mark_console_prompt_withdrawn()
                    console.print("")
                    console.print("Approval withdrawn.")
                    raise
                try:
                    key = prompt.process_response(line)
                except InvalidResponse as error:
                    prompt.on_validate_error(line, error)
                    continue
                decision = by_key[key]
                console.print(f"Decision: {decision.capitalize()}")
                return Approval(decision=decision, explanation=_EXPLANATIONS[decision])


async def _read_answer(console: Console) -> str:
    # Importing the display at module load would cycle through inspect_ai.log.
    from inspect_ai._display.core.rich import record_console_line

    if running_in_notebook():
        # The kernel supplies input through its own frontend.
        return console.input()
    line = await _read_stdin_line()
    record_console_line(console, line)
    return line


_WINDOWS_EOF_DELAY = 0.1
"""Windows Ctrl+C can produce EOF before the interrupt or cancellation arrives."""


def _stream_encoding(stream: TextIO) -> str:
    return getattr(stream, "encoding", None) or "utf-8"


async def _read_stdin_line() -> str:
    stream = sys.stdin
    if stream is None:
        raise EOFError("EOF when reading a line")
    fd = _stream_fd(stream)
    if fd is None and not isinstance(stream, io.StringIO):
        return await _threaded_text.read_line(stream)
    if fd is None or stat.S_ISREG(os.fstat(fd).st_mode):
        # These never block, and the stream may hold lines that an earlier
        # `Prompt.ask` buffered, which a read from the descriptor would miss.
        await anyio.lowlevel.checkpoint()
        return _text_line(stream.readline())
    encoding = _stream_encoding(stream)
    if is_windows():
        return await _threaded_stdin.read_line(stream, fd, encoding, _WINDOWS_EOF_DELAY)
    return await _read_posix_fd_line(stream, fd, encoding)


def _text_line(line: str) -> str:
    if not line:
        raise EOFError("EOF when reading a line")
    return line.removesuffix("\n").removesuffix("\r")


def _decode_line(raw: bytes | bytearray, encoding: str) -> str:
    """Decode an answer, where a byte that is not text makes it invalid, not an error."""
    return raw.decode(encoding, errors="replace").removesuffix("\r")


def _posix_fd_ready(fd: int) -> bool:
    """Check for stale readiness notifications before a blocking read."""
    if sys.platform == "win32":
        return True
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    return bool(poll.poll(0))


async def _read_posix_fd_line(stream: TextIO, fd: int, encoding: str) -> str:
    """Leave the terminal mode alone and never read ahead into another prompt."""
    raw = bytearray()
    while True:
        try:
            await anyio.wait_readable(fd)
        except OSError as ex:
            if ex.errno not in (errno.EINVAL, errno.EPERM):
                raise
            # Some selectors reject devices, such as /dev/tty on macOS, where
            # a read can block, and /dev/null, where it cannot.
            return await _threaded_stdin.read_line(stream, fd, encoding, eof_delay=0)
        if not _posix_fd_ready(fd):
            continue
        try:
            chunk = os.read(fd, 1)
        except BlockingIOError:
            continue
        if not chunk:
            if raw:
                break
            raise EOFError("EOF when reading a line")
        if chunk == b"\n":
            break
        raw.extend(chunk)
    return _decode_line(raw, encoding)


_WAIT_SLICE = 0.5

_T = TypeVar("_T")


async def _wait_for_read(pending: Future[_T]) -> _T:
    """Wait for a daemon thread's read without tying up an AnyIO worker.

    AnyIO's workers are not daemon threads, so one blocked for good would keep
    the process from exiting. A cancelled wait releases its worker within one
    wait slice.
    """
    wait = partial(pending.result, timeout=_WAIT_SLICE)
    while True:
        try:
            return await anyio.to_thread.run_sync(wait, abandon_on_cancel=True)
        except TimeoutError:
            if pending.done():
                return pending.result()


class _StreamKey(NamedTuple):
    """Identifies a stream, as a new one can reuse a closed one's descriptor."""

    ref: weakref.ref[TextIO] | int
    fd: int | None


def _stream_key(stream: TextIO, fd: int | None) -> _StreamKey:
    try:
        return _StreamKey(weakref.ref(stream), fd)
    except TypeError:
        return _StreamKey(id(stream), fd)


class _ThreadedStdinReader:
    """Share one blocking stdin read across cancelled prompts.

    Only the daemon thread blocks indefinitely. The next prompt can reuse a
    read that is still pending after its waiter was cancelled.
    """

    def __init__(self) -> None:
        self._key: _StreamKey | None = None
        self._pending: Future[bytes] | None = None
        self._buffer = bytearray()
        self._orphaned = False

    async def read_line(
        self, stream: TextIO, fd: int, encoding: str, eof_delay: float
    ) -> str:
        self._begin_line(stream, fd)
        while b"\n" not in self._buffer:
            try:
                chunk = await self._read_next(fd)
            except anyio.get_cancelled_exc_class():
                self._orphaned = True
                raise
            if not chunk:
                if self._buffer:
                    break
                if eof_delay > 0:
                    await anyio.sleep(eof_delay)
                raise EOFError("EOF when reading a line")
            self._buffer.extend(chunk)
        return self._take_line(encoding)

    def read_line_sync(
        self, stream: TextIO, fd: int, encoding: str, eof_delay: float
    ) -> str:
        """Read a line as `read_line` does, for a prompt that blocks its thread."""
        self._begin_line(stream, fd)
        while b"\n" not in self._buffer:
            try:
                chunk = self._read_next_sync(fd)
                if not chunk and not self._buffer:
                    time.sleep(eof_delay)
            except KeyboardInterrupt:
                self._orphaned = True
                raise
            if not chunk:
                if self._buffer:
                    break
                raise EOFError("EOF when reading a line")
            self._buffer.extend(chunk)
        return self._take_line(encoding)

    def has_input(self, stream: TextIO, fd: int) -> bool:
        """Whether a read of `stream` is pending or has input left over."""
        return self._key == _stream_key(stream, fd) and (
            self._pending is not None or len(self._buffer) > 0
        )

    def _begin_line(self, stream: TextIO, fd: int) -> None:
        """Drop input for another stream or typed for a withdrawn prompt."""
        key = _stream_key(stream, fd)
        if self._key != key:
            self._key = key
            self._pending = None
            self._buffer.clear()
            self._orphaned = False
        if self._orphaned:
            self._buffer.clear()
            if self._pending is not None and self._pending.done():
                self._pending = None
            self._orphaned = False

    def _take_line(self, encoding: str) -> str:
        line, _, self._buffer = self._buffer.partition(b"\n")
        return _decode_line(line, encoding)

    def _pending_read(self, fd: int) -> Future[bytes]:
        if self._pending is None:
            self._pending = Future()
            Thread(target=self._read, args=(fd, self._pending), daemon=True).start()
        return self._pending

    def _release_read(self, pending: Future[bytes]) -> None:
        if pending.done() and self._pending is pending:
            self._pending = None

    async def _read_next(self, fd: int) -> bytes:
        pending = self._pending_read(fd)
        try:
            return await _wait_for_read(pending)
        finally:
            self._release_read(pending)

    def _read_next_sync(self, fd: int) -> bytes:
        pending = self._pending_read(fd)
        try:
            while True:
                try:
                    # Windows only delivers Ctrl+C between waits.
                    return pending.result(timeout=_WAIT_SLICE)
                except TimeoutError:
                    if pending.done():
                        return pending.result()
        finally:
            self._release_read(pending)

    def _read(self, fd: int, pending: Future[bytes]) -> None:
        try:
            # A read for a stream that was since replaced must not go on
            # polling a descriptor that the new stream may have reused.
            while self._pending is pending:
                try:
                    pending.set_result(os.read(fd, 4096))
                    return
                except BlockingIOError:
                    _wait_nonblocking_fd(fd)
            pending.cancel()
        except BaseException as ex:
            pending.set_exception(ex)


def _wait_nonblocking_fd(fd: int) -> None:
    """Block a reader thread briefly, or until a non-blocking descriptor is ready."""
    if sys.platform != "win32":
        try:
            select.select([fd], [], [], 0.05)
            return
        except (OSError, ValueError):
            pass
    time.sleep(0.05)


class _ThreadedTextReader:
    """Share one blocking read of a stream without a descriptor, as for stdin.

    A line that arrives after its prompt was withdrawn and before the next one
    opens is discarded.
    """

    def __init__(self) -> None:
        self._key: _StreamKey | None = None
        self._pending: Future[str] | None = None
        self._orphaned = False

    async def read_line(self, stream: TextIO) -> str:
        key = _stream_key(stream, None)
        stale = self._orphaned and self._pending is not None and self._pending.done()
        if self._key != key or stale:
            self._key = key
            self._pending = None
        self._orphaned = False

        if self._pending is None:
            self._pending = Future()
            Thread(target=self._read, args=(stream, self._pending), daemon=True).start()
        pending = self._pending
        try:
            line = await _wait_for_read(pending)
        except anyio.get_cancelled_exc_class():
            self._orphaned = True
            raise
        finally:
            if pending.done() and self._pending is pending:
                self._pending = None
        return _text_line(line)

    @staticmethod
    def _read(stream: TextIO, pending: Future[str]) -> None:
        try:
            pending.set_result(stream.readline())
        except BaseException as ex:
            pending.set_exception(ex)


_threaded_stdin = _ThreadedStdinReader()
_threaded_text = _ThreadedTextReader()


class _StdinLines:
    """Read stdin for a Rich prompt without taking input from another prompt.

    `input()` would read ahead on a pipe, past the line it returns, and would
    compete with a threaded read that a withdrawn prompt left pending. As with
    `input()`, a line comes without its newline, and `EOFError` marks the end.
    """

    def __init__(self, stream: TextIO, fd: int, threaded: bool) -> None:
        self._stream = stream
        self._fd = fd
        self._threaded = threaded

    def readline(self) -> str:
        encoding = _stream_encoding(self._stream)
        if self._threaded:
            return _threaded_stdin.read_line_sync(
                self._stream,
                self._fd,
                encoding,
                eof_delay=_WINDOWS_EOF_DELAY if is_windows() else 0,
            )
        return _read_posix_fd_line_sync(self._fd, encoding)


def _read_posix_fd_line_sync(fd: int, encoding: str) -> str:
    raw = bytearray()
    while True:
        try:
            chunk = os.read(fd, 1)
        except BlockingIOError:
            _wait_nonblocking_fd(fd)
            continue
        if not chunk and not raw:
            raise EOFError("EOF when reading a line")
        if chunk in (b"", b"\n"):
            return _decode_line(raw, encoding)
        raw.extend(chunk)


def blocking_prompt_stream() -> TextIO | None:
    """Stream for a blocking Rich prompt to read, or `None` to use `input()`.

    `input()` keeps line editing on a terminal, and reads a regular file
    through the same buffer as `console_approval`.
    """
    stream = sys.stdin
    if stream is None or running_in_notebook():
        return None
    fd = _stream_fd(stream)
    if fd is None:
        return None
    threaded = _threaded_stdin.has_input(stream, fd)
    if not threaded:
        if os.isatty(fd) or stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        threaded = is_windows()
    # Rich only calls `readline()` on the stream.
    return cast(TextIO, _StdinLines(stream, fd, threaded))
