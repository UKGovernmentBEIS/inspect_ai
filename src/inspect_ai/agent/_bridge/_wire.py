"""Per-API error bodies and server-sent events for the agent bridge.

Shared by inspect_ai and the sandbox model proxy. The proxy ships in the
sandbox-tools binary, which cannot import inspect_ai, so the binary's build
copies this file into its package as `inspect_sandbox_tools._agent_bridge.wire`.
Keep it valid there: standard library imports only, Python 3.10. It is a
sandbox-tools build input, so a change here needs a sandbox-tools version bump.

The event functions take a complete response and yield the events of a stream
that delivers it.
"""

from __future__ import annotations

import json
import os
from typing import Any, Iterator, Optional


def openai_error_body(
    status: int, message: str, provider_body: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    """OpenAI-dialect error body (Chat Completions and Responses).

    ``provider_body`` is the provider's own error object when the host recovered
    one (an exhausted retry of an OpenAI-compatible endpoint, say). Its keys are
    forwarded verbatim over the dialect's own -- clients read ``code`` values such
    as ``insufficient_quota`` from it -- but the dialect's guaranteed keys stay
    present: a body that lacks ``message`` (a FastAPI ``{"detail": ...}``, an empty
    object) still yields the host's recovered message and a ``type``.
    """
    error: dict[str, Any] = {
        "message": message,
        "type": "invalid_request_error" if 400 <= status < 500 else "api_error",
        "param": None,
        "code": None,
    }
    if provider_body is not None:
        error.update(provider_body)
    return {"error": error}


# The inverse of `status_code_of`: every status that helper can derive from a
# provider error body must map back to its Anthropic error type here. A status
# missing from this table degrades to `api_error`, and on the STREAMING route
# that error type is the only machine-readable signal the client gets -- the
# HTTP status is already 200 by the time the error is known -- so a missing
# entry silently reclassifies a client error as a server error.
_ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    413: "request_too_large",
    429: "rate_limit_error",
    500: "api_error",
    504: "timeout_error",
    529: "overloaded_error",
}


def anthropic_error_body(status: int, message: str) -> dict[str, Any]:
    """Anthropic-dialect error body.

    An unlisted 4xx keeps a CLIENT classification rather than degrading to
    `api_error`: the SDK recognizes statuses the table does not name (422 ->
    `UnprocessableEntityError`), and Anthropic's error documentation permits
    `invalid_request_error` for other 4xx responses. Calling a client error a
    server error is the same defect the table above exists to prevent, one
    status further out.
    """
    kind = _ANTHROPIC_ERROR_TYPES.get(status)
    if kind is None:
        kind = "invalid_request_error" if 400 <= status < 500 else "api_error"
    return {
        "type": "error",
        "error": {
            "type": kind,
            "message": message,
        },
    }


_GOOGLE_ERROR_STATUS = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL",
    503: "UNAVAILABLE",
    504: "DEADLINE_EXCEEDED",
}


def google_error_body(status: int, message: str) -> dict[str, Any]:
    """Google-dialect error body."""
    return {
        "error": {
            "code": status,
            "message": message,
            "status": _GOOGLE_ERROR_STATUS.get(status, "UNKNOWN"),
        }
    }


def _sse_data(payload: dict[str, Any]) -> bytes:
    # data-only SSE, as used by OpenAI's Chat Completions stream
    # https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _sse_event(event_type: str, data: dict[str, Any]) -> bytes:
    return (
        f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode(
            "utf-8"
        )
    )


def _iter_chunks(text: str, max_len: int = 48) -> Iterator[str]:
    # Simple fixed-width chunking; adjust max_len to change granularity
    for i in range(0, len(text), max_len):
        yield text[i : i + max_len]


