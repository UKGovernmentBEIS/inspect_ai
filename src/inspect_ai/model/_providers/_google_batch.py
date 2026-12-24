import time
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, TypeAlias

import pydantic
from google.genai import Client
from google.genai.models import _GenerateContentResponse_from_mldev  # noqa: PLC2701  # google-genai has no public REST to SDK converter; without it batch results fail to parse when the API adds fields
from google.genai.types import (
    Content,
    CreateBatchJobConfig,
    GenerateContentConfig,
    GenerateContentResponse,
    HttpOptions,
    JobError,
    JobState,
    UploadFileConfig,
)
from typing_extensions import override

from inspect_ai.model._generate_config import BatchConfig
from inspect_ai.model._retry import ModelRetryConfig

from .util.batch import Batch, BatchCheckResult, BatchRequest
from .util.file_batcher import FileBatcher
from .util.hooks import HttpxHooks

# Just the result URI
CompletedBatchInfo: TypeAlias = str

# Fields that belong at the top level of GenerateContentRequest (not under generationConfig).
# Everything else from GenerateContentConfig is nested under generationConfig in the
# REST schema.
_REQUEST_TOP_LEVEL_FIELDS = {
    "safety_settings",
    "tools",
    "tool_config",
    "system_instruction",
    "cached_content",
}

# SDK-only fields that don't appear in the REST schema at all.
_SDK_ONLY_FIELDS = {
    "http_options",
    "automatic_function_calling",
    "should_return_http_response",
    "labels",
    "automatic_continuation",
}


def _normalize_system_instruction_for_batch(
    system_instruction: Any,
) -> dict[str, Any] | None:
    """Wrap system_instruction in REST Content shape for batch JSONL.

    GenerateContentConfig accepts bare strings, parts, or lists thereof, but the
    batch REST schema requires a Content object with a ``parts`` array.
    """
    if system_instruction is None:
        return None
    if isinstance(system_instruction, dict):
        if "parts" in system_instruction:
            return system_instruction
        return {"parts": [system_instruction]}
    if isinstance(system_instruction, str):
        return {"parts": [{"text": system_instruction}]}
    if isinstance(system_instruction, list):
        parts: list[dict[str, Any]] = []
        for item in system_instruction:
            if isinstance(item, str):
                parts.append({"text": item})
            elif isinstance(item, dict):
                parts.append(item)
            else:
                raise TypeError(f"Unexpected system_instruction part: {item!r}")
        return {"parts": parts}
    raise TypeError(f"Unexpected system_instruction type: {type(system_instruction)}")


def normalize_google_key(key: str) -> str:
    """Normalize a REST field name for case- and underscore-insensitive matching."""
    return key.replace("_", "").lower()


def _copy_extra_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _copy_extra_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy_extra_value(v) for v in value]
    return deepcopy(value)


