"""SSE step accumulation and multi-hop usage merging for Google Interactions."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from inspect_ai.model._stream import (
    StreamReasoningEvent,
    StreamTextEvent,
    StreamToolCallEvent,
    model_stream_requested,
    report_model_stream_delta,
    report_model_stream_progress,
    report_model_stream_restart,
    report_model_stream_start,
)
from inspect_ai.util._limit import usage_reported

from ._google_interactions_common import (
    RAW_TOOL_ARGUMENTS_KEY,
    GoogleInteractionsError,
    classify_interactions_error_code,
    extract_error_code_and_message,
    extract_error_usage,
    is_convertible_interactions_error,
    is_int,
    is_output_step,
    serialize_interactions_obj,
)
from ._google_interactions_output import (
    interactions_usage_input_context_tokens,
    interactions_usage_to_model_usage,
)

_USAGE_INT_FIELDS: tuple[str, ...] = (
    "total_input_tokens",
    "total_cached_tokens",
    "total_output_tokens",
    "total_thought_tokens",
    "total_tool_use_tokens",
    "total_tokens",
)

_USAGE_LIST_MERGE_KEYS: dict[str, tuple[str, str]] = {
    "input_tokens_by_modality": ("modality", "tokens"),
    "cached_tokens_by_modality": ("modality", "tokens"),
    "output_tokens_by_modality": ("modality", "tokens"),
    "tool_use_tokens_by_modality": ("modality", "tokens"),
    "grounding_tool_count": ("type", "count"),
}

_NON_TERMINAL_EOF_STATUSES: frozenset[str] = frozenset(
    {"in_progress", "queued", "requires_action"}
)


class StreamResult(NamedTuple):
    """Completed (or non-terminal background) SSE execution summary."""

    interaction: dict[str, Any]
    first_hop_input_tokens: int | None
    is_continued: bool
    delivered: bool


class _CommittedHop(NamedTuple):
    interaction_id: str | None
    steps: list[dict[str, Any]]
    usage: dict[str, Any] | None


class PolledMergeResult(NamedTuple):
    """Merged terminal payload after streaming hands off to background polling."""

    interaction: dict[str, Any]
    first_hop_input_tokens: int | None
    is_continued: bool


def merge_usage_dicts(
    accumulated: dict[str, Any] | None,
    hop_usage: dict[str, Any] | None,
    *,
    first_hop_measured: bool = True,
) -> dict[str, Any] | None:
    """Merge Interactions usage dicts across continuation hops.

    When `first_hop_measured` is False (hop 1 emitted no usage before checkpoint
    resume), hop 2's re-prefilled `total_input_tokens` is not stamped as
    `initial_input_tokens`.
    """
    if not hop_usage:
        return accumulated
    if accumulated is None:
        merged = dict(hop_usage)
        if not first_hop_measured:
            merged.pop("initial_input_tokens", None)
            merged.pop("initial_tool_use_tokens", None)
        elif merged.get("initial_input_tokens") is None and is_int(
            merged.get("total_input_tokens")
        ):
            merged["initial_input_tokens"] = int(merged["total_input_tokens"])
        return merged

    merged = dict(accumulated)
    if (
        first_hop_measured
        and merged.get("initial_input_tokens") is None
        and is_int(merged.get("total_input_tokens"))
    ):
        merged["initial_input_tokens"] = int(merged["total_input_tokens"])
    for field_name in _USAGE_INT_FIELDS:
        a_val = merged.get(field_name)
        b_val = hop_usage.get(field_name)
        if field_name == "total_tokens":
            if is_int(a_val) and is_int(b_val):
                merged[field_name] = int(a_val) + int(b_val)
            else:
                merged.pop(field_name, None)
        elif is_int(a_val) or is_int(b_val):
            merged[field_name] = (int(a_val) if is_int(a_val) else 0) + (
                int(b_val) if is_int(b_val) else 0
            )

    for list_field, (key_name, count_name) in _USAGE_LIST_MERGE_KEYS.items():
        a_list = merged.get(list_field)
        b_list = hop_usage.get(list_field)
        if not isinstance(a_list, list) and not isinstance(b_list, list):
            continue
        by_key: dict[str, int] = {}
        order: list[str] = []
        for entry in [*(a_list or []), *(b_list or [])]:
            if not isinstance(entry, Mapping):
                continue
            k = str(entry.get(key_name, ""))
            cnt = entry.get(count_name)
            if k not in by_key:
                order.append(k)
                by_key[k] = 0
            if is_int(cnt):
                by_key[k] += int(cnt)
        merged[list_field] = [{key_name: k, count_name: by_key[k]} for k in order]

    for extra_key, extra_val in hop_usage.items():
        if (
            extra_key in _USAGE_INT_FIELDS
            or extra_key in _USAGE_LIST_MERGE_KEYS
            or extra_key in ("initial_input_tokens", "initial_tool_use_tokens")
        ):
            continue
        existing = merged.get(extra_key)
        if is_int(extra_val) and is_int(existing):
            merged[extra_key] = int(existing) + int(extra_val)
        elif isinstance(extra_val, list) and isinstance(existing, list):
            merged[extra_key] = [*existing, *extra_val]
        elif isinstance(extra_val, Mapping) and isinstance(existing, Mapping):
            merged[extra_key] = {**existing, **extra_val}
        elif extra_val is not None or existing is None:
            merged[extra_key] = extra_val

    return merged


def _usage_output_tokens(usage: Any) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    out = usage.get("total_output_tokens")
    thought = usage.get("total_thought_tokens")
    total = (int(out) if is_int(out) else 0) + (int(thought) if is_int(thought) else 0)
    return total if total > 0 else None


@dataclass
class InteractionsStreamAccumulator:
    """Reconstructs complete Interactions steps, usage, and metadata from SSE."""

    all_steps: list[dict[str, Any]] = field(default_factory=list)
    hop_steps: dict[int, dict[str, Any]] = field(default_factory=dict)
    arg_buffers: dict[int, list[str]] = field(default_factory=dict)
    emitted_call_events: set[int] = field(default_factory=set)
    continuation_ids: list[str] = field(default_factory=list)
    committed_hops: list[_CommittedHop] = field(default_factory=list)
    accumulated_usage: dict[str, Any] | None = None
    first_hop_input_tokens: int | None = None
    first_hop_measured: bool = False
    latest_hop_usage: dict[str, Any] | None = None
    latest_interaction_id: str | None = None
    latest_model: str | None = None
    latest_status: str | None = None
    latest_status_error: dict[str, Any] | None = None
    terminal_interaction: dict[str, Any] | None = None
    _pending_unresumable_terminal: dict[str, Any] | None = None
    current_hop_start_token: str | None = None
    auto_continuation_enabled: bool = True
    checkpoint_token: str | None = None
    checkpoint_usage: dict[str, Any] | None = None
    has_content_since_checkpoint: bool = False
    hop_count: int = 0
    completed_event_count: int = 0
    had_continuation: bool = False
    delivered: bool = False

    def _note_usage(self, raw_usage: Any) -> None:
        if not isinstance(raw_usage, dict) or not raw_usage:
            return
        incoming_reported = usage_reported(interactions_usage_to_model_usage(raw_usage))
        if (
            self.latest_hop_usage is not None
            and usage_reported(interactions_usage_to_model_usage(self.latest_hop_usage))
            and not incoming_reported
        ):
            return
        self.latest_hop_usage = dict(raw_usage)
        if incoming_reported:
            self.delivered = True

    def _record_interaction_id(self, interaction_id: Any) -> None:
        if isinstance(interaction_id, str) and interaction_id:
            self.latest_interaction_id = interaction_id
            if not self.continuation_ids or self.continuation_ids[-1] != interaction_id:
                self.continuation_ids.append(interaction_id)

    def _commit_hop_usage(
        self, hop_usage: dict[str, Any] | None, *, hop_steps: list[dict[str, Any]]
    ) -> None:
        has_usage = isinstance(hop_usage, dict) and usage_reported(
            interactions_usage_to_model_usage(hop_usage)
        )
        reported_usage = (
            dict(hop_usage) if has_usage and isinstance(hop_usage, dict) else None
        )
        if self.hop_count == 1:
            if reported_usage is not None:
                self.first_hop_measured = True
                if self.first_hop_input_tokens is None:
                    self.first_hop_input_tokens = (
                        interactions_usage_input_context_tokens(reported_usage)
                    )
                self.accumulated_usage = merge_usage_dicts(
                    self.accumulated_usage, reported_usage, first_hop_measured=True
                )
        elif reported_usage is not None:
            self.accumulated_usage = merge_usage_dicts(
                self.accumulated_usage,
                reported_usage,
                first_hop_measured=self.first_hop_measured,
            )
        self.committed_hops.append(
            _CommittedHop(
                interaction_id=self.latest_interaction_id,
                steps=list(hop_steps),
                usage=reported_usage,
            )
        )
        self.latest_hop_usage = None

    def merge_polled_interaction(self, polled_ser: dict[str, Any]) -> PolledMergeResult:
        """Merge a polled terminal interaction with previously committed stream hops."""
        raw_id = polled_ser.get("id")
        polled_id = raw_id if isinstance(raw_id, str) and raw_id else None
        raw_polled_usage = polled_ser.get("usage")
        polled_usage = (
            raw_polled_usage
            if isinstance(raw_polled_usage, dict)
            and usage_reported(interactions_usage_to_model_usage(raw_polled_usage))
            else None
        )

        match_idx: int | None = None
        if polled_id is not None:
            for idx in range(len(self.committed_hops) - 1, -1, -1):
                if self.committed_hops[idx].interaction_id == polled_id:
                    match_idx = idx
                    break

        if match_idx is not None:
            prior_hops = self.committed_hops[:match_idx]
            final_hop_usage = (
                polled_usage
                if polled_usage is not None
                else self.committed_hops[match_idx].usage
            )
        else:
            prior_hops = list(self.committed_hops)
            final_hop_usage = polled_usage

        is_continued = len(prior_hops) > 0
        merged_usage: dict[str, Any] | None = None
        first_hop_in: int | None = None
        if is_continued:
            first_measured = False
            for idx, hop in enumerate(prior_hops):
                if idx == 0 and hop.usage is not None:
                    first_measured = True
                    first_hop_in = interactions_usage_input_context_tokens(hop.usage)
                if hop.usage is not None:
                    merged_usage = merge_usage_dicts(
                        merged_usage, hop.usage, first_hop_measured=first_measured
                    )
            if final_hop_usage is not None:
                merged_usage = merge_usage_dicts(
                    merged_usage, final_hop_usage, first_hop_measured=first_measured
                )
        else:
            merged_usage = final_hop_usage

        result = dict(polled_ser)
        if merged_usage is not None:
            result["usage"] = merged_usage

        if is_continued:
            prior_steps = [s for hop in prior_hops for s in hop.steps]
            if prior_steps:
                raw_tail = result.get("steps")
                tail_steps = list(raw_tail) if isinstance(raw_tail, list) else []
                while tail_steps and not is_output_step(tail_steps[0]):
                    tail_steps.pop(0)
                result["steps"] = [*prior_steps, *tail_steps]
            cont_ids = [h.interaction_id for h in prior_hops if h.interaction_id]
            if polled_id is not None and (not cont_ids or cont_ids[-1] != polled_id):
                cont_ids.append(polled_id)
            if cont_ids:
                result["continuation_ids"] = cont_ids

        return PolledMergeResult(
            interaction=result,
            first_hop_input_tokens=first_hop_in,
            is_continued=is_continued,
        )

    def latest_usage_snapshot(
        self,
        extra_usage: dict[str, Any] | None = None,
        *,
        extra_is_next_hop: bool = False,
    ) -> dict[str, Any] | None:
        """Return merged usage across completed hops, active hop, and error usage.

        Same-hop `extra_usage` replaces in-flight usage when reported (preventing
        active-hop double counting); set `extra_is_next_hop=True` only when
        `extra_usage` comes from a failed pre-stream resume request on the next hop.
        """
        in_flight = self.latest_hop_usage or self.checkpoint_usage
        allow_initial = self.first_hop_measured or self.hop_count == 0
        if extra_usage and not extra_is_next_hop:
            active = (
                extra_usage
                if usage_reported(interactions_usage_to_model_usage(extra_usage))
                or in_flight is None
                else in_flight
            )
            return merge_usage_dicts(
                self.accumulated_usage, active, first_hop_measured=allow_initial
            )
        merged = merge_usage_dicts(
            self.accumulated_usage, in_flight, first_hop_measured=allow_initial
        )
        if extra_usage:
            in_flight_reported = in_flight is not None and usage_reported(
                interactions_usage_to_model_usage(in_flight)
            )
            merged = merge_usage_dicts(
                merged,
                extra_usage,
                first_hop_measured=self.first_hop_measured
                or (self.hop_count == 0 and in_flight_reported),
            )
        return merged

    def _finalize_step(self, index: int) -> dict[str, Any] | None:
        step = self.hop_steps.get(index)
        if step is None:
            return None
        chunks = self.arg_buffers.pop(index, None)
        if chunks is not None:
            raw_args = "".join(chunks)
            if raw_args.strip() == "":
                if not step.get("arguments"):
                    step["arguments"] = {}
            else:
                try:
                    parsed = json.loads(raw_args)
                except (json.JSONDecodeError, RecursionError):
                    step[RAW_TOOL_ARGUMENTS_KEY] = raw_args
                else:
                    if isinstance(parsed, dict):
                        step["arguments"] = parsed
                    else:
                        step[RAW_TOOL_ARGUMENTS_KEY] = raw_args
        return step

    def _flush_hop_steps(self, fallback_steps: Any = None) -> list[dict[str, Any]]:
        flushed: list[dict[str, Any]] = []
        for idx in sorted(self.hop_steps):
            self._finalize_step(idx)
            step = self.hop_steps[idx]
            self.all_steps.append(step)
            flushed.append(step)
        if not self.hop_steps and isinstance(fallback_steps, list):
            for step in fallback_steps:
                if isinstance(step, dict):
                    self.all_steps.append(step)
                    flushed.append(step)
                    if is_output_step(step):
                        self.delivered = True
        self.hop_steps.clear()
        self.arg_buffers.clear()
        self.emitted_call_events.clear()
        return flushed

    async def _replay_committed_stream_state(self) -> None:
        """Re-emit committed prior-hop deltas and token baseline after stream restart."""
        if model_stream_requested():
            for step in self.all_steps:
                step_type = step.get("type")
                if step_type == "model_output":
                    content = step.get("content")
                    if isinstance(content, list):
                        for item in content:
                            if (
                                isinstance(item, Mapping)
                                and item.get("type") == "text"
                                and isinstance(item.get("text"), str)
                                and item["text"]
                            ):
                                await report_model_stream_delta(
                                    StreamTextEvent(text=item["text"])
                                )
                elif step_type == "thought":
                    summary = step.get("summary")
                    summary_text = self._extract_summary_delta_text(summary)
                    if summary_text:
                        await report_model_stream_delta(
                            StreamReasoningEvent(reasoning=summary_text)
                        )
                elif step_type == "function_call":
                    call_id = (
                        step.get("id") if isinstance(step.get("id"), str) else None
                    )
                    fn_name = (
                        step.get("name") if isinstance(step.get("name"), str) else None
                    )
                    args = step.get("arguments")
                    args_str = (
                        json.dumps(args, ensure_ascii=False)
                        if isinstance(args, dict)
                        else "{}"
                    )
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=call_id or None,
                            function=fn_name or None,
                            arguments=args_str,
                        )
                    )
        kept_tokens = _usage_output_tokens(self.accumulated_usage)
        if kept_tokens is not None:
            report_model_stream_progress(kept_tokens)
            report_model_stream_start()

    def _build_terminal_from_error(
        self,
        *,
        status: str,
        code: str | None,
        message: str,
        error_usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._flush_hop_steps()
        usage = self.latest_usage_snapshot(extra_usage=error_usage)
        if usage and usage_reported(interactions_usage_to_model_usage(usage)):
            self.delivered = True
        terminal: dict[str, Any] = {
            "status": status,
            "steps": list(self.all_steps),
            "errors": [
                {
                    **({"code": code} if code else {}),
                    "message": message,
                }
            ],
        }
        if self.latest_interaction_id:
            terminal["id"] = self.latest_interaction_id
        if self.latest_model:
            terminal["model"] = self.latest_model
        if usage is not None:
            terminal["usage"] = usage
        if len(self.continuation_ids) > 1 or (
            self.hop_count > 1 and self.continuation_ids
        ):
            terminal["continuation_ids"] = list(self.continuation_ids)
        return terminal

    def finalize_on_eof(
        self,
        *,
        allow_non_terminal: bool = False,
    ) -> dict[str, Any] | None:
        """Return a terminal dict on stream EOF, or non-terminal stub when polling."""
        if self.terminal_interaction is not None:
            return self.terminal_interaction
        if self._pending_unresumable_terminal is not None:
            self.terminal_interaction = self._pending_unresumable_terminal
            self._pending_unresumable_terminal = None
            return self.terminal_interaction
        if (
            allow_non_terminal
            and self.latest_status in _NON_TERMINAL_EOF_STATUSES
            and self.latest_interaction_id
        ):
            self._flush_hop_steps()
            stub: dict[str, Any] = {
                "id": self.latest_interaction_id,
                "status": self.latest_status,
                "steps": list(self.all_steps),
            }
            if self.latest_model:
                stub["model"] = self.latest_model
            usage = self.latest_usage_snapshot()
            if usage is not None:
                stub["usage"] = usage
            if len(self.continuation_ids) > 1 or (
                self.hop_count > 1 and self.continuation_ids
            ):
                stub["continuation_ids"] = list(self.continuation_ids)
            return stub
        if self.latest_status in ("failed", "cancelled"):
            err_body: Any = (
                {"error": self.latest_status_error}
                if isinstance(self.latest_status_error, Mapping)
                else {}
            )
            parsed = extract_error_code_and_message(
                err_body,
                f"Interaction stream ended with status='{self.latest_status}'.",
            )
            err_msg = (
                parsed.message
                or f"Interaction ended with status='{self.latest_status}'."
            )
            err_usage = extract_error_usage(err_body)
            if self.latest_status == "failed" and is_convertible_interactions_error(
                parsed.code, err_msg
            ):
                self.terminal_interaction = self._build_terminal_from_error(
                    status="failed",
                    code=parsed.code,
                    message=err_msg,
                    error_usage=err_usage,
                )
                return self.terminal_interaction
            classification = classify_interactions_error_code(parsed.code, err_msg)
            retryable = (
                True
                if self.latest_status == "failed" and self.latest_status_error is None
                else classification.retryable
            )
            raise GoogleInteractionsError(
                err_msg,
                code=parsed.code or self.latest_status,
                retryable=retryable,
                rate_limit=classification.rate_limit,
                interaction_id=self.latest_interaction_id,
                body=self.latest_status_error
                or {"status": self.latest_status, "message": err_msg},
            )
        return None

    async def process_event(self, event: Any) -> None:
        raw = serialize_interactions_obj(event)
        if not isinstance(raw, dict):
            report_model_stream_progress()
            return

        event_type = str(raw.get("event_type") or "")
        if event_type in (
            "interaction.created",
            "interaction.status_update",
            "step.start",
            "step.delta",
            "step.stop",
            "interaction.completed",
            "interaction.failed",
            "interaction.cancelled",
            "error",
        ):
            self._pending_unresumable_terminal = None

        if event_type == "interaction.created":
            self.latest_status_error = None
            if (
                self.checkpoint_token is not None
                and not self.has_content_since_checkpoint
            ):
                pre_usage = self.latest_hop_usage or self.checkpoint_usage
                had_pre_checkpoint = bool(
                    self.hop_steps or self.arg_buffers or pre_usage
                )
                flushed = self._flush_hop_steps()
                if had_pre_checkpoint:
                    self.hop_count += 1
                    self.had_continuation = True
                    self._commit_hop_usage(pre_usage, hop_steps=flushed)
                self.current_hop_start_token = self.checkpoint_token
                self.checkpoint_token = None
                self.checkpoint_usage = None
                self.has_content_since_checkpoint = False
                report_model_stream_start()
            elif self.hop_steps or self.arg_buffers:
                self.hop_steps.clear()
                self.arg_buffers.clear()
                self.emitted_call_events.clear()
                self.checkpoint_token = None
                self.checkpoint_usage = None
                self.latest_hop_usage = None
                self.has_content_since_checkpoint = False
                await report_model_stream_restart()
                if self.all_steps or self.accumulated_usage is not None:
                    await self._replay_committed_stream_state()
            inter = raw.get("interaction")
            if isinstance(inter, dict):
                self._record_interaction_id(inter.get("id"))
                if isinstance(inter.get("model"), str) and inter["model"]:
                    self.latest_model = inter["model"]
                if isinstance(inter.get("status"), str) and inter["status"]:
                    self.latest_status = inter["status"].strip().lower()
            report_model_stream_progress()
            return

        if event_type == "interaction.status_update":
            self._record_interaction_id(raw.get("interaction_id"))
            status = raw.get("status")
            if isinstance(status, str) and status.strip():
                self.latest_status = status.strip().lower()
            err = raw.get("error")
            if isinstance(err, dict):
                self.latest_status_error = err
            status_usage = raw.get("usage")
            self._note_usage(status_usage)
            ckpt_token = raw.get("continuation_token")
            if isinstance(ckpt_token, str) and ckpt_token.strip():
                self.checkpoint_token = ckpt_token.strip()
                self.has_content_since_checkpoint = False
                self.checkpoint_usage = (
                    dict(status_usage) if isinstance(status_usage, dict) else None
                )
            elif (
                self.checkpoint_token is not None
                and not self.has_content_since_checkpoint
                and isinstance(status_usage, dict)
            ):
                self.checkpoint_usage = dict(status_usage)
            report_model_stream_progress(_usage_output_tokens(status_usage))
            return

        if event_type == "step.start":
            self.has_content_since_checkpoint = True
            index = raw.get("index")
            step = raw.get("step")
            if is_int(index) and isinstance(step, dict):
                idx = int(index)
                step_copy = dict(step)
                step_type = step_copy.get("type")
                if step_type == "model_output" and not isinstance(
                    step_copy.get("content"), list
                ):
                    step_copy["content"] = []
                elif (
                    step_type == "thought"
                    and "summary" in step_copy
                    and step_copy["summary"] is None
                ):
                    step_copy.pop("summary", None)
                self.hop_steps[idx] = step_copy
                if is_output_step(step_copy):
                    self.delivered = True
            report_model_stream_progress()
            return

        if event_type == "step.delta":
            self.has_content_since_checkpoint = True
            meta = raw.get("metadata")
            if isinstance(meta, Mapping):
                self._note_usage(meta.get("total_usage"))
            index = raw.get("index")
            delta = raw.get("delta")
            if is_int(index) and isinstance(delta, dict):
                await self._apply_delta(int(index), delta)
            else:
                report_model_stream_progress()
            return

        if event_type == "step.stop":
            self.has_content_since_checkpoint = True
            stop_usage = raw.get("usage")
            self._note_usage(stop_usage)
            index = raw.get("index")
            if is_int(index):
                idx = int(index)
                step = self._finalize_step(idx)
                if (
                    step is not None
                    and step.get("type") == "function_call"
                    and idx not in self.emitted_call_events
                    and model_stream_requested()
                ):
                    self.emitted_call_events.add(idx)
                    call_id = (
                        step.get("id") if isinstance(step.get("id"), str) else None
                    )
                    fn_name = (
                        step.get("name") if isinstance(step.get("name"), str) else None
                    )
                    args = step.get("arguments")
                    args_str = (
                        json.dumps(args, ensure_ascii=False)
                        if isinstance(args, dict)
                        else "{}"
                    )
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=call_id or None,
                            function=fn_name or None,
                            arguments=args_str,
                        )
                    )
            report_model_stream_progress(_usage_output_tokens(stop_usage))
            return

        if event_type == "interaction.completed":
            inter = raw.get("interaction")
            inter_dict: dict[str, Any] = dict(inter) if isinstance(inter, dict) else {}
            self.hop_count += 1
            self.completed_event_count += 1
            self._record_interaction_id(inter_dict.get("id"))
            if isinstance(inter_dict.get("model"), str) and inter_dict["model"]:
                self.latest_model = inter_dict["model"]

            flushed = self._flush_hop_steps(fallback_steps=inter_dict.get("steps"))
            hop_usage = inter_dict.get("usage")
            if isinstance(hop_usage, dict) and usage_reported(
                interactions_usage_to_model_usage(hop_usage)
            ):
                effective_hop_usage: dict[str, Any] | None = hop_usage
            else:
                effective_hop_usage = self.latest_hop_usage or (
                    hop_usage if isinstance(hop_usage, dict) else None
                )
            self._note_usage(effective_hop_usage)
            self._commit_hop_usage(effective_hop_usage, hop_steps=flushed)
            report_model_stream_progress(_usage_output_tokens(effective_hop_usage))

            self.checkpoint_token = None
            self.checkpoint_usage = None
            self.has_content_since_checkpoint = False

            status = str(inter_dict.get("status") or "").strip().lower()
            self.latest_status = status or self.latest_status
            final_interaction = dict(inter_dict)
            if not final_interaction.get("id") and self.latest_interaction_id:
                final_interaction["id"] = self.latest_interaction_id
            if not final_interaction.get("model") and self.latest_model:
                final_interaction["model"] = self.latest_model
            final_interaction["steps"] = list(self.all_steps)
            if self.accumulated_usage is not None:
                final_interaction["usage"] = self.accumulated_usage
            if len(self.continuation_ids) > 1 or (
                self.hop_count > 1 and self.continuation_ids
            ):
                final_interaction["continuation_ids"] = list(self.continuation_ids)

            if status == "requires_continuation":
                self.had_continuation = True
                raw_tok = inter_dict.get("continuation_token")
                cont_tok = (
                    raw_tok.strip()
                    if isinstance(raw_tok, str) and raw_tok.strip()
                    else None
                )
                if (
                    not self.auto_continuation_enabled
                    or cont_tok is None
                    or cont_tok == self.current_hop_start_token
                ):
                    self._pending_unresumable_terminal = final_interaction
                else:
                    self.current_hop_start_token = cont_tok
                report_model_stream_start()
                return

            self.terminal_interaction = final_interaction
            return

        if event_type in ("error", "interaction.failed", "interaction.cancelled"):
            err_obj = raw.get("error")
            parsed = extract_error_code_and_message(
                raw, "Interactions SSE stream error"
            )
            err_msg = parsed.message or "Interactions SSE stream error"
            err_usage = extract_error_usage(raw)
            if is_convertible_interactions_error(parsed.code, err_msg):
                self.terminal_interaction = self._build_terminal_from_error(
                    status="failed",
                    code=parsed.code,
                    message=err_msg,
                    error_usage=err_usage,
                )
                return
            classification = classify_interactions_error_code(parsed.code, err_msg)
            raise GoogleInteractionsError(
                err_msg,
                code=parsed.code or "api_error",
                retryable=classification.retryable,
                rate_limit=classification.rate_limit,
                interaction_id=self.latest_interaction_id,
                body=err_obj if isinstance(err_obj, Mapping) else raw,
            )

        report_model_stream_progress()

    async def _apply_delta(self, index: int, delta: dict[str, Any]) -> None:
        self.delivered = True
        step = self.hop_steps.get(index)
        delta_type = str(delta.get("type") or "")

        if step is None:
            if delta_type in (
                "text",
                "text_annotation",
                "text_annotation_delta",
                "image",
                "image_annotation_delta",
                "audio",
                "video",
                "document",
            ):
                step = {"type": "model_output", "content": []}
            elif delta_type in ("thought_summary", "thought_signature"):
                step = {"type": "thought"}
            elif delta_type in ("arguments", "arguments_delta"):
                step = {"type": "function_call", "id": "", "name": "", "arguments": {}}
            else:
                step = {"type": delta_type or "unknown"}
            self.hop_steps[index] = step

        if delta_type == "text":
            text_chunk = delta.get("text")
            if isinstance(text_chunk, str):
                content_list = step.setdefault("content", [])
                if (
                    isinstance(content_list, list)
                    and content_list
                    and isinstance(content_list[-1], dict)
                    and content_list[-1].get("type") == "text"
                ):
                    content_list[-1]["text"] = (
                        str(content_list[-1].get("text", "")) + text_chunk
                    )
                elif isinstance(content_list, list):
                    content_list.append({"type": "text", "text": text_chunk})
                if model_stream_requested():
                    await report_model_stream_delta(StreamTextEvent(text=text_chunk))
                else:
                    report_model_stream_progress()
                return

        elif delta_type in ("text_annotation", "text_annotation_delta"):
            annotations = delta.get("annotations")
            if isinstance(annotations, list) and annotations:
                content_list = step.setdefault("content", [])
                if (
                    isinstance(content_list, list)
                    and content_list
                    and isinstance(content_list[-1], dict)
                    and content_list[-1].get("type") == "text"
                ):
                    existing = content_list[-1].setdefault("annotations", [])
                    if isinstance(existing, list):
                        existing.extend(annotations)
                elif isinstance(content_list, list):
                    content_list.append(
                        {"type": "text", "text": "", "annotations": list(annotations)}
                    )
            report_model_stream_progress()
            return

        elif delta_type == "thought_summary":
            chunk_text = self._extract_summary_delta_text(delta.get("content"))
            if chunk_text:
                summary_list = step.setdefault("summary", [])
                if (
                    isinstance(summary_list, list)
                    and summary_list
                    and isinstance(summary_list[-1], dict)
                    and summary_list[-1].get("type") == "text"
                ):
                    summary_list[-1]["text"] = (
                        str(summary_list[-1].get("text", "")) + chunk_text
                    )
                elif isinstance(summary_list, list):
                    summary_list.append({"type": "text", "text": chunk_text})
                if model_stream_requested():
                    await report_model_stream_delta(
                        StreamReasoningEvent(reasoning=chunk_text)
                    )
                else:
                    report_model_stream_progress()
                return

        elif delta_type == "thought_signature":
            sig = delta.get("signature")
            if isinstance(sig, str) and sig:
                existing_sig = step.get("signature")
                step["signature"] = (
                    (existing_sig + sig) if isinstance(existing_sig, str) else sig
                )
            report_model_stream_progress()
            return

        elif delta_type in ("arguments", "arguments_delta"):
            if isinstance(delta.get("id"), str) and delta["id"]:
                step["id"] = delta["id"]
            raw_args = delta.get("arguments")
            call_id = step.get("id") if isinstance(step.get("id"), str) else None
            fn_name = step.get("name") if isinstance(step.get("name"), str) else None
            if isinstance(raw_args, str):
                self.arg_buffers.setdefault(index, []).append(raw_args)
                self.emitted_call_events.add(index)
                if model_stream_requested():
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=call_id or None,
                            function=fn_name or None,
                            arguments=raw_args,
                        )
                    )
                else:
                    report_model_stream_progress()
                return
            if isinstance(raw_args, dict):
                current_args = step.get("arguments")
                if isinstance(current_args, dict):
                    current_args.update(raw_args)
                else:
                    step["arguments"] = dict(raw_args)
                self.emitted_call_events.add(index)
                if model_stream_requested():
                    await report_model_stream_delta(
                        StreamToolCallEvent(
                            id=call_id or None,
                            function=fn_name or None,
                            arguments=json.dumps(raw_args, ensure_ascii=False),
                        )
                    )
                else:
                    report_model_stream_progress()
                return

        elif delta_type == "image_annotation_delta":
            annotations = delta.get("annotations")
            if isinstance(annotations, list) and annotations:
                content_list = step.setdefault("content", [])
                if (
                    isinstance(content_list, list)
                    and content_list
                    and isinstance(content_list[-1], dict)
                    and content_list[-1].get("type") == "image"
                ):
                    existing = content_list[-1].setdefault("annotations", [])
                    if isinstance(existing, list):
                        existing.extend(annotations)
            report_model_stream_progress()
            return

        elif delta_type in ("image", "audio", "video", "document"):
            content_list = step.setdefault("content", [])
            if isinstance(content_list, list):
                content_list.append({k: v for k, v in delta.items() if v is not None})
            report_model_stream_progress()
            return

        else:
            # Server-tool deltas carry full snapshot fields (`arguments`, `result`),
            # not incremental list append chunks; replace cleanly to avoid duplication.
            for k, v in delta.items():
                if k == "type" or v is None:
                    continue
                step[k] = v

        report_model_stream_progress()

    @staticmethod
    def _extract_summary_delta_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, Mapping):
            text = content.get("text")
            return text if isinstance(text, str) else ""
        if isinstance(content, list):
            return "".join(
                item
                if isinstance(item, str)
                else (
                    item["text"]
                    if isinstance(item, Mapping) and isinstance(item.get("text"), str)
                    else ""
                )
                for item in content
            )
        return ""
