"""OpenAI Responses agent bridge logprobs serialization."""

from __future__ import annotations

from typing import Any

import pytest
from openai.types.responses import (
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
)

from inspect_ai._util.content import ContentReasoning, ContentText
from inspect_ai.agent._agent import AgentState
from inspect_ai.agent._bridge.responses import inspect_responses_api_request
from inspect_ai.agent._bridge.responses_impl import (
    responses_output_items_from_assistant_message,
)
from inspect_ai.agent._bridge.types import AgentBridge
from inspect_ai.agent._bridge.util import (
    default_code_execution_providers,
    internal_web_search_providers,
)
from inspect_ai.model._chat_message import (
    ChatMessage,
    ChatMessageAssistant,
    ChatMessageUser,
)
from inspect_ai.model._generate_config import GenerateConfig
from inspect_ai.model._model import get_model
from inspect_ai.model._model_output import (
    ChatCompletionChoice,
    Logprob,
    Logprobs,
    ModelOutput,
    ModelUsage,
    TopLogprob,
)


def _sample_logprobs() -> Logprobs:
    return Logprobs(
        content=[
            Logprob(
                token="Hello",
                bytes=[72, 101, 108, 108, 111],
                logprob=-0.1,
                top_logprobs=[
                    TopLogprob(
                        token="Hello",
                        bytes=[72, 101, 108, 108, 111],
                        logprob=-0.1,
                    ),
                    TopLogprob(
                        token="Hi",
                        bytes=[72, 105],
                        logprob=-2.3,
                    ),
                ],
            ),
            Logprob(
                token=" 世界",
                bytes=None,
                logprob=-0.45,
                top_logprobs=[
                    TopLogprob(token=" 世界", bytes=None, logprob=-0.45),
                ],
            ),
            Logprob(
                token="!",
                bytes=[33],
                logprob=-0.01,
                top_logprobs=None,
            ),
        ]
    )


def test_responses_output_items_serializes_logprobs() -> None:
    """Inspect Logprobs serialize onto ResponseOutputText with bytes and top_logprobs."""
    message = ChatMessageAssistant(content="Hello 世界!")
    items = responses_output_items_from_assistant_message(
        message, logprobs=_sample_logprobs()
    )

    assert len(items) == 1
    assert isinstance(items[0], ResponseOutputMessage)
    assert len(items[0].content) == 1
    text_part = items[0].content[0]
    assert isinstance(text_part, ResponseOutputText)
    assert text_part.logprobs is not None
    assert [lp.model_dump() for lp in text_part.logprobs] == [
        {
            "token": "Hello",
            "bytes": [72, 101, 108, 108, 111],
            "logprob": -0.1,
            "top_logprobs": [
                {
                    "token": "Hello",
                    "bytes": [72, 101, 108, 108, 111],
                    "logprob": -0.1,
                },
                {
                    "token": "Hi",
                    "bytes": [72, 105],
                    "logprob": -2.3,
                },
            ],
        },
        {
            "token": " 世界",
            "bytes": list(" 世界".encode("utf-8")),
            "logprob": -0.45,
            "top_logprobs": [
                {
                    "token": " 世界",
                    "bytes": list(" 世界".encode("utf-8")),
                    "logprob": -0.45,
                },
            ],
        },
        {
            "token": "!",
            "bytes": [33],
            "logprob": -0.01,
            "top_logprobs": [],
        },
    ]


@pytest.mark.parametrize("logprobs", [None, Logprobs(content=[])])
def test_responses_output_items_without_logprobs_preserves_empty_list(
    logprobs: Logprobs | None,
) -> None:
    """When logprobs are absent or empty, ResponseOutputText.logprobs remains []."""
    message = ChatMessageAssistant(content="Hello")
    items = responses_output_items_from_assistant_message(message, logprobs=logprobs)

    assert len(items) == 1
    assert isinstance(items[0], ResponseOutputMessage)
    text_part = items[0].content[0]
    assert isinstance(text_part, ResponseOutputText)
    assert text_part.logprobs == []


def test_responses_output_items_attaches_logprobs_once_to_generated_text() -> None:
    """Logprobs attach once to actual generated text, never to reasoning, refusal, or later blocks."""
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="step by step", signature="sig"),
            ContentText(text="cannot comply", refusal=True),
            ContentText(text="Hello"),
            ContentText(text=" second block"),
        ]
    )
    items = responses_output_items_from_assistant_message(
        message, logprobs=_sample_logprobs()
    )

    assert len(items) == 2
    reasoning_msg, text_msg = items
    assert isinstance(reasoning_msg, ResponseOutputMessage)
    assert isinstance(text_msg, ResponseOutputMessage)

    # Synthetic reasoning <think> item does not receive logprobs
    assert len(reasoning_msg.content) == 1
    reasoning_part = reasoning_msg.content[0]
    assert isinstance(reasoning_part, ResponseOutputText)
    assert "<think" in reasoning_part.text
    assert reasoning_part.logprobs == []

    # Refusal, first generated text (receives logprobs), second text (empty logprobs)
    assert len(text_msg.content) == 3
    refusal_part, first_text, second_text = text_msg.content
    assert isinstance(refusal_part, ResponseOutputRefusal)
    assert isinstance(first_text, ResponseOutputText)
    assert isinstance(second_text, ResponseOutputText)
    assert first_text.logprobs is not None
    assert len(first_text.logprobs) == 3
    assert first_text.logprobs[0].token == "Hello"
    assert second_text.logprobs == []


