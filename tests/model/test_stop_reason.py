from typing import Any

import pytest
from test_helpers.live_models import ANTHROPIC_MODEL, OPENAI_MODEL
from test_helpers.utils import (
    skip_if_no_anthropic,
    skip_if_no_deepseek,
    skip_if_no_grok,
    skip_if_no_groq,
    skip_if_no_moonshot,
    skip_if_no_openai,
    skip_if_no_together,
    skip_if_trio,
)

from inspect_ai.model import GenerateConfig, ModelOutput, get_model


async def generate(model_name, **model_args: Any) -> ModelOutput:
    model = get_model(model_name, **model_args)
    return await model.generate(input="Hello.")


async def generate_token_limit(model_name, **model_args: Any) -> ModelOutput:
    model = get_model(model_name, **model_args)
    return await model.generate(
        input="Tell me a story.", config=GenerateConfig(max_tokens=16)
    )


async def check_stop_reason(model_name, **model_args: Any):
    response = await generate(model_name, **model_args)
    assert response.choices[0].stop_reason == "stop"

    response = await generate_token_limit(model_name, **model_args)
    assert response.choices[0].stop_reason == "max_tokens"


@skip_if_no_groq
@skip_if_trio
async def test_groq_stop_reason() -> None:
    await check_stop_reason("groq/openai/gpt-oss-20b")


@skip_if_no_openai
@skip_if_trio
async def test_openai_stop_reason() -> None:
    await check_stop_reason(OPENAI_MODEL, responses_api=False)


@skip_if_no_openai
@skip_if_trio
async def test_openai_responses_stop_reason() -> None:
    await check_stop_reason(OPENAI_MODEL, responses_api=True)


@skip_if_no_anthropic
@skip_if_trio
async def test_anthropic_stop_reason() -> None:
    await check_stop_reason(ANTHROPIC_MODEL)


@pytest.mark.flaky
@skip_if_no_grok
@skip_if_trio
async def test_grok_stop_reason() -> None:
    await check_stop_reason("grok/grok-3-mini")


@skip_if_no_together
@skip_if_trio
async def test_together_stop_reason() -> None:
    await check_stop_reason("together/MiniMaxAI/MiniMax-M3.1-Flash")


@skip_if_no_moonshot
@skip_if_trio
async def test_moonshot_stop_reason() -> None:
    # K3 thinking is always on, so the max_tokens check exercises a
    # reasoning-only truncated response.
    await check_stop_reason("moonshot/kimi-k3")


@skip_if_no_deepseek
@skip_if_trio
async def test_deepseek_stop_reason() -> None:
    # V4 thinking is on by default, so the max_tokens check exercises a
    # reasoning-only truncated response.
    await check_stop_reason("deepseek/deepseek-flash")
