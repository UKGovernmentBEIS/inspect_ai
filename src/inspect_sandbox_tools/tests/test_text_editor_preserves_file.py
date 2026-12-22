"""Tests that text-editor edits change only the edited text."""

from pathlib import Path

import inspect_sandbox_tools._in_process_tools._text_editor.text_editor as text_editor
import pytest
from inspect_sandbox_tools._util.common_types import ToolException

MAKEFILE = b"FLAGS = -O1\n\nall: a\n\na: a.c\n\tcc $(FLAGS) a.c\n\t@echo\tdone\n"


@pytest.fixture(autouse=True)
def private_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(text_editor, "_HISTORY_PARENT", tmp_path)


@pytest.fixture
def target(tmp_path: Path) -> Path:
    return tmp_path / "target"


@pytest.mark.parametrize(
    ("original", "old", "new", "expected"),
    [
        pytest.param(
            MAKEFILE, "-O1", "-O2", MAKEFILE.replace(b"-O1", b"-O2"), id="tabs"
        ),
        pytest.param(b"a\tb\nc\td\n", "a", "x", b"x\tb\nc\td\n", id="tsv"),
        pytest.param(b"a\tb\nc\td\n", "a\tb", "a\tx", b"a\tx\nc\td\n", id="tab-in-old"),
        pytest.param(b"a\r\nb\r\nc\r\n", "b", "x", b"a\r\nx\r\nc\r\n", id="crlf"),
        pytest.param(
            b"a\r\nb\r\nc\r\n",
            "a\nb",
            "x\ny\nz",
            b"x\r\ny\r\nz\r\nc\r\n",
            id="crlf-lines",
        ),
        pytest.param(b"a\r\nb\r\n", "\nb", "\nx", b"a\r\nx\r\n", id="crlf-leading-lf"),
        pytest.param(
            b"a\r\nb\nc\n", "b", "x\ny", b"a\r\nx\ny\nc\n", id="mixed-endings"
        ),
        pytest.param(b"a\nb\n", "b", "x\r\ny", b"a\nx\r\ny\n", id="crlf-in-new"),
        pytest.param(b"a\rb\rc", "a\nb", "x", b"x\rc", id="cr"),
        pytest.param(
            b"\ta\n        a\n", "\ta", "\tx", b"\tx\n        a\n", id="exact"
        ),
        pytest.param(
            b"a:\n\tcc a\n        cc b\n",
            "        cc a\n        cc b",
            "\tcc a\n\tcc b",
            b"a:\n\tcc a\n\tcc b\n",
            id="spaces-to-tab-as-displayed",
        ),
        pytest.param(
            b"a:\tdep\n        cc b\n",
            "a:\tdep\n        cc b",
            "a:\tdep\n\tcc b",
            b"a:\tdep\n\tcc b\n",
            id="spaces-to-tab",
        ),
        pytest.param(
            b"if x:\n        a\n\tb\n",
            "\tb",
            "        b",
            b"if x:\n        a\n        b\n",
            id="tab-to-spaces",
        ),
        pytest.param(
            b"a\tb\n", "a\tb", "a       b", b"a       b\n", id="tsv-to-spaces"
        ),
        pytest.param(
            b"a\nb\r\nc\nd\n",
            "a\nb\nc",
            "a\nB\nc",
            b"a\nB\r\nc\nd\n",
            id="mixed-endings-changed-line",
        ),
    ],
)
async def test_str_replace_and_undo_preserve_file(
    target: Path, original: bytes, old: str, new: str, expected: bytes
) -> None:
    target.write_bytes(original)
    await text_editor.str_replace(str(target), old, new)
    assert target.read_bytes() == expected
    await text_editor.undo_edit(str(target))
    assert target.read_bytes() == original


