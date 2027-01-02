from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from test_helpers.sandbox import CannedSandbox

from inspect_ai import Task, eval, eval_retry, task
from inspect_ai._eval.loader import as_solver_spec, solver_from_spec
from inspect_ai.agent._agent import Agent, AgentState, agent
from inspect_ai.agent._as_solver import as_solver
from inspect_ai.agent._human import agent as human_agent
from inspect_ai.agent._human import service as human_service
from inspect_ai.dataset import Sample
from inspect_ai.event import SandboxEvent
from inspect_ai.log._transcript import Transcript, init_transcript
from inspect_ai.util import sandbox
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,
    sandbox_environments_context_var,
)
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_ai.util._subprocess import ExecResult


@task
def _on_ready_retry_task() -> Task:
    return Task(dataset=[Sample(input="hello")])


@agent
def _human_with_on_ready(port: int = 8080) -> Agent:
    async def on_ready() -> None:
        pass

    return human_agent.human_cli(on_ready=on_ready)


def _state() -> AgentState:
    return AgentState(messages=[])


async def test_on_ready_runs_after_service_started_and_before_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    release = anyio.Event()
    service_started: list[anyio.Event | None] = []

    async def fake_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        assert name == "human_agent"
        service_started.append(started)
        events.append("service_start")
        assert started is not None
        started.set()
        await release.wait()
        events.append("service_stop")

    async def on_ready() -> None:
        events.append("on_ready")
        assert service_started[0] is not None and service_started[0].is_set()
        release.set()

    monkeypatch.setattr(human_service, "sandbox_service", fake_sandbox_service)
    monkeypatch.setattr(human_service, "sandbox", lambda: object())

    state = _state()
    result = await human_service.run_human_agent_service(
        None, state, [], None, on_ready=on_ready
    )

    assert result is state
    assert events == ["service_start", "on_ready", "service_stop"]


async def test_on_ready_error_propagates_and_cancels_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_cancelled = anyio.Event()

    async def fake_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        assert started is not None
        started.set()
        try:
            await anyio.sleep_forever()
        finally:
            service_cancelled.set()

    async def on_ready() -> None:
        raise RuntimeError("setup failed")

    monkeypatch.setattr(human_service, "sandbox_service", fake_sandbox_service)
    monkeypatch.setattr(human_service, "sandbox", lambda: object())

    with pytest.raises(RuntimeError, match="setup failed"):
        await human_service.run_human_agent_service(
            None, _state(), [], None, on_ready=on_ready
        )
    assert service_cancelled.is_set()


async def test_service_error_propagates_before_on_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []

    async def failing_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        raise RuntimeError("service failed to start")

    async def on_ready() -> None:
        called.append("on_ready")

    monkeypatch.setattr(human_service, "sandbox_service", failing_sandbox_service)
    monkeypatch.setattr(human_service, "sandbox", lambda: object())

    with pytest.raises(RuntimeError, match="service failed to start"):
        await human_service.run_human_agent_service(
            None, _state(), [], None, on_ready=on_ready
        )
    assert called == []


async def test_service_error_propagates_after_on_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = anyio.Event()

    async def failing_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        assert started is not None
        started.set()
        await ready.wait()
        raise RuntimeError("service crashed")

    async def on_ready() -> None:
        ready.set()

    monkeypatch.setattr(human_service, "sandbox_service", failing_sandbox_service)
    monkeypatch.setattr(human_service, "sandbox", lambda: object())

    with pytest.raises(RuntimeError, match="service crashed"):
        await human_service.run_human_agent_service(
            None, _state(), [], None, on_ready=on_ready
        )


async def test_on_ready_cancellation_cleans_up_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = anyio.Event()
    service_cancelled = anyio.Event()

    async def fake_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        assert started is not None
        started.set()
        try:
            await anyio.sleep_forever()
        finally:
            service_cancelled.set()

    async def on_ready() -> None:
        ready.set()

    monkeypatch.setattr(human_service, "sandbox_service", fake_sandbox_service)
    monkeypatch.setattr(human_service, "sandbox", lambda: object())

    async def run() -> None:
        await human_service.run_human_agent_service(
            None, _state(), [], None, on_ready=on_ready
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(run)
        await ready.wait()
        tg.cancel_scope.cancel()

    assert service_cancelled.is_set()


async def test_without_on_ready_preserves_existing_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[anyio.Event | None] = []
    marker = object()

    async def fake_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        calls.append(started)
        assert sandbox is marker

    monkeypatch.setattr(human_service, "sandbox_service", fake_sandbox_service)
    monkeypatch.setattr(human_service, "sandbox", lambda: marker)

    state = _state()
    result = await human_service.run_human_agent_service(None, state, [], None)

    assert result is state
    assert calls == [None]


async def test_human_cli_forwards_on_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Callable[[], Awaitable[None]] | None] = []

    class FakeConnection:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    connection = FakeConnection()

    class FakeSandbox:
        async def connection(self, user: str | None = None) -> FakeConnection:
            return connection

        @contextmanager
        def no_events(self) -> Any:
            yield

    class FakeView:
        def connect(self, connection: Any) -> None:
            pass

    async def fake_install(*args: Any, **kwargs: Any) -> None:
        pass

    async def fake_run(
        user: str | None,
        state: AgentState,
        commands: list[Any],
        view: Any,
        on_ready: Callable[[], Awaitable[None]] | None = None,
    ) -> AgentState:
        captured.append(on_ready)
        return state

    async def on_ready() -> None:
        pass

    monkeypatch.setattr(human_agent, "sandbox", lambda: FakeSandbox())
    monkeypatch.setattr(human_agent, "display_type", lambda: "plain")
    monkeypatch.setattr(human_agent, "ConsoleView", FakeView)
    monkeypatch.setattr(human_agent, "human_agent_commands", lambda *a, **k: [])
    monkeypatch.setattr(human_agent, "install_human_agent", fake_install)
    monkeypatch.setattr(human_agent, "run_human_agent_service", fake_run)

    state = _state()
    result = await human_agent.human_cli(on_ready=on_ready)(state)

    assert result is state
    assert captured == [on_ready]


