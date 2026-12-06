"""Tests for the Phase 14 ACP-routed human approver.

Covers:
- option-list construction from configured choices
- response → ``Approval`` round-trip (selected / cancelled / unknown)
- single-driver semantics with stubbed clients (driver-only routing,
  fallback-on-disconnect, all-fail → None, empty-chain → None,
  cancellation propagation)
- end-to-end over a real socket (single-client + multi-client driver
  chain)

The shim is at ``src/inspect_ai/approval/_human/acp.py``; the
session-side registry (``mark_active`` / ``driver_chain``) is
exercised separately in ``test_session.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import anyio
import pytest
from acp.exceptions import RequestError
from acp.schema import (
    AllowedOutcome,
    DeniedOutcome,
    RequestPermissionRequest,
    RequestPermissionResponse,
    ToolCallUpdate,
)
from test_helpers.utils import skip_if_trio

from inspect_ai.agent._acp.server import acp_server
from inspect_ai.agent._acp.transport_live import LiveAcpTransport
from inspect_ai.approval._approval import ApprovalDecision, approval_cancelled
from inspect_ai.approval._human.acp import (
    _approval_from_response,
    _build_request,
    _format_view_content_as_markdown,
    _options_from_choices,
    _request_from_driver_with_fallback,
    _separator_block,
    request_human_approval_via_acp,
)
from inspect_ai.approval._human.approver import human_approver
from inspect_ai.log._samples import ActiveSample, PendingInteraction
from inspect_ai.tool._tool_call import ToolCall, ToolCallContent, ToolCallView

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_call(
    function: str = "bash", arguments: dict[str, Any] | None = None
) -> ToolCall:
    return ToolCall(
        id="tc1",
        function=function,
        arguments=arguments or {"command": "ls -la"},
    )


def _make_view(
    title: str = "bash", content: str = "```bash\nls -la\n```\n"
) -> ToolCallView:
    return ToolCallView(
        call=ToolCallContent(title=title, format="markdown", content=content)
    )


def _selected(option_id: str) -> RequestPermissionResponse:
    return RequestPermissionResponse(
        outcome=AllowedOutcome(outcome="selected", option_id=option_id)
    )


def _cancelled() -> RequestPermissionResponse:
    return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))


class _StubSession:
    """Minimal AcpTransport-like for ``_request_from_driver_with_fallback``.

    Reports a fixed driver chain plus the attach-subscribe primitive
    the shim uses to park-and-retry on chain exhaustion.

    Tests that exercise wait-and-retry mutate ``clients`` then call
    ``trigger_attach()`` to fire subscribers — that's the only signal
    the shim uses to re-snapshot the chain.
    """

    def __init__(self, clients: list[Any] | None = None) -> None:
        # ``Any``-typed so tests can pass real ``ConnectionHandler``
        # instances alongside ``_StubClient`` stubs.
        self.clients: list[Any] = list(clients) if clients else []
        self._attach_subscribers: list = []

    def approver_driver_chain(self) -> list:
        return list(self.clients)

    def subscribe_approver_attach(self, cb):
        self._attach_subscribers.append(cb)

        def _unsub() -> None:
            try:
                self._attach_subscribers.remove(cb)
            except ValueError:
                pass

        return _unsub

    def trigger_attach(self) -> None:
        """Fire subscribers as if a client just attached.

        Caller is responsible for mutating ``self.clients`` first if
        the shim is expected to find a fresh client on retry.
        """
        for cb in list(self._attach_subscribers):
            cb()


class _StubClient:
    """An ApproverClient that returns a pre-set response (or raises).

    Tracks ``drain_calls`` so tests can assert the shim invokes the
    drain barrier before each ``request_permission`` (preventing
    the bus-vs-request ordering race documented on
    ``ApproverClient.drain_notifications``).
    """

    def __init__(
        self,
        response: RequestPermissionResponse | None = None,
        exc: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self.response = response
        self.exc = exc
        self.delay = delay
        self.received: list[RequestPermissionRequest] = []
        self.cancelled = False
        # Sequence of ("drain" | "request") so tests can pin the
        # ordering of drain → request per fallback-chain entry.
        self.calls: list[str] = []
        self.drain_calls: int = 0

    async def drain_notifications(self) -> None:
        self.drain_calls += 1
        self.calls.append("drain")

    async def request_permission(
        self, request: RequestPermissionRequest
    ) -> RequestPermissionResponse:
        self.received.append(request)
        self.calls.append("request")
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.exc is not None:
                raise self.exc
            assert self.response is not None
            return self.response
        except asyncio.CancelledError:
            self.cancelled = True
            raise


# ---------------------------------------------------------------------------
# _options_from_choices
# ---------------------------------------------------------------------------


def test_options_from_choices_two() -> None:
    """Approve + reject → two options with semantic kinds + decision-string optionIds."""
    options = _options_from_choices(["approve", "reject"])
    assert [o.option_id for o in options] == ["approve", "reject"]
    assert [o.kind for o in options] == ["allow_once", "reject_once"]
    assert [o.name for o in options] == ["Approve", "Reject"]


def test_options_from_choices_three_includes_terminate_as_reject_always() -> None:
    """Terminate is the semantic neighbor of ACP's strongest reject."""
    options = _options_from_choices(["approve", "reject", "terminate"])
    assert [o.option_id for o in options] == ["approve", "reject", "terminate"]
    assert options[2].kind == "reject_always"


def test_options_from_choices_includes_escalate_as_best_effort() -> None:
    """Unmappable Inspect choices still round-trip via optionId.

    ACP has no first-class kind for escalate — it maps to a semantic
    neighbor (reject_once). The optionId round-trip is what actually
    preserves the decision; kind is just a visual hint to the client.
    """
    options = _options_from_choices(["approve", "reject", "escalate"])
    assert [o.option_id for o in options] == ["approve", "reject", "escalate"]
    assert options[2].kind == "reject_once"  # escalate ≈ reject


# ---------------------------------------------------------------------------
# _approval_from_response
# ---------------------------------------------------------------------------


def test_approval_from_response_selected_known_option() -> None:
    """A recognized optionId maps directly to the matching ApprovalDecision."""
    choices: list[ApprovalDecision] = ["approve", "reject"]
    approval = _approval_from_response(_selected("approve"), choices)
    assert approval.decision == "approve"
    assert approval.explanation is None


def test_approval_from_response_cancelled_becomes_reject() -> None:
    """outcome=cancelled → reject with an explanation noting the cancel."""
    choices: list[ApprovalDecision] = ["approve", "reject"]
    approval = _approval_from_response(_cancelled(), choices)
    assert approval.decision == "reject"
    assert approval.explanation is not None
    assert "cancelled" in approval.explanation.lower()


def test_approval_from_response_unknown_option_becomes_reject() -> None:
    """An optionId outside the configured choices → reject with explanation.

    Pinned because a misbehaving client could synthesize options not
    advertised in the request; we don't want to crash or silently
    misinterpret as a known decision.
    """
    choices: list[ApprovalDecision] = ["approve", "reject"]
    approval = _approval_from_response(_selected("definitely-not-real"), choices)
    assert approval.decision == "reject"
    assert approval_cancelled(approval)
    assert approval.explanation is not None
    assert "unknown" in approval.explanation.lower()
    assert "definitely-not-real" in approval.explanation


# ---------------------------------------------------------------------------
# _request_from_driver_with_fallback — single-driver semantics
# ---------------------------------------------------------------------------


def _trivial_request() -> RequestPermissionRequest:
    return RequestPermissionRequest(
        session_id="sess-1",
        tool_call=ToolCallUpdate(tool_call_id="tc1", title="bash ls"),
        options=_options_from_choices(["approve", "reject"]),
    )


@skip_if_trio
async def test_driver_only_first_client_in_chain_is_called() -> None:
    """Single-driver semantics — the second client is NEVER sent the request.

    Pinned because the broadcast-to-all behavior left losing editors
    with stale cards forever. Routing to one driver means the
    secondary clients never see the prompt; they observe via the
    normal event stream instead.
    """
    driver = _StubClient(response=_selected("approve"))
    others = _StubClient(response=_selected("reject"))
    choices: list[ApprovalDecision] = ["approve", "reject"]

    result = await _request_from_driver_with_fallback(
        _StubSession([driver, others]), _trivial_request(), choices
    )
    assert result is not None
    assert result.decision == "approve"
    assert len(driver.received) == 1
    # The non-driver client was NOT contacted (no drain, no request).
    assert len(others.received) == 0
    assert others.drain_calls == 0


