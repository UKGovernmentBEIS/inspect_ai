import os

import pytest
from test_helpers.live_models import ANTHROPIC_MODEL, OPENAI_MODEL
from test_helpers.utils import (
    skip_if_no_anthropic,
    skip_if_no_deepseek,
    skip_if_no_google,
    skip_if_no_grok,
    skip_if_no_groq,
    skip_if_no_mistral,
    skip_if_no_moonshot,
    skip_if_no_openai,
    skip_if_no_together,
)

from inspect_ai.model import get_model


@pytest.mark.anyio
async def check_explicit_api_key(model_name, env_var):
    api_key = os.environ[env_var]
    del os.environ[env_var]
    try:
        model = get_model(model_name, api_key=api_key)
        await model.generate("What color is your parachute?")
    finally:
        os.environ[env_var] = api_key


@pytest.mark.anyio
@skip_if_no_groq
async def test_groq_api_key():
    await check_explicit_api_key("groq/openai/gpt-oss-20b", "GROQ_API_KEY")


@pytest.mark.anyio
@skip_if_no_openai
async def test_openai_api_key():
    await check_explicit_api_key(OPENAI_MODEL, "OPENAI_API_KEY")


@skip_if_no_grok
async def test_grok_api_key():
    await check_explicit_api_key("grok/grok-3-mini", "GROK_API_KEY")


@pytest.mark.anyio
@skip_if_no_anthropic
async def test_anthropic_api_key():
    await check_explicit_api_key(ANTHROPIC_MODEL, "ANTHROPIC_API_KEY")


@pytest.mark.anyio
@skip_if_no_google
async def test_google_api_key():
    await check_explicit_api_key("google/gemini-3.5-flash-lite", "GOOGLE_API_KEY")


@pytest.mark.anyio
@skip_if_no_mistral
async def test_mistral_api_key():
    await check_explicit_api_key("mistral/mistral-large-latest", "MISTRAL_API_KEY")


@pytest.mark.anyio
@skip_if_no_together
async def test_together_api_key():
    await check_explicit_api_key(
        "together/MiniMaxAI/MiniMax-M3.1-Flash", "TOGETHER_API_KEY"
    )


@pytest.mark.anyio
@skip_if_no_moonshot
async def test_moonshot_api_key():
    await check_explicit_api_key("moonshot/kimi-k3", "MOONSHOT_API_KEY")


@pytest.mark.anyio
@skip_if_no_deepseek
async def test_deepseek_api_key():
    await check_explicit_api_key("deepseek/deepseek-flash", "DEEPSEEK_API_KEY")
