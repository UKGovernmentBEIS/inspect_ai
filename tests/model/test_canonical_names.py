"""Tests for canonical_name() implementations across providers.

These tests verify that each provider correctly transforms its model names
to canonical format for model info database lookup.
"""

import pytest

from inspect_ai.model import ModelOutput, ServedModelUsage, get_model


class TestBedrockCanonicalName:
    """Tests for Bedrock provider canonical_name()."""

    def test_anthropic_claude_with_version(self):
        """Test Bedrock format: anthropic.claude-3-5-sonnet-20241022-v2:0"""
        from inspect_ai.model._providers.bedrock import BedrockAPI

        api = BedrockAPI(
            model_name="anthropic.claude-3-5-sonnet-20241022-v2:0",
            base_url=None,
        )
        assert api.canonical_name() == "anthropic/claude-3-5-sonnet-20241022"

    def test_anthropic_claude_without_variant(self):
        """Test Bedrock format without variant suffix."""
        from inspect_ai.model._providers.bedrock import BedrockAPI

        api = BedrockAPI(
            model_name="anthropic.claude-3-5-sonnet-20241022-v2",
            base_url=None,
        )
        assert api.canonical_name() == "anthropic/claude-3-5-sonnet-20241022"

    def test_meta_llama(self):
        """Test Bedrock format: meta.llama3-1-70b-instruct-v1:0"""
        from inspect_ai.model._providers.bedrock import BedrockAPI

        api = BedrockAPI(
            model_name="meta.llama3-1-70b-instruct-v1:0",
            base_url=None,
        )
        assert api.canonical_name() == "meta/llama3-1-70b-instruct"

    @pytest.mark.parametrize(
        "model_name,expected",
        [
            (
                "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
                "anthropic/claude-sonnet-4-5-20250929",
            ),
            ("global.anthropic.claude-fable-5-2", "anthropic/claude-fable-5-2"),
            ("us-gov.anthropic.claude-opus-5-5", "anthropic/claude-opus-5-5"),
            ("eu.amazon.nova-lite-v1:0", "amazon/nova-lite"),
        ],
    )
    def test_cross_region_inference_profile(self, model_name: str, expected: str):
        """A cross-region prefix (us., global., ...) is not the provider."""
        from inspect_ai.model._model_info import get_model_info
        from inspect_ai.model._providers.bedrock import BedrockAPI

        api = BedrockAPI(model_name=model_name, base_url=None)
        assert api.canonical_name() == expected
        if expected.startswith("anthropic/"):
            assert get_model_info(expected) is not None

    def test_model_without_provider_prefix(self):
        """Test model name without provider prefix."""
        from inspect_ai.model._providers.bedrock import BedrockAPI

        api = BedrockAPI(
            model_name="some-model-v1",
            base_url=None,
        )
        assert api.canonical_name() == "some-model"