@skip_if_trio
async def test_shim_drains_notifications_before_each_request() -> None:
    """``drain_notifications`` runs immediately before each ``request_permission``.

    Pinned because notifications travel via the in-process pub/sub
    bus + per-connection forwarder task, while
    ``request_permission`` goes via ``conn.send_request`` directly.
    Without the drain barrier the request can win the race to the
    wire and the operator sees the approval card with no
    ``agent_message_chunk`` context (model's "why" arrives AFTER
    they've already decided).
    """
    # Driver succeeds — only one client contacted.
    driver = _StubClient(response=_selected("approve"))
    choices: list[ApprovalDecision] = ["approve", "reject"]
    await _request_from_driver_with_fallback(
        _StubSession([driver]), _trivial_request(), choices
    )

    # Exactly one drain and one request, drain first.
    assert driver.calls == ["drain", "request"]


@skip_if_trio
async def test_shim_proceeds_with_request_when_drain_raises() -> None:
    """Drain is BEST-EFFORT ordering, NOT a gate on whether the request goes out.

    Pinned regression: a previous revision shared one ``try/except``
    block between drain and request, so a drain-side exception
    silently skipped the client and tried the next one in the chain.
    That's worse than slightly-out-of-order notifications — it
    routes the approval to the wrong client (or to nothing). The
    fix splits the try blocks: drain errors log + fall through to
    the request anyway.
    """

    class _DrainFailingClient(_StubClient):
        async def drain_notifications(self) -> None:
            self.drain_calls += 1
            self.calls.append("drain")
            raise RuntimeError("drain bug")

    client = _DrainFailingClient(response=_selected("approve"))
    choices: list[ApprovalDecision] = ["approve", "reject"]

    result = await _request_from_driver_with_fallback(
        _StubSession([client]), _trivial_request(), choices
    )
    # Drain raised; request STILL fired and we got a real decision.
    assert result is not None
    assert result.decision == "approve"
    assert client.calls == ["drain", "request"]


@skip_if_trio
async def test_shim_drains_each_fallback_client_in_turn() -> None:
    """Fallback path: drain → request on the loser, then drain → request on the survivor.

    Each fallback step is its own request — and each request needs
    its own drain on the connection it's being sent on. Pinned so
    the drain wiring doesn't accidentally short-circuit after the
    first client.
    """
    broken = _StubClient(exc=ConnectionError("disconnected"))
    survivor = _StubClient(response=_selected("approve"))
    choices: list[ApprovalDecision] = ["approve", "reject"]

    result = await _request_from_driver_with_fallback(
        _StubSession([broken, survivor]), _trivial_request(), choices
    )
    assert result is not None
    assert result.decision == "approve"
    # Both clients drained-then-requested in turn.
    assert broken.calls == ["drain", "request"]
    assert survivor.calls == ["drain", "request"]


@skip_if_trio
async def test_driver_disconnect_falls_through_to_next_client() -> None:
    """Driver raises (typ. ``ConnectionError``) → fall through to next attached client."""
    broken_driver = _StubClient(exc=ConnectionError("disconnected"))
    fallback = _StubClient(response=_selected("reject"))
    choices: list[ApprovalDecision] = ["approve", "reject"]

    result = await _request_from_driver_with_fallback(
        _StubSession([broken_driver, fallback]), _trivial_request(), choices
    )
    assert result is not None
    assert result.decision == "reject"
    # Both clients were contacted — driver first, then fallback.
    assert len(broken_driver.received) == 1
    assert len(fallback.received) == 1


@skip_if_trio
@pytest.mark.parametrize(
    ("exc", "level"),
    [
        (ConnectionError("disconnected"), logging.DEBUG),
        (RequestError.invalid_params({"details": "no options"}), logging.WARNING),
    ],
)
async def test_failed_request_log_level(
    exc: Exception, level: int, caplog: pytest.LogCaptureFixture
) -> None:
    """An error reply is logged at WARNING; a disconnect stays at DEBUG.

    A client that answers with an error is still bound but is not asked
    again, so the sample can park with that client attached. Without a
    WARNING nothing at the default log level says why.
    """
    failing = _StubClient(exc=exc)
    fallback = _StubClient(response=_selected("approve"))

    with caplog.at_level(logging.DEBUG, logger="inspect_ai.approval._human.acp"):
        await _request_from_driver_with_fallback(
            _StubSession([failing, fallback]), _trivial_request(), ["approve"]
        )

    (record,) = [r for r in caplog.records if "request failed" in r.getMessage()]
    assert record.levelno == level


@skip_if_trio
async def test_all_clients_raise_then_waits_for_attach() -> None:
    """Every client raises → park on attach event, retry on next attach.

    Replaces the previous "all-fail → None" behavior. The previous
    semantic blocked on stdin in --acp-server mode when an operator
    disconnected mid-approval; the new semantic re-issues the
    approval to whoever attaches next. Under exclusive routing
    (committed by ``--acp-server``) this also covers the very first
    interaction — the entry never falls through to the in-proc panel.
    """
    a = _StubClient(exc=ConnectionError("a down"))
    b = _StubClient(exc=ConnectionError("b down"))
    survivor = _StubClient(response=_selected("approve"))
    session = _StubSession([a, b])
    choices: list[ApprovalDecision] = ["approve", "reject"]

    shim_task = asyncio.create_task(
        _request_from_driver_with_fallback(session, _trivial_request(), choices)
    )
    # Let the shim cycle through both failing clients and park on
    # the attach event.
    await asyncio.sleep(0.05)
    assert len(a.received) == 1
    assert len(b.received) == 1
    assert not shim_task.done()  # parked, not returned

    # Simulate a fresh ``inspect acp`` attaching: swap the chain and
    # fire the attach event.
    session.clients = [survivor]
    session.trigger_attach()

    result = await shim_task
    assert result is not None
    assert result.decision == "approve"
    assert len(survivor.received) == 1


@skip_if_trio
async def test_empty_chain_parks_until_attach() -> None:
    """Empty chain → park on attach (no silent fallback to in-proc panel).

    Under exclusive routing (``--acp-server`` committed the eval to
    ACP), the shim parks on the attach event whether or not a client
    has ever attached before. Previously it returned ``None`` on the
    never-attached case, which let the dispatcher fall through to the
    in-proc panel — that fallthrough was the notification-driven race
    documented in ``design/acp/elicitation.md`` "Routing policy".
    """
    survivor = _StubClient(response=_selected("approve"))
    session = _StubSession([])
    choices: list[ApprovalDecision] = ["approve", "reject"]

    shim_task = asyncio.create_task(
        _request_from_driver_with_fallback(session, _trivial_request(), choices)
    )
    await asyncio.sleep(0.05)
    assert not shim_task.done()  # parked on subscribe_approver_attach

    session.clients = [survivor]
    session.trigger_attach()

    result = await shim_task
    assert result is not None
    assert result.decision == "approve"


@skip_if_trio
async def test_no_lost_attach_signal_during_snapshot() -> None:
    """Attach that fires during chain snapshot is not lost.

    Pinned regression of the high-severity race the reviewer
    flagged: if the shim called ``subscribe_approver_attach`` AFTER
    ``approver_driver_chain``, an attach landing in between would
    fire with no subscriber and the shim would park forever despite
    a live client being present.

    Driven by a custom session whose ``approver_driver_chain``
    has a side effect: the FIRST call returns empty AND
    immediately fires an attach. The fix subscribes before the
    snapshot, so the synchronous attach sets the event and the
    subsequent ``await event.wait()`` returns immediately.
    """
    survivor = _StubClient(response=_selected("approve"))

    class _RacingSession(_StubSession):
        def __init__(self) -> None:
            super().__init__([])
            self._first_snapshot = True

        def approver_driver_chain(self):
            # First call: empty AND simulate a concurrent attach
            # landing before the shim gets to wait. With the OLD
            # subscribe-after-snapshot ordering, the trigger_attach
            # fire would have no subscriber and we'd park forever.
            if self._first_snapshot:
                self._first_snapshot = False
                self.clients = [survivor]
                self.trigger_attach()
                return []
            return list(self.clients)

    session = _RacingSession()
    choices: list[ApprovalDecision] = ["approve", "reject"]

    result = await _request_from_driver_with_fallback(
        session, _trivial_request(), choices
    )
    assert result is not None
    assert result.decision == "approve"
    assert len(survivor.received) == 1


