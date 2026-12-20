"""Tests for the synchronous launch handoff (``inspect eval[-set|-retry] --json``).

The launch-and-babysit workflow needs ``inspect eval`` to say where the
control surface is the moment it exists: right after launch, ``inspect
ctl task list`` returning ``[]`` is indistinguishable from a failed
launch (the socket may simply not be bound yet). These tests pin the two
halves of the guarantee:

- ``eval_async`` emits the :class:`LaunchHandoff` only after the control
  server is bound (the socket is live at emission time, while the task
  list is still empty — exactly the window the handoff exists to make
  unambiguous), or with ``control_socket=None`` when the surface is
  definitively absent (``ctl_server=False``).
- ``inspect eval --json`` renders the handoff as a ``launch`` JSON line
  and finishes with a ``done`` line carrying per-task log locations,
  with every stdout line parseable as JSON.
"""

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple, cast

import pytest
from click.testing import Result

import inspect_ai
from _control.conftest import cli_runner
from inspect_ai import Task, task
from inspect_ai._cli.detach import _child_args, _handoff_record, _wait_for_record
from inspect_ai._cli.eval import (
    _json_prerequisite_errors_to_stderr,
    eval_command,
    eval_retry_command,
    eval_set_command,
)
from inspect_ai._control.eval_state import get_eval_states
from inspect_ai._eval.handoff import (
    CTL_POINTER,
    LaunchHandoff,
    emit_launch_handoff,
    launch_handoff_emitted,
    print_ctl_pointer,
    set_ctl_pointer_armed,
    set_launch_handoff_listener,
)
from inspect_ai._util.error import PrerequisiteError, SilentException
from inspect_ai.dataset import Sample
from inspect_ai.solver import generate

# `isolate_active_model` (autouse) comes from tests/conftest.py, and
# `short_data_dir` from tests/_control/conftest.py.

# The handoff's subject is the default-on control surface (its socket path,
# and `inspect eval` subprocesses that must bind one), so opt out of the
# suite-wide control-server disable.
pytestmark = pytest.mark.real_ctl_server


@pytest.fixture
def handoff_listener() -> Iterator[list[LaunchHandoff]]:
    """Register a recording listener, guaranteeing it is cleared afterwards."""
    seen: list[LaunchHandoff] = []
    set_launch_handoff_listener(seen.append)
    try:
        yield seen
    finally:
        set_launch_handoff_listener(None)


@task
def handoff_task() -> Task:
    return Task(
        dataset=[Sample(input="x", target="y")],
        solver=[generate()],
        name="handoff_task",
    )


def test_handoff_fires_after_control_bind(
    short_data_dir: Path, handoff_listener: list[LaunchHandoff]
) -> None:
    """The handoff is emitted once the control socket is live, before any task.

    Captures the launch guarantee at its sharpest point: at emission time
    the socket already accepts (it exists on disk) while no task has
    registered yet — the exact window where, without the handoff, an
    empty ``ctl task list`` would be indistinguishable from a failed
    launch.
    """
    at_emission: list[tuple[bool, int]] = []

    def on_launch(handoff: LaunchHandoff) -> None:
        handoff_listener.append(handoff)
        at_emission.append(
            (
                handoff.control_socket is not None
                and Path(handoff.control_socket).is_socket(),
                len(get_eval_states()),
            )
        )

    set_launch_handoff_listener(on_launch)

    log_dir = str(short_data_dir / "logs")
    logs = inspect_ai.eval(handoff_task(), model="mockllm/model", log_dir=log_dir)

    assert len(handoff_listener) == 1
    handoff = handoff_listener[0]
    assert handoff.run_id == logs[0].eval.run_id
    assert handoff.pid == os.getpid()
    assert handoff.log_dir == log_dir
    assert at_emission == [(True, 0)], (
        "expected a live control socket and an empty task list at emission time"
    )


def test_handoff_reports_no_control_when_disabled(
    short_data_dir: Path, handoff_listener: list[LaunchHandoff]
) -> None:
    """``ctl_server=False`` still emits the handoff, with a null control socket.

    The record must appear either way — its absence means "launch failed",
    so a disabled surface is reported as ``control_socket=None`` (a
    definitive "no server"), not by omitting the handoff.
    """
    log_dir = str(short_data_dir / "logs")
    inspect_ai.eval(
        handoff_task(), model="mockllm/model", log_dir=log_dir, ctl_server=False
    )

    assert len(handoff_listener) == 1
    assert handoff_listener[0].control_socket is None


def test_emit_without_listener_is_noop() -> None:
    """``eval()`` outside the CLI has no listener — emission must be silent."""
    emit_launch_handoff(
        LaunchHandoff(run_id="r", pid=1, log_dir="/logs", control_socket=None)
    )


# --- inspect eval --json -----------------------------------------------------


