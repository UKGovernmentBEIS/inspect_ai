"""Which family a Bedrock model name belongs to."""

import pytest

from inspect_ai.model._providers._bedrock_family import (
    CLAUDE,
    CLAUDE_WITHOUT_PROMPT_CACHE,
    ERGO,
    GPT,
    GPT_OSS,
    LLAMA_3,
    LLAMA_3_1_AND_3_3,
    LLAMA_3_8B_70B,
    LLAMA_4,
    MISTRAL_7B,
    MISTRAL_LARGE,
    MISTRAL_LARGE_3,
    MIXTRAL,
    NOVA,
    NOVA_1,
    NOVA_2,
    UNRECOGNIZED,
    WRITER_PALMYRA,
    BedrockFamily,
    bedrock_family,
)


@pytest.mark.parametrize(
    "name,family",
    [
        ("openai.gpt-oss-120b-1:0", GPT_OSS),
        ("us.anthropic.claude-opus-4-8", CLAUDE),
        ("anthropic.claude-3-5-sonnet-20241022-v2:0", CLAUDE),
        ("anthropic.claude-3-5-sonnet-20240620-v1:0", CLAUDE_WITHOUT_PROMPT_CACHE),
        ("anthropic.claude-3-haiku-20240307-v1:0", CLAUDE_WITHOUT_PROMPT_CACHE),
        ("anthropic.claude-v2:1", CLAUDE_WITHOUT_PROMPT_CACHE),
        # a prompt router that names its family
        (
            "arn:aws:bedrock:us-east-1:123456789012:default-prompt-router/anthropic.claude:1",
            CLAUDE,
        ),
        ("amazon.nova-2-lite-v1:0", NOVA_2),
        ("amazon/nova-pro", NOVA),
        ("us.amazon.nova-premier-v1:0", NOVA_1),
        ("amazon.nova-pro-v1:0", NOVA_1),
        ("global.amazon.ergo-1.0", ERGO),
        ("amazon/ergo-1.0", ERGO),
        ("meta.llama3-1-405b-instruct-v1:0", LLAMA_3),
        ("us.meta.llama3-2-90b-instruct-v1:0", LLAMA_3),
        ("meta.llama3-1-8b-instruct-v1:0", LLAMA_3_1_AND_3_3),
        ("meta.llama3-1-70b-instruct-v1:0", LLAMA_3_1_AND_3_3),
        ("us.meta.llama3-3-70b-instruct-v1:0", LLAMA_3_1_AND_3_3),
        # a family registered for an ARN, in the model's own spelling
        ("meta-llama/Llama-3.3-70B-Instruct", LLAMA_3_1_AND_3_3),
        ("meta-llama/Llama-3.1-8B-Instruct", LLAMA_3_1_AND_3_3),
        ("meta-llama/Llama-3.1-405B-Instruct", LLAMA_3),
        ("meta-llama/Llama-3.2-3B-Instruct", LLAMA_3),
        ("meta.llama3-70b-instruct-v1:0", LLAMA_3_8B_70B),
        ("meta.llama3-8b-instruct-v1:0", LLAMA_3_8B_70B),
        ("mistral.mistral-large-2402-v1:0", MISTRAL_LARGE),
        ("mistral.mistral-large-2407-v1:0", MISTRAL_LARGE),
        # a family registered for an ARN, in the model's own spelling
        ("mistralai/Mistral-Large-Instruct-2407", MISTRAL_LARGE),
        ("mistral.mistral-large-3-675b-instruct", MISTRAL_LARGE_3),
        ("mistralai/Mistral-Large-3-675B-Instruct-2512", MISTRAL_LARGE_3),
        ("mistral/mistral-large-2512", MISTRAL_LARGE_3),
        # other Mistral Large names may name a 2024 model or Mistral Large 3
        ("mistral-large", MISTRAL_LARGE),
        ("mistralai/Mistral-Large-Instruct-2411", MISTRAL_LARGE),
        ("mistral.mistral-7b-instruct-v0:2", MISTRAL_7B),
        ("mistral.mixtral-8x7b-instruct-v0:1", MIXTRAL),
        ("us.meta.llama4-maverick-17b-instruct-v1:0", LLAMA_4),
        ("writer.palmyra-x4-v1:0", WRITER_PALMYRA),
        ("us.writer.palmyra-x5-v1:0", WRITER_PALMYRA),
        ("writer.palmyra-vision-7b", UNRECOGNIZED),
        ("mistral.mistral-small-2402-v1:0", UNRECOGNIZED),
        ("us.openai.gpt-5.6-sol", GPT),
        ("global.openai.gpt-6.2-astra", GPT),
        ("openai.gpt-5.4", GPT),
        # Bedrock serves GPT-5.4 and later, so an earlier name is not assumed
        # to take the setting
        ("openai.gpt-5.2", UNRECOGNIZED),
        ("openai.gpt-4.1", UNRECOGNIZED),
        ("us.deepseek.r1-v1:0", UNRECOGNIZED),
        (
            "arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/abc123",
            UNRECOGNIZED,
        ),
    ],
)
def test_bedrock_family(name: str, family: BedrockFamily) -> None:
    assert bedrock_family(name) is family