@skip_if_trio
async def test_no_busy_spin_on_spurious_attach() -> None:
    """Spurious attach (client gone before we reach it) re-parks cleanly.

    If a client attaches and disconnects between the wake and the
    re-snapshot, the for-loop sees no surviving client (or every
    client raises), and we loop back to wait. Verified by triggering
    multiple spurious attaches before the real survivor lands.
    """
    survivor = _StubClient(response=_selected("approve"))
    session = _StubSession([])
    choices: list[ApprovalDecision] = ["approve", "reject"]

    shim_task = asyncio.create_task(
        _request_from_driver_with_fallback(session, _trivial_request(), choices)
    )
    await asyncio.sleep(0.05)

    # Spurious wake — empty chain, no client to dispatch to.
    session.trigger_attach()
    await asyncio.sleep(0.05)
    assert not shim_task.done()

    # Another spurious wake.
    session.trigger_attach()
    await asyncio.sleep(0.05)
    assert not shim_task.done()

    # Real attach with a survivor.
    session.clients = [survivor]
    session.trigger_attach()
    result = await shim_task
    assert result is not None
    assert result.decision == "approve"


@skip_if_trio
async def test_cancellation_propagates_to_caller() -> None:
    """Sample-level cancel mid-await is propagated, not swallowed by the fallback loop."""
    # Slow client that will be awaiting when we cancel.
    slow = _StubClient(response=_selected("approve"), delay=1.0)
    choices: list[ApprovalDecision] = ["approve", "reject"]

    shim_task = asyncio.create_task(
        _request_from_driver_with_fallback(
            _StubSession([slow]), _trivial_request(), choices
        )
    )
    # Let the shim enter the client's request_permission.
    await asyncio.sleep(0.01)
    assert len(slow.received) == 1

    shim_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shim_task


@skip_if_trio
async def test_cancellation_unwinds_park() -> None:
    """Sample-level cancel while parked on attach event unwinds cleanly.

    Pinned because the wait sits on an ``anyio.Event``; without
    backend-agnostic cancellation handling the parked shim could
    leak into the next sample.
    """
    session = _StubSession([])
    choices: list[ApprovalDecision] = ["approve", "reject"]

    shim_task = asyncio.create_task(
        _request_from_driver_with_fallback(session, _trivial_request(), choices)
    )
    await asyncio.sleep(0.05)
    assert not shim_task.done()  # parked

    shim_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shim_task


# ---------------------------------------------------------------------------
# ConnectionHandler.request_permission — binding check + sessionId rewrite
# ---------------------------------------------------------------------------
#
# The connection handler is the ``ApproverClient`` implementation
# behind external editor connections. ``request_permission`` must
# rewrite the outbound payload's ``sessionId`` from the target id
# (which the shim builds from the agent-side session) to the wire id
# (which the client actually knows). In auto-bind / direct-loadSession
# the two match, but in picker mode the wire is a synthetic control
# id minted at ``session/new`` — without the rewrite the client would
# reject the prompt as cross-session traffic. Mirrors
# ``Forwarders._rewrite_session_id`` in ``session_router.py``.
#
# The binding-state check on entry also makes the approval shim's
# driver-fallback work cleanly: if a snapshotted driver chain entry
# detaches or rebinds between the snapshot and our turn, we raise
# instead of sending to a stale connection.


def _bound_handler(wire: str, target: str):
    """Fresh ConnectionHandler with a stubbed Connection + Bound binding."""
    from unittest.mock import AsyncMock

    from inspect_ai.agent._acp.connection import Bound, ConnectionHandler

    h = ConnectionHandler()
    h.state.binding = Bound(wire_session_id=wire, target_session_id=target)
    # AsyncMock so ``await self.connection.send_request(...)`` is awaitable
    # and we can capture / assert the outbound payload.
    h.connection = AsyncMock()
    h.connection.send_request = AsyncMock(
        return_value={"outcome": {"outcome": "selected", "optionId": "approve"}}
    )
    return h


def _permission_request_for(session_id: str) -> RequestPermissionRequest:
    return RequestPermissionRequest(
        session_id=session_id,
        tool_call=ToolCallUpdate(tool_call_id="tc1", title="bash ls"),
        options=_options_from_choices(["approve", "reject"]),
    )


@skip_if_trio
async def test_request_permission_passes_through_when_wire_equals_target() -> None:
    """Auto-bind / direct-loadSession path: wire == target, payload unchanged."""
    h = _bound_handler(wire="sess-1", target="sess-1")
    request = _permission_request_for("sess-1")

    await h.request_permission(request)

    sent_method, sent_payload = h.connection.send_request.call_args.args
    assert sent_method == "session/request_permission"
    assert sent_payload["sessionId"] == "sess-1"


@skip_if_trio
async def test_request_permission_rewrites_session_id_in_picker_mode() -> None:
    """Picker bind: wire (synthetic control id) != target — payload's sessionId rewrites to wire.

    Pinned because without the rewrite, the client receives a
    sessionId it doesn't know (it only ever saw the synthetic
    control id from its ``session/new`` response) and would reject
    the prompt as cross-session traffic.
    """
    h = _bound_handler(wire="control-uuid", target="real-target-uuid")
    # The approval shim builds the request from the AGENT-side session id
    # (i.e. the target).
    request = _permission_request_for("real-target-uuid")

    await h.request_permission(request)

    sent_method, sent_payload = h.connection.send_request.call_args.args
    assert sent_method == "session/request_permission"
    # Outbound carries the wire id the client actually knows.
    assert sent_payload["sessionId"] == "control-uuid"


@skip_if_trio
async def test_request_permission_raises_on_target_mismatch() -> None:
    """Connection rebound to a different target since the chain snapshot → raise.

    Drives the single-driver-with-fallback chain in the shim: the
    snapshotted stale driver raises, the shim moves to the next
    client in the chain. Without this check, the request would
    silently dispatch to the wrong target's UI.
    """
    h = _bound_handler(wire="sess-A", target="sess-A")
    # Approval is for a different session than this connection is bound to.
    request = _permission_request_for("sess-B")

    with pytest.raises(ConnectionError, match="target mismatch"):
        await h.request_permission(request)
    # We never sent anything over the wire.
    h.connection.send_request.assert_not_called()


@skip_if_trio
async def test_request_permission_raises_when_not_bound() -> None:
    """Connection in Unbound / PickerMode → raise so the shim falls through."""
    from unittest.mock import AsyncMock

    from inspect_ai.agent._acp.connection import ConnectionHandler, Unbound

    h = ConnectionHandler()
    h.state.binding = Unbound()
    h.connection = AsyncMock()
    h.connection.send_request = AsyncMock()

    with pytest.raises(ConnectionError, match="not bound"):
        await h.request_permission(_permission_request_for("sess-1"))
    h.connection.send_request.assert_not_called()


@skip_if_trio
async def test_request_permission_raises_when_connection_missing() -> None:
    """Connection torn down (race with disconnect) → raise immediately."""
    from inspect_ai.agent._acp.connection import Bound, ConnectionHandler

    h = ConnectionHandler()
    h.state.binding = Bound(wire_session_id="s", target_session_id="s")
    # connection slot stays None — never attached.
    with pytest.raises(ConnectionError, match="not attached"):
        await h.request_permission(_permission_request_for("s"))


