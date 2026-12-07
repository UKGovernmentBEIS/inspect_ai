"""Unit tests for the control server's keep-alive shutdown wait.

These run as *sync* tests driving their own ``asyncio.run`` loop rather
than ``async def`` tests. The repo's anyio test harness wraps async
tests in machinery that itself uses worker threads on the same loop,
which would pollute the thread-leak assertion below; an isolated
``asyncio.run`` keeps the loop ours alone.
"""

import asyncio
import contextlib
import threading
from pathlib import Path

import httpx
import pytest

from inspect_ai.event import (
    CommunicationDelivery,
    CommunicationEvent,
    CommunicationRecord,
    CommunicationRejection,
    CommunicationSend,
    CommunicationWait,
    Event,
    SwarmEvent,
)


def _worker_threads() -> int:
    return sum(1 for t in threading.enumerate() if t.name == "AnyIO worker thread")


def test_wait_for_shutdown_cancel_leaves_no_blocked_thread() -> None:
    """Cancelling the keep-alive wait must not abandon a blocked worker thread.

    Regression: the wait used to offload ``threading.Event.wait()`` to a
    non-daemon anyio worker thread. On cancellation (Ctrl+C) that thread
    was abandoned still blocked, hanging interpreter shutdown on the join
    and forcing a second Ctrl+C. The wait now awaits a loop-native event,
    so cancellation leaves no thread behind.
    """
    from inspect_ai._control.server import (
        ControlServer,
        request_keep_alive,
        reset_keep_alive,
        wait_for_shutdown_async,
    )

    async def scenario() -> int:
        server = ControlServer(run_id="test")
        request_keep_alive()  # so the park actually blocks
        before = _worker_threads()
        task = asyncio.ensure_future(wait_for_shutdown_async(server))
        try:
            await asyncio.sleep(0.1)  # let the wait start
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.1)  # give any spawned worker time to appear
            return _worker_threads() - before
        finally:
            reset_keep_alive()

    leaked = asyncio.run(scenario())
    assert leaked == 0, f"cancelled shutdown wait leaked {leaked} worker thread(s)"


def test_stop_reraises_cancellation_without_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A Ctrl-C teardown must not log "did not shut down cleanly".

    Regression: on Ctrl-C the eval's cancel scope tears down both the uvicorn
    serve task and the ``stop()`` drain together, so ``asyncio.wait_for`` raises
    ``CancelledError``. The drain used to catch that alongside ``Exception`` and
    log a misleading ``Control server did not shut down cleanly`` warning (and
    swallow the cancellation). ``stop()`` must instead re-raise the
    cancellation, log nothing, and still run its discovery/socket cleanup.
    """
    import logging

    from inspect_ai._control.server import ControlServer

    class _StubUvicorn:
        def __init__(self) -> None:
            self.should_exit = False

    async def scenario() -> bool:
        server = ControlServer(run_id="test")
        server._uvicorn_server = _StubUvicorn()
        # A stand-in for uvicorn's serve task that never drains on its own, so
        # the only way out of the drain's wait_for is the outer cancellation.
        serve_task: asyncio.Task[None] = asyncio.ensure_future(asyncio.sleep(3600))
        server._serve_task = serve_task

        cleaned_up = False

        async def _stop_and_track() -> None:
            nonlocal cleaned_up
            try:
                await server.stop()
            finally:
                # stop()'s own finally must have run its cleanup before the
                # cancellation propagates out of it.
                cleaned_up = serve_task.cancelled() or serve_task.done()

        stop_task = asyncio.ensure_future(_stop_and_track())
        await asyncio.sleep(0.1)  # let stop() reach its wait_for
        stop_task.cancel()  # simulate the eval cancel scope tearing down
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task
        # the cancellation must have propagated (stop did not swallow it)...
        assert stop_task.cancelled()
        return cleaned_up

    with caplog.at_level(logging.WARNING, logger="inspect_ai._control.server"):
        cleaned_up = asyncio.run(scenario())

    assert cleaned_up, "stop() must still tear down the serve task on cancellation"
    assert "did not shut down cleanly" not in caplog.text


def test_wait_for_shutdown_returns_when_released() -> None:
    """Releasing keep-alive (POST /release) wakes the park promptly."""
    from inspect_ai._control.server import (
        ControlServer,
        request_keep_alive,
        request_release,
        reset_keep_alive,
        wait_for_shutdown_async,
    )

    async def scenario() -> None:
        server = ControlServer(run_id="test")
        request_keep_alive()

        async def _release_soon() -> None:
            await asyncio.sleep(0.05)
            request_release()
            await server.notify_park_change()

        # asyncio.wait_for (not asyncio.timeout, which is 3.11+) keeps this
        # runnable + type-checkable on Python 3.10.
        try:
            await asyncio.wait_for(
                asyncio.gather(_release_soon(), wait_for_shutdown_async(server)),
                timeout=5,
            )
        finally:
            reset_keep_alive()

    asyncio.run(scenario())


def test_endpoint_error_becomes_structured_500(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception in an endpoint is converted to a client-displayable error.

    The endpoint handlers let errors propagate; the app-level handler
    turns them into a ``500`` with a ``{"error": ...}`` body (carrying the
    exception type + message) rather than a bare 500, so the CLI/agent can
    show the cause.
    """
    from inspect_ai._control import server as server_mod

    async def _boom(*args: object, **kwargs: object) -> list:
        raise RuntimeError("kaboom")

    monkeypatch.setattr(server_mod, "current_sample_listing", _boom)

    async def scenario() -> httpx.Response:
        app = server_mod.ControlServer(run_id="test")._build_app()
        # raise_app_exceptions=False models the real client's view: Starlette
        # sends our 500 response, then re-raises for server-side logging
        # (which uvicorn handles in production); we want the response.
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            return await client.get("/evals/abc/samples")

    response = asyncio.run(scenario())
    assert response.status_code == 500
    error = response.json()["error"]
    assert "RuntimeError" in error and "kaboom" in error


async def _asgi_get(
    app: object, path: str, query: str, *, disconnected: bool, method: str = "GET"
) -> tuple[int, bytes]:
    """Drive one request through the ASGI app with a scripted receive channel.

    ``httpx.ASGITransport`` can't model a client that hung up before the
    handler ran (its receive channel only reports disconnect after the
    response completes), so this speaks raw ASGI: ``disconnected=True``
    makes the very first ``receive()`` return ``http.disconnect`` — what
    uvicorn's channel yields for a request whose client is already gone.
    Returns the response ``(status, body)``.
    """
    sent: list[dict] = []

    async def receive() -> dict:
        if disconnected:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(b"host", b"localhost")],
        "client": None,
        "server": ("localhost", 80),
        "root_path": "",
    }
    await app(scope, receive, send)  # type: ignore[operator]
    start = next((m for m in sent if m["type"] == "http.response.start"), None)
    assert start is not None, f"no response started for {method} {path}"
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return start["status"], body


def test_read_endpoints_skip_disconnected_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung-up client's read request is answered 499 without doing the work.

    Each guarded read must return before touching its data source — the
    rationale lives in ``_control/disconnect.py``'s module docstring.
    """
    import json

    from inspect_ai._control import server as server_mod

    async def _must_not_run(*args: object, **kwargs: object) -> None:
        raise AssertionError("handler did work for a disconnected client")

    for name in (
        "current_eval_summaries",
        "current_sample_listing",
        "sample_error_detail",
        "sample_events",
        "sample_messages",
    ):
        monkeypatch.setattr(server_mod, name, _must_not_run)

    endpoints = [
        ("/tasks", ""),
        ("/evals/e1/samples", ""),
        ("/evals/e1/sample", "sample_id=s1"),
        ("/evals/e1/sample/events", "sample_id=s1"),
        ("/evals/e1/sample/messages", "sample_id=s1"),
    ]

    async def scenario() -> None:
        app = server_mod.ControlServer(run_id="test")._build_app()
        for path, query in endpoints:
            status, body = await _asgi_get(app, path, query, disconnected=True)
            assert status == 499, f"{path}: expected 499, got {status}"
            assert json.loads(body) == {"error": "client disconnected"}

    asyncio.run(scenario())


def test_read_endpoints_serve_connected_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The disconnect guard must not false-positive on a live connection.

    Companion to the skip test above, over the same raw-ASGI channel: with a
    normal ``http.request`` message queued (what uvicorn's receive yields for
    a connected GET), the guard passes and the handler serves.
    """
    from inspect_ai._control import server as server_mod

    async def _no_summaries(*args: object, **kwargs: object) -> list:
        return []

    monkeypatch.setattr(server_mod, "current_eval_summaries", _no_summaries)

    async def scenario() -> None:
        app = server_mod.ControlServer(run_id="test")._build_app()
        status, body = await _asgi_get(app, "/tasks", "", disconnected=False)
        assert status == 200
        assert body == b"[]"

    asyncio.run(scenario())


def test_mutations_apply_for_disconnected_client() -> None:
    """Mutations from a hung-up client still apply — they are NOT guarded.

    Pins that a future blanket guard doesn't swallow mutations (why they
    must pass through: ``_control/disconnect.py``'s module docstring):
    ``POST /keep`` from an already-disconnected client must still latch
    keep-alive on.
    """
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.server import keep_alive_intent, reset_keep_alive

    async def scenario() -> int:
        app = server_mod.ControlServer(run_id="test")._build_app()
        status, _ = await _asgi_get(app, "/keep", "", disconnected=True, method="POST")
        return status

    reset_keep_alive()
    try:
        status = asyncio.run(scenario())
        assert status == 200
        assert keep_alive_intent() is True
    finally:
        reset_keep_alive()


def test_error_detail_prefers_server_body() -> None:
    """The CLI surfaces the server's ``{"error": ...}`` over the bare HTTP error."""
    from inspect_ai._cli.ctl._http import _error_detail

    request = httpx.Request("GET", "http://localhost/evals/x/samples")
    response = httpx.Response(
        500, json={"error": "RuntimeError: kaboom"}, request=request
    )
    status_error = httpx.HTTPStatusError("500", request=request, response=response)
    assert _error_detail(status_error) == "RuntimeError: kaboom"

    # No response attached → fall back to the exception string.
    assert "plain failure" in _error_detail(OSError("plain failure"))