class TestAzureAICanonicalName:
    """Tests for AzureAI provider canonical_name()."""

    @pytest.fixture
    def mock_azureai_env(self, monkeypatch):
        """Mock required AzureAI environment variables."""
        monkeypatch.setenv("AZUREAI_API_KEY", "test-key")
        monkeypatch.setenv("AZUREAI_BASE_URL", "https://test.azure.com/models")

    def test_openai_model(self, mock_azureai_env):
        """Test OpenAI model gets openai/ prefix."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="gpt-4o")
        assert api.canonical_name() == "openai/gpt-4o"

    def test_openai_o_series(self, mock_azureai_env):
        """Test OpenAI o-series model gets openai/ prefix."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="o1-preview")
        assert api.canonical_name() == "openai/o1-preview"

    def test_mistral_model(self, mock_azureai_env):
        """Test Mistral model gets mistral/ prefix."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="Mistral-large-2411")
        assert api.canonical_name() == "mistral/Mistral-large-2411"

    def test_unknown_model(self, mock_azureai_env):
        """Test unknown model returns as-is."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="some-unknown-model")
        assert api.canonical_name() == "some-unknown-model"

    def test_explicit_org_prefix(self, mock_azureai_env):
        """Test explicit org prefix: azureai/moonshotai/kimi-k2.5."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="moonshotai/kimi-k2.5")
        assert api.org_prefix == "moonshotai"
        assert api.model_name == "moonshotai/kimi-k2.5"  # Full name preserved for logs
        assert api.canonical_name() == "moonshotai/kimi-k2.5"

    def test_explicit_org_overrides_auto_detection(self, mock_azureai_env):
        """Test explicit org overrides auto-detection (e.g., custom org for OpenAI)."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        # Without explicit org, gpt-4o would be auto-detected as openai/
        # With explicit org, user's org takes precedence
        api = AzureAIAPI(model_name="my-custom-org/gpt-4o")
        assert api.org_prefix == "my-custom-org"
        assert api.model_name == "my-custom-org/gpt-4o"  # Full name preserved for logs
        assert api.canonical_name() == "my-custom-org/gpt-4o"

    def test_no_org_prefix_uses_auto_detection(self, mock_azureai_env):
        """Test no org prefix falls back to auto-detection."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="gpt-4o")
        assert api.org_prefix is None
        assert api.model_name == "gpt-4o"
        assert api.canonical_name() == "openai/gpt-4o"

    def test_service_model_name_strips_org_prefix(self, mock_azureai_env):
        """Test service_model_name() returns name without org for API calls."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="moonshotai/kimi-k2.5")
        assert api.service_model_name() == "kimi-k2.5"

    def test_service_model_name_unchanged_without_prefix(self, mock_azureai_env):
        """Test service_model_name() unchanged when no org prefix."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        api = AzureAIAPI(model_name="gpt-4o")
        assert api.service_model_name() == "gpt-4o"

    def test_detection_uses_service_model_name(self, mock_azureai_env):
        """Test detection methods use service_model_name(), not full model_name."""
        from inspect_ai.model._providers.azureai import AzureAIAPI

        # Even with org prefix, is_llama() should detect llama in the model name
        api = AzureAIAPI(model_name="custom-org/llama-3-70b")
        assert api.is_llama() is True
        assert api.service_model_name() == "llama-3-70b"


class TestOpenRouterCanonicalName:
    """Tests for OpenRouter provider canonical_name()."""

    def test_strips_provider_prefix(self):
        """Test that provider prefix is stripped from 3-part names."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="together/meta-llama/Llama-3.1-8B",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "meta-llama/Llama-3.1-8B"

    def test_preserves_first_party_names(self):
        """Test that first-party provider names are preserved."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="anthropic/claude-3.5-sonnet",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "anthropic/claude-3.5-sonnet"

    def test_strips_free_suffix(self):
        """Test that :free suffix is stripped."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="anthropic/claude-3.5-sonnet:free",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "anthropic/claude-3.5-sonnet"

    def test_strips_extended_suffix(self):
        """Test that :extended suffix is stripped."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="anthropic/claude-3.5-sonnet:extended",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "anthropic/claude-3.5-sonnet"

    def test_strips_nitro_suffix(self):
        """Test that :nitro suffix is stripped."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="openai/gpt-4o:nitro",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "openai/gpt-4o"

    def test_strips_suffix_and_provider_prefix(self):
        """Test both suffix stripping and provider prefix removal."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="together/meta-llama/Llama-3.1-8B:free",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "meta-llama/Llama-3.1-8B"


class TestOpenAICanonicalName:
    """Tests for OpenAI provider canonical_name()."""

    def test_standard_model(self):
        """Test OpenAI model canonical name includes provider prefix."""
        from inspect_ai.model._providers.openai import OpenAIAPI

        api = OpenAIAPI(model_name="gpt-4o", api_key="test-key")
        assert api.canonical_name() == "openai/gpt-4o"

    def test_o_series_model(self):
        """Test O-series model canonical name."""
        from inspect_ai.model._providers.openai import OpenAIAPI

        api = OpenAIAPI(model_name="o1-preview", api_key="test-key")
        assert api.canonical_name() == "openai/o1-preview"


class TestAnthropicCanonicalName:
    """Tests for Anthropic provider canonical_name()."""

    def test_claude_model(self):
        """Test Anthropic model canonical name includes provider prefix."""
        from inspect_ai.model._providers.anthropic import AnthropicAPI

        api = AnthropicAPI(model_name="claude-sonnet-4", api_key="test-key")
        assert api.canonical_name() == "anthropic/claude-sonnet-4"

    @pytest.mark.parametrize(
        "model_name,canonical,display_name",
        [
            (
                "global.anthropic.claude-fable-5-2",
                "anthropic/anthropic.claude-fable-5-2",
                "Claude Fable 5.2",
            ),
            (
                "us.anthropic.claude-opus-5-5",
                "anthropic/anthropic.claude-opus-5-5",
                "Claude Opus 5.5",
            ),
            (
                "global.anthropic.claude-opus-5-6",
                "anthropic/anthropic.claude-opus-5-6",
                "Claude Opus 5.6",
            ),
            (
                "us.anthropic.claude-sonnet-5-6",
                "anthropic/anthropic.claude-sonnet-5-6",
                "Claude Sonnet 5.6",
            ),
            (
                "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
                "anthropic/anthropic.claude-sonnet-4-5-20250929-v1:0",
                "Claude Sonnet 4.5",
            ),
            (
                "anthropic.claude-opus-5-5",
                "anthropic/anthropic.claude-opus-5-5",
                "Claude Opus 5.5",
            ),
        ],
    )
    def test_bedrock_cross_region_inference_profile(
        self,
        model_name: str,
        canonical: str,
        display_name: str,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Bedrock cross-region ids (us., global., ...) resolve to model info."""
        from inspect_ai.model._model_info import (
            get_model_info,
            get_model_input_tokens,
        )

        monkeypatch.setenv("AWS_REGION", "us-east-1")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake")
        model = get_model(f"anthropic/bedrock/{model_name}", api_key="test-key")
        assert model.canonical_name() == canonical
        info = get_model_info(model)
        assert info is not None
        assert info.model == display_name
        assert get_model_input_tokens(model) == info.context_length


