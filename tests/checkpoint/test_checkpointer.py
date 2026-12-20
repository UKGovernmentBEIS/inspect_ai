"""Policy + outer-facade tests for the checkpointer.

The policy tests drive ``_CheckpointerSetup`` directly with prepared dirs
and call its methods without going through the public facade.
Outer-facade tests cover dispatch, sample-identity validation, and
ContextVar wiring (the public ``checkpointer`` is what registers the
active session).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import anyio
import pytest
from pydantic import JsonValue
from test_helpers.checkpoint import RecordingCheckpointer
from test_helpers.transcript import FakeTranscriptHistoryProvider, make_model_event

from inspect_ai._util.content import ContentImage, ContentText
from inspect_ai.agent import AgentState
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.event._checkpoint import CheckpointEvent
from inspect_ai.event._event import Event
from inspect_ai.event._info import InfoEvent
from inspect_ai.event._model import ModelEvent
from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
from inspect_ai.event._tool import ToolEvent
from inspect_ai.log import Transcript, expand_events
from inspect_ai.log._transcript import init_transcript
from inspect_ai.log._transcript_store import TranscriptEventStore
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model_call import ModelCall
from inspect_ai.model._model_output import ModelOutput
from inspect_ai.util import Limit, current_checkpointer
from inspect_ai.util._checkpoint import (
    Manual,
    TimeInterval,
    TokenInterval,
    TurnInterval,
    checkpointer,
)
from inspect_ai.util._checkpoint._layout.schemas import Checkpoint, SnapshotDetails
from inspect_ai.util._checkpoint._layout.staging_dir import ensure_sample_staging_dir
from inspect_ai.util._checkpoint._restore_scope import remove_existing_symlinks_command
from inspect_ai.util._checkpoint._triggers import CheckpointTriggerKind
from inspect_ai.util._checkpoint.checkpointer import Checkpointer, ResumeCheckpoint
from inspect_ai.util._checkpoint.checkpointer_factory import (
    cleanup_checkpointer_staging,
)
from inspect_ai.util._checkpoint.checkpointer_impl import (
    CheckpointFailureLimitExceeded,
    _CheckpointerSetup,
    _EnteredCheckpointer,
    _scan_next_checkpoint_id,
    _snapshot_info,
)
from inspect_ai.util._checkpoint.checkpointer_noop import _NoopCheckpointer
from inspect_ai.util._checkpoint.config import (
    ResolvedCheckpointConfig,
    SandboxSnapshotConfig,
)
from inspect_ai.util._checkpoint.hydrate import HydrationResult, _HostHydrationResult
from inspect_ai.util._checkpoint.report import ResumeReport
from inspect_ai.util._checkpoint.sandbox_paths import SandboxBackupPaths
from inspect_ai.util._restic import ResticBackupSummary
from inspect_ai.util._sandbox._privileged import pinned_command, pinned_shell_command
from inspect_ai.util._store import Store
from inspect_ai.util._subprocess import ExecResult


def _write_transcript_files(store: TranscriptEventStore, work_dir: Path) -> None:
    store.write_transcript_files(
        events_path=work_dir / "events.json",
        events_data_path=work_dir / "events_data.json",
        attachments_path=work_dir / "attachments.json",
    )


def _fake_summary(checkpoint_id: int) -> ResticBackupSummary:
    return ResticBackupSummary(
        message_type="summary",
        files_new=0,
        files_changed=0,
        files_unmodified=0,
        dirs_new=0,
        dirs_changed=0,
        dirs_unmodified=0,
        data_blobs=0,
        tree_blobs=0,
        data_added=0,
        data_added_packed=0,
        total_files_processed=0,
        total_bytes_processed=0,
        backup_start="2026-01-01T00:00:00Z",  # type: ignore[arg-type]
        backup_end="2026-01-01T00:00:00Z",  # type: ignore[arg-type]
        total_duration=0.0,
        snapshot_id=f"{checkpoint_id:064x}",
    )


# === Policy tests against `_ActiveCheckpointer` directly ====================


@dataclass
class _Dirs:
    checkpoints: str
    """Sample checkpoints dir (destination)."""

    context: str
    """Context subdir inside the sample root — restic backup source."""

    events: list[object] = field(default_factory=list)
    """Live-collected transcript events from the fake transcript patched
    into `_patch_sample_runtime`. Tests that drive fires can inspect this
    to assert emit behavior (e.g. `CheckpointEvent`)."""


@contextmanager
def _patch_sample_runtime(events: list[object]) -> Iterator[None]:
    """Patch sample_state() and transcript() for tests that drive _fire."""
    from types import SimpleNamespace

    from inspect_ai.util._store import Store

    fake_state = SimpleNamespace(store=Store())
    fake_transcript = Transcript(bounded=False)
    fake_transcript._subscribe(events.append)
    with (
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.sample_state",
            return_value=fake_state,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
            return_value=fake_transcript,
        ),
    ):
        yield


@pytest.fixture
def dirs(tmp_path: Path) -> Iterator[_Dirs]:
    """Pre-create the per-sample dirs without going through the facade.

    For local-destination tests the sample root equals the sample
    checkpoints dir, so `context` lives under it as a peer of the
    `restic/` subdir.
    """
    checkpoints = tmp_path / "logs/test.checkpoints/s__0"
    context = checkpoints / "context"
    checkpoints.mkdir(parents=True)
    context.mkdir(parents=True)
    d = _Dirs(checkpoints=str(checkpoints), context=str(context))
    with _patch_sample_runtime(d.events):
        yield d


@pytest.fixture(autouse=True)
def _isolate_transcript() -> Iterator[None]:
    init_transcript(Transcript())
    yield
    init_transcript(Transcript())


class _CountingCheckpointer(_EnteredCheckpointer):
    """Counts fires on top of the real fire path; stubs out restic."""

    fire_count: int = 0

    async def _fire(
        self,
        trigger: CheckpointTriggerKind,
        *,
        metadata: dict[str, JsonValue] | None = None,
        final: bool = False,
    ) -> None:
        await super()._fire(trigger, metadata=metadata, final=final)
        self.fire_count += 1

    async def _backup_host(self, checkpoint_id: int) -> SnapshotDetails:
        return _snapshot_info(_fake_summary(checkpoint_id))


def _fake_hydration(
    sample_checkpoints_dir: str,
    context_dir: str,
    staging_dir: str | None = None,
) -> HydrationResult:
    # Local destination by default: sample root equals the sample
    # checkpoints dir and there is no staging dir. Pass `staging_dir`
    # for a remote destination, where the sample root is the staging dir.
    return HydrationResult(
        sample_checkpoints_dir=sample_checkpoints_dir,
        sample_staging_dir=staging_dir,
        sample_root=staging_dir or sample_checkpoints_dir,
        context_dir=context_dir,
        host_restic=Path("/fake/restic"),
        host_repo=f"{sample_checkpoints_dir}/restic/host",
        restic_password="test-pwd",
        host=_HostHydrationResult(),
    )


def _counting(config: ResolvedCheckpointConfig, dirs: _Dirs) -> _CountingCheckpointer:
    cp = _CountingCheckpointer(
        config=config,
        hydration=_fake_hydration(dirs.checkpoints, dirs.context),
        resume_checkpoint=None,
    )
    return cp


class _FlakyError(RuntimeError):
    """Sentinel raised by `_FlakyCheckpointer` to stand in for a fire failure."""


class _FlakyCheckpointer(_EnteredCheckpointer):
    """Drives the `_fire` wrapper with scripted per-attempt outcomes.

    Bypasses the real fire body so the `max_consecutive_failures`
    enforcement (counter, record, raise) is tested in isolation. Toggle
    ``should_fail`` between fires; each fire records its outcome.
    """

    should_fail: bool = False
    attempts: int = 0

    async def _fire_once(
        self,
        trigger: CheckpointTriggerKind,
        *,
        metadata: dict[str, JsonValue] | None = None,
        final: bool = False,
    ) -> None:
        self.attempts += 1
        if self.should_fail:
            raise _FlakyError("boom")


def _flaky(config: ResolvedCheckpointConfig, dirs: _Dirs) -> _FlakyCheckpointer:
    return _FlakyCheckpointer(
        config=config,
        hydration=_fake_hydration(dirs.checkpoints, dirs.context),
        resume_checkpoint=None,
    )


# --- turn-based -----------------------------------------------------------


async def test_turn_interval_fires_at_each_threshold(dirs: _Dirs) -> None:
    # First tick is informational (boundary before turn 1) — doesn't
    # count toward the threshold. With every=3, fires happen on ticks
    # 4, 7, 10 — capturing 3 turns each. 10 ticks → 3 fires.
    cp = _counting(ResolvedCheckpointConfig(trigger=TurnInterval(every=3)), dirs)
    for _ in range(10):
        await cp.tick()
    assert cp.fire_count == 3


async def test_turn_interval_resets_counter_on_fire(dirs: _Dirs) -> None:
    cp = _counting(ResolvedCheckpointConfig(trigger=TurnInterval(every=4)), dirs)
    # 4 ticks: first is informational, then 3 turns elapsed — no fire.
    for _ in range(4):
        await cp.tick()
    assert cp.fire_count == 0
    # 5th tick → 4 turns elapsed → fire.
    await cp.tick()
    assert cp.fire_count == 1
    # counter reset; next fire requires another 4 turns (= 4 more ticks
    # since the post-fire ticks all count).
    for _ in range(3):
        await cp.tick()
    assert cp.fire_count == 1
    await cp.tick()
    assert cp.fire_count == 2


# --- time-based -----------------------------------------------------------


async def test_time_interval_fires_when_elapsed_exceeds_threshold(dirs: _Dirs) -> None:
    """tick() advances the simulated clock; fires when delta ≥ interval."""
    fake_now = [1000.0]

    def clock() -> float:
        return fake_now[0]

    with patch("inspect_ai.util._checkpoint.checkpointer_impl.time.monotonic", clock):
        cp = _counting(
            ResolvedCheckpointConfig(trigger=TimeInterval(every=timedelta(seconds=10))),
            dirs,
        )
        # First tick anchors the clock; never fires.
        await cp.tick()
        assert cp.fire_count == 0

        fake_now[0] = 1004.0
        await cp.tick()
        assert cp.fire_count == 0

        fake_now[0] = 1010.0
        await cp.tick()
        assert cp.fire_count == 1

        # immediately again at t=1010 → does not fire (counter just reset)
        await cp.tick()
        assert cp.fire_count == 1

        fake_now[0] = 1025.0
        await cp.tick()
        assert cp.fire_count == 2


# --- token-based ----------------------------------------------------------


async def test_token_interval_fires_when_usage_crosses_threshold(
    dirs: _Dirs,
) -> None:
    """tick() reads sample_total_tokens; fires when delta ≥ every."""
    fake_tokens = [0]

    def tokens() -> int:
        return fake_tokens[0]

    with patch("inspect_ai.model._model.sample_total_tokens", tokens):
        cp = _counting(
            ResolvedCheckpointConfig(trigger=TokenInterval(every=1000)),
            dirs,
        )
        # First tick anchors reference at current total; never fires.
        fake_tokens[0] = 50
        await cp.tick()
        assert cp.fire_count == 0

        # Delta = 700 < 1000 → no fire.
        fake_tokens[0] = 750
        await cp.tick()
        assert cp.fire_count == 0

        # Delta = 1050 ≥ 1000 → fire, anchor resets to 1100.
        fake_tokens[0] = 1100
        await cp.tick()
        assert cp.fire_count == 1

        # Immediately again at 1100 → no fire (just anchored).
        await cp.tick()
        assert cp.fire_count == 1

        # Delta = 1000 ≥ 1000 → fire.
        fake_tokens[0] = 2100
        await cp.tick()
        assert cp.fire_count == 2


async def test_token_interval_first_tick_after_restore_not_full_interval(
    dirs: _Dirs,
) -> None:
    """Seeding _reference from the snapshot avoids delaying the first post-resume tick."""
    fake_tokens = [5000]

    def tokens() -> int:
        return fake_tokens[0]

    hydration = _fake_hydration(dirs.checkpoints, dirs.context)
    hydration.host.sample_runtime = {"token_interval_reference": 5000}

    with patch("inspect_ai.model._model.sample_total_tokens", tokens):
        cp = _CountingCheckpointer(
            config=ResolvedCheckpointConfig(trigger=TokenInterval(every=1000)),
            hydration=hydration,
            resume_checkpoint=None,
        )
        fake_tokens[0] = 5500
        await cp.tick()
        assert cp.fire_count == 0

        fake_tokens[0] = 6100
        await cp.tick()
        assert cp.fire_count == 1


# --- manual ---------------------------------------------------------------


async def test_manual_policy_tick_never_fires(dirs: _Dirs) -> None:
    cp = _counting(ResolvedCheckpointConfig(trigger=Manual()), dirs)
    for _ in range(50):
        await cp.tick()
    assert cp.fire_count == 0


async def test_checkpoint_method_fires(dirs: _Dirs) -> None:
    cp = _counting(ResolvedCheckpointConfig(trigger=Manual()), dirs)
    await cp.tick()
    await cp.checkpoint()
    await cp.checkpoint()
    assert cp.fire_count == 2


# --- CheckpointEvent emission ---------------------------------------------


async def test_fire_emits_checkpoint_event(dirs: _Dirs) -> None:
    """Successful fire appends a `CheckpointEvent` carrying the checkpoint."""
    from inspect_ai.event._checkpoint import CheckpointEvent

    cp = _counting(ResolvedCheckpointConfig(trigger=Manual()), dirs)
    await cp.tick()
    await cp.checkpoint()
    await cp.checkpoint()

    emitted = [e for e in dirs.events if isinstance(e, CheckpointEvent)]
    assert len(emitted) == 2

    first, second = emitted
    assert first.checkpoint_id == 1
    assert first.trigger == "manual"
    assert second.checkpoint_id == 2
    assert second.trigger == "manual"
    # Flattened checkpoint fields carry full per-repo info; with no real
    # restic the stub values from `_CountingCheckpointer._backup_host`
    # round-trip.
    assert first.host.snapshot_id == f"{1:064x}"


async def test_fire_includes_events_emitted_before_checkpointer_construction(
    dirs: _Dirs,
) -> None:
    preexisting = InfoEvent(data="before-checkpointer")
    # Fresh transcript, not the ambient `transcript()`: in a full-suite run
    # the shared ContextVar transcript holds leftover events from prior tests,
    # which would sort ahead of `preexisting` in the dumped events.json.
    active_transcript = Transcript(bounded=False)
    active_transcript._event(preexisting)

    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
        return_value=active_transcript,
    ):
        cp = _counting(ResolvedCheckpointConfig(trigger=Manual()), dirs)
        await cp.checkpoint()

    events = json.loads((Path(dirs.context) / "events.json").read_text())
    assert events[0]["uuid"] == preexisting.uuid
    assert events[0]["data"] == "before-checkpointer"


async def test_fire_reopens_checkpoint_span_after_failure(dirs: _Dirs) -> None:
    from inspect_ai.util._span import current_span_id

    cp = _counting(ResolvedCheckpointConfig(trigger=Manual()), dirs)

    async def fail_write_host_context(*_args: object) -> None:
        raise RuntimeError("write failed")

    async with cp.span_session():
        open_before = current_span_id()
        assert open_before is not None

        with patch.object(
            cp, "_write_host_context", side_effect=fail_write_host_context
        ):
            await cp.checkpoint()

        reopened = current_span_id()
        assert reopened is not None
        assert reopened != open_before
    assert current_span_id() is None


# --- hydrate: resume-state validation -------------------------------------


def _make_checkpoint(checkpoint_id: int) -> Checkpoint:
    return Checkpoint(
        checkpoint_id=checkpoint_id,
        trigger="turn",
        turn=checkpoint_id,
        created_at=datetime(2026, 5, 17, 18, 0, tzinfo=timezone.utc),
        duration_ms=10,
        size_bytes=100 + checkpoint_id,
        host=SnapshotDetails(
            snapshot_id=f"snap-{checkpoint_id}",
            size_bytes=100 + checkpoint_id,
            duration_ms=10,
        ),
        sandboxes={},
    )


def _write_checkpoint_files(sample_root: Path, count: int) -> None:
    sample_root.mkdir(parents=True, exist_ok=True)
    for checkpoint_id in range(1, count + 1):
        checkpoint = _make_checkpoint(checkpoint_id)
        (sample_root / f"ckpt-{checkpoint_id:05d}.json").write_text(
            checkpoint.model_dump_json()
        )


async def test_scan_next_checkpoint_id_reuses_torn_checkpoint_id(
    tmp_path: Path,
) -> None:
    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    (sample_root / "ckpt-00003.json").write_text("{")

    assert await _scan_next_checkpoint_id(str(sample_root)) == 3


def _checkpoint_resume_events(count: int) -> list[Event]:
    from inspect_ai.util._checkpoint.hydrate import _wrap_prior_run

    events: list[Event] = []
    for checkpoint_id in range(1, count + 1):
        span_id = f"checkpoint-{checkpoint_id}"
        events.extend(
            [
                SpanBeginEvent(
                    id=span_id,
                    name=f"checkpoint {checkpoint_id}",
                    type="checkpoint",
                ),
                InfoEvent(uuid=f"work-{checkpoint_id}", data=f"work {checkpoint_id}"),
                SpanEndEvent(id=span_id),
                CheckpointEvent.from_details(_make_checkpoint(checkpoint_id)),
            ]
        )
    return _wrap_prior_run(events, parent_span_id="current")


def _checkpoint_resume_events_with_failed_fires(
    count: int, failed_at: int, n_failures: int = 1
) -> list[Event]:
    """Like ``_checkpoint_resume_events``, but with failed-fire retry spans.

    Checkpoint ``failed_at`` is preceded by ``n_failures`` failed-fire retry
    spans: a ``checkpoint {failed_at}`` span_begin + interior work + span_end
    with NO ``CheckpointEvent`` — the on-disk fingerprint of a tolerated
    (non-fatal) capture failure that reopened the same-named span.
    """
    from inspect_ai.util._checkpoint.hydrate import _wrap_prior_run

    events: list[Event] = []
    for checkpoint_id in range(1, count + 1):
        if checkpoint_id == failed_at:
            for attempt in range(n_failures):
                fail_span_id = f"checkpoint-{checkpoint_id}-fail-{attempt}"
                events.extend(
                    [
                        SpanBeginEvent(
                            id=fail_span_id,
                            name=f"checkpoint {checkpoint_id}",
                            type="checkpoint",
                        ),
                        InfoEvent(
                            uuid=f"work-{checkpoint_id}-fail-{attempt}",
                            data=f"work {checkpoint_id} failed fire {attempt}",
                        ),
                        SpanEndEvent(id=fail_span_id),
                    ]
                )
        span_id = f"checkpoint-{checkpoint_id}"
        events.extend(
            [
                SpanBeginEvent(
                    id=span_id,
                    name=f"checkpoint {checkpoint_id}",
                    type="checkpoint",
                ),
                InfoEvent(uuid=f"work-{checkpoint_id}", data=f"work {checkpoint_id}"),
                SpanEndEvent(id=span_id),
                CheckpointEvent.from_details(_make_checkpoint(checkpoint_id)),
            ]
        )
    return _wrap_prior_run(events, parent_span_id="current")


def test_synthesize_trailing_checkpoint_event(tmp_path: Path) -> None:
    """Hydrate reconstructs the trailing CheckpointEvent from a checkpoint file."""
    from inspect_ai.util._checkpoint.hydrate import (
        _synthesize_trailing_checkpoint_event,
    )

    sample_dir = tmp_path / "1__0"
    sample_dir.mkdir()
    checkpoint = Checkpoint(
        checkpoint_id=7,
        trigger="turn",
        turn=42,
        created_at=datetime(2026, 5, 17, 18, 0, tzinfo=timezone.utc),
        duration_ms=123,
        size_bytes=456,
        host=SnapshotDetails(snapshot_id="abc", size_bytes=456, duration_ms=100),
        sandboxes={},
    )
    (sample_dir / "ckpt-00007.json").write_text(checkpoint.model_dump_json())

    event = _synthesize_trailing_checkpoint_event(str(sample_dir), 7)

    assert isinstance(event, CheckpointEvent)
    assert event.checkpoint_id == 7
    assert event.trigger == "turn"
    assert event.turn == 42
    assert event.host.snapshot_id == "abc"
    # Synthesized event's timestamp matches the checkpoint's original
    # creation time — indistinguishable from a live emit.
    assert event.timestamp == checkpoint.created_at


def _assert_spans_balanced(events: list[Event]) -> None:
    """Assert span_begin/span_end nest LIFO with nothing left open."""
    from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent

    stack: list[str] = []
    for e in events:
        if isinstance(e, SpanBeginEvent):
            stack.append(e.id)
        elif isinstance(e, SpanEndEvent):
            assert stack and stack[-1] == e.id, f"unbalanced span_end {e.id}"
            stack.pop()
    assert not stack, f"unclosed spans: {stack}"


def test_wrap_prior_run_reparents_existing_wraps_across_resumes() -> None:
    """A second resume keeps prior wraps as clean siblings under the current span.

    Models the cumulative buffer a second resume hydrates. Insertion
    order puts the seeded earlier ``prior_run`` wrap *first*, then the
    resumed session's own (still-open) structural ancestry, then a fresh
    unwrapped checkpoint span nested under that ancestry's ``agent``
    span. Both layers of scaffolding — leading (before the first wrap)
    and trailing (between the wrap and the new checkpoint) — must be
    sliced away: the surviving wrap is re-parented onto the current
    span, and the new checkpoint span becomes a second sibling wrap with
    nothing else inside it.
    """
    from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
    from inspect_ai.util._checkpoint.hydrate import _wrap_prior_run

    restored_events: list[Event] = [
        # leading scaffolding before the first wrap — dropped by the slice
        SpanBeginEvent(id="agent0", name="react", type="agent"),
        InfoEvent(data="leading-setup"),
        # the wrap hydrated during the prior resume (seeded first in the
        # buffer), parented to that resume's now-gone agent span
        SpanBeginEvent(
            id="restore-1",
            name="checkpoint restore 1",
            type="prior_run",
            parent_id="agent0",
        ),
        SpanBeginEvent(
            id="checkpoint-1",
            name="checkpoint 1",
            type="checkpoint",
            parent_id="restore-1",
        ),
        SpanEndEvent(id="checkpoint-1"),
        SpanEndEvent(id="restore-1"),
        # the resumed session's OWN structural ancestry, recorded after the
        # seeded wrap and still open at fire time — trailing scaffolding
        SpanBeginEvent(id="init1", name="init", type="init"),
        SpanEndEvent(id="init1"),
        SpanBeginEvent(id="solvers1", name="solvers"),
        SpanBeginEvent(id="solver1", name="react", type="solver", parent_id="solvers1"),
        SpanBeginEvent(id="agent1", name="react", type="agent", parent_id="solver1"),
        InfoEvent(data="trailing-setup"),
        # the new, still-unwrapped checkpoint span nested under that agent
        SpanBeginEvent(
            id="checkpoint-2",
            name="checkpoint 2",
            type="checkpoint",
            parent_id="agent1",
        ),
        SpanEndEvent(id="checkpoint-2"),
    ]

    wrapped = _wrap_prior_run(restored_events, parent_span_id="current")

    # all structural ancestry (leading and trailing) is gone
    span_ids = {
        event.id
        for event in wrapped
        if isinstance(event, (SpanBeginEvent, SpanEndEvent))
    }
    assert {"agent0", "init1", "solvers1", "solver1", "agent1"}.isdisjoint(span_ids)

    wrap_begins = [
        event
        for event in wrapped
        if isinstance(event, SpanBeginEvent) and event.type == "prior_run"
    ]
    assert [w.name for w in wrap_begins] == [
        "checkpoint restore 1",
        "checkpoint restore 2",
    ]
    # both wraps sit under the current session's span as siblings
    assert wrap_begins[0].id == "restore-1"
    assert wrap_begins[0].parent_id == "current"
    assert wrap_begins[1].parent_id == "current"

    # the new wrap's first child is checkpoint-2, re-parented onto it — the
    # wrap contains the checkpoint span and nothing else
    new_wrap = wrap_begins[1]
    new_wrap_idx = next(i for i, e in enumerate(wrapped) if e is new_wrap)
    first_child = wrapped[new_wrap_idx + 1]
    assert isinstance(first_child, SpanBeginEvent)
    assert first_child.id == "checkpoint-2"
    assert first_child.parent_id == new_wrap.id
    _assert_spans_balanced(wrapped)


def test_wrap_prior_run_reparents_only_references_outside_the_wrap() -> None:
    """Pins the full output for nested, non-interleaved checkpoint spans.

    Scaffolding before the first checkpoint span is dropped. Checkpoint spans
    and events whose span began before the slice (or that carry no span) are
    moved under the new wrap. Nested spans and the events inside them keep
    their ids, as does a late event naming a span that already ended.
    """
    from inspect_ai.util._checkpoint.hydrate import _wrap_prior_run

    def ckpt_event(checkpoint_id: int) -> CheckpointEvent:
        return CheckpointEvent.from_details(_make_checkpoint(checkpoint_id)).model_copy(
            update={"span_id": "agent0"}
        )

    ckpt_1, no_span, ckpt_2 = ckpt_event(1), InfoEvent(data="no span"), ckpt_event(2)
    restored_events: list[Event] = [
        SpanBeginEvent(id="agent0", name="react", type="agent"),
        InfoEvent(data="setup", span_id="agent0"),
        SpanBeginEvent(
            id="checkpoint-1",
            name="checkpoint 1",
            type="checkpoint",
            parent_id="agent0",
        ),
        InfoEvent(data="work 1", span_id="checkpoint-1"),
        SpanBeginEvent(id="tool-1", name="bash", type="tool", parent_id="checkpoint-1"),
        SpanBeginEvent(id="inner-1", name="inner", parent_id="tool-1"),
        InfoEvent(data="inner work", span_id="inner-1"),
        SpanEndEvent(id="inner-1"),
        InfoEvent(data="tool work", span_id="tool-1"),
        SpanEndEvent(id="tool-1"),
        SpanEndEvent(id="checkpoint-1"),
        InfoEvent(data="late approval", span_id="tool-1"),
        ckpt_1,
        no_span,
        SpanBeginEvent(
            id="checkpoint-2",
            name="checkpoint 2",
            type="checkpoint",
            parent_id="agent0",
        ),
        InfoEvent(data="work 2", span_id="checkpoint-2"),
        SpanEndEvent(id="checkpoint-2"),
        ckpt_2,
    ]

    wrapped = _wrap_prior_run(restored_events, parent_span_id="current")

    wrap, *inside, wrap_end = wrapped
    assert isinstance(wrap, SpanBeginEvent)
    assert (wrap.type, wrap.name, wrap.parent_id) == (
        "prior_run",
        "checkpoint restore 1",
        "current",
    )
    assert isinstance(wrap_end, SpanEndEvent) and wrap_end.id == wrap.id

    moved_to_wrap = (ckpt_1, no_span, ckpt_2)
    expected = [
        e.model_copy(update={"parent_id": wrap.id})
        if isinstance(e, SpanBeginEvent) and e.type == "checkpoint"
        else e.model_copy(update={"span_id": wrap.id})
        if any(e is m for m in moved_to_wrap)
        else e
        for e in restored_events[2:]
    ]
    assert [e.model_dump() for e in inside] == [e.model_dump() for e in expected]


def test_wrap_prior_run_reparents_checkpoint_spans_rotated_inside_a_tool() -> None:
    """A checkpoint fired inside a tool rotates spans while the tool span is open.

    ``checkpoint 2`` begins before ``tool-1`` ends, so the span events
    interleave. Its stale parent (the prior attempt's agent span, which is
    sliced away) must still be rewritten to the wrap.
    """
    from inspect_ai.util._checkpoint.hydrate import _wrap_prior_run

    restored_events: list[Event] = [
        SpanBeginEvent(id="agent0", name="react", type="agent"),
        SpanBeginEvent(
            id="checkpoint-1",
            name="checkpoint 1",
            type="checkpoint",
            parent_id="agent0",
        ),
        SpanBeginEvent(
            id="tool-1", name="save_point", type="tool", parent_id="checkpoint-1"
        ),
        SpanEndEvent(id="checkpoint-1"),
        SpanBeginEvent(
            id="checkpoint-2",
            name="checkpoint 2",
            type="checkpoint",
            parent_id="agent0",
        ),
        SpanEndEvent(id="tool-1"),
        SpanBeginEvent(
            id="tool-2", name="save_point", type="tool", parent_id="checkpoint-2"
        ),
        SpanEndEvent(id="checkpoint-2"),
    ]

    wrapped = _wrap_prior_run(restored_events, parent_span_id="current")

    wrap = next(
        e for e in wrapped if isinstance(e, SpanBeginEvent) and e.type == "prior_run"
    )
    checkpoint_parents = {
        e.id: e.parent_id
        for e in wrapped
        if isinstance(e, SpanBeginEvent) and e.type == "checkpoint"
    }
    assert checkpoint_parents == {"checkpoint-1": wrap.id, "checkpoint-2": wrap.id}
    tool_parents = {
        e.id: e.parent_id
        for e in wrapped
        if isinstance(e, SpanBeginEvent) and e.type == "tool"
    }
    assert tool_parents == {"tool-1": "checkpoint-1", "tool-2": "checkpoint-2"}


def _tree_shape(nodes: list[Any]) -> list[Any]:
    """Summarize an event tree as nested ``(span name, children)`` tuples."""
    from inspect_ai.event._tree import EventTreeSpan

    shape: list[Any] = []
    for node in nodes:
        if isinstance(node, EventTreeSpan):
            shape.append((node.name, _tree_shape(node.children)))
        elif isinstance(node, CheckpointEvent):
            shape.append(f"checkpoint event {node.checkpoint_id}")
        elif isinstance(node, InfoEvent):
            shape.append(node.data)
        else:
            shape.append(node.event)
    return shape


def _resumed_tree_shape(wrapped: list[Event]) -> list[Any]:
    """Tree shape of ``wrapped`` as pushed under the resuming session's span."""
    from inspect_ai.event._tree import event_tree

    return _tree_shape(
        event_tree(
            [
                SpanBeginEvent(id="current", name="current", type="agent"),
                *wrapped,
                SpanEndEvent(id="current"),
            ]
        )
    )


