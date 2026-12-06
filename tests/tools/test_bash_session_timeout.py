import re
from typing import Any

import pytest

from inspect_ai.tool._tools import _bash_session as bash_session_module
from inspect_ai.util import Store
from inspect_ai.util._store import init_subtask_store


@pytest.fixture
def captured_request(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the sandbox RPC with fakes and record the interact request."""
    # A fresh store per test, so a session created by one case isn't reused.
    init_subtask_store(Store())
    captured: dict[str, Any] = {}

    class FakeSandbox:
        _tools_user = None
        _tools_default_user = None

    class FakeTransport:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

    async def fake_sandbox_with_injected_tools() -> FakeSandbox:
        return FakeSandbox()

    async def fake_exec_model_request(*args: Any, **kwargs: Any) -> Any:
        return bash_session_module.NewSessionResult(session_name="session")

    async def fake_exec_scalar_request(*args: Any, **kwargs: Any) -> str:
        captured["timeout"] = kwargs["timeout"]
        captured["params"] = kwargs["params"]
        return "ok"

    monkeypatch.setattr(
        bash_session_module,
        "sandbox_with_injected_tools",
        fake_sandbox_with_injected_tools,
    )
    monkeypatch.setattr(bash_session_module, "SandboxJSONRPCTransport", FakeTransport)
    monkeypatch.setattr(
        bash_session_module, "exec_model_request", fake_exec_model_request
    )
    monkeypatch.setattr(
        bash_session_module, "exec_scalar_request", fake_exec_scalar_request
    )
    return captured


@pytest.mark.parametrize(
    ("timeout", "wait_for_output", "minimum"),
    [
        (180, None, 210),
        (209, None, 210),
        (180, 1, 181),
        (179, 0, 180),
    ],
)
def test_timeout_below_minimum_raises(
    timeout: int, wait_for_output: int | None, minimum: int
) -> None:
    with pytest.raises(
        ValueError,
        match=re.escape(
            f"Timeout must be at least {minimum} seconds, but got {timeout}."
        ),
    ):
        bash_session_module.bash_session(
            timeout=timeout, wait_for_output=wait_for_output
        )


@pytest.mark.parametrize(
    ("timeout", "wait_for_output", "expected_timeout", "expected_wait"),
    [
        # Defaults: wait_for_output is 30 and the timeout is its minimum.
        (None, None, 210, 30),
        (210, None, 210, 30),
        # An explicit timeout reaches the RPC unchanged.
        (300, None, 300, 30),
        (181, 1, 181, 1),
        # wait_for_output=0 (return without waiting) is kept, not replaced by 30.
        (None, 0, 180, 0),
        (180, 0, 180, 0),
    ],
)
async def test_valid_timeout_reaches_rpc(
    captured_request: dict[str, Any],
    timeout: int | None,
    wait_for_output: int | None,
    expected_timeout: int,
    expected_wait: int,
) -> None:
    tool = bash_session_module.bash_session(
        timeout=timeout, wait_for_output=wait_for_output, instance="timeout-test"
    )
    result = await tool(action="type_submit", input="echo ok")

    assert result == "ok"
    assert captured_request["timeout"] == expected_timeout
    assert captured_request["params"]["wait_for_output"] == expected_wait
