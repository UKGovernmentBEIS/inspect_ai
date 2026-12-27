import io
import os
import sys

if os.name == "posix":
    # This makes Rich console input better if imported, but
    # raises a ModuleNotFound error on Windows, so posix only
    import readline  # noqa: F401
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Iterator, TextIO

import anyio
from anyio.lowlevel import RunVar
from rich.console import Console

_prompt_lock: RunVar[anyio.Lock] = RunVar("console_prompt_lock")


def _console_prompt_lock() -> anyio.Lock:
    """Lock that a built-in console prompt holds until it is answered or withdrawn."""
    lock = _prompt_lock.get(None)
    if lock is None:
        lock = anyio.Lock()
        _prompt_lock.set(lock)
    return lock


_tty_withdrawn = False
"""Whether a prompt was withdrawn since the last one opened.

An answer typed for the withdrawn prompt can still arrive, so the next prompt
discards terminal input that is waiting when it opens.
"""


@asynccontextmanager
async def _console_prompt() -> AsyncIterator[None]:
    """Hold the console for one built-in prompt, without a withdrawn one's input."""
    global _tty_withdrawn
    async with _console_prompt_lock():
        if _tty_withdrawn:
            _tty_withdrawn = False
            _flush_tty_input()
        yield


def _mark_console_prompt_withdrawn() -> None:
    """Discard input typed for the open prompt, now and when the next one opens."""
    global _tty_withdrawn
    _tty_withdrawn = True
    _flush_tty_input()


def _stream_fd(stream: TextIO) -> int | None:
    try:
        return stream.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return None


def _flush_tty_input() -> None:
    """Discard typed input that no prompt has read.

    Input on a pipe or in a file is scripted rather than typed, so it is kept.
    """
    if sys.platform == "win32" or sys.stdin is None:
        return
    import termios

    fd = _stream_fd(sys.stdin)
    if fd is None or not os.isatty(fd):
        return
    try:
        if os.tcgetpgrp(fd) != os.getpgrp():
            # The kernel would stop a background job that flushes its terminal.
            return
    except OSError:
        pass  # not our controlling terminal, so no job control applies
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except (OSError, termios.error):
        pass


@contextmanager
def input_screen(
    header: str | None = None,
    transient: bool | None = None,
    width: int | None = None,
    record_event: bool = True,
) -> Iterator[Console]:
    """Input screen for receiving user input.

    Context manager that clears the task display and provides a
    screen for receiving console input.

    Args:
      header (str | None): Header line to print above console
        content (defaults to printing no header)
      transient (bool): Return to task progress display after
        the user completes input (defaults to `True` for normal
        sessions and `False` when trace mode is enabled).
      width (int): Input screen width in characters (defaults to
        full width)
      record_event (bool): Emit an `InputEvent` to the transcript
        capturing the recorded console session (defaults to `True`).
        Set to `False` when the caller emits its own structured
        event for the interaction.

    Returns:
       Console to use for input.
    """
    from inspect_ai._display.core.active import task_screen

    with task_screen().input_screen(
        header=header, transient=transient, width=width, record_event=record_event
    ) as console:
        yield console