def test_start_does_not_publish_discovery_when_bind_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A failed UDS bind must not leave a live discovery file behind.

    The socket is bound synchronously in ``start()`` (then handed to uvicorn
    pre-bound), so a bind failure raises before the discovery file is
    written. Regression guard: a live ``<pid>.json`` pointing at a dead
    socket would strand ``inspect ctl`` clients — and under a keep-alive
    park the shutdown path can't connect, leaving the process parked forever.
    ``start()`` must raise and write no discovery file; ``control_server``
    must degrade to ``None``.
    """
    import inspect_ai._control.discovery as discovery
    import inspect_ai._control.server as server_mod
    from inspect_ai._control.discovery import list_discovered_servers
    from inspect_ai._control.server import ControlServer, control_server

    def _stub_data_dir(subdir: str | None = None):
        path = (tmp_path / (subdir or "")).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(discovery, "inspect_data_dir", _stub_data_dir)

    # Force the bind to fail deterministically: an overlong socket path makes
    # sock.bind() raise OSError (ENAMETOOLONG) — a real-world bind failure
    # (cf. a UDS PermissionError) — synchronously inside start(), before the
    # discovery file is written. (A missing parent dir would NOT do it:
    # start() calls prepare_socket_path(), which creates the parent. And
    # relying on the *test* tmp_path being overlong is fragile — it passes for
    # the wrong reason on macOS's long default temp dir and not at all under a
    # short --basetemp.)
    bad_socket = tmp_path / ("ctl-" + "x" * 200 + ".sock")
    monkeypatch.setattr(server_mod, "default_socket_path", lambda _pid: bad_socket)

    async def run() -> None:
        # start() surfaces the bind failure directly...
        server = ControlServer(run_id="run-1")
        with pytest.raises(OSError):
            await server.start()
        assert server._discovery_path is None

        # ...and nothing is published, so no client can find a dead socket.
        assert list_discovered_servers() == []
        assert list(discovery.discovery_dir().glob("*.json")) == []

        # control_server degrades gracefully to "no surface".
        async with control_server(run_id="run-2") as srv:
            assert srv is None
        assert list_discovered_servers() == []

    asyncio.run(run())


def _listing_rows(n_completed: int, n_running: int = 0) -> list[dict]:
    """Fixed sample rows in the listing's sort order (running first)."""
    rows = [
        {"sample_id": f"r{i}", "epoch": 1, "status": "running", "last_activity_at": 5.0}
        for i in range(n_running)
    ]
    rows.extend(
        {
            "sample_id": f"c{i}",
            "epoch": 1,
            "status": "completed",
            "last_activity_at": 5.0,
        }
        for i in range(n_completed)
    )
    return rows


