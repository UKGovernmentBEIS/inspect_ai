from __future__ import annotations

import os
from logging import getLogger
from typing import Any, NamedTuple, Sequence

import anyio
from pydantic import BaseModel, Field

from inspect_ai._util.error import exception_message
from inspect_ai._util.logger import warn_once
from inspect_ai.tool import Tool, ToolDef, ToolInfo, ToolSource
from inspect_ai.util._checkpoint import Checkpointer
from inspect_ai.util._checkpoint.checkpointer_noop import _NoopCheckpointer

from .._call_tools import get_tools_info, resolve_tools
from .._chat_message import ChatMessage, ChatMessageUser
from .._model import (
    CollectedGeneration,
    Model,
    collapse_consecutive_messages_for_api,
    collect_model_events,
    get_model,
)
from .._model_info import get_model_input_tokens
from .._model_output import ModelOutput, output_input_context_tokens
from .memory import MEMORY_TOOL, memory_warning_message
from .types import Compact, CompactionResult, CompactionStrategy

logger = getLogger(__name__)

# stateless no-op session used when the caller has no checkpointer; its
# track() returns initial_value and never registers, so the compaction
# handler needs no special-casing
_NOOP_CHECKPOINTER: Checkpointer = _NoopCheckpointer()


class _CompactionState(BaseModel):
    """Checkpointable state held by a `compaction()` handler.

    Captured at each checkpoint fire and restored on resume so a resumed
    session continues from the prior compacted view rather than re-deriving
    (and, for summary strategies, re-invoking the model) from scratch.
    """

    compacted_input: list[ChatMessage] = Field(default_factory=list)
    """Reduced input actually sent to the model."""

    processed_message_ids: set[str] = Field(default_factory=set)
    """IDs of messages already folded into the input."""

    baseline_tokens: int | None = None
    """Token baseline from the last `record_output` call."""

    baseline_message_ids: set[str] = Field(default_factory=set)
    """IDs of messages that produced `baseline_tokens`."""

    memory_warning_issued: bool = False
    """Whether a pre-compaction memory warning was issued for the window."""


class _CompactionRun(NamedTuple):
    """Result of `_perform_compaction`, including which strategies ran."""

    outcome: CompactionResult
    """Outcome of the final pass — the one that produced the returned input."""

    passes: list[str]
    """Applied strategy name for each pass, in order."""

    fallback_reason: str | None
    """First fallback reason across all passes, not just the final one.

    A run can fall back on an early pass and then succeed on its preferred
    delegate later, leaving the final outcome with no reason recorded. The
    fallback still happened and still cost a generate, so it is reported at
    run level.
    """