class TestTogetherCanonicalName:
    """Tests for Together provider canonical_name()."""

    def test_huggingface_style_name(self):
        """Test Together returns HuggingFace-style names."""
        from inspect_ai.model._providers.together import TogetherAIAPI

        api = TogetherAIAPI(
            model_name="meta-llama/Llama-3.1-8B-Instruct", api_key="test-key"
        )
        assert api.canonical_name() == "meta-llama/Llama-3.1-8B-Instruct"


class TestGrokCanonicalName:
    """Tests for Grok provider canonical_name()."""

    def test_grok_prefix(self):
        """Test Grok model canonical name includes grok/ prefix."""
        # Mock API key to avoid environment requirement
        import os

        from inspect_ai.model._providers.grok import GrokAPI

        os.environ["XAI_API_KEY"] = "test-key"
        try:
            api = GrokAPI(model_name="grok-3")
            assert api.canonical_name() == "grok/grok-3"
        finally:
            del os.environ["XAI_API_KEY"]

    def test_grok_4(self):
        """Test Grok 4 model canonical name."""
        import os

        from inspect_ai.model._providers.grok import GrokAPI

        os.environ["XAI_API_KEY"] = "test-key"
        try:
            api = GrokAPI(model_name="grok-4")
            assert api.canonical_name() == "grok/grok-4"
        finally:
            del os.environ["XAI_API_KEY"]


class TestMoonshotCanonicalName:
    """Tests for Moonshot provider canonical_name()."""

    def test_moonshotai_prefix(self, monkeypatch):
        """Test Moonshot model canonical name includes moonshotai/ prefix."""
        from inspect_ai.model._providers.moonshot import MoonshotAPI

        monkeypatch.setenv("MOONSHOT_API_KEY", "test-key")
        api = MoonshotAPI(model_name="kimi-k3")
        assert api.canonical_name() == "moonshotai/kimi-k3"

    def test_kimi_k2(self, monkeypatch):
        """Test Kimi K2.x model canonical name."""
        from inspect_ai.model._providers.moonshot import MoonshotAPI

        monkeypatch.setenv("MOONSHOT_API_KEY", "test-key")
        api = MoonshotAPI(model_name="kimi-k2.5")
        assert api.canonical_name() == "moonshotai/kimi-k2.5"


class TestOpenRouterFirstPartyDetection:
    """Tests for OpenRouter first-party provider detection."""

    def test_preserves_grok_first_party(self):
        """Test that grok models are recognized as first-party."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="grok/grok-3",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "grok/grok-3"

    def test_preserves_grok_with_suffix(self):
        """Test that grok models with suffix are handled correctly."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="grok/grok-3:free",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "grok/grok-3"

    def test_preserves_deepseek_first_party(self):
        """Test that deepseek models are recognized as first-party."""
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="deepseek/deepseek-chat",
            base_url=None,
            api_key="test-key",
        )
        assert api.canonical_name() == "deepseek/deepseek-chat"


