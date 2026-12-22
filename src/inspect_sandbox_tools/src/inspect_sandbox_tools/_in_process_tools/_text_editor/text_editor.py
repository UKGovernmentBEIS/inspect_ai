"""Adapted from: https://github.com/anthropics/anthropic-quickstarts/blob/main/computer-use-demo/computer_use_demo/tools/edit.py"""

import json
import logging
import os
import re
import stat
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from difflib import SequenceMatcher
from itertools import chain, islice
from pathlib import Path
from typing import Literal

from inspect_sandbox_tools._in_process_tools._text_editor import _run
from inspect_sandbox_tools._in_process_tools._text_editor._run import (
    maybe_truncate,
    run,
)
from inspect_sandbox_tools._util.common_types import ToolException
from inspect_sandbox_tools._util.server_dir import (
    ensure_private_server_dir,
    open_private_binary,
)

_HISTORY_PARENT = Path("/tmp")
MAX_HISTORY_ENTRIES_PER_FILE = 10
SNIPPET_LINES: int = 4
TAB_SIZE = 8

logger = logging.getLogger(__name__)

HistoryEntryType = str | Literal[-1]
HistoryType = dict[Path, list[HistoryEntryType]]


async def view(path_str: str, view_range: list[int] | None = None) -> str:
    path = _validated_path(path_str, "view")
    if path.is_dir():
        path_str = str(path).rstrip("/") + "/"

        try:
            _, stdout, stderr = await run(
                ["find", path_str, "-maxdepth", "2", "-not", "-path", r"*/\.*"]
            )
        except TimeoutError:
            # TimeoutError is an OSError, but must retain its existing RPC failure.
            raise
        except OSError as exc:
            # Any other launch failure (find missing, not executable, not loadable,
            # or fork failing) is reported to the model, as the shell's stderr was.
            raise ToolException(
                f"Encountered error attempting to view {path}: {exc} "
                f"(PATH={_run.SYSTEM_PATH})"
            ) from exc

        if stderr:
            raise ToolException(
                f"Encountered error attempting to view {path}: '{stderr}'"
            )

        stdout = "\n".join(
            os.path.normpath(line) for line in stdout.strip().split("\n")
        )
        return f"Here are the files and directories up to 2 levels deep in {path}, excluding hidden items:\n{stdout}\n"

    file_content = _normalize_newlines(_read_file(path))
    init_line = 1
    if view_range:
        if len(view_range) != 2 or not all(isinstance(i, int) for i in view_range):
            raise ToolException(
                "Invalid `view_range`. It should be a list of two integers."
            )
        file_lines = file_content.split("\n")
        n_lines_file = len(file_lines)
        init_line, final_line = view_range
        if init_line < 1 or init_line > n_lines_file:
            raise ToolException(
                f"Invalid `view_range`: {view_range}. Its first element `{init_line}` should be within the range of lines of the file: {[1, n_lines_file]}"
            )
        if final_line > n_lines_file:
            # Final line was too big - just show to EOF
            final_line = -1
        if final_line != -1 and final_line < init_line:
            raise ToolException(
                f"Invalid `view_range`: {view_range}. Its second element `{final_line}` should be larger or equal than its first `{init_line}`"
            )

        if final_line == -1:
            file_content = "\n".join(file_lines[init_line - 1 :])
        else:
            file_content = "\n".join(file_lines[init_line - 1 : final_line])

    return _make_output(file_content, str(path), init_line=init_line)


async def create(path_str: str, file_text: str) -> str:
    path = _validated_path(path_str, "create")
    history = _load_history()
    _write_file(path, file_text)
    _add_history_entry(path, -1, history)
    return f"File created successfully at: {path}"


