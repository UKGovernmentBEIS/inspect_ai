from typing import Any, TypeAlias, cast
from urllib.parse import SplitResult, urlsplit

import httpx2
from anthropic import (
    AnthropicError,
    APIConnectionError,
    APITimeoutError,
    AsyncAnthropic,
    AsyncAnthropicBedrock,
    AsyncAnthropicVertex,
)
from anthropic._decoders.jsonl import AsyncJSONLDecoder
from anthropic.types import (
    APIErrorObject,
    AuthenticationError,
    BillingError,
    GatewayTimeoutError,
    InvalidRequestError,
    Message,
    NotFoundError,
    OverloadedError,
    RateLimitError,
)
from anthropic.types import (
    PermissionError as AnthropicPermissionError,
)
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
            async for individual_response in await _results_through_base_url(
                self._client, batch.id
            )
        }


async def _results_through_base_url(
    client: AsyncAnthropic | AsyncAnthropicBedrock | AsyncAnthropicVertex,
    batch_id: str,
) -> AsyncJSONLDecoder[MessageBatchIndividualResponse]:
    """Stream a batch's results through the client's `base_url`.

    The SDK requests the batch's `results_url` as it is. When `base_url` is a
    proxy that holds the Anthropic credential, `results_url` is still on
    Anthropic's host, so the request bypasses the proxy and Anthropic rejects
    the client's credential. A `results_url` on another host or port than
    `base_url` is requested by its path from `base_url`.
    """
    batch = await client.messages.batches.retrieve(batch_id)
    if not batch.results_url:
        raise AnthropicError(
            f"Batch {batch_id} has no results_url (status {batch.processing_status})"
        )
    url = urlsplit(batch.results_url)
    if _host_and_port(url) == _host_and_port(urlsplit(str(client.base_url))):
        results_url = batch.results_url
    else:
        results_url = f"{url.path}?{url.query}" if url.query else url.path
    return await client.get(
        results_url,
        cast_to=AsyncJSONLDecoder[MessageBatchIndividualResponse],
        options={"headers": {"Accept": "application/binary"}},
        stream=True,
    )


def _host_and_port(url: SplitResult) -> tuple[str | None, int | None]:
    return url.hostname, url.port or {"https": 443, "http": 80}.get(url.scheme)


def _get_individual_result(
    individual_response: MessageBatchIndividualResponse,
) -> Message | Exception:
    import anthropic

    if individual_response.result.type == "succeeded":
        return individual_response.result.message
    elif individual_response.result.type == "errored":
        # See anthropic._client.AsyncAnthropic._make_status_error
        message = individual_response.result.error.error.message
        error_class: type[anthropic.APIStatusError]
        match individual_response.result.error.error:
            case InvalidRequestError():
                error_class = anthropic.BadRequestError
            case AuthenticationError():
                error_class = anthropic.AuthenticationError
            case BillingError():
                error_class = anthropic.PermissionDeniedError
            case AnthropicPermissionError():
                error_class = anthropic.PermissionDeniedError
            case NotFoundError():
                error_class = anthropic.NotFoundError
            case RateLimitError():
                error_class = anthropic.RateLimitError
            case GatewayTimeoutError():
                error_class = anthropic.InternalServerError
            case APIErrorObject():
                error_class = anthropic.APIStatusError
            case OverloadedError():
                error_class = anthropic.InternalServerError
        response = error_class(
            message=message,
            response=httpx2.Response(
                status_code=500,
                text=message,
                request=httpx2.Request(
                    method="POST",
                    url="https://api.anthropic.com/v1/messages/batches",
                ),
            ),
            body=None,
        )
        response.response.status_code = response.status_code
        return response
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