def merge_google_extra_body(
    target: Mapping[str, Any], extra_body: Mapping[str, Any]
) -> dict[str, Any]:
    """Deep-merge `extra_body` into a copy of `target`, aligning to target keys.

    Mirrors `google-genai`'s `align_key_case` and `recursive_dict_update`
    without mutating either input: key matching is anchored only to keys
    already present in `target` (ignoring case and underscores), so sibling
    keys introduced solely by `extra_body` (such as distinct `foo_bar` and
    `foobar` schema or label keys) keep their own names. Nested dicts are
    merged; lists and scalars in `extra_body` replace the target value.
    """
    merged: dict[str, Any] = _copy_extra_value(target)
    key_map = {normalize_google_key(k): k for k in merged}
    for key, value in extra_body.items():
        dest_key = key_map.get(normalize_google_key(key), key)
        existing = merged.get(dest_key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            merged[dest_key] = merge_google_extra_body(existing, value)
        else:
            merged[dest_key] = _copy_extra_value(value)
    return merged


def batch_request_dict(
    config: GenerateContentConfig,
    contents: list[Content],
    *,
    merge_extra_body: bool = True,
) -> dict[str, Any]:
    """Build a dict matching the REST GenerateContentRequest schema.

    The SDK's GenerateContentConfig flattens everything, but the batch JSONL
    format expects the REST shape where generation params (temperature, thinking_config,
    etc.) are nested under "generation_config". Fields are dumped in JSON mode
    so bytes (thought signatures, inline media) become base64 strings, as the
    REST API expects.

    Pass `merge_extra_body=False` when constructing a `BatchRequest` so
    `extra_body` is merged later in `GoogleBatcher._jsonl_line_for_request()`
    instead of exposing a nested `extra_headers` key to `BatchRequest` header
    extraction.
    """
    # Route each field to its correct location in the REST schema. Unlisted fields
    # (thinking_config, temperature, etc.) go into generation_config
    # see _REQUEST_TOP_LEVEL_FIELDS.
    params = config.model_dump(mode="json", exclude_none=True)
    top_level = {k: v for k, v in params.items() if k in _REQUEST_TOP_LEVEL_FIELDS}
    if "system_instruction" in top_level:
        top_level["system_instruction"] = _normalize_system_instruction_for_batch(
            top_level["system_instruction"]
        )
    generation_config = {
        k: v
        for k, v in params.items()
        if k not in _REQUEST_TOP_LEVEL_FIELDS and k not in _SDK_ONLY_FIELDS
    }
    request: dict[str, Any] = {
        "contents": [c.model_dump(mode="json", exclude_none=True) for c in contents],
        **top_level,
        **({"generation_config": generation_config} if generation_config else {}),
    }
    extra_body = config.http_options.extra_body if config.http_options else None
    if merge_extra_body and extra_body:
        return merge_google_extra_body(request, extra_body)
    return request


class GoogleBatcher(FileBatcher[GenerateContentResponse, CompletedBatchInfo]):
    def __init__(
        self,
        client: Client,
        config: BatchConfig,
        retry_config: ModelRetryConfig,
        model_name: str,
    ):
        super().__init__(
            config=config,
            retry_config=retry_config,
            max_batch_request_count=50000,  # Not actually specified in the doc afaik
            max_batch_size_mb=2000,  # 2GB file size limit
        )
        self._client = client
        self._model_name = model_name

    # FileBatcher overrides

    @override
    def _jsonl_line_for_request(
        self, request: BatchRequest[GenerateContentResponse], custom_id: str
    ) -> dict[str, pydantic.JsonValue]:
        body: dict[str, Any] = {
            k: v for k, v in request.request.items() if k != "extra_body"
        }
        extra_body = request.request.get("extra_body")
        if extra_body is not None:
            if not isinstance(extra_body, Mapping):
                raise TypeError(
                    "GoogleBatcher expected request['extra_body'] to be a mapping; "
                    f"got {type(extra_body).__name__}."
                )
            body = merge_google_extra_body(body, extra_body)
        return {
            "key": custom_id,
            "request": body,
        }

    @override
    async def _upload_batch_file(
        self, temp_file: Any, extra_headers: dict[str, str]
    ) -> str:
        file_obj = await self._client.aio.files.upload(
            file=temp_file.name,
            config=UploadFileConfig(
                display_name=f"batch_requests_{int(time.time())}",
                mime_type="application/jsonl",
            ),
        )
        return file_obj.name or ""

    @override
    async def _download_result_file(self, file_uri: str) -> bytes:
        return await self._client.aio.files.download(file=file_uri)

    @override
    def _parse_jsonl_line(
        self, line_data: dict[str, pydantic.JsonValue]
    ) -> tuple[str, GenerateContentResponse | Exception]:
        key = line_data["key"]
        assert isinstance(key, str), "key must be a string"
        if "error" in line_data:
            error_data = JobError.model_validate(line_data["error"])
            return (
                key,
                RuntimeError(f"{error_data.message} (code: {error_data.code})"),
            )
        else:
            # Route through the SDK's REST->SDK converter (as the live path does)
            # so unknown REST fields (e.g. usageMetadata.serviceTier) are dropped
            # instead of failing extra=forbid validation.
            return key, GenerateContentResponse._from_response(  # noqa: SLF001  # google-genai has no public parser that drops unknown REST fields; model_validate rejects new fields, so batch results would fail to parse
                response=_GenerateContentResponse_from_mldev(line_data["response"]),
                kwargs={},
            )

    @override
    def _uris_from_completion_info(
        self, completion_info: CompletedBatchInfo
    ) -> list[str]:
        return [completion_info]

    @override
    async def _submit_batch_for_file(
        self, file_id: str, extra_headers: dict[str, str]
    ) -> str:
        # Extract request ID for batch job display name if available
        request_id = extra_headers.get(HttpxHooks.REQUEST_ID_HEADER, "")
        display_name = (
            f"batch_job_{request_id}" if request_id else f"batch_job_{int(time.time())}"
        )

        config = CreateBatchJobConfig(
            display_name=display_name,
            http_options=HttpOptions(headers=extra_headers or None),
        )

        batch_job = await self._client.aio.batches.create(
            model=self._model_name,
            src=file_id,
            config=config,
        )
        return batch_job.name or ""

    # Batcher overrides

    @override
    async def _check_batch(
        self, batch: Batch[GenerateContentResponse]
    ) -> BatchCheckResult[CompletedBatchInfo]:
        batch_job = await self._client.aio.batches.get(name=batch.id)

        created_at = int(
            (
                batch_job.create_time
                if batch_job.create_time
                else datetime.now(tz=timezone.utc)
            ).timestamp()
        )

        # Handle different job states
        if (
            batch_job.state == JobState.JOB_STATE_PENDING
            or batch_job.state == JobState.JOB_STATE_RUNNING
        ):
            return BatchCheckResult(
                completed_count=0,
                failed_count=0,
                created_at=created_at,
                completion_info=None,
            )
        elif batch_job.state in (
            JobState.JOB_STATE_SUCCEEDED,
            JobState.JOB_STATE_PARTIALLY_SUCCEEDED,
        ):
            assert batch_job.dest and batch_job.dest.file_name, "must find batch dest"
            return BatchCheckResult(
                completed_count=len(batch.requests),
                failed_count=0,  # Failed count will be determined during result parsing
                created_at=created_at,
                completion_info=batch_job.dest.file_name,
            )
        elif batch_job.state in (
            JobState.JOB_STATE_FAILED,
            JobState.JOB_STATE_CANCELLED,
            JobState.JOB_STATE_EXPIRED,
        ):
            # the job has no results to fetch, so the batcher would keep polling
            # it unless its requests are resolved here
            message = f"Batch job {batch.id} ended in state {batch_job.state.name}"
            if batch_job.error:
                message = f"{message}: {batch_job.error.message} (code: {batch_job.error.code})"
            error = RuntimeError(message)
            await self._resolve_inflight_batch(
                batch, {request_id: error for request_id in batch.requests}
            )
            return BatchCheckResult(
                completed_count=0,
                failed_count=len(batch.requests),
                created_at=created_at,
                completion_info=None,
            )
        else:
            # Unknown state - treat as pending
            return BatchCheckResult(
                completed_count=0,
                failed_count=0,
                created_at=created_at,
                completion_info=None,
            )
