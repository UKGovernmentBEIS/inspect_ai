"""Tests for Bedrock structured output (`response_schema`).

Claude on Bedrock honours `output_config.format` (the Converse-API analogue
of the native Anthropic provider's `output_format`). These tests pin that the
provider emits it into `additionalModelRequestFields` for Claude, that Ergo
gets the Converse API's own top-level `outputConfig` instead, and that other
models fall back gracefully instead of sending an unsupported field.
"""

from __future__ import annotations

import json
from typing import Any, Optional

import pytest

pytest.importorskip("aiobotocore")
pytest.importorskip("botocore")

from pydantic import BaseModel  # noqa: E402
from test_helpers.utils import skip_if_no_bedrock, skip_if_trio  # noqa: E402

from inspect_ai.model import (  # noqa: E402
    ChatMessageUser,
    ResponseSchema,
    get_model,
)
from inspect_ai.model._generate_config import GenerateConfig  # noqa: E402
from inspect_ai.model._providers.bedrock import BedrockAPI  # noqa: E402
from inspect_ai.util import json_schema  # noqa: E402


class _Person(BaseModel):
    name: str
    age: int


class _PersonOptional(BaseModel):
    name: str
    nickname: Optional[str] = None  # renders as anyOf:[string, null]


def _make_claude_api() -> BedrockAPI:
    """Build a BedrockAPI bound to a Claude model without a session."""
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = "anthropic.claude-3-sonnet-20240229-v1:0"
    return api


def _make_nova_api() -> BedrockAPI:
    """Build a BedrockAPI bound to a Nova model without a session."""
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = "amazon.nova-lite-v1:0"
    return api


def _make_ergo_api() -> BedrockAPI:
    """Build a BedrockAPI bound to Amazon Ergo without a session."""
    api = BedrockAPI.__new__(BedrockAPI)
    api.model_name = "global.amazon.ergo-1.0"
    return api


def _person_schema() -> ResponseSchema:
    return ResponseSchema(name="person", json_schema=json_schema(_Person))


