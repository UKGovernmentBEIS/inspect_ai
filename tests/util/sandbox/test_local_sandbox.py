import os
import threading
import warnings
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from inspect_ai.util import OutputLimitExceededError, SandboxUserUnsupportedError
from inspect_ai.util._sandbox._cli import SANDBOX_CLI
from inspect_ai.util._sandbox.limits import (
    override_max_read_file_size,
    verify_read_file_size,
)
from inspect_ai.util._sandbox.local import LocalSandboxEnvironment
from inspect_ai.util._subprocess import ExecResult


@pytest.mark.parametrize(
    "effective_uid, user, requested_uid, supported",
    [
        (1000, None, None, True),
        (1000, "1000", None, True),
        (1000, "current", 1000, True),
        (0, "root", 0, True),
        (0, "0", None, True),
        (1000, "root", 0, False),
        (1000, "0", None, False),
        (0, "other", 1000, False),
        (1000, "missing", None, False),
        (1000, "", None, False),
    ],
)
async def test_local_exec_requires_current_user(
    monkeypatch: pytest.MonkeyPatch,
    effective_uid: int,
    user: str | None,
    requested_uid: int | None,
    supported: bool,
) -> None:
    if os.name != "posix":
        pytest.skip("requires POSIX user identities")
    import pwd

    def lookup(name: str) -> pwd.struct_passwd:
        assert name == user
        assert not name.isdecimal()
        if requested_uid is None:
            raise KeyError(name)
        return pwd.struct_passwd((name, "", requested_uid, 1000, "", "/tmp", "/bin/sh"))

    monkeypatch.setattr(os, "geteuid", lambda: effective_uid)
    monkeypatch.setattr(pwd, "getpwnam", lookup)
    run = AsyncMock(return_value=ExecResult(True, 0, "", ""))
    monkeypatch.setattr("inspect_ai.util._sandbox.local.subprocess", run)
    sandbox = LocalSandboxEnvironment()
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            if supported:
                assert (await sandbox.exec(["command"], user=user)).success
                run.assert_awaited_once()
            else:
                with pytest.raises(SandboxUserUnsupportedError, match=repr(user)):
                    await sandbox.exec(["command"], user=user)
                run.assert_not_awaited()
        assert not caught
    finally:
        sandbox.directory.cleanup()


async def test_local_exec_missing_executable_returns_failed_result() -> None:
    sandbox = LocalSandboxEnvironment()
    try:
        result = await sandbox.exec(["inspect-no-such-executable", "arg"])
        assert not result.success
        assert result.returncode == 127
        assert result.stdout == ""
        assert "inspect-no-such-executable" in result.stderr

        # a missing or non-directory cwd and a non-executable file still raise
        with pytest.raises(FileNotFoundError):
            await sandbox.exec(["true"], cwd="no-such-dir")
        with pytest.raises(FileNotFoundError):
            await sandbox.exec(["true"], cwd="/inspect-no-such-dir")
        await sandbox.write_file("not-a-dir", "x")
        with pytest.raises(NotADirectoryError):
            await sandbox.exec(["true"], cwd="not-a-dir")
        await sandbox.write_file("not-executable", "#!/bin/sh\n")
        with pytest.raises(PermissionError):
            await sandbox.exec(["./not-executable"])
    finally:
        sandbox.directory.cleanup()


async def test_local_sandbox_scopes_server_dir_per_instance() -> None:
    sandbox_a = LocalSandboxEnvironment()
    sandbox_b = LocalSandboxEnvironment()
    try:
        run = AsyncMock(return_value=ExecResult(True, 0, "", ""))
        with patch("inspect_ai.util._sandbox.local.subprocess", run):
            await sandbox_a.exec([SANDBOX_CLI, "start-server"])
            await sandbox_b.exec([SANDBOX_CLI, "start-server"])

        expected_a = str(Path(sandbox_a.directory.name) / "sandbox-tools")
        expected_b = str(Path(sandbox_b.directory.name) / "sandbox-tools")
        assert run.await_args_list[0].kwargs["env"] == {
            "INSPECT_SANDBOX_TOOLS_DIR": expected_a
        }
        assert run.await_args_list[1].kwargs["env"] == {
            "INSPECT_SANDBOX_TOOLS_DIR": expected_b
        }
        assert expected_a != expected_b
    finally:
        sandbox_a.directory.cleanup()
        sandbox_b.directory.cleanup()


async def test_local_sandbox_server_dir_cannot_be_overridden() -> None:
    sandbox = LocalSandboxEnvironment()
    try:
        run = AsyncMock(return_value=ExecResult(True, 0, "", ""))
        with patch("inspect_ai.util._sandbox.local.subprocess", run):
            await sandbox.exec(
                [SANDBOX_CLI, "start-server"],
                env={"INSPECT_SANDBOX_TOOLS_DIR": "/tmp/shared-sandbox-tools"},
            )

        call = run.await_args
        assert call is not None
        assert call.kwargs["env"] == {
            "INSPECT_SANDBOX_TOOLS_DIR": str(
                Path(sandbox.directory.name) / "sandbox-tools"
            )
        }
    finally:
        sandbox.directory.cleanup()


