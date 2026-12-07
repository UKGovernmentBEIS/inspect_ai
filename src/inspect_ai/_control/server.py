"""HTTP control server embedded in each running eval process.

Lifecycle matches one ``eval()`` call: the async context manager
:func:`control_server` runs uvicorn as a task on the eval's anyio
loop, lives for the duration of the eval body, and tears down on
exit. Used by both standalone ``inspect eval`` and ``inspect
eval-set`` (the latter via its single ``eval()`` call under
``retry_immediate=True``, which is the default).

Default-on with graceful degradation: bind failures (read-only
filesystem, restricted sandbox, etc.) log a warning and continue
without the surface — eval correctness never depends on the control
channel coming up. See ``design/ctl/control-channel.md`` "Implementation
notes" for the lifecycle / flag policy.

Current scope is the phase 1-2 read surface — ``GET /tasks`` (per-task
summaries), ``GET /evals/{id}/samples`` (capped sample listing with a
status histogram and an ``active_since`` recency delta), ``GET
/evals/{id}/sample`` (summary + error detail), ``GET
/evals/{id}/sample/events`` (cursored transcript pull),
``GET /evals/{id}/sample/messages`` (conversation snapshot),
``GET /evals/{id}/sample/store`` (store snapshot), and
``GET /models/throughput`` (per-model run throughput) —
plus ``POST /release`` / ``POST /keep`` for keep-alive control
and the first phase-3 directives: the config/log-flush mutations,
``POST /tasks/{id}/cancel`` / ``POST /evals/{id}/sample/cancel``,
``POST /evals/{id}/sample/cancel-tool-call``,
the operator targets (``GET /evals/{id}/sample/agents`` and
``POST /evals/{id}/sample/agent/{action}``),
``POST /evals/{id}/sample/requeue``,
the interim-scoring pass (``POST``/``GET /tasks/{id}/score`` and the
sample-scoped ``POST``/``GET /evals/{id}/sample/score``), and
the pause/resume latches (``POST /tasks/{id}/pause`` / ``…/resume``,
process-scoped ``POST /pause`` / ``POST /resume``, and model-scoped
``POST /models/pause`` / ``…/resume``).
The remaining directives (drain / add-task) and SSE push land
with the rest of phases 3-4.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from contextlib import asynccontextmanager
from logging import getLogger
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Literal,
    NamedTuple,
    cast,
    get_args,
)

import anyio

from inspect_ai._control import CONTROL_API_VERSION
from inspect_ai._control.buffer import flush_task_samples
from inspect_ai._control.cancel import (
    TaskCancelAction,
    cancel_sample,
    cancel_task,
    cancel_tool_call,
    drain_task,
)
from inspect_ai._control.discovery import default_socket_path, discovery_dir
from inspect_ai._control.events import DEFAULT_PAGE_LIMIT, sample_events
from inspect_ai._control.limits import (
    UnknownConcurrencyKeyError,
    process_limits,
    task_limits,
)
from inspect_ai._control.messages import sample_messages
from inspect_ai._control.pause import (
    pause_model,
    pause_process,
    pause_task,
    paused_models,
    process_paused,
    process_paused_now,
    resume_model,
    resume_process,
    resume_task,
)
from inspect_ai._control.state import (
    current_eval_summaries,
    current_sample_listing,
    effective_sample_limit,
    parse_status_filter,
    sample_error_detail,
)
from inspect_ai._control.store import sample_store
from inspect_ai._util.discovery import (
    prepare_discovery_dir,
    write_discovery_file,
)
from inspect_ai._util.error import PrerequisiteError
from inspect_ai._util.sockets import (
    lock_socket_file,
    peer_uid,
    prepare_socket_path,
)

if TYPE_CHECKING:
    from fastapi.responses import JSONResponse

logger = getLogger(__name__)


class _ParsedOverrideKnobs(NamedTuple):
    """Parsed override knob values, or the 400 that rejects them."""

    values: dict[str, "int | Literal['clear'] | None"]
    error: "JSONResponse | None"


class _ParsedMaxTasks(NamedTuple):
    """The parsed ``max_tasks`` knob value, or the 400 that rejects it."""

    value: "int | Literal['clear'] | None"
    error: "JSONResponse | None"


# ---------------------------------------------------------------------------
# Parameter resolution
# ---------------------------------------------------------------------------


class CtlServerConfig(NamedTuple):
    """Resolved ``ctl_server`` configuration (see :func:`resolve_ctl_server`)."""

    enabled: bool
    """Whether the control server binds at all."""

    keep_alive: bool
    """Whether the process parks after the eval finishes."""


CTL_SERVER_ENV_VAR = "INSPECT_EVAL_CTL_SERVER"
"""Environment variable mirroring the ``ctl_server`` parameter / flag."""


def resolve_ctl_server(value: bool | str | None) -> CtlServerConfig:
    """Resolve a ``ctl_server`` parameter value to a :class:`CtlServerConfig`.

    The ``ctl_server`` parameter on ``eval()`` / ``eval_set()`` (and the
    ``--ctl-server`` CLI flag) mirrors the ``--acp-server`` shape — one
    flag whose value selects the behaviour:

    - ``None`` — not specified: the ``INSPECT_EVAL_CTL_SERVER`` environment
      variable if set (same spellings as below), else control server on.
    - ``True`` — control server on (the default).
    - ``False`` — control server off.
    - ``"keep"`` — control server on, and the process parks after the eval
      finishes (until ``inspect ctl process release`` / ``POST /release``).

    The CLI spellings (``"true"`` / ``"yes"`` / ``"1"``, ``"false"`` /
    ``"no"`` / ``"0"``, case-insensitive) are accepted too, so programmatic
    callers can forward a flag or ``INSPECT_EVAL_CTL_SERVER`` env value
    verbatim. This function is the single source of truth for the value
    grammar — the ``--ctl-server`` click callback delegates here, so the CLI
    and the Python API cannot drift apart. The env-var fallback lives here
    too (rather than only as the click option's ``envvar``) so that an
    in-process ``eval()`` honours ``INSPECT_EVAL_CTL_SERVER=false`` exactly
    as ``inspect eval`` does — the documented way to disable the control
    server across a CI job. An explicit argument always wins over the env.

    Raises:
        PrerequisiteError: For any other value — an unknown string is more
            likely a typo of ``keep`` than an intentional choice, and
            silently treating it as ``True`` would drop the requested park.
    """
    source = ""
    if value is None:
        # an empty env value counts as unset, matching click's envvar handling
        value = os.environ.get(CTL_SERVER_ENV_VAR) or None
        source = f" (from {CTL_SERVER_ENV_VAR})"
    if value is None or value is True:
        return CtlServerConfig(enabled=True, keep_alive=False)
    if value is False:
        return CtlServerConfig(enabled=False, keep_alive=False)
    if isinstance(value, str):
        lower = value.lower()
        if lower in ("true", "yes", "1"):
            return CtlServerConfig(enabled=True, keep_alive=False)
        if lower in ("false", "no", "0"):
            return CtlServerConfig(enabled=False, keep_alive=False)
        # `keep-alive` is still accepted as a legacy alias for `keep`.
        if lower in ("keep", "keep-alive"):
            return CtlServerConfig(enabled=True, keep_alive=True)
    raise PrerequisiteError(
        f"Unexpected ctl_server value '{value}'{source} "
        "(expected true, false, or keep)."
    )


# ---------------------------------------------------------------------------
# Keep-alive intent
# ---------------------------------------------------------------------------

# Whether this process intends to park after the eval finishes. A single
# last-write-wins flag: set at launch (``--ctl-server=keep``) and toggled at
# runtime by ``POST /keep`` (``inspect ctl process keep`` -> on) and ``POST /release``
# (``inspect ctl process release`` -> off). Last-write-wins rather than "release is
# sticky" so that, while the eval is still running, keep -> release -> keep
# leaves the process in the keep state — each call simply overwrites the
# intent. Module-level (not per-ControlServer) because the eval-set park binds
# a FRESH server after the run's server has torn down — a per-server flag
# couldn't carry the intent across that boundary — and it's the single source
# of truth the ``/tasks`` endpoint reports as each task's keep-alive status.
# Reset at the outermost run boundary (``eval_async`` for standalone evals,
# ``eval_set`` for eval-sets).
_keep_alive = False


def request_keep_alive() -> None:
    """Latch keep-alive on — the process parks after the eval finishes."""
    global _keep_alive
    _keep_alive = True


def request_release() -> None:
    """Latch keep-alive off — the process exits when the eval finishes.

    The inverse of :func:`request_keep_alive`. Issued while the eval is still
    running it means "exit when done"; issued against a parked process it
    releases the park. A later :func:`request_keep_alive` overrides it
    (last-write-wins).
    """
    global _keep_alive
    _keep_alive = False


def keep_alive_intent() -> bool:
    """Whether this process will park after the eval finishes.

    The live value the ``/tasks`` endpoint reports per task and that the parks
    gate on — the latest of the launch flag, ``POST /keep``, and ``POST
    /release`` (last-write-wins).
    """
    return _keep_alive


def reset_keep_alive() -> None:
    """Clear the keep-alive intent (called at the outermost run boundary)."""
    global _keep_alive
    _keep_alive = False


# ---------------------------------------------------------------------------
# Peer credential check
# ---------------------------------------------------------------------------


class _ShutdownFlag:
    """Per-server closed latch shared with protocol instances.

    Deliberately holds no reference to ``ControlServer`` or uvicorn so
    in-flight ``call_soon`` acceptance callbacks cannot pin the run's
    context after teardown.
    """

    __slots__ = ("closed",)

    def __init__(self) -> None:
        self.closed = False


def _control_http_protocol(shutdown_flag: _ShutdownFlag) -> "type[asyncio.Protocol]":
    """Uvicorn HTTP protocol enforcing peer-UID checks and a closed latch.

    Two guards run at the connection layer before any HTTP is parsed:

    1. **Closed latch.** Once teardown forces the server closed, any
       connection that was already accepted on the same event-loop tick
       (whose ``connection_made`` fires on the next ``call_soon``) is
       aborted immediately instead of entering uvicorn's connection set or
       delivering requests to the shared FastAPI app.
    2. **SO_PEERCRED / LOCAL_PEERCRED UID check** on AF_UNIX
       (``design/control-channel.md``): a connection whose peer UID differs
       from this process's effective UID is dropped before a byte of HTTP is
       parsed. Fails open when the peer credential cannot be determined (eg.
       platforms without ``os.geteuid`` / Windows or a failed
       ``getsockopt``).
    """
    own_uid: int | None = os.geteuid() if hasattr(os, "geteuid") else None

    # Lazy like the other uvicorn imports — only start() pays the cost.
    from uvicorn.protocols.http.auto import AutoHTTPProtocol

    class ControlHTTPProtocol(AutoHTTPProtocol):  # type: ignore[misc,valid-type]
        """AutoHTTPProtocol that drops closed-server and foreign-UID peers.

        A connection rejected in ``connection_made`` never reaches the base
        protocol (so it never enters uvicorn's connection set) and the
        remaining callbacks no-op, since the event loop may still deliver
        buffered data / EOF / close events between the abort and the actual
        close. A connection accepted before shutdown whose ``data_received``
        fires after ``shutdown_flag.closed`` flips is aborted in place while
        still letting ``connection_lost`` clean up uvicorn's state.
        """

        _rejected = False

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            if shutdown_flag.closed:
                self._rejected = True
                cast(asyncio.WriteTransport, transport).abort()
                return
            if own_uid is not None:
                sock = transport.get_extra_info("socket")
                uid = peer_uid(sock) if sock is not None else None
                if uid is not None and uid != own_uid:
                    self._rejected = True
                    logger.warning(
                        "Control connection rejected: peer uid %d does not "
                        "match server uid %d",
                        uid,
                        own_uid,
                    )
                    cast(asyncio.WriteTransport, transport).abort()
                    return
            super().connection_made(transport)

        def data_received(self, data: bytes) -> None:
            if self._rejected:
                return
            if shutdown_flag.closed:
                transport = getattr(self, "transport", None)
                if transport is not None:
                    cast(asyncio.WriteTransport, transport).abort()
                return
            super().data_received(data)

        def eof_received(self) -> bool | None:
            if self._rejected or shutdown_flag.closed:
                return False
            result: bool | None = super().eof_received()
            return result

        def connection_lost(self, exc: Exception | None) -> None:
            if not self._rejected:
                super().connection_lost(exc)

    return ControlHTTPProtocol


# ---------------------------------------------------------------------------
# Control server
# ---------------------------------------------------------------------------

# Ceiling on concurrent control-channel connections (uvicorn
# ``limit_concurrency``): at the cap, requests get a 503 instead of queueing
# (the incoming connection counts itself against the limit, so effective
# capacity is one below this constant).
# The server shares the eval's event loop, so unbounded queueing lets a
# runaway poller pile identical work onto the loop with nothing ever erroring
# while the eval starves (design/ctl/endpoint-cost-audit.md, "Structural
# guards"). The CLI treats the 503 as "busy, retry shortly" (see
# ``inspect_ai._cli.ctl._http``). Sized well above legitimate fan-in — the
# CLI caps a fan-out at 32 in-flight reads — so this is a backstop, not a
# rate limiter.
_MAX_CONCURRENT_CONNECTIONS = 100

# uvicorn logs one WARNING per over-limit rejection ("Exceeded concurrency
# limit.", via the ``uvicorn.error`` logger), and with ``log_config=None``
# those records propagate into the eval's own log capture — so the runaway
# poller the cap defends against would flood the eval log/console at its
# request rate. One warning per window is enough to surface the incident.
# Grace period for uvicorn to drain in-flight requests before stop() forces
# synchronous teardown of listeners, connections, and tasks.
_STOP_DRAIN_TIMEOUT = 5.0

_CONCURRENCY_WARNING_WINDOW = 60.0


class _ConcurrencyLimitWarningFilter(logging.Filter):
    """Rate-limits uvicorn's per-rejection concurrency-limit warning.

    Passes everything else through untouched; if uvicorn ever rewords the
    message the filter fails open (the warnings flow unfiltered).
    """

    def __init__(self) -> None:
        super().__init__()
        self._last_emitted: float | None = None

    def filter(self, record: logging.LogRecord) -> bool:
        if record.getMessage() != "Exceeded concurrency limit.":
            return True
        now = time.monotonic()
        if (
            self._last_emitted is None
            or now - self._last_emitted >= _CONCURRENCY_WARNING_WINDOW
        ):
            self._last_emitted = now
            return True
        return False


def _install_concurrency_warning_filter() -> None:
    """Attach the rate-limit filter to uvicorn's logger (idempotent).

    Installed once per process rather than per server: the logger is global,
    and leaving the filter in place after ``stop()`` is harmless (it only
    ever suppresses repeats of this one message).
    """
    uvicorn_logger = logging.getLogger("uvicorn.error")
    if not any(
        isinstance(f, _ConcurrencyLimitWarningFilter) for f in uvicorn_logger.filters
    ):
        uvicorn_logger.addFilter(_ConcurrencyLimitWarningFilter())


def _prompt_exit_server_class() -> "type[Any]":
    """Uvicorn ``Server`` subclass whose shutdown is prompt, not polled.

    Stock uvicorn re-reads ``should_exit`` once per 100ms tick of its main
    loop, then sleeps another unconditional 100ms in ``shutdown()`` to let
    open connections settle — so tearing down the control server at the end
    of an ``eval()`` costs 100-200ms of pure waiting, most of a small eval's
    wall time. This subclass:

    - wakes the main loop on an event the moment ``should_exit`` is set (any
      setter — our ``stop()`` or uvicorn's own signal handler), still
      ticking once a second for the ``Date`` header refresh;
    - skips the settle sleep when no connection is open (the common case at
      eval end), keeping uvicorn's drain for the case where one is.

    ``shutdown()`` mirrors ``uvicorn.Server.shutdown`` step for step;
    ``tests/_control/test_server.py`` pins the mirrored uvicorn code (comments
    aside) so an upgrade that changes it fails a test and prompts a re-check
    here.

    Defined in a function because uvicorn is imported lazily — only
    ``start()`` pays for it.
    """
    import uvicorn

    class PromptExitServer(uvicorn.Server):
        def __init__(
            self,
            config: uvicorn.Config,
            *,
            shutdown_flag: _ShutdownFlag | None = None,
        ) -> None:
            self._should_exit = False
            self._waiter: asyncio.Future[None] | None = None
            # start() constructs the server on the eval's running loop
            self._loop = asyncio.get_running_loop()
            self._shutdown_flag = shutdown_flag or _ShutdownFlag()
            super().__init__(config)

        def _wake(self) -> None:
            if self._waiter is not None and not self._waiter.done():
                self._waiter.set_result(None)

        @property
        def should_exit(self) -> bool:
            return self._should_exit

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self._should_exit = value
            if value:
                # Through the loop's self-pipe rather than resolving directly:
                # uvicorn's signal handler assigns this from a signal context
                # while the loop may be blocked in select(), and a plain
                # call_soon wouldn't wake it until the next tick.
                try:
                    self._loop.call_soon_threadsafe(self._wake)
                except RuntimeError:  # loop closed — nothing left to wake
                    self._wake()

        async def serve(self, sockets: list[socket.socket] | None = None) -> None:
            try:
                await super().serve(sockets=sockets)
            except BaseException:
                self.force_shutdown(sockets)
                raise

        async def main_loop(self) -> None:
            # on_tick(0) refreshes the default headers (as uvicorn does once
            # a second) and reports should_exit
            while not await self.on_tick(0):
                if self._should_exit:
                    break
                # Await a plain Future with call_later rather than
                # asyncio.wait_for: on Python 3.11 wait_for can swallow a
                # cancellation when its inner future resolves on the same
                # tick, letting serve() fall through into uvicorn's unbounded
                # graceful shutdown after stop() has already been cancelled.
                waiter: asyncio.Future[None] = self._loop.create_future()
                self._waiter = waiter

                def _resolve_waiter(f: asyncio.Future[None] = waiter) -> None:
                    if not f.done():
                        f.set_result(None)

                timer = self._loop.call_later(1.0, _resolve_waiter)
                try:
                    if not self._should_exit:
                        await waiter
                finally:
                    timer.cancel()
                    if self._waiter is waiter:
                        self._waiter = None

        def force_shutdown(self, sockets: list[socket.socket] | None = None) -> None:
            """Synchronously tear down listeners, connections, and tasks.

            Runs when ``stop()`` is cancelled or its drain grace period
            expires and uvicorn's async ``shutdown()`` cannot complete.
            Synchronous so a subsequent cancellation cannot interrupt it
            mid-cleanup, and idempotent so both ``serve()``'s exception path
            and ``ControlServer.stop()``'s ``finally`` can call it safely.
            """
            self.should_exit = True
            self.force_exit = True
            self._shutdown_flag.closed = True

            # 1. Close any asyncio.Server instances uvicorn recorded.
            for server in list(getattr(self, "servers", ())):
                try:
                    server.close()
                except Exception:
                    pass
            if hasattr(self, "servers"):
                self.servers.clear()

            # 2. Unregister listening fds from the loop's selector BEFORE
            #    closing them. If cancellation landed inside
            #    loop.create_server() before uvicorn appended to self.servers,
            #    step 1 saw an empty list; removing the reader by fd prevents
            #    a dead selector entry from shadowing the next server that
            #    reuses that fd number.
            for sock in sockets or ():
                try:
                    fd = sock.fileno()
                except OSError:
                    fd = -1
                if fd != -1 and hasattr(self._loop, "remove_reader"):
                    try:
                        self._loop.remove_reader(fd)
                    except (NotImplementedError, ValueError, RuntimeError):
                        pass
                try:
                    sock.close()
                except OSError:
                    pass

            # 3. Cancel every in-flight or queued ASGI request task.
            for task in list(self.server_state.tasks):
                task.cancel(msg="Control server force shutdown")
            self.server_state.tasks.clear()

            # 4. Abort every open connection transport directly.
            #    connection.shutdown() only clears keep_alive when a request
            #    is pending/queued, so cancelling its task without aborting
            #    the transport would leave the client hanging with neither a
            #    response nor EOF and keep the transport on the loop.
            for connection in list(self.server_state.connections):
                keep_alive_task = getattr(connection, "timeout_keep_alive_task", None)
                if keep_alive_task is not None:
                    keep_alive_task.cancel()
                transport = getattr(connection, "transport", None)
                if transport is not None:
                    try:
                        transport.abort()
                    except Exception:
                        pass
                else:
                    try:
                        connection.shutdown()
                    except Exception:
                        pass
            self.server_state.connections.clear()

        async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
            if self.force_exit:
                self.force_shutdown(sockets)
                return
            # Mirrors uvicorn.Server.shutdown, except the 100ms settle sleep
            # only runs when there is a connection to settle.
            for server in self.servers:
                server.close()
            for sock in sockets or []:
                sock.close()
            # Best effort: a connection accepted in the same iteration as the
            # close registers itself via call_soon, so yielding narrows (but
            # doesn't close) the window in which the check below misses it.
            # One that slips through is still drained by
            # _wait_tasks_to_complete, it just skips the settle sleep.
            await asyncio.sleep(0)
            if self.server_state.connections:
                for connection in list(self.server_state.connections):
                    connection.shutdown()
                await asyncio.sleep(0.1)
            try:
                await asyncio.wait_for(
                    self._wait_tasks_to_complete(),
                    timeout=self.config.timeout_graceful_shutdown,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Control server: cancelling %d running task(s), graceful "
                    "shutdown timeout exceeded",
                    len(self.server_state.tasks),
                )
                for t in self.server_state.tasks:
                    t.cancel(msg="Task cancelled, timeout graceful shutdown exceeded")
            if not self.force_exit:
                await self.lifespan.shutdown()
            self._shutdown_flag.closed = True

    return PromptExitServer


# The process-wide FastAPI app (see ControlServer._build_app).
_app: Any = None


class ControlServer:
    """FastAPI control server for the live eval.

    One instance per ``eval()`` call. Runs uvicorn as an asyncio task
    on the caller's anyio loop; tears down when the enclosing
    ``async with`` exits.
    """

    def __init__(self, *, run_id: str) -> None:
        self._run_id = run_id
        self._started_at = time.time()
        self._socket_path: Path | None = None
        self._discovery_path: Path | None = None
        self._sock: Any = None
        self._uvicorn_server: Any = None
        self._serve_task: asyncio.Task[None] | None = None
        self._shutdown_flag: _ShutdownFlag | None = None
        # Wakes the keep-alive park when ``POST /release`` clears the intent.
        # A condition (not a one-shot event) so the park can re-check the
        # intent and keep waiting after a keep that follows a release — both
        # the route and the park run on this eval's loop.
        self._park_cond = anyio.Condition()

    @property
    def socket_path(self) -> Path | None:
        return self._socket_path

    @property
    def started_at(self) -> float:
        """Unix timestamp of this server's construction (the run's start)."""
        return self._started_at

    async def wait_for_release(self) -> None:
        """Park until keep-alive intent is released.

        Blocks while :func:`keep_alive_intent` holds, re-checking it whenever
        ``POST /release`` wakes it (via :meth:`notify_park_change`). Returns
        immediately when the intent is already off. The loop tolerates a keep
        that re-set the intent on between the release's wake-up and this
        re-check (last-write-wins): it simply waits again.
        """
        async with self._park_cond:
            while keep_alive_intent():
                await self._park_cond.wait()

    async def notify_park_change(self) -> None:
        """Wake :meth:`wait_for_release` so it re-checks the keep-alive intent.

        Only ``POST /release`` needs this — the park exits on a transition to
        OFF, so a keep (which sets the intent ON) has nothing to wake.
        """
        async with self._park_cond:
            self._park_cond.notify_all()

    def _build_app(self) -> Any:
        """Return the process-wide FastAPI app, bound to this server.

        The app is built once per process (see :func:`_create_app`) and
        reused by every ``ControlServer``: its route table is static, and
        building it costs ~40ms — a fixed tax on every ``eval()`` when done
        per server. The only per-server state a route needs (this instance,
        for its ``started_at`` and park condition) rides ``app.state.server``,
        rebound here. Every shipped path has at most one server live per
        process (the eval-set park binds its server only after the run's has
        torn down); a second concurrent ``start()`` would already rebind the
        per-pid socket path and discovery file out from under the first, so
        the shared app adds no new hazard there.
        """
        global _app
        if _app is None:
            _app = self._create_app()
        _app.state.server = self
        return _app

    @staticmethod
    def _create_app() -> Any:
        """Build the FastAPI app (once per process — see :meth:`_build_app`).

        Imported lazily so module import doesn't pay the FastAPI cost
        when control is disabled. Routes must not close over a
        ``ControlServer`` instance; they take the live one via the
        :func:`current_control_server` dependency. Anything evaluated at
        definition time (route parameter defaults such as
        ``DEFAULT_PAGE_LIMIT``, the dependency objects) is fixed for the
        process — module functions the handlers call are looked up per
        request, so monkeypatching those still works.
        """
        from fastapi import Depends, FastAPI, Query, Request
        from fastapi.responses import JSONResponse

        from inspect_ai._control.body import request_body
        from inspect_ai._control.current_server import current_control_server
        from inspect_ai._control.disconnect import (
            ClientDisconnectedError,
            reject_disconnected_client,
        )
        from inspect_ai._control.strict import (
            UnknownQueryParamsError,
            reject_unknown_query_params,
        )

        # Attached app-wide so every mutation route — including any added
        # later — fails closed and atomically on unknown query params instead
        # of partially applying, with no per-route annotation to remember.
        # The dependency short-circuits on safe methods (see the strict
        # module docstring for the rationale, including why GETs stay
        # tolerant).
        app = FastAPI(dependencies=[Depends(reject_unknown_query_params)])

        # Attached per-route (`dependencies=skip_disconnected`) to the reads
        # that do nontrivial work — the disconnect module's docstring has the
        # rationale, including why the mutations and the trivially cheap
        # handlers deliberately don't carry it.
        skip_disconnected = [Depends(reject_disconnected_client)]

        @app.exception_handler(UnknownQueryParamsError)
        async def on_unknown_params(
            request: Request, exc: UnknownQueryParamsError
        ) -> JSONResponse:
            return JSONResponse(status_code=400, content={"error": str(exc)})

        @app.exception_handler(ClientDisconnectedError)
        async def on_client_disconnected(
            request: Request, exc: ClientDisconnectedError
        ) -> JSONResponse:
            # 499 (nginx's "client closed request") — a placeholder nobody
            # observes: the client is gone and uvicorn drops writes to
            # disconnected transports.
            return JSONResponse(
                status_code=499, content={"error": "client disconnected"}
            )

        @app.exception_handler(Exception)
        async def on_error(request: Request, exc: Exception) -> JSONResponse:
            # Endpoint handlers let errors propagate; convert them here, at
            # the API boundary, into a structured response the client (CLI,
            # agent) can surface instead of a bare 500. The server log keeps
            # the full traceback.
            logger.warning(
                "Control endpoint %s failed", request.url.path, exc_info=True
            )
            return JSONResponse(
                status_code=500, content={"error": f"{type(exc).__name__}: {exc}"}
            )

        # 404 convention: a handler 404 ("entity not found") MUST carry an
        # {"error": ...} JSON body. The CLI reads the body shape to tell
        # handler 404s apart from the router's stock {"detail": "Not Found"}
        # (no such route — the server predates the endpoint) and reports
        # version skew definitively (see `_handler_404` in
        # `inspect_ai._cli.ctl`); a handler 404 without the key would
        # misreport as skew. Pinned by a test in tests/_control/test_server.py.

        def _limits_below_one(*knobs: tuple[str, int | None]) -> JSONResponse | None:
            """400 for the first requested limit below 1, else None.

            Shared by the routes that take integer knobs (both PATCH limits
            routes and the samples listing) so the validation can't drift
            between them.
            """
            for label, value in knobs:
                if value is not None and value < 1:
                    return JSONResponse(
                        status_code=400,
                        content={"error": f"{label} must be >= 1 (got {value})"},
                    )
            return None

        def _parse_override_knobs(
            maximum: int | None,
            *knobs: tuple[str, str | None],
            minimum: int = 0,
        ) -> _ParsedOverrideKnobs:
            """Parse override knobs' raw values (retry/sample limits, max_samples).

            Unlike the limits knobs these are declared ``str`` on the route:
            every integer >= ``minimum`` is a real value, so clearing an
            override is spelled with the keyword ``clear`` rather than a
            sentinel integer. The default floor is 0 (0 = fail after the
            first attempt / a zero budget for the retry/limit knobs);
            ``max_samples`` passes ``minimum=1`` (its apply layer raises on
            0), so both its rejections carry the same bound. Values above
            ``maximum`` (the store's own bound —
            :data:`MAX_GENERATE_CONFIG_OVERRIDE` /
            :data:`MAX_SAMPLE_LIMIT_OVERRIDE`; ``None`` for a knob with no
            upper bound, like ``max_samples``) are rejected here too: the
            store enforces the same bound, but a 400 at the wire beats a 500.
            Returns the parsed values plus a 400 for the first invalid one
            (a ``None`` passes through as "not requested").
            """
            parsed: dict[str, int | Literal["clear"] | None] = {}
            for label, raw in knobs:
                if raw is None:
                    parsed[label] = None
                elif raw == "clear":
                    parsed[label] = "clear"
                else:
                    try:
                        value = int(raw)
                    except ValueError:
                        value = minimum - 1
                    if value < minimum or (maximum is not None and value > maximum):
                        bounds = (
                            f"between {minimum} and {maximum}"
                            if maximum is not None
                            else f">= {minimum}"
                        )
                        return _ParsedOverrideKnobs(
                            values=parsed,
                            error=JSONResponse(
                                status_code=400,
                                content={
                                    "error": f"{label} must be an integer "
                                    f"{bounds} or "
                                    f"'clear' (got {raw!r})"
                                },
                            ),
                        )
                    parsed[label] = value
            return _ParsedOverrideKnobs(values=parsed, error=None)

        def _parse_max_tasks(raw: str | None) -> _ParsedMaxTasks:
            """Parse the ``max_tasks`` knob's raw query value.

            String-typed like the retry knobs to admit the keyword ``clear``,
            but with a floor of 1 rather than 0 (``max_tasks 0`` would be a
            disguised pause — ``POST /pause`` is the real spelling). The
            floor rides the shared ``_limits_below_one`` on the parsed int so
            the error shape matches the int-typed knobs.
            """
            from inspect_ai.model._generate_overrides import (
                MAX_GENERATE_CONFIG_OVERRIDE,
            )

            parsed, error = _parse_override_knobs(
                MAX_GENERATE_CONFIG_OVERRIDE, ("max_tasks", raw)
            )
            if error is not None:
                # restate the bound: the shared parse advertises a floor of 0
                # (right for the retry knobs, wrong here)
                return _ParsedMaxTasks(
                    value=None,
                    error=JSONResponse(
                        status_code=400,
                        content={
                            "error": f"max_tasks must be an integer between "
                            f"1 and {MAX_GENERATE_CONFIG_OVERRIDE} or "
                            f"'clear' (got {raw!r})"
                        },
                    ),
                )
            value = parsed["max_tasks"]
            if isinstance(value, int) and (
                error := _limits_below_one(("max_tasks", value))
            ):
                return _ParsedMaxTasks(value=None, error=error)
            return _ParsedMaxTasks(value=value, error=None)

        def _key_pair_error(
            key: str | None, key_limit: int | None
        ) -> JSONResponse | None:
            """400 when only one of ``key`` / ``key_limit`` was provided.

            Shared by both PATCH limits routes. A bare ``key`` has no value to
            apply and a bare ``key_limit`` no target — either alone is a
            malformed request, not a read.
            """
            if (key is None) != (key_limit is None):
                return JSONResponse(
                    status_code=400,
                    content={"error": "key and key_limit must be provided together"},
                )
            return None

        # Folded per-task summaries (retry attempts of a task collapse into
        # one row keyed by task_id) — the wire behind `inspect ctl task list`
        # and the selector-resolution step of every other command.
        @app.get("/tasks", dependencies=skip_disconnected)
        async def list_tasks(
            server: ControlServer = Depends(current_control_server),
        ) -> list[dict[str, Any]]:
            summaries = await current_eval_summaries(server.started_at)
            # Keep-alive is a process-level property, so every task this
            # process hosts shares it. Stamp each row with the live value
            # (which reflects a runtime `POST /keep` or `/release`, not just
            # the launch flag) so `inspect ctl task list` can report it.
            keep_alive = keep_alive_intent()
            # the process pause latch is likewise process-level (each row also
            # carries a per-task `paused` source list — see _build_summary),
            # as is the set of latched models — stamped even when none of a
            # latched model's tasks has registered yet
            paused = process_paused()
            paused_now = process_paused_now()
            models_paused = paused_models()
            for summary in summaries:
                summary["keep_alive"] = keep_alive
                summary["process_paused"] = paused
                summary["process_paused_now"] = paused_now
                summary["paused_models"] = models_paused
                # Advertise the control-API version so HTTP consumers can
                # gate version-dependent requests (the CLI reads it from the
                # discovery file, which also covers the pre-registration
                # window when this listing is still empty).
                summary["api_version"] = CONTROL_API_VERSION
            return summaries

        @app.get("/evals/{eval_id}/samples", dependencies=skip_disconnected)
        async def list_eval_samples(
            eval_id: str,
            active_since: float | None = None,
            status: str | None = None,
            limit: int | None = None,
            all: bool = False,
            filter: Literal["errors"] | None = None,
            content: bool = False,
        ) -> Any:
            # `active_since` (unix ts) is the recency delta: only samples that
            # started or updated since then. A filter, not a cursor. `status`
            # is a comma-separated status filter; rows are capped at `limit`
            # (default DEFAULT_SAMPLE_LIST_LIMIT) unless `all=true` asks for
            # the full dump. `filter=errors` restricts to errored/retried
            # samples and skips pending-row synthesis (the `sample errors`
            # triage read); typed as a Literal so an unrecognized value is
            # rejected (422) rather than silently answered with the full
            # listing — the CLI trusts the filter was applied and keeps no
            # client-side fallback. `content=true` opts into each row's
            # error message (agent-influenced free text — withheld by
            # default; see current_sample_listing). The response is an
            # `{as_of, counts,
            # samples, truncated}` envelope — `as_of` is stamped BEFORE the
            # listing is built, so a client feeding it back as the next
            # `active_since` can't miss changes that land mid-read; `counts`
            # is the eval's status histogram over the (possibly
            # `filter`-restricted) listing, complete even when rows are
            # status-filtered or capped, and `truncated` reports a hit cap
            # structurally.
            if all and limit is not None:
                return JSONResponse(
                    status_code=400,
                    content={"error": "limit and all are mutually exclusive"},
                )
            if error := _limits_below_one(("limit", limit)):
                return error
            statuses, status_error = parse_status_filter(status)
            if status_error is not None:
                return JSONResponse(status_code=400, content={"error": status_error})
            as_of = time.time()
            listing = await current_sample_listing(
                eval_id,
                active_since,
                statuses=statuses,
                limit=effective_sample_limit(limit, all),
                sample_filter=filter,
                content=content,
            )
            return {
                "as_of": as_of,
                "counts": listing.counts,
                "samples": listing.samples,
                "truncated": listing.truncated,
            }

        # `sample_id` is a query parameter (not a path segment) here and on
        # `/sample/events`: sample ids are arbitrary strings and may contain
        # `/`, `?`, `#`, etc., which a path segment can't carry. A query param
        # is URL-encoded end to end.
        # `content=true` opts into the error free text (message / tracebacks
        # — agent-influenced strings, withheld by default; see
        # sample_error_detail).
        @app.get("/evals/{eval_id}/sample", dependencies=skip_disconnected)
        async def get_sample_errors(
            eval_id: str, sample_id: str, epoch: int = 1, content: bool = False
        ) -> Any:
            detail = await sample_error_detail(eval_id, sample_id, epoch, content)
            if detail is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"sample {sample_id} (epoch {epoch}) not found"},
                )
            return detail

        # Per-sample transcript events, cursored pull (phase 2). `type` is a
        # comma-separated event-type filter (`all` or `*` = everything;
        # omitted = high-signal tier); `since` is an opaque cursor, `tail` an
        # int (the last N *matching* events), `content` opts into truncated
        # free-text fields (metadata only by default — the projected content
        # is agent-controlled; see events._project), `full` returns raw
        # events, `since_time`/`until` a wall-clock window, `limit` the page
        # size (max events scanned per page).
        @app.get("/evals/{eval_id}/sample/events", dependencies=skip_disconnected)
        async def get_sample_events(
            eval_id: str,
            sample_id: str,
            epoch: int = 1,
            since: str | None = None,
            tail: int | None = None,
            type: str | None = None,
            content: bool = False,
            full: bool = False,
            since_time: float | None = None,
            until: float | None = None,
            limit: int = DEFAULT_PAGE_LIMIT,
        ) -> Any:
            # a limit below 1 would serve an empty page whose unchanged `next`
            # cursor loops a paging client forever
            if limit < 1:
                return JSONResponse(
                    status_code=400,
                    content={"error": "limit must be at least 1"},
                )
            # strip whitespace around the comma-separated members so natural
            # spellings like `--type "model, tool"` don't silently match
            # nothing
            types = (
                frozenset(t for t in (p.strip() for p in type.split(",")) if t)
                if type is not None
                else None
            )
            page = await sample_events(
                eval_id,
                sample_id,
                epoch,
                since=since,
                tail=tail,
                types=types,
                content=content,
                full=full,
                since_time=since_time,
                until=until,
                limit=limit,
            )
            if page is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"sample {sample_id} (epoch {epoch}) not found"},
                )
            return page

        # Per-sample conversation snapshot (`TaskState.messages`). Like the
        # other per-sample routes, `sample_id` is a query param (ids may carry
        # URL-reserved characters). Deliberately not cursored — the message
        # list is rewritable (compaction / solver edits), so each call returns
        # the current conversation (or a `tail`), enveloped with `as_of` /
        # `status` / `count`. `content` opts into truncated message text
        # (metadata only by default — the text is agent-controlled; see
        # messages._project); `full` returns raw ChatMessage JSON.
        @app.get("/evals/{eval_id}/sample/messages", dependencies=skip_disconnected)
        async def get_sample_messages(
            eval_id: str,
            sample_id: str,
            epoch: int = 1,
            tail: int | None = None,
            content: bool = False,
            full: bool = False,
        ) -> Any:
            page = await sample_messages(
                eval_id, sample_id, epoch, tail=tail, content=content, full=full
            )
            if page is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"sample {sample_id} (epoch {epoch}) not found"},
                )
            return page

        # Per-sample store snapshot (the sample's `Store` — solver/agent
        # shared state). Like the other per-sample routes, `sample_id` is a
        # query param (ids may carry URL-reserved characters). Deliberately
        # not cursored — the store is rewritable, so each call returns the
        # current snapshot, enveloped with `as_of` / `status` / `count`.
        # `key` (repeatable) selects keys server-side — exact names plus
        # trailing-`*` prefixes; `content` opts into truncated value previews
        # (metadata only by default — values are agent-controlled; see
        # store._project); `full` returns raw jsonable values.
        @app.get("/evals/{eval_id}/sample/store")
        async def get_sample_store(
            eval_id: str,
            sample_id: str,
            epoch: int = 1,
            key: list[str] | None = Query(default=None),
            content: bool = False,
            full: bool = False,
        ) -> Any:
            page = await sample_store(
                eval_id, sample_id, epoch, keys=key, content=content, full=full
            )
            if page is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"sample {sample_id} (epoch {epoch}) not found"},
                )
            return page

        # Flush the task's buffered completed samples to the (possibly remote,
        # eg. S3) log now, so they're readable without waiting for the flush
        # buffer to fill. Keyed by task_id (resolved to the latest attempt),
        # matching the CLI's `ctl task log-flush`. Idempotent — a flush with
        # nothing pending writes nothing and reports `flushed: 0`.
        @app.post("/tasks/{task_id}/log-flush")
        async def log_flush(task_id: str) -> Any:
            result = await flush_task_samples(task_id)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found or not flushable"},
                )
            return result

        # Cancel a running task (phase 3). Task-keyed like `config` and
        # `log-flush` — the handle never dangles across a retry. `action`
        # selects how the task's samples resolve: "cancel" (the default)
        # fires the latest attempt's TaskCancel with "abort" (the in-process
        # display's user-cancel path — in-flight samples are interrupted,
        # completed work is preserved, and the log finishes with an error
        # status); "score"/"error" resolve gracefully — in-flight samples are
        # interrupted with the matching action, queued samples are abandoned,
        # and the task completes with its ordinary terminal status.
        # Idempotent (a repeat — or a cancel of a finished task — reports
        # `changed: false`); `dry_run=true` reports without acting.
        @app.post("/tasks/{task_id}/cancel")
        async def task_cancel(
            task_id: str, action: str = "cancel", dry_run: bool = False
        ) -> Any:
            if action not in get_args(TaskCancelAction):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": (
                            "action must be 'cancel', 'score' or "
                            f"'error' (got '{action}')"
                        )
                    },
                )
            result = cancel_task(
                task_id,
                action=cast(TaskCancelAction, action),
                dry_run=dry_run,
            )
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            if result["ok"] is False:
                return JSONResponse(status_code=409, content={"error": result["error"]})
            return result

        # Drain a running task (phase 3 — see design/ctl/task-drain.md):
        # stop dispatching new samples, let in-flight samples finish
        # naturally (scored on their own terms, no interrupts), then
        # complete the task with an ordinary terminal log. Task-keyed like
        # `cancel`; rides the cancel stamp without the interrupt sweep. Its
        # own route (not a cancel action): drain inverts the cancel
        # contract — the task ends on the samples' clock, unbounded, not
        # the operator's — and the separate route gives the crisp version
        # story (an older server 404s and the CLI reports "older inspect").
        # Idempotent (`changed: false` on a repeat, on any pending
        # resolution — drain is the weakest escalation rung — or on a
        # finished task); a task between attempts abandons its pending
        # retry, like a plain cancel; `dry_run=true` reports without acting.
        @app.post("/tasks/{task_id}/drain")
        async def task_drain(task_id: str, dry_run: bool = False) -> Any:
            result = drain_task(task_id, dry_run=dry_run)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            if result["ok"] is False:
                return JSONResponse(status_code=409, content={"error": result["error"]})
            return result

        # Pause / resume a running task (phase 3 — see design/ctl/pause-resume.md).
        # Task-keyed like `config` / `log-flush` / `cancel` (a pause handle
        # must not dangle across a retry). Quiesce semantics: pause stops new
        # samples (and a queued in-run retry attempt) from starting while
        # in-flight samples finish naturally; `now=true` (the hard pause)
        # additionally holds in-flight samples at their next model call;
        # resume re-opens the gate (both strengths). Idempotent (`changed:
        # false` on a repeat or a finished task), last-write-wins across
        # strengths, `dry_run=true` reports without acting.
        @app.post("/tasks/{task_id}/pause")
        async def task_pause(
            task_id: str, now: bool = False, dry_run: bool = False
        ) -> Any:
            result = await pause_task(task_id, now=now, dry_run=dry_run)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            return result

        @app.post("/tasks/{task_id}/resume")
        async def task_resume(task_id: str, dry_run: bool = False) -> Any:
            result = await resume_task(task_id, dry_run=dry_run)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            return result

        # Interim scoring pass (design/ctl/interim-scoring.md): run the task's
        # scorers over its completed and in-flight samples (each in-flight
        # sample is briefly held at its next model call while scored) and
        # compute interim metrics. Task-keyed like `config` / `cancel` /
        # `pause`. Start + poll: the POST starts a pass and returns
        # immediately (one pass per task at a time — a start while one runs
        # is the idempotent no-op with the running pass's id); the GET
        # reports the current (or most recent) pass, with per-sample rows and
        # interim metrics once complete. `dry_run=true` reports the targeted
        # counts by disposition without scoring; `completed_only=true` skips
        # the in-flight rows entirely (no holds) — the hold-free spelling for
        # recurring polling. A task with no scorers is a 409.
        @app.post("/tasks/{task_id}/score")
        async def task_score(
            task_id: str, dry_run: bool = False, completed_only: bool = False
        ) -> Any:
            from inspect_ai._control.scoring import start_score_pass

            result = await start_score_pass(
                task_id, dry_run=dry_run, completed_only=completed_only
            )
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            if result.get("ok") is False:
                return JSONResponse(status_code=409, content={"error": result["error"]})
            return result

        @app.get("/tasks/{task_id}/score")
        async def task_score_status(task_id: str) -> Any:
            from inspect_ai._control.scoring import get_score_pass

            result = await get_score_pass(task_id)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            if result.get("ok") is False:
                return JSONResponse(status_code=404, content={"error": result["error"]})
            return result

        # Interim scoring for one sample (the per-sample variant of the
        # task-wide pass above — design/ctl/interim-scoring.md): the same
        # start + poll pair, scoped to one `(sample_id, epoch)`. `sample_id`
        # is a query param like the other per-sample routes (ids may contain
        # URL-reserved characters); `epoch` is required on the POST — this is
        # a mutation, and a defaulted epoch would silently score a different
        # attempt. Shares the one-pass-per-task registry: a start while any
        # pass runs for the task is the idempotent no-op with that pass's id
        # and scope. A task with no scorers (or a superseded attempt's eval
        # id) is a 409; a sample with no live or completed record is a 404.
        @app.post("/evals/{eval_id}/sample/score")
        async def sample_score(
            eval_id: str,
            sample_id: str,
            epoch: int | None = None,
            dry_run: bool = False,
        ) -> Any:
            from inspect_ai._control.scoring import start_sample_score_pass

            if epoch is None:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": (
                            "epoch is required — a defaulted epoch would "
                            "silently score the epoch-1 attempt on a "
                            "multi-epoch task"
                        )
                    },
                )
            result = await start_sample_score_pass(
                eval_id, sample_id, epoch, dry_run=dry_run
            )
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={
                        "error": (
                            f"sample {sample_id} (epoch {epoch}) not found "
                            "(it may not have started yet)"
                        )
                    },
                )
            if result.get("ok") is False:
                return JSONResponse(status_code=409, content={"error": result["error"]})
            return result

        # `epoch` is required here too, unlike the other per-sample reads:
        # this GET answers "is/was there a pass for this exact attempt", so
        # a defaulted epoch wouldn't return harmless epoch-1 data — it would
        # 404 a pass that is running normally on another epoch (or serve
        # epoch 1's result as if it answered the caller's question).
        @app.get("/evals/{eval_id}/sample/score")
        async def sample_score_status(eval_id: str, sample_id: str, epoch: int) -> Any:
            from inspect_ai._control.scoring import get_sample_score_pass

            result = await get_sample_score_pass(eval_id, sample_id, epoch)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"eval {eval_id} not found"},
                )
            if result.get("ok") is False:
                # a superseded attempt is a 409 (as on the POST) so the CLI
                # surfaces this message instead of its static not-found text;
                # a plain 404 here only ever means no pass for this sample
                status = 409 if result.get("superseded") else 404
                return JSONResponse(
                    status_code=status, content={"error": result["error"]}
                )
            return result

        # Cancel one running sample (phase 3). `sample_id` is a query param
        # like the other per-sample routes (ids may contain URL-reserved
        # characters). `epoch` is required — this is a mutation, and a
        # defaulted epoch would silently target the epoch-1 attempt on a
        # multi-epoch task (the read routes keep their harmless `= 1`
        # default; see the selector conventions in
        # design/ctl/control-channel.md). `action` selects the outcome: "score"
        # completes the sample and scores the work done so far; "error"
        # marks it errored (rejected for fail-on-error samples); "cancel"
        # records it as cancelled (transcript preserved, no scoring, not
        # counted as an error). Idempotent
        # — an already-terminal sample reports `changed: false`;
        # `dry_run=true` reports without acting.
        @app.post("/evals/{eval_id}/sample/cancel")
        async def sample_cancel(
            eval_id: str,
            sample_id: str,
            epoch: int | None = None,
            action: str = "score",
            dry_run: bool = False,
        ) -> Any:
            # Function-local: a module-level `inspect_ai.log` import from
            # this module is circular (`inspect_ai` -> `_eval.eval` ->
            # `_control.server`).
            from inspect_ai.log._samples import SampleCancelAction

            if epoch is None:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": (
                            "epoch is required — a defaulted epoch would "
                            "silently cancel the epoch-1 attempt on a "
                            "multi-epoch task"
                        )
                    },
                )
            if action not in get_args(SampleCancelAction):
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": (
                            "action must be 'score', 'error' or 'cancel' "
                            f"(got '{action}')"
                        )
                    },
                )
            result = await cancel_sample(
                eval_id,
                sample_id,
                epoch,
                action=cast(SampleCancelAction, action),
                dry_run=dry_run,
            )
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"sample {sample_id} (epoch {epoch}) not found"},
                )
            if result["ok"] is False:
                return JSONResponse(status_code=409, content={"error": result["error"]})
            return result

        # Cancel one in-flight tool call (phase 3): fire the per-call cancel
        # scope on a pending ToolEvent — the same primitive ACP's
        # `inspect/cancel_tool_call` and the in-process TUI's timeout button
        # drive — so the model sees an ordinary tool timeout and the sample
        # continues (design/ctl/tool-call-cancel.md). `sample_id` is a query
        # param like the other per-sample routes; `epoch` is required
        # (mutation — a defaulted epoch would silently target a different
        # sample). `tool_call_id` is optional: omitted, the sample's sole
        # pending tool call is the target, and two or more pending is a 409
        # enumerating them (a mutation must not guess among targets, and per
        # the no-fan-out convention must not cancel them all). Idempotent —
        # a repeat, an unmatched id, or a finished sample reports
        # `changed: false`; `dry_run=true` reports without acting (without
        # an id it doubles as "show me the pending tool calls").
        @app.post("/evals/{eval_id}/sample/cancel-tool-call")
        async def sample_cancel_tool_call(
            eval_id: str,
            sample_id: str,
            epoch: int | None = None,
            tool_call_id: str | None = None,
            dry_run: bool = False,
        ) -> Any:
            if epoch is None:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": (
                            "epoch is required — a defaulted epoch would "
                            "silently target the epoch-1 attempt on a "
                            "multi-epoch task"
                        )
                    },
                )
            result = await cancel_tool_call(
                eval_id,
                sample_id,
                epoch,
                tool_call_id=tool_call_id,
                dry_run=dry_run,
            )
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"sample {sample_id} (epoch {epoch}) not found"},
                )
            if result["ok"] is False:
                content: dict[str, Any] = {"error": result["error"]}
                # the ambiguity rejection carries the pending calls
                # structurally too, so a raw-HTTP caller can pick an id
                # without a second read (the CLI's --json failure envelope
                # keeps only the message; its structured path is the
                # activity `calls` list in `sample list --json`)
                if "pending" in result:
                    content["pending"] = result["pending"]
                return JSONResponse(status_code=409, content=content)
            return result

        # The sample's operator groups: named agents that code in the sample
        # registered with `operator_group()` (inspect_ai._control.operator).
        # A read, so `epoch` defaults to 1 like the other per-sample reads.
        @app.get("/evals/{eval_id}/sample/agents")
        async def get_sample_agents(
            eval_id: str, sample_id: str, epoch: int = 1
        ) -> JSONResponse:
            from inspect_ai._control.operator import sample_agents

            response = sample_agents(eval_id, sample_id, epoch)
            return JSONResponse(status_code=response.status, content=response.content)

        # Send `message`, `pause`, `resume` or `stop` to one agent or group of
        # the sample. `epoch` is required (mutation); exactly one of `agent`
        # and `group`. The message text rides a JSON body, `{"text": ...}`,
        # since it is free and possibly long; the strict-parameter check
        # covers the query parameters only. Nothing awaits between the body
        # read and the registrant's call, so the lookup and the action are
        # atomic with respect to the sample.
        @app.post("/evals/{eval_id}/sample/agent/{action}")
        async def sample_agent_action_route(
            eval_id: str,
            action: str,
            sample_id: str,
            epoch: int | None = None,
            agent: str | None = None,
            group: str | None = None,
            interrupt: bool | None = None,
            dry_run: bool = False,
            raw: bytes = Depends(request_body),
        ) -> JSONResponse:
            from inspect_ai._control.operator import sample_agent_action

            text: str | None = None
            if raw:
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                if (
                    not isinstance(body, dict)
                    or set(body) != {"text"}
                    or not isinstance(body["text"], str)
                ):
                    return JSONResponse(
                        status_code=400,
                        content={"error": 'the request body must be {"text": "..."}'},
                    )
                text = body["text"]
            response = sample_agent_action(
                eval_id,
                sample_id,
                epoch,
                action,
                agent=agent,
                group=group,
                text=text,
                interrupt=interrupt,
                dry_run=dry_run,
            )
            return JSONResponse(status_code=response.status, content=response.content)

        # Requeue one errored/cancelled sample (phase 3): re-add it to the
        # live run — it goes to the back of the sample queue and re-runs
        # under the task's normal machinery, and the final log and counters
        # reflect the fresh outcome (design/ctl/sample-requeue.md). `sample_id`
        # is a query param like the other per-sample routes; `epoch` is
        # required (mutation — a defaulted epoch would silently target a
        # different sample). Idempotent — a repeat while the re-run is
        # pending/queued/running reports `changed: false`; a completed
        # sample is a 409 (re-scoring is out of scope); `dry_run=true`
        # reports without acting.
        @app.post("/evals/{eval_id}/sample/requeue")
        async def sample_requeue(
            eval_id: str,
            sample_id: str,
            epoch: int | None = None,
            dry_run: bool = False,
        ) -> Any:
            from inspect_ai._control.requeue import requeue_sample

            if epoch is None:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": (
                            "epoch is required — a defaulted epoch would "
                            "silently requeue the epoch-1 attempt on a "
                            "multi-epoch task"
                        )
                    },
                )
            result = await requeue_sample(eval_id, sample_id, epoch, dry_run=dry_run)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"sample {sample_id} (epoch {epoch}) not found"},
                )
            if result["ok"] is False:
                return JSONResponse(status_code=409, content={"error": result["error"]})
            return result

        # Read the process-global concurrency limits (max_sandboxes /
        # max_subprocesses / max_connections) without naming an eval — the
        # common case for viewing or throttling a whole process. No max_samples
        # (that's per-task; use the /tasks/<task-id>/config routes for it).
        @app.get("/config")
        async def get_process_limits(model: str | None = None) -> Any:
            return await process_limits(model=model)

        # Retune the process-global limits. Omitting every set value makes this a
        # read, like GET. `model` filters the adaptive controllers (name start or
        # after a `/`); `key`/`key_limit` retune a named concurrency() registry
        # entry by exact name (400 for a name with no entry — named limits are
        # created lazily on first use). The override knobs (max_tasks and the
        # retry knobs timeout / attempt_timeout / stream_idle_timeout /
        # max_retries) set live
        # overrides; the keyword
        # `clear` removes one. `author`/`reason` are provenance for the eval-log
        # record of any applied change (see EvalLog.config_updates); the
        # response's `persisted` reports per applied knob whether that record
        # was written. `dry_run=true` reports the intended change
        # without applying it (and records nothing). Never 404s — a process
        # always exists.
        # Unknown query params 400 (fail closed) rather than partially applying.
        @app.patch("/config")
        async def patch_process_limits(
            max_tasks: str | None = None,
            max_sandboxes: int | None = None,
            max_subprocesses: int | None = None,
            max_connections: int | None = None,
            model: str | None = None,
            key: str | None = None,
            key_limit: int | None = None,
            timeout: str | None = None,
            attempt_timeout: str | None = None,
            stream_idle_timeout: str | None = None,
            max_retries: str | None = None,
            author: str | None = None,
            reason: str | None = None,
            dry_run: bool = False,
        ) -> Any:
            if error := _limits_below_one(
                ("max_sandboxes", max_sandboxes),
                ("max_subprocesses", max_subprocesses),
                ("max_connections", max_connections),
                ("key_limit", key_limit),
            ):
                return error
            if error := _key_pair_error(key, key_limit):
                return error
            from inspect_ai.model._generate_overrides import (
                MAX_GENERATE_CONFIG_OVERRIDE,
            )

            retry_knobs, retry_error = _parse_override_knobs(
                MAX_GENERATE_CONFIG_OVERRIDE,
                ("timeout", timeout),
                ("attempt_timeout", attempt_timeout),
                ("stream_idle_timeout", stream_idle_timeout),
                ("max_retries", max_retries),
            )
            if retry_error is not None:
                return retry_error
            max_tasks_value, max_tasks_error = _parse_max_tasks(max_tasks)
            if max_tasks_error is not None:
                return max_tasks_error
            try:
                return await process_limits(
                    max_tasks=max_tasks_value,
                    max_sandboxes=max_sandboxes,
                    max_subprocesses=max_subprocesses,
                    max_connections=max_connections,
                    model=model,
                    key=key,
                    key_limit=key_limit,
                    timeout=retry_knobs["timeout"],
                    attempt_timeout=retry_knobs["attempt_timeout"],
                    stream_idle_timeout=retry_knobs["stream_idle_timeout"],
                    max_retries=retry_knobs["max_retries"],
                    author=author,
                    reason=reason,
                    dry_run=dry_run,
                )
            except UnknownConcurrencyKeyError as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})

        # Read the task's retunable config (max_samples / max_sandboxes /
        # max_subprocesses / max_connections plus the log_buffer / log_shared
        # buffer params and the time_limit / token_limit / message_limit
        # per-sample limit overrides).
        # Keyed by task_id — stable across retry attempts, matching the knobs'
        # own scope (max_samples, the buffer params and the per-sample limits
        # are task-scoped; the
        # other knobs process-wide) — where a per-attempt eval id would go
        # stale on every retry. A pure read — the companion PATCH applies
        # changes. `model` filters the adaptive controllers shown.
        @app.get("/tasks/{task_id}/config")
        async def get_limits(task_id: str, model: str | None = None) -> Any:
            result = await task_limits(task_id, model=model)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            return result

        # Retune the task's config. All knobs are optional query params —
        # omitting all makes this a read, like GET. `dry_run=true` validates
        # and reports the intended change without applying it (the phase-3
        # agent-shape constraint). Idempotent: re-applying the same value is a
        # no-op. `author`/`reason` are provenance for the eval-log record of
        # any applied change (see EvalLog.config_updates); `persisted` in the
        # response reports whether that record was written. Returns the
        # resulting config view (with any warnings for a
        # knob that isn't adjustable for this task). Unknown query params 400
        # (fail closed) rather than partially applying.
        @app.patch("/tasks/{task_id}/config")
        async def patch_limits(
            task_id: str,
            max_samples: str | None = None,
            max_tasks: str | None = None,
            max_sandboxes: int | None = None,
            max_subprocesses: int | None = None,
            max_connections: int | None = None,
            model: str | None = None,
            key: str | None = None,
            key_limit: int | None = None,
            log_buffer: int | None = None,
            log_shared: int | None = None,
            timeout: str | None = None,
            attempt_timeout: str | None = None,
            stream_idle_timeout: str | None = None,
            max_retries: str | None = None,
            time_limit: str | None = None,
            token_limit: str | None = None,
            message_limit: str | None = None,
            author: str | None = None,
            reason: str | None = None,
            dry_run: bool = False,
        ) -> Any:
            # max_samples is declared str (it accepts the keyword `clear` —
            # under adaptive connections an integer pins sample concurrency
            # and `clear` unpins): minimum=1 because the apply layer raises
            # on 0 (0 must 400 at the wire, not 500), and maximum=None
            # because the knob has no upper bound, matching the static
            # setpoint.
            max_samples_knob, max_samples_error = _parse_override_knobs(
                None, ("max_samples", max_samples), minimum=1
            )
            if max_samples_error is not None:
                return max_samples_error
            parsed_max_samples = max_samples_knob["max_samples"]
            if error := _limits_below_one(
                ("max_sandboxes", max_sandboxes),
                ("max_subprocesses", max_subprocesses),
                ("max_connections", max_connections),
                ("key_limit", key_limit),
                ("log_buffer", log_buffer),
                ("log_shared", log_shared),
            ):
                return error
            if error := _key_pair_error(key, key_limit):
                return error
            from inspect_ai.model._generate_overrides import (
                MAX_GENERATE_CONFIG_OVERRIDE,
            )
            from inspect_ai.util._limit_overrides import MAX_SAMPLE_LIMIT_OVERRIDE

            retry_knobs, retry_error = _parse_override_knobs(
                MAX_GENERATE_CONFIG_OVERRIDE,
                ("timeout", timeout),
                ("attempt_timeout", attempt_timeout),
                ("stream_idle_timeout", stream_idle_timeout),
                ("max_retries", max_retries),
            )
            if retry_error is not None:
                return retry_error
            max_tasks_value, max_tasks_error = _parse_max_tasks(max_tasks)
            if max_tasks_error is not None:
                return max_tasks_error
            limit_knobs, limit_error = _parse_override_knobs(
                MAX_SAMPLE_LIMIT_OVERRIDE,
                ("time_limit", time_limit),
                ("token_limit", token_limit),
                ("message_limit", message_limit),
            )
            if limit_error is not None:
                return limit_error
            try:
                result = await task_limits(
                    task_id,
                    max_samples=parsed_max_samples,
                    max_tasks=max_tasks_value,
                    max_sandboxes=max_sandboxes,
                    max_subprocesses=max_subprocesses,
                    max_connections=max_connections,
                    model=model,
                    key=key,
                    key_limit=key_limit,
                    log_buffer=log_buffer,
                    log_shared=log_shared,
                    timeout=retry_knobs["timeout"],
                    attempt_timeout=retry_knobs["attempt_timeout"],
                    stream_idle_timeout=retry_knobs["stream_idle_timeout"],
                    max_retries=retry_knobs["max_retries"],
                    time_limit=limit_knobs["time_limit"],
                    token_limit=limit_knobs["token_limit"],
                    message_limit=limit_knobs["message_limit"],
                    author=author,
                    reason=reason,
                    dry_run=dry_run,
                )
            except UnknownConcurrencyKeyError as exc:
                return JSONResponse(status_code=400, content={"error": str(exc)})
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"task {task_id} not found"},
                )
            return result

        # Latches keep-alive OFF for the process (the inverse of /keep) and
        # wakes the park: a parked process exits, and a release received while
        # the eval is still running means "exit when done". Last-write-wins —
        # a later /keep overrides it. Named "release" rather than "shutdown"
        # because it does NOT cancel a running eval — that's a later-phase
        # directive.
        @app.post("/release")
        async def release(
            server: ControlServer = Depends(current_control_server),
        ) -> dict[str, bool]:
            # `changed` lets the client report applied vs the idempotent
            # already-in-that-state no-op (the agent output contract).
            changed = keep_alive_intent()
            request_release()
            await server.notify_park_change()
            return {"ok": True, "keep_alive": False, "changed": changed}

        # Latches keep-alive ON for the process (the inverse of /release): it
        # parks after the eval finishes instead of exiting, even if launched
        # without `--ctl-server=keep`. Effective any time before the eval
        # finishes. No park wake-up needed — the park only exits on a
        # transition to OFF, so setting the intent ON is all a keep must do
        # (a keep that follows a release just leaves the intent ON for the
        # park to honour).
        @app.post("/keep")
        async def keep() -> dict[str, bool]:
            changed = not keep_alive_intent()
            request_keep_alive()
            return {"ok": True, "keep_alive": True, "changed": changed}

        # Pause / resume the whole run (the eval-set spelling — one
        # process-scoped latch every dispatch point checks, like keep-alive,
        # NOT a fan-out over task pauses): under pause no new eval-set tasks
        # dispatch, no task retry attempts start, and no samples dispatch in
        # any task; in-flight samples finish naturally (`now=true` — the hard
        # pause — additionally holds them at their next model call). `process
        # resume` does not clear task-level pauses (independent latches).
        # Never 404s — a process always exists. Note the state distinction
        # with /release: resume re-opens a *paused* run; release ends a
        # keep-alive *park*.
        @app.post("/pause")
        async def process_pause(now: bool = False, dry_run: bool = False) -> Any:
            return await pause_process(now=now, dry_run=dry_run)

        @app.post("/resume")
        async def process_resume(dry_run: bool = False) -> Any:
            return await resume_process(dry_run=dry_run)

        # Per-model throughput across the whole run (process scope — it sits
        # beside the model pause latch): recent output tok/s, requests/min,
        # retries/min, backoff ratio, and active retry waits per model, plus
        # cumulative totals (see design/model-throughput.md). Cheap shoveling:
        # everything is materialized at write time in the throughput registry;
        # the read sums a bounded ring per model plus one bounded pass over
        # active samples. `window` (seconds) is type-validated by FastAPI
        # (malformed → 422) and clamped server-side to the bucket horizon;
        # unknown params are tolerated (GETs stay tolerant, per
        # design/ctl/control-channel.md). Never 404s — an empty registry
        # reports an empty model list.
        @app.get("/models/throughput")
        async def models_throughput(window: int = 60) -> Any:
            from inspect_ai.model._throughput import throughput_report

            return throughput_report(window=window)

        # Pause / resume dispatch for one model (the third latch — see
        # design/ctl/pause-resume.md "Model-scoped latch"): samples, queued
        # retry attempts, and not-yet-started eval-set tasks of tasks whose
        # *primary* model matches all hold, while other models' work
        # continues. `now=true` (the hard pause) additionally holds generate
        # calls to the model at their next attempt — keyed on the model
        # actually being called, so grader/role calls hold too. `model` is a
        # query param (not a path segment): model names contain `/`.
        # Exact-name match against the models this process could dispatch —
        # an unknown name 404s (a typo'd incident lever must fail loudly,
        # not latch nothing). Idempotent, last-write-wins, `dry_run=true`
        # reports without acting.
        @app.post("/models/pause")
        async def model_pause(
            model: str | None = None, now: bool = False, dry_run: bool = False
        ) -> Any:
            if not model:
                return JSONResponse(
                    status_code=400,
                    content={"error": "model is required"},
                )
            result = await pause_model(model, now=now, dry_run=dry_run)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"model {model} not found in this process"},
                )
            return result

        @app.post("/models/resume")
        async def model_resume(model: str | None = None, dry_run: bool = False) -> Any:
            if not model:
                return JSONResponse(
                    status_code=400,
                    content={"error": "model is required"},
                )
            result = await resume_model(model, dry_run=dry_run)
            if result is None:
                return JSONResponse(
                    status_code=404,
                    content={"error": f"model {model} not found in this process"},
                )
            return result

        return app

    async def start(self) -> None:
        """Bind the AF_UNIX socket, write the discovery file, start serving."""
        import uvicorn

        # Lock dir to 0700 + sweep stale entries.
        prepare_discovery_dir(discovery_dir())

        socket_path = default_socket_path(os.getpid())
        prepare_socket_path(socket_path)

        # Bind the listening socket ourselves and hand it to uvicorn
        # pre-bound (`serve(sockets=[...])`), rather than letting uvicorn
        # bind it asynchronously inside serve(). Two reasons:
        #   1. The bind is synchronous, so a failure (eg. a UDS
        #      PermissionError) raises *here* — before we publish the
        #      discovery file. We never advertise a `<pid>.json` pointing at
        #      a socket that isn't accepting, which would strand `inspect
        #      ctl` clients (and, under a keep-alive park, the shutdown path that
        #      releases the park). The raise propagates to `control_server`,
        #      which degrades to "no control surface".
        #   2. No readiness poll. A bound, listening socket already accepts
        #      connects (the OS holds them in the listen backlog) the moment
        #      we start serving, so the surface is reachable as soon as
        #      discovery is published — no need to wait on uvicorn's
        #      `started` flag. (Mirrors the ACP server, which awaits
        #      `asyncio.start_unix_server` directly.)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(socket_path))
            sock.listen()
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        self._socket_path = socket_path
        lock_socket_file(socket_path)

        app = self._build_app()
        shutdown_flag = _ShutdownFlag()
        self._shutdown_flag = shutdown_flag
        http_protocol = _control_http_protocol(shutdown_flag)
        _install_concurrency_warning_filter()
        config = uvicorn.Config(
            app,
            log_config=None,
            log_level="warning",
            access_log=False,
            timeout_keep_alive=5,
            limit_concurrency=_MAX_CONCURRENT_CONNECTIONS,
            http=http_protocol,
            # The control app has no lifespan handlers; disabling lifespan
            # avoids spawning a background lifespan task that would hold the
            # run's ContextVars if serve() is cancelled before shutdown().
            lifespan="off",
        )
        server = _prompt_exit_server_class()(config, shutdown_flag=shutdown_flag)
        # Note uvicorn captures SIGINT/SIGTERM while serving on the main
        # thread (`Server.capture_signals`): a signal first shuts this server
        # down, then is re-raised for the eval's own handling. With the
        # prompt exit above that detour costs milliseconds. (An earlier
        # `install_signal_handlers = lambda: None` override targeted a hook
        # uvicorn removed in 0.29 and never took effect here.)
        self._uvicorn_server = server
        self._serve_task = asyncio.create_task(
            server.serve(sockets=[sock]), name="inspect-ctl-server"
        )

        self._discovery_path = write_discovery_file(
            discovery_dir(),
            os.getpid(),
            {
                "pid": os.getpid(),
                "run_id": self._run_id,
                "socket_path": str(socket_path),
                "started_at": self._started_at,
                "api_version": CONTROL_API_VERSION,
            },
        )

    def _unlink_socket(self) -> None:
        if self._socket_path is not None:
            try:
                self._socket_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def stop(self) -> None:
        """Signal shutdown, await drain, remove discovery files."""
        forced = False
        try:
            if self._uvicorn_server is not None:
                self._uvicorn_server.should_exit = True
            if self._serve_task is not None and not self._serve_task.done():
                try:
                    await asyncio.wait_for(
                        self._serve_task, timeout=_STOP_DRAIN_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    forced = True
                    # Didn't drain within the grace period — force-close
                    # listeners/connections synchronously, then cancel & reap.
                    if self._uvicorn_server is not None and hasattr(
                        self._uvicorn_server, "force_shutdown"
                    ):
                        self._uvicorn_server.force_shutdown(
                            [self._sock] if self._sock is not None else None
                        )
                    self._serve_task.cancel()
                    try:
                        await self._serve_task
                    except asyncio.CancelledError:
                        pass  # expected: we just cancelled it
                    except Exception:
                        logger.warning(
                            "Control server task raised while being cancelled "
                            "during shutdown",
                            exc_info=True,
                        )
                except asyncio.CancelledError:
                    # The eval's cancel scope is tearing down (eg. a Ctrl-C with
                    # samples in flight) — `wait_for` cancels the serve task
                    # and propagates the cancellation. This is an expected
                    # teardown, not a server fault, so re-raise it to keep
                    # structured cancellation intact rather than logging a
                    # misleading "did not shut down cleanly" warning. The
                    # `finally` below runs synchronous force_shutdown so
                    # listeners, connections, and tasks are torn down before
                    # stop() returns.
                    forced = True
                    raise
                except Exception:
                    # serve() raised (rather than draining cleanly or being
                    # cancelled) instead of shutting down — a genuine unclean
                    # shutdown. Best-effort teardown: log and fall through to
                    # forced cleanup in `finally` rather than masking it.
                    forced = True
                    logger.warning(
                        "Control server did not shut down cleanly", exc_info=True
                    )
        finally:
            if forced or (self._serve_task is not None and not self._serve_task.done()):
                if self._uvicorn_server is not None and hasattr(
                    self._uvicorn_server, "force_shutdown"
                ):
                    self._uvicorn_server.force_shutdown(
                        [self._sock] if self._sock is not None else None
                    )
                if self._serve_task is not None and not self._serve_task.done():
                    self._serve_task.cancel()
            elif self._shutdown_flag is not None:
                self._shutdown_flag.closed = True
            if self._discovery_path is not None:
                try:
                    self._discovery_path.unlink(missing_ok=True)
                except OSError:
                    pass
            # uvicorn closes the sockets it was handed on shutdown (and
            # force_shutdown removes any lingering selector reader first);
            # close ours too for partial-start paths (double close is harmless).
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            self._unlink_socket()
            # the process-wide app keeps this server after it stops, and the
            # serve task + uvicorn server's asyncio.Server instances (Python
            # 3.15+) hold the run's ContextVars, such as the run queue and its
            # logs
            self._uvicorn_server = None
            self._serve_task = None


@asynccontextmanager
async def control_server(
    *,
    run_id: str,
    enabled: bool = True,
) -> AsyncIterator[ControlServer | None]:
    """Start (and stop) the control HTTP server for one eval run.

    Default-on: pass ``enabled=False`` to skip the bind entirely (the
    ``ctl_server=False`` / ``--ctl-server=false`` path).

    Bind failures are logged and swallowed — yields ``None`` and the
    eval runs without the control surface. Eval correctness never
    depends on the control channel coming up.
    """
    if not enabled:
        yield None
        return

    server = ControlServer(run_id=run_id)
    try:
        await server.start()
    except Exception as exc:
        logger.warning(
            "Control server failed to start (eval will run without "
            "control surface): %s",
            exc,
        )
        # start() may have partially succeeded — it binds the socket and
        # launches the uvicorn serve task BEFORE writing the discovery file, so
        # a later-stage failure (eg. the discovery write) leaves a running task
        # + live socket node behind. Tear that down rather than leak it. stop()
        # is None-safe at every partial stage.
        try:
            await server.stop()
        except Exception:
            logger.exception("Error cleaning up partially-started control server")
        yield None
        return

    try:
        yield server
    finally:
        try:
            await server.stop()
        except Exception:
            logger.exception("Error stopping control server")


# ---------------------------------------------------------------------------
# Keep-alive wait helper
# ---------------------------------------------------------------------------


async def wait_for_shutdown_async(server: ControlServer | None) -> None:
    """Park until keep-alive is released (``POST /release`` or intent off).

    Returns immediately when ``server`` is ``None`` (the bind failed and the
    eval ran without a control surface — nothing to wait on) or when the
    keep-alive intent is already off. Otherwise delegates to
    :meth:`ControlServer.wait_for_release`.
    """
    if server is None:
        return
    await server.wait_for_release()