def test_claude_response_schema_emits_output_config_format():
    """Claude → response_schema becomes output_config.format (json_schema)."""
    api = _make_claude_api()
    config = GenerateConfig(response_schema=_person_schema())
    fields = api._additional_model_request_fields(config, False)
    fmt = fields["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    assert fmt["schema"]["properties"].keys() == {"name", "age"}


def test_claude_response_schema_sets_additional_properties_false():
    """Bedrock requires additionalProperties:false on objects in the schema."""
    api = _make_claude_api()
    config = GenerateConfig(response_schema=_person_schema())
    fields = api._additional_model_request_fields(config, False)
    assert fields["output_config"]["format"]["schema"]["additionalProperties"] is False


def test_claude_response_schema_emitted_even_when_sampling_forbidden():
    """Structured output is not a sampling param; adaptive-thinking models keep it."""
    api = _make_claude_api()
    config = GenerateConfig(response_schema=_person_schema())
    fields = api._additional_model_request_fields(config, True)
    assert "format" in fields["output_config"]


def test_non_claude_response_schema_is_not_emitted():
    """Nova doesn't support output_config.format → don't send it."""
    api = _make_nova_api()
    config = GenerateConfig(response_schema=_person_schema())
    fields = api._additional_model_request_fields(config, False)
    assert "output_config" not in fields


def test_ergo_response_schema_emits_converse_output_config():
    """Ergo -> response_schema becomes Converse's outputConfig.textFormat."""
    api = _make_ergo_api()
    config = GenerateConfig(
        response_schema=ResponseSchema(
            name="person",
            description="A person.",
            json_schema=json_schema(_Person),
        )
    )
    output_config = api._converse_output_config(config)
    assert output_config is not None
    text_format = output_config["textFormat"]
    assert text_format["type"] == "json_schema"
    spec = text_format["structure"]["jsonSchema"]
    assert spec["name"] == "person"
    assert spec["description"] == "A person."
    # Converse takes the schema as a JSON string
    schema = json.loads(spec["schema"])
    assert schema["properties"].keys() == {"name", "age"}
    assert schema["additionalProperties"] is False


def test_ergo_response_schema_not_sent_as_claude_output_config(
    monkeypatch: pytest.MonkeyPatch,
):
    """Ergo ignores Claude's output_config.format, so it isn't sent or warned about."""
    warnings: list[str] = []
    monkeypatch.setattr(
        "inspect_ai.model._providers.bedrock.warn_once",
        lambda _logger, message: warnings.append(message),
    )
    api = _make_ergo_api()
    config = GenerateConfig(response_schema=_person_schema())
    assert "output_config" not in api._additional_model_request_fields(config, False)
    assert warnings == []


def test_ergo_response_schema_requires_botocore_with_output_config(
    monkeypatch: pytest.MonkeyPatch,
):
    """Older botocore rejects outputConfig, so say which version is needed."""
    from inspect_ai._util.error import PrerequisiteError

    monkeypatch.setattr(
        "inspect_ai._util.version.has_required_version",
        lambda package, version: package != "botocore",
    )
    api = _make_ergo_api()
    with pytest.raises(PrerequisiteError, match="botocore"):
        api._converse_output_config(GenerateConfig(response_schema=_person_schema()))


def test_non_ergo_models_get_no_converse_output_config():
    config = GenerateConfig(response_schema=_person_schema())
    assert _make_claude_api()._converse_output_config(config) is None
    assert _make_nova_api()._converse_output_config(config) is None
    assert _make_ergo_api()._converse_output_config(GenerateConfig()) is None


@skip_if_trio
async def test_ergo_generate_sends_output_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class Client:
        async def converse(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [{"text": '{"name": "Ada", "age": 36}'}],
                    }
                },
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
                "metrics": {"latencyMs": 1},
            }

        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *exc: Any) -> None:
            return None

    model = get_model("bedrock/global.amazon.ergo-1.0", streaming=False)
    api = model.api
    assert isinstance(api, BedrockAPI)
    monkeypatch.setattr(api.session, "create_client", lambda **kwargs: Client())
    await model.generate(
        "Invent a person.",
        config=GenerateConfig(response_schema=_person_schema(), cache=False),
    )
    spec = captured["outputConfig"]["textFormat"]["structure"]["jsonSchema"]
    assert json.loads(spec["schema"])["required"] == ["name", "age"]
    assert "output_config" not in captured["additionalModelRequestFields"]


def test_no_response_schema_no_output_config():
    """Regression guard: absent response_schema must not add output_config."""
    api = _make_claude_api()
    fields = api._additional_model_request_fields(GenerateConfig(), False)
    assert "output_config" not in fields


def test_optional_field_keeps_additional_properties_on_objects_only():
    """Optional fields render as anyOf; Bedrock rejects additionalProperties there."""
    api = _make_claude_api()
    config = GenerateConfig(
        response_schema=ResponseSchema(
            name="person", json_schema=json_schema(_PersonOptional)
        )
    )
    fields = api._additional_model_request_fields(config, False)
    schema = fields["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False  # object node: locked
    assert (
        "additionalProperties" not in schema["properties"]["nickname"]
    )  # anyOf: clean


@pytest.mark.anyio
@skip_if_no_bedrock
async def test_bedrock_generate_with_response_schema() -> None:
    """End-to-end: Claude on Bedrock returns output conforming to the schema."""
    model = get_model(
        "bedrock/us.anthropic.claude-sonnet-4-6",
        config=GenerateConfig(
            response_schema=ResponseSchema(
                name="person",
                json_schema=json_schema(_Person),
            ),
        ),
    )
    message = ChatMessageUser(content="Invent a person and give their name and age.")
    response = await model.generate(input=[message])
    # Output must parse against the requested schema.
    _Person.model_validate_json(response.completion)


@skip_if_no_bedrock
@skip_if_trio
async def test_bedrock_ergo_generate_with_response_schema() -> None:
    """End-to-end: Ergo on Bedrock returns output conforming to the schema."""
    model = get_model(
        "bedrock/global.amazon.ergo-1.0",
        config=GenerateConfig(response_schema=_person_schema()),
    )
    message = ChatMessageUser(content="Invent a person and give their name and age.")
    response = await model.generate(input=[message])
    _Person.model_validate_json(response.completion)
