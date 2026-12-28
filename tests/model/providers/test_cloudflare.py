import pytest
from test_helpers.utils import skip_if_no_cloudflare, skip_if_no_openai_package

from inspect_ai.model import ChatMessageAssistant, ChatMessageUser, get_model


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


@skip_if_no_openai_package
def test_cloudflare_context_window_error_in_body_is_model_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 413 with the message nested under "errors" maps to model_length.

    Newer openai versions only include the body in str(ex) when it has a
    single message field, so the recorded Cloudflare response below
    stringifies to just "Error code: 413".
    """
    import httpx2
    from openai import APIStatusError

    from inspect_ai.model import ModelOutput
    from inspect_ai.model._providers.cloudflare import CloudFlareAPI

    monkeypatch.setenv("CLOUDFLARE_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account-id")
    api = CloudFlareAPI(model_name="@cf/meta/llama-3.3-70b-instruct-fp8-fast")

    response = httpx2.Response(
        status_code=413,
        request=httpx2.Request("POST", "https://example/v1/chat/completions"),
    )
    body = {
        "errors": [
            {
                "message": (
                    "AiError: Ai: The estimated number of input and maximum "
                    "output tokens (101276) exceeded this model context "
                    "window limit (24000)."
                ),
                "code": 5021,
            }
        ],
        "success": False,
        "result": {},
        "messages": [],
    }
    result = api.handle_bad_request(
        APIStatusError("Error code: 413", response=response, body=body)
    )
    assert isinstance(result, ModelOutput)
    assert result.stop_reason == "model_length"

    # an unrelated 413 still passes through as an error
    other = APIStatusError(
        "Error code: 413",
        response=response,
        body={"errors": [{"message": "payload too large", "code": 413}]},
    )
    assert isinstance(api.handle_bad_request(other), Exception)