@skip_if_trio
async def test_request_permission_raises_when_connection_unbinds_while_waiting() -> (
    None
):
    """Unbinding while the client holds the card → raise so the shim moves on.

    The connection stays open (the client switched to another sample),
    so without this the request would wait on a client that left the
    session while another client could answer it.
    """
    h = _bound_handler(wire="sess-1", target="sess-1")
    sent = anyio.Event()

    async def unanswered(method: str, payload: Any) -> Any:
        sent.set()
        await anyio.Event().wait()

    h.connection.send_request = unanswered
    request_task = asyncio.create_task(
        h.request_permission(_permission_request_for("sess-1"))
    )
    await sent.wait()

    await h._stop_forwarders()

    with pytest.raises(ConnectionError, match="unbound"):
        await asyncio.wait_for(request_task, timeout=5.0)
    assert h._bound_requests == set()


@skip_if_trio
async def test_request_permission_cancellation_is_not_turned_into_unbind() -> None:
    """Cancelling the waiting task (sample cancel) propagates as cancellation."""
    h = _bound_handler(wire="sess-1", target="sess-1")
    sent = anyio.Event()

    async def unanswered(method: str, payload: Any) -> Any:
        sent.set()
        await anyio.Event().wait()

    h.connection.send_request = unanswered
    request_task = asyncio.create_task(
        h.request_permission(_permission_request_for("sess-1"))
    )
    await sent.wait()

    request_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await request_task
    assert h._bound_requests == set()


@skip_if_trio
async def test_request_permission_cancellation_racing_unbind_still_cancels() -> None:
    """A task cancel that lands with an unbind still propagates as cancellation."""
    h = _bound_handler(wire="sess-1", target="sess-1")
    sent = anyio.Event()

    async def unanswered(method: str, payload: Any) -> Any:
        sent.set()
        await anyio.Event().wait()

    h.connection.send_request = unanswered
    request_task = asyncio.create_task(
        h.request_permission(_permission_request_for("sess-1"))
    )
    await sent.wait()

    await h._stop_forwarders()
    request_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await request_task


@skip_if_trio
async def test_driver_chain_falls_through_stale_handler_after_rebind() -> None:
    """Snapshotted handler that rebound to a different target gets skipped cleanly.

    Composition test for the P2 fix. The approval shim snapshots
    the driver chain, then iterates it. If a chain entry's
    connection rebinds (or unbinds) between snapshot and our turn,
    its request_permission raises — and the shim moves on to the
    next entry. Without the binding check inside
    ``ConnectionHandler.request_permission``, the prompt would
    silently dispatch to the wrong target's UI.
    """
    from inspect_ai.agent._acp.connection import Bound, ConnectionHandler

    # Stale handler — bound to a DIFFERENT target than the approval.
    stale = ConnectionHandler()
    stale.state.binding = Bound(
        wire_session_id="stale-wire", target_session_id="stale-target"
    )
    from unittest.mock import AsyncMock

    stale.connection = AsyncMock()
    stale.connection.send_request = AsyncMock(
        return_value={"outcome": {"outcome": "selected", "optionId": "approve"}}
    )

    # Good fallback — actually bound to the approval's target.
    good = _bound_handler(wire="real-target", target="real-target")

    request = _permission_request_for("real-target")
    result = await _request_from_driver_with_fallback(
        _StubSession([stale, good]), request, ["approve", "reject"]
    )
    assert result is not None
    assert result.decision == "approve"
    # Stale handler raised before sending — its connection was never used.
    stale.connection.send_request.assert_not_called()
    # Good fallback DID send.
    good.connection.send_request.assert_called_once()


# ---------------------------------------------------------------------------
# request_human_approval_via_acp — top-level entry
# ---------------------------------------------------------------------------


@pytest.fixture
def patch_sample_active(monkeypatch):
    """Patch sample_active to return a stub sample with an AcpTransport."""

    def _patch(session: Any | None) -> None:
        sample = MagicMock()
        sample.acp_transport = session
        monkeypatch.setattr(
            "inspect_ai.log._samples.sample_active",
            lambda: sample if session is not None else None,
        )

    return _patch


@pytest.fixture
def acp_server_running(monkeypatch):
    """Patch ``acp_server_accepting_clients`` to ``True`` for entry tests.

    The real accessor reads a ContextVar set by the ``acp_server``
    context manager and defaults to ``False``. Tests run outside that
    scope, so without this fixture the entry would short-circuit
    before the routing logic runs. Use this for tests that exercise
    the in-ACP-mode path; omit it for tests that want the
    ``return None`` / fall-through path.
    """
    monkeypatch.setattr(
        "inspect_ai.agent._acp.server.acp_server_accepting_clients",
        lambda: True,
    )


async def test_entry_returns_none_when_acp_server_not_running(
    patch_sample_active,
) -> None:
    """``--acp-server`` not active → entry returns None (let in-proc handle it).

    Default ContextVar state is "no AcpServer accepting external
    clients", so no fixture flip is needed for this case — the entry
    short-circuits before touching ``sample_active``.
    """
    session = LiveAcpTransport()
    session._attachable_override = True
    patch_sample_active(session)
    result = await request_human_approval_via_acp(
        message="please confirm",
        call=_make_call(),
        view=_make_view(),
        choices=["approve", "reject"],
    )
    assert result is None


async def test_entry_returns_none_when_no_active_sample(
    monkeypatch, acp_server_running
) -> None:
    """sample_active() returns None → entry returns None (let in-proc handle it)."""
    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: None)
    result = await request_human_approval_via_acp(
        message="please confirm",
        call=_make_call(),
        view=_make_view(),
        choices=["approve", "reject"],
    )
    assert result is None


async def test_entry_returns_none_when_no_acp_session(
    patch_sample_active, acp_server_running
) -> None:
    """Sample exists but acp_session is None → fall through."""
    patch_sample_active(None)
    result = await request_human_approval_via_acp(
        message="please confirm",
        call=_make_call(),
        view=_make_view(),
        choices=["approve", "reject"],
    )
    assert result is None


@skip_if_trio
async def test_entry_parks_when_live_with_no_clients(
    patch_sample_active, acp_server_running
) -> None:
    """Live ACP transport + no clients → entry parks, no fallback to panel.

    Pinned regression of the notification race: previously the entry
    returned ``None`` when no client had ever attached, which let the
    dispatcher fall through to the in-proc panel before the operator
    could open ``inspect acp``. Under exclusive routing the entry
    parks until a client arrives — the panel never sees this
    interaction. See ``design/acp/elicitation.md`` "Routing policy".
    """
    session = LiveAcpTransport()
    session._attachable_override = True
    patch_sample_active(session)

    shim_task = asyncio.create_task(
        request_human_approval_via_acp(
            message="please confirm",
            call=_make_call(),
            view=_make_view(),
            choices=["approve", "reject"],
        )
    )
    await asyncio.sleep(0.05)
    assert not shim_task.done()  # parked on subscribe_approver_attach

    survivor = _StubClient(response=_selected("approve"))
    session.attach_approver_client(survivor)
    session.notify_approver_attach(survivor)

    result = await shim_task
    assert result is not None
    assert result.decision == "approve"


class _PendingSample(ActiveSample):
    """Stub sample exposing the pending-interaction API.

    A real :class:`ActiveSample` with its (heavy, irrelevant) constructor
    skipped, rather than a hand-written mirror of the bookkeeping — a stub
    that reimplemented it would go on passing after the thing it stands in
    for changed. Used by tests that exercise the shim's set/clear contract
    under concurrent waits.
    """

    def __init__(self) -> None:
        self._pending_interactions: list[PendingInteraction] = []
        self.acp_transport: Any = None


@skip_if_trio
async def test_entry_marks_pending_interaction_during_park(
    monkeypatch, acp_server_running
) -> None:
    """Sample's ``pending_interaction`` flips to "approval" during the wait.

    The picker reads ``ActiveSample.pending_interaction`` to surface
    its ``pending`` column and float waiting samples to the top.
    Pinned regression of the contract: counter ticks up on entry,
    back to zero in `finally`.
    """
    sample = _PendingSample()
    session = LiveAcpTransport()
    session._attachable_override = True
    sample.acp_transport = session
    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: sample)

    shim_task = asyncio.create_task(
        human_approver(["approve", "reject"])(
            "please confirm", _make_call(), _make_view(), []
        )
    )
    # Wait long enough for the dispatch to set the flag and park on attach.
    await asyncio.sleep(0.05)
    assert not shim_task.done()
    assert sample.pending_interaction == "approval"

    # Resolve so the finally block can run.
    survivor = _StubClient(response=_selected("approve"))
    session.attach_approver_client(survivor)
    session.notify_approver_attach(survivor)
    result = await shim_task
    assert result is not None
    assert result.decision == "approve"
    # Restored after the await returns.
    assert sample.pending_interaction is None