@pytest.mark.parametrize(
    ("original", "old", "new", "expected"),
    [
        pytest.param(
            b"a:\n\tcc a\n\tcc b\n",
            "a:\n        cc a\n        cc b",
            "a:\n        cc x\n        cc y\n        cc z",
            b"a:\n\tcc x\n\tcc y\n\tcc z\n",
            id="indentation",
        ),
        pytest.param(
            b"if x {\n\ta()\n}\n",
            "        a()",
            "        if y {\n                a()\n        }",
            b"if x {\n\tif y {\n\t\ta()\n\t}\n}\n",
            id="deeper-indentation",
        ),
        pytest.param(b"\tab\n", "    ab", "    xy", b"\txy\n", id="part-of-tab"),
        pytest.param(b"\tab\n", "    ab", "ab", b"    ab\n", id="shorten-tab"),
        pytest.param(b"a\tb\tc\n", "a       b", "a       x", b"a\tx\tc\n", id="tsv"),
        pytest.param(b"a\tb\n", "a  ", "x", b"x     b\n", id="end-in-tab"),
        pytest.param(
            b"\ta\r\n\tb\r\n",
            "        a\n        b",
            "        x\n        y\n        z",
            b"\tx\r\n\ty\r\n\tz\r\n",
            id="crlf",
        ),
        pytest.param(
            b"\ta\n        b\n",
            "        a\n        b",
            "        x\n        y",
            b"\tx\n        y\n",
            id="mixed-indentation",
        ),
        pytest.param(
            b"  a\n\t  b\n",
            "  a\n          b",
            "  a\n              b",
            b"  a\n              b\n",
            id="mixed-indentation-reindent",
        ),
        pytest.param(
            b"a\tb\tc\nq\tr\n",
            "a       b       c",
            "x       b       z",
            b"x\tb\tz\nq\tr\n",
            id="unchanged-middle-cell",
        ),
        pytest.param(
            b"a\tb\nc\td\ne\tf\n",
            "a       b\nc       d\ne       f",
            "x       b\nc       d\ne       z",
            b"x\tb\nc\td\ne\tz\n",
            id="unchanged-middle-line",
        ),
        pytest.param(
            b"all:\tfoo\n",
            "all:    foo",
            "all:    foo\n\tcc\tfoo",
            b"all:\tfoo\n\tcc\tfoo\n",
            id="tabs-in-new",
        ),
        pytest.param(
            b"        a\nb\tc\n",
            "\ta",
            "\ta\n\tq",
            b"        a\n        q\nb\tc\n",
            id="tabs-for-spaces",
        ),
        pytest.param(
            b"\t  \tfoo\tbar\n",
            "foo     bar",
            "foo     baz",
            b"\t  \tfoo\tbaz\n",
            id="untouched-indentation",
        ),
        pytest.param(b"a\tb\n", "a   ", "a   ", b"a\tb\n", id="no-change"),
        pytest.param(
            b"a\r\n\tb\nc\n",
            "a\n        b\nc",
            "a\n        b\nd",
            b"a\r\n\tb\nd\n",
            id="mixed-endings",
        ),
        pytest.param(
            b"  a\n\t  b\n",
            "  a\n          b",
            "   a\n              b",
            b"   a\n              b\n",
            id="mixed-indentation-reindent-lines",
        ),
    ],
)
async def test_str_replace_accepts_text_as_displayed(
    target: Path, original: bytes, old: str, new: str, expected: bytes
) -> None:
    """`view` shows tabs as spaces, so models pass spaces for the file's tabs."""
    target.write_bytes(original)
    await text_editor.str_replace(str(target), old, new)
    assert target.read_bytes() == expected
    await text_editor.undo_edit(str(target))
    assert target.read_bytes() == original


@pytest.mark.parametrize(
    ("original", "line", "new", "expected"),
    [
        pytest.param(b"a:\n\tb\n", 2, "\tc", b"a:\n\tb\n\tc\n", id="tabs"),
        pytest.param(b"a\r\nb\r\n", 1, "x\ny", b"a\r\nx\r\ny\r\nb\r\n", id="crlf"),
        pytest.param(b"a\r\nb", 0, "x", b"x\r\na\r\nb", id="crlf-start"),
        pytest.param(b"a\r\nb", 2, "x", b"a\r\nb\r\nx", id="crlf-end"),
        pytest.param(b"\ta", 1, "x", b"\ta\nx", id="no-final-newline"),
        pytest.param(b"", 0, "x", b"x\n", id="empty"),
        pytest.param(b"a\r", 2, "x", b"a\r\rx", id="cr-end"),
        pytest.param(b"a\n  b\n", 1, "\tx", b"a\n\tx\n  b\n", id="written-tab"),
    ],
)
async def test_insert_and_undo_preserve_file(
    target: Path, original: bytes, line: int, new: str, expected: bytes
) -> None:
    target.write_bytes(original)
    await text_editor.insert(str(target), line, new)
    assert target.read_bytes() == expected
    await text_editor.undo_edit(str(target))
    assert target.read_bytes() == original