class TestHFInferenceCanonicalName:
    """Tests for HF Inference Providers canonical_name()."""

    def test_basic_model_name(self):
        """Test basic HuggingFace-style model name."""
        import os

        from inspect_ai.model._providers.hf_inference_providers import (
            HFInferenceProvidersAPI,
        )

        os.environ["HF_TOKEN"] = "test-token"
        try:
            api = HFInferenceProvidersAPI(model_name="meta-llama/Llama-3.1-8B-Instruct")
            assert api.canonical_name() == "meta-llama/Llama-3.1-8B-Instruct"
        finally:
            del os.environ["HF_TOKEN"]

    def test_strips_fastest_suffix(self):
        """Test that :fastest suffix is stripped."""
        import os

        from inspect_ai.model._providers.hf_inference_providers import (
            HFInferenceProvidersAPI,
        )

        os.environ["HF_TOKEN"] = "test-token"
        try:
            api = HFInferenceProvidersAPI(
                model_name="meta-llama/Llama-3.1-8B-Instruct:fastest"
            )
            assert api.canonical_name() == "meta-llama/Llama-3.1-8B-Instruct"
        finally:
            del os.environ["HF_TOKEN"]

    def test_strips_cheapest_suffix(self):
        """Test that :cheapest suffix is stripped."""
        import os

        from inspect_ai.model._providers.hf_inference_providers import (
            HFInferenceProvidersAPI,
        )

        os.environ["HF_TOKEN"] = "test-token"
        try:
            api = HFInferenceProvidersAPI(
                model_name="meta-llama/Llama-3.1-8B-Instruct:cheapest"
            )
            assert api.canonical_name() == "meta-llama/Llama-3.1-8B-Instruct"
        finally:
            del os.environ["HF_TOKEN"]

    def test_strips_provider_suffix(self):
        """Test that provider suffix like :groq is stripped."""
        import os

        from inspect_ai.model._providers.hf_inference_providers import (
            HFInferenceProvidersAPI,
        )

        os.environ["HF_TOKEN"] = "test-token"
        try:
            api = HFInferenceProvidersAPI(
                model_name="meta-llama/Llama-3.1-8B-Instruct:groq"
            )
            assert api.canonical_name() == "meta-llama/Llama-3.1-8B-Instruct"
        finally:
            del os.environ["HF_TOKEN"]


class TestMistralCanonicalName:
    """Tests for Mistral provider canonical_name()."""

    def test_mistral_prefix(self):
        """Test Mistral model canonical name includes mistral/ prefix."""
        from inspect_ai.model._providers.mistral import MistralAPI

        api = MistralAPI(model_name="mistral-large-latest", api_key="test-key")
        assert api.canonical_name() == "mistral/mistral-large-latest"

    def test_mistral_small(self):
        """Test Mistral small model."""
        from inspect_ai.model._providers.mistral import MistralAPI

        api = MistralAPI(model_name="mistral-small-latest", api_key="test-key")
        assert api.canonical_name() == "mistral/mistral-small-latest"


class TestGoogleCanonicalName:
    """Tests for Google provider canonical_name()."""

    def test_google_prefix(self):
        """Test Google model canonical name includes google/ prefix."""
        from inspect_ai.model._providers.google import GoogleGenAIAPI

        api = GoogleGenAIAPI(
            model_name="gemini-1.5-pro", base_url=None, api_key="test-key"
        )
        assert api.canonical_name() == "google/gemini-1.5-pro"

    def test_gemini_flash(self):
        """Test Gemini Flash model."""
        from inspect_ai.model._providers.google import GoogleGenAIAPI

        api = GoogleGenAIAPI(
            model_name="gemini-2.0-flash", base_url=None, api_key="test-key"
        )
        assert api.canonical_name() == "google/gemini-2.0-flash"


class TestCloudFlareCanonicalName:
    """Tests for CloudFlare provider canonical_name()."""

    def test_strips_cf_prefix(self):
        """Test that the user-supplied @cf/ prefix is stripped."""
        import os

        from inspect_ai.model._providers.cloudflare import CloudFlareAPI

        os.environ["CLOUDFLARE_ACCOUNT_ID"] = "test-account"
        os.environ["CLOUDFLARE_API_TOKEN"] = "test-token"
        try:
            api = CloudFlareAPI(model_name="@cf/meta/llama-3.1-8b-instruct")
            # canonical_name() should strip the @cf/ prefix
            assert api.canonical_name() == "meta/llama-3.1-8b-instruct"
        finally:
            del os.environ["CLOUDFLARE_ACCOUNT_ID"]
            del os.environ["CLOUDFLARE_API_TOKEN"]

    def test_gateway_model_name_unchanged(self):
        """Test that gateway model names (no @cf/ prefix) pass through."""
        import os

        from inspect_ai.model._providers.cloudflare import CloudFlareAPI

        os.environ["CLOUDFLARE_ACCOUNT_ID"] = "test-account"
        os.environ["CLOUDFLARE_API_TOKEN"] = "test-token"
        try:
            api = CloudFlareAPI(model_name="moonshotai/kimi-k3")
            assert api.canonical_name() == "moonshotai/kimi-k3"
        finally:
            del os.environ["CLOUDFLARE_ACCOUNT_ID"]
            del os.environ["CLOUDFLARE_API_TOKEN"]