async def test_local_sandbox_does_not_inject_server_dir_into_user_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("INSPECT_SANDBOX_TOOLS_DIR", raising=False)
    sandbox = LocalSandboxEnvironment()
    try:
        result = await sandbox.exec(
            ["sh", "-c", 'printf %s "${INSPECT_SANDBOX_TOOLS_DIR-unset}"']
        )

        assert result.stdout == "unset"
    finally:
        sandbox.directory.cleanup()


async def test_sample_cleanup_stops_server_before_removing_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = LocalSandboxEnvironment()
    directory = Path(sandbox.directory.name)

    async def assert_directory_exists(*, timeout: int) -> None:
        assert directory.exists()

    stop_server = AsyncMock(side_effect=assert_directory_exists)
    monkeypatch.setattr(sandbox, "_stop_sandbox_tools", stop_server, raising=False)

    await LocalSandboxEnvironment.sample_cleanup(
        task_name="test",
        config=None,
        environments={"default": sandbox},
        interrupted=False,
    )

    stop_server.assert_awaited_once_with(
        timeout=LocalSandboxEnvironment._SANDBOX_TOOLS_STOP_TIMEOUT
    )
    assert not directory.exists()


async def test_sample_cleanup_removes_directory_when_server_stop_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = LocalSandboxEnvironment()
    directory = Path(sandbox.directory.name)
    stop_server = AsyncMock(side_effect=RuntimeError("shutdown failed"))
    monkeypatch.setattr(sandbox, "_stop_sandbox_tools", stop_server, raising=False)

    with patch("inspect_ai.util._sandbox.local.logger") as logger:
        await LocalSandboxEnvironment.sample_cleanup(
            task_name="test",
            config=None,
            environments={"default": sandbox},
            interrupted=True,
        )

    assert not directory.exists()
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args == (
        "Failed to stop local sandbox-tools server: %s",
        stop_server.side_effect,
    )


async def test_interrupted_sample_cleanup_uses_short_server_stop_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = LocalSandboxEnvironment()
    stop_server = AsyncMock()
    monkeypatch.setattr(sandbox, "_stop_sandbox_tools", stop_server, raising=False)

    await LocalSandboxEnvironment.sample_cleanup(
        task_name="test",
        config=None,
        environments={"default": sandbox},
        interrupted=True,
    )

    stop_server.assert_awaited_once_with(
        timeout=LocalSandboxEnvironment._INTERRUPTED_SANDBOX_TOOLS_STOP_TIMEOUT
    )


async def test_sample_cleanup_without_server_is_idempotent() -> None:
    sandbox = LocalSandboxEnvironment()

    await LocalSandboxEnvironment.sample_cleanup(
        task_name="test",
        config=None,
        environments={"default": sandbox},
        interrupted=False,
    )
    await LocalSandboxEnvironment.sample_cleanup(
        task_name="test",
        config=None,
        environments={"default": sandbox},
        interrupted=True,
    )


async def test_sample_cleanup_ignores_unrelated_sandbox_tools_directory() -> None:
    sandbox = LocalSandboxEnvironment()
    Path(sandbox.directory.name, "sandbox-tools").mkdir()
    run = AsyncMock(return_value=ExecResult(True, 0, "", ""))

    with patch("inspect_ai.util._sandbox.local.subprocess", run):
        await LocalSandboxEnvironment.sample_cleanup(
            task_name="test",
            config=None,
            environments={"default": sandbox},
            interrupted=False,
        )

    run.assert_not_awaited()


async def test_sample_cleanup_continues_after_server_stop_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failing = LocalSandboxEnvironment()
    succeeding = LocalSandboxEnvironment()
    failing_directory = Path(failing.directory.name)
    succeeding_directory = Path(succeeding.directory.name)
    failing_stop = AsyncMock(side_effect=RuntimeError("shutdown failed"))
    succeeding_stop = AsyncMock()
    monkeypatch.setattr(failing, "_stop_sandbox_tools", failing_stop)
    monkeypatch.setattr(succeeding, "_stop_sandbox_tools", succeeding_stop)

    with patch("inspect_ai.util._sandbox.local.logger") as logger:
        await LocalSandboxEnvironment.sample_cleanup(
            task_name="test",
            config=None,
            environments={"failing": failing, "succeeding": succeeding},
            interrupted=True,
        )

    failing_stop.assert_awaited_once_with(
        timeout=LocalSandboxEnvironment._INTERRUPTED_SANDBOX_TOOLS_STOP_TIMEOUT
    )
    succeeding_stop.assert_awaited_once_with(
        timeout=LocalSandboxEnvironment._INTERRUPTED_SANDBOX_TOOLS_STOP_TIMEOUT
    )
    assert not failing_directory.exists()
    assert not succeeding_directory.exists()
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args == (
        "Failed to stop local sandbox-tools server: %s",
        failing_stop.side_effect,
    )


