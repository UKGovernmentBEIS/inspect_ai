import pytest
from pydantic import BaseModel, Field

from inspect_ai.model._model_call import ModelCall, as_error_response


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            {"error": {"message": "test", "code": 400}},
            {"error": {"message": "test", "code": 400}},
            id="dict_returned_as_is",
        ),
        pytest.param(
            '{"error": {"message": "test"}}',
            {"error": {"message": "test"}},
            id="valid_json_string_parsed",
        ),
        pytest.param(
            "plain text error",
            {"body": "plain text error"},
            id="invalid_json_string_wrapped",
        ),
        pytest.param(
            None,
            {"body": None},
            id="none_wrapped",
        ),
        pytest.param(
            '["error1", "error2"]',
            {"body": ["error1", "error2"]},
            id="json_array_wrapped",
        ),
        pytest.param(
            {},
            {},
            id="empty_dict",
        ),
        pytest.param(
            "",
            {"body": ""},
            id="empty_string",
        ),
        pytest.param(
            123,
            {"body": 123},
            id="integer_wrapped",
        ),
        pytest.param(
            '{"error": {"nested": {"deep": "value"}}}',
            {"error": {"nested": {"deep": "value"}}},
            id="nested_json_dict_parsed",
        ),
        pytest.param(
            True,
            {"body": True},
            id="boolean_wrapped",
        ),
        pytest.param(
            3.14,
            {"body": 3.14},
            id="float_wrapped",
        ),
    ],
)
def test_as_error_response(body: object, expected: dict) -> None:
    assert as_error_response(body) == expected


class _ErrorObject(BaseModel):
    message: str
    code: int


def test_as_error_response_basemodel() -> None:
    """BaseModel bodies (e.g. OpenAI ErrorObject) should be handled via model_dump."""
    error = _ErrorObject(message="rate limit exceeded", code=429)
    result = as_error_response(error)
    assert result == {"message": "rate limit exceeded", "code": 429}


def test_model_call_redacts_credentials_in_request_headers() -> None:
    headers = {"Authorization": "Bearer secret", "X-Trace-Id": "trace"}
    redacted = {"Authorization": "<redacted>", "X-Trace-Id": "trace"}

    class HttpOptions(BaseModel):
        headers: dict[str, str]

    class GenerationConfig(BaseModel):
        http_options: HttpOptions = Field(serialization_alias="httpOptions")

    request = {
        "messages": [{"role": "user", "content": "token: secret"}],
        "extra_headers": headers,
        "http_headers": headers,
        "headers": headers,
        "generation_config": GenerationConfig(
            http_options=HttpOptions(headers=headers)
        ),
        "extra_body": {"token": "kept"},
    }
    call = ModelCall.create(request, None)
    assert call.request == {
        "messages": [{"role": "user", "content": "token: secret"}],
        "extra_headers": redacted,
        "http_headers": redacted,
        "headers": redacted,
        "generation_config": {"httpOptions": {"headers": redacted}},
        "extra_body": {"token": "kept"},
    }
    assert request["extra_headers"] == headers
