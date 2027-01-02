import inspect
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import anyio
import anyio.abc
import pytest
import test_helpers.utils
from test_helpers.utils import flaky_retry, no_flaky_retry, with_timeout


class _FakeItem:
    """Stands in for a collected pytest.Item, optionally xfail-marked."""

    def __init__(self, xfail: bool):
        self._xfail = xfail

    def get_closest_marker(self, name: str) -> pytest.Mark | None:
        if self._xfail and name == "xfail":
            return pytest.mark.xfail(reason="known failure", strict=True).mark
        return None


class TestFlakyRetry:
    def test_success_on_first_try(self):
        """Test that decorator doesn't interfere with successful tests."""

        @flaky_retry(max_retries=3)
        def always_pass():
            return "success"

        result = always_pass()
        assert result == "success"

    def test_success_after_retries(self):
        """Test that decorator retries until success."""
        call_count = 0

        @flaky_retry(max_retries=3)
        def pass_on_third_try():
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise ValueError(f"Failed attempt {call_count}")
            return "success"

        result = pass_on_third_try()
        assert result == "success"
        assert call_count == 3

    def test_exhausted_retries(self):
        """Test that decorator raises last exception when retries exhausted."""
        call_count = 0

        @flaky_retry(max_retries=2)
        def always_fail():
            nonlocal call_count
            call_count += 1
            raise ValueError(f"Failed attempt {call_count}")

        with pytest.raises(ValueError, match="Failed attempt 3"):
            always_fail()

        assert call_count == 3  # Initial + 2 retries

    def test_zero_retries(self):
        """Test that decorator works with zero retries (no retry, just initial attempt)."""
        call_count = 0

        @flaky_retry(max_retries=0)
        def fail_immediately():
            nonlocal call_count
            call_count += 1
            raise ValueError("Always fails")

        with pytest.raises(ValueError, match="Always fails"):
            fail_immediately()

        assert call_count == 1

    def test_skip_not_retried(self):
        """Test that pytest.skip() is honored immediately, not retried."""
        call_count = 0

        @flaky_retry(max_retries=3)
        def skip_immediately():
            nonlocal call_count
            call_count += 1
            pytest.skip("deliberate skip")

        with pytest.raises(pytest.skip.Exception):
            skip_immediately()

        assert call_count == 1

    def test_xfail_not_retried(self):
        """Test that pytest.xfail() is honored immediately, not retried."""
        call_count = 0

        @flaky_retry(max_retries=3)
        def xfail_immediately():
            nonlocal call_count
            call_count += 1
            pytest.xfail("deliberate xfail")

        with pytest.raises(pytest.xfail.Exception):
            xfail_immediately()

        assert call_count == 1

    async def test_async_skip_not_retried(self):
        """Test that pytest.skip() in an async test is honored immediately."""
        call_count = 0

        @flaky_retry(max_retries=3)
        async def skip_immediately():
            nonlocal call_count
            call_count += 1
            pytest.skip("deliberate skip")

        with pytest.raises(pytest.skip.Exception):
            await skip_immediately()

        assert call_count == 1

    def test_xfail_marked_item_not_retried(self):
        """An xfail marker on the item (e.g. added during fixture setup) suppresses retries."""
        call_count = 0

        @flaky_retry(max_retries=3, item=cast(pytest.Item, _FakeItem(xfail=True)))
        def known_failure():
            nonlocal call_count
            call_count += 1
            raise AssertionError("expected failure")

        with pytest.raises(AssertionError, match="expected failure"):
            known_failure()

        assert call_count == 1

    async def test_xfail_marked_item_not_retried_async(self):
        call_count = 0

        @flaky_retry(max_retries=3, item=cast(pytest.Item, _FakeItem(xfail=True)))
        async def known_failure():
            nonlocal call_count
            call_count += 1
            raise AssertionError("expected failure")

        with pytest.raises(AssertionError, match="expected failure"):
            await known_failure()

        assert call_count == 1

    def test_unmarked_item_still_retried(self):
        call_count = 0

        @flaky_retry(max_retries=3, item=cast(pytest.Item, _FakeItem(xfail=False)))
        def pass_on_second_try():
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise ValueError("flake")
            return "success"

        assert pass_on_second_try() == "success"
        assert call_count == 2

    @pytest.mark.parametrize(("opt_out", "attempts"), [(False, 4), (True, 1)])
    def test_api_item_retried_unless_opted_out(
        self, request: pytest.FixtureRequest, opt_out: bool, attempts: int
    ) -> None:
        """The conftest hook retries an item whose `api` mark is not on the function."""
        call_count = 0

        def always_fail() -> None:
            nonlocal call_count
            call_count += 1
            raise ValueError("Always fails")

        item = pytest.Function.from_parent(
            request.node.parent,
            name="always_fail",
            callobj=no_flaky_retry(always_fail) if opt_out else always_fail,
        )
        item.add_marker(pytest.mark.api)
        conftest = request.config.pluginmanager.getplugin(
            str(Path(__file__).with_name("conftest.py"))
        )
        assert conftest is not None
        conftest.pytest_collection_modifyitems(request.config, [item])

        with pytest.raises(ValueError, match="Always fails"):
            item.obj()

        assert call_count == attempts

    def test_preserves_function_metadata(self):
        """Test that decorator preserves original function metadata."""

        @flaky_retry(max_retries=1)
        def test_function():
            """Test docstring."""
            pass

        assert test_function.__name__ == "test_function"
        assert test_function.__doc__ == "Test docstring."


