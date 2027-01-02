import re
import sys
from asyncio import CancelledError
from importlib.metadata import version
from types import TracebackType
from typing import Callable, cast

from pydantic import BaseModel
from rich import get_console, print
from rich.console import RenderableType


class EvalError(BaseModel):
    """Eval error details."""

    message: str
    """Error message."""

    traceback: str
    """Error traceback."""

    traceback_ansi: str
    """Error traceback with ANSI color codes."""


# Backend cancellation exceptions are recorded as their repr, e.g.
# "CancelledError('Cancelled via cancel scope ...')" (asyncio) or
# "Cancelled()" (trio). A sample cancelled because a sibling failed or the
# eval was torn down for a retry isn't a genuine error.
_CANCELLED_EXC_NAMES = ("CancelledError", "Cancelled")


def is_cancellation_message(message: str | None) -> bool:
    """Whether an error message is a backend cancellation exception repr."""
    return message is not None and any(
        message.startswith(f"{name}(") for name in _CANCELLED_EXC_NAMES
    )


def pip_dependency_error(feature: str, dependencies: list[str]) -> Exception:
    return PrerequisiteError(
        f"[bold]ERROR[/bold]: {feature} requires optional dependencies. "
        f"Install with:\n\n[bold]pip install {' '.join(dependencies)}[/bold]"
    )


def module_version_error(
    feature: str, package: str, required_version: str
) -> Exception:
    return PrerequisiteError(
        f"ERROR: {feature} requires at least version {required_version} of package {package} "
        f"(you have version {version(package)} installed).\n\n"
        f"Upgrade with: pip install --upgrade {package}"
    )


def module_max_version_error(feature: str, package: str, max_version: str) -> Exception:
    return PrerequisiteError(
        f"[bold]ERROR[/bold]: {feature} supports only version {max_version} and earlier of package {package} "
        f"(you have version {version(package)} installed).\n\n"
        f"Install the older version with with:\n\n[bold]pip install {package}=={max_version}[/bold]"
    )


def _error_code_status_parts(ex: BaseException) -> list[str]:
    parts: list[str] = []
    for attr in ("status_code", "code", "status"):
        value = getattr(ex, attr, None)
        value = getattr(value, "value", value)
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            continue
        text = str(value).strip()
        if text and text not in parts:
            parts.append(text)
    return parts


def _with_code_status(ex: BaseException, text: str) -> str:
    missing = [
        part
        for part in _error_code_status_parts(ex)
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(part)}(?![A-Za-z0-9_])", text)
    ]
    if not missing:
        return text
    return f"{' '.join(missing)}: {text}"


def exception_message(ex: BaseException) -> str:
    """Message for an exception, unwrapping tenacity's ``RetryError``.

    When retries exhaust, the recorded error is the ``RetryError`` wrapper,
    whose repr (``RetryError(<Future ... raised ClientError>)``) hides the
    provider error that actually failed the call. Report the underlying
    exception instead, mirroring ``_retry_exception`` in ``_util/retry.py``.
    Nested retry layers can wrap a ``RetryError`` in another, so unwrap
    until a non-``RetryError`` remains. A ``RetryError`` with no cause
    falls back to its final failed attempt, then to its own repr.

    Provider SDKs may carry the explanation in ``message`` with the code
    and status as separate attributes (e.g. Google's ``429`` /
    ``RESOURCE_EXHAUSTED``), and that message may be missing or blank.
    For an exhausted retry, preserve the code and status alongside the
    explanation and never return empty text: a missing message otherwise
    fails saved-error validation and drops the failed sample from
    ``score_on_error`` scoring. Formatting for ordinary exceptions with
    a message, or with no provider attributes, is unchanged.
    """
    from tenacity import RetryError

    unwrapped = False
    seen: set[int] = set()
    while isinstance(ex, RetryError) and id(ex) not in seen:
        seen.add(id(ex))
        cause = ex.__cause__
        if cause is None and ex.last_attempt.done() and not ex.last_attempt.cancelled():
            cause = ex.last_attempt.exception()
        if cause is None:
            break
        ex = cause
        unwrapped = True

    if isinstance(ex, RetryError):
        return repr(ex)

    message = getattr(ex, "message", None)
    if isinstance(message, str) and message.strip():
        return _with_code_status(ex, message) if unwrapped else message
    if message is not None and not isinstance(message, str):
        if not unwrapped:
            # e.g. PrerequisiteError's rich renderable; preserve as before.
            return cast(str, message)
        if str(message).strip():
            return _with_code_status(ex, str(message))
    if not hasattr(ex, "message") and not (
        unwrapped and (_error_code_status_parts(ex) or getattr(ex, "details", None))
    ):
        # Ordinary exception with no provider message attribute: keep the
        # historical repr formatting exactly.
        return repr(ex)

    # Missing or blank provider message. The exception's own text usually
    # still carries the code, status, and details (Google's ClientError
    # stringifies all three, including quota details); use it, adding any
    # code/status it omits. Fall back to the repr so the result is never
    # empty.
    text = str(ex).strip()
    if text:
        return _with_code_status(ex, text) if unwrapped else text
    parts = _error_code_status_parts(ex)
    details = getattr(ex, "details", None)
    if parts:
        suffix = f": {details}" if details else f": {type(ex).__name__}"
        return f"{' '.join(parts)}{suffix}"
    if details:
        return f"{type(ex).__name__}: {details}"
    return repr(ex)


class PrerequisiteError(Exception):
    def __init__(self, message: RenderableType, *, markup: bool = True) -> None:
        """An error the CLI reports with its message alone, without a traceback.

        Args:
            message: The message to print.
            markup: Whether the CLI reads `message` as Rich markup and emoji
                codes. Pass `False` for text that must print as written: the
                CLI then prints it without markup, emoji, highlighting or
                wrapping.
        """
        self.message = message
        self.markup = markup


class SilentException(Exception):
    pass


class WriteConflictError(Exception):
    """Exception raised when a conditional write fails due to concurrent modification.

    This error occurs when attempting to write to a log file that has been
    modified by another process since it was last read, indicating a race
    condition between concurrent evaluation runs.
    """


def exception_hook() -> Callable[..., None]:
    sys_handler = sys.excepthook

    def handler(
        exception_type: type[BaseException],
        exception: BaseException,
        traceback: TracebackType,
    ) -> None:
        if isinstance(exception, PrerequisiteError):
            if get_console().quiet:
                sys.stderr.write(f"\n{exception.message}\n\n")
            elif exception.markup:
                print(f"\n{exception.message}\n")
            else:
                get_console().out(f"\n{exception.message}\n", highlight=False)
        elif isinstance(exception, (CancelledError, KeyboardInterrupt)):
            # User-initiated interruption (Ctrl-C → SIGINT, or an inner
            # CancelledError re-raised from the task group to preserve
            # structured concurrency). The per-task display panel
            # already printed a friendly "Task interrupted" footer; a
            # traceback here just confuses the user. Exit with the
            # conventional SIGINT code so shells / supervisors see the
            # interrupt for what it is.
            sys.exit(130)
        elif not isinstance(exception, SilentException):
            sys_handler(exception_type, exception, traceback)
        else:
            sys.exit(1)

    return handler


_exception_hook_set: bool = False


def set_exception_hook() -> None:
    global _exception_hook_set
    if not _exception_hook_set:
        sys.excepthook = exception_hook()
        _exception_hook_set = True