def compaction(
    strategy: CompactionStrategy,
    prefix: list[ChatMessage],
    tools: Sequence[Tool | ToolDef | ToolInfo | ToolSource] | ToolSource | None = None,
    model: str | Model | None = None,
    checkpointer: Checkpointer = _NOOP_CHECKPOINTER,
) -> Compact:
    """Create a conversation compaction handler.

    Call `compact_input()` with the full conversation history before sending
    input to the model. Send the returned `input` and append the supplemental
    message returned (if any) to the full history. Call `record_output()` after
    each generate call to calibrate token estimation.

    See the [Compaction](https://inspect.aisi.org.uk/compaction.html) for additional details on using compaction.

    Args:
        strategy: Compaction strategy (e.g. editing, trimming, summary, etc.)
        prefix: Chat messages to always preserve in compacted conversations.
        tools: Tool definitions (included in token count as they consume context).
        model: Target model for compacted input (defaults to active model).
        checkpointer: Session checkpointer. The handler's internal state is
            captured at each checkpoint fire and restored on resume so the
            resumed session continues from the prior compacted view rather
            than re-deriving from scratch. Defaults to a no-op session.

    Returns:
        `Compact` handler with `compact_input()`, `record_output()` and
        `reset()` methods.
    """
    from inspect_ai.log._transcript import transcript

    # mutable per-session state (see _CompactionState for field docs). The
    # closure mutates `state` in place; it is the single source of truth.
    #
    # `track` registers the state for checkpointing and returns either the
    # fresh instance passed as initial_value (no checkpointer / fresh run) or
    # the value captured at the last fire (resume). The `lambda: state`
    # callback hands the live instance to each fire; track never invokes it
    # during registration, so closing over `state` before this assignment
    # completes is safe.
    state = checkpointer.track("compaction", lambda: state, _CompactionState())

    # snapshot the prefix in case it changes
    prefix = prefix.copy()

    # serializes closure-state mutation when the same Compact instance is
    # shared across concurrent callers (e.g. via AgentBridge)
    _lock = anyio.Lock()

    # resolve target model
    target_model = get_model(model)

    # resolve tool info and count tool/prefix tokens once (they don't change during conversation)
    tools_info: list[ToolInfo] = []
    tool_tokens: int | None = None
    prefix_tokens: int | None = None

    async def record_output_fn(input: list[ChatMessage], output: ModelOutput) -> None:
        """Record output from generate call to calibrate token baseline."""
        input_tokens = output_input_context_tokens(output)
        if input_tokens is None:
            return

        async with _lock:
            # `input` is the messages that produced output.usage; under
            # concurrent bridge use `state.compacted_input` may already
            # reflect a later call
            state.baseline_tokens = input_tokens
            state.baseline_message_ids = {_message_id(m) for m in input}

    async def compact_fn(
        messages: list[ChatMessage],
        force: bool = False,
    ) -> tuple[list[ChatMessage], ChatMessageUser | None]:
        from inspect_ai.event._compaction import CompactionEvent

        # derived caches we lazily resolve (not part of checkpointed state)
        nonlocal tool_tokens, tools_info, prefix_tokens

        async with _lock:
            # The first compact_input precedes generate(). Recompute a fractional
            # threshold if a later probe succeeds or the server restarts.
            if (
                isinstance(strategy.threshold, float)
                and strategy.threshold <= 1
                and "INSPECT_DISABLE_MODEL_API" not in os.environ
            ):
                config = target_model._resolve_config(None)
                target_model._refuse_redacted_credentials(config)
                await target_model.api._prepare_context_window(
                    attempt_timeout=config.attempt_timeout
                )
            threshold = _resolve_threshold(target_model, strategy.threshold)
            memory_warning_threshold = int(0.9 * threshold)

            # one time resolution of tool_tokens and prefix_tokens
            # (must be done here b/c calls are async)
            if tool_tokens is None:
                tools_info = get_tools_info(await resolve_tools(tools or []))
                tool_tokens = await target_model.count_tool_tokens(tools_info)
            if prefix_tokens is None:
                prefix_tokens = await target_model.count_tokens(prefix) if prefix else 0

            # determine unprocessed messages (messages not yet added to input).
            # we allow unprocessed messages to accumulate in the input until
            # the compaction 'threshold' is reached.
            unprocessed: list[ChatMessage] = [
                m for m in messages if _message_id(m) not in state.processed_message_ids
            ]

            # estimate total tokens using the most accurate method available
            target_messages = state.compacted_input + unprocessed
            target_message_ids = {_message_id(m) for m in target_messages}

            if (
                state.baseline_tokens is not None
                and state.baseline_message_ids.issubset(target_message_ids)
            ):
                # Use the baseline from the last generate call (most accurate).
                # The baseline already includes tool definitions, system messages,
                # and API-level overhead. We only need to count NEW messages
                # added since the baseline was established.
                new_since_baseline = [
                    m
                    for m in target_messages
                    if _message_id(m) not in state.baseline_message_ids
                ]
                new_tokens = (
                    await target_model.count_tokens(new_since_baseline)
                    if new_since_baseline
                    else 0
                )
                total_tokens = state.baseline_tokens + new_tokens
            else:
                # No baseline yet (first call). Fall back to per-message counting.
                message_tokens = await target_model.count_tokens(target_messages)
                total_tokens = tool_tokens + message_tokens

            if force or total_tokens > threshold:
                metadata: dict[str, Any] = {
                    "strategy": strategy.__class__.__name__,
                    "messages_before": len(target_messages),
                }
                # perform compaction (with iteration if needed) and everything
                # else that can fail before the handler's state changes, so a
                # failed compaction leaves the conversation as it was
                with collect_model_events() as model_calls:
                    try:
                        compaction_result = await _perform_compaction(
                            strategy=strategy,
                            messages=target_messages,
                            tools=tools_info,
                            model=target_model,
                            threshold=threshold,
                            tool_tokens=tool_tokens,
                            prefix_tokens=prefix_tokens,
                        )
                        c_input, c_message = _compacted_input(
                            compaction_result.outcome, prefix, target_model
                        )
                        compacted_tokens = await target_model.count_tokens(c_input)
                    except Exception as ex:
                        metadata["trigger"] = "forced" if force else "threshold"
                        metadata["error"] = exception_message(ex)
                        if model_calls:
                            metadata["model_events"] = _event_ids(model_calls)
                        transcript()._event(
                            CompactionEvent(
                                type=strategy.type,
                                role=target_model.role,
                                source="inspect",
                                tokens_before=total_tokens,
                                metadata=metadata,
                            )
                        )
                        raise

                # track all messages that were processed in this compaction pass
                for m in state.compacted_input + unprocessed:
                    state.processed_message_ids.add(_message_id(m))

                # c_message is a compaction side effect to append to the history
                # (e.g. a summary). track it as processed as well
                if c_message is not None:
                    state.processed_message_ids.add(_message_id(c_message))

                # update input
                state.compacted_input.clear()
                state.compacted_input.extend(c_input)

                # log compaction
                metadata["messages_after"] = len(state.compacted_input)
                metadata["trigger"] = "forced" if force else "threshold"
                outcome = compaction_result.outcome
                if outcome.applied != strategy.__class__.__name__:
                    metadata["strategy_applied"] = outcome.applied
                # Run level, not final-pass level: a run that fell back on an
                # early pass and then succeeded natively still paid for the
                # fallback, and the final outcome carries no reason.
                if compaction_result.fallback_reason is not None:
                    metadata["fallback_reason"] = compaction_result.fallback_reason
                if len(set(compaction_result.passes)) > 1:
                    metadata["passes"] = list(compaction_result.passes)
                if model_calls:
                    metadata["model_events"] = _event_ids(model_calls)

                transcript()._event(
                    CompactionEvent(
                        type=strategy.type,
                        role=target_model.role,
                        source="inspect",
                        tokens_before=total_tokens,
                        tokens_after=compacted_tokens,
                        metadata=metadata,
                    )
                )

                # clear memory warning state
                state.memory_warning_issued = False

                # invalidate baseline (compaction changed the messages)
                state.baseline_tokens = None
                state.baseline_message_ids = set()

                # return input and any extra message to append
                return list(c_input), c_message

            else:
                # track unprocessed messages as now processed
                for m in unprocessed:
                    state.processed_message_ids.add(_message_id(m))

                # extend input with unprocessed messages
                state.compacted_input.extend(unprocessed)

                # check if we need to do a memory warning
                if (
                    strategy.memory is True
                    and MEMORY_TOOL in [t.name for t in tools_info]
                    and total_tokens > memory_warning_threshold
                    and not state.memory_warning_issued
                ):
                    memory_message = memory_warning_message()
                    state.compacted_input.append(memory_message)
                    state.processed_message_ids.add(_message_id(memory_message))
                    state.memory_warning_issued = True

                # return
                return list(state.compacted_input), None

    async def reset_fn(new_prefix: list[ChatMessage]) -> None:
        nonlocal prefix_tokens

        async with _lock:
            # in place, so a checkpointer tracking `state` keeps tracking it
            state.compacted_input.clear()
            state.processed_message_ids.clear()
            state.baseline_tokens = None
            state.baseline_message_ids.clear()
            state.memory_warning_issued = False
            prefix[:] = new_prefix
            prefix_tokens = None

    class _CompactHandler:
        async def compact_input(
            self,
            messages: list[ChatMessage],
            force: bool = False,
        ) -> tuple[list[ChatMessage], ChatMessageUser | None]:
            return await compact_fn(messages, force=force)

        async def record_output(
            self, input: list[ChatMessage], output: ModelOutput
        ) -> None:
            await record_output_fn(input, output)

        async def reset(self, prefix: list[ChatMessage]) -> None:
            await reset_fn(prefix)

    return _CompactHandler()