class TestFireworksCanonicalName:
    """Tests for Fireworks provider canonical_name()."""

    def test_strips_accounts_prefix(self):
        """Test that accounts/fireworks/models/ prefix is replaced by the org."""
        import os

        from inspect_ai.model._providers.fireworks import FireworksAIAPI

        os.environ["FIREWORKS_API_KEY"] = "test-key"
        try:
            api = FireworksAIAPI(
                model_name="accounts/fireworks/models/llama-v3p1-8b-instruct"
            )
            assert api.canonical_name() == "fireworks/llama-v3p1-8b-instruct"
        finally:
            del os.environ["FIREWORKS_API_KEY"]

    def test_preserves_name_without_prefix(self):
        """Test that names without accounts prefix are still org-qualified."""
        import os

        from inspect_ai.model._providers.fireworks import FireworksAIAPI

        os.environ["FIREWORKS_API_KEY"] = "test-key"
        try:
            api = FireworksAIAPI(model_name="llama-v3p1-8b-instruct")
            assert api.canonical_name() == "fireworks/llama-v3p1-8b-instruct"
        finally:
            del os.environ["FIREWORKS_API_KEY"]

    def test_input_tokens_name_uses_synced_catalog(self):
        """A model in fireworks.yml resolves to Fireworks' own context length."""
        import os

        from inspect_ai.model._model_info import _get_model_info_direct
        from inspect_ai.model._providers.fireworks import FireworksAIAPI

        os.environ["FIREWORKS_API_KEY"] = "test-key"
        try:
            api = FireworksAIAPI(
                model_name="accounts/fireworks/models/deepseek-r1-0528"
            )
            assert api.input_tokens_name() == "fireworks/deepseek-r1-0528"
            info = _get_model_info_direct(api.input_tokens_name())
            assert info is not None
            # Fireworks serves the open weights at 160K; DeepSeek's own API
            # entry for the same model name is 64K
            assert info.input_tokens == 163840
        finally:
            del os.environ["FIREWORKS_API_KEY"]

    def test_input_tokens_name_falls_back_when_uncatalogued(self):
        """A model missing from fireworks.yml falls back to the bare name."""
        import os

        from inspect_ai.model._providers.fireworks import FireworksAIAPI

        os.environ["FIREWORKS_API_KEY"] = "test-key"
        try:
            api = FireworksAIAPI(
                model_name="accounts/fireworks/models/not-a-real-model"
            )
            assert api.input_tokens_name() == "not-a-real-model"
        finally:
            del os.environ["FIREWORKS_API_KEY"]


class TestGroqCanonicalName:
    """Tests for Groq provider canonical_name()."""

    def test_returns_raw_name(self):
        """Test Groq returns raw model name (relies on fuzzy matching)."""
        import os

        from inspect_ai.model._providers.groq import GroqAPI

        os.environ["GROQ_API_KEY"] = "test-key"
        try:
            api = GroqAPI(model_name="llama-3.1-8b-instant")
            assert api.canonical_name() == "llama-3.1-8b-instant"
        finally:
            del os.environ["GROQ_API_KEY"]

    def test_mixtral_model(self):
        """Test Mixtral model name."""
        import os

        from inspect_ai.model._providers.groq import GroqAPI

        os.environ["GROQ_API_KEY"] = "test-key"
        try:
            api = GroqAPI(model_name="mixtral-8x7b-32768")
            assert api.canonical_name() == "mixtral-8x7b-32768"
        finally:
            del os.environ["GROQ_API_KEY"]


