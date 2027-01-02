"""Tests for Anthropic server-side refusal fallback (`fallback_models`).

Covers config plumbing, service/batch gating, response-side detection
(ContentData wrapping, serving-model resolution, metadata, usage), the
declined-attempt stripping rule, and replay/bridge round-tripping.
"""

from typing import Any, Iterator, Literal, cast

import pytest
from anthropic._models import construct_type
from anthropic.types.message import Message
from test_helpers.utils import setenv_if_unset, skip_if_no_anthropic

from inspect_ai._util.content import ContentData, ContentReasoning, ContentText
from inspect_ai.model import (
    ChatCompletionChoice,
    ChatMessageAssistant,
    ChatMessageUser,
    GenerateConfig,
    ModelOutput,
    StopCategory,
    StopDetails,
    get_model,
)
from inspect_ai.model._providers.anthropic import (
    FALLBACK_BETA,
    AnthropicAPI,
    _warn_refusal_without_fallback,
    assistant_message_blocks,
    content_and_tool_calls_from_assistant_content_blocks,
    init_sample_anthropic_assistant_internal,
    message_param,
    model_output_from_message,
)

FALLBACK_MODEL = "claude-opus-4-8"
REQUESTED_MODEL = "claude-fable-5"


def _fallback_message(
    content: list[dict[str, Any]],
    *,
    model: str = FALLBACK_MODEL,
    iterations: list[dict[str, Any]] | None = None,
) -> Message:
    """Build a Message via the SDK's lenient parse (as the non-beta client does)."""
    usage: dict[str, Any] = {"input_tokens": 412, "output_tokens": 264}
    if iterations is not None:
        usage["iterations"] = iterations
    data = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": "end_turn",
        "usage": usage,
    }
    return cast(Message, construct_type(value=data, type_=Message))


def _fallback_block(
    from_model: str = REQUESTED_MODEL, to_model: str = FALLBACK_MODEL
) -> dict[str, Any]:
    return {
        "type": "fallback",
        "from": {"model": from_model},
        "to": {"model": to_model},
    }


# ---------------------------------------------------------------------------
# config plumbing + gating
# ---------------------------------------------------------------------------


def test_fallback_config_adds_param_and_beta() -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    config = GenerateConfig(max_tokens=64, fallback_models=[FALLBACK_MODEL])
    _params, extra_body, _headers, betas = api.completion_config(config)
    assert extra_body["fallbacks"] == [{"model": FALLBACK_MODEL}]
    assert FALLBACK_BETA in betas


def test_fallback_config_absent_when_unset() -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _params, extra_body, _headers, betas = api.completion_config(
        GenerateConfig(max_tokens=64)
    )
    assert "fallbacks" not in extra_body
    assert FALLBACK_BETA not in betas


