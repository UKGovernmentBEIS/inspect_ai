"""Tests for read_file tool."""

import pytest
from test_helpers.tool_call_utils import get_tool_call, get_tool_response
from test_helpers.utils import skip_if_no_docker

from inspect_ai import Task, eval
from inspect_ai.dataset import Sample
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.scorer import includes
from inspect_ai.solver import generate, use_tools
from inspect_ai.tool import read_file
from inspect_ai.tool._tools._read_file import _awk_path_operand


def test_read_file_constructible() -> None:
    """Tool is constructible without a sandbox."""
    tool = read_file()
    assert tool is not None


def _read_file_task(files: dict | None = None) -> Task:
    sample = Sample(
        input="Please use the tool",
        target="n/a",
        files=files or {"/tmp/test.txt": "line1\nline2\nline3\nline4\nline5"},
    )
    return Task(
        dataset=[sample],
        solver=[use_tools(read_file()), generate()],
        scorer=includes(),
        message_limit=3,
        sandbox="docker",
    )


def _run_read_file(tool_arguments: dict, files: dict | None = None) -> str:
    task = _read_file_task(files)
    result = eval(
        task,
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="read_file",
                    tool_arguments=tool_arguments,
                ),
            ],
        ),
    )[0]
    assert result.samples
    messages = result.samples[0].messages
    tool_call = get_tool_call(messages, "read_file")
    assert tool_call is not None
    response = get_tool_response(messages, tool_call)
    assert response is not None
    return str(response.content)


@skip_if_no_docker
@pytest.mark.slow
def test_read_file_basic() -> None:
    content = _run_read_file({"file_path": "/tmp/test.txt"})
    assert "line1" in content
    assert "line5" in content


@skip_if_no_docker
@pytest.mark.slow
def test_read_file_with_offset() -> None:
    content = _run_read_file({"file_path": "/tmp/test.txt", "offset": 2})
    assert "line1" not in content
    assert "line2" not in content
    assert "line3" in content
    assert "line5" in content


@skip_if_no_docker
@pytest.mark.slow
def test_read_file_with_limit() -> None:
    content = _run_read_file({"file_path": "/tmp/test.txt", "limit": 2})
    assert "line1" in content
    assert "line2" in content
    assert "line3" not in content


@skip_if_no_docker
@pytest.mark.slow
def test_read_file_with_offset_and_limit() -> None:
    content = _run_read_file({"file_path": "/tmp/test.txt", "offset": 1, "limit": 2})
    assert "line1" not in content
    assert "line2" in content
    assert "line3" in content
    assert "line4" not in content


@skip_if_no_docker
@pytest.mark.slow
def test_read_file_not_found() -> None:
    task = _read_file_task()
    result = eval(
        task,
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="read_file",
                    tool_arguments={"file_path": "/tmp/nonexistent.txt"},
                ),
            ],
        ),
    )[0]
    assert result.samples
    messages = result.samples[0].messages
    tool_call = get_tool_call(messages, "read_file")
    assert tool_call is not None
    response = get_tool_response(messages, tool_call)
    assert response is not None
    assert response.error is not None
    assert "not found" in response.error.message.lower()


def _run_read_file_local(tool_arguments: dict, files: dict) -> tuple[str, str | None]:
    task = Task(
        dataset=[Sample(input="Please use the tool", files=files)],
        solver=[use_tools(read_file()), generate()],
        message_limit=3,
        sandbox="local",
    )
    result = eval(
        task,
        model=get_model(
            "mockllm/model",
            custom_outputs=[
                ModelOutput.for_tool_call(
                    model="mockllm/model",
                    tool_name="read_file",
                    tool_arguments=tool_arguments,
                ),
            ],
            memoize=False,
        ),
        display="none",
    )[0]
    assert result.samples
    messages = result.samples[0].messages
    tool_call = get_tool_call(messages, "read_file")
    assert tool_call is not None
    response = get_tool_response(messages, tool_call)
    assert response is not None
    error = str(response.error) if response.error is not None else None
    return str(response.content), error


def test_read_file_name_that_looks_like_an_awk_assignment() -> None:
    """A relative name containing '=' is read as a path, not an awk assignment."""
    content, error = _run_read_file_local(
        {"file_path": "report=2026.txt"}, {"report=2026.txt": "important content\n"}
    )
    assert error is None
    assert content == "1\timportant content"