def _straddling_subagent_events(open_across: int, first: int = 1) -> list[Event]:
    """Buffer of a session where a subagent span stays open across fires.

    Uses the order the checkpointer writes: each fire ends ``checkpoint N``,
    emits ``CheckpointEvent N`` in the agent span, then begins
    ``checkpoint N+1``. The session's checkpoints start at ``first``. The
    subagent span opens in the session's second checkpoint and ends after
    ``open_across`` fires have begun new checkpoint spans. One more
    checkpoint follows. The trailing ``CheckpointEvent`` is included, as
    hydrate synthesizes it.
    """
    opens_in = first + 1
    closes_in = opens_in + open_across
    last = closes_in + 1
    events: list[Event] = [
        SpanBeginEvent(id="solvers1", name="solvers"),
        SpanBeginEvent(id="agent1", name="react", type="agent", parent_id="solvers1"),
        SpanBeginEvent(
            id=f"checkpoint-{first}",
            name=f"checkpoint {first}",
            type="checkpoint",
            parent_id="agent1",
        ),
    ]
    for n in range(first, last + 1):
        events.append(InfoEvent(data=f"main-{n}", span_id=f"checkpoint-{n}"))
        if n == opens_in:
            events.extend(
                [
                    SpanBeginEvent(
                        id="sub",
                        name="sub",
                        type="agent",
                        parent_id=f"checkpoint-{n}",
                    ),
                    InfoEvent(data=f"sub-{n}", span_id="sub"),
                ]
            )
        elif opens_in < n <= closes_in:
            events.append(InfoEvent(data=f"sub-{n}", span_id="sub"))
            if n == closes_in:
                events.append(SpanEndEvent(id="sub"))
        events.extend(
            [
                SpanEndEvent(id=f"checkpoint-{n}"),
                CheckpointEvent.from_details(_make_checkpoint(n)).model_copy(
                    update={"span_id": "agent1"}
                ),
            ]
        )
        if n < last:
            events.append(
                SpanBeginEvent(
                    id=f"checkpoint-{n + 1}",
                    name=f"checkpoint {n + 1}",
                    type="checkpoint",
                    parent_id="agent1",
                )
            )
    return events


def _seeded_prior_run_wrap() -> list[Event]:
    """A ``checkpoint restore 1`` wrap as an earlier resume seeds it.

    It holds checkpoints 1 and 2, with a subagent span opened in checkpoint 1
    and ended in checkpoint 2. The wrap's parent is the earlier resume's
    agent span, which is gone in the next attempt.
    """
    return [
        SpanBeginEvent(
            id="restore-1",
            name="checkpoint restore 1",
            type="prior_run",
            parent_id="agent0",
        ),
        SpanBeginEvent(
            id="checkpoint-1",
            name="checkpoint 1",
            type="checkpoint",
            parent_id="restore-1",
        ),
        InfoEvent(data="main-1", span_id="checkpoint-1"),
        SpanBeginEvent(id="sub0", name="sub0", type="agent", parent_id="checkpoint-1"),
        InfoEvent(data="sub0-1", span_id="sub0"),
        SpanEndEvent(id="checkpoint-1"),
        CheckpointEvent.from_details(_make_checkpoint(1)).model_copy(
            update={"span_id": "restore-1"}
        ),
        SpanBeginEvent(
            id="checkpoint-2",
            name="checkpoint 2",
            type="checkpoint",
            parent_id="restore-1",
        ),
        InfoEvent(data="sub0-2", span_id="sub0"),
        SpanEndEvent(id="sub0"),
        InfoEvent(data="main-2", span_id="checkpoint-2"),
        SpanEndEvent(id="checkpoint-2"),
        CheckpointEvent.from_details(_make_checkpoint(2)).model_copy(
            update={"span_id": "restore-1"}
        ),
        SpanEndEvent(id="restore-1"),
    ]


@pytest.mark.parametrize("seeded_wrap", [False, True])
@pytest.mark.parametrize("open_across", [1, 3])
def test_wrap_prior_run_keeps_checkpoints_in_wrap_while_subagent_span_open(
    tmp_path: Path, open_across: int, seeded_wrap: bool
) -> None:
    """A span open across checkpoint fires doesn't push checkpoints out of the wrap.

    Every checkpoint span and ``CheckpointEvent`` stays a direct child of the
    ``prior_run`` wrap, and the subagent's events stay in its span, as in the
    live transcript. With ``seeded_wrap``, the sample was already resumed
    once, and the earlier wrap stays as it was.
    """
    from inspect_ai.util._checkpoint.hydrate import (
        _validate_resume_state,
        _wrap_prior_run,
    )

    first = 3 if seeded_wrap else 1
    events = _straddling_subagent_events(open_across, first)
    if seeded_wrap:
        events = _seeded_prior_run_wrap() + events
    wrapped = _wrap_prior_run(events, parent_span_id="current")

    opens_in = first + 1
    closes_in = opens_in + open_across
    sub_children = [f"sub-{n}" for n in range(opens_in, closes_in + 1)]
    wrap_children: list[Any] = []
    for n in range(first, closes_in + 2):
        children: list[Any] = [f"main-{n}"]
        if n == opens_in:
            children.append(("sub", sub_children))
        wrap_children.extend([(f"checkpoint {n}", children), f"checkpoint event {n}"])
    wraps: list[Any] = []
    if seeded_wrap:
        wraps.append(
            (
                "checkpoint restore 1",
                [
                    ("checkpoint 1", ["main-1", ("sub0", ["sub0-1", "sub0-2"])]),
                    "checkpoint event 1",
                    ("checkpoint 2", ["main-2"]),
                    "checkpoint event 2",
                ],
            )
        )
    wraps.append((f"checkpoint restore {len(wraps) + 1}", wrap_children))
    assert _resumed_tree_shape(wrapped) == [("current", wraps)]

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, closes_in + 1)
    _validate_resume_state(wrapped, str(sample_root), closes_in + 1)