@pytest.mark.parametrize(
    "model_name",
    [
        "bedrock/us.anthropic.claude-sonnet-4-6",
        "vertex/claude-sonnet-4-6@20250929",
    ],
)
def test_fallback_ignored_on_bedrock_vertex(
    model_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    setenv_if_unset("AWS_REGION", "us-east-1")
    setenv_if_unset("AWS_ACCESS_KEY_ID", "fake")
    setenv_if_unset("AWS_SECRET_ACCESS_KEY", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_PROJECT_ID", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_REGION", "us-east5")

    from inspect_ai._util import logger as logger_mod
    from inspect_ai.model._providers import anthropic as anthropic_mod

    warnings: list[str] = []
    logger_mod._warned.clear()
    monkeypatch.setattr(
        anthropic_mod.logger, "warning", lambda msg: warnings.append(msg)
    )

    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(max_tokens=64, fallback_models=[FALLBACK_MODEL])
    _params, extra_body, _headers, betas = api.completion_config(config)
    assert "fallbacks" not in extra_body
    assert FALLBACK_BETA not in betas
    assert any("fallback_models" in w for w in warnings)


def test_fallback_ignored_in_batch_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from inspect_ai._util import logger as logger_mod
    from inspect_ai.model._providers import anthropic as anthropic_mod

    warnings: list[str] = []
    logger_mod._warned.clear()
    monkeypatch.setattr(
        anthropic_mod.logger, "warning", lambda msg: warnings.append(msg)
    )

    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    config = GenerateConfig(max_tokens=64, fallback_models=[FALLBACK_MODEL], batch=True)
    _params, extra_body, _headers, betas = api.completion_config(config)
    assert "fallbacks" not in extra_body
    assert FALLBACK_BETA not in betas
    assert any("Batches" in w for w in warnings)


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-3-7-sonnet-20250219",
        "claude-haiku-4-5",
        "claude-opus-4-6",
        "claude-sonnet-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        # a 4.x minor Inspect doesn't recognise is assumed to reject it too
        "claude-opus-4-9",
        # so is a Claude 4 name whose version can't be read
        "claude-sonnet-4.5",
        "claude-sonnet-5",
        "claude-haiku-5-5",
    ],
)
def test_fallback_ignored_on_models_that_reject_it(
    model_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Models before Claude 5, Sonnet 5 and Haiku 5.5 reject `fallbacks`, so it is not sent."""
    from inspect_ai._util import logger as logger_mod
    from inspect_ai.model._providers import anthropic as anthropic_mod

    warnings: list[str] = []
    logger_mod._warned.clear()
    monkeypatch.setattr(
        anthropic_mod.logger, "warning", lambda msg: warnings.append(msg)
    )

    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(max_tokens=64, fallback_models=[FALLBACK_MODEL])
    _params, extra_body, _headers, betas = api.completion_config(config)
    assert "fallbacks" not in extra_body
    assert FALLBACK_BETA not in betas
    assert any("fallback_models" in w and model_name in w for w in warnings)


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-opus-5",
        "claude-fable-5",
        "claude-fable-5-1",
        "claude-fable-5-2",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        # a name Inspect doesn't recognise is assumed to accept it
        "claude-saga-6",
    ],
)
def test_fallback_sent_on_models_that_accept_it(model_name: str) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(max_tokens=64, fallback_models=[FALLBACK_MODEL])
    _params, extra_body, _headers, betas = api.completion_config(config)
    assert extra_body["fallbacks"] == [{"model": FALLBACK_MODEL}]
    assert FALLBACK_BETA in betas


def test_fallback_entry_turns_thinking_off_for_between_tools() -> None:
    """Only Sonnet 5.5 accepts `between_tools`, so each fallback entry replaces it."""
    api = AnthropicAPI(model_name="claude-sonnet-5-5", api_key="test-key")
    config = GenerateConfig(
        max_tokens=64, fallback_models=["claude-sonnet-5"], reasoning_effort="none"
    )
    params, extra_body, _headers, _betas = api.completion_config(config)
    assert params["thinking"] == {"type": "between_tools"}
    assert extra_body["fallbacks"] == [
        {"model": "claude-sonnet-5", "thinking": {"type": "disabled"}}
    ]


@pytest.mark.parametrize(
    ("model_name", "fallback_model", "reasoning_effort"),
    [
        # thinking is on, and the fallback model takes the same setting
        ("claude-sonnet-5-5", "claude-sonnet-5", None),
        ("claude-sonnet-5-5", "claude-sonnet-5", "high"),
        # `disabled` is a setting the fallback model accepts too
        ("claude-opus-5", "claude-opus-4-8", "none"),
    ],
)
def test_fallback_entry_inherits_other_thinking_settings(
    model_name: str,
    fallback_model: str,
    reasoning_effort: Literal["none", "high"] | None,
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    config = GenerateConfig(
        max_tokens=64,
        fallback_models=[fallback_model],
        reasoning_effort=reasoning_effort,
    )
    _params, extra_body, _headers, _betas = api.completion_config(config)
    assert extra_body["fallbacks"] == [{"model": fallback_model}]


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_fallback_accepted_with_reasoning_effort_none() -> None:
    """The API checks each fallback entry as a request to that entry's model."""
    model = get_model(
        "anthropic/claude-sonnet-5-5",
        config=GenerateConfig(
            max_tokens=200, fallback_models=["claude-sonnet-5"], reasoning_effort="none"
        ),
    )
    output = await model.generate("Say ok.")
    assert output.completion


# ---------------------------------------------------------------------------
# response side: detection, serving model, metadata, usage
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_fallback_refusal_before_output() -> None:
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [_fallback_block(), {"type": "text", "text": "Hi! How can I help?"}],
        iterations=[
            {
                "type": "message",
                "model": REQUESTED_MODEL,
                "input_tokens": 535,
                "output_tokens": 0,
            },
            {
                "type": "fallback_message",
                "model": FALLBACK_MODEL,
                "input_tokens": 412,
                "output_tokens": 264,
            },
        ],
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    # serving model reported
    assert output.model == FALLBACK_MODEL
    # usage is the serving attempt's top-level usage, NOT summed over iterations
    assert output.usage is not None
    assert output.usage.input_tokens == 412
    assert output.usage.output_tokens == 264
    # typed fallback field
    assert output.fallback is not None
    assert output.fallback.model == REQUESTED_MODEL
    assert output.fallback.fallback_model == FALLBACK_MODEL
    assert output.fallback.count == 1
    assert output.fallback.metadata is not None
    assert output.fallback.metadata["handoffs"] == [
        {"from": REQUESTED_MODEL, "to": FALLBACK_MODEL}
    ]
    assert isinstance(output.fallback.metadata["iterations"], list)
    # fallback block wrapped as ContentData (in position), text preserved
    content = output.message.content
    assert isinstance(content, list)
    assert isinstance(content[0], ContentData)
    meta = cast(dict[str, Any], content[0].data["fallback_metadata"])
    assert meta["to"] == {"model": FALLBACK_MODEL}
    assert isinstance(content[1], ContentText)


@pytest.mark.anyio
async def test_fallback_mid_output_strips_declined_thinking() -> None:
    """Thinking before the boundary is dropped; text before/after is kept."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [
            {"type": "thinking", "thinking": "declined reasoning", "signature": "sig1"},
            {"type": "text", "text": "partial declined text"},
            _fallback_block(),
            {"type": "text", "text": "served answer"},
        ],
        model=REQUESTED_MODEL,  # message_start named requested model (streaming)
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    # serving model resolved from the final fallback block's `to`
    assert output.model == FALLBACK_MODEL
    content = output.message.content
    assert isinstance(content, list)
    # no ContentReasoning survives (declined-attempt thinking dropped)
    assert not any(isinstance(c, ContentReasoning) for c in content)
    texts = [c.text for c in content if isinstance(c, ContentText)]
    assert texts == ["partial declined text", "served answer"]


@pytest.mark.anyio
async def test_fallback_strips_declined_tool_use() -> None:
    """A client tool_use before the boundary must not become a ToolCall."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "bash",
                "input": {"cmd": "ls"},
            },
            _fallback_block(),
            {"type": "text", "text": "served answer"},
        ],
        model=REQUESTED_MODEL,
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])
    assert not output.message.tool_calls


@pytest.mark.anyio
async def test_no_fallback_metadata_when_absent() -> None:
    init_sample_anthropic_assistant_internal()
    message = _fallback_message([{"type": "text", "text": "normal answer"}])
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])
    assert output.model == FALLBACK_MODEL
    assert output.fallback is None