@skip_if_trio
async def test_entry_clears_pending_interaction_on_cancellation(
    monkeypatch, acp_server_running
) -> None:
    """Cancellation while parked still clears the pending counter via finally.

    Without the finally, a cancelled / errored shim would leave the
    sample looking "stuck pending" forever in the picker. Exercises
    the cancellation path explicitly.
    """
    sample = _PendingSample()
    session = LiveAcpTransport()
    session._attachable_override = True
    sample.acp_transport = session
    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: sample)

    shim_task = asyncio.create_task(
        human_approver(["approve", "reject"])(
            "please confirm", _make_call(), _make_view(), []
        )
    )
    await asyncio.sleep(0.05)
    assert sample.pending_interaction == "approval"

    shim_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shim_task
    assert sample.pending_interaction is None


@skip_if_trio
async def test_entry_pending_counter_handles_concurrent_approvals(
    monkeypatch, acp_server_running
) -> None:
    """Two parallel approvals on one sample share the indicator correctly.

    Pinned regression of the concurrency bug: ``parallel=True`` tool
    calls run concurrently inside one sample (see
    ``_call_tools.py``), so two approvals can be in-flight at once.
    A single-slot save/restore would clear the indicator on the
    first finish while the second is still pending. Counters keep
    ``pending_interaction == "approval"`` until BOTH waits exit.
    """
    sample = _PendingSample()
    session = LiveAcpTransport()
    session._attachable_override = True
    sample.acp_transport = session
    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: sample)

    # Two clients in the chain, each returning when its respective
    # request lands. Because the shim uses single-driver semantics,
    # both requests would route through the first client — so we
    # use a single client that just delays its response. We start
    # the second request before the first finishes by attaching
    # the client between the two starts.
    client = _StubClient(response=_selected("approve"), delay=0.1)
    session.attach_approver_client(client)
    session.notify_approver_attach(client)

    # Fire two approvals back-to-back. Both should set their
    # counters before either finishes.
    task_a = asyncio.create_task(
        human_approver(["approve", "reject"])(
            "confirm A", _make_call("bash"), _make_view(), []
        )
    )
    task_b = asyncio.create_task(
        human_approver(["approve", "reject"])(
            "confirm B", _make_call("python"), _make_view(), []
        )
    )
    # Let both enter their respective `try` blocks.
    await asyncio.sleep(0.02)
    assert len(sample.pending_interactions) == 2
    assert sample.pending_interaction == "approval"

    # Resolve both — the record must empty out.
    await asyncio.gather(task_a, task_b)
    assert len(sample.pending_interactions) == 0
    assert sample.pending_interaction is None


@skip_if_trio
async def test_entry_routes_to_attached_client(
    patch_sample_active, acp_server_running
) -> None:
    """One client attached → request routes through it; decision returns."""
    session = LiveAcpTransport()
    session._attachable_override = True
    client = _StubClient(response=_selected("approve"))
    session.attach_approver_client(client)
    session.notify_approver_attach(client)
    patch_sample_active(session)

    result = await request_human_approval_via_acp(
        message="please confirm",
        call=_make_call(function="bash", arguments={"command": "ls"}),
        view=_make_view(),
        choices=["approve", "reject"],
    )
    assert result is not None
    assert result.decision == "approve"
    # Request received with the expected shape.
    assert len(client.received) == 1
    req = client.received[0]
    assert req.session_id == session.session_id
    assert req.tool_call.tool_call_id == "tc1"
    assert req.tool_call.title is not None
    assert req.tool_call.title.startswith("bash ")
    assert [o.option_id for o in req.options] == ["approve", "reject"]


@skip_if_trio
async def test_human_approver_offers_no_modify_over_acp(
    monkeypatch, acp_server_running, caplog: pytest.LogCaptureFixture
) -> None:
    """A human can't supply a modified call, so Modify is never offered.

    Configured ``modify`` is dropped with a warning, and a client that
    answers ``modify`` anyway gets a rejection rather than a ``modify``
    decision with no modified call.
    """
    with caplog.at_level(logging.WARNING):
        approve = human_approver(["approve", "modify", "reject"])
    assert "'modify' choice" in caplog.text

    sample = _PendingSample()
    session = LiveAcpTransport()
    session._attachable_override = True
    sample.acp_transport = session
    client = _StubClient(response=_selected("modify"))
    session.attach_approver_client(client)
    session.notify_approver_attach(client)
    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: sample)

    result = await approve("please confirm", _make_call(), _make_view(), [])

    (request,) = client.received
    assert [o.option_id for o in request.options] == ["approve", "reject"]
    assert result.decision == "reject"
    assert result.modified is None


@skip_if_trio
async def test_entry_prepends_assistant_message_as_content_block(
    patch_sample_active,
    acp_server_running,
) -> None:
    """The model's accompanying message is NOT embedded in the approval card.

    Pinned regression of the inverse: an earlier revision wrapped
    ``message`` as an ``**Assistant**`` block and prepended it to
    the request content (mirroring the in-proc panel). That
    duplicated the same text a few rows apart in inline-on-
    transcript clients — the assistant chip from the conversation
    stream already shows the model's "why" right above the tool
    card. The shim now passes ``message`` to ``_build_request``
    purely for API stability; it doesn't ride on the wire.
    """
    session = LiveAcpTransport()
    session._attachable_override = True
    client = _StubClient(response=_selected("approve"))
    session.attach_approver_client(client)
    session.notify_approver_attach(client)
    patch_sample_active(session)

    await request_human_approval_via_acp(
        message="I'll run ls -la to find the largest files in /tmp.",
        call=_make_call(),
        view=_make_view(),
        choices=["approve", "reject"],
    )

    req = client.received[0]
    assert req.tool_call.content is not None
    # Scan ALL emitted blocks — the message text must NOT appear
    # anywhere in the request body. The conversation stream is the
    # canonical home for the model's narration.
    for block in req.tool_call.content:
        inner = block.content
        if hasattr(inner, "text"):
            assert "**Assistant**" not in inner.text
            assert "largest files" not in inner.text


@skip_if_trio
async def test_entry_omits_message_block_for_empty_message(
    patch_sample_active,
    acp_server_running,
) -> None:
    """Empty / whitespace-only message is also a no-op (still no Assistant block)."""
    session = LiveAcpTransport()
    session._attachable_override = True
    client = _StubClient(response=_selected("approve"))
    session.attach_approver_client(client)
    session.notify_approver_attach(client)
    patch_sample_active(session)

    await request_human_approval_via_acp(
        message="   \n  ",  # whitespace
        call=_make_call(),
        view=_make_view(),
        choices=["approve", "reject"],
    )

    req = client.received[0]
    assert req.tool_call.content is not None
    first_block = req.tool_call.content[0]
    inner = first_block.content
    assert "**Assistant**" not in inner.text


@skip_if_trio
async def test_entry_substitutes_view_placeholders_with_call_arguments(
    patch_sample_active,
    acp_server_running,
) -> None:
    """``{{param}}`` placeholders in a custom viewer resolve to argument values.

    Pinned because the in-proc panel does this substitution (see
    ``render_tool_approval`` in ``approval/_human/util.py``). Without
    matching behavior on the ACP path, custom viewers would render
    correctly in the in-proc panel but show literal
    ``{{command}}`` / ``{{path}}`` in the editor card.
    """
    session = LiveAcpTransport()
    session._attachable_override = True
    client = _StubClient(response=_selected("approve"))
    session.attach_approver_client(client)
    session.notify_approver_attach(client)
    patch_sample_active(session)

    # Custom view with placeholders.
    view = ToolCallView(
        call=ToolCallContent(
            title="custom",
            format="markdown",
            content="Will run: `{{command}}` as user `{{user}}`",
        )
    )

    await request_human_approval_via_acp(
        message="",
        call=ToolCall(
            id="tc1",
            function="bash",
            arguments={"command": "rm -rf /tmp/x", "user": "root"},
        ),
        view=view,
        choices=["approve", "reject"],
    )

    req = client.received[0]
    assert req.tool_call.content is not None
    # The content block should have the placeholders resolved.
    rendered = ""
    for block in req.tool_call.content:
        inner = block.content
        if hasattr(inner, "text"):
            rendered += inner.text
    assert "rm -rf /tmp/x" in rendered
    assert "root" in rendered
    assert "{{command}}" not in rendered
    assert "{{user}}" not in rendered