async def test_resume_with_span_open_at_latest_checkpoint_keeps_checkpoint_event_in_wrap(
    tmp_path: Path,
) -> None:
    """The synthesized trailing ``CheckpointEvent`` lands in the wrap, not the open span.

    A subagent span still open when the latest checkpoint fires is the
    innermost open span in the restored events, but the live
    ``CheckpointEvent`` was emitted in the agent span the checkpoints fire in.
    """
    from types import SimpleNamespace

    from inspect_ai.util._checkpoint.hydrate import _load_host_state, _push_host_state

    sample_root = tmp_path / "sample"
    context_dir = sample_root / "context"
    context_dir.mkdir(parents=True)
    first_attempt: list[Event] = [
        SpanBeginEvent(id="agent1", name="react", type="agent"),
        SpanBeginEvent(
            id="checkpoint-1",
            name="checkpoint 1",
            type="checkpoint",
            parent_id="agent1",
        ),
        InfoEvent(data="main-1", span_id="checkpoint-1"),
        SpanBeginEvent(id="sub", name="sub", type="agent", parent_id="checkpoint-1"),
        InfoEvent(data="sub-1", span_id="sub"),
        SpanEndEvent(id="checkpoint-1"),
    ]
    writer = _make_cp()
    for event in first_attempt:
        writer._track_transcript_event(event, {})
    await writer._write_host_context(str(context_dir), Store())
    writer.close()
    _write_checkpoint_files(sample_root, 1)

    live = Transcript(bounded=False)
    init_transcript(live)
    host = _load_host_state(str(context_dir), str(sample_root), 1, "current")
    with patch(
        "inspect_ai.util._checkpoint.hydrate.sample_state",
        return_value=SimpleNamespace(store=Store()),
    ):
        _push_host_state(host, str(sample_root), 1)

    assert _resumed_tree_shape(host.condensed_events) == [
        (
            "current",
            [
                (
                    "checkpoint restore 1",
                    [
                        ("checkpoint 1", ["main-1", ("sub", ["sub-1"])]),
                        "checkpoint event 1",
                    ],
                )
            ],
        )
    ]


async def test_resume_fire_inside_span_keeps_latest_marker_in_firing_span(
    tmp_path: Path,
) -> None:
    """Restore keeps markers in the span they fired from.

    A live fire from inside an agent's own span (``cp.checkpoint()`` or
    ``cp.tick()`` under ``span()``) stamps its ``CheckpointEvent`` with that
    span. Hydrate rebuilds the latest marker from the checkpoint file and
    must place it in the same span, read from the ``span_id`` of the last
    checkpoint span's ``SpanEndEvent``.
    """
    from types import SimpleNamespace

    from inspect_ai.event._tree import event_tree
    from inspect_ai.util._checkpoint.hydrate import _load_host_state, _push_host_state
    from inspect_ai.util._span import span

    live = Transcript(bounded=False)
    init_transcript(live)
    sample_root = tmp_path / "sample"
    context_dir = sample_root / "context"
    context_dir.mkdir(parents=True)
    cp = _CountingCheckpointer(
        config=ResolvedCheckpointConfig(trigger=Manual()),
        hydration=_fake_hydration(str(sample_root), str(context_dir)),
        resume_checkpoint=None,
    )
    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.sample_state",
        return_value=SimpleNamespace(store=Store()),
    ):
        cp._ensure_transcript_subscription()
        try:
            async with span("react", type="agent"):
                async with cp.span_session():
                    for n in (1, 2):
                        async with span("turn"):
                            live._event(InfoEvent(data=f"work-{n}"))
                            await cp.checkpoint()
                            live._event(InfoEvent(data=f"after-fire-{n}"))
                        if n == 1:
                            live._event(InfoEvent(data="between-turns"))
        finally:
            cp.close()
    assert cp.fire_count == 2

    turn_1 = ("turn", ["work-1", "checkpoint event 1", "after-fire-1"])
    turn_2 = ("turn", ["work-2", "checkpoint event 2", "after-fire-2"])
    # live: each marker sits in the turn span it fired from
    assert _tree_shape(event_tree(list(live.events))) == [
        (
            "react",
            [
                ("checkpoint 1", [turn_1]),
                ("checkpoint 2", ["between-turns", turn_2]),
                ("checkpoint 3", []),
            ],
        )
    ]

    init_transcript(Transcript(bounded=False))
    host = _load_host_state(str(context_dir), str(sample_root), 2, "current")
    with patch(
        "inspect_ai.util._checkpoint.hydrate.sample_state",
        return_value=SimpleNamespace(store=Store()),
    ):
        _push_host_state(host, str(sample_root), 2)

    # restored: both markers keep their live placement; fire 2's `turn` span
    # was still open when its host context was written
    assert _resumed_tree_shape(host.condensed_events) == [
        (
            "current",
            [
                (
                    "checkpoint restore 1",
                    [
                        ("checkpoint 1", [turn_1]),
                        (
                            "checkpoint 2",
                            [
                                "between-turns",
                                ("turn", ["work-2", "checkpoint event 2"]),
                            ],
                        ),
                    ],
                )
            ],
        )
    ]


def test_validate_resume_state_accepts_wrapped_checkpoint_shape(tmp_path: Path) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    events = _checkpoint_resume_events(2)

    _validate_resume_state(events, str(sample_root), 2)


def test_validate_resume_state_allows_torn_interior_checkpoint_file(
    tmp_path: Path,
) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 3)
    (sample_root / "ckpt-00002.json").write_text("{")
    events = _checkpoint_resume_events(3)

    _validate_resume_state(events, str(sample_root), 3)


def test_validate_resume_state_allows_non_utf8_torn_checkpoint_file(
    tmp_path: Path,
) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 3)
    (sample_root / "ckpt-00002.json").write_bytes(b'{"checkpoint_id": 2, "x": "\xe2')
    events = _checkpoint_resume_events(3)

    _validate_resume_state(events, str(sample_root), 3)


def test_validate_resume_state_allows_unreadable_interior_checkpoint_entry(
    tmp_path: Path,
) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 3)
    (sample_root / "ckpt-00002.json").unlink()
    (sample_root / "ckpt-00002.json").mkdir()
    events = _checkpoint_resume_events(3)

    _validate_resume_state(events, str(sample_root), 3)


