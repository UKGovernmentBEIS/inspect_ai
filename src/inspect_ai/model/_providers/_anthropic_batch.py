from typing import Any, TypeAlias, cast

import anthropic
import httpx2
from anthropic import (
    APIConnectionError,
    APITimeoutError,
    AsyncAnthropic,
    AsyncAnthropicBedrock,
    AsyncAnthropicVertex,
)
from anthropic.types import Message
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages import MessageBatchIndividualResponse
from anthropic.types.messages.batch_create_params import (
    Request as AnthropicBatchRequest,
)
from typing_extensions import override

from inspect_ai.model._generate_config import BatchConfig
from inspect_ai.model._retry import ModelRetryConfig

from .util.batch import (
    Batch,
    BatchCheckResult,
    Batcher,
    BatchRequest,
    pop_batch_headers,
)

CompletedBatchInfo: TypeAlias = bool


class AnthropicBatcher(Batcher[Message, CompletedBatchInfo]):
    def __init__(
        self,
        client: AsyncAnthropic | AsyncAnthropicBedrock | AsyncAnthropicVertex,
        config: BatchConfig,
        retry_config: ModelRetryConfig,
    ):
        super().__init__(
            config,
            retry_config,
            max_batch_request_count=100000,
            max_batch_size_mb=256,
        )
        self._client = client

    # Batcher overrides

    @override
    async def _create_batch(self, batch: list[BatchRequest[Message]]) -> str:
        requests: list[AnthropicBatchRequest] = []
        extra_headers = pop_batch_headers(batch)
        for request in batch:
            # the Batches API has no extra_body: merge it into the request
            # body root, which is where the SDK would put it on the direct
            # path
            params: dict[str, Any] = request.request
            extra_body = params.pop("extra_body", None)
            if extra_body:
                params.update(extra_body)
            requests.append(
                AnthropicBatchRequest(
                    custom_id=request.custom_id,
                    params=cast(MessageCreateParamsNonStreaming, params),
                )
            )

        batch_info = await self._client.messages.batches.create(
            requests=requests,
            extra_headers=extra_headers or None,
        )
        return batch_info.id

    @override
    async def _check_batch(
        self, batch: Batch[Message]
    ) -> BatchCheckResult[CompletedBatchInfo]:
        batch_info = await self._client.messages.batches.retrieve(batch.id)

        return BatchCheckResult(
            completed_count=batch_info.request_counts.succeeded
            + batch_info.request_counts.canceled,
            failed_count=batch_info.request_counts.expired
            + batch_info.request_counts.errored,
            created_at=int(batch_info.created_at.timestamp()),
            # We don't need any extra completion info beyond the True since we
            # retrieve the results directly via the sdk given the batch id.
            completion_info=True if batch_info.processing_status == "ended" else None,
        )

    @override
    async def _handle_batch_result(
        self,
        batch: Batch[Message],
        completion_info: CompletedBatchInfo,
    ) -> dict[str, Message | Exception]:
        return {
            individual_response.custom_id: _get_individual_result(individual_response)
            async for individual_response in await self._client.messages.batches.results(
                batch.id
            )
        }


# The SDK takes each exception's status from its response. Batch items have
# no HTTP status, so supply it alongside the corresponding exception class.
_BATCH_ERRORS: dict[str, tuple[type[anthropic.APIStatusError], int]] = {
    "invalid_request_error": (anthropic.BadRequestError, 400),
    "authentication_error": (anthropic.AuthenticationError, 401),
    "billing_error": (anthropic.PermissionDeniedError, 403),
    "permission_error": (anthropic.PermissionDeniedError, 403),
    "not_found_error": (anthropic.NotFoundError, 404),
    "rate_limit_error": (anthropic.RateLimitError, 429),
    "timeout_error": (anthropic.InternalServerError, 504),
    "api_error": (anthropic.APIStatusError, 500),
    "overloaded_error": (anthropic.InternalServerError, 529),
}


def _get_individual_result(
    individual_response: MessageBatchIndividualResponse,
) -> Message | Exception:
    if individual_response.result.type == "succeeded":
        return individual_response.result.message
    elif individual_response.result.type == "errored":
        error = individual_response.result.error
        error_class, status = _BATCH_ERRORS.get(
            error.error.type, (anthropic.BadRequestError, 400)
        )
        body = error.to_dict(mode="json", warnings=False)
        return error_class(
            message=error.error.message,
            response=httpx2.Response(
                status_code=status,
                json=body,
                headers={"request-id": error.request_id} if error.request_id else None,
                request=httpx2.Request(
                    method="POST",
                    url="https://api.anthropic.com/v1/messages/batches",
                ),
            ),
            body=body,
        )
    elif individual_response.result.type == "canceled":
        return APIConnectionError(
            request=httpx2.Request(
                method="POST",
                url="https://api.anthropic.com/v1/messages/batches",
            )
        )
    elif individual_response.result.type == "expired":
        return APITimeoutError(
            request=httpx2.Request(
                method="POST",
                url="https://api.anthropic.com/v1/messages/batches",
            )
        )
    else:
        return TypeError(f"Unknown result type {individual_response.result.type}")