DEFAULT_CONTEXT_WINDOW = 128_000


def _message_id(message: ChatMessage) -> str:
    if message.id is None:
        raise RuntimeError("Message must have an ID")
    return message.id


class _CompactedInput(NamedTuple):
    input: list[ChatMessage]
    message: ChatMessageUser | None


def _compacted_input(
    outcome: CompactionResult, prefix: list[ChatMessage], model: Model
) -> _CompactedInput:
    """The handler's new input and the message to append, from a strategy's outcome.

    Restores the prefix messages the strategy dropped and collapses
    consecutive messages for the model's API. Changes no handler state.
    """
    c_input = outcome.input
    c_message = outcome.message

    # Filter by id in both branches — the system-only rule below
    # would be safe if native were the only producer, but a
    # delegating strategy can emit summary output (which does
    # carry system messages) on the same handler.
    input_ids = {_message_id(m) for m in c_input}
    candidates = [m for m in prefix if _message_id(m) not in input_ids]
    if not outcome.preserve_prefix:
        candidates = [m for m in candidates if m.role == "system"]

    # Splice rather than concatenate so a restored input message
    # cannot land ahead of a system message already in c_input.
    lead = 0
    while lead < len(c_input) and c_input[lead].role == "system":
        lead += 1
    pre_collapse_input = (
        [m for m in candidates if m.role == "system"]
        + c_input[:lead]
        + [m for m in candidates if m.role != "system"]
        + c_input[lead:]
    )
    # #3886 nulls c_message when a collapse absorbs the summary:
    # the merged message inherits the summary metadata and stays
    # replaceable, so the caller must not append a second copy.
    # That holds only when the strategy's own output caused the
    # merge. When a prefix message we spliced in absorbed the
    # summary, the caller still needs to record it.
    strategy_absorbed_c_message = False
    if c_message is not None and any(m is c_message for m in outcome.input):
        collapsed_output = collapse_consecutive_messages_for_api(
            list(outcome.input), model.api
        )
        strategy_absorbed_c_message = not any(m is c_message for m in collapsed_output)

    c_input = collapse_consecutive_messages_for_api(pre_collapse_input, model.api)
    if strategy_absorbed_c_message:
        c_message = None
    return _CompactedInput(c_input, c_message)