def test_warn_if_sample_dir_renamed_fires_once_per_process(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passthrough ids never warn; the first renamed id warns, later ones only trace."""
    from inspect_ai.util._checkpoint import hydrate as hydrate_mod

    monkeypatch.setattr(hydrate_mod, "_sample_dir_rename_warned", False)
    with caplog.at_level(logging.WARNING, logger="inspect_ai"):
        hydrate_mod._warn_if_sample_dir_renamed("plain-id")
        hydrate_mod._warn_if_sample_dir_renamed(42)
        assert not [
            r
            for r in caplog.records
            if "is not used as its checkpoint directory name" in r.getMessage()
        ]

        hydrate_mod._warn_if_sample_dir_renamed("task/1")
        hydrate_mod._warn_if_sample_dir_renamed("task/2")
        hydrate_mod._warn_if_sample_dir_renamed("task/1")

    warnings = [
        r.getMessage()
        for r in caplog.records
        if "is not used as its checkpoint directory name" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "'task/1'" in warnings[0]
    assert "task/2" not in warnings[0]
    assert hydrate_mod._sample_dir_rename_warned is True


def test_validate_resume_state_ignores_names_outside_checkpoint_file_form(
    tmp_path: Path,
) -> None:
    """Validation lists ``ckpt-*.json`` with the same regex as the scanner.

    A stray ``ckpt-1.json`` (parseable by ``int`` but not the zero-padded
    form the writer emits) is ignored, even when its content id disagrees
    with its name, rather than tripping the file-id mismatch check on a
    file ``scan_latest_committed_checkpoint`` never counts.
    """
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    (sample_root / "ckpt-1.json").write_text(_make_checkpoint(7).model_dump_json())
    events = _checkpoint_resume_events(2)

    _validate_resume_state(events, str(sample_root), 2)


def test_validate_resume_state_accepts_failed_fire_retry_span(
    tmp_path: Path,
) -> None:
    """Resume must accept duplicate ``checkpoint K`` spans from failed fires.

    A tolerated capture failure leaves a duplicate ``checkpoint K`` span
    (no ``CheckpointEvent K``); resume must accept it rather than reject
    the whole run.
    """
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 3)
    events = _checkpoint_resume_events_with_failed_fires(3, failed_at=2)

    _validate_resume_state(events, str(sample_root), 3)


def test_validate_resume_state_accepts_multiple_consecutive_failed_fires(
    tmp_path: Path,
) -> None:
    """`consecutive_failures > 1`: the same `checkpoint K` span repeats.

    The same span repeats several times before its `CheckpointEvent K` commits.
    """
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 3)
    events = _checkpoint_resume_events_with_failed_fires(3, failed_at=3, n_failures=3)

    _validate_resume_state(events, str(sample_root), 3)


def test_validate_resume_state_rejects_nonsequential_checkpoint_events(
    tmp_path: Path,
) -> None:
    """Out-of-sequence CheckpointEvent.checkpoint_id triggers the ordered-walk check.

    The ordered walk in ``_validate_resume_state`` has two sequential-order
    checks: one on checkpoint *span names* (SpanBeginEvent.name) and a
    distinct one on *CheckpointEvent.checkpoint_id*. This test covers the
    second branch by leaving span names intact (so the span-name check passes)
    while corrupting the checkpoint_id of the second ``CheckpointEvent`` so
    that it is out of sequence.
    """
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    events = _checkpoint_resume_events(2)
    for event in events:
        if isinstance(event, CheckpointEvent) and event.checkpoint_id == 2:
            event.checkpoint_id = 3
            break

    with pytest.raises(RuntimeError, match="CheckpointEvents not sequential"):
        _validate_resume_state(events, str(sample_root), 2)


def test_validate_resume_state_rejects_missing_prior_run_wrap(tmp_path: Path) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    events = _checkpoint_resume_events(2)
    unwrapped = [
        event
        for event in events
        if not (isinstance(event, SpanBeginEvent) and event.type == "prior_run")
    ]

    with pytest.raises(RuntimeError, match="no prior_run wrap"):
        _validate_resume_state(unwrapped, str(sample_root), 2)


def test_validate_resume_state_rejects_nonsequential_checkpoint_names(
    tmp_path: Path,
) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    events = _checkpoint_resume_events(2)
    for event in events:
        if (
            isinstance(event, SpanBeginEvent)
            and event.type == "checkpoint"
            and event.name == "checkpoint 2"
        ):
            event.name = "checkpoint 4"
            break

    with pytest.raises(RuntimeError, match="checkpoint span names not sequential"):
        _validate_resume_state(events, str(sample_root), 2)


def test_validate_resume_state_rejects_unparseable_latest_committed_file(
    tmp_path: Path,
) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 1)
    (sample_root / "ckpt-00002.json").write_text("{")
    events = _checkpoint_resume_events(2)

    with pytest.raises(RuntimeError, match="ckpt-00002.json is missing or unparseable"):
        _validate_resume_state(events, str(sample_root), 2)


def test_validate_resume_state_rejects_checkpoint_content_id_mismatch(
    tmp_path: Path,
) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    (sample_root / "ckpt-00002.json").write_text(_make_checkpoint(3).model_dump_json())
    events = _checkpoint_resume_events(2)

    with pytest.raises(RuntimeError, match="checkpoint file id mismatch"):
        _validate_resume_state(events, str(sample_root), 2)


def test_validate_resume_state_rejects_latest_committed_count_mismatch(
    tmp_path: Path,
) -> None:
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    events = _checkpoint_resume_events(2)

    with pytest.raises(RuntimeError, match="expected 1 committed checkpoints"):
        _validate_resume_state(events, str(sample_root), 1)


def test_validate_resume_state_rejects_commit_without_span(tmp_path: Path) -> None:
    """A committed checkpoint with no preceding span_begin is rejected.

    Distinct from a tolerated retry, which repeats the span before the commit.
    """
    from inspect_ai.event._span import SpanBeginEvent, SpanEndEvent
    from inspect_ai.util._checkpoint.hydrate import _validate_resume_state

    sample_root = tmp_path / "sample"
    _write_checkpoint_files(sample_root, 2)
    events = _checkpoint_resume_events(2)
    # Drop the `checkpoint 2` span_begin AND its paired span_end, keeping the
    # CheckpointEvent 2 — a commit with no matching span.
    drop_ids = {
        e.id
        for e in events
        if isinstance(e, SpanBeginEvent)
        and e.type == "checkpoint"
        and e.name == "checkpoint 2"
    }
    events = [
        e
        for e in events
        if not (
            (isinstance(e, SpanBeginEvent) and e.id in drop_ids)
            or (isinstance(e, SpanEndEvent) and e.id in drop_ids)
        )
    ]

    with pytest.raises(
        RuntimeError, match="has no preceding 'checkpoint 2' span_begin"
    ):
        _validate_resume_state(events, str(sample_root), 2)


# --- tracing (inspect trace anomalies / dump --filter checkpoint) ---------


async def test_fire_emits_trace_action(dirs: _Dirs) -> None:
    """A fire is wrapped in a `Checkpoint` trace action (enter/exit).

    The action is what `inspect trace anomalies` consumes (a live fire shows
    as a Running Action; a stuck/cancelled fire as an anomaly). Every
    checkpoint trace record's message must contain ``checkpoint`` so
    ``inspect trace ... --filter checkpoint`` (a case-insensitive match on
    ``record.message``) catches the whole subsystem.
    """
    from inspect_ai._util.constants import TRACE

    # Collect directly off the emitting logger so capture is independent of
    # logging propagation / global level config.
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    target = logging.getLogger("inspect_ai.util._checkpoint.checkpointer_impl")
    handler = _Collector()
    prev_level = target.level
    target.addHandler(handler)
    target.setLevel(TRACE)
    try:
        cp = _counting(ResolvedCheckpointConfig(trigger=Manual()), dirs)
        await cp.tick()
        await cp.checkpoint()
    finally:
        target.removeHandler(handler)
        target.setLevel(prev_level)

    # The whole fire is wrapped in a `Checkpoint` trace action — enter + exit
    # share a single trace_id (one completed action).
    fire_actions = [r for r in records if getattr(r, "action", None) == "Checkpoint"]
    assert {getattr(r, "event", None) for r in fire_actions} >= {"enter", "exit"}
    assert len({getattr(r, "trace_id", None) for r in fire_actions}) == 1

    # Discovery invariant: `--filter checkpoint` must catch every record.
    assert records and all("checkpoint" in r.getMessage().lower() for r in records)


# --- max_consecutive_failures (working.md §8d) ----------------------------


async def test_unlimited_failures_never_raise(dirs: _Dirs) -> None:
    """Default (None) tolerates any number of consecutive failures."""
    cp = _flaky(ResolvedCheckpointConfig(trigger=Manual()), dirs)
    cp.should_fail = True
    for _ in range(5):
        await cp.checkpoint()  # swallowed, sample continues
    assert cp.attempts == 5
    assert cp._consecutive_failures == 5


async def test_zero_tolerance_raises_on_first_failure(dirs: _Dirs) -> None:
    """max_consecutive_failures=0 is strict — any failure is fatal."""
    cp = _flaky(
        ResolvedCheckpointConfig(trigger=Manual(), max_consecutive_failures=0), dirs
    )
    cp.should_fail = True
    with pytest.raises(CheckpointFailureLimitExceeded):
        await cp.checkpoint()


async def test_tolerates_n_then_raises_on_n_plus_one(dirs: _Dirs) -> None:
    """max_consecutive_failures=2 swallows 1 and 2, raises on the 3rd."""
    cp = _flaky(
        ResolvedCheckpointConfig(trigger=Manual(), max_consecutive_failures=2), dirs
    )
    cp.should_fail = True
    await cp.checkpoint()  # 1: swallowed
    await cp.checkpoint()  # 2: swallowed
    with pytest.raises(CheckpointFailureLimitExceeded):
        await cp.checkpoint()  # 3: > 2, raises


async def test_success_resets_consecutive_count(dirs: _Dirs) -> None:
    """A successful fire zeroes the counter, so failures never accumulate."""
    cp = _flaky(
        ResolvedCheckpointConfig(trigger=Manual(), max_consecutive_failures=2), dirs
    )
    for _ in range(2):
        cp.should_fail = True
        await cp.checkpoint()  # fail
        await cp.checkpoint()  # fail (count now 2)
        cp.should_fail = False
        await cp.checkpoint()  # succeed → reset to 0
        assert cp._consecutive_failures == 0


async def test_failure_recorded_as_info_event_and_warning(
    dirs: _Dirs, caplog: pytest.LogCaptureFixture
) -> None:
    """A swallowed failure emits an InfoEvent and logs a warning."""
    from inspect_ai.event._info import InfoEvent

    cp = _flaky(ResolvedCheckpointConfig(trigger=Manual()), dirs)
    cp.should_fail = True
    with caplog.at_level(logging.WARNING):
        await cp.checkpoint()

    infos = [
        e for e in dirs.events if isinstance(e, InfoEvent) and e.source == "checkpoint"
    ]
    assert len(infos) == 1
    assert isinstance(infos[0].data, dict)
    assert infos[0].data["event"] == "checkpoint_failed"
    assert infos[0].data["consecutive_failures"] == 1
    assert any(r.levelno == logging.WARNING for r in caplog.records)


async def test_limit_exceeded_chains_original_error(dirs: _Dirs) -> None:
    """The raised CheckpointFailureLimitExceeded chains the underlying error."""
    cp = _flaky(
        ResolvedCheckpointConfig(trigger=Manual(), max_consecutive_failures=0), dirs
    )
    cp.should_fail = True
    with pytest.raises(CheckpointFailureLimitExceeded) as excinfo:
        await cp.checkpoint()
    assert isinstance(excinfo.value.__cause__, _FlakyError)


# --- on_checkpoint hook ---------------------------------------------------


async def test_on_checkpoint_fires_on_each_fire(dirs: _Dirs) -> None:
    calls: list[object] = []

    async def on_checkpoint(state: object) -> None:
        calls.append(state)

    cp = _counting(
        ResolvedCheckpointConfig(trigger=Manual(), on_checkpoint=on_checkpoint),
        dirs,
    )
    await cp.checkpoint()
    await cp.checkpoint()
    assert len(calls) == 2


async def test_on_checkpoint_failure_is_recorded_and_counted(dirs: _Dirs) -> None:
    from inspect_ai.event._info import InfoEvent
    from inspect_ai.util._checkpoint.checkpointer_impl import (
        CheckpointFailureLimitExceeded,
    )

    async def on_checkpoint(state: object) -> None:
        raise RuntimeError("flush failed")

    cp = _counting(
        ResolvedCheckpointConfig(
            trigger=Manual(),
            on_checkpoint=on_checkpoint,
            max_consecutive_failures=1,
        ),
        dirs,
    )
    # First failure is tolerated (recorded, counted).
    await cp.checkpoint()
    infos = [
        e
        for e in dirs.events
        if isinstance(e, InfoEvent)
        and e.source == "checkpoint"
        and isinstance(e.data, dict)
        and e.data.get("event") == "checkpoint_failed"
    ]
    assert len(infos) == 1
    # Second consecutive failure trips the limit.
    with pytest.raises(CheckpointFailureLimitExceeded):
        await cp.checkpoint()


# === Outer-facade tests =====================================================


@dataclass
class _FakeSample:
    id: int | str | None = 1


@dataclass
class _FakeActiveSample:
    sample: _FakeSample = field(default_factory=_FakeSample)
    epoch: int = 0
    log_location: str = ""  # filled in by the `active_sample` fixture
    eval_id: str | None = "test-eval-001"
    checkpoint: ResolvedCheckpointConfig | None = None
    # E2E tests assign this after building via `build_impl`.
    checkpointer: object = field(default_factory=_NoopCheckpointer)
    # Read by `SampleContextFilter` if a prior test has installed it on the
    # inspect_ai log handler (e.g. via `eval()`).
    task: str = "test_task"


@contextmanager
def _patch_sample_active(value: object) -> Iterator[None]:
    with patch(
        "inspect_ai.log._samples.sample_active",
        return_value=value,
    ):
        yield


@contextmanager
def _patch_cache_dir(tmp_path: Path) -> Iterator[None]:
    def fake_cache_dir(subdir: str | None) -> Path:
        d = tmp_path / "cache" / (subdir or "")
        d.mkdir(parents=True, exist_ok=True)
        return d

    with patch(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        side_effect=fake_cache_dir,
    ):
        yield


@contextmanager
def _patch_restic(tmp_path: Path) -> Iterator[None]:
    """Stub out everything that would actually run restic."""
    fake_binary = tmp_path / "fake_restic"
    fake_binary.write_bytes(b"#!/bin/sh\nexit 0\n")

    async def fake_resolve(platform: object = None) -> Path:
        return fake_binary

    async def fake_init_repo(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_run_backup(*_args: object, **_kwargs: object) -> ResticBackupSummary:
        return _fake_summary(checkpoint_id=1)

    with (
        patch(
            "inspect_ai.util._checkpoint.hydrate.resolve_restic",
            side_effect=fake_resolve,
        ),
        patch(
            "inspect_ai.util._checkpoint.hydrate.init_repo",
            side_effect=fake_init_repo,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.run_backup",
            side_effect=fake_run_backup,
        ),
    ):
        yield


@pytest.fixture
def active_sample(tmp_path: Path) -> Iterator[_FakeActiveSample]:
    """Active sample fixture; redirects on-disk writes under tmp_path."""
    fake = _FakeActiveSample(log_location=str(tmp_path / "logs" / "test.eval"))
    (tmp_path / "logs").mkdir()
    with (
        _patch_sample_active(fake),
        _patch_cache_dir(tmp_path),
        _patch_restic(tmp_path),
        _patch_sample_runtime([]),
    ):
        yield fake


# --- no active sample → contract violation --------------------------------


async def test_checkpointer_raises_without_active_sample() -> None:
    """`checkpointer()` outside an active sample is a contract violation."""
    with _patch_sample_active(None):
        with pytest.raises(RuntimeError, match="active sample"):
            async with checkpointer():
                pass


# === e2e: outer facade through to disk =====================================


async def test_fire_writes_restic_config_and_checkpoint_files(
    active_sample: _FakeActiveSample, tmp_path: Path
) -> None:
    """Driving the outer checkpointer end-to-end writes destination + working tree."""
    active_sample.sample.id = "s7"
    active_sample.epoch = 2
    active_sample.checkpoint = ResolvedCheckpointConfig(trigger=TurnInterval(every=2))

    # Inject a real checkpointer into the fake, mirroring what
    # `task_run_sample`'s attempt does in production before opening
    # `active_sample`.
    from inspect_ai.util._checkpoint.checkpointer_factory import create_checkpointer

    assert active_sample.sample.id is not None
    active_sample.checkpointer = create_checkpointer(
        config=active_sample.checkpoint,
        log_location=active_sample.log_location,
        sample_id=active_sample.sample.id,
        epoch=active_sample.epoch,
    )

    async with checkpointer() as cp:
        await cp.tick()  # informational boundary, no fire
        await cp.tick()  # turn 1 elapsed, no fire (every=2)
        await cp.tick()  # turn 2 elapsed, fires (ckpt-1)
        await cp.tick()  # turn 3 elapsed, no fire
        await cp.tick()  # turn 4 elapsed, fires (ckpt-2)

    log = Path(active_sample.log_location)
    eval_dir = log.parent / f"{log.stem}.checkpoints"
    sample_dir = eval_dir / "s7__2"
    assert (sample_dir / "restic" / "restic-config.json").is_file()
    checkpoint_files = sorted(p.name for p in sample_dir.glob("ckpt-*.json"))
    # Clean cm exit (no exception, attempt != RESUME_FOR_SCORING) triggers
    # the forced final "agent_complete" fire — so we get one more
    # checkpoint than the two policy-driven ones.
    assert checkpoint_files == [
        "ckpt-00001.json",
        "ckpt-00002.json",
        "ckpt-00003.json",
    ]
    # The final checkpoint itself is the scoring-phase-resume marker.
    from inspect_ai.util._checkpoint._layout.schemas import Checkpoint

    final_checkpoint = Checkpoint.model_validate_json(
        (sample_dir / "ckpt-00003.json").read_text()
    )
    assert final_checkpoint.trigger == "agent_complete"

    # Local destination → sample root is the sample checkpoints dir
    # itself; the `context/` subdir holds host context files.
    context = sample_dir / "context"
    assert context.is_dir()
    assert (context / "events.json").is_file()
    assert (context / "events_data.json").is_file()
    assert (context / "attachments.json").is_file()
    assert (context / "store.json").is_file()


async def test_fire_with_traversal_sample_id_stays_inside_eval_dir(
    active_sample: _FakeActiveSample, tmp_path: Path
) -> None:
    """A dataset id with `/` and `..` checkpoints inside the eval dir and is resumable.

    Everything the checkpointer materializes (restic config, checkpoint
    files, context) must land under the eval checkpoints dir, and the
    resume lookup must find it under the same name the write path used.
    """
    from inspect_ai.util._checkpoint._layout import sample_checkpoints_dir
    from inspect_ai.util._checkpoint._layout._paths import sample_dir_segment
    from inspect_ai.util._checkpoint.checkpointer_factory import create_checkpointer
    from inspect_ai.util._checkpoint.resume import resolve_resume_checkpoint

    hostile_id = "../../escape/me"
    active_sample.sample.id = hostile_id
    active_sample.epoch = 0
    active_sample.checkpoint = ResolvedCheckpointConfig(trigger=TurnInterval(every=1))
    active_sample.checkpointer = create_checkpointer(
        config=active_sample.checkpoint,
        log_location=active_sample.log_location,
        sample_id=hostile_id,
        epoch=0,
    )

    async with checkpointer() as cp:
        await cp.tick()  # informational boundary, no fire
        await cp.tick()  # turn 1 elapsed, fires (ckpt-1)

    log = Path(active_sample.log_location)
    eval_dir = log.parent / f"{log.stem}.checkpoints"
    sample_dir = eval_dir / f"{sample_dir_segment(hostile_id)}__0"
    assert sample_dir.is_dir()
    assert (sample_dir / "restic" / "restic-config.json").is_file()
    assert (sample_dir / "ckpt-00001.json").is_file()
    assert (sample_dir / "context" / "events.json").is_file()
    # Nothing was relocated to where the raw id would have pointed.
    assert not (log.parent / "escape").exists()
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path.parent / "escape").exists()
    # The eval dir holds exactly this sample's dir.
    assert [p.name for p in eval_dir.iterdir()] == [sample_dir.name]

    # Resume detection derives the same name and finds the checkpoint.
    assert await resolve_resume_checkpoint(str(eval_dir), hostile_id, 0) is not None
    assert sample_checkpoints_dir(str(eval_dir), hostile_id, 0) == str(sample_dir)


# === nested re-entry: sub-agent loops (agent-as-tool / handoff / deepagent) ==


async def test_nested_checkpointer_entry_yields_inert_session(
    active_sample: _FakeActiveSample,
) -> None:
    """A nested ``checkpointer()`` borrows an inert session, not the owner's.

    A react sub-agent run inside another (agent-as-tool, handoff, deepagent
    task) re-enters the per-sample session; it gets a no-op, so ``track`` can't
    collide and ``tick`` can't drive the owner's trigger.
    """
    from inspect_ai.util._checkpoint.checkpointer_factory import create_checkpointer

    active_sample.checkpoint = ResolvedCheckpointConfig(trigger=TurnInterval(every=1))
    assert active_sample.sample.id is not None
    active_sample.checkpointer = create_checkpointer(
        config=active_sample.checkpoint,
        log_location=active_sample.log_location,
        sample_id=active_sample.sample.id,
        epoch=active_sample.epoch,
    )
    log = Path(active_sample.log_location)
    sample_dir = log.parent / f"{log.stem}.checkpoints" / "1__0"

    async with checkpointer() as outer:
        outer.track("messages", lambda: ["a"], ["a"], value_type=list[str])
        async with checkpointer() as inner:
            assert inner is not outer
            assert isinstance(inner, _NoopCheckpointer)
            # same key the owner tracks: a real session raises, the no-op returns initial
            restored = inner.track(
                "messages", lambda: ["b"], ["b"], value_type=list[str]
            )
            assert restored == ["b"]
            await inner.tick()

        # owner's session intact: it still owns "messages" (re-track collides),
        # and the inert nested tick fired nothing despite every=1
        with pytest.raises(ValueError, match="unique"):
            outer.track("messages", lambda: ["a"], ["a"], value_type=list[str])
        assert sample_dir.is_dir()
        assert not list(sample_dir.glob("ckpt-*.json"))


async def test_nested_checkpointer_preserves_owner_session_lifecycle(
    active_sample: _FakeActiveSample,
) -> None:
    """A nested ``checkpointer()`` exit must not tear down the owner's session.

    The owner stays reachable via ``current_checkpointer()`` and fires its one
    ``agent_complete`` finalize on its *own* clean exit, not early on the nested
    exit.
    """
    from inspect_ai.util._checkpoint.checkpointer_factory import create_checkpointer

    active_sample.sample.id = "s_nested"
    active_sample.checkpoint = ResolvedCheckpointConfig(trigger=Manual())
    active_sample.checkpointer = create_checkpointer(
        config=active_sample.checkpoint,
        log_location=active_sample.log_location,
        sample_id=active_sample.sample.id,
        epoch=active_sample.epoch,
    )
    log = Path(active_sample.log_location)
    sample_dir = log.parent / f"{log.stem}.checkpoints" / "s_nested__0"

    async with checkpointer() as outer:
        async with checkpointer():
            pass
        # the nested exit left the owner's session live and un-finalized
        assert current_checkpointer() is outer
        assert sample_dir.is_dir()
        assert not list(sample_dir.glob("ckpt-*.json"))

    # the owner's clean exit fires exactly one agent_complete checkpoint
    assert sorted(p.name for p in sample_dir.glob("ckpt-*.json")) == ["ckpt-00001.json"]
    final = Checkpoint.model_validate_json((sample_dir / "ckpt-00001.json").read_text())
    assert final.trigger == "agent_complete"


async def test_nested_checkpointer_body_exception_does_not_disturb_owner(
    active_sample: _FakeActiveSample,
) -> None:
    """An exception from a nested scope unwinds without disturbing the owner.

    A raising sub-agent unwinds through the inert no-op, so the owner's one-shot
    finalize isn't spent early and its span scope isn't wedged.
    """
    from inspect_ai.util._checkpoint.checkpointer_factory import create_checkpointer

    active_sample.sample.id = "s_nested_exc"
    active_sample.checkpoint = ResolvedCheckpointConfig(trigger=Manual())
    active_sample.checkpointer = create_checkpointer(
        config=active_sample.checkpoint,
        log_location=active_sample.log_location,
        sample_id=active_sample.sample.id,
        epoch=active_sample.epoch,
    )
    log = Path(active_sample.log_location)
    sample_dir = log.parent / f"{log.stem}.checkpoints" / "s_nested_exc__0"

    async with checkpointer() as outer:
        with pytest.raises(ValueError, match="boom"):
            async with checkpointer():
                raise ValueError("boom")
        # the caught nested exception left the owner live and un-finalized
        assert current_checkpointer() is outer
        assert sample_dir.is_dir()
        assert not list(sample_dir.glob("ckpt-*.json"))
        await outer.tick()  # span session not wedged; Manual() never fires

    # the owner still fires exactly one agent_complete on its own clean exit
    assert sorted(p.name for p in sample_dir.glob("ckpt-*.json")) == ["ckpt-00001.json"]
    final = Checkpoint.model_validate_json((sample_dir / "ckpt-00001.json").read_text())
    assert final.trigger == "agent_complete"


# === _write_host_context: condensed events round-trip =======================


async def test_write_host_context_condenses_and_round_trips(tmp_path: Path) -> None:
    """Pooled ModelEvent inputs round-trip via expand_events; pool < total slots."""
    msg_sys: ChatMessage = ChatMessageSystem(content="sys")
    msg_u1: ChatMessage = ChatMessageUser(content="q1")
    msg_a1: ChatMessage = ChatMessageAssistant(content="a1")
    msg_u2: ChatMessage = ChatMessageUser(content="q2")
    msg_a2: ChatMessage = ChatMessageAssistant(content="a2")
    messages: list[ChatMessage] = [msg_sys, msg_u1, msg_a1, msg_u2, msg_a2]

    # Each ModelEvent carries the full prior history — 2 + 4 + 5 = 11 input
    # slots across 5 unique messages.
    events: list[Event] = [
        make_model_event([msg_sys, msg_u1]),
        make_model_event([msg_sys, msg_u1, msg_a1, msg_u2]),
        make_model_event(messages),
    ]

    work = tmp_path / "work"
    work.mkdir()
    cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=_fake_hydration(str(tmp_path / "ckpts"), str(work)),
        resume_checkpoint=None,
    )
    for event in events:
        cp._track_transcript_event(event, {})
    await cp._write_host_context(str(work), Store())

    assert (work / "events.json").is_file()
    assert (work / "events_data.json").is_file()
    assert (work / "attachments.json").is_file()
    assert (work / "store.json").is_file()

    events_json = (work / "events.json").read_text()
    data_json = (work / "events_data.json").read_text()

    # Pool dedup happened: 5 unique messages, not 11.
    pool = json.loads(data_json)
    assert len(pool["messages"]) == 5

    # Recovered events match the originals turn-for-turn.
    expanded = expand_events(events_json, data_json)
    model_events = [e for e in expanded if isinstance(e, ModelEvent)]
    assert [len(e.input) for e in model_events] == [2, 4, 5]


def _make_cp(**kwargs: object) -> _EnteredCheckpointer:
    # Unique per call so parallel xdist workers (and successive calls) don't
    # collide on the same checkpoint dirs.
    base = Path(tempfile.mkdtemp(prefix="cp-test-"))
    defaults: dict[str, object] = {
        "config": ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        "hydration": _fake_hydration(str(base / "ckpts"), str(base / "work")),
        "resume_checkpoint": None,
    }
    defaults.update(kwargs)
    cp = _EnteredCheckpointer(**defaults)  # type: ignore[arg-type]
    return cp


def test_transcript_store_dir_is_per_checkpointer_and_removed_on_close(
    tmp_path: Path,
) -> None:
    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    first = _make_cp(hydration=hydration)
    second = _make_cp(hydration=hydration)
    first_dir = Path(first._transcript_store_dir)
    second_dir = Path(second._transcript_store_dir)
    assert first_dir != second_dir
    assert (first_dir / "checkpoint_transcript.sqlite").exists()

    first.close()
    assert not first_dir.exists()
    assert (second_dir / "checkpoint_transcript.sqlite").exists()
    second.close()


def test_track_returns_initial_value(tmp_path: Path) -> None:
    """Without resume hydration, `track()` always returns initial_value."""
    cp = _make_cp()
    out = cp.track("attempt_count", lambda: 7, 0)
    assert out == 0


def test_track_duplicate_key_raises(tmp_path: Path) -> None:
    cp = _make_cp()
    cp.track("attempt_count", lambda: 1, 0)
    with pytest.raises(ValueError, match="unique"):
        cp.track("attempt_count", lambda: 2, 0)


async def _write_agent_state(
    tmp_path: Path, cp: _EnteredCheckpointer
) -> dict[str, object] | None:
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())
    agent_state = work / "agent_state.json"
    if not agent_state.exists():
        return None
    return json.loads(agent_state.read_text())


async def test_track_single_key_writes_file(tmp_path: Path) -> None:
    """Registered callback's return value lands in agent_state.json."""
    cp = _make_cp()
    value = 3
    cp.track("attempt_count", lambda: value, 0)

    assert await _write_agent_state(tmp_path, cp) == {"attempt_count": 3}


async def test_track_messages_via_track(tmp_path: Path) -> None:
    """Messages persist via `track('messages', ...)` — Pydantic model lists serialize."""
    cp = _make_cp()
    messages: list[ChatMessage] = [
        ChatMessageSystem(content="sys"),
        ChatMessageUser(content="hi"),
    ]
    cp.track(
        "messages",
        lambda: messages,
        messages,
        value_type=list[ChatMessage],
    )

    state = await _write_agent_state(tmp_path, cp)
    assert state is not None
    assert "messages" in state
    messages_state = state["messages"]
    assert isinstance(messages_state, list)
    assert [m["role"] for m in messages_state] == ["system", "user"]
    assert [m["content"] for m in messages_state] == ["sys", "hi"]


async def test_track_multiple_keys_merge(tmp_path: Path) -> None:
    """Multiple registered keys merge into one top-level dict."""
    cp = _make_cp()
    cp.track("attempt_count", lambda: 3, 0)
    cp.track("phase", lambda: "explore", "")

    assert await _write_agent_state(tmp_path, cp) == {
        "attempt_count": 3,
        "phase": "explore",
    }


async def test_track_not_registered_no_file(tmp_path: Path) -> None:
    """Without any callback, agent_state.json is not written."""
    cp = _make_cp()

    assert await _write_agent_state(tmp_path, cp) is None


# === _write_host_context: assistant internal ================================


@contextmanager
def _populated_assistant_internal() -> Iterator[None]:
    """Populate anthropic assistant-internal state; reset on exit."""
    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.model._providers.anthropic import assistant_internal

    init_sample_assistant_internal()
    assistant_internal().thinking_blocks["h1"] = {
        "type": "thinking",
        "thinking": "hmm",
        "signature": "sig",
    }
    try:
        yield
    finally:
        init_sample_assistant_internal()


async def test_write_host_context_includes_assistant_internal(tmp_path: Path) -> None:
    """Provider-recorded state lands in assistant_internal.json and reads back."""
    from inspect_ai.util._checkpoint._layout import host_context

    with _populated_assistant_internal():
        cp = _make_cp()
        work = tmp_path / "work"
        work.mkdir()
        await cp._write_host_context(str(work), Store())

        data = json.loads((work / "assistant_internal.json").read_text())
        assert data["anthropic"]["thinking_blocks"]["h1"]["thinking"] == "hmm"
        assert host_context.read(str(work)).assistant_internal == data


async def test_write_host_context_skips_empty_assistant_internal(
    tmp_path: Path,
) -> None:
    """With nothing recorded, assistant_internal.json is not written."""
    from inspect_ai.model._assistant_internal import init_sample_assistant_internal
    from inspect_ai.util._checkpoint._layout import host_context

    init_sample_assistant_internal()
    cp = _make_cp()
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())

    assert not (work / "assistant_internal.json").exists()
    assert host_context.read(str(work)).assistant_internal is None


