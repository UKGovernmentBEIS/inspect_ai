"""Output, citation, usage, and stop-reason parsing for Google Interactions.

Public entry points normalize SDK models once at the boundary via
`serialize_interactions_obj()` (or skip normalization when `_normalized=True`).
All internal helpers operate directly on plain normalized dicts.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from logging import getLogger
from typing import Any, NamedTuple

from google.genai.types import FunctionCall
from pydantic import JsonValue
from shortuuid import uuid

from inspect_ai._util.citation import (
    Citation,
    ContentCitation,
    DocumentCitation,
    DocumentRange,
    UrlCitation,
)
from inspect_ai._util.constants import BASE_64_DATA_REMOVED
from inspect_ai._util.content import (
    Content,
    ContentAudio,
    ContentAudioFormat,
    ContentDocument,
    ContentImage,
    ContentReasoning,
    ContentText,
    ContentToolUse,
    ContentVideo,
    ContentVideoFormat,
)
from inspect_ai._util.images import as_data_uri
from inspect_ai.model._call_tools import parse_tool_call
from inspect_ai.model._chat_message import ChatMessage, ChatMessageAssistant
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    ModelOutput,
    ModelUsage,
    StopCategory,
    StopDetails,
    StopReason,
    collect_stop_details,
)
from inspect_ai.model._providers._google_citations import _char_offset
from inspect_ai.model._providers._google_computer_use import (
    tool_call_from_gemini_computer_action,
)
from inspect_ai.model._providers._google_computer_use_name import (
    GEMINI_COMPUTER_ACTIONS,
)
from inspect_ai.model._providers._google_reasoning import (
    GEMINI_COMPUTER_ACTION_KEY,
    GEMINI_COMPUTER_ARGS_KEY,
    GEMINI_FUNCTION_CALL_ID_KEY,
    GEMINI_FUNCTION_KEY,
)
from inspect_ai.tool import ToolCall, ToolInfo

from ._google_interactions_chain import stamp_stored_interaction_message
from ._google_interactions_common import (
    INTERACTIONS_RESPONSE_ID_KEY,
    INTERACTIONS_SAFETY_DECISION_KEY,
    INTERACTIONS_STEPS_KEY,
    INTERACTIONS_THOUGHT_KEY,
    MEDIA_TYPES,
    RAW_TOOL_ARGUMENTS_KEY,
    SERVER_TOOL_CALL_SPECS,
    SERVER_TOOL_RESULT_SPECS,
    ErrorCodeMessage,
    ServerToolSpec,
    as_str,
    extract_error_code_and_message,
    int_or_zero,
    is_int,
    is_interactions_blocked_error,
    is_interactions_context_overflow,
    is_interactions_max_tokens_error,
    is_unset,
    optional_int,
    serialize_interactions_obj,
)

logger = getLogger(__name__)

_USAGE_TOKEN_FIELDS: tuple[str, ...] = (
    "total_input_tokens",
    "total_cached_tokens",
    "total_tool_use_tokens",
    "total_output_tokens",
    "total_thought_tokens",
    "total_tokens",
)

_BASIC_USAGE_KEYS: frozenset[str] = frozenset(
    {
        "total_input_tokens",
        "total_cached_tokens",
        "total_output_tokens",
        "total_thought_tokens",
        "total_tokens",
    }
)


class _FormattedToolResult(NamedTuple):
    result: str
    error: str | None


def _normalize_dict(obj: Any, *, normalized: bool = False) -> dict[str, Any]:
    if obj is None or is_unset(obj):
        return {}
    data = (
        obj if normalized and isinstance(obj, dict) else serialize_interactions_obj(obj)
    )
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# UTF-8 Byte Offsets & Citations
# ---------------------------------------------------------------------------


def _clamped_char_offset(text_bytes: bytes, text_len: int, byte_offset: int) -> int:
    if byte_offset <= 0 or text_len == 0:
        return 0
    if byte_offset >= len(text_bytes):
        return text_len
    return _char_offset(text_bytes, byte_offset)


def utf8_byte_offset_to_char_offset(text: str, byte_offset: int) -> int:
    """Convert a UTF-8 byte offset in `text` to a Python `str` character index."""
    if byte_offset <= 0 or not text:
        return 0
    return _clamped_char_offset(text.encode("utf-8"), len(text), byte_offset)


def _shift_citation(citation: Citation, char_offset: int) -> Citation:
    if char_offset <= 0:
        return citation
    cited = getattr(citation, "cited_text", None)
    if isinstance(cited, tuple) and len(cited) == 2:
        return citation.model_copy(
            update={"cited_text": (cited[0] + char_offset, cited[1] + char_offset)}
        )
    return citation


def _citations_from_dicts(
    text: str, annotations: Sequence[Any] | None
) -> list[Citation] | None:
    if not annotations:
        return None
    text_bytes = text.encode("utf-8")
    text_len = len(text)
    citations: list[Citation] = []
    for ann in annotations:
        if not isinstance(ann, Mapping):
            continue
        ann_type = as_str(ann.get("type"))
        if not ann_type:
            continue

        raw_start = ann.get("start_index")
        raw_end = ann.get("end_index")
        cited_text: tuple[int, int] | None = None
        if is_int(raw_end):
            start_byte: int | None = (
                0
                if raw_start is None
                else (int(raw_start) if is_int(raw_start) else None)
            )
            if start_byte is not None:
                char_start = _clamped_char_offset(text_bytes, text_len, start_byte)
                char_end = _clamped_char_offset(text_bytes, text_len, int(raw_end))
                cited_text = (char_start, max(char_end, char_start))

        if ann_type == "url_citation":
            url = as_str(ann.get("url"))
            title = as_str(ann.get("title"))
            if url:
                citations.append(
                    UrlCitation(url=url, title=title, cited_text=cited_text)
                )
            elif title or cited_text is not None:
                citations.append(ContentCitation(title=title, cited_text=cited_text))
        elif ann_type == "place_citation":
            url = as_str(ann.get("url"))
            name = as_str(ann.get("name"))
            place_id = as_str(ann.get("place_id"))
            snippets = ann.get("review_snippets")
            internal: dict[str, JsonValue] = {}
            if place_id:
                internal["place_id"] = place_id
            if name:
                internal["name"] = name
            if snippets:
                internal["review_snippets"] = snippets
            if url:
                citations.append(
                    UrlCitation(
                        url=url,
                        title=name,
                        cited_text=cited_text,
                        internal=internal or None,
                    )
                )
            else:
                citations.append(
                    ContentCitation(
                        title=name,
                        cited_text=cited_text,
                        internal=internal or None,
                    )
                )
        elif ann_type == "file_citation":
            document_uri = as_str(ann.get("document_uri"))
            file_name = as_str(ann.get("file_name"))
            source = as_str(ann.get("source"))
            media_id = as_str(ann.get("media_id"))
            page_number = ann.get("page_number")
            custom_metadata = ann.get("custom_metadata")

            doc_range: DocumentRange | None = None
            if is_int(page_number):
                zero_based = max(int(page_number) - 1, 0)
                doc_range = DocumentRange(
                    type="page", start_index=zero_based, end_index=zero_based
                )

            internal = {}
            if document_uri:
                internal["document_uri"] = document_uri
            if file_name:
                internal["file_name"] = file_name
            if source:
                internal["source"] = source
            if media_id:
                internal["media_id"] = media_id
            if is_int(page_number):
                internal["page_number"] = int(page_number)
            if custom_metadata is not None:
                internal["custom_metadata"] = custom_metadata

            citations.append(
                DocumentCitation(
                    title=file_name or source or document_uri,
                    cited_text=cited_text,
                    range=doc_range,
                    internal=internal or None,
                )
            )
    return citations or None


def interactions_citations_from_annotations(
    text: str,
    annotations: Sequence[Any] | None,
) -> list[Citation] | None:
    """Convert Interactions `TextContent.annotations` to Inspect `Citation` objects."""
    if not annotations:
        return None
    normalized = serialize_interactions_obj(list(annotations))
    return _citations_from_dicts(
        text, normalized if isinstance(normalized, list) else None
    )


# ---------------------------------------------------------------------------
# Usage, StopReason & StopDetails
# ---------------------------------------------------------------------------


def _usage_input_context_tokens_dict(
    usage: Mapping[str, Any] | None, *, require_initial: bool = False
) -> int | None:
    if not usage:
        return None
    init_in = optional_int(usage, "initial_input_tokens")
    tot_in = optional_int(usage, "total_input_tokens")
    if require_initial:
        if init_in is None:
            return None
        return max(init_in, 0)
    tool_in = optional_int(usage, "total_tool_use_tokens")
    base_in = init_in if init_in is not None else tot_in
    if base_in is None and tool_in is None:
        return None
    return max(base_in or 0, 0) + max(tool_in or 0, 0)


def interactions_usage_input_context_tokens(
    usage: Any, *, require_initial: bool = False
) -> int | None:
    """Return prompt context tokens (`initial_or_total_input + total_tool_use`)."""
    data = _normalize_dict(usage)
    return _usage_input_context_tokens_dict(data, require_initial=require_initial)


def _usage_dict_to_model_usage(usage: Mapping[str, Any] | None) -> ModelUsage | None:
    if not usage or all(optional_int(usage, f) is None for f in _USAGE_TOKEN_FIELDS):
        return None
    total_input = int_or_zero(usage, "total_input_tokens")
    total_cached = int_or_zero(usage, "total_cached_tokens")
    total_tool_use = int_or_zero(usage, "total_tool_use_tokens")
    total_output = int_or_zero(usage, "total_output_tokens")
    total_thought = int_or_zero(usage, "total_thought_tokens")

    input_tokens = max(total_input - total_cached, 0) + total_tool_use
    output_tokens = total_output + total_thought
    explicit_total = optional_int(usage, "total_tokens")
    total_tokens = (
        max(explicit_total, 0)
        if explicit_total is not None
        else input_tokens + total_cached + output_tokens
    )
    return ModelUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        input_tokens_cache_read=total_cached or None,
        reasoning_tokens=total_thought,
    )


def interactions_usage_to_model_usage(usage: Any) -> ModelUsage | None:
    """Convert Interactions `Usage` to Inspect `ModelUsage` (matching `google.py`)."""
    return _usage_dict_to_model_usage(_normalize_dict(usage))


def _collect_error_entries(interaction: Mapping[str, Any]) -> list[ErrorCodeMessage]:
    entries: list[ErrorCodeMessage] = []
    raw_errors = interaction.get("errors")
    if isinstance(raw_errors, list):
        for err in raw_errors:
            parsed = extract_error_code_and_message(err)
            if parsed.code is not None or parsed.message is not None:
                entries.append(parsed)

    steps = interaction.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, Mapping) and step.get("type") == "model_output":
                step_err = step.get("error")
                if isinstance(step_err, Mapping):
                    parsed = extract_error_code_and_message(step_err)
                    if parsed.code is not None or parsed.message is not None:
                        entries.append(parsed)
    return entries


def interactions_status_to_stop_reason(
    status: str | None,
    *,
    has_tool_calls: bool = False,
    errors: Sequence[Any] | None = None,
    has_safety_error: bool = False,
    has_context_length_error: bool = False,
    has_max_tokens_error: bool = False,
) -> StopReason:
    """Map Interactions `status`, tool calls, and error codes to Inspect `StopReason`."""
    safety_err = has_safety_error
    context_err = has_context_length_error
    max_tok_err = has_max_tokens_error

    if errors:
        norm_errors = serialize_interactions_obj(list(errors))
        if isinstance(norm_errors, list):
            for err in norm_errors:
                parsed = extract_error_code_and_message(err)
                if is_interactions_blocked_error(parsed.code, parsed.message):
                    safety_err = True
                elif is_interactions_context_overflow(parsed.code, parsed.message):
                    context_err = True
                elif is_interactions_max_tokens_error(parsed.code):
                    max_tok_err = True

    if safety_err:
        return "content_filter"
    if context_err:
        return "model_length"
    if max_tok_err:
        return "max_tokens"

    norm_status = as_str(status)
    if norm_status is not None:
        norm_status = norm_status.strip().lower()
    if norm_status == "completed":
        return "tool_calls" if has_tool_calls else "stop"
    if norm_status == "requires_action":
        return "tool_calls"
    if norm_status in ("incomplete", "budget_exceeded", "requires_continuation"):
        return "max_tokens"
    if norm_status in ("failed", "cancelled", "in_progress", "queued", "idle"):
        return "unknown"
    return "tool_calls" if has_tool_calls else "unknown"


def _stop_details_from_dict(interaction: Mapping[str, Any]) -> StopDetails | None:
    def _extract() -> StopDetails | None:
        status = as_str(interaction.get("status"))
        norm_status = status.strip().lower() if status else None
        entries = _collect_error_entries(interaction)
        if entries:
            categories: list[StopCategory] = []
            messages: list[str] = []
            primary_type: str | None = None
            for code, msg in entries:
                if primary_type is None and code is not None:
                    primary_type = code
                if msg:
                    messages.append(msg)
                if is_interactions_blocked_error(code, msg):
                    categories.append(StopCategory(category=code or "safety"))
            explanation = (
                "; ".join(messages)
                if messages
                else (
                    f"Interaction error ({primary_type})"
                    if primary_type is not None
                    else None
                )
            )
            return StopDetails(
                type=primary_type or norm_status,
                explanation=explanation,
                categories=categories,
            )
        if norm_status in (
            "incomplete",
            "budget_exceeded",
            "failed",
            "cancelled",
            "requires_continuation",
            "in_progress",
            "queued",
            "idle",
        ):
            return StopDetails(
                type=norm_status,
                explanation=f"Interaction ended with status '{norm_status}'.",
            )
        return None

    return collect_stop_details("google_interactions", logger, _extract)


def interactions_stop_details(interaction: Any) -> StopDetails | None:
    """Extract normalized `StopDetails` from `interaction.errors` or step errors."""
    return _stop_details_from_dict(_normalize_dict(interaction))


# ---------------------------------------------------------------------------
# Output Media, Server Tools, Choices & ModelOutput
# ---------------------------------------------------------------------------


def _output_media_to_content(item: Mapping[str, Any]) -> Content | None:
    item_type = as_str(item.get("type"))
    data = as_str(item.get("data"))
    uri = as_str(item.get("uri"))
    mime_type = as_str(item.get("mime_type"))

    if item_type == "image":
        src = as_data_uri(mime_type or "image/png", data) if data else uri
        return ContentImage(image=src) if src else None
    if item_type == "audio":
        src = as_data_uri(mime_type or "audio/wav", data) if data else uri
        if not src:
            return None
        hint = (mime_type or uri or "").lower()
        audio_fmt: ContentAudioFormat = (
            "mp3" if ("mp3" in hint or "mpeg" in hint) else "wav"
        )
        return ContentAudio(audio=src, format=audio_fmt)
    if item_type == "video":
        src = as_data_uri(mime_type or "video/mp4", data) if data else uri
        if not src:
            return None
        hint = (mime_type or uri or "").lower()
        video_fmt: ContentVideoFormat = (
            "mov"
            if ("mov" in hint or "quicktime" in hint)
            else ("mpeg" if ("mpeg" in hint or "mpg" in hint) else "mp4")
        )
        return ContentVideo(video=src, format=video_fmt)
    if item_type == "document":
        src = as_data_uri(mime_type or "application/pdf", data) if data else uri
        if not src:
            return None
        return ContentDocument(document=src, mime_type=mime_type or "application/pdf")
    return None


def _summarize_wire_for_display(value: Any) -> Any:
    if isinstance(value, dict):
        if (
            value.get("type") in MEDIA_TYPES
            and isinstance(value.get("data"), str)
            and value["data"]
        ):
            return {
                k: (BASE_64_DATA_REMOVED if k == "data" else v)
                for k, v in value.items()
            }
        return {k: _summarize_wire_for_display(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_summarize_wire_for_display(item) for item in value]
    return value


def _stringify_wire_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(_summarize_wire_for_display(value), ensure_ascii=False)


def _format_server_tool_result(
    result_steps: Sequence[dict[str, Any]],
) -> _FormattedToolResult:
    if not result_steps:
        return _FormattedToolResult("", None)
    result_parts: list[str] = []
    error_parts: list[str] = []
    for rstep in result_steps:
        is_error = rstep.get("is_error") is True
        result_str = _stringify_wire_value(rstep.get("result"))
        if not result_str:
            rest = {
                k: v
                for k, v in rstep.items()
                if k not in ("type", "call_id", "is_error", "signature")
            }
            if rest:
                result_str = json.dumps(
                    _summarize_wire_for_display(rest), ensure_ascii=False
                )
        if is_error:
            error_parts.append(result_str or "Server tool error")
        elif result_str:
            result_parts.append(result_str)
    return _FormattedToolResult(
        "\n".join(result_parts),
        "\n".join(error_parts) if error_parts else None,
    )


def _server_tool_use_from_steps(
    call_step: dict[str, Any],
    result_steps: Sequence[dict[str, Any]],
    spec: ServerToolSpec,
) -> ContentToolUse:
    formatted = _format_server_tool_result(result_steps)
    raw_steps: list[JsonValue] = [call_step, *result_steps]
    return ContentToolUse(
        tool_type=spec.tool_type,
        id=as_str(call_step.get("id")) or "",
        name=as_str(call_step.get("name")) or spec.default_name,
        context=as_str(call_step.get("server_name")),
        arguments=_stringify_wire_value(call_step.get("arguments")),
        result=formatted.result,
        error=formatted.error,
        internal={INTERACTIONS_STEPS_KEY: raw_steps},
    )


def _orphan_server_tool_use(
    result_step: dict[str, Any], spec: ServerToolSpec
) -> ContentToolUse:
    formatted = _format_server_tool_result([result_step])
    return ContentToolUse(
        tool_type=spec.tool_type,
        id=as_str(result_step.get("call_id")) or "",
        name=as_str(result_step.get("name")) or spec.default_name,
        context=as_str(result_step.get("server_name")),
        arguments="",
        result=formatted.result,
        error=formatted.error,
        internal={INTERACTIONS_STEPS_KEY: [result_step]},
    )


def _is_continued_dict(interaction: Mapping[str, Any]) -> bool:
    cont_ids = interaction.get("continuation_ids")
    return isinstance(cont_ids, list) and len(cont_ids) > 1


def _append_text_block(
    content_blocks: list[Content],
    text: str,
    citations: list[Citation] | None,
    *,
    merge_adjacent: bool,
) -> None:
    if (
        merge_adjacent
        and content_blocks
        and isinstance(content_blocks[-1], ContentText)
    ):
        prev = content_blocks[-1]
        offset = len(prev.text)
        merged_citations: list[Citation] | None = (
            list(prev.citations) if prev.citations else None
        )
        if citations:
            shifted = [_shift_citation(c, offset) for c in citations]
            merged_citations = (
                [*merged_citations, *shifted] if merged_citations else shifted
            )
        content_blocks[-1] = ContentText(
            text=prev.text + text, citations=merged_citations
        )
        return
    content_blocks.append(ContentText(text=text, citations=citations))


def _chat_choices_from_dict(
    interaction: Mapping[str, Any],
    model_name: str,
    *,
    computer_use: bool = False,
    tools: list[ToolInfo] | None = None,
    is_stored: bool = False,
    prior_messages: Sequence[ChatMessage] | None = None,
    chain_scope: str | None = None,
    merge_continued_text: bool = False,
) -> list[ChatCompletionChoice]:
    raw_steps = interaction.get("steps")
    steps: list[dict[str, Any]] = (
        [s for s in raw_steps if isinstance(s, dict)]
        if isinstance(raw_steps, list)
        else []
    )
    merge_text = merge_continued_text or _is_continued_dict(interaction)

    calls_by_key: dict[tuple[str, str], list[int]] = {}
    results_by_key: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
    for idx, step in enumerate(steps):
        step_type = as_str(step.get("type"))
        if step_type in SERVER_TOOL_CALL_SPECS:
            spec = SERVER_TOOL_CALL_SPECS[step_type]
            calls_by_key.setdefault(
                (spec.result_type, as_str(step.get("id")) or ""), []
            ).append(idx)
        elif step_type in SERVER_TOOL_RESULT_SPECS:
            results_by_key.setdefault(
                (step_type, as_str(step.get("call_id")) or ""), []
            ).append((idx, step))

    consumed_result_indices: set[int] = set()
    content_blocks: list[Content] = []
    tool_calls: list[ToolCall] = []
    pending_thought_sig: str | None = None

    for idx, step in enumerate(steps):
        if idx in consumed_result_indices:
            continue
        step_type = as_str(step.get("type"))
        if not step_type or step_type == "UNKNOWN":
            continue

        if step_type == "thought":
            signature = as_str(step.get("signature"))
            summary_items = step.get("summary")
            summary_chunks = [
                s_text
                for s_item in (summary_items if isinstance(summary_items, list) else [])
                if isinstance(s_item, Mapping)
                and s_item.get("type") == "text"
                and (s_text := as_str(s_item.get("text")))
            ]
            summary_text = "\n".join(summary_chunks) if summary_chunks else None
            if signature:
                pending_thought_sig = signature
                # Store thought signature once in `reasoning` (matching `google.py`).
                content_blocks.append(
                    ContentReasoning(
                        reasoning=signature,
                        summary=summary_text,
                        redacted=True,
                        internal={INTERACTIONS_THOUGHT_KEY: True},
                    )
                )
            elif summary_text:
                content_blocks.append(
                    ContentReasoning(
                        reasoning=summary_text,
                        redacted=False,
                        internal={INTERACTIONS_THOUGHT_KEY: True},
                    )
                )

        elif step_type == "model_output":
            items = step.get("content")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    item_type = as_str(item.get("type"))
                    if not item_type or item_type == "UNKNOWN":
                        continue
                    if item_type == "text":
                        text = as_str(item.get("text")) or ""
                        annotations = item.get("annotations")
                        citations = _citations_from_dicts(
                            text, annotations if isinstance(annotations, list) else None
                        )
                        if text or citations:
                            _append_text_block(
                                content_blocks,
                                text,
                                citations,
                                merge_adjacent=merge_text,
                            )
                    else:
                        media_content = _output_media_to_content(item)
                        if media_content is not None:
                            content_blocks.append(media_content)

        elif step_type == "function_call":
            fn_name = as_str(step.get("name")) or ""
            call_id = as_str(step.get("id")) or f"{fn_name or 'call'}_{uuid()}"
            raw_malformed = step.get(RAW_TOOL_ARGUMENTS_KEY)

            raw_args = step.get("arguments")
            str_args = (
                raw_malformed
                if isinstance(raw_malformed, str)
                else (raw_args if isinstance(raw_args, str) else None)
            )
            if str_args is not None:
                tc = parse_tool_call(call_id, fn_name, str_args, tools)
                has_safety_decision = "safety_decision" in tc.arguments
                cleaned_args: dict[str, Any] = {
                    k: v for k, v in tc.arguments.items() if k != "safety_decision"
                }
                if has_safety_decision:
                    tc = ToolCall(
                        id=tc.id,
                        function=tc.function,
                        arguments=cleaned_args,
                        type=tc.type,
                        parse_error=tc.parse_error,
                        view=tc.view,
                    )
            else:
                args = raw_args if isinstance(raw_args, dict) else {}
                has_safety_decision = "safety_decision" in args
                cleaned_args = {k: v for k, v in args.items() if k != "safety_decision"}
                tc = ToolCall(id=call_id, function=fn_name, arguments=cleaned_args)

            if (
                computer_use
                and fn_name in GEMINI_COMPUTER_ACTIONS
                and tc.parse_error is None
            ):
                tc = tool_call_from_gemini_computer_action(
                    FunctionCall(name=fn_name, args=cleaned_args),
                    call_id=call_id,
                )
                anchor_internal: dict[str, JsonValue] = {
                    GEMINI_FUNCTION_CALL_ID_KEY: tc.id,
                    GEMINI_FUNCTION_KEY: "computer",
                    GEMINI_COMPUTER_ACTION_KEY: fn_name,
                    GEMINI_COMPUTER_ARGS_KEY: cleaned_args,
                }
            else:
                anchor_internal = {
                    GEMINI_FUNCTION_CALL_ID_KEY: tc.id,
                    GEMINI_FUNCTION_KEY: fn_name,
                }

            # Keep preceding thought signature once in `reasoning` on the first call
            # anchor (matching `google.py`) so compaction retains it without duplication.
            anchor_reasoning = ""
            if pending_thought_sig:
                anchor_reasoning = pending_thought_sig
                pending_thought_sig = None
            if has_safety_decision:
                anchor_internal[INTERACTIONS_SAFETY_DECISION_KEY] = True

            tool_calls.append(tc)
            content_blocks.append(
                ContentReasoning(
                    reasoning=anchor_reasoning,
                    redacted=True,
                    internal=anchor_internal,
                )
            )

        elif step_type in SERVER_TOOL_CALL_SPECS:
            pending_thought_sig = None
            spec = SERVER_TOOL_CALL_SPECS[step_type]
            call_id = as_str(step.get("id")) or ""
            key = (spec.result_type, call_id)
            matched_pairs = results_by_key.get(key, [])
            call_indices = calls_by_key.get(key, [])
            matched_results: list[dict[str, Any]] = []
            if call_id and len(call_indices) <= 1:
                for r_idx, r_step in matched_pairs:
                    if r_idx not in consumed_result_indices:
                        consumed_result_indices.add(r_idx)
                        matched_results.append(r_step)
            else:
                call_pos = call_indices.index(idx)
                next_call_idx = (
                    call_indices[call_pos + 1]
                    if call_pos + 1 < len(call_indices)
                    else len(steps)
                )
                for r_idx, r_step in matched_pairs:
                    if (
                        r_idx not in consumed_result_indices
                        and idx < r_idx < next_call_idx
                    ):
                        consumed_result_indices.add(r_idx)
                        matched_results.append(r_step)
                if not matched_results:
                    for r_idx, r_step in matched_pairs:
                        if r_idx not in consumed_result_indices and r_idx > idx:
                            consumed_result_indices.add(r_idx)
                            matched_results.append(r_step)
                            break
            content_blocks.append(
                _server_tool_use_from_steps(step, matched_results, spec)
            )

        elif step_type in SERVER_TOOL_RESULT_SPECS:
            pending_thought_sig = None
            consumed_result_indices.add(idx)
            content_blocks.append(
                _orphan_server_tool_use(step, SERVER_TOOL_RESULT_SPECS[step_type])
            )

    resolved_model = as_str(interaction.get("model")) or model_name
    interaction_id = as_str(interaction.get("id")) or None
    message = ChatMessageAssistant(
        content=content_blocks if content_blocks else "",
        tool_calls=tool_calls or None,
        model=resolved_model,
        source="generate",
    )
    status = as_str(interaction.get("status"))
    norm_status = (status or "").strip().lower()
    if is_stored and norm_status in ("completed", "requires_action") and interaction_id:
        if prior_messages is not None:
            stamp_stored_interaction_message(
                message,
                interaction_id=interaction_id,
                prior_messages=prior_messages,
                chain_scope=chain_scope,
            )
        else:
            message.metadata = {INTERACTIONS_RESPONSE_ID_KEY: interaction_id}

    error_entries = _collect_error_entries(interaction)
    stop_reason = interactions_status_to_stop_reason(
        status,
        has_tool_calls=bool(tool_calls),
        has_safety_error=any(
            is_interactions_blocked_error(c, m) for c, m in error_entries
        ),
        has_context_length_error=any(
            is_interactions_context_overflow(c, m) for c, m in error_entries
        ),
        has_max_tokens_error=any(
            is_interactions_max_tokens_error(c) for c, _ in error_entries
        ),
    )
    return [
        ChatCompletionChoice(
            message=message,
            stop_reason=stop_reason,
            stop_details=_stop_details_from_dict(interaction),
        )
    ]


def interactions_chat_choices(
    interaction: Any,
    model_name: str,
    *,
    computer_use: bool = False,
    tools: list[ToolInfo] | None = None,
    is_stored: bool = False,
    prior_messages: Sequence[ChatMessage] | None = None,
    chain_scope: str | None = None,
    merge_continued_text: bool = False,
) -> list[ChatCompletionChoice]:
    """Parse `interaction.steps` into Inspect `[ChatCompletionChoice]`."""
    return _chat_choices_from_dict(
        _normalize_dict(interaction),
        model_name,
        computer_use=computer_use,
        tools=tools,
        is_stored=is_stored,
        prior_messages=prior_messages,
        chain_scope=chain_scope,
        merge_continued_text=merge_continued_text,
    )


def _build_interaction_metadata(
    interaction: Mapping[str, Any], *, response_id: str | None
) -> dict[str, Any] | None:
    meta: dict[str, Any] = {}
    if response_id is not None:
        meta["interaction_id"] = response_id
    for str_field in (
        "status",
        "previous_interaction_id",
        "service_tier",
        "created",
        "updated",
    ):
        val = as_str(interaction.get(str_field))
        if val:
            meta[str_field] = val
    continuation_ids = interaction.get("continuation_ids")
    if isinstance(continuation_ids, list) and continuation_ids:
        meta["continuation_ids"] = list(continuation_ids)
    raw_usage = interaction.get("usage")
    if isinstance(raw_usage, Mapping):
        details = {
            k: v
            for k, v in raw_usage.items()
            if k not in _BASIC_USAGE_KEYS and v is not None
        }
        if details:
            meta["usage_details"] = details
    errors = interaction.get("errors")
    if isinstance(errors, list) and errors:
        meta["errors"] = list(errors)
    return meta or None


def interactions_model_output(
    interaction: Any,
    model_name: str,
    *,
    first_hop_input_tokens: int | None = None,
    computer_use: bool = False,
    tools: list[ToolInfo] | None = None,
    is_stored: bool = False,
    prior_messages: Sequence[ChatMessage] | None = None,
    chain_scope: str | None = None,
    is_continued: bool = False,
    _normalized: bool = False,
) -> ModelOutput:
    """Build a complete Inspect `ModelOutput` from an Interactions API response."""
    data = _normalize_dict(interaction, normalized=_normalized)
    continued = is_continued or _is_continued_dict(data)
    choices = _chat_choices_from_dict(
        data,
        model_name,
        computer_use=computer_use,
        tools=tools,
        is_stored=is_stored,
        prior_messages=prior_messages,
        chain_scope=chain_scope,
        merge_continued_text=continued,
    )
    raw_usage = data.get("usage")
    usage_map = raw_usage if isinstance(raw_usage, Mapping) else None
    usage = _usage_dict_to_model_usage(usage_map)
    response_id = as_str(data.get("id")) or None

    if first_hop_input_tokens is not None:
        input_context_tokens: int | None = first_hop_input_tokens
    elif continued:
        # Leave None when hop 1 was unmeasured; never fall back to re-prefilled hop-2 totals.
        input_context_tokens = _usage_input_context_tokens_dict(
            usage_map, require_initial=True
        )
    else:
        input_context_tokens = _usage_input_context_tokens_dict(usage_map)

    output = ModelOutput(
        model=as_str(data.get("model")) or model_name,
        choices=choices,
        usage=usage,
        input_context_tokens=input_context_tokens,
        metadata=_build_interaction_metadata(data, response_id=response_id),
        response_id=response_id,
    )
    if continued and choices and isinstance(choices[0].message.content, list):
        joined = "".join(
            c.text for c in choices[0].message.content if isinstance(c, ContentText)
        )
        if joined:
            output.completion = joined
    return output