def test_responses_output_items_skips_logprobs_for_reasoning_and_refusal_only() -> None:
    """Reasoning-only or refusal-only outputs do not receive logprobs."""
    message = ChatMessageAssistant(
        content=[
            ContentReasoning(reasoning="thinking", signature="sig"),
            ContentText(text="blocked", refusal=True),
        ]
    )
    items = responses_output_items_from_assistant_message(
        message, logprobs=_sample_logprobs()
    )

    assert len(items) == 2
    reasoning_msg, refusal_msg = items
    assert isinstance(reasoning_msg, ResponseOutputMessage)
    assert isinstance(refusal_msg, ResponseOutputMessage)

    reasoning_part = reasoning_msg.content[0]
    assert isinstance(reasoning_part, ResponseOutputText)
    assert reasoning_part.logprobs == []
    assert isinstance(refusal_msg.content[0], ResponseOutputRefusal)


async def test_responses_bridge_round_trip_preserves_logprobs() -> None:
    """Full Responses bridge request forwards logprobs config and returns choice logprobs."""
    usage = ModelUsage(input_tokens=4, output_tokens=3, total_tokens=7)
    seen_configs: list[GenerateConfig] = []

    outputs = [
        ModelOutput(
            model="mockllm/model",
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(
                        content=[
                            ContentReasoning(reasoning="plan", signature="sig"),
                            ContentText(text="Hello 世界!"),
                        ]
                    ),
                    stop_reason="stop",
                    logprobs=_sample_logprobs(),
                )
            ],
            usage=usage,
        ),
        ModelOutput(
            model="mockllm/model",
            choices=[
                ChatCompletionChoice(
                    message=ChatMessageAssistant(content="No logprobs reply"),
                    stop_reason="stop",
                    logprobs=None,
                )
            ],
            usage=usage,
        ),
    ]

    def custom_outputs(
        model_input: list[ChatMessage],
        tools: Any,
        tool_choice: Any,
        config: GenerateConfig,
    ) -> ModelOutput:
        seen_configs.append(config)
        return outputs.pop(0)

    model = get_model("mockllm/model", memoize=False, custom_outputs=custom_outputs)
    bridge = AgentBridge(
        AgentState(messages=[ChatMessageUser(content="Say hi")]),
        model_aliases={"scaffold": model},
        forward_generation_config=True,
    )

    # First turn: request logprobs via Responses API include + top_logprobs
    response = await inspect_responses_api_request(
        {
            "model": "scaffold",
            "input": [{"role": "user", "content": "Say hi"}],
            "include": ["message.output_text.logprobs"],
            "top_logprobs": 2,
        },
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )

    assert seen_configs[0].logprobs is True
    assert seen_configs[0].top_logprobs == 2

    assert len(response.output) == 2
    reasoning_item, text_item = response.output
    assert isinstance(reasoning_item, ResponseOutputMessage)
    assert isinstance(text_item, ResponseOutputMessage)

    reasoning_text = reasoning_item.content[0]
    assert isinstance(reasoning_text, ResponseOutputText)
    assert reasoning_text.logprobs == []

    answer_text = text_item.content[0]
    assert isinstance(answer_text, ResponseOutputText)
    assert answer_text.logprobs is not None
    assert len(answer_text.logprobs) == 3
    assert answer_text.logprobs[0].token == "Hello"
    assert answer_text.logprobs[0].bytes == [72, 101, 108, 108, 111]
    assert answer_text.logprobs[0].logprob == -0.1
    assert len(answer_text.logprobs[0].top_logprobs) == 2
    assert answer_text.logprobs[0].top_logprobs[1].token == "Hi"
    assert answer_text.logprobs[0].top_logprobs[1].bytes == [72, 105]
    assert answer_text.logprobs[0].top_logprobs[1].logprob == -2.3

    # Second turn: feed returned output items back into history, model returns logprobs=None
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "Say hi"},
        *[item.model_dump(mode="json", exclude_none=True) for item in response.output],
        {"role": "user", "content": "Follow up"},
    ]
    response2 = await inspect_responses_api_request(
        {"model": "scaffold", "input": history},
        None,
        internal_web_search_providers(),
        default_code_execution_providers(),
        bridge,
    )
    assert len(response2.output) == 1
    assert isinstance(response2.output[0], ResponseOutputMessage)
    reply2 = response2.output[0].content[0]
    assert isinstance(reply2, ResponseOutputText)
    assert reply2.logprobs == []