async def test_write_host_context_writes_raw_model_usage(tmp_path: Path) -> None:
    """Fire writes raw ModelUsage (not the metered number) and read() round-trips."""
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._limit import record_model_usage, token_limit

    usage = ModelUsage(input_tokens=10, output_tokens=3, total_tokens=13)
    with token_limit(100, type="output"):
        record_model_usage(usage)
        cp = _make_cp()
        work = tmp_path / "work"
        work.mkdir()
        await cp._write_host_context(str(work), Store())

    data = json.loads((work / "sample_runtime.json").read_text())
    assert data["token_usage"]["input_tokens"] == 10
    assert data["token_usage"]["output_tokens"] == 3
    assert data["token_usage"]["total_tokens"] == 13
    assert host_context.read(str(work)).sample_runtime == data


async def test_write_host_context_always_writes_sample_runtime(tmp_path: Path) -> None:
    """Zeros are written so presence means this checkpoint has runtime state."""
    from inspect_ai.util._checkpoint._layout import host_context

    cp = _make_cp()
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())

    data = host_context.read(str(work)).sample_runtime
    assert isinstance(data, dict)
    token_usage = data["token_usage"]
    assert isinstance(token_usage, dict)
    assert token_usage["total_tokens"] == 0


async def test_host_context_read_missing_sample_runtime_is_none(tmp_path: Path) -> None:
    """Pre-this-file checkpoints read as sample_runtime=None (legacy reset-to-0)."""
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._checkpoint._layout.host_context import SAMPLE_RUNTIME

    cp = _make_cp()
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())
    (work / SAMPLE_RUNTIME).unlink()
    assert host_context.read(str(work)).sample_runtime is None


async def test_host_context_read_refuses_symlinked_required_file(
    tmp_path: Path,
) -> None:
    """A symlink at ``store.json`` is refused rather than read through.

    The restored context comes from an untrusted repo; following the link
    would load an arbitrary host file into the sample Store.
    """
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._checkpoint._layout.host_context import STORE

    cp = _make_cp()
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())
    secret = tmp_path / "secret.json"
    secret.write_text('{"pwned": true}')
    (work / STORE).unlink()
    os.symlink(secret, work / STORE)

    with pytest.raises(RuntimeError, match="symlink"):
        host_context.read(str(work))


async def test_host_context_read_refuses_symlinked_optional_file(
    tmp_path: Path,
) -> None:
    """Optional files get the same no-follow treatment (not ``is_file()``)."""
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._checkpoint._layout.host_context import AGENT_STATE

    cp = _make_cp()
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())
    secret = tmp_path / "secret.json"
    secret.write_text('{"pwned": true}')
    os.symlink(secret, work / AGENT_STATE)

    with pytest.raises(RuntimeError, match="symlink"):
        host_context.read(str(work))


async def test_host_context_read_refuses_dangling_symlink(tmp_path: Path) -> None:
    """A dangling symlink is reported as a symlink, not as an absent optional file."""
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._checkpoint._layout.host_context import AGENT_STATE

    cp = _make_cp()
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())
    os.symlink(tmp_path / "does-not-exist.json", work / AGENT_STATE)

    with pytest.raises(RuntimeError, match="symlink"):
        host_context.read(str(work))


async def test_host_context_read_refuses_non_regular_file(tmp_path: Path) -> None:
    """A directory (or other non-regular entry) at a schema filename raises."""
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._checkpoint._layout.host_context import AGENT_STATE

    cp = _make_cp()
    work = tmp_path / "work"
    work.mkdir()
    await cp._write_host_context(str(work), Store())
    (work / AGENT_STATE).mkdir()

    with pytest.raises(RuntimeError, match="not a regular file"):
        host_context.read(str(work))


async def test_resume_for_scoring_over_limit_does_not_raise(tmp_path: Path) -> None:
    """resume_for_scoring reseeds over-limit usage without calling check()."""
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.util._limit import record_model_usage, token_limit

    with token_limit(10):
        record_model_usage(ModelUsage(total_tokens=11))
        from inspect_ai.util._checkpoint.sample_runtime import dump_sample_runtime

        payload = dump_sample_runtime()

    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    hydration.host.sample_runtime = payload
    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=ResumeCheckpoint(attempt="resume_for_scoring"),
    )
    with (
        token_limit(10) as limit,
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
    ):
        await setup.__aenter__()
        assert limit.usage == 11
        setup.close()


def _resume_over_limit(
    tmp_path: Path, on_resume: AsyncMock, kind: Literal["token", "time"] = "token"
) -> tuple[_CheckpointerSetup, HydrationResult, Limit]:
    """A normal resume whose checkpoint restores more than the returned limit allows."""
    from inspect_ai.model._model_output import ModelUsage
    from inspect_ai.util._checkpoint.sample_runtime import dump_sample_runtime
    from inspect_ai.util._limit import record_model_usage, time_limit, token_limit

    payload: JsonValue
    limit: Limit
    if kind == "token":
        with token_limit(10):
            record_model_usage(ModelUsage(total_tokens=11))
            payload = dump_sample_runtime()
        limit = token_limit(10)
    else:
        payload = {"time_elapsed": 45.0}
        limit = time_limit(30)

    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    hydration.host.sample_runtime = payload
    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(
            trigger=TurnInterval(every=1), on_resume=on_resume
        ),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=ResumeCheckpoint(attempt="resume"),
    )
    return setup, hydration, limit


@pytest.mark.parametrize("kind", ["token", "time"])
async def test_resume_over_limit_is_a_scoring_resume_that_ends_on_the_limit(
    tmp_path: Path, kind: Literal["token", "time"]
) -> None:
    """The agent is told to restore and return; the limit is raised as it leaves."""
    from inspect_ai.event._sample_limit import SampleLimitEvent
    from inspect_ai.util._limit import LimitExceededError

    on_resume = AsyncMock(return_value=None)
    setup, hydration, limit_scope = _resume_over_limit(tmp_path, on_resume, kind)
    recorded = Transcript()
    init_transcript(recorded)
    with (
        limit_scope,
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.sample_state",
            return_value=MagicMock(),
        ),
    ):
        cp = await setup.__aenter__()
        assert cp.attempt == "resume_for_scoring"
        # a spent deadline left armed would cancel the scope here
        await anyio.sleep(0.05)
        with pytest.raises(LimitExceededError) as exc_info:
            await setup.__aexit__(None, None, None)
        # raised once
        await setup.__aexit__(None, None, None)
    assert exc_info.value.type == kind
    limit, resume = [
        e for e in recorded.events if isinstance(e, (SampleLimitEvent, InfoEvent))
    ]
    assert isinstance(limit, SampleLimitEvent) and limit.type == kind
    assert isinstance(resume, InfoEvent) and resume.source == "checkpoint"
    assert resume.data == {
        "event": "resume",
        "attempt": "resume_for_scoring",
        "report": None,
    }
    on_resume.assert_awaited_once_with(ANY, "resume_for_scoring")
    setup.close()


async def test_resume_over_limit_does_not_replace_the_agents_own_error(
    tmp_path: Path,
) -> None:
    setup, hydration, limit_scope = _resume_over_limit(
        tmp_path, AsyncMock(return_value=None)
    )
    init_transcript(Transcript())
    with (
        limit_scope,
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.sample_state",
            return_value=MagicMock(),
        ),
    ):
        await setup.__aenter__()
        await setup.__aexit__(RuntimeError, RuntimeError("agent failed"), None)
    setup.close()


def test_track_noop_session() -> None:
    """`_NoopCheckpointer.track()` returns initial_value and never registers."""
    cp = _NoopCheckpointer()
    out = cp.track("attempt_count", lambda: 42, 0)
    assert out == 0


def test_attempt_noop_initial() -> None:
    assert _NoopCheckpointer().attempt == "initial"


def test_noop_checkpointer_restored_is_none() -> None:
    from inspect_ai.util._checkpoint.checkpointer_noop import _NoopCheckpointer

    assert _NoopCheckpointer().restored is None


def test_attempt_reflects_resume_checkpoint() -> None:
    from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint

    assert _make_cp().attempt == "initial"
    assert (
        _make_cp(
            resume_checkpoint=ResumeCheckpoint(attempt="resume"),
        ).attempt
        == "resume"
    )
    assert (
        _make_cp(
            resume_checkpoint=ResumeCheckpoint(attempt="resume_for_scoring"),
        ).attempt
        == "resume_for_scoring"
    )


async def test_setup_aenter_defers_io_setup(tmp_path: Path) -> None:
    """All I/O setup (incl. sandbox loop) runs in _CheckpointerSetup.__aenter__."""
    from unittest.mock import AsyncMock, MagicMock

    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(
            trigger=TurnInterval(every=1),
            sandbox_snapshots={"web": SandboxSnapshotConfig(paths=["/var/www"])},
        ),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
    )

    from inspect_ai.util._subprocess import ExecResult

    fake_env = MagicMock()
    # Even a config-specified sandbox runs one resolution exec (home + XDG
    # cache) so the cache dir can be excluded; canned `home\ncache` output.
    fake_env.exec = AsyncMock(
        return_value=ExecResult(
            success=True, returncode=0, stdout="/root\n/root/.cache", stderr=""
        )
    )
    fake_sample_state = MagicMock(restic_password="pwd")
    sample_ckpt_path = str(tmp_path / "ckpts" / "s__0")

    # Live-sandbox set drives hydration; "web" has an explicit config entry.
    from inspect_ai.util._sandbox.context import sandbox_environments_context_var

    sandbox_token = sandbox_environments_context_var.set({"web": fake_env})

    with (
        patch(
            "inspect_ai.util._checkpoint.hydrate.ensure_sample_checkpoints_dir",
            new=AsyncMock(return_value=sample_ckpt_path),
        ) as ensure_ckpt,
        patch(
            "inspect_ai.util._checkpoint.hydrate.ensure_context_dir",
            new=AsyncMock(return_value=f"{sample_ckpt_path}/context"),
        ) as ensure_ctx,
        patch(
            "inspect_ai.util._checkpoint.hydrate.ensure_restic_config",
            new=AsyncMock(return_value=fake_sample_state),
        ) as ensure_config_mock,
        patch(
            "inspect_ai.util._checkpoint.hydrate.resolve_restic",
            new=AsyncMock(return_value=Path("/fake/restic")),
        ) as resolve,
        patch(
            "inspect_ai.util._checkpoint.hydrate.init_repo",
            new=AsyncMock(),
        ) as init_host,
        patch(
            "inspect_ai.util._checkpoint.hydrate.sandbox",
            return_value=fake_env,
        ) as get_sandbox,
        patch(
            "inspect_ai.util._checkpoint._snapshot.restic.inject_restic",
            new=AsyncMock(),
        ) as inject,
        patch(
            "inspect_ai.util._checkpoint._snapshot.restic.init_sandbox_repo",
            new=AsyncMock(),
        ) as init_sandbox,
    ):
        io_mocks = (
            ensure_ckpt,
            ensure_ctx,
            ensure_config_mock,
            resolve,
            init_host,
            get_sandbox,
            inject,
            init_sandbox,
        )
        for m in io_mocks:
            m.assert_not_called()

        async with setup as cp:
            assert isinstance(cp, _EnteredCheckpointer)
            # __aenter__ ran every I/O step exactly once
            ensure_ckpt.assert_awaited_once()
            ensure_ctx.assert_awaited_once()
            ensure_config_mock.assert_awaited_once()
            resolve.assert_awaited_once()
            init_host.assert_awaited_once()
            get_sandbox.assert_called_once_with("web")
            inject.assert_awaited_once_with(fake_env)
            init_sandbox.assert_awaited_once_with(fake_env, "pwd")

        call_counts = [m.call_count for m in io_mocks]
        async with setup as cp2:
            assert cp2 is cp
            assert [m.call_count for m in io_mocks] == call_counts

    sandbox_environments_context_var.reset(sandbox_token)


async def test_write_host_context_exports_transcript_store_attachments(
    tmp_path: Path,
) -> None:
    attachments = {"abc123": "data:image/png;base64,iVBORw0", "def456": "long-text"}

    work = tmp_path / "work"
    work.mkdir()
    cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=_fake_hydration(str(tmp_path / "ckpts"), str(work)),
        resume_checkpoint=None,
    )
    cp._transcript_store.merge_attachments(attachments)
    await cp._write_host_context(str(work), Store())

    assert json.loads((work / "attachments.json").read_text()) == attachments


async def test_write_host_context_accumulates_across_fires(tmp_path: Path) -> None:
    """Each fire processes only the new event slice; pool + events grow append-only."""
    msg_sys: ChatMessage = ChatMessageSystem(content="sys")
    msg_u1: ChatMessage = ChatMessageUser(content="q1")
    msg_a1: ChatMessage = ChatMessageAssistant(content="a1")
    msg_u2: ChatMessage = ChatMessageUser(content="q2")

    fire1_events: list[Event] = [
        make_model_event([msg_sys, msg_u1]),
        make_model_event([msg_sys, msg_u1, msg_a1]),
    ]
    fire2_events: list[Event] = [
        make_model_event([msg_sys, msg_u1, msg_a1, msg_u2]),
    ]

    work = tmp_path / "work"
    work.mkdir()
    init_transcript(Transcript(bounded=False))
    cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=_fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "context")),
        resume_checkpoint=None,
    )
    try:
        cp.track("messages", lambda: [msg_sys], [msg_sys], value_type=list[ChatMessage])
        store = Store()
        store.set("store_message", msg_sys)
        for event in fire1_events:
            cp._track_transcript_event(event, {})
        await cp._write_host_context(str(work), store)
        store_json = json.loads((work / "store.json").read_text())
        agent_state = json.loads((work / "agent_state.json").read_text())
        events = json.loads((work / "events.json").read_text())
        events_data = json.loads((work / "events_data.json").read_text())
        attachments = json.loads((work / "attachments.json").read_text())
        assert store_json["store_message"]["role"] == "system"
        assert agent_state["messages"][0]["role"] == "system"
        assert isinstance(events, list)
        assert set(events_data) >= {"messages", "calls"}
        assert isinstance(attachments, dict)
        pool_after_1 = events_data["messages"]
        events_after_1 = json.loads((work / "events.json").read_text())
        assert len(pool_after_1) == 3  # sys, u1, a1
        assert len(events_after_1) == 2

        for event in fire2_events:
            cp._track_transcript_event(event, {})
        await cp._write_host_context(str(work), Store())
        pool_after_2 = json.loads((work / "events_data.json").read_text())["messages"]
        events_after_2 = json.loads((work / "events.json").read_text())
        # Append-only: pool grew by exactly one (u2); first 3 entries unchanged.
        assert pool_after_2[:3] == pool_after_1
        assert len(pool_after_2) == 4
        assert events_after_2[:2] == events_after_1
        assert len(events_after_2) == 3
    finally:
        cp.close()

    # Full round-trip still works on the cumulative output.
    expanded = expand_events(
        (work / "events.json").read_text(),
        (work / "events_data.json").read_text(),
    )
    model_events = [e for e in expanded if isinstance(e, ModelEvent)]
    assert [len(e.input) for e in model_events] == [2, 3, 4]


def test_track_consumes_hydrated_agent_state(tmp_path: Path) -> None:
    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    hydration.host.agent_state = {"phase": "resume", "other": "kept"}
    cp = _make_cp(hydration=hydration)

    assert cp.track("phase", lambda: "fresh", "fresh") == "resume"

    assert "phase" not in cp._agent_state
    assert cp._agent_state == {"other": "kept"}


def test_seed_transcript_store_uses_history_provider_for_truncated_transcript(
    tmp_path: Path,
) -> None:
    provider_events = [
        InfoEvent(uuid=f"provider-event-{index}", data=f"from-provider-{index}")
        for index in range(3)
    ]
    provider = FakeTranscriptHistoryProvider(provider_events)
    fake_transcript = Transcript(
        bounded=True,
        resident_tail=1,
        history_provider=provider,
    )
    for event in provider_events:
        fake_transcript._event(event)
    assert fake_transcript.history.resident_events_truncated is True

    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
        return_value=fake_transcript,
    ):
        cp = _make_cp(
            hydration=_fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work")),
        )

    work = tmp_path / "snapshot"
    work.mkdir()
    _write_transcript_files(cp._transcript_store, work)
    cp.close()

    events = json.loads((work / "events.json").read_text())
    assert [event["data"] for event in events] == [
        "from-provider-0",
        "from-provider-1",
        "from-provider-2",
    ]


def test_checkpointer_closes_store_when_transcript_seed_fails(tmp_path: Path) -> None:
    fake_transcript = Transcript(bounded=True, resident_tail=0)
    fake_transcript._event(InfoEvent(data="evicted"))
    assert fake_transcript.history.resident_events_truncated is True

    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
        return_value=fake_transcript,
    ):
        with pytest.raises(RuntimeError, match="Cannot seed transcript events"):
            _make_cp(
                hydration=_fake_hydration(
                    str(tmp_path / "ckpts"), str(tmp_path / "work")
                ),
            )


