import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

import rich
from rich.console import Console, ConsoleOptions, RenderResult
from rich.segment import Segment
from rich.syntax import Syntax
from typing_extensions import override

from inspect_ai._util.platform import is_running_in_jupyterlab, is_running_in_vscode
from inspect_ai._util.transcript import transcript_code_theme
from inspect_ai.util._display import DisplayType, display_type, display_type_plain


def is_vscode_notebook(console: Console) -> bool:
    return console.is_jupyter and is_running_in_vscode()


def rich_no_color(plain: bool) -> bool:
    return plain or not is_running_in_vscode() or is_running_in_jupyterlab()


_DISPLAY_SETTINGS = (
    "no_color",
    "quiet",
    "is_interactive",
    "_force_terminal",
    "_color_system",
    "_width",
    "_height",
)
"""Global console attributes that rich_initialise changes for a display type."""


@dataclass
class _ConsoleSettings:
    console_state: dict[str, Any]
    """The console's `__dict__`, which `rich.reconfigure()` replaces."""

    before: dict[str, Any]
    """Display settings before rich_initialise changed them."""

    applied: dict[str, Any]
    """Display settings as rich_initialise last left them."""

    detected: frozenset[str]
    """Settings in `before` that the console detected for its output."""


_console_settings: _ConsoleSettings | None = None

_reconfigure_in_place = False
"""Whether rich_initialise sets display settings on the existing console.

Set by a display type change after a display was built. Replacing the console
there (as `rich.reconfigure()` does) would also drop console state from after
that display started, such as an open theme, capture
or live display, a recording, or options set by the user between evals. A
process without such a change is unaffected.
"""


def _display_settings(console: Console) -> dict[str, Any]:
    return {name: getattr(console, name) for name in _DISPLAY_SETTINGS}


_DETECTED_SETTINGS = ("_color_system", "is_interactive")
"""Display settings the console detects for its output, unless set explicitly."""


def _detected_names(console: Console, settings: dict[str, Any]) -> frozenset[str]:
    """Names of the settings in `settings` that match detection for the output."""
    detected = _detected_settings(console)
    return frozenset(
        name for name, value in detected.items() if settings[name] == value
    )


def rich_record_settings() -> None:
    """Record the console's display settings as they are.

    As rich_initialise does (and replaces), so that after a display type change
    from a display that never set the console up, settings the console had
    detected are detected again for its current output.
    """
    global _console_settings
    console = rich.get_console()
    settings = _display_settings(console)
    _console_settings = _ConsoleSettings(
        console.__dict__, settings, settings, _detected_names(console, settings)
    )


def _detected_settings(console: Console) -> dict[str, Any]:
    """The detected settings for the console's current output and options."""
    detected = Console(
        file=console._file,
        stderr=console.stderr,
        force_terminal=console._force_terminal,  # noqa: SLF001  # rich exposes the override only merged into is_terminal; passing that would pin a detected value as forced
        force_jupyter=console.is_jupyter,
        legacy_windows=console.legacy_windows,
        _environ=console._environ,
    )
    return {name: getattr(detected, name) for name in _DETECTED_SETTINGS}


def rich_initialise(
    display: DisplayType | None = None, plain: bool | None = None
) -> None:
    global _console_settings

    # default args
    display = display if display is not None else display_type()
    plain = plain if plain is not None else display_type_plain()
    size_kwargs = _dumb_terminal_size_kwargs()

    # undo an earlier call first (textual calls this for each eval), so the
    # snapshot holds the user's settings rather than ours
    rich_restore_defaults()
    console = rich.get_console()
    before = _display_settings(console)
    detected = _detected_names(console, before)

    # rich.reconfigure() (public) reinitializes the global console, which drops the render hooks
    # and live stack a Live or Progress registered before it entered Inspect; leaving that context
    # then pops from an empty list. Rich exposes no public API for either list, so the caller's
    # registrations are carried across the reconfigures here instead.
    caller_state = {
        name: list(state)
        for name in ("_render_hooks", "_live_stack")
        if (state := getattr(console, name, None))
    }

    # reflect ansi prefs
    if plain:
        _reconfigure(
            no_color=True,
            force_terminal=False,
            force_interactive=False,
            **size_kwargs,
        )
    elif rich_no_color(plain):
        _reconfigure(no_color=True, **size_kwargs)
    elif size_kwargs:
        _reconfigure(**size_kwargs)

    # reflect display == none
    if display == "none":
        _reconfigure(quiet=True)

    console = rich.get_console()
    _console_settings = _ConsoleSettings(
        console.__dict__, before, _display_settings(console), detected
    )

    # consistent markdown code bock background
    from rich.markdown import CodeBlock, Markdown

    class CustomCodeBlock(CodeBlock):
        @override
        def __rich_console__(
            self, console: Console, options: ConsoleOptions
        ) -> RenderResult:
            code = str(self.text).rstrip()
            syntax = Syntax(
                code,
                self.lexer_name,
                theme=transcript_code_theme(),
                word_wrap=True,
                background_color="#282c34",
                padding=0,
            )
            yield syntax

    Markdown.elements["fence"] = CustomCodeBlock
    Markdown.elements["code_block"] = CustomCodeBlock

    if caller_state:
        console = rich.get_console()
        for name, state in caller_state.items():
            entries = getattr(console, name, None)
            if isinstance(entries, list):
                entries[:] = state