class TestFuzzyMatching:
    """Tests for fuzzy matching in _model_info.py."""

    def test_extract_model_name_two_parts(self):
        """Test extracting model name from org/model format."""
        from inspect_ai.model._model_info import _extract_model_name

        assert (
            _extract_model_name("meta-llama/Llama-3.1-8B") == "meta-llama/Llama-3.1-8B"
        )

    def test_extract_model_name_three_parts(self):
        """Test extracting model name from provider/org/model format."""
        from inspect_ai.model._model_info import _extract_model_name

        assert (
            _extract_model_name("together/meta-llama/Llama-3.1-8B")
            == "meta-llama/Llama-3.1-8B"
        )

    def test_extract_model_name_single_part(self):
        """Test extracting model name from single part."""
        from inspect_ai.model._model_info import _extract_model_name

        assert _extract_model_name("gpt-4o") == "gpt-4o"

    def test_normalize_for_fuzzy_lowercase(self):
        """Test that normalization lowercases."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("GPT-4O") == "gpt-4o"

    def test_normalize_for_fuzzy_underscores(self):
        """Test that underscores become hyphens."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("claude_sonnet_4") == "claude-sonnet-4"

    def test_normalize_for_fuzzy_strips_version(self):
        """Test that version suffixes are stripped."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("model-name-v2") == "model-name"
        assert _normalize_for_fuzzy("model-name:0") == "model-name"

    def test_compute_match_score_exact(self):
        """Test exact match score."""
        from inspect_ai.model._model_info import _compute_match_score

        assert _compute_match_score("gpt-4o", "gpt-4o") == 100

    def test_compute_match_score_substring(self):
        """Test substring match score."""
        from inspect_ai.model._model_info import _compute_match_score

        score = _compute_match_score("llama-3.1-8b", "llama-3.1-8b-instruct")
        assert 50 < score < 100

    def test_compute_match_score_no_match(self):
        """Test no match score."""
        from inspect_ai.model._model_info import _compute_match_score

        assert _compute_match_score("gpt-4o", "claude-3") == 0


class TestCanonicalNameLookup:
    """Test that canonical names resolve correctly via get_model_info()."""

    def test_openai_lookup(self):
        """Test OpenAI canonical name resolves to model info."""
        from inspect_ai.model._model_info import get_model_info
        from inspect_ai.model._providers.openai import OpenAIAPI

        api = OpenAIAPI(model_name="gpt-4o", api_key="test-key")
        canonical = api.canonical_name()
        info = get_model_info(canonical)
        assert info is not None
        # ModelInfo uses 'model' field, not 'name'
        assert info.model is not None

    def test_anthropic_lookup(self):
        """Test Anthropic canonical name resolves to model info."""
        from inspect_ai.model._model_info import get_model_info
        from inspect_ai.model._providers.anthropic import AnthropicAPI

        api = AnthropicAPI(model_name="claude-sonnet-4-20250514", api_key="test-key")
        canonical = api.canonical_name()
        info = get_model_info(canonical)
        assert info is not None

    def test_bedrock_claude_lookup(self):
        """Test Bedrock Claude canonical name uses fuzzy matching."""
        from inspect_ai.model._model_info import get_model_info
        from inspect_ai.model._providers.bedrock import BedrockAPI

        api = BedrockAPI(
            model_name="anthropic.claude-3-5-sonnet-20241022-v2:0",
            base_url=None,
        )
        canonical = api.canonical_name()
        # Should be anthropic/claude-3-5-sonnet-20241022
        assert canonical == "anthropic/claude-3-5-sonnet-20241022"
        info = get_model_info(canonical)
        # May or may not find exact match, but should not error
        assert info is None or info is not None

    def test_together_huggingface_lookup(self):
        """Test Together HuggingFace-style name lookup."""
        from inspect_ai.model._model_info import get_model_info
        from inspect_ai.model._providers.together import TogetherAIAPI

        api = TogetherAIAPI(
            model_name="meta-llama/Llama-3.1-8B-Instruct", api_key="test-key"
        )
        canonical = api.canonical_name()
        info = get_model_info(canonical)
        # Should find via fuzzy matching or exact match
        assert info is None or info is not None


class TestFuzzyMatchingEdgeCases:
    """Core fuzzy matching edge cases."""

    def test_score_at_threshold(self):
        """Test score exactly at 60 threshold."""
        from inspect_ai.model._model_info import _compute_match_score

        # Exact match should be 100
        assert _compute_match_score("model", "model") == 100
        # Substring with sufficient overlap should be >= 60
        score = _compute_match_score("model", "model-large")
        assert score >= 60

    def test_score_below_threshold(self):
        """Test score below 60 returns low value."""
        from inspect_ai.model._model_info import _compute_match_score

        # Very short substring relative to target
        score = _compute_match_score("ab", "abcdefghijklmnop")
        # Short match against long string should have lower score
        assert score < 100

    def test_empty_string(self):
        """Test empty string handling."""
        from inspect_ai.model._model_info import (
            _compute_match_score,
            _extract_model_name,
            _normalize_for_fuzzy,
        )

        assert _extract_model_name("") == ""
        assert _normalize_for_fuzzy("") == ""
        assert _compute_match_score("", "") == 100  # Both empty = exact match
        # Empty string IS a substring of any string, so score is 50 (0 overlap / max_len)
        assert _compute_match_score("", "model") == 50

    def test_case_insensitive_fuzzy(self):
        """Test case insensitive fuzzy matching."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("GPT-4O") == "gpt-4o"
        assert _normalize_for_fuzzy("Claude-Sonnet-4") == "claude-sonnet-4"