class TestFlakyRetryDeadline:
    async def test_retries_of_a_hanging_test_fit_the_deadline(self):
        """Per-attempt timeouts inside the retry stop at the total deadline.

        This is conftest's stack for live tests (with_timeout inside
        flaky_retry): four 0.5 s attempts would take 2 s, past a 1.25 s
        deadline, so the third attempt gets only the remaining time.
        """
        call_count = 0
        cleaned_up: list[str] = []

        async def owned_child(*, task_status: anyio.abc.TaskStatus[None]) -> None:
            try:
                task_status.started()
                await anyio.sleep_forever()
            finally:
                cleaned_up.append(f"child {call_count}")

        @flaky_retry(max_retries=3, deadline=1.25)
        @with_timeout(0.5)
        async def always_hangs():
            nonlocal call_count
            call_count += 1
            async with anyio.create_task_group() as tg:
                await tg.start(owned_child)
                try:
                    await anyio.sleep_forever()
                finally:
                    cleaned_up.append(f"body {call_count}")

        start = time.monotonic()
        with pytest.raises(TimeoutError, match="deadline of 1.25s spent"):
            await always_hangs()
        elapsed = time.monotonic() - start

        assert call_count == 3
        assert elapsed < 1.75
        # every attempt, including the one the deadline cut, cleaned up its
        # body and its child task before the error escaped
        assert sorted(cleaned_up) == sorted(
            f"{part} {n}" for part in ("body", "child") for n in (1, 2, 3)
        )

    async def test_attempt_that_absorbs_deadline_cancellation_fails(self):
        """An attempt that swallows the deadline's cancellation does not pass."""
        call_count = 0

        @flaky_retry(max_retries=3, deadline=0.05)
        async def absorbs_cancellation():
            nonlocal call_count
            call_count += 1
            try:
                await anyio.sleep_forever()
            except anyio.get_cancelled_exc_class():
                return "passed"

        with pytest.raises(TimeoutError, match="deadline of 0.05s spent"):
            await absorbs_cancellation()

        assert call_count == 1

    async def test_shielded_success_after_deadline_fails(self):
        """An attempt that returns only after the deadline does not pass."""
        call_count = 0

        @flaky_retry(max_retries=3, deadline=0.05)
        async def shielded_success():
            nonlocal call_count
            call_count += 1
            with anyio.CancelScope(shield=True):
                await anyio.sleep(0.15)
            return "passed"

        with pytest.raises(TimeoutError, match="deadline of 0.05s spent"):
            await shielded_success()

        assert call_count == 1

    async def test_async_no_retry_after_deadline(self):
        """A failure after the deadline is spent is raised without retrying."""
        call_count = 0

        @flaky_retry(max_retries=3, deadline=0.1)
        async def slow_failure():
            nonlocal call_count
            call_count += 1
            with anyio.CancelScope(shield=True):
                await anyio.sleep(0.2)
            raise ValueError(f"Failed attempt {call_count}")

        with pytest.raises(ValueError, match="Failed attempt 1"):
            await slow_failure()

        assert call_count == 1

    def test_sync_no_retry_after_deadline(self):
        """A sync failure after the deadline is spent is raised without retrying."""
        call_count = 0

        @flaky_retry(max_retries=3, deadline=0.1)
        def slow_failure():
            nonlocal call_count
            call_count += 1
            time.sleep(0.2)
            raise ValueError(f"Failed attempt {call_count}")

        with pytest.raises(ValueError, match="Failed attempt 1"):
            slow_failure()

        assert call_count == 1

    def test_sync_deadline_spans_attempts(self, monkeypatch: pytest.MonkeyPatch):
        """Retries stop once the attempts together have spent the deadline."""
        clock = 0.0
        call_count = 0
        monkeypatch.setattr(
            test_helpers.utils, "time", SimpleNamespace(monotonic=lambda: clock)
        )

        @flaky_retry(max_retries=5, deadline=1.0)
        def short_failures():
            nonlocal clock, call_count
            call_count += 1
            clock += 0.4
            raise ValueError(f"Failed attempt {call_count}")

        with pytest.raises(ValueError, match="Failed attempt 3"):
            short_failures()

        # 0.4 s and 0.8 s are under the deadline, so attempts 2 and 3 start;
        # 1.2 s is past it, so attempt 4 does not
        assert call_count == 3

    def test_default_deadline_fits_scheduled_timeout(self):
        """The default leaves headroom under the scheduled run's 900 s timeout."""
        default = inspect.signature(flaky_retry).parameters["deadline"].default
        assert default <= 800

    async def test_async_no_attempt_starts_after_deadline_spent_in_bookkeeping(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The deadline is checked again after the bookkeeping between attempts."""
        call_count = 0
        monkeypatch.setattr(
            test_helpers.utils, "_rearm_pytest_timeout", lambda: time.sleep(0.1)
        )

        @flaky_retry(max_retries=3, deadline=0.05)
        async def fast_failure():
            nonlocal call_count
            call_count += 1
            raise ValueError(f"Failed attempt {call_count}")

        with pytest.raises(ValueError, match="Failed attempt 1"):
            await fast_failure()

        assert call_count == 1

    def test_sync_no_attempt_starts_after_deadline_spent_in_bookkeeping(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The deadline is checked again after the bookkeeping between attempts."""
        clock = 0.0
        call_count = 0

        def slow_rearm() -> None:
            nonlocal clock
            clock += 0.6

        monkeypatch.setattr(
            test_helpers.utils, "time", SimpleNamespace(monotonic=lambda: clock)
        )
        monkeypatch.setattr(test_helpers.utils, "_rearm_pytest_timeout", slow_rearm)

        @flaky_retry(max_retries=3, deadline=1.0)
        def short_failure():
            nonlocal clock, call_count
            call_count += 1
            clock += 0.5
            raise ValueError(f"Failed attempt {call_count}")

        with pytest.raises(ValueError, match="Failed attempt 1"):
            short_failure()

        # attempt 1 fails at 0.5 s, under the deadline; the rearm takes the
        # clock to 1.1 s, so attempt 2 does not start
        assert call_count == 1

    async def test_deadline_error_shows_where_the_attempt_was_blocked(self):
        """The deadline error keeps the blocked await in its traceback."""

        async def stuck_here() -> None:
            await anyio.sleep_forever()

        @flaky_retry(max_retries=3, deadline=0.05)
        async def always_hangs():
            await stuck_here()

        with pytest.raises(TimeoutError, match="deadline of 0.05s spent") as exc:
            await always_hangs()

        assert isinstance(exc.value.__cause__, anyio.get_cancelled_exc_class())
        assert "stuck_here" in "".join(traceback.format_exception(exc.value))
