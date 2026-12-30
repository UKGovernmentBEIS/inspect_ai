import anthropic
import pytest
from anthropic.types.messages import MessageBatchIndividualResponse

from inspect_ai.model import RetryDecision
from inspect_ai.model._providers._anthropic_batch import _get_individual_result
from inspect_ai.model._providers.anthropic import AnthropicAPI


def _batch_error(error_type: str, message: str) -> anthropic.APIStatusError:
    # construct() accepts unknown error types, as the SDK does when it reads results
    response = MessageBatchIndividualResponse.construct(
        custom_id="sample-1",
        result={
            "type": "errored",
            "error": {
                "type": "error",
                "error": {"type": error_type, "message": message},
                "request_id": "req_123",
            },
        },
    )
    result = _get_individual_result(response)
    assert isinstance(result, anthropic.APIStatusError)
    return result


def test_anthropic_batch_preserves_model_error() -> None:
    error = _batch_error("not_found_error", "model: claude-typo")
    assert isinstance(error, anthropic.NotFoundError)
    assert "claude-typo" in str(error)
    assert error.body == {
        "type": "error",
        "error": {"type": "not_found_error", "message": "model: claude-typo"},
        "request_id": "req_123",
    }


@pytest.mark.parametrize(
    "error_type, message, status, decision",
    [
        ("not_found_error", "model: claude-typo", 404, RetryDecision.no()),
        ("invalid_request_error", "Invalid max_tokens", 400, RetryDecision.no()),
        ("authentication_error", "Invalid API key", 401, RetryDecision.no()),
        ("permission_error", "Access denied", 403, RetryDecision.no()),
        ("rate_limit_error", "Too many requests", 429, RetryDecision.rate_limit()),
        ("api_error", "Server failure", 500, RetryDecision.transient()),
        ("timeout_error", "Timed out", 504, RetryDecision.transient()),
        ("overloaded_error", "Try again", 529, RetryDecision.transient()),
    ],
)
def test_anthropic_batch_error_retry(
    error_type: str, message: str, status: int, decision: RetryDecision
) -> None:
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    error = _batch_error(error_type, message)
    assert api.should_retry(error) == decision
    assert error.status_code == error.response.status_code == status


@pytest.mark.filterwarnings("error")
def test_anthropic_batch_unknown_error_type() -> None:
    api = AnthropicAPI(model_name="claude-sonnet-4-6", api_key="test-key")
    error = _batch_error("made_up_error", "Something new")
    assert isinstance(error, anthropic.BadRequestError)
    assert error.status_code == error.response.status_code == 400
    assert api.should_retry(error) == RetryDecision.no()


def test_anthropic_batch_billing_error() -> None:
    error = _batch_error("billing_error", "Insufficient credits")
    assert isinstance(error, anthropic.PermissionDeniedError)
    assert error.status_code == error.response.status_code == 403
    assert error.request_id == "req_123"
    assert error.response.json() == error.body