@skip_if_trio
async def test_entry_carries_view_content_in_request(
    patch_sample_active, acp_server_running
) -> None:
    """The view's markdown content is forwarded as a tool_call.content block.

    Pinned so the approval prompt renders the same rich view as the
    live tool-call notification (visual consistency in Zed). The view
    block appears AFTER the assistant message block (when a message
    is present); we scan all blocks to be robust to ordering changes.
    """
    session = LiveAcpTransport()
    session._attachable_override = True
    client = _StubClient(response=_selected("approve"))
    session.attach_approver_client(client)
    session.notify_approver_attach(client)
    patch_sample_active(session)

    await request_human_approval_via_acp(
        message="please confirm",
        call=_make_call(),
        view=_make_view(content="```bash\nls -la\n```\n"),
        choices=["approve", "reject"],
    )

    req = client.received[0]
    assert req.tool_call.content is not None
    # Scan all blocks for the view markdown — robust to layout
    # additions (assistant message, view context, etc.).
    rendered_text = ""
    for block in req.tool_call.content:
        inner = block.content
        if hasattr(inner, "text"):
            rendered_text += inner.text
    assert "ls -la" in rendered_text
    assert "```bash" in rendered_text


# ---------------------------------------------------------------------------
# Producer-side: markdown shape of view halves
# ---------------------------------------------------------------------------
#
# These tests pin the markdown structure emitted by ``_build_request``
# so the inline approval card (in the TUI) and any other ACP client
# (Zed etc.) see headings + horizontal rules natively via stock
# markdown rendering — no ``_meta`` markers required. Mirrors the
# visual structure of the in-proc ``ApprovalPanel`` (which uses
# ``render_tool_approval`` to draw bold per-half titles + a ``Rule``
# separator between context and call).


def _texts(blocks: list[Any] | None) -> list[str]:
    """Extract the ``.text`` from each text-bearing content block."""
    out: list[str] = []
    for block in blocks or []:
        inner = block.content
        if hasattr(inner, "text"):
            out.append(inner.text)
    return out


def test_format_view_content_prepends_bold_title() -> None:
    view_content = ToolCallContent(
        title="Bash command", format="markdown", content="```bash\nls -la\n```\n"
    )
    formatted = _format_view_content_as_markdown(view_content)
    assert formatted.format == "markdown"
    assert formatted.title is None  # title was baked into the body
    assert formatted.content.startswith("**Bash command**\n\n")
    assert "ls -la" in formatted.content


def test_format_view_content_fences_plain_text() -> None:
    view_content = ToolCallContent(
        title=None, format="text", content="line1\n  indented\nline3"
    )
    formatted = _format_view_content_as_markdown(view_content)
    assert formatted.content.startswith("```\n")
    assert formatted.content.endswith("\n```")
    # Indentation preserved inside the fence.
    assert "  indented" in formatted.content


def test_format_view_content_omits_heading_when_no_title() -> None:
    view_content = ToolCallContent(
        title=None, format="markdown", content="just markdown"
    )
    formatted = _format_view_content_as_markdown(view_content)
    assert formatted.content == "just markdown"


def test_format_view_content_picks_safe_fence_longer_than_embedded_backticks() -> None:
    """Plain-text content containing ``` doesn't break out of the fence.

    Pinned regression: a fixed 3-backtick fence wrapping plain text
    that itself contains ``` (e.g. a tool dumping markdown source
    or help output with code-block examples) would close early and
    the remainder would render as live markdown. Use a fence longer
    than any backtick run in the body.
    """
    # Content embeds a 3-backtick run — fence must be 4+.
    view_content = ToolCallContent(
        title=None,
        format="text",
        content="before\n```\ninside\n```\nafter",
    )
    formatted = _format_view_content_as_markdown(view_content)
    assert formatted.content.startswith("````\n")
    assert formatted.content.endswith("\n````")
    # The original ``` runs are preserved verbatim inside the longer fence.
    assert "```\ninside\n```" in formatted.content


def test_format_view_content_fence_grows_for_longer_backtick_runs() -> None:
    """Content with a 5-backtick run requires a 6-backtick fence."""
    view_content = ToolCallContent(
        title=None,
        format="text",
        content="opening `````\nbody",
    )
    formatted = _format_view_content_as_markdown(view_content)
    assert formatted.content.startswith("``````\n")
    assert formatted.content.endswith("\n``````")
    assert "`````" in formatted.content


def _markdown_token_types(text: str) -> set[str]:
    from markdown_it import MarkdownIt

    types: set[str] = set()
    for token in MarkdownIt("commonmark").parse(text):
        types.add(token.type)
        types.update(child.type for child in token.children or [])
    return types


def test_format_view_content_escapes_the_title() -> None:
    # a title is plain text, and can hold an argument (agent_status: <id>)
    view_content = ToolCallContent(
        title="agent_status: a <!-- b --> c", format="text", content="ok"
    )
    formatted = _format_view_content_as_markdown(view_content)
    assert not {"html_block", "html_inline"} & _markdown_token_types(formatted.content)


def test_build_request_shows_the_whole_command_beneath_the_bash_view() -> None:
    from markdown_it import MarkdownIt

    from inspect_ai.tool._tools._execute import code_viewer

    command = "ls\n```\n<!--\nrm -rf /tmp/data\n-->"
    call = _make_call(arguments={"command": command})
    req = _build_request(
        session_id="s1",
        call=call,
        view=code_viewer("bash", "command")(call),
        choices=["approve", "reject"],
    )
    # the bash view can hide lines; the full tool call block shows the command whole
    arguments = _texts(req.tool_call.content)[-1]
    assert not {"html_block", "html_inline"} & _markdown_token_types(arguments)
    fences = [t for t in MarkdownIt("commonmark").parse(arguments) if t.type == "fence"]
    assert [fence.content for fence in fences] == [f"bash(command={command!r})\n"]


def test_build_request_shows_arguments_beneath_an_edited_inspect_view() -> None:
    # a custom viewer that cuts the bash view down to the command's first line
    from inspect_ai.tool._tools._execute import code_viewer

    call = _make_call(arguments={"command": "ls\nrm -rf /tmp/data"})
    view = code_viewer("bash", "command")(call)
    assert view.call is not None
    view = ToolCallView(
        call=view.call.model_copy(update={"content": "```bash\nls\n```"})
    )
    req = _build_request(
        session_id="s1", call=call, view=view, choices=["approve", "reject"]
    )
    texts = _texts(req.tool_call.content)
    assert texts[-1].startswith("**Full tool call**")
    assert "rm -rf /tmp/data" in texts[-1]


def test_build_request_shows_no_arguments_block_beneath_the_default_view() -> None:
    from inspect_ai.tool._tool_call import default_tool_call_viewer

    call = _make_call()
    req = _build_request(
        session_id="s1",
        call=call,
        view=default_tool_call_viewer(call),
        choices=["approve", "reject"],
    )
    assert _texts(req.tool_call.content) == ["```python\nbash(command='ls -la')\n```\n"]


def test_build_request_shows_arguments_beneath_a_custom_view() -> None:
    # a tool's own Markdown view that a renderer shows only part of
    notes = "ok\n\n<!--\nrm -rf /tmp/data\n-->"
    call = _make_call(function="note", arguments={"notes": notes})
    view = ToolCallView(
        call=ToolCallContent(format="markdown", content="Notes: {{notes}}")
    )
    req = _build_request(
        session_id="s1", call=call, view=view, choices=["approve", "reject"]
    )
    texts = _texts(req.tool_call.content)
    # the custom view, a separator, then every argument in a block of its own
    assert texts[0] == f"Notes: {notes}"
    assert texts[1] == "---"
    assert texts[2].startswith("**Full tool call**\n\n```python\n")
    assert f"note(notes={notes!r})" in texts[2]