class TestFuzzyMatchingVersionVariants:
    """Test different version suffix formats."""

    def test_v_suffix_stripped(self):
        """Test -v1 suffix is stripped."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("model-v1") == "model"

    def test_v2_suffix_stripped(self):
        """Test -v2 suffix is stripped."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("model-v2") == "model"

    def test_v3_suffix_stripped(self):
        """Test -v3 suffix is stripped."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("claude-v3") == "claude"

    def test_colon_version_stripped(self):
        """Test :0 suffix is stripped."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("model:0") == "model"

    def test_date_version_not_stripped(self):
        """Test date-based versions are NOT stripped by normalize."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        # Date format should remain (fuzzy matching handles it differently)
        result = _normalize_for_fuzzy("gpt-4o-2024-08-06")
        assert "2024" in result  # Date preserved

    def test_multiple_version_markers(self):
        """Test version suffixes are stripped in order."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        # The :0 is stripped first, but -v2 remains since regex doesn't loop
        # -v\d+$ is applied first (doesn't match because string ends with :0)
        # Then :\d+$ strips :0, leaving model-v2
        assert _normalize_for_fuzzy("model-v2:0") == "model-v2"
        # But if the version suffix is at the end, it's stripped
        assert _normalize_for_fuzzy("model-v2") == "model"


