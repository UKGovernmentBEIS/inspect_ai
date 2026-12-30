"""Tests for atomic write utilities."""

import os
import stat
import sys
from pathlib import Path
from typing import Literal, NamedTuple
from unittest import mock

import pytest
from test_helpers.utils import symlink_or_skip

from inspect_ai._util import atomic_write as atomic_write_module
from inspect_ai._util.atomic_write import (
    LinkRefusedError,
    atomic_write,
    atomic_write_bytes,
    atomic_write_bytes_in_directory,
)
from inspect_ai._util.nofollow import Directory
from inspect_ai.log import EvalLog, EvalSample, read_eval_log, write_eval_log
from inspect_ai.log._recorders.recorder import SampleRecordKey


class TestAtomicWriteBasics:
    """Test basic atomic write functionality."""

    def test_atomic_write_success(self, tmp_path: Path) -> None:
        """Test successful atomic write creates file with correct content."""
        target = tmp_path / "test.dat"
        data = b"Hello, World!"

        with atomic_write(str(target)) as f:
            f.write(data)

        assert target.exists()
        assert target.read_bytes() == data

    def test_atomic_write_bytes_convenience(self, tmp_path: Path) -> None:
        """Test atomic_write_bytes convenience function."""
        target = tmp_path / "test.dat"
        data = b"Test data"

        atomic_write_bytes(str(target), data)

        assert target.read_bytes() == data

    def test_atomic_write_replaces_existing(self, tmp_path: Path) -> None:
        """Test atomic write replaces existing file."""
        target = tmp_path / "test.dat"
        target.write_bytes(b"Old data")

        new_data = b"New data"
        with atomic_write(str(target)) as f:
            f.write(new_data)

        assert target.read_bytes() == new_data

    def test_atomic_write_empty_file(self, tmp_path: Path) -> None:
        """Test atomic write with no data creates empty file."""
        target = tmp_path / "empty.dat"

        with atomic_write(str(target)):
            pass  # Don't write anything

        assert target.exists()
        assert target.stat().st_size == 0


class TestAtomicWriteFailureHandling:
    """Test atomic write failure scenarios and cleanup."""

    def test_temp_file_cleaned_up_on_success(self, tmp_path: Path) -> None:
        """Test temp files are removed after successful write."""
        target = tmp_path / "test.dat"

        with atomic_write(str(target)) as f:
            f.write(b"data")

        # No temp files should remain
        temp_files = list(tmp_path.glob(".inspect_tmp_*"))
        assert len(temp_files) == 0

    def test_temp_file_cleaned_up_on_exception(self, tmp_path: Path) -> None:
        """Test temp files are removed when exception raised."""
        target = tmp_path / "test.dat"

        with pytest.raises(ValueError):
            with atomic_write(str(target)) as f:
                f.write(b"partial data")
                raise ValueError("Simulated error")

        # Temp file should be cleaned up
        temp_files = list(tmp_path.glob(".inspect_tmp_*"))
        assert len(temp_files) == 0

        # Target file should not exist (write didn't complete)
        assert not target.exists()

    def test_target_unchanged_on_exception(self, tmp_path: Path) -> None:
        """Test original file unchanged if write fails."""
        target = tmp_path / "test.dat"
        original_data = b"Original data"
        target.write_bytes(original_data)

        with pytest.raises(RuntimeError):
            with atomic_write(str(target)) as f:
                f.write(b"New data")
                raise RuntimeError("Simulated failure")

        # Original file should be unchanged
        assert target.read_bytes() == original_data

    def test_disk_full_simulation(self, tmp_path: Path) -> None:
        """Test behavior when disk fills during write (simulated)."""
        target = tmp_path / "test.dat"

        # Mock os.replace to simulate disk full
        with mock.patch(
            "os.replace", side_effect=OSError(28, "No space left on device")
        ):
            with pytest.raises(OSError) as exc_info:
                with atomic_write(str(target)) as f:
                    f.write(b"data")

            assert "No space left on device" in str(exc_info.value)

        # Target file should not exist
        assert not target.exists()