async def str_replace(path_str: str, old_str: str, new_str: str | None = None) -> str:
    if not old_str:
        raise ToolException(
            "str_replace: The `old_str` parameter cannot be empty. Consider using the `insert` command instead."
        )
    path = _validated_path(path_str, "str_replace")
    file_content = _read_file(path)
    lines, endings = _split_lines(file_content)
    new_str = new_str if new_str is not None else ""

    # Match the text as written, or else as `view` displays it: `view` shows tabs
    # as spaces, so spaces in `old_str` may stand for tabs, and spaces that match
    # both a tab and literal spaces are ambiguous.
    text = "\n".join(lines)
    target = _normalize_newlines(old_str)
    displayed_text = text.expandtabs(TAB_SIZE)
    # A model that matched the file's tabs knows them, so its whitespace is deliberate
    literal = "\t" in target and target in text
    if not literal and (target not in text or displayed_text.count(target) > 1):
        text = displayed_text
        if "\t" in target:
            # The tabs in `old_str` are not the file's, so don't trust `new_str`'s
            target = target.expandtabs(TAB_SIZE)
            new_str = new_str.expandtabs(TAB_SIZE)

    # Check if old_str is unique in the file
    occurrences = text.count(target)
    if occurrences == 0:
        raise ToolException(
            f"No replacement was performed, old_str `{old_str}` did not appear verbatim in {path}."
        )
    elif occurrences > 1:
        matching_lines = [
            idx + 1 for idx, line in enumerate(text.split("\n")) if target in line
        ]
        raise ToolException(
            f"No replacement was performed. Multiple occurrences of old_str `{old_str}` in lines {matching_lines}. Please ensure it is unique"
        )

    # Replace the lines that contain old_str
    start = text.index(target)
    end = start + len(target)
    first_line = text.count("\n", 0, start)
    last_line = first_line + target.count("\n")
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line_end = line_end if line_end != -1 else len(text)
    new_lines = _replace_lines(
        lines,
        endings,
        first_line,
        last_line + 1,
        text[line_start:start] + new_str + text[end:line_end],
        literal,
    )

    # Write the new content to the file
    history = _load_history()
    _write_file(path, _join_lines(lines, endings))

    # Save the content to history
    _add_history_entry(path, file_content, history)

    # Create a snippet of the edited section
    start_line = max(0, first_line - SNIPPET_LINES)
    snippet = "\n".join(lines[start_line : first_line + new_lines + SNIPPET_LINES])

    # Prepare the success message
    success_msg = f"The file {path} has been edited. "
    success_msg += _make_output(snippet, f"a snippet of {path}", start_line + 1)
    success_msg += "Review the changes and make sure they are as expected. Edit the file again if necessary."

    return success_msg


async def insert(path_str: str, insert_line: int, new_str: str) -> str:
    path = _validated_path(path_str, "insert")
    file_text = _read_file(path)
    lines, endings = _split_lines(file_text)
    n_lines_file = len(lines)

    if insert_line < 0 or insert_line > n_lines_file:
        raise ToolException(
            f"Invalid `insert_line` parameter: {insert_line}. It should be within the range of lines of the file: {[0, n_lines_file]}"
        )

    new_lines = _replace_lines(lines, endings, insert_line, insert_line, new_str)
    snippet = "\n".join(
        lines[
            max(0, insert_line - SNIPPET_LINES) : insert_line
            + new_lines
            + SNIPPET_LINES
        ]
    )

    history = _load_history()
    _write_file(path, _join_lines(lines, endings))
    _add_history_entry(path, file_text, history)

    success_msg = f"The file {path} has been edited. "
    success_msg += _make_output(
        snippet,
        "a snippet of the edited file",
        max(1, insert_line - SNIPPET_LINES + 1),
    )
    success_msg += "Review the changes and make sure they are as expected (correct indentation, no duplicate lines, etc). Edit the file again if necessary."
    return success_msg


async def undo_edit(path_str: str) -> str:
    path = _validated_path(path_str, "undo_edit")
    history = _load_history()
    entries = history.get(path)
    if not entries:
        raise ToolException(
            f"No edit history found for {path}. The text editor only retains the last {MAX_HISTORY_ENTRIES_PER_FILE} edits per file."
        )
    entry = entries.pop()
    _save_history(history)

    match entry:
        case -1:
            path.unlink()
            return f"File deleted at: {path}"
        case old_text:
            _write_file(path, old_text)
            return f"Last edit to {path} undone successfully. {_make_output(old_text, str(path))}"


def _validated_path(path_str: str, command: str) -> Path:
    """Check that the path/command combination is valid."""
    try:
        path = Path(path_str).resolve()

        # Check if path exists
        if not path.exists() and command != "create":
            raise ToolException(
                f"The path {path} does not exist. Please provide a valid path."
            )
        if path.exists() and command == "create":
            raise ToolException(
                f"File already exists at: {path}. Cannot overwrite files using command `create`."
            )
        # Check if the path points to a directory
        if path.is_dir():
            if command != "view":
                raise ToolException(
                    f"The path {path} is a directory and only the `view` command can be used on directories"
                )
        return path
    except (OSError, ValueError) as e:
        raise ToolException(f"Invalid path {path_str!r}: {e}") from None


def _read_file(path: Path) -> str:
    """Read the content of a file from a given path; raise a ToolError if an error occurs."""
    try:
        # newline="" keeps CRLF line endings, which are otherwise read as LF
        with open(path, newline="") as f:
            return f.read()
    except Exception as e:
        raise ToolException(f"Ran into {e} while trying to read {path}") from None