def test_read_file_missing_name_that_looks_like_an_awk_assignment() -> None:
    """The same shape of name reports a missing file instead of reading nothing."""
    content, error = _run_read_file_local({"file_path": "missing=2026.txt"}, {})
    assert content == ""
    assert error is not None
    assert "File not found: missing=2026.txt" in error


def test_read_file_assignment_name_with_a_slash() -> None:
    """A slash in the value does not make it a path to awk.

    `year=2026/report.txt` is still an assignment, so the file has to be read
    through the prefixed operand.
    """
    content, error = _run_read_file_local(
        {"file_path": "year=2026/report.txt"},
        {"year=2026/report.txt": "important content\n"},
    )
    assert error is None
    assert content == "1\timportant content"


def test_read_file_missing_assignment_name_with_a_slash() -> None:
    """A missing `year=2026/...` reports not found rather than a successful empty read."""
    content, error = _run_read_file_local({"file_path": "year=2026/missing.txt"}, {})
    assert content == ""
    assert error is not None
    assert "File not found: year=2026/missing.txt" in error


def test_read_file_name_starting_with_a_dash() -> None:
    """A leading dash still takes the prefix, as it did before this change."""
    content, error = _run_read_file_local(
        {"file_path": "-notes.txt"}, {"-notes.txt": "dash content\n"}
    )
    assert error is None
    assert content == "1\tdash content"


def test_read_file_lone_dash_reads_the_file_not_stdin() -> None:
    """Awk reads a lone `-` as stdin, which is empty here, so the file itself must open."""
    content, error = _run_read_file_local({"file_path": "-"}, {"-": "from the file\n"})
    assert error is None
    assert content == "1\tfrom the file"


def test_read_file_missing_name_starting_with_a_dash() -> None:
    """A missing dash-named file reports not found rather than reading stdin."""
    content, error = _run_read_file_local({"file_path": "-missing.txt"}, {})
    assert content == ""
    assert error is not None
    assert "File not found: -missing.txt" in error


@pytest.mark.parametrize(
    "file_path,expected",
    [
        # operands awk reads as assignments take the prefix
        ("report=2026.txt", "./report=2026.txt"),
        ("year=2026/report.txt", "./year=2026/report.txt"),
        # gawk 5 also reads a namespaced name as an assignment. A sample file cannot
        # carry a colon, so the rule is pinned on the helper rather than through a sandbox.
        ("a::b=1", "./a::b=1"),
        ("a::b=c/d", "./a::b=c/d"),
        # a leading dash keeps the prefix the tool has always applied
        ("-notes.txt", "./-notes.txt"),
        ("-", "./-"),
        # not an assignment, so untouched
        ("dir/plain.txt", "dir/plain.txt"),
        ("dir/year=2026.txt", "dir/year=2026.txt"),
        ("report.txt=1", "report.txt=1"),
        ("/tmp/a=b.txt", "/tmp/a=b.txt"),
        # Windows shapes: share, rooted and device paths start with a separator; drive
        # and drive-relative paths start with a letter but then a colon, not an equals
        # sign. So awk never reads them as assignments, and adding `./` can change how
        # Windows resolves them: the prefix would make an absolute path relative, and
        # `C:year=2026\a.txt` is already relative to the current directory on drive C,
        # so `./` would move it to the current directory on whichever drive is current
        ("C:\\year=2026\\a.txt", "C:\\year=2026\\a.txt"),
        (
            "\\\\server\\share\\year=2026\\report.txt",
            "\\\\server\\share\\year=2026\\report.txt",
        ),
        (
            "//server/share/year=2026/report.txt",
            "//server/share/year=2026/report.txt",
        ),
        ("\\year=2026\\report.txt", "\\year=2026\\report.txt"),
        (
            "\\\\?\\C:\\year=2026\\report.txt",
            "\\\\?\\C:\\year=2026\\report.txt",
        ),
        ("C:year=2026\\report.txt", "C:year=2026\\report.txt"),
    ],
)
def test_awk_path_operand(file_path: str, expected: str) -> None:
    """Prefix an operand awk reads as an assignment or a leading dash; leave the rest."""
    assert _awk_path_operand(file_path) == expected