class TestAtomicWriteDurability:
    """Test fsync and durability guarantees."""

    def test_fsync_called_when_enabled(self, tmp_path: Path) -> None:
        """Test fsync is called when fsync=True."""
        target = tmp_path / "test.dat"

        with mock.patch("os.fsync") as mock_fsync:
            with atomic_write(str(target), fsync=True) as f:
                f.write(b"data")

            # fsync should have been called
            assert mock_fsync.called

    def test_fsync_not_called_when_disabled(self, tmp_path: Path) -> None:
        """Test fsync is not called when fsync=False."""
        target = tmp_path / "test.dat"

        with mock.patch("os.fsync") as mock_fsync:
            with atomic_write(str(target), fsync=False) as f:
                f.write(b"data")

            # fsync should NOT have been called
            assert not mock_fsync.called


class TestAtomicWriteEdgeCases:
    """Test edge cases and corner scenarios."""

    def test_large_file(self, tmp_path: Path) -> None:
        """Test atomic write with moderately large file."""
        target = tmp_path / "large.dat"
        size = 10 * 1024 * 1024  # 10 MB

        # Write in chunks to avoid memory issues
        with atomic_write(str(target)) as f:
            chunk = b"x" * (1024 * 1024)  # 1 MB chunk
            for _ in range(10):
                f.write(chunk)

        assert target.stat().st_size == size

    def test_unicode_filename(self, tmp_path: Path) -> None:
        """Test atomic write with unicode filename."""
        target = tmp_path / "test_文件_data.dat"

        with atomic_write(str(target)) as f:
            f.write(b"data")

        assert target.exists()

    def test_relative_path(self, tmp_path: Path) -> None:
        """Test atomic write with relative path."""
        # Change to tmp_path
        original_cwd = os.getcwd()
        os.chdir(tmp_path)

        try:
            target = "test.dat"
            with atomic_write(target) as f:
                f.write(b"data")

            assert Path(target).exists()
        finally:
            os.chdir(original_cwd)