def _write_file(path: Path, file: str) -> None:
    """Write the content of a file to a given path; raise a ToolError if an error occurs."""
    try:
        with open(path, "w", newline="") as f:
            f.write(file)
    except Exception as e:
        raise ToolException(f"Ran into {e} while trying to write to {path}") from None


def _split_lines(text: str) -> tuple[list[str], list[str]]:
    """Split text into its lines and the line ending of each ("" for the last)."""
    parts = re.split(r"(\r\n|\r|\n)", text)
    return parts[::2], [*parts[1::2], ""]


def _join_lines(lines: list[str], endings: list[str]) -> str:
    return "".join(chain.from_iterable(zip(lines, endings, strict=True)))


def _normalize_newlines(text: str) -> str:
    return "\n".join(_split_lines(text)[0])


def _replace_lines(
    lines: list[str],
    endings: list[str],
    first: int,
    last: int,
    new_text: str,
    literal: bool = False,
) -> int:
    """Replace `lines[first:last]` in place, keeping the file's whitespace style.

    The model sees tabs as spaces and every line ending as LF, so text it left
    unchanged keeps the file's own tabs and line endings, and new lines follow the
    indentation and line endings around them. Tabs in `new_text` are kept, and with
    `literal` so are its spaces.

    Returns:
        The number of lines that replaced them.
    """
    newline = Counter(filter(None, endings)).most_common(1)
    default_ending = newline[0][0] if newline else "\n"
    old_lines, old_endings = lines[first:last], endings[first:last]
    new_lines, new_endings = _split_lines(new_text)
    use_tabs = _is_tab_indented(lines, first, last)

    pairs = _pair(
        [line.expandtabs(TAB_SIZE) for line in old_lines],
        [line.expandtabs(TAB_SIZE) for line in new_lines],
    )
    for j, i in enumerate(pairs):
        if not literal:
            old_line = old_lines[i] if i is not None else ""
            new_lines[j] = _restore_tabs(old_line, new_lines[j], use_tabs)
        if new_endings[j] == "\n":
            old_ending = old_endings[i] if i is not None else ""
            new_endings[j] = old_ending or default_ending

    if first < len(lines):
        new_endings[-1] = old_endings[-1] if old_endings else default_ending
    else:
        endings[-1] = default_ending
    lines[first:last] = new_lines
    endings[first:last] = new_endings
    return len(new_lines)


def _is_tab_indented(lines: list[str], first: int, last: int) -> bool:
    """Whether `lines[first:last]` and the lines around them are indented with tabs."""

    def indents(indexes: Iterable[int]) -> Iterator[str]:
        # A single space is alignment (e.g. ` * ` in a block comment), not indentation
        return (m[1] for i in indexes if (m := re.match(r"(\t|  )\s*\S", lines[i])))

    above, below = range(first - 1, -1, -1), range(last, len(lines))
    # Lines further away may belong to another block, so they only decide if the
    # replaced and adjacent lines are not indented
    found = set(indents([*above[:1], *range(first, last), *below[:1]])) or {
        indent for side in (above, below) for indent in islice(indents(side), 1)
    }
    return found == {"\t"}


def _pair(old: list[str], new: list[str]) -> list[int | None]:
    """Pair each item of `new` with the item of `old` it keeps or replaces, if any."""
    prefix = 0
    shortest = min(len(old), len(new))
    while prefix < shortest and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < shortest - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    old_end, new_end = len(old) - suffix, len(new) - suffix

    pairs: list[int | None] = [None] * len(new)
    pairs[:prefix] = range(prefix)
    pairs[new_end:] = range(old_end, len(old))
    # Blank items say nothing about position, and are slow to match when common
    matcher = SequenceMatcher(
        lambda item: not item.strip(), old[prefix:old_end], new[prefix:new_end]
    )
    for _, i1, i2, j1, j2 in matcher.get_opcodes():
        size = min(i2 - i1, j2 - j1)
        pairs[prefix + j1 : prefix + j1 + size] = range(prefix + i1, prefix + i1 + size)
        if size:
            pairs[prefix + j2 - 1] = prefix + i2 - 1
    return pairs


def _restore_tabs(old_line: str, new_line: str, use_tabs: bool) -> str:
    """Put back the tabs of `old_line` where `new_line` has the spaces shown for them."""
    old = _tokens(old_line)
    new = _tokens(new_line)
    pairs = _pair([shown for _, shown in old], [shown for _, shown in new])
    pairs[0] = 0  # Each line's first token is its indentation
    restored: list[str] = []
    for (raw, shown), i in zip(new, pairs, strict=True):
        if "\t" not in raw and i is not None and old[i][1] == shown:
            raw = old[i][0]
        elif not restored and use_tabs:
            tabs, spaces = divmod(len(shown), TAB_SIZE)
            raw = "\t" * tabs + " " * spaces if raw != old[0][0] else raw
        restored.append(raw)
    return "".join(restored)