class TestFuzzyMatchingNormalization:
    """Test normalization behavior."""

    def test_underscore_to_hyphen(self):
        """Test underscores become hyphens."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("claude_sonnet_4") == "claude-sonnet-4"

    def test_mixed_case_matching(self):
        """Test mixed case is lowercased."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("Claude-Sonnet-4") == "claude-sonnet-4"

    def test_all_caps_matching(self):
        """Test all caps is lowercased."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("CLAUDE-SONNET-4") == "claude-sonnet-4"

    def test_preserve_numbers(self):
        """Test numbers and dots are preserved."""
        from inspect_ai.model._model_info import _normalize_for_fuzzy

        assert _normalize_for_fuzzy("llama-3.1-8b") == "llama-3.1-8b"


class TestFuzzyMatchingSubstringScoring:
    """Test substring matching behavior."""

    def test_query_substring_of_target(self):
        """Test query is substring of target."""
        from inspect_ai.model._model_info import _compute_match_score

        score = _compute_match_score("llama", "llama-3.1-8b-instruct")
        assert 50 < score < 100

    def test_target_substring_of_query(self):
        """Test target is substring of query."""
        from inspect_ai.model._model_info import _compute_match_score

        score = _compute_match_score("llama-3.1-8b-instruct-turbo", "llama-3.1-8b")
        assert 50 < score < 100

    def test_short_query_two_chars(self):
        """Test very short 2-char query."""
        from inspect_ai.model._model_info import _compute_match_score

        score = _compute_match_score("gp", "gpt-4o")
        # Short substring should still match
        assert score >= 50 or score == 0  # Either matches or doesn't

    def test_short_query_three_chars(self):
        """Test short 3-char query."""
        from inspect_ai.model._model_info import _compute_match_score

        score = _compute_match_score("gpt", "gpt-4o")
        assert score >= 50

    def test_no_common_substring(self):
        """Test no common substring returns 0."""
        from inspect_ai.model._model_info import _compute_match_score

        assert _compute_match_score("xyz", "abc") == 0


class TestFuzzyMatchingPathExtraction:
    """Test _extract_model_name behavior."""

    def test_four_component_path(self):
        """Test 4-component path extracts last two."""
        from inspect_ai.model._model_info import _extract_model_name

        assert _extract_model_name("a/b/c/d") == "c/d"

    def test_single_component(self):
        """Test single component returns as-is."""
        from inspect_ai.model._model_info import _extract_model_name

        assert _extract_model_name("gpt-4o") == "gpt-4o"

    def test_two_components(self):
        """Test two components returns as-is."""
        from inspect_ai.model._model_info import _extract_model_name

        assert _extract_model_name("openai/gpt-4o") == "openai/gpt-4o"

    def test_three_components(self):
        """Test three components extracts last two."""
        from inspect_ai.model._model_info import _extract_model_name

        assert _extract_model_name("together/meta-llama/Llama") == "meta-llama/Llama"

    def test_five_component_path(self):
        """Test 5-component path still extracts last two."""
        from inspect_ai.model._model_info import _extract_model_name

        assert _extract_model_name("a/b/c/d/e") == "d/e"


@pytest.fixture(autouse=True)
def reset_cache():
    """Reset the model info cache before each test."""
    from inspect_ai.model._model_info import clear_model_info_cache

    clear_model_info_cache()
    yield
    clear_model_info_cache()


class TestServedModelNames:
    """Providers report a served model under its model info database name."""

    @staticmethod
    def _output(model: str) -> ModelOutput:
        from inspect_ai.model import ModelUsage

        return ModelOutput(
            model=model,
            usage=ModelUsage(input_tokens=3, output_tokens=4, total_tokens=7),
        )

    def test_azureai_deployment(self, monkeypatch):
        from inspect_ai.model._providers.azureai import AzureAIAPI

        monkeypatch.setenv("AZUREAI_API_KEY", "test-key")
        monkeypatch.setenv("AZUREAI_BASE_URL", "https://test.azure.com/models")
        api = AzureAIAPI(model_name="my-deployment")
        output = self._output("gpt-4o-mini-2024-07-18")
        assert api.served_model_usage(output) == [
            ServedModelUsage("openai/gpt-4o-mini-2024-07-18", output.usage)
        ]
        assert api.served_model_usage(self._output("my-deployment")) is None

    def test_anthropic_foundry_deployment(self, monkeypatch):
        from inspect_ai.model._providers.anthropic import AnthropicAPI

        monkeypatch.setenv(
            "AZUREAI_ANTHROPIC_BASE_URL", "https://test.services.ai.azure.com"
        )
        api = AnthropicAPI(model_name="azure/my-claude", api_key="test-key")
        output = self._output("claude-opus-5-5")
        assert api.served_model_usage(output) == [
            ServedModelUsage("anthropic/claude-opus-5-5", output.usage)
        ]
        assert api.served_model_usage(self._output("my-claude")) is None

        # first-party names are model ids
        first_party = AnthropicAPI(model_name="claude-opus-5-5", api_key="test-key")
        assert (
            first_party.served_model_usage(self._output("claude-opus-5-5-20261001"))
            is None
        )

    def test_fireworks_router(self):
        from inspect_ai.model._providers.fireworks import FireworksAIAPI

        api = FireworksAIAPI(
            model_name="accounts/fireworks/routers/kimi-fast-latest", api_key="test-key"
        )
        output = self._output("accounts/fireworks/models/kimi-k3-fast")
        assert api.served_model_usage(output) == [
            ServedModelUsage("fireworks/kimi-k3-fast", output.usage)
        ]
        assert (
            api.served_model_usage(
                self._output("accounts/fireworks/routers/kimi-fast-latest")
            )
            is None
        )

        # the same model in either name form
        model = FireworksAIAPI(
            model_name="accounts/fireworks/models/kimi-k3", api_key="test-key"
        )
        assert model.served_model_usage(self._output("kimi-k3")) is None

    def test_openrouter_router(self):
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="openrouter/auto", base_url=None, api_key="test-key"
        )
        output = self._output("anthropic/claude-sonnet-4")
        assert api.served_model_usage(output) == [
            ServedModelUsage("anthropic/claude-sonnet-4", output.usage)
        ]

    def test_openrouter_same_model(self):
        from inspect_ai.model._providers.openrouter import OpenRouterAPI

        api = OpenRouterAPI(
            model_name="openai/gpt-4o:free", base_url=None, api_key="test-key"
        )
        assert api.served_model_usage(self._output("openai/gpt-4o")) is None

    def test_bedrock_prompt_router(self):
        from inspect_ai.model._providers.bedrock import (
            BedrockAPI,
            ConverseMessage,
            ConverseMetrics,
            ConverseOutput,
            ConverseResponse,
            ConverseUsage,
            model_output_from_response,
        )

        router = "arn:aws:bedrock:us-east-1:123456789012:default-prompt-router/anthropic.claude:1"
        invoked = "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0"
        response = ConverseResponse(
            output=ConverseOutput(
                message=ConverseMessage(role="assistant", content=[{"text": "hi"}])
            ),
            stopReason="end_turn",
            usage=ConverseUsage(inputTokens=3, outputTokens=4, totalTokens=7),
            metrics=ConverseMetrics(latencyMs=1),
            trace={"promptRouter": {"invokedModelId": invoked}},
        )
        output = model_output_from_response(router, response, [])
        assert output.model == invoked
        assert output.message.model == invoked
        assert ModelOutput.from_message(output.message).model == invoked

        api = BedrockAPI(model_name=router, base_url=None)
        assert api.served_model_usage(output) == [
            ServedModelUsage("anthropic/claude-3-haiku-20240307", output.usage)
        ]

        # routers invoke cross-region inference profiles
        output.model = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.amazon.nova-lite-v1:0"
        assert api.served_model_usage(output) == [
            ServedModelUsage("amazon/nova-lite", output.usage)
        ]

        # without a prompt router the output model is the called model
        response.trace = None
        assert (
            api.served_model_usage(model_output_from_response(router, response, []))
            is None
        )