def responses_events(resp: dict[str, Any]) -> Iterator[bytes]:
    """OpenAI Responses events for a complete response."""
    seq_num = 0

    # Like the real API, created/in_progress carry no results yet:
    # items arrive via output_item.added (openai >= 3.31 rejects
    # an added index that the snapshot already holds).
    in_progress_resp = {
        **resp,
        "status": "in_progress",
        "output": [],
        "usage": None,
        "incomplete_details": None,
    }

    # 1. response.created event
    seq_num += 1
    yield _sse_event(
        "response.created",
        {
            "response": in_progress_resp,
            "sequence_number": seq_num,
            "type": "response.created",
        },
    )

    # 2. response.in_progress event
    seq_num += 1
    yield _sse_event(
        "response.in_progress",
        {
            "response": in_progress_resp,
            "sequence_number": seq_num,
            "type": "response.in_progress",
        },
    )

    # 3. Process each output item
    for output_index, output_item in enumerate(resp.get("output", [])):
        # Use dict directly - output_item is a dict
        item_id = output_item.get("id", f"item_{output_index}")
        item_type = output_item.get("type")

        # 3a. response.output_item.added
        seq_num += 1
        # Set initial status to in_progress for streaming
        item_dict = dict(output_item)
        if "status" in item_dict:
            item_dict["status"] = "in_progress"

        yield _sse_event(
            "response.output_item.added",
            {
                "item": item_dict,
                "output_index": output_index,
                "sequence_number": seq_num,
                "type": "response.output_item.added",
            },
        )

        # Process based on item type
        if item_type == "message":
            # Process message content - content is a list of dicts
            for content_index, content in enumerate(output_item.get("content", [])):
                content_type = content.get("type")

                # 3b. response.content_part.added
                seq_num += 1
                content_dict = dict(content)
                if content_type == "output_text":
                    # Clear text for streaming
                    content_dict["text"] = ""
                elif content_type == "refusal":
                    content_dict["refusal"] = ""

                yield _sse_event(
                    "response.content_part.added",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": content_index,
                        "part": content_dict,
                        "sequence_number": seq_num,
                        "type": "response.content_part.added",
                    },
                )

                # Stream content
                if content_type == "output_text":
                    text = content.get("text", "")
                    # Stream text in chunks
                    for chunk in _iter_chunks(text):
                        seq_num += 1
                        yield _sse_event(
                            "response.output_text.delta",
                            {
                                "item_id": item_id,
                                "output_index": output_index,
                                "content_index": content_index,
                                "delta": chunk,
                                "logprobs": [],  # Empty for simulated streaming
                                "sequence_number": seq_num,
                                "type": "response.output_text.delta",
                            },
                        )

                    # Text done event
                    seq_num += 1
                    yield _sse_event(
                        "response.output_text.done",
                        {
                            "item_id": item_id,
                            "output_index": output_index,
                            "content_index": content_index,
                            "text": text,
                            "logprobs": [],
                            "sequence_number": seq_num,
                            "type": "response.output_text.done",
                        },
                    )

                elif content_type == "refusal":
                    refusal_text = content.get("refusal", "")
                    # Stream refusal in chunks
                    for chunk in _iter_chunks(refusal_text):
                        seq_num += 1
                        yield _sse_event(
                            "response.refusal.delta",
                            {
                                "item_id": item_id,
                                "output_index": output_index,
                                "content_index": content_index,
                                "delta": chunk,
                                "sequence_number": seq_num,
                                "type": "response.refusal.delta",
                            },
                        )

                    # Refusal done event
                    seq_num += 1
                    yield _sse_event(
                        "response.refusal.done",
                        {
                            "item_id": item_id,
                            "output_index": output_index,
                            "content_index": content_index,
                            "refusal": refusal_text,
                            "sequence_number": seq_num,
                            "type": "response.refusal.done",
                        },
                    )

                # 3c. response.content_part.done
                seq_num += 1
                yield _sse_event(
                    "response.content_part.done",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "content_index": content_index,
                        "part": content,
                        "sequence_number": seq_num,
                        "type": "response.content_part.done",
                    },
                )

        elif item_type == "function_call":
            # Handle function call streaming
            arguments = output_item.get("arguments", "")

            # Stream function arguments
            for chunk in _iter_chunks(arguments, max_len=32):
                seq_num += 1
                yield _sse_event(
                    "response.function_call_arguments.delta",
                    {
                        "item_id": item_id,
                        "output_index": output_index,
                        "delta": chunk,
                        "sequence_number": seq_num,
                        "type": "response.function_call_arguments.delta",
                    },
                )

            # Function arguments done
            seq_num += 1
            yield _sse_event(
                "response.function_call_arguments.done",
                {
                    "item_id": item_id,
                    "output_index": output_index,
                    "arguments": arguments,
                    "sequence_number": seq_num,
                    "type": "response.function_call_arguments.done",
                },
            )

        elif item_type == "computer_call":
            # Computer calls complete immediately (no streaming)
            pass

        elif item_type == "reasoning":
            # Handle reasoning item streaming
            if output_item.get("content"):
                for reasoning_idx, reasoning_content in enumerate(
                    output_item.get("content", [])
                ):
                    if reasoning_content.get("type") == "reasoning_text":
                        text = reasoning_content.get("text", "")
                        # Stream reasoning text
                        for chunk in _iter_chunks(text):
                            seq_num += 1
                            yield _sse_event(
                                "response.reasoning_text.delta",
                                {
                                    "item_id": item_id,
                                    "output_index": output_index,
                                    "content_index": reasoning_idx,
                                    "delta": chunk,
                                    "sequence_number": seq_num,
                                    "type": "response.reasoning_text.delta",
                                },
                            )

                        # Reasoning text done
                        seq_num += 1
                        yield _sse_event(
                            "response.reasoning_text.done",
                            {
                                "item_id": item_id,
                                "output_index": output_index,
                                "content_index": reasoning_idx,
                                "text": text,
                                "sequence_number": seq_num,
                                "type": "response.reasoning_text.done",
                            },
                        )

            # Handle reasoning summary if present
            if output_item.get("summary"):
                for summary_index, summary_part in enumerate(
                    output_item.get("summary", [])
                ):
                    # Add summary part
                    seq_num += 1
                    yield _sse_event(
                        "response.reasoning_summary_part.added",
                        {
                            "item_id": item_id,
                            "output_index": output_index,
                            "summary_index": summary_index,
                            "part": summary_part,
                            "sequence_number": seq_num,
                            "type": "response.reasoning_summary_part.added",
                        },
                    )

                    if summary_part.get("type") == "summary_text":
                        text = summary_part.get("text", "")
                        # Stream summary text
                        for chunk in _iter_chunks(text):
                            seq_num += 1
                            yield _sse_event(
                                "response.reasoning_summary_text.delta",
                                {
                                    "item_id": item_id,
                                    "output_index": output_index,
                                    "summary_index": summary_index,
                                    "delta": chunk,
                                    "sequence_number": seq_num,
                                    "type": "response.reasoning_summary_text.delta",
                                },
                            )

                        # Summary text done
                        seq_num += 1
                        yield _sse_event(
                            "response.reasoning_summary_text.done",
                            {
                                "item_id": item_id,
                                "output_index": output_index,
                                "summary_index": summary_index,
                                "text": text,
                                "sequence_number": seq_num,
                                "type": "response.reasoning_summary_text.done",
                            },
                        )

                    # Summary part done
                    seq_num += 1
                    yield _sse_event(
                        "response.reasoning_summary_part.done",
                        {
                            "item_id": item_id,
                            "output_index": output_index,
                            "summary_index": summary_index,
                            "part": summary_part,
                            "sequence_number": seq_num,
                            "type": "response.reasoning_summary_part.done",
                        },
                    )

        elif item_type == "file_search_call":
            # File search events
            seq_num += 1
            yield _sse_event(
                "response.file_search_call.in_progress",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.file_search_call.in_progress",
                },
            )

            seq_num += 1
            yield _sse_event(
                "response.file_search_call.searching",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.file_search_call.searching",
                },
            )

            seq_num += 1
            yield _sse_event(
                "response.file_search_call.completed",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.file_search_call.completed",
                },
            )

        elif item_type == "web_search_call":
            # Web search events
            seq_num += 1
            yield _sse_event(
                "response.web_search_call.in_progress",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.web_search_call.in_progress",
                },
            )

            seq_num += 1
            yield _sse_event(
                "response.web_search_call.searching",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.web_search_call.searching",
                },
            )

            seq_num += 1
            yield _sse_event(
                "response.web_search_call.completed",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.web_search_call.completed",
                },
            )

        elif item_type == "image_generation_call":
            # Image generation events
            seq_num += 1
            yield _sse_event(
                "response.image_generation_call.in_progress",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.image_generation_call.in_progress",
                },
            )

            seq_num += 1
            yield _sse_event(
                "response.image_generation_call.generating",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.image_generation_call.generating",
                },
            )

            # Could simulate partial images here if result is available

            seq_num += 1
            yield _sse_event(
                "response.image_generation_call.completed",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.image_generation_call.completed",
                },
            )

        elif item_type == "code_interpreter_call":
            # Code interpreter events
            seq_num += 1
            yield _sse_event(
                "response.code_interpreter_call.in_progress",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.code_interpreter_call.in_progress",
                },
            )

            # Stream code if available
            code = item_dict.get("code", "")
            if code:
                for chunk in _iter_chunks(code):
                    seq_num += 1
                    yield _sse_event(
                        "response.code_interpreter_call_code.delta",
                        {
                            "output_index": output_index,
                            "item_id": item_id,
                            "delta": chunk,
                            "sequence_number": seq_num,
                            "type": "response.code_interpreter_call_code.delta",
                        },
                    )

                seq_num += 1
                yield _sse_event(
                    "response.code_interpreter_call_code.done",
                    {
                        "output_index": output_index,
                        "item_id": item_id,
                        "code": code,
                        "sequence_number": seq_num,
                        "type": "response.code_interpreter_call_code.done",
                    },
                )

            seq_num += 1
            yield _sse_event(
                "response.code_interpreter_call.interpreting",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.code_interpreter_call.interpreting",
                },
            )

            seq_num += 1
            yield _sse_event(
                "response.code_interpreter_call.completed",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.code_interpreter_call.completed",
                },
            )

        elif item_type == "mcp_call":
            # MCP call events
            seq_num += 1
            yield _sse_event(
                "response.mcp_call.in_progress",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.mcp_call.in_progress",
                },
            )

            # Stream MCP arguments
            arguments = item_dict.get("arguments", "")
            for chunk in _iter_chunks(arguments, max_len=32):
                seq_num += 1
                yield _sse_event(
                    "response.mcp_call_arguments.delta",
                    {
                        "output_index": output_index,
                        "item_id": item_id,
                        "delta": chunk,
                        "sequence_number": seq_num,
                        "type": "response.mcp_call_arguments.delta",
                    },
                )

            seq_num += 1
            yield _sse_event(
                "response.mcp_call_arguments.done",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "arguments": arguments,
                    "sequence_number": seq_num,
                    "type": "response.mcp_call_arguments.done",
                },
            )

            # Complete or fail based on error
            if item_dict.get("error"):
                seq_num += 1
                yield _sse_event(
                    "response.mcp_call.failed",
                    {
                        "output_index": output_index,
                        "item_id": item_id,
                        "sequence_number": seq_num,
                        "type": "response.mcp_call.failed",
                    },
                )
            else:
                seq_num += 1
                yield _sse_event(
                    "response.mcp_call.completed",
                    {
                        "output_index": output_index,
                        "item_id": item_id,
                        "sequence_number": seq_num,
                        "type": "response.mcp_call.completed",
                    },
                )

        elif item_type == "mcp_list_tools":
            # MCP list tools events
            seq_num += 1
            yield _sse_event(
                "response.mcp_list_tools.in_progress",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "sequence_number": seq_num,
                    "type": "response.mcp_list_tools.in_progress",
                },
            )

            # Complete or fail based on error
            if item_dict.get("error"):
                seq_num += 1
                yield _sse_event(
                    "response.mcp_list_tools.failed",
                    {
                        "output_index": output_index,
                        "item_id": item_id,
                        "sequence_number": seq_num,
                        "type": "response.mcp_list_tools.failed",
                    },
                )
            else:
                seq_num += 1
                yield _sse_event(
                    "response.mcp_list_tools.completed",
                    {
                        "output_index": output_index,
                        "item_id": item_id,
                        "sequence_number": seq_num,
                        "type": "response.mcp_list_tools.completed",
                    },
                )

        elif item_type == "custom_tool_call":
            # Custom tool call events
            input_data = item_dict.get("input", "")

            # Stream custom tool input
            for chunk in _iter_chunks(input_data, max_len=32):
                seq_num += 1
                yield _sse_event(
                    "response.custom_tool_call_input.delta",
                    {
                        "output_index": output_index,
                        "item_id": item_id,
                        "delta": chunk,
                        "sequence_number": seq_num,
                        "type": "response.custom_tool_call_input.delta",
                    },
                )

            seq_num += 1
            yield _sse_event(
                "response.custom_tool_call_input.done",
                {
                    "output_index": output_index,
                    "item_id": item_id,
                    "input": input_data,
                    "sequence_number": seq_num,
                    "type": "response.custom_tool_call_input.done",
                },
            )

        # 3d. response.output_item.done
        seq_num += 1
        # Update status to completed. custom_tool_call is a
        # special case: the installed OpenAI SDK's
        # ResponseCustomToolCall model omits "status" from its
        # dict entirely, even though clients such as opencode's
        # AI SDK require it on the done item to dispatch the
        # call, so it's added even when not already present.
        item_dict_completed = dict(output_item)
        if "status" in item_dict_completed or item_type == "custom_tool_call":
            item_dict_completed["status"] = "completed"

        yield _sse_event(
            "response.output_item.done",
            {
                "item": item_dict_completed,
                "output_index": output_index,
                "sequence_number": seq_num,
                "type": "response.output_item.done",
            },
        )

    # 4. response.completed event
    seq_num += 1
    completed_resp = dict(resp)
    completed_resp["status"] = "completed"
    yield _sse_event(
        "response.completed",
        {
            "response": completed_resp,
            "sequence_number": seq_num,
            "type": "response.completed",
        },
    )