def _reconfigure(**kwargs: Any) -> None:
    if _reconfigure_in_place:
        # the display settings rich.reconfigure() would give, detected for the
        # existing console's output and set on it
        console = rich.get_console()
        configured = Console(
            file=console._file,
            stderr=console.stderr,
            force_jupyter=console.is_jupyter,
            legacy_windows=console.legacy_windows,
            _environ=console._environ,
            **kwargs,
        )
        for name in _DISPLAY_SETTINGS:
            setattr(console, name, getattr(configured, name))
    else:
        rich.reconfigure(**kwargs)


def rich_display_type_changed(display_built: bool) -> None:
    """Prepare the console for a display rebuilt after a display type change.

    Args:
       display_built: Whether a display was built for the previous type (and
          not only the type queried, e.g. by `get_model().generate()`).
    """
    global _reconfigure_in_place
    if display_built:
        _reconfigure_in_place = True
    rich_restore_defaults()


def rich_restore_defaults() -> None:
    """Undo the global console display settings made by rich_initialise.

    rich_initialise only sets what the current display type needs, so settings
    for an earlier type (e.g. quiet for "none", or plain's terminal detection)
    would otherwise carry over to the next one. Settings changed since
    rich_initialise (e.g. by the user between evals) are left as they are, as
    is a console replaced by `rich.reconfigure()`. Settings the console had
    detected are detected again, as its output may have changed since (e.g.
    stdout redirected to a file).
    """
    global _console_settings
    console = rich.get_console()
    settings = _console_settings
    if settings and settings.console_state is console.__dict__:
        restore = [
            name
            for name in _DISPLAY_SETTINGS
            if getattr(console, name) == settings.applied[name]
        ]
        for name in restore:
            setattr(console, name, settings.before[name])
        detected = _detected_settings(console)
        for name in restore:
            if name in settings.detected:
                setattr(console, name, detected[name])
    _console_settings = None


def rich_console_in_use() -> bool:
    """Is a live display (e.g. progress or a status) or the alternate screen open?

    Changing the global console's display settings under either would change
    how it renders, or (for the alternate screen) stop it restoring the
    terminal when it closes.
    """
    console = rich.get_console()
    # rich >= 14.1 keeps a stack of live displays, earlier versions a single one
    live = bool(getattr(console, "_live_stack", None)) or (
        getattr(console, "_live", None) is not None
    )
    return live or console.is_alt_screen


def _dumb_terminal_size_kwargs() -> dict[str, int]:
    if os.environ.get("TERM") != "dumb":
        return {}

    columns = _positive_int_env("COLUMNS")
    if columns is None:
        return {}

    return {
        "width": columns,
        "height": _positive_int_env("LINES") or 25,
    }


def _positive_int_env(name: str) -> int | None:
    try:
        value = int(os.environ[name])
    except (KeyError, ValueError):
        return None
    return value if value > 0 else None


@dataclass
class RichTheme:
    meta: str = "blue"
    light: str = "bright_black"
    metric: str = "green"
    link: str = "blue"
    success: str = "green"
    error: str = "red"
    warning: str = "orange3"


def rich_theme() -> RichTheme:
    global _theme
    if _theme is None:
        _theme = RichTheme()
    return _theme


_theme: RichTheme | None = None


_capture_suspend_depth = 0
"""Input screens open with a caller's capture suspended.

They can overlap and close in any order, all on the event loop's thread.
"""

_suspended_capture: tuple[list[Segment], int] = ([], 0)
"""The caller's pending output and capture depth, while suspended."""


@contextmanager
def input_screen_capture_suspended(console: Console) -> Iterator[None]:
    """Show an input screen inside a caller's `console.capture()`.

    Only after a display type change, when the console (with a capture opened
    before the change) is kept rather than replaced, so the capture would hide
    the screen's prompt. Output the capture holds is set aside for the screen
    and restored after it, or after the last of several screens that overlap.
    Without a change, a capture behaves as before.
    """
    global _capture_suspend_depth, _suspended_capture
    if not _reconfigure_in_place:
        yield
        return

    thread_locals = console._thread_locals  # noqa: SLF001  # rich has no public way to set aside a capture's pending output; without it the capture hides the input screen's prompt
    if _capture_suspend_depth == 0:
        _suspended_capture = (thread_locals.buffer, thread_locals.buffer_index)
        thread_locals.buffer, thread_locals.buffer_index = [], 0
    _capture_suspend_depth += 1
    try:
        yield
    finally:
        _capture_suspend_depth -= 1
        if _capture_suspend_depth == 0:
            thread_locals.buffer, thread_locals.buffer_index = _suspended_capture
            _suspended_capture = ([], 0)