async def test_checkpointer_setup_resets_transcript_store_after_seed_failure(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    checkpoints = tmp_path / "ckpts"
    work.mkdir()
    checkpoints.mkdir()
    fake_transcript = Transcript(bounded=False)
    fake_transcript._event(InfoEvent(uuid="seeded", data="seeded"))
    hydration = _fake_hydration(str(checkpoints), str(work))
    calls = 0

    def fail_once_merge_event(self: TranscriptEventStore, *args: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            original_merge_event(self, *args)  # type: ignore[arg-type]
            raise RuntimeError("seed failed")
        original_merge_event(self, *args)  # type: ignore[arg-type]

    original_merge_event = TranscriptEventStore.merge_event
    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
    )

    with (
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
            return_value=fake_transcript,
        ),
        patch.object(TranscriptEventStore, "merge_event", fail_once_merge_event),
    ):
        with pytest.raises(RuntimeError, match="seed failed"):
            await setup.__aenter__()

        cp = await setup.__aenter__()
        assert isinstance(cp, _EnteredCheckpointer)
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        await cp._write_host_context(str(snapshot), Store())
        setup.close()

    events = json.loads((snapshot / "events.json").read_text())
    assert [event["data"] for event in events] == ["seeded"]


async def test_fire_retains_attachment_from_evicted_event(
    tmp_path: Path,
) -> None:
    transcript = Transcript(bounded=True, resident_tail=1, log_model_api=True)
    cp = _make_cp(
        hydration=_fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    )
    payload = "evicted payload" * 100
    evicted = ModelEvent(
        uuid="evicted",
        model="mockllm/model",
        input=[ChatMessageUser(content="question")],
        tools=[],
        tool_choice="none",
        config=GenerateConfig(),
        output=ModelOutput.from_content("mockllm/model", "answer"),
    )
    evicted.call = ModelCall.create(
        {"messages": [{"role": "user", "content": payload}]}, None
    )

    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
        return_value=transcript,
    ):
        transcript._subscribe_store(cp._track_transcript_event)
        transcript._event(evicted)
        transcript._event(InfoEvent(data="resident"))

    assert transcript.history.resident_events == [transcript.history.last_event]
    assert transcript.attachments == {}

    work = tmp_path / "snapshot"
    work.mkdir()
    await cp._write_host_context(str(work), Store())
    cp.close()

    attachments = json.loads((work / "attachments.json").read_text())
    assert payload in attachments.values()


async def test_checkpointer_setup_close_unsubscribes_and_closes_store(
    tmp_path: Path,
) -> None:
    fake_transcript = Transcript(bounded=False)

    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
    )
    # Store-lifecycle test only: suppress the clean-exit finalize so the
    # `async with setup` exits don't fire an `agent_complete` checkpoint
    # (which would emit extra transcript events). Finalize is covered by
    # the dedicated `__aexit__` tests below.
    setup._finalized = True
    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    Path(hydration.sample_checkpoints_dir).mkdir(parents=True)
    Path(hydration.context_dir).mkdir(parents=True)

    with (
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
            return_value=fake_transcript,
        ),
    ):
        async with setup as cp:
            assert isinstance(cp, _EnteredCheckpointer)
            fake_transcript._event(InfoEvent(data="during"))
            assert cp._transcript_store.counts().events == 1
        fake_transcript._event(InfoEvent(data="between"))
        assert cp._transcript_store.counts().events == 2

        async with setup as cp2:
            assert cp2 is cp
            fake_transcript._event(InfoEvent(data="again"))
            assert cp._transcript_store.counts().events == 3

        setup.close()
        assert setup._cached is None
        fake_transcript._event(InfoEvent(data="after-close"))
        setup.close()


@contextmanager
def _patch_staging_cache_dir(tmp_path: Path) -> Iterator[None]:
    """Redirect the staging dir's cache root to a tmp directory."""

    def fake_cache_dir(subdir: str | None) -> Path:
        d = tmp_path / "cache" / (subdir or "")
        d.mkdir(parents=True, exist_ok=True)
        return d

    with patch(
        "inspect_ai.util._checkpoint._layout.staging_dir.inspect_cache_dir",
        side_effect=fake_cache_dir,
    ):
        yield


async def _remote_setup_with_staging(
    tmp_path: Path,
) -> tuple[_CheckpointerSetup, Path]:
    """A setup whose (faked) hydration staged through a real staging dir.

    The staging dir holds a payload file, standing in for the restic
    packs egress uploaded to the remote destination during the sample.
    """
    log_location = "s3://bucket/t.eval"
    staging = Path(await ensure_sample_staging_dir(log_location, "s", 0))
    (staging / "pack").write_bytes(b"x" * 1024)
    hydration = _fake_hydration(
        "s3://bucket/t.checkpoints/s__0",
        str(staging / "context"),
        staging_dir=str(staging),
    )
    Path(hydration.context_dir).mkdir(parents=True)
    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        log_location=log_location,
        sample_id="s",
        epoch=0,
    )
    # Suppress the clean-exit finalize; staging teardown is what is
    # under test, and finalize is covered by its own tests.
    setup._finalized = True
    return setup, staging


async def _enter_remote(setup: _CheckpointerSetup, staging: Path) -> None:
    hydration = _fake_hydration(
        "s3://bucket/t.checkpoints/s__0",
        str(staging / "context"),
        staging_dir=str(staging),
    )
    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
        return_value=hydration,
    ):
        await setup.__aenter__()


async def _teardown(setup: _CheckpointerSetup) -> None:
    """Sample teardown as `active_sample` runs it: close, then cleanup."""
    setup.close()
    await cleanup_checkpointer_staging(setup)


async def test_cleanup_staging_removes_staging_dir_at_teardown(
    tmp_path: Path,
) -> None:
    # Part 1 of #5954: staging must survive re-entry within the sample
    # (only teardown knows the sample will not enter again) and be
    # removed when the sample is fully done.
    with _patch_staging_cache_dir(tmp_path):
        setup, staging = await _remote_setup_with_staging(tmp_path)
        await _enter_remote(setup, staging)
        await setup.__aexit__(None, None, None)
        assert staging.is_dir()
        await _enter_remote(setup, staging)
        await setup.__aexit__(None, None, None)
        assert staging.is_dir()

        await _teardown(setup)
        assert not staging.exists()
        # Idempotent: a second teardown is a no-op.
        await _teardown(setup)


async def test_cleanup_staging_removes_staging_dir_after_error(
    tmp_path: Path,
) -> None:
    # An errored sample does not keep staging for `retry_on_error`:
    # resume repopulates it from the destination, and uncommitted
    # staging must not become the resumed state.
    with _patch_staging_cache_dir(tmp_path):
        setup, staging = await _remote_setup_with_staging(tmp_path)
        await _enter_remote(setup, staging)
        await setup.__aexit__(RuntimeError, RuntimeError("agent failed"), None)
        assert staging.is_dir()

        await _teardown(setup)
        assert not staging.exists()


async def test_cleanup_staging_removes_staging_after_attempt_replacement(
    tmp_path: Path,
) -> None:
    # `retry_on_error` replaces the setup on `ActiveSample` without
    # closing the previous attempt's. If attempt 1 staged and the
    # replacement setup fails before entering, teardown holds a
    # never-entered setup; cleanup is keyed by sample, so it still
    # removes attempt 1's staging.
    with _patch_staging_cache_dir(tmp_path):
        attempt1, staging = await _remote_setup_with_staging(tmp_path)
        await _enter_remote(attempt1, staging)
        await attempt1.__aexit__(RuntimeError, RuntimeError("agent failed"), None)
        assert staging.is_dir()

        attempt2 = _CheckpointerSetup(
            config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
            log_location="s3://bucket/t.eval",
            sample_id="s",
            epoch=0,
        )
        await _teardown(attempt2)
        assert not staging.exists()


async def test_cleanup_staging_failure_does_not_raise(
    tmp_path: Path,
) -> None:
    # Teardown must not mask the sample's own outcome; a leftover
    # staging dir is cleared before any resume or fresh re-run.
    with _patch_staging_cache_dir(tmp_path):
        setup, staging = await _remote_setup_with_staging(tmp_path)
        await _enter_remote(setup, staging)
        with patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.clear_sample_staging_dir",
            side_effect=OSError("disk busy"),
        ):
            await _teardown(setup)
        assert setup._cached is None
        assert staging.is_dir()


async def test_active_sample_teardown_cleanup_survives_cancellation(
    tmp_path: Path,
) -> None:
    # Staging cleanup at teardown is shielded: cancelling the sample
    # must not skip it (teardown waits for the deletion, Ctrl-C
    # included).
    from inspect_ai.dataset import Sample
    from inspect_ai.log._samples import active_sample

    events: list[str] = []

    class _FakeSetup:
        async def __aenter__(self) -> Checkpointer:
            raise AssertionError("not entered in this test")

        async def __aexit__(self, *exc: object) -> None:
            return None

        def close(self) -> None:
            events.append("closed")

        def current(self) -> Checkpointer | None:
            return None

    async def _slow_cleanup(setup: object) -> None:
        await anyio.sleep(0)
        events.append("cleaned")

    with (
        patch(
            "inspect_ai.log._samples.create_checkpointer",
            return_value=_FakeSetup(),
        ),
        patch(
            "inspect_ai.log._samples.cleanup_checkpointer_staging",
            side_effect=_slow_cleanup,
        ),
    ):
        with anyio.CancelScope() as scope:
            async with active_sample(
                task="t",
                log_location=str(tmp_path / "t.eval"),
                model="mockllm/model",
                sample=Sample(id=1, input="hi"),
                epoch=0,
                message_limit=None,
                token_limit=None,
                cost_limit=None,
                time_limit=None,
                working_limit=None,
                fails_on_error=False,
                transcript=Transcript(),
                eval_id="eval-1",
                sample_uuid="sample-uuid-1",
            ):
                scope.cancel()
    assert events == ["closed", "cleaned"]


async def test_checkpointer_setup_reconstruct_preserves_transcript_store(
    tmp_path: Path,
) -> None:
    fake_transcript = Transcript(bounded=False)
    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    Path(hydration.sample_checkpoints_dir).mkdir(parents=True)
    Path(hydration.context_dir).mkdir(parents=True)
    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
    )
    # Store-lifecycle test only: suppress the clean-exit finalize so the
    # `async with setup` exits don't fire an `agent_complete` checkpoint
    # (which would emit extra transcript events). Finalize is covered by
    # the dedicated `__aexit__` tests below.
    setup._finalized = True

    with (
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
            return_value=fake_transcript,
        ),
    ):
        async with setup as first:
            assert isinstance(first, _EnteredCheckpointer)
            first._track_transcript_event(InfoEvent(data="first"), {})

        async with setup as second:
            assert isinstance(second, _EnteredCheckpointer)
            second._track_transcript_event(InfoEvent(data="second"), {})
            work = tmp_path / "snapshot"
            work.mkdir()
            await second._write_host_context(str(work), Store())

    events = json.loads((work / "events.json").read_text())
    assert [event["data"] for event in events] == ["first", "second"]


# === __aexit__ finalize: scoring-phase-resume handoff ========================
#
# On a clean agent exit the setup fires a final "agent_complete" checkpoint and
# a later scoring crash can resume into `"resume_for_scoring"` and skip
# the agent loop. These tests pin the gating: finalize fires iff the cm was
# entered, exited cleanly, isn't already a scoring-phase resume, and hasn't
# already finalized.


@contextmanager
def _finalize_setup(
    tmp_path: Path,
    *,
    attempt: Literal["initial", "resume", "resume_for_scoring"] | None = None,
    agent_state: dict[str, JsonValue] | None = None,
) -> Iterator[_CheckpointerSetup]:
    """Yield a patched `_CheckpointerSetup`.

    `hydrate` and `transcript` are stubbed (no real I/O). Pass `attempt`
    to simulate a resumed session, and `agent_state` for the tracked state
    it restores.
    """
    fake_transcript = Transcript(bounded=False)
    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    hydration.host.agent_state = agent_state
    Path(hydration.sample_checkpoints_dir).mkdir(parents=True)
    Path(hydration.context_dir).mkdir(parents=True)
    resume = ResumeCheckpoint(attempt=attempt) if attempt is not None else None
    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=resume,
    )
    with (
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
            return_value=fake_transcript,
        ),
    ):
        yield setup


async def test_finalize_fires_agent_complete(
    tmp_path: Path,
) -> None:
    with _finalize_setup(tmp_path) as setup:
        fire = AsyncMock()
        with patch.object(_EnteredCheckpointer, "_fire", fire):
            async with setup as cp:
                assert isinstance(cp, _EnteredCheckpointer)
        # clean exit → one forced final fire
        fire.assert_awaited_once_with("agent_complete", final=True)


async def test_finalize_skipped_when_exception_propagates(tmp_path: Path) -> None:
    with _finalize_setup(tmp_path) as setup:
        fire = AsyncMock()
        with patch.object(_EnteredCheckpointer, "_fire", fire):
            with pytest.raises(RuntimeError, match="boom"):
                async with setup as cp:
                    assert isinstance(cp, _EnteredCheckpointer)
                    raise RuntimeError("boom")
        # agent raised — the final fire should not run
        fire.assert_not_awaited()


async def test_finalize_skipped_for_scoring_phase_resume(tmp_path: Path) -> None:
    with _finalize_setup(tmp_path, attempt="resume_for_scoring") as setup:
        fire = AsyncMock()
        with patch.object(_EnteredCheckpointer, "_fire", fire):
            async with setup as cp:
                assert isinstance(cp, _EnteredCheckpointer)
        # latest checkpoint is already agent_complete — don't re-fire
        assert cp.attempt == "resume_for_scoring"
        fire.assert_not_awaited()


async def test_finalize_attempts_final_fire_even_when_tolerated_failure(
    tmp_path: Path,
) -> None:
    with _finalize_setup(tmp_path) as setup:
        fire = AsyncMock()
        with patch.object(_EnteredCheckpointer, "_fire", fire):
            async with setup as cp:
                assert isinstance(cp, _EnteredCheckpointer)
                # stand in for a tolerated fire failure: `_fire` swallows the
                # error but leaves the failure count non-zero
                fire.side_effect = lambda *a, **k: setattr(
                    cp, "_consecutive_failures", 1
                )
        # final fire was attempted; no separate marker is written.
        fire.assert_awaited_once_with("agent_complete", final=True)


async def test_finalize_idempotent_across_reentry(tmp_path: Path) -> None:
    with _finalize_setup(tmp_path) as setup:
        fire = AsyncMock()
        with patch.object(_EnteredCheckpointer, "_fire", fire):
            async with setup as cp:
                assert isinstance(cp, _EnteredCheckpointer)
            async with setup as cp2:
                # cached re-entry returns the same checkpointer
                assert cp2 is cp
        # only the first clean exit finalizes
        fire.assert_awaited_once_with("agent_complete", final=True)


async def test_final_checkpoint_of_a_resumed_bridge_without_a_generation_keeps_its_state(
    tmp_path: Path,
) -> None:
    """A bridge resumed and finished before a generation writes the state it restored.

    The final checkpoint holds the restored main thread and output, matching
    the tracking state it also holds, while the scaffold starts from its
    initial prompt.
    """
    task = ChatMessageUser(content="Main task.")
    answer = ChatMessageAssistant(content="Unique main answer.")
    recording = RecordingCheckpointer()
    bridge = AgentBridge(AgentState(messages=[task]), checkpointer=recording)
    await bridge._track_state([task], ModelOutput.from_message(answer), [])
    written = tmp_path / "written"
    written.mkdir()

    async def write(cp: _EnteredCheckpointer, trigger: str, *, final: bool) -> None:
        await cp._write_host_context(str(written), Store())

    with _finalize_setup(
        tmp_path, attempt="resume", agent_state=recording.snapshot()
    ) as setup:
        with patch.object(_EnteredCheckpointer, "_fire", write):
            async with setup as cp:
                resumed = AgentBridge(AgentState(messages=[task]), checkpointer=cp)
                assert [m.id for m in resumed.state.messages] == [task.id]

    agent_state = json.loads((written / "agent_state.json").read_text())
    assert [m["id"] for m in agent_state["bridge_messages"]] == [task.id, answer.id]
    output = ModelOutput.model_validate(agent_state["bridge_output"])
    assert output.message.id == answer.id
    assert output.completion == answer.text
    assert agent_state["bridge_placement"]["tracking"] is not None


async def test_resume_ignores_transcript_store_restored_into_context_dir(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    restored_store = TranscriptEventStore(
        work / "checkpoint_transcript.sqlite", reset=True
    )
    restored_store.merge_event(InfoEvent(data="orphan"), lambda _: None)
    restored_store.close()

    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(work))
    hydration.host.condensed_events = [InfoEvent(data="committed")]
    fake_transcript = Transcript(bounded=False)
    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        log_location=str(tmp_path / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=ResumeCheckpoint(attempt="resume"),
    )

    with (
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
            return_value=hydration,
        ),
        patch(
            "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
            return_value=fake_transcript,
        ),
    ):
        cp = await setup.__aenter__()
        assert isinstance(cp, _EnteredCheckpointer)
        cp._track_transcript_event(InfoEvent(data="new"), {})
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        await cp._write_host_context(str(snapshot), Store())
        setup.close()

    events = json.loads((snapshot / "events.json").read_text())
    # The resume InfoEvent is emitted before _EnteredCheckpointer is constructed,
    # so it lands in the transcript and is seeded into the transcript store.
    data_values = [event["data"] for event in events]
    assert data_values[0] == "committed"
    assert isinstance(data_values[1], dict) and data_values[1].get("event") == "resume"
    assert data_values[2] == "new"


def test_resume_seed_skips_restored_resident_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    restored = InfoEvent(uuid="restored", data="committed")
    fake_transcript = Transcript([restored], bounded=False)
    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    hydration.host.condensed_events = [restored]

    monkeypatch.setattr(
        "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
        lambda: fake_transcript,
    )

    cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=hydration,
        resume_checkpoint=ResumeCheckpoint(attempt="resume"),
    )
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    _write_transcript_files(cp._transcript_store, snapshot)
    cp.close()

    events = json.loads((snapshot / "events.json").read_text())
    assert [event["uuid"] for event in events] == ["restored"]
    assert [event["data"] for event in events] == ["committed"]


def test_checkpointer_tracks_event_emitted_during_history_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    callbacks: list[Callable[[Event, Mapping[str, str]], None]] = []
    emitted = InfoEvent(uuid="during-seed", data="during-seed")

    def subscribe(
        callback: Callable[[Event, Mapping[str, str]], None],
    ) -> Callable[[], None]:
        callbacks.append(callback)
        return lambda: callbacks.remove(callback)

    class Provider:
        def export_transcript_events(
            self, transcript_store: TranscriptEventStore
        ) -> int:
            for callback in callbacks:
                callback(emitted, {})
            return 0

    class History:
        resident_events: list[Event] = []
        resident_events_truncated = True

        def __init__(self, provider: Provider) -> None:
            self.provider = provider

    class ExportingTranscript:
        attachments: dict[str, str] = {}

        def __init__(self, provider: Provider) -> None:
            self.history = History(provider)

        def _subscribe_store(
            self, callback: Callable[[Event, Mapping[str, str]], None]
        ) -> Callable[[], None]:
            return subscribe(callback)

    provider = Provider()
    fake_transcript = ExportingTranscript(provider)
    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "work"))
    monkeypatch.setattr(
        "inspect_ai.util._checkpoint.checkpointer_impl.transcript",
        lambda: fake_transcript,
    )

    cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=hydration,
        resume_checkpoint=None,
    )
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    _write_transcript_files(cp._transcript_store, snapshot)
    cp.close()

    events = json.loads((snapshot / "events.json").read_text())
    assert [event["data"] for event in events] == ["during-seed"]