async def test_samples_endpoint_caps_and_histograms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GET /evals/<id>/samples` caps rows by default and stays aggregate-complete.

    The unseeded read on a large eval must not dump every row (the design
    doc's constraint 2 — a full dump eats LLM-agent context): rows are capped
    at the default limit, the `counts` histogram still covers the whole eval,
    and `truncated` reports the cap structurally (no silent truncation).
    `all=true` / `limit=N` adjust the cap; `status` filters rows without
    shrinking `counts`.
    """
    from inspect_ai._control import server as server_mod
    from inspect_ai._control import state as state_mod
    from inspect_ai._control.state import DEFAULT_SAMPLE_LIST_LIMIT

    async def _many(eval_id: str, active_since: float | None = None) -> list[dict]:
        return _listing_rows(n_completed=DEFAULT_SAMPLE_LIST_LIMIT + 50, n_running=3)

    # Patch the state layer's full listing (the endpoint's real cap /
    # histogram logic in current_sample_listing still runs).
    monkeypatch.setattr(state_mod, "current_sample_summaries", _many)

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        # default: capped, histogram complete, truncation flagged
        page = (await client.get("/evals/e1/samples")).json()
        assert len(page["samples"]) == DEFAULT_SAMPLE_LIST_LIMIT
        assert page["truncated"] is True
        assert page["counts"]["running"] == 3
        assert page["counts"]["completed"] == DEFAULT_SAMPLE_LIST_LIMIT + 50
        assert page["counts"]["error"] == 0  # stable keys, zero when empty
        # running rows sort first, so the cap keeps them
        assert [s["status"] for s in page["samples"][:3]] == ["running"] * 3

        # all=true: the explicit full dump
        page = (await client.get("/evals/e1/samples", params={"all": True})).json()
        assert len(page["samples"]) == DEFAULT_SAMPLE_LIST_LIMIT + 53
        assert page["truncated"] is False

        # limit=N: a custom cap
        page = (await client.get("/evals/e1/samples", params={"limit": 5})).json()
        assert len(page["samples"]) == 5
        assert page["truncated"] is True

        # status filter: rows narrow, counts stay whole-eval
        page = (
            await client.get("/evals/e1/samples", params={"status": "running"})
        ).json()
        assert [s["status"] for s in page["samples"]] == ["running"] * 3
        assert page["truncated"] is False
        assert page["counts"]["completed"] == DEFAULT_SAMPLE_LIST_LIMIT + 50

        # active_since (the recency delta) rides the same envelope: rows
        # empty (nothing active since then), counts still whole-eval
        page = (
            await client.get("/evals/e1/samples", params={"active_since": 10.0})
        ).json()
        assert page["samples"] == []
        assert page["truncated"] is False
        assert page["counts"]["completed"] == DEFAULT_SAMPLE_LIST_LIMIT + 50


async def test_samples_endpoint_rejects_bad_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bad `limit` / `status` / `all` combinations 400 with a structured error."""
    from inspect_ai._control import server as server_mod
    from inspect_ai._control import state as state_mod

    async def _none(eval_id: str, active_since: float | None = None) -> list[dict]:
        return []

    monkeypatch.setattr(state_mod, "current_sample_summaries", _none)

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        below_one = await client.get("/evals/e1/samples", params={"limit": 0})
        assert below_one.status_code == 400
        assert "limit" in below_one.json()["error"]

        contradictory = await client.get(
            "/evals/e1/samples", params={"limit": 5, "all": True}
        )
        assert contradictory.status_code == 400
        assert "mutually exclusive" in contradictory.json()["error"]

        unknown = await client.get("/evals/e1/samples", params={"status": "bogus"})
        assert unknown.status_code == 400
        assert "bogus" in unknown.json()["error"]
        assert "pending" in unknown.json()["error"]  # names the valid vocabulary

        # an empty member set would silently drop every row — 400 instead
        for empty in ("", ","):
            response = await client.get("/evals/e1/samples", params={"status": empty})
            assert response.status_code == 400, empty
            assert "at least one status" in response.json()["error"]


async def test_sample_score_status_distinguishes_superseded_from_missing() -> None:
    """The sample-score GET splits its rejections by status code.

    A superseded attempt's eval id is a 409 (matching the POST), so the CLI
    surfaces the server's superseded-by-a-retry message via the error body;
    a plain 404 only ever means "no pass for this sample", whose static CLI
    text would mischaracterize a mid-poll task retry.
    """
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.eval_state import clear_all_eval_states, register_eval
    from inspect_ai._control.scoring import reset_score_passes

    clear_all_eval_states()
    reset_score_passes()
    try:
        register_eval("e1", 1, task_id="t1")
        register_eval("e2", 1, task_id="t1")  # supersedes e1

        app = server_mod.ControlServer(run_id="test")._build_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            params: dict[str, str | int] = {"sample_id": "s1", "epoch": 1}
            stale = await client.get("/evals/e1/sample/score", params=params)
            assert stale.status_code == 409
            assert "superseded" in stale.json()["error"]

            missing = await client.get("/evals/e2/sample/score", params=params)
            assert missing.status_code == 404
            assert "no scoring pass" in missing.json()["error"]
    finally:
        clear_all_eval_states()
        reset_score_passes()


async def test_sample_endpoint_addresses_reserved_char_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GET /evals/<id>/sample` reaches ids with URL-reserved characters.

    Sample ids are arbitrary strings — ``case/001`` (path separator),
    ``q?x#y`` (query / fragment delimiters). They ride in the ``sample_id``
    *query parameter* (not a path segment, which can't carry them); the client
    URL-encodes and the server decodes them end to end. A path-segment route
    could never reach these. Pins that the handler receives the id intact,
    and that `content` forwards (metadata-only default, `content=true` opt-in).

    A normal ``async def`` test (no isolated ``asyncio.run``): unlike the
    thread-leak tests above, this asserts nothing about worker threads, so the
    anyio harness is fine — and it gets dual-backend coverage for free.
    """
    from inspect_ai._control import server as server_mod

    received: list[tuple[str, str, int, bool]] = []

    async def _echo(
        eval_id: str, sample_id: str, epoch: int, content: bool = False
    ) -> dict[str, object]:
        received.append((eval_id, sample_id, epoch, content))
        return {"sample_id": sample_id, "epoch": epoch, "status": "completed"}

    monkeypatch.setattr(server_mod, "sample_error_detail", _echo)

    tricky_ids = ["case/001", "q?x#y"]

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        for sid in tricky_ids:
            # httpx URL-encodes the query param; the route must round-trip it.
            response = await client.get(
                "/evals/ev1/sample", params={"sample_id": sid, "epoch": 1}
            )
            assert response.status_code == 200, (sid, response.text)
            assert response.json()["sample_id"] == sid, sid

        assert received == [("ev1", sid, 1, False) for sid in tricky_ids], received

        # `content=true` (the free-text opt-in) rides down to the error detail
        with_content = await client.get(
            "/evals/ev1/sample",
            params={"sample_id": "case/001", "epoch": 1, "content": "true"},
        )
        assert with_content.status_code == 200, with_content.text
        assert received[-1] == ("ev1", "case/001", 1, True)


def test_control_server_cleans_up_partial_startup_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """A startup failure *after* bind must not leak the serve task / socket.

    ``start()`` binds the socket and launches the uvicorn serve task BEFORE it
    writes the discovery file. If that write fails (bad dir perms, disk full —
    the write now creates the file via ``os.open`` and can raise), the partial
    server is left running: an ``inspect-ctl-server`` task on the loop plus a
    live socket node. ``control_server`` must tear that down (``stop()``)
    before yielding ``None``, not just swallow the exception.

    Isolated ``asyncio.run`` (not an ``async def`` test) so ``all_tasks()``
    sees only this scenario's tasks, not the anyio harness's.
    """
    import tempfile
    from pathlib import Path

    import inspect_ai._control.discovery as discovery
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.server import control_server

    def _stub_data_dir(subdir: str | None = None) -> Path:
        path = (tmp_path / (subdir or "")).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(discovery, "inspect_data_dir", _stub_data_dir)

    # A short socket dir so the bind itself succeeds — we want the failure to
    # come from the discovery write, which happens after bind + serve launch.
    sock_dir = Path(tempfile.mkdtemp(prefix="ctl_part_", dir="/tmp"))
    monkeypatch.setattr(
        server_mod, "default_socket_path", lambda pid: sock_dir / f"{pid}.sock"
    )

    def _boom(*args: object, **kwargs: object) -> object:
        raise OSError("simulated discovery write failure")

    monkeypatch.setattr(server_mod, "write_discovery_file", _boom)

    async def scenario() -> list[asyncio.Task[object]]:
        async with control_server(run_id="run-partial") as srv:
            # Bind + serve task launched, then the discovery write blew up —
            # control_server must degrade to None.
            assert srv is None
        # Back outside the context: the partial server must be torn down.
        return [
            t
            for t in asyncio.all_tasks()
            if t.get_name() == "inspect-ctl-server" and not t.done()
        ]

    try:
        leaked = asyncio.run(scenario())
        assert leaked == [], f"leaked uvicorn serve task(s): {leaked}"
        assert list(sock_dir.glob("*.sock")) == [], (
            "socket node leaked after a partial-startup cleanup"
        )
        assert list(tmp_path.rglob("*.json")) == [], "discovery file present"
    finally:
        for p in sock_dir.glob("*"):
            p.unlink(missing_ok=True)
        sock_dir.rmdir()


def test_control_server_rejects_excess_connections_with_503(
    monkeypatch: pytest.MonkeyPatch, short_data_dir: Path
) -> None:
    """Over the connection cap the server answers 503 instead of queueing.

    The pile-up backstop (uvicorn ``limit_concurrency`` — see
    ``_MAX_CONCURRENT_CONNECTIONS``): the server shares the eval's event
    loop, so a runaway poller's excess connections must be rejected
    immediately rather than queued as unbounded work. And the rejection must
    clear once connections drop under the cap again — a transient pile-up
    can't wedge the surface. The cap is monkeypatched down to 2 so one idle
    connection saturates it (uvicorn counts the requesting connection itself
    toward the limit).

    This is the only test that sees uvicorn's real rejection response, so it
    also pins the CLI's classification of it (``_rejection_503``) — the unit
    tests over in test_ctl.py stub that body, and a future uvicorn switching
    it to a JSON dict would otherwise regress the CLI to "unreachable"
    without any test failing.

    Isolated ``asyncio.run`` like the other full-start tests here (the idle
    connection also uses an asyncio-only API).
    """
    from inspect_ai._cli.ctl._http import _rejection_503
    from inspect_ai._control import server as server_mod

    monkeypatch.setattr(server_mod, "_MAX_CONCURRENT_CONNECTIONS", 2)

    async def read_tasks(uds: str) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=uds),
            base_url="http://localhost",
            timeout=5,
        ) as client:
            return await client.get("/tasks")

    async def status_settles_to(uds: str, expected: int) -> httpx.Response:
        # The accept/close we just triggered lands on this same loop, so one
        # scheduling pass usually suffices — poll briefly rather than racing
        # it with a fixed sleep; return the last response so a failed wait
        # asserts with what the server actually said.
        deadline = asyncio.get_running_loop().time() + 5
        while True:
            response = await read_tasks(uds)
            if (
                response.status_code == expected
                or asyncio.get_running_loop().time() > deadline
            ):
                return response
            await asyncio.sleep(0.05)

    async def scenario() -> None:
        server = server_mod.ControlServer(run_id="test")
        await server.start()
        writer: asyncio.StreamWriter | None = None
        try:
            assert server.socket_path is not None
            uds = str(server.socket_path)
            # one idle connection + the requesting one reaches the cap of 2
            _, writer = await asyncio.open_unix_connection(uds)
            rejected = await status_settles_to(uds, 503)
            assert rejected.status_code == 503
            assert _rejection_503(rejected), (
                "real rejection body no longer classifies as a capacity "
                f"rejection: {rejected.text!r}"
            )
            writer.close()
            await writer.wait_closed()
            writer = None
            assert (await status_settles_to(uds, 200)).status_code == 200
        finally:
            if writer is not None:
                writer.close()
            await server.stop()

    asyncio.run(scenario())


def test_concurrency_warning_filter_rate_limits() -> None:
    """Uvicorn's per-rejection warning is collapsed to one per window.

    A runaway poller triggers one 'Exceeded concurrency limit.' WARNING per
    rejected request; unfiltered, the eval log would grow at the poller's
    request rate — the very pile-up the connection cap exists to stop.
    Unrelated records must pass through untouched.
    """
    import logging

    from inspect_ai._control.server import _ConcurrencyLimitWarningFilter

    def record(msg: str) -> logging.LogRecord:
        return logging.LogRecord(
            "uvicorn.error", logging.WARNING, __file__, 0, msg, None, None
        )

    filter_ = _ConcurrencyLimitWarningFilter()
    assert filter_.filter(record("Exceeded concurrency limit.")) is True
    assert filter_.filter(record("Exceeded concurrency limit.")) is False
    assert filter_.filter(record("Exceeded concurrency limit.")) is False
    assert filter_.filter(record("something unrelated")) is True


async def test_sample_events_endpoint_parses_type_and_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sample-events route parses `type`, round-trips a reserved id, 404s.

    `GET /evals/<id>/sample/events`: comma-split `type` filter, `sample_id` as a
    query param (so reserved chars address), and a missing sample → 404. The
    state-layer logic is integration-tested; this pins the route wiring.
    """
    from inspect_ai._control import server as server_mod

    seen: dict[str, object] = {}

    async def _fake(
        eval_id: str,
        sample_id: str,
        epoch: int,
        *,
        since: object,
        tail: object,
        types: object,
        content: object,
        full: object,
        since_time: object,
        until: object,
        limit: object,
    ) -> dict[str, object] | None:
        seen["sample_id"] = sample_id
        seen["types"] = types
        seen["content"] = content
        seen["full"] = full
        seen["limit"] = limit
        if sample_id == "missing":
            return None
        return {"events": [], "next": "c", "done": True}

    monkeypatch.setattr(server_mod, "sample_events", _fake)

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        ok = await client.get(
            "/evals/e1/sample/events",
            params={"sample_id": "case/001", "type": "model,tool", "full": "true"},
        )
        assert ok.status_code == 200, ok.text
        assert seen["sample_id"] == "case/001"  # reserved-char id round-trips
        assert seen["types"] == frozenset({"model", "tool"})  # comma-split
        assert seen["full"] is True
        assert seen["content"] is False  # metadata-only default

        # `content=true` (the free-text opt-in) rides down
        with_content = await client.get(
            "/evals/e1/sample/events",
            params={"sample_id": "case/001", "content": "true"},
        )
        assert with_content.status_code == 200, with_content.text
        assert seen["content"] is True

        # whitespace around members is stripped — `--type "model, tool"`
        # must not silently filter everything out
        spaced = await client.get(
            "/evals/e1/sample/events",
            params={"sample_id": "case/001", "type": " model , tool, "},
        )
        assert spaced.status_code == 200, spaced.text
        assert seen["types"] == frozenset({"model", "tool"})

        # `limit` (page size) rides down; omitted → the server default.
        # pop rather than index: mypy narrows `seen["limit"]` to the first
        # compared literal (it can't see the handler mutating `seen`), which
        # would flag the second comparison as non-overlapping.
        assert seen.pop("limit") == 500
        limited = await client.get(
            "/evals/e1/sample/events", params={"sample_id": "case/001", "limit": 15}
        )
        assert limited.status_code == 200, limited.text
        assert seen.pop("limit") == 15

        # a limit below 1 would loop a paging client on an unmoving cursor
        bad_limit = await client.get(
            "/evals/e1/sample/events", params={"sample_id": "case/001", "limit": 0}
        )
        assert bad_limit.status_code == 400
        assert "limit" in bad_limit.json()["error"]

        missing = await client.get(
            "/evals/e1/sample/events", params={"sample_id": "missing"}
        )
        assert missing.status_code == 404


_SURROGATE = "x\ud800y"
_SURROGATE_ESCAPED = "x\\ud800y"


def _sent_event(**fields: object) -> Event:
    record_fields: dict[str, object] = {
        "kind": "message",
        "sender": "a",
        "content": fields.pop("content", "hi"),
    }
    rejection = CommunicationRejection(
        control=str(fields.pop("control", "admit")),
        reason=str(fields.pop("reason", "no")),
    )
    event_fields: dict[str, object] = {
        "kind": "sent",
        "source": "inspect_swarm",
        "agent": "a",
        "channel": "bus",
        "send": CommunicationSend(
            record=CommunicationRecord.model_validate(record_fields),
            rejected=rejection,
        ),
    }
    return CommunicationEvent.model_validate(event_fields | fields)


def _delivered_event(recipients: list[str]) -> Event:
    return CommunicationEvent(
        kind="delivered",
        source="inspect_swarm",
        agent="a",
        channel="bus",
        delivery=CommunicationDelivery(recipients=recipients),
    )


def _waited_event(**fields: object) -> Event:
    wait_fields: dict[str, object] = {"outcome": "ready", "duration": 1.0} | fields
    return CommunicationEvent(
        kind="waited",
        source="inspect_swarm",
        agent="a",
        wait=CommunicationWait.model_validate(wait_fields),
    )


def _swarm_event(**fields: object) -> Event:
    return SwarmEvent.model_validate({"kind": "final", "data": {}} | fields)


# (projected key, expected value, content tier only, event)
_SURROGATE_FIELDS: dict[str, tuple[str, object, bool, Event]] = {
    "communication.source": (
        "source",
        _SURROGATE_ESCAPED,
        False,
        _sent_event(source=_SURROGATE),
    ),
    "communication.agent": (
        "agent",
        _SURROGATE_ESCAPED,
        False,
        _sent_event(agent=_SURROGATE),
    ),
    "communication.channel": (
        "channel",
        _SURROGATE_ESCAPED,
        False,
        _sent_event(channel=_SURROGATE),
    ),
    "communication.record_ids": (
        "record_ids",
        [_SURROGATE_ESCAPED],
        False,
        _sent_event(record_ids=[_SURROGATE]),
    ),
    "communication.data": (
        "data",
        '{"k": "x\\ud800y"}',
        True,
        _sent_event(data={"k": _SURROGATE}),
    ),
    "send.record.content": (
        "content",
        _SURROGATE_ESCAPED,
        True,
        _sent_event(content=_SURROGATE),
    ),
    "send.rejected.control": (
        "rejected",
        _SURROGATE_ESCAPED,
        False,
        _sent_event(control=_SURROGATE),
    ),
    "send.rejected.reason": (
        "reason",
        _SURROGATE_ESCAPED,
        True,
        _sent_event(reason=_SURROGATE),
    ),
    "delivery.recipients": (
        "recipients",
        [_SURROGATE_ESCAPED],
        False,
        _delivered_event([_SURROGATE]),
    ),
    "wait.channels": (
        "channels",
        [_SURROGATE_ESCAPED],
        False,
        _waited_event(channels=[_SURROGATE]),
    ),
    "wait.outcome": (
        "outcome",
        _SURROGATE_ESCAPED,
        False,
        _waited_event(outcome=_SURROGATE),
    ),
    "swarm.kind": ("kind", _SURROGATE_ESCAPED, False, _swarm_event(kind=_SURROGATE)),
    "swarm.member": (
        "member",
        _SURROGATE_ESCAPED,
        False,
        _swarm_event(member=_SURROGATE),
    ),
    "swarm.data": (
        "data",
        '{"k": "x\\ud800y"}',
        True,
        _swarm_event(data={"k": _SURROGATE}),
    ),
}


@pytest.mark.parametrize("content", [False, True], ids=["metadata", "content"])
@pytest.mark.parametrize("field", list(_SURROGATE_FIELDS))
async def test_sample_events_endpoint_serializes_surrogates_in_swarm_events(
    monkeypatch: pytest.MonkeyPatch, field: str, content: bool
) -> None:
    """A lone surrogate in any projected string of the swarm events is escaped.

    Producers record these strings as given, so any of them can hold one; the
    response escapes it rather than failing to encode, at both compact tiers.
    """
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.events import _project

    key, expected, content_only, event = _SURROGATE_FIELDS[field]

    async def _fake(
        eval_id: str, sample_id: str, epoch: int, *, content: bool, **kwargs: object
    ) -> dict[str, object]:
        projected = _project(event, content=content, full=False)
        return {"events": [projected], "next": "c", "done": True}

    monkeypatch.setattr(server_mod, "sample_events", _fake)

    params = {"sample_id": "1"} | ({"content": "true"} if content else {})
    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        response = await client.get("/evals/e1/sample/events", params=params)
    assert response.status_code == 200, response.text
    [projected] = response.json()["events"]
    if content or not content_only:
        assert projected[key] == expected
    else:
        assert key not in projected


async def test_sample_messages_endpoint_round_trips_and_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sample-messages route passes `tail`/`full`, round-trips a reserved id, 404s.

    `GET /evals/<id>/sample/messages`: `sample_id` as a query param (so
    reserved chars address), `tail`/`full` forwarded, and a missing sample →
    404. The helper logic is unit-tested in test_messages.py; this pins the
    route wiring.
    """
    from inspect_ai._control import server as server_mod

    seen: dict[str, object] = {}

    async def _fake(
        eval_id: str,
        sample_id: str,
        epoch: int,
        *,
        tail: object,
        content: object,
        full: object,
    ) -> dict[str, object] | None:
        seen["sample_id"] = sample_id
        seen["tail"] = tail
        seen["content"] = content
        seen["full"] = full
        if sample_id == "missing":
            return None
        return {"as_of": 1.0, "status": "running", "count": 0, "messages": []}

    monkeypatch.setattr(server_mod, "sample_messages", _fake)

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        ok = await client.get(
            "/evals/e1/sample/messages",
            params={"sample_id": "case/001", "tail": 5, "full": "true"},
        )
        assert ok.status_code == 200, ok.text
        assert seen["sample_id"] == "case/001"  # reserved-char id round-trips
        assert seen["tail"] == 5
        assert seen["full"] is True
        assert seen["content"] is False  # metadata-only default

        # `content=true` (the free-text opt-in) rides down
        with_content = await client.get(
            "/evals/e1/sample/messages",
            params={"sample_id": "case/001", "content": "true"},
        )
        assert with_content.status_code == 200, with_content.text
        assert seen["content"] is True

        missing = await client.get(
            "/evals/e1/sample/messages", params={"sample_id": "missing"}
        )
        assert missing.status_code == 404


async def test_sample_store_endpoint_round_trips_and_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sample-store route passes repeatable `key`/`full`, round-trips a reserved id, 404s.

    `GET /evals/<id>/sample/store`: `sample_id` as a query param (so reserved
    chars address), `key` repeatable on the wire, `content`/`full` forwarded,
    and a missing sample → 404. The helper logic is unit-tested in
    test_store.py; this pins the route wiring.
    """
    from inspect_ai._control import server as server_mod

    seen: dict[str, object] = {}

    async def _fake(
        eval_id: str,
        sample_id: str,
        epoch: int,
        *,
        keys: object,
        content: object,
        full: object,
    ) -> dict[str, object] | None:
        seen["sample_id"] = sample_id
        seen["keys"] = keys
        seen["content"] = content
        seen["full"] = full
        if sample_id == "missing":
            return None
        return {"as_of": 1.0, "status": "running", "count": 0, "store": {}}

    monkeypatch.setattr(server_mod, "sample_store", _fake)

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        ok = await client.get(
            "/evals/e1/sample/store",
            params=[
                ("sample_id", "case/001"),
                ("key", "phase"),
                ("key", "AgentState:*"),
                ("full", "true"),
            ],
        )
        assert ok.status_code == 200, ok.text
        assert seen["sample_id"] == "case/001"  # reserved-char id round-trips
        assert seen["keys"] == ["phase", "AgentState:*"]  # `key` repeats
        assert seen["full"] is True
        assert seen["content"] is False  # metadata-only default

        # an unfiltered read reaches the helper with no key selection
        unfiltered = await client.get(
            "/evals/e1/sample/store",
            params={"sample_id": "case/001", "content": "true"},
        )
        assert unfiltered.status_code == 200, unfiltered.text
        assert seen["keys"] is None
        assert seen["content"] is True

        missing = await client.get(
            "/evals/e1/sample/store", params={"sample_id": "missing"}
        )
        assert missing.status_code == 404


async def test_samples_endpoint_parses_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GET /evals/<id>/samples` parses `filter` and defaults it off.

    The state-layer filtering is unit-tested; this pins the route wiring —
    `filter=errors` reaches the state layer as "errors", an omitted param
    keeps the full listing (None), an unrecognized filter value is
    rejected (422) rather than silently answered with the full listing,
    since the CLI trusts the filter was applied and keeps no fallback, and
    `content` forwards (metadata-only default, `content=true` opt-in).
    """
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.state import SampleListing

    seen: dict[str, object] = {}

    async def _fake(
        eval_id: str,
        active_since: float | None = None,
        statuses: frozenset[str] | None = None,
        limit: int | None = None,
        sample_filter: str | None = None,
        content: bool = False,
    ) -> SampleListing:
        seen["eval_id"] = eval_id
        seen["sample_filter"] = sample_filter
        seen["content"] = content
        return SampleListing(counts={}, samples=[], truncated=False)

    monkeypatch.setattr(server_mod, "current_sample_listing", _fake)

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        filtered = await client.get("/evals/e1/samples", params={"filter": "errors"})
        assert filtered.status_code == 200, filtered.text
        assert seen["sample_filter"] == "errors"

        default = await client.get("/evals/e1/samples")
        assert default.status_code == 200, default.text
        assert seen["sample_filter"] is None
        assert seen["content"] is False  # metadata-only default

        # `content=true` (the free-text opt-in) rides down
        with_content = await client.get("/evals/e1/samples", params={"content": "true"})
        assert with_content.status_code == 200, with_content.text
        assert seen["content"] is True

        seen.clear()
        unknown = await client.get("/evals/e1/samples", params={"filter": "bogus"})
        assert unknown.status_code == 422, unknown.text
        assert "sample_filter" not in seen  # rejected before the state layer


async def test_404_body_shape_distinguishes_missing_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Handler 404s carry ``{"error": ...}``; the router's 404 does not.

    The CLI reads this distinction (`_handler_404`) to report version skew
    definitively when a route doesn't exist on an older server — see the
    convention comment in ``_build_app``. A handler 404 that dropped the
    ``error`` key would misreport an entity-not-found as version skew.
    """
    from inspect_ai._cli.ctl._http import _handler_404
    from inspect_ai._control import server as server_mod

    monkeypatch.setattr(
        server_mod,
        "cancel_task",
        lambda task_id, action="cancel", dry_run=False: None,
    )

    app = server_mod.ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        handler = await client.post("/tasks/nope/cancel")
        assert handler.status_code == 404
        assert _handler_404(handler)

        router = await client.post("/tasks/nope/endpoint-from-the-future")
        assert router.status_code == 404
        assert not _handler_404(router)


def test_resolve_ctl_server_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``ctl_server`` param resolves to ``(enabled, keep_alive)``.

    ``None`` and ``True`` are the default-on shape, ``False`` disables,
    ``"keep"`` enables + parks. The CLI string spellings are accepted
    case-insensitively so programmatic callers can forward a flag or
    ``INSPECT_EVAL_CTL_SERVER`` env value verbatim. Any other string is
    rejected rather than silently treated as ``True`` — it's more likely a
    typo of ``keep``, and dropping the requested park would strand the
    user.
    """
    from inspect_ai._control.server import CTL_SERVER_ENV_VAR, resolve_ctl_server
    from inspect_ai._util.error import PrerequisiteError

    # the suite-wide fixture sets the env var; this test pins the bare default
    monkeypatch.delenv(CTL_SERVER_ENV_VAR, raising=False)

    assert resolve_ctl_server(None) == (True, False)
    assert resolve_ctl_server(True) == (True, False)
    assert resolve_ctl_server(False) == (False, False)
    assert resolve_ctl_server("keep") == (True, True)
    # `keep-alive` is still accepted as a legacy alias for `keep`
    assert resolve_ctl_server("keep-alive") == (True, True)

    # CLI / env-var spellings forwarded verbatim
    assert resolve_ctl_server("true") == (True, False)
    assert resolve_ctl_server("yes") == (True, False)
    assert resolve_ctl_server("1") == (True, False)
    assert resolve_ctl_server("false") == (False, False)
    assert resolve_ctl_server("no") == (False, False)
    assert resolve_ctl_server("0") == (False, False)
    assert resolve_ctl_server("TRUE") == (True, False)
    assert resolve_ctl_server("KEEP") == (True, True)
    assert resolve_ctl_server("Keep-Alive") == (True, True)

    with pytest.raises(PrerequisiteError, match="keepalive"):
        resolve_ctl_server("keepalive")


def test_resolve_ctl_server_reads_env_when_unspecified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ctl_server=None`` falls back to ``INSPECT_EVAL_CTL_SERVER``.

    The documented CI-wide switch has to reach in-process ``eval()`` calls,
    not just the CLI (where click's ``envvar`` handles it) — a pytest run
    setting ``INSPECT_EVAL_CTL_SERVER=false`` must skip the bind. Explicit
    values win over the env var; an empty value counts as unset (as click
    treats it); an unparseable value is rejected naming the env var.
    """
    from inspect_ai._control.server import CTL_SERVER_ENV_VAR, resolve_ctl_server
    from inspect_ai._util.error import PrerequisiteError

    monkeypatch.setenv(CTL_SERVER_ENV_VAR, "false")
    assert resolve_ctl_server(None) == (False, False)
    assert resolve_ctl_server(True) == (True, False)
    assert resolve_ctl_server("keep") == (True, True)

    monkeypatch.setenv(CTL_SERVER_ENV_VAR, "keep")
    assert resolve_ctl_server(None) == (True, True)
    assert resolve_ctl_server(False) == (False, False)

    monkeypatch.setenv(CTL_SERVER_ENV_VAR, "")
    assert resolve_ctl_server(None) == (True, False)

    monkeypatch.setenv(CTL_SERVER_ENV_VAR, "keepalive")
    with pytest.raises(PrerequisiteError, match=CTL_SERVER_ENV_VAR):
        resolve_ctl_server(None)


def test_eval_honours_ctl_server_env(
    monkeypatch: pytest.MonkeyPatch, short_data_dir: Path
) -> None:
    """An in-process ``eval()`` skips the bind under ``INSPECT_EVAL_CTL_SERVER=false``.

    Pins the end-to-end effect of the env fallback: no discovery file is
    published (nothing for ``inspect ctl`` to find), where the explicit
    ``ctl_server=True`` on the same task does publish one.
    """
    from inspect_ai import Task, eval
    from inspect_ai._control.discovery import list_discovered_servers
    from inspect_ai._control.server import CTL_SERVER_ENV_VAR
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import Generate, Solver, TaskState, solver

    published: list[int] = []

    # observed from inside the sample: the server binds after run-start hooks
    # fire and tears down before the eval returns
    @solver
    def probe() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            published.append(len(list_discovered_servers()))
            return state

        return solve

    task = Task(dataset=[Sample(input="hi")], solver=probe())
    monkeypatch.setenv(CTL_SERVER_ENV_VAR, "false")
    eval(task, model="mockllm/model", display="none", log_dir=str(short_data_dir))
    assert published == [0]

    published.clear()
    eval(
        task,
        model="mockllm/model",
        display="none",
        log_dir=str(short_data_dir),
        ctl_server=True,
    )
    assert published == [1]


@pytest.mark.real_ctl_server
def test_eval_logs_freed_after_control_server_stops(short_data_dir: Path) -> None:
    """The logs ``eval()`` returns are freed once the caller drops them.

    The process-wide app keeps the last control server after it stops, so the
    server must not keep the run's context (the run queue and its logs).
    """
    import gc
    import weakref

    from inspect_ai import Task, eval
    from inspect_ai._control.discovery import list_discovered_servers
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import Generate, Solver, TaskState, solver

    published: list[int] = []

    @solver
    def probe() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            published.append(len(list_discovered_servers()))
            return state

        return solve

    logs = eval(
        Task(dataset=[Sample(input="hi")], solver=probe()),
        model="mockllm/model",
        display="none",
        log_dir=str(short_data_dir),
    )
    assert published == [1]
    log_ref = weakref.ref(logs[0])
    del logs
    gc.collect()
    assert log_ref() is None


def test_eval_set_honours_ctl_server_env_from_dotenv(
    monkeypatch: pytest.MonkeyPatch, short_data_dir: Path, tmp_path: Path
) -> None:
    """The first ``eval_set()`` in a process honours ``INSPECT_EVAL_CTL_SERVER`` from ``.env``.

    ``eval_set()`` resolves the setting up front and hands the inner
    ``eval()`` an explicit value, so it has to load the project ``.env``
    itself: before the fix the first call bound the server (nothing had
    loaded ``.env`` yet) and only the second call, seeing the variable the
    first call's ``eval()`` had loaded, skipped it. An explicit argument
    still wins over the ``.env`` value.
    """
    from inspect_ai import Task, eval_set
    from inspect_ai._control.discovery import list_discovered_servers
    from inspect_ai._control.server import CTL_SERVER_ENV_VAR
    from inspect_ai.dataset import Sample
    from inspect_ai.solver import Generate, Solver, TaskState, solver

    published: list[int] = []

    @solver
    def probe() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            published.append(len(list_discovered_servers()))
            return state

        return solve

    # the variable must come from the .env file alone (the autouse fixture
    # sets it in the process environment; load_dotenv doesn't override)
    monkeypatch.delenv(CTL_SERVER_ENV_VAR, raising=False)
    (tmp_path / ".env").write_text(f"{CTL_SERVER_ENV_VAR}=false\n")
    monkeypatch.chdir(tmp_path)

    task = Task(dataset=[Sample(input="hi")], solver=probe(), name="probe")
    eval_set(
        task,
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path / "logs-env"),
    )
    assert published == [0]

    published.clear()
    eval_set(
        task,
        model="mockllm/model",
        display="none",
        log_dir=str(tmp_path / "logs-explicit"),
        ctl_server=True,
    )
    assert published == [1]


def test_stop_is_prompt_when_idle(short_data_dir: Path) -> None:
    """Tearing down an idle server takes milliseconds, not uvicorn's polls.

    Regression for meridianlabs-ai/inspect_ai#393: stock uvicorn notices
    ``should_exit`` only on its 100ms main-loop tick and then sleeps another
    unconditional 100ms in ``shutdown()``, so every ``eval()`` paid 100-200ms
    at teardown. The server now wakes on the exit signal and skips the settle
    sleep when no connection is open. The bound is deliberately below the
    100ms floor the stock path can't get under; the minimum over a few cycles
    keeps a loaded runner's one-off stall from failing the assertion.
    """
    import time

    from inspect_ai._control.server import ControlServer

    async def cycle() -> float:
        server = ControlServer(run_id="run-1")
        await server.start()
        # let the serve task reach its main loop, so the stop below exercises
        # the wake-up rather than racing the startup
        while not server._uvicorn_server.started:
            await asyncio.sleep(0.001)
        started = time.perf_counter()
        await server.stop()
        return time.perf_counter() - started

    async def run() -> float:
        return min([await cycle() for _ in range(3)])

    assert asyncio.run(run()) < 0.08


def test_should_exit_wakes_a_blocked_loop(short_data_dir: Path) -> None:
    """Setting ``should_exit`` from outside the loop ends the serve task promptly.

    uvicorn's signal handler assigns ``should_exit`` from a signal context
    while the loop sits in ``select()``; a plain ``Event.set()`` there only
    queues a callback the blocked loop won't see until its next 1s tick. The
    setter goes through the loop's self-pipe instead. Modelled here with a
    thread (the same "loop is idle, setter runs outside a callback" shape),
    bounded well under the 1s tick.
    """
    import threading
    import time

    from inspect_ai._control.server import ControlServer

    async def run() -> float:
        server = ControlServer(run_id="run-1")
        await server.start()
        try:
            uvicorn_server = server._uvicorn_server
            serve_task = server._serve_task
            assert serve_task is not None
            while not uvicorn_server.started:
                await asyncio.sleep(0.001)

            def _exit_from_thread() -> None:
                uvicorn_server.should_exit = True

            started = time.perf_counter()
            threading.Timer(0.05, _exit_from_thread).start()
            await asyncio.wait_for(serve_task, timeout=5)
            return time.perf_counter() - started
        finally:
            await server.stop()

    assert asyncio.run(run()) < 0.5


def test_uvicorn_shutdown_mirror_is_current() -> None:
    """The uvicorn sources our ``PromptExitServer`` mirrors haven't changed.

    ``shutdown()`` reimplements ``uvicorn.Server.shutdown`` (to make its
    settle sleep conditional) and ``main_loop()`` replaces the polling loop,
    both relying on ``should_exit`` being a plain attribute the subclass can
    shadow with a property. ``uvicorn`` is unpinned, so pin the mirrored
    code here: when an upgrade changes it, re-check the subclass in
    ``_prompt_exit_server_class`` against the new code and update the hashes.

    The digest covers code tokens only — comments and blank lines are dropped
    so a comment-only upstream edit doesn't trip it. (Token streams, unlike
    ``ast.dump`` output, are stable across the Python versions CI runs.)
    """
    import hashlib
    import inspect
    import io
    import textwrap
    import tokenize

    import uvicorn.server

    structural = {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT}
    significant = {tokenize.NAME, tokenize.NUMBER, tokenize.STRING, tokenize.OP}

    def digest(name: str) -> str:
        source = inspect.getsource(getattr(uvicorn.server.Server, name))
        tokens = tokenize.generate_tokens(io.StringIO(textwrap.dedent(source)).readline)
        parts = [
            tokenize.tok_name[tok.type] if tok.type in structural else tok.string
            for tok in tokens
            if tok.type in structural or tok.type in significant
        ]
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    assert not isinstance(
        inspect.getattr_static(uvicorn.server.Server, "should_exit", None), property
    )
    accepted = {
        # uvicorn 0.54.0, 0.55.0 (asyncio.timeout in place of wait_for)
        "shutdown": {"248c7bf71a637115", "2ce3eb89b04d05a7"},
        "main_loop": {"c50e6ef76aa27676"},
    }
    changed = {
        name: digest(name)
        for name, digests in accepted.items()
        if digest(name) not in digests
    }
    assert not changed, (
        f"uvicorn {uvicorn.__version__} changed {changed}, which PromptExitServer"
        " mirrors. Re-check it, then add the new digest."
    )


def test_stop_drains_an_open_connection(short_data_dir: Path) -> None:
    """An idle keep-alive connection is closed by ``stop()``, which still returns.

    The prompt-shutdown path skips uvicorn's settle sleep only when no
    connection is open; with one open it must still shut the connection
    (the client sees EOF) and complete rather than hang on the drain.
    """
    import socket

    from inspect_ai._control.server import ControlServer

    async def run() -> bytes:
        server = ControlServer(run_id="run-1")
        await server.start()
        assert server.socket_path is not None
        loop = asyncio.get_running_loop()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.setblocking(False)
        try:
            await loop.sock_connect(client, str(server.socket_path))
            # a served request leaves the connection open (keep-alive)
            await loop.sock_sendall(client, b"GET /tasks HTTP/1.1\r\nHost: x\r\n\r\n")
            response = await asyncio.wait_for(loop.sock_recv(client, 65536), 5)
            assert response.startswith(b"HTTP/1.1 200")
            await asyncio.wait_for(server.stop(), 5)
            # the server closed its side: the client reads EOF
            return await asyncio.wait_for(loop.sock_recv(client, 1), 5)
        finally:
            client.close()

    assert asyncio.run(run()) == b""


def test_build_app_is_shared_and_rebound(monkeypatch: pytest.MonkeyPatch) -> None:
    """One FastAPI app per process, bound to whichever server built it last.

    The route table is static and costs ~40ms to build, so it's cached; the
    per-server state routes need rides ``app.state.server``. ``GET /tasks``
    must report the *bound* server's ``started_at``.
    """
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.server import ControlServer

    seen: list[float] = []

    async def _record(started_at: float) -> list[dict]:
        seen.append(started_at)
        return []

    monkeypatch.setattr(server_mod, "current_eval_summaries", _record)

    async def scenario() -> None:
        first = ControlServer(run_id="a")
        second = ControlServer(run_id="b")
        second._started_at = first.started_at + 100
        app_a = first._build_app()
        app_b = second._build_app()
        assert app_a is app_b
        transport = httpx.ASGITransport(app=app_b)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            assert (await client.get("/tasks")).status_code == 200
        assert seen == [second.started_at]

    asyncio.run(scenario())


def test_control_server_disabled_binds_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """``enabled=False`` (the ``--ctl-server=false`` path) skips the bind.

    Yields ``None`` and publishes no discovery file — nothing for
    ``inspect ctl`` to find.
    """
    import inspect_ai._control.discovery as discovery
    from inspect_ai._control.discovery import list_discovered_servers
    from inspect_ai._control.server import control_server

    def _stub_data_dir(subdir: str | None = None):
        path = (tmp_path / (subdir or "")).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(discovery, "inspect_data_dir", _stub_data_dir)

    async def run() -> None:
        async with control_server(run_id="run-off", enabled=False) as srv:
            assert srv is None
            assert list_discovered_servers() == []
            assert list(discovery.discovery_dir().glob("*")) == []

    asyncio.run(run())


def test_release_before_park_skips_it() -> None:
    """A release received while the eval is still running means "exit when done".

    The intent is process-wide: the standalone park's wait must return
    immediately, and the eval-set park — which binds a FRESH server after the
    run's server is gone — must see it too. The intent resets at the outermost
    run boundary so a prior run's release can't leak into the next run's park.
    """
    from inspect_ai._control.server import (
        ControlServer,
        keep_alive_intent,
        request_keep_alive,
        request_release,
        reset_keep_alive,
        wait_for_shutdown_async,
    )

    reset_keep_alive()
    try:
        # a mid-run release wins the last word over an earlier keep...
        request_keep_alive()
        request_release()
        assert keep_alive_intent() is False

        # ...so a later park's wait returns immediately, even on a fresh
        # server (the eval-set park shape)
        async def park() -> None:
            await asyncio.wait_for(
                wait_for_shutdown_async(ControlServer(run_id="fresh")), timeout=5
            )

        asyncio.run(park())
    finally:
        reset_keep_alive()


def test_keep_after_release_rearms_the_park() -> None:
    """A keep -> release -> keep while running leaves the process parking.

    The regression: release used to latch irreversibly, so a keep that
    followed it was ignored. Now the intent is last-write-wins and the park
    re-checks it, so the final keep re-arms the park — it blocks until a
    *subsequent* release.
    """
    from inspect_ai._control.server import (
        ControlServer,
        keep_alive_intent,
        request_keep_alive,
        request_release,
        reset_keep_alive,
        wait_for_shutdown_async,
    )

    reset_keep_alive()
    try:

        async def scenario() -> None:
            server = ControlServer(run_id="test")
            request_keep_alive()
            request_release()
            request_keep_alive()  # last write wins
            assert keep_alive_intent() is True

            park = asyncio.ensure_future(wait_for_shutdown_async(server))
            await asyncio.sleep(0.1)
            assert not park.done()  # still parked, despite the earlier release

            # a fresh release now wakes it
            request_release()
            await server.notify_park_change()
            await asyncio.wait_for(park, timeout=5)

        asyncio.run(scenario())
    finally:
        reset_keep_alive()


async def test_release_route_clears_the_intent() -> None:
    """POST /release latches keep-alive off process-wide."""
    from inspect_ai._control.server import (
        ControlServer,
        keep_alive_intent,
        request_keep_alive,
        reset_keep_alive,
    )

    reset_keep_alive()
    try:
        request_keep_alive()
        server = ControlServer(run_id="test")
        app = server._build_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            response = await client.post("/release")
            assert response.status_code == 200

        assert keep_alive_intent() is False
    finally:
        reset_keep_alive()


def test_eval_set_park_skipped_when_intent_off() -> None:
    """An off intent makes the eval-set park return without binding.

    The eval-set park binds a fresh server, so the module-level intent is the
    only carrier of a release received during the run. A regression here would
    bind a real control server and park forever — bounded by the wait_for
    timeout.
    """
    from inspect_ai._control.server import request_release, reset_keep_alive
    from inspect_ai._eval.evalset import _keep_alive_park

    reset_keep_alive()
    try:
        request_release()  # intent off
        asyncio.run(asyncio.wait_for(_keep_alive_park("set-1", "/logs"), timeout=5))
    finally:
        reset_keep_alive()


def test_keep_alive_intent_last_write_wins() -> None:
    """Keep / release toggle a single intent; the last call wins."""
    from inspect_ai._control.server import (
        keep_alive_intent,
        request_keep_alive,
        request_release,
        reset_keep_alive,
    )

    reset_keep_alive()
    try:
        assert keep_alive_intent() is False  # default
        request_keep_alive()
        assert keep_alive_intent() is True
        request_release()
        assert keep_alive_intent() is False
        request_keep_alive()
        assert keep_alive_intent() is True  # a later keep overrides the release
    finally:
        reset_keep_alive()


async def test_keep_route_sets_the_intent() -> None:
    """POST /keep latches keep-alive on process-wide."""
    from inspect_ai._control.server import (
        ControlServer,
        keep_alive_intent,
        reset_keep_alive,
    )

    reset_keep_alive()
    try:
        server = ControlServer(run_id="test")
        app = server._build_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost"
        ) as client:
            response = await client.post("/keep")
            assert response.status_code == 200

        assert keep_alive_intent() is True
    finally:
        reset_keep_alive()


async def test_tasks_endpoint_decorates_keep_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /tasks stamps each task summary with the live keep-alive status."""
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.server import (
        ControlServer,
        request_keep_alive,
        reset_keep_alive,
    )

    async def _two_rows(started_at: float) -> list[dict]:
        return [{"task_id": "a"}, {"task_id": "b"}]

    monkeypatch.setattr(server_mod, "current_eval_summaries", _two_rows)

    reset_keep_alive()
    try:

        async def _get() -> list[dict]:
            app = ControlServer(run_id="test")._build_app()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                return (await client.get("/tasks")).json()

        # off by default
        rows = await _get()
        assert [r["keep_alive"] for r in rows] == [False, False]

        # flips on for every row once keep-alive is latched
        request_keep_alive()
        rows = await _get()
        assert [r["keep_alive"] for r in rows] == [True, True]
    finally:
        reset_keep_alive()


def test_keep_alive_intent_resets() -> None:
    """The keep-alive intent clears at the outermost run boundary."""
    from inspect_ai._control.server import (
        keep_alive_intent,
        request_keep_alive,
        reset_keep_alive,
    )

    reset_keep_alive()
    try:
        assert not keep_alive_intent()
        request_keep_alive()
        assert keep_alive_intent()
        reset_keep_alive()
        assert not keep_alive_intent()
    finally:
        reset_keep_alive()


async def test_tasks_rows_advertise_api_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every `/tasks` row is stamped with the server's control-API version.

    The version rides the row (like `keep_alive`) so HTTP consumers can gate
    version-dependent requests without an extra round trip; the discovery
    file carries the same value for the window before any task registers.
    """
    from inspect_ai._control import CONTROL_API_VERSION
    from inspect_ai._control import server as server_mod
    from inspect_ai._control.server import ControlServer

    async def _two_rows(started_at: float) -> list[dict]:
        return [{"task_id": "a"}, {"task_id": "b"}]

    monkeypatch.setattr(server_mod, "current_eval_summaries", _two_rows)

    app = ControlServer(run_id="test")._build_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost"
    ) as client:
        rows = (await client.get("/tasks")).json()
    assert [r["api_version"] for r in rows] == [CONTROL_API_VERSION] * 2


def test_start_advertises_api_version_in_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The discovery file published by `start()` carries CONTROL_API_VERSION.

    The CLI gates version-dependent config knobs on the discovery file's
    `api_version` before sending a mutation, so it must be published at bind
    time — including the window before any task registers, when `/tasks` is
    still empty.
    """
    import shutil
    import tempfile
    from pathlib import Path

    import inspect_ai._control.discovery as discovery
    from inspect_ai._control import CONTROL_API_VERSION
    from inspect_ai._control.discovery import list_discovered_servers
    from inspect_ai._control.server import ControlServer

    # short dir under /tmp: macOS pytest tmp_path blows past the AF_UNIX
    # 104-char socket-path limit (cf. the short_data_dir fixture in
    # test_eval_set_integration.py)
    dirpath = Path(tempfile.mkdtemp(prefix="ctl_ver_", dir="/tmp"))

    def _stub_data_dir(subdir: str | None = None) -> Path:
        path = (dirpath / (subdir or "")).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(discovery, "inspect_data_dir", _stub_data_dir)

    async def run() -> None:
        server = ControlServer(run_id="run-1")
        await server.start()
        try:
            assert [s.api_version for s in list_discovered_servers()] == [
                CONTROL_API_VERSION
            ]
        finally:
            await server.stop()

    try:
        asyncio.run(run())
    finally:
        shutil.rmtree(dirpath, ignore_errors=True)


# ---------------------------------------------------------------------------
# Peer credential (SO_PEERCRED / LOCAL_PEERCRED) check
# ---------------------------------------------------------------------------


def test_peer_uid_reports_own_uid_over_socketpair() -> None:
    """``peer_uid`` reads this process's euid off an AF_UNIX socketpair."""
    import os
    import socket

    from inspect_ai._util.sockets import peer_uid

    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX not available on this platform")

    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert peer_uid(a) == os.geteuid()
        assert peer_uid(b) == os.geteuid()
    finally:
        a.close()
        b.close()


def test_peer_uid_unpacks_high_uids_unsigned() -> None:
    """``uid_t`` is unsigned: peer uids >= 2**31 must not unpack negative.

    Regression: unpacking Linux ``struct ucred`` with a signed format mapped
    nfsnobody-style uids (4294967294) to -2, so the same-user comparison
    failed and the server dropped that user's own connection.
    """
    import socket
    import struct
    import sys
    from typing import cast

    from inspect_ai._util.sockets import peer_uid

    if sys.platform != "linux":
        pytest.skip("SO_PEERCRED struct ucred layout is Linux-specific")

    high_uid = 4294967294  # nfsnobody on older RHEL

    class FakeSocket:
        family = socket.AF_UNIX

        def getsockopt(self, level: int, optname: int, buflen: int = 0) -> bytes:
            assert level == socket.SOL_SOCKET and optname == socket.SO_PEERCRED
            return struct.pack("iII", 1234, high_uid, high_uid)

    assert peer_uid(cast(socket.socket, FakeSocket())) == high_uid


def test_control_server_rejects_mismatched_peer_uid(
    monkeypatch: pytest.MonkeyPatch, short_data_dir
) -> None:
    """A connection whose peer UID differs from the server's is dropped.

    The SO_PEERCRED / LOCAL_PEERCRED hardening: the connection must die at
    the transport layer (no HTTP response at all), not merely 4xx — a
    foreign-UID peer gets no protocol surface whatsoever. Forcing a real
    mismatch needs a second user, so the credential reader is stubbed; the
    genuine same-UID path is covered end-to-end by the acceptance test
    below.
    """
    import os

    import inspect_ai._control.server as server_mod
    from inspect_ai._control.server import control_server

    monkeypatch.setattr(server_mod, "peer_uid", lambda sock: os.geteuid() + 1)

    async def run() -> None:
        async with control_server(run_id="run-peercred-reject") as srv:
            assert srv is not None and srv.socket_path is not None
            transport = httpx.AsyncHTTPTransport(uds=str(srv.socket_path))
            async with httpx.AsyncClient(
                transport=transport, base_url="http://control"
            ) as client:
                with pytest.raises(httpx.TransportError):
                    await client.get("/tasks")

    asyncio.run(run())


@pytest.mark.parametrize(
    "stub_uid",
    [None, "own"],
    ids=["credential-unavailable-fails-open", "same-uid"],
)
def test_control_server_accepts_peer(
    monkeypatch: pytest.MonkeyPatch, short_data_dir, stub_uid
) -> None:
    """Same-UID peers are served; an unreadable credential fails open.

    ``same-uid`` runs the real credential read end-to-end over the bound
    socket. ``credential-unavailable`` stubs ``peer_uid`` to ``None``
    (platform without the API / failed getsockopt) and must still serve —
    the check is defence-in-depth on top of the filesystem permissions, so
    an indeterminate credential allows rather than bricking the surface.
    """
    from inspect_ai._control.server import control_server

    if stub_uid is None:
        import inspect_ai._control.server as server_mod

        monkeypatch.setattr(server_mod, "peer_uid", lambda sock: None)

    async def run() -> None:
        async with control_server(run_id="run-peercred-accept") as srv:
            assert srv is not None and srv.socket_path is not None
            transport = httpx.AsyncHTTPTransport(uds=str(srv.socket_path))
            async with httpx.AsyncClient(
                transport=transport, base_url="http://control"
            ) as client:
                response = await client.get("/tasks")
            assert response.status_code == 200

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Forced teardown on cancelled / timed-out stop (#6999)
# ---------------------------------------------------------------------------


def _run_on_selector_loop(coro: object) -> None:
    """Run ``coro`` on a ``SelectorEventLoop`` (compatible with Python 3.11+)."""
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(coro)  # type: ignore[arg-type]


async def _start_tcp_control_server(run_id: str) -> tuple[object, int]:
    """Start a ControlServer over loopback TCP for cross-platform loop tests."""
    import socket

    import uvicorn

    from inspect_ai._control.server import (
        ControlServer,
        _control_http_protocol,
        _prompt_exit_server_class,
        _ShutdownFlag,
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port = sock.getsockname()[1]

    cs = ControlServer(run_id=run_id)
    cs._sock = sock
    app = cs._build_app()
    flag = _ShutdownFlag()
    cs._shutdown_flag = flag
    config = uvicorn.Config(
        app,
        log_config=None,
        log_level="warning",
        access_log=False,
        timeout_keep_alive=5,
        http=_control_http_protocol(flag),
        lifespan="off",
    )
    server = _prompt_exit_server_class()(config, shutdown_flag=flag)
    cs._uvicorn_server = server
    cs._serve_task = asyncio.create_task(
        server.serve(sockets=[sock]), name="inspect-ctl-server"
    )
    return cs, port


def test_cancelled_stop_tears_down_listener_connections_and_context() -> None:
    """A cancelled ``stop()`` closes listeners, aborts clients, and frees context.

    Regression for #6999: cancelling ``stop()`` mid-drain left uvicorn's
    listener registered on the selector, open connections serving requests,
    and the run's ContextVars pinned on the loop.
    """
    import contextvars
    import gc
    import socket
    import weakref

    from inspect_ai._control.server import ControlServer

    run_var: contextvars.ContextVar[object] = contextvars.ContextVar("run_var")

    class _Payload:
        pass

    async def scenario() -> None:
        payload: _Payload | None = _Payload()
        ref = weakref.ref(payload)

        async def first_run(value: object) -> socket.socket:
            run_var.set(value)
            server_obj, port = await _start_tcp_control_server("one")
            server = server_obj
            assert isinstance(server, ControlServer)
            loop = asyncio.get_running_loop()
            raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            raw.setblocking(False)
            await loop.sock_connect(raw, ("127.0.0.1", port))
            await loop.sock_sendall(raw, b"GET /tasks HTTP/1.1\r\nHost: x\r\n\r\n")
            resp = await asyncio.wait_for(loop.sock_recv(raw, 4096), 2.0)
            assert resp.startswith(b"HTTP/1.1 200")

            stop_task = asyncio.ensure_future(server.stop())
            await asyncio.sleep(0)
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
            return raw

        raw = await asyncio.create_task(first_run(payload))
        try:
            with contextlib.suppress(ConnectionError):
                eof = await asyncio.wait_for(
                    asyncio.get_running_loop().sock_recv(raw, 4096), 1.0
                )
                assert eof == b""
        finally:
            raw.close()

        payload = None
        for _ in range(5):
            await asyncio.sleep(0)
        gc.collect()
        assert ref() is None, "run context leaked after cancelled stop()"

        second_obj, port2 = await _start_tcp_control_server("two")
        assert isinstance(second_obj, ControlServer)
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port2}"
            ) as client:
                r = await asyncio.wait_for(client.get("/tasks"), 2.0)
                assert r.status_code == 200
        finally:
            await second_obj.stop()

    _run_on_selector_loop(scenario())


def test_cancel_during_startup_unregisters_listener_fd() -> None:
    """Cancellation inside ``create_server()`` still unregisters the listener fd.

    If cancellation lands after ``loop.create_server()`` registers the reader
    callback on the selector but before uvicorn appends to ``self.servers``,
    ``force_shutdown`` must unregister by file descriptor so the selector
    stays clean and the run context is released.
    """
    import contextvars
    import gc
    import socket
    import weakref

    import uvicorn

    from inspect_ai._control.server import (
        ControlServer,
        _control_http_protocol,
        _prompt_exit_server_class,
        _ShutdownFlag,
    )

    run_var: contextvars.ContextVar[object] = contextvars.ContextVar("run_var")

    class _Payload:
        pass

    async def scenario() -> None:
        from typing import Any

        loop = asyncio.get_running_loop()
        orig_create_server: Any = loop.create_server
        intercepted = False

        async def cancel_mid_create_server(*args: Any, **kwargs: Any) -> Any:
            nonlocal intercepted
            if not intercepted:
                intercepted = True
                # Register the listener reader on the selector, then cancel
                # before uvicorn receives the asyncio.Server to append.
                await orig_create_server(*args, **kwargs)
                raise asyncio.CancelledError()
            return await orig_create_server(*args, **kwargs)

        payload: _Payload | None = _Payload()
        ref = weakref.ref(payload)

        async def first_run(value: object) -> None:
            run_var.set(value)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            cs = ControlServer(run_id="mid-startup")
            cs._sock = sock
            flag = _ShutdownFlag()
            cs._shutdown_flag = flag
            cfg = uvicorn.Config(
                cs._build_app(),
                log_config=None,
                log_level="warning",
                access_log=False,
                http=_control_http_protocol(flag),
                lifespan="off",
            )
            srv = _prompt_exit_server_class()(cfg, shutdown_flag=flag)
            cs._uvicorn_server = srv
            setattr(loop, "create_server", cancel_mid_create_server)
            try:
                cs._serve_task = asyncio.create_task(srv.serve(sockets=[sock]))
                with contextlib.suppress(asyncio.CancelledError):
                    await cs._serve_task
                assert srv.servers == []
            finally:
                setattr(loop, "create_server", orig_create_server)
                await cs.stop()

        await asyncio.create_task(first_run(payload))
        payload = None
        for _ in range(5):
            await asyncio.sleep(0)
        gc.collect()
        assert ref() is None

        second_obj, port2 = await _start_tcp_control_server("after-mid-startup")
        assert isinstance(second_obj, ControlServer)
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port2}"
            ) as client:
                r = await asyncio.wait_for(client.get("/tasks"), 2.0)
                assert r.status_code == 200
        finally:
            await second_obj.stop()

    _run_on_selector_loop(scenario())


def test_same_tick_accepted_connection_rejected_after_forced_stop() -> None:
    """A connection accepted on the same tick as forced stop cannot reach the app."""
    import socket

    from inspect_ai._control.server import (
        ControlServer,
        keep_alive_intent,
        reset_keep_alive,
    )

    async def scenario() -> None:
        reset_keep_alive()
        try:
            server_obj, port = await _start_tcp_control_server("same-tick")
            assert isinstance(server_obj, ControlServer)
            while not server_obj._uvicorn_server.started:
                await asyncio.sleep(0.001)

            loop = asyncio.get_running_loop()
            raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            raw.setblocking(False)
            await loop.sock_connect(raw, ("127.0.0.1", port))

            stop_task = asyncio.ensure_future(server_obj.stop())
            await asyncio.sleep(0)
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task

            try:
                await loop.sock_sendall(
                    raw,
                    b"POST /keep HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n",
                )
                data = await asyncio.wait_for(loop.sock_recv(raw, 4096), 1.0)
                assert data == b""
            except (OSError, ConnectionError):
                pass
            finally:
                raw.close()

            await asyncio.sleep(0.02)
            assert not keep_alive_intent()
        finally:
            reset_keep_alive()

    _run_on_selector_loop(scenario())


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
def test_inflight_request_gets_eof_on_forced_stop(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """In-flight requests see EOF (not a hang) on cancelled or timed-out stop."""
    import contextvars
    import gc
    import socket
    import weakref

    from inspect_ai._control import server as server_mod
    from inspect_ai._control.server import ControlServer

    run_var: contextvars.ContextVar[object] = contextvars.ContextVar("run_var")

    class _Payload:
        pass

    async def scenario() -> None:
        entered = asyncio.Event()
        never = asyncio.Event()

        async def _stuck_summaries(started_at: float) -> list[dict[str, object]]:
            entered.set()
            await never.wait()
            return []

        monkeypatch.setattr(server_mod, "current_eval_summaries", _stuck_summaries)
        if mode == "timeout":
            monkeypatch.setattr(server_mod, "_STOP_DRAIN_TIMEOUT", 0.05)

        payload: _Payload | None = _Payload()
        ref = weakref.ref(payload)

        async def run_once(value: object) -> None:
            run_var.set(value)
            server_obj, port = await _start_tcp_control_server(f"inflight-{mode}")
            assert isinstance(server_obj, ControlServer)
            loop = asyncio.get_running_loop()
            raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            raw.setblocking(False)
            try:
                await loop.sock_connect(raw, ("127.0.0.1", port))
                await loop.sock_sendall(raw, b"GET /tasks HTTP/1.1\r\nHost: x\r\n\r\n")
                await asyncio.wait_for(entered.wait(), 2.0)

                if mode == "cancel":
                    stop_task = asyncio.ensure_future(server_obj.stop())
                    await asyncio.sleep(0)
                    stop_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stop_task
                else:
                    await asyncio.wait_for(server_obj.stop(), 2.0)

                with contextlib.suppress(ConnectionError):
                    data = await asyncio.wait_for(loop.sock_recv(raw, 4096), 1.0)
                    assert data == b""
            finally:
                raw.close()

        await asyncio.create_task(run_once(payload))
        payload = None
        for _ in range(5):
            await asyncio.sleep(0)
        gc.collect()
        assert ref() is None

    _run_on_selector_loop(scenario())


def test_should_exit_and_cancel_same_tick_exits_promptly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setting ``should_exit`` and cancelling on the same tick never hangs.

    Regression for the Python 3.11 ``asyncio.wait_for`` cancellation-swallowing
    bug in ``PromptExitServer.main_loop``: when ``should_exit`` wakes the loop
    on the same tick the serve task is cancelled, the task must cancel and
    force-close instead of falling into uvicorn's unbounded graceful shutdown.
    """
    import socket

    from inspect_ai._control import server as server_mod
    from inspect_ai._control.server import ControlServer

    async def scenario() -> None:
        entered = asyncio.Event()
        never = asyncio.Event()

        async def _stuck_summaries(started_at: float) -> list[dict[str, object]]:
            entered.set()
            await never.wait()
            return []

        monkeypatch.setattr(server_mod, "current_eval_summaries", _stuck_summaries)
        server_obj, port = await _start_tcp_control_server("same-tick-exit-cancel")
        assert isinstance(server_obj, ControlServer)
        while not server_obj._uvicorn_server.started:
            await asyncio.sleep(0.001)

        loop = asyncio.get_running_loop()
        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw.setblocking(False)
        try:
            await loop.sock_connect(raw, ("127.0.0.1", port))
            await loop.sock_sendall(raw, b"GET /tasks HTTP/1.1\r\nHost: x\r\n\r\n")
            await asyncio.wait_for(entered.wait(), 2.0)

            assert server_obj._serve_task is not None
            server_obj._uvicorn_server.should_exit = True
            server_obj._serve_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait_for(server_obj._serve_task, 1.0)
        finally:
            raw.close()
            await server_obj.stop()

    _run_on_selector_loop(scenario())


def test_uds_cancelled_stop_allows_second_control_server(
    short_data_dir: Path,
) -> None:
    """End-to-end AF_UNIX regression for #6999."""
    import contextvars
    import gc
    import socket
    import weakref

    from inspect_ai._control.server import ControlServer, reset_keep_alive

    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("AF_UNIX not available on this platform")

    run_var: contextvars.ContextVar[object] = contextvars.ContextVar("run_var")

    class _Payload:
        pass

    async def scenario() -> None:
        payload: _Payload | None = _Payload()
        ref = weakref.ref(payload)

        async def first_run(value: object) -> httpx.AsyncClient:
            run_var.set(value)
            server = ControlServer(run_id="one")
            await server.start()
            assert server.socket_path is not None
            client = httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(server.socket_path)),
                base_url="http://localhost",
            )
            r = await asyncio.wait_for(client.get("/tasks"), 3.0)
            assert r.status_code == 200

            stop_task = asyncio.ensure_future(server.stop())
            await asyncio.sleep(0)
            stop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_task
            return client

        client = await asyncio.create_task(first_run(payload))
        try:
            with pytest.raises((httpx.TransportError, OSError)):
                await asyncio.wait_for(client.get("/tasks"), 3.0)
        finally:
            await client.aclose()

        payload = None
        for _ in range(5):
            await asyncio.sleep(0)
        gc.collect()
        assert ref() is None

        reset_keep_alive()
        second = ControlServer(run_id="two")
        await second.start()
        try:
            assert second.socket_path is not None
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(second.socket_path)),
                base_url="http://localhost",
            ) as fresh:
                r = await asyncio.wait_for(fresh.get("/tasks"), 3.0)
                assert r.status_code == 200
        finally:
            await second.stop()

    asyncio.run(scenario())
