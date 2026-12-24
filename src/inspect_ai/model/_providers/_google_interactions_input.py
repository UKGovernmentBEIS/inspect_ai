"""Input message, tool, generation config, and safety conversion for Google Interactions."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from enum import Enum
from logging import getLogger
from typing import Any, Literal, NamedTuple, cast

from google.genai.types import (
    HarmBlockThreshold,
    HarmCategory,
    SafetySetting,
    SafetySettingDict,
)
from shortuuid import uuid

from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
    ContentVideoFormat,
)
from inspect_ai._util.images import inline_media_data
from inspect_ai._util.logger import warn_once
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageSystem,
    ChatMessageTool,
    ChatMessageUser,
)
from inspect_ai.model._compaction.edit import TOOL_RESULT_REMOVED, is_result_cleared
from inspect_ai.model._generate_config import (
    GenerateConfig,
    has_image_output,
    image_output_config,
)
from inspect_ai.model._providers._google_computer_use import (
    computer_result_actions,
    gemini_replay_action_name,
    gemini_replay_args,
    maybe_computer_use_tool,
)
from inspect_ai.model._providers._google_reasoning import (
    GEMINI_FUNCTION_CALL_ID_KEY,
    gemini_anchor_fits,
    gemini_anchors_with_functions,
    gemini_computer_calls,
    gemini_shared_call_ids,
    gemini_supports_minimal_thinking_interactions,
    gemini_thinking_level,
)
from inspect_ai.tool import ToolCall, ToolChoice, ToolFunction, ToolInfo
from inspect_ai.tool._mcp._remote import is_mcp_server_tool, mcp_server_config
from inspect_ai.tool._tools._computer._computer import is_computer_tool_info
from inspect_ai.util._json import json_schema_dump

from ._google_interactions_chain import resolve_stateful_chain
from ._google_interactions_common import (
    INTERACTIONS_SAFETY_DECISION_KEY,
    INTERACTIONS_STEPS_KEY,
    INTERACTIONS_THOUGHT_KEY,
    SERVER_TOOL_RESULT_SPECS,
    InteractionsModelInfo,
    is_google_model_name,
    is_int,
    is_unset,
    option_enabled,
    serialize_interactions_obj,
)

logger = getLogger(__name__)

_VIDEO_MIME_BY_FORMAT: dict[ContentVideoFormat, str] = {
    "mp4": "video/mp4",
    "mpeg": "video/mpeg",
    "mov": "video/mov",
}

_IMAGE_DETAIL_TO_RESOLUTION: dict[str, str] = {
    "low": "low",
    "high": "high",
    "original": "ultra_high",
}

_IMAGE_FORMAT_OPTION_KEYS: dict[str, str] = {
    "aspect_ratio": "aspect_ratio",
    "aspectRatio": "aspect_ratio",
    "image_size": "image_size",
    "imageSize": "image_size",
    "mime_type": "mime_type",
    "mimeType": "mime_type",
    "delivery": "delivery",
}

_FOREIGN_INTERNAL_KEYS: frozenset[str] = frozenset(
    {
        "anthropic",
        "openai",
        "bedrock",
        "grok",
        "mistral",
        "encrypted_content",
        "reasoning_id",
        "thinking_signature",
    }
)

_LIST_RESULT_STEP_TYPES: frozenset[str] = frozenset(
    {
        "google_search_result",
        "url_context_result",
        "google_maps_result",
        "file_search_result",
        "retrieval_result",
        "tool_search_result",
        "processing_result",
    }
)

_VALIDATED_COMBO_TOOL_TYPES: frozenset[str] = frozenset(
    {"google_search", "code_execution"}
)

_THRESHOLD_SHORTHANDS: dict[str, str] = {
    "none": "block_none",
    "block_none": "block_none",
    "off": "off",
    "only_high": "block_only_high",
    "high": "block_only_high",
    "block_only_high": "block_only_high",
    "medium_and_above": "block_medium_and_above",
    "medium": "block_medium_and_above",
    "block_medium_and_above": "block_medium_and_above",
    "low_and_above": "block_low_and_above",
    "low": "block_low_and_above",
    "block_low_and_above": "block_low_and_above",
}


class InteractionsInputSteps(NamedTuple):
    """Converted Interactions input steps and extracted system instruction."""

    steps: list[dict[str, Any]]
    system_instruction: str | None


class InteractionsConfigParams(NamedTuple):
    """Converted Interactions `generation_config` and `response_format` payloads."""

    generation_config: dict[str, Any]
    response_format: dict[str, Any] | list[dict[str, Any]] | None


# ---------------------------------------------------------------------------
# Multimodal & Input Step Conversion
# ---------------------------------------------------------------------------


def _normalize_video_mime_type(mime_type: str) -> str:
    """Normalize QuickTime MIME type to Interactions `video/mov`."""
    return "video/mov" if mime_type.lower() == "video/quicktime" else mime_type


def _normalize_processing(processing: Any) -> Any:
    """Normalize media `processing` option to lowercase wire format."""
    if isinstance(processing, str):
        return processing.strip().lower() or None
    if isinstance(processing, Mapping):
        normalized = serialize_interactions_obj(processing)
        if not isinstance(normalized, dict) or not normalized:
            return None
        raw_type = normalized.get("type")
        if isinstance(raw_type, str):
            norm_type = raw_type.strip().lower()
            if norm_type == "agentic":
                return "agentic"
            if norm_type:
                normalized["type"] = norm_type
        return normalized
    return None


def _inline_media_item(
    kind: Literal["image", "audio", "video", "document"],
    source: str,
    *,
    mime_hint: str | None = None,
    normalize_video: bool = False,
) -> dict[str, Any]:
    """Decode an Inspect inline data URI into an Interactions wire media block."""
    raw_bytes, mime_type = inline_media_data(source, kind, mime_type_hint=mime_hint)
    return {
        "type": kind,
        "data": base64.b64encode(raw_bytes).decode("ascii"),
        "mime_type": _normalize_video_mime_type(mime_type)
        if normalize_video
        else mime_type,
    }


def _media_content_to_dict(
    content: ContentImage | ContentAudio | ContentVideo | ContentDocument,
) -> dict[str, Any]:
    """Convert an Inspect media content block to an Interactions wire dict."""
    internal = content.internal if isinstance(content.internal, dict) else {}

    if isinstance(content, ContentImage):
        item = _inline_media_item("image", content.image)
        resolution = _IMAGE_DETAIL_TO_RESOLUTION.get(content.detail)
        raw_res = internal.get("resolution")
        if resolution is None and isinstance(raw_res, str) and raw_res.strip():
            resolution = raw_res.strip().lower()
        if resolution is not None:
            item["resolution"] = resolution
        return item

    if isinstance(content, ContentAudio):
        hint = "audio/mpeg" if content.format == "mp3" else "audio/wav"
        item = _inline_media_item("audio", content.audio, mime_hint=hint)
        proc = _normalize_processing(internal.get("processing"))
        if proc is not None:
            item["processing"] = proc
        return item

    if isinstance(content, ContentVideo):
        item = _inline_media_item(
            "video",
            content.video,
            mime_hint=_VIDEO_MIME_BY_FORMAT[content.format],
            normalize_video=True,
        )
        if internal.get("video_metadata") is not None:
            warn_once(
                logger,
                "Gemini Interactions API does not support video_metadata "
                "(fps/start_offset/end_offset); ignoring.",
            )
        raw_name = internal.get("name")
        if isinstance(raw_name, str) and raw_name:
            item["name"] = raw_name
    else:
        item = _inline_media_item(
            "document", content.document, mime_hint=content.mime_type or None
        )

    raw_res = internal.get("resolution")
    if isinstance(raw_res, str) and raw_res.strip():
        item["resolution"] = raw_res.strip().lower()
    proc = _normalize_processing(internal.get("processing"))
    if proc is not None:
        item["processing"] = proc
    return item


def _has_google_reasoning_provenance(
    part: ContentReasoning, message: ChatMessageAssistant
) -> bool:
    """Return True if `part` originated from a Google model."""
    internal = part.internal if isinstance(part.internal, dict) else {}
    if (
        internal.get(INTERACTIONS_THOUGHT_KEY)
        or GEMINI_FUNCTION_CALL_ID_KEY in internal
    ):
        return True
    if any(k in internal for k in _FOREIGN_INTERNAL_KEYS):
        return False
    provider = internal.get("provider")
    if isinstance(provider, str) and provider.strip():
        return provider.strip().lower().startswith(("google", "gemini"))
    if isinstance(part.signature, str) and part.signature.startswith("rs_"):
        return False
    if part.redacted and part.reasoning.startswith("rs_"):
        return False
    return is_google_model_name(message.model)


def _extract_thought_step(
    part: ContentReasoning, message: ChatMessageAssistant
) -> dict[str, Any] | None:
    """Convert a Google `ContentReasoning` block to a `thought` step dict."""
    if not _has_google_reasoning_provenance(part, message):
        return None
    sig = part.signature or (
        part.reasoning if part.redacted and part.reasoning else None
    )
    summary_text = (
        part.summary
        if part.summary
        else (part.reasoning if not part.redacted and part.reasoning else None)
    )
    step: dict[str, Any] = {"type": "thought"}
    if sig:
        step["signature"] = sig
    if summary_text:
        step["summary"] = [{"type": "text", "text": summary_text}]
    return step if len(step) > 1 else None


def _function_call_step_dict(
    tool_call: ToolCall,
    computer_calls: Mapping[str, Any],
) -> dict[str, Any]:
    """Build a `function_call` step dict (without undocumented `signature` key)."""
    if tool_call.function == "computer":
        sent = computer_calls.get(tool_call.id)
        action_name = gemini_replay_action_name(
            tool_call, sent.action if sent is not None else None
        )
        args = gemini_replay_args(action_name, tool_call, sent)
        return {
            "type": "function_call",
            "id": tool_call.id,
            "name": action_name,
            "arguments": serialize_interactions_obj(args),
        }
    return {
        "type": "function_call",
        "id": tool_call.id,
        "name": tool_call.function,
        "arguments": serialize_interactions_obj(tool_call.arguments),
    }


def _clear_server_tool_result_step(step: dict[str, Any]) -> dict[str, Any]:
    """Clear a server-tool result step while preserving its wire field types."""
    step_type = str(step.get("type") or "")
    updated = dict(step)
    if step_type in _LIST_RESULT_STEP_TYPES:
        if "result" in updated:
            updated["result"] = []
        if "results" in updated and isinstance(updated["results"], list):
            updated["results"] = []
        return updated
    if "result" in updated:
        updated["result"] = (
            [] if isinstance(updated["result"], list) else TOOL_RESULT_REMOVED
        )
    return updated


def _replay_server_tool_use_steps(part: ContentToolUse) -> list[dict[str, Any]]:
    """Convert an Inspect `ContentToolUse` back into Interactions wire steps."""
    cleared = is_result_cleared(part)
    internal = part.internal if isinstance(part.internal, dict) else {}

    stored_steps = internal.get(INTERACTIONS_STEPS_KEY)
    if isinstance(stored_steps, list):
        replayed: list[dict[str, Any]] = []
        for raw_step in stored_steps:
            if not isinstance(raw_step, Mapping):
                continue
            serialized_step = serialize_interactions_obj(raw_step)
            if not isinstance(serialized_step, dict):
                continue
            if cleared and serialized_step.get("type") in SERVER_TOOL_RESULT_SPECS:
                serialized_step = _clear_server_tool_result_step(serialized_step)
            replayed.append(serialized_step)
        return replayed

    if part.tool_type == "code_execution":
        call_id = part.id or f"code_exec_{uuid()}"
        lang = (part.name or "").strip().lower().removeprefix("language_") or "python"
        steps: list[dict[str, Any]] = []
        gemini_parts = internal.get("gemini_parts")
        if isinstance(gemini_parts, list) and gemini_parts:
            first_part = gemini_parts[0]
            if isinstance(first_part, Mapping):
                raw_sig = first_part.get("thought_signature")
                if isinstance(raw_sig, str) and raw_sig:
                    steps.append({"type": "thought", "signature": raw_sig})
        steps.append(
            {
                "type": "code_execution_call",
                "id": call_id,
                "arguments": {"language": lang, "code": part.arguments},
            }
        )
        if part.result or part.error or cleared:
            result_text = (
                TOOL_RESULT_REMOVED
                if cleared
                else (part.error if part.error and not part.result else part.result)
            )
            steps.append(
                {
                    "type": "code_execution_result",
                    "call_id": call_id,
                    "result": result_text,
                    "is_error": bool(part.error) and not cleared,
                }
            )
        return steps

    return []


def _convert_system_messages(messages: Sequence[ChatMessage]) -> str | None:
    """Extract and join all `ChatMessageSystem` text into `system_instruction`."""
    chunks: list[str] = []
    for message in messages:
        if not isinstance(message, ChatMessageSystem):
            continue
        if isinstance(message.content, str):
            if message.content:
                chunks.append(message.content)
        else:
            for part in message.content:
                if isinstance(part, ContentText):
                    if part.text:
                        chunks.append(part.text)
                else:
                    warn_once(
                        logger,
                        f"Interactions API system_instruction only supports text; "
                        f"ignoring '{part.type}' content in system message.",
                    )
    return "\n\n".join(chunks) if chunks else None


def _convert_user_message(message: ChatMessageUser) -> dict[str, Any] | None:
    """Convert a `ChatMessageUser` to a `user_input` step dict (or None if empty)."""
    items: list[dict[str, Any]] = []
    if isinstance(message.content, str):
        if message.content != "":
            items.append({"type": "text", "text": message.content})
    else:
        for part in message.content:
            if isinstance(part, ContentText):
                if part.text != "":
                    items.append({"type": "text", "text": part.text})
            elif isinstance(
                part, (ContentImage, ContentAudio, ContentVideo, ContentDocument)
            ):
                items.append(_media_content_to_dict(part))
    return {"type": "user_input", "content": items} if items else None


class _PendingCall(NamedTuple):
    """Unanswered assistant function call tracked for `safety_acknowledgement`."""

    call_id: str
    name: str
    flagged: bool


class _AssistantSteps(NamedTuple):
    """Converted wire steps and per-occurrence pending calls for an assistant turn."""

    steps: list[dict[str, Any]]
    pending_calls: list[_PendingCall]


def _convert_assistant_message(message: ChatMessageAssistant) -> _AssistantSteps:
    """Convert a `ChatMessageAssistant` into ordered Interactions steps."""
    assistant_steps: list[dict[str, Any]] = []
    pending_calls: list[_PendingCall] = []
    pending_model_content: list[dict[str, Any]] = []
    emitted_tool_calls: set[int] = set()
    last_emitted_sig: str | None = None

    computer_calls = gemini_computer_calls(message)
    shared_ids = gemini_shared_call_ids(message)
    emitted_shared_sig_ids: set[str] = set()

    def _flush_model_output() -> None:
        if pending_model_content:
            assistant_steps.append(
                {"type": "model_output", "content": list(pending_model_content)}
            )
            pending_model_content.clear()

    content_items: Sequence[Content]
    if isinstance(message.content, str):
        content_items = (
            [ContentText(text=message.content)] if message.content != "" else []
        )
    else:
        content_items = gemini_anchors_with_functions(message) or message.content

    for part in content_items:
        if isinstance(part, ContentReasoning):
            internal = part.internal if isinstance(part.internal, dict) else None
            function_call_id = (
                internal.get(GEMINI_FUNCTION_CALL_ID_KEY)
                if internal is not None
                else None
            )
            if isinstance(function_call_id, str):
                _flush_model_output()
                tool_call = next(
                    (
                        tc
                        for tc in message.tool_calls or []
                        if tc.id == function_call_id
                        and id(tc) not in emitted_tool_calls
                    ),
                    None,
                )
                if tool_call is None or not gemini_anchor_fits(part, tool_call):
                    last_emitted_sig = None
                    continue

                thought_sig = (
                    part.reasoning
                    if part.redacted and part.reasoning
                    else (
                        part.signature
                        if isinstance(part.signature, str) and part.signature
                        else None
                    )
                )
                if (
                    thought_sig
                    and thought_sig != last_emitted_sig
                    and (
                        tool_call.id not in shared_ids
                        or tool_call.id not in emitted_shared_sig_ids
                    )
                ):
                    assistant_steps.append(
                        {"type": "thought", "signature": thought_sig}
                    )
                    last_emitted_sig = thought_sig
                    if tool_call.id in shared_ids:
                        emitted_shared_sig_ids.add(tool_call.id)

                fc_step = _function_call_step_dict(tool_call, computer_calls)
                anchor_flagged = (
                    internal is not None
                    and internal.get(INTERACTIONS_SAFETY_DECISION_KEY) is True
                )
                args_flagged = (
                    isinstance(tool_call.arguments, Mapping)
                    and "safety_decision" in tool_call.arguments
                )
                assistant_steps.append(fc_step)
                pending_calls.append(
                    _PendingCall(
                        call_id=str(fc_step.get("id") or ""),
                        name=str(fc_step.get("name") or ""),
                        flagged=anchor_flagged or args_flagged,
                    )
                )
                emitted_tool_calls.add(id(tool_call))
                continue

            thought_step = _extract_thought_step(part, message)
            if thought_step is not None:
                _flush_model_output()
                assistant_steps.append(thought_step)
                if "signature" in thought_step:
                    last_emitted_sig = thought_step["signature"]
        elif isinstance(part, ContentToolUse):
            _flush_model_output()
            last_emitted_sig = None
            assistant_steps.extend(_replay_server_tool_use_steps(part))
        elif isinstance(part, ContentText):
            if part.text != "":
                pending_model_content.append({"type": "text", "text": part.text})
        elif isinstance(
            part, (ContentImage, ContentAudio, ContentVideo, ContentDocument)
        ):
            pending_model_content.append(_media_content_to_dict(part))

    _flush_model_output()

    for tool_call in message.tool_calls or []:
        if id(tool_call) in emitted_tool_calls:
            continue
        fc_step = _function_call_step_dict(tool_call, computer_calls)
        args_flagged = (
            isinstance(tool_call.arguments, Mapping)
            and "safety_decision" in tool_call.arguments
        )
        assistant_steps.append(fc_step)
        pending_calls.append(
            _PendingCall(
                call_id=str(fc_step.get("id") or ""),
                name=str(fc_step.get("name") or ""),
                flagged=args_flagged,
            )
        )
        emitted_tool_calls.add(id(tool_call))

    return _AssistantSteps(steps=assistant_steps, pending_calls=pending_calls)


def _convert_tool_message(
    message: ChatMessageTool,
    *,
    computer_action: str | None,
) -> dict[str, Any]:
    """Convert a `ChatMessageTool` directly to a `function_result` step dict."""
    call_id = message.tool_call_id or ""
    is_error = message.error is not None

    media_items: list[dict[str, Any]] = []
    text_parts: list[str] = []
    ordered_items: list[dict[str, Any]] = []
    if isinstance(message.content, list):
        for part in message.content:
            if isinstance(part, ContentText):
                if part.text != "":
                    text_parts.append(part.text)
                    ordered_items.append({"type": "text", "text": part.text})
            elif isinstance(
                part, (ContentImage, ContentAudio, ContentVideo, ContentDocument)
            ):
                media_dict = _media_content_to_dict(part)
                media_items.append(media_dict)
                ordered_items.append(media_dict)

    if message.function == "computer":
        name: str | None = computer_action or (
            call_id.rsplit("_", 1)[0] if call_id else "computer"
        )
        text_val = message.error.message if message.error is not None else message.text
        computer_payload: dict[str, Any] = {
            "content": text_val,
            "safety_acknowledgement": "true",
            "url": "",
        }
        if media_items:
            result: Any = [
                {
                    "type": "text",
                    "text": json.dumps(
                        computer_payload, ensure_ascii=False, separators=(",", ":")
                    ),
                },
                *media_items,
            ]
        else:
            result = computer_payload
    else:
        name = message.function or None
        if message.error is not None:
            err_text = message.error.message or "\n".join(text_parts) or message.text
            if media_items:
                result = (
                    [{"type": "text", "text": err_text}, *media_items]
                    if err_text
                    else list(media_items)
                )
            else:
                result = err_text
        elif isinstance(message.content, str):
            result = message.content
        elif media_items:
            result = ordered_items
        else:
            result = "\n".join(text_parts)

    step: dict[str, Any] = {
        "type": "function_result",
        "call_id": call_id,
        "result": result,
        "is_error": is_error,
    }
    if name:
        step["name"] = name
    return step


def _merge_safety_ack_into_list_result(
    items: list[Any], *, is_error: bool
) -> list[Any]:
    """Merge `safety_acknowledgement: 'true'` into a list `function_result.result`."""
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        try:
            parsed = json.loads(raw_text)
        except (json.JSONDecodeError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("safety_acknowledgement") == "true":
                return items
            merged_obj = {**parsed, "safety_acknowledgement": "true"}
        else:
            payload_key = "error" if is_error else "output"
            merged_obj = {payload_key: raw_text, "safety_acknowledgement": "true"}
        updated = list(items)
        updated[idx] = {
            **item,
            "text": json.dumps(merged_obj, ensure_ascii=False, separators=(",", ":")),
        }
        return updated

    ack_block = {
        "type": "text",
        "text": json.dumps(
            {"safety_acknowledgement": "true"},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
    }
    return [ack_block, *items]


def _seed_pending_calls(message: ChatMessageAssistant) -> list[_PendingCall]:
    """Return per-occurrence `_PendingCall` entries for a sliced-out anchor turn."""
    anchor_flags_by_id: dict[str, list[bool]] = {}
    if isinstance(message.content, list):
        for part in message.content:
            if isinstance(part, ContentReasoning) and isinstance(part.internal, dict):
                cid = part.internal.get(GEMINI_FUNCTION_CALL_ID_KEY)
                if isinstance(cid, str):
                    anchor_flags_by_id.setdefault(cid, []).append(
                        part.internal.get(INTERACTIONS_SAFETY_DECISION_KEY) is True
                    )
    seen_counts: dict[str, int] = {}
    pending: list[_PendingCall] = []
    for tc in message.tool_calls or []:
        occ = seen_counts.get(tc.id, 0)
        seen_counts[tc.id] = occ + 1
        flags = anchor_flags_by_id.get(tc.id, [])
        anchor_flagged = flags[occ] if occ < len(flags) else False
        args_flagged = (
            isinstance(tc.arguments, Mapping) and "safety_decision" in tc.arguments
        )
        pending.append(
            _PendingCall(
                call_id=tc.id,
                name=tc.function,
                flagged=anchor_flagged or args_flagged,
            )
        )
    return pending


def _apply_safety_acknowledgement(step: dict[str, Any]) -> None:
    """Attach `safety_acknowledgement: 'true'` to a `function_result` step in place."""
    res = step.get("result")
    is_err = bool(step.get("is_error"))
    if isinstance(res, str):
        payload_key = "error" if is_err else "output"
        step["result"] = {payload_key: res, "safety_acknowledgement": "true"}
    elif isinstance(res, dict):
        if "safety_acknowledgement" not in res:
            step["result"] = {**res, "safety_acknowledgement": "true"}
    elif isinstance(res, list):
        step["result"] = _merge_safety_ack_into_list_result(res, is_error=is_err)


def interactions_input_steps(
    messages: list[ChatMessage],
    model_info: InteractionsModelInfo | None = None,
    previous_interaction_id: str | None = None,
    *,
    resumed_from_index: int | None = None,
) -> InteractionsInputSteps:
    """Convert Inspect `ChatMessage[]` to Interactions `steps` and `system_instruction`."""
    del model_info
    system_instruction = _convert_system_messages(messages)
    computer_actions = computer_result_actions(messages)

    slice_anchor_index = resumed_from_index
    if slice_anchor_index is None and previous_interaction_id:
        chain_slice = resolve_stateful_chain(
            messages, explicit_previous_interaction_id=previous_interaction_id
        )
        slice_anchor_index = chain_slice.resumed_from_index
    start_index = slice_anchor_index + 1 if slice_anchor_index is not None else 0

    unanswered: list[_PendingCall] = []
    if (
        slice_anchor_index is not None
        and 0 <= slice_anchor_index < len(messages)
        and isinstance(messages[slice_anchor_index], ChatMessageAssistant)
    ):
        anchor_msg = messages[slice_anchor_index]
        assert isinstance(anchor_msg, ChatMessageAssistant)
        unanswered = _seed_pending_calls(anchor_msg)

    steps: list[dict[str, Any]] = []
    in_model_turn = False
    for idx in range(start_index, len(messages)):
        message = messages[idx]
        if isinstance(message, ChatMessageSystem):
            continue
        if isinstance(message, ChatMessageUser):
            in_model_turn = False
            user_step = _convert_user_message(message)
            if user_step is not None:
                steps.append(user_step)
        elif isinstance(message, ChatMessageAssistant):
            if not in_model_turn:
                unanswered.clear()
                in_model_turn = True
            converted = _convert_assistant_message(message)
            unanswered.extend(converted.pending_calls)
            steps.extend(converted.steps)
        elif isinstance(message, ChatMessageTool):
            in_model_turn = False
            tool_step = _convert_tool_message(
                message, computer_action=computer_actions[idx]
            )
            call_id = str(tool_step.get("call_id") or "")
            name = str(tool_step.get("name") or "")
            matched = next(
                (entry for entry in unanswered if call_id and entry.call_id == call_id),
                None,
            ) or next(
                (
                    entry
                    for entry in unanswered
                    if name
                    and entry.name == name
                    and (not call_id or not entry.call_id)
                ),
                None,
            )
            if matched is not None:
                unanswered.remove(matched)
                if matched.flagged:
                    _apply_safety_acknowledgement(tool_step)
            steps.append(tool_step)

    return InteractionsInputSteps(steps=steps, system_instruction=system_instruction)


# ---------------------------------------------------------------------------
# Tools & tool_choice Conversion
# ---------------------------------------------------------------------------


def _google_search_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    wire: dict[str, Any] = {"type": "google_search"}
    options = tool.options if isinstance(tool.options, Mapping) else {}
    gemini_opts = options.get("gemini")
    src: Mapping[str, Any] = (
        gemini_opts if isinstance(gemini_opts, Mapping) else options
    )
    search_types = src.get("search_types")
    if isinstance(search_types, Sequence) and not isinstance(search_types, str):
        wire["search_types"] = [str(st) for st in search_types]
    if isinstance(gemini_opts, Mapping):
        unsupported = sorted(k for k in gemini_opts if k != "search_types")
        if unsupported:
            warn_once(
                logger,
                f"Interactions API google_search does not support options "
                f"{unsupported}; omitting them.",
            )
    return wire


def _computer_use_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    options = tool.options if isinstance(tool.options, Mapping) else {}
    cu_opts = options.get("computer_use")
    src: Mapping[str, Any] = cu_opts if isinstance(cu_opts, Mapping) else options
    env = src.get("environment")
    wire: dict[str, Any] = {
        "type": "computer_use",
        "environment": (
            env.strip().lower().removeprefix("environment_")
            if isinstance(env, str) and env.strip()
            else "browser"
        ),
    }
    excluded = src.get("excluded_predefined_functions")
    if isinstance(excluded, Sequence) and not isinstance(excluded, str):
        wire["excluded_predefined_functions"] = [str(fn) for fn in excluded]
    if isinstance(src.get("enable_prompt_injection_detection"), bool):
        wire["enable_prompt_injection_detection"] = src[
            "enable_prompt_injection_detection"
        ]
    disabled = src.get("disabled_safety_policies")
    if isinstance(disabled, Sequence) and not isinstance(disabled, str):
        wire["disabled_safety_policies"] = [str(p) for p in disabled]
    return wire


def _mcp_server_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    if not is_mcp_server_tool(tool):
        raise ValueError(
            "Raw dict mcp_server tool options are not supported because they "
            "bypass remote MCP approval checks and ToolInfo credential redaction; "
            "construct remote MCP tools with mcp_server_http() or mcp_server_sse() "
            "using execution='remote'."
        )
    cfg = mcp_server_config(tool)
    wire: dict[str, Any] = {
        "type": "mcp_server",
        "name": cfg.name,
        "url": cfg.url,
    }
    if cfg.headers:
        wire["headers"] = dict(cfg.headers)
    if isinstance(cfg.tools, list):
        wire["allowed_tools"] = [{"mode": "auto", "tools": list(cfg.tools)}]
    return wire


def _file_search_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    options = tool.options if isinstance(tool.options, Mapping) else {}
    fs_opts = options.get("file_search")
    src: Mapping[str, Any] = fs_opts if isinstance(fs_opts, Mapping) else options
    wire: dict[str, Any] = {"type": "file_search"}
    stores = src.get("file_search_store_names")
    if isinstance(stores, Sequence) and not isinstance(stores, str):
        wire["file_search_store_names"] = [str(s) for s in stores]
    if is_int(src.get("top_k")):
        wire["top_k"] = int(src["top_k"])
    if isinstance(src.get("metadata_filter"), str):
        wire["metadata_filter"] = src["metadata_filter"]
    return wire


def _google_maps_wire_tool(tool: ToolInfo) -> dict[str, Any]:
    options = tool.options if isinstance(tool.options, Mapping) else {}
    gm_opts = options.get("google_maps")
    src: Mapping[str, Any] = gm_opts if isinstance(gm_opts, Mapping) else options
    wire: dict[str, Any] = {"type": "google_maps"}
    if isinstance(src.get("enable_widget"), bool):
        wire["enable_widget"] = src["enable_widget"]
    lat = src.get("latitude")
    if isinstance(lat, (int, float)) and not isinstance(lat, bool):
        wire["latitude"] = float(lat)
    lon = src.get("longitude")
    if isinstance(lon, (int, float)) and not isinstance(lon, bool):
        wire["longitude"] = float(lon)
    return wire


def _convert_single_tool(
    tool: ToolInfo,
    model_info: InteractionsModelInfo,
    *,
    allow_internal: bool,
) -> dict[str, Any]:
    """Convert one Inspect `ToolInfo` to an Interactions wire tool dict."""
    options = tool.options if isinstance(tool.options, Mapping) else {}
    opt_type = options.get("type")
    supports_builtin_gemini = model_info.is_gemini() and not model_info.is_gemini_1_5()

    if allow_internal:
        if (
            tool.name == "web_search"
            and option_enabled(options, "gemini")
            and supports_builtin_gemini
        ) or (tool.name == "google_search" and opt_type == "google_search"):
            return _google_search_wire_tool(tool)

        providers = options.get("providers")
        if (
            tool.name == "code_execution"
            and isinstance(providers, Mapping)
            and option_enabled(providers, "google")
            and supports_builtin_gemini
        ) or (tool.name == "code_execution" and opt_type == "code_execution"):
            return {"type": "code_execution"}

        if (
            (
                is_computer_tool_info(tool)
                and maybe_computer_use_tool(model_info.model_family(), tool) is not None
            )
            or opt_type == "computer_use"
            or option_enabled(options, "computer_use")
        ):
            return _computer_use_wire_tool(tool)

        if (
            is_mcp_server_tool(tool)
            or opt_type == "mcp_server"
            or option_enabled(options, "mcp_server")
        ):
            return _mcp_server_wire_tool(tool)

        if supports_builtin_gemini and (
            opt_type == "url_context" or option_enabled(options, "url_context")
        ):
            return {"type": "url_context"}

        if supports_builtin_gemini and (
            opt_type == "file_search" or option_enabled(options, "file_search")
        ):
            return _file_search_wire_tool(tool)

        if supports_builtin_gemini and (
            opt_type == "google_maps" or option_enabled(options, "google_maps")
        ):
            return _google_maps_wire_tool(tool)

    fn_tool: dict[str, Any] = {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
    }
    if tool.parameters.properties:
        fn_tool["parameters"] = json_schema_dump(tool.parameters)
    return fn_tool


def interactions_tools(
    tools: list[ToolInfo],
    model_info: InteractionsModelInfo,
    config: GenerateConfig | None = None,
) -> list[dict[str, Any]]:
    """Convert Inspect `ToolInfo[]` to Interactions wire tool declarations."""
    allow_internal = config is None or config.internal_tools is not False
    return [
        _convert_single_tool(tool, model_info, allow_internal=allow_internal)
        for tool in tools
    ]


def interactions_tool_choice(
    tool_choice: ToolChoice,
    wire_tools: Sequence[dict[str, Any]],
) -> str | dict[str, Any] | None:
    """Map Inspect `ToolChoice` to Interactions `generation_config.tool_choice`."""
    if not wire_tools or not any(t.get("type") == "function" for t in wire_tools):
        return None
    if isinstance(tool_choice, ToolFunction):
        return {"allowed_tools": {"mode": "any", "tools": [tool_choice.name]}}
    if tool_choice in ("any", "none"):
        return tool_choice
    if any(t.get("type") in _VALIDATED_COMBO_TOOL_TYPES for t in wire_tools):
        return "validated"
    return "auto"


# ---------------------------------------------------------------------------
# GenerateConfig, ResponseFormat & SafetySetting Conversion
# ---------------------------------------------------------------------------


def _resolve_thinking_level(
    effort: str,
    model_info: InteractionsModelInfo,
) -> Literal["minimal", "low", "medium", "high", "xhigh"] | None:
    """Resolve Interactions `thinking_level` via shared `_google_reasoning` helpers."""
    if effort == "none":
        if model_info.is_gemini_thinking_only():
            warn_once(
                logger,
                f"Thinking cannot be disabled for model {model_info.service_model_name()}.",
            )
        else:
            warn_once(
                logger,
                f"Interactions API does not support disabling thinking "
                f"(reasoning_effort='none') for model {model_info.service_model_name()}; "
                "omitting thinking_level.",
            )
        return None
    if effort in ("xhigh", "max"):
        if model_info.supports_xhigh_thinking():
            return "xhigh"
        warn_once(
            logger,
            "Inspect maps xhigh and max to high for model "
            f"{model_info.service_model_name()}.",
        )
        return "high"
    if effort == "minimal":
        if model_info.supports_minimal_thinking() or (
            gemini_supports_minimal_thinking_interactions(model_info.model_family())
        ):
            return "minimal"
        warn_once(
            logger,
            f"Model {model_info.service_model_name()} does not support minimal "
            "thinking; using low instead.",
        )
        return "low"
    return gemini_thinking_level(effort, model_info.model_family())


def _build_image_response_format(config: GenerateConfig) -> dict[str, Any] | None:
    if not config.modalities:
        return None
    if not has_image_output(config.modalities):
        from inspect_ai._util.error import PrerequisiteError

        raise PrerequisiteError(
            f"Unsupported modalities for Google: {config.modalities}"
        )
    img_format: dict[str, Any] = {"type": "image"}
    img_cfg = image_output_config(config.modalities)
    if img_cfg is not None and isinstance(img_cfg.options, Mapping):
        raw_opts = cast(Mapping[str, Any], img_cfg.options)
        google_opts = raw_opts.get("google")
        src: Mapping[str, Any] = (
            google_opts if isinstance(google_opts, Mapping) else raw_opts
        )
        for raw_key, wire_key in _IMAGE_FORMAT_OPTION_KEYS.items():
            val = src.get(raw_key)
            if isinstance(val, str) and val:
                img_format[wire_key] = val
    return img_format


def interactions_generation_config(
    config: GenerateConfig,
    tools: list[ToolInfo],
    tool_choice: ToolChoice,
    model_info: InteractionsModelInfo,
    *,
    wire_tools: Sequence[dict[str, Any]] | None = None,
) -> InteractionsConfigParams:
    """Convert Inspect `GenerateConfig` to `(generation_config, response_format)`."""
    generation_config: dict[str, Any] = {}
    supports_thinking = model_info.is_gemini() and model_info.is_gemini_thinking()

    if config.reasoning_tokens is not None:
        warn_once(
            logger,
            "Interactions API does not support reasoning_tokens / thinking_budget; "
            "omitting reasoning_tokens. Use reasoning_effort instead.",
        )

    if config.reasoning_effort is not None:
        if supports_thinking:
            level = _resolve_thinking_level(config.reasoning_effort, model_info)
            if level is not None:
                generation_config["thinking_level"] = level
        else:
            warn_once(
                logger,
                f"Model {model_info.service_model_name()} does not support "
                "thinking_level; omitting reasoning_effort.",
            )

    if supports_thinking:
        if config.reasoning_summary == "none" or (
            config.reasoning_summary is None
            and config.reasoning_effort == "none"
            and not model_info.is_gemini_thinking_only()
        ):
            generation_config["thinking_summaries"] = "none"
        else:
            generation_config["thinking_summaries"] = "auto"
    elif config.reasoning_summary is not None:
        warn_once(
            logger,
            f"Model {model_info.service_model_name()} does not support "
            "thinking_summaries; omitting reasoning_summary.",
        )

    if config.max_tokens is not None:
        generation_config["max_output_tokens"] = config.max_tokens
    if config.stop_seqs:
        generation_config["stop_sequences"] = list(config.stop_seqs)
    if config.seed is not None:
        generation_config["seed"] = config.seed
    if config.temperature is not None:
        generation_config["temperature"] = config.temperature
    if config.top_p is not None:
        generation_config["top_p"] = config.top_p

    for param_name, is_set in (
        ("top_k", config.top_k is not None),
        ("frequency_penalty", config.frequency_penalty is not None),
        ("presence_penalty", config.presence_penalty is not None),
        ("logit_bias", config.logit_bias is not None),
        ("logprobs", config.logprobs is not None),
        ("top_logprobs", config.top_logprobs is not None),
        ("num_choices", config.num_choices is not None and config.num_choices > 1),
    ):
        if is_set:
            warn_once(
                logger,
                f"Interactions API does not support '{param_name}'; omitting '{param_name}'.",
            )

    effective_tools = (
        wire_tools
        if wire_tools is not None
        else interactions_tools(tools, model_info, config)
    )
    if effective_tools:
        tc = interactions_tool_choice(tool_choice, effective_tools)
        if tc is not None:
            generation_config["tool_choice"] = tc

    img_format = _build_image_response_format(config)
    text_schema_format: dict[str, Any] | None = None
    if config.response_schema is not None:
        text_schema_format = {
            "type": "text",
            "mime_type": "application/json",
            "schema": json_schema_dump(config.response_schema.json_schema),
        }

    response_format: dict[str, Any] | list[dict[str, Any]] | None
    if img_format is not None:
        text_entry = (
            text_schema_format if text_schema_format is not None else {"type": "text"}
        )
        response_format = [text_entry, img_format]
    elif text_schema_format is not None:
        response_format = text_schema_format
    else:
        response_format = None

    return InteractionsConfigParams(
        generation_config=generation_config,
        response_format=response_format,
    )


def normalize_interactions_safety_category(raw: HarmCategory | str) -> str | None:
    """Normalize a harm category string or enum to lowercase wire `type`."""
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower().removeprefix("harm_category_")
    return None if not norm or norm == "unspecified" else norm


def normalize_interactions_safety_threshold(
    raw: HarmBlockThreshold | str,
) -> str | None:
    """Normalize a harm threshold string or enum without backend rewriting."""
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower().removeprefix("harm_block_threshold_")
    if not norm or norm == "unspecified":
        return None
    return _THRESHOLD_SHORTHANDS.get(norm, norm)


def _normalize_harm_method(raw: Any) -> str | None:
    if raw is None or is_unset(raw):
        return None
    text = raw.value if isinstance(raw, Enum) else str(raw)
    norm = text.strip().lower().removeprefix("harm_block_method_")
    return None if not norm or norm == "unspecified" else norm


def _is_explicit_unspecified(
    raw: HarmCategory | HarmBlockThreshold | str, prefix: str
) -> bool:
    text = raw.value if isinstance(raw, Enum) else raw
    return text.strip().lower().removeprefix(prefix) == "unspecified"


def interactions_safety_settings(
    safety_settings: Sequence[SafetySettingDict | SafetySetting | Mapping[str, Any]]
    | Mapping[HarmCategory | str, HarmBlockThreshold | str]
    | None,
) -> list[dict[str, Any]]:
    """Convert safety settings to Interactions wire dicts identically on all backends."""
    if not safety_settings:
        return []

    by_type: dict[str, dict[str, Any]] = {}
    if isinstance(safety_settings, Mapping):
        for raw_cat, raw_thresh in safety_settings.items():
            if not isinstance(raw_cat, (HarmCategory, str)):
                raise ValueError(
                    "safety_settings category must be a string or HarmCategory, "
                    f"got {type(raw_cat).__name__}."
                )
            if not isinstance(raw_thresh, (HarmBlockThreshold, str)):
                raise ValueError(
                    "safety_settings threshold must be a string or HarmBlockThreshold, "
                    f"got {type(raw_thresh).__name__}."
                )
            cat = normalize_interactions_safety_category(raw_cat)
            if cat is None:
                if _is_explicit_unspecified(raw_cat, "harm_category_"):
                    continue
                raise ValueError("safety_settings category must be non-empty.")
            thresh = normalize_interactions_safety_threshold(raw_thresh)
            if thresh is None:
                if _is_explicit_unspecified(raw_thresh, "harm_block_threshold_"):
                    continue
                raise ValueError("safety_settings threshold must be non-empty.")
            by_type[cat] = {"type": cat, "threshold": thresh}
        return list(by_type.values())

    for entry in safety_settings:
        if isinstance(entry, SafetySetting):
            raw_cat_val: Any = entry.category
            raw_thresh_val: Any = entry.threshold
            raw_method_val: Any = entry.method
        elif isinstance(entry, Mapping):
            raw_cat_val = entry.get("category") or entry.get("type")
            raw_thresh_val = entry.get("threshold")
            raw_method_val = entry.get("method")
        else:
            serialized = serialize_interactions_obj(entry)
            if not isinstance(serialized, Mapping):
                raise ValueError(
                    f"safety_settings entries must be mappings or SafetySetting, got {type(entry).__name__}."
                )
            raw_cat_val = serialized.get("category") or serialized.get("type")
            raw_thresh_val = serialized.get("threshold")
            raw_method_val = serialized.get("method")
        if not isinstance(raw_cat_val, (HarmCategory, str)):
            raise ValueError(
                "safety_settings entry missing valid category/type "
                f"(got {type(raw_cat_val).__name__})."
            )
        if not isinstance(raw_thresh_val, (HarmBlockThreshold, str)):
            raise ValueError(
                "safety_settings entry missing valid threshold "
                f"(got {type(raw_thresh_val).__name__})."
            )
        cat = normalize_interactions_safety_category(raw_cat_val)
        if cat is None:
            if _is_explicit_unspecified(raw_cat_val, "harm_category_"):
                continue
            raise ValueError("safety_settings entry category/type must be non-empty.")
        thresh = normalize_interactions_safety_threshold(raw_thresh_val)
        if thresh is None:
            if _is_explicit_unspecified(raw_thresh_val, "harm_block_threshold_"):
                continue
            raise ValueError("safety_settings entry threshold must be non-empty.")
        wire: dict[str, Any] = {"type": cat, "threshold": thresh}
        method = _normalize_harm_method(raw_method_val)
        if method is not None:
            wire["method"] = method
        by_type[cat] = wire

    return list(by_type.values())