@pytest.mark.anyio
async def test_compaction_iterations_still_summed() -> None:
    """Compaction iterations (no fallback_message entry) are still aggregated."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [{"type": "text", "text": "compacted"}],
        iterations=[
            {"type": "message", "input_tokens": 100, "output_tokens": 10},
            {"type": "message", "input_tokens": 200, "output_tokens": 20},
        ],
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])
    assert output.usage is not None
    assert output.usage.input_tokens == 300
    assert output.usage.output_tokens == 30
    # the context size is the first iteration's input, not the sum
    assert output.input_context_tokens == 100


@pytest.mark.parametrize("continued", [False, True])
@pytest.mark.anyio
async def test_compaction_iterations_context_is_one_input(continued: bool) -> None:
    """A compacting request's context size is its input, not its iterations' sum.

    The compaction iteration reads the request's input (with its cache reads
    and writes); the message iteration that follows reads the compacted
    version. A later continuation adds to usage but not to the context size,
    and the value survives serialization.
    """
    from unittest.mock import AsyncMock, create_autospec

    from anthropic import AsyncAnthropic

    init_sample_anthropic_assistant_internal()
    compaction = _iteration("compaction", REQUESTED_MODEL, 1_000, 500)
    compaction["cache_read_input_tokens"] = 90_000
    compaction["cache_creation_input_tokens"] = 9_000
    head = _chain_request(
        "msg_head",
        "pause_turn" if continued else "end_turn",
        fallback=False,
        iterations=[compaction, _iteration("message", REQUESTED_MODEL, 20_000, 100)],
    )
    tail = _chain_request("msg_tail", "end_turn", fallback=False)
    tail.usage.input_tokens = 5_000

    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    client = create_autospec(AsyncAnthropic, instance=True)
    client.messages.create = AsyncMock(side_effect=[head, tail])
    api.client = client

    _, output = await api._perform_request_and_continuations(
        request={"messages": []}, streaming=False, tools=[], config=GenerateConfig()
    )

    assert output.usage is not None
    assert output.usage.input_tokens == 21_000 + (5_000 if continued else 0)
    assert output.usage.input_tokens_cache_read == 90_000
    assert output.usage.input_tokens_cache_write == 9_000
    assert output.input_context_tokens == 100_000
    restored = ModelOutput.model_validate_json(output.model_dump_json())
    assert restored.input_context_tokens == 100_000


# ---------------------------------------------------------------------------
# token counting (replayed fallback blocks need the beta header)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_count_tokens_adds_fallback_beta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """count_tokens on a fallen-back history sends the fallback beta header."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [_fallback_block(), {"type": "text", "text": "served answer"}]
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")

    captured: dict[str, Any] = {}

    async def fake_count_tokens(**kwargs: Any) -> Any:
        captured.update(kwargs)

        class _Response:
            input_tokens = 42

        return _Response()

    monkeypatch.setattr(api.client.messages, "count_tokens", fake_count_tokens)

    count = await api.count_tokens([output.message])
    assert count == 42
    assert captured["extra_headers"]["anthropic-beta"] == FALLBACK_BETA
    # the fallback block survives conversion (it's what requires the beta)
    assert any(b.get("type") == "fallback" for b in captured["messages"][0]["content"])


@pytest.mark.anyio
async def test_count_tokens_no_beta_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")

    captured: dict[str, Any] = {}

    async def fake_count_tokens(**kwargs: Any) -> Any:
        captured.update(kwargs)

        class _Response:
            input_tokens = 7

        return _Response()

    monkeypatch.setattr(api.client.messages, "count_tokens", fake_count_tokens)

    await api.count_tokens("Hello")
    assert "extra_headers" not in captured


# ---------------------------------------------------------------------------
# refusal hint (suggest fallback_models when a rescuable refusal occurs)
# ---------------------------------------------------------------------------


@pytest.fixture
def hint_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from inspect_ai._util import logger as logger_mod
    from inspect_ai.model._providers import anthropic as anthropic_mod

    warnings: list[str] = []
    logger_mod._warned.clear()
    monkeypatch.setattr(
        anthropic_mod.logger, "warning", lambda msg: warnings.append(msg)
    )
    return warnings


def _refusal_details(category: str = "cyber") -> StopDetails:
    return StopDetails(
        type="refusal",
        category=category,
        explanation="This request was declined by the safety classifier.",
        categories=[StopCategory(category=category)],
    )


def _refusal_output(
    details: StopDetails | None,
    stop_reason: str = "content_filter",
    model: str = REQUESTED_MODEL,
) -> ModelOutput:
    return ModelOutput(
        model=model,
        choices=[
            ChatCompletionChoice(
                message=ChatMessageAssistant(content=""),
                stop_reason=cast(Any, stop_reason),
                stop_details=details,
            )
        ],
    )


def test_refusal_hint_emitted(hint_warnings: list[str]) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(_refusal_details())
    )
    assert len(hint_warnings) == 1
    assert "fallback_models" in hint_warnings[0]
    assert "https://inspect.aisi.org.uk/fallbacks.html" in hint_warnings[0]
    assert "cyber" in hint_warnings[0]


