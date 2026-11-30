import os
from contextlib import contextmanager
from contextvars import ContextVar
from logging import getLogger
from typing import Iterator, Literal, NamedTuple

from inspect_ai._util._async import configured_async_backend
from inspect_ai._util.constants import DEFAULT_DISPLAY
from inspect_ai._util.thread import is_main_thread

logger = getLogger(__name__)

DisplayType = Literal["full", "conversation", "rich", "plain", "log", "none"]
"""Console display type."""


_display_type: DisplayType | None = None

# inside an eval(), eval_async(), eval_retry() or eval_set() call
_display_type_scope_active: ContextVar[bool] = ContextVar(
    "display_type_scope_active", default=False
)


def init_display_type(display: str | None = None) -> DisplayType:
    resolved = _resolve_display_type(display)
    return _change_display_type(
        resolved.display_type, resolved.name, resolved.requested
    )


class _ResolvedDisplay(NamedTuple):
    name: str
    """The display type asked for, or the configured default."""

    requested: str
    """The display type asked for, after the trio throttle."""

    display_type: DisplayType
    """The display type to use."""


def _resolve_display_type(
    display: str | None, background_throttle: bool = True
) -> _ResolvedDisplay:
    display = (
        display or os.environ.get("INSPECT_DISPLAY", DEFAULT_DISPLAY).lower().strip()
    )
    display_name = display

    # if trio is configured as the backend then throttle down to "rich"
    # (as textual uses asyncio directly so is not compatible with trio)
    if configured_async_backend() == "trio" and display == "full":
        display = "rich"

    requested = display

    # if we are on a background thread then throttle down to "plain"
    # ("full" requires textual which cannot run in a background thread
    # b/c it calls the Python signal function; "rich" assumes exclusive
    # display access which may not be the case for threads)
    if display in ["full", "rich"] and not is_main_thread() and background_throttle:
        display = "plain"

    new_display_type: DisplayType
    match display:
        case "full" | "conversation" | "rich" | "plain" | "log" | "none":
            new_display_type = display
        case _:
            logger.warning(
                f"Unknown display type '{display}' (setting display to 'full')"
            )
            new_display_type = "full"

    return _ResolvedDisplay(display_name, requested, new_display_type)


def change_display_type(new_display_type: DisplayType) -> DisplayType:
    """Change to a display type, unless the display in use keeps its own.

    For a display built for another type than the current one (e.g. after an
    eval call restored the type it found).
    """
    return _change_display_type(new_display_type, new_display_type, new_display_type)


def _change_display_type(
    new_display_type: DisplayType, display_name: str, requested: str
) -> DisplayType:
    global _display_type
    from inspect_ai._display.core.active import (
        active_display_type,
        clear_active_display,
    )

    # the type the active display was built for, else the type only queried
    current = active_display_type() or _display_type
    if current is not None and new_display_type != current:
        from inspect_ai._display.core.rich import rich_console_in_use
        from inspect_ai._eval import eval as eval_module

        # a running eval, or a built display while the console has a live
        # display (e.g. progress for score() or a log conversion on another
        # thread) or the alternate screen open, keeps the display and the type
        # it is rendering with (a type that was only queried has no display)
        in_use = active_display_type() is not None and rich_console_in_use()
        if eval_module._eval_async_running or in_use:
            # a request for the current type that only differs because of the
            # background thread throttle (e.g. score() with no display called
            # from a scorer on a worker thread) isn't a change
            if requested != current:
                logger.warning(
                    f"Ignoring display type '{display_name}' while the "
                    f"'{current}' display is in use."
                )
            _display_type = current
            return _display_type

        # the active display was built for the previous type (e.g. by an
        # earlier eval() in this process), so drop it to be rebuilt
        clear_active_display()

    _display_type = new_display_type
    return _display_type


@contextmanager
def display_type_scope() -> Iterator[None]:
    """Restore the display type when an eval call returns.

    The display type that eval(), eval_async(), eval_retry() or eval_set()
    sets from `display`, `trace` or (eval_async()) "plain" then applies only
    to that call, not to later calls in the process. If no display type was
    set, the configured default (`INSPECT_DISPLAY`) is set, so a later
    implicit choice (e.g. score_async()'s "plain") doesn't replace it. The
    display built for the call's type is replaced when a display is next
    needed.

    A call made while another eval is running (which it then refuses) leaves
    the display type to the running eval.
    """
    global _display_type
    from inspect_ai._eval import eval as eval_module

    restore = not eval_module._eval_async_running
    previous = _display_type
    token = _display_type_scope_active.set(True)
    try:
        yield
    finally:
        _display_type_scope_active.reset(token)
        if restore:
            _display_type = (
                previous
                if previous is not None
                # the process default, also when the call ran on a worker thread
                else _resolve_display_type(None, background_throttle=False).display_type
            )


def display_type_scope_active() -> bool:
    """Is this inside an eval(), eval_async(), eval_retry() or eval_set() call?"""
    return _display_type_scope_active.get()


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