@dataclass(eq=False)
class _ScreenRecording:
    buffer: list[Segment]
    """Records this input screen's output and input."""

    caller_record: bool
    """`console.record` to restore when the screen closes."""

    caller_buffer: list[Segment]
    """The console's record buffer to restore when the screen closes."""


_open_recordings: list[_ScreenRecording] = []
"""Recordings of the input screens that are open, oldest first.

An approval prompt yields to the event loop, so other screens can open and
close while it waits, in any order. Screens only run on the event loop's
thread, so this needs no lock.
"""


@contextmanager
def input_screen_recording(console: Console, record_event: bool) -> Iterator[None]:
    """Record an input screen's output and input, as an `InputEvent` if requested.

    After a display type change the console is kept with any recording the
    caller started, so the screen records to a buffer of its own and the
    caller's recording is restored afterwards, with the interaction added if
    it was on. Without a change, the screen records to the console's buffer
    and ends the recording, as before.

    A screen opened while another is open also records to a buffer of its own,
    and its interaction stays out of the other screen's event.
    """
    from inspect_ai.event._input import InputEvent
    from inspect_ai.log._transcript import transcript

    nested = len(_open_recordings) > 0
    isolate = _reconfigure_in_place or nested
    with console._record_buffer_lock:  # noqa: SLF001  # rich has no public way to swap the record buffer; the swap must hold rich's lock, or the screen's output mixes into the caller's recording
        caller_record, caller_buffer = console.record, console._record_buffer  # noqa: SLF001  # rich has no public way to swap the record buffer; the swap must hold rich's lock, or the screen's output mixes into the caller's recording
        screen = _ScreenRecording(
            [] if isolate else caller_buffer, caller_record, caller_buffer
        )
        console._record_buffer = screen.buffer  # noqa: SLF001  # rich has no public way to swap the record buffer; the swap must hold rich's lock, or the screen's output mixes into the caller's recording
    console.record = True
    _open_recordings.append(screen)
    try:
        yield
    finally:
        _open_recordings.remove(screen)
        with console._record_buffer_lock:  # noqa: SLF001  # rich has no public way to swap the record buffer; the swap must hold rich's lock, or the screen's output mixes into the caller's recording
            current, console._record_buffer = console._record_buffer, screen.buffer  # noqa: SLF001  # rich has no public way to swap the record buffer; the swap must hold rich's lock, or the screen's output mixes into the caller's recording
        input = console.export_text(clear=False, styles=False)
        input_ansi = console.export_text(clear=not isolate, styles=True)
        if not isolate:
            screen.caller_record = False

        with console._record_buffer_lock:  # noqa: SLF001  # rich has no public way to swap the record buffer; the swap must hold rich's lock, or the screen's output mixes into the caller's recording
            if caller_record and isolate and not nested:
                caller_buffer.extend(screen.buffer)
            # a screen opened over this one may still be open: it goes on
            # recording, and restores this one's caller when it closes
            above = next(
                (s for s in _open_recordings if s.caller_buffer is screen.buffer), None
            )
            if above is not None:
                above.caller_record = screen.caller_record
                above.caller_buffer = screen.caller_buffer
            else:
                current = screen.caller_buffer
                console.record = screen.caller_record
            console._record_buffer = current  # noqa: SLF001  # rich has no public way to swap the record buffer; the swap must hold rich's lock, or the screen's output mixes into the caller's recording
        if record_event:
            transcript()._event(InputEvent(input=input, input_ansi=input_ansi))


def record_console_line(console: Console, line: str) -> None:
    """Include a line of operator input in an active console recording."""
    if console.record:
        with console._record_buffer_lock:  # noqa: SLF001  # rich has no public way to append to the record buffer; without it typed input is missing from the recorded console text, and the append must hold rich's lock
            console._record_buffer.append(Segment(line))  # noqa: SLF001  # rich has no public way to append to the record buffer; without it typed input is missing from the recorded console text


_console_input: Callable[..., str] | None = None
"""The original `Console.input` while `record_console_input` has it patched."""

_console_input_recorders = 0


@contextmanager
def record_console_input() -> Iterator[None]:
    """Record `Console.input` answers while any of these contexts is open.

    Input screens can overlap, so the first one patches the method and the last
    one restores it. An answer is recorded once however many are open.
    """
    global _console_input, _console_input_recorders

    # monkey patch .input method to record inputs
    if _console_input is None:
        input_original = _console_input = Console.input

        def input_with_record(self: Console, *args: Any, **kwargs: Any) -> str:
            result = input_original(self, *args, **kwargs)
            record_console_line(self, result)
            return result

        Console.input = input_with_record  # type: ignore

    _console_input_recorders += 1
    try:
        yield
    finally:
        _console_input_recorders -= 1
        if _console_input_recorders == 0:
            Console.input = _console_input  # type: ignore
            _console_input = None