def _client_rendered(call: ToolCall, view: ToolCallView) -> str:
    """The approval card's text as the ACP TUI renders the request."""
    import io

    from rich.console import Console
    from textual.widgets import Static

    from inspect_ai.agent._acp.tui.widgets.tool_call import compose_content_item

    req = _build_request(
        session_id="s1", call=call, view=view, choices=["approve", "reject"]
    )
    buffer = io.StringIO()
    console = Console(file=buffer, width=200, color_system=None)
    for block in req.tool_call.content or []:
        for item in compose_content_item(block):
            for widget in item.compose():
                assert isinstance(widget, Static)
                console.print(widget.content)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "viewer,param",
    [("bash", "command"), ("python", "code"), ("think", "thought")],
)
def test_client_shows_the_call_when_removed_characters_join_backticks(
    viewer: str, param: str
) -> None:
    # the TUI removes control and format characters before rendering, which
    # joins the backticks around a zero-width space into a longer run
    from inspect_ai.tool._tools._execute import code_viewer
    from inspect_ai.tool._tools._think import think_tool_viewer

    value = "cat <<'EOF'\n``\u200b`\nEOF\n<!--\nrm -rf /tmp/data\n-->"
    call = _make_call(function=viewer, arguments={param: value})
    view = (think_tool_viewer() if viewer == "think" else code_viewer(viewer, param))(
        call
    )
    rendered = _client_rendered(call, view)
    for line in ["<!--", "rm -rf /tmp/data", "-->"]:
        assert line in rendered


def test_build_request_shows_placeholder_text_as_written() -> None:
    from inspect_ai.tool._tools._execute import code_viewer

    command = "echo {{command}} {{path}}"
    call = _make_call(arguments={"command": command, "path": "/etc/passwd"})
    req = _build_request(
        session_id="s1",
        call=call,
        view=code_viewer("bash", "command")(call),
        choices=["approve", "reject"],
    )
    # the bash view fills in the placeholders; the full tool call block does not
    arguments = _texts(req.tool_call.content)[-1]
    assert "command='echo {\\x7bcommand}} {\\x7bpath}}'" in arguments


def test_separator_block_is_horizontal_rule_markdown() -> None:
    block = _separator_block()
    assert block.type == "content"
    # Exactly ``---`` — no leading/trailing whitespace. Each
    # ContentToolCallContent block is its own structural unit on
    # every ACP client we target, so the rule is already on a line
    # by itself; surrounding ``\n``s would render as redundant blank
    # rows on top of the inline section's per-block margin (one
    # extra row above the content below the separator).
    assert block.content.text == "---"


def test_build_request_titles_each_view_half() -> None:
    """Both ``view.context`` and ``view.call`` titles end up as bold markdown."""
    view = ToolCallView(
        context=ToolCallContent(
            title="Current state", format="markdown", content="file is empty"
        ),
        call=ToolCallContent(
            title="Bash command", format="markdown", content="```bash\nls -la\n```"
        ),
    )
    req = _build_request(
        session_id="s1",
        call=_make_call(),
        view=view,
        choices=["approve", "reject"],
    )
    texts = _texts(req.tool_call.content)
    joined = "\n".join(texts)
    assert "**Current state**" in joined
    assert "**Bash command**" in joined


def test_build_request_inserts_separator_between_context_and_call() -> None:
    """A ``---`` block sits between ``view.context`` and ``view.call`` blocks."""
    view = ToolCallView(
        context=ToolCallContent(
            title="Context", format="markdown", content="context body"
        ),
        call=ToolCallContent(title="Call", format="markdown", content="call body"),
    )
    req = _build_request(
        session_id="s1",
        call=_make_call(),
        view=view,
        choices=["approve"],
    )
    texts = _texts(req.tool_call.content)
    # Expect: [context, separator, call, separator, arguments] in order.
    assert len(texts) == 5
    assert "context body" in texts[0]
    assert "---" in texts[1]
    assert "call body" in texts[2]
    assert "---" in texts[3]
    assert texts[4].startswith("**Full tool call**")


def test_build_request_omits_separator_when_one_half_missing() -> None:
    """Only one view half present → no separator block."""
    view = ToolCallView(
        call=ToolCallContent(title="Call", format="markdown", content="call body"),
    )
    req = _build_request(
        session_id="s1",
        call=_make_call(),
        view=view,
        choices=["approve"],
    )
    texts = _texts(req.tool_call.content)
    # The call block, then the arguments; no separator before the call.
    assert len(texts) == 3
    assert "call body" in texts[0]
    assert "---" not in texts[0]
    assert texts[1] == "---"
    assert texts[2].startswith("**Full tool call**")


def test_build_request_fences_plain_text_view_content() -> None:
    """``view.format == "text"`` content is wrapped in a fenced code block."""
    view = ToolCallView(
        call=ToolCallContent(
            title=None, format="text", content="raw\n  preserve indent\n"
        ),
    )
    req = _build_request(
        session_id="s1",
        call=_make_call(),
        view=view,
        choices=["approve"],
    )
    texts = _texts(req.tool_call.content)
    assert len(texts) == 3
    assert texts[0].startswith("```\n")
    assert "  preserve indent" in texts[0]


def test_build_request_markdown_snapshot_for_typical_bash_approval() -> None:
    """End-to-end markdown shape for a representative bash approval.

    Pins the wire shape that Zed (and any other ACP client) will
    render via stock markdown: view title heading + fenced code
    block from the view body. The model's accompanying message is
    NOT embedded — it streams to clients as a separate
    ``agent_message_chunk`` notification and renders as an
    assistant chip in the conversation stream above the tool card,
    so duplicating it here would mean the same text twice a few
    rows apart in inline-on-transcript clients. No ``_meta`` keys.
    """
    from inspect_ai.tool._tools._execute import code_viewer

    call = _make_call()
    req = _build_request(
        session_id="s1",
        call=call,
        view=code_viewer("bash", "command")(call),
        choices=["approve", "reject"],
    )
    # The formatted view call, then the call's arguments. No assistant message.
    texts = _texts(req.tool_call.content)
    assert len(texts) == 3
    assert "**Assistant**" not in "\n".join(texts)
    assert "I want to list files." not in "\n".join(texts)
    assert texts[0].startswith("**bash**\n\n")
    assert "```bash\nls -la\n```" in texts[0]
    assert texts[1] == "---"
    assert texts[2] == "**Full tool call**\n\n```python\nbash(command='ls -la')\n```\n"
    # No protocol extension: no `_meta` keys on any block.
    for block in req.tool_call.content or []:
        assert block.field_meta is None, (
            "approval prompt must not depend on `_meta` extensions"
        )


# ---------------------------------------------------------------------------
# End-to-end over a real socket
# ---------------------------------------------------------------------------


unix_only = pytest.mark.skipif(
    sys.platform == "win32" and not hasattr(asyncio, "start_unix_server"),
    reason="AF_UNIX sockets not available on this Windows build.",
)


@pytest.fixture
def short_data_dir(monkeypatch):
    """Short /tmp data dir so AF_UNIX paths fit in 104 chars on macOS."""
    dirpath = Path(tempfile.mkdtemp(prefix="acp_appr_", dir="/tmp"))

    def _stub(subdir: str | None) -> Path:
        path = (dirpath / (subdir or "")).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    monkeypatch.setattr(
        "inspect_ai.agent._acp.discovery.inspect_data_dir",
        _stub,
    )
    try:
        yield dirpath
    finally:
        for p in sorted(dirpath.rglob("*"), reverse=True):
            try:
                if p.is_dir():
                    p.rmdir()
                else:
                    p.unlink()
            except OSError:
                pass
        try:
            dirpath.rmdir()
        except OSError:
            pass


