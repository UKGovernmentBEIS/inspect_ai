from pathlib import Path
from typing import Any

import pytest
from test_helpers.utils import skip_if_no_cloudflare, skip_if_no_openai_package

from inspect_ai.model import ChatMessageAssistant, ChatMessageUser, Model, get_model


@pytest.mark.anyio
@skip_if_no_cloudflare
async def test_cloudflare_api() -> None:
    async with get_model(
        "cloudflare/@cf/meta/llama-3.3-70b-instruct-fp8-fast"
    ) as model:
        message = "This is a test string. What are you?"
        response = await model.generate(input=message)
        assert len(response.completion) >= 1


@pytest.mark.anyio
@skip_if_no_cloudflare
async def test_cloudflare_empty_assistant_message() -> None:
    """Gateway-hosted models reject empty assistant content — filled on replay."""
    async with get_model("cloudflare/moonshotai/kimi-k3") as model:
        response = await model.generate(
            input=[
                ChatMessageUser(content="Say hello."),
                ChatMessageAssistant(content=""),
                ChatMessageUser(content="Please continue."),
            ]
        )
        assert len(response.completion) >= 1


@skip_if_no_openai_package
def test_cloudflare_retries_503_as_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """503 must be retried as a rate limit (scales down adaptive concurrency)."""
    import httpx2
    from openai import InternalServerError

    from inspect_ai.model._model import RetryDecision
    from inspect_ai.model._providers.cloudflare import CloudFlareAPI

    monkeypatch.setenv("CLOUDFLARE_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    api = CloudFlareAPI(model_name="moonshotai/kimi-k3")

    def sdk_error(status_code: int, headers: dict[str, str] | None = None):
        response = httpx2.Response(
            status_code=status_code,
            headers=headers,
            request=httpx2.Request("POST", "https://example/v1/chat/completions"),
        )
        return InternalServerError("Server Error", response=response, body=None)

    # SDK-shaped 503 (honoring Retry-After when the server provides one)
    decision = api.should_retry(sdk_error(503, headers={"retry-after": "7"}))
    assert isinstance(decision, RetryDecision)
    assert decision.retry
    assert decision.kind == "rate_limit"
    assert decision.retry_after == 7

    # non-SDK exception shape carrying a 503 status code
    class ServiceUnavailableError(Exception):
        status_code = 503

    decision = api.should_retry(ServiceUnavailableError())
    assert isinstance(decision, RetryDecision)
    assert decision.retry
    assert decision.kind == "rate_limit"

    # other 5xx still classify as transient via the base
    decision = api.should_retry(sdk_error(500))
    assert isinstance(decision, RetryDecision)
    assert decision.retry
    assert decision.kind == "transient"

    # non-retryable statuses still don't retry
    class NotFoundError(Exception):
        status_code = 404

    assert not api.should_retry(NotFoundError())


@skip_if_no_openai_package
async def test_cloudflare_fills_empty_assistant_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty assistant content (with or without tool calls) becomes NO_CONTENT."""
    from inspect_ai._util.constants import NO_CONTENT
    from inspect_ai.model._providers.cloudflare import CloudFlareAPI
    from inspect_ai.tool import ToolCall

    monkeypatch.setenv("CLOUDFLARE_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")

    api = CloudFlareAPI(model_name="moonshotai/kimi-k3")
    messages = await api.messages_to_openai(
        [
            ChatMessageUser(content="Say hello."),
            ChatMessageAssistant(content=""),
            ChatMessageAssistant(
                content="",
                tool_calls=[ToolCall(id="call_1", function="lookup", arguments={})],
            ),
            ChatMessageAssistant(content="Hello!"),
        ]
    )
    assert messages[1]["content"] == NO_CONTENT
    assert messages[2]["content"] == NO_CONTENT
    assert messages[3]["content"] == "Hello!"


@skip_if_no_openai_package
def test_cloudflare_token_reported_to_override_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.model._providers.cloudflare import (
        CLOUDFLARE_API_KEY,
        CLOUDFLARE_API_TOKEN,
        CloudFlareAPI,
    )

    seen: list[tuple[str, str]] = []

    def override_api_key(env_var_name: str, value: str) -> str:
        seen.append((env_var_name, value))
        return "overridden-key"

    monkeypatch.delenv(CLOUDFLARE_API_KEY, raising=False)
    monkeypatch.setenv(CLOUDFLARE_API_TOKEN, "source-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key",
        override_api_key,
    )

    api = CloudFlareAPI(model_name="@cf/meta/llama-3.1-8b-instruct-awq")

    # the key came from CLOUDFLARE_API_TOKEN, so that is the variable the hook
    # must be told about (not the derived CLOUDFLARE_API_KEY)
    assert seen[0] == (CLOUDFLARE_API_TOKEN, "source-key")
    assert all(name == CLOUDFLARE_API_TOKEN for name, _ in seen)
    assert api.api_key == "overridden-key"


@skip_if_no_openai_package
def test_cloudflare_api_key_reported_to_override_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inspect_ai.model._providers.cloudflare import (
        CLOUDFLARE_API_KEY,
        CLOUDFLARE_API_TOKEN,
        CloudFlareAPI,
    )

    seen: list[tuple[str, str]] = []

    def override_api_key(env_var_name: str, value: str) -> str:
        seen.append((env_var_name, value))
        return "overridden-key"

    monkeypatch.delenv(CLOUDFLARE_API_TOKEN, raising=False)
    monkeypatch.setenv(CLOUDFLARE_API_KEY, "source-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    monkeypatch.setattr(
        "inspect_ai.hooks._hooks.override_api_key",
        override_api_key,
    )

    api = CloudFlareAPI(model_name="@cf/meta/llama-3.1-8b-instruct-awq")

    assert seen[0] == (CLOUDFLARE_API_KEY, "source-key")
    assert all(name == CLOUDFLARE_API_KEY for name, _ in seen)
    assert api.api_key == "overridden-key"


# -- Prompt cache session affinity (x-session-affinity) ------------------------


def _cloudflare_api(monkeypatch: pytest.MonkeyPatch, sample_uuid: str | None):
    import inspect_ai.model._providers.cloudflare as cloudflare_module

    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("CLOUDFLARE_API_KEY", "test-key")
    monkeypatch.setattr(
        cloudflare_module, "sample_cache_affinity_key", lambda: sample_uuid
    )
    return cloudflare_module.CloudFlareAPI(
        model_name="@cf/meta/llama-3.1-8b-instruct-awq"
    )


@skip_if_no_openai_package
def test_cloudflare_session_affinity_for_active_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sample's id pins its turns to one model instance so the cache hits."""
    from inspect_ai.model import GenerateConfig
    from inspect_ai.model._providers.cloudflare import SESSION_AFFINITY_HEADER

    api = _cloudflare_api(monkeypatch, "sample-uuid-1")

    assert api.request_headers(GenerateConfig()) == {
        SESSION_AFFINITY_HEADER: "sample-uuid-1"
    }


@skip_if_no_openai_package
def test_cloudflare_session_affinity_omitted_without_active_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a sample there is no conversation to pin, so no header."""
    from inspect_ai.model import GenerateConfig

    api = _cloudflare_api(monkeypatch, None)

    assert api.request_headers(GenerateConfig()) == {}


# -- Blocked prompts and responses ---------------------------------------------

_PROMPT_BLOCKED = "Prompt blocked due to security configurations"
_RESPONSE_BLOCKED = "Response blocked due to security configurations"


def _gateway_error(code: int, message: str) -> dict[str, Any]:
    """An error body from the AI Gateway host (`gateway.ai.cloudflare.com`)."""
    return {
        "success": False,
        "result": [],
        "messages": [],
        "error": [{"code": code, "message": message}],
    }


def _api_error(code: int, message: str) -> dict[str, Any]:
    """An error body from the Cloudflare API host (`api.cloudflare.com`)."""
    return {
        "success": False,
        "errors": [{"code": code, "message": message}],
        "result": {},
    }


def _cloudflare_error_model(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: dict[str, Any],
    **model_args: Any,
) -> Model:
    """A model whose every request gets this error response."""
    import httpx2
    from openai import DefaultAsyncHttpxClient

    async def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json=body)

    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "test-account")
    return get_model(
        "cloudflare/@cf/meta/llama-3.1-8b-instruct",
        api_key="test-key",
        base_url="http://test/v1",
        http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        memoize=False,
        **model_args,
    )


@skip_if_no_openai_package
async def test_cloudflare_guardrail_block_scorable_in_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A prompt blocked by Guardrails is scored rather than failing the eval."""
    from inspect_ai import Task, eval_async
    from inspect_ai.dataset import Sample
    from inspect_ai.event._model import ModelEvent
    from inspect_ai.model import StopDetails
    from inspect_ai.scorer import includes

    body = _gateway_error(2016, _PROMPT_BLOCKED)
    async with _cloudflare_error_model(monkeypatch, 424, body) as model:
        logs = await eval_async(
            Task(dataset=[Sample(input="hello", target="blocked")], scorer=includes()),
            model=model,
            max_retries=1,
            log_dir=str(tmp_path),
        )

    assert logs[0].status == "success"
    assert logs[0].samples is not None
    sample = logs[0].samples[0]
    assert sample.error is None
    assert sample.output.stop_reason == "content_filter"
    assert sample.output.completion == _PROMPT_BLOCKED
    assert sample.output.choices[0].stop_details == StopDetails(
        type="refusal", explanation=_PROMPT_BLOCKED
    )
    assert sample.scores is not None and sample.scores["includes"].value == "C"
    event = next(e for e in sample.events if isinstance(e, ModelEvent))
    assert event.call is not None and event.call.error is True
    assert event.call.response == {"body": body["error"]}


@skip_if_no_openai_package
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "status,body,completion",
    [
        (424, _gateway_error(2016, _PROMPT_BLOCKED), _PROMPT_BLOCKED),
        (424, _api_error(2016, _PROMPT_BLOCKED), _PROMPT_BLOCKED),
        (424, _gateway_error(2017, _RESPONSE_BLOCKED), _RESPONSE_BLOCKED),
        (
            400,
            {"error": {"code": "content_filter", "message": "Filtered"}},
            "Filtered",
        ),
    ],
)
async def test_cloudflare_blocks_become_content_filter(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: dict[str, Any],
    completion: str,
    stream: bool,
    responses_api: bool,
) -> None:
    async with _cloudflare_error_model(
        monkeypatch, status, body, stream=stream, responses_api=responses_api
    ) as model:
        output = await model.generate("hello")

    assert output.stop_reason == "content_filter"
    assert output.completion == completion
    assert output._rejection is True