async def test_resume_seed_preserves_message_pool_positions(tmp_path: Path) -> None:
    msg_sys: ChatMessage = ChatMessageSystem(content="sys")
    msg_u1: ChatMessage = ChatMessageUser(content="q1")
    msg_a1: ChatMessage = ChatMessageAssistant(content="a1")
    msg_u2: ChatMessage = ChatMessageUser(content="q2")

    first_work = tmp_path / "first"
    first_work.mkdir()
    first_cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=_fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "state1")),
        resume_checkpoint=None,
    )
    first_cp._track_transcript_event(make_model_event([msg_sys, msg_u1, msg_a1]), {})
    await first_cp._write_host_context(str(first_work), Store())

    from inspect_ai.util._checkpoint._layout import host_context

    first_context = host_context.read(str(first_work))
    assert len(first_context.condensed_events) == 1

    hydration = _fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "state2"))
    hydration.host.condensed_events = first_context.condensed_events
    hydration.host.msg_pool = first_context.msg_pool
    hydration.host.call_pool = first_context.call_pool
    resumed_cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=hydration,
        resume_checkpoint=None,
    )

    resumed_work = tmp_path / "resumed"
    resumed_work.mkdir()
    resumed_cp._track_transcript_event(make_model_event([msg_u2]), {})
    await resumed_cp._write_host_context(str(resumed_work), Store())

    resumed_data = json.loads((resumed_work / "events_data.json").read_text())
    assert len(resumed_data["messages"]) == 4
    expanded = expand_events(
        (resumed_work / "events.json").read_text(),
        (resumed_work / "events_data.json").read_text(),
    )
    model_events = [event for event in expanded if isinstance(event, ModelEvent)]
    assert [len(event.input) for event in model_events] == [3, 1]
    assert [message.content for message in model_events[0].input] == ["sys", "q1", "a1"]
    assert [message.content for message in model_events[1].input] == ["q2"]


async def test_materialize_pooled_model_event_expands_seed_payload(
    tmp_path: Path,
) -> None:
    from inspect_ai.event._pool import materialize_pooled_events
    from inspect_ai.util._checkpoint._layout import host_context

    msg_sys: ChatMessage = ChatMessageSystem(content="sys")
    msg_user: ChatMessage = ChatMessageUser(content="question")
    call_request = {"messages": [{"role": "user", "content": "question"}]}
    restored = make_model_event(
        [msg_sys, msg_user],
        uuid="restored-model",
        call=ModelCall.create(call_request, None),
    )

    work = tmp_path / "work"
    work.mkdir()
    cp = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=_fake_hydration(str(tmp_path / "ckpts"), str(tmp_path / "state")),
        resume_checkpoint=None,
    )
    cp._track_transcript_event(restored, {})
    await cp._write_host_context(str(work), Store())
    cp.close()

    context = host_context.read(str(work))
    condensed = context.condensed_events[0]
    assert isinstance(condensed, ModelEvent)
    assert condensed.input_refs is not None
    assert condensed.call is not None
    assert condensed.call.call_refs is not None

    materialized = materialize_pooled_events(
        context.condensed_events,
        context.msg_pool,
        context.call_pool,
    )
    assert len(materialized) == 1
    seeded_model = materialized[0]
    assert isinstance(seeded_model, ModelEvent)
    assert seeded_model.input_refs is None
    assert [message.content for message in seeded_model.input] == ["sys", "question"]
    assert seeded_model.call is not None
    assert seeded_model.call.call_refs is None
    assert seeded_model.call.request == call_request


async def test_resume_delivers_restored_events_with_attachments_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restored events reach subscribers and resident readers resolved.

    The checkpoint stores long text and images as ``attachment://`` refs.
    Transcript subscribers (the sample buffer, hooks, the ACP router) and
    readers of the resident events must see the content, as they do for
    live events, except the model call, which stays condensed; the next
    checkpoint must still hold it.
    """
    from types import SimpleNamespace

    from inspect_ai.agent._acp.event_mapping import _AcpEventRouter
    from inspect_ai.agent._acp.transport_live import LiveAcpTransport
    from inspect_ai.event._pool import materialize_pooled_events
    from inspect_ai.log._condense import resolve_events_attachments
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._checkpoint.hydrate import _load_host_state, _push_host_state

    prompt = "restored prompt " * 20
    answer = "restored answer " * 20
    command = "echo restored " * 20
    image = "data:image/png;base64," + base64.b64encode(bytes(range(256))).decode()
    tool_image_data = base64.b64encode(bytes(reversed(range(256)))).decode()
    tool_image = "data:image/png;base64," + tool_image_data
    call_request: dict[str, JsonValue] = {
        "messages": [{"role": "user", "content": prompt}]
    }
    model = make_model_event(
        [
            ChatMessageUser(
                content=[ContentText(text=prompt), ContentImage(image=image)]
            )
        ],
        uuid="model-1",
        content=answer,
        call=ModelCall.create(call_request, None),
    )
    tool = ToolEvent(
        uuid="tool-1",
        id="call-1",
        function="bash",
        arguments={"cmd": command},
        result=[ContentText(text="ok"), ContentImage(image=tool_image)],
    )

    # the first attempt commits checkpoint 1 holding both events
    sample_root = tmp_path / "sample"
    context_dir = sample_root / "context"
    context_dir.mkdir(parents=True)
    first_attempt: list[Event] = [
        SpanBeginEvent(id="checkpoint-1", name="checkpoint 1", type="checkpoint"),
        model,
        tool,
        SpanEndEvent(id="checkpoint-1"),
    ]
    writer = _make_cp()
    for event in first_attempt:
        writer._track_transcript_event(event, {})
    await writer._write_host_context(str(context_dir), Store())
    writer.close()
    _write_checkpoint_files(sample_root, 1)
    stored = (context_dir / "events.json").read_text()
    assert command not in stored and "attachment://" in stored
    assert tool_image_data not in stored

    # the resume pushes it into a transcript with live subscribers
    live = Transcript(bounded=False)
    init_transcript(live)
    delivered: list[Event] = []
    live._subscribe(delivered.append)
    session = LiveAcpTransport()
    session._attachable_override = True
    published: list[Any] = []
    monkeypatch.setattr(session, "publish", published.append)
    _AcpEventRouter(session).attach()

    host = _load_host_state(str(context_dir), str(sample_root), 1, None)
    with patch(
        "inspect_ai.util._checkpoint.hydrate.sample_state",
        return_value=SimpleNamespace(store=Store()),
    ):
        _push_host_state(host, str(sample_root), 1)

    subscribed = "".join(event.model_dump_json(exclude={"call"}) for event in delivered)
    assert "attachment://" not in subscribed
    for content in (prompt, answer, command, image, tool_image):
        assert content in subscribed
    delivered_model = next(e for e in delivered if isinstance(e, ModelEvent))
    assert delivered_model.call is not None
    call_content = str(delivered_model.call.request["messages"])
    assert prompt not in call_content and "attachment://" in call_content

    acp = "".join(notification.model_dump_json() for notification in published)
    assert "attachment://" not in acp
    assert answer in acp and command in acp
    # the tool result image reaches the ACP client as its base64 payload
    assert tool_image_data in acp

    resident_model = next(e for e in live.events if isinstance(e, ModelEvent))
    assert resident_model.input[0].content == [
        ContentText(text=prompt),
        ContentImage(image=image),
    ]
    assert resident_model.output.completion == answer
    resident_tool = next(e for e in live.events if isinstance(e, ToolEvent))
    assert resident_tool.arguments == {"cmd": command}
    assert resident_tool.result == [
        ContentText(text="ok"),
        ContentImage(image=tool_image),
    ]

    # the next checkpoint still holds the restored content
    hydration = _fake_hydration(str(sample_root), str(tmp_path / "resumed-state"))
    hydration.host = host
    resumed = _EnteredCheckpointer(
        config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
        hydration=hydration,
        resume_checkpoint=ResumeCheckpoint(attempt="resume"),
    )
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    await resumed._write_host_context(str(snapshot), Store())
    resumed.close()
    next_context = host_context.read(str(snapshot))
    next_events = resolve_events_attachments(
        materialize_pooled_events(
            next_context.condensed_events,
            next_context.msg_pool,
            next_context.call_pool,
        ),
        next_context.attachments,
        "full",
    )
    next_json = "".join(event.model_dump_json() for event in next_events)
    assert "attachment://" not in next_json
    for content in (prompt, answer, command, image, tool_image):
        assert content in next_json


async def test_resume_keeps_literal_reference_text(tmp_path: Path) -> None:
    """Text that names one of the sample's attachments reads back as written after a resume.

    The checkpoint transcript store takes the run's events as the transcript
    gives them to subscribers that keep their own attachment store. The
    resume restores them, and the finished sample, the sample buffer and the
    next checkpoint keep the literal, while the pooled system prompt still
    resolves.
    """
    from types import SimpleNamespace

    from inspect_ai._util.hash import content_key
    from inspect_ai.event._pool import materialize_pooled_events
    from inspect_ai.log._condense import (
        ATTACHMENT_PROTOCOL,
        condense_sample,
        mark_attachments_resolved,
        resolve_events_attachments,
        resolve_sample_attachments,
    )
    from inspect_ai.log._log import EvalSample, EvalSampleSummary
    from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
    from inspect_ai.log._recorders.types import SampleEvent
    from inspect_ai.log._recover._reconstruct import reconstruct_events
    from inspect_ai.log._transcript import _transcript
    from inspect_ai.model._model import get_model
    from inspect_ai.util._checkpoint._layout import host_context
    from inspect_ai.util._checkpoint.hydrate import _load_host_state, _push_host_state

    prompt = "You are a careful assistant who answers in full. " * 4
    literal = f"{ATTACHMENT_PROTOCOL}{content_key(prompt)}"
    model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", literal)],
        memoize=False,
    )

    def assert_literals(events: list[Event]) -> None:
        [event] = [e for e in events if isinstance(e, ModelEvent)]
        assert [message.text for message in event.input] == [prompt, literal]
        assert event.output.message.text == literal
        assert event.call is not None
        request_messages = event.call.request["messages"]
        assert isinstance(request_messages, list)
        assert [
            message["content"]
            for message in request_messages
            if isinstance(message, dict)
        ] == [prompt, literal]
        assert event.call.response == {"content": literal}

    # the first attempt commits checkpoint 1 holding the model call
    sample_root = tmp_path / "sample"
    context_dir = sample_root / "context"
    context_dir.mkdir(parents=True)
    live = Transcript(log_model_api=True)
    writer = _make_cp()
    live._subscribe_store(writer._track_transcript_event)
    token = _transcript.set(None)
    try:
        init_transcript(live)
        live._event(
            SpanBeginEvent(id="checkpoint-1", name="checkpoint 1", type="checkpoint")
        )
        await model.generate(
            [ChatMessageSystem(content=prompt), ChatMessageUser(content=literal)]
        )
        assert live.attachments[content_key(prompt)] == prompt
        live._event(SpanEndEvent(id="checkpoint-1"))
    finally:
        _transcript.reset(token)
    await writer._write_host_context(str(context_dir), Store())
    writer.close()
    _write_checkpoint_files(sample_root, 1)

    # the resume restores it into a transcript the sample buffer subscribes to
    resumed = Transcript(log_model_api=True)
    buffer = SampleBufferDatabase(str(tmp_path / "test.eval"), db_dir=tmp_path)
    buffer.start_sample(EvalSampleSummary(id="s1", epoch=1, input="in", target="t"))
    resumed._subscribe_store(
        lambda e, attachments: buffer.log_events(
            [SampleEvent(id="s1", epoch=1, event=e)], attachments
        )
    )
    token = _transcript.set(None)
    try:
        init_transcript(resumed)
        host = _load_host_state(str(context_dir), str(sample_root), 1, None)
        with patch(
            "inspect_ai.util._checkpoint.hydrate.sample_state",
            return_value=SimpleNamespace(store=Store()),
        ):
            _push_host_state(host, str(sample_root), 1)

        # the next checkpoint is seeded from the restored events
        hydration = _fake_hydration(str(sample_root), str(tmp_path / "resumed-state"))
        hydration.host = host
        resumed_cp = _EnteredCheckpointer(
            config=ResolvedCheckpointConfig(trigger=TurnInterval(every=1)),
            hydration=hydration,
            resume_checkpoint=ResumeCheckpoint(attempt="resume"),
        )
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        await resumed_cp._write_host_context(str(snapshot), Store())
        resumed_cp.close()
    finally:
        _transcript.reset(token)

    # the finished sample
    sample = mark_attachments_resolved(
        EvalSample(
            id="s1",
            epoch=1,
            input="in",
            target="t",
            events=list(resumed.events),
            attachments=dict(resumed.attachments),
        ),
        "core",
    )
    assert_literals(resolve_sample_attachments(condense_sample(sample), "full").events)

    # the sample buffer
    data = buffer.get_sample_data("s1", 1)
    assert data is not None
    buffered = {attachment.hash: attachment.content for attachment in data.attachments}
    assert_literals(
        resolve_events_attachments(reconstruct_events(data), buffered, "full")
    )

    # the next checkpoint
    next_context = host_context.read(str(snapshot))
    assert_literals(
        resolve_events_attachments(
            materialize_pooled_events(
                next_context.condensed_events,
                next_context.msg_pool,
                next_context.call_pool,
            ),
            next_context.attachments,
            "full",
        )
    )


@pytest.mark.parametrize("source", ["resident", "buffer"])
async def test_checkpoint_seed_keeps_literal_reference_text(
    tmp_path: Path, source: Literal["resident", "buffer"]
) -> None:
    """Seeding the checkpoint transcript store keeps literals and genuine references.

    The store is seeded from the transcript's resident events, or from the
    sample buffer once a bounded transcript has evicted events.
    """
    from inspect_ai._util.hash import content_key
    from inspect_ai.event._pool import materialize_pooled_events
    from inspect_ai.log._condense import (
        ATTACHMENT_PROTOCOL,
        resolve_events_attachments,
    )
    from inspect_ai.log._log import EvalSampleSummary
    from inspect_ai.log._recorders.buffer.database import SampleBufferDatabase
    from inspect_ai.log._recorders.buffer.transcript_history_provider import (
        BufferTranscriptHistoryProvider,
    )
    from inspect_ai.log._recorders.types import SampleEvent
    from inspect_ai.log._transcript import _transcript
    from inspect_ai.model._model import get_model
    from inspect_ai.util._checkpoint._layout import host_context

    prompt = "You are a careful assistant who answers in full. " * 4
    literal = f"{ATTACHMENT_PROTOCOL}{content_key(prompt)}"
    model = get_model(
        "mockllm/model",
        custom_outputs=[ModelOutput.from_content("mockllm/model", literal)],
        memoize=False,
    )
    buffer = SampleBufferDatabase(str(tmp_path / "test.eval"), db_dir=tmp_path)
    buffer.start_sample(EvalSampleSummary(id="s1", epoch=1, input="in", target="t"))
    live = Transcript(
        log_model_api=True,
        bounded=source == "buffer",
        resident_tail=1,
        history_provider=BufferTranscriptHistoryProvider(buffer, "s1", 1),
    )
    live._subscribe_store(
        lambda e, attachments: buffer.log_events(
            [SampleEvent(id="s1", epoch=1, event=e)], attachments
        )
    )
    token = _transcript.set(None)
    try:
        init_transcript(live)
        await model.generate(
            [ChatMessageSystem(content=prompt), ChatMessageUser(content=literal)]
        )
        assert live.attachments[content_key(prompt)] == prompt
        live._event(InfoEvent(data="later"))
        assert live.history.resident_events_truncated == (source == "buffer")

        cp = _make_cp()
        snapshot = tmp_path / "snapshot"
        snapshot.mkdir()
        await cp._write_host_context(str(snapshot), Store())
        cp.close()
    finally:
        _transcript.reset(token)

    context = host_context.read(str(snapshot))
    [event] = [
        e
        for e in resolve_events_attachments(
            materialize_pooled_events(
                context.condensed_events, context.msg_pool, context.call_pool
            ),
            context.attachments,
            "full",
        )
        if isinstance(e, ModelEvent)
    ]
    assert [message.text for message in event.input] == [prompt, literal]
    assert event.output.message.text == literal
    assert event.call is not None
    request_messages = event.call.request["messages"]
    assert isinstance(request_messages, list)
    assert [
        message["content"] for message in request_messages if isinstance(message, dict)
    ] == [prompt, literal]
    assert event.call.response == {"content": literal}


def test_resume_report_defaults_and_coercion() -> None:
    from inspect_ai.util._checkpoint.report import (
        ResumeReport,
        resolve_resume_report,
    )

    r = ResumeReport()
    assert r.transparent is False
    assert r.message is None
    assert r.data is None

    # str shorthand coerces to a message report
    coerced = resolve_resume_report("redo step 9")
    assert coerced == ResumeReport(message="redo step 9")

    report = ResumeReport(transparent=True)
    assert resolve_resume_report(report) is report
    assert resolve_resume_report(None) is None


def test_resume_report_exported_from_util() -> None:
    from inspect_ai.util import ResumeReport as Exported
    from inspect_ai.util._checkpoint.report import ResumeReport

    assert Exported is ResumeReport


async def _run_resume_outcome(
    dirs: _Dirs,
    on_resume: Any,
) -> tuple[Checkpointer, list[InfoEvent]]:
    """Build and enter a _CheckpointerSetup with a resume checkpoint; return (cp, resume_events)."""
    from unittest.mock import patch

    from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint

    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=Manual(), on_resume=on_resume),
        log_location=str(Path(dirs.checkpoints) / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=ResumeCheckpoint(attempt="resume"),
    )
    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
        return_value=_fake_hydration(dirs.checkpoints, dirs.context),
    ):
        cp = await setup.__aenter__()
    resume_events = [
        e
        for e in dirs.events
        if isinstance(e, InfoEvent)
        and e.source == "checkpoint"
        and isinstance(e.data, dict)
        and e.data.get("event") == "resume"
    ]
    return cp, resume_events


async def _cb_full(state: object, attempt: str) -> ResumeReport:
    return ResumeReport(message="redo step 9", data={"lost": ["out.json"]})


async def _cb_str(state: object, attempt: str) -> str:
    return "partial restore"


async def _cb_transparent(state: object, attempt: str) -> ResumeReport:
    return ResumeReport(transparent=True, message="x")


@pytest.mark.parametrize(
    "on_resume,expected_restored,expected_report",
    [
        pytest.param(
            _cb_full,
            ResumeReport(message="redo step 9", data={"lost": ["out.json"]}),
            {
                "transparent": False,
                "message": "redo step 9",
                "data": {"lost": ["out.json"]},
            },
            id="full_report",
        ),
        pytest.param(
            _cb_str,
            ResumeReport(message="partial restore"),
            {"transparent": False, "message": "partial restore", "data": None},
            id="str_shorthand",
        ),
        pytest.param(
            None,
            None,
            None,
            id="no_callback",
        ),
        pytest.param(
            _cb_transparent,
            ResumeReport(transparent=True, message="x"),
            {"transparent": True, "message": "x", "data": None},
            id="transparent",
        ),
    ],
)
async def test_resume_outcome(
    dirs: _Dirs,
    on_resume: Any,
    expected_restored: ResumeReport | None,
    expected_report: dict[str, object] | None,
) -> None:
    """on_resume outcome tests: restored value and resume InfoEvent payload."""
    cp, resume_events = await _run_resume_outcome(dirs, on_resume)

    assert cp.restored == expected_restored

    assert len(resume_events) == 1
    event_data = resume_events[0].data
    assert isinstance(event_data, dict)
    assert event_data["attempt"] == "resume"
    assert event_data["report"] == expected_report


async def test_on_resume_exception_fails_resume(dirs: _Dirs) -> None:
    from unittest.mock import patch

    from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint

    async def on_resume(state: object, attempt: str) -> None:
        raise RuntimeError("cannot reconnect")

    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=Manual(), on_resume=on_resume),
        log_location=str(Path(dirs.checkpoints) / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=ResumeCheckpoint(attempt="resume"),
    )
    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
        return_value=_fake_hydration(dirs.checkpoints, dirs.context),
    ):
        with pytest.raises(RuntimeError, match="cannot reconnect"):
            await setup.__aenter__()


async def test_on_resume_receives_attempt_resume_for_scoring(dirs: _Dirs) -> None:
    """on_resume fires on resume_for_scoring and receives the attempt string."""
    from unittest.mock import patch

    from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint

    attempts_seen: list[str] = []

    async def on_resume(state: object, attempt: str) -> None:
        attempts_seen.append(attempt)

    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=Manual(), on_resume=on_resume),
        log_location=str(Path(dirs.checkpoints) / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=ResumeCheckpoint(attempt="resume_for_scoring"),
    )
    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
        return_value=_fake_hydration(dirs.checkpoints, dirs.context),
    ):
        await setup.__aenter__()

    assert attempts_seen == ["resume_for_scoring"]

    resume_events = [
        e
        for e in dirs.events
        if isinstance(e, InfoEvent)
        and e.source == "checkpoint"
        and isinstance(e.data, dict)
        and e.data.get("event") == "resume"
    ]
    assert len(resume_events) == 1
    assert isinstance(resume_events[0].data, dict)
    assert resume_events[0].data["attempt"] == "resume_for_scoring"


async def test_on_resume_fires_only_once_across_reentry(dirs: _Dirs) -> None:
    """on_resume is called exactly once even when __aenter__ is called twice."""
    from unittest.mock import patch

    from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint

    calls: list[object] = []

    async def on_resume(state: object, attempt: str) -> None:
        calls.append(attempt)

    setup = _CheckpointerSetup(
        config=ResolvedCheckpointConfig(trigger=Manual(), on_resume=on_resume),
        log_location=str(Path(dirs.checkpoints) / "t.eval"),
        sample_id="s",
        epoch=0,
        resume_checkpoint=ResumeCheckpoint(attempt="resume"),
    )
    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.hydrate",
        return_value=_fake_hydration(dirs.checkpoints, dirs.context),
    ):
        cp1 = await setup.__aenter__()
        cp2 = await setup.__aenter__()

    assert cp2 is cp1
    assert len(calls) == 1


async def test_on_checkpoint_mutations_captured_in_snapshot(dirs: _Dirs) -> None:
    """on_checkpoint runs before _write_host_context, so its store writes land in the snapshot."""
    from inspect_ai.util._checkpoint._layout.host_context import STORE

    async def on_checkpoint(state: object) -> None:
        state.store.set("flushed", "yes")  # type: ignore[attr-defined]

    cp = _counting(
        ResolvedCheckpointConfig(trigger=Manual(), on_checkpoint=on_checkpoint),
        dirs,
    )
    await cp.checkpoint()

    store_path = Path(dirs.context) / STORE
    assert store_path.exists(), f"Store file not written: {store_path}"
    store_data = json.loads(store_path.read_text())
    assert store_data.get("flushed") == "yes"


# === Task.on_checkpoint / Task.on_resume =====================================


def test_task_stores_checkpoint_callbacks() -> None:
    from inspect_ai import Task, task_with
    from inspect_ai.dataset import Sample

    async def on_checkpoint(state: object) -> None:
        return None

    async def on_resume(state: object, attempt: str) -> None:
        return None

    t = Task(
        dataset=[Sample(input="hi")],
        on_checkpoint=on_checkpoint,
        on_resume=on_resume,
    )
    assert t.on_checkpoint is on_checkpoint
    assert t.on_resume is on_resume

    t2 = Task(dataset=[Sample(input="hi")])
    assert t2.on_checkpoint is None
    assert t2.on_resume is None

    async def on_resume2(state: object, attempt: str) -> str:
        return "x"

    t3 = task_with(t, on_resume=on_resume2)
    assert t3.on_resume is on_resume2
    assert t3.on_checkpoint is on_checkpoint  # unchanged


# --- snapshot strategy fan-out ---------------------------------------


class _StubStrategy:
    """Records strategy calls; snapshots are cheap fabricated details."""

    name = "archive"

    def __init__(self) -> None:
        self.snapshot_ids: list[int] = []

    async def setup(self, env: object, ctx: object) -> None:
        pass

    async def snapshot(
        self, env: object, paths: object, checkpoint_id: int, ctx: object
    ) -> SnapshotDetails:
        self.snapshot_ids.append(checkpoint_id)
        return SnapshotDetails.model_validate(
            dict(
                snapshot_id=f"ckpt-{checkpoint_id:05d}",
                size_bytes=1,
                duration_ms=1,
                strategy=self.name,
            )
        )

    async def restore(
        self, env: object, paths: object, ref: object, ctx: object
    ) -> None:
        pass

    async def discard_orphans(self, committed: object, ctx: object) -> None:
        pass


async def test_fire_routes_sandbox_snapshot_through_strategy(
    dirs: _Dirs,
) -> None:
    """Fires fan out to the sandbox strategy with sequential checkpoint ids."""
    from inspect_ai.util._checkpoint._snapshot import (
        SandboxSnapshotSession,
        SnapshotContext,
    )
    from inspect_ai.util._checkpoint.config import (
        ArchiveSnapshots,
        SandboxSnapshotConfig,
    )
    from inspect_ai.util._checkpoint.sandbox_paths import SandboxBackupPaths

    stub = _StubStrategy()
    subpath = "sandboxes/default/archive"
    hydration = _fake_hydration(dirs.checkpoints, dirs.context)
    hydration.sandbox_sessions = {
        "default": SandboxSnapshotSession(
            strategy=stub,
            context=SnapshotContext(
                sandbox_name="default",
                storage_dir=f"{dirs.checkpoints}/{subpath}",
                storage_subpath=subpath,
                secret="test-pwd",
                resuming=False,
            ),
            paths=SandboxBackupPaths(include=["/data"]),
        )
    }
    config = ResolvedCheckpointConfig(
        trigger=Manual(),
        sandbox_snapshots={
            "default": SandboxSnapshotConfig(strategy=ArchiveSnapshots())
        },
    )
    cp = _CountingCheckpointer(
        config=config,
        hydration=hydration,
        resume_checkpoint=None,
    )
    with patch(
        "inspect_ai.util._checkpoint.checkpointer_impl.sandbox",
        return_value=MagicMock(),
    ):
        await cp.checkpoint()
        await cp.checkpoint()
        await cp.checkpoint()

    # Every fire routed through the strategy with sequential ids.
    assert stub.snapshot_ids == [1, 2, 3]
    # Recorded details carry the strategy identity.
    checkpoint = Checkpoint.model_validate_json(
        (Path(dirs.checkpoints) / "ckpt-00003.json").read_bytes()
    )
    details = checkpoint.sandboxes["default"]
    assert (details.model_extra or {}).get("strategy") == "archive"


# --- sandbox hydration: restore gating and home ownership ---------------


class _RecordingStrategy(_StubStrategy):
    """Records the resume-side calls in order, with what ``restore`` received."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.restored: list[tuple[object, object]] = []
        self.commands_before_setup: list[list[str]] = []

    async def setup(self, env: object, ctx: object) -> None:
        self.calls.append("setup")
        if isinstance(env, _RecordingSandbox):
            self.commands_before_setup = list(env.commands)

    async def discard_orphans(self, committed: object, ctx: object) -> None:
        self.calls.append("discard_orphans")

    async def restore(
        self, env: object, paths: object, ref: object, ctx: object
    ) -> None:
        self.calls.append("restore")
        self.restored.append((paths, ref))