def _tokens(line: str) -> list[tuple[str, str]]:
    """Split a line into its indentation, words and spacing, each as (raw, displayed)."""
    tokens: list[tuple[str, str]] = []
    column = 0
    for raw in re.findall(r"^[ \t]*|[ \t]+|[^ \t]+", line):
        displayed = raw
        if "\t" in raw:
            # Tab stops repeat, so only the column within the current one matters
            offset = column % TAB_SIZE
            displayed = (" " * offset + raw).expandtabs(TAB_SIZE)[offset:]
        tokens.append((raw, displayed))
        column += len(displayed)
    return tokens


def _make_output(
    file_content: str,
    file_descriptor: str,
    init_line: int = 1,
    expand_tabs: bool = True,
) -> str:
    """Generate output for the CLI based on the content of a file."""
    file_content = maybe_truncate(_normalize_newlines(file_content))
    if expand_tabs:
        file_content = file_content.expandtabs(TAB_SIZE)
    file_content = "\n".join(
        [
            f"{i + init_line:6}\t{line}"
            for i, line in enumerate(file_content.split("\n"))
        ]
    )
    return (
        f"Here's the result of running `cat -n` on {file_descriptor}:\n"
        + file_content
        + "\n"
    )


def _add_history_entry(
    path: Path, entry: HistoryEntryType, history: HistoryType
) -> None:
    history[path].append(entry)
    _save_history(history)


def _trim_history(history: HistoryType) -> None:
    for path, entries in list(history.items()):
        if len(entries) > MAX_HISTORY_ENTRIES_PER_FILE:
            del entries[:-MAX_HISTORY_ENTRIES_PER_FILE]
        if not entries:
            del history[path]


def _history_path() -> Path:
    """Verify private history storage for the effective uid at access time.

    Resolve platform aliases such as macOS /tmp, then check from root to leaf
    without following further symlinks. Each accepted path component is protected
    against replacement by another account before its children are inspected.
    Root and same-UID processes remain outside this boundary.
    """
    try:
        parent = _HISTORY_PARENT.resolve(strict=True)
        for directory in (*reversed(parent.parents), parent):
            info = directory.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid not in (0, os.geteuid())
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
            ):
                raise RuntimeError(f"History parent {directory} cannot be trusted")
        directory = parent / f"inspect-editor-{os.geteuid()}"
        ensure_private_server_dir(directory, repair_mode=False)
        return directory / "history.json"
    except (OSError, RuntimeError) as ex:
        raise ToolException(f"Cannot access text_editor history: {ex}") from ex


def _save_history(history: HistoryType) -> None:
    file_path = _history_path()
    try:
        _trim_history(history)
        _atomic_json_dump(history, file_path)
    except Exception as e:
        logger.warning(f"Discarding text_editor history at {file_path} due to: {e}")
        _discard_history(file_path)


def _atomic_json_dump(history: HistoryType, file_path: Path) -> None:
    """Write history via atomic replace so errors/timeouts cannot leave partial JSON."""
    fd, tmp_path = tempfile.mkstemp(dir=file_path.parent, prefix=f".{file_path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump({str(path): entries for path, entries in history.items()}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, file_path)
    except BaseException:
        os.unlink(tmp_path)
        raise


def _load_history() -> HistoryType:
    file_path = _history_path()
    try:
        with open_private_binary(file_path) as f:
            info = os.fstat(f.fileno())
            if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
                raise RuntimeError(
                    f"History file {file_path} must have mode 0600 and one link"
                )
            data = f.read()
    except FileNotFoundError:
        # First edit in this sandbox: no undo history exists yet.
        return defaultdict(list)
    except (OSError, RuntimeError) as ex:
        raise ToolException(f"Cannot read text_editor history: {ex}") from ex

    try:
        history = json.loads(data)
        if not isinstance(history, dict) or not all(
            isinstance(entries, list)
            and all(
                isinstance(entry, str) or (type(entry) is int and entry == -1)
                for entry in entries
            )
            for entries in history.values()
        ):
            raise ValueError("Expected paths mapped to lists of text or -1")
        return defaultdict(
            list, {Path(path): entries for path, entries in history.items()}
        )
    except (ValueError, UnicodeError) as e:
        # Malformed data in verified private storage is recoverable. Unsafe
        # storage above is an error and must never be discarded or adopted.
        logger.warning(f"Discarding text_editor history at {file_path} due to: {e}")
        _discard_history(file_path)
        return defaultdict(list)


def _discard_history(file_path: Path) -> None:
    try:
        os.unlink(file_path)
    except FileNotFoundError:
        pass
    except OSError:
        pass