def chat_completions_events(
    request: dict[str, Any], chat_completion: dict[str, Any]
) -> Iterator[bytes]:
    """OpenAI Chat Completions chunks for a complete response.

    Args:
        request: Request body (read for `stream_options.include_usage`).
        chat_completion: The complete response body.
    """
    comp_id = chat_completion.get("id")
    created = chat_completion.get("created")
    model = chat_completion.get("model")
    sys_fp = chat_completion.get("system_fingerprint")

    def base_chunk() -> dict[str, Any]:
        obj: dict[str, Any] = {
            "id": comp_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
        }
        if sys_fp is not None:
            obj["system_fingerprint"] = sys_fp
        return obj

    # Stream each choice independently (common clients support this).
    for choice_idx, choice in enumerate(chat_completion.get("choices", [])):
        msg = choice.get("message")
        role = msg.get("role") if msg else "assistant"

        # 1) Initial role chunk
        chunk = base_chunk()
        chunk["choices"] = [
            {
                "index": choice_idx,
                "delta": {"role": role},  # spec: role appears once at start
                "finish_reason": None,
            }
        ]
        yield _sse_data(chunk)

        # 2) Text content chunks
        content = msg.get("content") if msg else None
        if isinstance(content, str) and content:
            for piece in _iter_chunks(content):
                chunk = base_chunk()
                chunk["choices"] = [
                    {
                        "index": choice_idx,
                        "delta": {"content": piece},
                        "finish_reason": None,
                    }
                ]
                yield _sse_data(chunk)

        # 3) Legacy function_call streaming (older models/libs)
        fn_call = msg.get("function_call") if msg else None
        if fn_call:
            fn_name = fn_call.get("name", "")
            fn_args = fn_call.get("arguments", "")

            # name first
            chunk = base_chunk()
            chunk["choices"] = [
                {
                    "index": choice_idx,
                    "delta": {"function_call": {"name": fn_name}},
                    "finish_reason": None,
                }
            ]
            yield _sse_data(chunk)

            # arguments as incremental deltas
            for piece in _iter_chunks(fn_args):
                chunk = base_chunk()
                chunk["choices"] = [
                    {
                        "index": choice_idx,
                        "delta": {"function_call": {"arguments": piece}},
                        "finish_reason": None,
                    }
                ]
                yield _sse_data(chunk)

        # 4) Modern tool_calls streaming (fixed: repeat id/type on every delta)
        tool_calls = msg.get("tool_calls") if msg else None
        if tool_calls:
            for tc_i, tc in enumerate(tool_calls):
                tc_id = tc.get("id")
                tc_type = tc.get("type")
                # Handle both function and custom tool calls
                fn = tc.get("function")
                fn_name = fn.get("name", "") if fn else ""
                fn_args = fn.get("arguments", "") if fn else ""

                # Emit initial tool_call with id/type/name
                chunk = base_chunk()
                chunk["choices"] = [
                    {
                        "index": choice_idx,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": tc_i,
                                    "id": tc_id,
                                    "type": tc_type,
                                    "function": {"name": fn_name},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
                yield _sse_data(chunk)

                # Emit arguments in pieces — NOTE: repeat id/type every time
                for piece in _iter_chunks(fn_args, max_len=len(fn_args) or 1):
                    chunk = base_chunk()
                    chunk["choices"] = [
                        {
                            "index": choice_idx,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": tc_i,
                                        "id": tc_id,  # ← repeat
                                        "type": tc_type,  # ← repeat
                                        "function": {"arguments": piece},
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ]
                    yield _sse_data(chunk)

        # 5) Final chunk for this choice with finish_reason
        finish_reason = choice.get(
            "finish_reason"
        )  # e.g., "stop", "length", "tool_calls"
        chunk = base_chunk()
        chunk["choices"] = [
            {
                "index": choice_idx,
                "delta": {},  # end-of-stream sentinel for this choice
                "finish_reason": finish_reason,
            }
        ]
        yield _sse_data(chunk)

    # 6) Optional usage chunk (if client requested include_usage and we have it)
    stream_opts = request.get("stream_options") or {}
    usage = chat_completion.get("usage")
    if stream_opts.get("include_usage") and usage:
        chunk = base_chunk()
        chunk["choices"] = []  # per OpenAI: last chunk contains only usage
        chunk["usage"] = usage
        yield _sse_data(chunk)

    # 7) Overall terminal sentinel
    yield b"data: [DONE]\n\n"


def anthropic_message_start(request: dict[str, Any]) -> bytes:
    """Anthropic `message_start` event, which needs only the request.

    Args:
        request: Request body (read for `model`).
    """
    message_start = {
        "type": "message_start",
        "message": {
            "id": f"msg_{os.urandom(12).hex()}",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": request.get("model", "unknown"),
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
            },
        },
    }
    return _sse_event("message_start", message_start)


def anthropic_ping() -> bytes:
    """Anthropic `ping` event."""
    return _sse_event("ping", {"type": "ping"})


def anthropic_error_event(status: int, message: str) -> bytes:
    """Anthropic `error` event, for an error after the stream has started."""
    return _sse_event("error", anthropic_error_body(status, message))


def anthropic_message_events(message: dict[str, Any]) -> Iterator[bytes]:
    """Anthropic events that follow `message_start` for a complete response."""
    # 1. Process content blocks
    content = message.get("content", [])
    for index, block in enumerate(content):
        # Optionally send ping events between blocks
        if index > 0 and index % 3 == 0:
            yield anthropic_ping()
        block_type = block.get("type")

        if block_type == "text":
            # content_block_start
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "text", "text": ""},
                },
            )

            # Stream text in chunks
            text = block.get("text", "")
            for chunk in _iter_chunks(text):
                yield _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "text_delta", "text": chunk},
                    },
                )

            # content_block_stop
            yield _sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": index},
            )

        elif block_type in ["tool_use", "server_tool_use"]:
            # content_block_start for tool_use or server_tool_use
            content_block = {
                "type": block_type,
                "id": block.get("id"),
                "name": block.get("name"),
                "input": {},
            }

            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": content_block,
                },
            )

            # Stream input as partial JSON
            input_data = block.get("input", {})
            input_json = json.dumps(input_data, ensure_ascii=False)

            # Stream the JSON in chunks
            for i in range(0, len(input_json), 20):
                chunk = input_json[i : i + 20]
                yield _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": chunk,
                        },
                    },
                )

            # content_block_stop
            yield _sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": index},
            )

        elif block_type == "web_search_tool_result":
            # Handle web search tool result blocks
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {
                        "type": "web_search_tool_result",
                        "tool_use_id": block.get("tool_use_id"),
                        "content": block.get("content", []),
                    },
                },
            )

            # Web search results are not streamed as deltas
            yield _sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": index},
            )

        elif block_type == "thinking":
            # content_block_start for thinking
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {
                        "type": "thinking",
                        "thinking": "",
                    },
                },
            )

            # Stream thinking text
            thinking_text = block.get("thinking", "")
            for chunk in _iter_chunks(thinking_text):
                yield _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "thinking_delta",
                            "thinking": chunk,
                        },
                    },
                )

            # Add signature if present
            if block.get("signature"):
                yield _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {
                            "type": "signature_delta",
                            "signature": block.get("signature"),
                        },
                    },
                )

            # content_block_stop
            yield _sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": index},
            )

        elif block_type == "compaction":
            # Compaction blocks stream differently - a single delta
            # with the complete content (no intermediate streaming)
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {
                        "type": "compaction",
                        "content": "",
                    },
                },
            )

            # Single delta with complete content
            content_value = block.get("content", "")
            yield _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {
                        "type": "compaction_delta",
                        "content": content_value,
                    },
                },
            )

            # content_block_stop
            yield _sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": index},
            )

        elif block_type == "fallback":
            # server-side refusal fallback handoff marker. a
            # plain start/stop pair with no deltas. emit the
            # `from`/`to` wire shape (the message was dumped
            # without by_alias, so `from` may arrive as `from_`)
            fallback_block: dict[str, Any] = {
                "type": "fallback",
                "to": block.get("to"),
            }
            fallback_from = block.get("from", block.get("from_"))
            if fallback_from is not None:
                fallback_block["from"] = fallback_from
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": fallback_block,
                },
            )
            yield _sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": index},
            )

    # 2. message_delta event with cumulative usage
    usage = message.get("usage", {})
    message_delta_data: dict[str, Any] = {
        "type": "message_delta",
        "delta": {
            "stop_reason": message.get("stop_reason"),
            "stop_sequence": message.get("stop_sequence"),
        },
        "usage": {
            "output_tokens": usage.get("output_tokens", 0),
        },
    }

    # Add optional usage fields if present
    if "input_tokens" in usage:
        message_delta_data["usage"]["input_tokens"] = usage["input_tokens"]
    if "cache_creation_input_tokens" in usage:
        message_delta_data["usage"]["cache_creation_input_tokens"] = usage[
            "cache_creation_input_tokens"
        ]
    if "cache_read_input_tokens" in usage:
        message_delta_data["usage"]["cache_read_input_tokens"] = usage[
            "cache_read_input_tokens"
        ]

    # Add server_tool_use if applicable (e.g., for web search)
    if "server_tool_use" in usage:
        message_delta_data["usage"]["server_tool_use"] = usage["server_tool_use"]

    yield _sse_event("message_delta", message_delta_data)

    # 3. message_stop event
    yield _sse_event("message_stop", {"type": "message_stop"})


def google_events(resp: dict[str, Any]) -> Iterator[bytes]:
    """Google `streamGenerateContent` events for a complete response."""
    yield f"data: {json.dumps(resp)}\n\n".encode("utf-8")