async def test_ambiguous_displayed_text_is_rejected(target: Path) -> None:
    original = b"\ta\n        a\n\tb\n"
    target.write_bytes(original)
    with pytest.raises(ToolException, match=r"Multiple occurrences.*lines \[1, 2\]"):
        await text_editor.str_replace(str(target), "      a", "x")
    assert target.read_bytes() == original


async def test_output_shows_spaces_and_lf(target: Path) -> None:
    target.write_bytes(b"a\r\n\tb\r\n")
    shown = "     1\ta\n     2\t        b\n     3\t\n"
    assert (await text_editor.view(str(target))).endswith(shown)
    assert "     2\t        b" in await text_editor.view(str(target), [2, 2])
    assert "\r" not in await text_editor.str_replace(str(target), "a", "x")
    assert (await text_editor.undo_edit(str(target))).endswith(shown)


PYTHON = b"def f():\n\ta = 1\n\treturn a\n\n\nclass A:\n\t# c\n\t#  d\n\tb = 2\n"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        pytest.param(
            ("insert", 2, "        b = 2\n        if b:\n                pass"),
            PYTHON.replace(b"a = 1\n", b"a = 1\n\tb = 2\n\tif b:\n\t\tpass\n"),
            id="insert",
        ),
        pytest.param(
            ("str_replace", "a = 1", "a = 1\n        b = 2"),
            PYTHON.replace(b"a = 1\n", b"a = 1\n\tb = 2\n"),
            id="after-indented-line",
        ),
        pytest.param(
            ("str_replace", "def f():", "def f():\n        z = 0"),
            PYTHON.replace(b"f():\n", b"f():\n\tz = 0\n"),
            id="after-unindented-line",
        ),
    ],
)
async def test_new_lines_follow_tab_indentation(
    target: Path, command: tuple[str, str | int, str], expected: bytes
) -> None:
    """Spaces copied from `view` would otherwise mix with tabs, a Python TabError."""
    target.write_bytes(PYTHON)
    name, *args = command
    await getattr(text_editor, name)(str(target), *args)
    assert target.read_bytes() == expected
    compile(target.read_bytes(), "target.py", "exec")


async def test_new_lines_keep_space_indentation(target: Path) -> None:
    target.write_bytes(b"\ta\n\nif b:\n        c\n")
    await text_editor.insert(str(target), 4, "        d")
    assert target.read_bytes() == b"\ta\n\nif b:\n        c\n        d\n"


@pytest.mark.parametrize(
    ("original", "line", "expected"),
    [
        pytest.param(
            b"SRCS = a.c \\\n       b.c\n\nall: $(SRCS)\n\tcc a.c\n",
            4,
            b"SRCS = a.c \\\n       b.c\n\nall: $(SRCS)\n\tx\n\tcc a.c\n",
            id="makefile",
        ),
        pytest.param(
            b"X = foo(1,\n        2)\ndef f():\n\treturn 1\n",
            3,
            b"X = foo(1,\n        2)\ndef f():\n\tx\n\treturn 1\n",
            id="python",
        ),
    ],
)
async def test_adjacent_indentation_outweighs_distant_alignment(
    target: Path, original: bytes, line: int, expected: bytes
) -> None:
    target.write_bytes(original)
    await text_editor.insert(str(target), line, "        x")
    assert target.read_bytes() == expected


async def test_wide_row_keeps_tabs(target: Path) -> None:
    cells = ["0", "1"] * 75
    target.write_text("\t".join(cells) + "\n")
    shown = "\t".join(cells).expandtabs(8)
    cells[50] = "7"
    await text_editor.str_replace(str(target), shown, "\t".join(cells).expandtabs(8))
    assert target.read_text() == "\t".join(cells) + "\n"
