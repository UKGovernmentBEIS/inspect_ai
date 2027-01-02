import os
from logging import getLogger
from typing import Literal

from inspect_ai._util._async import configured_async_backend
from inspect_ai._util.constants import DEFAULT_DISPLAY
from inspect_ai._util.thread import is_main_thread

logger = getLogger(__name__)

DisplayType = Literal["full", "conversation", "rich", "plain", "log", "none"]
"""Console display type."""


_display_type: DisplayType | None = None

# the display type the process was started with (the CLI's --display). An eval
# call that names no display uses it, else INSPECT_DISPLAY.
_process_display_type: str | None = None


def init_process_display_type(display: str) -> DisplayType:
    """Set the display type for the process (e.g. from the CLI's --display)."""
    global _process_display_type
    _process_display_type = display
    return init_display_type(display)


def init_call_display_type(display: str | None) -> DisplayType:
    """Set the display type for one eval call.

    Uses `display`, else the process's display type (the CLI's --display, else
    INSPECT_DISPLAY), not the type an earlier call chose.
    """
    return init_display_type(display or _process_display_type)


def init_display_type(display: str | None = None) -> DisplayType:
    global _display_type
    display = (
        display or os.environ.get("INSPECT_DISPLAY", DEFAULT_DISPLAY).lower().strip()
    )
    display_name = display

    # an unknown type falls back to "full" before the restrictions below
    new_display_type: DisplayType
    match display:
        case "full" | "conversation" | "rich" | "plain" | "log" | "none":
            new_display_type = display
        case _:
            logger.warning(
                f"Unknown display type '{display}' (setting display to 'full')"
            )
            new_display_type = "full"

    # if trio is configured as the backend then throttle down to "rich"
    # (as textual uses asyncio directly so is not compatible with trio)
    if configured_async_backend() == "trio" and new_display_type == "full":
        new_display_type = "rich"

    requested = new_display_type

    # if we are on a background thread then throttle down to "plain"
    # ("full" requires textual which cannot run in a background thread
    # b/c it calls the Python signal function; "rich" assumes exclusive
    # display access which may not be the case for threads)
    if new_display_type in ["full", "rich"] and not is_main_thread():
        new_display_type = "plain"

    if _display_type is not None and new_display_type != _display_type:
        from inspect_ai._display.core.active import (
            active_display,
            clear_active_display,
        )
        from inspect_ai._display.core.rich import rich_console_in_use
        from inspect_ai._eval import eval as eval_module

        # a running eval, or a built display while the console has a live
        # display (e.g. progress for score() or a log conversion on another
        # thread) or the alternate screen open, keeps the display and the type
        # it is rendering with (a type that was only queried has no display)
        in_use = active_display() is not None and rich_console_in_use()
        if eval_module._eval_async_running or in_use:
            # a request for the current type that only differs because of the
            # background thread throttle (e.g. score() with no display called
            # from a scorer on a worker thread) isn't a change
            if requested != _display_type:
                logger.warning(
                    f"Ignoring display type '{display_name}' while the "
                    f"'{_display_type}' display is in use."
                )
            return _display_type

        # the active display was built for the previous type (e.g. by an
        # earlier eval() in this process), so drop it to be rebuilt
        clear_active_display()

    _display_type = new_display_type
    return _display_type


def display_type() -> DisplayType:
    """Get the current console display type.

    Returns:
       DisplayType: Display type.
    """
    global _display_type
    if _display_type:
        return _display_type
    else:
        return init_display_type()


def display_type_plain() -> bool:
    """Does the current display type prefer plain text?

    Returns:
       bool: True if the display type is "plain" or "log".
    """
    return display_type() in ["plain", "log"]


def display_type_initialized() -> bool:
    global _display_type
    return _display_type is not None


def display_counter(caption: str, value: str) -> None:
    """Display a counter in the UI.

    Args:
        caption: The counter's caption e.g. "HTTP rate limits".
        value: The counter's value e.g. "42".
    """
    from inspect_ai._display.core.active import display

    display().display_counter(caption, value)