async def test_local_read_file_limit_applies_to_file_grown_after_size_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = LocalSandboxEnvironment()

    def verify_then_grow(file: str) -> None:
        verify_read_file_size(file)
        with open(file, "ab") as f:
            f.write(b"y" * 8)

    try:
        monkeypatch.setattr(
            "inspect_ai.util._sandbox.local.verify_read_file_size", verify_then_grow
        )
        with override_max_read_file_size(16):
            await sandbox.write_file("grown", b"x" * 16)
            with pytest.raises(OutputLimitExceededError):
                await sandbox.read_file("grown")
            await sandbox.write_file("grown", b"x" * 16)
            with pytest.raises(OutputLimitExceededError):
                await sandbox.read_file("grown", False)
            await sandbox.write_file("grown", b"x" * 8)
            assert await sandbox.read_file("grown", False) == b"x" * 8 + b"y" * 8
    finally:
        sandbox.directory.cleanup()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires named pipes")
async def test_local_read_file_collects_data_delivered_in_pieces() -> None:
    sandbox = LocalSandboxEnvironment()
    pieces = [b"ab", b"cd\r\n", b"ef"]

    def write_pieces(path: Path) -> None:
        with open(path, "wb", buffering=0) as f:
            for piece in pieces:
                f.write(piece)

    try:
        for limit, over in [(8, False), (7, True)]:
            pipe = Path(sandbox.directory.name) / f"pipe{limit}"
            os.mkfifo(pipe)
            writer = threading.Thread(target=write_pieces, args=(pipe,), daemon=True)
            writer.start()
            try:
                with override_max_read_file_size(limit):
                    if over:
                        with pytest.raises(OutputLimitExceededError):
                            await sandbox.read_file(pipe.name)
                    else:
                        assert await sandbox.read_file(pipe.name) == "abcd\r\nef"
            finally:
                writer.join(timeout=10)
            assert not writer.is_alive()
    finally:
        sandbox.directory.cleanup()


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="requires pseudo-terminals")
@pytest.mark.parametrize("text", [True, False])
async def test_local_read_file_stops_at_end_of_file_on_open_terminal(
    text: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = LocalSandboxEnvironment()
    # a session leader would adopt the terminal and be killed when it closes
    monkeypatch.setattr(
        "inspect_ai.util._sandbox.local.open",
        partial(open, opener=lambda path, flags: os.open(path, flags | os.O_NOCTTY)),
        raising=False,
    )
    hung = threading.Event()

    def hang_up() -> None:
        # ends a read that is still waiting, so a regression fails, not hangs
        hung.set()
        os.close(master)

    timer = threading.Timer(10, hang_up)
    master, slave = os.openpty()
    try:
        # one line, then the end-of-file character; the terminal stays open
        os.write(master, b"line\n\x04")
        timer.start()
        if text:
            assert await sandbox.read_file(os.ttyname(slave)) == "line\n"
        else:
            assert await sandbox.read_file(os.ttyname(slave), False) == b"line\n"
        assert not hung.is_set()
    finally:
        timer.cancel()
        if timer.ident is not None:  # it was started
            timer.join()
        if not hung.is_set():
            os.close(master)
        os.close(slave)
        sandbox.directory.cleanup()


@pytest.mark.skipif(
    not Path("/proc/self/status").exists(), reason="requires a /proc filesystem"
)
async def test_local_read_file_limit_applies_when_stat_size_is_zero() -> None:
    sandbox = LocalSandboxEnvironment()
    try:
        # stat() reports 0 bytes for a /proc entry whatever its content
        os.symlink("/proc/self/status", Path(sandbox.directory.name) / "status")
        with override_max_read_file_size(16):
            with pytest.raises(OutputLimitExceededError):
                await sandbox.read_file("status")
    finally:
        sandbox.directory.cleanup()


async def test_local_read_file_preserves_newlines_and_bytes() -> None:
    sandbox = LocalSandboxEnvironment()
    try:
        await sandbox.write_file("crlf", b"a\r\nb\n")
        with override_max_read_file_size(5):
            assert await sandbox.read_file("crlf") == "a\r\nb\n"
            assert await sandbox.read_file("crlf", False) == b"a\r\nb\n"
        # the limit counts bytes, and a multibyte character may end exactly on it
        await sandbox.write_file("accented", "\u00e9" * 8)
        with override_max_read_file_size(16):
            assert await sandbox.read_file("accented") == "\u00e9" * 8
        # a limit too large to ask for in a single read
        with override_max_read_file_size(2**63 - 1):
            assert await sandbox.read_file("accented") == "\u00e9" * 8
        await sandbox.write_file("invalid", b"\xff")
        with pytest.raises(UnicodeDecodeError):
            await sandbox.read_file("invalid")
    finally:
        sandbox.directory.cleanup()