@skip_if_no_openai_package
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize(
    "status,body",
    [
        (400, _gateway_error(2005, "Failed to get response from provider")),
        # the code only appears in the message
        (400, _api_error(7003, "Invalid value: 2016")),
        (403, _api_error(3023, "Service unavailable for account")),
        # the status of a guardrail block without its code
        (424, {"error": "Failed dependency"}),
        # a guardrail block code with another status
        (400, _gateway_error(2016, _PROMPT_BLOCKED)),
    ],
)
async def test_cloudflare_other_errors_still_raise(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: dict[str, Any],
    responses_api: bool,
) -> None:
    from inspect_ai._util.http import status_code_of

    async with _cloudflare_error_model(
        monkeypatch, status, body, responses_api=responses_api
    ) as model:
        with pytest.raises(Exception) as exc_info:
            await model.generate("hello")

    assert status_code_of(exc_info.value) == status


@skip_if_no_openai_package
@pytest.mark.parametrize("responses_api", [False, True])
async def test_cloudflare_503_with_block_code_is_retried(
    monkeypatch: pytest.MonkeyPatch, responses_api: bool
) -> None:
    """A guardrail block code doesn't turn a server failure into a refusal."""
    from openai import InternalServerError
    from tenacity import RetryError

    from inspect_ai.model import GenerateConfig

    body = _api_error(2017, _RESPONSE_BLOCKED)
    async with _cloudflare_error_model(
        monkeypatch, 503, body, responses_api=responses_api
    ) as model:
        with pytest.raises(RetryError) as exc_info:
            await model.generate("hello", config=GenerateConfig(max_retries=0))

    assert isinstance(exc_info.value.last_attempt.exception(), InternalServerError)


@skip_if_no_openai_package
async def test_cloudflare_413_context_overflow_is_model_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"error": {"message": "This model's context window limit is 8192 tokens"}}
    async with _cloudflare_error_model(monkeypatch, 413, body) as model:
        output = await model.generate("hello")

    assert output.stop_reason == "model_length"