@pytest.mark.parametrize(
    "model_name,category,target",
    [
        ("claude-fable-5", "cyber", "claude-opus-4-8"),
        ("claude-fable-5", "bio", "claude-opus-5"),
        ("claude-fable-5-1", "frontier_llm", "claude-opus-5"),
        ("claude-fable-5-2", "cyber", "claude-opus-4-8"),
        ("claude-fable-5-2", "cryptanalysis", "claude-fable-5-1"),
        ("claude-opus-5", "cyber", "claude-opus-4-8"),
        ("claude-opus-5-5", "cyber", "claude-opus-4-8"),
        ("claude-opus-5-5", "bio", "claude-opus-5"),
        ("claude-opus-5-5", "cryptanalysis", "claude-opus-5"),
        ("claude-opus-5-5", "frontier_llm", "claude-opus-5"),
        ("claude-opus-5-6", "cyber", "claude-opus-4-8"),
        ("claude-opus-5-6", "bio", "claude-opus-5"),
        ("claude-opus-5-6", "cryptanalysis", "claude-opus-5-5"),
        ("claude-opus-5-6", "frontier_llm", "claude-opus-5-5"),
        ("claude-sonnet-5-5", "cyber", "claude-sonnet-5"),
        ("claude-sonnet-5-5", "frontier_llm", "claude-sonnet-5"),
        ("claude-sonnet-5-6", "cyber", "claude-sonnet-5"),
        ("claude-sonnet-5-6", "bio", "claude-sonnet-5-5"),
        ("claude-sonnet-5-6", "cryptanalysis", "claude-sonnet-5-5"),
        ("claude-sonnet-5-6", "frontier_llm", "claude-sonnet-5"),
        # a refusal with no category has no recommended model
        ("claude-opus-5-6", None, None),
        # no target is known for Mythos or a release this provider doesn't list
        ("claude-mythos-5", "cyber", None),
        ("claude-mythos-5-1", "cyber", None),
        ("claude-mythos-5-2", "cyber", None),
        ("claude-saga-5", "cyber", None),
        ("claude-saga-6", "cyber", None),
    ],
)
def test_refusal_hint_names_the_model_recommended_for_the_category(
    model_name: str,
    category: str | None,
    target: str | None,
    hint_warnings: list[str],
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    _warn_refusal_without_fallback(
        api,
        GenerateConfig(),
        _refusal_output(
            StopDetails(type="refusal", category=category), model=model_name
        ),
    )
    assert len(hint_warnings) == 1
    if target is None:
        assert "--fallback-models" not in hint_warnings[0]
    else:
        assert f"(e.g. --fallback-models {target})" in hint_warnings[0]


@pytest.mark.parametrize(
    "model_name,category",
    [
        ("claude-opus-5", "bio"),
        ("claude-sonnet-5-5", "bio"),
        # server-side fallback never retries this category on the 5.6 models
        ("claude-opus-5-6", "general_harms"),
    ],
)
def test_refusal_hint_suppressed_without_a_recommended_fallback(
    model_name: str, category: str, hint_warnings: list[str]
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    _warn_refusal_without_fallback(
        api,
        GenerateConfig(),
        _refusal_output(_refusal_details(category), model=model_name),
    )
    assert hint_warnings == []


def test_refusal_hint_suppressed_when_fallback_configured(
    hint_warnings: list[str],
) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(
        api,
        GenerateConfig(fallback_models=[FALLBACK_MODEL]),
        _refusal_output(_refusal_details()),
    )
    assert hint_warnings == []


@pytest.mark.parametrize(
    "model_name",
    [
        "bedrock/us.anthropic.claude-fable-5",
        "vertex/claude-fable-5@20260609",
    ],
)
def test_refusal_hint_suppressed_on_bedrock_vertex(
    model_name: str, hint_warnings: list[str]
) -> None:
    setenv_if_unset("AWS_REGION", "us-east-1")
    setenv_if_unset("AWS_ACCESS_KEY_ID", "fake")
    setenv_if_unset("AWS_SECRET_ACCESS_KEY", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_PROJECT_ID", "fake")
    setenv_if_unset("ANTHROPIC_VERTEX_REGION", "us-east5")

    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(_refusal_details())
    )
    assert hint_warnings == []


def test_refusal_hint_suppressed_in_batch_mode(hint_warnings: list[str]) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(
        api, GenerateConfig(batch=True), _refusal_output(_refusal_details())
    )
    assert hint_warnings == []


def test_refusal_hint_suppressed_on_non_claude_5(hint_warnings: list[str]) -> None:
    # Opus 4.7/4.8 emit the same refusal stop_details but the fallbacks
    # param is not accepted for them
    api = AnthropicAPI(model_name=FALLBACK_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(_refusal_details())
    )
    assert hint_warnings == []


@pytest.mark.parametrize("model_name", ["claude-haiku-5-5", "claude-sonnet-5"])
def test_refusal_hint_suppressed_on_claude_5_without_fallbacks(
    model_name: str, hint_warnings: list[str]
) -> None:
    # Haiku 5.5 and Sonnet 5 run refusal classifiers but reject the fallbacks param
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(_refusal_details())
    )
    assert hint_warnings == []


def test_refusal_hint_requires_refusal_details(hint_warnings: list[str]) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    # content_filter without stop_details (e.g. mid-stream HTTP error
    # conversion) is not a classifier refusal
    _warn_refusal_without_fallback(api, GenerateConfig(), _refusal_output(None))
    # nor is a non-refusal details type
    _warn_refusal_without_fallback(
        api,
        GenerateConfig(),
        _refusal_output(StopDetails(type="other", explanation="something")),
    )
    assert hint_warnings == []


def test_refusal_hint_not_on_normal_stop(hint_warnings: list[str]) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(None, stop_reason="stop")
    )
    assert hint_warnings == []


@pytest.mark.anyio
async def test_refusal_hint_via_message_flow(hint_warnings: list[str]) -> None:
    """stop_details flow from the wire message through to the hint."""
    init_sample_anthropic_assistant_internal()
    data = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": REQUESTED_MODEL,
        "content": [],
        "stop_reason": "refusal",
        "stop_details": {
            "type": "refusal",
            "category": "cyber",
            "explanation": "This request was declined.",
        },
        "usage": {"input_tokens": 412, "output_tokens": 0},
    }
    message = cast(Message, construct_type(value=data, type_=Message))
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])
    assert output.choices[0].stop_reason == "content_filter"
    assert output.choices[0].stop_details is not None
    assert output.choices[0].stop_details.type == "refusal"

    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(api, GenerateConfig(), output)
    assert len(hint_warnings) == 1
    assert "fallback_models" in hint_warnings[0]


@pytest.mark.parametrize(
    "model_name",
    [
        "claude-fable-5-2",
        "claude-mythos-5-2",
        "claude-sonnet-5-5",
        "claude-opus-4-8",
        "claude-sonnet-5",
        "claude-haiku-5-5",
    ],
)
def test_refusal_hint_reasoning_extraction_does_not_suggest_fallback(
    model_name: str, hint_warnings: list[str]
) -> None:
    api = AnthropicAPI(model_name=model_name, api_key="test-key")
    _warn_refusal_without_fallback(
        api,
        GenerateConfig(),
        _refusal_output(_refusal_details("reasoning_extraction"), model=model_name),
    )
    assert len(hint_warnings) == 1
    msg = hint_warnings[0]
    assert "reasoning_extraction" in msg
    assert "reasoning in the output" in msg
    assert "fallback_models" not in msg
    assert "--fallback-models" not in msg
    assert "https://inspect.aisi.org.uk/fallbacks.html" not in msg
    assert (
        "https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback"
        in msg
    )


def test_refusal_hint_reasoning_extraction_emitted_with_fallback_configured(
    hint_warnings: list[str],
) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(
        api,
        GenerateConfig(fallback_models=[FALLBACK_MODEL]),
        _refusal_output(_refusal_details("reasoning_extraction")),
    )
    assert len(hint_warnings) == 1
    assert "reasoning_extraction" in hint_warnings[0]
    assert "fallback_models" not in hint_warnings[0]