@pytest.fixture
def fresh_display(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate the process-global display state the CLI path mutates.

    ``--json`` forces the display type to "none", which reconfigures the
    global rich console to quiet — both process-wide globals that would
    otherwise leak into later tests (and a previously-cached active
    display would leak *into* this test, breaking the parseable-stdout
    assertion). Reset the cache, and restore type + console after.
    """
    import rich

    import inspect_ai._display.core.active as active_mod
    import inspect_ai.util._display as display_mod

    monkeypatch.setattr(active_mod, "_active_display", None)
    monkeypatch.setattr(display_mod, "_display_type", display_mod._display_type)
    try:
        yield
    finally:
        rich.reconfigure(quiet=False)


TASK_FILE = """
from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import generate


@task
def handoff_cli_task():
    return Task(dataset=[Sample(input="x", target="y")], solver=[generate()])
"""


class EvalJsonResult(NamedTuple):
    """Parsed output of an ``inspect eval --json`` CLI invocation."""

    records: list[dict]
    """Parsed stdout JSON lines (asserting each line parses)."""

    stderr: str
    """Raw stderr (diagnostics, redirected stray prints)."""


def _run_eval_json(
    short_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
    task_file: str = TASK_FILE,
) -> EvalJsonResult:
    """Run ``inspect eval --json`` on a trivial task; return parsed stdout lines."""
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(task_file)
    log_dir = str(short_data_dir / "logs")

    # task file paths on the CLI resolve relative to the working directory
    # (absolute paths aren't supported by the task-file glob)
    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_command,
        [
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir,
            "--json",
            *extra_args,
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    # every stdout line (blank included) must be JSON — that's the
    # contract --json exists for. Assert on ``result.stdout`` (not
    # ``result.output``: in click >= 8.2 that is the *mixed* stdout+stderr
    # stream, so redirected stderr diagnostics would pollute it).
    records = [json.loads(line) for line in result.stdout.splitlines()]
    return EvalJsonResult(records=records, stderr=result.stderr)


def test_eval_json_emits_launch_then_done(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    records = _run_eval_json(short_data_dir, monkeypatch, []).records

    launch = records[0]
    assert launch["event"] == "launch"
    assert launch["run_id"]
    assert launch["eval_set_id"] is None
    assert launch["pid"] == os.getpid()
    assert launch["log_dir"] == str(short_data_dir / "logs")
    assert launch["control"]["socket_path"]

    done = records[-1]
    assert done["event"] == "done"
    assert done["run_id"] == launch["run_id"]
    assert len(done["logs"]) == 1
    log = done["logs"][0]
    assert log["task"] == "handoff_cli_task"
    assert log["status"] == "success"
    assert log["location"]


def test_eval_json_null_control_when_server_disabled(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    records = _run_eval_json(
        short_data_dir, monkeypatch, ["--ctl-server=false"]
    ).records
    launch = records[0]
    assert launch["event"] == "launch"
    assert launch["control"] is None
    assert records[-1]["event"] == "done"


def test_eval_json_display_does_not_decide_a_later_bare_eval(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    from test_helpers.utils import preserve_process_display_type

    from inspect_ai import Task, eval
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import Generate, Solver, TaskState, solver
    from inspect_ai.util._display import display_type

    # a test's boundary, as the autouse fixture applies it: --json makes
    # "none" the process display type
    with preserve_process_display_type():
        _run_eval_json(short_data_dir, monkeypatch, ["--ctl-server=false"])

    types: list[str] = []

    @solver
    def record() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            types.append(display_type())
            return state

        return solve

    monkeypatch.setenv("INSPECT_DISPLAY", "rich")
    eval(
        Task(dataset=[Sample(input="hi")], solver=record()),
        model="mockllm/model",
        log_dir=str(short_data_dir / "bare"),
    )
    assert types == ["rich"]


def test_eval_json_overrides_trace(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """``--trace`` must not break the NDJSON contract.

    ``--trace`` promotes the display to "conversation", whose panels are
    written to stdout — and it also binds to ``INSPECT_EVAL_TRACE``, so a
    user with that exported would get a silently broken stream without
    ever typing the flag. ``--json`` clears it (``_run_eval_json`` fails
    on any non-JSON stdout line).
    """
    records = _run_eval_json(short_data_dir, monkeypatch, ["--trace"]).records
    assert records[0]["event"] == "launch"
    assert records[-1]["event"] == "done"


NOISY_TASK_FILE = """
from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import generate, solver

print("stray stdout at import time")


@solver
def noisy_solver():
    async def solve(state, generate):
        print("stray stdout from solver")
        return state

    return solve


@task
def handoff_cli_task():
    return Task(
        dataset=[Sample(input="x", target="y")], solver=[noisy_solver(), generate()]
    )
"""


def test_eval_json_redirects_stray_stdout_to_stderr(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """Bare ``print`` writers inside the run cannot corrupt the NDJSON stream.

    ``eval()`` internals (trailing scan status, cosmetic spacing above
    the task display) and user task/solver code all write to stdout with
    builtin ``print``, which the quiet rich console does not cover.
    ``--json`` runs the eval with stdout redirected to stderr, so those
    writers stay visible as diagnostics while stdout carries only the
    JSON records (``_run_eval_json`` fails on any non-JSON stdout line).
    """
    result = _run_eval_json(short_data_dir, monkeypatch, [], task_file=NOISY_TASK_FILE)
    assert result.records[0]["event"] == "launch"
    assert result.records[-1]["event"] == "done"
    assert "stray stdout at import time" in result.stderr
    assert "stray stdout from solver" in result.stderr


FD_LEAK_TASK_FILE = """
import subprocess

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import generate, solver


@solver
def fd_leak_solver():
    async def solve(state, generate):
        subprocess.run(["echo", "FD1-LEAK"])
        return state

    return solve


@task
def handoff_cli_task():
    return Task(
        dataset=[Sample(input="x", target="y")], solver=[fd_leak_solver(), generate()]
    )
"""


def test_eval_json_redirects_subprocess_stdout_to_stderr(
    short_data_dir: Path,
) -> None:
    """Subprocess writers cannot corrupt the NDJSON stream either.

    A Python-level ``redirect_stdout`` only rebinds the ``sys.stdout``
    object — a subprocess spawned by solver code without capturing output
    inherits file descriptor 1 and writes straight into the stream. So
    ``--json`` redirects at the fd level (``os.dup2``). An in-process
    ``CliRunner`` invocation cannot exercise that path (its streams have
    no real fds), so this test runs the actual CLI in a subprocess.

    ``short_data_dir``'s monkeypatching is in-process only, so the spawned
    CLI is sandboxed via ``XDG_DATA_HOME`` instead — effective on Linux
    (where CI runs); on macOS platformdirs has no env override, so there
    the CLI's control/ACP discovery entries land in the real user data
    dir for the duration of the test (the normal production path, cleaned
    up on exit).
    """
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(FD_LEAK_TASK_FILE)
    log_dir = str(short_data_dir / "logs")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "inspect_ai._cli.main",
            "eval",
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir,
            "--json",
        ],
        cwd=short_data_dir,
        env={**os.environ, "XDG_DATA_HOME": str(short_data_dir / "xdg")},
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode == 0, result.stderr
    # every stdout line must parse — the leaked subprocess output would
    # land between the launch and done records without the fd redirect
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert records[0]["event"] == "launch"
    assert records[-1]["event"] == "done"
    assert "FD1-LEAK" in result.stderr


def test_debug_diagnostics_go_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fresh_display: None,
) -> None:
    """``--debug`` attach messages must not land on ``--json``'s stdout.

    ``process_common_options`` runs before the fd redirect in
    ``_eval_exec_json`` engages, so anything it printed to stdout would
    lead the NDJSON stream under ``--json --debug``.
    """
    from types import SimpleNamespace

    from inspect_ai._cli.common import CommonOptions, process_common_options

    monkeypatch.setitem(
        sys.modules,
        "debugpy",
        SimpleNamespace(listen=lambda port: None, wait_for_client=lambda: None),
    )
    options = CommonOptions(
        log_level="warning",
        log_dir="./logs",
        display="none",
        no_ansi=None,
        traceback_locals=False,
        env=None,
        debug=True,
        debug_port=5678,
        debug_errors=False,
    )

    process_common_options(options)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Waiting for debugger attach" in captured.err
    assert "Debugger attached" in captured.err


def test_eval_json_preflight_failure_reports_to_stderr(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """A failed launch under ``--json`` must still say why, on stderr.

    ``--json`` forces ``display="none"``, which quiets the global rich
    console — the excepthook's ``PrerequisiteError`` rendering goes
    through that console, so without re-rendering to stderr every common
    pre-flight failure (bad task path, missing API key, ...) would exit 1
    with no diagnostic at all, leaving the driving agent blind.
    """
    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_command,
        ["definitely_not_here.py", "--model", "mockllm/model", "--json"],
    )

    assert result.exit_code != 0
    # stdout stays NDJSON-clean (no launch happened, so no records at all);
    # ``result.stdout``, not ``result.output`` — the latter mixes in stderr
    # on click >= 8.2, where this error message lands by design
    assert result.stdout.strip() == ""
    assert "No inspect tasks were found" in result.stderr


def test_eval_json_pre_eval_failure_reports_to_stderr(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """``PrerequisiteError``s raised before ``eval()`` honor the contract too.

    ``parse_run_config`` (and the config conflict checks in ``eval_exec``)
    raise while the global rich console still writes to *stdout* — the
    quiet reconfigure only happens once the display initializes inside
    ``eval()`` — so without command-level handling the excepthook would
    render the message onto the NDJSON stream, with stderr empty.
    """
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(TASK_FILE)
    bad_config = short_data_dir / "bad_run_config.yaml"
    bad_config.write_text("not_a_run_config_field: 1\n")
    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_command,
        [
            task_path.name,
            "--model",
            "mockllm/model",
            "--json",
            "--run-config",
            str(bad_config),
        ],
    )

    assert result.exit_code != 0
    assert result.stdout.strip() == ""
    assert "Invalid run config" in result.stderr


def test_eval_json_prerequisite_message_survives_brackets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Bracketed text in a ``PrerequisiteError`` reaches stderr verbatim.

    Many of these messages embed user-controlled paths (e.g.
    ``pretty_solver_file``), and rendering through a rich ``Console``
    would interpret ``[dev]`` as markup and silently swallow it.
    """
    message = (
        "The source file solvers/[dev]/solver.py "
        "does not contain any @solver functions."
    )

    with pytest.raises(SilentException):
        with _json_prerequisite_errors_to_stderr(True):
            raise PrerequisiteError(message)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert message in captured.err


# --- inspect eval-set --json --------------------------------------------------


FAILING_TASK_FILE = """
from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import solver


@solver
def failing_solver():
    async def solve(state, generate):
        raise RuntimeError("boom")

    return solve


@task
def handoff_cli_task():
    return Task(dataset=[Sample(input="x", target="y")], solver=[failing_solver()])
"""


def _run_eval_set_json(
    short_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
    task_file: str = TASK_FILE,
    expected_exit_code: int = 0,
) -> EvalJsonResult:
    """Run ``inspect eval-set --json`` on a trivial task; return parsed stdout lines."""
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(task_file)
    log_dir = str(short_data_dir / "logs")

    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_set_command,
        [
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir,
            "--json",
            *extra_args,
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == expected_exit_code, result.output
    records = [json.loads(line) for line in result.stdout.splitlines()]
    return EvalJsonResult(records=records, stderr=result.stderr)


def test_eval_set_json_emits_launch_then_done(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    records = _run_eval_set_json(short_data_dir, monkeypatch, []).records

    launch = records[0]
    assert launch["event"] == "launch"
    assert launch["run_id"]
    assert launch["eval_set_id"]
    assert launch["pid"] == os.getpid()
    assert launch["control"]["socket_path"]

    done = records[-1]
    assert done["event"] == "done"
    assert done["run_id"] == launch["run_id"]
    assert done["eval_set_id"] == launch["eval_set_id"]
    assert done["success"] is True
    assert len(done["logs"]) == 1
    log = done["logs"][0]
    assert log["task"] == "handoff_cli_task"
    assert log["status"] == "success"
    assert log["location"]


def test_eval_set_json_all_reused_emits_done_only(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """A set whose tasks are all complete runs no eval: ``done`` record only.

    The second invocation over the same log dir reuses every log without
    an ``eval()`` call, so no control server binds and no ``launch``
    record is emitted — the documented eval-set deviation from the
    "exactly one launch then one done" shape (agents must not read a
    missing ``launch`` line as a failed launch once ``done`` arrived).
    """
    first = _run_eval_set_json(short_data_dir, monkeypatch, []).records
    assert first[0]["event"] == "launch"

    second = _run_eval_set_json(short_data_dir, monkeypatch, []).records
    assert [record["event"] for record in second] == ["done"]
    done = second[0]
    assert done["success"] is True
    assert done["eval_set_id"] == first[0]["eval_set_id"]
    assert len(done["logs"]) == 1
    assert done["logs"][0]["status"] == "success"


def test_eval_set_json_reports_failure(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """A failed set still emits the ``done`` record, with ``success: false``.

    The exit code carries the same verdict (non-zero), so an agent can
    branch on either; per-task statuses in ``logs`` say what failed.
    """
    records = _run_eval_set_json(
        short_data_dir,
        monkeypatch,
        ["--retry-attempts", "0"],
        task_file=FAILING_TASK_FILE,
        expected_exit_code=1,
    ).records

    assert records[0]["event"] == "launch"
    done = records[-1]
    assert done["event"] == "done"
    assert done["success"] is False
    assert done["logs"][0]["status"] == "error"


FLAKY_TASK_FILE = """
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import generate, solver


@solver
def flaky_solver():
    async def solve(state, generate):
        flag = Path("flaky_attempted.txt")
        if not flag.exists():
            flag.write_text("attempted")
            raise RuntimeError("first attempt fails")
        return state

    return solve


@task
def handoff_cli_task():
    return Task(
        dataset=[Sample(input="x", target="y")], solver=[flaky_solver(), generate()]
    )
"""


def test_eval_set_json_batch_retry_done_reports_last_launch(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """Legacy ``--no-retry-immediate``: ``done`` correlates with the last launch.

    Each batch retry is a fresh ``eval()`` call with a fresh ``run_id``,
    and each bind emits a fresh ``launch`` record — so the ``done``
    record must carry the *last* launch's ``run_id`` (the run that
    produced the final state, and the most recent ``launch`` an agent
    read), while ``eval_set_id`` stays stable across batches.
    """
    records = _run_eval_set_json(
        short_data_dir,
        monkeypatch,
        # retry_attempts counts total attempts (2 = one retry); retry_wait
        # treats 0 as unset (`retry_wait or 30`), so 1 is the fastest wait
        ["--no-retry-immediate", "--retry-attempts", "2", "--retry-wait", "1"],
        task_file=FLAKY_TASK_FILE,
    ).records

    launches = [record for record in records if record["event"] == "launch"]
    assert len(launches) == 2
    assert launches[0]["run_id"] != launches[1]["run_id"]
    assert launches[0]["eval_set_id"] == launches[1]["eval_set_id"]

    done = records[-1]
    assert done["event"] == "done"
    assert done["success"] is True
    assert done["run_id"] == launches[-1]["run_id"]
    assert done["eval_set_id"] == launches[0]["eval_set_id"]
    assert done["logs"][0]["status"] == "success"


def test_eval_set_json_preflight_failure_reports_to_stderr(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """Eval-set launch failures under ``--json`` report on stderr like eval's."""
    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_set_command,
        [
            "definitely_not_here.py",
            "--model",
            "mockllm/model",
            "--log-dir",
            str(short_data_dir / "logs"),
            "--json",
        ],
    )

    assert result.exit_code != 0
    assert result.stdout.strip() == ""
    assert "No inspect tasks were found" in result.stderr


# --- inspect eval-retry --json -------------------------------------------------


def _run_eval_retry_json(short_data_dir: Path, log_files: list[str]) -> EvalJsonResult:
    """Run ``inspect eval-retry --json`` on prior logs; return parsed stdout lines."""
    runner = cli_runner()
    result = runner.invoke(
        eval_retry_command,
        [*log_files, "--log-dir", str(short_data_dir / "logs"), "--json"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    records = [json.loads(line) for line in result.stdout.splitlines()]
    return EvalJsonResult(records=records, stderr=result.stderr)


def test_eval_retry_json_emits_launch_then_done(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """``inspect eval-retry --json`` follows the eval contract: launch then done.

    The flaky task fails its first attempt (producing a retryable error
    log) and succeeds on retry, so the retry's ``done`` record reports a
    fresh run with ``status: success``.
    """
    first = _run_eval_json(
        short_data_dir, monkeypatch, [], task_file=FLAKY_TASK_FILE
    ).records
    failed = first[-1]["logs"][0]
    assert failed["status"] == "error"

    records = _run_eval_retry_json(short_data_dir, [failed["location"]]).records

    launch = records[0]
    assert launch["event"] == "launch"
    assert launch["run_id"] != first[0]["run_id"]
    assert launch["pid"] == os.getpid()
    assert launch["control"]["socket_path"]

    done = records[-1]
    assert done["event"] == "done"
    assert done["run_id"] == launch["run_id"]
    assert len(done["logs"]) == 1
    log = done["logs"][0]
    assert log["task"] == "handoff_cli_task"
    assert log["status"] == "success"
    assert log["location"]


def test_eval_retry_json_multi_file_emits_launch_per_file(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """Each retried log file is its own eval: one ``launch`` record per file.

    ``eval_retry`` runs the files sequentially through separate
    ``eval()`` calls, each binding afresh — so agents see a fresh
    ``launch`` record per file (each superseding the previous), and the
    ``done`` record carries the *last* launch's ``run_id`` with one
    ``logs`` entry per retried task.
    """
    failed_locations = [
        _run_eval_json(
            short_data_dir, monkeypatch, [], task_file=FAILING_TASK_FILE
        ).records[-1]["logs"][0]["location"]
        for _ in range(2)
    ]

    records = _run_eval_retry_json(short_data_dir, failed_locations).records

    launches = [record for record in records if record["event"] == "launch"]
    assert len(launches) == 2
    assert launches[0]["run_id"] != launches[1]["run_id"]

    done = records[-1]
    assert done["event"] == "done"
    assert done["run_id"] == launches[-1]["run_id"]
    # the task fails again on retry — still a done record (exit 0), with
    # per-task statuses saying what failed
    assert [log["status"] for log in done["logs"]] == ["error", "error"]


# --- keep-alive park launch handoff ------------------------------------------


@pytest.fixture
def parkless_keep_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the eval-set keep-alive park return instead of blocking.

    The park blocks until ``POST /release``; the handoff tests only care
    about what happens *at* the park (its control bind + handoff
    emission), so stub the wait out and let the run complete.
    """

    async def no_wait(server: object) -> None:
        return None

    monkeypatch.setattr("inspect_ai._eval.evalset.wait_for_shutdown_async", no_wait)


def test_all_reused_eval_set_park_emits_launch_handoff(
    short_data_dir: Path,
    handoff_listener: list[LaunchHandoff],
    parkless_keep_alive: None,
) -> None:
    """An all-reused eval-set's keep-alive park emits the launch handoff.

    A set whose tasks are all already complete runs no eval, so nothing
    else emits a handoff — yet the park still binds a control surface. A
    ``--detach`` launcher blocks on the ``launch`` record, so a silent
    park would hang it; the park closes the gap with a ``run_id=None``
    handoff (no eval ran) carrying the parked process's socket.
    """
    log_dir = str(short_data_dir / "logs")
    inspect_ai.eval_set([handoff_task()], model="mockllm/model", log_dir=log_dir)
    assert len(handoff_listener) == 1  # the completed first run

    inspect_ai.eval_set(
        [handoff_task()], model="mockllm/model", log_dir=log_dir, ctl_server="keep"
    )

    assert len(handoff_listener) == 2
    park_handoff = handoff_listener[-1]
    assert park_handoff.run_id is None
    assert park_handoff.eval_set_id is not None
    assert park_handoff.log_dir == log_dir
    assert park_handoff.control_socket is not None


def test_eval_set_park_does_not_emit_second_handoff(
    short_data_dir: Path,
    handoff_listener: list[LaunchHandoff],
    parkless_keep_alive: None,
) -> None:
    """A keep-alive run that ran an eval sees exactly one ``launch`` handoff.

    The run's own bind already emitted it, so the park must stay silent —
    "exactly one launch record per keep-alive run" is the contract agents
    correlate ``done`` records against.
    """
    log_dir = str(short_data_dir / "logs")
    inspect_ai.eval_set(
        [handoff_task()], model="mockllm/model", log_dir=log_dir, ctl_server="keep"
    )

    assert len(handoff_listener) == 1
    assert handoff_listener[0].run_id is not None


def test_launch_handoff_emitted_resets_with_listener() -> None:
    """The emitted flag tracks deliveries to the currently registered listener."""
    set_launch_handoff_listener(lambda handoff: None)
    try:
        assert not launch_handoff_emitted()
        emit_launch_handoff(
            LaunchHandoff(run_id="r", pid=1, log_dir="/logs", control_socket=None)
        )
        assert launch_handoff_emitted()
        set_launch_handoff_listener(lambda handoff: None)
        assert not launch_handoff_emitted()
    finally:
        set_launch_handoff_listener(None)


# --- inspect eval --detach ----------------------------------------------------


def test_detach_child_args_strip_flag_and_force_json() -> None:
    """The child re-invocation drops --detach and forces --json --no-detach.

    The user's --ctl-server value — notably an explicit keep — must be
    preserved verbatim: --detach no longer forces the keep-alive park.
    --no-detach is forced (not just --detach stripped) so a detach enabled
    via INSPECT_EVAL_DETACH — which a project .env re-injects into the
    child regardless of its environment — cannot make the child a launcher
    itself: argv always beats the envvar.
    """
    args = _child_args(["eval", "t.py", "--detach", "--ctl-server", "keep"])
    assert "--detach" not in args
    assert args == ["eval", "t.py", "--ctl-server", "keep", "--json", "--no-detach"]


def test_detach_child_args_insert_before_separator() -> None:
    """The forced flags go before a bare `--`, where click still parses options.

    Appended after the separator they would be consumed as task names;
    everything from the separator on must be preserved verbatim (including
    a literal `--detach` positional, which only counts as the flag before
    the separator).
    """
    args = _child_args(["eval", "--detach", "--", "t.py", "--detach"])
    assert args == ["eval", "--json", "--no-detach", "--", "t.py", "--detach"]


def test_detach_handoff_record_skips_diagnostics() -> None:
    """Only launch/done JSON lines count as handoff records.

    The child's stdout and stderr share the output file, so the tail must
    skip interleaved diagnostics (and JSON that isn't a handoff record)
    without failing.
    """
    assert _handoff_record("some stderr diagnostic") is None
    assert _handoff_record('{"not": "a record"}') is None
    assert _handoff_record('["launch"]') is None
    record = _handoff_record('{"event": "launch", "run_id": "r"}')
    assert record is not None and record["run_id"] == "r"


def test_detach_wait_for_record_reassembles_split_multibyte(tmp_path: Path) -> None:
    """A read boundary inside a multibyte character must not corrupt the record.

    The tail's poll can land while the child is mid-write, splitting a
    multibyte UTF-8 character (e.g. in a non-ASCII log_dir) across two
    reads; decoding only complete lines reassembles it instead of tearing
    it into replacement characters.
    """
    output_file = tmp_path / "child.out"
    output_file.write_bytes(b"")
    record_bytes = json.dumps(
        {"event": "launch", "log_dir": "/tmp/évals"}, ensure_ascii=False
    ).encode("utf-8")
    split = record_bytes.index("é".encode()) + 1  # between the é's two bytes

    class _ScriptedChild:
        """Stub Popen whose poll() appends the next output chunk before each read."""

        def __init__(self) -> None:
            self._chunks = [record_bytes[:split], record_bytes[split:] + b"\n"]

        def poll(self) -> int | None:
            if self._chunks:
                with open(output_file, "ab") as f:
                    f.write(self._chunks.pop(0))
                return None
            return 0

    record = _wait_for_record(
        cast("subprocess.Popen[bytes]", _ScriptedChild()), output_file
    )
    assert record is not None and record["log_dir"] == "/tmp/évals"


def test_eval_detach_rejects_ctl_server_false(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """--detach without a control surface is refused up front.

    A detached eval with no control server could be neither observed nor
    confirmed finished — the launcher errors before spawning anything.
    """
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(TASK_FILE)
    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_command,
        [
            task_path.name,
            "--model",
            "mockllm/model",
            "--detach",
            "--ctl-server=false",
        ],
    )

    assert result.exit_code != 0
    assert result.stdout.strip() == ""
    assert "--detach requires the control server" in result.stderr


def test_detach_without_unix_sockets_is_refused_before_spawning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A platform that can't bind the control server never starts the eval."""
    from inspect_ai._cli import detach
    from inspect_ai._control import discovery
    from inspect_ai._util.error import PrerequisiteError

    def _spawn(*args: object, **kwargs: object) -> None:
        raise AssertionError("spawned a detached eval")

    monkeypatch.setattr(discovery, "has_unix_sockets", lambda: False)
    monkeypatch.setattr(detach, "inspect_data_dir", lambda subdir=None: tmp_path)
    monkeypatch.setattr(subprocess, "Popen", _spawn)

    with pytest.raises(PrerequisiteError, match="not available on native Windows"):
        detach.exec_detached(None)


def _wait_for_pid_exit(pid: int, timeout: float) -> bool:
    """Poll until ``pid`` no longer exists; True when it exited in time.

    POSIX-only: on Windows ``os.kill(pid, 0)`` terminates the target
    instead of probing it — callers need a win32 skipif marker.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.2)
    return False


@pytest.mark.skipif(
    sys.platform == "win32", reason="os.kill(pid, 0) is not a liveness probe"
)
def test_eval_detach_hands_off_and_leaves_eval_running(
    short_data_dir: Path,
) -> None:
    """``inspect eval --detach`` end to end: handoff, detached run, exit.

    The launcher must print the ``launch`` record (augmented with
    ``output_file``) and exit 0 while the eval continues in a detached
    process; with no forced keep-alive the detached process exits on its
    own when the eval finishes, leaving the ``done`` record in the output
    file as the completion signal. Spawns the real CLI (a detached child
    cannot be exercised in-process); sandboxed via ``XDG_DATA_HOME``,
    effective on Linux (see
    ``test_eval_json_redirects_subprocess_stdout_to_stderr`` for the
    macOS caveat).
    """
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(TASK_FILE)
    log_dir = str(short_data_dir / "logs")
    env = {**os.environ, "XDG_DATA_HOME": str(short_data_dir / "xdg")}

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "inspect_ai._cli.main",
            "eval",
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            log_dir,
            "--detach",
        ],
        cwd=short_data_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(records) == 1
    launch = records[0]
    assert launch["event"] == "launch"
    assert launch["run_id"]
    assert launch["control"]["socket_path"]
    output_file = Path(launch["output_file"])
    assert output_file.exists()

    pid = launch["pid"]
    try:
        assert _wait_for_pid_exit(pid, timeout=240), (
            "detached eval did not exit when the eval finished"
        )
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)

    # the done record can't reach the launcher's terminal — it lands in the
    # output file, alongside any stray prints/diagnostics
    done_records = [
        record
        for line in output_file.read_text().splitlines()
        if (record := _try_parse_json(line)) is not None
        and record.get("event") == "done"
    ]
    assert len(done_records) == 1
    assert done_records[0]["run_id"] == launch["run_id"]
    assert done_records[0]["logs"][0]["status"] == "success"


def _try_parse_json(line: str) -> dict | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


@pytest.mark.skipif(
    sys.platform == "win32", reason="os.kill(pid, 0) is not a liveness probe"
)
def test_eval_detach_via_dotenv_detaches_exactly_once(short_data_dir: Path) -> None:
    """INSPECT_EVAL_DETACH in a project ``.env`` must detach exactly once.

    ``init_dotenv()`` re-injects the variable from ``.env`` before click
    parses argv, so scrubbing the child's environment cannot stop it from
    seeing detach enabled again: without the forced ``--no-detach`` every
    generation became a launcher itself — forking without bound and never
    running the eval. The command must hand off once and its child must
    run the eval to completion without allocating further output files.
    """
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(TASK_FILE)
    (short_data_dir / ".env").write_text("INSPECT_EVAL_DETACH=true\n")
    xdg_dir = short_data_dir / "xdg"
    env = {**os.environ, "XDG_DATA_HOME": str(xdg_dir)}
    env.pop("INSPECT_EVAL_DETACH", None)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "inspect_ai._cli.main",
            "eval",
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            str(short_data_dir / "logs"),
        ],
        cwd=short_data_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(records) == 1
    launch = records[0]
    assert launch["event"] == "launch"

    pid = launch["pid"]
    try:
        assert _wait_for_pid_exit(pid, timeout=240), (
            "detached eval did not exit when the eval finished"
        )
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)

    # the child ran the eval rather than re-detaching into another
    # launcher: its done record is in the output file, and no further
    # generation allocated an output file of its own
    output_file = Path(launch["output_file"])
    done_records = [
        record
        for line in output_file.read_text().splitlines()
        if (record := _try_parse_json(line)) is not None
        and record.get("event") == "done"
    ]
    assert len(done_records) == 1
    assert done_records[0]["logs"][0]["status"] == "success"
    detach_dir = xdg_dir / "inspect_ai" / "detach"
    assert list(detach_dir.glob("*.out")) == [output_file]


@pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX socket paths")
def test_eval_detach_fails_when_control_bind_fails(short_data_dir: Path) -> None:
    """A launch record with control null is a failed handoff, not success.

    When the control server fails to bind (here: a data dir long enough
    that the AF_UNIX socket path exceeds the OS limit), the detached eval
    could be neither observed nor cancelled while running — so the
    launcher must terminate it and exit non-zero instead of emitting the
    launch record, preserving "exit 0 ⇔ eval running detached and
    monitorable".
    """
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(TASK_FILE)
    # AF_UNIX socket paths are limited to ~104-108 bytes; a data dir this
    # long makes the control-server bind fail while regular file paths
    # (e.g. the detach output file) are unaffected
    env = {**os.environ, "XDG_DATA_HOME": str(short_data_dir / ("x" * 150))}

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "inspect_ai._cli.main",
            "eval",
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            str(short_data_dir / "logs"),
            "--detach",
        ],
        cwd=short_data_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert result.returncode != 0
    assert result.stdout.strip() == ""
    assert "control endpoint did not bind" in result.stderr
    # the terminated child's pid is reported so nothing dangles silently
    pid_match = re.search(r"pid (\d+)", result.stderr)
    assert pid_match is not None, result.stderr
    assert _wait_for_pid_exit(int(pid_match.group(1)), timeout=60)


SLOW_IMPORT_TASK_FILE = """
import time

time.sleep(60)

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.solver import generate


@task
def handoff_cli_task():
    return Task(dataset=[Sample(input="x", target="y")], solver=[generate()])
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_eval_detach_sigterm_terminates_child(short_data_dir: Path) -> None:
    """SIGTERM during the wait mirrors Ctrl+C: child terminated, exit 143.

    ``timeout 10m inspect eval --detach …`` (or a CI cancellation) delivers
    SIGTERM to the launcher mid-wait; without a handler the launcher would
    die leaving the detached child running with no launch record emitted —
    the third state the handoff contract rules out. The slow-import task
    holds the child pre-launch-record so the wait window is wide.
    """
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(SLOW_IMPORT_TASK_FILE)
    xdg_dir = short_data_dir / "xdg"
    env = {**os.environ, "XDG_DATA_HOME": str(xdg_dir)}

    launcher = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "inspect_ai._cli.main",
            "eval",
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            str(short_data_dir / "logs"),
            "--detach",
        ],
        cwd=short_data_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # the launcher allocates the output file just before spawning the
        # child and installs the SIGTERM handler right after; once the file
        # exists (plus a grace period) the handler is reliably in place
        detach_dir = xdg_dir / "inspect_ai" / "detach"
        deadline = time.time() + 120
        while time.time() < deadline and not list(detach_dir.glob("*.out")):
            time.sleep(0.1)
        assert list(detach_dir.glob("*.out")), "detach output file never appeared"
        time.sleep(1.0)

        launcher.send_signal(signal.SIGTERM)
        stdout, stderr = launcher.communicate(timeout=60)
    except BaseException:
        launcher.kill()
        raise

    assert launcher.returncode == 143, stderr
    assert stdout.strip() == ""
    pid_match = re.search(r"pid (\d+)", stderr)
    assert pid_match is not None, stderr
    assert _wait_for_pid_exit(int(pid_match.group(1)), timeout=60), (
        "detached child still running after SIGTERM to the launcher"
    )


# --- launch-time ctl pointer ---------------------------------------------------


def _run_eval_human(
    short_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    display: str,
    extra_args: list[str] | None = None,
) -> Result:
    """Run ``inspect eval`` (no ``--json``) with the given display mode."""
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(TASK_FILE)

    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_command,
        [
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            str(short_data_dir / "logs"),
            "--display",
            display,
            *(extra_args or []),
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    return result


def _run_eval_set_human(
    short_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str] | None = None,
) -> Result:
    """Run ``inspect eval-set`` (no ``--json``) with the plain display."""
    task_path = short_data_dir / "handoff_cli_task.py"
    task_path.write_text(TASK_FILE)

    monkeypatch.chdir(short_data_dir)

    runner = cli_runner()
    result = runner.invoke(
        eval_set_command,
        [
            task_path.name,
            "--model",
            "mockllm/model",
            "--log-dir",
            str(short_data_dir / "logs"),
            "--display",
            "plain",
            *(extra_args or []),
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    return result


def test_ctl_pointer_printed_once_on_plain_cli_run(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """A human CLI run prints the observe pointer to stderr, exactly once."""
    result = _run_eval_human(short_data_dir, monkeypatch, "plain")
    assert result.stderr.count(CTL_POINTER) == 1
    assert CTL_POINTER not in result.stdout


def test_ctl_pointer_absent_under_display_none(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """``--display none`` is how quiet is spelled — the pointer honors it."""
    result = _run_eval_human(short_data_dir, monkeypatch, "none")
    assert CTL_POINTER not in result.stderr
    assert CTL_POINTER not in result.stdout


def test_ctl_pointer_absent_under_json(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """Under ``--json`` the launch record already carries the control block.

    Stdout stays NDJSON-clean by construction (``_run_eval_json`` parses
    every line); the pointer must not appear on stderr either.
    """
    result = _run_eval_json(short_data_dir, monkeypatch, [])
    assert CTL_POINTER not in result.stderr


def test_ctl_pointer_absent_when_server_disabled(
    short_data_dir: Path, monkeypatch: pytest.MonkeyPatch, fresh_display: None
) -> None:
    """``--ctl-server=false`` leaves nothing to observe — no pointer."""
    result = _run_eval_human(
        short_data_dir, monkeypatch, "plain", ["--ctl-server=false"]
    )
    assert CTL_POINTER not in result.stderr


def test_ctl_pointer_absent_from_direct_eval_call(
    short_data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bare ``eval()`` never arms the pointer — it is a CLI launch concern.

    Notebooks, scripts, and test suites call ``eval()`` with the default
    ``full`` display, so display-mode gating alone would spray the pointer
    onto their stderr; the CLI-entry arm is what keeps them clean.
    """
    log_dir = str(short_data_dir / "logs")
    inspect_ai.eval(handoff_task(), model="mockllm/model", log_dir=log_dir)
    captured = capsys.readouterr()
    assert CTL_POINTER not in captured.err
    assert CTL_POINTER not in captured.out


def test_ctl_pointer_printed_once_for_keep_alive_eval_set(
    short_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    fresh_display: None,
    parkless_keep_alive: None,
) -> None:
    """A keep-alive eval-set binds twice (run + park) but prints once.

    The park calls the same print helper as the run's bind; the
    once-per-process latch makes the second call a no-op.
    """
    result = _run_eval_set_human(short_data_dir, monkeypatch, ["--ctl-server=keep"])
    assert result.stderr.count(CTL_POINTER) == 1


def test_ctl_pointer_printed_at_all_reused_park(
    short_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    fresh_display: None,
    parkless_keep_alive: None,
) -> None:
    """When every task is reused, the park's bind is the only one — it prints.

    No eval runs, so the run-level bind site never fires; the park still
    binds a queryable control surface (the reused EvalStates show in
    ``inspect ctl task list``), so the pointer must come from the park.
    """
    first = _run_eval_set_human(short_data_dir, monkeypatch)
    assert first.stderr.count(CTL_POINTER) == 1

    second = _run_eval_set_human(short_data_dir, monkeypatch, ["--ctl-server=keep"])
    assert second.stderr.count(CTL_POINTER) == 1


@pytest.fixture
def armed_ctl_pointer() -> Iterator[None]:
    """Arm the pointer for a direct ``print_ctl_pointer`` call, then disarm."""
    set_ctl_pointer_armed(True)
    try:
        yield
    finally:
        set_ctl_pointer_armed(False)


def test_ctl_pointer_gated_off_under_textual_display(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    armed_ctl_pointer: None,
) -> None:
    """The gate checks the display implementation: textual owns the terminal.

    A real textual run needs a TTY, which no test here has — so exercise
    the gate predicate directly against a forced ``TextualDisplay`` (its
    constructor is trivial; the app only exists inside ``run_task_app``).
    """
    import inspect_ai._display.core.active as active_mod
    import inspect_ai.util._display as display_mod
    from inspect_ai._display.textual.display import TextualDisplay

    monkeypatch.setattr(display_mod, "_display_type", "full")
    monkeypatch.setattr(active_mod, "_active_display", TextualDisplay())

    print_ctl_pointer("/tmp/ctl.sock")
    assert capsys.readouterr().err == ""


def test_ctl_pointer_admitted_before_display_resolves(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    armed_ctl_pointer: None,
) -> None:
    """An unresolved display (the all-reused park's case) admits the pointer.

    When no eval ran, ``task_display()`` was never called, so the active
    display is still ``None`` — that must read as "not the textual app",
    not suppress the only bind's pointer.
    """
    import inspect_ai._display.core.active as active_mod
    import inspect_ai.util._display as display_mod

    monkeypatch.setattr(display_mod, "_display_type", "full")
    monkeypatch.setattr(active_mod, "_active_display", None)

    print_ctl_pointer("/tmp/ctl.sock")
    assert CTL_POINTER in capsys.readouterr().err


def test_ctl_pointer_requires_bound_socket(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    armed_ctl_pointer: None,
) -> None:
    """A disabled or bind-failed server (``None`` socket) prints nothing."""
    import inspect_ai._display.core.active as active_mod
    import inspect_ai.util._display as display_mod

    monkeypatch.setattr(display_mod, "_display_type", "full")
    monkeypatch.setattr(active_mod, "_active_display", None)

    print_ctl_pointer(None)
    assert CTL_POINTER not in capsys.readouterr().err