async def test_service_failure_not_hidden_by_on_ready_cleanup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_running = anyio.Event()
    cleanup_ran = anyio.Event()

    async def failing_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        assert started is not None
        started.set()
        await callback_running.wait()
        raise RuntimeError("service failed")

    async def on_ready() -> None:
        callback_running.set()
        try:
            await anyio.sleep_forever()
        finally:
            cleanup_ran.set()
            raise RuntimeError("callback cleanup failed")

    monkeypatch.setattr(human_service, "sandbox_service", failing_sandbox_service)
    monkeypatch.setattr(human_service, "sandbox", lambda: object())

    with pytest.raises(ExceptionGroup) as exc_info:
        await human_service.run_human_agent_service(
            None, _state(), [], None, on_ready=on_ready
        )

    assert cleanup_ran.is_set()
    messages = [str(error) for error in exc_info.value.exceptions]
    assert "service failed" in messages
    assert "callback cleanup failed" in messages


async def test_on_ready_records_sandbox_events_but_agent_setup_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcript = Transcript()
    init_transcript(transcript)
    inner = CannedSandbox.returning(
        ExecResult(success=True, returncode=0, stdout="ok", stderr="")
    )

    async def connection(*, user: str | None = None) -> Any:
        return object()

    monkeypatch.setattr(inner, "connection", connection)
    proxy = SandboxEnvironmentProxy(inner)
    env_token = sandbox_environments_context_var.set({"default": proxy})
    default_token = sandbox_default_context_var.set("default")

    class FakeView:
        def connect(self, connection: Any) -> None:
            pass

    async def fake_install(*args: Any, **kwargs: Any) -> None:
        await sandbox().write_file("agent_setup.txt", "setup")

    async def fake_sandbox_service(
        name: str,
        methods: Any,
        until: Callable[[], bool],
        sandbox: Any,
        user: str | None = None,
        started: anyio.Event | None = None,
        **kwargs: Any,
    ) -> None:
        await sandbox.write_file("service.txt", "service")
        assert started is not None
        started.set()

    async def on_ready() -> None:
        await sandbox().write_file("callback.txt", "hello")
        await sandbox().exec(["echo", "callback"])

    monkeypatch.setattr(human_agent, "display_type", lambda: "plain")
    monkeypatch.setattr(human_agent, "ConsoleView", FakeView)
    monkeypatch.setattr(human_agent, "human_agent_commands", lambda *a, **k: [])
    monkeypatch.setattr(human_agent, "install_human_agent", fake_install)
    monkeypatch.setattr(human_service, "sandbox_service", fake_sandbox_service)

    try:
        state = _state()
        result = await human_agent.human_cli(on_ready=on_ready)(state)
    finally:
        sandbox_environments_context_var.reset(env_token)
        sandbox_default_context_var.reset(default_token)

    assert result is state
    assert inner.written == ["agent_setup.txt", "service.txt", "callback.txt"]
    events = [e for e in transcript.events if isinstance(e, SandboxEvent)]
    assert [(e.action, e.file, e.cmd) for e in events] == [
        ("write_file", "callback.txt", None),
        ("exec", None, "echo callback"),
    ]


def test_string_on_ready_rejected_on_solver_reconstruction() -> None:
    async def on_ready() -> None:
        pass

    spec = as_solver_spec(as_solver(human_agent.human_cli(on_ready=on_ready)))
    assert spec.args_passed == {"on_ready": "on_ready"}

    with pytest.raises(ValueError, match="@agent"):
        solver_from_spec(spec)


def test_on_ready_agent_factory_replays_through_solver_spec() -> None:
    spec = as_solver_spec(as_solver(_human_with_on_ready(port=9000)))
    assert spec.args_passed == {"port": 9000}

    assert solver_from_spec(spec) is not None


def test_string_on_ready_rejected_on_eval_retry(tmp_path: Path) -> None:
    async def on_ready() -> None:
        pass

    log = eval(
        _on_ready_retry_task(),
        solver=human_agent.human_cli(on_ready=on_ready),
        model="mockllm/model",
        log_dir=str(tmp_path),
        display="none",
    )[0]
    assert log.eval.solver_args_passed == {"on_ready": "on_ready"}

    with pytest.raises(ValueError, match="@agent"):
        eval_retry(log, log_dir=str(tmp_path / "retry"), display="none")