def test_refusal_hint_reasoning_extraction_and_cyber_warn_independently(
    hint_warnings: list[str],
) -> None:
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(_refusal_details("reasoning_extraction"))
    )
    # repeated reasoning_extraction deduplicates via warn_once
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(_refusal_details("reasoning_extraction"))
    )
    # a subsequent rescuable refusal still emits the fallback_models hint
    _warn_refusal_without_fallback(
        api, GenerateConfig(), _refusal_output(_refusal_details("cyber"))
    )
    assert len(hint_warnings) == 2
    assert "reasoning_extraction" in hint_warnings[0]
    assert "fallback_models" not in hint_warnings[0]
    assert "cyber" in hint_warnings[1]
    assert "fallback_models" in hint_warnings[1]


@pytest.mark.anyio
async def test_refusal_hint_reasoning_extraction_via_message_flow(
    hint_warnings: list[str],
) -> None:
    """Wire reasoning_extraction refusal flows through without suggesting fallback_models."""
    init_sample_anthropic_assistant_internal()
    data = {
        "id": "msg_test_re",
        "type": "message",
        "role": "assistant",
        "model": REQUESTED_MODEL,
        "content": [],
        "stop_reason": "refusal",
        "stop_details": {
            "type": "refusal",
            "category": "reasoning_extraction",
            "explanation": "This request was declined.",
        },
        "usage": {"input_tokens": 412, "output_tokens": 0},
    }
    message = cast(Message, construct_type(value=data, type_=Message))
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])
    assert output.choices[0].stop_reason == "content_filter"
    assert output.choices[0].stop_details is not None
    assert output.choices[0].stop_details.category == "reasoning_extraction"

    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    _warn_refusal_without_fallback(api, GenerateConfig(), output)
    assert len(hint_warnings) == 1
    assert "reasoning_extraction" in hint_warnings[0]
    assert "fallback_models" not in hint_warnings[0]


# ---------------------------------------------------------------------------
# replay + bridge round-trip
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_fallback_replay_round_trip() -> None:
    """Assistant ContentData → fallback param in its original position."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [_fallback_block(), {"type": "text", "text": "served answer"}]
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    param = await message_param(output.message)
    blocks = param["content"]
    assert isinstance(blocks, list)
    assert blocks[0]["type"] == "fallback"
    assert blocks[0]["to"] == {"model": FALLBACK_MODEL}
    assert blocks[0]["from"] == {"model": REQUESTED_MODEL}
    assert blocks[1]["type"] == "text"


@pytest.mark.anyio
async def test_fallback_bridge_round_trip() -> None:
    """Echoed scaffold history (dicts) → ChatMessage → wire params."""
    init_sample_anthropic_assistant_internal()
    # scaffold echoes the assistant turn as dicts (incl. the fallback block)
    echoed: list[Any] = [_fallback_block(), {"type": "text", "text": "served answer"}]
    content, tool_calls = content_and_tool_calls_from_assistant_content_blocks(
        echoed, []
    )
    assert isinstance(content[0], ContentData)
    meta = cast(dict[str, Any], content[0].data["fallback_metadata"])
    assert meta["from"] == {"model": REQUESTED_MODEL}

    msg = ChatMessageAssistant(content=content, tool_calls=tool_calls)
    blocks = await assistant_message_blocks(msg, beta=True)
    types = [getattr(b, "type", None) for b in blocks]
    assert "fallback" in types


@pytest.mark.anyio
async def test_fallback_bridge_tolerates_from_alias() -> None:
    """The sandbox bridge dumps without by_alias, yielding `from_` — tolerate it."""
    init_sample_anthropic_assistant_internal()
    echoed: list[Any] = [
        {
            "type": "fallback",
            "from_": {"model": REQUESTED_MODEL},
            "to": {"model": FALLBACK_MODEL},
        },
        {"type": "text", "text": "served answer"},
    ]
    content, _tcs = content_and_tool_calls_from_assistant_content_blocks(echoed, [])
    assert isinstance(content[0], ContentData)
    meta = cast(dict[str, Any], content[0].data["fallback_metadata"])
    assert meta["from"] == {"model": REQUESTED_MODEL}
    assert meta["to"] == {"model": FALLBACK_MODEL}


# ---------------------------------------------------------------------------
# cost: fallen-back requests are priced by the model that served them
# ---------------------------------------------------------------------------

# $ per million tokens; every token kind priced at the same rate
REQUESTED_RATE = 25.0
FALLBACK_RATE = 5.0


@pytest.fixture
def fallback_costs() -> Iterator[None]:
    from inspect_ai.model import ModelCost, set_model_cost
    from inspect_ai.model._model_info import clear_model_info_cache

    def cost(rate: float) -> ModelCost:
        return ModelCost(
            input=rate, output=rate, input_cache_write=rate, input_cache_read=rate
        )

    set_model_cost(f"anthropic/{REQUESTED_MODEL}", cost(REQUESTED_RATE))
    set_model_cost(f"anthropic/{FALLBACK_MODEL}", cost(FALLBACK_RATE))
    yield
    clear_model_info_cache()


def _iteration(
    type: str, model: str, input_tokens: int, output_tokens: int
) -> dict[str, Any]:
    return {
        "type": type,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }


def _recorded_cost(output: ModelOutput) -> float | None:
    from inspect_ai.model import get_model
    from inspect_ai.model._model import record_and_check_model_usage

    model = get_model(f"anthropic/{REQUESTED_MODEL}", api_key="test-key")
    assert output.usage is not None
    record_and_check_model_usage(model, output.usage, output=output)
    return output.usage.total_cost


@pytest.mark.anyio
async def test_fallback_priced_per_attempt(fallback_costs: None) -> None:
    """Each billed attempt is priced at the rates of the model that ran it."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [_fallback_block(), {"type": "text", "text": "served answer"}],
        iterations=[
            # declined mid-output: billed
            _iteration("message", REQUESTED_MODEL, 535, 120),
            _iteration("fallback_message", FALLBACK_MODEL, 412, 264),
        ],
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    cost = _recorded_cost(output)
    expected = (535 + 120) * REQUESTED_RATE / 1e6 + (412 + 264) * FALLBACK_RATE / 1e6
    assert cost == pytest.approx(expected)