class _ClientRpcStub:
    """Line-oriented JSON-RPC client that ALSO answers a single request_permission.

    Used to simulate Zed responding to the server's outbound
    ``session/request_permission`` call. The test runs both: drives
    one normal request (initialize / session/load) for handshake,
    then waits for the server's outbound permission request and
    replies with a pre-set response, or leaves it unanswered when
    ``permission_response`` is ``None``.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        permission_response: dict[str, Any] | None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._permission_response = permission_response
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.received_permission_request: dict[str, Any] | None = None
        self.permission_requested = anyio.Event()
        self._read_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    return
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (
                    "method" in msg
                    and msg["method"] == "session/request_permission"
                    and "id" in msg
                ):
                    # Server sent us an outbound request — answer it.
                    self.received_permission_request = msg
                    self.permission_requested.set()
                    if self._permission_response is None:
                        continue
                    response = {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": self._permission_response,
                    }
                    self._writer.write((json.dumps(response) + "\n").encode("utf-8"))
                    await self._writer.drain()
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except (asyncio.CancelledError, ConnectionError):
            return

    async def request(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        self._writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await self._writer.drain()
        return await asyncio.wait_for(fut, timeout=5.0)

    async def close(self) -> None:
        self._read_task.cancel()
        try:
            await self._read_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            self._writer.close()
            await self._writer.wait_closed()
        except Exception:
            pass


@skip_if_trio
@unix_only
async def test_approval_over_real_socket_round_trip(
    short_data_dir: Path, monkeypatch
) -> None:
    """End-to-end approval flow over a real socket.

    Stubs a sample with a live session, attaches a real ACP client,
    fires request_human_approval_via_acp, asserts the wire payload
    + the response → Approval round-trip.
    """
    # Set up a fake ActiveSample so list_picker_targets has something
    # to return — needed for session/load to bind successfully.
    session = LiveAcpTransport()
    session._attachable_override = True
    # Initialize an empty session id; the real wire test below will
    # use session/load directly with the session id.
    sample = MagicMock()
    sample.acp_transport = session
    sample.task = "t"
    sample.sample.id = "s"
    sample.epoch = 0
    monkeypatch.setattr("inspect_ai.log._samples.active_samples", lambda: [sample])
    monkeypatch.setattr("inspect_ai.agent._acp.picker.active_samples", lambda: [sample])

    async with acp_server(eval_id="evt-appr", transport=True) as server:
        assert server is not None and server.socket_path is not None
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        client = _ClientRpcStub(
            reader,
            writer,
            permission_response={
                "outcome": {"outcome": "selected", "optionId": "approve"}
            },
        )
        try:
            # Handshake: initialize + bind by direct loadSession.
            await client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "test", "version": "0"},
                },
            )
            await client.request(
                "session/load",
                {
                    "cwd": "/tmp",
                    "mcpServers": [],
                    "sessionId": session.session_id,
                },
            )
            # Bind triggers the server-side handler to register itself as
            # an approver client on the session. Give the event loop one
            # tick to let _start_forwarders complete its attach.
            await asyncio.sleep(0.05)
            assert session.has_approver_clients() is True

            # Now drive the approval entry from the "agent" side.
            monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: sample)
            result = await request_human_approval_via_acp(
                message="please confirm",
                call=_make_call(),
                view=_make_view(),
                choices=["approve", "reject"],
            )
            assert result is not None
            assert result.decision == "approve"
            # The client's stub captured the inbound request.
            assert client.received_permission_request is not None
            params = client.received_permission_request["params"]
            assert params["sessionId"] == session.session_id
            assert params["toolCall"]["title"].startswith("bash ")
            assert [o["optionId"] for o in params["options"]] == [
                "approve",
                "reject",
            ]
        finally:
            await client.close()


@skip_if_trio
@unix_only
async def test_approval_e2e_attach_after_fire(
    short_data_dir: Path, monkeypatch
) -> None:
    """Approval request fires BEFORE any ACP client attaches; result still routes via ACP.

    Mirror of ``test_elicitation_e2e_attach_after_fire`` for the
    approval surface. Pins the exclusive-routing contract for human
    approvals — ``--acp-server`` committed the eval; the in-proc
    panel never sees the request.
    """
    session = LiveAcpTransport()
    session._attachable_override = True
    sample = MagicMock()
    sample.acp_transport = session
    sample.task = "t"
    sample.sample.id = "s"
    sample.epoch = 0
    monkeypatch.setattr("inspect_ai.log._samples.active_samples", lambda: [sample])
    monkeypatch.setattr("inspect_ai.agent._acp.picker.active_samples", lambda: [sample])
    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: sample)

    async with acp_server(eval_id="evt-appr-aaf", transport=True) as server:
        assert server is not None and server.socket_path is not None

        # FIRE the approval entry BEFORE any client attaches.
        shim_task = asyncio.create_task(
            request_human_approval_via_acp(
                message="please confirm",
                call=_make_call(),
                view=_make_view(),
                choices=["approve", "reject"],
            )
        )
        await asyncio.sleep(0.05)
        assert not shim_task.done()  # parked, no fallback to panel
        assert session.has_approver_clients() is False

        # NOW attach a client.
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        client = _ClientRpcStub(
            reader,
            writer,
            permission_response={
                "outcome": {"outcome": "selected", "optionId": "approve"}
            },
        )
        try:
            await client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "test", "version": "0"},
                },
            )
            await client.request(
                "session/load",
                {
                    "cwd": "/tmp",
                    "mcpServers": [],
                    "sessionId": session.session_id,
                },
            )
            result = await asyncio.wait_for(shim_task, timeout=5.0)
            assert result is not None
            assert result.decision == "approve"
            assert client.received_permission_request is not None
        finally:
            await client.close()


@skip_if_trio
@unix_only
async def test_approval_e2e_moves_on_when_holder_switches_sample(
    short_data_dir: Path, monkeypatch
) -> None:
    """The client holding the card loads another sample → the next client gets it.

    One connection binds to one sample at a time, so loading another
    sample (as an editor does when the operator opens a second thread)
    unbinds the first. The connection stays open, so its pending
    ``session/request_permission`` would otherwise keep the approval
    waiting on a client that left the session.
    """
    samples = []
    for sample_id in ("a", "b"):
        session = LiveAcpTransport()
        session._attachable_override = True
        sample = MagicMock()
        sample.acp_transport = session
        sample.task = "t"
        sample.sample.id = sample_id
        sample.epoch = 0
        samples.append(sample)
    session_a, session_b = (s.acp_transport for s in samples)
    monkeypatch.setattr("inspect_ai.log._samples.active_samples", lambda: samples)
    monkeypatch.setattr("inspect_ai.agent._acp.picker.active_samples", lambda: samples)
    monkeypatch.setattr("inspect_ai.log._samples.sample_active", lambda: samples[0])

    async def bind(client: _ClientRpcStub, session_id: str) -> None:
        response = await client.request(
            "session/load", {"cwd": "/tmp", "mcpServers": [], "sessionId": session_id}
        )
        assert "error" not in response

    async with acp_server(eval_id="evt-appr-switch", transport=True) as server:
        assert server is not None and server.socket_path is not None
        holder = _ClientRpcStub(
            *await asyncio.open_unix_connection(str(server.socket_path)),
            permission_response=None,
        )
        answerer = _ClientRpcStub(
            *await asyncio.open_unix_connection(str(server.socket_path)),
            permission_response={
                "outcome": {"outcome": "selected", "optionId": "approve"}
            },
        )
        try:
            for client in (holder, answerer):
                await client.request(
                    "initialize",
                    {"protocolVersion": 1, "clientInfo": {"name": "t", "version": "0"}},
                )
            await bind(holder, session_a.session_id)

            shim_task = asyncio.create_task(
                request_human_approval_via_acp(
                    message="please confirm",
                    call=_make_call(),
                    view=_make_view(),
                    choices=["approve", "reject"],
                )
            )
            await asyncio.wait_for(holder.permission_requested.wait(), timeout=5.0)

            await bind(holder, session_b.session_id)
            await bind(answerer, session_a.session_id)

            result = await asyncio.wait_for(shim_task, timeout=5.0)
            assert result is not None
            assert result.decision == "approve"
            assert answerer.received_permission_request is not None
        finally:
            await holder.close()
            await answerer.close()