class TestAtomicWriteInvalidInputs:
    """Test error handling for invalid inputs."""

    def test_creates_missing_parent_directory(self, tmp_path: Path) -> None:
        """Parent directories are auto-created (matches fsspec's local writer)."""
        target = tmp_path / "a" / "b" / "c.dat"

        with atomic_write(str(target)) as f:
            f.write(b"data")

        assert target.read_bytes() == b"data"

    def test_missing_parent_directory_not_created_when_asked(
        self, tmp_path: Path
    ) -> None:
        """With ``make_parents=False`` a missing parent fails the write."""
        target = tmp_path / "a" / "c.dat"

        with pytest.raises(FileNotFoundError):
            atomic_write_bytes(str(target), b"data", make_parents=False)

        assert not (tmp_path / "a").exists()

    def test_remote_path_rejected(self) -> None:
        """Remote paths must be rejected — use AsyncFilesystem instead."""
        with pytest.raises(ValueError, match="local"):
            with atomic_write("s3://bucket/some/key.bin"):
                pass


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX mode bits don't apply on Windows",
)
class TestAtomicWriteFileMode:
    """Test mode preservation (POSIX only).

    On Windows os.chmod only honours the read-only bit, so these
    assertions are skipped there.
    """

    def test_preserves_existing_file_mode(self, tmp_path: Path) -> None:
        """Overwriting an existing file preserves its prior mode."""
        target = tmp_path / "existing.dat"
        target.write_bytes(b"old")
        os.chmod(target, 0o664)

        with atomic_write(str(target)) as f:
            f.write(b"new")

        assert stat.S_IMODE(target.stat().st_mode) == 0o664
        assert target.read_bytes() == b"new"

    def test_mode_of_a_replaced_entry_that_is_not_a_file_is_kept(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "log.eval"
        os.mkfifo(target, 0o600)

        umask = os.umask(0o022)
        try:
            atomic_write_bytes(str(target), b"new")
        finally:
            os.umask(umask)

        assert target.read_bytes() == b"new"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_setuid_and_setgid_of_a_replaced_file_are_not_kept(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "log.eval"
        target.write_bytes(b"old")
        os.chmod(target, 0o6755)

        atomic_write_bytes(str(target), b"new")

        assert stat.S_IMODE(target.stat().st_mode) == 0o755

    def test_existing_mode_applies_before_anything_is_written(
        self, tmp_path: Path
    ) -> None:
        """The temp file is never readable more widely than the target."""
        target = tmp_path / "private.dat"
        target.write_bytes(b"old")
        os.chmod(target, 0o600)
        umask = os.umask(0o022)
        try:
            # created with the mode, not created wider and then narrowed
            with mock.patch("os.fchmod"):
                with atomic_write(str(target)) as f:
                    (temp,) = tmp_path.glob(".inspect_tmp_*")
                    assert stat.S_IMODE(temp.stat().st_mode) == 0o600
                    f.write(b"new")
        finally:
            os.umask(umask)

        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_mode_the_umask_removes_is_restored_after_the_write(
        self, tmp_path: Path
    ) -> None:
        """Until its data is written the temp file has the umask applied."""
        target = tmp_path / "existing.dat"
        target.write_bytes(b"old")
        os.chmod(target, 0o644)
        umask = os.umask(0o077)
        try:
            with atomic_write(str(target)) as f:
                (temp,) = tmp_path.glob(".inspect_tmp_*")
                f.write(b"new")
                f.flush()
                assert stat.S_IMODE(temp.stat().st_mode) == 0o600
        finally:
            os.umask(umask)

        assert stat.S_IMODE(target.stat().st_mode) == 0o644

    @pytest.mark.parametrize("fsync", [True, False])
    def test_mode_is_restored_after_buffered_data_is_written(
        self, tmp_path: Path, fsync: bool
    ) -> None:
        target = tmp_path / "existing.dat"
        target.write_bytes(b"old")
        os.chmod(target, 0o644)
        sizes: list[int] = []
        fchmod = os.fchmod

        def record_size(fd: int, mode: int) -> None:
            sizes.append(os.fstat(fd).st_size)
            fchmod(fd, mode)

        umask = os.umask(0o077)
        try:
            with mock.patch("os.fchmod", side_effect=record_size):
                atomic_write_bytes(str(target), b"new data", fsync=fsync)
        finally:
            os.umask(umask)

        assert sizes == [len(b"new data")]
        assert stat.S_IMODE(target.stat().st_mode) == 0o644

    def test_error_reading_the_existing_mode_is_raised(self, tmp_path: Path) -> None:
        target = tmp_path / "existing.dat"
        target.write_bytes(b"old")

        with mock.patch("os.lstat", side_effect=OSError(5, "Input/output error")):
            with pytest.raises(OSError, match="Input/output error"):
                atomic_write_bytes(str(target), b"new")

        assert target.read_bytes() == b"old"
        assert not list(tmp_path.glob(".inspect_tmp_*"))

    def test_new_file_uses_umask_default(self, tmp_path: Path) -> None:
        """New files use 0o666 & ~umask (matches open(..., 'wb'))."""
        target = tmp_path / "new.dat"
        umask = os.umask(0)
        os.umask(umask)
        expected = 0o666 & ~umask

        with atomic_write(str(target)) as f:
            f.write(b"x")

        assert stat.S_IMODE(target.stat().st_mode) == expected

    def test_mode_applies_to_new_and_existing_files(self, tmp_path: Path) -> None:
        """An explicit mode is used at creation, never a looser one."""
        new = tmp_path / "new.dat"
        existing = tmp_path / "existing.dat"
        existing.write_bytes(b"old")
        os.chmod(existing, 0o644)
        umask = os.umask(0o022)
        try:
            # created with the mode, not loosened then tightened
            with mock.patch("os.chmod") as chmod, mock.patch("os.fchmod") as fchmod:
                atomic_write_bytes(str(new), b"x", mode=0o600)
                atomic_write_bytes(str(existing), b"y", mode=0o600)
            chmod.assert_not_called()
            fchmod.assert_not_called()
        finally:
            os.umask(umask)

        assert stat.S_IMODE(new.stat().st_mode) == 0o600
        assert stat.S_IMODE(existing.stat().st_mode) == 0o600


class TestAtomicWriteInterruption:
    """Test interruption handling."""

    def test_exception_during_write(self, tmp_path: Path) -> None:
        """Test exception raised during write to temp file."""
        target = tmp_path / "test.dat"

        with pytest.raises(RuntimeError):
            with atomic_write(str(target)) as f:
                f.write(b"partial")
                raise RuntimeError("Simulated crash")

        # No corruption
        assert not target.exists()
        temp_files = list(tmp_path.glob(".inspect_tmp_*"))
        assert len(temp_files) == 0

    def test_keyboard_interrupt_during_write(self, tmp_path: Path) -> None:
        """KeyboardInterrupt propagates AND the temp file is cleaned up.

        The cleanup handler catches BaseException (not just Exception) so a
        Ctrl-C mid-write doesn't leave an orphaned .inspect_tmp_* file beside
        the log — eval runs are interrupted often. The interrupt still
        propagates and the target is left untouched.
        """
        target = tmp_path / "test.dat"

        with pytest.raises(KeyboardInterrupt):
            with atomic_write(str(target)) as f:
                f.write(b"partial")
                raise KeyboardInterrupt()

        assert not target.exists()
        temp_files = list(tmp_path.glob(".inspect_tmp_*"))
        assert len(temp_files) == 0, "Ctrl-C should not leak a temp file"


class _Link(NamedTuple):
    link: Path
    referent: Path


def _link_outside(tmp_path: Path, name: str, referent_exists: bool) -> _Link:
    """Link `name` in a log directory to a file outside it.

    Skips where the platform does not let this user create links.
    """
    log_dir = tmp_path / "logs"
    log_dir.mkdir(exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    referent = outside / "referent"
    if referent_exists:
        referent.write_bytes(b"original")
    link = log_dir / name
    link.unlink(missing_ok=True)
    symlink_or_skip(link, referent)
    return _Link(link=link, referent=referent)


def _assert_not_followed(link: Path, referent: Path, referent_exists: bool) -> None:
    if referent_exists:
        assert referent.read_bytes() == b"original"
    assert [path.name for path in referent.parent.iterdir()] == (
        ["referent"] if referent_exists else []
    )
    assert not list(link.parent.glob(".inspect_tmp_*"))


def _assert_replaced_not_followed(
    link: Path, referent: Path, referent_exists: bool
) -> None:
    assert not link.is_symlink() and link.is_file()
    _assert_not_followed(link, referent, referent_exists)


def _assert_refused_not_followed(
    link: Path, referent: Path, referent_exists: bool
) -> None:
    assert link.is_symlink()
    assert [path.name for path in link.parent.iterdir()] == [link.name]
    _assert_not_followed(link, referent, referent_exists)


class TestAtomicWriteSymlinks:
    """A link at the target is refused or replaced, never written through."""

    @pytest.mark.parametrize("referent_exists", [True, False])
    def test_link_at_the_target_is_refused(
        self, tmp_path: Path, referent_exists: bool
    ) -> None:
        link, referent = _link_outside(tmp_path, "link.log", referent_exists)

        with pytest.raises(LinkRefusedError) as refused:
            atomic_write_bytes(str(link), b"new")

        assert str(refused.value) == f"{link} is a symbolic link."
        _assert_refused_not_followed(link, referent, referent_exists)

    @pytest.mark.parametrize("referent_exists", [True, False])
    def test_link_made_after_the_write_starts_is_replaced(
        self, tmp_path: Path, referent_exists: bool
    ) -> None:
        # too late to be refused, and still not written through
        target = tmp_path / "logs" / "link.log"
        target.parent.mkdir()
        target.write_bytes(b"old")
        os.chmod(target, 0o600)

        with atomic_write(str(target)) as f:
            link, referent = _link_outside(tmp_path, "link.log", referent_exists)
            f.write(b"new")

        assert link.read_bytes() == b"new"
        if sys.platform != "win32":
            assert stat.S_IMODE(link.stat().st_mode) == 0o600
        _assert_replaced_not_followed(link, referent, referent_exists)

    def test_link_at_a_parent_directory_is_followed(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        log_dir = tmp_path / "logs"
        symlink_or_skip(log_dir, real, directory=True)

        atomic_write_bytes(str(log_dir / "log.dat"), b"new")

        assert log_dir.is_symlink()
        assert (real / "log.dat").read_bytes() == b"new"

    @pytest.mark.parametrize("referent", ["directory", "loop"])
    def test_link_to_a_directory_or_itself_is_refused(
        self, tmp_path: Path, referent: str
    ) -> None:
        directory = tmp_path / "directory"
        directory.mkdir()
        link = tmp_path / "link.json"
        symlink_or_skip(
            link,
            directory if referent == "directory" else link,
            directory=referent == "directory",
        )

        with pytest.raises(OSError, match="symbolic link"):
            atomic_write_bytes(str(link), b"new")

        assert link.is_symlink() and list(directory.iterdir()) == []

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
    def test_mode_is_set_on_the_open_file_not_by_name(self, tmp_path: Path) -> None:
        # a mode with an execute bit is never the default for a new file
        target = tmp_path / "existing.dat"
        target.write_bytes(b"old")
        os.chmod(target, 0o750)

        with mock.patch("os.chmod") as chmod:
            atomic_write_bytes(str(target), b"new")

        chmod.assert_not_called()
        assert stat.S_IMODE(target.stat().st_mode) == 0o750

    @pytest.mark.skipif(sys.platform == "win32", reason="simulates Windows on POSIX")
    def test_mode_is_not_kept_on_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows has no `os.fchmod` before Python 3.13
        target = tmp_path / "existing.dat"
        target.write_bytes(b"old")
        os.chmod(target, 0o750)
        monkeypatch.setattr(atomic_write_module, "_KEEPS_MODE", False)
        monkeypatch.delattr(os, "fchmod")

        atomic_write_bytes(str(target), b"new")

        assert target.read_bytes() == b"new"
        assert stat.S_IMODE(target.stat().st_mode) & 0o111 == 0


@pytest.fixture
def sample_log() -> EvalLog:
    # sync fixture: read_eval_log's sync wrapper cannot be called inside an
    # async (trio) test body, but fixtures run outside the async context
    log_file = Path(__file__).parent / "test_eval_log" / "log_formats.json"
    return read_eval_log(str(log_file))


class TestRecorderIntegration:
    """Local recorder writes must route through the atomic-write path.

    The recorders branch on ``filesystem(...).is_local()`` to pick atomic
    vs. remote writes; a regression in that branching would pass the
    unit tests above silently. Spying on ``os.replace`` proves the local
    write actually went temp-file-then-rename.
    """

    @pytest.mark.parametrize("format", ["eval", "json"])
    def test_local_write_is_atomic(
        self, sample_log: EvalLog, tmp_path: Path, format: Literal["eval", "json"]
    ) -> None:
        target = tmp_path / f"log.{format}"

        with mock.patch("os.replace", wraps=os.replace) as replace_spy:
            write_eval_log(sample_log, str(target), format=format)

        renamed_to = [
            Path(call.args[1]).resolve() for call in replace_spy.call_args_list
        ]
        assert target.resolve() in renamed_to, (
            f"local {format} write did not go through the atomic rename path"
        )

        # content survives the atomic path and no temp files leak
        written = read_eval_log(str(target), format=format)
        assert written.model_dump(exclude={"location"}) == sample_log.model_dump(
            exclude={"location"}
        )
        assert not list(tmp_path.glob(".inspect_tmp_*"))

    @pytest.mark.parametrize("referent_exists", [True, False])
    @pytest.mark.parametrize("format", ["eval", "json"])
    def test_log_write_refuses_a_link_at_the_log_path(
        self,
        sample_log: EvalLog,
        tmp_path: Path,
        format: Literal["eval", "json"],
        referent_exists: bool,
    ) -> None:
        link, referent = _link_outside(tmp_path, f"log.{format}", referent_exists)

        with pytest.raises(OSError, match="symbolic link"):
            write_eval_log(sample_log, str(link), format=format)

        _assert_refused_not_followed(link, referent, referent_exists)

    def test_header_only_json_write_at_a_link_writes_no_samples(
        self, sample_log: EvalLog, tmp_path: Path
    ) -> None:
        link, referent = _link_outside(tmp_path, "log.json", referent_exists=True)
        write_eval_log(sample_log, str(referent), format="json")
        linked_log = referent.read_bytes()

        header = read_eval_log(str(link), header_only=True)
        with pytest.raises(OSError, match="symbolic link"):
            write_eval_log(header, str(link), header_only=True)

        # the samples read through the link are not written beside it
        assert link.is_symlink()
        assert [path.name for path in link.parent.iterdir()] == [link.name]
        assert referent.read_bytes() == linked_log

    @pytest.mark.parametrize("format", ["eval", "json"])
    def test_log_is_written_through_a_linked_log_dir(
        self, sample_log: EvalLog, tmp_path: Path, format: Literal["eval", "json"]
    ) -> None:
        real = tmp_path / "real"
        real.mkdir()
        log_dir = tmp_path / "logs"
        symlink_or_skip(log_dir, real, directory=True)

        write_eval_log(sample_log, str(log_dir / f"log.{format}"), format=format)

        assert log_dir.is_symlink()
        assert [path.name for path in real.iterdir()] == [f"log.{format}"]

    @pytest.mark.parametrize("referent_exists", [True, False])
    async def test_flush_refuses_a_link_made_since_the_last_flush(
        self, tmp_path: Path, referent_exists: bool
    ) -> None:
        from inspect_ai.log._recorders.eval import ZipLogFile

        log_file = tmp_path / "logs" / "log.eval"
        log_file.parent.mkdir()
        log = ZipLogFile(str(log_file))
        await log.init(None, 0, [])
        await log.flush(fsync=False)
        assert log_file.is_file()

        link, referent = _link_outside(tmp_path, "log.eval", referent_exists)
        for fsync in (False, True):
            with pytest.raises(OSError, match="symbolic link"):
                await log.flush(fsync=fsync)
            _assert_refused_not_followed(link, referent, referent_exists)


class TestFlushDurability:
    """Intermediate flushes skip fsync; final writes force it.

    A full-file fsync on every buffered flush would stall the worker
    thread for seconds on large logs, so only finalization pays for
    crash-durability — intermediate snapshots keep the pre-atomic-write
    guarantee (none). Atomicity (temp file + rename) holds either way.
    """

    async def test_zip_flush_fsync_flag(self, tmp_path: Path) -> None:
        from inspect_ai.log._recorders.eval import ZipLogFile

        log = ZipLogFile(str(tmp_path / "log.eval"))
        await log.init(None, 0, [])

        with mock.patch("os.fsync") as fsync_spy:
            await log.flush(fsync=False)
        assert not fsync_spy.called, "intermediate flush must not fsync"

        with mock.patch("os.fsync") as fsync_spy:
            await log.flush(fsync=True)
        assert fsync_spy.called, "final flush must fsync"

    async def test_json_write_fsync_flag(
        self, sample_log: EvalLog, tmp_path: Path
    ) -> None:
        from inspect_ai.log._recorders.json import JSONRecorder

        target = str(tmp_path / "log.json")

        with mock.patch("os.fsync") as fsync_spy:
            await JSONRecorder._write_log_impl(target, sample_log, fsync=False)
        assert not fsync_spy.called, "intermediate flush must not fsync"

        with mock.patch("os.fsync") as fsync_spy:
            await JSONRecorder.write_log(target, sample_log)
        assert fsync_spy.called, "public write_log must stay durable"


class TestFlushPermissionError:
    """PermissionError on the atomic rename skips intermediate flushes only.

    On Windows os.replace() fails with PermissionError while a reader
    (e.g. the viewer) holds the log open. An intermediate snapshot flush
    (fsync=False) is skipped with a warning — the next flush retries
    naturally — while a final write (fsync=True) still raises so a
    broken log write never reports silent success.
    """

    async def test_zip_flush_permission_error(self, tmp_path: Path) -> None:
        from inspect_ai.log._recorders.eval import ZipLogFile

        target = tmp_path / "log.eval"
        log = ZipLogFile(str(target))
        await log.init(None, 0, [])

        # a streaming sample retained for the control channel: it must
        # survive a skipped flush (buffered_sample falls back to the
        # on-disk log once cleared, which a skipped flush hasn't written)
        sample = EvalSample(id="s1", epoch=1, input="x", target="y")
        log._streaming_samples[SampleRecordKey("s1", 1)] = sample

        locked = PermissionError(13, "The process cannot access the file")
        with mock.patch("os.replace", side_effect=locked):
            await log.flush(fsync=False)  # skipped, must not raise

        # target untouched and no temp files leaked by the skipped write
        assert not target.exists()
        assert not list(tmp_path.glob(".inspect_tmp_*"))
        assert await log.buffered_sample("s1", 1) is sample

        with mock.patch("os.replace", side_effect=locked):
            with pytest.raises(PermissionError):
                await log.flush(fsync=True)

        # a successful flush writes the log and releases the retained sample
        await log.flush(fsync=False)
        assert target.exists()
        assert await log.buffered_sample("s1", 1) is None

    async def test_json_write_permission_error(
        self, sample_log: EvalLog, tmp_path: Path
    ) -> None:
        from inspect_ai.log._recorders.json import JSONRecorder

        target = tmp_path / "log.json"

        locked = PermissionError(13, "The process cannot access the file")
        with mock.patch("os.replace", side_effect=locked):
            await JSONRecorder._write_log_impl(
                str(target), sample_log, fsync=False
            )  # skipped, must not raise

        assert not target.exists()
        assert not list(tmp_path.glob(".inspect_tmp_*"))

        with mock.patch("os.replace", side_effect=locked):
            with pytest.raises(PermissionError):
                await JSONRecorder.write_log(str(target), sample_log)


class TestAtomicWriteInDirectory:
    def test_replaces_file_and_keeps_mode(self, tmp_path: Path) -> None:
        target = tmp_path / "log.json"
        target.write_bytes(b"old")
        target.chmod(0o640)
        with Directory(tmp_path) as directory:
            atomic_write_bytes_in_directory(directory, "log.json", b"new")
        assert target.read_bytes() == b"new"
        if sys.platform != "win32":
            assert stat.S_IMODE(target.stat().st_mode) == 0o640
        assert os.listdir(tmp_path) == ["log.json"]

    def test_refuses_link_and_leaves_it_and_target(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "target").write_bytes(b"outside")
        logs = tmp_path / "logs"
        logs.mkdir()
        symlink_or_skip(logs / "log.json", outside / "target")
        with Directory(logs) as directory, pytest.raises(LinkRefusedError):
            atomic_write_bytes_in_directory(directory, "log.json", b"new")
        assert (logs / "log.json").is_symlink()
        assert (outside / "target").read_bytes() == b"outside"
        assert os.listdir(logs) == ["log.json"]
