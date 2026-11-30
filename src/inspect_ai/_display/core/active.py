import sys
from contextvars import ContextVar

import rich

from inspect_ai.util._display import DisplayType, change_display_type, display_type

from ..log.display import LogDisplay
from ..plain.display import PlainDisplay
from ..rich.display import RichDisplay
from ..textual.display import TextualDisplay
from .display import Display, TaskScreen
from .rich import rich_display_type_changed, rich_record_settings

_active_display: Display | None = None
_active_display_type: DisplayType | None = None


def active_display() -> Display | None:
    global _active_display
    return _active_display


def active_display_type() -> DisplayType | None:
    """The display type the active display was built for (if any)."""
    return _active_display_type if _active_display is not None else None


def clear_active_display() -> None:
    """Drop the active display and the console settings it applied."""
    global _active_display
    rich_display_type_changed(display_built=_active_display is not None)
    _active_display = None


def display() -> Display:
    global _active_display, _active_display_type
    # an eval call restores the display type when it returns, which leaves
    # the display it built for its own type
    if _active_display is not None and _active_display_type != display_type():
        change_display_type(display_type())
    if _active_display is None:
        _active_display_type = display_type()
        # for displays that don't set the console up (e.g. log, or full showing
        # only progress), so a display type change can detect settings again
        rich_record_settings()
        if display_type() == "plain":
            _active_display = PlainDisplay()
        elif (
            display_type() == "full"
            and sys.stdout.isatty()
            and not rich.get_console().is_jupyter
        ):
            _active_display = TextualDisplay()
        elif display_type() == "log":
            _active_display = LogDisplay()
        else:
            _active_display = RichDisplay()

    return _active_display


def task_screen() -> TaskScreen:
    screen = _active_task_screen.get(None)
    if screen is None:
        raise RuntimeError(
            "console input function called outside of running evaluation."
        )
    return screen


def init_task_screen(screen: TaskScreen) -> None:
    _active_task_screen.set(screen)


def clear_task_screen() -> None:
    _active_task_screen.set(None)


_active_task_screen: ContextVar[TaskScreen | None] = ContextVar(
    "task_screen", default=None
)