@pytest.mark.anyio
async def test_fallback_declined_before_output_not_priced(
    fallback_costs: None,
) -> None:
    """An attempt that declined before any output is left out of the cost."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [_fallback_block(), {"type": "text", "text": "served answer"}],
        iterations=[
            _iteration("message", REQUESTED_MODEL, 535, 0),
            _iteration("fallback_message", FALLBACK_MODEL, 412, 264),
        ],
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    assert _recorded_cost(output) == pytest.approx((412 + 264) * FALLBACK_RATE / 1e6)


@pytest.mark.anyio
async def test_fallback_without_iterations_priced_at_fallback_model(
    fallback_costs: None,
) -> None:
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [_fallback_block(), {"type": "text", "text": "served answer"}]
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    assert _recorded_cost(output) == pytest.approx((412 + 264) * FALLBACK_RATE / 1e6)


@pytest.mark.anyio
async def test_sticky_routed_turn_records_fallback(fallback_costs: None) -> None:
    """A turn sent straight to the fallback model is a fallback, priced as one."""
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [{"type": "text", "text": "served answer"}],
        iterations=[_iteration("fallback_message", FALLBACK_MODEL, 412, 264)],
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    assert output.fallback is not None
    assert output.fallback.model == REQUESTED_MODEL
    assert output.fallback.fallback_model == FALLBACK_MODEL
    assert output.fallback.metadata is not None
    assert output.fallback.metadata["handoffs"] == []
    assert _recorded_cost(output) == pytest.approx((412 + 264) * FALLBACK_RATE / 1e6)


@pytest.mark.anyio
async def test_no_fallback_priced_at_requested_model(fallback_costs: None) -> None:
    init_sample_anthropic_assistant_internal()
    message = _fallback_message(
        [{"type": "text", "text": "normal answer"}], model=REQUESTED_MODEL
    )
    output, _pause = await model_output_from_message(None, REQUESTED_MODEL, message, [])

    assert output.fallback is None
    assert _recorded_cost(output) == pytest.approx((412 + 264) * REQUESTED_RATE / 1e6)


def _chain_request(
    id: str,
    stop_reason: str,
    fallback: bool,
    iterations: list[dict[str, Any]] | None = None,
) -> Message:
    content: list[dict[str, Any]] = [{"type": "text", "text": id}]
    if fallback:
        content.insert(0, _fallback_block())
    message = _fallback_message(
        content,
        model=FALLBACK_MODEL if fallback else REQUESTED_MODEL,
        iterations=iterations,
    )
    message.id = id
    message.stop_reason = cast(Any, stop_reason)
    return message


_DECLINED_THEN_SERVED = [
    _iteration("message", REQUESTED_MODEL, 535, 120),
    _iteration("fallback_message", FALLBACK_MODEL, 412, 264),
]
_REQUEST_COST = {
    "requested": (412 + 264) * REQUESTED_RATE / 1e6,
    "fallback": (412 + 264) * FALLBACK_RATE / 1e6,
    "fallback_attempts": (535 + 120) * REQUESTED_RATE / 1e6
    + (412 + 264) * FALLBACK_RATE / 1e6,
}


@pytest.mark.parametrize(
    ("head", "tail"),
    [
        ("fallback_attempts", "requested"),
        ("requested", "fallback_attempts"),
        ("requested", "fallback"),
        ("fallback", "fallback_attempts"),
    ],
)
@pytest.mark.anyio
async def test_pause_turn_chain_priced_per_request(
    fallback_costs: None, head: str, tail: str
) -> None:
    """Each request of a pause_turn chain is priced by the model that served it.

    The chain's fallback counts the requests that fell back, and the sample
    rollup adds that count.
    """
    from unittest.mock import AsyncMock, create_autospec

    from anthropic import AsyncAnthropic

    from inspect_ai.model._model import (
        record_sample_model_fallback,
        sample_model_fallbacks,
        sample_model_fallbacks_context_var,
    )

    def request(id: str, stop_reason: str, kind: str) -> Message:
        return _chain_request(
            id,
            stop_reason,
            fallback=kind != "requested",
            iterations=_DECLINED_THEN_SERVED if kind == "fallback_attempts" else None,
        )

    init_sample_anthropic_assistant_internal()
    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    client = create_autospec(AsyncAnthropic, instance=True)
    client.messages.create = AsyncMock(
        side_effect=[
            request("msg_head", "pause_turn", head),
            request("msg_tail", "end_turn", tail),
        ]
    )
    api.client = client

    _, output = await api._perform_request_and_continuations(
        request={"messages": []}, streaming=False, tools=[], config=GenerateConfig()
    )

    assert output.usage is not None
    assert output.usage.input_tokens == 412 * 2
    assert output.fallback is not None
    assert output.fallback.model == REQUESTED_MODEL
    assert output.fallback.fallback_model == FALLBACK_MODEL
    fell_back = sum(kind != "requested" for kind in (head, tail))
    assert output.fallback.count == fell_back
    assert _recorded_cost(output) == pytest.approx(
        _REQUEST_COST[head] + _REQUEST_COST[tail]
    )

    token = sample_model_fallbacks_context_var.set({})
    try:
        record_sample_model_fallback(output)
        assert [
            (rollup.model, rollup.fallback_model, rollup.count)
            for rollup in sample_model_fallbacks()
        ] == [(REQUESTED_MODEL, FALLBACK_MODEL, fell_back)]
    finally:
        sample_model_fallbacks_context_var.reset(token)


@pytest.mark.parametrize("sticky", [False, True])
@pytest.mark.anyio
async def test_streamed_fallback_priced_per_attempt(
    fallback_costs: None, sticky: bool
) -> None:
    """A streamed fallback is recorded and priced as a non-streamed one is.

    A decline mid-output streams a fallback block after the partial output. A
    sticky-routed turn streams from the fallback model without one.
    """
    import json

    import httpx2

    content: list[dict[str, Any]] = [{"type": "text", "text": "served answer"}]
    iterations = [_iteration("fallback_message", FALLBACK_MODEL, 412, 264)]
    if not sticky:
        content = [{"type": "text", "text": "partial"}, _fallback_block(), *content]
        iterations = _DECLINED_THEN_SERVED
    message: dict[str, Any] = _fallback_message(
        [], model=FALLBACK_MODEL if sticky else REQUESTED_MODEL
    ).to_dict()
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": message},
        *(
            event
            for index, block in enumerate(content)
            for event in (
                {"type": "content_block_start", "index": index, "content_block": block},
                {"type": "content_block_stop", "index": index},
            )
        ),
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {**message["usage"], "iterations": iterations},
        },
        {"type": "message_stop"},
    ]
    sse = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)

    def respond(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, text=sse
        )

    init_sample_anthropic_assistant_internal()
    api = AnthropicAPI(
        model_name=REQUESTED_MODEL,
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    _, output = await api._perform_request_and_continuations(
        request={"model": REQUESTED_MODEL, "max_tokens": 64, "messages": []},
        streaming=True,
        tools=[],
        config=GenerateConfig(),
    )

    assert output.fallback is not None
    assert output.fallback.model == REQUESTED_MODEL
    assert output.fallback.fallback_model == FALLBACK_MODEL
    cost = _REQUEST_COST["fallback" if sticky else "fallback_attempts"]
    assert _recorded_cost(output) == pytest.approx(cost)


def _stream_events(
    model: str,
    content: list[dict[str, Any]],
    iterations: list[dict[str, Any]] | None = None,
    stop_reason: str | None = None,
) -> str:
    """A streamed message.

    A `message_delta` reports `iterations` when there are any or the message
    ends with `stop_reason`; with no `stop_reason` it ends in a content-filter
    error.
    """
    import json

    message: dict[str, Any] = _fallback_message([], model=model).to_dict()
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": message},
        *(
            event
            for index, block in enumerate(content)
            for event in (
                {"type": "content_block_start", "index": index, "content_block": block},
                {"type": "content_block_stop", "index": index},
            )
        ),
    ]
    if iterations is not None or stop_reason is not None:
        events.append(
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason or "end_turn"},
                "usage": {**message["usage"], "iterations": iterations},
            }
        )
    if stop_reason is None:
        events.append(
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Output blocked by content filtering policy",
                },
            }
        )
    else:
        events.append({"type": "message_stop"})
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _stream_api(
    bodies: list[str], requests: list[Any], fallbacks: str
) -> tuple[AnthropicAPI, GenerateConfig]:
    """An API whose stream responses are `bodies` in turn, and its config.

    `fallbacks` is `"list"` to name the fallback model (`fallback_models`), or
    `"default"` for the server's default fallbacks (an `extra_body` model
    argument).
    """
    import httpx2

    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=bodies[len(requests) - 1],
        )

    model_args: dict[str, Any] = (
        {"extra_body": {"fallbacks": "default"}} if fallbacks == "default" else {}
    )
    api = AnthropicAPI(
        model_name=REQUESTED_MODEL,
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        streaming=True,
        **model_args,
    )
    config = GenerateConfig(
        max_tokens=64,
        fallback_models=[FALLBACK_MODEL] if fallbacks == "list" else None,
    )
    return api, config


def _sent_fallbacks(request: Any) -> Any:
    import json

    return json.loads(request.content).get("fallbacks")


_SENT_FALLBACKS = {"list": [{"model": FALLBACK_MODEL}], "default": "default"}


# a declined attempt with no output is not billed
_DECLINED_UNBILLED_THEN_SERVED = [
    _iteration("message", REQUESTED_MODEL, 535, 0),
    _iteration("fallback_message", FALLBACK_MODEL, 412, 264),
]

# the usage of a stream that errors, priced at the model that reported it
_STREAM_ERROR_COST = {
    "requested": _REQUEST_COST["requested"],
    # a decline mid-output reports its usage in `message_start`, then hands
    # off to the fallback
    "fallback": _REQUEST_COST["requested"],
    # sticky routing starts the stream on the fallback model; the
    # `fallback_message` iteration that marks the turn arrives only in the
    # final `message_delta`
    "sticky": _REQUEST_COST["fallback"],
    # the final `message_delta` reported each attempt's usage before the error
    "fallback_attempts": _REQUEST_COST["fallback_attempts"],
    "fallback_unbilled": _REQUEST_COST["fallback"],
}

# kinds whose failed request records a fallback (a handoff block)
_STREAM_ERROR_FALLBACK = {"fallback", "fallback_attempts", "fallback_unbilled"}


def _stream_error_events(kind: str) -> str:
    text = {"type": "text", "text": "partial"}
    handoff = [text, _fallback_block(), text]
    if kind == "requested":
        return _stream_events(REQUESTED_MODEL, [text])
    if kind == "fallback":
        return _stream_events(REQUESTED_MODEL, handoff)
    if kind == "fallback_attempts":
        return _stream_events(REQUESTED_MODEL, handoff, _DECLINED_THEN_SERVED)
    if kind == "fallback_unbilled":
        return _stream_events(REQUESTED_MODEL, handoff, _DECLINED_UNBILLED_THEN_SERVED)
    assert kind == "sticky"
    return _stream_events(FALLBACK_MODEL, [text])


_STREAM_ERROR_ITERATIONS = {
    "fallback_attempts": _DECLINED_THEN_SERVED,
    "fallback_unbilled": _DECLINED_UNBILLED_THEN_SERVED,
}


@pytest.mark.parametrize(
    ("kind", "fallbacks"),
    [
        ("fallback", "list"),
        ("sticky", "list"),
        ("sticky", "default"),
        ("fallback_attempts", "list"),
        ("fallback_unbilled", "list"),
    ],
)
@pytest.mark.anyio
async def test_stream_error_priced_at_reporting_model(
    fallback_costs: None, kind: str, fallbacks: str
) -> None:
    """A fallback stream that errors is priced at the model that reported its usage.

    Before the final `message_delta`, the usage is the count last reported,
    priced at the model the stream named then, whatever fallbacks the
    request set. After it, each attempt is priced at its own model.
    """
    init_sample_anthropic_assistant_internal()
    requests: list[Any] = []
    api, config = _stream_api([_stream_error_events(kind)], requests, fallbacks)

    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=config,
    )

    assert len(requests) == 1
    assert _sent_fallbacks(requests[0]) == _SENT_FALLBACKS[fallbacks]
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert not output._rejection
    if kind in _STREAM_ERROR_FALLBACK:
        assert output.fallback is not None
        assert output.fallback.model == REQUESTED_MODEL
        assert output.fallback.fallback_model == FALLBACK_MODEL
        assert output.fallback.metadata is not None
        assert output.fallback.metadata["handoffs"] == [
            {"from": REQUESTED_MODEL, "to": FALLBACK_MODEL}
        ]
        assert output.fallback.metadata["iterations"] == (
            _STREAM_ERROR_ITERATIONS.get(kind, [])
        )
    else:
        assert output.fallback is None
    assert _recorded_cost(output) == pytest.approx(_STREAM_ERROR_COST[kind])


@pytest.mark.parametrize(
    ("head", "tail", "fallbacks"),
    [
        ("fallback_attempts", "requested", "list"),
        ("requested", "fallback", "list"),
        ("fallback_attempts", "fallback", "list"),
        ("requested", "sticky", "list"),
        ("requested", "sticky", "default"),
        ("fallback_attempts", "sticky", "list"),
        ("requested", "fallback_attempts", "list"),
        ("requested", "fallback_unbilled", "list"),
    ],
)
@pytest.mark.anyio
async def test_chain_stream_error_priced_by_serving_model(
    fallback_costs: None, head: str, tail: str, fallbacks: str
) -> None:
    """A continuation's stream error adds its usage, priced at the model that reported it.

    The failed request joins the chain's per-request breakdown, whether or
    not a request of the chain fell back, and the chain's fallback joins the
    handoffs and iterations of each request that fell back, in request order.
    """
    text = {"type": "text", "text": "partial"}
    bodies = [
        _stream_events(REQUESTED_MODEL, [text], stop_reason="pause_turn")
        if head == "requested"
        else _stream_events(
            REQUESTED_MODEL,
            [text, _fallback_block(), text],
            iterations=_DECLINED_THEN_SERVED,
            stop_reason="pause_turn",
        ),
        _stream_error_events(tail),
    ]
    requests: list[Any] = []

    init_sample_anthropic_assistant_internal()
    api, config = _stream_api(bodies, requests, fallbacks)
    output, _ = await api.generate(
        input=[ChatMessageUser(content="hello")],
        tools=[],
        tool_choice="auto",
        config=config,
    )

    assert len(requests) == 2
    assert _sent_fallbacks(requests[1]) == _SENT_FALLBACKS[fallbacks]
    assert isinstance(output, ModelOutput)
    assert output.stop_reason == "content_filter"
    assert not output._rejection
    assert output.usage is not None
    assert output.usage.input_tokens == 412 * 2
    handoff = {"from": REQUESTED_MODEL, "to": FALLBACK_MODEL}
    handoffs: list[dict[str, Any]] = []
    iterations: list[dict[str, Any]] = []
    if head != "requested":
        handoffs.append(handoff)
        iterations += _DECLINED_THEN_SERVED
    if tail in _STREAM_ERROR_FALLBACK:
        handoffs.append(handoff)
        iterations += _STREAM_ERROR_ITERATIONS.get(tail, [])
    if handoffs:
        assert output.fallback is not None
        assert output.fallback.count == len(handoffs)
        assert output.fallback.metadata is not None
        assert output.fallback.metadata["handoffs"] == handoffs
        assert output.fallback.metadata["iterations"] == iterations
    else:
        assert output.fallback is None

    # the converted output is logged; a logged output is priced the same way
    restored = ModelOutput.model_validate_json(output.model_dump_json())
    assert restored.usage == output.usage
    assert restored.fallback == output.fallback
    assert restored.metadata == output.metadata
    assert api.served_model_usage(restored) == api.served_model_usage(output)
    expected_cost = _REQUEST_COST[head] + _STREAM_ERROR_COST[tail]
    assert _recorded_cost(output) == pytest.approx(expected_cost)
    assert _recorded_cost(restored) == pytest.approx(expected_cost)


def test_unreported_usage_not_priced() -> None:
    """A part of a call's usage with nothing reported is left out of its pricing.

    It costs nothing, so its model needs no cost data. Cache-only usage is
    reported.
    """
    from inspect_ai.model import ModelUsage
    from inspect_ai.model._model_output import ModelFallback, ServedModelUsage

    api = AnthropicAPI(model_name=REQUESTED_MODEL, api_key="test-key")
    priced = ModelUsage(input_tokens=5, output_tokens=2, total_tokens=7)
    zero = ModelUsage(input_tokens=0, output_tokens=0, total_tokens=0)
    cache_only = ModelUsage(
        input_tokens=0, output_tokens=0, total_tokens=50, input_tokens_cache_read=50
    )

    # a chain's per-request breakdown (completed and failed requests)
    breakdown = ModelOutput(
        model=REQUESTED_MODEL,
        usage=priced + cache_only,
        metadata={
            "served_usage": [
                {"model": f"anthropic/{model}", "usage": usage.model_dump()}
                for model, usage in [
                    (REQUESTED_MODEL, priced),
                    ("claude-unpriced", zero),
                    (FALLBACK_MODEL, cache_only),
                ]
            ]
        },
    )
    assert api.served_model_usage(breakdown) == [
        ServedModelUsage(f"anthropic/{REQUESTED_MODEL}", priced),
        ServedModelUsage(f"anthropic/{FALLBACK_MODEL}", cache_only),
    ]

    # a fallback's per-attempt usage
    attempts = ModelOutput(
        model=FALLBACK_MODEL,
        usage=priced,
        fallback=ModelFallback(
            model=REQUESTED_MODEL,
            fallback_model=FALLBACK_MODEL,
            metadata={
                "handoffs": [],
                "iterations": [
                    _iteration("message", REQUESTED_MODEL, 5, 2),
                    _iteration("fallback_message", "claude-unpriced", 0, 0),
                ],
            },
        ),
    )
    served = api.served_model_usage(attempts)
    assert served is not None
    assert [part.model for part in served] == [f"anthropic/{REQUESTED_MODEL}"]