class _RecordingSandbox:
    """Sandbox fake that records ``exec`` commands and answers the owner probes.

    With ``home_exists`` the home dir stats as uid 1001; without it,
    ``stat`` and ``test -e`` fail and ``id -u`` (as the default user)
    answers 1000.
    """

    def __init__(self, home_exists: bool = True) -> None:
        self.commands: list[list[str]] = []
        self.home_exists = home_exists

    async def exec(
        self, cmd: list[str], user: str | None = None, **kwargs: object
    ) -> ExecResult[str]:
        self.commands.append(cmd)
        if _pinned(cmd, ["stat", "-L", "-c", "%u"]) or _pinned(cmd, ["test", "-e"]):
            if not self.home_exists:
                return ExecResult(
                    success=False, returncode=1, stdout="", stderr="No such file"
                )
            return ExecResult(success=True, returncode=0, stdout="1001\n", stderr="")
        if cmd == pinned_command(["id", "-u"]):
            assert user is None, "the default user's uid is read as the default user"
            return ExecResult(success=True, returncode=0, stdout="1000\n", stderr="")
        return ExecResult(success=True, returncode=0, stdout="", stderr="")


def _pinned(cmd: list[str], argv: list[str]) -> bool:
    """``cmd`` is ``privileged_exec``'s argv for ``argv``, or for a longer argv starting with it."""
    prefix = pinned_command(argv)
    return cmd[: len(prefix)] == prefix


def _symlink_pass(*roots: str) -> list[str]:
    """The core's pre-``setup`` exec deleting the image's symlinks under ``roots``."""
    return pinned_shell_command("set -e\n" + remove_existing_symlinks_command(roots))


def _sandbox_checkpoint(checkpoint_id: int, sandboxes: dict[str, str]) -> Checkpoint:
    return Checkpoint(
        checkpoint_id=checkpoint_id,
        trigger="turn",
        turn=checkpoint_id,
        created_at=datetime.now(timezone.utc),
        duration_ms=0,
        size_bytes=0,
        host=SnapshotDetails(snapshot_id="host", size_bytes=0, duration_ms=0),
        sandboxes={
            name: SnapshotDetails(snapshot_id=sid, size_bytes=0, duration_ms=0)
            for name, sid in sandboxes.items()
        },
    )


async def _hydrate_one_sandbox(
    strategy: _RecordingStrategy,
    env: _RecordingSandbox,
    paths: SandboxBackupPaths,
    committed: list[Checkpoint],
) -> None:
    from inspect_ai.util._checkpoint._snapshot import (
        SandboxSnapshotSession,
        SnapshotContext,
    )
    from inspect_ai.util._checkpoint.checkpointer import ResumeCheckpoint
    from inspect_ai.util._checkpoint.hydrate import _hydrate_sandbox

    session = SandboxSnapshotSession(
        strategy=strategy,
        context=SnapshotContext(
            sandbox_name="default",
            storage_dir="/nowhere/sandboxes/default/archive",
            storage_subpath="sandboxes/default/archive",
            secret="test-pwd",
            resuming=True,
        ),
        paths=paths,
    )
    with patch("inspect_ai.util._checkpoint.hydrate.sandbox", return_value=env):
        await _hydrate_sandbox(
            name="default",
            session=session,
            resume=ResumeCheckpoint(attempt="resume"),
            committed_checkpoints=committed,
            action="Checkpoint Hydrate",
        )


async def test_hydrate_sandbox_refuses_resume_without_committed_record() -> None:
    """No committed checkpoint records this sandbox: nothing is restored or discarded."""
    strategy = _RecordingStrategy()
    env = _RecordingSandbox()
    with pytest.raises(
        RuntimeError, match="no committed checkpoint records a snapshot"
    ):
        await _hydrate_one_sandbox(
            strategy,
            env,
            SandboxBackupPaths(include=["/root"], home="/root"),
            [_sandbox_checkpoint(1, {"other": "o1"})],
        )
    assert strategy.calls == ["setup"]
    assert env.commands == [
        pinned_command(["stat", "-L", "-c", "%u", "/root"]),
        _symlink_pass("/root"),
    ]


async def test_hydrate_sandbox_reowns_auto_home_around_restore() -> None:
    """Auto-home: read the owner before the restore, re-own under it after.

    The owner is read from the untouched image, before the symlink pass
    (a home dir that is itself an image symlink stats through to its
    target's owner), and the pass runs before ``setup`` so nothing the
    strategy places is written through an image symlink.
    """
    strategy = _RecordingStrategy()
    env = _RecordingSandbox()
    paths = SandboxBackupPaths(include=["/home/agent"], home="/home/agent")
    committed = [
        _sandbox_checkpoint(1, {"default": "d1"}),
        _sandbox_checkpoint(2, {"default": "d2"}),
    ]
    await _hydrate_one_sandbox(strategy, env, paths, committed)

    assert strategy.calls == ["setup", "discard_orphans", "restore"]
    [(restored_paths, ref)] = strategy.restored
    assert restored_paths is paths
    assert isinstance(ref, SnapshotDetails) and ref.snapshot_id == "d2"
    assert env.commands == [
        pinned_command(["stat", "-L", "-c", "%u", "/home/agent"]),
        _symlink_pass("/home/agent"),
        pinned_shell_command(
            "find /home/agent -xdev ! -user 1001 -exec chown -h 1001 {} +"
        ),
    ]
    assert strategy.commands_before_setup == env.commands[:2]


async def test_hydrate_sandbox_reowns_missing_home_to_default_user() -> None:
    """A home dir the image never created is owned by the default user after restore."""
    strategy = _RecordingStrategy()
    env = _RecordingSandbox(home_exists=False)
    paths = SandboxBackupPaths(include=["/home/agent"], home="/home/agent")
    await _hydrate_one_sandbox(
        strategy, env, paths, [_sandbox_checkpoint(1, {"default": "d1"})]
    )
    assert strategy.calls == ["setup", "discard_orphans", "restore"]
    assert env.commands == [
        pinned_command(["stat", "-L", "-c", "%u", "/home/agent"]),
        pinned_command(["test", "-e", "/home/agent"]),
        pinned_command(["id", "-u"]),
        _symlink_pass("/home/agent"),
        pinned_shell_command(
            "find /home/agent -xdev ! -user 1000 -exec chown -h 1000 {} +"
        ),
    ]


async def test_hydrate_sandbox_keeps_recorded_ownership_for_configured_paths() -> None:
    """Configured roots: no owner probe or re-own, only the pre-``setup`` symlink pass."""
    strategy = _RecordingStrategy()
    env = _RecordingSandbox()
    await _hydrate_one_sandbox(
        strategy,
        env,
        SandboxBackupPaths(include=["/data", "/data/sub", "/srv"]),
        [_sandbox_checkpoint(1, {"default": "d1"})],
    )
    assert strategy.calls == ["setup", "discard_orphans", "restore"]
    assert env.commands == [_symlink_pass("/data", "/srv")]
    assert strategy.commands_before_setup == env.commands


@pytest.mark.parametrize("new_event", ["event", "evicted_call"])
@pytest.mark.parametrize("conflict", [True, False])
async def test_resume_refuses_restored_key_with_other_content(
    tmp_path: Path, conflict: bool, new_event: str
) -> None:
    """A new event whose attachment key a restored attachment holds with other content fails the next checkpoint.

    With "evicted_call", the restored event and its attachment have left a
    bounded transcript before a model call uses the key. The same content
    under the same key is accepted.
    """
    from inspect_ai._util.hash import content_key
    from inspect_ai.log._condense import AttachmentKeyConflictError
    from inspect_ai.log._transcript import _transcript
    from inspect_ai.util._checkpoint._layout import host_context

    new_text = "new tool output " * 20
    key = content_key(new_text)
    restored_body = "restored body " * 20 if conflict else new_text
    live = Transcript(
        log_model_api=True, bounded=new_event == "evicted_call", resident_tail=1
    )
    token = _transcript.set(None)
    try:
        init_transcript(live)
        live._extend_restored_events(
            [InfoEvent(uuid="restored", data=f"attachment://{key}")],
            {key: restored_body},
        )
        cp = _make_cp()
        try:
            if new_event == "evicted_call":
                live._event(InfoEvent(data="later"))
                live._event(InfoEvent(data="later again"))
                assert key not in live.attachments
                live._event(
                    make_model_event(
                        [ChatMessageUser(content="hello")],
                        call=ModelCall.create(
                            {"messages": [{"role": "user", "content": new_text}]},
                            None,
                        ),
                    )
                )
            else:
                live._event(InfoEvent(data=new_text))
            snapshot = tmp_path / "snapshot"
            snapshot.mkdir()
            if conflict:
                with pytest.raises(AttachmentKeyConflictError):
                    await cp._write_host_context(str(snapshot), Store())
            else:
                await cp._write_host_context(str(snapshot), Store())
                assert host_context.read(str(snapshot)).attachments[key] == new_text
        finally:
            cp.close()
    finally:
        _transcript.reset(token)