def _event_ids(calls: list[CollectedGeneration]) -> list[str]:
    """The ids of a compaction's `ModelEvent`s, for `CompactionEvent.metadata`."""
    return [call.event.uuid for call in calls if call.event.uuid is not None]


async def _perform_compaction(
    strategy: CompactionStrategy,
    messages: list[ChatMessage],
    tools: list[ToolInfo],
    model: Model,
    threshold: int,
    tool_tokens: int,
    prefix_tokens: int,
) -> _CompactionRun:
    """Perform compaction, iterating if necessary to get under threshold.

    Args:
        strategy: Compaction strategy to use.
        messages: Messages to compact.
        tools: Available tools
        model: Target model for compaction.
        threshold: Token threshold to stay under.
        tool_tokens: Token count for tool definitions.
        prefix_tokens: Token count for prefix messages (for error reporting).

    Returns:
        The final pass's outcome plus the applied strategy of each pass.

    Raises:
        RuntimeError: If compaction cannot reduce tokens below threshold.
    """
    MAX_ITERATIONS = 3
    passes: list[str] = []
    fallback_reason: str | None = None
    outcome = await strategy.compact_outcome(model, messages, tools)
    passes.append(outcome.applied)
    fallback_reason = fallback_reason or outcome.fallback_reason
    compacted_tokens = await model.count_tokens(outcome.input)
    total_compacted = tool_tokens + compacted_tokens

    for _ in range(MAX_ITERATIONS):
        if total_compacted <= threshold:
            break  # Success

        prev_total = total_compacted

        # Try compacting again
        outcome = await strategy.compact_outcome(model, list(outcome.input), tools)
        passes.append(outcome.applied)
        fallback_reason = fallback_reason or outcome.fallback_reason
        compacted_tokens = await model.count_tokens(outcome.input)
        total_compacted = tool_tokens + compacted_tokens

        # Stop if no progress (can't reduce further)
        if total_compacted >= prev_total:
            break

    # Final validation
    if total_compacted > threshold:
        raise RuntimeError(
            f"Compaction insufficient: {total_compacted:,} tokens "
            f"still exceeds threshold of {threshold:,} "
            f"(tools: {tool_tokens:,}, prefix: {prefix_tokens:,}, "
            f"messages: {compacted_tokens:,}). "
            f"Consider using a lower compaction threshold to accommodate "
            f"tool definitions and prefix."
        )

    return _CompactionRun(
        outcome=outcome, passes=passes, fallback_reason=fallback_reason
    )


def _resolve_threshold(model: Model, threshold: int | float) -> int:
    """Resolve compaction threshold to an absolute token count.

    Args:
        model: Target model for compacted input.
        threshold: Token count (int) or fraction of context window (float <= 1.0).

    Returns:
        Absolute token threshold for triggering compaction.
    """
    if isinstance(threshold, int) or threshold > 1.0:
        return int(threshold)
    else:
        # Look up the model's input token capacity
        context_window = get_model_input_tokens(model)
        if context_window is None:
            warn_once(
                logger,
                f"Unable to determine context window for {model} (falling back to default of {DEFAULT_CONTEXT_WINDOW})",
            )
            context_window = DEFAULT_CONTEXT_WINDOW

        # compute threshold
        return int(threshold * context_window)
